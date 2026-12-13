"""Regression tests closing all 10 Wave 3 Adversarial Review #1 P1 findings.

Covers:
1. Recovered terminal egress on operational_failed retains GateOutcome & obligation linkage.
2. C14 restricted-run redaction recomputes GateOutcome and redacts next obligation repair.
3. Trigger-bound source_input verifies exact Source identity and snapshot body commitment.
4. Direct source_input (without source_id) persists and enforces max_age and origins.
5. Snapshot freshness uses immutable snapshot-version acceptance time and fails closed if missing.
6. Workspace source_input detects governed root/path revisions and refuses stale authored bindings.
7. Automatic rejected dispatch with no run remains review_required in next until resolved/retried.
8. Legacy pre-Wave-3 admitted records classify from retained runs and proposals.
9. O(delta) proposal reconciliation by proposal_id/watermark and O(1) tallies/indexed next queries.
10. O(1) source_capture_landings index for has_source_capture and latest_source_capture.
"""

from __future__ import annotations

import base64
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from cruxible_client.contracts import BodyRestricted, ProcedureRunState
from cruxible_client.contracts.artifacts import ArtifactIdentity
from cruxible_client.contracts.authoring.inputs import SourceInput
from cruxible_client.contracts.captures import CanonicalDuration
from cruxible_client.contracts.gate_outcome import gate_outcome_for_procedure_run
from cruxible_client.contracts.line_dispatch import LineDispatchRequest, LineEvaluateRequest
from cruxible_client.contracts.procedures.line_specs import line_identity_digest
from cruxible_client.contracts.procedures.results import (
    ProcedureNodeRefusal,
)
from cruxible_client.contracts.projection import AcceptedCoordinate
from cruxible_client.contracts.sources import (
    RemoteSourceSpec,
    SnapshotSourceSpec,
    SourceCaptureAdmissionRequest,
    WorkspaceSourceSpec,
    source_digest,
)
from cruxible_client.contracts.triggers import CaptureLandingSchedule
from cruxible_core.coverage.contracts import CoverageAccessProfile
from cruxible_core.errors import RequestRefusedError
from cruxible_core.exhaust.line_dispatch import LineDispatchStore
from cruxible_core.governance.actor_context import GovernedActorContext
from cruxible_core.runtime.playbill_manager import get_playbill_manager
from cruxible_core.service.discovery.next import NextRequest, service_playbill_next
from cruxible_core.service.discovery.runs import withhold_run_values
from cruxible_core.service.procedures.line_dispatch import (
    _obligation_from_run,
    line_attention,
    reconcile_line_obligations,
    service_dispatch_line,
    service_evaluate_line,
)
from cruxible_core.service.procedures.procedure_runs import (
    _accepted_capture_contracts,
    _journal,
    _stream,
    service_get_playbill_procedure_run,
)
from cruxible_core.service.procedures.resolution_contracts import TriggerCaptureRefused
from cruxible_core.service.procedures.source_inputs import (
    _snapshot_observed_at,
    bind_direct_input_captures,
    bind_governed_source_captures,
    direct_source_rules,
    governed_source_bindings,
    service_admit_source_capture,
)
from cruxible_core.service.proposals.proposal_egress import service_recover_proposal_egress
from cruxible_core.service.proposals.proposals import (
    service_withdraw_playbill_proposal,
)
from cruxible_core.storage.cas import BodyAccessContext
from tests.test_procedures.test_line_triggers import SELECTOR, line_world
from tests.test_procedures.test_procedure_proposal_delivery import (
    NOW as PROP_NOW,
)
from tests.test_procedures.test_procedure_proposal_delivery import (
    _admissions_for,
    _Crash,
    _crash_after,
    _proposal_refs,
    proposal_world,
    run_line,
)
from tests.test_procedures.test_procedure_run_surface import READ_TIME, _actor
from tests.test_procedures.test_trigger_capture_inputs import (
    NOW as TRIG_NOW,
)
from tests.test_procedures.test_trigger_capture_inputs import (
    RELATIVE_PATH as TRIG_RELATIVE_PATH,
)
from tests.test_procedures.test_trigger_capture_inputs import (
    _run as trig_run,
)
from tests.test_procedures.test_trigger_capture_inputs import (
    event_from,
)
from tests.test_procedures.test_trigger_capture_inputs import (
    world as trigger_world,
)
from tests.test_scale._counters import counting, trace_sqlite
from tests.test_server.test_playbill_sdk_demo_world import _approve_and_activate
from tests.test_server.test_provider_publish import (  # noqa: F401 (fixtures)
    _OfflineWheelhouse,
    offline_installer_http,
    offline_wheelhouse,
)
from tests.test_server.test_source_bridge_f64 import _publish_offline, _setup_world


def _sys_actor(instance: Any, *, now: datetime | None = None) -> GovernedActorContext:
    return GovernedActorContext(
        actor_type="system",
        actor_id="test-wave3-review1",
        org_id=instance.descriptor.instance_id,
        operation_id="wave3-review1",
        timestamp=now or datetime.now(UTC),
    )


def _submit_and_accept_source(
    http: Any,
    instance_id: str,
    reviewer: Any,
    cx: Any,
    *,
    source_id: str,
    spec: WorkspaceSourceSpec | SnapshotSourceSpec | RemoteSourceSpec,
    predecessor_digest: str | None = None,
) -> str:
    replace = predecessor_digest is not None
    with cx.tx(because=f"Accept Source:{source_id}.", accept="never") as tx:
        tx.add_definitions(
            SourceInput(
                kind="source",
                source_id=source_id,
                spec=spec,
                media_type="application/json",
                replace=replace,
            )
        )
    assert tx.receipt is not None and tx.receipt.proposal_id is not None, tx.receipt
    _approve_and_activate(http, instance_id, reviewer, tx.receipt.proposal_id)
    cx.refresh()
    inst = get_playbill_manager().get(instance_id)
    coord = inst.accepted_coordinate()
    with inst.bind_accepted_projection(coord) as proj:
        src = proj.typed.source(f"Source:{source_id}")
    assert src is not None
    return source_digest(src).tagged


