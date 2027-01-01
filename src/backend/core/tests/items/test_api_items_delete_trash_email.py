"""
Tests for items API endpoint in drive's core app: who hears of an item sent to the trash.

Desktop clients never trash what a user deletes on a computer (they hide it there), so sending
to the trash is a deliberate action in Drive: its owners and administrators get an email,
whoever deleted it excepted.
"""

from django.core import mail
from django.test import override_settings

import pytest
from rest_framework.test import APIClient

from core import factories, models

pytestmark = pytest.mark.django_db


def _folder_with_people():
    """Marie owns "Budget", Jean administers it, Léa edits it; Paul co-owns one file."""
    marie, jean, lea, paul = (
        factories.UserFactory(email=f"{name}@example.com", language="en-us")
        for name in ("marie", "jean", "lea", "paul")
    )
    budget = factories.ItemFactory(title="Budget", type=models.ItemTypeChoices.FOLDER)
    factories.UserItemAccessFactory(item=budget, user=marie, role=models.RoleChoices.OWNER)
    factories.UserItemAccessFactory(item=budget, user=jean, role=models.RoleChoices.ADMIN)
    factories.UserItemAccessFactory(item=budget, user=lea, role=models.RoleChoices.EDITOR)
    plan = factories.ItemFactory(parent=budget, title="plan.ods", type=models.ItemTypeChoices.FILE)
    factories.UserItemAccessFactory(item=plan, user=paul, role=models.RoleChoices.OWNER)
    return marie, jean, lea, paul, plan


def test_api_items_delete_tells_owners_and_administrators(
    django_capture_on_commit_callbacks,
):
    """The owners and administrators above the item get an email; not the one who deleted
    it, nor an editor."""
    marie, _jean, _lea, _paul, plan = _folder_with_people()
    client = APIClient()
    client.force_login(marie)

    with django_capture_on_commit_callbacks(execute=True):
        response = client.delete(f"/api/v1.0/items/{plan.id!s}/")

    assert response.status_code == 204
    # pylint: disable-next=no-member
    recipients = sorted(email.to[0] for email in mail.outbox)
    assert recipients == ["jean@example.com", "paul@example.com"]
    # pylint: disable-next=no-member
    email = mail.outbox[0]
    assert "moved an item to the trash: plan.ods" in email.subject
    body = " ".join(email.body.split())
    assert "plan.ods" in body
    assert "30 days" in body
    assert "/explorer/trash" in body


def test_api_items_delete_alone_tells_nobody(django_capture_on_commit_callbacks):
    """An item nobody else manages: no email."""
    user = factories.UserFactory()
    item = factories.ItemFactory(type=models.ItemTypeChoices.FILE)
    factories.UserItemAccessFactory(item=item, user=user, role=models.RoleChoices.OWNER)
    client = APIClient()
    client.force_login(user)

    with django_capture_on_commit_callbacks(execute=True):
        response = client.delete(f"/api/v1.0/items/{item.id!s}/")

    assert response.status_code == 204
    # pylint: disable-next=no-member
    assert len(mail.outbox) == 0


@override_settings(
    EXTERNAL_API={
        "items": {"enabled": True, "actions": ["destroy"]},
        "item_access": {"enabled": False, "actions": []},
        "item_invitation": {"enabled": False, "actions": []},
    }
)
def test_api_items_delete_from_a_desktop_client_tells_nobody(
    user_token,
    resource_server_backend,  # pylint: disable=unused-argument
    user_specific_sub,
    django_capture_on_commit_callbacks,
):
    """A desktop client only trashes the conflict copies it made: no email."""
    item = factories.ItemFactory(link_reach=models.LinkReachChoices.RESTRICTED)
    factories.UserItemAccessFactory(
        item=item, user=user_specific_sub, role=models.RoleChoices.OWNER
    )
    other = factories.UserFactory()
    factories.UserItemAccessFactory(item=item, user=other, role=models.RoleChoices.ADMIN)
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {user_token}")

    with django_capture_on_commit_callbacks(execute=True):
        response = client.delete(f"/external_api/v1.0/items/{item.id!s}/")

    assert response.status_code == 204
    # pylint: disable-next=no-member
    assert len(mail.outbox) == 0
