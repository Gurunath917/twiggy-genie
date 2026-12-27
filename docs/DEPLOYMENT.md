# Twiggy Genie — Production Deployment Guide

This guide covers deploying Twiggy Genie as a **single Docker container** (FastAPI + `/mcp` + SSE chat + built React SPA + automatic order status simulator) connected to a **managed PostgreSQL 16** database over TLS.

> **Availability target:** Keep both the web service and managed PostgreSQL active continuously until at least **31 January 2027** (submission deadline: **27 December, 11:59 PM IST**). Avoid free tiers that pause, delete, or expire databases before 31 January 2027.

---

## 1. Prerequisites

- A Docker-compatible hosting provider supporting a single container, dynamic `$PORT`, HTTPS termination, and persistent env secrets (e.g., Render Web Service, Railway, Fly.io).
- A managed PostgreSQL 16 database with TLS enabled (e.g., Neon, Render Postgres, Supabase Postgres) that will remain active through **31 January 2027**.
- Locally available competition dataset (`data/raw/twiggy_genie_v1/` — **never** commit to Git or bake into the Docker image).
- A valid `GROQ_API_KEY` (only required for live Genie chat; REST, MCP, and `/api/eval/token` work without it).

---

## 2. Production Environment Variables

Configure these as secret/environment variables in your hosting provider (never inside `.env` committed to Git or inside the Docker image):

### Required

| Variable | Example / Guidance | Notes |
| --- | --- | --- |
| `APP_ENV` | `production` | Disables test-only loopback HTTP LLM endpoints; required for `prod_seed.py --confirm-production`. |
| `DATABASE_URL` | `postgresql+asyncpg://<user>:<pw>@<host>:5432/<db>` | `postgres://` and `postgresql://` URLs with `?sslmode=require` are automatically normalized for `asyncpg`. |
| `JWT_SECRET` | `openssl rand -hex 32` (≥32 chars) | Must not contain placeholder markers or match the DB password. |
| `CORS_ORIGINS` | `https://<your-app-domain>` | JSON array or comma-separated list. Wildcard `*` is rejected. |
| `MCP_ALLOWED_HOSTS` | `<your-app-domain>,localhost,127.0.0.1` | **Required for remote `/mcp`** (prevents `421 Invalid Host header`). No schemes or paths. |

### Strongly Recommended / Provider-Managed

| Variable | Default | Production Guidance |
| --- | --- | --- |
| `DB_SSL_MODE` | *(derived from URL)* | Set `verify-full` whenever provider CAs are publicly trusted (strongest TLS). Use `require` only if CA verification is unavailable; `disable` only for isolated local Docker smoke tests. |
| `DB_SSL_ROOT_CERT` | *(unset)* | Optional path to provider CA bundle `.crt`/`.pem` when using `verify-ca` or `verify-full`. |
| `PORT` | `8000` | Automatically injected by most Docker hosts; `scripts/start.sh` validates `1..65535`. |
| `FRONTEND_DIST_DIR` | `/app/frontend_dist` | Set automatically by `Dockerfile` to serve the React SPA. |
| `MCP_ALLOWED_ORIGINS` | *(falls back to `CORS_ORIGINS`)* | Override only if external browser-based MCP clients connect from a distinct HTTPS origin. |
| `FORWARDED_ALLOW_IPS` | `127.0.0.1` | Set to your hosting proxy's trusted IP/CIDR (or `*` only when the container is strictly unreachable except through the platform edge proxy). |
| `RUN_MIGRATIONS_ON_STARTUP` | `false` | Leave `false` when using a dedicated release command; set `true` **only** on single-replica hosts without a release command. |
| `GROQ_API_KEY` | *(blank)* | Required only for live Genie chat. |
| `LLM_BASE_URL` | `https://api.groq.com/openai/v1` | Must use `https://` in production. |
| `LLM_MODEL` | `openai/gpt-oss-120b` | Default OpenAI-compatible model. |
| `DB_POOL_SIZE` / `DB_MAX_OVERFLOW` | `5` / `5` | Keep conservative for starter/small managed PostgreSQL tiers. |
| `ORDER_SIMULATOR_ENABLED` | `true` | Advances orders `PLACED → ACCEPTED → PREPARING → OUT_FOR_DELIVERY → DELIVERED` (`10/25/50/90s` defaults). |
| `AUTH_RATE_LIMIT_EVAL_TOKEN_PER_MIN` | `120` | Keep high enough for automated evaluator suites. |

---

## 3. Build Configuration & Critical Runtime Rule

- **Dockerfile path:** `Dockerfile` (at repository root; Stage 1 builds `frontend/` with `VITE_API_BASE_URL=""`, Stage 2 runs `python:3.12-slim` as non-root `appuser`).
- **Workers:** Exactly **`1`** (`--workers 1` enforced by `scripts/start.sh`). Do **not** override the start command with multiple workers or scale above 1 replica without externalizing MCP sessions, rate limiters, `ChatConcurrencyGuard`, and the order simulator.
- **Health check path:** `GET /api/health` (liveness, no DB query).
- **Readiness check path:** `GET /api/health/db` (bounded `SELECT 1`, returns `503` if PostgreSQL is unreachable).
- **Security:** `.dockerignore` excludes `.env*`, `data/`, `eval/`, `backend/tests/`, `docs/`, keys, dumps, and caches.

---

## 4. Database Migration & Initial Catalog Seeding

