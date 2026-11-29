# Pharmacy copilot

The authenticated chat endpoint resolves conversation context, public catalog terms, and pharmacy operations in Django. Gemini handles short social replies and validated intent selection. When local routing cannot determine the operation, Gemini can request up to three distinct tools using typed tool and view names. Django rejects the entire plan if any call fails validation. A provider error leaves the local catalog and operational routes available.

## Read-only operations

| Tool | Available views | Scope |
| --- | --- | --- |
| Catalog | Product or brand details, strength selection, ingredient search, saved comparison evidence, prices and pharmacy availability | Pharmacy staff and catalog mode |
| Inventory | Medicine, batch and unit counts, active and released reservations, sellable quantities, lowest stock and reorder thresholds | Signed-in pharmacy |
| Expiry | Expired stock totals and batches, upcoming expiry windows | Signed-in pharmacy |
| Forecasts | Earliest run-out forecasts based on existing forecast rules | Signed-in pharmacy |
| Sales | POS receipts, units, net totals, discounts, product ranking, gross profit and estimated-cost flag | Pharmacy owner |
| Reordering | Supplier directory and purchase-order counts by status | Pharmacy owner |
| Insurance | Aggregate Daman claim counts and amounts by status | Pharmacy owner |

Tool results use scoped ORM queries. The model cannot select a table, column, relation, pharmacy identifier or database credential. Sales date ranges are limited to 366 days, expiry horizons to 90 days, and operational lists to 10 rows. The catalog overview provides paginated results. Sellable inventory excludes expired stock and subtracts active reservations once per medicine. Claims exclude patient names, Daman numbers and individual claim identifiers. Sales use the same historical unit-cost expression as the weekly report.

The provider receives conversational cues, approved business vocabulary or public catalog metadata. Model output cannot supply catalog evidence, prices, quantities, claims or substitution status. A fuzzy brand match prompts the pharmacist to confirm the package. Comparison eligibility and savings follow the existing PHAR-15 rules.

Conversation state travels in a signed token that expires after 30 minutes and is bound to the user, pharmacy, role and catalog. It contains a bounded set of package IDs, pending selections, or a short recap. The frontend clears state when the pharmacist starts a new conversation. Each tool rechecks the current request's authorization.

## Local development

From the repository root, use `docker compose up -d --build` with the existing ignored `.env`. Keep `SEED_DEMO_DATA=false` for an existing database. In `frontend`, run `npm.cmd run dev`. Open Pharmacist Assistant from the dashboard. The operational tools and tests need no new database migration.
