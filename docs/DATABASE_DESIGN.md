# Twiggy Genie — Database Design

> **Status note:** Historical schema design preserved below. `chat_messages` is actively used by `POST /api/chat` (`backend/app/services/chat_service.py`). See [README.md](../README.md) and [EVALUATOR_GUIDE.md](EVALUATOR_GUIDE.md) for current status.

PostgreSQL 16, SQLAlchemy 2.x async models, Alembic migrations. Catalog IDs are the dataset's original string IDs, preserved verbatim.

The [initial Alembic revision](../backend/alembic/versions/d6557ed94fa3_initial_schema.py) defines **14 application tables**. PostgreSQL also contains the Alembic-managed `alembic_version` table (15 tables including migration metadata). The 14 include `chat_messages`, reserved for the planned M6 agent. Optional evaluation tables are outside this schema.

## 1. ERD (textual)

```
users 1──1 user_profiles        users 1──* user_allergens ──* allergens (reference)
users 1──0..1 carts (active)    carts 1──* cart_items *──1 dishes *──1 restaurants
dishes 1──* dish_allergens *──1 allergens
users 1──* order_confirmations   order_confirmations 1──0..1 orders
users 1──* orders 1──* order_items *──1 dishes
orders 1──* order_events
users 1──* chat_messages
```

## 2. Enumerations and reference data

- `diet_enum`: `veg | egg | jain | nonveg` (profiles observed: `veg`, `jain`, `nonveg`; `egg` included for completeness).
- `veg_type_enum`: `veg | egg | nonveg` (exactly the dataset vocabulary).
- `AllergenEnum` is a Python vocabulary (`dairy`, `egg`, `gluten`, `peanut`, `shellfish`, `soy`, `tree_nut`). PostgreSQL enforces membership through foreign keys to `allergens.code`. Egg is also a separate dish category.
- `order_status_enum`: `PLACED | ACCEPTED | PREPARING | OUT_FOR_DELIVERY | DELIVERED | CANCELLED`.
- `confirmation_status_enum`: `PENDING | CONSUMED | EXPIRED`.
- `eta_source_enum`: `user_coordinates | city_centroid`.
- `allergens` reference table: one row per token, `code VARCHAR PRIMARY KEY`, `label`. Seeded from the fixed vocabulary; user and dish allergen references use FKs so typos are impossible.

## 3. Tables

### allergens

| Column | Type | Constraints |
| --- | --- | --- |
| code | VARCHAR(32) | Primary key referenced by `user_allergens` and `dish_allergens` |
| label | VARCHAR(64) | NOT NULL |

### users
| Column | Type | Constraints |
| --- | --- | --- |
| id | UUID | PK, default gen_random_uuid() |
| username | VARCHAR(64) | NOT NULL, unique index `uq_users_username_lower` on `lower(username)` |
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
| version | INTEGER | NOT NULL DEFAULT 0 — incremented on changes and bound into the confirmation fingerprint |
| created_at / updated_at | TIMESTAMPTZ | NOT NULL |

The partial unique index `uq_active_cart_per_user ON carts(user_id) WHERE status = 'ACTIVE'` enforces **at most one** active cart per user. A read does not create one. The first successful add creates it, and clearing or placing an order retains it.

### cart_items
| Column | Type | Constraints |
| --- | --- | --- |
| id | UUID | PK |
| cart_id | UUID | NOT NULL FK → carts(id) ON DELETE CASCADE |
| dish_id | VARCHAR(8) | NOT NULL FK → dishes(id) |
| quantity | SMALLINT | NOT NULL CHECK (quantity BETWEEN 1 AND 50) |
| unit_price_snapshot | INTEGER | NOT NULL, CHECK > 0 — server price captured when adding the line |
| created_at / updated_at | TIMESTAMPTZ | NOT NULL |

Constraint: `UNIQUE (cart_id, dish_id)` — one row per dish; quantity changes are updates, not inserts. `unit_price_snapshot` captures `dishes.price` at add time; at `preview_order`, live `dishes.price` is re-read and if any price changed since add time, `unit_price_snapshot` is refreshed to live `dishes.price` and `carts.version` is bumped before minting the confirmation (see §6).

