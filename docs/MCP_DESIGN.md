# Twiggy Genie — MCP Design

**Implemented (M5).** The MCP server runs inside the FastAPI application and exposes exactly eight authenticated Commerce tools over Streamable HTTP at `/mcp`. The REST Commerce API (M1–M4) is unchanged: 20 operations on 16 `/api` paths. The conversational agent (M6), web client and confirmation page (M7) and evaluation/deployment (M8) remain pending and keep their planned requirements below where referenced.

- **SDK:** official MCP Python SDK, pinned `mcp==2.4.1` in `backend/requirements.txt` (its vendored `mcp_types` and `httpx2` distributions ship with that pin).
- **Transport:** Streamable HTTP (stateful sessions), mounted as an exact ASGI route at the canonical path `/mcp` in the same process as `/api`. There is no `/mcp/mcp` route and no redirect behavior.
- **Local endpoint:** `http://127.0.0.1:8001/mcp` on the configured default port, or `http://127.0.0.1:8002/mcp` on the alternative local development port used in examples.
- **Protocol support (verified by tests):** initialize-handshake negotiation for `2025-03-26`, `2025-06-18` and `2025-11-25`, and the modern per-request-envelope flow (`2026-07-28`) reached through the SDK client's `mode="auto"` discover path. Both client modes (`legacy` and `auto`) complete tool discovery and tool calls against this server. No compatibility beyond these verified flows is claimed.

## 1. Transport and hosting

- The server is an SDK `MCPServer` wrapped by `server.streamable_http_app(streamable_http_path="/mcp", stateless_http=False)`; the returned Starlette sub-app is served directly by the FastAPI route, and its session manager runs inside the FastAPI lifespan (started after logging setup, stopped before the database engine is disposed). Restarting the lifespan builds a fresh server and manager, so repeated startup/shutdown and independent application factories are supported.
- Streamable HTTP semantics are SDK-owned: session admission and `Mcp-Session-Id` issuance, notifications (`202`), GET streams, `DELETE` termination (`200`), unknown/expired session IDs (`404`), method restrictions (`PUT` → `405`), `Accept` negotiation (`406` for unsupported media types), JSON-RPC parse/request/method errors (`-32700`, `-32600`, `-32601`) and request-body limits (`413`).
- Transport security supplies an explicit allowlist: Host header values limited to loopback spellings (`localhost`, `127.0.0.1`, `[::1]`, with or without ports) and Origin values limited to the configured CORS origins. A disallowed Host is refused with `421`, a disallowed Origin with `403`, and a POST without `application/json` with `400`. These loopback Host settings are development-appropriate; deployment must reconfigure them for the public host (see [implementation plan](IMPLEMENTATION_PLAN.md)).
- Per-request auth: **every** HTTP request to `/mcp` (initialize, tool calls, notifications, GET, DELETE) validates the `Authorization: Bearer <JWT>` signature, `iss`, `aud`, `exp` and `iat`, and parses the UUID `sub`, using the same JWT utilities and bearer dependencies as `/api`. Missing, malformed, duplicate-header, wrong-issuer/audience, wrong-algorithm, expired or nonexistent-user tokens return `401 UNAUTHENTICATED` with `WWW-Authenticate: Bearer`.
- Session init binds the issued `Mcp-Session-Id` to the token's `sub`. Every subsequent request revalidates the bearer token and verifies the session owner: a token for a different `sub` receives `403 FORBIDDEN`, while a refreshed/replacement token for the same `sub` remains valid. An unknown, expired or terminated session ID receives `404`; an ambiguous duplicated session header receives `400`. Session expiry, idle reaping and termination remain SDK-owned.
- Implementation note: the pinned SDK (2.4.1) reports an owner mismatch as `404` by design, so the transport consults the SDK session manager's authoritative owner binding to honor this project's documented `403` contract. This is a pinned-version dependency; any SDK upgrade must re-verify the 403/404 split covered by `tests/test_mcp_foundation.py`.
- The raw bearer token is removed from the ASGI scope before SDK dispatch, and the synthetic principal handed to the SDK carries an empty token, so no SDK-side component can log or re-read credentials.
- **Tool set is exactly eight.** No helper tools, no admin tools, no dynamic registration, and no consent-recording tool. The production manifest is asserted by tests to contain exactly these names.

## 2. Identity, isolation and session lifecycle in tools

