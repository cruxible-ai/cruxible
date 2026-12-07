"""Declarative single-target and multi-target pipelines over Cruxible automation.

``cx.pipeline(...)`` synthesizes and pins the governed Contracts, derived
CaptureContract, pure Capability, optional refusal detail Contract, optional
additive ClaimType evidence rules, and Procedure graph from typed ``World``
targets (``w.<kind>.emit(...)``) and typed inputs (``cx.file_input(...)``,
``cx.source_input(...)``, ``cx.state_input(...)``), without replacing the
underlying ledger artifacts or the low-level ``ChangeSetDraft`` API.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, TypeAlias, cast

from pydantic import TypeAdapter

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
    SubjectKindInput,
    TriggerInput,
)
from cruxible_client.contracts.authoring.models import (
    AuthoringTriggerSchedule,
    MandateScopeAuthoring,
)
from cruxible_client.contracts.canonical import CanonicalValue, canonical_bytes
from cruxible_client.contracts.capabilities import Capability
from cruxible_client.contracts.capture_contract_inputs import (
    CaptureContractInputRecord,
    lower_capture_contract_input,
)
from cruxible_client.contracts.captures import CaptureContractAny, capture_retention_policy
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
from cruxible_client.contracts.query.definitions import QueryDefinition, QueryDefinitionSpec
from cruxible_client.contracts.shapes import Contract, ContractRef, parse_contract_ref, render_type
from cruxible_client.contracts.sources import (
    WORKSPACE_ROOT_DEFAULT,
    RemoteSourceSpec,
    SnapshotSourceSpec,
    SourceRegistration,
    WorkspaceSourceSpec,
)
from cruxible_client.contracts.subjects import subject_path
from cruxible_client.contracts.workspace_file import WORKSPACE_FILE_OPERATION

if TYPE_CHECKING:  # pragma: no cover - typing only
    from cruxible_client.authoring.automation import AutomationSuccessionDraft
    from cruxible_client.authoring.procedures import CompositionDiagnostic
    from cruxible_client.authoring.schema import Subject
    from cruxible_client.authoring.sdk import (
        ChangeSetDraft,
        Cruxible,
        DraftPreview,
        Intent,
    )
    from cruxible_client.authoring.sdk_types import ClaimRole, Diagnostic
    from cruxible_client.contracts.orient import OrientSubjectKind
    from cruxible_client.contracts.write import WriteAccept, WriteDefinitionInput

ClaimRoleName: TypeAlias = Literal["normative", "observation", "environment_binding", "derivation"]
PipelineMandateMode: TypeAlias = Literal["settle", "propose", "none"]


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
    """The accepted head advanced since ``PipelineDraft.preview()`` ran."""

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
            f"pipeline {pipeline!r}: accepted head moved since preview() "
            f"(previewed at {previewed.git_oid[:12]}, current head is {current.git_oid[:12]}); "
            "re-run preview() before prepare() or submit()"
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

    def __post_init__(self) -> None:
        _check_field_identifier(self.name, label="file_input name")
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
    subject: str | None = None
    subject_kind: str | None = None
    subject_param: str | None = None
    params: tuple[tuple[str, str], ...] = ()
    all: int | None = None
    description: str | None = None

    def __post_init__(self) -> None:
        _check_field_identifier(self.name, label="state_input name")
        if bool(self.query) == bool(self.claim_type):
            raise PipelineError(
                f"state_input {self.name!r}: pass exactly one of query= or claim_type="
            )
        if self.subject is not None:
            _check_state_input_subject(self.subject, name=self.name, subject_kind=self.subject_kind)
        if self.claim_type is not None and self.subject_param is not None:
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

    @property
    def capability_ref(self) -> str:
        return f"{self.capability_name}@{self.capability_version}"


@dataclass(frozen=True)
class PipelinePreview:
    """Single-pass preview of a declarative pipeline (plan + local + daemon preflight)."""

    plan: PipelinePlan
    draft_preview: DraftPreview
    coordinate: AcceptedCoordinate | None

    @property
    def ready(self) -> bool:
        return self.draft_preview.ready

    @property
    def refused(self) -> bool:
        return self.draft_preview.refused

    @property
    def intent(self) -> Intent:
        return self.draft_preview.intent

    @property
    def diagnostics(self) -> tuple[Diagnostic, ...]:
        return self.draft_preview.diagnostics

    @property
    def local_diagnostics(self) -> tuple[CompositionDiagnostic, ...]:
        return self.draft_preview.local_diagnostics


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
                raise PipelineError(
                    f"pipeline input mapping key {key!r} does not match input name {value.name!r}"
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


def _normalize_outputs(
    outputs: PipelineTarget | Mapping[str, PipelineTarget],
) -> tuple[tuple[str, PipelineTarget], ...]:
    if isinstance(outputs, PipelineTarget):
        rec_name = outputs.records_name or _default_record_set_name(outputs.subject_kind)
        _check_field_identifier(rec_name, label="record set name")
        return ((rec_name, outputs),)
    if not isinstance(outputs, Mapping) or not outputs:
        raise PipelineError("pipeline outputs must be a PipelineTarget or non-empty mapping")
    entries: list[tuple[str, PipelineTarget]] = []
    for key, target in outputs.items():
        _check_field_identifier(key, label="output record set name")
        if not isinstance(target, PipelineTarget):
            raise PipelineError(
                f"pipeline output {key!r} must be a PipelineTarget from w.<kind>.emit(...)"
            )
        entries.append((key, target))
    return tuple(entries)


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


def _canonical_contract_fields(fields: Mapping[str, str]) -> dict[str, Any]:
    dumped = Contract.model_validate(
        {"name": "tmp.check", "version": 1, "fields": dict(fields)}
    ).model_dump(mode="json")
    return dict(dumped["fields"])


def _contracts_equal(existing: Contract, fields: Mapping[str, str]) -> bool:
    existing_fields = existing.model_dump(mode="json")["fields"]
    desired_fields = _canonical_contract_fields(fields)
    return bool(existing_fields == desired_fields)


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


def _format_expires(
    expires: str | timedelta | datetime | None,
) -> tuple[str | None, datetime | None]:
    if expires is None:
        return None, None
    if isinstance(expires, str):
        return expires, None
    if isinstance(expires, datetime):
        dt = expires if expires.tzinfo is not None else expires.replace(tzinfo=UTC)
        return None, dt.astimezone(UTC)
    if isinstance(expires, timedelta):
        total = int(expires.total_seconds())
        if total <= 0:
            raise PipelineError("mandate expires timedelta must be positive")
        return f"PT{total}S", None
    raise PipelineError(f"unsupported expires value: {type(expires).__name__}")


@dataclass
class _SynthesizedMembers:
    plan: PipelinePlan
    contracts_to_author: tuple[tuple[str, int, dict[str, str], str | None], ...]
    capture_contract_to_author: CaptureContractInputRecord | None
    capability_to_author: tuple[str, int, str, str, str] | None
    claim_type_successions: tuple[ClaimType, ...]
    procedure_sequence: ProcedureSequence


class PipelineDraft:
    """Declarative single-coordinate pipeline builder over Cruxible automation."""

    def __init__(
        self,
        cx: Cruxible,
        *,
        name: str,
        inputs: PipelineInput | Sequence[PipelineInput] | Mapping[str, PipelineInput],
        outputs: PipelineTarget | Mapping[str, PipelineTarget],
        refusals: Sequence[str | PipelineRefusalSpec] | Mapping[str, str | Mapping[str, Any]] = (),
        description: str | None = None,
        rationale: str | None = None,
        capture_contract: str | None = None,
        update_claim_type_evidence: bool = True,
        hard_caps: ProcedureLimits | None = None,
        decoding_limits: Mapping[str, int] | None = None,
    ) -> None:
        self._cx = cx
        self.name = _check_pipeline_name(name)
        self.inputs = _normalize_inputs(inputs)
        self.outputs = _normalize_outputs(outputs)
        self.refusals = _normalize_refusals(refusals)
        self.description = description or f"Declarative pipeline {self.name}."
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
        self._coordinate: AcceptedCoordinate = next(iter(coords))
        self._last_preview: PipelinePreview | None = None
        self._cached_synth: _SynthesizedMembers | None = None

    @property
    def coordinate(self) -> AcceptedCoordinate:
        """The single accepted coordinate this pipeline pins its reads and checks against."""

        return self._coordinate

    def _pinned_reader(self) -> Cruxible:
        return self._cx.at(self._coordinate)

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

    def _synthesize(self) -> _SynthesizedMembers:
        if self._cached_synth is not None:
            return self._cached_synth

        reader = self._pinned_reader()
        created: list[str] = []
        reused: list[str] = []
        revised: list[str] = []
        contracts_to_author: list[tuple[str, int, dict[str, str], str | None]] = []

        # 1. Row Contracts (non-key emitted fields only) + derived CaptureContract layout.
        record_set_entries: list[tuple[str, str]] = []
        layout_records: dict[str, Any] = {}
        from cruxible_client.contracts.shapes import MAX_LIST_ITEMS

        for rec_name, target in self.outputs:
            row_fields = {
                f.row_field: (
                    f"list<{f.value_type}>{{max_items: {MAX_LIST_ITEMS}}}"
                    if f.cardinality == "many" and not f.value_type.startswith("list<")
                    else f.value_type
                )
                for f in target.fields
            }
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
        needs_workspace_file = False
        file_step_specs: list[tuple[str, str, str | None, str | None, str, str, str | None]] = []
        # (step_name, input_field_name, path_param, literal_path, logical_source, cc, workspace)
        direct_capture_inputs: list[tuple[str, str]] = []  # (input_field_name, proc_param)
        state_step_specs: list[tuple[StatePipelineInput, str | None, str | None]] = []
        first_query_state_name: str | None = None
        max_read_rows = (
            self._hard_caps.read_rows
            if self._hard_caps is not None and self._hard_caps.read_rows is not None
            else 10_000
        )

        used_path_params: set[str] = set()
        source_bindings_meta: list[dict[str, object]] = []
        direct_source_rules_meta: dict[str, dict[str, object]] = {}
        for inp in self.inputs:
            if isinstance(inp, FilePipelineInput):
                needs_workspace_file = True
                cc_clean = inp.capture_contract.removeprefix("CaptureContract:")
                reduce_in_fields[inp.name] = f"capture<{cc_clean}>"
                if inp.path is None:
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
                            inp.path,
                            inp.logical_source,
                            cc_clean,
                            inp.workspace,
                        )
                    )
            elif isinstance(inp, SourcePipelineInput):
                cc_clean = inp.capture_contract.removeprefix("CaptureContract:")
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
                        # Non-workspace governed SourceRegistration: bound into
                        # landed_capture_inputs at admission time; never reads disk.
                        needs_workspace_file = True
                        file_step_specs.append(
                            (
                                step_name,
                                inp.name,
                                None,
                                f"__cruxible_source__/{inp.source_id}",
                                logical,
                                cc_clean,
                                None,
                            )
                        )
                        source_bindings_meta.append(
                            {
                                "source_id": inp.source_id,
                                "source_class": src_reg.source_class,
                                "output_key": f"{step_name}.capture",
                                "logical_source": logical,
                                **rule_meta,
                            }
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
                if inp.query is not None:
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
                    ct_proof = self._fetch_proof(reader, f"ClaimType:{ct_name}")
                    ct_env = ct_proof.get("envelope") if isinstance(ct_proof, Mapping) else None
                    if not isinstance(ct_env, Mapping):
                        raise PipelineError(
                            f"pipeline {self.name!r}: ClaimType {ct_name!r} "
                            "is not accepted at this coordinate"
                        )
                    ct = ClaimType.model_validate(ct_env)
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
                    subj_param: str | None = None
                    if inp.subject is None:
                        subj_param = inp.subject_param or f"{inp.name}_subject"
                        if subj_param not in proc_param_fields:
                            proc_param_fields[subj_param] = "string{min_len: 1, max_len: 256}"
                    else:
                        _check_state_input_subject(
                            inp.subject, name=inp.name, subject_kind=resolved_sk
                        )
                    state_step_specs.append((inp, subj_param, resolved_sk))

        state_only = not file_step_specs and not direct_capture_inputs
        observed_at_field: str | None = None
        if state_only:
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

        out_fields = {"reduced": f"capture<{derived_cc_name}>"}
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
                ct_proof = self._fetch_proof(reader, f"ClaimType:{pred}")
                ct_env = ct_proof.get("envelope") if isinstance(ct_proof, Mapping) else None
                if not isinstance(ct_env, Mapping):
                    continue
                existing_ct = ClaimType.model_validate(ct_env)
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
            "state_only": state_only,
            "observed_at_field": observed_at_field,
        }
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
            fetched = seq.call(
                step_name,
                slot="read_file",
                input=ws_input,
                captures={"capture": cc_clean},
            )
            reduce_call_inputs[inp_name] = fetched["capture"]

        for inp_name, param_name in direct_capture_inputs:
            reduce_call_inputs[inp_name] = seq.input[param_name]

        for state_inp, subj_param, resolved_sk in state_step_specs:
            if state_inp.query is not None:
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

        plan_digest_payload = {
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
            contracts_to_author=tuple(contracts_to_author),
            capture_contract_to_author=cc_to_author,
            capability_to_author=capability_to_author,
            claim_type_successions=tuple(claim_type_successions),
            procedure_sequence=seq,
        )
        self._cached_synth = synth
        return synth

    def plan(self) -> PipelinePlan:
        """Compute the exact synthesized artifact inventory at the pinned coordinate."""

        return self._synthesize().plan

    def change_set(self, *, rationale: str | None = None) -> ChangeSetDraft:
        """Build the atomic ``ChangeSetDraft`` staging all synthesized pipeline artifacts."""

        synth = self._synthesize()
        draft = self._pinned_reader().change_set(rationale=rationale or self.rationale)
        for c_name, c_ver, c_fields, c_desc in synth.contracts_to_author:
            draft.contract(c_name, version=c_ver, fields=c_fields, description=c_desc)
        if synth.capture_contract_to_author is not None:
            draft.capture_contract(synth.capture_contract_to_author)
        if synth.capability_to_author is not None:
            cap_name, cap_ver, cap_desc, in_ref, out_ref = synth.capability_to_author
            draft.capability(
                cap_name,
                version=cap_ver,
                description=cap_desc,
                effect="pure",
                in_=in_ref,
                out=out_ref,
            )
        for successor_ct in synth.claim_type_successions:
            draft.succeed_claim_type(successor_ct, carry_all=True)
        draft.procedure(definition=synth.procedure_sequence)
        return draft

    def _assert_coordinate_current(self) -> None:
        expected = (
            self._last_preview.coordinate
            if self._last_preview is not None and self._last_preview.coordinate is not None
            else self._coordinate
        )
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

    def preview(self) -> PipelinePreview:
        """Run unified single-pass local + daemon preflight without submitting."""

        self._assert_coordinate_current()
        synth = self._synthesize()
        draft_preview = self.change_set().preview()
        if (
            draft_preview.coordinate is not None
            and draft_preview.coordinate.git_oid != self._coordinate.git_oid
        ):
            raise PipelineStalePreviewError(
                self.name,
                previewed=self._coordinate,
                current=draft_preview.coordinate,
            )
        result = PipelinePreview(
            plan=synth.plan,
            draft_preview=draft_preview,
            coordinate=self._coordinate,
        )
        self._last_preview = result
        return result

    def prepare(self) -> Intent:
        """Compile and preflight the pipeline changeset, refusing a stale coordinate or preview."""

        self._assert_coordinate_current()
        intent = self.change_set().prepare()
        coord = (
            None if intent._preflight is None else intent._preflight.certificate.accepted_coordinate
        )
        if coord is not None and coord.git_oid != self._coordinate.git_oid:
            raise PipelineStalePreviewError(
                self.name,
                previewed=self._coordinate,
                current=coord,
            )
        return intent

    def submit(self, *, accept: WriteAccept = "if_allowed") -> Intent:
        """Compile and submit the pipeline changeset atomically, refusing a stale coordinate."""

        intent = self.prepare()
        if intent.refused:
            return intent
        return intent.submit(accept=accept)

    def succeed(
        self,
        *,
        carry_lines: bool = True,
        bindings: Mapping[str, str] | None = None,
        line_overrides: Mapping[str, Mapping[str, Any]] | None = None,
        renew_mandate: bool = False,
        mandate_expires: str | timedelta | datetime | None = None,
        rationale: str | None = None,
    ) -> AutomationSuccessionDraft:
        """Build an atomic succession draft carrying affected Lines and Mandates cleanly."""

        from cruxible_client.authoring.automation import AutomationSuccessionDraft

        return AutomationSuccessionDraft(
            self._cx,
            name=self.name,
            procedure=self,
            carry_lines=carry_lines,
            bindings=bindings,
            line_overrides=line_overrides,
            renew_mandate=renew_mandate,
            mandate_expires=mandate_expires,
            rationale=rationale or self.rationale,
        )

    def bind_line(
        self,
        name: str | None = None,
        *,
        max_authority: Literal["observe", "propose", "settle"] = "propose",
        provider: str | None = None,
        operation: str | None = None,
        bindings: Mapping[str, str] | None = None,
        parameters: CanonicalValue | None = None,
        budgets: Mapping[str, int] | None = None,
        acquisition: Mapping[str, Mapping[str, object]] | None = None,
        trigger_input: str | None = None,
        findings: LineFindings | None = None,
        mandate: Literal["propose", "settle"] | None = None,
        mandate_name: str | None = None,
        allow_create: bool | Sequence[str] = False,
        expires: str | timedelta | datetime | None = "P30D",
        valid_from: datetime | None = None,
        subjects: Literal["expected"] | None = None,
        trigger: tuple[str, AuthoringTriggerSchedule] | None = None,
        rationale: str | None = None,
    ) -> ChangeSetDraft:
        """Build a ``ChangeSetDraft`` binding a Line (and optional Mandate/Trigger) to this
        pipeline.

        When ``provider`` is omitted and ``bindings`` does not bind ``reduce``,
        Line lowering automatically fits the sole live provider operation serving
        ``<pipeline>.reduce``. Pass ``provider="dist[/build]"`` (and optional
        ``operation``) to pin a specific build when multiple builds exist.
        """

        line_name = name or self.name
        line_bindings: dict[str, str] = {} if bindings is None else dict(bindings)
        if provider is not None and "reduce" not in line_bindings:
            op_name = operation or f"{self.name}.reduce"
            _, has_op_sep, _ = provider.partition("#")
            line_bindings["reduce"] = provider if has_op_sep else f"{provider}#{op_name}"

        # Use the latest head coordinate so newly published providers / Procedures are visible.
        head = self._cx._client.head(self._cx._instance_id)
        ctx = (
            self._cx.at(AcceptedCoordinate.model_validate(head.coordinate.model_dump(mode="json")))
            if head.coordinate is not None
            else self._cx
        )
        merged_acquisition: dict[str, Mapping[str, object]] = {}
        for inp in self.inputs:
            if isinstance(inp, SourcePipelineInput) and inp.source_id is not None:
                rule_entry: dict[str, object] = {}
                if inp.max_age is not None:
                    rule_entry["max_age"] = inp.max_age
                if inp.on_stale is not None:
                    rule_entry["on_stale"] = inp.on_stale
                if inp.on_unavailable is not None:
                    rule_entry["on_unavailable"] = inp.on_unavailable
                if inp.on_oversized is not None:
                    rule_entry["on_oversized"] = inp.on_oversized
                if inp.origins is not None:
                    rule_entry["origins"] = list(inp.origins)
                if rule_entry:
                    merged_acquisition[f"fetch_{inp.name}.capture"] = rule_entry
        if acquisition is not None:
            merged_acquisition.update(acquisition)

        draft = ctx.change_set(rationale=rationale or f"Bind line {line_name} to {self.name}.")
        draft.line(
            name=line_name,
            procedure=self.name,
            bindings=line_bindings or None,
            findings=findings,
            acquisition=merged_acquisition or None,
            max_authority=max_authority,
            trigger_input=trigger_input,
            parameters=parameters,
            budgets=budgets,
        )

        if mandate is not None:
            grants = mandate
            if grants == "settle" and max_authority != "settle":
                raise PipelineError(
                    f"bind_line({line_name!r}): mandate='settle' requires max_authority='settle'"
                )
            m_name = mandate_name or f"{line_name}.mandate"
            expires_str, expires_dt = _format_expires(expires)
            if isinstance(allow_create, bool):
                create_kinds: tuple[str, ...] = (
                    tuple(
                        sorted(
                            {
                                target.subject_kind
                                for _, target in self.outputs
                                if target.create != "never"
                            }
                        )
                    )
                    if allow_create
                    else ()
                )
            else:
                create_kinds = tuple(sorted(set(allow_create)))

            if grants == "propose":
                namespaces = ["claims"]
                for kind in create_kinds:
                    ns = f"subjects/{kind}"
                    if ns not in namespaces:
                        namespaces.append(ns)
                mandate_input = ProcedureMandateInput(
                    kind="procedure_mandate",
                    name=m_name,
                    line_name=line_name,
                    grants="propose",
                    namespace=tuple(namespaces),
                    valid_from=valid_from,
                    expires=expires_str,
                    expires_at=expires_dt,
                )
            else:
                predicates = sorted(
                    {f.predicate for _, target in self.outputs for f in target.fields}
                )
                scope_items = tuple(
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
                mandate_input = ProcedureMandateInput(
                    kind="procedure_mandate",
                    name=m_name,
                    line_name=line_name,
                    grants="settle",
                    namespace=("claims",),
                    valid_from=valid_from,
                    expires=expires_str,
                    expires_at=expires_dt,
                    scope=scope_items,
                    subjects=subjects,
                    subject_creation=create_kinds,
                )
            draft.procedure_mandate(mandate_input)

        if trigger is not None:
            trig_name, trig_schedule = trigger
            draft.trigger(name=trig_name, schedule=trig_schedule, line=line_name)

        return draft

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
        dependency_wheels: Sequence[str | Path] = (),
        build_dependency_wheels: Sequence[str | Path] = (),
        declares: str | Path | None = None,
        offline: bool = False,
        dry_run: bool | None = None,
        at: str | None = None,
    ) -> Any:
        """Build and install a plain reducer file against this pipeline via the installed publisher.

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

        return publish_provider_file(
            self._cx._client,
            self._cx._instance_id,
            Path(file),
            name=name,
            version=version,
            move=move,
            only=tuple(sorted(set(only))),
            control_domain=control_domain,
            runtime_wheel=None if runtime_wheel is None else Path(runtime_wheel),
            dependency_wheels=tuple(Path(p) for p in dependency_wheels),
            build_dependency_wheels=tuple(Path(p) for p in build_dependency_wheels),
            declares=None if declares is None else Path(declares),
            offline=offline,
            dry_run=dry_run,
            at=at,
            pipeline=self.name,
            fn=fn,
        )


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
    pinned = getattr(cx, "_pinned_coordinate", None)
    if isinstance(pinned, AcceptedCoordinate):
        return pinned
    head = cx._client.head(cx._instance_id).coordinate
    return AcceptedCoordinate.model_validate(head.model_dump(mode="json"))


