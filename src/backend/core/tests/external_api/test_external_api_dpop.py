"""DPoP (RFC 9449) on the external API: a bound token works only with a fresh proof of its key."""

import base64
import hashlib
import json
import time
import uuid

import jwt
import pytest
import responses
from cryptography.hazmat.primitives.asymmetric import ec
from rest_framework.test import APIClient

from core import factories
from core.authentication.dpop import thumbprint
from core.tests.conftest import resource_server_backend_setup
from core.tests.utils.urls import reload_urls

pytestmark = pytest.mark.django_db

ME = "/external_api/v1.0/users/me/"
URL = f"http://testserver{ME}"
TOKEN = "a-dpop-bound-token"


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


class DeviceKey:
    """A device key and the proofs it signs, as the desktop client makes them."""

    def __init__(self):
        self.key = ec.generate_private_key(ec.SECP384R1())
        numbers = self.key.public_key().public_numbers()
        self.jwk = {
            "kty": "EC",
            "crv": "P-384",
            "x": _b64(numbers.x.to_bytes(48, "big")),
            "y": _b64(numbers.y.to_bytes(48, "big")),
        }

    def proof(self, method="GET", url=URL, token=TOKEN, iat=None, jti=None):
        claims = {
            "jti": jti or str(uuid.uuid4()),
            "htm": method,
            "htu": url,
            "iat": int(iat if iat is not None else time.time()),
            "ath": _b64(hashlib.sha256(token.encode()).digest()),
        }
        return jwt.encode(
            claims, self.key, algorithm="ES384", headers={"typ": "dpop+jwt", "jwk": self.jwk}
        )


@pytest.fixture(name="device")
def fixture_device():
    """The client's device key."""
    return DeviceKey()


def _introspection(settings, cnf):
    """Introspection answers the token as active, bound to `cnf` when given."""
    resource_server_backend_setup(settings)
    reload_urls()
    factories.UserFactory(sub="very-specific-sub")
    body = {
        "iss": "https://oidc.example.com",
        "aud": "some_client_id",
        "sub": "very-specific-sub",
        "client_id": "some_service_provider",
        "scope": "openid groups",
        "active": True,
    }
    if cnf:
        body["cnf"] = cnf
    rsps = responses.RequestsMock(assert_all_requests_are_fired=False)
    rsps.add(responses.POST, "https://oidc.example.com/introspect", json=body)
    return rsps


@pytest.fixture(name="bound")
def fixture_bound(settings, device):
    """The token is bound to the device key."""
    with _introspection(settings, {"jkt": thumbprint(device.jwk)}) as rsps:
        yield rsps


@pytest.fixture(name="unbound")
def fixture_unbound(settings):
    """The token is a plain Bearer token."""
    with _introspection(settings, None) as rsps:
        yield rsps


def _get(scheme="DPoP", proof=None):
    client = APIClient()
    headers = {"HTTP_AUTHORIZATION": f"{scheme} {TOKEN}"}
    if proof:
        headers["HTTP_DPOP"] = proof
    return client.get(ME, **headers)


@pytest.mark.usefixtures("bound")
def test_external_api_dpop_a_bound_token_with_its_proof_is_accepted(device):
    """A DPoP token with a fresh proof of its key, for this request, gets in."""
    response = _get(proof=device.proof())
    assert response.status_code == 200, response.json()


@pytest.mark.usefixtures("bound")
def test_external_api_dpop_a_proof_is_used_once(device):
    """The same proof twice: the replay is refused."""
    proof = device.proof()
    assert _get(proof=proof).status_code == 200
    assert _get(proof=proof).status_code == 401


@pytest.mark.usefixtures("bound")
@pytest.mark.parametrize(
    "change",
    [
        {"method": "POST"},
        {"url": "http://testserver/external_api/v1.0/items/"},
        {"token": "another-token"},
        {"iat": time.time() - 3600},
    ],
    ids=["another method", "another URL", "another token", "too old"],
)
def test_external_api_dpop_a_proof_for_something_else_is_refused(device, change):
    """A proof made for another method, URL or token, or too old, is refused."""
    assert _get(proof=device.proof(**change)).status_code == 401


