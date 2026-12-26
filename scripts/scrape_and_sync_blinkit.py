"""Scrape Blinkit from local residential Mac using Scrapling/Camoufox, and sync products directly into EC2 database."""
from __future__ import annotations

import asyncio
import json
import os
import shlex
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None  # type: ignore[assignment]

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def _load_env_file() -> Path:
    raw = os.environ.get("ENV_FILE", "").strip()
    if raw:
        candidate = Path(raw)
        if not candidate.is_absolute():
            candidate = REPO_ROOT / candidate
    elif (REPO_ROOT / ".env.blinkit").exists():
        candidate = REPO_ROOT / ".env.blinkit"
    else:
        candidate = REPO_ROOT / ".env"
    if candidate.exists():
        from dotenv import load_dotenv
        load_dotenv(candidate, override=False)
    return candidate


_load_env_file()

from dataclasses import replace

from config import get_settings
from database import Database
from platforms.base import Location
from platforms.blinkit import BlinkitConnector
from utils.pincode import PincodeResolver

TARGET_PINS = ["400047", "400054", "400056", "400104"]
EC2_HOST = os.environ.get("EC2_HOST", "ubuntu@3.108.201.130")
EC2_BLINKIT_DIR = os.environ.get("EC2_BLINKIT_DIR", "/home/ubuntu/hotwheels-blinkit-radar").rstrip("/") or "/home/ubuntu/hotwheels-blinkit-radar"
SSH_KEY = Path(os.environ.get("SSH_KEY_PATH", "data/hotwheels-radar-key.pem")).expanduser().resolve()

def _should_use_local_db(settings: Any) -> bool:
    """Use local SQLite DB only when explicitly targeting a Blinkit DB without EC2 push override."""
    if os.environ.get("BLINKIT_FORCE_EC2_SYNC", "").strip() == "1":
        return False
    db_path = getattr(settings, "database_path", None)
    return bool(db_path and db_path.exists() and db_path.name == "blinkit.db")


def get_target_pins() -> list[str]:
    settings = get_settings()
    local_db = settings.database_path
    if _should_use_local_db(settings):
        try:
            import sqlite3
            con = sqlite3.connect(local_db)
            cur = con.cursor()
            cur.execute("""
                SELECT DISTINCT pincode FROM (
                    SELECT p.pincode FROM pins p JOIN users u ON u.tg_id = p.tg_id WHERE u.notifications = 1
                    UNION
                    SELECT s.pincode FROM specific_alerts s JOIN users u ON u.tg_id = s.tg_id WHERE u.notifications = 1
                ) WHERE pincode IS NOT NULL AND pincode != ''
            """)
            rows = [r[0] for r in cur.fetchall() if r[0]]
            con.close()
            if rows:
                return sorted(rows)
        except Exception:
            pass

    if not SSH_KEY.exists():
        return TARGET_PINS
    try:
        raw_env = os.environ.get("ENV_FILE", "").strip()
        remote_env = (Path(raw_env).name if Path(raw_env).is_absolute() else raw_env) if raw_env else ".env.blinkit"
        remote_py = (
            "import sqlite3; "
            "from pathlib import Path; "
            "from dotenv import load_dotenv; "
            f"ef = Path({remote_env!r}); "
            "ef.exists() and load_dotenv(ef, override=False); "
            "from config import get_settings; "
            "db = get_settings().database_path; "
            "db = Path('data/blinkit.db') if (not db.exists() and Path('data/blinkit.db').exists()) else db; "
            "con = sqlite3.connect(str(db)); "
            "cur = con.cursor(); "
            "cur.execute(\"SELECT DISTINCT pincode FROM (SELECT p.pincode FROM pins p JOIN users u ON u.tg_id = p.tg_id WHERE u.notifications = 1 UNION SELECT s.pincode FROM specific_alerts s JOIN users u ON u.tg_id = s.tg_id WHERE u.notifications = 1) WHERE pincode IS NOT NULL AND pincode != ''\"); "
            "print(','.join(r[0] for r in cur.fetchall() if r[0])); "
            "con.close()"
        )
        cmd = [
            "ssh", "-o", "StrictHostKeyChecking=no", "-i", str(SSH_KEY), EC2_HOST,
            f"cd {shlex.quote(EC2_BLINKIT_DIR)} && .venv/bin/python -c {shlex.quote(remote_py)}",
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=8)
        if res.returncode == 0 and res.stdout.strip():
            pins = [p.strip() for p in res.stdout.strip().split(",") if p.strip()]
            if pins:
                return sorted(pins)
    except Exception:
        pass
    return TARGET_PINS

async def main():
    lock_handle = None
    if fcntl is not None:
        lock_handle = open("/tmp/blinkit_sync.lock", "w")
        try:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("⏳ Previous Blinkit sync is still running; skipping overlapping cycle.")
            lock_handle.close()
            return
    try:
        await _run_sync_once()
    finally:
        if lock_handle is not None:
            try:
                fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)
            except Exception:
                pass
            lock_handle.close()


