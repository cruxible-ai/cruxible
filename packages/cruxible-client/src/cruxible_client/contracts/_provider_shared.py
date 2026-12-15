"""Shared non-legacy provider value models, bases, and digest helpers.

Both active provider artifacts (``contracts/providers.py``) and frozen historical
provider verifiers (``contracts/_legacy/providers.py``) build on these shared
value types without coupling active formats to any legacy inheritance chain.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping
from datetime import datetime
from typing import Annotated, Any, Literal, TypeAlias
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from cruxible_client.contracts.artifacts import (
    ArtifactIdentity,
    ArtifactLifecycle,
    ArtifactPin,
)
from cruxible_client.contracts.canonical import (
    ArtifactDigest,
    Sha256Value,
    canonical_bytes,
    typed_digest,
)
from cruxible_client.contracts.errors import FormatError, path_addressable_value_error
from cruxible_client.contracts.provider_execution import ProviderExternalOccurrencePlan
from cruxible_client.contracts.provider_operations import validate_operations
from cruxible_client.contracts.provider_registration import (
    DeclaredOperation,
    ProviderDeclares,
)

# The occurrence plan names the operation model, which it cannot import itself
# (``provider_registration`` reaches ``captures``, which imports it).
ProviderExternalOccurrencePlan.model_rebuild(
    _types_namespace={"DeclaredOperation": DeclaredOperation}
)

_PROVIDER_NAME_RE = re.compile(r"^[a-z][a-z0-9_.-]{0,255}$")
_BUILD_KEY_RE = re.compile(r"^[0-9a-f]{64}$")
_DISTRIBUTION_SEPARATORS_RE = re.compile(r"[-_.]+")
_KEY_ID_RE = re.compile(r"^[a-z][a-z0-9_.:-]{0,127}$")
_PUBLIC_KEY_RE = re.compile(r"^[0-9a-f]{64}$")
_SHA256_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_DYNAMIC_ENDPOINT_FORMS = frozenset(
    {"dynamic:target-from-configuration", "dynamic:target-from-run-input"}
)
#: The provider runtime's implementation identity: ``sha256(domain || NUL ||
#: canonical JSON)`` over exactly ``{entrypoint, distribution_sha256}``.
PROVIDER_IMPLEMENTATION_DOMAIN = "cruxible.provider.implementation.v2"


class ProviderFormatError(FormatError):
    """A Provider artifact or canonical path is invalid."""


class _StrictProviderModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ProviderSigningKey(_StrictProviderModel):
    """One public key interval; private custody is never a Provider field."""

    tag: Literal["playbill-provider-signing-key-v1"] = "playbill-provider-signing-key-v1"
    key_id: str
    algorithm: Literal["ed25519"] = "ed25519"
    public_key: str
    valid_from: datetime
    valid_until: datetime | None = None
    status: Literal["active", "revoked"] = "active"

    @field_validator("key_id")
    @classmethod
    def _key_id(cls, value: str) -> str:
        if not _KEY_ID_RE.fullmatch(value):
            raise ValueError("Provider key_id must be a canonical identifier")
        return value

    @field_validator("public_key")
    @classmethod
    def _public_key(cls, value: str) -> str:
        if not _PUBLIC_KEY_RE.fullmatch(value):
            raise ValueError("Provider public_key must contain 32 bytes of lowercase hex")
        return value

    @model_validator(mode="after")
    def _interval(self) -> ProviderSigningKey:
        if self.valid_from.tzinfo is None or self.valid_from.utcoffset() is None:
            raise ValueError("Provider key validity must be timezone-aware")
        if self.valid_until is not None:
            if self.valid_until.tzinfo is None or self.valid_until.utcoffset() is None:
                raise ValueError("Provider key validity must be timezone-aware")
            if self.valid_until <= self.valid_from:
                raise ValueError("Provider key validity interval must be increasing")
        return self

    def active_at(self, moment: datetime) -> bool:
        return (
            self.status == "active"
            and moment >= self.valid_from
            and (self.valid_until is None or moment < self.valid_until)
        )


def _pin_key(pin: ArtifactPin) -> tuple[bytes, bytes]:
    return pin.role.encode("utf-8"), pin.target.qualified.encode("utf-8")


def _validate_capture_contract_digests(value: tuple[str, ...]) -> tuple[str, ...]:
    if value != tuple(sorted(set(value), key=lambda item: item.encode("ascii"))):
        raise ValueError("Provider CaptureContract digests must be sorted and unique")
    for digest in value:
        ArtifactDigest.from_tagged(digest)
    return value


def _validate_pins(value: tuple[ArtifactPin, ...]) -> tuple[ArtifactPin, ...]:
    if value != tuple(sorted(value, key=_pin_key)):
        raise ValueError("Provider pins must be canonically sorted")
    keys = tuple((item.role, item.target.qualified) for item in value)
    if len(keys) != len(set(keys)):
        raise ValueError("Provider pins must be unique by role and target")
    return value


def _validate_provider_identity(identity: ArtifactIdentity, *, built: bool) -> None:
    name, slash, build = identity.name.partition("/")
    if (
        identity.kind != "Provider"
        or not _PROVIDER_NAME_RE.fullmatch(name)
        or bool(slash) != built
        or (built and not _BUILD_KEY_RE.fullmatch(build))
    ):
        raise path_addressable_value_error(
            code="cruxible.provider.identity_invalid",
            kind="Provider",
            value=identity.qualified,
            pattern=(
                f"{_PROVIDER_NAME_RE.pattern} (build key {_BUILD_KEY_RE.pattern})"
                if built
                else _PROVIDER_NAME_RE.pattern
            ),
            detail="kind must be Provider" if identity.kind != "Provider" else None,
        )


def _sha256(value: str, *, label: str = "digest") -> str:
    if not _SHA256_RE.fullmatch(value):
        raise ValueError(f"Provider {label} must be canonical sha256:<lowercase-hex>")
    return value


def _external_domain_digest(domain: str, payload: Mapping[str, object]) -> str:
    """Reproduce the provider-runtime domain || NUL || canonical-JSON rule."""

    hasher = hashlib.sha256()
    hasher.update(domain.encode("utf-8"))
    hasher.update(b"\x00")
    hasher.update(canonical_bytes(dict(payload)))
    return f"sha256:{hasher.hexdigest()}"


class ProviderDistributionRef(_StrictProviderModel):
    name: str
    version: str


class ProviderImplementationManifest(_StrictProviderModel):
    """One entrypoint of a provider package's manifest (schema 2): how and where it runs.

    What it serves is the package's operations' business (each names its
    entrypoint; one entrypoint may serve several); whether it mutates the world
    is each operation's ``effect``.
    """

    entrypoint: str
    backends: tuple[Literal["local_env", "container"], ...]
    declared_endpoints: tuple[str, ...] = ()
    requires_extras: tuple[str, ...] = ()
    deterministic: bool

    @field_validator("entrypoint")
    @classmethod
    def _entrypoint(cls, value: str) -> str:
        module, separator, object_name = value.partition(":")
        if not separator or not module or not object_name:
            raise ValueError("Provider entrypoint must be module:object")
        return value

    @field_validator("backends")
    @classmethod
    def _backends(
        cls,
        value: tuple[Literal["local_env", "container"], ...],
    ) -> tuple[Literal["local_env", "container"], ...]:
        if not value or len(set(value)) != len(value):
            raise ValueError("Provider implementation backends must be nonempty and unique")
        return value

    @field_validator("requires_extras")
    @classmethod
    def _extras(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if len(set(value)) != len(value) or any(not item or item.strip() != item for item in value):
            raise ValueError("Provider implementation extras must be nonempty and unique")
        return value

    @field_validator("declared_endpoints")
    @classmethod
    def _endpoints(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        for entry in value:
            if entry in _DYNAMIC_ENDPOINT_FORMS:
                continue
            if entry.startswith("dynamic:"):
                raise ValueError("Provider manifest declares an unknown dynamic endpoint form")
            candidate = entry.strip()
            if "//" not in candidate:
                candidate = f"https://{candidate}"
            parts = urlsplit(candidate)
            if not parts.hostname:
                raise ValueError("Provider manifest endpoint has no host")
            # Accessing the parsed port reproduces the runtime's rejection of
            # malformed and out-of-range port spellings.
            _ = parts.port
        return value


class ProviderRuntimeManifest(_StrictProviderModel):
    """A provider package's ``manifest.yaml``, schema 2: one row per entrypoint."""

    schema_version: Literal[2] = 2
    provider_id: str
    distribution: ProviderDistributionRef
    entrypoint_group: Literal["cruxible.providers"] = "cruxible.providers"
    supported_protocol_majors: tuple[int, ...]
    implementations: tuple[ProviderImplementationManifest, ...]

    @field_validator("supported_protocol_majors")
    @classmethod
    def _protocols(cls, value: tuple[int, ...]) -> tuple[int, ...]:
        if not value:
            raise ValueError("Provider manifest must declare a protocol major")
        return value

    @field_validator("implementations")
    @classmethod
    def _implementations(
        cls,
        value: tuple[ProviderImplementationManifest, ...],
    ) -> tuple[ProviderImplementationManifest, ...]:
        entrypoints = tuple(item.entrypoint for item in value)
        if not value or len(entrypoints) != len(set(entrypoints)):
            raise ValueError(
                "Provider manifest implementations must be nonempty, one per entrypoint"
            )
        return value


