"""
The desktop devices' daily round (sprint 6, T094): a silent computer is told to its user at 7
days, again at 30, then no more; a device not seen for 90 days is deleted.
"""

from datetime import timedelta

from django.core import mail
from django.core.management import call_command
from django.utils import timezone

import pytest

from core import factories, models
from core.services import desktop_devices

pytestmark = pytest.mark.django_db

# pylint: disable=no-member


@pytest.fixture(autouse=True)
def _smtp(settings):
    settings.EMAIL_HOST = "smtp.example.com"
    settings.DESKTOP_SILENT_DAYS = 7


def _device(days_silent, **kwargs):
    now = timezone.now()
    device = factories.DeviceFactory(last_sync=now - timedelta(days=days_silent), **kwargs)
    models.Device.objects.filter(pk=device.pk).update(created_at=now - timedelta(days=200))
    return device


def test_desktop_devices_a_silent_computer_is_told_at_7_then_30_days_then_no_more():
    """One email at 7 days, a second at 30, then none; the user reads which computer and since."""
    user = factories.UserFactory(email="camille@example.com", language="en-us")
    device = _device(8, user=user, device_id="a3f9c21e-0000-4000-8000-000000000000")
    assert desktop_devices.run() == (1, 0)
    email = mail.outbox[0]
    assert email.to == ["camille@example.com"]
    assert email.subject.startswith("Your computer Windows 11 · a3f9c21e has not synced since")
    assert "The files you changed there since then are not on Drive." in email.body
    assert "Open My devices" in email.body and "/devices]" in email.body
    assert desktop_devices.run() == (0, 0), "not again before 30 days"

    models.Device.objects.filter(pk=device.pk).update(
        last_sync=timezone.now() - timedelta(days=31)
    )
    assert desktop_devices.run() == (1, 0)
    models.Device.objects.filter(pk=device.pk).update(
        last_sync=timezone.now() - timedelta(days=60)
    )
    assert desktop_devices.run() == (0, 0), "two emails at most"
    assert len(mail.outbox) == 2


def test_desktop_devices_a_syncing_or_removed_computer_is_not_told():
    """A recent sync, a removed device or an inactive user: no email."""
    _device(2)
    _device(20, revoked_at=timezone.now())
    _device(20, user=factories.UserFactory(is_active=False))
    assert desktop_devices.run() == (0, 0)
    assert not mail.outbox


def test_desktop_devices_never_synced_counts_from_first_seen():
    """A device that never finished a sync is silent since it was first seen."""
    device = factories.DeviceFactory(last_sync=None)
    assert desktop_devices.run() == (0, 0)
    models.Device.objects.filter(pk=device.pk).update(
        created_at=timezone.now() - timedelta(days=8)
    )
    assert desktop_devices.run() == (1, 0)


def test_desktop_devices_old_devices_are_deleted():
    """A device not seen for 90 days is deleted, with nothing sent."""
    old = _device(100)
    models.Device.objects.filter(pk=old.pk).update(
        last_seen=timezone.now() - timedelta(days=91), silent_emails=2
    )
    kept = _device(1)
    call_command("desktop_devices")
    assert list(models.Device.objects.all()) == [kept]
