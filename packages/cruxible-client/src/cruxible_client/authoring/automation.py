"""First-class automation succession and governance-enforced Mandate renewal (Wave 2 F5.3).

``cx.automation(name).succeed(procedure=..., carry_lines=True)`` (and
``pipe.succeed(...)``) computes the complete dependent closure of an accepted
Procedure at one accepted coordinate (affected live Lines, live Mandates with
exact demotion/retention reasons, affected Triggers, and exact digests) and
builds one atomic succession changeset.

``cx.line(name).renew_mandate(mandate_name, preserve_scope=True, expires=...)``
builds a scope-preserving Mandate renewal candidate (automatically recovering
settled scope when renewing a Mandate that was demoted to propose by a Line
move or Procedure succession) without manual microsecond ``valid_from`` JSON
patching, while preserving independent governance approval.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal

from cruxible_client.authoring.pipeline import (
    PipelineDraft,
    PipelineError,
    PipelineStalePreviewError,
    _format_expires,
    _parse_iso_datetime,
    _validate_preserved_scope_covers_pipeline,
)
from cruxible_client.authoring.procedures import Sequence as ProcedureSequence
from cruxible_client.contracts.authoring.inputs import ProcedureInput, ProcedureMandateInput
from cruxible_client.contracts.authoring.models import (
    MandateConditionAuthoring,
    MandateScopeAuthoring,
)
from cruxible_client.contracts.get_reads import GetHistory, GetRequest
from cruxible_client.contracts.procedure_mandates import (
    SETTLE_NAMESPACE_ROOT,
    MandateClaimScope,
    MandateCondition,
    ProcedureMandate,
    procedure_mandate_digest,
)
from cruxible_client.contracts.procedures.authored import ProcedureSpec
from cruxible_client.contracts.procedures.line_specs import LineSpec, line_spec_digest
from cruxible_client.contracts.projection import AcceptedCoordinate

if TYPE_CHECKING:  # pragma: no cover - typing only
    from cruxible_client.authoring.procedures import CompositionDiagnostic
    from cruxible_client.authoring.sdk import (
        ChangeSetDraft,
        Cruxible,
        DraftPreview,
        Intent,
    )
    from cruxible_client.authoring.sdk_types import Diagnostic
    from cruxible_client.contracts.write import WriteAccept


def _head_coordinate(cx: Cruxible) -> AcceptedCoordinate:
    head = cx._client.head(cx._instance_id)
    if head.coordinate is None:
        raise PipelineError("instance has no accepted coordinate")
    return AcceptedCoordinate.model_validate(head.coordinate.model_dump(mode="json"))


def _fetch_proof(reader: Cruxible, ref: str) -> Mapping[str, Any] | None:
    try:
        res = reader._get(ref, "proof", None, None)
    except Exception:
        return None
    return res.proof if isinstance(res.proof, Mapping) else None


def _query_rows(
    reader: Cruxible,
    kind: str,
    *,
    where: Mapping[str, Any],
    select: Sequence[str] | None = None,
) -> tuple[dict[str, Any], ...]:
    from cruxible_client.contracts.compact_query import QUERY_MAX_LIMIT

    filters = [{"field": k, "eq": v} for k, v in where.items()]
    first_page = reader.query(
        kind,
        where=filters,
        select=list(select) if select else None,
        limit=QUERY_MAX_LIMIT,
    )
    rows: list[dict[str, Any]] = []
    for page in first_page.pages():
        if page.page.capped:
            raise PipelineError(
                f"complete {kind} closure discovery hit server cap "
                f"({', '.join(page.page.capped)}); refusing incomplete preview or submission"
            )
        rows.extend(dict(row) for row in page.rows)
        if page.truncated and page.next_cursor is None:
            raise PipelineError(
                f"complete {kind} closure discovery was truncated without a continuation cursor; "
                "refusing incomplete preview or submission"
            )
    return tuple(rows)


def _mandate_scope_to_authoring(
    scope: tuple[MandateClaimScope, ...],
) -> tuple[MandateScopeAuthoring, ...]:
    out: list[MandateScopeAuthoring] = []
    for item in scope:
        payload: dict[str, Any] = {
            "claim_type": item.claim_type.target.name,
            "changes": item.changes.model_dump(mode="json", exclude_none=True),
            "binding_subject_role": item.binding_subject_role,
        }
        if item.value is not None:
            payload["value"] = item.value.model_dump(mode="json", by_alias=True, exclude_none=True)
        out.append(MandateScopeAuthoring.model_validate(payload))
    return tuple(out)


def _mandate_condition_to_authoring(
    condition: MandateCondition | None,
) -> MandateConditionAuthoring | None:
    if condition is None:
        return None
    return MandateConditionAuthoring(
        query_name=condition.query.target.name,
        binding_parameter=condition.binding_parameter,
        value_parameter=condition.value_parameter,
        before_parameter=condition.before_parameter,
        fixed_parameters=condition.fixed_parameters,
        required_fields=condition.required_fields,
        fallback=condition.fallback,
    )


def _line_bindings_for_carry(
    line: LineSpec,
    *,
    old_slot_caps: Mapping[str, str],
    new_slot_caps: Mapping[str, str],
    override_bindings: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Carry exact provider build#operation pins for unchanged slots; apply caller overrides."""

    carried: dict[str, str] = {}
    for slot_name, binding in line.bindings.items():
        if slot_name not in new_slot_caps:
            continue
        if old_slot_caps.get(slot_name) == new_slot_caps.get(slot_name):
            carried[slot_name] = f"{binding.build.target.name}#{binding.operation}"
    if override_bindings:
        carried.update(dict(override_bindings))
    return carried


def _line_secrets_for_carry(
    line: LineSpec,
    *,
    old_slot_caps: Mapping[str, str],
    new_slot_caps: Mapping[str, str],
) -> dict[str, dict[str, object]]:
    secrets: dict[str, dict[str, object]] = {}
    for slot_name, binding in line.bindings.items():
        if slot_name not in new_slot_caps or not binding.secrets:
            continue
        if old_slot_caps.get(slot_name) != new_slot_caps.get(slot_name):
            continue
        secrets[slot_name] = {
            k: v.model_dump(mode="json", exclude_none=True) for k, v in binding.secrets.items()
        }
    return secrets


def _line_acquisition_for_carry(line: LineSpec) -> dict[str, dict[str, object]]:
    return {
        alias: rule.model_dump(mode="json", exclude_none=True)
        for alias, rule in line.acquisition.items()
    }


def _line_budgets_for_carry(line: LineSpec) -> dict[str, int]:
    return {
        k: v
        for k, v in line.budgets.model_dump(mode="json", exclude_none=True).items()
        if isinstance(v, int)
    }


def _propose_namespace_for_demoted(mandate: ProcedureMandate) -> tuple[str, ...]:
    namespaces = list(mandate.namespace) if mandate.namespace else ["claims"]
    for kind in mandate.subject_creation:
        ns = f"subjects/{kind}"
        if ns not in namespaces:
            namespaces.append(ns)
    return tuple(namespaces)


def _mandate_state_at(mandate: ProcedureMandate, now: datetime) -> str:
    if mandate.lifecycle.state != "live":
        return mandate.lifecycle.state
    if mandate.suspended:
        return "suspended"
    if now < mandate.valid_from:
        return "not_yet_valid"
    if now >= mandate.expires_at:
        return "expired"
    return "active"


@dataclass(frozen=True)
class AffectedLineSummary:
    """One live Line depending on a succeeded Procedure."""

    name: str
    old_digest: str
    action: Literal["carried", "not_carried"]
    authority: Literal["observe", "propose", "settle"]
    enabled: bool
    triggers: tuple[str, ...]