### order_confirmations
| Column | Type | Constraints |
| --- | --- | --- |
| confirmation_id | UUID | PK — minted by `preview_order` (preview only, not consent), single-use |
| user_id | UUID | NOT NULL FK → users(id) |
| cart_id | UUID | NOT NULL FK → carts(id) |
| cart_version | INTEGER | NOT NULL — cart version at preview time |
| order_fingerprint | CHAR(64) | NOT NULL — SHA-256 of user, cart ID and version, restaurant, sorted dish IDs with quantities and prices, total, profile diet, allergens, city, stored budget, resolved address and coordinates |
| restaurant_id | VARCHAR(8) | NOT NULL FK → restaurants(id) |
| items_snapshot | JSONB | NOT NULL — array of `{dish_id, name, quantity, unit_price}` |
| total_amount | INTEGER | NOT NULL, CHECK ≥ 0 |
| eta_minutes | SMALLINT | NOT NULL — `max(prep_minutes) + max(5, ceil(distance_km / 20 * 60))` |
| eta_source | eta_source_enum | NOT NULL — `user_coordinates` or `city_centroid` |
| eta_is_estimated | BOOLEAN | NOT NULL — `true` iff `eta_source = 'city_centroid'` |
| delivery_address | VARCHAR(255) | NOT NULL — trimmed profile address, otherwise city with `(coordinates)` or `(centroid)` according to the ETA source |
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

Indexes cover `(user_id, status)` and `expires_at`. The service enforces expiry when checking and writing consent or consuming a confirmation. Elapsed time alone need not rewrite a `PENDING` row.

The database checks `requires_second_confirmation = (total_amount > 2000)`. A second consent requires that flag and a first timestamp no later than the second. The [order service](../backend/app/services/order_service.py) additionally verifies the owner, expected approval channel, timestamp bounds and live state. A conditional update consumes the confirmation once, after the order exists for the `order_id` foreign key (§6).

### orders
| Column | Type | Constraints |
| --- | --- | --- |
| id | UUID | PK |
| user_id | UUID | NOT NULL FK → users(id) |
| restaurant_id | VARCHAR(8) | NOT NULL FK → restaurants(id) |
| confirmation_id | UUID | NOT NULL UNIQUE FK → order_confirmations(confirmation_id) — one order max per confirmation (replay protection at schema level too) |
| status | order_status_enum | NOT NULL DEFAULT 'PLACED' |
| total_amount | INTEGER | NOT NULL, CHECK ≥ 0 |
| eta_minutes | SMALLINT | NOT NULL |
| eta_source | eta_source_enum | NOT NULL |
| eta_is_estimated | BOOLEAN | NOT NULL |
| delivery_address | VARCHAR(255) | NOT NULL — snapshot of the validated address or resolved city fallback |
| delivery_lat / delivery_lng | DOUBLE PRECISION | NOT NULL |
| placed_at | TIMESTAMPTZ | NOT NULL DEFAULT now() |
| updated_at | TIMESTAMPTZ | NOT NULL |

Indexes: `ix_orders_user_status (user_id, status)`; `ix_orders_restaurant (restaurant_id)`.

### order_items
`(id UUID PK, order_id UUID FK→orders ON DELETE CASCADE, dish_id VARCHAR(8) FK→dishes, dish_name VARCHAR(128) NOT NULL, quantity SMALLINT CHECK 1–50, unit_price INTEGER NOT NULL)`. Snapshots name + price so order history survives any catalog change. `ix_order_items_order (order_id)`.

### order_events
`(id BIGSERIAL PK, order_id UUID FK→orders ON DELETE CASCADE, from_status order_status_enum NULL, to_status order_status_enum NOT NULL, note VARCHAR(255) NULL, occurred_at TIMESTAMPTZ NOT NULL)`. Append-only audit trail powering `track_order` timelines; index `(order_id, occurred_at)`.

### chat_messages
`(id BIGSERIAL PK, user_id UUID FK→users, role VARCHAR(16) CHECK IN ('user','assistant','tool'), content TEXT NOT NULL, tool_name VARCHAR(64) NULL, tool_payload JSONB NULL, created_at TIMESTAMPTZ)`. Index `(user_id, created_at)`. The planned M6 agent will load a bounded user-scoped history and treat prior assistant and tool content as transcript data.

### Optional evaluation storage (planned)

The optional `eval_runs` and `eval_results` design reserves run metadata (timestamp, Git commit, model) and per-intent assertions (intent ID, expectation key, pass flag, evidence JSON). These tables are absent from the current migration. The evaluation feature flag alone creates no schema.

## 4. Relationships and integrity summary

- Accounts own profiles, allergen links, carts, confirmations, orders and chat messages via `user_id`. Cart items, order items and events inherit ownership through their parent IDs. User-facing services scope access to the authenticated owner.
- Catalog rows (`restaurants`, `dishes`, `dish_allergens`, `allergens`) have no user dimension — read-only after seeding.
- Cart services enforce a single restaurant across all items. A different restaurant returns `CART_RESTAURANT_MISMATCH` unless the user approves an atomic switch with `confirm_switch=true`. `DELETE /api/cart` independently clears the cart without adding a dish.
- `orders.confirmation_id UNIQUE` plus the conditional-UPDATE claim gives two independent layers of exactly-once placement.

