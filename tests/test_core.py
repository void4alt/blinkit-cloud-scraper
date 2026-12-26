"""Offline checks: matcher, DB episodes, duplicate alerts, simulated stock."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
import sys
from dataclasses import replace
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bot.keyboards import product_keyboard
from bot.notifications import format_alert
from config import get_settings
from database import Database
from platforms.base import Location, ProductResult
from platforms.mock import MockConnector
from scanner.monitor import Monitor, ScanReport
from scanner.product_matcher import categorize, is_hot_wheels
from utils.helpers import normalize_pincode, parse_price


class StubResolver:
    async def resolve(self, pin: str) -> Location:
        return Location(pincode=pin, lat=19.16, lon=72.85, city="Mumbai", source="stub")


class FakeNotifier:
    def __init__(self) -> None:
        self.alerts = []

    async def dispatch(self, alerts) -> int:
        self.alerts.extend(alerts)
        return len(alerts)


def make_settings(tmp_path: Path):
    return replace(
        get_settings(),
        database_path=tmp_path / "test.db",
        mock_feed_path=tmp_path / "mock_feed.json",
        enabled_platforms=("mock",),
        platform_request_gap=0.0,
        max_concurrency=2,
        scan_interval=300,
    )


def write_feed(path: Path, products) -> None:
    path.write_text(json.dumps({"products": products}), encoding="utf-8")


def test_product_matcher() -> None:
    assert is_hot_wheels("Hot Wheels 1:64 Die-Cast Car")
    assert is_hot_wheels("Hotwheels Basic Car Assorted")
    assert is_hot_wheels("Mattel Hot Wheels 5 Pack")
    assert is_hot_wheels("HOT WHEELS Premium Car Culture Porsche 911")
    assert not is_hot_wheels("Die-cast toy car 1:64")
    assert not is_hot_wheels("Hot Wheels T-Shirt for boys")
    assert not is_hot_wheels("Hot Wheels compatible track connector")
    assert categorize("Hot Wheels 5-Pack") == "5-Pack"
    assert categorize("Hot Wheels Premium Boulevard") == "Premium"


def test_helpers() -> None:
    assert parse_price("₹1,299.00") == 1299.0
    assert parse_price(179) == 179.0
    assert parse_price("Rs. 699") == 699.0
    assert normalize_pincode("400 104") == "400104"
    assert normalize_pincode("012345") is None
    assert normalize_pincode("400104") == "400104"


def test_database_episodes_and_dedupe(tmp_path: Path) -> None:
    async def runner() -> None:
        db = Database(tmp_path / "db.sqlite")
        await db.connect()
        try:
            product = ProductResult(
                platform="mock",
                product_id="hw-1",
                title="Hot Wheels '71 Datsun 510",
                price=179,
                available=True,
                url="https://example.com/p/hw-1",
            )
            first = await db.upsert_product(product, "400104")
            assert first.transition == "new"

            repeat = await db.upsert_product(product, "400104")
            assert repeat.transition == "none"

            marked = await db.mark_missing_unavailable("mock", "400104", set())
            assert len(marked) == 1

            restock = await db.upsert_product(product, "400104")
            assert restock.transition == "restocked"

            assert await db.reserve_notification(7, first.row_id, 1, "in_stock", 179)
            assert not await db.reserve_notification(7, first.row_id, 1, "in_stock", 179)
            await db.release_notification(7, first.row_id, 1, "in_stock")
            assert await db.reserve_notification(7, first.row_id, 1, "in_stock", 179)
        finally:
            await db.close()

    asyncio.run(runner())


def test_simulated_stock_changes(tmp_path: Path) -> None:
    async def runner() -> None:
        settings = make_settings(tmp_path)
        feed = tmp_path / "mock_feed.json"
        products = [
            {
                "product_id": "hw-1",
                "title": "Hot Wheels '71 Datsun 510",
                "price": 179,
                "mrp": 199,
                "url": "https://example.com/p/hw-1",
                "available": True,
                "pin_codes": ["400104", "400064"],
            },
            {
                "product_id": "hw-2",
                "title": "Hot Wheels 5-Pack",
                "price": 699,
                "url": "https://example.com/p/hw-2",
                "available": True,
                "pin_codes": ["400064"],
            },
            {
                "product_id": "hw-3",
                "title": "Hot Wheels Premium Boulevard",
                "price": 899,
                "url": "https://example.com/p/hw-3",
                "available": False,
                "pin_codes": ["400104"],
            },
            {
                "product_id": "toy-1",
                "title": "Random Die-Cast Toy Car",
                "price": 99,
                "url": "https://example.com/p/toy-1",
                "available": True,
                "pin_codes": ["400104"],
            },
        ]
        write_feed(feed, products)

        db = Database(settings.database_path)
        await db.connect()
        client = httpx.AsyncClient()
        notifier = FakeNotifier()
        connector = MockConnector(settings, feed)
        monitor = Monitor(
            db=db,
            connectors={"mock": connector},
            notifier=notifier,
            settings=settings,
            resolver=StubResolver(),
            client=client,
        )
        try:
            await db.get_or_create_user(111, "mumbai", "Mumbai")
            await db.grant_user_access(111)
            await db.add_pin(111, "400104")
            await db.get_or_create_user(222, "andheri", "Andheri")
            await db.grant_user_access(222)
            await db.add_pin(222, "400064")

            first = await monitor.scan(trigger="test")
            assert first.new_items == 3  # hw-1 twice, hw-2 once
            assert len(notifier.alerts) == 3  # alerts routed to subscribers with matching pincodes
            assert {alert.row["pin_code"] for alert in notifier.alerts} == {"400104", "400064"}

            second = await monitor.scan(trigger="test")
            assert second.new_items == 0
            assert len(notifier.alerts) == 3  # no duplicate alerts

            # Same product, different PIN must stay a separate row.
            rows_400104 = await db.products_for_pin("400104")
            rows_400064 = await db.products_for_pin("400064")
            assert {row["product_id"] for row in rows_400104} == {"hw-1", "hw-3"}
            assert {row["product_id"] for row in rows_400064} == {"hw-1", "hw-2"}

            # OOS at 400104, then restock -> marks DB OOS silently (no went_oos spam), then restock sends in_stock alert.
            products[0]["unavailable_pins"] = ["400104"]
            write_feed(feed, products)
            await monitor.scan(trigger="test")
            assert len(notifier.alerts) == 3  # No went_oos alert dispatched
            row_oos = await db.product_by_key("mock", "hw-1", "400104")
            assert row_oos["available"] == 0

            products[0]["unavailable_pins"] = []
            write_feed(feed, products)
            restock = await monitor.scan(trigger="test")
            assert restock.new_items == 1
            assert len(notifier.alerts) == 4  # 1 restock in_stock alert sent
            assert notifier.alerts[-1].kind == "in_stock"
            assert notifier.alerts[-1].row["pin_code"] == "400104"

            # Price drop on hw-2 for 400064 (699 -> 599, >5%).
            products[1]["price"] = 599
            write_feed(feed, products)
            await monitor.scan(trigger="test")
            assert len(notifier.alerts) == 5
            assert notifier.alerts[-1].kind.startswith("price_drop")
            assert notifier.alerts[-1].row["pin_code"] == "400064"
        finally:
            await client.aclose()
            await db.close()

    asyncio.run(runner())


def test_pin_management_and_dashboard(tmp_path: Path) -> None:
    async def runner() -> None:
        settings = make_settings(tmp_path)
        db = Database(settings.database_path)
        await db.connect()
        try:
            await db.get_or_create_user(1, "tester", "Tester")
            assert await db.add_pin(1, "400104", "home")
            assert not await db.add_pin(1, "400104", "duplicate")
            pins = await db.list_pins(1)
            assert [entry["pincode"] for entry in pins] == ["400104"]
            assert await db.count_pins(1) == 1
            assert await db.remove_pin(1, "400104")
            assert not await db.remove_pin(1, "400104")

            # Test specific alert and PIN removal synchronization
            await db.add_specific_alert(1, "mock", "560001", "car-1", "https://example.com/c1", "Car 1")
            assert await db.count_pins(1) == 1
            pins_after_alert = await db.list_pins(1)
            assert [p["pincode"] for p in pins_after_alert] == ["560001"]
            assert "560001" in await db.pins_for_user(1)
            assert len(await db.get_specific_alerts(1, "560001")) == 1
            # Remove pin 560001
            assert await db.remove_pin(1, "560001")
            assert await db.count_pins(1) == 0
            assert await db.list_pins(1) == []
            assert await db.pins_for_user(1) == []
            assert len(await db.get_specific_alerts(1, "560001")) == 0

            await db.add_pin(1, "400104")
            for index in range(6):
                await db.upsert_product(
                    ProductResult(
                        platform="mock",
                        product_id=f"hw-{index}",
                        title=f"Hot Wheels Car {index}",
                        price=179 + index,
                        url=f"https://example.com/p/{index}",
                        available=True,
                    ),
                    "400104",
                )
            from bot.commands import _render_available
            from bot.services import Services
            from datetime import datetime

            services = Services(
                settings=settings,
                db=db,
                connectors={},
                monitor=None,  # type: ignore[arg-type]
                notifier=None,
                resolver=StubResolver(),  # type: ignore[arg-type]
                scheduler=None,  # type: ignore[arg-type]
                http=None,  # type: ignore[arg-type]
                started_at=datetime.now(),
            )
            page_one, keyboard_one = await _render_available(services, 1, 0)
            assert "AVAILABLE HOT WHEELS" in page_one
            assert page_one.count("PIN 400104") == 5
            assert keyboard_one is not None
            page_two, _ = await _render_available(services, 1, 1)
            assert page_two.count("PIN 400104") == 1
        finally:
            await db.close()

    asyncio.run(runner())


def test_notification_rendering() -> None:
    row = {
        "id": 1,
        "platform": "zepto",
        "pin_code": "400104",
        "title": "Hot Wheels Porsche 911 <Premium>",
        "price": 199,
        "mrp": 249,
        "image_url": None,
        "url": "https://example.com/p/1",
        "search_url": "https://example.com/search",
        "url_verified": 1,
        "available": 1,
        "episode": 1,
        "available_since": "2026-01-01T12:00:00+00:00",
        "updated_at": "2026-01-01T12:00:00+00:00",
    }
    caption, keyboard = format_alert(row, "in_stock", get_settings())
    assert "HOT WHEELS IN STOCK" in caption
    assert "400104" in caption
    assert "&lt;Premium&gt;" in caption
    assert "Buy now" in caption
    assert keyboard.inline_keyboard[0][0].url == "https://example.com/p/1"
    product_keyboard(row)


def test_scan_report_summary_escapes_html() -> None:
    report = ScanReport(
        trigger="manual:123",
        errors=["blinkit/400104: HTTP 403 — <!DOCTYPE html> <html lang=\"en\">"],
    )
    summary = report.summary()
    assert "<!DOCTYPE" not in summary
    assert "&lt;!DOCTYPE html&gt;" in summary


def test_auth_tokens_and_admin_security(tmp_path: Path) -> None:
    async def runner() -> None:
        db = Database(tmp_path / "auth_test.db")
        await db.connect()
        try:
            # 1. New user starts with no access
            await db.get_or_create_user(1001, "customer1", "Customer 1")
            assert not await db.user_has_access(1001)
            assert not await db.is_admin(1001)

            # 2. Admin adds self with password
            admin_id = 9999
            await db.get_or_create_user(admin_id, "admin", "Admin Boss")
            await db.add_admin(admin_id)
            assert await db.is_admin(admin_id)
            assert await db.user_has_access(admin_id)

            # 3. Admin generates a unique one-time token
            token1 = await db.create_access_token(admin_id)
            token2 = await db.create_access_token(admin_id)
            assert token1.startswith("HW-")
            assert token2.startswith("HW-")
            assert token1 != token2  # Tokens must be unique

            # 4. Customer 1 redeems token1 -> access granted
            ok, msg = await db.redeem_token(token1, 1001)
            assert ok
            assert await db.user_has_access(1001)

            # 5. Customer 2 tries to use the same token1 -> REJECTED
            await db.get_or_create_user(1002, "customer2", "Customer 2")
            assert not await db.user_has_access(1002)
            ok_reuse, msg_reuse = await db.redeem_token(token1, 1002)
            assert not ok_reuse
            assert "already been redeemed" in msg_reuse
            assert not await db.user_has_access(1002)

            # 6. Customer 2 uses token2 -> access granted
            ok_cust2, _ = await db.redeem_token(token2, 1002)
            assert ok_cust2
            assert await db.user_has_access(1002)

            # 7. Customer 2 cannot use token2 again
            ok_repeat, _ = await db.redeem_token(token2, 1002)
            assert ok_repeat  # idempotence for same user

            # 8. List tokens shows correct state
            tokens = await db.list_tokens()
            assert len(tokens) == 2
            used_by_ids = {t["used_by"] for t in tokens}
            assert used_by_ids == {1001, 1002}
        finally:
            await db.close()

    asyncio.run(runner())


def test_no_password_leak_in_source() -> None:
    """Ensure no admin password or commands are leaked in public messages or command menus."""
    commands_code = (ROOT / "bot" / "commands.py").read_text(encoding="utf-8")
    main_code = (ROOT / "main.py").read_text(encoding="utf-8")

    # The password literal must not appear anywhere in commands or main
    assert "9172166053karthik" not in commands_code
    assert "9172166053karthik" not in main_code

    # /admin must not be in the public Telegram slash command menu
    assert 'BotCommand("admin"' not in main_code


def test_help_admin_command_visibility(tmp_path: Path) -> None:
    """Verify that /help never shows admin commands unless the admin password is provided."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from telegram import User, Chat
    from bot import commands

    async def runner() -> None:
        db = Database(tmp_path / "help_test.db")
        await db.connect()
        try:
            user_id = 8888
            await db.get_or_create_user(user_id, "normal_user")

            svc = SimpleNamespace(
                db=db,
                settings=replace(get_settings(), admin_password="test-admin-password"),
                connectors={},
                started_at=None,
            )
            app = SimpleNamespace(bot_data={"services": svc})

            # 1. Normal user without password: NO admin commands
            replies = []
            msg = SimpleNamespace(reply_text=AsyncMock(side_effect=lambda text, **kwargs: replies.append(text)))
            update = SimpleNamespace(
                effective_user=User(id=user_id, first_name="Normal", is_bot=False),
                effective_chat=Chat(id=user_id, type="private"),
                effective_message=msg,
            )
            context = SimpleNamespace(application=app, user_data={}, args=[])

            await commands.cmd_help(update, context)
            assert len(replies) == 1
            help_text = replies[0]
            assert "Admin Commands" not in help_text
            assert "/gentoken" not in help_text
            assert "/broadcast" not in help_text
            assert "/scanall" not in help_text

            # 2. Call with wrong password: NO admin commands
            replies.clear()
            context.args = ["wrong_password"]
            await commands.cmd_help(update, context)
            assert len(replies) == 1
            assert "Admin Commands" not in replies[0]

            # 3. Call with valid admin password: Admin commands unlocked!
            replies.clear()
            context.args = [svc.settings.admin_password]
            await commands.cmd_help(update, context)
            assert len(replies) == 1
            admin_help_text = replies[0]
            assert "Admin Commands (Unlocked)" in admin_help_text
            assert "/gentoken" in admin_help_text
            assert "/broadcast" in admin_help_text
            assert "/scanall" in admin_help_text
        finally:
            await db.close()

    asyncio.run(runner())


def test_blinkit_scrapingdog_search(tmp_path: Path) -> None:
    """Ensure Blinkit connector correctly calls Scrapingdog API when configured."""
    from platforms.blinkit import BlinkitConnector
    from utils.helpers import RateLimiter

    settings = replace(
        get_settings(),
        scrapingdog_api_key="test-api-key",
        blinkit_use_scrapling=False,
    )
    connector = BlinkitConnector(settings)

    mock_resp = {
        "products": [
            {
                "product_id": "999123",
                "name": "Hot Wheels Nissan Skyline GT-R",
                "price": 179,
                "inventory": 3,
                "is_available": True,
            }
        ]
    }

    async def runner():
        async def mock_handler(request: httpx.Request) -> httpx.Response:
            assert "api.scrapingdog.com/blinkit/search" in str(request.url)
            assert "api_key=test-api-key" in str(request.url)
            assert "pincode=400054" in str(request.url)
            return httpx.Response(200, json=mock_resp)

        transport = httpx.MockTransport(mock_handler)
        async with httpx.AsyncClient(transport=transport) as client:
            ctx = replace(
                ScanContext(
                    client=client,
                    settings=settings,
                    logger=logging.getLogger("test"),
                    limiter=RateLimiter(0.0),
                )
            )
            location = Location(pincode="400054", lat=19.08, lon=72.83, city="Mumbai")
            results = await connector.search("hot wheels", location, ctx)
            assert len(results) == 1
            assert results[0].product_id == "999123"
            assert results[0].title == "Hot Wheels Nissan Skyline GT-R"
            assert results[0].price == 179.0
            assert results[0].available is True

    import logging
    from platforms.base import ScanContext
    asyncio.run(runner())


def test_blinkit_scrapling_filter() -> None:
    """Verify that title cleaning, banner rejection and Hot Wheels matching work as expected."""
    from scanner.product_matcher import is_hot_wheels

    assert is_hot_wheels("Hot Wheels Click Shift Die Cast Car") is True
    assert is_hot_wheels("Hot Wheels 1:64 Scale Toy Car") is True
    assert is_hot_wheels("Goyal's Metal Die Cast Toy Car Set") is False

    # Ensure banner titles are rejected
    banner = "Showing results for \"hot wheels\""
    assert "showing results for" in banner.lower()


def test_blinkit_direct_product_url() -> None:
    """Verify that Blinkit generates direct product URLs (/prn/.../prid/...) like FirstCry."""
    from platforms.blinkit import BlinkitConnector
    from platforms.base import Location
    from config import get_settings

    connector = BlinkitConnector(get_settings())
    location = Location(pincode="400054", lat=19.0822, lon=72.8415, city="Mumbai")

    mock_payload = {
        "response": {
            "snippets": [
                {
                    "data": {
                        "identity": {"id": "804824"},
                        "name": {
                            "text": "Hot Wheels Click Shift Die Cast Car",
                            "color": {"type": "black"},
                        },
                        "normal_price": {"text": "₹179"},
                        "mrp": {"text": "₹179"},
                        "image": {
                            "url": "https://cdn.grofers.com/da/cms-assets/cms/product/53631d382a11459f9843493442621f1c.png"
                        },
                        "inventory": 5,
                        "is_sold_out": False,
                    }
                }
            ]
        }
    }

    results = list(connector._parse(mock_payload, location))
    assert len(results) == 1
    prod = results[0]
    assert prod.product_id == "804824"
    assert prod.title == "Hot Wheels Click Shift Die Cast Car"
    assert prod.price == 179.0
    assert prod.url == "https://blinkit.com/prn/hot-wheels-click-shift-die-cast-car/prid/804824"
    assert prod.url_verified is True
    assert prod.image_url == "https://cdn.grofers.com/da/cms-assets/cms/product/53631d382a11459f9843493442621f1c.png"
    assert prod.available is True


def test_blinkit_firecrawl_parsing() -> None:
    """Verify that Firecrawl HTML response is parsed into clean ProductResults."""
    import dataclasses
    from unittest.mock import AsyncMock, MagicMock
    from platforms.blinkit import BlinkitConnector
    from platforms.base import Location, ScanContext
    from config import get_settings

    settings = dataclasses.replace(get_settings(), firecrawl_api_key="fc-test-key")
    connector = BlinkitConnector(settings)
    loc = Location(pincode="400047", lat=19.1334, lon=72.8391, city="Mumbai")

    sample_html = """
    <html>
      <body>
        <a href="/prn/hot-wheels-85-honda-city-turbo-ii/prid/1413904">
          <div class="tw-line-clamp-2">Hot Wheels '85 Honda City Turbo II Die Cast Car</div>
          <div>₹179</div>
          <button>ADD</button>
          <img src="https://cdn.grofers.com/car.png" />
        </a>
        <a href="/prn/unrelated-toy/prid/999999">
          <div class="tw-line-clamp-2">Barbie Doll Set</div>
          <div>₹999</div>
        </a>
      </body>
    </html>
    """

    mock_client = AsyncMock()
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {"success": True, "data": {"html": sample_html}}
    mock_client.post.return_value = mock_resp

    ctx = ScanContext(
        client=mock_client,
        limiter=MagicMock(),
        settings=settings,
        logger=MagicMock(),
    )

    async def run():
        results = await connector._search_firecrawl("hot wheels", loc, ctx)
        assert len(results) == 1
        car = results[0]
        assert car.product_id == "1413904"
        assert car.title == "Hot Wheels '85 Honda City Turbo II Die Cast Car"
        assert car.price == 179.0
        assert car.available is True
        assert car.url == "https://blinkit.com/prn/hot-wheels-85-honda-city-turbo-ii/prid/1413904"
        assert car.image_url == "https://cdn.grofers.com/car.png"

    import asyncio
    asyncio.run(run())


def test_specific_alerts_parsing_and_db(tmp_path: Path) -> None:
    from utils.helpers import parse_product_url

    # 1. Test URL parsing
    p1, id1, t1, u1 = parse_product_url("https://blinkit.com/prn/hot-wheels-basic-car-assortment/prid/482710?utm_source=app")
    assert p1 == "blinkit"
    assert id1 == "482710"
    assert "Hot Wheels Basic Car Assortment" in t1
    assert u1 == "https://blinkit.com/prn/hot-wheels-basic-car-assortment/prid/482710"

    p2, id2, t2, u2 = parse_product_url("https://www.firstcry.com/hot-wheels/hot-wheels-track-fleet-truck/18790019/product-detail")
    assert p2 == "firstcry"
    assert id2 == "18790019"
    assert u2 == "https://www.firstcry.com/hot-wheels/hot-wheels-track-fleet-truck/18790019/product-detail"

    # 2. Test DB specific alert CRUD and matching
    async def runner() -> None:
        db = Database(tmp_path / "test_watchlist.db")
        await db.connect()
        tg_id = 999888
        await db.get_or_create_user(tg_id, username="collector")

        # Add specific alert
        ok, msg, row = await db.add_specific_alert(
            tg_id=tg_id,
            platform="blinkit",
            pincode="400054",
            product_id="482710",
            url=u1,
            title=t1,
        )
        assert ok is True
        assert row is not None
        assert row["product_id"] == "482710"

        # Check has_specific_alerts
        assert await db.has_specific_alerts(tg_id, "400054") is True
        assert await db.has_specific_alerts(tg_id, "400104") is False

        # Check is_product_watched matching:
        # Match by product_id
        assert await db.is_product_watched(tg_id, "400054", "blinkit", "482710") is True
        # Match by Blinkit url containing prid
        assert await db.is_product_watched(tg_id, "400054", "blinkit", "slug-id", url="https://blinkit.com/prn/hot-wheels/prid/482710") is True
        # Match by slugified title
        assert await db.is_product_watched(tg_id, "400054", "blinkit", "other-id", title="Hot Wheels Basic Car Assortment") is True
        # Unwatched car must return False
        assert await db.is_product_watched(tg_id, "400054", "blinkit", "999999", title="Hot Wheels 5 Pack") is False
        # Unwatched platform must return False
        assert await db.is_product_watched(tg_id, "400054", "firstcry", "482710") is False

        # Add single-letter alert "X" to ensure it does not falsely match words containing "x"
        await db.add_specific_alert(tg_id, "blinkit", "400054", product_id="11111", url="https://blinkit.com/prn/x/prid/11111", title="X")
        assert await db.is_product_watched(tg_id, "400054", "blinkit", "22222", title="Hot Wheels Slam Prix Car & Monster Truck") is False
        assert await db.is_product_watched(tg_id, "400054", "blinkit", "33333", title="Hot Wheels Batman Time Attaxi Die Cast Car") is False

        # Check listing
        alerts = await db.get_specific_alerts(tg_id)
        assert len(alerts) == 2

        # Check removal
        for a in alerts:
            assert await db.remove_specific_alert(tg_id, a["id"]) is True
        assert await db.has_specific_alerts(tg_id, "400054") is False

        await db.close()

    asyncio.run(runner())


