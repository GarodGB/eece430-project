from datetime import date
from decimal import Decimal

from django.db.models import F, OuterRef, Q, Sum
from django.shortcuts import get_object_or_404
from rest_framework.decorators import api_view, permission_classes
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response

from accounts.permissions import IsPharmacyStaff
from inventory.availability import sellable_quantity, with_stock_totals
from inventory.models import Stock

from .alternatives import (
    current_relationship, exclusion_reasons, latest_reviews, missing_fields, product_evidence,
    relationship_prices, review_is_current, unit_basis,
)
from .catalog import compare_prices, normalized, review_is_verified
from .inventory_candidates import inventory_candidates, valid_inventory_candidate
from .models import CatalogAlternative, CatalogNonCarriage, CatalogProduct, InventoryAlternativeCandidate


def availability(products, pharmacy_id):
    medicine_ids = {product.medicine_id for product in products if product.medicine_id}
    confirmations = {
        ('non_carriage', key): reviewed
        for key, reviewed in CatalogNonCarriage.objects.filter(
            pharmacy_id=pharmacy_id, product_id__in=[product.pk for product in products],
        ).values_list('product_id', 'reviewed_at')
    }
    if not medicine_ids:
        return confirmations
    batches = Stock.objects.filter(pharmacy_id=pharmacy_id, medicine_id__in=medicine_ids)
    totals = {row['medicine_id']: row for row in batches.values('medicine_id').annotate(
        physical=Sum('quantity'), expired=Sum('quantity', filter=Q(expiry_date__lt=date.today())),
    )}
    rows = with_stock_totals(
        CatalogProduct.objects.filter(medicine_id__in=medicine_ids), pharmacy_id, OuterRef('medicine_id'),
    ).values_list('medicine_id', 'total_quantity', 'reserved_quantity', 'medicine__price')
    quantities = {
        medicine: {
            'pharmacy_id': pharmacy_id, 'sku_id': medicine, 'verified_link': True,
            'physical_quantity': totals.get(medicine, {}).get('physical', 0),
            'expired_quantity': totals.get(medicine, {}).get('expired') or 0,
            'reserved_quantity': reserved, 'sellable_quantity': sellable_quantity(unexpired, reserved),
            'status': 'in_stock' if unexpired > reserved else 'out_of_stock',
            'has_local_batches': medicine in totals,
            'pos_price': str(price) if medicine in totals else None,
            'pos_currency': 'USD' if medicine in totals else None,
            'last_updated': None,
        }
        for medicine, unexpired, reserved, price in rows
    }
    return confirmations | quantities


