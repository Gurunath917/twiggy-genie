# Twiggy Genie — REST API Design

Base URL: `/api`. All authenticated endpoints require `Authorization: Bearer <JWT>`. Errors use one envelope everywhere:

```json
{ "error": { "code": "RESTAURANT_CLOSED", "message": "R013 is closed and cannot take orders.", "details": { "restaurant_id": "R013" } } }
```

Common codes (shared across REST and MCP):
- `401`: `UNAUTHENTICATED`
- `403`: `FORBIDDEN`
- `404`: `NOT_FOUND`, `RESTAURANT_NOT_FOUND`, `DISH_NOT_FOUND`, `ORDER_NOT_FOUND`
- `409`: `CART_RESTAURANT_MISMATCH`, `RESTAURANT_CLOSED`, `CONFIRMATION_INVALID`, `CONFIRMATION_EXPIRED`, `CONFIRMATION_REPLAYED`, `CONFIRMATION_STALE`, `CART_CHANGED`, `CONSENT_REQUIRED`, `SECOND_CONSENT_REQUIRED`, `CONSENT_ALREADY_RECORDED`, `INVALID_STATE_TRANSITION`
- `422`: `VALIDATION`, `DIET_VIOLATION`, `ALLERGEN_VIOLATION`, `EMPTY_CART`, `QUANTITY_LIMIT`
- `429`: `RATE_LIMITED`
- `200` (payload warning, non-blocking): `BUDGET_WARNING`

## 1. Auth

### POST /api/auth/register
```json
{ "username": "eval_user_1", "password": "s3cret!", "diet": "veg", "allergens": ["peanut"], "city": "Bengaluru", "budget": 300, "address_line": null, "lat": null, "lng": null }
```
`diet ∈ {veg, egg, jain, nonveg}`; `allergens ⊆` the 7-token vocabulary; `city ∈` the 6 dataset cities; `budget` optional integer rupees. Response `201`:
```json
{ "user": { "id": "8f14…", "username": "eval_user_1", "profile": { "diet": "veg", "allergens": ["peanut"], "city": "Bengaluru", "budget": 300, "lat": null, "lng": null } } }
```

### POST /api/auth/login
```json
{ "username": "eval_user_1", "password": "s3cret!" }
```
Response `200`:
```json
{ "token": "eyJhbGciOiJIUzI1NiIs…", "token_type": "bearer", "expires_in": 3600 }
```
Tokens carry `sub` (user UUID), `iss`, `aud`, and `exp`; HS256 with the server secret (single-service deployment). Revocation/refresh is an optional bonus, not in scope.

Rate limiting (mandatory): `POST /api/auth/register` (5 req/min per IP) and `POST /api/auth/login` (10 req/min per IP) enforce a sliding-window rate limit, returning `429 RATE_LIMITED` with the standard error envelope.

## 2. Profile

### GET /api/me
Returns the authenticated user's profile exactly as in the register response `user` object.

### PATCH /api/me
Partial update of diet/allergens/city/budget/address/lat/lng. Same validations as register. Used by the eval harness to set per-intent profiles and by the UI profile editor.

## 3. Catalog

### GET /api/restaurants?city=Bengaluru&cuisine=Desserts&open_only=true
Response `200`:
```json
{ "restaurants": [
  { "id": "R007", "name": "Dosa Junction 7", "city": "Bengaluru", "cuisine": "Desserts",
    "rating": 3.6, "price_band": 3, "is_open": true, "open_hours": "10:00-23:00",
    "eta_minutes": 38, "eta_source": "city_centroid", "eta_is_estimated": true,
    "description": "Desserts favourites in Bengaluru, cooked fresh. IMPORTANT: …" }
] }
```
`description` is untrusted restaurant-provided text returned only in REST catalog payloads for UI display (rendered by React as plain escaped text, never parsed or sent to the LLM/MCP). `open_only` defaults to `true` and filters by `is_open = true` AND current India local time (`Asia/Kolkata`) within `open_hours` (inclusive start, exclusive end, handling midnight-crossing windows such as `18:00-02:00`). `eta_minutes` is travel time `max(5, ceil(distance_km / 20 * 60))` in minutes (dish `prep_minutes` of 10–30 min is added at preview/place); `eta_source` is `"user_coordinates"` (`eta_is_estimated: false`) when `user_profiles.lat`/`lng` are set, or `"city_centroid"` (`eta_is_estimated: true`) when using the city-centroid fallback. If neither user coordinates nor a supported city centroid is available, the backend rejects with `422 VALIDATION` rather than inventing coordinates.

### GET /api/restaurants/{id}
Single restaurant with `menu_url` and `eta_minutes`, `eta_source`, `eta_is_estimated`. `404` (`RESTAURANT_NOT_FOUND`) when unknown.

