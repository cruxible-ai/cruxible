"""PC-A2 multi-member closure, law evidence, and deterministic rebase tests."""

from __future__ import annotations

from pathlib import Path

from cruxible_client.contracts.artifacts import (
    ArtifactIdentity,
    ArtifactLifecycle,
    ArtifactPin,
)
from cruxible_client.contracts.candidates import CandidateRecord
from cruxible_client.contracts.claim_types import (
    ClaimType,
    claim_type_digest,
    render_claim_type,
)
from cruxible_client.contracts.subjects import SubjectShell, render_subject, subject_digest
from cruxible_core.claims.closure import evaluate_dependency_closure
from cruxible_core.indexes.projection import AcceptedProjectionCoordinate
from cruxible_core.proposals.proposals import (
    AuthenticatedActor,
    ProposalAdmissionRequest,
    deterministic_rebase_v2,
    evaluate_proposal_tree,
)
from cruxible_core.service.authoring.documents import (
    service_activate_playbill_proposal,
    service_submit_playbill_approval,
)
from cruxible_core.service.proposals.review import (
    render_playbill_proposal_review,
    service_review_playbill_proposal,
)
from cruxible_core.storage.cas import BodyAccessContext
from tests.core_support._subject_kind_support import core_assigned
from tests.core_support._support import client_material, initialize_local
from tests.support.claim_types import claim_type as build_claim_type
from tests.test_ledger.test_activation import _sign

TIMESTAMP = "2026-08-16T14:00:00.000000Z"
SUBJECT_PATH = "subjects/project.work_item/wi-closure.json"


def subject(*, lifecycle: ArtifactLifecycle = ArtifactLifecycle()) -> SubjectShell:
    return SubjectShell(
        identity=ArtifactIdentity(kind="Subject", name="project.work_item/wi-closure"),
        subject_kind="project.work_item",
        subject_id="wi-closure",
        lifecycle=lifecycle,
    )


def claim_type(
    predicate: str,
    *,
    pins: tuple[ArtifactPin, ...] = (),
) -> ClaimType:
    return build_claim_type(
        predicate=predicate,
        allowed_subject_kinds=("project.work_item",),
        permitted_roles=("normative",),
        pins=pins,
    )


def test_multi_kind_candidate_scope_member_and_closure_paths_are_identical(
    tmp_path: Path,
) -> None:
    instance, _owner = initialize_local(tmp_path)
    current = instance.accepted_coordinate()
    base_tree = instance.tree_at(current.git_oid)
    shell = subject()
    status = claim_type(
        "project.work_item.status",
        pins=(
            ArtifactPin(
                role="example-subject",
                target=shell.identity,
                artifact_digest=subject_digest(shell).tagged,
            ),
        ),
    )
    claim_type_path = "claim-types/project.work_item/status.json"
    candidate_tree = core_assigned(
        instance,
        {
            **base_tree,
            SUBJECT_PATH: render_subject(shell),
            claim_type_path: render_claim_type(status),
        },
    )

    evaluation = evaluate_proposal_tree(
        base_tree=base_tree,
        current_tree=base_tree,
        proposed_tree=candidate_tree,
        current=current,
        bodies=instance.body_store(),
        timestamp=TIMESTAMP,
        rebased=False,
        actor_id="owner",
    )

    assert evaluation.diagnostics == ()
    assert isinstance(evaluation.candidate, CandidateRecord)
    # The Subject's kind is declared in the same change (identity D6).
    # Core created the Subject by its key, so its key Claim and that Claim's
    # ClaimType and capture contract ride in the same change.
    kind_path = "subject-kinds/project.work_item.json"
    changed = tuple(
        sorted(path for path in candidate_tree if base_tree.get(path) != candidate_tree[path])
    )
    assert {claim_type_path, kind_path, SUBJECT_PATH} <= set(changed)
    assert evaluation.candidate.candidate.scope == changed
    assert tuple(item.path for item in evaluation.candidate.members) == changed
    assert evaluation.candidate.closure_proof.paths == evaluation.candidate.candidate.scope
    assert tuple(item.path for item in evaluation.candidate.law_evidence) == changed
    assert evaluation.candidate.law_evidence[0].evaluation_coordinate.git_oid == (current.git_oid)
    assert evaluation.candidate.law_evidence[0].evaluation_coordinate.generation_root == (
        current.generation_root
    )
    (status_member,) = (
        item for item in evaluation.candidate.members if item.path == claim_type_path
    )
    assert status_member.dependency_proof_refs[0].target_path == SUBJECT_PATH


