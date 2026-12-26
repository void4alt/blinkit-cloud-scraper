"""Import scraped Blinkit inventory into database and dispatch notifications for in-stock/restocked cars."""
from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path
import sys
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def _load_env_file() -> Path:
    raw = os.environ.get("ENV_FILE", "").strip()
    if raw:
        candidate = Path(raw)
        if not candidate.is_absolute():
            candidate = REPO_ROOT / candidate
    elif (REPO_ROOT / ".env.blinkit").exists():
        candidate = REPO_ROOT / ".env.blinkit"
    else:
        candidate = REPO_ROOT / ".env"
    if candidate.exists():
        from dotenv import load_dotenv
        load_dotenv(candidate, override=False)
    return candidate


_load_env_file()

import httpx
from telegram import Bot
from config import get_settings
from database import Database
from platforms.base import ProductResult
from bot.notifications import Notifier
from scanner.monitor import Monitor, Alert
from scanner.product_matcher import is_hot_wheels
from utils.helpers import parse_price, price_pct_drop, utcnow_iso
from utils.pincode import PincodeResolver

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
logger = logging.getLogger("blinkit_sync")


async def sync_payload_data(data: dict | list) -> int:
    settings = get_settings()
    if "blinkit" not in settings.enabled_platforms:
        logger.info("Blinkit is paused in ENABLED_PLATFORMS; skipping sync and alerts.")
        return 0

    if isinstance(data, dict) and "products" in data:
        payload = data["products"]
        scanned_pins = {str(p) for p in data.get("scanned_pins", []) if p}
        raw_pin_status = data.get("pin_status")
        pin_status = raw_pin_status if isinstance(raw_pin_status, dict) else None
    else:
        payload = data
        scanned_pins = {str(item["pin_code"]) for item in payload if item.get("pin_code")}
        pin_status = None

    if pin_status is not None:
        successful_pins = {
            str(p)
            for p in scanned_pins
            if str(p) not in pin_status
            or (isinstance(pin_status[str(p)], dict) and pin_status[str(p)].get("ok"))
        }
        successful_pins |= {
            str(p)
            for p, st in pin_status.items()
            if isinstance(st, dict) and st.get("ok")
        }
    else:
        successful_pins = scanned_pins or {
            str(item["pin_code"]) for item in payload if item.get("pin_code")
        }

    db = Database(settings.database_path)
    await db.connect()
    for admin_id in settings.admin_ids:
        await db.add_admin(admin_id)
    try:
        async with Bot(token=settings.bot_token) as bot, httpx.AsyncClient() as client:
            notifier = Notifier(bot=bot, db=db, settings=settings)
            resolver = PincodeResolver(db, settings, client)
            monitor = Monitor(
                db=db,
                connectors={},
                notifier=notifier,
                settings=settings,
                resolver=resolver,
                client=client,
                logger=logger,
            )

            count = 0
            alerts_to_send: list[Alert] = []
            sub_cache: dict[str, Any] = {}
            seen_pids_by_pin: dict[str, set[str]] = {}
            pins_counts: dict[str, int] = {}
            pins_new: dict[str, int] = {}

            for item in payload:
                title = str(item.get("title") or "")
                if not is_hot_wheels(title):
                    continue

                pin = str(item["pin_code"])
                p = ProductResult(
                    platform=str(item.get("platform") or "blinkit"),
                    product_id=str(item["product_id"]),
                    title=title,
                    price=parse_price(item.get("price")),
                    mrp=parse_price(item.get("mrp")),
                    available=bool(item.get("available")),
                    url=item.get("url"),
                    search_url=item.get("search_url"),
                    url_verified=bool(item.get("url_verified", False)),
                    image_url=item.get("image_url"),
                )
                seen_pids_by_pin.setdefault(pin, set()).add(p.product_id)
                pins_counts[pin] = pins_counts.get(pin, 0) + 1

                upsert = await db.upsert_product(p, pin)
                count += 1
                if count % 25 == 0:
                    await asyncio.sleep(0.01)

                if upsert.transition in {"new", "restocked"}:
                    row = await db.get_product(upsert.row_id)
                    if row and row["available"]:
                        pins_new[pin] = pins_new.get(pin, 0) + 1
                        alerts_to_send.extend(
                            await monitor._subscriber_alerts(pin, row, "in_stock", subscriber_cache=sub_cache)
                        )
                elif upsert.transition == "none":
                    row = await db.get_product(upsert.row_id)
                    if row and row["available"]:
                        alerts_to_send.extend(
                            await monitor._subscriber_alerts(
                                pin,
                                row,
                                "in_stock",
                                only_unnotified_watchers=True,
                                subscriber_cache=sub_cache,
                            )
                        )
                elif upsert.transition == "price_drop":
                    row = await db.get_product(upsert.row_id)
                    if row and row["available"]:
                        drop = price_pct_drop(upsert.old_price, row["price"])
                        if settings.price_drop_alerts and drop >= settings.price_drop_percent:
                            alerts_to_send.extend(
                                await monitor._subscriber_alerts(
                                    pin,
                                    row,
                                    f"price_drop:{(row['price'] or 0):.0f}",
                                    subscriber_cache=sub_cache,
                                )
                            )
                elif upsert.transition == "went_oos":
                    row = await db.get_product(upsert.row_id)
                    if row and not row["available"] and int(row.get("episode") or 0) > 0:
                        alerts_to_send.extend(
                            await monitor._subscriber_alerts(
                                pin, row, "went_oos", only_watchers=True, subscriber_cache=sub_cache
                            )
                        )

            # Authoritative stock update: mark missing products as unavailable (out of stock)
            for pin_code in sorted(successful_pins):
                seen_pids = seen_pids_by_pin.get(pin_code, set())
                if pin_status is not None:
                    st = pin_status.get(pin_code)
                    can_mark_missing = bool(
                        isinstance(st, dict) and st.get("ok") and st.get("authoritative")
                    )
                else:
                    can_mark_missing = len(seen_pids) > 0

                if not can_mark_missing:
                    logger.info(
                        "Skipping mark_missing_unavailable for PIN %s (authoritative=%s, seen=%d)",
                        pin_code,
                        bool(isinstance(pin_status.get(pin_code), dict) and pin_status[pin_code].get("authoritative"))
                        if pin_status
                        else False,
                        len(seen_pids),
                    )
                    continue

                missing = await db.mark_missing_unavailable("blinkit", pin_code, seen_pids)
                if missing:
                    logger.info("Marked %d missing items as unavailable (OOS) for PIN %s", len(missing), pin_code)
                    for m_row in missing:
                        if int(m_row.get("episode") or 0) > 0:
                            alerts_to_send.extend(
                                await monitor._subscriber_alerts(
                                    pin_code, m_row, "went_oos", only_watchers=True, subscriber_cache=sub_cache
                                )
                            )

            new_alerts = 0
            if alerts_to_send:
                try:
                    new_alerts = await notifier.dispatch(alerts_to_send)
                    logger.info("Dispatched %d instant alerts to subscribers!", new_alerts)
                except Exception as exc:
                    logger.warning("Failed to dispatch alerts: %s", exc)

            logger.info(
                "Successfully upserted %d Blinkit listings into database (sent %d instant alerts)!",
                count,
                new_alerts,
            )
            row = await db._fetchone("SELECT COUNT(*) as n FROM products WHERE platform = 'blinkit' AND available = 1")
            logger.info("Active available Blinkit products now: %d", row["n"])

            now_ts = utcnow_iso()
            for pin_code in sorted(successful_pins):
                await db.record_scan(
                    started_at=now_ts,
                    finished_at=now_ts,
                    trigger="cron",
                    platform="blinkit",
                    pin_code=pin_code,
                    status="ok",
                    found=pins_counts.get(pin_code, 0),
                    new_items=pins_new.get(pin_code, 0),
                )
            logger.info("Recorded scan_runs for %d PINs in database.", len(successful_pins))

            return new_alerts
    finally:
        await db.close()


async def sync() -> int:
    sync_path = REPO_ROOT / "data" / "blinkit_sync.json"
    try:
        with open(sync_path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError) as exc:
        logger.error("Failed to read Blinkit sync payload at %s: %s", sync_path, exc)
        raise SystemExit(1) from exc
    return await sync_payload_data(data)


if __name__ == "__main__":
    asyncio.run(sync())
