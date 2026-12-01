import json
from datetime import date, timedelta
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory

from django.contrib.auth import get_user_model
from django.core.management import call_command, CommandError
from django.test import TestCase
from rest_framework.test import APITestCase

from accounts.models import Pharmacy
from inventory.models import Medicine, MedicineReservation, Stock

from .alternatives import build_alternatives
from .catalog import review_signature
from .catalog_import import plan_import, prepare
from .models import CatalogAlternative, CatalogProduct, SubstitutionReview


SNAPSHOT = '2026-01-01'
SOURCE = 'https://catalog.example.org/packages'
LABEL = 'https://catalog.example.org/label'
PRICE = 'https://catalog.example.org/prices'


def row(key, price='9.99', **changes):
    return {
        'key': key, 'kind': 'sourced', 'name': key.title(), 'generic_name': 'Example ingredient',
        'ingredients': [{'name': 'Example ingredient', 'amount': '500', 'unit': 'mg'}],
        'strength': '500 mg', 'form': 'tablet', 'route': 'oral', 'release': 'immediate release',
        'pack_quantity': 20, 'pack_unit': 'tablets', 'manufacturer': 'Example manufacturer',
        'description': 'Label-backed product description.', 'uses': 'Example use.',
        'warnings': 'Example warning.', 'side_effects': 'Example side effect.',
        'prescription': True, 'jurisdiction': 'Lebanon', 'source_url': SOURCE,
        'verified_on': SNAPSHOT, 'label_url': LABEL, 'label_verified_on': SNAPSHOT,
        'label_jurisdiction': 'Lebanon', 'price': price, 'price_source': PRICE,
        'price_date': SNAPSHOT, 'currency': 'USD', **changes,
    }


class CatalogImportTests(TestCase):
    def setUp(self):
        self.directory = self.enterContext(TemporaryDirectory())
        self.path = Path(self.directory) / 'catalog.json'

    def write(self, products):
        self.path.write_text(json.dumps(products), encoding='utf-8')

    def invoke(self, *arguments):
        output = StringIO()
        call_command('import_catalog', str(self.path), *arguments, stdout=output)
        return json.loads(output.getvalue())

    def test_preview_apply_idempotence_and_enrichment_preserve_inventory(self):
        medicine = Medicine.objects.create(name='Existing SKU', barcode='001', price='10', cost='4')
        self.write([row('product', inventory_barcode=medicine.barcode)])
        self.assertEqual(self.invoke()['created'], 1)
        self.assertFalse(CatalogProduct.objects.exists())
        self.assertEqual(self.invoke('--apply')['complete_sourced_descriptions'], 1)
        imported = CatalogProduct.objects.get()
        self.assertEqual(imported.medicine, medicine)
        original_date = imported.imported_at
        self.assertEqual(self.invoke('--apply')['unchanged'], 1)
        imported.refresh_from_db()
        self.assertEqual(original_date, imported.imported_at)
        self.write([row('product', warnings='Revised regulatory wording.')])
        self.assertEqual(self.invoke('--apply')['updated'], 1)
        imported.refresh_from_db()
        self.assertEqual(imported.warnings, 'Revised regulatory wording.')
        self.assertEqual(imported.medicine, medicine)
        medicine.refresh_from_db()
        self.assertEqual(str(medicine.price), '10.00')

    def test_reviewed_label_patch_and_regulator_groups_are_idempotent_and_unapproved(self):
        plan_import(prepare([
            row('lb-moph-101', release='', description='', warnings='', uses='', side_effects='',
                label_url='', label_jurisdiction='', label_verified_on=None),
            row('lb-moph-102', release=''),
        ]), apply=True)
        product = CatalogProduct.objects.get(key='lb-moph-101')
        patch = self.path
        patch.write_text(json.dumps([{
            'key': product.key,
            'expected': {key: getattr(product, key) for key in ('name', 'strength', 'pack_quantity', 'manufacturer')},
            'fields': {'label_url': LABEL, 'label_jurisdiction': 'Lebanon',
                       'label_verified_on': SNAPSHOT, 'description': 'Reviewed formulation description.'},
        }]), encoding='utf-8')
        groups = patch.with_name('groups.json')
        groups.write_text(json.dumps({
            'source': 'https://www.moph.gov.lb/reviewed-list.pdf',
            'groups': [{'page': 7, 'reference': 'Fictional test group', 'codes': [101, 102]}],
        }), encoding='utf-8')

        def run(*args):
            output = StringIO()
            call_command('build_alternatives', '--catalog-patches', str(patch), '--evidence-groups',
                         str(groups), '--sourced-only', *args, stdout=output)
            return json.loads(output.getvalue())

        self.assertEqual(run()['new_relationships'], 2)
        self.assertFalse(CatalogAlternative.objects.exists())
        self.assertEqual(run('--apply')['verified'], 0)
        self.assertEqual(run('--apply')['new_relationships'], 0)
        self.assertTrue(all(edge.specifications['basis'] == 'regulator_listing'
                            for edge in CatalogAlternative.objects.all()))
        product.refresh_from_db()
        self.assertEqual(product.release, '')
        self.assertEqual(str(product.price), '9.99')
        CatalogProduct.objects.filter(pk=product.pk).update(description='Subsequent reviewed edit.')
        with self.assertRaisesMessage(CommandError, 'existing description requires separate review'):
            run('--apply')

    def test_duplicates_and_invalid_data_abort_entire_import(self):
        self.write([row('first'), row('another-key', name='FIRST')])
        with self.assertRaisesMessage(CommandError, 'Duplicate'):
            self.invoke('--apply')
        self.write([row('first'), row('bad', price_source='')])
        with self.assertRaisesMessage(CommandError, 'sourced price'):
            self.invoke('--apply')
        self.assertFalse(CatalogProduct.objects.exists())
        self.write([row('first')])
        self.invoke('--apply')
        self.write([row('second', name='First')])
        with self.assertRaisesMessage(CommandError, 'conflicts'):
            self.invoke('--apply')
        self.assertEqual(CatalogProduct.objects.count(), 1)

    def test_csv_and_unknown_values(self):
        self.path = self.path.with_suffix('.csv')
        self.path.write_text(
            f'key,kind,name,jurisdiction,source_url,verified_on\nminimal,sourced,Minimal,Lebanon,{SOURCE},{SNAPSHOT}\n',
            encoding='utf-8',
        )
        self.assertEqual(self.invoke('--apply')['complete_sourced_descriptions'], 0)
        product = CatalogProduct.objects.get()
        self.assertIsNone(product.price)
        self.assertIsNone(product.prescription)
        self.assertEqual(product.comparison_key, '')

    def test_demo_cannot_claim_reviewed_source_or_live_link(self):
        for change in ({'source_url': SOURCE}, {'inventory_barcode': '002'}):
            with self.subTest(change=change), self.assertRaisesMessage(ValueError, 'Demo products'):
                prepare([{'key': 'demo', 'kind': 'demo', 'name': 'Demo', **change}])


