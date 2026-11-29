from decimal import Decimal

from django.db.models import Q
from django.shortcuts import get_object_or_404
from rest_framework.decorators import api_view, permission_classes
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response

from accounts.permissions import IsPharmacyStaff
from inventory.availability import sellable_quantity, with_availability
from inventory.models import Stock

from .alternatives import (
    current_relationship, exclusion_reasons, latest_reviews, missing_fields, relationship_prices, review_is_current,
)
from .catalog import compare_prices, review_is_verified
from .models import CatalogAlternative, CatalogProduct


def availability(products, pharmacy_id):
    medicine_ids = {product.medicine_id for product in products if product.medicine_id}
    if not medicine_ids:
        return {}
    rows = with_availability(Stock.objects.filter(
        pharmacy_id=pharmacy_id, medicine_id__in=medicine_ids,
    )).order_by().values_list('medicine_id', 'total_quantity', 'reserved_quantity').distinct()
    return {medicine: sellable_quantity(physical, reserved) for medicine, physical, reserved in rows}


def product_data(product, stock):
    demo = product.kind == CatalogProduct.Kind.DEMO
    stocked = product.medicine_id in stock
    return {
        'key': product.key,
        'kind': product.kind,
        'name': product.name,
        'generic_name': product.generic_name,
        'ingredients': product.ingredients,
        'strength': product.strength,
        'form': product.form,
        'route': product.route,
        'release': product.release,
        'pack_quantity': product.pack_quantity,
        'pack_unit': product.pack_unit,
        'presentation': product.presentation,
        'manufacturer': product.manufacturer,
        'description': product.description,
        'uses': product.uses,
        'side_effects': product.side_effects,
        'warnings': product.warnings,
        'prescription': product.prescription,
        'jurisdiction': product.jurisdiction,
        'source_url': product.source_url,
        'verified_on': product.verified_on,
        'label_url': product.label_url,
        'label_jurisdiction': product.label_jurisdiction,
        'label_verified_on': product.label_verified_on,
        'price': str(product.price) if product.price is not None else None,
        'currency': product.currency,
        'price_source': product.price_source,
        'price_date': product.price_date,
        'inventory_linked': bool(product.medicine_id),
        'stocked': stocked,
        'available_to_sell': stock.get(product.medicine_id, 0) if product.medicine_id else None,
        'simulated_available': product.demo_quantity if demo else None,
    }


def comparison_data(product, candidate, relationship, review):
    current = current_relationship(relationship, product, candidate)
    basis = relationship.specifications.get('basis') if current else None
    comparison, reason = relationship_prices(product, candidate, basis) if current else compare_prices(product, candidate)
    verified = current and not basis and review_is_verified(review, product, candidate)
    rejected = current and review and not review.approved and review_is_current(review, product, candidate)
    exclusions = exclusion_reasons(product, candidate, unit_basis=basis == 'unit_price')
    if basis == 'regulator_listing':
        exclusions = []
    if not exclusions and not current:
        exclusions.append('There is no current saved comparison for this pair.')
    return {
        'comparison': comparison if current else None,
        'comparison_reason': reason,
        'exclusion_reasons': exclusions,
        'match': {
            'reason': relationship.reason, 'origin': relationship.origin, 'sources': relationship.evidence,
            'evidence_url': relationship.evidence_url, 'evidence_reference': relationship.evidence_reference,
            'basis': basis or 'pack',
        } if current else None,
        'verification': 'demo' if product.kind == candidate.kind == 'demo' else
                        'verified' if verified else 'rejected' if rejected else 'unverified',
        'evidence': {
            'url': review.evidence_url, 'reference': review.evidence_reference,
            'reviewed_on': review.reviewed_on,
        } if verified or rejected else None,
    }


