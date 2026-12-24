"""Who shared an item: recorded on the access when someone grants it."""

import pytest
from rest_framework.test import APIClient

from core import factories, models
from core.services.accesses import batch_share_process_rows

pytestmark = pytest.mark.django_db


def test_models_item_access_granted_by_the_sharer_through_the_api():
    """An access created through the accesses endpoint records the person who created it."""
    sharer = factories.UserFactory()
    other = factories.UserFactory()
    item = factories.ItemFactory(users=[(sharer, "owner")])
    client = APIClient()
    client.force_login(sharer)

    response = client.post(
        f"/api/v1.0/items/{item.id!s}/accesses/",
        {"user_id": str(other.id), "role": "editor"},
        format="json",
    )

    assert response.status_code == 201
    assert models.ItemAccess.objects.get(item=item, user=other).granted_by == sharer


def test_models_item_access_granted_by_the_issuer_of_a_batch_share():
    """A batch share records its issuer on the accesses it creates."""
    sharer = factories.UserFactory()
    other = factories.UserFactory(email="other@example.com")
    item = factories.ItemFactory(users=[(sharer, "owner")])

    batch_share_process_rows(item, sharer, {"other@example.com": "reader"})

    assert models.ItemAccess.objects.get(item=item, user=other).granted_by == sharer


def test_models_item_access_granted_by_the_issuer_of_an_invitation():
    """An invitation turned into an access when its guest signs up keeps who sent it."""
    sharer = factories.UserFactory()
    item = factories.ItemFactory()
    factories.InvitationFactory(email="guest@example.com", item=item, issuer=sharer)

    guest = factories.UserFactory(email="guest@example.com")

    assert models.ItemAccess.objects.get(item=item, user=guest).granted_by == sharer


def test_models_item_access_granted_by_is_empty_for_an_owner_s_own_access():
    """Creating an item gives its creator an owner access nobody granted."""
    owner = factories.UserFactory()
    client = APIClient()
    client.force_login(owner)

    response = client.post("/api/v1.0/items/", {"type": "folder", "title": "Mine"}, format="json")

    assert response.status_code == 201
    access = models.ItemAccess.objects.get(item_id=response.json()["id"], user=owner)
    assert access.granted_by is None
