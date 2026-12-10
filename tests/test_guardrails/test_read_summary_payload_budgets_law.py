"""Enforceable dev.law/read-summary-payload-budgets tests (0.7.3 Batch 1).

Pins the summary payload budgets and the CLI `.cruxible/inspect/` export model:
1. Large ProcedureMandate (50 claim types) summary card and orient row stay <= 4 KiB,
   hoisting `scope_defaults` + `scope_overrides` and pointing to `floor_path`.
2. Procedure summary card omits compiled `authored` AST and stays <= 4 KiB.
3. Inbox get and disposition results cap and deduplicate large (70-capture) sighting
   capture lists so every response stays <= 4 KiB.
4. Compact wire Line run state collapses outcomes, egress children, and large results.
5. CLI `--json` defaults to compact single-line output (`--pretty` opt-in), auto-exports
   payloads > 8 KiB and decoded `capture read` bodies to `.cruxible/inspect/` with a
   < 1 KiB receipt (`--inline` escape hatch, `--metadata-only` on `capture read`,
   and `--json` accepted on `capture read`).
"""

from __future__ import annotations

import base64
import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner
from tests.core_support._write_support import KIND, seed_write_surface
from tests.support.procedures import contract_files, procedure_members
from tests.test_floor.test_floor_index import accept_edit

from cruxible_client import contracts
from cruxible_client.authoring.schema_stub import render_schema_stub
from cruxible_client.contracts.artifacts import ArtifactIdentity, ArtifactNameRef, ArtifactPin
from cruxible_client.contracts.capture_reads import CaptureRead
from cruxible_client.contracts.cas_contracts import BodyAccessContext
from cruxible_client.contracts.claim_type_inputs import (
    ClaimTypeInputRecord,
    lower_claim_type_input,
)
from cruxible_client.contracts.claim_types import (
    claim_type_digest,
    claim_type_path,
    render_claim_type,
)
from cruxible_client.contracts.get_reads import (
    GetCoordinate,
    GetMandateCard,
    GetProcedureCard,
    GetRequest,
    GetResult,
)
from cruxible_client.contracts.line_inbox import (
    INBOX_SIGHTING_CAPTURES_PREVIEW,
    InboxItemEnvelope,
    InboxSighting,
    inbox_item_id,
)
from cruxible_client.contracts.mandate_scope import MandateValueCondition
from cruxible_client.contracts.orient import OrientSubjectKind
from cruxible_client.contracts.primitives import compact_json
from cruxible_client.contracts.procedure_mandates import (
    MandateChanges,
    MandateClaimScope,
    ProcedureMandate,
    procedure_mandate_path,
    render_procedure_mandate,
)
from cruxible_client.contracts.procedures.artifacts import (
    ProcedureArtifact,
    compute_procedure_definition_digest,
    procedure_artifact_digest,
)
from cruxible_client.contracts.procedures.claims import ClaimsNode, ClaimsSubject, ClaimTemplate
from cruxible_client.contracts.procedures.line_specs import (
    LineBudgets,
    LineSpec,
    line_spec_digest,
    line_spec_path,
    render_line_spec,
)
from cruxible_client.contracts.procedures.models import (
    CanonicalDuration,
    ProcedureDefinition,
    ProcedureHardCaps,
)
from cruxible_client.contracts.procedures.nodes import ProjectNode, ReadNode
from cruxible_client.contracts.procedures.results import (
    ProcedureTerminalEgress,
    ProcedureTerminalEgressChild,
)
from cruxible_client.contracts.shapes import Contract
from cruxible_client.contracts.source_references import (
    BodyAccessResult,
    CoverageDescriptor,
    SourceDereferenceResult,
)
from cruxible_core.cli.main import cli
from cruxible_core.runtime.playbill_api import _compact_run_state
from cruxible_core.service.discovery.get import service_playbill_get
from cruxible_core.service.discovery.operational import mandate_rows
from cruxible_core.service.procedures.line_inbox import _compact_envelope

_COORD = contracts.AcceptedCoordinate(
    git_oid="a" * 40,
    semantic_root="sha256:" + "1" * 64,
    generation_root="sha256:" + "2" * 64,
    compiler_digest="sha256:" + "3" * 64,
)
_BUDGET_SUMMARY_BYTES = 4 * 1024
_BUDGET_RECEIPT_BYTES = 1024


