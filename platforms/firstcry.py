"""FirstCry connector.

Uses FirstCry's paginated search catalog API (`GetSearchResultProductsPaging`) for
exhaustive Hot Wheels coverage across all pages, plus live warehouse delivery &
serviceability verification (`checkdeliveryinfo`) before alerting subscribers.
"""
from __future__ import annotations

import json
import re
import time
from typing import Any, Iterator

from bs4 import BeautifulSoup

from config import Settings
from platforms.base import Location, PlatformConnector, ProductResult, ScanContext
from scanner.availability import absolute_url, clean_title, extract_availability
from utils.errors import PlatformError, PlatformUnavailable
from utils.helpers import ensure_hot_wheels_title, parse_cookie_header, parse_price, parse_product_url, request_json, request_text, url_query

BASE = "https://www.firstcry.com"
SEARCH_PATH = "/Search"
SEARCH_API_URL = f"{BASE}/svcs/SearchResult.svc/GetSearchResultProductsPaging"
DELIVERY_API_URL = f"{BASE}/tatapi/oam/checkdeliveryinfo"
CHALLENGE_MARKERS = ("just a moment", "cf-challenge", "captcha", "access denied", "enable javascript")


def _slugify(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (value or "").lower()).strip("-")


class FirstCryConnector(PlatformConnector):
    key = "firstcry"
    label = "FirstCry"
    status = "needs_config"
    requires_coords = False
    is_national = True
    catalog_is_exhaustive = True
    notes = (
        "Paginated JSON catalog + live pincode serviceability check. Set FIRSTCRY_COOKIES "
        "from a browser session."
    )

    def __init__(self, settings: Settings) -> None:
        super().__init__(settings)
        self._cookies = parse_cookie_header(settings.firstcry_cookies)
        self._search_cache: dict[str, tuple[float, list[ProductResult]]] = {}
        # (product_id, pin) -> (is_serviceable, last_stock, checked_ts)
        self._serv_cache: dict[tuple[str, str], tuple[bool, int, float]] = {}
        # sibling product_id -> (title, url) | None (non-Hot-Wheels) | float (retry_after ts)
        self._sibling_meta_cache: dict[str, tuple[str, str] | float | None] = {}
        self._catalog_scan_count = 0
        self._bestseller_extras: dict[str, ProductResult] = {}

    def _build_cookies(self, location: Location | None) -> dict[str, str]:
        req_cookies = dict(self._cookies)
        if location and location.pincode:
            req_cookies["globalPincode"] = location.pincode
            if location.city and location.state:
                req_cookies["globalpincodelocality"] = (
                    f"{location.pincode}|{location.city}|{location.state}"
                )
        return req_cookies

    def _api_headers(self, *, post: bool = False) -> dict[str, str]:
        headers = {
            "accept": "application/json, text/javascript, */*; q=0.01",
            "x-requested-with": "XMLHttpRequest",
            "accept-language": "en-IN,en;q=0.9",
            "user-agent": self.settings.http_user_agent,
            "referer": f"{BASE}/hotwheels/5/0/113?sort=NewArrivals",
        }
        if post:
            headers["content-type"] = "application/json; charset=utf-8"
        return headers

    async def _fetch_api_catalog(
        self, location: Location, ctx: ScanContext
    ) -> list[ProductResult]:
        """Fetch all in-stock Hot Wheels pages from FirstCry's catalog API."""
        pin = location.pincode if (location and location.pincode) else "110015"
        req_cookies = self._build_cookies(location)
        headers = self._api_headers()
        base_params: dict[str, Any] = {
            "PageNo": 1,
            "PageSize": 20,
            "SortExpression": "NewArrivals",
            "OnSale": 0,
            "SearchString": "brand",
            "SubCatId": "",
            "BrandId": 113,
            "Price": "",
            "Age": "",
            "Color": "",
            "OptionalFilter": "",
            "OutOfStock": "",
            "PriceQstr": "",
            "DiscountQstr": "",
            "sorting": "",
            "MasterBrand": "",
            "Rating": "",
            "Offer": "",
            "combo": "",
            "discount": "",
            "searchwithincat": "",
            "ProductidQstr": "",
            "searchrank": "",
            "pmonths": "",
            "cgen": "",
            "skills": "",
            "material": "",
            "curatedcollections": "",
            "measurement": "",
            "gender": "",
            "exclude": "",
            "premium": "",
            "pcode": pin,
            "isclub": 0,
            "deliverytype": "",
            "authors": "",
            "booktype": "",
            "character": "",
            "collections": "",
            "format": "",
            "genre": "",
            "booklanguage": "",
            "publication": "",
            "skill": "",
        }
        for i in range(1, 16):
            base_params[f"Type{i}"] = ""

        products: list[ProductResult] = []
        seen_ids: set[str] = set()
        tt_parents: dict[str, dict[str, Any]] = {}
        scan_bestseller = (self._catalog_scan_count % 3 == 0)
        self._catalog_scan_count += 1
        sorts = ("NewArrivals", "bestseller") if scan_bestseller else ("NewArrivals",)
        new_arrivals_ids: set[str] = set()
        if scan_bestseller:
            self._bestseller_extras.clear()

        for sort_expr in sorts:
            for page_no in range(1, 50):
                params = dict(base_params, PageNo=page_no, SortExpression=sort_expr)
                payload = await request_json(
                    ctx.client,
                    "GET",
                    SEARCH_API_URL,
                    platform=self.key,
                    limiter=ctx.limiter,
                    retries=1,
                    backoff_base=self.settings.backoff_base,
                    params=params,
                    headers=headers,
                    cookies=req_cookies,
                    follow_redirects=True,
                )
                if not isinstance(payload, dict) or "ProductResponse" not in payload:
                    raise PlatformError("firstcry: invalid API payload from SearchResult service")
                pr_raw = payload["ProductResponse"]
                try:
                    pr = json.loads(pr_raw) if isinstance(pr_raw, str) else pr_raw
                except ValueError as exc:
                    raise PlatformError("firstcry: malformed ProductResponse JSON") from exc
                rows = (pr or {}).get("Products") or []
                if not rows:
                    break

                page_in_stock = 0
                for item in rows:
                    pid = str(item.get("PId") or "").strip()
                    if not pid:
                        continue
                    crnt_stock = int(float(item.get("CrntStock") or 0))
                    in_stock = crnt_stock > 0
                    if in_stock:
                        page_in_stock += 1

                    # Collect TTData sibling IDs for grouped assortments before deduplicating primary cards
                    if in_stock and int(float(item.get("P_Grp_ID") or 0)) > 0 and item.get("TTData"):
                        tt_pids: list[str] = []
                        for part in str(item.get("TTData") or "").split(","):
                            sp = part.split("|")[0].strip()
                            if sp.isdigit() and sp not in tt_pids:
                                tt_pids.append(sp)
                        if 1 < len(tt_pids) <= 30:
                            for sp in tt_pids:
                                tt_parents.setdefault(sp, item)

                    if pid in seen_ids:
                        continue
                    seen_ids.add(pid)
                    if sort_expr == "NewArrivals":
                        new_arrivals_ids.add(pid)
                    title = clean_title(item.get("PNm"))
                    if not title:
                        continue
                    brand_nm = str(item.get("BNm") or "").strip().lower()
                    if "hot wheels" not in title.lower() and "hotwheels" not in title.lower() and brand_nm in {"hot wheels", "hotwheels", ""}:
                        title = f"Hot Wheels {title}"

                    mrp = parse_price(item.get("MRP"))
                    price = parse_price(item.get("discprice")) or mrp
                    if price is None:
                        continue

                    inf_id = str(item.get("PInfId") or pid).strip()
                    brand_slug = _slugify(str(item.get("BNm") or "hot-wheels")) or "hot-wheels"
                    name_slug = _slugify(title) or "product"
                    url = f"{BASE}/{brand_slug}/{name_slug}/{inf_id}/product-detail"
                    img_url = f"https://cdn.fcglcdn.com/brainbees/images/products/438x531/{pid}a.jpg"

                    prod_obj = ProductResult(
                            platform=self.key,
                            product_id=pid,
                            title=title,
                            price=price,
                            mrp=mrp,
                            image_url=img_url,
                            url=url,
                            search_url=f"{BASE}/hotwheels/5/0/113?sort=NewArrivals",
                            url_verified=True,
                            available=in_stock,
                            availability_source="api",
                            raw={
                                "pin": pin,
                                "stock": crnt_stock,
                                "scid": int(float(item.get("ScId") or 94)),
                                "pcid": int(float(item.get("PcId") or 5)),
                                "disc": item.get("Disc") or 0,
                                "stock_type": str(item.get("stockType") or ""),
                            },
                        )
                    products.append(prod_obj)
                    if sort_expr == "bestseller" and in_stock and pid not in new_arrivals_ids:
                        self._bestseller_extras[pid] = prod_obj

                if page_in_stock == 0 or len(rows) < 20:
                    break

        if not scan_bestseller and self._bestseller_extras:
            for pid, cached_prod in self._bestseller_extras.items():
                if pid not in seen_ids:
                    seen_ids.add(pid)
                    products.append(cached_prod)

        # Probe hidden TTData sibling IDs and watched FirstCry SKUs not returned as primary cards
        watched_pids = {
            str(p).strip()
            for p in (getattr(ctx, "watched_pids", ()) or ())
            if str(p).strip().isdigit()
        }
        known_meta: dict[str, tuple[str, str, float | None, float | None]] = (
            getattr(ctx, "known_meta", None) or {}
        )
        candidate_pids = sorted(
            (set(tt_parents.keys()) | watched_pids) - seen_ids,
            key=lambda p: (0 if p in watched_pids else 1, p),
        )
        if candidate_pids:
            now_ts = time.time()
            to_check: list[str] = []
            live_candidates: list[str] = []
            for sp in candidate_pids:
                entry = self._serv_cache.get((sp, pin))
                max_age = 60.0 if sp in watched_pids else (300.0 if (entry and entry[0]) else 900.0)
                if entry is None or (now_ts - entry[2] >= max_age):
                    to_check.append(sp)
                elif entry[0]:
                    live_candidates.append(sp)

            if to_check:
                skip_cache_pids = {
                    sp
                    for sp in to_check
                    if str((tt_parents.get(sp) or {}).get("stockType") or "").lower() == "creditvendorstock"
                    or (sp in watched_pids and sp not in tt_parents)
                }
                checked_map = await self._check_group_serviceability(
                    to_check, pin, ctx, skip_cache_pids=skip_cache_pids
                )
                for sp in to_check:
                    if sp in checked_map:
                        if checked_map[sp]:
                            live_candidates.append(sp)
                    else:
                        prev_entry = self._serv_cache.get((sp, pin))
                        if prev_entry is not None and prev_entry[0]:
                            live_candidates.append(sp)

            redirect_probes = 0
            for sp in live_candidates:
                if sp in seen_ids:
                    continue
                parent = tt_parents.get(sp)
                meta = known_meta.get(sp)
                sib_title = ""
                sib_url = ""
                sib_price: float | None = None
                sib_mrp: float | None = None
                if meta:
                    sib_title, sib_url, sib_price, sib_mrp = meta
                else:
                    cached_meta = self._sibling_meta_cache.get(sp, ...)  # type: ignore[arg-type]
                    if cached_meta is None:
                        continue
                    if isinstance(cached_meta, float):
                        if time.time() < cached_meta:
                            continue
                        cached_meta = ...
                    if cached_meta is not ...:
                        sib_title, sib_url = cached_meta  # type: ignore[misc]
                    elif redirect_probes < 5:
                        redirect_probes += 1
                        resolved = await self._resolve_sibling_meta(sp, location, ctx)
                        if not resolved:
                            continue
                        sib_title, sib_url = resolved

                if not sib_title or not sib_url:
                    continue
                sib_title = ensure_hot_wheels_title(sib_title, sib_url)
                if sib_price is None and parent is not None:
                    sib_mrp = parse_price(parent.get("MRP"))
                    sib_price = parse_price(parent.get("discprice")) or sib_mrp
                if sib_price is None:
                    sib_price = 179.0

                seen_ids.add(sp)
                products.append(
                    ProductResult(
                        platform=self.key,
                        product_id=sp,
                        title=sib_title,
                        price=sib_price,
                        mrp=sib_mrp,
                        image_url=f"https://cdn.fcglcdn.com/brainbees/images/products/438x531/{sp}a.jpg",
                        url=sib_url,
                        search_url=f"{BASE}/hotwheels/5/0/113?sort=NewArrivals",
                        url_verified=True,
                        available=True,
                        availability_source="api",
                        raw={
                            "pin": pin,
                            "stock": 1,
                            "scid": int(float(parent.get("ScId") or 94)) if parent else 94,
                            "pcid": int(float(parent.get("PcId") or 5)) if parent else 5,
                            "disc": parent.get("Disc") or 0 if parent else 0,
                            "stock_type": str(parent.get("stockType") or "") if parent else "",
                        },
                    )
                )

        return products

    async def _resolve_sibling_meta(
        self, pid: str, location: Location, ctx: ScanContext
    ) -> tuple[str, str] | None:
        """Resolve canonical URL & title for a live TTData sibling via redirect Location only."""
        from scanner.product_matcher import is_hot_wheels

        probe_url = f"{BASE}/hot-wheels/p/{pid}/product-detail"
        try:
            await ctx.limiter.acquire()
            resp = await ctx.client.request(
                "GET",
                probe_url,
                headers={
                    "accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                    "accept-language": "en-IN,en;q=0.9",
                    "user-agent": self.settings.http_user_agent,
                },
                cookies=self._build_cookies(location),
                follow_redirects=False,
                timeout=8.0,
            )
        except Exception:
            self._sibling_meta_cache[pid] = time.time() + 300.0
            return None

        if resp.status_code not in (301, 302, 303, 307, 308):
            self._sibling_meta_cache[pid] = time.time() + 900.0
            return None
        loc = str(resp.headers.get("location") or "").strip()
        if not loc or "/product-detail" not in loc.lower():
            self._sibling_meta_cache[pid] = time.time() + 900.0
            return None
        abs_loc = absolute_url(loc, BASE)
        if not abs_loc:
            self._sibling_meta_cache[pid] = time.time() + 900.0
            return None
        _, _, title_hint, clean_url = parse_product_url(abs_loc, default_platform=self.key)
        title_hint = ensure_hot_wheels_title(title_hint, abs_loc)
        if not is_hot_wheels(title_hint):
            self._sibling_meta_cache[pid] = None
            return None
        self._sibling_meta_cache[pid] = (title_hint, clean_url)
        return title_hint, clean_url

    async def _check_group_serviceability(
        self,
        pids: list[str],
        pin: str,
        ctx: ScanContext,
        *,
        stock_by_pid: dict[str, int] | None = None,
        skip_cache_pids: set[str] | None = None,
    ) -> dict[str, bool]:
        """Batch-check serviceability for up to 40 product IDs per checkdeliveryinfo call."""
        results: dict[str, bool] = {}
        location = Location(pincode=pin, city="India", state="India")
        headers = self._api_headers(post=True)
        cookies = self._build_cookies(location)
        for i in range(0, len(pids), 40):
            chunk = pids[i : i + 40]
            payload = {
                "ProductIDs": str(chunk[0]),
                "Pincode": str(pin),
                "ComboId": 0,
                "CheckTAT": True,
                "CheckDropShipment": False,
                "CheckCOD": True,
                "subCatID": 94,
                "MRP": 179.0,
                "AddressType": "Home",
                "Discount": 0,
                "minQty": 1,
                "CatID": 5,
                "ftk": "",
                "groupproducts": ",".join(chunk),
            }
            try:
                data = await request_json(
                    ctx.client,
                    "POST",
                    DELIVERY_API_URL,
                    platform=self.key,
                    limiter=ctx.limiter,
                    retries=1,
                    backoff_base=self.settings.backoff_base,
                    json=payload,
                    headers=headers,
                    cookies=cookies,
                    follow_redirects=True,
                )
            except Exception as exc:
                self.logger.debug("firstcry batch serviceability skipped: %s", exc)
                continue
            res = (data or {}).get("Result") if isinstance(data, dict) else None
            gs = res.get("groupserviceability") if isinstance(res, dict) else None
            now_ts = time.time()
            if isinstance(gs, dict) and gs:
                for raw_pid, raw_val in gs.items():
                    sp = str(raw_pid).strip()
                    ok = int(float(raw_val or 0)) > 0
                    stk = (stock_by_pid or {}).get(sp, 1 if ok else 0)
                    if not skip_cache_pids or sp not in skip_cache_pids:
                        self._serv_cache[(sp, str(pin))] = (ok, stk, now_ts)
                    results[sp] = ok
            elif len(chunk) == 1 and isinstance(res, dict) and "IsServicable" in res:
                sp = str(chunk[0]).strip()
                ok = int(float(res.get("IsServicable") or 0)) > 0
                stk = (stock_by_pid or {}).get(sp, 1 if ok else 0)
                if not skip_cache_pids or sp not in skip_cache_pids:
                    self._serv_cache[(sp, str(pin))] = (ok, stk, now_ts)
                results[sp] = ok
        return results

    async def batch_verify_in_stock(
        self, items: list[ProductResult], location: Location, ctx: ScanContext
    ) -> dict[str, bool]:
        """Batch-verify uncached in-stock items so expired/new listings resolve in 1 cycle."""
        pin = location.pincode if (location and location.pincode) else "110015"
        to_verify: list[str] = []
        stock_by_pid: dict[str, int] = {}
        seen_pids: set[str] = set()
        for item in items:
            if not item.available:
                continue
            pid = str(item.product_id)
            if pid in seen_pids:
                continue
            raw = item.raw or {}
            if str(raw.get("stock_type") or "").lower() == "creditvendorstock":
                continue
            if self.cached_serviceability(item, pin=pin) is None:
                seen_pids.add(pid)
                to_verify.append(pid)
                stock_by_pid[pid] = int(raw.get("stock") or 0)
        if not to_verify:
            return {}
        return await self._check_group_serviceability(
            to_verify, str(pin), ctx, stock_by_pid=stock_by_pid
        )

    def cached_serviceability(
        self, item: ProductResult, *, pin: str | None = None, ttl_seconds: float = 900.0
    ) -> bool | None:
        """Return cached serviceability decision if fresh and stock hasn't surged."""
        resolved_pin = str(pin or (item.raw or {}).get("pin") or "110015")
        entry = self._serv_cache.get((str(item.product_id), resolved_pin))
        if entry is None:
            return None
        ok, prev_stock, checked_ts = entry
        stock_now = int((item.raw or {}).get("stock") or 0)
        now = time.time()
        # Re-verify immediately if previously unbuyable item gains new stock
        if not ok and stock_now > prev_stock and prev_stock > 0:
            return None
        max_age = 300.0 if ok else ttl_seconds
        if now - checked_ts >= max_age:
            return None
        return ok

    async def verify_in_stock(
        self,
        item: ProductResult,
        location: Location,
        ctx: ScanContext,
        *,
        force: bool = False,
    ) -> bool | None:
        """Verify live stock + pincode deliverability via FirstCry's checkdeliveryinfo API.

        Returns True when genuinely buyable (`IsServicable > 0`), False when out of
        stock / non-deliverable (`IsServicable == 0`), or None if verification failed
        due to transient HTTP/bot errors.
        """
        if not item.available:
            return False
        raw = item.raw or {}
        pin = str(location.pincode if (location and location.pincode) else (raw.get("pin") or "110015"))
        stock_now = int(raw.get("stock") or 0)
        if not force:
            cached = self.cached_serviceability(item, pin=pin)
            if cached is not None:
                return cached

        is_drop = str(raw.get("stock_type") or "").lower() == "creditvendorstock"
        payload = {
            "ProductIDs": str(item.product_id),
            "Pincode": pin,
            "ComboId": 0,
            "CheckTAT": True,
            "CheckDropShipment": is_drop,
            "CheckCOD": True,
            "subCatID": int(raw.get("scid") or 94),
            "MRP": float(item.mrp or item.price or 0),
            "AddressType": "Home",
            "Discount": raw.get("disc") or 0,
            "minQty": 1,
            "CatID": int(raw.get("pcid") or 5),
            "ftk": "",
            "groupproducts": str(item.product_id),
        }
        try:
            data = await request_json(
                ctx.client,
                "POST",
                DELIVERY_API_URL,
                platform=self.key,
                limiter=ctx.limiter,
                retries=1,
                backoff_base=self.settings.backoff_base,
                json=payload,
                headers=self._api_headers(post=True),
                cookies=self._build_cookies(location),
                follow_redirects=True,
            )
        except Exception as exc:
            self.logger.warning("firstcry serviceability check skipped for %s: %s", item.product_id, exc)
            return None

        res = (data or {}).get("Result") if isinstance(data, dict) else None
        if not isinstance(res, dict):
            return None

        serv = int(float(res.get("IsServicable") or 0))
        ok = serv > 0
        if is_drop and not res.get("DropShipmentAvailable", True):
            ok = False

        self._serv_cache[(str(item.product_id), pin)] = (ok, stock_now, time.time())
        return ok

    async def search(
        self, query: str, location: Location, ctx: ScanContext
    ) -> list[ProductResult]:
        if not self._cookies:
            raise PlatformUnavailable(
                "FirstCry requires a browser cookie (FIRSTCRY_COOKIES) before stock can be checked."
            )
        purpose = getattr(ctx, "purpose", "scan") or "scan"
        cache_key = f"{purpose}:{location.pincode}:{query.strip().lower()}"
        now_ts = time.time()
        if cache_key in self._search_cache:
            cached_ts, cached_items = self._search_cache[cache_key]
            if now_ts - cached_ts < 25.0:
                return [
                    ProductResult(
                        platform=it.platform,
                        product_id=it.product_id,
                        title=it.title,
                        price=it.price,
                        mrp=it.mrp,
                        image_url=it.image_url,
                        url=it.url,
                        search_url=it.search_url,
                        url_verified=it.url_verified,
                        available=it.available,
                        availability_source=it.availability_source,
                        raw=dict(it.raw) if it.raw else {"pin": location.pincode},
                    )
                    for it in cached_items
                ]

        if query.strip().lower() == "hot wheels":
            products = await self._fetch_api_catalog(location, ctx)
            self._search_cache[cache_key] = (now_ts, products)
            self.mark_ok()
            return products

        urls = [
            f"{BASE}/search?q={url_query(query)}&sort=NewArrivals",
            f"{BASE}/search?q={url_query(query)}",
        ]
        headers = {
            "accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "accept-language": "en-IN,en;q=0.9",
            "user-agent": self.settings.http_user_agent,
            "referer": f"{BASE}/",
        }
        req_cookies = self._build_cookies(location)

        products = []
        seen_ids: set[str] = set()
        seen_titles: set[str] = set()
        last_error: Exception | None = None
        for candidate_url in urls:
            try:
                html = await request_text(
                    ctx.client,
                    "GET",
                    candidate_url,
                    platform=self.key,
                    limiter=ctx.limiter,
                    retries=1,
                    backoff_base=self.settings.backoff_base,
                    headers=headers,
                    cookies=req_cookies,
                    follow_redirects=True,
                )
                if html:
                    lowered = html[:4000].lower()
                    if any(marker in lowered for marker in CHALLENGE_MARKERS) and "product" not in lowered:
                        raise PlatformError("FirstCry returned a bot-challenge page; refresh FIRSTCRY_COOKIES.")
                    for item in self._parse(html, location):
                        t_key = item.title.strip().lower()
                        if item.product_id not in seen_ids and t_key not in seen_titles:
                            seen_ids.add(item.product_id)
                            seen_titles.add(t_key)
                            products.append(item)
            except Exception as exc:
                last_error = exc
                self.logger.debug("firstcry url %s failed: %s", candidate_url, exc)

        if not products and last_error:
            self.mark_error(str(last_error))
            raise last_error if isinstance(last_error, Exception) else RuntimeError("FirstCry failed")

        self._search_cache[cache_key] = (now_ts, products)
        self.mark_ok()
        return products

    def _parse(self, html: str, location: Location) -> Iterator[ProductResult]:
        soup = BeautifulSoup(html, "lxml")
        seen: set[str] = set()

        for script in soup.find_all("script", type="application/ld+json"):
            raw = script.string or script.get_text() or ""
            if not raw.strip():
                continue
            try:
                payload = json.loads(raw)
            except json.JSONDecodeError:
                continue
            for node in self._jsonld_products(payload):
                result = self._from_jsonld(node, location)
                if result and result.product_id not in seen:
                    seen.add(result.product_id)
                    yield result

        for card in soup.select("div.li_inner_block, li.product-item, div.product-block"):
            price_node = card.select_one(".B14_42, .price, .product-price, .discounted-price")
            price_text = price_node.get_text(" ", strip=True) if price_node else ""
            price = parse_price(price_text)
            if price is None:
                continue
            mrp_node = card.select_one(".regular-price")
            mrp = parse_price(mrp_node.get_text(" ", strip=True)) if mrp_node else None

            # Only extract the primary product of this card, never child swatch/size links
            main_link = card.select_one(".li_txt1 a, .list_img a, a.R13_42") or card.select_one('a[href*="/product-detail"]')
            if not main_link:
                continue
            href = main_link.get("href") or ""

            product_id = None
            cart_div = card.select_one(".adc.cart[data-pid], .ga_bn_btn_addcart[id]")
            if cart_div:
                product_id = cart_div.get("data-pid") or cart_div.get("id")
            if not product_id:
                for c in card.get("class", []):
                    if c.startswith("listingpg-"):
                        product_id = c.split("-", 1)[1]
                        break
            if not product_id:
                for part in reversed([p for p in href.rstrip("/").split("/") if p]):
                    if part.isdigit():
                        product_id = part
                        break
            if not product_id:
                continue
            product_id = str(product_id).strip()
            if product_id in seen:
                continue
            seen.add(product_id)

            card_img = card.select_one(".list_img img, img")
            img_url = absolute_url(card_img.get("data-src") or card_img.get("src") if card_img else None, BASE)

            title = clean_title(
                (card.select_one(".li_txt1 a") or main_link).get("title")
                or (card.select_one(".li_txt1 a") or main_link).get_text(" ", strip=True)
                or card.get("aria-label")
            )
            if not title:
                slug_parts = [p for p in href.split("/") if p and p != "product-detail" and p != product_id]
                title = " ".join(p.capitalize() for p in (slug_parts[-1] if slug_parts else "").replace("-", " ").split())

            # Strict stock checking: require active Add to Cart button and no OOS markers
            card_text = card.get_text(" ", strip=True).lower()
            has_atc = bool(card.select_one(".ga_bn_btn_addcart, .bn_btn_addcart, .btn_addcart"))
            is_oos = any(k in card_text for k in ("out of stock", "sold out", "coming soon", "currently unavailable", "notify me", "not in stock"))
            oos_elem = card.select_one(".out-of-stock, .oos, .sold-out, .coming-soon, .notify-me, .notifyme, .btn_notify")
            available = has_atc and (not is_oos) and (oos_elem is None)

            yield ProductResult(
                platform=self.key,
                product_id=product_id,
                title=title,
                price=price,
                mrp=mrp,
                image_url=img_url,
                url=absolute_url(href, BASE),
                search_url=f"{BASE}{SEARCH_PATH}?q={url_query('hot wheels')}",
                url_verified=True,
                available=available,
                availability_source="listing",
                raw={"pin": location.pincode},
            )

    def _jsonld_products(self, payload: Any) -> Iterator[dict[str, Any]]:
        if isinstance(payload, list):
            for entry in payload:
                yield from self._jsonld_products(entry)
        elif isinstance(payload, dict):
            if str(payload.get("@type", "")).lower() == "product":
                yield payload
            for key in ("itemListElement", "item", "mainEntity", "hasVariant"):
                value = payload.get(key)
                if value:
                    yield from self._jsonld_products(value)

    def _from_jsonld(self, node: dict[str, Any], location: Location) -> ProductResult | None:
        title = clean_title(node.get("name"))
        offers = node.get("offers") or {}
        if isinstance(offers, list):
            offers = offers[0] if offers else {}
        url = absolute_url(node.get("url") or offers.get("url"), BASE)
        product_id = str(node.get("sku") or node.get("productID") or node.get("mpn") or "").strip()
        if not product_id and url:
            product_id = url.rstrip("/").split("/")[-1].split("?")[0]
        price = parse_price(offers.get("price") or offers.get("lowPrice"))
        if not title or not product_id or price is None or not url:
            return None
        availability_text = str(offers.get("availability") or "").lower().replace(" ", "")
        available = "instock" in availability_text and "outofstock" not in availability_text and "comingsoon" not in availability_text
        image = node.get("image")
        if isinstance(image, list):
            image = image[0] if image else None
        return ProductResult(
            platform=self.key,
            product_id=product_id,
            title=title,
            price=price,
            mrp=parse_price(offers.get("highPrice")),
            image_url=absolute_url(image, BASE),
            url=url,
            search_url=f"{BASE}{SEARCH_PATH}?q={url_query('hot wheels')}",
            url_verified=True,
            available=available,
            availability_source="json-ld",
            raw={"pin": location.pincode},
        )
