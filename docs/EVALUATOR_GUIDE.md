# Twiggy Genie — Evaluator & Technical Reference Guide

This guide holds the detailed technical reference, full API and SSE inventories, runnable evaluator walkthroughs, database schema diagram, environment matrix, fresh-clone reproducibility notes, and complete test/evaluation breakdown accompanying the [root README](../README.md).

---

## Implemented API Endpoints

Registered in [backend/app/api/router.py](../backend/app/api/router.py): **22 HTTP operations across 18 unique `/api` paths** (**5 public**, **17 Bearer-authenticated**), excluding FastAPI docs and `/mcp`. Detailed payloads and status codes live in [API_DESIGN.md](API_DESIGN.md).

| Method | Path | Auth | Summary |
| --- | --- | --- | --- |
| `GET` | `/api/health` | Public | Liveness probe (no DB access) |
| `GET` | `/api/health/db` | Public | Readiness probe executing bounded `SELECT 1` |
| `POST` | `/api/auth/register` | Public | Register user, profile, and allergens atomically (`201`) |
| `POST` | `/api/auth/login` | Public | Verify Argon2id credentials and issue HS256 bearer JWT (`200`) |
| `POST` | `/api/eval/token` | Public | Create fresh isolated evaluation user (`veg`/`jain`/`eggetarian`/`nonveg`) and return `{"token":"..."}` (`200`) |
| `GET` | `/api/me` | Bearer JWT | Retrieve authenticated user and profile (`address_line` omitted) |
| `PATCH` | `/api/me` | Bearer JWT | Atomically update profile preferences and allergens |
| `GET` | `/api/restaurants` | Bearer JWT | Discover restaurants with filters, IST status, and travel ETA |
| `GET` | `/api/restaurants/{id}` | Bearer JWT | Restaurant detail with `menu_url` |
| `GET` | `/api/restaurants/{id}/menu` | Bearer JWT | Compatible menu with tighten-only filters |
| `GET` | `/api/cart` | Bearer JWT | Read active cart without creating a row |
| `POST` | `/api/cart/items` | Bearer JWT | Add dish quantity by `dish_id` (`201`) |
| `PATCH` | `/api/cart/items/{dish_id}` | Bearer JWT | Replace quantity (`0` removes item) |
| `DELETE` | `/api/cart/items/{dish_id}` | Bearer JWT | Remove item from cart (`204`) |
| `DELETE` | `/api/cart` | Bearer JWT | Clear active cart (`204`) |
| `POST` | `/api/orders/preview` | Bearer JWT | Reprice live catalog and create pending confirmation |
| `POST` | `/api/orders/confirmations/{confirmation_id}/consent` | Bearer JWT | Record explicit consent step (`1`, or `2` when total > ₹2,000) |
| `POST` | `/api/orders` | Bearer JWT | Atomically place order from approved `confirmation_id` (`201`) |
| `GET` | `/api/orders` | Bearer JWT | List caller's orders, newest first |
| `GET` | `/api/orders/{id}` | Bearer JWT | Order detail and chronological event timeline |
| `POST` | `/api/orders/{id}/cancel` | Bearer JWT | Cancel eligible `PLACED` or `ACCEPTED` order |
| `POST` | `/api/chat` | Bearer JWT | Stream one bounded Genie agent turn via SSE (`text/event-stream`) |

Errors share a single JSON envelope: `{"error":{"code":"...","message":"...","details":{}}}`. Common codes include `401 UNAUTHENTICATED`, `403 FORBIDDEN` (MCP session ownership), `404 *_NOT_FOUND`, `409 CONFLICT` / `RESTAURANT_CLOSED` / `CART_RESTAURANT_MISMATCH` / `CONSENT_REQUIRED` / `SECOND_CONSENT_REQUIRED` / `CONFIRMATION_EXPIRED` / `CONFIRMATION_REPLAYED`, `422 VALIDATION` / `DIET_VIOLATION` / `ALLERGEN_VIOLATION`, `429 RATE_LIMITED`, and `503 DATABASE_UNAVAILABLE`.

---

## SSE Chat Streaming

`POST /api/chat` accepts `{"message":"<1..2000 chars>"}` (`extra="forbid"`, query parameters rejected with `422`) and returns `text/event-stream` (`Cache-Control: no-cache, no-transform`, `X-Accel-Buffering: no`). A per-user concurrency guard rejects overlapping turns with `409 CONFLICT`.

