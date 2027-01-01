"""The desktop devices' daily round: silent computers told, old devices deleted."""

from django.core.management.base import BaseCommand

from core.services import desktop_devices


class Command(BaseCommand):
    """
    Email the users whose computer has not synced for DESKTOP_SILENT_DAYS days (again at 30
    days, then no more), and delete the devices not seen for DESKTOP_DEVICE_RETENTION_DAYS
    days (sprint 6, T094). Run it daily (DESKTOP_DEVICES_SCHEDULE).
    """

    help = __doc__

    def handle(self, *args, **options):
        sent, deleted = desktop_devices.run()
        self.stdout.write(f"{sent} emails sent, {deleted} devices deleted")
