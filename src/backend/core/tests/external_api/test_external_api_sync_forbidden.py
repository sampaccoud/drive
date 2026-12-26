"""
What an owner or an administrator keeps off computers (Item.sync_forbidden): a desktop client
sees none of it and is told why it goes; it follows the folder it is in. Other clients of the
external API, which may not sync, see it as before.
"""

import pytest

from core import models
from core.tests.external_api.test_external_api_sync import (  # noqa: F401  # pylint: disable=unused-import
    CHANGES,
    _changes,
    _database_horizon,
    _file,
    _folder,
    _start,
    _summary,
    fixture_client,
    fixture_user,
)
from core.tests.utils.urls import reload_urls

pytestmark = pytest.mark.django_db(transaction=True)

ITEMS = "/external_api/v1.0/items/"


def _forbid(item, forbidden=True):
    """Forbid or allow syncing an item, as the web application does."""
    models.Item.objects.filter(pk=item.pk).update(sync_forbidden=forbidden)


def _tree(client, root):
    """Return the titles under a root, as a client lists them."""
    response = client.get(f"/external_api/v1.0/sync/tree/{root.pk}/")
    assert response.status_code == 200, response.json()
    return [item["title"] for item in response.json()["items"]]


@pytest.fixture(name="desktop")
def fixture_desktop(settings, client):
    """A client that syncs, and may do with items what the desktop client does."""
    settings.EXTERNAL_API = {
        **settings.EXTERNAL_API,
        "items": {
            "enabled": True,
            "actions": [
                "retrieve", "partial_update", "destroy", "children", "move", "download",
                "upload_ended",
            ],
        },
        "item_version": {"enabled": True, "actions": ["list", "create"]},
    }  # fmt: skip
    reload_urls()
    return client


def test_external_api_sync_forbidden_folder_leaves_and_comes_back(client, user):
    """Forbidden, a folder goes with its reason; allowed again, it is listed again."""
    root = _folder(title="Projects", users=[(user, "owner")])
    hr = _folder(root, title="HR")
    _file(hr, title="salaries.ods")
    _file(root, title="plan.md")
    cursor = _start(client)

    _forbid(hr)
    changes, cursor, body = _changes(client, cursor)
    assert _summary(changes) == [("remove", str(hr.pk), "sync_forbidden")]
    assert body["forbidden_roots"] == []
    assert body["holds_forbidden"] == [str(root.pk)]
    assert _tree(client, root) == ["Projects", "plan.md"]

    # Nothing of what happens in it is told.
    _file(hr, title="bonuses.ods")
    models.Item.objects.filter(pk=hr.pk).update(title="Human resources")
    changes, cursor, _ = _changes(client, cursor)
    assert changes == []

    _forbid(hr, False)
    changes, _, _ = _changes(client, cursor)
    assert _summary(changes) == [("upsert", str(hr.pk), None), ("subtree", str(hr.pk), "relist")]
    assert sorted(_tree(client, hr)) == ["Human resources", "bonuses.ods", "salaries.ods"]


def test_external_api_sync_forbidden_names_the_folders_that_contain_it(client, user):
    """Every folder above, within what the user sees, and no other."""
    top = _folder(title="Not mine")
    root = _folder(top, title="Projects", users=[(user, "owner")])
    team = _folder(root, title="Team")
    _file(_folder(team, title="2027"), sync_forbidden=True)
    _folder(root, title="Other")
    inside = team.children().get()

    expected = sorted(str(item.pk) for item in (root, team, inside))
    assert client.get(CHANGES).json()["holds_forbidden"] == expected
    _, _, body = _changes(client, _start(client))
    assert body["holds_forbidden"] == expected


def test_external_api_sync_forbidden_file_alone(client, user):
    """A single file may be kept off computers; its neighbours stay."""
    root = _folder(title="Projects", users=[(user, "owner")])
    secret = _file(root, title="secret.txt")
    _file(root, title="plan.md")
    cursor = _start(client)

    _forbid(secret)
    changes, cursor, _ = _changes(client, cursor)
    assert _summary(changes) == [("remove", str(secret.pk), "sync_forbidden")]
    assert _tree(client, root) == ["Projects", "plan.md"]

    _forbid(secret, False)
    changes, _, _ = _changes(client, cursor)
    assert _summary(changes) == [("upsert", str(secret.pk), None)]


