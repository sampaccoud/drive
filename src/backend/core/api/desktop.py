"""The desktop app's update manifest, served by this Drive (sprint 6, T094)."""

from django.conf import settings
from django.utils import timezone

from rest_framework import mixins, permissions, views, viewsets
from rest_framework import serializers as drf_serializers
from rest_framework.exceptions import NotFound
from rest_framework.response import Response

from core import models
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


class DeviceSerializer(drf_serializers.ModelSerializer):
    """A device of the user, as "My devices" shows it."""

    class Meta:
        model = models.Device
        fields = [
            "id",
            "device_id",
            "label",
            "system",
            "system_version",
            "app_version",
            "last_sync",
            "sync_state",
            "local_only",
            "last_seen",
        ]
        read_only_fields = fields


class DeviceViewSet(
    mixins.ListModelMixin,
    mixins.DestroyModelMixin,
    viewsets.GenericViewSet,
):
    """
    "My devices" (sprint 6, T094): the user's desktop apps, newest seen first. Removing one
    refuses its key: the app signs out, its files stay on the computer; it is no longer listed,
    and no email is sent about it.
    """

    permission_classes = [permissions.IsAuthenticated]
    serializer_class = DeviceSerializer
    pagination_class = None

    def get_queryset(self):
        return models.Device.objects.filter(user=self.request.user, revoked_at__isnull=True)

    def perform_destroy(self, instance):
        instance.revoked_at = timezone.now()
        instance.save(update_fields=["revoked_at", "updated_at"])
