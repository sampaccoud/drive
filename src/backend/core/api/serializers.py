"""Client serializers for the drive core app."""

# pylint: disable=no-name-in-module,too-many-lines

from __future__ import annotations

import json
import logging
from datetime import timedelta
from urllib.parse import quote

from django.conf import settings
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from drf_spectacular.utils import extend_schema_field
from lasuite.drf.models.choices import LinkReachChoices
from rest_framework import serializers

from core import enums, models
from core.api import utils
from core.api.fields import SchemaField
from core.services import blobs, sync_forbidden
from core.storage import get_storage_compute_backend
from wopi import utils as wopi_utils
from wopi.services.lock import LockService

logger = logging.getLogger(__name__)


def save_item_fields(item, values, *other_fields):
    """Set values on an item and save these fields only."""
    # A save of all the fields puts back the content that the item had when the request
    # read it, if an editor or a restoration changed this content in the meantime.
    for field, value in values.items():
        setattr(item, field, value)
    item.save(update_fields=[*values, *other_fields, "updated_at"])
    return item


class UserSerializer(serializers.ModelSerializer):
    """Serialize users."""

    last_release_note_seen = serializers.RegexField(
        r"^[0-9]+\.[0-9]+\.[0-9]+$",
        max_length=85,
        required=False,
        allow_null=True,
        allow_blank=False,
    )

    column_preferences = SchemaField(
        models.ColumnPreferences,
        required=False,
        allow_null=True,
    )

    class Meta:
        model = models.User
        fields = [
            "id",
            "email",
            "full_name",
            "short_name",
            "language",
            "last_release_note_seen",
            "column_preferences",
        ]
        read_only_fields = ["id", "email", "full_name", "short_name"]


class UserLightSerializer(UserSerializer):
    """Serialize users with limited fields."""

    class Meta:
        model = models.User
        fields = ["id", "full_name", "short_name"]
        read_only_fields = ["id", "full_name", "short_name"]


# pylint: disable=abstract-method
class UserUsageMetricSerializer(serializers.BaseSerializer):
    """Serialize usage metrics for a single user."""

    def to_representation(self, instance):
        """Return the usage metric."""
        storage_compute_backend = get_storage_compute_backend()
        output = {
            "account": {
                "type": "user",
                "id": instance.sub,
                "email": instance.email,
            },
            "metrics": {
                "storage_used": storage_compute_backend.compute_storage_used(
                    models.User.objects.filter(pk=instance.pk)
                ),
            },
        }
        for claim in settings.METRICS_USER_CLAIMS_EXPOSED:
            output[claim] = instance.claims.get(claim)
        return output


# pylint: disable=abstract-method
class OrganizationUsageMetricSerializer(serializers.BaseSerializer):
    """Serialize aggregated usage metrics for an organization."""

    def to_representation(self, instance):
        """Return the organization usage metric."""
        storage_compute_backend = get_storage_compute_backend()
        return {
            "account": {"type": "organization"},
            instance["account_id_key"]: instance["account_id_value"],
            "metrics": {
                "storage_used": storage_compute_backend.compute_storage_used(instance["users"])
            },
        }


class ItemLightSerializer(serializers.ModelSerializer):
    """Minimal item serializer for nesting in item accesses."""

    class Meta:
        model = models.Item
        fields = ["id", "path", "depth"]
        read_only_fields = ["id", "path", "depth"]


class ItemAccessSerializer(serializers.ModelSerializer):
    """Serialize item accesses."""

    user_id = serializers.PrimaryKeyRelatedField(
        queryset=models.User.objects.all(),
        write_only=True,
        source="user",
        required=False,
        allow_null=True,
    )
    user = UserSerializer(read_only=True)
    team = serializers.CharField(required=False, allow_blank=True)
    abilities = serializers.SerializerMethodField(read_only=True)
    max_role = serializers.SerializerMethodField(read_only=True)
    item = ItemLightSerializer(read_only=True)
    is_explicit = serializers.SerializerMethodField(read_only=True)

    class Meta:
        model = models.ItemAccess
        resource_field_name = "item"
        fields = [
            "id",
            "user",
            "user_id",
            "team",
            "role",
            "abilities",
            "max_ancestors_role",
            "max_ancestors_role_item_id",
            "max_role",
            "item",
            "is_explicit",
        ]
        read_only_fields = [
            "id",
            "abilities",
            "max_ancestors_role",
            "max_ancestors_role_item_id",
            "max_role",
            "item",
            "is_explicit",
        ]

    def get_abilities(self, instance):
        """Return abilities of the logged-in user on the instance."""
        request = self.context.get("request")
        if request:
            return instance.get_abilities(request.user, is_explicit=self.get_is_explicit(instance))
        return {}

    def get_max_role(self, instance):
        """Return max_ancestors_role if annotated; else None."""
        return models.RoleChoices.max(
            instance.max_ancestors_role,
            instance.role,
        )

    def get_is_explicit(self, instance):
        """Return whether the item access is explicit."""
        item_id = self.context.get("resource_id")
        if not item_id:
            return False

        return str(instance.item_id) == str(item_id)

    def update(self, instance, validated_data):
        """Make "user" field is readonly but only on update."""
        validated_data.pop("user", None)
        validated_data.pop("team", None)
        return super().update(instance, validated_data)


