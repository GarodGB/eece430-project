from datetime import date, timedelta

from django.test import TestCase
from rest_framework.test import APIClient

from accounts.models import Pharmacy, User
from inventory.models import Medicine, Stock

URL = '/api/pharmacy/sharing/'


class StockSharingTests(TestCase):
    """PHAR-9 / PHAR-37: only the owner turns stock sharing on or off."""

    def setUp(self):
        self.mine = Pharmacy.objects.create(name="Owner Pharmacy", address="Beirut", phone="01 100 100",
                                            shares_stock=True)
        self.other = Pharmacy.objects.create(name="Searching Pharmacy", address="Baabda", phone="05 100 100")
        self.owner = User.objects.create_user(username="shareowner", password="TestPassword123!",
                                              role="owner", pharmacy=self.mine)
        self.pharmacist = User.objects.create_user(username="sharepharmacist", password="TestPassword123!",
                                                   role="pharmacist", pharmacy=self.mine)
        self.searcher = User.objects.create_user(username="searcher", password="TestPassword123!",
                                                 role="pharmacist", pharmacy=self.other)
        medicine = Medicine.objects.create(name="Panadol", barcode="8500001", price="4.00", cost="2.00")
        Stock.objects.create(pharmacy=self.mine, medicine=medicine, quantity=10,
                             expiry_date=date.today() + timedelta(days=200))
        self.client = APIClient()
        self.client.force_authenticate(user=self.owner)

    def finder_names(self):
        client = APIClient()
        client.force_authenticate(user=self.searcher)
        return [row['pharmacy']['name'] for row in client.get('/api/finder/', {'q': 'panadol'}).data]

    def test_owner_reads_current_setting(self):
        response = self.client.get(URL)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, {'pharmacy': 'Owner Pharmacy', 'shares_stock': True})

    def test_owner_turns_sharing_off_and_on(self):
        self.assertEqual(self.client.patch(URL, {'shares_stock': False}, format='json').data['shares_stock'], False)
        self.mine.refresh_from_db()
        self.assertFalse(self.mine.shares_stock)
        self.assertEqual(self.client.patch(URL, {'shares_stock': True}, format='json').data['shares_stock'], True)

    def test_sharing_off_hides_pharmacy_from_finder(self):
        self.assertIn('Owner Pharmacy', self.finder_names())
        self.client.patch(URL, {'shares_stock': False}, format='json')
        self.assertNotIn('Owner Pharmacy', self.finder_names())

    def test_only_true_or_false_accepted(self):
        for value in ['false', 'true', 0, 1, None, '']:
            response = self.client.patch(URL, {'shares_stock': value}, format='json')
            self.assertEqual(response.status_code, 400, value)
        self.mine.refresh_from_db()
        self.assertTrue(self.mine.shares_stock)

    def test_pharmacist_cannot_read_or_change(self):
        self.client.force_authenticate(user=self.pharmacist)
        self.assertEqual(self.client.get(URL).status_code, 403)
        self.assertEqual(self.client.patch(URL, {'shares_stock': False}, format='json').status_code, 403)
        self.mine.refresh_from_db()
        self.assertTrue(self.mine.shares_stock)

    def test_not_logged_in_or_admin_refused(self):
        self.client.force_authenticate(user=None)
        self.assertEqual(self.client.get(URL).status_code, 401)
        admin = User.objects.create_superuser(username="shareadmin", password="TestPassword123!", role="admin")
        self.client.force_authenticate(user=admin)
        self.assertEqual(self.client.get(URL).status_code, 403)
