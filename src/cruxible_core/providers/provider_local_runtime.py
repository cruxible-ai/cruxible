"""Daemon-local Provider binding, custody, budget, and invocation driver."""

from __future__ import annotations

import base64
import contextlib
import csv
import errno
import fcntl
import hashlib
import json
import os
import re
import secrets as py_secrets
import select
import selectors
import signal
import stat
import subprocess
import tempfile
import threading
import time
import unicodedata
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import Context
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, Literal, Protocol, cast

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from cruxible_client.contracts._provider_shared import (
    ProviderCasSourcePin,
    ProviderCasWheelPin,
    cas_wheel_environment_pin_key,
    cas_wheel_materialization_pin_digest,
)
from cruxible_client.contracts.canonical import (
    Sha256Value,
    canonical_bytes,
    normalize_ledger_path,
)
from cruxible_client.contracts.procedure_runtime_policy import ProcedureRuntimePolicy
from cruxible_client.contracts.procedures.models import ProcedureBudget, ProcedureHardCaps
from cruxible_client.contracts.provider_execution import (
    ProviderBudgetTranslation,
    ProviderEgressObservation,
    ProviderExternalOccurrencePlan,
    ProviderSecretBindingIdentity,
    ProviderSecretReference,
    ProviderSecretResolutionPlan,
    VerifiedProviderBinding,
    provider_secret_binding_identity_digest,
)
from cruxible_client.contracts.provider_operations import operation_signature_digest
from cruxible_client.contracts.provider_registration import DeclaredOperation
from cruxible_client.contracts.providers import (
    AcceptedProvider,
    PackageRuntimeProvider,
    is_package_runtime_provider,
    is_runtime_provider,
)
from cruxible_core.providers.provider_process_leases import (
    ProviderDescendantProcessV1,
    ProviderLocalRuntimeRefused,
    ProviderProcessLeaseStore,
    descendant_is_live,
    kill_descendants,
    snapshot_provider_descendants,
)
from cruxible_core.providers.provider_runtime_contract import (
    MAX_PROVIDER_SECRET_BUNDLE_BYTES,
    PROVIDER_RUNTIME_DYNAMIC_ENDPOINT_FORMS,
    ProviderRuntimeBudgets,
    ProviderRuntimeResultEnvelope,
    ProviderRuntimeRunContext,
    ProviderRuntimeSecretChannelSpec,
    ProviderRuntimeSecretRef,
    ProviderRuntimeWireError,
    parse_provider_runtime_result,
    require_supported_protocol,
)
from cruxible_core.providers.runtime_binary_layout import verify_shared_runtime_binary_layout
from cruxible_core.runtime.execution_policy import (
    enforce_customer_code_execution_supported,
    hosted_build_class,
    hosted_server_profile,
    refuse_hosted_local_code,
)

_READ_CHUNK = 65_536
AllowedProviderBuildKey = tuple[str, str, str, str]


def provider_build_identity_tuple(provider: object) -> AllowedProviderBuildKey | None:
    """Return exact ``(package, version, wheel_sha256, lock_sha256)`` for a packaged Provider."""

    if not is_runtime_provider(provider):
        return None
    local_env = provider.runtime_artifact.local_env
    if local_env is None:
        return None
    dist = provider.runtime_artifact.distribution
    return (dist.name, dist.version, dist.sha256, local_env.lock_sha256)


def require_provider_build_allowed_for_runtime(
    provider: object,
    allowed_provider_builds: frozenset[AllowedProviderBuildKey] | None,
) -> None:
    """Enforce daemon ``allowed_provider_builds`` fail-closed at admission and bind."""

    if allowed_provider_builds is None:
        return
    key = provider_build_identity_tuple(provider)
    if key is not None and key in allowed_provider_builds:
        return
    if key is None:
        raise ProviderLocalRuntimeRefused(
            "provider_build_not_allowed",
            "provider build lacks exact distribution and lock identity required by "
            "allowed_provider_builds",
        )
    package, version, wheel_sha256, lock_sha256 = key
    raise ProviderLocalRuntimeRefused(
        "provider_build_not_allowed",
        f"provider build {package}=={version} (wheel {wheel_sha256[:19]}, "
        f"lock {lock_sha256[:19]}) is not permitted by daemon allowed_provider_builds",
        details={
            "package": package,
            "version": version,
            "wheel_sha256": wheel_sha256,
            "lock_sha256": lock_sha256,
        },
    )


def _sha256(content: bytes) -> str:
    return "sha256:" + hashlib.sha256(content).hexdigest()


class ProviderMaterializationSealFileV2(BaseModel):
    """One normalized environment-relative byte commitment read from a v2 seal."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    path: str
    sha256: str

    @field_validator("path")
    @classmethod
    def _path(cls, value: str) -> str:
        try:
            normalized = normalize_ledger_path(value)
        except Exception as exc:
            raise ValueError("seal file path must be normalized and environment-relative") from exc
        if normalized != value:
            raise ValueError("seal file path must already be normalized")
        return value

    @field_validator("sha256")
    @classmethod
    def _digest(cls, value: str) -> str:
        Sha256Value.from_tagged(value)
        return value


class ProviderMaterializationSealV2(BaseModel):
    """Provider-repository-produced file manifest consumed by the core binder."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["cruxible.provider.seal.v2"]
    materialization_digest: str
    lock_sha256: str
    installed_distributions: dict[str, str]
    files: tuple[ProviderMaterializationSealFileV2, ...]

    @field_validator("materialization_digest", "lock_sha256")
    @classmethod
    def _digest(cls, value: str) -> str:
        Sha256Value.from_tagged(value)
        return value

    @model_validator(mode="after")
    def _files(self) -> "ProviderMaterializationSealV2":
        ordered = tuple(sorted(self.files, key=lambda item: item.path.encode("utf-8")))
        if self.files != ordered or len({item.path for item in self.files}) != len(self.files):
            raise ValueError("seal files must be byte-sorted and unique")
        return self


@dataclass(frozen=True)
class LocalProviderDeploymentV1:
    """Operator-owned paths whose bytes must reproduce an accepted local pin."""

    deployment_digest: str
    distribution_path: Path
    lock_path: Path
    environment_path: Path
    environment_manifest_path: Path
    environment_pin_key: str
    interpreter_path: Path
    provider_runtime_version: str
    installation_verification: ProviderInstallationVerification | None = None


class ProviderMaterializationLinkV3(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    path: str
    target: str

    @field_validator("path")
    @classmethod
    def _path(cls, value: str) -> str:
        return ProviderMaterializationSealFileV2._path(value)

    @field_validator("target")
    @classmethod
    def _target(cls, value: str) -> str:
        if not value or Path(value).is_absolute() or "\\" in value or "\x00" in value:
            raise ValueError("installation links must be relative")
        return value


_RUNTIME_DOMAIN_TAG = "cruxible.provider.runtime.v1"
_RUNTIME_DIR_MODE = 0o500
_RUNTIME_INTERPRETER_MODE = 0o500
_RUNTIME_LIBRARY_MODE = 0o400
_MAX_SYMLINK_HOPS = 40


def _runtime_domain_digest(domain_tag: str, preimage: Mapping[str, object]) -> str:
    hasher = hashlib.sha256()
    hasher.update(domain_tag.encode("utf-8"))
    hasher.update(b"\x00")
    hasher.update(canonical_bytes(preimage))
    return f"sha256:{hasher.hexdigest()}"


class ProviderSharedRuntimePinV1(BaseModel):
    """Per-environment commitment binding one venv symlink to a shared runtime."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    digest: str
    interpreter: str
    link_path: str
    target: str
    files: tuple[ProviderMaterializationSealFileV2, ...]
    links: tuple[ProviderMaterializationLinkV3, ...]

    @field_validator("digest")
    @classmethod
    def _digest(cls, value: str) -> str:
        Sha256Value.from_tagged(value)
        return value

    @field_validator("interpreter", "link_path")
    @classmethod
    def _rel_path(cls, value: str) -> str:
        return ProviderMaterializationSealFileV2._path(value)

    @field_validator("target")
    @classmethod
    def _target(cls, value: str) -> str:
        return ProviderMaterializationLinkV3._target(value)

    @model_validator(mode="after")
    def _inventory(self) -> ProviderSharedRuntimePinV1:
        file_paths = tuple(item.path for item in self.files)
        if file_paths != tuple(sorted(set(file_paths), key=str.encode)):
            raise ValueError("shared runtime files must be byte-sorted and unique")
        link_paths = tuple(item.path for item in self.links)
        if link_paths != tuple(sorted(set(link_paths), key=str.encode)) or set(
            link_paths
        ).intersection(file_paths):
            raise ValueError("shared runtime links must be sorted, unique and separate from files")
        if self.interpreter not in file_paths:
            raise ValueError("shared runtime interpreter must appear in runtime files")
        expected = _runtime_domain_digest(
            _RUNTIME_DOMAIN_TAG,
            {
                "interpreter": self.interpreter,
                "files": [item.model_dump(mode="json") for item in self.files],
                "links": [item.model_dump(mode="json") for item in self.links],
            },
        )
        if self.digest != expected:
            raise ValueError("shared runtime digest does not match runtime inventory")
        return self

    @property
    def dirname(self) -> str:
        return self.digest.replace(":", "-")


class ProviderMaterializationSealV3(ProviderMaterializationSealV2):
    """Whole-installation inventory, checked at preparation rather than invocation."""

    tag: Literal["cruxible.provider.seal.v3"]  # type: ignore[assignment]
    links: tuple[ProviderMaterializationLinkV3, ...]

    @model_validator(mode="after")
    def _links(self) -> ProviderMaterializationSealV3:
        paths = tuple(item.path for item in self.links)
        if paths != tuple(sorted(set(paths), key=str.encode)) or set(paths).intersection(
            item.path for item in self.files
        ):
            raise ValueError("installation links must be sorted, unique and separate from files")
        return self


class ProviderMaterializationSealV4(ProviderMaterializationSealV3):
    """Whole-installation inventory with one pinned external shared runtime symlink."""

    tag: Literal["cruxible.provider.seal.v4"]  # type: ignore[assignment]
    runtime: ProviderSharedRuntimePinV1

    @model_validator(mode="after")
    def _runtime_disjoint(self) -> ProviderMaterializationSealV4:
        if self.runtime.link_path in {item.path for item in self.files} or (
            self.runtime.link_path in {item.path for item in self.links}
        ):
            raise ValueError("runtime link_path must be disjoint from seal files and links")
        return self


class ProviderInstallationVerificationV1(BaseModel):
    """Daemon-owned installation result; not evidence of per-call filesystem scanning.

    Managed updates create new environments. Manual edits require explicit
    re-verification. Keeping this record in operational configuration preserves
    that contract across daemon restarts without rehashing installed files.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["cruxible-provider-installation-verification-v1"] = (
        "cruxible-provider-installation-verification-v1"
    )
    deployment_identity_digest: str
    distribution_digest: str
    lock_digest: str
    materialization_digest: str
    environment_manifest_digest: str
    provider_runtime_version: str
    entrypoints: tuple[str, ...]

    @field_validator(
        "deployment_identity_digest",
        "distribution_digest",
        "lock_digest",
        "materialization_digest",
        "environment_manifest_digest",
    )
    @classmethod
    def _digest(cls, value: str) -> str:
        Sha256Value.from_tagged(value)
        return value


class ProviderInstallationVerificationV2(ProviderInstallationVerificationV1):
    """Portable verification for v3 seals: resolved paths relative to the installed environment."""

    tag: Literal["cruxible-provider-installation-verification-v2"] = (
        "cruxible-provider-installation-verification-v2"  # type: ignore[assignment]
    )


class ProviderInstallationVerificationV3(ProviderInstallationVerificationV1):
    """Portable verification for v4 seals: leaf-preserving interpreter path in the environment."""

    tag: Literal["cruxible-provider-installation-verification-v3"] = (
        "cruxible-provider-installation-verification-v3"  # type: ignore[assignment]
    )


ProviderInstallationVerification = Annotated[
    ProviderInstallationVerificationV1
    | ProviderInstallationVerificationV2
    | ProviderInstallationVerificationV3,
    Field(discriminator="tag"),
]

_VERIFICATION_FORMAT_RANK: dict[type[ProviderInstallationVerificationV1], int] = {
    ProviderInstallationVerificationV1: 1,
    ProviderInstallationVerificationV2: 2,
    ProviderInstallationVerificationV3: 3,
}


def verification_format_upgrade(
    before: ProviderInstallationVerification | None,
    after: ProviderInstallationVerification | None,
) -> bool:
    """Only a full, content-identical re-verification can succeed an older verification record."""
    if before is None or after is None:
        return False
    before_rank = _VERIFICATION_FORMAT_RANK.get(type(before), 0)
    after_rank = _VERIFICATION_FORMAT_RANK.get(type(after), 0)
    return 0 < before_rank < after_rank and before.model_dump(
        exclude={"tag", "deployment_identity_digest"}
    ) == after.model_dump(exclude={"tag", "deployment_identity_digest"})


def _relative_entry_in_env(root: Path, entry: Path) -> str:
    """Return ``entry`` relative to ``root``, preserving a final symlink leaf."""

    if entry.name in {"", ".", ".."}:
        raise ValueError("installation path leaf is invalid")
    parent = entry.parent.resolve(strict=False)
    if not parent.is_relative_to(root):
        raise ValueError("installation paths escape the environment")
    return (parent / entry.name).relative_to(root).as_posix()


def _read_regular_single_link_bytes(path: Path, *, label: str) -> bytes:
    """Open ``path`` with ``O_NOFOLLOW | O_NONBLOCK`` and verify single-link regular file."""

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(path, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"{label} is not a regular file")
        if st.st_nlink != 1:
            raise ValueError(f"{label} must not share hard links")
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            return handle.read()
    finally:
        if fd >= 0:
            with contextlib.suppress(OSError):
                os.close(fd)


def _verify_env_internal_symlink(
    root: Path,
    entry: Path,
    *,
    runtime_link: str | None,
    resolved_runtime_interpreter: Path | None,
) -> str:
    """Validate step-by-step that a symlink stays in ``root`` (or aliases ``runtime_link``)."""

    raw_target = os.readlink(entry)
    if (
        not raw_target
        or Path(raw_target).is_absolute()
        or "\\" in raw_target
        or "\x00" in raw_target
    ):
        raise ValueError("installation links must be relative")

    current_parts = list(entry.relative_to(root).parts)
    seen: set[str] = set()
    hops = 0

    while True:
        current_rel = "/".join(current_parts)
        if runtime_link is not None and current_rel == runtime_link:
            ext_path = root.joinpath(*current_parts)
            if not ext_path.is_symlink():
                raise ValueError("declared runtime link is not a symlink")
            if resolved_runtime_interpreter is None or (
                ext_path.resolve(strict=True) != resolved_runtime_interpreter
            ):
                raise ValueError("installation alias link resolves outside pinned shared runtime")
            return raw_target

        current_path = root.joinpath(*current_parts)
        if not current_path.is_symlink():
            if not current_path.exists():
                raise ValueError("installation link is dangling")
            resolved = current_path.resolve(strict=True)
            if not resolved.is_relative_to(root):
                raise ValueError("installation link escapes the environment")
            return raw_target

        if current_rel in seen:
            raise ValueError("installation link contains a symlink cycle")
        if hops >= _MAX_SYMLINK_HOPS:
            raise ValueError("installation link exceeds maximum symlink depth")
        seen.add(current_rel)
        hops += 1

        hop = os.readlink(current_path)
        if not hop or Path(hop).is_absolute() or "\\" in hop or "\x00" in hop:
            raise ValueError("installation link escapes the environment")

        base = current_parts[:-1]
        pending = list(hop.split("/"))
        while pending:
            part = pending.pop(0)
            if part in {"", "."}:
                continue
            if part == "..":
                if not base:
                    raise ValueError("installation link escapes the environment")
                if not root.joinpath(*base).is_dir():
                    raise ValueError("installation link traverses a non-directory")
                base.pop()
                continue
            base.append(part)
            if pending:
                intermediate = root.joinpath(*base)
                if intermediate.is_symlink():
                    inter_rel = "/".join(base)
                    if runtime_link is not None and inter_rel == runtime_link:
                        raise ValueError(
                            "installation link cannot traverse through the runtime link"
                        )
                    if hops >= _MAX_SYMLINK_HOPS:
                        raise ValueError("installation link exceeds maximum symlink depth")
                    hops += 1
                    inter_target = os.readlink(intermediate)
                    if (
                        not inter_target
                        or Path(inter_target).is_absolute()
                        or "\\" in inter_target
                        or "\x00" in inter_target
                    ):
                        raise ValueError("installation link escapes the environment")
                    base.pop()
                    pending = [*inter_target.split("/"), *pending]

        if not base:
            return raw_target
        current_parts = base


def _verify_v4_shared_runtime(
    root: Path,
    runtime: ProviderSharedRuntimePinV1,
    *,
    shared_runtime_dir: Path | None,
) -> Path:
    """Verify the single v4 external symlink and the shared read-only runtime inventory."""

    if shared_runtime_dir is None:
        raise ValueError("v4 shared runtime verification requires an explicit shared_runtime_dir")
    trusted_store = shared_runtime_dir.resolve(strict=True)
    if not trusted_store.is_dir():
        raise ValueError("shared runtime store is not a directory")
    store_stat = trusted_store.lstat()
    if store_stat.st_uid != os.getuid() or (store_stat.st_mode & 0o077):
        raise ValueError("shared runtime store has unsafe ownership or permissions")

    link_path = root / runtime.link_path
    if not link_path.is_symlink():
        raise ValueError("sealed runtime link_path is missing or not a symlink")
    if os.readlink(link_path) != runtime.target:
        raise ValueError("sealed runtime symlink target differs from execution seal")
    resolved_interpreter = link_path.resolve(strict=True)
    lexical_target = Path(os.path.normpath(os.path.join(link_path.parent, runtime.target)))
    if lexical_target != resolved_interpreter:
        raise ValueError("sealed runtime link must not traverse an intermediate symlink")

    interp_parts = tuple(runtime.interpreter.split("/"))
    if len(resolved_interpreter.parts) <= len(interp_parts) or (
        resolved_interpreter.parts[-len(interp_parts) :] != interp_parts
    ):
        raise ValueError("sealed runtime interpreter path differs from declared relative path")
    runtime_root = resolved_interpreter
    for _ in interp_parts:
        runtime_root = runtime_root.parent
    expected_root = trusted_store / runtime.dirname
    if runtime_root != expected_root or not runtime_root.is_dir() or runtime_root.is_symlink():
        raise ValueError("sealed shared runtime lies outside the trusted shared runtime store")

    root_stat = runtime_root.lstat()
    if root_stat.st_uid != os.getuid() or stat.S_IMODE(root_stat.st_mode) != _RUNTIME_DIR_MODE:
        raise ValueError("shared runtime root has unexpected ownership or permissions")

    observed_files: set[str] = set()
    observed_links: dict[str, str] = {}
    for current_dir, dirnames, filenames in os.walk(runtime_root, followlinks=False):
        current_path = Path(current_dir)
        for name in sorted(dirnames):
            entry = current_path / name
            st = entry.lstat()
            if stat.S_ISLNK(st.st_mode):
                observed_links[entry.relative_to(runtime_root).as_posix()] = (
                    _verify_env_internal_symlink(
                        runtime_root,
                        entry,
                        runtime_link=None,
                        resolved_runtime_interpreter=None,
                    )
                )
            elif stat.S_ISDIR(st.st_mode):
                if st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) != _RUNTIME_DIR_MODE:
                    raise ValueError("shared runtime directory has unexpected permissions")
            else:
                raise ValueError("shared runtime contains a special file")
        for name in sorted(filenames):
            entry = current_path / name
            rel = entry.relative_to(runtime_root).as_posix()
            st = entry.lstat()
            if stat.S_ISLNK(st.st_mode):
                observed_links[rel] = _verify_env_internal_symlink(
                    runtime_root,
                    entry,
                    runtime_link=None,
                    resolved_runtime_interpreter=None,
                )
            elif stat.S_ISREG(st.st_mode):
                if st.st_nlink != 1:
                    raise ValueError("shared runtime files must not share hard links")
                if st.st_uid != os.getuid():
                    raise ValueError("shared runtime file is not owned by the current user")
                observed_files.add(rel)
            else:
                raise ValueError("shared runtime contains a special file")

    if observed_files != {item.path for item in runtime.files} or observed_links != {
        item.path: item.target for item in runtime.links
    }:
        raise ValueError("shared runtime inventory coverage differs from execution seal")

    # Verify digests before file permissions so byte tampering reports digest mismatch.
    for item in runtime.files:
        file_path = runtime_root / item.path
        if _sha256(_read_regular_single_link_bytes(file_path, label=item.path)) != item.sha256:
            raise ValueError("shared runtime file digest does not reproduce")
    for item in runtime.files:
        file_path = runtime_root / item.path
        expected_mode = (
            _RUNTIME_INTERPRETER_MODE if item.path == runtime.interpreter else _RUNTIME_LIBRARY_MODE
        )
        if stat.S_IMODE(file_path.lstat().st_mode) != expected_mode:
            raise ValueError("shared runtime file permissions differ from read-only contract")
    verify_shared_runtime_binary_layout(
        {item.path: runtime_root / item.path for item in runtime.files},
        interpreter=runtime.interpreter,
        files={item.path for item in runtime.files},
        links={item.path: item.target for item in runtime.links},
    )
    return resolved_interpreter