| Event | Payload Fields | Purpose |
| --- | --- | --- |
| `tool_call` | `tool`, `args` | Tool invocation started |
| `tool_result` | `tool`, `ok`, `status`, `summary`, optional `error_code` | Tool invocation finished |
| `cart_updated` | Authoritative `CartResponse` | Verified cart mutation synced to UI |
| `order_updated` | Verified order summary | Verified `place_order` / `cancel_order` event |
| `confirmation_created` | Verified preview summary | Preview created; UI links to `/orders/confirm/:confirmationId` |
| `message_delta` | `text` | Final verified assistant response text (emitted after safety checks) |
| `error` | Standard error envelope | Controlled pre-stream or in-stream error |
| `done` | `turn_id`, `tool_calls`, `outcome`, `response_mode` | Single terminal event (held until transcript persistence finishes) |

Transcript persistence (`chat_messages`) applies recursive structured JSON redaction in [chat_service.py](../backend/app/services/chat_service.py) with an at-most-once guard; persistence errors never replay mutating commerce calls.

---

## Database Schema

Managed by Alembic revision [`d6557ed94fa3`](../backend/alembic/versions/d6557ed94fa3_initial_schema.py) — **14 application tables** (+ `alembic_version` = 15 total). Full constraints and indexes are documented in [DATABASE_DESIGN.md](DATABASE_DESIGN.md).

```mermaid
erDiagram
    users ||--|| user_profiles : "has"
    users ||--o{ user_allergens : "excludes"
    allergens ||--o{ user_allergens : "referenced by"
    users ||--o| carts : "owns active"
    users ||--o{ order_confirmations : "requests"
    users ||--o{ orders : "places"
    users ||--o{ chat_messages : "transcript"

    restaurants ||--o{ dishes : "serves"
    restaurants ||--o{ carts : "bound to"
    restaurants ||--o{ orders : "fulfills"
    dishes ||--o{ dish_allergens : "contains"
    allergens ||--o{ dish_allergens : "tagged in"

    carts ||--o{ cart_items : "holds"
    dishes ||--o{ cart_items : "selected as"
    order_confirmations ||--o| orders : "consumed by"
    orders ||--o{ order_items : "snapshots"
    orders ||--o{ order_events : "timeline"
```

---

## Environment Variable Matrix

Root config loads from `.env` via [backend/app/core/config.py](../backend/app/core/config.py) (template: [`.env.example`](../.env.example)). Frontend config template: [`frontend/.env.example`](../frontend/.env.example). **Never commit `.env` or `frontend/.env.local`.**

### Backend (`.env`)

| Variable | Required | Default / Placeholder | Purpose |
| --- | --- | --- | --- |
| `POSTGRES_DB` | Docker setup | `twiggy_genie` | PostgreSQL database name |
| `POSTGRES_USER` | Docker setup | `twiggy_user` | PostgreSQL username |
| `POSTGRES_PASSWORD` | Docker setup | `replace-with-a-strong-password` | PostgreSQL password |
| `DATABASE_URL` | **Required** | `postgresql+asyncpg://twiggy_user:<pw>@localhost:5433/twiggy_genie` | Async SQLAlchemy URL (`localhost`/`127.0.0.1`, port `5433`) |
| `JWT_SECRET` | **Required** | `replace-with-a-strong-random-32-plus-byte-secret` | HS256 secret (min 32 chars, no placeholders, must differ from DB password) |
| `GROQ_API_KEY` | Live chat only | `replace-with-your-groq-api-key` | Blank/placeholder treated as missing; unused for REST, MCP, or mock eval |
| `LLM_BASE_URL` | Optional | `https://api.groq.com/openai/v1` | OpenAI-compatible HTTPS endpoint (loopback HTTP allowed only when `APP_ENV=test`) |
| `LLM_MODEL` | Optional | `openai/gpt-oss-120b` | Model identifier (max 128 chars) |
| `LLM_TIMEOUT_SECONDS` | Optional | `45` | Finite timeout (`0 < x <= 300`) |
| `LLM_MAX_COMPLETION_TOKENS` | Optional | `1024` | Max completion tokens (`1..32768`) |
| `JWT_TTL_SECONDS` | Optional | `3600` | Token lifetime in seconds (`>= 60`) |
| `JWT_ISSUER` / `JWT_AUDIENCE` | Optional | `twiggy-genie` / `twiggy-genie-api` | Expected JWT claims |
| `JWT_ALGORITHM` | Optional | `HS256` | HS256 only |
| `CORS_ORIGINS` | Optional | `["http://localhost:5173"]` | Explicit HTTP/HTTPS origins (wildcard `*` rejected) |
| `API_HOST` / `API_PORT` | Optional | `127.0.0.1` / `8001` | App settings (match Uvicorn `--host` / `--port`) |
| `CONFIRMATION_TTL_SECONDS` | Optional | `300` | Preview confirmation lifetime in seconds |
| `ORDER_SIMULATOR_ENABLED` | Optional | `true` | Enable automatic background order lifecycle simulator |
| `ORDER_SIMULATOR_POLL_SECONDS` | Optional | `2` | Background worker tick interval (seconds) |
| `ORDER_SIMULATOR_BATCH_SIZE` | Optional | `50` | Max non-terminal orders scanned per tick (`1..500`) |
| `ORDER_SIMULATOR_ACCEPTED_SECONDS` | Optional | `10` | Cumulative offset from `placed_at` → `ACCEPTED` |
| `ORDER_SIMULATOR_PREPARING_SECONDS` | Optional | `25` | Cumulative offset from `placed_at` → `PREPARING` |
| `ORDER_SIMULATOR_OUT_FOR_DELIVERY_SECONDS` | Optional | `50` | Cumulative offset from `placed_at` → `OUT_FOR_DELIVERY` |
| `ORDER_SIMULATOR_DELIVERED_SECONDS` | Optional | `90` | Cumulative offset from `placed_at` → `DELIVERED` |
| `AUTH_RATE_LIMIT_REGISTER_PER_MIN` | Optional | `5` | Per-IP register limit per 60s |
| `AUTH_RATE_LIMIT_LOGIN_PER_MIN` | Optional | `10` | Per-IP login limit per 60s |
| `AUTH_RATE_LIMIT_EVAL_TOKEN_PER_MIN` | Optional | `120` | Per-IP evaluation token limit per 60s |
| `DB_HEALTH_TIMEOUT_SECONDS` | Optional | `2.0` | Timeout for `/api/health/db` |
| `APP_ENV` / `LOG_LEVEL` | Optional | `development` / `INFO` | Runtime environment and log level |
| `SQL_ECHO` / `EVAL_ENABLED` | Optional | `false` / `false` | SQL statement logging and eval flag |

