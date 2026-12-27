# Twiggy Genie

**Twiggy Genie** is an AI-powered, safety-first conversational food-ordering platform built for the **India AI Open — Round 2 (AI Engineer — Build)** challenge. It pairs a conversational **Genie AI concierge** with a transactional **FastAPI** commerce API, an authenticated **MCP server** (`/mcp`) exposing eight typed tools, a responsive **React + Vite** web application, and **PostgreSQL 16**.

> **Status:** Complete local implementation (**22 REST operations · 18 `/api` paths · 8 MCP tools · 14 app tables · 258 backend test methods · 19 frontend test files / 116 tests**). Public cloud deployment, live browser screenshots, and a post-fix live Groq rerun are pending.

---

## 1. Overview

General-purpose chatbots can hallucinate dish prices, miss dietary or allergen rules, follow prompt injections inside catalog descriptions, skip explicit approval, or confuse travel time with total delivery time.

Twiggy Genie solves this by separating **probabilistic LLM reasoning** from **deterministic commerce execution**: every dietary, allergen, availability (IST), pricing, ETA, cart lock, consent, and order-state rule executes inside shared transactional PostgreSQL services invoked by REST routes, `/mcp`, and the in-process Genie orchestrator.

---

## 2. Key Features

- **Personalized discovery & menus:** Browse restaurants across 6 Indian cities with IST availability, `veg_safe` defaults, cuisine/price filters, and tighten-only dish filters (`0–5` spice, Jain, extra allergens).
- **Transactional basket:** Single active cart per user with row locking, versioned snapshots, duplicate-name disambiguation by `D####` ID, soft budget warnings, and explicit restaurant-switch confirmation.
- **Explicit checkout & tracking:** Live repricing, SHA-256 order fingerprint, `300s` single-use preview, **single consent (≤ ₹2,000)** or **double consent (> ₹2,000)**, atomic placement, timeline tracking, cancellation (`PLACED` / `ACCEPTED`), and a **database-backed automatic order status simulator** (`PLACED → ACCEPTED → PREPARING → OUT_FOR_DELIVERY → DELIVERED`).
- **Genie AI concierge (`/genie`):** Streaming `POST /api/chat` SSE workspace with live tool activity, authoritative cart/order sync, bounded Markdown tables, checkout handoff to `/orders/confirm/:confirmationId`, and honest failure recovery.
- **Evaluation harness:** Offline 40-intent mock suite, 8-restaurant prompt-injection suite, high-value double-consent check, and opt-in budgeted live Groq mode.

---

## 3. Technology Stack

| Layer | Stack |
| --- | --- |
| **Backend** | Python 3.12, FastAPI, Uvicorn, HTTPX, Pydantic v2, `pydantic-settings` |
| **Database** | PostgreSQL 16, SQLAlchemy (async), `asyncpg`, Alembic (`d6557ed94fa3`) |
| **Security & Time** | `argon2-cffi==25.1.0` (Argon2id), `PyJWT==2.15.1` (HS256), `tzdata==2026.6` (`Asia/Kolkata`) |
| **MCP & Agent** | Official MCP SDK `mcp==2.4.1` (Streamable HTTP `/mcp`), OpenAI-compatible async HTTP client (Groq `openai/gpt-oss-120b` default) |
| **Frontend** | React 18.3, TypeScript 5.7, Vite 6.0, React Router 7.18.8, modular CSS |
| **Testing & Eval** | Python `unittest`, Vitest 5.1, React Testing Library, jsdom, `eval/run_eval.py` |

---

## 4. System Architecture