class ItemAccessLightSerializer(ItemAccessSerializer):
    """Serialize item accesses with limited fields."""

    user = UserLightSerializer(read_only=True)

    class Meta:
        model = models.ItemAccess
        resource_field_name = "item"
        fields = [
            "id",
            "item",
            "user",
            "team",
            "role",
            "abilities",
            "max_ancestors_role",
            "max_ancestors_role_item_id",
            "max_role",
            "is_explicit",
        ]
        read_only_fields = [
            "id",
            "item",
            "user",
            "team",
            "role",
            "abilities",
            "max_ancestors_role",
            "max_ancestors_role_item_id",
            "max_role",
            "is_explicit",
        ]


# The part size of a multipart upload: the block size of the content hash, fixed.
PART_SIZE = blobs.CONTENT_BLOCK_SIZE


class PartSizeField(serializers.IntegerField):
    """Ask for a multipart upload. The only part size is the block size of the content hash."""

    def __init__(self, **kwargs):
        super().__init__(
            min_value=PART_SIZE,
            max_value=PART_SIZE,
            required=False,
            write_only=True,
            help_text=(
                "Ask for a multipart upload of a file of more than one part, in parts of "
                f"{PART_SIZE} bytes (the block size of the content hash): the upload hash is "
                "then the content hash. Without it, a single signed PUT."
            ),
            **kwargs,
        )


class MultipartUploadSerializer(serializers.Serializer):
    """Describe a multipart upload to the client."""

    part_size = serializers.IntegerField()
    parts = serializers.IntegerField()
    expires_at = serializers.DateTimeField(
        help_text="After this, the cleanup task aborts an unfinished upload."
    )


class PartToSignSerializer(serializers.Serializer):
    """A part to upload, with its size and SHA-256."""

    number = serializers.IntegerField(min_value=1, max_value=10_000)
    size = serializers.IntegerField(min_value=1)
    sha256 = serializers.CharField(help_text="Base64 SHA-256 of the part, as S3 expects it.")


class PartsToSignSerializer(serializers.Serializer):
    """Ask for the URLs of a batch of parts."""

    parts = PartToSignSerializer(many=True, min_length=1, max_length=64)


class SignedPartSerializer(serializers.Serializer):
    """The URL of a part and the headers to send with it."""

    number = serializers.IntegerField()
    url = serializers.URLField()
    headers = serializers.DictField(child=serializers.CharField())
    expires_at = serializers.DateTimeField()


class SignedPartsSerializer(serializers.Serializer):
    """The URLs of a batch of parts."""

    parts = SignedPartSerializer(many=True)


class ReceivedPartSerializer(serializers.Serializer):
    """A part that the storage holds."""

    number = serializers.IntegerField()
    etag = serializers.CharField()
    size = serializers.IntegerField()


class UploadStateSerializer(serializers.Serializer):
    """The parts of an upload that the storage holds."""

    parts_received = ReceivedPartSerializer(many=True)


class CompletedPartSerializer(serializers.Serializer):
    """A part of a multipart upload, as the storage acknowledged it."""

    number = serializers.IntegerField(min_value=1, max_value=10_000)
    etag = serializers.CharField()
    sha256 = serializers.CharField(help_text="Base64 SHA-256 of the part, as signed.")


class CompletedPartsSerializer(serializers.Serializer):
    """Every part of a multipart upload, or nothing for a single upload."""

    parts = CompletedPartSerializer(many=True, min_length=1, required=False)


class VersionUploadSerializer(serializers.Serializer):
    """Validate the size and hash of a new version."""

    size = serializers.IntegerField(min_value=0)
    upload_hash = serializers.RegexField(r"\A[0-9a-f]{64}\Z")
    base_version = serializers.IntegerField(
        min_value=0,
        required=False,
        help_text=(
            "The content version that the new content replaces. Another current version "
            "refuses the reservation with version_conflict."
        ),
    )
    part_size = PartSizeField()

    def validate_size(self, value):
        """Apply the same upload limit as for new files."""
        if value > settings.DATA_UPLOAD_MAX_MEMORY_SIZE:
            raise serializers.ValidationError(
                _("The file size is higher than the allowed max size."), code="file_size_exceeded"
            )
        return value


class VersionUploadConfirmationSerializer(serializers.Serializer):
    """Identify a pending upload on a specific version of a file."""

    upload_token = serializers.CharField()


class VersionUploadEndedSerializer(VersionUploadConfirmationSerializer, CompletedPartsSerializer):
    """Confirm a pending upload, with its parts if it is a multipart one."""


class VersionPartsToSignSerializer(VersionUploadConfirmationSerializer, PartsToSignSerializer):
    """Ask for the URLs of a batch of parts of a version upload."""


class VersionUploadPolicySerializer(VersionUploadConfirmationSerializer):
    """Return the token for confirmation and how to upload: a signed PUT URL or parts."""

    policy = serializers.URLField(required=False)
    upload = MultipartUploadSerializer(required=False)


class ItemVersionSerializer(serializers.ModelSerializer):
    """Serialize the versions of a file. The view gives the item in the context."""

    author = UserLightSerializer(read_only=True, allow_null=True)
    size = serializers.IntegerField(source="blob.size", read_only=True)
    blob_upload_state = serializers.ChoiceField(
        source="blob.upload_state",
        choices=models.ItemUploadStateChoices.choices,
        read_only=True,
        allow_null=True,
        help_text=(
            "Scan state of this version's content. The current item can remain ready "
            "while its content is under analysis or too large to scan."
        ),
    )
    is_current = serializers.SerializerMethodField()
    url = serializers.SerializerMethodField()

    class Meta:
        model = models.ItemVersion
        fields = [
            "id",
            "rank",
            "created_at",
            "filename",
            "mimetype",
            "size",
            "author",
            "is_current",
            "blob_upload_state",
            "restored_from",
            "url",
        ]
        read_only_fields = fields

    def get_is_current(self, version) -> bool:
        """Return whether the version is the most recent one of the item."""
        return version.pk == getattr(
            version, "current_version_id", self.context.get("current_version_id")
        )

    def get_url(self, version) -> str:
        """Return the media URL of the version: the blob of the version, under the item."""
        return self.context["item"].get_version_url(version)


