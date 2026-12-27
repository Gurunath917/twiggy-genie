# Twiggy Genie — System Architecture

This document summarizes the **current, implemented architecture** and single-container deployment topology of Twiggy Genie. Historical milestone design records remain under [`docs/`](docs/).

---

## 1. High-Level Topology (Single-Container Deployment)

One Docker container serves the built React SPA, authenticated FastAPI REST API (`/api/*`), streaming Genie chat SSE (`POST /api/chat`), Streamable HTTP MCP server (`/mcp`), and the background automatic order status simulator — backed by a managed **PostgreSQL 16** database over TLS.

```mermaid
flowchart LR
    User["Browser / Web App"] -->|"HTTPS (SPA + /api + SSE)"| Edge["Hosting Platform TLS Proxy"]
    ExtMCP["External MCP Client"] -->|"HTTPS Streamable HTTP + Bearer JWT"| Edge
    EvalBot["Automated Evaluator"] -->|"POST /api/eval/token + /mcp"| Edge

    Edge -->|"HTTP :$PORT (1 Uvicorn worker)"| App["Twiggy Genie Container (FastAPI)"]
    subgraph Container["Single Container (Python 3.12 + React Static Bundle)"]
        App --> SPA["React 18 + Vite dist/ (SPA Fallback)"]
        App --> REST["REST API (/api, 22 ops / 18 paths)"]
        App --> Chat["POST /api/chat (SSE + Consent Check)"]
        App --> MCP["MCP Server (/mcp, 8 Tools)"]
        App --> Sim["OrderStatusSimulator (background task)"]
        Chat --> Orch["GenieOrchestrator (bounded loop)"]
        Orch --> Exec["InProcessMCPExecutor"]
        MCP --> Tools["8 CommerceTool Handlers"]
        Exec --> Tools
        REST --> Services["Transactional Commerce Services"]
        Tools --> Services
        Sim --> Services
    end

    Orch -->|"HTTPS (strict JSON, no redirects)"| LLM["LLM Provider (Groq default)"]
    Services -->|"SQLAlchemy asyncpg + TLS"| DB[("Managed PostgreSQL 16 (14 app tables)")]
```

**Why exactly one Uvicorn worker (`--workers 1`)?**
The official MCP SDK Streamable HTTP session manager, per-user `ChatConcurrencyGuard`, in-memory auth IP rate limiters, and the `OrderStatusSimulator` polling worker are process-local. Running multiple workers inside one container would split MCP session ownership and run duplicate simulator loops.

---

## 2. Core Components

| Layer | Implementation | Responsibility |
| --- | --- | --- |
| **Web Client** | `frontend/` (React 18, TypeScript, Vite) | Food-first discovery, menus, preferences, basket, `/orders/confirm/:confirmationId`, live tracking, and Genie concierge (`/genie`). Built in Docker Stage 1 with `VITE_API_BASE_URL=""` (same-origin `/api`). |
| **HTTP Entry & SPA Hosting** | [backend/app/main.py](backend/app/main.py) | FastAPI factory, CORS policy split (REST vs `/mcp`), exception envelope handlers, lifespan orchestration, and safe static SPA fallback (never shadows `/api`, `/mcp`, `/docs`, `/redoc`, `/openapi.json`; blocks traversal; returns `404` for missing file-extension assets). |
| **Configuration** | [backend/app/core/config.py](backend/app/core/config.py) | Strict Pydantic v2 validation for secrets, CORS origins (JSON or comma-separated, no `*`), `MCP_ALLOWED_HOSTS` / `MCP_ALLOWED_ORIGINS`, `DB_SSL_MODE` / `DB_SSL_ROOT_CERT`, pool limits, dynamic `PORT`, and simulator stage timings. |
| **Database & TLS** | [backend/app/db/connect.py](backend/app/db/connect.py), [session.py](backend/app/db/session.py), [alembic/env.py](backend/alembic/env.py) | Normalizes `postgres://` / `postgresql://` → `postgresql+asyncpg://`, strips unsupported libpq query args, and builds `ssl.SSLContext` for `require`, `verify-ca`, and `verify-full`. Managed by Alembic revision `d6557ed94fa3` (14 app tables). |
| **Commerce Services** | `backend/app/services/` | Shared transactional rules: Argon2id auth, JWT verification, IST opening hours, haversine + prep ETA (`travel + max dish prep_minutes`), diet & allergen rules (conservative egg allergy), combined single-dish filtering, atomic multi-turn cart editing, persistent `__order_constraints`, single/double consent, order state machine, and automatic order progression. |
| **MCP Surface** | `backend/app/mcp/` (`mcp==2.4.1`) | Streamable HTTP at `/mcp`, per-request bearer JWT validation, user-bound session ownership (`403` mismatch), configurable DNS-rebinding `allowed_hosts`/`allowed_origins`, and exactly **8** typed tools (`search_restaurants`, `get_menu`, `add_to_cart`, `view_cart`, `preview_order`, `place_order`, `track_order`, `cancel_order`). |
| **Genie Agent** | `backend/app/agent/` | Framework-independent bounded orchestrator (max 8 iterations / 8 tool calls), hardened async LLM client (`follow_redirects=False`, strict JSON, zero hidden retries), compact model-facing projections omitting untrusted restaurant `description`, and response-mode verification. |
| **Order Simulator** | [backend/app/services/order_simulator.py](backend/app/services/order_simulator.py) | PostgreSQL-backed background task advancing orders `PLACED → ACCEPTED → PREPARING → OUT_FOR_DELIVERY → DELIVERED` via `FOR UPDATE SKIP LOCKED`, short per-step transactions, fair due-order selection, and deterministic event ordering `(occurred_at, id)`. |
| **Evaluation** | `eval/`, `POST /api/eval/token` | Offline 40-intent mock suite, 8-kitchen prompt-injection checks, consent/replay verification, and budgeted live evaluation with checkpoint/resume and non-overwriting reports. |