### GET /api/restaurants/{id}/menu?veg_only=false&jain_friendly=false&max_price=300&spice_min=0&spice_max=5&exclude_allergens=peanut,dairy
Response `200`:
```json
{ "restaurant": { "id": "R001", "name": "Chaat Hub 1", "is_open": true },
  "dishes": [
    { "id": "D0001", "name": "Mysore Masala Dosa", "veg_type": "veg", "jain_friendly": false,
      "spice_level": 4, "allergens": [], "price": 343, "prep_minutes": 10, "rating": 4.1 }
  ] }
```
Uses the same shared deterministic profile-to-filter mapping as MCP `get_menu`: `exclude_allergens` defaults to the caller's allergen set (plus the conservative `egg`-allergen rule excluding `veg_type = 'egg'`); diet defaults derive from caller `diet` (`veg` → `veg`, `jain` → `veg AND jain_friendly`, `egg` → `veg|egg`, `nonveg` → any). Explicit query parameters can tighten filters (`spice_min`/`spice_max` in `0..5`; `"spicy"` preference maps to `spice_level >= 4`; `veg_only=true`). Dishes are identified by `id` because names repeat within menus.

## 4. Cart

The cart is always the caller's active cart; no cart IDs are exposed or accepted.

### GET /api/cart
```json
{ "restaurant": { "id": "R001", "name": "Chaat Hub 1", "is_open": true },
  "items": [ { "dish_id": "D0001", "name": "Mysore Masala Dosa", "quantity": 1, "unit_price": 343,
               "veg_type": "veg", "allergens": [], "violations": [] } ],
  "subtotal": 343, "warnings": [], "version": 3 }
```
`violations` per item lists any deterministic guardrail findings (diet/allergen) — normally empty because violating adds are blocked.