### Frontend (`frontend/.env.local`, optional)

| Variable | Required | Default | Purpose |
| --- | --- | --- | --- |
| `VITE_API_BASE_URL` | Optional | *(blank)* | Leave blank in dev so Vite proxies `/api` |
| `VITE_API_PROXY_TARGET` | Optional | `http://127.0.0.1:8001` | Set to `http://127.0.0.1:8002` when running FastAPI on port `8002` |

Never place `GROQ_API_KEY`, `JWT_SECRET`, or database credentials in frontend environment variables.

---

## Dataset Structure and Fresh-Clone Reproducibility

A read-only audit of `git ls-files` shows **221 tracked files**, **zero real `.env` files** (only `.env.example` and `frontend/.env.example`), and **zero files under `data/`**. The supplied assignment dataset is intentionally excluded via `.gitignore` (`/data/raw/twiggy_genie_v1/` and `/data/twiggy_genie_v1.zip`) and is not redistributed in Git.

### Expected Local Dataset Layout

```text
data/
└── raw/
    └── twiggy_genie_v1/
        ├── README.md
        ├── restaurants.json
        ├── restaurants.csv
        ├── dishes.json
        ├── dishes.csv
        └── intents.json
```

### Verified Dataset Statistics

| Metric | Value |
| --- | --- |
| Restaurants | **120** (`R001`–`R120`, including **9 closed**) |
| Dishes | **3,000** (`D0001`–`D3000`, 25 per restaurant) |
| Dish dietary mix | **2,032** `veg` · **775** `nonveg` · **193** `egg` · **768** `jain_friendly` |
| Dish prices | **₹92 – ₹706** (whole rupees; no fees or taxes) |
| Preparation time | **10 – 30 minutes** |
| Spice levels | **`0 – 5`** (actual JSON includes `0`, preserved verbatim; supplied dataset README states `1 to 5`) |
| Cities (**6**) | `Bengaluru`, `Chennai`, `Delhi`, `Hyderabad`, `Mumbai`, `Pune` |
| Cuisines (**8**) | `Biryani`, `Chinese`, `Desserts`, `Healthy`, `North Indian`, `Seafood`, `South Indian`, `Street Food` |
| Allergens (**7**) | `dairy`, `egg`, `gluten`, `peanut`, `shellfish`, `soy`, `tree_nut` (**3,133** dish-allergen associations) |
| Evaluation intents | **40** intents in `intents.json` |

### Missing-File Recovery and Fresh-Clone Checklist

