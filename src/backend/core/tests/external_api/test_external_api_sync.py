"""The sync API: the changes of a user's scope since a cursor, and the subtree of a root."""

from datetime import timedelta
from io import StringIO

from django.core.management import call_command
from django.db import connection, connections
from django.utils import timezone

import pytest
from rest_framework.test import APIClient

from core import factories, models
from core.services import sync
from core.tasks.item import process_item_purge
from core.tests.utils.urls import reload_urls

# Each write commits in its own transaction, as in production, to get its own id.
pytestmark = pytest.mark.django_db(transaction=True)

CHANGES = "/external_api/v1.0/sync/changes/"


@pytest.fixture(autouse=True)
def _database_horizon(monkeypatch):
    """
    Serve the transactions of this test database only. The horizon waits for every running
    transaction of the server, and parallel test workers keep some open in their databases.
    """

    def horizon():
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_snapshot_xmax(pg_current_snapshot())::text::bigint")
            next_xid = cursor.fetchone()[0]
            cursor.execute(
                "SELECT min(backend_xid::text::bigint) FROM pg_stat_activity "
                "WHERE datname = current_database() AND backend_xid IS NOT NULL"
            )
            running = cursor.fetchone()[0]
        return min(running, next_xid) if running else next_xid, next_xid

    monkeypatch.setattr(sync, "horizon", horizon)


@pytest.fixture(name="client")
def fixture_client(settings, resource_server_backend, user_token):  # pylint: disable=unused-argument
    """A sync client of the user of the token."""
    settings.EXTERNAL_API = {
        **settings.EXTERNAL_API,
        "sync": {"enabled": True, "actions": ["changes", "tree"]},
    }
    reload_urls()
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {user_token}")
    return client


@pytest.fixture(name="user")
def fixture_user(user_specific_sub):
    """The user of the token."""
    return user_specific_sub


def _folder(parent=None, **kwargs):
    """Create a folder."""
    return factories.ItemFactory(parent=parent, type=models.ItemTypeChoices.FOLDER, **kwargs)


def _file(parent, **kwargs):
    """Create a file, ready unless told otherwise."""
    kwargs.setdefault("update_upload_state", models.ItemUploadStateChoices.READY)
    return factories.ItemFactory(
        parent=parent, type=models.ItemTypeChoices.FILE, filename="a.txt", **kwargs
    )


def _start(client):
    """Return the cursor of a client that just listed its roots."""
    response = client.get(CHANGES)
    assert response.status_code == 200, response.json()
    return response.json()["cursor"]


def _changes(client, cursor, **params):
    """Return every change since a cursor, following pages, and the last cursor."""
    changes = []
    while True:
        response = client.get(CHANGES, {"cursor": cursor, **params})
        assert response.status_code == 200, response.json()
        body = response.json()
        changes += body["changes"]
        cursor = body["cursor"]
        if not body["has_more"]:
            return changes, cursor, body


def _summary(changes):
    """Describe changes in a comparable form."""
    return [
        (
            change["op"],
            change.get("item", {}).get("id") or change["id"],
            change.get("reason") or change.get("action"),
        )
        for change in changes
    ]


def test_external_api_sync_without_a_cursor_gives_the_roots(client, user):
    """Without a cursor: the roots, how the user reaches them, a cursor and no changes."""
    mine = _folder(users=[(user, "owner")])
    _folder(parent=mine, users=[(user, "owner")])
    shared = _folder(users=[(user, "editor")])
    public = _folder(link_reach="public")
    models.LinkTrace.objects.create(item=public, user=user)
    _folder()

    body = client.get(CHANGES).json()

    assert body["reset"] is True
    assert body["changes"] == []
    roots = {root["id"]: root for root in body["roots"]}
    assert set(roots) == {str(mine.pk), str(shared.pk), str(public.pk)}
    assert roots[str(mine.pk)]["access"] == "owner"
    assert roots[str(mine.pk)]["owned"] is True
    assert roots[str(shared.pk)]["access"] == "direct"
    assert roots[str(shared.pk)]["user_role"] == "editor"
    assert roots[str(public.pk)]["access"] == "link"


