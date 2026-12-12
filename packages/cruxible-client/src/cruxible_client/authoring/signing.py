"""Client-held approval signer seam; this module never belongs on a server request."""

from __future__ import annotations

import os
import secrets
import stat
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from cruxible_client.contracts.attestations import (
    AnyApprovalAttestation,
    ApprovalAttestation,
    ApprovalAttestationV2,
    ApprovalStatement,
    approval_statement_bytes,
)
from cruxible_client.contracts.errors import SigningKeyError
from cruxible_client.contracts.runtime_credentials import (
    RuntimeCredentialMintStatement,
    RuntimeCredentialPermissionMode,
    RuntimeCredentialPrincipalProof,
    RuntimeCredentialPrincipalProofV2,
    runtime_credential_mint_statement_bytes,
)
from cruxible_client.contracts.temporal import format_datetime, utc_now


def _resolved(path: Path) -> Path:
    return path.expanduser().resolve(strict=False)


def _is_within(candidate: Path, root: Path) -> bool:
    return candidate == root or root in candidate.parents


def assert_outside_roots(path: Path, forbidden_roots: Sequence[Path]) -> None:
    """Refuse client key custody inside a workspace or managed instance."""

    resolved = _resolved(path)
    for raw_root in forbidden_roots:
        root = _resolved(raw_root)
        if _is_within(resolved, root):
            raise SigningKeyError(
                "client approval/recovery keys must remain outside workspaces and "
                "managed Cruxible instance storage; "
                f"custody path={str(resolved)!r}, forbidden root={str(root)!r}"
            )


class ApprovalSigner(Protocol):
    """Algorithm seam for a client that can sign one frozen approval statement."""

    @property
    def signer_id(self) -> str: ...

    @property
    def public_key(self) -> str: ...

    def sign(self, statement: ApprovalStatement) -> AnyApprovalAttestation: ...


@dataclass(frozen=True)
class LocalEd25519ApprovalSigner:
    """A local-file signer whose private path cannot enter a Pydantic wire model."""

    signer_id: str
    private_key_path: Path
    public_key: str

    @classmethod
    def open(
        cls,
        *,
        signer_id: str,
        private_key_path: Path,
        expected_public_key: str,
        forbidden_roots: Sequence[Path],
    ) -> LocalEd25519ApprovalSigner:
        """Validate custody and key identity without retaining private bytes."""

        assert_outside_roots(private_key_path, forbidden_roots)
        private_key = _load_private_key(private_key_path)
        public_key = private_key.public_key().public_bytes_raw().hex()
        if public_key != expected_public_key:
            raise SigningKeyError(
                "local approval key does not match the principal at the signing semantic root"
            )
        return cls(
            signer_id=signer_id,
            private_key_path=private_key_path.resolve(strict=True),
            public_key=public_key,
        )

    @classmethod
    def from_key(
        cls, *, signer_id: str, private_key_path: Path, forbidden_roots: Sequence[Path]
    ) -> LocalEd25519ApprovalSigner:
        """Open a signer from its key alone: custody is checked, the registry is not read.

        Its ``public_key`` is the key file's own. The approval that uses it
        checks that key against the signer's principal record in the daemon's
        challenge, and refuses a key the instance does not hold for it.
        """

        assert_outside_roots(private_key_path, forbidden_roots)
        private_key = _load_private_key(private_key_path)
        return cls(
            signer_id=signer_id,
            private_key_path=private_key_path.resolve(strict=True),
            public_key=private_key.public_key().public_bytes_raw().hex(),
        )

    def sign(self, statement: ApprovalStatement) -> ApprovalAttestation:
        if statement.signer_id != self.signer_id:
            raise SigningKeyError("approval statement names a different signer")
        private_key = _load_private_key(self.private_key_path)
        if private_key.public_key().public_bytes_raw().hex() != self.public_key:
            raise SigningKeyError("approval key changed after signer initialization")
        signature = private_key.sign(approval_statement_bytes(statement)).hex()
        return ApprovalAttestation(**statement.model_dump(mode="json"), sig=signature)

    def sign_v2(self, statement: ApprovalStatement) -> ApprovalAttestationV2:
        """Sign one approval statement into the explicit-algorithm v2 Ed25519 envelope."""

        if statement.signer_id != self.signer_id:
            raise SigningKeyError("approval statement names a different signer")
        private_key = _load_private_key(self.private_key_path)
        if private_key.public_key().public_bytes_raw().hex() != self.public_key:
            raise SigningKeyError("approval key changed after signer initialization")
        signature = private_key.sign(approval_statement_bytes(statement)).hex()
        return ApprovalAttestationV2(
            signer_id=statement.signer_id,
            signing_semantic_root=statement.signing_semantic_root,
            payload_digest=statement.payload_digest,
            algorithm="ed25519-v1",
            signature=signature,
        )