@dataclass(frozen=True)
class AffectedMandateSummary:
    """One live ProcedureMandate depending on a succeeded Line."""

    name: str
    line: str
    old_digest: str
    old_grants: Literal["propose", "settle"]
    new_grants: Literal["propose", "settle"]
    disposition: Literal["demoted_to_propose", "retained_propose", "renewed_settle", "not_carried"]
    reason: str
    valid_from: datetime
    expires_at: datetime
    state: str


@dataclass(frozen=True)
class AffectedTriggerSummary:
    """One live Trigger aimed at an affected Line."""

    name: str
    line: str
    schedule: str
    enablement_reset: bool


@dataclass(frozen=True)
class AutomationSuccessionPreview:
    """Complete dependent closure + single-pass preflight for an automation succession."""

    procedure_name: str
    old_procedure_digest: str | None
    carry_lines: bool
    affected_lines: tuple[AffectedLineSummary, ...]
    affected_mandates: tuple[AffectedMandateSummary, ...]
    affected_triggers: tuple[AffectedTriggerSummary, ...]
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


@dataclass(frozen=True)
class MandateDemotionInfo:
    """History record of a settle -> propose demotion detected on a Mandate."""

    mandate_name: str
    from_grants: Literal["propose", "settle"]
    to_grants: Literal["propose", "settle"]
    previous_digest: str
    previous_line_digest: str
    restored: bool


@dataclass(frozen=True)
class MandateRenewalPreview:
    """Typed preview of a scope-preserving Mandate renewal candidate."""

    mandate_name: str
    line_name: str
    line_digest: str
    previous_line_digest: str
    previous_mandate_digest: str
    previous_grants: Literal["propose", "settle"]
    proposed_grants: Literal["propose", "settle"]
    restored_from_demotion: bool
    demotions: tuple[MandateDemotionInfo, ...]
    previous_valid_from: datetime
    previous_expires_at: datetime
    previous_duration_seconds: float
    proposed_valid_from: datetime | None
    proposed_expires_at: datetime | None
    proposed_expires: str | None
    duration_changed: bool
    scope_predicates: tuple[str, ...]
    subject_creation: tuple[str, ...]
    affected_triggers: tuple[str, ...]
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


@dataclass
class _SuccessionClosure:
    coordinate: AcceptedCoordinate
    old_procedure_digest: str | None
    old_slot_caps: dict[str, str]
    new_slot_caps: dict[str, str]
    affected_lines: tuple[AffectedLineSummary, ...]
    line_specs: dict[str, LineSpec]
    affected_mandates: tuple[AffectedMandateSummary, ...]
    mandate_specs: dict[str, ProcedureMandate]
    affected_triggers: tuple[AffectedTriggerSummary, ...]


def _procedure_target_name(
    procedure: PipelineDraft | ProcedureSequence | ProcedureInput | ProcedureSpec,
) -> str:
    if isinstance(procedure, PipelineDraft):
        return procedure.name
    if isinstance(procedure, ProcedureSequence):
        return procedure.procedure.removeprefix("Procedure:")
    if isinstance(procedure, ProcedureSpec):
        return procedure.procedure.removeprefix("Procedure:")
    assert isinstance(procedure, ProcedureInput)
    return procedure.spec.procedure.removeprefix("Procedure:")


def _resolve_definition_slot_caps(
    cx: Cruxible,
    coord: AcceptedCoordinate,
    definition: Any,
    *,
    prefix: str = "",
    depth: int = 0,
    cache: dict[str, Any] | None = None,
) -> dict[str, str]:
    """Resolve top-level and invoked-child qualified slot capability spellings."""

    if depth > 16:
        raise PipelineError("invoked Procedures nest too deeply to resolve slot bindings")
    resolved_cache = {} if cache is None else cache
    found: dict[str, str] = {
        prefix + slot_name: slot.capability.spelling for slot_name, slot in definition.slots.items()
    }
    for node in definition.nodes:
        if getattr(node, "kind", None) != "invoke":
            continue
        child_name = node.procedure.target.name
        if child_name not in resolved_cache:
            try:
                child_readiness = cx._client.procedure_readiness(
                    cx._instance_id, child_name, at=coord
                )
            except Exception as exc:
                raise PipelineError(
                    f"could not resolve invoked child Procedure {child_name!r} at "
                    f"{coord.git_oid[:12]} to carry qualified slot bindings: {exc}"
                ) from exc
            resolved_cache[child_name] = child_readiness.artifact.definition
        child_def = resolved_cache[child_name]
        found.update(
            _resolve_definition_slot_caps(
                cx,
                coord,
                child_def,
                prefix=f"{prefix}{node.node_id}.",
                depth=depth + 1,
                cache=resolved_cache,
            )
        )
    return found


def _extract_new_slot_caps(
    cx: Cruxible,
    coord: AcceptedCoordinate,
    procedure: PipelineDraft | ProcedureSequence | ProcedureInput | ProcedureSpec,
    *,
    cache: dict[str, Any] | None = None,
) -> dict[str, str]:
    from cruxible_client.contracts.procedures.authored import InvokeStep

    if isinstance(procedure, PipelineDraft):
        spec = procedure._synthesize().procedure_sequence.spec()
    elif isinstance(procedure, ProcedureSequence):
        spec = procedure.spec()
    elif isinstance(procedure, ProcedureSpec):
        spec = procedure
    else:
        assert isinstance(procedure, ProcedureInput)
        spec = procedure.spec
    resolved_cache = {} if cache is None else cache
    found: dict[str, str] = {name: slot.capability.spelling for name, slot in spec.slots.items()}
    for index, step in enumerate(spec.steps):
        if not isinstance(step, InvokeStep):
            continue
        node_id = step.id if step.id is not None else (step.as_ or f"step_{index + 1}")
        child_name = step.invoke.removeprefix("Procedure:")
        if child_name not in resolved_cache:
            try:
                child_readiness = cx._client.procedure_readiness(
                    cx._instance_id, child_name, at=coord
                )
            except Exception as exc:
                raise PipelineError(
                    f"could not resolve invoked child Procedure {child_name!r} at "
                    f"{coord.git_oid[:12]} to carry qualified slot bindings: {exc}"
                ) from exc
            resolved_cache[child_name] = child_readiness.artifact.definition
        child_def = resolved_cache[child_name]
        found.update(
            _resolve_definition_slot_caps(
                cx,
                coord,
                child_def,
                prefix=f"{node_id}.",
                depth=1,
                cache=resolved_cache,
            )
        )
    return found


