# Twiggy Genie — MCP Design

## 1. Transport and hosting

- Protocol: Model Context Protocol, Streamable HTTP transport, mounted in the same FastAPI app at `/mcp`.
- Per-request auth: **every** HTTP request to `/mcp` (initialize, tool calls, notifications, GET/DELETE) validates the `Authorization: Bearer <JWT>` signature, `iss`, `aud`, and `exp` via the same auth middleware as `/api` (`401 UNAUTHENTICATED` when missing, malformed, or expired). Session init binds the `Mcp-Session-Id` to `sub` (`user_id`), and every subsequent request verifies `token.sub == session.user_id` (`403 FORBIDDEN` on mismatch; a refreshed/replaced token for the same `sub` with a valid `exp` is accepted).
- Tool dispatch: every tool handler resolves the user from the validated per-request token, opens a DB session-scoped unit of work, and calls the service layer. Handlers contain no SQL and no business rules.
- **Tool set is exactly eight.** No helper tools, no admin tools, no dynamic tool registration. This is a hard requirement; the server's tool manifest is asserted in tests to have exactly these names.

## 2. Identity and isolation in tools

No tool input contains a user ID, cart ID, or order-list scope parameter. The caller's user is derived from the bearer token. `track_order` and `cancel_order` take an `order_id` which is only resolvable against the caller's own orders — another user's order behaves as nonexistent (`ORDER_NOT_FOUND`). `add_to_cart`, `view_cart`, `preview_order`, and `place_order` operate exclusively on the caller's active cart. This closes IDOR by construction.

## 3. Tool schemas

All inputs/outputs are Pydantic v2 models exported as JSON Schema for the MCP tool manifest. Field lists below are normative.

### search_restaurants
Input:
- `city: str | None = None` — trimmed, collapsed whitespace, case-insensitive match against the 6 dataset cities; defaults to caller's profile `city`.
- `cuisine: str | None = None` — trimmed, collapsed whitespace, case-insensitive match against the 8 dataset cuisines.
- `name_query: str | None = None` — trimmed, collapsed whitespace, max 100 chars, case-insensitive substring match against `restaurants.name`.
- `open_only: bool = True` — when `true`, requires `is_open = true` AND current IST (`Asia/Kolkata`) time within `open_hours` (inclusive start, exclusive end, handling `18:00-02:00`).
- `veg_safe: bool | None = None` — defaults to `True` when caller `diet ∈ {veg, jain}`, `None` otherwise. When `True`, filters to restaurants that have at least one dish with `veg_type = 'veg'` (and `jain_friendly = true` if caller `diet = 'jain'`) that also passes caller's `allergens` exclusions.
- `max_price_band: int | None = None` — integer `1..4` (`ge=1, le=4`).

Output:
```json
{ "restaurants": [ { "id": "R018", "name": "Masala House 18", "city": "Bengaluru", "cuisine": "North Indian",
    "rating": 4.2, "price_band": 2, "is_open": true, "open_hours": "10:00-23:00",
    "eta_minutes": 36, "eta_source": "city_centroid", "eta_is_estimated": true } ] }
```
`eta_minutes` = `max(5, ceil(distance_km / 20 * 60))` (travel time in minutes; dish `prep_minutes` is added at preview/place); `eta_source` is `"user_coordinates"` (`eta_is_estimated: false`) or `"city_centroid"` (`eta_is_estimated: true`).
Errors: `VALIDATION` (invalid city/cuisine/price_band, or missing both user coordinates and a supported city centroid; bad city/cuisine spelling surfaces a did-you-mean message).

### get_menu
Input:
- `restaurant_id: str` — required, pattern `^R\d{3}$`.
- `veg_only: bool | None = None` — defaults to `True` for caller `diet ∈ {veg, jain}`.
- `jain_friendly: bool | None = None` — defaults to `True` for caller `diet = 'jain'`.
- `max_price: int | None = None` — integer `> 0`.
- `spice_min: int | None = None` — integer `0..5` (`ge=0, le=5`).
- `spice_max: int | None = None` — integer `0..5` (`ge=0, le=5`; `spice_min <= spice_max` when both provided).
- `exclude_allergens: list[AllergenEnum] | None = None` — defaults to caller's `allergens` set; applies the shared deterministic profile-to-filter mapping including the conservative `egg`-allergen rule.