def provider_manifest_digest(manifest: ProviderRuntimeManifest) -> str:
    return _external_domain_digest(
        "cruxible.provider.manifest.v1",
        manifest.model_dump(mode="json"),
    )


class ProviderDistributionPin(_StrictProviderModel):
    materialization_source: Literal["registry"] = Field(
        default="registry",
        exclude_if=lambda value: value == "registry",
    )
    name: str
    version: str
    filename: str
    sha256: str
    index_url: str
    url: str

    _distribution_digest = field_validator("sha256")(_sha256)

    @field_validator("filename")
    @classmethod
    def _filename(cls, value: str) -> str:
        if (
            not value
            or value in {".", ".."}
            or value.startswith(".")
            or any(character in value for character in ("/", "\\", ":", "\x00"))
        ):
            raise ValueError("Provider distribution filename must be a plain filename")
        return value


class ProviderLocalDistributionPin(_StrictProviderModel):
    """Exact wheel identity whose materialization comes from operator custody."""

    materialization_source: Literal["local"] = "local"
    name: str
    version: str
    filename: str
    sha256: str

    _distribution_digest = field_validator("sha256")(_sha256)

    @field_validator("filename")
    @classmethod
    def _filename(cls, value: str) -> str:
        return ProviderDistributionPin._filename(value)