def _portable_deployment_identity(deployment: LocalProviderDeploymentV1) -> str:
    root = deployment.environment_path.resolve()
    try:
        paths = {
            "distribution_path": deployment.distribution_path.resolve()
            .relative_to(root)
            .as_posix(),
            "lock_path": deployment.lock_path.resolve().relative_to(root).as_posix(),
            "environment_manifest_path": deployment.environment_manifest_path.resolve()
            .relative_to(root)
            .as_posix(),
            "interpreter_path": deployment.interpreter_path.resolve().relative_to(root).as_posix(),
        }
    except ValueError as exc:
        raise ProviderLocalRuntimeRefused(
            "environment_divergence", "installation paths escape the environment"
        ) from exc
    return _sha256(
        canonical_bytes(
            {
                "tag": "cruxible-provider-deployment-identity-v2",
                "deployment_digest": deployment.deployment_digest,
                "paths": paths,
                "environment_pin_key": deployment.environment_pin_key,
                "provider_runtime_version": deployment.provider_runtime_version,
            }
        )
    )


def _portable_deployment_identity_v3(deployment: LocalProviderDeploymentV1) -> str:
    root = deployment.environment_path.resolve()
    try:
        paths = {
            "distribution_path": deployment.distribution_path.resolve()
            .relative_to(root)
            .as_posix(),
            "lock_path": deployment.lock_path.resolve().relative_to(root).as_posix(),
            "environment_manifest_path": deployment.environment_manifest_path.resolve()
            .relative_to(root)
            .as_posix(),
            "interpreter_path": _relative_entry_in_env(root, deployment.interpreter_path),
        }
    except ValueError as exc:
        raise ProviderLocalRuntimeRefused(
            "environment_divergence", "installation paths escape the environment"
        ) from exc
    return _sha256(
        canonical_bytes(
            {
                "tag": "cruxible-provider-deployment-identity-v3",
                "deployment_digest": deployment.deployment_digest,
                "paths": paths,
                "environment_pin_key": deployment.environment_pin_key,
                "provider_runtime_version": deployment.provider_runtime_version,
            }
        )
    )


def _deployment_identity(deployment: LocalProviderDeploymentV1) -> str:
    return _sha256(
        canonical_bytes(
            {
                "deployment_digest": deployment.deployment_digest,
                "distribution_path": str(deployment.distribution_path),
                "lock_path": str(deployment.lock_path),
                "environment_path": str(deployment.environment_path),
                "environment_manifest_path": str(deployment.environment_manifest_path),
                "environment_pin_key": deployment.environment_pin_key,
                "interpreter_path": str(deployment.interpreter_path),
                "provider_runtime_version": deployment.provider_runtime_version,
            }
        )
    )


def verify_provider_installation(
    provider: PackageRuntimeProvider,
    deployment: LocalProviderDeploymentV1,
    *,
    shared_runtime_dir: Path | None = None,
) -> ProviderInstallationVerificationV2 | ProviderInstallationVerificationV3:
    """Explicit install/reverify operation. It is never invoked by the run binder."""
    payload = provider.runtime_artifact
    local = payload.local_env
    dist = payload.distribution
    is_cas_wheel = isinstance(dist, ProviderCasWheelPin) and local is None
    if not is_cas_wheel and (
        local is None or deployment.environment_pin_key not in local.materialization_digests
    ):
        raise ProviderLocalRuntimeRefused(
            "no_compatible_artifact", "local installation is unpinned"
        )
    LocalProviderExecutionDriver._verify_file(
        deployment.distribution_path, dist.sha256, "artifact_hash_mismatch"
    )
    if is_cas_wheel:
        assert isinstance(dist, ProviderCasWheelPin)
        expected_cas_pin_keys = {
            cas_wheel_environment_pin_key(impl.requires_extras, dist=dist)
            for impl in payload.manifest.implementations
            if "local_env" in impl.backends
        }
        if deployment.environment_pin_key not in expected_cas_pin_keys:
            raise ProviderLocalRuntimeRefused(
                "environment_divergence",
                "CAS wheel deployment pin key does not match the accepted dependency closure",
            )
        if dist.lock_sha256 is not None:
            LocalProviderExecutionDriver._verify_file(
                deployment.lock_path, dist.lock_sha256, "lock_bytes_mismatch"
            )
            expected_lock_sha256 = dist.lock_sha256
        else:
            try:
                expected_lock_sha256 = _sha256(
                    _read_regular_single_link_bytes(deployment.lock_path, label="lockfile")
                )
            except (OSError, ValueError) as exc:
                raise ProviderLocalRuntimeRefused("lock_bytes_mismatch", str(exc)) from exc
        expected_materialization_digest: str | None = None
    else:
        assert local is not None
        LocalProviderExecutionDriver._verify_file(
            deployment.lock_path, local.lock_sha256, "lock_bytes_mismatch"
        )
        expected_lock_sha256 = local.lock_sha256
        expected_materialization_digest = local.materialization_digests[
            deployment.environment_pin_key
        ]
    try:
        root = deployment.environment_path.resolve(strict=True)
        seal_path = deployment.environment_manifest_path.resolve(strict=True)
        if not seal_path.is_relative_to(root):
            raise ValueError("installation paths escape the environment")
        interpreter_rel = _relative_entry_in_env(root, deployment.interpreter_path)
        raw = _read_regular_single_link_bytes(seal_path, label="execution seal")
        parsed = json.loads(raw)
        if not isinstance(parsed, dict) or canonical_bytes(parsed) != raw:
            raise ValueError("installation inventory is not canonical")
        seal_tag = parsed.get("tag")
        seal: ProviderMaterializationSealV3 | ProviderMaterializationSealV4
        if seal_tag == "cruxible.provider.seal.v3":
            seal = ProviderMaterializationSealV3.model_validate(parsed)
        elif seal_tag == "cruxible.provider.seal.v4":
            seal = ProviderMaterializationSealV4.model_validate(parsed)
        else:
            raise ValueError(f"unsupported installation seal tag {seal_tag!r}")
        if (
            (
                expected_materialization_digest is not None
                and seal.materialization_digest != expected_materialization_digest
            )
            or seal.lock_sha256 != expected_lock_sha256
            or seal.installed_distributions.get("cruxible-provider-runtime")
            != deployment.provider_runtime_version
            or seal.installed_distributions.get(dist.name) != dist.version
        ):
            raise ValueError("installation inventory differs from pinned artifacts")

        runtime_link: str | None = None
        resolved_runtime_interpreter: Path | None = None
        if isinstance(seal, ProviderMaterializationSealV4):
            runtime_link = seal.runtime.link_path
            resolved_runtime_interpreter = _verify_v4_shared_runtime(
                root,
                seal.runtime,
                shared_runtime_dir=shared_runtime_dir,
            )

        observed_files: set[str] = set()
        observed_links: dict[str, str] = {}
        saw_runtime_link = False
        for current_dir, dirnames, filenames in os.walk(root, followlinks=False):
            current_path = Path(current_dir)
            for name in sorted(dirnames):
                path = current_path / name
                st = path.lstat()
                if stat.S_ISLNK(st.st_mode):
                    rel = path.relative_to(root).as_posix()
                    observed_links[rel] = _verify_env_internal_symlink(
                        root,
                        path,
                        runtime_link=runtime_link,
                        resolved_runtime_interpreter=resolved_runtime_interpreter,
                    )
                elif not stat.S_ISDIR(st.st_mode):
                    raise ValueError("installation contains a special file")
            for name in sorted(filenames):
                path = current_path / name
                if path == seal_path or path == root / ".cruxible-seal.json":
                    meta_st = path.lstat()
                    if not stat.S_ISREG(meta_st.st_mode) or meta_st.st_nlink != 1:
                        raise ValueError("seal file must be a singly-linked regular file")
                    continue
                relative = path.relative_to(root).as_posix()
                st = path.lstat()
                if stat.S_ISLNK(st.st_mode):
                    if runtime_link is not None and relative == runtime_link:
                        assert isinstance(seal, ProviderMaterializationSealV4)
                        if (
                            os.readlink(path) != seal.runtime.target
                            or path.resolve(strict=True) != resolved_runtime_interpreter
                        ):
                            raise ValueError("sealed runtime link differs from execution seal")
                        saw_runtime_link = True
                        continue
                    observed_links[relative] = _verify_env_internal_symlink(
                        root,
                        path,
                        runtime_link=runtime_link,
                        resolved_runtime_interpreter=resolved_runtime_interpreter,
                    )
                elif stat.S_ISREG(st.st_mode):
                    if st.st_nlink != 1:
                        raise ValueError("installation files must not share mutable hard links")
                    observed_files.add(relative)
                else:
                    raise ValueError("installation contains a special file")

        if isinstance(seal, ProviderMaterializationSealV4) and not saw_runtime_link:
            raise ValueError("sealed runtime link_path is absent from the environment")
        if observed_files != {item.path for item in seal.files} or observed_links != {
            item.path: item.target for item in seal.links
        }:
            raise ValueError("installation inventory coverage differs from environment")
        for item in seal.files:
            if (
                _sha256(_read_regular_single_link_bytes(root / item.path, label=item.path))
                != item.sha256
            ):
                raise ValueError("installation file digest does not reproduce")
        if isinstance(seal, ProviderMaterializationSealV4):
            if interpreter_rel != seal.runtime.link_path:
                if (
                    interpreter_rel not in observed_links
                    or (root / interpreter_rel).resolve(strict=True) != resolved_runtime_interpreter
                ):
                    raise ValueError("interpreter does not target the pinned shared runtime")
        else:
            interpreter = deployment.interpreter_path.resolve(strict=True)
            if not interpreter.is_relative_to(root):
                raise ValueError("installation paths escape the environment")
            if interpreter.relative_to(root).as_posix() not in observed_files:
                raise ValueError("interpreter is absent from the file inventory")
        entrypoints = tuple(sorted({item.entrypoint for item in provider.implementations}))
        for entrypoint in (*entrypoints, "cruxible_provider_runtime.child:main"):
            module = entrypoint.partition(":")[0].replace(".", "/")
            if not any(
                path.endswith(f"/{module}.py") or path.endswith(f"/{module}/__init__.py")
                for path in observed_files
            ):
                raise ValueError("installation entrypoint module is absent")
    except (OSError, ValueError) as exc:
        raise ProviderLocalRuntimeRefused("environment_divergence", str(exc)) from exc
    if isinstance(seal, ProviderMaterializationSealV4):
        return ProviderInstallationVerificationV3(
            deployment_identity_digest=_portable_deployment_identity_v3(deployment),
            distribution_digest=dist.sha256,
            lock_digest=expected_lock_sha256,
            materialization_digest=seal.materialization_digest,
            environment_manifest_digest=_sha256(raw),
            provider_runtime_version=deployment.provider_runtime_version,
            entrypoints=entrypoints,
        )
    return ProviderInstallationVerificationV2(
        deployment_identity_digest=_portable_deployment_identity(deployment),
        distribution_digest=dist.sha256,
        lock_digest=expected_lock_sha256,
        materialization_digest=seal.materialization_digest,
        environment_manifest_digest=_sha256(raw),
        provider_runtime_version=deployment.provider_runtime_version,
        entrypoints=entrypoints,
    )


@dataclass(frozen=True)
class BoundLocalProviderV1:
    binding: VerifiedProviderBinding
    interpreter_path: Path
    extra_pythonpath: Path | None = None
    reviewed_local: bool = False


_NO_BUDGET_BEFORE_SPAWN = "No Procedure wall-clock budget remains before Provider spawn."


@dataclass(frozen=True)
class ProviderSpawnDeadline:
    """A Procedure run's wall-clock deadline, read in the executor's own monotonic clock.

    The Provider window in the run context is measured once by the executor; work
    between that measurement and the spawn (context validation, the spawn-time
    rebind, secret resolution, serialization) also spends the run's time. The
    deadline travels to the spawn so the last check reads the same clock at the
    last moment.
    """

    deadline_ns: int
    monotonic_ns: Callable[[], int]

    def remaining_seconds(self) -> float:
        return max(0, self.deadline_ns - self.monotonic_ns()) / 1_000_000_000

    def require_remaining(self) -> float:
        """Seconds left before the deadline, or the run's budget refusal."""

        remaining = self.remaining_seconds()
        if remaining <= 0:
            raise ProviderLocalRuntimeRefused("budget_wall_clock", _NO_BUDGET_BEFORE_SPAWN)
        return remaining


@dataclass(frozen=True)
class ProviderDriverOutcomeV1:
    """Local result whose ``duration_seconds`` reads VALIDITY WINDOW."""

    envelope: ProviderRuntimeResultEnvelope
    stderr: str
    duration_seconds: float
    egress: ProviderEgressObservation
    verified_binding: VerifiedProviderBinding


class ProviderSecretResolverProtocol(Protocol):
    resolver_kind: str

    def resolve(self, reference: ProviderSecretReference) -> str: ...


@dataclass(frozen=True)
class StoredProviderSecretMetadata:
    """Non-secret metadata describing one locally stored secret epoch."""

    realm: str
    name: str
    epoch: str
    active: bool
    binding_identity_digest: str

    @property
    def ref(self) -> str:
        return f"{self.realm}/{self.name}"


def _epoch_sort_key(epoch: str) -> tuple[int, int, bytes]:
    """Order numeric epochs numerically (``10`` > ``2``), others lexicographically."""

    if epoch.isascii() and epoch.isdigit():
        return (1, int(epoch), epoch.encode("utf-8"))
    return (0, 0, epoch.encode("utf-8"))


_EXACT_SECRET_JSON_ENCODER = json.JSONEncoder(
    sort_keys=True, separators=(",", ":"), ensure_ascii=False
)


def _secret_bundle_bytes(secrets: Mapping[str, str]) -> bytes:
    """Serialize secret material as exact UTF-8 JSON without Unicode normalization."""

    return _EXACT_SECRET_JSON_ENCODER.encode(dict(secrets)).encode("utf-8")


_ENV_SECRET_PREFIX = "CRUXIBLE_PROVIDER_SECRET_"


class EnvironmentProviderSecretResolver:
    """Resolve provider secrets from ``CRUXIBLE_PROVIDER_SECRET_*`` environment variables.

    Keys and active epochs are indexed once at construction without reading secret
    values so admission (``active_epoch`` and ``exists``) is strictly O(1)
    regardless of unrelated environment variables or retained epochs per secret.
    Process environments are static for a daemon's lifetime; call :meth:`refresh`
    explicitly if an in-process caller mutates the underlying mapping.
    """

    resolver_kind = "environment"

    def __init__(self, values: Mapping[str, str] | None = None) -> None:
        self._values = os.environ if values is None else values
        self._index: dict[str, dict[str, str]] = {}
        self._active: dict[str, str] = {}
        self.refresh()

    def refresh(self) -> None:
        """Index ``CRUXIBLE_PROVIDER_SECRET_*`` keys and active epochs without reading values."""

        index: dict[str, dict[str, str]] = {}
        for key in iter(self._values):
            if not key.startswith(_ENV_SECRET_PREFIX):
                continue
            rest = key[len(_ENV_SECRET_PREFIX) :]
            if len(rest) < 67 or rest[64] != "_":
                continue
            identity_digest = rest[:64]
            if not all(ch in "0123456789abcdef" for ch in identity_digest):
                continue
            length_text, sep, epoch_hex = rest[65:].partition("_")
            if not sep or not length_text.isascii() or not length_text.isdigit():
                continue
            try:
                raw_epoch = bytes.fromhex(epoch_hex)
                if len(raw_epoch) != int(length_text):
                    continue
                epoch = raw_epoch.decode("utf-8")
            except ValueError:
                continue
            if (
                epoch
                and unicodedata.normalize("NFC", epoch) == epoch
                and not any(part in epoch for part in ("/", "\\", "\x00"))
                and epoch not in {".", ".."}
                and key
                == f"{_ENV_SECRET_PREFIX}{identity_digest}_{len(raw_epoch)}_{raw_epoch.hex()}"
            ):
                index.setdefault(identity_digest, {})[epoch] = key
        self._index = index
        self._active = {
            identity_digest: max(epochs, key=_epoch_sort_key)
            for identity_digest, epochs in index.items()
            if epochs
        }

    def exists(self, reference: ProviderSecretReference) -> bool:
        identity_digest = provider_secret_binding_identity_digest(
            ProviderSecretBindingIdentity(realm=reference.realm, name=reference.name)
        ).removeprefix("sha256:")
        return reference.epoch in self._index.get(identity_digest, {})

    def active_epoch(self, realm: str, name: str) -> str | None:
        identity_digest = provider_secret_binding_identity_digest(
            ProviderSecretBindingIdentity(realm=realm, name=name)
        ).removeprefix("sha256:")
        return self._active.get(identity_digest)

    def resolve(self, reference: ProviderSecretReference) -> str:
        key = provider_environment_secret_key(reference)
        try:
            return self._values[key]
        except KeyError as exc:
            raise ProviderLocalRuntimeRefused(
                "secret_epoch_unavailable", f"environment secret epoch {reference.epoch!r} absent"
            ) from exc


def provider_environment_secret_key(reference: ProviderSecretReference) -> str:
    """Return a collision-free daemon custody key for one secret epoch."""

    identity_digest = provider_secret_binding_identity_digest(
        ProviderSecretBindingIdentity(realm=reference.realm, name=reference.name)
    ).removeprefix("sha256:")
    epoch = reference.epoch.encode("utf-8")
    return f"CRUXIBLE_PROVIDER_SECRET_{identity_digest}_{len(epoch)}_{epoch.hex()}"


_META_DIR_NAME = ".meta"
_ACTIVE_DIR_NAME = "active"
_LIVE_DIR_NAME = "live"
_PENDING_DIR_NAME = ".pending"
_TMP_DIR_NAME = ".tmp"
_ITEMS_DIR_NAME = "items"
_LOCK_FILE_NAME = ".lock"
_META_REQUIRED_KEYS = frozenset(
    {"version", "realm", "name", "active", "next_seq", "live_epochs", "used_epochs"}
)
_ACTIVE_REQUIRED_KEYS = frozenset({"version", "realm", "name", "active"})
_DIR_OPEN_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
_FILE_READ_FLAGS = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)


def _validate_store_component(value: str, label: str) -> None:
    if (
        not value
        or value.startswith(".")
        or any(part in value for part in ("/", "\\", "\x00"))
        or value in {".", ".."}
    ):
        raise ProviderLocalRuntimeRefused(
            "secret_reference_invalid",
            f"file custody {label} {value!r} must be a plain nonempty name not starting with '.'",
        )
    if unicodedata.normalize("NFC", value) != value:
        raise ProviderLocalRuntimeRefused(
            "secret_reference_invalid",
            f"file custody {label} {value!r} must be Unicode NFC-normalized",
        )


