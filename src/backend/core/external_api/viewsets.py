"""Resource Server Viewsets for the Drive app."""

import base64
import binascii
from datetime import timedelta
from types import SimpleNamespace

from django.conf import settings
from django.db import models as db
from django.db.models.expressions import RawSQL
from django.utils import timezone
from django.utils.functional import cached_property

from rest_framework import serializers as drf_serializers
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.response import Response

from core import models
from core.api import serializers, utils
from core.api.permissions import (
    InvitationPermission,
    IsSelf,
    ItemAccessPermission,
    ItemPermission,
)
from core.api.viewsets import (
    InvitationViewset,
    ItemAccessViewSet,
    ItemCreateThrottleBurst,
    ItemCreateThrottleSustained,
    ItemVersionViewSet,
    ItemViewSet,
    TitleConflict,
    UserViewSet,
)
from core.authentication.backends import DPoPResourceServerAuthentication
from core.external_api.permissions import ResourceServerClientPermission
from core.services import sync, sync_forbidden
from core.utils.item_title import title_taken

# A page of the sync API: its size by default, and at most.
SYNC_PAGE_SIZE = 500
SYNC_PAGE_SIZE_MAX = 1000

# pylint: disable=too-many-ancestors


class DeviceReportSerializer(drf_serializers.Serializer):
    """What a desktop app says of itself (sprint 6, T094): never the computer's name."""

    # pylint: disable=abstract-method
    device_id = drf_serializers.RegexField(r"^[A-Za-z0-9-]{8,64}$")
    system = drf_serializers.CharField(max_length=64, required=False, allow_blank=True)
    system_version = drf_serializers.CharField(max_length=64, required=False, allow_blank=True)
    app_version = drf_serializers.CharField(max_length=32, required=False, allow_blank=True)
    last_sync = drf_serializers.DateTimeField(required=False, allow_null=True)
    sync_state = drf_serializers.CharField(max_length=32, required=False, allow_blank=True)
    local_only = drf_serializers.IntegerField(min_value=0, required=False)


def is_throttled_audience(audience):
    """Tell whether the item creation rates apply to an audience."""
    config = settings.EXTERNAL_API_AUD_SETTINGS.get(audience) or {}
    return not (config.get("settings") or {}).get("throttle_excluded")


def get_audience_actions(audience, resource_name, actions):
    """
    Narrow the external API `actions` of a resource to those an audience may use: when its
    EXTERNAL_API_AUD_SETTINGS entry lists `actions`, only the actions listed both there and
    in EXTERNAL_API, and none for a resource it does not list. An audience without such a
    list keeps every action EXTERNAL_API allows.
    """
    config = settings.EXTERNAL_API_AUD_SETTINGS.get(audience) or {}
    allowed = config.get("actions")
    if allowed is None:
        return list(actions)
    granted = set(allowed.get(resource_name) or [])
    return [action for action in actions if action in granted]


def get_audience_item_attributes(audience):
    """Return the attributes applied to the items created by an audience."""
    config = settings.EXTERNAL_API_AUD_SETTINGS.get(audience)
    if config is None:
        # Deprecated setting, read for the audiences EXTERNAL_API_AUD_SETTINGS does not list
        return dict(settings.EXTERNAL_API_AUD_ITEM_ATTRIBUTES.get(audience) or {})
    return dict(config.get("item_attributes") or {})


def audience_syncs(audience):
    """
    Tell whether an audience may sync: the sync API is open, and to it. What is kept off
    computers is then not for it.
    """
    config = settings.EXTERNAL_API.get("sync", {})
    return config.get("enabled", False) and bool(
        get_audience_actions(audience, "sync", config.get("actions", []))
    )


