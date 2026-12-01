"""One command that prepares the Pharmacist Assistant on a fresh demo database.

It imports the reviewed medicine catalog, builds the documented comparisons, creates the fictional
Demo ADOL scenario and gives the synthetic demo families fictional inventory SKUs with stock, then
syncs the inventory-backed alternative candidates. Every step keeps existing records, so running it
again changes nothing. Sourced (real) products are never linked to inventory here.
"""
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from io import StringIO
from pathlib import Path

from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from accounts.models import Pharmacy
from inventory.models import Medicine, Stock

from ...inventory_candidates import sync_inventory_candidates
from ...models import CatalogProduct

DATA = Path(__file__).resolve().parents[2] / 'data'
CATALOG_FILES = ('demo.json', 'lebanon.json', 'dailymed.json')
LBP_PER_USD = Decimal('89500')

# Fictional demo SKUs. Quantities per pharmacy: (Beirut, Achrafieh).
# The "Standard" packs are out at Beirut so the "we ran out, what else do we have?" case can be shown,
# while Achrafieh has the opposite stock, so each pharmacy gets its own answer.
DEMO_STOCK = {
    'demo-asterol-standard': (0, 7),
    'demo-asterol-value': (10, 0),
    'demo-asterol-economy': (0, 4),
    'demo-asterol-other-currency': (4, 0),
    'demo-bellavir-standard': (0, 6),
    'demo-bellavir-value': (12, 3),
    'demo-cinderol-standard': (0, 5),
    'demo-cinderol-value': (8, 0),
    'demo-dovarin-standard': (3, 2),
    'demo-dovarin-value': (9, 0),
    'demo-elmexa-standard': (0, 8),
    'demo-elmexa-value': (6, 6),
    'demo-fennal-standard': (5, 0),
    'demo-fennal-value': (0, 9),
    'demo-galenor-standard': (0, 4),
    'demo-galenor-value': (11, 2),
    'demo-hespera-standard': (2, 0),
    'demo-hespera-value': (7, 5),
    'demo-ivoral-standard': (0, 3),
    'demo-ivoral-value': (14, 0),
    'demo-juniperol-standard': (6, 6),
    'demo-juniperol-value': (0, 0),
    'demo-kestrelon-standard': (0, 2),
    'demo-kestrelon-value': (5, 7),
}
PHARMACIES = ('Demo Pharmacy Beirut', 'Demo Pharmacy Achrafieh')
BARCODE_BASE = 9900000000300


def usd(product):
    price = product.price or Decimal('0')
    if product.currency == 'LBP':
        price = price / LBP_PER_USD
    return max(Decimal('0.01'), price.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP))


def quiet(*args, **kwargs):
    out = StringIO()
    call_command(*args, stdout=out, stderr=out, **kwargs)
    return out.getvalue()


class Command(BaseCommand):
    help = 'Prepare the assistant catalog, comparisons and fictional demo stock. Safe to run again.'

    def handle(self, *args, **options):
        pharmacies = {p.name: p for p in Pharmacy.objects.filter(name__in=PHARMACIES)}
        if 'Demo Pharmacy Beirut' not in pharmacies:
            raise CommandError('Run seed_data first: Demo Pharmacy Beirut is missing.')

        files = [DATA / name for name in CATALOG_FILES]
        quiet('import_catalog', *map(str, files), '--apply')
        # Demo ADOL first, so the comparison build below also covers it in one pass.
        quiet('seed_substitution_demo', apply=True)
        quiet('build_alternatives', apply=True, evidence=DATA / 'adol-comparison-evidence.json')
        quiet('build_alternatives', apply=True, sourced_only=True,
              catalog_patches=DATA / 'lebanon-reviewed-label-patches.json',
              evidence_groups=DATA / 'lebanon-reviewed-comparison-groups.json')
        created = self.link_demo_skus(pharmacies)
        summary = sync_inventory_candidates(apply=True)
        self.stdout.write(
            f'Assistant ready: {CatalogProduct.objects.count()} catalog products, '
            f'{created} new demo SKUs, {summary["proposed"]} new inventory candidates.'
        )

    @transaction.atomic
    def link_demo_skus(self, pharmacies):
        created = 0
        products = CatalogProduct.objects.select_for_update().filter(kind='demo', key__in=DEMO_STOCK)
        for index, product in enumerate(sorted(products, key=lambda p: p.key)):
            if product.medicine_id:
                continue  # Already linked: never change its stock.
            barcode = str(BARCODE_BASE + list(DEMO_STOCK).index(product.key))
            if Medicine.objects.filter(barcode=barcode).exists() or Medicine.objects.filter(
                    name__iexact=product.name).exists():
                self.stderr.write(f'Skipped {product.name}: an inventory SKU with that name or barcode exists.')
                continue
            price = usd(product)
            product.medicine = Medicine.objects.create(
                name=product.name, generic_name=product.generic_name[:100], barcode=barcode,
                price=price, cost=(price * Decimal('0.7')).quantize(Decimal('0.01')),
            )
            product.save(update_fields=['medicine'])
            for name, quantity in zip(PHARMACIES, DEMO_STOCK[product.key]):
                if name in pharmacies:
                    # A zero batch records that the pharmacy carries the SKU but is out of it.
                    Stock.objects.create(pharmacy=pharmacies[name], medicine=product.medicine,
                                         quantity=quantity, expiry_date=date.today() + timedelta(days=365))
            created += 1
        return created
