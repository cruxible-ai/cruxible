"""Accepted candidates are read from their change-set records once their files go."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from cruxible_client.contracts.write import WriteRequest
from cruxible_core.proposals.proposal_evidence import SettledCandidate
from cruxible_core.runtime.instance import PlaybillInstance
from cruxible_core.service.authoring.documents import service_inspect_playbill_proposal
from cruxible_core.service.authoring.write_verbs import service_playbill_write
from cruxible_core.service.proposals.proposals import (
    service_list_playbill_proposals,
    service_playbill_proposal_status,
)
from cruxible_core.service.proposals.review import service_review_playbill_proposal
from cruxible_core.storage.cas import BodyAccessContext
from tests.core_support._write_support import KIND, caller, seed_write_surface
from tests.test_floor.test_floor_index import _set

WI1 = f"{KIND}/wi-1"
WI2 = f"{KIND}/wi-2"
ACCESS = BodyAccessContext(principal_id="owner", can_read_body=True)


def _write(instance: PlaybillInstance, *changes: dict[str, Any], **options: Any) -> Any:
    return service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {"because": "The writer checked it.", "changes": list(changes), **options}
        ),
        caller=caller(),
    )


def _views(instance: PlaybillInstance, proposal_id: str) -> tuple[Any, ...]:
    return (
        service_inspect_playbill_proposal(instance, proposal_id=proposal_id),
        service_review_playbill_proposal(
            instance, proposal_id=proposal_id, access=ACCESS, detail=True
        ),
        service_playbill_proposal_status(instance, proposal_id=proposal_id),
        service_list_playbill_proposals(instance),
    )


def _candidate_files(instance: PlaybillInstance) -> set[str]:
    return {path.name for path in instance.proposal_evidence().candidates.iterdir()}


def test_inspect_review_status_and_the_index_answer_from_the_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    instance, _owner = seed_write_surface(tmp_path)
    # Hold retirement back to read the views with the files still there.
    monkeypatch.setattr(PlaybillInstance, "retire_settled_candidates", lambda *_a, **_k: 0)
    accepted = _write(instance, _set(WI1, "status", "ready"))
    assert accepted.status == "accepted"
    proposal_id = accepted.proposal.proposal_id
    left_open = _write(instance, _set(WI2, "title", "Two"), accept="never")
    assert left_open.status != "accepted"
    before = _views(instance, proposal_id)
    files = _candidate_files(instance)
    monkeypatch.undo()

    assert instance.retire_settled_candidates() >= 1
    after_files = _candidate_files(instance)
    digest = before[0].proposal.candidate.candidate_digest.removeprefix("sha256:")
    assert f"{digest}.json" in files and f"{digest}.json" not in after_files
    assert f"{digest}.settled" in after_files
    # The open proposal's candidate is never touched.
    assert {name for name in files if name.endswith(".json")} - after_files == {f"{digest}.json"}
    # A fresh process reads the same answers from the record (clearing both
    # weak settled locators and compact review summaries).
    instance.derived.clear()
    assert _views(instance, proposal_id) == before
    # Retiring again finds nothing left to remove.
    assert instance.retire_settled_candidates() == 0


def test_activation_retires_its_own_candidate(tmp_path: Path) -> None:
    instance, _owner = seed_write_surface(tmp_path)
    accepted = _write(instance, _set(WI1, "status", "blocked"))
    inspection = service_inspect_playbill_proposal(
        instance, proposal_id=accepted.proposal.proposal_id
    )
    digest = inspection.proposal.candidate.candidate_digest.removeprefix("sha256:")
    files = _candidate_files(instance)
    assert f"{digest}.json" not in files and f"{digest}.settled" in files


def test_approvals_the_record_does_not_hold_are_kept(tmp_path: Path) -> None:
    from cruxible_core.proposals.proposal_evidence import SettledCandidateLocator

    instance, _owner = seed_write_surface(tmp_path)
    evidence = instance.proposal_evidence()
    accepted = _write(instance, _set(WI1, "status", "done"))
    candidate = service_inspect_playbill_proposal(
        instance, proposal_id=accepted.proposal.proposal_id
    ).proposal.candidate
    name = candidate.candidate_digest.removeprefix("sha256:")
    # An approval file the record never settled (submitted after acceptance).
    stray = evidence.approvals / name
    stray.mkdir(mode=0o700)
    (stray / "late-signer.json").write_bytes(b"{}\n")
    locator = evidence.read_settled_locator(candidate.candidate_digest)
    assert isinstance(locator, SettledCandidateLocator)
    removed = evidence.retire_settled_candidate(
        locator, SettledCandidate(candidate=candidate, approvals=())
    )
    assert removed == (False, False)
    assert (stray / "late-signer.json").read_bytes() == b"{}\n"


def test_a_late_approval_keeps_the_settled_approvals_visible(tmp_path: Path) -> None:
    from cruxible_core.governance.keys import generate_client_principal_key
    from cruxible_core.service.authoring.documents import (
        service_activate_playbill_proposal,
        service_submit_playbill_approval,
    )
    from tests.test_ledger.test_activation import _sign

    instance, owner = seed_write_surface(tmp_path)
    pending = _write(instance, _set(WI1, "status", "ready"), accept="never")
    proposal_id = pending.proposal.proposal_id
    candidate = service_inspect_playbill_proposal(
        instance, proposal_id=proposal_id
    ).proposal.candidate
    digest = candidate.candidate_digest
    signed = _sign(owner, digest, candidate.candidate.parent_semantic_root)
    service_submit_playbill_approval(
        instance,
        proposal_id=proposal_id,
        attestation=signed.attestation,
        authenticated_submitter="owner",
    )
    service_activate_playbill_proposal(instance, proposal_id=proposal_id, activated_by="owner")
    evidence = instance.proposal_evidence()
    settled = evidence.read_approvals(digest)
    assert [item.attestation.signer_id for item in settled] == ["owner"]
    # Retired with the candidate: the record now answers for them.
    assert not (evidence.approvals / digest.removeprefix("sha256:")).exists()
    late = generate_client_principal_key(
        tmp_path / "late-keys",
        principal_id="late-signer",
        kind="ordinary",
        forbidden_roots=(instance.root,),
    )
    submission = _sign(late, digest, settled[0].attestation.signing_semantic_root)
    evidence.write_approval(digest, submission)
    after = evidence.read_approvals(digest)
    assert [item.attestation.signer_id for item in after] == ["late-signer", "owner"]
    instance._settled_candidates.clear()
    assert instance.proposal_evidence().read_approvals(digest) == after


def test_withdrawn_and_rejected_candidates_compact_to_closed_locators(tmp_path: Path) -> None:
    from cruxible_core.proposals.proposal_evidence import ClosedCandidateLocator
    from cruxible_core.service.proposals.proposals import (
        service_reject_playbill_proposal,
        service_withdraw_playbill_proposal,
    )

    instance, _owner = seed_write_surface(tmp_path)
    evidence = instance.proposal_evidence()

    withdrawn_open = _write(instance, _set(WI1, "status", "ready"), accept="never")
    w_pid = withdrawn_open.proposal.proposal_id
    w_digest = evidence.read_evaluation(w_pid).candidate_digest
    assert w_digest is not None
    w_hex = w_digest.removeprefix("sha256:")
    w_before_bytes = (evidence.candidates / f"{w_hex}.json").stat().st_size

    service_withdraw_playbill_proposal(
        instance,
        proposal_id=w_pid,
        actor_id="owner",
        reason="no longer needed",
        withdrawn_at="2026-10-10T12:00:00.000000Z",
        dry_run=False,
    )
    assert not (evidence.candidates / f"{w_hex}.json").exists()
    w_locator_path = evidence.candidates / f"{w_hex}.settled"
    assert w_locator_path.is_file()
    assert w_locator_path.stat().st_size < 400
    assert w_locator_path.stat().st_size < w_before_bytes
    w_locator = evidence.read_closed_locator(w_digest)
    assert isinstance(w_locator, ClosedCandidateLocator)
    assert w_locator.outcome == "withdrawn"
    assert w_locator.proposal_id == w_pid
    assert evidence.read_settled_locator(w_digest) is None
    w_status = service_playbill_proposal_status(instance, proposal_id=w_pid)
    assert w_status.terminal_reason == "withdrawn"
    assert w_status.incomplete_reasons == ()

    rejected_open = _write(instance, _set(WI2, "title", "Rejected"), accept="never")
    r_pid = rejected_open.proposal.proposal_id
    r_digest = evidence.read_evaluation(r_pid).candidate_digest
    assert r_digest is not None
    r_hex = r_digest.removeprefix("sha256:")
    r_before_bytes = (evidence.candidates / f"{r_hex}.json").stat().st_size

    service_reject_playbill_proposal(
        instance,
        proposal_id=r_pid,
        actor_id="reviewer",
        reason="stale figure",
        rejected_at="2026-10-10T12:05:00.000000Z",
        dry_run=False,
    )
    assert not (evidence.candidates / f"{r_hex}.json").exists()
    r_locator_path = evidence.candidates / f"{r_hex}.settled"
    assert r_locator_path.is_file()
    assert r_locator_path.stat().st_size < 400
    assert r_locator_path.stat().st_size < r_before_bytes
    r_locator = evidence.read_closed_locator(r_digest)
    assert isinstance(r_locator, ClosedCandidateLocator)
    assert r_locator.outcome == "rejected"
    withdrawal = evidence.read_withdrawal(r_pid)
    assert withdrawal is not None and withdrawal.kind == "rejected"
    assert withdrawal.refused_claims  # prior-refusal evidence preserved
    r_status = service_playbill_proposal_status(instance, proposal_id=r_pid)
    assert r_status.terminal_reason == "rejected"
    assert r_status.incomplete_reasons == ()


def test_startup_sweep_retires_uncompacted_withdrawn_and_keeps_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cruxible_core.service.proposals.proposals import service_withdraw_playbill_proposal

    instance, _owner = seed_write_surface(tmp_path)
    evidence = instance.proposal_evidence()
    monkeypatch.setattr(PlaybillInstance, "retire_closed_candidate", lambda *_a, **_k: False)

    closed = _write(instance, _set(WI1, "status", "ready"), accept="never")
    still_open = _write(instance, _set(WI2, "title", "Open"), accept="never")
    c_digest = evidence.read_evaluation(closed.proposal.proposal_id).candidate_digest
    o_digest = evidence.read_evaluation(still_open.proposal.proposal_id).candidate_digest
    assert c_digest is not None and o_digest is not None
    c_hex = c_digest.removeprefix("sha256:")
    o_hex = o_digest.removeprefix("sha256:")

    service_withdraw_playbill_proposal(
        instance,
        proposal_id=closed.proposal.proposal_id,
        actor_id="owner",
        reason="deferred",
        withdrawn_at="2026-10-10T12:00:00.000000Z",
        dry_run=False,
    )
    assert (evidence.candidates / f"{c_hex}.json").exists()
    monkeypatch.undo()

    assert instance.retire_settled_candidates() >= 1
    assert not (evidence.candidates / f"{c_hex}.json").exists()
    assert (evidence.candidates / f"{c_hex}.settled").exists()
    assert (evidence.candidates / f"{o_hex}.json").exists()
    assert instance.retire_settled_candidates() == 0


def test_closed_locator_replaced_if_same_candidate_is_resubmitted(tmp_path: Path) -> None:
    from cruxible_core.service.proposals.proposals import service_withdraw_playbill_proposal

    instance, _owner = seed_write_surface(tmp_path)
    evidence = instance.proposal_evidence()
    pending = _write(instance, _set(WI1, "status", "ready"), accept="never")
    digest = evidence.read_evaluation(pending.proposal.proposal_id).candidate_digest
    assert digest is not None
    saved_candidate = evidence.read_candidate(digest)
    service_withdraw_playbill_proposal(
        instance,
        proposal_id=pending.proposal.proposal_id,
        actor_id="owner",
        reason="retry later",
        withdrawn_at="2026-10-10T12:00:00.000000Z",
        dry_run=False,
    )
    assert evidence.read_closed_locator(digest) is not None
    evidence.write_candidate(saved_candidate)
    assert evidence.read_closed_locator(digest) is None
    assert evidence.read_candidate(digest) == saved_candidate


def test_retire_closed_candidate_checks_index_under_review_lock_and_preserves_shared_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B2: reference check and candidate deletion happen inside review_projection_lock."""
    import threading
    from contextlib import contextmanager

    from cruxible_core.service.proposals.proposals import service_withdraw_playbill_proposal

    instance, _owner = seed_write_surface(tmp_path)
    evidence = instance.proposal_evidence()
    pending = _write(instance, _set(WI1, "status", "ready"), accept="never")
    pid = pending.proposal.proposal_id
    digest = evidence.read_evaluation(pid).candidate_digest
    assert digest is not None
    hex_name = digest.removeprefix("sha256:")
    assert evidence.index is not None

    # 1. Verify strict lock ordering: review_projection_lock is held during index.read
    #    and through retire_settled_candidate.
    monkeypatch.setattr(PlaybillInstance, "retire_closed_candidate", lambda *_a, **_k: False)
    service_withdraw_playbill_proposal(
        instance,
        proposal_id=pid,
        actor_id="owner",
        reason="withdrawn first",
        withdrawn_at="2026-10-10T12:00:00.000000Z",
        dry_run=False,
    )
    monkeypatch.undo()

    events: list[str] = []
    main_tid = threading.get_ident()
    orig_review_lock = instance.review_projection_lock
    orig_index_read = evidence.index.read
    orig_retire = type(evidence).retire_settled_candidate
    lock_depth = 0

    @contextmanager
    def tracked_review_lock():
        nonlocal lock_depth
        with orig_review_lock():
            if threading.get_ident() != main_tid:
                yield
                return
            lock_depth += 1
            events.append("review_lock_enter")
            try:
                yield
            finally:
                events.append("review_lock_exit")
                lock_depth -= 1

    @contextmanager
    def tracked_index_read(ev):
        assert lock_depth > 0, "evidence.index.read ran without review_projection_lock held"
        events.append("index_read")
        with orig_index_read(ev) as conn:
            yield conn

    def tracked_retire(self, locator, settled=None):
        assert lock_depth > 0, "retire_settled_candidate ran without review_projection_lock held"
        events.append("retire")
        return orig_retire(self, locator, settled)

    monkeypatch.setattr(instance, "review_projection_lock", tracked_review_lock)
    monkeypatch.setattr(evidence.index, "read", tracked_index_read)
    monkeypatch.setattr(type(evidence), "retire_settled_candidate", tracked_retire)

    assert (
        instance.retire_closed_candidate(
            proposal_id=pid, candidate_digest=digest, outcome="withdrawn"
        )
        is True
    )
    assert events == ["review_lock_enter", "index_read", "retire", "review_lock_exit"]
    monkeypatch.undo()

    # 2. Simulate concurrent shared-digest admission while retire_closed_candidate waits
    #    on review_projection_lock: the newly admitted open proposal must keep its candidate.
    first = _write(instance, _set(WI2, "title", "Shared"), accept="never")
    first_pid = first.proposal.proposal_id
    shared_digest = evidence.read_evaluation(first_pid).candidate_digest
    assert shared_digest is not None
    shared_hex = shared_digest.removeprefix("sha256:")
    monkeypatch.setattr(PlaybillInstance, "retire_closed_candidate", lambda *_a, **_k: False)
    service_withdraw_playbill_proposal(
        instance,
        proposal_id=first_pid,
        actor_id="owner",
        reason="closing first",
        withdrawn_at="2026-10-10T12:05:00.000000Z",
        dry_run=False,
    )
    monkeypatch.undo()

    entered_wait = threading.Event()
    result_box: list[bool] = []
    err_box: list[BaseException] = []

    def retire_worker() -> None:
        entered_wait.set()
        try:
            result_box.append(
                instance.retire_closed_candidate(
                    proposal_id=first_pid,
                    candidate_digest=shared_digest,
                    outcome="withdrawn",
                )
            )
        except BaseException as exc:  # pragma: no cover
            err_box.append(exc)

    from cruxible_core.proposals.proposals import ProposalAdmissionRequest, proposal_admission_id

    orig_admission = evidence.read_admission(first_pid)
    orig_evaluation = evidence.read_evaluation(first_pid)
    second_target_ref = "refs/proposals/owner/concurrent"
    second_pid = proposal_admission_id(
        actor_id=orig_admission.actor_id,
        request=ProposalAdmissionRequest(
            target_ref=second_target_ref,
            proposed_base_oid=orig_admission.proposed_base_oid,
            source_compilation_digest=orig_admission.source_compilation_digest,
            claim_type_expansions=orig_admission.claim_type_expansions,
            rationale=orig_admission.rationale,
            kit_transition=orig_admission.kit_transition,
        ),
        candidate_commit_oid=orig_admission.candidate_commit_oid,
        candidate_tree_oid=orig_admission.candidate_tree_oid,
        admitted_at=orig_admission.admitted_at,
        limits=orig_admission.limits,
        originating_line=orig_admission.originating_line,
    )

    with instance.review_projection_lock():
        thread = threading.Thread(target=retire_worker)
        thread.start()
        assert entered_wait.wait(timeout=5.0)
        # While holding review_projection_lock (same lock admission publication holds),
        # publish a second open proposal referencing the exact same candidate_digest.
        evidence.write_admission(
            orig_admission.model_copy(
                update={
                    "proposal_id": second_pid,
                    "target_ref": second_target_ref,
                }
            )
        )
        evidence.write_evaluation(orig_evaluation.model_copy(update={"proposal_id": second_pid}))
    thread.join(timeout=5.0)
    assert not thread.is_alive()
    assert not err_box
    assert result_box == [False]
    assert (evidence.candidates / f"{shared_hex}.json").is_file()
    assert evidence.read_closed_locator(shared_digest) is None
    assert evidence.read_candidate(shared_digest).candidate_digest == shared_digest
    assert (evidence.candidates / f"{hex_name}.settled").is_file()