def test_external_api_sync_roots_say_who_shared_them(client, user, mock_user_teams):
    """
    A shared root names who shared it, the person of a direct access winning over a team's;
    an owned root, a root opened by a link and an access granted before it was recorded do not.
    """
    mock_user_teams.return_value = ["lasuite"]
    lea = factories.UserFactory(full_name="Léa Moreau")
    paul = factories.UserFactory(full_name="Paul Martin")
    by_name = _folder()
    factories.UserItemAccessFactory(item=by_name, user=user, role="reader", granted_by=lea)
    factories.TeamItemAccessFactory(item=by_name, team="lasuite", role="reader", granted_by=paul)
    by_team = _folder()
    factories.TeamItemAccessFactory(item=by_team, team="lasuite", role="editor", granted_by=paul)
    unknown = _folder(users=[(user, "reader")])
    mine = _folder(users=[(user, "owner")])
    public = _folder(link_reach="public")
    models.LinkTrace.objects.create(item=public, user=user)

    roots = {root["id"]: root for root in client.get(CHANGES).json()["roots"]}

    assert roots[str(by_name.pk)]["shared_by"] == {"id": str(lea.pk), "full_name": "Léa Moreau"}
    assert roots[str(by_team.pk)]["access"] == "team"
    assert roots[str(by_team.pk)]["shared_by"]["full_name"] == "Paul Martin"
    assert roots[str(unknown.pk)]["shared_by"] is None
    assert roots[str(mine.pk)]["shared_by"] is None
    assert roots[str(public.pk)]["shared_by"] is None


def test_external_api_sync_a_root_opened_by_its_link_gives_the_link_role(client, user):
    """Reached by its link only, a root and its items carry the role of the link."""
    public = _folder(link_reach="authenticated", link_role="editor")
    child = _file(public)
    models.LinkTrace.objects.create(item=public, user=user)

    roots = client.get(CHANGES).json()["roots"]
    items = client.get(f"/external_api/v1.0/sync/tree/{public.pk}/").json()["items"]

    assert [(root["access"], root["user_role"]) for root in roots] == [("link", "editor")]
    assert {item["id"]: item["user_role"] for item in items} == {
        str(public.pk): "editor",
        str(child.pk): "editor",
    }


def test_external_api_sync_tree_is_flat_ordered_and_paged(client, user):
    """The subtree of a root, root first, parents before children, by pages."""
    root = _folder(users=[(user, "owner")])
    docs = _folder(parent=root, title="Docs")
    deep = _folder(parent=docs, title="Deep")
    file = _file(deep)
    _file(root, update_upload_state=models.ItemUploadStateChoices.PENDING)

    first = client.get(f"/external_api/v1.0/sync/tree/{root.pk}/", {"limit": 2}).json()
    second = client.get(
        f"/external_api/v1.0/sync/tree/{root.pk}/", {"limit": 2, "cursor": first["next"]}
    ).json()

    assert [item["id"] for item in first["items"]] == [str(root.pk), str(docs.pk)]
    assert "changes_cursor" in first
    assert [item["id"] for item in second["items"]] == [str(deep.pk), str(file.pk)]
    assert second["next"] is None
    assert "changes_cursor" not in second
    assert second["items"][1]["parent_id"] == str(deep.pk)


@pytest.mark.usefixtures("user")
def test_external_api_sync_tree_of_a_root_out_of_reach(client):
    """A root the user cannot read is not found."""
    response = client.get(f"/external_api/v1.0/sync/tree/{_folder().pk}/")

    assert response.status_code == 404


SYNC_ITEM_FIELDS = {
    "id",
    "parent_id",
    "type",
    "title",
    "size",
    "mimetype",
    "content_hash",
    "content_version",
    "upload_state",
    "target",
    "is_locked",
    "user_role",
    "abilities",
    "creator",
    "created_at",
    "updated_at",
}


