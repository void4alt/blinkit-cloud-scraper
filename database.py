"""SQLite persistence: users, pins, products, episodes, alerts, scans."""
from __future__ import annotations

import asyncio
import json
import re
import secrets
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Sequence

from datetime import datetime, timedelta, timezone

import aiosqlite

from platforms.base import ProductResult
from utils.helpers import parse_iso, slugify, utcnow_iso

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    tg_id        INTEGER PRIMARY KEY,
    username     TEXT,
    first_name   TEXT,
    notifications INTEGER NOT NULL DEFAULT 1,
    prefs        TEXT NOT NULL DEFAULT '{}',
    created_at   TEXT NOT NULL,
    last_seen_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS pins (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    tg_id      INTEGER NOT NULL,
    pincode    TEXT NOT NULL,
    label      TEXT,
    created_at TEXT NOT NULL,
    UNIQUE(tg_id, pincode),
    FOREIGN KEY(tg_id) REFERENCES users(tg_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS products (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    platform       TEXT NOT NULL,
    product_id     TEXT NOT NULL,
    pin_code       TEXT NOT NULL,
    title          TEXT NOT NULL,
    url            TEXT,
    search_url     TEXT,
    url_verified   INTEGER NOT NULL DEFAULT 0,
    image_url      TEXT,
    price          REAL,
    mrp            REAL,
    available      INTEGER NOT NULL DEFAULT 0,
    episode        INTEGER NOT NULL DEFAULT 0,
    last_price     REAL,
    last_seen_at   TEXT,
    available_since TEXT,
    first_seen_at  TEXT NOT NULL,
    updated_at     TEXT NOT NULL,
    UNIQUE(platform, product_id, pin_code)
);

CREATE INDEX IF NOT EXISTS idx_products_lookup
    ON products(platform, pin_code, available);
CREATE INDEX IF NOT EXISTS idx_products_pin ON products(pin_code);

CREATE TABLE IF NOT EXISTS notifications (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    tg_id          INTEGER NOT NULL,
    product_row_id INTEGER NOT NULL,
    episode        INTEGER NOT NULL,
    kind           TEXT NOT NULL,
    price          REAL,
    sent_at        TEXT NOT NULL,
    UNIQUE(tg_id, product_row_id, episode, kind)
);

CREATE TABLE IF NOT EXISTS notified_products (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    tg_id          INTEGER NOT NULL,
    platform       TEXT NOT NULL,
    product_id     TEXT NOT NULL,
    pin_code       TEXT NOT NULL,
    title          TEXT,
    url            TEXT,
    status         TEXT NOT NULL DEFAULT 'AVAILABLE',
    notified_at    TEXT NOT NULL,
    UNIQUE(tg_id, platform, product_id, pin_code)
);
CREATE INDEX IF NOT EXISTS idx_notified_lookup ON notified_products(tg_id, platform, product_id, pin_code);
CREATE INDEX IF NOT EXISTS idx_notified_pin ON notified_products(pin_code);

CREATE TABLE IF NOT EXISTS scan_runs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at  TEXT NOT NULL,
    finished_at TEXT NOT NULL,
    trigger     TEXT NOT NULL,
    platform    TEXT NOT NULL,
    pin_code    TEXT NOT NULL,
    status      TEXT NOT NULL,
    found       INTEGER NOT NULL DEFAULT 0,
    new_items   INTEGER NOT NULL DEFAULT 0,
    error       TEXT
);

CREATE INDEX IF NOT EXISTS idx_scan_runs_time ON scan_runs(finished_at);

CREATE TABLE IF NOT EXISTS pincode_cache (
    pincode    TEXT PRIMARY KEY,
    lat        REAL NOT NULL,
    lon        REAL NOT NULL,
    city       TEXT,
    state      TEXT,
    source     TEXT,
    fetched_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS app_state (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS access_tokens (
    token      TEXT PRIMARY KEY,
    created_by INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    used_by    INTEGER,
    used_at    TEXT
);

CREATE TABLE IF NOT EXISTS admin_users (
    tg_id      INTEGER PRIMARY KEY,
    granted_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS specific_alerts (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    tg_id      INTEGER NOT NULL,
    platform   TEXT NOT NULL,
    pincode    TEXT NOT NULL,
    product_id TEXT NOT NULL,
    url        TEXT NOT NULL,
    title      TEXT,
    created_at TEXT NOT NULL,
    UNIQUE(tg_id, platform, pincode, product_id),
    FOREIGN KEY(tg_id) REFERENCES users(tg_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_specific_alerts_lookup
    ON specific_alerts(tg_id, pincode, platform);
"""


@dataclass
class UpsertResult:
    row_id: int
    transition: str  # new | restocked | price_drop | none | went_oos
    old_price: float | None = None


class Database:
    def __init__(
        self,
        path: Path | str,
        shared_tokens_db_path: Path | str | None = None,
    ) -> None:
        self.path = Path(path)
        self.shared_tokens_db_path = Path(shared_tokens_db_path) if shared_tokens_db_path else None
        self._conn: aiosqlite.Connection | None = None
        self._write_lock = asyncio.Lock()

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("database is not connected")
        return self._conn

    async def connect(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = await aiosqlite.connect(self.path, timeout=60.0, isolation_level=None)
        self._conn.row_factory = aiosqlite.Row
        await self._conn.execute("PRAGMA journal_mode = WAL")
        await self._conn.execute("PRAGMA synchronous = NORMAL")
        await self._conn.execute("PRAGMA busy_timeout = 60000")
        await self._conn.executescript(SCHEMA)
        try:
            await self._conn.execute("ALTER TABLE users ADD COLUMN has_access INTEGER NOT NULL DEFAULT 0")
        except sqlite3.OperationalError:
            pass
        try:
            await self._conn.execute(
                """
                INSERT OR IGNORE INTO notified_products(
                    tg_id, platform, product_id, pin_code, title, url, status, notified_at
                )
                SELECT n.tg_id, p.platform, p.product_id, p.pin_code, p.title, p.url, 'AVAILABLE', n.sent_at
                FROM notifications n
                JOIN products p ON p.id = n.product_row_id
                WHERE n.kind IN ('in_stock', 'target_in_stock')
                """
            )
        except sqlite3.OperationalError:
            pass

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    async def _run_with_retry(self, func: Any, *args: Any, **kwargs: Any) -> Any:
        retries = 8
        base_delay = 0.05
        for attempt in range(retries):
            try:
                return await func(*args, **kwargs)
            except sqlite3.OperationalError as exc:
                err_str = str(exc).lower()
                if ("locked" in err_str or "busy" in err_str) and attempt < retries - 1:
                    await asyncio.sleep(base_delay * (1.5 ** attempt))
                else:
                    raise

    async def _fetchone(self, sql: str, params: Sequence[Any] = ()) -> dict[str, Any] | None:
        async def _exec():
            cursor = await self.conn.execute(sql, params)
            row = await cursor.fetchone()
            await cursor.close()
            return dict(row) if row is not None else None
        return await self._run_with_retry(_exec)

    async def _fetchall(self, sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
        async def _exec():
            cursor = await self.conn.execute(sql, params)
            rows = await cursor.fetchall()
            await cursor.close()
            return [dict(row) for row in rows]
        return await self._run_with_retry(_exec)

    async def _write(self, sql: str, params: Sequence[Any] = ()) -> int:
        async def _exec():
            async with self._write_lock:
                cursor = await self.conn.execute(sql, params)
                count = cursor.rowcount
                await cursor.close()
                return count
        return await self._run_with_retry(_exec)

    # ------------------------------------------------------------------ users

    async def get_or_create_user(
        self, tg_id: int, username: str | None = None, first_name: str | None = None
    ) -> dict[str, Any]:
        now = utcnow_iso()
        async def _exec():
            async with self._write_lock:
                await self.conn.execute(
                    """
                    INSERT INTO users(tg_id, username, first_name, created_at, last_seen_at)
                    VALUES(?, ?, ?, ?, ?)
                    ON CONFLICT(tg_id) DO UPDATE SET
                        username = excluded.username,
                        first_name = excluded.first_name,
                        last_seen_at = excluded.last_seen_at
                    """,
                    (tg_id, username, first_name, now, now),
                )
            row = await self._fetchone("SELECT * FROM users WHERE tg_id = ?", (tg_id,))
            assert row is not None
            return row
        return await self._run_with_retry(_exec)

    async def get_user(self, tg_id: int) -> dict[str, Any] | None:
        return await self._fetchone("SELECT * FROM users WHERE tg_id = ?", (tg_id,))

    async def all_user_ids(self) -> list[int]:
        rows = await self._fetchall("SELECT tg_id FROM users ORDER BY created_at")
        return [int(row["tg_id"]) for row in rows]

    async def users_overview(self, limit: int = 50) -> list[dict[str, Any]]:
        return await self._fetchall(
            """
            SELECT u.tg_id, u.username, u.first_name, u.notifications, u.created_at,
                   t.token, t.used_at,
                   COUNT(p.id) AS pin_count
            FROM users u
            JOIN access_tokens t ON t.used_by = u.tg_id
            LEFT JOIN pins p ON p.tg_id = u.tg_id
            WHERE u.has_access = 1
            GROUP BY u.tg_id
            ORDER BY t.used_at DESC
            LIMIT ?
            """,
            (limit,),
        )

    async def digest_recipients(self) -> list[dict[str, Any]]:
        return await self._fetchall(
            """
            SELECT DISTINCT u.tg_id, u.first_name, u.prefs
            FROM users u
            WHERE u.notifications = 1 AND (u.has_access = 1 OR u.tg_id IN (SELECT tg_id FROM admin_users))
            """
        )

    async def revoke_user_access(self, tg_id: int) -> bool:
        async with self._write_lock:
            cursor = await self.conn.execute("SELECT tg_id FROM admin_users WHERE tg_id = ?", (tg_id,))
            admin_row = await cursor.fetchone()
            await cursor.close()
            if admin_row:
                return False

            cursor = await self.conn.execute(
                "UPDATE users SET has_access = 0 WHERE tg_id = ?",
                (tg_id,),
            )
            affected = cursor.rowcount
            await cursor.close()

            await self.conn.execute("DELETE FROM access_tokens WHERE used_by = ?", (tg_id,))
            await self.conn.execute("DELETE FROM pins WHERE tg_id = ?", (tg_id,))
            await self.conn.execute("DELETE FROM specific_alerts WHERE tg_id = ?", (tg_id,))
            await self.conn.commit()
            return affected > 0

    async def set_notifications(self, tg_id: int, enabled: bool) -> None:
        await self._write(
            "UPDATE users SET notifications = ? WHERE tg_id = ?",
            (1 if enabled else 0, tg_id),
        )

    async def get_prefs(self, tg_id: int) -> dict[str, Any]:
        row = await self._fetchone("SELECT prefs FROM users WHERE tg_id = ?", (tg_id,))
        defaults = {
            "price_alerts": True,
            "images": True,
            "watchlist_only": False,
            "platform_blinkit": True,
            "platform_firstcry": True,
        }
        if not row:
            return defaults
        try:
            stored = json.loads(row["prefs"] or "{}")
        except json.JSONDecodeError:
            stored = {}
        return {**defaults, **stored}

    async def update_prefs(self, tg_id: int, **changes: Any) -> dict[str, Any]:
        prefs = await self.get_prefs(tg_id)
        prefs.update(changes)
        await self._write(
            "UPDATE users SET prefs = ? WHERE tg_id = ?", (json.dumps(prefs), tg_id)
        )
        return prefs

    # ------------------------------------------------------------------ auth & tokens

    async def is_admin(self, tg_id: int) -> bool:
        row = await self._fetchone("SELECT tg_id FROM admin_users WHERE tg_id = ?", (tg_id,))
        return row is not None

    async def add_admin(self, tg_id: int) -> None:
        now = utcnow_iso()
        async with self._write_lock:
            await self.conn.execute(
                "INSERT INTO admin_users (tg_id, granted_at) VALUES (?, ?) ON CONFLICT(tg_id) DO NOTHING",
                (tg_id, now),
            )
            await self.conn.execute("UPDATE users SET has_access = 1 WHERE tg_id = ?", (tg_id,))
            await self.conn.commit()

    async def user_has_access(self, tg_id: int) -> bool:
        if await self.is_admin(tg_id):
            return True
        row = await self._fetchone("SELECT has_access FROM users WHERE tg_id = ?", (tg_id,))
        return bool(row and row.get("has_access"))

    async def grant_user_access(self, tg_id: int) -> None:
        await self._write("UPDATE users SET has_access = 1 WHERE tg_id = ?", (tg_id,))

    async def create_access_token(self, created_by: int) -> str:
        # Cryptographically secure unguessable 12-character token: HW-XXXX-XXXX-XXXX
        part1 = secrets.token_hex(2).upper()
        part2 = secrets.token_hex(2).upper()
        part3 = secrets.token_hex(2).upper()
        token = f"HW-{part1}-{part2}-{part3}"
        now = utcnow_iso()
        async with self._write_lock:
            await self.conn.execute(
                "INSERT INTO access_tokens (token, created_by, created_at) VALUES (?, ?, ?)",
                (token, created_by, now),
            )
            await self.conn.commit()
        return token

    def _lookup_shared_token(self, clean_token: str) -> tuple[int, str, int | None] | None:
        if not self.shared_tokens_db_path or not self.shared_tokens_db_path.is_file():
            return None
        shared_conn: sqlite3.Connection | None = None
        try:
            shared_uri = f"{self.shared_tokens_db_path.resolve().as_uri()}?mode=ro"
            shared_conn = sqlite3.connect(
                shared_uri,
                uri=True,
                timeout=5.0,
            )
            cur = shared_conn.execute(
                "SELECT token, created_by, created_at, used_by, used_at FROM access_tokens WHERE token = ?",
                (clean_token,),
            )
            row = cur.fetchone()
            cur.close()
            if not row:
                return None
            return int(row[1]), str(row[2]), (int(row[3]) if row[3] is not None else None)
        except sqlite3.Error:
            return None
        finally:
            if shared_conn is not None:
                shared_conn.close()

    async def redeem_token(self, token: str, tg_id: int) -> tuple[bool, str]:
        clean_token = token.strip().upper()
        async with self._write_lock:
            cursor = await self.conn.execute("SELECT * FROM access_tokens WHERE token = ?", (clean_token,))
            row = await cursor.fetchone()
            await cursor.close()
            if not row:
                shared = await asyncio.to_thread(self._lookup_shared_token, clean_token)
                if not shared:
                    return False, "Invalid token code. Please check and try again."
                created_by, created_at, used_by = shared
                if used_by is not None and int(used_by) != tg_id:
                    return False, "This token has already been redeemed by another account."
                now = utcnow_iso()
                await self.conn.execute(
                    """
                    INSERT INTO access_tokens(token, created_by, created_at, used_by, used_at)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(token) DO NOTHING
                    """,
                    (clean_token, created_by, created_at, tg_id, now),
                )
                await self.conn.execute("UPDATE users SET has_access = 1 WHERE tg_id = ?", (tg_id,))
                await self.conn.commit()
                return True, "Access pass activated successfully!"
            if row["used_by"] is not None:
                if int(row["used_by"]) == tg_id:
                    return True, "You have already activated this bot with this token."
                return False, "This token has already been redeemed by another account."
            now = utcnow_iso()
            await self.conn.execute(
                "UPDATE access_tokens SET used_by = ?, used_at = ? WHERE token = ? AND used_by IS NULL",
                (tg_id, now, clean_token),
            )
            await self.conn.execute("UPDATE users SET has_access = 1 WHERE tg_id = ?", (tg_id,))
            await self.conn.commit()
            return True, "Access pass activated successfully!"

    async def list_tokens(self, limit: int = 35) -> list[dict[str, Any]]:
        return await self._fetchall(
            """
            SELECT t.token, t.created_by, t.created_at, t.used_by, t.used_at,
                   u.username, u.first_name
            FROM access_tokens t
            LEFT JOIN users u ON u.tg_id = t.used_by
            ORDER BY t.created_at DESC
            LIMIT ?
            """,
            (limit,),
        )

    # ------------------------------------------------------------------- pins

    async def add_pin(self, tg_id: int, pincode: str, label: str | None = None) -> bool:
        try:
            await self._write(
                "INSERT INTO pins(tg_id, pincode, label, created_at) VALUES(?, ?, ?, ?)",
                (tg_id, pincode, label, utcnow_iso()),
            )
            return True
        except sqlite3.IntegrityError:
            return False

    async def remove_pin(self, tg_id: int, pincode: str) -> bool:
        async def _exec() -> bool:
            async with self._write_lock:
                c1 = await self.conn.execute(
                    "DELETE FROM pins WHERE tg_id = ? AND pincode = ?", (tg_id, pincode)
                )
                c2 = await self.conn.execute(
                    "DELETE FROM specific_alerts WHERE tg_id = ? AND pincode = ?", (tg_id, pincode)
                )
                count1 = c1.rowcount if (c1.rowcount is not None and c1.rowcount > 0) else 0
                count2 = c2.rowcount if (c2.rowcount is not None and c2.rowcount > 0) else 0
                await c1.close()
                await c2.close()
                return (count1 + count2) > 0

        return await self._run_with_retry(_exec)

    async def list_pins(self, tg_id: int) -> list[dict[str, Any]]:
        return await self._fetchall(
            """
            SELECT pincode, MAX(label) AS label, MIN(created_at) AS created_at
            FROM (
                SELECT pincode, label, created_at FROM pins WHERE tg_id = ?
                UNION ALL
                SELECT pincode, NULL AS label, created_at FROM specific_alerts WHERE tg_id = ?
            )
            GROUP BY pincode
            ORDER BY created_at
            """,
            (tg_id, tg_id),
        )

    async def count_pins(self, tg_id: int) -> int:
        row = await self._fetchone(
            """
            SELECT COUNT(DISTINCT pincode) AS n
            FROM (
                SELECT pincode FROM pins WHERE tg_id = ?
                UNION
                SELECT pincode FROM specific_alerts WHERE tg_id = ?
            )
            """,
            (tg_id, tg_id),
        )
        return int(row["n"]) if row else 0

    async def all_pincodes(self) -> list[str]:
        rows = await self._fetchall(
            """
            SELECT DISTINCT pincode FROM pins
            UNION
            SELECT DISTINCT pincode FROM specific_alerts
            ORDER BY pincode
            """
        )
        return [str(row["pincode"]) for row in rows]

    async def all_active_subscribers(self) -> list[int]:
        rows = await self._fetchall(
            """
            SELECT DISTINCT tg_id
            FROM users
            WHERE notifications = 1
              AND (has_access = 1 OR tg_id IN (SELECT tg_id FROM admin_users))
            ORDER BY tg_id
            """
        )
        return [int(row["tg_id"]) for row in rows]

    async def subscribers(self, pincode: str | None = None) -> list[int]:
        return await self.all_active_subscribers()

    async def pins_for_user(self, tg_id: int) -> list[str]:
        rows = await self._fetchall(
            """
            SELECT DISTINCT pincode FROM (
                SELECT pincode FROM pins WHERE tg_id = ?
                UNION
                SELECT pincode FROM specific_alerts WHERE tg_id = ?
            ) ORDER BY pincode
            """,
            (tg_id, tg_id),
        )
        return [str(row["pincode"]) for row in rows]

    async def general_pins_for_user(self, tg_id: int) -> list[str]:
        rows = await self._fetchall(
            "SELECT DISTINCT pincode FROM pins WHERE tg_id = ? ORDER BY pincode",
            (tg_id,),
        )
        return [str(row["pincode"]) for row in rows]

    async def user_has_general_pin(self, tg_id: int, pincode: str) -> bool:
        row = await self._fetchone(
            "SELECT 1 FROM pins WHERE tg_id = ? AND pincode = ?", (tg_id, pincode)
        )
        return row is not None

    # -------------------------------------------------------- specific alerts

    async def add_specific_alert(
        self,
        tg_id: int,
        platform: str,
        pincode: str,
        product_id: str,
        url: str,
        title: str | None = None,
    ) -> tuple[bool, str, dict[str, Any] | None]:
        now = utcnow_iso()
        async with self._write_lock:
            try:
                cursor = await self.conn.execute(
                    """
                    INSERT INTO specific_alerts(tg_id, platform, pincode, product_id, url, title, created_at)
                    VALUES(?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(tg_id, platform, pincode, product_id) DO UPDATE SET
                        url = excluded.url,
                        title = COALESCE(excluded.title, specific_alerts.title)
                    """,
                    (tg_id, platform, pincode, str(product_id), url, title, now),
                )
                await self.conn.commit()
                await cursor.close()
            except sqlite3.Error as exc:
                return False, str(exc), None

        row = await self._fetchone(
            "SELECT * FROM specific_alerts WHERE tg_id = ? AND platform = ? AND pincode = ? AND product_id = ?",
            (tg_id, platform, pincode, str(product_id)),
        )
        return True, "Added", row

    async def remove_specific_alert(self, tg_id: int, alert_id: int) -> bool:
        count = await self._write(
            "DELETE FROM specific_alerts WHERE tg_id = ? AND id = ?",
            (tg_id, alert_id),
        )
        return count > 0

    async def clear_specific_alerts(self, tg_id: int, pincode: str | None = None) -> int:
        if pincode:
            return await self._write(
                "DELETE FROM specific_alerts WHERE tg_id = ? AND pincode = ?",
                (tg_id, pincode),
            )
        return await self._write(
            "DELETE FROM specific_alerts WHERE tg_id = ?", (tg_id,)
        )

    async def get_specific_alerts(
        self, tg_id: int, pincode: str | None = None, platform: str | None = None
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM specific_alerts WHERE tg_id = ?"
        params: list[Any] = [tg_id]
        if pincode:
            sql += " AND pincode = ?"
            params.append(pincode)
        if platform:
            sql += " AND platform = ?"
            params.append(platform)
        sql += " ORDER BY id DESC"
        return await self._fetchall(sql, params)

    async def has_specific_alerts(
        self, tg_id: int, pincode: str, platform: str | None = None
    ) -> bool:
        sql = "SELECT COUNT(*) AS n FROM specific_alerts WHERE tg_id = ? AND pincode = ?"
        params: list[Any] = [tg_id, pincode]
        if platform:
            sql += " AND platform = ?"
            params.append(platform)
        row = await self._fetchone(sql, params)
        return bool(row and row["n"] > 0)

    async def is_product_watched(
        self,
        tg_id: int,
        pincode: str,
        platform: str,
        product_id: str,
        url: str | None = None,
        title: str | None = None,
    ) -> bool:
        all_alerts = await self.get_specific_alerts(tg_id)
        if not all_alerts:
            return False

        alerts = [
            a for a in all_alerts
            if not a.get("pincode") or str(a.get("pincode")) == str(pincode) or platform == "firstcry"
        ]
        if not alerts:
            return False

        target_pid = str(product_id or "").strip().lower()
        target_url = (url or "").strip().lower()
        target_title_slug = slugify(title or "") if title else ""

        for alert in alerts:
            if alert["platform"] != platform:
                continue
            a_pid = str(alert.get("product_id") or "").strip().lower()
            a_url = str(alert.get("url") or "").strip().lower()
            a_title = alert.get("title") or ""
            a_slug = slugify(a_title) if a_title else ""

            # 1. Product ID match
            if a_pid and target_pid and a_pid == target_pid:
                return True
            # 2. URL substring or exact match
            if a_url and target_url and (a_url == target_url or (a_pid and len(a_pid) >= 4 and a_pid in target_url) or (target_pid and len(target_pid) >= 4 and target_pid in a_url)):
                return True
            # 3. Blinkit prid matching
            if a_pid and target_url and f"/prid/{a_pid}" in target_url:
                return True
            # 4. Slug / Title matching (normalize spacing around hotwheels / gt-r variants)
            if a_slug and len(a_slug) >= 4 and a_slug not in {"cars", "toys", "pack", "mini"} and target_title_slug:
                norm_target = re.sub(r"\bgtr\b", "gt-r", re.sub(r"\bhotwheels\b", "hot-wheels", target_title_slug))
                norm_alert = re.sub(r"\bgtr\b", "gt-r", re.sub(r"\bhotwheels\b", "hot-wheels", a_slug))
                padded_target = f"-{norm_target}-"
                padded_alert = f"-{norm_alert}-"
                if (
                    norm_alert == norm_target
                    or padded_alert in padded_target
                    or (len(norm_target) >= 4 and padded_target in padded_alert)
                ):
                    return True
                compact_target = norm_target.replace("-", "")
                compact_alert = norm_alert.replace("-", "")
                if len(compact_alert) >= 12 and len(compact_target) >= 12 and (
                    compact_alert in compact_target or compact_target in compact_alert
                ):
                    return True

        return False

    # --------------------------------------------------------------- products

    async def get_product(self, row_id: int) -> dict[str, Any] | None:
        return await self._fetchone("SELECT * FROM products WHERE id = ?", (row_id,))

    async def product_by_key(
        self, platform: str, product_id: str, pin_code: str
    ) -> dict[str, Any] | None:
        return await self._fetchone(
            "SELECT * FROM products WHERE platform = ? AND product_id = ? AND pin_code = ?",
            (platform, product_id, pin_code),
        )

    async def upsert_product(
        self, product: ProductResult, pin_code: str, now: str | None = None
    ) -> UpsertResult:
        now = now or utcnow_iso()
        async def _exec():
            async with self._write_lock:
                cursor = await self.conn.execute(
                    "SELECT * FROM products WHERE platform = ? AND product_id = ? AND pin_code = ?",
                    (product.platform, product.product_id, pin_code),
                )
                existing_row = await cursor.fetchone()
                await cursor.close()
                existing = dict(existing_row) if existing_row is not None else None

                if existing is None:
                    episode = 1 if product.available else 0
                    inserted = await self.conn.execute(
                        """
                        INSERT INTO products(
                            platform, product_id, pin_code, title, url, search_url, url_verified,
                            image_url, price, mrp, available, episode, last_price, last_seen_at,
                            available_since, first_seen_at, updated_at
                        ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            product.platform,
                            product.product_id,
                            pin_code,
                            product.title,
                            product.url,
                            product.search_url,
                            1 if product.url_verified else 0,
                            product.image_url,
                            product.price,
                            product.mrp,
                            1 if product.available else 0,
                            episode,
                            None,
                            now,
                            now if product.available else None,
                            now,
                            now,
                        ),
                    )
                    row_id = int(inserted.lastrowid or 0)
                    return UpsertResult(
                        row_id=row_id,
                        transition="new" if product.available else "none",
                    )

                old_price = existing["price"]
                episode = int(existing["episode"])
                transition = "none"
                available_since = existing["available_since"]

                if product.available:
                    if not existing["available"]:
                        episode += 1
                        available_since = now
                        transition = "restocked"
                    elif (
                        old_price is not None
                        and product.price is not None
                        and float(product.price) < float(old_price)
                    ):
                        transition = "price_drop"
                else:
                    if existing["available"]:
                        transition = "went_oos"
                    available_since = None

                last_price = (
                    old_price
                    if product.price is not None
                    and old_price is not None
                    and float(old_price) != float(product.price)
                    else existing["last_price"]
                )
                await self.conn.execute(
                    """
                    UPDATE products SET
                        title = ?, url = ?, search_url = ?, url_verified = ?, image_url = ?,
                        price = ?, mrp = ?, available = ?, episode = ?, last_price = ?,
                        last_seen_at = ?, available_since = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        product.title,
                        product.url,
                        product.search_url,
                        1 if product.url_verified else 0,
                        product.image_url,
                        product.price,
                        product.mrp,
                        1 if product.available else 0,
                        episode,
                        last_price,
                        now,
                        available_since,
                        now,
                        existing["id"],
                    ),
                )
                return UpsertResult(
                    row_id=int(existing["id"]), transition=transition, old_price=old_price
                )
        return await self._run_with_retry(_exec)

    async def mark_missing_unavailable(
        self, platform: str, pin_code: str, seen_ids: Iterable[str], now: str | None = None
    ) -> list[dict[str, Any]]:
        now = now or utcnow_iso()
        seen = set(seen_ids)
        rows = await self._fetchall(
            "SELECT * FROM products WHERE platform = ? AND pin_code = ? AND available = 1",
            (platform, pin_code),
        )
        missing_rows = [dict(row) for row in rows if str(row["product_id"]) not in seen]
        if not missing_rows:
            return []
        async def _exec():
            async with self._write_lock:
                for r in missing_rows:
                    await self.conn.execute(
                        """
                        UPDATE products
                        SET available = 0, available_since = NULL, updated_at = ?
                        WHERE id = ?
                        """,
                        (now, r["id"]),
                    )
                    r["available"] = 0
            return missing_rows
        return await self._run_with_retry(_exec)

    async def mark_product_unavailable(self, row_id: int, now: str | None = None) -> None:
        await self._write(
            """
            UPDATE products
            SET available = 0, available_since = NULL, updated_at = ?
            WHERE id = ?
            """,
            (now or utcnow_iso(), row_id),
        )

    def _pins_clause(self, pins: Sequence[str]) -> tuple[str, list[Any]]:
        if not pins:
            return " AND (platform = 'firstcry' OR pin_code = 'India')", []
        placeholders = ",".join("?" for _ in pins)
        return f" AND (pin_code IN ({placeholders}) OR platform = 'firstcry' OR pin_code = 'India')", list(pins)

    async def available_products(
        self, pins: Sequence[str], limit: int = 10, offset: int = 0
    ) -> list[dict[str, Any]]:
        clause, params = self._pins_clause(pins)
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
        if len(pins) == 1:
            return await self._fetchall(
                """
                SELECT 
                    MIN(id) AS id,
                    platform,
                    product_id,
                    title,
                    url,
                    search_url,
                    MAX(url_verified) AS url_verified,
                    image_url,
                    MIN(price) AS price,
                    MIN(mrp) AS mrp,
                    1 AS available,
                    MAX(episode) AS episode,
                    pin_code
                FROM products
                WHERE available = 1 AND updated_at >= ? AND (pin_code = ? OR platform = 'firstcry' OR pin_code = 'India')
                GROUP BY platform, LOWER(TRIM(title))
                ORDER BY platform ASC, title ASC, price ASC
                LIMIT ? OFFSET ?
                """,
                [cutoff, pins[0], limit, offset],
            )
        return await self._fetchall(
            f"""
            SELECT 
                MIN(id) AS id,
                platform,
                product_id,
                title,
                url,
                search_url,
                MAX(url_verified) AS url_verified,
                image_url,
                MIN(price) AS price,
                MIN(mrp) AS mrp,
                1 AS available,
                MAX(episode) AS episode,
                GROUP_CONCAT(DISTINCT pin_code) AS pins_list,
                MIN(pin_code) AS pin_code
            FROM products
            WHERE available = 1 AND updated_at >= ?{clause}
            GROUP BY platform, LOWER(TRIM(title))
            ORDER BY platform ASC, title ASC, price ASC
            LIMIT ? OFFSET ?
            """,
            [cutoff, *params, limit, offset],
        )

    async def count_available(self, pins: Sequence[str]) -> int:
        clause, params = self._pins_clause(pins)
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
        if len(pins) == 1:
            row = await self._fetchone(
                """
                SELECT COUNT(DISTINCT platform || ':' || LOWER(TRIM(title))) AS n 
                FROM products 
                WHERE available = 1 AND updated_at >= ? AND (pin_code = ? OR platform = 'firstcry' OR pin_code = 'India')
                """,
                [cutoff, pins[0]],
            )
        else:
            row = await self._fetchone(
                f"""
                SELECT COUNT(DISTINCT platform || ':' || LOWER(TRIM(title))) AS n 
                FROM products 
                WHERE available = 1 AND updated_at >= ?{clause}
                """,
                [cutoff, *params],
            )
        return int(row["n"]) if row else 0

    async def expire_stale_products(self, max_age_hours: float = 4.0) -> int:
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=max_age_hours)).isoformat()
        scan_cutoff = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()
        async with self._write_lock:
            cursor = await self.conn.execute(
                """
                UPDATE products 
                SET available = 0, available_since = NULL, updated_at = ?
                WHERE available = 1 AND updated_at < ?
                """,
                (utcnow_iso(), cutoff),
            )
            affected = cursor.rowcount
            await cursor.close()
            await self.conn.execute(
                "DELETE FROM scan_runs WHERE finished_at IS NOT NULL AND finished_at < ?",
                (scan_cutoff,),
            )
            await self.conn.commit()
            return affected

    async def history_products(
        self, pins: Sequence[str], limit: int = 10, offset: int = 0
    ) -> list[dict[str, Any]]:
        clause, params = self._pins_clause(pins)
        return await self._fetchall(
            f"""
            SELECT * FROM products
            WHERE episode > 0{clause}
            ORDER BY updated_at DESC, id DESC
            LIMIT ? OFFSET ?
            """,
            [*params, limit, offset],
        )

    async def count_history(self, pins: Sequence[str]) -> int:
        clause, params = self._pins_clause(pins)
        row = await self._fetchone(
            f"SELECT COUNT(*) AS n FROM products WHERE episode > 0{clause}", params
        )
        return int(row["n"]) if row else 0

    async def products_for_pin(self, pin_code: str) -> list[dict[str, Any]]:
        return await self._fetchall(
            "SELECT * FROM products WHERE pin_code = ? ORDER BY updated_at DESC", (pin_code,)
        )

    # ---------------------------------------------------------- notifications

    async def is_product_reminder_due(
        self, product_row_id: int, cooldown_seconds: int = 1800
    ) -> bool:
        cursor = await self.conn.execute(
            """
            SELECT n.sent_at
            FROM notifications n
            JOIN products p ON p.id = n.product_row_id
            WHERE p.url = (SELECT url FROM products WHERE id = ?)
               OR (p.platform = (SELECT platform FROM products WHERE id = ?)
                   AND p.product_id = (SELECT product_id FROM products WHERE id = ?))
            ORDER BY n.sent_at DESC LIMIT 1
            """,
            (product_row_id, product_row_id, product_row_id),
        )
        row = await cursor.fetchone()
        await cursor.close()
        if not row or not row["sent_at"]:
            return False
        last_dt = parse_iso(row["sent_at"])
        if last_dt is None:
            return False
        elapsed = (datetime.now(timezone.utc) - last_dt).total_seconds()
        return elapsed >= cooldown_seconds

    async def is_product_notified(
        self,
        tg_id: int,
        platform: str,
        product_id: str,
        pin_code: str,
        url: str | None = None,
        title: str | None = None,
    ) -> bool:
        """Return True if this product has EVER been notified to this user for this pincode."""
        cursor = await self.conn.execute(
            """
            SELECT 1 FROM notified_products
            WHERE tg_id = ?
              AND platform = ?
              AND pin_code = ?
              AND (
                  product_id = ?
                  OR (url IS NOT NULL AND url != '' AND url = ?)
                  OR (title IS NOT NULL AND title != '' AND LOWER(TRIM(title)) = LOWER(TRIM(?)))
              )
            LIMIT 1
            """,
            (tg_id, platform, pin_code, str(product_id), url or "", title or ""),
        )
        row = await cursor.fetchone()
        await cursor.close()
        if row is not None:
            return True

        cursor = await self.conn.execute(
            """
            SELECT 1 FROM notifications n
            JOIN products p ON p.id = n.product_row_id
            WHERE n.tg_id = ?
              AND p.platform = ?
              AND p.pin_code = ?
              AND (
                  p.product_id = ?
                  OR (p.url IS NOT NULL AND p.url != '' AND p.url = ?)
                  OR (p.title IS NOT NULL AND p.title != '' AND LOWER(TRIM(p.title)) = LOWER(TRIM(?)))
              )
              AND n.kind IN ('in_stock', 'target_in_stock')
            LIMIT 1
            """,
            (tg_id, platform, pin_code, str(product_id), url or "", title or ""),
        )
        row2 = await cursor.fetchone()
        await cursor.close()
        return row2 is not None

    async def is_already_notified(
        self,
        tg_id: int,
        pin_code: str,
        platform: str,
        product_id: str,
        url: str | None = None,
        episode: int = 0,
        kind: str = "in_stock",
        title: str | None = None,
    ) -> bool:
        is_national = (platform == "firstcry")
        pin_filter = "" if is_national else "AND p.pin_code = ?"
        params: list[Any] = [tg_id, url, platform, product_id]
        if not is_national:
            params.append(pin_code)
        params.extend([episode, kind])

        cursor = await self.conn.execute(
            f"""
            SELECT n.id
            FROM notifications n
            JOIN products p ON p.id = n.product_row_id
            WHERE n.tg_id = ?
              AND (
                  (p.url IS NOT NULL AND p.url != '' AND p.url = ?)
                  OR (p.platform = ? AND p.product_id = ?)
              )
              {pin_filter}
              AND n.episode = ?
              AND n.kind = ?
            LIMIT 1
            """,
            params,
        )
        row = await cursor.fetchone()
        await cursor.close()
        return row is not None

    async def reserve_notification(
        self,
        tg_id: int,
        product_row_id: int,
        episode: int,
        kind: str,
        price: float | None,
        cooldown_seconds: int = 1800,
    ) -> bool:
        async def _exec():
            async with self._write_lock:
                cursor = await self.conn.execute(
                    "SELECT title, url, platform, product_id, episode, pin_code FROM products WHERE id = ?",
                    (product_row_id,),
                )
                p_row = await cursor.fetchone()
                await cursor.close()
                if not p_row:
                    return False

                p_row = dict(p_row)
                title = str(p_row.get("title") or "")
                url = p_row["url"]
                platform = p_row["platform"]
                product_id = p_row["product_id"]
                pin_code = p_row.get("pin_code")
                current_episode = int(episode or p_row.get("episode") or 1)

                p_pin = str(pin_code or p_row.get("pin_code") or "")
                is_national = (platform == "firstcry")
                pin_filter = "" if is_national else "AND p.pin_code = ?"
                base_params = [tg_id, url, platform, product_id, platform, title]

                # 1. Cooldown / anti-flicker check:
                is_target_alert = kind in ("target_in_stock", "target_went_oos")

                if cooldown_seconds > 0:
                    cd_params = list(base_params)
                    if not is_national:
                        cd_params.append(p_pin)
                    cd_params.extend([kind, kind, kind])

                    cursor = await self.conn.execute(
                        f"""
                        SELECT n.sent_at, n.episode
                        FROM notifications n
                        JOIN products p ON p.id = n.product_row_id
                        WHERE n.tg_id = ?
                          AND (
                              (p.url IS NOT NULL AND p.url != '' AND p.url = ?)
                              OR (p.platform = ? AND p.product_id = ?)
                              OR (p.platform = ? AND LOWER(TRIM(p.title)) = LOWER(TRIM(?)))
                          )
                          {pin_filter}
                          AND (
                              (n.kind IN ('in_stock', 'target_in_stock') AND ? IN ('in_stock', 'target_in_stock'))
                              OR (n.kind IN ('went_oos', 'target_went_oos') AND ? IN ('went_oos', 'target_went_oos'))
                              OR n.kind = ?
                          )
                        ORDER BY n.sent_at DESC
                        LIMIT 1
                        """,
                        cd_params,
                    )
                    last_alert = await cursor.fetchone()
                    await cursor.close()
                    if last_alert and last_alert["sent_at"]:
                        last_dt = parse_iso(last_alert["sent_at"])
                        if last_dt is not None:
                            elapsed = (datetime.now(timezone.utc) - last_dt).total_seconds()
                            last_ep = int(last_alert["episode"] or 0)
                            if is_target_alert and last_ep != current_episode:
                                limit = 0
                            elif last_ep != current_episode:
                                limit = min(300, cooldown_seconds)
                            else:
                                limit = cooldown_seconds
                            if elapsed < limit:
                                return False

                # 2. Episode deduplication across all platforms (FirstCry and Blinkit).
                # Always scope exact-episode check by p.pin_code so legacy/retired PIN rows
                # from past months cannot collide with canonical PIN episode counters;
                # cross-PIN flicker suppression is already handled by cooldown in step 1.
                ep_params = [*base_params, p_pin, current_episode, kind]

                cursor = await self.conn.execute(
                    """
                    SELECT n.id
                    FROM notifications n
                    JOIN products p ON p.id = n.product_row_id
                    WHERE n.tg_id = ?
                      AND (
                          (p.url IS NOT NULL AND p.url != '' AND p.url = ?)
                          OR (p.platform = ? AND p.product_id = ?)
                          OR (p.platform = ? AND LOWER(TRIM(p.title)) = LOWER(TRIM(?)))
                      )
                      AND p.pin_code = ?
                      AND n.episode = ?
                      AND n.kind = ?
                    LIMIT 1
                    """,
                    ep_params,
                )
                already_notified = await cursor.fetchone()
                await cursor.close()

                if already_notified:
                    return False

                now = utcnow_iso()
                cursor = await self.conn.execute(
                    """
                    INSERT INTO notifications(
                        tg_id, product_row_id, episode, kind, price, sent_at
                    ) VALUES(?, ?, ?, ?, ?, ?)
                    ON CONFLICT(tg_id, product_row_id, episode, kind) DO NOTHING
                    """,
                    (tg_id, product_row_id, current_episode, kind, price, now),
                )
                affected = cursor.rowcount
                await cursor.close()

                return affected > 0
        return await self._run_with_retry(_exec)

    async def release_notification(
        self, tg_id: int, product_row_id: int, episode: int, kind: str
    ) -> None:
        """Undo a reservation when delivery failed, so the alert can retry later."""
        async with self._write_lock:
            cursor = await self.conn.execute(
                "SELECT title, url, platform, product_id, episode, pin_code FROM products WHERE id = ?",
                (product_row_id,),
            )
            p_row = await cursor.fetchone()
            await cursor.close()
            if p_row:
                p_row = dict(p_row)
                title = str(p_row.get("title") or "")
                url = p_row["url"]
                platform = p_row["platform"]
                product_id = p_row["product_id"]
                pin_code = str(p_row.get("pin_code") or "")
                current_episode = int(episode or p_row.get("episode") or 1)
                await self.conn.execute(
                    """
                    DELETE FROM notifications
                    WHERE tg_id = ?
                      AND (
                          product_row_id = ?
                          OR product_row_id IN (
                              SELECT id FROM products
                              WHERE (url IS NOT NULL AND url != '' AND url = ?)
                                 OR (platform = ? AND product_id = ?)
                                 OR (platform = ? AND LOWER(TRIM(title)) = LOWER(TRIM(?)))
                          )
                      )
                      AND episode = ?
                      AND kind = ?
                    """,
                    (tg_id, product_row_id, url, platform, product_id, platform, title, current_episode, kind),
                )
                await self.conn.execute(
                    """
                    DELETE FROM notified_products
                    WHERE tg_id = ? AND platform = ? AND product_id = ? AND pin_code = ?
                    """,
                    (tg_id, platform, str(product_id), pin_code),
                )
            else:
                await self.conn.execute(
                    """
                    DELETE FROM notifications
                    WHERE tg_id = ? AND product_row_id = ? AND episode = ? AND kind = ?
                    """,
                    (tg_id, product_row_id, episode, kind),
                )
            await self.conn.commit()

    async def notification_count(self) -> int:
        row = await self._fetchone("SELECT COUNT(*) AS n FROM notifications")
        return int(row["n"]) if row else 0

    # ------------------------------------------------------------------ scans

    async def record_scan(
        self,
        *,
        started_at: str,
        finished_at: str,
        trigger: str,
        platform: str,
        pin_code: str,
        status: str,
        found: int = 0,
        new_items: int = 0,
        error: str | None = None,
    ) -> None:
        await self._write(
            """
            INSERT INTO scan_runs(
                started_at, finished_at, trigger, platform, pin_code, status, found,
                new_items, error
            ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                started_at,
                finished_at,
                trigger,
                platform,
                pin_code,
                status,
                found,
                new_items,
                error,
            ),
        )

    async def recent_scan_runs(self, limit: int = 200) -> list[dict[str, Any]]:
        return await self._fetchall(
            "SELECT * FROM scan_runs ORDER BY finished_at DESC LIMIT ?", (limit,)
        )

    async def last_scan_by_platform(self) -> dict[str, dict[str, Any]]:
        rows = await self.recent_scan_runs(400)
        latest: dict[str, dict[str, Any]] = {}
        for row in rows:
            platform = str(row["platform"])
            if platform not in latest:
                latest[platform] = row
        return latest

    async def last_successful_scan(self) -> str | None:
        row = await self._fetchone(
            "SELECT MAX(finished_at) AS ts FROM scan_runs WHERE status = 'ok'"
        )
        return row["ts"] if row and row["ts"] else None

    async def recent_errors(self, limit: int = 10, max_age_hours: int = 24) -> list[dict[str, Any]]:
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=max_age_hours)).isoformat()
        return await self._fetchall(
            """
            SELECT * FROM scan_runs
            WHERE status = 'error' AND finished_at >= ?
            ORDER BY finished_at DESC
            LIMIT ?
            """,
            (cutoff, limit),
        )

    async def stats(self) -> dict[str, Any]:
        users = await self._fetchone("SELECT COUNT(*) AS n FROM users")
        pins = await self._fetchone("SELECT COUNT(*) AS n FROM pins")
        products = await self._fetchone(
            "SELECT COUNT(DISTINCT platform || ':' || product_id) AS n FROM products"
        )
        available = await self._fetchone(
            "SELECT COUNT(DISTINCT platform || ':' || product_id) AS n FROM products WHERE available = 1"
        )
        scans = await self._fetchone("SELECT COUNT(*) AS n FROM scan_runs")
        alerts = await self._fetchone("SELECT COUNT(*) AS n FROM notifications")
        return {
            "users": int(users["n"]) if users else 0,
            "pins": int(pins["n"]) if pins else 0,
            "products": int(products["n"]) if products else 0,
            "available": int(available["n"]) if available else 0,
            "scans": int(scans["n"]) if scans else 0,
            "alerts": int(alerts["n"]) if alerts else 0,
        }

    # ----------------------------------------------------------- pincode cache

    async def pincode_get(self, pincode: str) -> dict[str, Any] | None:
        return await self._fetchone(
            "SELECT * FROM pincode_cache WHERE pincode = ?", (pincode,)
        )

    async def pincode_set(
        self,
        pincode: str,
        lat: float,
        lon: float,
        city: str | None,
        state: str | None,
        source: str,
    ) -> None:
        await self._write(
            """
            INSERT INTO pincode_cache(pincode, lat, lon, city, state, source, fetched_at)
            VALUES(?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(pincode) DO UPDATE SET
                lat = excluded.lat, lon = excluded.lon, city = excluded.city,
                state = excluded.state, source = excluded.source,
                fetched_at = excluded.fetched_at
            """,
            (pincode, lat, lon, city, state, source, utcnow_iso()),
        )

    # --------------------------------------------------------------- app state

    async def state_get(self, key: str) -> str | None:
        row = await self._fetchone("SELECT value FROM app_state WHERE key = ?", (key,))
        return str(row["value"]) if row else None

    async def state_set(self, key: str, value: str) -> None:
        await self._write(
            """
            INSERT INTO app_state(key, value, updated_at) VALUES(?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value,
                updated_at = excluded.updated_at
            """,
            (key, value, utcnow_iso()),
        )

    async def is_maintenance(self) -> bool:
        return await self.state_get("maintenance") == "on"
