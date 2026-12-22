"""Offline-verifiable WebAuthn ES256 (P-256) types and assertion verification.

Implements W3C WebAuthn Level 2/3 authentication assertion verification using
``cryptography`` ECDSA over NIST P-256 (``SECP256R1``) and SHA-256, anchored
solely to governed ``PrincipalRecord`` data (public key, ``rp_id``, ``origin``,
``credential_id``, and ``require_user_verification``) with zero external or
Cloud custody keys required.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
from typing import Final
from urllib.parse import urlsplit

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import (
    decode_dss_signature,
    encode_dss_signature,
)
from pydantic import BaseModel, ConfigDict, field_validator, model_validator

P256_UNCOMPRESSED_PUBLIC_KEY_BYTES: Final = 65
_P256_PUBLIC_KEY_HEX_RE: Final = re.compile(r"^04[0-9a-f]{128}$")
_B64URL_RE: Final = re.compile(r"^[A-Za-z0-9_-]+$")
_RP_ID_RE: Final = re.compile(
    r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*$"
)
_ALGORITHM_ID_RE: Final = re.compile(r"^[a-z0-9][a-z0-9._+-]{0,63}$")

_MIN_AUTHENTICATOR_DATA_BYTES: Final = 37
_MAX_AUTHENTICATOR_DATA_BYTES: Final = 16_384
_MAX_CLIENT_DATA_JSON_BYTES: Final = 16_384
_MAX_CREDENTIAL_ID_BYTES: Final = 1023
_MAX_P256_DER_SIGNATURE_BYTES: Final = 128

# W3C WebAuthn §6.1 authenticatorData flag bitmasks.
_FLAG_UP: Final = 0x01  # User Present
_FLAG_UV: Final = 0x04  # User Verified
_FLAG_BE: Final = 0x08  # Backup Eligibility
_FLAG_BS: Final = 0x10  # Backup State
_FLAG_AT: Final = 0x40  # Attested Credential Data included
_FLAG_ED: Final = 0x80  # Extension Data included


class _StrictWebAuthnModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


def b64url_encode(data: bytes) -> str:
    """Encode raw bytes as canonical unpadded RFC 4648 §5 base64url ASCII."""

    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def b64url_decode_strict(
    value: str,
    *,
    label: str,
    min_bytes: int = 1,
    max_bytes: int = 16_384,
) -> bytes:
    """Decode canonical unpadded base64url bytes, rejecting padding or non-canonical bits."""

    if not isinstance(value, str) or not value or _B64URL_RE.fullmatch(value) is None:
        raise ValueError(f"{label} must be canonical unpadded base64url")
    if len(value) % 4 == 1:
        raise ValueError(f"{label} has an invalid base64url length")
    padded = value + ("=" * ((4 - (len(value) % 4)) % 4))
    try:
        decoded = base64.urlsafe_b64decode(padded.encode("ascii"))
    except ValueError as exc:
        raise ValueError(f"{label} is not valid base64url") from exc
    if b64url_encode(decoded) != value:
        raise ValueError(f"{label} is not in canonical unpadded base64url form")
    if len(decoded) < min_bytes or len(decoded) > max_bytes:
        raise ValueError(
            f"{label} decoded length must be between {min_bytes} and {max_bytes} bytes"
        )
    return decoded


def validate_algorithm_identifier(value: str) -> str:
    """Validate a canonical lowercase signature algorithm identifier."""

    if _ALGORITHM_ID_RE.fullmatch(value) is None:
        raise ValueError("algorithm must be a 1-64 char lowercase identifier using [a-z0-9._+-]")
    return value


def validate_p256_public_key_hex(value: str) -> str:
    """Validate a 65-byte uncompressed SEC 1 P-256 public key as 130 lowercase hex chars."""

    if _P256_PUBLIC_KEY_HEX_RE.fullmatch(value) is None:
        raise ValueError(
            "public_key for webauthn-es256-v1 must be a 65-byte uncompressed P-256 "
            "SEC 1 point (130 lowercase hex characters starting with '04')"
        )
    raw = bytes.fromhex(value)
    try:
        ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), raw)
    except ValueError as exc:
        raise ValueError("public_key is not a valid point on NIST P-256 (SECP256R1)") from exc
    return value


def p256_public_key_hex_from_public_key(key: ec.EllipticCurvePublicKey) -> str:
    """Serialize a NIST P-256 ``EllipticCurvePublicKey`` to canonical uncompressed hex."""

    if not isinstance(key.curve, ec.SECP256R1):
        raise ValueError("WebAuthn ES256 requires a NIST P-256 (SECP256R1) public key")
    raw = key.public_bytes(
        encoding=serialization.Encoding.X962,
        format=serialization.PublicFormat.UncompressedPoint,
    )
    return validate_p256_public_key_hex(raw.hex())


def p256_public_key_hex_from_spki(spki_der: bytes) -> str:
    """Convert an X.509 SubjectPublicKeyInfo DER P-256 key (browser ``getPublicKey()``) to hex."""

    try:
        loaded = serialization.load_der_public_key(spki_der)
    except (TypeError, ValueError) as exc:
        raise ValueError("SPKI DER bytes are not a valid public key") from exc
    if not isinstance(loaded, ec.EllipticCurvePublicKey):
        raise ValueError("SPKI DER key must be an elliptic-curve public key")
    return p256_public_key_hex_from_public_key(loaded)


def validate_rp_id(value: str) -> str:
    """Validate a canonical lowercase WebAuthn relying-party DNS hostname."""

    if not value or len(value) > 253 or _RP_ID_RE.fullmatch(value) is None:
        raise ValueError(
            "rp_id must be a canonical lowercase DNS hostname (e.g. 'app.cruxible.ai')"
        )
    return value


def validate_webauthn_origin(origin: str, *, rp_id: str) -> str:
    """Validate a canonical RFC 6454 WebAuthn origin matching ``rp_id``."""

    validate_rp_id(rp_id)
    if not origin or origin != origin.strip() or origin.endswith("/"):
        raise ValueError("WebAuthn origin must be a canonical origin without trailing slash")
    parsed = urlsplit(origin)
    if parsed.path or parsed.query or parsed.fragment:
        raise ValueError("WebAuthn origin must not contain a path, query, or fragment")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("WebAuthn origin must not contain userinfo")
    scheme = parsed.scheme
    host = parsed.hostname
    if host is None or _RP_ID_RE.fullmatch(host) is None:
        raise ValueError("WebAuthn origin host must be a canonical lowercase DNS hostname")
    if scheme == "https":
        default_port = 443
    elif scheme == "http" and host == "localhost":
        default_port = 80
    else:
        raise ValueError("WebAuthn origin must use 'https' (or 'http' for localhost only)")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("WebAuthn origin port is invalid") from exc
    if port is not None:
        if port < 1 or port > 65535 or port == default_port:
            raise ValueError("WebAuthn origin port must be explicit non-default 1..65535")
        canonical = f"{scheme}://{host}:{port}"
    else:
        canonical = f"{scheme}://{host}"
    if origin != canonical:
        raise ValueError(f"WebAuthn origin must be canonical ({canonical!r})")
    if host != rp_id and not host.endswith(f".{rp_id}"):
        raise ValueError(
            f"WebAuthn origin host {host!r} is not equal to or a subdomain of rp_id {rp_id!r}"
        )
    return origin


def validate_p256_der_signature_b64url(value: str, *, require_low_s: bool = False) -> bytes:
    """Validate canonical unpadded base64url encoding of a strict ASN.1 DER P-256 signature."""

    raw = b64url_decode_strict(
        value,
        label="WebAuthn ES256 signature",
        min_bytes=8,
        max_bytes=_MAX_P256_DER_SIGNATURE_BYTES,
    )
    try:
        r, s = decode_dss_signature(raw)
    except ValueError as exc:
        raise ValueError("WebAuthn ES256 signature is not valid ASN.1 DER ECDSA") from exc
    if r <= 0 or s <= 0:
        raise ValueError("WebAuthn ES256 signature components must be positive")
    if require_low_s and s > ec.SECP256R1().group_order // 2:
        raise ValueError("New WebAuthn ES256 approvals require a canonical low-S signature")
    if encode_dss_signature(r, s) != raw:
        raise ValueError("WebAuthn ES256 signature must be strictly canonical ASN.1 DER")
    return raw


def webauthn_challenge(statement_bytes: bytes) -> str:
    """Compute the deterministic unpadded base64url WebAuthn challenge for canonical bytes."""

    return b64url_encode(hashlib.sha256(statement_bytes).digest())


class WebAuthnCredentialBinding(_StrictWebAuthnModel):
    """Governed WebAuthn credential anchors pinned on a ``webauthn-es256-v1`` principal."""

    rp_id: str
    origin: str
    credential_id: str
    require_user_verification: bool = True

    @field_validator("rp_id")
    @classmethod
    def _rp_id(cls, value: str) -> str:
        return validate_rp_id(value)

    @field_validator("credential_id")
    @classmethod
    def _credential_id(cls, value: str) -> str:
        b64url_decode_strict(
            value,
            label="WebAuthn credential_id",
            min_bytes=1,
            max_bytes=_MAX_CREDENTIAL_ID_BYTES,
        )
        return value

    @model_validator(mode="after")
    def _origin_matches_rp(self) -> WebAuthnCredentialBinding:
        validate_webauthn_origin(self.origin, rp_id=self.rp_id)
        return self


class WebAuthnAssertionEvidence(_StrictWebAuthnModel):
    """Offline-verifiable WebAuthn assertion payloads carried in a v2 envelope."""

    credential_id: str
    authenticator_data: str
    client_data_json: str

    @field_validator("credential_id")
    @classmethod
    def _credential_id(cls, value: str) -> str:
        b64url_decode_strict(
            value,
            label="WebAuthn credential_id",
            min_bytes=1,
            max_bytes=_MAX_CREDENTIAL_ID_BYTES,
        )
        return value

    @field_validator("authenticator_data")
    @classmethod
    def _authenticator_data(cls, value: str) -> str:
        b64url_decode_strict(
            value,
            label="WebAuthn authenticator_data",
            min_bytes=_MIN_AUTHENTICATOR_DATA_BYTES,
            max_bytes=_MAX_AUTHENTICATOR_DATA_BYTES,
        )
        return value

    @field_validator("client_data_json")
    @classmethod
    def _client_data_json(cls, value: str) -> str:
        b64url_decode_strict(
            value,
            label="WebAuthn client_data_json",
            min_bytes=2,
            max_bytes=_MAX_CLIENT_DATA_JSON_BYTES,
        )
        return value


def verify_webauthn_es256_assertion(
    *,
    statement_bytes: bytes,
    signature_b64url: str,
    evidence: WebAuthnAssertionEvidence,
    public_key_hex: str,
    binding: WebAuthnCredentialBinding,
    require_low_s: bool = False,
) -> None:
    """Verify a WebAuthn ES256 assertion completely offline against governed principal anchors.

    Raises ``ValueError`` with a specific diagnostic on any verification failure.
    """

    if (
        not isinstance(evidence.credential_id, str)
        or not evidence.credential_id.isascii()
        or not hmac.compare_digest(evidence.credential_id, binding.credential_id)
    ):
        raise ValueError("WebAuthn credential_id differs from the governed principal credential")

    auth_data = b64url_decode_strict(
        evidence.authenticator_data,
        label="WebAuthn authenticator_data",
        min_bytes=_MIN_AUTHENTICATOR_DATA_BYTES,
        max_bytes=_MAX_AUTHENTICATOR_DATA_BYTES,
    )
    expected_rp_id_hash = hashlib.sha256(binding.rp_id.encode("ascii")).digest()
    if not hmac.compare_digest(auth_data[:32], expected_rp_id_hash):
        raise ValueError("WebAuthn authenticatorData rpIdHash differs from the governed rp_id")

    flags = auth_data[32]
    if not (flags & _FLAG_UP):
        raise ValueError("WebAuthn assertion requires the User Present (UP) flag")
    if binding.require_user_verification and not (flags & _FLAG_UV):
        raise ValueError("WebAuthn assertion requires the User Verified (UV) flag")
    if flags & _FLAG_AT:
        raise ValueError("WebAuthn assertion must not include attested credential data (AT)")
    if (flags & _FLAG_BS) and not (flags & _FLAG_BE):
        raise ValueError(
            "WebAuthn authenticatorData sets Backup State (BS) without Backup Eligibility (BE)"
        )
    has_extensions = bool(flags & _FLAG_ED)
    if not has_extensions and len(auth_data) != _MIN_AUTHENTICATOR_DATA_BYTES:
        raise ValueError("WebAuthn authenticatorData has unexpected trailing bytes without ED flag")
    if has_extensions and len(auth_data) <= _MIN_AUTHENTICATOR_DATA_BYTES:
        raise ValueError("WebAuthn authenticatorData sets ED flag without extension bytes")

    client_data_raw = b64url_decode_strict(
        evidence.client_data_json,
        label="WebAuthn client_data_json",
        min_bytes=2,
        max_bytes=_MAX_CLIENT_DATA_JSON_BYTES,
    )
    try:
        client_data = json.loads(client_data_raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, TypeError, RecursionError) as exc:
        raise ValueError("WebAuthn clientDataJSON is not valid UTF-8 JSON") from exc
    if not isinstance(client_data, dict):
        raise ValueError("WebAuthn clientDataJSON must be a JSON object")

    if client_data.get("type") != "webauthn.get":
        raise ValueError("WebAuthn clientDataJSON.type must be 'webauthn.get'")
    origin = client_data.get("origin")
    if (
        not isinstance(origin, str)
        or not origin.isascii()
        or not hmac.compare_digest(origin, binding.origin)
    ):
        raise ValueError(
            "WebAuthn clientDataJSON.origin differs from the governed principal origin"
        )
    challenge = client_data.get("challenge")
    expected_challenge = webauthn_challenge(statement_bytes)
    if (
        not isinstance(challenge, str)
        or not challenge.isascii()
        or not hmac.compare_digest(challenge, expected_challenge)
    ):
        raise ValueError("WebAuthn clientDataJSON.challenge does not match the signed statement")
    if "crossOrigin" in client_data and client_data["crossOrigin"] is not False:
        raise ValueError("WebAuthn cross-origin assertions are forbidden")
    if "topOrigin" in client_data:
        raise ValueError("WebAuthn topOrigin assertions are forbidden")

    signature_der = validate_p256_der_signature_b64url(
        signature_b64url, require_low_s=require_low_s
    )
    validate_p256_public_key_hex(public_key_hex)
    public_key = ec.EllipticCurvePublicKey.from_encoded_point(
        ec.SECP256R1(), bytes.fromhex(public_key_hex)
    )
    signed_data = auth_data + hashlib.sha256(client_data_raw).digest()
    try:
        public_key.verify(signature_der, signed_data, ec.ECDSA(hashes.SHA256()))
    except InvalidSignature as exc:
        raise ValueError("WebAuthn ES256 signature does not verify") from exc


__all__ = [
    "P256_UNCOMPRESSED_PUBLIC_KEY_BYTES",
    "WebAuthnAssertionEvidence",
    "WebAuthnCredentialBinding",
    "b64url_decode_strict",
    "b64url_encode",
    "p256_public_key_hex_from_public_key",
    "p256_public_key_hex_from_spki",
    "validate_algorithm_identifier",
    "validate_p256_der_signature_b64url",
    "validate_p256_public_key_hex",
    "validate_rp_id",
    "validate_webauthn_origin",
    "verify_webauthn_es256_assertion",
    "webauthn_challenge",
]