def test_fix1_recovered_egress_preserved_in_gate_outcome_and_obligation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding #1: crash recovery finalizing operational_failed with a delivered proposal
    must retain proposal_id in GateOutcome and classify the Line obligation as proposal_open."""

    instance, _owner, root, line, _procedure = proposal_world(tmp_path)
    _crash_after(monkeypatch, after_submit=True)
    with pytest.raises(_Crash):
        run_line(instance, root, line)
    monkeypatch.undo()

    (ref,) = _proposal_refs(instance)
    (admission,) = _admissions_for(instance, ref)
    recovered = service_recover_proposal_egress(
        instance, recorded_at=PROP_NOW + timedelta(minutes=1)
    )
    ((run_id, disposition),) = recovered.items()
    assert disposition == "delivered"

    state = service_get_playbill_procedure_run(instance, run_id=run_id)
    assert state.status == "operational_failed"
    assert state.terminal_egress[0].proposal_id == admission.proposal_id
    assert state.gate_outcome is not None
    assert state.gate_outcome.status == "review_required"
    assert state.gate_outcome.cause == "proposal_pending"
    assert state.gate_outcome.proposal_id == admission.proposal_id
    assert state.gate_outcome.proposal_ids == (admission.proposal_id,)
    assert state.gate_outcome.retryable is False

    obl_state, obl_pid, _code, _repair, _coord, obl_outcome = _obligation_from_run(instance, state)
    assert obl_state == "proposal_open"
    assert obl_pid == admission.proposal_id
    assert obl_outcome is not None and obl_outcome.proposal_id == admission.proposal_id

    # Also verify a recovered settled egress classifies as settled with written_coordinate.
    settled_state = state.model_copy(
        update={
            "gate_outcome": None,
            "terminal_egress": (
                state.terminal_egress[0].model_copy(
                    update={
                        "settle_outcome": "settled",
                        "accepted_git_oid": "a" * 40,
                    }
                ),
            ),
        }
    )
    settled_outcome = gate_outcome_for_procedure_run(settled_state)
    assert settled_outcome is not None
    assert settled_outcome.status == "settled"
    assert settled_outcome.written_coordinate == "a" * 40
    assert settled_outcome.retryable is False


def test_fix2_restricted_run_redacts_gate_outcome_and_next_repair(tmp_path: Path) -> None:
    """Finding #2: restricted runs recompute GateOutcome from redacted fields and next
    redacts obligation repair text for readers without can_read_restricted."""

    instance, line, _accepted = line_world(tmp_path, CaptureLandingSchedule(event=SELECTOR))
    coord = AcceptedCoordinate.from_internal(instance.accepted_coordinate())
    secret_reason = "SECRET-TOKEN-98765 failed policy"
    secret_identity = "sec.advisory/secret-customer-42"
    secret_repair = "Remove SECRET-TOKEN-98765 from feed"
    unredacted = ProcedureRunState.model_validate(
        {
            "run_id": "run-restricted-demo",
            "procedure_identity": {"kind": "Procedure", "name": "demo.restricted"},
            "procedure_artifact_digest": "sha256:" + "1" * 64,
            "bound_coordinate": coord.model_dump(mode="json"),
            "head_at_admission": coord.model_dump(mode="json"),
            "lane": "current",
            "evaluation_time": READ_TIME.isoformat().replace("+00:00", "Z"),
            "status": "node_refused",
            "pending_inputs": [],
            "outcomes": [],
            "next_operation": {"kind": "terminal"},
            "terminal": ProcedureNodeRefusal(
                node_id="reduce",
                code="operation_refused",
                detail_code="ambiguous_waiver",
                message=secret_reason,
                details={
                    "reason": secret_reason,
                    "affected_identities": [secret_identity],
                    "repair": secret_repair,
                },
            ).model_dump(mode="json"),
        }
    )
    assert unredacted.gate_outcome is not None
    assert secret_reason in (unredacted.gate_outcome.message or "")
    assert secret_identity in unredacted.gate_outcome.affected_identities
    assert unredacted.gate_outcome.repair == secret_repair

    notice = BodyRestricted(provenance_unavailable=True)
    redacted = withhold_run_values(unredacted, notice)
    assert redacted.withheld == notice
    assert redacted.gate_outcome is not None
    assert "body_restricted" in (redacted.gate_outcome.message or "")
    assert secret_reason not in (redacted.gate_outcome.message or "")
    assert redacted.gate_outcome.affected_identities == ()
    assert secret_repair not in (redacted.gate_outcome.repair or "")

    # Even if a caller passes a precomputed unredacted gate_outcome alongside withheld,
    # ProcedureRunState validation forces recomputation from redacted fields.
    revalidated = ProcedureRunState.model_validate(
        {
            **redacted.model_dump(mode="json"),
            "gate_outcome": unredacted.gate_outcome.model_dump(mode="json"),
        }
    )
    assert revalidated.gate_outcome is not None
    assert secret_reason not in (revalidated.gate_outcome.message or "")
    assert revalidated.gate_outcome.affected_identities == ()
    assert secret_repair not in (revalidated.gate_outcome.repair or "")

    # Now verify next redacts obligation repair text when run_values_withheld triggers.
    lid = line_identity_digest(line.identity)
    actor = _actor(instance)
    store = LineDispatchStore(instance)
    with store.locked() as conn:
        store.append(
            conn,
            "pending",
            {
                "line": line.identity.qualified,
                "line_identity_digest": lid,
                "occurrence_epoch": line.occurrence_epoch,
                "occurrence": {
                    "occurrence_id": "occ-restricted-repair",
                    "eligible_at": READ_TIME.isoformat().replace("+00:00", "Z"),
                },
                "session_id": None,
                "trigger": "Trigger:restricted-demo",
            },
            actor=actor,
            now=READ_TIME,
        )
        store.append(
            conn,
            "admitted",
            {
                "line_id": lid,
                "epoch": line.occurrence_epoch,
                "occurrence_id": "occ-restricted-repair",
                "run_id": "run-restricted-missing-provenance",
                "obligation_state": "review_required",
                "gate_code": "ambiguous_waiver",
                "repair": secret_repair,
            },
            actor=actor,
            now=READ_TIME,
        )
    req = NextRequest(
        evaluation_time=READ_TIME + timedelta(seconds=5),
        access_profile=CoverageAccessProfile(
            profile_id="test", permitted_access_classes=("instance", "public")
        ),
        limit=50,
    )
    # Reader without can_read_restricted fails closed on unknown/restricted run provenance.
    restricted_next = service_playbill_next(
        instance,
        request=req,
        body_access=BodyAccessContext(
            principal_id="unprivileged-reader", can_read_body=True, can_read_restricted=False
        ),
    )
    pending_rows = [it for it in restricted_next.items if it.reason == "line_work_pending"]
    assert len(pending_rows) == 1
    occ_view = pending_rows[0].detail["oldest_obligations"][0]
    assert occ_view["repair"] == "details withheld (body_restricted)"
    assert secret_repair not in json.dumps(pending_rows[0].detail)

    # Reader WITH can_read_restricted sees the original repair.
    privileged_next = service_playbill_next(
        instance,
        request=req,
        body_access=BodyAccessContext(
            principal_id="privileged-reader", can_read_body=True, can_read_restricted=True
        ),
    )
    priv_rows = [it for it in privileged_next.items if it.reason == "line_work_pending"]
    assert priv_rows[0].detail["oldest_obligations"][0]["repair"] == secret_repair


@pytest.mark.executor_only
@pytest.mark.parametrize("offline_installer_http", [True], indirect=True)
def test_fix3_4_5_6_source_input_identity_direct_rules_snapshot_freshness_and_workspace_drift(
    offline_installer_http: tuple[Any, str, Any],  # noqa: F811
    offline_wheelhouse: _OfflineWheelhouse,  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Findings #3, #4, #5, #6 against real governed SourceRegistrations and pipelines."""

    http, _client, instance_id, reviewer, workspace, cx = _setup_world(
        offline_installer_http, tmp_path, monkeypatch
    )
    inst = get_playbill_manager().get(instance_id)
    now = datetime.now(UTC)

    # --- Setup Sources for #3, #4, #5, #6 ---
    # Two remote Sources sharing contract, logical label, and exact origin (#3)
    _submit_and_accept_source(
        http,
        instance_id,
        reviewer,
        cx,
        source_id="remote-a",
        spec=RemoteSourceSpec(uri="https://feeds.example.test/v1/feed.json"),
    )
    _submit_and_accept_source(
        http,
        instance_id,
        reviewer,
        cx,
        source_id="remote-b",
        spec=RemoteSourceSpec(uri="https://feeds.example.test/v1/feed.json"),
    )
    # Different-origin remote Source for #4
    _submit_and_accept_source(
        http,
        instance_id,
        reviewer,
        cx,
        source_id="remote-other",
        spec=RemoteSourceSpec(uri="https://other.example.test/v1/feed.json"),
    )
    # Snapshot Source for #3 and #5
    snap_bytes_v1 = json.dumps({"items": [{"slug": "SNAP-1", "status": "affected"}]}).encode()
    stored_v1 = inst.body_store().store(snap_bytes_v1)
    snap_digest_v1 = _submit_and_accept_source(
        http,
        instance_id,
        reviewer,
        cx,
        source_id="snap-a",
        spec=SnapshotSourceSpec(
            body_digest=stored_v1.digest, byte_length=len(snap_bytes_v1), label="v1"
        ),
    )
    # Workspace Source for #6
    (workspace / "feeds" / "v1.json").write_text('{"items":[]}', encoding="utf-8")
    (workspace / "feeds" / "v2.json").write_text('{"items":[]}', encoding="utf-8")
    ws_digest_v1 = _submit_and_accept_source(
        http,
        instance_id,
        reviewer,
        cx,
        source_id="ws-a",
        spec=WorkspaceSourceSpec(root="default", path="feeds/v1.json"),
    )

    reducer_file = tmp_path / "review1_reducer.py"
    reducer_file.write_text(
        "def reduce(feed):\n"
        "    doc = feed.json()\n"
        "    return {\n"
        "        'records': [\n"
        "            {'key': {'slug': item['slug']}, 'fields': {'status': item['status']}}\n"
        "            for item in doc.get('items', [])\n"
        "        ]\n"
        "    }\n",
        encoding="utf-8",
    )

    # Author pipelines for remote-a (#3), snap-a (#3/#5), ws-a (#6), and direct (#4).
    remote_pipe = cx.pipeline(
        "sec.p_remote_a",
        inputs=cx.source_input(
            "feed",
            source_id="remote-a",
            capture_contract="sec.raw_feed",
            logical_source="shared-label",
        ),
        outputs=cx.target("sec.advisory", fields=("status",), create="if_absent"),
        rationale="Author remote-a pipeline.",
    )
    with cx.tx(because="Author remote-a pipeline.", accept="never") as r_tx:
        r_tx.stage(remote_pipe)
    assert r_tx.receipt is not None and r_tx.receipt.proposal_id is not None
    _approve_and_activate(http, instance_id, reviewer, r_tx.receipt.proposal_id)
    cx.refresh()
    _publish_offline(remote_pipe, reducer_file, offline_wheelhouse, http, instance_id, reviewer)
    cx.refresh()

    snap_pipe = cx.pipeline(
        "sec.p_snap_a",
        inputs=cx.source_input(
            "feed",
            source_id="snap-a",
            capture_contract="sec.raw_feed",
            logical_source="snap-label",
            max_age="PT60S",
        ),
        outputs=cx.target("sec.advisory", fields=("status",), create="if_absent"),
        rationale="Author snap-a pipeline.",
    )
    with cx.tx(because="Author snap-a pipeline.", accept="never") as s_tx:
        s_tx.stage(snap_pipe)
    assert s_tx.receipt is not None and s_tx.receipt.proposal_id is not None
    _approve_and_activate(http, instance_id, reviewer, s_tx.receipt.proposal_id)
    cx.refresh()
    _publish_offline(snap_pipe, reducer_file, offline_wheelhouse, http, instance_id, reviewer)
    cx.refresh()

    ws_pipe = cx.pipeline(
        "sec.p_ws_a",
        inputs=cx.source_input(
            "feed",
            source_id="ws-a",
            capture_contract="sec.raw_feed",
            logical_source="ws-label",
        ),
        outputs=cx.target("sec.advisory", fields=("status",), create="if_absent"),
        rationale="Author ws-a pipeline.",
    )
    with cx.tx(because="Author ws-a pipeline.", accept="never") as w_tx:
        w_tx.stage(ws_pipe)
    assert w_tx.receipt is not None and w_tx.receipt.proposal_id is not None
    _approve_and_activate(http, instance_id, reviewer, w_tx.receipt.proposal_id)
    cx.refresh()
    _publish_offline(ws_pipe, reducer_file, offline_wheelhouse, http, instance_id, reviewer)
    cx.refresh()

    direct_pipe = cx.pipeline(
        "sec.p_direct",
        inputs=cx.source_input(
            "feed",
            capture_contract="sec.raw_feed",
            max_age="PT60S",
            origins=("https://feeds.example.test",),
        ),
        outputs=cx.target("sec.advisory", fields=("status",), create="if_absent"),
        rationale="Author direct source_input pipeline with max_age and origins.",
    )
    with cx.tx(because="Author direct source_input pipeline.", accept="never") as d_tx:
        d_tx.stage(direct_pipe)
    assert d_tx.receipt is not None and d_tx.receipt.proposal_id is not None
    _approve_and_activate(http, instance_id, reviewer, d_tx.receipt.proposal_id)
    cx.refresh()
    _publish_offline(direct_pipe, reducer_file, offline_wheelhouse, http, instance_id, reviewer)
    cx.refresh()

    # --- Finding #3: Trigger-bound source_input verifies bound source_id & snapshot commitment ---
    now = datetime.now(UTC)
    admit_b = service_admit_source_capture(
        inst,
        "remote-b",
        SourceCaptureAdmissionRequest(
            capture_contract="sec.raw_feed",
            logical_source="shared-label",
            content_base64=base64.b64encode(b'{"items":[]}').decode("ascii"),
            observed_at=now,
        ),
        actor_context=_sys_actor(inst, now=now),
        evaluation_time=now,
        can_read_restricted=True,
    )
    coord = inst.accepted_coordinate()
    from cruxible_core.procedures.acquisition import ProcedureCaptureMaterialV1
    from cruxible_core.procedures.execution import LandedCaptureRunMaterialV1
    from cruxible_core.procedures.input_planes import LandedCaptureRunInputV1
    from cruxible_core.service.procedures.procedure_runs import _accepted_procedure
    from cruxible_core.service.procedures.source_inputs import _read_verified_source_capture

    proc_remote_a = _accepted_procedure(
        inst, name="sec.p_remote_a", coordinate=coord, bind_references=True
    )
    contracts_ra = _accepted_capture_contracts(inst, coord, proc_remote_a.procedure.pins)
    env_b = _read_verified_source_capture(
        inst,
        cap_digest=admit_b.capture_digest,
        effective_max_bytes=4096,
        actor_context=_sys_actor(inst, now=now),
        can_read_restricted=True,
        source_id="remote-b",
    )
    spoofed_material = LandedCaptureRunMaterialV1(
        input=LandedCaptureRunInputV1(
            input_name="fetch_feed.capture",
            capture_digest=admit_b.capture_digest,
            capture_contract_digest=admit_b.capture_contract_digest,
            landing_cursor="procedure-event:spoof",
        ),
        material=ProcedureCaptureMaterialV1(
            capture_digest=admit_b.capture_digest,
            capture_contract_digest=admit_b.capture_contract_digest,
            envelope=env_b,
            value={"capture": admit_b.capture_digest},
            epistemic_grade="observed",
            provenance_grade="daemon-fetched",
        ),
    )
    with pytest.raises(TriggerCaptureRefused) as spoof_err:
        bind_governed_source_captures(
            inst,
            procedure=proc_remote_a,
            coordinate=coord,
            contracts=contracts_ra,
            rules=None,
            evaluation_time=now,
            max_bytes=4096,
            actor_context=_sys_actor(inst, now=now),
            already_bound={"fetch_feed.capture": spoofed_material},
        )
    assert spoof_err.value.refusal_code == "trigger_capture_forbidden"

    # Snapshot body commitment mismatch when snap-a is revised after trigger Capture landed (#3)
    admit_snap_v1 = service_admit_source_capture(
        inst,
        "snap-a",
        SourceCaptureAdmissionRequest(
            capture_contract="sec.raw_feed",
            logical_source="snap-label",
        ),
        actor_context=_sys_actor(inst, now=now),
        evaluation_time=now,
        can_read_restricted=True,
    )
    env_snap_v1 = _read_verified_source_capture(
        inst,
        cap_digest=admit_snap_v1.capture_digest,
        effective_max_bytes=4096,
        actor_context=_sys_actor(inst, now=now),
        can_read_restricted=True,
        source_id="snap-a",
    )
    snap_bytes_v2 = json.dumps({"items": [{"slug": "SNAP-2", "status": "not_affected"}]}).encode()
    stored_v2 = inst.body_store().store(snap_bytes_v2)
    _submit_and_accept_source(
        http,
        instance_id,
        reviewer,
        cx,
        source_id="snap-a",
        spec=SnapshotSourceSpec(
            body_digest=stored_v2.digest, byte_length=len(snap_bytes_v2), label="v2"
        ),
        predecessor_digest=snap_digest_v1,
    )
    coord_after_snap = inst.accepted_coordinate()
    proc_snap_a = _accepted_procedure(
        inst, name="sec.p_snap_a", coordinate=coord_after_snap, bind_references=True
    )
    contracts_snap = _accepted_capture_contracts(inst, coord_after_snap, proc_snap_a.procedure.pins)
    stale_snap_mat = LandedCaptureRunMaterialV1(
        input=LandedCaptureRunInputV1(
            input_name="fetch_feed.capture",
            capture_digest=admit_snap_v1.capture_digest,
            capture_contract_digest=admit_snap_v1.capture_contract_digest,
            landing_cursor="procedure-event:snap-v1",
        ),
        material=ProcedureCaptureMaterialV1(
            capture_digest=admit_snap_v1.capture_digest,
            capture_contract_digest=admit_snap_v1.capture_contract_digest,
            envelope=env_snap_v1,
            value={"capture": admit_snap_v1.capture_digest},
            epistemic_grade="observed",
            provenance_grade="daemon-fetched",
        ),
    )
    with pytest.raises(TriggerCaptureRefused) as snap_mismatch_err:
        bind_governed_source_captures(
            inst,
            procedure=proc_snap_a,
            coordinate=coord_after_snap,
            contracts=contracts_snap,
            rules=None,
            evaluation_time=now + timedelta(seconds=1),
            max_bytes=4096,
            actor_context=_sys_actor(inst, now=now),
            already_bound={"fetch_feed.capture": stale_snap_mat},
        )
    assert snap_mismatch_err.value.refusal_code == "trigger_capture_forbidden"

    # --- Finding #4: Direct source_input enforces max_age and origins ---
    proc_direct = _accepted_procedure(
        inst, name="sec.p_direct", coordinate=coord_after_snap, bind_references=True
    )
    assert direct_source_rules(proc_direct) == {
        "feed": {"max_age": "PT60S", "origins": ["https://feeds.example.test"]}
    }
    contracts_direct = _accepted_capture_contracts(
        inst, coord_after_snap, proc_direct.procedure.pins
    )
    from cruxible_client.contracts.shapes import contract_ref_for_identity
    from cruxible_core.service.procedures.procedure_runs import accepted_contract_resolver

    in_contract = accepted_contract_resolver(inst, coord_after_snap)(
        contract_ref_for_identity(proc_direct.procedure.definition.contract_in.target)
    )
    assert in_contract is not None

    # Stale Capture (10 minutes old) against max_age="PT60S" -> trigger_capture_stale
    stale_cap = service_admit_source_capture(
        inst,
        "remote-a",
        SourceCaptureAdmissionRequest(
            capture_contract="sec.raw_feed",
            content_base64=base64.b64encode(b'{"items":[]}').decode("ascii"),
            observed_at=now - timedelta(minutes=10),
        ),
        actor_context=_sys_actor(inst, now=now),
        evaluation_time=now,
        can_read_restricted=True,
    )
    with pytest.raises(TriggerCaptureRefused) as stale_direct_err:
        bind_direct_input_captures(
            inst,
            in_contract=in_contract,
            invocation_input={"feed": stale_cap.capture_digest},
            coordinate=coord_after_snap,
            contracts=contracts_direct,
            evaluation_time=now,
            max_bytes=4096,
            actor_context=_sys_actor(inst, now=now),
            procedure=proc_direct,
        )
    assert stale_direct_err.value.refusal_code == "trigger_capture_stale"

    # Wrong origin Capture -> trigger_capture_forbidden
    wrong_origin_cap = service_admit_source_capture(
        inst,
        "remote-other",
        SourceCaptureAdmissionRequest(
            capture_contract="sec.raw_feed",
            content_base64=base64.b64encode(b'{"items":[]}').decode("ascii"),
            observed_at=now,
        ),
        actor_context=_sys_actor(inst, now=now),
        evaluation_time=now,
        can_read_restricted=True,
    )
    with pytest.raises(TriggerCaptureRefused) as origin_direct_err:
        bind_direct_input_captures(
            inst,
            in_contract=in_contract,
            invocation_input={"feed": wrong_origin_cap.capture_digest},
            coordinate=coord_after_snap,
            contracts=contracts_direct,
            evaluation_time=now,
            max_bytes=4096,
            actor_context=_sys_actor(inst, now=now),
            procedure=proc_direct,
        )
    assert origin_direct_err.value.refusal_code == "trigger_capture_forbidden"

    # End-to-end HTTP direct Procedure run with stale Capture must refuse before execution!
    eval_iso = now.isoformat().replace("+00:00", "Z")
    stale_run = _client.run_procedure(
        instance_id,
        "sec.p_direct",
        input={"feed": stale_cap.capture_digest},
        evaluation_time=eval_iso,
    )
    assert stale_run.status == "admission_refused"
    assert stale_run.gate_outcome is not None
    assert stale_run.gate_outcome.status == "review_required"
    assert stale_run.gate_outcome.code == "trigger_capture_stale"
    assert stale_run.gate_outcome.proposal_id is None

    # End-to-end HTTP direct Procedure run with wrong origin must refuse before execution!
    origin_run = _client.run_procedure(
        instance_id,
        "sec.p_direct",
        input={"feed": wrong_origin_cap.capture_digest},
        evaluation_time=eval_iso,
    )
    assert origin_run.status == "admission_refused"
    assert origin_run.gate_outcome is not None
    assert origin_run.gate_outcome.code == "trigger_capture_forbidden"

    # Fresh Capture from allowed origin succeeds!
    fresh_cap = service_admit_source_capture(
        inst,
        "remote-a",
        SourceCaptureAdmissionRequest(
            capture_contract="sec.raw_feed",
            content_base64=base64.b64encode(b'{"items":[]}').decode("ascii"),
            observed_at=now,
        ),
        actor_context=_sys_actor(inst, now=now),
        evaluation_time=now,
        can_read_restricted=True,
    )
    bound_direct = bind_direct_input_captures(
        inst,
        in_contract=in_contract,
        invocation_input={"feed": fresh_cap.capture_digest},
        coordinate=coord_after_snap,
        contracts=contracts_direct,
        evaluation_time=now + timedelta(seconds=5),
        max_bytes=4096,
        actor_context=_sys_actor(inst, now=now),
        procedure=proc_direct,
    )
    assert (
        len(bound_direct) == 1 and bound_direct[0].input.capture_digest == fresh_cap.capture_digest
    )

    # --- Finding #5: Snapshot freshness pinned to immutable version acceptance time ---
    with inst.bind_accepted_projection(coord_after_snap) as proj:
        snap_v2_obj = proj.typed.source("Source:snap-a")
    assert snap_v2_obj is not None
    snap_v2_digest = source_digest(snap_v2_obj).tagged
    snap_t0 = _snapshot_observed_at(
        inst, source=snap_v2_obj, src_digest=snap_v2_digest, coordinate=coord_after_snap
    )
    assert snap_t0 is not None

    # Accept an unrelated governed write later (revising ws-a, also needed for #6!)
    _submit_and_accept_source(
        http,
        instance_id,
        reviewer,
        cx,
        source_id="ws-a",
        spec=WorkspaceSourceSpec(root="default", path="feeds/v2.json"),
        predecessor_digest=ws_digest_v1,
    )
    coord_after_unrelated = inst.accepted_coordinate()
    assert coord_after_unrelated.git_oid != coord_after_snap.git_oid
    snap_t_after_unrelated = _snapshot_observed_at(
        inst,
        source=snap_v2_obj,
        src_digest=snap_v2_digest,
        coordinate=coord_after_unrelated,
    )
    assert snap_t_after_unrelated == snap_t0

    # Evaluating 5 minutes after snap_t0 with max_age="PT60S" MUST refuse as stale even after
    # an unrelated head commit!
    with pytest.raises(TriggerCaptureRefused) as snap_stale_err:
        bind_governed_source_captures(
            inst,
            procedure=proc_snap_a,
            coordinate=coord_after_unrelated,
            contracts=contracts_snap,
            rules=None,
            evaluation_time=snap_t0 + timedelta(minutes=5),
            max_bytes=4096,
            actor_context=_sys_actor(inst, now=snap_t0 + timedelta(minutes=5)),
        )
    assert snap_stale_err.value.refusal_code == "trigger_capture_stale"

    # Unavailable snapshot observation timestamp fails closed (never stamps evaluation_time)
    monkeypatch.setattr(
        "cruxible_core.service.procedures.source_inputs._snapshot_observed_at",
        lambda *_a, **_k: None,
    )
    with pytest.raises(RequestRefusedError) as admit_unavail_err:
        service_admit_source_capture(
            inst,
            "snap-a",
            SourceCaptureAdmissionRequest(capture_contract="sec.raw_feed"),
            actor_context=_sys_actor(inst, now=now),
            evaluation_time=now,
            can_read_restricted=True,
        )
    assert admit_unavail_err.value.error_code == "cruxible.source.observation_time_unavailable"
    with pytest.raises(TriggerCaptureRefused) as bind_unavail_err:
        bind_governed_source_captures(
            inst,
            procedure=proc_snap_a,
            coordinate=coord_after_unrelated,
            contracts=contracts_snap,
            rules=None,
            evaluation_time=snap_t0 + timedelta(seconds=5),
            max_bytes=4096,
            actor_context=_sys_actor(inst, now=snap_t0 + timedelta(seconds=5)),
        )
    assert bind_unavail_err.value.refusal_code == "trigger_capture_unavailable"
    monkeypatch.undo()

    # --- Finding #6: Workspace source_input refuses after governed path revision ---
    proc_ws = _accepted_procedure(
        inst, name="sec.p_ws_a", coordinate=coord_after_unrelated, bind_references=True
    )
    ws_bindings = governed_source_bindings(proc_ws)
    assert ws_bindings[0]["workspace_path"] == "feeds/v1.json"
    assert ws_bindings[0]["workspace_root"] == "default"
    contracts_ws = _accepted_capture_contracts(inst, coord_after_unrelated, proc_ws.procedure.pins)
    with pytest.raises(TriggerCaptureRefused) as ws_drift_err:
        bind_governed_source_captures(
            inst,
            procedure=proc_ws,
            coordinate=coord_after_unrelated,
            contracts=contracts_ws,
            rules=None,
            evaluation_time=now,
            max_bytes=4096,
            actor_context=_sys_actor(inst, now=now),
        )
    assert ws_drift_err.value.refusal_code == "trigger_capture_invalid"
    assert "feeds/v1.json" in str(ws_drift_err.value) and "feeds/v2.json" in str(ws_drift_err.value)


