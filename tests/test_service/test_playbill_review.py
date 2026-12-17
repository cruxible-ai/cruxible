"""PB-E structured review and client-held signing tests."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from cruxible_client.contracts.declared_blocks import (
    PresentationPolicy,
    ProjectionAdvisoryPolicy,
    ProjectionCoverageBinding,
    ProjectionCoverageObservation,
    ReviewWorkspaceObservation,
)
from cruxible_client.contracts.errors import SigningKeyError
from cruxible_client.contracts.procedures.artifacts import render_procedure
from cruxible_client.contracts.projection import AcceptedCoordinate as ClientAcceptedCoordinate
from cruxible_core.indexes.projection import AcceptedCoordinate
from cruxible_core.ledger.signing import LocalEd25519ApprovalSigner
from cruxible_core.procedures.reference_binding import authored_procedure
from cruxible_core.service.authoring.documents import (
    service_propose_playbill_document,
    service_propose_playbill_principal_change,
    service_store_playbill_body,
    service_submit_playbill_approval,
)
from cruxible_core.service.proposals.review import (
    ProjectionAdvisory,
    ReviewedMember,
    _projection_advisory,
    render_playbill_approval_summary,
    render_playbill_proposal_review,
    render_playbill_proposal_review_pointer,
    service_prepare_playbill_approval,
    service_review_playbill_proposal,
)
from cruxible_core.storage.cas import BodyAccessContext
from tests.core_support._claim_authoring_support import service_propose_playbill_claim
from tests.core_support._knowledge_loop_support import activate, authoring
from tests.core_support._support import generate_client
from tests.test_authoring.test_authoring_preflight import _seed_claim_surface
from tests.test_integration.test_graph_v4_provider_closure import _accepted_procedure
from tests.test_service.test_playbill_documents import TIMESTAMP, _instance, _shell

CLAIM_PROJECTION_POLICY = PresentationPolicy(
    projection_advisories=ProjectionAdvisoryPolicy(claim=True, procedure=True)
)


def _claim_proposal(tmp_path: Path, *, work_item: str = "wi-99"):  # type: ignore[no-untyped-def]
    instance, owner, _reviewer = _instance(tmp_path)
    _seed_claim_surface(instance, owner)
    proposed = service_propose_playbill_claim(
        instance,
        authoring=authoring(work_item, "ready", with_claim_type=False),
        actor_id="owner",
        proposal_name=f"projection-{work_item}",
        timestamp=TIMESTAMP,
    )
    return instance, owner, proposed


def _review_observation(instance, *, coordinate=None):  # type: ignore[no-untyped-def]
    selected = coordinate or instance.accepted_coordinate()
    public = ClientAcceptedCoordinate.model_validate(
        AcceptedCoordinate.from_internal(selected).model_dump(mode="json")
    )
    return ReviewWorkspaceObservation(
        presentation_policy=CLAIM_PROJECTION_POLICY,
        projection_coverage=ProjectionCoverageObservation(
            coordinate=public,
            complete_kinds=("Claim", "Procedure"),
            bindings=(),
        ),
    )


def test_review_and_signing_keep_private_key_outside_wire_contract(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    instance, _owner, reviewer = _instance(tmp_path)
    body = service_store_playbill_body(instance, content=b"# Cruxible\n\nGoverned prose.\n")
    proposed = service_propose_playbill_document(
        instance,
        shell=_shell(body.digest),
        actor_id="owner",
        proposal_name="review",
        timestamp=TIMESTAMP,
    )
    proposal_id = proposed.proposal.admission.proposal_id

    monkeypatch.setattr(instance, "tree_at", lambda _oid: pytest.fail("review must select members"))
    monkeypatch.setattr(
        instance,
        "proposal_tree",
        lambda *_a, **_k: pytest.fail("review must select proposal members"),
    )
    review = service_review_playbill_proposal(
        instance,
        proposal_id=proposal_id,
        access=BodyAccessContext(principal_id="owner", can_read_body=True),
        detail=True,
    )
    assert review.coordinate_kind == "provisional"
    assert review.base_oid == review.settlement_base.git_oid
    assert review.parent_semantic_root == review.settlement_base.semantic_root
    assert review.candidate_digest == review.candidate.candidate_digest
    assert review.complete_members == review.candidate.members
    assert review.documents[0].candidate_source_mapping is not None
    assert "+# Cruxible" in (review.documents[0].readable_diff or "")
    assert review.attestation_coverage["coverage"] == "containing_change_set"
    rendered = render_playbill_proposal_review(review)
    assert f"Candidate: {review.candidate_digest}" in rendered
    assert f"Settlement base OID: {review.base_oid}" in rendered
    # `proposal approve` shows the summary by default and the full rendering on --full.
    page = service_review_playbill_proposal(
        instance,
        proposal_id=proposal_id,
        access=BodyAccessContext(principal_id="owner", can_read_body=True),
        groups=False,
    )
    summary = render_playbill_approval_summary(review, page)
    assert f"Candidate: {review.candidate_digest}" in summary
    assert f"Changes: {len(review.members)} created / 0 revised / 0 retired" in summary
    assert "Required approvals: " in summary
    assert "Semantic delta" not in summary
    assert f"Proposal admission tier: {review.candidate.required_tier}" in rendered
    assert "Approve requires: graph_write" in rendered
    assert "Activate requires: graph_write" in rendered

    # `proposal review` prints the ledger coordinates instead: the diff a
    # reviewer runs, and the two note refs carrying the daemon's own records.
    pointer = render_playbill_proposal_review_pointer(review)
    key = review.proposal_id.removeprefix("sha256:")
    assert f"git diff cruxible-ledger/accepted...cruxible-ledger/proposals/{key}" in pointer
    # The note reads name the branch a reviewer actually holds, not a
    # placeholder they would have to resolve: the notes are attached to the
    # projected review commit, which is what the mirror and the workspace carry.
    assert (
        f"git notes --ref=refs/notes/cruxible-eval show cruxible-ledger/proposals/{key}" in pointer
    )
    assert (
        f"git notes --ref=refs/notes/cruxible-approval show cruxible-ledger/proposals/{key}"
        in pointer
    )
    assert "git fetch origin '+refs/notes/*:refs/notes/*'" in pointer
    assert "--json" in pointer
    # One line per member says what the change set does; the diff stays in Git.
    assert f"Changes ({len(review.members)}):" in pointer
    # Nothing of the second rendering survives in it.
    assert "Semantic delta" not in pointer
    assert "+# Cruxible" not in pointer

    advisory_rendered = render_playbill_proposal_review(
        review.model_copy(
            update={
                "projection_advisory": ProjectionAdvisory(
                    unprojected_count=1,
                    artifact_identities=("Procedure:release-guard",),
                    message=(
                        "1 changed artifact has no projection coverage; "
                        "reviewers will see raw JSON only"
                    ),
                )
            }
        )
    )
    assert "Projection advisory: 1 changed artifact" in advisory_rendered

    redacted = service_review_playbill_proposal(
        instance,
        proposal_id=proposal_id,
        access=BodyAccessContext(principal_id="reader"),
        detail=True,
    )
    assert redacted.documents[0].readable_diff is None
    assert redacted.documents[0].candidate_source_mapping is None
    assert "body" in redacted.redactions
    assert body.digest in redacted.model_dump_json()
    assert "Governed prose" not in redacted.model_dump_json()

    challenge = service_prepare_playbill_approval(
        instance,
        proposal_id=proposal_id,
        signer_id="reviewer",
        access=BodyAccessContext(principal_id="reviewer", can_read_body=True),
    )
    serialized = challenge.model_dump_json()
    assert str(reviewer.private_key_path) not in serialized
    assert challenge.statement.payload_digest == review.candidate_digest
    assert challenge.statement.signing_semantic_root == review.parent_semantic_root

    signer = LocalEd25519ApprovalSigner.open(
        signer_id="reviewer",
        private_key_path=reviewer.private_key_path,
        expected_public_key=challenge.signer_principal.public_key,
        forbidden_roots=(instance.root, tmp_path / "workspace"),
    )
    attestation = signer.sign(challenge.statement)
    receipt = service_submit_playbill_approval(
        instance,
        proposal_id=proposal_id,
        attestation=attestation,
        authenticated_submitter="bearer-owner",
    )
    assert receipt.signer_id == "reviewer"
    assert receipt.submitted_by == "bearer-owner"


def test_local_signer_refuses_exposed_or_wrong_key(tmp_path: Path) -> None:
    instance, owner, reviewer = _instance(tmp_path)
    with pytest.raises(SigningKeyError, match="does not match"):
        LocalEd25519ApprovalSigner.open(
            signer_id="owner",
            private_key_path=owner.private_key_path,
            expected_public_key=reviewer.principal.public_key,
            forbidden_roots=(instance.root, tmp_path / "workspace"),
        )

    os.chmod(owner.private_key_path, 0o644)
    with pytest.raises(SigningKeyError, match="permissions"):
        LocalEd25519ApprovalSigner.open(
            signer_id="owner",
            private_key_path=owner.private_key_path,
            expected_public_key=owner.principal.public_key,
            forbidden_roots=(instance.root, tmp_path / "workspace"),
        )


def test_lifecycle_review_names_the_proposing_actor(tmp_path: Path) -> None:
    instance, owner, _reviewer = _instance(tmp_path)
    keys = tmp_path / "keys-alice"
    keys.mkdir()
    record = generate_client(
        tmp_path, managed_root=tmp_path / "managed-alice", principal_id="alice", roles=("reviewer",)
    )
    proposal = service_propose_playbill_principal_change(
        instance,
        principal=record.principal,
        proposal_name="alice",
        actor_id=owner.principal.principal_id,
        timestamp=TIMESTAMP,
    )
    review = service_review_playbill_proposal(
        instance,
        proposal_id=proposal.proposal.admission.proposal_id,
        access=BodyAccessContext(principal_id="owner", can_read_body=True),
        detail=True,
    )
    rendered = render_playbill_proposal_review(review)
    assert f"{owner.principal.principal_id}'s own signature" in rendered
    assert "Required approvals: none" not in rendered


def test_candidate_projection_advisory_counts_generated_successors_and_excludes_invalidations(
    tmp_path: Path,
) -> None:
    instance, _owner, _reviewer = _instance(tmp_path)
    procedure = _accepted_procedure()
    settlement = AcceptedCoordinate.from_internal(instance.accepted_coordinate())
    public = ClientAcceptedCoordinate.model_validate(settlement.model_dump(mode="json"))
    coverage = ProjectionCoverageObservation(
        coordinate=public,
        complete_kinds=("Procedure",),
        bindings=(),
    )

    def member(role: str) -> ReviewedMember:
        return ReviewedMember(
            path=procedure.path,
            artifact_kind="procedure",
            disposition="added",
            closure_role=role,  # type: ignore[arg-type]
            predecessor_artifact_digest=None,
            candidate_artifact_digest=procedure.artifact_digest,
            base_semantic_artifact=None,
            candidate_semantic_artifact={},
            semantic_delta=(),
            law_identifier="procedure-law",
            law_digest="sha256:" + "1" * 64,
            law_evidence={},
            dependency_proof_refs=(),
        )

    # The Procedure catalog advisory is off by default; a kit or workspace
    # opts in.
    default_policy = ReviewWorkspaceObservation(
        presentation_policy=PresentationPolicy(),
        projection_coverage=coverage,
    )
    assert (
        _projection_advisory(
            members=(member("generated_successor"),),
            candidate_tree={procedure.path: render_procedure(authored_procedure(procedure))},
            settlement_base=settlement,
            workspace_observation=default_policy,
        )
        is None
    )
    observation = default_policy.model_copy(update={"presentation_policy": CLAIM_PROJECTION_POLICY})
    advisory = _projection_advisory(
        members=(member("generated_successor"),),
        candidate_tree={procedure.path: render_procedure(authored_procedure(procedure))},
        settlement_base=settlement,
        workspace_observation=observation.model_dump(mode="json"),
    )

    assert advisory is not None
    assert advisory.unprojected_count == 1
    assert advisory.artifact_identities == (procedure.procedure.identity.qualified,)
    assert "reviewers will see raw JSON only" in advisory.message
    assert (
        _projection_advisory(
            members=(member("invalidation"),),
            candidate_tree={procedure.path: render_procedure(authored_procedure(procedure))},
            settlement_base=settlement,
            workspace_observation=observation,
        )
        is None
    )

    projected = observation.model_copy(
        update={
            "projection_coverage": coverage.model_copy(
                update={
                    "bindings": (
                        ProjectionCoverageBinding(
                            artifact=procedure.procedure.identity,
                            workspace_path="runbooks/release.md",
                            evidence_kind="procedure_catalog",
                        ),
                    )
                }
            )
        }
    )
    assert (
        _projection_advisory(
            members=(member("authored"),),
            candidate_tree={procedure.path: render_procedure(authored_procedure(procedure))},
            settlement_base=settlement,
            workspace_observation=projected,
        )
        is None
    )


def test_review_uses_projection_evidence_from_a_newer_accepted_head(tmp_path: Path) -> None:
    instance, owner, proposed = _claim_proposal(tmp_path)
    proposal_id = proposed.proposal.proposal.admission.proposal_id
    access = BodyAccessContext(principal_id="owner", can_read_body=True)
    base = instance.accepted_coordinate()

    at_base = service_review_playbill_proposal(
        instance,
        proposal_id=proposal_id,
        access=access,
        workspace_observation=_review_observation(instance, coordinate=base),
        detail=True,
    )
    assert at_base.projection_advisory is not None
    assert at_base.projection_evidence is not None
    assert at_base.projection_evidence.status == "used"

    activate(instance, owner, proposed)
    head = instance.accepted_coordinate()
    assert head != base
    at_head = service_review_playbill_proposal(
        instance,
        proposal_id=proposal_id,
        access=access,
        workspace_observation=_review_observation(instance, coordinate=head),
        detail=True,
    )

    assert at_head.projection_advisory is not None
    assert at_head.projection_evidence is not None
    assert at_head.projection_evidence.status == "used"
    assert at_head.projection_evidence.coordinate is not None
    assert at_head.projection_evidence.coordinate.git_oid == head.git_oid
    assert f"Projection evidence: used@{head.git_oid}." in render_playbill_proposal_review(at_head)
    assert instance.accepted_coordinate() == head


def test_review_names_projection_evidence_older_than_the_settlement_base(
    tmp_path: Path,
) -> None:
    instance, owner, first = _claim_proposal(tmp_path)
    stale = instance.accepted_coordinate()
    activate(instance, owner, first)
    second = service_propose_playbill_claim(
        instance,
        authoring=authoring("wi-100", "ready", with_claim_type=False),
        actor_id="owner",
        proposal_name="projection-wi-100",
        timestamp="2026-08-24T17:00:04.000000Z",
    )

    review = service_review_playbill_proposal(
        instance,
        proposal_id=second.proposal.proposal.admission.proposal_id,
        access=BodyAccessContext(principal_id="owner", can_read_body=True),
        workspace_observation=_review_observation(instance, coordinate=stale),
        detail=True,
    )

    assert review.projection_advisory is None
    assert review.projection_evidence is not None
    assert review.projection_evidence.status == "rejected"
    assert review.projection_evidence.reason == "coordinate_before_settlement_base"
    assert (
        "Projection evidence: rejected:coordinate_before_settlement_base."
        in render_playbill_proposal_review(review)
    )


@pytest.mark.parametrize(
    ("observation", "reason"),
    (
        ({"tag": "not-a-review-observation"}, "observation_invalid"),
        (
            {"tag": "playbill-review-workspace-observation-v1"},
            "coverage_missing",
        ),
    ),
)
def test_review_names_rejected_projection_evidence(
    tmp_path: Path,
    observation: dict[str, object],
    reason: str,
) -> None:
    instance, _owner, proposed = _claim_proposal(tmp_path)
    review = service_review_playbill_proposal(
        instance,
        proposal_id=proposed.proposal.proposal.admission.proposal_id,
        access=BodyAccessContext(principal_id="owner", can_read_body=True),
        workspace_observation=observation,
        detail=True,
    )

    assert review.projection_advisory is None
    assert review.projection_evidence is not None
    assert review.projection_evidence.status == "rejected"
    assert review.projection_evidence.reason == reason


def test_change_lines_print_claims_as_the_write_verbs_do() -> None:
    from types import SimpleNamespace

    from cruxible_core.service.proposals.review import proposal_change_lines

    def claim(value: object, *, state: str = "live", kind: str = "literal") -> dict[str, object]:
        claim_object: dict[str, object] = {"kind": kind}
        if kind == "subject":
            # A SubjectClaimObject names its Subject by ``address``.
            claim_object["address"] = {"artifact_path": f"subjects/{value}.json"}
        elif kind == "none":
            if value is not None:
                claim_object["of"] = {"kind": "literal", "value": value}
        else:
            claim_object["value"] = value
        return {
            "identity": {"kind": "Claim", "name": "CLM-1"},
            "lifecycle": {"state": state},
            "statement": {
                "subject": {"artifact_path": "subjects/app.service/payments.json"},
                "predicate": "app.service.owner",
                "object": claim_object,
            },
        }

    def member(
        base: dict[str, object] | None, candidate: dict[str, object] | None, **extra: object
    ) -> SimpleNamespace:
        values: dict[str, object] = {
            "artifact_kind": "claim",
            "path": "claims/x.json",
            "disposition": "replace",
            "closure_role": "authored",
            "base_semantic_artifact": base,
            "candidate_semantic_artifact": candidate,
        }
        values.update(extra)
        return SimpleNamespace(**values)

    review = SimpleNamespace(
        rationale="Reassigned.",
        members=(
            member(None, claim("ada")),
            member(claim("ada"), claim("grace")),
            member(claim("grace"), claim("grace", state="retired")),
            member(claim(True), claim(True)),
            member(None, claim("app.library/libfoo", kind="subject")),
            member(claim("grace"), claim(None, kind="none")),
            member(None, claim("ada", kind="none")),
            member(
                None,
                None,
                artifact_kind="subject",
                path="subjects/app.service/x.json",
                disposition="add",
                closure_role="generated_successor",
            ),
        ),
    )
    assert proposal_change_lines(review) == [  # type: ignore[arg-type]
        "Why:",
        "  Reassigned.",
        "Changes (8):",
        "  set app.service/payments owner: ada  [CLM-1]",
        "  set app.service/payments owner: ada -> grace  [CLM-1]",
        "  retire app.service/payments owner: grace  [CLM-1]",
        # A settle fallback re-citing a re-read file: the value did not move.
        "  reobserve app.service/payments owner: true (value unchanged)  [CLM-1]",
        "  set app.service/payments owner: app.library/libfoo  [CLM-1]",
        "  set app.service/payments owner: grace -> none  [CLM-1]",
        "  set app.service/payments owner: none of ada  [CLM-1]",
        "  add subject subjects/app.service/x.json  (generated successor)",
    ]


def test_a_same_value_revision_is_a_rebind_only_when_it_leaves_a_citation_out() -> None:
    """Review reads a re-cite as history does: rebound vs reobserved (coldsdk-12)."""

    from cruxible_core.service.proposals.review_view import claim_change_row

    def claim(*citations: str) -> dict[str, object]:
        return {
            "statement": {
                "subject": {"artifact_path": "subjects/acme/widget.json"},
                "predicate": "acme.price",
                "object": {"kind": "literal", "value": 42},
                "role": "observation",
            },
            "backing": {
                "citations": [
                    {"citation_id": f"cit:{item}", "capture_digest": f"sha256:{item}"}
                    for item in citations
                ]
            },
        }

    def op(old: dict[str, object], new: dict[str, object]) -> str:
        return claim_change_row(
            path="claims/CL/CLM-1.json",
            disposition="replace",
            old=old,
            new=new,
            verdict="supported",
            cardinality=lambda _predicate: "one",
            base_oid="0" * 40,
        )[3]

    assert op(claim("a"), claim("a", "b")) == "set"  # evidence added: reobserved
    assert op(claim("a"), claim("b")) == "rebind"  # a held citation replaced: rebound


def test_detailed_review_deduplicates_member_evidence_and_create_deltas(tmp_path: Path) -> None:
    """E4: detailed ProposalReview avoids echoing law_evidence, proof refs, and create deltas."""

    import json

    from cruxible_client import contracts as client_contracts
    from cruxible_client.authoring.approval import _checked_review
    from cruxible_client.contracts.write import WriteRequest
    from cruxible_core.service.authoring.write_verbs import service_playbill_write
    from cruxible_core.service.proposals.review import ProposalReview
    from tests.core_support._write_support import KIND, caller, seed_write_surface
    from tests.test_floor.test_floor_index import _set

    instance, _owner = seed_write_surface(tmp_path)
    try:
        changes = [
            _set(f"{KIND}/wi-{idx}", "title", f"Work item {idx} with descriptive text")
            for idx in range(1, 35)
        ]
        result = service_playbill_write(
            instance,
            request=WriteRequest.model_validate(
                {"because": "Batch write test", "changes": changes, "accept": "never"}
            ),
            caller=caller(),
        )
        assert result.proposal is not None
        proposal_id = result.proposal.proposal_id
        review = service_review_playbill_proposal(
            instance,
            proposal_id=proposal_id,
            access=BodyAccessContext(principal_id="owner", can_read_body=True),
            detail=True,
        )
        assert isinstance(review, ProposalReview)
        assert len(review.members) == len(review.candidate.members)
        for rendered, candidate_member in zip(
            review.members, review.candidate.members, strict=True
        ):
            assert rendered.law_evidence == {
                "law_evidence_digest": candidate_member.law_evidence_digest
            }
            assert rendered.dependency_proof_refs == ()
            if rendered.base_semantic_artifact is None:
                assert rendered.semantic_delta == ()

        dumped = review.model_dump(mode="json")
        # Wire ProposalReview stays strictly valid for SDK approve(reviewed=...).
        wire_review = client_contracts.ProposalReview.model_validate(dumped)
        _checked_review(wire_review, proposal_id)

        compact_bytes = len(json.dumps(dumped))
        members_bytes = len(json.dumps(dumped["members"]))
        # Previously 1.91 MB total / 1.22 MB in members for 34 create writes.
        assert compact_bytes < 1_000_000
        assert members_bytes < 300_000

        # Text rendering still includes expanded fields for newly created members.
        rendered_text = render_playbill_proposal_review(review)
        assert "Work item 1 with descriptive text" in rendered_text
    finally:
        instance.settled_workspace_advertisement()


def test_item11_render_proposal_review_shows_admin_activation_tier_for_provider_code(
    tmp_path: Path,
) -> None:
    """Item 11: render_proposal_review prints 'Activate requires: admin' when the candidate
    stages executable Provider code (requires_admin=True), matching text_display.py and
    CLI `proposal approve --full`, and keeps 'Activate requires: graph_write' otherwise.
    """
    from cruxible_client import contracts as client_contracts
    from cruxible_client.contracts.proposal_summary import ReviewedProviderCodeDiff
    from cruxible_client.contracts.write import SetChange, WriteRequest
    from cruxible_core.service.authoring.write_verbs import service_playbill_write
    from cruxible_core.service.proposals.review import ProposalReview
    from tests.core_support._write_support import KIND, caller, seed_write_surface

    instance, _owner = seed_write_surface(tmp_path)
    result = service_playbill_write(
        instance,
        request=WriteRequest(
            because="Item 11 review tier check",
            changes=(SetChange(subject=f"{KIND}/wi-1", field="title", value="ordinary claim"),),
            accept="never",
        ),
        caller=caller(),
    )
    assert result.proposal is not None
    review = service_review_playbill_proposal(
        instance,
        proposal_id=result.proposal.proposal_id,
        access=BodyAccessContext(principal_id="owner", can_read_body=True),
        detail=True,
    )
    assert isinstance(review, ProposalReview)
    assert review.requires_admin is False

    # Ordinary proposal: graph_write.
    ordinary_text = render_playbill_proposal_review(review)
    assert "Approve requires: graph_write" in ordinary_text
    assert "Activate requires: graph_write" in ordinary_text
    assert "Activate requires: admin" not in ordinary_text

    # Executable Provider code staged (requires_admin=True): admin (both core & wire models).
    admin_review = review.model_copy(update={"requires_admin": True})
    admin_text = render_playbill_proposal_review(admin_review)
    assert "Approve requires: graph_write" in admin_text
    assert "Activate requires: admin" in admin_text
    assert "Activate requires: graph_write" not in admin_text

    wire_admin = client_contracts.ProposalReview.model_validate(
        admin_review.model_dump(mode="json")
    )
    wire_admin_text = render_playbill_proposal_review(wire_admin)
    assert "Activate requires: admin" in wire_admin_text
    assert "Activate requires: graph_write" not in wire_admin_text

    # Retired-only provider diff with requires_admin=False stays graph_write.
    retired_diff = ReviewedProviderCodeDiff(
        provider="acme.old",
        build="b1",
        action="retired",
        artifact_kind="cas_python",
    )
    retired_review = review.model_copy(
        update={"requires_admin": False, "code_diffs": (retired_diff,)}
    )
    retired_text = render_playbill_proposal_review(retired_review)
    assert "Activate requires: graph_write" in retired_text
    assert "Activate requires: admin" not in retired_text


def test_item13_detailed_proposal_review_scales_o1_with_accepted_generations(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Item 13 (dev.law/per-change-cost-invariant-at-scale): detailed proposal review
    verifies settlement_base and workspace_observation in O(1) via indexed history lookup
    rather than scanning all accepted generations, staying flat across 5 vs 50 extra
    generations (10x) both with and without workspace_observation.
    """
    from typing import Any

    from cruxible_client.contracts.write import SetChange, WriteRequest
    from cruxible_core.runtime.instance import PlaybillInstance
    from cruxible_core.service.authoring.write_verbs import service_playbill_write
    from tests.core_support._write_support import KIND, caller, seed_write_surface

    def _measure(label: str, extra_generations: int) -> dict[str, dict[str, int]]:
        inst, _owner = seed_write_surface(tmp_path / label)
        earlier_coord = AcceptedCoordinate.from_internal(inst.accepted_coordinate())
        for idx in range(extra_generations):
            w = service_playbill_write(
                inst,
                request=WriteRequest(
                    because=f"Advance accepted history {idx}",
                    changes=(SetChange(subject=f"{KIND}/wi-2", field="title", value=f"gen-{idx}"),),
                ),
                caller=caller(),
            )
            assert w.status == "accepted"

        # Stage one pending proposal at current head, then advance one more generation so
        # we can also test workspace_observation at a newer accepted head.
        staged = service_playbill_write(
            inst,
            request=WriteRequest(
                because="Pending proposal for O(1) review test",
                changes=(SetChange(subject=f"{KIND}/wi-1", field="title", value="pending-review"),),
                accept="never",
            ),
            caller=caller(),
        )
        assert staged.proposal is not None
        proposal_id = staged.proposal.proposal_id
        base_coord = AcceptedCoordinate.from_internal(inst.accepted_coordinate())

        w_after = service_playbill_write(
            inst,
            request=WriteRequest(
                because="Advance one generation past proposal base",
                changes=(SetChange(subject=f"{KIND}/wi-2", field="title", value="after-base"),),
            ),
            caller=caller(),
        )
        assert w_after.status == "accepted"
        newer_coord = AcceptedCoordinate.from_internal(inst.accepted_coordinate())
        access = BodyAccessContext(principal_id="owner", can_read_body=True)

        # Warm the refusal index once outside the measurement so we measure steady-state review.
        service_review_playbill_proposal(inst, proposal_id=proposal_id, access=access, detail=True)

        counts = {"accepted_history": 0, "coordinate_for_oid": 0, "generation_for_oid": 0}
        orig_hist = PlaybillInstance.accepted_history
        orig_coord = PlaybillInstance.coordinate_for_oid
        orig_gen = PlaybillInstance._generation_for_oid

        def _count_hist(self: PlaybillInstance) -> Any:
            counts["accepted_history"] += 1
            return orig_hist(self)

        def _count_coord(self: PlaybillInstance, oid: str) -> Any:
            counts["coordinate_for_oid"] += 1
            return orig_coord(self, oid)

        def _count_gen(self: PlaybillInstance, oid: str) -> Any:
            counts["generation_for_oid"] += 1
            return orig_gen(self, oid)

        results: dict[str, dict[str, int]] = {}
        with monkeypatch.context() as mp:
            mp.setattr(PlaybillInstance, "accepted_history", _count_hist)
            mp.setattr(PlaybillInstance, "coordinate_for_oid", _count_coord)
            mp.setattr(PlaybillInstance, "_generation_for_oid", _count_gen)

            # 1. Without workspace_observation.
            for k in counts:
                counts[k] = 0
            r_none = service_review_playbill_proposal(
                inst, proposal_id=proposal_id, access=access, detail=True
            )
            assert r_none.projection_evidence is None
            assert counts["accepted_history"] == 0
            results["none"] = dict(counts)

            # 2. With workspace_observation at settlement base (short-circuit, status='used').
            obs_base = ReviewWorkspaceObservation(
                presentation_policy=CLAIM_PROJECTION_POLICY,
                projection_coverage=ProjectionCoverageObservation(
                    coordinate=base_coord,
                    complete_kinds=("Claim",),
                    bindings=(),
                ),
            )
            for k in counts:
                counts[k] = 0
            r_base = service_review_playbill_proposal(
                inst,
                proposal_id=proposal_id,
                access=access,
                workspace_observation=obs_base,
                detail=True,
            )
            assert r_base.projection_evidence is not None
            assert r_base.projection_evidence.status == "used"
            assert r_base.projection_evidence.coordinate == base_coord
            assert r_base.projection_advisory is not None
            assert counts["accepted_history"] == 0
            results["base"] = dict(counts)

            # 3. With workspace_observation at newer accepted head (status='used').
            obs_newer = ReviewWorkspaceObservation(
                presentation_policy=CLAIM_PROJECTION_POLICY,
                projection_coverage=ProjectionCoverageObservation(
                    coordinate=newer_coord,
                    complete_kinds=("Claim",),
                    bindings=(),
                ),
            )
            for k in counts:
                counts[k] = 0
            r_used = service_review_playbill_proposal(
                inst,
                proposal_id=proposal_id,
                access=access,
                workspace_observation=obs_newer,
                detail=True,
            )
            assert r_used.projection_evidence is not None
            assert r_used.projection_evidence.status == "used"
            assert r_used.projection_evidence.coordinate == newer_coord
            assert r_used.projection_advisory is not None
            assert counts["accepted_history"] == 0
            results["used"] = dict(counts)

            # 4. With workspace_observation before settlement base (rejected).
            obs_older = ReviewWorkspaceObservation(
                presentation_policy=CLAIM_PROJECTION_POLICY,
                projection_coverage=ProjectionCoverageObservation(
                    coordinate=earlier_coord,
                    complete_kinds=("Claim",),
                    bindings=(),
                ),
            )
            for k in counts:
                counts[k] = 0
            r_older = service_review_playbill_proposal(
                inst,
                proposal_id=proposal_id,
                access=access,
                workspace_observation=obs_older,
                detail=True,
            )
            assert r_older.projection_evidence is not None
            assert r_older.projection_evidence.status == "rejected"
            assert r_older.projection_evidence.reason == "coordinate_before_settlement_base"
            assert r_older.projection_advisory is None
            assert counts["accepted_history"] == 0
            results["older"] = dict(counts)

            # 5. With tampered semantic_root on an accepted OID (coordinate_not_accepted).
            obs_tampered = ReviewWorkspaceObservation(
                presentation_policy=CLAIM_PROJECTION_POLICY,
                projection_coverage=ProjectionCoverageObservation(
                    coordinate=newer_coord.model_copy(
                        update={"semantic_root": "sha256:" + "0" * 64}
                    ),
                    complete_kinds=("Claim",),
                    bindings=(),
                ),
            )
            for k in counts:
                counts[k] = 0
            r_tampered = service_review_playbill_proposal(
                inst,
                proposal_id=proposal_id,
                access=access,
                workspace_observation=obs_tampered,
                detail=True,
            )
            assert r_tampered.projection_evidence is not None
            assert r_tampered.projection_evidence.status == "rejected"
            assert r_tampered.projection_evidence.reason == "coordinate_not_accepted"
            assert counts["accepted_history"] == 0
            results["tampered"] = dict(counts)

        return results

    (tmp_path / "small").mkdir()
    (tmp_path / "large").mkdir()
    small = _measure("small", 5)
    large = _measure("large", 50)
    for case in ("none", "base", "used", "older", "tampered"):
        assert large[case] == small[case], (
            f"detailed proposal review work grew with generation count ({case}): "
            f"small={small[case]} large={large[case]}"
        )
        assert large[case]["accepted_history"] == 0, large[case]
        assert large[case]["generation_for_oid"] <= 8, large[case]
    assert large["base"]["generation_for_oid"] == large["none"]["generation_for_oid"]
    for case in ("used", "older", "tampered"):
        assert large[case]["generation_for_oid"] == large["none"]["generation_for_oid"] + 1
