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
    CaptureEnvelopeAny,
    ProviderResultToExternalCapture,
    parse_capture_envelope,
)
from cruxible_client.contracts.errors import CasError, ReadRefusalError
from cruxible_client.contracts.procedure_replay import (
    ProcedureRunReplayFileCapture,
    ProcedureRunReplayInputs,
    ProcedureRunReplayInputValue,
    ProcedureRunReplayRefusal,
    ProcedureRunReplayResult,
)
from cruxible_client.contracts.procedures.models import (
    CallNode,
    ProcedureDefinition,
    ReadNode,
)
from cruxible_client.contracts.provider_execution import (
    ProviderExternalOccurrencePlan,
    ProviderInvocationCompleted,
)
from cruxible_client.contracts.source_references import (
    CasSourceReference,
    ExternalSourceReference,
)
from cruxible_client.contracts.temporal import format_datetime
from cruxible_core.errors import CoreError
from cruxible_core.exhaust.payloads import UnavailablePayload, read_payload, read_payload_bytes
from cruxible_core.procedures.execution import (
    AcceptedStateRunInput,
    ProcedureAdmissionBoundPayload,
    ProcedureRunAdmission,
    StateTapMaterialV2,
    StateTapMaterialV3,
    _resolve_template,
    acquisition_member_chunks,
    parse_admission_payload,
    run_value_digest,
)
from cruxible_core.procedures.input_planes import AcceptedStateRunInputV2
from cruxible_core.providers.provider_local_runtime import (
    ProviderLocalRuntimeRefused,
    ProviderSpawnDeadline,
)
from cruxible_core.providers.provider_outcomes import (
    map_provider_envelope,
    map_provider_refusal,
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
from cruxible_core.service.procedures.procedure_runs import ProviderRuntimeOperatorProtocol
from cruxible_core.storage.cas import BodyAccessContext, ContentAddressedBodyStore

_INTERNAL_ACCESS = BodyAccessContext(principal_id="cruxible-replay", can_read_body=True)
_LIST_FIELD_RE = re.compile(r"^(?P<field>[A-Za-z_][A-Za-z0-9_]*)\[(?P<index>\d+)\]$")
_DEFAULT_REPLAY_WALL_CLOCK_SECONDS = 30.0


@dataclass(frozen=True)
class _VerifiedHistoricalCapture:
    capture_digest: str
    envelope: CaptureEnvelopeAny
    body: bytes


@dataclass(frozen=True)
class _HistoricalRunBundle:
    run_id: str
    admission: ProcedureRunAdmission
    bound_payload: ProcedureAdmissionBoundPayload
    definition: ProcedureDefinition
    occurrences_by_node: dict[str, ProviderExternalOccurrencePlan]
    historical_captures: dict[str, _VerifiedHistoricalCapture]
    # node.as_ -> historical output dict (state taps & source/file acquisitions)
    input_node_outputs: dict[str, CanonicalValue]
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


def _read_and_verify_cas_bytes(
    bodies: ContentAddressedBodyStore,
    digest: str,
    *,
    run_id: str,
    label: str,
) -> bytes:
    try:
        raw = bytes(bodies.read(digest, access=_INTERNAL_ACCESS))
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
) -> list[tuple[str, str, str, tuple[str, ...]]]:
    """Return ``(node_id, field, disposition, selected_capture_digests)`` rows."""
    out: list[tuple[str, str, str, tuple[str, ...]]] = []
    node_id = str(payload.get("node_id") or "")
    if payload.get("tag") == "playbill-procedure-source-acquisition-v2":
        try:
            chunks = acquisition_member_chunks(
                payload, lambda d: bodies.read(str(d), access=_INTERNAL_ACCESS)
            )
        except Exception as exc:
            raise _unavailable_material_error(
                run_id, f"historical source acquisition chunk is unavailable: {exc}."
            ) from exc
        for chunk_digest in chunks or ():
            raw = read_payload_bytes(bodies, str(chunk_digest), access=_INTERNAL_ACCESS)
            if isinstance(raw, UnavailablePayload):
                raise _unavailable_material_error(
                    run_id,
                    f"historical source acquisition chunk ({chunk_digest}) is unavailable.",
                )
            body = json.loads(raw)
            members = body.get("members") if isinstance(body, Mapping) else None
            if not isinstance(members, list):
                continue
            for member in members:
                if not isinstance(member, Mapping):
                    continue
                field = str(member.get("field") or "")
                decision = member.get("decision")
                if not isinstance(decision, Mapping):
                    continue
                disp = str(decision.get("disposition") or "")
                sel = tuple(str(d) for d in (decision.get("selected_capture_digests") or ()))
                out.append((node_id, field, disp, sel))
        return out

    field = str(payload.get("field") or "")
    decision = payload.get("decision")
    if isinstance(decision, Mapping):
        disp = str(decision.get("disposition") or "")
        sel = tuple(str(d) for d in (decision.get("selected_capture_digests") or ()))
        out.append((node_id, field, disp, sel))
    return out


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
    # node_id -> list of fields seen with 0 items (e.g. empty glob)
    node_seen_list_fields: dict[str, set[str]] = {}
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
            entries = _extract_source_acquisition_entries(bodies, raw_payload, run_id=run_id)
            for nid, field, disp, sel in entries:
                m = _LIST_FIELD_RE.match(field)
                if m is not None:
                    base_field = m.group("field")
                    idx = int(m.group("index"))
                    node_seen_list_fields.setdefault(nid, set()).add(base_field)
                    if disp == "selected" and sel:
                        node_list_captures.setdefault(nid, {}).setdefault(base_field, {})[idx] = (
                            sel[0]
                        )
                        all_capture_digests.add(sel[0])
                elif disp == "selected" and sel:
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
                m = _LIST_FIELD_RE.match(field)
                if m is not None:
                    base_field = m.group("field")
                    idx = int(m.group("index"))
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
                    )
                )
        elif kind == "attempt_finalized":
            final_payload = raw_payload

    if bound_payload is None:
        raise _unavailable_material_error(run_id, "run has no admission_bound record.")

    admission = bound_payload.admission

    # Collect any direct Capture digests passed in invocation_input
    if isinstance(admission.invocation_input, Mapping):
        for v in admission.invocation_input.values():
            if isinstance(v, str) and v.startswith("sha256:"):
                all_capture_digests.add(v)

    # 1. C14 evidence access check (FAIL-CLOSED)
    consumed_caps, known = run_consumed_captures(instance, run_id)
    all_capture_digests.update(consumed_caps)
    if run_values_withheld(instance, run_id, access, consumed=(consumed_caps, known)) is not None:
        raise _restricted_evidence_error(run_id)
    bound_internal = instance.resolve_accepted_coordinate(
        **admission.bound_coordinate.model_dump(mode="python", exclude={"tag"})
    )
    if all_capture_digests and not access.can_read_restricted:
        _, notice = capture_access_resolver(instance, coordinate=bound_internal).withheld(
            tuple(sorted(all_capture_digests)), access
        )
        if notice is not None:
            raise _restricted_evidence_error(run_id)

    # 2. Load the pinned historical Procedure definition at bound_coordinate
    with instance.bind_accepted_projection(bound_internal) as projection:
        accepted_proc = projection.typed.source(admission.procedure_identity.qualified)
    definition = getattr(accepted_proc, "definition", None)
    if not isinstance(definition, ProcedureDefinition):
        raise _unavailable_material_error(
            run_id,
            f"historical Procedure {admission.procedure_identity.qualified!r} could not be loaded "
            f"at {admission.bound_coordinate.git_oid}.",
        )

    # Map CallNode occurrences by node_id
    occurrences_by_node: dict[str, ProviderExternalOccurrencePlan] = {}
    if bound_payload.acquisition_plan is not None:
        for occ in bound_payload.acquisition_plan.external_occurrences:
            # occurrence_path is either "<node_id>" or nested path ending in node_id
            occurrences_by_node[occ.node_id] = occ

    # 3. Verify & restore EVERY historical accepted-state input strictly from retained CAS material
    input_node_outputs: dict[str, CanonicalValue] = {}
    for state_input in admission.accepted_state_inputs:
        input_node_outputs[state_input.input_name] = _read_retained_state_value(
            bodies, state_input, run_id=run_id
        )

    # 4. Identify pure Derive CallNodes vs external/source acquisition nodes
    derive_nodes: list[CallNode] = []
    input_capture_digests: set[str] = set()
    derive_capture_digests: dict[str, str] = {}

    for node in definition.nodes:
        if isinstance(node, ReadNode):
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
                red_digest = produced_by_node.get(node.node_id, {}).get("reduced")
                if red_digest is not None:
                    derive_capture_digests[node.node_id] = red_digest
                continue

            # File / source / external acquisition CallNode: restore its historical Capture(s)
            out_map: dict[str, Any] = {}
            node_lists = node_list_captures.get(node.node_id, {})
            node_singles = node_single_captures.get(node.node_id, {})
            # Preserve declared capture field names (including empty globs & absent optionals)
            for cap_field in node.captures:
                if cap_field in node_lists or cap_field in node_seen_list_fields.get(
                    node.node_id, ()
                ):
                    idx_map = node_lists.get(cap_field, {})
                    ordered = [idx_map[i] for i in sorted(idx_map)]
                    out_map[cap_field] = ordered
                    input_capture_digests.update(ordered)
                elif cap_field in node_singles:
                    val = node_singles[cap_field]
                    out_map[cap_field] = val
                    if isinstance(val, str):
                        input_capture_digests.add(val)
                elif node.slot == "read_files":
                    out_map[cap_field] = []
                else:
                    out_map[cap_field] = None
            input_node_outputs[node.as_] = normalize_canonical(out_map)
        else:
            # SourceNode or other capture-producing node
            node_id = getattr(node, "node_id", None)
            node_as = getattr(node, "as_", None)
            if isinstance(node_id, str) and isinstance(node_as, str):
                singles = node_single_captures.get(node_id)
                if singles:
                    out_map = dict(singles)
                    for val in singles.values():
                        if isinstance(val, str):
                            input_capture_digests.add(val)
                    input_node_outputs[node_as] = normalize_canonical(out_map)

    if isinstance(admission.invocation_input, Mapping):
        for v in admission.invocation_input.values():
            if isinstance(v, str) and v.startswith("sha256:"):
                input_capture_digests.add(v)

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
            raise _unavailable_material_error(
                run_id, f"historical derived output ({nid}) is not valid JSON: {exc}."
            ) from exc

    # Extract recorded refusal if the run ended in node_refused
    recorded_refusal: ProcedureRunReplayRefusal | None = None
    if isinstance(final_payload, Mapping):
        raw_status = final_payload.get("status")
        if raw_status in ("refused", "budget_exhausted"):
            term = final_payload.get("terminal")
            if isinstance(term, Mapping):
                code = str(term.get("code") or raw_status)
                msg = str(term.get("message") or code)
                term_nid = term.get("node_id")
                recorded_refusal = ProcedureRunReplayRefusal(
                    code=code,
                    message=msg,
                    node_id=str(term_nid) if isinstance(term_nid, str) else None,
                )
            elif completed_refusals:
                recorded_refusal = completed_refusals[-1]
    elif completed_refusals:
        recorded_refusal = completed_refusals[-1]

    recorded_output, recorded_holds = _merge_terminal_step_outputs(
        definition, derive_nodes, recorded_step_docs
    )

    provider_pins = tuple(pin for pin in admission.full_pins if pin.target.kind == "Provider")

    return _HistoricalRunBundle(
        run_id=run_id,
        admission=admission,
        bound_payload=bound_payload,
        definition=definition,
        occurrences_by_node=occurrences_by_node,
        historical_captures=historical_captures,
        input_node_outputs=input_node_outputs,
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
    historical_captures: Mapping[str, _VerifiedHistoricalCapture],
    in_memory_derived: Mapping[str, bytes],
    evaluation_time: Any,
) -> dict[str, Any]:
    """Replace Capture digest references in a Derive node's input dict with Provider wire dicts."""
    resolved: dict[str, Any] = {}
    for key, val in payload.items():
        if isinstance(val, str) and val in historical_captures:
            resolved[key] = _capture_to_provider_wire(historical_captures[val])
        elif isinstance(val, str) and val in in_memory_derived:
            resolved[key] = _in_memory_derived_wire(
                in_memory_derived[val], evaluation_time=evaluation_time
            )
        elif (
            isinstance(val, list)
            and val
            and all(
                isinstance(item, str) and (item in historical_captures or item in in_memory_derived)
                for item in val
            )
        ):
            resolved[key] = [
                _capture_to_provider_wire(historical_captures[item])
                if item in historical_captures
                else _in_memory_derived_wire(
                    in_memory_derived[item], evaluation_time=evaluation_time
                )
                for item in val
            ]
        else:
            resolved[key] = val
    return resolved


