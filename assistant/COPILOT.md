# Pharmacy copilot

The authenticated chat endpoint calls Gemini before local intent routing. The provider receives the current message with identifier redaction and bounded context. Messages with explicit personal identifiers or secrets are handled locally. Gemini can return conversational text or choose a typed read-only operation. Django validates the plan and renders database facts. The existing catalog resolver handles package matching and clinical evidence. A provider failure leaves the local catalog and operational routes available.

Backend logs on `assistant.provider` contain a random trace ID plus provider attempt, result and fallback reason. Chat responses carry the same trace ID and a reason code. Logs exclude message text, provider payloads, exception details and credentials.

## Read-only operations

| Tool | Available views | Scope |
| --- | --- | --- |
| Catalog | Product or brand details, strength selection, ingredient search, saved comparison evidence, prices and pharmacy availability | Pharmacy staff and catalog mode |
| Inventory | Medicine, batch and unit counts, active and released reservations, sellable quantities, lowest stock and reorder thresholds | Signed-in pharmacy |
| Rankings | Selling price, sellable quantity, sourced catalog pack price, dated POS sales volume, revenue, and gross profit | Pharmacy staff for prices and stock. Owners for acquisition cost and sales metrics. |
| Expiry | Expired stock totals and batches, upcoming expiry windows | Signed-in pharmacy |
| Forecasts | Earliest run-out forecasts based on existing forecast rules | Signed-in pharmacy |
| Sales | POS receipts, units, net totals, discounts, product ranking, gross profit and estimated-cost flag | Pharmacy owner |
| Reordering | Supplier directory and purchase-order counts by status | Pharmacy owner |
| Insurance | Aggregate Daman claim counts and amounts by status | Pharmacy owner |

Tool results use scoped ORM queries. The model cannot select a table, column, relation, pharmacy identifier or database credential. Sales date ranges are limited to 366 days, expiry horizons to 90 days, and operational lists to 10 rows. The catalog overview provides paginated results. Sellable inventory excludes expired stock and subtracts active reservations once per medicine. Claims exclude patient names, Daman numbers and individual claim identifiers. Sales use the same historical unit-cost expression as the weekly report.

The provider receives conversational cues, approved business vocabulary or public catalog metadata. Model output cannot supply catalog evidence, prices, quantities, claims or substitution status. A fuzzy brand match prompts the pharmacist to confirm the package. Comparison eligibility and savings follow the existing PHAR-15 rules.

The active conversation is a PostgreSQL snapshot with a UUID, owner, pharmacy, role, version and ordered display history. The React panel stays mounted during navigation. On refresh, the signed-in tab requests the latest snapshot, including the selected package, cards, pending choices and signed context. Browser history restores the current dashboard page. Starting a new conversation makes a separate empty snapshot.

Snapshots retain up to 80 messages and 600 KB. Conversation reads and writes expire after 30 days of inactivity. The command `python manage.py prune_copilot_conversations` previews expired rows. Add `--apply` only when running retention cleanup. Version checks protect against stale writes from another tab. Chat text uses identifier redaction. The authenticated tab stores JWTs in session storage for refresh and clears them on logout. Transcripts stay in PostgreSQL.

The signed context binds package choices and references to the user, pharmacy, role and catalog. It expires after 30 minutes and can be renewed from an authorized snapshot. Gemini receives at most three redacted recent user questions alongside bounded package context. Exact inventory links, catalog facts and substitution evidence are verified locally.

## External medicine reference

The ingredient reference registry contains a reviewed NHS adult paracetamol reference. It is shown separately from catalog product facts, local inventory and substitution evidence. Other ingredients require reviewed entries. The copilot does not write external reference content into catalog records.

## Ranking semantics

Inventory rankings use the existing inventory SKU and USD selling price per POS unit. The default scope includes every SKU with a batch in the signed-in pharmacy. An explicit in-stock filter requires positive sellable quantity after expiry and reservations. Catalog rankings group published prices by currency, pack size, and pack unit. Sales rankings use recorded POS receipts in the requested period. Per-medicine net revenue allocates receipt discounts by line subtotal. Gross profit omits medicines with missing historical unit costs.

Gemini selects a typed ranking view. Django checks explicit metric and direction cues against the plan, applies bounded filters, and runs the authorized query. If the views disagree, Django reports its correction and executes the supported view. A price request cannot be answered using a reorder alert.

## Local development

From the repository root, use `docker compose up -d --build` with the existing ignored `.env`. Keep `SEED_DEMO_DATA=false` for an existing database. The backend startup applies `assistant.0004_conversation`, which creates the conversation table and its scope index. For a backend run outside Compose, apply it with `python manage.py migrate`. In `frontend`, run `npm.cmd run dev` and open Pharmacist Assistant from the dashboard.
