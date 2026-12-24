"""Delete the change log entries that sync clients no longer need."""

from datetime import timedelta

from django.conf import settings
from django.core.management.base import BaseCommand
from django.db import transaction
from django.db.models import Max
from django.utils import timezone

from core.models import ItemChangeLog, SyncLogPurge


class Command(BaseCommand):
    """
    Delete the change log entries older than SYNC_CHANGELOG_RETENTION_DAYS. A sync client whose
    cursor is older than the deleted entries could miss a removal: its next request gets
    cursor_expired, and it lists its roots again.
    """

    help = __doc__

    def handle(self, *args, **options):
        cutoff = timezone.now() - timedelta(days=settings.SYNC_CHANGELOG_RETENTION_DAYS)
        with transaction.atomic():
            expired = ItemChangeLog.objects.filter(created_at__lt=cutoff)
            horizon = expired.aggregate(horizon=Max("sync_xid"))["horizon"]
            if horizon is None:
                self.stdout.write("Nothing to purge")
                return
            # Record the horizon first: a cursor below it is refused from now on.
            SyncLogPurge.objects.create(purged_below=horizon + 1)
            deleted, _ = ItemChangeLog.objects.filter(sync_xid__lte=horizon).delete()
        self.stdout.write(f"{deleted} change log entries purged below {horizon + 1}")
