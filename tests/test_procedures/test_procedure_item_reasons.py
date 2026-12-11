"""A Procedure item's reason belongs to its operation and the exact admission it reached.

Reasons are keyed by the immutable Procedure operation (the terminal's admission
binding and node), and an admitted proposal reads them only through its own
link to that operation -- never through its proposal ref, which is a reusable
author slot (batch F review F-002).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from cruxible_client.contracts.candidates import canonical_candidate_timestamp
from cruxible_client.contracts.documents import DocumentAuthority, DocumentLifecycle, DocumentShell
from cruxible_client.contracts.proposal_models import AuthenticatedActor
from cruxible_core.proposals.proposals import ProposalAdmissionRequest
from cruxible_core.service.authoring.documents import (
    service_inspect_playbill_proposal,
    service_propose_playbill_document,
    service_store_playbill_body,
)
from cruxible_core.service.proposals.proposals import service_withdraw_playbill_proposal
from cruxible_core.service.proposals.review import service_review_playbill_proposal
from tests.test_procedures import test_procedure_proposal_delivery as delivery
from tests.test_procedures import test_procedure_retirement_items as retire


def _review(instance, proposal_id: str):  # type: ignore[no-untyped-def]
    return service_review_playbill_proposal(
        instance, proposal_id=proposal_id, access=delivery._READER, detail=True
    )


def test_reusing_proposal_ref_does_not_inherit_item_reasons(tmp_path: Path) -> None:
    """An unrelated document proposed under a Procedure proposal's ref has no reasons."""

    instance, _owner, root, line, _procedure = delivery.proposal_world(tmp_path)
    state = delivery.run_line(instance, root, line)
    (egress,) = state.terminal_egress
    original = service_inspect_playbill_proposal(instance, proposal_id=egress.proposal_id)
    name = original.proposal.admission.target_ref.rsplit("/", 1)[-1]
    body = service_store_playbill_body(instance, content=b"An unrelated document.").digest
    new = service_propose_playbill_document(
        instance,
        shell=DocumentShell(
            identity="document:unrelated",
            document_kind="design",
            title="Unrelated",
            media_type="text/markdown",
            body_digest=body,
            authority=DocumentAuthority(required_tier="graph_write"),
            governance_scope=("project:playbill",),
            lifecycle=DocumentLifecycle(revision=1),
        ),
        actor_id=original.proposal.admission.actor_id,
        proposal_name=name,
        timestamp="2026-09-12T12:10:00.000000Z",
    )
    assert new.proposal.candidate is not None
    assert new.proposal.admission.target_ref == original.proposal.admission.target_ref

    replacement = _review(instance, new.proposal.admission.proposal_id)
    assert (replacement.item_reason_count, replacement.item_reasons) == (0, ())
    kept = _review(instance, egress.proposal_id)
    assert [item.path for item in kept.item_reasons] == [egress.children[0].path]


def test_ref_reuse_after_withdrawal_on_the_same_member_shows_only_its_own(
    tmp_path: Path,
) -> None:
    """The same retirement resubmitted under the withdrawn proposal's ref carries no reason."""

    instance, _owner, root, line, claim_id = retire._proposed_world(tmp_path)
    (root / delivery.fixtures.RELATIVE_PATH).write_bytes(
        delivery.fixtures.canonical_bytes({"severity": "critical"})
    )
    state = delivery.run_line(instance, root, line, at=retire.LATER)
    (egress,) = state.terminal_egress
    original = service_inspect_playbill_proposal(instance, proposal_id=egress.proposal_id)
    admission = original.proposal.admission
    service_withdraw_playbill_proposal(
        instance,
        proposal_id=egress.proposal_id,
        actor_id=admission.actor_id,
        reason="Resubmitted by hand.",
        withdrawn_at="2026-09-12T12:07:00.000000Z",
        dry_run=False,
    )
    evaluation = instance.proposal_evidence().read_evaluation(egress.proposal_id)
    assert evaluation.evaluated_tree_oid is not None
    resubmitted = instance.proposal_service().submit(
        actor=AuthenticatedActor(actor_id=admission.actor_id),
        request=ProposalAdmissionRequest(
            target_ref=admission.target_ref,
            proposed_base_oid=instance.accepted_coordinate().git_oid,
        ),
        candidate_tree=instance.proposal_tree(evaluation.evaluated_tree_oid),
        timestamp=canonical_candidate_timestamp(retire.LATER),
    )
    assert resubmitted.admission.target_ref == admission.target_ref
    assert resubmitted.admission.proposal_id != egress.proposal_id
    assert resubmitted.candidate is not None
    assert egress.children[0].path in {member.path for member in resubmitted.candidate.members}

    replacement = _review(instance, resubmitted.admission.proposal_id)
    assert (replacement.item_reason_count, replacement.item_reasons) == (0, ())
    kept = _review(instance, egress.proposal_id)
    assert [(item.path, item.reason) for item in kept.item_reasons] == [
        (egress.children[0].path, delivery.item_template()["rationale"])
    ]


