from collections import Counter, defaultdict
from decimal import Decimal, ROUND_HALF_UP
from itertools import permutations
from urllib.parse import urlsplit

from django.core.exceptions import ValidationError
from django.db import connection, transaction

from .catalog import compare_prices, comparison_key, digest, normalized, review_is_verified, review_signature
from .models import CatalogAlternative, CatalogProduct, SubstitutionReview


MATCH_FIELDS = ('ingredients', 'form', 'route', 'release', 'pack_quantity', 'pack_unit', 'jurisdiction')
REASON = 'Recorded active ingredients, strengths, dosage form, route, release and pack match.'
PACK_REASON = 'Recorded ingredient strength, dosage form, route and release match. Pack quantities differ.'
SOLID_FORMS = {'tablet', 'tablet, film coated', 'caplet', 'caplet, film coated'}
COUNTABLE_UNITS = {'tablets', 'caplets', 'capsules', 'suppositories'}


def missing_fields(product):
    fields = [field for field in MATCH_FIELDS if not getattr(product, field)]
    if product.kind == CatalogProduct.Kind.SOURCED:
        fields.extend(field for field in ('source_url', 'verified_on') if not getattr(product, field))
    return fields


def specifications(product):
    return {field: getattr(product, field) for field in MATCH_FIELDS}


def product_evidence(product):
    return {
        'product_key': product.key, 'source_url': product.source_url,
        'verified_on': product.verified_on.isoformat() if product.verified_on else None,
        'label_url': product.label_url,
        'label_verified_on': product.label_verified_on.isoformat() if product.label_verified_on else None,
    }


def exclusion_reasons(product, candidate, *, unit_basis=False):
    reasons = []
    if product.kind != candidate.kind:
        reasons.append('Catalog types differ.')
    for field in MATCH_FIELDS:
        if unit_basis and field == 'pack_quantity':
            continue
        first, second = getattr(product, field), getattr(candidate, field)
        if not first or not second:
            reasons.append(f'{field.replace("_", " ").capitalize()} is missing.')
        elif isinstance(first, str) and isinstance(second, str):
            if normalized(first) != normalized(second):
                reasons.append(f'{field.replace("_", " ").capitalize()} differs.')
        elif first != second:
            reasons.append(f'{field.replace("_", " ").capitalize()} differs.')
    if {'source_url', 'verified_on'}.intersection(missing_fields(product) + missing_fields(candidate)):
        reasons.append('A sourced product is missing specification evidence.')
    return reasons


def unit_basis(product, candidate):
    return (product.kind == candidate.kind == CatalogProduct.Kind.SOURCED
            and product.pack_quantity and candidate.pack_quantity
            and product.pack_quantity != candidate.pack_quantity and normalized(product.pack_unit) in COUNTABLE_UNITS)


def official_listing(url):
    try:
        parsed = urlsplit(url)
        return (parsed.scheme == 'https' and not parsed.username and not parsed.password
                and parsed.hostname in {'moph.gov.lb', 'www.moph.gov.lb', 'sfda.gov.sa', 'www.sfda.gov.sa'})
    except ValueError:
        return False


def relationship_fields(product, candidate, *, source_lead=False):
    if product.key == candidate.key:
        raise ValidationError('Select distinct packages with matching documented specifications.')
    snapshot = specifications(product)
    if source_lead:
        if not (
            product.kind == candidate.kind == CatalogProduct.Kind.SOURCED
            and product.ingredients and product.ingredients == candidate.ingredients
            and normalized(product.jurisdiction) == normalized(candidate.jurisdiction)
            and all(
                normalized(item.route) == 'oral' and normalized(item.form) in SOLID_FORMS
                and normalized(item.pack_unit) in {'tablets', 'caplets'} and item.pack_quantity
                and normalized(item.release) in {'', 'immediate release'}
                and item.source_url and item.verified_on
                for item in (product, candidate)
            )
        ):
            raise ValidationError('A regulator-listed lead must be a sourced oral solid with the same ingredients and strength.')
        snapshot = {'basis': 'regulator_listing', 'reference': snapshot, 'candidate': specifications(candidate)}
    elif unit_basis(product, candidate) and not exclusion_reasons(product, candidate, unit_basis=True):
        snapshot = {'basis': 'unit_price', 'reference': snapshot, 'candidate': specifications(candidate)}
    elif not comparison_key(product) or exclusion_reasons(product, candidate):
        raise ValidationError('Select distinct packages with matching documented specifications.')
    return {
        'specifications': snapshot,
        'evidence': [product_evidence(product), product_evidence(candidate)],
    }


