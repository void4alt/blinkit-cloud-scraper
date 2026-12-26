"""Telegram command handlers and callback router."""
from __future__ import annotations

import asyncio
import html
import logging
import math
import re
import time
from datetime import datetime
from functools import wraps
from typing import Any, Awaitable, Callable

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import BadRequest, NetworkError, TelegramError, TimedOut
from telegram.ext import ContextTypes

from bot.keyboards import (
    admin_keyboard,
    available_keyboard,
    locked_menu,
    main_menu,
    pagination_keyboard,
    pins_keyboard,
    platform_label,
    product_keyboard,
    settings_keyboard,
    subscribed_users_keyboard,
    token_created_keyboard,
    tokens_list_keyboard,
    watch_link_keyboard,
    watch_pin_keyboard,
    watch_platform_keyboard,
    watchlist_keyboard,
)
from bot.services import Services
from platforms.base import ScanContext
from scanner.monitor import Alert
from scanner.product_matcher import NEGATIVE_PATTERNS, NON_PRODUCT_PATTERNS, TOY_HINTS, is_hot_wheels
from utils.errors import PlatformError
from utils.helpers import (
    RateLimiter,
    ensure_hot_wheels_title,
    esc,
    extract_product_urls,
    fmt_inr,
    fmt_ist,
    humanize_delta,
    normalize_pincode,
    parse_product_url,
    resolve_product_url,
    truncate,
)

logger = logging.getLogger("radar.commands")
SCAN_COOLDOWN_SECONDS = 45
PAGE_SIZE_FALLBACK = 5
WATCHLIST_PAGE_SIZE = 8
PRODUCT_LINK_MARKERS = (
    "blinkit.com",
    "firstcry.com",
    "fclinks",
    "bitli.in",
    "share.google",
    "google.com/url",
    "bit.ly",
    "tinyurl.com",
    "t.co/",
    "goo.gl",
    "app.link",
    "page.link",
)
UNRESOLVED_SHORTENER_HOSTS = (
    "bitli.in",
    "fclinks.firstcry.com",
    "share.google",
    "google.com/url",
    "bit.ly",
    "tinyurl.com",
    "t.co",
    "goo.gl",
    "app.link",
    "page.link",
)
_NON_HW_BRAND_RE = re.compile(
    r"\b(matchbox|majorette|tomica|maisto|burago|bburago|lego|barbie|nerf|"
    r"kinsmart|welly|funskool|centy)\b",
    re.IGNORECASE,
)


def _svc(context: ContextTypes.DEFAULT_TYPE) -> Services:
    return context.application.bot_data["services"]


def _enabled_store_keys(svc: Services) -> list[str]:
    enabled = getattr(getattr(svc, "settings", None), "enabled_platforms", ("firstcry",))
    return [p for p in enabled if p != "mock"]


def _enabled_store_names(svc: Services) -> str:
    keys = _enabled_store_keys(svc)
    if not keys:
        return "FirstCry"
    labels = [esc(platform_label(p)) for p in keys]
    if len(labels) == 1:
        return labels[0]
    return ", ".join(labels[:-1]) + " &amp; " + labels[-1]


def _bot_name(svc: Services) -> str:
    return esc(getattr(getattr(svc, "settings", None), "bot_name", "Hot Wheels India Stock Radar"))


def _partner_bot_url(svc: Services) -> str:
    settings = getattr(svc, "settings", None)
    return (getattr(settings, "partner_bot_url", "") or "").strip()


def _partner_bot_label(svc: Services) -> str:
    settings = getattr(svc, "settings", None)
    return (getattr(settings, "partner_bot_label", "") or "").strip() or "⚡ Open Blinkit Radar Bot"


def _locked_menu(svc: Services) -> InlineKeyboardMarkup:
    return locked_menu(
        partner_bot_url=_partner_bot_url(svc),
        partner_bot_label=_partner_bot_label(svc),
    )


def _main_menu(svc: Services, *, is_admin: bool = False) -> InlineKeyboardMarkup:
    return main_menu(
        is_admin=is_admin,
        partner_bot_url=_partner_bot_url(svc),
        partner_bot_label=_partner_bot_label(svc),
    )


def _is_cloud_sync_only(svc: Services) -> bool:
    settings = getattr(svc, "settings", None)
    if settings is None:
        return False
    return (
        not getattr(settings, "enable_background_scanner", True)
        and not getattr(settings, "scrapingdog_api_key", "")
        and not getattr(settings, "blinkit_use_scrapling", False)
    )


async def _cloud_sync_status_reply(
    svc: Services, pins: list[str], *, query: str | None = None
) -> tuple[str, InlineKeyboardMarkup | None]:
    last_scan = await svc.db.last_successful_scan()
    last_text = (
        f"{fmt_ist(last_scan)} ({humanize_delta(last_scan)})"
        if last_scan
        else "not recorded yet"
    )
    avail_count = await svc.db.count_available(pins)
    lines = [
        "☁️ <b>Cloud Scanner Active</b>",
        "",
        "Blinkit is monitored automatically 24/7 across your PINs — instant alerts are sent the moment stock drops.",
        f"🕒 <b>Last cloud scan:</b> {esc(last_text)}",
        f"🔥 <b>Currently available at your PINs:</b> {avail_count} car(s)",
    ]
    if query:
        rows = await svc.db.available_products(pins, limit=50, offset=0)
        q_lower = query.lower()
        matched = [
            r for r in rows
            if q_lower == "hot wheels" or q_lower in str(r.get("title") or "").lower()
        ]
        if matched:
            lines.append("")
            lines.append(f"🔎 <b>Matching cached stock for “{esc(query)}”:</b>")
            for idx, row in enumerate(matched[:5], start=1):
                lines.append(_product_block(idx, row))
        elif q_lower != "hot wheels":
            lines.append(f"\nNo cached in-stock matches for “{esc(query)}” right now.")
    kb = (
        InlineKeyboardMarkup(
            [[InlineKeyboardButton(f"🔥 View {avail_count} In-Stock Cars", callback_data=f"avail:{pins[0]}:0")]]
        )
        if avail_count > 0 and pins
        else None
    )
    return truncate("\n".join(lines), 3900), kb


def get_watchable_platforms(svc: Services) -> list[str]:
    connectors = getattr(svc, "connectors", None)
    return [p for p in _enabled_store_keys(svc) if not connectors or p in connectors]


async def _is_admin(user_id: int | None, svc: Services) -> bool:
    if not user_id:
        return False
    if user_id in svc.settings.admin_ids:
        return True
    return await svc.db.is_admin(user_id)


async def _has_access(user_id: int | None, svc: Services) -> bool:
    if not user_id:
        return False
    if await _is_admin(user_id, svc):
        return True
    return await svc.db.user_has_access(user_id)


def admin_only(func: Callable[..., Awaitable[None]]) -> Callable[..., Awaitable[None]]:
    @wraps(func)
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE, *args: Any, **kwargs: Any) -> None:
        svc = _svc(context)
        user = update.effective_user
        if not user or not await _is_admin(user.id, svc):
            if update.effective_message:
                await update.effective_message.reply_text("⛔ <b>Access Denied.</b>", parse_mode="HTML")
            return
        await func(update, context, *args, **kwargs)

    return wrapper


def access_required(func: Callable[..., Awaitable[None]]) -> Callable[..., Awaitable[None]]:
    @wraps(func)
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE, *args: Any, **kwargs: Any) -> None:
        svc = _svc(context)
        user = update.effective_user
        if not user:
            return
        if await svc.db.is_maintenance() and not await _is_admin(user.id, svc):
            if update.effective_message:
                await update.effective_message.reply_text(
                    "🛠 <b>Bot Under Maintenance</b>\n\n"
                    f"{_bot_name(svc)} is currently undergoing maintenance. "
                    "All features and services are temporarily paused.\n\n"
                    "Please check back shortly!",
                    parse_mode="HTML",
                )
            return
        if not await _has_access(user.id, svc):
            if update.effective_message:
                partner_url = _partner_bot_url(svc)
                partner_note = ""
                if partner_url:
                    safe_url = html.escape(partner_url, quote=True)
                    partner_note = (
                        f"⚡ <b>2-in-1 Pass:</b> 1 Pass (₹99/yr) unlocks <b>BOTH</b> FirstCry &amp; our new "
                        f"<a href=\"{safe_url}\">Blinkit Radar Bot</a>!\n"
                    )
                await update.effective_message.reply_text(
                    "🔒 <b>1-Year Access Pass Required</b>\n\n"
                    "Hot Wheels Radar requires an active pass to scan stores and send alerts.\n\n"
                    "💰 <b>Pass:</b> ₹99 / full year (&lt; ₹9/mo)\n"
                    f"{partner_note}"
                    "💬 <b>Get your pass:</b> Contact @biralov65 or WhatsApp <code>9172166053</code>\n\n"
                    "👉 Already have a token? Send <code>/redeem HW-XXXX-XXXX-XXXX</code> or paste it directly below.",
                    parse_mode="HTML",
                    reply_markup=_locked_menu(svc),
                    disable_web_page_preview=True,
                )
            return
        await func(update, context, *args, **kwargs)

    return wrapper


async def _ensure_user(update: Update, svc: Services) -> int:
    user = update.effective_user
    if user is None:
        return 0
    await svc.db.get_or_create_user(user.id, user.username, user.first_name)
    return user.id


async def _alert_blocker_notice(
    svc: Services, tg_id: int, *, include_buttons: bool = True
) -> tuple[str, list[list[InlineKeyboardButton]]]:
    """Return a concise alert-blocker warning and quick-fix buttons if user cannot receive alerts."""
    user = await svc.db.get_user(tg_id)
    prefs = await svc.db.get_prefs(tg_id)
    enabled = tuple(getattr(getattr(svc, "settings", None), "enabled_platforms", ("firstcry",)))
    warnings: list[str] = []
    buttons: list[list[InlineKeyboardButton]] = []
    can_act = include_buttons and await _has_access(tg_id, svc)

    if user and not user["notifications"]:
        warnings.append("🔕 <b>Alerts are PAUSED</b> for your account — tap Resume or send <code>/resume</code>.")
        if can_act:
            buttons.append([InlineKeyboardButton("🔔 Resume Alerts", callback_data="blocker:resume")])

    active_toggle_platforms = [p for p in enabled if p in {"blinkit", "firstcry"}]
    if active_toggle_platforms and all(not prefs.get(f"platform_{p}", True) for p in active_toggle_platforms):
        names = " &amp; ".join(esc(platform_label(p)) for p in active_toggle_platforms)
        warnings.append(f"⚠️ <b>{names} alerts are turned OFF in your /settings</b>.")
        if can_act:
            if "firstcry" in active_toggle_platforms:
                buttons.append([InlineKeyboardButton("🛍 Enable FirstCry Alerts", callback_data="blocker:enable_firstcry")])
            if "blinkit" in active_toggle_platforms:
                buttons.append([InlineKeyboardButton("⚡ Enable Blinkit Alerts", callback_data="blocker:enable_blinkit")])

    if bool(prefs.get("watchlist_only", False)):
        watches = await svc.db.get_specific_alerts(tg_id)
        valid_watches = [
            w for w in watches
            if w.get("platform") in enabled
            and (w.get("platform") != "firstcry" or str(w.get("product_id") or "").isdigit())
        ]
        store_names = _enabled_store_names(svc)
        if not valid_watches:
            warnings.append(
                f"🎯 <b>Watchlist-Only mode is ON</b>, but you have <b>0 valid {store_names} watches</b> "
                "(paused or incomplete links will not trigger alerts)."
            )
        else:
            warnings.append(
                f"🎯 <b>Watchlist-Only mode is ON</b> — general {store_names} alerts are muted "
                f"(watching <b>{len(valid_watches)}</b> car(s) only)."
            )
        if can_act:
            buttons.append([InlineKeyboardButton("📢 Switch to All Stock Alerts", callback_data="blocker:all_stock")])

    return ("\n\n" + "\n".join(warnings)) if warnings else "", buttons


