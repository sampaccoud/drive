"""
The desktop app reports itself (PUT sync/device/, sprint 6, T094): one device per account and
computer, known by a random id the app makes, never by the computer's name; a removed device's
key is refused.
"""

from datetime import timedelta

from django.utils import timezone

import pytest
import responses
from rest_framework.test import APIClient

from core import factories, models
from core.tests.conftest import resource_server_backend_setup
from core.tests.utils.urls import reload_urls

pytestmark = pytest.mark.django_db

DEVICE = "/external_api/v1.0/sync/device/"
ID = "a3f9c21e-5b7d-4e8a-9f10-2c3d4e5f6a7b"


def _introspection(sid="session-1", sub="very-specific-sub"):
    """Introspection answers the token as active, from the session `sid`."""
    rsps = responses.RequestsMock(assert_all_requests_are_fired=False)
    rsps.add(
        responses.POST,
        "https://oidc.example.com/introspect",
        json={
            "iss": "https://oidc.example.com",
            "aud": "some_client_id",
            "sub": sub,
            "client_id": "some_service_provider",
            "scope": "openid groups",
            "active": True,
            "sid": sid,
        },
    )
    return rsps


@pytest.fixture(name="user")
def fixture_user(settings):
    """The user of the token, with the device action open to the external API."""
    resource_server_backend_setup(settings)
    settings.EXTERNAL_API = {
        **settings.EXTERNAL_API,
        "sync": {"enabled": True, "actions": ["changes", "tree", "device"]},
    }
    reload_urls()
    return factories.UserFactory(sub="very-specific-sub")


def _put(body, sid="session-1"):
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION="Bearer some-token")
    with _introspection(sid):
        return client.put(DEVICE, body, format="json")


def _report(**kwargs):
    return {
        "device_id": ID,
        "system": "Windows",
        "system_version": "11",
        "app_version": "0.2.0",
        "sync_state": "ok",
        "local_only": 0,
        **kwargs,
    }


def test_external_api_sync_device_first_report_makes_the_device(user):
    """The first report makes the device, under its user, with no computer name."""
    synced = timezone.now() - timedelta(minutes=2)
    response = _put(_report(last_sync=synced.isoformat()))
    assert response.status_code == 200, response.json()
    assert response.json()["label"] == "Windows 11 · a3f9c21e"
    device = models.Device.objects.get()
    assert (device.user, device.device_id, device.key) == (user, ID, "session-1")
    assert (device.app_version, device.sync_state, device.last_sync) == ("0.2.0", "ok", synced)


def test_external_api_sync_device_reports_update_it(user):
    """Later reports update the same device; a new session (signed in again) keeps it."""
    _put(_report(last_sync=(timezone.now() - timedelta(days=9)).isoformat()))
    models.Device.objects.update(silent_emails=1)
    synced = timezone.now()
    response = _put(
        _report(app_version="0.2.1", sync_state="error", last_sync=synced.isoformat()),
        sid="session-2",
    )
    assert response.status_code == 200
    device = models.Device.objects.get(user=user)
    assert (device.app_version, device.sync_state, device.key) == ("0.2.1", "error", "session-2")
    assert (device.last_sync, device.silent_emails) == (synced, 0), "synced again: forgotten"


def test_external_api_sync_device_an_older_sync_does_not_go_back(user):
    """A report with an older last sync (a late request) keeps the newer one."""
    synced = timezone.now()
    _put(_report(last_sync=synced.isoformat()))
    _put(_report(last_sync=(synced - timedelta(hours=1)).isoformat()))
    assert models.Device.objects.get(user=user).last_sync == synced


def test_external_api_sync_device_ids_are_per_user(user):
    """The same id sent by another user is another device."""
    other = factories.UserFactory()
    factories.DeviceFactory(user=other, device_id=ID, key="theirs")
    assert _put(_report()).status_code == 200
    assert models.Device.objects.filter(device_id=ID).count() == 2
    assert models.Device.objects.get(user=user).key == "session-1"


@pytest.mark.parametrize(
    "body",
    [
        {"device_id": "short"},
        {"device_id": "a3f9c21e/../x"},
        {"device_id": ID, "local_only": -1},
        {"device_id": ID, "app_version": "x" * 33},
        {},
    ],
)
def test_external_api_sync_device_refuses_a_bad_report(user, body):  # pylint: disable=unused-argument
    """A report that is not one is refused, and nothing is kept."""
    assert _put(body).status_code == 400
    assert not models.Device.objects.exists()


def test_external_api_sync_device_a_removed_device_is_refused(user):
    """A removed device's key is refused on every request; another device still works."""
    factories.DeviceFactory(
        user=user, device_id=ID, key="session-1", revoked_at=timezone.now()
    )
    assert _put(_report()).status_code == 401
    assert _put(_report(device_id="b" * 16), sid="session-9").status_code == 200


def test_external_api_sync_device_closed_unless_listed(user, settings):  # pylint: disable=unused-argument
    """The action is refused when EXTERNAL_API does not list it."""
    settings.EXTERNAL_API = {
        **settings.EXTERNAL_API,
        "sync": {"enabled": True, "actions": ["changes", "tree"]},
    }
    reload_urls()
    assert _put(_report()).status_code == 403
