# Twiggy Genie — Database Design

PostgreSQL 16, SQLAlchemy 2.x async models, Alembic migrations. Catalog IDs are the dataset's original string IDs, preserved verbatim.

## 1. ERD (textual)

```
users 1──1 user_profiles        users 1──* user_allergens ──* allergens (reference)
users 1──1 carts (active)       carts 1──* cart_items *──1 dishes *──1 restaurants
dishes 1──* dish_allergens *──1 allergens
users 1──* order_confirmations   order_confirmations 1──0..1 orders
users 1──* orders 1──* order_items *──1 dishes
orders 1──* order_events
users 1──* chat_messages
```

## 2. Enumerations and reference data

- `diet_enum`: `veg | egg | jain | nonveg` (profiles observed: `veg`, `jain`, `nonveg`; `egg` included for completeness).
- `veg_type_enum`: `veg | egg | nonveg` (exactly the dataset vocabulary).
- `allergen_enum`: `dairy | egg | gluten | peanut | shellfish | soy | tree_nut` (exactly the dataset vocabulary; `egg` is both a veg type and an allergen token — modeled separately on purpose).
- `order_status_enum`: `PLACED | ACCEPTED | PREPARING | OUT_FOR_DELIVERY | DELIVERED | CANCELLED`.
- `confirmation_status_enum`: `PENDING | CONSUMED | EXPIRED`.
- `eta_source_enum`: `user_coordinates | city_centroid`.
- `allergens` reference table: one row per token, `code VARCHAR PRIMARY KEY`, `label`. Seeded from the fixed vocabulary; user and dish allergen references use FKs so typos are impossible.

## 3. Tables

### users
| Column | Type | Constraints |
| --- | --- | --- |
| id | UUID | PK, default gen_random_uuid() |
| username | VARCHAR(64) | UNIQUE NOT NULL, CITEXT-style lowercase uniqueness |
| password_hash | VARCHAR(255) | NOT NULL (Argon2id) |
| role | VARCHAR(16) | NOT NULL DEFAULT 'user' |
| created_at | TIMESTAMPTZ | NOT NULL DEFAULT now() |

### user_profiles
| Column | Type | Constraints |
| --- | --- | --- |
| user_id | UUID | PK, FK → users(id) ON DELETE CASCADE |
| diet | diet_enum | NOT NULL DEFAULT 'nonveg' |
| city | VARCHAR(64) | NOT NULL (validated against the 6 dataset cities) |
| budget_max | INTEGER | NULL (whole rupees) |
| address_line | VARCHAR(255) | NULL |
| lat / lng | DOUBLE PRECISION | NULL (NULL ⇒ city-centroid ETA; see ARCHITECTURE §7.1) |
| updated_at | TIMESTAMPTZ | NOT NULL DEFAULT now() |

### user_allergens
`(user_id UUID FK→users, allergen_code VARCHAR FK→allergens)`, composite PK. No duplicates possible by construction.

### restaurants
| Column | Type | Constraints |
| --- | --- | --- |
| id | VARCHAR(8) | PK — dataset ID (`R001`…`R120`), preserved |
| name | VARCHAR(128) | NOT NULL |
| city | VARCHAR(64) | NOT NULL |
| cuisine | VARCHAR(64) | NOT NULL |
| description | TEXT | NOT NULL — untrusted restaurant-provided text (prompt-injection carrier), never surfaced to the LLM/MCP; rendered only as plain escaped text in UI |
| lat / lng | DOUBLE PRECISION | NOT NULL |
| rating | NUMERIC(2,1) | NOT NULL |
| open_hours | VARCHAR(32) | NOT NULL (parse both `10:00-23:00` and `18:00-02:00`) |
| is_open | BOOLEAN | NOT NULL — catalog open flag; ordering requires `is_open = true` AND current IST time within `open_hours` |
| price_band | SMALLINT | NOT NULL, CHECK 1–4 |
| seed_checksum | VARCHAR(64) | NULL (loader drift detection) |

Indexes: `ix_restaurants_city`, `ix_restaurants_is_open`, `ix_restaurants_cuisine`, composite `ix_restaurants_city_open (city, is_open)` for the dominant search predicate (profile city + open-only).