def _compute_succession_closure(
    cx: Cruxible,
    *,
    name: str,
    procedure: PipelineDraft | ProcedureSequence | ProcedureInput | ProcedureSpec,
    coordinate: AcceptedCoordinate,
    carry_lines: bool = True,
    renew_mandate: bool = False,
) -> _SuccessionClosure:
    """Compute the Line/Mandate/Trigger closure affected by succeeding ``name``."""

    reader = cx.at(coordinate)
    now = datetime.fromisoformat(cx._evaluation_time())
    old_proc_digest: str | None = None
    old_slot_caps: dict[str, str] = {}
    child_cache: dict[str, Any] = {}
    readiness: Any = None
    try:
        readiness = cx._client.procedure_readiness(cx._instance_id, name, at=coordinate)
    except Exception as exc:
        status_code = getattr(exc, "status_code", None)
        code = str(getattr(exc, "code", "") or "")
        if status_code == 404 or "not_found" in code or "absent" in code:
            readiness = None
        else:
            raise PipelineError(
                f"could not inspect existing Procedure {name!r} at {coordinate.git_oid[:12]}: {exc}"
            ) from exc
    if readiness is not None:
        old_proc_digest = readiness.artifact_digest
        old_slot_caps = _resolve_definition_slot_caps(
            cx,
            coordinate,
            readiness.artifact.definition,
            cache=child_cache,
        )

    new_slot_caps = _extract_new_slot_caps(cx, coordinate, procedure, cache=child_cache)

    # Indexed query (default live predicate matches partial index lines_by_procedure).
    line_rows = _query_rows(
        reader,
        "Line",
        where={"procedure": f"Procedure:{name}"},
        select=("name", "authority", "enabled"),
    )
    affected_lines: list[AffectedLineSummary] = []
    line_specs: dict[str, LineSpec] = {}
    affected_mandates: list[AffectedMandateSummary] = []
    mandate_specs: dict[str, ProcedureMandate] = {}
    affected_triggers: list[AffectedTriggerSummary] = []

    for row in sorted(line_rows, key=lambda r: str(r.get("name", ""))):
        line_name = str(row["name"]).removeprefix("Line:")
        line_proof = _fetch_proof(reader, f"Line:{line_name}")
        env = line_proof.get("envelope") if isinstance(line_proof, Mapping) else None
        if not isinstance(env, Mapping):
            continue
        spec = LineSpec.model_validate(env)
        line_digest = str(
            (line_proof or {}).get("artifact_digest") or line_spec_digest(spec).tagged
        )
        line_specs[line_name] = spec
        enabled = bool(row.get("enabled", False))

        # Indexed query: (target_kind, target) + default live predicate matches
        # triggers_by_target(target_kind, target, identity) WHERE lifecycle='live'.
        trig_rows = _query_rows(
            reader,
            "Trigger",
            where={"target_kind": "line", "target": f"Line:{line_name}"},
            select=("name", "schedule"),
        )
        trig_names: list[str] = []
        for t_row in sorted(trig_rows, key=lambda r: str(r.get("name", ""))):
            t_name = str(t_row["name"]).removeprefix("Trigger:")
            trig_names.append(t_name)
            affected_triggers.append(
                AffectedTriggerSummary(
                    name=t_name,
                    line=line_name,
                    schedule=str(t_row.get("schedule", "")),
                    enablement_reset=bool(enabled and carry_lines),
                )
            )

        affected_lines.append(
            AffectedLineSummary(
                name=line_name,
                old_digest=line_digest,
                action="carried" if carry_lines else "not_carried",
                authority=spec.max_authority,
                enabled=enabled,
                triggers=tuple(trig_names),
            )
        )

        # Indexed query: ONLY Mandates pinning this Line.
        mandate_rows = _query_rows(
            reader,
            "ProcedureMandate",
            where={"line": f"Line:{line_name}"},
            select=("name", "grant", "state"),
        )
        for m_row in sorted(mandate_rows, key=lambda r: str(r.get("name", ""))):
            m_name = str(m_row["name"]).removeprefix("ProcedureMandate:")
            m_proof = _fetch_proof(reader, f"ProcedureMandate:{m_name}")
            m_env = m_proof.get("envelope") if isinstance(m_proof, Mapping) else None
            if not isinstance(m_env, Mapping):
                continue
            mandate = ProcedureMandate.model_validate(m_env)
            if mandate.lifecycle.state != "live":
                continue
            m_digest = str(
                (m_proof or {}).get("artifact_digest") or procedure_mandate_digest(mandate).tagged
            )
            mandate_specs[m_name] = mandate
            m_state = _mandate_state_at(mandate, now)
            if not carry_lines:
                disposition: Literal[
                    "demoted_to_propose",
                    "retained_propose",
                    "renewed_settle",
                    "not_carried",
                ] = "not_carried"
                new_grants = mandate.grants
                reason = "line_not_carried"
            elif mandate.grants == "settle" and renew_mandate:
                disposition = "renewed_settle"
                new_grants = "settle"
                reason = "renewed_in_succession"
            elif mandate.grants == "settle":
                disposition = "demoted_to_propose"
                new_grants = "propose"
                reason = "procedure_changed"
            else:
                disposition = "retained_propose"
                new_grants = "propose"
                reason = "retained_propose"
            affected_mandates.append(
                AffectedMandateSummary(
                    name=m_name,
                    line=line_name,
                    old_digest=m_digest,
                    old_grants=mandate.grants,
                    new_grants=new_grants,
                    disposition=disposition,
                    reason=reason,
                    valid_from=mandate.valid_from,
                    expires_at=mandate.expires_at,
                    state=m_state,
                )
            )

    return _SuccessionClosure(
        coordinate=coordinate,
        old_procedure_digest=old_proc_digest,
        old_slot_caps=old_slot_caps,
        new_slot_caps=new_slot_caps,
        affected_lines=tuple(affected_lines),
        line_specs=line_specs,
        affected_mandates=tuple(affected_mandates),
        mandate_specs=mandate_specs,
        affected_triggers=tuple(affected_triggers),
    )


def _renewed_settle_mandate_input(
    cx: Cruxible,
    *,
    procedure: PipelineDraft | ProcedureSequence | ProcedureInput | ProcedureSpec,
    mandate_name: str,
    line_name: str,
    mandate: ProcedureMandate,
    mandate_expires: str | timedelta | datetime | None,
    scope_override: Sequence[MandateScopeAuthoring] | None = None,
    valid_from_override: datetime | None = None,
) -> ProcedureMandateInput:
    """Build a scope-preserving settle Mandate successor pinned to the carried Line."""
    expires_str, expires_dt = _format_expires(mandate_expires)
    if (expires_str is None or not expires_str.strip()) and expires_dt is None:
        raise PipelineError(
            f"Renewing settle Mandate {mandate_name!r} requires an explicit expires= "
            "(or expires_at= / mandate_expires=) validity window; no default duration or "
            "previous-span copy is applied. Pass expires= / expires_at= (or "
            "mandate_expires=), or set renew_mandate=False to demote it to propose."
        )
    if scope_override is not None:
        scope_items = tuple(scope_override)
    else:
        scope_items = _mandate_scope_to_authoring(mandate.scope)
        if isinstance(procedure, PipelineDraft):
            _validate_preserved_scope_covers_pipeline(
                procedure, scope_items, mandate_name=mandate_name
            )
    subject_creation = list(mandate.subject_creation)
    if valid_from_override is not None:
        valid_from: datetime | None = valid_from_override
    else:
        now = cx._clock()  # noqa: SLF001
        valid_from = (
            mandate.valid_from + timedelta(microseconds=1) if now <= mandate.valid_from else None
        )
    return ProcedureMandateInput(
        kind="procedure_mandate",
        name=mandate_name,
        line_name=line_name,
        grants="settle",
        namespace=mandate.namespace or ("claims",),
        valid_from=valid_from,
        expires=expires_str,
        expires_at=expires_dt,
        scope=scope_items,
        subject_scope=mandate.subject_scope,
        subjects=mandate.subjects,
        condition=_mandate_condition_to_authoring(mandate.condition),
        subject_creation=tuple(sorted(set(subject_creation))),
        suspended=mandate.suspended,
    )