def test_50_predicate_mandate_and_20_node_procedure_summaries_meet_4kb_budget(
    tmp_path: Path,
) -> None:
    instance, _owner = seed_write_surface(tmp_path)
    edits: dict[str, bytes] = {}
    claim_types = []
    for i in range(50):
        ct = lower_claim_type_input(
            ClaimTypeInputRecord(
                predicate=f"{KIND}.field_{i:02d}",
                cardinality="one",
                allowed_subject_kinds=(KIND,),
                value="enum[low, high]" if i == 0 else "string",
                description=f"Field {i}",
            ),
            tree={},
        )
        claim_types.append(ct)
        edits[claim_type_path(ct.predicate)] = render_claim_type(ct)

    c_in = Contract(name="budget.in", version=1, fields={})
    c_out = Contract(name="budget.out", version=1, fields={})
    edits.update(contract_files(c_in, c_out))

    nodes: list[Any] = [
        ReadNode(
            node_id="read_seed",
            claim_type=ArtifactNameRef(
                target=ArtifactIdentity(kind="ClaimType", name=claim_types[0].predicate)
            ),
            subject_kind=KIND,
            subject_id="wi-1",
            cardinality="one",
            **{"as": "seed"},
        )
    ]
    for step_idx in range(18):
        nodes.append(
            ProjectNode(
                node_id=f"step_{step_idx:02d}",
                fields={"step": step_idx},
                **{"as": f"out_{step_idx:02d}"},
            )
        )
    nodes.append(
        ClaimsNode(
            node_id="emit_all",
            for_each={"$ref": "seed"},
            subject=ClaimsSubject(kind=KIND, key={f"{KIND}.slug": "wi-1"}),
            claims=tuple(
                ClaimTemplate(
                    type=ArtifactNameRef(
                        target=ArtifactIdentity(kind="ClaimType", name=ct.predicate)
                    ),
                    value="low" if idx == 0 else f"val-{idx}",
                    role="normative",
                )
                for idx, ct in enumerate(claim_types[:10])
            ),
        )
    )
    defn = ProcedureDefinition(
        name="budget.big_proc",
        description="20-node procedure for payload budget verification.",
        contract_in=ArtifactNameRef(target=ArtifactIdentity(kind="Contract", name="budget.in/v1")),
        contract_out=ArtifactNameRef(
            target=ArtifactIdentity(kind="Contract", name="budget.out/v1")
        ),
        terminal_capability=3,
        hard_caps=ProcedureHardCaps(
            max_wall_clock=CanonicalDuration(microseconds=60_000_000),
            max_provider_calls=10,
            max_capture_bytes=1024 * 1024,
            max_items=1000,
            max_repeat_attempts=3,
        ),
        nodes=tuple(nodes),
    )
    proc = ProcedureArtifact(
        identity=ArtifactIdentity(kind="Procedure", name="budget.big_proc"),
        definition=defn,
        definition_digest=compute_procedure_definition_digest(defn).tagged,
        activation_policy="snapshot",
    )
    edits.update(procedure_members(proc))

    line = LineSpec(
        identity=ArtifactIdentity(kind="Line", name="budget.big_line"),
        occurrence_epoch=1,
        procedure=ArtifactPin(
            role="procedure",
            target=proc.identity,
            artifact_digest=procedure_artifact_digest(proc).tagged,
        ),
        parameters={},
        max_authority="settle",
        budgets=LineBudgets(
            max_wall_clock_microseconds=30_000_000,
            max_provider_calls=5,
            max_capture_bytes=512 * 1024,
        ),
        epsilon={"$decimal": "0"},
    )
    edits[line_spec_path(line.identity.name)] = render_line_spec(line)

    now = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
    default_changes = MandateChanges.model_validate(
        {
            "create": {"basis": ["extracted", "derived"]},
            "revise": {"basis": ["extracted", "derived"]},
        }
    )
    scope = tuple(
        MandateClaimScope(
            claim_type=ArtifactPin(
                role="claim-type",
                target=ct.identity,
                artifact_digest=claim_type_digest(ct).tagged,
            ),
            changes=default_changes,
            value=MandateValueCondition(to=("low",)) if idx == 0 else None,
        )
        for idx, ct in enumerate(claim_types)
    )
    mandate = ProcedureMandate(
        identity=ArtifactIdentity(kind="ProcedureMandate", name="budget.m50"),
        line=ArtifactPin(
            role="line",
            target=line.identity,
            artifact_digest=line_spec_digest(line).tagged,
        ),
        grants="settle",
        namespace=("claims",),
        valid_from=now,
        expires_at=now + timedelta(hours=1),
        subject_creation=(KIND,),
        scope=scope,
    )
    edits[procedure_mandate_path(mandate.identity.name)] = render_procedure_mandate(mandate)
    accept_edit(instance, "budget-law-fixture", edits)

    access = BodyAccessContext(principal_id="owner", can_read_body=True)
    # 1. Procedure summary card omits authored AST and stays <= 4 KiB.
    proc_res = service_playbill_get(
        instance,
        request=GetRequest(ref="Procedure:budget.big_proc", surface="cli", evaluation_time=now),
        access=access,
    )
    assert isinstance(proc_res.card, GetProcedureCard)
    assert proc_res.card.authored is None
    assert proc_res.card.node_count == 20
    assert proc_res.card.outputs_count == 10
    assert proc_res.card.floor_path == ".cruxible/floor/ontology/procedures/budget.big_proc.yaml"
    proc_bytes = len(compact_json(proc_res.model_dump(mode="json"), default=str).encode("utf-8"))
    assert proc_bytes <= _BUDGET_SUMMARY_BYTES, f"Procedure card too large: {proc_bytes} B"

    # 2. 50-predicate Mandate summary card summarizes scope and stays <= 4 KiB.
    mandate_res = service_playbill_get(
        instance,
        request=GetRequest(ref="Mandate:budget.m50", surface="cli", evaluation_time=now),
        access=access,
    )
    assert isinstance(mandate_res.card, GetMandateCard)
    assert mandate_res.card.scope == ()
    assert mandate_res.card.scope_count == 50
    assert mandate_res.card.scope_truncated is True
    assert mandate_res.card.scope_defaults is not None
    assert len(mandate_res.card.scope_overrides) == 1
    assert mandate_res.card.floor_path == ".cruxible/floor/ontology/mandates/budget.m50.yaml"
    mandate_bytes = len(
        compact_json(mandate_res.model_dump(mode="json"), default=str).encode("utf-8")
    )
    assert mandate_bytes <= _BUDGET_SUMMARY_BYTES, f"Mandate card too large: {mandate_bytes} B"

    # 3. orient(section="mandates") row also stays <= 4 KiB.
    rows = mandate_rows(instance, instance.accepted_coordinate(), evaluation_time=now)
    row = next(item for item in rows if item.mandate == "ProcedureMandate:budget.m50")
    assert row.scope == ()
    assert row.scope_count == 50
    assert row.scope_truncated is True
    assert len(compact_json(row.model_dump(mode="json"), default=str).encode("utf-8")) <= 1024


