"""
Test config API endpoints in the drive core app.
"""

import json

from django.test import override_settings

import pytest
from rest_framework.status import (
    HTTP_200_OK,
)
from rest_framework.test import APIClient

from core import factories

pytestmark = pytest.mark.django_db


@override_settings(
    ALLOW_SHARE_IMPORT_FILE=True,
    AWS_S3_UPLOAD_ACL="private",
    BLOB_STORAGE_ENABLED=True,
    CRISP_WEBSITE_ID="123",
    DATA_UPLOAD_MAX_MEMORY_SIZE=2048,
    FRONTEND_THEME="test-theme",
    FRONTEND_MORE_LINK="https://test.com",
    FRONTEND_FEEDBACK_BUTTON_SHOW=True,
    FRONTEND_FEEDBACK_BUTTON_IDLE=False,
    FRONTEND_FEEDBACK_ITEMS={"form": {"url": "https://test.com"}},
    FRONTEND_FEEDBACK_MESSAGES_WIDGET_ENABLED=True,
    FRONTEND_FEEDBACK_MESSAGES_WIDGET_API_URL="https://test.com",
    FRONTEND_FEEDBACK_MESSAGES_WIDGET_CHANNEL="test",
    FRONTEND_FEEDBACK_MESSAGES_WIDGET_PATH="https://test.com",
    FRONTEND_HELP_MENU_CONFIG={
        "documentationUrl": "https://test.com/docs",
        "legal": {"termsOfUseUrl": "https://test.com/tos"},
        "supportEmail": "mailto:support@test.com",
    },
    FRONTEND_HIDE_GAUFRE=True,
    FRONTEND_SILENT_LOGIN_ENABLED=True,
    FRONTEND_RELEASE_NOTE_ENABLED=True,
    FRONTEND_CSS_URL="http://testcss/",
    FRONTEND_JS_URL="http://testjs/",
    MEDIA_BASE_URL="http://testserver/",
    POSTHOG_KEY="132456",
    POSTHOG_HOST="https://eu.i.posthog-test.com",
    SDK_ENABLED=True,
    SENTRY_DSN="https://sentry.test/123",
    THEME_CUSTOMIZATION_FILE_PATH="",
    FRONTEND_EXTERNAL_HOME_URL="https://test.com",
    FRONTEND_ENTITLEMENTS_DISCLAIMERS={},
    FRONTEND_STORAGE_GAUGE_INFORMATION_LINK="https://test.com/storage",
)
@pytest.mark.parametrize("is_authenticated", [False, True])
def test_api_config(is_authenticated):
    """Anonymous users should be allowed to get the configuration."""
    client = APIClient()

    if is_authenticated:
        user = factories.UserFactory()
        client.force_login(user)

    response = client.get("/api/v1.0/config/")
    assert response.status_code == HTTP_200_OK
    content = response.json()
    # The desktop client's settings: see test_api_config_desktop. Off by default.
    desktop = {
        key: content.pop(key)
        for key in list(content)
        if key.startswith("DESKTOP_") or key in ("DEVICES_URL", "UPLOAD_RULES")
    }
    assert desktop["DESKTOP_ENABLED"] is False
    assert content == {
        "ALLOW_SHARE_IMPORT_FILE": True,
        "AWS_S3_UPLOAD_ACL": "private",
        "BLOB_STORAGE_ENABLED": True,
        "CRISP_WEBSITE_ID": "123",
        "DATA_UPLOAD_MAX_MEMORY_SIZE": 2048,
        "ENVIRONMENT": "test",
        "FRONTEND_THEME": "test-theme",
        "FRONTEND_MORE_LINK": "https://test.com",
        "FRONTEND_FEEDBACK_BUTTON_SHOW": True,
        "FRONTEND_FEEDBACK_BUTTON_IDLE": False,
        "FRONTEND_FEEDBACK_ITEMS": {"form": {"url": "https://test.com"}},
        "FRONTEND_FEEDBACK_MESSAGES_WIDGET_ENABLED": True,
        "FRONTEND_FEEDBACK_MESSAGES_WIDGET_API_URL": "https://test.com",
        "FRONTEND_FEEDBACK_MESSAGES_WIDGET_CHANNEL": "test",
        "FRONTEND_FEEDBACK_MESSAGES_WIDGET_PATH": "https://test.com",
        "FRONTEND_HELP_MENU_CONFIG": {
            "documentationUrl": "https://test.com/docs",
            "legal": {"termsOfUseUrl": "https://test.com/tos"},
            "supportEmail": "mailto:support@test.com",
        },
        "FRONTEND_HIDE_GAUFRE": True,
        "FRONTEND_SILENT_LOGIN_ENABLED": True,
        "FRONTEND_EXTERNAL_HOME_URL": "https://test.com",
        "FRONTEND_RELEASE_NOTE_ENABLED": True,
        "FRONTEND_CSS_URL": "http://testcss/",
        "FRONTEND_JS_URL": "http://testjs/",
        "FRONTEND_ENTITLEMENTS_DISCLAIMERS": {},
        "FRONTEND_STORAGE_GAUGE_INFORMATION_LINK": "https://test.com/storage",
        "LANGUAGES": [
            ["en-us", "English"],
            ["fr-fr", "French"],
            ["de-de", "German"],
            ["nl-nl", "Dutch"],
        ],
        "LANGUAGE_CODE": "en-us",
        "MEDIA_BASE_URL": "http://testserver/",
        "POSTHOG_KEY": "132456",
        "POSTHOG_HOST": "https://eu.i.posthog-test.com",
        "SDK_ENABLED": True,
        "SENTRY_DSN": "https://sentry.test/123",
        "theme_customization": {},
    }


