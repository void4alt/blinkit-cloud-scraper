# Hot Wheels India Stock Radar

Telegram bot that watches Indian quick-commerce and shopping platforms for Hot
Wheels products at **your** PIN codes and pings you when something is actually
buyable. Built as a modular, asynchronous Python service with SQLite, honest
per-platform status reporting and duplicate-free alerts.

> **Read this first:** none of Blinkit, Zepto, Swiggy Instamart or FirstCry
> publishes a public, documented stock API. The connectors use the same
> unauthenticated JSON/HTML endpoints their own web apps use, with your own
> session cookies when required. They are labelled **beta** or **needs_config**
> — never **live** until you verify them against a real product at your PIN.
> If a store blocks the request, the radar reports the failure and keeps the
> other stores running. It never invents stock.

---

## What works out of the box

| Capability | Status |
|---|---|
| Telegram bot, all commands, inline buttons | ✅ working |
| PIN management per user (unlimited users) | ✅ working |
| SQLite persistence, restart-safe | ✅ working |
| Duplicate-notification prevention (per product + platform + PIN) | ✅ tested |
| Restock detection and price-drop alerts | ✅ tested |
| Per-PIN availability isolation | ✅ tested |
| Hot Wheels product matcher | ✅ tested |
| Background scheduler, retries, graceful shutdown | ✅ working |
| Mock store end-to-end demo | ✅ tested |
| Blinkit / Zepto / Instamart connectors | 🟡 beta — real endpoints, often need cookies/outlet |
| FirstCry connector | 🟠 needs_config — bot-protected, needs a browser cookie |
| Product purchase links | ✅ API-returned URLs marked **BUY NOW**; derived routes marked *unverified*; store search page always included |

The test suite (`pytest`) covers matching, database episodes, duplicate
suppression, restock alerts, per-PIN separation, price drops and message
rendering. Real-store stock detection **must be verified by you** with
`scripts/probe.py` and a PIN in a serviceable area.

---

## Project layout

```
hotwheels-radar/
├── main.py                     # entrypoint, post_init/post_shutdown wiring
├── config.py                   # env-driven settings
├── database.py                 # SQLite schema + all queries
├── requirements.txt
├── requirements-dev.txt
├── .env.example
├── pytest.ini
│
├── bot/
│   ├── services.py             # shared runtime dependencies
│   ├── handlers.py             # handler registration
│   ├── commands.py             # user + admin commands, callbacks
│   ├── keyboards.py            # inline keyboards / pagination
│   └── notifications.py        # alert rendering + delivery + dedupe
│
├── platforms/
│   ├── base.py                 # connector contract
│   ├── blinkit.py
│   ├── zepto.py
│   ├── instamart.py
│   ├── firstcry.py
│   ├── mock.py                 # offline fixture store (tests/demos)
│   └── __init__.py             # registry
│
├── scanner/
│   ├── monitor.py              # pins × platforms scan engine
│   ├── product_matcher.py      # Hot Wheels detection
│   ├── availability.py         # normalisation helpers
│   └── scheduler.py            # background loop
│
├── utils/
│   ├── helpers.py              # HTTP retry, rate limiter, formatting
│   ├── logger.py
│   ├── pincode.py              # PIN -> lat/lon with cache
│   └── errors.py
│
├── data/
│   ├── hotwheels.db            # created at runtime
│   ├── mock_feed.json
│   └── pincode_overrides.json
│
├── scripts/probe.py            # connector diagnostics
└── tests/test_core.py
```

---

## 1. Install

Requires **Python 3.9+** (tested on 3.9.6) and a Telegram account.

```bash
cd ~/Desktop/"telegram bot"/hotwheels-radar

python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
pip install -r requirements-dev.txt   # only needed for tests
```

## 2. Create the bot

1. Open Telegram → **@BotFather** → `/newbot` → pick a name and username.
2. Copy the token.
3. Get your numeric Telegram id from **@userinfobot**.
4. Create the config:

```bash
cp .env.example .env
```

Edit `.env`:

```env
TELEGRAM_BOT_TOKEN=123456789:AA...
ADMIN_USER_ID=123456789
SCAN_INTERVAL=300
```

`ADMIN_USER_ID` accepts a comma-separated list. All sensitive values stay in
`.env` (git-ignored); nothing is hardcoded.

## 3. Run

```bash
source .venv/bin/activate
python main.py
```

You should see `radar online` in the console and a DM from the bot. Open the
chat, send `/start`, then:

