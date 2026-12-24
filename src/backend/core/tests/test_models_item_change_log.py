"""The transaction stamp of items and the change log that sync clients read."""

from django.db import connection, connections, transaction

import pytest

from core import factories, models
from core.tasks.item import process_item_purge

# Each write must commit in its own transaction to get its own transaction id.
pytestmark = pytest.mark.django_db(transaction=True)


def _xid(item):
    """Return the transaction stamp of an item, as stored."""
    return models.Item.objects.values_list("sync_xid", flat=True).get(pk=item.pk)


def _kinds(item):
    """Return the kinds of the changes logged for an item, oldest first."""
    return list(
        models.ItemChangeLog.objects.filter(item_id=item.pk)
        .order_by("id")
        .values_list("kind", flat=True)
    )


def test_models_item_sync_xid_set_on_creation():
    """A new item should carry the id of the transaction that created it."""
    with transaction.atomic():
        item = factories.ItemFactory(type=models.ItemTypeChoices.FOLDER)
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_current_xact_id()::text::bigint")
            current = cursor.fetchone()[0]

    assert _xid(item) == current


@pytest.mark.parametrize(
    ("field", "value"),
    [("title", "renamed"), ("link_reach", "public"), ("upload_state", "suspicious")],
)
def test_models_item_sync_xid_bumped_by_a_visible_change(field, value):
    """A change a sync client sees should stamp the item with the new transaction."""
    item = factories.ItemFactory(type=models.ItemTypeChoices.FILE, filename="a.txt")
    before = _xid(item)

    models.Item.objects.filter(pk=item.pk).update(**{field: value})

    assert _xid(item) > before


def test_models_item_sync_xid_kept_by_another_change():
    """A change no sync client sees should keep the stamp, even if the save writes it."""
    item = factories.ItemFactory(type=models.ItemTypeChoices.FOLDER)
    before = _xid(item)

    models.Item.objects.filter(pk=item.pk).update(description="new", sync_xid=1)

    assert _xid(item) == before


def test_models_item_move_stamps_the_item_not_its_descendants():
    """A move changes the parent of the item only: its descendants keep their stamp."""
    first = factories.ItemFactory(type=models.ItemTypeChoices.FOLDER)
    second = factories.ItemFactory(type=models.ItemTypeChoices.FOLDER)
    moved = factories.ItemFactory(parent=first, type=models.ItemTypeChoices.FOLDER)
    child = factories.ItemFactory(parent=moved, type=models.ItemTypeChoices.FOLDER)
    old_path = str(moved.path)
    moved_before, child_before = _xid(moved), _xid(child)

    moved.move(second)

    assert _xid(moved) > moved_before
    assert _xid(child) == child_before
    log = models.ItemChangeLog.objects.get(item_id=moved.pk)
    assert log.kind == "moved"
    assert str(log.path) == old_path
    assert log.sync_xid == _xid(moved)


def test_models_item_trash_and_restore():
    """Trashing stamps the item only; its restoration is logged so clients list it again."""
    folder = factories.ItemFactory(type=models.ItemTypeChoices.FOLDER)
    child = factories.ItemFactory(parent=folder, type=models.ItemTypeChoices.FOLDER)
    folder_before, child_before = _xid(folder), _xid(child)

    folder.soft_delete()

    assert _xid(folder) > folder_before
    assert _xid(child) == child_before

    folder.refresh_from_db()
    folder.restore()

    assert _kinds(folder) == ["restored"]
    assert not _kinds(child)


def test_models_item_accesses_are_logged():
    """Granting, changing and withdrawing an access should each log a change."""
    item = factories.ItemFactory(type=models.ItemTypeChoices.FOLDER)
    user = factories.UserFactory()

    access = factories.UserItemAccessFactory(item=item, user=user, role="reader")
    access.role = "editor"
    access.save()
    access.delete()
    factories.TeamItemAccessFactory(item=item, team="team-a")

    logs = list(models.ItemChangeLog.objects.filter(item_id=item.pk).order_by("id"))
    assert [(log.kind, log.user_id, log.team) for log in logs] == [
        ("access_added", user.pk, ""),
        ("access_changed", user.pk, ""),
        ("access_removed", user.pk, ""),
        ("access_added", None, "team-a"),
    ]


def test_models_item_link_traces_are_logged():
    """A root opened through a link, then forgotten, should log both."""
    item = factories.ItemFactory(type=models.ItemTypeChoices.FOLDER, link_reach="public")
    user = factories.UserFactory()

    trace = models.LinkTrace.objects.create(item=item, user=user)
    trace.delete()

    assert _kinds(item) == ["link_added", "link_removed"]


def test_models_item_purge_is_logged():
    """The purge of an item should log it with its last path, once for the whole subtree."""
    folder = factories.ItemFactory(type=models.ItemTypeChoices.FOLDER)
    child = factories.ItemFactory(parent=folder, type=models.ItemTypeChoices.FOLDER)
    path = str(folder.path)
    folder.soft_delete()
    folder.refresh_from_db()
    folder.hard_delete()

    process_item_purge(folder.pk)

    log = models.ItemChangeLog.objects.get(item_id=folder.pk, kind="purged")
    assert str(log.path) == path
    assert not models.ItemChangeLog.objects.filter(item_id=child.pk, kind="purged").exists()


def test_models_item_sync_xid_of_concurrent_transactions():
    """
    A transaction that started first keeps the smaller id even if it commits last: a reader
    must not skip it. The sync API serves only the ids below the oldest running transaction.
    """
    slow = connections.create_connection("default")
    try:
        slow.set_autocommit(False)
        with slow.cursor() as cursor:
            cursor.execute("SELECT pg_current_xact_id()::text::bigint")
            slow_xid = cursor.fetchone()[0]

            fast = factories.ItemFactory(type=models.ItemTypeChoices.FOLDER)
            with connection.cursor() as reader:
                reader.execute("SELECT pg_snapshot_xmin(pg_current_snapshot())::text::bigint")
                horizon = reader.fetchone()[0]
        slow.commit()
    finally:
        slow.close()

    assert slow_xid < _xid(fast)
    # The slow transaction was running: the horizon stops before it, so a reader serves the
    # fast change only once the slow one has committed.
    assert horizon <= slow_xid
