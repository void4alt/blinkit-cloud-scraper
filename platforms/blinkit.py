"""Blinkit connector.

Blinkit's own web client calls a JSON search endpoint. That endpoint is not a
public, documented API; it is unauthenticated but tied to a delivery outlet
(lat/lon + cookies). We use it politely, with a real browser UA, and we never
invent availability if it fails. If Blinkit changes the endpoint, this module
raises PlatformError and the rest of the radar keeps running.

To improve reliability, set BLINKIT_COOKIES from a logged-in blinkit.com
session in a serviceable area (see README).
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
import sys
import uuid
from typing import Any, Awaitable, Callable, Iterator, Mapping
from urllib.parse import urlparse

from config import Settings
from platforms.base import Location, PlatformConnector, ProductResult, ScanContext
from scanner.availability import (
    absolute_url,
    as_bool,
    clean_title,
    first_price,
)
from utils.errors import PlatformUnavailable
from utils.helpers import parse_cookie_header, parse_price, request_json, slugify, url_query

SEARCH_URLS = (
    "https://blinkit.com/v6/search/products",
    "https://blinkit.com/v1/layout/search",
)
BASE = "https://blinkit.com"
CANDIDATE_KEYS = {"products", "items", "snippets", "objects", "data", "response", "results"}
_SCRAPLING_SEMAPHORE = asyncio.Semaphore(1)
_FIRECRAWL_SEMAPHORE = asyncio.Semaphore(1)
_LAST_FIRECRAWL_CALL = 0.0

_NEGATIVE_STOCK_RE = re.compile(
    r"(?:back[\s_-]*soon|coming[\s_-]*soon|out[\s_-]*of[\s_-]*stock|"
    r"sold[\s_-]*out|currently[\s_-]*unavailable|unavailable|"
    r"notify(?:me|[\s_-]*me|\b)|restocking|(?:^|[^a-z])oos(?:[^a-z]|$)|"
    r"not[\s_-]*available|unserviceable|disabled)",
    re.I,
)
_POSITIVE_ATC_RE = re.compile(
    r"(?:\badd\b|add[\s_-]*to[\s_-]*cart|increment[\s_-]*cart[\s_-]*item|\batc\b)",
    re.I,
)
_ATC_DICT_KEYS = {"increment_cart_item", "add_to_cart", "atc", "add"}
_HTML_OOS_RE = re.compile(
    r"out of stock|sold out|back soon|coming soon|currently unavailable|"
    r"unavailable|notify me|\bnotify\b|restocking",
    re.I,
)
_HTML_ADD_RE = re.compile(r"\bADD\b", re.I)
_HTML_EXACT_ADD_RE = re.compile(r"(?:ADD|ADD\s+TO\s+CART)(?:\s*\+)?", re.I)

_NEG_BOOL_KEYS = (
    "is_sold_out",
    "isSoldOut",
    "sold_out",
    "soldOut",
    "out_of_stock",
    "outOfStock",
    "is_out_of_stock",
    "isOutOfStock",
    "oos",
    "is_oos",
    "disabled",
    "is_disabled",
    "isDisabled",
    "notify_me",
    "is_notify_me",
    "isNotifyMe",
    "coming_soon",
    "is_coming_soon",
    "back_soon",
    "is_back_soon",
)
_STRICT_POS_BOOL_KEYS = (
    "in_stock",
    "inStock",
    "isInStockAndReturnable",
    "is_in_stock",
    "can_add_to_cart",
    "is_buyable",
    "buyable",
)
_ALL_POS_BOOL_KEYS = _STRICT_POS_BOOL_KEYS + (
    "available",
    "is_available",
    "isAvailable",
    "isServiceable",
)
_INVENTORY_KEYS = (
    "inventory",
    "stock",
    "available_quantity",
    "availableQuantity",
    "inventory_count",
    "stock_count",
    "quantity",
    "qty",
)
_SIGNAL_FIELDS = (
    "meta",
    "inventory",
    "stock",
    "product_state",
    "state",
    "item_state",
    "status",
    "availability",
    "availability_info",
    "availability_status",
    "availability_text",
    "stock_status",
    "stockStatus",
    "stock_info",
    "inventory_info",
    "inventory_status",
    "cta",
    "cta_data",
    "cta_button",
    "atc_button",
    "button",
    "atc_action",
    "click_action",
    "cta_action",
    "action",
    "actions",
    "badge",
    "badges",
    "product_badges",
    "overlay",
    "overlay_badges",
    "overlay_text",
    "tag",
    "tags",
    "eta_tag",
    "label",
    "labels",
    "ribbon",
    "pill",
    "pills",
    "banner",
    "subtitle",
    "button_text",
)
_CTA_FIELDS = ("cta", "atc_action", "atc_button", "cta_button")
_NESTED_STOCK_KEYS = (
    "meta",
    "inventory",
    "stock",
    "inventory_info",
    "stock_info",
    "availability",
    "availability_info",
)
_SKIP_TEXT_KEYS = {"color", "bg_color", "text_color", "border_color", "font"}
_DORMANT_SIGNAL_KEYS = {
    "notify_me_data",
    "disabled_text",
    "oos_text",
    "secondary_cta",
    "variant_info",
    "buttons",
    "offer_tag",
    "subtext",
}
_SKIP_NEGATIVE_KEYS = _SKIP_TEXT_KEYS | _DORMANT_SIGNAL_KEYS


def _parse_numeric(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        s = value.strip()
        if re.fullmatch(r"-?\d+(?:\.\d+)?", s):
            try:
                return float(s)
            except ValueError:
                return None
    return None


def _iter_strings(value: Any, depth: int = 0) -> Iterator[str]:
    if depth > 6 or value is None:
        return
    if isinstance(value, str):
        s = value.strip()
        if s:
            yield s
    elif isinstance(value, dict):
        for k, v in value.items():
            if str(k) in _SKIP_NEGATIVE_KEYS:
                continue
            yield from _iter_strings(v, depth + 1)
    elif isinstance(value, list):
        for item in value:
            yield from _iter_strings(item, depth + 1)


def _has_negative_text(value: Any) -> bool:
    return any(_NEGATIVE_STOCK_RE.search(text) for text in _iter_strings(value))


def _has_atc_signal(value: Any, depth: int = 0) -> bool:
    if depth > 6 or value is None:
        return False
    if isinstance(value, str):
        return bool(_POSITIVE_ATC_RE.search(value))
    if isinstance(value, dict):
        for k, v in value.items():
            k_str = str(k)
            if k_str in _SKIP_TEXT_KEYS:
                continue
            if k_str.lower() in _ATC_DICT_KEYS and v:
                return True
            if _has_atc_signal(v, depth + 1):
                return True
        return False
    if isinstance(value, list):
        return any(_has_atc_signal(item, depth + 1) for item in value)
    return False


def _collect_containers(node: dict[str, Any], keys: tuple[str, ...]) -> list[dict[str, Any]]:
    containers: list[dict[str, Any]] = [node]
    for key in keys:
        nested = node.get(key)
        if isinstance(nested, dict):
            containers.append(nested)
            if key == "meta":
                for sub_key in _NESTED_STOCK_KEYS[1:]:
                    sub = nested.get(sub_key)
                    if isinstance(sub, dict):
                        containers.append(sub)
    return containers


def _inspect_node_flags(node: dict[str, Any]) -> tuple[bool, bool, str | None]:
    """Return (explicit_oos, has_positive_inventory, reason) from bool/inventory fields."""
    containers = _collect_containers(node, _NESTED_STOCK_KEYS + _CTA_FIELDS)

    has_positive_inventory = False
    for container in containers:
        for k in _NEG_BOOL_KEYS:
            if k in container and as_bool(container.get(k)) is True:
                return True, False, f"explicit_oos:{k}"
        for k in _ALL_POS_BOOL_KEYS:
            if k in container and as_bool(container.get(k)) is False:
                return True, False, f"explicit_oos:{k}"
        for k in _INVENTORY_KEYS:
            if k in container:
                num = _parse_numeric(container.get(k))
                if num is not None:
                    if num <= 0:
                        return True, False, f"explicit_oos:{k}"
                    has_positive_inventory = True
    return False, has_positive_inventory, None


def _blinkit_availability(node: dict[str, Any]) -> tuple[bool, str]:
    """Strictly determine Blinkit product availability.

    Back Soon / Coming Soon / Notify Me / Out of Stock / Unavailable / missing
    Add-to-Cart MUST never be marked available=True.
    """
    explicit_oos, has_positive_inventory, reason = _inspect_node_flags(node)
    if explicit_oos:
        return False, reason or "explicit_oos"

    for field in _SIGNAL_FIELDS:
        if field in node and _has_negative_text(node.get(field)):
            return False, f"explicit_oos:{field}"

    active_ctas = [(k, node.get(k)) for k in _CTA_FIELDS if node.get(k) is not None]
    if active_ctas:
        if any(_has_negative_text(val) for _, val in active_ctas):
            return False, "explicit_oos:cta"
        if any(_has_atc_signal(val) for _, val in active_ctas):
            return True, "blinkit_atc"
        return False, "no_atc_signal"

    stock_containers = _collect_containers(node, _NESTED_STOCK_KEYS)
    for container in stock_containers:
        state = str(container.get("product_state") or container.get("state") or "").strip().lower()
        if state in {"available", "in_stock", "instock"}:
            return True, "product_state"
    if has_positive_inventory:
        return True, "inventory"

    for container in stock_containers:
        for k in _STRICT_POS_BOOL_KEYS:
            if k in container and as_bool(container.get(k)) is True:
                return True, k
        stock_status = container.get("stock_status") or container.get("stockStatus")
        if stock_status is not None and as_bool(stock_status) is True:
            return True, "stock_status"

    return False, "no_stock_signal"


def _is_html_el_disabled(el: Any, root: Any) -> bool:
    cur = el
    while cur is not None:
        if hasattr(cur, "has_attr") and (
            cur.has_attr("disabled")
            or str(cur.get("aria-disabled", "")).strip().lower() == "true"
        ):
            return True
        if cur is root:
            break
        cur = getattr(cur, "parent", None)
    return False


def _html_card_available(card_el: Any) -> bool:
    """Return True only when an HTML card has an explicit ADD CTA and no OOS/Back-Soon text."""
    text = card_el.get_text(" ", strip=True)
    if _HTML_OOS_RE.search(text):
        return False
    for btn in card_el.find_all(
        lambda tag: tag.name == "button" or tag.get("role") == "button"
    ):
        if _is_html_el_disabled(btn, card_el):
            continue
        btn_text = btn.get_text(" ", strip=True)
        if (
            btn_text
            and len(btn_text) <= 24
            and _HTML_ADD_RE.search(btn_text)
            and not _HTML_OOS_RE.search(btn_text)
        ):
            return True
    for el in card_el.find_all(["div", "span"]):
        if _is_html_el_disabled(el, card_el) or el.find(["div", "button"]):
            continue
        el_text = el.get_text(" ", strip=True)
        if _HTML_EXACT_ADD_RE.fullmatch(el_text):
            return True
    return False


_BLINKIT_API_HEADER_ALLOWLIST = frozenset({
    "content-type",
    "auth_key",
    "app_client",
    "device_id",
    "rn_bundle_version",
    "app_version",
    "web_app_version",
    "session_uuid",
    "access_token",
})


def _build_api_headers(
    captured_headers: Mapping[str, str] | None,
    location: Location,
) -> dict[str, str]:
    """Filter captured Blinkit headers to allowlisted keys and apply location coords."""
    headers: dict[str, str] = {}
    if captured_headers:
        for k, v in captured_headers.items():
            key_low = str(k).strip().lower()
            if key_low in _BLINKIT_API_HEADER_ALLOWLIST and v is not None:
                val = str(v).strip()
                if val:
                    headers[key_low] = val
    headers.setdefault("content-type", "application/json")
    if location.has_coords:
        headers["lat"] = str(location.lat)
        headers["lon"] = str(location.lon)
    return headers


class BlinkitConnector(PlatformConnector):
    key = "blinkit"
    label = "Blinkit"
    status = "beta"
    requires_coords = True
    notes = (
        "Unofficial blinkit.com JSON search endpoint. Needs lat/lon and usually an "
        "outlet cookie for accurate per-PIN stock. Verify before trusting alerts."
    )

    def __init__(self, settings: Settings) -> None:
        super().__init__(settings)
        self._device_id = str(uuid.uuid4())
        self._cookies = parse_cookie_header(settings.blinkit_cookies)
        self.last_scrape_authoritative: bool = False

    @property
    def search_url(self) -> str:
        return f"{BASE}/s/?q={url_query('hot wheels')}"

    def _headers(self, location: Location) -> dict[str, str]:
        headers = {
            "accept": "application/json, text/plain, */*",
            "accept-language": "en-IN,en;q=0.9",
            "app_version": "3020000",
            "device_id": self._device_id,
            "lat": f"{location.lat}",
            "lon": f"{location.lon}",
            "user-agent": self.settings.http_user_agent,
            "referer": f"{BASE}/s/?q=hot%20wheels",
            "origin": BASE,
        }
        return headers

    def _cookie_jar(self, location: Location) -> dict[str, str]:
        jar = dict(self._cookies)
        jar.setdefault("gr_1_lat", str(location.lat))
        jar.setdefault("gr_1_lon", str(location.lon))
        if location.city:
            jar.setdefault("gr_1_locality", location.city)
        return jar

    async def search(
        self, query: str, location: Location, ctx: ScanContext
    ) -> list[ProductResult]:
        if getattr(self.settings, "blinkit_use_scrapling", True):
            try:
                products = await self._search_scrapling(query, location)
                self.mark_ok()
                return products
            except Exception as exc:
                self.logger.warning("scrapling blinkit search failed: %s; falling back", exc)

        if self.settings.scrapingdog_api_key:
            try:
                params: dict[str, str] = {
                    "api_key": self.settings.scrapingdog_api_key,
                    "query": query,
                    "pincode": location.pincode,
                }
                if location.has_coords:
                    params["lat"] = f"{location.lat}"
                    params["lon"] = f"{location.lon}"
                payload = await request_json(
                    ctx.client,
                    "GET",
                    "https://api.scrapingdog.com/blinkit/search",
                    platform=self.key,
                    limiter=ctx.limiter,
                    retries=self.settings.http_retries,
                    backoff_base=self.settings.backoff_base,
                    params=params,
                )
                products = list(self._parse(payload, location))
                self.mark_ok()
                return products
            except Exception as exc:
                self.logger.warning("scrapingdog blinkit failed: %s; falling back to direct", exc)

        if not location.has_coords:
            raise PlatformUnavailable(
                f"Blinkit needs coordinates for PIN {location.pincode}; "
                "add data/pincode_overrides.json entry or enable geocoding."
            )
        headers = self._headers(location)
        cookies = self._cookie_jar(location)
        payload: Any | None = None
        last_error: Exception | None = None
        for url in SEARCH_URLS:
            try:
                payload = await request_json(
                    ctx.client,
                    "GET",
                    url,
                    platform=self.key,
                    limiter=ctx.limiter,
                    retries=self.settings.http_retries,
                    backoff_base=self.settings.backoff_base,
                    headers=headers,
                    cookies=cookies,
                    params={"q": query},
                )
                break
            except Exception as exc:  # endpoint shape changed -> try the fallback
                last_error = exc
                self.logger.debug("blinkit endpoint %s failed: %s", url, exc)
        if payload is None:
            self.mark_error(str(last_error))
            raise PlatformUnavailable(str(last_error) if last_error else "blinkit failed")

        products = list(self._parse(payload, location))
        self.mark_ok()
        return products

    async def _search_firecrawl(
        self, query: str, location: Location, ctx: ScanContext
    ) -> list[ProductResult]:
        import re
        from bs4 import BeautifulSoup
        from scanner.product_matcher import is_hot_wheels

        cookies = f"gr_1_lat={location.lat}; gr_1_lon={location.lon};"
        if location.city:
            cookies += f" gr_1_locality={location.city};"

        headers = {
            "Authorization": f"Bearer {self.settings.firecrawl_api_key}",
            "Content-Type": "application/json",
        }
        body = {
            "url": f"{BASE}/s/?q={url_query(query)}",
            "formats": ["html"],
            "waitFor": 3000,
            "timeout": 60000,
            "headers": {
                "Cookie": cookies,
                "lat": str(location.lat),
                "lon": str(location.lon),
            },
        }

        import time
        global _LAST_FIRECRAWL_CALL

        async with _FIRECRAWL_SEMAPHORE:
            now = time.monotonic()
            elapsed = now - _LAST_FIRECRAWL_CALL
            if elapsed < 6.5:
                await asyncio.sleep(6.5 - elapsed)
            _LAST_FIRECRAWL_CALL = time.monotonic()

            resp = None
            for attempt in range(2):
                resp = await ctx.client.post(
                    "https://api.firecrawl.dev/v1/scrape",
                    json=body,
                    headers=headers,
                    timeout=65.0,
                )
                if resp.status_code == 429:
                    retry_after = 8.0
                    try:
                        retry_after = float(resp.json().get("retry_after_seconds", 8.0))
                    except Exception:
                        pass
                    if attempt == 0:
                        self.logger.info("Firecrawl 429 rate limit hit, backing off %.1fs...", retry_after)
                        await asyncio.sleep(retry_after + 1.0)
                        _LAST_FIRECRAWL_CALL = time.monotonic()
                        continue
                    else:
                        raise PlatformUnavailable("Firecrawl rate limit exceeded (HTTP 429)")

                if resp.status_code != 200:
                    err_text = resp.text
                    if "credit" in err_text.lower() or resp.status_code == 402:
                        msg = f"Firecrawl: credits exhausted ({resp.status_code})"
                        self.mark_error(msg)
                        raise PlatformUnavailable(msg)
                    raise PlatformUnavailable(f"Firecrawl HTTP {resp.status_code}: {err_text[:200]}")
                break

        if resp is None:
            return []

        data = resp.json()
        html = data.get("data", {}).get("html", "")
        if not html:
            return []

        soup = BeautifulSoup(html, "html.parser")
        results: list[ProductResult] = []
        seen: set[str] = set()

        # 1. Parse modern Blinkit numeric-id product cards (id="1404255")
        cards = soup.find_all(id=re.compile(r"^\d+$"))
        for c in cards:
            pid = str(c.get("id") or "").strip()
            if not pid or pid in seen:
                continue
            seen.add(pid)

            text = c.get_text(" | ", strip=True)
            title = None
            for d in c.find_all(["div", "span"]):
                if d.find("div"):
                    continue
                t = d.get_text(strip=True)
                if is_hot_wheels(t) and not t.lower().startswith("showing") and len(t) > 10:
                    title = clean_title(t)
                    break
            if not title:
                continue

            m_p = re.search(r"₹\s*([0-9,]+)", text)
            price = float(m_p.group(1).replace(",", "")) if m_p else 179.0
            avail = _html_card_available(c)
            slug = slugify(title)
            full_url = f"{BASE}/prn/{slug}/prid/{pid}"

            img_elem = c.find("img")
            img_url = img_elem.get("src") if img_elem else None

            results.append(
                ProductResult(
                    platform=self.key,
                    product_id=pid,
                    title=title,
                    price=price,
                    mrp=price,
                    available=avail,
                    url=full_url,
                    search_url=f"{BASE}/s/?q=hot+wheels",
                    url_verified=True,
                    image_url=img_url,
                )
            )

        # 2. Fallback to anchor tags if no numeric-id cards matched
        if not results:
            links = soup.find_all("a", href=re.compile(r"/prn/|/prid/"))
            for a in links:
                href = a.get("href", "")
                m_id = re.search(r"prid/(\d+)", href)
                product_id = m_id.group(1) if m_id else href
                if product_id in seen:
                    continue
                seen.add(product_id)

                title_elem = a.find(class_=re.compile(r"tw-line-clamp|title", re.I)) or a.find("div")
                title = clean_title(title_elem.get_text(strip=True) if title_elem else a.get_text(strip=True))
                if not is_hot_wheels(title):
                    continue

                text = a.get_text()
                m_price = re.search(r"₹\s*([0-9,]+)", text)
                price = float(m_price.group(1).replace(",", "")) if m_price else 179.0

                avail = _html_card_available(a)
                full_url = f"{BASE}{href}" if href.startswith("/") else href

                img_elem = a.find("img")
                img_url = img_elem.get("src") if img_elem else None

                results.append(
                    ProductResult(
                        platform=self.key,
                        product_id=str(product_id),
                        title=title,
                        price=price,
                        mrp=price,
                        available=avail,
                        url=full_url,
                        search_url=f"{BASE}/s/?q=hot+wheels",
                        url_verified=True,
                        image_url=img_url,
                    )
                )

        if results:
            self.mark_ok()
        return results

    async def _search_scrapling(
        self, query: str, location: Location
    ) -> list[ProductResult]:
        batch = await self.search_many_scrapling(query, [location], delay_seconds=0.0)
        products, authoritative, err = batch[location.pincode]
        self.last_scrape_authoritative = authoritative
        if err:
            raise PlatformUnavailable(err)
        return products

    @staticmethod
    def _build_scrapling_results(
        self_or_cls: "BlinkitConnector",
        location: Location,
        captured_payloads: list[Any],
        raw_items: list[dict[str, Any]],
        *,
        cf_blocked: bool,
        has_search_json: bool,
    ) -> tuple[list[ProductResult], bool, str | None]:
        from scanner.product_matcher import is_hot_wheels

        if cf_blocked or (not captured_payloads and not raw_items):
            return [], False, "blinkit: Cloudflare challenge or empty response"

        results: list[ProductResult] = []
        seen: set[str] = set()

        if captured_payloads:
            for payload in captured_payloads:
                for item in self_or_cls._parse(payload, location):
                    if is_hot_wheels(item.title) and item.product_id not in seen:
                        seen.add(item.product_id)
                        results.append(item)
            if results or has_search_json:
                return results, True, None
            if not raw_items:
                return [], False, "blinkit: Cloudflare challenge or empty response"

        for item in raw_items:
            title = clean_title(item.get("title", ""))
            if not title or "showing results for" in title.lower() or not is_hot_wheels(title):
                continue
            raw_prid = str(item.get("prid") or "").strip()
            pid = raw_prid if raw_prid.isdigit() else slugify(title)
            if pid in seen:
                continue
            seen.add(pid)
            raw_price = item.get("price")
            price = parse_price(raw_price) if raw_price is not None else None
            cta_text = str(item.get("cta_text") or "")
            avail = bool(item.get("available", False)) and not bool(
                _NEGATIVE_STOCK_RE.search(cta_text)
            )
            results.append(
                ProductResult(
                    platform=self_or_cls.key,
                    product_id=pid,
                    title=title,
                    price=price,
                    available=avail,
                    url=f"{BASE}/prn/{slugify(title)}/prid/{pid}",
                    url_verified=raw_prid.isdigit(),
                    image_url=item.get("image"),
                    raw=item,
                )
            )
        return results, False, None

    _build_api_headers = staticmethod(_build_api_headers)

    async def _poll_api_pages(
        self,
        query: str,
        location: Location,
        headers: dict[str, str],
        post_data: str | None,
        requester: Callable[[str, dict[str, str], str], Awaitable[dict[str, Any]]],
        *,
        max_pages: int = 4,
        page_delay: float = 0.0,
        rate_limit_backoff: float = 0.0,
    ) -> tuple[list[Any], bool, str | None]:
        """Poll Blinkit /v1/layout/search pages via an async requester."""
        from scanner.product_matcher import is_hot_wheels

        current_url = f"{BASE}/v1/layout/search?q={url_query(query)}&search_type=type_to_search"
        current_body = post_data if (post_data is not None and post_data != "") else "{}"
        req_headers = dict(headers)
        payloads: list[Any] = []

        for page_num in range(1, max_pages + 1):
            resp = await requester(current_url, req_headers, current_body)
            if isinstance(resp, dict) and resp.get("status") == 429 and rate_limit_backoff > 0:
                await asyncio.sleep(rate_limit_backoff)
                req_headers["session_uuid"] = str(uuid.uuid4())
                req_headers["device_id"] = secrets.token_hex(8)
                resp = await requester(current_url, req_headers, current_body)
            if not isinstance(resp, dict):
                return [], False, "blinkit: invalid API response"

            try:
                status = int(resp.get("status", 0))
            except (TypeError, ValueError):
                status = 0

            raw_text = resp.get("text")
            text_str = raw_text if isinstance(raw_text, str) else ""
            text_low = text_str.strip().lower()
            is_challenge = (
                "just a moment" in text_low
                or "attention required" in text_low
                or "you have been blocked" in text_low
                or "cf-browser-verification" in text_low
                or text_low.startswith("<!doctype")
                or text_low.startswith("<html")
            )
            if status in (403, 429) or is_challenge:
                return [], True, f"blinkit: HTTP {status or 'challenge'} Cloudflare/rate-limit block"
            if status == 400:
                return [], False, "blinkit: unserviceable / HTTP 400"
            if not (200 <= status < 300):
                detail = resp.get("error")
                suffix = f" ({detail})" if status == 0 and detail else ""
                return [], False, f"blinkit: HTTP {status} API error{suffix}"

            if "json" in resp and resp["json"] is not None:
                payload = resp["json"]
            else:
                try:
                    payload = json.loads(text_str)
                except (TypeError, ValueError, json.JSONDecodeError):
                    return [], False, "blinkit: invalid JSON response"

            if not isinstance(payload, dict):
                return [], False, "blinkit: invalid JSON payload"

            payloads.append(payload)

            page_items = list(self._parse(payload, location))
            if page_num > 1 and not any(is_hot_wheels(item.title) for item in page_items):
                break

            resp_obj = payload.get("response") if isinstance(payload.get("response"), dict) else payload
            pagination = resp_obj.get("pagination") if isinstance(resp_obj, dict) else None
            raw_next = pagination.get("next_url") if isinstance(pagination, dict) else None
            if not raw_next or page_num >= max_pages:
                break

            next_str = str(raw_next).strip()
            resolved_next = absolute_url(next_str, BASE)
            if resolved_next is None and not next_str.startswith(("http://", "https://", "//", "/")):
                resolved_next = f"{BASE}/{next_str.lstrip('/')}"
            if not resolved_next:
                break
            parsed_next = urlparse(resolved_next)
            if (
                parsed_next.scheme not in {"http", "https"}
                or not parsed_next.netloc.endswith("blinkit.com")
                or resolved_next == current_url
            ):
                break

            postback_params = payload.get("postback_params")
            if postback_params is None and isinstance(resp_obj, dict):
                postback_params = resp_obj.get("postback_params")
            if postback_params is None and isinstance(pagination, dict):
                postback_params = pagination.get("postback_params")

            current_body = json.dumps(postback_params or {})
            current_url = resolved_next
            if page_delay > 0:
                await asyncio.sleep(page_delay)

        return payloads, False, None

    async def search_many_scrapling(
        self,
        query: str,
        locations: Sequence[Location],
        *,
        delay_seconds: float = 0.55,
        batch_size: int = 0,
        rotate_every: int = 6,
    ) -> dict[str, tuple[list[ProductResult], bool, str | None]]:
        if not locations:
            return {}
        locs = list(locations)
        chunk_len = int(batch_size or 0)
        if chunk_len > 0 and len(locs) > chunk_len:
            all_outcomes: dict[str, tuple[list[ProductResult], bool, str | None]] = {}
            for start in range(0, len(locs), chunk_len):
                chunk = locs[start : start + chunk_len]
                chunk_res = await self.search_many_scrapling(
                    query,
                    chunk,
                    delay_seconds=delay_seconds,
                    batch_size=0,
                    rotate_every=rotate_every,
                )
                all_outcomes.update(chunk_res)
                # Fast-abort remaining chunks only if the initial browser load itself hit Cloudflare challenge
                if start == 0 and all(
                    err == "blinkit: Cloudflare challenge or empty response"
                    for _, _, err in chunk_res.values()
                ):
                    for rest in locs[start + chunk_len :]:
                        all_outcomes[rest.pincode] = (
                            [],
                            False,
                            "blinkit: Cloudflare challenge or empty response",
                        )
                    break

            any_ok = any(err is None for _, _, err in all_outcomes.values())
            self.last_scrape_authoritative = any(
                auth for _, auth, err in all_outcomes.values() if err is None
            )
            if any_ok:
                self.mark_ok()
            return all_outcomes
        try:
            from scrapling import StealthyFetcher
            from scrapling.engines.camo import CamoufoxEngine
            if not getattr(CamoufoxEngine, "_allow_webgl_patched", False):
                _orig_get_opts = CamoufoxEngine._get_camoufox_options

                def _patched_get_opts(engine_self: Any) -> dict[str, Any]:
                    opts = _orig_get_opts(engine_self)
                    opts.pop("allow_webgl", None)
                    return opts

                CamoufoxEngine._get_camoufox_options = _patched_get_opts
                CamoufoxEngine._allow_webgl_patched = True
        except ImportError:
            raise PlatformUnavailable("scrapling is not installed")
        except Exception:
            pass

        outcomes: dict[str, tuple[list[ProductResult], bool, str | None]] = {}
        captured_payloads: list[Any] = []
        has_search_json = False
        api_template: dict[str, Any] | None = None

        async def is_blocked_page(page: Any) -> tuple[bool, bool]:
            """Return (is_challenge, is_hard_block)."""
            title_low = (await page.title() or "").lower()
            if "just a moment" in title_low or "attention required" in title_low:
                return True, False
            try:
                body_low = (await page.evaluate("() => (document.body ? document.body.innerText.slice(0, 600) : '')") or "").lower()
                if "you have been blocked" in body_low or "page you are trying to access has blocked you" in body_low:
                    return True, True
            except Exception:
                pass
            return False, False

        async def apply_location(page: Any, location: Location) -> None:
            if not location.has_coords:
                return
            try:
                await page.context.set_geolocation({"latitude": location.lat, "longitude": location.lon})
                await page.context.grant_permissions(["geolocation"])
            except Exception:
                pass

            loc_data = json.dumps({
                "coords": {
                    "isDefault": False,
                    "lat": location.lat,
                    "lon": location.lon,
                    "locality": location.city or "India",
                    "cityName": location.city or "India",
                }
            })
            try:
                await page.evaluate('(data) => { localStorage.setItem("location", data); }', loc_data)
            except Exception:
                pass

            cookies = [
                {"name": "gr_1_lat", "value": str(location.lat), "domain": ".blinkit.com", "path": "/"},
                {"name": "gr_1_lon", "value": str(location.lon), "domain": ".blinkit.com", "path": "/"},
                {"name": "gr_1_locality", "value": location.city or "India", "domain": ".blinkit.com", "path": "/"},
            ]
            await page.context.add_cookies(cookies)

        async def on_request(req: Any) -> None:
            nonlocal api_template
            if api_template is not None:
                return
            method = str(getattr(req, "method", "") or "").upper()
            req_url = str(getattr(req, "url", "") or "")
            if method != "POST" or "/v1/layout/search" not in req_url:
                return

            raw_headers: dict[str, str] = {}
            all_headers = getattr(req, "all_headers", None)
            if callable(all_headers):
                try:
                    maybe = all_headers()
                    raw_headers = await maybe if asyncio.iscoroutine(maybe) else maybe
                except Exception:
                    raw_headers = {}
            if not raw_headers:
                hdrs = getattr(req, "headers", None)
                if isinstance(hdrs, dict):
                    raw_headers = dict(hdrs)

            raw_post_data = getattr(req, "post_data", None)
            is_paginated = "offset=" in req_url or "page_index=" in req_url
            if is_paginated:
                post_data = "{}"
            elif isinstance(raw_post_data, str):
                post_data = raw_post_data
            elif raw_post_data is not None:
                post_data = json.dumps(raw_post_data)
            else:
                post_data = "{}"

            api_template = {
                "headers": {str(k).lower(): str(v) for k, v in raw_headers.items() if v is not None},
                "post_data": post_data,
            }

        async def on_response(res: Any) -> None:
            nonlocal has_search_json
            status = getattr(res, "status", 200)
            if isinstance(status, int) and not (200 <= status < 300):
                return
            url_lower = (res.url or "").lower()
            ctype = (res.headers.get("content-type") or "").lower()
            if ("search" in url_lower or "layout" in url_lower) and "json" in ctype:
                try:
                    captured_payloads.append(await res.json())
                    if "search" in url_lower:
                        has_search_json = True
                except Exception:
                    pass

        async def extract_all(page: Any) -> Any:
            nonlocal has_search_json
            is_chal, hard_block = await is_blocked_page(page)
            if is_chal:
                if hard_block:
                    print("❌ Cloudflare IP block detected on Blinkit; aborting fast.")
                else:
                    print(f"❌ Cloudflare challenge detected on Blinkit: title={await page.title()}")
                for loc in locations:
                    outcomes[loc.pincode] = ([], False, "blinkit: Cloudflare challenge or empty response")
                return page

            page.on("request", on_request)
            page.on("response", on_response)

            for _ in range(2):
                if api_template is not None:
                    break
                await page.wait_for_timeout(200)
            if api_template is None:
                try:
                    await page.evaluate("() => { window.scrollTo(0, document.body ? document.body.scrollHeight : 0); }")
                    for _ in range(6):
                        if api_template is not None:
                            break
                        await page.wait_for_timeout(200)
                except Exception:
                    pass

            consecutive_blocks = 0
            rot_sid: str | None = None
            rot_dev: str | None = None

            for idx, location in enumerate(locations):
                if consecutive_blocks >= 2:
                    outcomes[location.pincode] = ([], False, "blinkit: Cloudflare block abort")
                    continue

                await apply_location(page, location)

                if api_template is not None:
                    if rotate_every > 0 and idx > 0 and idx % rotate_every == 0:
                        rot_sid = str(uuid.uuid4())
                        rot_dev = secrets.token_hex(8)
                    api_headers = _build_api_headers(api_template.get("headers"), location)
                    if rot_sid:
                        api_headers["session_uuid"] = rot_sid
                    if rot_dev:
                        api_headers["device_id"] = rot_dev

                    async def page_requester(
                        req_url: str,
                        req_headers: dict[str, str],
                        req_body: str,
                    ) -> dict[str, Any]:
                        return await page.evaluate(
                            """async ({ url, headers, body }) => {
                                try {
                                    const res = await fetch(url, {
                                        method: 'POST',
                                        credentials: 'include',
                                        headers,
                                        body,
                                    });
                                    const text = await res.text();
                                    return { status: res.status, ok: res.ok, text };
                                } catch (err) {
                                    return { status: 0, ok: false, text: '', error: String(err) };
                                }
                            }""",
                            {"url": req_url, "headers": req_headers, "body": req_body},
                        )

                    payloads, cf_blocked, api_err = await self._poll_api_pages(
                        query,
                        location,
                        api_headers,
                        api_template.get("post_data"),
                        page_requester,
                        page_delay=0.35 if delay_seconds > 0 else 0.0,
                        rate_limit_backoff=6.0 if delay_seconds > 0 else 0.0,
                    )
                    if api_err is not None:
                        outcomes[location.pincode] = ([], False, api_err)
                        if cf_blocked:
                            consecutive_blocks += 1
                    else:
                        outcomes[location.pincode] = self._build_scrapling_results(
                            self,
                            location,
                            payloads,
                            [],
                            cf_blocked=False,
                            has_search_json=True,
                        )
                        consecutive_blocks = 0
                else:
                    captured_payloads.clear()
                    has_search_json = False
                    await page.reload()

                    is_chal_reload, _ = await is_blocked_page(page)
                    if is_chal_reload:
                        consecutive_blocks += 1
                        outcomes[location.pincode] = ([], False, "blinkit: Cloudflare challenge or empty response")
                        continue

                    try:
                        await page.wait_for_selector('div.tw-line-clamp-2', timeout=6000)
                    except Exception:
                        pass

                    is_chal_after, _ = await is_blocked_page(page)
                    if is_chal_after:
                        consecutive_blocks += 1
                        outcomes[location.pincode] = ([], False, "blinkit: Cloudflare challenge or empty response")
                        continue

                    try:
                        prev_height = await page.evaluate("() => (document.body ? document.body.scrollHeight : 0)")
                    except Exception:
                        prev_height = 0
                    for _ in range(3):
                        try:
                            await page.evaluate("() => { window.scrollTo(0, document.body.scrollHeight); }")
                            await page.wait_for_timeout(600)
                            new_height = await page.evaluate("() => (document.body ? document.body.scrollHeight : 0)")
                            if new_height <= prev_height:
                                break
                            prev_height = new_height
                        except Exception:
                            break

                    raw_items: list[dict[str, Any]] = []
                    if not captured_payloads or not has_search_json:
                        data = await page.evaluate(
                            """() => {
                                const titles = Array.from(document.querySelectorAll('div.tw-line-clamp-2'));
                                const list = [];
                                const seen = new Set();
                                for (const t of titles) {
                                    const title = (t.innerText || '').trim();
                                    if (!title || seen.has(title)) continue;
                                    seen.add(title);

                                    let prid = null;
                                    let pridEl = null;
                                    let cur = t.parentElement;
                                    while (cur && cur !== document.body) {
                                        const cid = (cur.getAttribute('id') || '').trim();
                                        if (/^\\d+$/.test(cid)) {
                                            prid = cid;
                                            pridEl = cur;
                                            break;
                                        }
                                        if (!pridEl && cur.tagName === 'A') {
                                            const href = cur.getAttribute('href') || '';
                                            const hm = href.match(/\\/prid\\/(\\d+)/);
                                            if (hm) {
                                                prid = hm[1];
                                                pridEl = cur;
                                                break;
                                            }
                                        }
                                        cur = cur.parentElement;
                                    }

                                    let card = pridEl || t.parentElement;
                                    while (
                                        card &&
                                        card.parentElement &&
                                        card.parentElement !== document.body &&
                                        !card.innerText.includes('₹') &&
                                        card.parentElement.querySelectorAll('div.tw-line-clamp-2').length <= 1
                                    ) {
                                        card = card.parentElement;
                                    }
                                    if (!prid && card) {
                                        const link = card.querySelector('a[href*="/prid/"]');
                                        if (link) {
                                            const hm = (link.getAttribute('href') || '').match(/\\/prid\\/(\\d+)/);
                                            if (hm) prid = hm[1];
                                        }
                                    }

                                    const text = card ? (card.innerText || '') : '';
                                    const m = text.match(/₹\\s*([0-9,]+(?:\\.[0-9]{1,2})?)/);
                                    const parsedPrice = m ? parseFloat(m[1].replace(/,/g, '')) : null;
                                    const price = (parsedPrice !== null && !Number.isNaN(parsedPrice) && parsedPrice > 0) ? parsedPrice : null;

                                    let img = null;
                                    if (card) {
                                        const imgs = Array.from(card.querySelectorAll('img')).map(i => i.src);
                                        const prodImg = imgs.find(s => s && !s.includes('eta-icons'));
                                        img = prodImg || (imgs.length ? imgs[0] : null);
                                    }
                                    const isOOS = /out of stock|sold out|coming soon|back soon|currently unavailable|unavailable|notify me|\\bnotify\\b|restocking/i.test(text);
                                    let hasAdd = false;
                                    let ctaText = '';
                                    if (card && !isOOS) {
                                        const isDisabled = (el) => !!(
                                            el.disabled ||
                                            el.hasAttribute('disabled') ||
                                            (el.getAttribute('aria-disabled') || '').toLowerCase() === 'true' ||
                                            el.closest('[disabled], [aria-disabled="true"], button:disabled')
                                        );
                                        const btns = Array.from(card.querySelectorAll('button, [role="button"]'));
                                        for (const el of btns) {
                                            if (isDisabled(el)) continue;
                                            const t = (el.innerText || el.textContent || '').trim();
                                            if (!t) continue;
                                            if (/out of stock|sold out|coming soon|back soon|currently unavailable|unavailable|notify|restocking/i.test(t)) {
                                                ctaText = t;
                                                hasAdd = false;
                                                break;
                                            }
                                            if (t.length <= 24 && /\\bADD\\b/i.test(t)) {
                                                ctaText = t;
                                                hasAdd = true;
                                                break;
                                            }
                                        }
                                        if (!hasAdd && !ctaText) {
                                            const leaves = Array.from(card.querySelectorAll('div, span'));
                                            for (const el of leaves) {
                                                if (isDisabled(el) || el.querySelector('div, button')) continue;
                                                const t = (el.innerText || el.textContent || '').trim();
                                                if (/^(?:ADD|ADD\\s+TO\\s+CART)(?:\\s*\\+)?$/i.test(t)) {
                                                    ctaText = t;
                                                    hasAdd = true;
                                                    break;
                                                }
                                            }
                                        }
                                    }
                                    const avail = !isOOS && hasAdd;

                                    list.push({ prid: prid, title: title, price: price, available: avail, cta_text: ctaText, image: img });
                                }
                                return list;
                            }"""
                        )
                        if data and isinstance(data, list):
                            raw_items.extend(data)

                    title_str = await page.title()
                    print(f"DEBUG [{location.pincode}]: url={page.url}, title={title_str}, captured={len(captured_payloads)}, dom_items={len(raw_items)}")
                    outcomes[location.pincode] = self._build_scrapling_results(
                        self,
                        location,
                        list(captured_payloads),
                        raw_items,
                        cf_blocked=False,
                        has_search_json=has_search_json,
                    )
                    # Empty/unserviceable PINs (with normal Blinkit page title) must NOT abort remaining PINs.
                    consecutive_blocks = 0

                if delay_seconds > 0 and idx < len(locations) - 1:
                    await asyncio.sleep(delay_seconds)
            return page

        url = f"{BASE}/s/?q={url_query(query)}"
        timeout_ms = max(35000, int(getattr(self.settings, "request_timeout", 35.0) * 1000))
        headless_mode = "virtual" if sys.platform.startswith("linux") else True

        proxy_url = os.environ.get("BLINKIT_PROXY")
        if proxy_url and proxy_url.strip().lower() in {"none", "direct", "off"}:
            proxy_url = ""
        elif not proxy_url and sys.platform.startswith("linux"):
            import socket
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.settimeout(0.5)
            if sock.connect_ex(("127.0.0.1", 40000)) == 0:
                proxy_url = "socks5://127.0.0.1:40000"
            sock.close()

        fetch_kwargs: dict[str, Any] = {
            "headless": headless_mode,
            "page_action": extract_all,
            "timeout": timeout_ms,
            "disable_resources": False,
            "humanize": True,
        }
        if proxy_url:
            fetch_kwargs["proxy"] = proxy_url
            fetch_kwargs["geoip"] = True

        async with _SCRAPLING_SEMAPHORE:
            response = None
            for attempt in range(2):
                try:
                    response = await StealthyFetcher.async_fetch(url, **fetch_kwargs)
                    break
                except Exception:
                    if attempt >= 1:
                        raise
                    outcomes.clear()
                    captured_payloads.clear()
                    has_search_json = False
                    api_template = None
                    await asyncio.sleep(1.0)

        if getattr(response, "cookies", None) and isinstance(response.cookies, dict):
            self._cookies.update(response.cookies)

        for loc in locations:
            if loc.pincode not in outcomes:
                outcomes[loc.pincode] = ([], False, "blinkit: Cloudflare challenge or empty response")

        any_ok = any(err is None for _, _, err in outcomes.values())
        self.last_scrape_authoritative = any(auth for _, auth, err in outcomes.values() if err is None)
        if any_ok:
            self.mark_ok()
        return outcomes

    def _parse(self, payload: Any, location: Location) -> Iterator[ProductResult]:
        seen: set[str] = set()
        for node in self._walk(payload):
            raw_name = (
                node.get("name")
                or node.get("product_name")
                or node.get("display_name")
                or node.get("title")
            )
            if isinstance(raw_name, dict):
                raw_name = raw_name.get("text") or raw_name.get("title") or ""
            title = clean_title(str(raw_name or ""))
            if not title or "showing results for" in title.lower():
                continue

            identity = node.get("identity")
            product_id = (
                (identity if isinstance(identity, (str, int)) else (identity or {}).get("id"))
                or node.get("product_id")
                or node.get("id")
                or node.get("prid")
                or node.get("productId")
            )
            if not product_id:
                continue
            product_id = str(product_id).strip()
            if not product_id or product_id in seen:
                continue
            seen.add(product_id)

            price_node = dict(node)
            for k in ("price", "discounted_price", "offer_price", "selling_price", "normal_price", "mrp"):
                v = price_node.get(k)
                if isinstance(v, dict):
                    price_node[k] = v.get("text") or v.get("value")
            price = first_price(
                price_node,
                ("price", "discounted_price", "offer_price", "selling_price", "normal_price", "mrp"),
            )
            mrp = first_price(price_node, ("mrp", "maximum_retail_price", "strike_off_price"))
            # Strict stock & availability check for Blinkit:
            available, source = _blinkit_availability(node)

            url = None
            share_url = node.get("share_url") or node.get("url")
            if isinstance(share_url, str) and (
                share_url.startswith("http://")
                or share_url.startswith("https://")
                or share_url.startswith("/")
            ):
                url = absolute_url(share_url, BASE)
            if not url:
                url = f"{BASE}/prn/{slugify(title)}/prid/{product_id}"

            img_val = node.get("image_url") or node.get("image") or node.get("imageUrl")
            if isinstance(img_val, dict):
                img_val = img_val.get("url") or img_val.get("src")
            image = absolute_url(img_val, BASE)

            yield ProductResult(
                platform=self.key,
                product_id=product_id,
                title=title,
                price=price,
                mrp=mrp,
                image_url=image,
                url=url,
                search_url=f"{BASE}/s/?q={url_query('hot wheels')}",
                url_verified=True,
                available=available,
                availability_source=source,
                raw={"pin": location.pincode},
            )

    def _walk(self, node: Any, depth: int = 0) -> Iterator[dict[str, Any]]:
        if depth > 8:
            return
        if isinstance(node, dict):
            if "name" in node and any(
                key in node
                for key in ("price", "mrp", "id", "product_id", "prid", "inventory", "identity", "normal_price")
            ):
                yield node
            for key, value in node.items():
                if key in CANDIDATE_KEYS:
                    yield from self._walk(value, depth + 1)
        elif isinstance(node, list):
            for entry in node:
                yield from self._walk(entry, depth + 1)
