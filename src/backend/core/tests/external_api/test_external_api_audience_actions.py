"""Per-audience actions: an audience listed with `actions` uses only those, never more."""

import pytest
from rest_framework.test import APIClient

from core import factories
from core.external_api.viewsets import get_audience_actions

pytestmark = pytest.mark.django_db

ME = "/external_api/v1.0/users/me/"


def test_audience_actions_narrow_and_never_widen(settings):
    """Listed actions narrow the global ones; an unlisted resource is closed; no list, all."""
    settings.EXTERNAL_API_AUD_SETTINGS = {
        "desktop": {"actions": {"items": ["list", "create", "hard_delete"]}},
        "other": {"settings": {"introspection_cache_timeout": 10}},
    }
    actions = ["list", "retrieve", "create"]
    assert get_audience_actions("desktop", "items", actions) == ["list", "create"]
    assert get_audience_actions("desktop", "users", ["get_me"]) == []
    assert get_audience_actions("other", "items", actions) == actions
    assert get_audience_actions("unknown", "items", actions) == actions


@pytest.mark.parametrize(
    "aud_settings,status",
    [
        ({}, 200),
        ({"some_service_provider": {"actions": {"users": ["get_me"]}}}, 200),
        ({"some_service_provider": {"actions": {"items": ["list"]}}}, 403),
    ],
    ids=["no list", "listed", "not listed"],
)
@pytest.mark.usefixtures("resource_server_backend")
def test_audience_actions_apply_to_the_requests(settings, aud_settings, status):
    """The token's audience (`client_id` of the introspection) gets only its actions."""
    factories.UserFactory(sub="very-specific-sub")
    settings.EXTERNAL_API_AUD_SETTINGS = aud_settings
    client = APIClient()
    response = client.get(ME, HTTP_AUTHORIZATION="Bearer some-token")
    assert response.status_code == status, response.content