@override_settings(
    THEME_CUSTOMIZATION_FILE_PATH="/not/existing/file.json",
)
@pytest.mark.parametrize("is_authenticated", [False, True])
def test_api_config_with_invalid_theme_customization_file(is_authenticated):
    """Anonymous users should be allowed to get the configuration."""
    client = APIClient()

    if is_authenticated:
        user = factories.UserFactory()
        client.force_login(user)

    response = client.get("/api/v1.0/config/")
    assert response.status_code == HTTP_200_OK
    content = response.json()
    assert content["theme_customization"] == {}


@override_settings(
    THEME_CUSTOMIZATION_FILE_PATH="/configuration/theme/invalid.json",
)
@pytest.mark.parametrize("is_authenticated", [False, True])
def test_api_config_with_invalid_json_theme_customization_file(is_authenticated, fs):
    """Anonymous users should be allowed to get the configuration."""
    fs.create_file(
        "/configuration/theme/invalid.json",
        contents="invalid json",
    )
    client = APIClient()

    if is_authenticated:
        user = factories.UserFactory()
        client.force_login(user)

    response = client.get("/api/v1.0/config/")
    assert response.status_code == HTTP_200_OK
    content = response.json()
    assert content["theme_customization"] == {}


@override_settings(
    THEME_CUSTOMIZATION_FILE_PATH="/configuration/theme/default.json",
)
@pytest.mark.parametrize("is_authenticated", [False, True])
def test_api_config_with_theme_customization(is_authenticated, fs):
    """Anonymous users should be allowed to get the configuration."""
    fs.create_file(
        "/configuration/theme/default.json",
        contents=json.dumps(
            {
                "colors": {
                    "primary": "#000000",
                    "secondary": "#000000",
                },
            }
        ),
    )
    client = APIClient()

    if is_authenticated:
        user = factories.UserFactory()
        client.force_login(user)

    response = client.get("/api/v1.0/config/")
    assert response.status_code == HTTP_200_OK
    content = response.json()
    assert content["theme_customization"] == {
        "colors": {
            "primary": "#000000",
            "secondary": "#000000",
        },
    }


@pytest.mark.parametrize("is_authenticated", [False, True])
def test_api_config_with_original_theme_customization(is_authenticated, settings):
    """Anonymous users should be allowed to get the configuration."""
    client = APIClient()

    if is_authenticated:
        user = factories.UserFactory()
        client.force_login(user)

    response = client.get("/api/v1.0/config/")
    assert response.status_code == HTTP_200_OK
    content = response.json()

    with open(settings.THEME_CUSTOMIZATION_FILE_PATH, "r", encoding="utf-8") as f:
        theme_customization = json.load(f)

    assert content["theme_customization"] == theme_customization