def test_landed_authoring_proposal_resolves_lowering_origin_after_superseded_retirement(
    tmp_path: Path,
) -> None:
    """Superseded authoring origins retire to ClosedCandidateLocator without breaking landing."""
    from cruxible_core.proposals.proposal_evidence import ClosedCandidateLocator
    from cruxible_core.service.authoring.documents import (
        service_activate_playbill_proposal,
        service_submit_playbill_approval,
    )
    from cruxible_core.service.proposals.proposals import (
        _proposal_result,
        service_readmit_playbill_proposal,
    )
    from cruxible_core.service.proposals.recompile import lowering_origin
    from tests.test_ledger.test_activation import _sign

    instance, owner = seed_write_surface(tmp_path)
    evidence = instance.proposal_evidence()

    pending = _write(instance, _set(WI1, "status", "ready"), accept="never")
    origin_pid = pending.proposal.proposal_id
    origin_digest = evidence.read_evaluation(origin_pid).candidate_digest
    assert origin_digest is not None
    origin_hex = origin_digest.removeprefix("sha256:")

    # Advance head so the pending proposal must land at the new head.
    advanced = _write(instance, _set(WI2, "title", "Head moved"))
    assert advanced.status == "accepted"

    landed = service_readmit_playbill_proposal(instance, proposal_id=origin_pid, actor_id="owner")
    landed_pid = landed.proposal.proposal.admission.proposal_id
    assert landed_pid != origin_pid

    # The superseded origin's candidate is compacted to a ClosedCandidateLocator.
    assert not (evidence.candidates / f"{origin_hex}.json").exists()
    locator = evidence.read_closed_locator(origin_digest)
    assert isinstance(locator, ClosedCandidateLocator)
    assert locator.outcome == "superseded"

    # lowering_origin must still resolve the retired origin without failing.
    landed_result = _proposal_result(instance, landed_pid)
    origin = lowering_origin(instance, landed_result)
    assert origin is not None
    assert origin.admission.proposal_id == origin_pid
    assert origin.candidate is None

    # Approving and activating the landed proposal (which consults lowering_origin) succeeds.
    assert landed_result.candidate is not None
    signed = _sign(
        owner,
        landed_result.candidate.candidate_digest,
        landed_result.candidate.candidate.parent_semantic_root,
    )
    service_submit_playbill_approval(
        instance,
        proposal_id=landed_pid,
        attestation=signed.attestation,
        authenticated_submitter="owner",
    )
    activation = service_activate_playbill_proposal(
        instance, proposal_id=landed_pid, activated_by="owner"
    )
    assert activation.status == "accepted"


