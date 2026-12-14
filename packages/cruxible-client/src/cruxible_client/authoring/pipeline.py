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
import sys
import types
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from enum import Enum
from pathlib import Path
from typing import (
    TYPE_CHECKING,
    Annotated,
    Any,
    ForwardRef,
    Literal,
    NotRequired,
    Protocol,
    Required,
    TypeAlias,
    Union,
    cast,
    get_args,
    get_origin,
    is_typeddict,
)

from pydantic import TypeAdapter, ValidationError

from cruxible_client.authoring.pipeline_staging import (
    CallableSourceSnapshot,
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
from cruxible_client.contracts.gate_outcome import GateOutcome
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


@dataclass(frozen=True)
class _ModuleTypeContext:
    typeddicts: dict[str, dict[str, ast.expr]]
    from_imports: dict[str, tuple[str | None, int, str]]
    module_imports: dict[str, str]
    subject_kinds: dict[str, str]
    subject_field_predicates: dict[str, dict[str, str]] = field(default_factory=dict)
    typeddict_optional_fields: dict[str, frozenset[str]] = field(default_factory=dict)
    # Enclosing lexical function/class AST scopes, ordered innermost to outermost,
    # so inner type-only imports shadow module-level runtime globals.
    local_scopes: tuple[_ModuleTypeContext, ...] = ()


@dataclass(frozen=True)
class _ResolvedRowTarget:
    model_or_kind: type[Subject] | str
    row_fields: tuple[str, ...] | None = None
    field_predicates: Mapping[str, str] | None = None
    optional_fields: frozenset[str] = frozenset()


def _annotation_text(ann: Any) -> str | None:
    if isinstance(ann, str):
        return ann
    if isinstance(ann, ForwardRef):
        return ann.__forward_arg__
    return None


def _extract_subject_field_predicates(stmt: ast.ClassDef) -> dict[str, str]:
    """Extract ``attr -> explicit predicate`` from ``Annotated[..., Field(predicate=...)]``."""
    preds: dict[str, str] = {}
    for item_stmt in stmt.body:
        if not (isinstance(item_stmt, ast.AnnAssign) and isinstance(item_stmt.target, ast.Name)):
            continue
        ann = item_stmt.annotation
        if not (
            isinstance(ann, ast.Subscript)
            and _ast_dotted_leaf(ann.value) == "Annotated"
            and isinstance(ann.slice, ast.Tuple)
        ):
            continue
        for meta in ann.slice.elts[1:]:
            if not (isinstance(meta, ast.Call) and _ast_dotted_leaf(meta.func) == "Field"):
                continue
            for kw in meta.keywords:
                if (
                    kw.arg == "predicate"
                    and isinstance(kw.value, ast.Constant)
                    and isinstance(kw.value.value, str)
                    and kw.value.value
                ):
                    preds[item_stmt.target.id] = kw.value.value
    return preds


def _is_type_checking_guard(test: ast.expr) -> bool:
    if isinstance(test, ast.Name) and test.id == "TYPE_CHECKING":
        return True
    return isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"


def _default_kind_from_cls_name(class_name: str) -> str:
    step = re.sub(r"(.)([A-Z][a-z]+)", r"\1_\2", class_name)
    return re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", step).lower()


def _ast_expr_allows_none(expr: ast.expr) -> bool:
    """Whether an AST annotation permits None (Optional[T], T | None, Union[T, None])."""
    if isinstance(expr, ast.Constant) and expr.value is None:
        return True
    if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.BitOr):
        return _ast_expr_allows_none(expr.left) or _ast_expr_allows_none(expr.right)
    if isinstance(expr, ast.Subscript):
        leaf = _ast_dotted_leaf(expr.value)
        if leaf in ("Annotated", "Required", "NotRequired"):
            inner = (
                expr.slice.elts[0]
                if isinstance(expr.slice, ast.Tuple) and expr.slice.elts
                else expr.slice
            )
            return _ast_expr_allows_none(inner)
        if leaf == "Optional":
            return True
        if leaf == "Union":
            elts = expr.slice.elts if isinstance(expr.slice, ast.Tuple) else [expr.slice]
            return any(_ast_expr_allows_none(e) for e in elts)
    return False


def _ast_field_is_optional(expr: ast.expr, *, default_optional: bool) -> bool:
    """Whether an AST TypedDict field is optional (NotRequired, total=False, or | None)."""
    cur = expr
    required_override: bool | None = None
    while isinstance(cur, ast.Subscript):
        leaf = _ast_dotted_leaf(cur.value)
        if leaf == "Annotated":
            if isinstance(cur.slice, ast.Tuple) and cur.slice.elts:
                cur = cur.slice.elts[0]
                continue
            break
        if leaf == "NotRequired":
            return True
        if leaf == "Required":
            required_override = False
            cur = cur.slice
            continue
        break
    if _ast_expr_allows_none(cur):
        return True
    return default_optional if required_override is None else required_override


def _parse_class_typeddict_fields(stmt: ast.ClassDef) -> dict[str, ast.expr] | None:
    is_td = any(
        (isinstance(b, ast.Name) and b.id == "TypedDict")
        or (isinstance(b, ast.Attribute) and b.attr == "TypedDict")
        for b in stmt.bases
    )
    if not is_td:
        return None
    fields: dict[str, ast.expr] = {}
    for item_stmt in stmt.body:
        if isinstance(item_stmt, ast.AnnAssign) and isinstance(item_stmt.target, ast.Name):
            fields[item_stmt.target.id] = item_stmt.annotation
    return fields


def _parse_class_typeddict_optional_fields(
    stmt: ast.ClassDef, fields: Mapping[str, ast.expr]
) -> frozenset[str]:
    total_false = any(
        kw.arg == "total" and isinstance(kw.value, ast.Constant) and kw.value.value is False
        for kw in stmt.keywords
    )
    return frozenset(
        name
        for name, expr in fields.items()
        if _ast_field_is_optional(expr, default_optional=total_false)
    )


def _extract_explicit_subject_kind(stmt: ast.ClassDef) -> str | None:
    for item_stmt in stmt.body:
        if isinstance(item_stmt, ast.Assign):
            for target in item_stmt.targets:
                if (
                    isinstance(target, ast.Name)
                    and target.id == "kind"
                    and isinstance(item_stmt.value, ast.Constant)
                    and isinstance(item_stmt.value.value, str)
                ):
                    return item_stmt.value.value
        elif (
            isinstance(item_stmt, ast.AnnAssign)
            and isinstance(item_stmt.target, ast.Name)
            and item_stmt.target.id == "kind"
            and isinstance(item_stmt.value, ast.Constant)
            and isinstance(item_stmt.value.value, str)
        ):
            return item_stmt.value.value
    return None


