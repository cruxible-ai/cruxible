"""Read-only historical pinned replay and historical run-input extraction.

Two strictly read-only historical workflows share one historical bundle loader:
- ``service_replay_playbill_procedure_run``: re-executes the **pinned original**
  Provider code on the daemon against the run's historical inputs, evidence,
  accepted state coordinate, and evaluation instant, returning ``recorded``,
  ``replayed``, and ``matched``.
- ``service_playbill_procedure_run_replay_inputs``: returns the run's pinned
  historical inputs and recorded output so the SDK/CLI can evaluate a
  **candidate** pipeline locally via ``pipe.test(cx, from_run=run_id)``.

Both refuse C14-restricted evidence (HTTP 403) and erased/missing/corrupt
historical material (HTTP 409) without ever substituting current workspace files
or current accepted state, and neither writes to the ledger, journal, CAS, or
projections.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from pydantic import ValidationError

from cruxible_client.contracts.artifacts import ArtifactPin
from cruxible_client.contracts.canonical import (
    ArtifactDigest,
    CanonicalValue,
    Sha256Value,
    canonical_bytes,
    normalize_canonical,
    typed_digest,
)
from cruxible_client.contracts.captures import (
    CaptureContract,
    CaptureContractAny,
    CaptureContractV1,
    CaptureEnvelopeAny,
    NamedCaptureContract,
    ProviderResultToExternalCapture,
    parse_capture_envelope,
)
from cruxible_client.contracts.errors import CasError, ExecutionError, ReadRefusalError
from cruxible_client.contracts.procedure_replay import (
    ProcedureRunReplayFileCapture,
    ProcedureRunReplayInputs,
    ProcedureRunReplayInputValue,
    ProcedureRunReplayRefusal,
    ProcedureRunReplayResult,
)
from cruxible_client.contracts.procedures.extract import ExtractNode
from cruxible_client.contracts.procedures.layout_extract import LayoutExtractRefused
from cruxible_client.contracts.procedures.models import (
    CallNode,
    LayoutExtractNode,
    ProcedureDefinition,
    ReadNode,
)
from cruxible_client.contracts.provider_execution import (
    ProviderExternalOccurrencePlan,
    ProviderInvocationCompleted,
)
from cruxible_client.contracts.provider_operations import (
    OperationItemBudgetExceeded,
    OperationValueRefused,
    capture_list_fields,
    closure_lookup,
    validate_operation_value,
)
from cruxible_client.contracts.source_references import (
    CasSourceReference,
    ExternalSourceReference,
)
from cruxible_client.contracts.temporal import format_datetime
from cruxible_core.claims.enum_resolution import accepted_enum_resolver
from cruxible_core.errors import CoreError
from cruxible_core.exhaust.payloads import UnavailablePayload, read_payload
from cruxible_core.indexes.projection import AcceptedProjectionCoordinate
from cruxible_core.procedures.execution import (
    ACQUIRED_MEMBER_CHUNKS_BODY_V1,
    ACQUIRED_MEMBERS_BODY_V1,
    SOURCE_ACQUISITION_RECORD_V2,
    AcceptedStateRunInput,
    ProcedureAdmissionBoundPayload,
    ProcedureRunAdmission,
    StateTapMaterialV2,
    StateTapMaterialV3,
    _capture_input_fields,
    _effective_max_items,
    _resolve_template,
    parse_admission_payload,
    run_value_digest,
)
from cruxible_core.procedures.extract import (
    ExtractRefused,
    extract_capture_ref,
    extract_specs,
    merge_outcomes,
    run_extract,
)
from cruxible_core.procedures.input_planes import AcceptedStateRunInputV2
from cruxible_core.providers.cas_code import preview_cas_shim_scope
from cruxible_core.providers.provider_local_runtime import (
    ProviderLocalRuntimeRefused,
    ProviderSpawnDeadline,
)
from cruxible_core.providers.provider_outcomes import (
    RefusalDetailCheck,
    map_provider_envelope,
    map_provider_refusal,
    provider_canonical_value,
)
from cruxible_core.providers.provider_runtime_contract import (
    ProviderRuntimeBudgets,
    ProviderRuntimeRunContext,
    ProviderRuntimeWireError,
)
from cruxible_core.runtime.instance import PlaybillInstance
from cruxible_core.service.discovery.runs import (
    procedure_run_journal,
    procedure_run_stream,
    run_consumed_captures,
    run_values_withheld,
)
from cruxible_core.service.evidence.body_access import capture_access_resolver
from cruxible_core.service.procedures.procedure_runs import (
    ProviderRuntimeOperatorProtocol,
    accepted_contract_resolver,
    accepted_key_rules,
)
from cruxible_core.storage.cas import BodyAccessContext, ContentAddressedBodyStore
from cruxible_core.storage.preview_fence import previewing

_INTERNAL_ACCESS = BodyAccessContext(principal_id="cruxible-replay", can_read_body=True)
_LIST_FIELD_RE = re.compile(
    r"^(?P<field>[A-Za-z_][A-Za-z0-9_]*)(?:/(?P<slash_idx>\d+)|\[(?P<bracket_idx>\d+)\])$"
)
_DEFAULT_REPLAY_WALL_CLOCK_SECONDS = 30.0
_UNAVAILABLE_PROVIDER_MATERIAL_CODES: frozenset[str] = frozenset(
    {
        "acceptance_divergence",
        "artifact_hash_mismatch",
        "cache_integrity",
        "environment_divergence",
        "lock_bytes_mismatch",
        "no_compatible_artifact",
        "provider_build_not_allowed",
        "provider_runtime_not_in_materialization",
        "provider_unavailable",
        "unaccepted_provider",
        "undeclared_operation",
        "unsupported_backend",
        "unsupported_protocol",
    }
)


@dataclass(frozen=True)
class _VerifiedHistoricalCapture:
    capture_digest: str
    envelope: CaptureEnvelopeAny
    body: bytes


@dataclass(frozen=True)
class _HistoricalRunBundle:
    run_id: str
    bound_internal: AcceptedProjectionCoordinate
    admission: ProcedureRunAdmission
    bound_payload: ProcedureAdmissionBoundPayload
    definition: ProcedureDefinition
    occurrences_by_node: dict[str, ProviderExternalOccurrencePlan]
    capture_contracts_by_digest: dict[str, CaptureContractAny]
    capture_contracts_by_qualified: dict[str, CaptureContractAny]
    historical_captures: dict[str, _VerifiedHistoricalCapture]
    # node.as_ -> historical output dict (state taps & source/file acquisitions)
    input_node_outputs: dict[str, CanonicalValue]
    # node_id -> descriptive reason for input/acquisition nodes that failed without a manifest
    missing_input_nodes: dict[str, str]
    # Pure derive CallNodes in execution order
    derive_nodes: tuple[CallNode, ...]
    # derive node_id -> recorded derived capture JSON doc
    recorded_step_docs: dict[str, Any]
    recorded_refusal: ProcedureRunReplayRefusal | None
    # Normalized final recorded output + holds for comparison
    recorded_output: Any
    recorded_holds: list[dict[str, Any]]
    # Provider pins from admission.full_pins
    provider_pins: tuple[ArtifactPin, ...]


def _unavailable_material_error(run_id: str, detail: str) -> ReadRefusalError:
    return ReadRefusalError(
        "cruxible.replay.historical_material_unavailable",
        f"Cannot replay run {run_id!r}: {detail} Current workspace files and current state "
        "are never substituted for missing or erased historical material.",
        http_status=409,
        repair_line=(
            "Restore the erased or missing historical CAS artifact, or run against a "
            "run whose required historical captures remain intact."
        ),
        context={"run_id": run_id},
    )


def _restricted_evidence_error(run_id: str) -> ReadRefusalError:
    return ReadRefusalError(
        "cruxible.replay.evidence_restricted",
        f"Cannot replay run {run_id!r}: one or more required historical Captures are restricted "
        "for the current caller.",
        http_status=403,
        repair_line=(
            "Authenticate with a principal or credential permitted to read restricted evidence "
            "bodies before replaying this run."
        ),
        context={"run_id": run_id},
    )


def _run_not_found_error(run_id: str) -> ReadRefusalError:
    return ReadRefusalError(
        "cruxible.replay.run_not_found",
        f"Procedure run {run_id!r} was not found in the run journal.",
        http_status=404,
        repair_line="Check `cruxible orient` or recent run receipts for a valid RUN-... id.",
        context={"run_id": run_id},
    )


def _provider_runtime_failed_error(run_id: str, detail: str) -> ReadRefusalError:
    return ReadRefusalError(
        "cruxible.replay.provider_runtime_failed",
        f"Provider runtime failed while replaying run {run_id!r}: {detail}",
        http_status=502,
        repair_line=(
            "Inspect the daemon logs and pinned Provider runtime environment, then retry replay."
        ),
        context={"run_id": run_id},
    )


def _read_and_verify_cas_bytes(
    bodies: ContentAddressedBodyStore,
    digest: str,
    *,
    run_id: str,
    label: str,
) -> bytes:
    try:
        raw = bytes(bodies.read_readonly(digest, access=_INTERNAL_ACCESS))
    except (CasError, CoreError, OSError, ValueError) as exc:
        raise _unavailable_material_error(
            run_id, f"required historical {label} ({digest}) is erased or unavailable: {exc}."
        ) from exc
    actual = "sha256:" + hashlib.sha256(raw).hexdigest()
    if actual != digest:
        raise _unavailable_material_error(
            run_id,
            f"required historical {label} ({digest}) failed integrity check (computed {actual}).",
        )
    return raw


def _read_verified_capture(
    bodies: ContentAddressedBodyStore,
    capture_digest: str,
    *,
    run_id: str,
    label: str,
) -> _VerifiedHistoricalCapture:
    env_bytes = _read_and_verify_cas_bytes(
        bodies, capture_digest, run_id=run_id, label=f"{label} envelope"
    )
    try:
        envelope = parse_capture_envelope(env_bytes)
    except Exception as exc:
        raise _unavailable_material_error(
            run_id, f"historical {label} envelope ({capture_digest}) is unreadable: {exc}."
        ) from exc
    body_bytes = _read_and_verify_cas_bytes(
        bodies,
        envelope.commitment.digest,
        run_id=run_id,
        label=f"{label} body",
    )
    return _VerifiedHistoricalCapture(
        capture_digest=capture_digest,
        envelope=envelope,
        body=body_bytes,
    )


def _read_retained_state_value(
    bodies: ContentAddressedBodyStore,
    run_input: AcceptedStateRunInput,
    *,
    run_id: str,
) -> CanonicalValue:
    """Restore an admitted historical accepted-state read strictly from retained CAS material."""
    raw = _read_and_verify_cas_bytes(
        bodies,
        run_input.material_body_digest,
        run_id=run_id,
        label=f"state read {run_input.input_name!r}",
    )
    try:
        value: Any = normalize_canonical(json.loads(raw))
    except Exception as exc:
        raise _unavailable_material_error(
            run_id, f"historical state read {run_input.input_name!r} is corrupt JSON: {exc}."
        ) from exc
    if canonical_bytes(value) != raw:
        raise _unavailable_material_error(
            run_id, f"historical state read {run_input.input_name!r} is non-canonical."
        )
    if isinstance(run_input, AcceptedStateRunInputV2) and isinstance(value, dict):
        tag = value.get("tag")
        if tag == "playbill-state-tap-material-v3":
            try:
                mat_v3 = StateTapMaterialV3.model_validate(value)
                compressed = _read_and_verify_cas_bytes(
                    bodies,
                    mat_v3.result_body_digest,
                    run_id=run_id,
                    label=f"state read {run_input.input_name!r} body",
                )
                value = mat_v3.restore(
                    compressed,
                    coordinate=run_input.read_coordinate.model_dump(mode="json"),
                    budgets=run_input.effective_query_budgets.model_dump(mode="json"),
                )
            except ReadRefusalError:
                raise
            except Exception as exc:
                raise _unavailable_material_error(
                    run_id, f"historical state read {run_input.input_name!r} failed restore: {exc}."
                ) from exc
        elif tag == "playbill-state-tap-material-v2":
            try:
                mat_v2 = StateTapMaterialV2.model_validate(value)
                timeless_raw = _read_and_verify_cas_bytes(
                    bodies,
                    mat_v2.result_body_digest,
                    run_id=run_id,
                    label=f"state read {run_input.input_name!r} body",
                )
                timeless = normalize_canonical(json.loads(timeless_raw))
                value = mat_v2.restore(timeless)
            except ReadRefusalError:
                raise
            except Exception as exc:
                raise _unavailable_material_error(
                    run_id, f"historical state read {run_input.input_name!r} failed restore: {exc}."
                ) from exc
    if run_value_digest("state-result", value) != run_input.result_digest:
        raise _unavailable_material_error(
            run_id,
            f"historical state read {run_input.input_name!r} does not reproduce admitted digest.",
        )
    return normalize_canonical(value)


def _extract_source_acquisition_entries(
    bodies: ContentAddressedBodyStore,
    payload: Mapping[str, Any],
    *,
    run_id: str,
) -> tuple[list[tuple[str, str, str, tuple[str, ...]]], bool]:
    """Return ``(entries, is_empty_glob)`` with strict manifest and chunk verification.

    Each entry is ``(node_id, field, disposition, selected_capture_digests)``.
    Any missing or malformed acquisition manifest page/chunk or count mismatch
    refuses with HTTP 409 rather than silently manufacturing an empty list.
    """
    out: list[tuple[str, str, str, tuple[str, ...]]] = []
    node_id = str(payload.get("node_id") or "")
    if payload.get("tag") == SOURCE_ACQUISITION_RECORD_V2:
        members_digest = payload.get("members_digest")
        if not isinstance(members_digest, str) or not members_digest:
            raise _unavailable_material_error(
                run_id,
                f"historical source acquisition for node {node_id!r} lacks a members_digest.",
            )
        chunk_digests: list[str] = []
        seen_pages: set[str] = set()
        page_digest: str | None = members_digest
        while page_digest is not None:
            if page_digest in seen_pages:
                raise _unavailable_material_error(
                    run_id,
                    f"historical source acquisition page chain loops at {page_digest}.",
                )
            seen_pages.add(page_digest)
            page_raw = _read_and_verify_cas_bytes(
                bodies,
                page_digest,
                run_id=run_id,
                label=f"source acquisition page ({node_id})",
            )
            try:
                page = json.loads(page_raw)
            except Exception as exc:
                raise _unavailable_material_error(
                    run_id,
                    f"historical source acquisition page ({page_digest}) is invalid JSON: {exc}.",
                ) from exc
            chunks = page.get("chunks") if isinstance(page, Mapping) else None
            if (
                not isinstance(page, Mapping)
                or page.get("tag") != ACQUIRED_MEMBER_CHUNKS_BODY_V1
                or not isinstance(chunks, list)
                or not all(isinstance(c, str) for c in chunks)
            ):
                raise _unavailable_material_error(
                    run_id,
                    f"historical source acquisition page ({page_digest}) is malformed.",
                )
            chunk_digests.extend(chunks)
            nxt = page.get("next")
            if nxt is not None and not isinstance(nxt, str):
                raise _unavailable_material_error(
                    run_id,
                    f"historical source acquisition page ({page_digest}) has an invalid next link.",
                )
            page_digest = nxt

        listed_count = 0
        for chunk_digest in chunk_digests:
            raw = _read_and_verify_cas_bytes(
                bodies,
                chunk_digest,
                run_id=run_id,
                label=f"source acquisition chunk ({node_id})",
            )
            try:
                body = json.loads(raw)
            except Exception as exc:
                raise _unavailable_material_error(
                    run_id,
                    f"historical source acquisition chunk ({chunk_digest}) is invalid JSON: {exc}.",
                ) from exc
            members = body.get("members") if isinstance(body, Mapping) else None
            if (
                not isinstance(body, Mapping)
                or body.get("tag") != ACQUIRED_MEMBERS_BODY_V1
                or not isinstance(members, list)
            ):
                raise _unavailable_material_error(
                    run_id,
                    f"historical source acquisition chunk ({chunk_digest}) is malformed.",
                )
            for member in members:
                if not isinstance(member, Mapping):
                    raise _unavailable_material_error(
                        run_id,
                        f"historical source acquisition chunk ({chunk_digest}) has a "
                        "malformed member.",
                    )
                field = str(member.get("field") or "")
                decision = member.get("decision")
                if not isinstance(decision, Mapping):
                    raise _unavailable_material_error(
                        run_id,
                        f"historical source acquisition member {field!r} lacks a decision.",
                    )
                disp = str(decision.get("disposition") or "")
                sel = tuple(str(d) for d in (decision.get("selected_capture_digests") or ()))
                if _LIST_FIELD_RE.match(field) is not None:
                    listed_count += 1
                out.append((node_id, field, disp, sel))

        expected_count = payload.get("count")
        if isinstance(expected_count, int) and len(out) != expected_count:
            raise _unavailable_material_error(
                run_id,
                f"historical source acquisition for node {node_id!r} recorded {expected_count} "
                f"members, but verified chunks hold {len(out)}.",
            )
        expected_listed = payload.get("listed")
        if isinstance(expected_listed, int) and listed_count != expected_listed:
            raise _unavailable_material_error(
                run_id,
                f"historical source acquisition for node {node_id!r} recorded {expected_listed} "
                f"list members, but verified chunks hold {listed_count}.",
            )
        empty_glob_digest = payload.get("empty_glob_request_digest")
        is_empty_glob = (
            isinstance(empty_glob_digest, str)
            and bool(empty_glob_digest)
            and payload.get("count") == 0
            and payload.get("listed") == 0
        )
        return out, is_empty_glob

    field = str(payload.get("field") or "")
    decision = payload.get("decision")
    if isinstance(decision, Mapping):
        disp = str(decision.get("disposition") or "")
        sel = tuple(str(d) for d in (decision.get("selected_capture_digests") or ()))
        out.append((node_id, field, disp, sel))
    return out, False


def _capture_to_provider_wire(cap: _VerifiedHistoricalCapture) -> CanonicalValue:
    """Convert a verified historical Capture to the exact Provider wire object."""
    env = cap.envelope
    source = env.source
    if isinstance(source, ExternalSourceReference):
        wire = ProviderResultToExternalCapture(
            source_identity=source.source_identity,
            coordinate_type=source.coordinate_type,
            coordinate=source.coordinate,
            selector_type=source.selector_type,
            selector=source.selector,
            replayability=source.replayability,
            content_base64=base64.b64encode(cap.body).decode("ascii"),
            byte_length=len(cap.body),
            bytes_digest=env.commitment.digest,
            observed_at=env.observed_at,
            source_effective_time=env.source_effective_time,
        )
    elif isinstance(source, CasSourceReference):
        wire = ProviderResultToExternalCapture(
            source_identity="derived",
            coordinate_type="derived-v1",
            coordinate={},
            selector_type="whole-document-v1",
            selector={},
            replayability="exact",
            content_base64=base64.b64encode(cap.body).decode("ascii"),
            byte_length=len(cap.body),
            bytes_digest=env.commitment.digest,
            observed_at=env.observed_at,
            source_effective_time=env.source_effective_time,
        )
    else:
        wire = ProviderResultToExternalCapture(
            source_identity="historical",
            coordinate_type="historical-v1",
            coordinate={},
            selector_type="whole-document-v1",
            selector={},
            replayability="exact",
            content_base64=base64.b64encode(cap.body).decode("ascii"),
            byte_length=len(cap.body),
            bytes_digest=env.commitment.digest,
            observed_at=env.observed_at,
            source_effective_time=env.source_effective_time,
        )
    return normalize_canonical(wire.model_dump(mode="json", exclude_none=True))


def _in_memory_derived_wire(body: bytes, *, evaluation_time: Any) -> CanonicalValue:
    """Convert an in-memory replayed Derive step output to exact Provider wire (no CAS writes)."""
    body_digest = "sha256:" + hashlib.sha256(body).hexdigest()
    wire = ProviderResultToExternalCapture(
        source_identity="derived",
        coordinate_type="derived-v1",
        coordinate={},
        selector_type="whole-document-v1",
        selector={},
        replayability="exact",
        content_base64=base64.b64encode(body).decode("ascii"),
        byte_length=len(body),
        bytes_digest=body_digest,
        observed_at=evaluation_time,
        source_effective_time=None,
    )
    return normalize_canonical(wire.model_dump(mode="json", exclude_none=True))


def _capture_to_replay_file(cap: _VerifiedHistoricalCapture) -> ProcedureRunReplayFileCapture:
    env = cap.envelope
    source = env.source
    source_id: str | None = None
    coord: dict[str, Any] = {}
    if isinstance(source, ExternalSourceReference):
        source_id = source.source_identity
        if isinstance(source.coordinate, Mapping):
            coord = dict(source.coordinate)
    return ProcedureRunReplayFileCapture(
        capture_digest=cap.capture_digest,
        content_base64=base64.b64encode(cap.body).decode("ascii"),
        source_identity=source_id,
        coordinate=coord,
        observed_at=env.observed_at,
        byte_length=len(cap.body),
        bytes_digest=env.commitment.digest,
    )


def _merge_terminal_step_outputs(
    definition: ProcedureDefinition,
    derive_nodes: Sequence[CallNode],
    step_docs: Mapping[str, Any],
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """Assemble final record-sets output dict and holds list across terminal derive node(s)."""
    if not derive_nodes:
        return None, []
    meta = (
        definition.annotations.get("cruxible_pipeline_v1")
        if isinstance(definition.annotations, Mapping)
        else None
    )
    hold_nodes: set[str] | None = None
    if isinstance(meta, Mapping) and isinstance(meta.get("hold_nodes"), list):
        hold_nodes = {str(x) for x in meta["hold_nodes"]}
    if hold_nodes:
        terminal_ids = [n.node_id for n in derive_nodes if n.node_id in hold_nodes]
    else:
        terminal_ids = [derive_nodes[-1].node_id]

    merged_records: dict[str, Any] = {}
    merged_holds: list[dict[str, Any]] = []
    any_present = False
    for nid in terminal_ids:
        if nid not in step_docs:
            continue
        any_present = True
        doc = step_docs[nid]
        if isinstance(doc, Mapping):
            for k, v in doc.items():
                if k == "holds":
                    if isinstance(v, list):
                        merged_holds.extend(dict(item) for item in v if isinstance(item, Mapping))
                else:
                    merged_records[str(k)] = v
    if not any_present:
        return None, []
    return merged_records, merged_holds


def _parse_list_field(field: str) -> tuple[str, int] | None:
    match = _LIST_FIELD_RE.match(field)
    if match is None:
        return None
    raw_idx = match.group("slash_idx")
    if raw_idx is None:
        raw_idx = match.group("bracket_idx")
    return match.group("field"), int(raw_idx)


def _replay_semantic_refusal_payload(refusal: ProcedureRunReplayRefusal) -> CanonicalValue:
    """Match execution semantic refusal comparison across code, node, detail, and budget."""
    return normalize_canonical(
        {
            "code": refusal.code,
            "node_id": refusal.node_id,
            "detail_code": refusal.detail_code,
            "details": refusal.details,
            "budget": refusal.budget,
        }
    )


def _extract_recorded_refusal(
    final_payload: Mapping[str, Any] | None,
    completed_refusals: Sequence[ProcedureRunReplayRefusal],
) -> ProcedureRunReplayRefusal | None:
    """Extract the authoritative recorded refusal from ``attempt_finalized``."""
    if isinstance(final_payload, Mapping):
        raw_status = final_payload.get("status")
        ref = final_payload.get("refusal")
        if isinstance(ref, Mapping):
            raw_code = str(ref.get("code") or raw_status or "refused")
            raw_detail_code = ref.get("detail_code")
            detail_code = (
                str(raw_detail_code)
                if isinstance(raw_detail_code, str) and raw_detail_code
                else None
            )
            msg = str(ref.get("message") or detail_code or raw_code)
            ref_nid = ref.get("node_id")
            raw_details = ref.get("details")
            details = normalize_canonical({} if raw_details is None else raw_details)
            raw_budget = ref.get("budget")
            norm_budget = (
                normalize_canonical(raw_budget) if isinstance(raw_budget, Mapping) else None
            )
            budget = dict(norm_budget) if isinstance(norm_budget, Mapping) else None
            return ProcedureRunReplayRefusal(
                code=raw_code,
                message=msg,
                node_id=str(ref_nid) if isinstance(ref_nid, str) else None,
                detail_code=detail_code,
                details=details,
                budget=budget,
            )
        term = final_payload.get("terminal")
        if isinstance(term, Mapping):
            raw_code = str(term.get("code") or raw_status or "refused")
            raw_detail_code = term.get("detail_code")
            detail_code = (
                str(raw_detail_code)
                if isinstance(raw_detail_code, str) and raw_detail_code
                else None
            )
            msg = str(term.get("message") or detail_code or raw_code)
            term_nid = term.get("node_id")
            raw_details = term.get("details")
            details = normalize_canonical({} if raw_details is None else raw_details)
            raw_budget = term.get("budget")
            norm_budget = (
                normalize_canonical(raw_budget) if isinstance(raw_budget, Mapping) else None
            )
            budget = dict(norm_budget) if isinstance(norm_budget, Mapping) else None
            return ProcedureRunReplayRefusal(
                code=raw_code,
                message=msg,
                node_id=str(term_nid) if isinstance(term_nid, str) else None,
                detail_code=detail_code,
                details=details,
                budget=budget,
            )
        if raw_status == "failed":
            fcode = str(final_payload.get("failure_code") or "run_failed")
            fmsg = str(final_payload.get("failure") or fcode)
            raw_fdetails = final_payload.get("failure_details")
            return ProcedureRunReplayRefusal(
                code=fcode,
                message=fmsg,
                node_id=None,
                details=normalize_canonical({} if raw_fdetails is None else raw_fdetails),
            )
        if raw_status in ("refused", "node_refused", "budget_exhausted") and completed_refusals:
            return completed_refusals[-1]
        return None
    if completed_refusals:
        return completed_refusals[-1]
    return None


def _load_historical_run_bundle(
    instance: PlaybillInstance,
    *,
    run_id: str,
    access: BodyAccessContext,
) -> _HistoricalRunBundle:
    """Load, authorize (C14), and integrity-verify a recorded run's historical inputs & outputs."""
    journal = procedure_run_journal(instance)
    if journal is None:
        raise _run_not_found_error(run_id)
    stream = procedure_run_stream(instance)
    records = journal.index.select(stream, run_id=run_id)
    if not records:
        raise _run_not_found_error(run_id)

    bodies = instance.body_store()
    bound_payload: ProcedureAdmissionBoundPayload | None = None
    final_payload: Mapping[str, Any] | None = None
    # node_id -> field -> capture_digest (single)
    node_single_captures: dict[str, dict[str, str | None]] = {}
    # node_id -> field -> dict[index, capture_digest] (list)
    node_list_captures: dict[str, dict[str, dict[int, str]]] = {}
    # node_id -> set of list fields seen in verified acquisition chunks (even if all omitted)
    node_seen_list_fields: dict[str, set[str]] = {}
    # node_ids whose verified source_acquisition explicitly proved a zero-match glob
    node_empty_glob: set[str] = set()
    produced_by_node: dict[str, dict[str, str]] = {}
    completed_refusals: list[ProcedureRunReplayRefusal] = []
    all_capture_digests: set[str] = set()

    for stored in records:
        raw_payload = read_payload(bodies, stored.record.payload_digest, access=_INTERNAL_ACCESS)
        if isinstance(raw_payload, UnavailablePayload):
            raise _unavailable_material_error(
                run_id,
                f"journal event {stored.record.event_kind!r} payload "
                f"({stored.record.payload_digest}) is unavailable.",
            )
        if not isinstance(raw_payload, Mapping):
            continue
        kind = stored.record.event_kind
        if kind == "admission_bound":
            try:
                bound_payload = parse_admission_payload(
                    dict(raw_payload), bodies=bodies, access=_INTERNAL_ACCESS
                )
            except Exception as exc:
                raise _unavailable_material_error(
                    run_id, f"historical admission_bound record could not be restored: {exc}."
                ) from exc
        elif kind == "source_acquisition":
            entries, is_empty_glob = _extract_source_acquisition_entries(
                bodies, raw_payload, run_id=run_id
            )
            acq_node_id = str(raw_payload.get("node_id") or "")
            if is_empty_glob and acq_node_id:
                node_empty_glob.add(acq_node_id)
            for nid, field, disp, sel in entries:
                parsed_list = _parse_list_field(field)
                if parsed_list is not None:
                    base_field, idx = parsed_list
                    node_seen_list_fields.setdefault(nid, set()).add(base_field)
                    if disp == "selected":
                        if not sel:
                            raise _unavailable_material_error(
                                run_id,
                                f"historical source acquisition for node {nid!r} field {field!r} "
                                "was selected without a Capture digest.",
                            )
                        node_list_captures.setdefault(nid, {}).setdefault(base_field, {})[idx] = (
                            sel[0]
                        )
                        all_capture_digests.add(sel[0])
                elif disp == "selected":
                    if not sel:
                        raise _unavailable_material_error(
                            run_id,
                            f"historical source acquisition for node {nid!r} field {field!r} "
                            "was selected without a Capture digest.",
                        )
                    node_single_captures.setdefault(nid, {})[field] = sel[0]
                    all_capture_digests.add(sel[0])
                elif disp in ("omitted", "defaulted"):
                    node_single_captures.setdefault(nid, {}).setdefault(field, None)
        elif kind == "produced_capture":
            nid = str(raw_payload.get("node_id") or "")
            field = str(raw_payload.get("field") or "")
            cap_digest = raw_payload.get("capture_digest")
            if isinstance(cap_digest, str) and cap_digest:
                all_capture_digests.add(cap_digest)
                parsed_list = _parse_list_field(field)
                if parsed_list is not None:
                    base_field, idx = parsed_list
                    node_seen_list_fields.setdefault(nid, set()).add(base_field)
                    node_list_captures.setdefault(nid, {}).setdefault(base_field, {})[idx] = (
                        cap_digest
                    )
                else:
                    produced_by_node.setdefault(nid, {})[field] = cap_digest
                    node_single_captures.setdefault(nid, {}).setdefault(field, cap_digest)
        elif kind == "provider_invocation_completed":
            try:
                completed = ProviderInvocationCompleted.model_validate(raw_payload)
            except ValidationError:
                continue
            outc = completed.receipt.outcome
            if outc.outcome_class == "node_refusal" and outc.code:
                completed_refusals.append(
                    ProcedureRunReplayRefusal(
                        code=outc.code,
                        message=outc.message or outc.code,
                        node_id=completed.receipt.occurrence_path,
                        details=normalize_canonical({} if outc.detail is None else outc.detail),
                    )
                )
        elif kind == "attempt_finalized":
            final_payload = raw_payload

    if bound_payload is None:
        raise _unavailable_material_error(run_id, "run has no admission_bound record.")

    admission = bound_payload.admission

    # Collect admission-landed Capture bindings (<alias>.<field> and proc-input.<field>)
    # before C14 checks so landed Captures are authorized and verified identically to fetched ones.
    landed_by_alias: dict[str, dict[str, str]] = {}
    input_capture_digests: set[str] = set()
    for landed in admission.landed_capture_inputs:
        all_capture_digests.add(landed.capture_digest)
        input_capture_digests.add(landed.capture_digest)
        if not landed.input_name.startswith("proc-input."):
            alias, sep, field_name = landed.input_name.partition(".")
            landed_by_alias.setdefault(alias, {})[
                field_name if sep and field_name else "capture"
            ] = landed.capture_digest

    # Collect any direct Capture digests passed in invocation_input
    if isinstance(admission.invocation_input, Mapping):
        for v in admission.invocation_input.values():
            if isinstance(v, str) and v.startswith("sha256:"):
                all_capture_digests.add(v)
                input_capture_digests.add(v)

    # 1. C14 evidence access check (FAIL-CLOSED)
    consumed_caps, known = run_consumed_captures(instance, run_id)
    all_capture_digests.update(consumed_caps)
    if run_values_withheld(instance, run_id, access, consumed=(consumed_caps, known)) is not None:
        raise _restricted_evidence_error(run_id)
    bound_internal = instance.resolve_accepted_coordinate(
        **admission.bound_coordinate.model_dump(mode="python", exclude={"tag"})
    )
    with instance.historical_read(bound_internal):
        if all_capture_digests and not access.can_read_restricted:
            _, notice = capture_access_resolver(instance, coordinate=bound_internal).withheld(
                tuple(sorted(all_capture_digests)), access
            )
            if notice is not None:
                raise _restricted_evidence_error(run_id)

        # 2. Load the pinned historical Procedure definition & CaptureContracts at bound_coordinate
        capture_contracts_by_digest: dict[str, CaptureContractAny] = {}
        capture_contracts_by_qualified: dict[str, CaptureContractAny] = {}
        with instance.bind_accepted_projection(bound_internal) as projection:
            accepted_proc = projection.typed.source(admission.procedure_identity.qualified)
            for pin in admission.full_pins:
                if pin.target.kind == "CaptureContract":
                    cc_obj = projection.typed.source(pin.target.qualified)
                    if isinstance(
                        cc_obj, (CaptureContractV1, CaptureContract, NamedCaptureContract)
                    ):
                        capture_contracts_by_digest[pin.artifact_digest] = cc_obj
                        capture_contracts_by_qualified[pin.target.qualified] = cc_obj
    definition = getattr(accepted_proc, "definition", None)
    if not isinstance(definition, ProcedureDefinition):
        raise _unavailable_material_error(
            run_id,
            f"historical Procedure {admission.procedure_identity.qualified!r} could not be loaded "
            f"at {admission.bound_coordinate.git_oid}.",
        )

    recorded_refusal = _extract_recorded_refusal(final_payload, completed_refusals)
    final_status = final_payload.get("status") if isinstance(final_payload, Mapping) else None
    node_order = {getattr(n, "node_id", ""): i for i, n in enumerate(definition.nodes)}
    refusal_node_idx = (
        node_order.get(recorded_refusal.node_id)
        if recorded_refusal is not None and recorded_refusal.node_id is not None
        else None
    )

    def _refused_at_or_before(nid: str) -> bool:
        if refusal_node_idx is None:
            return False
        pos = node_order.get(nid)
        return pos is not None and pos >= refusal_node_idx

    # Map CallNode occurrences by node_id
    occurrences_by_node: dict[str, ProviderExternalOccurrencePlan] = {}
    if bound_payload.acquisition_plan is not None:
        for occ in bound_payload.acquisition_plan.external_occurrences:
            occurrences_by_node[occ.node_id] = occ

    # 3. Verify & restore EVERY historical accepted-state input strictly from retained CAS material
    input_node_outputs: dict[str, CanonicalValue] = {}
    for alias, fields_map in landed_by_alias.items():
        input_node_outputs[alias] = normalize_canonical(fields_map)
    for state_input in admission.accepted_state_inputs:
        input_node_outputs[state_input.input_name] = _read_retained_state_value(
            bodies, state_input, run_id=run_id
        )

    # 4. Identify pure Derive CallNodes vs external/source acquisition nodes
    derive_nodes: list[CallNode] = []
    derive_capture_digests: dict[str, str] = {}
    missing_input_nodes: dict[str, str] = {}

    for node in definition.nodes:
        if isinstance(node, ReadNode):
            if node.reads_source:
                if node.as_ in landed_by_alias:
                    input_node_outputs[node.as_] = normalize_canonical(landed_by_alias[node.as_])
                elif node.node_id in node_single_captures:
                    singles = node_single_captures[node.node_id]
                    input_node_outputs[node.as_] = normalize_canonical(dict(singles))
                    for val in singles.values():
                        if isinstance(val, str):
                            input_capture_digests.add(val)
                elif not _refused_at_or_before(node.node_id):
                    raise _unavailable_material_error(
                        run_id,
                        f"historical governed source binding for node {node.node_id!r} "
                        f"({node.as_!r}) is missing.",
                    )
                else:
                    missing_input_nodes[node.node_id] = (
                        f"historical governed source binding for node {node.node_id!r} "
                        f"({node.as_!r}) was not acquired because the run refused before or "
                        "during acquisition."
                    )
            continue
        if isinstance(node, CallNode):
            node_occ = occurrences_by_node.get(node.node_id)
            is_pure_derive = (
                node_occ is not None
                and node_occ.operation.effect == "pure"
                and node.slot not in ("read_file", "read_files")
            )
            if is_pure_derive:
                derive_nodes.append(node)
                cap_field = (
                    "reduced" if "reduced" in node.captures else next(iter(node.captures), None)
                )
                red_digest: str | None = None
                if cap_field is not None:
                    # Check produced_capture first, then source_acquisition (covers reused
                    # reductions where execution.py omits produced_capture!).
                    red_digest = produced_by_node.get(node.node_id, {}).get(cap_field)
                    if red_digest is None:
                        cand = node_single_captures.get(node.node_id, {}).get(cap_field)
                        if isinstance(cand, str) and cand:
                            red_digest = cand
                if red_digest is not None:
                    derive_capture_digests[node.node_id] = red_digest
                elif (
                    cap_field is not None
                    and final_status == "succeeded"
                    and recorded_refusal is None
                ):
                    raise _unavailable_material_error(
                        run_id,
                        f"historical derived output Capture for step {node.node_id!r} is missing.",
                    )
                continue

            # File / source / external acquisition CallNode: restore its historical Capture(s)
            out_map: dict[str, Any] = {}
            landed_fields = landed_by_alias.get(node.as_, {})
            node_lists = node_list_captures.get(node.node_id, {})
            node_singles = node_single_captures.get(node.node_id, {})
            seen_lists = node_seen_list_fields.get(node.node_id, set())
            occ_list_fields: set[str] = set()
            if node_occ is not None:
                out_contract = closure_lookup(node_occ.contracts)(node_occ.operation.out)
                if out_contract is not None:
                    occ_list_fields.update(
                        field_name for field_name, _, _ in capture_list_fields(out_contract)
                    )

            for cap_field in node.captures:
                if cap_field in landed_fields:
                    val = landed_fields[cap_field]
                    out_map[cap_field] = val
                    input_capture_digests.add(val)
                    continue
                is_list_field = (
                    node.slot == "read_files"
                    or cap_field in node_lists
                    or cap_field in seen_lists
                    or cap_field in occ_list_fields
                )
                if is_list_field:
                    if cap_field in node_lists:
                        idx_map = node_lists[cap_field]
                        ordered = [idx_map[i] for i in sorted(idx_map)]
                        out_map[cap_field] = ordered
                        input_capture_digests.update(ordered)
                    elif node.node_id in node_empty_glob or cap_field in seen_lists:
                        # Explicit recorded empty-glob proof or verified manifest where every
                        # list member was explicitly recorded as omitted/defaulted.
                        out_map[cap_field] = []
                    elif not _refused_at_or_before(node.node_id):
                        raise _unavailable_material_error(
                            run_id,
                            f"historical glob acquisition manifest for node {node.node_id!r} "
                            f"({cap_field!r}) is missing or unverified.",
                        )
                    else:
                        missing_input_nodes[node.node_id] = (
                            f"historical glob acquisition manifest for node {node.node_id!r} "
                            f"({cap_field!r}) was not recorded because acquisition refused."
                        )
                elif cap_field in node_singles:
                    val = node_singles[cap_field]
                    out_map[cap_field] = val
                    if isinstance(val, str):
                        input_capture_digests.add(val)
                elif not _refused_at_or_before(node.node_id):
                    raise _unavailable_material_error(
                        run_id,
                        f"historical acquisition for node {node.node_id!r} ({cap_field!r}) "
                        "is missing.",
                    )
                else:
                    missing_input_nodes[node.node_id] = (
                        f"historical acquisition for node {node.node_id!r} ({cap_field!r}) "
                        "was not recorded because acquisition refused."
                    )
            if out_map:
                input_node_outputs[node.as_] = normalize_canonical(out_map)
        else:
            # SourceNode or other capture-producing node
            node_id = getattr(node, "node_id", None)
            node_as = getattr(node, "as_", None)
            if isinstance(node_id, str) and isinstance(node_as, str):
                if node_as in landed_by_alias:
                    input_node_outputs[node_as] = normalize_canonical(landed_by_alias[node_as])
                else:
                    other_singles = node_single_captures.get(node_id)
                    if other_singles:
                        out_map = dict(other_singles)
                        for val in other_singles.values():
                            if isinstance(val, str):
                                input_capture_digests.add(val)
                        input_node_outputs[node_as] = normalize_canonical(out_map)

    # 5. Verify EVERY required historical input Capture AND recorded derived Capture exists,
    #    is un-erased, and passes SHA-256 integrity!
    historical_captures: dict[str, _VerifiedHistoricalCapture] = {}
    for cap_digest in sorted(input_capture_digests):
        historical_captures[cap_digest] = _read_verified_capture(
            bodies, cap_digest, run_id=run_id, label="input Capture"
        )

    recorded_step_docs: dict[str, Any] = {}
    for nid, cap_digest in derive_capture_digests.items():
        verified = _read_verified_capture(
            bodies, cap_digest, run_id=run_id, label=f"derived output Capture ({nid})"
        )
        historical_captures[cap_digest] = verified
        try:
            recorded_step_docs[nid] = normalize_canonical(json.loads(verified.body))
        except Exception as exc:
            if recorded_refusal is None:
                raise _unavailable_material_error(
                    run_id, f"historical derived output ({nid}) is not valid JSON: {exc}."
                ) from exc

    recorded_output, recorded_holds = _merge_terminal_step_outputs(
        definition, derive_nodes, recorded_step_docs
    )

    provider_pins = tuple(pin for pin in admission.full_pins if pin.target.kind == "Provider")

    return _HistoricalRunBundle(
        run_id=run_id,
        bound_internal=bound_internal,
        admission=admission,
        bound_payload=bound_payload,
        definition=definition,
        occurrences_by_node=occurrences_by_node,
        capture_contracts_by_digest=capture_contracts_by_digest,
        capture_contracts_by_qualified=capture_contracts_by_qualified,
        historical_captures=historical_captures,
        input_node_outputs=input_node_outputs,
        missing_input_nodes=missing_input_nodes,
        derive_nodes=tuple(derive_nodes),
        recorded_step_docs=recorded_step_docs,
        recorded_refusal=recorded_refusal,
        recorded_output=recorded_output,
        recorded_holds=recorded_holds,
        provider_pins=provider_pins,
    )