def test_external_api_sync_items_carry_only_what_a_sync_client_reads(client, user):
    """
    Items of the tree and of the feed have the sync fields only: no display fields, the four
    abilities the client acts on, and who added the item.
    """
    adder = factories.UserFactory(full_name="Toto Martin")
    root = _folder(users=[(user, "reader")])
    cursor = _start(client)
    file = _file(root, creator=adder, title="Budget.xlsx")

    tree = client.get(f"/external_api/v1.0/sync/tree/{root.pk}/").json()["items"]
    changes, _, _ = _changes(client, cursor)

    fed = next(change["item"] for change in changes if change["item"]["id"] == str(file.pk))
    listed = next(item for item in tree if item["id"] == str(file.pk))
    for item in (fed, listed):
        assert set(item) == SYNC_ITEM_FIELDS
        assert item["abilities"] == {
            "children_create": False,
            "update": False,
            "move": False,
            "destroy": False,
        }
        assert item["user_role"] == "reader"
        assert item["parent_id"] == str(root.pk)
        assert item["creator"]["full_name"] == "Toto Martin"
    assert set(tree[0]) == SYNC_ITEM_FIELDS


def test_external_api_sync_writes_come_as_current_states_parents_first(client, user):
    """Several writes to an item give one change; a parent comes before its child."""
    root = _folder(users=[(user, "owner")])
    cursor = _start(client)
    parent = _folder(parent=root, title="Parent")
    child = _folder(parent=parent, title="Child")
    models.Item.objects.filter(pk=parent.pk).update(title="Renamed")
    models.Item.objects.filter(pk=parent.pk).update(title="Final")

    changes, _, body = _changes(client, cursor)

    assert body["reset"] is False
    assert _summary(changes) == [("upsert", str(parent.pk), None), ("upsert", str(child.pk), None)]
    assert changes[0]["item"]["title"] == "Final"


def test_external_api_sync_replaying_a_cursor_gives_the_same_page(client, user):
    """A page can be fetched again after a crash: it gives the same changes."""
    root = _folder(users=[(user, "owner")])
    cursor = _start(client)
    _folder(parent=root)

    first, _, _ = _changes(client, cursor)
    again, _, _ = _changes(client, cursor)

    assert _summary(first) == _summary(again)


def test_external_api_sync_pages_lose_nothing(client, user):
    """Small pages should serve every change once."""
    root = _folder(users=[(user, "owner")])
    cursor = _start(client)
    created = {str(_folder(parent=root).pk) for _ in range(7)}

    changes, _, _ = _changes(client, cursor, limit=2)

    assert {change["item"]["id"] for change in changes} == created


def test_external_api_sync_move_trash_and_purge(client, user):
    """Moves inside the scope are upserts; trash and purge are removals with their reason."""
    root = _folder(users=[(user, "owner")])
    first, second = _folder(parent=root), _folder(parent=root)
    trashed, purged = _folder(parent=root), _folder(parent=root)
    cursor = _start(client)

    first.move(second)
    trashed.soft_delete()
    purged.soft_delete()
    purged.refresh_from_db()
    purged.hard_delete()
    process_item_purge(purged.pk)
    changes, _, _ = _changes(client, cursor)

    summary = _summary(changes)
    assert ("upsert", str(first.pk), None) in summary
    assert ("remove", str(trashed.pk), "trashed") in summary
    assert ("remove", str(purged.pk), "purged") in summary
    moved = next(change for change in changes if change.get("item", {}).get("id") == str(first.pk))
    assert moved["item"]["parent_id"] == str(second.pk)


def test_external_api_sync_moved_out_and_in(client, user):
    """A folder moved out of the scope leaves; one moved in must be listed again."""
    root = _folder(users=[(user, "owner")])
    elsewhere = _folder()
    leaving = _folder(parent=root)
    coming = _folder(parent=elsewhere)
    cursor = _start(client)

    leaving.move(elsewhere)
    coming.move(root)
    changes, _, _ = _changes(client, cursor)

    summary = _summary(changes)
    assert ("remove", str(leaving.pk), "moved_out") in summary
    assert ("upsert", str(coming.pk), None) in summary
    assert ("subtree", str(coming.pk), "relist") in summary
    assert summary.index(("upsert", str(coming.pk), None)) < summary.index(
        ("subtree", str(coming.pk), "relist")
    )


