"""Declarative single-target and multi-target pipelines over Cruxible automation.

``cx.pipeline(...)`` synthesizes and pins the governed Contracts, derived
CaptureContract, pure Capability, optional refusal detail Contract, optional
additive ClaimType evidence rules, and Procedure graph from typed ``Subject``
targets and typed inputs (``cx.file_input(...)``, ``cx.source_input(...)``,
``cx.state_input(...)``), staged atomically through ``with cx.tx(...) as tx:
tx.stage(pipe, ...)``.
"""

from __future__ import annotations

import ast
import hashlib
import inspect
import json
import re
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from enum import Enum
from pathlib import Path
from typing import (
    TYPE_CHECKING,
    Any,
    Literal,
    Protocol,
    TypeAlias,
    cast,
)

from pydantic import TypeAdapter, ValidationError

from cruxible_client.authoring.pipeline_staging import (
    CallableSourceSnapshot,
    DeriveSpec,
    EmitSpec,
    LineGrantPreview,
    ResolvedPipelineCode,
    build_line_grant_preview,
    build_provider_code_input,
    current_tx_pending_definitions,
    normalize_expires_shorthand,
    resolve_pipeline_code,
    sha256_bytes,
    snapshot_callable_source,
    validate_model_vs_effective_schema_drift,
    verify_callable_source_for_test,
)
from cruxible_client.authoring.procedures import Sequence as ProcedureSequence
from cruxible_client.authoring.procedures import item
from cruxible_client.contracts._file_model_schema import (
    FILE_INPUT_VALIDATION_REFUSAL_CODE,
    compile_file_input_model_schema,
    validate_file_input_payload,
)
from cruxible_client.contracts.artifacts import ArtifactIdentity, ArtifactLifecycle
from cruxible_client.contracts.authoring.inputs import (
    CapabilityInput,
    CaptureContractInput,
    ClaimTypeInput,
    ClaimTypeSuccessionInput,
    ContractFieldInput,
    ContractInput,
    LineInput,
    ProcedureInput,
    ProcedureMandateInput,
    QueryDefinitionInput,
    SubjectKindInput,
    TriggerInput,
)
from cruxible_client.contracts.authoring.models import (
    AuthoringTriggerSchedule,
    MandateScopeAuthoring,
)
from cruxible_client.contracts.canonical import canonical_bytes
from cruxible_client.contracts.capabilities import Capability
from cruxible_client.contracts.capture_contract_inputs import (
    CaptureContractInputRecord,
    lower_capture_contract_input,
)
from cruxible_client.contracts.captures import (
    CaptureContractAny,
    CaptureFormatError,
    capture_retention_policy,
)
from cruxible_client.contracts.claim_evidence import (
    PIPELINE_HOLD_FIELDS,
    PIPELINE_HOLD_LIMIT,
    PIPELINE_HOLDS,
)
from cruxible_client.contracts.claim_types import (
    ClaimType,
    EvidenceRequirement,
    claim_type_digest,
)
from cruxible_client.contracts.policies import (
    CaptureContractAdmission,
    ClaimEvidenceAdmissionRule,
)
from cruxible_client.contracts.procedures.authored import (
    ClaimsSubjectSpec,
    ClaimsTargetGroupSpec,
    ClaimTemplateSpec,
    ProcedureLimits,
)
from cruxible_client.contracts.procedures.line_specs import LineFindings
from cruxible_client.contracts.projection import AcceptedCoordinate
from cruxible_client.contracts.query.authored import AuthoredQueryDefinition, QuerySpecInput
from cruxible_client.contracts.query.definitions import (
    QueryDefinition,
    QueryDefinitionSpec,
    QueryEvaluationPolicy,
    query_definition_digest,
)
from cruxible_client.contracts.query.grammar import (
    QueryBudgets,
    QueryClaimValueRef,
    QueryEntry,
    QueryOrdering,
    QueryParameterDeclaration,
    QueryParameterRef,
    QueryProjection,
    QueryProjectionField,
    QuerySubjectFieldRef,
)
from cruxible_client.contracts.shapes import (
    MAX_LIST_ITEMS,
    Contract,
    ContractRef,
    FieldInvalid,
    FieldType,
    ListType,
    SubjectType,
    check_value,
    parse_contract_ref,
    parse_field_spelling,
    parse_type,
    render_type,
)
from cruxible_client.contracts.sources import (
    WORKSPACE_ROOT_DEFAULT,
    RemoteSourceSpec,
    SnapshotSourceSpec,
    SourceRegistration,
    WorkspaceSourceSpec,
)
from cruxible_client.contracts.subjects import subject_path
from cruxible_client.contracts.workspace_file import (
    MAX_WORKSPACE_GLOB_FILES,
    WORKSPACE_FILE_OPERATION,
    WORKSPACE_FILES_OPERATION,
    WorkspaceFilesRequest,
    WorkspaceReadShapeRefused,
    workspace_read_shape,
)

if TYPE_CHECKING:  # pragma: no cover - typing only
    from cruxible_client.authoring.pipeline_types import (
        PipelineTypeDriftReport,
        PipelineTypesResult,
    )
    from cruxible_client.authoring.schema import Subject
    from cruxible_client.authoring.sdk import Cruxible
    from cruxible_client.authoring.sdk_types import ClaimRole
    from cruxible_client.contracts.orient import OrientSubjectKind
    from cruxible_client.contracts.provider_installation import ProviderInstallResult
    from cruxible_client.contracts.write import WriteDefinitionInput


class _HasProviderInstall(Protocol):
    @property
    def install(self) -> ProviderInstallResult: ...


def _coerce_provider_ref(provider: object) -> str | None:
    """Resolve ``provider=`` from a build string, PublishResult, or ProviderInstallResult."""
    if provider is None:
        return None
    if isinstance(provider, str):
        return provider
    from cruxible_client.contracts.provider_installation import ProviderInstallResult

    install: object = provider
    if not isinstance(provider, ProviderInstallResult) and hasattr(provider, "install"):
        install = getattr(provider, "install")
    if isinstance(install, ProviderInstallResult):
        if not install.build:
            raise PipelineError(
                "provider= received a PublishResult/ProviderInstallResult with no installed "
                f"build (status={install.status!r}); install the provider first or pass a "
                "'dist[/build]' string."
            )
        return install.build
    raise TypeError(
        "provider= expects a 'dist[/build]' string, a PublishResult, or a "
        f"ProviderInstallResult, got {type(provider).__name__}"
    )


ClaimRoleName: TypeAlias = Literal["normative", "observation", "derivation"]
PipelineMandateMode: TypeAlias = Literal["settle", "propose", "none"]
_VALID_MANDATE_MODES: frozenset[str] = frozenset({"settle", "propose", "none"})


_PIPELINE_NAME_RE = re.compile(r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)*$")
_IDENTIFIER_RE = re.compile(r"^[a-z][a-z0-9_]*$")
_REFUSAL_CODE_RE = re.compile(r"^[a-z][a-z0-9_.-]{0,127}$")
_CAPTURE_CONTRACT_ADAPTER: TypeAdapter[Any] = TypeAdapter(CaptureContractAny)
_QUERY_DEFINITION_ADAPTER: TypeAdapter[QuerySpecInput | QueryDefinitionSpec | QueryDefinition] = (
    TypeAdapter(AuthoredQueryDefinition)
)


def _query_row_contract(envelope: Mapping[str, Any]) -> ContractRef | None:
    """Return the pinned row ContractRef from a compact or compiled query envelope."""

    parsed = _QUERY_DEFINITION_ADAPTER.validate_python(envelope)
    if isinstance(parsed, QuerySpecInput):
        return None if parsed.row is None else parse_contract_ref(parsed.row)
    return parsed.row_contract


DEFAULT_DERIVED_DECODING_LIMITS: dict[str, int] = {
    "decoded_bytes": 1_048_576,
    "depth": 16,
    "records": 4096,
}


class PipelineError(ValueError):
    """Invalid declarative pipeline specification, collision, or stale preview."""


class PipelineStalePreviewError(PipelineError):
    """The accepted head advanced since ``Pipeline`` was constructed."""

    def __init__(
        self,
        pipeline: str,
        *,
        previewed: AcceptedCoordinate,
        current: AcceptedCoordinate,
    ) -> None:
        self.pipeline = pipeline
        self.previewed = previewed
        self.current = current
        super().__init__(
            f"pipeline {pipeline!r}: accepted head moved since pipeline construction "
            f"(built at {previewed.git_oid[:12]}, current head is {current.git_oid[:12]}); "
            "rebuild the pipeline at the current head before staging it in cx.tx(...)"
        )


def _check_pipeline_name(name: str) -> str:
    if not _PIPELINE_NAME_RE.fullmatch(name):
        raise PipelineError(
            f"pipeline name {name!r} must be a lowercase dotted identifier (e.g. 'sec.triage')"
        )
    if name.startswith("workspace.") or name == "workspace":
        raise PipelineError(f"pipeline name {name!r} is under the reserved 'workspace.' namespace")
    return name


def _check_field_identifier(name: str, *, label: str) -> str:
    if not _IDENTIFIER_RE.fullmatch(name):
        raise PipelineError(
            f"{label} {name!r} must be a lowercase identifier matching ^[a-z][a-z0-9_]*$"
        )
    return name


def _default_record_set_name(subject_kind: str) -> str:
    leaf = subject_kind.rsplit(".", 1)[-1]
    return leaf if _IDENTIFIER_RE.fullmatch(leaf) else "records"