class ResourceServerRestrictionMixin:
    """
    Mixin for Resource Server Viewsets to provide shortcut to get
    configured actions for a given resource.
    """

    def _get_resource_server_actions(self, resource_name):
        """
        The actions of a resource the external API opens (EXTERNAL_API), narrowed to those the
        token's audience may use (EXTERNAL_API_AUD_SETTINGS), once the request is authenticated.
        """
        external_api_config = settings.EXTERNAL_API.get(resource_name, {})
        actions = list(external_api_config.get("actions", []))
        audience = getattr(getattr(self, "request", None), "resource_server_token_audience", None)
        if audience is None:
            return actions
        return get_audience_actions(audience, resource_name, actions)

    def get_permissions(self):
        """Apply the resource server checks to every action, whatever its permission classes."""
        return [ResourceServerClientPermission(), *super().get_permissions()]


class ResourceServerItemViewSet(ResourceServerRestrictionMixin, ItemViewSet):
    """Resource Server Viewset for the Drive app."""

    authentication_classes = [DPoPResourceServerAuthentication]

    permission_classes = [ItemPermission]

    # A desktop client never trashes what the user deletes on the computer (it hides it
    # there); it only trashes the conflict copies it made, which nobody needs to hear of.
    trash_email = False

    @property
    def resource_server_actions(self):
        """Build resource_server_actions from settings."""
        return self._get_resource_server_actions("items")

    def _syncs(self):
        """Tell whether the client may sync."""
        return audience_syncs(getattr(self.request, "resource_server_token_audience", None))

    def get_object(self):
        """Refuse a desktop client an item that may not be on a computer."""
        item = super().get_object()
        if self._syncs() and sync_forbidden.is_forbidden(item):
            raise sync_forbidden.SyncForbidden()
        return item

    def _refuse_title_taken(self, siblings, title):
        """Tell a desktop client when the title is taken by an item it cannot see."""
        try:
            super()._refuse_title_taken(siblings, title)
        except TitleConflict as error:
            if self._syncs() and not title_taken(siblings.filter(sync_forbidden=False), title):
                raise sync_forbidden.HiddenTitleConflict() from error
            raise

    def _create_upload_challenge(self, item):
        """Keep the signed PUT as the only option unless the server allows the answer."""
        if "upload_challenge" not in self.resource_server_actions:
            return None
        return super()._create_upload_challenge(item)

    @action(detail=True, methods=["put", "delete"], url_path="presence")
    def presence(self, request, *args, **kwargs):
        """
        The advisory lock "open on a computer" of this device (PUT sets or renews it, DELETE
        clears it): the desktop client sets it while an office suite has the file open. It
        blocks nothing and changes nothing of the item, so the sync change feed never sees it.
        """
        item = self.get_object()
        device = getattr(request, "resource_server_device", "") or ""
        if request.method == "DELETE":
            models.Presence.objects.filter(item=item, user=request.user, device=device).delete()
            return Response(status=204)
        expires_at = timezone.now() + timedelta(seconds=settings.DESKTOP_PRESENCE_TTL)
        models.Presence.objects.update_or_create(
            item=item,
            user=request.user,
            device=device,
            defaults={"expires_at": expires_at},
        )
        return Response(
            {"item_id": str(item.id), "device_id": device, "expires_at": expires_at.isoformat()}
        )

    def _move_answer(self, item):
        """A client of the external API gets the moved item, as `retrieve` gives it."""
        return self.retrieve(self.request, *self.args, **self.kwargs)

    def get_serializer_context(self):
        """A sync client needs content hashes: ask for those that are still missing."""
        return {**super().get_serializer_context(), "request_content_hashes": True}

    def get_throttles(self):
        """Lift the item creation rates for the audiences flagged throttle_excluded."""
        throttles = super().get_throttles()
        audience = getattr(self.request, "resource_server_token_audience", None)
        if not is_throttled_audience(audience):
            creation = (ItemCreateThrottleBurst, ItemCreateThrottleSustained)
            throttles = [t for t in throttles if not isinstance(t, creation)]
        return throttles

    def get_create_extra_attributes(self):
        """Apply per-audience item attributes from EXTERNAL_API_AUD_SETTINGS."""
        audience = getattr(self.request, "resource_server_token_audience", None)
        attributes = get_audience_item_attributes(audience)
        if audience:
            # The audience is the client_id of the token (OIDC_RS_AUDIENCE_CLAIM claim,
            # or client_id reported by Menshen introspection).
            attributes.setdefault("source", audience)
        return attributes