def test_70_capture_inbox_envelope_and_compact_run_state_meet_4kb_budget() -> None:
    now = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
    digests = tuple(f"sha256:{i:064x}" for i in range(70))
    first = InboxSighting(run_id="RUN-1", posted_at=now, source_capture_digests=digests)
    second = InboxSighting(
        run_id="RUN-2", posted_at=now + timedelta(minutes=5), source_capture_digests=digests
    )
    dedupe = "sha256:" + "a" * 64
    envelope = InboxItemEnvelope(
        item_id=inbox_item_id(dedupe),
        status="unread",
        line="Line:sec.scan",
        procedure="Procedure:sec.scan_proc",
        procedure_artifact_digest="sha256:" + "b" * 64,
        node_id="post_holds",
        occurrences=2,
        first_sighting=first,
        recent_sightings=(second, first),
        dedupe_key=dedupe,
        payload_digest="sha256:" + "c" * 64,
        payload_bytes=64,
    )
    compacted = _compact_envelope(envelope)
    assert len(compacted.recent_sightings[0].source_capture_digests) == (
        INBOX_SIGHTING_CAPTURES_PREVIEW
    )
    assert compacted.recent_sightings[0].source_capture_count == 70
    assert compacted.recent_sightings[0].source_captures_truncated is True
    assert compacted.first_sighting.source_capture_digests == ()
    assert compacted.first_sighting.source_capture_count == 70
    assert compacted.recent_sightings[1].source_capture_digests == ()
    inbox_bytes = len(compact_json(compacted.model_dump(mode="json"), default=str).encode("utf-8"))
    assert inbox_bytes <= _BUDGET_SUMMARY_BYTES, f"Inbox envelope too large: {inbox_bytes} B"

    # Compact wire Line run state collapses 100 outcomes, 50 children, and a 30 KiB result.
    big_egress = ProcedureTerminalEgress(
        node_id="write_claims",
        kind="claims",
        verdict="delivered",
        required_authority="settle",
        settle_outcome="settled",
        accepted_git_oid="b" * 40,
        proposal_id="sha256:" + "c" * 64,
        candidate_digest="sha256:" + "d" * 64,
        target_paths=tuple(f"claims/CLM-{idx:032x}.json" for idx in range(50)),
        children=tuple(
            ProcedureTerminalEgressChild(
                child_index=idx, item_key=f"k-{idx}", manifest_digest=f"sha256:{idx:064x}"
            )
            for idx in range(50)
        ),
    )
    raw_state = contracts.ProcedureRunState(
        run_id="RUN-0123456789abcdef0123456789abcdef",
        procedure_identity={"kind": "Procedure", "name": "sec.scan_proc"},
        procedure_artifact_digest="sha256:" + "9" * 64,
        bound_coordinate=_COORD,
        head_at_admission=_COORD,
        lane="current",
        evaluation_time="2026-12-10T12:00:00Z",
        status="succeeded",
        pending_inputs=[],
        outcomes=[{"sequence": i + 1, "event_kind": "claim_written"} for i in range(100)],
        next_operation={"kind": "terminal"},
        result={"rows": ["x" * 300 for _ in range(100)]},
        receipt_digest="sha256:" + "e" * 64,
        terminal_egress=[big_egress],
    )
    compact_state = _compact_run_state(raw_state)
    assert compact_state.outcomes == []
    assert compact_state.outcomes_count == 100
    assert compact_state.terminal_egress == []
    assert compact_state.terminal_egress_summary[0].children_count == 50
    assert compact_state.result_truncated is True
    run_bytes = len(
        compact_json(compact_state.model_dump(mode="json"), default=str).encode("utf-8")
    )
    assert run_bytes <= _BUDGET_SUMMARY_BYTES, f"Compact run state too large: {run_bytes} B"