def service_replay_playbill_procedure_run(
    instance: PlaybillInstance,
    *,
    run_id: str,
    access: BodyAccessContext,
    operator: ProviderRuntimeOperatorProtocol,
) -> ProcedureRunReplayResult:
    """Re-execute a recorded run's pinned original Provider code on its historical inputs.

    Strictly read-only: writes zero records to the ledger, journal, CAS, or projections.
    """
    bundle = _load_historical_run_bundle(instance, run_id=run_id, access=access)
    admission = bundle.admission
    if not bundle.derive_nodes:
        raise _unavailable_material_error(
            run_id,
            f"Procedure {admission.procedure_identity.name!r} has no pure derive steps to replay.",
        )

    invoker = operator.invoker_for(
        instance,
        accepted_oid=admission.bound_coordinate.git_oid,
        pins=bundle.provider_pins,
    )

    replay_node_outputs: dict[str, CanonicalValue] = dict(bundle.input_node_outputs)
    in_memory_derived: dict[str, bytes] = {}
    replayed_step_docs: dict[str, Any] = {}
    provider_digests: dict[str, str] = {}
    replayed_refusal: ProcedureRunReplayRefusal | None = None

    for idx, node in enumerate(bundle.derive_nodes, start=1):
        occ = bundle.occurrences_by_node.get(node.node_id)
        if occ is None:
            raise _unavailable_material_error(
                run_id, f"missing pinned Provider occurrence plan for node {node.node_id!r}."
            )
        provider_digests[node.node_id] = occ.provider_artifact_digest

        raw_input = normalize_canonical(
            _resolve_template(
                node.input,
                input_payload=normalize_canonical(admission.invocation_input),
                parameters=normalize_canonical(admission.parameters),
                outputs=replay_node_outputs,
            )
        )
        if not isinstance(raw_input, Mapping):
            raise _unavailable_material_error(
                run_id, f"resolved input for node {node.node_id!r} is not an object."
            )
        provider_input = _dereference_replay_input(
            raw_input,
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
                "replay_ordinal": idx,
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
                    "accepted_coordinate": admission.accepted_coordinate.model_dump(mode="json"),
                    "occurrence_path": occ.occurrence_path,
                    "invocation_id": invocation_id,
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
                check_detail=lambda _code, _detail: None,
            )
        except ProviderLocalRuntimeRefused as exc:
            outcome = map_provider_refusal(exc.code, message=str(exc), detail=exc.details)
            driver_result = None
        except ProviderRuntimeWireError as exc:
            outcome = map_provider_refusal(exc.code, message=str(exc), detail={})
            driver_result = None

        if outcome.outcome_class != "ok" or driver_result is None:
            replayed_refusal = ProcedureRunReplayRefusal(
                code=outcome.code or "provider_execution_error",
                message=outcome.message or (outcome.code or "Provider replay refused."),
                node_id=node.node_id,
            )
            break

        out_payload = driver_result.envelope.output or {}
        reduced_wire = out_payload.get("reduced")
        encoded_body = (
            reduced_wire.get("content_base64") or reduced_wire.get("body_base64")
            if isinstance(reduced_wire, Mapping)
            else None
        )
        if isinstance(encoded_body, str):
            raw_body = base64.b64decode(encoded_body)
            decoded_doc = normalize_canonical(json.loads(raw_body))
            replayed_step_docs[node.node_id] = decoded_doc
            syn_digest = typed_digest(
                ArtifactDigest,
                "cruxible-replay-in-memory-derived-v1",
                {"node_id": node.node_id, "body_sha256": hashlib.sha256(raw_body).hexdigest()},
            ).tagged
            in_memory_derived[syn_digest] = raw_body
            replay_node_outputs[node.as_] = normalize_canonical({"reduced": syn_digest})
        else:
            replayed_step_docs[node.node_id] = normalize_canonical(out_payload)
            replay_node_outputs[node.as_] = normalize_canonical(out_payload)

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

    rec_ref_key = (bundle.recorded_refusal.code,) if bundle.recorded_refusal is not None else None
    rep_ref_key = (replayed_refusal.code,) if replayed_refusal is not None else None
    matched = (
        rec_ref_key == rep_ref_key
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
    bundle = _load_historical_run_bundle(instance, run_id=run_id, access=access)
    admission = bundle.admission
    meta = (
        bundle.definition.annotations.get("cruxible_pipeline_v1")
        if isinstance(bundle.definition.annotations, Mapping)
        else None
    )
    obs_field = (
        str(meta.get("observed_at_field"))
        if isinstance(meta, Mapping) and isinstance(meta.get("observed_at_field"), str)
        else None
    )

    # Collect top-level pipeline input values by examining how Derive nodes reference
    # non-derive input nodes (fetch_*, source_*, read_*, or $input.*).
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

    # First derive inputs directly from input nodes by canonical pipeline prefix conventions:
    # fetch_<name>, source_<name>, read_<name>
    for node in bundle.definition.nodes:
        if isinstance(node, ReadNode):
            if node.as_.startswith("read_"):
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
            if node.as_.startswith("fetch_"):
                inp_name = node.as_[len("fetch_") :]
                out_map = bundle.input_node_outputs.get(node.as_)
                if isinstance(out_map, Mapping):
                    if node.slot == "read_files" or "captures" in out_map:
                        extracted_inputs[inp_name] = _classify_resolved_input(
                            out_map.get("captures", []),
                            is_capture_slot=True,
                            is_list_capture_slot=True,
                        )
                    else:
                        extracted_inputs[inp_name] = _classify_resolved_input(
                            out_map.get("capture"),
                            is_capture_slot=True,
                            is_list_capture_slot=False,
                        )
        else:
            node_as = getattr(node, "as_", None)
            if isinstance(node_as, str) and node_as.startswith("source_"):
                inp_name = node_as[len("source_") :]
                out_map = bundle.input_node_outputs.get(node_as)
                if isinstance(out_map, Mapping):
                    extracted_inputs[inp_name] = _classify_resolved_input(
                        out_map.get("capture"),
                        is_capture_slot=True,
                        is_list_capture_slot=False,
                    )

    # Also capture any direct $input.* bindings referenced by derive nodes
    for dnode in bundle.derive_nodes:
        if not isinstance(dnode.input, Mapping):
            continue
        for param_name, expr in dnode.input.items():
            if param_name == obs_field or param_name in extracted_inputs:
                continue
            if isinstance(expr, str) and expr.startswith("$nodes."):
                parts = expr.split(".")
                if len(parts) >= 2 and parts[1] in derive_aliases:
                    continue
            try:
                resolved = normalize_canonical(
                    _resolve_template(
                        expr,
                        input_payload=normalize_canonical(admission.invocation_input),
                        parameters=normalize_canonical(admission.parameters),
                        outputs=bundle.input_node_outputs,
                    )
                )
            except Exception:
                continue
            extracted_inputs[str(param_name)] = _classify_resolved_input(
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