No tool input contains a user ID, cart ID, order-list scope, price or consent field. The caller's user is derived per HTTP request from the verified JWT (`sub`) and carried in request-scoped state; tool handlers read it from the current request context only, never from connection state or tool arguments. `track_order` and `cancel_order` accept an `order_id` that is only resolvable against the caller's own orders — another user's order behaves exactly as nonexistent (`ORDER_NOT_FOUND`). `add_to_cart`, `view_cart` and `preview_order` operate exclusively on the caller's active cart. This closes IDOR by construction.

Each tool call resolves the authenticated user (with eagerly loaded profile and allergens, exactly like REST `GET /api/me`), then opens a **fresh** `AsyncSession` for the operation. Authentication uses its own short-lived session, separate from the tool session. Transactions belong to the Commerce services (`session.begin()` per unit of work); tool handlers contain no SQL and no business rules. Sessions close deterministically inside a shielded cancellation scope, so a cancelled request or terminated MCP session cannot leak a database connection.

## 3. Strict tool argument validation

The pinned SDK's generated argument models ignore unknown fields and pre-parse JSON embedded in strings (a compatibility behavior for some clients). The server therefore revalidates the raw argument object before SDK preprocessing:

- Unknown/extra fields (`user_id`, `cart_id`, `restaurant_id`, pricing or consent fields, arbitrary keys) are rejected.
- Strict types are enforced: booleans, floats and strings are rejected for integer fields; string booleans and integers are rejected for boolean fields; UUIDs must be hyphenated strings; string-encoded lists are rejected.
- Rejections return the standard `422 VALIDATION` tool error listing only recognized field names — never supplied values or arbitrary caller keys — and occur before any Commerce service executes, so invalid requests cannot mutate cart or order state.

## 4. Tool schemas and behavior

All inputs/outputs are Pydantic v2 models; the manifest advertises their JSON Schema (Draft 2020-12, `additionalProperties: false`, explicit defaults, `format: "uuid"` where applicable). Values below are synthetic. Each tool lists its side-effect characteristics as published through tool annotations (`read_only_hint`, `destructive_hint`, `idempotent_hint`).

### search_restaurants

Purpose: deterministic restaurant discovery with profile defaults, IST availability and dietary safety.

Input (all optional): `city: str | None`, `cuisine: str | None`, `name_query: str | None` (≤100 chars), `open_only: bool = True`, `veg_safe: bool | None`, `max_price_band: int | None` (1–4).

```json
{"city": "Bengaluru", "cuisine": "South Indian", "name_query": "Chaat Hub 1",
 "open_only": true, "veg_safe": true, "max_price_band": 2}
```

Output (structured and textual content are identical):

```json
{ "restaurants": [ { "id": "R001", "name": "Chaat Hub 1", "city": "Bengaluru", "cuisine": "South Indian",
    "rating": 4.7, "price_band": 2, "is_open": true, "open_hours": "10:00-23:00",
    "eta_minutes": 27, "eta_source": "city_centroid", "eta_is_estimated": true } ] }
```

Semantics: trimmed/case-insensitive city and cuisine tokens with did-you-mean details for near misses; profile city and veg/jain `veg_safe` defaults; `open_only` requires the persisted flag plus current `Asia/Kolkata` hours; deterministic ordering by descending rating then ascending ID. Errors: `VALIDATION` (422), `DATABASE_UNAVAILABLE`. Read-only and idempotent.

### get_menu

Purpose: browse a restaurant's compatible menu (browsing stays available for closed restaurants).

Input: `restaurant_id: str` (required, `^R\d{3}$`); optional `veg_only: bool | None`, `jain_friendly: bool | None`, `max_price: int` (1–2147483647), `spice_min`/`spice_max: int` (0–5, `spice_min <= spice_max`), `exclude_allergens: list[Allergen] | None`.

```json
{"restaurant_id": "R001", "veg_only": true, "max_price": 350, "spice_min": 4,
 "spice_max": 5, "exclude_allergens": ["peanut"]}
```

```json
{ "restaurant": { "id": "R001", "name": "Chaat Hub 1", "city": "Bengaluru",
                  "open_hours": "10:00-23:00", "is_open": true },
  "dishes": [ { "id": "D0001", "name": "Mysore Masala Dosa", "veg_type": "veg", "jain_friendly": false,
                "spice_level": 4, "allergens": [], "price": 343, "prep_minutes": 10, "rating": 4.1 } ] }
```

The profile always applies and filters can only tighten it (diet matrix, profile allergens plus requested extras, conservative egg-allergen rule). `is_open` reflects the persisted flag plus current IST hours. Errors: `RESTAURANT_NOT_FOUND` (404), `VALIDATION`, `DATABASE_UNAVAILABLE`. Read-only and idempotent.

