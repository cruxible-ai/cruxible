"""A principal's signed consent to one bearer credential minted in its name.

A credential acts as exactly one principal. Minting one in a principal's name
needs that principal's authority: either the request already acts as it, or
the principal signs this statement with its registered key. An admin token
alone never suffices, so no operator can mint a credential that authors as
someone else.
"""

from __future__ import annotations

import re
from typing import Literal, TypeAlias

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, field_validator, model_validator

from cruxible_client.contracts.canonical import canonical_bytes
from cruxible_client.contracts.principals import is_canonical_principal_id
from cruxible_client.contracts.temporal import format_datetime, parse_datetime
from cruxible_client.contracts.types import PrincipalAlgorithm, PrincipalRecord
from cruxible_client.contracts.webauthn import (
    WebAuthnAssertionEvidence,
    validate_p256_der_signature_b64url,
    verify_webauthn_es256_assertion,
    webauthn_challenge,
)

_ED25519_SIGNATURE_RE = re.compile(r"^[0-9a-f]{128}$")

#: How far a signed mint statement's ``issued_at`` may sit from the daemon's
#: clock. A statement is also single-use, so this bounds only how long a
#: captured, never-submitted statement stays usable.
RUNTIME_CREDENTIAL_PROOF_MAX_SKEW_SECONDS = 300

RuntimeCredentialPermissionMode = Literal["read_only", "governed_write", "graph_write", "admin"]


class RuntimeCredentialMintStatement(BaseModel):
    """Exactly the bytes a principal signs to consent to one credential."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["cruxible-runtime-credential-mint-v1"] = "cruxible-runtime-credential-mint-v1"
    instance_id: str = Field(min_length=1, max_length=256)
    principal_id: str
    permission_mode: RuntimeCredentialPermissionMode
    label: str = Field(min_length=1, max_length=256)
    # The exact string signed, never re-rendered: `format_datetime` UTC form.
    issued_at: str = Field(min_length=1, max_length=64)
    nonce: str = Field(min_length=16, max_length=128)

    @field_validator("principal_id")
    @classmethod
    def _principal_id(cls, value: str) -> str:
        if not is_canonical_principal_id(value):
            raise ValueError("principal_id must be a canonical lowercase identifier")
        return value

    @field_validator("issued_at")
    @classmethod
    def _issued_at(cls, value: str) -> str:
        parsed = parse_datetime(value)
        if parsed is None or format_datetime(parsed) != value:
            raise ValueError("issued_at must be a canonical UTC timestamp")
        return value


class RuntimeCredentialPrincipalProof(BaseModel):
    """Frozen v1 mint statement and the principal's Ed25519 signature over it."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    statement: RuntimeCredentialMintStatement
    signature: str = Field(pattern=r"^[0-9a-f]{128}$")


