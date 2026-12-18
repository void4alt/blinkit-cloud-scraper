"""Normalisation helpers shared by store connectors."""
from __future__ import annotations

from typing import Any, Iterable, Mapping

from utils.helpers import parse_price


def as_bool(value: Any) -> bool | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value > 0
    text = str(value).strip().lower()
    if text in {"true", "1", "yes", "y", "in stock", "instock", "available"}:
        return True
    if text in {"false", "0", "no", "n", "out of stock", "outofstock", "sold out", "unavailable"}:
        return False
    return None


def extract_availability(product: Mapping[str, Any]) -> tuple[bool | None, str]:
    """Find an explicit stock signal in a platform payload.

    Returns ``(available, source)`` where source names the field used.
    ``None`` means the platform gave no explicit signal.
    """
    if "inventory" in product:
        value = as_bool(product.get("inventory"))
        if value is not None:
            return value, "inventory"
    negative_keys = (
        "is_sold_out",
        "isSoldOut",
        "out_of_stock",
        "outOfStock",
        "sold_out",
        "soldOut",
        "is_out_of_stock",
    )
    for key in negative_keys:
        if key in product:
            value = as_bool(product.get(key))
            if value is not None:
                return (not value), key
    positive_keys = (
        "available",
        "is_available",
        "isAvailable",
        "in_stock",
        "inStock",
        "isInStockAndReturnable",
        "is_in_stock",
        "isServiceable",
    )
    for key in positive_keys:
        if key in product:
            value = as_bool(product.get(key))
            if value is not None:
                return value, key
    stock_key = product.get("stock_status") or product.get("stockStatus")
    if stock_key is not None:
        value = as_bool(stock_key)
        if value is not None:
            return value, "stock_status"
    return None, "presence"


def first_price(product: Mapping[str, Any], keys: Iterable[str]) -> float | None:
    for key in keys:
        if key in product and product[key] not in (None, "", "0", 0):
            parsed = parse_price(product[key])
            if parsed is not None:
                return parsed
    return None


def rupees_from_paise(value: Any) -> float | None:
    """Zepto/Swiggy expose integer prices in paise."""
    parsed = parse_price(value)
    if parsed is None:
        return None
    return round(parsed / 100.0, 2)


def clean_title(value: Any) -> str:
    return " ".join(str(value or "").split())[:300]


def absolute_url(path: str | None, base: str) -> str | None:
    if not path:
        return None
    path = str(path).strip()
    if path.startswith("http://") or path.startswith("https://"):
        return path
    if path.startswith("//"):
        return "https:" + path
    if path.startswith("/"):
        return base.rstrip("/") + path
    return None