def _find_demoted_settle_predecessor(
    reader: Cruxible,
    *,
    mandate_name: str,
    coordinate: AcceptedCoordinate,
    current: ProcedureMandate,
    grants_override: Literal["propose", "settle"] | None,
) -> tuple[ProcedureMandate, str] | None:
    """Walk bounded revision history verifying an actual Line-move settle->propose demotion."""

    try:
        hist_res = reader._client.get(
            reader._instance_id,
            request=GetRequest(
                ref=f"ProcedureMandate:{mandate_name}",
                detail="history",
                at=coordinate,
                surface="sdk",
                limit=9,
            ),
        )
    except Exception:
        return None
    history = hist_res.history
    if not isinstance(history, GetHistory) or len(history.revisions) < 2:
        return None
    later = current
    for rev in history.revisions[1:9]:
        try:
            rev_res = reader._get(
                f"ProcedureMandate:{mandate_name}",
                "proof",
                None,
                None,
                at_text=rev.git_oid,
            )
            rev_proof = rev_res.proof if isinstance(rev_res.proof, Mapping) else None
        except Exception:
            return None
        env = rev_proof.get("envelope") if isinstance(rev_proof, Mapping) else None
        if not isinstance(env, Mapping):
            return None
        try:
            prev = ProcedureMandate.model_validate(env)
        except Exception:
            return None
        if prev.line.target != current.line.target:
            return None
        if prev.line.artifact_digest == later.line.artifact_digest:
            if grants_override != "settle" or prev.grants != "propose":
                return None
        if prev.grants == "settle" and prev.scope:
            prev_digest = str(
                (rev_proof or {}).get("artifact_digest") or procedure_mandate_digest(prev).tagged
            )
            return prev, prev_digest
        if prev.grants != "propose":
            return None
        later = prev
    return None


def _plan_mandate_renewal(
    cx: Cruxible,
    *,
    line_name: str,
    mandate_name: str,
    coordinate: AcceptedCoordinate,
    preserve_scope: bool = True,
    expires: str | timedelta | datetime | None = None,
    expires_at: str | datetime | None = None,
    valid_from: str | datetime | None = None,
    grants: Literal["propose", "settle"] | None = None,
    scope: Sequence[MandateScopeAuthoring | Mapping[str, Any]] | None = None,
    subject_creation: Sequence[str] | None = None,
    subjects: Literal["expected"] | None = None,
    suspended: bool | None = None,
) -> ProcedureMandateInput:
    """Plan a scope-preserving Mandate renewal as a ``ProcedureMandateInput``."""

    if expires is not None and expires_at is not None:
        raise PipelineError("Mandate renewal takes either expires= or expires_at=, not both.")
    parsed_expires_at = (
        None if expires_at is None else _parse_iso_datetime(expires_at, label="expires_at=")
    )
    parsed_valid_from = (
        None if valid_from is None else _parse_iso_datetime(valid_from, label="valid_from=")
    )
    raw_expires: str | timedelta | datetime | None = (
        expires if expires is not None else parsed_expires_at
    )
    if raw_expires is None or (isinstance(raw_expires, str) and not raw_expires.strip()):
        raise PipelineError(
            "Mandate renewal requires an explicit expires= (duration such as 'P30D' or "
            "timedelta) or expires_at= (ISO-8601 timestamp or UTC datetime); no default "
            "validity window or previous-span copy is applied."
        )
    expires_str, expires_dt = _format_expires(raw_expires)
    if (expires_str is None or not expires_str.strip()) and expires_dt is None:
        raise PipelineError(
            "Mandate renewal requires an explicit expires= (duration such as 'P30D' or "
            "timedelta) or expires_at= (UTC datetime); no default validity window or "
            "previous-span copy is applied."
        )
    clean_line = line_name.removeprefix("Line:")
    clean_mandate = mandate_name.removeprefix("ProcedureMandate:").removeprefix("Mandate:")
    if scope is not None and (not scope or grants != "settle"):
        raise PipelineError(
            "An explicit renewal scope requires grants='settle' and at least one ClaimType."
        )
    scope_override = (
        tuple(MandateScopeAuthoring.model_validate(item) for item in scope)
        if scope is not None
        else None
    )
    subject_creation_override = (
        None if subject_creation is None else tuple(sorted(set(subject_creation)))
    )

    reader = cx.at(coordinate)
    line_proof = _fetch_proof(reader, f"Line:{clean_line}")
    line_env = line_proof.get("envelope") if isinstance(line_proof, Mapping) else None
    if not isinstance(line_env, Mapping):
        raise PipelineError(
            f"Line {clean_line!r} is not accepted at coordinate {coordinate.git_oid[:12]}"
        )
    LineSpec.model_validate(line_env)

    m_proof = _fetch_proof(reader, f"ProcedureMandate:{clean_mandate}")
    m_env = m_proof.get("envelope") if isinstance(m_proof, Mapping) else None
    if not isinstance(m_env, Mapping):
        raise PipelineError(
            f"ProcedureMandate {clean_mandate!r} is not accepted at coordinate "
            f"{coordinate.git_oid[:12]}"
        )
    current = ProcedureMandate.model_validate(m_env)
    if current.line.target.name != clean_line:
        raise PipelineError(
            f"ProcedureMandate {clean_mandate!r} belongs to Line "
            f"{current.line.target.name!r}, not {clean_line!r}"
        )

    scope_source = current
    if preserve_scope and grants != "propose" and current.grants == "propose":
        found = _find_demoted_settle_predecessor(
            reader,
            mandate_name=clean_mandate,
            coordinate=coordinate,
            current=current,
            grants_override=grants,
        )
        if found is not None:
            scope_source, _prev_digest = found

    target_grants: Literal["propose", "settle"] = (
        grants
        if grants is not None
        else (scope_source.grants if preserve_scope else current.grants)
    )

    if target_grants == "settle":
        scope_items = scope_override or _mandate_scope_to_authoring(scope_source.scope)
        if not scope_items:
            raise PipelineError(
                f"Mandate {clean_mandate!r} has no settle scope to preserve; "
                "pass scope= with explicit ClaimType changes for the new settle grant"
            )
        resolved_sc = (
            subject_creation_override
            if subject_creation_override is not None
            else scope_source.subject_creation
        )
        resolved_subjects = subjects if subjects is not None else scope_source.subjects
        return ProcedureMandateInput(
            kind="procedure_mandate",
            name=clean_mandate,
            line_name=clean_line,
            grants="settle",
            namespace=tuple(
                ns
                for ns in scope_source.namespace
                if ns == SETTLE_NAMESPACE_ROOT or ns.startswith(SETTLE_NAMESPACE_ROOT + "/")
            )
            or (SETTLE_NAMESPACE_ROOT,),
            valid_from=parsed_valid_from,
            expires=expires_str,
            expires_at=expires_dt,
            scope=scope_items,
            subject_scope=scope_source.subject_scope,
            subjects=resolved_subjects,
            condition=_mandate_condition_to_authoring(scope_source.condition),
            subject_creation=resolved_sc,
            suspended=suspended if suspended is not None else current.suspended,
        )
    return ProcedureMandateInput(
        kind="procedure_mandate",
        name=clean_mandate,
        line_name=clean_line,
        grants="propose",
        namespace=current.namespace or ("claims",),
        valid_from=parsed_valid_from,
        expires=expires_str,
        expires_at=expires_dt,
        suspended=suspended if suspended is not None else current.suspended,
    )