@pytest.mark.parametrize("above", [False, True])
def test_external_api_sync_forbidden_root_is_named(client, user, above):
    """A shared folder kept off computers, or in a folder that is, is told apart from a lost one."""
    parent = _folder(title="Not mine")
    shared = _folder(parent, title="Shared", users=[(user, "editor")])
    _file(shared)
    cursor = _start(client)

    _forbid(parent if above else shared)
    _, cursor, body = _changes(client, cursor)
    assert body["roots"] == []
    assert body["forbidden_roots"] == [str(shared.pk)]
    assert client.get(CHANGES).json()["forbidden_roots"] == [str(shared.pk)]
    assert client.get(f"/external_api/v1.0/sync/tree/{shared.pk}/").status_code == 404

    _forbid(parent if above else shared, False)
    _, _, body = _changes(client, cursor)
    assert [root["id"] for root in body["roots"]] == [str(shared.pk)]
    assert body["forbidden_roots"] == []


def test_external_api_sync_forbidden_items_moved_in_and_out(client, user):
    """Moved into a folder kept off computers, an item leaves; moved out, it comes back."""
    root = _folder(title="Projects", users=[(user, "owner")])
    hr = _folder(root, title="HR", sync_forbidden=True)
    drafts = _folder(root, title="Drafts")
    _file(drafts, title="draft.txt")
    cursor = _start(client)

    drafts.refresh_from_db()
    drafts.move(hr)
    changes, cursor, _ = _changes(client, cursor)
    assert _summary(changes) == [("remove", str(drafts.pk), "sync_forbidden")]

    drafts.refresh_from_db()
    drafts.move(root)
    changes, _, _ = _changes(client, cursor)
    assert _summary(changes) == [
        ("upsert", str(drafts.pk), None),
        ("subtree", str(drafts.pk), "relist"),
    ]


def test_external_api_sync_forbidden_holds_for_restricted_folders_below(client, user):
    """A restricted folder lives in a tree of its own: the folder it is in still decides."""
    root = _folder(title="Projects", users=[(user, "owner")])
    hr = _folder(root, title="HR")
    board = _folder(hr, title="Board")
    models.Item.objects.get(pk=board.pk).restrict(user)
    board.refresh_from_db()
    assert board.depth == 1
    cursor = _start(client)
    _, cursor, body = _changes(client, cursor)
    assert {entry["title"] for entry in body["roots"]} == {"Projects", "Board"}

    _forbid(hr)
    changes, _, body = _changes(client, cursor)
    assert ("remove", str(hr.pk), "sync_forbidden") in _summary(changes)
    assert [entry["title"] for entry in body["roots"]] == ["Projects"]
    assert body["forbidden_roots"] == [str(board.pk)]


def test_external_api_sync_forbidden_item_refuses_every_route(desktop, user):
    """Reading, writing or adding to it answers 403 sync_forbidden, whatever the user's role."""
    root = _folder(title="Projects", users=[(user, "owner")])
    hr = _folder(root, title="HR", sync_forbidden=True)
    file = _file(hr, title="salaries.ods")

    answers = [
        desktop.get(f"{ITEMS}{file.pk}/"),
        desktop.get(f"{ITEMS}{file.pk}/download/"),
        desktop.patch(f"{ITEMS}{file.pk}/", {"title": "x"}, format="json"),
        desktop.delete(f"{ITEMS}{file.pk}/"),
        desktop.post(f"{ITEMS}{hr.pk}/children/", {"type": "folder", "title": "x"}, format="json"),
        desktop.post(f"{ITEMS}{file.pk}/move/", {}, format="json"),
        desktop.get(f"{ITEMS}{file.pk}/versions/"),
        desktop.post(f"{ITEMS}{file.pk}/versions/", {}, format="json"),
    ]
    assert [answer.status_code for answer in answers] == [403] * len(answers)
    assert {answer.json()["errors"][0]["code"] for answer in answers} == {"sync_forbidden"}
    file.refresh_from_db()
    assert file.title == "salaries.ods" and file.deleted_at is None