class RuntimeCredentialPrincipalProofV2(BaseModel):
    """Explicit-algorithm v2 principal consent envelope for credential mint/rotate."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["cruxible-runtime-credential-proof-v2"] = "cruxible-runtime-credential-proof-v2"
    statement: RuntimeCredentialMintStatement
    algorithm: PrincipalAlgorithm
    signature: str
    webauthn: WebAuthnAssertionEvidence | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )

    @model_validator(mode="after")
    def _validate_algorithm_payload(self) -> RuntimeCredentialPrincipalProofV2:
        if self.algorithm == "ed25519-v1":
            if not _ED25519_SIGNATURE_RE.fullmatch(self.signature):
                raise ValueError(
                    "ed25519-v1 runtime credential proof signature must be 64 bytes "
                    "of lowercase hex"
                )
            if self.webauthn is not None:
                raise ValueError(
                    "ed25519-v1 runtime credential proof must not carry webauthn evidence"
                )
        elif self.algorithm == "webauthn-es256-v1":
            if self.webauthn is None:
                raise ValueError(
                    "webauthn-es256-v1 runtime credential proof requires webauthn evidence"
                )
            validate_p256_der_signature_b64url(self.signature)
        return self


AnyRuntimeCredentialPrincipalProof: TypeAlias = (
    RuntimeCredentialPrincipalProofV2 | RuntimeCredentialPrincipalProof
)

_ANY_PROOF_ADAPTER: TypeAdapter[AnyRuntimeCredentialPrincipalProof] = TypeAdapter(
    AnyRuntimeCredentialPrincipalProof
)


def parse_runtime_credential_proof(payload: object) -> AnyRuntimeCredentialPrincipalProof:
    """Validate either a frozen v1 or explicit-algorithm v2 principal proof."""

    return _ANY_PROOF_ADAPTER.validate_python(payload)


def runtime_credential_mint_statement_bytes(statement: RuntimeCredentialMintStatement) -> bytes:
    """The canonical preimage; the tag inside it separates this signing domain."""

    return canonical_bytes(statement.model_dump(mode="json"))


def webauthn_runtime_credential_challenge(statement: RuntimeCredentialMintStatement) -> str:
    """Return the deterministic unpadded base64url WebAuthn challenge for a mint statement."""

    return webauthn_challenge(runtime_credential_mint_statement_bytes(statement))


def verify_runtime_credential_proof(
    proof: AnyRuntimeCredentialPrincipalProof,
    *,
    public_key: str | None = None,
    principal: PrincipalRecord | None = None,
) -> bool:
    """Verify a v1 or v2 principal proof against a registered principal or raw Ed25519 key."""

    statement_bytes = runtime_credential_mint_statement_bytes(proof.statement)
    if principal is not None:
        if public_key is not None and public_key != principal.public_key:
            return False
        if isinstance(proof, RuntimeCredentialPrincipalProof):
            if principal.algorithm != "ed25519-v1":
                return False
            return _verify_ed25519_proof(
                public_key=principal.public_key,
                signature=proof.signature,
                statement_bytes=statement_bytes,
            )
        if proof.algorithm != principal.algorithm:
            return False
        if proof.algorithm == "ed25519-v1":
            return _verify_ed25519_proof(
                public_key=principal.public_key,
                signature=proof.signature,
                statement_bytes=statement_bytes,
            )
        if proof.algorithm == "webauthn-es256-v1":
            if principal.webauthn is None or proof.webauthn is None:
                return False
            try:
                verify_webauthn_es256_assertion(
                    statement_bytes=statement_bytes,
                    signature_b64url=proof.signature,
                    evidence=proof.webauthn,
                    public_key_hex=principal.public_key,
                    binding=principal.webauthn,
                )
            except ValueError:
                return False
            return True
        return False

    if public_key is None:
        return False
    if isinstance(proof, RuntimeCredentialPrincipalProof):
        return _verify_ed25519_proof(
            public_key=public_key,
            signature=proof.signature,
            statement_bytes=statement_bytes,
        )
    if proof.algorithm == "ed25519-v1":
        return _verify_ed25519_proof(
            public_key=public_key,
            signature=proof.signature,
            statement_bytes=statement_bytes,
        )
    # WebAuthn ES256 verification requires the governed PrincipalRecord (rp_id, origin, credential).
    return False


def _verify_ed25519_proof(
    *,
    public_key: str,
    signature: str,
    statement_bytes: bytes,
) -> bool:
    try:
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(public_key)).verify(
            bytes.fromhex(signature),
            statement_bytes,
        )
    except (InvalidSignature, ValueError):
        return False
    return True


__all__ = [
    "AnyRuntimeCredentialPrincipalProof",
    "RUNTIME_CREDENTIAL_PROOF_MAX_SKEW_SECONDS",
    "RuntimeCredentialMintStatement",
    "RuntimeCredentialPermissionMode",
    "RuntimeCredentialPrincipalProof",
    "RuntimeCredentialPrincipalProofV2",
    "parse_runtime_credential_proof",
    "runtime_credential_mint_statement_bytes",
    "verify_runtime_credential_proof",
    "webauthn_runtime_credential_challenge",
]
