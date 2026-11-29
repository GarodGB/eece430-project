import csv
import json
import re
from collections import defaultdict
from datetime import date
from decimal import Decimal, InvalidOperation
from itertools import combinations

from django.core.exceptions import ValidationError
from django.db import connection, transaction
from rest_framework import serializers

from inventory.models import Medicine

from .catalog import comparison_key, compare_prices, normalized, product_identity
from .models import CatalogProduct


class IngredientInput(serializers.Serializer):
    name = serializers.CharField(max_length=160)
    amount = serializers.DecimalField(max_digits=18, decimal_places=8, min_value=Decimal('0.00000001'))
    unit = serializers.CharField(max_length=36)


class ProductInput(serializers.ModelSerializer):
    ingredients = IngredientInput(many=True, required=False)
    inventory_barcode = serializers.RegexField(r'^\d+$', max_length=50, required=False)
    price = serializers.DecimalField(
        max_digits=14, decimal_places=2, min_value=Decimal('0.01'), required=False, allow_null=True,
    )

    class Meta:
        model = CatalogProduct
        exclude = ('identity', 'comparison_key', 'imported_at', 'medicine')
        extra_kwargs = {'key': {'validators': []}}

    def to_internal_value(self, data):
        if not isinstance(data, dict):
            raise serializers.ValidationError('Expected a product object.')
        unknown = set(data) - set(self.fields)
        if unknown:
            raise serializers.ValidationError(f'Unknown fields: {", ".join(sorted(unknown))}')
        return super().to_internal_value(data)

    def validate_ingredients(self, values):
        result = []
        names = set()
        for value in values:
            name = normalized(value['name'])
            unit = normalized(value['unit'])
            if name in names or not re.fullmatch(r'[a-zµμ%]+(?:/[a-zµμ]+)?', unit):
                raise serializers.ValidationError('Use unique ingredient names and explicit strength units.')
            names.add(name)
            amount = value['amount']
            # Convert only unambiguous mass units, including mass per mL.
            mass, separator, denominator = unit.partition('/')
            if mass in {'g', 'mg', 'mcg', 'µg', 'μg'} and denominator in {'', 'ml'}:
                amount *= {'g': Decimal('1000'), 'mg': Decimal('1'),
                           'mcg': Decimal('0.001'), 'µg': Decimal('0.001'), 'μg': Decimal('0.001')}[mass]
                unit = f'mg{separator}{denominator}'
            result.append({'name': name, 'amount': format(amount.normalize(), 'f'), 'unit': unit})
        return sorted(result, key=lambda item: item['name'])

    def validate(self, data):
        sourced = data['kind'] == CatalogProduct.Kind.SOURCED
        if sourced and not all(data.get(key) for key in ('source_url', 'verified_on', 'jurisdiction')):
            raise serializers.ValidationError('Sourced products require a source URL, verification date and jurisdiction.')
        if not sourced and any(data.get(key) for key in (
            'source_url', 'verified_on', 'label_url', 'label_verified_on', 'label_jurisdiction', 'price_source', 'price_date', 'inventory_barcode',
        )):
            raise serializers.ValidationError('Demo products cannot claim external evidence or link to live inventory.')
        if sourced and data.get('demo_quantity') is not None:
            raise serializers.ValidationError('Only demo products can have simulated inventory.')
        if any(data.get(key) and data[key] > date.today()
               for key in ('verified_on', 'label_verified_on', 'price_date')):
            raise serializers.ValidationError('Evidence dates cannot be in the future.')
        if any(bool(data.get(key)) != bool(data.get('label_url')) for key in ('label_verified_on', 'label_jurisdiction')):
            raise serializers.ValidationError('Supply the clinical label URL, jurisdiction and verification date together.')
        if sourced and any(data.get(key) for key in ('uses', 'description', 'warnings', 'side_effects')) and not data.get('label_url'):
            raise serializers.ValidationError('Clinical text requires product label provenance.')
        if bool(data.get('pack_quantity')) != bool(data.get('pack_unit')):
            raise serializers.ValidationError('Supply both package quantity and unit, or leave both unknown.')
        if bool(data.get('price')) != bool(data.get('currency')):
            raise serializers.ValidationError('Supply both price and currency, or leave both unknown.')
        if data.get('currency') and not re.fullmatch(r'[A-Z]{3}', data['currency']):
            raise serializers.ValidationError('Use a three-letter uppercase currency code.')
        if sourced and any(bool(data.get(key)) != bool(data.get('price')) for key in ('price_source', 'price_date')):
            raise serializers.ValidationError('A sourced price requires a URL and snapshot date.')
        return data


def read_products(path):
    with path.open(encoding='utf-8-sig', newline='') as handle:
        if path.suffix.lower() == '.json':
            rows = json.load(handle, parse_float=Decimal)
        elif path.suffix.lower() == '.csv':
            reader = csv.DictReader(handle)
            if not reader.fieldnames or len(set(reader.fieldnames)) != len(reader.fieldnames):
                raise ValueError('CSV must have unique column names.')
            rows = []
            for row in reader:
                if None in row:
                    raise ValueError(f'Extra CSV cells near line {reader.line_num}.')
                row = {key: value for key, value in row.items() if value not in (None, '')}
                if 'ingredients' in row:
                    row['ingredients'] = json.loads(row['ingredients'], parse_float=Decimal)
                rows.append(row)
        else:
            raise ValueError('Supply a .json or .csv file.')
    if not isinstance(rows, list) or not rows:
        raise ValueError('Expected a nonempty product list.')
    return rows


