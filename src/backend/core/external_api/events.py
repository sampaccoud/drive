"""
GET sync/events/: the sync event stream of a desktop client (server-sent events).

The stream is opened like any sync route (same token, same DPoP proof, same EXTERNAL_API
actions), by the sync viewset's `events` action run in a thread; the stream itself then waits
in the event loop of the uvicorn process, which holds thousands of them
(core/services/sync_events.py).
"""

import time

from django.conf import settings
from django.db import connections
from django.http import StreamingHttpResponse

from asgiref.sync import sync_to_async
from lasuite.oidc_resource_server.authentication import get_resource_server_backend

from core.authentication.backends import DPoPResourceServerAuthentication
from core.external_api.viewsets import ResourceServerSyncViewSet
from core.services import sync_events

_open = ResourceServerSyncViewSet.as_view({"get": "events"}, detail=False)


def _open_stream(request):
    """Run the opening in a thread of its own, its database connection closed after."""
    try:
        response = _open(request)
        if response.status_code != 200:
            response.render()
        return response
    finally:
        # This thread may serve no other request for long: its connection goes now.
        connections.close_all()


def _root_paths_of(user):
    try:
        return ResourceServerSyncViewSet.root_paths_of(user)
    finally:
        # This thread may serve no other request for long: its connection goes now.
        connections.close_all()


def _token_still_active(token):
    """
    Whether the stream's token is still active, introspected again: from the cache when its
    audience sets an introspection cache timeout, else from the identity provider.
    """
    try:
        get_resource_server_backend()().get_user_info_with_introspection(token)
    except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        # Inactive, revoked, or the identity provider cannot tell: no event.
        return False
    finally:
        # This thread may serve no other request for long: its connection goes now.
        connections.close_all()
    return True


async def sync_events_view(request):
    """Open a client's event stream, or answer why it cannot."""
    # Not the default single thread of sync views: thousands of clients reconnect at once
    # after a restart, and each opening waits on the identity provider and the database.
    response = await sync_to_async(_open_stream, thread_sensitive=False)(request)
    if response.status_code != 200:
        return response
    data = response.data
    user = data["user"]

    await sync_events.hub.ensure_listening()
    stream = sync_events.Stream(user.pk, data["teams"], data["root_paths"])
    expires_in = settings.SYNC_EVENTS_MAX_DURATION
    if data["exp"]:
        expires_in = min(expires_in, max(int(data["exp"]) - time.time(), 0))

    async def refresh_roots():
        return await sync_to_async(_root_paths_of, thread_sensitive=False)(user)

    # The token of the opening: asked about again before each event.
    token = DPoPResourceServerAuthentication().get_access_token(request)

    async def still_allowed():
        return await sync_to_async(_token_still_active, thread_sensitive=False)(token)

    async def body():
        sync_events.hub.register(stream)
        try:
            async for event in sync_events.events(
                stream, refresh_roots, expires_in, still_allowed=still_allowed
            ):
                yield event
        finally:
            sync_events.hub.unregister(stream)

    streaming = StreamingHttpResponse(body(), content_type="text/event-stream")
    streaming["Cache-Control"] = "no-cache"
    # nginx would otherwise hold the events in its buffer.
    streaming["X-Accel-Buffering"] = "no"
    return streaming