def _dereference_replay_input(
    payload: Mapping[str, Any],
    *,
    capture_slots: Mapping[str, tuple[str, bool]],
    historical_captures: Mapping[str, _VerifiedHistoricalCapture],
    in_memory_derived: Mapping[str, bytes],
    evaluation_time: Any,
) -> dict[str, Any]:
    """Replace declared Capture input fields in a Derive node's input dict with Provider wire dicts.

    Mirrors live ``execution.py`` (``_capture_input_fields``): only fields whose
    declared input Contract type is ``capture<...>`` or ``list<capture<...>>``
    are coerced to Capture wire dicts; plain string or string-list fields are
    preserved verbatim even if their value matches a run Capture digest.
    """
    resolved: dict[str, Any] = dict(payload)
    for key, (_kind, listed) in capture_slots.items():
        val = payload.get(key)
        if val is None:
            continue
        if listed:
            if not isinstance(val, list):
                continue
            resolved[key] = [
                _capture_to_provider_wire(historical_captures[item])
                if isinstance(item, str) and item in historical_captures
                else _in_memory_derived_wire(
                    in_memory_derived[item], evaluation_time=evaluation_time
                )
                if isinstance(item, str) and item in in_memory_derived
                else item
                for item in val
            ]
        elif isinstance(val, str) and val in historical_captures:
            resolved[key] = _capture_to_provider_wire(historical_captures[val])
        elif isinstance(val, str) and val in in_memory_derived:
            resolved[key] = _in_memory_derived_wire(
                in_memory_derived[val], evaluation_time=evaluation_time
            )
    return resolved