def _collect_scope_layer(
    body: Sequence[ast.stmt],
    *,
    outer_subject_kinds: Mapping[str, str],
    outer_field_predicates: Mapping[str, Mapping[str, str]],
) -> tuple[_ModuleTypeContext, dict[str, str], dict[str, dict[str, str]]]:
    typeddicts: dict[str, dict[str, ast.expr]] = {}
    typeddict_optional_fields: dict[str, frozenset[str]] = {}
    from_imports: dict[str, tuple[str | None, int, str]] = {}
    module_imports: dict[str, str] = {}
    raw_classes: list[ast.ClassDef] = []

    def _collect(stmts: Sequence[ast.stmt]) -> None:
        for stmt in stmts:
            if isinstance(stmt, ast.If) and _is_type_checking_guard(stmt.test):
                _collect(stmt.body)
            elif isinstance(stmt, ast.ImportFrom):
                for alias in stmt.names:
                    if alias.name == "*":
                        continue
                    local_name = alias.asname or alias.name
                    from_imports[local_name] = (stmt.module, stmt.level, alias.name)
            elif isinstance(stmt, ast.Import):
                for alias in stmt.names:
                    local_name = alias.asname or alias.name.partition(".")[0]
                    module_imports[local_name] = alias.name
            elif isinstance(stmt, ast.ClassDef):
                raw_classes.append(stmt)
                td_fields = _parse_class_typeddict_fields(stmt)
                if td_fields is not None:
                    typeddicts[stmt.name] = td_fields
                    typeddict_optional_fields[stmt.name] = _parse_class_typeddict_optional_fields(
                        stmt, td_fields
                    )

    _collect(body)

    known_kinds = dict(outer_subject_kinds)
    known_preds: dict[str, dict[str, str]] = {k: dict(v) for k, v in outer_field_predicates.items()}
    layer_kinds: dict[str, str] = {}
    layer_preds: dict[str, dict[str, str]] = {}
    subject_names: set[str] = {"Subject", *known_kinds}
    changed = True
    while changed:
        changed = False
        for stmt in raw_classes:
            if stmt.name in layer_kinds:
                continue
            base_names = [
                b.id
                if isinstance(b, ast.Name)
                else (b.attr if isinstance(b, ast.Attribute) else "")
                for b in stmt.bases
            ]
            parent_subject = next((bn for bn in base_names if bn in subject_names), None)
            if parent_subject is None:
                continue
            explicit_kind = _extract_explicit_subject_kind(stmt)
            if explicit_kind is not None:
                resolved_kind = explicit_kind
            elif parent_subject != "Subject" and parent_subject in known_kinds:
                resolved_kind = known_kinds[parent_subject]
            else:
                resolved_kind = _default_kind_from_cls_name(stmt.name)
            merged_preds = dict(known_preds.get(parent_subject, {}))
            merged_preds.update(_extract_subject_field_predicates(stmt))
            layer_kinds[stmt.name] = resolved_kind
            known_kinds[stmt.name] = resolved_kind
            if merged_preds:
                layer_preds[stmt.name] = merged_preds
                known_preds[stmt.name] = merged_preds
            subject_names.add(stmt.name)
            changed = True

    layer = _ModuleTypeContext(
        typeddicts=typeddicts,
        from_imports=from_imports,
        module_imports=module_imports,
        subject_kinds=layer_kinds,
        subject_field_predicates=layer_preds,
        typeddict_optional_fields=typeddict_optional_fields,
    )
    return layer, known_kinds, known_preds


def _parse_module_type_context(
    src_path: Path,
    *,
    enclosing_qualname: str | None = None,
) -> _ModuleTypeContext:
    """Parse type-only imports, ``TypedDict``s, and ``Subject`` kinds without executing code."""
    empty = _ModuleTypeContext({}, {}, {}, {})
    try:
        source = src_path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(src_path))
    except (OSError, SyntaxError, UnicodeDecodeError):
        return empty

    mod_layer, known_kinds, known_preds = _collect_scope_layer(
        tree.body, outer_subject_kinds={}, outer_field_predicates={}
    )

    # Keep enclosing lexical scopes separate from module scope (innermost first).
    enclosing_layers: list[_ModuleTypeContext] = []
    if enclosing_qualname and ".<locals>." in enclosing_qualname:
        parts = [p for p in enclosing_qualname.split(".") if p != "<locals>"]
        cur_body: Sequence[ast.stmt] = tree.body
        for scope_name in parts[:-1]:
            matched_node = next(
                (
                    s
                    for s in cur_body
                    if isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                    and s.name == scope_name
                ),
                None,
            )
            if matched_node is None:
                break
            scope_layer, known_kinds, known_preds = _collect_scope_layer(
                matched_node.body,
                outer_subject_kinds=known_kinds,
                outer_field_predicates=known_preds,
            )
            enclosing_layers.append(scope_layer)
            cur_body = matched_node.body

    return _ModuleTypeContext(
        typeddicts=mod_layer.typeddicts,
        from_imports=mod_layer.from_imports,
        module_imports=mod_layer.module_imports,
        subject_kinds=mod_layer.subject_kinds,
        subject_field_predicates=mod_layer.subject_field_predicates,
        local_scopes=tuple(reversed(enclosing_layers)),
    )


def _resolve_relative_module_name(
    current_module: str | None, module: str | None, level: int
) -> str | None:
    if level == 0:
        return module
    if not current_module:
        return None
    mod_obj = sys.modules.get(current_module)
    pkg = mod_obj.__dict__.get("__package__") if isinstance(mod_obj, types.ModuleType) else None
    if not pkg or not isinstance(pkg, str):
        pkg = current_module.rpartition(".")[0]
    parts = pkg.split(".") if pkg else []
    if level - 1 > len(parts):
        return None
    prefix = parts[: len(parts) - (level - 1)]
    if module:
        prefix.extend(module.split("."))
    return ".".join(prefix) if prefix else None


