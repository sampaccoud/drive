"""
The sync event streams: the change feed's triggers notify the `drive_sync` channel when a
transaction commits (migration 0051), and GET sync/events/ turns the notifications of a
client's scope into server-sent events (core/external_api/events.py).
"""

import asyncio
import select
import uuid

from django.db import connections, transaction
from django.test import AsyncClient

import psycopg
import pytest
import pytest_asyncio
import responses
from asgiref.sync import sync_to_async

from core import factories, models
from core.services import sync_events
from core.tests.utils.urls import reload_urls

pytestmark = pytest.mark.django_db(transaction=True)

EVENTS = "/external_api/v1.0/sync/events/"


@pytest.fixture(name="listener")
def fixture_listener():
    """A connection of its own that listens to the channel, as an ASGI process does."""
    conn = psycopg.connect(**sync_events.Hub().conninfo(), autocommit=True)
    conn.execute(f"LISTEN {sync_events.CHANNEL}")

    def received():
        select.select([conn], [], [], 0.5)
        return sorted({notify.payload for notify in conn.notifies(timeout=0.1)})

    yield received
    conn.close()


def _root(**kwargs):
    return factories.ItemFactory(parent=None, type=models.ItemTypeChoices.FOLDER, **kwargs)


def test_sync_events_trigger_a_change_notifies_its_parent_path(listener):
    """A new item notifies its folder's path; a root notifies its own path."""
    root = _root(title="Projects")
    assert listener() == [f"p:{root.path}"]

    factories.ItemFactory(parent=root, type=models.ItemTypeChoices.FILE)
    assert listener() == [f"p:{root.path}"]


def test_sync_events_trigger_a_folder_of_many_files_is_one_notification(listener):
    """Equal notifications of one transaction are delivered once."""
    root = _root()
    listener()
    with transaction.atomic():
        for _ in range(20):
            factories.ItemFactory(parent=root, type=models.ItemTypeChoices.FILE)

    assert listener() == [f"p:{root.path}"]


def test_sync_events_trigger_a_rolled_back_change_notifies_nothing(listener):
    """Nothing is delivered for a transaction that does not commit."""
    root = _root()
    listener()
    with pytest.raises(RuntimeError), transaction.atomic():
        models.Item.objects.filter(pk=root.pk).update(title="never")
        raise RuntimeError

    assert listener() == []


def test_sync_events_trigger_a_change_no_client_sees_notifies_nothing(listener):
    """A field no client sees changes no stamp, and notifies nothing."""
    root = _root()
    listener()
    models.Item.objects.filter(pk=root.pk).update(description="not synced")

    assert listener() == []


def test_sync_events_trigger_a_share_and_its_removal_notify_the_user(listener):
    """An access given or removed notifies its user and the item's place."""
    root = _root()
    user = factories.UserFactory()
    listener()

    access = factories.UserItemAccessFactory(item=root, user=user, role="reader")
    assert listener() == [f"p:{root.path}", f"u:{user.pk}"]

    access.delete()
    assert listener() == [f"p:{root.path}", f"u:{user.pk}"]


def test_sync_events_trigger_a_very_deep_path_never_refuses_the_change(listener):
    """PostgreSQL refuses a payload of 8,000 bytes: the path is cut, the change goes through."""
    path = ".".join(str(uuid.uuid4()) for _ in range(230))
    models.ItemChangeLog.objects.create(
        item_id=uuid.uuid4(), kind=models.ItemChangeLog.Kind.MOVED, path=path
    )
    assert listener() == ["p:" + ".".join(path.split(".")[:200])]


def test_sync_events_trigger_a_team_share_notifies_the_team(listener):
    """An access given to a team notifies that team."""
    root = _root()
    listener()

    factories.TeamItemAccessFactory(item=root, team="designers", role="reader")
    assert listener() == [f"p:{root.path}", "t:designers"]