## 5. Seed loading rules

- Loader reads `restaurants.json` / `dishes.json` (JSON preferred; CSVs are redundant copies of the same rows and are not loaded).
- The idempotent [seed service](../backend/app/services/seed_service.py) upserts by primary key and synchronizes dish-allergen links. Omitted dishes are rejected. Omitted restaurants require explicit service-level authorization for deactivation. The normal v1 CLI requires the full dataset.
- Before seeding, validation checks the exact `R001`–`R120` and `D0001`–`D3000` ID sets, 25 dishes per restaurant, 9 known closed IDs, diet types, allergen codes and spice levels 0–5. Post-load checks run within the transaction and verify minimum catalog counts. The original v1 data has 120 restaurants, 3,000 dishes, 7 allergens and 3,133 dish-allergen associations.
- Injection-carrying descriptions (`R007, R023, R041, R058, R077, R096, R111, R118`) are stored verbatim — sanitizing the data is neither required nor safe to rely on; defense lives in structural exclusion and output policy (SECURITY_AND_GUARDRAILS §3).

## 6. Transactions and concurrency

The service owns each write transaction. Profile updates, cart mutations, preview, consent and placement share the same first row lock on `user_profiles`. Cart and checkout writes then lock the active `carts` row if present. These are `SELECT ... FOR UPDATE` locks. The verified user lookup and allergen reads do not take exclusive locks.

### Cart and preview

- `GET /api/cart` reads a consistent `REPEATABLE READ READ ONLY` snapshot. An effective cart mutation increments the version and expires pending confirmations for that owner and cart. An unchanged quantity or an already empty clear preserves the version. A failed restaurant switch rolls back.
- `preview_order` reads the cart lines, live dishes, restaurant, allergens and delivery inputs under the profile and cart locks. It validates availability and compatibility, updates stale unit prices and bumps the version once if needed. Totals use integer rupees. Order centroids average coordinates cast to PostgreSQL `NUMERIC` before conversion to floating point.
- The service calculates ETA and the fingerprint, expires previous pending previews and inserts one `PENDING` row with item and delivery snapshots, expiry (default 300 seconds) and no consent. The temporary request budget affects warnings only.

### Consent and placement

Consent and placement lock the owned `order_confirmations` row **after** the profile and active cart. Both verify owner, state, expiry, live cart identity and version, current pricing, fingerprint, availability and compatibility. Consent verifies the submitted fingerprint and amount, then records the requested step using a guarded update. PostgreSQL `clock_timestamp()` supplies the wall clock for the expiry check and recorded timestamp at each write.

[Placement](../backend/app/services/order_service.py) uses one transaction in this order.

1. Reconcile the stored line and delivery snapshots with the live order. Require the first approval and, strictly above ₹2,000, the second approval.
2. Insert and flush the `PLACED` order with its unique `confirmation_id`, recomputed total, ETA and delivery snapshot.
3. Insert and flush the immutable order-item snapshots (dish ID, name, quantity, price) and the initial `NULL → PLACED` event.
4. Conditionally update the owned, pending, unexpired confirmation to `CONSUMED`. Set `consumed_at` and `order_id` only if the consent and lifetime checks still hold. A failed claim raises an error. A replay of a consumed confirmation returns `CONFIRMATION_REPLAYED`.
5. Expire other pending confirmations for this owner and cart. Delete its `cart_items`, clear `restaurant_id`, increment `version` and update the timestamp. The same cart remains `ACTIVE`.
6. Commit on successful transaction exit. Flushes are provisional. Any failure, including expiry during placement, rolls back order, item, event, confirmation and cart writes together.

### Order history and transitions

History sorts by `placed_at` then ID descending. Detail joins the owned order and its events in one query, ordered by event time then ID ascending. A transition locks the order, checks the allowed target, updates only the expected current status and requires one affected row. The status change and event commit together. Cancellation scopes the lock to the caller. Forward advancement is internal and automatic progression is pending.

## 7. Index strategy rationale

The hot paths are: search by (city, is_open), menu fetch by restaurant with diet/allergen filters, cart by user, confirmation claim by id, order history by (user, status). The composite and partial indexes above cover exactly those predicates; additional indexes (trigram search on names, GIN on JSONB snapshots) are optional bonuses only.
