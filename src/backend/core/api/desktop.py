"""The desktop app's update manifest, served by this Drive (sprint 6, T094)."""

from django.conf import settings

from rest_framework import permissions, views
from rest_framework.exceptions import NotFound
from rest_framework.response import Response

from core.services import desktop_releases


class DesktopLatestView(views.APIView):
    """
    GET desktop/latest.json: the release the apps install (Tauri's manifest), the newest one an
    administrator approved; 204 when none is. Public: the updater asks without a token, and the
    packages are signed by their publisher, whose key is built into the app.
    """

    authentication_classes = []
    permission_classes = [permissions.AllowAny]

    def get(self, request, *args, **kwargs):
        """Serve the manifest of the release served."""
        if not settings.DESKTOP_RELEASES_MANAGED:
            raise NotFound()
        release, rollback = desktop_releases.served()
        if release is None:
            return Response(status=204)
        response = Response(desktop_releases.manifest(release, rollback))
        response["Cache-Control"] = "no-cache"
        return response
