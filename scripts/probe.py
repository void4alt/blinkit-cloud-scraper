"""Connector diagnostics — see what each store actually returns for one PIN.

Usage:
    python scripts/probe.py [PIN]

Never writes to the database and never sends Telegram messages.
"""
from __future__ import annotations

import asyncio
import logging
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import httpx

from config import get_settings
from platforms import build_connectors
from platforms.base import Location, ScanContext
from utils.helpers import RateLimiter, normalize_pincode
from utils.pincode import PincodeResolver

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")


async def main() -> None:
    settings = get_settings()
    pin = normalize_pincode(sys.argv[1]) if len(sys.argv) > 1 else "400104"
    if pin is None:
        raise SystemExit("usage: python scripts/probe.py [6-digit PIN]")

    async with httpx.AsyncClient(
        timeout=httpx.Timeout(settings.request_timeout),
        follow_redirects=True,
        headers={"User-Agent": settings.http_user_agent},
    ) as client:
        connectors = build_connectors(settings)
        resolver = PincodeResolver(None, settings, client)  # type: ignore[arg-type]
        location = await resolver.resolve(pin)
        if location is None:
            raise SystemExit(
                f"PIN {pin} could not be geocoded. Add it to data/pincode_overrides.json."
            )
        print(f"\nPIN {pin} -> {location.city}, {location.state} ({location.lat}, {location.lon})\n")

        for key, connector in connectors.items():
            if key == "mock":
                continue
            ctx = ScanContext(
                client=client,
                settings=settings,
                logger=logging.getLogger(key),
                limiter=RateLimiter(settings.platform_request_gap),
            )
            try:
                results = await connector.search("hot wheels", location, ctx)
            except Exception as exc:
                print(f"[{key}] {connector.status}: FAILED — {exc}")
                continue
            print(f"[{key}] {connector.status}: {len(results)} listings")
            for result in results[:3]:
                print(f"   - {result.title} | ₹{result.price} | {result.url}")


if __name__ == "__main__":
    asyncio.run(main())
