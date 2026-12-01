# Pharmacist Assistant

The React assistant sends `substitution_scope: true`. Gemini selects a validated catalog view for candidate discovery, stock, price, evidence or approval. Django resolves exact packages, executes read-only queries under the authenticated pharmacy, and renders the facts. Provider failures use local catalog logic. Conversation claims preserve the reference package and displayed candidate order and are signed for the account, role, pharmacy and catalog mode.

`GET /api/assistant/catalog/<key>/?action=substitutions` returns saved evidence and eligible documented matches. Discovery requires the same normalized ingredient forms and strengths, market, dosage form, route and release characteristics. It also checks pack units and quantities. Different countable pack sizes use a separate unit-price basis. A current negative review or an existing inactive directional relationship suppresses rediscovery. Only a current authorized approval can produce a pharmacist-approved label.

Catalog availability is calculated at read time from the linked SKU's batches and active reservations for the requester's pharmacy. For a verified link, zero sellable quantity is distinct from the unknown status of an unlinked comparator. An administrator can enter a pharmacy-specific non-carriage determination with evidence in Django admin. A conflicting stock or reservation record takes precedence. Inventory batches do not currently record last-modified timestamps.

## Catalog evidence and SKU maintenance

Use product-specific regulator or manufacturer evidence to complete comparison fields. Keep source URLs and verification dates, and retain the exact registration identifier and the fields confirmed by each document in the review material. Leave missing release or formulation evidence blank. Historical regulator-listed leads have a separate label and cannot be promoted by discovery.

To add a sourced SKU link, confirm the exact product, strength, dosage form, release, pack and barcode against the package and the inventory record. Use the verified barcode in the existing import dataset. `python manage.py import_catalog reviewed.json` previews the update. The importer checks the barcode against existing SKUs and rejects duplicate links and changes to an existing linked identity. An authorized operator can apply a reviewed preview with `--apply`. Keep uncertain mappings unlinked and do not change stock through the catalog importer.

Published pack prices, comparable per-piece prices and local POS inventory-unit prices have different bases. Keep them distinct. Only report published savings when the existing price rules establish a common currency and publication snapshot.

## December 2026 sourced enrichment

Preview the reviewed label patches and the MoPH comparison groups together:

```sh
python manage.py build_alternatives --sourced-only \
  --catalog-patches assistant/data/lebanon-reviewed-label-patches.json \
  --evidence-groups assistant/data/lebanon-reviewed-comparison-groups.json
```

Use `--apply` after verifying a local backup and reviewing the preview. The command matches labels against exact catalog identities and refuses to replace a previously populated field. Group records identify the PDF page and exact MoPH codes. Each generated directional edge retains those references. The 2015 MoPH list is historical evidence of co-listing. These edges cannot establish current approval, clinical interchangeability or comparable savings.

The APO-TAMSULOSIN CR label is a Canadian Apotex monograph hosted by the Lebanese distributor. The Lebanese technical committee decision dated 13 June 2013 identifies the local Apotex 0.4 mg 30-tablet registration. The Canadian jurisdiction remains explicit in the catalog.

The local inspection found demonstration SKUs only. Before proposing a sourced inventory link, capture the physical package barcode and check it against a manufacturer, supplier or authoritative exact-pack record. A reviewer should record the MoPH package code, strength, form, pack quantity and identifier evidence before submitting the reviewed import. A shared ingredient, a similar name or a generated demo barcode is insufficient even for a proposed match.

## Inventory-first lookup

The assistant opens on medicines with confirmed stocked comparison candidates. It calculates this view from sellable quantities at the requesting pharmacy and validated directional relationships or documented matches. Typing a search in this view searches the whole selected catalog, including the requested product when it is unlinked. The documented, all-catalog, and linked inventory views stay available. Fictional and sourced products use separate modes.

For ambiguous names, chat returns exact package choices. Fuzzy name matching suggests possibilities for confirmation. Signed conversation state holds the possible package keys so replying with a strength can resolve that same medicine without picking an arbitrary default.

