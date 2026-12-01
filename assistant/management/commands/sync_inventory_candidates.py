import json

from django.core.management.base import BaseCommand

from assistant.inventory_candidates import sync_inventory_candidates


class Command(BaseCommand):
    help = 'Preview pharmacy-scoped candidate SKUs with current exact-package evidence. Writes require --apply.'

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true')

    def handle(self, *args, **options):
        self.stdout.write(json.dumps(sync_inventory_candidates(apply=options['apply'])))