def catalog_overview(kind, mode, pharmacy_id, page, ingredient='', strength=None, query=''):
    """Return a bounded page of packages and live, validated comparison summaries."""
    products = CatalogProduct.objects.filter(kind=kind).order_by('name', 'key')
    page_size = 10
    start = (page - 1) * page_size
    if mode == 'ingredient_search':
        products = products.filter(ingredients__icontains=ingredient)
        products = [product for product in products.iterator() if any(
            component['name'].casefold() == ingredient and
            (strength is None or (Decimal(component['amount']), component['unit'].casefold()) == strength)
            for component in product.ingredients
        )]
    elif mode == 'product_search':
        for term in query.split():
            products = products.filter(Q(name__icontains=term) | Q(generic_name__icontains=term))
    references = {}
    if mode not in ('ingredient_search', 'product_search'):
        edges = list(CatalogAlternative.objects.filter(active=True, product__kind=kind, candidate__kind=kind)
                     .select_related('product', 'candidate').order_by('candidate__name', 'candidate__key'))
        reviews = latest_reviews({edge.product_id for edge in edges})
        stock = (availability([edge.candidate for edge in edges], pharmacy_id)
                 if mode == 'pharmacy_comparables' else {})
        for edge in edges:
            product, candidate = edge.product, edge.candidate
            comparison = comparison_data(product, candidate, edge, reviews.get((product.pk, candidate.pk)))
            if not comparison['match'] or comparison['verification'] == 'rejected':
                continue
            price = comparison['comparison']
            if mode in ('cheaper_catalog', 'cheapest_catalog') and (
                not price or not price.get('lower_price', Decimal(price['difference']) > 0)
            ):
                continue
            if mode == 'pharmacy_comparables' and not (
                stock.get(candidate.medicine_id, 0) if kind == 'sourced' else candidate.demo_quantity
            ):
                continue
            references.setdefault(product.pk, []).append((candidate, comparison))
        products = (products.exclude(pk__in=references) if mode == 'without_comparisons'
                    else products.filter(pk__in=references))
    def summary(product, candidate=None, comparison=None):
        return {
            'product': product_data(product, {}), 'missing_fields': missing_fields(product),
            'candidate_count': len(references.get(product.pk, [])) if mode != 'without_comparisons' else 0,
            'approved_count': sum(item['verification'] == 'verified' for _, item in references.get(product.pk, [])),
            **({'candidate': product_data(candidate, stock), **comparison} if candidate else {}),
        }

    if mode in ('cheaper_catalog', 'cheapest_catalog', 'pharmacy_comparables'):
        pairs = [(product, candidate, comparison)
                 for product in products for candidate, comparison in references[product.pk]]
        if mode == 'cheapest_catalog':
            # Rank only within the exact currency and price publication, then by unit price.
            pairs.sort(key=lambda pair: (pair[1].currency, str(pair[1].price_date), pair[1].price_source,
                                         pair[1].price / pair[1].pack_quantity, pair[0].key, pair[1].key))
        rows = [summary(*pair) for pair in pairs[start:start + page_size + 1]]
    else:
        rows = [summary(product) for product in products[start:start + page_size + 1]]
    return {'mode': mode, 'page': page, 'has_more': len(rows) > page_size, 'entries': rows[:page_size]}


@api_view(['GET'])
@permission_classes([IsPharmacyStaff])
def catalog_search(request):
    query = request.query_params.get('q', '').strip()
    kind = request.query_params.get('kind', CatalogProduct.Kind.SOURCED)
    if kind not in CatalogProduct.Kind.values or len(query) > 120:
        raise ValidationError('Choose a catalog and enter up to 120 search characters.')
    try:
        page = int(request.query_params.get('page', '1'))
        if not 1 <= page <= 10000:
            raise ValueError
    except ValueError as exc:
        raise ValidationError('Enter a valid page number.') from exc
    products = CatalogProduct.objects.filter(kind=kind)
    for term in query.split():
        products = products.filter(
            Q(name__icontains=term) | Q(generic_name__icontains=term) | Q(strength__icontains=term)
            | Q(ingredients__icontains=term) | Q(medicine__barcode__iexact=term),
        )
    start = (page - 1) * 25
    rows = list(products.order_by('name', 'key')[start:start + 26])
    return Response({
        'results': [
            {'key': product.key, 'name': product.name, 'strength': product.strength,
             'form': product.form, 'pack_quantity': product.pack_quantity, 'pack_unit': product.pack_unit,
             'inventory_linked': bool(product.medicine_id)}
            for product in rows[:25]
        ],
        'has_more': len(rows) > 25,
    })


