"""
The sync event streams' process side: which streams a notification wakes, and the events a
stream sends (core/services/sync_events.py).
"""

import asyncio

import pytest

from core.services import sync_events
from core.services.sync_events import Hub, Stream


def _hub_with(*streams):
    hub = Hub()
    for stream in streams:
        hub.register(stream)
    return hub


def test_sync_events_a_change_under_a_root_wakes_its_streams_only():
    """A change in a folder wakes the streams of a root at that folder or above it."""
    owner = Stream("u1", [], ["a"])
    sharee = Stream("u2", [], ["a.b"])
    other = Stream("u3", [], ["z"])
    hub = _hub_with(owner, sharee, other)

    hub.dispatch("p:a.b.c")

    assert owner.changed.is_set() and sharee.changed.is_set()
    assert not other.changed.is_set()


def test_sync_events_a_shared_folder_renamed_wakes_the_user_it_is_shared_with():
    """A root in a folder is named by its own change; its neighbours' say nothing to it."""
    sharee = Stream("u2", [], ["a.b"])
    hub = _hub_with(sharee)

    hub.dispatch("p:a")
    hub.dispatch("i:c")
    assert not sharee.changed.is_set()

    hub.dispatch("i:b")
    assert sharee.changed.is_set() and not sharee.stale_roots


def test_sync_events_a_changed_access_wakes_the_user_or_team_and_renews_their_roots():
    """A user's or team's access changed: their streams wake and compute their roots again."""
    alice = Stream("u1", ["team-a"], ["a"])
    bob = Stream("u2", ["team-b"], ["b"])
    hub = _hub_with(alice, bob)

    hub.dispatch("u:u1")
    assert alice.stale_roots and not bob.changed.is_set()

    hub.dispatch("t:team-b")
    assert bob.stale_roots


def test_sync_events_new_roots_replace_the_old_ones_and_a_gone_stream_is_forgotten():
    """A stream watches its new roots only; once unregistered nothing reaches it."""
    stream = Stream("u1", ["team"], ["a"])
    hub = _hub_with(stream)

    hub.set_roots(stream, ["b"])
    hub.dispatch("p:a.x")
    assert not stream.changed.is_set()
    hub.dispatch("p:b.x")
    assert stream.changed.is_set()

    hub.unregister(stream)
    assert not hub.streams and not hub.by_root and not hub.by_root_id
    assert not hub.by_user and not hub.by_team


def test_sync_events_a_lost_listener_wakes_every_stream():
    """Notifications sent while the process did not listen are lost: every stream wakes."""
    streams = [Stream(f"u{n}", [], [f"r{n}"]) for n in range(3)]
    hub = _hub_with(*streams)

    hub.wake_all()

    assert all(stream.changed.is_set() and stream.stale_roots for stream in streams)


@pytest.fixture(name="fast")
def fixture_fast(monkeypatch):
    """Short intervals for the timing tests."""
    monkeypatch.setattr(sync_events, "EVENT_INTERVAL", 0.2)
    monkeypatch.setattr(sync_events, "KEEPALIVE_INTERVAL", 0.15)


async def _next(events, timeout=1.0):
    return await asyncio.wait_for(anext(events), timeout)


@pytest.mark.asyncio
@pytest.mark.usefixtures("fast")
async def test_sync_events_a_stream_says_retry_then_changed_once_for_changes_together():
    """Changes that come within the interval are one event; a quiet stream gets a comment."""
    stream = Stream("u1", [], ["a"])

    async def refresh_roots():
        return ["a"]

    events = sync_events.events(stream, refresh_roots, expires_in=5)
    assert await _next(events) == "retry: 5000\n\n"

    stream.wake()
    assert await _next(events) == "event: changed\ndata: {}\n\n"
    stream.wake()
    stream.wake()
    loop = asyncio.get_running_loop()
    started = loop.time()
    assert await _next(events) == "event: changed\ndata: {}\n\n"
    assert loop.time() - started >= 0.15

    assert await _next(events) == ": keep-alive\n\n"
    await events.aclose()


@pytest.mark.asyncio
@pytest.mark.usefixtures("fast")
async def test_sync_events_a_stream_renews_its_roots_after_an_access_change_and_ends_in_time():
    """Roots are computed again before the event; the stream ends when the token expires."""
    stream = Stream("u1", [], ["a"])
    sync_events.hub.register(stream)
    calls = []

    async def refresh_roots():
        calls.append(1)
        return ["a", "b"]

    try:
        events = sync_events.events(stream, refresh_roots, expires_in=0.5)
        await _next(events)
        sync_events.hub.dispatch("u:u1")
        assert await _next(events) == "event: changed\ndata: {}\n\n"
        assert calls == [1] and stream.root_paths == {"a", "b"}
        assert stream in sync_events.hub.by_root["b"]

        remaining = [event async for event in events]
        assert all(event == ": keep-alive\n\n" for event in remaining)
    finally:
        sync_events.hub.unregister(stream)


@pytest.mark.asyncio
@pytest.mark.usefixtures("fast")
async def test_sync_events_a_client_no_longer_allowed_hears_of_nothing_and_the_stream_ends():
    """Asked before each event: a client signed out meanwhile is not told something changed."""
    stream = Stream("u1", [], ["a"])
    allowed = [True]

    async def refresh_roots():
        return ["a"]

    async def still_allowed():
        return allowed[0]

    events = sync_events.events(stream, refresh_roots, expires_in=5, still_allowed=still_allowed)
    assert await _next(events) == "retry: 5000\n\n"
    stream.wake()
    assert await _next(events) == "event: changed\ndata: {}\n\n"

    allowed[0] = False
    stream.wake()
    with pytest.raises(StopAsyncIteration):
        await _next(events)