### add_to_cart

Purpose: add a dish quantity to the caller's single active cart.

Input: `dish_id: str` (required, `^D\d{4}$`); `quantity: int = 1` (1–50); `budget: int | None` (positive, per-request soft override); `confirm_switch: bool = false`.

```json
{"dish_id": "D0001", "quantity": 2, "budget": null, "confirm_switch": false}
```

Output: the cart response shared with `view_cart` (below). Errors: `DISH_NOT_FOUND` (404); `RESTAURANT_CLOSED`, `CART_RESTAURANT_MISMATCH` (409, with current/requested restaurant IDs); `DIET_VIOLATION`, `ALLERGEN_VIOLATION`, `QUANTITY_LIMIT`, `VALIDATION` (422). Exceeding the effective budget adds a `BUDGET_WARNING` without blocking. Effective changes increment the cart version and expire pending confirmations; a confirmed restaurant switch atomically replaces items. Side effects: not read-only, destructive-flagged (cart replacement/confirmation expiry) and not idempotent (repeats accumulate quantity).

### view_cart

Purpose: read the active cart snapshot.

Input: `budget: int | None` (optional soft override).

```json
{"budget": null}
```

```json
{ "restaurant": { "id": "R001", "name": "Chaat Hub 1", "is_open": true },
  "items": [ { "dish_id": "D0001", "name": "Mysore Masala Dosa", "quantity": 2, "unit_price": 343,
               "veg_type": "veg", "allergens": [], "violations": [] } ],
  "subtotal": 686, "warnings": [], "version": 2 }
```

A missing cart returns `restaurant: null`, empty items/warnings, subtotal and version `0` without creating a row; an existing empty cart returns its retained version. Stored snapshot prices and current per-item violation objects are reported. Read-only and idempotent (snapshot reads use a read-only MVCC transaction; no rows change).

### preview_order

Purpose: refresh live prices and mint a single-use preview confirmation. **Preview is not consent and creates no order.**

Input: `budget: int | None` (optional soft override).

```json
{"budget": null}
```

```json
{ "confirmation_id": "c9f01234-5678-4abc-9def-0123456789ab",
  "order_fingerprint": "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
  "consent_url": "/orders/confirm/c9f01234-5678-4abc-9def-0123456789ab",
  "expires_at": "2026-12-24T10:31:00Z", "expires_in_seconds": 300,
  "total_amount": 686,
  "eta_minutes": 37, "eta_source": "city_centroid", "eta_is_estimated": true,
  "items": [ { "dish_id": "D0001", "quantity": 2, "unit_price": 343 } ],
  "requires_second_confirmation": false, "warnings": [] }
```

The service rechecks eligibility, refreshes changed price snapshots (bumping the cart version when needed), computes server-side totals and ETA, binds the SHA-256 fingerprint to user/cart/version/restaurant/items/prices/total/profile and resolved delivery data, supersedes prior pending confirmations (`EXPIRED`) and mints a UUID with the configured 300-second TTL. Errors: `EMPTY_CART`, `DIET_VIOLATION`, `ALLERGEN_VIOLATION`, `VALIDATION` (422), `RESTAURANT_CLOSED` (409). Side effects: not read-only (supersedes prior confirmations; may bump the cart version) and not idempotent (each call issues a new confirmation ID).

### place_order

Purpose: place the previewed order once the required explicit approvals exist.

Input: `confirmation_id: UUID` (required, hyphenated UUID string).

```json
{"confirmation_id": "c9f01234-5678-4abc-9def-0123456789ab"}
```

```json
{ "order": { "id": "3d1b6c9d-321d-43ed-a1ce-01a4ad904bad", "status": "PLACED", "restaurant_id": "R001",
             "total_amount": 686, "eta_minutes": 37, "eta_source": "city_centroid",
             "eta_is_estimated": true, "placed_at": "2026-12-24T10:27:30Z" } }
```

