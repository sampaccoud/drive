"""
The sync event streams: Drive tells each desktop client "look now" when something changed in
its scope, and the client reads the changes with sync/changes/ from its cursor as before.

The change feed's triggers notify the `drive_sync` channel (migration 0051) when a transaction
commits. Each ASGI process holds one connection that listens to it, whatever its number of
streams, and wakes the streams the notification concerns:

- `p:<path>`, the parent path of a changed item (its own path for a root): the streams of a
  root at that path or above;
- `i:<id>`, a changed item shared on its own: the streams that have it as a root. What changes
  next to it wakes nobody who cannot see it;
- `u:<id>` / `t:<name>`: the streams of that user or team, whose roots are computed again.

Nothing is stored about who is connected: a process that restarts drops its streams, the
clients reconnect and catch up from their cursor. A lost notification costs nothing either,
since every client still polls as a safety net.
"""

import asyncio
import itertools
import logging

from django.conf import settings
from django.db import connections

import psycopg

logger = logging.getLogger(__name__)

CHANNEL = "drive_sync"

# A stream sends at most one event in this time, however many changes it sees.
EVENT_INTERVAL = 2.0
# A comment keeps proxies from closing a quiet stream.
KEEPALIVE_INTERVAL = 25.0
# What the client waits before it reconnects, in milliseconds.
RETRY_MS = 5000
# The listener's connection, when lost, is opened again after this time, at most.
RECONNECT_MAX = 30.0


def _prefixes(path):
    """Return a path and every path above it: a.b.c, a.b, a."""
    labels = path.split(".")
    return [".".join(labels[:n]) for n in range(len(labels), 0, -1)]


def _item_id(path):
    """Return the id of the item at a path: its last label."""
    return path.rpartition(".")[2]


class Stream:
    """One client's stream: what it watches and whether it has news to send."""

    _order = itertools.count()

    def __init__(self, user_id, teams, root_paths):
        self.user_id = str(user_id)
        self.teams = set(teams)
        self.root_paths = set(root_paths)
        self.changed = asyncio.Event()
        # Its roots must be computed again before it watches the right paths.
        self.stale_roots = False
        # Closed to make room for a newer stream of the same user.
        self.ended = False
        self.order = next(self._order)

    def wake(self, stale_roots=False):
        """Mark the stream as having news."""
        self.stale_roots = self.stale_roots or stale_roots
        self.changed.set()

    def end(self):
        """Close the stream."""
        self.ended = True
        self.changed.set()