class RestrictionTargetSerializer(serializers.ModelSerializer):
    """Serialize the restricted folder a restriction points to."""

    deleted = serializers.SerializerMethodField()
    can_access = serializers.SerializerMethodField()
    is_restricted = serializers.SerializerMethodField()
    abilities = serializers.SerializerMethodField()

    class Meta:
        model = models.Item
        fields = ["id", "title", "path", "is_restricted", "deleted", "can_access", "abilities"]
        read_only_fields = fields

    def get_abilities(self, target) -> dict:
        """Expose the destination's permissions without using the restriction's roles."""
        request = self.context.get("request")
        if not request:
            return {}
        return target.as_restriction_target().get_abilities(request.user)

    def get_deleted(self, target) -> bool:
        """Return whether the target is in the trash."""
        return target.deleted_at is not None

    def get_is_restricted(self, target) -> bool:  # pylint: disable=unused-argument
        """Return True: the target of an existing restriction is restricted by definition."""
        return True

    def get_can_access(self, target) -> bool:
        """Return whether the request user can open the target."""
        return self.get_abilities(target).get("retrieve", False)


class ItemListSerializer(serializers.ListSerializer):
    """Serialize a list of items, reading what can be read at once for all of them."""

    def to_representation(self, data):
        """Read the accesses, content versions and locks of all the items at once."""
        items = list(data.all() if hasattr(data, "all") else data)
        if "nb_accesses" in self.child.fields:
            models.Item.prefetch_nb_accesses(items)
        if "content_version" in self.child.fields:
            models.Item.prefetch_content_versions(items)
        if "is_locked" in self.child.fields:
            files = [item for item in items if item.type == models.ItemTypeChoices.FILE]
            locked = LockService.locked_ids(files)
            for item in files:
                # pylint: disable-next=protected-access
                item._is_locked = item.id in locked  # noqa: SLF001
        return super().to_representation(items)


class SyncFieldsMixin:
    """The fields a sync client reads to compare an item with its local copy."""

    def get_content_hash(self, item) -> str | None:
        """
        Return the content hash of the blob the item serves. An item only moves to another
        blob once that content is complete, so the hash always names the bytes a download
        returns. A large blob created before the content hash has none until a task reads
        it: a sync client asking for it starts that task.
        """
        if item.blob_id is None:
            return None
        if item.blob.content_hash is None and self.context.get("request_content_hashes"):
            blobs.request_content_hash(item.blob_id)
        return item.blob.content_hash

    def get_content_version(self, item) -> int | None:
        """
        Return the rank of the file's current version, read for a whole page at once by
        the list serializer. A file whose upload has not ended has none, nor has a folder.
        """
        return item.content_version

    def get_parent_id(self, item) -> str | None:
        """Read the parent from the path, whose labels are the ids of the ancestors."""
        if len(item.path) < 2:
            return None
        return str(item.path[-2])

    def get_is_locked(self, item) -> bool:
        """Only a file can be open in an online editor."""
        if item.type != models.ItemTypeChoices.FILE:
            return False
        # Read for a whole page at once by the list serializer.
        locked = getattr(item, "_is_locked", None)
        if locked is None:
            return LockService(item).is_locked()
        return locked