def _identity_digest(realm: str, name: str) -> str:
    return provider_secret_binding_identity_digest(
        ProviderSecretBindingIdentity(realm=realm, name=name)
    ).removeprefix("sha256:")


def _epoch_filename(epoch: str) -> str:
    return f"e_{hashlib.sha256(epoch.encode('utf-8')).hexdigest()}.bin"


def _live_marker_filename(epoch: str) -> str:
    return f"e_{hashlib.sha256(epoch.encode('utf-8')).hexdigest()}"


def _validate_meta(
    parsed: object,
    *,
    expected_realm: str | None = None,
    expected_name: str | None = None,
) -> dict[str, Any]:
    if not isinstance(parsed, dict) or set(parsed.keys()) != _META_REQUIRED_KEYS:
        raise ProviderLocalRuntimeRefused(
            "secret_reference_invalid", "secret custody metadata is malformed"
        )
    version = parsed["version"]
    if not isinstance(version, int) or isinstance(version, bool) or version != 1:
        raise ProviderLocalRuntimeRefused(
            "secret_reference_invalid", "secret custody metadata version is invalid"
        )
    realm = parsed["realm"]
    name = parsed["name"]
    if not isinstance(realm, str) or not isinstance(name, str):
        raise ProviderLocalRuntimeRefused(
            "secret_reference_invalid", "secret custody metadata identity is malformed"
        )
    try:
        ProviderSecretBindingIdentity(realm=realm, name=name)
    except Exception as exc:
        raise ProviderLocalRuntimeRefused(
            "secret_reference_invalid", "secret custody metadata identity is invalid"
        ) from exc
    _validate_store_component(realm, "realm")
    _validate_store_component(name, "name")
    if expected_realm is not None and realm != expected_realm:
        raise ProviderLocalRuntimeRefused(
            "secret_reference_invalid", "secret custody metadata realm mismatch"
        )
    if expected_name is not None and name != expected_name:
        raise ProviderLocalRuntimeRefused(
            "secret_reference_invalid", "secret custody metadata name mismatch"
        )
    raw_used = parsed["used_epochs"]
    raw_live = parsed["live_epochs"]
    if not isinstance(raw_used, list) or not isinstance(raw_live, list):
        raise ProviderLocalRuntimeRefused(
            "secret_reference_invalid", "secret custody metadata epoch lists are malformed"
        )
    used_epochs: list[str] = []
    used_seen: set[str] = set()
    for item in raw_used:
        if not isinstance(item, str):
            raise ProviderLocalRuntimeRefused(
                "secret_reference_invalid", "secret custody metadata used_epochs entry is invalid"
            )
        _validate_store_component(item, "epoch")
        if item in used_seen:
            raise ProviderLocalRuntimeRefused(
                "secret_reference_invalid", "secret custody metadata has duplicate used_epochs"
            )
        used_seen.add(item)
        used_epochs.append(item)
    live_epochs: list[str] = []
    live_seen: set[str] = set()
    for item in raw_live:
        if not isinstance(item, str) or item not in used_seen or item in live_seen:
            raise ProviderLocalRuntimeRefused(
                "secret_reference_invalid", "secret custody metadata live_epochs entry is invalid"
            )
        live_seen.add(item)
        live_epochs.append(item)
    active = parsed["active"]
    if active is not None and (not isinstance(active, str) or active not in live_seen):
        raise ProviderLocalRuntimeRefused(
            "secret_reference_invalid", "secret custody metadata active pointer is invalid"
        )
    next_seq = parsed["next_seq"]
    if not isinstance(next_seq, int) or isinstance(next_seq, bool) or next_seq < 1:
        raise ProviderLocalRuntimeRefused(
            "secret_reference_invalid", "secret custody metadata next_seq is invalid"
        )
    max_num = max((int(e) for e in used_epochs if e.isascii() and e.isdigit()), default=0)
    if next_seq <= max_num:
        raise ProviderLocalRuntimeRefused(
            "secret_reference_invalid", "secret custody metadata next_seq is not monotonic"
        )
    return {
        "version": 1,
        "realm": realm,
        "name": name,
        "active": active,
        "next_seq": next_seq,
        "live_epochs": sorted(live_epochs, key=_epoch_sort_key),
        "used_epochs": sorted(used_epochs, key=_epoch_sort_key),
    }


def _validate_active_pointer(
    parsed: object,
    *,
    expected_realm: str,
    expected_name: str,
) -> str | None:
    if not isinstance(parsed, dict) or set(parsed.keys()) != _ACTIVE_REQUIRED_KEYS:
        raise ProviderLocalRuntimeRefused(
            "secret_reference_invalid", "secret custody active pointer is malformed"
        )
    version = parsed["version"]
    if not isinstance(version, int) or isinstance(version, bool) or version != 1:
        raise ProviderLocalRuntimeRefused(
            "secret_reference_invalid", "secret custody active pointer version is invalid"
        )
    if parsed["realm"] != expected_realm or parsed["name"] != expected_name:
        raise ProviderLocalRuntimeRefused(
            "secret_reference_invalid", "secret custody active pointer identity mismatch"
        )
    active = parsed["active"]
    if active is None:
        return None
    if not isinstance(active, str):
        raise ProviderLocalRuntimeRefused(
            "secret_reference_invalid", "secret custody active pointer value is invalid"
        )
    _validate_store_component(active, "epoch")
    return active