class CatalogAPITests(APITestCase):
    def setUp(self):
        self.pharmacy = Pharmacy.objects.create(name='Home', phone='1234')
        self.other = Pharmacy.objects.create(name='Private', phone='4567')
        self.user = get_user_model().objects.create_user(username='chemist', pharmacy=self.pharmacy)
        self.client.force_authenticate(self.user)
        self.product = row('reference')
        self.candidate = row('value', '6.37', ingredients=[
            {'name': 'example ingredient', 'amount': '.5', 'unit': 'g'},
        ])

    def get(self, action='details', **query):
        return self.client.get('/api/assistant/catalog/reference/', {'action': action, **query})

    def test_product_information_and_separate_search(self):
        plan_import(prepare([self.product, {'key': 'demo', 'kind': 'demo', 'name': 'Example Demo'}]), apply=True)
        search = self.client.get('/api/assistant/catalog/', {'q': 'example 500'})
        self.assertEqual([item['key'] for item in search.data['results']], ['reference'])
        self.assertEqual(self.client.get('/api/assistant/catalog/', {'kind': 'demo'}).data['results'][0]['key'], 'demo')
        product = self.get().data['product']
        self.assertEqual(product['description'], self.product['description'])
        self.assertEqual(product['source_url'], SOURCE)
        self.assertEqual(product['label_url'], LABEL)
        self.assertEqual(product['price_source'], PRICE)
        self.assertEqual(product['verified_on'], date.fromisoformat(SNAPSHOT))
        self.assertEqual(product['ingredients'][0]['amount'], '500')

    def test_comparison_requires_matching_attributes_and_pricing(self):
        differences = {
            'strength': {'ingredients': [{'name': 'Example ingredient', 'amount': '501', 'unit': 'mg'}]},
            'set': {'ingredients': [*self.product['ingredients'], {'name': 'Second', 'amount': '1', 'unit': 'mg'}]},
            'unit': {'ingredients': [{'name': 'Example ingredient', 'amount': '500', 'unit': 'iu'}]},
            'form': {'form': 'capsule'}, 'route': {'route': 'rectal'}, 'release': {'release': 'extended release'},
            'pack': {'pack_quantity': 40}, 'currency': {'currency': 'LBP'},
            'snapshot': {'price_date': '2026-01-02'}, 'source': {'price_source': 'https://other.example.org/'},
            'unknown': {'release': ''}, 'equal': {'price': '9.99'}, 'higher': {'price': '12.00'},
        }
        records = [self.product, self.candidate]
        records.extend(dict(row(key, '2.00'), **change) for key, change in differences.items())
        build_alternatives(prepared=prepare(records), apply=True)
        results = self.get('cheaper').data['results']
        self.assertEqual({item['product']['key'] for item in results}, {'value', 'pack'})
        result = next(item for item in results if item['product']['key'] == 'value')
        self.assertEqual(result['product']['key'], 'value')
        self.assertEqual(result['comparison'], {'difference': '3.62', 'percent': '36.24', 'currency': 'USD'})
        self.assertEqual(result['verification'], 'unverified')
        pack = self.get('compare', other='pack').data
        self.assertEqual(pack['comparison']['basis'], 'unit')
        self.assertEqual(pack['comparison']['difference'], '0.45')
        self.assertEqual(pack['comparison']['percent'], '89.99')
        self.assertEqual(pack['verification'], 'unverified')
        for key in set(differences) - {'higher', 'equal', 'pack'}:
            with self.subTest(key=key):
                comparison = self.get('compare', other=key).data
                self.assertIsNone(comparison['comparison'])
                self.assertTrue(comparison['comparison_reason'])
        self.assertEqual(self.get('compare', other='higher').data['comparison']['difference'], '-2.01')

    def test_regulator_listing_surfaces_named_candidate_without_clinical_or_price_claims(self):
        reference = dict(self.product, name='Example Caplets', form='caplet', release='')
        candidate = dict(self.candidate, name='Example Tablets', form='tablet', release='')
        references = [{
            'product': 'reference', 'candidate': 'value',
            'evidence_url': 'https://www.moph.gov.lb/example.pdf',
            'evidence_reference': 'Product-specific regulatory listing',
        }]
        plan_import(prepare([reference, candidate]), apply=True)
        self.assertEqual(self.get('alternatives').data['results'], [])
        self.assertEqual(build_alternatives(references=references)['new_relationships'], 1)
        self.assertFalse(CatalogAlternative.objects.exists())
        self.assertEqual(build_alternatives(references=references, apply=True)['new_relationships'], 1)
        self.assertEqual(build_alternatives(apply=True)['new_relationships'], 0)
        result, = self.get('alternatives').data['results']
        self.assertEqual(result['product']['name'], 'Example Tablets')
        self.assertEqual(result['verification'], 'unverified')
        self.assertEqual(result['match']['basis'], 'regulator_listing')
        self.assertIsNone(result['comparison'])
        self.assertEqual(self.get('cheaper').data['results'], [])
        plan_import(prepare([dict(candidate, release='extended release')]), apply=True)
        self.assertEqual(self.get('alternatives').data['results'], [])

    def test_approval_is_directional_and_bound_to_product_identity(self):
        build_alternatives(prepared=prepare([self.product, self.candidate]), apply=True)
        product = CatalogProduct.objects.get(key='reference')
        candidate = CatalogProduct.objects.get(key='value')
        review = SubstitutionReview.objects.create(
            product=product, candidate=candidate, reviewer=self.user, approved=False,
            evidence_url=SOURCE, evidence_reference='Document 1, exact SKU pair.', reviewed_on=date.today(),
            product_signature=review_signature(product), candidate_signature=review_signature(candidate),
        )
        self.assertEqual(self.get('cheaper').data['results'][0]['verification'], 'rejected')
        review.pk = None
        review.approved = True
        review.save(force_insert=True)
        result = self.get('cheaper').data['results'][0]
        self.assertEqual(result['verification'], 'verified')
        self.assertEqual(result['evidence']['url'], SOURCE)
        reverse = self.client.get('/api/assistant/catalog/value/', {'action': 'compare', 'other': 'reference'})
        self.assertEqual(reverse.data['verification'], 'unverified')
        plan_import(prepare([dict(self.candidate, manufacturer='Changed')]), apply=True)
        self.assertEqual(self.get('cheaper').data['results'][0]['verification'], 'unverified')

    def test_persistence_idempotence_disable_and_live_prices(self):
        plan_import(prepare([self.product, self.candidate]), apply=True)
        self.assertEqual(self.get('cheaper').data['results'], [])
        self.assertEqual(build_alternatives()['new_relationships'], 2)
        self.assertFalse(CatalogAlternative.objects.exists())
        self.assertEqual(build_alternatives(apply=True)['new_relationships'], 2)
        edge = CatalogAlternative.objects.get(product__key='reference', candidate__key='value')
        self.assertEqual(edge.specifications['ingredients'][0]['amount'], '500')
        self.assertEqual(edge.evidence[1]['source_url'], SOURCE)
        report = build_alternatives(apply=True)
        self.assertEqual((report['retained_relationships'], report['new_relationships']), (2, 0))
        plan_import(prepare([dict(self.candidate, price='5.00')]), apply=True)
        self.assertEqual(self.get('cheaper').data['results'][0]['comparison']['difference'], '4.99')
        edge.active = False
        edge.save(update_fields=['active'])
        self.assertEqual(build_alternatives(apply=True)['inactive_relationships'], 1)
        self.assertEqual(self.get('cheaper').data['results'], [])

    def test_later_rejection_preserves_approval_history(self):
        build_alternatives(prepared=prepare([self.product, self.candidate]), apply=True)
        product = CatalogProduct.objects.get(key='reference')
        candidate = CatalogProduct.objects.get(key='value')
        for decision in (True, False):
            SubstitutionReview.objects.create(
                product=product, candidate=candidate, reviewer=self.user, approved=decision,
                evidence_url=SOURCE, evidence_reference='Exact package decision.', reviewed_on=date.today(),
                product_signature=review_signature(product), candidate_signature=review_signature(candidate),
            )
        self.assertEqual(SubstitutionReview.objects.count(), 2)
        self.assertEqual(self.get('cheaper').data['results'][0]['verification'], 'rejected')

    def test_stock_is_private_and_excludes_expired_and_reserved_units(self):
        medicine = Medicine.objects.create(name='Mapped', barcode='999', price='10', cost='1')
        build_alternatives(prepared=prepare([self.product, dict(self.candidate, inventory_barcode='999')]), apply=True)
        today = date.today()
        for pharmacy, quantity, expiry in (
            (self.pharmacy, 6, today), (self.pharmacy, 2, today + timedelta(days=1)),
            (self.pharmacy, 100, today - timedelta(days=1)), (self.other, 600, today),
        ):
            Stock.objects.create(pharmacy=pharmacy, medicine=medicine, quantity=quantity, expiry_date=expiry)
        MedicineReservation.objects.create(pharmacy=self.pharmacy, medicine=medicine, quantity=3, customer_name='Hold')
        MedicineReservation.objects.create(
            pharmacy=self.pharmacy, medicine=medicine, quantity=4, customer_name='Released',
            status=MedicineReservation.RELEASED,
        )
        MedicineReservation.objects.create(pharmacy=self.other, medicine=medicine, quantity=20, customer_name='Private hold')
        original_stock = list(Stock.objects.order_by('id').values_list('quantity', flat=True))
        result, = self.get('available').data['results']
        self.assertTrue(result['product']['stocked'])
        self.assertEqual(result['product']['available_to_sell'], 5)
        self.assertEqual(list(Stock.objects.order_by('id').values_list('quantity', flat=True)), original_stock)
        self.user.pharmacy = Pharmacy.objects.create(name='Empty', phone='890')
        self.assertEqual(self.get('available').data['results'], [])
        result, = self.get('cheaper').data['results']
        self.assertFalse(result['product']['stocked'])
        self.assertEqual(result['product']['available_to_sell'], 0)

    def test_anonymous_and_no_pharmacy_are_blocked(self):
        self.client.force_authenticate(None)
        self.assertEqual(self.get().status_code, 401)
        self.assertEqual(self.client.get('/api/assistant/catalog/').status_code, 401)
        self.user.pharmacy = None
        self.client.force_authenticate(self.user)
        self.assertEqual(self.get().status_code, 403)
