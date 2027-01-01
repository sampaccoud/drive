"""The wopi_lock management command: sets and releases an item's WOPI lock."""

from io import StringIO

from django.core.management import CommandError, call_command

import pytest

from core import factories, models
from wopi.services.lock import LockService

pytestmark = pytest.mark.django_db


def test_wopi_lock_command_sets_then_releases_the_lock():
    """The item reads as locked, as when the online editor holds it, then unlocked."""
    item = factories.ItemFactory(type=models.ItemTypeChoices.FILE)
    out = StringIO()

    call_command("wopi_lock", str(item.pk), stdout=out)
    assert LockService(item).is_locked()
    assert LockService(item).get_lock() == "manage-command"

    call_command("wopi_lock", str(item.pk), "--release", stdout=out)
    assert not LockService(item).is_locked()


def test_wopi_lock_command_refuses_an_unknown_item():
    """An unknown id is an error, not a lock on nothing."""
    with pytest.raises(CommandError):
        call_command("wopi_lock", "00000000-0000-0000-0000-000000000000")
