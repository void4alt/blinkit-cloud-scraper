"""Offline fixture connector.

Used by the test-suite and by ``ENABLE_MOCK_PLATFORM=true`` demos. It never
touches the network and is always labelled test_only in /platforms, so it can
never be mistaken for a real store integration.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from config import Settings
from platforms.base import Location, PlatformConnector, ProductResult, ScanContext
from utils.errors import PlatformError

BASE = "https://example.com"
DEFAULT_IMAGE = "https://images.unsplash.com/photo-1594787318286-3d835c1d207f?w=600"


class MockConnector(PlatformConnector):
    key = "mock"
    label = "Mock Store (test)"
    status = "test_only"
    requires_coords = False
    production = False
    notes = "Offline fixture feed (data/mock_feed.json). For tests and demos only."

    def __init__(self, settings: Settings, feed_path: Path | None = None) -> None:
        super().__init__(settings)
        self.feed_path = Path(feed_path or settings.mock_feed_path)

    async def search(
        self, query: str, location: Location, ctx: ScanContext
    ) -> list[ProductResult]:
        if not self.feed_path.exists():
            raise PlatformError(f"mock feed missing: {self.feed_path}")
        await asyncio.sleep(0)
        try:
            payload = json.loads(self.feed_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise PlatformError(f"mock feed unreadable: {exc}") from exc

        products = []
        for entry in payload.get("products", []):
            pin = str(entry.get("pin") or location.pincode)
            pin_codes = entry.get("pin_codes")
            if pin_codes and location.pincode not in [str(code) for code in pin_codes]:
                continue
            by_pin = entry.get("availability_by_pin") or {}
            available = bool(entry.get("available", True))
            if location.pincode in by_pin:
                available = bool(by_pin[location.pincode])
            if location.pincode in [str(code) for code in entry.get("unavailable_pins", [])]:
                available = False
            product_id = str(entry.get("product_id") or entry.get("id") or "")
            title = str(entry.get("title") or "").strip()
            if not product_id or not title:
                continue
            products.append(
                ProductResult(
                    platform=self.key,
                    product_id=product_id,
                    title=title,
                    price=entry.get("price"),
                    mrp=entry.get("mrp"),
                    image_url=entry.get("image_url") or DEFAULT_IMAGE,
                    url=entry.get("url") or f"{BASE}/p/{product_id}",
                    search_url=f"{BASE}/search?q=hot+wheels",
                    url_verified=True,
                    available=available,
                    availability_source="fixture",
                    raw={"pin": location.pincode, "feed": str(self.feed_path)},
                )
            )
        self.mark_ok()
        return products