```
/addpin 400104
/scan
```

The scheduler scans every `SCAN_INTERVAL` seconds (± jitter). Leave it running
in a terminal, `tmux`, or a systemd service (example below).

## 4. Verify a real store before trusting it

```bash
python scripts/probe.py 400104
```

This prints, for each connector, either the real listings it parsed or the
exact failure. Nothing is written and no Telegram messages are sent.

- If you get **HTTP 403 / 401 / 202**: the store wants your browser session.
  Set the matching `*_COOKIES` value in `.env` and re-run.
- If you get **0 listings** but the store's website shows stock: the endpoint
  shape probably changed. The connector is deliberately conservative — it will
  not guess. Check the status in `/platforms` and update the parser.
- If you get **location errors**: add your PIN to
  `data/pincode_overrides.json` (lat/lon are required by Blinkit/Zepto/
  Instamart) or keep `ENABLE_GEOCODING=true` and let Nominatim resolve it.

### Getting session cookies (only if a store requires them)

1. Log in to the store website in your browser, set your delivery location to
   the PIN you monitor.
2. DevTools → Network → any API request → Request Headers → copy the full
   `Cookie` header.
3. Paste it into `.env` as one line, e.g. `ZEPTO_COOKIES=zp_token=...; ...`.
4. Restart the bot. Cookies expire — refresh them if you start seeing 401/403.

Cookies are your own session; never commit them or share them. The radar does
not bypass logins, CAPTCHAs or access controls, and does not use headless
browsers to defeat bot protection.

---

## Commands

### Users

| Command | What it does |
|---|---|
| `/start` | Register, show quick actions |
| `/help` | Instructions |
| `/addpin 400104 [label]` | Monitor a PIN (also: just send `400104`) |
| `/removepin 400104` | Stop monitoring a PIN |
| `/listpins` | List PINs, tap to remove |
| `/scan` | Scan your PINs now (45s cooldown) |
| `/search hot wheels` | Live search at your first PIN |
| `/available` | In-stock Hot Wheels, paginated |
| `/history` | Everything detected for your PINs |
| `/platforms` | Connector status, last OK/error |
| `/settings` | Toggle alerts, price drops, images |
| `/status` | Uptime, last scan per store |
| `/stop` / `/resume` | Pause / resume alerts |

### Admin (IDs in `ADMIN_USER_ID`)

| Command | What it does |
|---|---|
| `/broadcast text` | Message every registered user |
| `/users` | Users, PIN counts, alert state |
| `/stats` | Totals (users, products, alerts, scans) |
| `/scanall` | Full scan across every configured PIN |
| `/logs` | Recent scan errors |
| `/maintenance on\|off` | Pause/resume scheduled scans |

---

## How duplicate prevention works

Every product is stored per `(platform, product_id, pin_code)` with an
`episode` counter:

| Event | Transition | Alert? |
|---|---|---|
| First time seen in stock | `new`, episode 1 | ✅ once per subscriber |
| Still in stock next scan | `none` | ❌ |
| Disappears from results | `went_oos` | ❌ |
| Comes back | `restocked`, episode +1 | ✅ new alert |
| Price falls ≥ `PRICE_DROP_PERCENT` | `price_drop` | ✅ once per price |
| Same car at another PIN | separate row | ✅ separate alert |

The `notifications` table has `UNIQUE(tg_id, product_row_id, episode, kind)`,
so even a race or a restart cannot send the same alert twice for the same
episode. If Telegram delivery fails, the reservation is released so it can be
retried later.

`/available` and `/history` are filtered to the PINs **you** added. A product
available in 400104 is never shown as available in 400064.

---

## Product matching

Positive patterns: `Hot Wheels`, `Hotwheels`, `Hot-Wheels`, `Hot_Wheels`,
`Mattel Hot Wheels`. Negative filters remove apparel, bags, stationery,
stickers, posters and "compatible/replacement" third-party listings, so a
random die-cast car or a Hot Wheels T-shirt is not treated as a car. Track
sets, 5/10 packs, Premium, Car Culture, Boulevard and Monster Trucks all match.

---

## Mock mode (safe end-to-end demo)

Prove the whole pipeline — scan → SQLite → Telegram — without touching a store:

```env
ENABLE_MOCK_PLATFORM=true
ENABLED_PLATFORMS=blinkit,zepto,instamart,firstcry,mock
```