In Django Admin, use **Inventory alternative candidates** to inspect pharmacy-scoped SKU relationships, live sellable stock, POS prices and review status. **Catalog comparison research** is the separate global evidence list. Pharmacy-scoped users can only see their own candidate rows.

`python manage.py sync_inventory_candidates` previews eligible SKU relationships. Use `--apply` after reviewing the output. The sync only accepts an existing current comparison, an exact candidate package-to-SKU link and an existing stock record at that pharmacy. It never changes stock or review records. Run it again after adding reviewed comparison evidence, a verified SKU link or a new pharmacy that carries an already supported SKU. Repeated runs preserve existing rows.

The scoped assistant queries these inventory relationships by default. Catalog-only research remains available as a separate query. A relationship stops appearing in chat if its evidence is withdrawn, rejected or no longer describes the exact SKU. Requested inventory SKUs can be resolved when they have an exact catalog identity. Existing standalone SKUs without a verified package identity need source evidence before they can participate.

## Gemini retrieval loop

The React chat opts into `grounded_tools` in the substitution scope. Gemini can call the allowlisted product search, package inspection, candidate retrieval and package comparison functions. Django validates the operation and arguments, scopes stock by the authenticated pharmacy and returns a bounded factual receipt. Gemini can request another read or select receipts that answer the turn. Django renders the selected facts, so model-authored stock, price or clinical claims cannot enter the response.

The loop allows at most five model calls, a time budget and two validation errors. It returns machine-readable errors to Gemini to repair tool selections. Traces expose the tool, validation status and receipt number without logging arguments, tool data or secrets. A provider failure may return completed reads with an incomplete-lookup label, or use the existing local catalog fallback. Legacy API clients retain their current request contract.

## Local deployment and smoke test

Apply the Django migrations, then run `python manage.py sync_inventory_candidates` to preview the inventory relationships. Apply the reviewed preview using `python manage.py sync_inventory_candidates --apply`. The sync reuses existing package links and stock records. The migrations do not seed stock or clinical reviews.

For an isolated development database with **Demo Pharmacy Beirut**, preview `python manage.py seed_substitution_demo` and apply it with `--apply` to create the fictional Demo ADOL example. Run the inventory candidate sync afterward. The wider fictional product families require their existing linked demo inventory.

With a local Gemini key configured on the Django service, sign in to Demo Pharmacy Beirut and select **Synthetic demonstration**. Ask “Is Demo ADOL available right now, and what documented alternative could I pull from our shelves?” Then ask “What evidence supports that option?” The expected candidate is Demo Alternative A. Its initial demo fixture contains five sellable packs at USD 1.00 each. The assistant reads the current values at request time.

## One-command demo setup

`python manage.py setup_assistant_demo` imports the reviewed catalog (`demo.json`, `lebanon.json`, `dailymed.json`), creates the Demo ADOL scenario, builds the documented comparisons, gives the synthetic demo families fictional SKUs with stock at Demo Pharmacy Beirut and Demo Pharmacy Achrafieh (different stock at each, so answers differ per pharmacy), and syncs the inventory candidates. It keeps existing records and is safe to run again. Sourced products are never linked to inventory by this command. Docker runs it after `seed_data` when `SEED_DEMO_DATA=true`.

## Local planner (when Gemini can't plan)

When Gemini has no key, is rate limited, fails, or returns an invalid plan, `local_planner.py` chooses the same read-only tools (`find_alternatives`, `inspect_product`, `compare_packages`) and runs them through the same `Retrieval` validator, so stock, prices and evidence still come only from Django. It resolves medicines by exact name, brand word (asks which package when a brand has several) and close spelling (and says how it read the typo). It understands follow-ups such as "which one is cheaper?", "is the second one approved?" or "what about the 250 mg one?" from the signed conversation, keeps out-of-scope, unknown-medicine and wrong-catalog answers distinct, and never presents a fallback as a Gemini answer. Every answer starts with one plain sentence; the detailed summary follows.
