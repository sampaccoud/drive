"""Store contents as blobs and attach them to items."""

import base64
import hashlib
import hmac
import logging
import secrets
import uuid
from contextlib import contextmanager

from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from botocore.exceptions import ClientError
from lasuite.malware_detection import malware_detection
from lasuite.malware_detection.enums import ReportStatus
from lasuite.malware_detection.models import MalwareDetection, MalwareDetectionStatus

from core import models
from wopi.services.lock import LockService

logger = logging.getLogger(__name__)

# A smaller file gets no challenge: its upload costs no more than the challenge.
UPLOAD_CHALLENGE_MIN_SIZE = 1024 * 1024
UPLOAD_CHALLENGE_RANGE_SIZE = 64 * 1024
# Seconds that a client has to answer.
UPLOAD_CHALLENGE_TTL = 300


class ContentMismatch(Exception):
    """An object does not have the announced content, or it changed during its move to a blob."""


class ItemLocked(Exception):
    """The WOPI lock or the current file size prevents the write."""

    def __init__(self, current_lock=""):
        super().__init__()
        self.current_lock = current_lock


class SuspiciousContent(Exception):
    """The content of a version has a suspicious verdict."""


class VersionNotReady(Exception):
    """The scanner has no verdict for this version."""


class ScanCooldown(Exception):
    """Wait before requesting another scan after an inconclusive result."""

    def __init__(self, wait):
        super().__init__()
        self.wait = wait


# The content hash is the SHA-256 of the SHA-256 digests of the blocks of this size.
CONTENT_BLOCK_SIZE = 16 * 1024 * 1024
# Seconds before a client can ask again for the content hash of a blob that has none.
CONTENT_HASH_REQUEST_TTL = 3600
_READ_CHUNK_SIZE = 1024 * 1024


def content_hash_of_digest(sha256):
    """Return the content hash of a content of one block, from its plain SHA-256."""
    return hashlib.sha256(bytes.fromhex(sha256)).hexdigest()


class ContentHasher:
    """Compute the plain SHA-256 and the content hash of a content read in chunks."""

    def __init__(self):
        self._plain = hashlib.sha256()
        self._digests = hashlib.sha256()
        self._block = hashlib.sha256()
        self._block_size = 0
        self._blocks = 0

    def update(self, data):
        """Add the next bytes of the content."""
        self._plain.update(data)
        view = memoryview(data)
        while view:
            taken = min(len(view), CONTENT_BLOCK_SIZE - self._block_size)
            self._block.update(view[:taken])
            self._block_size += taken
            view = view[taken:]
            if self._block_size == CONTENT_BLOCK_SIZE:
                self._digests.update(self._block.digest())
                self._blocks += 1
                self._block = hashlib.sha256()
                self._block_size = 0

    def hexdigests(self):
        """Return the plain SHA-256 and the content hash of the bytes added so far."""
        digests = self._digests.copy()
        # The last block is shorter. An empty content has one empty block.
        if self._block_size or not self._blocks:
            digests.update(self._block.digest())
        return self._plain.hexdigest(), digests.hexdigest()


def hash_stream(body):
    """Return the plain SHA-256 and the content hash of a readable body."""
    hasher = ContentHasher()
    while chunk := body.read(_READ_CHUNK_SIZE):
        hasher.update(chunk)
    return hasher.hexdigests()


@contextmanager
def _locked_blob(size, *, sha256=None, content_hash=None):
    """
    Give the blob of a content, locked until the end of the block. A known content hash
    finds the blob whatever its key; a plain SHA-256 finds a blob created before the content
    hash. A new blob is stored under its plain SHA-256, or its content hash when the upload
    gives no plain SHA-256 (multipart).
    """

    def find():
        """Return the existing row of the content, or None."""
        if content_hash:
            blob = models.Blob.objects.filter(content_hash=content_hash).order_by("created_at")
            if blob := blob.first():
                return blob
        if sha256:
            return models.Blob.objects.filter(hash=sha256).first()
        return None

    def get_or_create_row():
        """Return the row of the content, without a mark of the garbage collector."""
        existing = find()
        defaults = {"unreferenced_at": None}
        if content_hash and (existing is None or existing.content_hash is None):
            defaults["content_hash"] = content_hash
        return models.Blob.objects.update_or_create(
            hash=existing.hash if existing else sha256 or content_hash,
            defaults=defaults,
            create_defaults={"size": size, "content_hash": content_hash},
        )[0]

    # The row comes first: if a later step fails, the garbage collector finds the blob.
    try:
        blob = get_or_create_row()
    except ValidationError:
        # Another request created the row after the lookup: the validation of the model
        # refuses a second row, and the database has no part in it. The row exists now.
        blob = get_or_create_row()

    with transaction.atomic():
        # The garbage collector cannot delete the blob during this lock.
        # With a grace period of 0, it can delete the row before this lock: the caller fails.
        # Other requests can reference the blob: two files can exchange their contents.
        yield models.Blob.objects.select_for_update(no_key=True).get(pk=blob.pk)


