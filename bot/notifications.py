"""Alert delivery with duplicate prevention and per-user preferences."""
from __future__ import annotations

import asyncio
import html
import logging
from typing import Any, Iterable

from telegram import Bot
from telegram.error import BadRequest, Forbidden, NetworkError, RetryAfter, TelegramError, TimedOut

from config import Settings
from database import Database
from scanner.monitor import Alert
from utils.helpers import esc, fmt_clock, fmt_inr, fmt_ist, utcnow_iso

from bot.keyboards import platform_label, product_keyboard


def format_alert(
    row: dict[str, Any],
    kind: str,
    settings: Settings,
    *,
    is_target: bool = False,
    user_pin: str | None = None,
) -> tuple[str, Any]:
    platform_name = str(row.get("platform") or "").lower()
    pin_val = str(user_pin or row.get("pin_code") or "").strip()
    pin_label = pin_val if pin_val else "Available"
    title = str(row.get("title") or "").strip()
    url = str(row.get("url") or row.get("search_url") or "").strip()
    safe_url = html.escape(url, quote=True) if url else ""

    price = row.get("price")
    mrp = row.get("mrp")
    price_drop = kind.startswith("price_drop")
    is_oos = kind in {"went_oos", "out_of_stock", "sold_out", "target_went_oos"}

    price_val: float | None = None
    if price is not None:
        try:
            parsed_price = float(price)
            if parsed_price > 0:
                price_val = parsed_price
        except (TypeError, ValueError):
            price_val = None

    mrp_val: float | None = None
    if mrp is not None:
        try:
            parsed_mrp = float(mrp)
            if parsed_mrp > 0:
                mrp_val = parsed_mrp
        except (TypeError, ValueError):
            mrp_val = None

    if price_val is not None:
        price_display = fmt_inr(price_val)
        if mrp_val is not None and mrp_val > price_val:
            price_display += f"  <s>{fmt_inr(mrp_val)}</s>"
    else:
        price_display = "Price check on site"

    if is_target:
        if is_oos:
            header = "🔴 <b>YOUR WATCHED CAR IS SOLD OUT!</b> ⚠️"
        else:
            header = "🎯 <b>YOUR WATCHED CAR IS IN STOCK!</b> 🏎️"
    elif price_drop:
        header = "💸 <b>HOT WHEELS PRICE DROP!</b>"
    elif is_oos:
        header = "🔴 <b>HOT WHEELS SOLD OUT / UNAVAILABLE!</b>"
    else:
        header = "🟢 <b>HOT WHEELS IN STOCK!</b>"

    status_str = "🔴 Sold Out / Unavailable" if is_oos else "🟢 Ready to Add to Cart!"
    clock_label = "Sold Out At" if is_oos else "Detected At"
    clock_time = fmt_clock(utcnow_iso() if is_oos else (row.get("available_since") or row.get("updated_at")))

    lines = [
        header,
        "",
        f"🏎️ <b>Product:</b> {esc(title)}",
        f"💰 <b>Price:</b> {price_display}",
        f"🛒 <b>Platform:</b> {esc(platform_label(platform_name))}",
        f"📍 <b>Pincode:</b> <code>{esc(pin_label)}</code>",
        f"📦 <b>Status:</b> {status_str}",
        f"🕒 <b>{clock_label}:</b> {clock_time}",
    ]
    if safe_url:
        lines.append("")
        if is_oos:
            lines.append(f'🔗 <b>View:</b> <a href="{safe_url}"><b>[VIEW PRODUCT LINK]</b></a>')
        else:
            lines.append(f'🛒 <b>Buy now:</b> <a href="{safe_url}"><b>[CLICK HERE TO BUY NOW / ADD TO CART]</b></a>')
    keyboard = product_keyboard(row, is_oos=is_oos)
    return "\n".join(lines), keyboard