class FileProviderSecretStore:
    """Local-operator-only, file-backed custody. It has no served management API.

    Every directory component from the anchor down is opened with
    ``O_NOFOLLOW | O_DIRECTORY`` and forced to mode ``0700`` (ignoring umask);
    every secret file is mode ``0600``, stored under a collision-free logical
    identity digest and epoch digest (immune to case-insensitive filesystems),
    and immutable once allocated. Committed metadata under ``.meta/`` is
    authoritative; admission reads only fixed-size O(1) active pointers
    (``.meta/active/``) and per-epoch live markers (``.meta/live/``) without
    scanning or decoding rotation history.
    """

    resolver_kind = "file"

    def __init__(self, root: Path, *, anchor: Path | None = None) -> None:
        self.root = root
        if anchor is not None:
            try:
                rel = root.relative_to(anchor)
            except ValueError as exc:
                raise ProviderLocalRuntimeRefused(
                    "secret_reference_invalid",
                    "secret store root must lie inside its anchor directory",
                ) from exc
            if not rel.parts:
                raise ProviderLocalRuntimeRefused(
                    "secret_reference_invalid",
                    "secret store root must be a subdirectory of its anchor",
                )
            self._anchor = anchor
            self._rel_parts = rel.parts
        else:
            self._anchor = root.parent
            self._rel_parts = (root.name,)
        self._init_root()

    def material_path(self, reference: ProviderSecretReference) -> Path:
        """Return the collision-free on-disk material path for inspection and tests."""

        _validate_store_component(reference.realm, "realm")
        _validate_store_component(reference.name, "name")
        _validate_store_component(reference.epoch, "epoch")
        return (
            self.root
            / _ITEMS_DIR_NAME
            / _identity_digest(reference.realm, reference.name)
            / _epoch_filename(reference.epoch)
        )

    def _open_anchor_fd(self) -> int:
        try:
            return os.open(self._anchor, _DIR_OPEN_FLAGS)
        except OSError as exc:
            if exc.errno in {errno.ELOOP, errno.ENOTDIR}:
                raise ProviderLocalRuntimeRefused(
                    "secret_reference_invalid",
                    "secret store anchor must be a real directory, not a symlink",
                ) from exc
            raise

    @staticmethod
    def _fsync_dir_path(path: Path) -> None:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def _init_root(self) -> None:
        if self._anchor.is_symlink():
            raise ProviderLocalRuntimeRefused(
                "secret_reference_invalid", "secret store anchor may not be a symlink"
            )
        missing_ancestors: list[Path] = []
        cursor = self._anchor
        while not cursor.exists() and not cursor.is_symlink() and cursor != cursor.parent:
            missing_ancestors.append(cursor)
            cursor = cursor.parent
        for ancestor in reversed(missing_ancestors):
            if ancestor.is_symlink():
                raise ProviderLocalRuntimeRefused(
                    "secret_reference_invalid", "secret store anchor may not be a symlink"
                )
            ancestor.mkdir(exist_ok=True)
            try:
                self._fsync_dir_path(ancestor.parent)
            except BaseException:
                with contextlib.suppress(OSError):
                    ancestor.rmdir()
                raise
        # Unconditionally sync every ancestor directory from anchor.parent up to `/`
        # so an interrupted or concurrent multi-level creation can never acknowledge a
        # credential before every enclosing directory entry is durable.
        anc = self._anchor.parent.resolve()
        while True:
            self._fsync_dir_path(anc)
            if anc == anc.parent:
                break
            anc = anc.parent
        cur_fd = self._open_anchor_fd()
        try:
            last_idx = len(self._rel_parts) - 1
            for idx, part in enumerate(self._rel_parts):
                next_fd = self._ensure_child_dir(
                    cur_fd,
                    part,
                    enforce_mode=(idx == last_idx),
                    always_sync_parent=True,
                )
                os.close(cur_fd)
                cur_fd = next_fd
        finally:
            os.close(cur_fd)

    def _open_root_fd(self) -> int:
        cur_fd = self._open_anchor_fd()
        try:
            for part in self._rel_parts:
                next_fd = self._open_child_dir(cur_fd, part)
                if next_fd is None:
                    raise ProviderLocalRuntimeRefused(
                        "secret_reference_invalid",
                        f"secret custody directory component {part!r} is missing",
                    )
                os.close(cur_fd)
                cur_fd = next_fd
            return cur_fd
        except BaseException:
            os.close(cur_fd)
            raise

    @staticmethod
    def _ensure_child_dir(
        parent_fd: int,
        name: str,
        *,
        enforce_mode: bool = True,
        always_sync_parent: bool = False,
    ) -> int:
        created = False
        try:
            os.mkdir(name, 0o700, dir_fd=parent_fd)
            created = True
        except FileExistsError:
            pass
        try:
            child_fd = os.open(name, _DIR_OPEN_FLAGS, dir_fd=parent_fd)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise ProviderLocalRuntimeRefused(
                    "secret_reference_invalid",
                    f"secret custody directory component {name!r} may not be a symlink",
                ) from exc
            if exc.errno == errno.ENOTDIR:
                try:
                    st = os.lstat(name, dir_fd=parent_fd)
                except OSError:
                    st = None
                if st is not None and stat.S_ISLNK(st.st_mode):
                    raise ProviderLocalRuntimeRefused(
                        "secret_reference_invalid",
                        f"secret custody directory component {name!r} may not be a symlink",
                    ) from exc
            raise
        try:
            if enforce_mode:
                os.fchmod(child_fd, 0o700)
            if created or always_sync_parent:
                os.fsync(parent_fd)
        except BaseException:
            os.close(child_fd)
            raise
        return child_fd

    @staticmethod
    def _open_child_dir(parent_fd: int, name: str) -> int | None:
        try:
            return os.open(name, _DIR_OPEN_FLAGS, dir_fd=parent_fd)
        except FileNotFoundError:
            return None
        except OSError as exc:
            if exc.errno in {errno.ELOOP, errno.ENOTDIR}:
                raise ProviderLocalRuntimeRefused(
                    "secret_reference_invalid",
                    f"secret custody directory component {name!r} is not a real directory",
                ) from exc
            raise

    @contextlib.contextmanager
    def _locked(self) -> Iterator[tuple[int, int]]:
        root_fd = self._open_root_fd()
        meta_fd: int | None = None
        lock_fd: int | None = None
        try:
            os.fchmod(root_fd, 0o700)
            meta_fd = self._ensure_child_dir(root_fd, _META_DIR_NAME)
            try:
                lock_fd = os.open(
                    _LOCK_FILE_NAME,
                    os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0),
                    0o600,
                    dir_fd=meta_fd,
                )
            except OSError as exc:
                if exc.errno == errno.ELOOP:
                    raise ProviderLocalRuntimeRefused(
                        "secret_reference_invalid", "secret store lock file may not be a symlink"
                    ) from exc
                raise
            os.fchmod(lock_fd, 0o600)
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            yield root_fd, meta_fd
        finally:
            if lock_fd is not None:
                with contextlib.suppress(OSError):
                    fcntl.flock(lock_fd, fcntl.LOCK_UN)
                os.close(lock_fd)
            if meta_fd is not None:
                os.close(meta_fd)
            os.close(root_fd)

    @staticmethod
    def _meta_filename(realm: str, name: str) -> str:
        return f"{_identity_digest(realm, name)}.json"

    def _read_meta_file(
        self,
        meta_fd: int,
        filename: str,
        *,
        expected_realm: str | None = None,
        expected_name: str | None = None,
    ) -> dict[str, Any] | None:
        try:
            fd = os.open(filename, _FILE_READ_FLAGS, dir_fd=meta_fd)
        except FileNotFoundError:
            return None
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise ProviderLocalRuntimeRefused(
                    "secret_reference_invalid", "secret custody metadata may not be a symlink"
                ) from exc
            raise ProviderLocalRuntimeRefused(
                "secret_reference_invalid", "secret custody metadata could not be opened"
            ) from exc
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise ProviderLocalRuntimeRefused(
                    "secret_reference_invalid", "secret custody metadata is not a regular file"
                )
            with os.fdopen(fd, "rb") as handle:
                fd = -1
                parsed = json.loads(handle.read().decode("utf-8"))
        except ProviderLocalRuntimeRefused:
            if fd != -1:
                os.close(fd)
            raise
        except (OSError, ValueError) as exc:
            if fd != -1:
                os.close(fd)
            raise ProviderLocalRuntimeRefused(
                "secret_reference_invalid", "secret custody metadata is corrupt"
            ) from exc
        validated = _validate_meta(
            parsed, expected_realm=expected_realm, expected_name=expected_name
        )
        if filename != self._meta_filename(validated["realm"], validated["name"]):
            raise ProviderLocalRuntimeRefused(
                "secret_reference_invalid", "secret custody metadata filename mismatch"
            )
        return validated

    def _read_meta(self, meta_fd: int, realm: str, name: str) -> dict[str, Any] | None:
        return self._read_meta_file(
            meta_fd,
            self._meta_filename(realm, name),
            expected_realm=realm,
            expected_name=name,
        )

    def _read_active_pointer(self, meta_fd: int, realm: str, name: str) -> tuple[bool, str | None]:
        """Read the O(1) active pointer file without loading epoch history."""

        active_fd = self._open_child_dir(meta_fd, _ACTIVE_DIR_NAME)
        if active_fd is None:
            return False, None
        try:
            filename = self._meta_filename(realm, name)
            try:
                fd = os.open(filename, _FILE_READ_FLAGS, dir_fd=active_fd)
            except FileNotFoundError:
                return False, None
            except OSError as exc:
                if exc.errno == errno.ELOOP:
                    raise ProviderLocalRuntimeRefused(
                        "secret_reference_invalid",
                        "secret custody active pointer may not be a symlink",
                    ) from exc
                raise ProviderLocalRuntimeRefused(
                    "secret_reference_invalid", "secret custody active pointer could not be opened"
                ) from exc
            try:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode):
                    raise ProviderLocalRuntimeRefused(
                        "secret_reference_invalid",
                        "secret custody active pointer is not a regular file",
                    )
                with os.fdopen(fd, "rb") as handle:
                    fd = -1
                    parsed = json.loads(handle.read().decode("utf-8"))
            except ProviderLocalRuntimeRefused:
                if fd != -1:
                    os.close(fd)
                raise
            except (OSError, ValueError) as exc:
                if fd != -1:
                    os.close(fd)
                raise ProviderLocalRuntimeRefused(
                    "secret_reference_invalid", "secret custody active pointer is corrupt"
                ) from exc
            return True, _validate_active_pointer(parsed, expected_realm=realm, expected_name=name)
        finally:
            os.close(active_fd)

    def _stage_json_file(self, parent_fd: int, payload_obj: dict[str, Any]) -> str:
        tmp_name = f".tmp-{py_secrets.token_hex(8)}"
        fd = os.open(
            tmp_name,
            os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0),
            0o600,
            dir_fd=parent_fd,
        )
        try:
            os.fchmod(fd, 0o600)
            payload = _EXACT_SECRET_JSON_ENCODER.encode(payload_obj).encode("utf-8")
            with os.fdopen(fd, "wb") as handle:
                fd = -1
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            return tmp_name
        except BaseException:
            if fd != -1:
                os.close(fd)
            with contextlib.suppress(FileNotFoundError):
                os.unlink(tmp_name, dir_fd=parent_fd)
            raise

    def _write_json_atomic(
        self,
        parent_fd: int,
        filename: str,
        payload_obj: dict[str, Any],
        *,
        sync_dir: bool = True,
        on_published: Callable[[], None] | None = None,
    ) -> None:
        tmp_name = self._stage_json_file(parent_fd, payload_obj)
        try:
            os.replace(tmp_name, filename, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
            if on_published is not None:
                on_published()
            if sync_dir:
                os.fsync(parent_fd)
        finally:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(tmp_name, dir_fd=parent_fd)

    def _write_meta(
        self,
        meta_fd: int,
        realm: str,
        name: str,
        data: dict[str, Any],
        *,
        sync_dir: bool = True,
        on_published: Callable[[], None] | None = None,
    ) -> None:
        validated = _validate_meta(data, expected_realm=realm, expected_name=name)
        self._write_json_atomic(
            meta_fd,
            self._meta_filename(realm, name),
            validated,
            sync_dir=sync_dir,
            on_published=on_published,
        )

    def _create_live_marker(self, meta_fd: int, realm: str, name: str, epoch: str) -> None:
        digest = _identity_digest(realm, name)
        marker = _live_marker_filename(epoch)
        live_fd = self._ensure_child_dir(meta_fd, _LIVE_DIR_NAME)
        try:
            item_live_fd = self._ensure_child_dir(live_fd, digest)
            try:
                fd = os.open(
                    marker,
                    os.O_CREAT | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0),
                    0o600,
                    dir_fd=item_live_fd,
                )
                try:
                    os.fchmod(fd, 0o600)
                    os.fsync(fd)
                finally:
                    os.close(fd)
                os.fsync(item_live_fd)
            finally:
                os.close(item_live_fd)
            os.fsync(live_fd)
        finally:
            os.close(live_fd)

    def _remove_live_markers(
        self,
        meta_fd: int,
        realm: str,
        name: str,
        epochs: list[str],
        *,
        prune_dir: bool,
    ) -> None:
        digest = _identity_digest(realm, name)
        live_fd = self._open_child_dir(meta_fd, _LIVE_DIR_NAME)
        if live_fd is None:
            return
        try:
            item_live_fd = self._open_child_dir(live_fd, digest)
            if item_live_fd is None:
                return
            try:
                for item in epochs:
                    with contextlib.suppress(FileNotFoundError):
                        os.unlink(_live_marker_filename(item), dir_fd=item_live_fd)
                os.fsync(item_live_fd)
            finally:
                os.close(item_live_fd)
            if prune_dir:
                with contextlib.suppress(OSError):
                    os.rmdir(digest, dir_fd=live_fd)
            os.fsync(live_fd)
        finally:
            os.close(live_fd)

    def _live_marker_exists_fd(self, root_fd: int, realm: str, name: str, epoch: str) -> bool:
        meta_fd = self._open_child_dir(root_fd, _META_DIR_NAME)
        if meta_fd is None:
            return False
        try:
            live_fd = self._open_child_dir(meta_fd, _LIVE_DIR_NAME)
            if live_fd is None:
                return False
            try:
                item_live_fd = self._open_child_dir(live_fd, _identity_digest(realm, name))
                if item_live_fd is None:
                    return False
                try:
                    try:
                        st = os.lstat(_live_marker_filename(epoch), dir_fd=item_live_fd)
                    except FileNotFoundError:
                        return False
                    if stat.S_ISLNK(st.st_mode):
                        raise ProviderLocalRuntimeRefused(
                            "secret_reference_invalid",
                            "secret custody live marker may not be a symlink",
                        )
                    return stat.S_ISREG(st.st_mode)
                finally:
                    os.close(item_live_fd)
            finally:
                os.close(live_fd)
        finally:
            os.close(meta_fd)

    def _set_pending(self, meta_fd: int, digest: str) -> None:
        pending_fd = self._ensure_child_dir(meta_fd, _PENDING_DIR_NAME)
        try:
            fd = os.open(
                digest,
                os.O_CREAT | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0),
                0o600,
                dir_fd=pending_fd,
            )
            try:
                os.fchmod(fd, 0o600)
                os.fsync(fd)
            finally:
                os.close(fd)
            os.fsync(pending_fd)
        finally:
            os.close(pending_fd)
        os.fsync(meta_fd)

    def _cleanup_tmp_digest(self, root_fd: int, digest: str) -> None:
        """Durably remove any unpublished staging files under ``.tmp/<digest>/``."""

        tmp_fd = self._open_child_dir(root_fd, _TMP_DIR_NAME)
        if tmp_fd is None:
            return
        try:
            stage_dir_fd = self._open_child_dir(tmp_fd, digest)
            if stage_dir_fd is not None:
                try:
                    for entry in os.listdir(stage_dir_fd):
                        with contextlib.suppress(FileNotFoundError):
                            os.unlink(entry, dir_fd=stage_dir_fd)
                    os.fsync(stage_dir_fd)
                finally:
                    os.close(stage_dir_fd)
                with contextlib.suppress(FileNotFoundError, OSError):
                    os.rmdir(digest, dir_fd=tmp_fd)
            os.fsync(tmp_fd)
        finally:
            os.close(tmp_fd)

    def _clear_pending(self, meta_fd: int, digest: str) -> None:
        pending_fd = self._open_child_dir(meta_fd, _PENDING_DIR_NAME)
        if pending_fd is None:
            return
        try:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(digest, dir_fd=pending_fd)
            os.fsync(pending_fd)
        finally:
            os.close(pending_fd)

    def _has_pending_fd(self, root_fd: int, digest: str) -> bool:
        meta_fd = self._open_child_dir(root_fd, _META_DIR_NAME)
        if meta_fd is None:
            return False
        try:
            pending_fd = self._open_child_dir(meta_fd, _PENDING_DIR_NAME)
            if pending_fd is None:
                return False
            try:
                try:
                    st = os.lstat(digest, dir_fd=pending_fd)
                except FileNotFoundError:
                    return False
                if stat.S_ISLNK(st.st_mode):
                    raise ProviderLocalRuntimeRefused(
                        "secret_reference_invalid",
                        "secret custody pending marker may not be a symlink",
                    )
                return True
            finally:
                os.close(pending_fd)
        finally:
            os.close(meta_fd)

    def _reconcile_digest(self, root_fd: int, meta_fd: int, digest: str) -> None:
        """Reconcile active pointer, live markers, and material files from authoritative .meta."""

        meta = self._read_meta_file(meta_fd, f"{digest}.json")
        # Make authoritative .meta durable BEFORE any destructive cleanup.
        os.fsync(meta_fd)
        if meta is None:
            active_fd = self._open_child_dir(meta_fd, _ACTIVE_DIR_NAME)
            if active_fd is not None:
                try:
                    with contextlib.suppress(FileNotFoundError):
                        os.unlink(f"{digest}.json", dir_fd=active_fd)
                    os.fsync(active_fd)
                finally:
                    os.close(active_fd)
            live_fd = self._open_child_dir(meta_fd, _LIVE_DIR_NAME)
            if live_fd is not None:
                try:
                    item_live_fd = self._open_child_dir(live_fd, digest)
                    if item_live_fd is not None:
                        try:
                            for entry in os.listdir(item_live_fd):
                                with contextlib.suppress(FileNotFoundError):
                                    os.unlink(entry, dir_fd=item_live_fd)
                            os.fsync(item_live_fd)
                        finally:
                            os.close(item_live_fd)
                    with contextlib.suppress(OSError):
                        os.rmdir(digest, dir_fd=live_fd)
                    os.fsync(live_fd)
                finally:
                    os.close(live_fd)
            items_fd = self._open_child_dir(root_fd, _ITEMS_DIR_NAME)
            if items_fd is not None:
                try:
                    item_fd = self._open_child_dir(items_fd, digest)
                    if item_fd is not None:
                        try:
                            for entry in os.listdir(item_fd):
                                with contextlib.suppress(FileNotFoundError):
                                    os.unlink(entry, dir_fd=item_fd)
                            os.fsync(item_fd)
                        finally:
                            os.close(item_fd)
                    with contextlib.suppress(OSError):
                        os.rmdir(digest, dir_fd=items_fd)
                    os.fsync(items_fd)
                finally:
                    os.close(items_fd)
            self._cleanup_tmp_digest(root_fd, digest)
            os.fsync(root_fd)
            os.fsync(meta_fd)
            self._clear_pending(meta_fd, digest)
            return

        realm = meta["realm"]
        name = meta["name"]
        live_epochs = list(meta["live_epochs"])
        active = meta["active"]
        active_fd = self._ensure_child_dir(meta_fd, _ACTIVE_DIR_NAME)
        try:
            self._write_json_atomic(
                active_fd,
                f"{digest}.json",
                {"version": 1, "realm": realm, "name": name, "active": active},
                sync_dir=True,
            )
        finally:
            os.close(active_fd)

        expected_markers = {_live_marker_filename(item) for item in live_epochs}
        if expected_markers:
            live_fd = self._ensure_child_dir(meta_fd, _LIVE_DIR_NAME)
            try:
                item_live_fd = self._ensure_child_dir(live_fd, digest)
                try:
                    existing_markers = set(os.listdir(item_live_fd))
                    for stale in existing_markers - expected_markers:
                        with contextlib.suppress(FileNotFoundError):
                            os.unlink(stale, dir_fd=item_live_fd)
                    for needed in expected_markers - existing_markers:
                        fd = os.open(
                            needed,
                            os.O_CREAT | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0),
                            0o600,
                            dir_fd=item_live_fd,
                        )
                        try:
                            os.fchmod(fd, 0o600)
                        finally:
                            os.close(fd)
                    os.fsync(item_live_fd)
                finally:
                    os.close(item_live_fd)
                os.fsync(live_fd)
            finally:
                os.close(live_fd)
        else:
            live_fd = self._open_child_dir(meta_fd, _LIVE_DIR_NAME)
            if live_fd is not None:
                try:
                    item_live_fd = self._open_child_dir(live_fd, digest)
                    if item_live_fd is not None:
                        try:
                            for entry in os.listdir(item_live_fd):
                                with contextlib.suppress(FileNotFoundError):
                                    os.unlink(entry, dir_fd=item_live_fd)
                            os.fsync(item_live_fd)
                        finally:
                            os.close(item_live_fd)
                    with contextlib.suppress(OSError):
                        os.rmdir(digest, dir_fd=live_fd)
                    os.fsync(live_fd)
                finally:
                    os.close(live_fd)

        expected_items = {_epoch_filename(item) for item in live_epochs}
        items_fd = self._open_child_dir(root_fd, _ITEMS_DIR_NAME)
        if items_fd is not None:
            try:
                item_fd = self._open_child_dir(items_fd, digest)
                if item_fd is not None:
                    try:
                        for entry in os.listdir(item_fd):
                            if entry not in expected_items:
                                with contextlib.suppress(FileNotFoundError):
                                    os.unlink(entry, dir_fd=item_fd)
                        os.fsync(item_fd)
                    finally:
                        os.close(item_fd)
                if not expected_items:
                    with contextlib.suppress(OSError):
                        os.rmdir(digest, dir_fd=items_fd)
                os.fsync(items_fd)
            finally:
                os.close(items_fd)

        self._cleanup_tmp_digest(root_fd, digest)
        os.fsync(root_fd)
        os.fsync(meta_fd)
        self._clear_pending(meta_fd, digest)

    def _reconcile_if_pending(self, digest: str) -> None:
        with self._locked() as (root_fd, meta_fd):
            if self._has_pending_fd(root_fd, digest):
                self._reconcile_digest(root_fd, meta_fd, digest)

    def _reconcile_all_pending_if_any(self, root_fd: int) -> None:
        meta_fd = self._open_child_dir(root_fd, _META_DIR_NAME)
        if meta_fd is None:
            return
        try:
            pending_fd = self._open_child_dir(meta_fd, _PENDING_DIR_NAME)
            if pending_fd is None:
                return
            try:
                entries = [e for e in os.listdir(pending_fd) if not e.startswith(".")]
            finally:
                os.close(pending_fd)
        finally:
            os.close(meta_fd)
        if not entries:
            return
        with self._locked() as (locked_root_fd, locked_meta_fd):
            pending_fd = self._open_child_dir(locked_meta_fd, _PENDING_DIR_NAME)
            if pending_fd is None:
                return
            try:
                live_entries = [e for e in os.listdir(pending_fd) if not e.startswith(".")]
            finally:
                os.close(pending_fd)
            for digest in sorted(live_entries):
                self._reconcile_digest(locked_root_fd, locked_meta_fd, digest)

    def _write_epoch_exclusive(
        self,
        root_fd: int,
        realm: str,
        name: str,
        epoch: str,
        material: str,
        *,
        recover_uncommitted: bool = False,
    ) -> None:
        digest = _identity_digest(realm, name)
        epoch_file = _epoch_filename(epoch)
        items_fd = self._ensure_child_dir(root_fd, _ITEMS_DIR_NAME)
        try:
            item_fd = self._ensure_child_dir(items_fd, digest)
            try:
                if recover_uncommitted:
                    try:
                        orphan = os.lstat(epoch_file, dir_fd=item_fd)
                    except FileNotFoundError:
                        orphan = None
                    if orphan is not None:
                        if not stat.S_ISREG(orphan.st_mode):
                            raise ProviderLocalRuntimeRefused(
                                "secret_reference_invalid",
                                "secret custody target is not a regular file",
                            )
                        os.unlink(epoch_file, dir_fd=item_fd)
                tmp_fd = self._ensure_child_dir(root_fd, _TMP_DIR_NAME)
                try:
                    stage_dir_fd = self._ensure_child_dir(tmp_fd, digest)
                    try:
                        stage_name = f"stage-{py_secrets.token_hex(12)}"
                        fd = os.open(
                            stage_name,
                            os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0),
                            0o600,
                            dir_fd=stage_dir_fd,
                        )
                        try:
                            os.fchmod(fd, 0o600)
                            with os.fdopen(fd, "wb") as handle:
                                fd = -1
                                handle.write(material.encode("utf-8"))
                                handle.flush()
                                os.fsync(handle.fileno())
                            try:
                                os.link(
                                    stage_name,
                                    epoch_file,
                                    src_dir_fd=stage_dir_fd,
                                    dst_dir_fd=item_fd,
                                )
                            except FileExistsError as exc:
                                raise ProviderLocalRuntimeRefused(
                                    "secret_reference_invalid",
                                    f"secret epoch {epoch!r} for {realm}/{name} already exists; "
                                    "epochs are immutable",
                                ) from exc
                            os.fsync(item_fd)
                            os.unlink(stage_name, dir_fd=stage_dir_fd)
                            os.fsync(stage_dir_fd)
                        finally:
                            if fd != -1:
                                os.close(fd)
                            with contextlib.suppress(FileNotFoundError):
                                os.unlink(stage_name, dir_fd=stage_dir_fd)
                    finally:
                        os.close(stage_dir_fd)
                    with contextlib.suppress(FileNotFoundError):
                        os.rmdir(digest, dir_fd=tmp_fd)
                    os.fsync(tmp_fd)
                finally:
                    os.close(tmp_fd)
            finally:
                os.close(item_fd)
            os.fsync(items_fd)
        finally:
            os.close(items_fd)

    def _cleanup_uncommitted_epoch(self, root_fd: int, realm: str, name: str, epoch: str) -> bool:
        """Durably remove uncommitted material and staging files; return False if cleanup failed."""

        digest = _identity_digest(realm, name)
        epoch_file = _epoch_filename(epoch)
        try:
            self._cleanup_tmp_digest(root_fd, digest)
            items_fd = self._open_child_dir(root_fd, _ITEMS_DIR_NAME)
            if items_fd is not None:
                try:
                    item_fd = self._open_child_dir(items_fd, digest)
                    if item_fd is not None:
                        try:
                            with contextlib.suppress(FileNotFoundError):
                                os.unlink(epoch_file, dir_fd=item_fd)
                            os.fsync(item_fd)
                        finally:
                            os.close(item_fd)
                        with contextlib.suppress(OSError):
                            os.rmdir(digest, dir_fd=items_fd)
                    os.fsync(items_fd)
                finally:
                    os.close(items_fd)
        except (OSError, ProviderLocalRuntimeRefused):
            return False
        return True

    def store_next(
        self,
        realm: str,
        name: str,
        material: str,
        *,
        epoch: str | None = None,
        set_active: bool = True,
    ) -> ProviderSecretReference:
        """Atomically allocate (or validate) an immutable epoch and store secret material."""

        ProviderSecretBindingIdentity(realm=realm, name=name)
        _validate_store_component(realm, "realm")
        _validate_store_component(name, "name")
        if epoch is not None:
            ProviderSecretReference(realm=realm, name=name, epoch=epoch, resolver_kind="file")
            _validate_store_component(epoch, "epoch")
        digest = _identity_digest(realm, name)
        with self._locked() as (root_fd, meta_fd):
            if self._has_pending_fd(root_fd, digest):
                self._reconcile_digest(root_fd, meta_fd, digest)
            meta = self._read_meta(meta_fd, realm, name)
            if meta is None:
                used: set[str] = set()
                live: set[str] = set()
                next_seq = 1
                current_active: str | None = None
            else:
                used = set(meta["used_epochs"])
                live = set(meta["live_epochs"])
                next_seq = int(meta["next_seq"])
                current_active = meta["active"]
            if epoch is None:
                chosen_epoch = str(next_seq)
            else:
                if epoch in used:
                    raise ProviderLocalRuntimeRefused(
                        "secret_reference_invalid",
                        f"secret epoch {epoch!r} for {realm}/{name} was already used; "
                        "epochs are immutable and cannot be overwritten or reused",
                    )
                chosen_epoch = epoch
            used.add(chosen_epoch)
            live.add(chosen_epoch)
            chosen_next = (
                int(chosen_epoch) + 1
                if (chosen_epoch.isascii() and chosen_epoch.isdigit())
                else next_seq
            )
            new_next_seq = max(next_seq, chosen_next)
            new_active = chosen_epoch if set_active else current_active
            # Create the pending recovery marker BEFORE writing any secret material so
            # marker-creation failure (e.g. ENOSPC) leaves zero secret bytes on disk.
            self._set_pending(meta_fd, digest)
            active_fd: int | None = None
            active_filename = self._meta_filename(realm, name)
            active_tmp: str | None = None
            try:
                self._write_epoch_exclusive(
                    root_fd,
                    realm,
                    name,
                    chosen_epoch,
                    material,
                    recover_uncommitted=True,
                )
                active_fd = self._ensure_child_dir(meta_fd, _ACTIVE_DIR_NAME)
                active_tmp = self._stage_json_file(
                    active_fd,
                    {"version": 1, "realm": realm, "name": name, "active": new_active},
                )

                # Commit authoritative .meta AND fsync(.meta) BEFORE publishing derived
                # live/active views; the pending marker guarantees reconciliation on any
                # interruption between rename and marker removal.
                self._write_meta(
                    meta_fd,
                    realm,
                    name,
                    {
                        "version": 1,
                        "realm": realm,
                        "name": name,
                        "active": new_active,
                        "next_seq": new_next_seq,
                        "live_epochs": sorted(live, key=_epoch_sort_key),
                        "used_epochs": sorted(used, key=_epoch_sort_key),
                    },
                    sync_dir=True,
                )
                self._create_live_marker(meta_fd, realm, name, chosen_epoch)
                os.replace(
                    active_tmp,
                    active_filename,
                    src_dir_fd=active_fd,
                    dst_dir_fd=active_fd,
                )
                os.fsync(active_fd)
                self._clear_pending(meta_fd, digest)
            except BaseException:
                # Decide pre- vs post-rename rollback strictly from committed on-disk
                # .meta (never an in-memory boolean that an async signal can preempt),
                # and keep the pending marker unless rollback cleanup succeeded durably.
                try:
                    committed = self._read_meta(meta_fd, realm, name)
                except BaseException:
                    meta_matches_pre = False
                else:
                    meta_matches_pre = committed == meta
                if meta_matches_pre and self._cleanup_uncommitted_epoch(
                    root_fd, realm, name, chosen_epoch
                ):
                    with contextlib.suppress(OSError):
                        self._clear_pending(meta_fd, digest)
                raise
            finally:
                if active_fd is not None:
                    if active_tmp is not None:
                        with contextlib.suppress(FileNotFoundError):
                            os.unlink(active_tmp, dir_fd=active_fd)
                    os.close(active_fd)
            return ProviderSecretReference(
                realm=realm,
                name=name,
                epoch=chosen_epoch,
                resolver_kind="file",
            )

    def put(
        self,
        reference: ProviderSecretReference,
        material: str,
        *,
        set_active: bool = True,
    ) -> None:
        if reference.resolver_kind != self.resolver_kind:
            raise ProviderLocalRuntimeRefused(
                "secret_reference_invalid", "file store received a non-file reference"
            )
        self.store_next(
            reference.realm,
            reference.name,
            material,
            epoch=reference.epoch,
            set_active=set_active,
        )

    def _epoch_file_exists_fd(self, root_fd: int, realm: str, name: str, epoch: str) -> bool:
        items_fd = self._open_child_dir(root_fd, _ITEMS_DIR_NAME)
        if items_fd is None:
            return False
        try:
            item_fd = self._open_child_dir(items_fd, _identity_digest(realm, name))
            if item_fd is None:
                return False
            try:
                try:
                    st = os.lstat(_epoch_filename(epoch), dir_fd=item_fd)
                except FileNotFoundError:
                    return False
                if stat.S_ISLNK(st.st_mode):
                    raise ProviderLocalRuntimeRefused(
                        "secret_reference_invalid",
                        "file secret target may not be a symlink",
                    )
                return stat.S_ISREG(st.st_mode)
            finally:
                os.close(item_fd)
        finally:
            os.close(items_fd)

    def exists(self, reference: ProviderSecretReference) -> bool:
        _validate_store_component(reference.realm, "realm")
        _validate_store_component(reference.name, "name")
        _validate_store_component(reference.epoch, "epoch")
        digest = _identity_digest(reference.realm, reference.name)
        root_fd = self._open_root_fd()
        try:
            if self._has_pending_fd(root_fd, digest):
                self._reconcile_if_pending(digest)
            if not self._live_marker_exists_fd(
                root_fd, reference.realm, reference.name, reference.epoch
            ):
                return False
            return self._epoch_file_exists_fd(
                root_fd, reference.realm, reference.name, reference.epoch
            )
        finally:
            os.close(root_fd)

    def active_epoch(self, realm: str, name: str) -> str | None:
        ProviderSecretBindingIdentity(realm=realm, name=name)
        _validate_store_component(realm, "realm")
        _validate_store_component(name, "name")
        digest = _identity_digest(realm, name)
        root_fd = self._open_root_fd()
        try:
            if self._has_pending_fd(root_fd, digest):
                self._reconcile_if_pending(digest)
            meta_fd = self._open_child_dir(root_fd, _META_DIR_NAME)
            if meta_fd is None:
                return None
            try:
                found, active = self._read_active_pointer(meta_fd, realm, name)
            finally:
                os.close(meta_fd)
            if not found or active is None:
                return None
            if not self._epoch_file_exists_fd(root_fd, realm, name, active):
                return None
            return active
        finally:
            os.close(root_fd)

    def next_epoch(self, realm: str, name: str) -> str:
        ProviderSecretBindingIdentity(realm=realm, name=name)
        _validate_store_component(realm, "realm")
        _validate_store_component(name, "name")
        with self._locked() as (_root_fd, meta_fd):
            meta = self._read_meta(meta_fd, realm, name)
            if meta is None:
                return "1"
            return str(int(meta["next_seq"]))

    def list(self, *, realm: str | None = None) -> tuple[StoredProviderSecretMetadata, ...]:
        """Return metadata for every committed secret epoch without reading secret bytes."""

        if realm is not None:
            ProviderSecretBindingIdentity(realm=realm, name="placeholder")
            _validate_store_component(realm, "realm")
        entries: list[dict[str, Any]] = []
        root_fd = self._open_root_fd()
        try:
            self._reconcile_all_pending_if_any(root_fd)
            meta_fd = self._open_child_dir(root_fd, _META_DIR_NAME)
            if meta_fd is None:
                return ()
            try:
                for filename in sorted(os.listdir(meta_fd), key=lambda item: item.encode("utf-8")):
                    if filename.startswith(".") or not filename.endswith(".json"):
                        continue
                    meta = self._read_meta_file(meta_fd, filename)
                    if meta is None or not meta["live_epochs"]:
                        continue
                    if realm is not None and meta["realm"] != realm:
                        continue
                    entries.append(meta)
            finally:
                os.close(meta_fd)
        finally:
            os.close(root_fd)
        entries.sort(key=lambda item: (item["realm"].encode("utf-8"), item["name"].encode("utf-8")))
        rows: list[StoredProviderSecretMetadata] = []
        for meta in entries:
            secret_realm = meta["realm"]
            secret_name = meta["name"]
            active = meta["active"]
            digest = provider_secret_binding_identity_digest(
                ProviderSecretBindingIdentity(realm=secret_realm, name=secret_name)
            )
            for epoch in meta["live_epochs"]:
                rows.append(
                    StoredProviderSecretMetadata(
                        realm=secret_realm,
                        name=secret_name,
                        epoch=epoch,
                        active=epoch == active,
                        binding_identity_digest=digest,
                    )
                )
        return tuple(rows)

    def delete(self, realm: str, name: str, *, epoch: str | None = None) -> tuple[str, ...]:
        """Remove one epoch (or all epochs), preserving used-epoch monotonicity and pruning dirs."""

        if epoch is not None:
            ProviderSecretReference(realm=realm, name=name, epoch=epoch, resolver_kind="file")
            _validate_store_component(epoch, "epoch")
        else:
            ProviderSecretBindingIdentity(realm=realm, name=name)
        _validate_store_component(realm, "realm")
        _validate_store_component(name, "name")
        digest = _identity_digest(realm, name)
        with self._locked() as (root_fd, meta_fd):
            if self._has_pending_fd(root_fd, digest):
                self._reconcile_digest(root_fd, meta_fd, digest)
            meta = self._read_meta(meta_fd, realm, name)
            if meta is None:
                return ()
            live_before = list(meta["live_epochs"])
            targets = live_before if epoch is None else ([epoch] if epoch in live_before else [])
            if not targets:
                return ()
            # Verify existing target material files are regular files (not symlinks)
            # before modifying metadata. Missing files or missing item directories are
            # reconciled cleanly so retries always converge.
            items_fd = self._open_child_dir(root_fd, _ITEMS_DIR_NAME)
            if items_fd is not None:
                try:
                    item_fd = self._open_child_dir(items_fd, digest)
                    if item_fd is not None:
                        try:
                            for item in targets:
                                try:
                                    st = os.lstat(_epoch_filename(item), dir_fd=item_fd)
                                except FileNotFoundError:
                                    continue
                                if not stat.S_ISREG(st.st_mode):
                                    raise ProviderLocalRuntimeRefused(
                                        "secret_reference_invalid",
                                        f"secret epoch {item!r} is not a regular file",
                                    )
                        finally:
                            os.close(item_fd)
                finally:
                    os.close(items_fd)
            target_set = set(targets)
            remaining = [item for item in live_before if item not in target_set]
            new_active = (
                meta["active"]
                if meta["active"] in remaining
                else (remaining[-1] if remaining else None)
            )
            # Stage active pointer and commit authoritative deletion metadata FIRST so
            # a pre-publish metadata failure leaves existing material untouched and
            # retryable; post-publish cleanup runs immediately after rename before fsync.
            self._set_pending(meta_fd, digest)
            active_fd = self._ensure_child_dir(meta_fd, _ACTIVE_DIR_NAME)
            active_filename = self._meta_filename(realm, name)
            active_tmp: str | None = None
            try:
                active_tmp = self._stage_json_file(
                    active_fd,
                    {"version": 1, "realm": realm, "name": name, "active": new_active},
                )

                # Commit authoritative deletion .meta AND fsync(.meta) BEFORE any
                # destructive unlink of active/live/material files.
                self._write_meta(
                    meta_fd,
                    realm,
                    name,
                    {
                        "version": 1,
                        "realm": realm,
                        "name": name,
                        "active": new_active,
                        "next_seq": int(meta["next_seq"]),
                        "live_epochs": remaining,
                        "used_epochs": list(meta["used_epochs"]),
                    },
                    sync_dir=True,
                )
                os.replace(
                    active_tmp,
                    active_filename,
                    src_dir_fd=active_fd,
                    dst_dir_fd=active_fd,
                )
                os.fsync(active_fd)
                self._remove_live_markers(meta_fd, realm, name, targets, prune_dir=(not remaining))
                del_items_fd = self._open_child_dir(root_fd, _ITEMS_DIR_NAME)
                if del_items_fd is not None:
                    try:
                        del_item_fd = self._open_child_dir(del_items_fd, digest)
                        if del_item_fd is not None:
                            try:
                                for item in targets:
                                    with contextlib.suppress(FileNotFoundError):
                                        os.unlink(_epoch_filename(item), dir_fd=del_item_fd)
                                os.fsync(del_item_fd)
                            finally:
                                os.close(del_item_fd)
                        if not remaining:
                            with contextlib.suppress(OSError):
                                os.rmdir(digest, dir_fd=del_items_fd)
                        os.fsync(del_items_fd)
                    finally:
                        os.close(del_items_fd)
                self._clear_pending(meta_fd, digest)
            except BaseException:
                # Clear the pending marker ONLY if committed on-disk .meta is provably
                # unchanged (pre-rename); an interrupt right after os.replace preserves
                # the pending marker so the next call reconciles cleanly.
                try:
                    committed = self._read_meta(meta_fd, realm, name)
                except BaseException:
                    meta_matches_pre = False
                else:
                    meta_matches_pre = committed == meta
                if meta_matches_pre:
                    with contextlib.suppress(OSError):
                        self._clear_pending(meta_fd, digest)
                raise
            finally:
                if active_tmp is not None:
                    with contextlib.suppress(FileNotFoundError):
                        os.unlink(active_tmp, dir_fd=active_fd)
                os.close(active_fd)
            return tuple(targets)

    def resolve(self, reference: ProviderSecretReference) -> str:
        _validate_store_component(reference.realm, "realm")
        _validate_store_component(reference.name, "name")
        _validate_store_component(reference.epoch, "epoch")
        digest = _identity_digest(reference.realm, reference.name)
        root_fd = self._open_root_fd()
        try:
            if self._has_pending_fd(root_fd, digest):
                self._reconcile_if_pending(digest)
            if not self._live_marker_exists_fd(
                root_fd, reference.realm, reference.name, reference.epoch
            ):
                raise ProviderLocalRuntimeRefused(
                    "secret_epoch_unavailable", f"file secret epoch {reference.epoch!r} absent"
                )
            items_fd = self._open_child_dir(root_fd, _ITEMS_DIR_NAME)
            if items_fd is None:
                raise ProviderLocalRuntimeRefused(
                    "secret_epoch_unavailable", f"file secret epoch {reference.epoch!r} absent"
                )
            try:
                item_fd = self._open_child_dir(
                    items_fd, _identity_digest(reference.realm, reference.name)
                )
                if item_fd is None:
                    raise ProviderLocalRuntimeRefused(
                        "secret_epoch_unavailable",
                        f"file secret epoch {reference.epoch!r} absent",
                    )
                try:
                    try:
                        fd = os.open(
                            _epoch_filename(reference.epoch), _FILE_READ_FLAGS, dir_fd=item_fd
                        )
                    except FileNotFoundError as exc:
                        raise ProviderLocalRuntimeRefused(
                            "secret_epoch_unavailable",
                            f"file secret epoch {reference.epoch!r} absent",
                        ) from exc
                    except OSError as exc:
                        if exc.errno == errno.ELOOP:
                            raise ProviderLocalRuntimeRefused(
                                "secret_reference_invalid",
                                "file secret target may not be a symlink",
                            ) from exc
                        raise ProviderLocalRuntimeRefused(
                            "secret_epoch_unavailable",
                            f"file secret epoch {reference.epoch!r} absent",
                        ) from exc
                    try:
                        st = os.fstat(fd)
                        if not stat.S_ISREG(st.st_mode):
                            raise ProviderLocalRuntimeRefused(
                                "secret_reference_invalid",
                                "file secret target must be a regular file",
                            )
                        with os.fdopen(fd, "rb") as handle:
                            fd = -1
                            return handle.read().decode("utf-8")
                    finally:
                        if fd != -1:
                            os.close(fd)
                finally:
                    os.close(item_fd)
            finally:
                os.close(items_fd)
        finally:
            os.close(root_fd)


