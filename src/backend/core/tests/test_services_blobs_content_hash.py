"""Test the content hash of blobs: the SHA-256 of the SHA-256 digests of their blocks."""

import base64
import hashlib
from io import BytesIO, StringIO
from unittest import mock

from django.core.cache import cache
from django.core.files.storage import default_storage
from django.core.management import call_command
from django.db import connection

import pytest
from rest_framework.test import APIClient

from core import factories, models
from core.services import blobs

pytestmark = pytest.mark.django_db


def _reference(content, block):
    """Compute the content hash as its definition says."""
    digests = [
        hashlib.sha256(content[i : i + block]).digest() for i in range(0, len(content), block)
    ]
    return hashlib.sha256(b"".join(digests or [hashlib.sha256(b"").digest()])).hexdigest()


@pytest.fixture(name="small_blocks")
def fixture_small_blocks(monkeypatch):
    """Use blocks of 4 bytes, so that a test content has several."""
    monkeypatch.setattr(blobs, "CONTENT_BLOCK_SIZE", 4)
    return 4


@pytest.mark.parametrize("content", [b"", b"abc", b"abcd", b"abcde", b"abcdefgh", b"abcdefghi" * 3])
@pytest.mark.parametrize("chunk", [1, 3, 4, 7, 100])
def test_services_blobs_content_hasher(small_blocks, content, chunk):
    """The hasher should follow the definition, whatever the size of the chunks read."""
    hasher = blobs.ContentHasher()
    for i in range(0, len(content), chunk):
        hasher.update(content[i : i + chunk])

    assert hasher.hexdigests() == (
        hashlib.sha256(content).hexdigest(),
        _reference(content, small_blocks),
    )


def test_services_blobs_content_hash_of_one_block():
    """The content hash of a content of one block should come from its plain SHA-256."""
    content = b"hello"
    sha256 = hashlib.sha256(content).hexdigest()

    assert blobs.content_hash_of_digest(sha256) == _reference(content, blobs.CONTENT_BLOCK_SIZE)


def test_services_blobs_content_hash_migration_fills_blobs_of_one_block():
    """The migration should give the content hash to a blob of one block, from its key only."""
    small = factories.BlobFactory(size=16 * 1024 * 1024, content_hash=None)
    large = factories.BlobFactory(size=16 * 1024 * 1024 + 1, content_hash=None)

    with connection.cursor() as cursor:
        cursor.execute(blobs_migration().FILL_ONE_BLOCK_BLOBS)

    small.refresh_from_db()
    large.refresh_from_db()
    assert small.content_hash == hashlib.sha256(bytes.fromhex(small.hash)).hexdigest()
    assert large.content_hash is None


def blobs_migration():
    """Return the module of the migration, whose name starts with a digit."""
    return __import__("core.migrations.0046_blob_content_hash", fromlist=["FILL_ONE_BLOCK_BLOBS"])


def test_services_blobs_stored_blob_gets_the_content_hash(small_blocks):
    """A blob written by Drive should get both hashes and keep its plain SHA-256 as key."""
    content = b"abcdefghij"

    with blobs.stored_blob(content) as blob:
        pass

    assert blob.hash == hashlib.sha256(content).hexdigest()
    assert blob.content_hash == _reference(content, small_blocks)


def _put(key, content, *, checksum):
    """Put an object, with the SHA-256 checksum the storage verifies when asked, and head it."""
    s3_client = default_storage.connection.meta.client
    extra = {}
    if checksum:
        extra["ChecksumSHA256"] = base64.b64encode(hashlib.sha256(content).digest()).decode()
    s3_client.put_object(Bucket=default_storage.bucket_name, Key=key, Body=content, **extra)
    return s3_client.head_object(
        Bucket=default_storage.bucket_name, Key=key, ChecksumMode="ENABLED"
    )


def test_services_blobs_uploaded_blob_of_one_block_reads_nothing():
    """The checksum of an upload of one block should give the content hash without a read."""
    content = b"one block of content"
    head = _put("item/one-block", content, checksum=True)

    with mock.patch.object(
        default_storage.connection.meta.client, "get_object", side_effect=AssertionError
    ):
        with blobs.uploaded_blob("item/one-block", head) as blob:
            pass

    assert blob.hash == hashlib.sha256(content).hexdigest()
    assert blob.content_hash == _reference(content, blobs.CONTENT_BLOCK_SIZE)


def test_services_blobs_uploaded_blob_of_several_blocks_waits_for_the_task(small_blocks):
    """The checksum of a larger upload gives no content hash: the blob has none yet."""
    content = b"several blocks"
    head = _put("item/several-blocks", content, checksum=True)

    with blobs.uploaded_blob("item/several-blocks", head) as blob:
        pass

    assert blob.hash == hashlib.sha256(content).hexdigest()
    assert blob.content_hash is None
    assert blobs.compute_content_hash(blob.pk) == _reference(content, small_blocks)
    blob.refresh_from_db()
    assert blob.content_hash == _reference(content, small_blocks)


