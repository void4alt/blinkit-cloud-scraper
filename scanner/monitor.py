"""The scan engine: pins x platforms, transitions, alerts, honest failures."""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any, Protocol, Sequence

from bs4 import BeautifulSoup
import httpx

from config import Settings
from database import Database
from platforms.base import Location, PlatformConnector, ProductResult, ScanContext
from scanner.availability import clean_title
from scanner.product_matcher import is_hot_wheels
from utils.errors import PlatformError, PlatformUnavailable
from utils.helpers import RateLimiter, esc, price_pct_drop, utcnow_iso
from utils.pincode import PincodeResolver

CANONICAL_NATIONAL_PIN = "110015"


class AlertSink(Protocol):
    async def dispatch(self, alerts: list["Alert"]) -> int: ...


@dataclass
class Alert:
    tg_id: int
    row: dict[str, Any]
    kind: str
    price: float | None
    is_target: bool = False
    user_pin: str | None = None


@dataclass
class ScanReport:
    trigger: str
    started_at: str = field(default_factory=utcnow_iso)
    finished_at: str | None = None
    pins: int = 0
    platforms: int = 0
    requests: int = 0
    found: int = 0
    new_items: int = 0
    price_drops: int = 0
    alerts: int = 0
    skipped: bool = False
    errors: list[str] = field(default_factory=list)

    def summary(self) -> str:
        if self.skipped:
            return "⏸ Scan skipped: " + (esc(self.errors[0]) if self.errors else "another scan is running.") 
        lines = [
            "📊 <b>Scan complete</b>",
            f"📍 PINs: {self.pins} · 🛒 Platforms: {self.platforms}",
            f"🔍 Listings seen: {self.found}",
            f"🆕 Newly available: {self.new_items}",
            f"💸 Price drops: {self.price_drops}",
            f"📨 Alerts sent: {self.alerts}",
        ]
        if self.errors:
            lines.append(f"⚠️ Errors: {len(self.errors)} (see /logs if admin)")
            for error in self.errors[:3]:
                lines.append(f"• <code>{esc(error[:180])}</code>")
        return "\n".join(lines)


@dataclass
class _PairOutcome:
    platform: str
    pin: str
    status: str
    found: int = 0
    new: int = 0
    alerts: list[Alert] = field(default_factory=list)
    alerts_sent: int = 0
    error: str | None = None


@dataclass
class RecheckResult:
    row: dict[str, Any] | None
    message: str
    ok: bool