# --- the exact accepting admission (F-001) --------------------------------------


def _why(instance, claim_id: str):  # type: ignore[no-untyped-def]
    from cruxible_client.contracts.get_reads import GetRequest
    from cruxible_core.service.discovery.get import service_playbill_get

    return service_playbill_get(
        instance, request=GetRequest(ref=claim_id, detail="why"), access=delivery._READER
    )


def _evidence_rationale(instance, claim_id: str):  # type: ignore[no-untyped-def]
    from cruxible_client.contracts.get_reads import GetRequest
    from cruxible_core.service.discovery.get import service_playbill_get

    result = service_playbill_get(
        instance, request=GetRequest(ref=claim_id, detail="evidence"), access=delivery._READER
    )
    assert result.evidence is not None
    return result.evidence.rationale


def test_accepted_manual_revision_does_not_use_withdrawn_procedure_reason(
    tmp_path: Path,
) -> None:
    """A withdrawn Procedure proposal sharing the accepted candidate attributes nothing."""

    instance, owner, root, line, claim_id = retire._proposed_world(tmp_path)
    (root / delivery.fixtures.RELATIVE_PATH).write_bytes(
        delivery.fixtures.canonical_bytes({"severity": "critical"})
    )
    state = delivery.run_line(instance, root, line, at=retire.LATER)
    (egress,) = state.terminal_egress
    original = service_inspect_playbill_proposal(instance, proposal_id=egress.proposal_id)
    service_withdraw_playbill_proposal(
        instance,
        proposal_id=egress.proposal_id,
        actor_id=original.proposal.admission.actor_id,
        reason="Wrong rationale; use a manually reviewed retirement.",
        withdrawn_at="2026-09-12T12:07:00.000000Z",
        dry_run=False,
    )
    evaluation = instance.proposal_evidence().read_evaluation(egress.proposal_id)
    assert evaluation.evaluated_tree_oid is not None
    admission = original.proposal.admission
    manual = instance.proposal_service().submit(
        actor=AuthenticatedActor(actor_id=admission.actor_id),
        request=ProposalAdmissionRequest(
            target_ref="refs/proposals/owner/manual-equivalent-revision",
            proposed_base_oid=admission.proposed_base_oid,
            source_compilation_digest=admission.source_compilation_digest,
            rationale="Independently reviewed equivalent revision.",
        ),
        candidate_tree=instance.proposal_tree(evaluation.evaluated_tree_oid),
        timestamp=canonical_candidate_timestamp(retire.LATER),
        settle_submission=admission.settle_submission,
    )
    manual_proposal = service_inspect_playbill_proposal(
        instance, proposal_id=manual.admission.proposal_id
    )
    assert original.proposal.candidate is not None and manual.candidate is not None
    assert manual.candidate.candidate_digest == original.proposal.candidate.candidate_digest
    from tests.core_support._retirement_support import activate_proposal

    activate_proposal(instance, owner, manual.admission.proposal_id)

    assert _why(instance, claim_id).reason is None
    assert _evidence_rationale(instance, claim_id) != delivery.item_template()["rationale"]
    assert _evidence_rationale(instance, claim_id) == (manual_proposal.proposal.admission.rationale)