def test_changed_dependency_reports_exact_sorted_missing_dependents() -> None:
    original = subject()
    pin = ArtifactPin(
        role="subject-contract",
        target=original.identity,
        artifact_digest=subject_digest(original).tagged,
    )
    status_path = "claim-types/project.work_item/status.json"
    priority_path = "claim-types/project.work_item/priority.json"
    parent = {
        SUBJECT_PATH: render_subject(original),
        status_path: render_claim_type(claim_type("project.work_item.status", pins=(pin,))),
        priority_path: render_claim_type(claim_type("project.work_item.priority", pins=(pin,))),
    }
    retired = subject(
        lifecycle=ArtifactLifecycle(
            state="retired",
            predecessor_digest=subject_digest(original).tagged,
        )
    )
    candidate = {**parent, SUBJECT_PATH: render_subject(retired)}

    closure = evaluate_dependency_closure(
        parent_tree=parent,
        candidate_tree=candidate,
        scope=(SUBJECT_PATH,),
    )

    assert closure.verdict == "refused"
    assert tuple(item.path for item in closure.missing_dependents) == (
        priority_path,
        status_path,
    )
    assert all(
        item.triggering_dependency_digest == subject_digest(original).tagged
        for item in closure.missing_dependents
    )
    assert all(
        item.permitted_dispositions == ("invalidation", "retire", "successor")
        for item in closure.missing_dependents
    )


def test_three_way_rebase_drops_noop_and_reports_all_exact_conflict_digests() -> None:
    old = {"documents/a.json": b"old", "documents/b.json": b"stable"}
    proposed = {"documents/a.json": b"proposed", "documents/b.json": b"same-new"}
    new = {"documents/a.json": b"concurrent", "documents/b.json": b"same-new"}

    result = deterministic_rebase_v2(
        old_parent_tree=old,
        new_parent_tree=new,
        proposed_tree=proposed,
    )

    assert tuple(item.path for item in result.conflicts) == ("documents/a.json",)
    conflict = result.conflicts[0]
    assert conflict.code == "cruxible.rebase.member_conflict"
    assert conflict.old_parent_digest is not None
    assert conflict.proposed_digest is not None
    assert conflict.new_parent_digest is not None
    assert result.tree["documents/b.json"] == b"same-new"
    assert result.approvals_invalidated is True


def test_two_simultaneous_adjacent_types_need_no_distinction_claims(
    tmp_path: Path,
) -> None:
    # The current ClaimType laws no longer run the vocabulary reuse law
    # (dev.decision/reuse-removal-laws-0929).
    instance, _owner = initialize_local(tmp_path)
    current = instance.accepted_coordinate()
    base_tree = instance.tree_at(current.git_oid)
    first_path = "claim-types/ops.work_item/status.json"
    second_path = "claim-types/project.work_item/status.json"
    candidate_tree = {
        **base_tree,
        first_path: render_claim_type(claim_type("ops.work_item.status")),
        second_path: render_claim_type(claim_type("project.work_item.status")),
    }

    evaluation = evaluate_proposal_tree(
        base_tree=base_tree,
        current_tree=base_tree,
        proposed_tree=candidate_tree,
        current=current,
        bodies=instance.body_store(),
        timestamp=TIMESTAMP,
        rebased=False,
        actor_id="owner",
    )

    assert evaluation.diagnostics == ()
    assert evaluation.candidate is not None
    assert all("reuse" not in item.result for item in evaluation.candidate.law_evidence)


def test_multi_member_malformed_artifact_is_a_typed_refusal(tmp_path: Path) -> None:
    instance, _owner = initialize_local(tmp_path)
    current = instance.accepted_coordinate()
    base_tree = instance.tree_at(current.git_oid)
    evaluation = evaluate_proposal_tree(
        base_tree=base_tree,
        current_tree=base_tree,
        proposed_tree={
            **base_tree,
            SUBJECT_PATH: render_subject(subject()),
            "claim-types/project.work_item/status.json": b"not-json\n",
        },
        current=current,
        bodies=instance.body_store(),
        timestamp=TIMESTAMP,
        rebased=False,
        actor_id="owner",
    )

    assert evaluation.candidate is None
    # The refusal is the ClaimType kind's own, which the one evaluator now states
    # for a malformed member wherever it appears -- alone or beside others.
    assert [item.code for item in evaluation.diagnostics] == ["cruxible.claim_type.format_invalid"]