@contextmanager
def stored_blob(content):
    """Give the blob of a content, locked until the end of the block."""
    hasher = ContentHasher()
    hasher.update(content)
    sha256, content_hash = hasher.hexdigests()
    with _locked_blob(len(content), sha256=sha256, content_hash=content_hash) as blob:
        if not default_storage.exists(blob.file_key):
            default_storage.save(blob.file_key, ContentFile(content))
        yield blob


def _object_hashes(s3_client, source, head, *, multipart=False):
    """
    Return the plain SHA-256 and the content hash of an object. The checksum that the storage
    verified gives them without a read, except the content hash of a content of more than one
    block: it stays None until a task reads the blob. The checksum of a multipart upload of
    block-sized parts is the content hash, and the plain SHA-256 stays unknown.
    """
    checksum = head.get("ChecksumSHA256", "")
    if multipart:
        if "-" not in checksum:
            raise ContentMismatch()
        return None, base64.b64decode(checksum.split("-")[0]).hex()
    # The checksum of a multipart upload is not the hash of the content.
    if checksum and "-" not in checksum:
        sha256 = base64.b64decode(checksum).hex()
        if head["ContentLength"] > CONTENT_BLOCK_SIZE:
            return sha256, None
        return sha256, content_hash_of_digest(sha256)

    return hash_stream(s3_client.get_object(**source, IfMatch=head["ETag"])["Body"])


@contextmanager
def uploaded_blob(key, head, announced_hash=None, *, version_id=None, multipart=False):
    """
    Give the blob of an object of the storage, locked until the end of the block. The announced
    hash is the plain SHA-256 of a single upload, or the content hash of a multipart one.
    """
    s3_client = default_storage.connection.meta.client
    source = {"Bucket": default_storage.bucket_name, "Key": key}
    if version_id:
        source["VersionId"] = version_id
    try:
        sha256, content_hash = _object_hashes(s3_client, source, head, multipart=multipart)
        if announced_hash and (content_hash if multipart else sha256) != announced_hash:
            raise ContentMismatch()

        with _locked_blob(head["ContentLength"], sha256=sha256, content_hash=content_hash) as blob:
            if not default_storage.exists(blob.file_key):
                s3_client.copy_object(
                    Bucket=default_storage.bucket_name,
                    Key=blob.file_key,
                    CopySource=source,
                    CopySourceIfMatch=head["ETag"],
                )
            yield blob
    except ClientError as error:
        # The object changed after the head that gave its hash and its ETag.
        if error.response["Error"]["Code"] != "PreconditionFailed":
            raise
        raise ContentMismatch() from error


def compute_content_hash(blob_id):
    """Read a blob that has no content hash and record it. Return it, or None if gone."""
    blob = models.Blob.objects.filter(pk=blob_id).first()
    if blob is None or blob.content_hash:
        return blob and blob.content_hash
    try:
        body = default_storage.connection.meta.client.get_object(
            Bucket=default_storage.bucket_name, Key=blob.file_key
        )["Body"]
    except ClientError as error:
        if error.response["Error"]["Code"] not in {"NoSuchKey", "NotFound", "404"}:
            raise
        # The garbage collector deleted the blob.
        return None
    _, content_hash = hash_stream(body)
    models.Blob.objects.filter(pk=blob_id, content_hash__isnull=True).update(
        content_hash=content_hash
    )
    return content_hash


def request_content_hash(blob_id):
    """Start the task that computes the content hash of a blob, at most once an hour."""
    # pylint: disable-next=import-outside-toplevel,cyclic-import
    from core.tasks.item import compute_blob_content_hash  # noqa: PLC0415

    if cache.add(f"content-hash-request:{blob_id}", True, CONTENT_HASH_REQUEST_TTL):
        transaction.on_commit(lambda: compute_blob_content_hash.delay(str(blob_id)))


def _upload_challenge_key(item):
    """Return the cache key of the upload challenge of an item."""
    return f"upload-challenge:{item.pk}"