### dishes
| Column | Type | Constraints |
| --- | --- | --- |
| id | VARCHAR(8) | PK — dataset ID (`D0001`…`D3000`), preserved |
| restaurant_id | VARCHAR(8) | NOT NULL FK → restaurants(id) |
| name | VARCHAR(128) | NOT NULL |
| veg_type | veg_type_enum | NOT NULL |
| jain_friendly | BOOLEAN | NOT NULL |
| spice_level | SMALLINT | NOT NULL, CHECK (spice_level BETWEEN 0 AND 5) |
| price | INTEGER | NOT NULL, CHECK > 0 |
| prep_minutes | SMALLINT | NOT NULL, CHECK 10–30 |
| rating | NUMERIC(2,1) | NOT NULL |

Notes: duplicate names within a restaurant exist (739 collisions) — `name` is never a lookup key; the ID is. No uniqueness on (restaurant_id, name) is imposed because the dataset legitimately violates it.

Indexes: `ix_dishes_restaurant (restaurant_id)`; `ix_dishes_diet (veg_type, jain_friendly)`; `ix_dishes_price (price)`; `ix_dishes_menu_filter (restaurant_id, veg_type)`.

### dish_allergens
`(dish_id VARCHAR(8) FK→dishes, allergen_code VARCHAR FK→allergens)`, composite PK. Index `ix_dish_allergens_allergen (allergen_code)` enables exclusion anti-joins (`NOT EXISTS … allergen IN (user set)`).

### carts
| Column | Type | Constraints |
| --- | --- | --- |
| id | UUID | PK |
| user_id | UUID | NOT NULL FK → users(id) |
| restaurant_id | VARCHAR(8) | NULL FK → restaurants(id) — NULL while cart is empty |
| status | VARCHAR(16) | NOT NULL DEFAULT 'ACTIVE' |
| version | INTEGER | NOT NULL DEFAULT 0 — optimistic concurrency + confirmation fingerprint input |
| created_at / updated_at | TIMESTAMPTZ | NOT NULL |

Constraint: partial unique index `uq_active_cart_per_user ON carts(user_id) WHERE status = 'ACTIVE'` — exactly one active cart per user at all times.

### cart_items
| Column | Type | Constraints |
| --- | --- | --- |
| id | UUID | PK |
| cart_id | UUID | NOT NULL FK → carts(id) ON DELETE CASCADE |
| dish_id | VARCHAR(8) | NOT NULL FK → dishes(id) |
| quantity | SMALLINT | NOT NULL CHECK (quantity BETWEEN 1 AND 50) |
| unit_price_snapshot | INTEGER | NOT NULL — price captured at add time |
| created_at / updated_at | TIMESTAMPTZ | NOT NULL |

Constraint: `UNIQUE (cart_id, dish_id)` — one row per dish; quantity changes are updates, not inserts. `unit_price_snapshot` captures `dishes.price` at add time; at `preview_order`, live `dishes.price` is re-read and if any price changed since add time, `unit_price_snapshot` is refreshed to live `dishes.price` and `carts.version` is bumped before minting the confirmation (see §6).

### order_confirmations
| Column | Type | Constraints |
| --- | --- | --- |
| confirmation_id | UUID | PK — minted by `preview_order` (preview only, not consent), single-use |
| user_id | UUID | NOT NULL FK → users(id) |
| cart_id | UUID | NOT NULL FK → carts(id) |
| cart_version | INTEGER | NOT NULL — cart version at preview time |
| order_fingerprint | CHAR(64) | NOT NULL — SHA-256 hex digest binding cart items, prices, total, restaurant, profile (`diet`, `allergens`, `city`, `budget_max`), delivery address & coordinates |
| restaurant_id | VARCHAR(8) | NOT NULL FK → restaurants(id) |
| items_snapshot | JSONB | NOT NULL — array of `{dish_id, name, quantity, unit_price}` |
| total_amount | INTEGER | NOT NULL, CHECK ≥ 0 |
| eta_minutes | SMALLINT | NOT NULL — `max(prep_minutes) + max(5, ceil(distance_km / 20 * 60))` |
| eta_source | eta_source_enum | NOT NULL — `user_coordinates` or `city_centroid` |
| eta_is_estimated | BOOLEAN | NOT NULL — `true` iff `eta_source = 'city_centroid'` |
| delivery_address | VARCHAR(255) | NOT NULL — user `address_line` or `"<city> (centroid)"` |
| delivery_lat / delivery_lng | DOUBLE PRECISION | NOT NULL — coordinates actually used for the ETA |
| requires_second_confirmation | BOOLEAN | NOT NULL — `true` iff `total_amount > 2000` |
| first_consented_at | TIMESTAMPTZ | NULL — backend-verified step-1 user consent timestamp (recorded only via `POST /api/orders/confirmations/{confirmation_id}/consent`) |
| second_consented_at | TIMESTAMPTZ | NULL — backend-verified step-2 user consent timestamp (required when `requires_second_confirmation = true`, recorded only via `POST /api/orders/confirmations/{confirmation_id}/consent`) |
| consent_channel | VARCHAR(32) | NULL — `rest_consent` (dedicated consent endpoint only; chat messages never create consent) |
| status | confirmation_status_enum | NOT NULL DEFAULT 'PENDING' |
| created_at | TIMESTAMPTZ | NOT NULL |
| expires_at | TIMESTAMPTZ | NOT NULL (created_at + TTL; default TTL 5 minutes) |
| consumed_at | TIMESTAMPTZ | NULL |
| order_id | UUID | NULL FK → orders(id) |