def _replay_refusal_detail_check(
    occurrence: ProviderExternalOccurrencePlan,
    *,
    enum_resolver: Any,
    key_rules: Any,
) -> RefusalDetailCheck:
    resolve = closure_lookup(occurrence.contracts)

    def check(code: str, detail: object) -> tuple[str, ...] | None:
        declared = occurrence.operation.refusals[code]
        contract = resolve(declared.contract)
        if contract is None:
            return (f"{declared.contract.spelling} is not in the plan",)
        try:
            validate_operation_value(
                provider_canonical_value(detail) if isinstance(detail, dict) else detail,
                contract,
                resolve=resolve,
                enum_members=enum_resolver,
                keys=key_rules,
            )
        except OperationValueRefused as exc:
            return exc.problems or (str(exc),)
        return None

    return check


def service_replay_playbill_procedure_run(
    instance: PlaybillInstance,
    *,
    run_id: str,
    access: BodyAccessContext,
    operator: ProviderRuntimeOperatorProtocol,
) -> ProcedureRunReplayResult:
    """Re-execute a recorded run's pinned original Provider code on its historical inputs.

    Strictly read-only: writes zero records to the ledger, journal, CAS, landing log,
    or projections.
    """
    with previewing(), preview_cas_shim_scope():
        return _replay_playbill_procedure_run_readonly(
            instance, run_id=run_id, access=access, operator=operator
        )