class PipelineCasStepBindingMeta(_StrictProviderModel):
    """Per-step operation binding for a composable multi-step CAS Python pipeline."""

    step_name: str = Field(min_length=1, max_length=256)
    function_name: str = Field(min_length=1, max_length=256)
    operation_name: str = Field(min_length=1, max_length=256)
    serves: tuple[str, ...] = Field(min_length=1)
    input_contract: str = Field(min_length=1, max_length=256)
    output_contract: str = Field(min_length=1, max_length=256)
    out_capture_field: str | None = "reduced"
    record_sets: tuple[str, ...] = ()
    capture_inputs: tuple[str, ...] = ()
    #: Mapping of ``(param_name, unwrap_key)`` for upstream step derived-Capture inputs.
    #: ``unwrap_key`` is ``"value"`` for purely intermediate steps, the sole record-set name
    #: for a single-target emitting step, or ``None`` to pass the decoded dict as-is.
    step_capture_inputs: tuple[tuple[str, str | None], ...] = Field(
        default=(), exclude_if=lambda value: not value
    )
    optional_files: tuple[str, ...] = ()
    observed_at_field: str | None = None
    item_holds: bool = False
    is_intermediate: bool = False
    refusals: dict[str, str] = Field(default_factory=dict)
    absorbable_refusals: tuple[str, ...] = Field(default=(), exclude_if=lambda value: not value)
    description: str = ""
    file_input_schemas: dict[str, dict[str, Any]] = Field(
        default_factory=dict, exclude_if=lambda value: not value
    )

    @model_validator(mode="after")
    def _validate_absorbable_refusals(self) -> PipelineCasStepBindingMeta:
        if self.absorbable_refusals:
            if tuple(sorted(set(self.absorbable_refusals), key=str.encode)) != (
                self.absorbable_refusals
            ):
                raise ValueError("absorbable_refusals must be sorted and unique")
            unknown = sorted(set(self.absorbable_refusals) - set(self.refusals))
            if unknown:
                raise ValueError(f"absorbable_refusals names undeclared refusal code(s): {unknown}")
        return self


class PipelineCasBindingMeta(_StrictProviderModel):
    """Deterministic pipeline-to-reducer binding metadata pinned by a CAS Python Provider."""

    function_name: str = Field(min_length=1, max_length=256)
    operation_name: str = Field(min_length=1, max_length=256)
    serves: tuple[str, ...] = Field(min_length=1)
    input_contract: str = Field(min_length=1, max_length=256)
    output_contract: str = Field(min_length=1, max_length=256)
    out_capture_field: str | None = "reduced"
    record_sets: tuple[str, ...] = ()
    capture_inputs: tuple[str, ...] = ()
    optional_files: tuple[str, ...] = ()
    observed_at_field: str | None = None
    item_holds: bool = False
    refusals: dict[str, str] = Field(default_factory=dict)
    absorbable_refusals: tuple[str, ...] = Field(default=(), exclude_if=lambda value: not value)
    description: str = ""
    steps: tuple[tuple[str, str], ...] = Field(default=(), exclude_if=lambda value: not value)
    step_bindings: tuple[PipelineCasStepBindingMeta, ...] = Field(
        default=(), exclude_if=lambda value: not value
    )
    file_input_schemas: dict[str, dict[str, Any]] = Field(
        default_factory=dict, exclude_if=lambda value: not value
    )

    @model_validator(mode="after")
    def _validate_absorbable_refusals(self) -> PipelineCasBindingMeta:
        if self.absorbable_refusals:
            if tuple(sorted(set(self.absorbable_refusals), key=str.encode)) != (
                self.absorbable_refusals
            ):
                raise ValueError("absorbable_refusals must be sorted and unique")
            unknown = sorted(set(self.absorbable_refusals) - set(self.refusals))
            if unknown:
                raise ValueError(f"absorbable_refusals names undeclared refusal code(s): {unknown}")
        return self


class ProviderCasSourcePin(_StrictProviderModel):
    """Single-file pure-Python stdlib source stored in instance CAS, executed in shared runtime."""

    materialization_source: Literal["cas_python"] = "cas_python"
    name: str
    version: str
    filename: str
    sha256: str
    binding: PipelineCasBindingMeta

    _distribution_digest = field_validator("sha256")(_sha256)

    @field_validator("filename")
    @classmethod
    def _filename(cls, value: str) -> str:
        cleaned = ProviderDistributionPin._filename(value)
        if not cleaned.endswith(".py"):
            raise ValueError("CAS Python provider filename must end with '.py'")
        return cleaned


class ProviderCasWheelDependencyPin(_StrictProviderModel):
    """One dependency wheel stored in instance CAS alongside a staged provider wheel."""

    name: str
    version: str
    filename: str
    sha256: str

    _distribution_digest = field_validator("sha256")(_sha256)

    @field_validator("filename")
    @classmethod
    def _filename(cls, value: str) -> str:
        cleaned = ProviderDistributionPin._filename(value)
        if not cleaned.endswith(".whl"):
            raise ValueError("CAS dependency wheel filename must end with '.whl'")
        return cleaned


