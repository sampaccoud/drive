"""
The desktop app's releases on this Drive (sprint 6, T094): taken from the publisher's manifest,
served once approved, withdrawn, rolled back.
"""

from django.core.management import call_command

import pytest
import responses
from rest_framework.test import APIClient

from core import factories, models
from core.services import desktop_releases
from core.services.desktop_releases import ReleaseError

pytestmark = pytest.mark.django_db

LATEST = "/api/v1.0/desktop/latest.json"
SOURCE = "https://releases.example.com/latest.json"
State = models.DesktopReleaseState


def _manifest(version, schema=12):
    return {
        "version": version,
        "notes": f"Drive Desktop {version}",
        "pub_date": "2026-12-27T10:00:00Z",
        "platforms": {
            "windows-x86_64": {"signature": f"sig-{version}", "url": f"https://x/{version}.msi"}
        },
        "schema": schema,
    }


@pytest.fixture(name="managed")
def fixture_managed(settings):
    """A Drive that runs its releases, from the publisher's manifest."""
    settings.DESKTOP_RELEASES_MANAGED = True
    settings.DESKTOP_RELEASES_SOURCE_URL = SOURCE
    settings.DESKTOP_RELEASES_AUTO_APPROVE = False


def _latest():
    return APIClient().get(LATEST)


def test_desktop_releases_a_new_release_waits_for_approval(managed):  # pylint: disable=unused-argument
    """A release taken in is available, not served, until an administrator approves it."""
    with responses.RequestsMock() as rsps:
        rsps.add(responses.GET, SOURCE, json=_manifest("0.2.0"))
        call_command("fetch_desktop_releases")
    release = models.DesktopRelease.objects.get()
    assert (release.version, release.state, release.schema) == ("0.2.0", State.AVAILABLE, 12)
    assert _latest().status_code == 204

    admin = factories.UserFactory()
    desktop_releases.approve(release, admin)
    response = _latest()
    assert response.status_code == 200
    assert response.json() == {**_manifest("0.2.0"), "pub_date": "2026-12-27T10:00:00Z"}
    assert response["Cache-Control"] == "no-cache"


def test_desktop_releases_approved_on_their_own_when_asked(managed, settings):  # pylint: disable=unused-argument
    """With DESKTOP_RELEASES_AUTO_APPROVE, a new release is served at once."""
    settings.DESKTOP_RELEASES_AUTO_APPROVE = True
    desktop_releases.ingest(_manifest("0.2.0"))
    assert _latest().json()["version"] == "0.2.0"


def test_desktop_releases_a_known_release_keeps_its_state(managed):  # pylint: disable=unused-argument
    """Taking in a release again changes nothing of it (a withdrawn one stays so)."""
    release = desktop_releases.ingest(_manifest("0.2.0"))
    desktop_releases.withdraw(release)
    desktop_releases.ingest(_manifest("0.2.0"))
    assert models.DesktopRelease.objects.get().state == State.WITHDRAWN


@pytest.mark.parametrize(
    "document",
    [
        {},
        [],
        {"version": "latest", "platforms": {}},
        {"version": "0.2.0"},
        {"version": "0.2.0", "platforms": {"windows-x86_64": {"url": "https://x"}}},
    ],
)
def test_desktop_releases_not_a_manifest(managed, document):  # pylint: disable=unused-argument
    """A document that is not a release manifest is not taken in."""
    assert desktop_releases.ingest(document) is None
    assert not models.DesktopRelease.objects.exists()


def test_desktop_releases_the_newest_approved_is_served(managed):  # pylint: disable=unused-argument
    """Versions compare as versions (0.10.0 after 0.9.0, a pre-release before its release)."""
    for version in ("0.9.0", "0.10.0-beta.1", "0.10.0", "0.2.0"):
        desktop_releases.approve(desktop_releases.ingest(_manifest(version)), None)
    assert _latest().json()["version"] == "0.10.0"


def test_desktop_releases_withdrawn_stops_spreading(managed):  # pylint: disable=unused-argument
    """A withdrawn release is no longer served: the one before is, and no roll back is asked."""
    old = desktop_releases.ingest(_manifest("0.2.0"))
    new = desktop_releases.ingest(_manifest("0.2.1"))
    desktop_releases.approve(old, None)
    desktop_releases.approve(new, None)
    desktop_releases.withdraw(new)
    body = _latest().json()
    assert body["version"] == "0.2.0"
    assert "rollback" not in body


def test_desktop_releases_rolled_back(managed):  # pylint: disable=unused-argument
    """Withdrawn with a roll back: the release served is marked so the apps go back to it."""
    old = desktop_releases.ingest(_manifest("0.2.0"))
    new = desktop_releases.ingest(_manifest("0.2.1"))
    desktop_releases.approve(old, None)
    desktop_releases.approve(new, None)
    desktop_releases.withdraw(new, roll_back=True)
    assert _latest().json() | {"platforms": None} == {
        **_manifest("0.2.0"),
        "platforms": None,
        "rollback": True,
    }
    # A newer fixed release approved: served as an update, no roll back.
    desktop_releases.approve(desktop_releases.ingest(_manifest("0.2.2")), None)
    assert "rollback" not in _latest().json()


def test_desktop_releases_no_roll_back_across_a_schema_change(managed):  # pylint: disable=unused-argument
    """An app cannot go back to a release that keeps its data in another format."""
    old = desktop_releases.ingest(_manifest("0.2.0", schema=12))
    new = desktop_releases.ingest(_manifest("0.3.0", schema=13))
    desktop_releases.approve(old, None)
    desktop_releases.approve(new, None)
    with pytest.raises(ReleaseError, match="different formats"):
        desktop_releases.withdraw(new, roll_back=True)
    assert models.DesktopRelease.objects.get(version="0.3.0").state == State.APPROVED


def test_desktop_releases_no_roll_back_without_a_release_to_go_to(managed):  # pylint: disable=unused-argument
    """A roll back needs an approved release to go back to."""
    only = desktop_releases.ingest(_manifest("0.2.0"))
    desktop_releases.approve(only, None)
    with pytest.raises(ReleaseError, match="approve one first"):
        desktop_releases.withdraw(only, roll_back=True)


def test_desktop_releases_not_served_unless_managed(settings):
    """Without DESKTOP_RELEASES_MANAGED, there is no manifest, and config/ says nothing new."""
    settings.DESKTOP_RELEASES_MANAGED = False
    assert _latest().status_code == 404
    settings.DESKTOP_UPDATE_URL = ""
    assert APIClient().get("/api/v1.0/config/").json()["DESKTOP_UPDATE_URL"] is None


def test_desktop_releases_config_points_to_the_manifest(managed, settings):  # pylint: disable=unused-argument
    """Managed, the apps are told to ask this Drive, unless DESKTOP_UPDATE_URL says otherwise."""
    settings.DESKTOP_UPDATE_URL = ""
    url = APIClient().get("/api/v1.0/config/").json()["DESKTOP_UPDATE_URL"]
    assert url == "http://testserver/api/v1.0/desktop/latest.json"
    settings.DESKTOP_UPDATE_URL = "https://mine.example.com/latest.json"
    url = APIClient().get("/api/v1.0/config/").json()["DESKTOP_UPDATE_URL"]
    assert url == "https://mine.example.com/latest.json"
