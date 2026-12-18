"""Platform connector contract. Every store implements this interface."""
from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any

import httpx

from config import Settings
from utils.helpers import RateLimiter, utcnow_iso


@dataclass
class Location:
    pincode: str
    lat: float | None = None
    lon: float | None = None
    city: str | None = None
    state: str | None = None
    source: str = "unknown"

    @property
    def has_coords(self) -> bool:
        return self.lat is not None and self.lon is not None


@dataclass
class ProductResult:
    platform: str
    product_id: str
    title: str
    price: float | None = None
    mrp: float | None = None
    image_url: str | None = None
    url: str | None = None
    search_url: str | None = None
    url_verified: bool = False
    available: bool = True
    availability_source: str = "inferred"
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass
class ScanContext:
    client: httpx.AsyncClient
    settings: Settings
    logger: logging.Logger
    limiter: RateLimiter
    purpose: str = "scan"
    watched_pids: tuple[str, ...] = ()
    known_meta: dict[str, tuple[str, str, float | None, float | None]] = field(default_factory=dict)


class PlatformConnector(ABC):
    """A store connector.

    ``status`` describes integration maturity honestly:
      - ``live``          endpoint confirmed against the real store for our PIN flow
      - ``beta``          real endpoint implemented, may need cookies/outlet and can break
      - ``needs_config``  code exists but requires credentials/browser session to work
      - ``test_only``     offline fixture connector, never enabled in production
    """

    key: str = "base"
    label: str = "Base"
    status: str = "unavailable"
    notes: str = ""
    requires_coords: bool = True
    production: bool = True

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.logger = logging.getLogger(f"radar.platform.{self.key}")
        self.health: dict[str, Any] = {
            "last_ok": None,
            "last_error": None,
            "last_error_at": None,
        }

    @abstractmethod
    async def search(self, query: str, location: Location, ctx: ScanContext) -> list[ProductResult]:
        """Search this store for a query at a location.

        Return an empty list only when the store authoritatively returned no
        matching products. Raise ``PlatformError`` otherwise — never invent data.
        """

    def mark_ok(self) -> None:
        self.health["last_ok"] = utcnow_iso()

    def mark_error(self, message: str) -> None:
        self.health["last_error"] = message[:400]
        self.health["last_error_at"] = utcnow_iso()

    def info(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "label": self.label,
            "status": self.status,
            "notes": self.notes,
            "requires_coords": self.requires_coords,
            "production": self.production,
            **self.health,
        }
