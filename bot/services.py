"""Shared runtime dependencies passed to Telegram handlers."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import httpx

from config import Settings
from database import Database
from platforms.base import PlatformConnector
from scanner.monitor import Monitor
from scanner.scheduler import ScanScheduler
from utils.pincode import PincodeResolver


@dataclass
class Services:
    settings: Settings
    db: Database
    connectors: dict[str, PlatformConnector]
    monitor: Monitor
    notifier: Any
    resolver: PincodeResolver
    scheduler: ScanScheduler
    http: httpx.AsyncClient
    started_at: datetime
    scan_cooldowns: dict[int, float] = field(default_factory=dict)
