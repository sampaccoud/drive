"""
Tests for on_conflict on item creation, rename and move: a sync client asks Drive to
refuse a title a sibling already has instead of renaming its item behind its back.
"""

import pytest
from rest_framework.test import APIClient

from core import factories, models

pytestmark = pytest.mark.django_db

TITLE_CONFLICT = {
    "type": "client_error",
    "errors": [
        {
            "code": "title_conflict",
            "detail": "An item with this title already exists here.",
            "attr": None,
        }
    ],
}


def _folder_with_owner():
    user = factories.UserFactory()
    folder = factories.ItemFactory(type=models.ItemTypeChoices.FOLDER)
    factories.UserItemAccessFactory(item=folder, user=user, role="owner")
    client = APIClient()
    client.force_login(user)
    return client, folder


def _child(folder, title, item_type=models.ItemTypeChoices.FOLDER):
    return factories.ItemFactory(parent=folder, title=title, type=item_type)


def test_api_items_on_conflict_create_folder_fail():
    """A folder whose title a sibling has is refused, and nothing is created."""
    client, folder = _folder_with_owner()
    _child(folder, "Reports")

    response = client.post(
        f"/api/v1.0/items/{folder.id!s}/children/?on_conflict=fail",
        {"type": models.ItemTypeChoices.FOLDER, "title": "Reports"},
    )

    assert response.status_code == 409
    assert response.json() == TITLE_CONFLICT
    assert folder.children().count() == 1


def test_api_items_on_conflict_create_file_fail():
    """A file's title is its filename: a sibling with that name refuses it."""
    client, folder = _folder_with_owner()
    _child(folder, "notes.txt", models.ItemTypeChoices.FILE)

    response = client.post(
        f"/api/v1.0/items/{folder.id!s}/children/?on_conflict=fail",
        {"type": models.ItemTypeChoices.FILE, "filename": "notes.txt", "size": 8},
    )

    assert response.status_code == 409
    assert response.json() == TITLE_CONFLICT


def test_api_items_on_conflict_create_rename_is_the_default():
    """Without on_conflict, or with "rename", Drive keeps adding its numeric suffix."""
    client, folder = _folder_with_owner()
    _child(folder, "Reports")

    for url in (
        f"/api/v1.0/items/{folder.id!s}/children/",
        f"/api/v1.0/items/{folder.id!s}/children/?on_conflict=rename",
    ):
        response = client.post(url, {"type": models.ItemTypeChoices.FOLDER, "title": "Reports"})
        assert response.status_code == 201
        assert response.json()["title"].startswith("Reports_")


def test_api_items_on_conflict_create_free_title_with_fail():
    """A free title is created as asked, even with on_conflict=fail."""
    client, folder = _folder_with_owner()
    _child(folder, "Reports")

    response = client.post(
        f"/api/v1.0/items/{folder.id!s}/children/?on_conflict=fail",
        {"type": models.ItemTypeChoices.FOLDER, "title": "Invoices"},
    )

    assert response.status_code == 201
    assert response.json()["title"] == "Invoices"


def test_api_items_on_conflict_deleted_sibling_does_not_conflict():
    """A sibling in the trash does not hold its title."""
    client, folder = _folder_with_owner()
    trashed = _child(folder, "Reports")
    trashed.soft_delete()

    response = client.post(
        f"/api/v1.0/items/{folder.id!s}/children/?on_conflict=fail",
        {"type": models.ItemTypeChoices.FOLDER, "title": "Reports"},
    )

    assert response.status_code == 201


def test_api_items_on_conflict_invalid_value():
    """Only "rename" and "fail" are understood."""
    client, folder = _folder_with_owner()

    response = client.post(
        f"/api/v1.0/items/{folder.id!s}/children/?on_conflict=overwrite",
        {"type": models.ItemTypeChoices.FOLDER, "title": "Reports"},
    )

    assert response.status_code == 400
    assert response.json()["errors"][0]["code"] == "item_on_conflict_invalid"


def test_api_items_on_conflict_rename_fail():
    """Renaming to a sibling's title is refused and the title is unchanged."""
    client, folder = _folder_with_owner()
    _child(folder, "Reports")
    item = _child(folder, "Drafts")

    response = client.patch(
        f"/api/v1.0/items/{item.id!s}/?on_conflict=fail", {"title": "Reports"}, format="json"
    )

    assert response.status_code == 409
    assert response.json() == TITLE_CONFLICT
    item.refresh_from_db()
    assert item.title == "Drafts"


def test_api_items_on_conflict_rename_to_its_own_title():
    """Keeping its own title is not a conflict with itself."""
    client, folder = _folder_with_owner()
    item = _child(folder, "Drafts")

    response = client.patch(
        f"/api/v1.0/items/{item.id!s}/?on_conflict=fail", {"title": "Drafts"}, format="json"
    )

    assert response.status_code == 200


def test_api_items_on_conflict_rename_default_adds_a_suffix():
    """Without on_conflict a rename to a sibling's title still gets a suffix."""
    client, folder = _folder_with_owner()
    _child(folder, "Reports")
    item = _child(folder, "Drafts")

    response = client.patch(f"/api/v1.0/items/{item.id!s}/", {"title": "Reports"}, format="json")

    assert response.status_code == 200
    assert response.json()["title"].startswith("Reports_")


def test_api_items_on_conflict_move_fail():
    """Moving next to an item with the same title is refused and nothing moves."""
    client, folder = _folder_with_owner()
    target = _child(folder, "Archive")
    _child(target, "Reports")
    item = _child(folder, "Reports")

    response = client.post(
        f"/api/v1.0/items/{item.id!s}/move/?on_conflict=fail",
        {"target_item_id": str(target.id)},
        format="json",
    )

    assert response.status_code == 409
    assert response.json() == TITLE_CONFLICT
    item.refresh_from_db()
    assert item.parent() == folder


def test_api_items_on_conflict_move_default_keeps_the_homonym():
    """Without on_conflict a move keeps the title, as Drive always did."""
    client, folder = _folder_with_owner()
    target = _child(folder, "Archive")
    _child(target, "Reports")
    item = _child(folder, "Reports")

    response = client.post(
        f"/api/v1.0/items/{item.id!s}/move/",
        {"target_item_id": str(target.id)},
        format="json",
    )

    assert response.status_code == 200
    item.refresh_from_db()
    assert item.parent() == target
    assert item.title == "Reports"


def test_api_items_on_conflict_replayed_creation_is_refused():
    """
    A creation replayed with an id already used is refused with Drive's existing code:
    the sync client then reads that item and takes it as its own.
    """
    client, folder = _folder_with_owner()
    existing = _child(folder, "Reports")

    response = client.post(
        f"/api/v1.0/items/{folder.id!s}/children/",
        {"id": str(existing.id), "type": models.ItemTypeChoices.FOLDER, "title": "Reports"},
    )

    assert response.status_code == 400
    assert response.json()["errors"][0]["code"] == "item_create_existing_id"
