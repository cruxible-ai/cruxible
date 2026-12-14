"""Accepted provider identities and their externally held signing keys.

Active provider artifacts are ``NamedProviderBuild`` (``cruxible-provider-v6`` /
``cruxible-provider-v7``) and ``NamedProviderIdentity``
(``cruxible-provider-identity-v3``). Frozen v1–v4 provider verifiers live in
``cruxible_client.contracts._legacy.providers`` and are wired into
``ProviderAny`` / ``parse_provider`` strictly for historical ledger replay.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Annotated, ClassVar, Literal, TypeAlias, TypeGuard

from pydantic import Field, SerializeAsAny, TypeAdapter, field_validator, model_validator

from cruxible_client.contracts._legacy.providers import (
    Provider as _LegacyProviderV3,
)
from cruxible_client.contracts._legacy.providers import (
    ProviderBuild as _LegacyProviderBuildV4,
)
from cruxible_client.contracts._legacy.providers import (
    ProviderV1 as _LegacyProviderV1,
)
from cruxible_client.contracts._legacy.providers import (
    ProviderV2 as _LegacyProviderV2,
)
from cruxible_client.contracts._provider_shared import (
    _BUILD_KEY_RE,
    _PROVIDER_NAME_RE,
    CAS_PYTHON_ENVIRONMENT_PIN_KEY,
    CAS_WHEEL_ENVIRONMENT_PIN_KEY,
    PROVIDER_IMPLEMENTATION_DOMAIN,
    PipelineCasBindingMeta,
    ProviderCasSourcePin,
    ProviderCasWheelDependencyPin,
    ProviderCasWheelPin,
    ProviderContainerBackendPin,
    ProviderContainerMaterializationReference,
    ProviderDistributionPin,
    ProviderDistributionRef,
    ProviderFormatError,
    ProviderImageProvenance,
    ProviderImplementationManifest,
    ProviderImplementationRecord,
    ProviderLocalDistributionPin,
    ProviderLocalEnvBackendPin,
    ProviderLocalMaterializationReference,
    ProviderMaterializationReference,
    ProviderRuntimeArtifactPayload,
    ProviderRuntimeManifest,
    ProviderSigningKey,
    _ProviderBase,
    _RuntimeProviderBase,
    _sha256,
    _StrictProviderModel,
    _validate_provider_identity,
    cas_wheel_effective_extras,
    cas_wheel_environment_pin_key,
    cas_wheel_materialization_pin_digest,
    normalized_distribution_name,
    provider_build_key,
    provider_build_key_of,
    provider_expected_implementation_records,
    provider_implementation_digest,
    provider_manifest_digest,
    provider_runtime_artifact_digest,
)
from cruxible_client.contracts.artifacts import (
    ArtifactIdentity,
    ArtifactNameRef,
    ArtifactPin,
)
from cruxible_client.contracts.canonical import (
    ArtifactDigest,
    pretty_canonical_bytes,
    typed_digest,
)
from cruxible_client.contracts.content_memo import ParseMemo, ValueMemo, sealed_memo
from cruxible_client.contracts.diagnostics import CompilerDiagnostic
from cruxible_client.contracts.errors import path_addressable_refusal
from cruxible_client.contracts.governance import PermissionTier
from cruxible_client.contracts.provider_registration import (
    PROVIDER_CAPABILITY_RESERVED,
    evaluate_declared_operations,
)
from cruxible_client.contracts.semantic import SemanticAddress


class NamedProviderBuild(_RuntimeProviderBase):
    """A provider build as this release accepts it: named references and typed operations."""

    artifact_format: Literal[
        "cruxible-provider-v6", "cruxible-provider-v7", "cruxible-provider-v8"
    ] = "cruxible-provider-v6"
    runtime_artifact: ProviderRuntimeArtifactPayload
    #: CAS SHA-256 digest of the authored source (or staged wheel) pinned by a v8 build.
    source_digest: str | None = Field(default=None, exclude_if=lambda value: value is None)
    capture_contracts: tuple[ArtifactNameRef, ...] = ()
    capture_contract_digests: ClassVar[tuple[str, ...]] = ()
    pins: ClassVar[tuple[ArtifactPin, ...]] = ()

    @field_validator("source_digest")
    @classmethod
    def _validate_source_digest(cls, value: str | None) -> str | None:
        return None if value is None else _sha256(value, label="source_digest")

    @model_validator(mode="before")
    @classmethod
    def _default_secret_format(cls, data: object) -> object:
        if isinstance(data, Mapping) and "artifact_format" not in data:
            runtime = data.get("runtime_artifact")
            dist = (
                runtime.get("distribution")
                if isinstance(runtime, Mapping)
                else getattr(runtime, "distribution", None)
            )
            mat_src = (
                dist.get("materialization_source")
                if isinstance(dist, Mapping)
                else getattr(dist, "materialization_source", None)
            )
            if data.get("source_digest") is not None or mat_src in ("cas_python", "cas_wheel"):
                return {**data, "artifact_format": "cruxible-provider-v8"}
            ops = data.get("operations")
            if isinstance(ops, (list, tuple)) and any(
                (isinstance(op, Mapping) and bool(op.get("secrets")))
                or bool(getattr(op, "secrets", ()))
                for op in ops
            ):
                return {**data, "artifact_format": "cruxible-provider-v7"}
        return data

    @field_validator("capture_contracts")
    @classmethod
    def _named_captures(cls, value: tuple[ArtifactNameRef, ...]) -> tuple[ArtifactNameRef, ...]:
        names = tuple(item.target.qualified for item in value)
        if any(item.target.kind != "CaptureContract" for item in value) or names != tuple(
            sorted(set(names))
        ):
            raise ValueError("Provider capture declarations must name sorted unique contracts")
        return value

    @model_validator(mode="after")
    def _validate_build(self) -> NamedProviderBuild:
        _validate_provider_identity(self.identity, built=True)
        self._validate_runtime_correspondence(self.runtime_artifact)
        if self.build_key != provider_build_key(self.runtime_artifact).value:
            raise ValueError(
                "build_key_mismatch: the identity's build key is not the key of the "
                "runtime artifact it carries"
            )
        dist = self.runtime_artifact.distribution
        is_cas = isinstance(dist, ProviderCasSourcePin | ProviderCasWheelPin)
        if is_cas or self.source_digest is not None:
            if self.artifact_format != "cruxible-provider-v8":
                raise ValueError(
                    "a Provider build pinning CAS code or source_digest must use "
                    "cruxible-provider-v8"
                )
            if isinstance(dist, ProviderCasSourcePin):
                if self.source_digest != dist.sha256:
                    raise ValueError(
                        "source_digest_mismatch: cas_python Provider source_digest must equal "
                        "distribution.sha256"
                    )
            elif isinstance(dist, ProviderCasWheelPin):
                expected_src = dist.source_sha256 or dist.sha256
                if self.source_digest != expected_src:
                    raise ValueError(
                        "source_digest_mismatch: cas_wheel Provider source_digest must equal "
                        "distribution.source_sha256 or distribution.sha256"
                    )
            return self
        if self.artifact_format == "cruxible-provider-v8":
            raise ValueError(
                "cruxible-provider-v8 is reserved for CAS-staged Providers or builds pinning "
                "source_digest; ordinary builds stay cruxible-provider-v6 or cruxible-provider-v7"
            )
        has_secrets = any(op.secrets for op in self.operations)
        if (self.artifact_format == "cruxible-provider-v7") != has_secrets:
            raise ValueError(
                "a Provider build declaring operation secret slots is cruxible-provider-v7; "
                "one without secret slots stays cruxible-provider-v6"
            )
        return self


class NamedProviderIdentity(_ProviderBase):
    """A signing Provider identity without a package runtime."""

    artifact_format: Literal["cruxible-provider-identity-v3"] = "cruxible-provider-identity-v3"
    capture_contracts: tuple[ArtifactNameRef, ...] = ()
    capture_contract_digests: ClassVar[tuple[str, ...]] = ()
    pins: ClassVar[tuple[ArtifactPin, ...]] = ()

    @model_validator(mode="after")
    def _declarations(self) -> NamedProviderIdentity:
        _validate_provider_identity(self.identity, built=False)
        if not self.signing_keys:
            raise ValueError("a signing Provider requires signing keys")
        names = tuple(ref.target.qualified for ref in self.capture_contracts)
        if any(ref.target.kind != "CaptureContract" for ref in self.capture_contracts) or (
            names != tuple(sorted(set(names)))
        ):
            raise ValueError("Provider declarations must name sorted unique artifacts")
        return self


#: Every Provider format carrying a runtime artifact and operation table (v2–v4, v6–v7).
RuntimeProvider: TypeAlias = (
    NamedProviderBuild | _LegacyProviderBuildV4 | _LegacyProviderV3 | _LegacyProviderV2
)
#: Every Provider carrying a schema-2 prepared package runtime (v3–v4, v6–v7).
PackageRuntimeProvider: TypeAlias = NamedProviderBuild | _LegacyProviderBuildV4 | _LegacyProviderV3
#: Every build-keyed Provider artifact (``Provider:<name>/<build>``, v4/v6/v7).
BuiltProvider: TypeAlias = NamedProviderBuild | _LegacyProviderBuildV4

ProviderAny: TypeAlias = Annotated[
    _LegacyProviderV1
    | _LegacyProviderV2
    | _LegacyProviderV3
    | _LegacyProviderBuildV4
    | NamedProviderBuild
    | NamedProviderIdentity,
    Field(discriminator="artifact_format"),
]
_PROVIDER_ADAPTER: TypeAdapter[ProviderAny] = TypeAdapter(ProviderAny)


def is_runtime_provider(provider: object) -> TypeGuard[RuntimeProvider]:
    """True when ``provider`` carries a package runtime artifact and operations."""

    return isinstance(provider, _RuntimeProviderBase)


def is_package_runtime_provider(provider: object) -> TypeGuard[PackageRuntimeProvider]:
    """True when ``provider`` carries a schema-2 prepared package runtime artifact."""

    return isinstance(provider, (NamedProviderBuild, _LegacyProviderBuildV4, _LegacyProviderV3))


def is_provider_build(provider: object) -> TypeGuard[BuiltProvider]:
    """True when ``provider`` is a build-keyed artifact (``Provider:<name>/<build>``)."""

    return isinstance(provider, (NamedProviderBuild, _LegacyProviderBuildV4))


def provider_declares_capture_contract(provider: ProviderAny, identity: ArtifactIdentity) -> bool:
    if isinstance(provider, NamedProviderBuild | NamedProviderIdentity):
        return any(ref.target == identity for ref in provider.capture_contracts)
    return any(
        pin.role == "capture-contract"
        and pin.target == identity
        and pin.artifact_digest in provider.capture_contract_digests
        for pin in provider.pins
    )


class ProviderBuildName(_StrictProviderModel):
    """A Provider identity name split into the provider and, for a build, its key."""

    name: str
    #: The 64-hex build key; None names a single-path Provider (a built-in, or
    #: one registered before builds), which is itself one build of its name.
    build: str | None = None

    @field_validator("name")
    @classmethod
    def _name(cls, value: str) -> str:
        if not _PROVIDER_NAME_RE.fullmatch(value):
            raise ValueError("Provider name must be a canonical identifier")
        return value

    @field_validator("build")
    @classmethod
    def _build(cls, value: str | None) -> str | None:
        if value is not None and not _BUILD_KEY_RE.fullmatch(value):
            raise ValueError("a build key is 64 lowercase hex characters")
        return value

    @property
    def identity_name(self) -> str:
        return self.name if self.build is None else f"{self.name}/{self.build}"


_PROVIDER_BUILD_NAMES: ValueMemo[ProviderBuildName] = ValueMemo(capacity=4096)


def parse_provider_build_name(identity_name: str) -> ProviderBuildName:
    """Parse the immutable identity string once; malformed names are never retained."""
    return _PROVIDER_BUILD_NAMES.derive(
        identity_name, lambda: _parse_provider_build_name(identity_name)
    )


def _parse_provider_build_name(identity_name: str) -> ProviderBuildName:
    name, slash, build = identity_name.partition("/")
    try:
        return ProviderBuildName(name=name, build=build if slash else None)
    except ValueError as exc:
        raise path_addressable_refusal(
            ProviderFormatError,
            code="cruxible.provider.identity_invalid",
            kind="Provider",
            value=identity_name,
            pattern=(
                f"{_PROVIDER_NAME_RE.pattern} (optional /<build> matching {_BUILD_KEY_RE.pattern})"
                if slash
                else _PROVIDER_NAME_RE.pattern
            ),
        ) from exc


def provider_path(name: str) -> str:
    """The path of the Provider whose identity name is ``name`` (a build or single path)."""

    parsed = parse_provider_build_name(name)
    if parsed.build is None:
        return f"providers/{parsed.name}.json"
    return f"providers/{parsed.name}/{parsed.build}.json"


def provider_builds_prefix(name: str) -> str:
    """The tree prefix holding every build of ``name`` (its single path aside)."""

    return f"providers/{parse_provider_build_name(name).name}/"


def render_provider(provider: ProviderAny) -> bytes:
    return pretty_canonical_bytes(provider.model_dump(mode="json"))


_PROVIDER_PARSES: ParseMemo[ProviderAny] = ParseMemo(capacity=256, max_bytes=8 * 1024 * 1024)


def parse_provider(
    content: bytes,
    *,
    path: str,
) -> ProviderAny:
    """Parse once per exact (path, bytes); see ``content_memo``."""
    return _PROVIDER_PARSES.parse(content, path, None, lambda: _parse_provider(content, path=path))


def _parse_provider(
    content: bytes,
    *,
    path: str,
) -> ProviderAny:
    try:
        provider = _PROVIDER_ADAPTER.validate_python(json.loads(content))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ProviderFormatError("Provider failed strict versioned validation") from exc
    if provider_path(provider.identity.name) != path:
        raise ProviderFormatError("Provider identity/path disagreement")
    if render_provider(provider) != content:
        raise ProviderFormatError("Provider is not in canonical wire form")
    return provider


@sealed_memo
def provider_digest(provider: ProviderAny) -> ArtifactDigest:
    if is_runtime_provider(provider):
        return typed_digest(
            ArtifactDigest,
            provider.artifact_format,
            provider.model_dump(mode="json"),
        )
    return typed_digest(
        ArtifactDigest,
        "playbill-envelope-v1",
        provider.model_dump(mode="json"),
    )


class AcceptedProvider(_StrictProviderModel):
    path: str
    provider: SerializeAsAny[ProviderAny]
    artifact_digest: str

    @model_validator(mode="after")
    def _correspondence(self) -> AcceptedProvider:
        if self.path != provider_path(self.provider.identity.name):
            raise ValueError("accepted Provider path does not reproduce")
        if self.artifact_digest != provider_digest(self.provider).tagged:
            raise ValueError("accepted Provider digest does not reproduce")
        return self


class ProviderLawResult(_StrictProviderModel):
    verdict: Literal["accepted", "refused"]
    artifact_digest: str | None = None
    required_tier: PermissionTier | None = None
    approval_scope: tuple[str, ...] = ()
    diagnostics: tuple[CompilerDiagnostic, ...] = ()


def _law_refusal(code: str, message: str, *, path: str) -> ProviderLawResult:
    return ProviderLawResult(
        verdict="refused",
        diagnostics=(
            CompilerDiagnostic(
                code=code,
                severity="error",
                message=message,
                subject=SemanticAddress.whole_artifact(path),
            ),
        ),
    )


def _build_runtime(provider: BuiltProvider, *, by_name: bool = False) -> dict[str, object]:
    """What a build runs: fixed for its whole lineage."""

    result: dict[str, object] = {
        "control_domain": provider.control_domain,
        "runtime_artifact": provider.runtime_artifact.model_dump(mode="json"),
        "implementations": [item.model_dump(mode="json") for item in provider.implementations],
        "operations": [item.model_dump(mode="json") for item in provider.operations],
        "declares": None
        if provider.declares is None
        else provider.declares.model_dump(mode="json"),
    }
    del by_name
    return result


def evaluate_provider_law(
    provider: SerializeAsAny[ProviderAny],
    *,
    path: str,
    predecessor: AcceptedProvider | None,
    reserved_refusal_codes: frozenset[str] = frozenset(),
    sibling_control_domains: frozenset[str] = frozenset(),
    by_name: bool = False,
    serves_reserved: bool = False,
) -> ProviderLawResult:
    """Identity, path, succession and the operation law.

    The operation law reads only what the build carries (``declares``); it
    never consults the instance's Contracts. ``serves_reserved`` admits a
    ``workspace.`` capability: true only for core's own builtin Provider.
    ``reserved_refusal_codes`` are the provider runtime's own codes: an
    operation declares its own refusals, never one of these.
    ``sibling_control_domains`` are the control domains of the other builds of
    this provider name: a new build joins its name's one control domain.
    """

    by_name = by_name or isinstance(provider, NamedProviderBuild | NamedProviderIdentity)
    if path != provider_path(provider.identity.name):
        return _law_refusal(
            "cruxible.provider.path_mismatch",
            "Provider identity/path disagreement.",
            path=path,
        )
    if predecessor is None:
        if provider.lifecycle.predecessor_digest is not None:
            return _law_refusal(
                "cruxible.provider.predecessor_missing",
                "A new Provider cannot name a predecessor.",
                path=path,
            )
        if any(domain != provider.control_domain for domain in sibling_control_domains):
            return _law_refusal(
                "cruxible.provider.control_domain_differs",
                f"Every build of {provider.provider_name} shares one control domain; this "
                f"build names {provider.control_domain!r}, another build names "
                f"{min(sibling_control_domains - {provider.control_domain})!r}.",
                path=path,
            )
    else:
        if provider.identity != predecessor.provider.identity or (
            provider.control_domain != predecessor.provider.control_domain
        ):
            return _law_refusal(
                "cruxible.provider.stable_identity_changed",
                "Provider identity and ultimate control domain are immutable in v1.",
                path=path,
            )
        if provider.lifecycle.predecessor_digest != predecessor.artifact_digest:
            return _law_refusal(
                "cruxible.provider.predecessor_mismatch",
                "Provider successor does not pin the exact predecessor.",
                path=path,
            )
        if is_runtime_provider(predecessor.provider) and not is_runtime_provider(provider):
            return _law_refusal(
                "cruxible.provider.wire_downgrade",
                "A Provider v2 lineage cannot be succeeded by the historical v1 wire.",
                path=path,
            )
        if is_provider_build(provider) and (
            not is_provider_build(predecessor.provider)
            or _build_runtime(provider, by_name=by_name)
            != _build_runtime(predecessor.provider, by_name=by_name)
        ):
            return _law_refusal(
                "cruxible.provider.build_immutable",
                "A provider build never changes what it runs: a successor may only retire "
                "it or change its signing keys and capture declarations. Install the new "
                "build alongside it.",
                path=path,
            )
    pinned_contracts = {
        pin.artifact_digest for pin in provider.pins if pin.role == "capture-contract"
    }
    if not set(provider.capture_contract_digests).issubset(pinned_contracts):
        return _law_refusal(
            "cruxible.provider.capture_contract_pin_missing",
            "Provider CaptureContract declarations require exact governed pins.",
            path=path,
        )
    if is_runtime_provider(provider):
        problem = operation_law_problem(
            provider,
            reserved_refusal_codes=reserved_refusal_codes,
            serves_reserved=serves_reserved,
        )
        if problem is not None:
            return _law_refusal(problem[0], problem[1], path=path)
    required_tier: PermissionTier = (
        "admin"
        if isinstance(provider, NamedProviderBuild)
        and provider.artifact_format == "cruxible-provider-v8"
        else "governed_write"
    )
    return ProviderLawResult(
        verdict="accepted",
        artifact_digest=provider_digest(provider).tagged,
        required_tier=required_tier,
        approval_scope=(),
    )


def operation_law_problem(
    provider: RuntimeProvider,
    *,
    reserved_refusal_codes: frozenset[str] = frozenset(),
    serves_reserved: bool = False,
) -> tuple[str, str] | None:
    """The install law for one build's operations: ``(code, message)`` or ``None``.

    Every Contract an operation names is pinned by digest, and the registration
    law holds over the carried copies (:func:`evaluate_declared_operations`:
    each pin resolves inside ``declares`` at its digest, carried Contracts pin
    their nested Contracts by digest, every named CaptureKind is carried,
    nothing unreached is carried, and no operation serves a ``workspace.``
    capability unless ``serves_reserved``). Names are unique (the model
    enforces it); no refusal code is one the provider runtime reserves; and
    every entrypoint is one the manifest exports. An operation's ``effect`` is
    the one declaration of whether it mutates the world. Cost: linear in the
    build's operations and carried shapes; the instance is never read.
    """

    if not provider.operations:
        return None
    for operation in provider.operations:
        unpinned = next((ref for ref in operation.contract_refs() if ref.digest is None), None)
        if unpinned is not None:
            return (
                "cruxible.provider.operation_contract_unpinned",
                f"Operation {operation.name!r} names {unpinned.spelling} without its digest; "
                "a build pins every operation Contract to its carried copy.",
            )
    assert provider.declares is not None  # the model pairs operations with declares
    for problem in evaluate_declared_operations(provider.operations, provider.declares):
        if serves_reserved and problem.code == PROVIDER_CAPABILITY_RESERVED:
            continue
        return (problem.code, problem.message)
    entrypoints = {item.entrypoint for item in provider.runtime_artifact.manifest.implementations}
    for operation in provider.operations:
        reserved = sorted(set(operation.refusals) & reserved_refusal_codes)
        if reserved:
            return (
                "cruxible.provider.operation_refusal_reserved",
                f"Operation {operation.name!r} declares refusal codes the provider "
                f"runtime reserves for its own machinery: {reserved}. An operation "
                "declares its own refusal codes.",
            )
        if operation.entrypoint not in entrypoints:
            return (
                "cruxible.provider.operation_entrypoint_unknown",
                f"Operation {operation.name!r} names an entrypoint the manifest lacks.",
            )
    return None


__all__ = [
    "AcceptedProvider",
    "BuiltProvider",
    "CAS_PYTHON_ENVIRONMENT_PIN_KEY",
    "CAS_WHEEL_ENVIRONMENT_PIN_KEY",
    "NamedProviderBuild",
    "NamedProviderIdentity",
    "PROVIDER_IMPLEMENTATION_DOMAIN",
    "PackageRuntimeProvider",
    "PipelineCasBindingMeta",
    "ProviderAny",
    "ProviderBuildName",
    "ProviderCasSourcePin",
    "ProviderCasWheelDependencyPin",
    "ProviderCasWheelPin",
    "cas_wheel_effective_extras",
    "cas_wheel_environment_pin_key",
    "cas_wheel_materialization_pin_digest",
    "ProviderContainerBackendPin",
    "ProviderContainerMaterializationReference",
    "ProviderDistributionPin",
    "ProviderDistributionRef",
    "ProviderFormatError",
    "ProviderImageProvenance",
    "ProviderImplementationManifest",
    "ProviderImplementationRecord",
    "ProviderLawResult",
    "ProviderLocalDistributionPin",
    "ProviderLocalEnvBackendPin",
    "ProviderLocalMaterializationReference",
    "ProviderMaterializationReference",
    "ProviderRuntimeArtifactPayload",
    "ProviderRuntimeManifest",
    "ProviderSigningKey",
    "RuntimeProvider",
    "evaluate_provider_law",
    "is_package_runtime_provider",
    "is_provider_build",
    "is_runtime_provider",
    "normalized_distribution_name",
    "operation_law_problem",
    "parse_provider",
    "parse_provider_build_name",
    "provider_build_key",
    "provider_build_key_of",
    "provider_builds_prefix",
    "provider_declares_capture_contract",
    "provider_digest",
    "provider_expected_implementation_records",
    "provider_implementation_digest",
    "provider_manifest_digest",
    "provider_path",
    "provider_runtime_artifact_digest",
    "render_provider",
]
