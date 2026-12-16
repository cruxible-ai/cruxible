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

import dataclasses
import hashlib
import importlib.util
import json
import sys
import zipfile
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import MappingProxyType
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
from cruxible_client.advanced import PipelineError
from cruxible_client.contracts.authoring.inputs import (
    CaptureContractInput,
    CaptureContractInputRecord,
    ProcedureMandateInput,
)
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
    *,
    target_line_name: str | None = None,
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

    readback_lines: dict[str, LineSpec] = {}
    for line_name, res_line in resolved.lines.items():
        got = snap.get(f"Line:{line_name}", detail="proof").value
        assert isinstance(got, Mapping)
        readback = LineSpec.model_validate(got["envelope"])
        readback_lines[line_name] = readback
        assert res_line.artifact == readback
        assert res_line.digest == line_spec_digest(readback).tagged
        assert canonical_bytes(res_line.artifact.model_dump(mode="json")) == canonical_bytes(
            readback.model_dump(mode="json")
        )
        assert res_line.coordinate == coord

    if target_line_name is not None:
        assert target_line_name in readback_lines, (
            f"Expected target Line:{target_line_name} in resolved.lines ({sorted(readback_lines)})"
        )
    checked_line_name = (
        target_line_name
        if target_line_name is not None
        else (next(iter(readback_lines)) if len(readback_lines) == 1 else None)
    )
    checked_line_bindings = (
        {b.build.target.qualified for b in readback_lines[checked_line_name].bindings.values()}
        if checked_line_name is not None
        else None
    )

    for _prov_name, res_prov in resolved.providers.items():
        assert res_prov.build_key is not None
        if checked_line_bindings is not None:
            assert res_prov.identity in checked_line_bindings, (
                f"ResolvedProvider {res_prov.identity} does not match pinned bindings of "
                f"Line:{checked_line_name} ({sorted(checked_line_bindings)})"
            )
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

        # An unchanged authored scope must compare equal to the compiled pins.
        from cruxible_client.authoring.automation import _mandate_scope_to_authoring
        from cruxible_client.authoring.resolved_output import (
            _mandate_deltas,
            _summarize_mandate_scope,
            compute_mandate_policy_deltas,
        )

        prior = tx_a.receipt.resolved.mandates["w3c.classify_a.mandate"].artifact
        assert prior is not None
        staged = ProcedureMandateInput(
            kind="procedure_mandate",
            name=prior.identity.name,
            line_name=prior.line.target.name,
            grants=prior.grants,
            namespace=prior.namespace,
            subject_creation=prior.subject_creation,
            scope=_mandate_scope_to_authoring(prior.scope),
            valid_from=prior.valid_from,
            expires_at=prior.expires_at,
            suspended=True,
        )
        staged_delta = _mandate_deltas(
            prior,
            staged,
            valid_from=prior.valid_from,
            expires_at=prior.expires_at,
            scope=_summarize_mandate_scope(staged),
        )
        assert [(d.field, d.before, d.after) for d in staged_delta] == [("suspended", False, True)]
        assert staged_delta == compute_mandate_policy_deltas(
            prior, prior.model_copy(update={"suspended": True})
        )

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
        # A demotion clears settle scope. Both grant and resolved previews must show it.
        resolved = rev_plan.resolved.mandates["w3c.classify_a.mandate"]
        scope_change = next(d for d in resolved.policy_deltas if d.field == "scope")
        assert scope_change.before[0]["claim_type"] == "w3c.ticket.status"
        assert scope_change.after == ()
        assert delta_by_field["scope"].before == scope_change.before
        assert delta_by_field["scope_predicates"].after == ()
        with cx.tx(because="Preview withdrawal", dry_run=True) as dry:
            dry.stage(pipe_a, line_name="w3c.classify_a", mandate="propose", expires="7d")
        assert dry.receipt is not None and dry.receipt.status == "would_accept"
        assert scope_change in dry.receipt.resolved.mandates[prior.identity.name].policy_deltas
        with cx.tx(because="Propose withdrawal of settlement", accept="never") as proposed:
            proposed.stage(pipe_a, line_name="w3c.classify_a", mandate="propose", expires="7d")
        assert proposed.receipt is not None and proposed.receipt.proposal_id is not None
        review = cx.proposal(proposed.receipt.proposal_id).review()
        with cx.tx(because="Withdraw settlement") as accepted:
            accepted.stage(pipe_a, line_name="w3c.classify_a", mandate="propose", expires="7d")
        assert accepted.receipt is not None and accepted.receipt.accepted_coordinate is not None
        for output in (review.resolved, accepted.receipt.resolved):
            assert (
                dry.receipt.resolved.lines["w3c.classify_a"].policy_deltas
                == output.lines["w3c.classify_a"].policy_deltas
            )
            revised = output.mandates[prior.identity.name]
            assert scope_change in revised.policy_deltas
            assert revised.scope == ()
        _assert_pipeline_readback_matches(
            cx, accepted.receipt.accepted_coordinate, accepted.receipt.resolved
        )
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

        with cx.tx(because="Preview v2", dry_run=True, accept="never") as dry_revision:
            dry_revision.stage(pipe_v2, line_name="w3c.gate", expires="21d")
        assert dry_revision.receipt is not None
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
        # Historical readback pinned to coord1 remains byte-identical after coord2 lands.
        _assert_pipeline_readback_matches(cx, coord1, create_tx.receipt.resolved)

        preview = dry_revision.receipt.resolved
        assert preview.coordinate is None
        assert dry_revision.receipt.status == "would_await_approval"
        assert "pipeline_preview" not in rev_accept_tx.receipt.outcome.model_dump()
        accepted_line = rev_accept_tx.receipt.resolved.lines["w3c.gate"].artifact
        assert accepted_line is not None
        changed = {d.field: d.after for d in preview.lines["w3c.gate"].policy_deltas}
        assert changed["procedure"] == accepted_line.procedure.artifact_digest
        binding = accepted_line.bindings["reduce"]
        receipt = rev_accept_tx.receipt
        assert receipt.grants[0].provider_digest == binding.build.artifact_digest
        assert receipt.grants[0].to_dict()["provider_digest"] == binding.build.artifact_digest
        assert dataclasses.asdict(receipt)["resolved"] == receipt.resolved
        assert receipt.model_dump(mode="python")["status"] == "accepted"
        for payload in (receipt.to_dict(), receipt.model_dump(mode="json")):
            serialized = json.loads(json.dumps(payload))
            assert serialized["grants"][0]["provider_digest"] == binding.build.artifact_digest
            assert serialized["resolved"]["definitions"]
            assert serialized["outcome"]["accepted_coordinate"] == coord2.model_dump(mode="json")
        assert changed["bindings"]["reduce"] == f"{binding.build.target.name}#{binding.operation}"
        for compiled in (rev_review.resolved, rev_accept_tx.receipt.resolved):
            assert preview.lines["w3c.gate"].bindings == compiled.lines["w3c.gate"].bindings
            assert (
                preview.lines["w3c.gate"].policy_deltas == compiled.lines["w3c.gate"].policy_deltas
            )
            assert (
                preview.procedures["w3c.gate"].policy_deltas
                == compiled.procedures["w3c.gate"].policy_deltas
            )
        for view in (
            preview,
            rev_prop_tx.receipt.resolved,
            rev_review.resolved,
            rev_accept_tx.receipt.resolved,
        ):
            line = view.lines["w3c.gate"]
            assert {d.field for d in line.policy_deltas} == {"procedure", "bindings"}
            assert line.attribution["bindings"] == "inferred"
            assert view.providers["w3c.gate.provider"].policy_deltas == rev_prov.policy_deltas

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


def _write_minimal_schema3_wheel(
    wheel_path: Path,
    *,
    cx: Cruxible,
    pipe: Pipeline,
    dist_name: str,
    version: str,
    provider_id: str,
) -> Path:
    """Write a valid schema-3 provider wheel archive directly in memory (zero subprocess)."""
    from cruxible_client.authoring.pipeline import _synth_to_inputs
    from cruxible_client.contracts.authoring.inputs import lower_authoring_input
    from cruxible_client.contracts.capture_contract_inputs import lower_capture_contract_input
    from cruxible_client.contracts.captures import parse_capture_contract, render_capture_contract
    from cruxible_client.contracts.procedures.line_specs import declared_kind
    from cruxible_client.contracts.provider_registration import (
        DeclaredOperation,
        OperationSource,
        PackageRegistration,
        ProviderDeclares,
        RegistrationResource,
    )
    from cruxible_client.contracts.shapes import Contract, parse_contract
    from cruxible_core.authoring.lowering import _render_contract_member

    bound = pipe._resolve_for_staging(cx, strict_drift=True)  # noqa: SLF001
    compiled = _synth_to_inputs(bound, strict_drift=True)
    plan = bound.plan(cx)
    contracts: list[Contract] = []
    capture_kinds: list[Any] = []
    tree: dict[str, bytes] = {}
    for defn in compiled:
        if getattr(defn, "kind", None) == "contract":
            payload = lower_authoring_input(defn)
            cpath, cbytes, _ = _render_contract_member(payload, tree=tree)
            tree[cpath] = cbytes
            contracts.append(parse_contract(cbytes, path=cpath))
        elif getattr(defn, "kind", None) == "capture_contract":
            lowered_cc = lower_capture_contract_input(defn.capture_contract)
            cc_bytes = render_capture_contract(lowered_cc)
            dk = declared_kind(
                parse_capture_contract(
                    cc_bytes, path=f"capture-contracts/{defn.capture_contract.name}.json"
                )
            )
            if dk is not None:
                capture_kinds.append(dk)

    # Include the accepted input CaptureContract w3c.feed.
    inst = get_playbill_manager().get(cx._instance_id)  # noqa: SLF001
    feed_raw = inst.blob_at(inst.accepted_coordinate().git_oid, "capture-contracts/w3c.feed.json")
    assert feed_raw is not None
    feed_dk = declared_kind(
        parse_capture_contract(feed_raw, path="capture-contracts/w3c.feed.json")
    )
    if feed_dk is not None:
        capture_kinds.append(feed_dk)

    contracts.sort(key=lambda c: (c.name.encode("utf-8"), c.version))
    capture_kinds.sort(key=lambda ck: ck.name.encode("utf-8"))

    from cruxible_client.contracts._provider_shared import (
        ProviderDistributionRef,
        ProviderImplementationManifest,
        ProviderRuntimeManifest,
    )

    pkg = dist_name.replace("-", "_")
    dist_info = f"{pkg}-{version}.dist-info"
    manifest_model = ProviderRuntimeManifest(
        schema_version=2,
        provider_id=provider_id,
        distribution=ProviderDistributionRef(name=dist_name, version=version),
        supported_protocol_majors=(1,),
        implementations=(
            ProviderImplementationManifest(
                entrypoint=f"{pkg}.provider:reduce",
                backends=("local_env",),
                deterministic=True,
            ),
        ),
    )
    manifest_bytes = manifest_model.model_dump_json().encode("utf-8")
    manifest_sha = "sha256:" + hashlib.sha256(manifest_bytes).hexdigest()
    reg = PackageRegistration(
        schema_version=3,
        manifest=RegistrationResource(path="manifest.json", digest=manifest_sha),
        operations=(
            DeclaredOperation.model_validate(
                {
                    "name": "reduce",
                    "description": "Reduce feed into ticket rows.",
                    "source": OperationSource(path=f"{pkg}/provider.py").model_dump(mode="json"),
                    "serves": [plan.capability_name],
                    "in": plan.input_contract,
                    "out": plan.output_contract,
                    "effect": "pure",
                    "entrypoint": f"{pkg}.provider:reduce",
                }
            ),
        ),
        declares=ProviderDeclares(
            contracts=tuple(contracts),
            capture_kinds=tuple(capture_kinds),
        ),
    )
    metadata = (
        "Metadata-Version: 2.1\n"
        f"Name: {dist_name}\n"
        f"Version: {version}\n"
        "Requires-Dist: cruxible-provider-runtime>=0.1.0\n"
    )
    entry_points = f"[cruxible.providers]\nreduce = {pkg}.provider:reduce\n"
    wheel_meta = "Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
    with zipfile.ZipFile(wheel_path, "w") as zf:
        zf.writestr(f"{pkg}/__init__.py", "")
        zf.writestr(f"{pkg}/provider.py", "def reduce(feed):\n    return []\n")
        zf.writestr(f"{pkg}/manifest.json", manifest_bytes)
        zf.writestr(f"{pkg}/registration.json", reg.model_dump_json(by_alias=True))
        zf.writestr(f"{dist_info}/METADATA", metadata)
        zf.writestr(f"{dist_info}/WHEEL", wheel_meta)
        zf.writestr(f"{dist_info}/entry_points.txt", entry_points)
        zf.writestr(f"{dist_info}/RECORD", "")
    return wheel_path