async def _save_watch_url(
    svc: Services,
    tg_id: int,
    pin: str,
    raw_url: str,
    *,
    default_platform: str = "blinkit",
) -> tuple[bool, dict[str, Any] | None, str]:
    """Resolve, validate, persist a watched product URL, and notify immediately if in stock."""
    from urllib.parse import urlparse

    platform, prod_id, title_hint, clean_url = await resolve_product_url(
        raw_url, default_platform=default_platform, client=getattr(svc, "http", None)
    )
    clean_lower = clean_url.lower()
    host = (urlparse(clean_url).hostname or "").lower()
    unresolved_short = any(
        host == h or host.endswith(f".{h}") for h in UNRESOLVED_SHORTENER_HOSTS if "/" not in h
    ) or "google.com/url" in clean_lower
    if platform == "firstcry" and (
        unresolved_short or "/product-detail" not in clean_lower or not str(prod_id).isdigit()
    ):
        return (
            False,
            None,
            "⚠️ Could not find a valid numeric FirstCry product ID in that link "
            "(it may be a category link, truncated around <code>#</code>, or an unresolved short link).\n"
            "Please paste the full <code>firstcry.com/.../product-detail</code> product link.",
        )
    if platform == "blinkit" and (
        unresolved_short or "/prid/" not in clean_lower or not str(prod_id).strip()
    ):
        return (
            False,
            None,
            "⚠️ Could not find a valid Blinkit product link "
            "(it may be a category/search link or an unresolved short link).\n"
            "Please paste the full <code>blinkit.com/prn/.../prid/...</code> product link.",
        )
    if unresolved_short:
        return (
            False,
            None,
            "⚠️ Could not resolve that short product link. Please paste the full direct product link.",
        )

    matches = await svc.db._fetchall(
        "SELECT title FROM products WHERE platform = ? AND (product_id = ? OR url = ?) "
        "ORDER BY (product_id = ?) DESC, updated_at DESC LIMIT 1",
        (platform, str(prod_id), clean_url, str(prod_id)),
    )
    db_title = matches[0]["title"] if matches and is_hot_wheels(matches[0]["title"]) else ""

    title = db_title or title_hint
    if platform == "firstcry" and not db_title:
        check_title = ensure_hot_wheels_title(title_hint, clean_lower)
        if not is_hot_wheels(check_title):
            return (
                False,
                None,
                "⚠️ Only <b>Hot Wheels</b> toys are monitored on FirstCry "
                "(other brands like Matchbox/Majorette or non-toy merchandise are not tracked).",
            )
        title = check_title
    elif platform == "blinkit" and not db_title:
        check_title = ensure_hot_wheels_title(title_hint, clean_lower)
        if is_hot_wheels(check_title):
            title = check_title
        elif (
            TOY_HINTS.search(check_title)
            and not _NON_HW_BRAND_RE.search(check_title)
            and not any(p.search(check_title) for p in (*NEGATIVE_PATTERNS, *NON_PRODUCT_PATTERNS))
        ):
            title = check_title
        else:
            return (
                False,
                None,
                "⚠️ Only <b>Hot Wheels</b> toys are monitored on Blinkit "
                "(other brands like Matchbox/Majorette or non-toy merchandise are not tracked).",
            )
    await svc.db.add_specific_alert(tg_id, platform, pin, str(prod_id), clean_url, title)

    if platform == "firstcry":
        p_matches = await svc.db._fetchall(
            "SELECT * FROM products WHERE platform = 'firstcry' AND (product_id = ? OR url = ?) AND available = 1 "
            "ORDER BY (pin_code = ?) DESC, updated_at DESC LIMIT 1",
            (str(prod_id), clean_url, pin),
        )
    else:
        p_matches = await svc.db._fetchall(
            "SELECT * FROM products WHERE platform = ? AND pin_code = ? AND (product_id = ? OR url = ?) AND available = 1 LIMIT 1",
            (platform, pin, str(prod_id), clean_url),
        )
    notifier = getattr(svc, "notifier", None)
    if p_matches and notifier:
        p_row = p_matches[0]
        await notifier.dispatch(
            [Alert(tg_id=tg_id, row=p_row, kind="target_in_stock", price=p_row["price"], is_target=True, user_pin=pin)]
        )

    return True, {"platform": platform, "product_id": str(prod_id), "title": title, "url": clean_url}, ""


async def _save_watch_urls(
    svc: Services,
    tg_id: int,
    pin: str,
    urls: list[str],
    *,
    default_platform: str = "blinkit",
) -> tuple[list[dict[str, Any]], list[str]]:
    added: list[dict[str, Any]] = []
    errors: list[str] = []
    for u in urls:
        ok, saved, err = await _save_watch_url(svc, tg_id, pin, u, default_platform=default_platform)
        if ok and saved is not None:
            added.append(saved)
        elif err:
            errors.append(err)
    return added, errors


async def _dispatch_watch_urls(
    message: Any,
    svc: Services,
    context: ContextTypes.DEFAULT_TYPE,
    tg_id: int,
    urls: list[str],
) -> None:
    """Save pasted watch URLs directly when 1 PIN exists, or prompt to pick/set a PIN."""
    user_pins = await svc.db.pins_for_user(tg_id)
    default_plat = "firstcry" if "firstcry" in _enabled_store_keys(svc) else "blinkit"
    if len(user_pins) == 1:
        pin = user_pins[0]
        added, failed = await _save_watch_urls(svc, tg_id, pin, urls, default_platform=default_plat)
        if not added:
            await message.reply_text(
                failed[0] if failed else "⚠️ Could not add that link.",
                parse_mode="HTML",
                disable_web_page_preview=True,
            )
            return
        platform = added[0]["platform"]
        alerts = await svc.db.get_specific_alerts(tg_id, pin, platform)
        await message.reply_text(
            _format_watch_added_reply(added, failed, platform, pin, len(alerts)),
            parse_mode="HTML",
            disable_web_page_preview=True,
            reply_markup=watch_link_keyboard(platform, pin, len(alerts)),
        )
        return

    platform, _, title_hint, _ = await resolve_product_url(
        urls[0], default_platform=default_plat, client=getattr(svc, "http", None)
    )
    context.user_data["pending_watch_urls"] = urls
    label = esc(title_hint) if len(urls) == 1 else f"{len(urls)} product links"
    if len(user_pins) > 1:
        buttons = [
            [InlineKeyboardButton(f"📍 {p}", callback_data=f"watch:pin:{platform}:{p}")]
            for p in user_pins[:10]
        ]
        await message.reply_text(
            f"🎯 <b>Select PIN for this car:</b>\n\n🏎️ {label}",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(buttons),
        )
        return

    context.user_data["watch_platform"] = platform
    await message.reply_text(
        f"📍 You haven't added a delivery PIN yet.\n\n"
        f"Send your 6-digit delivery PIN in this chat (e.g. <code>400104</code>) to watch <b>{label}</b>:",
        parse_mode="HTML",
    )


async def _edit_message(
    query: Any,
    text: str,
    keyboard: InlineKeyboardMarkup | None = None,
    *,
    disable_web_page_preview: bool = False,
) -> None:
    message = query.message
    if message is None:
        return
    try:
        if getattr(message, "photo", None):
            await message.edit_caption(caption=text, parse_mode="HTML", reply_markup=keyboard)
        else:
            await message.edit_text(
                text=text,
                parse_mode="HTML",
                reply_markup=keyboard,
                disable_web_page_preview=disable_web_page_preview,
            )
    except BadRequest as exc:
        if "not modified" not in str(exc).lower():
            raise


def _product_block(index: int, row: dict[str, Any]) -> str:
    price = fmt_inr(row.get("price"))
    mrp = row.get("mrp")
    price_text = price
    if mrp and row.get("price") and float(mrp) > float(row["price"]):
        price_text += f"  <s>{fmt_inr(mrp)}</s>"
    status = "🟢" if row.get("available") else "🔴"
    url = row.get("url") or row.get("search_url")
    title = esc(row.get("title"))
    if url:
        safe_url = html.escape(str(url), quote=True)
        title_header = f'<a href="{safe_url}"><b>{index}. {title}</b></a>'
        link = f' · 🔗 <a href="{safe_url}">Buy / Direct Link</a>'
    else:
        title_header = f"<b>{index}. {title}</b>"
        link = ""
    pin = esc(str(row.get("pin_code") or "").strip())
    pin_str = f"   📍 PIN {pin}{link}" if pin else ""
    return (
        f"{status} {title_header}\n"
        f"   💰 {price_text} · 🛒 {esc(platform_label(row.get('platform', '')))}\n"
        f"{pin_str}"
    )


async def _render_available(
    svc: Services, tg_id: int, page: int = 0, pin: str | None = None
) -> tuple[str, InlineKeyboardMarkup | None]:
    pins = await svc.db.pins_for_user(tg_id)
    if not pins:
        return (
            "📍 No PIN codes yet.\nAdd one with <code>/addpin 400104</code> and I'll start scanning.",
            None,
        )
    active_pin = pin if pin and pin in pins else pins[0]
    page_size = svc.settings.pages_per_message or PAGE_SIZE_FALLBACK
    total = await svc.db.count_available([active_pin])
    pages = max(1, math.ceil(total / page_size))
    page = max(0, min(page, pages - 1))
    rows = await svc.db.available_products([active_pin], limit=page_size, offset=page * page_size)
    header = (
        "🔥 <b>AVAILABLE HOT WHEELS</b>\n"
        f"📍 <b>Delivery PIN:</b> <code>{active_pin}</code> (<i>{total} available</i>)\n\n"
    )
    blocker_text, blocker_btns = await _alert_blocker_notice(svc, tg_id)
    kb = available_keyboard(pins, active_pin, page, pages)
    if blocker_btns and kb is not None:
        kb = InlineKeyboardMarkup(blocker_btns + list(kb.inline_keyboard))
    elif blocker_btns:
        kb = InlineKeyboardMarkup(blocker_btns)
    if not rows:
        return (
            header + "Nothing in stock at this PIN right now.\nI'm still watching 24/7 — you'll get an alert the second stock drops!" + blocker_text,
            kb,
        )
    body = "\n\n".join(_product_block(page * page_size + i + 1, row) for i, row in enumerate(rows))
    return header + body + blocker_text, kb


async def _render_history(svc: Services, tg_id: int, page: int) -> tuple[str, InlineKeyboardMarkup | None]:
    pins = await svc.db.pins_for_user(tg_id)
    if not pins:
        return ("📍 No PIN codes yet. Add one with <code>/addpin 400104</code>.", None)
    page_size = svc.settings.pages_per_message or PAGE_SIZE_FALLBACK
    total = await svc.db.count_history(pins)
    pages = max(1, math.ceil(total / page_size))
    page = max(0, min(page, pages - 1))
    rows = await svc.db.history_products(pins, limit=page_size, offset=page * page_size)
    header = f"🗂 <b>HOT WHEELS HISTORY</b>\n<i>{total} tracked listings</i>\n\n"
    if not rows:
        return (header + "Nothing detected yet.", pagination_keyboard("history", page, pages))
    body = "\n\n".join(_product_block(page * page_size + i + 1, row) for i, row in enumerate(rows))
    return header + body, pagination_keyboard("history", page, pages)


# --------------------------------------------------------------------- basics


LOCKED_START_TEXT = (
    "🏎️ <b>Hot Wheels India Stock Radar — 1-Year Access Pass</b>\n\n"
    "👋 Welcome! We scan dark stores and warehouses 24/7 at your exact PIN codes "
    "and alert you the second stock drops.\n\n"
    "Our initial free trial period has officially wrapped up. The feedback from our community "
    "has been extremely good, and a lot of collectors already secured their ISOs (In Search Of mainlines &amp; grails) "
    "through the radar alerts! 🔥\n\n"
    "Running high-speed 24/7 cloud servers that monitor dark stores every ~30 seconds across multiple pincodes has server costs. "
    "To keep the bot fast, 100% active, and reliable for real collectors, access is available via a yearly pass.\n\n"
    "💰 <b>Super Affordable — Less than ₹9 / month!</b>\n"
    "• <b>1-Year All-Access Pass:</b> Only <b>₹99 for the full year</b> (cheaper than half a mainline car!).\n\n"
    "━━━━━━━━━━━━━━━━━━━\n"
    "🔥 <b>What Hot Wheels Radar Gives You:</b>\n"
    "• ⚡ <b>Ultra-Fast Stock Detection:</b> Scans inventory every ~30 seconds 24/7 so you grab stock before scalpers do.\n"
    "• 🎯 <b>Specific Car Alerts (/watch):</b> Watch exact castings with direct links — get pinged the second your car is in stock with zero spam.\n"
    "• 🛒 <b>Multi-Store Radar:</b> Currently tracking <b>FirstCry</b> &amp; <b>Blinkit</b> (with <b>Zepto</b> and <b>Swiggy Instamart</b> integrations rolling out soon!).\n"
    "• 📍 <b>Multiple Delivery PINs:</b> Monitor your home, work, or collector friends' locations simultaneously (<code>/addpin</code>).\n"
    "• 🔗 <b>Direct One-Tap Links:</b> Get direct Buy Now links with verified prices and stock indicators (<code>/available</code>).\n\n"
    "━━━━━━━━━━━━━━━━━━━\n"
    "📖 <b>How to Get &amp; Use Your Pass:</b>\n"
    "1. Contact @biralov65 to get your access pass (₹99 for 1 full year).\n"
    "2. You’ll receive a unique secret access token code.\n"
    "3. Send <code>/redeem YOUR-TOKEN-HERE</code> to the bot (or just paste the code here) to unlock all features instantly!\n"
    "4. Use <code>/watch</code> or <code>/addpin</code> to start tracking your cars.\n\n"
    "━━━━━━━━━━━━━━━━━━━\n"
    "💳 <b>How to Subscribe / Payment:</b>\n"
    "To purchase your 1-Year Pass, contact directly:\n"
    "• <b>Telegram:</b> @biralov65\n"
    "• <b>Phone / WhatsApp / UPI:</b> <code>9172166053</code>"
)


def _locked_start_text(svc: Services) -> str:
    stores = _enabled_store_names(svc)
    text = (
        LOCKED_START_TEXT
        .replace("Hot Wheels India Stock Radar", _bot_name(svc), 1)
        .replace(
            "Currently tracking <b>FirstCry</b> &amp; <b>Blinkit</b> (with <b>Zepto</b> and <b>Swiggy Instamart</b> integrations rolling out soon!).",
            f"Currently tracking <b>{stores}</b> in real time.",
        )
    )
    partner_url = _partner_bot_url(svc)
    if partner_url:
        safe_url = html.escape(partner_url, quote=True)
        text += (
            "\n\n━━━━━━━━━━━━━━━━━━━\n"
            "⚡ <b>1 Pass = BOTH FirstCry &amp; Blinkit Radar!</b>\n"
            "• Your <b>₹99/yr pass</b> unlocks <b>BOTH</b> this FirstCry bot &amp; our new dedicated "
            f"<a href=\"{safe_url}\">Blinkit Radar Bot</a> (<code>{esc(partner_url)}</code>)!\n"
            "• Redeem your token here and reuse the exact same token on Blinkit Radar too."
        )
    return text


