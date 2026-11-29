import hashlib
import json
from decimal import Decimal, ROUND_HALF_UP

from .models import CatalogProduct


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def normalized(value):
    return ' '.join(value.casefold().split())


def product_identity(product):
    return digest([
        product.kind, normalized(product.jurisdiction), normalized(product.name),
        normalized(product.generic_name) if not product.ingredients else product.ingredients,
        normalized(product.strength) if not product.ingredients else '',
        normalized(product.form), normalized(product.route), normalized(product.release),
        product.pack_quantity, normalized(product.pack_unit), normalized(product.manufacturer),
        normalized(product.presentation) if not product.pack_quantity else '',
    ])


def comparison_key(product):
    attributes = (
        product.jurisdiction, product.form, product.route, product.release, product.pack_unit,
    )
    if not (product.ingredients and product.pack_quantity and all(attributes)):
        return ''
    return digest([product.kind, product.ingredients, product.pack_quantity, *map(normalized, attributes)])


def review_signature(product):
    return digest([product.key, product_identity(product), product.comparison_key,
                   product.source_url, product.label_url, product.prescription])


def review_is_verified(review, product, candidate):
    return bool(
        review and review.approved and review.reviewer_id and review.reviewed_on
        and review.evidence_url and review.evidence_reference.strip()
        and product.kind == candidate.kind == CatalogProduct.Kind.SOURCED
        and product.comparison_key and product.comparison_key == candidate.comparison_key
        and review.product_signature == review_signature(product)
        and review.candidate_signature == review_signature(candidate)
    )


def compare_prices(product, candidate):
    if not product.comparison_key or product.comparison_key != candidate.comparison_key:
        return None, 'A matching ingredient, strength, formulation, route, release and pack is required.'
    if not (
        product.price and candidate.price and product.currency
        and product.currency == candidate.currency
        and (product.kind == CatalogProduct.Kind.DEMO or (
            product.price_source and product.price_source == candidate.price_source
            and product.price_date and product.price_date == candidate.price_date
        ))
    ):
        return None, 'Prices must use the same currency and documented pricing snapshot.'
    difference = product.price - candidate.price
    percentage = (difference * 100 / product.price).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    return {'difference': str(difference), 'percent': str(percentage), 'currency': product.currency}, ''
