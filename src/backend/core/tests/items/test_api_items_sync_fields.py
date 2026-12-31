"""
Tests for the fields a sync client reads on items: content version, parent and lock.
"""

from django.db import connection
from django.test.utils import CaptureQueriesContext

import pytest
from rest_framework.test import APIClient

from core import factories, models
from wopi.services.lock import LockService

pytestmark = pytest.mark.django_db


def _children(client, folder):
    response = client.get(f"/api/v1.0/items/{folder.id!s}/children/")
    assert response.status_code == 200
    return {result["id"]: result for result in response.json()["results"]}


def _owner_client(folder):
    user = factories.UserFactory()
    factories.UserItemAccessFactory(item=folder, user=user, role="owner")
    client = APIClient()
    client.force_login(user)
    return client


def test_api_items_sync_fields_content_version_is_the_rank_of_the_current_version():
    """A file's content version grows with every new version; a folder has none."""
    folder = factories.ItemFactory(type=models.ItemTypeChoices.FOLDER)
    file = factories.ItemFactory(
        parent=folder,
        type=models.ItemTypeChoices.FILE,
        update_upload_state=models.ItemUploadStateChoices.READY,
    )
    for _ in range(3):
        factories.ItemVersionFactory(item=file)
    subfolder = factories.ItemFactory(parent=folder, type=models.ItemTypeChoices.FOLDER)

    children = _children(_owner_client(folder), folder)

    # Ranks count from 0: the third version is rank 2.
    assert children[str(file.id)]["content_version"] == 2
    assert children[str(subfolder.id)]["content_version"] is None


def test_api_items_sync_fields_retrieve_gives_the_content_version():
    """The detail view reads the current version of a single file."""
    folder = factories.ItemFactory(type=models.ItemTypeChoices.FOLDER)
    file = factories.ItemFactory(
        parent=folder,
        type=models.ItemTypeChoices.FILE,
        update_upload_state=models.ItemUploadStateChoices.READY,
    )
    factories.ItemVersionFactory(item=file)
    factories.ItemVersionFactory(item=file)

    response = _owner_client(folder).get(f"/api/v1.0/items/{file.id!s}/")

    assert response.status_code == 200
    assert response.json()["content_version"] == 1


def test_api_items_sync_fields_parent_id():
    """The parent is the item above in the tree, none for the top of a tree."""
    folder = factories.ItemFactory(type=models.ItemTypeChoices.FOLDER)
    child = factories.ItemFactory(parent=folder, type=models.ItemTypeChoices.FOLDER)
    client = _owner_client(folder)

    assert _children(client, folder)[str(child.id)]["parent_id"] == str(folder.id)
    assert client.get(f"/api/v1.0/items/{folder.id!s}/").json()["parent_id"] is None


def test_api_items_sync_fields_is_locked_follows_the_wopi_lock():
    """A file open in an online editor is reported locked, the others are not."""
    folder = factories.ItemFactory(type=models.ItemTypeChoices.FOLDER)
    locked, free = (
        factories.ItemFactory(
            parent=folder,
            type=models.ItemTypeChoices.FILE,
            update_upload_state=models.ItemUploadStateChoices.READY,
        )
        for _ in range(2)
    )
    LockService(locked).lock("editor-lock")
    client = _owner_client(folder)

    children = _children(client, folder)
    assert children[str(locked.id)]["is_locked"] is True
    assert children[str(free.id)]["is_locked"] is False
    assert client.get(f"/api/v1.0/items/{locked.id!s}/").json()["is_locked"] is True


def test_api_items_sync_fields_cost_one_query_per_page():
    """
    The content versions of a page are read in one query, whatever the number of files
    in the page and of versions per file.
    """

    def queries_for(nb_files, nb_versions):
        folder = factories.ItemFactory(type=models.ItemTypeChoices.FOLDER)
        for _ in range(nb_files):
            file = factories.ItemFactory(
                parent=folder,
                type=models.ItemTypeChoices.FILE,
                update_upload_state=models.ItemUploadStateChoices.READY,
            )
            for _ in range(nb_versions):
                factories.ItemVersionFactory(item=file)
        client = _owner_client(folder)
        _children(client, folder)  # warm the caches of the accesses
        with CaptureQueriesContext(connection) as context:
            _children(client, folder)
        return len(context)

    assert queries_for(nb_files=1, nb_versions=1) == queries_for(nb_files=8, nb_versions=5)