class AutomationSuccessionDraft:
    """Atomic Procedure + Line + Mandate succession builder with full closure preview."""

    def __init__(
        self,
        cx: Cruxible,
        *,
        name: str,
        procedure: PipelineDraft | ProcedureSequence | ProcedureInput | ProcedureSpec,
        carry_lines: bool = True,
        bindings: Mapping[str, str] | None = None,
        line_overrides: Mapping[str, Mapping[str, Any]] | None = None,
        renew_mandate: bool = False,
        mandate_expires: str | timedelta | datetime | None = None,
        mandate_expires_at: str | datetime | None = None,
        rationale: str | None = None,
    ) -> None:
        self._cx = cx
        self.name = name.removeprefix("Procedure:")
        replacement_name = _procedure_target_name(procedure)
        if replacement_name != self.name:
            raise PipelineError(
                f"automation succession handle {self.name!r} does not match replacement "
                f"Procedure {replacement_name!r}; pass a replacement for {self.name!r}"
            )
        if mandate_expires is not None and mandate_expires_at is not None:
            raise PipelineError("Pass either mandate_expires= or mandate_expires_at=, not both.")
        parsed_mandate_expires_at = (
            None
            if mandate_expires_at is None
            else _parse_iso_datetime(mandate_expires_at, label="mandate_expires_at=")
        )
        self._procedure = procedure
        self.carry_lines = carry_lines
        self.renew_mandate = renew_mandate
        self._mandate_expires: str | timedelta | datetime | None = (
            mandate_expires if mandate_expires is not None else parsed_mandate_expires_at
        )
        self._bindings = None if bindings is None else dict(bindings)
        self._line_overrides = (
            {} if line_overrides is None else {str(k): dict(v) for k, v in line_overrides.items()}
        )
        self.rationale = rationale or f"Succeed automation {self.name}."
        self._coordinate: AcceptedCoordinate = (
            procedure.coordinate if isinstance(procedure, PipelineDraft) else _head_coordinate(cx)
        )
        self._cached_closure: _SuccessionClosure | None = None
        self._last_preview: AutomationSuccessionPreview | None = None

    @property
    def coordinate(self) -> AcceptedCoordinate:
        return self._coordinate

    def _compute_closure(self) -> _SuccessionClosure:
        if self._cached_closure is not None:
            return self._cached_closure

        reader = self._cx.at(self._coordinate)
        now = datetime.fromisoformat(self._cx._evaluation_time())
        old_proc_digest: str | None = None
        old_slot_caps: dict[str, str] = {}
        child_cache: dict[str, Any] = {}
        readiness: Any = None
        try:
            readiness = self._cx._client.procedure_readiness(
                self._cx._instance_id, self.name, at=self._coordinate
            )
        except Exception as exc:
            status_code = getattr(exc, "status_code", None)
            code = str(getattr(exc, "code", "") or "")
            if status_code == 404 or "not_found" in code or "absent" in code:
                readiness = None
            else:
                raise PipelineError(
                    f"could not inspect existing Procedure {self.name!r} at "
                    f"{self._coordinate.git_oid[:12]}: {exc}"
                ) from exc
        if readiness is not None:
            old_proc_digest = readiness.artifact_digest
            old_slot_caps = _resolve_definition_slot_caps(
                self._cx,
                self._coordinate,
                readiness.artifact.definition,
                cache=child_cache,
            )

        new_slot_caps = _extract_new_slot_caps(
            self._cx, self._coordinate, self._procedure, cache=child_cache
        )

        # Indexed query (default live predicate matches partial index lines_by_procedure).
        line_rows = _query_rows(
            reader,
            "Line",
            where={"procedure": f"Procedure:{self.name}"},
            select=("name", "authority", "enabled"),
        )
        affected_lines: list[AffectedLineSummary] = []
        line_specs: dict[str, LineSpec] = {}
        affected_mandates: list[AffectedMandateSummary] = []
        mandate_specs: dict[str, ProcedureMandate] = {}
        affected_triggers: list[AffectedTriggerSummary] = []

        for row in sorted(line_rows, key=lambda r: str(r.get("name", ""))):
            line_name = str(row["name"]).removeprefix("Line:")
            line_proof = _fetch_proof(reader, f"Line:{line_name}")
            env = line_proof.get("envelope") if isinstance(line_proof, Mapping) else None
            if not isinstance(env, Mapping):
                continue
            spec = LineSpec.model_validate(env)
            line_digest = str(
                (line_proof or {}).get("artifact_digest") or line_spec_digest(spec).tagged
            )
            line_specs[line_name] = spec
            enabled = bool(row.get("enabled", False))

            # Indexed query: (target_kind, target) + default live predicate matches
            # triggers_by_target(target_kind, target, identity) WHERE lifecycle='live'.
            trig_rows = _query_rows(
                reader,
                "Trigger",
                where={"target_kind": "line", "target": f"Line:{line_name}"},
                select=("name", "schedule"),
            )
            trig_names: list[str] = []
            for t_row in sorted(trig_rows, key=lambda r: str(r.get("name", ""))):
                t_name = str(t_row["name"]).removeprefix("Trigger:")
                trig_names.append(t_name)
                affected_triggers.append(
                    AffectedTriggerSummary(
                        name=t_name,
                        line=line_name,
                        schedule=str(t_row.get("schedule", "")),
                        enablement_reset=bool(enabled and self.carry_lines),
                    )
                )

            affected_lines.append(
                AffectedLineSummary(
                    name=line_name,
                    old_digest=line_digest,
                    action="carried" if self.carry_lines else "not_carried",
                    authority=spec.max_authority,
                    enabled=enabled,
                    triggers=tuple(trig_names),
                )
            )

            # Indexed query: ONLY Mandates pinning this Line.
            mandate_rows = _query_rows(
                reader,
                "ProcedureMandate",
                where={"line": f"Line:{line_name}"},
                select=("name", "grant", "state"),
            )
            for m_row in sorted(mandate_rows, key=lambda r: str(r.get("name", ""))):
                m_name = str(m_row["name"]).removeprefix("ProcedureMandate:")
                m_proof = _fetch_proof(reader, f"ProcedureMandate:{m_name}")
                m_env = m_proof.get("envelope") if isinstance(m_proof, Mapping) else None
                if not isinstance(m_env, Mapping):
                    continue
                mandate = ProcedureMandate.model_validate(m_env)
                if mandate.lifecycle.state != "live":
                    continue
                m_digest = str(
                    (m_proof or {}).get("artifact_digest")
                    or procedure_mandate_digest(mandate).tagged
                )
                mandate_specs[m_name] = mandate
                m_state = _mandate_state_at(mandate, now)
                if not self.carry_lines:
                    disposition: Literal[
                        "demoted_to_propose",
                        "retained_propose",
                        "renewed_settle",
                        "not_carried",
                    ] = "not_carried"
                    new_grants = mandate.grants
                    reason = "line_not_carried"
                elif mandate.grants == "settle" and self.renew_mandate:
                    disposition = "renewed_settle"
                    new_grants = "settle"
                    reason = "renewed_in_succession"
                elif mandate.grants == "settle":
                    disposition = "demoted_to_propose"
                    new_grants = "propose"
                    reason = "procedure_changed"
                else:
                    disposition = "retained_propose"
                    new_grants = "propose"
                    reason = "retained_propose"
                affected_mandates.append(
                    AffectedMandateSummary(
                        name=m_name,
                        line=line_name,
                        old_digest=m_digest,
                        old_grants=mandate.grants,
                        new_grants=new_grants,
                        disposition=disposition,
                        reason=reason,
                        valid_from=mandate.valid_from,
                        expires_at=mandate.expires_at,
                        state=m_state,
                    )
                )

        closure = _SuccessionClosure(
            coordinate=self._coordinate,
            old_procedure_digest=old_proc_digest,
            old_slot_caps=old_slot_caps,
            new_slot_caps=new_slot_caps,
            affected_lines=tuple(affected_lines),
            line_specs=line_specs,
            affected_mandates=tuple(affected_mandates),
            mandate_specs=mandate_specs,
            affected_triggers=tuple(affected_triggers),
        )
        self._cached_closure = closure
        return closure

    def change_set(self, *, rationale: str | None = None) -> ChangeSetDraft:
        """Build one atomic succession ``ChangeSetDraft`` covering Procedure, Lines, Mandates."""

        closure = self._compute_closure()
        if isinstance(self._procedure, PipelineDraft):
            draft = self._procedure.change_set(rationale=rationale or self.rationale)
        else:
            draft = self._cx.at(self._coordinate).change_set(rationale=rationale or self.rationale)
            if isinstance(self._procedure, ProcedureSpec):
                draft.procedure(definition=ProcedureInput(kind="procedure", spec=self._procedure))
            else:
                draft.procedure(definition=self._procedure)

        if self.carry_lines:
            for line_summary in closure.affected_lines:
                line_name = line_summary.name
                spec = closure.line_specs[line_name]
                overrides = self._line_overrides.get(line_name, {})
                line_override_bindings = overrides.get("bindings")
                merged_override: dict[str, str] = {}
                if self._bindings:
                    merged_override.update(self._bindings)
                if isinstance(line_override_bindings, Mapping):
                    merged_override.update(
                        {str(k): str(v) for k, v in line_override_bindings.items()}
                    )
                carried_bindings = _line_bindings_for_carry(
                    spec,
                    old_slot_caps=closure.old_slot_caps,
                    new_slot_caps=closure.new_slot_caps,
                    override_bindings=merged_override or None,
                )
                carried_secrets = _line_secrets_for_carry(
                    spec,
                    old_slot_caps=closure.old_slot_caps,
                    new_slot_caps=closure.new_slot_caps,
                )
                carried_acq = _line_acquisition_for_carry(spec)
                carried_budgets = _line_budgets_for_carry(spec)
                draft.line(
                    name=line_name,
                    procedure=self.name,
                    bindings=carried_bindings or None,
                    secrets=carried_secrets or None,
                    findings=overrides.get("findings", spec.findings),
                    acquisition=overrides.get("acquisition", carried_acq or None),
                    max_authority=overrides.get("max_authority", spec.max_authority),
                    trigger_input=overrides.get("trigger_input", spec.trigger_input),
                    parameters=overrides.get("parameters", spec.parameters),
                    budgets=overrides.get("budgets", carried_budgets or None),
                    occurrence_epoch=int(overrides.get("occurrence_epoch", spec.occurrence_epoch)),
                )

            for m_summary in closure.affected_mandates:
                mandate = closure.mandate_specs[m_summary.name]
                if self.renew_mandate and mandate.grants == "settle" and mandate.scope:
                    draft.procedure_mandate(
                        self._renewed_settle_mandate_input(m_summary.name, m_summary.line, mandate)
                    )
                else:
                    draft.procedure_mandate(
                        ProcedureMandateInput(
                            kind="procedure_mandate",
                            name=m_summary.name,
                            line_name=m_summary.line,
                            grants="propose",
                            namespace=_propose_namespace_for_demoted(mandate),
                            valid_from=mandate.valid_from,
                            expires_at=mandate.expires_at,
                            suspended=mandate.suspended,
                        )
                    )

        return draft

    def _renewed_settle_mandate_input(
        self,
        mandate_name: str,
        line_name: str,
        mandate: ProcedureMandate,
        *,
        scope_override: Sequence[MandateScopeAuthoring] | None = None,
        valid_from_override: datetime | None = None,
    ) -> ProcedureMandateInput:
        """Build a scope-preserving settle Mandate successor pinned to the carried Line."""
        expires_str, expires_dt = _format_expires(self._mandate_expires)
        if (expires_str is None or not expires_str.strip()) and expires_dt is None:
            raise PipelineError(
                f"Renewing settle Mandate {mandate_name!r} requires an explicit expires= "
                "(or expires_at= / mandate_expires=) validity window; no default duration or "
                "previous-span copy is applied. Pass expires= / expires_at= (or "
                "mandate_expires=), or set renew_mandate=False to demote it to propose."
            )
        if scope_override is not None:
            scope_items = tuple(scope_override)
        else:
            scope_items = _mandate_scope_to_authoring(mandate.scope)
            if isinstance(self._procedure, PipelineDraft):
                _validate_preserved_scope_covers_pipeline(
                    self._procedure, scope_items, mandate_name=mandate_name
                )
        subject_creation = list(mandate.subject_creation)
        if valid_from_override is not None:
            valid_from: datetime | None = valid_from_override
        else:
            now = self._cx._clock()  # noqa: SLF001
            valid_from = (
                mandate.valid_from + timedelta(microseconds=1)
                if now <= mandate.valid_from
                else None
            )
        return ProcedureMandateInput(
            kind="procedure_mandate",
            name=mandate_name,
            line_name=line_name,
            grants="settle",
            namespace=mandate.namespace or ("claims",),
            valid_from=valid_from,
            expires=expires_str,
            expires_at=expires_dt,
            scope=scope_items,
            subject_scope=mandate.subject_scope,
            subjects=mandate.subjects,
            condition=_mandate_condition_to_authoring(mandate.condition),
            subject_creation=tuple(sorted(set(subject_creation))),
            suspended=mandate.suspended,
        )

    def _assert_coordinate_current(self) -> None:
        expected = (
            self._last_preview.coordinate
            if self._last_preview is not None and self._last_preview.coordinate is not None
            else self._coordinate
        )
        current = _head_coordinate(self._cx)
        if current.git_oid != expected.git_oid:
            raise PipelineStalePreviewError(
                self.name,
                previewed=expected,
                current=current,
            )

    def preview(self) -> AutomationSuccessionPreview:
        """Compute full dependent closure + unified preflight in one pass without submitting."""

        self._assert_coordinate_current()
        closure = self._compute_closure()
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
        result = AutomationSuccessionPreview(
            procedure_name=self.name,
            old_procedure_digest=closure.old_procedure_digest,
            carry_lines=self.carry_lines,
            affected_lines=closure.affected_lines,
            affected_mandates=closure.affected_mandates,
            affected_triggers=closure.affected_triggers,
            draft_preview=draft_preview,
            coordinate=self._coordinate,
        )
        self._last_preview = result
        return result

    def prepare(self) -> Intent:
        """Compile and preflight the atomic succession changeset, refusing a stale coordinate."""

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
        """Submit the atomic succession changeset, refusing a stale coordinate."""

        intent = self.prepare()
        if intent.refused:
            return intent
        return intent.submit(accept=accept)


