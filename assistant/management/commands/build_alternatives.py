import json
from itertools import permutations
from pathlib import Path

from django.core.exceptions import ValidationError
from django.core.validators import URLValidator, validate_slug
from django.core.management.base import BaseCommand, CommandError
from django.db import IntegrityError, transaction

from assistant.alternatives import build_alternatives, lock_catalog, official_listing
from assistant.catalog import normalized
from assistant.catalog_import import ProductInput, prepare, read_products
from assistant.models import CatalogProduct


class Command(BaseCommand):
    help = 'Preview persistent comparison candidates. Writes require --apply.'

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true')
        parser.add_argument('--catalog', type=Path, action='append', default=[],
                            help='Optional reviewed CSV/JSON catalog refresh to include atomically.')
        parser.add_argument('--evidence', type=Path, help='Curated regulator co-listing evidence for exact package pairs.')
        parser.add_argument('--evidence-groups', type=Path, help='Reviewed regulator groups keyed by exact MoPH package codes.')
        parser.add_argument('--catalog-patches', type=Path, help='Reviewed field patches for existing sourced packages.')
        parser.add_argument('--sourced-only', action='store_true', help='Leave fictional comparison records untouched.')
        parser.add_argument('--provenance-only', action='store_true',
                            help='Reject catalog changes outside the source URL and verification date.')

    @transaction.atomic
    def handle(self, *args, **options):
        try:
            if options['apply'] and options['catalog_patches']:
                lock_catalog()
            rows = [row for path in options['catalog'] for row in read_products(path)]
            patches = {}
            if options['catalog_patches']:
                patched_rows, patches = read_patches(options['catalog_patches'])
                rows.extend(patched_rows)
            references = read_evidence(options['evidence']) if options['evidence'] else []
            if options['evidence_groups']:
                references.extend(read_evidence_groups(options['evidence_groups']))
            if len({(row['product'], row['candidate']) for row in references}) != len(references):
                raise ValueError('Duplicate directional comparison across evidence files.')
            prepared = prepare(rows)
            if options['sourced_only'] and any(product.kind != CatalogProduct.Kind.SOURCED for product, _ in prepared):
                raise ValueError('A sourced-only refresh cannot update fictional catalog packages.')
            result = build_alternatives(apply=options['apply'], prepared=prepared, references=references,
                                        provenance_only=options['provenance_only'], sourced_only=options['sourced_only'])
            if options['catalog_patches']:
                result['reviewed_fields_changed'] = patches
        except (KeyError, TypeError, OSError, ValueError, ValidationError, IntegrityError) as exc:
            raise CommandError(str(exc)) from exc
        self.stdout.write(json.dumps(dict(result, mode='applied' if options['apply'] else 'preview'), indent=2))


def read_evidence(path):
    rows = json.loads(path.read_text(encoding='utf-8-sig'))
    if not isinstance(rows, list) or not rows:
        raise ValueError('Evidence must contain a nonempty list of package pairs.')
    seen = set()
    for row in rows:
        if (not isinstance(row, dict) or set(row) != {'product', 'candidate', 'evidence_url', 'evidence_reference'}
                or any(not isinstance(value, str) or not value.strip() for value in row.values())):
            raise ValueError('Each evidence pair requires two keys, a URL and an exact reference.')
        for key in ('product', 'candidate'):
            validate_slug(row[key])
        url = row['evidence_url']
        URLValidator(schemes=['https'])(url)
        pair = (row['product'], row['candidate'])
        if pair in seen or pair[0] == pair[1] or not official_listing(url) or len(url) > 500:
            raise ValueError('Use distinct pairs and a supported official regulator URL.')
        seen.add(pair)
    return rows


def read_evidence_groups(path):
    document = json.loads(path.read_text(encoding='utf-8-sig'))
    url = document['source']
    URLValidator(schemes=['https'])(url)
    if not official_listing(url) or len(url) > 480 or '#' in url:
        raise ValueError('Use a supported regulator document URL without a page fragment.')
    products = CatalogProduct.objects.filter(kind=CatalogProduct.Kind.SOURCED).in_bulk(field_name='key')
    pairs = []
    for group in document['groups']:
        page = group['page']
        codes = group['codes']
        reference = group['reference']
        if (type(page) is not int or page < 1 or not isinstance(reference, str) or not reference.strip()
                or not isinstance(codes, list) or not 2 <= len(codes) <= 15
                or any(type(code) is not int or code < 1 for code in codes) or len(set(codes)) != len(codes)):
            raise ValueError('Each reviewed group requires a PDF page, reference and distinct MoPH codes.')
        if len({normalized(products[f'lb-moph-{code}'].form) for code in codes}) != 1:
            raise ValueError(f'PDF page {page}: reviewed package formulations no longer agree.')
        for first, second in permutations(codes, 2):
            pairs.append({
                'product': f'lb-moph-{first}', 'candidate': f'lb-moph-{second}',
                'evidence_url': f'{url}#page={page}',
                'evidence_reference': f'{reference}. PDF page {page}, MoPH package codes {first} and {second}.',
            })
    return pairs


def read_patches(path):
    patches = json.loads(path.read_text(encoding='utf-8-sig'))
    if not isinstance(patches, list):
        raise ValueError('Expected a list of reviewed package patches.')
    products = CatalogProduct.objects.filter(kind=CatalogProduct.Kind.SOURCED).in_bulk(
        [item['key'] for item in patches], field_name='key',
    )
    rows, changes = [], {}
    for patch in patches:
        product = products[patch['key']]
        expected, fields = patch['expected'], patch['fields']
        if set(expected) != {'name', 'strength', 'pack_quantity', 'manufacturer'} or any(
            getattr(product, field) != value for field, value in expected.items()
        ):
            raise ValueError(f'{product.key}: exact package identity differs from the reviewed record.')
        if not {'label_url', 'label_verified_on', 'label_jurisdiction'} <= fields.keys() or fields.keys() - {
            'label_url', 'label_verified_on', 'label_jurisdiction', 'release', 'description',
        }:
            raise ValueError(f'{product.key}: unsupported field patch or missing label provenance.')
        URLValidator(schemes=['https'])(fields['label_url'])
        current = dict(ProductInput(instance=product).data)
        altered = []
        for field, value in fields.items():
            if current[field] != value:
                if current[field] not in ('', None):
                    raise ValueError(f'{product.key}: existing {field} requires separate review.')
                altered.append(field)
        if altered:
            changes[product.key] = altered
        rows.append({**current, **fields})
    return rows, changes
