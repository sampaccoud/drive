"""Authentication Backends for the Drive core app."""

import hashlib
import logging
import time

from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import SuspiciousOperation

import requests
from celery.exceptions import OperationalError
from lasuite.marketing.tasks import create_or_update_contact
from lasuite.oidc_login.backends import (
    OIDCAuthenticationBackend as LaSuiteOIDCAuthenticationBackend,
)
from lasuite.oidc_resource_server.authentication import ResourceServerAuthentication
from lasuite.oidc_resource_server.backend import (
    ResourceServerBackend as LaSuiteResourceServerBackend,
)
from rest_framework import authentication, exceptions
from rest_framework.authentication import (
    SessionAuthentication as BaseSessionAuthentication,
)

from core.authentication import dpop
from core.authentication.exceptions import IntrospectionUnavailable, UserCannotAccessApp
from core.entitlements import get_entitlements_backend
from core.models import Device, DuplicateEmailError

logger = logging.getLogger(__name__)


class OIDCAuthenticationBackend(LaSuiteOIDCAuthenticationBackend):
    """Custom OpenID Connect (OIDC) Authentication Backend.

    This class overrides the default OIDC Authentication Backend to accommodate differences
    in the User and Identity models, and handles signed and/or encrypted UserInfo response.
    """

    def get_extra_claims(self, user_info):
        """
        Return extra claims from user_info.

        Args:
          user_info (dict): The user information dictionary.

        Returns:
          dict: A dictionary of extra claims.
        """

        # We need to add the claims that we want to store so that they are
        # available in the post_get_or_create_user method.
        claims_to_store = {claim: user_info.get(claim) for claim in settings.OIDC_STORE_CLAIMS}
        return {
            "full_name": self.compute_full_name(user_info),
            "short_name": user_info.get(settings.OIDC_USERINFO_SHORTNAME_FIELD),
            "claims": claims_to_store,
        }

    def get_userinfo(self, access_token, id_token, payload):
        """
        The user's details for a new account created by the resource server: the userinfo
        endpoint, except for a DPoP-bound token, which that endpoint refuses without a proof
        of the device key that only the device holds. Its introspection, made by the
        authorization server, then gives the details when it carries the email.
        """
        if payload and (payload.get("cnf") or {}).get("jkt") and payload.get("email"):
            return payload
        return super().get_userinfo(access_token, id_token, payload)

    def get_existing_user(self, sub, email):
        """Fetch existing user by sub or email."""

        try:
            return self.UserModel.objects.get_user_by_sub_or_email(sub, email)
        except DuplicateEmailError as err:
            raise SuspiciousOperation(err.message) from err

    def post_get_or_create_user(self, user, claims, is_new_user):
        """Check the entitlements, then sign a new user up to the marketing emails."""
        entitlement_backend = get_entitlements_backend()
        result = entitlement_backend.can_access(user)
        if not result["result"]:
            raise UserCannotAccessApp(result.get("message", "User does not have access to the app"))

        if is_new_user and user.email and settings.LASUITE_MARKETING["SIGNUP_NEW_USERS"]:
            # The marketing sign-up must not block the login.
            try:
                create_or_update_contact.delay(
                    email=user.email, attributes={"DRIVE_SOURCE": ["SIGNIN"]}
                )
            except OperationalError:
                logger.exception("Failed to send the new user to the marketing backend")


class SessionAuthentication(BaseSessionAuthentication):
    """Session authentication answering 401 instead of 403 to anonymous requests."""

    def authenticate_header(self, request):
        """Return a challenge so DRF responds with 401 rather than 403."""
        return "Session"


def get_introspection_cache_timeouts():
    """Return the introspection cache timeout of each audience that sets one."""
    return {
        audience: timeout
        for audience, config in settings.EXTERNAL_API_AUD_SETTINGS.items()
        if (timeout := ((config or {}).get("settings") or {}).get("introspection_cache_timeout"))
    }


class ResourceServerBackend(LaSuiteResourceServerBackend):
    """Resource server backend that caches introspections and reports an unavailable server."""

    def get_user_info_with_introspection(self, access_token):
        """Return the user info of a token from the cache or from the authorization server."""
        cache_key = f"rs_introspection_{hashlib.sha256(access_token.encode()).hexdigest()}"
        timeouts = get_introspection_cache_timeouts()

        if timeouts and (user_info := cache.get(cache_key)):
            audience = str(user_info.get(settings.OIDC_RS_AUDIENCE_CLAIM))
            # The audience can lose its cache timeout while its introspections are in the cache
            if audience in timeouts:
                self.token_origin_audience = audience
                return user_info

        try:
            user_info = super().get_user_info_with_introspection(access_token)
        except (requests.ConnectionError, requests.Timeout) as err:
            # The authorization server did not answer
            raise IntrospectionUnavailable() from err
        except SuspiciousOperation as err:
            # The parent class keeps the HTTP error of the authorization server as the cause
            response = getattr(err.__cause__, "response", None)
            if response is not None and response.status_code >= 500:
                raise IntrospectionUnavailable() from err
            raise

        # The cache must not keep a token active after it expires
        timeout = timeouts.get(self.token_origin_audience, 0)
        if exp := user_info.get("exp"):
            timeout = int(min(timeout, exp - time.time()))
        if timeout > 0:
            cache.set(cache_key, user_info, timeout)

        return user_info