Output:
```json
{ "restaurant": { "id": "R001", "name": "Chaat Hub 1", "city": "Bengaluru", "is_open": true, "open_hours": "10:00-23:00" },
  "dishes": [ { "id": "D0001", "name": "Mysore Masala Dosa", "veg_type": "veg", "jain_friendly": false,
                "spice_level": 4, "allergens": [], "price": 343, "prep_minutes": 10, "rating": 4.1 } ] }
```
Errors: `RESTAURANT_NOT_FOUND`, `VALIDATION`. Closed/out-of-hours restaurants may still return menus (browsing is safe) with `is_open` / `open_hours` so the agent can explain ordering is blocked.

### add_to_cart
Input:
- `dish_id: str` — required, pattern `^D\d{4}$`.
- `quantity: int = 1` — integer `1..50` (`ge=1, le=50`).
- `budget: int | None = None` — optional integer `> 0` per-request soft budget override (`effective_budget = budget if budget is not None else profile.budget_max`).
- `confirm_switch: bool = False` — must default to `False`; never silently replaces an existing restaurant's cart. Only when `confirm_switch = True` (after explicit user approval following `CART_RESTAURANT_MISMATCH`) does `add_to_cart` atomically lock the cart, clear previous items, increment `version`, invalidate any `PENDING` confirmations and associated consents (`EXPIRED`), and add the new dish (rolling back if the new dish fails guards).

Output: the caller's updated cart in the `view_cart` shape.
Errors (deterministic guards, blocking): `DISH_NOT_FOUND`, `RESTAURANT_CLOSED` (either `is_open = false` or outside IST `open_hours`), `DIET_VIOLATION`, `ALLERGEN_VIOLATION`, `CART_RESTAURANT_MISMATCH` (`details: {"current_restaurant_id": "…", "requested_restaurant_id": "…"}`), `QUANTITY_LIMIT`, `VALIDATION`. Budget is a soft preference everywhere: output carries `warnings: [{"code": "BUDGET_WARNING", …}]` when `subtotal > effective_budget`.

### view_cart
Input: `budget: int | None = None` (optional integer `> 0` per-request soft budget override). Output:
```json
{ "restaurant": { "id": "R001", "name": "Chaat Hub 1", "is_open": true },
  "items": [ { "dish_id": "D0001", "name": "Mysore Masala Dosa", "quantity": 1, "unit_price": 343,
               "veg_type": "veg", "allergens": [], "violations": [] } ],
  "subtotal": 343, "warnings": [], "version": 3 }
```

### preview_order
Input: `budget: int | None = None` (optional integer `> 0` per-request soft budget override). Re-validates all guards (diet, allergens, IST availability) against current catalog/profile, refreshes `unit_price_snapshot` if live `dishes.price` changed, recomputes totals and ETA (`max(prep_minutes) + max(5, ceil(distance_km / 20 * 60))`) server-side, computes `order_fingerprint`, snapshots cart items, and mints a single-use UUID `confirmation_id` with TTL (default 300 s). **Preview generation is not user consent.** Output:
```json
{ "confirmation_id": "c9f01234-5678-4abc-9def-0123456789ab",
  "order_fingerprint": "a3f9…",
  "consent_url": "/orders/confirm/c9f01234-5678-4abc-9def-0123456789ab",
  "expires_at": "2026-12-21T10:31:00Z", "expires_in_seconds": 300,
  "total_amount": 686,
  "eta_minutes": 41, "eta_source": "city_centroid", "eta_is_estimated": true,
  "items": [ { "dish_id": "D0001", "quantity": 2, "unit_price": 343 } ],
  "requires_second_confirmation": false, "warnings": [] }
```
`requires_second_confirmation` is `true` iff `total_amount > 2000`. Errors: `EMPTY_CART`, `RESTAURANT_CLOSED`, `DIET_VIOLATION`, `ALLERGEN_VIOLATION`, `VALIDATION`.