def create_upload_challenge(item):
    """Return the range of its content that a client must prove it has, or None."""
    if (
        not settings.BLOB_UPLOAD_CHALLENGE_ENABLED
        or not item.upload_hash
        or (item.size or 0) < UPLOAD_CHALLENGE_MIN_SIZE
    ):
        return None

    # A known content and an unknown one get a challenge: it must not tell which one it is.
    challenge = {
        "offset": secrets.randbelow(item.size - UPLOAD_CHALLENGE_RANGE_SIZE + 1),
        "length": UPLOAD_CHALLENGE_RANGE_SIZE,
    }
    cache.set(_upload_challenge_key(item), challenge, UPLOAD_CHALLENGE_TTL)
    return challenge


def read_challenge_range(blob, offset, length):
    """Read a range for the proof or the MIME check while the collector can still run."""
    try:
        return default_storage.connection.meta.client.get_object(
            Bucket=default_storage.bucket_name,
            Key=blob.file_key,
            Range=f"bytes={offset}-{offset + length - 1}",
        )["Body"].read()
    except ClientError as error:
        if error.response["Error"]["Code"] not in {"NoSuchKey", "NotFound", "404"}:
            raise
        raise ContentMismatch() from error


def prove_possession(item, digest):
    """Return the ready blob of the hash of an item if the digest answers its challenge."""
    key = _upload_challenge_key(item)
    challenge = cache.get(key)
    # Two requests can read the challenge. Only one can delete it.
    if challenge is None or not cache.delete(key):
        raise ContentMismatch()
    # The announced hash is the plain SHA-256 of a single upload or the content hash of a
    # multipart one. A content of one block may be stored under its content hash.
    known = Q(hash=item.upload_hash) | Q(content_hash=item.upload_hash)
    if item.size <= CONTENT_BLOCK_SIZE:
        known |= Q(content_hash=content_hash_of_digest(item.upload_hash))
    blob = models.Blob.objects.filter(
        known,
        size=item.size,
        upload_state=models.ItemUploadStateChoices.READY,
    ).first()
    if blob is None:
        raise ContentMismatch()

    content_range = read_challenge_range(blob, challenge["offset"], challenge["length"])
    if not hmac.compare_digest(hashlib.sha256(content_range).hexdigest(), digest):
        raise ContentMismatch()

    return blob


def _start_analysis(blob):
    """Start an analysis of a locked blob. The blob keeps the state that it has."""
    # The identifier tells the result of this analysis from the result of a former one.
    blob.analysis_id = uuid.uuid4()
    blob.analysis_started_at = timezone.now()
    blob.analysis_attempts += 1
    blob.save(
        update_fields=["analysis_id", "analysis_started_at", "analysis_attempts", "upload_state"]
    )
    blob_id, key, analysis_id = blob.pk, blob.file_key, str(blob.analysis_id)

    def submit():
        # A manual verdict can cancel the request before the transaction commits.
        if models.Blob.objects.filter(pk=blob_id, analysis_id=analysis_id).exists():
            malware_detection.analyse_file(key, analysis_id=analysis_id)

    # The retry command can publish a lost scan. The attachment is already committed.
    transaction.on_commit(submit, robust=True)


def analyse(blob):
    """Start the analysis of a locked blob that has no result."""
    if blob.upload_state is not None:
        return

    blob.upload_state = models.ItemUploadStateChoices.ANALYZING
    _start_analysis(blob)


# The upload states of a blob that are the verdict of an analysis or of an administrator.
VERDICTS = (
    models.ItemUploadStateChoices.READY,
    models.ItemUploadStateChoices.SUSPICIOUS,
    models.ItemUploadStateChoices.FILE_TOO_LARGE_TO_ANALYZE,
)
USABLE_STATES = (
    models.ItemUploadStateChoices.READY,
    models.ItemUploadStateChoices.FILE_TOO_LARGE_TO_ANALYZE,
)


@contextmanager
def locked(queryset):
    """Give the first blob of a queryset, locked until the end of the block, or None."""
    with transaction.atomic():
        yield queryset.select_for_update(no_key=True).first()


@contextmanager
def ready_blob(blob):
    """Lock the original blob and check its verdict again after the proof."""
    with locked(models.Blob.objects.filter(pk=blob.pk)) as locked_blob:
        if locked_blob is None or locked_blob.upload_state != models.ItemUploadStateChoices.READY:
            raise ContentMismatch()
        if locked_blob.unreferenced_at is not None:
            locked_blob.unreferenced_at = None
            locked_blob.save(update_fields=["unreferenced_at"])
        yield locked_blob