CAS_PYTHON_ENVIRONMENT_PIN_KEY = "cas-python-v1"
CAS_WHEEL_ENVIRONMENT_PIN_KEY = "cas-wheel-v1"


def cas_wheel_effective_extras(
    dist: ProviderCasWheelPin,
    *,
    required_extras: tuple[str, ...] = (),
) -> tuple[str, ...]:
    """Canonical sorted union of authored wheel extras and implementation-required extras."""

    return tuple(
        sorted(
            set(dist.extras) | set(required_extras),
            key=lambda item: item.encode("utf-8"),
        )
    )


def cas_wheel_environment_pin_key(
    extras: tuple[str, ...] = (),
    *,
    sha256: str | None = None,
    dist: ProviderCasWheelPin | None = None,
) -> str:
    """Deterministic environment pin key for a CAS-staged wheel build.

    When ``dist`` is supplied, commits to the full accepted wheel dependency closure
    (wheel SHA-256, lockfile SHA-256, dependency wheels, offline flag, and effective extras)
    so builds differing in any dependency wheel or extra never share one deployment pin.
    """

    if dist is not None:
        cleaned = cas_wheel_effective_extras(dist, required_extras=extras)
        closure = cas_wheel_materialization_pin_digest(dist, extras=cleaned)
        base = f"cas-wheel-{closure.removeprefix('sha256:')[:24]}"
        if not cleaned:
            return base
        return f"{base}+" + "+".join(cleaned)
    base = (
        f"cas-wheel-{sha256.removeprefix('sha256:')[:16]}"
        if sha256 is not None
        else CAS_WHEEL_ENVIRONMENT_PIN_KEY
    )
    cleaned = tuple(sorted(set(extras), key=lambda item: item.encode("utf-8")))
    if not cleaned:
        return base
    return f"{base}+" + "+".join(cleaned)


def cas_wheel_materialization_pin_digest(
    dist: ProviderCasWheelPin,
    *,
    extras: tuple[str, ...] = (),
) -> str:
    """Deterministic commitment digest for a CAS-staged wheel before activation materialization."""

    effective_extras = cas_wheel_effective_extras(dist, required_extras=extras)
    dep_wheels = sorted(
        (item.model_dump(mode="json") for item in dist.dependency_wheels),
        key=lambda item: (
            str(item["name"]),
            str(item["version"]),
            str(item["filename"]),
            str(item["sha256"]),
        ),
    )
    return typed_digest(
        Sha256Value,
        "cruxible-cas-wheel-pin-v1",
        {
            "sha256": dist.sha256,
            "lock_sha256": dist.lock_sha256,
            "dependency_wheels": dep_wheels,
            "offline": dist.offline,
            "extras": list(effective_extras),
        },
    ).tagged


class ProviderCasWheelPin(_StrictProviderModel):
    """Inert wheel stored in instance CAS, materialized atomically only at ADMIN activation."""

    materialization_source: Literal["cas_wheel"] = "cas_wheel"
    name: str
    version: str
    filename: str
    sha256: str
    lock_sha256: str | None = Field(default=None, exclude_if=lambda value: value is None)
    dependency_wheels: tuple[ProviderCasWheelDependencyPin, ...] = Field(
        default=(), exclude_if=lambda value: not value
    )
    offline: bool = Field(default=False, exclude_if=lambda value: not value)
    extras: tuple[str, ...] = Field(default=(), exclude_if=lambda value: not value)
    source_sha256: str | None = Field(default=None, exclude_if=lambda value: value is None)

    _distribution_digest = field_validator("sha256")(_sha256)

    @field_validator("lock_sha256", "source_sha256")
    @classmethod
    def _opt_sha256(cls, value: str | None) -> str | None:
        return None if value is None else _sha256(value)

    @field_validator("filename")
    @classmethod
    def _filename(cls, value: str) -> str:
        cleaned = ProviderDistributionPin._filename(value)
        if not cleaned.endswith(".whl"):
            raise ValueError("CAS wheel provider filename must end with '.whl'")
        return cleaned


class ProviderImageProvenance(_StrictProviderModel):
    provider_artifact_digest: str
    materialization_digest: str
    base_image_digest: str
    builder_identity: str

    _digests = field_validator(
        "provider_artifact_digest",
        "materialization_digest",
        "base_image_digest",
    )(_sha256)


class ProviderContainerBackendPin(_StrictProviderModel):
    image_reference: str
    image_digest: str
    provenance: ProviderImageProvenance

    _image_digest = field_validator("image_digest")(_sha256)