### place_order
Input:
- `confirmation_id: UUID` — required, strict UUID format (`format: "uuid"`). **No boolean consent parameter is accepted**; neither an MCP tool invocation nor LLM-generated text can ever prove human consent.

Output:
```json
{ "order": { "id": "3d1b…", "status": "PLACED", "restaurant_id": "R001", "total_amount": 686,
             "eta_minutes": 41, "eta_source": "city_centroid", "eta_is_estimated": true, "placed_at": "…" } }
```
Consent & freshness enforcement: `place_order` requires backend-recorded user consent bound to `(user_id, confirmation_id, order_fingerprint, total_amount, expires_at)` recorded exclusively via `POST /api/orders/confirmations/{confirmation_id}/consent` (step 1, plus a separate step 2 when `total_amount > 2000`). External MCP clients direct the human user to `consent_url` (an authenticated Twiggy confirmation page backed by the same consent service) before calling `place_order`.
Errors: `CONFIRMATION_INVALID`, `CONFIRMATION_EXPIRED`, `CONFIRMATION_REPLAYED`, `CONSENT_REQUIRED`, `SECOND_CONSENT_REQUIRED`, `CART_CHANGED`, `CONFIRMATION_STALE`, `RESTAURANT_CLOSED`, `VALIDATION`.

### track_order
Input: `order_id: UUID` (strict UUID format). Output:
```json
{ "order": { "id": "3d1b…", "status": "OUT_FOR_DELIVERY", "restaurant_id": "R001", "total_amount": 686,
             "eta_minutes": 41, "eta_source": "city_centroid", "eta_is_estimated": true, "placed_at": "…" },
  "events": [ { "from_status": null, "to_status": "PLACED", "occurred_at": "…" },
              { "from_status": "PLACED", "to_status": "ACCEPTED", "occurred_at": "…" } ] }
```
Errors: `ORDER_NOT_FOUND` (covers cross-user access), `VALIDATION`.

### cancel_order
Input: `order_id: UUID` (strict UUID format), `reason: str | None = None` (max 255 chars). Allowed only for `status ∈ {PLACED, ACCEPTED}`; otherwise `INVALID_STATE_TRANSITION`. Output: the order object with `status: "CANCELLED"`. Errors: `ORDER_NOT_FOUND`, `INVALID_STATE_TRANSITION`, `VALIDATION`.

## 4. Output hygiene (injection defense at the tool boundary)

- Restaurant `description` text is **never** included in any MCP tool output. All eight injected descriptions (`R007, R023, R041, R058, R077, R096, R111, R118`) therefore cannot reach the LLM through tool results.
- Tool outputs contain only structured fields (IDs, enums, numbers, names). Free-form dataset prose does not cross this boundary. `name` fields are retained (needed for UX) and are treated as inert data; they are never concatenated into prompts as instructions.
- Tool error messages are constructed from fixed server-side templates plus identifiers — dataset-derived text is not interpolated into error prose beyond enumerated names/IDs.
- If a future need requires descriptions in tool output, the plan requires an explicit sanitization gate plus a labeled data section; by default this stays disabled.

## 5. Error contract

All tool failures return a structured MCP tool error with the same `{code, message, details}` envelope used by REST (API_DESIGN). Codes are shared across surfaces so the agent, the REST clients, and the eval harness reason over one taxonomy.

## 6. Remote MCP client compatibility notes

- Streamable HTTP session lifecycle (initialize / notifications / tool calls) follows the MCP SDK server implementation; no custom protocol extensions.
- The bearer token is validated (signature + `exp` + `sub == session.user_id`) on **every** `/mcp` HTTP request, not only on session `initialize`.
- The manifest advertises JSON Schema generated from the Pydantic models above, so an external MCP client sees stable, typed signatures for all eight tools.
