"""Take in the desktop app's latest release from its publisher's manifest."""

from django.core.management.base import BaseCommand

from core.services import desktop_releases


class Command(BaseCommand):
    """
    Read DESKTOP_RELEASES_SOURCE_URL and take in the release it announces: available, or
    approved at once when DESKTOP_RELEASES_AUTO_APPROVE is on (sprint 6, T094).
    """

    help = __doc__

    def handle(self, *args, **options):
        release = desktop_releases.fetch()
        self.stdout.write(f"{release.version}: {release.state}" if release else "no release")
