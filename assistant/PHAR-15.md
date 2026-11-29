# PHAR-15 Pharmacist Assistant

The assistant searches the package catalog and shows field-level provenance for product identity, clinical summaries, and published pack prices. Comparing packages requires matching active ingredients and strengths, dosage form, route, release characteristics, pack quantity and unit, and market. A savings figure also requires the same currency and dated pricing snapshot. Mass conversion is limited to equivalent units such as 0.5 g and 500 mg. Missing or ambiguous formulation details suppress lower-price results.

The Django admin **Substitution reviews** screen records a directional, package-specific decision. A reviewer with the applicable Django admin permissions must enter the evidence URL and an exact reference, then explicitly select **Approved**. The app records the signed-in reviewer and review date. It rechecks matching specifications and the saved product signatures before showing reviewer approval. Use current product-specific evidence from the applicable jurisdiction. The historical MoPH substitution list provides package specifications for this dataset. Formal substitution decisions are a separate review step.

## Prepared files

| File | Contents |
|---|---|
| `assistant/data/lebanon.json` | Marketed Lebanese packages with MoPH pack prices and product-level sources |
| `assistant/data/lebanon-enrichment.json` | Reviewed clinical label summaries and expected product identities used when rebuilding the Lebanese file |
| `assistant/data/dailymed.json` | US-market packages with product-specific DailyMed labels |
| `assistant/data/demo.json` | Fictional products, pack prices, and simulated quantities for the university demonstration |

The Lebanese dataset joins the public price workbook updated on 19 November 2026 with package specifications in the MoPH substitution publication and selected National Drugs Database records. It checks product code, registration, brand, strength, form when supplied, and package quantity. Amounts use the workbook's stated LBP prices rounded to two decimals. Price links and dates are displayed in the assistant. Different-market labels are marked with their jurisdiction. Prescription status follows the product market and remains unknown where the available evidence does not establish it.