def _role_str(raw: object) -> ClaimRoleName:
    val = raw.value if isinstance(raw, Enum) else str(raw)
    if val not in ("normative", "observation", "environment_binding", "derivation"):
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
    claim_types: dict[str, ClaimType] = {}

    for defn in pending_definitions:
        if isinstance(defn, SubjectKindInput) and defn.name == kind and not defn.retire:
            sk_info = OrientSubjectKind(
                kind=defn.name,
                rule="minted" if defn.minted else "keys",
                keys=tuple(defn.keys),
            )
        elif isinstance(defn, ClaimTypeInput):
            ct = defn.claim_type
            if kind in ct.allowed_subject_kinds and ct.lifecycle.state == "live":
                claim_types[ct.predicate] = ct
        elif isinstance(defn, ClaimTypeSuccessionInput):
            ct = defn.successor
            if kind in ct.allowed_subject_kinds and ct.lifecycle.state == "live":
                claim_types[ct.predicate] = ct

    if sk_info is None:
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
            if ct_row.predicate in claim_types:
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
    pending_definitions: Sequence[WriteDefinitionInput] = (),
) -> PipelineTarget:
    """Build a canonical ``PipelineTarget`` from a ``Subject`` class or accepted kind name."""
    from cruxible_client.contracts.get_reads import GetRequest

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
        cx, kind, coordinate=coord, pending_definitions=pending_definitions
    )

    if sk_info is None:
        if model is None:
            raise PipelineError(
                f"no accepted SubjectKind declares {kind!r}; "
                "author it first or pass a Subject class"
            )
        key_infos = model.key_fields()
        if model.minted:
            raise PipelineError(
                f"SubjectKind {kind!r} is minted (no key ClaimTypes); pipeline targets require keys"
            )
        key_preds = tuple(kf.predicate for kf in key_infos) if key_infos else (f"{kind}.id",)
    else:
        if not sk_info.keys:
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
        ct = claim_types.get(pred)
        if ct is None and "." in target_field:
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
                    if kind in loaded.allowed_subject_kinds:
                        ct = loaded
            except Exception:
                ct = None

        if ct is not None:
            permitted = tuple(_role_str(r) for r in ct.permitted_roles)
            if role is not None:
                chosen_role = _role_str(role)
                if chosen_role not in permitted:
                    raise PipelineError(
                        f"ClaimType {ct.predicate!r} does not permit role {chosen_role!r}; "
                        f"permitted roles: {', '.join(permitted)}"
                    )
            elif ct.default_role is not None:
                chosen_role = _role_str(ct.default_role)
            elif "observation" in permitted:
                chosen_role = "observation"
            elif len(permitted) == 1:
                chosen_role = permitted[0]
            else:
                raise PipelineError(
                    f"ClaimType {ct.predicate!r} permits multiple roles ({', '.join(permitted)}); "
                    "pass role= explicitly"
                )
            ev_req: EvidenceRequirement = ct.evidence_requirement
            vtype_str = render_type(ct.value)
            cardinality: Literal["one", "many"] = ct.cardinality
        elif is_model and (
            row_field in schema_fields
            or target_field in schema_fields
            or any(info.predicate == pred for info in schema_fields.values())
        ):
            info = next(
                i
                for i in schema_fields.values()
                if i.predicate == pred or i.name in (target_field, row_field)
            )
            chosen_role = _role_str(role or info.spec.role or "normative")
            ev_req = info.spec.evidence or ("captured" if chosen_role == "observation" else "self")
            vtype_str = render_type(info.field_type)
            cardinality = info.cardinality
        else:
            raise PipelineError(f"ClaimType {pred!r} is not declared on SubjectKind {kind!r}")

        field_specs.append(
            PipelineFieldSpec(
                row_field=row_field,
                predicate=pred,
                value_type=vtype_str,
                role=chosen_role,
                evidence_requirement=ev_req,
                cardinality=cardinality,
                replaces=replaces_tuple,
            )
        )

    return build_pipeline_target(
        subject_kind=kind,
        create=create,
        key_specs=key_specs,
        field_specs=field_specs,
        coordinate=coord,
        instance_id=cx._instance_id,
        records_name=records,
    )