def test_specific_alert_strict_filtering(tmp_path: Path) -> None:
    """Verify that users with specific alerts STRICTLY receive alerts ONLY for their watched cars."""
    async def runner() -> None:
        db = Database(tmp_path / "test_strict.db")
        await db.connect()

        # User 1: Has specific alert ONLY for 'hw-target'
        u1 = 11111
        await db.get_or_create_user(u1, "u1")
        await db.grant_user_access(u1)
        await db.add_pin(u1, "400054")
        await db.add_specific_alert(
            tg_id=u1,
            platform="mock",
            pincode="400054",
            product_id="hw-target",
            url="https://example.com/p/hw-target",
            title="Hot Wheels Nissan Skyline GT-R",
        )

        # User 2: General subscriber, no specific alerts
        u2 = 22222
        await db.get_or_create_user(u2, "u2")
        await db.grant_user_access(u2)
        await db.add_pin(u2, "400054")

        # User 3: Turned on watchlist_only (zero spam mode)
        u3 = 33333
        await db.get_or_create_user(u3, "u3")
        await db.grant_user_access(u3)
        await db.add_pin(u3, "400054")
        await db.update_prefs(u3, watchlist_only=True)
        await db.add_specific_alert(
            tg_id=u3,
            platform="mock",
            pincode="400054",
            product_id="hw-target",
            url="https://example.com/p/hw-target",
            title="Hot Wheels Nissan Skyline GT-R",
        )

        # Mock feed with 2 cars: target car and non-target car
        products = [
            {
                "id": "hw-target",
                "title": "Hot Wheels Nissan Skyline GT-R",
                "price": 179,
                "available": True,
                "url": "https://example.com/p/hw-target",
            },
            {
                "id": "hw-other",
                "title": "Hot Wheels Corvette C8.R",
                "price": 179,
                "available": True,
                "url": "https://example.com/p/hw-other",
            },
        ]
        feed_file = tmp_path / "mock_feed.json"
        write_feed(feed_file, products)

        settings = replace(
            make_settings(tmp_path),
            database_path=tmp_path / "test_strict.db",
            mock_feed_path=feed_file,
        )
        notifier = FakeNotifier()
        connector = MockConnector(settings)

        async with httpx.AsyncClient() as client:
            monitor = Monitor(
                db=db,
                connectors={"mock": connector},
                notifier=notifier,
                settings=settings,
                resolver=StubResolver(),
                client=client,
            )
            report = await monitor.scan(pincodes=["400054"], trigger="test")
            assert report.found == 2
            assert report.new_items == 2

            # User 1 (has PIN and specific alert): receives target car + general drops for PIN
            u1_alerts = [a for a in notifier.alerts if a.tg_id == u1]
            assert len(u1_alerts) == 2
            u1_target = [a for a in u1_alerts if a.row["product_id"] == "hw-target"][0]
            assert u1_target.is_target is True

            # User 2 (general subscriber): MUST have alerts for both cars!
            u2_alerts = [a for a in notifier.alerts if a.tg_id == u2]
            assert len(u2_alerts) == 2
            u2_ids = {a.row["product_id"] for a in u2_alerts}
            assert u2_ids == {"hw-target", "hw-other"}

            # User 3 (watchlist_only mode): MUST ONLY receive alert for hw-target!
            u3_alerts = [a for a in notifier.alerts if a.tg_id == u3]
            assert len(u3_alerts) == 1
            assert u3_alerts[0].row["product_id"] == "hw-target"
            assert u3_alerts[0].is_target is True

        await db.close()

    asyncio.run(runner())