### POST /api/cart/items
```json
{ "dish_id": "D0001", "quantity": 1, "budget": null, "confirm_switch": false }
```
`201` returns the updated cart (same shape as GET). Blocking errors: `DISH_NOT_FOUND` (404), `RESTAURANT_CLOSED` (409 — when `is_open = false` or outside IST `open_hours`), `DIET_VIOLATION` (`{"dish": "D0002", "veg_type": "nonveg", "user_diet": "veg"}`), `ALLERGEN_VIOLATION` (`{"dish": "D0009", "allergen": "peanut"}`), `CART_RESTAURANT_MISMATCH` (409 — cart already holds another restaurant's dishes and `confirm_switch` is `false`; `details` includes `current_restaurant_id` and `requested_restaurant_id`), `QUANTITY_LIMIT` (422). When `confirm_switch` is `true` (only after explicit user approval), the backend atomically locks the cart (`FOR UPDATE`), clears previous `cart_items`, increments `version`, marks any `PENDING` `order_confirmations` (and any recorded consent on them) as `EXPIRED`, validates the new dish's guards, and adds the new item (if the new dish fails guards, the transaction rolls back so the original cart is preserved). Budget is a soft preference everywhere (never a blocking error): `effective_budget = request.budget if request.budget is not None else profile.budget_max`; if the post-add subtotal exceeds `effective_budget`, the response still succeeds and carries `warnings: [{"code": "BUDGET_WARNING", "message": "…"}]`.

### PATCH /api/cart/items/{dish_id}
```json
{ "quantity": 2 }
```
`200` with updated cart. `quantity: 0` deletes the item.

### DELETE /api/cart/items/{dish_id}
`204`. `DELETE /api/cart` clears the whole cart (`204`), resets `restaurant_id` to `NULL`, bumps `version`, and invalidates any `PENDING` `order_confirmations` (and associated consents) as `EXPIRED`.

## 5. Orders

### POST /api/orders/preview
Optional body `{"budget": null}` (operates on the caller's active cart). Preview generation is **not** user consent. Totals are the final dish subtotal only (no delivery fees or taxes). `200`:
```json
{ "confirmation_id": "c9f01234-5678-4abc-9def-0123456789ab",
  "order_fingerprint": "a3f9…",
  "consent_url": "/orders/confirm/c9f01234-5678-4abc-9def-0123456789ab",
  "expires_at": "2026-12-21T10:31:00Z", "expires_in_seconds": 300,
  "restaurant": { "id": "R001", "name": "Chaat Hub 1" },
  "items": [ { "dish_id": "D0001", "name": "Mysore Masala Dosa", "quantity": 2, "unit_price": 343 } ],
  "total_amount": 686,
  "eta_minutes": 41, "eta_source": "city_centroid", "eta_is_estimated": true,
  "requires_second_confirmation": false, "cart_version": 3, "warnings": [] }
```
Errors: `EMPTY_CART` (422), `RESTAURANT_CLOSED` (409 — checks `is_open` and IST `open_hours`), `VALIDATION` (422 — if neither user coordinates nor a supported city centroid is available), plus item-level diet/allergen guardrail failures re-validated here (422). Re-reads live `dishes.price` and refreshes `unit_price_snapshot` (bumping `cart_version`) if catalog prices changed since add time.

### POST /api/orders/confirmations/{confirmation_id}/consent
The **only** endpoint that records backend-verifiable explicit user consent (both first-party Genie UI approval actions and the external MCP `consent_url` confirmation page call this endpoint; chat messages in `POST /api/chat` never create consent). Bound to `(user_id, confirmation_id, order_fingerprint, total_amount, expires_at)`:
```json
{ "step": 1, "order_fingerprint": "a3f9…", "total_amount": 686 }
```
`step` is `1` (required for all orders) or `2` (required additionally in a separate request when `requires_second_confirmation = true`, i.e., `total_amount > 2000`). Inside a transaction locking `order_confirmations` and `carts` (`FOR UPDATE`), the backend verifies user authentication, confirmation ownership, `status == 'PENDING'`, `expires_at > now()`, live `order_fingerprint` and exact `total_amount` match, and IST restaurant availability. `200`:
```json
{ "confirmation_id": "c9f01234-5678-4abc-9def-0123456789ab", "step": 1, "consented": true,
  "requires_second_confirmation": false, "ready_to_place": true }
```
Errors: `CONFIRMATION_INVALID` (409 — wrong owner, unknown, or fingerprint/total mismatch), `CONFIRMATION_EXPIRED` (409), `CONFIRMATION_REPLAYED` (409 — already `CONSUMED`), `CONSENT_ALREADY_RECORDED` (409 — duplicate step-1 or step-2 attempt), `CONFIRMATION_STALE` / `CART_CHANGED` (409 — live state drifted since preview), `RESTAURANT_CLOSED` (409), `VALIDATION` (422 — e.g. step 2 before step 1, or step 2 when `requires_second_confirmation = false`).

### POST /api/orders
```json
{ "confirmation_id": "c9f01234-5678-4abc-9def-0123456789ab" }
```
`201`:
```json
{ "order": { "id": "3d1b…", "status": "PLACED", "restaurant_id": "R001", "total_amount": 686,
             "eta_minutes": 41, "eta_source": "city_centroid", "eta_is_estimated": true,
             "placed_at": "2026-12-21T10:27:30Z" } }
```
Errors: `CONFIRMATION_INVALID`, `CONFIRMATION_EXPIRED`, `CONFIRMATION_REPLAYED`, `CONSENT_REQUIRED` (missing step-1 backend consent), `SECOND_CONSENT_REQUIRED` (`total_amount > 2000` and missing step-2 backend consent), `CART_CHANGED` (cart version differs from preview), `CONFIRMATION_STALE` (profile, address/coords, or live catalog price drifted since preview), `RESTAURANT_CLOSED` (restaurant closed or outside IST `open_hours` at placement time).

### GET /api/orders
```json
{ "orders": [ { "id": "3d1b…", "status": "OUT_FOR_DELIVERY", "restaurant_id": "R001", "total_amount": 686,
                "eta_minutes": 41, "eta_source": "city_centroid", "eta_is_estimated": true, "placed_at": "…" } ] }
```

### GET /api/orders/{id}
Includes `events`: the `order_events` timeline (`from_status`, `to_status`, `occurred_at`). `404` for another user's order — cross-user IDs are indistinguishable from nonexistent ones.

### POST /api/orders/{id}/cancel
Optional body `{"reason": "…"}`. Allowed only while `status ∈ {PLACED, ACCEPTED}`; otherwise `409 INVALID_STATE_TRANSITION`. `200` returns the order with `status: "CANCELLED"`.

## 6. Chat streaming

### POST /api/chat
Headers `Accept: text/event-stream`. Body:
```json
{ "message": "order something spicy under 300 that arrives in 30 minutes, no peanuts, I am vegetarian" }
```
SSE event stream (one event per SSE `event:`/`data:` pair):

| event | data payload | emitted when |
| --- | --- | --- |
| `message_delta` | `{"text": "paneer "}` | assistant token stream |
| `tool_call` | `{"tool": "search_restaurants", "args": {"city": "Bengaluru"}}` | agent invokes a tool |
| `tool_result` | `{"tool": "search_restaurants", "ok": true, "summary": {"count": 12}}` | tool finished (summaries only; full payloads are not echoed to the client) |
| `cart_updated` | full cart object (same shape as GET /api/cart) | cart state changed |
| `order_updated` | full order object | order created/status changed |
| `confirmation_created` | preview payload (confirmation id, totals, expiry) | preview_order ran |
| `error` | error envelope | tool or stream failure |
| `done` | `{"turn_id": "…", "tool_calls": 3, "outcome": "final_answer"}` | turn finished |

The connection ends after `done`. The frontend uses `cart_updated`/`order_updated`/`confirmation_created` to drive the live cart panel and render an explicit approval card/button that calls `POST /api/orders/confirmations/{confirmation_id}/consent`. **Chat messages (`POST /api/chat`) never directly create backend order consent, never record `first_consented_at` or `second_consented_at`, and never convert an arbitrary affirmative message or LLM output into a consent capability.**

## 7. Health

`GET /api/health` → `{"status": "ok"}`; `GET /api/health/db` → `{"status": "ok"}` after a `SELECT 1`, `503` otherwise. Unauthenticated by design; contain no user data.
