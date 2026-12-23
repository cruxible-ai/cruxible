"""Governed source registrations (`sources/<source_id>.json`): workspace, remote, snapshot.

A SourceRegistration is the ledger's portable, path-free authority for every
evidence source outside accepted state:

- ``workspace``: portable ``{root, path}`` locator (``root="default"`` or named
  alias plus normalized repo-relative POSIX path), ``observation="live"``.
- ``remote``: explicit non-file URI and optional provider name,
  ``observation="live"`` (observed by installed local or hosted Providers/Lines).
- ``snapshot``: detached point-in-time artifact stored in universal CAS
  (``body_digest``, ``byte_length``, optional sanitized basename ``label``),
  ``observation="static"`` (drifts only when explicitly replaced in the ledger).

Raw host filesystem paths (``/Users/...``, ``/tmp/...``) and credentials are
refused at validation time.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime
from pathlib import PurePath, PurePosixPath
from typing import Annotated, ClassVar, Final, Literal, TypeAlias
from urllib.parse import parse_qsl, unquote, urlsplit

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from cruxible_client.contracts.artifacts import (
    ArtifactIdentity,
    ArtifactLifecycle,
    ArtifactPin,
)
from cruxible_client.contracts.canonical import (
    ArtifactDigest,
    CasDigest,
    pretty_canonical_bytes,
    typed_digest,
)
from cruxible_client.contracts.captures import CanonicalDuration
from cruxible_client.contracts.diagnostics import CompilerDiagnostic
from cruxible_client.contracts.errors import (
    FormatError,
    path_addressable_refusal,
    path_addressable_value_error,
)
from cruxible_client.contracts.governance import PermissionTier
from cruxible_client.contracts.procedures.windows import TriggerEventReference
from cruxible_client.contracts.semantic import SemanticAddress
from cruxible_client.contracts.temporal import ensure_utc, parse_iso_duration_microseconds

SOURCE_ARTIFACT_FORMAT: Final = "cruxible-source-v1"
SOURCE_DIGEST_DOMAIN: Final = "cruxible-source-artifact-v1"
WORKSPACE_ROOT_DEFAULT: Final = "default"
#: Default size ceiling for detached universal-CAS snapshots (16 MiB).
SNAPSHOT_SOURCE_MAX_BYTES: Final = 16 * 1024 * 1024
#: Hard structural ceiling matching MAX_UPLOAD_MAX_BYTES (1 GiB).
SNAPSHOT_SOURCE_HARD_MAX_BYTES: Final = 1024 * 1024 * 1024

SOURCE_ID_PATTERN: Final = r"^[a-z][a-z0-9_.-]{0,255}$"
SOURCE_ID_RE: Final = re.compile(SOURCE_ID_PATTERN)
_SOURCE_ID_RE = SOURCE_ID_RE
_ROOT_NAME_RE = re.compile(r"^[a-z][a-z0-9_.-]{0,127}$")
_MEDIA_TYPE_RE = re.compile(r"^[a-z][a-z0-9!#$&^_.+-]{0,126}/[a-z0-9][a-z0-9!#$&^_.+-]{0,126}$")
_RELATIVE_COMPONENT_RE = re.compile(r"^[^/\\\x00]+$")
SOURCE_PATH_RE = re.compile(r"^sources/[a-z][a-z0-9_.-]{0,255}\.json$")
_FORBIDDEN_WORKSPACE_DIRS: Final = frozenset({".git", ".cruxible"})
_WINDOWS_DRIVE_RE: Final = re.compile(r"^[A-Za-z]:")
_AZURE_SAS_PAIR_KEYS: Final = frozenset({"se", "sp", "sr", "ss", "st"})
_SECRET_QUERY_KEYS: Final = frozenset(
    {
        "access_key",
        "access_token",
        "api_key",
        "api_secret",
        "apikey",
        "auth",
        "auth_token",
        "authorization",
        "awsaccesskeyid",
        "bearer",
        "client_secret",
        "connection_string",
        "cookie",
        "credential",
        "credentials",
        "googleaccessid",
        "id_token",
        "jwt",
        "key",
        "oauth_signature",
        "oauth_token",
        "pass",
        "passwd",
        "password",
        "private_key",
        "private_token",
        "pwd",
        "refresh_token",
        "sas",
        "secret",
        "secret_key",
        "session",
        "session_id",
        "sessionid",
        "sig",
        "signature",
        "token",
        "token_secret",
        "x_amz_credential",
        "x_amz_security_token",
        "x_amz_signature",
        "x_api_key",
        "x_goog_credential",
        "x_goog_signature",
    }
)

SourceClass: TypeAlias = Literal["workspace", "remote", "snapshot"]
SourceObservationMode: TypeAlias = Literal["live", "static"]


class SourceFormatError(FormatError):
    """A SourceRegistration artifact or its successor transition is invalid."""


class _StrictSourceRegistrationModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, json_schema_mode_override="validation")


def _nfc(value: str, *, label: str) -> str:
    if unicodedata.normalize("NFC", value) != value:
        raise ValueError(f"{label} must already be NFC-normalized")
    return value


def _secret_param_name(name: str) -> bool:
    lowered = name.casefold().replace("-", "_")
    return lowered in _SECRET_QUERY_KEYS or any(
        lowered.endswith(f"_{key}") for key in _SECRET_QUERY_KEYS
    )


def validate_workspace_relative_path(value: str) -> str:
    """Validate one portable repo-relative POSIX path with no control/protected components."""

    _nfc(value, label="workspace path")
    parts = value.split("/")
    if (
        not value
        or len(value) > 4096
        or value.startswith("/")
        or value.endswith("/")
        or "\\" in value
        or _WINDOWS_DRIVE_RE.match(value) is not None
        or any(part in {"", ".", ".."} for part in parts)
        or not all(_RELATIVE_COMPONENT_RE.fullmatch(part) for part in parts)
        or any(part != part.strip() for part in parts)
        or any(ord(ch) < 32 or ord(ch) == 127 or ch == "\ufeff" for ch in value)
    ):
        raise ValueError("workspace path must be a normalized repo-relative POSIX path")
    for part in parts:
        if part.casefold() in _FORBIDDEN_WORKSPACE_DIRS:
            raise ValueError(f"workspace path may not target protected directory {part!r}")
    return value


def _check_credential_params(raw: str, *, location: str) -> None:
    if not raw:
        return
    params = parse_qsl(raw, keep_blank_values=True)
    seen_keys: set[str] = set()
    for name, _val in params:
        lowered = name.casefold().replace("-", "_")
        seen_keys.add(lowered)
        if _secret_param_name(name):
            raise ValueError(f"remote URI must not carry credential {location} ({name!r})")
    if "sv" in seen_keys and (seen_keys & _AZURE_SAS_PAIR_KEYS):
        raise ValueError(f"remote URI must not carry signed SAS {location}")


def validate_remote_uri(value: str) -> str:
    """Validate an explicit non-file remote URI with no embedded credentials."""

    _nfc(value, label="remote URI")
    if not value or len(value) > 2048 or any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise ValueError("remote URI must be nonempty printable NFC text (at most 2048 chars)")
    try:
        parts = urlsplit(value)
    except ValueError as exc:
        raise ValueError("remote URI does not parse") from exc
    scheme = parts.scheme.lower()
    if not scheme or scheme == "file":
        raise ValueError("remote URI must use an explicit non-file scheme")
    if scheme in {"http", "https"} and not parts.hostname:
        raise ValueError("HTTP(S) remote URI requires a host authority")
    if "@" in parts.netloc or parts.username is not None or parts.password is not None:
        raise ValueError("remote URI must not contain embedded credentials")
    _check_credential_params(parts.query, location="query parameters")
    if parts.fragment:
        decoded_fragment = unquote(parts.fragment)
        frag_lower = decoded_fragment.casefold()
        if "bearer " in frag_lower or "basic " in frag_lower or "ghp_" in frag_lower:
            raise ValueError("remote URI fragment must not carry credentials")
        if "=" in parts.fragment or "=" in decoded_fragment:
            _check_credential_params(parts.fragment.lstrip("?&"), location="fragment parameters")
            if decoded_fragment != parts.fragment:
                _check_credential_params(
                    decoded_fragment.lstrip("?&"), location="fragment parameters"
                )
    return value


def validate_snapshot_label(value: str) -> str:
    """Validate a plain, path-free snapshot display label (e.g. a filename basename)."""

    _nfc(value, label="snapshot label")
    stripped = value.strip()
    if (
        not stripped
        or stripped != value
        or len(value) > 256
        or "/" in value
        or "\\" in value
        or ".." in value
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in value)
    ):
        raise ValueError(
            "snapshot label must be a path-free printable filename/label (no '/', '\\\\', '..')"
        )
    return value


def sanitize_snapshot_label(filename: str) -> str | None:
    """Extract a safe, path-free basename label from a local path or filename."""

    base = PurePath(filename).name
    if not base:
        base = PurePosixPath(filename.replace("\\", "/")).name
    normalized = unicodedata.normalize("NFC", base).strip()
    cleaned = "".join(ch for ch in normalized if ord(ch) >= 32 and ord(ch) != 127)
    cleaned = cleaned.replace("/", "_").replace("\\", "_")
    while ".." in cleaned:
        cleaned = cleaned.replace("..", ".")
    cleaned = cleaned.strip()
    if not cleaned:
        return None
    return cleaned[:256]


def default_workspace_source_id(relative_path: str, *, root: str = WORKSPACE_ROOT_DEFAULT) -> str:
    """Deterministic `source_id` for a workspace file under `(root, relative_path)`.

    For ``root="default"``, matches ``default_catalog_name`` byte for byte so
    existing workspace IDs remain stable across migration. Named roots include
    the root alias and a hash of ``f"{root}:{relative_path}"`` so two roots
    never collide.
    """

    rel = validate_workspace_relative_path(relative_path)
    if not _ROOT_NAME_RE.fullmatch(root):
        raise ValueError("workspace root name must be a canonical lowercase identifier")
    flat = re.sub(r"[^a-z0-9_.-]+", "-", rel.lower()).strip("-.")
    if root == WORKSPACE_ROOT_DEFAULT:
        if len(flat) <= 120 and flat.replace("-", "/") == rel:
            return "doc-" + flat
        digest = hashlib.sha256(rel.encode("utf-8")).hexdigest()[:12]
        return f"doc-{flat[:110]}-{digest}"
    digest = hashlib.sha256(f"{root}:{rel}".encode("utf-8")).hexdigest()[:12]
    prefix = f"doc-{root}-"
    budget = max(8, 115 - len(prefix))
    stem = flat[:budget].rstrip("-.")
    return f"{prefix}{stem}-{digest}" if stem else f"{prefix}{digest}"


def default_snapshot_source_id(filename: str, *, body_digest: str) -> str:
    """Deterministic, path-free `source_id` for an unnamed inline snapshot.

    Uses only the sanitized filename basename (never host directory paths) plus
    the first 12 hex characters of the snapshot's content sha256 so identical
    files collapse idempotently and distinct contents never collide.
    """

    CasDigest.from_tagged(body_digest)
    short_hash = body_digest.removeprefix("sha256:")[:12]
    label = sanitize_snapshot_label(filename) or ""
    raw_stem = PurePosixPath(label).stem if label else ""
    candidate = raw_stem or label
    stem = re.sub(r"[^a-z0-9_-]+", "-", candidate.lower()).strip("-_")
    if stem:
        return f"snap-{stem[:96]}-{short_hash}"
    return f"snap-{short_hash}"


class WorkspaceSourceSpec(_StrictSourceRegistrationModel):
    """Portable workspace locator: a named root alias plus repo-relative POSIX path."""

    source_class: Literal["workspace"] = "workspace"
    root: str = WORKSPACE_ROOT_DEFAULT
    path: str

    @field_validator("root")
    @classmethod
    def _root(cls, value: str) -> str:
        _nfc(value, label="workspace root")
        if not _ROOT_NAME_RE.fullmatch(value):
            raise ValueError("workspace root must be a canonical lowercase identifier")
        return value

    @field_validator("path")
    @classmethod
    def _path(cls, value: str) -> str:
        return validate_workspace_relative_path(value)


class RemoteSourceSpec(_StrictSourceRegistrationModel):
    """Remote provider/connector URI observed by local or hosted Providers/Lines."""

    source_class: Literal["remote"] = "remote"
    uri: str
    provider: str | None = Field(default=None, exclude_if=lambda value: value is None)

    @field_validator("uri")
    @classmethod
    def _uri(cls, value: str) -> str:
        return validate_remote_uri(value)

    @field_validator("provider")
    @classmethod
    def _provider(cls, value: str | None) -> str | None:
        if value is None:
            return None
        _nfc(value, label="remote provider")
        if not _SOURCE_ID_RE.fullmatch(value):
            raise ValueError("remote provider must be a canonical lowercase identifier")
        return value


class SnapshotSourceSpec(_StrictSourceRegistrationModel):
    """Detached point-in-time artifact stored in universal CAS."""

    source_class: Literal["snapshot"] = "snapshot"
    body_digest: str
    byte_length: int = Field(ge=1, le=SNAPSHOT_SOURCE_HARD_MAX_BYTES)
    label: str | None = Field(default=None, exclude_if=lambda value: value is None)

    @field_validator("body_digest")
    @classmethod
    def _body_digest(cls, value: str) -> str:
        CasDigest.from_tagged(value)
        return value

    @field_validator("label")
    @classmethod
    def _label(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return validate_snapshot_label(value)


SourceSpec: TypeAlias = Annotated[
    WorkspaceSourceSpec | RemoteSourceSpec | SnapshotSourceSpec,
    Field(discriminator="source_class"),
]


class SourceRegistration(_StrictSourceRegistrationModel):
    """One governed evidence source in the ledger (`sources/<source_id>.json`)."""

    artifact_format: Literal["cruxible-source-v1"] = SOURCE_ARTIFACT_FORMAT
    identity: ArtifactIdentity
    observation: SourceObservationMode
    spec: SourceSpec
    media_type: str | None = Field(default=None, exclude_if=lambda value: value is None)
    document_id: str | None = Field(default=None, exclude_if=lambda value: value is None)
    pins: ClassVar[tuple[ArtifactPin, ...]] = ()
    lifecycle: ArtifactLifecycle = ArtifactLifecycle()

    @field_validator("media_type")
    @classmethod
    def _media_type(cls, value: str | None) -> str | None:
        if value is None:
            return None
        _nfc(value, label="source media_type")
        if not _MEDIA_TYPE_RE.fullmatch(value):
            raise ValueError("source media_type must be a canonical lowercase type/subtype")
        return value

    @field_validator("document_id")
    @classmethod
    def _document_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        _nfc(value, label="source document_id")
        if not _SOURCE_ID_RE.fullmatch(value):
            raise ValueError("source document_id must be a canonical lowercase identifier")
        return value

    @model_validator(mode="after")
    def _shape(self) -> SourceRegistration:
        if self.identity.kind != "Source" or not _SOURCE_ID_RE.fullmatch(self.identity.name):
            raise path_addressable_value_error(
                code="cruxible.source.identity_invalid",
                kind="Source",
                value=self.identity.qualified,
                pattern=_SOURCE_ID_RE.pattern,
                detail="must be kind Source" if self.identity.kind != "Source" else None,
            )
        expected_observation: SourceObservationMode = (
            "static" if self.spec.source_class == "snapshot" else "live"
        )
        if self.observation != expected_observation:
            raise ValueError(
                f"{self.spec.source_class} source must declare observation={expected_observation!r}"
            )
        if self.document_id is not None and self.spec.source_class != "workspace":
            raise ValueError("only workspace sources may point to a compiled document_id")
        return self

    @property
    def source_id(self) -> str:
        return self.identity.name

    @property
    def source_class(self) -> SourceClass:
        return self.spec.source_class


def source_path(name: str) -> str:
    if not _SOURCE_ID_RE.fullmatch(name):
        raise path_addressable_refusal(
            SourceFormatError,
            code="cruxible.source.identity_invalid",
            kind="Source",
            value=name,
            pattern=_SOURCE_ID_RE.pattern,
        )
    return f"sources/{name}.json"


def render_source(source: SourceRegistration) -> bytes:
    return pretty_canonical_bytes(source.model_dump(mode="json"))


def source_digest(source: SourceRegistration) -> ArtifactDigest:
    return typed_digest(ArtifactDigest, SOURCE_DIGEST_DOMAIN, source.model_dump(mode="json"))


def parse_source(content: bytes, *, path: str | None = None) -> SourceRegistration:
    try:
        decoded = json.loads(content.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SourceFormatError(f"Source artifact is not valid UTF-8 JSON: {exc}") from exc
    try:
        parsed = SourceRegistration.model_validate(decoded)
    except ValidationError as exc:
        raise SourceFormatError(f"Source artifact failed validation: {exc}") from exc
    if content != render_source(parsed):
        raise SourceFormatError("Source artifact bytes are not canonical")
    if path is not None and path != source_path(parsed.source_id):
        raise SourceFormatError("Source artifact path does not match its identity")
    return parsed


@dataclass(frozen=True)
class AcceptedSource:
    path: str
    source: SourceRegistration
    artifact_digest: str


@dataclass(frozen=True)
class SourceLawResult:
    verdict: Literal["accepted", "refused"]
    diagnostics: tuple[CompilerDiagnostic, ...] = ()
    artifact_digest: str | None = None
    required_tier: PermissionTier | None = None


def _refusal(code: str, message: str, *, path: str) -> SourceLawResult:
    return SourceLawResult(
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


def evaluate_source_law(
    source: SourceRegistration,
    *,
    path: str,
    predecessor: AcceptedSource | None,
    snapshot_body_present: bool | None = None,
    snapshot_actual_byte_length: int | None = None,
    snapshot_max_bytes: int | None = None,
) -> SourceLawResult:
    """Judge one SourceRegistration against its predecessor and CAS presence.

    O(1): inspects only this source, its optional predecessor, and (for live
    snapshot sources) a single CAS presence + size check on ``body_digest``.
    """

    if path != source_path(source.source_id):
        return _refusal(
            "cruxible.source.path_mismatch",
            "Source identity/path disagreement.",
            path=path,
        )
    if predecessor is None:
        if source.lifecycle.predecessor_digest is not None:
            return _refusal(
                "cruxible.source.invalid_genesis",
                "A new Source cannot name a predecessor.",
                path=path,
            )
        if source.lifecycle.state == "retired":
            return _refusal(
                "cruxible.source.invalid_genesis",
                "A new Source cannot be created already retired.",
                path=path,
            )
    else:
        if source.identity != predecessor.source.identity:
            return _refusal(
                "cruxible.source.stable_identity_changed",
                "A Source successor must retain its stable identity.",
                path=path,
            )
        if source.lifecycle.predecessor_digest != predecessor.artifact_digest:
            return _refusal(
                "cruxible.source.predecessor_mismatch",
                "A Source successor does not pin its exact predecessor.",
                path=path,
            )
        if source.lifecycle.state == "live" and predecessor.source.lifecycle.state == "retired":
            return _refusal(
                "cruxible.source.revival_refused",
                "A retired Source cannot be revived; register a new source_id instead.",
                path=path,
            )
        if source.source_class != predecessor.source.source_class:
            return _refusal(
                "cruxible.source.class_changed",
                f"A Source successor cannot change source_class from "
                f"{predecessor.source.source_class!r} to {source.source_class!r}.",
                path=path,
            )
    if source.lifecycle.state == "live" and isinstance(source.spec, SnapshotSourceSpec):
        if snapshot_max_bytes is not None and source.spec.byte_length > snapshot_max_bytes:
            return _refusal(
                "cruxible.source.snapshot_too_large",
                f"Snapshot {source.source_id!r} is {source.spec.byte_length} bytes, "
                f"exceeding the {snapshot_max_bytes}-byte limit.",
                path=path,
            )
        if snapshot_body_present is False:
            return _refusal(
                "cruxible.source.snapshot_body_missing",
                f"Snapshot {source.source_id!r} names body {source.spec.body_digest}, "
                "which is not present in CAS; upload the snapshot bytes first.",
                path=path,
            )
        if (
            snapshot_actual_byte_length is not None
            and snapshot_actual_byte_length != source.spec.byte_length
        ):
            return _refusal(
                "cruxible.source.snapshot_length_mismatch",
                f"Snapshot {source.source_id!r} declares {source.spec.byte_length} bytes, "
                f"but CAS body {source.spec.body_digest} has "
                f"{snapshot_actual_byte_length} bytes.",
                path=path,
            )
    return SourceLawResult(
        verdict="accepted",
        artifact_digest=source_digest(source).tagged,
        required_tier="governed_write",
    )


class SourceListItem(_StrictSourceRegistrationModel):
    """One governed SourceRegistration returned by `GET /{instance_id}/sources`."""

    source: SourceRegistration
    artifact_digest: str


class SourceListResponse(_StrictSourceRegistrationModel):
    """Keyset-paged governed sources at one accepted coordinate."""

    tag: Literal["cruxible-source-list-v1"] = "cruxible-source-list-v1"
    git_oid: str
    items: tuple[SourceListItem, ...] = ()
    next_cursor: str | None = Field(default=None, exclude_if=lambda value: value is None)
    unregistered_cited_ids: tuple[str, ...] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    citation_source_digests: dict[str, str] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class SourceCaptureAdmissionRequest(_StrictSourceRegistrationModel):
    """Admit one verified external observation under a governed SourceRegistration."""

    capture_contract: str
    logical_source: str | None = None
    content_base64: str | None = None
    observed_at: datetime | None = Field(
        default=None,
        description="Reads ASSERTION TIME. Observation timestamp for the admitted Capture.",
    )
    uri: str | None = None
    workspace: str | None = None
    max_age: CanonicalDuration | None = Field(
        default=None,
        description="Reads VALIDITY WINDOW. Maximum permitted observation age.",
    )

    @field_validator("observed_at")
    @classmethod
    def _observed_at(cls, value: datetime | None) -> datetime | None:
        if value is not None:
            if value.tzinfo is None or value.utcoffset() is None:
                raise ValueError("observed_at requires a timezone-aware timestamp")
            return ensure_utc(value)
        return value

    @field_validator("max_age", mode="before")
    @classmethod
    def _max_age(cls, value: object) -> object:
        if isinstance(value, str):
            return CanonicalDuration(microseconds=parse_iso_duration_microseconds(value))
        return value


class SourceCaptureAdmissionResult(_StrictSourceRegistrationModel):
    """Result of admitting a governed SourceRegistration observation as a durable Capture."""

    tag: Literal["cruxible-source-capture-admission-v1"] = "cruxible-source-capture-admission-v1"
    source_id: str
    source_class: SourceClass
    source_digest: str
    capture_digest: str
    capture_contract: str
    capture_contract_digest: str
    logical_source: str
    byte_length: int
    observed_at: datetime = Field(
        description="Reads ASSERTION TIME. Verified observation timestamp of the Capture."
    )
    event: TriggerEventReference


__all__ = [
    "SNAPSHOT_SOURCE_HARD_MAX_BYTES",
    "SNAPSHOT_SOURCE_MAX_BYTES",
    "SOURCE_ARTIFACT_FORMAT",
    "SOURCE_DIGEST_DOMAIN",
    "SOURCE_ID_PATTERN",
    "SOURCE_ID_RE",
    "SOURCE_PATH_RE",
    "WORKSPACE_ROOT_DEFAULT",
    "AcceptedSource",
    "RemoteSourceSpec",
    "SnapshotSourceSpec",
    "SourceCaptureAdmissionRequest",
    "SourceCaptureAdmissionResult",
    "SourceClass",
    "SourceFormatError",
    "SourceLawResult",
    "SourceListItem",
    "SourceListResponse",
    "SourceObservationMode",
    "SourceRegistration",
    "SourceSpec",
    "WorkspaceSourceSpec",
    "default_snapshot_source_id",
    "default_workspace_source_id",
    "evaluate_source_law",
    "parse_source",
    "render_source",
    "sanitize_snapshot_label",
    "source_digest",
    "source_path",
    "validate_remote_uri",
    "validate_snapshot_label",
    "validate_workspace_relative_path",
]
