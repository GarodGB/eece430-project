from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier

from django.db import close_old_connections, connection
from django.test import TransactionTestCase
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import Pharmacy, User
from prediction.models import DailySales
from sales.models import Sale

from .models import Medicine, MedicineReservation, Stock


class ReservationCheckoutConcurrencyTests(TransactionTestCase):
    def test_simultaneous_checkout_creates_one_sale(self):
        if connection.vendor != 'postgresql':
            self.skipTest('PostgreSQL row locks are required for this test.')
        pharmacy = Pharmacy.objects.create(name='Concurrent fixture')
        pharmacist = User.objects.create_user(username='fixture_checkout', role='pharmacist', pharmacy=pharmacy)
        medicine = Medicine.objects.create(name='Fixture SKU', barcode='992342', price='4', cost='2')
        stock = Stock.objects.create(pharmacy=pharmacy, medicine=medicine, quantity=8,
                                     expiry_date=timezone.localdate() + timedelta(days=30))
        reservation = MedicineReservation.objects.create(
            pharmacy=pharmacy, medicine=medicine, quantity=6, customer_name='Fixture customer',
        )
        barrier = Barrier(2)

        def buy():
            close_old_connections()
            try:
                client = APIClient()
                client.force_authenticate(User.objects.get(pk=pharmacist.pk))
                barrier.wait(timeout=10)
                response = client.post(f'/api/reservations/{reservation.pk}/checkout/', {}, format='json')
                return response.status_code, response.data.get('id')
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = list(pool.map(lambda _: buy(), range(2)))
        self.assertEqual(sorted([first[0], second[0]]), [200, 201])
        self.assertEqual(first[1], second[1])
        self.assertEqual(Sale.objects.count(), 1)
        stock.refresh_from_db()
        self.assertEqual(stock.quantity, 2)
        self.assertEqual(DailySales.objects.get(pharmacy=pharmacy, medicine=medicine).quantity_sold, 6)
