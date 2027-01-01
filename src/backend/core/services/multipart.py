"""
Multipart uploads of a new file or version, in parts of one block of the content hash.

The storage checks the SHA-256 of each part, signed in its URL with its size. All parts but the
last have the block size, so the checksum of the completed object, the SHA-256 of the part
digests, is the content hash: Drive gets it without reading a byte.
"""

import base64
import binascii
import math
from datetime import timedelta

from django.conf import settings
from django.core.files.storage import default_storage
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from botocore.exceptions import ClientError
from rest_framework import exceptions

from core.api import utils
from core.services import blobs

PART_SIZE = blobs.CONTENT_BLOCK_SIZE
# The storage accepts at most this number of parts in an upload.
MAX_PARTS = 10_000
# Age after which clean_pending_items deletes a pending file and aborts its upload.
PENDING_UPLOAD_HOURS = 48


def part_count(size):
    """Return the number of parts of a content of this size."""
    return max(1, math.ceil(size / PART_SIZE))


def check_size(size):
    """Refuse a multipart upload for a content of one part, or of more parts than allowed."""
    if size is None or size <= PART_SIZE or part_count(size) > MAX_PARTS:
        raise exceptions.ValidationError(
            {
                "part_size": _(
                    "A multipart upload is for a file of more than one part and at most "
                    "%(max)s parts."
                )
                % {"max": MAX_PARTS}
            },
            code="part_size_invalid",
        )


def _part_size(item, number):
    """Return the size of a part: the block size, except for the last part."""
    count = part_count(item.size)
    return PART_SIZE if number < count else item.size - (count - 1) * PART_SIZE


def _s3():
    """Return the S3 client of the storage."""
    return default_storage.connection.meta.client


def _upload_ids(key):
    """Return the identifiers of the multipart uploads of a key, the oldest first."""
    uploads = _s3().list_multipart_uploads(Bucket=default_storage.bucket_name, Prefix=key)
    return [
        upload["UploadId"]
        for upload in sorted(uploads.get("Uploads", []), key=lambda upload: upload["Initiated"])
        if upload["Key"] == key
    ]


def _upload_id(item):
    """Return the identifier of the multipart upload of an item, or refuse the request."""
    upload_ids = _upload_ids(item.file_key)
    if not upload_ids:
        raise exceptions.ValidationError(
            {"parts": _("This file has no multipart upload in progress.")},
            code="upload_not_multipart",
        )
    return upload_ids[-1]


def start(item):
    """Start the multipart upload of a pending file and describe it for the client."""
    _s3().create_multipart_upload(
        Bucket=default_storage.bucket_name,
        Key=item.file_key,
        ChecksumAlgorithm="SHA256",
        **(
            {"ACL": settings.AWS_S3_UPLOAD_ACL}
            if settings.AWS_S3_UPLOAD_ACL and settings.AWS_S3_UPLOAD_ACL != "default"
            else {}
        ),
    )
    return {
        "part_size": PART_SIZE,
        "parts": part_count(item.size),
        "expires_at": item.created_at + timedelta(hours=PENDING_UPLOAD_HOURS),
    }


def _checksum(value, number):
    """Return a base64 SHA-256 as given by the client, or refuse it."""
    try:
        valid = len(base64.b64decode(value, validate=True)) == 32
    except (binascii.Error, ValueError):
        valid = False
    if not valid:
        raise exceptions.ValidationError(
            {"parts": _("Part %(number)s has no valid SHA-256.") % {"number": number}},
            code="part_invalid",
        )
    return value


def sign(item, parts):
    """Sign an upload URL for each part, bound to its number, size and SHA-256."""
    upload_id = _upload_id(item)
    count = part_count(item.size)
    client = utils.upload_signing_client()
    expires_at = timezone.now() + timedelta(seconds=settings.AWS_S3_UPLOAD_POLICY_EXPIRATION)
    signed = []
    for part in parts:
        number, size = part["number"], part["size"]
        if not 1 <= number <= count or size != _part_size(item, number):
            raise exceptions.ValidationError(
                {
                    "parts": _("Part %(number)s must have %(size)s bytes.")
                    % {"number": number, "size": _part_size(item, min(max(number, 1), count))}
                },
                code="part_invalid",
            )
        checksum = _checksum(part["sha256"], number)
        url = client.generate_presigned_url(
            ClientMethod="upload_part",
            Params={
                "Bucket": default_storage.bucket_name,
                "Key": item.file_key,
                "UploadId": upload_id,
                "PartNumber": number,
                "ContentLength": size,
                "ChecksumSHA256": checksum,
            },
            ExpiresIn=settings.AWS_S3_UPLOAD_POLICY_EXPIRATION,
        )
        utils.check_signed_content_length(url)
        signed.append(
            {
                "number": number,
                "url": url,
                "headers": {"Content-Length": str(size), "x-amz-checksum-sha256": checksum},
                "expires_at": expires_at,
            }
        )
    return signed


def received(item):
    """Return the parts that the storage holds, to resume an upload after a cut."""
    upload_id = _upload_id(item)
    parts, marker = [], 0
    while True:
        page = _s3().list_parts(
            Bucket=default_storage.bucket_name,
            Key=item.file_key,
            UploadId=upload_id,
            PartNumberMarker=marker,
        )
        parts += [
            {"number": part["PartNumber"], "etag": part["ETag"], "size": part["Size"]}
            for part in page.get("Parts", [])
        ]
        if not page.get("IsTruncated"):
            return parts
        marker = page["NextPartNumberMarker"]


def complete(item, parts):
    """Complete the upload of an item from every one of its parts, in order."""
    numbers = [part["number"] for part in parts]
    if numbers != list(range(1, part_count(item.size) + 1)):
        raise exceptions.ValidationError(
            {"parts": _("Give every part of the upload, in order.")}, code="parts_incomplete"
        )
    upload_id = _upload_id(item)
    try:
        _s3().complete_multipart_upload(
            Bucket=default_storage.bucket_name,
            Key=item.file_key,
            UploadId=upload_id,
            MultipartUpload={
                "Parts": [
                    {
                        "PartNumber": part["number"],
                        "ETag": part["etag"],
                        "ChecksumSHA256": _checksum(part["sha256"], part["number"]),
                    }
                    for part in parts
                ]
            },
        )
    except ClientError as error:
        if error.response["Error"]["Code"] not in {
            "InvalidPart",
            "InvalidPartOrder",
            "BadDigest",
            "InvalidRequest",
            "EntityTooSmall",
        }:
            raise
        raise exceptions.ValidationError(
            {"parts": _("The storage refused the parts of the upload.")}, code="parts_invalid"
        ) from error


def abort(key):
    """Abort every multipart upload of a key, so that the storage frees its parts."""
    for upload_id in _upload_ids(key):
        try:
            _s3().abort_multipart_upload(
                Bucket=default_storage.bucket_name, Key=key, UploadId=upload_id
            )
        except ClientError as error:
            if error.response["Error"]["Code"] != "NoSuchUpload":
                raise