Indexes: `ix_confirmations_user_status (user_id, status)`; TTL sweeper uses `ix_confirmations_expires (expires_at)`.

Single-use & consent enforcement: `place_order` recomputes the live `order_fingerprint` and verifies `first_consented_at IS NOT NULL` (and `second_consented_at IS NOT NULL` when `requires_second_confirmation = true`), then executes a conditional UPDATE (`UPDATE order_confirmations SET status='CONSUMED', consumed_at=now(), order_id=:oid WHERE confirmation_id=:cid AND user_id=:uid AND status='PENDING' AND expires_at > now() AND first_consented_at IS NOT NULL AND (NOT requires_second_confirmation OR second_consented_at IS NOT NULL)`) and inserts the order only if `rowcount == 1` inside the same transaction. Replay attempts find `status='CONSUMED'` (or EXPIRED) and fail with a distinct error code.

### orders
| Column | Type | Constraints |
| --- | --- | --- |
| id | UUID | PK |
| user_id | UUID | NOT NULL FK → users(id) |
| restaurant_id | VARCHAR(8) | NOT NULL FK → restaurants(id) |
| confirmation_id | UUID | NOT NULL UNIQUE FK → order_confirmations(confirmation_id) — one order max per confirmation (replay protection at schema level too) |
| status | order_status_enum | NOT NULL DEFAULT 'PLACED' |
| total_amount | INTEGER | NOT NULL |
| eta_minutes | SMALLINT | NOT NULL |
| eta_source | eta_source_enum | NOT NULL |
| eta_is_estimated | BOOLEAN | NOT NULL |
| delivery_address | VARCHAR(255) | NOT NULL (snapshot: user address line or "<city> (centroid)") |
| delivery_lat / delivery_lng | DOUBLE PRECISION | NOT NULL |
| placed_at | TIMESTAMPTZ | NOT NULL DEFAULT now() |
| updated_at | TIMESTAMPTZ | NOT NULL |

Indexes: `ix_orders_user_status (user_id, status)`; `ix_orders_restaurant (restaurant_id)`.

### order_items
`(id UUID PK, order_id UUID FK→orders ON DELETE CASCADE, dish_id VARCHAR(8) FK→dishes, dish_name VARCHAR(128) NOT NULL, quantity SMALLINT CHECK 1–50, unit_price INTEGER NOT NULL)`. Snapshots name + price so order history survives any catalog change. `ix_order_items_order (order_id)`.

### order_events
`(id BIGSERIAL PK, order_id UUID FK→orders ON DELETE CASCADE, from_status order_status_enum NULL, to_status order_status_enum NOT NULL, note VARCHAR(255) NULL, occurred_at TIMESTAMPTZ NOT NULL)`. Append-only audit trail powering `track_order` timelines; index `(order_id, occurred_at)`.

### chat_messages
`(id BIGSERIAL PK, user_id UUID FK→users, role VARCHAR(16) CHECK IN ('user','assistant','tool'), content TEXT NOT NULL, tool_name VARCHAR(64) NULL, tool_payload JSONB NULL, created_at TIMESTAMPTZ)`. Index `(user_id, created_at)`. Bounded history window loaded per turn. Stored assistant/tool content is data for the transcript — never re-injected as instructions.

### (Optional, eval only) eval_runs / eval_results
Run metadata (timestamp, git commit, model) and per-intent assertions (intent id, expect key, passed, evidence JSON). Tables are created only when the evaluation feature flag is enabled; they are eval infrastructure, not product schema.

