"""W3C-1 tests for Line grant preview (sdk-line-grant-preview) and resolved authoring output.

Covers:
1. Non-mutating Line grant preview via BOTH ``pipe.plan(cx, ...)`` and
   ``cx.tx(dry_run=True)`` with ``tx.stage(...)``:
   - Default ``mandate="propose"`` on new bound Lines (W4A), explicit ``mandate="settle"``;
   - Shorthand expiry normalization (``"7d"`` -> ``"P7D"``) and computed ``expires_at``;
   - Per-field origin attribution (``explicit``, ``defaulted``, ``inferred``, ``inherited``);
   - Overlapping accepted Mandates (both other Lines covering the same ClaimTypes AND
     same-Line existing Mandates) plus explicit authority & expiry deltas on revision;
   - Zero ledger writes, zero proposals, and zero CAS blobs during preview.
2. Resolved authoring output for pipelines (``ResolvedProcedure``, ``ResolvedProvider``,
   ``ResolvedLine``, ``ResolvedProcedureMandate``) across:
   - Dry-run plans (``pipe.plan(...)`` and ``tx(dry_run=True)``),
   - Proposal reviews (``proposal.review()`` highlighting code, binding, authority, and
     expiry deltas + ``requires_admin`` + unified ``code_diff``), and
   - Accepted receipts (``tx.receipt.resolved``), verified byte-for-byte against
     independent readback at ``tx.receipt.accepted_coordinate`` on BOTH creation and
     subsequent revision, keeping proposed and accepted states strictly distinct.
"""

from __future__ import annotations

import importlib.util
import sys
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, ClassVar, Literal

import pytest
from fastapi.testclient import TestClient

import cruxible_client
from cruxible_client import (
    Cruxible,
    Emit,
    Field,
    LineGrantDelta,
    LineGrantPreview,
    OverlappingMandateInfo,
    Pipeline,
    Read,
    ResolvedAuthoringDefinition,
    ResolvedAuthoringMap,
    ResolvedLine,
    ResolvedProcedure,
    ResolvedProcedureMandate,
    ResolvedProvider,
    ResolvedReviewedProposal,
    Subject,
)
from cruxible_client.advanced import CaptureContractInput, CaptureContractInputRecord
from cruxible_client.contracts.canonical import canonical_bytes
from cruxible_client.contracts.procedure_mandates import (
    ProcedureMandate,
    procedure_mandate_digest,
)
from cruxible_client.contracts.procedures.artifacts import (
    ProcedureArtifact,
    procedure_artifact_digest,
)
from cruxible_client.contracts.procedures.line_specs import (
    LineSpec,
    line_spec_digest,
)
from cruxible_client.contracts.projection import AcceptedCoordinate
from cruxible_client.contracts.providers import NamedProviderBuild, provider_digest
from cruxible_client.transport.http import CruxibleClient
from cruxible_core.runtime.playbill_manager import get_playbill_manager
from tests.test_server.conftest import _fresh_playbill_http


class Ticket(Subject):
    kind: ClassVar[str] = "w3c.ticket"
    status: Annotated[
        Literal["open", "closed"],
        Field(role="observation", permitted_roles=("observation",), evidence="self"),
    ] = "open"


def _make_sdk(client: TestClient, instance_id: str, workspace: Path) -> Cruxible:
    transport = CruxibleClient(base_url="http://testserver")
    transport._client._client = client  # noqa: SLF001
    workspace.mkdir(parents=True, exist_ok=True)
    return Cruxible._from_client(  # noqa: SLF001
        transport,
        instance_id=instance_id,
        workspace=workspace,
        clock=lambda: datetime(2026, 12, 14, 12, 0, tzinfo=UTC),
    )