_SECRET_RESOLVER_KIND_RE = re.compile(r"^[a-z][a-z0-9_.-]{0,63}$")
_BUILTIN_SECRET_RESOLVER_ORDER: tuple[str, ...] = ("file", "environment")
_BUILTIN_SECRET_RESOLVER_KINDS: frozenset[str] = frozenset(_BUILTIN_SECRET_RESOLVER_ORDER)
_ALLOWED_PLUGGABLE_SECRET_REFUSAL_CODES: frozenset[str] = frozenset(
    {
        "secret_epoch_unavailable",
        "secret_reference_invalid",
        "secret_resolver_not_installed",
        "secret_bundle_too_large",
    }
)


class ProviderSecretResolverRegistry:
    def __init__(
        self,
        resolvers: tuple[ProviderSecretResolverProtocol, ...],
        *,
        default_order: tuple[str, ...] | None = None,
    ) -> None:
        indexed: dict[str, ProviderSecretResolverProtocol] = {}
        for resolver in resolvers:
            kind = resolver.resolver_kind
            if not isinstance(kind, str) or _SECRET_RESOLVER_KIND_RE.fullmatch(kind) is None:
                raise ValueError(
                    f"secret resolver_kind {kind!r} is not a canonical lowercase identifier"
                )
            if kind in indexed:
                raise ValueError(f"duplicate provider secret resolver_kind {kind!r}")
            indexed[kind] = resolver
        self._resolvers = indexed
        if default_order is not None:
            if len(default_order) != len(set(default_order)):
                raise ValueError("default_order secret resolver kinds must be unique")
            for kind in default_order:
                if not isinstance(kind, str) or _SECRET_RESOLVER_KIND_RE.fullmatch(kind) is None:
                    raise ValueError(
                        f"secret resolver_kind {kind!r} is not a canonical lowercase identifier"
                    )
            self._default_order: tuple[str, ...] | None = tuple(default_order)
        else:
            self._default_order = None

    def _portable_order(self, *, secret_ref: str) -> tuple[str, ...]:
        """Dispatch order for portable ``resolver_kind=None`` references.

        When no explicit ``default_order`` is set, registered pluggable resolvers
        run first (in registration order) ahead of built-in ``("file", "environment")``,
        preserving the local default when no pluggable resolver is registered.
        """

        if self._default_order is not None:
            for kind in self._default_order:
                if kind not in self._resolvers:
                    raise ProviderLocalRuntimeRefused(
                        "secret_resolver_not_installed",
                        f"secret resolver {kind!r} is not installed",
                        details={"secret_ref": secret_ref, "resolver_kind": kind},
                    )
            return self._default_order
        pluggable = tuple(
            kind for kind in self._resolvers if kind not in _BUILTIN_SECRET_RESOLVER_ORDER
        )
        builtins = tuple(kind for kind in _BUILTIN_SECRET_RESOLVER_ORDER if kind in self._resolvers)
        return pluggable + builtins

    @staticmethod
    def _sanitize_resolver_refusal(
        exc: ProviderLocalRuntimeRefused,
        *,
        kind: str,
        secret_ref: str | None = None,
        epoch: str | None = None,
    ) -> ProviderLocalRuntimeRefused:
        """Pass built-in refusals intact; redact arbitrary pluggable refusal text/details."""

        if kind in _BUILTIN_SECRET_RESOLVER_KINDS:
            return exc
        code = (
            exc.code
            if exc.code in _ALLOWED_PLUGGABLE_SECRET_REFUSAL_CODES
            else "secret_epoch_unavailable"
        )
        details: dict[str, Any] = {"resolver_kind": kind}
        if secret_ref is not None:
            details["secret_ref"] = secret_ref
        if epoch is not None:
            details["epoch"] = epoch
        subject = f" for {secret_ref}" if secret_ref is not None else ""
        return ProviderLocalRuntimeRefused(
            code,
            f"secret custody refusal from {kind}{subject} ({code})",
            details=details,
        )

    @classmethod
    def _active_epoch(
        cls,
        resolver: ProviderSecretResolverProtocol,
        realm: str,
        name: str,
        *,
        kind: str,
    ) -> str | None:
        secret_ref = f"{realm}/{name}"
        try:
            active_fn = getattr(resolver, "active_epoch", None)
            if active_fn is None:
                return None
            epoch = active_fn(realm, name)
        except ProviderLocalRuntimeRefused as exc:
            if kind in _BUILTIN_SECRET_RESOLVER_KINDS:
                raise
            raise cls._sanitize_resolver_refusal(exc, kind=kind, secret_ref=secret_ref) from None
        except Exception as exc:  # noqa: BLE001 - never leak foreign secret/token text
            raise ProviderLocalRuntimeRefused(
                "secret_epoch_unavailable",
                f"secret {secret_ref} metadata lookup failed in {kind} "
                f"custody ({type(exc).__name__})",
                details={
                    "secret_ref": secret_ref,
                    "resolver_kind": kind,
                },
            ) from None
        if epoch is not None and not isinstance(epoch, str):
            raise ProviderLocalRuntimeRefused(
                "secret_reference_invalid",
                f"secret {secret_ref} returned a non-string epoch from {kind} custody",
                details={
                    "secret_ref": secret_ref,
                    "resolver_kind": kind,
                },
            )
        return epoch

    @staticmethod
    def _build_reference(
        *,
        realm: str,
        name: str,
        epoch: str,
        purpose: str,
        resolver_kind: str,
    ) -> ProviderSecretReference:
        try:
            return ProviderSecretReference(
                realm=realm,
                name=name,
                epoch=epoch,
                purpose=purpose,
                resolver_kind=resolver_kind,
            )
        except ValidationError:
            raise ProviderLocalRuntimeRefused(
                "secret_reference_invalid",
                f"secret {realm}/{name} returned an invalid epoch from {resolver_kind} custody",
                details={"secret_ref": f"{realm}/{name}", "resolver_kind": resolver_kind},
            ) from None

    def resolve_binding(
        self,
        realm: str,
        name: str,
        *,
        resolver_kind: str | None = None,
        purpose: str = "",
    ) -> ProviderSecretReference:
        """Resolve logical ``(realm, name)`` to an active custody epoch without reading bytes."""

        secret_ref = f"{realm}/{name}"
        if resolver_kind is not None:
            resolver = self._resolvers.get(resolver_kind)
            if resolver is None:
                raise ProviderLocalRuntimeRefused(
                    "secret_resolver_not_installed",
                    f"secret resolver {resolver_kind!r} is not installed",
                    details={"secret_ref": secret_ref, "resolver_kind": resolver_kind},
                )
            epoch = self._active_epoch(resolver, realm, name, kind=resolver_kind)
            if epoch is None:
                raise ProviderLocalRuntimeRefused(
                    "secret_epoch_unavailable",
                    f"secret {secret_ref} has no active epoch in {resolver_kind} custody",
                    details={"secret_ref": secret_ref, "resolver_kind": resolver_kind},
                )
            return self._build_reference(
                realm=realm,
                name=name,
                epoch=epoch,
                purpose=purpose,
                resolver_kind=resolver_kind,
            )
        installed = self._portable_order(secret_ref=secret_ref)
        if not installed:
            raise ProviderLocalRuntimeRefused(
                "secret_resolver_not_installed",
                "no secret resolver is installed",
                details={"secret_ref": secret_ref},
            )
        for kind in installed:
            resolver = self._resolvers[kind]
            epoch = self._active_epoch(resolver, realm, name, kind=kind)
            if epoch is not None:
                return self._build_reference(
                    realm=realm,
                    name=name,
                    epoch=epoch,
                    purpose=purpose,
                    resolver_kind=kind,
                )
        raise ProviderLocalRuntimeRefused(
            "secret_epoch_unavailable",
            f"secret {secret_ref} is not configured in local custody; "
            f"run `cruxible secret set {secret_ref}`",
            details={"secret_ref": secret_ref},
        )

    def build_plan(
        self,
        slot_secrets: Mapping[str, Any],
    ) -> ProviderSecretResolutionPlan:
        """Build and validate a :class:`ProviderSecretResolutionPlan` without reading bytes."""

        if not slot_secrets:
            return ProviderSecretResolutionPlan()
        by_custody: dict[tuple[str, str], ProviderSecretReference] = {}
        pinned_kinds: dict[tuple[str, str], str | None] = {}
        slot_bindings: dict[str, str] = {}
        for secret_slot, line_ref in sorted(
            slot_secrets.items(), key=lambda item: item[0].encode("utf-8")
        ):
            key = (line_ref.realm, line_ref.name)
            if key in by_custody:
                prior_kind = pinned_kinds[key]
                if (
                    line_ref.resolver_kind is not None
                    and prior_kind is not None
                    and line_ref.resolver_kind != prior_kind
                ):
                    raise ProviderLocalRuntimeRefused(
                        "secret_reference_invalid",
                        f"secret {line_ref.ref!r} pins conflicting resolvers "
                        f"({prior_kind!r} vs {line_ref.resolver_kind!r})",
                        details={"secret_ref": line_ref.ref},
                    )
                if line_ref.resolver_kind is not None and prior_kind is None:
                    by_custody[key] = self.resolve_binding(
                        line_ref.realm,
                        line_ref.name,
                        resolver_kind=line_ref.resolver_kind,
                        purpose=by_custody[key].purpose,
                    )
                    pinned_kinds[key] = line_ref.resolver_kind
                resolved = by_custody[key]
            else:
                resolved = self.resolve_binding(
                    line_ref.realm,
                    line_ref.name,
                    resolver_kind=line_ref.resolver_kind,
                    purpose=secret_slot,
                )
                by_custody[key] = resolved
                pinned_kinds[key] = line_ref.resolver_kind
            slot_bindings[secret_slot] = resolved.ref
        references = tuple(
            sorted(
                by_custody.values(),
                key=lambda item: (item.realm.encode("utf-8"), item.name.encode("utf-8")),
            )
        )
        digests = tuple(
            sorted(
                (
                    provider_secret_binding_identity_digest(
                        ProviderSecretBindingIdentity(realm=item.realm, name=item.name)
                    )
                    for item in references
                ),
                key=lambda item: item.encode("ascii"),
            )
        )
        plan = ProviderSecretResolutionPlan(
            references=references,
            binding_identity_digests=digests,
            slot_bindings=slot_bindings,
        )
        self.validate_plan(plan, check_availability=True)
        return plan

    @classmethod
    def _resolver_accepts(
        cls,
        resolver: ProviderSecretResolverProtocol,
        reference: ProviderSecretReference,
        *,
        kind: str,
    ) -> bool:
        try:
            accepts_fn = getattr(resolver, "accepts_reference", None)
            if not callable(accepts_fn):
                return True
            return bool(accepts_fn(reference))
        except ProviderLocalRuntimeRefused as exc:
            if kind in _BUILTIN_SECRET_RESOLVER_KINDS:
                raise
            raise cls._sanitize_resolver_refusal(
                exc, kind=kind, secret_ref=reference.ref, epoch=reference.epoch
            ) from None
        except Exception as exc:  # noqa: BLE001 - never leak foreign secret/token text
            raise ProviderLocalRuntimeRefused(
                "secret_epoch_unavailable",
                f"secret {reference.ref} reference check failed in {kind} custody "
                f"({type(exc).__name__})",
                details={"secret_ref": reference.ref, "resolver_kind": kind},
            ) from None

    @classmethod
    def _resolver_exists(
        cls,
        resolver: ProviderSecretResolverProtocol,
        reference: ProviderSecretReference,
        *,
        kind: str,
    ) -> bool | None:
        try:
            exists_fn = getattr(resolver, "exists", None)
            if not callable(exists_fn):
                return None
            return bool(exists_fn(reference))
        except ProviderLocalRuntimeRefused as exc:
            if kind in _BUILTIN_SECRET_RESOLVER_KINDS:
                raise
            raise cls._sanitize_resolver_refusal(
                exc, kind=kind, secret_ref=reference.ref, epoch=reference.epoch
            ) from None
        except Exception as exc:  # noqa: BLE001 - never leak foreign secret/token text
            raise ProviderLocalRuntimeRefused(
                "secret_epoch_unavailable",
                f"secret {reference.ref} availability check failed in {kind} custody "
                f"({type(exc).__name__})",
                details={
                    "secret_ref": reference.ref,
                    "epoch": reference.epoch,
                    "resolver_kind": kind,
                },
            ) from None

    def _select_resolver_for_reference(
        self,
        reference: ProviderSecretReference,
        *,
        check_availability: bool = False,
    ) -> tuple[str, ProviderSecretResolverProtocol]:
        if reference.resolver_kind is not None:
            resolver = self._resolvers.get(reference.resolver_kind)
            if resolver is None:
                raise ProviderLocalRuntimeRefused(
                    "secret_resolver_not_installed",
                    f"secret resolver {reference.resolver_kind!r} is not installed",
                    details={
                        "secret_ref": reference.ref,
                        "resolver_kind": reference.resolver_kind,
                    },
                )
            if not self._resolver_accepts(resolver, reference, kind=reference.resolver_kind):
                raise ProviderLocalRuntimeRefused(
                    "secret_reference_invalid",
                    f"secret resolver {reference.resolver_kind!r} refused reference "
                    f"{reference.ref!r}",
                    details={
                        "secret_ref": reference.ref,
                        "resolver_kind": reference.resolver_kind,
                    },
                )
            if check_availability:
                exists = self._resolver_exists(resolver, reference, kind=reference.resolver_kind)
                if exists is False:
                    raise ProviderLocalRuntimeRefused(
                        "secret_epoch_unavailable",
                        f"secret {reference.ref} epoch {reference.epoch!r} is unavailable in "
                        f"{reference.resolver_kind} custody",
                        details={
                            "secret_ref": reference.ref,
                            "epoch": reference.epoch,
                            "resolver_kind": reference.resolver_kind,
                        },
                    )
            return reference.resolver_kind, resolver

        order = self._portable_order(secret_ref=reference.ref)
        if not order:
            raise ProviderLocalRuntimeRefused(
                "secret_resolver_not_installed",
                "no secret resolver is installed",
                details={"secret_ref": reference.ref},
            )
        for kind in order:
            resolver = self._resolvers[kind]
            if not self._resolver_accepts(resolver, reference, kind=kind):
                continue
            bound_ref = reference.model_copy(update={"resolver_kind": kind})
            exists = self._resolver_exists(resolver, bound_ref, kind=kind)
            if exists is not None:
                if exists:
                    return kind, resolver
                continue
            return kind, resolver
        raise ProviderLocalRuntimeRefused(
            "secret_epoch_unavailable",
            f"secret {reference.ref} epoch {reference.epoch!r} is unavailable in installed custody",
            details={"secret_ref": reference.ref, "epoch": reference.epoch},
        )

    def validate_plan(
        self,
        plan: ProviderSecretResolutionPlan,
        *,
        check_availability: bool = False,
    ) -> None:
        for reference in plan.references:
            self._select_resolver_for_reference(
                reference,
                check_availability=check_availability,
            )

    def resolve(self, plan: ProviderSecretResolutionPlan) -> dict[str, str]:
        grouped: dict[
            str, tuple[ProviderSecretResolverProtocol, list[ProviderSecretReference]]
        ] = {}
        for reference in plan.references:
            kind, resolver = self._select_resolver_for_reference(reference)
            if kind not in grouped:
                grouped[kind] = (resolver, [])
            grouped[kind][1].append(reference)

        result: dict[str, str] = {}
        for kind, (resolver, refs) in grouped.items():
            has_resolve_many = False
            materialized_batch: dict[Any, Any] | None = None
            try:
                resolve_many_fn = getattr(resolver, "resolve_many", None)
                if callable(resolve_many_fn):
                    has_resolve_many = True
                    raw_batch = resolve_many_fn(tuple(refs))
                    if isinstance(raw_batch, Mapping):
                        materialized_batch = dict(raw_batch.items())
            except ProviderLocalRuntimeRefused as exc:
                if kind in _BUILTIN_SECRET_RESOLVER_KINDS:
                    raise
                raise self._sanitize_resolver_refusal(exc, kind=kind) from None
            except Exception as exc:  # noqa: BLE001 - never leak secret values
                raise ProviderLocalRuntimeRefused(
                    "secret_epoch_unavailable",
                    f"secret resolution failed in {kind} custody ({type(exc).__name__})",
                    details={"resolver_kind": kind},
                ) from None
            if has_resolve_many:
                expected_keys = {ref.ref for ref in refs}
                if (
                    materialized_batch is None
                    or set(materialized_batch.keys()) != expected_keys
                    or any(not isinstance(value, str) for value in materialized_batch.values())
                ):
                    raise ProviderLocalRuntimeRefused(
                        "secret_epoch_unavailable",
                        f"secret resolver {kind!r} returned an invalid batch result",
                        details={"resolver_kind": kind},
                    )
                for ref in refs:
                    result[ref.ref] = materialized_batch[ref.ref]
                continue

            for reference in refs:
                call_ref = (
                    reference
                    if reference.resolver_kind is not None
                    else reference.model_copy(update={"resolver_kind": kind})
                )
                try:
                    value = resolver.resolve(call_ref)
                except ProviderLocalRuntimeRefused as exc:
                    if kind in _BUILTIN_SECRET_RESOLVER_KINDS:
                        raise
                    raise self._sanitize_resolver_refusal(
                        exc,
                        kind=kind,
                        secret_ref=reference.ref,
                        epoch=reference.epoch,
                    ) from None
                except Exception as exc:  # noqa: BLE001 - never leak secret values
                    raise ProviderLocalRuntimeRefused(
                        "secret_epoch_unavailable",
                        f"secret {reference.ref} could not be resolved by {kind} custody "
                        f"({type(exc).__name__})",
                        details={
                            "secret_ref": reference.ref,
                            "epoch": reference.epoch,
                            "resolver_kind": kind,
                        },
                    ) from None
                if not isinstance(value, str):
                    raise ProviderLocalRuntimeRefused(
                        "secret_epoch_unavailable",
                        f"secret resolver {kind!r} returned a non-string value",
                        details={"secret_ref": reference.ref, "resolver_kind": kind},
                    )
                result[reference.ref] = value

        delivered = (
            {slot: result[custody_ref] for slot, custody_ref in plan.slot_bindings.items()}
            if plan.slot_bindings
            else result
        )
        payload = _secret_bundle_bytes(delivered)
        if len(payload) > MAX_PROVIDER_SECRET_BUNDLE_BYTES:
            raise ProviderLocalRuntimeRefused(
                "secret_bundle_too_large",
                f"secret bundle exceeds {MAX_PROVIDER_SECRET_BUNDLE_BYTES} bytes",
            )
        return result


