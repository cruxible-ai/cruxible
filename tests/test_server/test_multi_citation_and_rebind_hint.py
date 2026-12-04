"""End-to-end tests for multi-citation writes and cross-origin rebind repair hints (F2.3)."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from cruxible_client.authoring.sdk import Cruxible
from cruxible_client.contracts.claims import claim_path, parse_claim
from cruxible_client.contracts.errors import WriteRefusalError
from cruxible_client.contracts.write import FileEvidence, SnapshotEvidence
from cruxible_client.transport.http import CruxibleClient
from cruxible_core.runtime.playbill_manager import get_playbill_manager
from tests.core_support._write_support import KIND, seed_write_vocabulary


def _sdk(client: TestClient, instance_id: str, workspace: Path) -> Cruxible:
    transport = CruxibleClient(base_url="http://testserver")
    transport._client._client = client  # type: ignore[attr-defined]  # noqa: SLF001
    workspace.mkdir(parents=True, exist_ok=True)
    return Cruxible._from_client(  # noqa: SLF001
        transport,
        instance_id=instance_id,
        workspace=workspace,
        clock=lambda: datetime(2026, 9, 29, 12, tzinfo=UTC),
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
    full_id = cx.get(claim_id).value.claim  # type: ignore[union-attr]
    instance = get_playbill_manager().get(instance_id)
    head = instance.accepted_coordinate()
    raw = instance.blob_at(head.git_oid, claim_path(full_id))
    assert raw is not None
    return parse_claim(raw, path=claim_path(full_id))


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

    # 1. Two citations on the SAME workspace file (from_anchor + from_lines) via World.set.
    w = cx.world()
    ev_anchor = FileEvidence.from_anchor("spec.md", "Rule 1: every package requires verification.")
    ev_lines = FileEvidence.from_lines("spec.md", 5, 6)
    out1 = w.project.work_item["wi-1"].set(
        status="ready",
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

    # 2. Idempotent restatement with the exact same two citations is a no-op.
    repeat = (
        cx.world()
        .project.work_item["wi-1"]
        .set(
            status="ready",
            evidence=[ev_anchor, ev_lines],
            because="Restated with the exact same two citations.",
        )
    )
    assert repeat.status == "unchanged"
    assert repeat.changes[0].already_live is True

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
    out3 = (
        cx.world()
        .project.work_item["wi-1"]
        .set(
            status="ready",
            evidence=[ev_anchor, ev_notes],
            because="Add corroborating notes citation to wi-1.",
        )
    )
    assert out3.status == "accepted"
    claim_after = _claim_artifact(cx, instance_id, claim_id)
    assert len(claim_after.backing.citations) == 3
    assert len(claim_after.backing.capture_digests) == 3

    # 5. Multi-citation on World.define(...) lands all citations on both key and field Claims.
    w2 = cx.world()
    draft = w2.project.work_item.define(
        "wi-multi-define",
        title="Multi-cited work item",
        evidence=[ev_anchor, ev_notes],
    )
    out4 = draft.write(because="Define work item backed by two citations.")
    assert out4.status == "accepted"
    assert draft.address == f"{KIND}/wi-multi-define"
    title_claim_id = cx.world().project.work_item["wi-multi-define"].title[0].claim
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
    from cruxible_client.contracts.claims import LiteralClaimObject, SemanticAddress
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
    (project / "world.pyi").write_text(cx.world().stub(), encoding="utf-8")
    (project / "pyrightconfig.json").write_text(
        json.dumps({"include": ["check.py"], "extraPaths": ["."], "pythonPath": sys.executable}),
        encoding="utf-8",
    )
    (project / "check.py").write_text(
        "from __future__ import annotations\n"
        "from typing import TYPE_CHECKING, cast\n"
        "from cruxible_client import Cruxible, FileEvidence, SnapshotEvidence\n"
        "if TYPE_CHECKING:\n"
        "    from world import World\n"
        "\n"
        "def run(cx: Cruxible) -> None:\n"
        '    w = cast("World", cx.world())\n'
        '    ev1 = FileEvidence.from_anchor("spec.md", "Rule 1")\n'
        '    ev2 = FileEvidence.from_lines("spec.md", 5, 6)\n'
        '    ev3 = SnapshotEvidence(snapshot="snap.txt", whole=True)\n'
        '    w.project.work_item["wi-1"].set(\n'
        '        status="ready", evidence=[ev1, ev2, ev3], because="Multi-citation."\n'
        "    )\n"
        '    draft = w.project.work_item.define("wi-x", evidence=[ev1, ev2])\n'
        '    w.write(draft, because="Create with multi-citation.")\n',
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