def prepare(rows):
    products, keys, identities, barcodes = [], set(), set(), set()
    for index, row in enumerate(rows, 1):
        serializer = ProductInput(data=row)
        try:
            serializer.is_valid(raise_exception=True)
            data = dict(serializer.validated_data)
            barcode = data.pop('inventory_barcode', None)
            product = CatalogProduct(**data)
            product.identity = product_identity(product)
            product.comparison_key = comparison_key(product)
            product.full_clean(validate_unique=False, validate_constraints=False)
            if product.key in keys or product.identity in identities or (barcode and barcode in barcodes):
                raise ValueError('Duplicate key, product identity or inventory barcode.')
        except (serializers.ValidationError, ValidationError, ValueError, InvalidOperation) as exc:
            raise ValueError(f'Product {index}: {exc}') from exc
        keys.add(product.key)
        identities.add(product.identity)
        if barcode:
            barcodes.add(barcode)
        products.append((product, barcode))
    return products


def catalog_summary(prepared):
    groups = defaultdict(list)
    products = [item for item, _ in prepared]
    for product in products:
        if product.comparison_key:
            groups[product.comparison_key].append(product)
    pairs = defaultdict(int)
    price_groups = 0
    for group in groups.values():
        has_lower_price = False
        for first, second in combinations(group, 2):
            comparison, _ = compare_prices(first, second)
            pairs[first.kind] += 1
            if comparison and first.price != second.price:
                has_lower_price = True
        price_groups += has_lower_price
    return {
        'products': len(products),
        'sourced': sum(p.kind == CatalogProduct.Kind.SOURCED for p in products),
        'demo': sum(p.kind == CatalogProduct.Kind.DEMO for p in products),
        'complete_sourced_descriptions': sum(bool(
            p.kind == CatalogProduct.Kind.SOURCED and p.label_url and p.description and p.uses
            and p.warnings and p.side_effects
        ) for p in products),
        'complete_sourced_products': sum(bool(
            p.kind == CatalogProduct.Kind.SOURCED and p.comparison_key and p.generic_name
            and p.strength and p.manufacturer and p.label_url and p.description and p.uses
            and p.warnings and p.side_effects and p.prescription is not None and p.price
        ) for p in products),
        'comparison_groups': sum(len(group) > 1 for group in groups.values()),
        'groups_with_lower_price': price_groups,
        'sourced_candidate_pairs': pairs[CatalogProduct.Kind.SOURCED],
        'demo_only_pairs': pairs[CatalogProduct.Kind.DEMO],
        'substitution_approvals_in_dataset': 0,
    }


def plan_import(prepared, *, apply=False):
    counts = dict(created=0, updated=0, unchanged=0)
    with transaction.atomic():
        if apply and connection.vendor == 'postgresql':
            with connection.cursor() as cursor:
                cursor.execute('LOCK TABLE assistant_catalogproduct IN SHARE ROW EXCLUSIVE MODE')
        existing = {product.key: product for product in CatalogProduct.objects.all()}
        identities = {product.identity: product.key for product in existing.values()}
        links = {product.medicine_id: product.key for product in existing.values() if product.medicine_id}
        barcodes = {barcode for _, barcode in prepared if barcode}
        medicines = dict(Medicine.objects.filter(barcode__in=barcodes).values_list('barcode', 'pk'))
        for product, barcode in prepared:
            prior = existing.get(product.key)
            if (prior and prior.kind != product.kind) or identities.get(product.identity, product.key) != product.key:
                raise ValueError(f'{product.key}: conflicts with an existing product.')
            if barcode and barcode not in medicines:
                raise ValueError(f'{product.key}: inventory barcode was not found.')
            product.medicine_id = medicines[barcode] if barcode else (prior.medicine_id if prior else None)
            if prior and prior.medicine_id and (
                product.medicine_id != prior.medicine_id or product.identity != prior.identity
            ):
                raise ValueError(f'{product.key}: review the existing stock mapping before changing product identity.')
            if product.medicine_id:
                if links.get(product.medicine_id, product.key) != product.key:
                    raise ValueError(f'{product.key}: inventory SKU is already linked.')
                links[product.medicine_id] = product.key
            if prior:
                fields = [
                    field.attname for field in CatalogProduct._meta.concrete_fields
                    if not field.primary_key and field.name != 'imported_at'
                ]
                if all(getattr(product, field) == getattr(prior, field) for field in fields):
                    counts['unchanged'] += 1
                    continue
                product.pk = prior.pk
                counts['updated'] += 1
                if apply:
                    product.save(force_update=True)
            else:
                counts['created'] += 1
                if apply:
                    product.save(force_insert=True)
    return counts