class Notifier:
    def __init__(
        self, bot: Bot, db: Database, settings: Settings, logger: logging.Logger | None = None
    ) -> None:
        self.bot = bot
        self.db = db
        self.settings = settings
        self.logger = logger or logging.getLogger("radar.notifier")

    async def dispatch(self, alerts: Iterable[Alert]) -> int:
        # Prioritize /watch target alerts before general stock alerts
        ordered = sorted(alerts, key=lambda a: (0 if getattr(a, "is_target", False) else 1))
        prefs_cache: dict[int, dict[str, Any]] = {}
        cooldown = getattr(self.settings, "alert_cooldown_seconds", 1800)
        pending: list[tuple[Alert, int, str, Any, bool]] = []
        for alert in ordered:
            if not getattr(self.bot, "_initialized", True):
                self.logger.info("bot stopped during dispatch; aborting remaining alerts cleanly")
                break
            row = alert.row
            platform = str(row.get("platform") or "").lower()

            # Guard: Platform must be enabled
            if platform not in self.settings.enabled_platforms:
                continue

            is_oos = alert.kind in {"went_oos", "out_of_stock", "sold_out", "target_went_oos"}
            # General OOS stays muted to avoid spam; deliver Sold Out At only for watched targets.
            if alert.kind == "target_went_oos":
                if row.get("available") and int(row.get("available") or 0) == 1:
                    continue
            elif is_oos or not row.get("available") or int(row.get("available") or 0) != 1:
                continue

            episode = int(row.get("episode") or 0)
            reserved = await self.db.reserve_notification(
                alert.tg_id, int(row["id"]), episode, alert.kind, alert.price, cooldown_seconds=cooldown
            )
            if not reserved:
                continue
            prefs = prefs_cache.get(alert.tg_id)
            if prefs is None:
                prefs = await self.db.get_prefs(alert.tg_id)
                prefs_cache[alert.tg_id] = prefs

            caption, keyboard = format_alert(
                row,
                alert.kind,
                self.settings,
                is_target=getattr(alert, "is_target", False),
                user_pin=getattr(alert, "user_pin", None),
            )
            pending.append((alert, episode, caption, keyboard, bool(prefs.get("images", True))))

        if not pending:
            return 0

        sent = 0
        aborted = False
        sem = asyncio.Semaphore(10)

        async def _send_one(item: tuple[Alert, int, str, Any, bool]) -> None:
            nonlocal sent, aborted
            alert, episode, caption, keyboard, images = item
            row = alert.row
            if aborted or not getattr(self.bot, "_initialized", True):
                await self.db.release_notification(alert.tg_id, int(row["id"]), episode, alert.kind)
                return
            async with sem:
                if aborted or not getattr(self.bot, "_initialized", True):
                    await self.db.release_notification(alert.tg_id, int(row["id"]), episode, alert.kind)
                    return
                try:
                    await self._deliver(alert.tg_id, row, caption, keyboard, images)
                    sent += 1
                except RetryAfter as exc:
                    await asyncio.sleep(float(exc.retry_after) + 0.5)
                    try:
                        await self._deliver(alert.tg_id, row, caption, keyboard, images)
                        sent += 1
                    except TelegramError as retry_exc:
                        self.logger.warning("alert retry failed for %s: %s", alert.tg_id, retry_exc)
                        await self.db.release_notification(alert.tg_id, int(row["id"]), episode, alert.kind)
                except Forbidden:
                    self.logger.info("user %s blocked the bot; muting alerts", alert.tg_id)
                    await self.db.set_notifications(alert.tg_id, False)
                    await self.db.release_notification(alert.tg_id, int(row["id"]), episode, alert.kind)
                except (TimedOut, NetworkError) as exc:
                    if not getattr(self.bot, "_initialized", True) or "not initialized" in str(exc).lower():
                        self.logger.warning("alert failed for %s: %s", alert.tg_id, exc)
                        await self.db.release_notification(alert.tg_id, int(row["id"]), episode, alert.kind)
                        aborted = True
                        self.logger.info("bot HTTP client shut down; stopping remaining dispatch cleanly")
                        return
                    await asyncio.sleep(1.0)
                    try:
                        await self._deliver(alert.tg_id, row, caption, keyboard, images)
                        sent += 1
                    except TelegramError as retry_exc:
                        self.logger.warning("alert failed for %s after retry (%s): %s", alert.tg_id, exc, retry_exc)
                        await self.db.release_notification(alert.tg_id, int(row["id"]), episode, alert.kind)
                        if not getattr(self.bot, "_initialized", True) or "not initialized" in str(retry_exc).lower():
                            aborted = True
                            self.logger.info("bot HTTP client shut down; stopping remaining dispatch cleanly")
                except TelegramError as exc:
                    self.logger.warning("alert failed for %s: %s", alert.tg_id, exc)
                    await self.db.release_notification(alert.tg_id, int(row["id"]), episode, alert.kind)
                    if not getattr(self.bot, "_initialized", True) or "not initialized" in str(exc).lower():
                        aborted = True
                        self.logger.info("bot HTTP client shut down; stopping remaining dispatch cleanly")

        # Send the first alert synchronously so shutdown/uninitialized HTTP clients abort before fanning out
        await _send_one(pending[0])
        if not aborted and len(pending) > 1:
            await asyncio.gather(*(_send_one(item) for item in pending[1:]))
        elif aborted and len(pending) > 1:
            for item in pending[1:]:
                a, ep, _, _, _ = item
                await self.db.release_notification(a.tg_id, int(a.row["id"]), ep, a.kind)
        return sent

    async def _deliver(self, tg_id: int, row: dict[str, Any], caption: str, keyboard: Any, images: bool) -> None:
        image = row.get("image_url")
        if images and image:
            try:
                await self.bot.send_photo(
                    chat_id=tg_id,
                    photo=image,
                    caption=caption,
                    parse_mode="HTML",
                    reply_markup=keyboard,
                )
                return
            except (BadRequest, TimedOut, NetworkError) as exc:
                self.logger.debug("photo failed (%s), falling back to text", exc)
        await self.bot.send_message(
            chat_id=tg_id,
            text=caption,
            parse_mode="HTML",
            reply_markup=keyboard,
            disable_web_page_preview=False,
        )

    async def broadcast(self, user_ids: Iterable[int], text: str) -> tuple[int, int]:
        sent = 0
        failed = 0
        for tg_id in user_ids:
            try:
                await self.bot.send_message(
                    chat_id=tg_id, text=text, parse_mode="HTML", disable_web_page_preview=True
                )
                sent += 1
            except Forbidden:
                await self.db.set_notifications(tg_id, False)
                failed += 1
            except TelegramError:
                failed += 1
            await asyncio.sleep(0.05)
        return sent, failed

    async def notify_admin(self, text: str) -> None:
        for admin_id in self.settings.admin_ids:
            try:
                await self.bot.send_message(
                    chat_id=admin_id, text=text, parse_mode="HTML", disable_web_page_preview=True
                )
            except TelegramError:
                self.logger.debug("admin notify failed for %s", admin_id)

    async def send_available_digest(self, tg_id: int, pincode: str, count: int) -> bool:
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup
        text = (
            f"🔥 <b>Hot Wheels In Stock!</b>\n\n"
            f"A lot of Hot Wheels are currently available in your PIN code <code>{esc(pincode)}</code>! "
            f"(<b>{count}</b> cars ready to add to cart)\n\n"
            f"Tap below to check the full list and buy before they sell out:"
        )
        keyboard = InlineKeyboardMarkup(
            [[InlineKeyboardButton("🔥 View Available Cars", callback_data=f"avail:{pincode}:0")]]
        )
        try:
            await self.bot.send_message(
                chat_id=tg_id,
                text=text,
                parse_mode="HTML",
                reply_markup=keyboard,
                disable_web_page_preview=True,
            )
            return True
        except Forbidden:
            await self.db.set_notifications(tg_id, False)
            return False
        except Exception as exc:
            self.logger.warning("failed to send available digest to %s: %s", tg_id, exc)
            return False
