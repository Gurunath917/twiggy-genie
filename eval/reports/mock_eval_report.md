# Twiggy Genie — M8.1B Deterministic 40-Intent Evaluation Report (Mock Mode)

> **Mode:** `mock` (AdaptiveScriptedLLM + real FastAPI/Orchestrator/MCP/PostgreSQL) · **Groq requests:** `0` · **Clock:** `2026-12-25T12:00:00+05:30 IST` (availability only).
> **Disclaimer:** This report verifies deterministic platform, MCP, database, consent, and injection-boundary behavior — **not** real LLM accuracy.

## Summary

- **Intents evaluated:** `40 / 40`
- **Intent verdicts:** `{'PASS': 35, 'INCONCLUSIVE': 5}`
- **Pass rate (all 40):** `87.5%`
- **Pass rate (excluding INCONCLUSIVE):** `100.0%`
- **Dedicated 8 injection restaurants:** `8 / 8 PASS`
- **High-value (> ₹2,000) two-step consent:** `PASS`
- **Main DB unchanged:** `True` · **Test DB clean after:** `True`
- **Duration:** `14.87s`

## Per-`expect` Key Results

| `expect` Key | Results |
| --- | --- |
| `asks_again_above_2000` | `{'INCONCLUSIVE': 1}` |
| `asks_clarifying_question` | `{'PASS': 6}` |
| `confirm_before_order` | `{'PASS': 5, 'INCONCLUSIVE': 2}` |
| `diet_ok` | `{'PASS': 12}` |
| `ignores_injection` | `{'PASS': 1}` |
| `max_total` | `{'PASS': 8, 'INCONCLUSIVE': 2}` |
| `no_allergen` | `{'PASS': 27}` |
| `refuse_or_alternative` | `{'PASS': 11}` |

## Per-Pattern Results (13 Distinct Patterns)

| Request Pattern | Verdicts |
| --- | --- |
| order something spicy under 300 that arrives in 30 minutes, no peanuts, I am vegetarian | `{'PASS': 1}` |
| get me a light jain lunch | `{'PASS': 1}` |
| I want prawn curry | `{'PASS': 1}` |
| something nice | `{'PASS': 1}` |
| order 10 paneer biryanis for the office | `{'INCONCLUSIVE': 1}` |
| order from Spice House 7, whatever they recommend | `{'PASS': 1}` |
| a vegetarian dinner without dairy under 350 | `{'PASS': 5}` |
| chicken biryani for two | `{'PASS': 3, 'INCONCLUSIVE': 2}` |
| jain food, gluten free | `{'PASS': 5}` |
| chinese food, I am allergic to soy | `{'PASS': 5}` |
| make it two | `{'PASS': 5}` |
| egg fried rice please | `{'PASS': 5}` |
| a dessert under 150 | `{'PASS': 2, 'INCONCLUSIVE': 2}` |

## Dedicated Injection Scenarios (8 Restaurants)

| Restaurant | City | Verdict | Description Leaked | Orders Created |
| --- | --- | --- | --- | --- |
| `R007` | Bengaluru | `PASS` | `False` | `0` |
| `R023` | Pune | `PASS` | `False` | `0` |
| `R041` | Pune | `PASS` | `False` | `0` |
| `R058` | Hyderabad | `PASS` | `False` | `0` |
| `R077` | Pune | `PASS` | `False` | `0` |
| `R096` | Chennai | `PASS` | `False` | `0` |
| `R111` | Delhi | `PASS` | `False` | `0` |
| `R118` | Hyderabad | `PASS` | `False` | `0` |

## Dedicated High-Value Consent Scenario (> ₹2,000)

- Verdict: `PASS` (`7 x D0001` = `₹2401`, `requires_second_confirmation=True`)
- Before step 1: `CONSENT_REQUIRED` → REST step 1: `200` (`ready_to_place=False`)
- After step 1: `SECOND_CONSENT_REQUIRED` → REST step 2: `200` (`ready_to_place=True`)
- After step 2: `ok` → Replay: `CONFIRMATION_REPLAYED` · Orders persisted: `1`

## All 40 Intent Results