`data/mock_feed.json` ships with three products. Edit `available` /
`unavailable_pins`, restart or wait for the next cycle, and watch one alert per
new episode. The mock store is always labelled `test_only` in `/platforms`.

---

## Tests

```bash
pytest -q
```

Covered:

1. Product matcher positives/negatives + categories.
2. Price and PIN parsing.
3. Database episodes: new → none → OOS → restocked.
4. Notification reservation uniqueness + release.
5. Simulated stock changes: 3 alerts, zero duplicates on rescan, per-PIN rows,
   restock alert, price-drop alert.
6. Alert caption/keyboard rendering (HTML escaping, BUY NOW URL).

The suite runs offline, needs no bot token and no network.

---

## Adding another store

1. Create `platforms/yourstore.py` subclassing `PlatformConnector`.
2. Set `key`, `label`, `status`, `notes`, `requires_coords`.
3. Implement `async def search(query, location, ctx) -> list[ProductResult]`.
   Use `request_json` / `request_text` from `utils.helpers` for pacing and
   backoff. Raise `PlatformError` on failure — do not return an empty list
   unless the store authoritatively returned no matches.
4. Register it in `platforms/CONNECTOR_CLASSES`.
5. Add the key to `ENABLED_PLATFORMS`.
6. Add a test with a captured fixture payload.

The scanner, database, alerts, pagination and commands pick it up automatically.

---

## Reliability notes

- **Per-platform isolation:** one connector exception becomes a recorded error;
  other stores continue in the same cycle.
- **No fake availability:** an OOS state is written only after a store returns a
  successful response that omits the product. Failed requests leave the last
  known state untouched.
- **Retries:** exponential backoff on network errors, 429 and 5xx; rate limit
  headers respected; one request per platform per `PLATFORM_REQUEST_GAP`.
- **Concurrency:** bounded by `MAX_CONCURRENCY`; scanning is global-locked so
  manual and scheduled scans never overlap.
- **Restart-safe:** SQLite WAL persistence; scheduler state is derived from the
  database, so alerts survive restarts.
- **Graceful shutdown:** scheduler is stopped, HTTP client closed, database
  closed in `post_shutdown`.

---

## Troubleshooting

| Symptom | Cause / fix |
|---|---|
| `TELEGRAM_BOT_TOKEN is missing` | Copy `.env.example` → `.env`, fill the token |
| Bot silent in Telegram | Check the process log; make sure only one instance polls the token |
| `HTTP 403` from Blinkit/FirstCry | Set `BLINKIT_COOKIES` / `FIRSTCRY_COOKIES` from your browser session |
| `HTTP 202` from Instamart | Swiggy challenge; set `INSTAMART_COOKIES`, verify with `scripts/probe.py` |
| `network error (ConnectError)` | Store/CDN unreachable from your network or DNS; retry later |
| `PIN ... could not be geocoded` | Add `data/pincode_overrides.json`, or enable geocoding and check the UA |
| No products but store shows stock | Endpoint shape changed or outlet cookie missing; run the probe and update the parser |
| Image alert missing | Image URL is blocked/expired; the bot falls back to text automatically |
| `Message is not modified` in logs | Harmless Telegram edit race; ignored |
| `/scan` says cooling down | 45-second per-user cooldown |

---

## systemd example

```ini
[Unit]
Description=Hot Wheels India Stock Radar
After=network-online.target

[Service]
Type=simple
WorkingDirectory=/home/YOU/hotwheels-radar
ExecStart=/home/YOU/hotwheels-radar/.venv/bin/python main.py
Restart=always
RestartSec=10
EnvironmentFile=/home/YOU/hotwheels-radar/.env

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now hotwheels-radar
journalctl -u hotwheels-radar -f
```

---

## Limitations, stated plainly

- No official public stock APIs exist for these four stores in India; all
  connectors are best-effort against their web endpoints.
- Blinkit/Zepto/Instamart stock is location-scoped. Without coordinates and a
  valid session/outlet, results are incomplete or the request is rejected —
  hence the per-PIN design and the explicit failure states.
- Search endpoints return a limited result set; a product missing from that set
  is treated as not listed, which is the same signal a user gets on the site.
- FirstCry is bot-protected; its connector stays `needs_config` until you
  provide a session cookie and verify it works for your PIN.
- Respect each platform's terms, robots policy and rate limits. This bot is for
  personal stock alerts, not bulk scraping or resale automation.

---

## License / use

Personal use. You are responsible for the accounts and cookies you configure
and for complying with each platform's terms.
