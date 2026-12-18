"""Small, dependency-free helpers used across the project."""
from __future__ import annotations

import asyncio
import html
import random
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Iterator, Sequence, TypeVar
from urllib.parse import quote_plus

import httpx

from utils.errors import PlatformError

IST = timezone(timedelta(hours=5, minutes=30))
PIN_RE = re.compile(r"^[1-9][0-9]{5}$")
PRICE_RE = re.compile(r"(?:₹|rs\.?|inr)\s*([\d,]+(?:\.\d{1,2})?)", re.IGNORECASE)
NUMBER_RE = re.compile(r"([\d,]+(?:\.\d{1,2})?)")
SLUG_RE = re.compile(r"[^a-z0-9]+")

T = TypeVar("T")


def utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def now_ist() -> datetime:
    return datetime.now(IST)


def parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def fmt_ist(value: str | datetime | None) -> str:
    if isinstance(value, str):
        value = parse_iso(value)
    if value is None:
        value = now_ist()
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(IST).strftime("%d %b %Y, %I:%M %p IST")


def fmt_clock(value: str | datetime | None) -> str:
    if isinstance(value, str):
        value = parse_iso(value)
    if value is None:
        value = now_ist()
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(IST).strftime("%I:%M %p")


def humanize_delta(value: str | datetime | None) -> str:
    parsed = parse_iso(value) if isinstance(value, str) or value is None else value
    if parsed is None:
        return "never"
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    seconds = int((datetime.now(timezone.utc) - parsed).total_seconds())
    if seconds < 0:
        seconds = 0
    if seconds < 60:
        return f"{seconds}s ago"
    if seconds < 3600:
        return f"{seconds // 60}m ago"
    if seconds < 86400:
        return f"{seconds // 3600}h ago"
    return f"{seconds // 86400}d ago"


def normalize_pincode(raw: Any) -> str | None:
    if raw is None:
        return None
    digits = re.sub(r"\D", "", str(raw))
    if len(digits) != 6 or not PIN_RE.match(digits):
        return None
    return digits


def esc(value: Any) -> str:
    return html.escape(str(value), quote=False)


def fmt_inr(value: float | int | None) -> str:
    if value is None:
        return "—"
    whole = float(value)
    if whole.is_integer():
        return f"₹{int(whole):,}"
    return f"₹{whole:,.2f}"


