"""Multipart uploads of new files and versions, in parts of one block of the content hash."""

import base64
import hashlib
import secrets

from django.core.files.storage import default_storage

import pytest
import requests

from core import factories, models
from core.services import blobs, multipart
from core.tasks.item import process_item_purge
from core.tests.items.version_helpers import file_with_versions, logged_in_client

pytestmark = pytest.mark.django_db

PART = multipart.PART_SIZE


def _content(size=PART + 1024):
    """Return a text content of more than one part, unique to the test."""
    head = f"{secrets.token_hex(16)}\n".encode()
    return (head + b"a line of text\n" * (size // 15 + 1))[:size]


def _parts(content):
    """Return the parts of a content with their base64 SHA-256."""
    chunks = [content[i : i + PART] for i in range(0, len(content), PART)]
    return [
        {
            "number": number,
            "data": chunk,
            "size": len(chunk),
            "sha256": base64.b64encode(hashlib.sha256(chunk).digest()).decode(),
        }
        for number, chunk in enumerate(chunks, start=1)
    ]


def _content_hash(content):
    """Return the content hash: the SHA-256 of the SHA-256 digests of the blocks."""
    return hashlib.sha256(
        b"".join(
            hashlib.sha256(content[i : i + PART]).digest() for i in range(0, len(content), PART)
        )
    ).hexdigest()


@pytest.fixture(name="owner")
def fixture_owner(settings):
    """A user with a folder, uploading to a storage reached directly."""
    settings.BLOB_STORAGE_ENABLED = True
    # The test client runs on the storage network, outside the browser.
    settings.AWS_S3_DOMAIN_REPLACE = None
    user = factories.UserFactory()
    folder = factories.ItemFactory(type=models.ItemTypeChoices.FOLDER, users=[(user, "owner")])
    return user, folder


def _create(client, folder, content, **extra):
    """Create a file to upload in parts."""
    return client.post(
        f"/api/v1.0/items/{folder.pk}/children/",
        {
            "type": "file",
            "filename": "notes.txt",
            "size": len(content),
            "upload_hash": _content_hash(content),
            "part_size": PART,
            **extra,
        },
        format="json",
    )


def _upload(client, base, parts, **token):
    """Sign the parts, send them to the storage and return what completes the upload."""
    signed = client.post(
        f"{base}upload-parts/",
        {"parts": [{k: part[k] for k in ("number", "size", "sha256")} for part in parts], **token},
        format="json",
    )
    assert signed.status_code == 200, signed.json()
    completed = []
    for part, url in zip(parts, signed.json()["parts"], strict=True):
        assert url["headers"] == {
            "Content-Length": str(part["size"]),
            "x-amz-checksum-sha256": part["sha256"],
        }
        response = requests.put(url["url"], data=part["data"], headers=url["headers"], timeout=30)
        response.raise_for_status()
        completed.append(
            {"number": part["number"], "etag": response.headers["ETag"], "sha256": part["sha256"]}
        )
    return completed


def _uploads_of(key):
    """Return the multipart uploads in progress for a key."""
    uploads = default_storage.connection.meta.client.list_multipart_uploads(
        Bucket=default_storage.bucket_name, Prefix=key
    )
    return [upload for upload in uploads.get("Uploads", []) if upload["Key"] == key]


def test_api_item_multipart_upload_new_file(owner):
    """A file uploaded in parts should get its content hash from the storage, without a read."""
    user, folder = owner
    client = logged_in_client(user)
    content = _content()

    created = _create(client, folder, content)

    assert created.status_code == 201, created.json()
    body = created.json()
    assert body["policy"] is None
    assert body["upload"]["part_size"] == PART
    assert body["upload"]["parts"] == 2
    base = f"/api/v1.0/items/{body['id']}/"
    completed = _upload(client, base, _parts(content))

    received = client.get(f"{base}upload-parts/")
    assert received.status_code == 200
    assert [part["number"] for part in received.json()["parts_received"]] == [1, 2]
    assert [part["size"] for part in received.json()["parts_received"]] == [PART, 1024]

    ended = client.post(f"{base}upload-ended/", {"parts": completed}, format="json")

    assert ended.status_code == 200, ended.json()
    item = models.Item.objects.get(pk=body["id"])
    assert item.blob.content_hash == _content_hash(content)
    # A multipart upload gives no plain SHA-256: the blob is stored under its content hash.
    assert item.blob.hash == _content_hash(content)
    assert item.blob.size == len(content)
    with default_storage.open(item.blob.file_key, "rb") as file:
        assert file.read() == content


def test_api_item_multipart_upload_same_content_reuses_the_blob(owner):
    """A second upload of the same content should share the blob of the first one."""
    user, folder = owner
    client = logged_in_client(user)
    content = _content()
    blob_ids = []
    for _ in range(2):
        body = _create(client, folder, content).json()
        base = f"/api/v1.0/items/{body['id']}/"
        completed = _upload(client, base, _parts(content))
        assert (
            client.post(f"{base}upload-ended/", {"parts": completed}, format="json").status_code
            == 200
        )
        blob_ids.append(models.Item.objects.get(pk=body["id"]).blob_id)

    assert blob_ids[0] == blob_ids[1]


def test_api_item_multipart_upload_finds_a_blob_of_one_upload(owner):
    """A multipart upload should find the blob of the same content uploaded in one request."""
    user, folder = owner
    client = logged_in_client(user)
    content = _content()
    with blobs.stored_blob(content) as stored:
        pass
    body = _create(client, folder, content).json()
    base = f"/api/v1.0/items/{body['id']}/"
    completed = _upload(client, base, _parts(content))

    assert (
        client.post(f"{base}upload-ended/", {"parts": completed}, format="json").status_code == 200
    )

    assert models.Item.objects.get(pk=body["id"]).blob_id == stored.pk


@pytest.mark.parametrize("size", [0, 1000, PART])
def test_api_item_multipart_upload_of_one_part_refused(owner, size):
    """A file of one part has nothing to gain from a multipart upload."""
    user, folder = owner

    response = _create(logged_in_client(user), folder, _content(size))

    assert response.status_code == 400
    assert response.json()["errors"][0]["code"] == "part_size_invalid"


def test_api_item_multipart_upload_other_part_size_refused(owner):
    """The part size is the block size of the content hash, and no other."""
    user, folder = owner

    response = _create(logged_in_client(user), folder, _content(), part_size=8 * 1024 * 1024)

    assert response.status_code == 400
    assert response.json()["errors"][0]["attr"] == "part_size"


def test_api_item_multipart_upload_needs_blob_storage(owner, settings):
    """Without blob storage, the checksum of the parts has no use: refuse the upload."""
    settings.BLOB_STORAGE_ENABLED = False
    user, folder = owner

    response = _create(logged_in_client(user), folder, _content())

    assert response.status_code == 400
    assert response.json()["errors"][0]["code"] == "part_size_invalid"


@pytest.mark.parametrize(
    ("number", "size"), [(1, PART - 1), (2, PART), (3, 1024), (0, 1024)], ids=str
)
def test_api_item_multipart_upload_sign_wrong_part(owner, number, size):
    """Drive should sign a part only with its number and exact size."""
    user, folder = owner
    client = logged_in_client(user)
    body = _create(client, folder, _content()).json()

    response = client.post(
        f"/api/v1.0/items/{body['id']}/upload-parts/",
        {"parts": [{"number": number, "size": size, "sha256": "A" * 43 + "="}]},
        format="json",
    )

    assert response.status_code == 400


def test_api_item_multipart_upload_corrupted_part_refused_by_the_storage(owner):
    """The storage should refuse a part whose bytes do not have the signed SHA-256."""
    user, folder = owner
    client = logged_in_client(user)
    content = _content()
    body = _create(client, folder, content).json()
    part = _parts(content)[1]
    signed = client.post(
        f"/api/v1.0/items/{body['id']}/upload-parts/",
        {"parts": [{"number": 2, "size": part["size"], "sha256": part["sha256"]}]},
        format="json",
    ).json()["parts"][0]

    response = requests.put(
        signed["url"], data=b"x" * part["size"], headers=signed["headers"], timeout=30
    )

    assert response.status_code == 400


def test_api_item_multipart_upload_missing_part(owner):
    """The end of an upload should list every part, in order."""
    user, folder = owner
    client = logged_in_client(user)
    content = _content()
    body = _create(client, folder, content).json()
    base = f"/api/v1.0/items/{body['id']}/"
    completed = _upload(client, base, _parts(content))

    response = client.post(f"{base}upload-ended/", {"parts": completed[:1]}, format="json")

    assert response.status_code == 400
    assert response.json()["errors"][0]["code"] == "parts_incomplete"


def test_api_item_multipart_upload_announced_hash_mismatch(owner):
    """A content hash announced for another content should refuse the upload."""
    user, folder = owner
    client = logged_in_client(user)
    content = _content()
    body = _create(client, folder, content, upload_hash=_content_hash(_content())).json()
    base = f"/api/v1.0/items/{body['id']}/"
    completed = _upload(client, base, _parts(content))

    response = client.post(f"{base}upload-ended/", {"parts": completed}, format="json")

    assert response.status_code == 400
    assert response.json()["errors"][0]["code"] == "file_hash_mismatch"
    assert not models.Item.objects.filter(pk=body["id"], blob__isnull=False).exists()


def test_api_item_multipart_upload_challenge_aborts_the_upload(owner, settings):
    """A proof of possession should attach the known blob and free the parts uploaded."""
    settings.BLOB_UPLOAD_CHALLENGE_ENABLED = True
    user, folder = owner
    client = logged_in_client(user)
    content = _content()
    known = _create(client, folder, content).json()
    base = f"/api/v1.0/items/{known['id']}/"
    assert (
        client.post(
            f"{base}upload-ended/", {"parts": _upload(client, base, _parts(content))}, format="json"
        ).status_code
        == 200
    )
    blob = models.Item.objects.get(pk=known["id"]).blob
    blob.upload_state = models.ItemUploadStateChoices.READY
    blob.save()

    body = _create(client, folder, content).json()
    item = models.Item.objects.get(pk=body["id"])
    challenge = body["upload_challenge"]
    digest = hashlib.sha256(
        content[challenge["offset"] : challenge["offset"] + challenge["length"]]
    ).hexdigest()
    assert _uploads_of(item.file_key)

    response = client.post(
        f"/api/v1.0/items/{body['id']}/upload-challenge/", {"digest": digest}, format="json"
    )

    assert response.status_code == 200, response.json()
    item.refresh_from_db()
    assert item.blob_id == blob.pk
    assert not _uploads_of(item.file_key)


@pytest.fixture(name="version_owner")
def fixture_version_owner(owner):
    """A ready file of the owner, with two versions: its content version is 1."""
    user, _ = owner
    item, _, _ = file_with_versions(users=[(user, "owner")])
    return user, item


def _reserve(client, item, content, **extra):
    """Reserve a multipart upload of a new version."""
    return client.post(
        f"/api/v1.0/items/{item.pk}/versions/",
        {
            "size": len(content),
            "upload_hash": _content_hash(content),
            "part_size": PART,
            **extra,
        },
        format="json",
    )


def test_api_item_multipart_upload_new_version(version_owner):
    """A version uploaded in parts should become the new content version."""
    user, item = version_owner
    client = logged_in_client(user)
    content = _content()

    reserved = _reserve(client, item, content, base_version=1)

    assert reserved.status_code == 201, reserved.json()
    token = reserved.json()["upload_token"]
    assert "policy" not in reserved.json()
    assert reserved.json()["upload"]["parts"] == 2
    base = f"/api/v1.0/items/{item.pk}/versions/"
    completed = _upload(client, base, _parts(content), upload_token=token)
    received = client.get(f"{base}upload-parts/", {"upload_token": token})
    assert len(received.json()["parts_received"]) == 2

    ended = client.post(
        f"{base}upload-ended/", {"upload_token": token, "parts": completed}, format="json"
    )

    assert ended.status_code == 201, ended.json()
    assert ended.json()["rank"] == 2
    item.refresh_from_db()
    assert item.blob.content_hash == _content_hash(content)


def test_api_item_multipart_upload_version_base_version_changed(version_owner):
    """A reservation on a version that is no longer the current one should be refused."""
    user, item = version_owner

    response = _reserve(logged_in_client(user), item, _content(), base_version=0)

    assert response.status_code == 409
    assert response.json()["errors"][0]["code"] == "version_conflict"
    assert not models.Item.objects.filter(upload_state="pending", creator=item.creator).exists()


def test_api_item_multipart_upload_version_cancel_aborts(
    version_owner, django_capture_on_commit_callbacks
):
    """Cancelling a version upload should free the parts that the storage holds."""
    user, item = version_owner
    client = logged_in_client(user)
    content = _content()
    token = _reserve(client, item, content).json()["upload_token"]
    pending = models.Item.objects.get(upload_state="pending", creator=item.creator)
    _upload(client, f"/api/v1.0/items/{item.pk}/versions/", _parts(content)[:1], upload_token=token)
    assert _uploads_of(pending.file_key)

    with django_capture_on_commit_callbacks(execute=True):
        response = client.post(
            f"/api/v1.0/items/{item.pk}/versions/cancel-upload/",
            {"upload_token": token},
            format="json",
        )

    assert response.status_code == 204
    assert not _uploads_of(pending.file_key)


def test_api_item_multipart_upload_purge_aborts(owner):
    """The purge of an abandoned file should free the parts of its upload."""
    user, folder = owner
    client = logged_in_client(user)
    content = _content()
    body = _create(client, folder, content).json()
    item = models.Item.objects.get(pk=body["id"])
    _upload(client, f"/api/v1.0/items/{item.pk}/", _parts(content)[:1])
    assert _uploads_of(item.file_key)
    item.soft_delete()
    item.hard_delete()

    process_item_purge(item.pk)

    assert not models.Item.objects.filter(pk=item.pk).exists()
    assert not _uploads_of(item.file_key)
