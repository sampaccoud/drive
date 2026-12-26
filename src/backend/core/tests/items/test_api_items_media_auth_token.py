"""media-auth accepts the token of an external API client when the API allows it."""

from io import BytesIO

from django.core.files.storage import default_storage

import pytest
from rest_framework.test import APIClient

from core import factories, models

pytestmark = pytest.mark.django_db


def _request(user_token, item):
    """Ask media-auth for the media of an item, as the proxy does, with a bearer token."""
    default_storage.save(item.file_key, BytesIO(b"my prose"))
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {user_token}")
    return client.get(
        "/api/v1.0/items/media-auth/",
        HTTP_X_ORIGINAL_URL=f"http://localhost/media/{item.file_key:s}",
    )


def _file(user=None):
    """Create a ready restricted file, readable by the user if given."""
    return factories.ItemFactory(
        link_reach="restricted",
        type=models.ItemTypeChoices.FILE,
        update_upload_state=models.ItemUploadStateChoices.READY,
        users=[(user, "reader")] if user else [],
    )


@pytest.fixture(name="media_auth_allowed")
def fixture_media_auth_allowed(settings):
    """Open the media_auth action of the external API."""
    settings.EXTERNAL_API = {
        **settings.EXTERNAL_API,
        "items": {"enabled": True, "actions": ["retrieve", "media_auth"]},
    }


@pytest.mark.usefixtures("resource_server_backend", "media_auth_allowed")
def test_api_items_media_auth_token_reader(user_token, user_specific_sub):
    """A client with a token should read the media of a file its user may read."""
    response = _request(user_token, _file(user_specific_sub))

    assert response.status_code == 200
    assert "AWS4-HMAC-SHA256 Credential=" in response["Authorization"]


@pytest.mark.usefixtures("resource_server_backend", "media_auth_allowed")
def test_api_items_media_auth_token_no_access(user_token, user_specific_sub):  # pylint: disable=unused-argument
    """A token gives no more access than the session of its user."""
    response = _request(user_token, _file())

    assert response.status_code == 403


@pytest.mark.usefixtures("resource_server_backend_conf")
def test_api_items_media_auth_token_not_allowed(user_token, user_specific_sub):
    """Without media_auth in the external API, a token counts for nothing: anonymous."""
    response = _request(user_token, _file(user_specific_sub))

    assert response.status_code == 403


@pytest.mark.usefixtures("resource_server_backend", "media_auth_allowed")
@pytest.mark.parametrize("syncs,status", [(True, 403), (False, 200)])
def test_api_items_media_auth_token_sync_forbidden(
    settings, user_token, user_specific_sub, syncs, status
):
    """What is kept off computers is not downloaded by a client that syncs, nor its versions."""
    if syncs:
        settings.EXTERNAL_API = {
            **settings.EXTERNAL_API,
            "sync": {"enabled": True, "actions": ["changes"]},
        }
    folder = factories.ItemFactory(type=models.ItemTypeChoices.FOLDER, sync_forbidden=True)
    file = factories.ItemFactory(
        parent=folder,
        type=models.ItemTypeChoices.FILE,
        update_upload_state=models.ItemUploadStateChoices.READY,
        users=[(user_specific_sub, "owner")],
    )
    assert _request(user_token, file).status_code == status