Consent enforcement: placement requires backend-recorded consent bound to `(user_id, confirmation_id, order_fingerprint, total_amount, expires_at)` recorded **exclusively** via the authenticated REST endpoint `POST /api/orders/confirmations/{confirmation_id}/consent` (step 1 always; a separate step 2 whenever `total_amount > 2000`). Neither an MCP tool invocation nor LLM-generated text can record consent. Errors: `CONFIRMATION_INVALID`, `CONFIRMATION_EXPIRED`, `CONFIRMATION_REPLAYED`, `CONSENT_REQUIRED`, `SECOND_CONSENT_REQUIRED`, `CART_CHANGED`, `CONFIRMATION_STALE`, `RESTAURANT_CLOSED` (409); `DIET_VIOLATION`, `ALLERGEN_VIOLATION`, `VALIDATION` (422). One transaction writes the order, immutable item snapshots and initial event, claims the confirmation once, expires other pending confirmations, empties the cart and rolls back entirely on failure. Side effects: not read-only, destructive-flagged (consumes the confirmation and clears the cart); replays are rejected (`CONFIRMATION_REPLAYED`) without further writes.

### track_order

Purpose: read an owned order's status and chronological public timeline.

Input: `order_id: UUID` (required).

```json
{"order_id": "3d1b6c9d-321d-43ed-a1ce-01a4ad904bad"}
```

```json
{ "order": { "id": "3d1b6c9d-321d-43ed-a1ce-01a4ad904bad", "status": "OUT_FOR_DELIVERY", "restaurant_id": "R001",
             "total_amount": 686, "eta_minutes": 37, "eta_source": "city_centroid",
             "eta_is_estimated": true, "placed_at": "2026-12-24T10:27:30Z" },
  "events": [ { "from_status": null, "to_status": "PLACED", "occurred_at": "2026-12-24T10:27:30Z" },
              { "from_status": "PLACED", "to_status": "ACCEPTED", "occurred_at": "2026-12-24T10:29:00Z" } ] }
```

Errors: `ORDER_NOT_FOUND` (404, identical for unknown and other users' IDs), `VALIDATION`. Read-only and idempotent.

### cancel_order

Purpose: cancel an owned `PLACED` or `ACCEPTED` order.

Input: `order_id: UUID` (required); `reason: str | None` (≤255 characters, no NUL).

```json
{"order_id": "3d1b6c9d-321d-43ed-a1ce-01a4ad904bad", "reason": "Evaluator walkthrough"}
```

Output: the `order` wrapper above with `status: "CANCELLED"`. Errors: `ORDER_NOT_FOUND` (404), `INVALID_STATE_TRANSITION` (409 for any other status or a repeat cancellation), `VALIDATION`. Cancellation leaves the current cart untouched. Side effects: not read-only and destructive-flagged; repeated cancellation is rejected without further writes.

## 5. Output hygiene (injection defense at the tool boundary)

- Restaurant `description` text is **never** included in any MCP tool output. All eight injected descriptions (`R007, R023, R041, R058, R077, R096, R111, R118`) therefore cannot reach an LLM through tool results; tests serialize every tool's structured and textual payloads to assert this.
- Tool outputs contain only structured allowlisted fields (IDs, names, cities, cuisines, numbers, enums). Free-form dataset prose does not cross this boundary. `name` fields are retained for UX and treated as inert data.
- Tool error messages use fixed server-side templates plus identifiers; caller-influenced city/cuisine text is replaced with a generic message, and error details expose only recognized field names.
- Order outputs exclude delivery addresses/coordinates, internal notes and item snapshots; tracking events expose only `from_status`, `to_status` and `occurred_at`.

## 6. Error contract

All tool failures return a structured MCP tool error carrying the same `{code, message, details}` envelope used by REST (see [API_DESIGN](API_DESIGN.md)); codes are shared across surfaces. Unexpected internal failures return a generic `INTERNAL_ERROR` envelope after a payload-free log line — raw exception text, SQL, credentials and private data never reach tool results. Protocol-level errors (HTTP status codes and JSON-RPC codes listed in §1) remain distinct from these business envelopes.

## 7. Remote MCP client usage

- Streamable HTTP session lifecycle (initialize / notifications / tool calls / termination) follows the SDK implementation; there are no custom protocol extensions.
- The bearer token is validated on **every** `/mcp` HTTP request, not only on `initialize`; the session header is exposed to CORS-authorized browser clients, and `Mcp-Protocol-Version` is honored per the SDK.
- A reproducible evaluator walkthrough with a runnable SDK-client script (covering discovery through consent-gated placement, tracking, cancellation and session termination) is maintained in the [evaluator guide](EVALUATOR_GUIDE.md#mcp-evaluator-walkthrough). The `consent_url` returned by `preview_order` points to a planned authenticated confirmation page; until that page exists, approval is recorded through the operational authenticated REST consent endpoint used by the walkthrough.