def _format_watch_added_reply(
    added: list[dict[str, Any]],
    failed: list[str],
    platform: str,
    pin: str,
    total_count: int,
    *,
    in_session: bool = False,
) -> str:
    items = [
        f"• <a href=\"{html.escape(s['url'], quote=True)}\">{esc(s['title'])}</a> (ID: <code>{esc(s['product_id'])}</code>)"
        for s in added
    ]
    footer = (
        "👉 <b>Send your next car link</b>, or tap <b>Done</b> below when finished."
        if in_session
        else "<i>Use /watchlist to toggle Watchlist-Only (zero spam) mode.</i>"
    )
    return (
        f"✅ <b>Added {len(added)} car{'s' if len(added) != 1 else ''} to Specific Alert!</b>\n\n"
        + "\n".join(items)
        + (f"\n\n{failed[0]}" if failed else "")
        + f"\n\n📍 <b>PIN:</b> <code>{esc(pin)}</code> · 🛒 <b>Platform:</b> {esc(platform_label(platform))}\n"
        f"📊 Total watched for this PIN: <b>{total_count}</b>\n\n"
        f"{footer}"
    )


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    svc = _svc(context)
    tg_id = await _ensure_user(update, svc)
    is_adm = await _is_admin(tg_id, svc)

    if await svc.db.is_maintenance() and not is_adm:
        await update.effective_message.reply_text(
            "🛠 <b>Bot Under Maintenance</b>\n\n"
            f"{_bot_name(svc)} is currently undergoing maintenance. "
            "All features and services are temporarily paused.\n\n"
            "Please check back shortly!",
            parse_mode="HTML",
        )
        return

    has_acc = await _has_access(tg_id, svc)

    if not has_acc:
        await update.effective_message.reply_text(
            _locked_start_text(svc),
            parse_mode="HTML",
            reply_markup=_locked_menu(svc),
            disable_web_page_preview=True,
        )
        return

    badge = "👑 <b>Admin Mode Active</b>\n\n" if is_adm else "🟢 <b>VIP Member Active</b>\n\n"
    stores = _enabled_store_names(svc)
    text = (
        f"🏎️ <b>{_bot_name(svc)}</b>\n{badge}"
        "⚡ <b>24/7 Automatic Radar Active!</b>\n"
        f"I monitor {stores} across all your delivery PIN codes continuously. "
        "The second any car drops in stock, you will receive an instant notification with the direct <b>Buy Now / Add to Cart</b> link!\n\n"
        "<b>📌 Main Options:</b>\n"
        "1️⃣ <b>Available Cars:</b> Browse all Hot Wheels currently in stock\n"
        "2️⃣ <b>Watch Specific Car:</b> Paste a car link to track that exact casting\n"
        "3️⃣ <b>My Delivery PINs:</b> Add or remove PINs (e.g. <code>/addpin 400104</code>)\n"
        "4️⃣ <b>My Watchlist:</b> View and manage your tracked cars\n\n"
        "<i>💡 Tip: You can also simply paste a 6-digit PIN or a car link directly into this chat anytime!</i>"
    )
    partner_url = _partner_bot_url(svc)
    if partner_url:
        safe_url = html.escape(partner_url, quote=True)
        text += (
            f"\n\n⚡ <b>We cover Blinkit too!</b> Use our dedicated "
            f"<a href=\"{safe_url}\">Blinkit Radar Bot</a> — your same pass token unlocks it for free!"
        )
    if is_adm:
        text += "\n\n👑 /admin — open Admin Control Center"
    blocker_text, blocker_btns = await _alert_blocker_notice(svc, tg_id)
    text += blocker_text
    menu = _main_menu(svc, is_admin=is_adm)
    if blocker_btns:
        menu = InlineKeyboardMarkup(blocker_btns + list(menu.inline_keyboard))
    await update.effective_message.reply_text(
        text,
        parse_mode="HTML",
        reply_markup=menu,
        disable_web_page_preview=True,
    )


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    svc = _svc(context)
    tg_id = await _ensure_user(update, svc)
    is_adm = await _is_admin(tg_id, svc)
    if await svc.db.is_maintenance() and not is_adm:
        await update.effective_message.reply_text(
            "🛠 <b>Bot Under Maintenance</b>\n\n"
            f"{_bot_name(svc)} is currently undergoing maintenance. "
            "Please check back shortly!",
            parse_mode="HTML",
        )
        return

    stores = _enabled_store_names(svc)
    lines = [
        "📖 <b>Hot Wheels Radar — Help & Guide</b>\n",
        f"This bot checks Indian stores ({stores}) for real Hot Wheels stock at your exact delivery PIN code.\n",
        "<b>Two Alert Modes Available:</b>",
        "1️⃣ <b>Watchlist Mode (Zero Spam 🎯 — Recommended):</b>",
        "• Strictly alerts you ONLY when your <i>specific chosen cars</i> become available.",
        "• Suppresses all other random cars.",
        "• Setup: Use <code>/watch</code> (pick platform, PIN, and paste car links one by one).\n",
        "2️⃣ <b>Normal Mode (All Stock Alerts 📢):</b>",
        "• Alerts you whenever <i>any</i> Hot Wheels car restocks at your PIN.",
        "• Setup: Use <code>/addpin [PIN]</code>.\n",
        "<i>💡 You can toggle between Watchlist-Only and All-Stock anytime in <code>/settings</code> or <code>/watchlist</code>.</i>\n",
        "────────────────────",
        "🎯 <b>Specific Car Alerts (Watchlist)</b>",
        "• <code>/watch</code> — Configure specific car alerts (select platform & PIN, send links)",
        "• <code>/watchlist</code> — View & remove watched cars, or toggle zero-spam mode\n",
        "📍 <b>PINs & Stock</b>",
        "• <code>/addpin [PIN]</code> — Add delivery PIN code (e.g. <code>/addpin 400104</code>)",
        "• <code>/removepin [PIN]</code> — Remove a PIN code",
        "• <code>/listpins</code> — View your monitored PIN codes",
        "• <code>/available</code> — See what cars are in stock right now",
        "• <code>/scan</code> — Force an immediate scan of your PINs",
        "• <code>/search [query]</code> — Live search a model (e.g. <code>/search skyline</code>)\n",
        "⚙️ <b>Settings & Control</b>",
        "• <code>/settings</code> — Toggle Watchlist-Only mode, alerts, price drops, images",
        "• <code>/status</code> — Radar uptime, scan status & store check times",
        "• <code>/stop</code> / <code>/resume</code> — Pause or resume notifications",
        "• <code>/redeem [code]</code> — Redeem VIP customer access pass",
    ]

    # Admin commands are strictly hidden from normal users.
    # They only show when the admin password is provided: /help <password>
    args = context.args or []
    password_attempt = " ".join(args).strip()
    if password_attempt and svc.settings.admin_password and password_attempt == svc.settings.admin_password:
        await svc.db.add_admin(tg_id)
        lines.extend([
            "",
            "👑 <b>Admin Commands (Unlocked)</b>",
            "• <code>/admin</code> — Open Admin Control Center",
            "• <code>/gentoken</code> — Generate customer access token",
            "• <code>/tokens</code> — View customer tokens",
            "• <code>/users</code> — View subscribers & subscriber stats",
            "• <code>/revoke &lt;ID&gt;</code> — Remove user subscription",
            "• <code>/maintenance on|off</code> — Toggle bot maintenance mode",
            "• <code>/broadcast &lt;msg&gt;</code> — Broadcast message to all users",
            "• <code>/scanall</code> — Scan all monitored PINs immediately",
            "• <code>/logs</code> — View recent scan error logs",
        ])

    lines.extend([
        "",
        "💬 <b>Support & Bot Access</b>",
        "• Bug or problem? DM <b>@biralov65</b> on Telegram.",
        "• Want to purchase access to this bot? DM <b>@biralov65</b> on Telegram.",
        "",
        f"<i>💡 Tip: You can paste a {stores} car link directly into this chat anytime to quickly add it to your watchlist!</i>",
    ])

    await update.effective_message.reply_text("\n".join(lines), parse_mode="HTML", disable_web_page_preview=True)


async def _add_pin(message: Any, svc: Services, tg_id: int, raw_pin: str, label: str | None = None) -> None:
    pin = normalize_pincode(raw_pin)
    if pin is None:
        await message.reply_text("❌ That's not a valid Indian PIN code. Send 6 digits, e.g. <code>400104</code>.", parse_mode="HTML")
        return
    current = await svc.db.count_pins(tg_id)
    if current >= svc.settings.max_pins_per_user:
        await message.reply_text(
            f"⚠️ You already monitor {current} PINs (limit {svc.settings.max_pins_per_user}). Remove one first."
        )
        return
    added = await svc.db.add_pin(tg_id, pin, label)
    if not added:
        await message.reply_text(f"📍 <b>{pin}</b> is already on your list.", parse_mode="HTML")
        return
    location = await svc.resolver.resolve(pin)
    if location and location.city:
        where = f"{location.city}, {location.state or 'India'}"
        note = f"Location resolved: <b>{esc(where)}</b>."
    elif location:
        note = "Location resolved from coordinates."
    else:
        note = (
            "⚠️ Could not resolve coordinates for this PIN yet. Add it to "
            "<code>data/pincode_overrides.json</code> or enable geocoding, otherwise "
            "lat/lon-dependent stores will skip it (they will not fake stock)."
        )
    await message.reply_text(
        f"✅ Monitoring <b>{pin}</b>.\n{note}\n\nI'll scan it on the next cycle, or run /scan now.",
        parse_mode="HTML",
    )