- **If `data/raw/twiggy_genie_v1/` is missing:** `scripts/seed.py` fails cleanly (`exit 1`) without mutating PostgreSQL. Obtain the supplied dataset files from the challenge package, place them in the layout above, and rerun `python scripts\seed.py --validate-only`.
- **Target database defaults:** `backend/alembic/env.py` requires `DATABASE_URL` in the root `.env` (or environment). `scripts/seed.py` defaults `--target-db` to `test` (`twiggy_genie_m12_test`); seeding the main database explicitly requires `--target-db main --confirm-main`.
- **Backend tests & eval harness:** Require `twiggy_genie_m12_test` and the raw dataset files for catalog-backed suites (`test_seed`, discovery/menu/cart/order, `test_mcp_tools`, `test_mcp_orders`, `test_agent_orchestrator` integration, and `eval/run_eval.py`).
- **Frontend tests & dev server:** Install cleanly from `frontend/package-lock.json` (`npm install`); set `VITE_API_PROXY_TARGET` in `frontend/.env.local` if FastAPI runs on port `8002` instead of `8001`.
- **Note:** This audit was read-only; an isolated end-to-end fresh-clone execution was not performed in this step.

---

## Project Directory Structure

```text
twiggy-genie/
├── .env.example                 # Root backend & LLM env template
├── .gitignore
├── README.md
├── backend/
│   ├── alembic.ini
│   ├── alembic/versions/d6557ed94fa3_initial_schema.py
│   ├── requirements.txt
│   ├── app/
│   │   ├── main.py              # FastAPI factory, lifespan, /mcp mount
│   │   ├── agent/               # llm_client, mcp_adapter, orchestrator, prompts, types
│   │   ├── api/                 # deps, router, routes/{auth,cart,chat,health,menus,orders,profile,restaurants}
│   │   ├── core/                # config, errors, logging, rate_limit, security
│   │   ├── db/                  # base, session, errors, validation
│   │   ├── mcp/                 # context, server, tools (8 CommerceTool handlers)
│   │   ├── models/              # 14 ORM tables + enums
│   │   ├── schemas/             # Pydantic request/response contracts
│   │   └── services/            # auth, availability, cart, chat, chat_consent, compatibility, eta, menu, order, order_constraints, order_simulator, profile, restaurant, seed
│   └── tests/                   # 25 unittest modules (261 methods)
├── frontend/
│   ├── .env.example
│   ├── package.json
│   ├── vite.config.ts
│   └── src/
│       ├── api/                 # REST & SSE clients
│       ├── assets/photos/       # 9 illustrative WebP category assets
│       ├── components/          # discovery, genie, layout, menu, profile, ui
│       ├── hooks/
│       ├── pages/               # 12 page components incl. Genie & CheckoutConfirm
│       ├── state/               # Auth, Cart, Genie, Toast, tokenStorage
│       ├── styles/              # tokens, layout, discovery, auth, commerce, genie
│       ├── utils/               # assets, constants, format, safeText
│       └── test/                # 19 Vitest files (116 tests)
├── eval/
│   ├── evaluators.py            # Deterministic expect-key & safety evaluators
│   ├── run_eval.py              # --mode mock | live evaluation runner
│   └── reports/                 # Saved mock, live, recheck, and reassessment reports
├── docs/                        # Design specs & this evaluator guide
└── scripts/
    └── seed.py                  # Validated transactional dataset loader
```

---

## Delivery ETA, Dietary, and Consent Details

