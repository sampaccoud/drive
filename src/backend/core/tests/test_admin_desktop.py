"""The desktop app's releases and devices in Drive's admin (sprint 6, T094)."""

from datetime import timedelta

from django.conf import settings
from django.test import override_settings
from django.utils import timezone

import pytest

from core import factories, models

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("_static"),
]

RELEASES = "/admin/core/desktoprelease/"
DEVICES = "/admin/core/device/"


@pytest.fixture(name="_static")
def fixture_static():
    """Static files without a manifest, as in the other admin tests."""
    with override_settings(
        STORAGES={
            **settings.STORAGES,
            "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
        }
    ):
        yield


@pytest.fixture(name="admin_user")
def fixture_admin_user(client):
    """A superuser signed in to the admin."""
    user = factories.UserFactory(is_staff=True, is_superuser=True)
    client.force_login(user)
    return user


def _release(version, state=models.DesktopReleaseState.AVAILABLE, schema=12):
    return models.DesktopRelease.objects.create(
        version=version,
        state=state,
        schema=schema,
        platforms={"windows-x86_64": {"signature": "s", "url": f"https://x/{version}.msi"}},
    )


def _act(client, url, action, objects):
    return client.post(
        url,
        {"action": action, "_selected_action": [str(o.pk) for o in objects]},
        follow=True,
    )


def test_admin_desktop_approve_then_withdraw(client, admin_user):
    """An administrator approves a release, then withdraws it."""
    release = _release("0.2.0")
    response = _act(client, RELEASES, "approve", [release])
    assert "Served now: 0.2.0" in response.content.decode()
    release.refresh_from_db()
    assert (release.state, release.approved_by) == (models.DesktopReleaseState.APPROVED, admin_user)
    _act(client, RELEASES, "withdraw", [release])
    release.refresh_from_db()
    assert release.state == models.DesktopReleaseState.WITHDRAWN


def test_admin_desktop_roll_back_refused_across_a_schema_change(client, admin_user):  # pylint: disable=unused-argument
    """The admin says why a roll back is refused, and nothing changes."""
    _release("0.2.0", models.DesktopReleaseState.APPROVED, schema=12)
    new = _release("0.3.0", models.DesktopReleaseState.APPROVED, schema=13)
    response = _act(client, RELEASES, "withdraw_and_roll_back", [new])
    assert "different formats" in response.content.decode()
    new.refresh_from_db()
    assert new.state == models.DesktopReleaseState.APPROVED


def test_admin_desktop_devices_counts_and_silent(client, admin_user):  # pylint: disable=unused-argument
    """The devices page counts the versions and lists the silent devices; no computer name."""
    old = timezone.now() - timedelta(days=40)
    silent = factories.DeviceFactory(app_version="0.1.0", last_sync=old)
    models.Device.objects.filter(pk=silent.pk).update(created_at=old)
    factories.DeviceFactory(app_version="0.2.0", last_sync=timezone.now())
    factories.DeviceFactory(app_version="0.2.0", last_sync=timezone.now())
    page = client.get(DEVICES).content.decode()
    assert "Devices per version: 0.2.0: 2 · 0.1.0: 1" in page
    listed = client.get(DEVICES, {"silent": "30"}).context["cl"].result_list
    assert list(listed) == [silent]


def test_admin_desktop_below_the_minimum_version(client, admin_user, settings):  # pylint: disable=unused-argument,redefined-outer-name
    """The devices below DESKTOP_MIN_VERSION, compared as versions."""
    settings.DESKTOP_MIN_VERSION = "0.10.0"
    below = factories.DeviceFactory(app_version="0.9.3")
    factories.DeviceFactory(app_version="0.10.0")
    listed = client.get(DEVICES, {"below_min": "1"}).context["cl"].result_list
    assert list(listed) == [below]


def test_admin_desktop_remove_a_device(client, admin_user):  # pylint: disable=unused-argument
    """Removing a device marks it so its key is refused."""
    device = factories.DeviceFactory(key="session-1")
    _act(client, DEVICES, "remove", [device])
    device.refresh_from_db()
    assert device.revoked_at is not None