def test_settled_candidate_reads_do_not_pin_evicted_change_set_records(tmp_path: Path) -> None:
    """Retired candidate lookups and summaries never strongly retain evicted ChangeSetRecords."""

    import gc
    import weakref

    from cruxible_core.proposals.settlement import _CHANGE_SET_PARSES

    instance, _owner = seed_write_surface(tmp_path)
    first = _write(instance, _set(WI1, "status", "ready"))
    assert first.status == "accepted"
    # Advance head so the first generation's record is released (only head stays on history[-1]).
    second = _write(instance, _set(WI2, "title", "Head"))
    assert second.status == "accepted"

    evidence = instance.proposal_evidence()
    digest = evidence.read_evaluation(first.proposal.proposal_id).candidate_digest
    assert digest is not None

    summary = evidence.read_candidate_review_summary_if_present(digest)
    assert summary is not None
    candidate = evidence.read_candidate(digest)
    approvals = evidence.read_approvals(digest)

    cached = instance._settled_candidates.get(digest)
    assert cached is not None
    record_ref = cached[1]
    candidate_ref = weakref.ref(candidate)
    assert record_ref() is not None
    del cached, candidate, approvals

    # Evicting the process parse cache must release both the ChangeSetRecord and SettledCandidate.
    _CHANGE_SET_PARSES.clear()
    gc.collect()
    assert record_ref() is None
    assert candidate_ref() is None

    # Compact summary stays warm without reloading the full record, and full reads still recover.
    assert evidence.read_candidate_review_summary_if_present(digest) == summary
    assert instance._settled_candidates.get(digest) is not None
    assert instance._settled_candidates.get(digest)[1]() is None  # type: ignore[index]
    recovered = evidence.read_candidate(digest)
    assert recovered.candidate_digest == digest