def product_data(product, stock, pharmacy_id=None):
    demo = product.kind == CatalogProduct.Kind.DEMO
    inventory = stock.get(product.medicine_id) or {
        'pharmacy_id': pharmacy_id, 'sku_id': None, 'verified_link': False,
        'physical_quantity': None, 'expired_quantity': None, 'reserved_quantity': None,
        'sellable_quantity': None, 'status': 'unknown', 'has_local_batches': False,
        'pos_price': None, 'pos_currency': None, 'last_updated': None,
    }
    non_carriage = stock.get(('non_carriage', product.pk))
    if non_carriage and not inventory['physical_quantity'] and not inventory['reserved_quantity']:
        inventory = {**inventory, 'status': 'not_carried', 'carriage_reviewed_at': non_carriage}
    return {
        'key': product.key,
        'id': product.pk,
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
        'stocked': inventory['has_local_batches'],
        'available_to_sell': inventory['sellable_quantity'],
        'inventory': inventory,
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
        stock = {}
        if mode == 'pharmacy_comparables':
            stock = availability([edge.candidate for edge in edges], pharmacy_id)
        elif mode == 'stocked_comparisons':
            stock = availability([edge.product for edge in edges], pharmacy_id)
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
                stock.get(candidate.medicine_id, {}).get('sellable_quantity')
            ):
                continue
            if mode == 'stocked_comparisons' and not stock.get(product.medicine_id, {}).get('sellable_quantity'):
                continue
            references.setdefault(product.pk, []).append((candidate, comparison))
        products = (products.exclude(pk__in=references) if mode == 'without_comparisons'
                    else products.filter(pk__in=references))
    def summary(product, candidate, comparison, projection):
        return {
            'product': product_data(product, projection, pharmacy_id),
            'missing_fields': missing_fields(product),
            'candidate_count': len(references.get(product.pk, [])) if mode != 'without_comparisons' else 0,
            'approved_count': sum(item['verification'] == 'verified' for _, item in references.get(product.pk, [])),
            **({'candidate': product_data(candidate, projection, pharmacy_id), **comparison} if candidate else {}),
        }

    if mode in ('cheaper_catalog', 'cheapest_catalog', 'pharmacy_comparables'):
        pairs = [(product, candidate, comparison)
                 for product in products for candidate, comparison in references[product.pk]]
        if mode == 'cheapest_catalog':
            # Rank only within the exact currency and price publication, then by unit price.
            pairs.sort(key=lambda pair: (pair[1].currency, str(pair[1].price_date), pair[1].price_source,
                                         pair[1].price / pair[1].pack_quantity, pair[0].key, pair[1].key))
        visible = pairs[start:start + page_size + 1]
    else:
        visible = [(product, None, None) for product in products[start:start + page_size + 1]]
    projection = availability(
        [item for product, candidate, _ in visible[:page_size] for item in (product, candidate) if item], pharmacy_id,
    )
    return {'mode': mode, 'page': page, 'has_more': len(visible) > page_size,
            'entries': [summary(*pair, projection) for pair in visible[:page_size]]}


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
    mode = request.query_params.get('mode', 'all')
    if mode not in ('all', 'stocked', 'documented', 'inventory'):
        raise ValidationError('Unknown catalog view.')
    pharmacy_id = request.user.pharmacy_id
    if mode == 'inventory':
        products = products.filter(medicine_id__in=Stock.objects.filter(
            pharmacy_id=pharmacy_id,
        ).values('medicine_id'))
    elif mode in ('stocked', 'documented'):
        products = products.filter(pk__in=alternative_reference_ids(kind, pharmacy_id, mode == 'stocked'))
    catalog = products
    for term in query.split():
        products = products.filter(
            Q(name__icontains=term) | Q(generic_name__icontains=term) | Q(strength__icontains=term)
            | Q(ingredients__icontains=term) | Q(medicine__barcode__iexact=term) | Q(key__iexact=term),
        )
    start = (page - 1) * 25
    rows = list(products.order_by('name', 'key')[start:start + 26])
    suggestions = []
    if not rows and query and page == 1:
        from .language import brand_suggestions

        names = list(catalog.values_list('name', flat=True).distinct())
        suggestions = brand_suggestions(query.casefold(), (name.casefold() for name in names))
        if suggestions:
            rows = list(catalog.filter(name__in=[name for name in names if name.casefold() in suggestions])
                        .order_by('name', 'key')[:26])
    stock = availability(rows[:25], request.user.pharmacy_id)
    return Response({
        'results': [
            {'id': product.pk, 'key': product.key, 'name': product.name, 'strength': product.strength,
             'form': product.form, 'pack_quantity': product.pack_quantity, 'pack_unit': product.pack_unit,
             'inventory_linked': bool(product.medicine_id),
             'inventory': product_data(product, stock, request.user.pharmacy_id)['inventory']}
            for product in rows[:25]
        ],
        'has_more': len(rows) > 25,
        'suggestions': suggestions,
    })


@api_view(['GET'])
@permission_classes([IsPharmacyStaff])
def catalog_product(request, key):
    product = get_object_or_404(CatalogProduct, key=key)
    action = request.query_params.get('action', 'details')
    candidate = get_object_or_404(CatalogProduct, key=request.query_params.get('other', '')) if action == 'compare' else None
    return Response(catalog_data(product, action, request.user.pharmacy_id, candidate))


def discovered_matches(product):
    if product.kind != CatalogProduct.Kind.SOURCED or missing_fields(product):
        return []
    return [
        (candidate, 'unit_price' if unit_basis(product, candidate) else 'pack')
        for candidate in CatalogProduct.objects.filter(kind=product.kind, ingredients=product.ingredients)
        .exclude(pk=product.pk).order_by('name', 'key')
        if not exclusion_reasons(product, candidate, unit_basis=unit_basis(product, candidate))
    ]


def alternative_reference_ids(kind, pharmacy_id, stocked_only):
    if stocked_only:
        rows = inventory_candidates(InventoryAlternativeCandidate.objects.filter(
            requested_product__kind=kind, comparison__active=True,
        ), pharmacy_id).filter(total_quantity__gt=F('reserved_quantity'))
        reviews = latest_reviews({row.requested_product_id for row in rows})
        return {
            row.requested_product_id for row in rows
            if valid_inventory_candidate(row) and comparison_data(
                row.comparison.product, row.comparison.candidate, row.comparison,
                reviews.get((row.requested_product_id, row.comparison.candidate_id)),
            )['verification'] != 'rejected'
        }
    packages = CatalogProduct.objects.filter(kind=kind)
    complete = list(packages.exclude(comparison_key='')) if kind == CatalogProduct.Kind.SOURCED else []
    possible = {pk for pk in CatalogAlternative.objects.filter(
        product__kind=kind, candidate__kind=kind, active=True,
    ).values_list('product_id', flat=True)}
    if complete:
        possible.update(p.pk for p in complete)
    refs = packages.filter(pk__in=possible)
    return [p.pk for p in refs if any(
        row['category'] != 'packaging'
        for row in substitution_data(p, pharmacy_id)['results']
    )]


