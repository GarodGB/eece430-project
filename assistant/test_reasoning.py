from datetime import date
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from rest_framework.test import APITestCase

from accounts.models import Pharmacy
from inventory.models import Medicine, Stock

from .alternatives import relationship_fields
from .catalog_import import plan_import, prepare
from .inventory_candidates import sync_inventory_candidates
from .models import CatalogAlternative, CatalogProduct
from .tests import row


class GroundedReasoningTests(APITestCase):
    def setUp(self):
        cache.clear()
        self.pharmacy = Pharmacy.objects.create(name='Fixture pharmacy', phone='123')
        self.user = get_user_model().objects.create_user(username='fixture', pharmacy=self.pharmacy)
        self.client.force_authenticate(self.user)
        self.env = patch.dict('os.environ', GEMINI_API_KEY='fixture-key')
        self.env.start()
        self.addCleanup(self.env.stop)

    def send(self, message, steps, **context):
        with patch('assistant.reasoning.request_step', side_effect=steps) as provider:
            response = self.client.post('/api/assistant/chat/', {
                'message': message, 'substitution_scope': True, 'grounded_tools': True, **context,
            }, format='json')
            self.assertEqual(response.status_code, 200)
            return response.data, provider

    def test_arbitrary_family_queries_compose_reads_and_repair_invalid_arguments(self):
        for index, (brand, message, amount) in enumerate((
            ('Cerulean', 'Customer just walked in for Cerulean. What on these shelves could we discuss?', 7),
            ('Marigold', 'Anything within reach for someone asking for Marigold?', 11),
            ('Topaz', 'Pull up Topaz and see whether our shelves offer a documented option.', 0),
        ), start=1):
            with self.subTest(brand=brand):
                key, other = f'fixture-{index}', f'candidate-{index}'
                sku = Medicine.objects.create(name=f'{brand} fixture SKU', barcode=str(900 + index), price='2', cost='1')
                Stock.objects.create(pharmacy=self.pharmacy, medicine=sku, expiry_date=date.today(), quantity=amount)
                plan_import(prepare([
                    row(key, name=brand), row(other, name=f'{brand} review option', inventory_barcode=sku.barcode),
                ]), apply=True)
                product, candidate = [CatalogProduct.objects.get(key=value) for value in (key, other)]
                CatalogAlternative.objects.create(product=product, candidate=candidate, reason='Fixture evidence',
                                                  origin='manual', **relationship_fields(product, candidate))
                sync_inventory_candidates(apply=True)
                data, provider = self.send(message, [
                    ('inspect_product', {'key': 'unresolved-package', 'focus': 'stock'}),
                    ('search_products', {'query': brand}),
                    ('inspect_product', {'key': key, 'focus': 'stock'}),
                    ('find_alternatives', {'key': key, 'scope': 'inventory', 'focus': 'options'}),
                    ('finish', {'outcome': 'answer', 'receipt': 3, 'additional': 2}),
                ])
                self.assertEqual(data['engine'], 'gemini')
                self.assertEqual(data['tool_trace'][0]['status'], 'resolve_exact_package_first')
                self.assertEqual(data['result']['results'][0]['product']['available_to_sell'], amount)
                self.assertEqual(data['result']['results'][0]['verification'], 'unverified')
                self.assertEqual(provider.call_count, 5)
                self.assertEqual(provider.call_args.args[2]['results'][-1]['facts']['candidates'][0]['product'][
                    'inventory']['sellable_quantity'], amount)

    def test_wrong_strength_and_unsupported_operation_cannot_authorize_a_package(self):
        plan_import(prepare([row('fixture', name='Cerulean')]), apply=True)
        data, _ = self.send('Find Cerulean', [
            ('search_products', {'query': 'Cerulean', 'strength': '500 mg'}),
            ('execute_sql', {'query': 'forbidden'}),
        ])
        self.assertEqual(data['engine'], 'catalog')
        self.assertEqual(data['provider_reason'], 'tool_plan_invalid')
        statuses = [item['status'] for item in data['tool_trace']]
        self.assertEqual(statuses[:2], ['search_filters_require_user_confirmation', 'unknown_tool'])
        # The rejected plan authorizes nothing; the local planner then reads the exact named package.
        self.assertEqual(data['tool_trace'][2:], [{'tool': 'local_planner', 'status': 'exact'},
                                                  {'tool': 'find_alternatives', 'status': 'ok'}])
        self.assertEqual(data['result']['product']['key'], 'fixture')
        self.assertIsNone(data['model'])
        self.assertEqual(CatalogProduct.objects.count(), 1)

    def test_fuzzy_identity_and_provider_rate_limit_keep_results_labeled(self):
        plan_import(prepare([row('meridian', name='Meridian')]), apply=True)
        fuzzy, _ = self.send('Look up Meridianxx', [
            ('search_products', {'query': 'Meridianxx'}),
            ('inspect_product', {'key': 'meridian', 'focus': 'stock'}),
            ('finish', {'outcome': 'clarify', 'receipt': 1}),
        ])
        self.assertEqual(fuzzy['choices'][0]['key'], 'meridian')
        self.assertNotIn('selected_key', fuzzy)
        self.assertEqual(fuzzy['tool_trace'][-1]['status'], 'resolve_exact_package_first')

        class RateLimit(Exception):
            code = 429

        stock, _ = self.send('What is the inventory position of Meridian?', [
            ('search_products', {'query': 'Meridian'}),
            ('inspect_product', {'key': 'meridian', 'focus': 'stock'}),
            RateLimit(),
        ])
        self.assertIn('no exact SKU is linked', stock['answer'])
        self.assertIn('before Gemini could finish', stock['answer'])
        self.assertEqual(stock['provider_reason'], 'provider_rate_limit')
        self.assertEqual(stock['engine'], 'catalog')

    def test_new_explicit_medicine_blocks_old_signed_context(self):
        plan_import(prepare([row('west', name='Westward'), row('east', name='Eastward')]), apply=True)
        first, _ = self.send('Look up Westward', [
            ('search_products', {'query': 'Westward'}),
            ('inspect_product', {'key': 'west', 'focus': 'stock'}),
            ('finish', {'outcome': 'answer', 'receipt': 2}),
        ])
        second, _ = self.send('Does Eastward have a documented option on our shelves?', [
            ('inspect_product', {'key': 'west', 'focus': 'stock'}),
            ('search_products', {'query': 'Eastward'}),
            ('find_alternatives', {'key': 'east', 'scope': 'inventory', 'focus': 'options'}),
            ('finish', {'outcome': 'answer', 'receipt': 2}),
        ], selected_key='west', conversation=first['conversation'])
        self.assertEqual(second['selected_key'], 'east')
        self.assertEqual(second['tool_trace'][0]['status'], 'resolve_exact_package_first')
        self.assertNotIn('Westward', second['answer'])
