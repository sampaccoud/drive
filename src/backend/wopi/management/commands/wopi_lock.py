"""
Set or release an item's WOPI lock, as the online editor does while a document is open: for
tests of clients that must wait for the lock (the desktop client's end-to-end scenario 34).
"""

from django.core.management.base import BaseCommand, CommandError

from core.models import Item
from wopi.services.lock import LockService


class Command(BaseCommand):
    """Lock or unlock an item as the online editor would."""

    help = "Set (or with --release, release) the WOPI lock of an item"

    def add_arguments(self, parser):
        parser.add_argument("item_id", help="The id of the item")
        parser.add_argument(
            "--release", action="store_true", help="Release the lock instead of setting it"
        )
        parser.add_argument(
            "--value", default="manage-command", help="The lock's value (WOPI's X-WOPI-Lock)"
        )

    def handle(self, *args, **options):
        try:
            item = Item.objects.get(pk=options["item_id"])
        except (Item.DoesNotExist, ValueError) as error:
            raise CommandError(f"No item {options['item_id']}") from error
        service = LockService(item)
        if options["release"]:
            service.unlock()
            self.stdout.write(f"Unlocked {item.pk}")
        else:
            service.lock(options["value"])
            self.stdout.write(f"Locked {item.pk}")