class ListItemSerializer(SyncFieldsMixin, serializers.ModelSerializer):
    """Serialize items with limited fields for display in lists."""

    abilities = serializers.SerializerMethodField(read_only=True)
    is_favorite = serializers.BooleanField(read_only=True)
    nb_accesses = serializers.IntegerField(read_only=True)
    user_role = serializers.SerializerMethodField()
    url = serializers.SerializerMethodField()
    url_permalink = serializers.SerializerMethodField()
    url_preview = serializers.SerializerMethodField()
    creator = UserLightSerializer(read_only=True)
    hard_delete_at = serializers.SerializerMethodField(read_only=True)
    is_wopi_supported = serializers.SerializerMethodField()
    target = RestrictionTargetSerializer(read_only=True, allow_null=True)
    has_link_password = serializers.SerializerMethodField()
    content_hash = serializers.SerializerMethodField(
        help_text=(
            "Content hash of the current content, in lowercase hexadecimal: the SHA-256 of "
            "the SHA-256 digests of its 16 MiB blocks. A sync client compares it with its "
            "local copy without downloading. Null for a folder, for content not stored as a "
            "blob, and for a large file until Drive has computed it."
        )
    )
    content_version = serializers.SerializerMethodField(
        help_text=(
            "Rank of the file's current version: every new content adds a version, so a sync "
            "client knows the content changed when this number grows."
        )
    )
    parent_id = serializers.SerializerMethodField(
        help_text="Identifier of the parent item, null at the top of a tree."
    )
    is_locked = serializers.SerializerMethodField(
        help_text="Whether an online editor holds the file open (WOPI lock)."
    )

    class Meta:
        model = models.Item
        list_serializer_class = ItemListSerializer
        fields = [
            "id",
            "abilities",
            "ancestors_link_reach",
            "ancestors_link_role",
            "computed_link_reach",
            "computed_link_role",
            "created_at",
            "creator",
            "depth",
            "is_favorite",
            "link_role",
            "link_reach",
            "is_restricted",
            "link_expires_at",
            "has_link_password",
            "nb_accesses",
            "numchild",
            "numchild_folder",
            "path",
            "target",
            "title",
            "updated_at",
            "user_role",
            "type",
            "upload_state",
            "url",
            "url_permalink",
            "url_preview",
            "filename",
            "mimetype",
            "main_workspace",
            "size",
            "content_hash",
            "content_version",
            "parent_id",
            "is_locked",
            "description",
            "deleted_at",
            "hard_delete_at",
            "is_wopi_supported",
            "quota_excluded",
            "source",
        ]
        read_only_fields = [
            "id",
            "abilities",
            "ancestors_link_reach",
            "ancestors_link_role",
            "computed_link_reach",
            "computed_link_role",
            "created_at",
            "creator",
            "depth",
            "is_favorite",
            "is_restricted",
            "link_role",
            "link_reach",
            "link_expires_at",
            "has_link_password",
            "nb_accesses",
            "path",
            "target",
            "updated_at",
            "user_role",
            "type",
            "upload_state",
            "url",
            "url_permalink",
            "url_preview",
            "mimetype",
            "main_workspace",
            "size",
            "content_hash",
            "content_version",
            "parent_id",
            "is_locked",
            "description",
            "deleted_at",
            "hard_delete_at",
            "is_wopi_supported",
            "quota_excluded",
            "source",
        ]

    def to_representation(self, instance):
        """Precompute once per instance"""
        paths_links_mapping = self.context.get("paths_links_mapping")

        if paths_links_mapping is not None:
            links = paths_links_mapping.get(str(instance.path[:-1]), [])
            instance.ancestors_link_definition = models.get_equivalent_link_definition(links)

        return super().to_representation(instance)

    def get_abilities(self, item) -> dict:
        """Return abilities of the logged-in user on the instance."""
        request = self.context.get("request")
        if not request:
            return {}

        return item.get_abilities(request.user)

    def get_user_role(self, item):
        """
        Return roles of the logged-in user for the current item,
        taking into account ancestors.
        """
        request = self.context.get("request")
        if request:
            return item.get_role(request.user)
        return None

    def get_url(self, item):
        """Return the URL of the item."""
        if (
            item.type != models.ItemTypeChoices.FILE
            or item.upload_state == models.ItemUploadStateChoices.PENDING
            or item.filename is None
        ):
            return None

        return f"{settings.MEDIA_BASE_URL}{settings.MEDIA_URL}{quote(item.public_file_key)}"

    def get_url_permalink(self, item):
        """Return a stable permalink URL for downloading the item.

        Unlike the url field, this URL does not change when the item is renamed
        since it is based on the item's UUID rather than its filename.
        """
        if (
            item.type != models.ItemTypeChoices.FILE
            or item.upload_state == models.ItemUploadStateChoices.PENDING
            or item.filename is None
        ):
            return None

        path = reverse("items-download", kwargs={"pk": item.id})

        request = self.context.get("request")
        if request:
            return request.build_absolute_uri(path)

        return path

    def get_url_preview(self, item):
        """Return the URL of the item."""
        if (
            item.type != models.ItemTypeChoices.FILE
            or item.upload_state == models.ItemUploadStateChoices.PENDING
            or item.filename is None
            or not utils.is_previewable_item(item)
        ):
            return None
        return f"{settings.MEDIA_BASE_URL}{settings.MEDIA_URL_PREVIEW}{quote(item.public_file_key)}"

    def get_hard_delete_at(self, item):
        """Return the hard delete date of the item."""
        if item.deleted_at is None:
            return None

        hard_delete_at = item.deleted_at + timedelta(days=settings.TRASHBIN_CUTOFF_DAYS)
        return hard_delete_at.isoformat()

    def get_is_wopi_supported(self, item):
        """Return whether the item is supported by WOPI protocol."""
        request = self.context.get("request")
        return wopi_utils.is_item_wopi_supported(
            item,
            request.user if request else None,
            wopi_configuration=self._get_wopi_configuration(),
        )

    def _get_wopi_configuration(self):
        """
        Fetch the WOPI configuration from the cache once for all the serialized items:
        it is large and fetching it for each item dominated the serialization time.
        """
        if "wopi_configuration" not in self.context:
            self.context["wopi_configuration"] = wopi_utils.get_wopi_configuration()
        return self.context["wopi_configuration"]

    def get_has_link_password(self, item) -> bool:
        """Return whether the item link is protected by a password."""
        return bool(item.link_password)


class ListItemLightSerializer(ListItemSerializer):
    """
    Serialize items with limited fields to avoid N+1 queries on the
    nb_accesses and compute_link_(reach|role) attributes.
    """

    class Meta:
        model = models.Item
        fields = [
            "id",
            "abilities",
            "created_at",
            "creator",
            "depth",
            "is_favorite",
            "is_restricted",
            "target",
            "link_role",
            "link_reach",
            "link_expires_at",
            "has_link_password",
            "numchild",
            "numchild_folder",
            "path",
            "title",
            "updated_at",
            "user_role",
            "type",
            "upload_state",
            "url",
            "url_permalink",
            "url_preview",
            "filename",
            "mimetype",
            "main_workspace",
            "size",
            "description",
            "deleted_at",
            "hard_delete_at",
            "is_wopi_supported",
            "quota_excluded",
            "source",
        ]
        read_only_fields = [
            "id",
            "abilities",
            "created_at",
            "creator",
            "depth",
            "is_favorite",
            "is_restricted",
            "target",
            "link_role",
            "link_reach",
            "link_expires_at",
            "has_link_password",
            "path",
            "updated_at",
            "user_role",
            "type",
            "upload_state",
            "url",
            "url_permalink",
            "url_preview",
            "mimetype",
            "main_workspace",
            "size",
            "description",
            "deleted_at",
            "hard_delete_at",
            "is_wopi_supported",
            "quota_excluded",
            "source",
        ]


