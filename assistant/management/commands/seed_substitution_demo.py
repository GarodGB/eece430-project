from datetime import date, timedelta
from decimal import Decimal

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Q

from accounts.models import Pharmacy
from inventory.models import Medicine, Stock

from ...alternatives import relationship_fields
from ...catalog_import import prepare
from ...models import CatalogAlternative, CatalogProduct


DEMO_PRODUCTS = (
    ('demo-adol-beirut', 'Demo ADOL', '9900000000151', 0),
    ('demo-alternative-a-beirut', 'Demo Alternative A', '9900000000152', 5),
)


class Command(BaseCommand):
    help = 'Preview or create the fictional substitution scenario for Demo Pharmacy Beirut.'

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true', help='Write the demo records. Default is preview.')

    @transaction.atomic
    def handle(self, *args, **options):
        apply = options['apply']
        pharmacies = Pharmacy.objects.filter(name='Demo Pharmacy Beirut')
        if apply:
            pharmacies = pharmacies.select_for_update()
        try:
            pharmacy = pharmacies.get()
        except (Pharmacy.DoesNotExist, Pharmacy.MultipleObjectsReturned) as exc:
            raise CommandError('Expected exactly one Demo Pharmacy Beirut.') from exc

        products = []
        new = []
        for key, name, barcode, quantity in DEMO_PRODUCTS:
            [(proposed, _)] = prepare([{
                'key': key, 'kind': 'demo', 'name': name,
                'generic_name': 'Fictional demo ingredient',
                'ingredients': [{'name': 'Fictional demo ingredient', 'amount': '500', 'unit': 'mg'}],
                'strength': '500 mg', 'form': 'caplet', 'route': 'oral', 'release': 'immediate release',
                'pack_quantity': 24, 'pack_unit': 'caplets',
                'jurisdiction': 'Synthetic demo',
                'description': 'Fictional university demonstration product. No clinical use.',
            }])
            existing = list(CatalogProduct.objects.filter(Q(key=key) | Q(identity=proposed.identity)))
            sku = Medicine.objects.filter(barcode=barcode).first()
            if existing:
                if (len(existing) != 1 or existing[0].key != key or existing[0].kind != 'demo'
                        or existing[0].name != name or not sku or existing[0].medicine_id != sku.pk
                        or sku.name != name):
                    raise CommandError(f'Catalog or SKU conflict for {name}.')
                products.append(existing[0])
                continue
            if sku or Medicine.objects.filter(name__iexact=name).exists():
                raise CommandError(f'Existing inventory identity conflicts with {name}.')
            if apply:
                proposed.medicine = Medicine.objects.create(
                    name=name, generic_name=proposed.generic_name, barcode=barcode,
                    price=Decimal('1.00'), cost=Decimal('0.00'),
                )
                proposed.save(force_insert=True)
                Stock.objects.create(pharmacy=pharmacy, medicine=proposed.medicine, quantity=quantity,
                                     expiry_date=date.today() + timedelta(days=365))
            products.append(proposed)
            new.append(f'{name} ({quantity} packs)')

        product, candidate = products
        fields = relationship_fields(product, candidate)
        exists = bool(product.pk and candidate.pk and CatalogAlternative.objects.filter(
            product=product, candidate=candidate,
        ).exists())
        if apply and not exists:
            CatalogAlternative.objects.create(
                product=product, candidate=candidate, origin=CatalogAlternative.Origin.MANUAL,
                reason='Fictional directional comparison for the university demonstration.', **fields,
            )
        self.stdout.write(f'{"Applied" if apply else "Dry run"} for {pharmacy.name}. '
                          f'New catalog packages, SKUs and stock batches each: {len(new)}. '
                          f'New directional relationships: {int(not exists)}.')
        for item in new:
            self.stdout.write(item)
        self.stdout.write('Existing stock and comparisons are preserved.')
