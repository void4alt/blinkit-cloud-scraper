"""Central configuration. Everything sensitive comes from environment/.env."""
from __future__ import annotations

import os
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
ENV_PATH = BASE_DIR / (os.getenv("ENV_FILE") or ".env")
load_dotenv(ENV_PATH)


def _str(key: str, default: str = "") -> str:
    return (os.getenv(key) or default).strip()


def _bool(key: str, default: bool = False) -> bool:
    raw = _str(key).lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "y", "on"}


def _int(key: str, default: int) -> int:
    try:
        return int(_str(key) or default)
    except ValueError:
        return default


def _float(key: str, default: float) -> float:
    try:
        return float(_str(key) or default)
    except ValueError:
        return default


def _ids(key: str) -> tuple[int, ...]:
    values: list[int] = []
    for chunk in _str(key).replace(";", ",").split(","):
        chunk = chunk.strip()
        if chunk.lstrip("-").isdigit():
            values.append(int(chunk))
    return tuple(values)


def _csv(key: str, default: str = "") -> tuple[str, ...]:
    return tuple(part.strip() for part in _str(key, default).split(",") if part.strip())


@dataclass(frozen=True)
class Settings:
    bot_token: str
    admin_ids: tuple[int, ...]
    admin_password: str
    database_path: Path
    scan_interval: int
    blinkit_scan_interval: int
    scan_jitter: int
    alert_cooldown_seconds: int
    request_timeout: float
    max_concurrency: int
    http_retries: int
    backoff_base: float
    platform_request_gap: float
    price_drop_alerts: bool
    price_drop_percent: float
    enabled_platforms: tuple[str, ...]
    log_level: str
    log_file: Path
    http_user_agent: str
    blinkit_cookies: str
    zepto_cookies: str
    instamart_cookies: str
    firstcry_cookies: str
    scrapingdog_api_key: str
    firecrawl_api_key: str
    blinkit_use_scrapling: bool
    geocoding_enabled: bool
    nominatim_user_agent: str
    pages_per_message: int
    max_pins_per_user: int
    search_queries: tuple[str, ...]
    timezone_label: str
    mock_feed_path: Path
    enable_background_scanner: bool
    bot_name: str
    shared_tokens_db_path: Path | None = None
    partner_bot_url: str = ""
    partner_bot_label: str = "⚡ Open Blinkit Radar Bot"

    @classmethod
    def from_env(cls) -> "Settings":
        enabled = _csv("ENABLED_PLATFORMS", "firstcry")
        if _bool("ENABLE_MOCK_PLATFORM", False) and "mock" not in enabled:
            enabled = enabled + ("mock",)
        raw_shared_tokens_db = _str("SHARED_TOKENS_DB_PATH")
        shared_tokens_db_path = (
            (BASE_DIR / raw_shared_tokens_db).resolve() if raw_shared_tokens_db else None
        )
        return cls(
            bot_token=_str("TELEGRAM_BOT_TOKEN"),
            admin_ids=_ids("ADMIN_USER_ID"),
            admin_password=_str("ADMIN_PASSWORD"),
            database_path=(BASE_DIR / _str("DATABASE_PATH", "data/hotwheels.db")).resolve(),
            scan_interval=max(5, _int("SCAN_INTERVAL", 30)),
            blinkit_scan_interval=max(10, _int("BLINKIT_SCAN_INTERVAL", 30)),
            scan_jitter=max(0, min(5, _int("SCAN_JITTER", 2))),
            alert_cooldown_seconds=max(0, _int("ALERT_COOLDOWN_SECONDS", 60)),
            request_timeout=max(5.0, _float("REQUEST_TIMEOUT", 20.0)),
            max_concurrency=max(1, _int("MAX_CONCURRENCY", 4)),
            http_retries=max(0, _int("HTTP_RETRIES", 3)),
            backoff_base=max(0.5, _float("BACKOFF_BASE", 1.5)),
            platform_request_gap=max(0.0, _float("PLATFORM_REQUEST_GAP", 1.2)),
            price_drop_alerts=_bool("PRICE_DROP_ALERTS", True),
            price_drop_percent=max(0.0, _float("PRICE_DROP_PERCENT", 5.0)),
            enabled_platforms=tuple(dict.fromkeys(enabled)),
            log_level=_str("LOG_LEVEL", "INFO").upper(),
            log_file=(BASE_DIR / _str("LOG_FILE", "data/radar.log")).resolve(),
            http_user_agent=_str(
                "HTTP_USER_AGENT",
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36",
            ),
            blinkit_cookies=_str("BLINKIT_COOKIES"),
            zepto_cookies=_str("ZEPTO_COOKIES"),
            instamart_cookies=_str("INSTAMART_COOKIES"),
            firstcry_cookies=_str("FIRSTCRY_COOKIES"),
            scrapingdog_api_key=_str("SCRAPINGDOG_API_KEY"),
            firecrawl_api_key=_str("FIRECRAWL_API_KEY"),
            blinkit_use_scrapling=_bool("BLINKIT_USE_SCRAPLING", True),
            geocoding_enabled=_bool("ENABLE_GEOCODING", True),
            nominatim_user_agent=_str(
                "NOMINATIM_USER_AGENT", "HotWheelsRadarBot/2.0 (contact: admin@hwradar.in)"
            ),
            pages_per_message=max(3, _int("PAGE_SIZE", 5)),
            max_pins_per_user=max(1, _int("MAX_PINS_PER_USER", 20)),
            search_queries=_csv("SEARCH_QUERIES", "hot wheels"),
            timezone_label=_str("TIMEZONE", "Asia/Kolkata"),
            mock_feed_path=(BASE_DIR / _str("MOCK_FEED_PATH", "data/mock_feed.json")).resolve(),
            enable_background_scanner=_bool("ENABLE_BACKGROUND_SCANNER", True),
            bot_name=_str("BOT_NAME", "Hot Wheels India Stock Radar"),
            shared_tokens_db_path=shared_tokens_db_path,
            partner_bot_url=_str("PARTNER_BOT_URL"),
            partner_bot_label=_str("PARTNER_BOT_LABEL", "⚡ Open Blinkit Radar Bot"),
        )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings.from_env()