def test_services_blobs_uploaded_blob_read_gives_both_hashes(small_blocks):
    """An upload without a checksum is read: the read gives both hashes."""
    content = b"no checksum here"
    head = _put("item/read", content, checksum=False)

    with blobs.uploaded_blob("item/read", head) as blob:
        pass

    assert blob.hash == hashlib.sha256(content).hexdigest()
    assert blob.content_hash == _reference(content, small_blocks)


def test_services_blobs_uploaded_blob_completes_an_older_blob(small_blocks):
    """A read of a content stored before its content hash should give the hash to that blob."""
    content = b"stored long ago"
    older = factories.BlobFactory(
        hash=hashlib.sha256(content).hexdigest(), size=len(content), content_hash=None
    )
    head = _put("item/again", content, checksum=False)

    with blobs.uploaded_blob("item/again", head) as blob:
        pass

    assert blob.pk == older.pk
    older.refresh_from_db()
    assert older.content_hash == _reference(content, small_blocks)


def test_services_blobs_compute_content_hash_of_a_deleted_blob():
    """A blob whose object is gone should keep no content hash, without an error."""
    blob = factories.BlobFactory(size=10, content_hash=None)

    assert blobs.compute_content_hash(blob.pk) is None
    blob.refresh_from_db()
    assert blob.content_hash is None


def _file_with_blob(user, blob):
    """Create a ready file of a user, served by a blob."""
    return factories.ItemFactory(
        type=models.ItemTypeChoices.FILE,
        update_upload_state=models.ItemUploadStateChoices.READY,
        filename="big.bin",
        users=[(user, "owner")],
        blob=blob,
    )


def _get_twice(client, path, django_capture_on_commit_callbacks):
    """Get an item twice and return the first response and the number of tasks started."""
    with mock.patch("core.tasks.item.compute_blob_content_hash.delay") as delay:
        with django_capture_on_commit_callbacks(execute=True):
            response = client.get(path)
            client.get(path)
    assert response.status_code == 200
    return response.json(), delay.call_count


@pytest.mark.usefixtures("resource_server_backend")
def test_api_items_content_hash_requested_by_a_sync_client(
    user_token, user_specific_sub, django_capture_on_commit_callbacks
):
    """A sync client should start the task once for a blob without the content hash."""
    cache.clear()
    item = _file_with_blob(user_specific_sub, factories.BlobFactory(size=10**9, content_hash=None))
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {user_token}")

    body, started = _get_twice(
        client, f"/external_api/v1.0/items/{item.id!s}/", django_capture_on_commit_callbacks
    )

    assert body["content_hash"] is None
    assert started == 1


def test_api_items_content_hash_not_requested_by_the_web(django_capture_on_commit_callbacks):
    """The web client does not compare contents: it should start no task."""
    cache.clear()
    user = factories.UserFactory()
    item = _file_with_blob(user, factories.BlobFactory(size=10**9, content_hash=None))
    client = APIClient()
    client.force_login(user)

    body, started = _get_twice(
        client, f"/api/v1.0/items/{item.id!s}/", django_capture_on_commit_callbacks
    )

    assert body["content_hash"] is None
    assert started == 0


def test_commands_compute_content_hashes(small_blocks):
    """The command should give the content hash to every blob without one, missing or not."""
    content = b"a large file, in blocks"
    head = _put("item/large", content, checksum=True)
    with blobs.uploaded_blob("item/large", head) as stored:
        pass
    gone = factories.BlobFactory(size=10**9, content_hash=None)
    output = StringIO()

    call_command("compute_content_hashes", stdout=output)

    stored.refresh_from_db()
    gone.refresh_from_db()
    assert stored.content_hash == _reference(content, small_blocks)
    assert gone.content_hash is None
    assert "1 content hashes computed, 1 blobs missing" in output.getvalue()


def test_commands_compute_content_hashes_limit():
    """The command should stop after the given number of blobs."""
    for _ in range(3):
        factories.BlobFactory(size=10**9, content_hash=None)
    output = StringIO()

    call_command("compute_content_hashes", "--limit", "2", stdout=output)

    assert "0 content hashes computed, 2 blobs missing" in output.getvalue()


def test_services_blobs_hash_stream():
    """Hash a readable stream as the storage gives it."""
    content = b"x" * 3000
    assert blobs.hash_stream(BytesIO(content))[0] == hashlib.sha256(content).hexdigest()
