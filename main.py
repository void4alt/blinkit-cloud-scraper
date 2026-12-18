"""Hot Wheels India Stock Radar — entrypoint."""
from __future__ import annotations

import logging
import time
from datetime import datetime
from typing import Any

import httpx
from telegram import BotCommand, Update
from telegram.error import TelegramError
from telegram.ext import Application

from bot.handlers import register_handlers
from bot.notifications import Notifier
from bot.services import Services
from config import Settings, get_settings
from database import Database
from platforms import build_connectors
from scanner.monitor import Monitor
from scanner.scheduler import ScanScheduler
from utils.helpers import esc
from utils.logger import setup_logging
from utils.pincode import PincodeResolver

logger = logging.getLogger("radar")

BOT_COMMANDS = [
    BotCommand("start", "Start the radar"),
    BotCommand("watch", "Watch specific car link (no spam)"),
    BotCommand("watchlist", "Manage watched car alerts"),
    BotCommand("available", "Currently in stock"),
    BotCommand("scan", "Scan your PINs now"),
    BotCommand("search", "Live Hot Wheels search"),
    BotCommand("addpin", "Add a delivery PIN code"),
    BotCommand("removepin", "Remove a PIN code"),
    BotCommand("listpins", "List your PIN codes"),
    BotCommand("settings", "Alert preferences & spam filter"),
    BotCommand("status", "Radar health & uptime"),
    BotCommand("platforms", "Connector status"),
    BotCommand("history", "Previously detected cars"),
    BotCommand("redeem", "Redeem access pass token"),
    BotCommand("help", "How everything works"),
    BotCommand("stop", "Pause alerts"),
    BotCommand("resume", "Resume alerts"),
]


async def post_init(application: Application) -> None:
    settings: Settings = get_settings()

    db = Database(
        settings.database_path,
        shared_tokens_db_path=settings.shared_tokens_db_path,
    )
    await db.connect()
    for admin_id in settings.admin_ids:
        await db.add_admin(admin_id)

    http = httpx.AsyncClient(
        timeout=httpx.Timeout(settings.request_timeout),
        follow_redirects=True,
        headers={
            "User-Agent": settings.http_user_agent,
            "Accept-Language": "en-IN,en;q=0.9",
        },
    )
    connectors = build_connectors(settings)
    resolver = PincodeResolver(db, settings, http, logging.getLogger("radar.pincode"))
    notifier = Notifier(application.bot, db, settings, logging.getLogger("radar.notifier"))
    monitor = Monitor(
        db=db,
        connectors=connectors,
        notifier=notifier,
        settings=settings,
        resolver=resolver,
        client=http,
        logger=logging.getLogger("radar.monitor"),
    )
    scheduler = ScanScheduler(monitor, settings, logging.getLogger("radar.scheduler"))

    services = Services(
        settings=settings,
        db=db,
        connectors=connectors,
        monitor=monitor,
        notifier=notifier,
        resolver=resolver,
        scheduler=scheduler,
        http=http,
        started_at=datetime.now(),
    )
    application.bot_data["services"] = services

    try:
        await application.bot.set_my_commands(BOT_COMMANDS)
    except TelegramError as exc:
        logger.warning("could not register bot commands: %s", exc)

    scheduler.start()
    logger.info(
        "%s online — platforms=%s, db=%s, interval=%ss, bg_scanner=%s",
        settings.bot_name,
        ",".join(settings.enabled_platforms),
        settings.database_path,
        settings.scan_interval,
        settings.enable_background_scanner,
    )
    if not settings.admin_ids:
        logger.warning("ADMIN_USER_ID is empty: admin commands will refuse everyone.")

    for admin_id in settings.admin_ids:
        try:
            await application.bot.send_message(
                admin_id,
                f"✅ <b>{esc(settings.bot_name)} is online.</b>\n"
                f"Platforms: {', '.join(settings.enabled_platforms)}\n"
                f"Interval: ~{settings.scan_interval}s",
                parse_mode="HTML",
            )
        except TelegramError:
            logger.debug("could not DM admin %s", admin_id)


async def post_shutdown(application: Application) -> None:
    services: Services | None = application.bot_data.get("services")
    if services is None:
        return
    logger.info("shutting down: stopping scheduler")
    await services.scheduler.stop()
    await services.http.aclose()
    await services.db.close()
    logger.info("shutdown complete")


def main() -> None:
    settings = get_settings()
    setup_logging(settings.log_level, settings.log_file)

    if not settings.bot_token:
        raise SystemExit(
            "TELEGRAM_BOT_TOKEN is missing. Copy .env.example to .env and paste your BotFather token."
        )

    application = (
        Application.builder()
        .token(settings.bot_token)
        .connect_timeout(30.0)
        .read_timeout(30.0)
        .write_timeout(30.0)
        .pool_timeout(30.0)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )
    register_handlers(application)

    while True:
        try:
            logger.info("starting %s", settings.bot_name)
            application.run_polling(
                allowed_updates=Update.ALL_TYPES,
                drop_pending_updates=True,
                bootstrap_retries=-1,
            )
            break
        except (KeyboardInterrupt, SystemExit):
            break
        except Exception as exc:
            logger.error("radar encountered error in main loop: %s. Retrying in 5s...", exc, exc_info=True)
            time.sleep(5)


if __name__ == "__main__":
    main()