def test_fix7_rejected_dispatch_with_no_run_stays_review_required_until_resolved(
    tmp_path: Path,
) -> None:
    """Finding #7: automatic rejected dispatch with no run stays outstanding in next
    (review_required) with refusal code and repair until retried or explicitly resolved."""

    instance, root, line = trigger_world(tmp_path)
    actor = _actor(instance)
    first, _ = trig_run(instance, root, evaluation_time=TRIG_NOW)
    (root / TRIG_RELATIVE_PATH).write_text('{"severity":"low"}')
    trig_run(instance, root, evaluation_time=TRIG_NOW + timedelta(hours=1, minutes=50))
    now = TRIG_NOW + timedelta(hours=2)
    evaluated = service_evaluate_line(
        instance,
        line.identity.name,
        LineEvaluateRequest(since=TRIG_NOW, until=now),
        actor=actor,
        now=now,
    )
    first_id = next(
        o.occurrence_id for o in evaluated.occurrences if o.binding.event == event_from(first)
    )
    rejected = service_dispatch_line(
        instance,
        line.identity.name,
        LineDispatchRequest(limit=1),
        actor=actor,
        now=now,
        caller_rung=2,
    ).items[0]
    assert rejected.occurrence_id == first_id
    assert rejected.status == "rejected"
    assert rejected.run_id is None
    assert rejected.obligation_state == "review_required"
    assert rejected.gate_outcome is not None
    assert rejected.gate_outcome.status == "review_required"
    assert rejected.gate_outcome.code == "trigger_capture_stale"

    # Dispatching the remaining occurrence drains the fresh one without starving.
    second = service_dispatch_line(
        instance,
        line.identity.name,
        LineDispatchRequest(),
        actor=actor,
        now=now,
        caller_rung=2,
    ).items[0]
    assert second.status == "admitted" and second.occurrence_id != first_id

    # Rebuild SQLite from scratch and confirm the rejected obligation STILL surfaces in next!
    LineDispatchStore(instance).path.unlink()
    gaps, pending = line_attention(instance, now=now + timedelta(seconds=1))
    assert gaps == () and len(pending) == 1
    assert pending[0].review_required_count == 1
    assert pending[0].oldest_obligations[0].occurrence_id == first_id
    assert pending[0].oldest_obligations[0].code == "trigger_capture_stale"
    assert pending[0].oldest_obligations[0].repair is not None

    # Explicit reviewed disposition closes it cleanly.
    resolved = service_dispatch_line(
        instance,
        line.identity.name,
        LineDispatchRequest(
            occurrence_id=first_id,
            resolve=True,
            resolution_note="Stale capture superseded by later feed.",
        ),
        actor=actor,
        now=now + timedelta(seconds=2),
        caller_rung=2,
    )
    assert resolved.items[0].obligation_state == "reviewed"
    assert resolved.items[0].status == "rejected"
    assert line_attention(instance, now=now + timedelta(seconds=3)) == ((), ())