class ProviderLocalEnvBackendPin(_StrictProviderModel):
    lock_sha256: str
    materialization_digests: dict[str, str]

    _lock_digest = field_validator("lock_sha256")(_sha256)

    @field_validator("materialization_digests")
    @classmethod
    def _materializations(cls, value: dict[str, str]) -> dict[str, str]:
        if not value:
            raise ValueError("Provider local environment pin must cover an environment")
        for pin_key, digest in value.items():
            parts = pin_key.split("+")
            extras = tuple(parts[1:])
            if not all(re.fullmatch(r"[a-z0-9][a-z0-9._-]*", part) for part in parts):
                raise ValueError("Provider environment pin key has invalid grammar")
            if extras != tuple(sorted(set(extras), key=lambda item: item.encode("utf-8"))):
                raise ValueError("Provider environment pin key extras must be sorted and unique")
            _sha256(digest, label=f"materialization digest for {pin_key!r}")
        return value


class _ProviderRuntimeArtifactBase(_StrictProviderModel):
    provider_id: str
    status: Literal["proposed", "accepted"] = "proposed"
    manifest: ProviderRuntimeManifest
    manifest_digest: str
    distribution: (
        ProviderDistributionPin
        | ProviderLocalDistributionPin
        | ProviderCasSourcePin
        | ProviderCasWheelPin
    )
    local_env: ProviderLocalEnvBackendPin | None = None
    container: ProviderContainerBackendPin | None = None

    _manifest_digest = field_validator("manifest_digest")(_sha256)

    @field_validator("distribution", mode="before")
    @classmethod
    def _explicit_local_distribution(cls, value: object) -> object:
        if isinstance(value, Mapping) and "materialization_source" not in value:
            # Missing discriminators are legacy registry payloads. Local source
            # custody is never selected merely because a registry URL is absent.
            return {**value, "materialization_source": "registry"}
        return value


class ProviderRuntimeArtifactPayload(_ProviderRuntimeArtifactBase):
    """Advertised manifest with pins only for prepared execution backends."""

    schema_version: Literal[2] = 2


def provider_runtime_artifact_digest(payload: _ProviderRuntimeArtifactBase) -> str:
    document = payload.model_dump(mode="json")
    document.pop("status", None)
    container = document.get("container")
    if isinstance(container, dict):
        provenance = container.get("provenance")
        if isinstance(provenance, dict):
            provenance.pop("provider_artifact_digest", None)
    return _external_domain_digest(
        "cruxible.provider.artifact.v2"
        if isinstance(payload, ProviderRuntimeArtifactPayload)
        else "cruxible.provider.artifact.v1",
        document,
    )


def provider_implementation_digest(*, entrypoint: str, distribution_sha256: str) -> str:
    """One entrypoint of one exact distribution: the runtime's implementation identity.

    One entrypoint may serve several operations; they share this identity.
    """

    _sha256(distribution_sha256, label="distribution digest")
    return _external_domain_digest(
        PROVIDER_IMPLEMENTATION_DOMAIN,
        {"entrypoint": entrypoint, "distribution_sha256": distribution_sha256},
    )


class ProviderLocalMaterializationReference(_StrictProviderModel):
    tag: Literal["playbill-provider-local-materialization-reference-v1"] = (
        "playbill-provider-local-materialization-reference-v1"
    )
    kind: Literal["local_env"] = "local_env"
    environment_pin_key: str
    materialization_digest: str

    _materialization_digest = field_validator("materialization_digest")(_sha256)


class ProviderContainerMaterializationReference(_StrictProviderModel):
    tag: Literal["playbill-provider-container-materialization-reference-v1"] = (
        "playbill-provider-container-materialization-reference-v1"
    )
    kind: Literal["container"] = "container"
    image_reference: str
    image_digest: str
    materialization_digest: str

    _digests = field_validator("image_digest", "materialization_digest")(_sha256)

    @model_validator(mode="after")
    def _container_identity(self) -> ProviderContainerMaterializationReference:
        if self.materialization_digest != self.image_digest:
            raise ValueError("Provider container materialization is its exact image digest")
        return self


ProviderMaterializationReference: TypeAlias = Annotated[
    ProviderLocalMaterializationReference | ProviderContainerMaterializationReference,
    Field(discriminator="kind"),
]


def _backend_key(value: str) -> int:
    return {"local_env": 0, "container": 1}[value]


def _materialization_key(
    reference: ProviderMaterializationReference,
) -> tuple[int, bytes, bytes]:
    name = (
        reference.environment_pin_key
        if isinstance(reference, ProviderLocalMaterializationReference)
        else reference.image_reference
    )
    return (
        _backend_key(reference.kind),
        name.encode("utf-8"),
        reference.materialization_digest.encode("ascii"),
    )


class ProviderImplementationRecord(_StrictProviderModel):
    """One accepted entrypoint: its implementation identity and prepared materializations."""

    tag: Literal["cruxible-provider-implementation-v2"] = "cruxible-provider-implementation-v2"
    entrypoint: str
    implementation_digest: str
    backend_kinds: tuple[Literal["local_env", "container"], ...]
    materialization_references: tuple[ProviderMaterializationReference, ...]

    _digests = field_validator("implementation_digest")(_sha256)

    @field_validator("backend_kinds")
    @classmethod
    def _backend_kinds(
        cls,
        value: tuple[Literal["local_env", "container"], ...],
    ) -> tuple[Literal["local_env", "container"], ...]:
        if value != tuple(sorted(set(value), key=_backend_key)) or not value:
            raise ValueError("Provider backend kinds must be canonically sorted and unique")
        return value

    @field_validator("materialization_references")
    @classmethod
    def _references(
        cls,
        value: tuple[ProviderMaterializationReference, ...],
    ) -> tuple[ProviderMaterializationReference, ...]:
        if value != tuple(sorted(value, key=_materialization_key)):
            raise ValueError("Provider materialization references must be canonically sorted")
        keys = tuple((item.kind, _materialization_key(item)[1]) for item in value)
        if len(keys) != len(set(keys)):
            raise ValueError("Provider materialization references must be unique")
        return value


