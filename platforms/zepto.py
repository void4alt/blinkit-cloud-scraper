"""Zepto connector.

Zepto's web app talks to bff-gateway.zepto.com. We use the same anonymous
search call with a serviceability probe first. Prices are returned in paise.
This is an unofficial endpoint: when Zepto changes it, the connector fails
loudly instead of pretending the PIN has no stock.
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
from utils.helpers import parse_cookie_header, request_json, slugify, url_query

BASE = "https://www.zepto.com"
API = "https://bff-gateway.zepto.com/api/v1"
CANDIDATE_KEYS = {"products", "items", "sections", "data", "response", "results", "storeProducts"}


class ZeptoConnector(PlatformConnector):
    key = "zepto"
    label = "Zepto"
    status = "beta"
    requires_coords = True
    notes = (
        "Unofficial Zepto BFF search endpoint with serviceability probe. Prices in paise. "
        "Needs lat/lon; session cookies may improve accuracy."
    )

    def __init__(self, settings: Settings) -> None:
        super().__init__(settings)
        self._cookies = parse_cookie_header(settings.zepto_cookies)

    def _headers(self, location: Location) -> dict[str, str]:
        return {
            "accept": "application/json, text/plain, */*",
            "content-type": "application/json",
            "x-without-bearer": "true",
            "x-requested-with": "XMLHttpRequest",
            "latitude": f"{location.lat}",
            "longitude": f"{location.lon}",
            "user-agent": self.settings.http_user_agent,
            "origin": BASE,
            "referer": f"{BASE}/",
        }

    async def _serviceable(self, location: Location, ctx: ScanContext) -> bool | None:
        try:
            payload = await request_json(
                ctx.client,
                "GET",
                f"{API}/serviceability",
                platform=self.key,
                limiter=ctx.limiter,
                retries=1,
                backoff_base=self.settings.backoff_base,
                headers=self._headers(location),
                cookies=self._cookies,
                params={"latitude": location.lat, "longitude": location.lon},
            )
        except Exception as exc:
            self.logger.debug("zepto serviceability probe failed: %s", exc)
            return None
        if isinstance(payload, dict):
            for key in ("storeServiceable", "serviceable", "isServiceable"):
                if key in payload and isinstance(payload[key], bool):
                    return payload[key]
            data = payload.get("data")
            if isinstance(data, dict):
                for key in ("storeServiceable", "serviceable", "isServiceable"):
                    if key in data and isinstance(data[key], bool):
                        return data[key]
        return None

    async def search(
        self, query: str, location: Location, ctx: ScanContext
    ) -> list[ProductResult]:
        if not location.has_coords:
            raise PlatformUnavailable(
                f"Zepto needs coordinates for PIN {location.pincode}; add a PIN override."
            )
        serviceable = await self._serviceable(location, ctx)
        if serviceable is False:
            self.mark_ok()
            return []

        payload = await request_json(
            ctx.client,
            "GET",
            f"{API}/search",
            platform=self.key,
            limiter=ctx.limiter,
            retries=self.settings.http_retries,
            backoff_base=self.settings.backoff_base,
            headers=self._headers(location),
            cookies=self._cookies,
            params={"query": query, "latitude": location.lat, "longitude": location.lon},
        )
        products = list(self._parse(payload, location))
        self.mark_ok()
        return products

    def _parse(self, payload: Any, location: Location) -> Iterator[ProductResult]:
        seen: set[str] = set()
        for node in self._walk(payload):
            title = clean_title(node.get("name") or node.get("title") or node.get("productName"))
            product_id = (
                node.get("id")
                or node.get("productId")
                or node.get("storeProductId")
                or node.get("pvid")
            )
            if not title or product_id in (None, ""):
                continue
            product_id = str(product_id).strip()
            if product_id in seen:
                continue
            seen.add(product_id)

            price = rupees_from_paise(
                first_price(node, ("price", "discountedPrice", "sellingPrice", "offerPrice"))
            )
            mrp = rupees_from_paise(first_price(node, ("mrp", "strikeOffPrice", "maxRetailPrice")))
            available, source = extract_availability(node)
            if available is None:
                available, source = True, "search-result"

            url = absolute_url(
                node.get("shareUrl") or node.get("share_url") or node.get("deeplink"), BASE
            )
            if not url:
                url = f"{BASE}/p/{slugify(title)}-{product_id}"
            image = absolute_url(
                node.get("image") or node.get("imageUrl") or node.get("image_url"), BASE
            )
            yield ProductResult(
                platform=self.key,
                product_id=product_id,
                title=title,
                price=price,
                mrp=mrp,
                image_url=image,
                url=url,
                search_url=f"{BASE}/search?query={url_query('hot wheels')}",
                url_verified=bool(node.get("shareUrl") or node.get("deeplink")),
                available=available,
                availability_source=source,
                raw={"pin": location.pincode},
            )

    def _walk(self, node: Any, depth: int = 0) -> Iterator[dict[str, Any]]:
        if depth > 8:
            return
        if isinstance(node, dict):
            if "name" in node and any(
                key in node for key in ("price", "mrp", "id", "productId", "pvid", "outOfStock")
            ):
                yield node
            for key, value in node.items():
                if key in CANDIDATE_KEYS:
                    yield from self._walk(value, depth + 1)
        elif isinstance(node, list):
            for entry in node:
                yield from self._walk(entry, depth + 1)