[MoPH National Drugs Database](https://www.moph.gov.lb/en/Drugs/index/3/4848/lebanon-national-drugs-database) · [MoPH public price lists](https://moph.gov.lb/en/view/3101/drugs-public-price-list-) · [19 November 2026 marketed workbook](https://moph.gov.lb/userfiles/files/HealthCareSystem/Pharmaceuticals/DrugsPublicPriceList/11-11-2026/WebMarketed20261111-19-11-2026.xls) · [MoPH substitution list](https://moph.gov.lb/en/view/4841/lebanon-substitution-drug-list-) · [DailyMed](https://dailymed.nlm.nih.gov/dailymed/) · [Benta product leaflets](https://bpi.com.lb/products/) · [UK product information](https://www.medicines.org.uk/emc/)

## Read-only preview

From the repository root with the Django dependencies installed:

```powershell
python manage.py import_catalog assistant/data/lebanon.json assistant/data/dailymed.json assistant/data/demo.json --validate-only
```

This validates the files without opening a database connection. Omit `--validate-only` to check existing catalog keys and exact inventory barcode mappings against the configured database. The default mode is read-only, including on a database with the previous migration. The preview reports file SHA-256 hashes, create/update/unchanged counts, details coverage, matching package groups and the groups with a usable lower price. A complete sourced description has a product-specific label, description, uses, warnings and important side effects.

## Back up and apply after approval

Run these commands against the Docker Compose development stack. Choose a dated archive filename and store it where only authorized developers can access it.

```powershell
docker compose exec -T db sh -c 'pg_dump -Fc -U "$POSTGRES_USER" -d "$POSTGRES_DB" -f /tmp/pharmalink-before-phar15.dump'
docker compose exec -T db pg_restore --list /tmp/pharmalink-before-phar15.dump
docker compose cp db:/tmp/pharmalink-before-phar15.dump ./pharmalink-before-phar15.dump
Get-FileHash ./pharmalink-before-phar15.dump -Algorithm SHA256
```

Check each command succeeded. To verify restorability, restore a copy into a fresh scratch PostgreSQL database with `pg_restore --exit-on-error` and check the migration table and application row counts before proceeding.

```powershell
docker compose build web
docker compose run --rm --no-deps --entrypoint python web manage.py import_catalog assistant/data/lebanon.json assistant/data/dailymed.json assistant/data/demo.json
docker compose run --rm --no-deps --entrypoint python web manage.py migrate assistant
docker compose run --rm --no-deps --entrypoint python web manage.py import_catalog assistant/data/lebanon.json assistant/data/dailymed.json assistant/data/demo.json --apply
docker compose run --rm --no-deps --entrypoint python web manage.py import_catalog assistant/data/lebanon.json assistant/data/dailymed.json assistant/data/demo.json
docker compose up -d --no-deps web
```

Recheck the preview and database target before applying. The import is atomic, uses stable source keys and package identities, and updates import timestamps only for changed records. The new tables are additive and stock, price, sales, reservations and other operational records keep their existing IDs and values. Supplying a reviewed `inventory_barcode` links a sourced record to an existing exact stock SKU. Match the manufacturer, strength, formulation and pack against the physical barcode before linking. Seeded products with assumed identities are unsuitable for linking. Demo products can only carry simulated quantities. The approval workflow is independent of the product import.

## Refresh the catalog

Structured UTF-8 JSON arrays or CSV headers are accepted by `import_catalog`. CSV ingredient cells contain a JSON array of objects with `name`, `amount` and `unit`. Use stable keys across releases. Omit unknown values or use JSON null for optional nullable fields. Import rows are complete catalog snapshots for their keys, so include the fields and evidence that should remain on a refreshed row. An omitted row retains its previous dated snapshot. Pricing comparisons require matching snapshot URLs and dates.

For a new Lebanese snapshot, download the official marketed workbook and substitution document once. Save any product-specific registry pages locally. Install `xlrd` and `pypdf` in the preprocessing environment and run:

```powershell
python assistant/data/prepare_moph.py public-prices.xls substitution.pdf refreshed-catalog.json `
  --price-url 'https://moph.gov.lb/.../official-workbook.xls' `
  --price-date YYYY-MM-DD --verified-on YYYY-MM-DD `
  --registry registry.html 'https://www.moph.gov.lb/en/Drugs/view/4444' `
  --enrichment assistant/data/lebanon-enrichment.json
```

The preprocessing script works offline. Registry snapshots take priority over older specifications for the same code when supplied. Enrichment records require expected product attributes to match. Review parser skips, source terms, and changes before importing. Keep review decisions in Django admin with an evidence citation.

## Demonstrate the assistant

1. Log in as a pharmacy staff member and open **Pharmacist Assistant** from the dashboard. Search **Panadol Advance** and select the exact pack. Try the ingredients and warning prompts, then open the label link. Search **Norvasc** for a sourced US prescription example.
2. Search **Prostafine** and choose **Show me cheaper alternatives**. **Talusin** shows the price difference for the same documented 30-capsule package and the unverified substitution status. Sourced results without a verified barcode mapping explain why live availability is unknown.
3. Switch to **Synthetic demonstration** and select **Demo Asterol Standard**. The cheaper search shows two options. **Economy** is cheaper and simulated out of stock. **Value** is cheaper and has five simulated units. The in-pharmacy prompt shows the simulated sellable match.
4. Use **Compare the prices of these medicines**, then choose a second package. Try **Demo Asterol Larger Pack**, **Lower Strength**, **Capsule**, **Extended Release**, or **Other Currency** for a comparison the assistant cannot price on the same basis.
5. Try **Demo Lunavel Standard** for a package without alternatives, **Demo Asterol Incomplete** for unknown fields, and **Demo Bellavir Standard** for a fictional prescription package. The demo catalog and every demo product and comparison are labeled accordingly.

## Persistent comparisons

Migration `assistant.0003_persist_catalog_alternatives` adds directional package comparisons. It keeps the previous substitution decisions and enables a history of distinct new decisions. The relationship holds the matching specifications, source references and provenance. Its effective substitution status comes from the latest current review of that direction. Pharmacist searches read active stored comparisons. The server rechecks current product data and calculates savings using current stored pack prices. A changed specification or source snapshot suppresses a stale relationship until it is rebuilt.

Give designated reviewers the Django **Can add substitution review** and **Can view substitution review** permissions along with product and comparison viewing permissions. A decision records the signed-in reviewer, decision date, authoritative evidence URL and exact reference. Leave **Approved** clear to record a rejection. Record a new decision to supersede an earlier one. Give catalog administrators the corresponding catalog product and alternative change permissions. They can edit clinical and price fields, add supported relationships with evidence, and remove them from the assistant by clearing **Active**. Use a reviewed catalog refresh for structural fields and barcode mappings. A refresh preserves manually disabled rows.

Preview the proposed product updates and comparisons together:

```powershell
python manage.py build_alternatives --catalog assistant/data/comparison-refresh.json
```

The command groups records using the complete documented specifications and creates a directional record for each qualifying direction. It reports missing comparison fields, retained and stale records, demo counts and proposed sourced decisions. The dated Ministry workbook prices remain the comparison basis. This refresh adds the Talusin manufacturer label and records the explicit gastro-resistant release description for five packages that already carried it in their sourced form. The Lebanese registry did not establish a release type for APO-TAMSULOSIN CR, and the Canadian label was not applied to the Lebanese SKU. Other unestablished release types remain unknown.

Before deployment, take and restore-test a fresh full database backup using the earlier procedure. Confirm the development target and obtain approval for the previewed files. Apply the migration first and then run the previewed command with `--apply`. The optional catalog updates and relationship writes run in one transaction. Rerun the preview to check retained rows and zero new records.

```powershell
python manage.py migrate assistant
python manage.py build_alternatives --catalog assistant/data/comparison-refresh.json --apply
python manage.py build_alternatives --catalog assistant/data/comparison-refresh.json
```

For a fresh installation, run `build_alternatives` after the initial catalog import. For a scheduled source refresh, pass the newly reviewed dataset with `--catalog` and preview its changes. Existing unrelated rows remain in the catalog. Update the local backend image after deployment so the assistant uses the new tables. A future chatbot can consume the authenticated assistant endpoints and their structured evidence, exclusion reasons, price differences and review status.

## Gemini conversational lookup

Compose passes `GEMINI_API_KEY` and optional `GEMINI_MODEL` to the Django web service. The default model is gemini-3.1-flash-lite. Keep the key in the ignored `.env` file. Rebuild the local backend after changing dependencies or Compose settings. Set `SEED_DEMO_DATA=false` in the shell before restarting against the existing development database.

```powershell
$env:SEED_DEMO_DATA = 'false'
docker compose up -d --build --no-deps web
cd frontend
npm.cmd run dev
```

In the dashboard, open **Pharmacist Assistant** and type “Why is Talusin cheaper than Prostafine, and can I safely substitute it?” Follow with “What is its active ingredient?”, “Compare their prices”, “Is it available in my pharmacy?”, or “What evidence is missing?” The comparison keeps Prostafine as the price reference and Talusin as the topic of the follow-up. Selecting a different package resets that context. Guided buttons continue to use the catalog directly.
Django authenticates requests and resolves product names locally. Google receives a list of allowed response intents and a small set of public catalog metadata. The typed question, conversation history, credentials, patient details and pharmacy stock stay outside the Gemini request. Gemini can select a response order and framing. Django validates those choices and renders the factual text, cards, source links, stock quantities and review status from the same data as the guided catalog. The UI marks model-assisted and catalog-only responses separately. The catalog response is available if the key is missing, the provider call fails, or the model returns an invalid plan. Submitted medical advice questions receive an insufficient-evidence response. Synthetic catalog requests use the catalog fallback.

## ADOL comparison preview

```powershell
python manage.py build_alternatives --provenance-only --catalog assistant/data/adol-source-refresh.json --evidence assistant/data/adol-comparison-evidence.json
```

The preview inspects 456 packages and proposes 28 new directional relationships. Twelve come from product-specific regulator listings and sixteen from documented specifications across different countable pack sizes. Three existing packages receive exact product-record URLs and verification dates. The provenance guard rejects changes to existing prices, formulations or other catalog fields. Add `--apply` only after approval and with a verified backup. The command requires no new migration.

The listing evidence gives ADOL 500 mg six local package candidates for pharmacist review. The source bundle records the named entries and identifies the historical Dolopan pack discrepancy. Those candidates have published pack prices and supporting links. Unknown release and unconfirmed formulation equivalence for the local packs prevent a savings calculation or substitution approval. For fully documented sourced products in different packs, Django compares the price per counted unit when the currency, pricing source and publication date agree. Those relationships also require review.
