"""
The desktop devices' daily round (sprint 6, T094): a computer that has not synced for
DESKTOP_SILENT_DAYS days is told to its user by email, again at 30 days, then no more; a device
not seen for DESKTOP_DEVICE_RETENTION_DAYS days is deleted.
"""

import logging
from datetime import timedelta

from django.conf import settings
from django.db.models import Q
from django.utils import formats, timezone
from django.utils.html import format_html
from django.utils.translation import get_language, override
from django.utils.translation import gettext as _

from core import models
from core.services.mail import get_email_base_url, send_templated_email

logger = logging.getLogger(__name__)

# The second email, then none.
SECOND_EMAIL_DAYS = 30


def silent_since(device):
    """Since when the device has not synced: its last sync, else since it was first seen."""
    return device.last_sync or device.created_at


def due(device, now):
    """The email due for the device now: 1 (the first), 2 (the second) or None."""
    if device.revoked_at is not None:
        return None
    days = (now - silent_since(device)).days
    if device.silent_emails == 0 and days >= settings.DESKTOP_SILENT_DAYS:
        return 1
    if device.silent_emails == 1 and days >= max(SECOND_EMAIL_DAYS, settings.DESKTOP_SILENT_DAYS):
        return 2
    return None


def send_silent_email(device):
    """Tell the user that one of their computers has not synced since a date."""
    user = device.user
    language = user.language or get_language()
    since = silent_since(device)
    with override(language):
        date = formats.date_format(timezone.localtime(since), "j F")
        context = {
            "title": _("One of your computers no longer syncs with Drive."),
            "message": format_html(
                _(
                    "Your computer <strong>{device}</strong> has not synced with Drive since "
                    "{date}. The files you changed there since then are not on Drive. Open "
                    "Drive Desktop on that computer, or remove it from My devices if you no "
                    "longer use it."
                ),
                device=device.label,
                date=date,
            ),
            "button": _("Open My devices"),
            "link": f"{get_email_base_url()}/devices",
        }
        subject = _("Your computer {device} has not synced since {date}").format(
            device=device.label, date=date
        )
    send_templated_email(subject, [user.email], "invitation", context, language)


def run(now=None):
    """The daily round: emails due, then old devices deleted. Returns (emails, deleted)."""
    now = now or timezone.now()
    sent = 0
    first = now - timedelta(days=settings.DESKTOP_SILENT_DAYS)
    candidates = (
        models.Device.objects.filter(revoked_at__isnull=True, silent_emails__lt=2)
        .filter(Q(last_sync__lt=first) | Q(last_sync__isnull=True, created_at__lt=first))
        .select_related("user")
    )
    for device in candidates:
        number = due(device, now)
        if number is None or not device.user.is_active:
            continue
        send_silent_email(device)
        device.silent_emails = number
        device.save(update_fields=["silent_emails", "updated_at"])
        sent += 1
    retention = now - timedelta(days=settings.DESKTOP_DEVICE_RETENTION_DAYS)
    deleted, _counts = models.Device.objects.filter(last_seen__lt=retention).delete()
    logger.info("desktop devices: %d emails sent, %d devices deleted", sent, deleted)
    return sent, deleted