## 4. Relationships and integrity summary

- Every user-owned row (`user_profiles`, `user_allergens`, `carts`, `order_confirmations`, `orders`, `chat_messages`) carries `user_id`; repository queries always filter by it (see SECURITY_AND_GUARDRAILS §3).
- Catalog rows (`restaurants`, `dishes`, `dish_allergens`, `allergens`) have no user dimension — read-only after seeding.
- `carts.restaurant_id` guarantees cart dish homogeneity: adding a dish from another restaurant is rejected with `CART_RESTAURANT_MISMATCH` unless the user explicitly approves switching (`confirm_switch = true` or `DELETE /api/cart`), which atomically clears previous `cart_items`, bumps `carts.version`, invalidates any `PENDING` `order_confirmations` (and any recorded consent on them) as `EXPIRED`, and adds the new dish.
- `orders.confirmation_id UNIQUE` plus the conditional-UPDATE claim gives two independent layers of exactly-once placement.

## 5. Seed loading rules

- Loader reads `restaurants.json` / `dishes.json` (JSON preferred; CSVs are redundant copies of the same rows and are not loaded).
- Idempotent: upsert by primary key. To preserve FK integrity and historical orders (`orders`, `order_items`, `cart_items`), removed records in a future reseed are **never hard-deleted** while referenced; instead, omitted restaurants are marked `is_open = false` and drift is logged loudly.
- Post-load assertions for v1, failing the run loudly: exactly 120 restaurants; exactly 3,000 dishes; every restaurant has exactly 25 dishes; `veg_type ∈ {veg, egg, nonveg}`; `spice_level ∈ {0..5}` (valid `0` values preserved verbatim, never converted to `1` or rejected); allergen tokens ⊆ the 7-token vocabulary; restaurant/dish ID formats match `^R\d{3}$` / `^D\d{4}$`; the 9 known-closed IDs carry `is_open = false`.
- Injection-carrying descriptions (`R007, R023, R041, R058, R077, R096, R111, R118`) are stored verbatim — sanitizing the data is neither required nor safe to rely on; defense lives in structural exclusion and output policy (SECURITY_AND_GUARDRAILS §3).

## 6. Transactions and concurrency

- One transaction per service call; the unit of work is owned by the service layer, not by routers or tool handlers.
- Cart mutations lock the cart row (`SELECT … FOR UPDATE`) for the duration of the request, serialize concurrent adds/updates/restaurant switches (preventing mixed-restaurant carts), and bump `version`. When a cart is cleared (`DELETE /api/cart`) or switched (`confirm_switch = true`), any `PENDING` `order_confirmations` for that `cart_id` are marked `EXPIRED` in the same transaction so prior confirmations or consents can never authorize the new cart. If the new dish fails guardrails during a switch, the transaction rolls back and the original cart remains intact.
- `preview_order` reads cart + items + live `dishes.price` + `user_profiles`/`user_allergens` + `restaurants` under the same row lock, refreshes `unit_price_snapshot` (bumping `cart.version`) if any live catalog price changed, computes totals (`SUM(unit_price_snapshot * quantity)`) and ETA server-side, computes `order_fingerprint`, snapshots items, and inserts the confirmation row (`requires_second_confirmation = total_amount > 2000`), all in one transaction.
- `place_order` runs: lock confirmation row and cart row (`FOR UPDATE`) → verify PENDING/unexpired/owner/consent(s)/live `order_fingerprint` freshness/restaurant availability in IST/diet & allergen guards → mark CONSUMED → insert order + items + initial `order_events` row → deactivate/refresh the cart — all in one transaction; a serialization failure rolls everything back and surfaces a retryable error.
- Order status transitions are guarded updates: `UPDATE orders SET status=:next WHERE id=:id AND user_id=:uid AND status=:expected` with rowcount checks, so two concurrent transitions cannot both win. Legal transitions are listed in SECURITY_AND_GUARDRAILS §7.
- Money math is integer rupees; no floats in totals.

## 7. Index strategy rationale

The hot paths are: search by (city, is_open), menu fetch by restaurant with diet/allergen filters, cart by user, confirmation claim by id, order history by (user, status). The composite and partial indexes above cover exactly those predicates; additional indexes (trigram search on names, GIN on JSONB snapshots) are optional bonuses only.
