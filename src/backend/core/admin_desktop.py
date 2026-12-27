"""The desktop app's releases and devices in Drive's admin (sprint 6, T094)."""

from datetime import timedelta

from django.conf import settings
from django.contrib import admin, messages
from django.db.models import Count
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from core import models
from core.services import desktop_releases


@admin.register(models.DesktopRelease)
class DesktopReleaseAdmin(admin.ModelAdmin):
    """
    The releases taken from the publisher: approve one to have the computers install it,
    withdraw a bad one (no computer takes it any more), or withdraw it and roll back (the
    computers that took it go back to the release served).
    """

    list_display = ("version", "state", "published_at", "approved_by", "approved_at", "devices")
    list_filter = ("state",)
    ordering = ("-published_at",)
    readonly_fields = (
        "state",
        "approved_by",
        "approved_at",
        "withdrawn_at",
        "roll_back",
        "created_at",
        "updated_at",
    )
    actions = ("approve", "withdraw", "withdraw_and_roll_back")

    def get_queryset(self, request):
        return super().get_queryset(request).select_related("approved_by")

    @admin.display(description=_("devices"))
    def devices(self, obj):
        """How many devices run it."""
        return models.Device.objects.filter(
            app_version=obj.version, revoked_at__isnull=True
        ).count()

    @admin.action(description=_("Approve: the computers install it"))
    def approve(self, request, queryset):
        """Approve the selected releases; the newest approved is served."""
        for release in queryset:
            desktop_releases.approve(release, request.user)
        served, _rollback = desktop_releases.served()
        self.message_user(request, _("Served now: %s") % (served.version if served else "-"))

    @admin.action(description=_("Withdraw: no computer takes it any more"))
    def withdraw(self, request, queryset):
        """Withdraw the selected releases."""
        for release in queryset:
            desktop_releases.withdraw(release)
        served, _rollback = desktop_releases.served()
        self.message_user(request, _("Served now: %s") % (served.version if served else "-"))

    @admin.action(description=_("Withdraw and roll back: the computers that took it go back"))
    def withdraw_and_roll_back(self, request, queryset):
        """Withdraw the selected releases, and bring their computers back."""
        for release in queryset:
            try:
                desktop_releases.withdraw(release, roll_back=True)
            except desktop_releases.ReleaseError as error:
                self.message_user(request, f"{release.version}: {error}", messages.ERROR)
                return
        served, _rollback = desktop_releases.served()
        self.message_user(request, _("The computers go back to %s.") % served.version)


class SilentFilter(admin.SimpleListFilter):
    """The devices whose last sync is old (never synced: since they were first seen)."""

    title = _("silent")
    parameter_name = "silent"

    def lookups(self, request, model_admin):
        return (
            ("7", _("more than 7 days")),
            ("30", _("more than 30 days")),
        )

    def queryset(self, request, queryset):
        if self.value() not in ("7", "30"):
            return queryset
        since = timezone.now() - timedelta(days=int(self.value()))
        return queryset.filter(revoked_at__isnull=True).exclude(last_sync__gte=since).filter(
            created_at__lt=since
        )


class BelowMinimumFilter(admin.SimpleListFilter):
    """The devices below DESKTOP_MIN_VERSION: they no longer sync until updated."""

    title = _("below the minimum version")
    parameter_name = "below_min"

    def lookups(self, request, model_admin):
        return (("1", _("yes")),) if settings.DESKTOP_MIN_VERSION else ()

    def queryset(self, request, queryset):
        if self.value() != "1" or not settings.DESKTOP_MIN_VERSION:
            return queryset
        floor = desktop_releases.version_key(settings.DESKTOP_MIN_VERSION)
        versions = {
            version
            for version in queryset.values_list("app_version", flat=True).distinct()
            if desktop_releases.version_key(version) < floor
        }
        return queryset.filter(app_version__in=versions)


@admin.register(models.Device)
class DeviceAdmin(admin.ModelAdmin):
    """
    Each desktop app signed in, with its version, system and last sync. The filters count the
    devices per version, per system and per state; a device can be removed (its key refused).
    Drive never knows the computer's name: a device shows as its system and its id.
    """

    list_display = (
        "label",
        "user",
        "app_version",
        "last_sync",
        "sync_state",
        "local_only",
        "last_seen",
        "revoked_at",
    )
    list_filter = (
        "app_version",
        "system",
        "sync_state",
        SilentFilter,
        BelowMinimumFilter,
        ("revoked_at", admin.EmptyFieldListFilter),
    )
    show_facets = admin.ShowFacets.ALWAYS
    search_fields = ("user__email", "device_id")
    readonly_fields = [field.name for field in models.Device._meta.fields]  # pylint: disable=protected-access
    actions = ("remove",)

    def get_queryset(self, request):
        return super().get_queryset(request).select_related("user")

    def has_add_permission(self, request):
        return False

    @admin.action(description=_("Remove: the app signs out, its files stay on the computer"))
    def remove(self, request, queryset):
        """Refuse the selected devices' keys."""
        count = queryset.filter(revoked_at__isnull=True).update(revoked_at=timezone.now())
        self.message_user(request, _("%d devices removed.") % count)

    def changelist_view(self, request, extra_context=None):
        """The count of devices per version, newest first, above the list."""
        rows = (
            models.Device.objects.filter(revoked_at__isnull=True)
            .values("app_version")
            .annotate(count=Count("id"))
        )
        counts = sorted(
            rows, key=lambda row: desktop_releases.version_key(row["app_version"]), reverse=True
        )
        summary = " · ".join(f"{row['app_version'] or '?'}: {row['count']}" for row in counts)
        if summary:
            self.message_user(request, _("Devices per version: %s") % summary, messages.INFO)
        return super().changelist_view(request, extra_context)
