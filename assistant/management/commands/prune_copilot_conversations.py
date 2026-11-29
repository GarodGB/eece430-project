from django.core.management.base import BaseCommand
from django.utils import timezone

from assistant.conversations import RETENTION
from assistant.models import Conversation


class Command(BaseCommand):
    help = 'Count expired copilot conversations. Use --apply to delete only expired conversation snapshots.'

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true')

    def handle(self, *args, **options):
        expired = Conversation.objects.filter(updated_at__lt=timezone.now() - RETENTION)
        if options['apply']:
            count, _ = expired.delete()
            self.stdout.write(f'Expired conversation snapshots removed: {count}')
        else:
            self.stdout.write(f'Expired conversation snapshots eligible for removal: {expired.count()}')
