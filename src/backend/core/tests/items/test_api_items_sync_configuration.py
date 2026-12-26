"""Whether an item may be synced to computers: who may tell, and what the sharing window reads."""

import pytest
from rest_framework.test import APIClient

from core import factories, models

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _desktop_enabled(settings):
    """An instance with desktop clients."""
    settings.DESKTOP_ENABLED = True


def _folder(parent=None, **kwargs):
    return factories.ItemFactory(parent=parent, type=models.ItemTypeChoices.FOLDER, **kwargs)


def _url(item):
    return f"/api/v1.0/items/{item.pk}/sync-configuration/"


@pytest.mark.parametrize(
    "role,allowed",
    [("reader", False), ("editor", False), ("administrator", True), ("owner", True)],
)
def test_api_items_sync_configuration_is_for_administrators_and_owners(role, allowed):
    """Only who manages the accesses of an item may keep it off computers."""
    user = factories.UserFactory()
    item = _folder(users=[(user, role)])
    client = APIClient()
    client.force_login(user)

    read = client.get(_url(item))
    write = client.put(_url(item), {"sync_forbidden": True}, format="json")
    item.refresh_from_db()

    assert item.sync_forbidden is allowed
    assert item.get_abilities(user)["sync_configuration"] is allowed
    if allowed:
        assert read.json() == {"sync_forbidden": False, "forbidden_by": None}
        assert write.json() == {"sync_forbidden": True, "forbidden_by": None}
        write = client.put(_url(item), {"sync_forbidden": False}, format="json")
        assert write.json()["sync_forbidden"] is False
    else:
        assert read.status_code == write.status_code == 403


def test_api_items_sync_configuration_anonymous():
    """A public link gives no right to it."""
    item = _folder(link_reach="public", link_role="editor")
    assert APIClient().put(_url(item), {"sync_forbidden": True}).status_code == 401


def test_api_items_sync_configuration_needs_the_field():
    """An empty body changes nothing."""
    user = factories.UserFactory()
    item = _folder(users=[(user, "owner")], sync_forbidden=True)
    client = APIClient()
    client.force_login(user)
    assert client.put(_url(item), {}, format="json").status_code == 400
    item.refresh_from_db()
    assert item.sync_forbidden


def test_api_items_sync_configuration_tells_what_above_forbids():
    """The closest folder that forbids it is named, through a restriction too."""
    user = factories.UserFactory()
    root = _folder(title="Company", users=[(user, "owner")], sync_forbidden=True)
    hr = _folder(root, title="HR", sync_forbidden=True)
    team = _folder(hr, title="Team")
    board = _folder(team, title="Board")
    client = APIClient()
    client.force_login(user)

    expected = {"sync_forbidden": False, "forbidden_by": {"id": str(hr.pk), "title": "HR"}}
    assert client.get(_url(team)).json() == expected
    models.Item.objects.get(pk=board.pk).restrict(user)
    assert client.get(_url(board)).json() == expected


def test_api_items_sync_forbidden_changes_nothing_on_the_web():
    """The item is read, listed and downloaded on the web as before."""
    user = factories.UserFactory()
    root = _folder(users=[(user, "owner")])
    hidden = _folder(root, title="HR", sync_forbidden=True)
    client = APIClient()
    client.force_login(user)
    assert client.get(f"/api/v1.0/items/{hidden.pk}/").status_code == 200
    children = client.get(f"/api/v1.0/items/{root.pk}/children/").json()["results"]
    assert [child["title"] for child in children] == ["HR"]
    assert client.delete(f"/api/v1.0/items/{root.pk}/").status_code == 204


@pytest.mark.parametrize(
    "role,allowed",
    [("reader", False), ("editor", False), ("administrator", True), ("owner", True)],
)
@pytest.mark.parametrize("via", ["parent", "team"])
def test_api_items_sync_configuration_with_a_role_from_a_folder_above_or_a_team(
    via, role, allowed, mock_user_teams
):
    """An inherited role and a team's count as a direct one, and no more."""
    user = factories.UserFactory()
    if via == "parent":
        item = _folder(_folder(users=[(user, role)]))
    else:
        mock_user_teams.return_value = ["hr"]
        item = _folder(teams=[("hr", role)])
    client = APIClient()
    client.force_login(user)

    response = client.put(_url(item), {"sync_forbidden": True}, format="json")

    assert response.status_code == (200 if allowed else 403)
    item.refresh_from_db()
    assert item.sync_forbidden is allowed


def test_api_items_sync_configuration_administrator_of_something_else():
    """An owner next door, or of an item inside, decides nothing here."""
    user = factories.UserFactory()
    root = _folder(users=[(user, "reader")])
    item = _folder(root)
    _folder(root, users=[(user, "owner")])
    _folder(item, users=[(user, "owner")])
    client = APIClient()
    client.force_login(user)

    assert client.put(_url(item), {"sync_forbidden": True}, format="json").status_code == 403
    item.refresh_from_db()
    assert not item.sync_forbidden


@pytest.mark.parametrize("role", ["editor", "owner"])
def test_api_items_sync_configuration_no_other_route_changes_it(role):
    """Editing, creating or sharing an item ignores the field: only its own route writes it."""
    user = factories.UserFactory()
    root = _folder(users=[(user, role)])
    item = _folder(root, sync_forbidden=True)
    client = APIClient()
    client.force_login(user)

    answer = client.patch(
        f"/api/v1.0/items/{item.pk}/", {"title": "New", "sync_forbidden": False}, format="json"
    )
    assert answer.status_code == 200
    item.refresh_from_db()
    assert item.title == "New" and item.sync_forbidden

    answer = client.post(
        f"/api/v1.0/items/{root.pk}/children/",
        {"type": "folder", "title": "Born", "sync_forbidden": True},
        format="json",
    )
    assert answer.status_code == 201
    assert not models.Item.objects.get(pk=answer.json()["id"]).sync_forbidden


def test_api_items_sync_configuration_without_desktop_clients(settings):
    """
    An instance that has no desktop client offers nothing, even to owners: the web application
    shows the option to who has this ability only.
    """
    settings.DESKTOP_ENABLED = False
    user = factories.UserFactory()
    item = _folder(users=[(user, "owner")])
    client = APIClient()
    client.force_login(user)

    answer = client.get(f"/api/v1.0/items/{item.pk}/")
    assert answer.json()["abilities"]["sync_configuration"] is False
    assert answer.json()["abilities"]["accesses_manage"] is True
    assert client.get(_url(item)).status_code == 403
    assert client.put(_url(item), {"sync_forbidden": True}, format="json").status_code == 403
    item.refresh_from_db()
    assert not item.sync_forbidden