def reanalyse(blob):
    """Start a new analysis of a locked blob. Return False if it has one in progress."""
    # The identifier reserves the analysis until the library creates its record after commit.
    if blob.analysis_id is not None:
        return False

    # The library keeps one analysis for a path: a second one would lose its identifier.
    if MalwareDetection.objects.filter(
        path=blob.file_key,
        status__in=[MalwareDetectionStatus.PENDING, MalwareDetectionStatus.PROCESSING],
    ).exists():
        return False

    blob.analysis_attempts = 0
    if blob.upload_state in VERDICTS:
        # The blob keeps its verdict until the result of the new analysis.
        _start_analysis(blob)
    else:
        blob.upload_state = None
        analyse(blob)
    return True


def analyse_version(version):
    """Request a scan of a version and return whether the verdict is pending."""
    with locked(models.Blob.objects.filter(pk=version.blob_id)) as blob:
        if (
            blob is None
            or not models.ItemVersion.objects.filter(
                pk=version.pk, item_id=version.item_id, blob=blob
            ).exists()
        ):
            raise models.ItemVersion.DoesNotExist
        if blob.upload_state in VERDICTS:
            return False
        if blob.analysis_id is None:
            if blob.analysis_started_at:
                wait = 60 - (timezone.now() - blob.analysis_started_at).total_seconds()
                if wait > 0:
                    raise ScanCooldown(wait)
            reanalyse(blob)
        return True


def _take_verdict(item, blob):
    """Give the verdict of a blob and its diagnostic to an item. Return False without one."""
    if blob.upload_state not in VERDICTS:
        return False

    item.upload_state = blob.upload_state
    item.malware_detection_info = blob.malware_detection_info
    return True


def set_verdict(blob, state, info=None):
    """Save a verdict on a locked blob and on all its files, and end its analysis."""
    blob.upload_state = state
    blob.malware_detection_info = info or {}
    # The result of an analysis that started before this verdict must not replace it.
    blob.analysis_id = None
    blob.analysis_attempts = 0
    blob.save(
        update_fields=["upload_state", "malware_detection_info", "analysis_id", "analysis_attempts"]
    )
    # The lock leaves out a file that another request moves to another blob.
    # Each file is saved, not updated in bulk: the search indexer listens to the save.
    for item in blob.items.select_for_update():
        _take_verdict(item, blob)
        item.save(update_fields=["upload_state", "malware_detection_info"])


def save_analysis_result(blob, status, error_info):
    """Save the result of the analysis that a locked blob expects."""
    error_info = error_info or {}
    # The diagnostic names the result: an analysis without a result is not an unsafe content.
    info = {**error_info, "file_hash": blob.hash, "status": status}
    if status == ReportStatus.SAFE:
        set_verdict(blob, models.ItemUploadStateChoices.READY)
    elif status in (ReportStatus.UNSAFE, ReportStatus.PARTIAL):
        # A content that could not be fully scanned blocks its files as an unsafe one.
        set_verdict(blob, models.ItemUploadStateChoices.SUSPICIOUS, info)
    elif blob.upload_state in VERDICTS:
        # The analysis gave no result: the blob keeps the verdict that it has.
        blob.analysis_id = None
        blob.save(update_fields=["analysis_id"])
    else:
        # A content too large for the analysis has this verdict. Another analysis without a
        # result gives no verdict: a later analysis can give one.
        too_large = error_info.get("error_code") == 413
        blob.upload_state = (
            models.ItemUploadStateChoices.FILE_TOO_LARGE_TO_ANALYZE if too_large else None
        )
        blob.analysis_id = None
        blob.save(update_fields=["upload_state", "analysis_id"])
        # The file that an editor keeps usable stays open to the other users.
        files = blob.items.select_for_update()
        waiting_files = files.filter(upload_state=models.ItemUploadStateChoices.ANALYZING)
        # A file that a former analysis without a result blocked waits for a verdict too.
        files_without_result = files.filter(
            upload_state=models.ItemUploadStateChoices.SUSPICIOUS,
            malware_detection_info__status=ReportStatus.UNKNOWN,
        )
        for item in (*waiting_files, *files_without_result):
            item.upload_state = blob.upload_state or models.ItemUploadStateChoices.SUSPICIOUS
            item.malware_detection_info = {} if too_large else info
            item.save(update_fields=["upload_state", "malware_detection_info"])


