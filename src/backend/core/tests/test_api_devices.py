"""My devices (sprint 6, T094): the user's desktop apps, listed and removed."""

from django.utils import timezone

import pytest
from rest_framework.test import APIClient

from core import factories, models

pytestmark = pytest.mark.django_db

DEVICES = "/api/v1.0/devices/"


def _client(user):
    client = APIClient()
    client.force_login(user)
    return client


def test_api_devices_lists_the_users_own_devices():
    """The user sees their devices, never another's or a removed one; no computer name."""
    user = factories.UserFactory()
    mine = factories.DeviceFactory(user=user, device_id="a3f9c21e-aaaa", last_sync=timezone.now())
    factories.DeviceFactory(user=user, revoked_at=timezone.now())
    factories.DeviceFactory()
    response = _client(user).get(DEVICES)
    assert response.status_code == 200
    assert [d["id"] for d in response.json()] == [str(mine.id)]
    assert response.json()[0]["label"] == "Windows 11 · a3f9c21e"


def test_api_devices_remove_one():
    """Removing a device marks it removed: its key is refused, it leaves the list."""
    user = factories.UserFactory()
    device = factories.DeviceFactory(user=user)
    assert _client(user).delete(f"{DEVICES}{device.id}/").status_code == 204
    device.refresh_from_db()
    assert device.revoked_at is not None
    assert _client(user).get(DEVICES).json() == []


def test_api_devices_not_anothers():
    """Another user's device cannot be removed, nor seen."""
    device = factories.DeviceFactory()
    assert _client(factories.UserFactory()).delete(f"{DEVICES}{device.id}/").status_code == 404
    assert models.Device.objects.get().revoked_at is None


def test_api_devices_anonymous():
    """Signed out: refused."""
    assert APIClient().get(DEVICES).status_code == 401