class SyncItemSerializer(SyncFieldsMixin, serializers.ModelSerializer):
    """
    Serialize an item for a sync client: what it needs to place the item on disk, compare
    its content and know what the user may do with it, and nothing for display. The item
    list fields cost most of a page of thousands of items (links, favorites, counts).
    """

    # The abilities a sync client acts on, out of all those Drive computes.
    SYNC_ABILITIES = ("children_create", "update", "move", "destroy")

    abilities = serializers.SerializerMethodField(read_only=True)
    user_role = serializers.SerializerMethodField()
    target = RestrictionTargetSerializer(read_only=True, allow_null=True)
    content_hash = serializers.SerializerMethodField()
    content_version = serializers.SerializerMethodField()
    parent_id = serializers.SerializerMethodField()
    is_locked = serializers.SerializerMethodField()
    # Who added the item, for the "Toto added X" a sync client shows about a new item.
    creator = UserLightSerializer(read_only=True)

    class Meta:
        model = models.Item
        list_serializer_class = ItemListSerializer
        fields = [
            "id",
            "parent_id",
            "type",
            "title",
            "size",
            "mimetype",
            "content_hash",
            "content_version",
            "upload_state",
            "target",
            "is_locked",
            "user_role",
            "abilities",
            "creator",
            "created_at",
            "updated_at",
        ]
        read_only_fields = fields

    def to_representation(self, instance):
        """The user's role depends on the links of the ancestors, read once for the page."""
        paths_links_mapping = self.context.get("paths_links_mapping")
        if paths_links_mapping is not None:
            links = paths_links_mapping.get(str(instance.path[:-1]), [])
            instance.ancestors_link_definition = models.get_equivalent_link_definition(links)
        return super().to_representation(instance)

    def get_abilities(self, item) -> dict:
        """Return the abilities a sync client acts on."""
        request = self.context.get("request")
        if not request:
            return {}
        abilities = item.get_abilities(request.user)
        return {name: abilities[name] for name in self.SYNC_ABILITIES}

    def get_user_role(self, item):
        """
        Return the role of the user on the item, ancestors included. A user who reaches the
        item by its link only has no access: the link's role is theirs, since the sync
        contract always gives a role.
        """
        request = self.context.get("request")
        if not request:
            return None
        return item.get_role(request.user) or link_role(item)


def link_role(item):
    """The role the link of an item gives, none when the link is restricted."""
    if item.computed_link_reach in (None, LinkReachChoices.RESTRICTED):
        return None
    return item.computed_link_role


class SearchItemSerializer(ListItemSerializer):
    """Serialize items for search."""

    parents = ListItemSerializer(many=True, read_only=True)

    class Meta:
        model = models.Item
        fields = ListItemSerializer.Meta.fields + ["parents"]
        read_only_fields = ListItemSerializer.Meta.read_only_fields + ["parents"]


class ItemSerializer(ListItemSerializer):
    """Serialize items with all fields for display in detail views."""

    opened_on_computers = serializers.SerializerMethodField(read_only=True)

    class Meta:
        model = models.Item
        fields = [
            "id",
            "abilities",
            "ancestors_link_reach",
            "ancestors_link_role",
            "computed_link_reach",
            "computed_link_role",
            "created_at",
            "creator",
            "depth",
            "is_favorite",
            "link_role",
            "link_reach",
            "is_restricted",
            "link_expires_at",
            "has_link_password",
            "nb_accesses",
            "numchild",
            "numchild_folder",
            "path",
            "target",
            "title",
            "updated_at",
            "user_role",
            "type",
            "upload_state",
            "url",
            "url_permalink",
            "url_preview",
            "filename",
            "mimetype",
            "main_workspace",
            "size",
            "content_hash",
            "content_version",
            "parent_id",
            "is_locked",
            "description",
            "deleted_at",
            "hard_delete_at",
            "is_wopi_supported",
            "quota_excluded",
            "source",
            "opened_on_computers",
        ]
        read_only_fields = [
            "id",
            "abilities",
            "ancestors_link_reach",
            "ancestors_link_role",
            "computed_link_reach",
            "computed_link_role",
            "created_at",
            "creator",
            "depth",
            "is_favorite",
            "is_restricted",
            "nb_accesses",
            "link_role",
            "link_reach",
            "link_expires_at",
            "has_link_password",
            "path",
            "updated_at",
            "user_role",
            "type",
            "upload_state",
            "url",
            "url_permalink",
            "url_preview",
            "filename",
            "mimetype",
            "main_workspace",
            "size",
            "content_hash",
            "content_version",
            "parent_id",
            "is_locked",
            "deleted_at",
            "hard_delete_at",
            "is_wopi_supported",
            "quota_excluded",
            "source",
            "opened_on_computers",
        ]

    def get_opened_on_computers(self, item):
        """
        Who has the file open in an office suite on a computer (advisory locks of the desktop
        client, not expired): the web says so before opening the online editor.
        """
        if item.type != models.ItemTypeChoices.FILE:
            return []
        presences = models.Presence.objects.live().filter(item=item).select_related("user")
        return [
            {
                "user_id": str(presence.user_id),
                "full_name": presence.user.full_name or presence.user.email,
                "expires_at": presence.expires_at,
            }
            for presence in presences.order_by("created_at")
        ]

    def create(self, validated_data):
        raise NotImplementedError("Create method can not be used.")

    def update(self, instance, validated_data):
        """Validate that the title is unique in the current path."""
        if validated_data.get("title") and instance.title != validated_data.get("title"):
            if instance.depth > 1:
                validated_data["title"] = instance.manage_unique_title(validated_data.get("title"))

            if instance.type == models.ItemTypeChoices.FILE:
                # Just check for validation, the real filename
                # will be use later in the rename_file task
                utils.sanitize_filename(validated_data["title"])
                # The title is the download name, screen it when its extension changes
                if utils.get_file_extension(validated_data["title"]) != utils.get_file_extension(
                    instance.title
                ) and not utils.is_extension_allowed(validated_data["title"]):
                    raise serializers.ValidationError(
                        {"title": _("This file extension is not allowed.")},
                        code="item_update_file_extension_not_allowed",
                    )

        save_item_fields(instance, validated_data)
        # The response must describe the content that the item has now.
        instance.refresh_from_db()
        return instance