class Automation:
    """Handle on one automation Procedure by name for governed succession."""

    def __init__(self, cx: Cruxible, name: str) -> None:
        self._cx = cx
        self.name = name.removeprefix("Procedure:")

    @property
    def ref(self) -> str:
        return f"Procedure:{self.name}"

    def succeed(
        self,
        *,
        procedure: PipelineDraft | ProcedureSequence | ProcedureInput | ProcedureSpec,
        carry_lines: bool = True,
        bindings: Mapping[str, str] | None = None,
        line_overrides: Mapping[str, Mapping[str, Any]] | None = None,
        renew_mandate: bool = False,
        mandate_expires: str | timedelta | datetime | None = None,
        mandate_expires_at: str | datetime | None = None,
        rationale: str | None = None,
    ) -> AutomationSuccessionDraft:
        """Build an atomic succession draft carrying affected Lines and Mandates cleanly."""

        return AutomationSuccessionDraft(
            self._cx,
            name=self.name,
            procedure=procedure,
            carry_lines=carry_lines,
            bindings=bindings,
            line_overrides=line_overrides,
            renew_mandate=renew_mandate,
            mandate_expires=mandate_expires,
            mandate_expires_at=mandate_expires_at,
            rationale=rationale,
        )

    def __repr__(self) -> str:
        return f"Automation({self.name!r})"