def test_fix8_legacy_pre_wave3_admitted_records_classify_on_rebuild(tmp_path: Path) -> None:
    """Finding #8: rebuilding SQLite over pre-Wave-3 admitted transitions lacking obligation_state
    classifies from retained runs and proposal state instead of defaulting to settled."""

    instance, _owner, root, line, _procedure = proposal_world(tmp_path)
    run_state = run_line(instance, root, line)
    assert run_state.run_id is not None
    assert run_state.terminal_egress[0].proposal_id is not None
    open_pid = run_state.terminal_egress[0].proposal_id

    lid = line_identity_digest(line.identity)
    actor = _actor(instance)
    store = LineDispatchStore(instance)
    t1 = PROP_NOW + timedelta(seconds=10)
    t2 = PROP_NOW + timedelta(seconds=20)
    with store.locked() as conn:
        for occ_id, occ_at, run_id in (
            ("occ-legacy-open-proposal", t1, run_state.run_id),
            ("occ-legacy-unverifiable", t2, "run-nonexistent-legacy"),
        ):
            store.append(
                conn,
                "pending",
                {
                    "line": line.identity.qualified,
                    "line_identity_digest": lid,
                    "occurrence_epoch": line.occurrence_epoch,
                    "occurrence": {
                        "occurrence_id": occ_id,
                        "eligible_at": occ_at.isoformat().replace("+00:00", "Z"),
                    },
                    "session_id": None,
                    "trigger": "Trigger:legacy",
                },
                actor=actor,
                now=occ_at,
            )
            # Pre-Wave-3 admitted transition: intentionally omits obligation_state!
            store.append(
                conn,
                "admitted",
                {
                    "line_id": lid,
                    "epoch": line.occurrence_epoch,
                    "occurrence_id": occ_id,
                    "run_id": run_id,
                },
                actor=actor,
                now=occ_at,
            )

    # Delete SQLite projection and rebuild from the retained journal.
    store.path.unlink()
    gaps, pending = line_attention(instance, now=t2 + timedelta(seconds=5))
    assert gaps == () and len(pending) == 1
    assert pending[0].proposal_open_count == 1
    assert pending[0].failed_count == 1
    by_occ = {item.occurrence_id: item for item in pending[0].oldest_obligations}
    assert by_occ["occ-legacy-open-proposal"].obligation_state == "proposal_open"
    assert by_occ["occ-legacy-open-proposal"].proposal_id == open_pid
    assert by_occ["occ-legacy-unverifiable"].obligation_state == "failed"