class UploadChallengeRangeSerializer(serializers.Serializer):
    """Describe the byte range for a proof of possession."""

    offset = serializers.IntegerField(
        read_only=True, min_value=0, help_text="Start offset in bytes, from zero."
    )
    length = serializers.IntegerField(
        read_only=True, min_value=1, help_text="Number of bytes to hash."
    )


class CreateItemSerializer(ItemSerializer):
    """Serializer used to create a new item"""

    TEMPLATE_EXTENSION_CHOICES = [(ext, ext) for ext in enums.TEMPLATE_FILES]

    policy = serializers.SerializerMethodField()
    size = serializers.IntegerField(min_value=0, required=False)
    title = serializers.CharField(max_length=255, required=False)
    numchild_folder = serializers.SerializerMethodField()
    numchild = serializers.SerializerMethodField()
    extension = serializers.ChoiceField(
        choices=TEMPLATE_EXTENSION_CHOICES,
        required=False,
        allow_null=True,
        default=None,
        write_only=True,
    )
    # SHA-256 of the content, in lowercase hexadecimal: the key of a blob uses this form.
    upload_hash = serializers.RegexField(
        r"^[0-9a-f]{64}$", required=False, allow_null=True, write_only=True
    )
    upload_challenge = UploadChallengeRangeSerializer(read_only=True, allow_null=True)
    part_size = PartSizeField()
    upload = serializers.SerializerMethodField(
        help_text="How to upload a file created with part_size: parts instead of a policy."
    )

    class Meta:
        model = models.Item
        fields = [
            "id",
            "abilities",
            "ancestors_link_reach",
            "ancestors_link_role",
            "computed_link_reach",
            "computed_link_role",
            "created_at",
            "creator",
            "depth",
            "is_favorite",
            "link_role",
            "link_reach",
            "link_expires_at",
            "has_link_password",
            "nb_accesses",
            "numchild",
            "numchild_folder",
            "path",
            "title",
            "updated_at",
            "user_role",
            "type",
            "upload_state",
            "url",
            "url_permalink",
            "filename",
            "policy",
            "main_workspace",
            "size",
            "description",
            "hard_delete_at",
            "extension",
            "upload_hash",
            "upload_challenge",
            "part_size",
            "upload",
        ]
        read_only_fields = [
            "abilities",
            "ancestors_link_reach",
            "ancestors_link_role",
            "computed_link_reach",
            "computed_link_role",
            "created_at",
            "creator",
            "depth",
            "is_favorite",
            "link_role",
            "link_reach",
            "link_expires_at",
            "has_link_password",
            "nb_accesses",
            "path",
            "updated_at",
            "user_role",
            "upload_state",
            "url",
            "url_permalink",
            "policy",
            "main_workspace",
            "hard_delete_at",
        ]

    def get_fields(self):
        """Force the id field to be writable."""
        fields = super().get_fields()
        fields["id"].read_only = False

        return fields

    def validate_id(self, value):
        """Ensure the provided ID does not already exist when creating a new item."""
        request = self.context.get("request")

        # Only check this on POST (creation)
        if request:
            if models.Item.objects.filter(id=value).exists():
                raise serializers.ValidationError(
                    "An item with this ID already exists. You cannot override it.",
                    code="item_create_existing_id",
                )

        return value

    def validate(self, attrs):
        """Validate that filename is set for files."""
        extension = attrs.get("extension")

        if attrs["type"] == models.ItemTypeChoices.RESTRICTION:
            raise serializers.ValidationError(
                {"type": _("Restrictions can only be created by restricting a folder.")},
                code="item_create_restriction_forbidden",
            )

        if attrs["type"] == models.ItemTypeChoices.FILE:
            if extension:
                # Template-based creation: title is required, filename is computed
                if not attrs.get("title"):
                    raise serializers.ValidationError(
                        {"title": _("This field is required.")},
                    )
                attrs["filename"] = utils.format_template_filename(attrs["title"], extension)
            else:
                # Regular file upload
                if attrs.get("filename") is None:
                    raise serializers.ValidationError(
                        {"filename": _("This field is required for files.")},
                        code="item_create_file_filename_required",
                    )

                # When it's a file we force the title with the filename
                attrs["title"] = attrs["filename"]
                # Use the sanitize_filename utils
                attrs["filename"] = utils.sanitize_filename(attrs["filename"])

                # The title is the download name, the sanitized filename the stored name
                if not (
                    utils.is_extension_allowed(attrs["title"])
                    and utils.is_extension_allowed(attrs["filename"])
                ):
                    logger.info(
                        "create_item: file extension not allowed for filename %s",
                        attrs["title"],
                    )
                    raise serializers.ValidationError(
                        {"filename": _("This file extension is not allowed.")},
                        code="item_create_file_extension_not_allowed",
                    )

        if attrs["type"] == models.ItemTypeChoices.FOLDER and attrs.get("title") is None:
            raise serializers.ValidationError(
                {"title": _("This field is required for folders.")},
                code="item_create_folder_title_required",
            )

        self._validate_upload_size(attrs)
        return super().validate(attrs)

    def _validate_upload_size(self, attrs):
        """Require a bounded reservation only for client-uploaded files."""
        if attrs["type"] == models.ItemTypeChoices.FILE and not attrs.get("extension"):
            if "size" not in attrs:
                raise serializers.ValidationError(
                    {"size": _("This field is required for uploads.")},
                    code="required",
                )
            if attrs["size"] > settings.DATA_UPLOAD_MAX_MEMORY_SIZE:
                raise serializers.ValidationError(
                    {"size": _("The file size is higher than the allowed max size.")},
                    code="file_size_exceeded",
                )
        elif "size" in attrs:
            raise serializers.ValidationError(
                {"size": _("This field is only allowed for uploads.")},
                code="unexpected_upload_size",
            )

    def get_policy(self, item):
        """Return the policy to use if the item is a file."""
        if item.type != models.ItemTypeChoices.FILE:
            return None

        # A multipart upload signs its parts instead.
        if getattr(item, "upload", None):
            return None

        # A file from a template has its content, in any state that its blob gives it.
        if item.upload_state != models.ItemUploadStateChoices.PENDING:
            return None

        return utils.generate_upload_policy(item)

    @extend_schema_field(MultipartUploadSerializer(allow_null=True))
    def get_upload(self, item):
        """Describe the multipart upload of a file created with part_size."""
        upload = getattr(item, "upload", None)
        return MultipartUploadSerializer(upload).data if upload else None

    def get_numchild(self, _item):
        """On creation, an item can not have children, return directly 0"""
        return 0

    def get_numchild_folder(self, _item):
        """On creation, an item can not have folders' children, return directly 0"""
        return 0

    def update(self, instance, validated_data):
        raise NotImplementedError("Update method can not be used.")