def sign_runtime_credential_mint(
    *,
    instance_id: str,
    principal_id: str,
    permission_mode: RuntimeCredentialPermissionMode,
    label: str,
    private_key_path: Path,
    forbidden_roots: Sequence[Path],
) -> RuntimeCredentialPrincipalProof:
    """Sign one single-use consent to a credential minted in this principal's name.

    The daemon verifies the signature against the principal's registered key,
    checks ``issued_at`` against its own clock, and refuses a replayed statement.
    """

    assert_outside_roots(private_key_path, forbidden_roots)
    private_key = _load_private_key(private_key_path)
    issued_at = format_datetime(utc_now())
    assert issued_at is not None
    statement = RuntimeCredentialMintStatement(
        instance_id=instance_id,
        principal_id=principal_id,
        permission_mode=permission_mode,
        label=label,
        issued_at=issued_at,
        nonce=secrets.token_hex(16),
    )
    signature = private_key.sign(runtime_credential_mint_statement_bytes(statement)).hex()
    return RuntimeCredentialPrincipalProof(statement=statement, signature=signature)


def sign_runtime_credential_mint_v2(
    *,
    instance_id: str,
    principal_id: str,
    permission_mode: RuntimeCredentialPermissionMode,
    label: str,
    private_key_path: Path,
    forbidden_roots: Sequence[Path],
) -> RuntimeCredentialPrincipalProofV2:
    """Sign one single-use credential mint consent into a v2 Ed25519 envelope."""

    v1 = sign_runtime_credential_mint(
        instance_id=instance_id,
        principal_id=principal_id,
        permission_mode=permission_mode,
        label=label,
        private_key_path=private_key_path,
        forbidden_roots=forbidden_roots,
    )
    return RuntimeCredentialPrincipalProofV2(
        statement=v1.statement,
        algorithm="ed25519-v1",
        signature=v1.signature,
    )


def _load_private_key(
    path: Path,
    *,
    label: str = "client approval key",
    ed25519_message: str = "Cruxible approval requires an Ed25519 client key",
) -> Ed25519PrivateKey:
    """Read a nonsymlink 0600 OpenSSH key through a no-follow descriptor.

    ``label`` names the key in every refusal; ``ed25519_message`` refuses a
    key of another algorithm.
    """

    if path.parent.is_symlink() or path.is_symlink() or not path.is_file():
        raise SigningKeyError(f"{label} must be a regular nonsymlink file")
    parent_mode = stat.S_IMODE(path.parent.stat().st_mode)
    if parent_mode & 0o077:
        raise SigningKeyError(f"{label} directory permissions must exclude group/world access")
    metadata = path.stat()
    # A path can become a FIFO after the pre-open check. Never wait for its writer.
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    descriptor: int | None = None
    try:
        descriptor = os.open(path, flags)
        opened = os.fstat(descriptor)
        if not stat.S_ISREG(opened.st_mode) or stat.S_IMODE(opened.st_mode) & 0o077:
            raise SigningKeyError(f"{label} permissions must exclude group/world access")
        if opened.st_dev != metadata.st_dev or opened.st_ino != metadata.st_ino:
            raise SigningKeyError(f"{label} changed while it was opened")
        content = bytearray()
        while chunk := os.read(descriptor, 64 * 1024):
            content.extend(chunk)
    except OSError as exc:
        raise SigningKeyError(f"{label} is missing or unreadable") from exc
    finally:
        if descriptor is not None:
            os.close(descriptor)
    try:
        private_key = serialization.load_ssh_private_key(bytes(content), password=None)
    except (TypeError, ValueError) as exc:
        raise SigningKeyError(f"{label} is not an unencrypted OpenSSH key") from exc
    finally:
        for index in range(len(content)):
            content[index] = 0
    if not isinstance(private_key, Ed25519PrivateKey):
        raise SigningKeyError(ed25519_message)
    return private_key


__all__ = [
    "ApprovalSigner",
    "LocalEd25519ApprovalSigner",
    "sign_runtime_credential_mint",
    "sign_runtime_credential_mint_v2",
]