class ResourceServerUserViewSet(ResourceServerRestrictionMixin, UserViewSet):
    """Resource Server Viewset for the Drive app."""

    authentication_classes = [DPoPResourceServerAuthentication]

    permission_classes = [IsSelf]

    @property
    def resource_server_actions(self):
        """Get resource_server_actions from settings."""
        return self._get_resource_server_actions("users")


class ResourceServerItemAccessViewSet(ResourceServerRestrictionMixin, ItemAccessViewSet):
    """Resource Server Viewset for ItemAccess."""

    authentication_classes = [DPoPResourceServerAuthentication]

    permission_classes = [ItemAccessPermission]

    @property
    def resource_server_actions(self):
        """Get resource_server_actions from settings."""
        return self._get_resource_server_actions("item_access")


class ResourceServerInvitationViewSet(ResourceServerRestrictionMixin, InvitationViewset):
    """Resource Server Viewset for Invitations."""

    authentication_classes = [DPoPResourceServerAuthentication]

    permission_classes = [InvitationPermission]

    @property
    def resource_server_actions(self):
        """Get resource_server_actions from settings."""
        return self._get_resource_server_actions("item_invitation")


class ResourceServerItemVersionViewSet(ResourceServerRestrictionMixin, ItemVersionViewSet):
    """Apply the external API configuration and the user's file permissions to versions."""

    authentication_classes = [DPoPResourceServerAuthentication]

    @property
    def resource_server_actions(self):
        """Return the version actions that the operator enabled."""
        return self._get_resource_server_actions("item_version")

    @cached_property
    def item(self):
        """Refuse a desktop client the versions of a file that may not be on a computer."""
        item = super().item
        audience = getattr(self.request, "resource_server_token_audience", None)
        if audience_syncs(audience) and sync_forbidden.is_forbidden(item):
            raise sync_forbidden.SyncForbidden()
        return item

    def _can_cancel_upload(self, request):
        """Keep a denied client from cancelling the user's reservation."""
        return ResourceServerClientPermission().has_permission(request, self)