def current_relationship(relationship, product, candidate):
    if not relationship or not relationship.active:
        return False
    try:
        source_lead = relationship.specifications.get('basis') == 'regulator_listing'
        if source_lead and not (official_listing(relationship.evidence_url) and relationship.evidence_reference):
            return False
        values = relationship_fields(product, candidate, source_lead=source_lead)
    except ValidationError:
        return False
    return all(getattr(relationship, field) == value for field, value in values.items())


def comparison_group(product):
    if product.kind == 'sourced' and normalized(product.pack_unit) in COUNTABLE_UNITS:
        fields = specifications(product)
        del fields['pack_quantity']
        return digest([product.kind, {key: normalized(value) if isinstance(value, str) else value
                                      for key, value in fields.items()}])
    return comparison_key(product)


def relationship_prices(product, candidate, basis):
    if basis == 'regulator_listing':
        return None, 'Release type and exact formulation equivalence are not established for these local packs. Savings are withheld.'
    if basis != 'unit_price':
        return compare_prices(product, candidate)
    if not (product.price and candidate.price and product.currency and product.currency == candidate.currency
            and product.price_source and product.price_source == candidate.price_source
            and product.price_date and product.price_date == candidate.price_date):
        return None, 'Unit prices require the same currency and published pricing snapshot.'
    reference = product.price / product.pack_quantity
    other = candidate.price / candidate.pack_quantity
    difference = reference - other

    def money(amount):
        return str(amount.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP))

    return {
        'basis': 'unit', 'unit': product.pack_unit, 'currency': product.currency,
        'reference_quantity': product.pack_quantity, 'candidate_quantity': candidate.pack_quantity,
        'reference_unit_price': money(reference), 'candidate_unit_price': money(other),
        'difference': money(difference), 'percent': money(difference * 100 / reference),
        'lower_price': product.price * candidate.pack_quantity > candidate.price * product.pack_quantity,
    }, ''


def latest_reviews(product_ids=None):
    queryset = SubstitutionReview.objects.defer('recorded_at').order_by('-pk')
    if product_ids is not None:
        queryset = queryset.filter(product_id__in=product_ids)
    latest = {}
    for review in queryset:
        latest.setdefault((review.product_id, review.candidate_id), review)
    return latest


def lock_catalog():
    if connection.vendor == 'postgresql':
        with connection.cursor() as cursor:
            cursor.execute('LOCK TABLE assistant_catalogproduct IN SHARE ROW EXCLUSIVE MODE')
            cursor.execute('LOCK TABLE assistant_catalogalternative IN SHARE ROW EXCLUSIVE MODE')