class UploadChallengeSerializer(serializers.Serializer):
    """Check the answer of a client to an upload challenge."""

    # SHA-256 of the range of the challenge, in lowercase hexadecimal.
    digest = serializers.RegexField(r"^[0-9a-f]{64}$")


class BreadcrumbItemSerializer(serializers.ModelSerializer):
    """Serialize breadcrumb items."""

    class Meta:
        model = models.Item
        fields = ["id", "title", "path", "depth", "main_workspace", "is_restricted"]
        read_only_fields = fields


class UserMeSerializer(UserSerializer):
    """Serialize users for me endpoint."""

    class Meta:
        model = models.User
        fields = UserSerializer.Meta.fields
        read_only_fields = UserSerializer.Meta.read_only_fields


class LinkItemSerializer(serializers.ModelSerializer):
    """
    Serialize link configuration for items.
    We expose it separately from item in order to simplify and secure access control.
    """

    link_reach = serializers.ChoiceField(choices=LinkReachChoices.choices, required=True)
    link_password = serializers.CharField(
        write_only=True, required=False, allow_null=True, allow_blank=False
    )

    class Meta:
        model = models.Item
        fields = [
            "link_role",
            "link_reach",
            "link_expires_at",
            "link_password",
        ]

    def validate_link_expires_at(self, value):
        """Validate that the expiration date is in the future."""
        if value is not None and value <= timezone.now():
            raise serializers.ValidationError(_("Expiration date must be in the future."))
        return value

    def _validate_against_ancestors(self, link_reach: str, link_role: str) -> None:
        """Validate the link definition against the options allowed by ancestors."""
        # Get available options based on ancestors' link definition
        available_options = LinkReachChoices.get_select_options(
            self.instance.ancestors_link_reach, self.instance.ancestors_link_role
        )

        # Validate link_reach is allowed
        if link_reach not in available_options:
            msg = _(
                "Link reach '%(link_reach)s' is not allowed based on parent item configuration."
            )
            raise serializers.ValidationError({"link_reach": msg % {"link_reach": link_reach}})

        # Validate link_role is compatible with link_reach
        allowed_roles = available_options[link_reach]

        # Restricted reach: link_role must be None
        if link_reach == LinkReachChoices.RESTRICTED:
            if link_role is not None:
                raise serializers.ValidationError(
                    {
                        "link_role": (
                            "Cannot set link_role when link_reach is 'restricted'. "
                            "Link role must be null for restricted reach."
                        )
                    }
                )
        # Non-restricted: link_role must be in allowed roles
        elif link_role not in allowed_roles:
            allowed_roles_str = ", ".join(allowed_roles) if allowed_roles else "none"
            raise serializers.ValidationError(
                {
                    "link_role": (
                        f"Link role '{link_role}' is not allowed for link reach "
                        f"'{link_reach}'. Allowed roles: {allowed_roles_str}"
                    )
                }
            )

    def validate(self, attrs: dict) -> dict:
        """Validate that link_role and link_reach are compatible using get_select_options."""
        link_reach = attrs.get("link_reach")
        link_role = attrs.get("link_role")

        if not link_reach:
            raise serializers.ValidationError({"link_reach": _("This field is required.")})

        if link_reach == LinkReachChoices.RESTRICTED:
            if attrs.get("link_expires_at") is not None:
                raise serializers.ValidationError(
                    {"link_expires_at": _("Cannot set an expiration date on a restricted link.")}
                )
            if attrs.get("link_password") is not None:
                raise serializers.ValidationError(
                    {"link_password": _("Cannot set a password on a restricted link.")}
                )
            attrs["link_expires_at"] = None
            attrs["link_password"] = None

        self._validate_against_ancestors(link_reach, link_role)

        return attrs

    def update(self, instance, validated_data):
        """Hash the link password instead of storing it as is."""
        password_fields = []
        if "link_password" in validated_data:
            instance.set_link_password(validated_data.pop("link_password"))
            password_fields = ["link_password"]
        return save_item_fields(instance, validated_data, *password_fields)