class ResourceServerSyncViewSet(ResourceServerItemViewSet):
    """
    The sync API of the desktop client: the changes of its scope since a cursor, and the flat
    subtree of a root. Its scope is the items of the item list (explicit accesses, links
    opened), the highest of them being its roots, and everything under them.
    """

    @property
    def resource_server_actions(self):
        """Build resource_server_actions from settings."""
        return self._get_resource_server_actions("sync")

    def _limit(self):
        """Return the page size the client asks for, within bounds."""
        try:
            limit = int(self.request.query_params.get("limit", SYNC_PAGE_SIZE))
        except ValueError as error:
            raise ValidationError({"limit": "A number is required."}, code="invalid") from error
        return min(max(limit, 1), SYNC_PAGE_SIZE_MAX)

    def _annotated(self, queryset):
        """Annotate items with what their roles, abilities, content hash and creator need."""
        user = self.request.user
        return (
            queryset.select_related("blob", "creator")
            .with_restriction_target(user)
            .annotate_has_restriction()
            .annotate_user_roles(user)
            .annotate_user_has_link_trace(user)
            .annotate_user_has_direct_access(user)
        )

    def _serialize(self, items):
        """Write items for a sync client, abilities included, in few queries."""
        return serializers.SyncItemSerializer(
            items,
            many=True,
            context={
                **self.get_serializer_context(),
                "paths_links_mapping": models.Item.compute_items_ancestors_links_paths_mapping(
                    items
                ),
            },
        ).data

    def _root_paths(self):
        """Return the paths of the user's roots: the highest items of their scope."""
        paths = list(self.get_queryset().order_by("path").values_list("path", flat=True))
        return [str(path) for path in utils.filter_root_paths(paths, skip_sorting=True)]

    @classmethod
    def root_paths_of(cls, user):
        """
        Return the paths of a user's roots, outside a request (the event streams). Those kept
        off computers are among them: their stream hears of it when they may be synced again.
        """
        view = cls(
            request=SimpleNamespace(user=user),
            detail=False,
            action="events",
            format_kwarg=None,
            kwargs={},
        )
        return view._root_paths()

    def perform_content_negotiation(self, request, force=False):
        """The event stream's client accepts `text/event-stream`, not this opening's JSON."""
        return super().perform_content_negotiation(request, force=force or self.action == "events")

    def events(self, request, *args, **kwargs):
        """
        Open a sync event stream: authenticate the client and say what the stream watches.
        Only the stream's view (core/external_api/events.py) calls it; its answer is never sent.
        """
        user = request.user
        return Response(
            {
                "user": user,
                "teams": list(user.teams),
                "root_paths": self._root_paths(),
                "exp": (request.auth or {}).get("exp"),
            }
        )

    def _roots(self, root_paths):
        """Return the roots at these paths, as the client lists them."""
        user = self.request.user
        roots = list(
            models.Item.objects.filter(path__in=root_paths)
            .annotate_user_roles(user)
            .order_by("path")
        )
        accesses, shared_by = {}, {}
        for item_id, user_id, granter_id, granter_name in models.ItemAccess.objects.filter(
            db.Q(user=user) | db.Q(team__in=user.teams), item__in=roots
        ).values_list("item_id", "user_id", "granted_by_id", "granted_by__full_name"):
            # A direct access wins over a team access, and so does the person who granted it.
            if user_id or item_id not in accesses:
                accesses[item_id] = "direct" if user_id else "team"
                shared_by[item_id] = (
                    {"id": str(granter_id), "full_name": granter_name} if granter_id else None
                )
        result = []
        for root in roots:
            role = root.get_role(user)
            owned = role == models.RoleChoices.OWNER
            result.append(
                {
                    "id": str(root.pk),
                    "title": root.title,
                    "type": root.type,
                    "user_role": role or serializers.link_role(root) or models.RoleChoices.READER,
                    "owned": owned,
                    "access": "owner" if owned else accesses.get(root.pk, "link"),
                    "shared_by": None if owned else shared_by.get(root.pk),
                }
            )
        return result

    def _ordered_changes(self, visible, changes):
        """Write the upserts and the other changes of a page, a parent before its children."""
        items = list(self._annotated(models.Item.objects.filter(pk__in=[i.pk for i in visible])))
        data = {entry["id"]: entry for entry in self._serialize(items)}
        ordered = [
            (len(str(item.path).split(".")), 0, {"op": "upsert", "item": data[str(item.pk)]})
            for item in items
        ]
        for depth, change in changes:
            if change.get("action") == "role":
                change["user_role"] = data[change["id"]]["user_role"]
            ordered.append((depth, 1, change))
        ordered.sort(key=lambda entry: (entry[0], entry[1]))
        return [change for _, _, change in ordered]

    def device(self, request, *args, **kwargs):
        """
        The app reports itself (PUT sync/device/): its random id, system, version, last sync
        and its state. One device per account and computer; a sync that finished makes the
        silent-computer emails count again from it.
        """
        report = DeviceReportSerializer(data=request.data)
        report.is_valid(raise_exception=True)
        data = report.validated_data
        now = timezone.now()
        values = {
            "key": getattr(request, "resource_server_device", "") or "",
            "last_seen": now,
            **{
                name: data[name]
                for name in ("system", "system_version", "app_version", "sync_state", "local_only")
                if name in data
            },
        }
        device, created = models.Device.objects.get_or_create(
            user=request.user, device_id=data["device_id"], defaults=values
        )
        if device.revoked_at is not None:
            raise NotFound("This device was removed.")
        if not created:
            for name, value in values.items():
                setattr(device, name, value)
        last_sync = data.get("last_sync")
        if last_sync and (device.last_sync is None or last_sync > device.last_sync):
            device.last_sync = min(last_sync, now)
            device.silent_emails = 0
        device.save()
        return Response(
            {
                "device_id": device.device_id,
                "label": device.label,
                "last_sync": device.last_sync.isoformat() if device.last_sync else None,
            }
        )

    def changes(self, request, *args, **kwargs):
        """The changes of the user's scope since the cursor, current states, parents first."""
        user = request.user
        scope = sync.Scope.read(self._root_paths())
        # Which roots, and which are kept off computers: the client knows why one is gone, and
        # which folders take to the trash what it does not see.
        roots = {
            "roots": self._roots(scope.root_paths),
            "forbidden_roots": [path.rpartition(".")[2] for path in scope.hidden_roots],
            "holds_forbidden": scope.holding,
        }
        raw_cursor = request.query_params.get("cursor")
        if not raw_cursor:
            start, _ = sync.horizon()
            return Response(
                {
                    "cursor": sync.Cursor(start).encode(),
                    "has_more": False,
                    "reset": True,
                    **roots,
                    "changes": [],
                }
            )

        cursor = sync.Cursor.decode(raw_cursor)
        sync.check_cursor(cursor)
        if cursor.end is None:
            cursor = sync.Cursor(cursor.start, max(sync.horizon()[0], cursor.start))
        limit = self._limit()
        rows = sync.candidates(user, scope, cursor, limit)
        has_more = len(rows) > limit
        rows = rows[:limit]
        visible, changes = sync.classify(user, scope, [row[0] for row in rows], cursor)

        ordered = self._ordered_changes(visible, changes)

        if has_more:
            last_id, last_xid = rows[-1]
            next_cursor = sync.Cursor(cursor.start, cursor.end, (last_xid, str(last_id)))
        else:
            next_cursor = sync.Cursor(cursor.end)
        return Response(
            {
                "cursor": next_cursor.encode(),
                "has_more": has_more,
                "reset": False,
                **roots,
                "changes": ordered,
            }
        )

    def tree(self, request, *args, root_id=None, **kwargs):
        """Every item under a root, flat, ordered by path, the root first."""
        root = models.Item.objects.filter(
            pk=root_id, ancestors_deleted_at__isnull=True, hard_deleted_at__isnull=True
        ).first()
        if (
            root is None
            or not root.get_abilities(request.user).get("retrieve")
            or sync_forbidden.is_forbidden(root)
        ):
            raise NotFound()
        limit = self._limit()
        raw_cursor = request.query_params.get("cursor")
        # Taken before the listing: a change made during it comes out in sync/changes.
        changes_cursor = None if raw_cursor else sync.Cursor(sync.horizon()[0]).encode()

        queryset = models.Item.objects.filter(
            path__descendants=root.path, ancestors_deleted_at__isnull=True
        )
        queryset = self._exclude_pending_items(
            self._filter_suspicious_items(queryset, request.user)
        )
        if forbidden := sync_forbidden.forbidden_under([root.path]):
            queryset = queryset.exclude(
                RawSQL(
                    '"drive_item"."path" <@ %s::ltree[]',
                    (forbidden,),
                    output_field=db.BooleanField(),
                )
            )
        if raw_cursor:
            try:
                after = base64.urlsafe_b64decode(raw_cursor + "=" * (-len(raw_cursor) % 4))
                after = after.decode()
            except (binascii.Error, UnicodeDecodeError) as error:
                raise ValidationError(
                    {"cursor": "Invalid cursor."}, code="cursor_invalid"
                ) from error
            queryset = queryset.filter(
                RawSQL('"drive_item"."path" > %s::ltree', (after,), output_field=db.BooleanField())
            )
        items = list(self._annotated(queryset).order_by("path")[: limit + 1])
        has_more = len(items) > limit
        items = items[:limit]
        body = {
            "items": self._serialize(items),
            "next": (
                base64.urlsafe_b64encode(str(items[-1].path).encode()).decode().rstrip("=")
                if has_more
                else None
            ),
        }
        if changes_cursor is not None:
            body["changes_cursor"] = changes_cursor
        return Response(body)