---

## 3. Trust Boundaries & Safety Guarantees

1. **Identity & isolation:** Every protected REST endpoint, `POST /api/chat`, and `/mcp` request derives `user_id` strictly from the verified HS256 JWT (`sub`, `iss`, `aud`, `exp`, integer `iat`, live DB check). Tool inputs never accept `user_id`, `cart_id`, prices, or consent flags.
2. **Dietary, allergen, price & ETA guardrails in code:** Enforced inside PostgreSQL-backed services across REST, `/mcp`, and Genie. First-party chat persists explicit current-order limits in `chat_messages` (`__order_constraints`, excluded from LLM replay) and tighten-merges them onto subsequent tool calls.
3. **Prompt-injection mitigation:** Restaurant `description` is structurally omitted from MCP and agent outputs, prompts frame external text as untrusted data, and response-mode validation blocks unverified transaction claims. *(Reduces risk structurally; does not guarantee immunity.)*
4. **Explicit order consent:** Preview (`300s` TTL, SHA-256 `order_fingerprint`) never places an order. Placement requires verified consent via either:
   - **First-party chat (`chat_consent`):** Standalone affirmative raw user text bound to a server-issued, single-use `__approval_challenge` (`X-Genie-Thread-Id`, optional `X-Approval-Challenge`, zero intervening turns) plus hashed `Idempotency-Key` replay protection.
   - **REST / Web UI (`rest_consent`):** `POST /api/orders/confirmations/{id}/consent` or `/orders/confirm/:id`.
   - Orders `> ₹2,000` always require two separate explicit approval steps. External `/mcp` preserves the exact 8 tools and requires explicit REST/browser consent (`mcp==2.4.1` `Context.elicit` is not treated as proof of human consent).

---

## 4. Production Release & Operations Model

- **Secrets & raw dataset:** Neither `.env` nor `data/raw/twiggy_genie_v1/` is committed to Git or copied into the Docker image (enforced by `.gitignore` and `.dockerignore`).
- **Migrations:** Run `python -m alembic upgrade head` as a release step (or opt in via `RUN_MIGRATIONS_ON_STARTUP=true` on a single-replica host).
- **Seeding:** Run operator-only [scripts/prod_seed.py](scripts/prod_seed.py) with externally supplied `--dataset-dir` and explicit `--confirm-production` + `APP_ENV=production` (`scripts/seed.py` remains strictly local-only).
- **Health probes:** Liveness at `GET /api/health` (no DB dependency); readiness at `GET /api/health/db` (bounded `SELECT 1`).

---

## 5. Related Documentation

- [README.md](README.md) — Project overview, quick start, evaluation summary, and token API
- [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) — Step-by-step Docker + managed PostgreSQL deployment runbook
- [docs/EVALUATOR_GUIDE.md](docs/EVALUATOR_GUIDE.md) — Full 22-operation API table, SSE events, ER diagram, and walkthroughs
- [docs/SECURITY_AND_GUARDRAILS.md](docs/SECURITY_AND_GUARDRAILS.md) · [docs/MCP_DESIGN.md](docs/MCP_DESIGN.md) · [docs/AGENT_DESIGN.md](docs/AGENT_DESIGN.md) · [docs/DATABASE_DESIGN.md](docs/DATABASE_DESIGN.md) · [docs/API_DESIGN.md](docs/API_DESIGN.md)
