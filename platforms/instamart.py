"""Swiggy Instamart connector.

Uses the anonymous search endpoint behind swiggy.com/instamart with lat/lng
headers. Instamart requires a browser session cookie more often than the other
stores; set INSTAMART_COOKIES if you see 401/403. This is unofficial and may
change without notice — failures are surfaced, never converted into "out of
stock".
"""
from __future__ import annotations

from typing import Any, Iterator

from config import Settings
from platforms.base import Location, PlatformConnector, ProductResult, ScanContext
from scanner.availability import (
    absolute_url,
    clean_title,
    extract_availability,
    first_price,
    rupees_from_paise,
)
from utils.errors import PlatformUnavailable
from utils.helpers import parse_cookie_header, request_json, url_query

BASE = "https://www.swiggy.com"
API = "https://www.swiggy.com/api/instamart/search/v2"
MEDIA = "https://instamart-media-assets.swiggy.com/swiggy/image/upload/fl_lossy,f_auto,q_auto"
CANDIDATE_KEYS = {"data", "products", "items", "widgets", "cards", "sections", "results"}


class InstamartConnector(PlatformConnector):
    key = "instamart"
    label = "Swiggy Instamart"
    status = "beta"
    requires_coords = True
    notes = (
        "Unofficial Swiggy Instamart search endpoint. lat/lng headers required; "
        "INSTAMART_COOKIES usually needed. Prices in paise."
    )

    def __init__(self, settings: Settings) -> None:
        super().__init__(settings)
        self._cookies = parse_cookie_header(settings.instamart_cookies)

    def _headers(self, location: Location) -> dict[str, str]:
        headers = {
            "accept": "application/json, text/plain, */*",
            "content-type": "application/json",
            "lat": f"{location.lat}",
            "lng": f"{location.lon}",
            "user-agent": self.settings.http_user_agent,
            "origin": BASE,
            "referer": f"{BASE}/instamart",
        }
        return headers

    async def search(
        self, query: str, location: Location, ctx: ScanContext
    ) -> list[ProductResult]:
        if not location.has_coords:
            raise PlatformUnavailable(
                f"Instamart needs coordinates for PIN {location.pincode}; add a PIN override."
            )
        body = {
            "query": query,
            "pageType": "INSTAMART_SEARCH_PAGE",
            "age": 0,
            "pageNumber": 0,
            "isPreSearchTag": False,
        }
        payload = await request_json(
            ctx.client,
            "POST",
            API,
            platform=self.key,
            limiter=ctx.limiter,
            retries=self.settings.http_retries,
            backoff_base=self.settings.backoff_base,
            headers=self._headers(location),
            cookies=self._cookies,
            json=body,
        )
        products = list(self._parse(payload, location))
        self.mark_ok()
        return products

    def _parse(self, payload: Any, location: Location) -> Iterator[ProductResult]:
        seen: set[str] = set()
        for node in self._walk(payload):
            title = clean_title(node.get("name") or node.get("displayName") or node.get("title"))
            product_id = node.get("id") or node.get("itemId") or node.get("productId")
            if not title or product_id in (None, ""):
                continue
            product_id = str(product_id).strip()
            if product_id in seen:
                continue
            seen.add(product_id)

            price = rupees_from_paise(
                first_price(node, ("price", "discountedPrice", "offerPrice", "finalPrice"))
            )
            if price is None:
                variants = node.get("variants")
                if isinstance(variants, list) and variants and isinstance(variants[0], dict):
                    price = rupees_from_paise(first_price(variants[0], ("price", "mrp", "offerPrice")))
            mrp = rupees_from_paise(first_price(node, ("mrp", "strikeOffPrice", "maxPrice")))

            available, source = extract_availability(node)
            if available is None and isinstance(node.get("variants"), list):
                for variant in node["variants"]:
                    if isinstance(variant, dict):
                        variant_available, variant_source = extract_availability(variant)
                        if variant_available is not None:
                            available, source = variant_available, variant_source
                            break
            if available is None:
                available, source = True, "search-result"

            image = None
            image_id = node.get("imageId") or node.get("image_id")
            if image_id:
                image = f"{MEDIA}/{image_id}"
            else:
                image = absolute_url(node.get("imageUrl") or node.get("image"), BASE)

            url = absolute_url(
                node.get("deeplink") or node.get("shareUrl") or node.get("url"), BASE
            )
            if not url:
                url = f"{BASE}/instamart/search?query={url_query('hot wheels')}"
            yield ProductResult(
                platform=self.key,
                product_id=product_id,
                title=title,
                price=price,
                mrp=mrp,
                image_url=image,
                url=url,
                search_url=f"{BASE}/instamart/search?query={url_query('hot wheels')}",
                url_verified=bool(node.get("deeplink") or node.get("shareUrl")),
                available=available,
                availability_source=source,
                raw={"pin": location.pincode},
            )

    def _walk(self, node: Any, depth: int = 0) -> Iterator[dict[str, Any]]:
        if depth > 9:
            return
        if isinstance(node, dict):
            if "name" in node and any(
                key in node for key in ("price", "mrp", "id", "itemId", "variants", "inStock")
            ):
                yield node
            for key, value in node.items():
                if key in CANDIDATE_KEYS:
                    yield from self._walk(value, depth + 1)
        elif isinstance(node, list):
            for entry in node:
                yield from self._walk(entry, depth + 1)