def test_grant_preview_valid_from_parity_invalid_spans_and_resolved_origins_wheel_digests(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding #9: valid_from parity, identical invalid-span refusal, accurate origins & digests."""
    from pydantic import ValidationError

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

        # Two reducers: one WITH a docstring (inferred description) and one WITHOUT (defaulted).
        documented_file = tmp_path / "documented_reducer.py"
        documented_file.write_text(
            "def classify_doc(feed) -> list[dict[str, str]]:\n"
            '    """Classify tickets from feed."""\n'
            '    return [{"id": "t1", "status": "open"}]\n',
            encoding="utf-8",
        )
        undocumented_file = tmp_path / "undocumented_reducer.py"
        undocumented_file.write_text(
            "def classify_plain(feed) -> list[dict[str, str]]:\n"
            '    return [{"id": "t1", "status": "open"}]\n',
            encoding="utf-8",
        )
        doc_fn = _load_fn(documented_file, "classify_doc", "_w3c_f9_doc_reducer")
        plain_fn = _load_fn(undocumented_file, "classify_plain", "_w3c_f9_plain_reducer")

        feed_input = {
            "feed": Read.file(
                "feed.json",
                name="feed",
                capture_contract="w3c.feed",
                logical_source="w3c.feed",
            )
        }
        pipe_explicit_desc = Pipeline(
            "w3c.f9_explicit",
            inputs=feed_input,
            output=Emit(Ticket, fields=("status",), role="observation"),
            fn=plain_fn,
            description="Explicitly authored description.",
        )
        pipe_inferred_desc = Pipeline(
            "w3c.f9_inferred",
            inputs=feed_input,
            output=Emit(Ticket, fields=("status",), role="observation"),
            fn=doc_fn,
        )
        pipe_defaulted_desc = Pipeline(
            "w3c.f9_defaulted",
            inputs=feed_input,
            output=Emit(Ticket, fields=("status",), role="observation"),
            fn=plain_fn,
        )

        # 1. Exact valid_from anchoring & 12w/7d parity between preview, dry-run, and lowering!
        # Anchor valid_from 2 days away from now (reproducing the exact 2-day discrepancy case).
        custom_valid_from = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
        expected_12w_expiry = custom_valid_from + timedelta(weeks=12)

        plan_12w = pipe_explicit_desc.plan(
            cx,
            line_name="w3c.f9_explicit",
            valid_from=custom_valid_from,
            expires="12w",
            provider_name="custom.f9.provider",
        )
        assert plan_12w.grant is not None
        assert plan_12w.grant.valid_from == custom_valid_from
        assert plan_12w.grant.expires == "P12W"
        assert plan_12w.grant.expires_at == expected_12w_expiry
        assert plan_12w.grant.attribution["valid_from"] == "explicit"

        with cx.tx(because="Dry-run valid_from + 12w", dry_run=True) as dry_12w:
            dry_12w.stage(
                pipe_explicit_desc,
                line_name="w3c.f9_explicit",
                valid_from=custom_valid_from,
                expires="12w",
                provider_name="custom.f9.provider",
            )
        assert dry_12w.receipt is not None
        assert dry_12w.receipt.grants[0].valid_from == custom_valid_from
        assert dry_12w.receipt.grants[0].expires_at == expected_12w_expiry
        dry_mandate = dry_12w.receipt.resolved.get_mandate("w3c.f9_explicit.mandate")
        assert dry_mandate is not None
        assert dry_mandate.valid_from == custom_valid_from
        assert dry_mandate.expires_at == expected_12w_expiry
        assert dry_mandate.attribution["valid_from"] == "explicit"

        # Accept live and verify the lowered/accepted ProcedureMandate matches preview EXACTLY!
        with cx.tx(because="Accept valid_from + 12w") as live_12w:
            live_12w.stage(
                pipe_explicit_desc,
                line_name="w3c.f9_explicit",
                valid_from=custom_valid_from,
                expires="12w",
                provider_name="custom.f9.provider",
            )
        assert live_12w.receipt is not None and live_12w.receipt.status == "accepted"
        coord_12w = live_12w.receipt.accepted_coordinate
        assert coord_12w is not None
        accepted_m_proof = (
            cx.at(coord_12w).get("ProcedureMandate:w3c.f9_explicit.mandate", detail="proof").value
        )
        assert isinstance(accepted_m_proof, Mapping)
        accepted_mandate = ProcedureMandate.model_validate(accepted_m_proof["envelope"])
        assert accepted_mandate.valid_from == custom_valid_from
        assert accepted_mandate.expires_at == expected_12w_expiry
        assert plan_12w.grant.expires_at == accepted_mandate.expires_at
        assert dry_mandate.expires_at == accepted_mandate.expires_at
        _assert_pipeline_readback_matches(cx, coord_12w, live_12w.receipt.resolved)

        # 2. Unsupported duration units/spellings refused identically in preview AND lowering!
        for bad_span in ("5m", "30s", "2mo", "5x", "0d", "P1Y", "bogus"):
            with pytest.raises(PipelineError, match="invalid"):
                pipe_defaulted_desc.plan(cx, line_name="w3c.f9_bad", expires=bad_span)
            with pytest.raises(ValidationError):
                ProcedureMandateInput(
                    name="w3c.f9_bad.mandate",
                    line_name="w3c.f9_bad",
                    grants="propose",
                    expires=bad_span,
                )

        # 3. Accurate attribution origins (explicit vs inferred vs defaulted — never hardcoded!).
        r_proc_exp = plan_12w.resolved.get_procedure("w3c.f9_explicit")
        r_prov_exp = plan_12w.resolved.get_provider("custom.f9.provider")
        assert r_proc_exp is not None
        assert r_proc_exp.attribution["description"] == "explicit"
        assert r_proc_exp.attribution["targets"] == "explicit"
        assert r_prov_exp is not None
        assert r_prov_exp.attribution["provider_name"] == "explicit"

        plan_inf = pipe_inferred_desc.plan(cx, line_name="w3c.f9_inferred", expires="7d")
        r_proc_inf = plan_inf.resolved.get_procedure("w3c.f9_inferred")
        r_prov_inf = plan_inf.resolved.get_provider("w3c.f9_inferred.provider")
        r_m_inf = plan_inf.resolved.get_mandate("w3c.f9_inferred.mandate")
        assert r_proc_inf is not None and r_proc_inf.attribution["description"] == "inferred"
        assert r_prov_inf is not None and r_prov_inf.attribution["provider_name"] == "inferred"
        assert r_m_inf is not None and r_m_inf.attribution["valid_from"] == "defaulted"

        plan_def = pipe_defaulted_desc.plan(cx, line_name="w3c.f9_defaulted", expires="7d")
        r_proc_def = plan_def.resolved.get_procedure("w3c.f9_defaulted")
        assert r_proc_def is not None and r_proc_def.attribution["description"] == "defaulted"

        # 4. Distinct wheel_digest vs supplied source_digest on cas_wheel Providers!
        whl_path = _write_minimal_schema3_wheel(
            tmp_path / "f9_wheel_prov-0.1.0-py3-none-any.whl",
            cx=cx,
            pipe=pipe_defaulted_desc,
            dist_name="f9-wheel-prov",
            version="0.1.0",
            provider_id="w3c.f9.wheel_provider",
        )
        wheel_sha = "sha256:" + hashlib.sha256(whl_path.read_bytes()).hexdigest()
        supplied_src_sha = "sha256:" + hashlib.sha256(undocumented_file.read_bytes()).hexdigest()
        assert wheel_sha != supplied_src_sha

        # 4a. Wheel WITHOUT wheel_source: wheel_digest set, source_digest is None (not conflated!).
        plan_whl_only = pipe_defaulted_desc.plan(
            cx,
            line_name="w3c.f9_whl_only",
            code=whl_path,
            expires="7d",
        )
        assert plan_whl_only.grant is not None
        assert plan_whl_only.grant.wheel_digest == wheel_sha
        assert plan_whl_only.grant.source_digest is None
        rp_whl_only = plan_whl_only.resolved.get_provider("w3c.f9.wheel_provider")
        assert rp_whl_only is not None
        assert rp_whl_only.artifact_kind == "cas_wheel"
        assert rp_whl_only.wheel_digest == wheel_sha
        assert rp_whl_only.source_digest is None
        assert rp_whl_only.attribution["wheel_digest"] == "explicit"
        assert "source_digest" not in rp_whl_only.attribution

        # 4b. Wheel WITH wheel_source: wheel_digest != source_digest in dry-run AND proposal review!
        plan_whl_src = pipe_defaulted_desc.plan(
            cx,
            line_name="w3c.f9_whl_src",
            code=whl_path,
            wheel_source=undocumented_file,
            expires="7d",
        )
        assert plan_whl_src.grant is not None
        assert plan_whl_src.grant.wheel_digest == wheel_sha
        assert plan_whl_src.grant.source_digest == supplied_src_sha
        rp_whl_src = plan_whl_src.resolved.get_provider("w3c.f9.wheel_provider")
        assert rp_whl_src is not None
        assert rp_whl_src.wheel_digest == wheel_sha
        assert rp_whl_src.source_digest == supplied_src_sha
        assert rp_whl_src.attribution["wheel_digest"] == "explicit"
        assert rp_whl_src.attribution["source_digest"] == "explicit"

        # Propose (accept="never") so daemon lowers into NamedProviderBuild with ProviderCasWheelPin
        # without requiring wheel venv installation, and verify proposal review parity!
        with cx.tx(because="Propose wheel with wheel_source", accept="never") as prop_whl_tx:
            prop_whl_tx.stage(
                pipe_defaulted_desc,
                line_name="w3c.f9_whl_src",
                code=whl_path,
                wheel_source=undocumented_file,
                expires="7d",
            )
        assert prop_whl_tx.receipt is not None and prop_whl_tx.receipt.proposal_id is not None
        whl_review = cx.proposal(prop_whl_tx.receipt.proposal_id).review()
        rev_rp = whl_review.resolved.get_provider("w3c.f9.wheel_provider")
        assert rev_rp is not None
        assert rev_rp.artifact_kind == "cas_wheel"
        assert rev_rp.wheel_digest == wheel_sha
        assert rev_rp.source_digest == supplied_src_sha
        assert rev_rp.wheel_digest != rev_rp.source_digest
        assert rev_rp.attribution["wheel_digest"] == "explicit"
        assert rev_rp.attribution["source_digest"] == "explicit"
    finally:
        gen.close()


def test_absent_predecessor_wheel_deltas_preserve_source_vs_wheel_attribution(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R2 Medium #8a: absent predecessor never misclassifies source_digest as wheel_digest."""
    from cruxible_client.authoring.resolved_output import (
        compute_provider_policy_deltas,
        resolved_from_proposal_review,
    )
    from cruxible_client.contracts.proposal_summary import ReviewedProviderCodeDiff

    gen = _fresh_playbill_http(tmp_path / "server", monkeypatch, require_independent_approval=False)
    test_client, instance_id, _reviewer_key = next(gen)
    try:
        cx = _make_sdk(test_client, instance_id, tmp_path / "ws")
        with cx.tx(because="Seed schema for wheel delta attribution test") as seed:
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

        src_v1 = tmp_path / "m8_wheel_v1.py"
        src_v1.write_text(
            "def reduce_fn(feed: bytes) -> list[dict]:\n"
            '    return [{"id": "t1", "status": "open"}]\n',
            encoding="utf-8",
        )
        src_v2 = tmp_path / "m8_wheel_v2.py"
        src_v2.write_text(
            "def reduce_fn(feed: bytes) -> list[dict]:\n"
            '    return [{"id": "t1", "status": "closed"}]\n',
            encoding="utf-8",
        )
        fn_v2 = _load_fn(src_v2, "reduce_fn", "_w3c_m8_wheel_v2")
        pipe = Pipeline(
            "w3c.m8_wheel",
            inputs={"feed": Read.file("feed.json", capture_contract="w3c.feed")},
            output=Emit(Ticket, fields=("status",), role="observation"),
            fn=fn_v2,
        )
        whl_v2 = _write_minimal_schema3_wheel(
            tmp_path / "m8_wheel_prov-0.2.0-py3-none-any.whl",
            cx=cx,
            pipe=pipe,
            dist_name="m8-wheel-prov",
            version="0.2.0",
            provider_id="w3c.m8.wheel_provider",
        )
        wheel_v2_sha = "sha256:" + hashlib.sha256(whl_v2.read_bytes()).hexdigest()
        src_v1_sha = "sha256:" + hashlib.sha256(src_v1.read_bytes()).hexdigest()
        src_v2_sha = "sha256:" + hashlib.sha256(src_v2.read_bytes()).hexdigest()
        prior_wheel_sha = "sha256:" + hashlib.sha256(b"prior-wheel-v1-bytes").hexdigest()

        # Propose wheel v2 with supplied wheel_source so daemon lowers a real NamedProviderBuild.
        with cx.tx(because="Propose wheel v2 with supplied source", accept="never") as tx_v2:
            tx_v2.stage(
                pipe,
                line_name="w3c.m8_wheel",
                code=whl_v2,
                wheel_source=src_v2,
                expires="7d",
            )
        assert tx_v2.receipt is not None and tx_v2.receipt.proposal_id is not None
        review_v2 = cx.proposal(tx_v2.receipt.proposal_id).review()
        rp_v2 = review_v2.resolved.get_provider("w3c.m8.wheel_provider")
        assert rp_v2 is not None and rp_v2.artifact is not None
        after_build = rp_v2.artifact

        # 1. Direct call with before=None and ONLY previous_source_digest (supplied source):
        #    MUST NOT emit a bogus wheel_digest delta using src_v1_sha!
        deltas_src_only = compute_provider_policy_deltas(
            None,
            after_build,
            previous_source_digest=src_v1_sha,
        )
        by_field_src_only = {d.field: d for d in deltas_src_only}
        assert "wheel_digest" not in by_field_src_only, deltas_src_only
        assert by_field_src_only["source_digest"].before == src_v1_sha
        assert by_field_src_only["source_digest"].after == src_v2_sha

        # 2. Direct call with before=None and BOTH previous_wheel_digest and previous_source_digest:
        deltas_both = compute_provider_policy_deltas(
            None,
            after_build,
            previous_source_digest=src_v1_sha,
            previous_wheel_digest=prior_wheel_sha,
        )
        by_field_both = {d.field: d for d in deltas_both}
        assert by_field_both["wheel_digest"].before == prior_wheel_sha
        assert by_field_both["wheel_digest"].after == wheel_v2_sha
        assert by_field_both["source_digest"].before == src_v1_sha
        assert by_field_both["source_digest"].after == src_v2_sha

        # 3. Simulated revision ProposalReview where base_semantic_artifact is absent (new build
        #    key path) and code_diffs carries distinct predecessor_wheel_digest &
        #    predecessor_source_digest: review resolves BOTH deltas cleanly without conflation!
        raw_review = review_v2.details
        synth_diff = ReviewedProviderCodeDiff(
            provider="w3c.m8.wheel_provider",
            build=after_build.build_key,
            action="revised",
            artifact_kind="cas_wheel",
            source_digest=src_v2_sha,
            predecessor_source_digest=src_v1_sha,
            wheel_digest=wheel_v2_sha,
            predecessor_wheel_digest=prior_wheel_sha,
            filename=whl_v2.name,
        )
        revised_review = raw_review.model_copy(update={"code_diffs": (synth_diff,)})
        res_map, all_deltas = resolved_from_proposal_review(revised_review)
        rev_prov = res_map.get_provider("w3c.m8.wheel_provider")
        assert rev_prov is not None
        assert rev_prov.action == "revised"
        rev_by_field = {d.field: d for d in rev_prov.policy_deltas}
        assert rev_by_field["wheel_digest"].before == prior_wheel_sha
        assert rev_by_field["wheel_digest"].after == wheel_v2_sha
        assert rev_by_field["source_digest"].before == src_v1_sha
        assert rev_by_field["source_digest"].after == src_v2_sha
        assert any(d.field == "wheel_digest" for d in all_deltas)
        assert any(d.field == "source_digest" for d in all_deltas)
    finally:
        gen.close()


def test_grant_preview_and_resolved_output_share_single_clock_read(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R2 Medium #8b: ticking clock keeps preview & resolved valid_from/expires_at identical."""
    gen = _fresh_playbill_http(tmp_path / "server", monkeypatch, require_independent_approval=False)
    test_client, instance_id, _reviewer_key = next(gen)
    try:
        base_clock = datetime(2026, 12, 14, 12, 0, 0, tzinfo=UTC)
        ticks = {"count": 0}

        def _ticking_clock() -> datetime:
            now = base_clock + timedelta(seconds=ticks["count"])
            ticks["count"] += 1
            return now

        transport = CruxibleClient(base_url="http://testserver")
        transport._client._client = test_client  # noqa: SLF001
        ws = tmp_path / "ws"
        ws.mkdir(parents=True, exist_ok=True)
        cx = Cruxible._from_client(  # noqa: SLF001
            transport,
            instance_id=instance_id,
            workspace=ws,
            clock=_ticking_clock,
        )
        with cx.tx(because="Seed schema for single clock read test") as seed:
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

        reducer_file = tmp_path / "m8_clock_reducer.py"
        reducer_file.write_text(
            "def reduce_fn(feed: bytes) -> list[dict]:\n"
            '    return [{"id": "t1", "status": "open"}]\n',
            encoding="utf-8",
        )
        fn = _load_fn(reducer_file, "reduce_fn", "_w3c_m8_clock_reducer")
        pipe = Pipeline(
            "w3c.m8_clock",
            inputs={"feed": Read.file("feed.json")},
            output=Emit(Ticket, fields=("status",), role="observation"),
            fn=fn,
        )

        # 1. pipe.plan(): clock advances +1s on every call (including internal HTTP calls
        #    between preview & resolved output); preview & resolved MUST share one clock read!
        before_plan_ticks = ticks["count"]
        plan = pipe.plan(cx, line_name="w3c.m8_clock", expires="7d")
        plan_ticks = ticks["count"] - before_plan_ticks
        assert plan_ticks > 1, "clock must tick across multiple seconds during plan()"
        assert plan.grant is not None
        mandate_plan = plan.resolved.get_mandate("w3c.m8_clock.mandate")
        assert mandate_plan is not None
        assert plan.grant.valid_from == mandate_plan.valid_from
        assert plan.grant.expires_at == mandate_plan.expires_at

        # 2. tx(dry_run=True) with tx.stage(): preview & resolved MUST share a single clock read!
        before_tx_ticks = ticks["count"]
        with cx.tx(because="Dry-run clock parity", dry_run=True) as tx:
            tx.stage(pipe, line_name="w3c.m8_clock", expires="7d")
        tx_ticks = ticks["count"] - before_tx_ticks
        assert tx_ticks > 1, "clock must tick across multiple seconds during dry-run stage()"
        assert tx.receipt is not None
        assert len(tx.receipt.grants) == 1
        mandate_tx = tx.receipt.resolved.get_mandate("w3c.m8_clock.mandate")
        assert mandate_tx is not None
        assert tx.receipt.grants[0].valid_from == mandate_tx.valid_from
        assert tx.receipt.grants[0].expires_at == mandate_tx.expires_at
    finally:
        gen.close()


def test_b1_multi_line_targeted_code_revision_and_inherited_origins(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B1 + M1 + M4: multi-Line v1 -> v2 -> v3 targeting one Line keeps provider/origins exact."""
    gen = _fresh_playbill_http(tmp_path / "server", monkeypatch, require_independent_approval=False)
    test_client, instance_id, _reviewer = next(gen)
    try:
        cx = _make_sdk(test_client, instance_id, tmp_path / "ws")
        with cx.tx(because="Seed Ticket schema and feed contract for multi-Line B1") as seed:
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

        code_file = tmp_path / "ml_reducer.py"
        code_file.write_text(
            "def classify(feed) -> list[dict[str, str]]:\n"
            '    return [{"id": "t1", "status": "open"}]\n',
            encoding="utf-8",
        )
        fn_v1 = _load_fn(code_file, "classify", "_w3c_b1_ml_v1")
        pipe_v1 = Pipeline(
            "w3c.ml",
            inputs={
                "feed": cx.file_input(
                    "feed",
                    capture_contract="w3c.feed",
                    logical_source="w3c.feed",
                )
            },
            output=Emit(Ticket, fields=("status",), role="observation"),
            fn=fn_v1,
            description="Shared multi-Line pipeline.",
        )

        # Install two sibling Lines (w3c.ml_a and w3c.ml_b) sharing the same Procedure & Provider.
        with cx.tx(because="Install ml_a and ml_b on v1") as init_tx:
            init_tx.stage(
                pipe_v1,
                line_name="w3c.ml_a",
                parameters={"path": "a.json"},
                expires="30d",
            )
            init_tx.stage(
                pipe_v1,
                line_name="w3c.ml_b",
                parameters={"path": "b.json"},
                expires="30d",
            )
        assert init_tx.receipt is not None and init_tx.receipt.status == "accepted"
        coord_v1 = init_tx.receipt.accepted_coordinate
        assert coord_v1 is not None
        _assert_pipeline_readback_matches(cx, coord_v1, init_tx.receipt.resolved)
        v1_prov = init_tx.receipt.resolved.providers["w3c.ml.provider"]
        assert v1_prov.artifact is not None and v1_prov.build_key is not None
        v1_build = v1_prov.artifact
        v1_key = v1_prov.build_key

        def _revise_ml_a(
            *,
            tag: str,
            status_value: str,
            expected_prev_build: NamedProviderBuild,
        ) -> tuple[AcceptedCoordinate, ResolvedAuthoringMap, NamedProviderBuild]:
            code_file.write_text(
                "def classify(feed) -> list[dict[str, str]]:\n"
                f"    # revision {tag}\n"
                f'    return [{{"id": "t1", "status": "{status_value}"}}]\n',
                encoding="utf-8",
            )
            fn_next = _load_fn(code_file, "classify", f"_w3c_b1_ml_{tag}")
            pipe_next = Pipeline(
                "w3c.ml",
                inputs={
                    "feed": cx.file_input(
                        "feed",
                        capture_contract="w3c.feed",
                        logical_source="w3c.feed",
                    )
                },
                output=Emit(Ticket, fields=("status",), role="observation"),
                fn=fn_next,
                description="Shared multi-Line pipeline.",
            )

            # 1. Local plan()
            plan = pipe_next.plan(cx, line_name="w3c.ml_a")
            assert plan.resolved is not None
            plan_prov = plan.resolved.providers["w3c.ml.provider"]
            assert plan_prov.build_key is None
            assert plan_prov.action == "revised"
            assert plan_prov.predecessor == expected_prev_build
            assert {d.field for d in plan_prov.policy_deltas} == {"source_digest"}
            assert plan_prov.policy_deltas[0].before == expected_prev_build.source_digest

            # 2. Dry run (compiled pins) + bounded client RPC check during commit()
            get_batch_calls: list[object] = []
            orig_get_batch = cx._client.get_batch  # noqa: SLF001

            def _spy_get_batch(inst: str, *, request: object) -> object:
                get_batch_calls.append(request)
                return orig_get_batch(inst, request=request)  # type: ignore[arg-type]

            dry_tx = cx.tx(because=f"Dry run ml_a {tag}", dry_run=True)
            dry_tx.stage(pipe_next, line_name="w3c.ml_a")
            cx._client.get_batch = _spy_get_batch  # type: ignore[method-assign]  # noqa: SLF001
            try:
                dry_tx.commit()
            finally:
                cx._client.get_batch = orig_get_batch  # type: ignore[method-assign]  # noqa: SLF001
            assert not get_batch_calls, "dry_run commit must not issue extra get_batch calls"
            assert dry_tx.receipt is not None
            assert dry_tx.receipt.status == "would_accept"
            assert dry_tx.receipt.resolved.coordinate is None
            dry_res = dry_tx.receipt.resolved
            dry_prov = dry_res.providers["w3c.ml.provider"]
            assert dry_prov.build_key is not None
            assert dry_prov.build_key != expected_prev_build.build_key
            assert dry_prov.predecessor == expected_prev_build
            assert dry_prov.policy_deltas == plan_prov.policy_deltas
            assert json.dumps(dry_res.to_dict())

            # 3. Proposal review (accept="never")
            with cx.tx(because=f"Propose ml_a {tag}", accept="never") as prop_tx:
                prop_tx.stage(pipe_next, line_name="w3c.ml_a")
            assert prop_tx.receipt is not None and prop_tx.receipt.proposal_id is not None
            review = cx.proposal(prop_tx.receipt.proposal_id).review()
            rev_prov = review.resolved.providers["w3c.ml.provider"]
            assert rev_prov.build_key == dry_prov.build_key
            assert rev_prov.policy_deltas == plan_prov.policy_deltas
            assert dry_res.lines["w3c.ml_a"].bindings == review.resolved.lines["w3c.ml_a"].bindings
            assert (
                dry_res.lines["w3c.ml_a"].policy_deltas
                == review.resolved.lines["w3c.ml_a"].policy_deltas
            )

            # 4. Accept + bounded hydration RPC check (at most 2 get_batch calls)
            accept_tx = cx.tx(because=f"Accept ml_a {tag}")
            accept_tx.stage(pipe_next, line_name="w3c.ml_a")
            get_batch_calls.clear()
            cx._client.get_batch = _spy_get_batch  # type: ignore[method-assign]  # noqa: SLF001
            try:
                accept_tx.commit()
            finally:
                cx._client.get_batch = orig_get_batch  # type: ignore[method-assign]  # noqa: SLF001
            assert len(get_batch_calls) <= 2, (
                f"expected <=2 get_batch calls, got {len(get_batch_calls)}"
            )
            assert accept_tx.receipt is not None and accept_tx.receipt.status == "accepted"
            coord = accept_tx.receipt.accepted_coordinate
            assert coord is not None
            acc_res = accept_tx.receipt.resolved
            acc_prov = acc_res.providers["w3c.ml.provider"]
            assert acc_prov.artifact is not None
            assert acc_prov.build_key == dry_prov.build_key == rev_prov.build_key
            assert acc_prov.predecessor == expected_prev_build
            assert acc_prov.policy_deltas == plan_prov.policy_deltas == rev_prov.policy_deltas
            assert acc_res.lines["w3c.ml_a"].bindings == dry_res.lines["w3c.ml_a"].bindings
            assert (
                acc_res.lines["w3c.ml_a"].policy_deltas
                == dry_res.lines["w3c.ml_a"].policy_deltas
                == review.resolved.lines["w3c.ml_a"].policy_deltas
            )

            # Untargeted carried Line:w3c.ml_b and its Mandate stay on v1 with inherited origins.
            for view in (plan.resolved, dry_res, acc_res):
                line_b = view.lines["w3c.ml_b"]
                assert line_b.action == "unchanged"
                assert line_b.policy_deltas == ()
                assert line_b.bindings["reduce"] == f"w3c.ml.provider/{v1_key}#reduce"
                for attr_key in (
                    "name",
                    "procedure_name",
                    "max_authority",
                    "bindings",
                    "parameters",
                ):
                    assert line_b.attribution[attr_key] == "inherited"
                mandate_b = view.mandates["w3c.ml_b.mandate"]
                assert mandate_b.action == "unchanged"
                assert mandate_b.policy_deltas == ()
                for attr_key in (
                    "grants",
                    "valid_from",
                    "expires_at",
                    "namespace",
                    "scope",
                    "subject_creation",
                    "suspended",
                ):
                    assert mandate_b.attribution[attr_key] == "inherited"
                assert view.procedures["w3c.ml"].action == "unchanged"
                assert view.procedures["w3c.ml"].policy_deltas == ()

            # 5. Pinned readback matches accepted receipt byte-for-byte.
            _assert_pipeline_readback_matches(cx, coord, acc_res, target_line_name="w3c.ml_a")
            return coord, acc_res, acc_prov.artifact

        coord_v2, acc_v2, v2_build = _revise_ml_a(
            tag="v2",
            status_value="closed",
            expected_prev_build=v1_build,
        )
        coord_v3, acc_v3, v3_build = _revise_ml_a(
            tag="v3",
            status_value="open",
            expected_prev_build=v2_build,
        )
        assert v3_build.build_key != v2_build.build_key != v1_build.build_key
        assert coord_v3.git_oid != coord_v2.git_oid != coord_v1.git_oid

        # Historical readback pinned to coord_v1 and coord_v2 still holds after coord_v3 lands.
        _assert_pipeline_readback_matches(
            cx, coord_v1, init_tx.receipt.resolved, target_line_name="w3c.ml_a"
        )
        _assert_pipeline_readback_matches(cx, coord_v2, acc_v2, target_line_name="w3c.ml_a")
        _assert_pipeline_readback_matches(cx, coord_v3, acc_v3, target_line_name="w3c.ml_a")
    finally:
        gen.close()


def test_b2_b3_b4_m1_m2_m4_resolved_policy_parity_and_roundtrip_matrix(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """End-to-end B2, B3, B4, M1, M2, M4 parity, JSON safety, roundtrip, and bounded preflight."""
    from cruxible_client.authoring.automation import _mandate_scope_to_authoring
    from cruxible_client.authoring.resolved_output import (
        _line_deltas,
        resolved_from_pipeline_staging,
    )
    from cruxible_client.contracts.authoring.inputs import ProcedureInput
    from cruxible_client.contracts.mandate_scope import MandateValueCondition
    from cruxible_core.service.authoring import write_verbs

    class TriageTicket(Subject):
        kind: ClassVar[str] = "w3c.triage"
        status: Annotated[
            Literal["open", "closed"],
            Field(role="observation", permitted_roles=("observation",), evidence="self"),
        ] = "open"
        severity: Annotated[
            Literal["low", "high"],
            Field(role="observation", permitted_roles=("observation",), evidence="self"),
        ] = "low"

    gen = _fresh_playbill_http(tmp_path / "server", monkeypatch, require_independent_approval=False)
    test_client, instance_id, _reviewer = next(gen)
    try:
        cx = _make_sdk(test_client, instance_id, tmp_path / "ws")
        with cx.tx(because="Seed TriageTicket schema and feed contract") as seed:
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
            seed.schema(TriageTicket)

        # ---- Part A: B3 + M1 (reversed multi-predicate scope, same-predicate edit, demotion) ----
        triage_file = tmp_path / "triage_reducer.py"
        triage_file.write_text(
            "def triage(feed) -> list[dict[str, str]]:\n"
            '    return [{"id": "t1", "status": "open", "severity": "high"}]\n',
            encoding="utf-8",
        )
        triage_fn = _load_fn(triage_file, "triage", "_w3c_matrix_triage")
        triage_pipe = Pipeline(
            "w3c.triage_pipe",
            inputs={
                "feed": Read.file(
                    "feed.json",
                    name="feed",
                    capture_contract="w3c.feed",
                    logical_source="w3c.feed",
                )
            },
            output=Emit(
                TriageTicket,
                fields=("status", "severity"),
                role="observation",
                create="if_absent",
            ),
            fn=triage_fn,
            description="Triage multi-predicate pipeline.",
        )

        with cx.tx(because="Install settle triage pipeline") as create_triage:
            create_triage.stage(
                triage_pipe,
                line_name="w3c.triage_pipe",
                mandate="settle",
                expires="30d",
            )
        assert create_triage.receipt is not None and create_triage.receipt.status == "accepted"
        triage_coord1 = create_triage.receipt.accepted_coordinate
        assert triage_coord1 is not None
        _assert_pipeline_readback_matches(cx, triage_coord1, create_triage.receipt.resolved)
        prior_triage_m = create_triage.receipt.resolved.mandates["w3c.triage_pipe.mandate"].artifact
        assert prior_triage_m is not None and len(prior_triage_m.scope) == 2

        # A1 (B3): Renew with identical reversed scope= -> ZERO scope delta across all 5 surfaces!
        reversed_scope = list(reversed(_mandate_scope_to_authoring(prior_triage_m.scope)))
        assert (
            reversed_scope[0].claim_type
            != _mandate_scope_to_authoring(prior_triage_m.scope)[0].claim_type
        )
        anchor_valid_from = prior_triage_m.valid_from
        plan_rev_scope = triage_pipe.plan(
            cx,
            line_name="w3c.triage_pipe",
            renew_mandate=True,
            scope=reversed_scope,
            valid_from=anchor_valid_from,
            expires="45d",
        )
        assert plan_rev_scope.grant is not None
        assert all(
            d.field not in ("scope", "scope_predicates") for d in plan_rev_scope.grant.deltas
        )
        assert all(
            d.field != "scope"
            for d in plan_rev_scope.resolved.mandates["w3c.triage_pipe.mandate"].policy_deltas
        )
        assert plan_rev_scope.grant.attribution["scope"] == "explicit"

        with cx.tx(because="Dry run reversed scope renewal", dry_run=True) as dry_rev_scope:
            dry_rev_scope.stage(
                triage_pipe,
                line_name="w3c.triage_pipe",
                renew_mandate=True,
                scope=reversed_scope,
                valid_from=anchor_valid_from,
                expires="45d",
            )
        assert dry_rev_scope.receipt is not None
        with cx.tx(because="Propose reversed scope renewal", accept="never") as prop_rev_scope:
            prop_rev_scope.stage(
                triage_pipe,
                line_name="w3c.triage_pipe",
                renew_mandate=True,
                scope=reversed_scope,
                valid_from=anchor_valid_from,
                expires="45d",
            )
        assert prop_rev_scope.receipt is not None and prop_rev_scope.receipt.proposal_id is not None
        review_rev_scope = cx.proposal(prop_rev_scope.receipt.proposal_id).review()
        with cx.tx(because="Accept reversed scope renewal") as acc_rev_scope:
            acc_rev_scope.stage(
                triage_pipe,
                line_name="w3c.triage_pipe",
                renew_mandate=True,
                scope=reversed_scope,
                valid_from=anchor_valid_from,
                expires="45d",
            )
        assert (
            acc_rev_scope.receipt is not None
            and acc_rev_scope.receipt.accepted_coordinate is not None
        )
        expected_rev_deltas = review_rev_scope.resolved.mandates[
            "w3c.triage_pipe.mandate"
        ].policy_deltas
        assert {d.field for d in expected_rev_deltas} == {"expires_at"}
        for view in (
            plan_rev_scope.resolved,
            dry_rev_scope.receipt.resolved,
            prop_rev_scope.receipt.resolved,
            review_rev_scope.resolved,
            acc_rev_scope.receipt.resolved,
        ):
            assert view.mandates["w3c.triage_pipe.mandate"].policy_deltas == expected_rev_deltas
            assert json.dumps(view.to_dict())
        # Mandate-only renewal with unchanged code produces NO false bindings delta (B4) and
        # marks unchanged Procedure/Provider/Line as action="unchanged" (M4).
        for view in (
            plan_rev_scope.resolved,
            dry_rev_scope.receipt.resolved,
            prop_rev_scope.receipt.resolved,
            acc_rev_scope.receipt.resolved,
        ):
            assert view.procedures["w3c.triage_pipe"].action == "unchanged"
            assert view.procedures["w3c.triage_pipe"].policy_deltas == ()
            assert view.providers["w3c.triage_pipe.provider"].action == "unchanged"
            assert view.providers["w3c.triage_pipe.provider"].policy_deltas == ()
            assert view.lines["w3c.triage_pipe"].action == "unchanged"
            assert view.lines["w3c.triage_pipe"].policy_deltas == ()
        _assert_pipeline_readback_matches(
            cx, acc_rev_scope.receipt.accepted_coordinate, acc_rev_scope.receipt.resolved
        )

        # A2 (B3): Same-predicate scope value edit IS reported identically across all 5 surfaces!
        narrowed_scope = [
            item.model_copy(update={"value": MandateValueCondition(to=("closed",))})
            if item.claim_type == "w3c.triage.status"
            else item
            for item in reversed_scope
        ]
        plan_narrow = triage_pipe.plan(
            cx,
            line_name="w3c.triage_pipe",
            renew_mandate=True,
            scope=narrowed_scope,
            valid_from=anchor_valid_from,
            expires="45d",
        )
        assert plan_narrow.grant is not None
        assert any(d.field == "scope" for d in plan_narrow.grant.deltas)
        assert all(d.field != "scope_predicates" for d in plan_narrow.grant.deltas)
        with cx.tx(because="Dry run narrowed scope", dry_run=True) as dry_narrow:
            dry_narrow.stage(
                triage_pipe,
                line_name="w3c.triage_pipe",
                renew_mandate=True,
                scope=narrowed_scope,
                valid_from=anchor_valid_from,
                expires="45d",
            )
        with cx.tx(because="Propose narrowed scope", accept="never") as prop_narrow:
            prop_narrow.stage(
                triage_pipe,
                line_name="w3c.triage_pipe",
                renew_mandate=True,
                scope=narrowed_scope,
                valid_from=anchor_valid_from,
                expires="45d",
            )
        assert prop_narrow.receipt is not None and prop_narrow.receipt.proposal_id is not None
        review_narrow = cx.proposal(prop_narrow.receipt.proposal_id).review()
        with cx.tx(because="Accept narrowed scope") as acc_narrow:
            acc_narrow.stage(
                triage_pipe,
                line_name="w3c.triage_pipe",
                renew_mandate=True,
                scope=narrowed_scope,
                valid_from=anchor_valid_from,
                expires="45d",
            )
        assert acc_narrow.receipt is not None and acc_narrow.receipt.accepted_coordinate is not None
        narrow_deltas = review_narrow.resolved.mandates["w3c.triage_pipe.mandate"].policy_deltas
        assert {d.field for d in narrow_deltas} == {"scope"}
        for view in (
            plan_narrow.resolved,
            dry_narrow.receipt.resolved,
            prop_narrow.receipt.resolved,
            review_narrow.resolved,
            acc_narrow.receipt.resolved,
        ):
            assert view.mandates["w3c.triage_pipe.mandate"].policy_deltas == narrow_deltas
        _assert_pipeline_readback_matches(
            cx, acc_narrow.receipt.accepted_coordinate, acc_narrow.receipt.resolved
        )

        # Reversed/duplicate subject_creation order also produces zero delta in _mandate_deltas.
        from cruxible_client.authoring.resolved_output import (
            _mandate_deltas,
            _summarize_mandate_scope,
        )

        multi_create_before = prior_triage_m.model_copy(
            update={"subject_creation": ("w3c.alpha", "w3c.triage")}
        )
        multi_create_input = ProcedureMandateInput(
            kind="procedure_mandate",
            name=multi_create_before.identity.name,
            line_name=multi_create_before.line.target.name,
            grants=multi_create_before.grants,
            namespace=multi_create_before.namespace,
            subject_creation=("w3c.triage", "w3c.alpha", "w3c.triage"),
            scope=reversed_scope,
            valid_from=multi_create_before.valid_from,
            expires_at=multi_create_before.expires_at,
        )
        assert (
            _mandate_deltas(
                multi_create_before,
                multi_create_input,
                valid_from=multi_create_before.valid_from,
                expires_at=multi_create_before.expires_at,
                scope=_summarize_mandate_scope(multi_create_input),
            )
            == ()
        )

        # A3 (M1): Demotion settle -> propose with create="if_absent" reports "inferred" origins!
        plan_demote = triage_pipe.plan(
            cx,
            line_name="w3c.triage_pipe",
            mandate="propose",
            expires="14d",
        )
        assert plan_demote.grant is not None
        assert plan_demote.grant.attribution["grants"] == "explicit"
        assert plan_demote.grant.attribution["scope"] == "inferred"
        assert plan_demote.grant.attribution["subject_creation"] == "inferred"
        assert plan_demote.grant.attribution["namespace"] == "inferred"
        with cx.tx(because="Dry run demote attribution", dry_run=True) as dry_demote:
            dry_demote.stage(
                triage_pipe, line_name="w3c.triage_pipe", mandate="propose", expires="14d"
            )
        with cx.tx(because="Propose demote attribution", accept="never") as prop_demote:
            prop_demote.stage(
                triage_pipe, line_name="w3c.triage_pipe", mandate="propose", expires="14d"
            )
        assert prop_demote.receipt is not None and prop_demote.receipt.proposal_id is not None
        review_demote = cx.proposal(prop_demote.receipt.proposal_id).review()
        with cx.tx(because="Accept demote attribution") as acc_demote:
            acc_demote.stage(
                triage_pipe, line_name="w3c.triage_pipe", mandate="propose", expires="14d"
            )
        assert acc_demote.receipt is not None and acc_demote.receipt.accepted_coordinate is not None
        for view in (
            plan_demote.resolved,
            dry_demote.receipt.resolved,
            review_demote.resolved,
            acc_demote.receipt.resolved,
        ):
            m_attr = view.mandates["w3c.triage_pipe.mandate"].attribution
            assert m_attr["grants"] == "explicit"
            assert m_attr["scope"] == "inferred"
            assert m_attr["subject_creation"] == "inferred"
            assert m_attr["namespace"] == "inferred"
            assert m_attr["suspended"] == "inherited"

        # A4 (M1): Direct staging verification for suspended=True and activation_policy change.
        accepted_triage_m = acc_demote.receipt.resolved.mandates["w3c.triage_pipe.mandate"].artifact
        assert accepted_triage_m is not None
        bound_triage = triage_pipe._resolve_for_staging(cx)  # noqa: SLF001
        synth_triage = bound_triage._synthesize(strict_drift=True)  # noqa: SLF001
        changed_spec = synth_triage.procedure_sequence.spec().model_copy(
            update={"activation": "drain"}
        )
        susp_res = resolved_from_pipeline_staging(
            cx,
            pipe=bound_triage,
            compiled_defs=(
                ProcedureInput(kind="procedure", spec=changed_spec),
                ProcedureMandateInput(
                    kind="procedure_mandate",
                    name=accepted_triage_m.identity.name,
                    line_name=accepted_triage_m.line.target.name,
                    grants=accepted_triage_m.grants,
                    namespace=accepted_triage_m.namespace,
                    valid_from=accepted_triage_m.valid_from,
                    expires_at=accepted_triage_m.expires_at,
                    suspended=True,
                ),
            ),
            grant_preview=None,
            resolved_code=None,
            base_coordinate=acc_demote.receipt.accepted_coordinate,
        )
        assert susp_res.procedures["w3c.triage_pipe"].attribution["activation_policy"] == "explicit"
        assert susp_res.mandates["w3c.triage_pipe.mandate"].attribution["suspended"] == "explicit"
        assert {d.field for d in susp_res.mandates["w3c.triage_pipe.mandate"].policy_deltas} == {
            "suspended"
        }

        # ---- Part B: B4 (unchanged re-stage on dry_run=True and live tx) ----
        unchanged_calls: list[object] = []
        orig_get_batch = cx._client.get_batch  # noqa: SLF001

        def _count_batch(inst: str, *, request: object) -> object:
            unchanged_calls.append(request)
            return orig_get_batch(inst, request=request)  # type: ignore[arg-type]

        # Re-stage the exact current demoted propose pipeline (status == "unchanged").
        dry_unchanged = cx.tx(because="Dry run unchanged pipeline", dry_run=True)
        dry_unchanged.stage(triage_pipe, line_name="w3c.triage_pipe")
        cx._client.get_batch = _count_batch  # type: ignore[method-assign]  # noqa: SLF001
        try:
            dry_unchanged.commit()
        finally:
            cx._client.get_batch = orig_get_batch  # type: ignore[method-assign]  # noqa: SLF001
        assert not unchanged_calls, (
            "unchanged dry_run commit at base needs zero extra get_batch calls"
        )
        assert dry_unchanged.receipt is not None
        assert dry_unchanged.receipt.status == "unchanged"
        assert dry_unchanged.receipt.resolved.coordinate is None
        dry_u_res = dry_unchanged.receipt.resolved
        assert json.dumps(dry_u_res.to_dict())

        live_unchanged = cx.tx(because="Live unchanged pipeline")
        live_unchanged.stage(triage_pipe, line_name="w3c.triage_pipe")
        unchanged_calls.clear()
        cx._client.get_batch = _count_batch  # type: ignore[method-assign]  # noqa: SLF001
        try:
            live_unchanged.commit()
        finally:
            cx._client.get_batch = orig_get_batch  # type: ignore[method-assign]  # noqa: SLF001
        assert not unchanged_calls, "unchanged live commit at base needs zero extra get_batch calls"
        assert live_unchanged.receipt is not None
        assert live_unchanged.receipt.status == "unchanged"
        assert live_unchanged.receipt.resolved.coordinate == acc_demote.receipt.accepted_coordinate
        live_u_res = live_unchanged.receipt.resolved
        assert json.dumps(live_u_res.to_dict())

        expected_binding = acc_demote.receipt.resolved.lines["w3c.triage_pipe"].bindings["reduce"]
        assert "/" in expected_binding and "#" in expected_binding
        for u_res in (dry_u_res, live_u_res):
            assert u_res.procedures["w3c.triage_pipe"].action == "unchanged"
            assert u_res.providers["w3c.triage_pipe.provider"].action == "unchanged"
            assert u_res.lines["w3c.triage_pipe"].action == "unchanged"
            assert u_res.mandates["w3c.triage_pipe.mandate"].action == "unchanged"
            assert u_res.policy_deltas == ()
            assert u_res.lines["w3c.triage_pipe"].bindings["reduce"] == expected_binding
        _assert_pipeline_readback_matches(cx, acc_demote.receipt.accepted_coordinate, live_u_res)

        # ---- Part C: M2 (Procedure input edit with unchanged description & same code) ----
        triage_pipe_v2 = Pipeline(
            "w3c.triage_pipe",
            inputs={
                "feed": Read.file(
                    "feed_v2.json",
                    name="feed",
                    capture_contract="w3c.feed",
                    logical_source="w3c.feed",
                )
            },
            output=Emit(
                TriageTicket,
                fields=("status", "severity"),
                role="observation",
                create="if_absent",
            ),
            fn=triage_fn,
            description="Triage multi-predicate pipeline.",
        )
        plan_input_edit = triage_pipe_v2.plan(cx, line_name="w3c.triage_pipe")
        assert plan_input_edit.resolved is not None
        with cx.tx(because="Dry run Procedure input edit", dry_run=True) as dry_input_edit:
            dry_input_edit.stage(triage_pipe_v2, line_name="w3c.triage_pipe")
        with cx.tx(because="Propose Procedure input edit", accept="never") as prop_input_edit:
            prop_input_edit.stage(triage_pipe_v2, line_name="w3c.triage_pipe")
        assert (
            prop_input_edit.receipt is not None and prop_input_edit.receipt.proposal_id is not None
        )
        review_input_edit = cx.proposal(prop_input_edit.receipt.proposal_id).review()
        with cx.tx(because="Accept Procedure input edit") as acc_input_edit:
            acc_input_edit.stage(triage_pipe_v2, line_name="w3c.triage_pipe")
        assert (
            acc_input_edit.receipt is not None
            and acc_input_edit.receipt.accepted_coordinate is not None
        )

        for view in (
            plan_input_edit.resolved,
            dry_input_edit.receipt.resolved,
            prop_input_edit.receipt.resolved,
            review_input_edit.resolved,
            acc_input_edit.receipt.resolved,
        ):
            assert view.procedures["w3c.triage_pipe"].action == "revised"
            assert {d.field for d in view.procedures["w3c.triage_pipe"].policy_deltas} == {
                "definition_digest"
            }
            assert view.lines["w3c.triage_pipe"].action == "revised"
            assert {d.field for d in view.lines["w3c.triage_pipe"].policy_deltas} == {"procedure"}
        for view in (
            plan_input_edit.resolved,
            dry_input_edit.receipt.resolved,
            prop_input_edit.receipt.resolved,
            acc_input_edit.receipt.resolved,
        ):
            assert view.providers["w3c.triage_pipe.provider"].action == "unchanged"
            assert view.providers["w3c.triage_pipe.provider"].policy_deltas == ()
        for compiled in (review_input_edit.resolved, acc_input_edit.receipt.resolved):
            assert (
                dry_input_edit.receipt.resolved.procedures["w3c.triage_pipe"].policy_deltas
                == compiled.procedures["w3c.triage_pipe"].policy_deltas
            )
            assert (
                dry_input_edit.receipt.resolved.lines["w3c.triage_pipe"].policy_deltas
                == compiled.lines["w3c.triage_pipe"].policy_deltas
            )
        _assert_pipeline_readback_matches(
            cx, acc_input_edit.receipt.accepted_coordinate, acc_input_edit.receipt.resolved
        )
        # Historical readback at triage_coord1 still matches after multiple revisions!
        _assert_pipeline_readback_matches(cx, triage_coord1, create_triage.receipt.resolved)

        # ---- Part D: B2 (Line parameters revision + MappingProxyType + bounded preflight) ----
        param_pipe = Pipeline(
            "w3c.param_pipe",
            inputs={
                "feed": cx.file_input(
                    "feed",
                    capture_contract="w3c.feed",
                    logical_source="w3c.feed",
                )
            },
            output=Emit(TriageTicket, fields=("status",), role="observation"),
            fn=triage_fn,
            description="Parameterized pipeline.",
        )
        with cx.tx(because="Install parameterized pipeline") as init_param:
            init_param.stage(
                param_pipe,
                line_name="w3c.param_pipe",
                parameters={"path": "v1.json"},
                expires="30d",
            )
        assert init_param.receipt is not None and init_param.receipt.accepted_coordinate is not None
        param_coord1 = init_param.receipt.accepted_coordinate
        _assert_pipeline_readback_matches(cx, param_coord1, init_param.receipt.resolved)

        plan_param = param_pipe.plan(
            cx,
            line_name="w3c.param_pipe",
            parameters={"path": "v2.json"},
        )
        assert plan_param.resolved is not None

        # Spy _pipeline_preview_pins to verify zero ledger/Git/SQL reads inside preview pin build.
        inst = get_playbill_manager().get(instance_id)
        orig_preview_pins = write_verbs._pipeline_preview_pins  # noqa: SLF001
        preview_pin_stats = {"calls": 0, "blob_reads": 0, "history_reads": 0}

        def _guarded_preview_pins(plan: Any, changed: Mapping[str, bytes]) -> Any:
            preview_pin_stats["calls"] += 1
            orig_blob = inst.blob_at
            orig_hist = inst.accepted_history_reader

            def _no_blob(*args: Any, **kwargs: Any) -> Any:
                preview_pin_stats["blob_reads"] += 1
                return orig_blob(*args, **kwargs)

            def _no_hist(*args: Any, **kwargs: Any) -> Any:
                preview_pin_stats["history_reads"] += 1
                return orig_hist(*args, **kwargs)

            monkeypatch.setattr(inst, "blob_at", _no_blob)
            monkeypatch.setattr(inst, "accepted_history_reader", _no_hist)
            try:
                return orig_preview_pins(plan, changed)
            finally:
                monkeypatch.setattr(inst, "blob_at", orig_blob)
                monkeypatch.setattr(inst, "accepted_history_reader", orig_hist)

        monkeypatch.setattr(write_verbs, "_pipeline_preview_pins", _guarded_preview_pins)
        with cx.tx(because="Dry run Line parameters revision", dry_run=True) as dry_param:
            dry_param.stage(
                param_pipe,
                line_name="w3c.param_pipe",
                parameters={"path": "v2.json"},
            )
        assert preview_pin_stats == {"calls": 1, "blob_reads": 0, "history_reads": 0}

        with cx.tx(because="Propose Line parameters revision", accept="never") as prop_param:
            prop_param.stage(
                param_pipe,
                line_name="w3c.param_pipe",
                parameters={"path": "v2.json"},
            )
        assert prop_param.receipt is not None and prop_param.receipt.proposal_id is not None
        review_param = cx.proposal(prop_param.receipt.proposal_id).review()
        with cx.tx(because="Accept Line parameters revision") as acc_param:
            acc_param.stage(
                param_pipe,
                line_name="w3c.param_pipe",
                parameters={"path": "v2.json"},
            )
        assert acc_param.receipt is not None and acc_param.receipt.accepted_coordinate is not None

        assert dry_param.receipt is not None
        expected_param_deltas = review_param.resolved.lines["w3c.param_pipe"].policy_deltas
        assert {d.field for d in expected_param_deltas} == {"parameters"}
        for view in (
            plan_param.resolved,
            dry_param.receipt.resolved,
            prop_param.receipt.resolved,
            review_param.resolved,
            acc_param.receipt.resolved,
        ):
            line_deltas = view.lines["w3c.param_pipe"].policy_deltas
            assert line_deltas == expected_param_deltas
            assert type(line_deltas[0].before) is dict
            assert type(line_deltas[0].after) is dict
            assert "mappingproxy" not in line_deltas[0].summary
            assert json.dumps(view.to_dict())
        _assert_pipeline_readback_matches(
            cx, acc_param.receipt.accepted_coordinate, acc_param.receipt.resolved
        )
        _assert_pipeline_readback_matches(cx, param_coord1, init_param.receipt.resolved)

        # Nested MappingProxyType inside parameters is also normalized and JSON-serializable.
        line_spec_before = init_param.receipt.resolved.lines["w3c.param_pipe"].artifact
        assert line_spec_before is not None
        nested_proxy = MappingProxyType({"cfg": MappingProxyType({"threshold": 2})})
        nested_deltas = _line_deltas(
            line_spec_before,
            authority=line_spec_before.max_authority,
            procedure=line_spec_before.procedure.artifact_digest,
            bindings=init_param.receipt.resolved.lines["w3c.param_pipe"].bindings,
            parameters=nested_proxy,
        )
        assert len(nested_deltas) == 1
        assert type(nested_deltas[0].after) is dict
        assert type(nested_deltas[0].after["cfg"]) is dict
        assert "mappingproxy" not in nested_deltas[0].summary
        assert json.dumps(nested_deltas[0].to_dict())
        nested_line = ResolvedLine(
            name="w3c.param_pipe",
            procedure_name="w3c.param_pipe",
            action="revised",
            attribution={"parameters": "explicit"},
            parameters=nested_proxy,
            policy_deltas=nested_deltas,
        )
        assert json.dumps(nested_line.to_dict())
    finally:
        gen.close()


def test_r2_finding1_same_source_different_filename_provider_hydration(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R2 Finding #1: same-source different-filename builds hydrate the targeted Line's build."""
    gen = _fresh_playbill_http(tmp_path / "server", monkeypatch, require_independent_approval=False)
    test_client, instance_id, _reviewer = next(gen)
    try:
        cx = _make_sdk(test_client, instance_id, tmp_path / "ws")
        with cx.tx(because="Seed Ticket schema and feed contract for R2 #1") as seed:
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

        identical_source = (
            "def classify(feed) -> list[dict[str, str]]:\n"
            '    return [{"id": "t1", "status": "open"}]\n'
        )
        classify_file = tmp_path / "classify.py"
        other_file = tmp_path / "other.py"
        classify_file.write_text(identical_source, encoding="utf-8")
        other_file.write_text(identical_source, encoding="utf-8")
        fn_classify = _load_fn(classify_file, "classify", "_w3c_r2_f1_classify")
        fn_other = _load_fn(other_file, "classify", "_w3c_r2_f1_other")

        pipe_a = Pipeline(
            "w3c.same_src",
            inputs={
                "feed": cx.file_input(
                    "feed",
                    capture_contract="w3c.feed",
                    logical_source="w3c.feed",
                )
            },
            output=Emit(Ticket, fields=("status",), role="observation"),
            fn=fn_classify,
            description="Same-source different-filename pipeline.",
        )
        pipe_b = Pipeline(
            "w3c.same_src",
            inputs={
                "feed": cx.file_input(
                    "feed",
                    capture_contract="w3c.feed",
                    logical_source="w3c.feed",
                )
            },
            output=Emit(Ticket, fields=("status",), role="observation"),
            fn=fn_other,
            description="Same-source different-filename pipeline.",
        )

        # Install ml_a and ml_b on classify.py, then revise ml_b to other.py (identical source).
        with cx.tx(because="Install ml_a and ml_b on classify.py") as init_tx:
            init_tx.stage(
                pipe_a,
                line_name="w3c.f1_ml_a",
                parameters={"path": "a.json"},
                expires="30d",
            )
            init_tx.stage(
                pipe_a,
                line_name="w3c.f1_ml_b",
                parameters={"path": "b.json"},
                expires="30d",
            )
        assert init_tx.receipt is not None and init_tx.receipt.status == "accepted"
        with cx.tx(because="Rebind ml_b to other.py with identical source bytes") as rebind_tx:
            rebind_tx.stage(pipe_b, line_name="w3c.f1_ml_b")
        assert rebind_tx.receipt is not None and rebind_tx.receipt.status == "accepted"
        coord1 = rebind_tx.receipt.accepted_coordinate
        assert coord1 is not None
        line_a_spec = rebind_tx.receipt.resolved.lines["w3c.f1_ml_a"].artifact
        line_b_spec = rebind_tx.receipt.resolved.lines["w3c.f1_ml_b"].artifact
        assert line_a_spec is not None and line_b_spec is not None
        key_classify = line_a_spec.bindings["reduce"].build.target.name.split("/", 1)[1]
        key_other = line_b_spec.bindings["reduce"].build.target.name.split("/", 1)[1]
        assert key_classify != key_other

        # Revise ONLY ml_b parameters (keeping other.py unchanged).
        plan = pipe_b.plan(cx, line_name="w3c.f1_ml_b", parameters={"path": "b2.json"})
        assert plan.resolved is not None
        with cx.tx(because="Dry run ml_b param edit", dry_run=True) as dry_tx:
            dry_tx.stage(pipe_b, line_name="w3c.f1_ml_b", parameters={"path": "b2.json"})
        with cx.tx(because="Propose ml_b param edit", accept="never") as prop_tx:
            prop_tx.stage(pipe_b, line_name="w3c.f1_ml_b", parameters={"path": "b2.json"})
        assert prop_tx.receipt is not None and prop_tx.receipt.proposal_id is not None
        review = cx.proposal(prop_tx.receipt.proposal_id).review()
        with cx.tx(because="Accept ml_b param edit") as acc_tx:
            acc_tx.stage(pipe_b, line_name="w3c.f1_ml_b", parameters={"path": "b2.json"})
        assert acc_tx.receipt is not None and acc_tx.receipt.accepted_coordinate is not None
        coord2 = acc_tx.receipt.accepted_coordinate

        assert dry_tx.receipt is not None
        for view in (
            plan.resolved,
            dry_tx.receipt.resolved,
            prop_tx.receipt.resolved,
            acc_tx.receipt.resolved,
        ):
            prov = view.providers["w3c.same_src.provider"]
            assert prov.build_key == key_other
            assert prov.filename == "other.py"
            assert prov.action == "unchanged"
            assert prov.policy_deltas == ()
            assert (
                view.lines["w3c.f1_ml_b"].bindings["reduce"]
                == f"w3c.same_src.provider/{key_other}#reduce"
            )
            assert (
                view.lines["w3c.f1_ml_a"].bindings["reduce"]
                == f"w3c.same_src.provider/{key_classify}#reduce"
            )
            assert view.lines["w3c.f1_ml_a"].action == "unchanged"
        assert "w3c.same_src.provider" not in review.resolved.providers
        assert (
            review.resolved.lines["w3c.f1_ml_b"].bindings["reduce"]
            == f"w3c.same_src.provider/{key_other}#reduce"
        )
        assert (
            acc_tx.receipt.resolved.lines["w3c.f1_ml_b"].policy_deltas
            == review.resolved.lines["w3c.f1_ml_b"].policy_deltas
            == dry_tx.receipt.resolved.lines["w3c.f1_ml_b"].policy_deltas
            == plan.resolved.lines["w3c.f1_ml_b"].policy_deltas
        )
        _assert_pipeline_readback_matches(
            cx, coord2, acc_tx.receipt.resolved, target_line_name="w3c.f1_ml_b"
        )
        _assert_pipeline_readback_matches(
            cx, coord1, rebind_tx.receipt.resolved, target_line_name="w3c.f1_ml_b"
        )
    finally:
        gen.close()


def test_r2_finding2_procedure_only_dry_run_preserves_targeted_sibling_build(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R2 Finding #2: Procedure-only dry run targeting ml_b keeps ml_b's v2 build."""
    gen = _fresh_playbill_http(tmp_path / "server", monkeypatch, require_independent_approval=False)
    test_client, instance_id, _reviewer = next(gen)
    try:
        cx = _make_sdk(test_client, instance_id, tmp_path / "ws")
        with cx.tx(because="Seed Ticket schema and feed contract for R2 #2") as seed:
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

        v1_file = tmp_path / "f2_v1.py"
        v1_file.write_text(
            "def classify(feed) -> list[dict[str, str]]:\n"
            '    return [{"id": "t1", "status": "open"}]\n',
            encoding="utf-8",
        )
        v2_file = tmp_path / "f2_v2.py"
        v2_file.write_text(
            "def classify(feed) -> list[dict[str, str]]:\n"
            '    return [{"id": "t1", "status": "closed"}]\n',
            encoding="utf-8",
        )
        fn_v1 = _load_fn(v1_file, "classify", "_w3c_r2_f2_v1")
        fn_v2 = _load_fn(v2_file, "classify", "_w3c_r2_f2_v2")

        def _make_pipe(feed_path: str, fn: Any) -> Pipeline:
            return Pipeline(
                "w3c.f2_proc",
                inputs={
                    "feed": Read.file(
                        feed_path,
                        name="feed",
                        capture_contract="w3c.feed",
                        logical_source="w3c.feed",
                    )
                },
                output=Emit(Ticket, fields=("status",), role="observation"),
                fn=fn,
                description="Procedure-only multi-Line pipeline.",
            )

        with cx.tx(because="Install ml_a and ml_b on v1") as init_tx:
            init_tx.stage(_make_pipe("feed.json", fn_v1), line_name="w3c.f2_ml_a", expires="30d")
            init_tx.stage(_make_pipe("feed.json", fn_v1), line_name="w3c.f2_ml_b", expires="30d")
        assert init_tx.receipt is not None and init_tx.receipt.status == "accepted"
        with cx.tx(because="Revise ml_b to v2 while ml_a stays on v1") as v2_tx:
            v2_tx.stage(_make_pipe("feed.json", fn_v2), line_name="w3c.f2_ml_b")
        assert v2_tx.receipt is not None and v2_tx.receipt.status == "accepted"
        line_a_spec = v2_tx.receipt.resolved.lines["w3c.f2_ml_a"].artifact
        line_b_spec = v2_tx.receipt.resolved.lines["w3c.f2_ml_b"].artifact
        assert line_a_spec is not None and line_b_spec is not None
        key_v1 = line_a_spec.bindings["reduce"].build.target.name.split("/", 1)[1]
        key_v2 = line_b_spec.bindings["reduce"].build.target.name.split("/", 1)[1]
        assert key_v1 != key_v2

        # Change ONLY the Procedure input path, targeting ml_b (which keeps unchanged v2).
        pipe_v2_input = _make_pipe("feed_v2.json", fn_v2)
        plan = pipe_v2_input.plan(cx, line_name="w3c.f2_ml_b")
        assert plan.resolved is not None
        with cx.tx(because="Dry run Procedure-only edit on ml_b", dry_run=True) as dry_tx:
            dry_tx.stage(pipe_v2_input, line_name="w3c.f2_ml_b")
        with cx.tx(because="Propose Procedure-only edit on ml_b", accept="never") as prop_tx:
            prop_tx.stage(pipe_v2_input, line_name="w3c.f2_ml_b")
        assert prop_tx.receipt is not None and prop_tx.receipt.proposal_id is not None
        review = cx.proposal(prop_tx.receipt.proposal_id).review()
        with cx.tx(because="Accept Procedure-only edit on ml_b") as acc_tx:
            acc_tx.stage(pipe_v2_input, line_name="w3c.f2_ml_b")
        assert acc_tx.receipt is not None and acc_tx.receipt.accepted_coordinate is not None
        assert dry_tx.receipt is not None

        for view in (
            plan.resolved,
            dry_tx.receipt.resolved,
            prop_tx.receipt.resolved,
            acc_tx.receipt.resolved,
        ):
            prov = view.providers["w3c.f2_proc.provider"]
            assert prov.build_key == key_v2
            assert prov.action == "unchanged"
            assert prov.policy_deltas == ()
            assert (
                view.lines["w3c.f2_ml_b"].bindings["reduce"]
                == f"w3c.f2_proc.provider/{key_v2}#reduce"
            )
            assert (
                view.lines["w3c.f2_ml_a"].bindings["reduce"]
                == f"w3c.f2_proc.provider/{key_v1}#reduce"
            )
            assert {d.field for d in view.lines["w3c.f2_ml_b"].policy_deltas} == {"procedure"}
            assert {d.field for d in view.lines["w3c.f2_ml_a"].policy_deltas} == {"procedure"}
        assert "w3c.f2_proc.provider" not in review.resolved.providers
        for compiled in (review.resolved, acc_tx.receipt.resolved):
            assert (
                dry_tx.receipt.resolved.lines["w3c.f2_ml_b"].policy_deltas
                == compiled.lines["w3c.f2_ml_b"].policy_deltas
            )
            assert (
                dry_tx.receipt.resolved.lines["w3c.f2_ml_a"].policy_deltas
                == compiled.lines["w3c.f2_ml_a"].policy_deltas
            )
        _assert_pipeline_readback_matches(
            cx,
            acc_tx.receipt.accepted_coordinate,
            acc_tx.receipt.resolved,
            target_line_name="w3c.f2_ml_b",
        )
    finally:
        gen.close()


def test_r2_finding3_switched_target_multi_line_and_standalone_ambiguous_review_predecessor(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R2 Finding #3 (3a): switched-target multi-Line review uses line-bound predecessor."""
    from cruxible_client.contracts.authoring.inputs import LineInput, ProviderCodeInput
    from cruxible_client.contracts.procedures.line_specs import (
        line_spec_path,
        render_line_spec,
    )
    from cruxible_client.contracts.providers import provider_path
    from cruxible_core.providers.cas_code import build_reviewed_provider_code_diffs

    gen = _fresh_playbill_http(tmp_path / "server", monkeypatch, require_independent_approval=False)
    test_client, instance_id, _reviewer = next(gen)
    try:
        cx = _make_sdk(test_client, instance_id, tmp_path / "ws")
        with cx.tx(because="Seed Ticket schema and feed contract for R2 #3") as seed:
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

        code_file = tmp_path / "f3_reducer.py"

        def _make_pipe(tag: str, status: str) -> Pipeline:
            code_file.write_text(
                "def classify(feed) -> list[dict[str, str]]:\n"
                f"    # {tag}\n"
                f'    return [{{"id": "t1", "status": "{status}"}}]\n',
                encoding="utf-8",
            )
            fn = _load_fn(code_file, "classify", f"_w3c_r2_f3_{tag}")
            return Pipeline(
                "w3c.f3_sw",
                inputs={
                    "feed": cx.file_input(
                        "feed",
                        capture_contract="w3c.feed",
                        logical_source="w3c.feed",
                    )
                },
                output=Emit(Ticket, fields=("status",), role="observation"),
                fn=fn,
                description="Switched-target multi-Line pipeline.",
            )

        # 1. Both ml_a and ml_b start on v1.
        pipe_v1 = _make_pipe("v1", "open")
        with cx.tx(because="Install ml_a and ml_b on v1") as tx_v1:
            tx_v1.stage(
                pipe_v1, line_name="w3c.f3_ml_a", parameters={"path": "a.json"}, expires="30d"
            )
            tx_v1.stage(
                pipe_v1, line_name="w3c.f3_ml_b", parameters={"path": "b.json"}, expires="30d"
            )
        assert tx_v1.receipt is not None and tx_v1.receipt.accepted_coordinate is not None
        coord_v1 = tx_v1.receipt.accepted_coordinate
        v1_build = tx_v1.receipt.resolved.providers["w3c.f3_sw.provider"].artifact
        assert v1_build is not None

        # 2. Revise ml_a: v1 -> v2 (ml_b stays on v1).
        pipe_v2 = _make_pipe("v2", "closed")
        with cx.tx(because="Revise ml_a to v2") as tx_v2:
            tx_v2.stage(pipe_v2, line_name="w3c.f3_ml_a")
        assert tx_v2.receipt is not None and tx_v2.receipt.accepted_coordinate is not None
        coord_v2 = tx_v2.receipt.accepted_coordinate
        v2_build = tx_v2.receipt.resolved.providers["w3c.f3_sw.provider"].artifact
        assert v2_build is not None and v2_build.build_key != v1_build.build_key
        _assert_pipeline_readback_matches(
            cx, coord_v2, tx_v2.receipt.resolved, target_line_name="w3c.f3_ml_a"
        )

        # 3. Switch target to ml_b: v1 -> v3! ALL 5 surfaces + summary MUST report v1 -> v3.
        pipe_v3 = _make_pipe("v3", "open")
        plan_v3 = pipe_v3.plan(cx, line_name="w3c.f3_ml_b")
        assert plan_v3.resolved is not None
        with cx.tx(because="Dry run ml_b v1->v3", dry_run=True) as dry_v3:
            dry_v3.stage(pipe_v3, line_name="w3c.f3_ml_b")
        with cx.tx(because="Propose ml_b v1->v3", accept="never") as prop_v3:
            prop_v3.stage(pipe_v3, line_name="w3c.f3_ml_b")
        assert prop_v3.receipt is not None and prop_v3.receipt.proposal_id is not None
        pid_v3 = prop_v3.receipt.proposal_id
        review_v3 = cx.proposal(pid_v3).review()
        summary_v3 = cx._client.review_proposal(cx._instance_id, pid_v3, detail=False)  # noqa: SLF001
        with cx.tx(because="Accept ml_b v1->v3") as acc_v3:
            acc_v3.stage(pipe_v3, line_name="w3c.f3_ml_b")
        assert acc_v3.receipt is not None and acc_v3.receipt.accepted_coordinate is not None
        coord_v3 = acc_v3.receipt.accepted_coordinate
        v3_build = acc_v3.receipt.resolved.providers["w3c.f3_sw.provider"].artifact
        assert v3_build is not None
        assert dry_v3.receipt is not None

        expected_prov_deltas = review_v3.resolved.providers["w3c.f3_sw.provider"].policy_deltas
        assert len(expected_prov_deltas) == 1
        assert expected_prov_deltas[0].field == "source_digest"
        assert expected_prov_deltas[0].before == v1_build.source_digest
        assert expected_prov_deltas[0].after == v3_build.source_digest
        assert len(summary_v3.code_diffs) == 1
        assert summary_v3.code_diffs[0].predecessor_source_digest == v1_build.source_digest
        assert summary_v3.code_diffs[0].source_digest == v3_build.source_digest
        assert "# v1" in (summary_v3.code_diffs[0].diff or "")
        assert "# v3" in (summary_v3.code_diffs[0].diff or "")

        for view in (
            plan_v3.resolved,
            dry_v3.receipt.resolved,
            prop_v3.receipt.resolved,
            review_v3.resolved,
            acc_v3.receipt.resolved,
        ):
            assert view.providers["w3c.f3_sw.provider"].policy_deltas == expected_prov_deltas
        for compiled in (dry_v3.receipt.resolved, review_v3.resolved, acc_v3.receipt.resolved):
            assert compiled.providers["w3c.f3_sw.provider"].build_key == v3_build.build_key
        _assert_pipeline_readback_matches(
            cx, coord_v1, tx_v1.receipt.resolved, target_line_name="w3c.f3_ml_a"
        )
        _assert_pipeline_readback_matches(
            cx, coord_v2, tx_v2.receipt.resolved, target_line_name="w3c.f3_ml_a"
        )
        _assert_pipeline_readback_matches(
            cx, coord_v3, acc_v3.receipt.resolved, target_line_name="w3c.f3_ml_b"
        )

        # 4. Standalone Provider revision (no changed Line) STILL falls back to global latest (v3).
        from cruxible_client.authoring.pipeline import _synth_to_inputs
        from cruxible_client.authoring.pipeline_staging import (
            build_provider_code_input,
            resolve_pipeline_code,
        )

        pipe_v4 = _make_pipe("v4", "closed")
        bound_v4 = pipe_v4._resolve_for_staging(cx)  # noqa: SLF001
        synth_v4 = _synth_to_inputs(bound_v4, strict_drift=True)
        resolved_code_v4 = resolve_pipeline_code(bound_v4, code=None)
        prov_inp_v4 = build_provider_code_input(
            cx, resolved_code_v4, compiled_defs=synth_v4, pipe=bound_v4, dry_run=False
        )
        assert isinstance(prov_inp_v4, ProviderCodeInput)
        with cx.tx(because="Standalone provider v4 without Line edit", accept="never") as solo_tx:
            solo_tx.add_definitions(prov_inp_v4)
        assert solo_tx.receipt is not None and solo_tx.receipt.proposal_id is not None
        solo_review = cx.proposal(solo_tx.receipt.proposal_id).review()
        solo_prov = solo_review.resolved.providers["w3c.f3_sw.provider"]
        assert solo_prov.action == "revised"
        assert len(solo_prov.policy_deltas) == 1
        assert solo_prov.policy_deltas[0].before == v3_build.source_digest
        assert solo_prov.policy_deltas[0].after == resolved_code_v4.source_digest

        # 5. Ambiguous two-Line rebinding (ml_a v2->v4 AND ml_b v3->v4 in one proposal) falls back
        #    safely to global head (v3) without crashing or misreporting.
        inst = get_playbill_manager().get(instance_id)
        base_coord_v3 = inst.coordinate_for_oid(coord_v3.git_oid)
        v4_art = solo_prov.artifact
        assert v4_art is not None
        v4_path = provider_path(v4_art.identity.name)
        from cruxible_client.contracts.providers import render_provider

        v4_bytes = render_provider(v4_art)
        path_a = line_spec_path("w3c.f3_ml_a")
        path_b = line_spec_path("w3c.f3_ml_b")
        raw_a = inst.blob_at(coord_v3.git_oid, path_a)
        raw_b = inst.blob_at(coord_v3.git_oid, path_b)
        assert raw_a is not None and raw_b is not None
        spec_a = LineSpec.model_validate(json.loads(raw_a))
        spec_b = LineSpec.model_validate(json.loads(raw_b))
        v4_pin = spec_a.bindings["reduce"].build.model_copy(
            update={
                "target": v4_art.identity,
                "artifact_digest": provider_digest(v4_art).tagged,
            }
        )
        cand_a = render_line_spec(
            spec_a.model_copy(
                update={
                    "bindings": {
                        "reduce": spec_a.bindings["reduce"].model_copy(update={"build": v4_pin})
                    }
                }
            )
        )
        cand_b = render_line_spec(
            spec_b.model_copy(
                update={
                    "bindings": {
                        "reduce": spec_b.bindings["reduce"].model_copy(update={"build": v4_pin})
                    }
                }
            )
        )
        req_admin, ambig_diffs, _by_path = build_reviewed_provider_code_diffs(
            inst,
            base=base_coord_v3,
            member_paths=(v4_path, path_a, path_b),
            base_blobs={path_a: raw_a, path_b: raw_b},
            candidate_blobs={v4_path: v4_bytes, path_a: cand_a, path_b: cand_b},
            can_read_body=True,
        )
        assert req_admin is True
        assert len(ambig_diffs) == 1
        assert ambig_diffs[0].predecessor_source_digest == v3_build.source_digest
        assert ambig_diffs[0].source_digest == resolved_code_v4.source_digest
        _ = LineInput  # keep import checked
    finally:
        gen.close()


def test_r2_finding4_parameter_key_order_and_unicode_nfc_delta_parity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R2 Finding #4: reversed parameter keys and NFD/NFC Unicode match across all 5 surfaces."""
    gen = _fresh_playbill_http(tmp_path / "server", monkeypatch, require_independent_approval=False)
    test_client, instance_id, _reviewer = next(gen)
    try:
        cx = _make_sdk(test_client, instance_id, tmp_path / "ws")
        with cx.tx(because="Seed Ticket schema and feed contract for R2 #4") as seed:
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

        code_file = tmp_path / "f4_reducer.py"
        code_file.write_text(
            "def classify(feed, extra) -> list[dict[str, str]]:\n"
            '    return [{"id": "t1", "status": "open"}]\n',
            encoding="utf-8",
        )
        fn = _load_fn(code_file, "classify", "_w3c_r2_f4")
        pipe = Pipeline(
            "w3c.f4_params",
            inputs={
                "feed": cx.file_input(
                    "feed",
                    capture_contract="w3c.feed",
                    logical_source="w3c.feed",
                    path_param="path",
                ),
                "extra": cx.file_input(
                    "extra",
                    capture_contract="w3c.feed",
                    logical_source="w3c.feed",
                    path_param="z_path",
                ),
            },
            output=Emit(Ticket, fields=("status",), role="observation"),
            fn=fn,
            description="Two-parameter canonicalization pipeline.",
        )

        with cx.tx(because="Install two-parameter pipeline") as init_tx:
            init_tx.stage(
                pipe,
                line_name="w3c.f4_params",
                parameters={"z_path": "b.json", "path": "a.json"},
                expires="30d",
            )
        assert init_tx.receipt is not None and init_tx.receipt.accepted_coordinate is not None
        coord1 = init_tx.receipt.accepted_coordinate
        _assert_pipeline_readback_matches(cx, coord1, init_tx.receipt.resolved)

        # Revise with REVERSED keys and DECOMPOSED NFD Unicode ("cafe\u0301.json").
        nfd_params = {"z_path": "cafe\u0301.json", "path": "c.json"}
        nfc_expected = {"path": "c.json", "z_path": "caf\u00e9.json"}
        plan = pipe.plan(cx, line_name="w3c.f4_params", parameters=nfd_params)
        assert plan.resolved is not None
        with cx.tx(because="Dry run reversed NFD params", dry_run=True) as dry_tx:
            dry_tx.stage(pipe, line_name="w3c.f4_params", parameters=nfd_params)
        with cx.tx(because="Propose reversed NFD params", accept="never") as prop_tx:
            prop_tx.stage(pipe, line_name="w3c.f4_params", parameters=nfd_params)
        assert prop_tx.receipt is not None and prop_tx.receipt.proposal_id is not None
        review = cx.proposal(prop_tx.receipt.proposal_id).review()
        with cx.tx(because="Accept reversed NFD params") as acc_tx:
            acc_tx.stage(pipe, line_name="w3c.f4_params", parameters=nfd_params)
        assert acc_tx.receipt is not None and acc_tx.receipt.accepted_coordinate is not None
        assert dry_tx.receipt is not None

        expected_deltas = review.resolved.lines["w3c.f4_params"].policy_deltas
        assert len(expected_deltas) == 1
        assert expected_deltas[0].field == "parameters"
        assert expected_deltas[0].after == nfc_expected
        assert list(expected_deltas[0].after.keys()) == ["path", "z_path"]
        assert "caf\u00e9.json" in expected_deltas[0].summary
        for view in (
            plan.resolved,
            dry_tx.receipt.resolved,
            prop_tx.receipt.resolved,
            review.resolved,
            acc_tx.receipt.resolved,
        ):
            line = view.lines["w3c.f4_params"]
            assert line.policy_deltas == expected_deltas
            assert list(line.parameters.keys()) == ["path", "z_path"]
            assert line.parameters["z_path"] == "caf\u00e9.json"
            assert json.dumps(view.to_dict())
        _assert_pipeline_readback_matches(
            cx, acc_tx.receipt.accepted_coordinate, acc_tx.receipt.resolved
        )

        # Re-staging with NFC equivalent in reversed key order produces ZERO delta (unchanged).
        nfc_reversed = {"z_path": "caf\u00e9.json", "path": "c.json"}
        plan_noop = pipe.plan(cx, line_name="w3c.f4_params", parameters=nfc_reversed)
        assert plan_noop.resolved is not None
        assert plan_noop.resolved.lines["w3c.f4_params"].policy_deltas == ()
        assert plan_noop.resolved.lines["w3c.f4_params"].action == "unchanged"
        with cx.tx(because="Dry run NFC equivalent params", dry_run=True) as dry_noop:
            dry_noop.stage(pipe, line_name="w3c.f4_params", parameters=nfc_reversed)
        assert dry_noop.receipt is not None and dry_noop.receipt.status == "unchanged"
        assert dry_noop.receipt.resolved.coordinate is None
        assert dry_noop.receipt.resolved.policy_deltas == ()
    finally:
        gen.close()


def test_r2_finding5_targeted_mandate_retirement_preserves_sibling_grant_and_origins(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R2 Finding #5: retiring ml_a Mandate reports ml_a retirement and keeps ml_b inherited."""
    gen = _fresh_playbill_http(tmp_path / "server", monkeypatch, require_independent_approval=False)
    test_client, instance_id, _reviewer = next(gen)
    try:
        cx = _make_sdk(test_client, instance_id, tmp_path / "ws")
        with cx.tx(because="Seed Ticket schema and feed contract for R2 #5") as seed:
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

        code_file = tmp_path / "f5_reducer.py"
        code_file.write_text(
            "def classify(feed) -> list[dict[str, str]]:\n"
            '    return [{"id": "t1", "status": "open"}]\n',
            encoding="utf-8",
        )
        fn = _load_fn(code_file, "classify", "_w3c_r2_f5")
        pipe = Pipeline(
            "w3c.f5_ret",
            inputs={
                "feed": cx.file_input(
                    "feed",
                    capture_contract="w3c.feed",
                    logical_source="w3c.feed",
                )
            },
            output=Emit(Ticket, fields=("status",), role="observation"),
            fn=fn,
            description="Multi-Line mandate retirement pipeline.",
        )

        # Install two sibling Lines, both with active propose Mandates.
        with cx.tx(because="Install ml_a and ml_b with propose Mandates") as init_tx:
            init_tx.stage(
                pipe, line_name="w3c.f5_ml_a", parameters={"path": "a.json"}, expires="30d"
            )
            init_tx.stage(
                pipe, line_name="w3c.f5_ml_b", parameters={"path": "b.json"}, expires="30d"
            )
        assert init_tx.receipt is not None and init_tx.receipt.accepted_coordinate is not None
        coord1 = init_tx.receipt.accepted_coordinate

        # Target ml_a with mandate="none" (retire ml_a.mandate, leave ml_b.mandate untouched).
        plan = pipe.plan(cx, line_name="w3c.f5_ml_a", mandate="none")
        assert plan.grant is not None
        assert plan.grant.line_name == "w3c.f5_ml_a"
        assert plan.grant.mandate_name == "w3c.f5_ml_a.mandate"
        assert plan.grant.action == "retired"
        assert plan.grant.mandate == "none"
        assert [(d.field, d.before, d.after) for d in plan.grant.deltas] == [
            ("grants", "propose", "none")
        ]

        with cx.tx(because="Dry run retire ml_a mandate", dry_run=True) as dry_tx:
            dry_tx.stage(pipe, line_name="w3c.f5_ml_a", mandate="none")
        assert dry_tx.receipt is not None and len(dry_tx.receipt.grants) == 1
        assert dry_tx.receipt.grants[0].mandate_name == "w3c.f5_ml_a.mandate"
        assert dry_tx.receipt.grants[0].action == "retired"

        with cx.tx(because="Propose retire ml_a mandate", accept="never") as prop_tx:
            prop_tx.stage(pipe, line_name="w3c.f5_ml_a", mandate="none")
        assert prop_tx.receipt is not None and prop_tx.receipt.proposal_id is not None
        review = cx.proposal(prop_tx.receipt.proposal_id).review()

        with cx.tx(because="Accept retire ml_a mandate") as acc_tx:
            acc_tx.stage(pipe, line_name="w3c.f5_ml_a", mandate="none")
        assert acc_tx.receipt is not None and acc_tx.receipt.accepted_coordinate is not None
        coord2 = acc_tx.receipt.accepted_coordinate

        expected_retire_deltas = review.resolved.mandates["w3c.f5_ml_a.mandate"].policy_deltas
        assert [(d.field, d.before, d.after) for d in expected_retire_deltas] == [
            ("grants", "propose", "none")
        ]
        for view in (
            plan.resolved,
            dry_tx.receipt.resolved,
            prop_tx.receipt.resolved,
            review.resolved,
            acc_tx.receipt.resolved,
        ):
            m_a = view.mandates["w3c.f5_ml_a.mandate"]
            assert m_a.action == "retired"
            assert m_a.policy_deltas == expected_retire_deltas
        assert "w3c.f5_ml_b.mandate" not in review.resolved.mandates

        for view in (
            plan.resolved,
            dry_tx.receipt.resolved,
            prop_tx.receipt.resolved,
            acc_tx.receipt.resolved,
        ):
            m_b = view.mandates["w3c.f5_ml_b.mandate"]
            assert m_b.action == "unchanged"
            assert m_b.policy_deltas == ()
            for key in (
                "grants",
                "valid_from",
                "expires_at",
                "namespace",
                "scope",
                "subject_creation",
                "suspended",
            ):
                assert m_b.attribution[key] == "inherited"

        _assert_pipeline_readback_matches(
            cx, coord2, acc_tx.receipt.resolved, target_line_name="w3c.f5_ml_a"
        )
        _assert_pipeline_readback_matches(
            cx, coord1, init_tx.receipt.resolved, target_line_name="w3c.f5_ml_a"
        )
    finally:
        gen.close()


def test_r3_added_slot_does_not_fabricate_predecessor_ambiguity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R3 #3 (3a): adding a new slot alongside a retained binding never fabricates ambiguity."""
    from cruxible_client.contracts.authoring.inputs import LineInput, ProviderCodeInput
    from cruxible_client.contracts.procedures.line_specs import (
        line_spec_path,
        render_line_spec,
    )
    from cruxible_core.providers.cas_code import _line_bound_predecessors

    gen = _fresh_playbill_http(tmp_path / "server", monkeypatch, require_independent_approval=False)
    test_client, instance_id, _reviewer = next(gen)
    try:
        cx = _make_sdk(test_client, instance_id, tmp_path / "ws")
        with cx.tx(because="Seed Ticket schema and feed contract for R3") as seed:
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

        classify_file = tmp_path / "classify.py"
        other_file = tmp_path / "other.py"

        def _make_pipe(path: Path, tag: str, status: str) -> Pipeline:
            path.write_text(
                "def classify(feed) -> list[dict[str, str]]:\n"
                f'    return [{{"id": "t1", "status": "{status}"}}]\n',
                encoding="utf-8",
            )
            fn = _load_fn(path, "classify", f"_w3c_r3_{tag}")
            return Pipeline(
                "w3c.r3_slot",
                inputs={
                    "feed": cx.file_input(
                        "feed",
                        capture_contract="w3c.feed",
                        logical_source="w3c.feed",
                    )
                },
                output=Emit(Ticket, fields=("status",), role="observation"),
                fn=fn,
                description="Added-slot predecessor probe pipeline.",
            )

        # 1. Both ml_a and ml_b start on v1 (classify.py returning "open").
        pipe_v1 = _make_pipe(classify_file, "v1", "open")
        with cx.tx(because="Install ml_a and ml_b on v1") as tx_v1:
            tx_v1.stage(
                pipe_v1, line_name="w3c.r3_ml_a", parameters={"path": "a.json"}, expires="30d"
            )
            tx_v1.stage(
                pipe_v1, line_name="w3c.r3_ml_b", parameters={"path": "b.json"}, expires="30d"
            )
        assert tx_v1.receipt is not None and tx_v1.receipt.accepted_coordinate is not None
        coord_v1 = tx_v1.receipt.accepted_coordinate
        v1_build = tx_v1.receipt.resolved.providers["w3c.r3_slot.provider"].artifact
        assert v1_build is not None

        # Missing explicit target_line_name MUST fail readback check (R3 minor assertion).
        with pytest.raises(AssertionError, match="w3c.r3_missing"):
            _assert_pipeline_readback_matches(
                cx, coord_v1, tx_v1.receipt.resolved, target_line_name="w3c.r3_missing"
            )

        # 2. Revise ml_a to v2 (classify.py returning "closed"). Global head is now v2.
        pipe_v2 = _make_pipe(classify_file, "v2", "closed")
        with cx.tx(because="Revise ml_a to v2") as tx_v2:
            tx_v2.stage(pipe_v2, line_name="w3c.r3_ml_a")
        assert tx_v2.receipt is not None and tx_v2.receipt.accepted_coordinate is not None
        coord_v2 = tx_v2.receipt.accepted_coordinate
        v2_build = tx_v2.receipt.resolved.providers["w3c.r3_slot.provider"].artifact
        assert v2_build is not None and v2_build.build_key != v1_build.build_key

        # 3. Build v3 (other.py with IDENTICAL source bytes to v2, distinct build_key)
        #    and submit a real proposal adding an "audit" slot on both Lines:
        #      ml_a: reduce=v2 (retained!), audit=v3 (added)
        #      ml_b: reduce=v3 (replaced v1->v3!), audit=v3 (added)
        #    Only ml_b.reduce was replaced, so predecessor MUST be v1 ("open" -> "closed"),
        #    NOT global head v2 ("closed" -> "closed" identical bytes).
        from cruxible_client.authoring.pipeline import _synth_to_inputs
        from cruxible_client.authoring.pipeline_staging import (
            build_provider_code_input,
            resolve_pipeline_code,
        )

        other_file.write_text(classify_file.read_text(encoding="utf-8"), encoding="utf-8")
        assert other_file.read_bytes() == classify_file.read_bytes()
        fn_v3 = _load_fn(other_file, "classify", "_w3c_r3_v3")
        pipe_v3_two_slot = Pipeline(
            "w3c.r3_slot",
            inputs={
                "feed": cx.file_input(
                    "feed",
                    capture_contract="w3c.feed",
                    logical_source="w3c.feed",
                )
            },
            output=Emit(Ticket, fields=("status",), role="observation"),
            fn=fn_v3,
            description="Added-slot predecessor probe pipeline.",
        )
        bound_v3 = pipe_v3_two_slot._resolve_for_staging(cx)  # noqa: SLF001
        synth_v3 = _synth_to_inputs(bound_v3, strict_drift=True)
        resolved_code_v3 = resolve_pipeline_code(bound_v3, code=None)
        prov_inp_v3 = build_provider_code_input(
            cx, resolved_code_v3, compiled_defs=synth_v3, pipe=bound_v3, dry_run=False
        )
        assert isinstance(prov_inp_v3, ProviderCodeInput)
        assert prov_inp_v3.filename == "other.py"
        assert prov_inp_v3.source_digest == v2_build.source_digest

        # Stage v3 in a real proposal alongside ml_a (reduce=v2 retained, audit=v3 added)
        # and ml_b (reduce=v3 replacing v1, audit=v3 added).
        proc_def = next(d for d in synth_v3 if d.kind == "procedure")
        proc_spec = proc_def.spec
        assert proc_spec is not None and "reduce" in proc_spec.slots
        audit_slot = proc_spec.slots["reduce"]
        reduce_step = next(s for s in proc_spec.steps if getattr(s, "slot", None) == "reduce")
        audit_step = reduce_step.model_copy(
            update={"slot": "audit", "id": "audit", "call": "audit"}
        )
        proc_two_slot = proc_def.model_copy(
            update={
                "spec": proc_spec.model_copy(
                    update={
                        "slots": {**proc_spec.slots, "audit": audit_slot},
                        "steps": (
                            proc_spec.steps[0],
                            reduce_step,
                            audit_step,
                            *proc_spec.steps[2:],
                        ),
                    }
                )
            }
        )
        v2_ref = f"{v2_build.identity.name}#reduce"
        v3_sym = "w3c.r3_slot.provider#reduce"
        line_a_inp = LineInput(
            kind="line",
            name="w3c.r3_ml_a",
            procedure_name="w3c.r3_slot",
            bindings={"reduce": v2_ref, "audit": v3_sym},
            parameters={"path": "a.json"},
            max_authority="propose",
        )
        line_b_inp = LineInput(
            kind="line",
            name="w3c.r3_ml_b",
            procedure_name="w3c.r3_slot",
            bindings={"reduce": v3_sym, "audit": v3_sym},
            parameters={"path": "b.json"},
            max_authority="propose",
        )
        with cx.tx(
            because="Add audit slot on ml_a/ml_b while replacing ml_b.reduce v1->v3", accept="never"
        ) as prop_tx:
            prop_tx.add_definitions(proc_two_slot, prov_inp_v3, line_a_inp, line_b_inp)
        assert prop_tx.receipt is not None and prop_tx.receipt.proposal_id is not None
        pid = prop_tx.receipt.proposal_id

        # Detailed review, cold summary, AND warm summary must ALL pick v1 ("open" -> "closed").
        detailed = cx.proposal(pid).review()
        cold_summary = cx._client.review_proposal(cx._instance_id, pid, detail=False)  # noqa: SLF001
        warm_summary = cx._client.review_proposal(cx._instance_id, pid, detail=False)  # noqa: SLF001

        prov_view = detailed.resolved.providers["w3c.r3_slot.provider"]
        assert prov_view.action == "revised"
        assert prov_view.build_key is not None and prov_view.build_key != v2_build.build_key
        assert [(d.field, d.before, d.after) for d in prov_view.policy_deltas] == [
            ("source_digest", v1_build.source_digest, v2_build.source_digest)
        ]
        for summary_res in (cold_summary, warm_summary):
            assert len(summary_res.code_diffs) == 1
            cd = summary_res.code_diffs[0]
            assert cd.predecessor_source_digest == v1_build.source_digest
            assert cd.source_digest == v2_build.source_digest
            assert cd.diff is not None
            assert '"open"' in cd.diff and '"closed"' in cd.diff
            assert "(identical source bytes)" not in cd.diff

        # 4. Direct O(slots) bound probe: 80 retained bindings + 80 newly added slots
        #    with zero displaced slots must infer ZERO predecessor pairs (no quadratic pairs).
        inst = get_playbill_manager().get(instance_id)
        path_a = line_spec_path("w3c.r3_ml_a")
        raw_a = inst.blob_at(coord_v2.git_oid, path_a)
        assert raw_a is not None
        spec_a = LineSpec.model_validate(json.loads(raw_a))
        base_pin = spec_a.bindings["reduce"]
        many_base_bindings = {
            f"keep_{i}": base_pin.model_copy(
                update={
                    "build": base_pin.build.model_copy(
                        update={
                            "target": base_pin.build.target.model_copy(
                                update={"name": f"w3c.r3_slot.provider/keep{i:04d}"}
                            )
                        }
                    )
                }
            )
            for i in range(80)
        }
        many_cand_bindings = dict(many_base_bindings)
        for i in range(80):
            many_cand_bindings[f"add_{i}"] = base_pin.model_copy(
                update={
                    "build": base_pin.build.model_copy(
                        update={
                            "target": base_pin.build.target.model_copy(
                                update={"name": f"w3c.r3_slot.provider/new{i:04d}"}
                            )
                        }
                    )
                }
            )
        base_many = render_line_spec(spec_a.model_copy(update={"bindings": many_base_bindings}))
        cand_many = render_line_spec(spec_a.model_copy(update={"bindings": many_cand_bindings}))
        assert (
            _line_bound_predecessors(
                (path_a,),
                {path_a: base_many},
                {path_a: cand_many},
            )
            == {}
        )
    finally:
        gen.close()
