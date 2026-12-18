"""Inline keyboards for notifications, dashboards and settings."""
from __future__ import annotations

from typing import Any, Sequence

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from platforms import CONNECTOR_CLASSES


def platform_label(key: str) -> str:
    klass = CONNECTOR_CLASSES.get(key)
    return klass.label if klass else key.title()


def product_keyboard(row: dict[str, Any], *, allow_recheck: bool = False, is_oos: bool = False) -> InlineKeyboardMarkup:
    buy_url = row.get("url") or row.get("search_url")
    buttons: list[list[InlineKeyboardButton]] = []
    if buy_url:
        label = "🔗 VIEW PRODUCT LINK" if is_oos or not row.get("available") else "🛒 BUY NOW / ADD TO CART"
        buttons.append([InlineKeyboardButton(label, url=buy_url)])
    if allow_recheck:
        buttons.append([InlineKeyboardButton("🔄 Re-check Stock", callback_data=f"check:{row['id']}")])
    return InlineKeyboardMarkup(buttons)


def main_menu(
    *,
    is_admin: bool = False,
    partner_bot_url: str = "",
    partner_bot_label: str = "⚡ Open Blinkit Radar Bot",
) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton("1️⃣ 🔥 Available Cars", callback_data="menu:available")],
        [InlineKeyboardButton("2️⃣ 🎯 Watch Specific Car", callback_data="watch:start")],
        [InlineKeyboardButton("3️⃣ 📍 My Delivery PINs", callback_data="menu:pins")],
        [InlineKeyboardButton("4️⃣ 📋 My Watchlist", callback_data="watch:list")],
    ]
    clean_url = (partner_bot_url or "").strip()
    if clean_url:
        label = (partner_bot_label or "").strip() or "⚡ Open Blinkit Radar Bot"
        rows.append([InlineKeyboardButton(label, url=clean_url)])
    if is_admin:
        rows.append([InlineKeyboardButton("👑 Admin Panel", callback_data="menu:admin")])
    return InlineKeyboardMarkup(rows)


def locked_menu(
    *,
    partner_bot_url: str = "",
    partner_bot_label: str = "⚡ Open Blinkit Radar Bot",
) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton("💬 Chat with @biralov65", url="https://t.me/biralov65")],
        [InlineKeyboardButton("📱 WhatsApp: 9172166053", url="https://wa.me/919172166053?text=Hi%2C%20I%20want%20to%20get%20the%20Hot%20Wheels%20Radar%201-Year%20Pass")],
        [InlineKeyboardButton("🔑 Redeem Access Token", callback_data="auth:enter_token")],
    ]
    clean_url = (partner_bot_url or "").strip()
    if clean_url:
        label = (partner_bot_label or "").strip() or "⚡ Open Blinkit Radar Bot"
        rows.append([InlineKeyboardButton(label, url=clean_url)])
    return InlineKeyboardMarkup(rows)


def pagination_keyboard(prefix: str, page: int, total_pages: int) -> InlineKeyboardMarkup | None:
    if total_pages <= 1:
        return None
    row: list[InlineKeyboardButton] = []
    if page > 0:
        row.append(InlineKeyboardButton("« Prev", callback_data=f"page:{prefix}:{page - 1}"))
    row.append(InlineKeyboardButton(f"{page + 1}/{total_pages}", callback_data="noop"))
    if page < total_pages - 1:
        row.append(InlineKeyboardButton("Next »", callback_data=f"page:{prefix}:{page + 1}"))
    return InlineKeyboardMarkup([row])


def available_keyboard(
    pins: list[str], active_pin: str, page: int, total_pages: int
) -> InlineKeyboardMarkup | None:
    keyboard_rows: list[list[InlineKeyboardButton]] = []

    if len(pins) > 1:
        pin_buttons = []
        for p in pins[:9]:
            label = f"🔘 {p}" if p == active_pin else f"📍 {p}"
            pin_buttons.append(InlineKeyboardButton(label, callback_data=f"avail:{p}:0"))
        for i in range(0, len(pin_buttons), 3):
            keyboard_rows.append(pin_buttons[i : i + 3])

    nav_row: list[InlineKeyboardButton] = []
    if total_pages > 1:
        if page > 0:
            nav_row.append(InlineKeyboardButton("« Prev", callback_data=f"avail:{active_pin}:{page - 1}"))
        nav_row.append(InlineKeyboardButton(f"{page + 1}/{total_pages}", callback_data="noop"))
        if page < total_pages - 1:
            nav_row.append(InlineKeyboardButton("Next »", callback_data=f"avail:{active_pin}:{page + 1}"))
    if nav_row:
        keyboard_rows.append(nav_row)

    return InlineKeyboardMarkup(keyboard_rows) if keyboard_rows else None