def test_fix9_indexed_tallies_query_plans_and_per_proposal_reconcile(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding #9: line_attention uses O(1) tallies and per-state partial indexes (no closed
    history scans), listening ticks skip unchanged proposals via watermark, and withdrawing a
    proposal reconciles only that proposal_id immediately."""

    instance, _owner, root, line, _procedure = proposal_world(tmp_path)
    run_state = run_line(instance, root, line)
    assert run_state.run_id is not None
    open_pid = run_state.terminal_egress[0].proposal_id
    assert open_pid is not None

    lid = line_identity_digest(line.identity)
    actor = _actor(instance)
    store = LineDispatchStore(instance)
    t0 = PROP_NOW + timedelta(seconds=5)
    with store.locked() as conn:
        store.append(
            conn,
            "pending",
            {
                "line": line.identity.qualified,
                "line_identity_digest": lid,
                "occurrence_epoch": line.occurrence_epoch,
                "occurrence": {
                    "occurrence_id": "occ-prop-1",
                    "eligible_at": t0.isoformat().replace("+00:00", "Z"),
                },
                "session_id": None,
                "trigger": "Trigger:p9",
            },
            actor=actor,
            now=t0,
        )
        store.append(
            conn,
            "admitted",
            {
                "line_id": lid,
                "epoch": line.occurrence_epoch,
                "occurrence_id": "occ-prop-1",
                "run_id": run_state.run_id,
                "obligation_state": "proposal_open",
                "proposal_id": open_pid,
                "gate_code": "proposal_pending",
                "repair": f"cruxible proposal review {open_pid}",
            },
            actor=actor,
            now=t0,
        )

        # Verify EXPLAIN QUERY PLAN for every partial-indexed query.
        for label, sql, params, expected_idx in (
            (
                "failed",
                "SELECT occurrence_id,eligible_at,run_id,gate_code,repair FROM pending "
                "INDEXED BY pending_state_failed WHERE line_id=? AND obligation_state='failed' "
                "ORDER BY eligible_at,occurrence_id LIMIT 10",
                (lid,),
                "pending_state_failed",
            ),
            (
                "review",
                "SELECT occurrence_id,eligible_at,run_id,gate_code,repair FROM pending "
                "INDEXED BY pending_state_review WHERE line_id=? "
                "AND obligation_state='review_required' "
                "ORDER BY eligible_at,occurrence_id LIMIT 10",
                (lid,),
                "pending_state_review",
            ),
            (
                "proposal_by_id",
                "SELECT line_id,epoch,occurrence_id,run_id FROM pending "
                "INDEXED BY pending_proposal_by_id WHERE obligation_state='proposal_open' "
                "AND proposal_id=?",
                (open_pid,),
                "pending_proposal_by_id",
            ),
        ):
            plan_rows = conn.execute(f"EXPLAIN QUERY PLAN {sql}", params).fetchall()
            plan_text = " ".join(str(row["detail"]) for row in plan_rows)
            assert expected_idx in plan_text, (label, plan_text)

    # First reconcile caches watermark; second reconcile with unchanged state does 0 proposal reads!
    assert reconcile_line_obligations(instance, lid, actor=actor, now=t0) == 0
    calls: list[str] = []
    import cruxible_core.service.procedures.line_dispatch as ld_mod

    orig_check = ld_mod._proposal_terminal_obligation
    monkeypatch.setattr(
        ld_mod,
        "_proposal_terminal_obligation",
        lambda inst, pid: (calls.append(pid), orig_check(inst, pid))[1],
    )
    assert (
        reconcile_line_obligations(instance, lid, actor=actor, now=t0 + timedelta(seconds=1)) == 0
    )
    assert calls == []
    monkeypatch.undo()

    # Withdrawing the proposal immediately reconciles ONLY open_pid via pending_proposal_by_id!
    service_withdraw_playbill_proposal(
        instance,
        proposal_id=open_pid,
        actor_id=actor.actor_id,
        reason="Superseded in test.",
        withdrawn_at=(t0 + timedelta(seconds=1)).isoformat().replace("+00:00", "Z"),
    )
    # Survives projection rebuild with ZERO subsequent reconcile_line_obligations call!
    store.path.unlink()
    assert line_attention(instance, now=t0 + timedelta(seconds=2)) == ((), ())


@pytest.mark.executor_only
@pytest.mark.parametrize("offline_installer_http", [True], indirect=True)
def test_fix10_source_capture_landings_o1_index_across_tenfold_observations(
    offline_installer_http: tuple[Any, str, Any],  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding #10: has_source_capture and latest_source_capture use source_capture_landings
    indexes in O(1) without backward paging or CAS reads across 10x unrelated observations."""

    http, _client, instance_id, reviewer, _workspace, cx = _setup_world(
        offline_installer_http, tmp_path, monkeypatch
    )
    inst = get_playbill_manager().get(instance_id)
    _submit_and_accept_source(
        http,
        instance_id,
        reviewer,
        cx,
        source_id="scale-remote",
        spec=RemoteSourceSpec(uri="https://feeds.example.test/v1/stream.json"),
    )
    t0 = datetime.now(UTC) - timedelta(hours=2)
    target = service_admit_source_capture(
        inst,
        "scale-remote",
        SourceCaptureAdmissionRequest(
            capture_contract="sec.raw_feed",
            logical_source="rare-logical",
            content_base64=base64.b64encode(b'{"rare":1}').decode("ascii"),
            observed_at=t0,
        ),
        actor_context=_sys_actor(inst, now=t0),
        evaluation_time=t0,
        can_read_restricted=True,
    )

    journal, _ = _journal(inst)
    stream = _stream(inst)
    bodies = inst.body_store()

    def _measure_queries(at_time: datetime) -> dict[str, int]:
        # Warm index projection first so we measure pure indexed lookup cost.
        assert journal.index.has_source_capture(
            stream, bodies=bodies, source_id="scale-remote", capture_digest=target.capture_digest
        )
        found = journal.index.latest_source_capture(
            stream,
            bodies=bodies,
            source_id="scale-remote",
            logical_source="rare-logical",
            contract_digest=target.capture_contract_digest,
            contract_identity="CaptureContract:sec.raw_feed",
            resolve_contract=lambda _d: "CaptureContract:sec.raw_feed",
            until=at_time,
        )
        assert found is not None and found[1] == target.capture_digest
        with counting(inst.root) as window:
            assert journal.index.has_source_capture(
                stream,
                bodies=bodies,
                source_id="scale-remote",
                capture_digest=target.capture_digest,
            )
            found2 = journal.index.latest_source_capture(
                stream,
                bodies=bodies,
                source_id="scale-remote",
                logical_source="rare-logical",
                contract_digest=target.capture_contract_digest,
                contract_identity="CaptureContract:sec.raw_feed",
                resolve_contract=lambda _d: "CaptureContract:sec.raw_feed",
                until=at_time,
            )
            assert found2 is not None and found2[1] == target.capture_digest
        return {
            "sql_statements": window.counts["sql_statements"],
            "sql_vm_steps": window.counts["sql_vm_steps"],
        }

    get_playbill_manager().consumer_runner.close()
    with trace_sqlite(inst.root):
        # Seed 10 unrelated observations in the SAME partition.
        for idx in range(10):
            ts = t0 + timedelta(seconds=idx + 1)
            service_admit_source_capture(
                inst,
                "scale-remote",
                SourceCaptureAdmissionRequest(
                    capture_contract="sec.raw_feed",
                    logical_source=f"other-logical-{idx}",
                    content_base64=base64.b64encode(f'{{"n":{idx}}}'.encode()).decode("ascii"),
                    observed_at=ts,
                ),
                actor_context=_sys_actor(inst, now=ts),
                evaluation_time=ts,
                can_read_restricted=True,
            )
        small = _measure_queries(t0 + timedelta(minutes=30))

        # Seed 90 more unrelated observations (10x total in partition source:scale-remote).
        for idx in range(10, 100):
            ts = t0 + timedelta(seconds=idx + 1)
            service_admit_source_capture(
                inst,
                "scale-remote",
                SourceCaptureAdmissionRequest(
                    capture_contract="sec.raw_feed",
                    logical_source=f"other-logical-{idx}",
                    content_base64=base64.b64encode(f'{{"n":{idx}}}'.encode()).decode("ascii"),
                    observed_at=ts,
                ),
                actor_context=_sys_actor(inst, now=ts),
                evaluation_time=ts,
                can_read_restricted=True,
            )
        large = _measure_queries(t0 + timedelta(minutes=30))

    assert large["sql_statements"] <= small["sql_statements"] + 2, (small, large)
    assert large["sql_vm_steps"] <= small["sql_vm_steps"] * 1.5 + 100, (small, large)


