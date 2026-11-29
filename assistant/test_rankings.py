from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.utils import timezone
from rest_framework.test import APITestCase

from accounts.models import Pharmacy
from inventory.models import Medicine, MedicineReservation, Stock
from sales.models import Sale, SaleItem
from .models import CatalogProduct


class RankingTests(APITestCase):
    def setUp(self):
        self.pharmacy = Pharmacy.objects.create(name='Ranking pharmacy')
        self.owner = get_user_model().objects.create_user(username='ranking-owner', role='owner', pharmacy=self.pharmacy)
        self.client.force_authenticate(self.owner)
        self.today = timezone.localdate()

    def ask(self, message, **context):
        response = self.client.post('/api/assistant/chat/', {'message': message, **context}, format='json')
        self.assertEqual(response.status_code, 200)
        return response.data

    def medicine(self, name, price, quantity, pharmacy=None):
        medicine = Medicine.objects.create(name=name, barcode=name, price=price, cost='1.00')
        Stock.objects.create(pharmacy=pharmacy or self.pharmacy, medicine=medicine,
                             quantity=quantity, expiry_date=self.today + timedelta(days=1))
        return medicine

    @patch.dict('os.environ', {'GEMINI_API_KEY': 'test-key'})
    @patch('assistant.primary.request_turn',
           return_value='{"action":"lookup","reply":"","tool":"inventory","view":"low stock"}')
    def test_wrong_tool_is_corrected_and_price_ties_are_scoped(self, provider):
        first = self.medicine('A', '75.00', 3)
        self.medicine('B', '75.00', 0)
        self.medicine('C', '10.00', 7)
        other = Pharmacy.objects.create(name='Other')
        self.medicine('Private', '999.00', 100, other)
        MedicineReservation.objects.create(pharmacy=self.pharmacy, medicine=first, quantity=2, customer_name='Test')
        result = self.ask('What is the most expensive medicine I have?')
        self.assertEqual(result['provider_reason'], 'ranking_plan_corrected')
        self.assertEqual(result['engine'], 'catalog')
        self.assertEqual(result['tools'], ['ranking'])
        self.assertEqual([(row['name'], row['value'], row['available_to_sell'])
                          for row in result['ranking']['rows']], [('A', '75.00', 1), ('B', '75.00', 0)])
        self.assertNotIn('reorder', result['answer'])
        self.assertEqual([row['name'] for row in self.ask('Highest selling price only in stock')['ranking']['rows']], ['A'])
        self.assertEqual([row['name'] for row in self.ask('Sort medicines by price between 9 and 12')['ranking']['rows']], ['C'])
        self.assertEqual(self.ask('Show medicine prices under 10')['ranking']['rows'], [])
        self.assertEqual(self.ask('What medicine has the most stock?')['ranking']['rows'][0]['name'], 'C')
        self.assertIn('historical inventory snapshot is unavailable',
                      self.ask('Which medicine had the highest selling price last month?')['answer'])

    @patch.dict('os.environ', {'GEMINI_API_KEY': ''})
    def test_catalog_groups_and_missing_prices_are_separate(self):
        for key, currency, size, price in [('a', 'USD', 24, '99'), ('b', 'LBP', 24, '2000'),
                                          ('c', 'USD', 12, '60'), ('d', 'USD', 24, None)]:
            CatalogProduct.objects.create(key=key, identity=key, name=key, kind='sourced', currency=currency,
                                          pack_quantity=size, pack_unit='tablets', price=price)
        result = self.ask('Most expensive medicines in the sourced catalog')
        self.assertEqual(len({row['unit'] for row in result['ranking']['rows']}), 3)
        self.assertIn('missing price, package, or cost data: 1', result['answer'])
        follow = self.ask("What's the cheapest?", conversation=result['conversation'])
        self.assertEqual(follow['ranking']['view'], 'catalog_price_asc')
        self.assertEqual(self.ask('Most expensive medicine in my inventory')['ranking']['rows'], [])

    @patch.dict('os.environ', {'GEMINI_API_KEY': ''})
    def test_dated_sales_and_profit_use_recorded_prices_and_owner_scope(self):
        a = self.medicine('Sales A', '10.00', 1)
        b = self.medicine('Sales B', '5.00', 2)
        sale = Sale.objects.create(pharmacy=self.pharmacy, subtotal='30.00', total='24.00')
        SaleItem.objects.create(sale=sale, medicine=a, quantity=2, unit_price='10.00', unit_cost='3.00')
        SaleItem.objects.create(sale=sale, medicine=b, quantity=2, unit_price='5.00', unit_cost='2.00')
        self.assertEqual(self.ask('Which medicine gives the highest gross profit today?')['ranking']['rows'][0]['value'], '10.00')
        self.assertEqual(self.ask('Highest revenue today')['ranking']['rows'][0]['value'], '16.00')
        self.assertEqual(len(self.ask('Which one sold the most today?')['ranking']['rows']), 2)
        pharmacist = get_user_model().objects.create_user(username='ranking-staff', role='pharmacist', pharmacy=self.pharmacy)
        self.client.force_authenticate(pharmacist)
        self.assertIn('owner role', self.ask('Highest gross profit')['answer'])
        self.assertNotIn('ranking', self.ask('Highest price at another pharmacy'))