def test_external_api_sync_forbidden_content_follows_its_folder(desktop, user):
    """The rights on a folder decide, as on the web: what the client does not see goes with it."""
    root = _folder(title="Projects", users=[(user, "owner")])
    team = _folder(root, title="Team")
    hidden = _file(_folder(team, title="HR", sync_forbidden=True))
    other = _folder(root, title="Other")

    answer = desktop.post(
        f"{ITEMS}{team.pk}/move/", {"target_item_id": str(other.pk)}, format="json"
    )
    assert answer.status_code == 200
    hidden.refresh_from_db()
    assert str(other.pk) in str(hidden.path)

    assert desktop.delete(f"{ITEMS}{team.pk}/").status_code == 204
    hidden.refresh_from_db()
    assert hidden.ancestors_deleted_at is not None

    # Restored on the web, the folder has everything it had.
    models.Item.objects.get(pk=team.pk).restore()
    hidden.refresh_from_db()
    assert hidden.ancestors_deleted_at is None


@pytest.mark.parametrize("role,allowed", [("editor", False), ("administrator", True)])
def test_external_api_sync_forbidden_changes_no_right_to_delete(desktop, user, role, allowed):
    """Who may not delete a folder on the web may not from a computer, whatever it contains."""
    root = _folder(title="Projects", users=[(user, role)])
    team = _folder(root, title="Team")
    _folder(team, title="HR", sync_forbidden=True)

    answer = desktop.delete(f"{ITEMS}{team.pk}/")

    assert answer.status_code == (204 if allowed else 403)
    team.refresh_from_db()
    assert (team.deleted_at is not None) is allowed


def test_external_api_sync_forbidden_title_taken_by_a_hidden_item(desktop, user):
    """The client is told that the title is one it cannot see, not to look for a sibling."""
    root = _folder(title="Projects", users=[(user, "owner")])
    _folder(root, title="Hidden", sync_forbidden=True)
    _folder(root, title="Seen")

    codes = {}
    for title in ("Hidden", "Seen"):
        answer = desktop.post(
            f"{ITEMS}{root.pk}/children/?on_conflict=fail",
            {"type": "folder", "title": title},
            format="json",
        )
        assert answer.status_code == 409
        codes[title] = answer.json()["errors"][0]["code"]
    assert codes == {"Hidden": "title_conflict_hidden", "Seen": "title_conflict"}


@pytest.mark.parametrize("why", ["the sync API is off", "not open to this application"])
def test_external_api_sync_forbidden_says_nothing_to_a_client_that_does_not_sync(
    settings, desktop, user, why
):
    """Another application of the suite reads the item as before."""
    root = _folder(title="Projects", users=[(user, "owner")])
    hr = _folder(root, title="HR", sync_forbidden=True)
    if why == "the sync API is off":
        # As by default: its actions are listed, but it is not enabled.
        settings.EXTERNAL_API = {
            **settings.EXTERNAL_API,
            "sync": {"enabled": False, "actions": ["changes", "tree", "events"]},
        }
    else:
        settings.EXTERNAL_API_AUD_SETTINGS = {
            "some_service_provider": {"actions": {"items": ["retrieve"]}}
        }
    assert desktop.get(f"{ITEMS}{hr.pk}/").status_code == 200


def test_external_api_sync_forbidden_the_desktop_client_cannot_lift_it(desktop, user):
    """Even its owner's desktop client has no route to allow an item on computers again."""
    root = _folder(title="Projects", users=[(user, "owner")])
    hr = _folder(root, title="HR", sync_forbidden=True)

    answer = desktop.put(
        f"{ITEMS}{hr.pk}/sync-configuration/", {"sync_forbidden": False}, format="json"
    )

    assert answer.status_code in (403, 404)
    hr.refresh_from_db()
    assert hr.sync_forbidden
