"""Reserve and confirm uploads to an existing file without writing to its current key."""

from functools import partial
from uuid import UUID

from django.core import signing
from django.core.files.storage import default_storage
from django.db import transaction
from django.utils.translation import gettext_lazy as _

from botocore.exceptions import ClientError
from rest_framework import exceptions, status

from core import models
from core.api import utils
from core.entitlements import get_entitlements_backend
from core.entitlements.backends.base import CanUploadReason
from core.services import blobs, multipart
from core.services.uploads import reserve_upload
from core.tasks.item import process_item_purge
from wopi.services.lock import LockService


class VersionConflict(exceptions.APIException):
    """Report a concurrent write without replacing its content."""

    status_code = status.HTTP_409_CONFLICT
    default_detail = _("The file changed during the upload. Check the latest version.")
    default_code = "version_conflict"


def _check_target(item):
    """Prevent an open editor from overwriting the uploaded version."""
    if LockService(item).is_locked():
        raise exceptions.ValidationError(
            {"item": _("An editor has the item open.")}, code="item_locked"
        )
    if not utils.is_extension_allowed(item.filename):
        raise exceptions.ValidationError(
            {"item": _("This file extension is not allowed.")}, code="file_type_not_allowed"
        )


def _salt(item_id, user):
    """Bind confirmation and cancellation to both the target and the uploader."""
    # The cancellation URL can contain the compact form of the file UUID.
    if isinstance(item_id, str):
        item_id = UUID(item_id)
    return f"drive.version-upload:{item_id}:{user.pk}"


# pylint: disable-next=too-many-arguments
def reserve(item, user, size, upload_hash, *, base_version=None, part_size=None):  # noqa: PLR0913
    """
    Reserve space for the creator without granting access to the temporary item. A base
    version must be the current one. A part size asks for a multipart upload.
    """
    _check_target(item)
    current = item.versions.first()
    if current is None or current.blob_id != item.blob_id:
        raise VersionConflict()
    if base_version is not None and current.rank != base_version:
        raise VersionConflict()
    if part_size is not None:
        multipart.check_size(size)

    # A private root without accesses uses the existing quota and stale upload cleanup.
    creator_limit = _("The file creator has reached their storage limit.")
    with reserve_upload(
        item.creator,
        get_entitlements_backend(),
        denial_messages={
            CanUploadReason.NO_ORGANIZATION: _("The file creator has no organization."),
            CanUploadReason.NOT_ACTIVATED: _(
                "Uploads are not enabled for the file creator's organization."
            ),
            CanUploadReason.USER_QUOTA_EXCEEDED: creator_limit,
            CanUploadReason.USER_OVERRIDE_QUOTA_EXCEEDED: creator_limit,
            CanUploadReason.ORGANIZATION_QUOTA_EXCEEDED: _(
                "The file creator's organization has reached its storage limit."
            ),
        },
    ):
        pending = models.Item.objects.create(
            creator=item.creator,
            type=models.ItemTypeChoices.FILE,
            link_reach=models.LinkReachChoices.RESTRICTED,
            title=item.filename,
            filename=item.filename,
            size=size,
            quota_excluded=item.quota_excluded,
            upload_hash=upload_hash,
            source=models.ItemSourceChoices.UPLOAD,
        )
        if part_size is None:
            upload = {"policy": utils.generate_upload_policy(pending)}
        else:
            upload = {"upload": multipart.start(pending)}

    token = signing.dumps([str(pending.pk), str(current.pk)], salt=_salt(item.pk, user))
    return {**upload, "upload_token": token}


def _reservation(item_id, user, token):
    """Exclude completed, expired and reused upload identifiers."""
    try:
        pk, version_id = signing.loads(token, salt=_salt(item_id, user))
    except (signing.BadSignature, ValueError) as error:
        raise exceptions.ValidationError(
            {"upload_token": _("Invalid upload token.")}, code="invalid_upload"
        ) from error

    return models.Item.objects.filter(
        pk=pk,
        blob__isnull=True,
        upload_state=models.ItemUploadStateChoices.PENDING,
        ancestors_deleted_at__isnull=True,
        hard_deleted_at__isnull=True,
    ), version_id


def pending_upload(item, user, upload_token):
    """Return the pending upload of a token, for its parts."""
    reservations, _ = _reservation(item.pk, user, upload_token)
    upload = reservations.first()
    if upload is None:
        raise exceptions.ValidationError(
            _("This upload is no longer pending."), code="invalid_upload"
        )
    return upload