def pins_keyboard(pins: list[dict[str, Any]]) -> InlineKeyboardMarkup | None:
    buttons = [
        InlineKeyboardButton(
            f"❌ {pin['pincode']}", callback_data=f"pin:del:{pin['pincode']}"
        )
        for pin in pins
    ]
    rows: list[list[InlineKeyboardButton]] = []
    for i in range(0, len(buttons), 2):
        rows.append(buttons[i:i + 2])
    rows.append([InlineKeyboardButton("« Main Menu", callback_data="menu:main")])
    return InlineKeyboardMarkup(rows) if rows else None


def settings_keyboard(
    prefs: dict[str, Any],
    notifications: bool,
    enabled_platforms: Sequence[str] = ("blinkit", "firstcry"),
) -> InlineKeyboardMarkup:
    def state(value: bool) -> str:
        return "ON ✅" if value else "OFF ⛔"

    rows: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton(f"🔔 Alerts: {state(notifications)}", callback_data="toggle:notify")],
        [InlineKeyboardButton(f"🎯 Watchlist Only: {state(bool(prefs.get('watchlist_only', False)))}", callback_data="toggle:watchlist_only")],
    ]
    platform_row: list[InlineKeyboardButton] = []
    if "blinkit" in enabled_platforms:
        platform_row.append(
            InlineKeyboardButton(f"⚡ Blinkit: {state(bool(prefs.get('platform_blinkit', True)))}", callback_data="toggle:platform_blinkit")
        )
    if "firstcry" in enabled_platforms:
        platform_row.append(
            InlineKeyboardButton(f"🛍 FirstCry: {state(bool(prefs.get('platform_firstcry', True)))}", callback_data="toggle:platform_firstcry")
        )
    if platform_row:
        rows.append(platform_row)
    rows.extend(
        [
            [InlineKeyboardButton(f"💸 Price drops: {state(bool(prefs.get('price_alerts', True)))}", callback_data="toggle:price")],
            [InlineKeyboardButton(f"🖼 Images: {state(bool(prefs.get('images', True)))}", callback_data="toggle:images")],
        ]
    )
    return InlineKeyboardMarkup(rows)


def admin_keyboard(is_maintenance: bool = False) -> InlineKeyboardMarkup:
    maint_label = "🛠 Maint: ON 🔴" if is_maintenance else "🛠 Maint: OFF 🟢"
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("🎫 Generate Token", callback_data="admin:gentoken"),
                InlineKeyboardButton("📋 View Tokens", callback_data="admin:tokens"),
            ],
            [
                InlineKeyboardButton("👥 Users", callback_data="admin:users"),
                InlineKeyboardButton(maint_label, callback_data="admin:togglemaint"),
            ],
            [
                InlineKeyboardButton("🔄 Full Scan", callback_data="menu:scanall"),
                InlineKeyboardButton("📊 Stats", callback_data="menu:stats"),
            ],
            [
                InlineKeyboardButton("🧾 Scan Logs", callback_data="admin:logs"),
                InlineKeyboardButton("🔙 Main Menu", callback_data="menu:main"),
            ],
        ]
    )


def token_created_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("🎫 Generate Another", callback_data="admin:gentoken")],
            [InlineKeyboardButton("📋 View All Tokens", callback_data="admin:tokens")],
            [InlineKeyboardButton("👑 Admin Panel", callback_data="menu:admin")],
        ]
    )


def tokens_list_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("🎫 Generate Token", callback_data="admin:gentoken")],
            [InlineKeyboardButton("🔄 Refresh List", callback_data="admin:tokens")],
            [InlineKeyboardButton("👑 Admin Panel", callback_data="menu:admin")],
        ]
    )


