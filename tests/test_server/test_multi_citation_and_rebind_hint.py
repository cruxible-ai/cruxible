"""End-to-end tests for multi-citation writes and cross-origin rebind repair hints (F2.3)."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from cruxible_client.authoring.sdk import Cruxible
from cruxible_client.contracts.captures import (
    capture_contract_digest,
    foreign_source_capture_contract,
    parse_capture_envelope,
)
from cruxible_client.contracts.claim_types import ClaimEvidenceFreshness, ClaimFreshnessDuration
from cruxible_client.contracts.claims import claim_path, parse_claim
from cruxible_client.contracts.errors import WriteRefusalError
from cruxible_client.contracts.policies import (
    ClaimEvidenceAdmissionPolicy,
    ClaimEvidenceAdmissionRule,
)
from cruxible_client.contracts.sources import default_workspace_source_id
from cruxible_client.contracts.write import CaptureEvidence, FileEvidence, SnapshotEvidence
from cruxible_client.transport.http import CruxibleClient
from cruxible_core.evidence.claim_reobservations import ClaimReobservationStore
from cruxible_core.runtime.playbill_manager import get_playbill_manager
from cruxible_core.service.evidence.evidence import service_evaluate_playbill_claim_verdict
from cruxible_core.storage.cas import BodyAccessContext
from tests.core_support._write_support import CLAIM_TYPES, KIND, SELF_SOURCE, seed_write_vocabulary


def _sdk(
    client: TestClient,
    instance_id: str,
    workspace: Path,
    *,
    clock: Callable[[], datetime] | None = None,
) -> Cruxible:
    transport = CruxibleClient(base_url="http://testserver")
    transport._client._client = client  # type: ignore[attr-defined]  # noqa: SLF001
    workspace.mkdir(parents=True, exist_ok=True)
    return Cruxible._from_client(  # noqa: SLF001
        transport,
        instance_id=instance_id,
        workspace=workspace,
        clock=clock or (lambda: datetime(2026, 9, 29, 12, tzinfo=UTC)),
    )


@pytest.fixture
def env(playbill_http: tuple[TestClient, str, Path], tmp_path: Path) -> tuple[Cruxible, str, Path]:
    client, instance_id, _key = playbill_http
    actor = client.get(f"/api/v1/{instance_id}/whoami").json()["actor_id"]
    instance = get_playbill_manager().get(instance_id)
    seed_write_vocabulary(instance, actor_id=actor)
    workspace = tmp_path / "workspace"
    cx = _sdk(client, instance_id, workspace)
    return cx, instance_id, workspace


def _claim_artifact(cx: Cruxible, instance_id: str, claim_id: str) -> Any:
    from cruxible_core.service.evidence.attachments import claim_with_active_attachments

    full_id = cx.get(claim_id).value.claim  # type: ignore[union-attr]
    instance = get_playbill_manager().get(instance_id)
    head = instance.accepted_coordinate()
    raw = instance.blob_at(head.git_oid, claim_path(full_id))
    assert raw is not None
    return claim_with_active_attachments(instance, head, parse_claim(raw, path=claim_path(full_id)))


def test_multi_citation_write_lands_all_independent_citations_end_to_end(
    env: tuple[Cruxible, str, Path],
) -> None:
    """Multiple independent primary citations in one write all land on the Claim and read back."""

    cx, instance_id, workspace = env
    spec_file = workspace / "spec.md"
    spec_file.write_text(
        "# Spec\n\n"
        "Rule 1: every package requires verification.\n"
        "Background paragraph.\n"
        "Line five: audit trail is mandatory.\n"
        "Line six: signoffs are archived.\n",
        encoding="utf-8",
    )
    notes_file = workspace / "notes.md"
    notes_file.write_text(
        "# Notes\n\nCorroborating observation in notes.\nSecond corroborating line.\n",
        encoding="utf-8",
    )
    snap_file = workspace / "snapshot.txt"
    snap_file.write_text("External advisory bulletin v1.\n", encoding="utf-8")

    # 1. Two citations on the SAME workspace file (from_anchor + from_lines) via cx.set.
    ev_anchor = FileEvidence.from_anchor("spec.md", "Rule 1: every package requires verification.")
    ev_lines = FileEvidence.from_lines("spec.md", 5, 6)
    out1 = cx.set(
        f"{KIND}/wi-1",
        "status",
        "ready",
        evidence=[ev_anchor, ev_lines],
        because="Backed by both anchor and line range in spec.md.",
    )
    assert out1.status == "accepted"
    claim_id = out1.changes[0].claim
    assert claim_id is not None

    claim = _claim_artifact(cx, instance_id, claim_id)
    assert len(claim.backing.citations) == 2
    assert len(claim.backing.capture_digests) == 2
    assert all(c.role == "evidence" and c.origin == "independent" for c in claim.backing.citations)

    # Readback via cx.get(..., detail="evidence") surfaces both citations.
    ev_card = cx.get(claim_id, detail="evidence").value
    assert len(ev_card.captures) == 2  # type: ignore[attr-defined]

    # 2. Idempotent restatement with the exact same two citations records both reobservations
    # without creating a new Git commit or proposal.
    instance = get_playbill_manager().get(instance_id)
    head_before = instance.accepted_coordinate().git_oid
    repeat = cx.set(
        f"{KIND}/wi-1",
        "status",
        "ready",
        evidence=[ev_anchor, ev_lines],
        because="Restated with the exact same two citations.",
    )
    assert repeat.status == "unchanged"
    assert repeat.proposal is None
    assert repeat.changes[0].already_live is True
    assert instance.accepted_coordinate().git_oid == head_before
    full_claim_id = cx.get(claim_id).value.claim  # type: ignore[union-attr]
    assert len(ClaimReobservationStore(instance).history(full_claim_id)) == 2

    # 3. Cross-file + SnapshotEvidence (3 independent citations) via cx.set(...) on wi-2.
    ev_notes = FileEvidence.from_lines("notes.md", 3, 4)
    ev_snap = SnapshotEvidence(snapshot="snapshot.txt", whole=True)
    out2 = cx.set(
        f"{KIND}/wi-2",
        "status",
        "blocked",
        evidence=[ev_anchor, ev_notes, ev_snap],
        because="Backed by spec anchor, notes lines, and whole snapshot.",
    )
    assert out2.status == "accepted"
    claim2_id = out2.changes[0].claim
    assert claim2_id is not None
    claim2 = _claim_artifact(cx, instance_id, claim2_id)
    assert len(claim2.backing.citations) == 3
    assert len(claim2.backing.capture_digests) == 3

    # 4. Restatement adding a third citation to wi-1 revises and keeps all 3 citations.
    out3 = cx.set(
        f"{KIND}/wi-1",
        "status",
        "ready",
        evidence=[ev_anchor, ev_notes],
        because="Add corroborating notes citation to wi-1.",
    )
    assert out3.status == "accepted"
    claim_after = _claim_artifact(cx, instance_id, claim_id)
    assert len(claim_after.backing.citations) == 3
    assert len(claim_after.backing.capture_digests) == 3

    # 5. Multi-citation on cx.tx put_raw(...) lands all citations on field Claims.
    with cx.tx(because="Define work item backed by two citations.") as tx4:
        draft = tx4.put_raw(
            KIND,
            "wi-multi-define",
            title="Multi-cited work item",
            cite=[ev_anchor, ev_notes],
        )
    assert tx4.receipt is not None and tx4.receipt.status == "accepted"
    assert str(draft) == f"{KIND}/wi-multi-define"
    title_claim_id = cx.get(f"{KIND}/wi-multi-define").claims(f"{KIND}.title")[0].claim
    title_claim = _claim_artifact(cx, instance_id, title_claim_id)
    assert len(title_claim.backing.citations) == 2


def test_cross_origin_and_cross_file_rebind_refuse_with_actionable_repair_hint(
    env: tuple[Cruxible, str, Path],
) -> None:
    """Cross-file and cross-origin rebinds keep origin rules with an actionable repair hint."""

    cx, instance_id, workspace = env
    file_a = workspace / "alpha.md"
    file_a.write_text("# Alpha\n\nAlpha anchor line.\n", encoding="utf-8")
    file_b = workspace / "beta.md"
    file_b.write_text("# Beta\n\nBeta anchor line.\n", encoding="utf-8")

    # 1. Cross-file / cross-contract rebind: alpha.md -> beta.md.
    out_a = cx.set(
        f"{KIND}/wi-1",
        "status",
        "ready",
        evidence=FileEvidence.from_anchor("alpha.md", "Alpha anchor line."),
        because="Backed by alpha.md.",
    )
    assert out_a.status == "accepted"
    claim_a = out_a.changes[0].claim
    assert claim_a is not None
    cit_a = _claim_artifact(cx, instance_id, claim_a).backing.citations[0].citation_id
    cit_a_short = cit_a.partition(":")[2][:12]

    with pytest.raises(WriteRefusalError) as cross_file:
        cx.rebind(
            claim_a,
            citation=cit_a_short,
            file="beta.md#Beta anchor line.",
            because="Attempt cross-file rebind.",
        )
    assert cross_file.value.error_code == "cruxible.claim.rebind_unmatched"
    repair_a = cross_file.value.repair_line or ""
    assert "Edit the named semantic element" not in repair_a
    assert "CaptureContract" in repair_a
    assert "origin" in repair_a
    assert "set/add" in repair_a

    # 2. Cross-source-class rebind: workspace file citation -> snapshot citation.
    with pytest.raises(WriteRefusalError) as cross_snapshot:
        cx.rebind(
            claim_a,
            citation=cit_a_short,
            snapshot="alpha.md#Alpha anchor line.",
            because="Attempt rebind from workspace file to snapshot source.",
        )
    assert cross_snapshot.value.error_code == "cruxible.claim.rebind_unmatched"
    repair_snap = cross_snapshot.value.repair_line or ""
    assert "Edit the named semantic element" not in repair_snap
    assert "CaptureContract" in repair_snap
    assert "origin" in repair_snap
    assert "set/add" in repair_snap

    # 3. Direct preflight check for cross-origin rebind (self_source -> independent Capture):
    #    verifies preflight._compiler_diagnostic emits replace_evidence, never edit_authoring.
    sec = cx.section("alpha.md", heading="Own Words", body="Author prose for wi-2.")
    out_b = cx.set(
        f"{KIND}/wi-2",
        "status",
        "blocked",
        evidence=sec,
        because="Backed by authored section prose.",
    )
    assert out_b.status == "accepted"
    claim_b = out_b.changes[0].claim
    assert claim_b is not None
    cit_b = _claim_artifact(cx, instance_id, claim_b).backing.citations[0].citation_id

    from cruxible_client.authoring.selectors import FileSelector
    from cruxible_client.contracts.authoring.models import (
        AuthoringClaimStatement,
        ClaimAuthoringPayload,
    )
    from cruxible_client.contracts.claims import LiteralClaimObject
    from cruxible_client.contracts.semantic import SemanticAddress
    from cruxible_client.contracts.sources import default_workspace_source_id
    from cruxible_client.contracts.subjects import subject_path
    from cruxible_core.authoring.coordinator import AuthoringIntentCoordinator
    from cruxible_core.proposals.proposals import AuthenticatedActor

    instance = get_playbill_manager().get(instance_id)
    full_claim_b = cx.get(claim_b).value.claim  # type: ignore[union-attr]
    obs_indep = (
        FileSelector(file_a, default_workspace_source_id("alpha.md"), file_a.read_bytes())
        .anchor("Alpha anchor line.")
        .observation()
    )
    preflight_payload = ClaimAuthoringPayload(
        statement=AuthoringClaimStatement(
            subject=SemanticAddress.whole_artifact(subject_path(KIND, "wi-2")),
            predicate=f"{KIND}.status",
            object=LiteralClaimObject(value="blocked"),
            role="observation",
        ),
        rationale="Attempt cross-origin rebind in authoring preflight.",
        source=obs_indep,
        citation_role="evidence",
        revises=full_claim_b,
        replaces_citations=(cit_b,),
    )
    coordinator = AuthoringIntentCoordinator.for_instance(instance)
    actor_id = cx.whoami().actor_id
    assert actor_id is not None
    actor = AuthenticatedActor(actor_id=actor_id)
    staged = coordinator.create(
        actor=actor,
        payload=preflight_payload,
        canonical_timestamp="2026-09-29T12:00:00.000000Z",
    )
    checked = coordinator.preflight(staged.intent.intent_id, actor=actor)
    assert checked.verdict == "refused"
    rebind_diags = [
        d for d in checked.frontier.diagnostics if d.code == "cruxible.claim.rebind_unmatched"
    ]
    assert len(rebind_diags) == 1
    assert rebind_diags[0].repairs[0].kind == "replace_evidence"
    assert "Edit the named semantic element" not in rebind_diags[0].repairs[0].description
    assert "CaptureContract" in rebind_diags[0].repairs[0].description
    assert "origin" in rebind_diags[0].repairs[0].description


def test_world_stub_typechecks_multi_citation_and_file_evidence_factories_with_pyright(
    env: tuple[Cruxible, str, Path],
    tmp_path: Path,
) -> None:
    """Generated world.pyi passes pyright with multi-citation lists and FileEvidence factories."""

    pyright = shutil.which("pyright")
    if pyright is None:
        pytest.skip("pyright not installed")

    cx, _instance_id, _workspace = env
    project = tmp_path / "pyright-multi-ev"
    project.mkdir()
    (project / "schema.py").write_text(cx.stub(), encoding="utf-8")
    (project / "pyrightconfig.json").write_text(
        json.dumps({"include": ["check.py"], "extraPaths": ["."], "pythonPath": sys.executable}),
        encoding="utf-8",
    )
    (project / "check.py").write_text(
        "from __future__ import annotations\n"
        "from cruxible_client import Cruxible, cite\n"
        "from schema import WorkItem\n"
        "\n"
        "def run(cx: Cruxible) -> None:\n"
        '    ev1 = cite("spec.md", anchor="Rule 1")\n'
        '    ev2 = cite("spec.md", lines=(5, 6))\n'
        '    ev3 = cite("snap.txt", whole=True)\n'
        '    with cx.tx(because="Multi-citation.") as tx:\n'
        '        tx.update(WorkItem, "wi-1", status="ready", cite=[ev1, ev2, ev3])\n'
        '        tx.put_raw("dev.work_item", "wi-x", {"title": "Draft"}, cite=[ev1, ev2])\n',
        encoding="utf-8",
    )
    proc = subprocess.run(
        [pyright, "-p", str(project), "--outputjson"],
        capture_output=True,
        text=True,
        check=False,
    )
    payload: dict[str, Any] = json.loads(proc.stdout)
    errors = [
        diag for diag in payload.get("generalDiagnostics", []) if diag.get("severity") == "error"
    ]
    assert errors == [], proc.stdout


_FRESH_HOUR = 3_600_000_000
_T0 = datetime(2026, 9, 29, 12, 0, tzinfo=UTC)


def _freshness_env(
    playbill_http: tuple[TestClient, str, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[Cruxible, Any, Path, list[datetime], str, str]:
    """Seed a freshness-governed ClaimType admitting both spec.md and notes.md."""

    client, instance_id, _key = playbill_http
    actor = client.get(f"/api/v1/{instance_id}/whoami").json()["actor_id"]
    instance = get_playbill_manager().get(instance_id)

    spec_contract = foreign_source_capture_contract(default_workspace_source_id("spec.md"))
    notes_contract = foreign_source_capture_contract(default_workspace_source_id("notes.md"))
    base_status = next(ct for ct in CLAIM_TYPES if ct.predicate == f"{KIND}.status")
    fresh_status = base_status.model_copy(
        update={
            "evidence_admission_policy": ClaimEvidenceAdmissionPolicy(
                rules=(
                    ClaimEvidenceAdmissionRule(
                        rule_id="workspace-files",
                        claim_roles=("observation",),
                        capture_contracts=tuple(
                            sorted(
                                (
                                    SELF_SOURCE.identity.name,
                                    spec_contract.identity.name,
                                    notes_contract.identity.name,
                                )
                            )
                        ),
                        admission="direct",
                        subject_binding="exact_claim_subject",
                    ),
                )
            ),
            "evidence_freshness": ClaimEvidenceFreshness(
                stale_after=ClaimFreshnessDuration(microseconds=_FRESH_HOUR),
            ),
        }
    )
    claim_types = (fresh_status, *(ct for ct in CLAIM_TYPES if ct.predicate != f"{KIND}.status"))
    seed_write_vocabulary(
        instance,
        actor_id=actor,
        claim_types=claim_types,
        capture_contracts=(spec_contract, notes_contract),
    )

    now = [_T0]
    instance.recording_clock = lambda: now[0]
    monkeypatch.setattr("cruxible_core.service.authoring.write_verbs.utc_now", lambda: now[0])

    workspace = tmp_path / "fresh-workspace"
    cx = _sdk(client, instance_id, workspace, clock=lambda: now[0])
    (workspace / "spec.md").write_text(
        "# Spec\n\nRule 1: every package requires verification.\n",
        encoding="utf-8",
    )
    (workspace / "notes.md").write_text(
        "# Notes\n\nCorroborating observation in notes.\nSecond corroborating line.\n",
        encoding="utf-8",
    )
    return (
        cx,
        instance,
        workspace,
        now,
        capture_contract_digest(spec_contract).tagged,
        capture_contract_digest(notes_contract).tagged,
    )


def _captures_by_contract(instance: Any, claim: Any) -> dict[str, str]:
    access = BodyAccessContext(principal_id="reobs-test", can_read_body=True)
    by_contract: dict[str, str] = {}
    for digest in claim.backing.capture_digests:
        envelope = parse_capture_envelope(instance.body_store().read(digest, access=access))
        by_contract[envelope.capture_contract_digest] = digest
    return by_contract


def test_multi_citation_reobservation_records_all_captures_and_refreshes_freshness(
    playbill_http: tuple[TestClient, str, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Multiple independently reobserved citations in one restatement all record and refresh."""

    from cruxible_client.authoring.selectors import FileSelector
    from cruxible_client.contracts.authoring.models import (
        AuthoringClaimStatement,
        ChangeSetAuthoringPayload,
        ClaimAuthoringPayload,
    )
    from cruxible_client.contracts.claims import LiteralClaimObject
    from cruxible_client.contracts.semantic import SemanticAddress
    from cruxible_client.contracts.subjects import subject_path
    from cruxible_core.authoring.coordinator import AuthoringIntentCoordinator
    from cruxible_core.proposals.proposals import AuthenticatedActor

    cx, instance, workspace, now, spec_contract_digest, notes_contract_digest = _freshness_env(
        playbill_http, tmp_path, monkeypatch
    )
    instance_id = instance.descriptor.instance_id
    ev_spec = FileEvidence.from_anchor("spec.md", "Rule 1: every package requires verification.")
    ev_notes = FileEvidence.from_lines("notes.md", 3, 4)

    # 1. Create wi-1 status with two independent citations at T0.
    created = cx.set(
        f"{KIND}/wi-1",
        "status",
        "ready",
        evidence=[ev_spec, ev_notes],
        because="Initial dual-cited observation.",
    )
    assert created.status == "accepted"
    claim_handle = created.changes[0].claim
    assert claim_handle is not None
    full_claim_id = cx.get(claim_handle).value.claim  # type: ignore[union-attr]
    claim_before = _claim_artifact(cx, instance_id, claim_handle)
    assert len(claim_before.backing.citations) == 2

    cited = _captures_by_contract(instance, claim_before)
    cap_spec_0 = cited[spec_contract_digest]
    cap_notes_0 = cited[notes_contract_digest]

    # At T0 + 90m (> 1h), both initial citations are stale and neither is reobserved yet.
    t_eval_1 = _T0 + timedelta(minutes=90)
    before_verdict = service_evaluate_playbill_claim_verdict(
        instance, claim_identity=f"Claim:{full_claim_id}", evaluation_time=t_eval_1
    ).verdict
    assert (before_verdict.verdict, before_verdict.currency) == ("stale_evidence", "stale")
    before_exp = {item.capture_digest: item for item in before_verdict.freshness_expirations}
    assert set(before_exp) == {cap_spec_0, cap_notes_0}
    assert before_exp[cap_spec_0].reobserved_by is None
    assert before_exp[cap_notes_0].reobserved_by is None

    # 2. Restate wi-1 via ChangeSetAuthoringPayload at T1 = T0 + 50m reobserving BOTH citations.
    t1 = _T0 + timedelta(minutes=50)
    now[0] = t1
    t1_ts = t1.strftime("%Y-%m-%dT%H:%M:%S.%fZ")

    spec_file = workspace / "spec.md"
    notes_file = workspace / "notes.md"
    obs_spec = (
        FileSelector(spec_file, default_workspace_source_id("spec.md"), spec_file.read_bytes())
        .anchor("Rule 1: every package requires verification.")
        .observation()
    )
    obs_notes = (
        FileSelector(notes_file, default_workspace_source_id("notes.md"), notes_file.read_bytes())
        .lines(3, 4)
        .observation()
    )
    member_payload = ClaimAuthoringPayload(
        statement=AuthoringClaimStatement(
            subject=SemanticAddress.whole_artifact(subject_path(KIND, "wi-1")),
            predicate=f"{KIND}.status",
            object=LiteralClaimObject(value="ready"),
            role="observation",
        ),
        rationale="Reobserve both spec.md and notes.md citations together.",
        source=obs_spec,
        additional_sources=(obs_notes,),
        citation_role="evidence",
        revises=full_claim_id,
    )
    cs_payload = ChangeSetAuthoringPayload(
        rationale="Multi-citation restatement change set.",
        members=(member_payload,),
    )
    coordinator = AuthoringIntentCoordinator.for_instance(instance)
    actor_id = cx.whoami().actor_id
    assert actor_id is not None
    actor = AuthenticatedActor(actor_id=actor_id)

    _preview_intent, previewed = coordinator.preview(
        actor=actor,
        payload=cs_payload,
        canonical_timestamp=t1_ts,
    )
    assert previewed.lowered is not None
    assert previewed.lowered.idempotent is True
    assert previewed.lowered.changed_members == ()
    resolved_members = previewed.lowered.resolved_authoring["members"]
    assert isinstance(resolved_members, list) and len(resolved_members) == 1
    member_resolved = resolved_members[0]
    assert member_resolved["outcome"] == "cruxible.authoring.content_already_cited"
    preview_reobs = member_resolved["reobserved_capture_digests"]
    assert isinstance(preview_reobs, list) and len(preview_reobs) == 2
    assert preview_reobs == sorted(preview_reobs, key=lambda item: item.encode("ascii"))
    assert set(preview_reobs).isdisjoint({cap_spec_0, cap_notes_0})

    staged = coordinator.create(actor=actor, payload=cs_payload, canonical_timestamp=t1_ts)
    submitted = coordinator.submit(staged.intent.intent_id, actor=actor)
    assert submitted.status.state == "accepted"
    assert submitted.status.proposal_id is None
    assert _claim_artifact(cx, instance_id, claim_handle) == claim_before

    store = ClaimReobservationStore(instance)
    history = store.history(full_claim_id)
    assert len(history) == 2
    history_by_contract = {record.contract_digest: record for record in history}
    assert set(history_by_contract) == {spec_contract_digest, notes_contract_digest}
    assert {record.capture_digest for record in history} == set(preview_reobs)
    assert all(record.observed_at == t1 for record in history)

    # Freshness is refreshed for BOTH cited captures, not only the primary capture.
    after_verdict = service_evaluate_playbill_claim_verdict(
        instance, claim_identity=f"Claim:{full_claim_id}", evaluation_time=t_eval_1
    ).verdict
    assert (after_verdict.verdict, after_verdict.currency) == ("supported", "current")
    after_exp = {item.capture_digest: item for item in after_verdict.freshness_expirations}
    assert (
        after_exp[cap_spec_0].reobserved_by
        == history_by_contract[spec_contract_digest].capture_digest
    )
    assert after_exp[cap_spec_0].reobserved_at == t1
    assert after_exp[cap_spec_0].expires_at == t1 + timedelta(hours=1)
    assert (
        after_exp[cap_notes_0].reobserved_by
        == history_by_contract[notes_contract_digest].capture_digest
    )
    assert after_exp[cap_notes_0].reobserved_at == t1
    assert after_exp[cap_notes_0].expires_at == t1 + timedelta(hours=1)

    expired_again = service_evaluate_playbill_claim_verdict(
        instance,
        claim_identity=f"Claim:{full_claim_id}",
        evaluation_time=t1 + timedelta(hours=1),
    ).verdict
    assert expired_again.verdict == "stale_evidence"

    # 3. Also verify standalone HTTP cx.set (no sibling write) AND mixed batch restatement.
    t2 = _T0 + timedelta(minutes=100)
    now[0] = t2
    standalone_out = cx.set(
        f"{KIND}/wi-1",
        "status",
        "ready",
        evidence=[ev_spec, ev_notes],
        because="Standalone HTTP multi-citation restatement.",
    )
    assert standalone_out.status == "unchanged"
    assert standalone_out.proposal is None
    assert standalone_out.changes[0].already_live is True
    assert _claim_artifact(cx, instance_id, claim_handle) == claim_before
    history_after_t2 = store.history(full_claim_id)
    assert len(history_after_t2) == 4
    t2_records = [record for record in history_after_t2 if record.observed_at == t2]
    assert len(t2_records) == 2
    t2_by_contract = {record.contract_digest: record for record in t2_records}
    assert set(t2_by_contract) == {spec_contract_digest, notes_contract_digest}

    t2b = _T0 + timedelta(minutes=105)
    now[0] = t2b
    with cx.tx(because="HTTP multi-citation restatement alongside sibling title write.") as tx:
        tx.update_raw(KIND, "wi-1", status="ready", cite=[ev_spec, ev_notes])
        tx.update_raw(KIND, "wi-2", title="Sibling change")
    assert tx.receipt is not None and tx.receipt.outcome is not None
    batch_out = tx.receipt.outcome
    assert batch_out.status == "accepted"
    assert batch_out.changes[0].already_live is True
    assert _claim_artifact(cx, instance_id, claim_handle) == claim_before

    history_after_t2b = store.history(full_claim_id)
    assert len(history_after_t2b) == 6
    t2b_records = [record for record in history_after_t2b if record.observed_at == t2b]
    assert len(t2b_records) == 2
    t2b_by_contract = {record.contract_digest: record for record in t2b_records}
    assert set(t2b_by_contract) == {spec_contract_digest, notes_contract_digest}

    verdict_t2 = service_evaluate_playbill_claim_verdict(
        instance,
        claim_identity=f"Claim:{full_claim_id}",
        evaluation_time=t2b + timedelta(minutes=40),
    ).verdict
    assert (verdict_t2.verdict, verdict_t2.currency) == ("supported", "current")
    exp_t2 = {item.capture_digest: item for item in verdict_t2.freshness_expirations}
    assert exp_t2[cap_spec_0].reobserved_by == t2b_by_contract[spec_contract_digest].capture_digest
    assert exp_t2[cap_spec_0].reobserved_at == t2b
    assert exp_t2[cap_spec_0].expires_at == t2b + timedelta(hours=1)
    assert (
        exp_t2[cap_notes_0].reobserved_by == t2b_by_contract[notes_contract_digest].capture_digest
    )
    assert exp_t2[cap_notes_0].reobserved_at == t2b
    assert exp_t2[cap_notes_0].expires_at == t2b + timedelta(hours=1)

    # 4. Also verify singular ClaimAuthoringPayload directly (top-level resolved_authoring).
    now[0] = _T0
    created_wi3 = cx.set(
        f"{KIND}/wi-3",
        "status",
        "blocked",
        evidence=[ev_spec, ev_notes],
        because="Initial dual-cited observation on wi-3.",
    )
    assert created_wi3.status == "accepted"
    wi3_handle = created_wi3.changes[0].claim
    assert wi3_handle is not None
    wi3_full_id = cx.get(wi3_handle).value.claim  # type: ignore[union-attr]
    wi3_cited = _captures_by_contract(instance, _claim_artifact(cx, instance_id, wi3_handle))

    t3 = _T0 + timedelta(minutes=110)
    now[0] = t3
    t3_ts = t3.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    singular_payload = ClaimAuthoringPayload(
        statement=AuthoringClaimStatement(
            subject=SemanticAddress.whole_artifact(subject_path(KIND, "wi-3")),
            predicate=f"{KIND}.status",
            object=LiteralClaimObject(value="blocked"),
            role="observation",
        ),
        rationale="Singular ClaimAuthoringPayload dual reobservation.",
        source=obs_spec,
        additional_sources=(obs_notes,),
        citation_role="evidence",
        revises=wi3_full_id,
    )
    singular_staged = coordinator.create(
        actor=actor, payload=singular_payload, canonical_timestamp=t3_ts
    )
    singular_submitted = coordinator.submit(singular_staged.intent.intent_id, actor=actor)
    assert singular_submitted.status.state == "accepted"
    assert singular_submitted.status.proposal_id is None
    wi3_history = store.history(wi3_full_id)
    assert len(wi3_history) == 2
    assert {record.contract_digest for record in wi3_history} == {
        spec_contract_digest,
        notes_contract_digest,
    }
    wi3_verdict = service_evaluate_playbill_claim_verdict(
        instance,
        claim_identity=f"Claim:{wi3_full_id}",
        evaluation_time=t3 + timedelta(minutes=30),
    ).verdict
    assert (wi3_verdict.verdict, wi3_verdict.currency) == ("supported", "current")
    wi3_exp = {item.capture_digest: item for item in wi3_verdict.freshness_expirations}
    assert wi3_exp[wi3_cited[spec_contract_digest]].reobserved_at == t3
    assert wi3_exp[wi3_cited[notes_contract_digest]].reobserved_at == t3