def synchronize(products, *, apply=False, references=(), sourced_only=False):
    """Compute the desired graph once per maintenance run; requests read stored edges."""
    table_exists = CatalogAlternative._meta.db_table in connection.introspection.table_names()
    if apply and not table_exists:
        raise ValidationError('Migrate assistant before applying comparisons.')
    queryset = CatalogAlternative.objects.select_related('product', 'candidate')
    if sourced_only:
        queryset = queryset.filter(product__kind=CatalogProduct.Kind.SOURCED,
                                   candidate__kind=CatalogProduct.Kind.SOURCED)
    existing = {
        (item.product.key, item.candidate.key): item
        for item in queryset
    } if table_exists else {}
    reviews = latest_reviews()
    groups = defaultdict(list)
    missing = Counter()
    products = {product.key: product for product in products}
    for product in products.values():
        fields = missing_fields(product)
        if product.kind == 'sourced':
            missing.update(fields)
        if not fields and comparison_key(product):
            groups[comparison_group(product)].append(product)

    summary = Counter({
        'products_inspected': len(products),
        'products_with_complete_comparison_data': sum(map(len, groups.values())),
        'complete_sourced_products': sum(p.kind == 'sourced' for group in groups.values() for p in group),
        **dict.fromkeys(('new_relationships', 'retained_relationships', 'refresh_relationships',
                        'stale_relationships', 'inactive_relationships', 'sourced_relationships',
                        'demo_relationships', 'verified', 'unverified', 'rejected',
                        'relationships_requiring_manual_review', 'lower_priced_sourced_relationships',
                        'regulator_listed_leads'), 0),
    })
    seen = set()
    sourced_pairs = []
    pairs = {(a.key, b.key): None for group in groups.values() for a, b in permutations(group, 2)}
    for pair, item in existing.items():
        if item.specifications.get('basis') == 'regulator_listing' and pair not in pairs:
            pairs[pair] = {'evidence_url': item.evidence_url, 'evidence_reference': item.evidence_reference}
    for item in references:
        pair = (item['product'], item['candidate'])
        if pair not in pairs or pairs[pair] is not None:
            pairs[pair] = {'evidence_url': item['evidence_url'], 'evidence_reference': item['evidence_reference']}
    explicit_pairs = {(item['product'], item['candidate']) for item in references}
    for pair, reference in sorted(pairs.items()):
        if not all(key in products for key in pair):
            raise ValidationError(f'Unknown catalog package in evidence pair: {pair}')
        product, candidate = (products[key] for key in pair)
        pair = (product.key, candidate.key)
        prior = existing.get(pair)
        try:
            values = relationship_fields(product, candidate, source_lead=bool(reference))
        except ValidationError:
            if pair in explicit_pairs or not reference:
                raise
            continue
        seen.add(pair)
        if prior and not prior.active:
            summary['inactive_relationships'] += 1
            continue
        basis = values['specifications'].get('basis')
        reason = PACK_REASON if basis == 'unit_price' else REASON
        if reference:
            reason = ('A regulator lists these named products in the same group. Local package records agree on active '
                      'ingredients, strength and route. Release equivalence and local substitution approval remain unverified.')
            values.update(reference)
        if prior:
            summary['retained_relationships'] += 1
            changed = any(getattr(prior, field) != value for field, value in values.items())
            if changed:
                summary['refresh_relationships'] += 1
                if apply:
                    for field, value in values.items():
                        setattr(prior, field, value)
                    if prior.origin == CatalogAlternative.Origin.GENERATED or reference:
                        prior.reason = reason
                    prior.save(update_fields=[*values, 'reason', 'updated_at'])
        else:
            summary['new_relationships'] += 1
            if apply:
                CatalogAlternative.objects.create(
                    product=product, candidate=candidate,
                    origin=CatalogAlternative.Origin.MANUAL if reference else CatalogAlternative.Origin.GENERATED,
                    reason=reason, **values,
                )
        if product.kind == 'demo':
            summary['demo_relationships'] += 1
            continue
        summary['sourced_relationships'] += 1
        summary['regulator_listed_leads'] += bool(reference)
        comparison, _ = relationship_prices(product, candidate, basis)
        cheaper = bool(comparison and comparison.get('lower_price', product.price > candidate.price))
        summary['lower_priced_sourced_relationships'] += cheaper
        review = reviews.get((product.pk, candidate.pk))
        verified = not basis and review_is_verified(review, product, candidate)
        rejected = bool(review and not review.approved and
                        review_is_current(review, product, candidate))
        status = 'verified' if verified else 'rejected' if rejected else 'unverified'
        summary[status] += 1
        summary['relationships_requiring_manual_review'] += status == 'unverified'
        sourced_pairs.append({'product': product.key, 'candidate': candidate.key,
                             'status': status, 'lower_price': cheaper, 'basis': basis or 'pack'})

    summary['stale_relationships'] = sum(item.active for pair, item in existing.items() if pair not in seen)
    summary['inactive_relationships'] += sum(not item.active for pair, item in existing.items() if pair not in seen)
    return dict(summary, sourced_missing_fields=dict(missing), sourced_pairs=sourced_pairs,
                relationship_table_exists=table_exists)


def review_is_current(review, product, candidate):
    return (review.product_signature == review_signature(product)
            and review.candidate_signature == review_signature(candidate))


@transaction.atomic
def build_alternatives(*, apply=False, prepared=(), references=(), provenance_only=False, sourced_only=False):
    from .catalog_import import plan_import

    if apply and CatalogAlternative._meta.db_table in connection.introspection.table_names():
        lock_catalog()
    provenance_changes = {}
    if provenance_only:
        originals = CatalogProduct.objects.in_bulk([product.key for product, _ in prepared], field_name='key')
        for product, barcode in prepared:
            prior = originals.get(product.key)
            if not prior or barcode or prior.kind != CatalogProduct.Kind.SOURCED:
                raise ValidationError(f'{product.key}: provenance refresh requires an existing sourced package.')
            fields = [
                field.attname for field in CatalogProduct._meta.concrete_fields
                if not field.primary_key and field.name not in ('medicine', 'imported_at')
                and getattr(product, field.attname) != getattr(prior, field.attname)
            ]
            if set(fields) - {'source_url', 'verified_on'}:
                raise ValidationError(f'{product.key}: provenance refresh would alter other fields: {fields}.')
            if fields:
                provenance_changes[product.key] = fields
    refresh = plan_import(prepared, apply=apply) if prepared else None
    products = {product.key: product for product in CatalogProduct.objects.all()}
    if not apply:
        for product, _ in prepared:
            prior = products.get(product.key)
            product.pk = prior.pk if prior else None
            product.medicine_id = prior.medicine_id if prior else None
            products[product.key] = product
    scope = [product for product in products.values()
             if not sourced_only or product.kind == CatalogProduct.Kind.SOURCED]
    summary = synchronize(scope, apply=apply, references=references, sourced_only=sourced_only)
    if refresh is not None:
        summary['catalog_refresh'] = refresh
    if provenance_only:
        summary['provenance_changes'] = provenance_changes
    return summary
