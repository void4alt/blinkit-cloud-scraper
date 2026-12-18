"""Connector registry. Add a store by writing a connector and registering it."""
from __future__ import annotations

from config import Settings
from platforms.base import PlatformConnector
from platforms.blinkit import BlinkitConnector
from platforms.firstcry import FirstCryConnector
from platforms.instamart import InstamartConnector
from platforms.mock import MockConnector
from platforms.zepto import ZeptoConnector

CONNECTOR_CLASSES: dict[str, type[PlatformConnector]] = {
    "blinkit": BlinkitConnector,
    "zepto": ZeptoConnector,
    "instamart": InstamartConnector,
    "firstcry": FirstCryConnector,
    "mock": MockConnector,
}


def build_connectors(settings: Settings) -> dict[str, PlatformConnector]:
    return {key: klass(settings) for key, klass in CONNECTOR_CLASSES.items()}


def enabled_connectors(
    connectors: dict[str, PlatformConnector], settings: Settings
) -> dict[str, PlatformConnector]:
    return {
        key: connector
        for key, connector in connectors.items()
        if key in settings.enabled_platforms
    }


__all__ = ["CONNECTOR_CLASSES", "build_connectors", "enabled_connectors", "PlatformConnector"]