def test_claim_type_rebase_reports_exact_conflict_evidence_and_no_candidate(
    tmp_path: Path,
) -> None:
    instance, _owner = initialize_local(tmp_path)
    base = instance.accepted_coordinate()
    base_tree = instance.tree_at(base.git_oid)
    path = "claim-types/project.work_item/status.json"
    proposed = {**base_tree, path: render_claim_type(claim_type("project.work_item.status"))}
    concurrent = {
        **base_tree,
        path: render_claim_type(
            claim_type("project.work_item.status").model_copy(
                update={"permitted_roles": ("normative", "observation")}
            )
        ),
    }
    moved = AcceptedProjectionCoordinate(
        **{
            **base.model_dump(),
            "git_oid": "3" * len(base.git_oid),
            "semantic_root": "sha256:" + "44" * 32,
            "generation_root": "sha256:" + "55" * 32,
        }
    )

    evaluation = evaluate_proposal_tree(
        base_tree=base_tree,
        current_tree=concurrent,
        proposed_tree=proposed,
        current=moved,
        bodies=instance.body_store(),
        timestamp=TIMESTAMP,
        rebased=True,
        actor_id="owner",
    )

    assert evaluation.candidate is None
    assert [item.code for item in evaluation.diagnostics] == ["cruxible.rebase.member_conflict"]
    assert "old_parent_digest" in evaluation.diagnostics[0].message
    assert "new_parent_digest" in evaluation.diagnostics[0].message
    assert "proposed_digest" in evaluation.diagnostics[0].message


def test_atomic_review_cannot_hide_invalidation_members(tmp_path: Path) -> None:
    instance, owner = initialize_local(tmp_path)
    base = instance.accepted_coordinate()
    original_subject = subject()
    original_claim_type = claim_type(
        "project.work_item.status",
        pins=(
            ArtifactPin(
                role="example-subject",
                target=original_subject.identity,
                artifact_digest=subject_digest(original_subject).tagged,
            ),
        ),
    )
    claim_path = "claim-types/project.work_item/status.json"
    initial = instance.proposal_service().submit(
        actor=AuthenticatedActor(actor_id="owner"),
        request=ProposalAdmissionRequest(
            target_ref="refs/proposals/owner/initial-closure",
            proposed_base_oid=base.git_oid,
        ),
        candidate_tree=core_assigned(
            instance,
            {
                **instance.tree_at(base.git_oid),
                SUBJECT_PATH: render_subject(original_subject),
                claim_path: render_claim_type(original_claim_type),
            },
        ),
        timestamp=TIMESTAMP,
    )
    assert isinstance(initial.candidate, CandidateRecord)
    approver = client_material(instance.root.parent, instance)
    initial_approval = _sign(
        approver,
        initial.candidate.candidate_digest,
        base.semantic_root,
    )
    service_submit_playbill_approval(
        instance,
        proposal_id=initial.admission.proposal_id,
        attestation=initial_approval.attestation,
        authenticated_submitter=approver.principal.principal_id,
    )
    assert (
        service_activate_playbill_proposal(
            instance,
            proposal_id=initial.admission.proposal_id,
            activated_by="owner",
        ).status
        == "accepted"
    )

    current = instance.accepted_coordinate()
    retired_subject = subject(
        lifecycle=ArtifactLifecycle(
            state="retired",
            predecessor_digest=subject_digest(original_subject).tagged,
        )
    )
    retired_claim_type = original_claim_type.model_copy(
        update={
            "pins": (
                ArtifactPin(
                    role="example-subject",
                    target=retired_subject.identity,
                    artifact_digest=subject_digest(retired_subject).tagged,
                ),
            ),
            "lifecycle": ArtifactLifecycle(
                state="retired",
                predecessor_digest=claim_type_digest(original_claim_type).tagged,
            ),
        }
    )
    invalidation = instance.proposal_service().submit(
        actor=AuthenticatedActor(actor_id="owner"),
        request=ProposalAdmissionRequest(
            target_ref="refs/proposals/owner/retire-closure",
            proposed_base_oid=current.git_oid,
        ),
        candidate_tree={
            **instance.tree_at(current.git_oid),
            SUBJECT_PATH: render_subject(retired_subject),
            claim_path: render_claim_type(retired_claim_type),
        },
        timestamp="2026-08-16T14:01:00.000000Z",
    )
    assert isinstance(invalidation.candidate, CandidateRecord)
    review = service_review_playbill_proposal(
        instance,
        proposal_id=invalidation.admission.proposal_id,
        access=BodyAccessContext(principal_id="owner", can_read_body=False),
        detail=True,
    )

    # The Subject's key Claim is retired with it, in the same change (core derives it).
    assert tuple(item.closure_role for item in review.members) == (
        "invalidation",
        "invalidation",
        "invalidation",
    )
    assert any(item.path.startswith("claims/") for item in review.members)
    rendered = render_playbill_proposal_review(review)
    assert rendered.count("Closure role: invalidation") == 3
    assert rendered.count("Semantic delta:") == 3
    assert all(member.semantic_delta for member in review.members)


