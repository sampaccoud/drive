"""
The advisory lock "open on a computer" of the desktop client (PUT and DELETE
items/{id}/presence/): set by a user who may change the file, per device, renewed, expiring
after DESKTOP_PRESENCE_TTL, never in the sync change feed, shown by the web.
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

EXTERNAL_API = {
    "items": {"enabled": True, "actions": ["list", "retrieve", "children", "presence"]},
    "item_access": {"enabled": False, "actions": []},
    "item_invitation": {"enabled": False, "actions": []},
}


def _introspection(*sids):
    """Introspection answers the token as active, from the sessions `sids` in turn."""
    rsps = responses.RequestsMock(assert_all_requests_are_fired=False)
    for sid in sids:
        rsps.add(
            responses.POST,
            "https://oidc.example.com/introspect",
            json={
                "iss": "https://oidc.example.com",
                "aud": "some_client_id",
                "sub": "very-specific-sub",
                "client_id": "some_service_provider",
                "scope": "openid groups",
                "active": True,
                "sid": sid,
            },
        )
    return rsps


@pytest.fixture(name="user")
def fixture_user(settings):
    """The user of the token, with the presence action open to the external API."""
    resource_server_backend_setup(settings)
    settings.EXTERNAL_API = EXTERNAL_API
    reload_urls()
    return factories.UserFactory(sub="very-specific-sub")


def _client():
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION="Bearer some-token")
    return client


def _file(user, role):
    item = factories.ItemFactory(
        link_reach=models.LinkReachChoices.RESTRICTED,
        type=models.ItemTypeChoices.FILE,
        filename="report.docx",
        update_upload_state=models.ItemUploadStateChoices.READY,
    )
    factories.UserItemAccessFactory(item=item, user=user, role=role)
    return item


def _url(item):
    return f"/external_api/v1.0/items/{item.id!s}/presence/"


@pytest.mark.parametrize("role", ["editor", "administrator", "owner"])
def test_external_api_presence_set_and_renewed(user, settings, role):
    """A user who may change the file sets the presence, then renews it: one per device."""
    settings.DESKTOP_PRESENCE_TTL = 900
    item = _file(user, role)
    with _introspection("session-a"):
        before = timezone.now()
        response = _client().put(_url(item))
        assert response.status_code == 200
        body = response.json()
        assert body["item_id"] == str(item.id)
        assert body["device_id"] == "session-a"
        first = models.Presence.objects.get(item=item, user=user, device="session-a")
        assert before + timedelta(seconds=899) < first.expires_at
        assert first.expires_at < timezone.now() + timedelta(seconds=901)

        assert _client().put(_url(item)).status_code == 200
    renewed = models.Presence.objects.get(item=item, user=user)
    assert renewed.id == first.id
    assert renewed.expires_at >= first.expires_at


def test_external_api_presence_refused_to_a_reader(user):
    """A reader sets nothing: 403 permission_denied."""
    item = _file(user, "reader")
    with _introspection("session-a"):
        response = _client().put(_url(item))
    assert response.status_code == 403
    assert response.json()["errors"][0]["code"] == "permission_denied"
    assert not models.Presence.objects.exists()


def test_external_api_presence_cleared_per_device(user):
    """Each device clears its own presence, even once its user became a reader."""
    item = _file(user, "editor")
    with _introspection("session-a", "session-b"):
        assert _client().put(_url(item)).status_code == 200
        assert _client().put(_url(item)).status_code == 200
    assert models.Presence.objects.filter(item=item).count() == 2

    models.ItemAccess.objects.filter(item=item, user=user).update(role="reader")
    with _introspection("session-b"):
        assert _client().delete(_url(item)).status_code == 204
        assert _client().delete(_url(item)).status_code == 204, "none left: still 204"
    assert list(models.Presence.objects.values_list("device", flat=True)) == ["session-a"]


def test_external_api_presence_never_in_the_change_feed(user):
    """Setting and clearing a presence changes nothing of the item: its sync position stays."""
    item = _file(user, "editor")
    item.refresh_from_db()
    sync_xid, updated_at = item.sync_xid, item.updated_at
    with _introspection("session-a"):
        assert _client().put(_url(item)).status_code == 200
        assert _client().delete(_url(item)).status_code == 204
    item.refresh_from_db()
    assert (item.sync_xid, item.updated_at) == (sync_xid, updated_at)


def test_external_api_presence_closed_unless_opened(user, settings):
    """The action is closed when EXTERNAL_API does not open it."""
    settings.EXTERNAL_API = {
        **EXTERNAL_API,
        "items": {"enabled": True, "actions": ["list", "retrieve"]},
    }
    reload_urls()
    item = _file(user, "editor")
    with _introspection("session-a"):
        assert _client().put(_url(item)).status_code == 403


def test_api_items_retrieve_shows_who_has_the_file_open(user):
    """The web shows who has the file open on a computer, until the presence expires."""
    camille = factories.UserFactory(full_name="Camille Durand")
    item = _file(user, "editor")
    factories.UserItemAccessFactory(item=item, user=camille, role="editor")
    presence = models.Presence.objects.create(
        item=item,
        user=camille,
        device="session-c",
        expires_at=timezone.now() + timedelta(minutes=10),
    )
    web = APIClient()
    web.force_login(user)

    opened = web.get(f"/api/v1.0/items/{item.id!s}/").json()["opened_on_computers"]
    assert [entry["full_name"] for entry in opened] == ["Camille Durand"]
    assert opened[0]["user_id"] == str(camille.id)

    presence.expires_at = timezone.now() - timedelta(seconds=1)
    presence.save()
    assert web.get(f"/api/v1.0/items/{item.id!s}/").json()["opened_on_computers"] == []