Run migrations and seeding from a trusted operator machine (or CI/release job) **outside** the public image so the raw competition dataset is never committed or baked into the container.

### 4.1 Apply Alembic Migrations

```powershell
# PowerShell (set production DATABASE_URL and DB_SSL_MODE in process env only)
$env:APP_ENV = "production"
$env:DATABASE_URL = "<managed-postgres-url>"
$env:DB_SSL_MODE = "verify-full"

Push-Location backend
python -m alembic upgrade head
Pop-Location
```

*(Alternatively, set `RUN_MIGRATIONS_ON_STARTUP=true` on a single-replica host with no separate release command.)*

### 4.2 Validate, Dry-Run, and Seed the Production Catalog

`scripts/seed.py` remains intentionally restricted to local `localhost`/`127.0.0.1:5433` databases. Use the explicit operator CLI `scripts/prod_seed.py` for managed PostgreSQL:

```powershell
# 1. Validate dataset locally (no DB access)
python scripts\prod_seed.py --validate-only --dataset-dir data\raw\twiggy_genie_v1

# 2. Dry-run transaction against managed PostgreSQL (rolls back automatically)
$env:APP_ENV = "production"
$env:DATABASE_URL = "<managed-postgres-url>"
$env:DB_SSL_MODE = "verify-full"
python scripts\prod_seed.py --dry-run --dataset-dir data\raw\twiggy_genie_v1

# 3. Commit idempotent production seed (120 restaurants, 3,000 dishes, 7 allergens)
python scripts\prod_seed.py --confirm-production --dataset-dir data\raw\twiggy_genie_v1

# Always clear secrets from your shell afterward
Remove-Item Env:DATABASE_URL, Env:DB_SSL_MODE, Env:APP_ENV -ErrorAction SilentlyContinue
```

`prod_seed.py` verifies `alembic_version` exists before writing, preserves all dataset IDs (`R001`–`R120`, `D0001`–`D3000`), never deletes users or orders, and is safe to re-run idempotently.

---

## 5. Local Docker Smoke Test (Before Hosting)

Verify the single-container build locally against `twiggy_genie_m12_test` (never point smoke tests at production or mutate the local development database):

```powershell
docker build -t twiggy-genie:m84a .

# Test against local PostgreSQL on host port 5433 via host.docker.internal (PowerShell)
# Supply a throwaway 32+ char JWT_SECRET generated locally; leave GROQ_API_KEY blank for offline smoke test.
docker run --rm --name twiggy-genie-smoke -p 127.0.0.1:8080:8080 `
  -e APP_ENV=production `
  -e PORT=8080 `
  -e DATABASE_URL="postgresql+asyncpg://twiggy_user:<pw>@host.docker.internal:5433/twiggy_genie_m12_test" `
  -e DB_SSL_MODE=disable `
  -e JWT_SECRET="<throwaway-32-plus-char-secret>" `
  -e CORS_ORIGINS="http://127.0.0.1:8080" `
  -e MCP_ALLOWED_HOSTS="127.0.0.1,127.0.0.1:*,localhost,localhost:*" `
  -e GROQ_API_KEY="" `
  twiggy-genie:m84a
```

*(Note: `--rm` stops and cleans up cleanly; verify `/api/health`, `/api/health/db`, `/restaurants` SPA deep link, `/assets/*`, `/api/eval/token`, and `/mcp` `tools/list`.)*

---

## 6. Post-Deployment Verification Checklist

Replace `<URL>` with your deployed `https://<your-app-domain>`:

1. `GET <URL>/api/health` → `200 {"status":"ok"}`.
2. `GET <URL>/api/health/db` → `200 {"status":"ok"}`.
3. Browser deep link `<URL>/restaurants` and `<URL>/genie` → `200` React SPA (no `404` on reload).
4. Missing API route `GET <URL>/api/does-not-exist` → `404 {"error":{"code":"NOT_FOUND",...}}` (never `index.html`).
5. Missing asset `GET <URL>/assets/does-not-exist.js` → `404` JSON error envelope (never `index.html`).
6. `POST <URL>/api/eval/token` with `{"diet":"veg","allergens":["peanut"],"city":"Bengaluru","budget":500}` → `200 {"token":"..."}`.
7. Streamable HTTP MCP `tools/list` at `<URL>/mcp` with `Authorization: Bearer <token>` → exactly 8 tools (`search_restaurants`, `get_menu`, `add_to_cart`, `view_cart`, `preview_order`, `place_order`, `track_order`, `cancel_order`).
8. End-to-end order lifecycle check: place an approved test order and confirm progression through `ACCEPTED → PREPARING → OUT_FOR_DELIVERY → DELIVERED`.
9. Verify uptime monitor / billing alerts ensure uninterrupted availability through **31 January 2027**.

---

## 7. Security Notes & Known Hosting Caveats

- **Never** log or commit `DATABASE_URL`, `JWT_SECRET`, or `GROQ_API_KEY`.
- Free-tier web services may sleep on inactivity, causing cold starts (15–60s) for automated evaluators; use an always-on instance tier for reliable evaluation through **31 January 2027**.
- Rotate any temporary evaluation accounts if desired, and keep `GROQ_API_KEY` rate-limit spending caps enabled in the provider console.
- External `/mcp` clients still require explicit REST/browser consent (`POST /api/orders/confirmations/{confirmation_id}/consent` or `/orders/confirm/:id`) before `place_order` succeeds.
