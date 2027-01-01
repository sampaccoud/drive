"""Compute the content hash of the blobs that have none."""

import time

from django.core.management.base import BaseCommand

from core.models import Blob
from core.services import blobs


class Command(BaseCommand):
    """
    Read the blobs without a content hash, oldest first, and record it. The migration gave it
    to every blob of one block; the larger ones get it here, or from a task when a sync client
    needs it first. A run stopped at any point resumes with the blobs still without one.
    """

    help = __doc__

    def add_arguments(self, parser):
        parser.add_argument(
            "--limit", type=int, default=None, help="Stop after this number of blobs."
        )
        parser.add_argument(
            "--pause",
            type=float,
            default=0.0,
            help="Seconds to wait after each blob, to spread the reads of the storage.",
        )

    def handle(self, *args, **options):
        done = missing = 0
        last = None
        while options["limit"] is None or done + missing < options["limit"]:
            pending = Blob.objects.filter(content_hash__isnull=True).order_by("pk")
            if last is not None:
                pending = pending.filter(pk__gt=last)
            last = pending.values_list("pk", flat=True).first()
            if last is None:
                break
            if blobs.compute_content_hash(last) is None:
                missing += 1
            else:
                done += 1
            if options["pause"]:
                time.sleep(options["pause"])
        self.stdout.write(f"{done} content hashes computed, {missing} blobs missing")
