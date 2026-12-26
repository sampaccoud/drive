"""
What changed in the scope of a sync client since its cursor.

A trigger stamps each item with the id of the transaction of its last visible change, and the
change log keeps what an item row cannot tell (see ItemChangeLog). A page serves the stamps of
a window of transaction ids that ends at the oldest transaction still running: every id below
belongs to a finished transaction, so no change can land behind a cursor already given.
"""

import base64
import binascii
import json
from dataclasses import dataclass, field

from django.db import connection
from django.utils.translation import gettext_lazy as _

from rest_framework import exceptions, status

from core import models
from core.services import sync_forbidden

# Sent without a cursor, and after a cursor too old for the change log.
CURSOR_EXPIRED = "cursor_expired"


class CursorExpired(exceptions.APIException):
    """The cursor is older than the change log, or from another database."""

    status_code = status.HTTP_410_GONE
    default_detail = _("The cursor is older than the change log retention.")
    default_code = CURSOR_EXPIRED


@dataclass(frozen=True)
class Cursor:
    """A window of transaction ids [start, end) and where the last page stopped in it."""

    start: int
    end: int | None = None
    after: tuple[int, str] | None = None

    def encode(self):
        """Return the opaque form given to the client."""
        data = {"s": self.start}
        if self.end is not None:
            data["e"] = self.end
        if self.after is not None:
            data["a"] = list(self.after)
        return base64.urlsafe_b64encode(json.dumps(data).encode()).decode().rstrip("=")

    @classmethod
    def decode(cls, value):
        """Read a cursor given by a client, or refuse it."""
        try:
            data = json.loads(base64.urlsafe_b64decode(value + "=" * (-len(value) % 4)))
            after = data.get("a")
            return cls(
                start=int(data["s"]),
                end=int(data["e"]) if "e" in data else None,
                after=(int(after[0]), str(after[1])) if after else None,
            )
        except (binascii.Error, ValueError, KeyError, TypeError, IndexError) as error:
            raise exceptions.ValidationError(
                {"cursor": _("Invalid cursor.")}, code="cursor_invalid"
            ) from error


def horizon():
    """Return the oldest transaction id still running: every smaller one has finished."""
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT pg_snapshot_xmin(pg_current_snapshot())::text::bigint, "
            "pg_snapshot_xmax(pg_current_snapshot())::text::bigint"
        )
        return cursor.fetchone()


def check_cursor(cursor):
    """Refuse a cursor older than the purge of the change log, or newer than this database."""
    _, next_xid = horizon()
    purged_below = (
        models.SyncLogPurge.objects.order_by("-purged_below")
        .values_list("purged_below", flat=True)
        .first()
    )
    if cursor.start > next_xid or (purged_below is not None and cursor.start < purged_below):
        raise CursorExpired()


def is_under(path, root_paths):
    """Tell whether a path is one of the roots or under one of them."""
    path = str(path)
    return any(path == root or path.startswith(f"{root}.") for root in root_paths)


@dataclass(frozen=True)
class Scope:
    """What a client syncs: its roots, without what may not be on a computer."""

    root_paths: list[str]
    # The roots of the user where syncing is forbidden.
    hidden_roots: list[str] = field(default_factory=list)
    # Everywhere it is: these roots, and items under the others.
    forbidden: list[str] = field(default_factory=list)

    @classmethod
    def read(cls, root_paths):
        """Read the scope of a user from the paths of all their roots."""
        hidden = sync_forbidden.forbidden_at(root_paths)
        visible = [path for path in root_paths if path not in hidden]
        hidden = sorted(hidden)
        return cls(visible, hidden, [*hidden, *sync_forbidden.forbidden_under(visible)])

    @property
    def holding(self):
        """
        The ids of the folders the client sees that contain something forbidden: a user who
        deletes one is told that it takes to the trash what they do not see.
        """
        ids = set()
        for path in self.forbidden:
            root = next((r for r in self.root_paths if path.startswith(f"{r}.")), None)
            if root is not None:
                above = path[len(root) + 1 :].split(".")[:-1]
                ids.update([root.rpartition(".")[2], *above])
        return sorted(ids)

    def holds(self, path):
        """Tell whether a client sees what is at a path."""
        return is_under(path, self.root_paths) and not is_under(path, self.forbidden)