def test_recheck2_residuals_runbook_read_redaction_rejected_repair_reconcile_cursor_and_selector_index(  # noqa: E501
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Direct regression proof for Re-Check #2 residuals (#2, #7, #9, #10)."""

    from cruxible_client.contracts.artifacts import ArtifactNameRef
    from cruxible_client.contracts.runbooks import (
        LineTarget,
        RunbookRunResult,
        RunbookStepOutcome,
    )
    from cruxible_core.service.discovery.runbook_reads import recent_runbook_runs
    from cruxible_core.service.runbooks import record_runbook_run

    for sub in ("rb", "rej", "p9cursor", "j10"):
        (tmp_path / sub).mkdir()

    # --- Re-Check #2 Item #2: Retained Runbook runs redact per reader at read time ---
    instance, line, _accepted = line_world(tmp_path / "rb", CaptureLandingSchedule(event=SELECTOR))
    secret = "TOP-SECRET-RUNBOOK-LEAK"
    stored_rb = RunbookRunResult(
        run_id="rb-run-1",
        runbook="demo.rb",
        runbook_artifact_digest="sha256:" + "2" * 64,
        mode="manual",
        started_at=READ_TIME,
        finished_at=READ_TIME + timedelta(seconds=1),
        status="stopped",
        stop_reason="step_failed",
        stopped_at_step=1,
        steps=(
            RunbookStepOutcome(
                step=1,
                target=LineTarget(
                    line=ArtifactNameRef(
                        target=ArtifactIdentity(kind="Line", name=line.identity.name)
                    )
                ),
                run_id="run-restricted-missing-prov",
                run_status="node_refused",
                status="failed",
                code="ambiguous_waiver",
                message=f"Provider saw {secret}",
                affected_identities=(f"sec.advisory/{secret}",),
                repair=f"Fix {secret} in source",
            ),
        ),
    )
    record_runbook_run(instance, stored_rb)
    # Privileged reader sees canonical retained record.
    priv_runs, _ = recent_runbook_runs(
        instance,
        "demo.rb",
        limit=5,
        access=BodyAccessContext(principal_id="priv", can_read_body=True, can_read_restricted=True),
    )
    assert len(priv_runs) == 1
    assert secret in (priv_runs[0].steps[0].message or "")
    assert secret in (priv_runs[0].gate_outcome.message or "")
    # Unprivileged reader gets redacted step AND recomputed top-level gate_outcome!
    unpriv_runs, _ = recent_runbook_runs(
        instance,
        "demo.rb",
        limit=5,
        access=BodyAccessContext(
            principal_id="unpriv", can_read_body=True, can_read_restricted=False
        ),
    )
    assert len(unpriv_runs) == 1
    assert secret not in json.dumps(unpriv_runs[0].model_dump(mode="json"))
    assert unpriv_runs[0].steps[0].affected_identities == ()
    assert unpriv_runs[0].gate_outcome is not None
    assert "body_restricted" in (unpriv_runs[0].gate_outcome.message or "")

    # --- Re-Check #2 Item #7: Rejected missing-body dispatch persists concrete refusal.repair ---
    t_inst, t_root, t_line = trigger_world(tmp_path / "rej")
    t_actor = _actor(t_inst)
    first, _ = trig_run(t_inst, t_root, evaluation_time=TRIG_NOW)
    # Delete retained Capture body so dispatch rejects with concrete restore-and-retry repair.
    ev = event_from(first)
    from cruxible_core.service.procedures.resolution_contracts import read_capture_event

    _rec, ev_payload = read_capture_event(t_inst, t_line.trigger_event, ev, now=TRIG_NOW)
    bodies = t_inst.body_store()
    from cruxible_client.contracts.captures import parse_capture_envelope

    env = parse_capture_envelope(
        bodies.read(
            ev_payload["capture_digest"],
            access=BodyAccessContext(principal_id="test", can_read_body=True),
        )
    )
    bodies.erase(env.commitment.digest)
    service_evaluate_line(
        t_inst,
        t_line.identity.name,
        LineEvaluateRequest(since=TRIG_NOW, until=TRIG_NOW + timedelta(seconds=5)),
        actor=t_actor,
        now=TRIG_NOW + timedelta(seconds=5),
    )
    rej = service_dispatch_line(
        t_inst,
        t_line.identity.name,
        LineDispatchRequest(limit=1),
        actor=t_actor,
        now=TRIG_NOW + timedelta(seconds=5),
        caller_rung=2,
    ).items[0]
    assert rej.status == "rejected" and rej.refusal is not None
    assert rej.gate_outcome is not None and rej.gate_outcome.repair is not None
    assert rej.gate_outcome.repair != rej.detail
    assert rej.refusal.repair.hand_edit.required_change in rej.gate_outcome.repair
    # Rebuild SQLite and confirm concrete repair persists across journal replay!
    LineDispatchStore(t_inst).path.unlink()
    _gaps, pending_rej = line_attention(t_inst, now=TRIG_NOW + timedelta(seconds=6))
    assert pending_rej[0].oldest_obligations[0].repair == rej.gate_outcome.repair

    # --- Re-Check #2 Item #9: Unrelated head move fetches 0 rows from pending ---
    p_inst, p_owner, p_root, p_line, _p_proc = proposal_world(tmp_path / "p9cursor")
    p_run = run_line(p_inst, p_root, p_line)
    assert p_run.run_id is not None and p_run.terminal_egress[0].proposal_id is not None
    p_pid = p_run.terminal_egress[0].proposal_id
    p_lid = line_identity_digest(p_line.identity)
    p_actor = _actor(p_inst)
    p_store = LineDispatchStore(p_inst)
    p_t0 = PROP_NOW + timedelta(seconds=5)
    with p_store.locked() as conn:
        for idx in range(50):
            occ_id = f"occ-shared-{idx}"
            occ_at = p_t0 + timedelta(seconds=idx)
            p_store.append(
                conn,
                "pending",
                {
                    "line": p_line.identity.qualified,
                    "line_identity_digest": p_lid,
                    "occurrence_epoch": p_line.occurrence_epoch,
                    "occurrence": {
                        "occurrence_id": occ_id,
                        "eligible_at": occ_at.isoformat().replace("+00:00", "Z"),
                    },
                    "session_id": None,
                    "trigger": "Trigger:p9cursor",
                },
                actor=p_actor,
                now=occ_at,
            )
            p_store.append(
                conn,
                "admitted",
                {
                    "line_id": p_lid,
                    "epoch": p_line.occurrence_epoch,
                    "occurrence_id": occ_id,
                    "run_id": p_run.run_id,
                    "obligation_state": "proposal_open",
                    "proposal_id": p_pid,
                    "gate_code": "proposal_pending",
                    "repair": f"cruxible proposal review {p_pid}",
                },
                actor=p_actor,
                now=occ_at,
            )
    # Prime cursor once, then advance head with an unrelated accepted write (keeping p_pid open).
    assert reconcile_line_obligations(p_inst, p_lid, actor=p_actor, now=p_t0) == 0
    # Accept an unrelated proposal on p_inst to advance accepted_sequence while p_pid stays open.
    from cruxible_client.contracts.subject_kinds import render_subject_kind, subject_kind_path
    from tests.core_support._subject_kind_support import minted_subject_kind
    from tests.test_procedures.test_procedure_source_runs import _accept_more

    _accept_more(
        p_inst,
        p_owner,
        {
            subject_kind_path("demo.unrelated"): render_subject_kind(
                minted_subject_kind("demo.unrelated")
            )
        },
        name="unrelated-head-move",
    )
    import cruxible_core.service.procedures.line_dispatch as ld_mod

    checked: list[str] = []
    orig_check = ld_mod._proposal_terminal_obligation
    monkeypatch.setattr(
        ld_mod,
        "_proposal_terminal_obligation",
        lambda inst_arg, pid_arg: (checked.append(pid_arg), orig_check(inst_arg, pid_arg))[1],
    )
    assert (
        reconcile_line_obligations(p_inst, p_lid, actor=p_actor, now=p_t0 + timedelta(seconds=60))
        == 0
    )
    # Zero open-proposal checks performed for the 50 obligations sharing unchanged p_pid!
    assert checked == []
    monkeypatch.undo()

    # --- Re-Check #2 Item #10: capture_selectors_stream_record avoids scanning trailing records ---
    j_inst, _j_line, _j_acc = line_world(tmp_path / "j10", CaptureLandingSchedule(event=SELECTOR))
    journal, _ = _journal(j_inst)
    with journal.index.connection() as conn:
        plan_rows = conn.execute(
            "EXPLAIN QUERY PLAN "
            "SELECT record_id, contract_digest FROM capture_selectors "
            "INDEXED BY capture_selectors_stream_record "
            "WHERE stream_id=? AND record_id>? ORDER BY record_id LIMIT 1025",
            (1, 0),
        ).fetchall()
    plan_text = " ".join(str(row["detail"]) for row in plan_rows)
    assert "capture_selectors_stream_record" in plan_text
    assert "records" not in plan_text


@pytest.mark.executor_only
@pytest.mark.parametrize("offline_installer_http", [True], indirect=True)
def test_recheck2_items_5_and_6_snapshot_forged_observed_at_and_legacy_workspace_root_drift(
    offline_installer_http: tuple[Any, str, Any],  # noqa: F811
    offline_wheelhouse: _OfflineWheelhouse,  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression proof for Re-Check #2 items #5 (forged snapshot observed_at) and #6."""

    http, _client, instance_id, reviewer, workspace, cx = _setup_world(
        offline_installer_http, tmp_path, monkeypatch
    )
    inst = get_playbill_manager().get(instance_id)

    # --- Re-Check #2 Item #5: Snapshot refuses caller-forged newer observed_at ---
    snap_bytes = json.dumps({"items": []}).encode()
    stored = inst.body_store().store(snap_bytes)
    _submit_and_accept_source(
        http,
        instance_id,
        reviewer,
        cx,
        source_id="snap-forged",
        spec=SnapshotSourceSpec(body_digest=stored.digest, byte_length=len(snap_bytes), label="v1"),
    )
    future_eval = datetime.now(UTC) + timedelta(minutes=5)
    with pytest.raises(RequestRefusedError) as forged_err:
        service_admit_source_capture(
            inst,
            "snap-forged",
            SourceCaptureAdmissionRequest(
                capture_contract="sec.raw_feed",
                observed_at=future_eval,
                max_age=CanonicalDuration(microseconds=60_000_000),
            ),
            actor_context=_sys_actor(inst, now=future_eval),
            evaluation_time=future_eval,
            can_read_restricted=True,
        )
    assert forged_err.value.error_code == "cruxible.source.invalid_observed_at"

    # --- Re-Check #2 Item #6: Legacy workspace binding without workspace_root detects drift ---
    (workspace / "feeds" / "leg.json").write_text('{"items":[]}', encoding="utf-8")
    ws_digest = _submit_and_accept_source(
        http,
        instance_id,
        reviewer,
        cx,
        source_id="ws-legacy",
        spec=WorkspaceSourceSpec(root="default", path="feeds/leg.json"),
    )
    pipe = cx.pipeline(
        "sec.p_ws_legacy",
        inputs=cx.source_input(
            "feed",
            source_id="ws-legacy",
            capture_contract="sec.raw_feed",
            logical_source="ws-legacy",
            workspace="explicit-root",
        ),
        outputs=cx.target("sec.advisory", fields=("status",), create="if_absent"),
        rationale="Author workspace pipeline with explicit workspace selector.",
    )
    with cx.tx(because="Author workspace pipeline.", accept="never") as ws_tx:
        ws_tx.stage(pipe)
    assert ws_tx.receipt is not None and ws_tx.receipt.proposal_id is not None
    _approve_and_activate(http, instance_id, reviewer, ws_tx.receipt.proposal_id)
    cx.refresh()
    reducer_file = tmp_path / "leg_reducer.py"
    reducer_file.write_text("def reduce(feed):\n    return {'records': []}\n", encoding="utf-8")
    _publish_offline(pipe, reducer_file, offline_wheelhouse, http, instance_id, reviewer)
    cx.refresh()

    # Revise ONLY the governed root from "default" to "second" (keeping path="feeds/leg.json").
    _submit_and_accept_source(
        http,
        instance_id,
        reviewer,
        cx,
        source_id="ws-legacy",
        spec=WorkspaceSourceSpec(root="second", path="feeds/leg.json"),
        predecessor_digest=ws_digest,
    )
    coord = inst.accepted_coordinate()
    from cruxible_core.service.procedures.procedure_runs import _accepted_procedure

    proc = _accepted_procedure(inst, name="sec.p_ws_legacy", coordinate=coord, bind_references=True)
    # Strip workspace_root/workspace_path from annotations to simulate a pre-fix legacy Procedure!
    ann = dict(proc.procedure.definition.annotations)
    meta = dict(ann["cruxible_pipeline_v1"])
    legacy_bindings = [
        {k: v for k, v in b.items() if k not in {"workspace_root", "workspace_path"}}
        for b in meta["source_bindings"]
    ]
    meta["source_bindings"] = legacy_bindings
    ann["cruxible_pipeline_v1"] = meta
    legacy_proc = proc.model_copy(
        update={
            "procedure": proc.procedure.model_copy(
                update={
                    "definition": proc.procedure.definition.model_copy(update={"annotations": ann})
                }
            )
        }
    )
    contracts = _accepted_capture_contracts(inst, coord, legacy_proc.procedure.pins)
    with pytest.raises(TriggerCaptureRefused) as legacy_root_err:
        bind_governed_source_captures(
            inst,
            procedure=legacy_proc,
            coordinate=coord,
            contracts=contracts,
            rules=None,
            evaluation_time=datetime.now(UTC),
            max_bytes=4096,
            actor_context=_sys_actor(inst),
        )
    assert legacy_root_err.value.refusal_code == "trigger_capture_invalid"
    assert "default" in str(legacy_root_err.value) and "second" in str(legacy_root_err.value)