def test_sync_events_trigger_a_shared_item_notifies_itself_and_its_sibling_does_not(listener):
    """An item of a folder shared on its own, or opened by a link, is named by its change."""
    root = _root()
    shared, opened, sibling = [
        factories.ItemFactory(parent=root, type=models.ItemTypeChoices.FILE) for _ in range(3)
    ]
    factories.UserItemAccessFactory(item=shared, role="reader")
    models.LinkTrace.objects.create(item=opened, user=factories.UserFactory())
    listener()

    for item, expected in (
        (shared, [f"i:{shared.pk}", f"p:{root.path}"]),
        (opened, [f"i:{opened.pk}", f"p:{root.path}"]),
        (sibling, [f"p:{root.path}"]),
    ):
        models.Item.objects.filter(pk=item.pk).update(title="renamed")
        assert listener() == expected


def test_sync_events_trigger_a_move_notifies_the_old_and_the_new_place(listener):
    """Who loses a moved item hears of it as much as who gains it."""
    source, target = _root(), _root()
    item = factories.ItemFactory(parent=source, type=models.ItemTypeChoices.FILE)
    listener()

    item.move(target)

    assert set(listener()) >= {f"p:{source.path}", f"p:{target.path}"}


# The view


@pytest.fixture(name="events_settings")
def fixture_events_settings(settings, resource_server_backend):  # pylint: disable=unused-argument
    """The sync API with its event streams."""
    settings.EXTERNAL_API = {
        **settings.EXTERNAL_API,
        "sync": {"enabled": True, "actions": ["changes", "tree", "events"]},
    }
    reload_urls()
    return settings


@pytest_asyncio.fixture(name="stop_listener")
async def fixture_stop_listener():
    """Close the process's listening connection after the test, or the database stays busy."""
    yield
    await sync_events.hub.stop()
    # The test's own writes ran in a thread of their own.
    await sync_to_async(connections.close_all)()


async def _read(response, timeout=3.0):
    return (await asyncio.wait_for(anext(response.streaming_content), timeout)).decode()


@pytest.mark.asyncio
@pytest.mark.usefixtures("events_settings", "stop_listener")
async def test_sync_events_view_a_change_in_the_scope_reaches_the_stream(
    user_specific_sub, user_token
):
    """The stream opens with retry, then says changed when an item of the scope changes."""
    root = await sync_to_async(_root)(title="Projects", users=[(user_specific_sub, "owner")])
    other = await sync_to_async(_root)(title="Not mine")

    response = await AsyncClient().get(
        EVENTS, headers={"Authorization": f"Bearer {user_token}", "Accept": "text/event-stream"}
    )
    assert response.status_code == 200
    assert response["Content-Type"] == "text/event-stream"
    assert await _read(response) == "retry: 5000\n\n"

    await sync_to_async(models.Item.objects.filter(pk=other.pk).update)(title="Still not mine")
    await asyncio.sleep(0.5)
    assert not any(stream.changed.is_set() for stream in sync_events.hub.streams)

    await sync_to_async(models.Item.objects.filter(pk=root.pk).update)(title="Projects 2027")
    assert await _read(response) == "event: changed\ndata: {}\n\n"
    await response.streaming_content.aclose()


@pytest.mark.asyncio
@pytest.mark.usefixtures("events_settings", "stop_listener")
async def test_sync_events_view_nothing_is_said_of_what_happens_next_to_a_shared_item(
    user_specific_sub, user_token
):
    """Who sees one item of a folder is not told when the others change."""

    def _items():
        folder = _root(title="Not mine")
        shared, sibling = [
            factories.ItemFactory(parent=folder, type=models.ItemTypeChoices.FOLDER)
            for _ in range(2)
        ]
        factories.UserItemAccessFactory(item=shared, user=user_specific_sub, role="reader")
        return folder, shared, sibling

    folder, shared, sibling = await sync_to_async(_items)()
    response = await AsyncClient().get(
        EVENTS, headers={"Authorization": f"Bearer {user_token}", "Accept": "text/event-stream"}
    )
    assert await _read(response) == "retry: 5000\n\n"

    rename = sync_to_async(
        lambda item, title: models.Item.objects.filter(pk=item.pk).update(title=title)
    )
    await rename(sibling, "Not theirs to know")
    await sync_to_async(factories.ItemFactory)(parent=folder, type=models.ItemTypeChoices.FILE)
    await asyncio.sleep(0.5)
    assert not any(stream.changed.is_set() for stream in sync_events.hub.streams)

    await rename(shared, "Theirs")
    assert await _read(response) == "event: changed\ndata: {}\n\n"
    await response.streaming_content.aclose()