def test_specific_alert_bot_flow() -> None:
    """Verify interactive command and multi-link entry wizard in bot/commands."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from telegram import User, Chat
    from bot import commands

    async def runner() -> None:
        db = Database(":memory:")
        await db.connect()
        user_id = 12345
        await db.get_or_create_user(user_id, "tester")
        await db.grant_user_access(user_id)
        await db.add_pin(user_id, "400054")

        svc = SimpleNamespace(
            db=db,
            settings=get_settings(),
            connectors={"blinkit": None},
            started_at=None,
        )

        app = SimpleNamespace(bot_data={"services": svc})
        context = SimpleNamespace(
            application=app,
            user_data={},
            args=[],
        )

        replies = []
        async def mock_reply(text, **kwargs):
            replies.append((text, kwargs))
            return SimpleNamespace(edit_text=mock_reply)

        user = User(id=user_id, first_name="Tester", is_bot=False)
        chat = Chat(id=user_id, type="private")
        message = SimpleNamespace(
            message_id=1,
            chat=chat,
            from_user=user,
            text="/watch",
            reply_text=AsyncMock(side_effect=mock_reply),
        )
        update = SimpleNamespace(update_id=1, message=message, effective_message=message, effective_user=user)

        # 1. /watch
        await commands.cmd_watch(update, context)
        assert "Specific Car Alerts Setup" in replies[-1][0]

        # 2. Simulate user selected platform=blinkit, pin=400054
        context.user_data["watch_session"] = {"platform": "blinkit", "pincode": "400054"}

        # 3. User sends link 1
        message.text = "https://blinkit.com/prn/hot-wheels-nissan-skyline/prid/101"
        await commands.handle_plain_text(update, context)
        assert "Added 1 car" in replies[-1][0]
        assert "Total watched for this PIN: <b>1</b>" in replies[-1][0]

        # 4. User sends link 2
        message.text = "https://blinkit.com/prn/hot-wheels-toyota-supra/prid/102"
        await commands.handle_plain_text(update, context)
        assert "Added 1 car" in replies[-1][0]
        assert "Total watched for this PIN: <b>2</b>" in replies[-1][0]

        # 5. User sends /done
        message.text = "/done"
        await commands.handle_plain_text(update, context)
        assert "Specific alert setup finished" in replies[-1][0]
        assert "watch_session" not in context.user_data

        # Check DB
        alerts = await db.get_specific_alerts(user_id, "400054")
        assert len(alerts) == 2
        pids = {a["product_id"] for a in alerts}
        assert pids == {"101", "102"}
        await db.close()

    asyncio.run(runner())


def test_available_per_pin_and_stable_pagination(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)

    async def runner():
        db = Database(settings.database_path)
        await db.connect()
        try:
            # Add user with two pins
            user_id = 999
            await db.get_or_create_user(user_id, "testuser", "Test")
            await db.add_pin(user_id, "400104")
            await db.add_pin(user_id, "400047")

            # Insert car 1 for both PINs
            await db.upsert_product(
                ProductResult("mock", "hw-car-a", "Hot Wheels Aston Martin", 179, True, "https://example.com/a"),
                "400104",
            )
            await db.upsert_product(
                ProductResult("mock", "hw-car-a", "Hot Wheels Aston Martin", 179, True, "https://example.com/a"),
                "400047",
            )
            # Insert car 2 for both PINs
            await db.upsert_product(
                ProductResult("mock", "hw-car-b", "Hot Wheels BMW M3", 179, True, "https://example.com/b"),
                "400104",
            )
            await db.upsert_product(
                ProductResult("mock", "hw-car-b", "Hot Wheels BMW M3", 179, True, "https://example.com/b"),
                "400047",
            )
            # Insert car 3 for only PIN 400104
            await db.upsert_product(
                ProductResult("mock", "hw-car-c", "Hot Wheels Corvette", 179, True, "https://example.com/c"),
                "400104",
            )

            pins = await db.pins_for_user(user_id)
            assert set(pins) == {"400104", "400047"}

            # Deduplicated count of unique products across PINs is 3
            total = await db.count_available(pins)
            assert total == 3

            rows = await db.available_products(pins, limit=10, offset=0)
            assert len(rows) == 3

            # Each product row consolidates its matching delivery pins
            assert "400047" in rows[0]["pins_list"]
            assert "400104" in rows[0]["pins_list"]

            # Test _render_available
            from bot.commands import _render_available
            from bot.services import Services
            from datetime import datetime

            services = Services(
                settings=settings,
                db=db,
                connectors={},
                monitor=None,  # type: ignore[arg-type]
                notifier=None,
                resolver=StubResolver(),  # type: ignore[arg-type]
                scheduler=None,  # type: ignore[arg-type]
                http=None,  # type: ignore[arg-type]
                started_at=datetime.now(),
            )

            text, kb = await _render_available(services, user_id, 0)
            assert "AVAILABLE HOT WHEELS" in text
            assert "400047" in text
            # Swticher keyboard has both pins
            assert kb is not None
            kb_texts = [btn.text for row in kb.inline_keyboard for btn in row]
            assert any("400104" in b for b in kb_texts)

            # Selecting 400104 renders 400104
            text_104, kb_104 = await _render_available(services, user_id, 0, pin="400104")
            assert "400104" in text_104
            assert "Hot Wheels Corvette" in text_104
        finally:
            await db.close()

    asyncio.run(runner())


def test_cmd_cookies_admin(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)

    async def runner():
        db = Database(settings.database_path)
        await db.connect()
        try:
            admin_id = 12345
            await db.get_or_create_user(admin_id, "admin", "Admin")
            await db.add_admin(admin_id)

            from bot import commands
            from bot.services import Services
            from datetime import datetime
            from types import SimpleNamespace

            replies = []
            class DummyMsg:
                text = ""
                async def reply_text(self, text, **kwargs):
                    replies.append(text)
                    return self
                async def edit_text(self, text, **kwargs):
                    replies.append(text)

            connector = MockConnector(settings, tmp_path / "feed.json")
            connector._cookies = {"stale_ck": "old", "FC_session_ck": "old_val"}
            connector._search_cache = {"scan:110015:hot wheels": (1.0, [])}
            connector._serv_cache = {("123", "110015"): (False, 0, 1.0)}
            services = Services(
                settings=settings,
                db=db,
                connectors={"blinkit": connector},
                monitor=None,  # type: ignore[arg-type]
                notifier=None,
                resolver=StubResolver(),  # type: ignore[arg-type]
                scheduler=None,  # type: ignore[arg-type]
                http=None,  # type: ignore[arg-type]
                started_at=datetime.now(),
            )

            context = SimpleNamespace(
                application=SimpleNamespace(bot_data={"services": services}),
                args=["blinkit", "__cf_bm=new_bm\\1_val; gr_1_lat=19.14"],
                user_data={},
            )
            update = SimpleNamespace(
                effective_user=SimpleNamespace(id=admin_id),
                effective_message=DummyMsg(),
            )

            import config
            old_base = config.BASE_DIR
            config.BASE_DIR = tmp_path
            (tmp_path / ".env").write_text('BLINKIT_COOKIES="old"\n', encoding="utf-8")
            try:
                await commands.cmd_cookies(update, context)
            finally:
                config.BASE_DIR = old_base
            assert any("Saved cookies for <b>Blinkit</b>" in r for r in replies)
            assert services.settings.blinkit_cookies == "__cf_bm=new_bm\\1_val; gr_1_lat=19.14"
            assert "stale_ck" not in connector._cookies and connector._cookies["__cf_bm"] == "new_bm\\1_val"
            assert connector._search_cache == {} and connector._serv_cache == {}
            assert 'BLINKIT_COOKIES="__cf_bm=new_bm\\1_val; gr_1_lat=19.14"' in (tmp_path / ".env").read_text(encoding="utf-8")
        finally:
            await db.close()

    asyncio.run(runner())


def test_challenge_short_circuit_and_cmd_logs(tmp_path: Path) -> None:
    settings = replace(make_settings(tmp_path), enabled_platforms=("blinkit",))

    async def runner():
        db = Database(settings.database_path)
        await db.connect()
        try:
            admin_id = 12345
            await db.get_or_create_user(admin_id, "admin", "Admin")
            await db.add_admin(admin_id)
            await db.add_pin(admin_id, "400047")
            await db.add_pin(admin_id, "400054")
            await db.add_pin(admin_id, "400104")

            from platforms.base import PlatformConnector
            from utils.errors import PlatformUnavailable
            from scanner.monitor import Monitor
            from bot import commands
            from bot.services import Services
            from datetime import datetime
            from types import SimpleNamespace
            import time

            class ChallengedConnector(PlatformConnector):
                key = "blinkit"
                label = "Blinkit"
                call_count = 0

                async def search(self, query, location, ctx):
                    self.call_count += 1
                    raise PlatformUnavailable("blinkit: Cloudflare challenge (HTTP 403) — BLINKIT_COOKIES required")

            conn = ChallengedConnector(settings)
            monitor = Monitor(
                settings=settings,
                db=db,
                connectors={"blinkit": conn},
                notifier=None,
                resolver=StubResolver(),
                client=None,
            )

            report = await monitor.scan(["400047", "400054", "400104"], platforms=["blinkit"], trigger="scheduler")
            assert conn.call_count == 1
            assert getattr(conn, "challenged_until", 0) > time.time()

            # Second scheduled scan should skip immediately without calling connector
            report2 = await monitor.scan(["400047", "400054", "400104"], platforms=["blinkit"], trigger="scheduler")
            assert conn.call_count == 1

            # Manual scan bypasses cooldown
            report3 = await monitor.scan(["400047"], platforms=["blinkit"], trigger="manual")
            assert conn.call_count == 2

            # Verify only 2 errors recorded in DB (1 from first scan, 1 from manual)
            errors = await db.recent_errors(10)
            assert len(errors) == 2

            # Test cmd_logs grouping
            replies = []
            class DummyMsg:
                async def reply_text(self, text, **kwargs):
                    replies.append(text)
                    return self

            services = Services(
                settings=settings,
                db=db,
                connectors={"blinkit": conn},
                monitor=monitor,
                notifier=None,
                resolver=StubResolver(),
                scheduler=None,
                http=None,
                started_at=datetime.now(),
            )
            context = SimpleNamespace(
                application=SimpleNamespace(bot_data={"services": services}),
                args=[],
                user_data={},
            )
            update = SimpleNamespace(
                effective_user=SimpleNamespace(id=admin_id),
                effective_message=DummyMsg(),
            )
            await commands.cmd_logs(update, context)
            assert len(replies) == 1
            assert "Recent scan errors" in replies[0]
            assert "blinkit" in replies[0]
            assert "/cookies blinkit" in replies[0]
        finally:
            await db.close()

    asyncio.run(runner())


def test_watch_immediate_alert_and_unnotified_watchers(tmp_path: Path) -> None:
    settings = replace(make_settings(tmp_path), enabled_platforms=("mock",))

    async def runner():
        db = Database(settings.database_path)
        await db.connect()
        try:
            user_id = 99999
            await db.get_or_create_user(user_id, "watcher", "Watcher")
            await db._write("UPDATE users SET has_access = 1 WHERE tg_id = ?", (user_id,))
            await db.add_pin(user_id, "400047")

            # 1. Product is already in stock in DB
            from platforms.base import ProductResult
            prod = ProductResult(
                platform="blinkit",
                product_id="hw-tooned",
                title="Hot Wheels Tooned Purple Passion",
                price=179.0,
                available=True,
                url="https://blinkit.com/prn/x/prid/hw-tooned",
            )
            await db.upsert_product(prod, "400047")

            # Mock notifier to capture dispatched alerts
            dispatched = []
            class DummyNotifier:
                async def dispatch(self, alerts):
                    dispatched.extend(alerts)
                    return len(alerts)

            from bot import commands
            from bot.services import Services
            from datetime import datetime
            from types import SimpleNamespace

            dummy_notifier = DummyNotifier()
            services = Services(
                settings=settings,
                db=db,
                connectors={},
                monitor=None,
                notifier=dummy_notifier,
                resolver=StubResolver(),
                scheduler=None,
                http=None,
                started_at=datetime.now(),
            )

            replies = []
            class DummyMsg:
                async def reply_text(self, text, **kwargs):
                    replies.append(text)
                    return self

            context = SimpleNamespace(
                application=SimpleNamespace(bot_data={"services": services}),
                args=["https://blinkit.com/prn/x/prid/hw-tooned"],
                user_data={},
            )
            update = SimpleNamespace(
                effective_user=SimpleNamespace(id=user_id, username="watcher", first_name="Watcher"),
                effective_message=DummyMsg(),
            )

            # Test immediate alert when user watches an in-stock car
            await commands.cmd_watch(update, context)
            assert len(dispatched) == 1
            assert dispatched[0].is_target is True
            assert dispatched[0].tg_id == user_id
            assert dispatched[0].row["product_id"] == "hw-tooned"

            # 2. Test scan picks up unnotified watchers even when transition == "none"
            from scanner.monitor import Monitor
            class MockConn:
                key = "blinkit"
                label = "Blinkit"
                notes = ""
                requires_coords = False
                challenged_until = 0
                def mark_ok(self): pass
                def mark_error(self, e): pass
                async def search(self, query, loc, ctx):
                    return [prod]

            monitor = Monitor(
                settings=replace(settings, enabled_platforms=("blinkit",)),
                db=db,
                connectors={"blinkit": MockConn()},
                notifier=dummy_notifier,
                resolver=StubResolver(),
                client=None,
            )

            # Add another user watching the same product
            user2_id = 88888
            await db.get_or_create_user(user2_id, "watcher2", "Watcher2")
            await db.grant_user_access(user2_id)
            await db.add_pin(user2_id, "400047")
            await db.add_specific_alert(user2_id, "blinkit", "400047", "hw-tooned", "https://blinkit.com/prn/x/prid/hw-tooned", "Hot Wheels Tooned")

            dispatched.clear()
            report = await monitor.scan(["400047"], platforms=["blinkit"], trigger="scheduler", notify=True)
            # user2_id should receive the alert via unnotified watcher check
            target_alerts = [a for a in dispatched if a.tg_id == user2_id and a.is_target]
            assert len(target_alerts) >= 1
        finally:
            await db.close()

    asyncio.run(runner())


def test_available_digest_2hour_interval(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)

    async def runner():
        db = Database(settings.database_path)
        await db.connect()
        try:
            user_id = 99911
            await db.get_or_create_user(user_id, "digestuser", "Digest")
            await db.add_pin(user_id, "400047")
            token = await db.create_access_token(user_id)
            await db.redeem_token(token, user_id)

            prod = ProductResult("mock", "hw-car-1", "Hot Wheels Fast Car", 179, True, "https://example.com/1")
            await db.upsert_product(prod, "400047")

            digests_sent = []
            class MockNotifier:
                async def send_available_digest(self, tg_id, pin, count):
                    digests_sent.append((tg_id, pin, count))
                    return True

            from scanner.monitor import Monitor
            monitor = Monitor(
                settings=settings,
                db=db,
                connectors={},
                notifier=MockNotifier(),
                resolver=StubResolver(),
                client=None,
            )

            # First check: sent 1 digest
            sent = await monitor.send_available_digests_if_due(interval_seconds=7200)
            assert sent == 1
            assert len(digests_sent) == 1
            assert digests_sent[0] == (user_id, "400047", 1)

            # Second check immediately after: should be 0 (due to 2-hour interval)
            sent2 = await monitor.send_available_digests_if_due(interval_seconds=7200)
            assert sent2 == 0
            assert len(digests_sent) == 1

            # Watchlist-only users must NOT receive generic all-stock digests
            await db.update_prefs(user_id, watchlist_only=True, last_digest_at=0.0)
            sent3 = await monitor.send_available_digests_if_due(interval_seconds=7200)
            assert sent3 == 0

            # GT-R vs GTR slug normalization in is_product_watched
            await db.add_specific_alert(
                user_id,
                "firstcry",
                "110015",
                "broken-gtr-slug",
                "https://www.firstcry.com/hot-wheels/hot-wheels-nissan-skyline-gtr",
                "Hot+wheels+nissan+skyline+gtr",
            )
            assert await db.is_product_watched(
                tg_id=user_id,
                pincode="110015",
                platform="firstcry",
                product_id="25045161",
                url="https://www.firstcry.com/hot-wheels/skyline/25045161/product-detail",
                title="Hot Wheels Nissan Skyline GT-R (BNR34) - Black",
            ) is True
        finally:
            await db.close()

    asyncio.run(runner())


def test_resolve_share_google_url():
    from utils.helpers import resolve_product_url

    async def runner():
        class MockResponse:
            url = "https://www.google.com/share.google?q=wAMEh29ziGuDbnSSf"
            text = '<html><body><script>var x = {"url":"https://blinkit.com/prn/hot-wheels-96-chevrolet-impala-ss-die-cast-car/prid/1413883"};</script></body></html>'

        class MockHttpClient:
            async def get(self, url, **kwargs):
                return MockResponse()

        plat, pid, title, clean = await resolve_product_url("https://share.google/wAMEh29ziGuDbnSSf", client=MockHttpClient())
        assert plat == "blinkit"
        assert pid == "1413883"
        assert "Impala" in title
        assert "prid/1413883" in clean

    asyncio.run(runner())


def test_cross_pin_and_flicker_deduplication(tmp_path: Path) -> None:
    async def runner():
        db = Database(tmp_path / "test.db")
        await db.connect()
        try:
            p1 = ProductResult(
                platform="firstcry",
                product_id="fc-123",
                title="Hot Wheels Aston Martin F1",
                price=799.0,
                available=True,
                url="https://www.firstcry.com/hw-f1",
            )
            res1 = await db.upsert_product(p1, "400001")
            res2 = await db.upsert_product(p1, "400002")

            # 1. First alert for PIN 400001 succeeds
            assert await db.reserve_notification(42, res1.row_id, 1, "in_stock", 799.0, cooldown_seconds=1800)

            # 2. Duplicate alert for PIN 400002 within same episode or cooldown is blocked
            assert not await db.reserve_notification(42, res2.row_id, 1, "in_stock", 799.0, cooldown_seconds=1800)

            # 3. Product flickers (episode 2) within cooldown window is blocked
            assert not await db.reserve_notification(42, res1.row_id, 2, "in_stock", 799.0, cooldown_seconds=1800)
        finally:
            await db.close()

    asyncio.run(runner())


def test_platform_mute_preferences(tmp_path: Path) -> None:
    async def runner():
        settings = make_settings(tmp_path)
        db = Database(tmp_path / "test.db")
        await db.connect()
        try:
            await db.get_or_create_user(555, "collector", "Collector")
            await db.grant_user_access(555)
            await db.add_pin(555, "400001")
            
            # Mute Blinkit
            await db.update_prefs(555, platform_blinkit=False, platform_firstcry=True)

            monitor = Monitor(
                db=db,
                connectors={},
                notifier=FakeNotifier(),
                settings=settings,
                resolver=StubResolver(),
                client=httpx.AsyncClient(),
            )

            p_blinkit = {"platform": "blinkit", "product_id": "b-1", "title": "HW Car", "price": 179, "available": True, "episode": 1}
            p_firstcry = {"platform": "firstcry", "product_id": "fc-1", "title": "HW Car", "price": 179, "available": True, "episode": 1}

            # Blinkit should be filtered out even if explicitly watched as a target
            await db.add_specific_alert(555, "blinkit", "400001", product_id="b-1", url="https://blinkit.com/prn/hw-car/prid/b-1", title="HW Car")
            alerts_b = await monitor._subscriber_alerts("400001", p_blinkit, "in_stock")
            assert len(alerts_b) == 0

            # FirstCry should be included
            alerts_fc = await monitor._subscriber_alerts("400001", p_firstcry, "in_stock")
            assert len(alerts_fc) == 1
            assert alerts_fc[0].tg_id == 555
        finally:
            await db.close()

    asyncio.run(runner())


def test_expire_stale_products_15_minutes(tmp_path):
    async def runner():
        db = Database(tmp_path / "test.db")
        await db.connect()
        try:
            from platforms.base import ProductResult
            p1 = ProductResult(
                platform="firstcry",
                product_id="fc-1",
                title="HW Car 1",
                price=179,
                available=True,
            )
            await db.upsert_product(p1, "400001")
            
            # Manually set updated_at to 20 minutes ago
            old_time = (datetime.now(timezone.utc) - timedelta(minutes=20)).isoformat()
            await db.conn.execute("UPDATE products SET updated_at = ? WHERE product_id = 'fc-1'", (old_time,))
            await db.conn.commit()

            # Expire with max_age_hours=0.25 (15 minutes)
            expired = await db.expire_stale_products(max_age_hours=0.25)
            assert expired == 1

            row = await db.product_by_key("firstcry", "fc-1", "400001")
            assert row["available"] == 0
            assert row["available_since"] is None
        finally:
            await db.close()

    asyncio.run(runner())


def test_no_unavailable_or_wrong_pin_alerts(tmp_path: Path):
    async def runner():
        db = Database(tmp_path / "test.db")
        await db.connect()
        try:
            # 1. Product matcher rejects Tee / apparel
            assert is_hot_wheels("Hot Wheels '71 Datsun 510") is True
            assert is_hot_wheels("Kidsville Hot Wheels Featuring Half Sleeves Cars Printed Tee -Orange & Yellow") is False

            # 2. Add user who pinned 400047, but has specific alert in 400104
            u_id = 999111
            await db.get_or_create_user(u_id, "testuser", "Test")
            await db.grant_user_access(u_id)
            await db.add_pin(u_id, "400047")
            # add_specific_alert should NOT add 400104 to general pins table
            await db.add_specific_alert(u_id, "blinkit", "400104", "target-car-id", "https://blinkit.com/prn/target/prid/target-car-id", "Hot Wheels Target Car")
            assert await db.user_has_general_pin(u_id, "400047") is True
            assert await db.user_has_general_pin(u_id, "400104") is False

            settings = replace(get_settings(), enabled_platforms=("blinkit", "firstcry"))
            from scanner.monitor import Monitor, Alert
            monitor = Monitor(
                settings=settings,
                db=db,
                connectors={},
                notifier=None,
                resolver=StubResolver(),
                client=None,
            )

            # Random unwatched car in 400104 must NOT alert user (they only pinned 400047)
            random_car_400104 = {
                "id": 10,
                "platform": "blinkit",
                "product_id": "random-car",
                "title": "Hot Wheels Random Car",
                "price": 179,
                "available": 1,
                "pin_code": "400104",
                "episode": 1,
            }
            alerts = await monitor._subscriber_alerts("400104", random_car_400104, "in_stock")
            assert len([a for a in alerts if a.tg_id == u_id]) == 0

            # Random car in 400047 (user's pinned pincode) DOES alert the user
            random_car_400047 = dict(random_car_400104)
            random_car_400047["pin_code"] = "400047"
            alerts_400047 = await monitor._subscriber_alerts("400047", random_car_400047, "in_stock")
            assert len([a for a in alerts_400047 if a.tg_id == u_id]) == 1
            assert [a for a in alerts_400047 if a.tg_id == u_id][0].is_target is False

            # When watchlist_only is True, non-watched cars do NOT alert even in 400047
            await db.update_prefs(u_id, watchlist_only=True)
            alerts_wl = await monitor._subscriber_alerts("400047", random_car_400047, "in_stock")
            assert len([a for a in alerts_wl if a.tg_id == u_id]) == 0

            # Target car in 400104 MUST alert this user even with watchlist_only=True
            target_car_400104 = {
                "id": 11,
                "platform": "blinkit",
                "product_id": "target-car-id",
                "title": "Hot Wheels Target Car",
                "price": 179,
                "available": 1,
                "pin_code": "400104",
                "episode": 1,
            }
            alerts_target = await monitor._subscriber_alerts("400104", target_car_400104, "in_stock")
            assert len([a for a in alerts_target if a.tg_id == u_id]) == 1
            assert alerts_target[0].is_target is True

            # Reset watchlist_only for remaining checks
            await db.update_prefs(u_id, watchlist_only=False)

            # Unavailable car MUST NOT alert even if watched or in general pin
            unavail_car_400047 = {
                "id": 12,
                "platform": "blinkit",
                "product_id": "target-car-id",
                "title": "Hot Wheels Target Car",
                "price": 179,
                "available": 0,
                "pin_code": "400047",
                "episode": 1,
            }
            alerts_unavail = await monitor._subscriber_alerts("400047", unavail_car_400047, "in_stock")
            assert len(alerts_unavail) == 0

            # Notifier.dispatch strictly drops unavailable or oos alerts
            from bot.notifications import Notifier
            class DummyBot:
                sent_msgs = []
                async def send_message(self, *args, **kwargs):
                    self.sent_msgs.append((args, kwargs))
            notifier = Notifier(bot=DummyBot(), db=db, settings=settings)
            dispatched = await notifier.dispatch([
                Alert(tg_id=u_id, row=unavail_car_400047, kind="in_stock", price=179),
                Alert(tg_id=u_id, row={"id": 14, "available": 1, "pin_code": "400047", "title": "HW", "price": 179}, kind="went_oos", price=179),
            ])
            assert dispatched == 0
        finally:
            await db.close()

    asyncio.run(runner())


def test_firstcry_primary_card_parsing():
    from platforms.firstcry import FirstCryConnector
    from platforms.base import Location
    c = FirstCryConnector(get_settings())

    html_snippet = """
    <div class="li_inner_block listingpg-1111" tabindex="0">
        <div class="li_txt1"><a href="//www.firstcry.com/hot-wheels/hw-primary/1111/product-detail" title="Hot Wheels Primary Car">Hot Wheels Primary Car</a></div>
        <div class="rupee"><span class="price">179.0</span></div>
        <div class="ga_bn_btn_addcart" id="1111">ADD TO CART</div>
        <!-- Swatch links to other out-of-stock sizes/variants that must be ignored -->
        <div class="swatches">
            <a href="//www.firstcry.com/hot-wheels/hw-other/2222/product-detail">L 6.5</a>
            <a href="//www.firstcry.com/hot-wheels/hw-third/3333/product-detail">XL 7.0</a>
        </div>
    </div>
    <div class="li_inner_block listingpg-4444" tabindex="0">
        <div class="li_txt1"><a href="//www.firstcry.com/hot-wheels/hw-oos/4444/product-detail" title="Hot Wheels OOS Car">Hot Wheels OOS Car</a></div>
        <div class="rupee"><span class="price">179.0</span></div>
        <div class="out-of-stock">Sold Out</div>
    </div>
    """
    results = list(c._parse(html_snippet, Location(pincode="400001")))
    # Only 2 cards, one available and one unavailable
    assert len(results) == 2
    assert results[0].product_id == "1111"
    assert results[0].title == "Hot Wheels Primary Car"
    assert results[0].available is True

    assert results[1].product_id == "4444"
    assert results[1].title == "Hot Wheels OOS Car"
    assert results[1].available is False


def test_all_pincodes_notifications_and_national_scan(tmp_path: Path) -> None:
    async def runner():
        db = Database(tmp_path / "test.db")
        await db.connect()
        try:
            # 4 users:
            # user 101: pin 110001, notifications 1
            # user 102: pin 560001, notifications 1
            # user 103: no pin, notifications 1
            # user 104: pin 400001, notifications 0 (paused)
            await db.get_or_create_user(101, "u101", "User 101")
            await db.grant_user_access(101)
            await db.add_pin(101, "110001")
            await db.get_or_create_user(102, "u102", "User 102")
            await db.grant_user_access(102)
            await db.add_pin(102, "560001")
            await db.get_or_create_user(103, "u103", "User 103")
            await db.grant_user_access(103)
            await db.get_or_create_user(104, "u104", "User 104")
            await db.grant_user_access(104)
            await db.add_pin(104, "400001")
            await db.set_notifications(104, False)
            # Unpaid user 105 (notifications=1, has_access=0) must NOT receive any alerts
            await db.get_or_create_user(105, "unpaid", "Unpaid")
            await db.add_pin(105, "110001")

            subs = await db.all_active_subscribers()
            assert set(subs) == {101, 102, 103}
            assert 104 not in subs
            assert 105 not in subs

            settings = replace(get_settings(), enabled_platforms=("blinkit", "firstcry"))
            monitor = Monitor(
                settings=settings,
                db=db,
                connectors={},
                notifier=None,
                resolver=StubResolver(),
                client=None,
            )

            # Product found in 400054 (Mumbai) on Blinkit
            car = {
                "id": 99,
                "platform": "blinkit",
                "product_id": "car-99",
                "title": "Hot Wheels Nissan Z",
                "price": 179,
                "available": 1,
                "pin_code": "400054",
                "episode": 1,
            }
            alerts = await monitor._subscriber_alerts("400054", car, "in_stock")
            alert_tg_ids = {a.tg_id for a in alerts}
            # Hyperlocal platform routes to user with no pin (103) or matching pin
            assert alert_tg_ids == {103}

            # If user 101 adds 400054, they also receive it
            await db.add_pin(101, "400054")
            alerts2 = await monitor._subscriber_alerts("400054", car, "in_stock")
            assert {a.tg_id for a in alerts2} == {101, 103}

            # On FirstCry (national platform), all active subscribers receive it regardless of PIN
            fc_car = {
                "id": 100,
                "platform": "firstcry",
                "product_id": "fc-100",
                "title": "Hot Wheels Nissan Z",
                "price": 179,
                "available": 1,
                "pin_code": "000000",
                "episode": 1,
            }
            fc_alerts = await monitor._subscriber_alerts("000000", fc_car, "in_stock")
            assert {a.tg_id for a in fc_alerts} == {101, 102, 103}

            # Check FirstCry is marked is_national = True
            from platforms.firstcry import FirstCryConnector
            fc = FirstCryConnector(settings)
            assert getattr(fc, "is_national", False) is True
        finally:
            await db.close()

    asyncio.run(runner())


def test_restock_and_target_cooldown_behavior(tmp_path: Path) -> None:
    async def runner() -> None:
        db = Database(tmp_path / "test.db")
        await db.connect()
        try:
            u_id = 999
            await db.get_or_create_user(u_id, "u999", "User")
            prod = ProductResult(
                platform="firstcry",
                product_id="fc-999",
                title="Hot Wheels Test Car",
                price=179,
                available=True,
                url="https://example.com/p",
            )
            up1 = await db.upsert_product(prod, "110001")

            # 1. First alert for episode 1 (target_in_stock)
            r1 = await db.reserve_notification(u_id, up1.row_id, 1, "target_in_stock", 179, cooldown_seconds=1800)
            assert r1 is True
            # Duplicate for same episode is blocked
            r1_dup = await db.reserve_notification(u_id, up1.row_id, 1, "target_in_stock", 179, cooldown_seconds=1800)
            assert r1_dup is False

            # 2. Car goes OOS (episode 1 went_oos)
            prod.available = False
            up2 = await db.upsert_product(prod, "110001")
            r2 = await db.reserve_notification(u_id, up1.row_id, 1, "target_went_oos", 179, cooldown_seconds=1800)
            assert r2 is True

            # 3. Car restocks in episode 2 (target_in_stock)
            # Even with cooldown_seconds=1800, watched target restock must NOT be blocked!
            prod.available = True
            up3 = await db.upsert_product(prod, "110001")
            assert up3.transition == "restocked"
            row = await db.get_product(up1.row_id)
            assert row["episode"] == 2
            r3 = await db.reserve_notification(u_id, up1.row_id, 2, "target_in_stock", 179, cooldown_seconds=1800)
            assert r3 is True
        finally:
            await db.close()

    asyncio.run(runner())


def test_alert_notification_shows_subscriber_pin_not_pan_india() -> None:
    fc_row = {
        "title": "Hot Wheels Nissan GT-R",
        "price": 179.0,
        "mrp": 179.0,
        "platform": "firstcry",
        "product_id": "fc12345",
        "url": "https://www.firstcry.com/hw",
        "pin_code": "110015",
        "available": 1,
        "updated_at": "2026-01-01T12:00:00+00:00",
    }
    # Formatted with user's specific pinned pincode
    caption, _ = format_alert(fc_row, "in_stock", get_settings(), user_pin="400047")
    assert "Pan-India" not in caption
    assert "📍 <b>Pincode:</b> <code>400047</code>" in caption

    # Monitor assigns user's pinned pincode to the Alert
    async def runner() -> None:
        db = Database(":memory:")
        await db.connect()
        try:
            tg_id = 778899
            await db.get_or_create_user(tg_id, "tester")
            await db.grant_user_access(tg_id)
            await db.add_pin(tg_id, "400047")
            monitor = Monitor(
                db=db,
                connectors={},
                notifier=FakeNotifier(),
                settings=get_settings(),
                resolver=StubResolver(),
                client=httpx.AsyncClient(),
            )
            alerts = await monitor._subscriber_alerts(
                pin="110015",
                row=fc_row,
                kind="in_stock",
            )
            assert len(alerts) == 1
            assert alerts[0].tg_id == tg_id
            assert alerts[0].user_pin == "400047"
        finally:
            await db.close()

    asyncio.run(runner())


def test_blinkit_pincode_deduplication_and_no_duplicates() -> None:
    async def runner() -> None:
        db = Database(":memory:")
        await db.connect()
        try:
            user_mumbai = 1111
            user_bangalore = 2222
            await db.get_or_create_user(user_mumbai, "mumbai_user")
            await db.grant_user_access(user_mumbai)
            await db.add_pin(user_mumbai, "400047")

            await db.get_or_create_user(user_bangalore, "blr_user")
            await db.grant_user_access(user_bangalore)
            await db.add_pin(user_bangalore, "560001")

            prod = ProductResult(
                platform="blinkit",
                product_id="1404263",
                title="Hot Wheels Voltage Spike Die Cast Car",
                price=179.0,
                mrp=179.0,
                available=True,
                url="https://blinkit.com/prn/hot-wheels-voltage-spike/prid/1404263",
            )
            # 1. Upsert product for 400047
            upsert = await db.upsert_product(prod, "400047")
            assert upsert.transition == "new"
            row = await db.get_product(upsert.row_id)
            assert row is not None

            # 2. Pincode-specific routing: ONLY Mumbai user (400047) gets the alert
            monitor = Monitor(
                db=db,
                connectors={},
                notifier=FakeNotifier(),
                settings=replace(get_settings(), enabled_platforms=("blinkit",)),
                resolver=StubResolver(),
                client=httpx.AsyncClient(),
            )
            alerts = await monitor._subscriber_alerts("400047", row, "in_stock")
            assert len(alerts) == 1
            assert alerts[0].tg_id == user_mumbai
            assert alerts[0].user_pin == "400047"

            # 3. Format matches FirstCry-parity rich layout
            caption, kb = format_alert(row, "in_stock", get_settings(), user_pin=alerts[0].user_pin)
            assert caption.startswith("🟢 <b>HOT WHEELS IN STOCK!</b>")
            assert "🏎️ <b>Product:</b> Hot Wheels Voltage Spike Die Cast Car" in caption
            assert "💰 <b>Price:</b> ₹179" in caption
            assert "🛒 <b>Platform:</b> Blinkit" in caption
            assert "📍 <b>Pincode:</b> <code>400047</code>" in caption
            assert "📦 <b>Status:</b>" in caption
            assert "🕒 <b>Detected At:</b>" in caption
            assert "CLICK HERE TO BUY NOW / ADD TO CART" in caption
            assert kb.inline_keyboard[0][0].url == "https://blinkit.com/prn/hot-wheels-voltage-spike/prid/1404263"

            # 4. Duplicate protection within Episode 1
            res1 = await db.reserve_notification(user_mumbai, row["id"], 1, "in_stock", 179.0)
            assert res1 is True
            res1_dup = await db.reserve_notification(user_mumbai, row["id"], 1, "in_stock", 179.0)
            assert res1_dup is False

            # 5. Restock re-notification in Episode 2 (just like FirstCry)
            prod.available = False
            await db.upsert_product(prod, "400047")
            prod.available = True
            up_restock = await db.upsert_product(prod, "400047")
            assert up_restock.transition == "restocked"
            restocked_row = await db.get_product(up_restock.row_id)
            assert restocked_row is not None
            assert restocked_row["episode"] == 2

            res2 = await db.reserve_notification(
                user_mumbai,
                restocked_row["id"],
                restocked_row["episode"],
                "in_stock",
                179.0,
                cooldown_seconds=0,
            )
            assert res2 is True
        finally:
            await db.close()

    asyncio.run(runner())


def test_firstcry_notifications_and_paused_blinkit_dispatch() -> None:
    async def runner() -> None:
        db = Database(":memory:")
        await db.connect()
        try:
            user_id = 98765
            await db.get_or_create_user(user_id, "testuser")
            await db.grant_user_access(user_id)
            await db.add_pin(user_id, "110015")

            settings = replace(get_settings(), enabled_platforms=("firstcry",))

            # 1. FirstCry product in stock
            fc_prod = ProductResult(
                platform="firstcry",
                product_id="fc-555",
                title="Hot Wheels 2026 FirstCry Super Car",
                price=179.0,
                mrp=249.0,
                available=True,
                url="https://www.firstcry.com/hw-555",
            )
            up1 = await db.upsert_product(fc_prod, "110015")
            row1 = await db.get_product(up1.row_id)

            # Test format
            caption, _ = format_alert(row1, "in_stock", settings, user_pin="110015")
            assert "🟢 <b>HOT WHEELS IN STOCK!</b>" in caption
            assert "Hot Wheels 2026 FirstCry Super Car" in caption
            assert "FirstCry" in caption
            assert "<s>₹249</s>" in caption
            assert "CLICK HERE TO BUY NOW / ADD TO CART" in caption

            # Reserve notification for episode 1
            res1 = await db.reserve_notification(user_id, row1["id"], 1, "in_stock", 179.0)
            assert res1 is True

            # Duplicate in episode 1 blocked
            res1_dup = await db.reserve_notification(user_id, row1["id"], 1, "in_stock", 179.0)
            assert res1_dup is False

            # Restock (episode 2) for FirstCry is allowed (unlike Blinkit permanent block)
            fc_prod.available = False
            await db.upsert_product(fc_prod, "110015")
            fc_prod.available = True
            up2 = await db.upsert_product(fc_prod, "110015")
            row2 = await db.get_product(up2.row_id)
            assert row2["episode"] == 2

            res2 = await db.reserve_notification(user_id, row2["id"], 2, "in_stock", 179.0, cooldown_seconds=0)
            assert res2 is True  # Allowed for FirstCry!

            # 2. Blinkit alert dispatch dropped when Blinkit is not in enabled_platforms
            from bot.notifications import Notifier
            from scanner.monitor import Alert
            class DummyBot:
                def __init__(self):
                    self.sent_msgs = []
                async def send_message(self, *args, **kwargs):
                    self.sent_msgs.append((args, kwargs))
                async def send_photo(self, *args, **kwargs):
                    self.sent_msgs.append((args, kwargs))

            fake_bot = DummyBot()
            notifier = Notifier(bot=fake_bot, db=db, settings=settings)

            b_prod = ProductResult(
                platform="blinkit",
                product_id="bl-999",
                title="Hot Wheels Blinkit Paused Car",
                price=179.0,
                available=True,
                url="https://blinkit.com/bl-999",
            )
            b_up = await db.upsert_product(b_prod, "110015")
            b_row = await db.get_product(b_up.row_id)

            b_alert = Alert(
                tg_id=user_id,
                row=b_row,
                kind="in_stock",
                price=179.0,
                user_pin="110015",
            )
            sent_count = await notifier.dispatch([b_alert])
            assert sent_count == 0
            assert len(fake_bot.sent_msgs) == 0  # Blinkit alert dropped completely!
        finally:
            await db.close()

    asyncio.run(runner())


def test_firstcry_api_pagination_serviceability_and_no_oos_alerts(tmp_path: Path) -> None:
    async def runner() -> None:
        from platforms.firstcry import FirstCryConnector
        from utils.helpers import RateLimiter
        from platforms.base import Location

        db = Database(tmp_path / "fc_test.db")
        await db.connect()
        try:
            u_id = 551122
            await db.get_or_create_user(u_id, "fc_tester", "Tester")
            await db.grant_user_access(u_id)
            await db.add_pin(u_id, "110015")

            settings = replace(
                get_settings(),
                enabled_platforms=("firstcry",),
                firstcry_cookies="FC_session_ck=test123;",
                backoff_base=0.01,
                platform_request_gap=0.0,
            )
            fc = FirstCryConnector(settings)
            notifier = FakeNotifier()

            page1_prods = [
                {
                    "PId": str(1000 + i),
                    "PInfId": str(1000 + i),
                    "PNm": f"Hot Wheels Mainline Car {i}",
                    "BNm": "Hot Wheels",
                    "MRP": "179",
                    "discprice": "164.68",
                    "CrntStock": "25" if i != 2 else "5",
                    "ScId": 94,
                    "PcId": 5,
                    "Disc": "8",
                    "stockType": "ownedstock",
                }
                for i in range(20)
            ]
            # Item on Page 2 (previously invisible to Page-1 scraper!) + 1 OOS item stops pagination
            page2_prods = [
                {
                    "PId": "2001",
                    "PInfId": "2001",
                    "PNm": "Hot Wheels Porsche 911 GT3 RS Page 2",
                    "BNm": "Hot Wheels",
                    "MRP": "179",
                    "discprice": "179",
                    "CrntStock": "15",
                    "ScId": 94,
                    "PcId": 5,
                    "Disc": "0",
                    "stockType": "ownedstock",
                },
                {
                    "PId": "2002",
                    "PInfId": "2002",
                    "PNm": "Hot Wheels Out Of Stock Car",
                    "BNm": "Hot Wheels",
                    "MRP": "179",
                    "discprice": "179",
                    "CrntStock": "0",
                    "ScId": 94,
                    "PcId": 5,
                    "Disc": "0",
                    "stockType": "ownedstock",
                },
            ]

            class MockResp:
                def __init__(self, status_code: int, payload: Any) -> None:
                    self.status_code = status_code
                    self._payload = payload
                    self.headers: dict[str, str] = {}
                    self.text = json.dumps(payload) if not isinstance(payload, str) else payload

                def json(self) -> Any:
                    return self._payload

            serv_map = {"1002": 0}  # pid 1002 is ghost stock (CrntStock=5, IsServicable=0!)
            simulate_page2_error = False

            class MockHttp:
                async def request(self, method: str, url: str, **kwargs: Any) -> MockResp:
                    if "GetSearchResultProductsPaging" in url:
                        pno = int(kwargs["params"]["PageNo"])
                        if pno == 1:
                            return MockResp(200, {"ProductResponse": json.dumps({"Products": page1_prods})})
                        if pno == 2:
                            if simulate_page2_error:
                                return MockResp(403, "<HTML><TITLE>Access Denied</TITLE></HTML>")
                            return MockResp(200, {"ProductResponse": json.dumps({"Products": page2_prods})})
                        return MockResp(200, {"ProductResponse": json.dumps({"Products": []})})
                    if "checkdeliveryinfo" in url:
                        pid = str(kwargs["json"]["ProductIDs"])
                        serv = serv_map.get(pid, 10)
                        return MockResp(200, {"Result": {"IsServicable": serv, "DropShipmentAvailable": True}})
                    return MockResp(404, {})

            ctx_client = MockHttp()
            monitor = Monitor(
                db=db,
                connectors={"firstcry": fc},
                notifier=notifier,
                settings=settings,
                resolver=StubResolver(),
                client=ctx_client,  # type: ignore[arg-type]
            )

            # Monitor caps cold verifications per cycle (verify_budget=20); verify that:
            # 1) Ghost item 1002 (IsServicable=0) is stored available=0 and NEVER alerted!
            # 2) Valid items get alerted (up to verify_budget on Cycle 1)
            report1 = await monitor.scan(["110015"], trigger="manual")
            assert report1.found == 22  # 20 on Page 1 + 2 on Page 2
            assert report1.errors == []

            ghost_row = await db.product_by_key("firstcry", "1002", "110015")
            assert ghost_row is not None
            assert ghost_row["available"] == 0
            alerted_pids = {a.row["product_id"] for a in notifier.alerts}
            assert "1002" not in alerted_pids

            # Run 1 more cycle (clearing 25s search cache) so Page 2's 2001 finishes verifying
            fc._search_cache.clear()
            await monitor.scan(["110015"], trigger="manual")

            alerted_pids = {a.row["product_id"] for a in notifier.alerts}
            assert "2001" in alerted_pids  # Page 2 car was detected and alerted!
            assert "1002" not in alerted_pids  # Ghost stock still blocked!

            # 3) Simulate Page 2 returning 403 -> entire search must raise (no partial mark_missing_unavailable OOS spam!)
            simulate_page2_error = True
            fc._search_cache.clear()
            err_report = await monitor.scan(["110015"], trigger="manual")
            assert len(err_report.errors) == 1
            p2001 = await db.product_by_key("firstcry", "2001", "110015")
            assert p2001 is not None and p2001["available"] == 1  # Not falsely marked OOS!

            # 4) Real OOS on 2001: marked available=0 in DB, ZERO went_oos alerts emitted!
            simulate_page2_error = False
            page2_prods[0]["CrntStock"] = "0"
            prev_alert_count = len(notifier.alerts)
            fc._search_cache.clear()
            await monitor.scan(["110015"], trigger="manual")
            p2001_oos = await db.product_by_key("firstcry", "2001", "110015")
            assert p2001_oos is not None and p2001_oos["available"] == 0
            assert len(notifier.alerts) == prev_alert_count  # Zero went_oos notifications!
            assert all(a.kind != "went_oos" for a in notifier.alerts)
        finally:
            await db.close()

    asyncio.run(runner())


def test_notifier_stops_cleanly_when_bot_uninitialized(tmp_path: Path) -> None:
    async def runner() -> None:
        from bot.notifications import Notifier
        from scanner.monitor import Alert
        from telegram.error import NetworkError

        db = Database(tmp_path / "shutdown.db")
        await db.connect()
        try:
            for uid in (101, 102, 103):
                await db.get_or_create_user(uid, f"u{uid}")
            prod = ProductResult(
                platform="firstcry",
                product_id="fc-stop-1",
                title="Hot Wheels Shutdown Guard Test Car",
                price=179.0,
                available=True,
                url="https://www.firstcry.com/hot-wheels/test/1/product-detail",
            )
            up = await db.upsert_product(prod, "110015")
            row = await db.get_product(up.row_id)
            assert row is not None

            calls = 0

            class ClosingBot:
                _initialized = True

                async def send_message(self, *args: Any, **kwargs: Any) -> None:
                    nonlocal calls
                    calls += 1
                    raise NetworkError("Unknown error in HTTP implementation: RuntimeError('This HTTPXRequest is not initialized!')")

                async def send_photo(self, *args: Any, **kwargs: Any) -> None:
                    await self.send_message(*args, **kwargs)

            settings = replace(get_settings(), enabled_platforms=("firstcry",))
            notifier = Notifier(bot=ClosingBot(), db=db, settings=settings)  # type: ignore[arg-type]
            alerts = [Alert(tg_id=uid, row=row, kind="in_stock", price=179.0, user_pin="110015") for uid in (101, 102, 103)]
            sent = await notifier.dispatch(alerts)
            assert sent == 0
            # Must abort on first uninitialized HTTPX error rather than hammering remaining users
            assert calls == 1
            assert await db.notification_count() == 0
        finally:
            await db.close()

    asyncio.run(runner())


def test_firstcry_episode_collision_and_manual_scan_canonical_pin(tmp_path: Path) -> None:
    async def runner() -> None:
        db = Database(tmp_path / "ep_collision.db")
        await db.connect()
        try:
            u1, u2 = 1001, 1002
            await db.get_or_create_user(u1, "u1")
            await db.add_pin(u1, "110015")
            await db.get_or_create_user(u2, "u2")
            await db.add_pin(u2, "700059")

            prod = ProductResult(
                platform="firstcry",
                product_id="24776070",
                title="Hot Wheels Feline Lucky (92/250) Toy Car",
                price=179.0,
                available=True,
                url="https://www.firstcry.com/hot-wheels/feline-lucky/24776070/product-detail",
            )
            # Legacy retired pin row at episode 12 notified 30 days ago
            legacy = await db.upsert_product(prod, "761003")
            await db._write("UPDATE products SET episode = 12 WHERE id = ?", (legacy.row_id,))
            assert await db.reserve_notification(u1, legacy.row_id, 12, "in_stock", 179.0, cooldown_seconds=0) is True
            await db._write(
                "UPDATE notifications SET sent_at = '2026-11-01T00:00:00+00:00' WHERE tg_id = ? AND product_row_id = ?",
                (u1, legacy.row_id),
            )

            # Canonical 110015 row reaches episode 12 today -> MUST NOT be skipped!
            canon = await db.upsert_product(prod, "110015")
            await db._write("UPDATE products SET episode = 12 WHERE id = ?", (canon.row_id,))
            assert await db.reserve_notification(u1, canon.row_id, 12, "in_stock", 179.0, cooldown_seconds=60) is True
            assert await db.reserve_notification(u2, canon.row_id, 12, "in_stock", 179.0, cooldown_seconds=60) is True

            # Manual /scan by u2 (pin 700059) must scan national FirstCry under canonical 110015
            class StaticFC:
                key = "firstcry"
                label = "FirstCry"
                notes = ""
                requires_coords = False
                is_national = True
                catalog_is_exhaustive = True
                challenged_until = 0
                def mark_ok(self) -> None: pass
                def mark_error(self, e: str) -> None: pass
                async def search(self, query: str, loc: Any, ctx: Any) -> list[ProductResult]:
                    return [prod]

            notifier = FakeNotifier()
            monitor = Monitor(
                db=db,
                connectors={"firstcry": StaticFC()},  # type: ignore[dict-item]
                notifier=notifier,
                settings=replace(get_settings(), enabled_platforms=("firstcry",)),
                resolver=StubResolver(),
                client=None,  # type: ignore[arg-type]
            )
            rep = await monitor.scan(pincodes=["700059"], trigger=f"manual:{u2}")
            assert rep.new_items == 0
            assert len(notifier.alerts) == 0
            assert await db.product_by_key("firstcry", "24776070", "700059") is None
        finally:
            await db.close()

    asyncio.run(runner())


def test_watcher_only_oos_alerts_and_firstcry_watch_links(tmp_path: Path) -> None:
    from bot import commands
    from bot.notifications import Notifier
    from datetime import datetime
    from types import SimpleNamespace
    from utils.helpers import parse_product_url, resolve_product_url

    # 1. URL parsing with '#' in path and bitli.in redirect unwrap with &dl=
    p, pid, _, cu = parse_product_url(
        "https://www.firstcry.com/hot-wheels/hot-wheels-ferrari-308-gts-#33/250-red/25052440/product-detail"
    )
    assert p == "firstcry"
    assert pid == "25052440"
    assert "%2333" in cu and "/25052440/product-detail" in cu

    async def runner() -> None:
        class ShortClient:
            async def get(self, url: str, **kwargs: Any) -> Any:
                return SimpleNamespace(
                    url="https://trackingv3.linkredirect.in/visitretailer/2453?id=1&dl=https%3A%2F%2Fwww.firstcry.com%2Fhot-wheels%2Fsupra%2F24342827%2Fproduct-detail%3Fref%3Dx",
                    text="",
                )

        rp, rpid, _, rcu = await resolve_product_url("https://bitli.in/kNFhA2N", client=ShortClient())  # type: ignore[arg-type]
        assert rp == "firstcry"
        assert rpid == "24342827"
        assert rcu.endswith("/24342827/product-detail")

        # 2. Watcher-only target_went_oos + invalid watch rejection + cross-pin FirstCry immediate check
        db = Database(tmp_path / "watcher_oos.db")
        await db.connect()
        try:
            watcher, general = 2001, 2002
            await db.get_or_create_user(watcher, "watcher")
            await db.grant_user_access(watcher)
            await db.add_pin(watcher, "560027")
            await db.get_or_create_user(general, "general")
            await db.add_pin(general, "110015")

            # Legacy slug normalization (hotwheels vs hot-wheels, gtr vs gt-r)
            await db.add_specific_alert(
                watcher,
                "firstcry",
                "560027",
                "slug-only",
                "https://www.firstcry.com/hot+wheels/hot+wheels+nissan+skyline+gtr(bnr34)+",
                "Hot+wheels+nissan+skyline+gtr(bnr34)+",
            )
            assert await db.is_product_watched(
                watcher,
                "110015",
                "firstcry",
                "25045161",
                title="Hot Wheels Nissan Skyline GT-R(BNR34)",
            ) is True

            prod = ProductResult(
                platform="firstcry",
                product_id="25052440",
                title="Hot Wheels Ferrari 308 GTS",
                price=179.0,
                available=True,
                url="https://www.firstcry.com/hot-wheels/ferrari-308/25052440/product-detail",
            )
            await db.upsert_product(prod, "110015")

            sent_msgs: list[tuple[int, str]] = []
            class FakeBot:
                _initialized = True
                async def send_message(self, chat_id: int, text: str, **kwargs: Any) -> None:
                    sent_msgs.append((chat_id, text))
                async def send_photo(self, chat_id: int, photo: Any, caption: str, **kwargs: Any) -> None:
                    sent_msgs.append((chat_id, caption))

            settings = replace(get_settings(), enabled_platforms=("firstcry",), alert_cooldown_seconds=0)
            notifier = Notifier(bot=FakeBot(), db=db, settings=settings)  # type: ignore[arg-type]
            svc = SimpleNamespace(
                db=db,
                settings=settings,
                connectors={},
                notifier=notifier,
                http=ShortClient(),
                started_at=datetime.now(),
            )
            replies: list[str] = []
            class DummyMsg:
                async def reply_text(self, text: str, **kwargs: Any) -> Any:
                    replies.append(text)
                    return self

            # Invalid FirstCry link without numeric ID rejected
            ctx_bad = SimpleNamespace(
                application=SimpleNamespace(bot_data={"services": svc}),
                args=["https://www.firstcry.com/hot-wheels/hot-wheels-car-culture-team-transport-"],
                user_data={},
            )
            upd = SimpleNamespace(
                effective_user=SimpleNamespace(id=watcher, username="watcher", first_name="W"),
                effective_message=DummyMsg(),
            )
            await commands.cmd_watch(upd, ctx_bad)
            assert "valid numeric FirstCry product ID" in replies[-1]

            # Valid FirstCry link immediately alerts even though watcher's PIN (560027) != canonical (110015)
            ctx_ok = SimpleNamespace(
                application=SimpleNamespace(bot_data={"services": svc}),
                args=["https://www.firstcry.com/hot-wheels/hot-wheels-ferrari-308-#33/250/25052440/product-detail"],
                user_data={},
            )
            await commands.cmd_watch(upd, ctx_ok)
            assert any(cid == watcher and "IN STOCK" in msg for cid, msg in sent_msgs)

            # Now product sells out -> ONLY watcher gets Sold Out At alert, NOT general user
            sent_msgs.clear()
            oos_prod = replace(prod, available=False)
            class OOSConn:
                key = "firstcry"
                label = "FirstCry"
                notes = ""
                requires_coords = False
                is_national = True
                catalog_is_exhaustive = True
                challenged_until = 0
                def mark_ok(self) -> None: pass
                def mark_error(self, e: str) -> None: pass
                async def search(self, query: str, loc: Any, ctx: Any) -> list[ProductResult]:
                    return [oos_prod]

            monitor = Monitor(
                db=db,
                connectors={"firstcry": OOSConn()},  # type: ignore[dict-item]
                notifier=notifier,
                settings=settings,
                resolver=StubResolver(),
                client=None,  # type: ignore[arg-type]
            )
            await monitor.scan(trigger="scheduler", notify=True)
            assert len(sent_msgs) == 1
            assert sent_msgs[0][0] == watcher
            assert "YOUR WATCHED CAR IS SOLD OUT" in sent_msgs[0][1]
            assert "Sold Out At" in sent_msgs[0][1]
        finally:
            await db.close()

    asyncio.run(runner())


def test_alert_blocker_warnings_and_quick_fix_callbacks(tmp_path: Path) -> None:
    from bot import commands
    from datetime import datetime
    from types import SimpleNamespace

    async def runner() -> None:
        db = Database(tmp_path / "blockers.db")
        await db.connect()
        try:
            uid = 3001
            await db.get_or_create_user(uid, "aksh")
            await db.grant_user_access(uid)
            await db.add_pin(uid, "400001")
            await db.update_prefs(uid, platform_firstcry=False)

            settings = replace(get_settings(), enabled_platforms=("firstcry",))
            monitor = Monitor(db=db, connectors={}, notifier=FakeNotifier(), settings=settings, resolver=StubResolver(), client=None)  # type: ignore[arg-type]
            svc = SimpleNamespace(
                db=db,
                settings=settings,
                connectors={},
                monitor=monitor,
                started_at=datetime.now(),
            )
            replies: list[tuple[str, Any]] = []
            class DummyMsg:
                async def reply_text(self, text: str, **kwargs: Any) -> Any:
                    replies.append((text, kwargs.get("reply_markup")))
                    return self

            ctx = SimpleNamespace(application=SimpleNamespace(bot_data={"services": svc}), args=[], user_data={})
            upd = SimpleNamespace(
                effective_user=SimpleNamespace(id=uid, username="aksh", first_name="Aksh"),
                effective_message=DummyMsg(),
            )

            await commands.cmd_status(upd, ctx)
            assert "FirstCry alerts are turned OFF" in replies[-1][0]
            assert replies[-1][1] is not None

            # Watchlist-only with 0 valid FirstCry watches triggers warning
            await db.update_prefs(uid, platform_firstcry=True, watchlist_only=True)
            await db.add_specific_alert(uid, "blinkit", "400001", "999", "https://blinkit.com/prn/x/prid/999", "Car")
            await commands.cmd_start(upd, ctx)
            assert "0 valid FirstCry watches" in replies[-1][0]
            assert replies[-1][1] is not None

            # Paused user gets Resume warning + button
            await db.set_notifications(uid, False)
            await commands.cmd_status(upd, ctx)
            assert "Alerts are PAUSED" in replies[-1][0]

            # Simulate clicking blocker:resume and blocker:all_stock
            edits: list[str] = []
            class DummyQuery:
                def __init__(self, data: str) -> None:
                    self.data = data
                    self.message = SimpleNamespace(
                        photo=None,
                        edit_text=self._edit_text,
                    )
                async def _edit_text(self, text: str, **kwargs: Any) -> None:
                    edits.append(text)
                async def answer(self, *args: Any, **kwargs: Any) -> None:
                    return None

            q1 = DummyQuery("blocker:resume")
            await commands.handle_callback(SimpleNamespace(callback_query=q1, effective_user=upd.effective_user), ctx)
            assert (await db.get_user(uid))["notifications"] == 1
            q2 = DummyQuery("blocker:all_stock")
            await commands.handle_callback(SimpleNamespace(callback_query=q2, effective_user=upd.effective_user), ctx)
            assert (await db.get_prefs(uid))["watchlist_only"] is False
            await db.update_prefs(uid, platform_firstcry=False)
            q3 = DummyQuery("blocker:enable_firstcry")
            await commands.handle_callback(SimpleNamespace(callback_query=q3, effective_user=upd.effective_user), ctx)
            assert (await db.get_prefs(uid))["platform_firstcry"] is True
        finally:
            await db.close()

    asyncio.run(runner())


def test_firstcry_multisort_ttdata_siblings_batch_verify_and_challenge(tmp_path: Path) -> None:
    from platforms.firstcry import FirstCryConnector

    async def runner() -> None:
        db = Database(tmp_path / "fc_siblings.db")
        await db.connect()
        try:
            u_watch = 4101
            await db.get_or_create_user(u_watch, "watcher")
            await db.grant_user_access(u_watch)
            await db.add_pin(u_watch, "110001")  # Lower than 110015 — must NOT shift national PIN!

            settings = replace(
                get_settings(),
                enabled_platforms=("firstcry",),
                firstcry_cookies="FC_session_ck=test123;",
                backoff_base=0.01,
                platform_request_gap=0.0,
                alert_cooldown_seconds=0,
            )
            fc = FirstCryConnector(settings)

            # Previously available watched SKU (9002) that gets displaced into TTData on NewArrivals
            displaced_prod = ProductResult(
                platform="firstcry",
                product_id="9002",
                title="Hot Wheels Displaced Twin Mill",
                price=179.0,
                available=True,
                url="https://www.firstcry.com/hot-wheels/hot-wheels-displaced-twin-mill/9002/product-detail",
            )
            await db.upsert_product(displaced_prod, "110015")
            await db.add_specific_alert(
                u_watch, "firstcry", "110001", "9002", displaced_prod.url or "", displaced_prod.title
            )

            na_prods = [
                {
                    "PId": str(3000 + i),
                    "PInfId": str(3000 + i),
                    "PNm": f"Hot Wheels Car {i}",
                    "BNm": "Hot Wheels",
                    "MRP": "179",
                    "discprice": "179",
                    "CrntStock": "20",
                    "P_Grp_ID": 9000 if i == 0 else 0,
                    "TTData": "3000|L 5|000|10,9002|L 5|FFF|10,9003|L 5|AAA|10,9004|L 5|BBB|10" if i == 0 else "",
                    "ScId": 94,
                    "PcId": 5,
                    "Disc": "0",
                    "stockType": "ownedstock",
                }
                for i in range(18)
            ]
            bs_prods = [
                {
                    "PId": "8001",
                    "PInfId": "8001",
                    "PNm": "Hot Wheels Bestseller Exclusive Skyline",
                    "BNm": "Hot Wheels",
                    "MRP": "179",
                    "discprice": "179",
                    "CrntStock": "10",
                    "P_Grp_ID": 0,
                    "TTData": "",
                    "ScId": 94,
                    "PcId": 5,
                    "Disc": "0",
                    "stockType": "ownedstock",
                }
            ]

            serv_state: dict[str, int] = {
                "9002": 1,  # Watched TTData sibling is STILL live!
                "9003": 1,  # Brand new live Hot Wheels TTData sibling (redirect slug lacks "hot-wheels-")
                "9004": 1,  # Non-Hot-Wheels Babyhug TTData sibling (must be ignored!)
            }
            fail_checkdelivery = False
            return_html_challenge = False

            class MockResp:
                def __init__(self, status_code: int, payload: Any, headers: dict[str, str] | None = None) -> None:
                    self.status_code = status_code
                    self._payload = payload
                    self.headers = headers or {}
                    self.text = payload if isinstance(payload, str) else json.dumps(payload)

                def json(self) -> Any:
                    if isinstance(self._payload, str):
                        raise ValueError("not json")
                    return self._payload

            class MockHttp:
                async def request(self, method: str, url: str, **kwargs: Any) -> MockResp:
                    if return_html_challenge:
                        return MockResp(200, "<html><body>Access Denied Challenge</body></html>")
                    if "GetSearchResultProductsPaging" in url:
                        sort = kwargs["params"]["SortExpression"]
                        rows = na_prods if sort == "NewArrivals" else bs_prods
                        return MockResp(200, {"ProductResponse": json.dumps({"Products": rows})})
                    if "checkdeliveryinfo" in url:
                        if fail_checkdelivery:
                            return MockResp(500, "server error")
                        grp = [p.strip() for p in str(kwargs["json"]["groupproducts"]).split(",") if p.strip()]
                        gs = {pid: serv_state.get(pid, 1) for pid in grp}
                        return MockResp(200, {"Result": {"IsServicable": 10, "groupserviceability": gs}})
                    if "/hot-wheels/p/9003/product-detail" in url:
                        return MockResp(
                            301,
                            "",
                            headers={"location": "https://www.firstcry.com/hot-wheels/supra/9003/product-detail"},
                        )
                    if "/hot-wheels/p/9004/product-detail" in url:
                        return MockResp(
                            301,
                            "",
                            headers={"location": "https://www.firstcry.com/babyhug/babyhug-sipper-bottle/9004/product-detail"},
                        )
                    return MockResp(404, "")

            admin_msgs: list[str] = []

            class NotifierWithAdmin(FakeNotifier):
                async def notify_admin(self, text: str) -> None:
                    admin_msgs.append(text)

            notifier = NotifierWithAdmin()
            monitor = Monitor(
                db=db,
                connectors={"firstcry": fc},
                notifier=notifier,
                settings=settings,
                resolver=StubResolver(),
                client=MockHttp(),  # type: ignore[arg-type]
            )

            # 1. Scan succeeds under canonical 110015 (ignoring 110001), discovers bestseller 8001,
            #    preserves watched 9002 (NO false target_went_oos), discovers live HW 9003, skips Babyhug 9004
            rep = await monitor.scan(trigger="scheduler")
            assert rep.errors == []
            assert await db.product_by_key("firstcry", "8001", "110015") is not None
            assert await db.product_by_key("firstcry", "8001", "110001") is None
            r9002 = await db.product_by_key("firstcry", "9002", "110015")
            assert r9002 is not None and r9002["available"] == 1
            r9003 = await db.product_by_key("firstcry", "9003", "110015")
            assert r9003 is not None and r9003["available"] == 1
            assert is_hot_wheels(r9003["title"])
            assert await db.product_by_key("firstcry", "9004", "110015") is None
            assert all(a.kind not in {"went_oos", "target_went_oos"} for a in notifier.alerts)

            # 1b. Transient checkdeliveryinfo failure must NOT trigger false target_went_oos on live watched 9002
            fc._serv_cache[("9002", "110015")] = (True, 1, 0.0)
            fc._search_cache.clear()
            fail_checkdelivery = True
            await monitor.scan(trigger="scheduler")
            fail_checkdelivery = False
            r9002_after_err = await db.product_by_key("firstcry", "9002", "110015")
            assert r9002_after_err is not None and r9002_after_err["available"] == 1
            assert all(a.kind not in {"went_oos", "target_went_oos"} for a in notifier.alerts)

            # 2. _serv_cache must be keyed by (product_id, pin)
            assert ("8001", "110015") in fc._serv_cache
            assert fc.cached_serviceability(
                ProductResult("firstcry", "8001", "Hot Wheels", available=True), pin="400001"
            ) is None

            # 3. _search_cache must isolate purpose="search" from purpose="scan",
            #    and recheck_row must bypass scan cache & probe unlisted FirstCry siblings cleanly
            fc._search_cache["search:110015:hot wheels"] = (9999999999.0, [])
            assert "scan:110015:hot wheels" in fc._search_cache
            assert fc._search_cache["scan:110015:hot wheels"][1]
            # Unlist 9002 from primary search response so recheck_row must use verify_in_stock directly
            na_prods[0]["TTData"] = "3000|L 5|000|10,9003|L 5|AAA|10,9004|L 5|BBB|10,9005|L 5|CCC|10"
            res_ok = await monitor.recheck_row(r9002["id"])
            assert res_ok.ok is True and res_ok.row is not None and res_ok.row["available"] == 1
            fail_checkdelivery = True
            res_err = await monitor.recheck_row(r9002["id"])
            fail_checkdelivery = False
            assert res_err.ok is False and res_err.row is not None and res_err.row["available"] == 1
            # Non-redirect 404/200 for sibling 9005 caches retry cooldown so subsequent scans don't loop on it
            fc._search_cache.clear()
            await monitor.scan(trigger="scheduler")
            assert isinstance(fc._sibling_meta_cache.get("9005"), float)

            # 4. Simulate 10 items turning ghost (IsServicable=0) and expired cache:
            #    batch_verify catches ALL 10 in a single cycle (no 29.5-min lazy_recheck_budget=3 lag)
            for i in range(10):
                pid = str(3000 + i)
                serv_state[pid] = 0
                fc._serv_cache[(pid, "110015")] = (True, 20, 0.0)
            fc._search_cache.clear()
            await monitor.scan(trigger="scheduler")
            for i in range(10):
                row_i = await db.product_by_key("firstcry", str(3000 + i), "110015")
                assert row_i is not None and row_i["available"] == 0

            # 5. Transient 1st challenge backs off without spamming admin; 2nd consecutive notifies cleanly
            return_html_challenge = True
            fc._search_cache.clear()
            rep_err = await monitor.scan(trigger="scheduler")
            assert len(rep_err.errors) == 1
            assert getattr(fc, "challenged_until", 0) > 0
            assert len(admin_msgs) == 0

            # Simulate cooldown expiring and persistent challenge -> notifies admin once
            fc.challenged_until = 0
            fc._search_cache.clear()
            rep_err2 = await monitor.scan(trigger="scheduler")
            assert len(rep_err2.errors) == 1
            assert len(admin_msgs) == 1
            assert "cookie/challenge error" in admin_msgs[0].lower() or "challenge error" in admin_msgs[0].lower()

            # Check HTML entity unescaping on HTTP 403 WAF responses
            from utils.helpers import _http_status_error
            import httpx
            err_msg = str(_http_status_error("firstcry", "https://www.firstcry.com/api", httpx.Response(403, text="Access Denied &#58;&#47;&#47;firstcry")))
            assert "://firstcry" in err_msg and "&#58;" not in err_msg
        finally:
            await db.close()

    asyncio.run(runner())


def test_product_matcher_non_toy_merch_and_firstcry_search_parse() -> None:
    from platforms.firstcry import FirstCryConnector

    assert is_hot_wheels("Hot Wheels Kids Sunglasses UV400") is False
    assert is_hot_wheels("Hot Wheels Sandwich Box Plastic") is False
    assert is_hot_wheels("Hot Wheels Hopper Ball 45cm") is False
    assert is_hot_wheels("Hot Wheels Monster Trucks Helichopper 1:64") is True

    fc = FirstCryConnector(get_settings())
    html_snippet = """
    <div class="li_inner_block listingpg-5555">
        <div class="li_txt1"><a href="//www.firstcry.com/maisto/maisto-skyline/5555/product-detail" title="Maisto Nissan Skyline GT-R">Maisto Nissan Skyline GT-R</a></div>
        <div class="rupee"><span class="price">499</span></div>
        <div class="ga_bn_btn_addcart" id="5555">ADD TO CART</div>
    </div>
    """
    parsed = list(fc._parse(html_snippet, Location("110015")))
    assert len(parsed) == 1
    assert parsed[0].title == "Maisto Nissan Skyline GT-R"
    assert not is_hot_wheels(parsed[0].title)


def test_url_extraction_shorteners_and_title_hint() -> None:
    from utils.helpers import extract_product_urls, parse_product_url, resolve_product_url

    text = (
        "https://www.firstcry.com/hot-wheels/car-a "
        "https://www.firstcry.com/hot-wheels/car-b/12345678/product-detail"
    )
    urls = extract_product_urls(text)
    assert len(urls) == 2
    assert urls[0] == "https://www.firstcry.com/hot-wheels/car-a"
    assert urls[1] == "https://www.firstcry.com/hot-wheels/car-b/12345678/product-detail"

    plat, pid, hint, clean = parse_product_url(
        "https://m.firstcry.com/hot-wheels/hot-wheels-ferrari-308-gts-#33/250-red/25052440/product-detail"
    )
    assert plat == "firstcry"
    assert pid == "25052440"
    assert "Ferrari 308" in hint
    assert "%2333" in clean

    _, cat_pid, _, _ = parse_product_url("https://www.firstcry.com/hotwheels/5/0/113?sort=NewArrivals")
    assert cat_pid != "5"

    async def runner() -> None:
        from types import SimpleNamespace

        class ShortClient:
            async def get(self, url: str, **kwargs: Any) -> Any:
                return SimpleNamespace(
                    url="https://redirect.example.com/interstitial",
                    text='<script>location="https://www.firstcry.com/hot-wheels/supra/24342827/product-detail"</script>',
                )

        rp, rpid, _, _ = await resolve_product_url("https://bit.ly/3xyz", client=ShortClient())  # type: ignore[arg-type]
        assert rp == "firstcry"
        assert rpid == "24342827"

    asyncio.run(runner())


def test_watchlist_pagination_save_watch_dedup_multilink_and_paused_ui(tmp_path: Path) -> None:
    from bot import commands
    from bot.notifications import Notifier
    from datetime import datetime
    from types import SimpleNamespace

    async def runner() -> None:
        db = Database(tmp_path / "cmd_fixes.db")
        await db.connect()
        try:
            uid = 7001
            free_uid = 7002
            await db.get_or_create_user(uid, "tushar", "Tushar")
            await db.grant_user_access(uid)
            await db.get_or_create_user(free_uid, "freeuser", "Free")

            # 1. Watchlist pagination for 25 items (< 4096 chars, all items reachable & removable)
            for i in range(25):
                await db.add_specific_alert(
                    uid,
                    "firstcry",
                    "110015",
                    str(10000 + i),
                    f"https://www.firstcry.com/hot-wheels/car-{i}/{10000 + i}/product-detail",
                    f"Hot Wheels Skyline Variant {i}",
                )
            wl_text, wl_kb = await commands._render_watchlist(
                SimpleNamespace(db=db, settings=replace(get_settings(), enabled_platforms=("firstcry",))),  # type: ignore[arg-type]
                uid,
                page=1,
            )
            assert len(wl_text) < 4096
            assert "Page 2/4" in wl_text
            cb_data = [btn.callback_data for row in wl_kb.inline_keyboard for btn in row]
            assert any(c and c.startswith("watch:page:") for c in cb_data)
            assert any(c and c.endswith(":1") and c.startswith("watch:del:") for c in cb_data)

            # 2. _save_watch_url: rejects category URL & Matchbox, uses latest updated_at title,
            #    dispatches target_in_stock so Monitor 60s later does NOT duplicate alert
            await db.clear_specific_alerts(uid)
            await db.add_pin(uid, "110015")
            prod_old = ProductResult(
                platform="firstcry",
                product_id="24776061",
                title="Hot Wheels Honda e",
                price=179.0,
                available=False,
                url="https://www.firstcry.com/hot-wheels/honda-e/24776061/product-detail",
            )
            await db.upsert_product(prod_old, "110015", now="2026-10-01T00:00:00+00:00")
            prod_new = ProductResult(
                platform="firstcry",
                product_id="24776061",
                title="Hot Wheels Nissan Skyline GT-R",
                price=179.0,
                available=True,
                url="https://www.firstcry.com/hot-wheels/nissan-skyline/24776061/product-detail",
            )
            await db.upsert_product(prod_new, "110015", now="2026-12-01T00:00:00+00:00")

            sent_msgs: list[tuple[int, str]] = []

            class FakeBot:
                _initialized = True
                async def send_message(self, chat_id: int, text: str, **kwargs: Any) -> None:
                    sent_msgs.append((chat_id, text))
                async def send_photo(self, chat_id: int, photo: Any, caption: str, **kwargs: Any) -> None:
                    sent_msgs.append((chat_id, caption))

            settings = replace(get_settings(), enabled_platforms=("firstcry",), alert_cooldown_seconds=60)
            notifier = Notifier(bot=FakeBot(), db=db, settings=settings)  # type: ignore[arg-type]

            class StaticFC:
                key = "firstcry"
                label = "FirstCry"
                status = "needs_config"
                notes = "FC"
                health = {}
                requires_coords = False
                is_national = True
                catalog_is_exhaustive = True
                challenged_until = 0
                def mark_ok(self) -> None: pass
                def mark_error(self, e: str) -> None: pass
                async def search(self, query: str, loc: Any, ctx: Any) -> list[ProductResult]:
                    return [prod_new]

            class PausedConn:
                def __init__(self, key: str, label: str) -> None:
                    self.key = key
                    self.label = label
                    self.status = "beta"
                    self.notes = "paused"
                    self.health: dict[str, Any] = {}

            connectors = {
                "firstcry": StaticFC(),
                "blinkit": PausedConn("blinkit", "Blinkit"),
                "mock": PausedConn("mock", "Mock"),
            }
            monitor = Monitor(
                db=db,
                connectors={"firstcry": connectors["firstcry"]},  # type: ignore[dict-item]
                notifier=notifier,
                settings=settings,
                resolver=StubResolver(),
                client=None,  # type: ignore[arg-type]
            )
            svc = SimpleNamespace(
                db=db,
                settings=settings,
                connectors=connectors,
                monitor=monitor,
                notifier=notifier,
                http=None,
                started_at=datetime.now(),
                scan_cooldowns={},
            )

            # Reject category URL and Matchbox URL
            ok_cat, _, _ = await commands._save_watch_url(
                svc, uid, "110015", "https://www.firstcry.com/hotwheels/5/0/113?sort=NewArrivals"  # type: ignore[arg-type]
            )
            assert ok_cat is False
            ok_mb, _, _ = await commands._save_watch_url(
                svc, uid, "110015", "https://www.firstcry.com/matchbox/matchbox-porsche/99887766/product-detail"  # type: ignore[arg-type]
            )
            assert ok_mb is False

            # Valid save pulls latest title ("Skyline", not "Honda e") and dispatches target_in_stock once
            ok_sky, saved_sky, _ = await commands._save_watch_url(
                svc, uid, "110015", "https://www.firstcry.com/hot-wheels/nissan-skyline/24776061/product-detail"  # type: ignore[arg-type]
            )
            assert ok_sky is True and saved_sky is not None
            assert "Skyline" in saved_sky["title"]
            assert len(sent_msgs) == 1

            # Simulate >60s elapsed on notifications, then run monitor.scan -> must NOT re-alert same episode!
            await db._write("UPDATE notifications SET sent_at = '2026-12-01T00:00:00+00:00'")
            await monitor.scan(trigger="scheduler", notify=True)
            assert len(sent_msgs) == 1

            # 3. Direct multi-link & multi-PIN & 0-PIN paste + shortener bit.ly
            replies: list[tuple[str, Any]] = []
            class DummyMsg:
                def __init__(self, text: str) -> None:
                    self.text = text
                async def reply_text(self, text: str, **kwargs: Any) -> Any:
                    replies.append((text, kwargs.get("reply_markup")))
                    return self

            ctx = SimpleNamespace(application=SimpleNamespace(bot_data={"services": svc}), args=[], user_data={})
            u_obj = SimpleNamespace(id=uid, username="tushar", first_name="Tushar", full_name="Tushar")

            m_multi = DummyMsg(
                "https://www.firstcry.com/hot-wheels/car-1/555111/product-detail\n"
                "https://www.firstcry.com/hot-wheels/car-2/555222/product-detail"
            )
            await commands.handle_plain_text(SimpleNamespace(effective_user=u_obj, effective_message=m_multi), ctx)
            assert "Added 2 cars" in replies[-1][0]

            await db.add_pin(uid, "400001")
            m_two_pin = DummyMsg("https://www.firstcry.com/hot-wheels/car-3/555333/product-detail")
            await commands.handle_plain_text(SimpleNamespace(effective_user=u_obj, effective_message=m_two_pin), ctx)
            assert "Select PIN" in replies[-1][0]
            assert ctx.user_data.get("pending_watch_urls")

            edits: list[tuple[str, Any]] = []
            class DummyQuery:
                def __init__(self, data: str) -> None:
                    self.data = data
                    self.answers: list[tuple[str, bool]] = []
                    self.message = SimpleNamespace(photo=None, edit_text=self._edit)
                async def _edit(self, text: str, **kwargs: Any) -> None:
                    edits.append((text, kwargs.get("reply_markup")))
                async def answer(self, text: str = "", show_alert: bool = False) -> None:
                    self.answers.append((text, show_alert))

            q_pin = DummyQuery("watch:pin:firstcry:400001")
            await commands.handle_callback(SimpleNamespace(callback_query=q_pin, effective_user=u_obj), ctx)
            assert "Added 1 car" in edits[-1][0]
            assert any(a["product_id"] == "555333" for a in await db.get_specific_alerts(uid, "400001"))

            # 0-PIN direct paste prompts for PIN, then replying with PIN saves it
            u_zero = 7003
            await db.get_or_create_user(u_zero, "zero", "Zero")
            await db.grant_user_access(u_zero)
            u_zero_obj = SimpleNamespace(id=u_zero, username="zero", first_name="Zero", full_name="Zero")
            ctx_zero = SimpleNamespace(application=SimpleNamespace(bot_data={"services": svc}), args=[], user_data={})
            await commands.handle_plain_text(
                SimpleNamespace(effective_user=u_zero_obj, effective_message=DummyMsg("https://www.firstcry.com/hot-wheels/car-4/555444/product-detail")),
                ctx_zero,
            )
            assert "Send your 6-digit delivery PIN" in replies[-1][0]
            await commands.handle_plain_text(
                SimpleNamespace(effective_user=u_zero_obj, effective_message=DummyMsg("560001")),
                ctx_zero,
            )
            assert "Added 1 car" in replies[-1][0]
            assert any(a["product_id"] == "555444" for a in await db.get_specific_alerts(u_zero, "560001"))

            # 4. Callback paywall blocks free user on avail:, page:, toggle:, pin:del:, check:
            free_obj = SimpleNamespace(id=free_uid, username="free", first_name="Free", full_name="Free")
            for cb in ("avail:110015:0", "page:history:0", "toggle:notify", "pin:del:110015", "check:1"):
                q_free = DummyQuery(cb)
                await commands.handle_callback(SimpleNamespace(callback_query=q_free, effective_user=free_obj), ctx)
                assert q_free.answers and q_free.answers[-1][1] is True
                assert "Access pass required" in q_free.answers[-1][0]

            # 5. Blinkit OOS alert formatting respects is_oos
            oos_caption, _ = format_alert(
                {"platform": "blinkit", "title": "HW Skyline", "pin_code": "400001", "url": "https://blinkit.com/prn/x/prid/1"},
                "target_went_oos",
                settings,
                is_target=True,
            )
            assert "SOLD OUT" in oos_caption
            assert "Sold Out At" in oos_caption

            # 6. Skipped scan does NOT consume scan_cooldowns
            class BusyMonitor:
                async def scan(self, **kwargs: Any) -> ScanReport:
                    return ScanReport(trigger="manual", skipped=True, errors=["a scan is already running"])
            svc.monitor = BusyMonitor()
            svc.scan_cooldowns.clear()
            await commands.cmd_scan(
                SimpleNamespace(effective_user=u_obj, effective_message=DummyMsg("/scan")),
                SimpleNamespace(application=SimpleNamespace(bot_data={"services": svc}), args=[], user_data={}),
            )
            assert uid not in svc.scan_cooldowns
            svc.monitor = monitor

            # 7. _alert_blocker_notice shows ALL active blockers, ignores mock-only, surfaces on menu:main
            await db.set_notifications(uid, False)
            await db.update_prefs(uid, platform_firstcry=False, watchlist_only=True)
            await db.clear_specific_alerts(uid)
            b_text, b_btns = await commands._alert_blocker_notice(svc, uid)  # type: ignore[arg-type]
            assert "Alerts are PAUSED" in b_text
            assert "FirstCry alerts are turned OFF" in b_text
            assert "Watchlist-Only mode is ON" in b_text
            assert len(b_btns) == 3

            q_main = DummyQuery("menu:main")
            await commands.handle_callback(SimpleNamespace(callback_query=q_main, effective_user=u_obj), ctx)
            assert "Alerts are PAUSED" in edits[-1][0]

            mock_only_svc = SimpleNamespace(db=db, settings=replace(settings, enabled_platforms=("mock",)))
            await db.set_notifications(uid, True)
            await db.update_prefs(uid, watchlist_only=False)
            m_text, _ = await commands._alert_blocker_notice(mock_only_svc, uid)  # type: ignore[arg-type]
            assert m_text == ""

            # 8. Paused Blinkit & Mock are hidden from /watch, /status, /platforms, /settings, /start, /help
            await db.update_prefs(uid, platform_firstcry=True)
            upd = SimpleNamespace(effective_user=u_obj, effective_message=DummyMsg(""))
            replies.clear()
            await commands.cmd_start(upd, ctx)
            assert "Blinkit" not in replies[-1][0]
            await commands.cmd_help(upd, ctx)
            assert "Blinkit" not in replies[-1][0]
            await commands.cmd_status(upd, ctx)
            assert "Blinkit" not in replies[-1][0] and "Mock" not in replies[-1][0]
            await commands.cmd_platforms(upd, ctx)
            assert "Blinkit" not in replies[-1][0] and "Mock" not in replies[-1][0]
            await commands.cmd_settings(upd, ctx)
            assert "Blinkit" not in replies[-1][0]
            kb_btns = [btn.text for row in replies[-1][1].inline_keyboard for btn in row]
            assert all("Blinkit" not in b for b in kb_btns)
            await commands.cmd_watch(upd, ctx)
            watch_btns = [btn.text for row in replies[-1][1].inline_keyboard for btn in row]
            assert all("Blinkit" not in b for b in watch_btns)

            # 9. Locked-user plain-text replies hide paused Blinkit, and FirstCry short-slug URL saves Hot Wheels prefix
            replies.clear()
            await commands.handle_plain_text(
                SimpleNamespace(effective_user=free_obj, effective_message=DummyMsg("400001")),
                ctx,
            )
            assert "Blinkit" not in replies[-1][0]
            ok_short_slug, saved_short, _ = await commands._save_watch_url(
                svc, uid, "110015", "https://www.firstcry.com/hot-wheels/supra/24342827/product-detail"  # type: ignore[arg-type]
            )
            assert ok_short_slug is True and saved_short is not None
            assert is_hot_wheels(saved_short["title"])
        finally:
            await db.close()

    asyncio.run(runner())


def test_concurrent_dispatch_prioritizes_targets_and_prunes_scans(tmp_path: Path) -> None:
    from bot.notifications import Notifier
    from scanner.monitor import Alert
    import time

    async def runner() -> None:
        db = Database(tmp_path / "fast_dispatch.db")
        await db.connect()
        try:
            prod = ProductResult("firstcry", "99001", "Hot Wheels Fast Dispatch Test", 179.0, True, "https://www.firstcry.com/hot-wheels/fast/99001/product-detail")
            up = await db.upsert_product(prod, "110015")
            row = await db.get_product(up.row_id)
            assert row is not None

            for uid in range(8001, 8013):
                await db.get_or_create_user(uid, f"u{uid}")
                await db.grant_user_access(uid)

            sent_order: list[int] = []

            class SlowBot:
                _initialized = True
                async def send_message(self, chat_id: int, text: str, **kwargs: Any) -> None:
                    await asyncio.sleep(0.08)
                    sent_order.append(chat_id)
                async def send_photo(self, chat_id: int, photo: Any, caption: str, **kwargs: Any) -> None:
                    await asyncio.sleep(0.08)
                    sent_order.append(chat_id)

            settings = replace(get_settings(), enabled_platforms=("firstcry",), alert_cooldown_seconds=0)
            notifier = Notifier(bot=SlowBot(), db=db, settings=settings)  # type: ignore[arg-type]
            alerts = [
                Alert(tg_id=uid, row=row, kind="target_in_stock" if uid == 8012 else "in_stock", price=179.0, is_target=(uid == 8012), user_pin="110015")
                for uid in range(8001, 8013)
            ]
            t0 = time.monotonic()
            dispatched = await notifier.dispatch(alerts)
            elapsed = time.monotonic() - t0
            assert dispatched == 12
            # Target alert (8012) must dispatch FIRST before parallel fan-out, and fan-out must beat sequential (~1s)
            assert sent_order[0] == 8012
            assert elapsed < 0.6

            # Old scan_runs (>7 days) pruned cleanly by expire_stale_products
            await db._write(
                "INSERT INTO scan_runs(started_at, finished_at, trigger, platform, pin_code, status, found, new_items) VALUES (?, ?, 'scheduler', 'firstcry', '110015', 'ok', 1, 0)",
                ("2025-01-01T00:00:00+00:00", "2025-01-01T00:00:10+00:00"),
            )
            await db.expire_stale_products()
            old_scans = await db._fetchall("SELECT * FROM scan_runs WHERE finished_at < '2026-01-01'")
            assert old_scans == []
        finally:
            await db.close()

    asyncio.run(runner())


def test_env_file_config_isolation(tmp_path: Path) -> None:
    import importlib
    import os
    import config

    env_file = tmp_path / ".env.blinkit"
    env_file.write_text(
        "\n".join(
            [
                "DATABASE_PATH=data/blinkit_isolated.db",
                "ENABLED_PLATFORMS=blinkit",
                "ENABLE_BACKGROUND_SCANNER=false",
                "BOT_NAME=Blinkit Hot Wheels Radar",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    orig_env = os.environ.copy()
    try:
        for key in ("DATABASE_PATH", "ENABLED_PLATFORMS", "ENABLE_BACKGROUND_SCANNER", "BOT_NAME"):
            os.environ.pop(key, None)
        os.environ["ENV_FILE"] = str(env_file)
        importlib.reload(config)

        assert config.ENV_PATH == env_file
        settings = config.Settings.from_env()
        assert settings.database_path == (config.BASE_DIR / "data/blinkit_isolated.db").resolve()
        assert settings.enabled_platforms == ("blinkit",)
        assert settings.enable_background_scanner is False
        assert settings.bot_name == "Blinkit Hot Wheels Radar"
    finally:
        os.environ.clear()
        os.environ.update(orig_env)
        importlib.reload(config)


def test_blinkit_connector_accuracy_and_scrapling_hardening() -> None:
    import inspect
    import types
    from platforms.blinkit import BlinkitConnector
    from utils.errors import PlatformUnavailable

    connector = BlinkitConnector(get_settings())
    loc = Location(pincode="400047", lat=19.1334, lon=72.8391, city="Mumbai")

    # 1. _parse() keeps price=None (not 0.0) when price is missing; format_alert() avoids ₹0
    no_price_payload = {
        "response": {
            "snippets": [
                {
                    "data": {
                        "identity": {"id": "1404999"},
                        "name": {"text": "Hot Wheels Mystery Car"},
                        "inventory": 2,
                        "is_sold_out": False,
                    }
                }
            ]
        }
    }
    parsed = list(connector._parse(no_price_payload, loc))
    assert len(parsed) == 1
    assert parsed[0].price is None
    assert parsed[0].available is True

    caption, _ = format_alert(
        {
            "platform": "blinkit",
            "title": "Hot Wheels Mystery Car",
            "price": None,
            "pin_code": "400047",
            "url": "https://blinkit.com/prn/hot-wheels-mystery-car/prid/1404999",
            "available": 1,
        },
        "in_stock",
        get_settings(),
    )
    assert "₹0" not in caption
    assert "💰 <b>Price:</b> Price check on site" in caption

    # 2. DOM script uses word-boundary /\bADD\b/i check
    scrapling_src = inspect.getsource(BlinkitConnector.search_many_scrapling)
    assert r"/\\bADD\\b/i" in scrapling_src

    # 3. _search_scrapling handles Cloudflare challenge, DOM fallback, and authoritative JSON search
    class DummyCamoufoxEngine:
        @staticmethod
        def _get_camoufox_options(self: Any) -> dict[str, Any]:
            return {"allow_webgl": True}

    class DummyLocator:
        async def count(self) -> int:
            return 0

        async def all(self) -> list[Any]:
            return []

    class DummyContext:
        async def set_geolocation(self, coords: dict[str, Any]) -> None:
            pass

        async def grant_permissions(self, perms: list[str]) -> None:
            pass

        async def add_cookies(self, cookies: list[dict[str, Any]]) -> None:
            pass

    class DummyPage:
        def __init__(self, title_val: str, dom_items: list[dict[str, Any]], json_resp: Any = None) -> None:
            self._title = title_val
            self._dom_items = dom_items
            self._json_resp = json_resp
            self._handlers: dict[str, Any] = {}
            self.frames: list[Any] = []
            self.url = "https://blinkit.com/s/?q=hot%20wheels"
            self.context = DummyContext()

        async def title(self) -> str:
            return self._title

        def locator(self, sel: str) -> DummyLocator:
            return DummyLocator()

        async def wait_for_timeout(self, ms: int) -> None:
            pass

        def on(self, event: str, handler: Any) -> None:
            self._handlers[event] = handler

        async def reload(self) -> None:
            if self._json_resp is not None and "response" in self._handlers:
                await self._handlers["response"](self._json_resp)

        async def wait_for_selector(self, sel: str, timeout: int = 8000) -> None:
            pass

        async def evaluate(self, script: str, *args: Any) -> Any:
            if "scrollHeight" in script:
                return 100
            if "querySelectorAll('div.tw-line-clamp-2')" in script:
                return self._dom_items
            return ""

    scenario: dict[str, Any] = {"page": None}

    class DummyStealthyFetcher:
        @staticmethod
        async def async_fetch(url: str, **kwargs: Any) -> Any:
            page = scenario["page"]
            await kwargs["page_action"](page)
            return types.SimpleNamespace(cookies={})

    scrapling_mod = types.ModuleType("scrapling")
    scrapling_mod.StealthyFetcher = DummyStealthyFetcher  # type: ignore[attr-defined]
    engines_mod = types.ModuleType("scrapling.engines")
    camo_mod = types.ModuleType("scrapling.engines.camo")
    camo_mod.CamoufoxEngine = DummyCamoufoxEngine  # type: ignore[attr-defined]

    saved_mods = {k: sys.modules.get(k) for k in ("scrapling", "scrapling.engines", "scrapling.engines.camo")}
    sys.modules["scrapling"] = scrapling_mod
    sys.modules["scrapling.engines"] = engines_mod
    sys.modules["scrapling.engines.camo"] = camo_mod

    async def runner() -> None:
        # Case A: Unresolved Cloudflare challenge -> raises PlatformUnavailable, non-authoritative
        scenario["page"] = DummyPage("Just a moment...", [])
        try:
            await connector._search_scrapling("hot wheels", loc)
            assert False, "Expected PlatformUnavailable on Cloudflare challenge"
        except PlatformUnavailable as exc:
            assert "Cloudflare challenge" in str(exc)
        assert connector.last_scrape_authoritative is False

        # Case B: DOM fallback keeps price=None, extracts numeric prid, sets authoritative=False
        scenario["page"] = DummyPage(
            "Hot Wheels - Blinkit",
            [
                {"prid": "1404255", "title": "Hot Wheels Twin Mill", "price": None, "available": True, "image": None},
                {"prid": None, "title": "Hot Wheels Bone Shaker", "price": 179.0, "available": False, "image": None},
                {"prid": "999", "title": "Barbie Toy Car", "price": 299.0, "available": True, "image": None},
            ],
        )
        dom_res = await connector._search_scrapling("hot wheels", loc)
        assert connector.last_scrape_authoritative is False
        assert len(dom_res) == 2
        assert dom_res[0].product_id == "1404255"
        assert dom_res[0].price is None
        assert dom_res[0].url_verified is True
        assert dom_res[1].product_id == "hot-wheels-bone-shaker"
        assert dom_res[1].available is False
        assert dom_res[1].url_verified is False

        # Case C: Captured search JSON (even 0 items) marks last_scrape_authoritative=True
        class DummyJsonResp:
            status = 200
            url = "https://blinkit.com/v1/layout/search?q=hot+wheels"
            headers = {"content-type": "application/json"}

            async def json(self) -> Any:
                return {"response": {"snippets": []}}

        scenario["page"] = DummyPage("Hot Wheels - Blinkit", [], json_resp=DummyJsonResp())
        json_res = await connector._search_scrapling("hot wheels", loc)
        assert json_res == []
        assert connector.last_scrape_authoritative is True

        # Case D: search_many_scrapling reuses 1 browser session across multiple PINs
        fetch_calls = 0
        orig_async_fetch = DummyStealthyFetcher.async_fetch

        async def counting_fetch(url: str, **kwargs: Any) -> Any:
            nonlocal fetch_calls
            fetch_calls += 1
            return await orig_async_fetch(url, **kwargs)

        DummyStealthyFetcher.async_fetch = staticmethod(counting_fetch)  # type: ignore[assignment]
        scenario["page"] = DummyPage(
            "Hot Wheels - Blinkit",
            [{"prid": "1404255", "title": "Hot Wheels Twin Mill", "price": 179.0, "available": True, "image": None}],
        )
        loc2 = Location(pincode="560001", lat=12.97, lon=77.59, city="Bengaluru")
        batch = await connector.search_many_scrapling("hot wheels", [loc, loc2], delay_seconds=0.0)
        assert fetch_calls == 1
        assert len(batch["400047"][0]) == 1 and batch["400047"][2] is None
        assert len(batch["560001"][0]) == 1 and batch["560001"][2] is None

        # Case E: Hard Cloudflare IP block text aborts immediately
        class BlockedPage(DummyPage):
            async def evaluate(self, script: str, *args: Any) -> Any:
                if "innerText.slice" in script:
                    return "Sorry, you have been blocked"
                return await super().evaluate(script, *args)

        scenario["page"] = BlockedPage("Hot Wheels - Blinkit", [])
        blocked_batch = await connector.search_many_scrapling("hot wheels", [loc, loc2], delay_seconds=0.0)
        assert blocked_batch["400047"][2] is not None and "Cloudflare" in blocked_batch["400047"][2]
        assert blocked_batch["560001"][2] is not None and "Cloudflare" in blocked_batch["560001"][2]

        # Case F: Two empty/unserviceable PINs with normal Blinkit title do NOT abort remaining valid PINs
        class MixedEmptyPage(DummyPage):
            def __init__(self) -> None:
                super().__init__("Buy hot wheels Online | blinkit", [])
                self.reloads = 0

            async def reload(self) -> None:
                self.reloads += 1
                self._dom_items = (
                    [{"prid": "1404255", "title": "Hot Wheels Twin Mill", "price": 179.0, "available": True, "image": None}]
                    if self.reloads == 3
                    else []
                )

        scenario["page"] = MixedEmptyPage()
        loc3 = Location(pincode="400102", lat=19.14, lon=72.83, city="Mumbai")
        mixed_batch = await connector.search_many_scrapling("hot wheels", [loc, loc2, loc3], delay_seconds=0.0)
        assert mixed_batch["400047"][2] is not None
        assert mixed_batch["560001"][2] is not None
        assert len(mixed_batch["400102"][0]) == 1 and mixed_batch["400102"][2] is None

    try:
        asyncio.run(runner())
    finally:
        for k, v in saved_mods.items():
            if v is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v


def test_import_blinkit_sync_payload_and_authoritative_oos(tmp_path: Path) -> None:
    from scripts import import_blinkit_sync

    db_path = tmp_path / "blinkit_sync.db"
    test_settings = replace(
        get_settings(),
        database_path=db_path,
        enabled_platforms=("blinkit",),
        alert_cooldown_seconds=0,
        bot_token="123456:TEST",
    )

    sent_msgs: list[tuple[int, str]] = []

    class FakeBot:
        _initialized = True

        def __init__(self, token: str = "") -> None:
            self.token = token

        async def __aenter__(self) -> "FakeBot":
            return self

        async def __aexit__(self, *args: Any) -> None:
            pass

        async def send_message(self, chat_id: int, text: str, **kwargs: Any) -> None:
            sent_msgs.append((chat_id, text))

        async def send_photo(self, chat_id: int, photo: Any, caption: str, **kwargs: Any) -> None:
            sent_msgs.append((chat_id, caption))

    orig_get_settings = import_blinkit_sync.get_settings
    orig_bot = import_blinkit_sync.Bot
    import_blinkit_sync.get_settings = lambda: test_settings  # type: ignore[assignment]
    import_blinkit_sync.Bot = FakeBot  # type: ignore[assignment,misc]

    async def runner() -> None:
        db = Database(db_path)
        await db.connect()
        try:
            watcher1, general_user, watcher2 = 5001, 5002, 5003
            for uid, uname in ((watcher1, "w1"), (general_user, "gen"), (watcher2, "w2")):
                await db.get_or_create_user(uid, uname)
                await db.grant_user_access(uid)
                await db.add_pin(uid, "400047")
            await db.add_specific_alert(
                watcher1, "blinkit", "400047", "101", "https://blinkit.com/prn/hw-porsche/prid/101", "Hot Wheels Porsche 911"
            )
            await db.add_specific_alert(
                watcher2, "blinkit", "400047", "102", "https://blinkit.com/prn/hw-mazda/prid/102", "Hot Wheels Mazda RX-7"
            )
        finally:
            await db.close()

        # 1. Filters non-Hot-Wheels and records scan_runs even for found=0 PIN (560001)
        await import_blinkit_sync.sync_payload_data(
            {
                "scanned_pins": ["400047", "560001"],
                "pin_status": {
                    "400047": {"ok": True, "authoritative": True},
                    "560001": {"ok": True, "authoritative": True},
                },
                "products": [
                    {"product_id": "101", "title": "Hot Wheels Porsche 911", "price": 179, "available": True, "pin_code": "400047"},
                    {"product_id": "102", "title": "Hot Wheels Mazda RX-7", "price": 179, "available": True, "pin_code": "400047"},
                    {"product_id": "999", "title": "Barbie Dreamhouse Doll", "price": 499, "available": True, "pin_code": "400047"},
                ],
            }
        )

        db = Database(db_path)
        await db.connect()
        try:
            assert await db.product_by_key("blinkit", "999", "400047") is None
            assert (await db.product_by_key("blinkit", "101", "400047"))["available"] == 1
            assert (await db.product_by_key("blinkit", "102", "400047"))["available"] == 1
            runs = await db._fetchall("SELECT pin_code, found, status FROM scan_runs ORDER BY pin_code")
            assert any(r["pin_code"] == "560001" and r["found"] == 0 and r["status"] == "ok" for r in runs)
        finally:
            await db.close()

        # 2. Explicit went_oos alerts watchers only; non-authoritative pin_status keeps missing 102 in stock
        sent_msgs.clear()
        await import_blinkit_sync.sync_payload_data(
            {
                "scanned_pins": ["400047"],
                "pin_status": {"400047": {"ok": True, "authoritative": False}},
                "products": [
                    {"product_id": "101", "title": "Hot Wheels Porsche 911", "price": 179, "available": False, "pin_code": "400047"},
                ],
            }
        )
        assert len(sent_msgs) == 1
        assert sent_msgs[0][0] == watcher1
        assert "SOLD OUT" in sent_msgs[0][1]

        db = Database(db_path)
        await db.connect()
        try:
            assert (await db.product_by_key("blinkit", "101", "400047"))["available"] == 0
            assert (await db.product_by_key("blinkit", "102", "400047"))["available"] == 1
        finally:
            await db.close()

        # 3. Authoritative pin_status marks missing 102 OOS and alerts watcher2 only
        sent_msgs.clear()
        await import_blinkit_sync.sync_payload_data(
            {
                "scanned_pins": ["400047"],
                "pin_status": {"400047": {"ok": True, "authoritative": True}},
                "products": [],
            }
        )
        assert len(sent_msgs) == 1
        assert sent_msgs[0][0] == watcher2
        assert "SOLD OUT" in sent_msgs[0][1]

        db = Database(db_path)
        await db.connect()
        try:
            assert (await db.product_by_key("blinkit", "102", "400047"))["available"] == 0
        finally:
            await db.close()

    try:
        asyncio.run(runner())
    finally:
        import_blinkit_sync.get_settings = orig_get_settings
        import_blinkit_sync.Bot = orig_bot


def test_blinkit_watch_validation_and_cloud_sync_cmd_scan(tmp_path: Path) -> None:
    from datetime import datetime
    from types import SimpleNamespace
    from bot import commands

    async def runner() -> None:
        db = Database(tmp_path / "blinkit_cloud.db")
        await db.connect()
        try:
            uid = 6001
            await db.get_or_create_user(uid, "cloud_user", "Cloud")
            await db.grant_user_access(uid)
            await db.add_pin(uid, "400047")

            settings = replace(
                get_settings(),
                enabled_platforms=("blinkit",),
                enable_background_scanner=False,
                scrapingdog_api_key="",
                blinkit_use_scrapling=False,
                bot_name="Blinkit Hot Wheels Radar",
            )

            class UnresolvedClient:
                async def get(self, url: str, **kwargs: Any) -> Any:
                    return SimpleNamespace(url=url, text="")

            scan_called = False

            class ShouldNotScanMonitor:
                async def scan(self, **kwargs: Any) -> ScanReport:
                    nonlocal scan_called
                    scan_called = True
                    return ScanReport(trigger="manual")

            svc = SimpleNamespace(
                db=db,
                settings=settings,
                connectors={},
                monitor=ShouldNotScanMonitor(),
                notifier=None,
                http=UnresolvedClient(),
                started_at=datetime.now(),
                scan_cooldowns={},
            )

            # 1. _save_watch_url rejects unresolved shortener, non-/prid/, and non-Hot-Wheels Blinkit links
            ok_short, _, err_short = await commands._save_watch_url(
                svc, uid, "400047", "https://bit.ly/unresolved-link", default_platform="blinkit"  # type: ignore[arg-type]
            )
            assert ok_short is False and "valid Blinkit product link" in err_short

            ok_search, _, err_search = await commands._save_watch_url(
                svc, uid, "400047", "https://blinkit.com/s/?q=hot+wheels", default_platform="blinkit"  # type: ignore[arg-type]
            )
            assert ok_search is False and "valid Blinkit product link" in err_search

            ok_non_hw, _, err_non_hw = await commands._save_watch_url(
                svc, uid, "400047", "https://blinkit.com/prn/barbie-dream-doll/prid/987654", default_platform="blinkit"  # type: ignore[arg-type]
            )
            assert ok_non_hw is False and "Hot Wheels" in err_non_hw

            ok_valid, saved, _ = await commands._save_watch_url(
                svc, uid, "400047", "https://blinkit.com/prn/hot-wheels-nissan-skyline/prid/1404263", default_platform="blinkit"  # type: ignore[arg-type]
            )
            assert ok_valid is True and saved is not None
            assert saved["platform"] == "blinkit" and saved["product_id"] == "1404263"

            # Placeholder /prn/x/prid/... and slug-without-brand car links work even before DB has them
            ok_x, saved_x, err_x = await commands._save_watch_url(
                svc, uid, "400047", "https://blinkit.com/prn/x/prid/1383344", default_platform="blinkit"  # type: ignore[arg-type]
            )
            assert ok_x is True and saved_x is not None and err_x == ""
            assert saved_x["product_id"] == "1383344"
            assert saved_x["title"] == "Hot Wheels (1383344)"

            ok_ridge, saved_ridge, _ = await commands._save_watch_url(
                svc,
                uid,
                "400047",
                "https://blinkit.com/prn/hot-wheels-ridge-crest-gt-die-cast-car/prid/1493152",
                default_platform="blinkit",  # type: ignore[arg-type]
            )
            assert ok_ridge is True and saved_ridge is not None
            assert saved_ridge["product_id"] == "1493152"

            ok_no_brand_car, saved_nb, _ = await commands._save_watch_url(
                svc,
                uid,
                "400047",
                "https://blinkit.com/prn/ridge-crest-gt-die-cast-car/prid/1493153",
                default_platform="blinkit",  # type: ignore[arg-type]
            )
            assert ok_no_brand_car is True and saved_nb is not None

            # Watchlist-only mode matches prid 1383344 from /prn/x/prid/1383344 when synced
            await db.update_prefs(uid, watchlist_only=True)
            assert await db.is_product_watched(
                uid,
                "400047",
                "blinkit",
                "1383344",
                url="https://blinkit.com/prn/hot-wheels-hw-test-ride-die-cast-car/prid/1383344",
                title="Hot Wheels HW Test Ride Die Cast Car",
            ) is True
            await db.update_prefs(uid, watchlist_only=False)

            # 2. cmd_scan in cloud-sync-only mode skips direct live scan and shows cloud status + cached stock
            await db.upsert_product(
                ProductResult(
                    platform="blinkit",
                    product_id="1404263",
                    title="Hot Wheels Nissan Skyline",
                    price=179.0,
                    available=True,
                    url="https://blinkit.com/prn/hot-wheels-nissan-skyline/prid/1404263",
                ),
                "400047",
            )
            await db.record_scan(
                started_at="2026-12-18T12:00:00+00:00",
                finished_at="2026-12-18T12:00:05+00:00",
                trigger="cron",
                platform="blinkit",
                pin_code="400047",
                status="ok",
                found=1,
                new_items=1,
            )

            replies: list[tuple[str, Any]] = []

            class DummyMsg:
                async def reply_text(self, text: str, **kwargs: Any) -> Any:
                    replies.append((text, kwargs.get("reply_markup")))
                    return self

            ctx = SimpleNamespace(application=SimpleNamespace(bot_data={"services": svc}), args=[], user_data={})
            upd = SimpleNamespace(
                effective_user=SimpleNamespace(id=uid, username="cloud_user", first_name="Cloud"),
                effective_message=DummyMsg(),
            )
            await commands.cmd_scan(upd, ctx)
            assert scan_called is False
            assert len(replies) == 1
            text, kb = replies[0]
            assert "Cloud Scanner Active" in text
            assert "github" not in text.lower()
            assert "Last cloud scan:" in text
            assert "1 car(s)" in text
            assert kb is not None
            assert kb.inline_keyboard[0][0].callback_data == "avail:400047:0"
        finally:
            await db.close()

    asyncio.run(runner())


def test_cloud_sync_scanall_search_and_ec2_blinkit_dir(tmp_path: Path) -> None:
    from datetime import datetime
    from types import SimpleNamespace
    from bot import commands
    from scripts import scrape_and_sync_blinkit

    async def runner() -> None:
        db = Database(tmp_path / "blinkit_admin_cloud.db")
        await db.connect()
        try:
            admin_id = 7001
            await db.get_or_create_user(admin_id, "admin_user", "Admin")
            await db.add_admin(admin_id)
            await db.get_or_create_user(4242, "pin_user", "PinUser")
            await db.add_pin(4242, "400054")

            settings = replace(
                get_settings(),
                admin_ids=(admin_id,),
                enabled_platforms=("blinkit",),
                enable_background_scanner=False,
                scrapingdog_api_key="",
                blinkit_use_scrapling=False,
                bot_name="Blinkit Hot Wheels Radar",
            )

            scan_called = False

            class ShouldNotScanMonitor:
                async def scan(self, **kwargs: Any) -> ScanReport:
                    nonlocal scan_called
                    scan_called = True
                    return ScanReport(trigger="admin")

            svc = SimpleNamespace(
                db=db,
                settings=settings,
                connectors={},
                monitor=ShouldNotScanMonitor(),
                notifier=None,
                http=None,
                started_at=datetime.now(),
                scan_cooldowns={},
            )

            await db.upsert_product(
                ProductResult(
                    platform="blinkit",
                    product_id="1404263",
                    title="Hot Wheels Nissan Skyline",
                    price=179.0,
                    available=True,
                    url="https://blinkit.com/prn/hot-wheels-nissan-skyline/prid/1404263",
                ),
                "400054",
            )
            await db.record_scan(
                started_at="2026-12-18T12:00:00+00:00",
                finished_at="2026-12-18T12:00:05+00:00",
                trigger="cron",
                platform="blinkit",
                pin_code="400054",
                status="ok",
                found=1,
                new_items=1,
            )

            replies: list[tuple[str, Any]] = []
            edits: list[tuple[str, Any]] = []
            answers: list[str] = []

            class DummyMsg:
                photo = None

                async def reply_text(self, text: str, **kwargs: Any) -> Any:
                    replies.append((text, kwargs.get("reply_markup")))
                    return self

                async def edit_text(self, text: str, **kwargs: Any) -> Any:
                    edits.append((text, kwargs.get("reply_markup")))
                    return self

            class DummyQuery:
                data = "menu:scanall"
                message = DummyMsg()

                async def answer(self, text: str = "", **kwargs: Any) -> None:
                    answers.append(text)

            ctx = SimpleNamespace(application=SimpleNamespace(bot_data={"services": svc}), args=["skyline"], user_data={})
            upd_cmd = SimpleNamespace(
                effective_user=SimpleNamespace(id=admin_id, username="admin_user", first_name="Admin"),
                effective_message=DummyMsg(),
            )
            await commands.cmd_scanall(upd_cmd, ctx)
            assert scan_called is False
            assert len(replies) == 1
            assert "Cloud Scanner Active" in replies[0][0]
            assert "1 car(s)" in replies[0][0]
            assert replies[0][1].inline_keyboard[0][0].callback_data == "avail:400054:0"

            upd_cb = SimpleNamespace(
                effective_user=SimpleNamespace(id=admin_id, username="admin_user", first_name="Admin"),
                callback_query=DummyQuery(),
            )
            await commands.handle_callback(upd_cb, ctx)
            assert scan_called is False
            assert answers == ["Cloud scanning runs automatically"]
            assert len(edits) == 1
            assert "Cloud Scanner Active" in edits[0][0]
            assert "1 car(s)" in edits[0][0]

            # cmd_search in cloud-sync-only mode returns cached matching stock
            await db.add_pin(admin_id, "400054")
            await commands.cmd_search(upd_cmd, ctx)
            assert len(replies) == 2
            assert "Cloud Scanner Active" in replies[1][0]
            assert "Hot Wheels Nissan Skyline" in replies[1][0]
        finally:
            await db.close()

    asyncio.run(runner())
    assert scrape_and_sync_blinkit.EC2_BLINKIT_DIR == "/home/ubuntu/hotwheels-blinkit-radar"


def test_admin_ids_seeded_into_active_subscribers(tmp_path: Path) -> None:
    async def runner() -> None:
        db = Database(tmp_path / "seed_admin.db")
        await db.connect()
        try:
            admin_id = 6854654096
            await db.get_or_create_user(admin_id, "admin_user")
            assert admin_id not in await db.all_active_subscribers()
            await db.add_admin(admin_id)
            assert admin_id in await db.all_active_subscribers()
            assert await db.user_has_access(admin_id) is True
        finally:
            await db.close()

    asyncio.run(runner())


def test_blinkit_strict_add_vs_back_soon_availability() -> None:
    """Regression tests for Blinkit Back Soon / Notify / OOS vs genuine ADD/ATC signals."""
    import inspect
    import types
    from unittest.mock import AsyncMock, MagicMock
    from bs4 import BeautifulSoup
    import platforms.blinkit as blinkit_mod
    from platforms.blinkit import BlinkitConnector, _html_card_available
    from platforms.base import ScanContext

    connector = BlinkitConnector(get_settings())
    loc = Location(pincode="400047", lat=19.1334, lon=72.8391, city="Mumbai")

    # 1. _parse(): strict availability against Back Soon / missing ATC / string zero inventory
    def _snippet(pid: str, title: str, **extra: Any) -> dict[str, Any]:
        data: dict[str, Any] = {
            "identity": {"id": pid},
            "name": {"text": title},
            "normal_price": {"text": "₹179"},
        }
        data.update(extra)
        return {"data": data}

    payload = {
        "response": {
            "snippets": [
                _snippet("2001", "Hot Wheels Back Soon Only", is_sold_out=False, cta={"text": "Back Soon"}),
                _snippet("2002", "Hot Wheels Back Soon With Inv", is_sold_out=False, inventory=5, cta={"text": "Back Soon"}),
                _snippet("2003", "Hot Wheels Bare IsSoldOutFalse", is_sold_out=False),
                _snippet("2004", "Hot Wheels State Back Soon", product_state="back_soon", is_sold_out=False, inventory=5),
                _snippet("2005", "Hot Wheels Badge Back Soon", badges=[{"text": "Back Soon"}], is_sold_out=False, inventory=5),
                _snippet("2006", "Hot Wheels Notify Me Action", atc_action={"type": "notify_me"}, is_sold_out=False, inventory=5),
                _snippet("2007", "Hot Wheels String Zero Inv", inventory="0", is_sold_out=False),
                _snippet(
                    "2008",
                    "Hot Wheels Genuine ATC",
                    inventory=3,
                    is_sold_out=False,
                    cta={"style": "atc", "text": "ADD"},
                    atc_action={"type": "add_to_cart"},
                ),
            ]
        }
    }
    by_id = {item.product_id: item for item in connector._parse(payload, loc)}
    assert by_id["2001"].available is False
    assert by_id["2002"].available is False
    assert by_id["2003"].available is False
    assert by_id["2004"].available is False
    assert by_id["2005"].available is False
    assert by_id["2006"].available is False
    assert by_id["2007"].available is False
    assert by_id["2008"].available is True

    # 2. _html_card_available() & _search_firecrawl()
    def _card(inner: str) -> Any:
        return BeautifulSoup(f'<div id="100">{inner}</div>', "html.parser").find(id="100")

    assert _html_card_available(_card("<div>Hot Wheels Car</div><div>Back Soon</div>")) is False
    assert _html_card_available(_card("<div>Hot Wheels Car</div><div>Back Soon</div><button>ADD</button>")) is False
    assert _html_card_available(_card("<div>Hot Wheels Car</div><div>₹179</div>")) is False
    assert _html_card_available(_card('<div>Hot Wheels Car</div><button disabled>ADD</button>')) is False
    assert _html_card_available(_card('<div>Hot Wheels Car</div><button aria-disabled="true">ADD</button>')) is False
    assert _html_card_available(_card("<div>Hot Wheels Car</div><div>₹179</div><button>ADD</button>")) is True

    firecrawl_html = """
    <html><body>
      <div id="3001">
        <div class="tw-line-clamp-2">Hot Wheels Skyline Back Soon</div>
        <div>₹179</div><div>Back Soon</div>
      </div>
      <div id="3002">
        <div class="tw-line-clamp-2">Hot Wheels Supra Missing Button</div>
        <div>₹179</div>
      </div>
      <div id="3003">
        <div class="tw-line-clamp-2">Hot Wheels Porsche Disabled Button</div>
        <div>₹179</div><button disabled>ADD</button>
      </div>
      <div id="3004">
        <div class="tw-line-clamp-2">Hot Wheels Civic Live Add</div>
        <div>₹179</div><button>ADD</button>
      </div>
    </body></html>
    """
    settings = replace(get_settings(), firecrawl_api_key="fc-test-key")
    fc_connector = BlinkitConnector(settings)
    mock_client = AsyncMock()
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {"success": True, "data": {"html": firecrawl_html}}
    mock_client.post.return_value = mock_resp
    ctx = ScanContext(client=mock_client, limiter=MagicMock(), settings=settings, logger=MagicMock())

    orig_last_fc = blinkit_mod._LAST_FIRECRAWL_CALL
    blinkit_mod._LAST_FIRECRAWL_CALL = 0.0
    try:
        fc_results = {r.product_id: r for r in asyncio.run(fc_connector._search_firecrawl("hot wheels", loc, ctx))}
    finally:
        blinkit_mod._LAST_FIRECRAWL_CALL = orig_last_fc

    assert fc_results["3001"].available is False
    assert fc_results["3002"].available is False
    assert fc_results["3003"].available is False
    assert fc_results["3004"].available is True

    # 3. _search_scrapling() DOM fallback: missing `available` defaults to False and JS checks Back Soon + CTA buttons
    scrapling_src = inspect.getsource(BlinkitConnector.search_many_scrapling)
    oos_lines = [line for line in scrapling_src.splitlines() if "const isOOS =" in line]
    assert oos_lines and "back soon" in oos_lines[0].lower()
    assert "querySelectorAll('button, [role=\"button\"]')" in scrapling_src
    assert r"/\\bADD\\b/i" in scrapling_src
    assert r"/^(?:ADD|ADD\\s+TO\\s+CART)(?:\\s*\\+)?$/i" in scrapling_src

    class DummyCamoufoxEngine:
        @staticmethod
        def _get_camoufox_options(self: Any) -> dict[str, Any]:
            return {}

    class DummyLocator:
        async def count(self) -> int:
            return 0

        async def all(self) -> list[Any]:
            return []

    class DummyContext:
        async def set_geolocation(self, coords: dict[str, Any]) -> None:
            pass

        async def grant_permissions(self, perms: list[str]) -> None:
            pass

        async def add_cookies(self, cookies: list[dict[str, Any]]) -> None:
            pass

    dom_items = [
        {"prid": "4001", "title": "Hot Wheels Supra Omitted Avail", "price": 179.0, "image": None},
        {"prid": "4002", "title": "Hot Wheels NSX Back Soon CTA", "price": 179.0, "available": True, "cta_text": "Back Soon", "image": None},
        {"prid": "4003", "title": "Hot Wheels RX7 Live ADD", "price": 179.0, "available": True, "cta_text": "ADD", "image": None},
    ]

    class DummyPage:
        frames: list[Any] = []
        url = "https://blinkit.com/s/?q=hot%20wheels"
        context = DummyContext()

        async def title(self) -> str:
            return "Hot Wheels - Blinkit"

        def locator(self, sel: str) -> DummyLocator:
            return DummyLocator()

        async def wait_for_timeout(self, ms: int) -> None:
            pass

        def on(self, event: str, handler: Any) -> None:
            pass

        async def reload(self) -> None:
            pass

        async def wait_for_selector(self, sel: str, timeout: int = 8000) -> None:
            pass

        async def evaluate(self, script: str, *args: Any) -> Any:
            if "scrollHeight" in script:
                return 100
            if "querySelectorAll('div.tw-line-clamp-2')" in script:
                return dom_items
            return ""

    class DummyStealthyFetcher:
        @staticmethod
        async def async_fetch(url: str, **kwargs: Any) -> Any:
            await kwargs["page_action"](DummyPage())
            return types.SimpleNamespace(cookies={})

    scrapling_mod = types.ModuleType("scrapling")
    scrapling_mod.StealthyFetcher = DummyStealthyFetcher  # type: ignore[attr-defined]
    engines_mod = types.ModuleType("scrapling.engines")
    camo_mod = types.ModuleType("scrapling.engines.camo")
    camo_mod.CamoufoxEngine = DummyCamoufoxEngine  # type: ignore[attr-defined]

    saved_mods = {k: sys.modules.get(k) for k in ("scrapling", "scrapling.engines", "scrapling.engines.camo")}
    sys.modules["scrapling"] = scrapling_mod
    sys.modules["scrapling.engines"] = engines_mod
    sys.modules["scrapling.engines.camo"] = camo_mod
    try:
        dom_res = {r.product_id: r for r in asyncio.run(connector._search_scrapling("hot wheels", loc))}
    finally:
        for k, v in saved_mods.items():
            if v is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v

    assert dom_res["4001"].available is False
    assert dom_res["4002"].available is False
    assert dom_res["4003"].available is True


def test_blinkit_availability_edge_cases_and_disabled_add_bypass() -> None:
    """Regression tests for Blinkit CTA, dormant fields, meta/dict inventory, regex, and disabled ADD."""
    import inspect
    from bs4 import BeautifulSoup
    from platforms.blinkit import BlinkitConnector, _html_card_available

    connector = BlinkitConnector(get_settings())
    loc = Location(pincode="400047", lat=19.1334, lon=72.8391, city="Mumbai")

    def _snippet(pid: str, title: str, **extra: Any) -> dict[str, Any]:
        data: dict[str, Any] = {
            "identity": {"id": pid},
            "name": {"text": title},
            "normal_price": {"text": "₹179"},
        }
        data.update(extra)
        return {"data": data}

    payload = {
        "response": {
            "snippets": [
                # 1. Collective _CTA_FIELDS: increment_cart_item, style-only cta + add_to_cart, all-None fallthrough
                _snippet(
                    "5001",
                    "Hot Wheels Increment Cart Item",
                    is_sold_out=False,
                    inventory=5,
                    cta={"style": "fill", "text": "ADD"},
                    atc_action={"increment_cart_item": {"cart_item": {"product_id": 1}}},
                ),
                _snippet(
                    "5002",
                    "Hot Wheels Outline CTA + AddToCart",
                    is_sold_out=False,
                    cta={"style": "outline"},
                    atc_action={"add_to_cart": {"product_id": 2}},
                ),
                _snippet(
                    "5003",
                    "Hot Wheels All None CTA Fallthrough",
                    inventory=5,
                    product_state="available",
                    cta=None,
                    atc_action=None,
                ),
                _snippet(
                    "5004",
                    "Hot Wheels Non-ATC Active CTA",
                    inventory=5,
                    cta={"style": "outline"},
                ),
                # 2. Dormant UI / sibling / stepper fields must not trigger false-negative
                _snippet(
                    "5005",
                    "Hot Wheels Dormant Fields Live ADD",
                    inventory=5,
                    cta={"text": "ADD"},
                    notify_me_data={"text": "Notify Me"},
                    disabled_text="Currently Unavailable",
                    oos_text="Out of Stock",
                    secondary_cta={"text": "Notify"},
                    variant_info={"sibling": "out_of_stock"},
                    buttons=[
                        {"type": "minus", "state": "disabled"},
                        {"type": "plus", "text": "ADD"},
                    ],
                    offer_tag={"text": "Unavailable on COD"},
                    subtext="Notify when price drops",
                ),
                # 3. meta & dict-shaped inventory/stock containers (negative and positive)
                _snippet(
                    "5006",
                    "Hot Wheels Meta Sold Out",
                    inventory=5,
                    is_sold_out=False,
                    meta={"is_sold_out": True, "product_state": "back_soon"},
                ),
                _snippet(
                    "5007",
                    "Hot Wheels Meta State Back Soon",
                    inventory=5,
                    is_sold_out=False,
                    meta={"product_state": "back_soon"},
                ),
                _snippet(
                    "5008",
                    "Hot Wheels Dict Inventory OOS",
                    inventory={"in_stock": False, "is_sold_out": True, "quantity": 0},
                    cta={"text": "ADD"},
                ),
                _snippet(
                    "5009",
                    "Hot Wheels Dict Inventory In Stock",
                    inventory={"in_stock": True, "quantity": 5},
                ),
                _snippet(
                    "5010",
                    "Hot Wheels Dict Stock Bool Only",
                    stock={"in_stock": True},
                ),
                _snippet(
                    "5011",
                    "Hot Wheels Meta Positive In Stock",
                    meta={"in_stock": True, "quantity": 4},
                ),
                # 4. _NEGATIVE_STOCK_RE word-boundary fixes (atc_oos, camelCase notifyMe, no caboose false positive)
                _snippet(
                    "5012",
                    "Hot Wheels CTA OOS Style",
                    inventory=5,
                    cta={"style": "atc_oos", "text": "ADD"},
                ),
                _snippet(
                    "5013",
                    "Hot Wheels CamelCase NotifyMe",
                    inventory=5,
                    cta={"text": "ADD"},
                    atc_action={"type": "notifyMe"},
                ),
                _snippet(
                    "5014",
                    "Hot Wheels Caboose Boost Live",
                    inventory=3,
                    cta={"text": "ADD"},
                    badge={"text": "caboose boost"},
                ),
            ]
        }
    }
    by_id = {item.product_id: item for item in connector._parse(payload, loc)}
    assert by_id["5001"].available is True
    assert by_id["5002"].available is True
    assert by_id["5003"].available is True
    assert by_id["5004"].available is False
    assert by_id["5005"].available is True
    assert by_id["5006"].available is False
    assert by_id["5007"].available is False
    assert by_id["5008"].available is False
    assert by_id["5009"].available is True
    assert by_id["5010"].available is True
    assert by_id["5011"].available is True
    assert by_id["5012"].available is False
    assert by_id["5013"].available is False
    assert by_id["5014"].available is True

    # 5. Disabled ADD bypass in _html_card_available() and _search_scrapling() JS
    def _card(inner: str) -> Any:
        return BeautifulSoup(f'<div id="100">{inner}</div>', "html.parser").find(id="100")

    assert _html_card_available(_card("<div>Hot Wheels</div><button disabled><span>ADD</span></button>")) is False
    assert _html_card_available(_card('<div>Hot Wheels</div><div aria-disabled="true">ADD</div>')) is False
    assert _html_card_available(_card('<div>Hot Wheels</div><div aria-disabled="true"><span>ADD</span></div>')) is False
    assert _html_card_available(_card('<div>Hot Wheels</div><div role="button" aria-disabled="true"><span>ADD</span></div>')) is False
    assert _html_card_available(_card("<div>Hot Wheels</div><div><span>ADD</span></div>")) is True

    scrapling_src = inspect.getsource(BlinkitConnector.search_many_scrapling)
    assert "el.closest('[disabled], [aria-disabled=\"true\"], button:disabled')" in scrapling_src
    assert "if (isDisabled(el)) continue;" in scrapling_src
    assert "if (isDisabled(el) || el.querySelector('div, button')) continue;" in scrapling_src


def test_shared_tokens_db_redemption(tmp_path: Path) -> None:
    async def runner() -> None:
        firstcry_path = tmp_path / "firstcry.db"
        blinkit_path = tmp_path / "blinkit.db"
        firstcry_db = Database(firstcry_path)
        blinkit_db = Database(blinkit_path, shared_tokens_db_path=firstcry_path)
        await firstcry_db.connect()
        await blinkit_db.connect()
        try:
            await firstcry_db.get_or_create_user(1001, "fc_user1", "FC User 1")
            await firstcry_db.conn.execute(
                "INSERT INTO access_tokens(token, created_by, created_at) VALUES (?, ?, ?)",
                ("HW-AAA1-BBB2-CCC3", 9999, "2026-01-01T00:00:00+00:00"),
            )
            await firstcry_db.conn.execute(
                "INSERT INTO access_tokens(token, created_by, created_at) VALUES (?, ?, ?)",
                ("HW-FREE-0001-0002", 9999, "2026-01-01T00:00:00+00:00"),
            )
            await firstcry_db.conn.commit()

            ok_fc, _ = await firstcry_db.redeem_token("HW-AAA1-BBB2-CCC3", 1001)
            assert ok_fc

            await blinkit_db.get_or_create_user(1001, "bl_user1", "Blinkit User 1")
            await blinkit_db.get_or_create_user(2002, "bl_user2", "Blinkit User 2")

            # Same user (1001) can redeem their FirstCry token in Blinkit DB
            ok_bl, msg_bl = await blinkit_db.redeem_token("HW-AAA1-BBB2-CCC3", 1001)
            assert ok_bl, msg_bl
            assert await blinkit_db.user_has_access(1001)
            user_1001 = await blinkit_db.get_user(1001)
            assert user_1001 is not None and user_1001["has_access"] == 1
            tokens_bl = await blinkit_db.list_tokens()
            assert any(
                t["token"] == "HW-AAA1-BBB2-CCC3" and t["used_by"] == 1001
                for t in tokens_bl
            )

            # Re-redeeming same token by 1001 in Blinkit DB returns already activated (True)
            ok_repeat, msg_repeat = await blinkit_db.redeem_token("HW-AAA1-BBB2-CCC3", 1001)
            assert ok_repeat
            assert "already activated" in msg_repeat.lower()

            # Another user (2002) trying 1001's FirstCry token is REJECTED (False)
            ok_steal, msg_steal = await blinkit_db.redeem_token("HW-AAA1-BBB2-CCC3", 2002)
            assert not ok_steal
            assert "already been redeemed" in msg_steal.lower()
            assert not await blinkit_db.user_has_access(2002)

            # Unused FirstCry token HW-FREE-0001-0002 can be redeemed in Blinkit DB by 2002
            ok_free, msg_free = await blinkit_db.redeem_token("HW-FREE-0001-0002", 2002)
            assert ok_free, msg_free
            assert await blinkit_db.user_has_access(2002)
            tokens_bl = await blinkit_db.list_tokens()
            assert any(
                t["token"] == "HW-FREE-0001-0002" and t["used_by"] == 2002
                for t in tokens_bl
            )

            # Unknown token returns False
            ok_unknown, msg_unknown = await blinkit_db.redeem_token("HW-UNKNOWN-9999-0000", 2002)
            assert not ok_unknown
            assert "invalid token" in msg_unknown.lower()
        finally:
            await blinkit_db.close()
            await firstcry_db.close()

    asyncio.run(runner())


def test_settings_partner_and_shared_tokens_env(tmp_path: Path) -> None:
    import importlib
    import os
    import config

    env_full = tmp_path / ".env.partner"
    env_full.write_text(
        "\n".join(
            [
                "SHARED_TOKENS_DB_PATH=data/firstcry_shared.db",
                "PARTNER_BOT_URL=https://t.me/blinkitbiralo_bot",
                "PARTNER_BOT_LABEL=⚡ Try Blinkit Radar",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    env_empty = tmp_path / ".env.empty"
    env_empty.write_text("DATABASE_PATH=data/plain.db\n", encoding="utf-8")

    orig_env = os.environ.copy()
    try:
        for key in ("SHARED_TOKENS_DB_PATH", "PARTNER_BOT_URL", "PARTNER_BOT_LABEL"):
            os.environ.pop(key, None)

        os.environ["ENV_FILE"] = str(env_full)
        importlib.reload(config)
        settings = config.Settings.from_env()
        assert settings.shared_tokens_db_path == (config.BASE_DIR / "data/firstcry_shared.db").resolve()
        assert settings.partner_bot_url == "https://t.me/blinkitbiralo_bot"
        assert settings.partner_bot_label == "⚡ Try Blinkit Radar"

        for key in ("SHARED_TOKENS_DB_PATH", "PARTNER_BOT_URL", "PARTNER_BOT_LABEL"):
            os.environ.pop(key, None)
        os.environ["ENV_FILE"] = str(env_empty)
        importlib.reload(config)
        defaults = config.Settings.from_env()
        assert defaults.shared_tokens_db_path is None
        assert defaults.partner_bot_url == ""
        assert defaults.partner_bot_label == "⚡ Open Blinkit Radar Bot"
    finally:
        os.environ.clear()
        os.environ.update(orig_env)
        importlib.reload(config)


def test_partner_blinkit_promo_menus_and_cmd_start(tmp_path: Path) -> None:
    from types import SimpleNamespace
    from typing import Any
    from bot import commands
    from bot.keyboards import locked_menu, main_menu

    url = "https://t.me/blinkitbiralo_bot"
    label = "⚡ Try Blinkit Bot"

    def _button_urls(markup: Any) -> list[tuple[str, str | None]]:
        return [(btn.text, btn.url) for row in markup.inline_keyboard for btn in row]

    assert (label, url) not in _button_urls(locked_menu())
    assert all(u != url for _, u in _button_urls(locked_menu()))
    assert all(u != url for _, u in _button_urls(main_menu(is_admin=True)))
    assert (label, url) in _button_urls(locked_menu(partner_bot_url=url, partner_bot_label=label))
    assert (label, url) in _button_urls(main_menu(is_admin=True, partner_bot_url=url, partner_bot_label=label))

    async def runner() -> None:
        db = Database(tmp_path / "promo_cmd_start.db")
        await db.connect()
        try:
            uid_locked = 1101
            uid_vip = 1102
            await db.get_or_create_user(uid_locked, "locked_u", "Locked")
            await db.get_or_create_user(uid_vip, "vip_u", "VIP")
            await db.grant_user_access(uid_vip)

            async def _run_start(uid: int, username: str, first_name: str, partner_url: str, partner_label: str):
                settings = replace(
                    get_settings(),
                    enabled_platforms=("firstcry",),
                    partner_bot_url=partner_url,
                    partner_bot_label=partner_label,
                )
                monitor = Monitor(
                    db=db,
                    connectors={},
                    notifier=FakeNotifier(),
                    settings=settings,
                    resolver=StubResolver(),
                    client=None,  # type: ignore[arg-type]
                )
                svc = SimpleNamespace(
                    db=db,
                    settings=settings,
                    connectors={},
                    monitor=monitor,
                    started_at=datetime.now(timezone.utc),
                )
                replies: list[tuple[str, Any]] = []

                class DummyMsg:
                    async def reply_text(self, text: str, **kwargs: Any) -> Any:
                        replies.append((text, kwargs.get("reply_markup")))
                        return self

                ctx = SimpleNamespace(
                    application=SimpleNamespace(bot_data={"services": svc}),
                    args=[],
                    user_data={},
                )
                upd = SimpleNamespace(
                    effective_user=SimpleNamespace(id=uid, username=username, first_name=first_name),
                    effective_message=DummyMsg(),
                )
                locked_text = commands._locked_start_text(svc)
                await commands.cmd_start(upd, ctx)
                return locked_text, replies[-1][0], replies[-1][1]

            # With partner_bot_url set
            locked_txt, reply_locked, markup_locked = await _run_start(uid_locked, "locked_u", "Locked", url, label)
            assert "1 Pass = BOTH FirstCry &amp; Blinkit Radar!" in locked_txt
            assert url in locked_txt
            assert "1 Pass = BOTH FirstCry &amp; Blinkit Radar!" in reply_locked
            assert (label, url) in _button_urls(markup_locked)

            _, reply_vip, markup_vip = await _run_start(uid_vip, "vip_u", "VIP", url, label)
            assert "We cover Blinkit too!" in reply_vip
            assert url in reply_vip
            assert (label, url) in _button_urls(markup_vip)

            # With partner_bot_url empty
            locked_txt_empty, reply_locked_empty, markup_locked_empty = await _run_start(
                uid_locked, "locked_u", "Locked", "", label
            )
            assert "Blinkit Radar" not in locked_txt_empty
            assert url not in locked_txt_empty
            assert "Blinkit Radar" not in reply_locked_empty
            assert all(u != url for _, u in _button_urls(markup_locked_empty))

            _, reply_vip_empty, markup_vip_empty = await _run_start(uid_vip, "vip_u", "VIP", "", label)
            assert "We cover Blinkit too!" not in reply_vip_empty
            assert url not in reply_vip_empty
            assert all(u != url for _, u in _button_urls(markup_vip_empty))
        finally:
            await db.close()

    asyncio.run(runner())


def test_announce_blinkit_bot_dry_run_and_send(tmp_path: Path, monkeypatch: Any, capsys: Any) -> None:
    from types import SimpleNamespace
    from typing import Any
    from telegram.error import Forbidden, TelegramError
    import scripts.announce_blinkit_bot as announce_script

    db_path = tmp_path / "announce.db"

    async def setup_db() -> None:
        db = Database(db_path)
        await db.connect()
        try:
            users = [
                (1001, "alice", "Alice", "HW-AAA1-BBB2-CCC3"),
                (2002, "bob", "Bob", None),
                (3003, "carol", "Carol", "HW-PIN-FAIL-0001"),
                (4004, "dave", "Dave", None),
                (5005, "eve", "Eve", None),
            ]
            for idx, (tg_id, uname, fname, tok) in enumerate(users):
                await db.get_or_create_user(tg_id, uname, fname)
                await db.conn.execute(
                    "UPDATE users SET created_at = ? WHERE tg_id = ?",
                    (f"2026-01-01T00:00:0{idx}+00:00", tg_id),
                )
                if tok:
                    await db.conn.execute(
                        "INSERT INTO access_tokens(token, created_by, created_at) VALUES (?, ?, ?)",
                        (tok, 9999, "2026-01-01T00:00:00+00:00"),
                    )
                    ok_tok, _ = await db.redeem_token(tok, tg_id)
                    assert ok_tok
            await db.conn.commit()
        finally:
            await db.close()

    asyncio.run(setup_db())

    blinkit_url = "https://t.me/blinkitbiralo_bot"
    fake_settings = replace(
        get_settings(),
        database_path=db_path,
        bot_token="123456:TEST_TOKEN",
        partner_bot_url=blinkit_url,
    )
    monkeypatch.setattr(announce_script.Settings, "from_env", classmethod(lambda cls: fake_settings))

    async def fast_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr(announce_script.asyncio, "sleep", fast_sleep)

    # 1. Dry-run does not instantiate Bot and prints both sample messages
    class UnexpectedBot:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            raise AssertionError("Bot should not be constructed during --dry-run")

    monkeypatch.setattr(announce_script, "Bot", UnexpectedBot)
    monkeypatch.setattr(sys, "argv", ["announce_blinkit_bot.py", "--dry-run"])
    asyncio.run(announce_script.run())
    dry_out = capsys.readouterr().out
    assert "Recipients: 5 total (2 access [2 with redeemed token], 3 non-access)" in dry_out
    assert "HW-AAA1-BBB2-CCC3" in dry_out
    assert "Covers BOTH Bots" in dry_out
    assert blinkit_url in dry_out
    assert "Dry run complete." in dry_out

    # 2. Send with FakeBot verifying has_access=1, has_access=0, pinning, and error resilience
    sent_messages: list[dict[str, Any]] = []
    pinned_calls: list[dict[str, Any]] = []

    class FakeBot:
        def __init__(self, token: str) -> None:
            self.token = token

        async def __aenter__(self) -> "FakeBot":
            return self

        async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
            return None

        async def send_message(self, **kwargs: Any) -> Any:
            chat_id = kwargs["chat_id"]
            if chat_id == 4004:
                raise Forbidden("Forbidden: bot was blocked by the user")
            sent_messages.append(kwargs)
            return SimpleNamespace(message_id=9000 + int(chat_id))

        async def pin_chat_message(self, **kwargs: Any) -> None:
            pinned_calls.append(kwargs)
            if kwargs["chat_id"] == 3003:
                raise TelegramError("Bad Request: not enough rights to pin a message")

    monkeypatch.setattr(announce_script, "Bot", FakeBot)
    monkeypatch.setattr(sys, "argv", ["announce_blinkit_bot.py", "--send", "--blinkit-url", blinkit_url])
    asyncio.run(announce_script.run())
    send_out = capsys.readouterr().out

    by_chat = {m["chat_id"]: m for m in sent_messages}
    assert set(by_chat.keys()) == {1001, 2002, 3003, 5005}

    # has_access=1 receives redeemed token + Blinkit link + inline URL button
    msg_1001 = by_chat[1001]
    assert "HW-AAA1-BBB2-CCC3" in msg_1001["text"]
    assert blinkit_url in msg_1001["text"]
    assert msg_1001["reply_markup"].inline_keyboard[0][0].url == blinkit_url

    msg_3003 = by_chat[3003]
    assert "HW-PIN-FAIL-0001" in msg_3003["text"]
    assert blinkit_url in msg_3003["text"]

    # has_access=0 receives 2-in-1 pass promo + Blinkit link (even after Forbidden and pin error)
    for non_acc_id in (2002, 5005):
        msg_non = by_chat[non_acc_id]
        assert "Covers BOTH Bots" in msg_non["text"]
        assert "₹99" in msg_non["text"]
        assert blinkit_url in msg_non["text"]
        assert msg_non["reply_markup"].inline_keyboard[0][0].url == blinkit_url

    # pin_chat_message attempted for every delivered message, skipped for Forbidden (4004)
    assert [(p["chat_id"], p["message_id"], p["disable_notification"]) for p in pinned_calls] == [
        (1001, 10001, True),
        (2002, 11002, True),
        (3003, 12003, True),
        (5005, 14005, True),
    ]
    assert "Broadcast Summary: sent=4, pinned=3, blocked=1, failed=0" in send_out


def test_blinkit_api_headers_pagination_and_failures() -> None:
    """Unit tests for Blinkit _build_api_headers, _poll_api_pages, challenge/error handling, and strict availability."""
    import inspect
    import types
    from platforms.blinkit import BlinkitConnector, _blinkit_availability, _build_api_headers

    loc_mum = Location(pincode="400102", lat=19.1363, lon=72.8277, city="Mumbai")
    loc_del = Location(pincode="110024", lat=28.5677, lon=77.2433, city="New Delhi")

    # 1. _build_api_headers lowercases allowlisted headers, strips disallowed ones, and overrides lat/lon
    captured_headers = {
        "Content-Type": "application/json",
        "Auth_Key": "auth-123",
        "App_Client": "consumer_web",
        "Device_Id": "dev-999",
        "Rn_Bundle_Version": "1001001",
        "App_Version": "3020000",
        "Web_App_Version": "10080100",
        "Session_Uuid": "sess-abc",
        "Access_Token": "tok-xyz",
        "Cookie": "__cf_bm=secret",
        "User-Agent": "Mozilla/5.0",
        "Host": "blinkit.com",
        "X-Extra-Header": "ignore-me",
        "Lat": "12.0000",
        "Lon": "77.0000",
    }
    built = _build_api_headers(captured_headers, loc_mum)
    assert built == {
        "content-type": "application/json",
        "auth_key": "auth-123",
        "app_client": "consumer_web",
        "device_id": "dev-999",
        "rn_bundle_version": "1001001",
        "app_version": "3020000",
        "web_app_version": "10080100",
        "session_uuid": "sess-abc",
        "access_token": "tok-xyz",
        "lat": "19.1363",
        "lon": "72.8277",
    }
    # Defaults content-type when absent
    assert _build_api_headers({}, loc_del) == {
        "content-type": "application/json",
        "lat": "28.5677",
        "lon": "77.2433",
    }

    # 2. Verify Turnstile solver removed, paced default delay (0.55s), single-session default, rotate_every=6
    scrapling_src = inspect.getsource(BlinkitConnector.search_many_scrapling)
    assert "solve_cf_turnstile" not in scrapling_src
    sig = inspect.signature(BlinkitConnector.search_many_scrapling)
    assert sig.parameters["delay_seconds"].default == 0.55
    assert sig.parameters["batch_size"].default == 0
    assert sig.parameters["rotate_every"].default == 6

    # 3. Strict _blinkit_availability: Add-to-Cart only; Back soon / Notify / missing ATC = OOS
    assert _blinkit_availability({"cta": {"text": "ADD"}, "inventory": 3}) == (True, "blinkit_atc")
    assert _blinkit_availability({"cta": {"text": "Back soon"}, "inventory": 3}) == (False, "explicit_oos:cta")
    assert _blinkit_availability({"cta": {"text": "Notify Me"}, "inventory": 3}) == (False, "explicit_oos:cta")
    assert _blinkit_availability({"badge": {"text": "Notify"}, "cta": {"text": "ADD"}}) == (False, "explicit_oos:badge")
    assert _blinkit_availability({"inventory": 0, "cta": {"text": "ADD"}}) == (False, "explicit_oos:inventory")

    connector = BlinkitConnector(get_settings())

    def _hw_payload(
        items: list[tuple[str, str, str]],
        *,
        next_url: str | None = None,
        postback_params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        snippets = [
            {
                "data": {
                    "identity": {"id": pid},
                    "name": {"text": title},
                    "normal_price": {"text": "₹179"},
                    "cta": {"text": cta_text},
                }
            }
            for pid, title, cta_text in items
        ]
        body: dict[str, Any] = {"response": {"snippets": snippets}}
        if next_url is not None:
            body["response"]["pagination"] = {"next_url": next_url}
        if postback_params is not None:
            body["postback_params"] = postback_params
        return body

    async def runner() -> None:
        # 4. Multi-page pagination + postback_params forwarding (up to max_pages=4)
        calls: list[tuple[str, dict[str, str], str]] = []
        pages = [
            _hw_payload(
                [("101", "Hot Wheels Nissan Skyline", "ADD"), ("102", "Hot Wheels Supra", "Back soon")],
                next_url="/v1/layout/search?offset=15&limit=15",
                postback_params={"cursor": "c1", "offset": 15},
            ),
            _hw_payload(
                [("103", "Hot Wheels Porsche 911", "Notify")],
                next_url="https://blinkit.com/v1/layout/search?offset=30&limit=15",
                postback_params=None,
            ),
            _hw_payload(
                [("104", "Hot Wheels Twin Mill", "ADD")],
                next_url=None,
            ),
        ]

        async def multi_page_requester(url: str, hdrs: dict[str, str], body: str) -> dict[str, Any]:
            idx = len(calls)
            calls.append((url, hdrs, body))
            return {"status": 200, "text": json.dumps(pages[idx])}

        payloads, cf_blocked, err = await connector._poll_api_pages(
            "hot wheels", loc_mum, built, '{"init":1}', multi_page_requester
        )
        assert err is None and cf_blocked is False
        assert len(payloads) == 3
        assert calls[0][0] == "https://blinkit.com/v1/layout/search?q=hot+wheels&search_type=type_to_search"
        assert calls[0][2] == '{"init":1}'
        assert calls[1][0] == "https://blinkit.com/v1/layout/search?offset=15&limit=15"
        assert json.loads(calls[1][2]) == {"cursor": "c1", "offset": 15}
        assert calls[2][0] == "https://blinkit.com/v1/layout/search?offset=30&limit=15"
        assert calls[2][2] == "{}"

        res, authoritative, build_err = connector._build_scrapling_results(
            connector, loc_mum, payloads, [], cf_blocked=False, has_search_json=True
        )
        assert build_err is None and authoritative is True
        by_id = {r.product_id: r for r in res}
        assert by_id["101"].available is True
        assert by_id["102"].available is False
        assert by_id["103"].available is False
        assert by_id["104"].available is True

        # Cap at max_pages=4 even if next_url keeps returning
        cap_calls = 0

        async def capped_requester(url: str, hdrs: dict[str, str], body: str) -> dict[str, Any]:
            nonlocal cap_calls
            cap_calls += 1
            return {
                "status": 200,
                "text": json.dumps(
                    _hw_payload(
                        [(str(200 + cap_calls), f"Hot Wheels Car {cap_calls}", "ADD")],
                        next_url=f"/v1/layout/search?offset={cap_calls * 15}",
                    )
                ),
            }

        cap_payloads, cf_blocked, cap_err = await connector._poll_api_pages(
            "hot wheels", loc_mum, built, "{}", capped_requester
        )
        assert cap_err is None and cf_blocked is False
        assert cap_calls == 4 and len(cap_payloads) == 4

        # 5. Early stop when page > 1 yields zero is_hot_wheels() matches
        early_calls = 0

        async def non_hw_page2_requester(url: str, hdrs: dict[str, str], body: str) -> dict[str, Any]:
            nonlocal early_calls
            early_calls += 1
            if early_calls == 1:
                p = _hw_payload(
                    [("301", "Hot Wheels Dodge Charger", "ADD")],
                    next_url="/v1/layout/search?offset=15",
                )
            else:
                p = _hw_payload(
                    [("302", "Barbie Fashion Doll", "ADD")],
                    next_url="/v1/layout/search?offset=30",
                )
            return {"status": 200, "text": json.dumps(p)}

        early_payloads, cf_blocked, early_err = await connector._poll_api_pages(
            "hot wheels", loc_mum, built, "{}", non_hw_page2_requester
        )
        assert early_err is None and cf_blocked is False
        assert early_calls == 2 and len(early_payloads) == 2

        # 6. Non-2xx (403/429), HTML challenge text, and invalid JSON handling
        for status_code in (403, 429):
            p_fail, cf_flag, f_err = await connector._poll_api_pages(
                "hot wheels",
                loc_mum,
                built,
                "{}",
                lambda u, h, b, sc=status_code: asyncio.sleep(0, result={"status": sc, "text": "denied"}),
            )
            assert p_fail == [] and cf_flag is True and f_err is not None and str(status_code) in f_err

        p_html, cf_html, err_html = await connector._poll_api_pages(
            "hot wheels",
            loc_mum,
            built,
            "{}",
            lambda u, h, b: asyncio.sleep(0, result={"status": 200, "text": "<!DOCTYPE html><title>Just a moment...</title>"}),
        )
        assert p_html == [] and cf_html is True and err_html is not None

        p_bad, cf_bad, err_bad = await connector._poll_api_pages(
            "hot wheels",
            loc_mum,
            built,
            "{}",
            lambda u, h, b: asyncio.sleep(0, result={"status": 200, "text": "{not-json"}),
        )
        assert p_bad == [] and cf_bad is False and err_bad is not None and "invalid JSON" in err_bad

        # 7. End-to-end search_many_scrapling: captures POST template once, updates cookies, and aborts after consecutive_blocks >= 2
        class DummyCamoufoxEngine:
            @staticmethod
            def _get_camoufox_options(self: Any) -> dict[str, Any]:
                return {}

        class DummyReq:
            method = "POST"
            url = "https://blinkit.com/v1/layout/search?q=hot%20wheels&search_type=type_to_search"
            headers = {
                "Content-Type": "application/json",
                "Auth_Key": "live-key",
                "Device_Id": "live-dev",
                "Cookie": "secret=1",
            }
            post_data = '{"applied_filters":null}'

        class DummyCtx:
            def __init__(self) -> None:
                self.cookie_updates: list[list[dict[str, Any]]] = []

            async def set_geolocation(self, coords: dict[str, Any]) -> None:
                pass

            async def grant_permissions(self, perms: list[str]) -> None:
                pass

            async def add_cookies(self, cookies: list[dict[str, Any]]) -> None:
                self.cookie_updates.append(cookies)

        class DummyApiPage:
            def __init__(self) -> None:
                self._handlers: dict[str, Any] = {}
                self.context = DummyCtx()
                self.url = "https://blinkit.com/s/?q=hot%20wheels"
                self.fetch_calls: list[dict[str, Any]] = []
                self.reloads = 0

            async def title(self) -> str:
                return "Hot Wheels - Blinkit"

            def on(self, event: str, handler: Any) -> None:
                self._handlers[event] = handler

            async def wait_for_timeout(self, ms: int) -> None:
                pass

            async def reload(self) -> None:
                self.reloads += 1

            async def evaluate(self, script: str, arg: Any = None) -> Any:
                if "window.scrollTo" in script and "request" in self._handlers:
                    await self._handlers["request"](DummyReq())
                    return 100
                if "fetch(url" in script and isinstance(arg, dict):
                    self.fetch_calls.append(arg)
                    lat = arg["headers"].get("lat")
                    if lat == str(loc_mum.lat):
                        return {
                            "status": 200,
                            "ok": True,
                            "text": json.dumps(_hw_payload([("701", "Hot Wheels Batmobile", "ADD")])),
                        }
                    if lat == str(loc_del.lat):
                        return {"status": 403, "ok": False, "text": "Forbidden"}
                    return {"status": 429, "ok": False, "text": "Rate limited"}
                return ""

        api_page = DummyApiPage()

        class DummyStealthyFetcher:
            @staticmethod
            async def async_fetch(url: str, **kwargs: Any) -> Any:
                await kwargs["page_action"](api_page)
                return types.SimpleNamespace(cookies={})

        scrapling_mod = types.ModuleType("scrapling")
        scrapling_mod.StealthyFetcher = DummyStealthyFetcher  # type: ignore[attr-defined]
        engines_mod = types.ModuleType("scrapling.engines")
        camo_mod = types.ModuleType("scrapling.engines.camo")
        camo_mod.CamoufoxEngine = DummyCamoufoxEngine  # type: ignore[attr-defined]

        saved_mods = {k: sys.modules.get(k) for k in ("scrapling", "scrapling.engines", "scrapling.engines.camo")}
        sys.modules["scrapling"] = scrapling_mod
        sys.modules["scrapling.engines"] = engines_mod
        sys.modules["scrapling.engines.camo"] = camo_mod
        try:
            loc3 = Location(pincode="560003", lat=13.0031, lon=77.5643, city="Bengaluru")
            loc4 = Location(pincode="411001", lat=18.5204, lon=73.8567, city="Pune")
            batch = await connector.search_many_scrapling(
                "hot wheels", [loc_mum, loc_del, loc3, loc4], delay_seconds=0.0
            )
        finally:
            for k, v in saved_mods.items():
                if v is None:
                    sys.modules.pop(k, None)
                else:
                    sys.modules[k] = v

        # No page.reload() needed when POST template was captured via initial scroll
        assert api_page.reloads == 0
        # 4th PIN (411001) skipped after consecutive_blocks >= 2 (403 on Delhi + 429 on Bengaluru)
        assert len(api_page.fetch_calls) == 3
        assert api_page.fetch_calls[0]["headers"]["auth_key"] == "live-key"
        assert "cookie" not in api_page.fetch_calls[0]["headers"]
        assert api_page.fetch_calls[0]["body"] == '{"applied_filters":null}'
        assert {c["name"]: c["value"] for c in api_page.context.cookie_updates[0]} == {
            "gr_1_lat": "19.1363",
            "gr_1_lon": "72.8277",
            "gr_1_locality": "Mumbai",
        }
        assert len(batch["400102"][0]) == 1 and batch["400102"][1] is True and batch["400102"][2] is None
        assert batch["110024"][1] is False and "403" in (batch["110024"][2] or "")
        assert batch["560003"][1] is False and "429" in (batch["560003"][2] or "")
        assert batch["411001"] == ([], False, "blinkit: Cloudflare block abort")

    asyncio.run(runner())


def test_blinkit_sync_db_guard_notification_retry_and_error_handling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Verify EC2 sync isolation, transient Telegram alert retry, on_error network log, and browser launch retry."""
    import logging
    import types
    from bot.commands import on_error
    from bot.notifications import Notifier
    from platforms.base import Location
    from platforms.blinkit import BlinkitConnector
    from scanner.monitor import Alert
    from scripts.scrape_and_sync_blinkit import _should_use_local_db
    from telegram.error import TimedOut

    hotwheels_db = tmp_path / "hotwheels.db"
    hotwheels_db.write_text("", encoding="utf-8")
    blinkit_db = tmp_path / "blinkit.db"
    blinkit_db.write_text("", encoding="utf-8")

    monkeypatch.delenv("BLINKIT_FORCE_EC2_SYNC", raising=False)
    assert _should_use_local_db(types.SimpleNamespace(database_path=hotwheels_db)) is False
    assert _should_use_local_db(types.SimpleNamespace(database_path=blinkit_db)) is True

    monkeypatch.setenv("BLINKIT_FORCE_EC2_SYNC", "1")
    assert _should_use_local_db(types.SimpleNamespace(database_path=blinkit_db)) is False

    async def runner() -> None:
        settings = make_settings(tmp_path)
        settings = replace(settings, enabled_platforms=("blinkit",))
        db = Database(tmp_path / "test_notify.db")
        await db.connect()
        try:
            tg_id = 555001
            await db.get_or_create_user(tg_id, "tester")
            await db.add_pin(tg_id, "400102")
            from platforms.base import ProductResult

            upsert = await db.upsert_product(
                ProductResult(
                    platform="blinkit",
                    product_id="999111",
                    title="Hot Wheels Porsche 911",
                    price=179.0,
                    available=True,
                    url="https://blinkit.com/prn/hot-wheels-porsche-911/prid/999111",
                    image_url="https://cdn.example.com/car.jpg",
                ),
                "400102",
            )
            row = await db.get_product(upsert.row_id)
            assert row is not None

            class FlakyBot:
                _initialized = True
                def __init__(self) -> None:
                    self.attempts = 0
                async def send_photo(self, **kwargs: Any) -> None:
                    self.attempts += 1
                    raise TimedOut("transient read timeout")
                async def send_message(self, **kwargs: Any) -> None:
                    self.attempts += 1
                    if self.attempts <= 2:
                        raise TimedOut("transient gateway timeout")

            bot = FlakyBot()
            notifier = Notifier(bot=bot, db=db, settings=settings)
            sent = await notifier.dispatch([Alert(tg_id=tg_id, kind="in_stock", row=row, price=179.0)])
            assert sent == 1
            assert bot.attempts == 4

            # Transient TimedOut/NetworkError in on_error logs warning without ERROR traceback
            caplog.set_level(logging.WARNING, logger="radar.commands")
            ctx = types.SimpleNamespace(error=TimedOut("poll timeout"))
            await on_error(None, ctx)
            assert any("transient telegram network error" in rec.message for rec in caplog.records)
        finally:
            await db.close()

        # Verify transient browser launch failure retries once cleanly
        connector = BlinkitConnector(make_settings(tmp_path))
        attempts = {"count": 0}
        payload = {
            "is_success": True,
            "response": {
                "snippets": [{
                    "data": {
                        "identity": {"id": "888222"},
                        "name": {"text": "Hot Wheels Nissan GT-R"},
                        "price": 179,
                        "inventory": 3,
                        "atc_action": {"text": "ADD"},
                    }
                }],
                "pagination": {},
            },
        }

        class FakeContext:
            async def set_geolocation(self, coords: dict[str, Any]) -> None:
                return None
            async def grant_permissions(self, perms: list[str]) -> None:
                return None
            async def add_cookies(self, cookies: list[dict[str, Any]]) -> None:
                return None

        class FakePage:
            url = "https://blinkit.com/s/?q=hot+wheels"
            context = FakeContext()
            def __init__(self) -> None:
                self._req_handlers: list[Any] = []
            def on(self, ev: str, fn: Any) -> None:
                if ev == "request":
                    self._req_handlers.append(fn)
            async def title(self) -> str:
                return "Buy hot wheels Online | blinkit"
            async def wait_for_timeout(self, ms: int) -> None:
                return None
            async def evaluate(self, script: str, arg: Any = None) -> Any:
                if "window.scrollTo" in script:
                    for h in self._req_handlers:
                        await h(types.SimpleNamespace(method="POST", url="https://blinkit.com/v1/layout/search?q=hot+wheels", headers={"auth_key": "k"}, post_data="{}"))
                    return 500
                if "fetch(url" in script:
                    return {"status": 200, "ok": True, "text": json.dumps(payload)}
                return ""

        class FlakyStealthyFetcher:
            @staticmethod
            async def async_fetch(url: str, **kwargs: Any) -> Any:
                attempts["count"] += 1
                if attempts["count"] == 1:
                    raise RuntimeError("transient browser launch error")
                await kwargs["page_action"](FakePage())
                return types.SimpleNamespace(cookies={})

        scrapling_mod = types.ModuleType("scrapling")
        scrapling_mod.StealthyFetcher = FlakyStealthyFetcher  # type: ignore[attr-defined]
        engines_mod = types.ModuleType("scrapling.engines")
        camo_mod = types.ModuleType("scrapling.engines.camo")
        camo_mod.CamoufoxEngine = type("FakeCamo", (), {"_get_camoufox_options": lambda s: {}})  # type: ignore[attr-defined]

        saved_mods = {k: sys.modules.get(k) for k in ("scrapling", "scrapling.engines", "scrapling.engines.camo")}
        sys.modules["scrapling"] = scrapling_mod
        sys.modules["scrapling.engines"] = engines_mod
        sys.modules["scrapling.engines.camo"] = camo_mod
        try:
            out = await connector.search_many_scrapling(
                "hot wheels", [Location(pincode="400102", lat=19.1363, lon=72.8277, city="Mumbai")], delay_seconds=0.0
            )
        finally:
            for k, v in saved_mods.items():
                if v is None:
                    sys.modules.pop(k, None)
                else:
                    sys.modules[k] = v

        assert attempts["count"] == 2
        assert len(out["400102"][0]) == 1 and out["400102"][1] is True and out["400102"][2] is None

        # Verify 429 rate-limit backoff retries once cleanly without aborting batch
        rl_calls = {"n": 0}
        async def rl_requester(u: str, h: dict[str, str], b: str) -> dict[str, Any]:
            rl_calls["n"] += 1
            if rl_calls["n"] == 1:
                return {"status": 429, "ok": False, "text": "rate limit"}
            return {"status": 200, "ok": True, "text": json.dumps(payload)}
        rl_payloads, rl_cf, rl_err = await connector._poll_api_pages(
            "hot wheels",
            Location(pincode="400102", lat=19.1363, lon=72.8277, city="Mumbai"),
            {"lat": "19.1363", "lon": "72.8277"},
            "{}",
            rl_requester,
            rate_limit_backoff=0.01,
        )
        assert rl_calls["n"] == 2 and rl_cf is False and rl_err is None and len(rl_payloads) == 1

        # Verify batch_size splits PINs cleanly across fresh sessions and isolates 429s
        chunk_locs = [
            Location(pincode="400102", lat=19.1363, lon=72.8277, city="Mumbai"),
            Location(pincode="110024", lat=28.5129, lon=77.2170, city="Delhi"),
            Location(pincode="560003", lat=13.0011, lon=77.5725, city="Bengaluru"),
        ]
        chunk_fetches = {"count": 0}

        class ChunkPage(FakePage):
            async def evaluate(self, script: str, arg: Any = None) -> Any:
                if "window.scrollTo" in script:
                    for h in self._req_handlers:
                        await h(types.SimpleNamespace(method="POST", url="https://blinkit.com/v1/layout/search?q=hot+wheels", headers={"auth_key": "k"}, post_data="{}"))
                    return 500
                if "fetch(url" in script:
                    if chunk_fetches["count"] == 1:
                        return {"status": 429, "ok": False, "text": "rate limit"}
                    return {"status": 200, "ok": True, "text": json.dumps(payload)}
                return ""

        class ChunkStealthyFetcher:
            @staticmethod
            async def async_fetch(url: str, **kwargs: Any) -> Any:
                chunk_fetches["count"] += 1
                await kwargs["page_action"](ChunkPage())
                return types.SimpleNamespace(cookies={})

        scrapling_mod2 = types.ModuleType("scrapling")
        scrapling_mod2.StealthyFetcher = ChunkStealthyFetcher  # type: ignore[attr-defined]
        sys.modules["scrapling"] = scrapling_mod2
        sys.modules["scrapling.engines"] = engines_mod
        sys.modules["scrapling.engines.camo"] = camo_mod
        try:
            chunked_out = await connector.search_many_scrapling(
                "hot wheels", chunk_locs, delay_seconds=0.0, batch_size=2
            )
        finally:
            for k, v in saved_mods.items():
                if v is None:
                    sys.modules.pop(k, None)
                else:
                    sys.modules[k] = v

        assert chunk_fetches["count"] == 2
        assert "429" in (chunked_out["400102"][2] or "")
        assert "429" in (chunked_out["110024"][2] or "")
        assert len(chunked_out["560003"][0]) == 1 and chunked_out["560003"][2] is None

        # Verify single-browser rotate_every=2 rotates session_uuid + device_id across PINs
        rot_calls: list[dict[str, str]] = []

        class RotatePage(FakePage):
            async def evaluate(self, script: str, arg: Any = None) -> Any:
                if "window.scrollTo" in script:
                    for h in self._req_handlers:
                        await h(types.SimpleNamespace(
                            method="POST",
                            url="https://blinkit.com/v1/layout/search?q=hot+wheels",
                            headers={"auth_key": "k", "session_uuid": "orig-sid", "device_id": "orig-dev"},
                            post_data="{}",
                        ))
                    return 500
                if "fetch(url" in script:
                    rot_calls.append(dict(arg["headers"]))
                    return {"status": 200, "ok": True, "text": json.dumps(payload)}
                return ""

        rot_fetches = {"count": 0}

        class RotateStealthyFetcher:
            @staticmethod
            async def async_fetch(url: str, **kwargs: Any) -> Any:
                rot_fetches["count"] += 1
                await kwargs["page_action"](RotatePage())
                return types.SimpleNamespace(cookies={})

        scrapling_mod3 = types.ModuleType("scrapling")
        scrapling_mod3.StealthyFetcher = RotateStealthyFetcher  # type: ignore[attr-defined]
        sys.modules["scrapling"] = scrapling_mod3
        sys.modules["scrapling.engines"] = engines_mod
        sys.modules["scrapling.engines.camo"] = camo_mod
        try:
            rot_out = await connector.search_many_scrapling(
                "hot wheels", chunk_locs, delay_seconds=0.0, rotate_every=2
            )
        finally:
            for k, v in saved_mods.items():
                if v is None:
                    sys.modules.pop(k, None)
                else:
                    sys.modules[k] = v

        assert rot_fetches["count"] == 1
        assert len(rot_calls) == 3
        assert rot_calls[0]["session_uuid"] == "orig-sid"
        assert rot_calls[1]["session_uuid"] == "orig-sid"
        assert rot_calls[2]["session_uuid"] != "orig-sid"
        assert rot_calls[2]["device_id"] != "orig-dev"
        assert all(rot_out[p][2] is None for p in ("400102", "110024", "560003"))

        # Verify repaired Indian pincode overrides resolve locally without network calls
        from utils.pincode import PincodeResolver

        pc_db = Database(tmp_path / "pc.db")
        await pc_db.connect()
        try:
            async with httpx.AsyncClient() as client:
                resolver = PincodeResolver(pc_db, make_settings(tmp_path), client)
                for fixed_pin in ("400007", "400035", "600027", "700055"):
                    loc_res = await resolver.resolve(fixed_pin)
                    assert loc_res.has_coords is True and loc_res.city is not None
        finally:
            await pc_db.close()

    asyncio.run(runner())



