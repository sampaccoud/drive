"""
The desktop app's releases on this Drive (sprint 6, T094): taken from the publisher's manifest,
approved by an administrator (or on their own), served to the apps as Tauri's `latest.json`.
A release withdrawn stops spreading; withdrawn with a roll back, the computers that took it go
back to the release served, which the manifest marks `"rollback": true`.
"""

import logging
import re

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

import requests

from core import models

logger = logging.getLogger(__name__)

State = models.DesktopReleaseState

VERSION = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?$")


class ReleaseError(Exception):
    """An action refused, with the reason the administrator reads."""


def version_key(version):
    """Sort key of a semantic version: a pre-release comes before its release."""
    match = VERSION.match(version or "")
    if not match:
        return (-1, -1, -1, 0, "")
    major, minor, patch, pre = match.groups()
    return (int(major), int(minor), int(patch), 0 if pre else 1, pre or "")


def served():
    """
    The release served to the apps and whether it is a roll back: the newest approved one; a
    roll back when a newer release was withdrawn with a roll back.
    """
    releases = list(models.DesktopRelease.objects.all())
    approved = [r for r in releases if r.state == State.APPROVED]
    if not approved:
        return None, False
    release = max(approved, key=lambda r: version_key(r.version))
    rollback = any(
        r.state == State.WITHDRAWN
        and r.roll_back
        and version_key(r.version) > version_key(release.version)
        for r in releases
    )
    return release, rollback


def manifest(release, rollback=False):
    """Tauri's `latest.json` for `release`, with the schema and the roll back mark."""
    body = {
        "version": release.version,
        "notes": release.notes,
        "pub_date": release.published_at.isoformat().replace("+00:00", "Z")
        if release.published_at
        else None,
        "platforms": release.platforms,
    }
    if release.schema is not None:
        body["schema"] = release.schema
    if rollback:
        body["rollback"] = True
    return body


def ingest(document):
    """
    Take in a release from a publisher's manifest; returns it, or None when the document is not
    one. A release known already keeps what it is; a new one is approved when the Drive approves
    on its own.
    """
    version = document.get("version") if isinstance(document, dict) else None
    platforms = document.get("platforms") if isinstance(document, dict) else None
    if not version or not VERSION.match(version) or not isinstance(platforms, dict):
        return None
    for platform in platforms.values():
        if not isinstance(platform, dict) or not {"signature", "url"} <= platform.keys():
            return None
    version = version.lstrip("v")
    schema = document.get("schema")
    published = document.get("pub_date")
    release, created = models.DesktopRelease.objects.get_or_create(
        version=version,
        defaults={
            "platforms": platforms,
            "notes": str(document.get("notes") or ""),
            "published_at": parse_datetime(published) if isinstance(published, str) else None,
            "schema": schema if isinstance(schema, int) and schema >= 0 else None,
        },
    )
    if created:
        logger.info("desktop release %s available", version)
        if settings.DESKTOP_RELEASES_AUTO_APPROVE:
            approve(release, None)
    return release


def fetch():
    """Read the publisher's manifest (DESKTOP_RELEASES_SOURCE_URL) and take in its release."""
    url = settings.DESKTOP_RELEASES_SOURCE_URL
    if not url:
        return None
    response = requests.get(url, timeout=30)
    response.raise_for_status()
    return ingest(response.json())


def approve(release, user):
    """Approve a release: it is served, unless a newer one is approved."""
    release.state = State.APPROVED
    release.approved_by = user
    release.approved_at = timezone.now()
    release.withdrawn_at = None
    release.roll_back = False
    release.save()


def withdraw(release, roll_back=False):
    """
    Withdraw a release: no computer takes it any more. With `roll_back`, the computers that
    took it go back to the release served then, which needs one, of the same database schema.
    """
    with transaction.atomic():
        release.state = State.WITHDRAWN
        release.withdrawn_at = timezone.now()
        release.roll_back = roll_back
        release.save()
        if not roll_back:
            return
        target, _ = served()
        if target is None:
            raise ReleaseError("No approved release to go back to: approve one first.")
        if version_key(target.version) >= version_key(release.version):
            raise ReleaseError(f"{target.version} is served already: nothing to roll back.")
        if release.schema is None or target.schema != release.schema:
            raise ReleaseError(
                f"{release.version} and {target.version} keep their data in different formats: "
                "an app cannot go back across that change."
            )
