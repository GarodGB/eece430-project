"""Run inside the production image; uses an isolated in-memory database."""
import os
import runpy
import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault('DJANGO_SECRET_KEY', 'smoke-test-only-secret-' * 4)
os.environ.setdefault('DATABASE_URL', 'postgresql://test:test@localhost/test')
os.environ['DJANGO_SUPERUSER_USERNAME'] = 'smoke-admin'
os.environ['DJANGO_SUPERUSER_PASSWORD'] = 'Smoke-test-only-password-430!'
os.environ['SEED_DEMO_DATA'] = 'true'
os.environ['DEMO_USER_PASSWORD'] = 'Smoke-test-only-demo-password-430!'

import django
from django.conf import settings
settings.DATABASES = {'default': {'ENGINE': 'django.db.backends.sqlite3', 'NAME': ':memory:'}}
django.setup()

from django.core.management import call_command
from django.test import Client
from django.contrib.auth import get_user_model
call_command('migrate', verbosity=0)
runpy.run_path('deploy/bootstrap.py')
User = get_user_model()
count = User.objects.count()
with patch('django.core.management.call_command') as seed_command:
    runpy.run_path('deploy/bootstrap.py')
    seed_command.assert_not_called()
assert User.objects.count() == count, 'Bootstrap must be idempotent'
client = Client(HTTP_HOST='localhost')
for path in ['/', '/?page=Inventory', '/admin/login/', '/static/admin/css/base.css', '/healthz/']:
    response = client.get(path, secure=True)
    assert response.status_code == 200, (path, response.status_code)
assert client.get('/').status_code == 301
assert client.get('/healthz/').status_code == 200
response = client.post('/api/login/', {'username': 'demo_owner_01', 'password': os.environ['DEMO_USER_PASSWORD']}, secure=True)
assert response.status_code == 200, response.content
token = response.json()['access']
response = client.get('/api/stock/', secure=True, HTTP_AUTHORIZATION=f'Bearer {token}')
assert response.status_code == 200, response.content
assert client.login(username='smoke-admin', password=os.environ['DJANGO_SUPERUSER_PASSWORD'])
assert client.get('/admin/', secure=True).status_code == 200
print('PASS: migrations, idempotent bootstrap, frontend, HTTPS, health, admin, demo login and stock API')
