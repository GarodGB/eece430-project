import json
from pathlib import Path

from django.core.exceptions import ValidationError
from django.core.validators import URLValidator, validate_slug
from django.core.management.base import BaseCommand, CommandError
from django.db import IntegrityError

from assistant.alternatives import build_alternatives, official_listing
from assistant.catalog_import import prepare, read_products


class Command(BaseCommand):
    help = 'Preview persistent comparison candidates. Writes require --apply.'

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true')
        parser.add_argument('--catalog', type=Path, action='append', default=[],
                            help='Optional reviewed CSV/JSON catalog refresh to include atomically.')
        parser.add_argument('--evidence', type=Path, help='Curated regulator co-listing evidence for exact package pairs.')
        parser.add_argument('--provenance-only', action='store_true',
                            help='Reject catalog changes outside the source URL and verification date.')

    def handle(self, *args, **options):
        try:
            rows = [row for path in options['catalog'] for row in read_products(path)]
            references = read_evidence(options['evidence']) if options['evidence'] else []
            result = build_alternatives(apply=options['apply'], prepared=prepare(rows), references=references,
                                        provenance_only=options['provenance_only'])
        except (OSError, ValueError, ValidationError, IntegrityError) as exc:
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
