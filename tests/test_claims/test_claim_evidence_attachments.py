"""Governed ClaimEvidenceAttachment contract, law, closure, and MVCC index tests."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from cruxible_client.contracts.artifacts import ArtifactIdentity, ArtifactLifecycle, ArtifactPin
from cruxible_client.contracts.authoring.models import (
    SnapshotSelectionObservation,
    SnapshotSelectionSelector,
)
from cruxible_client.contracts.claim_evidence_attachments import (
    ClaimEvidenceAttachment,
    claim_evidence_digest,
    claim_evidence_id,
    claim_evidence_path,
    parse_claim_evidence,
    render_claim_evidence,
)
from cruxible_client.contracts.claim_types import (
    claim_type_digest,
    claim_type_path,
    parse_claim_type,
    render_claim_type,
)
from cruxible_client.contracts.claims import (
    ClaimBacking,
    build_claim_citation,
    claim_artifact_digest,
    claim_path,
    claim_statement_digest,
    parse_claim,
)
from cruxible_client.contracts.sources import SnapshotSourceSpec
from cruxible_client.contracts.write import WriteRequest
from cruxible_core.claims.claim_type_migrations import (
    ClaimTypeDependentDisposition,
    build_dependent_closure_candidate,
    dependent_closure_inventory,
)
from cruxible_core.ledger.checkpoints import checkpoint_path
from cruxible_core.proposals.proposals import ProposalAdmissionRequest
from cruxible_core.runtime.instance import PlaybillInstance
from cruxible_core.service.authoring.documents import service_activate_playbill_proposal
from cruxible_core.service.authoring.write_verbs import service_playbill_write
from tests.core_support._write_support import KIND, OWNER, caller, seed_write_surface

WI1 = f"{KIND}/wi-1"


def _stage_snapshot(
    instance: PlaybillInstance, *, source_id: str, payload: bytes
) -> tuple[dict[str, Any], dict[str, Any]]:
    digest = "sha256:" + hashlib.sha256(payload).hexdigest()
    instance.body_store().store(payload)
    src = {
        "source_id": source_id,
        "spec": SnapshotSourceSpec(body_digest=digest, byte_length=len(payload)).model_dump(
            mode="json"
        ),
    }
    obs = SnapshotSelectionObservation(
        source_id=source_id,
        source_content_digest=digest,
        source_byte_length=len(payload),
        selector=SnapshotSelectionSelector(mode="whole"),
        selected_bytes_digest=digest,
    )
    ev = {
        "kind": "snapshot",
        "source_id": source_id,
        "whole": True,
        "observation": obs.model_dump(mode="json"),
    }
    return src, ev


def test_claim_evidence_attachment_lifecycle_mvcc_parity_and_replay(tmp_path: Path) -> None:
    instance, _ = seed_write_surface(tmp_path)
    src1, ev1 = _stage_snapshot(instance, source_id="snap.ev1", payload=b"snapshot one\n")
    src2, ev2 = _stage_snapshot(instance, source_id="snap.ev2", payload=b"snapshot two\n")

    # Seed a Claim citing snap.ev1 and register snap.ev2 on another Subject so its
    # CaptureContract and Capture exist in CAS with valid daemon production proof.
    first = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Seed base Claim and second snapshot.",
                "sources": [src1, src2],
                "changes": [
                    {
                        "op": "set",
                        "subject": WI1,
                        "field": "status",
                        "value": "ready",
                        "evidence": ev1,
                    },
                    {
                        "op": "set",
                        "subject": f"{KIND}/wi-2",
                        "field": "status",
                        "value": "done",
                        "evidence": ev2,
                    },
                ],
                "full_ids": True,
            }
        ),
        caller=caller(),
    )
    assert first.status == "accepted", first
    claim_id = first.changes[0].claim
    other_claim_id = first.changes[1].claim
    assert claim_id is not None and other_claim_id is not None

    head = instance.accepted_coordinate()
    base_claim_raw = instance.blob_at(head.git_oid, claim_path(claim_id))
    other_claim_raw = instance.blob_at(head.git_oid, claim_path(other_claim_id))
    assert base_claim_raw is not None and other_claim_raw is not None
    base_claim = parse_claim(base_claim_raw, path=claim_path(claim_id))
    other_claim = parse_claim(other_claim_raw, path=claim_path(other_claim_id))
    cap2_digest = other_claim.backing.capture_digests[0]
    cc2_pins = tuple(
        pin
        for pin in other_claim.pins
        if pin.role in {"capture-contract", "provider", "procedure", "line"}
    )

    base_artifact_digest = claim_artifact_digest(base_claim).tagged
    base_statement_digest = claim_statement_digest(base_claim.statement).tagged
    cit2 = build_claim_citation(
        base_claim.identity,
        capture_digest=cap2_digest,
        role="evidence",
        origin="independent",
    )
    ev_id = claim_evidence_id(
        base_claim.identity,
        claim_artifact_digest=base_artifact_digest,
        claim_statement_digest=base_statement_digest,
        citations=(cit2,),
    )
    attachment = ClaimEvidenceAttachment(
        identity=ArtifactIdentity(kind="ClaimEvidence", name=ev_id),
        claim=base_claim.identity,
        claim_artifact_digest=base_artifact_digest,
        claim_statement_digest=base_statement_digest,
        backing=ClaimBacking(
            referent_context=base_claim.backing.referent_context,
            capture_digests=(cap2_digest,),
            citations=(cit2,),
        ),
        pins=cc2_pins,
    )
    att_path = claim_evidence_path(ev_id)
    rendered = render_claim_evidence(attachment)
    assert parse_claim_evidence(rendered, path=att_path) == attachment

    # Forbidden closure pin role (claim) is refused by the contract model.
    with pytest.raises(ValidationError, match="provenance pin role"):
        ClaimEvidenceAttachment(
            identity=ArtifactIdentity(kind="ClaimEvidence", name=ev_id),
            claim=base_claim.identity,
            claim_artifact_digest=base_artifact_digest,
            claim_statement_digest=base_statement_digest,
            backing=attachment.backing,
            pins=tuple(
                sorted(
                    (
                        *cc2_pins,
                        ArtifactPin(
                            role="claim",
                            target=base_claim.identity,
                            artifact_digest=base_artifact_digest,
                        ),
                    ),
                    key=lambda p: (p.role, p.target.qualified, p.artifact_digest),
                )
            ),
        )

    # 1. Submit & activate live ClaimEvidenceAttachment without rewriting claims/<id>.json.
    tree = dict(instance.tree_at(head.git_oid))
    tree[att_path] = rendered
    submitted = instance.proposal_service().submit(
        actor=OWNER,
        request=ProposalAdmissionRequest(
            target_ref="refs/proposals/owner/attach-ev2",
            proposed_base_oid=head.git_oid,
        ),
        candidate_tree=tree,
        timestamp="2026-12-03T12:05:00.000000Z",
    )
    assert submitted.candidate is not None, submitted.evaluation
    assert submitted.candidate.candidate.scope == (att_path,)
    # No closure proof edge targets the Claim artifact!
    att_member = submitted.candidate.members[0]
    assert all(ref.target_path != claim_path(claim_id) for ref in att_member.dependency_proof_refs)
    service_activate_playbill_proposal(
        instance, proposal_id=submitted.admission.proposal_id, activated_by=OWNER.actor_id
    )

    head_attached = instance.accepted_coordinate()
    # Both inline cit1 and attached cit2 appear in SQLite citation_uses and live_file_citations.
    with instance.bind_accepted_projection(head_attached) as proj:
        uses = proj.typed.connection.execute(
            "SELECT use_key, capture_digest FROM citation_uses "
            "WHERE owner_kind='Claim' AND owner_key=? ORDER BY use_key",
            (base_claim.identity.qualified,),
        ).fetchall()
        assert len(uses) == 2
        assert {str(r[1]) for r in uses} == {base_claim.backing.capture_digests[0], cap2_digest}
        ce_rows = proj.typed.connection.execute(
            "SELECT identity, lifecycle FROM claim_evidence WHERE claim_identity=?",
            (base_claim.identity.qualified,),
        ).fetchall()
        assert [(str(r[0]), str(r[1])) for r in ce_rows] == [
            (attachment.identity.qualified, "live")
        ]
        incremental_digest = proj.manifest.logical_digest

    # Cold projection rebuild matches incremental MVCC logical_digest bit-for-bit!
    proj_dir = instance.root / "projections"
    for p in list(proj_dir.iterdir()):
        if p.is_file():
            p.unlink()
    reopened_attached = PlaybillInstance.open(instance.root, trust_root=instance.trust_root)
    with reopened_attached.bind_accepted_projection(head_attached) as cold_proj:
        assert cold_proj.manifest.logical_digest == incremental_digest

    # 2. Under accumulate (the ClaimType default), value change A -> B keeps
    #    both prior inline evidence and the live attachment.
    src3, ev3 = _stage_snapshot(instance, source_id="snap.ev3", payload=b"snapshot three\n")
    changed_b = service_playbill_write(
        reopened_attached,
        request=WriteRequest.model_validate(
            {
                "because": "Change value A -> B under accumulate.",
                "sources": [src3],
                "changes": [
                    {
                        "op": "set",
                        "subject": WI1,
                        "field": "status",
                        "value": "done",
                        "evidence": ev3,
                    }
                ],
                "full_ids": True,
            }
        ),
        caller=caller(),
    )
    assert changed_b.status == "accepted", changed_b
    head_b = reopened_attached.accepted_coordinate()
    with reopened_attached.bind_accepted_projection(head_b) as proj_b:
        uses_b = proj_b.typed.connection.execute(
            "SELECT capture_digest FROM citation_uses WHERE owner_kind='Claim' AND owner_key=?",
            (base_claim.identity.qualified,),
        ).fetchall()
        assert len(uses_b) == 3
        assert cap2_digest in {str(r[0]) for r in uses_b}

    # 3. Switching the ClaimType to revision_evidence="replace" reconciles
    #    active attachments immediately (D0 attachment != current Claim D1),
    #    preserving exact MVCC vs cold parity, and B -> A never resurrects D0!
    ct_path = claim_type_path(base_claim.statement.predicate)
    base_ct_tree = dict(reopened_attached.tree_at(head_b.git_oid))
    old_ct = parse_claim_type(base_ct_tree[ct_path], path=ct_path)
    new_ct = old_ct.model_copy(
        update={
            "revision_evidence": "replace",
            "lifecycle": ArtifactLifecycle(
                state="live",
                predecessor_digest=claim_type_digest(old_ct).tagged,
            ),
        }
    )
    changed_ct = {ct_path: render_claim_type(new_ct)}
    inventory = dependent_closure_inventory(
        base_ct_tree, roots=(new_ct.identity,), fixed_paths=frozenset(changed_ct)
    )
    settled_ct, _ = build_dependent_closure_candidate(
        tree=base_ct_tree,
        changed=changed_ct,
        inventory=inventory,
        dispositions=tuple(
            ClaimTypeDependentDisposition(identity=item.identity, disposition="successor")
            for item in inventory
        ),
    )
    ct_tree = {**base_ct_tree, **settled_ct, **changed_ct}
    sub_ct = reopened_attached.proposal_service().submit(
        actor=OWNER,
        request=ProposalAdmissionRequest(
            target_ref="refs/proposals/owner/switch-status-replace",
            proposed_base_oid=head_b.git_oid,
        ),
        candidate_tree=ct_tree,
        timestamp="2026-12-03T12:08:00.000000Z",
    )
    assert sub_ct.candidate is not None, sub_ct.evaluation
    service_activate_playbill_proposal(
        reopened_attached,
        proposal_id=sub_ct.admission.proposal_id,
        activated_by=OWNER.actor_id,
    )
    head_replace = reopened_attached.accepted_coordinate()
    with reopened_attached.bind_accepted_projection(head_replace) as proj_rep:
        uses_rep = proj_rep.typed.connection.execute(
            "SELECT capture_digest FROM citation_uses WHERE owner_kind='Claim' AND owner_key=?",
            (base_claim.identity.qualified,),
        ).fetchall()
        assert cap2_digest not in {str(r[0]) for r in uses_rep}
        rep_digest = proj_rep.manifest.logical_digest
    for p in list(proj_dir.iterdir()):
        if p.is_file():
            p.unlink()
    reopened_rep = PlaybillInstance.open(
        reopened_attached.root, trust_root=reopened_attached.trust_root
    )
    with reopened_rep.bind_accepted_projection(head_replace) as cold_rep:
        assert cold_rep.manifest.logical_digest == rep_digest

    src4, ev4 = _stage_snapshot(instance, source_id="snap.ev4", payload=b"snapshot four\n")
    changed_back_a = service_playbill_write(
        reopened_rep,
        request=WriteRequest.model_validate(
            {
                "because": "Change value B -> A under replace.",
                "sources": [src4],
                "changes": [
                    {
                        "op": "set",
                        "subject": WI1,
                        "field": "status",
                        "value": "ready",
                        "evidence": ev4,
                    }
                ],
                "full_ids": True,
            }
        ),
        caller=caller(),
    )
    assert changed_back_a.status == "accepted", changed_back_a
    head_back = reopened_rep.accepted_coordinate()
    with reopened_rep.bind_accepted_projection(head_back) as proj_back:
        uses_back = proj_back.typed.connection.execute(
            "SELECT capture_digest FROM citation_uses WHERE owner_kind='Claim' AND owner_key=?",
            (base_claim.identity.qualified,),
        ).fetchall()
        assert len(uses_back) == 1
        assert str(uses_back[0][0]) != cap2_digest

    # 4. Retire the attachment cleanly and verify full genesis-to-HEAD replay without checkpoint!
    retired = attachment.model_copy(
        update={
            "lifecycle": ArtifactLifecycle(
                state="retired",
                predecessor_digest=claim_evidence_digest(attachment).tagged,
            )
        }
    )
    tree_ret = dict(reopened_rep.tree_at(head_back.git_oid))
    tree_ret[att_path] = render_claim_evidence(retired)
    sub_ret = reopened_rep.proposal_service().submit(
        actor=OWNER,
        request=ProposalAdmissionRequest(
            target_ref="refs/proposals/owner/retire-ev2",
            proposed_base_oid=head_back.git_oid,
        ),
        candidate_tree=tree_ret,
        timestamp="2026-12-03T12:10:00.000000Z",
    )
    assert sub_ret.candidate is not None, sub_ret.evaluation
    service_activate_playbill_proposal(
        reopened_rep, proposal_id=sub_ret.admission.proposal_id, activated_by=OWNER.actor_id
    )

    checkpoint_path(reopened_rep._checkpoint_directory(reopened_rep.root)).unlink(missing_ok=True)
    replayed = PlaybillInstance.open(reopened_rep.root, trust_root=reopened_rep.trust_root)
    assert replayed.accepted_coordinate() == reopened_rep.accepted_coordinate()
    with replayed.bind_accepted_projection(replayed.accepted_coordinate()) as proj_final:
        ce_final = proj_final.typed.connection.execute(
            "SELECT lifecycle FROM claim_evidence WHERE identity=?",
            (attachment.identity.qualified,),
        ).fetchone()
        assert ce_final is not None and str(ce_final[0]) == "retired"
