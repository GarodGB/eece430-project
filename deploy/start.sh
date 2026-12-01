#!/bin/sh
set -eu
python manage.py migrate --noinput
python deploy/bootstrap.py
exec gunicorn pharmalink_backend.wsgi:application --bind "0.0.0.0:${PORT:-8000}" --workers 1 --threads 4 --timeout 120 --access-logfile - --error-logfile -
