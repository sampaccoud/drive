"""
DPoP (RFC 9449) for the external API: the proof a client signs with its device key on each
request, checked against the key its access token is bound to (`cnf.jkt`).

A stolen DPoP-bound token is useless without the device key: each request carries a fresh
proof, signed by that key, for that method and URL, recently, once.
"""

import base64
import hashlib
import json
import time

from django.conf import settings
from django.core.cache import cache

import jwt
from rest_framework import exceptions

# The asymmetric algorithms RFC 9449 allows: never "none" nor an HMAC.
ALGORITHMS = ["ES256", "ES384", "ES512", "EdDSA", "PS256", "PS384", "PS512", "RS256", "RS384", "RS512"]
# The public members of each key type, in the order RFC 7638 hashes them.
THUMBPRINT_MEMBERS = {"EC": ("crv", "kty", "x", "y"), "OKP": ("crv", "kty", "x"), "RSA": ("e", "kty", "n")}
PRIVATE_MEMBERS = ("d", "p", "q", "dp", "dq", "qi", "k")


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def thumbprint(jwk: dict) -> str:
    """The RFC 7638 SHA-256 thumbprint of a public JWK."""
    members = THUMBPRINT_MEMBERS.get(jwk.get("kty"))
    if members is None or any(m not in jwk for m in members):
        raise exceptions.AuthenticationFailed("Invalid DPoP proof: unsupported key.")
    canonical = json.dumps({m: jwk[m] for m in members}, separators=(",", ":"), sort_keys=True)
    return _b64(hashlib.sha256(canonical.encode()).digest())


def _strip(url: str) -> str:
    """The URL without query nor fragment, as `htu` is compared (RFC 9449 §4.3)."""
    return url.split("#", 1)[0].split("?", 1)[0]


def verify_proof(proof: str | None, *, method: str, url: str, access_token: str) -> str:
    """
    Check a DPoP proof for a request to `method` `url` carrying `access_token`, and return the
    thumbprint of the key that signed it. Refuses (401) a missing, malformed, wrongly signed,
    stale, replayed proof, or one made for another request or another token.
    """
    if not proof:
        raise exceptions.AuthenticationFailed("A DPoP proof is required.")
    try:
        header = jwt.get_unverified_header(proof)
    except jwt.PyJWTError as err:
        raise exceptions.AuthenticationFailed("Invalid DPoP proof.") from err
    jwk = header.get("jwk")
    if (
        header.get("typ") != "dpop+jwt"
        or header.get("alg") not in ALGORITHMS
        or not isinstance(jwk, dict)
        or any(member in jwk for member in PRIVATE_MEMBERS)
    ):
        raise exceptions.AuthenticationFailed("Invalid DPoP proof header.")
    try:
        key = jwt.PyJWK(jwk, algorithm=header["alg"]).key
        claims = jwt.decode(
            proof,
            key,
            algorithms=[header["alg"]],
            options={"require": ["jti", "htm", "htu", "iat", "ath"], "verify_aud": False},
        )
    except jwt.PyJWTError as err:
        raise exceptions.AuthenticationFailed("Invalid DPoP proof signature.") from err

    if claims["htm"] != method.upper() or _strip(claims["htu"]) != _strip(url):
        raise exceptions.AuthenticationFailed("The DPoP proof is for another request.")
    max_age = settings.EXTERNAL_API_DPOP_PROOF_MAX_AGE
    if abs(time.time() - claims["iat"]) > max_age:
        raise exceptions.AuthenticationFailed("The DPoP proof is too old or from the future.")
    if claims["ath"] != _b64(hashlib.sha256(access_token.encode()).digest()):
        raise exceptions.AuthenticationFailed("The DPoP proof is for another token.")

    jkt = thumbprint(jwk)
    # Each proof is used once: its jti is kept as long as the proof would be accepted.
    seen = f"{jkt}:{claims['jti']}".encode()
    replay_key = f"dpop_jti_{hashlib.sha256(seen).hexdigest()}"
    if not cache.add(replay_key, 1, timeout=2 * max_age):
        raise exceptions.AuthenticationFailed("The DPoP proof was already used.")
    return jkt