def _locate_module_file(
    resolved_mod: str | None,
    *,
    raw_module: str | None,
    level: int,
    src_path: Path | None,
    workspace: Path | None,
) -> Path | None:
    candidates: list[Path] = []
    if level > 0 and src_path is not None:
        base_dir = src_path.parent
        for _ in range(level - 1):
            base_dir = base_dir.parent
        if raw_module:
            rel_parts = raw_module.split(".")
            candidates.append(base_dir.joinpath(*rel_parts).with_suffix(".py"))
            candidates.append(base_dir.joinpath(*rel_parts, "__init__.py"))
        else:
            candidates.append(base_dir / "__init__.py")
    elif resolved_mod:
        mod_parts = resolved_mod.split(".")
        if src_path is not None:
            candidates.append(src_path.parent.joinpath(*mod_parts).with_suffix(".py"))
            candidates.append(src_path.parent.joinpath(*mod_parts, "__init__.py"))
        if resolved_mod == "schema" and workspace is not None:
            candidates.append(workspace / ".cruxible" / "schema.py")
        if workspace is not None:
            candidates.append(workspace.joinpath(*mod_parts).with_suffix(".py"))
            candidates.append(workspace.joinpath(*mod_parts, "__init__.py"))
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def _fn_scopes(fn: Callable[..., Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    global_scope: dict[str, Any] = {}
    fn_globals = getattr(fn, "__globals__", None)
    if isinstance(fn_globals, Mapping):
        global_scope.update(fn_globals)
    closure_scope: dict[str, Any] = {}
    code = getattr(fn, "__code__", None)
    closure = getattr(fn, "__closure__", None)
    if code is not None and closure:
        for var_name, cell in zip(code.co_freevars, closure, strict=False):
            try:
                closure_scope[var_name] = cell.cell_contents
            except ValueError:
                continue
    return closure_scope, global_scope


def _typeddict_raw_annotations(td_cls: type[Any]) -> dict[str, Any]:
    merged: dict[str, Any] = {}
    for base in reversed(td_cls.__mro__):
        if base is dict or base is object:
            continue
        raw = base.__dict__.get("__annotations__")
        if isinstance(raw, Mapping):
            merged.update(raw)
    return merged


def _runtime_annotation_is_optional(ann: Any) -> bool:
    text = _annotation_text(ann)
    if text is not None:
        try:
            parsed = ast.parse(text, mode="eval")
        except SyntaxError:
            return False
        return _ast_field_is_optional(parsed.body, default_optional=False)
    origin = get_origin(ann)
    if origin is Annotated:
        args = get_args(ann)
        return bool(args) and _runtime_annotation_is_optional(args[0])
    if origin is NotRequired:
        return True
    if origin is Required:
        args = get_args(ann)
        return bool(args) and _runtime_annotation_is_optional(args[0])
    if origin in (Union, types.UnionType):
        return any(a is type(None) or _runtime_annotation_is_optional(a) for a in get_args(ann))
    return ann is type(None)


def _runtime_typeddict_optional_fields(
    td_cls: type[Any], raw_anns: Mapping[str, Any]
) -> frozenset[str]:
    opt = set(getattr(td_cls, "__optional_keys__", ()))
    for name, ann in raw_anns.items():
        if name not in opt and _runtime_annotation_is_optional(ann):
            opt.add(name)
    return frozenset(opt)


def _reject_subject_return(cls_name: str, *, label: str) -> PipelineError:
    return PipelineError(
        f"{label}: pipeline reducers return plain wire dicts, not Subject instances "
        f"({cls_name}); annotate with list[{cls_name}Row] from .cruxible/schema.py "
        f"or pass outputs={cls_name}.emit(cx) explicitly"
    )


def _resolve_row_from_module_obj(
    mod_obj: types.ModuleType,
    symbol: str,
    *,
    label: str,
) -> _ResolvedRowTarget:
    obj = mod_obj.__dict__.get(symbol)
    if _is_subject_type(obj) and isinstance(obj, type):
        raise _reject_subject_return(obj.__name__, label=label)
    if isinstance(obj, type) and is_typeddict(obj):
        td_name = obj.__name__
        if td_name.endswith("Row") and len(td_name) > 3:
            base_name = td_name[:-3]
            defining_mod = sys.modules.get(obj.__module__)
            lookup_mod = defining_mod if isinstance(defining_mod, types.ModuleType) else mod_obj
            base_obj = lookup_mod.__dict__.get(base_name)
            if _is_subject_type(base_obj):
                raw_anns = _typeddict_raw_annotations(obj)
                return _ResolvedRowTarget(
                    model_or_kind=cast("type[Subject]", base_obj),
                    row_fields=tuple(raw_anns) if raw_anns else None,
                    optional_fields=_runtime_typeddict_optional_fields(obj, raw_anns),
                )
        raise PipelineError(
            f"{label}: TypedDict {mod_obj.__name__}.{symbol} does not match a Subject class "
            "named '<Name>' for '<Name>Row'; pass outputs= explicitly"
        )
    if symbol.endswith("Row") and len(symbol) > 3:
        base_name = symbol[:-3]
        base_obj = mod_obj.__dict__.get(base_name)
        if _is_subject_type(base_obj):
            return _ResolvedRowTarget(model_or_kind=cast("type[Subject]", base_obj))
    raise PipelineError(
        f"{label}: module {mod_obj.__name__!r} does not define {symbol!r} "
        "(or a matching base Subject class); pass outputs= explicitly"
    )


def _resolve_row_from_module_file(
    mod_path: Path,
    symbol: str,
    *,
    label: str,
) -> _ResolvedRowTarget:
    ctx = _parse_module_type_context(mod_path)
    if symbol in ctx.subject_kinds:
        raise _reject_subject_return(symbol, label=label)
    if symbol.endswith("Row") and len(symbol) > 3:
        base_name = symbol[:-3]
        if base_name in ctx.subject_kinds:
            td_fields = ctx.typeddicts.get(symbol)
            opt_fields = ctx.typeddict_optional_fields.get(symbol, frozenset())
            if td_fields is None:
                sibling_types = mod_path.parent / "schema_types.py"
                if sibling_types.is_file():
                    types_ctx = _parse_module_type_context(sibling_types)
                    td_fields = types_ctx.typeddicts.get(symbol)
                    opt_fields = types_ctx.typeddict_optional_fields.get(symbol, frozenset())
            return _ResolvedRowTarget(
                model_or_kind=ctx.subject_kinds[base_name],
                row_fields=tuple(td_fields) if td_fields else None,
                field_predicates=ctx.subject_field_predicates.get(base_name) or None,
                optional_fields=opt_fields,
            )
    raise PipelineError(
        f"{label}: {mod_path} does not define {symbol!r} with a matching base Subject class; "
        "pass outputs= explicitly"
    )


def _resolve_runtime_row_object(
    obj: Any,
    *,
    scope: Mapping[str, Any],
    label: str,
) -> _ResolvedRowTarget:
    if _is_subject_type(obj) and isinstance(obj, type):
        raise _reject_subject_return(obj.__name__, label=label)
    if isinstance(obj, type) and is_typeddict(obj):
        td_name = obj.__name__
        if td_name.endswith("Row") and len(td_name) > 3:
            base_name = td_name[:-3]
            mod_obj = sys.modules.get(obj.__module__)
            mod_base = (
                mod_obj.__dict__.get(base_name) if isinstance(mod_obj, types.ModuleType) else None
            )
            if _is_subject_type(mod_base):
                raw_anns = _typeddict_raw_annotations(obj)
                return _ResolvedRowTarget(
                    model_or_kind=cast("type[Subject]", mod_base),
                    row_fields=tuple(raw_anns) if raw_anns else None,
                    optional_fields=_runtime_typeddict_optional_fields(obj, raw_anns),
                )
            scope_base = scope.get(base_name)
            if _is_subject_type(scope_base):
                raw_anns = _typeddict_raw_annotations(obj)
                return _ResolvedRowTarget(
                    model_or_kind=cast("type[Subject]", scope_base),
                    row_fields=tuple(raw_anns) if raw_anns else None,
                    optional_fields=_runtime_typeddict_optional_fields(obj, raw_anns),
                )
    raise PipelineError(
        f"{label}: expected a *Row TypedDict inside list[ModelRow], got {obj!r}; "
        "pass outputs= explicitly if using an untyped dict"
    )


def _unwrap_runtime_wrapper(ann: Any, *, label: str) -> Any:
    while True:
        origin = get_origin(ann)
        if origin is Annotated:
            args = get_args(ann)
            if not args:
                raise PipelineError(f"{label}: empty Annotated[...] annotation")
            ann = args[0]
            continue
        origin_name = getattr(origin, "__name__", "") or getattr(origin, "_name", "")
        if origin_name == "Required":
            args = get_args(ann)
            if len(args) != 1:
                raise PipelineError(f"{label}: invalid Required[...] annotation")
            ann = args[0]
            continue
        if origin_name == "NotRequired":
            raise PipelineError(
                f"{label}: NotRequired[...] record sets are not supported; every declared "
                "record set must be returned"
            )
        return ann


def _unwrap_runtime_list_of_row(
    ann: Any,
    *,
    closure_scope: Mapping[str, Any],
    global_scope: Mapping[str, Any],
    mod_ctx: _ModuleTypeContext,
    current_module: str | None,
    src_path: Path | None,
    workspace: Path | None,
    label: str,
) -> _ResolvedRowTarget:
    ann_text = _annotation_text(ann)
    if ann_text is not None:
        try:
            expr = ast.parse(ann_text, mode="eval").body
        except SyntaxError as exc:
            raise PipelineError(f"{label}: invalid annotation {ann_text!r}: {exc}") from exc
        return _unwrap_ast_list_of_row(
            expr,
            closure_scope=closure_scope,
            global_scope=global_scope,
            mod_ctx=mod_ctx,
            current_module=current_module,
            src_path=src_path,
            workspace=workspace,
            label=label,
        )
    unwrapped = _unwrap_runtime_wrapper(ann, label=label)
    unwrapped_text = _annotation_text(unwrapped)
    if unwrapped_text is not None:
        try:
            expr = ast.parse(unwrapped_text, mode="eval").body
        except SyntaxError as exc:
            raise PipelineError(f"{label}: invalid annotation {unwrapped_text!r}: {exc}") from exc
        return _unwrap_ast_list_of_row(
            expr,
            closure_scope=closure_scope,
            global_scope=global_scope,
            mod_ctx=mod_ctx,
            current_module=current_module,
            src_path=src_path,
            workspace=workspace,
            label=label,
        )
    origin = get_origin(unwrapped)
    if origin is tuple:
        raise PipelineError(
            f"{label}: tuple return annotations are not supported; return list[ModelRow] "
            "for a single target or a TypedDict mapping record-set names to list[ModelRow]"
        )
    if origin is not list:
        raise PipelineError(
            f"{label}: pipeline reducers must return list[ModelRow] (single target) or a "
            f"TypedDict mapping record-set names to list[ModelRow], got {ann!r}"
        )
    args = get_args(unwrapped)
    if len(args) != 1:
        raise PipelineError(f"{label}: parameterized list[ModelRow] annotation is required")
    elem = _unwrap_runtime_wrapper(args[0], label=label)
    elem_origin = get_origin(elem)
    if elem_origin is types.UnionType or getattr(elem_origin, "_name", "") == "Union":
        raise PipelineError(
            f"{label}: multi-target union lists are not supported; return a TypedDict "
            "mapping each record-set name to list[ModelRow]"
        )
    elem_text = _annotation_text(elem)
    if elem_text is not None:
        try:
            elem_expr = ast.parse(elem_text, mode="eval").body
        except SyntaxError as exc:
            raise PipelineError(
                f"{label}: invalid element annotation {elem_text!r}: {exc}"
            ) from exc
        return _resolve_ast_row_symbol(
            elem_expr,
            closure_scope=closure_scope,
            global_scope=global_scope,
            mod_ctx=mod_ctx,
            current_module=current_module,
            src_path=src_path,
            workspace=workspace,
            label=label,
        )
    merged_scope = {**global_scope, **closure_scope}
    return _resolve_runtime_row_object(elem, scope=merged_scope, label=label)


def _unwrap_ast_wrapper(node: ast.expr, *, label: str) -> ast.expr:
    while isinstance(node, ast.Subscript):
        base_name = _ast_dotted_leaf(node.value)
        if base_name == "Annotated":
            if isinstance(node.slice, ast.Tuple) and node.slice.elts:
                node = node.slice.elts[0]
                continue
            raise PipelineError(f"{label}: invalid Annotated[...] annotation")
        if base_name == "Required":
            node = node.slice
            continue
        if base_name == "NotRequired":
            raise PipelineError(
                f"{label}: NotRequired[...] record sets are not supported; every declared "
                "record set must be returned"
            )
        break
    return node


def _ast_dotted_leaf(node: ast.expr) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return ""


def _resolve_ast_import(
    raw_module: str | None,
    level: int,
    orig_name: str,
    *,
    current_module: str | None,
    src_path: Path | None,
    workspace: Path | None,
    label: str,
) -> _ResolvedRowTarget:
    resolved_mod = _resolve_relative_module_name(current_module, raw_module, level)
    if resolved_mod is not None and resolved_mod in sys.modules:
        mod_obj = sys.modules[resolved_mod]
        if isinstance(mod_obj, types.ModuleType):
            return _resolve_row_from_module_obj(mod_obj, orig_name, label=label)
    mod_file = _locate_module_file(
        resolved_mod,
        raw_module=raw_module,
        level=level,
        src_path=src_path,
        workspace=workspace,
    )
    if mod_file is not None:
        return _resolve_row_from_module_file(mod_file, orig_name, label=label)
    shown_mod = "." * level + (raw_module or "")
    raise PipelineError(
        f"{label}: could not resolve type-only import 'from {shown_mod} import {orig_name}'; "
        "generate .cruxible/schema.py with `cruxible stub`, import the defining module, "
        "or pass outputs= explicitly"
    )


def _resolve_ast_row_typeddict_base(
    base_name: str,
    td_fields: tuple[str, ...] | None,
    *,
    td_optional_fields: frozenset[str] = frozenset(),
    local_layers: Sequence[_ModuleTypeContext],
    closure_scope: Mapping[str, Any],
    global_scope: Mapping[str, Any],
    mod_ctx: _ModuleTypeContext,
    current_module: str | None,
    src_path: Path | None,
    workspace: Path | None,
    label: str,
) -> _ResolvedRowTarget | None:
    for layer in local_layers:
        if base_name in layer.subject_kinds:
            kind_str = layer.subject_kinds[base_name]
            rt_local = closure_scope.get(base_name)
            if (
                _is_subject_type(rt_local)
                and cast("type[Subject]", rt_local).subject_kind() == kind_str
            ):
                return _ResolvedRowTarget(
                    model_or_kind=cast("type[Subject]", rt_local),
                    row_fields=td_fields,
                    optional_fields=td_optional_fields,
                )
            return _ResolvedRowTarget(
                model_or_kind=kind_str,
                row_fields=td_fields,
                field_predicates=layer.subject_field_predicates.get(base_name) or None,
                optional_fields=td_optional_fields,
            )
        if base_name in layer.from_imports:
            raw_mod, level, orig_base = layer.from_imports[base_name]
            resolved_base = _resolve_ast_import(
                raw_mod,
                level,
                f"{orig_base}Row",
                current_module=current_module,
                src_path=src_path,
                workspace=workspace,
                label=label,
            )
            return _ResolvedRowTarget(
                model_or_kind=resolved_base.model_or_kind,
                row_fields=td_fields,
                field_predicates=resolved_base.field_predicates,
                optional_fields=td_optional_fields,
            )
    if base_name in closure_scope and _is_subject_type(closure_scope[base_name]):
        return _ResolvedRowTarget(
            model_or_kind=cast("type[Subject]", closure_scope[base_name]),
            row_fields=td_fields,
            optional_fields=td_optional_fields,
        )
    if base_name in global_scope and _is_subject_type(global_scope[base_name]):
        return _ResolvedRowTarget(
            model_or_kind=cast("type[Subject]", global_scope[base_name]),
            row_fields=td_fields,
            optional_fields=td_optional_fields,
        )
    if base_name in mod_ctx.subject_kinds:
        return _ResolvedRowTarget(
            model_or_kind=mod_ctx.subject_kinds[base_name],
            row_fields=td_fields,
            field_predicates=mod_ctx.subject_field_predicates.get(base_name) or None,
            optional_fields=td_optional_fields,
        )
    if base_name in mod_ctx.from_imports:
        raw_mod, level, orig_base = mod_ctx.from_imports[base_name]
        resolved_base = _resolve_ast_import(
            raw_mod,
            level,
            f"{orig_base}Row",
            current_module=current_module,
            src_path=src_path,
            workspace=workspace,
            label=label,
        )
        return _ResolvedRowTarget(
            model_or_kind=resolved_base.model_or_kind,
            row_fields=td_fields,
            field_predicates=resolved_base.field_predicates,
            optional_fields=td_optional_fields,
        )
    return None


def _resolve_ast_row_symbol(
    node: ast.expr,
    *,
    closure_scope: Mapping[str, Any],
    global_scope: Mapping[str, Any],
    mod_ctx: _ModuleTypeContext,
    current_module: str | None,
    src_path: Path | None,
    workspace: Path | None,
    label: str,
) -> _ResolvedRowTarget:
    node = _unwrap_ast_wrapper(node, label=label)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
        raise PipelineError(
            f"{label}: multi-target union annotations ({ast.unparse(node)!r}) are not supported; "
            "return a TypedDict mapping each record-set name to list[ModelRow]"
        )
    if isinstance(node, ast.Subscript) and _ast_dotted_leaf(node.value) == "Union":
        raise PipelineError(
            f"{label}: multi-target union annotations ({ast.unparse(node)!r}) are not supported; "
            "return a TypedDict mapping each record-set name to list[ModelRow]"
        )
    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
        mod_alias = node.value.id
        for layer in mod_ctx.local_scopes:
            local_mod_name = layer.module_imports.get(mod_alias)
            if local_mod_name is not None:
                return _resolve_ast_import(
                    local_mod_name,
                    0,
                    node.attr,
                    current_module=current_module,
                    src_path=src_path,
                    workspace=workspace,
                    label=label,
                )
        runtime_mod = closure_scope.get(mod_alias)
        if not isinstance(runtime_mod, types.ModuleType):
            runtime_mod = global_scope.get(mod_alias)
        if isinstance(runtime_mod, types.ModuleType):
            return _resolve_row_from_module_obj(runtime_mod, node.attr, label=label)
        imported_mod_name = mod_ctx.module_imports.get(mod_alias)
        if imported_mod_name is not None:
            return _resolve_ast_import(
                imported_mod_name,
                0,
                node.attr,
                current_module=current_module,
                src_path=src_path,
                workspace=workspace,
                label=label,
            )
        raise PipelineError(
            f"{label}: unresolved module prefix {mod_alias!r} in {ast.unparse(node)!r}"
        )
    if isinstance(node, ast.Name):
        sym = node.id
        merged_scope = {**global_scope, **closure_scope}
        # Enclosing lexical scopes beat module-level runtime globals.
        for idx, layer in enumerate(mod_ctx.local_scopes):
            if sym in layer.from_imports:
                raw_mod, level, orig_name = layer.from_imports[sym]
                return _resolve_ast_import(
                    raw_mod,
                    level,
                    orig_name,
                    current_module=current_module,
                    src_path=src_path,
                    workspace=workspace,
                    label=label,
                )
            if sym in layer.subject_kinds:
                raise _reject_subject_return(sym, label=label)
            if sym in layer.typeddicts:
                if sym.endswith("Row") and len(sym) > 3:
                    found = _resolve_ast_row_typeddict_base(
                        sym[:-3],
                        tuple(layer.typeddicts[sym]) or None,
                        td_optional_fields=layer.typeddict_optional_fields.get(sym, frozenset()),
                        local_layers=mod_ctx.local_scopes[idx:],
                        closure_scope=closure_scope,
                        global_scope=global_scope,
                        mod_ctx=mod_ctx,
                        current_module=current_module,
                        src_path=src_path,
                        workspace=workspace,
                        label=label,
                    )
                    if found is not None:
                        return found
                raise PipelineError(
                    f"{label}: TypedDict {sym!r} does not match a Subject class named "
                    "'<Name>' for '<Name>Row'; pass outputs= explicitly"
                )
        if sym in closure_scope:
            return _resolve_runtime_row_object(closure_scope[sym], scope=merged_scope, label=label)
        if sym in global_scope:
            return _resolve_runtime_row_object(global_scope[sym], scope=merged_scope, label=label)
        if sym in mod_ctx.from_imports:
            raw_mod, level, orig_name = mod_ctx.from_imports[sym]
            return _resolve_ast_import(
                raw_mod,
                level,
                orig_name,
                current_module=current_module,
                src_path=src_path,
                workspace=workspace,
                label=label,
            )
        if sym in mod_ctx.subject_kinds:
            raise _reject_subject_return(sym, label=label)
        if sym in mod_ctx.typeddicts and sym.endswith("Row") and len(sym) > 3:
            found = _resolve_ast_row_typeddict_base(
                sym[:-3],
                tuple(mod_ctx.typeddicts[sym]) or None,
                td_optional_fields=mod_ctx.typeddict_optional_fields.get(sym, frozenset()),
                local_layers=(),
                closure_scope=closure_scope,
                global_scope=global_scope,
                mod_ctx=mod_ctx,
                current_module=current_module,
                src_path=src_path,
                workspace=workspace,
                label=label,
            )
            if found is not None:
                return found
        raise PipelineError(
            f"{label}: unresolved output type {sym!r}; import the *Row TypedDict from "
            ".cruxible/schema.py (or its defining module) or pass outputs= explicitly"
        )
    raise PipelineError(
        f"{label}: unsupported return element annotation {ast.unparse(node)!r}; "
        "return list[ModelRow] or a TypedDict mapping record sets to list[ModelRow]"
    )


def _unwrap_ast_list_of_row(
    node: ast.expr,
    *,
    closure_scope: Mapping[str, Any],
    global_scope: Mapping[str, Any],
    mod_ctx: _ModuleTypeContext,
    current_module: str | None,
    src_path: Path | None,
    workspace: Path | None,
    label: str,
) -> _ResolvedRowTarget:
    node = _unwrap_ast_wrapper(node, label=label)
    if isinstance(node, ast.Subscript):
        base_name = _ast_dotted_leaf(node.value)
        if base_name in ("tuple", "Tuple"):
            raise PipelineError(
                f"{label}: tuple return annotations ({ast.unparse(node)!r}) are not supported; "
                "return list[ModelRow] for a single target or a TypedDict mapping record-set "
                "names to list[ModelRow]"
            )
        if base_name in ("list", "List"):
            if isinstance(node.slice, ast.Tuple):
                raise PipelineError(
                    f"{label}: list[...] expects exactly one *Row element type, "
                    f"got {ast.unparse(node)!r}"
                )
            return _resolve_ast_row_symbol(
                node.slice,
                closure_scope=closure_scope,
                global_scope=global_scope,
                mod_ctx=mod_ctx,
                current_module=current_module,
                src_path=src_path,
                workspace=workspace,
                label=label,
            )
    raise PipelineError(
        f"{label}: unsupported return annotation {ast.unparse(node)!r}; "
        "return list[ModelRow] (single target) or a TypedDict mapping record sets to "
        "list[ModelRow], or pass outputs= explicitly"
    )


def _build_inferred_target(
    cx: Cruxible,
    resolved: _ResolvedRowTarget,
    *,
    records: str | None = None,
    label: str,
) -> PipelineTarget:
    if resolved.row_fields is None:
        return build_subject_pipeline_target(cx, resolved.model_or_kind, records=records)
    return build_subject_pipeline_target(
        cx,
        resolved.model_or_kind,
        records=records,
        inferred_fields={
            f: (resolved.field_predicates or {}).get(f, f) for f in resolved.row_fields
        },
        inferred_optional_fields=resolved.optional_fields,
        label=label,
    )


def _infer_outputs_from_fn(
    cx: Cruxible,
    fn: Callable[..., Any],
    *,
    name: str,
) -> PipelineTarget | Mapping[str, PipelineTarget]:
    """Infer pipeline target(s) strictly from ``fn``'s return annotation without calling eval()."""
    label = f"pipeline {name!r} return"
    raw_annotations = getattr(fn, "__annotations__", None) or {}
    if "return" not in raw_annotations:
        raise PipelineError(
            f"pipeline {name!r}: pass outputs= or annotate fn='s return type "
            "(for example '-> list[AdvisoryRow]' or a record-set TypedDict)"
        )
    raw_ret = raw_annotations["return"]
    closure_scope, global_scope = _fn_scopes(fn)
    current_module = getattr(fn, "__module__", None)
    try:
        raw_src = inspect.getsourcefile(fn)
    except TypeError:
        raw_src = None
    src_path = Path(raw_src) if raw_src else None
    workspace = getattr(cx, "_workspace_root", None) or getattr(cx, "_workspace", None)
    mod_ctx = (
        _parse_module_type_context(src_path, enclosing_qualname=getattr(fn, "__qualname__", None))
        if src_path is not None
        else _ModuleTypeContext({}, {}, {}, {})
    )

    def _map_ast_record_sets(
        sym_name: str,
        td_fields: Mapping[str, ast.expr],
        *,
        active_ctx: _ModuleTypeContext,
    ) -> dict[str, PipelineTarget]:
        if not td_fields:
            raise PipelineError(f"{label}: TypedDict {sym_name!r} has no fields")
        mapped_ast: dict[str, PipelineTarget] = {}
        for rs_name, field_node in td_fields.items():
            if rs_name == "holds":
                continue
            resolved_rs = _unwrap_ast_list_of_row(
                field_node,
                closure_scope=closure_scope,
                global_scope=global_scope,
                mod_ctx=active_ctx,
                current_module=current_module,
                src_path=src_path,
                workspace=workspace,
                label=f"{label}[{rs_name!r}]",
            )
            mapped_ast[rs_name] = _build_inferred_target(
                cx,
                resolved_rs,
                records=rs_name,
                label=f"{label}[{rs_name!r}]",
            )
        return mapped_ast

    # Case 1: postponed string or ForwardRef annotation (`from __future__ import annotations`).
    raw_ret_text = _annotation_text(raw_ret)
    if raw_ret_text is not None:
        try:
            ret_expr = ast.parse(raw_ret_text, mode="eval").body
        except SyntaxError as exc:
            raise PipelineError(
                f"{label}: invalid return annotation {raw_ret_text!r}: {exc}"
            ) from exc
        ret_expr = _unwrap_ast_wrapper(ret_expr, label=label)
        if isinstance(ret_expr, ast.Name):
            sym = ret_expr.id
            for idx, layer in enumerate(mod_ctx.local_scopes):
                if sym in layer.subject_kinds:
                    raise _reject_subject_return(sym, label=label)
                if sym in layer.typeddicts:
                    if sym.endswith("Row") and len(sym) > 3:
                        raise PipelineError(
                            f"{label}: single-target reducers must return list[{sym}], "
                            f"not bare {sym} (return list[ModelRow] or a record-set TypedDict)"
                        )
                    scoped_ctx = _ModuleTypeContext(
                        typeddicts=mod_ctx.typeddicts,
                        from_imports=mod_ctx.from_imports,
                        module_imports=mod_ctx.module_imports,
                        subject_kinds=mod_ctx.subject_kinds,
                        subject_field_predicates=mod_ctx.subject_field_predicates,
                        local_scopes=mod_ctx.local_scopes[idx:],
                    )
                    return _map_ast_record_sets(sym, layer.typeddicts[sym], active_ctx=scoped_ctx)
            runtime_obj = closure_scope.get(sym, global_scope.get(sym))
            if isinstance(runtime_obj, type) and is_typeddict(runtime_obj):
                raw_ret = runtime_obj
            elif sym in mod_ctx.typeddicts and not (sym.endswith("Row") and len(sym) > 3):
                return _map_ast_record_sets(sym, mod_ctx.typeddicts[sym], active_ctx=mod_ctx)
            else:
                if _is_subject_type(runtime_obj) and isinstance(runtime_obj, type):
                    raise _reject_subject_return(runtime_obj.__name__, label=label)
                if sym in mod_ctx.subject_kinds:
                    raise _reject_subject_return(sym, label=label)
                raise PipelineError(
                    f"{label}: pipeline reducers must return list[ModelRow] (single target) or "
                    f"a record-set TypedDict mapping names to list[ModelRow], got {raw_ret_text!r}"
                )
        else:
            resolved_single = _unwrap_ast_list_of_row(
                ret_expr,
                closure_scope=closure_scope,
                global_scope=global_scope,
                mod_ctx=mod_ctx,
                current_module=current_module,
                src_path=src_path,
                workspace=workspace,
                label=label,
            )
            return _build_inferred_target(cx, resolved_single, label=label)

    # Case 2: already-evaluated runtime annotation object (never re-evaluated via get_type_hints).
    unwrapped = _unwrap_runtime_wrapper(raw_ret, label=label)
    if _is_subject_type(unwrapped):
        raise _reject_subject_return(unwrapped.__name__, label=label)
    if isinstance(unwrapped, type) and is_typeddict(unwrapped):
        td_name = unwrapped.__name__
        if td_name.endswith("Row") and len(td_name) > 3:
            raise PipelineError(
                f"{label}: single-target reducers must return list[{td_name}], not bare {td_name}"
            )
        raw_td_fields = _typeddict_raw_annotations(unwrapped)
        if not raw_td_fields:
            raise PipelineError(f"{label}: TypedDict {td_name!r} has no fields")
        td_mod_name = unwrapped.__module__
        td_mod = sys.modules.get(td_mod_name)
        td_global_scope = dict(global_scope)
        if isinstance(td_mod, types.ModuleType):
            td_global_scope.update(td_mod.__dict__)
        td_closure_scope = closure_scope if td_mod_name == current_module else {}
        try:
            td_raw_src = inspect.getsourcefile(unwrapped)
        except TypeError:
            td_raw_src = None
        td_src_path = Path(td_raw_src) if td_raw_src else src_path
        td_ctx = (
            _parse_module_type_context(
                td_src_path, enclosing_qualname=getattr(unwrapped, "__qualname__", None)
            )
            if td_src_path is not None
            else mod_ctx
        )
        mapped: dict[str, PipelineTarget] = {}
        for rs_name, rs_ann in raw_td_fields.items():
            if rs_name == "holds":
                continue
            resolved_rs = _unwrap_runtime_list_of_row(
                rs_ann,
                closure_scope=td_closure_scope,
                global_scope=td_global_scope,
                mod_ctx=td_ctx,
                current_module=td_mod_name,
                src_path=td_src_path,
                workspace=workspace,
                label=f"{label}[{rs_name!r}]",
            )
            mapped[rs_name] = _build_inferred_target(
                cx,
                resolved_rs,
                records=rs_name,
                label=f"{label}[{rs_name!r}]",
            )
        return mapped

    resolved_rt = _unwrap_runtime_list_of_row(
        unwrapped,
        closure_scope=closure_scope,
        global_scope=global_scope,
        mod_ctx=mod_ctx,
        current_module=current_module,
        src_path=src_path,
        workspace=workspace,
        label=label,
    )
    return _build_inferred_target(cx, resolved_rt, label=label)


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
) -> list[dict[str, Any]]:
    """Read live accepted state for a multi-field model state_input matching live line run."""
    from cruxible_client.authoring.tx import _fetch_live_claims_for_subjects

    assert inp.model is not None
    model = inp.model
    model_kind = model.subject_kind()
    model_fields = model.subject_fields()
    field_names = inp.fields if inp.fields is not None else tuple(model_fields.keys())
    limit = inp.all if inp.all is not None else default_limit
    read_at: AcceptedCoordinate | str | None = cx._read_at(None) if cx._pinned else None

    subject_ids: list[str] = []
    seen_sids: set[str] = set()
    pinned_coord: AcceptedCoordinate | str | None = read_at

    if inp.subject is not None:
        from cruxible_client.contracts.errors import ReadRefusalError

        try:
            res = cx.query(
                model_kind,
                where=[{"field": "subject_id", "eq": inp.subject}],
                limit=1,
                at=pinned_coord,
            )
        except ReadRefusalError as exc:
            if exc.error_code == "cruxible.query.unknown_ref":
                return []
            raise
        if pinned_coord is None:
            pinned_coord = res.page.receipt.coordinate
        for qrow in res.rows:
            raw_sid = qrow.get("subject_id") or qrow.get("subject")
            if not isinstance(raw_sid, str) or not raw_sid:
                continue
            bare = raw_sid.removeprefix("Subject:").removeprefix(f"{model_kind}/")
            if bare not in seen_sids:
                seen_sids.add(bare)
                subject_ids.append(bare)
    else:
        cursor: str | None = None
        while len(subject_ids) < limit:
            page_limit = min(500, limit - len(subject_ids))
            res = cx.query(
                model_kind,
                limit=page_limit,
                cursor=cursor,
                at=pinned_coord,
            )
            if pinned_coord is None:
                pinned_coord = res.page.receipt.coordinate.git_oid
            for qrow in res.rows:
                raw_sid = qrow.get("subject_id") or qrow.get("subject")
                if not isinstance(raw_sid, str) or not raw_sid:
                    continue
                bare = raw_sid.removeprefix("Subject:").removeprefix(f"{model_kind}/")
                if bare not in seen_sids:
                    seen_sids.add(bare)
                    subject_ids.append(bare)
            if not res.truncated or res.next_cursor is None:
                break
            cursor = res.next_cursor

    if not subject_ids:
        return []
    subject_ids.sort(key=lambda sid: sid.encode("utf-8"))
    subject_paths = tuple(subject_path(model_kind, sid) for sid in subject_ids)
    predicates = tuple(sorted({model_fields[fname].predicate for fname in field_names}))
    claims_map, _ = _fetch_live_claims_for_subjects(
        cx,
        subject_paths,
        at=pinned_coord,
        predicates=predicates,
    )

    rows: list[dict[str, Any]] = []
    for sid in subject_ids:
        spath = subject_path(model_kind, sid)
        row: dict[str, Any] = {"subject_id": sid}
        by_pred: dict[str, list[Any]] = {}
        for view in claims_map.get(spath, ()):
            if (
                view.lifecycle_state != "live"
                or view.verdict != "supported"
                or view.object_kind == "none"
            ):
                continue
            by_pred.setdefault(view.predicate, []).append(view)
        for fname in field_names:
            info = model_fields[fname]
            views = by_pred.get(info.predicate, ())
            if not views:
                if info.cardinality == "many":
                    row[fname] = []
                continue
            distinct: dict[bytes, Any] = {}
            for view in views:
                val: Any = view.value
                if view.object_kind == "subject":
                    val = _format_query_ref_value(val)
                distinct[canonical_bytes(val)] = val
            if info.cardinality == "many":
                row[fname] = [distinct[key] for key in sorted(distinct)]
            elif len(distinct) == 1:
                row[fname] = next(iter(distinct.values()))
        rows.append(row)
    return rows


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


def _has_provider_definitions(synth: _SynthesizedMembers) -> bool:
    """Return True when ``synth`` has additive reducer definitions to stage before publishing."""

    return bool(
        synth.contracts_to_author
        or synth.input_capture_contracts_to_author
        or synth.capture_contract_to_author is not None
        or synth.capability_to_author is not None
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
        raise PipelineError(
            "Calling pipe.test() on a client-free Pipeline requires a Subject subclass target "
            "(Emit(Model)), or bind the Pipeline to a Cruxible client via cx.pipeline(...)."
        )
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
        _source_model=model,
        _emit_options={
            "fields": spec.fields,
            "create": spec.create,
            "role": spec.role,
            "replaces": spec.replaces,
            "key": spec.key,
            "records": spec.records,
        },
    )


class Pipeline:
    """Declarative single-coordinate pipeline builder staged via ``tx.stage(pipe, ...)``."""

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
        self._raw_emit_outputs: Any = None
        self.refusals = _normalize_refusals(refusals)
        raw_doc = (getattr(fn, "__doc__", None) or "").strip() if fn else ""
        fn_doc = raw_doc.splitlines()[0] if raw_doc else ""
        if description is not None:
            self._description_origin: Literal["explicit", "inferred", "defaulted"] = "explicit"
        elif fn_doc:
            self._description_origin = "inferred"
        else:
            self._description_origin = "defaulted"
        self._outputs_origin: Literal["explicit", "inferred"] = (
            "inferred" if raw_outputs is None else "explicit"
        )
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
            if raw_outputs is None:
                raise PipelineError(
                    f"pipeline {self.name!r}: client-free Pipeline requires output=Emit(...) "
                    "or outputs=..."
                )
            self._raw_emit_outputs = raw_outputs
            # Build offline targets for local pipe.test() when Emit(Model) is given.
            if isinstance(raw_outputs, EmitSpec):
                self.outputs = _normalize_outputs(_offline_target_from_emit_spec(raw_outputs))
            elif isinstance(raw_outputs, PipelineTarget):
                self.outputs = _normalize_outputs(raw_outputs)
            elif isinstance(raw_outputs, Mapping):
                offline_map = {
                    k: (_offline_target_from_emit_spec(v) if isinstance(v, EmitSpec) else v)
                    for k, v in raw_outputs.items()
                }
                self.outputs = _normalize_outputs(offline_map)
            else:
                offline_seq = tuple(
                    _offline_target_from_emit_spec(v) if isinstance(v, EmitSpec) else v
                    for v in raw_outputs
                )
                self.outputs = _normalize_outputs(offline_seq)
            if any(rs_name == "holds" for rs_name, _ in self.outputs):
                raise PipelineError("The record set 'holds' is reserved for per-item review.")
            self._coordinate: Any = None
            return

        resolved_outputs: PipelineTarget | Sequence[PipelineTarget] | Mapping[str, PipelineTarget]
        if raw_outputs is None:
            if fn is None:
                raise PipelineError(
                    f"pipeline {self.name!r}: pass outputs= or fn= with a typed return annotation"
                )
            resolved_outputs = _infer_outputs_from_fn(cx, fn, name=self.name)
        else:
            resolved_outputs = _resolve_emit_specs(cx, raw_outputs)
        self.outputs = _normalize_outputs(resolved_outputs)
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
                    inferred_fields=emit_opts.get("inferred_fields"),
                    inferred_optional_fields=emit_opts.get("inferred_optional_fields"),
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
        layout: dict[str, Any],
    ) -> tuple[str, CaptureContractInputRecord | None]:
        """Resolve derived CaptureContract name, allocating a fresh name on incompatible layout."""

        base_name = self._explicit_capture_contract or f"{self.name}.derived"
        decoding = {"format": "json", "limits": dict(self._decoding_limits)}
        ordinal = 1
        while True:
            candidate_name = base_name if ordinal == 1 else f"{base_name}.v{ordinal}"
            record = CaptureContractInputRecord.model_validate(
                {
                    "name": candidate_name,
                    "shape": "procedure_output",
                    "grade": "derived",
                    "decoding": decoding,
                    "layout": layout,
                }
            )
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
            if self._explicit_capture_contract is not None:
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

        # 2. Derived CaptureContract (grade="derived", shape="procedure_output").
        derived_cc_name, cc_to_author = self._resolve_derived_capture_contract(
            reader, layout={"records": layout_records}
        )
        if cc_to_author is not None:
            created.append(f"CaptureContract:{derived_cc_name}")
        else:
            reused.append(f"CaptureContract:{derived_cc_name}")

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
        observed_at_field: str | None = None
        if state_only or list_reads:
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

        # 4. In / Out wrapper Contracts + optional Refusal Contract + pure Capability.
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

        cap_name = f"{self.name}.reduce"
        cap_desc = f"Pure reducer for pipeline {self.name}."
        cap_ver, cap_author = self._resolve_capability_version(
            reader, cap_name, in_ref=in_ref, out_ref=out_ref, description=cap_desc
        )
        cap_ref = f"{cap_name}@{cap_ver}"
        capability_to_author: tuple[str, int, str, str, str] | None = None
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
            predicate_roles: dict[str, list[ClaimRoleName]] = {}
            for _, target in self.outputs:
                for field_spec in target.fields:
                    roles_for_pred = predicate_roles.setdefault(field_spec.predicate, [])
                    if field_spec.role not in roles_for_pred:
                        roles_for_pred.append(field_spec.role)
            for pred, needed_roles in predicate_roles.items():
                from_pending = pred in pending_cts
                existing_ct = _effective_claim_type(reader, pred)
                if existing_ct is None:
                    continue
                missing_roles = tuple(
                    role
                    for role in needed_roles
                    if not any(
                        role in rule.claim_roles
                        and rule.names_capture_contract(
                            identity=f"CaptureContract:{derived_cc_name}",
                            shape="procedure_output",
                        )
                        for rule in existing_ct.evidence_admission_policy.rules
                    )
                )
                if not missing_roles:
                    continue
                existing_rule_ids = {r.rule_id for r in existing_ct.evidence_admission_policy.rules}
                base_rule_id = _sanitize_rule_id(f"pipeline-{self.name}-{derived_cc_name}")
                rule_id = base_rule_id
                suffix = 2
                while rule_id in existing_rule_ids:
                    rule_id = f"{base_rule_id[:58]}-{suffix}"
                    suffix += 1
                new_rule = ClaimEvidenceAdmissionRule(
                    rule_id=rule_id,
                    claim_roles=tuple(sorted(missing_roles)),
                    admission="direct",
                    subject_binding="exact_claim_subject",
                    capture_contracts=(
                        CaptureContractAdmission(
                            role="capture-contract",
                            target=ArtifactIdentity(kind="CaptureContract", name=derived_cc_name),
                        ),
                    ),
                )
                merged_rules = tuple(
                    sorted(
                        (*existing_ct.evidence_admission_policy.rules, new_rule),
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
                if observed_at_field is not None and state_inp.name == first_query_state_name:
                    reduce_call_inputs[observed_at_field] = read_handle.ref(
                        "result", "evaluated_at"
                    )
            elif state_inp.query is not None:
                read_handle = seq.read(
                    f"read_{state_inp.name}",
                    query=state_inp.query,
                    params=dict(state_inp.params) or None,
                )
                reduce_call_inputs[state_inp.name] = read_handle["rows"]
                if observed_at_field is not None and state_inp.name == first_query_state_name:
                    reduce_call_inputs[observed_at_field] = read_handle.ref(
                        "result", "evaluated_at"
                    )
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

        reduced = seq.call(
            "reduce",
            slot="reduce",
            input=reduce_call_inputs,
            captures={"reduced": derived_cc_name},
        )

        if len(self.outputs) == 1:
            # Single-target extraction and Claims terminal (graph_format=8).
            (rec_name, target) = self.outputs[0]
            rows = seq.extract("rows", capture=reduced["reduced"], records=rec_name)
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
                rows = seq.extract(f"rows_{rec_name}", capture=reduced["reduced"], records=rec_name)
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
        if input_ccs_to_author:
            plan_digest_payload["input_capture_contracts"] = [
                rec.name for rec in input_ccs_to_author
            ]
        if query_definitions_to_author:
            plan_digest_payload["query_definitions"] = [
                q.model_dump(mode="json") for q in query_definitions_to_author
            ]
        plan_digest = "sha256:" + hashlib.sha256(canonical_bytes(plan_digest_payload)).hexdigest()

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
        )
        synth = _SynthesizedMembers(
            plan=plan,
            reducer_metadata=pipeline_binding_meta,
            contracts_to_author=tuple(contracts_to_author),
            capture_contract_to_author=cc_to_author,
            input_capture_contracts_to_author=tuple(input_ccs_to_author),
            capability_to_author=capability_to_author,
            query_definitions_to_author=tuple(query_definitions_to_author),
            claim_type_successions=tuple(claim_type_successions),
            procedure_sequence=seq,
        )
        self._last_synth = synth
        if not pending_definitions:
            self._cached_synth = synth
            self._cached_synth_strict = strict_drift
        return synth

    def test(
        self,
        fn: Callable[..., Any] | None = None,
        /,
        **inputs: Any,
    ) -> tuple[dict[str, list[dict[str, Any]]] | None, GateOutcome]:
        """Run a plain reducer locally and validate outputs and refusals before publishing."""
        reducer = self._fn if fn is None else fn
        if reducer is None:
            raise PipelineError(
                f"pipeline {self.name!r}: pass a reducer function to pipe.test(fn, **inputs) "
                "or bind fn= in cx.pipeline(...)"
            )
        sig = _validate_reducer_signature(reducer, name=self.name, inputs=self.inputs)
        declared_inputs = {inp.name for inp in self.inputs}
        unknown_inputs = sorted(set(inputs) - declared_inputs)
        if unknown_inputs:
            known = ", ".join(sorted(declared_inputs))
            raise PipelineError(
                f"pipeline {self.name!r}: unknown test input(s) {', '.join(unknown_inputs)}; "
                f"declared inputs: {known}"
            )
        has_var_kw = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
        default_read_rows = (
            self._hard_caps.read_rows
            if self._hard_caps is not None and self._hard_caps.read_rows is not None
            else 10_000
        )
        for inp in self.inputs:
            if isinstance(inp, FilePipelineInput):
                if inp.optional:
                    inputs.setdefault(inp.name, None)
                elif inp.glob is not None and inp.name in inputs:
                    sample = inputs[inp.name]
                    if not isinstance(sample, list) or len(sample) > inp.max_files:
                        raise PipelineError(
                            f"files_input {inp.name!r} expects at most {inp.max_files} files"
                        )
            elif isinstance(inp, StatePipelineInput) and inp.model is not None:
                field_names = (
                    inp.fields if inp.fields is not None else tuple(inp.model.subject_fields())
                )
                if inp.name not in inputs:
                    if inp.subject_param is None:
                        inputs[inp.name] = _hydrate_model_state_input(
                            self._cx,
                            inp,
                            default_limit=default_read_rows,
                        )
                else:
                    raw_rows = inputs[inp.name]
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
                                    f"{inp.model.__name__} instances, got {type(item_row).__name__}"
                                )
                        inputs[inp.name] = normalized_state_rows
        missing_required = [
            p_name
            for p_name, p in sig.parameters.items()
            if p.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
            and p.default is inspect.Parameter.empty
            and p_name not in inputs
        ]
        if missing_required:
            raise PipelineError(
                f"pipeline {self.name!r}: missing required test input(s): "
                + ", ".join(missing_required)
            )
        call_args = (
            dict(inputs) if has_var_kw else {k: v for k, v in inputs.items() if k in sig.parameters}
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
            return None, GateOutcome(
                status="review_required",
                cause="declared_domain_refusal",
                code=code,
                message=message,
                affected_identities=affected,
                repair=repair,
                retryable=False,
            )

        expected_sets = dict(self.outputs)
        if isinstance(returned, list) and len(self.outputs) == 1:
            raw_doc: dict[str, Any] = {self.outputs[0][0]: returned}
        elif isinstance(returned, Mapping):
            raw_doc = {str(k): v for k, v in returned.items()}
        else:
            raise PipelineError(
                f"pipeline {self.name!r}: reducer {getattr(reducer, '__name__', repr(reducer))!r} "
                "must return a mapping (or list of rows for a single-target pipeline), "
                f"got {type(returned).__name__}"
            )

        try:
            holds = PIPELINE_HOLDS.validate_python(raw_doc.pop("holds", []), strict=True)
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

        if pre_test_snapshot is not None:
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
        if holds:
            normalized["holds"] = [hold.model_dump() for hold in holds]
            return normalized, GateOutcome(status="review_required", cause="attention_required")
        if total_rows == 0:
            return normalized, GateOutcome(status="no_changes", cause="no_changes")
        return normalized, GateOutcome(status="settled", cause="settled")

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
    ) -> PipelinePlan:
        """Compute the exact non-mutating synthesis plan and optional Line grant preview."""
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

        if not has_grant_opts and cx is None and not eff_pending:
            return self._synthesize().plan

        if eff_cx is None:
            raise PipelineError(
                f"pipeline {self.name!r}: pass a Cruxible client to pipe.plan(cx, ...)"
            )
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
            return replace(synth.plan, resolved=resolved_map)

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
        return replace(base_plan, grant=grant, resolved=plan_resolved)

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
    inferred_fields: Mapping[str, str] | None = None,
    inferred_optional_fields: frozenset[str] | None = None,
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
    if inferred_fields is not None:
        row_preds = {
            name: field if "." in field else f"{kind}.{field}"
            for name, field in inferred_fields.items()
        }
        missing = sorted(
            kp.source_field
            for kp in key_specs
            if kp.source_field not in inferred_fields and kp.predicate not in row_preds.values()
        )
        if missing:
            raise PipelineError(
                f"{label}: Row TypedDict is missing required key field(s): {', '.join(missing)}"
            )
        key_fields = {kp.source_field for kp in key_specs}
        fields = {
            k: v
            for k, v in inferred_fields.items()
            if k not in key_fields and row_preds[k] not in key_pred_set
        }
        if not fields:
            raise PipelineError(
                f"{label}: Row TypedDict must declare at least one non-key emitted field"
            )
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

        is_optional = (
            row_field in (inferred_optional_fields or frozenset())
            if inferred_fields is not None
            else (bool(matched_info.optional) if matched_info is not None else False)
        )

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
            "inferred_fields": inferred_fields,
            "inferred_optional_fields": inferred_optional_fields,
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
    if synth.capability_to_author is not None:
        cap_name, cap_ver, cap_desc, in_ref, out_ref = synth.capability_to_author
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
) -> dict[str, str]:
    merged: dict[str, str] = {}
    if override_bindings:
        merged.update({str(k): str(v) for k, v in override_bindings.items()})
    provider_str = _coerce_provider_ref(provider)
    if provider_str is not None and "reduce" not in merged:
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
    """Return True when revising a carried Line backed by a CAS Python provider with a real fn."""
    fn = pipe._fn
    if fn is None or not inspect.isfunction(fn) or fn.__name__ == "<lambda>":
        return False
    for line_name in override_lines:
        spec = closure.line_specs.get(line_name)
        if spec is None:
            continue
        reduce_binding = spec.bindings.get("reduce")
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
    if code is not None and (
        provider is not None or (bindings is not None and "reduce" in bindings)
    ):
        raise PipelineError(
            "Pass either code= or provider=/bindings['reduce'], not both when staging a pipeline."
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

    eff_pending = tuple(pending_definitions)
    pipe = pipe._resolve_for_staging(
        cx,
        pending_definitions=eff_pending,
        strict_drift=True,
    )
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
                and "reduce" not in eff_bindings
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
            if pipe._fn is not None:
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
                    "provider=, or bindings= (or bind fn= on the Pipeline for safe single-file "
                    "stdlib inference)."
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
    "SourcePipelineInput",
    "StatePipelineInput",
    "build_pipeline_target",
    "build_subject_pipeline_target",
    "compile_pipeline_definitions",
]