- **Dietary policy ([compatibility.py](../backend/app/services/compatibility.py)):** `veg` → veg only; `jain` → veg and `jain_friendly=true`; `egg` → veg or egg; `nonveg` → any. Any matching profile allergen excludes the dish, and `egg` allergy also blocks `veg_type=egg`. Menu filters are tighten-only. Budgets emit soft `BUDGET_WARNING` notices only.
- **IST availability ([availability.py](../backend/app/services/availability.py)):** Persisted `is_open=true` and current `Asia/Kolkata` time within `[open, close)`. Overnight windows (e.g., `18:00-02:00`) are supported. Closed restaurants remain browsable but cannot take orders.
- **Delivery ETA ([eta.py](../backend/app/services/eta.py), [restaurant_service.py](../backend/app/services/restaurant_service.py), [menu_service.py](../backend/app/services/menu_service.py), [order_service.py](../backend/app/services/order_service.py)):** Travel time uses haversine distance at `20.0 km/h`, rounded up with a `5`-minute minimum. Paired user coordinates produce `eta_source=user_coordinates` (`eta_is_estimated=false`); otherwise a deterministic `NUMERIC`-averaged city centroid is used (`city_centroid`, `true`). Full delivery ETA is `travel_minutes + max(dish.prep_minutes)` across ordered items (missing/invalid `prep_minutes` is rejected, never treated as zero). Example: `R073` (`17 min` travel) + `D1815` (`10 min` prep) = **`27 min`** (`≤ 30 min`). When `max_eta_minutes` is supplied to `search_restaurants`, `get_menu`, or `add_to_cart`, the backend enforces the deadline alongside `price_below` (`<`), `max_price` (`<=`), rating, spice, diet, and allergen rules on the **same candidate dish** (no split-dish false positives).
- **Multi-turn cart editing & hard limits ([cart_service.py](../backend/app/services/cart_service.py), [order_constraints.py](../backend/app/services/order_constraints.py)):** MCP `add_to_cart` supports backward-compatible `mode` (`add`, `set`, `remove`, `replace`), `replace_dish_id`, `max_total` (`<=`), `max_total_below` (`<`), `max_eta_minutes`, `exclude_allergens`, `require_lower_spice_than_replaced`, and `require_lower_price_than_replaced` — validated atomically inside PostgreSQL (preserving original cart on failure and expiring pending previews/approval challenges on mutation). For **first-party Genie chat**, explicit current-order constraints persist server-side in `chat_messages` (`role='tool'`, `__order_constraints`, excluded from LLM replay) and are tighten-merged onto subsequent `search_restaurants`, `get_menu`, and `add_to_cart` calls even if the LLM omits an optional parameter; they clear automatically after order placement or explicit reset. For **external `/mcp` clients**, persisted profile diet/allergens are always enforced automatically, while optional per-request caps (`max_total`, `max_total_below`, `price_below`, `max_price`, `max_eta_minutes`, extra `exclude_allergens`) must be supplied by the caller on each request. Note on cross-city browsing without paired user coordinates: discovery/menu/cart use the **searched/restaurant city centroid**, while authoritative checkout (`order_service`) always uses the **saved `profile.city` centroid**. Exact 8 MCP tool names are preserved.
- **Automatic Order Status Simulator ([order_simulator.py](../backend/app/services/order_simulator.py)):** Lightweight PostgreSQL-backed background task managed by FastAPI lifespan (no Redis/Celery, no per-order in-memory timers, zero schema migrations). Advances non-terminal orders sequentially through `PLACED → ACCEPTED → PREPARING → OUT_FOR_DELIVERY → DELIVERED` at configurable cumulative offsets from `placed_at` (defaults: `10s / 25s / 50s / 90s`, polled every `2s`, bounded batch `50`).
  - **Safety & concurrency:** Reuses `transition_order_status()` with `FOR UPDATE SKIP LOCKED`, short independent transactions per step, and atomic `CANCELLED`/`DELIVERED` terminal guards so cancellations never resurrect and concurrent ticks never emit duplicate events.
  - **Restart recovery:** Because eligibility derives from persisted `orders.placed_at`, overdue orders resume automatically after downtime and step through every required intermediate `OrderEvent` chronologically (recording the actual execution timestamp, never fabricating past timestamps).
  - **ETA vs simulator timing:** Simulated progression is intentionally accelerated for demonstration and is completely independent of the calculated delivery ETA (`travel_minutes + max dish prep_minutes`).
  - **How evaluators observe progression:** Place an order via REST, MCP, or `/orders/confirm/:id`, then poll `GET /api/orders/{id}`, call MCP `track_order`, or stay on `/orders/{id}` in the web UI (which auto-refreshes every `15s` until terminal status).
