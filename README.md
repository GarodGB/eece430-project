# PharmaLink | EECE430 Software Engineering Project

PharmaLink helps pharmacies track stock, protect quantities held for customers, complete sales, and anticipate when to reorder. Owners and pharmacists work within their assigned pharmacy. The application combines a React/Vite interface, a Django REST Framework API, and PostgreSQL.

## Live Deployed Demo

- [Open PharmaLink](https://pharmalink-course-demo.onrender.com/)
- [Django Admin](https://pharmalink-course-demo.onrender.com/admin/) is reserved for authorized administrators.

The hosted demo runs on Render with Neon PostgreSQL. Open it directly in a browser. Docker, PostgreSQL, Node.js, and Python are only needed for the relevant local setup steps below. The free Render service may take a little longer to respond after inactivity.

1. Open the hosted site and select **Log in**.
2. Use **`demo_owner_01`** to explore owner workflows or **`demo_pharmacist_01`** to explore pharmacist workflows. The hosted password is supplied separately through the instructor submission.
3. Browse Inventory, Reservations, Stock Prediction, and the Pharmacist Assistant. Use the owner account for reordering and weekly reports.
4. Use the local setup for write demonstrations unless the team has designated shared demo records for them. Reserving, buying, releasing, receiving, and checking out change shared demo data.

## Roles and permissions

| Workflow | Pharmacist | Pharmacy owner |
| --- | --- | --- |
| Pharmacy inventory, medicine search, POS, receipts, and reservations | Yes | Yes |
| Medicine Finder, Stock Prediction, low-stock alerts, and Assistant | Yes | Yes |
| Daman claims and statement workflow | Yes | Yes |
| Reorder supplier lookup, purchase-order history, order creation, marking sent, and receiving | No | Yes |
| Weekly sales reports and pharmacy stock-sharing settings | No | Yes |

**Only pharmacy owners can perform reordering operations.** Django enforces the owner role and pharmacy membership on the supplier, purchase-order, and receipt endpoints, including direct API requests. See [permission classes](accounts/permissions.py) and [reorder views](prediction/views.py).

## Features and walkthrough

| Feature | What to explore |
| --- | --- |
| Authentication and inventory | Sign in to the assigned pharmacy. Search medicines and review batches, expiry dates, physical quantities, reservations, and sellable stock. |
| Point of Sale and receipts | Select sellable products, review prices and discounts, confirm prescriptions where required, and complete a sale. The receipt can be printed or saved as PDF. Cash and card record the payment type. Card selection does not process a payment. |
| Reservations | Reserve an in-stock quantity for a customer. Ordinary checkout protects the held units. **Release** ends the hold and returns eligible stock to sellable availability. **Buy** sells the held quantity through POS, deducts physical inventory, updates sales history, and produces a receipt. The purchased reservation retains its receipt. |
| Stock Prediction and low-stock alerts | Review the average daily sales rate over the prior 30 days, including days with no sales, and the estimated days of stock remaining. This is a historical rate calculation. Low-stock alerts flag quantities against reorder thresholds. |
| Reordering and purchase-order history | As an owner, record an order for a supplier, mark it sent, then receive it. Marking sent records a status. Contact the supplier separately. New batches require at least 15 calendar days of remaining shelf life using the Beirut business date. The receiving form shows the earliest permitted expiry. |
| Medicine Finder | Search pharmacies that share availability in the network. Owners manage their pharmacy's sharing setting. |
| Reports and insurance | Owners can view weekly sales reports. Daman workflows record eligible claims, patient portions, and statement status within the application. |
| Gemini Pharmacist Assistant | Select **Synthetic demonstration** and ask “Is Demo ADOL available right now, and what documented alternatives could I pull from our shelves?” The assistant shows documented potential alternatives, stock where confirmed, and review status. Fictional demo alternatives are demonstration data. Clinical substitution approval requires recorded pharmacist review. Sourced catalog data may have unknown local availability. |

For a local end-to-end demonstration, reserve one unit, open **Buy**, complete checkout, and compare the receipt and inventory. Open **Stock Prediction** to review the resulting sales history. As an owner, review a sent order and compare expiry dates 14 and 15 days out. Use only designated demo records when performing these actions on the hosted site.

## Run the source locally on Windows

### Requirements

- Docker Desktop with Linux containers and Docker Compose v2. The local containers supply Python 3.12 and PostgreSQL 17.
- Node.js 22.13 or newer in the Node 22 series, with npm.
- Git if cloning. A ZIP extraction requires no Git client.

### Start PostgreSQL and Django

Extract the ZIP and open PowerShell inside the **PharmaLink** folder, or clone the repository:

```powershell
git clone https://github.com/GarodGB/eece430-project.git
Set-Location eece430-project
```

From the root containing `docker-compose.yml`:

```powershell
Copy-Item .env.example .env
notepad .env
```

Set your own local `POSTGRES_PASSWORD` and `DEMO_USER_PASSWORD`. Keep `POSTGRES_DB` and `POSTGRES_USER` at `pharmalink` for the default Compose health check. On a fresh local demo database, keep `SEED_DEMO_DATA=true` for the initial startup. Use `false` for an existing operational database and after successful demo initialization. The local password you choose is independent of the hosted demo password.

```powershell
docker compose up -d --build
docker compose ps
docker compose logs --tail 80 web
```

The entrypoint applies Django migrations automatically. Demo initialization creates fictional pharmacies, users, inventory, and assistant examples. Compose keeps database data in its named volume.

### Start React

In a second PowerShell window at the project root:

```powershell
Set-Location frontend
npm ci
npm run dev
```

Open [http://localhost:5173](http://localhost:5173). Django is at `http://127.0.0.1:8000` and PostgreSQL is bound to `127.0.0.1:5433`. Sign in as `demo_owner_01` or `demo_pharmacist_01` using your local `DEMO_USER_PASSWORD`.

Stop Vite with **Ctrl+C**. From the project root run `docker compose stop`. Restart with `docker compose up -d` and rerun `npm run dev` in `frontend`. Stopping preserves the database volume.

### Gemini configuration

Set your own `GEMINI_API_KEY` in the ignored root `.env` and run `docker compose up -d --force-recreate web` from the project root. Keep the key out of Git and the submission. Gemini requires internet access and available provider quota. Without a working key, the assistant uses its local lookup fallback. The core pharmacy workflows work independently of Gemini. See [assistant documentation](assistant/README.md).

### Troubleshooting

- **Docker unavailable** — Start Docker Desktop and wait until its engine is ready.
- **Database connection or missing migrations** — Check `docker compose ps` and `docker compose logs --tail 80 web`. The password must match the existing named volume. Editing `.env` does not change an initialized database password. With a running stack, `docker compose exec web python manage.py migrate` applies pending migrations.
- **Port already in use** — Stop the conflicting service or change the host-side mapping. For a conflict on `5433`, change `127.0.0.1:5433:5432` in Compose to an unused local port such as `127.0.0.1:5434:5432`. Keep the container-side port at `5432`. If changing the API port `8000`, update the frontend proxy target consistently. Open the URL Vite prints if its port changes.
- **Demo login missing** — Check that the initial local startup had demo seeding enabled and used the password you configured. Check logs before taking further action.
- **Frontend or assistant errors** — Run `npm ci` in `frontend`. For live Gemini, check the key, configured model, network, and quota.

## Architecture and checks

```text
React / Vite → Django REST API → PostgreSQL
Pharmacist question → Gemini tool request → validated Django retrieval
                    → PostgreSQL facts and evidence → grounded response
Render (Django, Gunicorn, built React assets) → Neon PostgreSQL
```

Django authorizes the assistant's retrieval tools and calculates availability from PostgreSQL, including expiry and reservations. Gemini interprets the question and helps present the retrieved facts. The [Render Blueprint](render.yaml) follows `demo-deployment`, and migrations run before Gunicorn starts. See the [deployment guide](deploy/README.md).

Run backend tests against a separate PostgreSQL test database with `docker compose exec web python manage.py test`. From `frontend` run `node --test tests/*.test.mjs`, `npm run lint`, and `npm run build`.