class MandateRenewalDraft:
    """Scope-preserving Mandate renewal builder with full preview and governance approval."""

    def __init__(
        self,
        cx: Cruxible,
        *,
        line_name: str,
        mandate_name: str,
        preserve_scope: bool = True,
        expires: str | timedelta | datetime | None = None,
        expires_at: str | datetime | None = None,
        valid_from: str | datetime | None = None,
        grants: Literal["propose", "settle"] | None = None,
        scope: Sequence[MandateScopeAuthoring | Mapping[str, Any]] | None = None,
        subject_creation: Sequence[str] | None = None,
        subjects: Literal["expected"] | None = None,
        suspended: bool | None = None,
        rationale: str | None = None,
    ) -> None:
        if expires is not None and expires_at is not None:
            raise PipelineError("Mandate renewal takes either expires= or expires_at=, not both.")
        parsed_expires_at = (
            None if expires_at is None else _parse_iso_datetime(expires_at, label="expires_at=")
        )
        parsed_valid_from = (
            None if valid_from is None else _parse_iso_datetime(valid_from, label="valid_from=")
        )
        raw_expires: str | timedelta | datetime | None = (
            expires if expires is not None else parsed_expires_at
        )
        if raw_expires is None or (isinstance(raw_expires, str) and not raw_expires.strip()):
            raise PipelineError(
                "Mandate renewal requires an explicit expires= (duration such as 'P30D' or "
                "timedelta) or expires_at= (ISO-8601 timestamp or UTC datetime); no default "
                "validity window or previous-span copy is applied."
            )
        # Validate expires shape eagerly so invalid types/non-positive timedeltas fail immediately.
        _format_expires(raw_expires)
        self._cx = cx
        self.line_name = line_name.removeprefix("Line:")
        self.mandate_name = mandate_name.removeprefix("ProcedureMandate:").removeprefix("Mandate:")
        self.preserve_scope = preserve_scope
        self._expires_raw = raw_expires
        self._valid_from = parsed_valid_from
        if scope is not None and (not scope or grants != "settle"):
            raise PipelineError(
                "An explicit renewal scope requires grants='settle' and at least one ClaimType."
            )
        self._scope_override = (
            tuple(MandateScopeAuthoring.model_validate(item) for item in scope)
            if scope is not None
            else None
        )
        self._grants_override = grants
        self._subject_creation_override = (
            None if subject_creation is None else tuple(sorted(set(subject_creation)))
        )
        self._subjects_override = subjects
        self._suspended_override = suspended
        self.rationale = (
            rationale or f"Renew mandate {self.mandate_name} for line {self.line_name}."
        )
        self._coordinate = cx.coordinate if cx._pinned else _head_coordinate(cx)
        self._last_preview: MandateRenewalPreview | None = None
        self._cached_plan: dict[str, Any] | None = None

    @property
    def coordinate(self) -> AcceptedCoordinate:
        return self._coordinate

    def _find_demoted_settle_predecessor(
        self,
        reader: Cruxible,
        current: ProcedureMandate,
    ) -> tuple[ProcedureMandate, str] | None:
        """Walk bounded revision history verifying an actual Line-move settle->propose demotion.

        An inferred renewal requires an uninterrupted chain of Line moves. An
        explicit settle request may also cross propose renewals on the same Line.
        The original demotion must always have occurred on a Line move.
        """

        try:
            hist_res = reader._client.get(
                reader._instance_id,
                request=GetRequest(
                    ref=f"ProcedureMandate:{self.mandate_name}",
                    detail="history",
                    at=self._coordinate,
                    surface="sdk",
                    limit=9,
                ),
            )
        except Exception:
            return None
        history = hist_res.history
        if not isinstance(history, GetHistory) or len(history.revisions) < 2:
            return None
        later = current
        # Bounded walk over this Mandate's own recent revisions (at most 8).
        for rev in history.revisions[1:9]:
            try:
                rev_res = reader._get(
                    f"ProcedureMandate:{self.mandate_name}",
                    "proof",
                    None,
                    None,
                    at_text=rev.git_oid,
                )
                rev_proof = rev_res.proof if isinstance(rev_res.proof, Mapping) else None
            except Exception:
                return None
            env = rev_proof.get("envelope") if isinstance(rev_proof, Mapping) else None
            if not isinstance(env, Mapping):
                return None
            try:
                prev = ProcedureMandate.model_validate(env)
            except Exception:
                return None
            if prev.line.target != current.line.target:
                return None
            if prev.line.artifact_digest == later.line.artifact_digest:
                # An explicit settle request may cross a duration-only propose renewal
                # to reach the actual Line move. Never infer settle across a same-Line edit.
                if self._grants_override != "settle" or prev.grants != "propose":
                    return None
            if prev.grants == "settle" and prev.scope:
                prev_digest = str(
                    (rev_proof or {}).get("artifact_digest")
                    or procedure_mandate_digest(prev).tagged
                )
                return prev, prev_digest
            if prev.grants != "propose":
                return None
            later = prev
        return None

    def _plan(self) -> dict[str, Any]:
        if self._cached_plan is not None:
            return self._cached_plan

        reader = self._cx.at(self._coordinate)
        line_proof = _fetch_proof(reader, f"Line:{self.line_name}")
        line_env = line_proof.get("envelope") if isinstance(line_proof, Mapping) else None
        if not isinstance(line_env, Mapping):
            raise PipelineError(
                f"Line {self.line_name!r} is not accepted at coordinate "
                f"{self._coordinate.git_oid[:12]}"
            )
        line_spec = LineSpec.model_validate(line_env)
        line_digest = str(
            (line_proof or {}).get("artifact_digest") or line_spec_digest(line_spec).tagged
        )

        m_proof = _fetch_proof(reader, f"ProcedureMandate:{self.mandate_name}")
        m_env = m_proof.get("envelope") if isinstance(m_proof, Mapping) else None
        if not isinstance(m_env, Mapping):
            raise PipelineError(
                f"ProcedureMandate {self.mandate_name!r} is not accepted at coordinate "
                f"{self._coordinate.git_oid[:12]}"
            )
        current = ProcedureMandate.model_validate(m_env)
        current_digest = str(
            (m_proof or {}).get("artifact_digest") or procedure_mandate_digest(current).tagged
        )
        if current.line.target.name != self.line_name:
            raise PipelineError(
                f"ProcedureMandate {self.mandate_name!r} belongs to Line "
                f"{current.line.target.name!r}, not {self.line_name!r}"
            )

        # Recover settled scope if current Mandate was demoted settle -> propose on this Line.
        scope_source = current
        restored_from_demotion = False
        demotions: list[MandateDemotionInfo] = []
        if (
            self.preserve_scope
            and self._grants_override != "propose"
            and current.grants == "propose"
        ):
            found = self._find_demoted_settle_predecessor(reader, current)
            if found is not None:
                prev_settle, prev_digest = found
                scope_source = prev_settle
                restored_from_demotion = True
                demotions.append(
                    MandateDemotionInfo(
                        mandate_name=self.mandate_name,
                        from_grants="settle",
                        to_grants="propose",
                        previous_digest=prev_digest,
                        previous_line_digest=prev_settle.line.artifact_digest,
                        restored=True,
                    )
                )

        target_grants: Literal["propose", "settle"] = (
            self._grants_override
            if self._grants_override is not None
            else (scope_source.grants if self.preserve_scope else current.grants)
        )
        expires_str, expires_dt = _format_expires(self._expires_raw)
        if (expires_str is None or not expires_str.strip()) and expires_dt is None:
            raise PipelineError(
                "Mandate renewal requires an explicit expires= (duration such as 'P30D' or "
                "timedelta) or expires_at= (UTC datetime); no default validity window or "
                "previous-span copy is applied."
            )

        prev_duration = (current.expires_at - current.valid_from).total_seconds()
        if expires_dt is not None and self._valid_from is not None:
            new_duration: float | None = (expires_dt - self._valid_from).total_seconds()
        elif expires_dt is not None:
            now = datetime.fromisoformat(self._cx._evaluation_time())
            new_duration = (expires_dt - now).total_seconds()
        elif isinstance(self._expires_raw, timedelta):
            new_duration = self._expires_raw.total_seconds()
        else:
            new_duration = None
        duration_changed = (
            True
            if expires_str is not None and new_duration is None
            else (new_duration is not None and abs(new_duration - prev_duration) >= 1.0)
        )

        # Build ProcedureMandateInput (valid_from defaults to None so daemon uses canonical
        # intent timestamp without manual microsecond JSON patching).
        if target_grants == "settle":
            scope_items = self._scope_override or _mandate_scope_to_authoring(scope_source.scope)
            if not scope_items:
                raise PipelineError(
                    f"Mandate {self.mandate_name!r} has no settle scope to preserve; "
                    "pass scope= with explicit ClaimType changes for the new settle grant"
                )
            subject_creation = (
                self._subject_creation_override
                if self._subject_creation_override is not None
                else scope_source.subject_creation
            )
            subjects = (
                self._subjects_override
                if self._subjects_override is not None
                else scope_source.subjects
            )
            mandate_input = ProcedureMandateInput(
                kind="procedure_mandate",
                name=self.mandate_name,
                line_name=self.line_name,
                grants="settle",
                namespace=tuple(
                    ns
                    for ns in scope_source.namespace
                    if ns == SETTLE_NAMESPACE_ROOT or ns.startswith(SETTLE_NAMESPACE_ROOT + "/")
                )
                or (SETTLE_NAMESPACE_ROOT,),
                valid_from=self._valid_from,
                expires=expires_str,
                expires_at=expires_dt,
                scope=scope_items,
                subject_scope=scope_source.subject_scope,
                subjects=subjects,
                condition=_mandate_condition_to_authoring(scope_source.condition),
                subject_creation=subject_creation,
                suspended=(
                    self._suspended_override
                    if self._suspended_override is not None
                    else current.suspended
                ),
            )
            scope_predicates = tuple(item.claim_type for item in scope_items)
        else:
            subject_creation = ()
            mandate_input = ProcedureMandateInput(
                kind="procedure_mandate",
                name=self.mandate_name,
                line_name=self.line_name,
                grants="propose",
                namespace=current.namespace or ("claims",),
                valid_from=self._valid_from,
                expires=expires_str,
                expires_at=expires_dt,
                suspended=(
                    self._suspended_override
                    if self._suspended_override is not None
                    else current.suspended
                ),
            )
            scope_predicates = ()

        trig_rows = _query_rows(
            reader,
            "Trigger",
            where={"target_kind": "line", "target": f"Line:{self.line_name}"},
            select=("name",),
        )
        affected_triggers = tuple(
            sorted(str(row["name"]).removeprefix("Trigger:") for row in trig_rows)
        )

        self._cached_plan = {
            "line_digest": line_digest,
            "previous_line_digest": current.line.artifact_digest,
            "previous_mandate_digest": current_digest,
            "previous_grants": current.grants,
            "proposed_grants": target_grants,
            "restored_from_demotion": restored_from_demotion,
            "demotions": tuple(demotions),
            "previous_valid_from": current.valid_from,
            "previous_expires_at": current.expires_at,
            "previous_duration_seconds": prev_duration,
            "proposed_valid_from": self._valid_from,
            "proposed_expires_at": expires_dt,
            "proposed_expires": expires_str,
            "duration_changed": duration_changed,
            "scope_predicates": scope_predicates,
            "subject_creation": subject_creation,
            "affected_triggers": affected_triggers,
            "mandate_input": mandate_input,
        }
        return self._cached_plan

    def change_set(self, *, rationale: str | None = None) -> ChangeSetDraft:
        """Build the ``ChangeSetDraft`` carrying the renewed ``ProcedureMandate``."""

        plan = self._plan()
        draft = self._cx.at(self._coordinate).change_set(rationale=rationale or self.rationale)
        draft.procedure_mandate(plan["mandate_input"])
        return draft

    def _assert_coordinate_current(self) -> None:
        expected = (
            self._last_preview.coordinate
            if self._last_preview is not None and self._last_preview.coordinate is not None
            else self._coordinate
        )
        current = _head_coordinate(self._cx)
        if current.git_oid != expected.git_oid:
            raise PipelineStalePreviewError(
                self.mandate_name,
                previewed=expected,
                current=current,
            )

    def preview(self) -> MandateRenewalPreview:
        """Preview the Mandate renewal candidate (duration, Line digest, demotions, Triggers)."""

        self._assert_coordinate_current()
        plan = self._plan()
        draft_preview = self.change_set().preview()
        if (
            draft_preview.coordinate is not None
            and draft_preview.coordinate.git_oid != self._coordinate.git_oid
        ):
            raise PipelineStalePreviewError(
                self.mandate_name,
                previewed=self._coordinate,
                current=draft_preview.coordinate,
            )
        result = MandateRenewalPreview(
            mandate_name=self.mandate_name,
            line_name=self.line_name,
            line_digest=plan["line_digest"],
            previous_line_digest=plan["previous_line_digest"],
            previous_mandate_digest=plan["previous_mandate_digest"],
            previous_grants=plan["previous_grants"],
            proposed_grants=plan["proposed_grants"],
            restored_from_demotion=plan["restored_from_demotion"],
            demotions=plan["demotions"],
            previous_valid_from=plan["previous_valid_from"],
            previous_expires_at=plan["previous_expires_at"],
            previous_duration_seconds=plan["previous_duration_seconds"],
            proposed_valid_from=plan["proposed_valid_from"],
            proposed_expires_at=plan["proposed_expires_at"],
            proposed_expires=plan["proposed_expires"],
            duration_changed=plan["duration_changed"],
            scope_predicates=plan["scope_predicates"],
            subject_creation=plan["subject_creation"],
            affected_triggers=plan["affected_triggers"],
            draft_preview=draft_preview,
            coordinate=self._coordinate,
        )
        self._last_preview = result
        return result

    def prepare(self) -> Intent:
        """Compile and preflight the Mandate renewal candidate, refusing a stale coordinate."""

        self._assert_coordinate_current()
        intent = self.change_set().prepare()
        coord = (
            None if intent._preflight is None else intent._preflight.certificate.accepted_coordinate
        )
        if coord is not None and coord.git_oid != self._coordinate.git_oid:
            raise PipelineStalePreviewError(
                self.mandate_name,
                previewed=self._coordinate,
                current=coord,
            )
        return intent

    def submit(
        self,
        *,
        accept: WriteAccept = "never",
        raise_on_refusal: bool = True,
    ) -> Intent:
        """Submit the Mandate renewal candidate (defaults to ``accept='never'`` for review).

        Fails closed by default (raises ``AuthoringRefusalError`` when preflight
        refuses); pass ``raise_on_refusal=False`` to return the refused ``Intent``.
        """

        from cruxible_client.authoring.sdk_types import AuthoringRefusalError

        intent = self.prepare()
        if intent.refused:
            if raise_on_refusal:
                raise AuthoringRefusalError(intent)
            return intent
        submitted = intent.submit(accept=accept)
        if raise_on_refusal and submitted.refused:
            raise AuthoringRefusalError(submitted)
        return submitted


__all__ = [
    "AffectedLineSummary",
    "AffectedMandateSummary",
    "AffectedTriggerSummary",
    "Automation",
    "AutomationSuccessionDraft",
    "AutomationSuccessionPreview",
    "MandateDemotionInfo",
    "MandateRenewalDraft",
    "MandateRenewalPreview",
]