def _eligible_local_pin_keys(
    local_env: ProviderLocalEnvBackendPin,
    *,
    extras: tuple[str, ...],
    allow_superset: bool = False,
) -> tuple[str, ...]:
    expected = tuple(sorted(extras, key=lambda item: item.encode("utf-8")))
    return tuple(
        sorted(
            (
                pin_key
                for pin_key in local_env.materialization_digests
                if (
                    set(expected) <= set(pin_key.split("+")[1:])
                    if allow_superset
                    else tuple(
                        sorted(pin_key.split("+")[1:], key=lambda item: item.encode("utf-8"))
                    )
                    == expected
                )
            ),
            key=lambda item: item.encode("utf-8"),
        )
    )


def provider_expected_implementation_records(
    payload: _ProviderRuntimeArtifactBase,
) -> tuple[ProviderImplementationRecord, ...]:
    records: list[ProviderImplementationRecord] = []
    for manifest in payload.manifest.implementations:
        implementation_digest = provider_implementation_digest(
            entrypoint=manifest.entrypoint,
            distribution_sha256=payload.distribution.sha256,
        )
        references: list[ProviderMaterializationReference] = []
        available_only = isinstance(payload, ProviderRuntimeArtifactPayload)
        if "local_env" in manifest.backends and isinstance(
            payload.distribution, ProviderCasSourcePin
        ):
            references.append(
                ProviderLocalMaterializationReference(
                    environment_pin_key=CAS_PYTHON_ENVIRONMENT_PIN_KEY,
                    materialization_digest=payload.distribution.sha256,
                )
            )
        elif (
            "local_env" in manifest.backends
            and isinstance(payload.distribution, ProviderCasWheelPin)
            and payload.local_env is None
        ):
            eff_extras = cas_wheel_effective_extras(
                payload.distribution,
                required_extras=manifest.requires_extras,
            )
            references.append(
                ProviderLocalMaterializationReference(
                    environment_pin_key=cas_wheel_environment_pin_key(
                        eff_extras,
                        dist=payload.distribution,
                    ),
                    materialization_digest=cas_wheel_materialization_pin_digest(
                        payload.distribution,
                        extras=eff_extras,
                    ),
                )
            )
        elif "local_env" in manifest.backends and (
            payload.local_env is not None or not available_only
        ):
            if payload.local_env is None:
                raise ValueError("backend_pin_missing: local_env")
            pin_keys = _eligible_local_pin_keys(
                payload.local_env, extras=manifest.requires_extras, allow_superset=available_only
            )
            if not pin_keys and not available_only:
                raise ValueError("materialization_reference_missing: local_env")
            references.extend(
                ProviderLocalMaterializationReference(
                    environment_pin_key=pin_key,
                    materialization_digest=payload.local_env.materialization_digests[pin_key],
                )
                for pin_key in pin_keys
            )
        if "container" in manifest.backends and (
            payload.container is not None or not available_only
        ):
            if payload.container is None:
                raise ValueError("backend_pin_missing: container")
            references.append(
                ProviderContainerMaterializationReference(
                    image_reference=payload.container.image_reference,
                    image_digest=payload.container.image_digest,
                    materialization_digest=payload.container.image_digest,
                )
            )
        if available_only and not references:
            continue
        records.append(
            ProviderImplementationRecord(
                entrypoint=manifest.entrypoint,
                implementation_digest=implementation_digest,
                backend_kinds=tuple(
                    sorted(
                        {ref.kind for ref in references} if available_only else manifest.backends,
                        key=_backend_key,
                    )
                ),
                materialization_references=tuple(sorted(references, key=_materialization_key)),
            )
        )
    return tuple(
        sorted(
            records,
            key=lambda item: (
                item.entrypoint.encode("utf-8"),
                item.implementation_digest.encode("ascii"),
            ),
        )
    )


def normalized_distribution_name(name: str) -> str:
    """A distribution name as PEP 503 compares it: one name however it is spelled."""

    return _DISTRIBUTION_SEPARATORS_RE.sub("-", name).lower()


def provider_build_key_of(
    *,
    provider_id: str,
    distribution_name: str,
    distribution_version: str,
    distribution_sha256: str,
    lock_sha256: str | None,
    image_digest: str | None = None,
) -> ArtifactDigest:
    """The key one build of ``provider_id`` is named by.

    It covers what the build runs -- the exact wheel and the lock (or image) it
    was built with -- and nothing a host decides: the environment a host
    materializes the lock into is left out, so one wheel and lock name the same
    build on every host, as a kit names it from its manifest.
    """

    return typed_digest(
        ArtifactDigest,
        "cruxible-provider-build-key-v1",
        {
            "provider_id": provider_id,
            "distribution": {
                "name": normalized_distribution_name(distribution_name),
                "version": distribution_version,
                "sha256": distribution_sha256,
            },
            "lock_sha256": lock_sha256,
            "image_digest": image_digest,
        },
    )