def test_primary_recited_and_secondary_reobserved_records_only_secondary_and_refreshes_freshness(
    playbill_http: tuple[TestClient, str, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Primary recited existing capture + secondary reobserved records only the secondary."""

    from cruxible_client.authoring.selectors import FileSelector
    from cruxible_client.contracts.authoring.models import (
        AuthoringClaimStatement,
        ClaimAuthoringPayload,
        ExistingCaptureCitationSource,
    )
    from cruxible_client.contracts.claims import LiteralClaimObject
    from cruxible_client.contracts.errors import ProposalIntegrityError
    from cruxible_client.contracts.semantic import SemanticAddress
    from cruxible_client.contracts.subjects import subject_path
    from cruxible_core.authoring.coordinator import AuthoringIntentCoordinator
    from cruxible_core.authoring.lowering import LoweredAuthoring
    from cruxible_core.proposals.proposals import AuthenticatedActor

    cx, instance, workspace, now, spec_contract_digest, notes_contract_digest = _freshness_env(
        playbill_http, tmp_path, monkeypatch
    )
    instance_id = instance.descriptor.instance_id
    ev_spec = FileEvidence.from_anchor("spec.md", "Rule 1: every package requires verification.")
    ev_notes = FileEvidence.from_lines("notes.md", 3, 4)

    # 1. Create wi-1 status with two independent citations at T0.
    created = cx.set(
        f"{KIND}/wi-1",
        "status",
        "ready",
        evidence=[ev_spec, ev_notes],
        because="Initial dual-cited observation.",
    )
    assert created.status == "accepted"
    claim_handle = created.changes[0].claim
    assert claim_handle is not None
    full_claim_id = cx.get(claim_handle).value.claim  # type: ignore[union-attr]
    claim_before = _claim_artifact(cx, instance_id, claim_handle)
    cited = _captures_by_contract(instance, claim_before)
    cap_spec_0 = cited[spec_contract_digest]
    cap_notes_0 = cited[notes_contract_digest]

    # At T0 + 90m (> 1h), both initial citations are stale.
    t_eval = _T0 + timedelta(minutes=90)
    before_verdict = service_evaluate_playbill_claim_verdict(
        instance, claim_identity=f"Claim:{full_claim_id}", evaluation_time=t_eval
    ).verdict
    assert (before_verdict.verdict, before_verdict.currency) == ("stale_evidence", "stale")

    # 2. Preview directly: primary is recited existing capture, secondary is new observation.
    t1 = _T0 + timedelta(minutes=50)
    now[0] = t1
    t1_ts = t1.strftime("%Y-%m-%dT%H:%M:%S.%fZ")

    notes_file = workspace / "notes.md"
    obs_notes = (
        FileSelector(notes_file, default_workspace_source_id("notes.md"), notes_file.read_bytes())
        .lines(3, 4)
        .observation()
    )
    coordinator = AuthoringIntentCoordinator.for_instance(instance)
    actor_id = cx.whoami().actor_id
    assert actor_id is not None
    actor = AuthenticatedActor(actor_id=actor_id)
    mixed_payload = ClaimAuthoringPayload(
        statement=AuthoringClaimStatement(
            subject=SemanticAddress.whole_artifact(subject_path(KIND, "wi-1")),
            predicate=f"{KIND}.status",
            object=LiteralClaimObject(value="ready"),
            role="observation",
        ),
        rationale="Recite held primary capture while reobserving secondary notes citation.",
        source=ExistingCaptureCitationSource(capture_digest=cap_spec_0),
        additional_sources=(obs_notes,),
        citation_role="evidence",
        revises=full_claim_id,
    )
    _intent, previewed = coordinator.preview(
        actor=actor, payload=mixed_payload, canonical_timestamp=t1_ts
    )
    assert previewed.lowered is not None
    assert previewed.lowered.idempotent is True
    assert previewed.lowered.changed_members == ()
    assert (
        previewed.lowered.resolved_authoring["outcome"]
        == "cruxible.authoring.content_already_cited"
    )
    preview_reobs = previewed.lowered.resolved_authoring["reobserved_capture_digests"]
    assert isinstance(preview_reobs, list) and len(preview_reobs) == 1
    assert cap_spec_0 not in preview_reobs
    assert cap_notes_0 not in preview_reobs

    # 3. End-to-end HTTP SDK restatement: primary CaptureEvidence + secondary FileEvidence.
    head_before = instance.accepted_coordinate().git_oid
    repeat = cx.set(
        f"{KIND}/wi-1",
        "status",
        "ready",
        evidence=[CaptureEvidence(capture=cap_spec_0), ev_notes],
        because="Recite held primary capture while reobserving secondary notes citation.",
    )
    assert repeat.status == "unchanged"
    assert repeat.proposal is None
    assert repeat.changes[0].already_live is True
    assert instance.accepted_coordinate().git_oid == head_before
    assert _claim_artifact(cx, instance_id, claim_handle) == claim_before

    store = ClaimReobservationStore(instance)
    history = store.history(full_claim_id)
    assert len(history) == 1
    reobs_record = history[0]
    assert reobs_record.capture_digest != cap_spec_0
    assert reobs_record.capture_digest != cap_notes_0
    assert reobs_record.contract_digest == notes_contract_digest
    assert reobs_record.observed_at == t1

    # Freshness refreshes for the secondary citation only; primary stays at its original T0 expiry.
    after_verdict = service_evaluate_playbill_claim_verdict(
        instance, claim_identity=f"Claim:{full_claim_id}", evaluation_time=t_eval
    ).verdict
    assert (after_verdict.verdict, after_verdict.currency) == ("supported", "current")
    after_exp = {item.capture_digest: item for item in after_verdict.freshness_expirations}
    assert after_exp[cap_notes_0].reobserved_by == reobs_record.capture_digest
    assert after_exp[cap_notes_0].reobserved_at == t1
    assert after_exp[cap_notes_0].expires_at == t1 + timedelta(hours=1)
    assert after_exp[cap_spec_0].reobserved_by is None
    assert after_exp[cap_spec_0].reobserved_at is None
    assert after_exp[cap_spec_0].expires_at == _T0 + timedelta(hours=1)

    # 4. Coordinator fallback and malformed-list rejection checks.
    malformed = LoweredAuthoring(
        proposed_tree={},
        resolved_authoring={
            "identity": {"kind": "Claim", "name": full_claim_id},
            "outcome": "cruxible.authoring.content_already_cited",
            "capture_digest": cap_spec_0,
            "reobserved_capture_digests": [],
        },
        changed_members=(),
        idempotent=True,
    )
    with pytest.raises(ProposalIntegrityError):
        coordinator._record_reobservations(malformed, actor_id=actor_id)  # noqa: SLF001

    legacy_fallback = LoweredAuthoring(
        proposed_tree={},
        resolved_authoring={
            "identity": {"kind": "Claim", "name": full_claim_id},
            "outcome": "cruxible.authoring.content_already_cited",
            "capture_digest": reobs_record.capture_digest,
        },
        changed_members=(),
        idempotent=True,
    )
    coordinator._record_reobservations(legacy_fallback, actor_id=actor_id)  # noqa: SLF001
    assert len(store.history(full_claim_id)) == 1


def test_dry_run_multi_citation_snapshot_whole_and_span_and_rebind_key(
    env: tuple[Cruxible, str, Path],
    tmp_path: Path,
) -> None:
    """dry_run=True handles inline SnapshotEvidence (whole and lines span) inside evidence lists."""

    import hashlib

    from cruxible_client.contracts.write import CitationsRetainedWarning

    cx, instance_id, workspace = env
    instance = get_playbill_manager().get(instance_id)

    policy_file = workspace / "policy.md"
    policy_file.write_text("# Policy\n\nAll releases require dual evidence.\n", encoding="utf-8")
    whole_report = tmp_path / "external_whole_report.txt"
    whole_bytes = b"Line 1: Advisory overview.\nLine 2: Release gate passed.\nLine 3: Signoff ok.\n"
    whole_report.write_bytes(whole_bytes)
    span_report = tmp_path / "external_span_report.txt"
    span_bytes = b"Header line.\nFinding alpha verified.\nFinding beta verified.\nFooter line.\n"
    span_report.write_bytes(span_bytes)

    whole_digest = "sha256:" + hashlib.sha256(whole_bytes).hexdigest()
    span_digest = "sha256:" + hashlib.sha256(span_bytes).hexdigest()
    ev_policy = FileEvidence.from_anchor("policy.md", "All releases require dual evidence.")

    # 1. Whole-file inline SnapshotEvidence cited only inside a multi-item evidence list.
    preview_whole = cx.set(
        f"{KIND}/wi-dry-whole",
        "status",
        "ready",
        evidence=[ev_policy, cx.snapshot(whole_report, source_id="ext-whole", whole=True)],
        because="Dry-run with workspace file and whole inline snapshot.",
        dry_run=True,
    )
    assert preview_whole.status == "would_accept", preview_whole
    assert not instance.body_store().verify(whole_digest)

    # 2. Line-span inline SnapshotEvidence cited only inside a multi-item evidence list.
    preview_span = cx.set(
        f"{KIND}/wi-dry-span",
        "status",
        "ready",
        evidence=[ev_policy, cx.snapshot(span_report, source_id="ext-span", lines=(2, 3))],
        because="Dry-run with workspace file and line-span inline snapshot.",
        dry_run=True,
    )
    assert preview_span.status == "would_accept", preview_span
    assert not instance.body_store().verify(span_digest)

    # 3. Both whole and line-span inline snapshots together inside one evidence list.
    preview_both = cx.set(
        f"{KIND}/wi-dry-both",
        "status",
        "ready",
        evidence=[
            ev_policy,
            cx.snapshot(whole_report, source_id="ext-whole", whole=True),
            cx.snapshot(span_report, source_id="ext-span", lines=(2, 3)),
        ],
        because="Dry-run combining workspace file, whole snapshot, and line-span snapshot.",
        dry_run=True,
    )
    assert preview_both.status == "would_accept", preview_both
    assert not instance.body_store().verify(whole_digest)
    assert not instance.body_store().verify(span_digest)

    # 4. Dry-run same-value accumulation with multi-item evidence retains contract matching
    #    for unambiguous ephemeral captures (two spans on the same replaced snapshot slot).
    first = cx.set(
        f"{KIND}/wi-dry-rebind",
        "status",
        "ready",
        evidence=[ev_policy, cx.snapshot(whole_report, source_id="ext-whole", whole=True)],
        because="Seed dual-cited claim before dry-run same-value update.",
    )
    assert first.status == "accepted", first
    claim_id = first.changes[0].claim
    assert claim_id is not None
    claim_before = _claim_artifact(cx, instance_id, claim_id)
    access = BodyAccessContext(principal_id="owner", can_read_body=True)
    policy_contract = capture_contract_digest(
        foreign_source_capture_contract(default_workspace_source_id("policy.md"))
    ).tagged
    snap_cit_short: str | None = None
    for cit in claim_before.backing.citations:
        raw_env = instance.body_store().read(cit.capture_digest, access=access)
        env_art = parse_capture_envelope(raw_env)
        if env_art.capture_contract_digest != policy_contract:
            snap_cit_short = cit.citation_id.partition(":")[2][:12]
    assert snap_cit_short is not None

    whole_v2 = tmp_path / "external_whole_report_v2.txt"
    whole_v2_bytes = b"Line 1: Advisory overview v2.\nLine 2: Release gate re-verified.\n"
    whole_v2.write_bytes(whole_v2_bytes)
    whole_v2_digest = "sha256:" + hashlib.sha256(whole_v2_bytes).hexdigest()

    rebind_preview = cx.set(
        f"{KIND}/wi-dry-rebind",
        "status",
        "ready",
        evidence=[
            cx.snapshot(whole_v2, source_id="ext-whole", lines=(1, 1), replace=True),
            cx.snapshot(whole_v2, source_id="ext-whole", lines=(2, 2), replace=True),
        ],
        because="Dry-run replacing snapshot slot with two spans on the same contract.",
        dry_run=True,
    )
    assert rebind_preview.status == "would_accept", rebind_preview
    assert not instance.body_store().verify(whole_v2_digest)
    (warn,) = [w for w in rebind_preview.warnings if isinstance(w, CitationsRetainedWarning)]
    assert snap_cit_short in warn.repair
    assert "capture=" in warn.repair
    assert "<id>" not in warn.repair

    # 5. Heterogeneous independent ephemeral items stay conservative (no cross-contract guess).
    other_file = workspace / "other.md"
    other_file.write_text("# Other\n\nIndependent secondary note.\n", encoding="utf-8")
    ev_other = FileEvidence.from_anchor("other.md", "Independent secondary note.")
    ambiguous_preview = cx.set(
        f"{KIND}/wi-dry-rebind",
        "status",
        "ready",
        evidence=[
            ev_other,
            cx.snapshot(whole_v2, source_id="ext-whole", whole=True, replace=True),
        ],
        because="Dry-run adding two different ephemeral contracts.",
        dry_run=True,
    )
    assert ambiguous_preview.status == "would_accept", ambiguous_preview
    (amb_warn,) = [w for w in ambiguous_preview.warnings if isinstance(w, CitationsRetainedWarning)]
    assert snap_cit_short not in amb_warn.repair
    assert "capture=" not in amb_warn.repair or "<" in amb_warn.repair


@pytest.mark.parametrize("selection", ["lines", "whole", "section", "snapshot"])
def test_bulk_rebind_observed_evidence(env: tuple[Cruxible, str, Path], selection: str) -> None:
    from cruxible_client.contracts.write import SectionEvidence

    cx, instance_id, workspace = env
    path = workspace / "policy.md"
    path.write_text("# Policy\n\nOriginal.\n", encoding="utf-8")
    original = (
        SnapshotEvidence(snapshot="policy.md", source_id="policy-slot", whole=True)
        if selection == "snapshot"
        else FileEvidence.from_lines("policy.md", 3, 3)
    )
    first = cx.set(f"{KIND}/wi-1", "status", "ready", evidence=original, because="Initial policy.")
    first_id = first.changes[0].claim
    assert first_id is not None
    (citation,) = _claim_artifact(cx, instance_id, first_id).backing.citations
    path.write_text("# Policy\n\nRevised.\n", encoding="utf-8")
    selections: dict[str, FileEvidence | SectionEvidence | SnapshotEvidence] = {
        "lines": FileEvidence.from_lines("policy.md", 3, 3),
        "whole": FileEvidence(file="policy.md", whole=True),
        "section": SectionEvidence(file="policy.md", section=("Policy",)),
        "snapshot": SnapshotEvidence(
            snapshot="policy.md", source_id="policy-slot", whole=True, replace=True
        ),
    }
    replacement = selections[selection]
    with cx.tx(because="Rebind the policy citation.") as tx:
        tx.rebind(from_capture=citation.capture_digest, cite=replacement)
    assert tx.receipt is not None and tx.receipt.claims_rebound == 1
    (updated,) = _claim_artifact(cx, instance_id, first_id).backing.citations
    assert updated.capture_digest != citation.capture_digest


def test_bulk_workspace_rebind_moves_every_claim_on_the_capture(
    playbill_http: tuple[TestClient, str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cx, instance, workspace, _, _, _ = _freshness_env(playbill_http, tmp_path, monkeypatch)
    evidence = FileEvidence.from_lines("spec.md", 3, 3)
    first = cx.set(f"{KIND}/wi-1", "status", "ready", evidence=evidence, because="First report.")
    first_id = first.changes[0].claim
    assert first_id is not None
    (old,) = _claim_artifact(cx, instance.descriptor.instance_id, first_id).backing.citations
    second = cx.set(
        f"{KIND}/wi-2",
        "status",
        "ready",
        evidence=CaptureEvidence(capture=old.capture_digest),
        because="Shared report.",
    )
    second_id = second.changes[0].claim
    assert second_id is not None
    (workspace / "spec.md").write_text("# Spec\n\nNew requirement.\n", encoding="utf-8")
    with cx.tx(because="Refresh both reports.") as tx:
        tx.rebind(from_capture=old.capture_digest, cite=evidence)
    assert tx.receipt and tx.receipt.claims_rebound == 2
    for claim in (first_id, second_id):
        (new,) = _claim_artifact(cx, instance.descriptor.instance_id, claim).backing.citations
        assert new.capture_digest != old.capture_digest


def test_bulk_rebind_single_claim_repair(env: tuple[Cruxible, str, Path]) -> None:
    from cruxible_client.contracts.write import RebindChange

    cx, _, _ = env
    tx = cx.tx(because="Check selectors.")
    target = "CLM-0123456789ab"
    stale = "CAP-0123456789ab"
    evidence = FileEvidence.from_lines("policy.md", 1, 2)
    for build in (
        lambda: tx.rebind(target, cite=evidence, from_capture=stale),
        lambda: RebindChange(target=target, evidence=evidence, from_capture=stale),
    ):
        with pytest.raises(ValueError) as error:
            build()
        assert 'citation=<12+ hex> from get(claim, detail="evidence")' in str(error.value)
        assert "omit target" in str(error.value)


def test_bulk_workspace_rebind_checks_source_and_explains_ambiguous_citation(
    env: tuple[Cruxible, str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    from cruxible_client.contracts.claims import ClaimArtifact, build_claim_citation
    from cruxible_core.service.authoring.write_verbs import _Planner

    cx, instance_id, workspace = env
    for name in ("first.md", "other.md"):
        (workspace / name).write_text("Policy.\n", encoding="utf-8")
    created = cx.set(
        f"{KIND}/wi-1",
        "status",
        "ready",
        evidence=FileEvidence.from_lines("first.md", 1, 1),
        because="Initial policy.",
    )
    handle = created.changes[0].claim
    assert handle is not None
    claim: ClaimArtifact = _claim_artifact(cx, instance_id, handle)
    (held,) = claim.backing.citations
    with pytest.raises(WriteRefusalError) as mismatch:
        cx.rebind(from_capture=held.capture_digest, file="other.md:1", because="Wrong source.")
    assert mismatch.value.error_code == "cruxible.claim.rebind_unmatched"

    # A Capture may be cited in two roles. Supply that backing at the planner read.
    copy = build_claim_citation(
        claim.identity, capture_digest=held.capture_digest, role="copy", origin="independent"
    )
    backing = claim.backing.model_copy(update={"citations": (held, copy)})
    monkeypatch.setattr(
        _Planner, "_live_claim", lambda *a, **kw: claim.model_copy(update={"backing": backing})
    )
    with pytest.raises(WriteRefusalError) as ambiguous:
        cx.rebind(from_capture=held.capture_digest, file="first.md:1", because="Resolve citation.")
    assert ambiguous.value.error_code == "cruxible.write.citation_ambiguous"
    repair = ambiguous.value.repair_line or ""
    assert "same evidence" in repair and "citation=" in repair and "capture=" not in repair


def test_tx_coalesces_only_disjoint_rebinds(
    env: tuple[Cruxible, str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    from cruxible_client.contracts.get_reads import GetHistory
    from cruxible_core.authoring import lowering

    cx, instance_id, workspace = env
    evidence = [FileEvidence.from_lines(name, 1, 1) for name in ("a.md", "b.md")]
    for item in evidence:
        (workspace / item.file).write_text(f"Old {item.file}\n", encoding="utf-8")
    initial = cx.set(f"{KIND}/wi-1", "status", "ready", evidence=evidence, because="Two sources.")
    handle = initial.changes[0].claim
    assert handle is not None
    original = _claim_artifact(cx, instance_id, handle)
    old = {cit.citation_id for cit in original.backing.citations}
    for item in evidence:
        (workspace / item.file).write_text(f"Updated {item.file}\n", encoding="utf-8")
    with pytest.raises(WriteRefusalError) as duplicate:
        with cx.tx(because="Conflicting replacement.") as tx:
            tx.rebind(handle, cite=evidence[0])
            tx.rebind(handle, cite=evidence[0])
    assert duplicate.value.error_code == "cruxible.write.claim_changed_twice"
    with pytest.raises(WriteRefusalError) as mixed:
        with cx.tx(because="Conflicting edit.") as tx:
            tx.rebind(handle, cite=evidence[0])
            tx.update_raw(KIND, "wi-1", status="blocked")
    assert mixed.value.error_code == "cruxible.write.claim_changed_twice"
    assert _claim_artifact(cx, instance_id, handle) == original

    replaced = []
    rebound_backing = lowering._rebound_backing  # noqa: SLF001

    def observe(*args: Any, **kwargs: Any) -> Any:
        replaced.append(set(kwargs["payload"].replaces_citations))
        return rebound_backing(*args, **kwargs)

    monkeypatch.setattr(lowering, "_rebound_backing", observe)
    with cx.tx(because="Refresh both citations together.") as tx:
        for item in evidence:
            tx.rebind(handle, cite=item)
    assert tx.receipt and tx.receipt.status == "accepted"
    assert tx.receipt.claims_rebound == 1
    assert replaced and all(ids == old for ids in replaced)
    current = _claim_artifact(cx, instance_id, handle)
    assert len(current.backing.citations) == 2
    assert old.isdisjoint(cit.citation_id for cit in current.backing.citations)
    history = cx.get(handle, detail="history").value
    assert isinstance(history, GetHistory)
    assert [rev.change for rev in history.revisions] == ["rebound", "stated"]


def test_rebind_two_named_citations_of_one_file(env: tuple[Cruxible, str, Path]) -> None:
    cx, instance_id, workspace = env
    path = workspace / "spec.md"
    path.write_text("First finding.\nSecond finding.\n", encoding="utf-8")
    lines = [FileEvidence.from_lines(path.name, n, n) for n in (1, 2)]
    result = cx.set(f"{KIND}/wi-1", "status", "ready", evidence=lines, because="Two findings.")
    claim = result.changes[0].claim
    assert claim is not None
    original = _claim_artifact(cx, instance_id, claim)
    path.write_text("Revised first.\nRevised second.\n", encoding="utf-8")
    with pytest.raises(WriteRefusalError) as ambiguous:
        with cx.tx(because="Ambiguous findings.") as tx:
            for item in lines:
                tx.rebind(claim, cite=item)
    assert ambiguous.value.error_code == "cruxible.write.citation_ambiguous"
    with cx.tx(because="Replace each named citation.") as tx:
        for citation, item in zip(original.backing.citations, lines, strict=True):
            tx.rebind(claim, citation=citation.citation_id, cite=item)
    assert tx.receipt and tx.receipt.claims_rebound == 1
    after = _claim_artifact(cx, instance_id, claim)
    assert len(after.backing.citations) == 2
    assert set(after.backing.capture_digests).isdisjoint(original.backing.capture_digests)


def test_rebind_mixed_held_consolidation_and_fresh_citation_refuses_with_split_hint(
    env: tuple[Cruxible, str, Path],
) -> None:
    from cruxible_client import TxRefusalError
    from cruxible_client.contracts.get_reads import GetEvidence

    cx, instance_id, workspace = env
    file_a = workspace / "alpha.md"
    file_b = workspace / "beta.md"
    file_a.write_text("Alpha kept.\nAlpha dropped.\n", encoding="utf-8")
    file_b.write_text("Beta original.\n", encoding="utf-8")
    result = cx.set(
        f"{KIND}/wi-1",
        "status",
        "ready",
        evidence=[
            FileEvidence.from_lines(file_a.name, 1, 1),
            FileEvidence.from_lines(file_a.name, 2, 2),
            FileEvidence.from_lines(file_b.name, 1, 1),
        ],
        because="Three citations across two files.",
    )
    claim = result.changes[0].claim
    assert claim is not None
    original = _claim_artifact(cx, instance_id, claim)
    assert len(original.backing.citations) == 3
    ev = cx.get(claim, detail="evidence").value
    assert isinstance(ev, GetEvidence)
    by_line = {
        cap.passage.strip(): cap.citation_id
        for cap in ev.captures
        if cap.citation_id is not None and cap.passage is not None
    }
    cit_a_drop = by_line["Alpha dropped."]
    cit_b_orig = by_line["Beta original."]

    file_b.write_text("Beta refreshed.\n", encoding="utf-8")
    with pytest.raises((TxRefusalError, WriteRefusalError)) as mixed:
        with cx.tx(because="Mix held consolidation and fresh rebind.") as tx:
            tx.rebind(claim, citation=cit_a_drop, cite=FileEvidence.from_lines(file_a.name, 1, 1))
            tx.rebind(claim, citation=cit_b_orig, cite=FileEvidence.from_lines(file_b.name, 1, 1))
    assert mixed.value.error_code == "cruxible.authoring.rebind_mixed_held_and_fresh"
    assert "separate" in str(mixed.value).lower()

    # Performing the consolidation and fresh rebind in separate transactions succeeds cleanly.
    with cx.tx(because="Consolidate alpha onto surviving citation.") as tx1:
        tx1.rebind(claim, citation=cit_a_drop, cite=FileEvidence.from_lines(file_a.name, 1, 1))
    assert tx1.receipt and tx1.receipt.status == "accepted"
    with cx.tx(because="Refresh beta citation.") as tx2:
        tx2.rebind(claim, citation=cit_b_orig, cite=FileEvidence.from_lines(file_b.name, 1, 1))
    assert tx2.receipt and tx2.receipt.status == "accepted"
    final = _claim_artifact(cx, instance_id, claim)
    assert len(final.backing.citations) == 2