@api_view(['GET'])
@permission_classes([IsPharmacyStaff])
def catalog_product(request, key):
    product = get_object_or_404(CatalogProduct, key=key)
    action = request.query_params.get('action', 'details')
    candidate = get_object_or_404(CatalogProduct, key=request.query_params.get('other', '')) if action == 'compare' else None
    return Response(catalog_data(product, action, request.user.pharmacy_id, candidate))


def catalog_data(product, action, pharmacy_id, candidate=None):
    if action == 'compare':
        if candidate.pk == product.pk:
            raise ValidationError('Choose two different products.')
        stock = availability([product, candidate], pharmacy_id)
        relationship = product.comparison_candidates.filter(candidate=candidate, active=True).first()
        review = latest_reviews([product.pk]).get((product.pk, candidate.pk))
        return {
            'product': product_data(product, stock),
            'candidate': product_data(candidate, stock),
            **comparison_data(product, candidate, relationship, review),
        }
    if action not in ('details', 'cheaper', 'available', 'alternatives'):
        raise ValidationError('Unknown assistant action.')
    relationships = list(product.comparison_candidates.filter(active=True).select_related('candidate')
                         .order_by('candidate__price', 'candidate__name', 'candidate__key'))
    reviews = latest_reviews([product.pk]) if relationships else {}
    stock = availability([product, *(edge.candidate for edge in relationships)], pharmacy_id)
    results, excluded = [], []
    considered = set()
    for edge in relationships:
        candidate = edge.candidate
        considered.add(candidate.pk)
        if not current_relationship(edge, product, candidate):
            excluded.append({'name': candidate.name, 'reasons': ['Saved comparison needs a source refresh.']})
            continue
        details = product_data(candidate, stock)
        comparison = comparison_data(product, candidate, edge, reviews.get((product.pk, candidate.pk)))
        price = comparison['comparison']
        if action == 'alternatives' and comparison['verification'] == 'rejected':
            excluded.append({'name': candidate.name, 'reasons': ['A pharmacist rejected substitution.']})
            continue
        if action in ('details', 'cheaper') and (
            not price or not price.get('lower_price', Decimal(price['difference']) > 0)
        ):
            excluded.append({'name': candidate.name, 'reasons': [
                comparison['comparison_reason'] or (
                    'The published unit price is not lower.' if price and price.get('basis') == 'unit'
                    else 'The published pack price is not lower.'
                ),
            ]})
            continue
        if action == 'available' and not (details['available_to_sell'] or details['simulated_available']):
            excluded.append({'name': candidate.name, 'reasons': ['No confirmed sellable quantity.']})
            continue
        results.append({'product': details, **comparison})
    if action in ('cheaper', 'alternatives') and product.generic_name:
        related = CatalogProduct.objects.filter(
            kind=product.kind, generic_name__iexact=product.generic_name,
        ).exclude(pk__in=considered | {product.pk}).order_by('name', 'key')[:10]
        for candidate in related:
            reasons = exclusion_reasons(product, candidate)
            excluded.append({'name': candidate.name, 'reasons': reasons or ['No active saved comparison.']})
    if action in ('cheaper', 'alternatives'):
        def ranking(item):
            candidate = item['product']
            price = item['comparison']
            if not price:
                return True, Decimal(0), candidate['name'], candidate['key']
            return False, Decimal(candidate['price']) / candidate['pack_quantity'], candidate['name'], candidate['key']

        results.sort(key=ranking)
    return {
        'product': product_data(product, stock),
        'results': results,
        'exclusions': excluded,
        'has_comparison_data': not missing_fields(product),
        'missing_fields': missing_fields(product),
    }