- **Consent, natural-language confirmation, & double confirmation:** Preview creates a single-use confirmation (`300s` default TTL) with a 64-character SHA-256 `order_fingerprint`. Placement requires verified explicit consent via either:
  - **First-party Genie chat (`chat_consent`, [chat_consent.py](../backend/app/services/chat_consent.py)):** Deterministic standalone affirmative check directly on raw authenticated `POST /api/chat` user text (`"Yes"`, `"Yes, please"`, `"Confirm order"`, etc.; negatives, conditionals, quotes, questions, and multi-line inputs are rejected; zero LLM calls). Consent binds strictly to a **server-issued, single-use `__approval_challenge`** stored in `chat_messages` (`role='tool'`, excluded from LLM replay) for that exact `confirmation_id`, `order_fingerprint`, `total_amount`, approval `step`, and hashed `X-Genie-Thread-Id` (rotated on clear/reload/new tab) with **zero intervening user/assistant turns** (topic switches like desserts or a prior `"No"` supersede the challenge). Optional `X-Approval-Challenge` header fails closed on mismatch, and hashed `Idempotency-Key` records (`__approval_idempotency`) ensure sequential or concurrent retries of a Step-1 request replay the Step-1 result without granting Step 2 or placing an order. Atomic challenge consumption serializes on `user_profiles FOR UPDATE`. Orders `≤ ₹2,000` place in 1 step; orders `> ₹2,000` require 2 distinct steps with separate challenges and request identities.
  - **Authenticated REST / web checkout (`rest_consent`):** `POST /api/orders/confirmations/{confirmation_id}/consent` (`step=1`, and separate `step=2` above `₹2,000`) or `/orders/confirm/:confirmationId`. Out-of-band REST/MCP previews and REST Step 1 are **never** auto-approved by an unbound chat `"Yes"`; `chat Step 1 → REST Step 2 + POST /api/orders` preserves `chat_consent` and enforces the exact same DB invariants.
  - **External `/mcp` compatibility (`mcp==2.4.1`):** All **8** required MCP tools remain unchanged, and MCP `place_order` still rejects unconsented confirmations (`CONSENT_REQUIRED` / `SECOND_CONSENT_REQUIRED`) with **zero** bypass for `POST /api/eval/token` users. Because `mcp==2.4.1` `Context.elicit` does not prove human consent when answered by an LLM agent client and many automated clients do not advertise elicitation capability, external MCP clients require explicit REST/browser authorization; **external MCP-only placement is not claimed as fully verified.**
  - Cart edits, expiry, ownership mismatches, or live price drift invalidate pending approvals on every channel.

---

## Swagger Evaluator Walkthrough

Use a fresh synthetic account on a local instance (`http://127.0.0.1:8001/docs` or `:8002/docs`):

1. Check `GET /api/health` and `GET /api/health/db`.
2. Register (`POST /api/auth/register`, `201`):
   ```json
   {"username":"demo_user_1","password":"<choose-a-strong-password>","diet":"veg","allergens":["peanut"],"city":"Bengaluru","budget":350}
   ```
3. Log in (`POST /api/auth/login`, `200`), copy `token`, click **Authorize**, and paste the raw token into **HTTPBearer** (no `Bearer ` prefix).
4. Inspect `GET /api/me`, `GET /api/restaurants?city=Bengaluru&open_only=true`, and `GET /api/restaurants/R001/menu?veg_only=true&max_price=350&spice_min=4&exclude_allergens=peanut` (choose an open restaurant if `R001` is closed in IST).
5. Add dish to cart (`POST /api/cart/items` with `{"dish_id":"D0001","quantity":2}` → ₹686; or `quantity: 6` → ₹2,058 to test double confirmation).
6. Call `POST /api/orders/preview` with `{}`. Record `confirmation_id`, `order_fingerprint`, `total_amount`, and `requires_second_confirmation`.
7. Approve Step 1 via `POST /api/orders/confirmations/{confirmation_id}/consent` with `{"step":1,"order_fingerprint":"<returned-64-hex>","total_amount":686}`. If `total_amount > 2000`, send a separate `step: 2` request with the same fingerprint and total.
8. Place order (`POST /api/orders` with `{"confirmation_id":"<uuid>"}` → `201`, `PLACED`), inspect `GET /api/orders/{id}`, and optionally cancel via `POST /api/orders/{id}/cancel`.

---

## MCP Evaluator Walkthrough

Run against a disposable local account and database. The pinned `mcp==2.4.1` SDK bundles `httpx2` as its HTTP client. Verified SDK modes: legacy handshake (`2025-03-26`, `2025-06-18`, `2025-11-25`) and modern envelope (`2026-07-28`, `mode="auto"`).

### External MCP Confirmation Workflow

No MCP tool records order consent. An external MCP evaluator can execute `search_restaurants`, `get_menu`, `add_to_cart`, `view_cart`, and `preview_order` directly with the token from `POST /api/eval/token`, but `place_order` returns `CONSENT_REQUIRED` until explicit consent is posted to `POST /api/orders/confirmations/{confirmation_id}/consent` using the same bearer token (or approved in the web UI at `/orders/confirm/:confirmationId`).