def provider_cas_build_key(runtime: _ProviderRuntimeArtifactBase) -> ArtifactDigest:
    """v8-specific build key for CAS-staged Python or wheel runtime artifacts.

    Unlike historical v1-v7 builds (whose key covers only distribution + lock/image
    under ``cruxible-provider-build-key-v1``), v8 CAS builds cover runtime-defining
    Python binding metadata (so distinct functions or bindings in the same source
    file never collide under ``cruxible.provider.build_immutable``) and wheel
    dependency/extras/offline selections.
    """

    dist = runtime.distribution
    image_digest = None if runtime.container is None else runtime.container.image_digest
    if isinstance(dist, ProviderCasSourcePin):
        return typed_digest(
            ArtifactDigest,
            "cruxible-provider-v8-build-key-v1",
            {
                "provider_id": runtime.provider_id,
                "materialization_source": "cas_python",
                "distribution": {
                    "name": normalized_distribution_name(dist.name),
                    "version": dist.version,
                    "filename": dist.filename,
                    "sha256": dist.sha256,
                },
                "binding": dist.binding.model_dump(mode="json"),
                "manifest_digest": runtime.manifest_digest,
                "image_digest": image_digest,
            },
        )
    if isinstance(dist, ProviderCasWheelPin):
        effective_lock = (
            runtime.local_env.lock_sha256 if runtime.local_env is not None else dist.lock_sha256
        )
        dep_wheels = sorted(
            (
                {
                    "name": normalized_distribution_name(dep.name),
                    "version": dep.version,
                    "filename": dep.filename,
                    "sha256": dep.sha256,
                }
                for dep in dist.dependency_wheels
            ),
            key=lambda item: (
                item["name"],
                item["version"],
                item["filename"],
                item["sha256"],
            ),
        )
        extras = sorted(set(dist.extras), key=lambda item: item.encode("utf-8"))
        return typed_digest(
            ArtifactDigest,
            "cruxible-provider-v8-build-key-v1",
            {
                "provider_id": runtime.provider_id,
                "materialization_source": "cas_wheel",
                "distribution": {
                    "name": normalized_distribution_name(dist.name),
                    "version": dist.version,
                    "filename": dist.filename,
                    "sha256": dist.sha256,
                },
                "lock_sha256": effective_lock,
                "dependency_wheels": dep_wheels,
                "offline": dist.offline,
                "extras": extras,
                "source_sha256": dist.source_sha256,
                "manifest_digest": runtime.manifest_digest,
                "image_digest": image_digest,
            },
        )
    raise TypeError(f"provider_cas_build_key requires a CAS distribution pin, got {type(dist)!r}")


def provider_build_key(runtime: _ProviderRuntimeArtifactBase) -> ArtifactDigest:
    """The build key of one runtime artifact.

    Preserves the frozen ``cruxible-provider-build-key-v1`` identity for all
    historical v1-v7 distributions and uses the v8-specific CAS build key for
    ``ProviderCasSourcePin`` and ``ProviderCasWheelPin``.
    """

    if isinstance(runtime.distribution, ProviderCasSourcePin | ProviderCasWheelPin):
        return provider_cas_build_key(runtime)
    return provider_build_key_of(
        provider_id=runtime.provider_id,
        distribution_name=runtime.distribution.name,
        distribution_version=runtime.distribution.version,
        distribution_sha256=runtime.distribution.sha256,
        lock_sha256=None if runtime.local_env is None else runtime.local_env.lock_sha256,
        image_digest=None if runtime.container is None else runtime.container.image_digest,
    )


class _ProviderBase(_StrictProviderModel):
    """Shared identity, signing-key, and lifecycle fields for every Provider format."""

    identity: ArtifactIdentity
    control_domain: str
    upstream_provenance: tuple[ArtifactIdentity, ...] = ()
    signing_keys: tuple[ProviderSigningKey, ...]
    lifecycle: ArtifactLifecycle = ArtifactLifecycle()

    @field_validator("control_domain")
    @classmethod
    def _control_domain(cls, value: str) -> str:
        if not _PROVIDER_NAME_RE.fullmatch(value):
            raise ValueError("Provider control_domain must be a canonical identifier")
        return value

    @field_validator("upstream_provenance")
    @classmethod
    def _upstream(cls, value: tuple[ArtifactIdentity, ...]) -> tuple[ArtifactIdentity, ...]:
        keys = tuple(item.qualified for item in value)
        if keys != tuple(sorted(set(keys), key=lambda item: item.encode("utf-8"))):
            raise ValueError("Provider upstream provenance must be sorted and unique")
        return value

    @field_validator("signing_keys")
    @classmethod
    def _keys(cls, value: tuple[ProviderSigningKey, ...]) -> tuple[ProviderSigningKey, ...]:
        ids = tuple(item.key_id for item in value)
        if ids != tuple(sorted(set(ids), key=lambda item: item.encode("utf-8"))):
            raise ValueError("Provider signing keys must be sorted and unique")
        public_keys = tuple(item.public_key for item in value)
        if len(public_keys) != len(set(public_keys)):
            raise ValueError("Provider public keys must be unique")
        return value

    @property
    def provider_name(self) -> str:
        """The provider this artifact is a build of: its identity without a build key."""

        return self.identity.name.partition("/")[0]

    @property
    def build_key(self) -> str | None:
        """The 64-hex build key a build is named by; None for a single-path Provider."""

        return self.identity.name.partition("/")[2] or None

    def require_key(self, key_id: str, *, at: datetime) -> ProviderSigningKey:
        for key in self.signing_keys:
            if key.key_id == key_id and key.active_at(at):
                return key
        raise ProviderFormatError("Provider signing key is absent, expired, or revoked")


