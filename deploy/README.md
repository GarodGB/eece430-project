# Free course demo deployment

The React build and Django API/admin run together on one Render Free Docker web service. PostgreSQL lives in Neon Free. Local `docker compose` and Vite startup remain unchanged.

## Render configuration

- Repository: `https://github.com/GarodGB/eece430-project`
- Deployment branch: `codex/free-demo-deployment`
- Runtime: Docker; Dockerfile: `Dockerfile.render`; context: repository root
- Plan: Free; region: Frankfurt
- Health check: `/healthz/`
- Website: `/`; admin: `/admin/`

Set `DATABASE_URL` to the Neon connection string with SSL enabled. Set a long random `DJANGO_SECRET_KEY`. Render supplies `RENDER_EXTERNAL_HOSTNAME` automatically. For additional domains, set comma-separated `DJANGO_ALLOWED_HOSTS`.

For the first launch, set `SEED_DEMO_DATA=true` and a strong `DEMO_USER_PASSWORD`. The initializer only seeds an empty pharmacy database. Demo accounts include `demo_owner_01` and `demo_pharmacist_01` through `_15`.

Set `DJANGO_SUPERUSER_USERNAME=admin` and a separate strong `DJANGO_SUPERUSER_PASSWORD`. Bootstrap creates this account only if it does not exist; it never changes an existing password. Remove the bootstrap password environment variable after initial setup if desired.

Optional: configure `GEMINI_API_KEY` and `GEMINI_MODEL` for the external AI integration. AI-provider quota and pricing are separate from hosting. Never commit credentials or `.env` files.

Migrations run before Gunicorn starts. Static assets are collected during the build and served with WhiteNoise. Startup does not copy your laptop's database. File uploads are not persistent on the free service.

Render Free sleeps after inactivity; open the demo shortly before presenting. Stay on free plans and within their quotas. Neon project: `pharmalink-course-demo`.

## Local production build verification

```powershell
docker build -f Dockerfile.render -t pharmalink-demo:deploy-test .
```

Use the ordinary local Docker Compose configuration for daily development. The production settings intentionally require environment secrets and HTTPS.
