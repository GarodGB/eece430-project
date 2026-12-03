import os
from datetime import date, timedelta
from io import StringIO
from unittest import mock

from django.core.management import call_command
from django.test import TestCase
from rest_framework.test import APIClient

from accounts.models import Pharmacy, User
from inventory.models import Medicine, Stock


def seed(password='DemoPass123!'):
    env = {'DEMO_USER_PASSWORD': password} if password else {}
    with mock.patch.dict(os.environ, env, clear=False):
        if not password:
            os.environ.pop('DEMO_USER_PASSWORD', None)
        out = StringIO()
        call_command('seed_data', stdout=out)
    return out.getvalue()


class DemoDataTests(TestCase):
    """PHAR-40: a fresh install can show every feature in the demo."""

    @classmethod
    def setUpTestData(cls):
        cls.output = seed()

    def test_demo_users_created_for_every_pharmacy(self):
        pharmacies = Pharmacy.objects.count()
        self.assertEqual(User.objects.filter(role='owner', username__startswith='demo_owner_').count(), pharmacies)
        self.assertEqual(User.objects.filter(role='pharmacist', username__startswith='demo_pharmacist_').count(), pharmacies)
        self.assertTrue(User.objects.get(username='demo_owner_01').check_password('DemoPass123!'))

    def test_prescription_medicines_exist(self):
        rx = set(Medicine.objects.filter(needs_prescription=True).values_list('generic_name', flat=True))
        self.assertEqual(rx, {'Amoxicillin', 'Metformin', 'Diclofenac', 'Pantoprazole'})
        self.assertEqual(Medicine.objects.filter(needs_prescription=True).count(), 10)
        self.assertFalse(Medicine.objects.get(generic_name='Paracetamol').needs_prescription)

    def test_every_pharmacy_has_expiring_and_expired_batches(self):
        today = date.today()
        for pharmacy in Pharmacy.objects.all():
            stock = Stock.objects.filter(pharmacy=pharmacy)
            self.assertTrue(stock.filter(expiry_date__gte=today, expiry_date__lte=today + timedelta(days=30)).exists(), pharmacy)
            self.assertTrue(stock.filter(expiry_date__lt=today).exists(), pharmacy)

    def test_inventory_screen_shows_both_flags(self):
        client = APIClient()
        client.force_authenticate(user=User.objects.get(username='demo_pharmacist_01'))
        rows = client.get('/api/stock/').data
        rows = rows.get('results', rows) if isinstance(rows, dict) else rows
        self.assertTrue(any(r['expiring_soon'] for r in rows))
        self.assertTrue(any(r['is_expired'] for r in rows))

    def test_prescription_check_can_be_shown_at_the_point_of_sale(self):
        client = APIClient()
        client.force_authenticate(user=User.objects.get(username='demo_pharmacist_01'))
        pharmacy = Pharmacy.objects.get(pk=User.objects.get(username='demo_pharmacist_01').pharmacy_id)
        rx_stock = Stock.objects.filter(pharmacy=pharmacy, medicine__needs_prescription=True,
                                        quantity__gt=0, expiry_date__gte=date.today()).first()
        self.assertIsNotNone(rx_stock, 'the first demo pharmacy should stock a prescription medicine')
        sale = {'payment_method': 'cash', 'items': [{'barcode': rx_stock.medicine.barcode, 'quantity': 1}]}
        self.assertEqual(client.post('/api/sales/', sale, format='json').status_code, 400)
        sale['prescription_confirmed'] = True
        self.assertEqual(client.post('/api/sales/', sale, format='json').status_code, 201)


class DemoDataRestartTests(TestCase):
    """Docker runs the seed on every start: it must stay correct and never duplicate."""

    def test_second_run_adds_nothing(self):
        seed()
        counts = (User.objects.count(), Medicine.objects.count(), Stock.objects.count())
        seed()
        self.assertEqual((User.objects.count(), Medicine.objects.count(), Stock.objects.count()), counts)

    def test_expiring_batch_is_refreshed_when_its_date_passes(self):
        seed()
        today = date.today()
        pharmacy = Pharmacy.objects.order_by('id').first()
        # The seed also creates ordinary batches that can enter this window
        # over time. Target the intentional short-dated fixture.
        base_batch = Stock.objects.filter(pharmacy=pharmacy).order_by('pk').first()
        soon = Stock.objects.get(pharmacy=pharmacy, medicine=base_batch.medicine,
                                 expiry_date=today + timedelta(days=12), quantity=4)
        Stock.objects.filter(pk=soon.pk).update(expiry_date=today - timedelta(days=1))  # weeks go by
        seed()
        soon.refresh_from_db()
        self.assertTrue(today <= soon.expiry_date <= today + timedelta(days=30))

    def test_admin_changes_to_prescriptions_are_kept(self):
        seed()
        amoxicillin = Medicine.objects.get(generic_name='Amoxicillin')
        Medicine.objects.filter(pk=amoxicillin.pk).update(needs_prescription=False)
        seed()
        amoxicillin.refresh_from_db()
        self.assertFalse(amoxicillin.needs_prescription)

    def test_old_database_gets_prescriptions_once(self):
        seed()
        Medicine.objects.update(needs_prescription=False)  # a database seeded before PHAR-40
        seed()
        self.assertEqual(Medicine.objects.filter(needs_prescription=True).count(), 10)

    def test_without_password_no_users_and_clear_message(self):
        output = seed(password=None)
        self.assertEqual(User.objects.count(), 0)
        self.assertIn('DEMO_USER_PASSWORD not set', output)