class _RuntimeProviderBase(_ProviderBase):
    """Shared implementation and operation declarations for runtime-backed Providers."""

    implementations: tuple[ProviderImplementationRecord, ...]
    #: What this build serves: typed operations (registration schema 3), sorted
    #: by name. Each names a manifest entrypoint and the capability names it
    #: serves; a Line binds a Procedure slot to one of them. Every Contract an
    #: operation names is pinned to the digest of the copy in ``declares``.
    operations: tuple[DeclaredOperation, ...] = Field(
        default=(), exclude_if=lambda value: not value
    )
    #: The shapes the operations accept and return, carried by the build: never
    #: installed as instance Contracts or CaptureKinds. Present exactly when the
    #: build declares operations.
    declares: ProviderDeclares | None = Field(default=None, exclude_if=lambda value: value is None)

    _operations = field_validator("operations")(validate_operations)

    @field_validator("implementations")
    @classmethod
    def _implementation_order(
        cls,
        value: tuple[ProviderImplementationRecord, ...],
    ) -> tuple[ProviderImplementationRecord, ...]:
        expected = tuple(
            sorted(
                value,
                key=lambda item: (
                    item.entrypoint.encode("utf-8"),
                    item.implementation_digest.encode("ascii"),
                ),
            )
        )
        if value != expected or len({item.implementation_digest for item in value}) != len(value):
            raise ValueError("Provider implementations must be canonically sorted and unique")
        return value

    def _validate_runtime_correspondence(self, payload: _ProviderRuntimeArtifactBase) -> None:
        if not self.signing_keys and not isinstance(
            payload.distribution,
            ProviderLocalDistributionPin | ProviderCasSourcePin | ProviderCasWheelPin,
        ):
            raise ValueError("keyless Provider v2 is restricted to local or CAS materialization")
        if (
            payload.provider_id != self.provider_name
            or payload.manifest.provider_id != self.provider_name
        ):
            raise ValueError(
                "manifest_divergence: Provider identity does not match runtime payload"
            )
        if payload.manifest_digest != provider_manifest_digest(payload.manifest):
            raise ValueError("manifest_divergence: manifest digest does not reproduce")
        if (
            payload.distribution.name != payload.manifest.distribution.name
            or payload.distribution.version != payload.manifest.distribution.version
        ):
            raise ValueError("manifest_divergence: distribution identity does not reproduce")
        expected = provider_expected_implementation_records(payload)
        if self.implementations != expected:
            raise ValueError("implementation_digest_mismatch: implementation table diverges")
        if bool(self.operations) != (self.declares is not None):
            raise ValueError(
                "declares_mismatch: a Provider carries declares exactly when it declares operations"
            )
        entrypoints = {item.entrypoint for item in payload.manifest.implementations}
        for operation in self.operations:
            if operation.entrypoint not in entrypoints:
                raise ValueError(
                    f"operation_entrypoint_unknown: {operation.name} names "
                    f"{operation.entrypoint!r}, which the manifest does not export"
                )
        if payload.container is not None:
            external_digest = provider_runtime_artifact_digest(payload)
            provenance = payload.container.provenance
            if provenance.provider_artifact_digest != external_digest:
                raise ValueError("manifest_divergence: external Provider artifact digest diverges")
            if provenance.materialization_digest != payload.container.image_digest:
                raise ValueError("materialization_reference_missing: container provenance")


__all__ = [
    "CAS_PYTHON_ENVIRONMENT_PIN_KEY",
    "CAS_WHEEL_ENVIRONMENT_PIN_KEY",
    "PROVIDER_IMPLEMENTATION_DOMAIN",
    "PipelineCasBindingMeta",
    "PipelineCasStepBindingMeta",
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
    "ProviderLocalDistributionPin",
    "ProviderLocalEnvBackendPin",
    "ProviderLocalMaterializationReference",
    "ProviderMaterializationReference",
    "ProviderRuntimeArtifactPayload",
    "ProviderRuntimeManifest",
    "ProviderSigningKey",
    "_BUILD_KEY_RE",
    "_PROVIDER_NAME_RE",
    "_ProviderBase",
    "_ProviderRuntimeArtifactBase",
    "_RuntimeProviderBase",
    "_StrictProviderModel",
    "_validate_capture_contract_digests",
    "_validate_pins",
    "_validate_provider_identity",
    "normalized_distribution_name",
    "provider_build_key",
    "provider_build_key_of",
    "provider_cas_build_key",
    "provider_expected_implementation_records",
    "provider_implementation_digest",
    "provider_manifest_digest",
    "provider_runtime_artifact_digest",
]