class DPoPResourceServerAuthentication(ResourceServerAuthentication):
    """
    The external API's authentication, with DPoP (RFC 9449). A token sent as
    `Authorization: DPoP <token>` must come with a `DPoP` proof signed by the key the token
    is bound to (`cnf.jkt` of its introspection). A bound token sent as `Bearer` is refused.
    By `EXTERNAL_API_DPOP`: `off` accepts `Bearer` only, as before; `allowed` (default)
    accepts both; `required` refuses every `Bearer` token.
    """

    def get_access_token(self, request):
        """Read a `Bearer` or a `DPoP` token, and remember which scheme carried it."""
        mode = settings.EXTERNAL_API_DPOP
        header = authentication.get_authorization_header(request).decode(
            authentication.HTTP_HEADER_ENCODING
        )
        scheme, _, token = header.partition(" ")
        if scheme.lower() == "dpop" and mode != "off":
            if not token or " " in token.strip():
                raise exceptions.AuthenticationFailed('Invalid "DPoP" header.')
            request.dpop_scheme = True
            return token.strip()
        request.dpop_scheme = False
        return super().get_access_token(request)

    def proof_target(self, request):
        """The method and URL the proof must be made for: those of this request."""
        return request.method, request.build_absolute_uri()

    def authenticate(self, request):
        """Authenticate the token, then check its proof or refuse a bound token without one."""
        result = super().authenticate(request)
        if result is None:
            return None
        user, user_info = result
        jkt = (user_info.get("cnf") or {}).get("jkt")
        if getattr(request, "dpop_scheme", False):
            if not jkt:
                raise exceptions.AuthenticationFailed("This token is not bound to a DPoP key.")
            method, url = self.proof_target(request)
            proven = dpop.verify_proof(
                request.headers.get("DPoP"),
                method=method,
                url=url,
                access_token=self.get_access_token(request),
            )
            if proven != jkt:
                raise exceptions.AuthenticationFailed("The DPoP proof is from another key.")
        elif jkt:
            raise exceptions.AuthenticationFailed("A DPoP-bound token needs its DPoP proof.")
        elif settings.EXTERNAL_API_DPOP == "required":
            raise exceptions.AuthenticationFailed("This API requires DPoP-bound tokens.")
        # The device the token belongs to, for what is kept per device (advisory locks): its
        # session (`sid`, Keycloak's session or the device Menshen names), else its DPoP key.
        request.resource_server_device = user_info.get("sid") or jkt or ""
        # A device its user removed (in "My devices") or an administrator revoked: its key is
        # refused; the app signs out, its files stay on the computer.
        if (
            request.resource_server_device
            and Device.objects.filter(
                key=request.resource_server_device, revoked_at__isnull=False
            ).exists()
        ):
            raise exceptions.AuthenticationFailed("This device was removed.")
        return result

    def authenticate_header(self, request):
        """
        The schemes a refused client may use: Bearer as before, DPoP too when allowed (with the
        algorithms a proof may use), DPoP only when required.
        """
        bearer = super().authenticate_header(request)
        dpop_scheme = f'DPoP algs="{" ".join(dpop.ALGORITHMS)}"'
        mode = settings.EXTERNAL_API_DPOP
        if mode == "off":
            return bearer
        if mode == "required":
            return dpop_scheme
        return f"{bearer}, {dpop_scheme}"


class MediaTokenAuthentication(DPoPResourceServerAuthentication):
    """
    Let a client of the external API read with its token the media it may read, as the web
    application does with its session: media-auth answers the subrequest of the proxy of
    /media/. Off unless the external API allows its media_auth action.
    """

    def authenticate(self, request):
        """Authenticate the token only when the external API opens media_auth."""
        items = settings.EXTERNAL_API.get("items", {})
        if not (
            settings.OIDC_RESOURCE_SERVER_ENABLED
            and items.get("enabled", False)
            and "media_auth" in items.get("actions", [])
        ):
            return None
        result = super().authenticate(request)
        if result is not None:
            # The audience of the token may be narrowed to fewer actions than media_auth.
            # Imported here: the external API's views import this module.
            from core.external_api.viewsets import (  # pylint: disable=import-outside-toplevel
                audience_syncs,
                get_audience_actions,
            )

            audience = getattr(request, "resource_server_token_audience", None)
            if "media_auth" not in get_audience_actions(audience, "items", ["media_auth"]):
                raise exceptions.AuthenticationFailed("This client may not read media.")
            request.resource_server_syncs = audience_syncs(audience)
        return result

    def proof_target(self, request):
        """
        The proof is for the media the proxy asks about: its original method and URL, which
        nginx passes as X-Original-Method and X-Original-URL.
        """
        original = request.headers.get("X-Original-URL", request.get_full_path())
        method = request.headers.get("X-Original-Method", request.method)
        return method, request.build_absolute_uri(original)
