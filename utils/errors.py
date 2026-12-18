"""Shared exception types."""
from __future__ import annotations


class RadarError(RuntimeError):
    """Base error for the radar."""


class PlatformError(RadarError):
    """A platform request failed. No stock data may be inferred from it."""


class PlatformUnavailable(PlatformError):
    """Connector lacks required configuration (cookies, coordinates, outlet)."""


class ScanBusy(RadarError):
    """A scan is already running."""