def test_cli_compact_json_default_pretty_optin_and_inspect_export_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / ".cruxible").mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("CRUXIBLE_JSON_COMPACT", raising=False)
    monkeypatch.delenv("CRUXIBLE_JSON_PRETTY", raising=False)
    monkeypatch.delenv("CRUXIBLE_CLI_INLINE", raising=False)

    # Prepare a 16 KiB JSON capture body for `capture read`.
    body_obj = {"records": [{"id": f"r-{i:03d}", "payload": "z" * 120} for i in range(100)]}
    body_bytes = json.dumps(body_obj).encode("utf-8")
    body_sha = "sha256:" + hashlib.sha256(body_bytes).hexdigest()
    cap_digest = "sha256:" + "f" * 64

    capture_result = CaptureRead(
        capture_digest=cap_digest,
        coordinate=_COORD,
        status="verified",
        contract_address="capture-contracts/sec.feed.json",
        epistemic_grade="observed",
        citation_role="evidence",
        envelope=None,
        material=SourceDereferenceResult(
            source_handle_digest="sha256:" + "2" * 64,
            status="verified",
            commitment_verified=True,
            observed_commitment_digest=body_sha,
            material_kind="bytes",
            body_access=BodyAccessResult(
                status="available",
                content_digest=body_sha,
                byte_length=len(body_bytes),
                body_base64=base64.b64encode(body_bytes).decode("ascii"),
            ),
            coverage=CoverageDescriptor(),
        ),
    )

    big_proof_result = GetResult(
        ref="Procedure:budget.big_proc",
        kind="procedure",
        detail="proof",
        proof={"definition": {"nodes": [{"id": f"n-{i}", "body": "a" * 200} for i in range(60)]}},
        coordinate=GetCoordinate(git_oid="a" * 12, generation=5),
        evaluation_time=datetime(2026, 12, 10, 12, 0, tzinfo=UTC),
    )

    class _StubClient:
        def read_capture(self, _instance_id: str, _req: Any) -> CaptureRead:
            return capture_result

        def get(self, _instance_id: str, **_kwargs: Any) -> GetResult:
            return big_proof_result

    monkeypatch.setattr("cruxible_core.cli.commands._common._get_client", lambda: _StubClient())
    runner = CliRunner()
    base = ["--server-url", "http://stub.invalid", "--instance-id", "inst_stub"]

    # 1. `capture read --json` succeeds (no --json refusal) and exports decoded body + meta sidecar.
    cap_res = runner.invoke(cli, [*base, "capture", "read", cap_digest, "--json"])
    assert cap_res.exit_code == 0, cap_res.output
    assert cap_res.stdout.count("\n") == 1  # compact single-line JSON by default
    assert len(cap_res.stdout.encode("utf-8")) <= _BUDGET_RECEIPT_BYTES
    cap_receipt = json.loads(cap_res.stdout)
    assert cap_receipt["exported_to"].startswith(".cruxible/inspect/captures/CAP-")
    assert cap_receipt["exported_to"].endswith(".json")
    assert (tmp_path / cap_receipt["exported_to"]).read_bytes() == body_bytes
    assert (tmp_path / cap_receipt["meta_path"]).is_file()
    meta_doc = json.loads((tmp_path / cap_receipt["meta_path"]).read_text(encoding="utf-8"))
    assert meta_doc["body_omitted"] is True

    # 2. `capture read --metadata-only` omits base64 body and stays compact inline.
    meta_res = runner.invoke(cli, [*base, "capture", "read", cap_digest, "--metadata-only"])
    assert meta_res.exit_code == 0, meta_res.output
    assert len(meta_res.stdout.encode("utf-8")) <= 2_048
    meta_payload = json.loads(meta_res.stdout)
    assert meta_payload["body_omitted"] is True
    assert "body_base64" not in meta_res.stdout

    # 3. `capture read --inline` streams full base64 JSON to stdout.
    inline_res = runner.invoke(cli, [*base, "capture", "read", cap_digest, "--inline"])
    assert inline_res.exit_code == 0, inline_res.output
    inline_payload = json.loads(inline_res.stdout)
    assert inline_payload["material"]["body_access"]["byte_length"] == len(body_bytes)

    # 4. Heavy `get --detail proof --json` (> 8 KiB) exports pretty JSON + prints < 1 KiB receipt.
    proof_res = runner.invoke(
        cli, [*base, "get", "Procedure:budget.big_proc", "--detail", "proof", "--json"]
    )
    assert proof_res.exit_code == 0, proof_res.output
    assert proof_res.stdout.count("\n") == 1
    assert len(proof_res.stdout.encode("utf-8")) <= _BUDGET_RECEIPT_BYTES
    proof_receipt = json.loads(proof_res.stdout)
    exported = tmp_path / proof_receipt["exported_to"]
    assert exported.is_file()
    assert json.loads(exported.read_text(encoding="utf-8"))["detail"] == "proof"

    # 5. `--pretty` opt-in prints multi-line indented JSON.
    pretty_res = runner.invoke(
        cli, [*base, "--pretty", "capture", "read", cap_digest, "--metadata-only"]
    )
    assert pretty_res.exit_code == 0, pretty_res.output
    assert pretty_res.stdout.count("\n") > 5

    # 6. `--inline` on heavy `get --detail proof --json` keeps full JSON on stdout.
    proof_inline = runner.invoke(
        cli,
        [*base, "get", "Procedure:budget.big_proc", "--detail", "proof", "--json", "--inline"],
    )
    assert proof_inline.exit_code == 0, proof_inline.output
    assert len(proof_inline.stdout.encode("utf-8")) > 8 * 1024
    assert json.loads(proof_inline.stdout)["detail"] == "proof"


def test_schema_stub_meets_250_bytes_per_model_budget() -> None:
    envelopes = []
    sks = []
    for i in range(10):
        kind = f"budget.model_{i}"
        sks.append(OrientSubjectKind(kind=kind, rule="keys", keys=(f"{kind}.id",)))
        for field in ("id", "status", "owner", "summary"):
            rec = ClaimTypeInputRecord(
                predicate=f"{kind}.{field}",
                cardinality="one",
                value="enum[open, closed]" if field == "status" else "string",
            )
            envelopes.append(lower_claim_type_input(rec, tree={}).model_dump(mode="json"))

    rendered = render_schema_stub(envelopes, subject_kinds=sks)
    assert len(str(rendered).encode("utf-8")) <= 250 * 10