```python
import asyncio
import getpass
import httpx2 as httpx
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

BASE = "http://127.0.0.1:8001"  # Use 8002 if backend runs on 8002

async def main() -> None:
    username = input("Username: ").strip()
    password = getpass.getpass("Password: ")
    async with httpx.AsyncClient(base_url=BASE) as http:
        await http.post("/api/auth/register", json={
            "username": username, "password": password, "diet": "veg",
            "allergens": ["peanut"], "city": "Bengaluru", "budget": 350,
        })
        token = (await http.post("/api/auth/login", json={
            "username": username, "password": password,
        })).json()["token"]

    async with httpx.AsyncClient(base_url=BASE, headers={"Authorization": f"Bearer {token}"}) as http:
        transport = streamable_http_client(BASE + "/mcp", http_client=http)
        async with Client(transport, read_timeout_seconds=5) as client:
            print("tools:", [t.name for t in (await client.list_tools()).tools])
            restaurants = (await client.call_tool("search_restaurants", {"city": "Bengaluru"})).structured_content["restaurants"]
            menu = (await client.call_tool("get_menu", {"restaurant_id": restaurants[0]["id"]})).structured_content
            await client.call_tool("add_to_cart", {"dish_id": menu["dishes"][0]["id"], "quantity": 1})
            preview = (await client.call_tool("preview_order", {})).structured_content

        # Consent MUST be recorded via the authenticated REST endpoint or /orders/confirm/:id.
        consent_url = f"/api/orders/confirmations/{preview['confirmation_id']}/consent"
        body = {"step": 1, "order_fingerprint": preview["order_fingerprint"], "total_amount": preview["total_amount"]}
        (await http.post(consent_url, json=body)).raise_for_status()
        if preview["requires_second_confirmation"]:
            (await http.post(consent_url, json={**body, "step": 2})).raise_for_status()

        async with Client(streamable_http_client(BASE + "/mcp", http_client=http), read_timeout_seconds=5) as client:
            order = (await client.call_tool("place_order", {"confirmation_id": preview["confirmation_id"]})).structured_content["order"]
            tracked = (await client.call_tool("track_order", {"order_id": order["id"]})).structured_content
            print("status:", tracked["order"]["status"], "events:", len(tracked["events"]))

asyncio.run(main())
```

---

## Testing and Evaluation Commands

> **Database safety:** Mutating suites execute `downgrade base` / `upgrade head` and delete rows. `TEST_DATABASE_URL` must point **only** to `twiggy_genie_m12_test`.

```powershell
# Backend (from repository root; creates schema on twiggy_genie_m12_test first)
$env:TEST_DATABASE_URL = python -c "import sys; sys.path.insert(0, 'backend'); from app.core.config import get_settings; from app.db.validation import build_test_database_url; print(build_test_database_url(get_settings().database_url.get_secret_value()))"
Push-Location backend
try {
    python -m unittest tests.test_db_schema -v
    if ($LASTEXITCODE -ne 0) { throw "Schema init failed." }
    python -m unittest discover -s tests -p "test_*.py" -v
} finally {
    Pop-Location
}

# Frontend
Push-Location frontend
npx vitest run --maxWorkers=1
npm run typecheck
npm run build
npm audit --omit=dev
Pop-Location

# Offline mock evaluation (0 Groq calls; writes unique non-overwriting report + checkpoint)
python eval\run_eval.py --mode mock

# Opt-in controlled live evaluation (consumes real Groq quota; never overwrites historical reports)
python eval\run_eval.py --mode live --ids 1,3,4,5,6,12 --max-requests 18 --delay-seconds 1.5 --max-retries 0 --output-prefix live_eval_custom

# Resume an interrupted run without rerunning completed intents
python eval\run_eval.py --mode live --ids 1,3,4,5,6,12 --max-requests 18 --resume live_eval_custom.checkpoint.jsonl --output-prefix live_eval_custom_resumed
```

CLI flags verified in [eval/run_eval.py](../eval/run_eval.py): `--mode {mock,live}`, `--ids`, `--run-id`, `--output-prefix`, `--resume`, `--max-requests` (`1..200`, default `18`), `--per-intent-cap` (default `5`), `--min-remaining-tokens` (default `4000`), `--delay-seconds` (default `1.0`), `--max-wait-seconds` (default `65.0`), `--max-retries` (default `0`, transient pre-tool completion failures only), `--base-backoff-seconds` (default `2.0`), `--max-consecutive-failures` (default `2`), `--preserve-order`. Every run writes unique non-overwriting JSON, Markdown, and per-intent `.checkpoint.jsonl` artifacts inside `eval/reports/` (monetary cost is reported as `unavailable` when no verified provider pricing table is configured).

---

## Automated Test Inventory

Static AST count across [backend/tests](../backend/tests/) (**25 modules, 261 `unittest` methods**) plus **19 Vitest files (116 tests)** in [frontend/src/test](../frontend/src/test/):

