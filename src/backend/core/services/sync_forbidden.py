"""
Where syncing to computers is forbidden (Item.sync_forbidden).

An owner or an administrator of an item forbids it for everyone, themselves included: the item
stays in Drive on the web and no desktop client sees it. It holds for everything below the
item, and for the restricted folders placed below it: these live at the top of a tree of their
own, and only their restriction stands in the folder.
"""

from django.db import models as db
from django.db.models.expressions import RawSQL
from django.utils.translation import gettext_lazy as _

from rest_framework import exceptions, status

from core import models


class SyncForbidden(exceptions.PermissionDenied):
    """A desktop client asked for an item that may not be on a computer."""

    default_code = "sync_forbidden"
    default_detail = _("This item cannot be synced to a computer.")


class HiddenTitleConflict(exceptions.APIException):
    """The title a desktop client asks for is the one of an item it cannot see."""

    status_code = status.HTTP_409_CONFLICT
    default_code = "title_conflict_hidden"
    default_detail = _("An item that can only be seen on the web already has this title.")


def _labels(path):
    """The ids of the item at a path and of those above it (see IdInPath)."""
    return str(path).split(".")


def forbidden_at(paths):
    """Return those of these paths where syncing is forbidden, by the item or by one above it."""
    paths = {str(path) for path in paths}
    # The restriction that stands for a restricted folder in the folder it is in.
    restrictions = {}
    known, unread = set(), {label for path in paths for label in _labels(path)}
    while unread:
        known |= unread
        found = models.Item.objects.filter(
            type=models.ItemTypeChoices.RESTRICTION,
            target_id__in=unread,
            ancestors_deleted_at__isnull=True,
        ).values_list("target_id", "path")
        restrictions.update({str(target_id): str(path) for target_id, path in found})
        unread = {
            label for target_id, path in found for label in _labels(path) if label not in known
        }
    flagged = {
        str(pk)
        for pk in models.Item.objects.filter(pk__in=known, sync_forbidden=True).values_list(
            "pk", flat=True
        )
    }
    if not flagged:
        return set()

    def leads_to_flagged(path):
        unseen, seen = _labels(path), set()
        while unseen:
            label = unseen.pop()
            if label in flagged:
                return True
            if label not in seen and label in restrictions:
                unseen.extend(_labels(restrictions[label]))
            seen.add(label)
        return False

    return {path for path in paths if leads_to_flagged(path)}


def is_forbidden(item):
    """Tell whether syncing an item is forbidden, by itself or by one above it."""
    return item.sync_forbidden or bool(forbidden_at([item.path]))


def forbidden_under(paths):
    """Return the paths of the items under these paths that forbid syncing."""
    if not paths:
        return []
    return [
        str(path)
        for path in models.Item.objects.annotate(
            in_scope=RawSQL(
                '"drive_item"."path" <@ %s::ltree[]',
                ([str(path) for path in paths],),
                output_field=db.BooleanField(),
            )
        )
        .filter(sync_forbidden=True, in_scope=True)
        .values_list("path", flat=True)
    ]


def forbidding_item(item):
    """Return the closest item above that forbids syncing this one, or None."""
    labels = _labels(item.path)[:-1]
    above = {
        str(found.pk): found
        for found in models.Item.objects.filter(pk__in=labels, sync_forbidden=True)
    }
    closest = next((above[label] for label in reversed(labels) if label in above), None)
    if closest is not None:
        return closest
    # Through the restriction of the topmost folder, when it is a restricted one.
    restriction = models.Item.objects.filter(
        type=models.ItemTypeChoices.RESTRICTION,
        target_id=_labels(item.path)[0],
        ancestors_deleted_at__isnull=True,
    ).first()
    return forbidding_item(restriction) if restriction is not None else None
