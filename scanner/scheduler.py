"""Background scan loop with jitter, graceful stop and failure backoff."""
from __future__ import annotations

import asyncio
import logging
import random
import time

from config import Settings
from scanner.monitor import Monitor, ScanReport


class ScanScheduler:
    def __init__(self, monitor: Monitor, settings: Settings, logger: logging.Logger | None = None) -> None:
        self.monitor = monitor
        self.settings = settings
        self.logger = logger or logging.getLogger("radar.scheduler")
        self._stop = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self.last_report: ScanReport | None = None
        self.consecutive_failures = 0

    def _interval_for(self, platform: str) -> float:
        if platform == "blinkit":
            return float(self.settings.blinkit_scan_interval)
        return float(self.settings.scan_interval)

    def start(self) -> None:
        if self._task and not self._task.done():
            return
        self._stop.clear()
        self._task = asyncio.create_task(self._run(), name="radar-scheduler")
        if not getattr(self.settings, "enable_background_scanner", True):
            self.logger.info("scheduler started — background scanner disabled (digest + cleanup only)")
        else:
            desc = ", ".join(f"{p}:~{int(self._interval_for(p))}s" for p in self.settings.enabled_platforms)
            self.logger.info("scheduler started — intervals: %s", desc)

    async def _run(self) -> None:
        # Small warm-up so the bot answers commands before the first heavy scan.
        await asyncio.sleep(4)
        last_scanned: dict[str, float] = {}

        while not self._stop.is_set():
            try:
                if await self.monitor.db.is_maintenance():
                    await self._wait(10)
                    continue

                if not getattr(self.settings, "enable_background_scanner", True):
                    try:
                        await self.monitor.db.expire_stale_products(max_age_hours=4.0)
                    except Exception as exp_err:
                        self.logger.debug("stale cleanup error: %s", exp_err)
                    try:
                        await self.monitor.send_available_digests_if_due(interval_seconds=7200)
                    except Exception as digest_err:
                        self.logger.debug("digest dispatch error: %s", digest_err)
                    await self._wait(60)
                    continue

                now = time.monotonic()
                due: list[str] = []
                for p in self.settings.enabled_platforms:
                    interval = self._interval_for(p)
                    last = last_scanned.get(p)
                    if last is None or (now - last >= interval):
                        due.append(p)

                if due:
                    for p in due:
                        last_scanned[p] = now
                    report = await self.monitor.scan(trigger="scheduler", platforms=due)
                    self.last_report = report
                    if report.errors and report.found == 0:
                        self.consecutive_failures += 1
                    else:
                        self.consecutive_failures = 0

                try:
                    await self.monitor.send_available_digests_if_due(interval_seconds=7200)
                except Exception as digest_err:
                    self.logger.debug("digest dispatch error: %s", digest_err)
            except asyncio.CancelledError:
                raise
            except Exception:
                self.consecutive_failures += 1
                self.logger.exception("scheduler cycle failed")

            now = time.monotonic()
            wait_times = []
            for p in self.settings.enabled_platforms:
                interval = self._interval_for(p)
                last = last_scanned.get(p)
                rem = interval if last is None else interval - (now - last)
                wait_times.append(max(2.0, rem))

            sleep_time = min(wait_times) if wait_times else float(self.settings.scan_interval)
            jitter = random.uniform(0, max(0, self.settings.scan_jitter))
            await self._wait(sleep_time + jitter)

    async def _wait(self, seconds: float) -> None:
        try:
            await asyncio.wait_for(self._stop.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            return

    async def stop(self) -> None:
        self._stop.set()
        if self._task is None:
            return
        try:
            await asyncio.wait_for(self._task, timeout=15)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            self._task.cancel()
        finally:
            self._task = None
        self.logger.info("scheduler stopped")