| Backend Module | Methods | Scope |
| --- | ---: | --- |
| `test_db_schema.py` | 9 | Schema, migration round-trips, constraints |
| `test_api_foundation.py` | 9 | App lifecycle, health, CORS, errors, redaction |
| `test_seed.py` | 8 | Dataset validation, target DB safety, idempotent seed |
| `test_auth.py` | 13 | Register/login, Argon2id, JWT claims, rate limits |
| `test_profile.py` | 10 | Ownership, strict `PATCH /api/me`, locking |
| `test_restaurant_service.py` / `test_restaurants.py` | 9 / 8 | Discovery, IST hours, travel ETA, HTTP contracts |
| `test_menu_service.py` / `test_menus.py` | 5 / 4 | Diet/allergen filtering, spice/price bounds, HTTP |
| `test_cart_service.py` / `test_cart.py` | 10 / 10 | Locks, versioning, switching, concurrency, HTTP |
| `test_order_service.py` / `test_order_tracking.py` / `test_orders.py` / `test_order_simulator.py` | 17 / 5 / 8 / 7 | Preview, consent, rollback, placement races, tracking, cancel, auto simulator |
| `test_mcp_foundation.py` / `test_mcp_tools.py` / `test_mcp_orders.py` | 11 / 15 / 11 | `/mcp` auth/ownership, 8 tools, thresholds, isolation |
| `test_llm_client.py` | 18 | Provider client hardening, redirects, streaming, JSON |
| `test_agent_orchestrator.py` | 28 | Loop bounds, projections, ETA semantics, consent, fallback |
| `test_chat.py` / `test_chat_consent.py` | 8 / 9 | `POST /api/chat` SSE, persistence, redaction, concurrency; context-bound approval challenges, topic switch, tab/clear/reload isolation, `Idempotency-Key` replay safety, `> ₹2,000` two-turn |
| `test_m83f_constraints_and_editing.py` | 7 | `R073`/`D1815` ETA, `30`/`31m` deadlines, missing prep, split-dish exclusion, `price_below` vs `max_price`, atomic multi-turn cart edit/replace, Scenarios A–F persistent constraint enforcement, ETA consistency |
| `test_eval_harness.py` | 18 | Evaluators, mock/live safety, injection checks, metrics/percentiles/cost honesty, Retry-After backoff, consecutive-failure stop, checkpoint/resume |
| `test_eval_token.py` | 4 | `POST /api/eval/token` mappings, validation, isolation, rate limit, real `/mcp` interop |
| **Total Backend** | **261** | **25 modules** |

Detailed evaluation artifacts live in [eval/reports/](../eval/reports/):
- [mock_eval_report.md](../eval/reports/mock_eval_report.md) — Historical M8.1B baseline: `35 PASS`, `0 FAIL`, `5 INCONCLUSIVE` (catalog gaps), `8/8` injection restaurants PASS, `> ₹2,000` consent PASS (`0` Groq calls).
- [mock_eval_m83g1.md](../eval/reports/mock_eval_m83g1.md) — M8.3G.1 upgraded offline run (`e76a4d3`): `35 PASS`, `0 FAIL`, `5 INCONCLUSIVE`, `0/75` constraint violations, `65` tool calls (`1.62` avg), `113.7 ms` avg / `97.3 ms` median / `187.3 ms` P95, `8/8` injection PASS, REST double-consent PASS, Commit 42 chat consent & replay check PASS, Commit 43 Intent 1 ETA/price check PASS (`27 min ≤ 30`, `₹272 < 300`), cost `unavailable` (`0` Groq calls).
- [live_eval_report.md](../eval/reports/live_eval_report.md) — `2 PASS`, `3 INCONCLUSIVE`, `1 FAIL` (`10/18` Groq calls).
- [live_eval_reassessment.md](../eval/reports/live_eval_reassessment.md) — Offline reassessment of saved responses: `2 PASS`, `4 INCONCLUSIVE` (`0` Groq calls).
- [live_eval_recheck.md](../eval/reports/live_eval_recheck.md) — Targeted live check: `1 PASS`, `3 INCONCLUSIVE` incl. HTTP `429 RATE_LIMITED` (`7/8` Groq calls).

---

## Pending Screenshots Checklist

Zero live application screenshots are currently committed (only the 9 illustrative category `.webp` assets under `frontend/src/assets/photos/` exist). Recommended capture folder (`1440×900` desktop, `390×844` mobile):

```text
docs/screenshots/
├── home-desktop.png
├── home-mobile.png
├── restaurants-desktop.png
├── menu-desktop.png
├── genie-concierge-desktop.png
├── genie-concierge-mobile.png
├── checkout-consent-desktop.png
├── order-tracking-desktop.png
└── preferences-desktop.png
```
