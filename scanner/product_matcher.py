"""Decide whether a listing is genuinely a Hot Wheels product."""
from __future__ import annotations

import re
import unicodedata

# Positive brand patterns. "hot wheel" alone is too loose, so require the
# plural / merged form used by every Mattel listing.
BRAND_PATTERNS = (
    re.compile(r"\bhot\s*[-_.]?\s*wheels?\b", re.IGNORECASE),
    re.compile(r"\bhotwheels?\b", re.IGNORECASE),
    re.compile(r"\bhot\s*[-_.]?\s*wh?eels\b", re.IGNORECASE),
)

# Merchandise that mentions the brand but is not a die-cast car / track set.
NON_PRODUCT_PATTERNS = (
    re.compile(
        r"\b(t[- ]?shirt|tee|tees|shirt|hoodie|joggers|cap|hat|socks?|shoes?|sneakers?|backpack|bag|"
        r"apparel|clothing|dress|pajama|pyjama|shorts|jeans|jacket|"
        r"lunch\s*box|water\s*bottle|sipper|umbrella|bedsheet|curtain|wallpaper|poster|"
        r"sticker|magnet|keychain|key\s*chain|mouse\s*pad|phone\s*case|cover|mask|"
        r"towel|pillow|cushion|stationery|notebook|diary|pencil|eraser|sharpener|"
        r"gift\s*wrap|party\s*decor|balloon|cake\s*topper|"
        r"sunglasses|sandwich\s*box|hopper\s*balls?)\b",
        re.IGNORECASE,
    ),
)

NEGATIVE_PATTERNS = (
    re.compile(r"\bnot\s+(?:a\s+)?hot\s*wheels?\b", re.IGNORECASE),
    re.compile(r"\bhot\s*wheels?\s*(?:compatible|replacement|style)\b", re.IGNORECASE),
)

TOY_HINTS = re.compile(
    r"\b(car|cars|vehicle|truck|die[- ]?cast|1[:/]64|5[- ]?pack|10[- ]?pack|"
    r"track|set|playset|premium|boulevard|car\s*culture|monster\s*truck|"
    r"collector|collectible|mainline|basic|assortment|toy)\b",
    re.IGNORECASE,
)


def normalize(text: str) -> str:
    text = unicodedata.normalize("NFKC", str(text or ""))
    text = text.replace("&", " and ")
    return re.sub(r"\s+", " ", text).strip()


def brand_match(title: str) -> bool:
    text = normalize(title)
    return any(pattern.search(text) for pattern in BRAND_PATTERNS)


def is_hot_wheels(title: str, *, require_toy_hint: bool = False) -> bool:
    """True when the title is a Hot Wheels product listing.

    Rejects obvious brand-adjacent merchandise (shirts, bags, stickers) and
    third-party "compatible" listings. Set ``require_toy_hint`` when a platform
    returns noisy sponsored results.
    """
    text = normalize(title)
    if not text or not brand_match(text):
        return False
    if any(pattern.search(text) for pattern in NEGATIVE_PATTERNS):
        return False
    if any(pattern.search(text) for pattern in NON_PRODUCT_PATTERNS):
        return False
    if require_toy_hint and not TOY_HINTS.search(text):
        return False
    return True


def categorize(title: str) -> str:
    text = re.sub(r"[^a-z0-9]+", " ", normalize(title).lower())
    rules = (
        ("5 pack", "5-Pack"),
        ("five pack", "5-Pack"),
        ("10 pack", "10-Pack"),
        ("ten pack", "10-Pack"),
        ("premium", "Premium"),
        ("car culture", "Car Culture"),
        ("boulevard", "Boulevard"),
        ("monster truck", "Monster Trucks"),
        ("track set", "Track Set"),
        ("playset", "Track Set"),
        ("collector", "Collector"),
        ("mainline", "Mainline"),
    )
    for needle, label in rules:
        if needle in text:
            return label
    return "Hot Wheels"