def parse_price(value: Any) -> float | None:
    """Parse a price in rupees from ints, floats or strings like '₹1,299.00'."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
    else:
        text = str(value).strip()
        if not text:
            return None
        match = PRICE_RE.search(text) or NUMBER_RE.search(text)
        if not match:
            return None
        try:
            number = float(match.group(1).replace(",", ""))
        except (TypeError, ValueError):
            return None
    if number <= 0:
        return None
    return round(number, 2)


def price_pct_drop(old: float | None, new: float | None) -> float:
    if not old or not new or old <= 0 or new >= old:
        return 0.0
    return round((old - new) / old * 100.0, 2)


def slugify(text: str) -> str:
    return SLUG_RE.sub("-", str(text).lower()).strip("-") or "product"


URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
FIRSTCRY_FULL_URL_RE = re.compile(
    r"https?://(?:www\.|m\.)?firstcry\.com(?:(?!https?://)[^\n])*?/product-detail\b[^\s]*",
    re.IGNORECASE,
)


def extract_product_urls(text: str) -> list[str]:
    """Extract product URLs intact, preserving FirstCry paths with spaces or '#' before /product-detail."""
    raw = str(text or "")
    urls: list[str] = []
    pos = 0
    for m in FIRSTCRY_FULL_URL_RE.finditer(raw):
        urls.extend(part.strip() for part in URL_RE.findall(raw[pos : m.start()]))
        urls.append(m.group(0).strip())
        pos = m.end()
    urls.extend(part.strip() for part in URL_RE.findall(raw[pos:]))
    return urls


def extract_inner_url(url: str) -> str:
    """Extract embedded product URL from redirect or wrapper parameters if present."""
    from urllib.parse import parse_qs, unquote, urlparse

    try:
        parsed = urlparse(url)
        qs = parse_qs(parsed.query)
        for key in ("deep_link_value", "imgrefurl", "q", "url", "target", "dest", "dl"):
            if key in qs and qs[key]:
                val = unquote(qs[key][0])
                if val.startswith("http://") or val.startswith("https://"):
                    return extract_inner_url(val)
    except Exception:
        pass
    return url


def parse_product_url(raw: str, default_platform: str = "blinkit") -> tuple[str, str, str, str]:
    """Parse product link into (platform, product_id, title_hint, clean_url)."""
    from urllib.parse import unquote

    text = str(raw or "").strip()
    extracted = extract_product_urls(text)
    url = extracted[0] if extracted else text
    if not url.startswith("http://") and not url.startswith("https://"):
        url = "https://" + url.lstrip("/")

    url = extract_inner_url(url)
    url_lower = url.lower()
    if "blinkit.com" in url_lower:
        platform = "blinkit"
    elif "firstcry.com" in url_lower or "fclinks" in url_lower:
        platform = "firstcry"
    elif "zeptonow.com" in url_lower or "zepto" in url_lower:
        platform = "zepto"
    elif "swiggy.com" in url_lower or "instamart" in url_lower:
        platform = "instamart"
    else:
        platform = default_platform

    no_query = url.split("?")[0]
    # FirstCry product paths sometimes contain unescaped '#' (e.g. '#33/250') before /product-detail.
    if platform == "firstcry" and "/product-detail" in no_query.split("#", 1)[-1]:
        clean_url = no_query.replace("#", "%23").replace(" ", "%20").rstrip("/")
    else:
        clean_url = no_query.split("#")[0].rstrip("/")
    product_id = ""
    title_hint = ""

    if platform == "blinkit":
        prid_m = re.search(r"/prid/([a-zA-Z0-9_-]+)", clean_url)
        if prid_m:
            product_id = prid_m.group(1)
        prn_m = re.search(r"/prn/([^/?#]+)", clean_url)
        if prn_m:
            slug = prn_m.group(1)
            title_hint = " ".join(part.capitalize() for part in slug.replace("-", " ").split())
            if not product_id:
                product_id = slug
    elif platform == "firstcry":
        from urllib.parse import urlparse

        fc_m = re.search(r"/(\d+)/product-detail", clean_url)
        if fc_m:
            product_id = fc_m.group(1)
        path_parts = [
            p for p in urlparse(clean_url).path.split("/") if p and p not in {"product-detail", product_id}
        ]
        if len(path_parts) >= 2:
            slug_source = " ".join(path_parts[1:])
        elif path_parts:
            slug_source = path_parts[0]
        else:
            slug_source = ""
        if slug_source.lower() == "p":
            slug_source = ""
        if slug_source:
            raw_slug = unquote(slug_source).replace("+", " ").replace("-", " ")
            title_hint = " ".join(part.capitalize() for part in raw_slug.split())

    if not product_id:
        product_id = clean_url.split("/")[-1] or "product"
    if not title_hint:
        title_hint = " ".join(part.capitalize() for part in product_id.replace("-", " ").split())
        if not title_hint or title_hint.isdigit():
            title_hint = f"Hot Wheels ({product_id})"

    return platform, product_id, title_hint, clean_url


def ensure_hot_wheels_title(title: str, url: str = "") -> str:
    """Prefix 'Hot Wheels ' when a FirstCry Hot Wheels URL slug omits the brand name."""
    low_title = (title or "").lower()
    low_url = (url or "").lower()
    if (
        ("hot-wheels" in low_url or "hotwheels" in low_url)
        and "hot wheels" not in low_title
        and "hotwheels" not in low_title
    ):
        return f"Hot Wheels {title}"
    return title


async def resolve_product_url(
    raw: str, default_platform: str = "blinkit", client: httpx.AsyncClient | None = None
) -> tuple[str, str, str, str]:
    """Resolve short links (e.g. fclinks.firstcry.com, bitli.in, share.google, bit.ly) then parse to (platform, product_id, title_hint, clean_url)."""
    text = str(raw or "").strip()
    extracted = extract_product_urls(text)
    url = extracted[0] if extracted else text
    if not url.startswith("http://") and not url.startswith("https://"):
        url = "https://" + url.lstrip("/")

    url = extract_inner_url(url)
    url_lower = url.lower()

    needs_resolve = any(
        marker in url_lower
        for marker in (
            "fclinks.firstcry.com",
            "bitli.in",
            "share.google",
            "google.com/url",
            "bit.ly",
            "tinyurl.com",
            "t.co",
            "goo.gl",
            "app.link",
            "page.link",
        )
    )

    if needs_resolve:
        headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
        try:
            if client is not None:
                resp = await client.get(url, follow_redirects=True, headers=headers, timeout=8.0)
            else:
                async with httpx.AsyncClient(follow_redirects=True, headers=headers, timeout=8.0) as temp_client:
                    resp = await temp_client.get(url, headers=headers)
            resolved_url = extract_inner_url(str(resp.url))
            resolved_lower = resolved_url.lower()
            if "/prid/" not in resolved_lower and "/product-detail" not in resolved_lower:
                body = resp.text
                found_links = re.findall(r'https?://(?:www\.)?blinkit\.com/prn/[^\s"\'<>]+', body)
                if found_links:
                    resolved_url = found_links[0]
                else:
                    fc_links = re.findall(
                        r'https?://(?:www\.|m\.)?firstcry\.com/[^\s"\'<>]+/product-detail', body
                    )
                    if fc_links:
                        resolved_url = fc_links[0]
            url = resolved_url
        except Exception:
            pass

    return parse_product_url(url, default_platform=default_platform)


def url_query(text: str) -> str:
    return quote_plus(text)


def parse_cookie_header(raw: str) -> dict[str, str]:
    """Parse 'a=1; b=2' into a dict. Tolerates whitespace and empty values."""
    cookies: dict[str, str] = {}
    for part in (raw or "").split(";"):
        if "=" not in part:
            continue
        key, value = part.split("=", 1)
        key = key.strip()
        if key:
            cookies[key] = value.strip()
    return cookies


def truncate(text: str, limit: int = 3500) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


def chunked(items: Sequence[T], size: int) -> Iterator[Sequence[T]]:
    for index in range(0, len(items), size):
        yield items[index : index + size]


def clamp(value: int, low: int, high: int) -> int:
    return max(low, min(high, value))


class RateLimiter:
    """Serialises calls and enforces a minimum gap between them."""

    def __init__(self, min_gap: float = 0.0) -> None:
        self.min_gap = max(0.0, min_gap)
        self._lock = asyncio.Lock()
        self._last = 0.0

    async def acquire(self) -> None:
        if self.min_gap <= 0:
            return
        async with self._lock:
            wait = self.min_gap - (time.monotonic() - self._last)
            if wait > 0:
                await asyncio.sleep(wait)
            self._last = time.monotonic()


def _http_status_error(platform: str, url: str, response: httpx.Response) -> PlatformError:
    """Build a readable PlatformError with HTML entities decoded and tags stripped."""
    if "api.scrapingdog.com" in str(url):
        return PlatformError(f"ScrapingDog: {response.text.strip()[:150]}")
    if response.status_code == 202 and response.headers.get("x-amzn-waf-action") == "challenge":
        return PlatformError(
            f"{platform}: AWS WAF challenge (HTTP 202) — {platform.upper()}_COOKIES required"
        )
    if response.status_code == 403 and (
        response.headers.get("cf-mitigated") == "challenge"
        or "cloudflare" in response.headers.get("server", "").lower()
    ):
        return PlatformError(
            f"{platform}: Cloudflare challenge (HTTP 403) — {platform.upper()}_COOKIES required"
        )
    decoded = html.unescape(re.sub(r"<[^>]+>", " ", response.text))
    clean_snippet = " ".join(decoded.split())[:120]
    detail = f" — {clean_snippet}" if clean_snippet else ""
    return PlatformError(f"{platform}: HTTP {response.status_code} for {url}{detail}")


async def request_json(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    platform: str,
    limiter: RateLimiter,
    retries: int = 3,
    backoff_base: float = 1.5,
    timeout: float | None = None,
    **kwargs: Any,
) -> Any:
    """HTTP request with polite pacing, exponential backoff and honest failures."""
    last_error: PlatformError | None = None
    for attempt in range(retries + 1):
        await limiter.acquire()
        try:
            response = await client.request(method, url, timeout=timeout, **kwargs)
        except httpx.HTTPError as exc:
            last_error = PlatformError(f"{platform}: network error ({exc.__class__.__name__})")
        else:
            if response.status_code == 200:
                try:
                    return response.json()
                except ValueError as exc:
                    raise PlatformError(f"{platform}: response was not JSON") from exc
            if response.status_code == 429:
                retry_after = response.headers.get("retry-after")
                delay = float(retry_after) if retry_after and retry_after.isdigit() else backoff_base * (2**attempt)
                last_error = PlatformError(f"{platform}: rate limited (HTTP 429)")
                await asyncio.sleep(min(delay, 60.0) + random.random())
                continue
            if response.status_code >= 500:
                last_error = PlatformError(f"{platform}: server error (HTTP {response.status_code})")
            else:
                raise _http_status_error(platform, str(url), response)
        await asyncio.sleep(backoff_base * (2**attempt) + random.random() * 0.4)
    raise last_error or PlatformError(f"{platform}: request failed")


async def request_text(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    platform: str,
    limiter: RateLimiter,
    retries: int = 2,
    backoff_base: float = 1.5,
    timeout: float | None = None,
    **kwargs: Any,
) -> str:
    last_error: PlatformError | None = None
    for attempt in range(retries + 1):
        await limiter.acquire()
        try:
            response = await client.request(method, url, timeout=timeout, **kwargs)
        except httpx.HTTPError as exc:
            last_error = PlatformError(f"{platform}: network error ({exc.__class__.__name__})")
        else:
            if response.status_code == 200:
                return response.text
            if response.status_code == 429:
                retry_after = response.headers.get("retry-after")
                delay = float(retry_after) if retry_after and retry_after.isdigit() else backoff_base * (2**attempt)
                last_error = PlatformError(f"{platform}: rate limited (HTTP 429)")
                await asyncio.sleep(min(delay, 60.0) + random.random())
                continue
            if response.status_code >= 500:
                last_error = PlatformError(f"{platform}: server error (HTTP {response.status_code})")
            else:
                raise _http_status_error(platform, str(url), response)
        await asyncio.sleep(backoff_base * (2**attempt) + random.random() * 0.4)
    raise last_error or PlatformError(f"{platform}: request failed")


def flatten_numbers(values: Iterable[Any]) -> list[float]:
    parsed = [parse_price(value) for value in values]
    return [value for value in parsed if value is not None]