@dataclass(frozen=True)
class FilePipelineInput:
    """One workspace file acquired via ``workspace.file@1`` under a CaptureContract."""

    name: str
    capture_contract: str
    logical_source: str
    path_param: str = "path"
    path: str | None = None
    workspace: str | None = None
    description: str | None = None

    optional: bool = False
    glob: str | None = None
    max_files: int = 100
    model: Any = field(default=None, repr=False, compare=False)
    file_input_schema: dict[str, Any] | None = field(default=None, repr=False, compare=False)
    _name_inferred: bool = field(default=False, repr=False, compare=False)
    _cc_inferred: bool = field(default=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        _check_field_identifier(self.name, label="file_input name")
        if self.glob is not None:
            if self.optional or self.path is not None:
                raise PipelineError(
                    "a files_input glob cannot also name an optional or single path"
                )
            WorkspaceFilesRequest(
                glob=self.glob,
                max_files=self.max_files,
                logical_source=self.logical_source,
                workspace=self.workspace,
            )
        if self.path is None:
            _check_field_identifier(self.path_param, label="file_input path_param")
        if not self.capture_contract or not self.capture_contract.strip():
            raise PipelineError("file_input requires a non-empty capture_contract name")
        if not self.logical_source or not self.logical_source.strip():
            raise PipelineError("file_input requires a non-empty logical_source")
        if self.model is not None and self.file_input_schema is None:
            try:
                compiled = compile_file_input_model_schema(
                    self.model, label=f"file_input {self.name!r}"
                )
            except ValueError as exc:
                raise PipelineError(str(exc)) from exc
            object.__setattr__(self, "file_input_schema", compiled)


@dataclass(frozen=True)
class SourcePipelineInput:
    """One governed Capture input, passed directly or backed by a registered Source."""

    name: str
    capture_contract: str
    source_id: str | None = None
    param: str | None = None
    logical_source: str | None = None
    workspace: str | None = None
    max_age: str | None = None
    on_stale: Literal["refuse", "omit"] | None = None
    on_unavailable: Literal["refuse", "omit"] | None = None
    on_oversized: Literal["refuse", "omit"] | None = None
    origins: tuple[str, ...] | None = None
    description: str | None = None

    def __post_init__(self) -> None:
        _check_field_identifier(self.name, label="source_input name")
        if self.param is not None:
            _check_field_identifier(self.param, label="source_input param")
        if not self.capture_contract or not self.capture_contract.strip():
            raise PipelineError("source_input requires a non-empty capture_contract name")
        if self.max_age is not None:
            from cruxible_client.contracts.temporal import parse_iso_duration_microseconds

            try:
                parse_iso_duration_microseconds(self.max_age)
            except ValueError as exc:
                raise PipelineError(f"source_input {self.name!r}: invalid max_age: {exc}") from exc
        if self.origins is not None and not self.origins:
            raise PipelineError(f"source_input {self.name!r}: origins must not be empty")


def _is_canonical_subject_id(value: str) -> bool:
    try:
        subject_path("a", value)
    except ValueError:
        return False
    return True


def _is_canonical_subject_kind(value: str) -> bool:
    try:
        subject_path(value, "a")
    except ValueError:
        return False
    return True


def _check_state_input_subject(
    value: str,
    *,
    name: str,
    subject_kind: str | None = None,
) -> None:
    if _is_canonical_subject_id(value):
        return
    stripped = value.removeprefix("Subject:")
    if "/" in stripped:
        prefix, bare = stripped.rsplit("/", 1)
        suggested = (
            bare
            if _is_canonical_subject_id(bare)
            else (bare.lower() if _is_canonical_subject_id(bare.lower()) else None)
        )
        if suggested is not None:
            kind_hint = (
                f" with subject_kind={prefix!r}"
                if subject_kind is None and _is_canonical_subject_kind(prefix)
                else ""
            )
            raise PipelineError(
                f"state_input {name!r}: subject {value!r} is not a canonical subject id; "
                f"pass the bare subject id {suggested!r}{kind_hint} instead of {value!r}"
            )
    lowered = value.lower()
    if lowered != value and _is_canonical_subject_id(lowered):
        raise PipelineError(
            f"state_input {name!r}: subject {value!r} is not a canonical subject id; "
            f"pass the lowercase bare subject id {lowered!r} instead of {value!r}"
        )
    raise PipelineError(
        f"state_input {name!r}: subject {value!r} is not a canonical subject id "
        "(must start with a lowercase ASCII letter a-z and contain only a-z, 0-9, "
        "'_', '.', or '-', max 256 chars, without a '<kind>/' prefix)"
    )


@dataclass(frozen=True)
class StatePipelineInput:
    """One accepted-state read step fed into the pipeline reducer."""

    name: str
    query: str | None = None
    claim_type: str | None = None
    model: type[Any] | None = None
    fields: tuple[str, ...] | None = None
    subject: str | None = None
    subject_kind: str | None = None
    subject_param: str | None = None
    params: tuple[tuple[str, str], ...] = ()
    all: int | None = None
    description: str | None = None
    _name_inferred: bool = field(default=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        _check_field_identifier(self.name, label="state_input name")
        modes = int(bool(self.query)) + int(bool(self.claim_type)) + int(self.model is not None)
        if modes != 1:
            raise PipelineError(
                f"state_input {self.name!r}: pass exactly one of query=, claim_type=, or model="
            )
        if self.model is not None:
            if not _is_subject_type(self.model):
                raise PipelineError(
                    f"state_input {self.name!r}: model= must be a Subject subclass, "
                    f"got {self.model!r}"
                )
            model_kind = self.model.subject_kind()
            if self.subject_kind is not None and self.subject_kind != model_kind:
                raise PipelineError(
                    f"state_input {self.name!r}: subject_kind={self.subject_kind!r} conflicts "
                    f"with {self.model.__name__}.subject_kind() ({model_kind!r})"
                )
            if self.fields is not None:
                model_fields = self.model.subject_fields()
                for fname in self.fields:
                    if fname not in model_fields:
                        avail = ", ".join(sorted(model_fields)) or "none"
                        raise PipelineError(
                            f"state_input {self.name!r}: {self.model.__name__} has no field "
                            f"{fname!r} (available: {avail})"
                        )
        if self.subject is not None:
            _check_state_input_subject(self.subject, name=self.name, subject_kind=self.subject_kind)
        if self.subject is not None and self.subject_param is not None:
            raise PipelineError(
                f"state_input {self.name!r}: do not combine subject= with subject_param="
            )
        if (self.claim_type is not None or self.model is not None) and (
            self.subject_param is not None
        ):
            _check_field_identifier(self.subject_param, label="state_input subject_param")
        if self.all is not None and self.all < 1:
            raise PipelineError(f"state_input {self.name!r}: all= must be a positive integer")


PipelineInput: TypeAlias = FilePipelineInput | SourcePipelineInput | StatePipelineInput


@dataclass(frozen=True)
class PipelineKeyPartSpec:
    """One SubjectKind key part read from each emitted record."""

    name: str
    predicate: str
    value_type: str
    source_field: str


@dataclass(frozen=True)
class PipelineFieldSpec:
    """One emitted ClaimType field mapped from each emitted record."""

    row_field: str
    predicate: str
    value_type: str
    role: ClaimRoleName
    evidence_requirement: EvidenceRequirement
    cardinality: Literal["one", "many"]
    replaces: tuple[ClaimRoleName, ...] | None = None
    optional: bool = False


def _row_field_spelling(spec: PipelineFieldSpec) -> str:
    """Render the row-Contract field spelling, preserving optionality ('?')."""
    base = (
        f"list<{spec.value_type}>{{max_items: {MAX_LIST_ITEMS}}}"
        if spec.cardinality == "many" and not spec.value_type.startswith("list<")
        else spec.value_type
    )
    if spec.optional and not base.rstrip().endswith("?"):
        return f"{base}?"
    return base


@dataclass(frozen=True)
class PipelineTarget:
    """Typed target anchored on an accepted ``World`` ``SubjectKind`` (via ``w.<kind>.emit``)."""

    subject_kind: str
    create: Literal["never", "if_absent"]
    key_parts: tuple[PipelineKeyPartSpec, ...]
    fields: tuple[PipelineFieldSpec, ...]
    coordinate: AcceptedCoordinate
    instance_id: str
    records_name: str | None = None
    from_step: str | None = None
    _source_model: Any = field(default=None, compare=False, repr=False)
    _emit_options: dict[str, Any] | None = field(default=None, compare=False, repr=False)

    @property
    def predicates(self) -> tuple[str, ...]:
        return tuple(item.predicate for item in self.fields)


@dataclass(frozen=True)
class PipelineRefusalSpec:
    """One declared domain refusal code supported by the pipeline's pure reducer."""

    code: str
    description: str | None = None
    absorbable: bool = False

    def __post_init__(self) -> None:
        if not _REFUSAL_CODE_RE.fullmatch(self.code):
            raise PipelineError(
                f"refusal code {self.code!r} must be a lowercase canonical identifier"
            )


PipelineTestStatus: TypeAlias = Literal["would_write", "no_changes", "held", "refused"]


@dataclass(frozen=True)
class PipelineTestRefusal:
    """One declared domain or file-model refusal surfaced during local ``pipe.test(...)``.

    Next: inspect ``code``, ``message``, ``affected_identities``, and ``repair``, then
    adjust inputs or reducer logic and re-run ``pipe.test(...)``.
    """

    code: str
    message: str
    affected_identities: tuple[str, ...] = ()
    repair: str | None = None
    cause: str = "declared_domain_refusal"
    retryable: bool = False

    def to_dict(self) -> dict[str, Any]:
        """Serialize this refusal to a plain JSON-compatible dictionary.

        Next: inspect ``code`` and ``repair`` or include in diagnostic output.
        """
        return {
            "code": self.code,
            "message": self.message,
            "affected_identities": list(self.affected_identities),
            "repair": self.repair,
            "cause": self.cause,
            "retryable": self.retryable,
        }


@dataclass(frozen=True)
class PipelineTestResult:
    """Explicit non-settling simulation outcome returned by ``pipe.test(...)``.

    Local testing NEVER writes to the ledger or settles Claims: ``settled`` is always
    ``False`` and ``status`` is one of ``"would_write"``, ``"no_changes"``, ``"held"``,
    or ``"refused"`` (never ``"settled"``). Also supports tuple unpacking
    ``rows, result = pipe.test(...)``.

    Next: inspect ``result.status``, ``result.writes``, ``result.holds``, ``result.refusal``,
    and ``result.step_outputs``; when ready, stage with ``tx.stage(pipe, ...)``.
    """

    status: PipelineTestStatus
    rows: dict[str, list[dict[str, Any]]] | None
    writes: dict[str, list[dict[str, Any]]]
    holds: tuple[dict[str, Any], ...] = ()
    refusal: PipelineTestRefusal | None = None
    step_outputs: dict[str, Any] = field(default_factory=dict)
    settled: Literal[False] = False
    isolated: bool = False
    from_run: str | None = None
    recorded: dict[str, Any] | None = None
    simulated: dict[str, Any] | None = None
    matched: bool | None = None

    @property
    def cause(self) -> str:
        """Short simulation cause tag matching this outcome.

        Next: branch on ``result.status`` or inspect ``result.refusal`` when refused.
        """
        if self.refusal is not None:
            return self.refusal.cause
        if self.status == "held":
            return "attention_required"
        if self.status == "no_changes":
            return "no_changes"
        return "simulated"

    @property
    def code(self) -> str | None:
        """Refusal code when ``status == 'refused'``, else ``None``.

        Next: inspect ``result.message`` and ``result.repair`` for remediation details.
        """
        return None if self.refusal is None else self.refusal.code

    @property
    def message(self) -> str | None:
        """Refusal message when ``status == 'refused'``, else ``None``.

        Next: inspect ``result.repair`` for remediation guidance.
        """
        return None if self.refusal is None else self.refusal.message

    @property
    def affected_identities(self) -> tuple[str, ...]:
        """Affected identities reported by a refusal, else an empty tuple.

        Next: inspect ``result.refusal`` for full refusal metadata.
        """
        return () if self.refusal is None else self.refusal.affected_identities

    @property
    def repair(self) -> str | None:
        """Repair hint reported by a refusal, else ``None``.

        Next: apply the suggested repair and re-run ``pipe.test(...)``.
        """
        return None if self.refusal is None else self.refusal.repair

    @property
    def retryable(self) -> bool:
        """Whether a refusal is retryable (always ``False`` for deterministic simulations).

        Next: inspect ``result.refusal`` or update fixtures before re-running.
        """
        return False if self.refusal is None else self.refusal.retryable

    def __iter__(self) -> Iterator[Any]:
        yield self.rows
        yield self

    def to_dict(self) -> dict[str, Any]:
        """Serialize this simulation result to a plain JSON-compatible dictionary.

        Next: print or compare ``result.to_dict()`` in CLI output or tests.
        """
        out: dict[str, Any] = {
            "status": self.status,
            "settled": self.settled,
            "isolated": self.isolated,
            "writes": self.writes,
            "holds": list(self.holds),
            "refusal": None if self.refusal is None else self.refusal.to_dict(),
            "step_outputs": self.step_outputs,
        }
        if self.from_run is not None:
            out["from_run"] = self.from_run
            out["recorded"] = self.recorded
            out["simulated"] = self.simulated
            out["matched"] = self.matched
        return out


class _LocalCaptureView:
    """Reducer-facing CaptureView adapter for local ``pipe.test(...)`` parity.

    Matches ``cruxible_provider_runtime.CaptureView`` (``.raw_bytes``, ``.content``,
    ``.text``, ``.decode()``, ``.json()``, ``.coordinate``, ``.path``, ``.source_identity``,
    ``.bytes_digest``, ``.byte_length``, ``.observed_at``) while optionally delegating
    container indexing when built from an in-memory dict/list test fixture.
    """

    def __init__(
        self,
        *,
        raw_bytes: bytes,
        relative_path: str | None = None,
        coordinate: Mapping[str, Any] | None = None,
        source_identity: str = "local.test",
        observed_at: datetime | None = None,
        passthrough: Any = None,
    ) -> None:
        self._raw_bytes = raw_bytes
        self._bytes_digest = sha256_bytes(raw_bytes)
        if coordinate is not None:
            self._coordinate: dict[str, Any] = dict(coordinate)
        elif relative_path is not None:
            self._coordinate = {"relative_path": relative_path}
        else:
            self._coordinate = {}
        self._source_identity = source_identity
        self._observed_at = observed_at or datetime.now(UTC)
        self._passthrough = passthrough

    @property
    def raw_bytes(self) -> bytes:
        return self._raw_bytes

    @property
    def content(self) -> bytes:
        return self._raw_bytes

    @property
    def byte_length(self) -> int:
        return len(self._raw_bytes)

    @property
    def bytes_digest(self) -> str:
        return self._bytes_digest

    @property
    def text(self) -> str:
        return self._raw_bytes.decode("utf-8")

    def decode(self, encoding: str = "utf-8") -> str:
        return self._raw_bytes.decode(encoding)

    def json(self) -> Any:
        return json.loads(self._raw_bytes.decode("utf-8"))

    @property
    def coordinate(self) -> dict[str, Any]:
        return dict(self._coordinate)

    @property
    def path(self) -> str | None:
        for key in ("relative_path", "path"):
            val = self._coordinate.get(key)
            if isinstance(val, str) and val:
                return val
        return None

    @property
    def source_identity(self) -> str:
        return self._source_identity

    @property
    def observed_at(self) -> datetime:
        return self._observed_at

    def _container(self) -> Any:
        if self._passthrough is not None:
            return self._passthrough
        return self.json()

    def __getitem__(self, key: Any) -> Any:
        return self._container()[key]

    def __contains__(self, item_val: Any) -> bool:
        return item_val in self._container()

    def __len__(self) -> int:
        return len(self._container())

    def __iter__(self) -> Iterator[Any]:
        return iter(self._container())

    def get(self, key: Any, default: Any = None) -> Any:
        c = self._container()
        if isinstance(c, Mapping):
            return c.get(key, default)
        raise TypeError("get() is only supported for JSON object fixtures")

    def keys(self) -> Any:
        return self._container().keys()

    def values(self) -> Any:
        return self._container().values()

    def items(self) -> Any:
        return self._container().items()

    def __repr__(self) -> str:
        return f"LocalCaptureView(path={self.path!r}, bytes={len(self._raw_bytes)})"


def _resolve_capture_ref_fixture(
    value: Any,
    *,
    eff_cx: Cruxible | None,
    isolated: bool,
    label: str,
) -> Any:
    """Resolve a ``CaptureRef`` override via ``cx.capture(...)`` in non-isolated mode."""
    from cruxible_client.authoring.sdk_types import CaptureRef

    if not isinstance(value, CaptureRef):
        return value
    if isolated or eff_cx is None:
        raise PipelineError(
            f"{label}: CaptureRef {value.handle} requires daemon access to read retained bytes; "
            "pass a CaptureView, raw bytes, or JSON mapping when running with isolated=True."
        )
    return eff_cx.capture(value)


def _adapt_single_file_fixture(
    value: Any,
    *,
    default_path: str | None,
    source_identity: str,
    observed_at: datetime,
    label: str,
) -> _LocalCaptureView | None:
    """Adapt bytes, CaptureView, Path, {'path','body'}, or JSON mapping/list to CaptureView."""
    if value is None:
        return None
    if isinstance(value, _LocalCaptureView):
        return value
    if hasattr(value, "raw_bytes") and isinstance(
        getattr(value, "raw_bytes", None), (bytes, bytearray)
    ):
        raw = bytes(value.raw_bytes)
        coord = getattr(value, "coordinate", None)
        coord_map = dict(coord) if isinstance(coord, Mapping) else None
        path_val = getattr(value, "path", None)
        src_id = getattr(value, "source_identity", None) or source_identity
        obs = getattr(value, "observed_at", None) or observed_at
        return _LocalCaptureView(
            raw_bytes=raw,
            relative_path=path_val if isinstance(path_val, str) else default_path,
            coordinate=coord_map,
            source_identity=str(src_id),
            observed_at=obs if isinstance(obs, datetime) else observed_at,
        )
    if hasattr(value, "content") and isinstance(
        getattr(value, "content", None), (bytes, bytearray)
    ):
        raw = bytes(value.content)
        coord = getattr(value, "coordinate", None)
        coord_map = dict(coord) if isinstance(coord, Mapping) else None
        path_val = getattr(value, "path", None)
        src_id = getattr(value, "source_identity", None) or source_identity
        obs = getattr(value, "observed_at", None) or observed_at
        return _LocalCaptureView(
            raw_bytes=raw,
            relative_path=path_val if isinstance(path_val, str) else default_path,
            coordinate=coord_map,
            source_identity=str(src_id),
            observed_at=obs if isinstance(obs, datetime) else observed_at,
        )
    if hasattr(value, "text") and isinstance(getattr(value, "text", None), str):
        raw = value.text.encode("utf-8")
        coord = getattr(value, "coordinate", None)
        coord_map = dict(coord) if isinstance(coord, Mapping) else None
        path_val = getattr(value, "path", None)
        src_id = getattr(value, "source_identity", None) or source_identity
        obs = getattr(value, "observed_at", None) or observed_at
        return _LocalCaptureView(
            raw_bytes=raw,
            relative_path=path_val if isinstance(path_val, str) else default_path,
            coordinate=coord_map,
            source_identity=str(src_id),
            observed_at=obs if isinstance(obs, datetime) else observed_at,
        )
    if callable(getattr(value, "json", None)):
        return value  # type: ignore[no-any-return]
    if isinstance(value, (bytes, bytearray, memoryview)):
        return _LocalCaptureView(
            raw_bytes=bytes(value),
            relative_path=default_path,
            source_identity=source_identity,
            observed_at=observed_at,
        )
    if isinstance(value, Path):
        try:
            raw = value.read_bytes()
        except OSError as exc:
            raise PipelineError(f"{label}: could not read fixture path {value!r}: {exc}") from exc
        return _LocalCaptureView(
            raw_bytes=raw,
            relative_path=default_path or value.as_posix(),
            source_identity=source_identity,
            observed_at=observed_at,
        )
    if isinstance(value, str):
        return _LocalCaptureView(
            raw_bytes=value.encode("utf-8"),
            relative_path=default_path,
            source_identity=source_identity,
            observed_at=observed_at,
        )
    if isinstance(value, Mapping):
        if set(value.keys()) <= {
            "path",
            "body",
            "coordinate",
            "source_identity",
            "observed_at",
        } and ("body" in value and ("path" in value or "coordinate" in value)):
            rel = (
                str(value["path"])
                if "path" in value and value["path"] is not None
                else default_path
            )
            body = value["body"]
            if isinstance(body, (bytes, bytearray, memoryview)):
                raw = bytes(body)
            elif isinstance(body, str):
                raw = body.encode("utf-8")
            else:
                raw = json.dumps(body, allow_nan=False).encode("utf-8")
            coord_arg = value.get("coordinate")
            coord_map = dict(coord_arg) if isinstance(coord_arg, Mapping) else None
            return _LocalCaptureView(
                raw_bytes=raw,
                relative_path=rel,
                coordinate=coord_map,
                source_identity=str(value.get("source_identity") or source_identity),
                observed_at=observed_at,
                passthrough=dict(value),
            )
        try:
            raw = json.dumps(dict(value), allow_nan=False).encode("utf-8")
        except (TypeError, ValueError) as exc:
            raise PipelineError(
                f"{label}: fixture mapping is not JSON-serializable: {exc}"
            ) from exc
        return _LocalCaptureView(
            raw_bytes=raw,
            relative_path=default_path,
            source_identity=source_identity,
            observed_at=observed_at,
            passthrough=dict(value),
        )
    if isinstance(value, list):
        try:
            raw = json.dumps(value, allow_nan=False).encode("utf-8")
        except (TypeError, ValueError) as exc:
            raise PipelineError(f"{label}: fixture list is not JSON-serializable: {exc}") from exc
        return _LocalCaptureView(
            raw_bytes=raw,
            relative_path=default_path,
            source_identity=source_identity,
            observed_at=observed_at,
            passthrough=list(value),
        )
    raise PipelineError(
        f"{label}: unsupported file fixture type {type(value).__name__}; pass bytes, CaptureView, "
        "str, Path, or JSON mapping/list."
    )


def _hydrate_file_input_from_workspace(
    cx: Cruxible,
    inp: FilePipelineInput,
    *,
    pipeline_name: str,
    observed_at: datetime,
) -> Any:
    """Resolve an omitted ``FilePipelineInput`` from the connection workspace."""
    workspace = getattr(cx, "_workspace", None)
    if workspace is None:
        return None if inp.optional else _UNRESOLVED_INPUT
    ws_root = Path(workspace).resolve()
    if inp.glob is not None:
        matched: list[tuple[str, Path]] = []
        for candidate in ws_root.glob(inp.glob):
            try:
                resolved = candidate.resolve()
            except OSError:
                continue
            if not resolved.is_file() or not resolved.is_relative_to(ws_root):
                continue
            rel = resolved.relative_to(ws_root).as_posix()
            matched.append((rel, resolved))
        matched.sort(key=lambda pair: pair[0].encode("utf-8"))
        if len(matched) > inp.max_files:
            raise PipelineError(
                f"pipeline {pipeline_name!r}: files_input {inp.name!r} glob {inp.glob!r} matched "
                f"{len(matched)} files, exceeding max_files={inp.max_files}"
            )
        return [
            _LocalCaptureView(
                raw_bytes=path_obj.read_bytes(),
                relative_path=rel,
                source_identity=inp.logical_source,
                observed_at=observed_at,
            )
            for rel, path_obj in matched
        ]
    if inp.path is None:
        return None if inp.optional else _UNRESOLVED_INPUT
    target_path = (ws_root / inp.path).resolve()
    if not target_path.is_relative_to(ws_root):
        raise PipelineError(
            f"pipeline {pipeline_name!r}: file_input {inp.name!r} path {inp.path!r} escapes "
            "the workspace root"
        )
    if not target_path.is_file():
        if inp.optional:
            return None
        raise PipelineError(
            f"pipeline {pipeline_name!r}: file_input {inp.name!r} path {inp.path!r} does not exist "
            f"in workspace {ws_root}"
        )
    return _LocalCaptureView(
        raw_bytes=target_path.read_bytes(),
        relative_path=inp.path,
        source_identity=inp.logical_source,
        observed_at=observed_at,
    )


_UNRESOLVED_INPUT = object()


@dataclass(frozen=True)
class PipelinePlan:
    """Exact deterministic synthesis plan for one pipeline at one accepted coordinate."""

    name: str
    coordinate: AcceptedCoordinate
    procedure_name: str
    capability_name: str
    capability_version: int
    input_contract: str
    output_contract: str
    derived_capture_contract: str
    record_sets: tuple[tuple[str, str], ...]  # (record_set_name, row_contract_ref)
    refusal_contract: str | None
    refusal_codes: tuple[str, ...]
    claim_type_evidence_updates: tuple[str, ...]
    created_artifacts: tuple[str, ...]
    reused_artifacts: tuple[str, ...]
    revised_artifacts: tuple[str, ...]
    digest: str
    grant: LineGrantPreview | None = None
    resolved: Any = None
    step_capabilities: tuple[str, ...] = ()
    step_capture_contracts: tuple[str, ...] = ()
    type_drift: PipelineTypeDriftReport | None = None
    operation_kind: Literal["create", "revise"] | None = None

    @property
    def capability_ref(self) -> str:
        return f"{self.capability_name}@{self.capability_version}"


def _normalize_inputs(
    inputs: PipelineInput | Sequence[PipelineInput] | Mapping[str, PipelineInput],
) -> tuple[PipelineInput, ...]:
    if isinstance(inputs, (FilePipelineInput, SourcePipelineInput, StatePipelineInput)):
        result: tuple[PipelineInput, ...] = (inputs,)
    elif isinstance(inputs, Mapping):
        items: list[PipelineInput] = []
        for key, value in inputs.items():
            if not isinstance(value, (FilePipelineInput, SourcePipelineInput, StatePipelineInput)):
                raise PipelineError(
                    f"pipeline input {key!r} must be a file_input, source_input, or state_input"
                )
            if value.name != key:
                if getattr(value, "_name_inferred", False):
                    if isinstance(value, StatePipelineInput):
                        value = replace(value, name=key, _name_inferred=False)
                    elif isinstance(value, FilePipelineInput):
                        old_name = value.name
                        updates: dict[str, Any] = {"name": key, "_name_inferred": False}
                        if value.path_param == f"{old_name}_path":
                            updates["path_param"] = f"{key}_path"
                        if value._cc_inferred:
                            if value.capture_contract == f"{old_name}.raw":
                                updates["capture_contract"] = f"{key}.raw"
                            if value.logical_source == f"{old_name}.raw":
                                updates["logical_source"] = f"{key}.raw"
                            updates["_cc_inferred"] = False
                        value = replace(value, **updates)
                else:
                    raise PipelineError(
                        f"pipeline input mapping key {key!r} does not match input name "
                        f"{value.name!r}"
                    )
            items.append(value)
        result = tuple(items)
    else:
        result = tuple(inputs)
    if not result:
        raise PipelineError("a pipeline requires at least one input")
    seen: set[str] = set()
    for item_in in result:
        if item_in.name in seen:
            raise PipelineError(f"duplicate pipeline input name {item_in.name!r}")
        seen.add(item_in.name)
    return result


def _assign_unique_record_set_names(
    targets: Sequence[PipelineTarget],
) -> tuple[tuple[str, PipelineTarget], ...]:
    used: set[str] = set()
    entries: list[tuple[str, PipelineTarget]] = []
    for target in targets:
        rec_name = target.records_name or _default_record_set_name(target.subject_kind)
        if rec_name in used:
            base = target.subject_kind.replace(".", "_")
            rec_name = base
            idx = 2
            while rec_name in used:
                rec_name = f"{base}_{idx}"
                idx += 1
        _check_field_identifier(rec_name, label="output record set name")
        used.add(rec_name)
        entries.append((rec_name, target))
    return tuple(entries)


def _normalize_outputs(
    outputs: PipelineTarget | Sequence[PipelineTarget] | Mapping[str, PipelineTarget],
) -> tuple[tuple[str, PipelineTarget], ...]:
    if isinstance(outputs, PipelineTarget):
        rec_name = outputs.records_name or _default_record_set_name(outputs.subject_kind)
        _check_field_identifier(rec_name, label="record set name")
        return ((rec_name, outputs),)
    if isinstance(outputs, Sequence) and not isinstance(outputs, (str, bytes, bytearray)):
        if not outputs:
            raise PipelineError(
                "pipeline outputs must be a PipelineTarget or non-empty sequence/mapping"
            )
        for idx, target in enumerate(outputs):
            if not isinstance(target, PipelineTarget):
                raise PipelineError(
                    f"pipeline output[{idx}] must be a PipelineTarget from Model.emit(cx, ...)"
                )
        return _assign_unique_record_set_names(outputs)
    if not isinstance(outputs, Mapping) or not outputs:
        raise PipelineError(
            "pipeline outputs must be a PipelineTarget or non-empty sequence/mapping"
        )
    entries: list[tuple[str, PipelineTarget]] = []
    for key, target in outputs.items():
        _check_field_identifier(key, label="output record set name")
        if not isinstance(target, PipelineTarget):
            raise PipelineError(
                f"pipeline output {key!r} must be a PipelineTarget from Model.emit(cx, ...)"
            )
        entries.append((key, target))
    return tuple(entries)


def _validate_reducer_signature(
    fn: Callable[..., Any],
    *,
    name: str,
    inputs: tuple[PipelineInput, ...],
) -> inspect.Signature:
    if not callable(fn):
        raise PipelineError(f"pipeline {name!r}: fn= must be callable, got {type(fn).__name__}")
    if inspect.iscoroutinefunction(fn):
        raise PipelineError(
            f"pipeline {name!r}: reducer {getattr(fn, '__name__', repr(fn))!r} is async; "
            "pipeline reducers must be plain synchronous functions"
        )
    if inspect.isgeneratorfunction(fn):
        raise PipelineError(
            f"pipeline {name!r}: reducer {getattr(fn, '__name__', repr(fn))!r} is a generator; "
            "pipeline reducers must return their output directly"
        )
    sig = inspect.signature(fn)
    declared = {inp.name for inp in inputs}
    for param_name, param in sig.parameters.items():
        if param.kind is inspect.Parameter.POSITIONAL_ONLY:
            raise PipelineError(
                f"pipeline {name!r}: positional-only reducer parameter {param_name!r} is not "
                "supported; pipeline runners invoke reducers with keyword arguments"
            )
        if param.kind is inspect.Parameter.VAR_POSITIONAL:
            raise PipelineError(
                f"pipeline {name!r}: reducer parameter *{param_name} is not supported; "
                "use named parameters matching declared inputs"
            )
        if param.kind is inspect.Parameter.VAR_KEYWORD:
            continue
        if param.default is inspect.Parameter.empty and param_name not in declared:
            known = ", ".join(sorted(declared))
            raise PipelineError(
                f"pipeline {name!r}: reducer parameter {param_name!r} does not match any "
                f"declared input ({known})"
            )
    return sig


def _validate_and_normalize_steps(
    steps: Mapping[str, DeriveSpec],
    *,
    name: str,
    inputs: tuple[PipelineInput, ...],
) -> tuple[
    dict[str, DeriveSpec],
    tuple[str, ...],
    dict[str, tuple[tuple[str, str], ...]],
    tuple[str, ...],
]:
    """Validate a composable ``steps={name: Derive(...)}`` DAG and return topological order."""
    if not isinstance(steps, Mapping) or not steps:
        raise PipelineError(
            f"pipeline {name!r}: steps= must be a non-empty mapping of step_name -> Derive(...)"
        )
    declared_inputs = {inp.name for inp in inputs}
    normalized: dict[str, DeriveSpec] = {}
    for raw_step_name, spec in steps.items():
        if not isinstance(raw_step_name, str):
            raise PipelineError(
                f"pipeline {name!r}: step names must be strings, got {type(raw_step_name).__name__}"
            )
        step_name = _check_field_identifier(raw_step_name, label="step name")
        if step_name == "holds":
            raise PipelineError(
                f"pipeline {name!r}: step name 'holds' is reserved for per-item review."
            )
        if step_name in declared_inputs:
            raise PipelineError(
                f"pipeline {name!r}: step name {step_name!r} collides with declared input "
                f"{step_name!r}; pick distinct names for inputs and steps."
            )
        if not isinstance(spec, DeriveSpec):
            raise PipelineError(
                f"pipeline {name!r}: step {step_name!r} must be a Derive(...) specification, "
                f"got {type(spec).__name__}"
            )
        normalized[step_name] = spec

    all_upstreams = declared_inputs | set(normalized)
    wirings: dict[str, tuple[tuple[str, str], ...]] = {}
    deps: dict[str, set[str]] = {}
    for step_name, spec in normalized.items():
        sfn = spec.fn
        if not callable(sfn):
            raise PipelineError(
                f"pipeline {name!r}: step {step_name!r} fn must be callable, "
                f"got {type(sfn).__name__}"
            )
        if inspect.iscoroutinefunction(sfn):
            raise PipelineError(
                f"pipeline {name!r}: step {step_name!r} reducer "
                f"{getattr(sfn, '__name__', repr(sfn))!r} is async; "
                "pipeline reducers must be plain synchronous functions"
            )
        if inspect.isgeneratorfunction(sfn):
            raise PipelineError(
                f"pipeline {name!r}: step {step_name!r} reducer "
                f"{getattr(sfn, '__name__', repr(sfn))!r} is a generator; "
                "pipeline reducers must return their output directly"
            )
        sig = inspect.signature(sfn)
        has_var_kw = False
        for param_name, param in sig.parameters.items():
            if param.kind is inspect.Parameter.POSITIONAL_ONLY:
                raise PipelineError(
                    f"pipeline {name!r}: step {step_name!r} positional-only parameter "
                    f"{param_name!r} is not supported; pipeline runners invoke reducers "
                    "with keyword arguments"
                )
            if param.kind is inspect.Parameter.VAR_POSITIONAL:
                raise PipelineError(
                    f"pipeline {name!r}: step {step_name!r} parameter *{param_name} is not "
                    "supported; use named parameters matching declared inputs or steps"
                )
            if param.kind is inspect.Parameter.VAR_KEYWORD:
                has_var_kw = True

        step_pairs: list[tuple[str, str]] = []
        if spec.inputs is not None:
            seen_params: set[str] = set()
            for param_name, upstream_name in spec.inputs:
                _check_field_identifier(param_name, label=f"step {step_name!r} input parameter")
                if param_name in seen_params:
                    raise PipelineError(
                        f"pipeline {name!r}: step {step_name!r} binds duplicate parameter "
                        f"{param_name!r}"
                    )
                seen_params.add(param_name)
                if upstream_name == step_name:
                    raise PipelineError(
                        f"pipeline {name!r}: step {step_name!r} cannot depend on itself"
                    )
                if upstream_name not in all_upstreams:
                    known = ", ".join(sorted(all_upstreams - {step_name}))
                    raise PipelineError(
                        f"pipeline {name!r}: step {step_name!r} input {param_name!r} references "
                        f"unknown upstream {upstream_name!r} (available: {known})"
                    )
                if not has_var_kw and param_name not in sig.parameters:
                    raise PipelineError(
                        f"pipeline {name!r}: step {step_name!r} wires parameter {param_name!r}, "
                        f"which is not accepted by {getattr(sfn, '__name__', repr(sfn))!r}"
                    )
                step_pairs.append((param_name, upstream_name))
            for param_name, param in sig.parameters.items():
                if param.kind is inspect.Parameter.VAR_KEYWORD:
                    continue
                if param.default is inspect.Parameter.empty and param_name not in seen_params:
                    raise PipelineError(
                        f"pipeline {name!r}: step {step_name!r} required parameter "
                        f"{param_name!r} is not provided by Derive(inputs=...)"
                    )
        else:
            named_params = [
                (p_name, p)
                for p_name, p in sig.parameters.items()
                if p.kind is inspect.Parameter.VAR_KEYWORD
            ]
            if not named_params and has_var_kw:
                step_pairs.extend((inp.name, inp.name) for inp in inputs)
            else:
                for param_name, param in named_params:
                    if param_name == step_name:
                        raise PipelineError(
                            f"pipeline {name!r}: step {step_name!r} cannot depend on itself"
                        )
                    if param_name in all_upstreams:
                        step_pairs.append((param_name, param_name))
                    elif param.default is inspect.Parameter.empty:
                        known = ", ".join(sorted(all_upstreams - {step_name}))
                        raise PipelineError(
                            f"pipeline {name!r}: step {step_name!r} parameter {param_name!r} "
                            f"does not match any declared input or step ({known})"
                        )

        wirings[step_name] = tuple(step_pairs)
        deps[step_name] = {up for _, up in step_pairs if up in normalized}

    # Deterministic Kahn topological sort preserving declaration order for ready steps.
    decl_order = list(normalized.keys())
    in_degree = {s: len(deps[s]) for s in decl_order}
    dependents: dict[str, list[str]] = {s: [] for s in decl_order}
    for s in decl_order:
        for up in deps[s]:
            dependents[up].append(s)

    order: list[str] = []
    ready = [s for s in decl_order if in_degree[s] == 0]
    while ready:
        current = ready.pop(0)
        order.append(current)
        for nxt in dependents[current]:
            in_degree[nxt] -= 1
            if in_degree[nxt] == 0:
                ready.append(nxt)
        ready.sort(key=decl_order.index)

    if len(order) != len(decl_order):
        cycled = [s for s in decl_order if s not in order]
        raise PipelineError(
            f"pipeline {name!r}: steps DAG contains a cycle involving {', '.join(cycled)}"
        )

    consumed_steps = {up for s in order for _, up in wirings[s] if up in normalized}
    leaf_steps = tuple(s for s in order if s not in consumed_steps)
    return normalized, tuple(order), wirings, leaf_steps


def _extract_declined(
    exc: BaseException,
) -> tuple[str, str, tuple[str, ...], str | None] | None:
    """Return ``(code, message, affected_identities, repair)`` for runtime ``Declined`` errors."""
    refusal = getattr(exc, "refusal", None)
    if refusal is not None and type(exc).__name__ == "Declined":
        code = getattr(refusal, "code", None)
        message = getattr(refusal, "message", None)
        detail = getattr(refusal, "detail", None)
        if isinstance(code, str) and isinstance(message, str):
            affected: tuple[str, ...] = ()
            repair: str | None = None
            if isinstance(detail, Mapping):
                raw_aff = detail.get("affected_identities")
                if isinstance(raw_aff, Sequence) and not isinstance(raw_aff, (str, bytes)):
                    affected = tuple(str(x) for x in raw_aff)
                raw_rep = detail.get("repair")
                if isinstance(raw_rep, str) and raw_rep.strip():
                    repair = raw_rep
            return code, message, affected, repair
    return None


def _normalize_refusals(
    refusals: Sequence[str | PipelineRefusalSpec] | Mapping[str, str | Mapping[str, Any]],
) -> tuple[PipelineRefusalSpec, ...]:
    specs: dict[str, PipelineRefusalSpec] = {}
    if isinstance(refusals, Mapping):
        for code, detail in refusals.items():
            if isinstance(detail, str):
                specs[code] = PipelineRefusalSpec(code=code, description=detail)
            else:
                specs[code] = PipelineRefusalSpec(
                    code=code,
                    description=(
                        None if detail.get("description") is None else str(detail["description"])
                    ),
                    absorbable=bool(detail.get("absorbable", False)),
                )
    else:
        for entry in refusals:
            spec = PipelineRefusalSpec(code=entry) if isinstance(entry, str) else entry
            if spec.code in specs:
                raise PipelineError(f"duplicate refusal code {spec.code!r}")
            specs[spec.code] = spec
    return tuple(specs[code] for code in sorted(specs))


def _contracts_equal(existing: Contract, fields: Mapping[str, str]) -> bool:
    # Acceptance pins nested Contract references. Compare their canonical public
    # spellings (including versions) while retaining every other field constraint.
    desired = Contract.model_validate({"name": "tmp.check", "version": 1, "fields": dict(fields)})
    return existing.fields.keys() == desired.fields.keys() and all(
        field.spelling == desired.fields[name].spelling
        and field.model_dump(exclude={"type"}) == desired.fields[name].model_dump(exclude={"type"})
        for name, field in existing.fields.items()
    )


def _capture_contracts_equal(existing: Any, desired: Any) -> bool:
    """True when an accepted CaptureContract has identical shape, grade, decoding, and layout."""

    ex = existing.model_dump(mode="json")
    de = desired.model_dump(mode="json")
    for key in ("shape", "epistemic_grade", "decoding", "layout"):
        if ex.get(key) != de.get(key):
            return False
    return True


def _sanitize_rule_id(text: str) -> str:
    cleaned = re.sub(r"[^a-z0-9_-]+", "-", text.lower()).strip("-")
    if not cleaned or not cleaned[0].isalpha():
        cleaned = f"p-{cleaned}"
    return cleaned[:64]


def _parse_iso_datetime(value: str | datetime, *, label: str) -> datetime:
    """Parse a UTC ``datetime`` or ISO-8601 timestamp string for mandate bounds."""

    if isinstance(value, datetime):
        dt = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
        return dt.astimezone(UTC)
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            raise PipelineError(
                f"{label} must be a datetime or ISO-8601 timestamp string (got empty string)."
            )
        if raw[0] in ("P", "p"):
            raise PipelineError(
                f"{label} expects a datetime or ISO-8601 timestamp string, not duration "
                f"{value!r} (pass a duration via expires= instead)."
            )
        try:
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError as exc:
            raise PipelineError(
                f"{label} is not a valid ISO-8601 timestamp: {value!r} "
                "(expected e.g. '2027-01-01T00:00:00Z' or a datetime)."
            ) from exc
        dt = parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
        return dt.astimezone(UTC)
    raise PipelineError(
        f"{label} must be a datetime or ISO-8601 timestamp string "
        "(pass a duration string or timedelta via expires= instead)."
    )


def _format_expires(
    expires: str | timedelta | datetime | None,
) -> tuple[str | None, datetime | None]:
    if expires is None:
        return None, None
    if isinstance(expires, str):
        return normalize_expires_shorthand(expires), None
    if isinstance(expires, datetime):
        dt = expires if expires.tzinfo is not None else expires.replace(tzinfo=UTC)
        return None, dt.astimezone(UTC)
    if isinstance(expires, timedelta):
        total = int(expires.total_seconds())
        if total <= 0:
            raise PipelineError("mandate expires timedelta must be positive")
        return f"PT{total}S", None
    raise PipelineError(f"unsupported expires value: {type(expires).__name__}")


def _pipeline_scope_items(pipe: Pipeline) -> tuple[MandateScopeAuthoring, ...]:
    """Compile the explicit settle Mandate scope from a pipeline's emitted ClaimTypes."""

    predicates = sorted({f.predicate for _rs, target in pipe.outputs for f in target.fields})
    return tuple(
        MandateScopeAuthoring.model_validate(
            {
                "claim_type": pred,
                "changes": {
                    "create": {"basis": ["extracted", "derived"]},
                    "revise": {"basis": ["extracted", "derived"]},
                },
            }
        )
        for pred in predicates
    )


def _validate_preserved_scope_covers_pipeline(
    pipe: Pipeline,
    scope_items: Sequence[MandateScopeAuthoring],
    *,
    mandate_name: str,
) -> None:
    """Fail fast client-side when preserved Mandate scope misses any pipeline output ClaimType."""

    covered = {item.claim_type.removeprefix("ClaimType:") for item in scope_items}
    emitted = sorted({f.predicate for _rs, target in pipe.outputs for f in target.fields})
    missing = [pred for pred in emitted if pred not in covered]
    if missing:
        missing_list = ", ".join(missing)
        raise PipelineError(
            f"Preserved scope of Mandate {mandate_name!r} does not cover pipeline "
            f"{pipe.name!r} output ClaimType(s): {missing_list}. "
            "Pass scope='from_pipeline' or an explicit scope=[...] (or mint a replacement "
            "Mandate via replace_mandate=... and a fresh mandate_name=) so approval covers "
            "every emitted ClaimType."
        )


def _ast_contains_yield(node: ast.FunctionDef) -> bool:
    stack: list[ast.AST] = list(node.body)
    while stack:
        current = stack.pop()
        if isinstance(current, (ast.Yield, ast.YieldFrom)):
            return True
        if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            continue
        stack.extend(ast.iter_child_nodes(current))
    return False


def _ast_has_derive_decorator(tree: ast.Module) -> bool:
    for node in tree.body:
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for dec in node.decorator_list:
            target = dec.func if isinstance(dec, ast.Call) else dec
            if isinstance(target, ast.Name) and target.id == "derive":
                return True
            if isinstance(target, ast.Attribute) and target.attr == "derive":
                return True
    return False


def _validate_pipeline_reducer_source(file: Path, *, fn: str | None) -> str:
    """Validate reducer Python file and target function via AST before touching daemon state."""

    if not file.is_file() or file.suffix != ".py":
        raise PipelineError(f"{file} is not a Python file")
    try:
        text = file.read_bytes().decode("utf-8")
        tree = ast.parse(text, filename=str(file))
    except (OSError, UnicodeDecodeError, SyntaxError) as exc:
        raise PipelineError(f"{file.name}: cannot parse Python source ({exc})") from exc

    if _ast_has_derive_decorator(tree):
        raise PipelineError(
            f"{file.name} already defines an explicit @derive operation; omit --pipeline to "
            "publish it directly, or remove @derive to bind it to a pipeline"
        )

    top_defs: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {
        node.name: node
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    if fn is not None:
        chosen = top_defs.get(fn)
        if chosen is None:
            available = ", ".join(sorted(top_defs)) or "none"
            raise PipelineError(
                f"{file.name}: --fn {fn!r} not found as a top-level function (found: {available})"
            )
    else:
        public_defs = [node for name, node in top_defs.items() if not name.startswith("_")]
        if len(public_defs) == 0:
            raise PipelineError(
                f"{file.name}: defines no top-level reducer function; define one function "
                "or pass fn='FUNC'"
            )
        if len(public_defs) > 1:
            names = ", ".join(sorted(node.name for node in public_defs))
            raise PipelineError(
                f"{file.name}: defines multiple top-level functions ({names}); pass fn='FUNC' "
                "to select the reducer"
            )
        chosen = public_defs[0]

    if isinstance(chosen, ast.AsyncFunctionDef):
        raise PipelineError(
            f"{file.name}: reducer {chosen.name!r} is async; pipeline reducers must be plain "
            "synchronous functions"
        )
    if _ast_contains_yield(chosen):
        raise PipelineError(
            f"{file.name}: reducer {chosen.name!r} is a generator; pipeline reducers must return "
            "their output directly"
        )
    return chosen.name


def _validate_file_input_capture_contract(
    pipeline_name: str, cc_name: str, contract: CaptureContractAny
) -> None:
    """Ensure an accepted or staged CaptureContract is compatible with ``file_input``."""

    if contract.lifecycle.state != "live":
        raise PipelineError(f"pipeline {pipeline_name!r}: CaptureContract {cc_name!r} is retired")
    if capture_retention_policy(contract).body_retention == "never_materialize":
        raise PipelineError(
            f"pipeline {pipeline_name!r}: CaptureContract {cc_name!r} declares "
            "body_retention='never_materialize' and cannot supply bytes to a reducer"
        )
    if contract.epistemic_grade == "derived":
        raise PipelineError(
            f"pipeline {pipeline_name!r}: CaptureContract {cc_name!r} declares "
            "epistemic_grade='derived'; file_input requires an observed CaptureContract"
        )
    try:
        workspace_read_shape(contract)
    except WorkspaceReadShapeRefused as exc:
        raise PipelineError(
            f"pipeline {pipeline_name!r}: CaptureContract {cc_name!r} is incompatible "
            f"with file_input: {exc}"
        ) from exc


def _query_scalar_spelling(ft: FieldType) -> str:
    """Row-contract type spelling for a Claim object projected by query/engine.py."""
    if isinstance(ft, SubjectType):
        return "string"
    if isinstance(ft, ListType):
        return f"list<{_query_scalar_spelling(ft.item)}>{{max_items: {ft.max_items}}}"
    return render_type(ft)


def _query_row_field_spelling(ct: ClaimType) -> str:
    """Nullable row-contract type spelling matching query/engine.py projected values."""
    base = _query_scalar_spelling(ct.structure.value)
    if ct.cardinality == "many":
        base = f"list<{base}>{{max_items: {MAX_LIST_ITEMS}}}"
    return f"{base}?"


def _query_definition_matches(
    existing: QueryDefinition,
    desired: QueryDefinitionSpec,
    *,
    row_contract_name: str,
    row_contract_version: int,
) -> bool:
    """Return True when an accepted QueryDefinition matches a synthesized spec semantically."""
    if (
        existing.row_contract is None
        or existing.row_contract.name != row_contract_name
        or existing.row_contract.version != row_contract_version
    ):
        return False
    return (
        existing.description == desired.description
        and existing.entry == desired.entry
        and existing.traversal == desired.traversal
        and existing.where == desired.where
        and existing.result_binding == desired.result_binding
        and existing.result_shape == desired.result_shape
        and existing.result_cardinality == desired.result_cardinality
        and existing.dedupe == desired.dedupe
        and existing.projection == desired.projection
        and existing.orderings == desired.orderings
        and existing.includes == desired.includes
        and existing.parameters == desired.parameters
        and existing.parameter_contract == desired.parameter_contract
        and existing.evaluation_policy == desired.evaluation_policy
        and existing.default_budgets == desired.default_budgets
        and existing.maximum_budgets == desired.maximum_budgets
    )


def _format_query_ref_value(raw: object) -> object:
    if isinstance(raw, str):
        if raw.startswith("Subject:"):
            return raw
        bare = raw.removeprefix("subjects/").removesuffix(".json")
        return f"Subject:{bare}"
    return raw


def _subject_instance_to_query_row(
    obj: Any,
    *,
    model: type[Any],
    field_names: tuple[str, ...],
) -> dict[str, Any]:
    """Convert one Subject model instance to the exact wire row shape of query/engine.py."""
    from cruxible_client.authoring.schema import Ref, to_wire_claim_value

    sid = getattr(obj, "id", None)
    if not isinstance(sid, str) or not sid:
        key_fields = model.key_fields()
        if key_fields:
            key_blob = canonical_bytes(
                {
                    kf.predicate: to_wire_claim_value(kf, getattr(obj, kf.name, None))
                    for kf in key_fields
                }
            )
            sid = "k-" + hashlib.sha256(key_blob).hexdigest()[:16]
        else:
            raise PipelineError(
                f"state_input Subject instance {obj!r} must have a non-empty string .id"
            )
    row: dict[str, Any] = {"subject_id": sid}
    model_fields = model.subject_fields()
    for fname in field_names:
        info = model_fields[fname]
        val = getattr(obj, fname, None)
        if info.cardinality == "many":
            if not val:
                row[fname] = []
                continue
            distinct: dict[bytes, Any] = {}
            for item_val in val:
                wire = (
                    f"Subject:{item_val.canonical}"
                    if isinstance(item_val, Ref)
                    else (
                        _format_query_ref_value(to_wire_claim_value(info, item_val))
                        if info.is_ref
                        else to_wire_claim_value(info, item_val)
                    )
                )
                distinct[canonical_bytes(wire)] = wire
            row[fname] = [distinct[key] for key in sorted(distinct)]
        else:
            if val is None:
                continue
            if isinstance(val, Ref):
                row[fname] = f"Subject:{val.canonical}"
            elif info.is_ref:
                wire = to_wire_claim_value(info, val)
                row[fname] = (
                    [_format_query_ref_value(v) for v in wire]
                    if isinstance(wire, list)
                    else _format_query_ref_value(wire)
                )
            else:
                row[fname] = to_wire_claim_value(info, val)
    return row


def _hydrate_model_state_input(
    cx: Cruxible,
    inp: StatePipelineInput,
    *,
    default_limit: int,
    evaluation_time: datetime | str | None = None,
) -> list[dict[str, Any]]:
    """Read live accepted state for a multi-field model state_input matching live line run.

    Executes the exact same ``QueryDefinitionSpec`` through the daemon's query engine as live
    ``PlaybillProcedureStateTapReader``, guaranteeing ``dev.law/model-pipeline-state-symmetry``
    (including temporal evaluation, T32 attestation/evidence expiry, authored keys, canonical
    identities, retired-Subject exclusion, and ``Ref`` formatting).
    """
    from cruxible_client.contracts.compact_query import QUERY_MAX_LIMIT
    from cruxible_client.contracts.errors import ReadRefusalError

    assert inp.model is not None
    model = inp.model
    model_kind = model.subject_kind()
    model_fields = model.subject_fields()
    field_names = inp.fields if inp.fields is not None else tuple(model_fields.keys())
    limit = inp.all if inp.all is not None else default_limit
    read_at: AcceptedCoordinate | str | None = cx._read_at(None) if cx._pinned else None
    eff_eval_time: datetime | str | None = (
        evaluation_time if evaluation_time is not None else cx._clock()
    )

    proj_fields: list[QueryProjectionField] = [
        QueryProjectionField(
            name="subject_id",
            value=QuerySubjectFieldRef(binding="s", field="subject_id"),
        )
    ]
    for fname in field_names:
        finfo = model_fields[fname]
        proj_fields.append(
            QueryProjectionField(
                name=fname,
                value=QueryClaimValueRef(binding="s", predicate=finfo.predicate),
            )
        )
    proj_fields.sort(key=lambda pf: pf.name.encode("utf-8"))

    uses_subject_filter = inp.subject is not None
    resolved_subject_id: str | None = inp.subject
    if uses_subject_filter:
        try:
            lookup_page = cx.query(
                model_kind,
                where=[{"field": "subject_id", "eq": inp.subject}],
                limit=1,
                at=read_at,
                evaluation_time=eff_eval_time,
            )
        except ReadRefusalError as exc:
            if exc.error_code == "cruxible.query.unknown_ref":
                return []
            raise
        if not lookup_page.rows:
            return []
        raw_sid = lookup_page.rows[0].get("subject_id") or lookup_page.rows[0].get("subject")
        if isinstance(raw_sid, str) and raw_sid:
            resolved_subject_id = raw_sid.removeprefix("Subject:").removeprefix(f"{model_kind}/")
        if read_at is None:
            read_at = lookup_page.page.receipt.coordinate

    safe_inp = re.sub(r"[^a-zA-Z0-9.-]", "-", inp.name).strip(".-") or "input"
    q_spec = QueryDefinitionSpec(
        identity=ArtifactIdentity(kind="QueryDefinition", name=f"local.test.state.{safe_inp}"),
        description=f"Local test state read for {inp.name} ({model_kind}).",
        entry=QueryEntry(
            binding="s",
            subject_kinds=(model_kind,),
            subject_id=(QueryParameterRef(parameter="subject_id") if uses_subject_filter else None),
            live_subjects_only=True,
        ),
        result_binding="s",
        result_shape="subject",
        result_cardinality="many",
        dedupe="subject",
        projection=QueryProjection(fields=tuple(proj_fields)),
        orderings=(
            QueryOrdering(
                key=QuerySubjectFieldRef(binding="s", field="subject_id"),
                direction="ascending",
                value_type="string",
            ),
        ),
        parameters=(
            (
                QueryParameterDeclaration(
                    name="subject_id",
                    value_type="string",
                    required=False,
                    default=resolved_subject_id,
                ),
            )
            if uses_subject_filter
            else ()
        ),
        evaluation_policy=QueryEvaluationPolicy(
            visible_verdicts=("supported",),
            visible_currency=("current",),
            conflict_behavior="surface_conflicts",
        ),
        default_budgets=QueryBudgets(
            max_results=max(1, limit),
            max_traversal_depth=0,
        ),
        maximum_budgets=QueryBudgets(
            max_results=max(limit, 2000),
            max_traversal_depth=0,
        ),
    )

    try:
        page = cx.query(
            spec=q_spec,
            limit=max(1, min(limit, QUERY_MAX_LIMIT)),
            at=read_at,
            evaluation_time=eff_eval_time,
        )
    except ReadRefusalError as exc:
        if uses_subject_filter and exc.error_code == "cruxible.query.unknown_ref":
            return []
        raise

    rows: list[dict[str, Any]] = []
    while True:
        for raw_row in page.rows:
            cleaned: dict[str, Any] = {}
            raw_sid = raw_row.get("subject_id")
            if isinstance(raw_sid, str):
                cleaned["subject_id"] = raw_sid
            for fname in field_names:
                info = model_fields[fname]
                val = raw_row.get(fname)
                if val is None:
                    if info.cardinality == "many":
                        cleaned[fname] = []
                    continue
                if info.is_ref:
                    if isinstance(val, list):
                        cleaned[fname] = [_format_query_ref_value(v) for v in val]
                    else:
                        cleaned[fname] = _format_query_ref_value(val)
                else:
                    cleaned[fname] = val
            rows.append(cleaned)
            if len(rows) >= limit:
                return rows[:limit]
        if not page.truncated or page.next_cursor is None:
            break
        next_page = page.next_page()
        if next_page is None:
            break
        page = next_page
    return rows


def _hydrate_claim_type_state_input(
    cx: Cruxible,
    inp: StatePipelineInput,
    *,
    pipeline_name: str,
    evaluation_time: datetime | str | None = None,
) -> Any:
    """Read accepted Claim(s) for a ``claim_type=`` state_input matching live read_claims."""
    from cruxible_client.contracts.claim_reads import (
        MAX_CLAIM_READ_BATCH,
        ClaimReadBatchRequest,
    )
    from cruxible_client.contracts.claims import (
        ClaimArtifact,
        claim_artifact_digest,
        claim_statement_digest,
    )

    assert inp.claim_type is not None
    if inp.subject is None:
        return _UNRESOLVED_INPUT
    ct_name = inp.claim_type.removeprefix("ClaimType:")
    read_coord: AcceptedCoordinate | None = cx.coordinate if cx._pinned else None
    eff_eval_time: datetime | str | None = (
        evaluation_time if evaluation_time is not None else cx._clock()
    )
    eff_eval_dt: datetime | None = (
        _parse_iso_datetime(eff_eval_time, label="evaluation_time=")
        if eff_eval_time is not None
        else None
    )
    resolved_sk = inp.subject_kind
    if resolved_sk is None:
        ct_res = cx._get(f"ClaimType:{ct_name}", "proof", None, read_coord)
        ct_env = ct_res.proof.get("envelope") if isinstance(ct_res.proof, Mapping) else None
        if isinstance(ct_env, Mapping):
            ct_obj = ClaimType.model_validate(ct_env)
            if len(ct_obj.allowed_subject_kinds) == 1:
                resolved_sk = ct_obj.allowed_subject_kinds[0]
    if resolved_sk is None:
        raise PipelineError(
            f"pipeline {pipeline_name!r}: state_input {inp.name!r} requires subject_kind= "
            f"to hydrate ClaimType {ct_name!r}"
        )
    spath = subject_path(resolved_sk, inp.subject)
    bound = 1 if inp.all is None else inp.all
    collected: list[Any] = []
    cursor: str | None = None
    pinned: AcceptedCoordinate | str | None = read_coord
    while len(collected) < bound + 1:
        res = cx._client.read_claim_batch(
            cx._instance_id,
            request=ClaimReadBatchRequest(
                at=pinned,
                subject_paths=(spath,),
                predicates=(ct_name,),
                include_retired=False,
                limit=min(MAX_CLAIM_READ_BATCH, bound + 1 - len(collected)),
                cursor=cursor,
                evaluation_time=eff_eval_dt,
            ),
        )
        if pinned is None:
            pinned = res.coordinate
        collected.extend(res.claims)
        if not res.truncated or res.cursor is None:
            break
        cursor = res.cursor

    def _subject_val(path_str: str) -> str:
        if path_str.startswith("claim-types/"):
            return "semantic.claim_type/" + path_str.removeprefix("claim-types/").removesuffix(
                ".json"
            ).replace("/", ".")
        return path_str.removeprefix("subjects/").removesuffix(".json")

    formatted: list[dict[str, Any]] = []
    for rec in collected[:bound]:
        env = rec.envelope
        facts = {item["schema_id"]: item["value"] for item in rec.facts}
        statement_val = facts.get("cruxible.claim.statement")
        backing_val = facts.get("cruxible.claim.backing")
        lifecycle_val = facts.get("cruxible.claim.lifecycle")
        identity_str = env.get("identity")
        artifact_format = env.get("format_tag")
        if not (
            isinstance(identity_str, str)
            and isinstance(statement_val, Mapping)
            and isinstance(backing_val, Mapping)
            and isinstance(lifecycle_val, Mapping)
        ):
            raise PipelineError(
                f"pipeline {pipeline_name!r}: Claim projection lacks its canonical artifact fields"
            )
        claim_payload: dict[str, Any] = {
            "artifact_format": artifact_format,
            "identity": {
                "kind": "Claim",
                "name": identity_str.removeprefix("Claim:"),
            },
            "statement": dict(statement_val),
            "backing": dict(backing_val),
            "pins": lifecycle_val.get("pins"),
            "lifecycle": lifecycle_val.get("lifecycle"),
        }
        if lifecycle_val.get("retirement") is not None:
            claim_payload["retirement"] = lifecycle_val["retirement"]
        claim = ClaimArtifact.model_validate(claim_payload)
        verdict = facts.get("cruxible.claim.current_verdict", {})
        obj = claim.statement.object.model_dump(mode="json")
        val = obj.get("value") if obj.get("kind") == "literal" else obj
        payload: dict[str, Any] = {
            "value": val,
            "claim_id": claim.identity.name,
            "revision": claim_artifact_digest(claim).tagged,
            "subject": _subject_val(claim.statement.subject.artifact_path),
            "predicate": claim.statement.predicate,
            "qualifier": claim.statement.qualifier,
            "role": claim.statement.role,
            "object_kind": obj.get("kind", "literal"),
            "lifecycle_state": claim.lifecycle.state,
            "captures": list(claim.backing.capture_digests),
            "verdict": verdict.get("verdict", "supported"),
            "currency": verdict.get("currency", "current"),
            "identity": claim.identity.qualified,
            "artifact_digest": claim_artifact_digest(claim).tagged,
            "statement_digest": claim_statement_digest(claim.statement).tagged,
            "path": env.get("path", ""),
        }
        if obj.get("kind") == "subject":
            addr = getattr(claim.statement.object, "address", None)
            if addr is not None:
                payload["value"] = _subject_val(addr.artifact_path)
        elif obj.get("kind") == "none":
            payload.pop("value", None)
        if payload["qualifier"] is None:
            payload.pop("qualifier")
        formatted.append(payload)

    if inp.all is None:
        if len(formatted) != 1:
            raise PipelineError(
                f"pipeline {pipeline_name!r}: state_input {inp.name!r} expected 1 accepted "
                f"Claim for {resolved_sk}/{inp.subject} ({ct_name}), found {len(formatted)}"
            )
        return formatted[0]
    return formatted


def _hydrate_query_state_input(
    cx: Cruxible,
    inp: StatePipelineInput,
    *,
    default_limit: int,
    evaluation_time: datetime | str | None = None,
) -> list[dict[str, Any]]:
    """Read accepted query rows for a named ``query=`` state_input matching live line run."""
    assert inp.query is not None
    read_at: AcceptedCoordinate | str | None = cx._read_at(None) if cx._pinned else None
    eff_eval_time: datetime | str | None = (
        evaluation_time if evaluation_time is not None else cx._clock()
    )
    limit = inp.all if inp.all is not None else default_limit
    res = cx.query(
        name=inp.query.removeprefix("QueryDefinition:"),
        params=dict(inp.params) or None,
        limit=limit,
        at=read_at,
        evaluation_time=eff_eval_time,
    )
    return [dict(row) for row in res.rows]


def _hydrate_source_input(
    cx: Cruxible,
    inp: SourcePipelineInput,
    *,
    pipeline_name: str,
    observed_at: datetime,
) -> Any:
    """Resolve an omitted workspace-backed ``SourcePipelineInput`` from the workspace."""
    if inp.source_id is None:
        return _UNRESOLVED_INPUT
    read_coord: AcceptedCoordinate | None = cx.coordinate if cx._pinned else None
    try:
        src_res = cx._get(f"Source:{inp.source_id}", "proof", None, read_coord)
    except Exception:
        return _UNRESOLVED_INPUT
    src_env = src_res.proof.get("envelope") if isinstance(src_res.proof, Mapping) else None
    if not isinstance(src_env, Mapping):
        return _UNRESOLVED_INPUT
    src_reg = SourceRegistration.model_validate(src_env)
    if isinstance(src_reg.spec, WorkspaceSourceSpec):
        workspace = getattr(cx, "_workspace", None)
        if workspace is None:
            return _UNRESOLVED_INPUT
        ws_root = Path(workspace).resolve()
        target_path = (ws_root / src_reg.spec.path).resolve()
        if not target_path.is_relative_to(ws_root) or not target_path.is_file():
            raise PipelineError(
                f"pipeline {pipeline_name!r}: source_input {inp.name!r} workspace path "
                f"{src_reg.spec.path!r} is missing"
            )
        return _LocalCaptureView(
            raw_bytes=target_path.read_bytes(),
            relative_path=src_reg.spec.path,
            source_identity=inp.logical_source or inp.source_id,
            observed_at=observed_at,
        )
    return _UNRESOLVED_INPUT


@dataclass(frozen=True)
class _SynthesizedStepInfo:
    step_name: str
    capability_name: str
    capability_version: int
    input_contract: str
    output_contract: str
    derived_capture_contract: str
    record_sets: tuple[str, ...]
    capture_inputs: tuple[str, ...]
    step_capture_inputs: tuple[tuple[str, str | None], ...]
    optional_files: tuple[str, ...]
    observed_at_field: str | None
    item_holds: bool
    is_intermediate: bool
    description: str


@dataclass
class _SynthesizedMembers:
    plan: PipelinePlan
    reducer_metadata: dict[str, object]
    contracts_to_author: tuple[tuple[str, int, dict[str, str], str | None], ...]
    capture_contract_to_author: CaptureContractInputRecord | None
    input_capture_contracts_to_author: tuple[CaptureContractInputRecord, ...]
    capability_to_author: tuple[str, int, str, str, str] | None
    query_definitions_to_author: tuple[QueryDefinitionSpec, ...]
    claim_type_successions: tuple[ClaimType, ...]
    procedure_sequence: ProcedureSequence
    extra_capture_contracts_to_author: tuple[CaptureContractInputRecord, ...] = ()
    extra_capabilities_to_author: tuple[tuple[str, int, str, str, str], ...] = ()
    step_specs: tuple[_SynthesizedStepInfo, ...] = ()


def _has_provider_definitions(synth: _SynthesizedMembers) -> bool:
    """Return True when ``synth`` has additive reducer definitions to stage before publishing."""

    return bool(
        synth.contracts_to_author
        or synth.input_capture_contracts_to_author
        or synth.capture_contract_to_author is not None
        or synth.extra_capture_contracts_to_author
        or synth.capability_to_author is not None
        or synth.extra_capabilities_to_author
    )


def _resolve_emit_specs(
    cx: Cruxible,
    raw: EmitSpec
    | PipelineTarget
    | Sequence[EmitSpec | PipelineTarget]
    | Mapping[str, EmitSpec | PipelineTarget],
    *,
    pending_definitions: Sequence[WriteDefinitionInput] | None = None,
    strict_drift: bool = False,
) -> PipelineTarget | Sequence[PipelineTarget] | Mapping[str, PipelineTarget]:
    def _one(item: EmitSpec | PipelineTarget) -> PipelineTarget:
        if isinstance(item, EmitSpec):
            return build_subject_pipeline_target(
                cx,
                item.model_or_kind,
                fields=item.fields,
                create=item.create,
                role=item.role,
                replaces=item.replaces,
                key=item.key,
                records=item.records,
                from_step=item.from_step,
                pending_definitions=pending_definitions,
                strict_drift=strict_drift,
            )
        return item

    if isinstance(raw, (EmitSpec, PipelineTarget)):
        return _one(raw)
    if isinstance(raw, Mapping):
        return {k: _one(v) for k, v in raw.items()}
    return tuple(_one(v) for v in raw)


def _offline_target_from_emit_spec(spec: EmitSpec) -> PipelineTarget:
    """Build an offline model-only ``PipelineTarget`` for ``pipe.test()`` on unbound Pipelines."""

    if not _is_subject_type(spec.model_or_kind):
        if isinstance(spec.model_or_kind, str) and spec.model_or_kind.strip():
            dummy_coord = AcceptedCoordinate(
                git_oid="0" * 40,
                semantic_root="sha256:" + "0" * 64,
                generation_root="sha256:" + "0" * 64,
                compiler_digest="sha256:" + "0" * 64,
            )
            return PipelineTarget(
                subject_kind=spec.model_or_kind.strip(),
                create=spec.create,
                key_parts=(),
                fields=(),
                coordinate=dummy_coord,
                instance_id="deferred",
                records_name=spec.records,
                from_step=spec.from_step,
                _source_model=spec.model_or_kind.strip(),
                _emit_options={
                    "fields": spec.fields,
                    "create": spec.create,
                    "role": spec.role,
                    "replaces": spec.replaces,
                    "key": spec.key,
                    "records": spec.records,
                    "from_step": spec.from_step,
                },
            )
        raise PipelineError("Emit(...) requires a Subject subclass or SubjectKind name string.")
    model = cast("type[Subject]", spec.model_or_kind)
    kind = model.subject_kind()
    schema_fields = model.subject_fields()
    if model.minted:
        raise PipelineError(
            f"SubjectKind {kind!r} is minted (no key ClaimTypes); pipeline targets require keys"
        )
    key_infos = model.key_fields()
    key_preds = tuple(kf.predicate for kf in key_infos) if key_infos else (f"{kind}.id",)
    key_map = {} if spec.key is None else dict(spec.key)
    key_specs: list[PipelineKeyPartSpec] = []
    for pred in key_preds:
        leaf = pred.rsplit(".", 1)[-1]
        vtype = (
            render_type(schema_fields[leaf].field_type)
            if leaf in schema_fields
            else "string{min_len: 1}"
        )
        key_specs.append(
            PipelineKeyPartSpec(
                name=leaf,
                predicate=pred,
                value_type=vtype,
                source_field=key_map.get(leaf, leaf),
            )
        )
    key_pred_set = set(key_preds)
    if spec.fields is None:
        field_pairs = [
            (info.name, info.predicate)
            for info in schema_fields.values()
            if info.predicate not in key_pred_set
        ]
    elif isinstance(spec.fields, Mapping):
        field_pairs = [(str(k), str(v)) for k, v in spec.fields.items()]
    else:
        field_pairs = [(str(entry).rsplit(".", 1)[-1], str(entry)) for entry in spec.fields]
    replaces_tuple = None if spec.replaces is None else tuple(_role_str(r) for r in spec.replaces)
    field_specs: list[PipelineFieldSpec] = []
    for row_field, target_field in field_pairs:
        pred = (
            target_field
            if "." in target_field
            else (
                schema_fields[target_field].predicate
                if target_field in schema_fields
                else f"{kind}.{target_field}"
            )
        )
        info = (
            next((i for i in schema_fields.values() if i.predicate == pred), None)
            or schema_fields.get(target_field)
            or schema_fields.get(row_field)
        )
        if info is None:
            raise PipelineError(f"ClaimType {pred!r} is not declared on model {model.__name__}")
        permitted = tuple(
            _role_str(r) for r in (info.spec.permitted_roles or (info.spec.role or "normative",))
        )
        ev_req: EvidenceRequirement = info.spec.evidence or (
            "captured" if permitted == ("observation",) else "self"
        )
        chosen_role = _role_str(spec.role or "observation")
        field_specs.append(
            PipelineFieldSpec(
                row_field=row_field,
                predicate=pred,
                value_type=render_type(info.field_type),
                role=chosen_role,
                evidence_requirement=ev_req,
                cardinality=info.cardinality,
                replaces=replaces_tuple,
                optional=bool(info.optional),
            )
        )
    dummy_coord = AcceptedCoordinate(
        git_oid="0" * 40,
        semantic_root="sha256:" + "0" * 64,
        generation_root="sha256:" + "0" * 64,
        compiler_digest="sha256:" + "0" * 64,
    )
    return PipelineTarget(
        subject_kind=kind,
        create=spec.create,
        key_parts=tuple(key_specs),
        fields=tuple(field_specs),
        coordinate=dummy_coord,
        instance_id="offline",
        records_name=spec.records,
        from_step=spec.from_step,
        _source_model=model,
        _emit_options={
            "fields": spec.fields,
            "create": spec.create,
            "role": spec.role,
            "replaces": spec.replaces,
            "key": spec.key,
            "records": spec.records,
            "from_step": spec.from_step,
        },
    )


class Pipeline:
    """Declarative single-coordinate pipeline builder staged via ``tx.stage(pipe, ...)``.

    Next: test locally with ``pipe.test(...)``, inspect with ``pipe.plan(cx, ...)``,
    or stage atomically inside ``with cx.tx(because=...) as tx: tx.stage(pipe, ...)``.
    """

    def __init__(
        self,
        cx_or_name: Cruxible | str,
        *,
        name: str | None = None,
        inputs: PipelineInput | Sequence[PipelineInput] | Mapping[str, PipelineInput],
        outputs: PipelineTarget
        | EmitSpec
        | Sequence[PipelineTarget | EmitSpec]
        | Mapping[str, PipelineTarget | EmitSpec]
        | None = None,
        output: PipelineTarget | EmitSpec | None = None,
        fn: Callable[..., Any] | None = None,
        steps: Mapping[str, DeriveSpec] | None = None,
        refusals: Sequence[str | PipelineRefusalSpec] | Mapping[str, str | Mapping[str, Any]] = (),
        description: str | None = None,
        rationale: str | None = None,
        capture_contract: str | None = None,
        update_claim_type_evidence: bool = True,
        hard_caps: ProcedureLimits | None = None,
        decoding_limits: Mapping[str, int] | None = None,
    ) -> None:
        if output is not None and outputs is not None:
            raise PipelineError("Pass either output= or outputs=, not both.")
        if output is not None and not isinstance(output, (PipelineTarget, EmitSpec)):
            raise PipelineError(
                "output= expects a single Emit(...) or PipelineTarget; use outputs={...} for "
                "multiple targets."
            )
        if fn is not None and steps is not None:
            raise PipelineError("Pass either fn= or steps=, not both.")
        raw_outputs = output if output is not None else outputs

        if isinstance(cx_or_name, str):
            if name is not None:
                raise PipelineError(
                    "Pass pipeline name either positionally or via name=, not both."
                )
            cx: Cruxible | None = None
            resolved_name = _check_pipeline_name(cx_or_name)
        else:
            cx = cx_or_name
            if name is None:
                raise PipelineError("Pipeline(cx, name=...) requires name=.")
            resolved_name = _check_pipeline_name(name)

        if raw_outputs is None:
            raise PipelineError(
                f"pipeline {resolved_name!r}: explicit output=Emit(...) or outputs={{...}} is "
                "required; return annotations never create or infer pipeline targets."
            )

        self._cx: Any = cx
        self.name = resolved_name
        self.inputs = _normalize_inputs(inputs)
        if fn is not None:
            _validate_reducer_signature(fn, name=self.name, inputs=self.inputs)
        self._fn = fn
        self._bound_fn_source: CallableSourceSnapshot | None = (
            snapshot_callable_source(fn) if fn is not None else None
        )
        self._last_tested_source: CallableSourceSnapshot | None = None

        self._steps: dict[str, DeriveSpec] | None = None
        self._step_order: tuple[str, ...] = ()
        self._step_wirings: dict[str, tuple[tuple[str, str], ...]] = {}
        self._leaf_steps: tuple[str, ...] = ()
        self._bound_step_sources: dict[str, CallableSourceSnapshot] = {}
        self._last_tested_step_sources: dict[str, CallableSourceSnapshot] = {}
        if steps is not None:
            (
                self._steps,
                self._step_order,
                self._step_wirings,
                self._leaf_steps,
            ) = _validate_and_normalize_steps(steps, name=self.name, inputs=self.inputs)
            for step_name in self._step_order:
                snap = snapshot_callable_source(self._steps[step_name].fn)
                if snap is not None:
                    self._bound_step_sources[step_name] = snap

        self._raw_emit_outputs: Any = None
        base_refusals = list(_normalize_refusals(refusals))
        if any(
            isinstance(inp, FilePipelineInput) and inp.file_input_schema is not None
            for inp in self.inputs
        ) and not any(r.code == FILE_INPUT_VALIDATION_REFUSAL_CODE for r in base_refusals):
            base_refusals.append(
                PipelineRefusalSpec(
                    code=FILE_INPUT_VALIDATION_REFUSAL_CODE,
                    description="File input failed declared model validation.",
                )
            )
            base_refusals.sort(key=lambda r: r.code)
        self.refusals = tuple(base_refusals)
        self._has_deferred_string_targets: bool = False
        raw_doc = (getattr(fn, "__doc__", None) or "").strip() if fn else ""
        fn_doc = raw_doc.splitlines()[0] if raw_doc else ""
        if description is not None:
            self._description_origin: Literal["explicit", "inferred", "defaulted"] = "explicit"
        elif fn_doc:
            self._description_origin = "inferred"
        else:
            self._description_origin = "defaulted"
        self._outputs_origin: Literal["explicit", "inferred"] = "explicit"
        self.description = description or fn_doc or f"Declarative pipeline {self.name}."
        self.rationale = rationale or f"Define declarative pipeline {self.name}."
        self._explicit_capture_contract = (
            None
            if capture_contract is None
            else _check_pipeline_name(capture_contract.removeprefix("CaptureContract:"))
        )
        self._update_claim_type_evidence = update_claim_type_evidence
        self._hard_caps = hard_caps
        self._decoding_limits = dict(DEFAULT_DERIVED_DECODING_LIMITS)
        if decoding_limits is not None:
            self._decoding_limits.update({k: int(v) for k, v in decoding_limits.items()})
        self._cached_synth: _SynthesizedMembers | None = None
        self._cached_synth_strict: bool = False
        self._last_synth: _SynthesizedMembers | None = None

        if cx is None:
            self._raw_emit_outputs = raw_outputs
            # Build offline targets for local pipe.test() when Emit(Model) is given.
            if isinstance(raw_outputs, EmitSpec):
                raw_norm = _normalize_outputs(_offline_target_from_emit_spec(raw_outputs))
            elif isinstance(raw_outputs, PipelineTarget):
                raw_norm = _normalize_outputs(raw_outputs)
            elif isinstance(raw_outputs, Mapping):
                offline_map = {
                    k: (_offline_target_from_emit_spec(v) if isinstance(v, EmitSpec) else v)
                    for k, v in raw_outputs.items()
                }
                raw_norm = _normalize_outputs(offline_map)
            else:
                offline_seq = tuple(
                    _offline_target_from_emit_spec(v) if isinstance(v, EmitSpec) else v
                    for v in raw_outputs
                )
                raw_norm = _normalize_outputs(offline_seq)
            self.outputs = self._bind_output_steps(raw_norm)
            self._has_deferred_string_targets = any(
                tgt.instance_id == "deferred" for _, tgt in self.outputs
            )
            if any(rs_name == "holds" for rs_name, _ in self.outputs):
                raise PipelineError("The record set 'holds' is reserved for per-item review.")
            self._coordinate: Any = None
            return

        resolved_outputs = _resolve_emit_specs(cx, raw_outputs)
        self.outputs = self._bind_output_steps(_normalize_outputs(resolved_outputs))
        if any(rs_name == "holds" for rs_name, _ in self.outputs):
            raise PipelineError("The record set 'holds' is reserved for per-item review.")

        # Verify all targets belong to this instance and share one accepted coordinate.
        coords = {target.coordinate for _, target in self.outputs}
        instances = {target.instance_id for _, target in self.outputs}
        if len(instances) != 1 or next(iter(instances)) != cx._instance_id:
            raise PipelineError(
                f"pipeline {self.name!r}: every target must come from the same Cruxible instance"
            )
        if len(coords) != 1:
            raise PipelineError(
                f"pipeline {self.name!r}: every target must be read from the same accepted "
                "World coordinate"
            )
        self._coordinate = next(iter(coords))
        if cx._pinned:
            cx._assert_coordinate(self._coordinate, source="reference")

    def _bind_output_steps(
        self,
        entries: tuple[tuple[str, PipelineTarget], ...],
    ) -> tuple[tuple[str, PipelineTarget], ...]:
        """Validate and resolve ``from_step=`` on every output target."""
        if self._steps is None:
            for rs_name, target in entries:
                if target.from_step is not None:
                    raise PipelineError(
                        f"pipeline {self.name!r}: output {rs_name!r} sets "
                        f"from_step={target.from_step!r}, which is only valid with steps={{...}}."
                    )
            return entries

        resolved: list[tuple[str, PipelineTarget]] = []
        for rs_name, target in entries:
            chosen_step = target.from_step
            if chosen_step is None:
                if len(self._leaf_steps) == 1:
                    chosen_step = self._leaf_steps[0]
                    target = replace(target, from_step=chosen_step)
                else:
                    leaves = ", ".join(self._leaf_steps)
                    raise PipelineError(
                        f"pipeline {self.name!r}: steps DAG has multiple terminal steps "
                        f"({leaves}); pass explicit from_step=... on Emit(...) for output "
                        f"{rs_name!r}."
                    )
            elif chosen_step not in self._steps:
                declared = ", ".join(self._step_order)
                raise PipelineError(
                    f"pipeline {self.name!r}: output {rs_name!r} references unknown "
                    f"from_step={chosen_step!r}; declared steps: {declared}."
                )
            resolved.append((rs_name, target))
        return tuple(resolved)

    def _resolve_for_staging(
        self,
        cx: Cruxible,
        *,
        pending_definitions: Sequence[WriteDefinitionInput] = (),
        strict_drift: bool = True,
    ) -> Pipeline:
        """Bind/re-resolve this pipeline's targets against ``cx`` + ``pending_definitions``."""
        if self._cx is None:
            assert self._raw_emit_outputs is not None
            resolved_out = _resolve_emit_specs(
                cx,
                self._raw_emit_outputs,
                pending_definitions=pending_definitions,
                strict_drift=strict_drift,
            )
            bound = Pipeline(
                cx,
                name=self.name,
                inputs=self.inputs,
                outputs=resolved_out,
                fn=self._fn,
                steps=self._steps,
                refusals=self.refusals,
                description=self.description,
                rationale=self.rationale,
                capture_contract=self._explicit_capture_contract,
                update_claim_type_evidence=self._update_claim_type_evidence,
                hard_caps=self._hard_caps,
                decoding_limits=self._decoding_limits,
            )
            bound._bound_fn_source = self._bound_fn_source
            bound._last_tested_source = self._last_tested_source
            bound._bound_step_sources = dict(self._bound_step_sources)
            bound._last_tested_step_sources = dict(self._last_tested_step_sources)
            bound._description_origin = self._description_origin
            bound._outputs_origin = self._outputs_origin
            return bound

        _assert_pipeline_belongs_to(cx, self)
        self._assert_coordinate_current()

        rebuilt_entries: list[tuple[str, PipelineTarget]] = []
        changed = False
        for rs_name, target in self.outputs:
            source_model = target._source_model
            emit_opts = target._emit_options
            if source_model is not None and emit_opts is not None:
                fresh = build_subject_pipeline_target(
                    cx,
                    source_model,
                    fields=emit_opts.get("fields"),
                    create=emit_opts.get("create", "if_absent"),
                    role=emit_opts.get("role"),
                    replaces=emit_opts.get("replaces"),
                    key=emit_opts.get("key"),
                    records=emit_opts.get("records"),
                    from_step=emit_opts.get("from_step", target.from_step),
                    label=emit_opts.get("label", f"pipeline {self.name!r}"),
                    pending_definitions=pending_definitions,
                    strict_drift=strict_drift,
                )
                if fresh != target:
                    changed = True
                rebuilt_entries.append((rs_name, fresh))
            else:
                rebuilt_entries.append((rs_name, target))
        if not changed:
            return self
        bound = Pipeline(
            cx,
            name=self.name,
            inputs=self.inputs,
            outputs={rs_name: tgt for rs_name, tgt in rebuilt_entries},
            fn=self._fn,
            steps=self._steps,
            refusals=self.refusals,
            description=self.description,
            rationale=self.rationale,
            capture_contract=self._explicit_capture_contract,
            update_claim_type_evidence=self._update_claim_type_evidence,
            hard_caps=self._hard_caps,
            decoding_limits=self._decoding_limits,
        )
        bound._bound_fn_source = self._bound_fn_source
        bound._last_tested_source = self._last_tested_source
        bound._bound_step_sources = dict(self._bound_step_sources)
        bound._last_tested_step_sources = dict(self._last_tested_step_sources)
        bound._description_origin = self._description_origin
        bound._outputs_origin = self._outputs_origin
        return bound

    @property
    def coordinate(self) -> AcceptedCoordinate:
        """The single accepted coordinate this pipeline pins its reads and checks against."""

        return cast(AcceptedCoordinate, self._coordinate)

    def _pinned_reader(self) -> Cruxible:
        return cast("Cruxible", self._cx.at(self._coordinate))

    def _fetch_proof(self, reader: Cruxible, ref: str) -> Mapping[str, Any] | None:
        try:
            res = reader._get(ref, "proof", None, None)
        except Exception:
            return None
        return res.proof if isinstance(res.proof, Mapping) else None

    def _resolve_contract_version(
        self,
        reader: Cruxible,
        contract_name: str,
        fields: Mapping[str, str],
    ) -> tuple[int, bool]:
        """Return ``(version, should_author)`` for an owned synthesized Contract."""

        version = 1
        while True:
            proof = self._fetch_proof(reader, f"Contract:{contract_name}@{version}")
            if proof is None:
                return version, True
            env = proof.get("envelope")
            if isinstance(env, Mapping):
                try:
                    existing = Contract.model_validate(env)
                except Exception:
                    existing = None
                if existing is not None and _contracts_equal(existing, fields):
                    return version, False
            version += 1

    def _resolve_capability_version(
        self,
        reader: Cruxible,
        capability_name: str,
        *,
        in_ref: str,
        out_ref: str,
        description: str,
    ) -> tuple[int, bool]:
        """Return ``(version, should_author)`` for the pipeline's pure Capability."""

        version = 1
        while True:
            proof = self._fetch_proof(reader, f"Capability:{capability_name}@{version}")
            if proof is None:
                return version, True
            env = proof.get("envelope")
            if isinstance(env, Mapping):
                try:
                    existing = Capability.model_validate(env)
                except Exception:
                    existing = None
                if (
                    existing is not None
                    and existing.effect == "pure"
                    and existing.in_.spelling == in_ref
                    and existing.out.spelling == out_ref
                    and existing.description == description
                ):
                    return version, False
            version += 1

    def _resolve_derived_capture_contract(
        self,
        reader: Cruxible,
        *,
        layout: dict[str, Any] | None,
        base_name_override: str | None = None,
    ) -> tuple[str, CaptureContractInputRecord | None]:
        """Resolve derived CaptureContract name, allocating a fresh name on incompatible layout."""

        base_name = base_name_override or self._explicit_capture_contract or f"{self.name}.derived"
        explicit_lock = base_name_override is None and self._explicit_capture_contract is not None
        decoding = {"format": "json", "limits": dict(self._decoding_limits)}
        ordinal = 1
        while True:
            candidate_name = base_name if ordinal == 1 else f"{base_name}.v{ordinal}"
            record_payload: dict[str, Any] = {
                "name": candidate_name,
                "shape": "procedure_output",
                "grade": "derived",
                "decoding": decoding,
            }
            if layout is not None:
                record_payload["layout"] = layout
            record = CaptureContractInputRecord.model_validate(record_payload)
            desired_cc = lower_capture_contract_input(record, predecessor=None)
            proof = self._fetch_proof(reader, f"CaptureContract:{candidate_name}")
            if proof is None:
                return candidate_name, record
            env = proof.get("envelope")
            if isinstance(env, Mapping):
                try:
                    existing = _CAPTURE_CONTRACT_ADAPTER.validate_python(env)
                except Exception:
                    existing = None
                if existing is not None and _capture_contracts_equal(existing, desired_cc):
                    return candidate_name, None
            if explicit_lock:
                raise PipelineError(
                    f"pipeline {self.name!r}: CaptureContract {candidate_name!r} already exists "
                    "with an incompatible shape, grade, decoding, or layout; pick a new "
                    "capture_contract= name or omit capture_contract= for automatic succession"
                )
            ordinal += 1

    def _resolve_file_input_capture_contract(
        self,
        reader: Cruxible,
        *,
        cc_name: str,
        derived_cc_name: str,
    ) -> CaptureContractInputRecord | None:
        """Validate an existing ``file_input`` CaptureContract or synthesize a default one."""

        if cc_name == derived_cc_name:
            raise PipelineError(
                f"pipeline {self.name!r}: file_input CaptureContract {cc_name!r} collides "
                "with the pipeline's derived output CaptureContract"
            )
        try:
            record = CaptureContractInputRecord(
                name=cc_name,
                shape="foreign_span",
                grade="observed",
            )
        except ValidationError as exc:
            raise PipelineError(
                f"pipeline {self.name!r}: invalid file_input CaptureContract name "
                f"{cc_name!r}: {exc}"
            ) from exc
        from cruxible_client._error_base import CoreError

        try:
            res = reader._get(f"CaptureContract:{cc_name}", "proof", None, None)  # noqa: SLF001
        except CoreError as exc:
            if getattr(exc, "error_code", None) == "cruxible.get.ref_not_found":
                return record
            raise
        proof = res.proof if isinstance(res.proof, Mapping) else None
        if proof is None:
            raise PipelineError(
                f"pipeline {self.name!r}: CaptureContract {cc_name!r} proof response was empty"
            )
        env = proof.get("envelope")
        if not isinstance(env, Mapping):
            raise PipelineError(
                f"pipeline {self.name!r}: CaptureContract {cc_name!r} proof has no envelope"
            )
        try:
            existing = _CAPTURE_CONTRACT_ADAPTER.validate_python(env)
        except Exception as exc:
            raise PipelineError(
                f"pipeline {self.name!r}: CaptureContract {cc_name!r} could not be parsed: {exc}"
            ) from exc
        _validate_file_input_capture_contract(self.name, cc_name, existing)
        return None

    def _synthesize(
        self,
        *,
        pending_definitions: Sequence[WriteDefinitionInput] = (),
        strict_drift: bool = False,
    ) -> _SynthesizedMembers:
        if (
            not pending_definitions
            and self._cached_synth is not None
            and (not strict_drift or self._cached_synth_strict)
        ):
            return self._cached_synth

        if self._cx is None or self._coordinate is None:
            raise PipelineError(
                f"pipeline {self.name!r}: client-free Pipeline must be bound to a Cruxible "
                "client via pipe.plan(cx, ...) or tx.stage(pipe, ...) before synthesis."
            )

        pending_cts: dict[str, ClaimType] = {}
        pending_retired_cts: set[str] = set()
        pending_ccs: dict[str, CaptureContractAny] = {}
        for defn in pending_definitions:
            if isinstance(defn, ClaimTypeInput):
                if defn.claim_type.lifecycle.state == "live":
                    pending_cts[defn.claim_type.predicate] = defn.claim_type
                    pending_retired_cts.discard(defn.claim_type.predicate)
                else:
                    pending_cts.pop(defn.claim_type.predicate, None)
                    pending_retired_cts.add(defn.claim_type.predicate)
            elif isinstance(defn, ClaimTypeSuccessionInput):
                if defn.successor.lifecycle.state == "live":
                    pending_cts[defn.successor.predicate] = defn.successor
                    pending_retired_cts.discard(defn.successor.predicate)
                else:
                    pending_cts.pop(defn.successor.predicate, None)
                    pending_retired_cts.add(defn.successor.predicate)
            elif isinstance(defn, CaptureContractInput):
                raw_cc = defn.capture_contract
                if isinstance(raw_cc, CaptureContractInputRecord):
                    pending_ccs[raw_cc.name] = lower_capture_contract_input(
                        raw_cc, predecessor=None
                    )
                else:
                    pending_ccs[raw_cc.identity.name] = raw_cc

        def _effective_claim_type(reader_obj: Cruxible, predicate: str) -> ClaimType | None:
            if predicate in pending_retired_cts:
                return None
            if predicate in pending_cts:
                return pending_cts[predicate]
            ct_proof = self._fetch_proof(reader_obj, f"ClaimType:{predicate}")
            ct_env = ct_proof.get("envelope") if isinstance(ct_proof, Mapping) else None
            if not isinstance(ct_env, Mapping):
                return None
            loaded_ct = ClaimType.model_validate(ct_env)
            return loaded_ct if loaded_ct.lifecycle.state == "live" else None

        reader = self._pinned_reader()
        created: list[str] = []
        reused: list[str] = []
        revised: list[str] = []
        contracts_to_author: list[tuple[str, int, dict[str, str], str | None]] = []

        # 1. Row Contracts (non-key emitted fields only) + derived CaptureContract layout.
        record_set_entries: list[tuple[str, str]] = []
        layout_records: dict[str, Any] = {}

        for rec_name, target in self.outputs:
            row_fields = {f.row_field: _row_field_spelling(f) for f in target.fields}
            row_contract_name = f"{self.name}.{rec_name}.row"
            row_ver, should_author = self._resolve_contract_version(
                reader, row_contract_name, row_fields
            )
            row_ref = f"{row_contract_name}@{row_ver}"
            record_set_entries.append((rec_name, row_ref))
            if should_author:
                contracts_to_author.append(
                    (
                        row_contract_name,
                        row_ver,
                        row_fields,
                        f"Row contract for pipeline {self.name} target {target.subject_kind}.",
                    )
                )
                created.append(f"Contract:{row_ref}")
            else:
                reused.append(f"Contract:{row_ref}")
            layout_records[rec_name] = {
                "at": f"/{rec_name}/*",
                "row": row_ref,
                "key": {
                    kp.name: {"at": kp.source_field, "type": kp.value_type}
                    for kp in target.key_parts
                },
                "fields": {f.row_field: {"at": f.row_field} for f in target.fields},
            }

        # 2. Derived CaptureContract(s) (grade="derived", shape="procedure_output").
        outputs_by_step: dict[str, list[tuple[str, PipelineTarget]]] = {}
        step_cc_names: dict[str, str] = {}
        step_ccs_to_author: list[CaptureContractInputRecord] = []
        cc_to_author: CaptureContractInputRecord | None = None
        if self._steps is not None:
            for rec_name, target in self.outputs:
                assert target.from_step is not None
                outputs_by_step.setdefault(target.from_step, []).append((rec_name, target))
            emitting_steps = [s for s in self._step_order if s in outputs_by_step]
            for s in self._step_order:
                if s in outputs_by_step:
                    s_layout = {
                        "records": {
                            rec_name: layout_records[rec_name] for rec_name, _ in outputs_by_step[s]
                        }
                    }
                    base_override = (
                        None
                        if len(emitting_steps) == 1
                        else f"{self._explicit_capture_contract or f'{self.name}.derived'}.{s}"
                    )
                    s_cc_name, s_cc_rec = self._resolve_derived_capture_contract(
                        reader,
                        layout=s_layout,
                        base_name_override=base_override,
                    )
                else:
                    s_cc_name, s_cc_rec = self._resolve_derived_capture_contract(
                        reader,
                        layout=None,
                        base_name_override=f"{self.name}.step.{s}",
                    )
                step_cc_names[s] = s_cc_name
                if s_cc_rec is not None:
                    step_ccs_to_author.append(s_cc_rec)
                    created.append(f"CaptureContract:{s_cc_name}")
                else:
                    reused.append(f"CaptureContract:{s_cc_name}")
            derived_cc_name = step_cc_names[emitting_steps[-1]]
            all_derived_cc_names = set(step_cc_names.values())
        else:
            derived_cc_name, cc_to_author = self._resolve_derived_capture_contract(
                reader, layout={"records": layout_records}
            )
            if cc_to_author is not None:
                created.append(f"CaptureContract:{derived_cc_name}")
            else:
                reused.append(f"CaptureContract:{derived_cc_name}")
            all_derived_cc_names = {derived_cc_name}

        # 3. Resolve input shapes & Procedure params / input / slot wiring.
        proc_input_fields: dict[str, str] = {}
        proc_param_fields: dict[str, str] = {}
        reduce_in_fields: dict[str, str] = {}
        slots: dict[str, dict[str, str]] = {}
        list_reads: dict[str, int] = {}
        optional_files: list[str] = []
        needs_workspace_file = False
        file_step_specs: list[tuple[str, str, str | None, str | None, str, str, str | None]] = []
        # (step_name, input_field_name, path_param, literal_path, logical_source, cc, workspace)
        source_step_specs: list[
            tuple[
                str,
                str,
                str,
                Literal["workspace", "snapshot", "remote"],
                str,
                str,
                dict[str, object],
            ]
        ] = []
        direct_capture_inputs: list[tuple[str, str]] = []  # (input_field_name, proc_param)
        state_step_specs: list[tuple[StatePipelineInput, str | None, str | None]] = []
        query_definitions_to_author: list[QueryDefinitionSpec] = []
        first_query_state_name: str | None = None
        max_read_rows = (
            self._hard_caps.read_rows
            if self._hard_caps is not None and self._hard_caps.read_rows is not None
            else 10_000
        )

        used_path_params: set[str] = set()
        seen_file_ccs: set[str] = set()
        input_ccs_to_author: list[CaptureContractInputRecord] = []
        source_bindings_meta: list[dict[str, object]] = []
        direct_source_rules_meta: dict[str, dict[str, object]] = {}
        for inp in self.inputs:
            if isinstance(inp, FilePipelineInput):
                if inp.optional or inp.glob is not None:
                    list_reads[inp.name] = 1 if inp.optional else inp.max_files
                    if inp.optional:
                        optional_files.append(inp.name)
                else:
                    needs_workspace_file = True
                cc_clean = inp.capture_contract.removeprefix("CaptureContract:")
                if cc_clean not in seen_file_ccs:
                    seen_file_ccs.add(cc_clean)
                    if cc_clean in pending_ccs:
                        _validate_file_input_capture_contract(
                            self.name, cc_clean, pending_ccs[cc_clean]
                        )
                        reused.append(f"CaptureContract:{cc_clean}")
                    else:
                        if cc_clean in all_derived_cc_names:
                            raise PipelineError(
                                f"pipeline {self.name!r}: file_input CaptureContract {cc_clean!r} "
                                "collides with the pipeline's derived output CaptureContract"
                            )
                        input_cc_rec = self._resolve_file_input_capture_contract(
                            reader,
                            cc_name=cc_clean,
                            derived_cc_name=derived_cc_name,
                        )
                        if input_cc_rec is not None:
                            input_ccs_to_author.append(input_cc_rec)
                            created.append(f"CaptureContract:{cc_clean}")
                        else:
                            reused.append(f"CaptureContract:{cc_clean}")
                reduce_in_fields[inp.name] = f"capture<{cc_clean}>"
                if inp.name in list_reads:
                    # The builtin result Contract bounds the list independently of the read cap.
                    reduce_in_fields[inp.name] = (
                        f"list<capture<{cc_clean}>>{{max_items: {MAX_WORKSPACE_GLOB_FILES}}}"
                    )
                path_or_glob = inp.glob if inp.glob is not None else inp.path
                if path_or_glob is None:
                    param_name = inp.path_param
                    if param_name in used_path_params or param_name in proc_param_fields:
                        param_name = f"{inp.name}_path"
                    used_path_params.add(param_name)
                    proc_param_fields[param_name] = "string{min_len: 1, max_len: 1024}"
                    file_step_specs.append(
                        (
                            f"fetch_{inp.name}",
                            inp.name,
                            param_name,
                            None,
                            inp.logical_source,
                            cc_clean,
                            inp.workspace,
                        )
                    )
                else:
                    file_step_specs.append(
                        (
                            f"fetch_{inp.name}",
                            inp.name,
                            None,
                            path_or_glob,
                            inp.logical_source,
                            cc_clean,
                            inp.workspace,
                        )
                    )
            elif isinstance(inp, SourcePipelineInput):
                cc_clean = inp.capture_contract.removeprefix("CaptureContract:")
                if cc_clean in pending_ccs:
                    src_cc = pending_ccs[cc_clean]
                else:
                    cc_proof = self._fetch_proof(reader, f"CaptureContract:{cc_clean}")
                    cc_env = cc_proof.get("envelope") if isinstance(cc_proof, Mapping) else None
                    if not isinstance(cc_env, Mapping):
                        raise PipelineError(
                            f"pipeline {self.name!r}: CaptureContract {cc_clean!r} "
                            "is not accepted at this coordinate"
                        )
                    src_cc = _CAPTURE_CONTRACT_ADAPTER.validate_python(cc_env)
                if src_cc.lifecycle.state != "live":
                    raise PipelineError(
                        f"pipeline {self.name!r}: CaptureContract {cc_clean!r} is retired"
                    )
                if capture_retention_policy(src_cc).body_retention == "never_materialize":
                    raise PipelineError(
                        f"pipeline {self.name!r}: CaptureContract {cc_clean!r} declares "
                        "body_retention='never_materialize' and cannot supply bytes to a reducer"
                    )
                if src_cc.epistemic_grade == "derived":
                    raise PipelineError(
                        f"pipeline {self.name!r}: CaptureContract {cc_clean!r} declares "
                        "epistemic_grade='derived'; source_input requires an observed "
                        "CaptureContract so derived Claims come only from pure reducers"
                    )
                reduce_in_fields[inp.name] = f"capture<{cc_clean}>"
                rule_meta: dict[str, object] = {}
                if inp.max_age is not None:
                    rule_meta["max_age"] = inp.max_age
                if inp.on_stale is not None:
                    rule_meta["on_stale"] = inp.on_stale
                if inp.on_unavailable is not None:
                    rule_meta["on_unavailable"] = inp.on_unavailable
                if inp.on_oversized is not None:
                    rule_meta["on_oversized"] = inp.on_oversized
                if inp.origins is not None:
                    rule_meta["origins"] = list(inp.origins)
                if inp.source_id is not None:
                    src_proof = self._fetch_proof(reader, f"Source:{inp.source_id}")
                    src_env = src_proof.get("envelope") if isinstance(src_proof, Mapping) else None
                    if not isinstance(src_env, Mapping):
                        raise PipelineError(
                            f"pipeline {self.name!r}: SourceRegistration {inp.source_id!r} "
                            "is not accepted at this coordinate"
                        )
                    src_reg = SourceRegistration.model_validate(src_env)
                    if src_reg.lifecycle.state != "live":
                        raise PipelineError(
                            f"pipeline {self.name!r}: SourceRegistration {inp.source_id!r} "
                            "is retired; bind a live SourceRegistration"
                        )
                    logical = inp.logical_source or inp.source_id
                    step_name = f"fetch_{inp.name}"
                    if isinstance(src_reg.spec, WorkspaceSourceSpec):
                        workspace_selector = inp.workspace
                        if (
                            workspace_selector is None
                            and src_reg.spec.root != WORKSPACE_ROOT_DEFAULT
                        ):
                            from cruxible_client.authoring.source_file import (
                                load_local_root_aliases,
                            )

                            aliases = (
                                load_local_root_aliases(self._cx._workspace)
                                if self._cx._workspace is not None
                                else {}
                            )
                            mapped_dir = aliases.get(src_reg.spec.root)
                            if mapped_dir is None or not mapped_dir.name:
                                raise PipelineError(
                                    f"pipeline {self.name!r}: SourceRegistration {inp.source_id!r} "
                                    f"targets non-default workspace root {src_reg.spec.root!r}, "
                                    "which cannot be resolved faithfully; map that root alias "
                                    "locally or pass workspace='<authorized_root_name>' on "
                                    "source_input(...)"
                                )
                            canonical_mapped = mapped_dir.resolve()
                            daemon_workspace_path: str | None = None
                            try:
                                reg = self._cx._client.host_workspace_registration(
                                    self._cx._instance_id
                                )
                                daemon_workspace_path = reg.workspace_path
                            except Exception:
                                daemon_workspace_path = None
                            if (
                                daemon_workspace_path is None
                                or Path(daemon_workspace_path).resolve() != canonical_mapped
                            ):
                                raise PipelineError(
                                    f"pipeline {self.name!r}: SourceRegistration {inp.source_id!r} "
                                    f"targets non-default workspace root {src_reg.spec.root!r} "
                                    f"(local alias -> {canonical_mapped}), which could not be "
                                    "verified as the daemon's authorized workspace root for "
                                    f"selector {mapped_dir.name!r}; pass an explicit "
                                    "workspace='<authorized_root_name>' on source_input(...)"
                                )
                            workspace_selector = mapped_dir.name
                        needs_workspace_file = True
                        file_step_specs.append(
                            (
                                step_name,
                                inp.name,
                                None,
                                src_reg.spec.path,
                                logical,
                                cc_clean,
                                workspace_selector,
                            )
                        )
                        source_bindings_meta.append(
                            {
                                "source_id": inp.source_id,
                                "source_class": "workspace",
                                "output_key": f"{step_name}.capture",
                                "logical_source": logical,
                                "workspace_root": src_reg.spec.root,
                                "workspace_path": src_reg.spec.path,
                                **rule_meta,
                            }
                        )
                    elif isinstance(src_reg.spec, SnapshotSourceSpec | RemoteSourceSpec):
                        # Non-workspace governed SourceRegistration: bound natively via
                        # ReadNode(source_id=...) into landed_capture_inputs at admission;
                        # never allocates a fake workspace.file@1 slot or sentinel path.
                        source_step_specs.append(
                            (
                                step_name,
                                inp.name,
                                inp.source_id,
                                src_reg.source_class,
                                logical,
                                cc_clean,
                                dict(rule_meta),
                            )
                        )
                    else:
                        raise PipelineError(
                            f"pipeline {self.name!r}: unsupported SourceRegistration class "
                            f"{src_reg.source_class!r}"
                        )
                else:
                    param_name = inp.param or inp.name
                    if param_name in proc_input_fields:
                        raise PipelineError(
                            f"pipeline {self.name!r}: duplicate input parameter {param_name!r}"
                        )
                    proc_input_fields[param_name] = f"capture<{cc_clean}>"
                    direct_capture_inputs.append((inp.name, param_name))
                    if rule_meta:
                        direct_source_rules_meta[param_name] = dict(rule_meta)
            else:
                assert isinstance(inp, StatePipelineInput)
                if inp.model is not None:
                    model_cls = inp.model
                    model_kind = model_cls.subject_kind()
                    model_fields = model_cls.subject_fields()
                    selected_names = (
                        inp.fields if inp.fields is not None else tuple(model_fields.keys())
                    )
                    if "subject_id" in selected_names:
                        raise PipelineError(
                            f"pipeline {self.name!r}: state_input {inp.name!r} model "
                            f"{model_cls.__name__} declares a field named 'subject_id', which "
                            "collides with the projected Subject identity column"
                        )
                    state_row_fields: dict[str, str] = {"subject_id": "string"}
                    proj_fields: list[QueryProjectionField] = [
                        QueryProjectionField(
                            name="subject_id",
                            value=QuerySubjectFieldRef(binding="s", field="subject_id"),
                        )
                    ]
                    if strict_drift:
                        in_sk, in_cts = _fetch_kind_and_types(
                            self._cx,
                            model_kind,
                            coordinate=self._coordinate,
                            pending_definitions=pending_definitions,
                        )
                        validate_model_vs_effective_schema_drift(
                            model_cls,
                            sk_info=in_sk,
                            claim_types=in_cts,
                            target_predicates=tuple(
                                model_fields[fn_name].predicate for fn_name in selected_names
                            ),
                            label=f"pipeline {self.name!r} state_input {inp.name!r}",
                        )
                    for fname in selected_names:
                        finfo = model_fields[fname]
                        ct = _effective_claim_type(reader, finfo.predicate)
                        if ct is None or model_kind not in ct.allowed_subject_kinds:
                            raise PipelineError(
                                f"pipeline {self.name!r}: state_input {inp.name!r} ClaimType "
                                f"{finfo.predicate!r} is not accepted or staged for kind "
                                f"{model_kind!r} at this coordinate "
                                f"(stage tx.schema({model_cls.__name__}) in this transaction)"
                            )
                        state_row_fields[fname] = _query_row_field_spelling(ct)
                        proj_fields.append(
                            QueryProjectionField(
                                name=fname,
                                value=QueryClaimValueRef(binding="s", predicate=finfo.predicate),
                            )
                        )
                    proj_fields.sort(key=lambda pf: pf.name.encode("utf-8"))

                    state_row_name = f"{self.name}.state.{inp.name}.row"
                    state_row_ver, state_row_author = self._resolve_contract_version(
                        reader, state_row_name, state_row_fields
                    )
                    state_row_ref = f"{state_row_name}@{state_row_ver}"
                    if state_row_author:
                        contracts_to_author.append(
                            (
                                state_row_name,
                                state_row_ver,
                                state_row_fields,
                                f"Row contract for state_input {inp.name} of {self.name}.",
                            )
                        )
                        created.append(f"Contract:{state_row_ref}")
                    else:
                        reused.append(f"Contract:{state_row_ref}")

                    q_name = f"{self.name}.state.{inp.name}"
                    row_limit = inp.all if inp.all is not None else max_read_rows
                    uses_subject_filter = inp.subject is not None or inp.subject_param is not None
                    if inp.subject is not None:
                        _check_state_input_subject(
                            inp.subject, name=inp.name, subject_kind=model_kind
                        )
                    q_entry = QueryEntry(
                        binding="s",
                        subject_kinds=(model_kind,),
                        subject_id=(
                            QueryParameterRef(parameter="subject_id")
                            if uses_subject_filter
                            else None
                        ),
                        live_subjects_only=True,
                    )
                    q_params = (
                        (
                            QueryParameterDeclaration(
                                name="subject_id", value_type="string", required=True
                            ),
                        )
                        if uses_subject_filter
                        else ()
                    )
                    q_spec = QueryDefinitionSpec(
                        identity=ArtifactIdentity(kind="QueryDefinition", name=q_name),
                        description=(
                            inp.description
                            or (
                                f"Synthesized state read for {inp.name} ({model_kind}) "
                                f"of {self.name}."
                            )
                        ),
                        entry=q_entry,
                        result_binding="s",
                        result_shape="subject",
                        result_cardinality="many",
                        dedupe="subject",
                        projection=QueryProjection(fields=tuple(proj_fields)),
                        orderings=(
                            QueryOrdering(
                                key=QuerySubjectFieldRef(binding="s", field="subject_id"),
                                direction="ascending",
                                value_type="string",
                            ),
                        ),
                        parameters=q_params,
                        row_contract=parse_contract_ref(state_row_ref),
                        evaluation_policy=QueryEvaluationPolicy(
                            visible_verdicts=("supported",),
                            visible_currency=("current",),
                            conflict_behavior="surface_conflicts",
                        ),
                        default_budgets=QueryBudgets(
                            max_results=row_limit,
                            max_traversal_depth=0,
                        ),
                        maximum_budgets=QueryBudgets(
                            max_results=max(row_limit, 2000),
                            max_traversal_depth=0,
                        ),
                    )
                    existing_q_proof = self._fetch_proof(reader, f"QueryDefinition:{q_name}")
                    existing_q_env = (
                        existing_q_proof.get("envelope")
                        if isinstance(existing_q_proof, Mapping)
                        else None
                    )
                    existing_q: QueryDefinition | None = (
                        QueryDefinition.model_validate(existing_q_env)
                        if isinstance(existing_q_env, Mapping)
                        else None
                    )
                    reuse_query = False
                    if (
                        existing_q is not None
                        and not state_row_author
                        and existing_q.lifecycle.state == "live"
                        and _query_definition_matches(
                            existing_q,
                            q_spec,
                            row_contract_name=state_row_name,
                            row_contract_version=state_row_ver,
                        )
                    ):
                        reuse_query = True
                    if reuse_query:
                        reused.append(f"QueryDefinition:{q_name}")
                    else:
                        if existing_q is not None and existing_q.lifecycle.state == "live":
                            q_spec = q_spec.model_copy(
                                update={
                                    "lifecycle": ArtifactLifecycle(
                                        predecessor_digest=query_definition_digest(
                                            existing_q
                                        ).tagged
                                    )
                                }
                            )
                        query_definitions_to_author.append(q_spec)
                        if existing_q is not None:
                            revised.append(f"QueryDefinition:{q_name}")
                        else:
                            created.append(f"QueryDefinition:{q_name}")

                    reduce_in_fields[inp.name] = f"list<{state_row_ref}>{{max_items: {row_limit}}}"
                    if first_query_state_name is None:
                        first_query_state_name = inp.name
                    subj_param: str | None = None
                    if inp.subject_param is not None:
                        subj_param = inp.subject_param
                        if subj_param not in proc_param_fields:
                            proc_param_fields[subj_param] = "string{min_len: 1, max_len: 256}"
                    state_step_specs.append((inp, subj_param, q_name))
                elif inp.query is not None:
                    q_name = inp.query.removeprefix("QueryDefinition:")
                    q_proof = self._fetch_proof(reader, f"QueryDefinition:{q_name}")
                    q_env = q_proof.get("envelope") if isinstance(q_proof, Mapping) else None
                    if not isinstance(q_env, Mapping):
                        raise PipelineError(
                            f"pipeline {self.name!r}: QueryDefinition {q_name!r} "
                            "is not accepted at this coordinate"
                        )
                    row_contract = _query_row_contract(q_env)
                    if row_contract is None:
                        raise PipelineError(
                            f"pipeline {self.name!r}: QueryDefinition {q_name!r} pins no "
                            "row_contract; pin a row_contract on the QueryDefinition so its "
                            "rows have a governed Contract shape for the reducer"
                        )
                    reduce_in_fields[inp.name] = (
                        f"list<{row_contract.spelling}>{{max_items: {max_read_rows}}}"
                    )
                    if first_query_state_name is None:
                        first_query_state_name = inp.name
                    state_step_specs.append((inp, None, None))
                else:
                    assert inp.claim_type is not None
                    ct_name = inp.claim_type.removeprefix("ClaimType:")
                    ct = _effective_claim_type(reader, ct_name)
                    if ct is None:
                        raise PipelineError(
                            f"pipeline {self.name!r}: ClaimType {ct_name!r} "
                            "is not accepted or staged at this coordinate"
                        )
                    resolved_sk = inp.subject_kind or (
                        ct.allowed_subject_kinds[0] if len(ct.allowed_subject_kinds) == 1 else None
                    )
                    if resolved_sk is None or resolved_sk not in ct.allowed_subject_kinds:
                        raise PipelineError(
                            f"pipeline {self.name!r}: state_input {inp.name!r} requires "
                            f"subject_kind in {ct.allowed_subject_kinds!r}"
                        )
                    val_spelling = render_type(ct.structure.value)
                    subj_spelling = (
                        f"subject<{', '.join(ct.structure.allowed_subject_kinds)}>"
                        if ct.structure.allowed_subject_kinds
                        else "subject"
                    )
                    claim_view_fields = {
                        "value": f"{val_spelling}?",
                        "claim_id": "string",
                        "revision": "string",
                        "subject": subj_spelling,
                        "predicate": "string",
                        "qualifier": "string?",
                        "role": "string",
                        "object_kind": "string",
                        "lifecycle_state": "string",
                        "captures": "list<string>{max_items: 1000000}",
                        "verdict": "string",
                        "currency": "string",
                        "identity": "string",
                        "artifact_digest": "string",
                        "statement_digest": "string",
                        "path": "string",
                    }
                    state_contract_name = f"{self.name}.state.{inp.name}"
                    state_ver, state_author = self._resolve_contract_version(
                        reader, state_contract_name, claim_view_fields
                    )
                    state_ref = f"{state_contract_name}@{state_ver}"
                    if state_author:
                        contracts_to_author.append(
                            (
                                state_contract_name,
                                state_ver,
                                claim_view_fields,
                                f"Claim view contract for state_input {inp.name} of {self.name}.",
                            )
                        )
                        created.append(f"Contract:{state_ref}")
                    else:
                        reused.append(f"Contract:{state_ref}")
                    if inp.all is None:
                        reduce_in_fields[inp.name] = state_ref
                    else:
                        reduce_in_fields[inp.name] = f"list<{state_ref}>{{max_items: {inp.all}}}"
                    claim_subj_param: str | None = None
                    if inp.subject is None:
                        claim_subj_param = inp.subject_param or f"{inp.name}_subject"
                        if claim_subj_param not in proc_param_fields:
                            proc_param_fields[claim_subj_param] = "string{min_len: 1, max_len: 256}"
                    else:
                        _check_state_input_subject(
                            inp.subject, name=inp.name, subject_kind=resolved_sk
                        )
                    state_step_specs.append((inp, claim_subj_param, resolved_sk))

        state_only = not file_step_specs and not direct_capture_inputs and not source_step_specs
        capture_input_names = {
            inp.name
            for inp in self.inputs
            if isinstance(inp, (FilePipelineInput, SourcePipelineInput))
        }
        optional_files_set = set(optional_files)
        observed_at_field: str | None = None
        if self._steps is None and (state_only or list_reads):
            candidate_obs = "cruxible_observed_at"
            obs_suffix = 2
            while candidate_obs in reduce_in_fields:
                candidate_obs = f"cruxible_observed_at_{obs_suffix}"
                obs_suffix += 1
            observed_at_field = candidate_obs
            if first_query_state_name is not None:
                reduce_in_fields[observed_at_field] = "string{min_len: 1, max_len: 64}"
            else:
                reduce_in_fields[observed_at_field] = "string{min_len: 1, max_len: 64}?"

        if list_reads:
            slots["read_files"] = {"capability": f"{WORKSPACE_FILES_OPERATION}@1"}
        if needs_workspace_file:
            slots["read_file"] = {"capability": f"{WORKSPACE_FILE_OPERATION}@1"}

        # 4. In / Out wrapper Contracts + optional Refusal Contract + pure Capability(s).
        hold_name = f"{self.name}.hold"
        hold_ver, hold_author = self._resolve_contract_version(
            reader, hold_name, PIPELINE_HOLD_FIELDS
        )
        hold_ref = f"{hold_name}@{hold_ver}"
        if hold_author:
            contracts_to_author.append((hold_name, hold_ver, PIPELINE_HOLD_FIELDS, "Held item."))
            created.append(f"Contract:{hold_ref}")
        else:
            reused.append(f"Contract:{hold_ref}")

        refusal_ref: str | None = None
        if self.refusals:
            codes_enum = "enum[" + ", ".join(r.code for r in self.refusals) + "]"
            refusal_fields: dict[str, str] = {
                "code": f"{codes_enum}?",
                "reason": "string{max_len: 1024}?",
                "affected_identities": "list<string{max_len: 256}>{max_items: 256}?",
                "repair": "string{max_len: 1024}?",
            }
            refusal_name = f"{self.name}.refusal"
            refusal_ver, refusal_author = self._resolve_contract_version(
                reader, refusal_name, refusal_fields
            )
            refusal_ref = f"{refusal_name}@{refusal_ver}"
            if refusal_author:
                contracts_to_author.append(
                    (
                        refusal_name,
                        refusal_ver,
                        refusal_fields,
                        f"Declared domain refusal detail contract for pipeline {self.name}.",
                    )
                )
                created.append(f"Contract:{refusal_ref}")
            else:
                reused.append(f"Contract:{refusal_ref}")

        step_specs: list[_SynthesizedStepInfo] = []
        extra_capabilities_to_author: list[tuple[str, int, str, str, str]] = []
        capability_to_author: tuple[str, int, str, str, str] | None = None

        if self._steps is not None:
            step_caps_authored: list[tuple[str, int, str, str, str]] = []
            for s in self._step_order:
                s_spec = self._steps[s]
                s_wirings = self._step_wirings[s]
                s_in_fields: dict[str, str] = {}
                s_cap_params: list[str] = []
                s_step_cap_inputs: list[tuple[str, str | None]] = []
                s_opt_files: list[str] = []
                for p_name, up_name in s_wirings:
                    if up_name in self._steps:
                        s_in_fields[p_name] = f"capture<{step_cc_names[up_name]}>"
                        s_cap_params.append(p_name)
                        if up_name not in outputs_by_step:
                            s_step_cap_inputs.append((p_name, "value"))
                        elif len(outputs_by_step[up_name]) == 1:
                            s_step_cap_inputs.append((p_name, outputs_by_step[up_name][0][0]))
                        else:
                            s_step_cap_inputs.append((p_name, None))
                    else:
                        s_in_fields[p_name] = reduce_in_fields[up_name]
                        if up_name in capture_input_names:
                            s_cap_params.append(p_name)
                        if up_name in optional_files_set:
                            s_opt_files.append(p_name)

                s_has_guaranteed_cap = any(
                    (up_name in self._steps)
                    or (up_name in capture_input_names and up_name not in list_reads)
                    for _, up_name in s_wirings
                )
                s_obs_field: str | None = None
                if not s_has_guaranteed_cap:
                    candidate_obs = "cruxible_observed_at"
                    obs_suffix = 2
                    while candidate_obs in s_in_fields:
                        candidate_obs = f"cruxible_observed_at_{obs_suffix}"
                        obs_suffix += 1
                    s_obs_field = candidate_obs
                    if first_query_state_name is not None:
                        s_in_fields[s_obs_field] = "string{min_len: 1, max_len: 64}"
                    else:
                        s_in_fields[s_obs_field] = "string{min_len: 1, max_len: 64}?"

                s_in_name = f"{self.name}.step.{s}.in"
                s_in_ver, s_in_author = self._resolve_contract_version(
                    reader, s_in_name, s_in_fields
                )
                s_in_ref = f"{s_in_name}@{s_in_ver}"
                if s_in_author:
                    contracts_to_author.append(
                        (
                            s_in_name,
                            s_in_ver,
                            s_in_fields,
                            f"Input contract for pipeline {self.name} step {s}.",
                        )
                    )
                    created.append(f"Contract:{s_in_ref}")
                else:
                    reused.append(f"Contract:{s_in_ref}")

                s_is_emitting = s in outputs_by_step
                s_out_fields: dict[str, str] = {"reduced": f"capture<{step_cc_names[s]}>"}
                if s_is_emitting:
                    s_out_fields["holds"] = f"list<{hold_ref}>{{max_items: {PIPELINE_HOLD_LIMIT}}}?"
                s_out_name = f"{self.name}.step.{s}.out"
                s_out_ver, s_out_author = self._resolve_contract_version(
                    reader, s_out_name, s_out_fields
                )
                s_out_ref = f"{s_out_name}@{s_out_ver}"
                if s_out_author:
                    contracts_to_author.append(
                        (
                            s_out_name,
                            s_out_ver,
                            s_out_fields,
                            f"Output contract for pipeline {self.name} step {s}.",
                        )
                    )
                    created.append(f"Contract:{s_out_ref}")
                else:
                    reused.append(f"Contract:{s_out_ref}")

                s_cap_name = f"{self.name}.{s}"
                s_cap_desc = (
                    s_spec.description or f"Pure reducer step {s} for pipeline {self.name}."
                )
                s_cap_ver, s_cap_author = self._resolve_capability_version(
                    reader,
                    s_cap_name,
                    in_ref=s_in_ref,
                    out_ref=s_out_ref,
                    description=s_cap_desc,
                )
                s_cap_ref = f"{s_cap_name}@{s_cap_ver}"
                if s_cap_author:
                    step_caps_authored.append(
                        (s_cap_name, s_cap_ver, s_cap_desc, s_in_ref, s_out_ref)
                    )
                    created.append(f"Capability:{s_cap_ref}")
                else:
                    reused.append(f"Capability:{s_cap_ref}")
                slots[f"derive_{s}"] = {"capability": s_cap_ref}
                step_specs.append(
                    _SynthesizedStepInfo(
                        step_name=s,
                        capability_name=s_cap_name,
                        capability_version=s_cap_ver,
                        input_contract=s_in_ref,
                        output_contract=s_out_ref,
                        derived_capture_contract=step_cc_names[s],
                        record_sets=(
                            tuple(rs for rs, _ in outputs_by_step[s]) if s_is_emitting else ()
                        ),
                        capture_inputs=tuple(sorted(set(s_cap_params))),
                        step_capture_inputs=tuple(s_step_cap_inputs),
                        optional_files=tuple(sorted(set(s_opt_files))),
                        observed_at_field=s_obs_field,
                        item_holds=s_is_emitting,
                        is_intermediate=not s_is_emitting,
                        description=s_cap_desc,
                    )
                )

            if step_caps_authored:
                capability_to_author = step_caps_authored[0]
                extra_capabilities_to_author = step_caps_authored[1:]
            primary_step = next(
                (si for si in reversed(step_specs) if not si.is_intermediate),
                step_specs[-1],
            )
            in_ref = primary_step.input_contract
            out_ref = primary_step.output_contract
            cap_name = primary_step.capability_name
            cap_ver = primary_step.capability_version
            cap_ref = f"{cap_name}@{cap_ver}"
        else:
            in_name = f"{self.name}.in"
            in_ver, in_author = self._resolve_contract_version(reader, in_name, reduce_in_fields)
            in_ref = f"{in_name}@{in_ver}"
            if in_author:
                contracts_to_author.append(
                    (in_name, in_ver, reduce_in_fields, f"Input contract for pipeline {self.name}.")
                )
                created.append(f"Contract:{in_ref}")
            else:
                reused.append(f"Contract:{in_ref}")

            out_fields = {
                "reduced": f"capture<{derived_cc_name}>",
                "holds": f"list<{hold_ref}>{{max_items: {PIPELINE_HOLD_LIMIT}}}?",
            }
            out_name = f"{self.name}.out"
            out_ver, out_author = self._resolve_contract_version(reader, out_name, out_fields)
            out_ref = f"{out_name}@{out_ver}"
            if out_author:
                contracts_to_author.append(
                    (out_name, out_ver, out_fields, f"Output contract for pipeline {self.name}.")
                )
                created.append(f"Contract:{out_ref}")
            else:
                reused.append(f"Contract:{out_ref}")

            cap_name = f"{self.name}.reduce"
            cap_desc = f"Pure reducer for pipeline {self.name}."
            cap_ver, cap_author = self._resolve_capability_version(
                reader, cap_name, in_ref=in_ref, out_ref=out_ref, description=cap_desc
            )
            cap_ref = f"{cap_name}@{cap_ver}"
            if cap_author:
                capability_to_author = (cap_name, cap_ver, cap_desc, in_ref, out_ref)
                created.append(f"Capability:{cap_ref}")
            else:
                reused.append(f"Capability:{cap_ref}")
            slots["reduce"] = {"capability": cap_ref}

        # 5. Additive ClaimType evidence admission rules. Every pipeline-emitted Claim
        # cites the derived Capture as evidentiary backing, so the target ClaimType must
        # admit the derived CaptureContract for each emitted role regardless of its
        # evidence_requirement.
        claim_type_successions: list[ClaimType] = []
        ct_evidence_updated: list[str] = []
        if self._update_claim_type_evidence:
            predicate_cc_roles: dict[str, dict[str, list[ClaimRoleName]]] = {}
            for _, target in self.outputs:
                target_cc_name = (
                    step_cc_names[target.from_step]
                    if self._steps is not None and target.from_step is not None
                    else derived_cc_name
                )
                for field_spec in target.fields:
                    by_cc = predicate_cc_roles.setdefault(field_spec.predicate, {})
                    roles_for_cc = by_cc.setdefault(target_cc_name, [])
                    if field_spec.role not in roles_for_cc:
                        roles_for_cc.append(field_spec.role)
            for pred, cc_role_map in predicate_cc_roles.items():
                from_pending = pred in pending_cts
                existing_ct = _effective_claim_type(reader, pred)
                if existing_ct is None:
                    continue
                existing_rule_ids = {r.rule_id for r in existing_ct.evidence_admission_policy.rules}
                new_rules: list[ClaimEvidenceAdmissionRule] = []
                for target_cc_name, needed_roles in cc_role_map.items():
                    missing_roles = tuple(
                        role
                        for role in needed_roles
                        if not any(
                            role in rule.claim_roles
                            and rule.names_capture_contract(
                                identity=f"CaptureContract:{target_cc_name}",
                                shape="procedure_output",
                            )
                            for rule in existing_ct.evidence_admission_policy.rules
                        )
                    )
                    if not missing_roles:
                        continue
                    base_rule_id = _sanitize_rule_id(f"pipeline-{self.name}-{target_cc_name}")
                    rule_id = base_rule_id
                    suffix = 2
                    while rule_id in existing_rule_ids:
                        rule_id = f"{base_rule_id[:58]}-{suffix}"
                        suffix += 1
                    existing_rule_ids.add(rule_id)
                    new_rules.append(
                        ClaimEvidenceAdmissionRule(
                            rule_id=rule_id,
                            claim_roles=tuple(sorted(missing_roles)),
                            admission="direct",
                            subject_binding="exact_claim_subject",
                            capture_contracts=(
                                CaptureContractAdmission(
                                    role="capture-contract",
                                    target=ArtifactIdentity(
                                        kind="CaptureContract", name=target_cc_name
                                    ),
                                ),
                            ),
                        )
                    )
                if not new_rules:
                    continue
                merged_rules = tuple(
                    sorted(
                        (*existing_ct.evidence_admission_policy.rules, *new_rules),
                        key=lambda rule: rule.rule_id,
                    )
                )
                new_policy = existing_ct.evidence_admission_policy.model_copy(
                    update={"rules": merged_rules}
                )
                if from_pending:
                    # Preserve the staged ClaimType's lifecycle (brand-new or staged succession).
                    successor_ct = existing_ct.model_copy(
                        update={"evidence_admission_policy": new_policy}
                    )
                else:
                    predecessor_digest = claim_type_digest(existing_ct).tagged
                    successor_ct = existing_ct.model_copy(
                        update={
                            "evidence_admission_policy": new_policy,
                            "lifecycle": ArtifactLifecycle(
                                state="live",
                                predecessor_digest=predecessor_digest,
                            ),
                        }
                    )
                claim_type_successions.append(successor_ct)
                ct_evidence_updated.append(pred)
                revised.append(f"ClaimType:{pred}")

        # 6. Build ProcedureSequence with governed pipeline binding metadata.
        pipeline_binding_meta: dict[str, object] = {
            "refusal_contract": refusal_ref,
            "refusals": [
                {
                    "code": r.code,
                    "contract": refusal_ref,
                    "absorbable": bool(r.absorbable),
                }
                for r in self.refusals
            ],
            "item_holds": True,
            "state_only": state_only,
            "observed_at_field": observed_at_field,
        }
        if self._steps is not None:
            pipeline_binding_meta["steps"] = list(self._step_order)
            pipeline_binding_meta["hold_nodes"] = [
                f"derive_{s}" for s in self._step_order if s in outputs_by_step
            ]
        if optional_files:
            pipeline_binding_meta["optional_files"] = optional_files
        if source_bindings_meta:
            pipeline_binding_meta["source_bindings"] = source_bindings_meta
        if direct_source_rules_meta:
            pipeline_binding_meta["direct_source_rules"] = direct_source_rules_meta
        seq = ProcedureSequence(
            self.name,
            input=proc_input_fields or None,
            params=proc_param_fields or None,
            slots=slots,
            description=self.description,
            hard_caps=self._hard_caps,
            annotations={"cruxible_pipeline_v1": pipeline_binding_meta},
        )
        reduce_call_inputs: dict[str, Any] = {}
        evaluated_at_ref: Any = None
        for (
            step_name,
            inp_name,
            path_param,
            literal_path,
            logical_source,
            cc_clean,
            workspace_selector,
        ) in file_step_specs:
            rel_path: Any = seq.params[path_param] if path_param is not None else literal_path
            ws_input: dict[str, Any] = {
                "relative_path": rel_path,
                "logical_source": logical_source,
            }
            if workspace_selector is not None:
                ws_input["workspace"] = workspace_selector
            capture_field = "capture"
            read_slot = "read_file"
            if inp_name in list_reads:
                capture_field = "captures"
                read_slot = "read_files"
                ws_input["glob"] = ws_input.pop("relative_path")
                ws_input["max_files"] = list_reads[inp_name]
            fetched = seq.call(
                step_name,
                slot=read_slot,
                input=ws_input,
                captures={capture_field: cc_clean},
            )
            reduce_call_inputs[inp_name] = fetched[capture_field]

        for (
            step_name,
            inp_name,
            source_id,
            source_class,
            logical_source,
            cc_clean,
            src_rule_meta,
        ) in source_step_specs:
            fetched = seq.read_source(
                step_name,
                source_id=source_id,
                source_class=source_class,
                capture_contract=cc_clean,
                logical_source=logical_source,
                acquisition=src_rule_meta or None,
            )
            reduce_call_inputs[inp_name] = fetched["capture"]

        for inp_name, param_name in direct_capture_inputs:
            reduce_call_inputs[inp_name] = seq.input[param_name]

        for state_inp, subj_param, resolved_sk in state_step_specs:
            if state_inp.model is not None:
                assert resolved_sk is not None
                read_params: dict[str, Any] | None = None
                if state_inp.subject is not None:
                    read_params = {"subject_id": state_inp.subject}
                elif subj_param is not None:
                    read_params = {"subject_id": seq.params[subj_param]}
                read_handle = seq.read(
                    f"read_{state_inp.name}",
                    query=resolved_sk,
                    params=read_params,
                )
                reduce_call_inputs[state_inp.name] = read_handle["rows"]
                if state_inp.name == first_query_state_name:
                    evaluated_at_ref = read_handle.ref("result", "evaluated_at")
                    if observed_at_field is not None:
                        reduce_call_inputs[observed_at_field] = evaluated_at_ref
            elif state_inp.query is not None:
                read_handle = seq.read(
                    f"read_{state_inp.name}",
                    query=state_inp.query,
                    params=dict(state_inp.params) or None,
                )
                reduce_call_inputs[state_inp.name] = read_handle["rows"]
                if state_inp.name == first_query_state_name:
                    evaluated_at_ref = read_handle.ref("result", "evaluated_at")
                    if observed_at_field is not None:
                        reduce_call_inputs[observed_at_field] = evaluated_at_ref
            else:
                assert state_inp.claim_type is not None
                subj_ref: Any
                if state_inp.subject is not None:
                    subj_ref = state_inp.subject
                else:
                    assert subj_param is not None
                    subj_ref = seq.params[subj_param]
                read_handle = seq.read_claims(
                    f"read_{state_inp.name}",
                    claim_type=state_inp.claim_type,
                    subject=subj_ref,
                    subject_kind=resolved_sk,
                    all=state_inp.all,
                )
                reduce_call_inputs[state_inp.name] = read_handle.whole

        step_handles: dict[str, Any] = {}
        if self._steps is not None:
            for sinfo in step_specs:
                s = sinfo.step_name
                s_call_inputs: dict[str, Any] = {}
                for p_name, up_name in self._step_wirings[s]:
                    if up_name in self._steps:
                        s_call_inputs[p_name] = step_handles[up_name]["reduced"]
                    else:
                        s_call_inputs[p_name] = reduce_call_inputs[up_name]
                if sinfo.observed_at_field is not None and evaluated_at_ref is not None:
                    s_call_inputs[sinfo.observed_at_field] = evaluated_at_ref
                step_handles[s] = seq.call(
                    f"derive_{s}",
                    slot=f"derive_{s}",
                    input=s_call_inputs,
                    captures={"reduced": sinfo.derived_capture_contract},
                )
            reduced = step_handles[step_specs[-1].step_name]
        else:
            reduced = seq.call(
                "reduce",
                slot="reduce",
                input=reduce_call_inputs,
                captures={"reduced": derived_cc_name},
            )

        if len(self.outputs) == 1:
            # Single-target extraction and Claims terminal (graph_format=8).
            (rec_name, target) = self.outputs[0]
            source_handle = (
                step_handles[target.from_step]
                if self._steps is not None and target.from_step is not None
                else reduced
            )
            rows = seq.extract("rows", capture=source_handle["reduced"], records=rec_name)
            templates = tuple(
                ClaimTemplateSpec(
                    type=f.predicate,
                    value=item("fields", f.row_field),
                    role=f.role,
                    replaces=f.replaces,
                )
                for f in target.fields
            )
            seq.claims(
                templates,
                for_each=rows["records"],
                subject=ClaimsSubjectSpec(
                    kind=target.subject_kind,
                    key={kp.name: item("key", kp.name) for kp in target.key_parts},
                    create=target.create,
                ),
            )
        else:
            # Multi-target extraction and atomic grouped Claims terminal (rev 77 / graph_format=9).
            target_groups: list[ClaimsTargetGroupSpec] = []
            for rec_name, target in self.outputs:
                source_handle = (
                    step_handles[target.from_step]
                    if self._steps is not None and target.from_step is not None
                    else reduced
                )
                rows = seq.extract(
                    f"rows_{rec_name}", capture=source_handle["reduced"], records=rec_name
                )
                templates = tuple(
                    ClaimTemplateSpec(
                        type=f.predicate,
                        value=item("fields", f.row_field),
                        role=f.role,
                        replaces=f.replaces,
                    )
                    for f in target.fields
                )
                target_groups.append(
                    ClaimsTargetGroupSpec(
                        name=rec_name,
                        for_each=rows["records"],
                        subject=ClaimsSubjectSpec(
                            kind=target.subject_kind,
                            key={kp.name: item("key", kp.name) for kp in target.key_parts},
                            create=target.create,
                        ),
                        claims=templates,
                    )
                )
            seq.claims_groups(tuple(target_groups))

        # Check whether Procedure:<name> already exists.
        proc_exists = self._fetch_proof(reader, f"Procedure:{self.name}") is not None
        if proc_exists:
            revised.append(f"Procedure:{self.name}")
        else:
            created.append(f"Procedure:{self.name}")

        plan_digest_payload: dict[str, Any] = {
            "name": self.name,
            "coordinate": self._coordinate.model_dump(mode="json"),
            "capability": cap_ref,
            "in": in_ref,
            "out": out_ref,
            "derived_capture_contract": derived_cc_name,
            "record_sets": [[name, ref] for name, ref in record_set_entries],
            "refusal_contract": refusal_ref,
            "refusal_codes": [r.code for r in self.refusals],
            "claim_type_evidence_updates": ct_evidence_updated,
            "spec": seq.spec().model_dump(mode="json"),
        }
        if step_specs:
            plan_digest_payload["step_capabilities"] = [
                f"{si.capability_name}@{si.capability_version}" for si in step_specs
            ]
            plan_digest_payload["step_capture_contracts"] = [
                si.derived_capture_contract for si in step_specs
            ]
        if input_ccs_to_author:
            plan_digest_payload["input_capture_contracts"] = [
                rec.name for rec in input_ccs_to_author
            ]
        if query_definitions_to_author:
            plan_digest_payload["query_definitions"] = [
                q.model_dump(mode="json") for q in query_definitions_to_author
            ]
        plan_digest = "sha256:" + hashlib.sha256(canonical_bytes(plan_digest_payload)).hexdigest()

        primary_cc_to_author = step_ccs_to_author[0] if step_ccs_to_author else cc_to_author
        extra_ccs_to_author = tuple(step_ccs_to_author[1:]) if len(step_ccs_to_author) > 1 else ()
        plan = PipelinePlan(
            name=self.name,
            coordinate=self._coordinate,
            procedure_name=self.name,
            capability_name=cap_name,
            capability_version=cap_ver,
            input_contract=in_ref,
            output_contract=out_ref,
            derived_capture_contract=derived_cc_name,
            record_sets=tuple(record_set_entries),
            refusal_contract=refusal_ref,
            refusal_codes=tuple(r.code for r in self.refusals),
            claim_type_evidence_updates=tuple(ct_evidence_updated),
            created_artifacts=tuple(created),
            reused_artifacts=tuple(reused),
            revised_artifacts=tuple(revised),
            digest=plan_digest,
            step_capabilities=tuple(
                f"{si.capability_name}@{si.capability_version}" for si in step_specs
            ),
            step_capture_contracts=tuple(si.derived_capture_contract for si in step_specs),
        )
        synth = _SynthesizedMembers(
            plan=plan,
            reducer_metadata=pipeline_binding_meta,
            contracts_to_author=tuple(contracts_to_author),
            capture_contract_to_author=primary_cc_to_author,
            input_capture_contracts_to_author=tuple(input_ccs_to_author),
            capability_to_author=capability_to_author,
            query_definitions_to_author=tuple(query_definitions_to_author),
            claim_type_successions=tuple(claim_type_successions),
            procedure_sequence=seq,
            extra_capture_contracts_to_author=extra_ccs_to_author,
            extra_capabilities_to_author=tuple(extra_capabilities_to_author),
            step_specs=tuple(step_specs),
        )
        self._last_synth = synth
        if not pending_definitions:
            self._cached_synth = synth
            self._cached_synth_strict = strict_drift
        return synth

    def test(
        self,
        cx_or_fn: Cruxible | Callable[..., Any] | None = None,
        /,
        *,
        inputs: Mapping[str, Any] | None = None,
        isolated: bool = False,
        from_run: str | None = None,
        evaluation_time: datetime | str | None = None,
        **input_overrides: Any,
    ) -> PipelineTestResult:
        """Simulate reducer execution locally and return a non-settling ``PipelineTestResult``.

        Default mode (``pipe.test(cx, ...)`` or bound ``pipe.test(...)``) resolves omitted
        declared file and state inputs from the daemon/workspace and honors overrides in
        ``inputs={...}`` or keyword arguments. Pass ``isolated=True`` to run purely locally
        with ZERO SDK/HTTP/workspace calls, or ``from_run=<RUN-ID>`` to test against a
        historical run's recorded inputs. Never proposes, settles, or mutates accepted state
        (``result.settled`` is always ``False`` and ``result.status`` is never ``"settled"``).

        Next: inspect ``result.status``, ``result.writes``, ``result.holds``, ``result.refusal``,
        and ``result.step_outputs``, then stage with ``tx.stage(pipe, ...)``.
        """
        from cruxible_client.authoring.sdk import Cruxible as _CruxibleCls

        fn_override: Callable[..., Any] | None = None
        passed_cx: Cruxible | None = None
        if cx_or_fn is not None:
            if isinstance(cx_or_fn, _CruxibleCls):
                passed_cx = cx_or_fn
            elif callable(cx_or_fn):
                fn_override = cx_or_fn
            else:
                raise PipelineError(
                    f"pipeline {self.name!r}: first positional argument to pipe.test() must be "
                    f"a Cruxible client or reducer callable, got {type(cx_or_fn).__name__}"
                )

        if from_run is not None:
            if isolated:
                raise PipelineError(
                    f"pipeline {self.name!r}: isolated=True cannot be combined with from_run=."
                )
            eff_cx_hist = passed_cx if passed_cx is not None else self._cx
            if eff_cx_hist is None:
                raise PipelineError(
                    f"pipeline {self.name!r}: pipe.test(cx, from_run=...) requires a Cruxible "
                    "client connection."
                )
            if inputs or input_overrides:
                raise PipelineError(
                    f"pipeline {self.name!r}: do not combine input overrides with from_run=."
                )
            return self._test_from_run(
                eff_cx_hist,
                from_run=from_run,
                fn_override=fn_override,
            )

        # In isolated=True mode, strictly suppress EVERY SDK / HTTP / workspace call.
        eff_cx: Cruxible | None = (
            None if isolated else (passed_cx if passed_cx is not None else self._cx)
        )

        # Resolve deferred string-kind targets on a client-free Pipeline when cx is available.
        if (
            not isolated
            and self._cx is None
            and eff_cx is not None
            and self._has_deferred_string_targets
        ):
            bound_self = self._resolve_for_staging(
                eff_cx, pending_definitions=(), strict_drift=False
            )
            return bound_self.test(
                fn_override,
                inputs=inputs,
                isolated=False,
                evaluation_time=evaluation_time,
                **input_overrides,
            )
        if self._has_deferred_string_targets:
            raise PipelineError(
                f"pipeline {self.name!r}: isolated/offline pipe.test() requires Subject subclass "
                "targets (Emit(Model)) rather than string kind names, or pass a Cruxible client "
                "via pipe.test(cx, ...)."
            )

        merged_inputs: dict[str, Any] = {}
        if inputs is not None:
            if not isinstance(inputs, Mapping):
                raise PipelineError(
                    f"pipeline {self.name!r}: inputs= must be a mapping, "
                    f"got {type(inputs).__name__}"
                )
            for k, v in inputs.items():
                merged_inputs[str(k)] = v
        for k, v in input_overrides.items():
            if k in merged_inputs:
                raise PipelineError(
                    f"pipeline {self.name!r}: input {k!r} passed in both inputs= and keyword args"
                )
            merged_inputs[k] = v

        declared_inputs = {inp.name for inp in self.inputs}
        unknown_inputs = sorted(set(merged_inputs) - declared_inputs)
        if unknown_inputs:
            known = ", ".join(sorted(declared_inputs))
            raise PipelineError(
                f"pipeline {self.name!r}: unknown test input(s) {', '.join(unknown_inputs)}; "
                f"declared inputs: {known}"
            )

        default_read_rows = (
            self._hard_caps.read_rows
            if self._hard_caps is not None and self._hard_caps.read_rows is not None
            else 10_000
        )
        observed_at = (
            _parse_iso_datetime(evaluation_time, label="evaluation_time=")
            if evaluation_time is not None
            else (eff_cx._clock() if eff_cx is not None else datetime.now(UTC))
        )

        # Hydrate omitted declared inputs (ONLY when not isolated and eff_cx is available)
        # and adapt all provided fixtures into reducer-facing shapes.
        for inp in self.inputs:
            if isinstance(inp, FilePipelineInput):
                if inp.name not in merged_inputs:
                    if not isolated and eff_cx is not None:
                        hydrated = _hydrate_file_input_from_workspace(
                            eff_cx,
                            inp,
                            pipeline_name=self.name,
                            observed_at=observed_at,
                        )
                        if hydrated is not _UNRESOLVED_INPUT:
                            merged_inputs[inp.name] = hydrated
                    elif inp.optional:
                        merged_inputs[inp.name] = None
                else:
                    raw_val = merged_inputs[inp.name]
                    if inp.glob is not None:
                        if not isinstance(raw_val, list) or len(raw_val) > inp.max_files:
                            raise PipelineError(
                                f"files_input {inp.name!r} expects a list of at most "
                                f"{inp.max_files} files"
                            )
                        adapted_list: list[_LocalCaptureView] = []
                        for idx, elem in enumerate(raw_val):
                            elem_resolved = _resolve_capture_ref_fixture(
                                elem,
                                eff_cx=eff_cx,
                                isolated=isolated,
                                label=f"pipeline {self.name!r} files_input {inp.name!r}[{idx}]",
                            )
                            adapted_elem = _adapt_single_file_fixture(
                                elem_resolved,
                                default_path=f"{inp.name}/{idx}",
                                source_identity=inp.logical_source,
                                observed_at=observed_at,
                                label=f"pipeline {self.name!r} files_input {inp.name!r}[{idx}]",
                            )
                            if adapted_elem is None:
                                raise PipelineError(
                                    f"pipeline {self.name!r}: files_input {inp.name!r}[{idx}] "
                                    "cannot be None"
                                )
                            adapted_list.append(adapted_elem)
                        merged_inputs[inp.name] = adapted_list
                    else:
                        if raw_val is None and not inp.optional:
                            raise PipelineError(
                                f"pipeline {self.name!r}: file_input {inp.name!r} is required and "
                                "cannot be None"
                            )
                        raw_resolved = _resolve_capture_ref_fixture(
                            raw_val,
                            eff_cx=eff_cx,
                            isolated=isolated,
                            label=f"pipeline {self.name!r} file_input {inp.name!r}",
                        )
                        merged_inputs[inp.name] = _adapt_single_file_fixture(
                            raw_resolved,
                            default_path=inp.path or f"{inp.name}.json",
                            source_identity=inp.logical_source,
                            observed_at=observed_at,
                            label=f"pipeline {self.name!r} file_input {inp.name!r}",
                        )
            elif isinstance(inp, SourcePipelineInput):
                if inp.name not in merged_inputs:
                    if not isolated and eff_cx is not None:
                        hydrated_src = _hydrate_source_input(
                            eff_cx,
                            inp,
                            pipeline_name=self.name,
                            observed_at=observed_at,
                        )
                        if hydrated_src is not _UNRESOLVED_INPUT:
                            merged_inputs[inp.name] = hydrated_src
                else:
                    src_resolved = _resolve_capture_ref_fixture(
                        merged_inputs[inp.name],
                        eff_cx=eff_cx,
                        isolated=isolated,
                        label=f"pipeline {self.name!r} source_input {inp.name!r}",
                    )
                    merged_inputs[inp.name] = _adapt_single_file_fixture(
                        src_resolved,
                        default_path=inp.logical_source or inp.source_id or inp.name,
                        source_identity=inp.logical_source or inp.source_id or inp.name,
                        observed_at=observed_at,
                        label=f"pipeline {self.name!r} source_input {inp.name!r}",
                    )
            else:
                assert isinstance(inp, StatePipelineInput)
                if inp.model is not None:
                    field_names = (
                        inp.fields if inp.fields is not None else tuple(inp.model.subject_fields())
                    )
                    if inp.name not in merged_inputs:
                        if not isolated and eff_cx is not None and inp.subject_param is None:
                            merged_inputs[inp.name] = _hydrate_model_state_input(
                                eff_cx,
                                inp,
                                default_limit=default_read_rows,
                                evaluation_time=evaluation_time,
                            )
                    else:
                        raw_rows = merged_inputs[inp.name]
                        if isinstance(raw_rows, list):
                            normalized_state_rows: list[dict[str, Any]] = []
                            for item_row in raw_rows:
                                if isinstance(item_row, inp.model):
                                    normalized_state_rows.append(
                                        _subject_instance_to_query_row(
                                            item_row,
                                            model=inp.model,
                                            field_names=field_names,
                                        )
                                    )
                                elif isinstance(item_row, Mapping):
                                    normalized_state_rows.append(dict(item_row))
                                else:
                                    raise PipelineError(
                                        f"state_input {inp.name!r} expects a list of dicts or "
                                        f"{inp.model.__name__} instances, got "
                                        f"{type(item_row).__name__}"
                                    )
                            merged_inputs[inp.name] = normalized_state_rows
                elif inp.claim_type is not None:
                    if inp.name not in merged_inputs and not isolated and eff_cx is not None:
                        hydrated_ct = _hydrate_claim_type_state_input(
                            eff_cx,
                            inp,
                            pipeline_name=self.name,
                            evaluation_time=evaluation_time,
                        )
                        if hydrated_ct is not _UNRESOLVED_INPUT:
                            merged_inputs[inp.name] = hydrated_ct
                elif inp.query is not None:
                    if inp.name not in merged_inputs and not isolated and eff_cx is not None:
                        merged_inputs[inp.name] = _hydrate_query_state_input(
                            eff_cx,
                            inp,
                            default_limit=default_read_rows,
                            evaluation_time=evaluation_time,
                        )

        # Enforce declared Read.file(..., model=...) validation BEFORE executing reducers
        # so local pipe.test(...) matches live cas_python shim enforcement identically.
        for inp in self.inputs:
            if not (isinstance(inp, FilePipelineInput) and inp.file_input_schema is not None):
                continue
            if inp.name not in merged_inputs or merged_inputs[inp.name] is None:
                continue
            val = merged_inputs[inp.name]
            views_to_check = val if isinstance(val, list) else [val]
            for view in views_to_check:
                if view is None:
                    continue
                ok, err_msg = validate_file_input_payload(
                    view.raw_bytes,
                    inp.file_input_schema,
                    input_name=inp.name,
                    path_label=view.path,
                )
                if not ok:
                    assert err_msg is not None
                    return PipelineTestResult(
                        status="refused",
                        rows=None,
                        writes={},
                        holds=(),
                        refusal=PipelineTestRefusal(
                            code=FILE_INPUT_VALIDATION_REFUSAL_CODE,
                            message=err_msg,
                            repair=(
                                "Fix the input file to match the declared "
                                "Read.file(..., model=...) schema."
                            ),
                        ),
                        step_outputs={},
                        settled=False,
                        isolated=isolated,
                    )

        raw_doc: dict[str, Any] = {}
        holds: list[Any] = []
        step_outputs: dict[str, Any] = {}
        pre_test_snapshot: CallableSourceSnapshot | None = None
        pre_step_snapshots: dict[str, CallableSourceSnapshot] = {}

        if self._steps is not None:
            if fn_override is not None:
                raise PipelineError(
                    f"pipeline {self.name!r}: do not pass a positional reducer fn to "
                    "pipe.test() on a steps= pipeline."
                )
            outputs_by_step: dict[str, list[tuple[str, PipelineTarget]]] = {}
            for rs_name, target in self.outputs:
                assert target.from_step is not None
                outputs_by_step.setdefault(target.from_step, []).append((rs_name, target))
            for step_name in self._step_order:
                sfn = self._steps[step_name].fn
                snap = verify_callable_source_for_test(
                    sfn,
                    bound_snapshot=self._bound_step_sources.get(step_name),
                )
                if snap is not None:
                    pre_step_snapshots[step_name] = snap
            for step_name in self._step_order:
                sfn = self._steps[step_name].fn
                s_sig = inspect.signature(sfn)
                s_has_var_kw = any(
                    p.kind is inspect.Parameter.VAR_KEYWORD for p in s_sig.parameters.values()
                )
                s_kwargs: dict[str, Any] = {}
                missing_step_inputs: list[str] = []
                for p_name, up_name in self._step_wirings[step_name]:
                    if up_name in step_outputs:
                        s_kwargs[p_name] = step_outputs[up_name]
                    elif up_name in merged_inputs:
                        s_kwargs[p_name] = merged_inputs[up_name]
                    else:
                        param_obj = s_sig.parameters.get(p_name)
                        if param_obj is None or param_obj.default is inspect.Parameter.empty:
                            missing_step_inputs.append(up_name)
                if missing_step_inputs:
                    raise PipelineError(
                        f"pipeline {self.name!r}: step {step_name!r} missing required test "
                        f"input(s): {', '.join(missing_step_inputs)}"
                    )
                s_call_args = (
                    dict(s_kwargs)
                    if s_has_var_kw
                    else {k: v for k, v in s_kwargs.items() if k in s_sig.parameters}
                )
                try:
                    step_returned = sfn(**s_call_args)
                except Exception as exc:
                    declined = _extract_declined(exc)
                    if declined is None:
                        raise
                    code, message, affected, repair = declined
                    declared_codes = {r.code for r in self.refusals}
                    if code not in declared_codes:
                        known_codes = ", ".join(sorted(declared_codes)) or "none"
                        raise PipelineError(
                            f"pipeline {self.name!r}: step {step_name!r} declined with "
                            f"undeclared code {code!r}; declared refusals: {known_codes}"
                        ) from exc
                    return PipelineTestResult(
                        status="refused",
                        rows=None,
                        writes={},
                        holds=(),
                        refusal=PipelineTestRefusal(
                            code=code,
                            message=message,
                            affected_identities=affected,
                            repair=repair,
                        ),
                        step_outputs=dict(step_outputs),
                        settled=False,
                        isolated=isolated,
                    )
                step_outputs[step_name] = step_returned
                if step_name not in outputs_by_step:
                    try:
                        json.dumps({"value": step_returned}, allow_nan=False)
                    except (TypeError, ValueError) as exc:
                        raise PipelineError(
                            f"pipeline {self.name!r}: intermediate step {step_name!r} must "
                            f"return strictly JSON-serializable plain values: {exc}"
                        ) from exc
                    continue

                step_targets = outputs_by_step[step_name]
                step_expected = {rs_name for rs_name, _ in step_targets}
                if isinstance(step_returned, list) and len(step_targets) == 1:
                    step_doc: dict[str, Any] = {step_targets[0][0]: step_returned}
                elif isinstance(step_returned, Mapping):
                    step_doc = {str(k): v for k, v in step_returned.items()}
                else:
                    raise PipelineError(
                        f"pipeline {self.name!r}: emitting step {step_name!r} must return a "
                        "mapping (or list of rows when emitting a single target), "
                        f"got {type(step_returned).__name__}"
                    )
                try:
                    step_holds = PIPELINE_HOLDS.validate_python(
                        step_doc.pop("holds", []), strict=True
                    )
                except ValidationError as exc:
                    raise PipelineError(
                        f"pipeline {self.name!r}: step {step_name!r} invalid holds: {exc}"
                    ) from exc
                holds.extend(step_holds)
                unknown_s = sorted(set(step_doc) - step_expected)
                if unknown_s:
                    raise PipelineError(
                        f"pipeline {self.name!r}: step {step_name!r} returned unknown record "
                        f"set(s) {', '.join(unknown_s)}; expected: "
                        f"{', '.join(sorted(step_expected))}"
                    )
                missing_s = sorted(step_expected - set(step_doc))
                if missing_s:
                    raise PipelineError(
                        f"pipeline {self.name!r}: step {step_name!r} omitted record set(s) "
                        f"{', '.join(missing_s)}; expected: "
                        f"{', '.join(sorted(step_expected))}"
                    )
                raw_doc.update(step_doc)
        else:
            reducer = self._fn if fn_override is None else fn_override
            if reducer is None:
                raise PipelineError(
                    f"pipeline {self.name!r}: pass a reducer function to pipe.test(fn, **inputs) "
                    "or bind fn= in cx.pipeline(...)"
                )
            sig = _validate_reducer_signature(reducer, name=self.name, inputs=self.inputs)
            has_var_kw = any(
                p.kind is inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            )
            missing_required = [
                p_name
                for p_name, p in sig.parameters.items()
                if p.kind
                in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
                and p.default is inspect.Parameter.empty
                and p_name not in merged_inputs
            ]
            if missing_required:
                raise PipelineError(
                    f"pipeline {self.name!r}: missing required test input(s): "
                    + ", ".join(missing_required)
                )
            call_args = (
                dict(merged_inputs)
                if has_var_kw
                else {k: v for k, v in merged_inputs.items() if k in sig.parameters}
            )
            pre_test_snapshot = verify_callable_source_for_test(
                reducer,
                bound_snapshot=self._bound_fn_source if reducer is self._fn else None,
            )
            try:
                returned = reducer(**call_args)
            except Exception as exc:
                declined = _extract_declined(exc)
                if declined is None:
                    raise
                code, message, affected, repair = declined
                declared_codes = {r.code for r in self.refusals}
                if code not in declared_codes:
                    known_codes = ", ".join(sorted(declared_codes)) or "none"
                    raise PipelineError(
                        f"pipeline {self.name!r}: reducer declined with undeclared code {code!r}; "
                        f"declared refusals: {known_codes}"
                    ) from exc
                return PipelineTestResult(
                    status="refused",
                    rows=None,
                    writes={},
                    holds=(),
                    refusal=PipelineTestRefusal(
                        code=code,
                        message=message,
                        affected_identities=affected,
                        repair=repair,
                    ),
                    step_outputs={},
                    settled=False,
                    isolated=isolated,
                )

            expected_sets = dict(self.outputs)
            if isinstance(returned, list) and len(self.outputs) == 1:
                raw_doc = {self.outputs[0][0]: returned}
            elif isinstance(returned, Mapping):
                raw_doc = {str(k): v for k, v in returned.items()}
            else:
                raise PipelineError(
                    f"pipeline {self.name!r}: reducer "
                    f"{getattr(reducer, '__name__', repr(reducer))!r} must return a mapping "
                    "(or list of rows for a single-target pipeline), "
                    f"got {type(returned).__name__}"
                )

            try:
                holds = list(PIPELINE_HOLDS.validate_python(raw_doc.pop("holds", []), strict=True))
            except ValidationError as exc:
                raise PipelineError(f"pipeline {self.name!r}: invalid holds: {exc}") from exc

            unknown_sets = sorted(set(raw_doc) - set(expected_sets))
            if unknown_sets:
                raise PipelineError(
                    f"pipeline {self.name!r}: reducer returned unknown record set(s) "
                    f"{', '.join(unknown_sets)}; expected: {', '.join(sorted(expected_sets))}"
                )
            missing_sets = sorted(set(expected_sets) - set(raw_doc))
            if missing_sets:
                raise PipelineError(
                    f"pipeline {self.name!r}: reducer omitted record set(s) "
                    f"{', '.join(missing_sets)}; expected: {', '.join(sorted(expected_sets))}"
                )

        normalized: dict[str, list[dict[str, Any]]] = {}
        total_rows = 0
        for rs_name, target in self.outputs:
            raw_rows = raw_doc[rs_name]
            if not isinstance(raw_rows, list):
                raise PipelineError(
                    f"pipeline {self.name!r}: record set {rs_name!r} must be a list of dicts, "
                    f"got {type(raw_rows).__name__}"
                )
            key_part_by_field = {kp.source_field: kp for kp in target.key_parts}
            key_types = {kp.source_field: parse_type(kp.value_type) for kp in target.key_parts}
            field_by_name = {f.row_field: f for f in target.fields}
            row_contract_spellings = {f.row_field: _row_field_spelling(f) for f in target.fields}
            row_contract_parsed = {
                fname: parse_field_spelling(spelling)
                for fname, spelling in row_contract_spellings.items()
            }
            allowed_keys = set(key_part_by_field) | set(field_by_name)
            checked_rows: list[dict[str, Any]] = []
            for idx, row in enumerate(raw_rows):
                if not isinstance(row, Mapping):
                    raise PipelineError(
                        f"pipeline {self.name!r}: {rs_name}[{idx}] must be a dict, "
                        f"got {type(row).__name__}"
                    )
                non_str_keys = [k for k in row if not isinstance(k, str)]
                if non_str_keys:
                    raise PipelineError(
                        f"pipeline {self.name!r}: {rs_name}[{idx}] must have string keys, "
                        f"got {type(non_str_keys[0]).__name__}"
                    )
                row_dict = dict(row)
                try:
                    json.dumps(row_dict, allow_nan=False)
                except (TypeError, ValueError) as exc:
                    raise PipelineError(
                        f"pipeline {self.name!r}: {rs_name}[{idx}] must contain strictly "
                        "JSON-serializable plain wire values (ISO date strings, no NaN/Infinity): "
                        f"{exc}"
                    ) from exc
                extra = sorted(set(row_dict) - allowed_keys)
                if extra:
                    raise PipelineError(
                        f"pipeline {self.name!r}: {rs_name}[{idx}] has unknown field(s) "
                        f"{', '.join(extra)}; allowed: {', '.join(sorted(allowed_keys))}"
                    )
                row_loc = f"/{rs_name}/{idx}"
                for kf in sorted(key_part_by_field):
                    if kf not in row_dict or row_dict[kf] is None:
                        raise PipelineError(
                            f"pipeline {self.name!r}: {rs_name}[{idx}] is missing required key "
                            f"field {kf!r}"
                        )
                    kval = row_dict[kf]
                    if isinstance(kval, str) and not kval:
                        raise PipelineError(
                            f"pipeline {self.name!r}: {rs_name}[{idx}] is missing required key "
                            f"field {kf!r}"
                        )
                    k_res = check_value(kval, key_types[kf], at=row_loc, field=kf)
                    if isinstance(k_res, FieldInvalid):
                        kp_spec = key_part_by_field[kf]
                        prob = k_res.problem
                        raise PipelineError(
                            f"pipeline {self.name!r}: {rs_name}[{idx}].{prob.field or kf} failed "
                            f"key contract {kp_spec.value_type!r} ({prob.code}: {prob.lexeme!r})"
                        )
                for fname in sorted(field_by_name):
                    fspec = field_by_name[fname]
                    spelling = row_contract_spellings[fname]
                    ft, is_optional = row_contract_parsed[fname]
                    if fname not in row_dict:
                        if is_optional:
                            continue
                        raise PipelineError(
                            f"pipeline {self.name!r}: {rs_name}[{idx}] is missing required "
                            f"emitted field {fname!r}"
                        )
                    fval = row_dict[fname]
                    if fval is None:
                        if is_optional:
                            continue
                        raise PipelineError(
                            f"pipeline {self.name!r}: {rs_name}[{idx}].{fname} cannot be None "
                            f"(required by row contract {spelling!r})"
                        )
                    if fspec.cardinality == "many" and not isinstance(fval, list):
                        raise PipelineError(
                            f"pipeline {self.name!r}: {rs_name}[{idx}].{fname} has "
                            f"cardinality='many' and must be a list, got {type(fval).__name__}"
                        )
                    f_res = check_value(fval, ft, at=row_loc, field=fname)
                    if isinstance(f_res, FieldInvalid):
                        prob = f_res.problem
                        raise PipelineError(
                            f"pipeline {self.name!r}: {rs_name}[{idx}].{prob.field or fname} "
                            f"failed row contract {spelling!r} "
                            f"({prob.code}: {prob.lexeme!r})"
                        )
                checked_rows.append(row_dict)
            normalized[rs_name] = checked_rows
            total_rows += len(checked_rows)

        if pre_step_snapshots:
            for step_name, snap in pre_step_snapshots.items():
                try:
                    post_digest = sha256_bytes(snap.path.read_bytes())
                except OSError as exc:
                    raise PipelineError(
                        f"pipeline {self.name!r}: could not re-read step {step_name!r} source "
                        f"{snap.path.name!r} after pipe.test(): {exc}"
                    ) from exc
                if post_digest != snap.sha256:
                    raise PipelineError(
                        f"Reducer file {snap.path.name!r} changed on disk while pipe.test() was "
                        "running; reload the module, rebind steps=, and re-run pipe.test()."
                    )
            self._last_tested_step_sources = dict(pre_step_snapshots)
            self._last_tested_source = None
        elif pre_test_snapshot is not None:
            try:
                post_digest = sha256_bytes(pre_test_snapshot.path.read_bytes())
            except OSError as exc:
                raise PipelineError(
                    f"pipeline {self.name!r}: could not re-read reducer source "
                    f"{pre_test_snapshot.path.name!r} after pipe.test(): {exc}"
                ) from exc
            if post_digest != pre_test_snapshot.sha256:
                raise PipelineError(
                    f"Reducer file {pre_test_snapshot.path.name!r} changed on disk while "
                    "pipe.test() was running; reload the module, rebind fn=, and re-run "
                    "pipe.test()."
                )
            self._last_tested_source = pre_test_snapshot
        else:
            self._last_tested_source = None
        writes_only = {k: list(v) for k, v in normalized.items()}
        holds_dicts = tuple(hold.model_dump() for hold in holds)
        if holds_dicts:
            normalized["holds"] = list(holds_dicts)
            return PipelineTestResult(
                status="held",
                rows=normalized,
                writes=writes_only,
                holds=holds_dicts,
                refusal=None,
                step_outputs=dict(step_outputs),
                settled=False,
                isolated=isolated,
            )
        if total_rows == 0:
            return PipelineTestResult(
                status="no_changes",
                rows=normalized,
                writes=writes_only,
                holds=(),
                refusal=None,
                step_outputs=dict(step_outputs),
                settled=False,
                isolated=isolated,
            )
        return PipelineTestResult(
            status="would_write",
            rows=normalized,
            writes=writes_only,
            holds=(),
            refusal=None,
            step_outputs=dict(step_outputs),
            settled=False,
            isolated=isolated,
        )

    def _test_from_run(
        self,
        cx: Cruxible,
        *,
        from_run: str,
        fn_override: Callable[..., Any] | None = None,
    ) -> PipelineTestResult:
        """Evaluate this candidate pipeline locally against recorded inputs of ``from_run``."""
        import base64

        from cruxible_client.contracts.canonical import canonical_bytes, normalize_canonical

        hist = cx._client.procedure_run_replay_inputs(cx._instance_id, from_run)

        target_pipe = (
            self._resolve_for_staging(cx, pending_definitions=(), strict_drift=False)
            if self._has_deferred_string_targets
            else self
        )

        historical_inputs: dict[str, Any] = {}
        for inp_name, entry in hist.inputs.items():
            if entry.kind == "file":
                if entry.absent or entry.file is None:
                    historical_inputs[inp_name] = None
                else:
                    historical_inputs[inp_name] = _LocalCaptureView(
                        raw_bytes=base64.b64decode(entry.file.content_base64),
                        coordinate=entry.file.coordinate,
                        source_identity=entry.file.source_identity or "historical",
                        observed_at=entry.file.observed_at,
                    )
            elif entry.kind == "files":
                historical_inputs[inp_name] = [
                    _LocalCaptureView(
                        raw_bytes=base64.b64decode(f.content_base64),
                        coordinate=f.coordinate,
                        source_identity=f.source_identity or "historical",
                        observed_at=f.observed_at,
                    )
                    for f in entry.files
                ]
            else:
                historical_inputs[inp_name] = entry.value

        # Run candidate strictly in isolated mode against ONLY the pinned historical inputs so
        # current workspace files or current accepted state can NEVER be substituted silently.
        candidate_result = target_pipe.test(
            fn_override,
            inputs=historical_inputs,
            isolated=True,
            evaluation_time=hist.evaluation_time,
        )

        recorded_view: dict[str, Any] | None = (
            {
                "writes": hist.recorded,
                "holds": list(hist.recorded_holds),
            }
            if hist.recorded is not None
            else None
        )
        simulated_view: dict[str, Any] | None = (
            None
            if candidate_result.status == "refused"
            else {
                "writes": candidate_result.writes,
                "holds": list(candidate_result.holds),
            }
        )
        rec_ref_code = hist.recorded_refusal.code if hist.recorded_refusal is not None else None
        sim_ref_code = (
            candidate_result.refusal.code if candidate_result.refusal is not None else None
        )
        matched = rec_ref_code == sim_ref_code and canonical_bytes(
            normalize_canonical(recorded_view)
        ) == canonical_bytes(normalize_canonical(simulated_view))
        return replace(
            candidate_result,
            isolated=False,
            from_run=from_run,
            recorded=recorded_view,
            simulated=simulated_view,
            matched=matched,
        )

    def plan(
        self,
        cx: Cruxible | None = None,
        *,
        line_name: str | None = None,
        mandate: PipelineMandateMode | None = None,
        expires: str | timedelta | datetime | None = None,
        expires_at: str | datetime | None = None,
        valid_from: str | datetime | None = None,
        allow_create: bool | Sequence[str | type[Subject]] | None = None,
        scope: Literal["preserve", "from_pipeline"] | Sequence[Any] | None = None,
        bindings: Mapping[str, str] | None = None,
        provider: str | _HasProviderInstall | ProviderInstallResult | None = None,
        operation: str | None = None,
        parameters: Mapping[str, Any] | None = None,
        code: str | Path | None = None,
        fn_name: str | None = None,
        provider_name: str | None = None,
        lock: str | Path | None = None,
        dependency_wheels: Sequence[str | Path] = (),
        wheelhouse: str | Path | None = None,
        offline: bool = False,
        extras: Sequence[str] = (),
        wheel_source: str | Path | None = None,
        renew_mandate: bool = False,
        replace_mandate: str | None = None,
        mandate_name: str | None = None,
        findings: LineFindings | None = None,
        pending_definitions: Sequence[WriteDefinitionInput] | None = None,
        cli_target: str | None = None,
    ) -> PipelinePlan:
        """Compute the exact non-mutating synthesis plan, grant preview, and type drift report.

        Never writes or modifies files on disk and remains available for diagnosis even when
        referenced generated row types are stale or missing.

        Next: Inspect ``plan.type_drift`` and ``plan.grant``, call ``pipe.write_types(cx)`` if
        generated types drifted, then stage via ``with cx.tx(...) as tx: tx.stage(pipe)``.
        """
        from cruxible_client.authoring.pipeline_types import check_pipeline_types_drift

        eff_cx = cx if cx is not None else self._cx
        eff_pending = (
            current_tx_pending_definitions()
            if pending_definitions is None
            else tuple(pending_definitions)
        )
        has_grant_opts = (
            any(
                v is not None
                for v in (
                    line_name,
                    mandate,
                    expires,
                    expires_at,
                    valid_from,
                    allow_create,
                    scope,
                    bindings,
                    provider,
                    operation,
                    parameters,
                    code,
                    replace_mandate,
                    mandate_name,
                    findings,
                )
            )
            or renew_mandate
        )

        if eff_cx is None:
            raise PipelineError(
                f"pipeline {self.name!r}: pass a Cruxible client to pipe.plan(cx, ...)"
            )
        if not has_grant_opts and cx is None and not eff_pending:
            base_plan = self._synthesize().plan
            drift = check_pipeline_types_drift(
                eff_cx,
                self,
                pending_definitions=(),
                code_path=code,
                cli_target=cli_target,
            )
            op_kind: Literal["create", "revise"] = (
                "revise"
                if _procedure_exists(eff_cx, self.name, coordinate=self.coordinate)
                else "create"
            )
            return replace(base_plan, type_drift=drift, operation_kind=op_kind)
        bound = self._resolve_for_staging(
            eff_cx,
            pending_definitions=eff_pending,
            strict_drift=True,
        )
        if not has_grant_opts:
            synth = bound._synthesize(pending_definitions=eff_pending, strict_drift=True)
            from cruxible_client.authoring.resolved_output import resolved_from_pipeline_staging

            resolved_map = resolved_from_pipeline_staging(
                eff_cx,
                pipe=bound,
                compiled_defs=(),
                grant_preview=None,
                resolved_code=None,
                base_coordinate=bound.coordinate,
            )
            drift = check_pipeline_types_drift(
                eff_cx,
                bound,
                pending_definitions=eff_pending,
                code_path=code,
                cli_target=cli_target,
            )
            op_kind_bound: Literal["create", "revise"] = (
                "revise"
                if _procedure_exists(eff_cx, bound.name, coordinate=bound.coordinate)
                else "create"
            )
            return replace(
                synth.plan,
                resolved=resolved_map,
                type_drift=drift,
                operation_kind=op_kind_bound,
            )

        grant_out: list[LineGrantPreview] = []
        resolved_pipe_out: list[Pipeline] = []
        resolved_out: list[Any] = []
        _name, _defs = compile_pipeline_definitions(
            eff_cx,
            bound,
            bindings=bindings,
            provider=provider,
            operation=operation,
            parameters=parameters,
            mandate=mandate,
            allow_create=allow_create,
            expires=expires,
            expires_at=expires_at,
            valid_from=valid_from,
            renew_mandate=renew_mandate,
            replace_mandate=replace_mandate,
            scope=scope,
            line_name=line_name,
            mandate_name=mandate_name,
            findings=findings,
            code=code,
            fn_name=fn_name,
            provider_name=provider_name,
            lock=lock,
            dependency_wheels=dependency_wheels,
            wheelhouse=wheelhouse,
            offline=offline,
            extras=extras,
            wheel_source=wheel_source,
            pending_definitions=eff_pending,
            dry_run=True,
            _allow_type_drift=True,
            _cli_target=cli_target,
            _grant_preview_out=grant_out,
            _resolved_pipe_out=resolved_pipe_out,
            _resolved_out=resolved_out,
        )
        final_pipe = resolved_pipe_out[-1] if resolved_pipe_out else bound
        base_plan = (
            final_pipe._last_synth.plan
            if final_pipe._last_synth is not None
            else final_pipe._synthesize(pending_definitions=eff_pending, strict_drift=True).plan
        )
        grant = grant_out[-1] if grant_out else None
        plan_resolved: Any = resolved_out[-1] if resolved_out else None
        drift = check_pipeline_types_drift(
            eff_cx,
            final_pipe,
            pending_definitions=eff_pending,
            code_path=code,
            cli_target=cli_target,
        )
        op_kind_final: Literal["create", "revise"] = (
            "revise"
            if _procedure_exists(eff_cx, final_pipe.name, coordinate=final_pipe.coordinate)
            else "create"
        )
        return replace(
            base_plan,
            grant=grant,
            resolved=plan_resolved,
            type_drift=drift,
            operation_kind=op_kind_final,
        )

    def write_types(
        self,
        cx: Cruxible | None = None,
        *,
        out: str | Path | None = None,
        code: str | Path | None = None,
        pending_definitions: Sequence[WriteDefinitionInput] | None = None,
        cli_target: str | None = None,
    ) -> PipelineTypesResult:
        """Explicitly generate optional ``TypedDict`` reducer row types for this pipeline.

        Writes a deterministic ``# cruxible-pipeline-types-v1`` Python file reflecting only
        this pipeline's resolved input and output bindings (including staged ``tx.schema(...)``
        definitions). Plain ``plan`` and ``stage`` never rewrite author files.

        Next: Import the generated row types under ``if TYPE_CHECKING:`` in your reducer module,
        then verify with ``pipe.plan(cx)`` or stage with ``with cx.tx(...) as tx: tx.stage(pipe)``.
        """
        from cruxible_client.authoring.pipeline_types import write_pipeline_types

        eff_cx = cx if cx is not None else self._cx
        if eff_cx is None:
            raise PipelineError(
                f"pipeline {self.name!r}: pass a Cruxible client to pipe.write_types(cx, ...)"
            )
        eff_pending = (
            current_tx_pending_definitions()
            if pending_definitions is None
            else tuple(pending_definitions)
        )
        return write_pipeline_types(
            eff_cx,
            self,
            out=out,
            pending_definitions=eff_pending,
            code_path=code,
            cli_target=cli_target,
        )

    def _assert_coordinate_current(self) -> None:
        expected = self._coordinate
        head = self._cx._client.head(self._cx._instance_id)
        if head.coordinate is None:
            return
        current = AcceptedCoordinate.model_validate(head.coordinate.model_dump(mode="json"))
        if current.git_oid != expected.git_oid:
            raise PipelineStalePreviewError(
                self.name,
                previewed=expected,
                current=current,
            )

    def publish_provider(
        self,
        file: str | Path,
        *,
        fn: str | None = None,
        name: str | None = None,
        version: str | None = None,
        move: bool = False,
        only: Sequence[str] = (),
        control_domain: str = "operator",
        runtime_wheel: str | Path | None = None,
        wheelhouse: str | Path | None = None,
        dependency_wheels: Sequence[str | Path] = (),
        build_dependency_wheels: Sequence[str | Path] = (),
        declares: str | Path | None = None,
        offline: bool = False,
        dry_run: bool | None = None,
        at: str | None = None,
    ) -> Any:
        """Build and install a plain reducer file against this pipeline via the installed publisher.

        On a successor, submit its additive reducer definitions first via ``cx.tx``.
        When approval is pending or on a dry run with pending definitions, return that
        ``TxReceipt``. Rebuild the pipeline at the accepted head and publish again.

        Discovers the ``cruxible.publisher`` ``provider_file`` entry point rather
        than duplicating wheel packaging inside ``cruxible-client`` or importing
        the daemon package directly.
        """

        from importlib.metadata import entry_points

        eps = entry_points(group="cruxible.publisher").select(name="provider_file")
        publisher_ep = next(iter(eps), None)
        if publisher_ep is None:
            raise PipelineError(
                "publish_provider() requires the cruxible package in this environment; "
                f"run `cruxible provider publish {file} --pipeline {self.name}` instead"
            )
        publish_provider_file = publisher_ep.load()

        # Default fn from the bound Python function on this Pipeline when omitted.
        effective_fn = fn
        if effective_fn is None and self._fn is not None:
            bound_name = getattr(self._fn, "__name__", None)
            if isinstance(bound_name, str) and bound_name and bound_name != "<lambda>":
                effective_fn = bound_name

        # Validate the reducer file and target function via AST BEFORE touching daemon
        # state (so an invalid fn= never commits an additive shape-definition half-generation).
        reducer_path = Path(file)
        _validate_pipeline_reducer_source(reducer_path, fn=effective_fn)

        # Resolve caller's selector against a pinned session BEFORE branching on
        # additive definitions, keeping internal post-acceptance receipt coordinates
        # strictly separate from caller-supplied selectors.
        caller_at: str | None = self._cx._resolve_source_at(at) if self._cx._pinned else at
        publish_at: str | None = caller_at

        synth = self._synthesize()
        plan = synth.plan
        # An initial pipeline is registered before its first publish. For a successor,
        # establish only its new immutable vocabulary before building the new reducer.
        # The Procedure, QueryDefinitions, evidence rules, Lines and Mandates move
        # together in tx.stage. Check actual provider definitions rather than
        # plan.created_artifacts so a retry when only a QueryDefinition remains to be
        # created never prepares or submits an empty changeset.
        if f"Procedure:{self.name}" in plan.revised_artifacts and _has_provider_definitions(synth):
            provider_defs = _provider_definition_inputs(synth)
            if provider_defs:
                self._assert_coordinate_current()
                if wheelhouse is not None and not Path(wheelhouse).is_dir():
                    raise PipelineError(f"--wheelhouse {wheelhouse} is not a directory")
                if self._cx._pinned:
                    if self.coordinate != self._cx.coordinate:
                        raise PipelineError(
                            "Staging reducer definitions requires the pipeline publish coordinate."
                        )
                elif caller_at is not None:
                    from cruxible_client.contracts.get_reads import GetRequest

                    selected = self._cx._client.get(
                        self._cx._instance_id,
                        request=GetRequest(
                            ref=f"Procedure:{self.name}",
                            detail="proof",
                            at=caller_at,
                            surface="sdk",
                            full_coordinate=True,
                        ),
                    )
                    if (
                        selected.accepted_coordinate is None
                        or selected.accepted_coordinate.git_oid != self.coordinate.git_oid
                    ):
                        raise PipelineError(
                            "Staging reducer definitions requires the pipeline publish coordinate."
                        )
                with self._cx.tx(
                    because=f"Define reducer shapes for {plan.capability_ref}.",
                    dry_run=bool(dry_run),
                    at=self.coordinate,
                ) as tx:
                    tx.add_definitions(*provider_defs)
                receipt = tx.receipt
                assert receipt is not None
                if dry_run or receipt.status not in ("accepted", "unchanged"):
                    return receipt
                if receipt.coordinate is not None:
                    publish_at = receipt.coordinate.git_oid
                    if not self._cx._pinned:
                        self._coordinate = AcceptedCoordinate.model_validate(
                            receipt.coordinate.model_dump(mode="json")
                        )
                        self._cached_synth = None
                        self._cached_synth_strict = False

        published = publish_provider_file(
            self._cx._client,
            self._cx._instance_id,
            reducer_path,
            name=name,
            version=version,
            move=move,
            only=tuple(sorted(set(only))),
            control_domain=control_domain,
            wheelhouse=wheelhouse,
            runtime_wheel=None if runtime_wheel is None else Path(runtime_wheel),
            dependency_wheels=tuple(Path(p) for p in dependency_wheels),
            build_dependency_wheels=tuple(Path(p) for p in build_dependency_wheels),
            declares=None if declares is None else Path(declares),
            offline=offline,
            dry_run=dry_run,
            at=publish_at,
            pipeline=self.name,
            capability=plan.capability_ref,
            pipeline_meta=synth.reducer_metadata,
            fn=effective_fn,
        )
        # Refresh this draft's coordinate and clear cached synthesis after a non-dry-run
        # publish so a subsequent retry or tx.stage(pipe, ...) re-synthesizes at head.
        if not dry_run and not self._cx._pinned:
            head = self._cx._client.head(self._cx._instance_id)
            if head.coordinate is not None:
                self._coordinate = AcceptedCoordinate.model_validate(
                    head.coordinate.model_dump(mode="json")
                )
                self._last_preview = None
                self._cached_synth = None
                self._cached_synth_strict = False
        return published


def build_pipeline_target(
    *,
    subject_kind: str,
    coordinate: AcceptedCoordinate,
    instance_id: str,
    key_specs: Sequence[PipelineKeyPartSpec],
    field_specs: Sequence[PipelineFieldSpec],
    create: Literal["never", "if_absent"] = "if_absent",
    records_name: str | None = None,
    from_step: str | None = None,
) -> PipelineTarget:
    """Validate and freeze one ``PipelineTarget`` for an accepted ``SubjectKind``."""

    if not key_specs:
        raise PipelineError(
            f"{subject_kind!r} has no SubjectKind key parts; pipeline emit() requires a keyed "
            "SubjectKind"
        )
    if not field_specs:
        raise PipelineError(f"{subject_kind!r}: emit(fields=...) requires at least one field")
    key_names = {kp.name for kp in key_specs}
    key_source_fields = {kp.source_field for kp in key_specs}
    key_predicates = {kp.predicate for kp in key_specs}
    seen_row_fields: set[str] = set()
    seen_predicates: set[str] = set()
    for f in field_specs:
        _check_field_identifier(f.row_field, label="emitted field name")
        if f.row_field in seen_row_fields:
            raise PipelineError(f"{subject_kind!r}: duplicate emitted field name {f.row_field!r}")
        seen_row_fields.add(f.row_field)
        if f.predicate in seen_predicates:
            raise PipelineError(f"{subject_kind!r}: duplicate emitted ClaimType {f.predicate!r}")
        seen_predicates.add(f.predicate)
        if create != "never" and f.predicate in key_predicates:
            raise PipelineError(
                f"{subject_kind!r}: do not include key ClaimType {f.predicate!r} in "
                f"emit(fields=...) when create={create!r}; Subject creation writes key "
                "ClaimTypes automatically from the record key"
            )
        if f.row_field in key_names or f.row_field in key_source_fields:
            raise PipelineError(
                f"{subject_kind!r}: emitted field {f.row_field!r} collides with a key part name; "
                "layout records require key parts and row fields to be disjoint"
            )
    if records_name is not None:
        _check_field_identifier(records_name, label="records name")
    return PipelineTarget(
        subject_kind=subject_kind,
        create=create,
        key_parts=tuple(key_specs),
        fields=tuple(field_specs),
        coordinate=coordinate,
        instance_id=instance_id,
        records_name=records_name,
        from_step=from_step,
    )


def _is_subject_type(obj: object) -> bool:
    from cruxible_client.authoring.schema import Subject

    return isinstance(obj, type) and issubclass(obj, Subject) and obj is not Subject


def _head_coord(cx: Cruxible) -> AcceptedCoordinate:
    if cx._pinned:
        return cx.coordinate
    head = cx._client.head(cx._instance_id).coordinate
    coordinate = AcceptedCoordinate.model_validate(head.model_dump(mode="json"))
    cx._observe_read(coordinate, expected=None)
    return coordinate


def _role_str(raw: object) -> ClaimRoleName:
    val = raw.value if isinstance(raw, Enum) else str(raw)
    if val not in ("normative", "observation", "derivation"):
        raise PipelineError(f"unsupported claim role {raw!r}")
    return cast(ClaimRoleName, val)


def _fetch_kind_and_types(
    cx: Cruxible,
    kind: str,
    *,
    coordinate: AcceptedCoordinate,
    pending_definitions: Sequence[WriteDefinitionInput] = (),
) -> tuple[OrientSubjectKind | None, dict[str, ClaimType]]:
    from cruxible_client.contracts import ORIENT_MAX_LIMIT
    from cruxible_client.contracts.get_reads import GetRequest
    from cruxible_client.contracts.orient import OrientSubjectKind

    sk_info: OrientSubjectKind | None = None
    sk_retired = False
    claim_types: dict[str, ClaimType] = {}
    shadowed_preds: set[str] = set()

    for defn in pending_definitions:
        if isinstance(defn, SubjectKindInput) and defn.name == kind:
            if defn.retire:
                sk_info = None
                sk_retired = True
            else:
                sk_retired = False
                sk_info = OrientSubjectKind(
                    kind=defn.name,
                    rule="minted" if defn.minted else "keys",
                    keys=tuple(defn.keys),
                )
        elif isinstance(defn, ClaimTypeInput):
            ct = defn.claim_type
            shadowed_preds.add(ct.predicate)
            if ct.lifecycle.state == "live" and kind in ct.allowed_subject_kinds:
                claim_types[ct.predicate] = ct
            else:
                claim_types.pop(ct.predicate, None)
        elif isinstance(defn, ClaimTypeSuccessionInput):
            ct = defn.successor
            shadowed_preds.add(ct.predicate)
            if ct.lifecycle.state == "live" and kind in ct.allowed_subject_kinds:
                claim_types[ct.predicate] = ct
            else:
                claim_types.pop(ct.predicate, None)

    if sk_info is None and not sk_retired:
        cursor: str | None = None
        while True:
            page = cx._client.orient(
                cx._instance_id,
                section="subject_kinds",
                limit=ORIENT_MAX_LIMIT,
                cursor=cursor,
                at=coordinate,
                surface="sdk",
            )
            for row in page.subject_kinds or ():
                if row.kind == kind:
                    sk_info = row
                    break
            if sk_info is not None or not page.truncated or page.next_cursor is None:
                break
            cursor = page.next_cursor

    predicates_to_read: list[str] = []
    cursor = None
    while True:
        page = cx._client.orient(
            cx._instance_id,
            section="claim_types",
            limit=ORIENT_MAX_LIMIT,
            cursor=cursor,
            at=coordinate,
            surface="sdk",
        )
        for ct_row in page.claim_types or ():
            if ct_row.predicate in claim_types or ct_row.predicate in shadowed_preds:
                continue
            if ct_row.predicate.startswith(f"{kind}.") or (
                sk_info is not None and ct_row.predicate in sk_info.keys
            ):
                predicates_to_read.append(ct_row.predicate)
        if not page.truncated or page.next_cursor is None:
            break
        cursor = page.next_cursor

    for pred in sorted(set(predicates_to_read)):
        got = cx._client.get(
            cx._instance_id,
            request=GetRequest(
                ref=f"ClaimType:{pred}",
                detail="proof",
                at=coordinate.git_oid,
                surface="sdk",
            ),
        )
        proof = got.proof
        if isinstance(proof, Mapping) and isinstance(proof.get("envelope"), Mapping):
            ct = ClaimType.model_validate(proof["envelope"])
            if kind in ct.allowed_subject_kinds and ct.lifecycle.state == "live":
                claim_types[ct.predicate] = ct

    return sk_info, claim_types


def build_subject_pipeline_target(
    cx: Cruxible,
    model_or_kind: type[Subject] | str,
    *,
    fields: Sequence[str] | Mapping[str, str] | None = None,
    create: Literal["never", "if_absent"] = "if_absent",
    role: ClaimRole | ClaimRoleName | None = None,
    replaces: Sequence[ClaimRole | ClaimRoleName] | None = None,
    key: Mapping[str, str] | None = None,
    records: str | None = None,
    from_step: str | None = None,
    label: str = "pipeline",
    pending_definitions: Sequence[WriteDefinitionInput] | None = None,
    strict_drift: bool = False,
) -> PipelineTarget:
    """Build a canonical ``PipelineTarget`` from a ``Subject`` class or accepted kind name."""
    from cruxible_client.contracts.get_reads import GetRequest

    eff_pending = (
        current_tx_pending_definitions()
        if pending_definitions is None
        else tuple(pending_definitions)
    )
    pending_predicates: set[str] = set()
    for defn in eff_pending:
        if isinstance(defn, ClaimTypeInput):
            pending_predicates.add(defn.claim_type.predicate)
        elif isinstance(defn, ClaimTypeSuccessionInput):
            pending_predicates.add(defn.successor.predicate)

    coord = _head_coord(cx)
    is_model = _is_subject_type(model_or_kind)
    model: type[Subject] | None
    if is_model:
        model = cast("type[Subject]", model_or_kind)
        kind = model.subject_kind()
        schema_fields = model.subject_fields()
    elif isinstance(model_or_kind, str):
        model = None
        kind = model_or_kind
        schema_fields = {}
    else:
        raise TypeError(f"target expects a Subject subclass or kind string, got {model_or_kind!r}")

    sk_info, claim_types = _fetch_kind_and_types(
        cx, kind, coordinate=coord, pending_definitions=eff_pending
    )

    if sk_info is None:
        if model is None:
            raise PipelineError(
                f"no accepted SubjectKind declares {kind!r}; "
                "author it first or pass a Subject class"
            )
        if strict_drift:
            validate_model_vs_effective_schema_drift(
                model,
                sk_info=None,
                claim_types=claim_types,
                label=label,
            )
        key_infos = model.key_fields()
        if model.minted:
            raise PipelineError(
                f"SubjectKind {kind!r} is minted (no key ClaimTypes); pipeline targets require keys"
            )
        key_preds = tuple(kf.predicate for kf in key_infos) if key_infos else (f"{kind}.id",)
    else:
        if not sk_info.keys:
            if strict_drift and model is not None:
                validate_model_vs_effective_schema_drift(
                    model,
                    sk_info=sk_info,
                    claim_types=claim_types,
                    label=label,
                )
            raise PipelineError(
                f"SubjectKind {kind!r} is minted (no key ClaimTypes); pipeline targets require keys"
            )
        key_preds = tuple(sk_info.keys)

    key_map = {} if key is None else dict(key)
    key_specs: list[PipelineKeyPartSpec] = []
    for pred in key_preds:
        leaf = pred.rsplit(".", 1)[-1]
        if pred in claim_types:
            vtype = render_type(claim_types[pred].value)
        elif is_model and leaf in schema_fields:
            vtype = render_type(schema_fields[leaf].field_type)
        elif pred == f"{kind}.id":
            vtype = "string{min_len: 1}"
        else:
            raise PipelineError(f"key ClaimType {pred!r} for kind {kind!r} is not accepted")
        key_specs.append(
            PipelineKeyPartSpec(
                name=leaf,
                predicate=pred,
                value_type=vtype,
                source_field=key_map.get(leaf, leaf),
            )
        )

    key_pred_set = set(key_preds)
    orig_fields_arg = fields
    if fields is None:
        if is_model:
            field_pairs = [
                (info.name, info.predicate)
                for info in schema_fields.values()
                if info.predicate not in key_pred_set
            ]
        else:
            field_pairs = [
                (pred.rsplit(".", 1)[-1], pred)
                for pred in sorted(claim_types)
                if pred not in key_pred_set
            ]
    elif isinstance(fields, Mapping):
        field_pairs = [(str(k), str(v)) for k, v in fields.items()]
    else:
        field_pairs = [(str(entry).rsplit(".", 1)[-1], str(entry)) for entry in fields]

    resolved_predicates: list[str] = []
    for _rf, tf in field_pairs:
        resolved_predicates.append(
            tf
            if "." in tf
            else (schema_fields[tf].predicate if tf in schema_fields else f"{kind}.{tf}")
        )
    if strict_drift and model is not None:
        validate_model_vs_effective_schema_drift(
            model,
            sk_info=sk_info,
            claim_types=claim_types,
            target_predicates=tuple([*key_preds, *resolved_predicates]),
            label=label,
        )

    replaces_tuple: tuple[ClaimRoleName, ...] | None = (
        None if replaces is None else tuple(_role_str(item_role) for item_role in replaces)
    )
    field_specs: list[PipelineFieldSpec] = []
    for row_field, target_field in field_pairs:
        pred = (
            target_field
            if "." in target_field
            else (
                schema_fields[target_field].predicate
                if target_field in schema_fields
                else f"{kind}.{target_field}"
            )
        )
        if pred in key_pred_set and create != "never":
            raise PipelineError(
                f"{kind!r}: do not include key ClaimType {pred!r} in emit(fields=...); "
                "Subject creation writes key ClaimTypes automatically from the record key"
            )
        ct = claim_types.get(pred)
        if ct is None and "." in target_field and pred not in pending_predicates:
            try:
                got = cx._client.get(
                    cx._instance_id,
                    request=GetRequest(
                        ref=f"ClaimType:{pred}",
                        detail="proof",
                        at=coord.git_oid,
                        surface="sdk",
                    ),
                )
                proof = got.proof
                if isinstance(proof, Mapping) and isinstance(proof.get("envelope"), Mapping):
                    loaded = ClaimType.model_validate(proof["envelope"])
                    if loaded.lifecycle.state == "live" and kind in loaded.allowed_subject_kinds:
                        ct = loaded
            except Exception:
                ct = None

        matched_info = (
            next((i for i in schema_fields.values() if i.predicate == pred), None)
            or schema_fields.get(target_field)
            or schema_fields.get(row_field)
            if is_model
            else None
        )
        use_model_for_local_preview = (
            not strict_drift
            and matched_info is not None
            and ct is not None
            and pred not in pending_predicates
            and (
                render_type(parse_type(render_type(ct.value)))
                != render_type(parse_type(render_type(matched_info.field_type)))
                or ct.cardinality != matched_info.cardinality
            )
        )
        if ct is not None and not use_model_for_local_preview:
            permitted = tuple(_role_str(r) for r in ct.permitted_roles)
            ev_req: EvidenceRequirement = ct.evidence_requirement
            vtype_str = render_type(ct.value)
            cardinality: Literal["one", "many"] = ct.cardinality
        elif matched_info is not None:
            info = matched_info
            permitted = tuple(
                _role_str(r)
                for r in (info.spec.permitted_roles or (info.spec.role or "normative",))
            )
            ev_req = info.spec.evidence or ("captured" if permitted == ("observation",) else "self")
            vtype_str = render_type(info.field_type)
            cardinality = info.cardinality
        else:
            raise PipelineError(f"ClaimType {pred!r} is not declared on SubjectKind {kind!r}")

        is_optional = bool(matched_info.optional) if matched_info is not None else False

        chosen_role = _role_str(role or "observation")
        if chosen_role not in permitted:
            repair = (
                ' Declare Field(role="observation", ...) or '
                'permitted_roles=("normative", "observation") '
                'for automated facts under human overrides, or pass role="normative" explicitly '
                "on the target for delegated normative automation."
                if role is None and "normative" in permitted
                else ""
            )
            raise PipelineError(
                f"ClaimType {pred!r} does not permit role {chosen_role!r}; "
                f"permitted roles: {', '.join(permitted)}.{repair}"
            )
        field_specs.append(
            PipelineFieldSpec(
                row_field=row_field,
                predicate=pred,
                value_type=vtype_str,
                role=chosen_role,
                evidence_requirement=ev_req,
                cardinality=cardinality,
                replaces=replaces_tuple,
                optional=is_optional,
            )
        )

    built = build_pipeline_target(
        subject_kind=kind,
        create=create,
        key_specs=key_specs,
        field_specs=field_specs,
        coordinate=coord,
        instance_id=cx._instance_id,
        records_name=records,
        from_step=from_step,
    )
    from dataclasses import replace as _dc_replace

    return _dc_replace(
        built,
        _source_model=model_or_kind,
        _emit_options={
            "fields": orig_fields_arg,
            "create": create,
            "role": role,
            "replaces": replaces,
            "key": key,
            "records": records,
            "from_step": from_step,
            "label": label,
        },
    )


def _provider_definition_inputs(synth: _SynthesizedMembers) -> list[WriteDefinitionInput]:
    """Return only additive reducer shapes and Capability needed to publish a reducer."""
    out: list[WriteDefinitionInput] = []
    for c_name, c_ver, c_fields, c_desc in synth.contracts_to_author:
        field_inputs = {
            fname: (
                fspec
                if isinstance(fspec, ContractFieldInput)
                else ContractFieldInput(type=str(fspec))
            )
            for fname, fspec in c_fields.items()
        }
        out.append(
            ContractInput(
                kind="contract",
                name=c_name,
                version=c_ver,
                description=c_desc,
                fields=cast(dict[str, str | ContractFieldInput], field_inputs),
            )
        )
    for input_cc in synth.input_capture_contracts_to_author:
        out.append(
            CaptureContractInput(
                kind="capture_contract",
                capture_contract=input_cc,
            )
        )
    if synth.capture_contract_to_author is not None:
        out.append(
            CaptureContractInput(
                kind="capture_contract",
                capture_contract=synth.capture_contract_to_author,
            )
        )
    for extra_cc in synth.extra_capture_contracts_to_author:
        out.append(
            CaptureContractInput(
                kind="capture_contract",
                capture_contract=extra_cc,
            )
        )
    caps_to_emit: list[tuple[str, int, str, str, str]] = []
    if synth.capability_to_author is not None:
        caps_to_emit.append(synth.capability_to_author)
    caps_to_emit.extend(synth.extra_capabilities_to_author)
    for cap_name, cap_ver, cap_desc, in_ref, out_ref in caps_to_emit:
        out.append(
            CapabilityInput.model_validate(
                {
                    "kind": "capability",
                    "name": cap_name,
                    "version": cap_ver,
                    "description": cap_desc,
                    "effect": "pure",
                    "in": in_ref,
                    "out": out_ref,
                }
            )
        )
    return out


def _synth_to_inputs(
    pipe: Pipeline,
    *,
    pending_definitions: Sequence[WriteDefinitionInput] = (),
    strict_drift: bool = False,
) -> list[WriteDefinitionInput]:
    synth = pipe._synthesize(
        pending_definitions=pending_definitions,
        strict_drift=strict_drift,
    )
    out: list[WriteDefinitionInput] = _provider_definition_inputs(synth)
    for q_spec in synth.query_definitions_to_author:
        out.append(QueryDefinitionInput(kind="query_definition", query_definition=q_spec))
    for successor_ct in synth.claim_type_successions:
        out.append(
            ClaimTypeSuccessionInput(
                kind="claim_type_succession",
                successor=successor_ct,
                carry_all=True,
            )
        )
    out.append(ProcedureInput(kind="procedure", spec=synth.procedure_sequence.spec()))
    return out


def _definition_signature(defn: WriteDefinitionInput) -> str:
    return json.dumps(defn.model_dump(mode="json", by_alias=True), sort_keys=True)


def _capture_contract_input_name(item: CaptureContractInput) -> str:
    cc = item.capture_contract
    return cc.name if isinstance(cc, CaptureContractInputRecord) else cc.identity.name


def _validate_staged_file_input_capture_contract(
    pipeline_name: str,
    cc_name: str,
    item: CaptureContractInput,
) -> None:
    explicit = item.capture_contract
    lowered: CaptureContractAny
    if isinstance(explicit, CaptureContractInputRecord):
        try:
            lowered = lower_capture_contract_input(explicit, predecessor=None)
        except (CaptureFormatError, ValidationError) as exc:
            raise PipelineError(
                f"pipeline {pipeline_name!r}: staged CaptureContract "
                f"{cc_name!r} is incompatible with file_input: {exc}"
            ) from exc
    else:
        lowered = explicit
    _validate_file_input_capture_contract(pipeline_name, cc_name, lowered)


def _reconcile_explicit_capture_contract(
    existing_defs: list[WriteDefinitionInput],
    member: WriteDefinitionInput,
    *,
    auto_input_capture_contracts: dict[str, str],
) -> bool:
    """Replace an earlier auto-synthesized file_input CaptureContract when explicitly added."""

    if not isinstance(member, CaptureContractInput):
        return False
    cc_name = _capture_contract_input_name(member)
    owner_pipeline = auto_input_capture_contracts.get(cc_name)
    if owner_pipeline is None:
        return False
    _validate_staged_file_input_capture_contract(owner_pipeline, cc_name, member)
    for idx, existing in enumerate(existing_defs):
        if (
            isinstance(existing, CaptureContractInput)
            and _capture_contract_input_name(existing) == cc_name
        ):
            existing_defs[idx] = member
            auto_input_capture_contracts.pop(cc_name, None)
            return True
    return False


def _merge_evidence_rules(
    base_ct: ClaimType,
    extra_rules: Sequence[ClaimEvidenceAdmissionRule],
) -> ClaimType:
    """Merge additive pipeline evidence admission rules into ``base_ct`` without duplicating."""
    existing_by_id = {rule.rule_id: rule for rule in base_ct.evidence_admission_policy.rules}
    merged = list(base_ct.evidence_admission_policy.rules)
    changed = False
    for rule in extra_rules:
        if rule.rule_id in existing_by_id:
            continue
        merged.append(rule)
        existing_by_id[rule.rule_id] = rule
        changed = True
    if not changed:
        return base_ct
    merged.sort(key=lambda item: item.rule_id)
    new_policy = base_ct.evidence_admission_policy.model_copy(update={"rules": tuple(merged)})
    return base_ct.model_copy(update={"evidence_admission_policy": new_policy})


def _merge_staged_pipeline_definitions(
    existing_defs: list[WriteDefinitionInput],
    new_defs: Sequence[WriteDefinitionInput],
    *,
    pipeline: Pipeline,
    auto_input_capture_contracts: dict[str, str] | None = None,
) -> list[WriteDefinitionInput]:
    """Filter duplicate synthesized definitions and merge additive ClaimType evidence rules.

    Preserves explicit ``CaptureContractInput`` definitions already staged in the same
    transaction (refusing incompatible shapes/grades) and merges additive pipeline derived
    CaptureContract evidence admission rules directly into any already-staged
    ``ClaimTypeInput`` or ``ClaimTypeSuccessionInput`` (from ``tx.schema(...)``) so atomic
    schema + pipeline transactions never collide on ``claim-types/<pred>.json``.
    """

    synth = pipeline._last_synth or pipeline._synthesize()
    auto_input_cc_names = {rec.name for rec in synth.input_capture_contracts_to_author}
    seen_sigs = {_definition_signature(item) for item in existing_defs}
    existing_ccs: dict[str, CaptureContractInput] = {
        _capture_contract_input_name(item): item
        for item in existing_defs
        if isinstance(item, CaptureContractInput)
    }
    existing_ct_idx: dict[str, int] = {}
    for idx, existing_defn in enumerate(existing_defs):
        if isinstance(existing_defn, ClaimTypeInput):
            existing_ct_idx[existing_defn.claim_type.predicate] = idx
        elif isinstance(existing_defn, ClaimTypeSuccessionInput):
            existing_ct_idx[existing_defn.successor.predicate] = idx

    to_append: list[WriteDefinitionInput] = []
    for defn in new_defs:
        sig = _definition_signature(defn)
        if sig in seen_sigs:
            continue
        if isinstance(defn, ClaimTypeSuccessionInput):
            pred = defn.successor.predicate
            if pred in existing_ct_idx:
                target_idx = existing_ct_idx[pred]
                prev = existing_defs[target_idx]
                extra_rules = defn.successor.evidence_admission_policy.rules
                if isinstance(prev, ClaimTypeInput):
                    updated_ct = _merge_evidence_rules(prev.claim_type, extra_rules)
                    existing_defs[target_idx] = prev.model_copy(update={"claim_type": updated_ct})
                    continue
                if isinstance(prev, ClaimTypeSuccessionInput):
                    updated_ct = _merge_evidence_rules(prev.successor, extra_rules)
                    existing_defs[target_idx] = prev.model_copy(update={"successor": updated_ct})
                    continue
        if isinstance(defn, CaptureContractInput):
            defn_name = _capture_contract_input_name(defn)
            if defn_name in auto_input_cc_names and defn_name in existing_ccs:
                _validate_staged_file_input_capture_contract(
                    pipeline.name, defn_name, existing_ccs[defn_name]
                )
                continue
            existing_ccs[defn_name] = defn
            if auto_input_capture_contracts is not None and defn_name in auto_input_cc_names:
                auto_input_capture_contracts[defn_name] = pipeline.name
        seen_sigs.add(sig)
        to_append.append(defn)
    return to_append


def _procedure_exists(cx: Cruxible, name: str, *, coordinate: AcceptedCoordinate) -> bool:
    from cruxible_client._error_base import CoreError

    try:
        got = cx._get(f"Procedure:{name}", "proof", None, coordinate)  # noqa: SLF001
    except CoreError:
        return False
    return isinstance(got.proof, Mapping) and (
        isinstance(got.proof.get("envelope"), Mapping) or bool(got.proof.get("artifact_digest"))
    )


def _merge_reduce_bindings(
    *,
    override_bindings: Mapping[str, str] | None,
    provider: str | _HasProviderInstall | ProviderInstallResult | None,
    operation: str | None,
    step_names: Sequence[str] = (),
) -> dict[str, str]:
    merged: dict[str, str] = {}
    if override_bindings:
        merged.update({str(k): str(v) for k, v in override_bindings.items()})
    provider_str = _coerce_provider_ref(provider)
    if provider_str is not None:
        if step_names:
            if operation is not None:
                raise PipelineError(
                    "operation= cannot be used with a multi-step steps= pipeline; "
                    "pass provider= alone or explicit bindings={'derive_<step>': ...}."
                )
            for step_name in step_names:
                slot_name = f"derive_{step_name}"
                if slot_name not in merged:
                    merged[slot_name] = f"{provider_str}#{step_name}"
        elif "reduce" not in merged:
            merged["reduce"] = f"{provider_str}#{operation}" if operation else provider_str
    return merged


def _norm_socket_path(client: Any) -> str | None:
    raw = getattr(client, "socket_path", None)
    if not raw:
        return None
    return str(Path(raw).expanduser().resolve())


def _same_instance_session(left: Cruxible, right: Cruxible) -> bool:
    if left is right:
        return True
    if left._instance_id != right._instance_id:
        return False
    left_client = getattr(left, "_client", None)
    right_client = getattr(right, "_client", None)
    if left_client is right_client:
        return True
    if getattr(left_client, "base_url", None) != getattr(right_client, "base_url", None):
        return False
    if _norm_socket_path(left_client) != _norm_socket_path(right_client):
        return False
    left_inner = getattr(getattr(left_client, "_client", None), "_client", None)
    right_inner = getattr(getattr(right_client, "_client", None), "_client", None)
    left_app = getattr(left_inner, "app", None)
    right_app = getattr(right_inner, "app", None)
    if left_app is not None or right_app is not None:
        return left_app is right_app
    return True


def _assert_pipeline_belongs_to(cx: Cruxible, pipe: Pipeline) -> None:
    if not _same_instance_session(pipe._cx, cx):
        raise PipelineError(
            f"Pipeline {pipe.name!r} was created on instance {pipe._cx._instance_id!r} "
            f"and cannot be staged on a transaction for instance {cx._instance_id!r}."
        )


def _expected_pipeline_coordinate(pipe: Pipeline) -> AcceptedCoordinate:
    return cast(AcceptedCoordinate, pipe._coordinate)


def _resolve_allow_create(
    pipe: Pipeline,
    allow_create: bool | Sequence[str | type[Subject]],
) -> tuple[str, ...]:
    """Normalize ``allow_create=`` for ``tx.stage()`` / ``compile_pipeline_definitions()``."""
    from cruxible_client.authoring.schema import Subject

    if isinstance(allow_create, bool):
        if not allow_create:
            return ()
        return tuple(
            sorted(
                {target.subject_kind for _rs, target in pipe.outputs if target.create != "never"}
            )
        )
    if isinstance(allow_create, str):
        return (allow_create,)
    if isinstance(allow_create, type) and issubclass(allow_create, Subject):
        return (allow_create.subject_kind(),)
    kinds: list[str] = []
    for entry in allow_create:
        if isinstance(entry, type) and issubclass(entry, Subject):
            kinds.append(entry.subject_kind())
        elif isinstance(entry, str):
            kinds.append(entry)
        else:
            raise TypeError(
                "allow_create= expects bool, Subject subclass, kind string, or sequence thereof; "
                f"got {type(entry).__name__}"
            )
    return tuple(sorted(set(kinds)))


def _normalize_mandate_name(name: str) -> str:
    return name.removeprefix("ProcedureMandate:").removeprefix("Mandate:")


def _resolve_scope_option(
    pipe: Pipeline,
    scope: Literal["preserve", "from_pipeline"] | Sequence[Any] | None,
    *,
    default_mode: Literal["preserve", "from_pipeline"],
    preserved_mandate: tuple[str, tuple[MandateScopeAuthoring, ...]] | None,
) -> tuple[Literal["preserve", "from_pipeline", "explicit"], tuple[MandateScopeAuthoring, ...]]:
    """Resolve ``scope=`` into its effective mode and validated ``MandateScopeAuthoring`` tuple."""

    if scope is None:
        mode: Literal["preserve", "from_pipeline"] = default_mode
        if mode == "from_pipeline":
            return "from_pipeline", _pipeline_scope_items(pipe)
        if preserved_mandate is None:
            raise PipelineError(
                "scope='preserve' requires an existing Mandate to preserve scope from."
            )
        m_name, preserved_items = preserved_mandate
        _validate_preserved_scope_covers_pipeline(pipe, preserved_items, mandate_name=m_name)
        return "preserve", preserved_items
    if isinstance(scope, str):
        if scope == "from_pipeline":
            return "from_pipeline", _pipeline_scope_items(pipe)
        if scope == "preserve":
            if preserved_mandate is None:
                raise PipelineError(
                    "scope='preserve' is only valid when renewing or replacing an existing Mandate."
                )
            m_name, preserved_items = preserved_mandate
            _validate_preserved_scope_covers_pipeline(pipe, preserved_items, mandate_name=m_name)
            return "preserve", preserved_items
        raise PipelineError(
            f"Unsupported scope={scope!r}; expected 'preserve', 'from_pipeline', or a sequence "
            "of MandateScopeAuthoring entries."
        )
    explicit_items = tuple(MandateScopeAuthoring.model_validate(item) for item in scope)
    if not explicit_items:
        raise PipelineError("Explicit settle mandate scope requires at least one ClaimType.")
    return "explicit", explicit_items


def _should_infer_code_on_revision(
    cx: Cruxible,
    pipe: Pipeline,
    closure: Any,
    override_lines: set[str],
) -> bool:
    """Return True when revising a carried Line backed by a CAS Python provider with real fn(s)."""
    if pipe._steps is not None:
        if not all(
            inspect.isfunction(spec.fn) and spec.fn.__name__ != "<lambda>"
            for spec in pipe._steps.values()
        ):
            return False
    else:
        fn = pipe._fn
        if fn is None or not inspect.isfunction(fn) or fn.__name__ == "<lambda>":
            return False
    for line_name in override_lines:
        spec = closure.line_specs.get(line_name)
        if spec is None:
            continue
        reduce_binding = spec.bindings.get("reduce")
        if reduce_binding is None:
            reduce_binding = next(
                (b for sname, b in sorted(spec.bindings.items()) if sname.startswith("derive_")),
                None,
            )
        if reduce_binding is None:
            continue
        try:
            got = cx._get(reduce_binding.build.target.qualified, "proof", None, pipe.coordinate)
            proof = got.proof if isinstance(got.proof, Mapping) else None
            env = proof.get("envelope") if isinstance(proof, Mapping) else None
            if isinstance(env, Mapping) and env.get("artifact_format") == "cruxible-provider-v8":
                return True
        except Exception:
            continue
    return False


def compile_pipeline_definitions(
    cx: Cruxible,
    pipe: Pipeline,
    *,
    bindings: Mapping[str, str] | None = None,
    provider: str | _HasProviderInstall | ProviderInstallResult | None = None,
    operation: str | None = None,
    parameters: Mapping[str, Any] | None = None,
    mandate: PipelineMandateMode | None = None,
    allow_create: bool | Sequence[str | type[Subject]] | None = None,
    expires: str | timedelta | datetime | None = None,
    expires_at: str | datetime | None = None,
    valid_from: str | datetime | None = None,
    schedule: AuthoringTriggerSchedule | None = None,
    carry_lines: bool = True,
    renew_mandate: bool = False,
    replace_mandate: str | None = None,
    scope: Literal["preserve", "from_pipeline"] | Sequence[Any] | None = None,
    line_name: str | None = None,
    mandate_name: str | None = None,
    trigger_name: str | None = None,
    findings: LineFindings | None = None,
    prior_retired_mandates: frozenset[str] = frozenset(),
    code: str | Path | None = None,
    fn_name: str | None = None,
    provider_name: str | None = None,
    lock: str | Path | None = None,
    dependency_wheels: Sequence[str | Path] = (),
    wheelhouse: str | Path | None = None,
    offline: bool = False,
    extras: Sequence[str] = (),
    wheel_source: str | Path | None = None,
    pending_definitions: Sequence[WriteDefinitionInput] = (),
    dry_run: bool = False,
    expect_new: bool = False,
    expect_existing: bool = False,
    _allow_type_drift: bool = False,
    _cli_target: str | None = None,
    _grant_preview_out: list[LineGrantPreview] | None = None,
    _resolved_pipe_out: list[Pipeline] | None = None,
    _resolved_code_out: list[ResolvedPipelineCode] | None = None,
    _resolved_out: list[Any] | None = None,
) -> tuple[str, tuple[WriteDefinitionInput, ...]]:
    """Compile a new pipeline registration or atomic single-tx pipeline succession."""
    if not isinstance(pipe, Pipeline):
        raise TypeError(
            f"tx.stage() expects a Pipeline from cx.pipeline(...) or Pipeline(...), "
            f"got {type(pipe).__name__}"
        )
    reducer_slots = (
        tuple(f"derive_{s}" for s in pipe._step_order) if pipe._steps is not None else ("reduce",)
    )
    if code is not None and (
        provider is not None
        or (bindings is not None and any(slot in bindings for slot in reducer_slots))
    ):
        raise PipelineError(
            "Pass either code= or provider=/bindings, not both when staging a pipeline."
        )
    if mandate is not None and (
        not isinstance(mandate, str) or mandate not in _VALID_MANDATE_MODES
    ):
        raise PipelineError(
            f"Invalid mandate={mandate!r}; expected 'propose', 'settle', 'none', or None."
        )
    if operation is not None and provider is None:
        raise PipelineError("operation= requires provider= when staging a pipeline.")
    if trigger_name is not None and schedule is None:
        raise PipelineError("trigger_name= requires schedule= when staging a pipeline.")
    if expires is not None and expires_at is not None:
        raise PipelineError(
            "Pass either expires= or expires_at=, not both when staging a pipeline."
        )
    parsed_expires_at: datetime | None = (
        None if expires_at is None else _parse_iso_datetime(expires_at, label="expires_at=")
    )
    parsed_valid_from: datetime | None = (
        None if valid_from is None else _parse_iso_datetime(valid_from, label="valid_from=")
    )
    if mandate == "none" and (
        allow_create is not None
        or expires is not None
        or parsed_expires_at is not None
        or parsed_valid_from is not None
        or mandate_name is not None
        or replace_mandate is not None
        or scope is not None
    ):
        raise PipelineError(
            "mandate='none' cannot be combined with allow_create=, expires=, expires_at=, "
            "valid_from=, mandate_name=, replace_mandate=, or scope=."
        )
    if replace_mandate is not None and renew_mandate:
        raise PipelineError(
            "Pass either replace_mandate= (to retire an old Mandate and mint a fresh replacement) "
            "or renew_mandate=True (same-identity renewal), not both."
        )
    if expect_new and expect_existing:
        raise PipelineError(
            "Pass at most one of expect_new=True (--expect-new) or "
            "expect_existing=True (--expect-existing), not both."
        )

    eff_pending = tuple(pending_definitions)
    pipe = pipe._resolve_for_staging(
        cx,
        pending_definitions=eff_pending,
        strict_drift=True,
    )
    if not _allow_type_drift:
        from cruxible_client.authoring.pipeline_types import (
            check_pipeline_types_drift,
            format_pipeline_type_drift_error,
        )

        drift_report = check_pipeline_types_drift(
            cx,
            pipe,
            pending_definitions=eff_pending,
            code_path=code,
            cli_target=_cli_target,
        )
        if drift_report.drifted:
            raise PipelineError(format_pipeline_type_drift_error(pipe.name, drift_report))
    if _resolved_pipe_out is not None:
        _resolved_pipe_out.append(pipe)

    # Omitted mandate= on any new bound Line (or fresh replacement Mandate) ALWAYS
    # defaults to "propose"; automatic settlement requires explicit mandate="settle".
    # Same-identity renew_mandate=True on an existing settle grant preserves settle
    # unless the caller explicitly demotes with mandate="propose" or retires with "none".
    eff_mandate: PipelineMandateMode = "propose" if mandate is None else mandate
    renew_settle = renew_mandate and mandate in (None, "settle")
    explicit_expires: str | timedelta | datetime | None = (
        expires if expires is not None else parsed_expires_at
    )
    resolved_allow_create = (
        None if allow_create is None else _resolve_allow_create(pipe, allow_create)
    )
    eff_line_name = line_name or pipe.name
    clean_mandate_name = None if mandate_name is None else _normalize_mandate_name(mandate_name)
    clean_replace_mandate = (
        None if replace_mandate is None else _normalize_mandate_name(replace_mandate)
    )
    eff_mandate_name = clean_mandate_name or f"{eff_line_name}.mandate"
    eff_trigger_name = trigger_name or f"{eff_line_name}.trigger"
    eff_bindings = _merge_reduce_bindings(
        override_bindings=bindings,
        provider=provider,
        operation=operation,
        step_names=pipe._step_order,
    )
    has_line_options = bool(
        eff_bindings
        or code is not None
        or schedule is not None
        or line_name is not None
        or parameters is not None
        or mandate is not None
        or resolved_allow_create is not None
        or explicit_expires is not None
        or parsed_valid_from is not None
        or clean_mandate_name is not None
        or clean_replace_mandate is not None
        or scope is not None
        or trigger_name is not None
        or findings is not None
    )

    members: list[WriteDefinitionInput] = _synth_to_inputs(
        pipe,
        pending_definitions=eff_pending,
        strict_drift=True,
    )
    exists = _procedure_exists(cx, pipe.name, coordinate=pipe.coordinate)
    if expect_new and exists:
        raise PipelineError(
            f"pipeline {pipe.name!r}: expected a new pipeline (--expect-new), but "
            f"Procedure:{pipe.name} already exists at {pipe.coordinate.git_oid}. "
            "Repair: omit --expect-new or pass --expect-existing to revise the existing pipeline."
        )
    if expect_existing and not exists:
        raise PipelineError(
            f"pipeline {pipe.name!r}: expected an existing pipeline (--expect-existing), but "
            f"Procedure:{pipe.name} does not exist at {pipe.coordinate.git_oid}. "
            "Repair: omit --expect-existing or pass --expect-new to create the pipeline."
        )
    resolved_code: ResolvedPipelineCode | None = None

    def _attach_code_member(code_obj: ResolvedPipelineCode) -> None:
        nonlocal resolved_code
        resolved_code = code_obj
        if _resolved_code_out is not None:
            _resolved_code_out.append(code_obj)
        prov_input = build_provider_code_input(
            cx,
            code_obj,
            compiled_defs=members,
            pipe=pipe,
            dry_run=dry_run,
        )
        members.append(prov_input)
        if pipe._steps is not None and code_obj.step_functions:
            for step_name, _fn_n in code_obj.step_functions:
                eff_bindings[f"derive_{step_name}"] = f"{code_obj.provider_name}#{step_name}"
        else:
            eff_bindings["reduce"] = f"{code_obj.provider_name}#{code_obj.operation_name}"

    eval_now: datetime | None = None

    def _shared_clock_now() -> datetime:
        nonlocal eval_now
        if eval_now is None:
            eval_now = cx._clock()  # noqa: SLF001
        return eval_now

    def _emit_grant_preview(
        final_defs: Sequence[WriteDefinitionInput],
    ) -> LineGrantPreview | None:
        if _grant_preview_out is None and _resolved_out is None:
            return None
        preview = build_line_grant_preview(
            cx,
            pipe=pipe,
            compiled_defs=final_defs,
            line_name=eff_line_name,
            explicit_mandate=mandate,
            explicit_expires=explicit_expires,
            explicit_valid_from=parsed_valid_from,
            explicit_scope=scope,
            explicit_allow_create=allow_create,
            resolved_code=resolved_code,
            coordinate=pipe.coordinate,
            now=_shared_clock_now(),
        )
        if preview is not None and _grant_preview_out is not None:
            _grant_preview_out.append(preview)
        return preview

    def _emit_resolved_output(
        final_defs: Sequence[WriteDefinitionInput],
        *,
        grant_preview: LineGrantPreview | None,
    ) -> None:
        if _resolved_out is None:
            return
        from cruxible_client.authoring.resolved_output import resolved_from_pipeline_staging

        _resolved_out.append(
            resolved_from_pipeline_staging(
                cx,
                pipe=pipe,
                compiled_defs=final_defs,
                grant_preview=grant_preview,
                resolved_code=resolved_code,
                explicit_line_name=line_name,
                explicit_mandate=mandate,
                explicit_expires=explicit_expires,
                explicit_valid_from=parsed_valid_from,
                explicit_scope=scope,
                explicit_allow_create=allow_create,
                explicit_parameters=parameters,
                explicit_bindings=bindings,
                explicit_provider=provider,
                explicit_provider_name=provider_name,
                explicit_wheel_source=wheel_source,
                base_coordinate=pipe.coordinate,
                now=_shared_clock_now(),
            )
        )

    if code is not None:
        _attach_code_member(
            resolve_pipeline_code(
                pipe,
                code=code,
                fn_name=fn_name,
                provider_name=provider_name,
                lock=lock,
                dependency_wheels=dependency_wheels,
                wheelhouse=wheelhouse,
                offline=offline,
                extras=extras,
                wheel_source=wheel_source,
            )
        )

    if exists:
        from cruxible_client.authoring.automation import (
            _compute_succession_closure,
            _line_acquisition_for_carry,
            _line_bindings_for_carry,
            _line_budgets_for_carry,
            _line_secrets_for_carry,
            _mandate_condition_to_authoring,
            _mandate_scope_to_authoring,
            _propose_namespace_for_demoted,
            _renewed_settle_mandate_input,
        )

        if not carry_lines:
            if has_line_options:
                raise PipelineError(
                    "Cannot pass Line, Mandate, or Trigger options when carry_lines=False "
                    f"while succeeding pipeline {pipe.name!r}."
                )
            _emit_resolved_output(members, grant_preview=None)
            return pipe.name, tuple(members)

        closure = _compute_succession_closure(
            cx,
            name=pipe.name,
            procedure=pipe,
            coordinate=pipe.coordinate,
            carry_lines=carry_lines,
            renew_mandate=renew_settle,
        )
        if closure.affected_lines:
            affected_names = [line_summary.name for line_summary in closure.affected_lines]
            if line_name is not None:
                if line_name not in affected_names:
                    raise PipelineError(
                        f"line_name={line_name!r} is not bound to pipeline {pipe.name!r} "
                        f"(carried lines: {', '.join(affected_names)})."
                    )
                override_lines = {line_name}
            else:
                if len(affected_names) > 1 and (
                    parameters is not None
                    or schedule is not None
                    or clean_mandate_name is not None
                    or clean_replace_mandate is not None
                    or mandate is not None
                    or resolved_allow_create is not None
                    or explicit_expires is not None
                    or parsed_valid_from is not None
                    or scope is not None
                    or bool(eff_bindings)
                    or findings is not None
                ):
                    raise PipelineError(
                        f"Pipeline {pipe.name!r} has multiple carried lines "
                        f"({', '.join(affected_names)}); pass line_name= to target one Line "
                        "for bindings=, provider=, parameters=, mandate=, allow_create=, "
                        "expires=, expires_at=, valid_from=, schedule=, mandate_name=, "
                        "replace_mandate=, scope=, or findings=."
                    )
                override_lines = set(affected_names)

            active_on_override = [
                m.name for m in closure.affected_mandates if m.line in override_lines
            ]
            effective_replace_mandate: str | None = None
            if clean_replace_mandate is not None:
                if clean_replace_mandate not in active_on_override:
                    raise PipelineError(
                        f"replace_mandate={replace_mandate!r} does not match an active Mandate on "
                        f"targeted line(s): {', '.join(sorted(override_lines))}."
                    )
                if clean_mandate_name is None or clean_mandate_name == clean_replace_mandate:
                    raise PipelineError(
                        f"replace_mandate={clean_replace_mandate!r} requires a fresh mandate_name= "
                        f"distinct from {clean_replace_mandate!r} (same-identity Mandate carries "
                        "across a Line move remain governed by carried_grant_must_propose)."
                    )
                if explicit_expires is None:
                    raise PipelineError(
                        f"Replacing Mandate {clean_replace_mandate!r} with fresh Mandate "
                        f"{clean_mandate_name!r} requires an explicit expires= (duration such as "
                        "'P30D' or timedelta) or expires_at= (ISO-8601 timestamp or UTC datetime); "
                        "no default validity window or previous-span copy is applied."
                    )
                effective_replace_mandate = clean_replace_mandate
            elif clean_mandate_name is not None:
                if clean_mandate_name not in active_on_override:
                    retired_on_override = [
                        name for name in active_on_override if name in prior_retired_mandates
                    ]
                    if len(retired_on_override) == 1:
                        if explicit_expires is None:
                            raise PipelineError(
                                f"Replacing retired Mandate {retired_on_override[0]!r} with fresh "
                                f"Mandate {clean_mandate_name!r} requires an explicit expires= "
                                "(duration such as 'P30D' or timedelta) or expires_at= (ISO-8601 "
                                "timestamp or UTC datetime); no default validity window or "
                                "previous-span copy is applied."
                            )
                        effective_replace_mandate = retired_on_override[0]
                    elif len(retired_on_override) > 1:
                        raise PipelineError(
                            f"Multiple active Mandates were retired in this tx "
                            f"({', '.join(sorted(retired_on_override))}); pass replace_mandate= "
                            f"explicitly alongside mandate_name={mandate_name!r}."
                        )
                    else:
                        raise PipelineError(
                            f"mandate_name={mandate_name!r} does not match an active Mandate on "
                            f"targeted line(s): {', '.join(sorted(override_lines))}. "
                            "To replace an existing Mandate with a fresh identity in one governed "
                            "proposal, pass replace_mandate=<existing> or call "
                            "tx.retire_mandate(<existing>) before tx.stage(...)."
                        )

            has_mandate_options = (
                mandate is not None
                or scope is not None
                or renew_mandate
                or resolved_allow_create is not None
                or explicit_expires is not None
                or parsed_valid_from is not None
            )
            if effective_replace_mandate is None:
                targeted_mandates = [
                    m_summary
                    for m_summary in closure.affected_mandates
                    if m_summary.line in override_lines
                    and m_summary.name not in prior_retired_mandates
                    and (clean_mandate_name is None or m_summary.name == clean_mandate_name)
                ]
                if has_mandate_options and not targeted_mandates:
                    raise PipelineError(
                        f"Targeted carried line(s) ({', '.join(sorted(override_lines))}) have no "
                        "active Mandate to update; omit mandate/scope/expiry options, or pass a "
                        "fresh mandate_name= with expires= when replacing a retired Mandate."
                    )
                for m_summary in targeted_mandates:
                    m_spec = closure.mandate_specs[m_summary.name]
                    if mandate == "settle" and not renew_mandate:
                        if m_spec.grants == "settle" and m_spec.scope:
                            raise PipelineError(
                                f"Mandate {m_summary.name!r} cannot keep mandate='settle' on an "
                                "ordinary carried Line move; pass renew_mandate=True with "
                                "expires= for same-identity renewal, or pass "
                                f"replace_mandate={m_summary.name!r}, mandate_name=<fresh_name>, "
                                "mandate='settle', expires=... for a fresh settle Mandate."
                            )
                        raise PipelineError(
                            f"Mandate {m_summary.name!r} currently grants {m_spec.grants!r} and "
                            "cannot be granted mandate='settle' in place during succession; pass "
                            f"replace_mandate={m_summary.name!r}, mandate_name=<fresh_name>, "
                            "mandate='settle', expires=... to mint a fresh scoped settle Mandate."
                        )
                    if renew_settle and (m_spec.grants != "settle" or not m_spec.scope):
                        raise PipelineError(
                            f"Mandate {m_summary.name!r} currently grants {m_spec.grants!r} (no "
                            "active settle scope to renew); pass "
                            f"replace_mandate={m_summary.name!r}, mandate_name=<fresh_name>, "
                            "mandate='settle', expires=... to replace it with a scoped settle "
                            "Mandate."
                        )
                    if scope is not None and not renew_settle:
                        if mandate == "propose":
                            raise PipelineError(
                                "scope= cannot be combined with mandate='propose'; omit scope= or "
                                f"pass replace_mandate={m_summary.name!r}, "
                                "mandate_name=<fresh_name>, mandate='settle', expires=... for a "
                                "scoped settle Mandate."
                            )
                        raise PipelineError(
                            f"scope= on carried Mandate {m_summary.name!r} requires "
                            "renew_mandate=True (for an active settle Mandate) or "
                            f"replace_mandate={m_summary.name!r}, mandate_name=<fresh_name>, "
                            "mandate='settle', expires=... for a fresh settle Mandate."
                        )

            if (
                resolved_code is None
                and provider is None
                and not any(slot in eff_bindings for slot in reducer_slots)
                and _should_infer_code_on_revision(cx, pipe, closure, override_lines)
            ):
                _attach_code_member(
                    resolve_pipeline_code(
                        pipe,
                        code=None,
                        fn_name=fn_name,
                        provider_name=provider_name,
                    )
                )

            for line_summary in closure.affected_lines:
                spec = closure.line_specs[line_summary.name]
                is_target = line_summary.name in override_lines
                carried_bindings = _line_bindings_for_carry(
                    spec,
                    old_slot_caps=closure.old_slot_caps,
                    new_slot_caps=closure.new_slot_caps,
                    override_bindings=(eff_bindings or None) if is_target else None,
                )
                carried_secrets = _line_secrets_for_carry(
                    spec,
                    old_slot_caps=closure.old_slot_caps,
                    new_slot_caps=closure.new_slot_caps,
                )
                carried_acq = _line_acquisition_for_carry(spec)
                carried_budgets = _line_budgets_for_carry(spec)
                line_params = (
                    dict(parameters)
                    if is_target and parameters is not None
                    else dict(cast(Mapping[str, Any], spec.parameters))
                )
                line_max_authority: Literal["observe", "propose", "settle"]
                if is_target and effective_replace_mandate is not None:
                    line_max_authority = "settle" if eff_mandate == "settle" else "propose"
                elif is_target and mandate in ("propose", "none"):
                    line_max_authority = "propose"
                else:
                    line_max_authority = spec.max_authority
                members.append(
                    LineInput(
                        kind="line",
                        name=line_summary.name,
                        procedure_name=pipe.name,
                        bindings=carried_bindings,
                        secrets=cast(Any, carried_secrets),
                        findings=(
                            findings if is_target and findings is not None else spec.findings
                        ),
                        acquisition=cast(Any, carried_acq),
                        max_authority=line_max_authority,
                        trigger_input=spec.trigger_input,
                        parameters=line_params,
                        budgets=cast(Any, carried_budgets),
                        occurrence_epoch=int(spec.occurrence_epoch),
                    )
                )
            for m_summary in closure.affected_mandates:
                m_spec = closure.mandate_specs[m_summary.name]
                if (
                    effective_replace_mandate is not None
                    and m_summary.name == effective_replace_mandate
                ):
                    assert clean_mandate_name is not None
                    if m_summary.name not in prior_retired_mandates:
                        members.append(
                            ProcedureMandateInput(
                                kind="procedure_mandate",
                                name=m_summary.name,
                                retire=True,
                            )
                        )
                    expires_str, expires_dt = _format_expires(explicit_expires)
                    if eff_mandate == "propose":
                        if scope is not None:
                            raise PipelineError(
                                "scope= requires explicit mandate='settle' when replacing a "
                                "Mandate."
                            )
                        create_kinds = (
                            resolved_allow_create
                            if resolved_allow_create is not None
                            else tuple(
                                sorted(
                                    {
                                        target.subject_kind
                                        for _rs, target in pipe.outputs
                                        if target.create == "if_absent"
                                    }
                                )
                            )
                        )
                        namespaces = tuple(
                            dict.fromkeys(["claims", *(f"subjects/{k}" for k in create_kinds)])
                        )
                        members.append(
                            ProcedureMandateInput(
                                kind="procedure_mandate",
                                name=clean_mandate_name,
                                line_name=m_summary.line,
                                grants="propose",
                                namespace=namespaces,
                                valid_from=parsed_valid_from,
                                expires=expires_str,
                                expires_at=expires_dt,
                            )
                        )
                    elif eff_mandate == "settle":
                        preserved_scope = _mandate_scope_to_authoring(m_spec.scope)
                        eff_scope_mode, scope_items = _resolve_scope_option(
                            pipe,
                            scope,
                            default_mode="from_pipeline",
                            preserved_mandate=(m_summary.name, preserved_scope),
                        )
                        if resolved_allow_create is not None:
                            create_kinds = resolved_allow_create
                        elif eff_scope_mode == "preserve":
                            create_kinds = tuple(sorted(set(m_spec.subject_creation)))
                        else:
                            create_kinds = tuple(
                                sorted(
                                    {
                                        target.subject_kind
                                        for _rs, target in pipe.outputs
                                        if target.create == "if_absent"
                                    }
                                )
                            )
                        members.append(
                            ProcedureMandateInput(
                                kind="procedure_mandate",
                                name=clean_mandate_name,
                                line_name=m_summary.line,
                                grants="settle",
                                namespace=("claims",),
                                valid_from=parsed_valid_from,
                                expires=expires_str,
                                expires_at=expires_dt,
                                scope=scope_items,
                                subject_scope=(
                                    m_spec.subject_scope if eff_scope_mode == "preserve" else None
                                ),
                                subjects=(
                                    m_spec.subjects if eff_scope_mode == "preserve" else None
                                ),
                                condition=(
                                    _mandate_condition_to_authoring(m_spec.condition)
                                    if eff_scope_mode == "preserve"
                                    else None
                                ),
                                subject_creation=create_kinds,
                            )
                        )
                    else:
                        raise PipelineError(
                            f"Unsupported mandate={eff_mandate!r} when replacing Mandate "
                            f"{m_summary.name!r}."
                        )
                    continue
                if m_summary.name in prior_retired_mandates:
                    # Caller already retired this Mandate explicitly earlier in the same tx.
                    continue
                is_target_mandate = m_summary.line in override_lines and (
                    clean_mandate_name is None or m_summary.name == clean_mandate_name
                )
                if is_target_mandate and eff_mandate == "none":
                    members.append(
                        ProcedureMandateInput(
                            kind="procedure_mandate",
                            name=m_summary.name,
                            retire=True,
                        )
                    )
                elif (
                    is_target_mandate
                    and renew_settle
                    and m_spec.grants == "settle"
                    and m_spec.scope
                ):
                    preserved_scope = _mandate_scope_to_authoring(m_spec.scope)
                    _eff_scope_mode, scope_items = _resolve_scope_option(
                        pipe,
                        scope,
                        default_mode="preserve",
                        preserved_mandate=(m_summary.name, preserved_scope),
                    )
                    renewed = _renewed_settle_mandate_input(
                        cx,
                        procedure=pipe,
                        mandate_name=m_summary.name,
                        line_name=m_summary.line,
                        mandate=m_spec,
                        mandate_expires=explicit_expires,
                        scope_override=scope_items,
                        valid_from_override=parsed_valid_from,
                    )
                    if resolved_allow_create is not None:
                        renewed = renewed.model_copy(
                            update={"subject_creation": resolved_allow_create}
                        )
                    members.append(renewed)
                else:
                    if is_target_mandate and scope is not None:
                        raise PipelineError(
                            "scope= requires explicit mandate='settle' (or renew_mandate=True "
                            "on an active settle Mandate)."
                        )
                    propose_ns = (
                        tuple(
                            dict.fromkeys(
                                ["claims", *(f"subjects/{k}" for k in resolved_allow_create)]
                            )
                        )
                        if is_target_mandate and resolved_allow_create is not None
                        else _propose_namespace_for_demoted(m_spec)
                    )
                    if is_target_mandate and explicit_expires is not None:
                        expires_str, expires_dt = _format_expires(explicit_expires)
                        members.append(
                            ProcedureMandateInput(
                                kind="procedure_mandate",
                                name=m_summary.name,
                                line_name=m_summary.line,
                                grants="propose",
                                namespace=propose_ns,
                                expires=expires_str,
                                expires_at=expires_dt,
                                valid_from=parsed_valid_from,
                                suspended=m_spec.suspended,
                            )
                        )
                    else:
                        carried_valid_from = (
                            parsed_valid_from
                            if is_target_mandate and parsed_valid_from is not None
                            else m_spec.valid_from
                        )
                        if carried_valid_from >= m_spec.expires_at:
                            raise PipelineError(
                                f"Mandate {m_summary.name!r} valid_from "
                                f"({carried_valid_from.isoformat()}) must be earlier than "
                                f"expires_at ({m_spec.expires_at.isoformat()}); pass expires= "
                                "explicitly to extend the Mandate window."
                            )
                        members.append(
                            ProcedureMandateInput(
                                kind="procedure_mandate",
                                name=m_summary.name,
                                line_name=m_summary.line,
                                grants="propose",
                                namespace=propose_ns,
                                valid_from=carried_valid_from,
                                expires_at=m_spec.expires_at,
                                suspended=m_spec.suspended,
                            )
                        )
            if schedule is not None:
                trig_line = next(iter(override_lines))
                members.append(
                    TriggerInput(
                        kind="trigger",
                        name=trigger_name or f"{trig_line}.trigger",
                        schedule=schedule,
                        line_name=trig_line,
                    )
                )
            preview = _emit_grant_preview(members)
            _emit_resolved_output(members, grant_preview=preview)
            return pipe.name, tuple(members)

    if clean_replace_mandate is not None:
        raise PipelineError(
            f"replace_mandate={replace_mandate!r} is only valid when succeeding an existing "
            f"pipeline with an active Mandate (pipeline {pipe.name!r} has no carried Lines)."
        )

    if has_line_options:
        if not eff_bindings:
            if pipe._fn is not None or pipe._steps is not None:
                _attach_code_member(
                    resolve_pipeline_code(
                        pipe,
                        code=None,
                        fn_name=fn_name,
                        provider_name=provider_name,
                    )
                )
            else:
                raise PipelineError(
                    f"Staging a Line, Mandate, or Trigger for {pipe.name!r} requires code=, "
                    "provider=, or bindings= (or bind fn= / steps= on the Pipeline for safe "
                    "single-file stdlib inference)."
                )
        max_auth: Literal["observe", "propose", "settle"] = (
            "settle" if eff_mandate == "settle" else "propose"
        )
        members.append(
            LineInput(
                kind="line",
                name=eff_line_name,
                procedure_name=pipe.name,
                bindings=eff_bindings,
                findings=findings or LineFindings(inbox=("item_held",)),
                max_authority=max_auth,
                parameters=dict(parameters) if parameters is not None else {},
            )
        )
        if eff_mandate != "none":
            create_expires = "P30D" if explicit_expires is None else explicit_expires
            expires_str, expires_dt = _format_expires(create_expires)
            create_kinds = (
                resolved_allow_create
                if resolved_allow_create is not None
                else tuple(
                    sorted(
                        {
                            target.subject_kind
                            for _rs, target in pipe.outputs
                            if target.create == "if_absent"
                        }
                    )
                )
            )
            if eff_mandate == "propose":
                if scope is not None:
                    raise PipelineError(
                        "scope= requires explicit mandate='settle' on a bound Line."
                    )
                propose_namespaces = tuple(
                    dict.fromkeys(["claims", *(f"subjects/{k}" for k in create_kinds)])
                )
                members.append(
                    ProcedureMandateInput(
                        kind="procedure_mandate",
                        name=eff_mandate_name,
                        line_name=eff_line_name,
                        grants="propose",
                        namespace=propose_namespaces,
                        valid_from=parsed_valid_from,
                        expires=expires_str,
                        expires_at=expires_dt,
                    )
                )
            elif eff_mandate == "settle":
                _eff_scope_mode, scope_items = _resolve_scope_option(
                    pipe,
                    scope,
                    default_mode="from_pipeline",
                    preserved_mandate=None,
                )
                members.append(
                    ProcedureMandateInput(
                        kind="procedure_mandate",
                        name=eff_mandate_name,
                        line_name=eff_line_name,
                        grants="settle",
                        namespace=("claims",),
                        valid_from=parsed_valid_from,
                        expires=expires_str,
                        expires_at=expires_dt,
                        scope=scope_items,
                        subject_creation=create_kinds,
                    )
                )
            else:
                raise PipelineError(
                    f"Unsupported mandate={eff_mandate!r} when staging bound Line "
                    f"{eff_line_name!r}."
                )
        if schedule is not None:
            members.append(
                TriggerInput(
                    kind="trigger",
                    name=eff_trigger_name,
                    schedule=schedule,
                    line_name=eff_line_name,
                )
            )
        preview = _emit_grant_preview(members)
        _emit_resolved_output(members, grant_preview=preview)
    else:
        _emit_resolved_output(members, grant_preview=None)

    return pipe.name, tuple(members)


__all__ = [
    "FilePipelineInput",
    "Pipeline",
    "PipelineError",
    "PipelineFieldSpec",
    "PipelineInput",
    "PipelineKeyPartSpec",
    "PipelineMandateMode",
    "PipelinePlan",
    "PipelineRefusalSpec",
    "PipelineStalePreviewError",
    "PipelineTarget",
    "PipelineTestRefusal",
    "PipelineTestResult",
    "PipelineTestStatus",
    "SourcePipelineInput",
    "StatePipelineInput",
    "build_pipeline_target",
    "build_subject_pipeline_target",
    "compile_pipeline_definitions",
]