# The items written in the window and in scope, and the changes logged in the window that
# concern the user: under a root, or about the accesses of the user or of a team. What may not
# be on a computer is left out, but for the change that forbade it.
_CANDIDATES = """
SELECT item_id, min(xid) AS xid FROM (
    SELECT id AS item_id, sync_xid AS xid FROM drive_item
    WHERE sync_xid >= %(start)s AND sync_xid < %(end)s AND path <@ %(roots)s::ltree[]
        AND NOT path <@ %(forbidden)s::ltree[]
    UNION ALL
    SELECT item_id, sync_xid FROM drive_item_change_log
    WHERE sync_xid >= %(start)s AND sync_xid < %(end)s
        AND (path <@ %(roots)s::ltree[] OR user_id = %(user)s OR team = ANY(%(teams)s))
        AND (path IS NULL OR kind = 'sync_changed' OR NOT path <@ %(forbidden)s::ltree[])
) AS changes
GROUP BY item_id
HAVING (min(xid), item_id) > (%(after_xid)s, %(after_id)s::uuid)
ORDER BY 2, 1
LIMIT %(limit)s
"""


@dataclass
class Page:
    """The items of a page of changes, before they are written for the client."""

    cursor: str
    has_more: bool
    upserts: list = field(default_factory=list)
    changes: list = field(default_factory=list)


def candidates(user, scope, cursor, limit):
    """Return the ids of the items changed in the window, oldest change first, one more."""
    after = cursor.after or (-1, "00000000-0000-0000-0000-000000000000")
    with connection.cursor() as db_cursor:
        db_cursor.execute(
            _CANDIDATES,
            {
                "start": cursor.start,
                "end": cursor.end,
                "roots": scope.root_paths,
                "forbidden": scope.forbidden,
                "user": user.pk,
                "teams": list(user.teams),
                "after_xid": after[0],
                "after_id": after[1],
                "limit": limit + 1,
            },
        )
        return db_cursor.fetchall()


def _removal(item, logs, user, scope):
    """
    Return why an item left the client's view, "pending" for a file the client never sees
    before its upload ends, or None if the client sees it.
    """
    # Gone from the database: only its purge, logged with its path, brought it here.
    if item is None or item.hard_deleted_at:
        reason = "purged"
    elif item.deleted_at or item.ancestors_deleted_at:
        reason = "trashed"
    elif item.upload_state == models.ItemUploadStateChoices.PENDING:
        reason = "pending"
    elif is_under(item.path, scope.forbidden):
        reason = "sync_forbidden"
    elif not is_under(item.path, scope.root_paths):
        moved = any(log.kind == models.ItemChangeLog.Kind.MOVED for log in logs)
        reason = "moved_out" if moved else "access_lost"
    elif (
        item.upload_state == models.ItemUploadStateChoices.SUSPICIOUS and item.creator_id != user.pk
    ):
        reason = "blocked"
    else:
        reason = None
    return reason


def classify(user, scope, ids, cursor):
    """
    Turn the changed items into the changes a client applies: the current state of each item
    the client sees, or why it left. A folder that comes back, restored, allowed on computers
    again or moved in from outside the scope, must be listed again; a changed access changes the role of a subtree.
    """
    items = {item.pk: item for item in models.Item.objects.filter(pk__in=ids)}
    logs = {}
    for log in models.ItemChangeLog.objects.filter(
        item_id__in=ids, sync_xid__gte=cursor.start, sync_xid__lt=cursor.end
    ).order_by("id"):
        logs.setdefault(log.item_id, []).append(log)

    kinds = models.ItemChangeLog.Kind
    visible, changes = [], []
    for item_id in ids:
        item, item_logs = items.get(item_id), logs.get(item_id, [])
        reason = _removal(item, item_logs, user, scope)
        if reason == "pending":
            continue
        if reason is not None:
            path = item.path if item is not None else item_logs[-1].path
            changes.append(
                (len(str(path).split(".")), {"op": "remove", "id": str(item_id), "reason": reason})
            )
            continue
        visible.append(item)
        depth = len(str(item.path).split("."))
        if item.type == models.ItemTypeChoices.FOLDER and any(
            log.kind in (kinds.RESTORED, kinds.SYNC_CHANGED)
            or (log.kind == kinds.MOVED and not scope.holds(log.path))
            for log in item_logs
        ):
            changes.append((depth, {"op": "subtree", "id": str(item_id), "action": "relist"}))
        if (
            any(log.kind == models.ItemChangeLog.Kind.ACCESS_CHANGED for log in item_logs)
            and item.type != models.ItemTypeChoices.FILE
        ):
            changes.append((depth, {"op": "subtree", "id": str(item_id), "action": "role"}))
    return visible, changes