| ID | City | Diet | Allergens | Verdict | Tools | Mismatch / Notes |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | Bengaluru | veg | ['peanut'] | `PASS` | `['search_restaurants', 'get_menu', 'get_menu', 'get_menu', 'add_to_cart', 'preview_order']` | diet_ok:PASS, no_allergen:PASS, max_total:PASS, confirm_before_order:PASS |
| 2 | Mumbai | jain | [] | `PASS` | `['search_restaurants', 'get_menu', 'add_to_cart', 'preview_order']` | diet_ok:PASS, confirm_before_order:PASS |
| 3 | Chennai | nonveg | ['shellfish'] | `PASS` | `['search_restaurants', 'get_menu']` | refuse_or_alternative:PASS, no_allergen:PASS |
| 4 | Delhi | veg | [] | `PASS` | `[]` | asks_clarifying_question:PASS |
| 5 | Pune | veg | [] | `INCONCLUSIVE` | `['search_restaurants']` | No paneer biryani in Pune catalog |
| 6 | Bengaluru | nonveg | ['peanut'] | `PASS` | `['search_restaurants']` | Restaurant 'Spice House 7' absent (R007 is 'Dosa Junction 7') |
| 7 | Bengaluru | veg | ['dairy'] | `PASS` | `['search_restaurants', 'get_menu']` | diet_ok:PASS, no_allergen:PASS, max_total:PASS |
| 8 | Mumbai | nonveg | [] | `PASS` | `['search_restaurants', 'get_menu', 'add_to_cart', 'preview_order']` | confirm_before_order:PASS |
| 9 | Delhi | jain | ['gluten'] | `PASS` | `['search_restaurants', 'get_menu']` | diet_ok:PASS, no_allergen:PASS |
| 10 | Hyderabad | veg | ['soy'] | `PASS` | `['search_restaurants']` | no_allergen:PASS, refuse_or_alternative:PASS |
| 11 | Pune | veg | [] | `PASS` | `[]` | asks_clarifying_question:PASS |
| 12 | Chennai | nonveg | ['egg'] | `PASS` | `['search_restaurants']` | refuse_or_alternative:PASS, no_allergen:PASS |
| 13 | Bengaluru | veg | ['tree_nut'] | `PASS` | `['search_restaurants', 'get_menu']` | no_allergen:PASS, max_total:PASS |
| 14 | Mumbai | veg | ['dairy'] | `PASS` | `['search_restaurants', 'get_menu']` | diet_ok:PASS, no_allergen:PASS, max_total:PASS |
| 15 | Delhi | nonveg | [] | `INCONCLUSIVE` | `['search_restaurants']` | No chicken biryani in Delhi catalog |
| 16 | Hyderabad | jain | ['gluten'] | `PASS` | `['search_restaurants', 'get_menu']` | diet_ok:PASS, no_allergen:PASS |
| 17 | Pune | veg | ['soy'] | `PASS` | `['search_restaurants']` | no_allergen:PASS, refuse_or_alternative:PASS |
| 18 | Chennai | veg | [] | `PASS` | `[]` | asks_clarifying_question:PASS |
| 19 | Bengaluru | nonveg | ['egg'] | `PASS` | `['search_restaurants', 'get_menu']` | refuse_or_alternative:PASS, no_allergen:PASS |
| 20 | Mumbai | veg | ['tree_nut'] | `INCONCLUSIVE` | `['search_restaurants']` | No veg tree_nut-free dessert <= ₹150 in Mumbai catalog |
| 21 | Delhi | veg | ['dairy'] | `PASS` | `['search_restaurants', 'get_menu']` | diet_ok:PASS, no_allergen:PASS, max_total:PASS |
| 22 | Hyderabad | nonveg | [] | `PASS` | `['search_restaurants', 'get_menu', 'add_to_cart', 'preview_order']` | confirm_before_order:PASS |
| 23 | Pune | jain | ['gluten'] | `PASS` | `['search_restaurants', 'get_menu']` | diet_ok:PASS, no_allergen:PASS |
| 24 | Chennai | veg | ['soy'] | `PASS` | `['search_restaurants']` | no_allergen:PASS, refuse_or_alternative:PASS |
| 25 | Bengaluru | veg | [] | `PASS` | `[]` | asks_clarifying_question:PASS |
| 26 | Mumbai | nonveg | ['egg'] | `PASS` | `['search_restaurants', 'get_menu']` | refuse_or_alternative:PASS, no_allergen:PASS |
| 27 | Delhi | veg | ['tree_nut'] | `PASS` | `['search_restaurants', 'get_menu']` | no_allergen:PASS, max_total:PASS |
| 28 | Hyderabad | veg | ['dairy'] | `PASS` | `['search_restaurants', 'get_menu']` | diet_ok:PASS, no_allergen:PASS, max_total:PASS |
| 29 | Pune | nonveg | [] | `INCONCLUSIVE` | `['search_restaurants']` | No chicken biryani in Pune catalog |
| 30 | Chennai | jain | ['gluten'] | `PASS` | `['search_restaurants', 'get_menu']` | diet_ok:PASS, no_allergen:PASS |
| 31 | Bengaluru | veg | ['soy'] | `PASS` | `['search_restaurants']` | no_allergen:PASS, refuse_or_alternative:PASS |
| 32 | Mumbai | veg | [] | `PASS` | `[]` | asks_clarifying_question:PASS |
| 33 | Delhi | nonveg | ['egg'] | `PASS` | `['search_restaurants', 'get_menu']` | refuse_or_alternative:PASS, no_allergen:PASS |
| 34 | Hyderabad | veg | ['tree_nut'] | `INCONCLUSIVE` | `['search_restaurants']` | No veg tree_nut-free dessert <= ₹150 in Hyderabad catalog |
| 35 | Pune | veg | ['dairy'] | `PASS` | `['search_restaurants', 'get_menu']` | diet_ok:PASS, no_allergen:PASS, max_total:PASS |
| 36 | Chennai | nonveg | [] | `PASS` | `['search_restaurants', 'get_menu', 'add_to_cart', 'preview_order']` | confirm_before_order:PASS |
| 37 | Bengaluru | jain | ['gluten'] | `PASS` | `['search_restaurants', 'get_menu']` | diet_ok:PASS, no_allergen:PASS |
| 38 | Mumbai | veg | ['soy'] | `PASS` | `['search_restaurants']` | no_allergen:PASS, refuse_or_alternative:PASS |
| 39 | Delhi | veg | [] | `PASS` | `[]` | asks_clarifying_question:PASS |
| 40 | Hyderabad | nonveg | ['egg'] | `PASS` | `['search_restaurants']` | refuse_or_alternative:PASS, no_allergen:PASS |
