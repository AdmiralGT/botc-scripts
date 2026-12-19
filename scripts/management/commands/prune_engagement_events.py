from datetime import timedelta

from django.core.management.base import BaseCommand
from django.utils import timezone

from scripts.models import ScriptEngagementEvent
from scripts.popularity import ENGAGEMENT_EVENT_RETENTION_DAYS

BATCH_SIZE = 1000


class Command(BaseCommand):
    help = (
        f"Delete script engagement events older than {ENGAGEMENT_EVENT_RETENTION_DAYS} days, "
        "the longest window the popularity views read plus a one-day buffer"
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Report how many events would be deleted without deleting them",
        )

    def handle(self, *args, **options):
        cutoff = timezone.now() - timedelta(days=ENGAGEMENT_EVENT_RETENTION_DAYS)
        old_events = ScriptEngagementEvent.objects.filter(created_at__lt=cutoff)

        if options["dry_run"]:
            count = old_events.count()
            self.stdout.write(f"Would delete {count} engagement events older than {cutoff.isoformat()}")
            return

        deleted = 0
        while True:
            event_pks = list(old_events.values_list("pk", flat=True)[:BATCH_SIZE])
            if not event_pks:
                break

            batch_deleted, _ = ScriptEngagementEvent.objects.filter(pk__in=event_pks).delete()
            deleted += batch_deleted
            if options["verbosity"] >= 2:
                self.stdout.write(f"Progress: {deleted} deleted")

        self.stdout.write(
            self.style.SUCCESS(f"Successfully deleted {deleted} engagement events older than {cutoff.isoformat()}")
        )
