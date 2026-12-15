"""Internal automation succession closure and governance-enforced Mandate renewal helpers.

Used by ``tx.stage(pipe, ...)`` (via ``compile_pipeline_definitions``) and
``tx.renew_mandate(...)`` to compute the dependent closure of an accepted
Procedure (affected live Lines, live Mandates, and affected Triggers) and build
scope-preserving Mandate renewals over ``POST /write``.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal

from cruxible_client.authoring.pipeline import (
    Pipeline,
    PipelineError,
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
    from cruxible_client.authoring.sdk import Cruxible
    from cruxible_client.contracts.write import WriteDefinitionInput


def _head_coordinate(cx: Cruxible) -> AcceptedCoordinate:
    head = cx._client.head(cx._instance_id)
    if head.coordinate is None:
        raise PipelineError("instance has no accepted coordinate")
    return AcceptedCoordinate.model_validate(head.coordinate.model_dump(mode="json"))


def _is_not_found_error(exc: Exception) -> bool:
    status_code = getattr(exc, "http_status", None) or getattr(exc, "status_code", None)
    code = str(getattr(exc, "error_code", "") or getattr(exc, "code", "") or "")
    return status_code == 404 or "not_found" in code or "absent" in code


def _fetch_proof(
    reader: Cruxible,
    ref: str,
    *,
    allow_missing: bool = False,
) -> Mapping[str, Any] | None:
    try:
        res = reader._get(ref, "proof", None, None)
    except Exception as exc:
        if allow_missing and _is_not_found_error(exc):
            return None
        raise PipelineError(f"could not inspect {ref!r}: {exc}") from exc
    if not isinstance(res.proof, Mapping):
        if allow_missing:
            return None
        raise PipelineError(f"could not inspect {ref!r}: proof payload missing")
    return res.proof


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
    procedure: Pipeline | ProcedureSequence | ProcedureInput | ProcedureSpec,
    *,
    cache: dict[str, Any] | None = None,
    pending_definitions: Sequence[WriteDefinitionInput] = (),
    procedure_spec: ProcedureSpec | None = None,
) -> dict[str, str]:
    from cruxible_client.contracts.procedures.authored import InvokeStep

    if procedure_spec is not None:
        spec = procedure_spec
    elif isinstance(procedure, Pipeline):
        spec = procedure._synthesize(
            pending_definitions=pending_definitions
        ).procedure_sequence.spec()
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


def _replacement_procedure_name(
    procedure: Pipeline | ProcedureSequence | ProcedureInput | ProcedureSpec,
) -> str | None:
    if isinstance(procedure, ProcedureInput):
        return procedure.spec.procedure
    if isinstance(procedure, ProcedureSpec):
        return procedure.procedure
    if isinstance(procedure, ProcedureSequence):
        return procedure.procedure
    return getattr(procedure, "name", None)


def _compute_succession_closure(
    cx: Cruxible,
    *,
    name: str,
    procedure: Pipeline | ProcedureSequence | ProcedureInput | ProcedureSpec,
    coordinate: AcceptedCoordinate,
    carry_lines: bool = True,
    renew_mandate: bool = False,
    pending_definitions: Sequence[WriteDefinitionInput] = (),
    procedure_spec: ProcedureSpec | None = None,
) -> _SuccessionClosure:
    """Compute the Line/Mandate/Trigger closure affected by succeeding ``name``."""

    replacement_name = _replacement_procedure_name(procedure)
    if replacement_name is not None and replacement_name != name:
        raise PipelineError(
            f"target Procedure {name!r} does not match replacement Procedure {replacement_name!r}"
        )

    reader = cx.at(coordinate)
    now = datetime.fromisoformat(cx._evaluation_time())
    old_proc_digest: str | None = None
    old_slot_caps: dict[str, str] = {}
    child_cache: dict[str, Any] = {}
    readiness: Any = None
    try:
        readiness = cx._client.procedure_readiness(cx._instance_id, name, at=coordinate)
    except Exception as exc:
        status_code = getattr(exc, "http_status", None) or getattr(exc, "status_code", None)
        code = str(getattr(exc, "error_code", "") or getattr(exc, "code", "") or "")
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

    new_slot_caps = _extract_new_slot_caps(
        cx,
        coordinate,
        procedure,
        cache=child_cache,
        pending_definitions=pending_definitions,
        procedure_spec=procedure_spec,
    )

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
        line_proof = _fetch_proof(reader, f"Line:{line_name}", allow_missing=False)
        env = line_proof.get("envelope") if isinstance(line_proof, Mapping) else None
        if not isinstance(env, Mapping):
            raise PipelineError(
                f"could not inspect discovered Line {line_name!r} at "
                f"{coordinate.git_oid[:12]}: proof envelope missing"
            )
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
            m_proof = _fetch_proof(reader, f"ProcedureMandate:{m_name}", allow_missing=False)
            m_env = m_proof.get("envelope") if isinstance(m_proof, Mapping) else None
            if not isinstance(m_env, Mapping):
                raise PipelineError(
                    f"could not inspect discovered ProcedureMandate {m_name!r} at "
                    f"{coordinate.git_oid[:12]}: proof envelope missing"
                )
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
    procedure: Pipeline | ProcedureSequence | ProcedureInput | ProcedureSpec,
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
        if isinstance(procedure, Pipeline):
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
            rev_res = reader._client.get(
                reader._instance_id,
                request=GetRequest(
                    ref=f"ProcedureMandate:{mandate_name}",
                    detail="proof",
                    at=rev.git_oid,
                    surface="sdk",
                    full_coordinate=True,
                ),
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
    line_proof = _fetch_proof(reader, f"Line:{clean_line}", allow_missing=True)
    line_env = line_proof.get("envelope") if isinstance(line_proof, Mapping) else None
    if not isinstance(line_env, Mapping):
        raise PipelineError(
            f"Line {clean_line!r} is not accepted at coordinate {coordinate.git_oid[:12]}"
        )
    LineSpec.model_validate(line_env)

    m_proof = _fetch_proof(reader, f"ProcedureMandate:{clean_mandate}", allow_missing=True)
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


__all__: list[str] = []
