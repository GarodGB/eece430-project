# PharmaLink

PharmaLink is an EECE430 software engineering project for pharmacy operations. It includes pharmacy-scoped inventory, point of sale, medicine reservations, receipts, sales reports, stock prediction, reorder history, network Medicine Finder, Daman claim tracking, and a Gemini-assisted medicine comparison workspace. Django and Django REST Framework provide the API, PostgreSQL stores application data, and React/Vite provides the interface.

## Run locally on Windows

Install Docker Desktop with Docker Compose v2, and Node.js 22.13 or newer in the Node 22 series with npm. Git is needed only if cloning. Docker supplies Python and PostgreSQL 17.

Clone from [GitHub](https://github.com/GarodGB/eece430-project) or extract the submission ZIP. Open PowerShell at the project root, where `docker-compose.yml` is located.

```powershell
Copy-Item .env.example .env
notepad .env
docker compose up -d --build
docker compose logs --tail 80 web
```

In `.env`, replace both password placeholders with your own local values. Keep the default database name and user (`pharmalink`) for the standard Compose health check. On a **fresh local demo database**, leave `SEED_DEMO_DATA=true`. Startup applies migrations, initializes fictional demo users and records, and prepares the assistant catalog and its inventory candidates. After setup, set `SEED_DEMO_DATA=false` to disable demo setup on later starts. Use that setting before starting against an existing operational database.

In a second PowerShell window at the project root:

```powershell
Set-Location frontend
npm ci
npm run dev
```

Open **http://localhost:5173**. Django serves the API on **http://127.0.0.1:8000** and PostgreSQL is exposed locally on **127.0.0.1:5433**. Use `demo_owner_01` or `demo_pharmacist_01` and the `DEMO_USER_PASSWORD` you chose. Owners can receive purchase orders and access owner-only reports and insurance views.

Stop Vite with Ctrl+C and run `docker compose stop` from the root. Restart with `docker compose up -d` and `npm run dev` from the frontend folder. Compose preserves its named database volume when stopped.

## Demonstration

- **Reservations:** reserve an in-stock medicine, then choose **Buy** to sell its held quantity and open a receipt. **Release** frees a hold without selling it. A purchased reservation retains its receipt in history.
- **POS and reporting:** cash and card record the payment type. Card selection does not process a card charge. Daman records the claim and the customer portion. Reservation purchases use the same pricing, prescription and stock rules as POS, and feed reports and stock prediction.
- **Stock prediction and reordering:** use an owner account. Receive a sent order with an expiry date at least 15 calendar days after the current Beirut date. The earliest allowed date appears on the form.
- **Medicine Finder:** searches shared network stock. A pharmacy owner can configure whether their stock is shared.
- **Assistant:** select **Synthetic demonstration** and ask “Is Demo ADOL available right now, and what documented alternative could I pull from our shelves?” The setup command also prepares fictional linked families. Their stock and comparison evidence are for demonstration. Sourced catalog references and recorded pharmacist reviews are separate.

## Database and Gemini

`docker compose up` applies migrations before Django starts. On an existing developer database, use a reviewed backup before applying migrations. The local assistant setup command is `docker compose exec web python manage.py setup_assistant_demo`, intended for demo databases. To rebuild relationships from already linked SKUs, preview `docker compose exec web python manage.py sync_inventory_candidates` and use `--apply` after reviewing the result. See [assistant/README.md](assistant/README.md).

To enable live Gemini tool calls, set your own `GEMINI_API_KEY` in the ignored root `.env`, then recreate the web container with `docker compose up -d web`. The provider requires network access and available quota. Without a key, the assistant can use its local lookup path. Inventory, POS, reservations, prediction, reorder, and reports run independently of Gemini.

## Troubleshooting and checks

- Start Docker Desktop before running Compose. Use `docker compose ps` and `docker compose logs --tail 80 web` to inspect startup.
- If PostgreSQL authentication fails, make sure the credentials match the named database volume. Editing `.env` does not change a password stored in an initialized database. Preserve existing volumes.
- If port 8000, 5433, or 5173 is occupied, stop the service using it or use a separate environment with adjusted ports and API proxy settings.
- For missing migrations, run `docker compose exec web python manage.py migrate`. If demo logins are missing, verify the initial setup flag and demo password in the web service environment.
- For frontend dependency errors, rerun `npm ci` inside `frontend`. For Gemini errors, check the key, model, network and provider quota.
- Backend tests run against a separate PostgreSQL test database with `docker compose exec web python manage.py test`. Run `node --test tests/*.test.mjs`, `npm run lint`, and `npm run build` from `frontend`.

## Live Deployed Demo

- [PharmaLink hosted website](https://pharmalink-course-demo.onrender.com/)
- [Django Admin](https://pharmalink-course-demo.onrender.com/admin/) requires an authorized account.

The hosted demo follows the release on the deployment branch. The local setup above runs the version included with this submission.

## Hosted deployment

The repository's [Render blueprint](render.yaml) targets `demo-deployment`. [Dockerfile.render](Dockerfile.render) builds frontend assets and runs Django with Gunicorn and WhiteNoise on one Render web service. The hosted database is Neon PostgreSQL. Startup applies migrations, then runs the deployment bootstrap. The hosted environment uses runtime secrets and HTTPS. See [deploy/README.md](deploy/README.md) for the existing deployment configuration.