def test_external_api_sync_restored_folder_is_listed_again(client, user):
    """A restored folder comes back with its subtree, which the client lists again."""
    root = _folder(users=[(user, "owner")])
    folder = _folder(parent=root)
    _folder(parent=folder)
    folder.soft_delete()
    cursor = _start(client)

    folder.refresh_from_db()
    folder.restore()
    changes, _, _ = _changes(client, cursor)

    assert ("subtree", str(folder.pk), "relist") in _summary(changes)


def test_external_api_sync_access_lost_and_role_changed(client, user):
    """A withdrawn share removes the root; a changed role applies to the subtree."""
    lost = _folder()
    access = factories.UserItemAccessFactory(item=lost, user=user, role="editor")
    changed = _folder()
    other = factories.UserItemAccessFactory(item=changed, user=user, role="editor")
    cursor = _start(client)

    access.delete()
    other.role = "reader"
    other.save()
    changes, _, body = _changes(client, cursor)

    summary = _summary(changes)
    assert ("remove", str(lost.pk), "access_lost") in summary
    assert str(lost.pk) not in {root["id"] for root in body["roots"]}
    role = next(change for change in changes if change.get("action") == "role")
    assert role["id"] == str(changed.pk)
    assert role["user_role"] == "reader"


def test_external_api_sync_suspicious_file_is_blocked(client, user):
    """A file the antivirus blocks leaves the view of everyone but its creator."""
    root = _folder(users=[(user, "owner")])
    file = _file(root)
    cursor = _start(client)

    models.Item.objects.filter(pk=file.pk).update(upload_state="suspicious")
    changes, _, _ = _changes(client, cursor)

    assert _summary(changes) == [("remove", str(file.pk), "blocked")]


def test_external_api_sync_a_running_transaction_is_never_skipped(client, user):
    """
    A change of a transaction that started before a page and commits after it should come in
    a later page, even though changes committed meanwhile have larger ids.
    """
    root = _folder(users=[(user, "owner")])
    slow_item, fast_item = _folder(parent=root), _folder(parent=root)
    cursor = _start(client)
    slow = connections.create_connection("default")
    try:
        slow.set_autocommit(False)
        with slow.cursor() as db_cursor:
            db_cursor.execute("UPDATE drive_item SET title = 'slow' WHERE id = %s", [slow_item.pk])
        models.Item.objects.filter(pk=fast_item.pk).update(title="fast")

        during, cursor, _ = _changes(client, cursor)
        slow.commit()
    finally:
        slow.close()
    after, _, _ = _changes(client, cursor)

    assert during == []
    assert {change["item"]["title"] for change in after} == {"slow", "fast"}


def test_external_api_sync_cursor_after_a_purge_of_the_log(client, user):
    """A cursor older than the purged log entries should be refused with cursor_expired."""
    root = _folder(users=[(user, "owner")])
    cursor = _start(client)
    factories.UserItemAccessFactory(item=_folder(parent=root), user=factories.UserFactory())
    models.ItemChangeLog.objects.update(created_at=timezone.now() - timedelta(days=31))

    call_command("purge_sync_change_log", stdout=StringIO())
    response = client.get(CHANGES, {"cursor": cursor})

    assert response.status_code == 410
    assert response.json()["errors"][0]["code"] == "cursor_expired"


@pytest.mark.usefixtures("user")
def test_external_api_sync_cursor_invalid_or_from_another_database(client):
    """A malformed cursor is refused; one from the future comes from another database."""
    assert client.get(CHANGES, {"cursor": "not a cursor"}).status_code == 400
    future = sync.Cursor(2**60).encode()

    assert client.get(CHANGES, {"cursor": future}).status_code == 410


@pytest.mark.usefixtures("resource_server_backend_conf")
def test_external_api_sync_disabled_by_default(user_token):
    """The sync routes exist only when the setting opens them."""
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {user_token}")

    assert client.get(CHANGES).status_code == 404
