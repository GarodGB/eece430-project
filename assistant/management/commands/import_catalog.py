import json
from hashlib import sha256
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.db import IntegrityError, connection

from assistant.catalog_import import catalog_summary, plan_import, prepare, read_products


class Command(BaseCommand):
    help = 'Validate and preview medicine catalog datasets. Writes require --apply.'

    def add_arguments(self, parser):
        parser.add_argument('datasets', nargs='+', type=Path)
        mode = parser.add_mutually_exclusive_group()
        mode.add_argument('--apply', action='store_true')
        mode.add_argument('--validate-only', action='store_true')

    def handle(self, *args, **options):
        try:
            rows = [row for path in options['datasets'] for row in read_products(path)]
            prepared = prepare(rows)
            summary = catalog_summary(prepared)
            summary['datasets'] = [
                {'path': str(path), 'sha256': sha256(path.read_bytes()).hexdigest()}
                for path in options['datasets']
            ]
            if not options['validate_only']:
                if 'assistant_catalogproduct' not in connection.introspection.table_names():
                    if options['apply']:
                        raise ValueError('Apply the catalog migration before importing.')
                    summary['database_plan'] = 'Catalog table does not exist. Existing catalog conflicts cannot occur.'
                    summary.update(created=len(prepared), updated=0, unchanged=0)
                    summary['inventory_links_requested'] = sum(bool(barcode) for _, barcode in prepared)
                    barcodes = {barcode for _, barcode in prepared if barcode}
                    if barcodes:
                        from inventory.models import Medicine
                        missing = barcodes - set(Medicine.objects.filter(
                            barcode__in=barcodes,
                        ).values_list('barcode', flat=True))
                        if missing:
                            raise ValueError(f'Inventory barcodes were not found: {", ".join(sorted(missing))}')
                else:
                    summary.update(plan_import(prepared, apply=options['apply']))
            summary['mode'] = 'applied' if options['apply'] else 'preview'
        except (OSError, ValueError, IntegrityError) as exc:
            raise CommandError(str(exc)) from exc
        self.stdout.write(json.dumps(summary, indent=2, sort_keys=True))