@access_required
async def cmd_addpin(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    svc = _svc(context)
    tg_id = await _ensure_user(update, svc)
    if not context.args:
        await update.effective_message.reply_text(
            "Send it like this: <code>/addpin 400104</code> (optionally a label: <code>/addpin 400104 home</code>)",
            parse_mode="HTML",
        )
        return
    label = " ".join(context.args[1:]).strip() or None
    await _add_pin(update.effective_message, svc, tg_id, context.args[0], label)


@access_required
async def cmd_removepin(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    svc = _svc(context)
    tg_id = await _ensure_user(update, svc)
    if not context.args:
        pins = await svc.db.list_pins(tg_id)
        if not pins:
            await update.effective_message.reply_text(
                "You have no monitored PINs. Add one: <code>/addpin 400104</code>",
                parse_mode="HTML",
            )
            return
        lines = [
            "📍 <b>Remove a PIN code</b>\n",
            "Tap a PIN below to remove it, or use: <code>/removepin 400104</code>\n",
        ]
        for entry in pins:
            label = f" · {esc(entry['label'])}" if entry.get("label") else ""
            lines.append(f"• <code>{entry['pincode']}</code>{label}")
        await update.effective_message.reply_text(
            "\n".join(lines), parse_mode="HTML", reply_markup=pins_keyboard(pins)
        )
        return

    raw_pins = re.findall(r"\b\d{6}\b", " ".join(context.args))
    if not raw_pins:
        pin = normalize_pincode(context.args[0])
        if pin:
            raw_pins = [pin]
        else:
            await update.effective_message.reply_text(
                "❌ Invalid PIN code. Send a 6-digit Indian PIN, e.g. <code>/removepin 400104</code>.",
                parse_mode="HTML",
            )
            return

    results: list[str] = []
    for pin in raw_pins:
        removed = await svc.db.remove_pin(tg_id, pin)
        if removed:
            results.append(f"🗑 Removed <b>{pin}</b>.")
        else:
            results.append(f"📍 <b>{pin}</b> wasn't on your list.")
    await update.effective_message.reply_text("\n".join(results), parse_mode="HTML")


@access_required
async def cmd_listpins(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    svc = _svc(context)
    tg_id = await _ensure_user(update, svc)
    pins = await svc.db.list_pins(tg_id)
    if not pins:
        await update.effective_message.reply_text(
            "No PINs yet. Add one: <code>/addpin 400104</code>", parse_mode="HTML"
        )
        return
    lines = [f"📍 <b>Your PIN codes ({len(pins)})</b>", ""]
    for entry in pins:
        label = f" · {esc(entry['label'])}" if entry.get("label") else ""
        lines.append(f"• <code>{entry['pincode']}</code>{label}")
    lines.append("\nTap a PIN to remove it.")
    await update.effective_message.reply_text(
        "\n".join(lines), parse_mode="HTML", reply_markup=pins_keyboard(pins)
    )


@access_required
async def cmd_scan(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    svc = _svc(context)
    tg_id = await _ensure_user(update, svc)
    pins = await svc.db.pins_for_user(tg_id)
    if not pins:
        await update.effective_message.reply_text(
            "No PINs to scan. Add one: <code>/addpin 400104</code>", parse_mode="HTML"
        )
        return
    if _is_cloud_sync_only(svc):
        text, kb = await _cloud_sync_status_reply(svc, pins)
        await update.effective_message.reply_text(
            text, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True
        )
        return
    now = time.monotonic()
    last = svc.scan_cooldowns.get(tg_id, 0.0)
    if now - last < SCAN_COOLDOWN_SECONDS:
        wait = int(SCAN_COOLDOWN_SECONDS - (now - last))
        await update.effective_message.reply_text(f"⏳ Easy — try again in {wait}s.")
        return
    status = await update.effective_message.reply_text(
        f"🔍 Scanning {len(pins)} PIN(s) across enabled platforms…"
    )
    report = await svc.monitor.scan(pincodes=pins, trigger=f"manual:{tg_id}")
    if not report.skipped:
        svc.scan_cooldowns[tg_id] = time.monotonic()
    avail_count = await svc.db.count_available(pins)
    summary_text = report.summary()
    kb = None
    if avail_count > 0:
        summary_text += f"\n\n🔥 <b>{avail_count} cars</b> currently in stock across your PINs!"
        kb = InlineKeyboardMarkup(
            [[InlineKeyboardButton(f"🔥 View {avail_count} In-Stock Cars", callback_data=f"avail:{pins[0]}:0")]]
        )
    await status.edit_text(summary_text, parse_mode="HTML", reply_markup=kb)


@access_required
async def cmd_search(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    svc = _svc(context)
    tg_id = await _ensure_user(update, svc)
    query = " ".join(context.args).strip() or "hot wheels"
    pins = await svc.db.pins_for_user(tg_id)
    if not pins:
        await update.effective_message.reply_text(
            "Add a PIN first: <code>/addpin 400104</code>", parse_mode="HTML"
        )
        return
    if _is_cloud_sync_only(svc):
        text, kb = await _cloud_sync_status_reply(svc, pins, query=query)
        await update.effective_message.reply_text(
            text, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True
        )
        return
    pin = pins[0]
    location = await svc.resolver.resolve(pin)
    if location is None:
        await update.effective_message.reply_text(
            f"⚠️ PIN {pin} has no coordinates yet, so location-scoped stores can't be searched."
        )
        return

    note = await update.effective_message.reply_text(f"🔎 Searching “{query}” near {pin}…")
    found: list[Any] = []
    errors: list[str] = []
    for key, connector in svc.connectors.items():
        if key not in svc.settings.enabled_platforms or key == "mock":
            continue
        ctx = ScanContext(
            client=svc.http,
            settings=svc.settings,
            logger=logger,
            limiter=RateLimiter(svc.settings.platform_request_gap),
            purpose="search",
        )
        try:
            results = await connector.search(query, location, ctx)
        except PlatformError as exc:
            errors.append(f"{connector.label}: {esc(str(exc))[:120]}")
            continue
        except Exception as exc:  # never let one store break search
            logger.exception("search failed for %s", key)
            err_msg = str(exc)
            if not any(k in err_msg for k in ("Cloudflare", "COOKIE", "403", "WAF", "challenge")):
                errors.append(f"{connector.label}: {esc(err_msg)[:120]}")
            continue
        found.extend(result for result in results if is_hot_wheels(result.title))

    found.sort(key=lambda item: item.price if item.price is not None else 10**9)
    lines = [f"🔎 <b>LIVE SEARCH</b> — “{esc(query)}”", f"📍 PIN {pin}", ""]
    if not found:
        lines.append("No matching Hot Wheels listings right now.")
    for index, item in enumerate(found[:8], start=1):
        url = item.url or item.search_url
        stock = "🟢" if item.available else "🔴"
        title = esc(item.title)
        if url:
            safe_url = html.escape(str(url), quote=True)
            title_header = f'<a href="{safe_url}"><b>{index}. {title}</b></a>'
            link = f' · 🔗 <a href="{safe_url}">Buy / Direct Link</a>'
        else:
            title_header = f"<b>{index}. {title}</b>"
            link = ""
        lines.append(
            f"{stock} {title_header}\n"
            f"   💰 {fmt_inr(item.price)} · 🛒 {esc(connector_label(item.platform))}{link}"
        )
    lines.append("\n<i>Only listings that match the Hot Wheels brand are shown. "
                 "Links come from the platform response or its own search page.</i>")
    if errors and not found:
        user_facing_errors = [
            e for e in errors if "Cloudflare" not in e and "COOKIE" not in e and "403" not in e
        ]
        if user_facing_errors:
            lines.append("\n⚠️ " + "\n⚠️ ".join(user_facing_errors[:2]))
    await note.edit_text(
        truncate("\n".join(lines), 3900), parse_mode="HTML", disable_web_page_preview=True
    )


def connector_label(key: str) -> str:
    return platform_label(key)


@access_required
async def cmd_available(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    svc = _svc(context)
    tg_id = await _ensure_user(update, svc)
    target_pin = None
    if context.args:
        target_pin = normalize_pincode(context.args[0])
    text, keyboard = await _render_available(svc, tg_id, 0, pin=target_pin)
    await update.effective_message.reply_text(
        text, parse_mode="HTML", reply_markup=keyboard, disable_web_page_preview=True
    )


@access_required
async def cmd_history(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    svc = _svc(context)
    tg_id = await _ensure_user(update, svc)
    text, keyboard = await _render_history(svc, tg_id, 0)
    await update.effective_message.reply_text(
        text, parse_mode="HTML", reply_markup=keyboard, disable_web_page_preview=True
    )


async def cmd_platforms(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    svc = _svc(context)
    await _ensure_user(update, svc)
    lines = ["🛒 <b>Platforms</b>", ""]
    active_count = 0
    for key, connector in svc.connectors.items():
        if key not in svc.settings.enabled_platforms or key == "mock":
            continue
        active_count += 1
        badge = {
            "live": "🟢 live",
            "beta": "🟡 beta (unofficial endpoint)",
            "needs_config": "🟠 needs config",
            "test_only": "🧪 test only",
        }.get(connector.status, "⚪ " + connector.status)
        lines.append(f"<b>{esc(connector.label)}</b> — {badge}")
        lines.append(f"  <i>{esc(connector.notes)}</i>")
        if connector.health.get("last_ok"):
            lines.append(f"  Last OK: {humanize_delta(connector.health['last_ok'])}")
        if connector.health.get("last_error"):
            lines.append(f"  Last error: <code>{esc(str(connector.health['last_error'])[:150])}</code>")
        lines.append("")
    if active_count == 0:
        lines.append("No active platforms configured.")
        lines.append("")
    lines.append(
        "<i>No connector is called ‘live’ until it has been verified against real stock for "
        "your PIN. Failures are reported, never converted into fake availability.</i>"
    )
    await update.effective_message.reply_text(
        truncate("\n".join(lines), 3900), parse_mode="HTML", disable_web_page_preview=True
    )


async def _render_watchlist(svc: Services, tg_id: int, page: int = 0) -> tuple[str, InlineKeyboardMarkup]:
    alerts = await svc.db.get_specific_alerts(tg_id)
    prefs = await svc.db.get_prefs(tg_id)
    wl_only = bool(prefs.get("watchlist_only", False))
    if not alerts:
        mode_str = "ON (Zero Spam) ✅" if wl_only else "OFF (All Stock Alerts) 📢"
        stores = _enabled_store_names(svc)
        text = (
            "🎯 <b>Specific Car Alerts (Watchlist)</b>\n\n"
            "You have no specific car alerts set up.\n\n"
            f"🛡️ <b>Watchlist-Only Mode:</b> {mode_str}\n\n"
            f"With specific alerts, you can pick a platform (e.g. {stores}), select your delivery PIN, "
            "and paste the direct links of the exact cars you want.\n\n"
            "🔒 <b>Strict Alert Filtering:</b>\n"
            "The bot will <b>ONLY alert you</b> when your chosen cars become available at that PIN, "
            "and will never alert you about any other cars."
        )
        keyboard = InlineKeyboardMarkup([
            [InlineKeyboardButton("➕ Add Car Link", callback_data="watch:start")],
            [InlineKeyboardButton(f"🛡️ Watchlist Only: {'ON ✅' if wl_only else 'OFF ⛔'}", callback_data="toggle:watchlist_only_wl")],
            [InlineKeyboardButton("« Main Menu", callback_data="menu:main")],
        ])
        return text, keyboard

    total_pages = max(1, math.ceil(len(alerts) / WATCHLIST_PAGE_SIZE))
    page = max(0, min(page, total_pages - 1))
    page_alerts = alerts[page * WATCHLIST_PAGE_SIZE : (page + 1) * WATCHLIST_PAGE_SIZE]

    grouped: dict[str, list[dict[str, Any]]] = {}
    for a in page_alerts:
        key = f"{platform_label(a['platform'])} · PIN {a['pincode']}"
        grouped.setdefault(key, []).append(a)

    mode_badge = (
        "🛡️ <b>Mode: Watchlist Only (Zero Spam)</b>\n<i>Strict Mode: You will ONLY receive alerts when these exact cars are in stock. All other cars are muted.</i>\n"
        if wl_only
        else "📢 <b>Mode: All Stock Alerts (Default)</b>\n<i>Normal Mode: You receive alerts for ALL cars in your PINs, plus priority alerts for watched cars.</i>\n"
    )
    page_suffix = f" · Page {page + 1}/{total_pages}" if total_pages > 1 else ""
    lines = [
        f"🎯 <b>Your Specific Alerts ({len(alerts)} watched{page_suffix})</b>",
        f"{mode_badge}",
    ]
    running_idx = page * WATCHLIST_PAGE_SIZE + 1
    for group_name, items in grouped.items():
        lines.append(f"<b>{esc(group_name)}</b> ({len(items)} shown):")
        for item in items:
            title = item.get("title") or item.get("product_id") or "Hot Wheels Car"
            url = item.get("url") or "#"
            safe_url = html.escape(url, quote=True)
            lines.append(f"{running_idx}. 🏎️ <a href=\"{safe_url}\">{esc(title)}</a>")
            running_idx += 1
        lines.append("")

    lines.append("Tap a car button below to remove it from your alerts:")
    return "\n".join(lines), watchlist_keyboard(
        alerts, watchlist_only=wl_only, page=page, page_size=WATCHLIST_PAGE_SIZE
    )


@access_required
async def cmd_watch(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    svc = _svc(context)
    tg_id = await _ensure_user(update, svc)

    if context.args:
        user_input = " ".join(context.args).strip()
        urls = extract_product_urls(user_input) or [user_input]
        await _dispatch_watch_urls(update.effective_message, svc, context, tg_id, urls)
        return

    platforms = get_watchable_platforms(svc)
    text = (
        "🎯 <b>Specific Car Alerts Setup</b>\n\n"
        "Configure custom alerts for exact Hot Wheels models:\n"
        "1. Select the shopping platform\n"
        "2. Select your delivery PIN code\n"
        "3. Send the product links one by one (up to 10 or more)\n\n"
        "🔒 <b>Strict Alert Filtering:</b>\n"
        "The bot will <b>ONLY alert you</b> when your chosen cars become available at your PIN, "
        "and will never spam you about other cars.\n\n"
        "Select the platform to begin:"
    )
    await update.effective_message.reply_text(
        text, parse_mode="HTML", reply_markup=watch_platform_keyboard(platforms)
    )


@access_required
async def cmd_watchlist(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    svc = _svc(context)
    tg_id = await _ensure_user(update, svc)
    text, keyboard = await _render_watchlist(svc, tg_id)
    await update.effective_message.reply_text(
        text, parse_mode="HTML", reply_markup=keyboard, disable_web_page_preview=True
    )


def _format_settings_text(svc: Services, prefs: dict[str, Any], enabled: bool, blocker_text: str) -> str:
    wl_only = bool(prefs.get("watchlist_only", False))
    active_keys = _enabled_store_keys(svc)
    lines = [
        "⚙️ <b>Settings</b>",
        "",
        f"🔔 Alerts: <b>{'ON' if enabled else 'OFF'}</b>",
        f"🎯 Watchlist-only alerts: <b>{'ON (Zero spam — only watched cars)' if wl_only else 'OFF (All cars in stock)'}</b>",
    ]
    if "blinkit" in active_keys:
        lines.append(f"⚡ Blinkit alerts: <b>{'ON' if prefs.get('platform_blinkit', True) else 'OFF'}</b>")
    if "firstcry" in active_keys:
        lines.append(f"🛍 FirstCry alerts: <b>{'ON' if prefs.get('platform_firstcry', True) else 'OFF'}</b>")
    lines.extend([
        f"💸 Price-drop alerts: <b>{'ON' if prefs.get('price_alerts') else 'OFF'}</b>",
        f"🖼 Product images: <b>{'ON' if prefs.get('images') else 'OFF'}</b>",
        "",
        f"⏱ Scan interval: {svc.settings.scan_interval}s per cycle",
        f"📄 Page size: {svc.settings.pages_per_message}",
    ])
    return "\n".join(lines) + blocker_text


@access_required
async def cmd_settings(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    svc = _svc(context)
    tg_id = await _ensure_user(update, svc)
    user = await svc.db.get_user(tg_id)
    prefs = await svc.db.get_prefs(tg_id)
    enabled = bool(user and user["notifications"])
    blocker_text, _ = await _alert_blocker_notice(svc, tg_id, include_buttons=False)
    text = _format_settings_text(svc, prefs, enabled, blocker_text)
    await update.effective_message.reply_text(
        text,
        parse_mode="HTML",
        reply_markup=settings_keyboard(prefs, enabled, svc.settings.enabled_platforms),
    )


async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    svc = _svc(context)
    tg_id = await _ensure_user(update, svc)
    status = await svc.monitor.status()
    pins = await svc.db.count_pins(tg_id)
    uptime = datetime.now() - svc.started_at
    hours, remainder = divmod(int(uptime.total_seconds()), 3600)
    minutes = remainder // 60

    lines = [
        "📊 <b>Radar status</b>",
        "",
        f"🟢 Uptime: {hours}h {minutes}m",
        f"🔁 Cycles completed: {status['cycles']}",
        f"⏱ Interval: ~{svc.settings.scan_interval}s",
        f"🛠 Maintenance: {'ON' if status['maintenance'] else 'off'}",
        f"🏃 Scan running: {'yes' if status['scanning'] else 'no'}",
        f"📍 Your PINs: {pins}",
        f"🕒 Last successful scan: {humanize_delta(status['last_success'])}",
        "",
        "<b>Last per platform</b>",
    ]
    per_platform = status.get("platforms") or {}
    shown = 0
    for key, connector in svc.connectors.items():
        if key not in svc.settings.enabled_platforms or key == "mock":
            continue
        shown += 1
        run = per_platform.get(key)
        if run:
            icon = "✅" if run["status"] == "ok" else "⚠️"
            lines.append(
                f"{icon} {esc(connector.label)}: {humanize_delta(run['finished_at'])} · "
                f"{run['found']} found · PIN {run['pin_code']}"
            )
        else:
            lines.append(f"⚪ {esc(connector.label)}: no scans yet")
    if shown == 0:
        lines.append("⚪ No active platforms enabled")
    blocker_text, blocker_btns = await _alert_blocker_notice(svc, tg_id)
    status_text = truncate("\n".join(lines) + blocker_text, 3900)
    await update.effective_message.reply_text(
        status_text,
        parse_mode="HTML",
        disable_web_page_preview=True,
        reply_markup=InlineKeyboardMarkup(blocker_btns) if blocker_btns else None,
    )


@access_required
async def cmd_stop(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    svc = _svc(context)
    tg_id = await _ensure_user(update, svc)
    await svc.db.set_notifications(tg_id, False)
    await update.effective_message.reply_text("🔕 Alerts paused. /resume when you're ready.")


@access_required
async def cmd_resume(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    svc = _svc(context)
    tg_id = await _ensure_user(update, svc)
    await svc.db.set_notifications(tg_id, True)
    await update.effective_message.reply_text("🔔 Alerts back on.")


# ---------------------------------------------------------------------- admin & tokens


async def cmd_admin(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    svc = _svc(context)
    tg_id = await _ensure_user(update, svc)
    args = context.args or []
    password_attempt = " ".join(args).strip()

    is_adm = await _is_admin(tg_id, svc)
    if not is_adm:
        if password_attempt and svc.settings.admin_password and password_attempt == svc.settings.admin_password:
            await svc.db.add_admin(tg_id)
            is_adm = True
            await update.effective_message.reply_text(
                "👑 <b>Admin Privileges Granted!</b>\n\n"
                "Your Telegram account has been permanently registered as an Admin.",
                parse_mode="HTML",
            )
        else:
            await update.effective_message.reply_text(
                "⛔ <b>Access Denied.</b>", parse_mode="HTML"
            )
            return

    await _render_admin_panel(update.effective_message, svc)


async def _render_admin_panel(message: Any, svc: Services) -> None:
    stats = await svc.db.stats()
    tokens = await svc.db.list_tokens(50)
    unused_tokens = sum(1 for t in tokens if not t.get("used_by"))
    is_maint = await svc.db.is_maintenance()
    maint_badge = "🔴 <b>MAINTENANCE ACTIVE</b>" if is_maint else "🟢 <b>Normal (Online)</b>"
    text = (
        "👑 <b>ADMIN CONTROL CENTER</b>\n\n"
        f"Mode: {maint_badge}\n"
        f"👥 <b>Subscribers:</b> {stats['users']} · 📍 <b>PINs:</b> {stats['pins']}\n"
        f"🏎️ <b>Tracked:</b> {stats['products']} · 🟢 <b>Available:</b> {stats['available']}\n"
        f"🎫 <b>Unused Passes:</b> {unused_tokens} · 🏷️ <b>Total Generated:</b> {len(tokens)}\n\n"
        "<b>Admin Actions:</b>\n"
        "• <code>/gentoken</code> — Generate customer token\n"
        "• <code>/tokens</code> — View customer tokens\n"
        "• <code>/users</code> — View subscribers & remove users\n"
        "• <code>/revoke &lt;ID&gt;</code> — Remove user subscription\n"
        "• <code>/maintenance on|off</code> — Toggle maintenance\n"
        "• <code>/broadcast &lt;msg&gt;</code> — Announcement to all users\n"
        "• <code>/cookies &lt;store&gt; &lt;val&gt;</code> — Set store session cookies\n"
        "• <code>/scanall</code> — Scan all monitored PINs\n"
        "• <code>/logs</code> — View recent scan errors"
    )
    if hasattr(message, "edit_text"):
        try:
            await message.edit_text(text, parse_mode="HTML", reply_markup=admin_keyboard(is_maint))
            return
        except BadRequest:
            pass
    await message.reply_text(text, parse_mode="HTML", reply_markup=admin_keyboard(is_maint))


@admin_only
async def cmd_gentoken(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    svc = _svc(context)
    user_id = update.effective_user.id
    args = context.args or []
    count = 1
    if args and args[0].isdigit():
        count = max(1, min(100, int(args[0])))

    if count == 1:
        token = await svc.db.create_access_token(user_id)
        text = (
            "🎫 <b>NEW CUSTOMER TOKEN GENERATED</b>\n\n"
            "Send this token to your customer after they pay:\n\n"
            f"<code>{token}</code>\n\n"
            "<i>(Customer can tap the code above to copy it)</i>\n\n"
            "🔒 <b>Security Notice:</b>\n"
            "• One-time use only (binds to customer's account upon redemption)\n"
            "• Cannot be shared or reused by others\n\n"
            "<b>Customer Instructions:</b>\n"
            "Tell them to open the bot and send:\n"
            f"<code>/redeem {token}</code>"
        )
        await update.effective_message.reply_text(
            text,
            parse_mode="HTML",
            reply_markup=token_created_keyboard(),
        )
    else:
        tokens = [await svc.db.create_access_token(user_id) for _ in range(count)]
        lines = [f"🎫 <b>{count} CUSTOMER TOKENS GENERATED</b>\n"]
        for t in tokens:
            lines.append(f"• <code>{t}</code>")
        lines.append("\n<i>(Tap any code to copy. Customers redeem with /redeem [code])</i>")
        await update.effective_message.reply_text(
            truncate("\n".join(lines), 3900),
            parse_mode="HTML",
            reply_markup=tokens_list_keyboard(),
        )


@admin_only
async def cmd_tokens(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    svc = _svc(context)
    args = context.args or []
    limit = 35
    if args and args[0].isdigit():
        limit = max(1, int(args[0]))
    tokens = await svc.db.list_tokens(limit)
    if not tokens:
        await update.effective_message.reply_text(
            "📋 <b>Customer Access Tokens</b>\n\nNo tokens generated yet. Click below to generate one.",
            parse_mode="HTML",
            reply_markup=tokens_list_keyboard(),
        )
        return

    lines = [f"📋 <b>Customer Access Tokens (Last {limit})</b>\n"]
    for t in tokens:
        if t.get("used_by"):
            user_info = f"@{esc(t.get('username'))}" if t.get("username") else f"ID: {t['used_by']}"
            status = f"🔴 <b>Used</b> by {user_info}"
        else:
            status = "🟢 <b>Available (Ready to sell)</b>"
        lines.append(f"• <code>{t['token']}</code> — {status}")

    await update.effective_message.reply_text(
        truncate("\n".join(lines), 3900),
        parse_mode="HTML",
        reply_markup=tokens_list_keyboard(),
    )


async def cmd_redeem(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    svc = _svc(context)
    tg_id = await _ensure_user(update, svc)
    if await svc.db.is_maintenance() and not await _is_admin(tg_id, svc):
        await update.effective_message.reply_text(
            "🛠 <b>Bot Under Maintenance</b>\n\n"
            "Token redemption is temporarily paused during maintenance. "
            "Please check back shortly!",
            parse_mode="HTML",
        )
        return
    args = context.args or []
    token = " ".join(args).strip()
    if not token:
        await update.effective_message.reply_text(
            "Usage: <code>/redeem HW-XXXX-XXXX-XXXX</code>\n\nEnter the access token provided by the admin.",
            parse_mode="HTML",
        )
        return

    ok, msg = await svc.db.redeem_token(token, tg_id)
    if not ok:
        await update.effective_message.reply_text(f"⚠️ {msg}", parse_mode="HTML")
        return

    text = (
        "🎉 <b>VIP ACCESS UNLOCKED!</b>\n\n"
        f"{msg}\n\n"
        "Your account is now activated. You have full access to real-time Hot Wheels stock radar!\n\n"
        "<b>Next Steps:</b>\n"
        "1. Add your delivery PIN: <code>/addpin 400104</code>\n"
        "2. Check current stock: <code>/scan</code> or <code>/available</code>"
    )
    is_adm = await _is_admin(tg_id, svc)
    await update.effective_message.reply_text(
        text,
        parse_mode="HTML",
        reply_markup=_main_menu(svc, is_admin=is_adm),
    )


@admin_only
async def cmd_broadcast(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    svc = _svc(context)
    message = " ".join(context.args).strip()
    if not message:
        await update.effective_message.reply_text("Usage: <code>/broadcast your text</code>", parse_mode="HTML")
        return
    user_ids = await svc.db.all_user_ids()
    status = await update.effective_message.reply_text(f"📣 Broadcasting to {len(user_ids)} users…")
    sent, failed = await svc.notifier.broadcast(user_ids, message)
    await status.edit_text(f"📣 Broadcast done: {sent} sent, {failed} failed.")


@admin_only
async def cmd_users(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    svc = _svc(context)
    rows = await svc.db.users_overview(40)
    if not rows:
        await update.effective_message.reply_text(
            "👥 <b>No active subscribers found.</b>\nNo customers have redeemed an access token yet.",
            parse_mode="HTML",
            reply_markup=admin_keyboard(),
        )
        return
    lines = [f"👥 <b>Active Subscribers ({len(rows)})</b>", "Users who redeemed an access token:\n"]
    for row in rows:
        name = row.get("username") or row.get("first_name") or "anon"
        user_tag = f"@{esc(name)}" if row.get("username") else esc(name)
        lines.append(
            f"• <code>{row['tg_id']}</code> {user_tag}\n"
            f"  Token: <code>{row.get('token', 'N/A')}</code> · {row['pin_count']} PINs · "
            f"alerts {'on' if row['notifications'] else 'off'}"
        )
    lines.append("\nTap a user below to remove their subscription, or use <code>/revoke [ID]</code>:")
    await update.effective_message.reply_text(
        truncate("\n".join(lines), 3900),
        parse_mode="HTML",
        reply_markup=subscribed_users_keyboard(rows),
    )


@admin_only
async def cmd_revoke(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    svc = _svc(context)
    if not context.args:
        await update.effective_message.reply_text(
            "Usage: <code>/revoke [telegram_id]</code>\n"
            "Example: <code>/revoke 123456789</code>\n\n"
            "Tip: You can also use /users to tap and remove users directly.",
            parse_mode="HTML",
        )
        return
    try:
        target_id = int(context.args[0].strip())
    except ValueError:
        await update.effective_message.reply_text("❌ Please provide a numeric Telegram ID.")
        return

    if await _is_admin(target_id, svc):
        await update.effective_message.reply_text("❌ Cannot revoke an admin account.")
        return

    revoked = await svc.db.revoke_user_access(target_id)
    if revoked:
        try:
            await svc.notifier.bot.send_message(
                target_id,
                "⚠️ <b>Your Hot Wheels Radar access pass has been revoked by the administrator.</b>",
                parse_mode="HTML",
            )
        except TelegramError:
            pass
        await update.effective_message.reply_text(
            f"✅ Successfully revoked user <code>{target_id}</code>. Their subscription and PINs have been deactivated.",
            parse_mode="HTML",
        )
    else:
        await update.effective_message.reply_text(
            f"⚠️ User <code>{target_id}</code> not found or does not have an active subscription.",
            parse_mode="HTML",
        )


@admin_only
async def cmd_stats(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    svc = _svc(context)
    stats = await svc.db.stats()
    text = (
        "📈 <b>Radar stats</b>\n\n"
        f"👥 Users: {stats['users']}\n"
        f"📍 PINs: {stats['pins']}\n"
        f"🧾 Tracked products: {stats['products']}\n"
        f"🟢 Currently available: {stats['available']}\n"
        f"📨 Alerts sent: {stats['alerts']}\n"
        f"🔄 Scan runs: {stats['scans']}\n"
    )
    await update.effective_message.reply_text(text, parse_mode="HTML", reply_markup=admin_keyboard())


@admin_only
async def cmd_scanall(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    svc = _svc(context)
    if _is_cloud_sync_only(svc):
        pins = await svc.db.all_pincodes()
        text, kb = await _cloud_sync_status_reply(svc, pins)
        await update.effective_message.reply_text(
            text, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True
        )
        return
    status = await update.effective_message.reply_text("🔄 Full scan started…")
    report = await svc.monitor.scan(trigger=f"admin:{update.effective_user.id}")
    await status.edit_text(report.summary(), parse_mode="HTML")


@admin_only
async def cmd_logs(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    svc = _svc(context)
    errors = await svc.db.recent_errors(20)
    if not errors:
        await update.effective_message.reply_text("✅ No scan errors recorded.")
        return
    lines = ["🧾 <b>Recent scan errors</b>", ""]
    grouped: list[dict[str, Any]] = []
    for row in errors:
        plat = str(row["platform"])
        err = str(row["error"] or "")
        pin = str(row["pin_code"] or "")
        ts = str(row["finished_at"] or "")
        if grouped and grouped[-1]["platform"] == plat and grouped[-1]["error"] == err:
            if pin not in grouped[-1]["pins"]:
                grouped[-1]["pins"].append(pin)
        else:
            grouped.append({"platform": plat, "error": err, "pins": [pin], "finished_at": ts})

    for item in grouped[:10]:
        pin_str = ", ".join(item["pins"][:5])
        if len(item["pins"]) > 5:
            pin_str += f" (+{len(item['pins']) - 5} more)"
        err_msg = esc(item["error"][:200])
        lines.append(
            f"• <b>{esc(item['platform'])}</b> / PIN {esc(pin_str)} · {esc(item['finished_at'])}\n"
            f"  <code>{err_msg}</code>"
        )
        if "COOKIE" in item["error"] or "Cloudflare" in item["error"]:
            lines.append(f"  💡 <i>Update with: /cookies {esc(item['platform'])} &lt;cookie_string&gt;</i>")
    await update.effective_message.reply_text(truncate("\n".join(lines), 3900), parse_mode="HTML")


@admin_only
async def cmd_maintenance(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    svc = _svc(context)
    argument = (context.args[0].lower() if context.args else "").strip()
    current = await svc.db.is_maintenance()
    if argument in {"on", "start", "1", "true"}:
        target = True
    elif argument in {"off", "stop", "0", "false"}:
        target = False
    else:
        target = not current
    await svc.db.state_set("maintenance", "on" if target else "off")
    await update.effective_message.reply_text(
        "🛠 <b>Maintenance mode is now ON.</b>\n\n"
        "• Non-admin users are blocked from all bot features with a maintenance notice.\n"
        "• Background scans are paused.\n"
        "• Admin commands (/admin, /maintenance) remain functional." if target
        else "✅ <b>Maintenance mode is now OFF.</b>\n\n"
        "• All bot features, menus, and scheduled scans are fully resumed for users.",
        parse_mode="HTML",
    )


@admin_only
async def cmd_cookies(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    svc = _svc(context)
    args = context.args or []
    if not args:
        await update.effective_message.reply_text(
            "🍪 <b>Cookie Manager (Admin Only)</b>\n\n"
            "Update store session cookies on the fly without SSH or restarting.\n\n"
            "<b>Usage:</b>\n"
            "<code>/cookies &lt;store&gt; &lt;cookie_string&gt;</code>\n\n"
            "<b>Supported stores:</b> <code>blinkit</code>, <code>firstcry</code>, <code>zepto</code>, <code>instamart</code>\n\n"
            "<b>Example:</b>\n"
            "<code>/cookies blinkit __cf_bm=...; gr_1_lat=19.13...</code>",
            parse_mode="HTML",
        )
        return

    platform = args[0].strip().lower()
    cookie_str = " ".join(args[1:]).strip()
    if not cookie_str:
        await update.effective_message.reply_text(
            f"Please provide the cookie string for <code>{esc(platform)}</code>.\n"
            f"Usage: <code>/cookies {esc(platform)} &lt;cookie_string&gt;</code>",
            parse_mode="HTML",
        )
        return

    if platform not in ("blinkit", "firstcry", "zepto", "instamart"):
        await update.effective_message.reply_text(
            f"Unknown platform: <code>{esc(platform)}</code>.\nMust be blinkit, firstcry, zepto, or instamart.",
            parse_mode="HTML",
        )
        return

    from utils.helpers import parse_cookie_header
    from dataclasses import replace
    import os
    import re
    import config as cfg

    # 1. Update in-memory connector (replace expired cookies and drop stale caches)
    connector = svc.connectors.get(platform)
    if connector:
        connector.challenged_until = 0
        connector._consecutive_challenges = 0
        connector._last_challenge_alert = 0.0
        if hasattr(connector, "_cookies"):
            parsed = parse_cookie_header(cookie_str)
            connector._cookies.clear()
            connector._cookies.update(parsed)
        for cache_attr in ("_search_cache", "_serv_cache", "_bestseller_extras"):
            cache = getattr(connector, cache_attr, None)
            if hasattr(cache, "clear"):
                cache.clear()

    # 2. Update settings in memory
    env_var_map = {
        "blinkit": "BLINKIT_COOKIES",
        "firstcry": "FIRSTCRY_COOKIES",
        "zepto": "ZEPTO_COOKIES",
        "instamart": "INSTAMART_COOKIES",
    }
    env_var = env_var_map[platform]
    try:
        svc.settings = replace(svc.settings, **{env_var.lower(): cookie_str})
    except Exception:
        pass

    # 3. Persist to env file
    env_path = cfg.BASE_DIR / (os.getenv("ENV_FILE") or ".env")
    if env_path.exists():
        try:
            content = env_path.read_text(encoding="utf-8")
            pattern = re.compile(rf"^{env_var}=.*$", re.MULTILINE)
            newline = f'{env_var}="{cookie_str}"'
            if pattern.search(content):
                content = pattern.sub(lambda _: newline, content)
            else:
                content += f"\n{newline}\n"
            env_path.write_text(content, encoding="utf-8")
        except Exception as exc:
            svc.logger.warning("could not write %s: %s", env_path.name, exc)

    test_msg = await update.effective_message.reply_text(
        f"🍪 Saved cookies for <b>{platform.title()}</b>! Testing connection...",
        parse_mode="HTML",
    )

    try:
        if connector and getattr(connector, "is_national", False):
            pin = "110015"
        else:
            pins = await svc.db.all_pincodes()
            pin = pins[0] if pins else "400104"
        outcome = await svc.monitor._scan_pair(platform, pin, "manual")
        if outcome.error:
            await test_msg.edit_text(
                f"⚠️ <b>{platform.title()} Cookies Saved</b>, but test scan failed:\n"
                f"PIN: <code>{pin}</code>\n"
                f"<code>{esc(outcome.error[:200])}</code>\n\n"
                f"Please ensure cookies were copied from an active browser session.",
                parse_mode="HTML",
            )
        else:
            await test_msg.edit_text(
                f"✅ <b>{platform.title()} Cookies Verified!</b>\n\n"
                f"Successfully scanned PIN <code>{pin}</code>.\n"
                f"Found <b>{outcome.found}</b> listings in stock.",
                parse_mode="HTML",
            )
    except Exception as exc:
        err = str(exc)
        await test_msg.edit_text(
            f"⚠️ <b>{platform.title()} Cookies Saved</b>, but test scan reported:\n"
            f"<code>{esc(err[:200])}</code>",
            parse_mode="HTML",
        )


# ------------------------------------------------------------------ callbacks


async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if query is None:
        return
    svc = _svc(context)
    tg_id = await _ensure_user(update, svc)
    data = query.data or ""

    if await svc.db.is_maintenance() and not await _is_admin(tg_id, svc):
        await query.answer(
            "🛠 Bot is currently under maintenance. Please check back later.",
            show_alert=True,
        )
        return

    try:
        if data == "noop":
            await query.answer()
            return

        if data.startswith("check:"):
            if not await _has_access(tg_id, svc):
                await query.answer("🔒 Access pass required. Please redeem a token.", show_alert=True)
                return
            row_id = int(data.split(":", 1)[1])
            await query.answer("Checking the store…")
            result = await svc.monitor.recheck_row(row_id)
            row = result.row
            if row is None:
                await _edit_message(query, f"⚠️ {esc(result.message)}")
                return
            icon = "🟢" if row["available"] else "🔴"
            text = (
                f"🔄 <b>RECHECK</b>\n\n"
                f"{icon} <b>{esc(row['title'])}</b>\n"
                f"💰 {fmt_inr(row['price'])} · 🛒 {esc(platform_label(row['platform']))}\n"
                f"📍 PIN {esc(row['pin_code'])}\n"
                f"🕒 Checked {fmt_ist(None)}\n\n"
                f"<i>{esc(result.message)}</i>"
            )
            await _edit_message(query, text, product_keyboard(row))
            return

        if data.startswith("avail:"):
            if not await _has_access(tg_id, svc):
                await query.answer("🔒 Access pass required. Please redeem a token.", show_alert=True)
                return
            _, target_pin, page_raw = data.split(":", 2)
            page = int(page_raw)
            text, keyboard = await _render_available(svc, tg_id, page=page, pin=target_pin)
            await query.answer()
            await _edit_message(query, text, keyboard)
            return

        if data.startswith("page:"):
            if not await _has_access(tg_id, svc):
                await query.answer("🔒 Access pass required. Please redeem a token.", show_alert=True)
                return
            _, kind, page_raw = data.split(":", 2)
            page = int(page_raw)
            if kind == "available":
                text, keyboard = await _render_available(svc, tg_id, page)
            else:
                text, keyboard = await _render_history(svc, tg_id, page)
            await query.answer()
            await _edit_message(query, text, keyboard)
            return

        if data.startswith("pin:del:"):
            if not await _has_access(tg_id, svc):
                await query.answer("🔒 Access pass required. Please redeem a token.", show_alert=True)
                return
            pin = normalize_pincode(data.rsplit(":", 1)[1])
            removed = False
            if pin:
                removed = await svc.db.remove_pin(tg_id, pin)
            if removed:
                await query.answer(f"Removed {pin}")
            else:
                await query.answer(f"Removed {pin or 'PIN'}", show_alert=False)

            pins = await svc.db.list_pins(tg_id)
            if pins:
                lines = [f"📍 <b>Your PIN codes ({len(pins)})</b>", ""]
                for entry in pins:
                    label = f" · {esc(entry['label'])}" if entry.get("label") else ""
                    lines.append(f"• <code>{entry['pincode']}</code>{label}")
                lines.append("\nTap a PIN to remove it.")
                await _edit_message(query, "\n".join(lines), pins_keyboard(pins))
            else:
                await _edit_message(
                    query,
                    "No PINs left. Add one: <code>/addpin 400104</code>",
                    InlineKeyboardMarkup([[InlineKeyboardButton("« Main Menu", callback_data="menu:main")]]),
                )
            return

        if data.startswith("blocker:"):
            if not await _has_access(tg_id, svc):
                await query.answer("🔒 Access pass required.", show_alert=True)
                return
            action = data.split(":", 1)[1]
            if action == "resume":
                await svc.db.set_notifications(tg_id, True)
                await query.answer("🔔 Alerts resumed!")
            elif action == "enable_firstcry":
                await svc.db.update_prefs(tg_id, platform_firstcry=True)
                await query.answer("🛍 FirstCry alerts enabled!")
            elif action == "enable_blinkit":
                await svc.db.update_prefs(tg_id, platform_blinkit=True)
                await query.answer("⚡ Blinkit alerts enabled!")
            elif action == "all_stock":
                await svc.db.update_prefs(tg_id, watchlist_only=False)
                await query.answer("📢 Switched to all stock alerts!")
            is_adm = await _is_admin(tg_id, svc)
            blocker_text, blocker_btns = await _alert_blocker_notice(svc, tg_id)
            menu = _main_menu(svc, is_admin=is_adm)
            if blocker_btns:
                menu = InlineKeyboardMarkup(blocker_btns + list(menu.inline_keyboard))
            stores = _enabled_store_names(svc)
            await _edit_message(
                query,
                "✅ <b>Alert settings updated!</b>" + (blocker_text or f"\n\nYou will receive {stores} Hot Wheels restock alerts automatically."),
                menu,
            )
            return

        if data.startswith("toggle:"):
            if not await _has_access(tg_id, svc):
                await query.answer("🔒 Access pass required. Please redeem a token.", show_alert=True)
                return
            kind = data.split(":", 1)[1]
            if kind == "notify":
                user = await svc.db.get_user(tg_id)
                target = not bool(user and user["notifications"])
                await svc.db.set_notifications(tg_id, target)
            elif kind in {"watchlist_only", "watchlist_only_wl"}:
                prefs = await svc.db.get_prefs(tg_id)
                target = not bool(prefs.get("watchlist_only", False))
                await svc.db.update_prefs(tg_id, watchlist_only=target)
                if kind == "watchlist_only_wl":
                    await query.answer("Watchlist-only mode toggled!")
                    text_wl, kb_wl = await _render_watchlist(svc, tg_id)
                    await _edit_message(query, text_wl, kb_wl)
                    return
            elif kind == "platform_blinkit":
                prefs = await svc.db.get_prefs(tg_id)
                await svc.db.update_prefs(tg_id, platform_blinkit=not prefs.get("platform_blinkit", True))
            elif kind == "platform_firstcry":
                prefs = await svc.db.get_prefs(tg_id)
                await svc.db.update_prefs(tg_id, platform_firstcry=not prefs.get("platform_firstcry", True))
            elif kind == "price":
                prefs = await svc.db.get_prefs(tg_id)
                await svc.db.update_prefs(tg_id, price_alerts=not prefs.get("price_alerts", True))
            elif kind == "images":
                prefs = await svc.db.get_prefs(tg_id)
                await svc.db.update_prefs(tg_id, images=not prefs.get("images", True))
            await query.answer("Saved")
            user = await svc.db.get_user(tg_id)
            prefs = await svc.db.get_prefs(tg_id)
            enabled = bool(user and user["notifications"])
            blocker_text, _ = await _alert_blocker_notice(svc, tg_id, include_buttons=False)
            await _edit_message(
                query,
                _format_settings_text(svc, prefs, enabled, blocker_text),
                settings_keyboard(prefs, enabled, svc.settings.enabled_platforms),
            )
            return

        if data.startswith("watch:"):
            if not await _has_access(tg_id, svc):
                await query.answer("🔒 Access pass required. Please redeem a token.", show_alert=True)
                return

            if data == "watch:start":
                await query.answer()
                platforms = get_watchable_platforms(svc)
                text = (
                    "🎯 <b>Specific Car Alerts Setup</b>\n\n"
                    "Select the shopping platform to monitor:"
                )
                await _edit_message(query, text, watch_platform_keyboard(platforms))
                return

            if data.startswith("watch:platform:"):
                platform = data.split(":", 2)[2]
                user_pins = await svc.db.pins_for_user(tg_id)
                await query.answer()
                if user_pins:
                    text = (
                        f"🎯 <b>Specific Alert · {esc(platform_label(platform))}</b>\n\n"
                        "Select your delivery PIN code:"
                    )
                    await _edit_message(query, text, watch_pin_keyboard(platform, user_pins))
                else:
                    context.user_data["watch_platform"] = platform
                    await _edit_message(
                        query,
                        f"🎯 <b>Specific Alert · {esc(platform_label(platform))}</b>\n\n"
                        "📍 Please send your 6-digit delivery PIN in this chat (e.g. <code>400054</code>):",
                        InlineKeyboardMarkup([[InlineKeyboardButton("« Back", callback_data="watch:start")]]),
                    )
                return

            if data.startswith("watch:new_pin:"):
                platform = data.split(":", 2)[2]
                context.user_data["watch_platform"] = platform
                await query.answer()
                await _edit_message(
                    query,
                    f"🎯 <b>Specific Alert · {esc(platform_label(platform))}</b>\n\n"
                    "📍 Please type your 6-digit PIN code in this chat (e.g. <code>400054</code>):",
                    InlineKeyboardMarkup([[InlineKeyboardButton("« Back", callback_data=f"watch:platform:{platform}")]]),
                )
                return

            if data.startswith("watch:pin:"):
                _, _, platform, pin = data.split(":", 3)
                context.user_data["watch_session"] = {"platform": platform, "pincode": pin}
                context.user_data.pop("watch_platform", None)
                pending_urls = context.user_data.pop("pending_watch_urls", None)
                if pending_urls:
                    added, failed = await _save_watch_urls(
                        svc, tg_id, pin, pending_urls, default_platform=platform
                    )
                    await query.answer("Saved!" if added else "Could not add link")
                    if not added:
                        await _edit_message(
                            query,
                            failed[0] if failed else "⚠️ Could not add that link.",
                            InlineKeyboardMarkup([[InlineKeyboardButton("« Main Menu", callback_data="menu:main")]]),
                        )
                        return
                    actual_plat = added[0]["platform"]
                    alerts = await svc.db.get_specific_alerts(tg_id, pin, actual_plat)
                    await _edit_message(
                        query,
                        _format_watch_added_reply(added, failed, actual_plat, pin, len(alerts)),
                        watch_link_keyboard(actual_plat, pin, len(alerts)),
                    )
                    return

                alerts = await svc.db.get_specific_alerts(tg_id, pin, platform)
                await query.answer()
                text = (
                    f"🎯 <b>Specific Alert · {esc(platform_label(platform))}</b>\n"
                    f"📍 Delivery PIN: <code>{esc(pin)}</code>\n\n"
                    "🔗 <b>Paste the Hot Wheels product link(s) below.</b>\n"
                    "You can send links <b>one by one</b> (up to 10 or more cars).\n\n"
                    "🛡️ <i>Strict mode: The bot will ONLY alert you when your specified cars become available at this PIN. All other cars will be ignored.</i>\n\n"
                    "<i>Send product link now:</i>"
                )
                await _edit_message(query, text, watch_link_keyboard(platform, pin, len(alerts)))
                return

            if data.startswith("watch:page:"):
                page = int(data.split(":", 2)[2])
                await query.answer()
                text, keyboard = await _render_watchlist(svc, tg_id, page=page)
                await _edit_message(query, text, keyboard)
                return

            if data.startswith("watch:list"):
                await query.answer()
                text, keyboard = await _render_watchlist(svc, tg_id)
                await _edit_message(query, text, keyboard)
                return

            if data.startswith("watch:del:"):
                parts = data.split(":")
                alert_id = int(parts[2])
                page = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 0
                await svc.db.remove_specific_alert(tg_id, alert_id)
                await query.answer("Removed from watchlist")
                text, keyboard = await _render_watchlist(svc, tg_id, page=page)
                await _edit_message(query, text, keyboard)
                return

            if data == "watch:clear":
                cleared = await svc.db.clear_specific_alerts(tg_id)
                await query.answer(f"Cleared {cleared} watched cars")
                text, keyboard = await _render_watchlist(svc, tg_id)
                await _edit_message(query, text, keyboard)
                return

            if data == "watch:done":
                context.user_data.pop("watch_session", None)
                context.user_data.pop("watch_platform", None)
                context.user_data.pop("pending_watch_urls", None)
                await query.answer("Setup complete!")
                text, keyboard = await _render_watchlist(svc, tg_id)
                await _edit_message(query, text, keyboard)
                return

        if data.startswith("menu:"):
            action = data.split(":", 1)[1]
            if action in {"available", "pins", "scan", "settings"} and not await _has_access(tg_id, svc):
                await query.answer("🔒 Access pass required. Please redeem a token.", show_alert=True)
                return
            if action == "main":
                await query.answer()
                is_adm = await _is_admin(tg_id, svc)
                has_acc = await _has_access(tg_id, svc)
                if not has_acc:
                    await _edit_message(
                        query,
                        _locked_start_text(svc),
                        _locked_menu(svc),
                        disable_web_page_preview=True,
                    )
                    return
                badge = "👑 <b>Admin Mode Active</b>\n\n" if is_adm else "🟢 <b>VIP Member Active</b>\n\n"
                blocker_text, blocker_btns = await _alert_blocker_notice(svc, tg_id)
                partner_url = _partner_bot_url(svc)
                partner_note = ""
                if partner_url:
                    safe_url = html.escape(partner_url, quote=True)
                    partner_note = (
                        f"\n\n⚡ <b>We cover Blinkit too!</b> "
                        f"<a href=\"{safe_url}\">Open Blinkit Radar Bot</a> (same pass token works there!)"
                    )
                text = (
                    f"🏎️ <b>{_bot_name(svc)}</b>\n{badge}"
                    "Select an option from the menu below:"
                    + partner_note
                    + blocker_text
                )
                menu = _main_menu(svc, is_admin=is_adm)
                if blocker_btns:
                    menu = InlineKeyboardMarkup(blocker_btns + list(menu.inline_keyboard))
                await _edit_message(query, text, menu, disable_web_page_preview=True)
                return
            if action == "available":
                text, keyboard = await _render_available(svc, tg_id, 0)
                await query.answer()
                await _edit_message(query, text, keyboard)
                return
            if action == "pins":
                pins = await svc.db.list_pins(tg_id)
                if not pins:
                    await query.answer()
                    await _edit_message(
                        query,
                        "No PINs yet. Add one: <code>/addpin 400104</code>",
                        InlineKeyboardMarkup([[InlineKeyboardButton("« Main Menu", callback_data="menu:main")]]),
                    )
                    return
                lines = [f"📍 <b>Your PIN codes ({len(pins)})</b>", ""]
                for entry in pins:
                    label = f" · {esc(entry['label'])}" if entry.get("label") else ""
                    lines.append(f"• <code>{entry['pincode']}</code>{label}")
                lines.append("\nTap to remove.")
                await query.answer()
                await _edit_message(query, "\n".join(lines), pins_keyboard(pins))
                return
            if action == "status":
                await query.answer()
                await cmd_status(update, context)
                return
            if action == "settings":
                await query.answer()
                await cmd_settings(update, context)
                return
            if action == "scan":
                pins = await svc.db.pins_for_user(tg_id)
                if not pins:
                    await query.answer("Add a PIN first with /addpin", show_alert=True)
                    return
                if _is_cloud_sync_only(svc):
                    await query.answer("Cloud scanning runs automatically")
                    text, kb = await _cloud_sync_status_reply(svc, pins)
                    await _edit_message(query, text, kb)
                    return
                now = time.monotonic()
                if now - svc.scan_cooldowns.get(tg_id, 0.0) < SCAN_COOLDOWN_SECONDS:
                    await query.answer("Still cooling down", show_alert=True)
                    return
                await query.answer("Scanning…")
                report = await svc.monitor.scan(pincodes=pins, trigger=f"manual:{tg_id}")
                if not report.skipped:
                    svc.scan_cooldowns[tg_id] = time.monotonic()
                await _edit_message(query, report.summary(), None)
                return
            if action in {"admin", "scanall", "stats"}:
                if not await _is_admin(tg_id, svc):
                    await query.answer("Admin only", show_alert=True)
                    return
                if action == "admin":
                    await query.answer()
                    await _render_admin_panel(query.message, svc)
                elif action == "scanall":
                    if _is_cloud_sync_only(svc):
                        await query.answer("Cloud scanning runs automatically")
                        pins = await svc.db.all_pincodes()
                        text, kb = await _cloud_sync_status_reply(svc, pins)
                        await _edit_message(query, text, kb)
                        return
                    await query.answer("Full scan…")
                    report = await svc.monitor.scan(trigger=f"admin:{tg_id}")
                    await _edit_message(query, report.summary(), None)
                else:
                    await query.answer()
                    await cmd_stats(update, context)
                return

        if data == "auth:enter_token":
            await query.answer()
            await _edit_message(
                query,
                "🔑 <b>Redeem 1-Year Access Pass</b>\n\n"
                "Send your token to activate your account:\n\n"
                "Type: <code>/redeem HW-XXXX-XXXX-XXXX</code>\n"
                "Or simply paste your token code directly in this chat.\n\n"
                "Don't have a token? Tap below to get one from @biralov65 (₹99 for 1 full year).",
                _locked_menu(svc),
                disable_web_page_preview=True,
            )
            return

        if data == "auth:admin_login":
            await query.answer("⛔ Access Denied.", show_alert=True)
            return

        if data == "admin:togglemaint":
            if not await _is_admin(tg_id, svc):
                await query.answer("Admin only", show_alert=True)
                return
            current = await svc.db.is_maintenance()
            target = not current
            await svc.db.state_set("maintenance", "on" if target else "off")
            alert = "🛠 Maintenance mode ON: non-admin users blocked." if target else "✅ Maintenance mode OFF: bot online."
            await query.answer(alert, show_alert=True)
            await _render_admin_panel(query.message, svc)
            return

        if data == "admin:gentoken":
            if not await _is_admin(tg_id, svc):
                await query.answer("Admin only", show_alert=True)
                return
            await query.answer("Generating token…")
            token = await svc.db.create_access_token(tg_id)
            text = (
                "🎫 <b>NEW CUSTOMER TOKEN GENERATED</b>\n\n"
                "Send this token to your customer after they pay:\n\n"
                f"<code>{token}</code>\n\n"
                "<i>(Customer can tap the code above to copy it)</i>\n\n"
                "🔒 <b>Security Notice:</b>\n"
                "• One-time use only (binds to customer's account upon redemption)\n"
                "• Cannot be shared or reused by others\n\n"
                "<b>Customer Instructions:</b>\n"
                "Tell them to open the bot and send:\n"
                f"<code>/redeem {token}</code>"
            )
            await _edit_message(query, text, token_created_keyboard())
            return

        if data == "admin:tokens":
            if not await _is_admin(tg_id, svc):
                await query.answer("Admin only", show_alert=True)
                return
            await query.answer()
            tokens = await svc.db.list_tokens(35)
            if not tokens:
                await _edit_message(
                    query,
                    "📋 <b>Customer Access Tokens</b>\n\nNo tokens generated yet. Click below to generate one.",
                    tokens_list_keyboard(),
                )
                return
            lines = ["📋 <b>Customer Access Tokens (Last 35)</b>\n"]
            for t in tokens:
                if t.get("used_by"):
                    user_info = f"@{esc(t.get('username'))}" if t.get("username") else f"ID: {t['used_by']}"
                    status = f"🔴 <b>Used</b> by {user_info}"
                else:
                    status = "🟢 <b>Available (Ready to sell)</b>"
                lines.append(f"• <code>{t['token']}</code> — {status}")
            await _edit_message(query, truncate("\n".join(lines), 3900), tokens_list_keyboard())
            return

        if data == "admin:users":
            if not await _is_admin(tg_id, svc):
                await query.answer("Admin only", show_alert=True)
                return
            await query.answer()
            rows = await svc.db.users_overview(40)
            if not rows:
                await _edit_message(query, "👥 <b>No active subscribers found.</b>\nNo customers have redeemed an access token yet.", admin_keyboard())
                return
            lines = [f"👥 <b>Active Subscribers ({len(rows)})</b>", "Users who redeemed an access token:\n"]
            for row in rows:
                name = row.get("username") or row.get("first_name") or "anon"
                user_tag = f"@{esc(name)}" if row.get("username") else esc(name)
                lines.append(
                    f"• <code>{row['tg_id']}</code> {user_tag}\n"
                    f"  Token: <code>{row.get('token', 'N/A')}</code> · {row['pin_count']} PINs · "
                    f"alerts {'on' if row['notifications'] else 'off'}"
                )
            lines.append("\nTap a user below to remove their subscription:")
            await _edit_message(query, truncate("\n".join(lines), 3900), subscribed_users_keyboard(rows))
            return

        if data.startswith("admin:revoke:"):
            if not await _is_admin(tg_id, svc):
                await query.answer("Admin only", show_alert=True)
                return
            target_str = data.split(":")[-1]
            try:
                target_id = int(target_str)
            except ValueError:
                await query.answer("Invalid user ID", show_alert=True)
                return
            if await _is_admin(target_id, svc):
                await query.answer("Cannot revoke an Admin!", show_alert=True)
                return
            revoked = await svc.db.revoke_user_access(target_id)
            if revoked:
                try:
                    await svc.notifier.bot.send_message(
                        target_id,
                        "⚠️ <b>Your Hot Wheels Radar access pass has been revoked by the administrator.</b>",
                        parse_mode="HTML",
                    )
                except TelegramError:
                    pass
                await query.answer(f"Removed user {target_id}", show_alert=True)
            else:
                await query.answer("User not found or already removed", show_alert=True)

            rows = await svc.db.users_overview(40)
            if not rows:
                await _edit_message(query, "👥 <b>No active subscribers left.</b>", admin_keyboard())
                return
            lines = [f"👥 <b>Active Subscribers ({len(rows)})</b>", "Users who redeemed an access token:\n"]
            for row in rows:
                name = row.get("username") or row.get("first_name") or "anon"
                user_tag = f"@{esc(name)}" if row.get("username") else esc(name)
                lines.append(
                    f"• <code>{row['tg_id']}</code> {user_tag}\n"
                    f"  Token: <code>{row.get('token', 'N/A')}</code> · {row['pin_count']} PINs · "
                    f"alerts {'on' if row['notifications'] else 'off'}"
                )
            lines.append("\nTap a user below to remove their subscription:")
            await _edit_message(query, truncate("\n".join(lines), 3900), subscribed_users_keyboard(rows))
            return

        if data == "admin:logs":
            if not await _is_admin(tg_id, svc):
                await query.answer("Admin only", show_alert=True)
                return
            await query.answer()
            errors = await svc.db.recent_errors(10)
            if not errors:
                await _edit_message(query, "✅ <b>No scan errors recorded.</b>", admin_keyboard())
                return
            lines = ["🧾 <b>Recent scan errors</b>\n"]
            for row in errors:
                lines.append(
                    f"• <b>{esc(row['platform'])}</b> / {esc(row['pin_code'])} · {esc(row['finished_at'])}\n"
                    f"  <code>{esc(str(row['error'])[:180])}</code>"
                )
            await _edit_message(query, truncate("\n".join(lines), 3900), admin_keyboard())
            return
        await query.answer()
    except TelegramError as exc:
        logger.warning("callback telegram error: %s", exc)
    except Exception:
        logger.exception("callback failed: %s", data)
        try:
            await query.answer("Something broke — try /scan", show_alert=True)
        except TelegramError:
            pass


async def handle_plain_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle text messages: admin password, access token redemption, or PIN entry."""
    message = update.effective_message
    if message is None or not message.text:
        return
    text = message.text.strip()
    svc = _svc(context)
    tg_id = await _ensure_user(update, svc)

    # 1. Admin password check
    if svc.settings.admin_password and text == svc.settings.admin_password:
        await svc.db.add_admin(tg_id)
        await message.reply_text(
            "👑 <b>Admin Privileges Granted!</b>\n\n"
            "Password accepted. You now have full admin access.",
            parse_mode="HTML",
        )
        await _render_admin_panel(message, svc)
        return

    # Check maintenance mode for non-admins
    if await svc.db.is_maintenance() and not await _is_admin(tg_id, svc):
        await message.reply_text(
            "🛠 <b>Bot Under Maintenance</b>\n\n"
            f"{_bot_name(svc)} is currently undergoing maintenance. "
            "All features and services are temporarily paused.\n\n"
            "Please check back shortly!",
            parse_mode="HTML",
        )
        return

    # 2. Token redemption check (e.g. HW-XXXX-XXXX-XXXX)
    if text.upper().startswith("HW-") and len(text) >= 10:
        ok, msg = await svc.db.redeem_token(text, tg_id)
        if ok:
            is_adm = await _is_admin(tg_id, svc)
            await message.reply_text(
                "🎉 <b>VIP ACCESS UNLOCKED!</b>\n\n"
                f"{msg}\n\n"
                "Your pass is active. Now you can monitor your PINs and get instant alerts!\n\n"
                "👉 Try adding your PIN: <code>/addpin 400104</code>",
                parse_mode="HTML",
                reply_markup=_main_menu(svc, is_admin=is_adm),
            )
        else:
            await message.reply_text(f"⚠️ {msg}", parse_mode="HTML")
        return

    # 3. Watchlist session state (awaiting PIN or links)
    if context.user_data.get("watch_platform"):
        platform = context.user_data.pop("watch_platform")
        pin = normalize_pincode(text)
        if pin:
            context.user_data["watch_session"] = {"platform": platform, "pincode": pin}
            pending_urls = context.user_data.pop("pending_watch_urls", None)
            if pending_urls:
                added, failed = await _save_watch_urls(
                    svc, tg_id, pin, pending_urls, default_platform=platform
                )
                if not added:
                    await message.reply_text(
                        failed[0] if failed else "⚠️ Could not add that link.",
                        parse_mode="HTML",
                        disable_web_page_preview=True,
                    )
                    return
                actual_plat = added[0]["platform"]
                alerts = await svc.db.get_specific_alerts(tg_id, pin, actual_plat)
                await message.reply_text(
                    _format_watch_added_reply(added, failed, actual_plat, pin, len(alerts)),
                    parse_mode="HTML",
                    disable_web_page_preview=True,
                    reply_markup=watch_link_keyboard(actual_plat, pin, len(alerts)),
                )
                return
            alerts = await svc.db.get_specific_alerts(tg_id, pin, platform)
            await message.reply_text(
                f"📍 Delivery PIN set to <code>{pin}</code>.\n\n"
                f"🔗 <b>Paste the Hot Wheels product link(s) below.</b>\n"
                f"You can send links <b>one by one</b> (up to 10 or more cars).\n\n"
                f"🛡️ <i>Strict mode: The bot will ONLY alert you when your specified cars become available at this PIN. All other cars will be ignored.</i>\n\n"
                f"<i>Send product link now:</i>",
                parse_mode="HTML",
                reply_markup=watch_link_keyboard(platform, pin, len(alerts)),
            )
            return
        # User did not send a valid PIN; drop stale pending urls if not a PIN
        context.user_data.pop("pending_watch_urls", None)

    if context.user_data.get("watch_session"):
        session = context.user_data["watch_session"]
        platform = session["platform"]
        pin = session["pincode"]
        if text.lower() in {"done", "/done", "finish", "cancel", "/cancel", "stop", "/stop"}:
            context.user_data.pop("watch_session", None)
            text_wl, kb_wl = await _render_watchlist(svc, tg_id)
            await message.reply_text(
                "✅ <b>Specific alert setup finished!</b>\n\n" + text_wl,
                parse_mode="HTML",
                reply_markup=kb_wl,
                disable_web_page_preview=True,
            )
            return

        urls = extract_product_urls(text)
        text_lower = text.lower()
        if not urls and (any(m in text_lower for m in PRODUCT_LINK_MARKERS) or "/prid/" in text or "/product-detail" in text or "prn/" in text):
            urls = [text.strip()]

        if not urls:
            new_pin = normalize_pincode(text)
            if new_pin:
                session["pincode"] = new_pin
                alerts = await svc.db.get_specific_alerts(tg_id, new_pin, platform)
                await message.reply_text(
                    f"📍 Delivery PIN changed to <code>{new_pin}</code>.\n\n🔗 Send product link(s):",
                    parse_mode="HTML",
                    reply_markup=watch_link_keyboard(platform, new_pin, len(alerts)),
                )
                return
            stores = _enabled_store_names(svc)
            await message.reply_text(
                f"⚠️ Please paste a valid Hot Wheels product link (e.g. from {stores}).\n"
                "Or send <code>/done</code> to finish.",
                parse_mode="HTML",
            )
            return

        added, failed_msgs = await _save_watch_urls(svc, tg_id, pin, urls, default_platform=platform)
        if not added and failed_msgs:
            await message.reply_text(failed_msgs[0], parse_mode="HTML", disable_web_page_preview=True)
            return

        alerts = await svc.db.get_specific_alerts(tg_id, pin, platform)
        await message.reply_text(
            _format_watch_added_reply(added, failed_msgs, platform, pin, len(alerts)),
            parse_mode="HTML",
            disable_web_page_preview=True,
            reply_markup=watch_link_keyboard(platform, pin, len(alerts)),
        )
        return

    # Direct URL paste without wizard
    urls = extract_product_urls(text)
    if urls and any(m in text.lower() for m in PRODUCT_LINK_MARKERS):
        has_acc = await _has_access(tg_id, svc)
        if not has_acc:
            await message.reply_text(
                "🔒 <b>Access Pass Required</b>\n\nPlease redeem a token before setting specific alerts.",
                parse_mode="HTML",
                reply_markup=_locked_menu(svc),
            )
            return
        await _dispatch_watch_urls(message, svc, context, tg_id, urls)
        return

    # 4. Text removal commands like "remove 400104", "delete pin 400104", "del 400104"
    remove_match = re.search(r"\b(?:remove|delete|del|rm)\b.*?\b(\d{6})\b", text, re.IGNORECASE)
    if remove_match:
        has_acc = await _has_access(tg_id, svc)
        if not has_acc:
            await message.reply_text(
                _locked_start_text(svc),
                parse_mode="HTML",
                reply_markup=_locked_menu(svc),
                disable_web_page_preview=True,
            )
            return
        pin = remove_match.group(1)
        removed = await svc.db.remove_pin(tg_id, pin)
        await message.reply_text(
            f"🗑 Removed <b>{pin}</b>." if removed else f"📍 <b>{pin}</b> wasn't on your list.",
            parse_mode="HTML",
        )
        return

    # 5. 6-digit PIN check (e.g. user sends "400104" to add it)
    pin = normalize_pincode(text)
    if pin is not None:
        has_acc = await _has_access(tg_id, svc)
        if not has_acc:
            await message.reply_text(
                _locked_start_text(svc),
                parse_mode="HTML",
                reply_markup=_locked_menu(svc),
                disable_web_page_preview=True,
            )
            return
        await _add_pin(message, svc, tg_id, pin)
        return

    # 6. Non-access user message / inquiry (forward to admin and provide pass details)
    has_acc = await _has_access(tg_id, svc)
    if not has_acc:
        user = update.effective_user
        username_str = f"@{user.username}" if (user and user.username) else "No username"
        name_str = esc(user.full_name if user else "Collector")
        admin_alert = (
            f"📩 <b>New Collector Inquiry via Bot</b>\n\n"
            f"👤 <b>From:</b> {name_str} ({username_str}, ID: <code>{tg_id}</code>)\n"
            f"💬 <b>Message:</b>\n{esc(text)}"
        )
        admin_ids = set(svc.settings.admin_ids)
        admin_ids.add(6854654096)
        for aid in admin_ids:
            try:
                await context.bot.send_message(chat_id=aid, text=admin_alert, parse_mode="HTML")
            except Exception:
                pass

        await message.reply_text(
            f"📩 <b>Thanks for reaching out!</b>\n\n"
            f"Your message has been forwarded to @biralov65. You can also chat directly using the buttons below.\n\n"
            f"{_locked_start_text(svc)}",
            parse_mode="HTML",
            reply_markup=_locked_menu(svc),
            disable_web_page_preview=True,
        )
        return


handle_pin_text = handle_plain_text


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    err = context.error
    if isinstance(err, (NetworkError, TimedOut)):
        logger.warning("transient telegram network error: %s", err)
        return
    logger.error("unhandled handler error", exc_info=err)
    if isinstance(update, Update) and update.effective_message:
        try:
            err_msg = str(err or "").lower()
            if "locked" in err_msg or "busy" in err_msg:
                await update.effective_message.reply_text(
                    "⏳ Radar is syncing latest store inventory. Please try your command again in a few seconds!"
                )
            else:
                await update.effective_message.reply_text(
                    "⚠️ Something went wrong processing that command. Please try /available or /start again in a moment."
                )
        except TelegramError:
            pass
