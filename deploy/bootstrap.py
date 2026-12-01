"""Optional first-deploy setup; never reset an existing account's password."""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import django
django.setup()

from django.contrib.auth import get_user_model
from django.core.management import call_command
from accounts.models import Pharmacy

if os.environ.get('SEED_DEMO_DATA', 'false').lower() == 'true' and not Pharmacy.objects.exists():
    if not os.environ.get('DEMO_USER_PASSWORD'):
        raise RuntimeError('DEMO_USER_PASSWORD must be set before seeding demo accounts.')
    call_command('seed_data')

username = os.environ.get('DJANGO_SUPERUSER_USERNAME')
password = os.environ.get('DJANGO_SUPERUSER_PASSWORD')
User = get_user_model()
if username and password and not User.objects.filter(username=username).exists():
    User.objects.create_superuser(username=username, password=password,
                                  email=os.environ.get('DJANGO_SUPERUSER_EMAIL', ''), role='admin')
