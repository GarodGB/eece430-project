#!/bin/sh
set -e

echo "Applying database migrations..."
python manage.py migrate --noinput

if [ "${SEED_DEMO_DATA:-false}" = "true" ]; then
    echo "Preparing synthetic demo data..."
    python manage.py seed_data
    echo "Preparing the Pharmacist Assistant catalog..."
    python manage.py setup_assistant_demo || echo "Assistant demo setup skipped."
fi

echo "Starting PharmaLink..."
exec "$@"