@override_settings(
    DESKTOP_ENABLED=True,
    DESKTOP_CLIENT_ID="drive-desktop",
    OIDC_OP_AUTHORIZATION_ENDPOINT="https://idp.example/auth",
    OIDC_OP_TOKEN_ENDPOINT="https://idp.example/token",
    DESKTOP_MIN_VERSION="0.3.0",
    DEVICES_URL="",
    RESTRICT_UPLOAD_FILE_TYPE="denylist",
    FILE_EXTENSIONS_DENIED=[".EXE", ".bat"],
    DATA_UPLOAD_MAX_MEMORY_SIZE=10 * 1024**3,
)
def test_api_config_desktop():
    """config/ gives the desktop client the instance's settings (contract: DesktopConfig)."""
    response = APIClient().get("/api/v1.0/config/")
    assert response.status_code == HTTP_200_OK
    content = response.json()
    assert {key: content[key] for key in content if key.startswith("DESKTOP_")} == {
        "DESKTOP_ENABLED": True,
        "DESKTOP_AUTH_MODE": "direct",
        "DESKTOP_CLIENT_ID": "drive-desktop",
        "DESKTOP_AUTHORIZE_URL": "https://idp.example/auth",
        "DESKTOP_TOKEN_URL": "https://idp.example/token",
        "DESKTOP_DPOP": "all",
        "DESKTOP_LOOPBACK_HOST": "127.0.0.1",
        "DESKTOP_MIN_VERSION": "0.3.0",
        "DESKTOP_SOFTWARE_KEYS_ALLOWED": True,
        "DESKTOP_UPDATE_URL": None,
        "DESKTOP_UPDATE_PUBLIC_KEY": None,
        "DESKTOP_SYNC_EVENTS": False,
    }
    assert content["DEVICES_URL"] == "http://testserver/devices", "Drive's own My devices"
    assert content["UPLOAD_RULES"] == {
        "mode": "denylist",
        "extensions_allowed": [],
        "extensions_denied": ["bat", "exe"],
        "max_size": 10 * 1024**3,
        "part_size_min": 16 * 1024 * 1024,
        "part_size_max": 16 * 1024 * 1024,
    }


@override_settings(DESKTOP_AUTH_MODE="drive", DESKTOP_CLIENT_ID="drive-desktop")
def test_api_config_desktop_client_id_only_in_direct_mode():
    """Through Drive, the client has no client id at the identity provider."""
    assert APIClient().get("/api/v1.0/config/").json()["DESKTOP_CLIENT_ID"] is None


@override_settings(DESKTOP_UPDATE_URL="https://drive.example/desktop/latest.json")
def test_api_config_desktop_update_url():
    """An instance points its desktop clients to its own update manifest."""
    content = APIClient().get("/api/v1.0/config/").json()
    assert content["DESKTOP_UPDATE_URL"] == "https://drive.example/desktop/latest.json"


@override_settings(
    DESKTOP_UPDATE_URL="https://drive.example/desktop/latest.json",
    DESKTOP_UPDATE_PUBLIC_KEY="dW50cnVzdGVkIGNvbW1lbnQ6IG1pbmlzaWdu",
)
def test_api_config_desktop_update_public_key():
    """An organisation that signs its own releases gives its key with its manifest."""
    content = APIClient().get("/api/v1.0/config/").json()
    assert content["DESKTOP_UPDATE_PUBLIC_KEY"] == "dW50cnVzdGVkIGNvbW1lbnQ6IG1pbmlzaWdu"


@override_settings(
    EXTERNAL_API={"sync": {"enabled": True, "actions": ["changes", "tree", "events"]}}
)
def test_api_config_desktop_sync_events():
    """The client opens the sync event stream only where the sync API opens it."""
    assert APIClient().get("/api/v1.0/config/").json()["DESKTOP_SYNC_EVENTS"] is True
