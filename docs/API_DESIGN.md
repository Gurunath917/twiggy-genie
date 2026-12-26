# Twiggy Genie — REST API Design

> **Status note:** Historical early API design snapshot preserved below. The live FastAPI router implements **22 HTTP operations across 18 `/api` paths** (including `POST /api/chat` SSE and `POST /api/eval/token`) plus `/mcp`, the Genie agent, React frontend, and evaluation harness. See [EVALUATOR_GUIDE.md](EVALUATOR_GUIDE.md) and [README.md](../README.md).

**M1–M4 implemented.** The [router inventory](EVALUATOR_GUIDE.md#implemented-api-endpoints) contains 20 operations on 16 paths under `/api`. Registration, login and the two health operations are public. All other implemented operations require `Authorization: Bearer <JWT>`. The streaming chat contract in §6 is planned for M6.

Send JSON request bodies with `Content-Type: application/json`. Body models reject extra fields. Use the actual returned IDs, token, total and fingerprint when following the [walkthrough](EVALUATOR_GUIDE.md#swagger-evaluator-walkthrough). Examples use synthetic values and selected catalog entries. Errors have one envelope.

```json
{ "error": { "code": "RESTAURANT_CLOSED", "message": "R013 is closed and cannot take orders.", "details": { "restaurant_id": "R013" } } }
```

### Error and warning codes

The planned MCP tools will reuse these codes.

- `401`: `UNAUTHENTICATED`
- `403`: `FORBIDDEN`
- `404`: `NOT_FOUND`, `RESTAURANT_NOT_FOUND`, `DISH_NOT_FOUND`, `ORDER_NOT_FOUND`
- `409`: `CONFLICT`, `CART_RESTAURANT_MISMATCH`, `RESTAURANT_CLOSED`, `CONFIRMATION_INVALID`, `CONFIRMATION_EXPIRED`, `CONFIRMATION_REPLAYED`, `CONFIRMATION_STALE`, `CART_CHANGED`, `CONSENT_REQUIRED`, `SECOND_CONSENT_REQUIRED`, `CONSENT_ALREADY_RECORDED`, `INVALID_STATE_TRANSITION`
- `422`: `VALIDATION`, `DIET_VIOLATION`, `ALLERGEN_VIOLATION`, `EMPTY_CART`, `QUANTITY_LIMIT`
- `429`: `RATE_LIMITED`
- `500` and `503` cover `INTERNAL_ERROR` and `DATABASE_UNAVAILABLE` respectively.
- `BUDGET_WARNING` appears inside `warnings` on successful cart or preview responses (200 or 201).

## 1. Auth

### POST /api/auth/register
```json
{ "username": "eval_user_1", "password": "ExampleOnly_73!", "diet": "veg", "allergens": ["peanut"], "city": "Bengaluru", "budget": 900, "address_line": null, "lat": null, "lng": null }
```
Required fields are `username` (3–64 characters, normalized to lowercase, letters a–z, digits, `_`, `.` or `-`), `password` (8–128 characters, nonblank), `diet` (`veg`, `jain`, `egg` or `nonveg`) and `city` (Bengaluru, Chennai, Delhi, Hyderabad, Mumbai or Pune). Optional fields are `allergens` (default `[]`, deduplicated), positive whole-rupee `budget`, `address_line` (up to 255 characters, no NUL) and paired finite `lat`/`lng` within ±90/±180. Allergen codes are `dairy`, `egg`, `gluten`, `peanut`, `shellfish`, `soy` and `tree_nut`.

Duplicate usernames return `409 CONFLICT`. Success returns `201` with a `user` wrapper.
```json
{ "user": { "id": "8f143ed1-18eb-4daf-b4b7-2135731565db", "username": "eval_user_1", "profile": { "diet": "veg", "allergens": ["peanut"], "city": "Bengaluru", "budget": 900, "lat": null, "lng": null } } }
```

### POST /api/auth/login
```json
{ "username": "eval_user_1", "password": "ExampleOnly_73!" }
```
Supply only `username` and `password`. Invalid credentials return `401 UNAUTHENTICATED`. Success returns `200` with a bearer token and its lifetime in seconds.
```json
{ "token": "<access-token>", "token_type": "bearer", "expires_in": 3600 }
```
Tokens carry `sub` (user UUID), `iss`, `aud`, and `exp`; HS256 with the server secret (single-service deployment). Revocation/refresh is an optional bonus, not in scope.

Rate limiting (mandatory): `POST /api/auth/register` (5 req/min per IP) and `POST /api/auth/login` (10 req/min per IP) enforce a sliding-window rate limit, returning `429 RATE_LIMITED` with the standard error envelope.

## 2. Profile

### GET /api/me
Returns `200` with the inner user object from registration (`id`, `username` and `profile`) directly. The profile includes diet, sorted allergens, city, budget and coordinates. The server persists `address_line` but excludes it from profile responses.

### PATCH /api/me
Send any subset of `diet`, `allergens`, `city`, `budget`, `address_line`, `lat` and `lng`. Omitted fields retain their values. Only budget, address and coordinates can be cleared with `null`. Use `[]` to clear allergens. Coordinates must form a valid pair after merging with stored values. Numeric strings and booleans are rejected for budget and coordinates. Budget must be an integer from 1 to 2,147,483,647.

```json
{"budget":900,"allergens":["peanut","soy"]}
```

Returns the same bare user shape as GET (200). An empty object or unchanged values preserve `updated_at`. Identity and other unknown fields return `422 VALIDATION`.

## 3. Catalog

### GET /api/restaurants

| Query field | Accepted values and behavior |
| --- | --- |
| `city` | One of the six cities, defaulting to the profile city |
| `cuisine` | Biryani, Chinese, Desserts, Healthy, North Indian, Seafood, South Indian or Street Food |
| `name_query` | Case-insensitive literal substring, at most 100 characters. A blank query adds no filter. |
| `open_only` | Defaults to `true`. Require the open flag and current IST hours. |
| `veg_safe` | Defaults to `true` for `veg` and `jain`, otherwise disabled. Requires a single compatible vegetarian dish that also passes profile allergen exclusions and the Jain requirement when applicable. |
| `max_price_band` | Inclusive integer upper bound from 1 through 4 |

City and cuisine match case-insensitively after trimming and collapsing whitespace. Unsupported tokens, unknown query fields and malformed values return `422 VALIDATION`. Catalog booleans accept `true` and `false` case-insensitively. Results sort by descending rating then ascending restaurant ID. No matches return an empty list.

For a Bengaluru profile without coordinates, try this search during opening hours.

```http
GET /api/restaurants?city=Bengaluru&cuisine=South%20Indian&name_query=Chaat%20Hub%201&open_only=true&veg_safe=true&max_price_band=2 HTTP/1.1
Authorization: Bearer <access-token>
```

A `200` response contains a `restaurants` array. The description in this example is illustrative.

```json
{ "restaurants": [
  { "id": "R001", "name": "Chaat Hub 1", "city": "Bengaluru", "cuisine": "South Indian",
    "rating": 4.7, "price_band": 2, "is_open": true, "open_hours": "10:00-23:00",
    "eta_minutes": 27, "eta_source": "city_centroid", "eta_is_estimated": true,
    "description": "South Indian dishes in Bengaluru." }
] }
```

REST list and detail expose untrusted restaurant descriptions for escaped plain-text display. Exclude this field from future MCP and LLM inputs. `is_open` reflects the persisted flag **and** current `Asia/Kolkata` time. Start is inclusive and end exclusive. For `18:00-02:00`, times from 18:00 onward or before 02:00 qualify.

Discovery reports travel minutes only, calculated as `max(5, ceil(haversine_km / 20 × 60))`. Profile coordinates give `user_coordinates` and `eta_is_estimated=false`. Otherwise the restaurant city's arithmetic centroid gives `city_centroid` and `true`. Missing both sources returns `422 VALIDATION`.

### GET /api/restaurants/{id}

Returns one unwrapped restaurant object (200) with the list fields plus `menu_url`, e.g. `/api/restaurants/R001/menu`. Closed restaurants remain visible. No query fields are supported. A malformed or unknown restaurant ID returns `404 RESTAURANT_NOT_FOUND` on detail and menu.

### GET /api/restaurants/{id}/menu

| Query field | Behavior |
| --- | --- |
| `veg_only`, `jain_friendly` | Optional booleans. True adds restrictions. Jain-friendly also requires vegetarian. |
| `max_price` | Inclusive whole-rupee upper bound, 1–2,147,483,647 |
| `spice_min`, `spice_max` | Inclusive integers from 0 to 5, minimum ≤ maximum |
| `exclude_allergens` | Additional codes, comma-separated or repeated. Values are trimmed, lowercased and unioned with profile exclusions. Each occurrence allows at most 256 characters. |

Blank or unknown allergen tokens and invalid filter ranges return `422 VALIDATION`. `GET /api/restaurants/R001/menu?veg_only=true&max_price=350&spice_min=4&spice_max=5&exclude_allergens=peanut,dairy` returns `200`. The example shows one matching dish.
```json
{ "restaurant": { "id": "R001", "name": "Chaat Hub 1", "is_open": true },
  "dishes": [
    { "id": "D0001", "name": "Mysore Masala Dosa", "veg_type": "veg", "jain_friendly": false,
      "spice_level": 4, "allergens": [], "price": 343, "prep_minutes": 10, "rating": 4.1 }
  ] }
```
The restaurant summary contains exactly `id`, `name` and effective `is_open`. Dishes sort by ID. Closed menus remain available and an empty match returns an empty `dishes` array. The planned [MCP menu](MCP_DESIGN.md#get_menu) additionally requires city and operating hours.

The profile always applies. `veg` permits vegetarian dishes, `jain` requires vegetarian and Jain-friendly, `egg` permits vegetarian or egg, and `nonveg` permits all categories. Matching allergen codes exclude a dish. Egg allergy also blocks the egg category even without the tag. Explicit false flags never weaken these rules. The planned agent maps “spicy” to `spice_min=4`. Use IDs because dish names repeat.

## 4. Cart

The JWT selects the active cart. Cart and order routes reject all query parameters (`422 VALIDATION`). The client cannot supply a cart ID, owner, price or version. Effective changes increment the version once and expire pending confirmations. No-op edits preserve the version.

### GET /api/cart
```json
{ "restaurant": { "id": "R001", "name": "Chaat Hub 1", "is_open": true },
  "items": [ { "dish_id": "D0001", "name": "Mysore Masala Dosa", "quantity": 1, "unit_price": 343,
               "veg_type": "veg", "allergens": [], "violations": [] } ],
  "subtotal": 343, "warnings": [], "version": 1 }
```
GET returns `200` without creating a cart. Before the first successful add, `restaurant` is null, `items` and `warnings` are empty, and subtotal and version are zero. A cleared cart retains its version history. Reads use stored unit prices and report current item-level `violations` as objects with `code`, `message` and `details` (for example after a profile edit).

### POST /api/cart/items
```json
{ "dish_id": "D0001", "quantity": 1, "budget": null, "confirm_switch": false }
```
Only `dish_id` (`D` followed by four digits) is required. `quantity` defaults to 1, `budget` to null and `confirm_switch` to false. Quantities are strict integers from 1 to 50. Repeated adds sum quantities for the same dish. A successful add returns `201` with the GET cart shape.

- Unknown dish → `404 DISH_NOT_FOUND`. Closed restaurant → `409 RESTAURANT_CLOSED`. Incompatible dish → `422 DIET_VIOLATION` or `ALLERGEN_VIOLATION`. An accumulated quantity above 50 → `422 QUANTITY_LIMIT`. An invalid request quantity → `422 VALIDATION`.
- A restaurant mismatch returns `409 CART_RESTAURANT_MISMATCH` with `current_restaurant_id` and `requested_restaurant_id`. After explicit approval, repeat the add with `confirm_switch=true`. The service validates the new dish before replacing prior items under lock. A failed switch preserves the old cart.
- A supplied `budget` must be an integer from 1 to 2,147,483,647. On add or preview it overrides the profile budget for that request. Exceeding the effective budget adds a `BUDGET_WARNING` object with `code` and `message`. GET and PATCH use the profile budget.

### PATCH /api/cart/items/{dish_id}
```json
{ "quantity": 2 }
```
The only field is the required integer `quantity` (0–50). Positive values replace the quantity and recheck availability and compatibility. Zero removes the line even if the restaurant is closed. Returns the updated cart (200). An absent item or malformed dish path ID returns `404 DISH_NOT_FOUND` on PATCH and item DELETE.

### DELETE /api/cart/items/{dish_id}
Removes one item and returns `204` with no body. Removing the last item clears the restaurant association.

### DELETE /api/cart

Clears all items and the restaurant association while retaining the active cart. Returns `204` with no body, including when already empty.

## 5. Orders

Amounts are integer rupees. The server sums live dish prices × quantities with no fees or taxes. Confirmation IDs and order IDs are UUIDs. Invalid UUID syntax returns `422 VALIDATION`. **Only placement creates an order.**

### POST /api/orders/preview

The body is optional and accepts only `budget`, for example `{"budget":900}`. The service rechecks the active cart, refreshes changed unit prices, advances the version if needed and expires previous pending confirmations. A successful preview returns `200`. The example assumes two portions after a first add and a quantity update.
```json
{ "confirmation_id": "c9f01234-5678-4abc-9def-0123456789ab",
  "order_fingerprint": "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
  "consent_url": "/orders/confirm/c9f01234-5678-4abc-9def-0123456789ab",
  "expires_at": "2026-12-21T10:31:00Z", "expires_in_seconds": 300,
  "restaurant": { "id": "R001", "name": "Chaat Hub 1" },
  "items": [ { "dish_id": "D0001", "name": "Mysore Masala Dosa", "quantity": 2, "unit_price": 343 } ],
  "total_amount": 686,
  "eta_minutes": 37, "eta_source": "city_centroid", "eta_is_estimated": true,
  "requires_second_confirmation": false, "cart_version": 2, "warnings": [] }
```
With no profile coordinates the order uses the profile city's deterministic centroid. `R001` travel is 27 minutes and `D0001` preparation is 10 minutes, giving **37 minutes** for one or more portions. For multiple dishes add the longest preparation time only. The response includes a relative `consent_url` for the planned web page.

The default lifetime is 300 seconds (`CONFIRMATION_TTL_SECONDS`). The fingerprint covers user, cart and version, restaurant, dish IDs, quantities, prices, total, profile diet, allergens, city, stored budget and resolved delivery address and coordinates. A temporary budget override is excluded. Empty carts, missing ETA inputs and dietary violations return 422. A closed restaurant returns 409.

### POST /api/orders/confirmations/{confirmation_id}/consent
This is the **only** operation that records consent. Each approval requires an authenticated request with the exact preview fingerprint (64 lowercase hex characters), integer total and integer step. The client echoes the total for verification. The server recomputes it independently. Neither preview nor consent creates an order. Planned chat and MCP calls cannot supply consent.
```json
{ "step": 1, "order_fingerprint": "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef", "total_amount": 686 }
```
The server locks the profile, active cart and owned confirmation, checks pending status and expiry against the PostgreSQL clock, and rechecks live state and availability. Successful step 1 for ₹686 returns `200`.
```json
{ "confirmation_id": "c9f01234-5678-4abc-9def-0123456789ab", "step": 1, "consented": true,
  "requires_second_confirmation": false, "ready_to_place": true }
```
| Preview total | Required requests | `ready_to_place` |
| --- | --- | --- |
| ₹1,999 | Step 1 | True after step 1 |
| ₹2,000 | Step 1 | True after step 1 |
| ₹2,001 | Step 1, then a separate step 2 | False after step 1, true after step 2 |

For **every** total above ₹2,000, obtain a second explicit approval and submit the same ID, fingerprint and total with `step=2`. Step 2 before step 1 or at a total ≤ ₹2,000 returns `422 VALIDATION`. Duplicate steps return `409 CONSENT_ALREADY_RECORDED`. An unknown or unowned confirmation, or a well-formed fingerprint or amount that disagrees with the preview, returns `409 CONFIRMATION_INVALID`. The lifetime, replay and freshness errors below also apply.

### POST /api/orders
```json
{ "confirmation_id": "c9f01234-5678-4abc-9def-0123456789ab" }
```
Only `confirmation_id` is accepted. Extra fields, including a consent boolean, return `422 VALIDATION`. The service checks the locked preview, live order, consent timestamps and delivery snapshot. It flushes the order, immutable line snapshots and initial event, then conditionally consumes the confirmation and clears the active cart in the same transaction. Failure rolls back all writes. Success returns `201`.
```json
{ "order": { "id": "3d1b6c9d-321d-43ed-a1ce-01a4ad904bad", "status": "PLACED", "restaurant_id": "R001", "total_amount": 686,
             "eta_minutes": 37, "eta_source": "city_centroid", "eta_is_estimated": true,
             "placed_at": "2026-12-21T10:27:30Z" } }
```
| HTTP 409 code | Cause |
| --- | --- |
| `CONFIRMATION_INVALID` | Unknown, unowned or inconsistent confirmation |
| `CONSENT_REQUIRED` / `SECOND_CONSENT_REQUIRED` | Missing first or required second approval |
| `CONFIRMATION_EXPIRED` | Lifetime elapsed, a newer preview superseded this one, or an effective cart mutation expired it |
| `CART_CHANGED` | A still-pending confirmation encounters a different cart, restaurant, version or empty cart |
| `CONFIRMATION_STALE` | Live fingerprint or total changed, e.g. price, profile or delivery drift |
| `RESTAURANT_CLOSED` | Restaurant no longer available in IST |
| `CONFIRMATION_REPLAYED` | Confirmation was already consumed |

For expiry, cart drift or stale details, obtain a fresh preview and repeat approvals. Live dietary and allergen checks also apply.

### GET /api/orders

Returns `200` with the caller's summaries ordered by placement time descending, then ID descending. The list can be empty.
```json
{ "orders": [ { "id": "3d1b6c9d-321d-43ed-a1ce-01a4ad904bad", "status": "PLACED", "restaurant_id": "R001", "total_amount": 686,
                "eta_minutes": 37, "eta_source": "city_centroid", "eta_is_estimated": true, "placed_at": "2026-12-21T10:27:30Z" } ] }
```

### GET /api/orders/{id}
Returns `200` with `order` and chronological `events`, sorted by occurrence time and event ID. Event notes, delivery information and item snapshots stay internal. Both detail and cancellation return `404 ORDER_NOT_FOUND` for unknown or other users' order IDs.

```json
{ "order": { "id": "3d1b6c9d-321d-43ed-a1ce-01a4ad904bad", "status": "PLACED", "restaurant_id": "R001", "total_amount": 686,
             "eta_minutes": 37, "eta_source": "city_centroid", "eta_is_estimated": true, "placed_at": "2026-12-21T10:27:30Z" },
  "events": [ { "from_status": null, "to_status": "PLACED", "occurred_at": "2026-12-21T10:27:30Z" } ] }
```

### POST /api/orders/{id}/cancel
The optional body accepts only `reason`, e.g. `{"reason":"Plans changed"}` (nullable string up to 255 characters, no NUL). From `PLACED` or `ACCEPTED`, cancellation appends an event and returns `200` with the same `order` wrapper as placement and `status="CANCELLED"`. Other states, including a repeat cancellation, return `409 INVALID_STATE_TRANSITION`. Cancellation leaves the current cart untouched.

The internal service supports `PLACED → ACCEPTED → PREPARING → OUT_FOR_DELIVERY → DELIVERED`. No public status-advance endpoint exists. Automatic progression is pending.

## 6. Chat streaming (planned for M6)

This future operation is excluded from the 20 implemented REST operations.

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
| `done` | `{"turn_id": "demo-turn", "tool_calls": 3, "outcome": "final_answer"}` | turn finished |

The connection ends after `done`. The frontend uses `cart_updated`/`order_updated`/`confirmation_created` to drive the live cart panel and render an explicit approval card/button that calls `POST /api/orders/confirmations/{confirmation_id}/consent`. **Chat messages (`POST /api/chat`) never directly create backend order consent, never record `first_consented_at` or `second_consented_at`, and never convert an arbitrary affirmative message or LLM output into a consent capability.**

## 7. Health

### GET /api/health

Public liveness check. Returns `200` with `{"status":"ok"}` without accessing PostgreSQL.

### GET /api/health/db

Public readiness check. A bounded `SELECT 1` returns `200` with `{"status":"ok"}` on success. Connectivity errors and timeouts return `503 DATABASE_UNAVAILABLE`.