@pytest.mark.asyncio
@pytest.mark.usefixtures("events_settings", "stop_listener")
async def test_sync_events_view_a_new_share_reaches_the_stream_and_becomes_watched(
    user_specific_sub, user_token
):
    """A share received wakes the stream, which then watches the new root too."""
    response = await AsyncClient().get(
        EVENTS, headers={"Authorization": f"Bearer {user_token}", "Accept": "text/event-stream"}
    )
    assert await _read(response) == "retry: 5000\n\n"

    shared = await sync_to_async(_root)(title="Team")
    await sync_to_async(factories.UserItemAccessFactory)(
        item=shared, user=user_specific_sub, role="reader"
    )
    assert await _read(response) == "event: changed\ndata: {}\n\n"

    await asyncio.sleep(sync_events.EVENT_INTERVAL)
    await sync_to_async(models.Item.objects.filter(pk=shared.pk).update)(title="Team 2027")
    assert await _read(response) == "event: changed\ndata: {}\n\n"
    await response.streaming_content.aclose()


@pytest.mark.asyncio
@pytest.mark.usefixtures("stop_listener", "user_specific_sub")
async def test_sync_events_view_a_user_keeps_a_bounded_number_of_streams(
    events_settings, user_token
):
    """One stream too many closes the user's oldest, not the new one."""
    events_settings.SYNC_EVENTS_MAX_PER_USER = 2
    responses = []
    for _ in range(3):
        response = await AsyncClient().get(
            EVENTS, headers={"Authorization": f"Bearer {user_token}"}
        )
        assert response.status_code == 200
        assert await _read(response) == "retry: 5000\n\n"
        responses.append(response)

    with pytest.raises(StopAsyncIteration):
        await _read(responses[0])
    assert len(sync_events.hub.streams) == 2
    for response in responses[1:]:
        await response.streaming_content.aclose()


@pytest.mark.asyncio
async def test_sync_events_view_without_the_events_action_or_a_token_is_refused(
    settings,
    resource_server_backend,  # pylint: disable=unused-argument
    user_specific_sub,  # pylint: disable=unused-argument
    user_token,
):
    """The stream follows the sync API's configuration and authentication."""
    settings.EXTERNAL_API = {
        **settings.EXTERNAL_API,
        "sync": {"enabled": True, "actions": ["changes", "tree"]},
    }
    await sync_to_async(reload_urls)()

    response = await AsyncClient().get(
        EVENTS, headers={"Authorization": f"Bearer {user_token}", "Accept": "text/event-stream"}
    )
    assert response.status_code == 403

    response = await AsyncClient().get(EVENTS)
    assert response.status_code == 401


@pytest.mark.asyncio
@pytest.mark.usefixtures("events_settings", "stop_listener")
async def test_sync_events_view_a_token_no_longer_active_ends_the_stream_without_an_event(
    user_specific_sub, user_token, resource_server_backend
):
    """A computer signed out (its token revoked) hears of no change: the stream ends."""
    root = await sync_to_async(_root)(title="Projects", users=[(user_specific_sub, "owner")])
    response = await AsyncClient().get(
        EVENTS, headers={"Authorization": f"Bearer {user_token}", "Accept": "text/event-stream"}
    )
    assert response.status_code == 200
    assert await _read(response) == "retry: 5000\n\n"

    resource_server_backend.replace(
        responses.POST, "https://oidc.example.com/introspect", json={"active": False}
    )
    await sync_to_async(models.Item.objects.filter(pk=root.pk).update)(title="Projects 2027")
    with pytest.raises(StopAsyncIteration):
        await _read(response)