def _load_fn(path: Path, fn_name: str, mod_name: str) -> Any:
    spec = importlib.util.spec_from_file_location(mod_name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return getattr(mod, fn_name)


def _gen_seq(instance_id: str) -> int:
    inst = get_playbill_manager().get(instance_id)
    with inst.accepted_history_reader() as history:
        return int(history.sequence)


def _open_proposal_count(cx: Cruxible) -> int:
    listed = cx._client.list_proposals(cx._instance_id)  # noqa: SLF001
    return len(listed.entries)


def _cas_files(instance_id: str) -> list[str]:
    cas_root = get_playbill_manager().get(instance_id).root / "cas"
    return sorted(p.name for p in cas_root.rglob("*") if p.is_file())


def _assert_pipeline_readback_matches(
    cx: Cruxible,
    coord: AcceptedCoordinate,
    resolved: ResolvedAuthoringMap,
) -> None:
    """Verify every Procedure, Provider, Line, and Mandate in ``resolved`` against readback."""
    snap = cx.at(coord)
    assert resolved.coordinate == coord

    for proc_name, res_proc in resolved.procedures.items():
        got = snap.get(f"Procedure:{proc_name}", detail="proof").value
        assert isinstance(got, Mapping)
        readback = ProcedureArtifact.model_validate(got["artifact"])
        assert res_proc.artifact == readback
        assert res_proc.digest == procedure_artifact_digest(readback).tagged
        assert canonical_bytes(res_proc.artifact.model_dump(mode="json")) == canonical_bytes(
            readback.model_dump(mode="json")
        )
        assert res_proc.coordinate == coord

    for _prov_name, res_prov in resolved.providers.items():
        assert res_prov.build_key is not None
        got = snap.get(res_prov.identity, detail="proof").value
        assert isinstance(got, Mapping)
        readback = NamedProviderBuild.model_validate(got["envelope"])
        assert res_prov.artifact == readback
        assert res_prov.digest == provider_digest(readback).tagged
        assert res_prov.source_digest == readback.source_digest
        assert canonical_bytes(res_prov.artifact.model_dump(mode="json")) == canonical_bytes(
            readback.model_dump(mode="json")
        )
        assert res_prov.coordinate == coord

    for line_name, res_line in resolved.lines.items():
        got = snap.get(f"Line:{line_name}", detail="proof").value
        assert isinstance(got, Mapping)
        readback = LineSpec.model_validate(got["envelope"])
        assert res_line.artifact == readback
        assert res_line.digest == line_spec_digest(readback).tagged
        assert canonical_bytes(res_line.artifact.model_dump(mode="json")) == canonical_bytes(
            readback.model_dump(mode="json")
        )
        assert res_line.coordinate == coord

    for mandate_name, res_mandate in resolved.mandates.items():
        got = snap.get(f"ProcedureMandate:{mandate_name}", detail="proof").value
        assert isinstance(got, Mapping)
        readback = ProcedureMandate.model_validate(got["envelope"])
        assert res_mandate.artifact == readback
        assert res_mandate.digest == procedure_mandate_digest(readback).tagged
        assert res_mandate.expires_at == readback.expires_at
        assert canonical_bytes(res_mandate.artifact.model_dump(mode="json")) == canonical_bytes(
            readback.model_dump(mode="json")
        )
        assert res_mandate.coordinate == coord


def test_line_grant_preview_via_plan_and_dry_run_tx_zero_writes_and_overlaps(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Preview grants, overlaps, and deltas with zero writes/proposals/CAS mutations."""
    gen = _fresh_playbill_http(tmp_path / "server", monkeypatch, require_independent_approval=False)
    test_client, instance_id, _reviewer = next(gen)
    try:
        cx = _make_sdk(test_client, instance_id, tmp_path / "ws")
        with cx.tx(because="Seed Ticket schema and feed contract") as seed:
            seed.add_definitions(
                CaptureContractInput(
                    kind="capture_contract",
                    capture_contract=CaptureContractInputRecord(
                        name="w3c.feed",
                        shape="http_response",
                        grade="observed",
                    ),
                )
            )
            seed.schema(Ticket)

        reducer_file = tmp_path / "grant_preview_reducer.py"
        reducer_file.write_text(
            "import json\n\n"
            "def classify(feed) -> list[dict[str, str]]:\n"
            '    return [{"id": "t1", "status": "open"}]\n',
            encoding="utf-8",
        )
        classify_fn = _load_fn(reducer_file, "classify", "_w3c_grant_preview_reducer")

        pipe_a = Pipeline(
            "w3c.classify_a",
            inputs={
                "feed": Read.file(
                    "feed.json",
                    name="feed",
                    capture_contract="w3c.feed",
                    logical_source="w3c.feed",
                )
            },
            output=Emit(Ticket, fields=("status",), role="observation"),
            fn=classify_fn,
        )

        gen_before = _gen_seq(instance_id)
        props_before = _open_proposal_count(cx)
        cas_before = _cas_files(instance_id)

        # 1. pipe.plan(cx, ...) default mandate="propose" preview
        plan_propose = pipe_a.plan(cx, line_name="w3c.classify_a", expires="7d")
        assert isinstance(plan_propose.grant, LineGrantPreview)
        g = plan_propose.grant
        assert g.line_name == "w3c.classify_a"
        assert g.mandate == "propose"
        assert g.max_authority == "propose"
        assert g.action == "created"
        assert g.expires == "P7D"
        assert g.expires_at == datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
        assert g.targets == ("w3c.ticket",)
        assert g.predicates == ("w3c.ticket.status",)
        assert g.requires_admin is True
        assert g.source_digest is not None
        assert g.code_source == "grant_preview_reducer.py"
        assert g.attribution["grants"] == "defaulted"
        assert g.attribution["expires"] == "explicit"
        assert g.attribution["code"] == "inferred"
        assert g.overlapping_mandates == ()
        assert g.deltas == ()
        assert "[ADMIN REQUIRED]" in str(g)
        assert g.to_dict()["mandate"] == "propose"

        # plan.resolved is populated and strictly provisional (coordinate=None)
        assert isinstance(plan_propose.resolved, ResolvedAuthoringMap)
        assert plan_propose.resolved.coordinate is None
        assert plan_propose.resolved.get_procedure("w3c.classify_a") is not None
        assert plan_propose.resolved.get_provider("w3c.classify_a.provider") is not None
        assert plan_propose.resolved.get_line("w3c.classify_a") is not None
        assert plan_propose.resolved.get_mandate("w3c.classify_a.mandate") is not None

        # 2. Explicit mandate="settle" preview via pipe.plan(...)
        plan_settle = pipe_a.plan(
            cx,
            line_name="w3c.classify_a",
            mandate="settle",
            expires="14d",
        )
        assert plan_settle.grant is not None
        assert plan_settle.grant.mandate == "settle"
        assert plan_settle.grant.max_authority == "settle"
        assert plan_settle.grant.expires == "P14D"
        assert plan_settle.grant.attribution["grants"] == "explicit"
        assert any(s.get("claim_type") == "w3c.ticket.status" for s in plan_settle.grant.scope)

        # 3. Preview via cx.tx(dry_run=True) with tx.stage(...)
        with cx.tx(because="Dry-run line grant preview", dry_run=True) as dry_tx:
            dry_tx.stage(pipe_a, line_name="w3c.classify_a", expires="7d")
        assert dry_tx.receipt is not None
        assert dry_tx.receipt.status == "would_accept"
        assert dry_tx.receipt.accepted_coordinate is None
        assert len(dry_tx.receipt.grants) == 1
        assert dry_tx.receipt.grants[0].mandate == "propose"
        assert dry_tx.receipt.grants[0].expires == "P7D"
        assert dry_tx.receipt.resolved.coordinate is None
        assert dry_tx.receipt.resolved.get_mandate("w3c.classify_a.mandate") is not None

        # Confirm ZERO mutations, ZERO proposals, and ZERO CAS writes across all 3 previews!
        assert _gen_seq(instance_id) == gen_before
        assert _open_proposal_count(cx) == props_before
        assert _cas_files(instance_id) == cas_before

        # 4. Accept Line A with explicit mandate="settle", expires="30d"
        with cx.tx(because="Install Line A with settle mandate") as tx_a:
            tx_a.stage(pipe_a, line_name="w3c.classify_a", mandate="settle", expires="30d")
        assert tx_a.receipt is not None and tx_a.receipt.status == "accepted"

        # 5. Preview a SECOND Line B targeting the same ClaimType -> detects overlapping mandate!
        pipe_b = Pipeline(
            "w3c.classify_b",
            inputs={
                "feed": Read.file(
                    "feed.json",
                    name="feed",
                    capture_contract="w3c.feed",
                    logical_source="w3c.feed",
                )
            },
            output=Emit(Ticket, fields=("status",), role="observation"),
            fn=classify_fn,
        )
        plan_b = pipe_b.plan(cx, line_name="w3c.classify_b", mandate="settle", expires="7d")
        assert plan_b.grant is not None
        assert len(plan_b.grant.overlapping_mandates) == 1
        overlap = plan_b.grant.overlapping_mandates[0]
        assert isinstance(overlap, OverlappingMandateInfo)
        assert overlap.line_name == "w3c.classify_a"
        assert overlap.mandate_name == "w3c.classify_a.mandate"
        assert overlap.grants == "settle"
        assert overlap.same_line is False
        assert overlap.overlapping_predicates == ("w3c.ticket.status",)

        # 6. Preview a REVISION of Line A demoting settle -> propose and shortening expiry!
        rev_plan = pipe_a.plan(cx, line_name="w3c.classify_a", mandate="propose", expires="7d")
        assert rev_plan.grant is not None
        assert rev_plan.grant.action == "revised"
        assert any(o.same_line for o in rev_plan.grant.overlapping_mandates)
        delta_by_field = {d.field: d for d in rev_plan.grant.deltas}
        assert isinstance(delta_by_field["grants"], LineGrantDelta)
        assert delta_by_field["grants"].before == "settle"
        assert delta_by_field["grants"].after == "propose"
        assert "expires_at" in delta_by_field
        assert rev_plan.grant.attribution["grants"] == "explicit"
        assert rev_plan.grant.attribution["expires"] == "explicit"
    finally:
        gen.close()


def test_resolved_authoring_output_creation_review_accept_readback_and_revision_parity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify resolved Procedure/Provider/Line/Mandate across dry-run, review, accept, revision."""
    # Confirm all W3C-1 primary public exports are present on cruxible_client.
    for sym in (
        "Emit",
        "LineGrantDelta",
        "LineGrantPreview",
        "OverlappingMandateInfo",
        "Pipeline",
        "Read",
        "ResolvedLine",
        "ResolvedProcedure",
        "ResolvedProcedureMandate",
        "ResolvedProvider",
        "ReviewedProviderCodeDiff",
    ):
        assert sym in cruxible_client.__all__
        assert getattr(cruxible_client, sym) is not None

    gen = _fresh_playbill_http(tmp_path / "server", monkeypatch, require_independent_approval=False)
    test_client, instance_id, _reviewer = next(gen)
    try:
        cx = _make_sdk(test_client, instance_id, tmp_path / "ws")
        with cx.tx(because="Seed Ticket schema and feed contract") as seed:
            seed.add_definitions(
                CaptureContractInput(
                    kind="capture_contract",
                    capture_contract=CaptureContractInputRecord(
                        name="w3c.feed",
                        shape="http_response",
                        grade="observed",
                    ),
                )
            )
            seed.schema(Ticket)

        code_file = tmp_path / "gate_reducer.py"
        code_file.write_text(
            "def decide(feed) -> list[dict[str, str]]:\n"
            '    return [{"id": "t1", "status": "open"}]\n',
            encoding="utf-8",
        )
        decide_v1 = _load_fn(code_file, "decide", "_w3c_gate_v1")
        pipe_v1 = Pipeline(
            "w3c.gate",
            inputs={
                "feed": Read.file(
                    "feed.json",
                    name="feed",
                    capture_contract="w3c.feed",
                    logical_source="w3c.feed",
                )
            },
            output=Emit(Ticket, fields=("status",), role="observation"),
            fn=decide_v1,
        )

        # 1. Creation proposal (accept="never"): proposed != accepted!
        with cx.tx(because="Propose v1 pipeline for review", accept="never") as prop_tx:
            prop_tx.stage(pipe_v1, line_name="w3c.gate", expires="7d")
        assert prop_tx.receipt is not None
        assert prop_tx.receipt.status == "proposed"
        assert prop_tx.receipt.accepted_coordinate is None
        assert prop_tx.receipt.resolved.coordinate is None
        assert prop_tx.receipt.proposal_id is not None

        # Review pending creation proposal: requires_admin, code_diff, resolved views + attribution.
        review_v1 = cx.proposal(prop_tx.receipt.proposal_id).review()
        assert isinstance(review_v1, ResolvedReviewedProposal)
        assert review_v1.requires_admin is True
        assert review_v1.code_diff is not None
        assert 'status": "open"' in review_v1.code_diff
        assert review_v1.resolved.coordinate is None

        r_proc = review_v1.resolved.get_procedure("w3c.gate")
        r_prov = review_v1.resolved.get_provider("w3c.gate.provider")
        r_line = review_v1.resolved.get_line("w3c.gate")
        r_mandate = review_v1.resolved.get_mandate("w3c.gate.mandate")
        assert isinstance(r_proc, ResolvedProcedure)
        assert isinstance(r_prov, ResolvedProvider)
        assert isinstance(r_line, ResolvedLine)
        assert isinstance(r_mandate, ResolvedProcedureMandate)
        for item in (r_proc, r_prov, r_line, r_mandate):
            assert isinstance(item, ResolvedAuthoringDefinition)
            assert item.action == "created"
            assert item.coordinate is None
        assert r_prov.requires_admin is True
        assert r_prov.artifact_kind == "cas_python"
        assert r_prov.attribution["source_digest"] == "inferred"
        assert r_mandate.grants == "propose"
        assert r_mandate.attribution["grants"] == "defaulted"
        assert r_mandate.attribution["expires_at"] == "explicit"
        # Alias lookups work alongside typed getters.
        assert review_v1.resolved["Procedure:w3c.gate"] == r_proc
        assert review_v1.resolved["Line:w3c.gate"] == r_line
        assert review_v1.resolved["Provider:w3c.gate.provider"] == r_prov
        assert review_v1.resolved["Mandate:w3c.gate.mandate"] == r_mandate
        assert review_v1.resolved["ProcedureMandate:w3c.gate.mandate"] == r_mandate

        # 2. Accepted creation receipt: hydrated byte-for-byte against independent readback!
        with cx.tx(because="Accept v1 pipeline") as create_tx:
            create_tx.stage(pipe_v1, line_name="w3c.gate", expires="7d")
        assert create_tx.receipt is not None
        assert create_tx.receipt.status == "accepted"
        coord1 = create_tx.receipt.accepted_coordinate
        assert isinstance(coord1, AcceptedCoordinate)
        assert create_tx.receipt.resolved.coordinate == coord1
        assert len(create_tx.receipt.resolved.procedures) == 1
        assert len(create_tx.receipt.resolved.providers) == 1
        assert len(create_tx.receipt.resolved.lines) == 1
        assert len(create_tx.receipt.resolved.mandates) == 1
        _assert_pipeline_readback_matches(cx, coord1, create_tx.receipt.resolved)

        # 3. Revise reducer code v1 -> v2 and extend Mandate expiry to 21d!
        code_file.write_text(
            "def decide(feed) -> list[dict[str, str]]:\n"
            '    return [{"id": "t1", "status": "closed"}]\n',
            encoding="utf-8",
        )
        decide_v2 = _load_fn(code_file, "decide", "_w3c_gate_v2")
        pipe_v2 = Pipeline(
            "w3c.gate",
            inputs={
                "feed": Read.file(
                    "feed.json",
                    name="feed",
                    capture_contract="w3c.feed",
                    logical_source="w3c.feed",
                )
            },
            output=Emit(Ticket, fields=("status",), role="observation"),
            fn=decide_v2,
            description="Revised gate pipeline v2.",
        )

        # 3a. Revision proposal review highlights code, binding, and expiry deltas!
        with cx.tx(because="Propose v2 pipeline revision", accept="never") as rev_prop_tx:
            rev_prop_tx.stage(pipe_v2, line_name="w3c.gate", expires="21d")
        assert rev_prop_tx.receipt is not None
        assert rev_prop_tx.receipt.status == "proposed"
        assert rev_prop_tx.receipt.proposal_id is not None
        assert rev_prop_tx.receipt.resolved.coordinate is None

        rev_review = cx.proposal(rev_prop_tx.receipt.proposal_id).review()
        assert rev_review.requires_admin is True
        assert rev_review.code_diff is not None
        assert '-    return [{"id": "t1", "status": "open"}]' in rev_review.code_diff
        assert '+    return [{"id": "t1", "status": "closed"}]' in rev_review.code_diff
        assert rev_review.resolved.coordinate is None

        rev_prov = rev_review.resolved.get_provider("w3c.gate.provider")
        rev_line = rev_review.resolved.get_line("w3c.gate")
        rev_mandate = rev_review.resolved.get_mandate("w3c.gate.mandate")
        assert rev_prov is not None and rev_prov.action == "revised"
        assert rev_line is not None and rev_line.action == "revised"
        assert rev_mandate is not None and rev_mandate.action == "revised"
        assert rev_mandate.attribution["grants"] == "inherited"
        assert rev_mandate.attribution["expires_at"] == "explicit"
        delta_categories = {d.category for d in rev_review.policy_deltas}
        assert "code" in delta_categories
        assert "bindings" in delta_categories
        assert "expiry" in delta_categories
        assert any(d.field == "source_digest" for d in rev_prov.policy_deltas)
        assert any(d.field == "expires_at" for d in rev_mandate.policy_deltas)

        # 3b. Accept revision and verify receipt.resolved matches readback at coord2 byte-for-byte!
        with cx.tx(because="Accept v2 pipeline revision") as rev_accept_tx:
            rev_accept_tx.stage(pipe_v2, line_name="w3c.gate", expires="21d")
        assert rev_accept_tx.receipt is not None
        assert rev_accept_tx.receipt.status == "accepted"
        coord2 = rev_accept_tx.receipt.accepted_coordinate
        assert isinstance(coord2, AcceptedCoordinate)
        assert coord2.git_oid != coord1.git_oid
        _assert_pipeline_readback_matches(cx, coord2, rev_accept_tx.receipt.resolved)

        accepted_rev_prov = rev_accept_tx.receipt.resolved.get_provider("w3c.gate.provider")
        accepted_rev_mandate = rev_accept_tx.receipt.resolved.get_mandate("w3c.gate.mandate")
        assert accepted_rev_prov is not None
        assert accepted_rev_prov.action == "revised"
        assert any(d.field == "source_digest" for d in accepted_rev_prov.policy_deltas)
        assert accepted_rev_mandate is not None
        assert accepted_rev_mandate.action == "revised"
        assert accepted_rev_mandate.attribution["grants"] == "inherited"
        assert accepted_rev_mandate.attribution["expires_at"] == "explicit"
        assert any(d.field == "expires_at" for d in accepted_rev_mandate.policy_deltas)
    finally:
        gen.close()