class ProviderLocalRuntimeInvoker:
    """Operator-wired adapter from an admitted occurrence plan to the local child."""

    def __init__(
        self,
        *,
        deployments_by_digest: Mapping[str, LocalProviderDeploymentV1],
        accepted_providers_by_digest: Mapping[str, AcceptedProvider],
        secret_resolvers: ProviderSecretResolverRegistry,
        process_leases: ProviderProcessLeaseStore,
        driver: LocalProviderExecutionDriver | None = None,
        allowed_provider_builds: frozenset[AllowedProviderBuildKey] | None = None,
        bodies: Any = None,
        state_root: Path | None = None,
    ) -> None:
        self._deployments = dict(deployments_by_digest)
        self._accepted_providers = dict(accepted_providers_by_digest)
        self._secret_resolvers = secret_resolvers
        self._process_leases = process_leases
        self._driver = driver or LocalProviderExecutionDriver()
        self._allowed_provider_builds = allowed_provider_builds
        self._bodies = bodies
        self._state_root = state_root

    def bind_provider(
        self,
        *,
        occurrence: ProviderExternalOccurrencePlan,
    ) -> BoundLocalProviderV1:
        try:
            accepted_provider = self._accepted_providers[occurrence.provider_artifact_digest]
        except KeyError as exc:
            raise ProviderLocalRuntimeRefused(
                "unaccepted_provider",
                "the admitted Provider artifact is unavailable at the bound coordinate",
            ) from exc
        if occurrence.operation_signature_digest != operation_signature_digest(
            occurrence.operation.signature()
        ):
            raise ProviderLocalRuntimeRefused(
                "acceptance_divergence",
                "the admitted operation's signature does not reproduce its recorded digest",
            )
        provider = getattr(accepted_provider, "provider", None)
        if (
            provider is not None
            and is_runtime_provider(provider)
            and isinstance(provider.runtime_artifact.distribution, ProviderCasSourcePin)
        ):
            if self._state_root is None:
                raise ProviderLocalRuntimeRefused(
                    "provider_unavailable",
                    "state root is unavailable for CAS Python provider execution",
                )
            from cruxible_core.providers.cas_code import (
                bind_cas_python_provider,
                cleanup_preview_cas_shim_dir,
            )
            from cruxible_core.storage.preview_fence import is_previewing

            bound = bind_cas_python_provider(
                accepted_provider,
                occurrence.operation,
                occurrence.implementation_digest,
                bodies=self._bodies,
                state_root=self._state_root,
                allowed_provider_builds=self._allowed_provider_builds,
            )
            if bound.binding != occurrence.local_execution:
                if is_previewing():
                    cleanup_preview_cas_shim_dir(bound.extra_pythonpath)
                raise ProviderLocalRuntimeRefused(
                    "acceptance_divergence",
                    "spawn-time Provider binding differs from the admitted binding",
                )
            return bound
        try:
            deployment = self._deployments[occurrence.local_execution.deployment_digest]
        except KeyError as exc:
            raise ProviderLocalRuntimeRefused(
                "no_compatible_artifact",
                "the admitted local deployment is not installed by this operator",
            ) from exc
        bound = self._driver.bind(
            accepted_provider,
            occurrence.operation,
            occurrence.implementation_digest,
            deployment,
            allowed_provider_builds=self._allowed_provider_builds,
        )
        if bound.binding != occurrence.local_execution:
            raise ProviderLocalRuntimeRefused(
                "acceptance_divergence",
                "spawn-time Provider binding differs from the admitted binding",
            )
        return bound

    def invoke_provider(
        self,
        *,
        occurrence: ProviderExternalOccurrencePlan,
        context: ProviderRuntimeRunContext,
        invocation_id: str,
        bound: BoundLocalProviderV1,
        deadline: ProviderSpawnDeadline,
    ) -> ProviderDriverOutcomeV1:
        # Rebind immediately before every spawn. The earlier bound value is
        # journal-before-progress evidence. The remaining verify-to-exec window
        # after this second read is intentionally RAT-2 attribution, not a
        # filesystem sandbox guarantee; any later observed drift is a refusal.
        fresh = self.bind_provider(occurrence=occurrence)
        if fresh != bound:
            from cruxible_core.providers.cas_code import cleanup_preview_cas_shim_dir
            from cruxible_core.storage.preview_fence import is_previewing

            if is_previewing():
                cleanup_preview_cas_shim_dir(fresh.extra_pythonpath)
            raise ProviderLocalRuntimeRefused(
                "environment_divergence",
                "Provider binding changed after the durable invocation start",
            )
        return self._driver.invoke(
            fresh,
            context,
            secret_plan=occurrence.secret_plan,
            secret_resolvers=self._secret_resolvers,
            invocation_id=invocation_id,
            process_leases=self._process_leases,
            deadline=deadline,
        )


def translate_provider_budget(
    *,
    budget: ProcedureBudget,
    hard_caps: ProcedureHardCaps,
    runtime_policy: ProcedureRuntimePolicy,
    remaining_wall_clock_microseconds: int,
    result_bytes_cap: int,
    produces_capture: bool,
) -> ProviderBudgetTranslation:
    remaining = min(
        remaining_wall_clock_microseconds,
        budget.wall_clock.microseconds,
        hard_caps.max_wall_clock.microseconds,
    )
    runtime_seconds = remaining // 1_000_000
    if runtime_seconds < 1:
        raise ProviderLocalRuntimeRefused(
            "budget_wall_clock", "less than one whole second remains before provider spawn"
        )
    if budget.max_provider_calls < 1 or hard_caps.max_provider_calls < 1:
        raise ProviderLocalRuntimeRefused(
            "budget_max_provider_calls_exceeded", "provider-call budget is exhausted"
        )
    procedure_output_cap = budget.max_capture_bytes if produces_capture else None
    if produces_capture and procedure_output_cap == 0:
        raise ProviderLocalRuntimeRefused(
            "budget_output_size", "Capture-producing provider has a zero-byte output budget"
        )
    hard_output_cap = hard_caps.max_capture_bytes if produces_capture else None
    if produces_capture and hard_output_cap == 0:
        raise ProviderLocalRuntimeRefused(
            "budget_output_size", "Procedure hard cap allows no provider output bytes"
        )
    candidates = [runtime_policy.provider_output_bytes_cap]
    if hard_output_cap is not None:
        candidates.append(hard_output_cap)
    if procedure_output_cap is not None:
        candidates.append(procedure_output_cap)
    return ProviderBudgetTranslation(
        remaining_wall_clock_microseconds=remaining_wall_clock_microseconds,
        procedure_wall_clock_microseconds=budget.wall_clock.microseconds,
        hard_cap_wall_clock_microseconds=hard_caps.max_wall_clock.microseconds,
        runtime_wall_clock_seconds=runtime_seconds,
        procedure_output_bytes_cap=procedure_output_cap,
        hard_output_bytes_cap=hard_output_cap,
        policy_output_bytes_cap=runtime_policy.provider_output_bytes_cap,
        runtime_output_bytes_cap=min(candidates),
        max_provider_calls=min(budget.max_provider_calls, hard_caps.max_provider_calls),
        max_items=(
            hard_caps.max_items
            if budget.max_items is None
            else min(budget.max_items, hard_caps.max_items)
        ),
        result_bytes_cap=result_bytes_cap,
    )


def require_exact_binding(
    context: ProviderRuntimeRunContext, binding: VerifiedProviderBinding
) -> None:
    """The run context is exactly the admitted binding, or the run refuses.

    Checked before any secret is resolved or any child exists: the operation,
    its signature, the governed build, the entrypoint and the implementation
    the child is told are the ones the Line bound, at the protocol major core
    speaks.
    """

    try:
        require_supported_protocol(context.protocol_version, where="the run context")
    except ProviderRuntimeWireError as exc:
        raise ProviderLocalRuntimeRefused("unsupported_protocol", str(exc)) from exc
    if context.protocol_version != binding.protocol_version:
        raise ProviderLocalRuntimeRefused(
            "unsupported_protocol", "run context protocol differs from the admitted binding"
        )
    for label, told, admitted in (
        ("operation", context.operation, binding.operation),
        (
            "operation signature",
            context.operation_signature_digest,
            binding.operation_signature_digest,
        ),
        ("build", context.build_digest, binding.provider_artifact_digest),
        ("entrypoint", context.entrypoint, binding.entrypoint),
        ("implementation", context.implementation_digest, binding.implementation_digest),
    ):
        if told != admitted:
            raise ProviderLocalRuntimeRefused(
                "acceptance_divergence",
                f"run context names another {label} than the admitted binding",
                details={"field": label},
            )