def test_a_readmitted_procedure_proposal_keeps_its_items_reasons(tmp_path: Path) -> None:
    """Provenance follows the exact accepting admission, a readmission, to its source's link."""

    from cruxible_client.contracts.claim_types import claim_type_path, render_claim_type
    from cruxible_core.service.proposals.proposals import service_readmit_playbill_proposal
    from tests.core_support._retirement_support import activate_proposal
    from tests.test_procedures import test_procedure_settlement_delivery as settlement
    from tests.test_procedures import test_procedure_source_runs as fixtures

    instance, owner, root, line, _procedure = delivery.proposal_world(tmp_path)
    state = delivery.run_line(instance, root, line)
    (egress,) = state.terminal_egress
    # Accepted state moves under the proposal, so it goes stale and is readmitted.
    other = settlement._predicate_claim_type("security.advisory.unrelated")
    fixtures._accept_more(
        instance,
        owner,
        {claim_type_path(other.predicate): render_claim_type(other)},
        name="unrelated",
    )
    readmitted = service_readmit_playbill_proposal(
        instance, proposal_id=egress.proposal_id, actor_id="owner"
    )
    first_readmission_id = readmitted.proposal.proposal.admission.proposal_id
    assert first_readmission_id != egress.proposal_id
    # A second moved head creates a chain: the accepting identity must remain
    # the final admission, while the item's own reason follows both links.
    another = settlement._predicate_claim_type("security.advisory.unrelated_again")
    fixtures._accept_more(
        instance,
        owner,
        {claim_type_path(another.predicate): render_claim_type(another)},
        name="unrelated-again",
    )
    readmitted = service_readmit_playbill_proposal(
        instance, proposal_id=first_readmission_id, actor_id="owner"
    )
    accepted_id = readmitted.proposal.proposal.admission.proposal_id
    assert accepted_id not in {egress.proposal_id, first_readmission_id}
    activate_proposal(instance, owner, accepted_id)
    claim_id = egress.children[0].path.rsplit("/", 1)[-1].removesuffix(".json")

    why = _why(instance, claim_id)

    assert why.reason is not None
    identity = instance.accepting_admission(instance.accepted_coordinate().git_oid)
    assert identity is not None and identity.proposal_id == accepted_id
    assert why.reason.proposal == accepted_id and why.reason.run == state.run_id
    assert why.reason.reason == delivery.item_template()["rationale"]
    # The Claim's history names the same reason, through the same resolver.
    from cruxible_client.contracts.get_reads import GetRequest
    from cruxible_core.service.discovery.get import service_playbill_get

    history = service_playbill_get(
        instance, request=GetRequest(ref=claim_id, detail="history"), access=delivery._READER
    ).history
    assert history is not None and history.revisions[0].reason == why.reason


# --- plain `get --detail why` (F-003) --------------------------------------------


def test_cli_why_displays_own_reason_terminal_safe(tmp_path: Path, capsys: object) -> None:
    from cruxible_client.contracts.get_reads import GetProposedReason
    from cruxible_core.cli.commands.playbill import _emit_get_text
    from tests.core_support._retirement_support import activate_proposal

    instance, owner, root, line, _procedure = delivery.proposal_world(tmp_path)
    state = delivery.run_line(instance, root, line)
    (egress,) = state.terminal_egress
    activate_proposal(instance, owner, egress.proposal_id)
    claim_id = egress.children[0].path.rsplit("/", 1)[-1].removesuffix(".json")
    result = _why(instance, claim_id)
    assert result.reason is not None

    _emit_get_text(result)

    output = capsys.readouterr().out  # type: ignore[attr-defined]
    assert f"reason: {result.reason.reason}" in output
    assert result.reason.run in output and result.reason.proposal in output
    assert result.reason.terminal in output and result.reason.procedure in output
    assert "(truncated)" not in output

    # Authored text cannot forge a line of output; a truncation is marked.
    forged = result.model_copy(
        update={
            "reason": GetProposedReason(
                reason="first\nError: forged",
                truncated=True,
                proposal=result.reason.proposal,
                procedure=result.reason.procedure,
                run=result.reason.run,
                terminal=result.reason.terminal,
            )
        }
    )
    _emit_get_text(forged)
    output = capsys.readouterr().out  # type: ignore[attr-defined]
    assert "\nError: forged" not in output
    assert "reason: first\\nError: forged  (truncated)" in output


# --- a rationale that normalizes to nothing (F-004) ------------------------------