class SyncConfigurationSerializer(serializers.ModelSerializer):
    """Whether an item may be synced to computers, and what above it already forbids it."""

    sync_forbidden = serializers.BooleanField(required=True)
    forbidden_by = serializers.SerializerMethodField(
        help_text="The closest item above this one that forbids syncing, or null."
    )

    class Meta:
        model = models.Item
        fields = ["sync_forbidden", "forbidden_by"]

    def get_forbidden_by(self, item) -> dict | None:
        """Return the item above that forbids syncing, for the user to go and change it."""
        above = sync_forbidden.forbidding_item(item)
        return {"id": str(above.pk), "title": above.title} if above is not None else None

    def update(self, instance, validated_data):
        """Write that field only."""
        return save_item_fields(instance, validated_data)


class LinkPasswordSerializer(serializers.Serializer):
    """Validate the password submitted to unlock an item share link."""

    password = serializers.CharField(required=True, allow_blank=False)


class InvitationSerializer(serializers.ModelSerializer):
    """Serialize invitations."""

    abilities = serializers.SerializerMethodField(read_only=True)

    class Meta:
        model = models.Invitation
        fields = [
            "id",
            "abilities",
            "created_at",
            "email",
            "item",
            "role",
            "issuer",
            "is_expired",
        ]
        read_only_fields = [
            "id",
            "abilities",
            "created_at",
            "item",
            "issuer",
            "is_expired",
        ]

    def get_abilities(self, invitation) -> dict:
        """Return abilities of the logged-in user on the instance."""
        request = self.context.get("request")
        if request:
            return invitation.get_abilities(request.user)
        return {}

    def validate(self, attrs):
        """Validate invitation data."""
        request = self.context.get("request")
        user = getattr(request, "user", None)

        attrs["item_id"] = self.context["resource_id"]

        if attrs.get("email"):
            attrs["email"] = models.normalize_email(attrs["email"])

        # Only set the issuer if the instance is being created
        if self.instance is None:
            attrs["issuer"] = user

        return attrs


# Suppress the warning about not implementing `create` and `update` methods
# since we don't use a model and only rely on the serializer for validation
# pylint: disable=abstract-method
class MoveItemSerializer(serializers.Serializer):
    """
    Serializer for validating input data to move an item within the tree structure.

    Fields:
        - target_item_id (UUIDField): The ID of the target parent item where the
            item should be moved. This field is required and must be a valid UUID.

    Example:
        Input payload for moving a item:
        {
            "target_item_id": "123e4567-e89b-12d3-a456-426614174000",
        }

    Notes:
        - The `target_item_id` is optional. If not provided, the item will be moved to the root.
    """

    target_item_id = serializers.UUIDField(required=False)


BATCH_SHARE_MAX_ROWS = 100  # Keep in sync with the ui-kit share import modal max rows


class BatchShareRowSerializer(serializers.Serializer):
    """One row of a batch share payload: a contact email and the role to grant."""

    email = serializers.EmailField()
    role = serializers.ChoiceField(choices=models.RoleChoices.choices)

    def validate_email(self, value):
        """Normalize emails like invitations do."""
        return models.normalize_email(value)


class BatchShareSerializer(serializers.Serializer):
    """Validate the payload of the item batch-share action."""

    rows = BatchShareRowSerializer(many=True, allow_empty=False, max_length=BATCH_SHARE_MAX_ROWS)


class SDKRelayEventSerializer(serializers.Serializer):
    """Serializer for SDK relay events."""

    token = serializers.RegexField(regex=r"^[0-9a-zA-Z]{32}$", required=True)
    event = serializers.JSONField(required=True)

    def validate_event(self, value):
        """Validate that the event JSON data doesn't exceed maximum length."""

        # Convert the JSON data to a string to check its length
        json_string = json.dumps(value)
        # One selected file could use up to 1000 characters, this limit is set to
        # avoid DDOS attacks to fullfill the redis.
        max_length = 1000 * 100

        if len(json_string) > max_length:
            raise serializers.ValidationError(
                f"Event data exceeds maximum length of {max_length} characters."
            )

        return value