class LocalProviderExecutionDriver:
    """Verify a pre-materialized local environment and invoke its runtime child."""

    def bind(
        self,
        accepted_provider: AcceptedProvider,
        operation: DeclaredOperation,
        implementation_digest: str,
        deployment: LocalProviderDeploymentV1,
        *,
        allowed_provider_builds: frozenset[AllowedProviderBuildKey] | None = None,
    ) -> BoundLocalProviderV1:
        provider = accepted_provider.provider
        if (
            hosted_server_profile()
            and hosted_build_class(provider, allowed_provider_builds) != "first_party_local"
        ):
            refuse_hosted_local_code()
        if not is_runtime_provider(provider):
            if allowed_provider_builds is not None:
                require_provider_build_allowed_for_runtime(provider, allowed_provider_builds)
            raise ProviderLocalRuntimeRefused(
                "unaccepted_provider", "local execution requires an accepted Provider v2"
            )
        require_provider_build_allowed_for_runtime(provider, allowed_provider_builds)
        if provider.runtime_artifact.status != "accepted":
            raise ProviderLocalRuntimeRefused(
                "acceptance_divergence", "Provider runtime artifact is not accepted"
            )
        if operation not in provider.operations:
            raise ProviderLocalRuntimeRefused(
                "undeclared_operation", "the bound operation is not declared by this build"
            )
        implementation_record = next(
            (
                item
                for item in provider.implementations
                if item.implementation_digest == implementation_digest
            ),
            None,
        )
        if implementation_record is None:
            raise ProviderLocalRuntimeRefused(
                "no_compatible_artifact", "implementation has no prepared accepted backend"
            )
        manifest = next(
            (
                item
                for item in provider.runtime_artifact.manifest.implementations
                if item.entrypoint == implementation_record.entrypoint
            ),
            None,
        )
        if manifest is None or operation.entrypoint != implementation_record.entrypoint:
            raise ProviderLocalRuntimeRefused(
                "acceptance_divergence", "implementation is absent from accepted closure"
            )
        local_ref = next(
            (
                item
                for item in implementation_record.materialization_references
                if item.kind == "local_env"
                and item.environment_pin_key == deployment.environment_pin_key
            ),
            None,
        )
        if local_ref is None:
            raise ProviderLocalRuntimeRefused(
                "no_compatible_artifact", "accepted Provider has no matching local environment"
            )
        if is_package_runtime_provider(provider):
            verification = deployment.installation_verification
            dist = provider.runtime_artifact.distribution
            is_cas_wheel = (
                isinstance(dist, ProviderCasWheelPin)
                and provider.runtime_artifact.local_env is None
            )
            if verification is None or (
                provider.runtime_artifact.local_env is None and not is_cas_wheel
            ):
                raise ProviderLocalRuntimeRefused(
                    "environment_divergence", "package installation has not been verified"
                )
            if type(verification) is ProviderInstallationVerificationV3:
                identity = _portable_deployment_identity_v3(deployment)
            elif type(verification) is ProviderInstallationVerificationV2:
                identity = _portable_deployment_identity(deployment)
            else:
                identity = _deployment_identity(deployment)
            if is_cas_wheel:
                assert isinstance(dist, ProviderCasWheelPin)
                expected_pin_key = cas_wheel_environment_pin_key(
                    manifest.requires_extras,
                    dist=dist,
                )
                expected_pin_digest = cas_wheel_materialization_pin_digest(
                    dist,
                    extras=manifest.requires_extras,
                )
                lock_ok = (
                    verification.lock_digest == dist.lock_sha256
                    if dist.lock_sha256 is not None
                    else (bool(verification.lock_digest) and deployment.lock_path.is_file())
                )
                mat_ok = (
                    deployment.environment_pin_key == expected_pin_key
                    and local_ref.materialization_digest == expected_pin_digest
                    and bool(verification.materialization_digest)
                )
            else:
                assert provider.runtime_artifact.local_env is not None
                lock_ok = (
                    verification.lock_digest == provider.runtime_artifact.local_env.lock_sha256
                )
                mat_ok = verification.materialization_digest == local_ref.materialization_digest
            if (
                verification.deployment_identity_digest != identity
                or verification.distribution_digest != dist.sha256
                or not lock_ok
                or not mat_ok
                or verification.provider_runtime_version != deployment.provider_runtime_version
                or manifest.entrypoint not in verification.entrypoints
                or not deployment.environment_path.is_dir()
                or not deployment.interpreter_path.is_file()
            ):
                raise ProviderLocalRuntimeRefused(
                    "environment_divergence",
                    "installation record does not match the admitted deployment",
                )
            return self._bound_result(
                accepted_provider,
                operation,
                implementation_digest,
                deployment,
                entrypoint=manifest.entrypoint,
                endpoints=manifest.declared_endpoints,
                materialization_digest=local_ref.materialization_digest,
                environment_manifest_digest=verification.environment_manifest_digest,
            )
        self._verify_file(
            deployment.distribution_path,
            provider.runtime_artifact.distribution.sha256,
            "artifact_hash_mismatch",
        )
        if provider.runtime_artifact.local_env is None:
            raise ProviderLocalRuntimeRefused(
                "unsupported_backend", "accepted Provider has no local environment pin"
            )
        self._verify_file(
            deployment.lock_path,
            provider.runtime_artifact.local_env.lock_sha256,
            "lock_bytes_mismatch",
        )
        environment_manifest, environment_manifest_bytes = self._read_environment_manifest(
            deployment.environment_manifest_path
        )
        if environment_manifest.materialization_digest != local_ref.materialization_digest:
            raise ProviderLocalRuntimeRefused(
                "environment_divergence", "environment seal names another materialization"
            )
        if environment_manifest.lock_sha256 != provider.runtime_artifact.local_env.lock_sha256:
            raise ProviderLocalRuntimeRefused(
                "environment_divergence", "environment seal names another lock"
            )
        installed = environment_manifest.installed_distributions
        if "cruxible-provider-runtime" not in installed:
            raise ProviderLocalRuntimeRefused(
                "provider_runtime_not_in_materialization",
                "verified environment does not contain cruxible-provider-runtime",
            )
        if installed["cruxible-provider-runtime"] != deployment.provider_runtime_version:
            raise ProviderLocalRuntimeRefused(
                "provider_runtime_not_in_materialization",
                "verified environment contains another cruxible-provider-runtime version",
            )
        if not deployment.interpreter_path.is_file():
            raise ProviderLocalRuntimeRefused(
                "environment_divergence", "verified environment interpreter is absent"
            )
        try:
            environment_root = deployment.environment_path.resolve(strict=True)
            interpreter_path = deployment.interpreter_path.resolve(strict=True)
            manifest_path = deployment.environment_manifest_path.resolve(strict=True)
        except OSError as exc:
            raise ProviderLocalRuntimeRefused(
                "environment_divergence", "verified environment paths are unavailable"
            ) from exc
        if (
            not environment_root.is_dir()
            or not interpreter_path.is_relative_to(environment_root)
            or not manifest_path.is_relative_to(environment_root)
        ):
            raise ProviderLocalRuntimeRefused(
                "environment_divergence",
                "interpreter and environment seal must remain inside the verified environment",
            )
        self._verify_environment_files(
            environment_manifest,
            environment_root=environment_root,
            interpreter_path=interpreter_path,
            entrypoint=manifest.entrypoint,
            runtime_version=deployment.provider_runtime_version,
        )
        return self._bound_result(
            accepted_provider,
            operation,
            implementation_digest,
            deployment,
            entrypoint=manifest.entrypoint,
            endpoints=manifest.declared_endpoints,
            materialization_digest=local_ref.materialization_digest,
            environment_manifest_digest=_sha256(environment_manifest_bytes),
        )

    @staticmethod
    def _bound_result(
        accepted_provider: AcceptedProvider,
        operation: DeclaredOperation,
        implementation_digest: str,
        deployment: LocalProviderDeploymentV1,
        *,
        entrypoint: str,
        endpoints: tuple[str, ...],
        materialization_digest: str,
        environment_manifest_digest: str,
    ) -> BoundLocalProviderV1:
        return BoundLocalProviderV1(
            binding=VerifiedProviderBinding(
                provider_artifact_digest=accepted_provider.artifact_digest,
                operation=operation.name,
                operation_signature_digest=operation_signature_digest(operation.signature()),
                implementation_digest=implementation_digest,
                deployment_digest=deployment.deployment_digest,
                materialization_digest=materialization_digest,
                environment_manifest_digest=environment_manifest_digest,
                entrypoint=entrypoint,
                declared_endpoints=tuple(sorted(set(endpoints), key=lambda item: item.encode())),
            ),
            interpreter_path=deployment.interpreter_path,
            reviewed_local=hosted_server_profile() is not None,
        )

    def invoke(
        self,
        binding: BoundLocalProviderV1,
        context: ProviderRuntimeRunContext,
        *,
        secret_plan: ProviderSecretResolutionPlan,
        secret_resolvers: ProviderSecretResolverRegistry,
        invocation_id: str,
        process_leases: ProviderProcessLeaseStore,
        deadline: ProviderSpawnDeadline | None = None,
    ) -> ProviderDriverOutcomeV1:
        """Run one child; ``deadline`` is the Procedure run's, when a run invokes it."""
        # Before any tenant secret is resolved, not merely before the spawn: a
        # run this profile will refuse must not decrypt customer secret material
        # into the daemon on its way to the refusal.
        enforce_customer_code_execution_supported()
        if hosted_server_profile() and (
            not binding.reviewed_local
            or binding.extra_pythonpath is not None
            or binding.binding.fence_scope != "process_group+descendant_sweep"
        ):
            refuse_hosted_local_code()
        require_exact_binding(context, binding.binding)
        unknown_dynamic = tuple(
            endpoint
            for endpoint in binding.binding.declared_endpoints
            if endpoint.startswith("dynamic:")
            and endpoint
            not in (*PROVIDER_RUNTIME_DYNAMIC_ENDPOINT_FORMS, "dynamic:target-from-configuration")
        )
        if unknown_dynamic:
            raise ProviderLocalRuntimeRefused(
                "undeclared_egress",
                "verified Provider binding contains an unknown dynamic endpoint form",
            )
        secrets = secret_resolvers.resolve(secret_plan)
        if secret_plan.slot_bindings:
            child_secrets = {
                slot: secrets[custody_ref]
                for slot, custody_ref in secret_plan.slot_bindings.items()
            }
            channel_refs = tuple(
                ProviderRuntimeSecretRef(ref=slot, purpose=slot)
                for slot in secret_plan.slot_bindings
            )
        else:
            child_secrets = secrets
            channel_refs = tuple(
                ProviderRuntimeSecretRef(ref=item.ref, purpose=item.purpose)
                for item in secret_plan.references
            )
        with _open_secret_channel(
            child_secrets,
            join_timeout_seconds=process_leases.secret_writer_join_timeout_seconds,
        ) as secret_fd:
            channel = (
                ProviderRuntimeSecretChannelSpec(
                    fd=secret_fd,
                    refs=channel_refs,
                )
                if secret_fd is not None
                else None
            )
            update: dict[str, object] = {"secret_channel": channel}
            if deadline is not None:
                # Secret resolution spent run time too: the child is told the
                # window that is left, never the one measured before it.
                window = min(context.budgets.wall_clock_seconds, deadline.require_remaining())
                update["budgets"] = context.budgets.model_copy(
                    update={"wall_clock_seconds": window}
                )
            actual_context = context.model_copy(update=update)
            # The external runtime wire law permits finite floats (the wall-clock
            # budget is one), so use its exact model-order JSON spelling rather
            # than Cruxible's narrower governed-artifact canonical value law.
            context_bytes = actual_context.to_json()
            _assert_no_secret(context_bytes, secrets, where="run context")
            process = _run_child(
                binding.interpreter_path,
                entrypoint=binding.binding.entrypoint,
                context=context_bytes,
                budgets=actual_context.budgets,
                secret_fd=secret_fd,
                invocation_id=invocation_id,
                process_leases=process_leases,
                deadline=deadline,
                extra_pythonpath=binding.extra_pythonpath,
                reviewed_local=binding.reviewed_local,
            )
        _assert_no_secret(process.stdout, secrets, where="provider stdout")
        _assert_no_secret(process.stderr, secrets, where="provider stderr")
        try:
            envelope = parse_provider_runtime_result(process.stdout)
        except ProviderRuntimeWireError:
            raise
        if envelope.run_id != context.run_id:
            raise ProviderLocalRuntimeRefused(
                "provider_protocol_violation", "provider envelope names another run"
            )
        dynamic = cast(
            tuple[
                Literal["dynamic:target-from-run-input", "dynamic:target-from-configuration"], ...
            ],
            tuple(
                value
                for value in binding.binding.declared_endpoints
                if value
                in (*PROVIDER_RUNTIME_DYNAMIC_ENDPOINT_FORMS, "dynamic:target-from-configuration")
            ),
        )
        declared = tuple(
            value
            for value in binding.binding.declared_endpoints
            if not value.startswith("dynamic:")
        )
        observed = tuple(
            sorted(set(envelope.trace.endpoints_contacted), key=lambda item: item.encode())
        )
        return ProviderDriverOutcomeV1(
            envelope=envelope,
            stderr=process.stderr.decode("utf-8", "replace"),
            duration_seconds=round(process.duration_seconds, 4),
            egress=ProviderEgressObservation(
                declared_endpoints=declared,
                observed_endpoints=observed,
                dynamic_endpoint_forms=dynamic,
                observer_backend="child-self-report",
                observer_grade="attribution",
            ),
            verified_binding=binding.binding,
        )

    @staticmethod
    def _verify_file(path: Path, expected: str, code: str) -> None:
        try:
            actual = _sha256(path.read_bytes())
        except OSError as exc:
            raise ProviderLocalRuntimeRefused(
                code, f"required file {path.name!r} is absent"
            ) from exc
        if actual != expected:
            raise ProviderLocalRuntimeRefused(code, f"{path.name!r} digest does not reproduce")

    @staticmethod
    def _read_environment_manifest(path: Path) -> tuple[ProviderMaterializationSealV2, bytes]:
        """Read the cached seal before anything is compared against running code.

        This is the materialization CACHE boundary, and its failures are cache
        facts: the seal file the daemon wrote into the environment directory is
        absent, unreadable, non-canonical, or not a seal at all. Nothing has yet
        been compared with anything, so there is no divergence to name -- there
        is one artifact and it is unusable. `environment_divergence` is reserved
        for the manifest-verification branches below, where a seal really does
        disagree with the code that would run.
        """

        try:
            raw = path.read_bytes()
            parsed = json.loads(raw)
        except (OSError, ValueError, UnicodeDecodeError) as exc:
            raise ProviderLocalRuntimeRefused(
                "cache_integrity", "environment seal is absent or malformed"
            ) from exc
        if not isinstance(parsed, dict) or canonical_bytes(parsed) != raw:
            raise ProviderLocalRuntimeRefused(
                "cache_integrity", "environment seal is not canonical JSON"
            )
        try:
            return ProviderMaterializationSealV2.model_validate(parsed), raw
        except ValueError as exc:
            raise ProviderLocalRuntimeRefused(
                "cache_integrity", "environment seal v2 is invalid"
            ) from exc

    @staticmethod
    def _verify_environment_files(
        seal: ProviderMaterializationSealV2,
        *,
        environment_root: Path,
        interpreter_path: Path,
        entrypoint: str,
        runtime_version: str,
    ) -> None:
        """Verify the seal's exact runtime, interpreter, and entrypoint byte closure."""

        record_candidates = tuple(
            path
            for path in environment_root.rglob("RECORD")
            if path.parent.name.startswith(
                ("cruxible_provider_runtime-", "cruxible-provider-runtime-")
            )
        )
        if len(record_candidates) != 1:
            raise ProviderLocalRuntimeRefused(
                "environment_divergence",
                "environment must contain exactly one cruxible-provider-runtime RECORD",
            )
        record_path = record_candidates[0]
        if runtime_version not in record_path.parent.name:
            raise ProviderLocalRuntimeRefused(
                "environment_divergence",
                "runtime RECORD version differs from the declared installation",
            )
        site_root = record_path.parent.parent
        try:
            rows = tuple(csv.reader(record_path.read_text(encoding="utf-8").splitlines()))
        except (OSError, UnicodeDecodeError, csv.Error) as exc:
            raise ProviderLocalRuntimeRefused(
                "environment_divergence", "runtime RECORD is unreadable"
            ) from exc
        required: set[str] = {
            record_path.relative_to(environment_root).as_posix(),
            interpreter_path.relative_to(environment_root).as_posix(),
        }
        for row in rows:
            if not row or not row[0]:
                raise ProviderLocalRuntimeRefused(
                    "environment_divergence", "runtime RECORD contains an empty path"
                )
            # A RECORD path is relative to site-packages and a real wheel spells
            # console scripts and `.data` payloads with `..`, so the join has to
            # be normalized before it is compared. `Path.relative_to` is purely
            # lexical: without this an entry like `../../../bin/x` produced a
            # path no seal could ever declare, and the bind refused
            # `environment_divergence` naming no cause at all.
            target = Path(os.path.normpath(site_root / row[0]))
            try:
                required.add(target.relative_to(environment_root).as_posix())
            except ValueError as exc:
                raise ProviderLocalRuntimeRefused(
                    "environment_divergence",
                    f"runtime RECORD entry {row[0]!r} resolves outside the environment",
                ) from exc

        module_name = entrypoint.partition(":")[0]
        module_parts = module_name.split(".")
        module_relative = Path(*module_parts)
        module_candidates = tuple(environment_root.rglob(f"{module_relative.as_posix()}.py"))
        package_candidates = tuple(environment_root.rglob(module_relative.as_posix()))
        candidates = tuple(
            path for path in (*module_candidates, *package_candidates) if path.exists()
        )
        if len(candidates) != 1:
            raise ProviderLocalRuntimeRefused(
                "environment_divergence", "entrypoint module tree is missing or ambiguous"
            )
        module_path = candidates[0]
        if module_path.is_dir():
            entrypoint_files = tuple(path for path in module_path.rglob("*") if path.is_file())
        else:
            entrypoint_files = (module_path,)
        cursor = module_path.parent
        while cursor != environment_root and cursor.is_relative_to(environment_root):
            init = cursor / "__init__.py"
            if init.exists():
                entrypoint_files = (*entrypoint_files, init)
            cursor = cursor.parent
        required.update(path.relative_to(environment_root).as_posix() for path in entrypoint_files)

        declared = {item.path: item.sha256 for item in seal.files}
        if set(declared) != required:
            raise ProviderLocalRuntimeRefused(
                "environment_divergence",
                "environment seal file manifest does not cover the exact running-code closure",
            )
        for relative_path, expected_digest in declared.items():
            current = environment_root
            for component in Path(relative_path).parts:
                current = current / component
                try:
                    metadata = os.lstat(current)
                except OSError as exc:
                    raise ProviderLocalRuntimeRefused(
                        "environment_divergence", "sealed environment file is absent"
                    ) from exc
                if stat.S_ISLNK(metadata.st_mode):
                    raise ProviderLocalRuntimeRefused(
                        "environment_divergence", "sealed environment path contains a symlink"
                    )
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
                raise ProviderLocalRuntimeRefused(
                    "environment_divergence",
                    "sealed environment member must be a singly-linked regular file",
                )
            try:
                observed = _sha256(current.read_bytes())
            except OSError as exc:
                raise ProviderLocalRuntimeRefused(
                    "environment_divergence", "sealed environment file is unreadable"
                ) from exc
            if observed != expected_digest:
                raise ProviderLocalRuntimeRefused(
                    "environment_divergence", "sealed environment file digest does not reproduce"
                )


@dataclass(frozen=True)
class _ProcessOutcome:
    """Child-process result whose ``duration_seconds`` reads VALIDITY WINDOW."""

    stdout: bytes
    stderr: bytes
    duration_seconds: float


class _DescendantTracker:
    """Best-effort snapshots outside the child's exact group.

    The forced kill-point observation closes ordinary escapes; a process that
    both appears and exits between snapshots is an inherent observation-window
    limit of this rebuildable local fence.
    """

    def __init__(
        self,
        pid: int,
        *,
        invocation_id: str,
        poll_interval_seconds: float,
    ) -> None:
        self.pid = pid
        self.invocation_id = invocation_id
        self.poll_interval_seconds = poll_interval_seconds
        try:
            self.root_session_id = os.getsid(pid)
            self.root_process_group_id = os.getpgid(pid)
        except OSError as exc:
            raise ProviderLocalRuntimeRefused(
                "provider_process_lease_invalid",
                "provider root process identity is unavailable",
            ) from exc
        self._observed: dict[tuple[int, str], ProviderDescendantProcessV1] = {}
        self._failure: ProviderLocalRuntimeRefused | None = None
        self._successful_observation_count = 0
        self._observation_lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=Context().run, args=(self._track,), daemon=True)
        self._thread.start()

    def observe(self) -> None:
        with self._observation_lock:
            try:
                observed = snapshot_provider_descendants(
                    self.pid,
                    invocation_id=self.invocation_id,
                    root_session_id=self.root_session_id,
                    root_process_group_id=self.root_process_group_id,
                )
            except ProviderLocalRuntimeRefused as exc:
                self._failure = exc
                raise
            self._successful_observation_count += 1
            for item in observed:
                self._observed[(item.pid, item.process_start_time)] = item

    def snapshot(self) -> tuple[ProviderDescendantProcessV1, ...]:
        if self._failure is not None:
            raise self._failure
        self.observe()
        return tuple(sorted(self._observed.values(), key=lambda item: item.pid))

    def retained(self) -> tuple[ProviderDescendantProcessV1, ...]:
        """Return identities retained before a later observation failure."""

        with self._observation_lock:
            return tuple(sorted(self._observed.values(), key=lambda item: item.pid))

    def has_successful_observation(self) -> bool:
        """Return whether the host process table has ever been read successfully."""

        with self._observation_lock:
            return self._successful_observation_count > 0

    def close(self, *, timeout_seconds: float) -> None:
        self._stop.set()
        self._thread.join(timeout=timeout_seconds)

    def _track(self) -> None:
        while not self._stop.wait(self.poll_interval_seconds):
            try:
                self.observe()
            except ProviderLocalRuntimeRefused as exc:
                self._failure = exc
                return


@contextmanager
def _open_secret_channel(
    secrets: Mapping[str, str],
    *,
    join_timeout_seconds: float,
) -> Iterator[int | None]:
    if not secrets:
        yield None
        return
    payload = _secret_bundle_bytes(secrets)
    if len(payload) > MAX_PROVIDER_SECRET_BUNDLE_BYTES:
        raise ProviderLocalRuntimeRefused("secret_bundle_too_large", "secret bundle too large")
    read_fd, write_fd = os.pipe()
    os.set_inheritable(read_fd, True)

    def write() -> None:
        try:
            offset = 0
            while offset < len(payload):
                offset += os.write(write_fd, payload[offset:])
        except OSError:
            pass
        finally:
            with contextlib.suppress(OSError):
                os.close(write_fd)

    writer = threading.Thread(target=Context().run, args=(write,), daemon=True)
    writer.start()
    try:
        yield read_fd
    finally:
        with contextlib.suppress(OSError):
            os.close(read_fd)
        writer.join(timeout=join_timeout_seconds)