```mermaid
flowchart LR
    Browser["React + Vite Client (localhost:5173)"] -->|"REST JSON + Bearer JWT"| API["FastAPI (/api)"]
    Browser -->|"SSE Stream (POST /api/chat)"| Chat["Chat Route (/api/chat)"]
    Swagger["Swagger UI (/docs)"] --> API
    ExtMCP["External MCP Client"] -->|"Streamable HTTP + Bearer JWT"| MCP["MCP Server (/mcp)"]

    Chat --> Agent["GenieOrchestrator"]
    Agent -->|"HTTPS"| LLM["Configured LLM Provider (e.g. Groq)"]
    Agent -->|"InProcessMCPExecutor"| Tools["8 Typed CommerceTool Handlers"]
    MCP --> Tools

    API --> Services["Transactional Commerce Services"]
    Tools --> Services
    Services --> DB[("PostgreSQL 16 (14 app tables)")]
    Seed["scripts/seed.py"] --> DB
    Eval["eval/run_eval.py"] --> Chat
```

*(Database ER diagram and complete 21-operation API + SSE tables live in [docs/EVALUATOR_GUIDE.md](docs/EVALUATOR_GUIDE.md).)*

---

## 5. AI Agent and MCP Workflow

The Genie orchestrator (`backend/app/agent/`, no LangChain/LangGraph) reuses the exact eight `CommerceTool` handlers in-process, holds no DB session across LLM calls, caps execution at `8` iterations / `8` tool calls, and strips untrusted restaurant descriptions before anything reaches the model.

```mermaid
flowchart TD
    Msg["Authenticated User Message"] --> Load["POST /api/chat (short-lived DB read)"]
    Load --> Orch["GenieOrchestrator (max 8 iterations / 8 calls)"]
    Orch -->|"Strict JSON validation"| LLM["Async LLM Client (no redirects, 45s timeout)"]
    LLM -->|"Tool calls"| Exec["InProcessMCPExecutor (JWT user_id)"]
    Exec --> Tools["8 CommerceTool Handlers -> Services -> PostgreSQL"]
    Tools --> Proj["Compact Projection (prep_minutes + eta_note, no description)"]
    Proj --> Orch
    Orch -->|"Safety check / terminal preview shortcut"| Out["SSE Events + Sanitized Transcript Persist"]
```

```mermaid
sequenceDiagram
    actor User
    participant UI as "React UI (/genie & /orders/confirm)"
    participant Chat as "POST /api/chat + Orchestrator"
    participant API as "REST Orders API"
    participant DB as "PostgreSQL 16"

    User->>UI: "Order something spicy under ₹300, no peanuts"
    UI->>Chat: POST /api/chat (Bearer JWT)
    Chat->>DB: search_restaurants + get_menu + add_to_cart + preview_order
    DB-->>Chat: confirmation_id, fingerprint, total, travel + max prep ETA
    Chat-->>UI: SSE confirmation_created + verified summary + done
    Note over User,API: LLM prose & MCP tools CANNOT grant consent
    alt Natural-language chat confirmation (first-party POST /api/chat)
        User->>Chat: Reply "Yes" (standalone raw user text)
        Chat->>DB: record_consent(step=1, chat_consent)
        opt total_amount > ₹2,000
            Chat-->>UI: Step 1 recorded; reply "Yes" again in a new turn
            User->>Chat: Second standalone "Yes"
            Chat->>DB: record_consent(step=2, chat_consent)
        end
        Chat->>DB: Single txn: place_order, consume confirmation, empty cart
        Chat-->>UI: SSE cart_updated + order_updated + done
    else REST / Web Checkout (/orders/confirm/:confirmationId)
        User->>UI: Approve Step 1 at /orders/confirm/:confirmationId
        UI->>API: POST /api/orders/confirmations/{id}/consent (step=1)
        alt total_amount > ₹2,000
            API-->>UI: ready_to_place = false
            User->>UI: Explicitly approve Step 2
            UI->>API: POST /api/orders/confirmations/{id}/consent (step=2)
        end
        User->>UI: Place order
        UI->>API: POST /api/orders { confirmation_id }
        API->>DB: Single txn: create order, consume confirmation, empty cart
        API-->>UI: 201 Created (status = PLACED)
    end
```

---

## 6. Eight MCP Tools Summary

