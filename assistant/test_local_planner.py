"""The local planner answers substitution questions when Gemini can't plan the turn.

Every expectation is computed from the database (stock batches, reservations, candidate rows), not
written into the test, and the questions are run across all synthetic medicine families.
"""
import re
from datetime import date, timedelta
from io import StringIO
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.management import call_command
from rest_framework.test import APITestCase

from accounts.models import Pharmacy
from inventory.availability import sellable_quantity
from inventory.models import Medicine, MedicineReservation, Stock
from sales.models import Sale

from .inventory_candidates import inventory_candidates
from .local_planner import Catalog, intent_of
from .models import CatalogAlternative, CatalogProduct, InventoryAlternativeCandidate

PHRASINGS = (
    'substitute for {name}',
    'We are out of {name}. What else do we have?',
    'customer wants {name} but we ran out, anything similar on the shelf?',
    'wat can replace {name}',
    'do we have another brand of {name}?',
    'same ingredient other brand as {name}',
    '{name} not available, what should I check instead',
    'which alternatives to {lower} are in stock?',
)


def setup(stdout=None):
    call_command('setup_assistant_demo', stdout=stdout or StringIO())


@patch.dict('os.environ', {'GEMINI_API_KEY': ''})
class LocalPlannerTests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        cls.beirut = Pharmacy.objects.create(name='Demo Pharmacy Beirut', address='Hamra', phone='01100001')
        cls.achrafieh = Pharmacy.objects.create(name='Demo Pharmacy Achrafieh', address='Achrafieh', phone='01100002')
        users = get_user_model().objects
        cls.pharmacist = users.create_user(username='beirut', pharmacy=cls.beirut, role='pharmacist')
        cls.other = users.create_user(username='achrafieh', pharmacy=cls.achrafieh, role='pharmacist')
        setup()

    def setUp(self):
        cache.clear()  # Each test starts with a fresh chat rate limit.
        self.client.force_authenticate(self.pharmacist)

    def ask(self, message, state=None, kind='demo'):
        body = {'message': message, 'kind': kind, 'substitution_scope': True, 'grounded_tools': True}
        body.update({key: value for key, value in (state or {}).items() if value})
        response = self.client.post('/api/assistant/chat/', body, format='json')
        self.assertEqual(response.status_code, 200, response.content[:300])
        data = response.data
        state = {'conversation': data.get('conversation') or (state or {}).get('conversation'),
                 'selected_key': (data.get('context') or {}).get('selected_key', (state or {}).get('selected_key'))}
        return data, state

    def in_stock(self, product, pharmacy):
        rows = inventory_candidates(InventoryAlternativeCandidate.objects.filter(requested_product=product), pharmacy.pk)
        return {row.candidate.name: sellable_quantity(row.total_quantity, row.reserved_quantity) for row in rows
                if sellable_quantity(row.total_quantity, row.reserved_quantity) > 0}

    def families(self):
        return [p for p in CatalogProduct.objects.filter(kind='demo', key__endswith='-standard').order_by('key')
                if self.in_stock(p, self.beirut)]

    def test_setup_is_complete_and_safe_to_repeat(self):
        before = (CatalogProduct.objects.count(), Medicine.objects.count(), Stock.objects.count(),
                  CatalogAlternative.objects.count(), InventoryAlternativeCandidate.objects.count())
        output = StringIO()
        setup(output)
        self.assertIn('0 new demo SKUs, 0 new inventory candidates', output.getvalue())
        self.assertEqual(before, (CatalogProduct.objects.count(), Medicine.objects.count(), Stock.objects.count(),
                                  CatalogAlternative.objects.count(), InventoryAlternativeCandidate.objects.count()))
        self.assertGreater(CatalogProduct.objects.filter(kind='sourced').count(), 400)
        # Real (sourced) medicines are never linked to fictional inventory.
        self.assertFalse(CatalogProduct.objects.filter(kind='sourced', medicine__isnull=False).exists())
        self.assertGreaterEqual(len(self.families()), 8)
        self.assertFalse(Sale.objects.exists())

    def test_every_family_and_phrasing_returns_the_stocked_alternatives(self):
        checked = 0
        for product in self.families():
            expected = self.in_stock(product, self.beirut)
            for template in PHRASINGS:
                question = template.format(name=product.name, lower=product.name.lower())
                with self.subTest(question=question):
                    data, _ = self.ask(question)
                    self.assertEqual(data['engine'], 'catalog')
                    self.assertEqual(data['provider_reason'], 'missing_key')
                    self.assertEqual(data['result']['product']['key'], product.key)
                    first = data['answer'].split('\n\n')[0]
                    for name, quantity in expected.items():
                        self.assertIn(f'{name} ({quantity} packs', first)
                    checked += 1
        self.assertGreaterEqual(checked, 64)

    def test_brand_word_asks_which_package_and_typo_is_reported(self):
        for product in self.families():
            brand = Catalog.brand(product)
            family = {p.key for p in CatalogProduct.objects.filter(kind='demo') if Catalog.brand(p) == brand}
            with self.subTest(brand=brand):
                data, state = self.ask(f'we ran out of {brand}, anything else?')
                if len(family) > 1:
                    self.assertEqual({c['key'] for c in data['choices']}, family)
                    self.assertNotIn('result', data)
                typo = brand[:-1] + brand[-1] * 2
                data, _ = self.ask(f'substitute for {product.name.replace(brand.title(), typo.title())}')
                self.assertIn(f'I read “{typo}”', data['answer'])
                self.assertEqual(data['result']['product']['key'], product.key)

    def test_followups_use_the_previous_medicine_and_its_options(self):
        product = CatalogProduct.objects.get(key='demo-asterol-standard')
        data, state = self.ask('We are out of Demo Asterol Standard. What else do we have?')
        options = [row['product'] for row in data['result']['results']]

        data, state = self.ask('which one is cheaper?', state)
        priced = [row['product'] for row in data['result']['results'] if row['product']['available_to_sell']
                  and row['product']['inventory']['pos_currency'] == 'USD']
        cheapest = min(priced, key=lambda p: float(p['inventory']['pos_price']))
        self.assertTrue(data['answer'].startswith(f"{cheapest['name']} is the cheapest in-stock option"))

        data, state = self.ask('is the second one approved?', state)
        self.assertTrue(data['answer'].startswith(f"No. {options[1]['name']} has no recorded pharmacist approval"))

        data, state = self.ask('why is it considered similar?', state)
        self.assertIn('A match is not a clinical approval', data['answer'])
        self.assertEqual(data['result']['product']['key'], product.key)

        data, state = self.ask('how many do we have of the first one?', state)
        self.assertEqual(data['result']['product']['key'], options[0]['key'])
        quantity = data['result']['product']['inventory']['sellable_quantity']
        self.assertIn(f'has {quantity} sellable units', data['answer'])

        # A newly named medicine replaces the old one.
        data, state = self.ask('and for Demo Bellavir Standard?', state)
        self.assertEqual(data['result']['product']['key'], 'demo-bellavir-standard')

    def test_each_pharmacy_sees_only_its_own_stock(self):
        product = CatalogProduct.objects.get(key='demo-asterol-standard')
        beirut, _ = self.ask('substitute for Demo Asterol Standard')
        self.client.force_authenticate(self.other)
        achrafieh, _ = self.ask('substitute for Demo Asterol Standard')
        for data, pharmacy in ((beirut, self.beirut), (achrafieh, self.achrafieh)):
            shown = {row['product']['name']: row['product']['available_to_sell']
                     for row in data['result']['results'] if row['product']['available_to_sell']}
            self.assertEqual(shown, self.in_stock(product, pharmacy))
        self.assertNotEqual(beirut['answer'], achrafieh['answer'])

    def test_reservations_and_expired_batches_change_the_answer(self):
        value = Medicine.objects.get(name='Demo Asterol Value')
        Stock.objects.create(pharmacy=self.beirut, medicine=value, quantity=50,
                             expiry_date=date.today() - timedelta(days=1))
        MedicineReservation.objects.create(pharmacy=self.beirut, medicine=value, quantity=3, customer_name='Test')
        data, _ = self.ask('substitute for Demo Asterol Standard')
        self.assertIn('Demo Asterol Value (7 packs', data['answer'])

    def test_unknown_out_of_scope_greeting_and_wrong_catalog_are_different(self):
        unknown, _ = self.ask('substitute for Zorblaxin 20 mg')
        scope, _ = self.ask('who won the football game yesterday?')
        hello, _ = self.ask('hello')
        wrong, _ = self.ask('substitute for Demo Bellavir Standard', kind='sourced')
        self.assertIn('couldn’t find that medicine', unknown['answer'])
        self.assertIn('outside what I can help with', scope['answer'])
        self.assertTrue(hello['answer'].startswith('Hello'))
        self.assertIn('Synthetic demonstration', wrong['answer'])
        self.assertEqual(len({unknown['answer'], scope['answer'], hello['answer'], wrong['answer']}), 4)
        for data in (unknown, scope, hello, wrong):
            self.assertNotIn('result', data)

    def test_intents_are_meanings_not_fixed_sentences(self):
        cases = {
            'options': ['we dont have it', 'anything like this?', 'other brands?', 'we ran out',
                        'something similar maybe', 'is there a generic'],
            'price': ['which is more affordable', 'is there smth cheaper', 'what does it cost'],
            'approval': ['is that substitute approved?', 'has a pharmacist reviewed this'],
            'evidence': ['why is this an alternative?', 'what makes them similar'],
            'stock': ['how many left', 'do we carry it'],
        }
        for intent, messages in cases.items():
            for message in messages:
                with self.subTest(message=message):
                    self.assertEqual(intent_of(message), intent)

    def test_gemini_provider_failure_still_answers_with_verified_facts(self):
        class Unavailable(Exception):
            code = 503
        with patch.dict('os.environ', {'GEMINI_API_KEY': 'test-key'}), \
                patch('assistant.reasoning.request_step', side_effect=Unavailable()):
            data, _ = self.ask('customer wants Demo Cinderol Standard, what else do we have?')
        self.assertEqual(data['provider_reason'], 'provider_error')
        self.assertIsNone(data['model'])
        self.assertEqual(data['result']['product']['key'], 'demo-cinderol-standard')
        self.assertTrue(re.match(r'Demo Cinderol Standard has no sellable stock\. In stock now:', data['answer']))