async def _run_sync_once():
    pins = get_target_pins()
    print(f"🚀 Starting Blinkit scraper for PINs: {pins}")
    settings = replace(get_settings(), blinkit_use_scrapling=True)
    connector = BlinkitConnector(settings)
    
    # Resolver (persisted cache skips repeated Nominatim lookups across cycles)
    cache_db_path = REPO_ROOT / "data" / "blinkit_pincode_cache.db"
    cache_db_path.parent.mkdir(parents=True, exist_ok=True)
    db = Database(cache_db_path)
    await db.connect()
    import httpx
    scraped_data: list[dict[str, Any]] = []
    scanned_pins: list[str] = []
    failed_errors: list[tuple[str, str]] = []
    pin_status: dict[str, dict[str, Any]] = {}
    locations: list[Location] = []
    async with httpx.AsyncClient() as client:
        resolver = PincodeResolver(db, settings, client)
        for pin in pins:
            loc = await resolver.resolve(pin)
            print(f"📍 Resolved {pin}: lat={loc.lat}, lon={loc.lon}, city={loc.city}")
            locations.append(loc)

    print(f"\n🌐 Scraping Blinkit across {len(locations)} PIN(s) in a single browser session...")
    scan_started = time.monotonic()
    batch = await connector.search_many_scrapling("hot wheels", locations)
    scan_elapsed = time.monotonic() - scan_started

    for pin in pins:
        products, authoritative, err = batch.get(pin, ([], False, "missing outcome"))
        if err:
            print(f"❌ Failed to scrape PIN {pin}: {err}")
            pin_status[pin] = {"ok": False, "authoritative": False, "count": 0}
            failed_errors.append((pin, str(err)))
            continue

        print(f"✅ Found {len(products)} products for PIN {pin} (authoritative={authoritative})")
        pin_data = []
        for p in products:
            item_dict = {
                "pin_code": pin,
                "platform": p.platform,
                "product_id": p.product_id,
                "title": p.title,
                "price": p.price,
                "mrp": p.mrp,
                "available": p.available,
                "url": p.url,
                "search_url": p.search_url,
                "url_verified": p.url_verified,
                "image_url": p.image_url,
            }
            pin_data.append(item_dict)
            scraped_data.append(item_dict)

        entry = {"ok": True, "authoritative": bool(authoritative), "count": len(pin_data)}
        pin_status[pin] = entry
        scanned_pins.append(pin)

        if _should_use_local_db(settings):
            try:
                from scripts.import_blinkit_sync import sync_payload_data
                dispatched = await sync_payload_data({
                    "scanned_pins": [pin],
                    "pin_status": {pin: entry},
                    "products": pin_data,
                })
                print(f"⚡ Instant sync complete for PIN {pin}: {dispatched} alerts sent!")
            except Exception as sync_err:
                print(f"⚠️ Instant sync error for PIN {pin}: {sync_err}")

    await db.close()

    ok_count = len(scanned_pins)
    auth_count = sum(1 for st in pin_status.values() if st.get("ok") and st.get("authoritative"))
    print(
        f"\n📊 Blinkit scan summary: elapsed={scan_elapsed:.1f}s | "
        f"pins={len(pins)} | ok={ok_count} (authoritative={auth_count}) | "
        f"failed={len(failed_errors)} | products={len(scraped_data)}"
    )
    if failed_errors:
        by_reason: dict[str, list[str]] = {}
        for pin, reason in failed_errors:
            by_reason.setdefault(reason, []).append(pin)
        samples = "; ".join(
            f"{reason} (PINs: {', '.join(ps[:3])}{f' +{len(ps) - 3}' if len(ps) > 3 else ''})"
            for reason, ps in list(by_reason.items())[:3]
        )
        extra = f" (+{len(by_reason) - 3} more reason(s))" if len(by_reason) > 3 else ""
        print(f"⚠️ Failure reasons: {samples}{extra}")

    if not scanned_pins and not scraped_data:
        print("⚠️ No PINs scraped successfully.")
        raise SystemExit(1)

    local_json = REPO_ROOT / "data" / "blinkit_sync.json"
    local_json.parent.mkdir(parents=True, exist_ok=True)
    sync_payload = {
        "scanned_pins": scanned_pins,
        "pin_status": pin_status,
        "products": scraped_data,
    }
    local_json.write_text(json.dumps(sync_payload, indent=2), encoding="utf-8")
    print(f"\n📦 Saved {len(scraped_data)} product entries across {len(scanned_pins)} PINs to {local_json}.")

    if _should_use_local_db(settings):
        print("ℹ️ Instant per-PIN sync already completed against local DB.")
    elif SSH_KEY.exists():
        print(f"Transferring {local_json} to EC2 ({EC2_HOST}:{EC2_BLINKIT_DIR})...")
        remote_sync_path = f"{EC2_BLINKIT_DIR}/data/blinkit_sync.json"
        remote_tmp_path = f"{remote_sync_path}.tmp"
        subprocess.run(
            ["scp", "-o", "StrictHostKeyChecking=no", "-o", "ConnectTimeout=15", "-i", str(SSH_KEY), str(local_json), f"{EC2_HOST}:{shlex.quote(remote_tmp_path)}"],
            check=True,
            timeout=45,
        )
        print("✅ Transferred blinkit_sync.json.tmp to EC2.")

        # 2. Atomically move into place and run remote import
        remote_cmd = (
            f"cd {shlex.quote(EC2_BLINKIT_DIR)} && "
            f"mv -f {shlex.quote(remote_tmp_path)} {shlex.quote(remote_sync_path)} && "
            f"ENV_FILE=.env.blinkit PYTHONPATH=. .venv/bin/python scripts/import_blinkit_sync.py"
        )
        cmd = [
            "ssh", "-o", "StrictHostKeyChecking=no", "-o", "ConnectTimeout=15", "-i", str(SSH_KEY), EC2_HOST,
            remote_cmd,
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
        print(res.stdout)
        if res.stderr:
            print("Remote stderr:", res.stderr)
        if res.returncode != 0:
            raise SystemExit(res.returncode)
    else:
        print("ℹ️ SSH key not found on disk. Scraped data saved locally.")

if __name__ == "__main__":
    if "--loop" in sys.argv:
        async def loop_main():
            while True:
                try:
                    await main()
                except Exception as e:
                    print(f"Error in scrape cycle: {e}")
                print("Waiting 30 seconds before next scan cycle...")
                await asyncio.sleep(30)
        asyncio.run(loop_main())
    else:
        asyncio.run(main())