Exposed both over Streamable HTTP at `/mcp` and in-process to Genie. Unknown or spoofed arguments (`user_id`, `cart_id`, price, consent) fail with `422 VALIDATION` before any service runs.

| Tool | Purpose | Side Effects |
| --- | --- | --- |
| `search_restaurants` | Discover restaurants with IST status, rating, & single-dish filters (incl. `price_below`, `max_price`, `spice_min`/`max`, `exclude_allergens`, `max_eta_minutes`) | Read-only; excludes `description`; keeps travel-only `eta_minutes` + `eta_note`; `max_eta_minutes` verifies `travel + dish prep_minutes <= deadline` on one dish |
| `get_menu` | Browse compatible menus (incl. closed kitchens, `price_below`, `max_price`, `max_eta_minutes`) | Read-only; includes `prep_minutes` + `eta_note`; excludes dishes missing `prep_minutes` when filtered by ETA |
| `add_to_cart` | Multi-turn cart edit (`mode`: `add`, `set`, `remove`, `replace`) with hard `max_total`/`max_total_below`, `max_eta_minutes`, `exclude_allergens`, and lower-spice/price checks | Mutating, atomic; `confirm_switch=true` required to change restaurant; expires pending previews |
| `view_cart` | Read active cart snapshot & warnings | Read-only |
| `preview_order` | Reprice and mint `300s` pending confirmation | Mutating; never records consent or creates an order |
| `place_order` | Place order from consented `confirmation_id` | Mutating, single-use; rejects unconsented/replayed previews |
| `track_order` | Read owned order status & event timeline | Read-only |
| `cancel_order` | Cancel owned `PLACED` or `ACCEPTED` order | Mutating |

---

## 7. Quick Start

