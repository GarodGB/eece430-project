from django.db import transaction
from django.db.models import OuterRef

from inventory.availability import with_stock_totals
from inventory.models import Stock

from .alternatives import current_relationship
from .catalog import normalized
from .models import CatalogAlternative, InventoryAlternativeCandidate


def supports_inventory_candidate(edge):
    package = edge.candidate
    if not package.medicine_id or edge.product.medicine_id == package.medicine_id:
        return False
    if (edge.specifications.get('basis') == 'unit_price' and edge.product.manufacturer
            and normalized(edge.product.name) == normalized(package.name)
            and normalized(edge.product.manufacturer) == normalized(package.manufacturer)):
        return False
    return current_relationship(edge, edge.product, package)


def valid_inventory_candidate(row):
    return (row.requested_product_id == row.comparison.product_id
            and row.candidate_id == row.comparison.candidate.medicine_id
            and supports_inventory_candidate(row.comparison))


def inventory_candidates(queryset, pharmacy_id):
    rows = queryset.filter(pharmacy_id=pharmacy_id).select_related(
        'comparison__product', 'comparison__candidate', 'candidate', 'pharmacy',
    )
    return with_stock_totals(rows, pharmacy_id, OuterRef('candidate_id'))


@transaction.atomic
def sync_inventory_candidates(*, apply=False):
    edges = list(CatalogAlternative.objects.filter(active=True, candidate__medicine__isnull=False)
                 .select_related('product', 'candidate'))
    locations = {}
    stock = Stock.objects.filter(medicine_id__in={edge.candidate.medicine_id for edge in edges})
    for sku, pharmacy in stock.order_by().values_list('medicine_id', 'pharmacy_id').distinct():
        locations.setdefault(sku, set()).add(pharmacy)
    existing = {
        (row.pharmacy_id, row.requested_product_id, row.candidate_id): row.comparison_id
        for row in InventoryAlternativeCandidate.objects.all()
    }
    proposed = []
    retained = 0
    for edge in edges:
        if not supports_inventory_candidate(edge):
            continue
        sku = edge.candidate.medicine_id
        for pharmacy in locations.get(sku, ()):
            key = (pharmacy, edge.product_id, sku)
            if key in existing:
                retained += existing[key] == edge.pk
                continue
            proposed.append(InventoryAlternativeCandidate(
                pharmacy_id=pharmacy, requested_product_id=edge.product_id, candidate_id=sku, comparison=edge,
            ))
    if apply:
        InventoryAlternativeCandidate.objects.bulk_create(proposed, ignore_conflicts=True)
    return {
        'proposed': len(proposed), 'retained': retained,
        'synthetic': sum(row.comparison.product.kind == 'demo' for row in proposed),
        'sourced': sum(row.comparison.product.kind == 'sourced' for row in proposed),
    }