def substitution_data(product, pharmacy_id):
    edges = list(product.comparison_candidates.select_related('candidate'))
    reviews = latest_reviews([product.pk])
    represented = {edge.candidate_id for edge in edges}
    candidates = [
        (edge.candidate, comparison_data(product, edge.candidate, edge, reviews.get((product.pk, edge.candidate_id))))
        for edge in edges if current_relationship(edge, product, edge.candidate)
    ]
    for candidate, basis in discovered_matches(product):
        if candidate.pk in represented or (product.pk, candidate.pk) in reviews:
            continue
        price, reason = relationship_prices(product, candidate, basis)
        candidates.append((candidate, {
            'match': {'basis': basis, 'reason': 'Documented ingredient forms and strengths, route, dosage form and release match.',
                      'origin': 'catalog_discovery', 'sources': [product_evidence(product), product_evidence(candidate)]},
            'comparison': price, 'comparison_reason': reason, 'verification': 'unverified', 'evidence': None,
        }))
    stock = availability([product, *(candidate for candidate, _ in candidates)], pharmacy_id)
    results = []
    for candidate, comparison in candidates:
        if comparison['verification'] == 'rejected':
            continue
        packaging = (normalized(product.name) == normalized(candidate.name)
                     and bool(product.manufacturer) and normalized(product.manufacturer) == normalized(candidate.manufacturer)
                     and comparison['match']['basis'] == 'unit_price')
        results.append({
            'product': product_data(candidate, stock, pharmacy_id), **comparison,
            'category': 'packaging' if packaging else 'regulator_lead' if comparison['match']['basis'] == 'regulator_listing'
            else comparison['verification'],
        })
    results.sort(key=lambda item: (item['category'] == 'packaging', not item['product']['available_to_sell'],
                                   item['verification'] != 'verified', item['product']['name'], item['product']['key']))
    return {'product': product_data(product, stock, pharmacy_id), 'results': results[:25],
            'candidate_count': len(results), 'missing_fields': missing_fields(product)}


def inventory_substitution_data(product, pharmacy_id):
    rows = [
        row for row in inventory_candidates(InventoryAlternativeCandidate.objects.filter(
            requested_product=product, comparison__active=True,
        ), pharmacy_id) if valid_inventory_candidate(row)
    ]
    reviews = latest_reviews([product.pk]) if rows else {}
    projection = availability([product, *(row.comparison.candidate for row in rows)], pharmacy_id)
    results = []
    for row in rows:
        package = row.comparison.candidate
        comparison = comparison_data(product, package, row.comparison, reviews.get((product.pk, package.pk)))
        if comparison['verification'] == 'rejected':
            continue
        details = product_data(package, projection, pharmacy_id)
        quantity = sellable_quantity(row.total_quantity, row.reserved_quantity)
        details['available_to_sell'] = quantity
        details['inventory'].update(
            sellable_quantity=quantity, reserved_quantity=row.reserved_quantity,
            status='in_stock' if quantity else details['inventory']['status'],
            pos_price=str(row.candidate.price), pos_currency='USD',
        )
        details.update(name=row.candidate.name, catalog_name=package.name)
        results.append({
            'product': details, **comparison, 'inventory_candidate_id': row.pk,
            'category': 'regulator_lead' if comparison['match']['basis'] == 'regulator_listing'
            else comparison['verification'],
        })
    results.sort(key=lambda item: (not item['product']['available_to_sell'], item['verification'] != 'verified',
                                   item['product']['name'], item['product']['key']))
    return {'product': product_data(product, projection, pharmacy_id), 'results': results[:25],
            'candidate_count': len(results), 'missing_fields': missing_fields(product)}


def catalog_data(product, action, pharmacy_id, candidate=None):
    if action == 'inventory_substitutions':
        return inventory_substitution_data(product, pharmacy_id)
    if action == 'substitutions':
        return substitution_data(product, pharmacy_id)
    if action == 'compare':
        if candidate.pk == product.pk:
            raise ValidationError('Choose two different products.')
        stock = availability([product, candidate], pharmacy_id)
        relationship = product.comparison_candidates.filter(candidate=candidate, active=True).first()
        review = latest_reviews([product.pk]).get((product.pk, candidate.pk))
        return {
            'product': product_data(product, stock, pharmacy_id),
            'candidate': product_data(candidate, stock, pharmacy_id),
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
        details = product_data(candidate, stock, pharmacy_id)
        comparison = comparison_data(product, candidate, edge, reviews.get((product.pk, candidate.pk)))
        price = comparison['comparison']
        if action in ('alternatives', 'available') and comparison['verification'] == 'rejected':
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
        if action == 'available' and not details['available_to_sell']:
            excluded.append({'name': candidate.name, 'strength': candidate.strength,
                             'pack_quantity': candidate.pack_quantity, 'pack_unit': candidate.pack_unit,
                             'stock_status': 'unknown' if not candidate.medicine_id else 'no sellable stock',
                             'verification': comparison['verification'], 'reasons': ['No confirmed sellable quantity.']})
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
        'product': product_data(product, stock, pharmacy_id),
        'results': results,
        'exclusions': excluded,
        'has_comparison_data': not missing_fields(product),
        'missing_fields': missing_fields(product),
    }
