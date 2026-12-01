from datetime import date, timedelta
from io import StringIO
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib import admin
from django.core.management import call_command
from django.test import RequestFactory
from rest_framework.test import APITestCase

from accounts.models import Pharmacy
from inventory.models import Medicine, MedicineReservation, Stock

from .alternatives import build_alternatives, relationship_fields
from .catalog_import import plan_import, prepare
from .inventory_candidates import sync_inventory_candidates
from .models import CatalogAlternative, CatalogNonCarriage, CatalogProduct, InventoryAlternativeCandidate
from .tests import row


class SubstitutionDemoTests(APITestCase):
    def setUp(self):
        self.pharmacy = Pharmacy.objects.create(name='Demo Pharmacy Beirut', phone='123')
        user = get_user_model().objects.create_user(username='demo', pharmacy=self.pharmacy)
        self.client.force_authenticate(user)
        provider = patch('assistant.chat.primary_turn', return_value=None)
        provider.start()
        self.addCleanup(provider.stop)

    def seed(self, apply=False):
        output = StringIO()
        call_command('seed_substitution_demo', apply=apply, stdout=output)
        return output.getvalue()

    def ask(self, message, **context):
        result = self.client.post('/api/assistant/chat/', {'kind': 'demo', 'message': message, **context}, format='json')
        self.assertEqual(result.status_code, 200)
        return result.data

    def test_seed_and_live_followup_with_expiry_reservations_and_isolation(self):
        self.assertIn('each: 2', self.seed())
        self.assertEqual(CatalogProduct.objects.count(), 0)
        self.seed(apply=True)
        sku = CatalogProduct.objects.get(key='demo-alternative-a-beirut').medicine
        original = self.ask('What do we have instead of Demo ADOL?')
        self.assertEqual(original['answer'], 'Demo ADOL is unavailable at your pharmacy. '
                         'Demo Alternative A has 5 packs available. '
                         'This is a simulated substitution for the university demo.')
        self.assertEqual(original['result']['results'][0]['verification'], 'demo')
        self.assertIn('5 packs', self.ask('anything else we got for adol?')['answer'])
        self.assertIn('5 packs', self.ask('we’re out of demo adol, what can I offer?')['answer'])
        Stock.objects.filter(medicine=sku).update(quantity=4)
        Stock.objects.create(pharmacy=self.pharmacy, medicine=sku, quantity=20,
                             expiry_date=date.today() - timedelta(days=1))
        other = Pharmacy.objects.create(name='Other Pharmacy', phone='987')
        Stock.objects.create(pharmacy=other, medicine=sku, quantity=30, expiry_date=date.today())
        reservation = MedicineReservation.objects.create(pharmacy=self.pharmacy, medicine=sku,
                                                         quantity=2, customer_name='Synthetic hold')
        self.assertIn('each: 0', self.seed(apply=True))
        self.assertEqual(CatalogAlternative.objects.count(), 1)
        followup = self.ask('how many do we have?', conversation=original['conversation'])
        self.assertIn('2 packs available', followup['answer'])
        reservation.quantity = 4
        reservation.save(update_fields=['quantity'])
        self.assertIn('zero sellable packs', self.ask('ADOL')['answer'])
        CatalogProduct.objects.filter(medicine=sku).update(medicine=None)
        self.assertIn('unknown stock availability', self.ask('ADOL')['answer'])
        self.assertEqual(self.ask('How much revenue did we make?')['answer'],
                         'I can help you find medicine alternatives available in your pharmacy.')

    def test_broad_sourced_question_returns_exact_packages_with_documented_relationships(self):
        build_alternatives(prepared=prepare([
            row('adol-source-a', '11', name='ADOL', manufacturer='First'),
            row('adol-source-b', '12', name='ADOL', manufacturer='Second'),
            row('other-source', '9', name='Other sourced brand'),
        ]), apply=True)
        self.seed(apply=True)
        response = self.client.post('/api/assistant/chat/', {
            'kind': 'sourced', 'message': 'What do we have instead of ADOL?',
        }, format='json')
        self.assertEqual(response.status_code, 200)
        self.assertIn('Other sourced brand', response.data['answer'])
        self.assertIn('stock: unknown', response.data['answer'])
        self.assertNotIn('Demo Alternative', response.data['answer'])
        self.assertNotIn('choices', response.data)

    def test_typo_confirmation_retains_strength_and_exact_package_without_provider(self):
        plan_import(prepare([
            row('lukast-4', name='LUKAST', strength='4 mg', release='', pack_quantity=20),
            row('lukast-10', name='LUKAST', strength='10 mg', release='', pack_quantity=30),
        ]), apply=True)
        conversation = {}
        for message in ('substitute for lukasttt', 'lukast', '10mg', 'which is in my pharmacy?',
                        'which of those do we actually sell?'):
            response = self.client.post('/api/assistant/chat/', {
                'message': message, 'substitution_scope': True, **conversation,
            }, format='json')
            self.assertEqual(response.status_code, 200)
            conversation = {'conversation': response.data['conversation']}
            if message in ('substitute for lukasttt', 'lukast'):
                self.assertEqual({choice['key'] for choice in response.data['choices']}, {'lukast-4', 'lukast-10'})
                self.assertFalse(response.data.get('selected_key'))
            else:
                self.assertEqual(response.data['selected_key'], 'lukast-10')
                self.assertIn('No evidence-supported potential alternative has confirmed sellable stock',
                              response.data['answer'])

    def test_sourced_discovery_does_not_require_a_saved_edge(self):
        candidate_sku = Medicine.objects.create(name='Candidate brand', barcode='99001', cost='1', price='2')
        reference_sku = Medicine.objects.create(name='Reference brand', barcode='99002', cost='1', price='5')
        Stock.objects.create(pharmacy=self.pharmacy, medicine=reference_sku, quantity=0, expiry_date=date.today())
        Stock.objects.create(pharmacy=self.pharmacy, medicine=candidate_sku, quantity=8, expiry_date=date.today())
        Stock.objects.create(pharmacy=self.pharmacy, medicine=candidate_sku, quantity=4,
                             expiry_date=date.today() - timedelta(days=1))
        MedicineReservation.objects.create(pharmacy=self.pharmacy, medicine=candidate_sku, quantity=3,
                                           customer_name='Fixture customer')
        plan_import(prepare([
            row('reference', name='Reference brand', inventory_barcode=reference_sku.barcode),
            row('confirmed', name='Candidate brand', inventory_barcode=candidate_sku.barcode),
            row('packaging', name='Reference brand', pack_quantity=40),
            row('unknown-release', name='Unknown release', release=''),
            row('different-release', name='Different release', release='modified release'),
        ]), apply=True)
        reference = CatalogProduct.objects.get(key='reference')
        result = self.client.get(f'/api/assistant/catalog/{reference.key}/', {'action': 'substitutions'})
        self.assertEqual(result.status_code, 200)
        self.assertEqual(CatalogAlternative.objects.count(), 0)
        self.assertEqual(result.data['product']['inventory']['status'], 'out_of_stock')
        self.assertEqual(result.data['product']['inventory']['pharmacy_id'], self.pharmacy.pk)
        self.assertEqual({row['product']['key']: row['category'] for row in result.data['results']},
                         {'confirmed': 'unverified', 'packaging': 'packaging'})
        self.assertTrue(all(row['verification'] == 'unverified' for row in result.data['results']))
        inventory = result.data['results'][0]['product']['inventory']
        self.assertEqual(inventory['status'], 'in_stock')
        self.assertEqual((inventory['physical_quantity'], inventory['expired_quantity'],
                          inventory['reserved_quantity'], inventory['sellable_quantity']), (12, 4, 3, 5))
        url = f'/api/assistant/catalog/{reference.key}/'
        self.assertEqual(self.client.get(url, {'action': 'inventory_substitutions'}).data['results'], [])
        research = self.client.post('/api/assistant/chat/', {
            'message': 'Show catalog research comparisons for Reference brand',
            'substitution_scope': True, 'selected_key': reference.key,
        }, format='json').data
        self.assertEqual(research['action'], 'catalog_research')
        self.assertTrue(research['result']['results'])
        candidate = CatalogProduct.objects.get(key='confirmed')
        CatalogAlternative.objects.create(product=reference, candidate=candidate,
                                          origin='manual', reason='Fixture evidence',
                                          **relationship_fields(reference, candidate))
        self.assertEqual(sync_inventory_candidates()['proposed'], 1)
        self.assertFalse(InventoryAlternativeCandidate.objects.exists())
        self.assertEqual(sync_inventory_candidates(apply=True)['proposed'], 1)
        self.assertEqual(sync_inventory_candidates(apply=True)['proposed'], 0)
        stocked = self.client.get('/api/assistant/catalog/', {'mode': 'stocked'}).data
        self.assertEqual({item['key'] for item in stocked['results']}, {'reference'})
        response = self.client.post('/api/assistant/chat/', {
            'message': 'What can we use instead of Reference brand?',
            'substitution_scope': True, 'selected_key': reference.key,
        }, format='json')
        self.assertIn('Candidate brand 500 mg has 5 sellable packs', response.data['answer'])
        self.assertIn('0 pharmacist-approved', response.data['answer'])
        self.assertEqual(response.data['result']['results'][0]['product']['inventory']['sku_id'], candidate_sku.pk)
        with patch('assistant.chat.primary_turn', return_value={'view': 'substitution_prices', 'action': 'lookup'}):
            prices = self.client.post('/api/assistant/chat/', {
                'message': 'Which is cheaper?', 'substitution_scope': True, 'conversation': response.data['conversation'],
            }, format='json')
        self.assertIn('USD 3.00 less per inventory unit', prices.data['answer'])
        contextual_fallback = self.client.post('/api/assistant/chat/', {
            'message': 'Somethin like this?', 'substitution_scope': True,
            'conversation': response.data['conversation'],
        }, format='json')
        self.assertIn('Candidate brand 500 mg has 5 sellable packs', contextual_fallback.data['answer'])
        Stock.objects.filter(pharmacy=self.pharmacy, medicine=candidate_sku,
                             expiry_date=date.today()).update(quantity=3)
        sold_out = self.client.get(url, {'action': 'inventory_substitutions'}).data['results'][0]['product']
        self.assertEqual(sold_out['inventory']['status'], 'out_of_stock')
        self.assertEqual(sold_out['available_to_sell'], 0)
        Stock.objects.filter(pharmacy=self.pharmacy, medicine=candidate_sku,
                             expiry_date=date.today()).update(quantity=8)
        actor = get_user_model().objects.get(username='demo')
        other = Pharmacy.objects.create(name='Other Pharmacy', phone='999')
        CatalogNonCarriage.objects.create(pharmacy=other, product=reference, reviewed_by=actor,
                                          evidence='Reviewed fictional purchasing history.')
        self.assertEqual(self.client.get(url).data['product']['inventory']['status'], 'out_of_stock')
        other_actor = get_user_model().objects.create_user(username='other', pharmacy=other)
        self.client.force_authenticate(other_actor)
        self.assertEqual(self.client.get(url).data['product']['inventory']['status'], 'not_carried')
        other_result = self.client.get(url, {'action': 'inventory_substitutions'}).data
        self.assertEqual(other_result['results'], [])
        self.assertEqual(self.client.get('/api/assistant/catalog/', {'mode': 'stocked'}).data['results'], [])

        model_admin = admin.site._registry[InventoryAlternativeCandidate]
        request = RequestFactory().get('/admin/assistant/inventoryalternativecandidate/', {'pharmacy': self.pharmacy.pk})
        request.user = other_actor
        self.assertFalse(model_admin.get_queryset(request).exists())
        request.user = actor
        own_edge = model_admin.get_queryset(request).get()
        self.assertEqual(model_admin.sellable(own_edge), 5)