def subscribed_users_keyboard(users: list[dict[str, Any]]) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for u in users:
        tg_id = u["tg_id"]
        name = u.get("username") or u.get("first_name") or str(tg_id)
        display = f"@{name}" if u.get("username") else str(name)
        rows.append([
            InlineKeyboardButton(f"❌ Remove {display[:14]} ({tg_id})", callback_data=f"admin:revoke:{tg_id}")
        ])
    rows.append([
        InlineKeyboardButton("🔄 Refresh", callback_data="admin:users"),
        InlineKeyboardButton("👑 Admin Panel", callback_data="menu:admin"),
    ])
    return InlineKeyboardMarkup(rows)


def watch_platform_keyboard(platforms: list[str]) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    current_row: list[InlineKeyboardButton] = []
    for p in platforms:
        label = platform_label(p)
        current_row.append(InlineKeyboardButton(label, callback_data=f"watch:platform:{p}"))
        if len(current_row) == 2:
            rows.append(current_row)
            current_row = []
    if current_row:
        rows.append(current_row)
    rows.append([InlineKeyboardButton("« Main Menu", callback_data="menu:main")])
    return InlineKeyboardMarkup(rows)


def watch_pin_keyboard(platform: str, pins: list[str]) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    current_row: list[InlineKeyboardButton] = []
    for pin in pins[:10]:
        current_row.append(InlineKeyboardButton(f"📍 {pin}", callback_data=f"watch:pin:{platform}:{pin}"))
        if len(current_row) == 2:
            rows.append(current_row)
            current_row = []
    if current_row:
        rows.append(current_row)
    rows.append([
        InlineKeyboardButton("➕ Type New PIN", callback_data=f"watch:new_pin:{platform}"),
        InlineKeyboardButton("« Back", callback_data="watch:start"),
    ])
    return InlineKeyboardMarkup(rows)


def watch_link_keyboard(platform: str, pincode: str, count: int) -> InlineKeyboardMarkup:
    rows = [
        [
            InlineKeyboardButton(f"📋 View Watched ({count})", callback_data=f"watch:list:{pincode}"),
            InlineKeyboardButton("✅ Done", callback_data="watch:done"),
        ],
        [InlineKeyboardButton("« Main Menu", callback_data="menu:main")],
    ]
    return InlineKeyboardMarkup(rows)


def watchlist_keyboard(
    alerts: list[dict[str, Any]],
    *,
    watchlist_only: bool = False,
    page: int = 0,
    page_size: int = 8,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    mode_text = "🛡️ Mode: Watchlist Only (Mutes Others) ⚠️" if watchlist_only else "📢 Mode: All In-Stock Alerts (Default) ✅"
    rows.append([InlineKeyboardButton(mode_text, callback_data="toggle:watchlist_only_wl")])
    total_pages = max(1, (len(alerts) + page_size - 1) // page_size)
    page = max(0, min(page, total_pages - 1))
    page_alerts = alerts[page * page_size : (page + 1) * page_size]
    for a in page_alerts:
        title = a.get("title") or a.get("product_id") or "Car"
        clean_title = (title[:22] + "…") if len(title) > 22 else title
        plat = a.get("platform", "").capitalize()
        pin = a.get("pincode", "")
        rows.append([
            InlineKeyboardButton(f"❌ {clean_title} ({plat} · {pin})", callback_data=f"watch:del:{a['id']}:{page}")
        ])
    if total_pages > 1:
        nav: list[InlineKeyboardButton] = []
        if page > 0:
            nav.append(InlineKeyboardButton("« Prev", callback_data=f"watch:page:{page - 1}"))
        nav.append(InlineKeyboardButton(f"{page + 1}/{total_pages}", callback_data="noop"))
        if page < total_pages - 1:
            nav.append(InlineKeyboardButton("Next »", callback_data=f"watch:page:{page + 1}"))
        rows.append(nav)
    control_row = [InlineKeyboardButton("➕ Add Car Link", callback_data="watch:start")]
    if alerts:
        control_row.append(InlineKeyboardButton("🗑️ Clear All", callback_data="watch:clear"))
    rows.append(control_row)
    rows.append([InlineKeyboardButton("« Main Menu", callback_data="menu:main")])
    return InlineKeyboardMarkup(rows)