def _assert_no_secret(payload: bytes, secrets: Mapping[str, str], *, where: str) -> None:
    leaked = sorted(
        ref
        for ref, value in secrets.items()
        if value
        and any(
            variant in payload
            for raw in (value.encode("utf-8"),)
            for variant in (raw, raw[::-1], base64.b64encode(raw))
        )
    )
    if leaked:
        raise ProviderLocalRuntimeRefused("secret_leak", f"secret material leaked in {where}")


def _observe_descendants_best_effort(
    observe_descendants: Callable[[], None],
    *,
    diagnostic_sink: Callable[[ProviderLocalRuntimeRefused], None] | None,
) -> None:
    """Record a forced observation failure without changing invocation outcome."""

    try:
        observe_descendants()
    except ProviderLocalRuntimeRefused as failure:
        if diagnostic_sink is not None:
            with contextlib.suppress(Exception):
                diagnostic_sink(failure)


def _process_table_unavailable_refusal() -> ProviderLocalRuntimeRefused:
    return ProviderLocalRuntimeRefused(
        "provider_process_lease_invalid",
        "Provider process table is unavailable; install ps or fix procfs permissions",
    )


def _require_initial_descendant_observation(
    descendants: _DescendantTracker,
    *,
    timeout_seconds: float,
    diagnostic_sink: Callable[[ProviderLocalRuntimeRefused], None] | None,
) -> None:
    """Prove the descendant fence before releasing Provider input."""

    if descendants.has_successful_observation():
        return
    deadline = time.monotonic() + timeout_seconds
    while True:
        _observe_descendants_best_effort(
            descendants.observe,
            diagnostic_sink=diagnostic_sink,
        )
        if descendants.has_successful_observation():
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise _process_table_unavailable_refusal()
        time.sleep(min(descendants.poll_interval_seconds, remaining))


def _run_child(
    interpreter: Path,
    *,
    entrypoint: str,
    context: bytes,
    budgets: ProviderRuntimeBudgets,
    secret_fd: int | None,
    invocation_id: str,
    process_leases: ProviderProcessLeaseStore,
    deadline: ProviderSpawnDeadline | None = None,
    extra_pythonpath: Path | None = None,
    reviewed_local: bool = False,
) -> _ProcessOutcome:
    """Run one child; ``started``/``deadline``/elapsed duration read VALIDITY WINDOW.

    A Procedure run's ``deadline`` is checked last, immediately before the
    child exists: past it, nothing spawns and the run's budget refusal is
    raised; before it, the window the child is held to is clipped to what is
    left (measured from ``started``, so the clip can only end it earlier).

    This is the ONLY place the daemon spawns a Provider child, so the hosted
    execution policy is enforced here: a shared hosted profile with no isolated
    execution backend refuses before the process exists, not after. Served verbs
    gate earlier so the operator sees a clean refusal; this gate is what makes
    "no customer code runs" true of every path, including ones added later.
    """

    enforce_customer_code_execution_supported()
    if not reviewed_local or extra_pythonpath is not None:
        refuse_hosted_local_code()
    from cruxible_core.storage.preview_fence import is_previewing

    if is_previewing() and not getattr(process_leases, "_ephemeral_preview", False):
        with tempfile.TemporaryDirectory(prefix="cxp-") as preview_root:
            os.chmod(preview_root, 0o700)
            preview_leases = ProviderProcessLeaseStore(
                Path(preview_root) / "l",
                control_root=Path(preview_root) / "c",
                diagnostic_sink=process_leases._diagnostic_sink,
                acquisition_timeout_seconds=process_leases.acquisition_timeout_seconds,
                recovery_timeout_seconds=process_leases.recovery_timeout_seconds,
                recovery_aggregate_timeout_seconds=process_leases.recovery_aggregate_timeout_seconds,
                secret_writer_join_timeout_seconds=process_leases.secret_writer_join_timeout_seconds,
                stdin_writer_join_timeout_seconds=process_leases.stdin_writer_join_timeout_seconds,
                descendant_tracker_join_timeout_seconds=(
                    process_leases.descendant_tracker_join_timeout_seconds
                ),
                descendant_tracker_poll_interval_seconds=(
                    process_leases.descendant_tracker_poll_interval_seconds
                ),
                process_group_termination_timeout_seconds=(
                    process_leases.process_group_termination_timeout_seconds
                ),
                ephemeral_preview=True,
            )
            try:
                return _run_child(
                    interpreter,
                    entrypoint=entrypoint,
                    context=context,
                    budgets=budgets,
                    secret_fd=secret_fd,
                    invocation_id=invocation_id,
                    process_leases=preview_leases,
                    deadline=deadline,
                    extra_pythonpath=extra_pythonpath,
                    reviewed_local=reviewed_local,
                )
            finally:
                preview_leases.close()

    started = time.monotonic()
    environment = {
        "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "PYTHONNOUSERSITE": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    if extra_pythonpath is not None:
        environment["PYTHONPATH"] = str(extra_pythonpath)
    with tempfile.TemporaryDirectory(prefix=".child-", dir=process_leases.root.parent) as scratch:
        os.chmod(scratch, 0o700)
        environment["HOME"] = scratch
        environment["TMPDIR"] = scratch
        control_path = process_leases.prepare_control_path(invocation_id)
        wrapper = Path(scratch) / "provider_child_fence.py"
        wrapper.write_text(_CHILD_FENCE_WRAPPER, encoding="utf-8")
        command = [
            str(interpreter),
            str(wrapper),
            invocation_id,
            str(control_path),
            entrypoint,
            str(-1 if secret_fd is None else secret_fd),
        ]
        if deadline is not None:
            remaining = deadline.require_remaining()
            if remaining < budgets.wall_clock_seconds:
                budgets = budgets.model_copy(update={"wall_clock_seconds": remaining})
        process = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            pass_fds=(() if secret_fd is None else (secret_fd,)),
            cwd=scratch,
            env=environment,
            start_new_session=True,
            close_fds=True,
        )
        try:
            descendants = _DescendantTracker(
                process.pid,
                invocation_id=invocation_id,
                poll_interval_seconds=process_leases.descendant_tracker_poll_interval_seconds,
            )
        except BaseException as exc:
            try:
                _terminate_process_group(
                    process,
                    process_leases.process_group_termination_timeout_seconds,
                    descendants=None,
                )
            except ProviderLocalRuntimeRefused as fence:
                raise fence from exc
            if isinstance(exc, ProviderLocalRuntimeRefused):
                raise
            raise ProviderLocalRuntimeRefused(
                "provider_process_lease_invalid",
                "provider descendant tracker could not start",
            ) from exc
        try:
            # Establish the first observation while the root still owns any
            # already-spawned descendants.  Every later kill point forces
            # another snapshot before signalling the group.
            _observe_descendants_best_effort(
                descendants.observe,
                diagnostic_sink=process_leases.record_diagnostic,
            )
            process_leases.publish(
                invocation_id,
                pid=process.pid,
                process_group_id=process.pid,
            )
            lease = process_leases.require(invocation_id)
        except ProviderLocalRuntimeRefused as lease_refusal:
            # A child that cannot prove its own lease must not outlive the
            # failed invocation boundary.
            try:
                _terminate_process_group(
                    process,
                    process_leases.process_group_termination_timeout_seconds,
                    descendants=descendants,
                    diagnostic_sink=process_leases.record_diagnostic,
                )
            except ProviderLocalRuntimeRefused as fence:
                lease_refusal.details["process_fence_failure"] = {
                    "code": fence.code,
                    "message": str(fence),
                }
            finally:
                descendants.close(
                    timeout_seconds=process_leases.descendant_tracker_join_timeout_seconds
                )
            record_path, control_path = process_leases.paths(invocation_id)
            for path in (record_path, control_path):
                with contextlib.suppress(FileNotFoundError, OSError):
                    path.unlink()
            raise

        refusal: ProviderLocalRuntimeRefused | None = None
        try:
            _require_initial_descendant_observation(
                descendants,
                timeout_seconds=min(
                    process_leases.acquisition_timeout_seconds,
                    max(started + budgets.wall_clock_seconds - time.monotonic(), 0.0),
                ),
                diagnostic_sink=process_leases.record_diagnostic,
            )
            outcome = _collect_child_output(
                process,
                context=context,
                budgets=budgets,
                started=started,
                writer_join_timeout_seconds=process_leases.stdin_writer_join_timeout_seconds,
                observe_descendants=descendants.observe,
                observation_diagnostic_sink=process_leases.record_diagnostic,
            )
            return outcome
        except ProviderLocalRuntimeRefused as exc:
            refusal = exc
            raise
        finally:
            try:
                _terminate_process_group(
                    process,
                    process_leases.process_group_termination_timeout_seconds,
                    descendants=descendants,
                    diagnostic_sink=process_leases.record_diagnostic,
                )
            except ProviderLocalRuntimeRefused as fence:
                if refusal is None:
                    raise
                refusal.details["process_fence_failure"] = {
                    "code": fence.code,
                    "message": str(fence),
                }
            else:
                process_leases.release(lease)
            finally:
                descendants.close(
                    timeout_seconds=process_leases.descendant_tracker_join_timeout_seconds
                )


def _collect_child_output(
    process: subprocess.Popen[bytes],
    *,
    context: bytes,
    budgets: ProviderRuntimeBudgets,
    started: float,
    writer_join_timeout_seconds: float,
    observe_descendants: Callable[[], None] | None = None,
    observation_diagnostic_sink: Callable[[ProviderLocalRuntimeRefused], None] | None = None,
) -> _ProcessOutcome:
    def observe_best_effort() -> None:
        if observe_descendants is None:
            return
        _observe_descendants_best_effort(
            observe_descendants,
            diagnostic_sink=observation_diagnostic_sink,
        )

    def write_stdin() -> None:
        try:
            assert process.stdin is not None
            process.stdin.write(context)
            process.stdin.flush()
            if observe_descendants is not None:
                # The child cannot finish a whole-document input read until
                # EOF. Snapshot after the bytes are delivered but before
                # closing stdin so fast cross-session escapes are observable.
                observe_best_effort()
            process.stdin.close()
        except (BrokenPipeError, OSError, ValueError):
            pass

    writer = threading.Thread(target=Context().run, args=(write_stdin,), daemon=True)
    writer.start()
    assert process.stdout is not None and process.stderr is not None
    streams = (process.stdout, process.stderr)
    buffers = {stream.fileno(): bytearray() for stream in streams}
    selector = selectors.DefaultSelector()
    try:
        for stream in streams:
            selector.register(stream, selectors.EVENT_READ)
        deadline = started + budgets.wall_clock_seconds
        open_streams = len(streams)
        refusal: tuple[str, str] | None = None
        child_activity_observed = False
        while open_streams and refusal is None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                refusal = ("budget_wall_clock", "provider exceeded wall-clock budget")
                break
            for key, _ in selector.select(timeout=min(remaining, 0.1)):
                total = sum(len(value) for value in buffers.values())
                chunk = os.read(key.fd, min(_READ_CHUNK, budgets.output_bytes - total + 1))
                if not chunk:
                    selector.unregister(key.fileobj)
                    open_streams -= 1
                    continue
                if total + len(chunk) > budgets.output_bytes:
                    refusal = ("budget_output_size", "provider exceeded aggregate output budget")
                    break
                buffers[key.fd].extend(chunk)
                if not child_activity_observed and observe_descendants is not None:
                    # A successful provider must emit its envelope after its
                    # work. Capture one event-driven snapshot while the root
                    # still owns cross-session descendants, independently of
                    # the configured background polling cadence.
                    observe_best_effort()
                    child_activity_observed = True
        if refusal is not None:
            raise ProviderLocalRuntimeRefused(*refusal)
        while True:
            if _process_exited_without_reaping(process.pid):
                if observe_descendants is not None:
                    observe_best_effort()
                break
            if time.monotonic() >= deadline:
                raise ProviderLocalRuntimeRefused(
                    "budget_wall_clock", "provider exceeded wall-clock budget"
                )
            time.sleep(0.005)
        return _ProcessOutcome(
            stdout=bytes(buffers[process.stdout.fileno()]),
            stderr=bytes(buffers[process.stderr.fileno()]),
            duration_seconds=time.monotonic() - started,
        )
    finally:
        selector.close()
        if process.stdin is not None:
            with contextlib.suppress(BrokenPipeError, OSError, ValueError):
                process.stdin.close()
        writer.join(timeout=writer_join_timeout_seconds)


def _process_exited_without_reaping(pid: int) -> bool:
    """Observe child exit without releasing its pid for reuse.

    ``os.waitid(..., WNOWAIT)`` is the primary path (Linux; macOS from Python
    3.13). Where it is missing (macOS Python 3.11/3.12) a kqueue ``NOTE_EXIT``
    registration observes the exit instead; neither path reaps the child.
    """

    waitid = getattr(os, "waitid", None)
    if waitid is not None:
        try:
            result = waitid(
                os.P_PID,
                pid,
                os.WEXITED | os.WNOHANG | os.WNOWAIT,
            )
        except ChildProcessError:
            return True
        return result is not None
    return _process_exited_via_kqueue(pid)


def _process_exited_via_kqueue(pid: int) -> bool:
    """Observe an unreaped child's exit through kqueue without reaping it.

    Registering ``NOTE_EXIT`` on a child that already exited (a zombie, since the
    caller has not reaped it) returns an event at once: either the exit note or
    an ``ESRCH`` error event. A live child returns no event.
    """

    # kqueue names are absent from the Linux stubs; this path only runs where
    # os.waitid is missing (macOS before Python 3.13).
    select_module: Any = select
    kqueue_factory = getattr(select_module, "kqueue", None)
    if kqueue_factory is None:
        raise ProviderLocalRuntimeRefused(
            "provider_process_lease_invalid",
            "provider exit cannot be observed without reaping on this platform",
        )
    queue = kqueue_factory()
    try:
        event = select_module.kevent(
            pid,
            filter=select_module.KQ_FILTER_PROC,
            flags=select_module.KQ_EV_ADD | select_module.KQ_EV_ONESHOT,
            fflags=select_module.KQ_NOTE_EXIT,
        )
        try:
            events = queue.control([event], 1, 0)
        except ProcessLookupError:
            return True
        return bool(events)
    finally:
        queue.close()


def _terminate_process_group(
    process: subprocess.Popen[bytes],
    timeout_seconds: float,
    *,
    descendants: _DescendantTracker | None,
    diagnostic_sink: Callable[[ProviderLocalRuntimeRefused], None] | None = None,
) -> None:
    """Kill an unreaped group, reap its leader, then sweep exact descendants."""

    snapshot_failure: ProviderLocalRuntimeRefused | None = None
    observed_descendants: tuple[ProviderDescendantProcessV1, ...]
    if descendants is None:
        observed_descendants = ()
    else:
        try:
            observed_descendants = descendants.snapshot()
        except ProviderLocalRuntimeRefused as exc:
            observed_descendants = descendants.retained()
            snapshot_failure = exc
    if process.returncode is None:
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            os.killpg(process.pid, signal.SIGKILL)
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        try:
            process.wait(timeout=min(0.05, max(deadline - time.monotonic(), 0.001)))
        except subprocess.TimeoutExpired:
            continue
        kill_descendants(observed_descendants)
        if snapshot_failure is not None:
            if diagnostic_sink is not None:
                with contextlib.suppress(Exception):
                    diagnostic_sink(snapshot_failure)
            snapshot_failure = None
        try:
            os.killpg(process.pid, 0)
            group_alive = True
        except ProcessLookupError:
            group_alive = False
        except PermissionError:
            group_alive = True
        except OSError as exc:
            raise ProviderLocalRuntimeRefused(
                "provider_process_lease_invalid",
                "provider process-group identity cannot be verified",
            ) from exc
        if not group_alive and not any(descendant_is_live(item) for item in observed_descendants):
            if descendants is not None and not descendants.has_successful_observation():
                raise _process_table_unavailable_refusal()
            return
    raise ProviderLocalRuntimeRefused(
        "provider_process_group_survived_recovery",
        "provider process group survived its configured termination deadline",
    )


_CHILD_FENCE_WRAPPER = """\
import os
import runpy
import signal
import socket
import subprocess
import sys
import threading

invocation_id, control_path, entrypoint, secret_fd_text = sys.argv[1:5]
secret_fd = int(secret_fd_text)
if secret_fd >= 0:
    os.set_inheritable(secret_fd, False)
server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
server.bind(control_path)
os.chmod(control_path, 0o600)
server.listen(2)

def echo():
    while True:
        try:
            connection, _ = server.accept()
        except OSError:
            return
        with connection:
            data = connection.recv(4096).decode("utf-8")
            connection.sendall(invocation_id.encode("utf-8") if data == invocation_id else b"")

threading.Thread(target=echo, daemon=True).start()
sys.argv = ["cruxible_provider_runtime.child", "--entrypoint", entrypoint]

def sweep_descendants():
    rows = []
    try:
        completed = subprocess.run(
            ["ps", "-Ao", "pid=,ppid=,pgid=,sess="], capture_output=True, text=True, check=False
        )
        ps_lines = completed.stdout.splitlines() if completed.returncode == 0 else []
    except PermissionError:
        ps_lines = []
    except OSError:
        ps_lines = []
    if ps_lines:
        is_darwin = sys.platform == "darwin"
        for line in ps_lines:
            try:
                pid, ppid, pgid, sid = (int(item) for item in line.split())
            except (TypeError, ValueError):
                continue
            if is_darwin:
                try:
                    sid = os.getsid(pid)
                except OSError:
                    continue
            rows.append((pid, ppid, pgid, sid))
    elif sys.platform == "darwin":
        try:
            import ctypes
            import struct

            lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
            lib.proc_listallpids.argtypes = [ctypes.c_void_p, ctypes.c_int]
            lib.proc_listallpids.restype = ctypes.c_int
            lib.proc_pidinfo.argtypes = [
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_uint64,
                ctypes.c_void_p,
                ctypes.c_int,
            ]
            lib.proc_pidinfo.restype = ctypes.c_int
            est = lib.proc_listallpids(None, 0)
            if est > 0:
                pbuf = (ctypes.c_int * (est + 128))()
                cnt = lib.proc_listallpids(pbuf, ctypes.sizeof(pbuf))
                ibuf = ctypes.create_string_buffer(136)
                for raw_pid in pbuf[: max(cnt, 0)]:
                    pid = int(raw_pid)
                    if pid <= 0:
                        continue
                    if lib.proc_pidinfo(pid, 3, 0, ibuf, 136) != 136:
                        continue
                    pbi_pid, pbi_ppid = struct.unpack_from("<II", ibuf.raw, 12)
                    pbi_pgid = struct.unpack_from("<I", ibuf.raw, 100)[0]
                    try:
                        sid = os.getsid(pbi_pid)
                    except OSError:
                        continue
                    rows.append((pbi_pid, pbi_ppid, pbi_pgid, sid))
        except OSError:
            pass
    children = {}
    for row in rows:
        children.setdefault(row[1], []).append(row)
    root = os.getpid()
    root_group = os.getpgid(root)
    root_session = os.getsid(root)
    pending = [root]
    while pending:
        parent = pending.pop()
        for pid, _ppid, pgid, sid in children.get(parent, []):
            pending.append(pid)
            if sid != root_session or pgid != root_group:
                try:
                    os.kill(pid, signal.SIGKILL)
                except OSError:
                    pass

try:
    runpy.run_module("cruxible_provider_runtime.child", run_name="__main__")
finally:
    sweep_descendants()
"""


__all__ = [
    "AllowedProviderBuildKey",
    "BoundLocalProviderV1",
    "EnvironmentProviderSecretResolver",
    "FileProviderSecretStore",
    "LocalProviderDeploymentV1",
    "LocalProviderExecutionDriver",
    "ProviderDriverOutcomeV1",
    "ProviderLocalRuntimeRefused",
    "ProviderLocalRuntimeInvoker",
    "ProviderMaterializationSealFileV2",
    "ProviderMaterializationSealV2",
    "ProviderSecretResolverRegistry",
    "ProviderSpawnDeadline",
    "provider_build_identity_tuple",
    "provider_environment_secret_key",
    "require_provider_build_allowed_for_runtime",
    "translate_provider_budget",
]