@pytest.mark.parametrize("rationale", ["\x00", " \x00 \t\x00"], ids=["nul", "space-and-nul"])
def test_a_rationale_of_only_nuls_refuses_as_an_invalid_item(
    tmp_path: Path, rationale: str
) -> None:
    from cruxible_client.contracts.artifacts import ArtifactNameRef
    from cruxible_client.contracts.procedures.claims import ClaimTemplate

    with pytest.raises(ValueError, match="rationale_invalid"):
        ClaimTemplate.model_validate(
            {
                "type": ArtifactNameRef(
                    target=delivery.ArtifactIdentity(kind="ClaimType", name=delivery.PREDICATE)
                ),
                "value": "high",
                "rationale": rationale,
            }
        )


def test_a_reason_record_that_still_fails_refuses_typed_to_its_item(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cruxible_client.contracts.proposal_models import ProposalItemReason
    from cruxible_core.procedures import proposal_delivery

    instance, _owner, root, line, claim_id = retire._proposed_world(tmp_path)
    (root / delivery.fixtures.RELATIVE_PATH).write_bytes(
        delivery.fixtures.canonical_bytes({"severity": "critical"})
    )

    def unrecordable(reason: str, **fields: object) -> ProposalItemReason:
        return ProposalItemReason(reason="", **fields)  # type: ignore[arg-type]

    monkeypatch.setattr(proposal_delivery.ProposalItemReason, "bounded", unrecordable)
    state = delivery.run_line(instance, root, line, at=retire.LATER)

    refusal = delivery._refusal(state)
    assert refusal.code == "proposal_item_invalid", refusal
    assert refusal.details["item_key"] and refusal.details["child_index"] == 0
    assert "repair" in refusal.details


def test_a_malformed_revises_refuses_as_an_invalid_item(tmp_path: Path) -> None:
    from cruxible_client.contracts.artifacts import ArtifactNameRef
    from cruxible_client.contracts.procedures.claims import ClaimTemplate

    with pytest.raises(ValueError, match="Extra inputs"):
        ClaimTemplate.model_validate(
            {
                "type": ArtifactNameRef(
                    target=delivery.ArtifactIdentity(kind="ClaimType", name=delivery.PREDICATE)
                ),
                "value": "high",
                "revises": "not-a-claim",
            }
        )


# --- recovery never lends a crashed operation's reasons (delta review F-002) -----


def test_recovery_does_not_attach_reasons_to_an_independent_equivalent_admission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Crash before submit; an equivalent proposal lands under the ref; recovery lends nothing."""

    from datetime import timedelta

    from cruxible_core.procedures import terminal_services
    from cruxible_core.service.procedures.procedure_runs import (
        service_get_playbill_procedure_run,
    )
    from cruxible_core.service.proposals.proposal_egress import service_recover_proposal_egress
    from tests.core_support._retirement_support import activate_proposal
    from tests.test_procedures.test_procedure_settlement_delivery import _egress_records

    instance, owner, root, line, claim_id = retire._proposed_world(tmp_path)
    (root / delivery.fixtures.RELATIVE_PATH).write_bytes(
        delivery.fixtures.canonical_bytes({"severity": "critical"})
    )
    delivery._crash_after(monkeypatch, after_submit=False)
    crashed_deliver = terminal_services.ProposalTerminalAdapter.submit
    captured: dict[str, object] = {}

    def capture(self, **kwargs):  # type: ignore[no-untyped-def]
        captured.update(kwargs)
        return crashed_deliver(self, **kwargs)

    monkeypatch.setattr(terminal_services.ProposalTerminalAdapter, "submit", capture)
    with pytest.raises(delivery._Crash):
        delivery.run_line(instance, root, line, at=retire.LATER)
    monkeypatch.undo()
    request: Any = captured["request"]
    manual = instance.proposal_service().submit(
        actor=AuthenticatedActor(actor_id=request.actor_context.actor_id),
        request=ProposalAdmissionRequest(
            target_ref=terminal_services.proposal_terminal_ref(
                request.actor_context.actor_id, request.operation_key
            ),
            proposed_base_oid=request.accepted_coordinate.git_oid,
            source_compilation_digest=terminal_services.proposal_terminal_payload_digest(
                captured["candidate_tree"],  # type: ignore[arg-type]
                captured["changed_paths"],  # type: ignore[arg-type]
                settle=captured["settle_submission"],
            ),
            rationale="Manual equivalent retirement, independently submitted after the crash.",
        ),
        candidate_tree=captured["candidate_tree"],  # type: ignore[arg-type]
        timestamp=canonical_candidate_timestamp(request.evaluation_time),
        settle_submission=captured["settle_submission"],
    )
    assert manual.candidate is not None
    # A public submission names no Procedure operation.
    assert manual.admission.procedure_operation is None
    assert _review(instance, manual.admission.proposal_id).item_reason_count == 0

    recovered = service_recover_proposal_egress(
        instance, recorded_at=retire.LATER + timedelta(minutes=1)
    )

    ((run_id, disposition),) = recovered.items()
    assert disposition == "delivered"
    state = service_get_playbill_procedure_run(instance, run_id=run_id)
    assert any(
        item.get("receipt", {}).get("item_reasons_unattributed") is True
        for item in _egress_records(instance, state)
    )
    assert _review(instance, manual.admission.proposal_id).item_reason_count == 0

    activate_proposal(instance, owner, manual.admission.proposal_id)

    assert _why(instance, claim_id).reason is None
    assert _evidence_rationale(instance, claim_id) == (
        "Manual equivalent retirement, independently submitted after the crash."
    )


def test_the_terminal_door_binds_its_admission_and_no_public_request_can() -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        ProposalAdmissionRequest.model_validate(
            {
                "target_ref": "refs/proposals/owner/procedure-x",
                "proposed_base_oid": "a" * 40,
                "procedure_operation": "AIT-" + "0" * 32,
            }
        )


def test_item_reasons_coalesced_to_one_file_per_operation_with_legacy_compat(
    tmp_path: Path,
) -> None:
    """B3 storage law: ``exhaust/item-reasons`` writes 1 canonical file per operation
    (``O(runs)``, not ``O(runs * items)``) while preserving read/paging compatibility
    with legacy per-member directories from older runs."""

    import hashlib

    from cruxible_client.contracts.canonical import canonical_bytes
    from cruxible_client.contracts.errors import ProposalIntegrityError
    from cruxible_client.contracts.proposal_models import ProposalItemReason
    from cruxible_core.proposals.proposal_evidence import (
        ITEM_REASONS_BUNDLE_TAG,
        ProposalEvidenceStore,
    )

    exhaust_dir = tmp_path / "exhaust"
    exhaust_dir.mkdir(mode=0o700)
    store = ProposalEvidenceStore(exhaust_dir)

    op1 = "AIT-" + "1" * 32
    op2 = "AIT-" + "2" * 32
    legacy_op = "AIT-" + "3" * 32

    def _make_records(operation: str, count: int) -> tuple[ProposalItemReason, ...]:
        return tuple(
            ProposalItemReason(
                operation=operation,
                path=f"claims/00/CLM-{idx:032x}.json",
                item_key=f"{idx:08d}.{'a' * 32}",
                child_index=idx,
                reason=f"Derived item {idx} rationale.",
                procedure="Procedure:test.proc",
                run_id=f"RUN-{operation[-32:]}" + "0" * 32,
                terminal="claims",
            )
            for idx in range(count)
        )

    # Operation 1 with 1 item vs Operation 2 with 25 items -> 1 file each, 0 subdirectories!
    op1_records = _make_records(op1, 1)
    op2_records = _make_records(op2, 25)
    store.write_item_reasons(op1_records)
    store.write_item_reasons(op2_records)

    entries = sorted(store.item_reasons.iterdir())
    assert len(entries) == 2
    assert all(entry.is_file() and entry.suffix == ".json" for entry in entries)
    # Idempotent retry with identical bytes succeeds without creating new files.
    store.write_item_reasons(op2_records)
    assert len(list(store.item_reasons.iterdir())) == 2

    # Conflicting bytes for the same operation fail closed.
    conflicting = (op1_records[0].model_copy(update={"reason": "Tampered rationale."}),)
    with pytest.raises(ProposalIntegrityError):
        store.write_item_reasons(conflicting)

    # Every record is readable by path and pageable in deterministic SHA-256 key order.
    for rec in op2_records:
        assert store.read_item_reason(op2, rec.path) == rec
    assert store.read_item_reason(op2, "claims/ff/CLM-" + "f" * 32 + ".json") is None

    collected: list[ProposalItemReason] = []
    cursor: str | None = None
    while True:
        page, total, cursor = store.item_reason_page(op2, after=cursor, limit=7)
        assert total == 25
        collected.extend(page)
        if cursor is None:
            break
    assert len(collected) == 25
    assert {r.path for r in collected} == {r.path for r in op2_records}

    # Verify the coalesced bundle carries its additive versioned tag.
    import json

    bundle_path = store.item_reasons / (hashlib.sha256(op2.encode("utf-8")).hexdigest() + ".json")
    bundle = json.loads(bundle_path.read_bytes())
    assert bundle["tag"] == ITEM_REASONS_BUNDLE_TAG
    assert bundle["operation"] == op2
    assert len(bundle["reasons"]) == 25

    # Legacy per-member directory from older runs remains readable and pageable.
    legacy_records = _make_records(legacy_op, 4)
    legacy_dir = store.item_reasons / hashlib.sha256(legacy_op.encode("utf-8")).hexdigest()
    legacy_dir.mkdir(mode=0o700)
    for rec in legacy_records:
        name = hashlib.sha256(rec.path.encode("utf-8")).hexdigest() + ".json"
        (legacy_dir / name).write_bytes(canonical_bytes(rec.model_dump(mode="json")) + b"\n")

    for rec in legacy_records:
        assert store.read_item_reason(legacy_op, rec.path) == rec
    page1, total_legacy, next_cur = store.item_reason_page(legacy_op, after=None, limit=2)
    assert total_legacy == 4 and len(page1) == 2 and next_cur is not None
    page2, total_legacy2, end_cur = store.item_reason_page(legacy_op, after=next_cur, limit=5)
    assert total_legacy2 == 4 and len(page2) == 2 and end_cur is None
    assert {r.path for r in (*page1, *page2)} == {r.path for r in legacy_records}


def test_end_to_end_procedure_run_writes_one_item_reasons_file(tmp_path: Path) -> None:
    """Running a real Procedure proposal writes a single coalesced file in exhaust/item-reasons."""

    instance, _owner, root, line, _procedure = delivery.proposal_world(tmp_path)
    state = delivery.run_line(instance, root, line)
    (egress,) = state.terminal_egress
    assert egress.proposal_id is not None

    reasons_dir = instance.proposal_evidence().item_reasons
    entries = list(reasons_dir.iterdir())
    assert len(entries) == 1
    assert entries[0].is_file() and entries[0].suffix == ".json"
    review = _review(instance, egress.proposal_id)
    assert review.item_reason_count == 1
    assert review.item_reasons[0].reason == delivery.item_template()["rationale"]


def test_item_reasons_atomic_publish_bulk_read_and_legacy_retry_preservation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Astra R1 P1 #6, P1 #7 & P2 #9:
    - A mid-write failure leaves no partial bundle at the final pathname and clean retry succeeds.
    - Bulk reads and cached lookups decode a bundle once rather than P * N times.
    - Retrying against an existing legacy per-member directory preserves all legacy members and
      refuses conflicting overrides."""

    import hashlib
    import json
    import os

    from cruxible_client.contracts.canonical import canonical_bytes
    from cruxible_client.contracts.errors import ProposalIntegrityError
    from cruxible_client.contracts.proposal_models import ProposalItemReason
    from cruxible_core.proposals import proposal_evidence as pe
    from cruxible_core.proposals.proposal_evidence import ProposalEvidenceStore

    exhaust_dir = tmp_path / "exhaust"
    exhaust_dir.mkdir(parents=True, exist_ok=True)
    store = ProposalEvidenceStore(exhaust_dir)

    def _recs(op: str, count: int, *, suffix: str = "") -> tuple[ProposalItemReason, ...]:
        return tuple(
            ProposalItemReason(
                operation=op,
                path=f"claims/{i:02x}/CLM-{i:032x}.json",
                item_key=f"item-{i}",
                child_index=i,
                run_id="RUN-" + "a" * 64,
                procedure="Procedure:demo",
                terminal="claims",
                reason=f"reason-{i}{suffix}",
            )
            for i in range(count)
        )

    # P1 #6: mid-write crash leaves no partial final file; retry publishes cleanly.
    crash_op = "AIT-" + "5" * 32
    crash_recs = _recs(crash_op, 3)
    real_write = os.write
    calls = {"n": 0}

    def _failing_write(fd: int, data: Any) -> int:
        calls["n"] += 1
        if calls["n"] == 1:
            real_write(fd, bytes(data)[:16])
            raise OSError("simulated disk full")
        return real_write(fd, data)

    monkeypatch.setattr(os, "write", _failing_write)
    with pytest.raises(ProposalIntegrityError):
        store.write_item_reasons(crash_recs)
    monkeypatch.undo()

    final_bundle = store.item_reasons / (
        hashlib.sha256(crash_op.encode("utf-8")).hexdigest() + ".json"
    )
    assert not final_bundle.exists()
    assert [p for p in store.item_reasons.iterdir() if p.name.startswith(".tmp.")] == []
    # Clean retry succeeds and serves all 3 records.
    store.write_item_reasons(crash_recs)
    assert final_bundle.is_file()
    for rec in crash_recs:
        assert store.read_item_reason(crash_op, rec.path) == rec

    # P1 #7: bulk read_item_reasons decodes the bundle once even across 25 paths.
    bulk_op = "AIT-" + "6" * 32
    bulk_recs = _recs(bulk_op, 40)
    store.write_item_reasons(bulk_recs)
    with pe._ITEM_REASON_BUNDLE_LOCK:  # noqa: SLF001
        pe._ITEM_REASON_BUNDLE_CACHE.clear()  # noqa: SLF001
    decode_count = 0
    real_loads = json.loads

    def _counting_loads(s: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal decode_count
        decode_count += 1
        return real_loads(s, *args, **kwargs)

    monkeypatch.setattr(pe.json, "loads", _counting_loads)
    loaded = store.read_item_reasons(bulk_op, [rec.path for rec in bulk_recs[:25]])
    assert len(loaded) == 25
    assert decode_count == 1
    # Subsequent single lookups and paging hit the stat-validated cache (0 extra decodes).
    assert store.read_item_reason(bulk_op, bulk_recs[30].path) == bulk_recs[30]
    page, total, _cur = store.item_reason_page(bulk_op, after=None, limit=10)
    assert total == 40 and len(page) == 10
    assert decode_count == 1
    monkeypatch.undo()

    # P2 #9: partial post-upgrade retry against an existing legacy dir preserves all legacy members.
    legacy_op = "AIT-" + "7" * 32
    legacy_recs = _recs(legacy_op, 4)
    legacy_dir = store.item_reasons / hashlib.sha256(legacy_op.encode("utf-8")).hexdigest()
    legacy_dir.mkdir(mode=0o700)
    for rec in legacy_recs:
        name = hashlib.sha256(rec.path.encode("utf-8")).hexdigest() + ".json"
        (legacy_dir / name).write_bytes(canonical_bytes(rec.model_dump(mode="json")) + b"\n")

    # Partial retry containing only rec[0] must NOT hide rec[1..3].
    store.write_item_reasons((legacy_recs[0],))
    for rec in legacy_recs:
        assert store.read_item_reason(legacy_op, rec.path) == rec
    all_page, total_legacy, _ = store.item_reason_page(legacy_op, after=None, limit=10)
    assert total_legacy == 4 and len(all_page) == 4

    # Conflicting retry against another legacy dir must refuse before publishing.
    legacy_conflict_op = "AIT-" + "8" * 32
    orig_recs = _recs(legacy_conflict_op, 2)
    conflict_dir = (
        store.item_reasons / hashlib.sha256(legacy_conflict_op.encode("utf-8")).hexdigest()
    )
    conflict_dir.mkdir(mode=0o700)
    for rec in orig_recs:
        name = hashlib.sha256(rec.path.encode("utf-8")).hexdigest() + ".json"
        (conflict_dir / name).write_bytes(canonical_bytes(rec.model_dump(mode="json")) + b"\n")
    tampered = (orig_recs[0].model_copy(update={"reason": "altered-reason"}),)
    with pytest.raises(ProposalIntegrityError, match="conflicts with existing legacy"):
        store.write_item_reasons(tampered)
    # Original legacy records remain intact and unshadowed.
    for rec in orig_recs:
        assert store.read_item_reason(legacy_conflict_op, rec.path) == rec