def test_detailed_review_render_with_body_redactions_and_withheld_creates_deletes(
    tmp_path: Path,
) -> None:
    """B5: body redactions do not suppress create/delete fields, and withheld detail is explicit."""
    instance, _owner = initialize_local(tmp_path)
    base = instance.accepted_coordinate()
    ct = claim_type("project.work_item.note")
    claim_path = "claim-types/project.work_item/note.json"
    submitted = instance.proposal_service().submit(
        actor=AuthenticatedActor(actor_id="owner"),
        request=ProposalAdmissionRequest(
            target_ref="refs/proposals/owner/create-claim-type",
            proposed_base_oid=base.git_oid,
        ),
        candidate_tree=core_assigned(
            instance,
            {
                **instance.tree_at(base.git_oid),
                claim_path: render_claim_type(ct),
            },
        ),
        timestamp=TIMESTAMP,
    )
    assert isinstance(submitted.candidate, CandidateRecord)

    # 1. Ordinary body redactions (can_read_body=False) still render newly created member fields.
    review = service_review_playbill_proposal(
        instance,
        proposal_id=submitted.admission.proposal_id,
        access=BodyAccessContext(principal_id="owner", can_read_body=False),
        detail=True,
    )
    assert review.redactions == ("body", "readable_diff", "source_mapping")
    created_member = next(m for m in review.members if m.path == claim_path)
    assert created_member.disposition == "create"
    assert created_member.semantic_delta == ()
    rendered = render_playbill_proposal_review(review)
    assert "(no semantic field changes)" not in rendered
    assert '"project.work_item.note"' in rendered

    # 2. When detail is withheld due to redaction on a create or delete member,
    #    real ProposalReview.model_validate accepts `withheld` and renders disposition + notice.
    from cruxible_client.contracts.capture_reads import BodyRestricted
    from cruxible_core.service.proposals.review import ProposalReview

    deleted_member = created_member.model_copy(
        update={
            "path": "claim-types/project.work_item/deleted.json",
            "disposition": "delete",
            "base_semantic_artifact": created_member.candidate_semantic_artifact,
            "candidate_semantic_artifact": None,
            "semantic_delta": (),
        }
    )
    notice = BodyRestricted(
        capture_digests=("sha256:" + "a" * 64,),
        capture_kinds=("CaptureKind:sec.restricted",),
    )
    raw_withheld = {
        **review.model_dump(mode="json"),
        "members": [
            created_member.model_dump(mode="json"),
            deleted_member.model_dump(mode="json"),
        ],
        "withheld": notice.model_dump(mode="json"),
    }
    withheld_review = ProposalReview.model_validate(raw_withheld)
    assert withheld_review.withheld is not None
    rendered_withheld = render_playbill_proposal_review(withheld_review)
    assert "(no semantic field changes)" not in rendered_withheld
    assert "(create; semantic field detail withheld due to redaction)" in rendered_withheld
    assert "(delete; semantic field detail withheld due to redaction)" in rendered_withheld
    assert '"project.work_item.note"' not in rendered_withheld