def _read_upload(pending):
    """Check the stored size and detect the media type from the same object."""
    client = default_storage.connection.meta.client
    source = {"Bucket": default_storage.bucket_name, "Key": pending.file_key}
    head = client.head_object(**source, ChecksumMode="ENABLED")
    if head["ContentLength"] != pending.size:
        raise exceptions.ValidationError(
            _("The uploaded file size does not match the reserved size."), code="file_size_mismatch"
        )
    sample = b""
    if pending.size:
        response = client.get_object(**source, Range="bytes=0-2047", IfMatch=head["ETag"])
        sample = response["Body"].read()
    mimetype = utils.detect_mimetype(sample, filename=pending.filename)
    if not utils.is_mimetype_allowed(mimetype):
        raise exceptions.ValidationError(
            _("The file type is not allowed."), code="file_type_not_allowed"
        )
    return head, mimetype


def _retire(pending):
    """Release the reservation and keep its key for purge if the worker is unavailable."""
    pending.soft_delete()
    pending.hard_delete()
    transaction.on_commit(partial(process_item_purge.delay, pending.pk), robust=True)


@transaction.atomic
def _release(reservations):
    """Release a refused upload unless a concurrent confirmation already consumed it."""
    pending = reservations.select_for_update().first()
    if pending:
        # The storage keeps the parts of an unfinished multipart upload until it is aborted.
        transaction.on_commit(partial(multipart.abort, pending.file_key), robust=True)
        _retire(pending)


def cancel(item_id, user, upload_token):
    """Release only this account's reservation without disclosing whether the file exists."""
    try:
        reservations, _ = _reservation(item_id, user, upload_token)
    except exceptions.ValidationError:
        return
    _release(reservations)


def _locked_target(item, user, pending, version_id):
    """Recheck the file under its lock after locking the blob."""
    target = models.Item.objects.select_for_update().filter(pk=item.pk).first()
    if target is None or not target.get_abilities(user).get("versions_create"):
        raise exceptions.PermissionDenied()
    _check_target(target)
    current = target.versions.first()
    if (
        current is None
        or str(current.pk) != version_id
        or target.filename != pending.filename
        or target.creator_id != pending.creator_id
        or target.quota_excluded != pending.quota_excluded
    ):
        raise VersionConflict()
    return target, current


def _attach(target, user, current, blob, mimetype):
    """Keep the current version when the verified bytes have not changed."""
    if blob.upload_state == models.ItemUploadStateChoices.SUSPICIOUS:
        raise exceptions.ValidationError(
            _("The content of the version is suspicious."), code="version_suspicious"
        )

    if target.blob_id == blob.pk:
        return current, False

    version = models.ItemVersion.add(target, blob, user, mimetype=mimetype)
    # A direct upload requires a verdict even if the previous version was ready.
    target.upload_state = models.ItemUploadStateChoices.ANALYZING
    blobs.attach(target, blob, size=blob.size, mimetype=mimetype)
    return version, True


def confirm(item, user, upload_token, parts=None):
    """
    Consume the reservation and report whether the upload created a version. A multipart
    upload gives its parts: the storage completes it first.
    """
    reservations, version_id = _reservation(item.pk, user, upload_token)
    try:
        pending = reservations.get()
        if parts:
            multipart.complete(pending, parts)
        head, mimetype = _read_upload(pending)
        with blobs.uploaded_blob(
            pending.file_key, head, pending.upload_hash, multipart=bool(parts)
        ) as blob:
            pending = reservations.select_for_update().get()
            target, current = _locked_target(item, user, pending, version_id)
            version, created = _attach(target, user, current, blob, mimetype)
            _retire(pending)
            return version, created
    except models.Item.DoesNotExist as error:
        raise exceptions.ValidationError(
            _("This upload is no longer pending."), code="invalid_upload"
        ) from error
    except ClientError as error:
        if error.response["Error"]["Code"] in ("404", "NoSuchKey", "PreconditionFailed"):
            raise exceptions.ValidationError(
                _("The uploaded object is missing or changed."), code="upload_unavailable"
            ) from error
        raise
    except (
        blobs.ContentMismatch,
        exceptions.ValidationError,
        exceptions.PermissionDenied,
        VersionConflict,
    ) as error:
        _release(reservations)
        if isinstance(error, blobs.ContentMismatch):
            raise exceptions.ValidationError(
                _("The file content does not match its hash."), code="file_hash_mismatch"
            ) from error
        raise
