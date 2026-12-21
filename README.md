# Twiggy Genie

Twiggy Genie is an AI-powered conversational food ordering assistant under active development for the **India AI Open — Round 2 (AI Engineer — Build)** competition.

It is designed around a deterministic commerce backend (PostgreSQL, FastAPI, SQLAlchemy, Alembic) with strict safety guardrails for dietary preferences, allergen exclusions, restaurant operating hours, and explicit backend-verified order consent, paired with an MCP tool server and a streaming conversational AI agent.

**Current scope:** Milestones **M1.1–M2.3** are implemented, audited, live-verified locally, and committed (project foundation, PostgreSQL schema and migrations, FastAPI core, dataset validation and transactional seeding, registration/login with Argon2id and HS256 JWTs, and authenticated user profile retrieval and updates). The remainder of **M2** (restaurant discovery and menu browsing), plus cart and order workflows, the `/mcp` server, the conversational agent, the React frontend, the 40-intent evaluation harness, and public deployment are planned in subsequent milestones.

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
- [Swagger Authentication](#swagger-authentication)
- [Authentication and Security](#authentication-and-security)
- [Testing](#testing)
- [Live Verification Status](#live-verification-status)
- [Demo Access and Deployment](#demo-access-and-deployment)
- [Architecture Documentation](#architecture-documentation)
- [AI Usage Log (Day 1)](#ai-usage-log-day-1)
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
| Restaurant discovery | Planned | Deterministic city, diet, allergen, spice, and IST `open_hours` filtering (**M2**) |
| Menu browsing | Planned | Restaurant detail and filtered menu endpoints (**M2**) |
| Cart management | Planned | Row-locked cart mutations, restaurant-switch guard, deterministic diet/allergen/availability validators (**M3**) |
| Order placement and tracking | Planned | Two-step backend consent (`> ₹2,000`), guarded `place_order`, state machine, ETA calculation (**M4**) |
| MCP server | Planned | Streamable HTTP `/mcp` server exposing 8 typed tools with bearer JWT auth (**M5**) |
| Conversational AI agent | Planned | Bounded tool-calling orchestrator with SSE streaming and prompt-injection defense (**M6**) |
| Frontend | Planned | React + Vite client with chat SSE pane, live cart panel, and consent UI (**M7**) |
| Evaluation framework | Planned | Automated 40-intent end-to-end evaluation harness (**M8**) |
| Deployment | Planned | Public hosting and containerized deployment pending |

---

## System Architecture

The diagram below distinguishes the **implemented backend foundation (M1.1–M2.3)** from **planned components (remaining M2–M8)**. Full architectural specifications are in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

```mermaid
flowchart LR
    subgraph Client["Client & External Consumers (Planned)"]
        FE["React + Vite Frontend (M7)"]
        EVAL["40-Intent Eval Harness (M8)"]
        MCP_CLIENT["External MCP Client (M5)"]
    end

    subgraph API["FastAPI Process (Implemented Core + Planned Modules)"]
        HEALTH["GET /api/health & /api/health/db (Implemented)"]
        AUTH["POST /api/auth/register & /login (Implemented)"]
        DEPS["HTTPBearer JWT Auth Dependency (Implemented)"]
        PROFILE["GET & PATCH /api/me + Profile Service (Implemented)"]
        CORE["Config, Logging Redaction, Error Envelope, Rate Limiter (Implemented)"]
        CATALOG["Catalog, Cart & Order Routes (Planned M2-M4)"]
        AGENT["Genie Agent & /api/chat SSE (Planned M6)"]
        MCP["Streamable HTTP /mcp Server (Planned M5)"]
    end

    subgraph Data["Data Layer (Implemented)"]
        PG[("PostgreSQL 16<br/>14 App Tables + alembic_version (15 Total)<br/>Alembic d6557ed94fa3")]
        SEED["scripts/seed.py<br/>Dataset Validator & Loader"]
    end

    FE -.-> AUTH
    FE -.-> PROFILE
    FE -.-> CATALOG
    FE -.-> AGENT
    EVAL -.-> AGENT
    MCP_CLIENT -.-> MCP

    AUTH --> CORE
    HEALTH --> CORE
    PROFILE --> DEPS
    DEPS --> CORE
    DEPS --> PG
    AUTH --> PG
    HEALTH --> PG
    PROFILE --> PG
    SEED --> PG

    CATALOG -.-> DEPS
    CATALOG -.-> PG
    MCP -.-> CATALOG
    AGENT -.-> MCP
```

---

## Technology Stack

### Implemented
- **Language & Runtime:** Python 3.12
- **Web Framework:** FastAPI, Uvicorn (`uvicorn[standard]`), HTTPX
- **Database & Migrations:** PostgreSQL 16, SQLAlchemy (async), `asyncpg`, Alembic
- **Configuration & Validation:** Pydantic v2, `pydantic-settings`, `python-dotenv`
- **Security:** `argon2-cffi==25.1.0` (Argon2id password hashing), `PyJWT==2.15.1` (HS256)
- **Testing:** `unittest` (`IsolatedAsyncioTestCase` / `TestCase`) with FastAPI `TestClient`

### Planned
- **AI & Tooling:** Provider-agnostic LLM client (M6), Streamable HTTP MCP server at `/mcp` (M5)
- **Frontend:** React + Vite with SSE streaming and custom UI (M7)
- **Evaluation:** End-to-end 40-intent behavioral and guardrail evaluation suite (M8)

---

## Repository Structure

Tracked structure in Git (directories excluded by `.gitignore` such as `.venv/`, `.env`, and `data/raw/twiggy_genie_v1/` are not included in a fresh clone; `eval/` and `frontend/` are currently empty placeholders awaiting M7–M8):

```text
twiggy-genie/
├── .env.example
├── .gitignore
├── README.md
├── backend/
│   ├── alembic.ini
│   ├── requirements.txt
│   ├── alembic/
│   │   ├── env.py
│   │   ├── README
│   │   ├── script.py.mako
│   │   └── versions/
│   │       └── d6557ed94fa3_initial_schema.py
│   ├── app/
│   │   ├── main.py
│   │   ├── __init__.py
│   │   ├── api/
│   │   │   ├── __init__.py
│   │   │   ├── deps.py
│   │   │   ├── router.py
│   │   │   └── routes/
│   │   │       ├── __init__.py
│   │   │       ├── auth.py
│   │   │       ├── health.py
│   │   │       └── profile.py
│   │   ├── core/
│   │   │   ├── __init__.py
│   │   │   ├── config.py
│   │   │   ├── errors.py
│   │   │   ├── logging.py
│   │   │   ├── rate_limit.py
│   │   │   └── security.py
│   │   ├── db/
│   │   │   ├── __init__.py
│   │   │   ├── base.py
│   │   │   ├── errors.py
│   │   │   ├── session.py
│   │   │   └── validation.py
│   │   ├── models/
│   │   │   ├── __init__.py
│   │   │   ├── cart.py
│   │   │   ├── catalog.py
│   │   │   ├── chat.py
│   │   │   ├── enums.py
│   │   │   ├── order.py
│   │   │   └── user.py
│   │   ├── schemas/
│   │   │   ├── __init__.py
│   │   │   ├── auth.py
│   │   │   └── profile.py
│   │   └── services/
│   │       ├── __init__.py
│   │       ├── auth_service.py
│   │       ├── profile_service.py
│   │       └── seed_service.py
│   └── tests/
│       ├── test_api_foundation.py
│       ├── test_auth.py
│       ├── test_db_schema.py
│       ├── test_profile.py
│       └── test_seed.py
├── docs/
│   ├── AGENT_DESIGN.md
│   ├── API_DESIGN.md
│   ├── ARCHITECTURE.md
│   ├── DATABASE_DESIGN.md
│   ├── IMPLEMENTATION_PLAN.md
│   ├── MCP_DESIGN.md
│   └── SECURITY_AND_GUARDRAILS.md
└── scripts/
    └── seed.py
```

---

## Prerequisites

- **Python:** 3.12
- **PostgreSQL:** 16 (via Docker Desktop or local service)
- **Docker Desktop:** Recommended for running PostgreSQL 16 cleanly
- **Git:** For cloning the repository
- **Required Local Ports:**
  - `5433` (PostgreSQL host binding on `127.0.0.1:5433`)
  - `8001` (FastAPI / Uvicorn API server on `127.0.0.1:8001`)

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

All commands below are for a **fresh installation**, starting from the repository root (`twiggy-genie/`) using relative paths.

### 1. Clone the repository and create a virtual environment

```powershell
git clone https://github.com/Gurunath917/twiggy-genie.git
cd twiggy-genie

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

From the repository root:

```powershell
Push-Location backend
python -m alembic upgrade head
Pop-Location
```

### 5. Validate the dataset and seed the main database

Ensure `data/raw/twiggy_genie_v1/` is populated (see [Dataset Prerequisite](#dataset-prerequisite)), then run from the repository root:

```powershell
python scripts\seed.py --validate-only
python scripts\seed.py --target-db main --confirm-main
```

### 6. Start the FastAPI server

From the repository root:

```powershell
Push-Location backend
python -m uvicorn app.main:app --host 127.0.0.1 --port 8001
Pop-Location
```

Open Swagger UI at `http://127.0.0.1:8001/docs` or verify `GET http://127.0.0.1:8001/api/health`.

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
| `API_HOST` | No | `127.0.0.1` | API bind host |
| `API_PORT` | No | `8001` | API bind port (`1`–`65535`) |
| `DB_HEALTH_TIMEOUT_SECONDS` | No | `2.0` | Bounded timeout for `/api/health/db` |
| `AUTH_RATE_LIMIT_REGISTER_PER_MIN` | No | `5` | Per-IP registration requests per 60s window |
| `AUTH_RATE_LIMIT_LOGIN_PER_MIN` | No | `10` | Per-IP login requests per 60s window |

If a database password contains special characters when embedded in `DATABASE_URL`, percent-encode it in the URL. `Settings.require_jwt_secret()` parses `DATABASE_URL` with SQLAlchemy's `make_url()` to ensure `JWT_SECRET` cannot match the decoded database password.

---

## Implemented API Endpoints

Interactive OpenAPI / Swagger documentation is available locally at:
`http://127.0.0.1:8001/docs`

There are **6 implemented application operations** across **5 unique OpenAPI paths**:

| Method | Path | Auth | Summary |
| --- | --- | --- | --- |
| `GET` | `/api/health` | Public | Liveness check (no database access) |
| `GET` | `/api/health/db` | Public | Readiness check executing bounded `SELECT 1` |
| `POST` | `/api/auth/register` | Public | Register user, profile, and allergens atomically |
| `POST` | `/api/auth/login` | Public | Authenticate credentials and issue HS256 bearer JWT |
| `GET` | `/api/me` | Bearer JWT | Retrieve authenticated user identity and profile |
| `PATCH` | `/api/me` | Bearer JWT | Atomically update authenticated user profile preferences |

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
  "password": "StrongPassword!123",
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
  "password": "StrongPassword!123"
}
```

**Response (`200 OK`):**
```json
{
  "token": "<JWT_TOKEN_PLACEHOLDER>",
  "token_type": "bearer",
  "expires_in": 3600
}
```

### `GET /api/me`
Returns the authenticated user's identity and profile as a bare `UserOut` object (without the `{"user": ...}` wrapper used by registration). Account identity is derived strictly from the bearer JWT `sub` claim; unexpected query parameters cannot override the target account.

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

---

## Swagger Authentication

1. Open `http://127.0.0.1:8001/docs`.
2. Execute `POST /api/auth/register` with a synthetic local account payload (password `>= 8` characters).
3. Execute `POST /api/auth/login` with the same credentials.
4. Copy the returned `token` string from the JSON response (without surrounding quotes).
5. Click **Authorize** at the top right of Swagger UI.
6. Paste the raw JWT value into the `HTTPBearer` input field (do not include the `Bearer ` prefix) and click **Authorize**, then **Close**.
7. Execute `GET /api/me` to inspect the authenticated user's profile.
8. Execute `PATCH /api/me` with a partial update (for example, `{"budget": 500}`).
9. Execute `GET /api/me` again to verify persistence.

To clear authorization in Swagger UI, click **Authorize**, click **Logout**, and close the dialog.

---

## Authentication and Security

- **Password Hashing:** `argon2-cffi` (`PasswordHasher` Argon2id), offloaded from the async event loop via `asyncio.to_thread`. Unknown-username logins execute a dummy Argon2id verification to reduce timing differences.
- **JWT Validation:** HS256-only (`PyJWT`) with mandatory `sub`, `iss`, `aud`, and `exp` claims, UUID `sub` parsing, integer UTC epoch-second `iat` validation, and strict future-timestamp rejection. Invalid or malformed tokens return controlled HTTP `401` (`UNAUTHENTICATED`) responses.
- **Reusable Bearer Dependencies & Isolation:** `backend/app/api/deps.py` provides `HTTPBearer(auto_error=False)` dependencies (`get_current_user_id`, `get_current_user`) returning controlled `401` responses with `WWW-Authenticate: Bearer`. Account identity is derived solely from the verified JWT `sub`; cross-user access or identity spoofing is prevented.
- **Consistent Retrieval & Strict Partial Updates:** `GET /api/me` loads `User`, `UserProfile`, and `UserAllergen` in a single SQL snapshot (`joinedload`) without exclusive locks. `PATCH /api/me` enforces strict Pydantic v2 validation (`extra="forbid"`, strict numeric checks, non-nullable OpenAPI consistency for `diet`/`city`/`allergens`, and embedded U+0000 NUL rejection in `address_line` on both registration and profile updates).
- **Atomic Updates, Row Locking & Timestamps:** Profile updates run in a single service-owned transaction with `SELECT ... FOR UPDATE` on `user_profiles`, diffed allergen synchronization, full rollback on failure, and database-side monotonic `updated_at` advancement assigned before allergen DML so premature autoflush cannot regress timestamps. Empty `{}` and identical updates preserve `updated_at`.
- **Rate Limiting:** Per-IP in-memory sliding-window limiter (`5/min` on `/api/auth/register`, `10/min` on `/api/auth/login`) with bounded key capacity (`429 RATE_LIMITED`).
- **Database Transaction Handling:** Registration fails fast if `JWT_SECRET` is invalid/missing before writing to the database, and rolls back `users`, `user_profiles`, and `user_allergens` atomically on failure. Duplicate case-insensitive usernames (`uq_users_username_lower`) return `409 CONFLICT`.
- **Structured Error Responses:** All errors map to `{"error": {"code": ..., "message": ..., "details": ...}}` with sanitized, redacted details; internal defects return a generic `500 INTERNAL_ERROR` without stack traces.
- **Secret Redaction:** Application-managed loggers (`twiggy_genie`, `uvicorn.error`, `uvicorn.access`, `sqlalchemy.engine*`, `sqlalchemy.pool*`) and handlers registered through `configure_logging()` / `register_logging_handler()` redact database URLs, passwords, Argon2id hashes, authorization headers, access-log query strings, compact JWTs (including non-`eyJ` headers), and exception tracebacks. Handlers installed outside application control are left unmodified.
- **Database Test Isolation:** `backend/app/db/validation.py` validates target URLs with both `urlparse` and SQLAlchemy `make_url()`, restricting mutating tests exclusively to `twiggy_genie_m12_test` on `localhost`/`127.0.0.1:5433`.

---

## Testing

> **Warning:** `backend/tests/test_db_schema.py` executes Alembic `downgrade base` and `upgrade head` round-trips, and mutating suites delete and recreate test rows. **Never** point `TEST_DATABASE_URL` at the main `twiggy_genie` database. Tests enforce `APPROVED_TEST_DB = "twiggy_genie_m12_test"` and will refuse to run against any other database.

### 1. Create the disposable test database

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

Instead, `TestDatabaseFoundation` (`tests.test_db_schema`) validates `TEST_DATABASE_URL` against `APPROVED_TEST_DB` (`twiggy_genie_m12_test`), verifies `SELECT current_database() == 'twiggy_genie_m12_test'`, redirects `DATABASE_URL` in-process, and runs `alembic upgrade head` automatically. The remaining suites (`tests.test_api_foundation`, `tests.test_seed`, `tests.test_auth`, and `tests.test_profile`) do not run migrations and expect the schema to already exist in `twiggy_genie_m12_test`.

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

    # Step 5: Run remaining individual suites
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

Once `twiggy_genie_m12_test` has been initialized by step 3, you can run all five test modules together from the repository root (note that `unittest discover` runs modules alphabetically, so a brand-new empty test database must run `tests.test_db_schema` first):

```powershell
Push-Location backend
try {
    python -m unittest discover -s tests -p "test_*.py" -v
    if ($LASTEXITCODE -ne 0) { throw "Complete regression suite failed." }
} finally {
    Pop-Location
}
```

### Reported Regression Results (M2.3 Verification)
Prior to this documentation update, the M2.3 verification run reported **49 automated tests**:
- **9** database foundation tests (`test_db_schema.py` — M1.2)
- **9** API foundation tests (`test_api_foundation.py` — M1.3)
- **8** dataset and seed tests (`test_seed.py` — M2.1)
- **13** authentication and security tests (`test_auth.py` — M2.2)
- **10** user profile and authorization tests (`test_profile.py` — M2.3)

Reported suite outcomes:
- Standard regression run 1: **49/49 passed**
- Standard regression run 2: **49/49 passed**
- Alternate-order regression (`test_db_schema` before `test_auth` in the same interpreter): **49/49 passed**
- `python -m pip check`: **passed** (`No broken requirements found.`)

Coverage spans authentication and authorization, cross-user profile isolation, strict request validation boundaries, mid-transaction rollback, concurrent profile updates with lock contention, monotonic timestamp ordering, logging confidentiality, and database migration isolation.

*(These counts reflect the previously recorded M2.3 verification results; tests were not re-executed during this README update.)*

---

## Live Verification Status

Local end-to-end verification has been completed against the running FastAPI server and PostgreSQL 16 instance (no personal user details or credentials are included here):

- Application health (`GET /api/health`) and database health (`GET /api/health/db`)
- Account registration (`POST /api/auth/register`) and Argon2id password storage
- Successful login (`POST /api/auth/login`), JWT signature and claims validation
- Incorrect password rejection and duplicate registration rejection
- Authenticated profile retrieval (`GET /api/me`) and unauthenticated profile rejection (`401`)
- Profile budget update and persistence (`PATCH /api/me`), negative budget rejection (`422`), and restoration of the original profile value

---

## Demo Access and Deployment

Public cloud deployment and dedicated demo user credentials are **pending**.

To test locally after starting the FastAPI server, open Swagger UI at `http://127.0.0.1:8001/docs` and create a local user via `POST /api/auth/register`, then obtain a bearer token via `POST /api/auth/login`.

---

## Architecture Documentation

Detailed design documents live in `docs/`:

- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) — System boundaries, component interactions, and deployment shape
- [docs/API_DESIGN.md](docs/API_DESIGN.md) — REST and SSE endpoint contracts and error taxonomy
- [docs/DATABASE_DESIGN.md](docs/DATABASE_DESIGN.md) — PostgreSQL 16 schema, constraints, enums, and indexing
- [docs/MCP_DESIGN.md](docs/MCP_DESIGN.md) — Streamable HTTP `/mcp` server and 8-tool specification
- [docs/AGENT_DESIGN.md](docs/AGENT_DESIGN.md) — Genie agent loop, confirmation policies, and prompt-injection defenses
- [docs/SECURITY_AND_GUARDRAILS.md](docs/SECURITY_AND_GUARDRAILS.md) — Auth, rate limiting, data isolation, and safety invariants
- [docs/IMPLEMENTATION_PLAN.md](docs/IMPLEMENTATION_PLAN.md) — Sequenced milestone plan (M1–M8) and acceptance criteria

---

## AI Usage Log (Day 1)

| Tool | Role in Development |
| --- | --- |
| **ChatGPT** | Requirement analysis, architecture discussion, implementation planning, and Git workflow guidance |
| **Antigravity** | Implementation assistance, test creation, debugging, and corrective implementation |
| **Codex** | Independent source review, security and correctness audits, and regression review |

### Validation & Corrective Process
Development followed an iterative cycle combining AI-assisted implementation, independent source audits, corrective implementation, isolated PostgreSQL regression testing against `twiggy_genie_m12_test`, and manual live API verification. AI suggestions were evaluated against approved architecture contracts, source inspection, automated test evidence, and live endpoint checks. Concrete Day 1 issues identified and corrected through this process include:
- **Database isolation:** Enforcing dual URL parsing (`urlparse` + SQLAlchemy `make_url`) to guarantee mutating tests target only `twiggy_genie_m12_test`.
- **Migration ordering & Alembic logging isolation:** Ensuring clean `downgrade base` / `upgrade head` round-trips without schema drift, and guarding `fileConfig` via `configure_logger` so programmatic migrations do not disable application or Uvicorn loggers.
- **Authentication & profile rollback:** Verifying `register_user()` fails before DB commit on invalid `JWT_SECRET` and confirming atomic rollback on mid-transaction failures for both registration and profile updates.
- **JWT timestamp validation & deterministic testing:** Enforcing integer-only UTC `iat` claims with strict future-time rejection (`401 UNAUTHENTICATED`), and pinning both `app.core.security.datetime` and `jwt.api_jwt.datetime` in boundary tests.
- **Profile API design & transaction ownership:** Keeping `GET`/`PATCH /api/me` on bare `UserOut`, omitting `address_line` from `ProfileOut`, preserving `updated_at` on no-ops, and avoiding commits inside reusable auth dependencies.
- **Consistent retrieval & row locking:** Switching profile reads to a single-statement `joinedload` snapshot and verifying `SELECT FOR UPDATE` lock contention via `pg_locks`.
- **Premature autoflush & timestamp ordering:** Moving monotonic `GREATEST(clock_timestamp(), updated_at + INTERVAL '1 microsecond')` assignment before allergen `DELETE` DML so SQLAlchemy autoflush cannot regress `updated_at`.
- **Logging redaction:** Extending `AccessQuerySanitizingFilter` and `SecretRedactionFilter` to cover descendant loggers, late-registered handlers, access-log exceptions/tracebacks, and non-`eyJ` compact JWT headers.

---

## Current Limitations and Roadmap

### Current Limitations
- Six operations across five paths (`/api/health`, `/api/health/db`, `/api/auth/register`, `/api/auth/login`, `GET /api/me`, `PATCH /api/me`) are currently exposed; catalog, cart, order, MCP, and chat endpoints are not yet implemented.
- `address_line` is writable and persisted via registration and `PATCH /api/me`, but omitted from the returned `ProfileOut` response schema to match the approved `register` / `/api/me` response shape.
- `docs/API_DESIGN.md` includes a 7-character example password in prose while runtime validation enforces `>= 8` characters (left as a documented non-blocking discrepancy).
- Logging redaction applies only to application-managed loggers and handlers; third-party handlers installed outside application control are not modified.
- `frontend/` and `eval/` directories are not yet populated.

### Remaining Roadmap
- **M2 (remaining):** Restaurant discovery, menu browsing, and deterministic dietary, allergen, and IST availability filtering.
- **M3:** Cart management, row locking, restaurant-switch guard, and dietary/allergen/hours validators.
- **M4:** Order preview, two-step backend consent (`> ₹2,000`), guarded order placement, ETA calculation, and lifecycle transitions.
- **M5:** Streamable HTTP `/mcp` server exposing the 8 typed tools.
- **M6:** Genie conversational AI agent and `/api/chat` SSE streaming.
- **M7:** React + Vite frontend.
- **M8:** Automated 40-intent evaluation harness and public deployment.