def _synth_to_inputs(pipe: PipelineDraft) -> list[WriteDefinitionInput]:
    synth = pipe._synthesize()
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
    provider: str | None,
    operation: str | None,
) -> dict[str, str]:
    merged: dict[str, str] = {}
    if override_bindings:
        merged.update({str(k): str(v) for k, v in override_bindings.items()})
    if provider is not None and "reduce" not in merged:
        merged["reduce"] = f"{provider}#{operation}" if operation else provider
    return merged


def compile_pipeline_definitions(
    cx: Cruxible,
    pipe: PipelineDraft,
    *,
    bindings: Mapping[str, str] | None = None,
    provider: str | None = None,
    operation: str | None = None,
    parameters: Mapping[str, Any] | None = None,
    mandate: PipelineMandateMode | None = None,
    expires: str | timedelta | datetime | None = None,
    schedule: AuthoringTriggerSchedule | None = None,
    carry_lines: bool = True,
    renew_mandate: bool = True,
    line_name: str | None = None,
    mandate_name: str | None = None,
    trigger_name: str | None = None,
    findings: LineFindings | None = None,
) -> tuple[str, tuple[WriteDefinitionInput, ...]]:
    """Compile a new pipeline registration or atomic single-tx pipeline succession."""
    if not isinstance(pipe, PipelineDraft):
        raise TypeError(
            f"tx.stage() expects a PipelineDraft from cx.pipeline(...), got {type(pipe).__name__}"
        )

    eff_mandate: PipelineMandateMode = "settle" if mandate is None else mandate
    eff_expires = "P30D" if expires is None else expires
    eff_line_name = line_name or pipe.name
    eff_mandate_name = mandate_name or f"{eff_line_name}.mandate"
    eff_trigger_name = trigger_name or f"{eff_line_name}.trigger"
    eff_bindings = _merge_reduce_bindings(
        override_bindings=bindings,
        provider=provider,
        operation=operation,
    )

    members: list[WriteDefinitionInput] = _synth_to_inputs(pipe)
    exists = _procedure_exists(cx, pipe.name, coordinate=pipe.coordinate)

    if exists:
        from cruxible_client.authoring.automation import (
            _line_acquisition_for_carry,
            _line_bindings_for_carry,
            _line_budgets_for_carry,
            _line_secrets_for_carry,
            _propose_namespace_for_demoted,
        )

        succ = pipe.succeed(
            carry_lines=carry_lines,
            bindings=eff_bindings or None,
            renew_mandate=renew_mandate and eff_mandate == "settle",
            mandate_expires=eff_expires,
        )
        closure = succ._compute_closure()
        if carry_lines:
            for line_summary in closure.affected_lines:
                spec = closure.line_specs[line_summary.name]
                carried_bindings = _line_bindings_for_carry(
                    spec,
                    old_slot_caps=closure.old_slot_caps,
                    new_slot_caps=closure.new_slot_caps,
                    override_bindings=eff_bindings or None,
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
                    if parameters is not None
                    else dict(cast(Mapping[str, Any], spec.parameters))
                )
                members.append(
                    LineInput(
                        kind="line",
                        name=line_summary.name,
                        procedure_name=pipe.name,
                        bindings=carried_bindings,
                        secrets=cast(Any, carried_secrets),
                        findings=findings or spec.findings,
                        acquisition=cast(Any, carried_acq),
                        max_authority=spec.max_authority,
                        trigger_input=spec.trigger_input,
                        parameters=line_params,
                        budgets=cast(Any, carried_budgets),
                        occurrence_epoch=int(spec.occurrence_epoch),
                    )
                )
            for m_summary in closure.affected_mandates:
                m_spec = closure.mandate_specs[m_summary.name]
                if (
                    renew_mandate
                    and eff_mandate == "settle"
                    and m_spec.grants == "settle"
                    and m_spec.scope
                ):
                    members.append(
                        succ._renewed_settle_mandate_input(m_summary.name, m_summary.line, m_spec)
                    )
                else:
                    members.append(
                        ProcedureMandateInput(
                            kind="procedure_mandate",
                            name=m_summary.name,
                            line_name=m_summary.line,
                            grants="propose",
                            namespace=_propose_namespace_for_demoted(m_spec),
                            valid_from=m_spec.valid_from,
                            expires_at=m_spec.expires_at,
                            suspended=m_spec.suspended,
                        )
                    )
        return pipe.name, tuple(members)

    if eff_bindings or schedule is not None or line_name is not None or parameters is not None:
        max_auth: Literal["observe", "propose", "settle"] = (
            "settle" if eff_mandate == "settle" else "propose"
        )
        members.append(
            LineInput(
                kind="line",
                name=eff_line_name,
                procedure_name=pipe.name,
                bindings=eff_bindings,
                findings=findings or LineFindings(),
                max_authority=max_auth,
                parameters=dict(parameters) if parameters is not None else {},
            )
        )
        if eff_mandate != "none":
            expires_str, expires_dt = _format_expires(eff_expires)
            create_kinds = tuple(
                sorted(
                    {
                        target.subject_kind
                        for _rs, target in pipe.outputs
                        if target.create == "if_absent"
                    }
                )
            )
            if eff_mandate == "propose":
                namespaces = ["claims", *(f"subjects/{k}" for k in create_kinds)]
                members.append(
                    ProcedureMandateInput(
                        kind="procedure_mandate",
                        name=eff_mandate_name,
                        line_name=eff_line_name,
                        grants="propose",
                        namespace=tuple(dict.fromkeys(namespaces)),
                        expires=expires_str,
                        expires_at=expires_dt,
                    )
                )
            else:
                predicates = sorted(
                    {f.predicate for _rs, target in pipe.outputs for f in target.fields}
                )
                scope_items = tuple(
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
                members.append(
                    ProcedureMandateInput(
                        kind="procedure_mandate",
                        name=eff_mandate_name,
                        line_name=eff_line_name,
                        grants="settle",
                        namespace=("claims",),
                        expires=expires_str,
                        expires_at=expires_dt,
                        scope=scope_items,
                        subject_creation=create_kinds,
                    )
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

    return pipe.name, tuple(members)


__all__ = [
    "FilePipelineInput",
    "PipelineDraft",
    "PipelineError",
    "PipelineFieldSpec",
    "PipelineInput",
    "PipelineKeyPartSpec",
    "PipelineMandateMode",
    "PipelinePlan",
    "PipelinePreview",
    "PipelineRefusalSpec",
    "PipelineStalePreviewError",
    "PipelineTarget",
    "SourcePipelineInput",
    "StatePipelineInput",
    "build_pipeline_target",
    "build_subject_pipeline_target",
    "compile_pipeline_definitions",
]