@pytest.mark.usefixtures("bound")
def test_external_api_dpop_a_proof_of_another_key_is_refused():
    """A valid proof signed by another key than the token's is refused."""
    assert _get(proof=DeviceKey().proof()).status_code == 401


@pytest.mark.usefixtures("bound")
def test_external_api_dpop_a_bound_token_without_proof_is_refused(device):
    """Without a proof, or presented as Bearer, a bound token is refused."""
    assert _get().status_code == 401
    assert _get(scheme="Bearer", proof=device.proof()).status_code == 401


@pytest.mark.usefixtures("unbound")
def test_external_api_dpop_allowed_keeps_bearer_tokens(settings, device):
    """
    By default a plain Bearer token still works as before, and a refused client is told both
    schemes; DPoP with an unbound token does not work.
    """
    assert settings.EXTERNAL_API_DPOP == "allowed"
    assert _get(scheme="Bearer").status_code == 200
    refused = _get(proof=device.proof())
    assert refused.status_code == 401
    challenge = refused.headers["WWW-Authenticate"]
    assert challenge.startswith("Bearer") and "DPoP algs=" in challenge


@pytest.mark.usefixtures("unbound")
def test_external_api_dpop_required_refuses_bearer_tokens(settings):
    """`required` refuses every token without DPoP, and says DPoP is expected."""
    settings.EXTERNAL_API_DPOP = "required"
    response = _get(scheme="Bearer")
    assert response.status_code == 401
    assert response.headers["WWW-Authenticate"].startswith("DPoP ")


@pytest.mark.usefixtures("bound")
def test_external_api_dpop_off_ignores_the_dpop_scheme(settings, device):
    """`off` is the behaviour before DPoP: a DPoP header is not read."""
    settings.EXTERNAL_API_DPOP = "off"
    assert _get(proof=device.proof()).status_code == 401


def test_external_api_dpop_thumbprint_follows_rfc_7638():
    """The thumbprint of RFC 7638's example key."""
    jwk = {
        "kty": "RSA",
        "e": "AQAB",
        "n": "0vx7agoebGcQSuuPiLJXZptN9nndrQmbXEps2aiAFbWhM78LhWx4cbbfAAtVT86zwu1RK7aPFFxuhDR1L6tSoc_BJECPebWKRXjBZCiFV4n3oknjhMstn64tZ_2W-5JsGY4Hc5n9yBXArwl93lqt7_RN5w6Cf0h4QyQ5v-65YGjQR0_FDW2QvzqY368QQMicAtaSqzs8KJZgnYb9c7d0zgdAZHzu6qMQvRL5hajrn1n91CbOpbISD08qNLyrdkt-bFTWhAI4vMQFh6WeZu0fM4lFd2NcRwr3XPksINHaQ-G_xBniIqbw0Ls1jF44-csFCur-kEgU8awapJzKnqDKgw",
    }
    assert thumbprint(jwk) == "NzbLsXh8uDCcd-6MNwXF4W_7noWXFZAfHkxZsRGC9Xs"


def test_external_api_dpop_new_account_from_introspection(settings, device):
    """
    With account creation on, a DPoP-bound token creates the account from its introspection:
    the userinfo endpoint, which refuses such a token without a proof, is not called.
    """
    resource_server_backend_setup(settings)
    settings.OIDC_RS_CREATE_USER = True
    reload_urls()
    body = {
        "iss": "https://oidc.example.com",
        "aud": "some_client_id",
        "sub": "a-new-sub",
        "client_id": "some_service_provider",
        "scope": "openid groups",
        "active": True,
        "email": "new.person@example.org",
        "first_name": "New",
        "last_name": "Person",
        "name": "New Person",
        "cnf": {"jkt": thumbprint(device.jwk)},
    }
    with responses.RequestsMock() as rsps:
        rsps.add(responses.POST, "https://oidc.example.com/introspect", json=body)
        response = _get(proof=device.proof())

    assert response.status_code == 200, response.json()
    assert response.json()["email"] == "new.person@example.org"