class Monitor:
    def __init__(
        self,
        db: Database,
        connectors: dict[str, PlatformConnector],
        notifier: AlertSink,
        settings: Settings,
        resolver: PincodeResolver,
        client: httpx.AsyncClient,
        logger: logging.Logger | None = None,
    ) -> None:
        self.db = db
        self.connectors = connectors
        self.notifier = notifier
        self.settings = settings
        self.resolver = resolver
        self.client = client
        self.logger = logger or logging.getLogger("radar.monitor")
        self._limiters = {
            key: RateLimiter(settings.platform_request_gap) for key in connectors
        }
        self._semaphore = asyncio.Semaphore(settings.max_concurrency)
        self._lock = asyncio.Lock()
        self.cycles = 0
        self.last_report: ScanReport | None = None

    # ------------------------------------------------------------------ scans

    async def scan(
        self,
        pincodes: Sequence[str] | None = None,
        platforms: Sequence[str] | None = None,
        trigger: str = "scheduler",
        notify: bool = True,
    ) -> ScanReport:
        report = ScanReport(trigger=trigger)

        if trigger == "scheduler" and await self.db.is_maintenance():
            report.skipped = True
            report.errors.append("maintenance mode is on")
            return report

        if self._lock.locked():
            report.skipped = True
            report.errors.append("a scan is already running")
            return report

        async with self._lock:
            pins = list(pincodes) if pincodes is not None else await self.db.all_pincodes()
            report.pins = len(pins)
            if not pins:
                report.finished_at = utcnow_iso()
                return report

            wanted = list(platforms) if platforms else list(self.settings.enabled_platforms)
            keys = [
                key
                for key in wanted
                if key in self.connectors and key in self.settings.enabled_platforms
            ]
            report.platforms = len(keys)
            if not keys:
                report.finished_at = utcnow_iso()
                report.errors.append("no enabled platforms")
                return report

            tasks = []
            national_pin: str | None = None
            for key in keys:
                connector = self.connectors[key]
                if getattr(connector, "is_national", False):
                    # Always scan national stores under a fixed canonical PIN so adding/removing
                    # user PINs (e.g. 110001) never shifts pin_code and triggers duplicate alert storms.
                    if national_pin is None:
                        national_pin = CANONICAL_NATIONAL_PIN
                    tasks.append(self._scan_pair(key, national_pin, trigger, notify=notify))
                else:
                    # Hyperlocal or test catalog: scan per pincode
                    for pin in pins:
                        tasks.append(self._scan_pair(key, pin, trigger, notify=notify))

            outcomes = await asyncio.gather(*tasks)

            for outcome in outcomes:
                if outcome.status == "skipped":
                    continue
                report.requests += 1
                report.found += outcome.found
                report.new_items += outcome.new
                report.alerts += outcome.alerts_sent
                if outcome.error:
                    report.errors.append(f"{outcome.platform}/{outcome.pin}: {outcome.error}")

            self.cycles += 1
            try:
                await self.db.expire_stale_products(max_age_hours=4.0)
            except Exception as exp_err:
                self.logger.debug("stale cleanup error: %s", exp_err)
            report.finished_at = utcnow_iso()
            self.last_report = report
            self.logger.info(
                "scan %s: %s pins, %s platforms, %s found, %s new, %s alerts, %s errors",
                trigger,
                report.pins,
                report.platforms,
                report.found,
                report.new_items,
                report.alerts,
                len(report.errors),
            )
            return report

    async def _scan_pair(self, platform_key: str, pin: str, trigger: str, notify: bool = True) -> _PairOutcome:
        connector = self.connectors[platform_key]
        if trigger != "manual" and getattr(connector, "challenged_until", 0) > time.time():
            return _PairOutcome(platform=platform_key, pin=pin, status="skipped")

        started = utcnow_iso()
        outcome = _PairOutcome(platform=platform_key, pin=pin, status="ok")
        try:
            async with self._semaphore:
                if trigger != "manual" and getattr(connector, "challenged_until", 0) > time.time():
                    return _PairOutcome(platform=platform_key, pin=pin, status="skipped")

                location = await self.resolver.resolve(pin)
                if location is None:
                    if not connector.requires_coords:
                        location = Location(pincode=pin, city="India", state="India")
                    else:
                        raise PlatformUnavailable(
                            f"PIN {pin} could not be geocoded; add it to data/pincode_overrides.json"
                        )
                query = self.settings.search_queries[0]
                watched_pids: tuple[str, ...] = ()
                known_meta: dict[str, tuple[str, str, float | None, float | None]] = {}
                if getattr(connector, "is_national", False):
                    try:
                        watch_rows = await self.db._fetchall(
                            "SELECT product_id, title, url FROM specific_alerts WHERE platform = ?",
                            (platform_key,),
                        )
                        prod_rows = await self.db._fetchall(
                            "SELECT product_id, title, url, price, mrp FROM products "
                            "WHERE platform = ? AND pin_code = ? ORDER BY updated_at DESC",
                            (platform_key, pin),
                        )
                        w_set: list[str] = []
                        for pr in prod_rows:
                            pid = str(pr.get("product_id") or "").strip()
                            if pid and pid not in known_meta and pr.get("title") and pr.get("url"):
                                known_meta[pid] = (
                                    str(pr["title"]),
                                    str(pr["url"]),
                                    pr.get("price"),
                                    pr.get("mrp"),
                                )
                        for wr in watch_rows:
                            pid = str(wr.get("product_id") or "").strip()
                            if pid.isdigit():
                                if pid not in w_set:
                                    w_set.append(pid)
                                if pid not in known_meta and wr.get("title") and wr.get("url"):
                                    known_meta[pid] = (
                                        str(wr["title"]),
                                        str(wr["url"]),
                                        None,
                                        None,
                                    )
                        watched_pids = tuple(w_set)
                    except Exception:
                        pass
                ctx = ScanContext(
                    client=self.client,
                    settings=self.settings,
                    logger=self.logger,
                    limiter=self._limiters[platform_key],
                    purpose="scan",
                    watched_pids=watched_pids,
                    known_meta=known_meta,
                )
                results = await connector.search(query, location, ctx)

            matches = [result for result in results if is_hot_wheels(result.title)]
            seen: set[str] = set()
            batch_verify_fn = getattr(connector, "batch_verify_in_stock", None)
            if callable(batch_verify_fn):
                await batch_verify_fn(matches, location, ctx)
            verify_fn = getattr(connector, "verify_in_stock", None)
            cached_serv = getattr(connector, "cached_serviceability", None)
            verify_budget = 20
            lazy_recheck_budget = 10
            sub_cache: dict[str, Any] = {}

            for result in matches:
                seen.add(result.product_id)
                if result.available and callable(verify_fn):
                    existing = await self.db.product_by_key(platform_key, result.product_id, pin)
                    cached_ok = None
                    if callable(cached_serv):
                        try:
                            cached_ok = cached_serv(result, pin=pin)
                        except TypeError:
                            cached_ok = cached_serv(result)
                    if existing is None or not existing["available"]:
                        if cached_ok is False:
                            result.available = False
                        elif cached_ok is None:
                            if verify_budget > 0:
                                verify_budget -= 1
                                verified = await verify_fn(result, location, ctx)
                                if verified is False or verified is None:
                                    result.available = False
                            else:
                                result.available = False
                    elif cached_ok is False:
                        result.available = False
                    elif cached_ok is None and lazy_recheck_budget > 0:
                        lazy_recheck_budget -= 1
                        verified = await verify_fn(result, location, ctx)
                        if verified is False:
                            result.available = False

                upsert = await self.db.upsert_product(result, pin)
                outcome.found += 1
                if upsert.transition in {"new", "restocked"}:
                    row = await self.db.get_product(upsert.row_id)
                    if row and row["available"]:
                        outcome.new += 1
                        outcome.alerts.extend(
                            await self._subscriber_alerts(pin, row, "in_stock", subscriber_cache=sub_cache)
                        )
                elif upsert.transition == "none":
                    row = await self.db.get_product(upsert.row_id)
                    if row and row["available"]:
                        outcome.alerts.extend(
                            await self._subscriber_alerts(
                                pin, row, "in_stock", only_unnotified_watchers=True, subscriber_cache=sub_cache
                            )
                        )
                elif upsert.transition == "price_drop":
                    row = await self.db.get_product(upsert.row_id)
                    if not row or not row["available"]:
                        continue
                    if row.get("price") is None or float(row["price"]) <= 0:
                        continue
                    drop = price_pct_drop(upsert.old_price, row["price"])
                    if not self.settings.price_drop_alerts:
                        continue
                    if drop < self.settings.price_drop_percent:
                        continue
                    outcome.alerts.extend(
                        await self._subscriber_alerts(
                            pin, row, f"price_drop:{(row['price'] or 0):.0f}", subscriber_cache=sub_cache
                        )
                    )
                elif upsert.transition == "went_oos":
                    row = await self.db.get_product(upsert.row_id)
                    if row and int(row.get("episode") or 0) > 0:
                        outcome.alerts.extend(
                            await self._subscriber_alerts(
                                pin, row, "went_oos", only_watchers=True, subscriber_cache=sub_cache
                            )
                        )

            # Mark missing items OOS in DB and send Sold Out alerts strictly to /watch watchers.
            if getattr(connector, "catalog_is_exhaustive", True) and len(seen) > 0:
                missing_rows = await self.db.mark_missing_unavailable(platform_key, pin, seen)
                for m_row in missing_rows:
                    if int(m_row.get("episode") or 0) > 0:
                        outcome.alerts.extend(
                            await self._subscriber_alerts(
                                pin, m_row, "went_oos", only_watchers=True, subscriber_cache=sub_cache
                            )
                        )
            connector.mark_ok()
            connector.challenged_until = 0
            connector._consecutive_challenges = 0
            connector._last_challenge_alert = 0.0

            # Instant dispatch: send alerts immediately upon discovery
            if notify and outcome.alerts:
                outcome.alerts_sent = await self.notifier.dispatch(outcome.alerts)
        except (PlatformUnavailable, PlatformError) as exc:
            outcome.status = "error"
            outcome.error = str(exc)
            connector.mark_error(str(exc))
            err_str = str(exc)
            err_lower = err_str.lower()
            is_challenge = any(
                k in err_lower
                for k in (
                    "cloudflare challenge",
                    "waf challenge",
                    "cookies required",
                    "http 403",
                    "http 202",
                    "bot-challenge",
                    "access denied",
                    "response was not json",
                )
            )
            if is_challenge:
                streak = int(getattr(connector, "_consecutive_challenges", 0) or 0) + 1
                connector._consecutive_challenges = streak
                connector.challenged_until = time.time() + (180 if streak == 1 else 300)
                if streak >= 2 and self.notifier and hasattr(self.notifier, "notify_admin"):
                    last_alert = float(getattr(connector, "_last_challenge_alert", 0.0) or 0.0)
                    if time.time() - last_alert >= 1800:
                        connector._last_challenge_alert = time.time()
                        try:
                            await self.notifier.notify_admin(
                                f"⚠️ <b>{esc(connector.label)} session/challenge error</b>\n"
                                f"<code>{esc(err_str[:200])}</code>\n\n"
                                f"Refresh cookies with: <code>/cookies {esc(platform_key)} &lt;cookie_string&gt;</code>"
                            )
                        except Exception:
                            pass
            self.logger.warning("scan failed %s/%s: %s", platform_key, pin, exc)
        except Exception as exc:  # unexpected connector bug must not kill the cycle
            outcome.status = "error"
            outcome.error = f"unexpected: {exc}"
            connector.mark_error(str(exc))
            self.logger.exception("scan crashed %s/%s", platform_key, pin)

        if outcome.status != "skipped":
            await self.db.record_scan(
                started_at=started,
                finished_at=utcnow_iso(),
                trigger=trigger,
                platform=platform_key,
                pin_code=pin,
                status=outcome.status,
                found=outcome.found,
                new_items=outcome.new,
                error=outcome.error,
            )
        return outcome

    async def _subscriber_alerts(
        self,
        pin: str,
        row: dict[str, Any],
        kind: str,
        only_unnotified_watchers: bool = False,
        only_unnotified: bool = False,
        only_watchers: bool = False,
        subscriber_cache: dict[str, Any] | None = None,
    ) -> list[Alert]:
        is_oos = kind in {"went_oos", "out_of_stock", "sold_out"}
        # Guard: In-stock alerts require available == 1; OOS alerts require available == 0
        if is_oos:
            if row.get("available") and int(row.get("available") or 0) == 1:
                return []
        else:
            if not row.get("available") or int(row.get("available") or 0) != 1:
                return []

        alerts: list[Alert] = []
        platform = str(row.get("platform") or "").lower()
        product_id = str(row.get("product_id") or "")
        url = row.get("url")
        title = row.get("title")
        episode = int(row.get("episode") or 0)
        is_national = (platform == "firstcry")

        if subscriber_cache is not None and "profiles" in subscriber_cache:
            profiles = subscriber_cache["profiles"]
        else:
            profiles = []
            for tg_id in await self.db.all_active_subscribers():
                prefs = await self.db.get_prefs(tg_id)
                user_pins = await self.db.general_pins_for_user(tg_id)
                has_watches = bool(await self.db.get_specific_alerts(tg_id))
                profiles.append((tg_id, prefs, user_pins, has_watches))
            if subscriber_cache is not None:
                subscriber_cache["profiles"] = profiles

        for tg_id, prefs, user_pins, has_watches in profiles:
            watchlist_only = bool(prefs.get("watchlist_only", False))

            # Per-platform alerts filter: allow users to mute Blinkit or FirstCry in /settings
            if platform == "blinkit" and not prefs.get("platform_blinkit", True):
                continue
            if platform == "firstcry" and not prefs.get("platform_firstcry", True):
                continue

            is_target = (
                await self.db.is_product_watched(
                    tg_id=tg_id,
                    pincode=pin,
                    platform=platform,
                    product_id=product_id,
                    url=url,
                    title=title,
                )
                if has_watches
                else False
            )

            # If user has watchlist_only enabled, they must only receive alerts for specifically watched targets
            if watchlist_only and not is_target:
                continue
            if (only_unnotified_watchers or only_watchers) and not is_target:
                continue

            # Pincode matching:
            # - FirstCry is national: pan-India delivery, alerts all subscribers.
            # - Watched targets (is_target=True): always alerted to the watcher.
            # - Hyperlocal platforms (Blinkit): users who pinned this pincode (or have no pins registered) receive it.
            if not is_national and not is_target:
                if user_pins and pin not in user_pins:
                    continue

            if user_pins:
                alert_pin = pin if (pin in user_pins) else user_pins[0]
            else:
                alert_pin = pin or str(row.get("pin_code") or "")

            if is_oos:
                alert_kind = "target_went_oos" if is_target else "went_oos"
            else:
                alert_kind = "target_in_stock" if (is_target and kind == "in_stock") else kind

            if (only_unnotified or only_unnotified_watchers) and hasattr(self.db, "is_already_notified"):
                if await self.db.is_already_notified(
                    tg_id=tg_id,
                    pin_code=pin,
                    platform=platform,
                    product_id=product_id,
                    url=url,
                    episode=episode,
                    kind=alert_kind,
                    title=title,
                ):
                    continue

            if kind.startswith("price_drop"):
                if not prefs.get("price_alerts", True):
                    continue

            alerts.append(
                Alert(
                    tg_id=tg_id,
                    row=row,
                    kind=alert_kind,
                    price=row["price"],
                    is_target=is_target,
                    user_pin=alert_pin,
                )
            )
        return alerts

    async def recheck_row(self, row_id: int) -> RecheckResult:
        row = await self.db.get_product(row_id)
        if row is None:
            return RecheckResult(row=None, message="Product is no longer in the database.", ok=False)
        connector = self.connectors.get(row["platform"])
        if connector is None:
            return RecheckResult(row=row, message="Platform connector not loaded.", ok=False)
        try:
            location: Location | None = await self.resolver.resolve(row["pin_code"])
            if location is None:
                return RecheckResult(row=row, message="PIN location unresolved.", ok=False)
            ctx = ScanContext(
                client=self.client,
                settings=self.settings,
                logger=self.logger,
                limiter=self._limiters[row["platform"]],
                purpose="recheck",
            )
            results = await connector.search(
                self.settings.search_queries[0], location, ctx
            )
        except (PlatformUnavailable, PlatformError) as exc:
            connector.mark_error(str(exc))
            return RecheckResult(row=row, message=f"Could not check: {exc}", ok=False)
        except Exception as exc:
            self.logger.exception("recheck failed for row %s", row_id)
            return RecheckResult(row=row, message=f"Could not check: {exc}", ok=False)

        match = next(
            (
                result
                for result in results
                if result.product_id == row["product_id"] and is_hot_wheels(result.title)
            ),
            None,
        )
        verify_fn = getattr(connector, "verify_in_stock", None)
        if (
            match is None
            and row["platform"] == "firstcry"
            and str(row.get("product_id") or "").isdigit()
            and callable(verify_fn)
        ):
            probe = ProductResult(
                platform=row["platform"],
                product_id=str(row["product_id"]),
                title=row["title"],
                price=float(row["price"] or 0),
                mrp=row.get("mrp"),
                url=row.get("url"),
                search_url=row.get("search_url"),
                available=True,
                availability_source="verified",
                raw={"pin": row["pin_code"]},
            )
            verified = await verify_fn(probe, location, ctx, force=True)
            if verified is None:
                return RecheckResult(
                    row=row,
                    message="Could not verify live stock right now (store error).",
                    ok=False,
                )
            if verified:
                match = probe
        if match is None:
            await self.db.mark_product_unavailable(row_id)
            updated = await self.db.get_product(row_id)
            return RecheckResult(
                row=updated,
                message="Not listed for this PIN right now.",
                ok=True,
            )
        if match.available and callable(verify_fn) and getattr(match, "availability_source", "") != "verified":
            verified = await verify_fn(match, location, ctx, force=True)
            if verified is False:
                match.available = False
        await self.db.upsert_product(match, row["pin_code"])
        updated = await self.db.get_product(row_id)
        return RecheckResult(
            row=updated,
            message="Still available." if updated and updated["available"] else "Out of stock / unserviceable for this PIN.",
            ok=True,
        )

    async def send_available_digests_if_due(self, interval_seconds: int = 7200) -> int:
        if not self.notifier:
            return 0
        recipients = await self.db.digest_recipients()
        if not recipients:
            return 0
        now = time.time()
        sent = 0
        for user in recipients:
            tg_id = user["tg_id"]
            prefs_raw = user.get("prefs")
            if isinstance(prefs_raw, str):
                try:
                    prefs = json.loads(prefs_raw)
                except Exception:
                    prefs = {}
            elif isinstance(prefs_raw, dict):
                prefs = prefs_raw
            else:
                prefs = {}

            if bool(prefs.get("watchlist_only", False)):
                continue
            active_toggles = [p for p in self.settings.enabled_platforms if p in {"blinkit", "firstcry"}]
            if active_toggles and all(not prefs.get(f"platform_{p}", True) for p in active_toggles):
                continue

            last_digest = float(prefs.get("last_digest_at") or 0)
            if now - last_digest < interval_seconds:
                continue

            pins = await self.db.pins_for_user(tg_id)
            if not pins:
                continue

            best_pin = None
            max_count = 0
            for pin in pins:
                cnt = await self.db.count_available([pin])
                if cnt > max_count:
                    max_count = cnt
                    best_pin = pin

            if best_pin and max_count > 0:
                if hasattr(self.notifier, "send_available_digest"):
                    ok = await self.notifier.send_available_digest(tg_id, best_pin, max_count)
                    if ok:
                        sent += 1
                        await self.db.update_prefs(tg_id, last_digest_at=now)
        return sent

    # ---------------------------------------------------------------- status

    def is_scanning(self) -> bool:
        return self._lock.locked()

    async def status(self) -> dict[str, Any]:
        return {
            "scanning": self.is_scanning(),
            "cycles": self.cycles,
            "maintenance": await self.db.is_maintenance(),
            "last_success": await self.db.last_successful_scan(),
            "platforms": await self.db.last_scan_by_platform(),
        }