class Hub:  # pylint: disable=too-many-instance-attributes
    """The streams of this process and the connection that listens for them."""

    def __init__(self, alias="default"):
        self.alias = alias
        self.by_root = {}
        self.by_root_id = {}
        self.by_user = {}
        self.by_team = {}
        self.streams = set()
        self._task = None
        self._loop = None
        self._ready = asyncio.Event()

    # Registry

    @staticmethod
    def _add(index, key, stream):
        index.setdefault(key, set()).add(stream)

    @staticmethod
    def _discard(index, key, stream):
        streams = index.get(key)
        if streams is not None:
            streams.discard(stream)
            if not streams:
                del index[key]

    def _index_roots(self, stream, add):
        change = self._add if add else self._discard
        for path in stream.root_paths:
            change(self.by_root, path, stream)
            change(self.by_root_id, _item_id(path), stream)

    def register(self, stream):
        """
        Watch a stream's roots, user and teams. A user over SYNC_EVENTS_MAX_PER_USER loses the
        oldest stream: one account cannot hold the process, and a client that reconnects while
        its dead connection still counts is never refused.
        """
        open_streams = [s for s in self.by_user.get(stream.user_id, ()) if not s.ended]
        if len(open_streams) >= settings.SYNC_EVENTS_MAX_PER_USER:
            min(open_streams, key=lambda s: s.order).end()
        self.streams.add(stream)
        self._index_roots(stream, add=True)
        self._add(self.by_user, stream.user_id, stream)
        for team in stream.teams:
            self._add(self.by_team, team, stream)

    def unregister(self, stream):
        """Forget a stream."""
        self.streams.discard(stream)
        self._index_roots(stream, add=False)
        self._discard(self.by_user, stream.user_id, stream)
        for team in stream.teams:
            self._discard(self.by_team, team, stream)

    def set_roots(self, stream, root_paths):
        """Replace the roots a stream watches."""
        self._index_roots(stream, add=False)
        stream.root_paths = set(root_paths)
        self._index_roots(stream, add=True)

    # Dispatch

    def dispatch(self, payload):
        """Wake the streams a notification concerns."""
        kind, _, value = payload.partition(":")
        if kind == "p":
            for path in _prefixes(value):
                for stream in self.by_root.get(path, ()):
                    stream.wake()
        elif kind == "i":
            for stream in self.by_root_id.get(value, ()):
                stream.wake()
        elif kind == "u":
            for stream in self.by_user.get(value, ()):
                stream.wake(stale_roots=True)
        elif kind == "t":
            for stream in self.by_team.get(value, ()):
                stream.wake(stale_roots=True)

    def wake_all(self):
        """Wake every stream: notifications may have been lost."""
        for stream in list(self.streams):
            stream.wake(stale_roots=True)

    # Listening

    def conninfo(self):
        """The connection parameters of Django's database, for psycopg."""
        params = connections[self.alias].get_connection_params()
        for key in ("cursor_factory", "context", "prepare_threshold", "server_side_binding"):
            params.pop(key, None)
        return params

    async def ensure_listening(self):
        """Start listening, once per process, and wait until the first LISTEN is done."""
        loop = asyncio.get_running_loop()
        if self._task is None or self._task.done() or self._loop is not loop:
            self._ready = asyncio.Event()
            self._loop = loop
            self._task = loop.create_task(self._listen())
        await self._ready.wait()

    async def _listen(self):
        delay = 1.0
        first = True
        while True:
            try:
                conn = await psycopg.AsyncConnection.connect(**self.conninfo(), autocommit=True)
                async with conn:
                    await conn.execute(f"LISTEN {CHANNEL}")
                    self._ready.set()
                    if not first:
                        # Notifications sent while this process was not listening are lost.
                        self.wake_all()
                    first, delay = False, 1.0
                    async for notify in conn.notifies():
                        self.dispatch(notify.payload)
            except (psycopg.Error, OSError) as error:
                logger.warning("Sync events: listener lost (%s), again in %.0f s", error, delay)
                # Streams must not wait for a connection that does not come.
                self._ready.set()
                await asyncio.sleep(delay)
                delay = min(delay * 2, RECONNECT_MAX)

    async def stop(self):
        """Stop listening (tests)."""
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
            self._loop = None


hub = Hub()


async def events(
    stream, refresh_roots, expires_in, clock=asyncio.get_running_loop, still_allowed=None
):
    """
    Yield the server-sent events of a stream until its token expires: `retry` first, then a
    `changed` event at most every EVENT_INTERVAL when something changed, and a comment when
    nothing was sent for KEEPALIVE_INTERVAL. `refresh_roots` computes the user's root paths
    again, after a change of their accesses. `still_allowed` says whether the client may
    still hear of changes: asked before each event, the stream ends when it says no (a
    computer signed out is not told that something changed until its token expires).
    """
    loop = clock()
    deadline = loop.time() + expires_in
    last_event = 0.0
    yield f"retry: {RETRY_MS}\n\n"
    while (remaining := deadline - loop.time()) > 0:
        try:
            await asyncio.wait_for(stream.changed.wait(), min(KEEPALIVE_INTERVAL, remaining))
        except TimeoutError:
            if deadline - loop.time() > 0:
                yield ": keep-alive\n\n"
            continue
        if stream.ended:
            return
        # Changes that come together are sent as one event.
        if (wait := last_event + EVENT_INTERVAL - loop.time()) > 0:
            await asyncio.sleep(min(wait, max(deadline - loop.time(), 0)))
        stream.changed.clear()
        if still_allowed is not None and not await still_allowed():
            return
        if stream.stale_roots:
            stream.stale_roots = False
            hub.set_roots(stream, await refresh_roots())
        last_event = loop.time()
        yield "event: changed\ndata: {}\n\n"