def _replay_playbill_procedure_run_readonly(
    instance: PlaybillInstance,
    *,
    run_id: str,
    access: BodyAccessContext,
    operator: ProviderRuntimeOperatorProtocol,
) -> ProcedureRunReplayResult:
    bundle = _load_historical_run_bundle(instance, run_id=run_id, access=access)
    if any(o.local_execution.fence_scope == "remote" for o in bundle.occurrences_by_node.values()):
        from cruxible_core.runtime.permissions import PermissionMode, check_permission

        check_permission(
            "cruxible_procedure_run",
            instance_id=instance.descriptor.instance_id,
            required_override=PermissionMode.GOVERNED_WRITE,
        )
    with instance.historical_read(bundle.bound_internal):
        return _replay_bundle(
            instance, run_id=run_id, bundle=bundle, access=access, operator=operator
        )


def _replay_bundle(
    instance: PlaybillInstance,
    *,
    run_id: str,
    bundle: _HistoricalRunBundle,
    access: BodyAccessContext,
    operator: ProviderRuntimeOperatorProtocol,
) -> ProcedureRunReplayResult:
    admission = bundle.admission
    if not bundle.derive_nodes:
        raise _unavailable_material_error(
            run_id,
            f"Procedure {admission.procedure_identity.name!r} has no pure derive steps to replay.",
        )

    enum_resolver = accepted_enum_resolver(instance, bundle.bound_internal)
    contract_resolver = accepted_contract_resolver(instance, bundle.bound_internal)
    key_rules = accepted_key_rules(instance, bundle.bound_internal)
    pin_digest_by_qualified = {
        pin.target.qualified: pin.artifact_digest
        for pin in admission.full_pins
        if pin.target.kind == "CaptureContract"
    }

    def _replay_kind_lookup(ref: Any) -> CaptureContractAny | None:
        qual = ref.target.qualified
        pinned_digest = pin_digest_by_qualified.get(qual)
        if pinned_digest is not None and pinned_digest in bundle.capture_contracts_by_digest:
            return bundle.capture_contracts_by_digest[pinned_digest]
        return bundle.capture_contracts_by_qualified.get(qual)

    layout_spec_of = extract_specs(
        bundle.definition.nodes,
        _replay_kind_lookup,
        contract_resolver,
    )
    node_aliases = {getattr(item, "as_", None): item for item in bundle.definition.nodes}

    try:
        invoker = operator.invoker_for(
            instance,
            accepted_oid=admission.bound_coordinate.git_oid,
            pins=bundle.provider_pins,
        )
    except CoreError:
        raise
    except Exception as exc:
        raise _provider_runtime_failed_error(
            run_id, f"could not construct pinned provider invoker ({type(exc).__name__}): {exc}"
        ) from exc

    derive_node_ids = {node.node_id for node in bundle.derive_nodes}
    replay_node_outputs: dict[str, CanonicalValue] = dict(bundle.input_node_outputs)
    in_memory_derived: dict[str, bytes] = {}
    capture_contract_digests: dict[str, str] = {
        cap_digest: cap.envelope.capture_contract_digest
        for cap_digest, cap in bundle.historical_captures.items()
    }
    replayed_step_docs: dict[str, Any] = {}
    provider_digests: dict[str, str] = {}
    replayed_refusal: ProcedureRunReplayRefusal | None = None
    derive_ordinal = 0

    def _resolve_extract_capture_and_contract(
        ext_node: LayoutExtractNode | ExtractNode, cap_digest: str
    ) -> tuple[bytes, CaptureContractAny]:
        if cap_digest in in_memory_derived:
            raw_body = in_memory_derived[cap_digest]
        elif cap_digest in bundle.historical_captures:
            raw_body = bundle.historical_captures[cap_digest].body
        else:
            raise _unavailable_material_error(
                run_id,
                f"historical Capture {cap_digest!r} required by extract node "
                f"{ext_node.node_id!r} is unavailable.",
            )
        cc_digest = capture_contract_digests.get(cap_digest)
        cc = bundle.capture_contracts_by_digest.get(cc_digest) if cc_digest else None
        if cc is None:
            if isinstance(ext_node, LayoutExtractNode):
                ref = extract_capture_ref(ext_node, node_aliases)
                if ref is not None:
                    cc = _replay_kind_lookup(ref)
            else:
                producer = node_aliases.get(ext_node.capture_alias)
                caps = getattr(producer, "captures", None)
                if isinstance(caps, Mapping):
                    ref = caps.get(ext_node.capture_field)
                    if ref is not None:
                        cc = _replay_kind_lookup(ref)
        if cc is None:
            raise _unavailable_material_error(
                run_id,
                f"pinned CaptureContract for extract node {ext_node.node_id!r} is unavailable.",
            )
        return raw_body, cc

    # Walk nodes in exact ProcedureDefinition execution order so multi-step derives
    # and extractions execute and refuse in identical order to live execution.
    for node in bundle.definition.nodes:
        node_id = getattr(node, "node_id", None)
        if isinstance(node_id, str) and node_id in bundle.missing_input_nodes:
            raise _unavailable_material_error(run_id, bundle.missing_input_nodes[node_id])

        if isinstance(node, CallNode) and node.node_id in derive_node_ids:
            derive_ordinal += 1
            occ = bundle.occurrences_by_node.get(node.node_id)
            if occ is None:
                raise _unavailable_material_error(
                    run_id, f"missing pinned Provider occurrence plan for node {node.node_id!r}."
                )
            provider_digests[node.node_id] = occ.provider_artifact_digest

            try:
                raw_input = normalize_canonical(
                    _resolve_template(
                        node.input,
                        input_payload=normalize_canonical(admission.invocation_input),
                        parameters=normalize_canonical(admission.parameters),
                        outputs=replay_node_outputs,
                    )
                )
            except ExecutionError as exc:
                raise _unavailable_material_error(
                    run_id,
                    f"historical inputs for node {node.node_id!r} could not be resolved: {exc}.",
                ) from exc
            if not isinstance(raw_input, Mapping):
                raise _unavailable_material_error(
                    run_id, f"resolved input for node {node.node_id!r} is not an object."
                )
            in_contract = closure_lookup(occ.contracts)(occ.operation.in_)
            capture_slots = {} if in_contract is None else _capture_input_fields(in_contract)
            provider_input = _dereference_replay_input(
                raw_input,
                capture_slots=capture_slots,
                historical_captures=bundle.historical_captures,
                in_memory_derived=in_memory_derived,
                evaluation_time=admission.occurrence_evaluation_time,
            )

            invocation_id = typed_digest(
                Sha256Value,
                "cruxible-procedure-replay-invocation-v1",
                {
                    "run_id": admission.run_id,
                    "occurrence_path": occ.occurrence_path,
                    "replay_ordinal": derive_ordinal,
                    "admission_binding_digest": admission.admission_binding_digest,
                },
            ).tagged

            wall_clock_seconds = float(
                min(
                    occ.budget_translation.runtime_wall_clock_seconds,
                    _DEFAULT_REPLAY_WALL_CLOCK_SECONDS,
                )
            )
            deadline = ProviderSpawnDeadline(
                deadline_ns=time.monotonic_ns() + int(wall_clock_seconds * 1_000_000_000),
                monotonic_ns=time.monotonic_ns,
            )

            try:
                bound_provider = invoker.bind_provider(occurrence=occ)
                context = ProviderRuntimeRunContext(
                    protocol_version=occ.local_execution.protocol_version,
                    run_id=admission.run_id,
                    operation=occ.operation.name,
                    operation_signature_digest=occ.operation_signature_digest,
                    build_digest=occ.provider_artifact_digest,
                    implementation_digest=occ.implementation_digest,
                    entrypoint=occ.local_execution.entrypoint,
                    coordinates={
                        "accepted_coordinate": admission.accepted_coordinate.model_dump(
                            mode="json"
                        ),
                        "occurrence_path": occ.occurrence_path,
                        "invocation_id": invocation_id,
                        **(
                            {
                                "admission_digest": admission.admission_binding_digest,
                                "call_ordinal": derive_ordinal,
                                "authorization_ref": typed_digest(
                                    Sha256Value,
                                    "isolated-replay-authorization-v1",
                                    {
                                        "admission": admission.admission_binding_digest,
                                        "principal": access.principal_id,
                                        "invocation": invocation_id,
                                    },
                                ).tagged,
                            }
                            if occ.local_execution.fence_scope == "remote"
                            else {}
                        ),
                        "evaluation_time": format_datetime(admission.occurrence_evaluation_time),
                    },
                    input=provider_input,
                    capture_contract=(
                        next(iter(occ.capture_contracts.values()))
                        if len(occ.capture_contracts) == 1
                        else None
                    ),
                    budgets=ProviderRuntimeBudgets(
                        wall_clock_seconds=wall_clock_seconds,
                        output_bytes=occ.budget_translation.runtime_output_bytes_cap,
                        cost_units=None,
                    ),
                    declared_endpoints=occ.local_execution.declared_endpoints,
                )
                driver_result = invoker.invoke_provider(
                    occurrence=occ,
                    context=context,
                    invocation_id=invocation_id,
                    bound=bound_provider,
                    deadline=deadline,
                )
                outcome = map_provider_envelope(
                    driver_result.envelope,
                    operation=occ.operation,
                    check_detail=_replay_refusal_detail_check(
                        occ, enum_resolver=enum_resolver, key_rules=key_rules
                    ),
                )
            except CasError as exc:
                raise _unavailable_material_error(
                    run_id,
                    f"pinned Provider source for node {node.node_id!r} is unavailable in CAS: "
                    f"{exc}.",
                ) from exc
            except ProviderLocalRuntimeRefused as exc:
                if exc.code in _UNAVAILABLE_PROVIDER_MATERIAL_CODES:
                    raise _unavailable_material_error(
                        run_id,
                        f"pinned Provider artifact for node {node.node_id!r} is unavailable "
                        f"({exc.code}): {exc}.",
                    ) from exc
                outcome = map_provider_refusal(exc.code, message=str(exc), detail=exc.details)
                if outcome.outcome_class != "node_refusal":
                    raise _provider_runtime_failed_error(
                        run_id, f"node {node.node_id!r} failed ({exc.code}): {exc}"
                    ) from exc
                driver_result = None
            except ProviderRuntimeWireError as exc:
                raise _provider_runtime_failed_error(
                    run_id, f"node {node.node_id!r} wire failure ({exc.code}): {exc}"
                ) from exc
            except CoreError:
                raise
            except Exception as exc:
                raise _provider_runtime_failed_error(
                    run_id,
                    f"node {node.node_id!r} failed unexpectedly ({type(exc).__name__}): {exc}",
                ) from exc

            if outcome.outcome_class == "node_refusal":
                raw_code = outcome.code or "operation_refused"
                declared = raw_code in occ.operation.refusals
                replayed_refusal = ProcedureRunReplayRefusal(
                    code="operation_refused" if declared else raw_code,
                    message=outcome.message or "Provider invocation refused.",
                    node_id=node.node_id,
                    detail_code=raw_code if declared else None,
                    details=normalize_canonical({} if outcome.detail is None else outcome.detail),
                    budget=None,
                )
                break
            if outcome.outcome_class != "ok" or driver_result is None:
                raise _provider_runtime_failed_error(
                    run_id,
                    f"node {node.node_id!r} returned {outcome.outcome_class} "
                    f"({outcome.code or 'provider_execution_error'}): "
                    f"{outcome.message or 'unexpected provider failure'}",
                )

            out_payload = driver_result.envelope.output
            if not isinstance(out_payload, Mapping):
                replayed_refusal = ProcedureRunReplayRefusal(
                    code="contract_output_refused",
                    message=f"Provider output for node {node.node_id!r} is not an object.",
                    node_id=node.node_id,
                )
                break

            # Validate the provider output against occ.operation.out (converting capture wires to
            # synthetic digests exactly like execution.py does before committing captures).
            record_for_validation: dict[str, Any] = dict(out_payload)
            decoded_captures: dict[str, tuple[str, bytes]] = {}
            invalid_capture_wire: str | None = None
            for cap_field in node.captures:
                wire_obj = out_payload.get(cap_field)
                if wire_obj is None:
                    continue
                if not isinstance(wire_obj, Mapping):
                    invalid_capture_wire = (
                        f"capture field {cap_field!r} is not a Capture wire object"
                    )
                    break
                try:
                    validated_wire = ProviderResultToExternalCapture.model_validate(wire_obj)
                    raw_body = base64.b64decode(validated_wire.content_base64, validate=True)
                except Exception as exc:
                    invalid_capture_wire = f"capture field {cap_field!r} is invalid: {exc}"
                    break
                syn_digest = typed_digest(
                    ArtifactDigest,
                    "cruxible-replay-in-memory-derived-v1",
                    {
                        "node_id": node.node_id,
                        "field": cap_field,
                        "body_sha256": hashlib.sha256(raw_body).hexdigest(),
                    },
                ).tagged
                decoded_captures[cap_field] = (syn_digest, raw_body)
                record_for_validation[cap_field] = syn_digest

            if invalid_capture_wire is not None:
                replayed_refusal = ProcedureRunReplayRefusal(
                    code="contract_output_refused",
                    message=f"{occ.operation.out.spelling}: {invalid_capture_wire}",
                    node_id=node.node_id,
                )
                break

            resolve_occ = closure_lookup(occ.contracts)
            out_contract = resolve_occ(occ.operation.out)
            if out_contract is not None:
                try:
                    validate_operation_value(
                        normalize_canonical(record_for_validation),
                        out_contract,
                        resolve=resolve_occ,
                        enum_members=enum_resolver,
                        max_items=_effective_max_items(admission),
                        keys=key_rules,
                    )
                except OperationItemBudgetExceeded as exc:
                    replayed_refusal = ProcedureRunReplayRefusal(
                        code="budget_exhausted",
                        message="Procedure execution exhausted its declared budget.",
                        node_id=node.node_id,
                        budget={
                            "budget_kind": "max_items",
                            "limit": exc.limit,
                            "observed": exc.observed,
                        },
                    )
                    break
                except OperationValueRefused as exc:
                    replayed_refusal = ProcedureRunReplayRefusal(
                        code="contract_output_refused",
                        message=f"{occ.operation.out.spelling}: {exc}",
                        node_id=node.node_id,
                    )
                    break

            # Commit in-memory step outputs for downstream Derive nodes and extract validation.
            if decoded_captures:
                node_out_map: dict[str, Any] = dict(record_for_validation)
                for cap_field, (syn_digest, raw_body) in decoded_captures.items():
                    in_memory_derived[syn_digest] = raw_body
                    node_out_map[cap_field] = syn_digest
                    cc_digest = occ.capture_contracts.get(cap_field)
                    if cc_digest:
                        capture_contract_digests[syn_digest] = cc_digest
                replay_node_outputs[node.as_] = normalize_canonical(node_out_map)
                primary_field = (
                    "reduced" if "reduced" in decoded_captures else next(iter(decoded_captures))
                )
                primary_body = decoded_captures[primary_field][1]
                try:
                    replayed_step_docs[node.node_id] = normalize_canonical(json.loads(primary_body))
                except Exception:
                    pass
            else:
                replayed_step_docs[node.node_id] = normalize_canonical(out_payload)
                replay_node_outputs[node.as_] = normalize_canonical(out_payload)
            continue

        if isinstance(node, (LayoutExtractNode, ExtractNode)):
            call_out = replay_node_outputs.get(node.capture_alias)
            cap_val = call_out.get(node.capture_field) if isinstance(call_out, Mapping) else None
            try:
                spec = layout_spec_of(node) if isinstance(node, LayoutExtractNode) else node
            except LayoutExtractRefused as exc:
                raise _unavailable_material_error(
                    run_id,
                    f"historical extraction layout for node {node.node_id!r} is unavailable: "
                    f"{exc.message}.",
                ) from exc
            row_contract = contract_resolver(spec.row)
            if row_contract is None:
                raise _unavailable_material_error(
                    run_id,
                    f"historical extraction row Contract {spec.row.spelling!r} for node "
                    f"{node.node_id!r} is unavailable.",
                )
            if isinstance(cap_val, list):
                if spec.header or spec.complete_when is not None:
                    replayed_refusal = ProcedureRunReplayRefusal(
                        code="extract_format_unsupported",
                        message=(
                            f"extract {node.node_id!r} reads a list of Captures: it declares "
                            "no header or complete_when"
                        ),
                        node_id=node.node_id,
                    )
                    break
                list_outcomes = []
                list_failed = False
                for member in cap_val:
                    if not isinstance(member, str):
                        replayed_refusal = ProcedureRunReplayRefusal(
                            code="runtime_reference_unresolved",
                            message=(
                                f"extract {node.node_id!r}: {spec.capture!r} holds a "
                                "non-Capture member"
                            ),
                            node_id=node.node_id,
                        )
                        list_failed = True
                        break
                    raw_body, cc = _resolve_extract_capture_and_contract(node, member)
                    try:
                        list_outcomes.append(
                            run_extract(
                                spec,
                                capture_digest=member,
                                content=raw_body,
                                decoding=getattr(cc, "decoding", None),
                                row=row_contract,
                                resolve=contract_resolver,
                                enums=enum_resolver,
                                keys=key_rules,
                            )
                        )
                    except ExtractRefused as exc:
                        replayed_refusal = ProcedureRunReplayRefusal(
                            code=str(exc.code),
                            message=str(exc),
                            node_id=node.node_id,
                            details=normalize_canonical(exc.details or {}),
                        )
                        list_failed = True
                        break
                if list_failed:
                    break
                try:
                    merged_outcome, _merged_sources = merge_outcomes(
                        list_outcomes, duplicates=spec.duplicates, keyed=bool(spec.key)
                    )
                except ExtractRefused as exc:
                    replayed_refusal = ProcedureRunReplayRefusal(
                        code=str(exc.code),
                        message=str(exc),
                        node_id=node.node_id,
                        details=normalize_canonical(exc.details or {}),
                    )
                    break
                replay_node_outputs[node.as_] = normalize_canonical(merged_outcome.value())
            elif isinstance(cap_val, str):
                raw_body, cc = _resolve_extract_capture_and_contract(node, cap_val)
                try:
                    single_outcome = run_extract(
                        spec,
                        capture_digest=cap_val,
                        content=raw_body,
                        decoding=getattr(cc, "decoding", None),
                        row=row_contract,
                        resolve=contract_resolver,
                        enums=enum_resolver,
                        keys=key_rules,
                    )
                except ExtractRefused as exc:
                    replayed_refusal = ProcedureRunReplayRefusal(
                        code=str(exc.code),
                        message=str(exc),
                        node_id=node.node_id,
                        details=normalize_canonical(exc.details or {}),
                    )
                    break
                replay_node_outputs[node.as_] = normalize_canonical(single_outcome.value())
            else:
                replayed_refusal = ProcedureRunReplayRefusal(
                    code="runtime_reference_unresolved",
                    message=(
                        f"extract {node.node_id!r}: {spec.capture!r} holds no Capture this "
                        "run made or was admitted"
                    ),
                    node_id=node.node_id,
                )
                break

    replayed_output, replayed_holds = _merge_terminal_step_outputs(
        bundle.definition, bundle.derive_nodes, replayed_step_docs
    )

    recorded_view: Any = (
        {
            "writes": bundle.recorded_output,
            "holds": bundle.recorded_holds,
        }
        if bundle.recorded_output is not None
        else None
    )
    replayed_view: Any = (
        {
            "writes": replayed_output,
            "holds": replayed_holds,
        }
        if replayed_output is not None
        else None
    )

    if bundle.recorded_refusal is not None and replayed_refusal is not None:
        ref_matched = canonical_bytes(
            _replay_semantic_refusal_payload(bundle.recorded_refusal)
        ) == canonical_bytes(_replay_semantic_refusal_payload(replayed_refusal))
    else:
        ref_matched = bundle.recorded_refusal is None and replayed_refusal is None

    matched = (
        ref_matched
        and canonical_bytes(normalize_canonical(recorded_view))
        == canonical_bytes(normalize_canonical(replayed_view))
        and canonical_bytes(normalize_canonical(bundle.recorded_step_docs))
        == canonical_bytes(normalize_canonical(replayed_step_docs))
    )

    return ProcedureRunReplayResult(
        run_id=run_id,
        procedure_name=admission.procedure_identity.name,
        bound_coordinate=admission.bound_coordinate,
        evaluation_time=admission.occurrence_evaluation_time,
        recorded=recorded_view,
        replayed=replayed_view,
        matched=matched,
        recorded_refusal=bundle.recorded_refusal,
        replayed_refusal=replayed_refusal,
        step_outputs=dict(replayed_step_docs),
        provider_digests=provider_digests,
    )


