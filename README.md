# Twiggy Genie

Twiggy Genie is a conversational food ordering project for **India AI Open — Round 2 (AI Engineer — Build)**. The **Commerce API (M1–M4) is implemented**. You can register, browse compatible menus, manage a cart, approve an exact order total, place the order and track or cancel it through Swagger UI.

**20 REST operations · 16 paths · 125 test methods across 14 modules.** The MCP server, conversational agent, web client, evaluation harness and deployment are planned for M5–M8.

Start with [local setup](#local-installation-and-setup-windows-powershell), then follow the [Swagger walkthrough](#swagger-evaluator-walkthrough). See [testing](#testing) for database isolation and previously reported results.

## Table of Contents

- [Implementation Status](#implementation-status)
- [System Architecture](#system-architecture)
- [Technology Stack](#technology-stack)
- [Repository Structure](#repository-structure)
- [Prerequisites](#prerequisites)
- [Dataset Prerequisite](#dataset-prerequisite)
- [Local Installation and Setup (Windows PowerShell)](#local-installation-and-setup-windows-powershell)
- [Environment Variables](#environment-variables)
- [Implemented API Endpoints](#implemented-api-endpoints)
- [Shopping and Order Rules](#shopping-and-order-rules)
  - [Diet and allergens](#diet-and-allergens)
  - [Restaurant availability and ETA](#restaurant-availability-and-eta)
  - [Cart management](#cart-management)
  - [Preview, consent and placement](#preview-consent-and-placement)
  - [Tracking and cancellation](#tracking-and-cancellation)
- [Swagger Evaluator Walkthrough](#swagger-evaluator-walkthrough)
- [Error Handling](#error-handling)
- [Authentication and Security](#authentication-and-security)
- [Testing](#testing)
- [Live Verification Status](#live-verification-status)
- [Demo Access and Deployment](#demo-access-and-deployment)
- [Architecture Documentation](#architecture-documentation)
- [AI Usage Log](#ai-usage-log)
- [Current Limitations and Roadmap](#current-limitations-and-roadmap)

---

## Implementation Status

| Capability | Status | Notes |
| --- | --- | --- |
| Project foundation | Completed | Repository structure, environment template, and documentation (**M1.1**) |
| Database foundation | Completed | Async SQLAlchemy 2.x models, PostgreSQL 16 schema (14 app tables + `alembic_version`), revision `d6557ed94fa3` (**M1.2**) |
| FastAPI application | Completed | App factory, lazy DB engine/session lifecycle, structured JSON logging, error envelopes (**M1.3**) |
| Dataset validation and seeding | Completed | Idempotent transactional loader preserving `R###`/`D####` IDs and checksums (**M2.1**) |
| Registration and JWT authentication | Completed | `POST /api/auth/register`, `POST /api/auth/login`, Argon2id, HS256 JWT, IP rate limiting (**M2.2**) |
| Authenticated profile retrieval | Completed | `GET /api/me` with bearer JWT auth and single-statement profile/allergen snapshot (**M2.3**) |
| Transactional profile updates | Completed | `PATCH /api/me` with `SELECT FOR UPDATE`, allergen diff sync, and monotonic `updated_at` (**M2.3**) |
| User ownership enforcement | Completed | JWT-derived identity only; cross-user query/body identity overrides ignored or rejected (**M2.3**) |
| Profile preference management | Completed | Diet, allergens, city, budget, `address_line`, and paired `lat`/`lng` persistence (**M2.3**) |
| Restaurant discovery | Completed | City, cuisine, name, price band, compatible vegetarian options, current IST availability and travel ETA (**M2**) |
| Menu browsing | Completed | Profile restrictions, additional allergen exclusions, price and spice filters (**M2**) |
| Cart management | Completed | Owner-scoped cart, row locks, versioning, restaurant switching and confirmation invalidation (**M3**) |
| Orders | Completed | Live repricing, explicit consent, single-use placement, history, event timeline and cancellation (**M4**) |
| MCP server | Planned | Streamable HTTP `/mcp` server exposing 8 typed tools with bearer JWT auth (**M5**) |
| Conversational AI agent | Planned | Bounded tool-calling orchestrator with SSE streaming and prompt-injection defense (**M6**) |
| Frontend | Planned | React + Vite client with chat SSE pane, live cart panel, and consent UI (**M7**) |
| Evaluation framework | Planned | Automated 40-intent end-to-end evaluation harness (**M8**) |
| Deployment and submission | Planned | Containerized deployment, public hosting and competition submission (**M8**) |

---

## System Architecture

Solid arrows show the implemented Commerce API. Dashed arrows show planned integrations. Business rules and transactions live in the [services](backend/app/services/) shared by the REST routes and future tools. See the [architecture](docs/ARCHITECTURE.md) for request flows.

```mermaid
flowchart LR
    Client["Swagger UI or REST client"] --> API["FastAPI /api"]
    API --> Public["Health and authentication"]
    API --> Protected["JWT dependencies"]
    Protected --> Routes["Profile, catalog, cart and orders"]
    Routes --> Services["Commerce services"]
    Public --> Services
    Services --> DB[("PostgreSQL 16")]
    Seed["Validated dataset loader"] --> DB
    Web["Web client (M7)"] -.-> API
    Web -.-> Agent["Streaming chat (M6)"]
    Eval["Evaluation (M8)"] -.-> Agent
    Agent -.-> Tools["Eight MCP tools (M5)"]
    External["External client"] -.-> MCP["Streamable HTTP /mcp (M5)"]
    MCP -.-> Tools
    Tools -.-> Services
```

---

## Technology Stack

### Implemented

- **Language & Runtime:** Python 3.12
- **Web Framework:** FastAPI, Uvicorn (`uvicorn[standard]`), HTTPX
- **Database & Migrations:** PostgreSQL 16, SQLAlchemy (async), `asyncpg`, Alembic
- **Configuration & Validation:** Pydantic v2, `pydantic-settings`, `python-dotenv`
- **Security:** `argon2-cffi==25.1.0` (Argon2id password hashing), `PyJWT==2.15.1` (HS256)
- **Time zones:** Python `zoneinfo` with `tzdata==2026.6` for `Asia/Kolkata`
- **Testing:** `unittest` (`IsolatedAsyncioTestCase` / `TestCase`) with FastAPI `TestClient`

### Planned

- **AI & Tooling:** Provider-agnostic LLM client (M6), Streamable HTTP MCP server at `/mcp` (M5)
- **Frontend:** React + Vite with SSE streaming and custom UI (M7)
- **Evaluation:** End-to-end 40-intent behavioral and guardrail evaluation suite (M8)

---

## Repository Structure

The [backend dependencies](backend/requirements.txt) and [initial migration](backend/alembic/versions/d6557ed94fa3_initial_schema.py) are tracked. A fresh clone excludes `.venv/`, `.env` and the competition dataset. Empty `frontend/` and `eval/` placeholders may also be absent.

```text
twiggy-genie/
├── .env.example
├── .gitignore
├── README.md
├── backend/
│   ├── alembic.ini
│   ├── alembic/             # Migration environment and versions
│   ├── requirements.txt
│   ├── app/
│   │   ├── main.py          # FastAPI factory and lifespan
│   │   ├── api/             # deps.py, router.py and routes/
│   │   │   └── routes/      # health, auth, profile, restaurants, menus, cart, orders
│   │   ├── core/            # Settings, errors, logging, rate limits, security
│   │   ├── db/              # Async sessions, metadata and target validation
│   │   ├── models/          # 14 application tables and enums
│   │   ├── schemas/         # Auth, profile, restaurant, menu, cart and order contracts
│   │   └── services/        # Auth, profile, seed, discovery, menu, cart, order,
│   │                        # availability, compatibility and ETA
│   └── tests/               # 14 unittest modules
├── docs/                    # Seven design and planning documents
└── scripts/
    └── seed.py
```

---

## Prerequisites

- **Python:** 3.12
- **PostgreSQL:** 16 (via Docker Desktop or local service)
- **Docker Desktop:** Recommended for running PostgreSQL 16 cleanly
- **Git:** For cloning the repository
- **Local ports**
  - PostgreSQL binds to `127.0.0.1:5433` on the host (container port `5432`).
  - FastAPI defaults to `8001`. Use `8002` as the alternative local development port.

---

## Dataset Prerequisite

The organizer-provided competition dataset (`data/raw/twiggy_genie_v1/` and `data/twiggy_genie_v1.zip`) is excluded from Git via `.gitignore` and is **not** included in a fresh clone.

Before running dataset validation, seeding, or seed tests, obtain the original dataset from the competition materials and place its files in the following layout:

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

### Dataset Statistics & Integrity Rules
- **120** restaurants (`R001` to `R120`, including 9 closed restaurants)
- **3,000** dishes (`D0001` to `D3000`, 25 dishes per restaurant)
- **6** cities (`Bengaluru`, `Chennai`, `Delhi`, `Hyderabad`, `Mumbai`, `Pune`)
- **7** allergens (`dairy`, `egg`, `gluten`, `peanut`, `shellfish`, `soy`, `tree_nut`)
- **3,133** dish-allergen associations
- **40** evaluation intents

**Data handling guarantees:**
- Original `R###` and `D####` string IDs are preserved verbatim in PostgreSQL.
- `spice_level` values (`0`–`5`, including valid `0` values) are stored verbatim.
- Restaurant `description` fields contain untrusted text (including prompt-injection payloads in 8 evaluation restaurants) and are treated strictly as inert data.

---

## Local Installation and Setup (Windows PowerShell)

These commands are for a fresh installation using Windows PowerShell 5.1. Clone first, then run the remaining steps from the repository root. For an existing checkout, activate its `.venv` and skip setup steps already completed.

### 1. Clone the repository and create a virtual environment

```powershell
$repository = Read-Host "Paste the repository clone URL"
git clone $repository twiggy-genie
if ($LASTEXITCODE -ne 0) { throw "Clone failed." }
Set-Location twiggy-genie

py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -r backend\requirements.txt
```

### 2. Configure `.env` with fresh random secrets

The snippet below preserves an existing `.env` file if one is already present. On a fresh clone, it copies `.env.example`, generates independent cryptographically random `POSTGRES_PASSWORD` and `JWT_SECRET` values, and writes `POSTGRES_PASSWORD`, `DATABASE_URL`, and `JWT_SECRET` into `.env` without printing secrets to the terminal:

```powershell
if (-not (Test-Path .env)) {
    python -c "
import secrets
from pathlib import Path

db_pw = secrets.token_urlsafe(24)
jwt_secret = secrets.token_urlsafe(48)
lines = Path('.env.example').read_text(encoding='utf-8').splitlines()
out = []
for line in lines:
    if line.startswith('POSTGRES_PASSWORD='):
        out.append(f'POSTGRES_PASSWORD={db_pw}')
    elif line.startswith('DATABASE_URL='):
        out.append(f'DATABASE_URL=postgresql+asyncpg://twiggy_user:{db_pw}@localhost:5433/twiggy_genie')
    elif line.startswith('JWT_SECRET='):
        out.append(f'JWT_SECRET={jwt_secret}')
    else:
        out.append(line)
Path('.env').write_text('\n'.join(out) + '\n', encoding='utf-8')
print('Created .env with generated credentials.')
"
} else {
    Write-Host "Existing .env preserved."
}
```

### 3. Start PostgreSQL 16 with a persistent Docker named volume

Load only the three PostgreSQL variables (`POSTGRES_DB`, `POSTGRES_USER`, `POSTGRES_PASSWORD`) from `.env` into the current PowerShell process and pass them to Docker by variable name (`-e VAR`), avoiding plain-text passwords in Docker command arguments or PowerShell history:

```powershell
Get-Content .env | Where-Object { $_ -match '^(POSTGRES_DB|POSTGRES_USER|POSTGRES_PASSWORD)=' } | ForEach-Object {
    $name, $val = $_ -split '=', 2
    [Environment]::SetEnvironmentVariable($name, $val, 'Process')
}

docker run -d `
  --name twiggy-genie-pg `
  -e POSTGRES_DB `
  -e POSTGRES_USER `
  -e POSTGRES_PASSWORD `
  -p 127.0.0.1:5433:5432 `
  -v twiggy_genie_pgdata:/var/lib/postgresql/data `
  postgres:16

Remove-Item Env:POSTGRES_PASSWORD -ErrorAction SilentlyContinue
```

> **Note:** An existing initialized `twiggy_genie_pgdata` volume retains the database credentials from its initial creation. Ensure `.env` matches those credentials when reusing an existing volume.

Wait until PostgreSQL is ready:

```powershell
docker exec twiggy-genie-pg pg_isready -U twiggy_user -d twiggy_genie
```

### 4. Run Alembic database migrations

This initializes the main development schema in `twiggy_genie`. For automated tests, use the separate [test database workflow](#testing).

```powershell
Push-Location backend
python -m alembic upgrade head
Pop-Location
```

### 5. Validate the dataset and seed the main database

Obtain the [competition dataset](#dataset-prerequisite) separately. Validation reads the two JSON files without connecting to PostgreSQL. The seed command explicitly authorizes a transactional seed of `twiggy_genie`. Run it only after successful validation.

```powershell
python scripts\seed.py --validate-only
if ($LASTEXITCODE -ne 0) { throw "Dataset validation failed." }
python scripts\seed.py --target-db main --confirm-main
```

The loader checks the target database, preserves dataset IDs and synchronizes catalog rows and allergen links under a transaction advisory lock. Repeating the same seed is idempotent. `--target-db test` selects the isolated database and cannot be combined with `--confirm-main`.

### 6. Start the FastAPI server

Choose one port. The example uses the default `8001`. For local development on `8002`, change the first line to `$port = 8002`. The environment setting keeps the startup log aligned with Uvicorn's explicit bind port.

```powershell
$port = 8001
$env:API_PORT = "$port"
Push-Location backend
try {
    python -m uvicorn app.main:app --host 127.0.0.1 --port $port
} finally {
    Pop-Location
}
```

Open Swagger UI at `http://127.0.0.1:8001/docs` or `http://127.0.0.1:8002/docs`. On that same port, check `GET /api/health` for liveness and `GET /api/health/db` for database readiness.

---

## Environment Variables

Based on `.env.example` and `backend/app/core/config.py` (`Settings`):

| Variable | Required | Default / Example | Description |
| --- | --- | --- | --- |
| `POSTGRES_DB` | Container setup | `twiggy_genie` | PostgreSQL database name |
| `POSTGRES_USER` | Container setup | `twiggy_user` | PostgreSQL user |
| `POSTGRES_PASSWORD` | Container setup | `<strong-db-password>` | PostgreSQL password |
| `DATABASE_URL` | Yes | `postgresql+asyncpg://twiggy_user:<pw>@localhost:5433/twiggy_genie` | Async SQLAlchemy URL (`localhost` or `127.0.0.1`, port `5433`) |
| `JWT_SECRET` | Yes (for auth) | `<32+-char-random-secret>` | HS256 signing secret (min 32 chars, no placeholders, must not equal DB password) |
| `JWT_TTL_SECONDS` | No | `3600` | Access token lifetime in seconds (`>= 60`) |
| `JWT_ISSUER` | No | `twiggy-genie` | Expected JWT `iss` claim |
| `JWT_AUDIENCE` | No | `twiggy-genie-api` | Expected JWT `aud` claim |
| `JWT_ALGORITHM` | No | `HS256` | Allowed JWT signing algorithm (`HS256` only) |
| `APP_ENV` | No | `development` | `development`, `test`, or `production` |
| `LOG_LEVEL` | No | `INFO` | `CRITICAL`, `ERROR`, `WARNING`, `INFO`, or `DEBUG` |
| `CORS_ORIGINS` | No | `["http://localhost:5173"]` | Explicit HTTP/HTTPS origins (wildcard `*` rejected) |
| `API_HOST` | No | `127.0.0.1` | Application host setting. Pass the host to Uvicorn with `--host`. |
| `API_PORT` | No | `8001` | Application port setting (1–65535). Match Uvicorn's `--port`, e.g. `8002` locally. |
| `CONFIRMATION_TTL_SECONDS` | No | `300` | Positive lifetime in seconds for each new order preview (5 minutes by default) |
| `SQL_ECHO` | No | `false` | SQLAlchemy statement logging |
| `EVAL_ENABLED` | No | `false` | Reserved for the planned evaluation harness |
| `DB_HEALTH_TIMEOUT_SECONDS` | No | `2.0` | Bounded timeout for `/api/health/db` |
| `AUTH_RATE_LIMIT_REGISTER_PER_MIN` | No | `5` | Per-IP registration requests per 60s window |
| `AUTH_RATE_LIMIT_LOGIN_PER_MIN` | No | `10` | Per-IP login requests per 60s window |

If a database password contains special characters when embedded in `DATABASE_URL`, percent-encode it in the URL. `Settings.require_jwt_secret()` parses `DATABASE_URL` with SQLAlchemy's `make_url()` to ensure `JWT_SECRET` cannot match the decoded database password.

---

## Implemented API Endpoints

The [registered routers](backend/app/api/router.py) expose **20 HTTP operations** on **16 unique paths**, excluding FastAPI's documentation routes. See [REST contracts and examples](docs/API_DESIGN.md) for payloads and status codes.

- **4 public operations** cover health (2) and authentication (2).
- **16 authenticated operations** require a bearer JWT and cover profile (2), restaurants (2), menu (1), cart (5) and orders (6).

| Method | Path | Auth | Summary |
| --- | --- | --- | --- |
| `GET` | `/api/health` | Public | Liveness check (no database access) |
| `GET` | `/api/health/db` | Public | Readiness check executing bounded `SELECT 1` |
| `POST` | `/api/auth/register` | Public | Register user, profile, and allergens atomically |
| `POST` | `/api/auth/login` | Public | Authenticate credentials and issue HS256 bearer JWT |
| `GET` | `/api/me` | Bearer JWT | Retrieve authenticated user identity and profile |
| `PATCH` | `/api/me` | Bearer JWT | Atomically update authenticated user profile preferences |
| `GET` | `/api/restaurants` | Bearer JWT | Search restaurants, returns `restaurants` |
| `GET` | `/api/restaurants/{id}` | Bearer JWT | Restaurant detail with `menu_url` |
| `GET` | `/api/restaurants/{id}/menu` | Bearer JWT | Filtered `restaurant` and `dishes` |
| `GET` | `/api/cart` | Bearer JWT | Read the cart without creating it |
| `POST` | `/api/cart/items` | Bearer JWT | Add quantity and return the cart (201) |
| `PATCH` | `/api/cart/items/{dish_id}` | Bearer JWT | Replace quantity or remove at zero |
| `DELETE` | `/api/cart/items/{dish_id}` | Bearer JWT | Remove an item (204) |
| `DELETE` | `/api/cart` | Bearer JWT | Clear the cart (204) |
| `POST` | `/api/orders/preview` | Bearer JWT | Reprice and issue a pending confirmation |
| `POST` | `/api/orders/confirmations/{confirmation_id}/consent` | Bearer JWT | Approve one step of the exact preview |
| `POST` | `/api/orders` | Bearer JWT | Place once and return `order` (201) |
| `GET` | `/api/orders` | Bearer JWT | List own `orders`, newest first |
| `GET` | `/api/orders/{id}` | Bearer JWT | Return `order` and chronological `events` |
| `POST` | `/api/orders/{id}/cancel` | Bearer JWT | Cancel an eligible order and return `order` |

<details>
<summary>Health, registration, login and profile examples</summary>

### `GET /api/health`
Liveness probe (does not access PostgreSQL).

**Response (`200 OK`):**
```json
{
  "status": "ok"
}
```

### `GET /api/health/db`
Readiness probe executing a bounded `SELECT 1` against PostgreSQL.

**Response (`200 OK`):**
```json
{
  "status": "ok"
}
```

**Response when DB is unreachable or times out (`503 Service Unavailable`):**
```json
{
  "error": {
    "code": "DATABASE_UNAVAILABLE",
    "message": "Database connectivity check failed.",
    "details": {}
  }
}
```

### `POST /api/auth/register`
Creates a user account, profile, and allergen associations atomically in a single transaction.

**Request (`application/json`):**
- `username`: 3–64 chars (`[a-z0-9_.-]`, normalized to lowercase)
- `password`: 8–128 chars (non-blank)
- `diet`: `veg` | `egg` | `nonveg` | `jain`
- `allergens`: list from `dairy`, `egg`, `gluten`, `peanut`, `shellfish`, `soy`, `tree_nut`
- `city`: `Bengaluru` | `Chennai` | `Delhi` | `Hyderabad` | `Mumbai` | `Pune`
- `budget` (optional positive int), `address_line` (optional string), `lat` & `lng` (optional paired finite coordinates)

```json
{
  "username": "demo_user_1",
  "password": "ExampleOnly_73!",
  "diet": "veg",
  "allergens": ["peanut"],
  "city": "Bengaluru",
  "budget": 350,
  "address_line": null,
  "lat": null,
  "lng": null
}
```

**Response (`201 Created`):**
```json
{
  "user": {
    "id": "550e8400-e29b-41d4-a716-446655440000",
    "username": "demo_user_1",
    "profile": {
      "diet": "veg",
      "allergens": ["peanut"],
      "city": "Bengaluru",
      "budget": 350,
      "lat": null,
      "lng": null
    }
  }
}
```

### `POST /api/auth/login`
Verifies credentials with Argon2id (using dummy verification for unknown usernames) and returns a signed HS256 bearer JWT.

**Request (`application/json`):**
```json
{
  "username": "demo_user_1",
  "password": "ExampleOnly_73!"
}
```

**Response (`200 OK`):**
```json
{
  "token": "<access-token>",
  "token_type": "bearer",
  "expires_in": 3600
}
```

### `GET /api/me`
Returns the authenticated user's identity and profile directly as `UserOut`. Registration wraps this object in `user`. Account identity comes from the verified JWT `sub` claim. Query parameters cannot override the target account.

**Request:**
```http
GET /api/me HTTP/1.1
Authorization: Bearer <JWT_TOKEN_PLACEHOLDER>
```

**Response (`200 OK`):**
```json
{
  "id": "550e8400-e29b-41d4-a716-446655440000",
  "username": "demo_user_1",
  "profile": {
    "diet": "veg",
    "allergens": ["peanut"],
    "city": "Bengaluru",
    "budget": 350,
    "lat": null,
    "lng": null
  }
}
```

Allergens are returned sorted deterministically. `password_hash`, `role`, `address_line`, and internal secrets are never exposed.

**Unauthenticated response (`401 Unauthorized`, header `WWW-Authenticate: Bearer`):**
```json
{
  "error": {
    "code": "UNAUTHENTICATED",
    "message": "Authentication required.",
    "details": {}
  }
}
```

### `PATCH /api/me`
Partially updates the authenticated user's profile and allergen associations in a single atomic transaction.

**Supported mutable fields:** `diet`, `allergens`, `city`, `budget`, `address_line`, `lat`, `lng`.

**Request behavior & validation:**
- **Omitted fields:** Preserved unchanged.
- **Explicit `null`:** Allowed for `budget`, `address_line`, and paired `lat` + `lng` to clear stored values; rejected (`422 VALIDATION`) for non-nullable `diet`, `city`, and `allergens`.
- **Empty allergen list (`[]`):** Clears all allergen associations for the user. Duplicate allergen tokens are deduplicated.
- **Empty JSON body (`{}`):** Returns `200 OK` with the current profile without issuing writes or advancing `updated_at`.
- **Repeated identical update:** Returns `200 OK` without advancing `updated_at`.
- **Strict numeric types:** `budget` rejects booleans, numeric strings, fractional numbers, non-positive values, and values above PostgreSQL INT32 max (`2147483647`). `lat`/`lng` reject booleans, numeric strings, `NaN`, and `±Infinity`, enforce `[-90, 90]` / `[-180, 180]`, and must form a valid pair against locked persisted values.
- **`address_line`:** Writable and persisted (`VARCHAR(255)`, embedded U+0000 NUL characters rejected with `422`), omitted from the returned `ProfileOut` response.
- **Immutable/unknown fields:** Any extra field (`id`, `user_id`, `username`, `password`, `password_hash`, `role`, `created_at`, etc.) is rejected with `422 VALIDATION`.

**Example request (`application/json`):**
```json
{
  "budget": 600,
  "allergens": ["dairy", "soy"]
}
```

**Response (`200 OK`):**
```json
{
  "id": "550e8400-e29b-41d4-a716-446655440000",
  "username": "demo_user_1",
  "profile": {
    "diet": "veg",
    "allergens": ["dairy", "soy"],
    "city": "Bengaluru",
    "budget": 600,
    "lat": null,
    "lng": null
  }
}
```

Errors return `401 UNAUTHENTICATED` (with `WWW-Authenticate: Bearer`) for missing/invalid/expired/nonexistent-user tokens and `422 VALIDATION` for invalid request payloads.

</details>

## Shopping and Order Rules

### Diet and allergens

| Profile diet | Eligible dishes before allergen exclusions |
| --- | --- |
| `veg` | Vegetarian only |
| `jain` | Vegetarian **and** `jain_friendly=true` |
| `egg` | Vegetarian or egg |
| `nonveg` | Any dish type |

The [compatibility policy](backend/app/services/compatibility.py) excludes any dish with a matching profile allergen. An egg allergy also blocks `veg_type=egg` even if the dish lacks the egg tag. Menu filters can only narrow the profile's choices. `exclude_allergens` adds exclusions, and false flags cannot relax the profile.

**Discovery** defaults to the profile city and `open_only=true`. It accepts `city`, `cuisine`, `name_query`, `open_only`, `veg_safe` and `max_price_band`. By default, `veg_safe` applies to vegetarian and Jain profiles. When enabled it requires at least one vegetarian dish that also meets the profile's allergen restrictions and, for Jain users, is Jain-friendly. Disabling this discovery filter never relaxes menu or cart safety.

**Menus** support `veg_only`, `jain_friendly`, `max_price`, `spice_min`, `spice_max` and `exclude_allergens`. Price and spice bounds are inclusive. Use dish IDs because names repeat.

### Restaurant availability and ETA

The persisted open flag must be true and the current time in `Asia/Kolkata` must fall within the restaurant's hours. Opening is inclusive and closing is exclusive. An overnight window of `18:00-02:00` includes 01:59 and excludes 02:00. Malformed or equal boundaries count as closed. Authenticated users can still browse closed restaurants' menus.

- Discovery shows travel time using haversine distance at 20 km/h, rounded up to whole minutes with a five-minute minimum.
- Orders add the **longest** dish preparation time. Extra portions do not multiply preparation time.
- Paired profile coordinates take precedence (`eta_source=user_coordinates`, `eta_is_estimated=false`). Otherwise the service averages all restaurants in the relevant city, including closed ones (`city_centroid`, `true`). Discovery uses the restaurant city. Orders use the profile city and deterministic decimal aggregation. If neither source is available the API returns `422 VALIDATION`.
- In the supplied Bengaluru dataset, `R001` has 27 minutes of centroid travel. `D0001` adds 10 minutes for a **37-minute order ETA**.

### Cart management

The verified JWT selects the owner. `GET /api/cart` returns a consistent snapshot with `restaurant`, `items`, `subtotal`, `warnings` and `version`. A first read returns an empty cart at version 0 without creating a row. The first successful add creates the user's single active cart.

- Additions accumulate by dish ID (1–50 per line). PATCH replaces the quantity (0–50). Zero removes the item. Removal and clearing remain available if ordering becomes unsafe.
- A different restaurant triggers `409 CART_RESTAURANT_MISMATCH`. Only after explicit approval, repeat the add with `confirm_switch=true`. The replacement is atomic. A failed switch preserves the original cart.
- Writes lock the profile before the active cart. Effective changes increment the version and expire pending confirmations. An unchanged quantity or clearing an already empty cart preserves the version.
- The server controls prices. A request `budget` on add or preview overrides the profile budget for that operation. Exceeding it produces `BUDGET_WARNING`. Diet, allergens and availability remain mandatory.

### Preview, consent and placement

**Only `POST /api/orders` creates an order.** Preview and consent each have a separate purpose.

1. **Preview** rechecks eligibility, refreshes changed price snapshots (bumping the cart version), sums whole-rupee dish prices × quantities without fees or taxes, and computes ETA. It expires older pending previews and issues a single-use UUID with a default **300-second** lifetime. The fingerprint binds the user, cart and version, restaurant, items, prices, total, profile preferences and resolved delivery data.
2. **Consent** records each explicit approval through the dedicated authenticated endpoint. The request echoes the preview's exact fingerprint and total. The server verifies ownership, expiry, step order, live state and availability. A chat reply or an LLM boolean cannot authorize an order.
3. **Placement** takes only `confirmation_id`. It rechecks the live cart, prices, profile, delivery details, restrictions and approvals. A single transaction writes the order, immutable item snapshots and first event, claims the confirmation once, expires other pending confirmations and empties the cart. The cart stays active, loses its restaurant association and advances one version. Failure rolls back the entire transaction.

| Final total | Explicit approvals |
| --- | --- |
| ₹1,999 | One consent |
| ₹2,000 | One consent |
| ₹2,001 | Two separate consents |

The second approval applies **strictly above ₹2,000**, regardless of budget.

### Tracking and cancellation

History lists the caller's orders newest first. Detail returns an order summary and chronological status events. Other users' order IDs return `404 ORDER_NOT_FOUND`.

`PLACED → ACCEPTED → PREPARING → OUT_FOR_DELIVERY → DELIVERED`

Cancellation is allowed from `PLACED` or `ACCEPTED` only and appends a `CANCELLED` event. Forward transitions are internal service operations. Automatic progression is pending.

## Swagger Evaluator Walkthrough

Use a fresh synthetic account on a local evaluation instance. The following steps write account, cart and order records. For each request, select **Try it out**, enter the values and select **Execute**. Use the IDs and fingerprint returned by your own session.

### Sign in and choose a dish

1. Open `/docs` on the [configured port](#local-installation-and-setup-windows-powershell). Check both health endpoints.
2. Register with `POST /api/auth/register` (201). Choose a unique username and a fresh local password. The values below are synthetic.

   ```json
   {"username":"demo_user_1","password":"ExampleOnly_73!","diet":"veg","allergens":["peanut"],"city":"Bengaluru","budget":350}
   ```

3. Send only the same username and password to `POST /api/auth/login` (200).

   ```json
   {"username":"demo_user_1","password":"ExampleOnly_73!"}
   ```

4. Copy `token`, select **Authorize**, paste the raw value into **HTTPBearer** without quotes or a `Bearer ` prefix, then select **Authorize** and **Close**.
5. Read `GET /api/me`. Optionally PATCH `/api/me` with `{"budget":600}` and read it again. Registration wraps `user`, while both profile operations return the user directly.
6. Run `GET /api/restaurants` with `city=Bengaluru` and `open_only=true`. Inspect `GET /api/restaurants/R001`. The example assumes `R001` is open (10:00–23:00 IST, closing time excluded).
7. Run `GET /api/restaurants/R001/menu` with `veg_only=true`, `max_price=350`, `spice_min=4` and `exclude_allergens=peanut`. Choose `D0001`, Mysore Masala Dosa. If closed, choose an open compatible restaurant and use its actual dish ID, price and ETA throughout. If none are open, retry during operating hours.

### Build and approve the order

8. Read `GET /api/cart`. Send `{"dish_id":"D0001","quantity":1}` to `POST /api/cart/items` (201). The server returns the updated cart with a ₹343 subtotal.
9. PATCH `/api/cart/items/D0001` with `{"quantity":2}` (₹686). To exercise two approvals, use `{"quantity":6}` instead (₹2,058). A budget warning is expected in either case.
10. Call `POST /api/orders/preview` with `{}`. Review `items`, `total_amount`, `eta_minutes`, `expires_at` and `requires_second_confirmation`. Copy `confirmation_id` and the 64-character `order_fingerprint`. The returned `consent_url` points to a planned web page. Use the REST endpoint in step 11.
11. After explicit approval, call `POST /api/orders/confirmations/{confirmation_id}/consent` with the returned ID in the path. Replace **both** example verification values with the returned fingerprint and integer total.

    ```json
    {"step":1,"order_fingerprint":"0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef","total_amount":686}
    ```

12. For the ₹2,058 example, use `2058` in step 1. Expect `ready_to_place=false`. Review the total again and obtain a second explicit approval. Send a **separate** request to the same endpoint with `step` changed to `2` and the same fingerprint and total. Proceed only when `ready_to_place=true`. If the preview expires or changes, preview again and repeat approval.

    For the high-value example, replace the sample fingerprint with the one from the ₹2,058 preview.

    ```json
    {"step":2,"order_fingerprint":"abcdef0123456789abcdef0123456789abcdef0123456789abcdef0123456789","total_amount":2058}
    ```

### Place, track and cancel

13. Submit `POST /api/orders` with only the approved UUID. Replace the synthetic ID below. Expect `201` and `order.status=PLACED`. Save `order.id` and verify the empty cart via `GET /api/cart`.

    ```json
    {"confirmation_id":"c9f01234-5678-4abc-9def-0123456789ab"}
    ```

14. Use `GET /api/orders`, then `GET /api/orders/{id}` with **order.id** to inspect the timeline.
15. While eligible, call `POST /api/orders/{id}/cancel` with `{"reason":"Local walkthrough"}`. Fetch detail again to see `CANCELLED`. Select **Authorize → Logout** to clear authorization.

## Error Handling

Errors use a consistent JSON envelope. For example, placement before step 1 returns HTTP 409.

```json
{"error":{"code":"CONSENT_REQUIRED","message":"Explicit user consent is required before placing an order.","details":{}}}
```

| Response | How to proceed |
| --- | --- |
| 401 `UNAUTHENTICATED` | Log in and authorize with a valid bearer token. |
| 404 `RESTAURANT_NOT_FOUND`, `DISH_NOT_FOUND` or `ORDER_NOT_FOUND` | Check the selected ID and account. |
| 409 `RESTAURANT_CLOSED` or `CART_RESTAURANT_MISMATCH` | Choose an available restaurant and obtain approval before switching carts. |
| 409 `CONSENT_REQUIRED` or `SECOND_CONSENT_REQUIRED` | Obtain the missing approval for the same valid preview. |
| 409 `CONFIRMATION_INVALID` or `CONSENT_ALREADY_RECORDED` | Check the account, preview ID, fingerprint, amount and last approved step. |
| 409 `CONFIRMATION_EXPIRED`, `CART_CHANGED` or `CONFIRMATION_STALE` | Preview again and obtain fresh consent. Ordinary cart edits expire the previous confirmation. `CART_CHANGED` covers drift while still pending. |
| 409 `CONFIRMATION_REPLAYED` or `INVALID_STATE_TRANSITION` | Check order history and the current status. |
| 422 `VALIDATION`, `EMPTY_CART`, `QUANTITY_LIMIT`, `DIET_VIOLATION` or `ALLERGEN_VIOLATION` | Correct the request or select compatible dishes. |
| 429 `RATE_LIMITED` or 503 `DATABASE_UNAVAILABLE` | Wait for the rate limit window or check database readiness. |

---

## Authentication and Security

- **Password Hashing:** `argon2-cffi` (`PasswordHasher` Argon2id), offloaded from the async event loop via `asyncio.to_thread`. Unknown-username logins execute a dummy Argon2id verification to reduce timing differences.
- **JWT Validation:** HS256-only (`PyJWT`) with mandatory `sub`, `iss`, `aud`, and `exp` claims, UUID `sub` parsing, integer UTC epoch-second `iat` validation, and strict future-timestamp rejection. Invalid or malformed tokens return controlled HTTP `401` (`UNAUTHENTICATED`) responses.
- **Reusable Bearer Dependencies & Isolation:** `backend/app/api/deps.py` provides `HTTPBearer(auto_error=False)` dependencies (`get_current_user_id`, `get_current_user`) returning controlled `401` responses with `WWW-Authenticate: Bearer`. Account identity is derived solely from the verified JWT `sub`; cross-user access or identity spoofing is prevented.
- **Consistent Retrieval & Strict Partial Updates:** `GET /api/me` loads `User`, `UserProfile`, and `UserAllergen` in a single SQL snapshot (`joinedload`) without exclusive locks. `PATCH /api/me` enforces strict Pydantic v2 validation (`extra="forbid"`, strict numeric checks, non-nullable OpenAPI consistency for `diet`/`city`/`allergens`, and embedded U+0000 NUL rejection in `address_line` on both registration and profile updates).
- **Atomic Updates, Row Locking & Timestamps:** Profile updates run in a single service-owned transaction with `SELECT ... FOR UPDATE` on `user_profiles`, diffed allergen synchronization, full rollback on failure, and database-side monotonic `updated_at` advancement assigned before allergen DML so premature autoflush cannot regress timestamps. Empty `{}` and identical updates preserve `updated_at`.
- **Rate Limiting:** Per-IP in-memory sliding-window limiter (`5/min` on `/api/auth/register`, `10/min` on `/api/auth/login`) with bounded key capacity (`429 RATE_LIMITED`).
- **Database Transaction Handling:** Registration fails fast if `JWT_SECRET` is invalid/missing before writing to the database, and rolls back `users`, `user_profiles`, and `user_allergens` atomically on failure. Duplicate case-insensitive usernames (`uq_users_username_lower`) return `409 CONFLICT`.
- **Structured errors** use [redacted details](#error-handling). Internal defects return a generic `500 INTERNAL_ERROR` without stack traces.
- **Secret Redaction:** Application-managed loggers (`twiggy_genie`, `uvicorn.error`, `uvicorn.access`, `sqlalchemy.engine*`, `sqlalchemy.pool*`) and handlers registered through `configure_logging()` / `register_logging_handler()` redact database URLs, passwords, Argon2id hashes, authorization headers, access-log query strings, compact JWTs (including non-`eyJ` headers), and exception tracebacks. Handlers installed outside application control are left unmodified.
- **Database Test Isolation:** `backend/app/db/validation.py` validates target URLs with both `urlparse` and SQLAlchemy `make_url()`, restricting mutating tests exclusively to `twiggy_genie_m12_test` on `localhost`/`127.0.0.1:5433`.

---

## Testing

> **Warning:** `backend/tests/test_db_schema.py` executes Alembic `downgrade base` and `upgrade head` round-trips, and mutating suites delete and recreate test rows. **Never** point `TEST_DATABASE_URL` at the main `twiggy_genie` database. Tests enforce `APPROVED_TEST_DB = "twiggy_genie_m12_test"` and will refuse to run against any other database.

### 1. Create the disposable test database

Run this once if the test database does not exist. Use only `twiggy_genie_m12_test` for automated test mutations. The main development database `twiggy_genie` must never be a test target.

```powershell
docker exec twiggy-genie-pg psql -U twiggy_user -d twiggy_genie -c "CREATE DATABASE twiggy_genie_m12_test;"
```

### 2. Configure `TEST_DATABASE_URL` without printing or embedding credentials

From the repository root, derive `TEST_DATABASE_URL` directly from `.env` using `build_test_database_url()` (which replaces only the database name with `twiggy_genie_m12_test`):

```powershell
$env:TEST_DATABASE_URL = python -c "import sys; sys.path.insert(0, 'backend'); from app.core.config import get_settings; from app.db.validation import build_test_database_url; print(build_test_database_url(get_settings().database_url.get_secret_value()))"
```

### 3. Run the database schema suite first (initializes disposable DB schema)

> **Important:** Standalone Alembic (`backend/alembic/env.py`) loads `DATABASE_URL` from `.env` or the process environment. Setting `TEST_DATABASE_URL` alone does **not** redirect standalone `python -m alembic upgrade head` commands—do not rely on `TEST_DATABASE_URL` with standalone Alembic.

Instead, `TestDatabaseFoundation` (`tests.test_db_schema`) validates `TEST_DATABASE_URL` against `APPROVED_TEST_DB` (`twiggy_genie_m12_test`), verifies `SELECT current_database() == 'twiggy_genie_m12_test'`, redirects `DATABASE_URL` in-process, and runs `alembic upgrade head` automatically. The remaining integration suites expect that schema to exist. Keep the [original dataset](#dataset-prerequisite) available for catalog fixtures.

From the **repository root** (`twiggy-genie/`) with `.venv` activated and `$env:TEST_DATABASE_URL` set, run the schema suite first and confirm it succeeds before running the remaining suites:

```powershell
Push-Location backend
try {
    # Step 3: Initialize schema and run database foundation tests on twiggy_genie_m12_test
    python -m unittest tests.test_db_schema -v

    # Step 4: Confirm successful schema initialization before proceeding
    if ($LASTEXITCODE -ne 0) {
        throw "Schema initialization/tests failed; aborting remaining suites."
    }

    # Optional individual checks once the schema is ready
    python -m unittest tests.test_api_foundation -v
    if ($LASTEXITCODE -ne 0) { throw "API foundation tests failed." }
    python -m unittest tests.test_seed -v
    if ($LASTEXITCODE -ne 0) { throw "Seed tests failed." }
    python -m unittest tests.test_auth -v
    if ($LASTEXITCODE -ne 0) { throw "Auth tests failed." }
    python -m unittest tests.test_profile -v
    if ($LASTEXITCODE -ne 0) { throw "Profile tests failed." }
} finally {
    Pop-Location
}
```

### 4. Run the complete regression suite

Run discovery across all 14 modules after step 3. Discovery orders modules alphabetically, so an empty database needs the schema suite first.

```powershell
Push-Location backend
try {
    python -m unittest discover -s tests -p "test_*.py" -v
    if ($LASTEXITCODE -ne 0) { throw "Complete regression suite failed." }
} finally {
    Pop-Location
}
```

For a focused check of the 30 order methods after schema initialization, run the following from the repository root with the same isolated test environment.

```powershell
Push-Location backend
try {
    python -m unittest tests.test_order_service tests.test_order_tracking tests.test_orders -v
    if ($LASTEXITCODE -ne 0) { throw "Order checks failed." }
} finally {
    Pop-Location
}
```

### Automated test inventory

Static inspection of [backend/tests](backend/tests/) found **125 test methods across 14 modules**. Counts refer to `unittest` methods, excluding individual subtests.

| Module | Methods | Coverage |
| --- | ---: | --- |
| `test_db_schema.py` | 9 | Schema, migration round trips and constraints |
| `test_api_foundation.py` | 9 | Lifecycle, health, CORS, errors and logging |
| `test_seed.py` | 8 | Validation, target safety and transactional seeding |
| `test_auth.py` | 13 | Registration, JWTs and rate limits |
| `test_profile.py` | 10 | Ownership, strict updates and concurrency |
| `test_restaurant_service.py` | 9 | Availability, ETA and discovery |
| `test_restaurants.py` | 8 | Discovery and detail HTTP contracts |
| `test_menu_service.py` | 5 | Dietary and allergen filtering |
| `test_menus.py` | 4 | Menu HTTP contracts |
| `test_cart_service.py` | 10 | Locks, snapshots and restaurant switching |
| `test_cart.py` | 10 | Cart ownership, validation and HTTP concurrency |
| `test_order_service.py` | 17 | Preview, consent, expiry, rollback and placement races |
| `test_order_tracking.py` | 5 | Transitions, timeline and cancellation |
| `test_orders.py` | 8 | Order HTTP flows, threshold boundaries and OpenAPI inventory |
| **Total** | **125** | **14 modules** |

### Previously reported verification

These are historical execution results. This documentation update checked the source inventory only and did not rerun any suite or dependency checks.

| Check | Reported result |
| --- | --- |
| Full regression run 1 | 125/125 passed |
| Full regression run 2 | 125/125 passed |
| Alternate-order regression | 125/125 passed |
| Independent focused order verification | 30/30 passed |
| `python -m pip check` | Passed |

The earlier M2.3 checkpoint covered 49 methods in the first five modules. Both standard runs and its alternate-order run passed 49/49.

---

## Live Verification Status

The previous local verification reported **10/10 live order checks, including login**. This aggregate does not establish live order placement against `twiggy_genie`. The automated tests cover placement and rollback on the isolated test database. No live requests were made for this documentation update.

Earlier manual checks covered the following behavior.

- Application health (`GET /api/health`) and database health (`GET /api/health/db`)
- Account registration (`POST /api/auth/register`) and Argon2id password storage
- Successful login (`POST /api/auth/login`), JWT signature and claims validation
- Incorrect password rejection and duplicate registration rejection
- Authenticated profile retrieval (`GET /api/me`) and unauthenticated profile rejection (`401`)
- Profile budget update and persistence (`PATCH /api/me`), negative budget rejection (`422`), and restoration of the original profile value

---

## Demo Access and Deployment

Public cloud deployment and dedicated demo user credentials are **pending**.

Use the [Swagger evaluator walkthrough](#swagger-evaluator-walkthrough) with a fresh local account.

---

## Architecture Documentation

Detailed design documents live in `docs/`:

- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) — System boundaries, component interactions, and deployment shape
- [docs/API_DESIGN.md](docs/API_DESIGN.md) — Implemented REST contracts, error taxonomy and planned SSE interface
- [docs/DATABASE_DESIGN.md](docs/DATABASE_DESIGN.md) — PostgreSQL 16 schema, constraints, enums, and indexing
- [docs/MCP_DESIGN.md](docs/MCP_DESIGN.md) — Streamable HTTP `/mcp` server and 8-tool specification
- [docs/AGENT_DESIGN.md](docs/AGENT_DESIGN.md) — Genie agent loop, confirmation policies, and prompt-injection defenses
- [docs/SECURITY_AND_GUARDRAILS.md](docs/SECURITY_AND_GUARDRAILS.md) — Auth, rate limiting, data isolation, and safety invariants
- [docs/IMPLEMENTATION_PLAN.md](docs/IMPLEMENTATION_PLAN.md) — Sequenced milestone plan (M1–M8) and acceptance criteria

---

## AI Usage Log

### Day 1 — Foundation, authentication and profiles

| Tool | Role in Development |
| --- | --- |
| **ChatGPT** | Requirement analysis, architecture discussion, implementation planning, and Git workflow guidance |
| **Antigravity** | Implementation assistance, test creation, debugging, and corrective implementation |
| **Codex** | Independent source review, security and correctness audits, and regression review |

#### Validation and corrective process
Development followed an iterative cycle combining AI-assisted implementation, independent source audits, corrective implementation, isolated PostgreSQL regression testing against `twiggy_genie_m12_test`, and manual live API verification. AI suggestions were evaluated against approved architecture contracts, source inspection, automated test evidence, and live endpoint checks. Concrete Day 1 issues identified and corrected through this process include:
- **Database isolation:** Enforcing dual URL parsing (`urlparse` + SQLAlchemy `make_url`) to guarantee mutating tests target only `twiggy_genie_m12_test`.
- **Migration ordering & Alembic logging isolation:** Ensuring clean `downgrade base` / `upgrade head` round-trips without schema drift, and guarding `fileConfig` via `configure_logger` so programmatic migrations do not disable application or Uvicorn loggers.
- **Authentication & profile rollback:** Verifying `register_user()` fails before DB commit on invalid `JWT_SECRET` and confirming atomic rollback on mid-transaction failures for both registration and profile updates.
- **JWT timestamp validation & deterministic testing:** Enforcing integer-only UTC `iat` claims with strict future-time rejection (`401 UNAUTHENTICATED`), and pinning both `app.core.security.datetime` and `jwt.api_jwt.datetime` in boundary tests.
- **Profile API design & transaction ownership:** Keeping `GET`/`PATCH /api/me` on bare `UserOut`, omitting `address_line` from `ProfileOut`, preserving `updated_at` on no-ops, and avoiding commits inside reusable auth dependencies.
- **Consistent retrieval & row locking:** Switching profile reads to a single-statement `joinedload` snapshot and verifying `SELECT FOR UPDATE` lock contention via `pg_locks`.
- **Premature autoflush & timestamp ordering:** Moving monotonic `GREATEST(clock_timestamp(), updated_at + INTERVAL '1 microsecond')` assignment before allergen `DELETE` DML so SQLAlchemy autoflush cannot regress `updated_at`.
- **Logging redaction:** Extending `AccessQuerySanitizingFilter` and `SecretRedactionFilter` to cover descendant loggers, late-registered handlers, access-log exceptions/tracebacks, and non-`eyJ` compact JWT headers.

### Day 2 — Discovery, cart and order placement

ChatGPT supported planning and review discussions. Antigravity assisted with restaurant discovery, IST availability, ETA, dietary compatibility, menu browsing, cart management, preview, explicit consent and atomic placement. Codex provided independent source reviews. Corrective work and testing covered concurrent writes, rollback and deterministic order centroids, which use decimal aggregation before conversion to floating point.

### Day 3 — Order lifecycle and handover

Work continued on order history, tracking, cancellation and REST integration, including an IST import correction. Regression testing and manual API verification informed the handover from Antigravity to Codex. Codex reviewed the implementation, checked the route and test inventories against source, and synchronized the M1–M4 documentation. Human verification included checking live API behavior and reviewing the reported results.

---

## Current Limitations and Roadmap

- Forward order transitions are internal. Automatic progression and the human-facing `consent_url` page are pending. Use the authenticated REST consent endpoint today.
- `address_line` is persisted on registration and profile updates and omitted from `ProfileOut`. ETA falls back to a city centroid when profile coordinates are absent.
- Authentication rate limits are in memory per process. Log redaction covers application-managed loggers and handlers.
- Planned evaluation must handle missing catalog matches for intents 5, 6, 15 and 29. See the [implementation plan](docs/IMPLEMENTATION_PLAN.md) for the original expectations and integration constraints.

| Planned milestone | Deliverable |
| --- | --- |
| M5 | Eight authenticated tools over Streamable HTTP at `/mcp` |
| M6 | Genie agent with bounded tool calling, persisted history and `POST /api/chat` SSE |
| M7 | React + Vite web client with a live cart, explicit approval UI and tracking |
| M8 | Evaluation of all 40 intents, deployment and competition submission |