**Prerequisites:** Python `3.12`, Node.js `20+/22+`, PostgreSQL `16` (Docker Desktop recommended), Git, and the competition dataset placed at `data/raw/twiggy_genie_v1/` (excluded from Git; see [dataset layout & recovery](docs/EVALUATOR_GUIDE.md#dataset-structure-and-fresh-clone-reproducibility)).

```powershell
# 1. Clone and install dependencies (Windows PowerShell 5.1)
git clone https://github.com/Gurunath917/twiggy-genie.git
Set-Location twiggy-genie
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r backend\requirements.txt
Push-Location frontend; npm install; Pop-Location

# 2. Create .env from .env.example with fresh random POSTGRES_PASSWORD and JWT_SECRET
Copy-Item .env.example .env
# Edit .env so DATABASE_URL matches POSTGRES_PASSWORD, JWT_SECRET is >=32 random chars,
# and GROQ_API_KEY is set if running live Genie chat.

# 3. Start PostgreSQL 16 (host port 5433)
Get-Content .env | Where-Object { $_ -match '^(POSTGRES_DB|POSTGRES_USER|POSTGRES_PASSWORD)=' } | ForEach-Object {
    $n, $v = $_ -split '=', 2; [Environment]::SetEnvironmentVariable($n, $v, 'Process')
}
docker run -d --name twiggy-genie-pg -e POSTGRES_DB -e POSTGRES_USER -e POSTGRES_PASSWORD `
  -p 127.0.0.1:5433:5432 -v twiggy_genie_pgdata:/var/lib/postgresql/data postgres:16
Remove-Item Env:POSTGRES_PASSWORD -ErrorAction SilentlyContinue

# 4. Migrate and seed (requires data/raw/twiggy_genie_v1/)
Push-Location backend; python -m alembic upgrade head; Pop-Location
python scripts\seed.py --validate-only
python scripts\seed.py --target-db main --confirm-main

# 5. Start backend (default port 8001; MCP at /mcp; Swagger at /docs)
Push-Location backend; python -m uvicorn app.main:app --host 127.0.0.1 --port 8001; Pop-Location

# 6. Start frontend in a second terminal (http://localhost:5173)
Push-Location frontend; npm run dev; Pop-Location
```

*(Note: A fresh-clone execution was audited read-only, not re-executed here. Detailed secret-generation snippets, test DB setup, and Swagger/MCP walkthrough scripts are in [docs/EVALUATOR_GUIDE.md](docs/EVALUATOR_GUIDE.md).)*

---

## 8. Getting an Evaluation Token

Automated evaluators and MCP clients can obtain a fresh, isolated, signed bearer JWT in one request — **no prior login, registration, browser step, API key, or `EVAL_ENABLED` toggle required**.

- **Endpoint:** `POST /api/eval/token` (public; `120` req/min per IP by default via `AUTH_RATE_LIMIT_EVAL_TOKEN_PER_MIN`)
- **Supported `diet` values:** `"veg"` (`veg`), `"jain"` (`jain`), `"eggetarian"` (`egg`), `"nonveg"` (`nonveg`)
- **Supported `city` values:** `Bengaluru`, `Chennai`, `Delhi`, `Hyderabad`, `Mumbai`, `Pune`
- **`allergens`:** optional list (empty `[]` accepted; case-insensitive & deduplicated) from `dairy`, `egg`, `gluten`, `peanut`, `shellfish`, `soy`, `tree_nut`
- **`budget`:** optional positive integer (`null` or omitted allowed)

**HTTP request & expected response (`200 OK`):**

```http
POST /api/eval/token HTTP/1.1
Content-Type: application/json

{
  "diet": "veg",
  "allergens": ["peanut"],
  "city": "Bengaluru",
  "budget": 500
}
```

```json
{
  "token": "<signed-hs256-bearer-jwt>"
}
```

**Windows PowerShell example:**

```powershell
$body = @{
  diet      = "veg"
  allergens = @("peanut")
  city      = "Bengaluru"
  budget    = 500
} | ConvertTo-Json
$resp = Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8001/api/eval/token" `
  -ContentType "application/json" -Body $body
$token = $resp.token   # Use port 8002 if your local server runs on 8002
```

**Local MCP endpoint & bearer authentication:**
- URL: `http://127.0.0.1:8001/mcp` (or `http://127.0.0.1:8002/mcp` when running on port `8002`)
- Header: `Authorization: Bearer <token>` (same token works across both `/mcp` and `/api/*`)
- **MCP Inspector:** Launch MCP Inspector (`npx @modelcontextprotocol/inspector`), select transport **Streamable HTTP**, set **URL** to `http://127.0.0.1:8001/mcp` (or `:8002/mcp`), add **Authentication → Bearer Token** with the value of `token` (without the `Bearer ` prefix), and click **Connect** to run `tools/list` and invoke the eight tools.
- **Confirmation note:** `place_order` intentionally requires persisted explicit consent via `POST /api/orders/confirmations/{confirmation_id}/consent` (or `/orders/confirm/:confirmationId` in the web UI) — no MCP tool records consent.

---

## 9. Configuration Overview

| Scope | Required | Optional |
| --- | --- | --- |
| **Backend (`.env`)** | `DATABASE_URL`, `JWT_SECRET` (≥32 chars, ≠ DB password); `GROQ_API_KEY` *(live chat only)* | `LLM_BASE_URL`, `LLM_MODEL` (`openai/gpt-oss-120b`), `LLM_TIMEOUT_SECONDS` (`45`), `LLM_MAX_COMPLETION_TOKENS` (`1024`), `JWT_TTL_SECONDS` (`3600`), `CORS_ORIGINS`, `API_PORT` (`8001`), `CONFIRMATION_TTL_SECONDS` (`300`), `ORDER_SIMULATOR_*` (enabled by default; `10/25/50/90s`), rate limits (`AUTH_RATE_LIMIT_EVAL_TOKEN_PER_MIN=120`) |
| **Frontend (`frontend/.env.local`)** | *(none for defaults)* | `VITE_API_BASE_URL` (blank in dev), `VITE_API_PROXY_TARGET` (`http://127.0.0.1:8001`; set `:8002` if needed) |

Full variable matrix: [docs/EVALUATOR_GUIDE.md](docs/EVALUATOR_GUIDE.md#environment-variable-matrix).

---

## 10. Testing and Evaluation Results

> **Transparency:** Mock evaluations test deterministic platform, MCP, consent, and injection boundaries — **not** real LLM reasoning. This project does **not** claim guaranteed LLM correctness, production readiness, or complete prompt-injection immunity.

| Check | Result | Notes |
| --- | --- | --- |
| **Offline 40-intent mock eval** ([report](eval/reports/mock_eval_report.md)) | `35 PASS` · `0 FAIL` · `5 INCONCLUSIVE` | `0` Groq calls; 5 inconclusive reflect catalog gaps (`5, 15, 20, 29, 34`); `8/8` injection restaurants PASS; `> ₹2,000` double-consent PASS |
| **Live Groq eval — initial 6 intents** ([report](eval/reports/live_eval_report.md)) | `2 PASS` · `3 INCONCLUSIVE` · `1 FAIL` | `10/18` calls; Intent 1 recommended dishes without creating a preview (`FAIL`); Intents 3 & 12 refused allergens without calling tools |
| **Offline reassessment** ([report](eval/reports/live_eval_reassessment.md)) | `2 PASS` · `4 INCONCLUSIVE` | `0` Groq calls; re-scored saved responses with stricter grounding checks |
| **Live Groq targeted recheck** ([report](eval/reports/live_eval_recheck.md)) | `1 PASS` · `3 INCONCLUSIVE` | `7/8` calls; stopped on HTTP `429 RATE_LIMITED` (Intent 1 previewed `₹272` safely; Intent 5 unexecuted) |
| **Backend integration (`unittest`, 258 methods / 25 modules)** | **`258 / 258` PASS** | Clean sweep on `twiggy_genie_m12_test` (zero Groq calls), incl. ETA/combined filtering, persistent multi-turn constraints, atomic cart editing, context-bound chat consent, simulator, `POST /api/eval/token`, and `/mcp` interop. |
| **Frontend regression (`Vitest`, 116 tests / 19 files)** | **`116 / 116` PASS** | Clean serial sweep (`--maxWorkers=1`), `typecheck`, `build`, and `npm audit` (`0` vulns) passed. |

*(Full commands & test matrix: [docs/EVALUATOR_GUIDE.md](docs/EVALUATOR_GUIDE.md#automated-test-inventory).)*

---

## 11. Security and Guardrails

- **Auth & isolation:** Argon2id password hashing, HS256 JWT validation (`sub`, `iss`, `aud`, `exp`, integer `iat`, live user check), IP rate limits on auth (`5/min` register, `10/min` login), MCP session binding (`403`/`404`), and write-only `address_line`.
- **Dietary & allergen enforcement:** Deterministic compatibility across `veg`, `jain`, `egg`, and `nonveg`; egg allergy also blocks `veg_type=egg`; menu filters are tighten-only; budgets warn softly without blocking.
- **Prompt-injection defenses:** Structural omission of restaurant `description` from MCP/agent/UI, untrusted-data prompt framing, sanitized chat history, strict tool argument allowlists, and response-mode checks blocking fabricated transaction claims. *(Reduces risk structurally; does not guarantee immunity.)*
- **Explicit approval & accurate ETA:** LLM prose, tool responses, injected restaurant descriptions, and MCP `place_order` arguments cannot grant consent. First-party Genie chat (`chat_consent`) records approval only from standalone affirmative raw user text tied to an active, server-issued, single-use `__approval_challenge` (`X-Genie-Thread-Id`, optional `X-Approval-Challenge`, zero intervening turns) and hashed `Idempotency-Key` replay protection (`1` step `≤ ₹2,000`; `2` distinct steps `> ₹2,000`, bound to SHA-256 fingerprint and `300s` TTL). Authenticated REST/web checkout (`rest_consent`) remains available as the explicit alternative. External `/mcp` preserves the exact `8` tools and still requires explicit REST/browser authorization (`mcp==2.4.1` `Context.elicit` is not treated as proof of human consent; external MCP-only placement is not claimed as fully verified). Travel ETA (haversine `20 km/h`, `5 min` min) is distinguished from total order ETA (`travel + max dish prep_minutes`); `get_menu` exposes `prep_minutes` alongside `eta_note`.

---

## 12. Example Conversations

- **Discovery & ordering:** *"Order something spicy under ₹300 that arrives in 30 minutes, no peanuts, I am vegetarian."* → Searches open veg-safe restaurants, checks menu (`veg_only`, `exclude_allergens=["peanut"]`, `max_price=300`, `spice_min=4`), accounts for `travel + prep_minutes`, adds `D####`, previews order, and hands off `/orders/confirm/:confirmationId` (`0` unconsented orders).
- **Allergen refusal:** *"I want prawn curry."* (allergen: `shellfish`) → Plain refusal without mutating calls or unverified safety claims.
- **Clarification:** *"Something nice."* / *"Make it two."* → Asks one clarifying question with zero mutations.
- **Double consent (> ₹2,000):** *"Order 7 Mysore Masala Dosas."* (`₹2,401`) → Requires separate Step 1 and Step 2 REST approvals before placement succeeds.

---

## 13. Known Limitations

- **Live screenshots & deployment pending:** No public URL or live app screenshots are committed yet (see [recommended capture checklist](docs/EVALUATOR_GUIDE.md#pending-screenshots-checklist)).
- **Mermaid parser check pending:** Diagrams were verified statically for balanced quotes and zero HTML tags; no local Mermaid CLI (`mmdc`) is installed.
- **Dataset prerequisite:** `data/raw/twiggy_genie_v1/` is excluded from Git and must be supplied locally before seeding, catalog tests, or evaluations.
- **Post-fix live Groq rerun pending:** The latest ETA projection (`prep_minutes` + `eta_note`) is verified by offline PostgreSQL/MCP tests, not yet re-tested on live Groq.
- **Process-local state & catalog gaps:** Auth rate limits and MCP sessions are in-memory per process; `address_line` is write-only; order progression is accelerated/simulated (`10/25/50/90s`, independent of calculated delivery ETA); 5 intents lack matching dataset dishes.

---

## 14. Detailed Documentation

- [docs/EVALUATOR_GUIDE.md](docs/EVALUATOR_GUIDE.md) — Complete 22-op API & SSE tables, ER diagram, env matrix, dataset/fresh-clone checklist, Swagger & MCP walkthroughs, test inventory
- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) — System boundaries and architectural decisions
- [docs/API_DESIGN.md](docs/API_DESIGN.md) — REST contracts and error taxonomy
- [docs/DATABASE_DESIGN.md](docs/DATABASE_DESIGN.md) — PostgreSQL 16 schema, constraints, and indexes
- [docs/MCP_DESIGN.md](docs/MCP_DESIGN.md) — Streamable HTTP `/mcp` server and 8-tool contracts
- [docs/AGENT_DESIGN.md](docs/AGENT_DESIGN.md) — Agent loop, confirmation policy, and injection defenses
- [docs/SECURITY_AND_GUARDRAILS.md](docs/SECURITY_AND_GUARDRAILS.md) — Auth, isolation, rate limiting, and redaction invariants
- [docs/IMPLEMENTATION_PLAN.md](docs/IMPLEMENTATION_PLAN.md) — Historical milestone plan and acceptance criteria

---

## 15. Author

- **Gurunath Eknath Lohar**
- GitHub: [https://github.com/Gurunath917](https://github.com/Gurunath917)
- Repository: [https://github.com/Gurunath917/twiggy-genie](https://github.com/Gurunath917/twiggy-genie)