def service_playbill_procedure_run_replay_inputs(
    instance: PlaybillInstance,
    *,
    run_id: str,
    access: BodyAccessContext,
) -> ProcedureRunReplayInputs:
    """Return a recorded run's pinned historical inputs and recorded output (read-only).

    Used by ``pipe.test(cx, from_run=run_id)`` and
    ``cruxible pipeline test <target> --from-run <RUN-ID>`` to evaluate a candidate
    pipeline locally against immutable historical material.
    """
    with previewing():
        return _playbill_procedure_run_replay_inputs_readonly(
            instance, run_id=run_id, access=access
        )


def _playbill_procedure_run_replay_inputs_readonly(
    instance: PlaybillInstance,
    *,
    run_id: str,
    access: BodyAccessContext,
) -> ProcedureRunReplayInputs:
    bundle = _load_historical_run_bundle(instance, run_id=run_id, access=access)
    admission = bundle.admission
    if bundle.missing_input_nodes:
        first_reason = next(iter(bundle.missing_input_nodes.values()))
        raise _unavailable_material_error(run_id, first_reason)
    meta = (
        bundle.definition.annotations.get("cruxible_pipeline_v1")
        if isinstance(bundle.definition.annotations, Mapping)
        else None
    )
    obs_fields: set[str] = {"cruxible_observed_at"}
    if isinstance(meta, Mapping) and isinstance(meta.get("observed_at_field"), str):
        obs_fields.add(str(meta["observed_at_field"]))
    optional_files: set[str] = set()
    if isinstance(meta, Mapping) and isinstance(meta.get("optional_files"), (list, tuple)):
        optional_files.update(str(item) for item in meta["optional_files"])
    direct_input_map: dict[str, str] = {}
    if isinstance(meta, Mapping) and isinstance(meta.get("direct_capture_inputs"), Mapping):
        for proc_param, declared_name in meta["direct_capture_inputs"].items():
            if isinstance(proc_param, str) and isinstance(declared_name, str):
                direct_input_map[proc_param] = declared_name
    is_multi_step = isinstance(meta, Mapping) and bool(meta.get("steps"))

    # Collect ONLY declared pipeline input values (never parameter aliases or internal
    # cruxible_observed_at bindings).
    derive_aliases = {node.as_ for node in bundle.derive_nodes}
    extracted_inputs: dict[str, ProcedureRunReplayInputValue] = {}

    def _classify_resolved_input(
        val: Any,
        *,
        is_capture_slot: bool,
        is_list_capture_slot: bool,
    ) -> ProcedureRunReplayInputValue:
        if val is None and is_capture_slot:
            return ProcedureRunReplayInputValue(kind="file", file=None, absent=True)
        if is_list_capture_slot and isinstance(val, list):
            files = tuple(
                _capture_to_replay_file(bundle.historical_captures[d])
                for d in val
                if isinstance(d, str) and d in bundle.historical_captures
            )
            return ProcedureRunReplayInputValue(kind="files", files=files)
        if isinstance(val, str) and val in bundle.historical_captures:
            return ProcedureRunReplayInputValue(
                kind="file",
                file=_capture_to_replay_file(bundle.historical_captures[val]),
            )
        if (
            isinstance(val, list)
            and val
            and all(isinstance(d, str) and d in bundle.historical_captures for d in val)
        ):
            return ProcedureRunReplayInputValue(
                kind="files",
                files=tuple(_capture_to_replay_file(bundle.historical_captures[d]) for d in val),
            )
        return ProcedureRunReplayInputValue(kind="state", value=val)

    def _extract_optional_file(inp_name: str, out_map: Mapping[str, Any]) -> None:
        if "captures" in out_map:
            raw_caps = out_map.get("captures")
            if isinstance(raw_caps, list):
                if len(raw_caps) == 0:
                    extracted_inputs[inp_name] = ProcedureRunReplayInputValue(
                        kind="file", file=None, absent=True
                    )
                    return
                if len(raw_caps) == 1:
                    extracted_inputs[inp_name] = _classify_resolved_input(
                        raw_caps[0],
                        is_capture_slot=True,
                        is_list_capture_slot=False,
                    )
                    return
                raise _unavailable_material_error(
                    run_id,
                    f"optional file input {inp_name!r} matched {len(raw_caps)} files.",
                )
        if "capture" not in out_map:
            raise _unavailable_material_error(
                run_id,
                f"optional file input {inp_name!r} has no verified historical acquisition record.",
            )
        extracted_inputs[inp_name] = _classify_resolved_input(
            out_map["capture"],
            is_capture_slot=True,
            is_list_capture_slot=False,
        )

    # First derive inputs directly from input nodes by canonical pipeline prefix conventions:
    # fetch_<name>, source_<name>, read_<name>
    for node in bundle.definition.nodes:
        if isinstance(node, ReadNode):
            if node.reads_source:
                if node.as_.startswith("fetch_"):
                    inp_name = node.as_[len("fetch_") :]
                elif node.as_.startswith("source_"):
                    inp_name = node.as_[len("source_") :]
                else:
                    inp_name = node.as_
                out_map = bundle.input_node_outputs.get(node.as_)
                if not isinstance(out_map, Mapping) or "capture" not in out_map:
                    raise _unavailable_material_error(
                        run_id,
                        f"governed source input {inp_name!r} has no verified historical capture.",
                    )
                extracted_inputs[inp_name] = _classify_resolved_input(
                    out_map["capture"],
                    is_capture_slot=True,
                    is_list_capture_slot=False,
                )
            elif node.as_.startswith("read_"):
                inp_name = node.as_[len("read_") :]
                state_val = bundle.input_node_outputs.get(node.as_)
                if node.reads_claims:
                    extracted_inputs[inp_name] = ProcedureRunReplayInputValue(
                        kind="state", value=state_val
                    )
                elif isinstance(state_val, Mapping) and "rows" in state_val:
                    extracted_inputs[inp_name] = ProcedureRunReplayInputValue(
                        kind="state", value=state_val["rows"]
                    )
                else:
                    extracted_inputs[inp_name] = ProcedureRunReplayInputValue(
                        kind="state", value=state_val
                    )
        elif isinstance(node, CallNode) and node.as_ not in derive_aliases:
            if node.as_.startswith("fetch_") or node.as_.startswith("source_"):
                inp_name = (
                    node.as_[len("fetch_") :]
                    if node.as_.startswith("fetch_")
                    else node.as_[len("source_") :]
                )
                out_map = bundle.input_node_outputs.get(node.as_)
                if not isinstance(out_map, Mapping):
                    raise _unavailable_material_error(
                        run_id,
                        f"historical input {inp_name!r} ({node.node_id!r}) was not acquired.",
                    )
                if inp_name in optional_files:
                    _extract_optional_file(inp_name, out_map)
                elif node.slot == "read_files" or "captures" in out_map:
                    if "captures" not in out_map or not isinstance(out_map["captures"], list):
                        raise _unavailable_material_error(
                            run_id,
                            f"historical glob input {inp_name!r} ({node.node_id!r}) has no "
                            "verified acquisition manifest.",
                        )
                    extracted_inputs[inp_name] = _classify_resolved_input(
                        out_map["captures"],
                        is_capture_slot=True,
                        is_list_capture_slot=True,
                    )
                else:
                    if "capture" not in out_map:
                        raise _unavailable_material_error(
                            run_id,
                            f"historical file input {inp_name!r} ({node.node_id!r}) has no "
                            "verified capture.",
                        )
                    extracted_inputs[inp_name] = _classify_resolved_input(
                        out_map["capture"],
                        is_capture_slot=True,
                        is_list_capture_slot=False,
                    )
        else:
            node_as = getattr(node, "as_", None)
            if isinstance(node_as, str) and node_as.startswith("source_"):
                inp_name = node_as[len("source_") :]
                out_map = bundle.input_node_outputs.get(node_as)
                if isinstance(out_map, Mapping) and "capture" in out_map:
                    extracted_inputs[inp_name] = _classify_resolved_input(
                        out_map["capture"],
                        is_capture_slot=True,
                        is_list_capture_slot=False,
                    )

    # Also capture ONLY direct top-level $input.<name> bindings, mapped back to their
    # declared pipeline input name (never reducer parameter aliases or cruxible_observed_at).
    for dnode in bundle.derive_nodes:
        if not isinstance(dnode.input, Mapping):
            continue
        for param_name, expr in dnode.input.items():
            if not (isinstance(expr, str) and expr.startswith("$input.")):
                continue
            input_key = expr[len("$input.") :].split(".", 1)[0]
            if not input_key or input_key in obs_fields:
                continue
            if input_key in direct_input_map:
                declared_key = direct_input_map[input_key]
            elif (
                not is_multi_step
                and dnode.node_id == "reduce"
                and isinstance(param_name, str)
                and param_name not in obs_fields
            ):
                declared_key = param_name
            else:
                declared_key = input_key
            if declared_key in obs_fields or declared_key in extracted_inputs:
                continue
            try:
                resolved = normalize_canonical(
                    _resolve_template(
                        f"$input.{input_key}",
                        input_payload=normalize_canonical(admission.invocation_input),
                        parameters=normalize_canonical(admission.parameters),
                        outputs=bundle.input_node_outputs,
                    )
                )
            except Exception:
                continue
            extracted_inputs[declared_key] = _classify_resolved_input(
                resolved,
                is_capture_slot=(
                    isinstance(resolved, str) and resolved in bundle.historical_captures
                ),
                is_list_capture_slot=False,
            )

    return ProcedureRunReplayInputs(
        run_id=run_id,
        procedure_name=admission.procedure_identity.name,
        bound_coordinate=admission.bound_coordinate,
        evaluation_time=admission.occurrence_evaluation_time,
        inputs=extracted_inputs,
        recorded=bundle.recorded_output,
        recorded_holds=list(bundle.recorded_holds),
        recorded_refusal=bundle.recorded_refusal,
        step_outputs=dict(bundle.recorded_step_docs),
    )


__all__ = [
    "service_playbill_procedure_run_replay_inputs",
    "service_replay_playbill_procedure_run",
]