def retry_analysis(blob, max_attempts):
    """Start again the analysis of a locked blob that got no result. Return True if it starts."""
    has_verdict = blob.upload_state in VERDICTS
    if has_verdict and blob.analysis_id is None:
        return False
    if blob.analysis_id is not None:
        # The result of the last analysis did not come. A blob keeps the verdict that it has.
        save_analysis_result(blob, ReportStatus.UNKNOWN, {"error": "The analysis gave no result."})
    if blob.analysis_attempts >= max_attempts:
        return False

    if has_verdict:
        _start_analysis(blob)
    else:
        analyse(blob)
    return True


def attach(item, blob, *, keep_timestamp=False, **values):
    """Attach a locked item to a locked blob and update the item's upload state."""
    for field, value in values.items():
        setattr(item, field, value)
    if not item.versions.exists():
        # The first content of a file is its first version, with the name, the type and
        # the creator that the file has now. A later rename or transfer does not change it.
        models.ItemVersion.add(item, blob, item.creator)
    item.blob = blob
    if (
        item.upload_state == models.ItemUploadStateChoices.READY
        and blob.upload_state == models.ItemUploadStateChoices.FILE_TOO_LARGE_TO_ANALYZE
    ):
        # Keep the file open to its editors, as for a 413 after a WOPI save.
        item.malware_detection_info = {}
    elif not _take_verdict(item, blob):
        # The item waits for the result of the analysis.
        analyse(blob)
        item.malware_detection_info = {}
        # An editor keeps its file usable during the analysis of the content that it saved.
        if item.upload_state not in USABLE_STATES:
            item.upload_state = models.ItemUploadStateChoices.ANALYZING
    fields = ["blob", "upload_state", "malware_detection_info", *values]
    if not keep_timestamp:
        fields.append("updated_at")
    item.save(update_fields=fields)


def attach_generated_content(item, content, *, from_template=False, **values):
    """Attach generated content and trust only built-in templates without a scan."""
    with stored_blob(content) as blob:
        # Two executions of a task can give a content to the same item: the first one wins.
        # The second one stops without an error: an error would delete the item.
        item.refresh_from_db(from_queryset=models.Item.objects.select_for_update())
        if item.blob_id is not None:
            return

        if from_template and blob.upload_state is None:
            set_verdict(blob, models.ItemUploadStateChoices.READY)
        attach(item, blob, size=len(content), **values)


def write_item_content(item, content, author=None, *, wopi_lock=None):
    """Attach an item to the blob of a new content and keep its versions."""
    with stored_blob(content) as blob:
        item.refresh_from_db(from_queryset=models.Item.objects.select_for_update())
        if wopi_lock is not None:
            # The editor can lose its lock while the request reads or stores the body.
            current_lock = LockService(item).get_lock(default="")
            if current_lock != wopi_lock or (not wopi_lock and item.size):
                raise ItemLocked(current_lock)

        if not item.versions.exists():
            # Each file gets its first version with its first content. This one did not:
            # without this version, the garbage collector can delete its content.
            logger.warning("Item %s had no version for its content", item.pk)
            models.ItemVersion.add(item, item.blob, item.creator)
        if item.blob_id == blob.pk:
            return

        models.ItemVersion.add(item, blob, author)

        attach(item, blob, size=len(content))


def restore_version(item, version, author):
    """Attach an item to the blob of one of its versions again, as a new version."""
    # The blob comes first, then the item: the result of an analysis locks them in this order.
    with locked(models.Blob.objects.filter(pk=version.blob_id)) as blob:
        item.refresh_from_db(from_queryset=models.Item.objects.select_for_update())
        # A delete can win the item lock after the API looked up the version.
        version = item.versions.get(pk=version.pk, blob=blob)
        if item.ancestors_deleted_at or item.hard_deleted_at:
            raise models.ItemVersion.DoesNotExist
        if LockService(item).is_locked():
            raise ItemLocked()
        if item.blob_id == blob.pk:
            return None
        if blob.upload_state == models.ItemUploadStateChoices.SUSPICIOUS:
            raise SuspiciousContent()
        if blob.upload_state not in USABLE_STATES:
            raise VersionNotReady()

        # The item keeps its name. The mimetype follows the content.
        restored = models.ItemVersion.add(
            item, blob, author, mimetype=version.mimetype, restored_from=version
        )
        attach(item, blob, size=blob.size, mimetype=version.mimetype)
        return restored
