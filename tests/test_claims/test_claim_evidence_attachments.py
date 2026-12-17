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
    render_claim,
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
    instance: PlaybillInstance, *, source_id: str, payload: bytes, replace: bool = False
) -> tuple[dict[str, Any], dict[str, Any]]:
    digest = "sha256:" + hashlib.sha256(payload).hexdigest()
    instance.body_store().store(payload)
    src: dict[str, Any] = {
        "source_id": source_id,
        "spec": SnapshotSourceSpec(body_digest=digest, byte_length=len(payload)).model_dump(
            mode="json"
        ),
    }
    if replace:
        src["replace"] = True
    obs = SnapshotSelectionObservation(
        source_id=source_id,
        source_content_digest=digest,
        source_byte_length=len(payload),
        selector=SnapshotSelectionSelector(mode="whole"),
        selected_bytes_digest=digest,
    )
    ev: dict[str, Any] = {
        "kind": "snapshot",
        "source_id": source_id,
        "whole": True,
        "observation": obs.model_dump(mode="json"),
    }
    if replace:
        ev["replace"] = True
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
    # Switching accumulate -> replace carries the existing statement ("done"), so
    # both inline and live attached evidence survive until an actual value change.
    with reopened_attached.bind_accepted_projection(head_replace) as proj_rep:
        uses_rep = proj_rep.typed.connection.execute(
            "SELECT capture_digest FROM citation_uses WHERE owner_kind='Claim' AND owner_key=?",
            (base_claim.identity.qualified,),
        ).fetchall()
        assert cap2_digest in {str(r[0]) for r in uses_rep}
        rep_digest = proj_rep.manifest.logical_digest
    for p in list(proj_dir.iterdir()):
        if p.is_file():
            p.unlink()
    reopened_rep = PlaybillInstance.open(
        reopened_attached.root, trust_root=reopened_attached.trust_root
    )
    with reopened_rep.bind_accepted_projection(head_replace) as cold_rep:
        assert cold_rep.manifest.logical_digest == rep_digest

    # 3b. Changing value B -> A under replace explicitly retires ev2 in the same
    #     ChangeSet so switching back to accumulate can never resurrect it.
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
        ce_back = proj_back.typed.connection.execute(
            "SELECT lifecycle FROM claim_evidence WHERE identity=?",
            (attachment.identity.qualified,),
        ).fetchone()
        assert ce_back is not None and str(ce_back[0]) == "retired"

    # 4. Switching replace -> accumulate must NOT resurrect the retired attachment,
    #    and full genesis-to-HEAD replay without checkpoint must reproduce cleanly.
    base_acc_tree = dict(reopened_rep.tree_at(head_back.git_oid))
    cur_ct = parse_claim_type(base_acc_tree[ct_path], path=ct_path)
    acc_ct = cur_ct.model_copy(
        update={
            "revision_evidence": "accumulate",
            "lifecycle": ArtifactLifecycle(
                state="live",
                predecessor_digest=claim_type_digest(cur_ct).tagged,
            ),
        }
    )
    changed_acc = {ct_path: render_claim_type(acc_ct)}
    inv_acc = dependent_closure_inventory(
        base_acc_tree, roots=(acc_ct.identity,), fixed_paths=frozenset(changed_acc)
    )
    settled_acc, _ = build_dependent_closure_candidate(
        tree=base_acc_tree,
        changed=changed_acc,
        inventory=inv_acc,
        dispositions=tuple(
            ClaimTypeDependentDisposition(identity=item.identity, disposition="successor")
            for item in inv_acc
        ),
    )
    acc_tree = {**base_acc_tree, **settled_acc, **changed_acc}
    sub_acc = reopened_rep.proposal_service().submit(
        actor=OWNER,
        request=ProposalAdmissionRequest(
            target_ref="refs/proposals/owner/switch-status-back-accumulate",
            proposed_base_oid=head_back.git_oid,
        ),
        candidate_tree=acc_tree,
        timestamp="2026-12-03T12:10:00.000000Z",
    )
    assert sub_acc.candidate is not None, sub_acc.evaluation
    service_activate_playbill_proposal(
        reopened_rep,
        proposal_id=sub_acc.admission.proposal_id,
        activated_by=OWNER.actor_id,
    )
    head_acc = reopened_rep.accepted_coordinate()
    with reopened_rep.bind_accepted_projection(head_acc) as proj_acc:
        uses_acc = proj_acc.typed.connection.execute(
            "SELECT capture_digest FROM citation_uses WHERE owner_kind='Claim' AND owner_key=?",
            (base_claim.identity.qualified,),
        ).fetchall()
        assert cap2_digest not in {str(r[0]) for r in uses_acc}

    checkpoint_path(reopened_rep._checkpoint_directory(reopened_rep.root)).unlink(missing_ok=True)
    replayed = PlaybillInstance.open(reopened_rep.root, trust_root=reopened_rep.trust_root)
    assert replayed.accepted_coordinate() == reopened_rep.accepted_coordinate()
    with replayed.bind_accepted_projection(replayed.accepted_coordinate()) as proj_final:
        ce_final = proj_final.typed.connection.execute(
            "SELECT lifecycle FROM claim_evidence WHERE identity=?",
            (attachment.identity.qualified,),
        ).fetchone()
        assert ce_final is not None and str(ce_final[0]) == "retired"


def test_attachment_rebind_provenance_partial_multi_citation_and_verdicts(tmp_path: Path) -> None:
    """Cover W3D R1 #1, #2, #3 (carry), and #8 end-to-end."""

    instance, _ = seed_write_surface(tmp_path)
    src1, ev1 = _stage_snapshot(instance, source_id="snap.c1", payload=b"c1 v1\n")
    src2, ev2 = _stage_snapshot(instance, source_id="snap.c2", payload=b"c2 v1\n")
    src3, ev3 = _stage_snapshot(instance, source_id="snap.c3", payload=b"c3 v1\n")
    src4, ev4 = _stage_snapshot(instance, source_id="snap.c2", payload=b"c2 v2\n", replace=True)

    # Seed Claim on WI1 with ev1 inline; also stage ev2 & ev3 on a multi-citation attachment.
    first = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Seed Claim with c1.",
                "sources": [src1],
                "changes": [
                    {
                        "op": "set",
                        "subject": WI1,
                        "field": "status",
                        "value": "ready",
                        "evidence": ev1,
                    }
                ],
                "full_ids": True,
            }
        ),
        caller=caller(),
    )
    assert first.status == "accepted", first
    claim_id = first.changes[0].claim
    assert claim_id is not None
    expected_verdict = first.changes[0].verdict
    assert expected_verdict is not None

    # Same-statement multi-citation write attaches BOTH c2 and c3 in one ClaimEvidenceAttachment!
    attached_multi = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Attach two citations together on one attachment.",
                "sources": [src2, src3],
                "changes": [
                    {
                        "op": "set",
                        "subject": WI1,
                        "field": "status",
                        "value": "ready",
                        "evidence": [ev2, ev3],
                    }
                ],
                "full_ids": True,
            }
        ),
        caller=caller(),
    )
    assert attached_multi.status == "accepted", attached_multi
    assert attached_multi.changes[0].verdict == expected_verdict

    from cruxible_core.service.evidence.attachments import active_claim_evidence_attachments

    head = instance.accepted_coordinate()
    claim_obj = parse_claim(
        instance.blob_at(head.git_oid, claim_path(claim_id)) or b"", path=claim_path(claim_id)
    )
    active_atts = active_claim_evidence_attachments(instance, head, claim_obj.identity.qualified)
    assert len(active_atts) == 1
    att_path, att_obj = active_atts[0]
    assert len(att_obj.backing.citations) == 2

    # Identify which citation is snap.c2 vs snap.c3.
    from cruxible_client.contracts.captures import parse_capture_envelope
    from cruxible_client.contracts.cas_contracts import BodyAccessContext
    from cruxible_client.contracts.source_references import ExternalSourceReference

    access = BodyAccessContext(principal_id="test", can_read_body=True)
    cit_c2 = None
    cit_c3 = None
    for cit in att_obj.backing.citations:
        env = parse_capture_envelope(instance.body_store().read(cit.capture_digest, access=access))
        assert isinstance(env.source, ExternalSourceReference)
        if env.source.source_identity == "snap.c2":
            cit_c2 = cit
        elif env.source.source_identity == "snap.c3":
            cit_c3 = cit
    assert cit_c2 is not None and cit_c3 is not None

    # 1a (#1): R2 inline fold that drops c3 while revising claims/<id>.json MUST refuse!
    r2_bypass_claim = claim_obj.model_copy(
        update={
            "backing": claim_obj.backing.model_copy(
                update={
                    "capture_digests": tuple(
                        sorted({*claim_obj.backing.capture_digests, cit_c2.capture_digest})
                    ),
                    "citations": tuple(
                        sorted(
                            (*claim_obj.backing.citations, cit_c2),
                            key=lambda c: c.citation_id.encode("ascii"),
                        )
                    ),
                }
            ),
            "pins": tuple(
                sorted(
                    {
                        (p.role, p.target.qualified, p.artifact_digest): p
                        for p in (*claim_obj.pins, *att_obj.pins)
                    }.values(),
                    key=lambda p: (p.role, p.target.qualified, p.artifact_digest),
                )
            ),
            "lifecycle": ArtifactLifecycle(
                state="live",
                predecessor_digest=claim_artifact_digest(claim_obj).tagged,
            ),
        }
    )
    retired_att = att_obj.model_copy(
        update={
            "lifecycle": ArtifactLifecycle(
                state="retired",
                predecessor_digest=claim_evidence_digest(att_obj).tagged,
            )
        }
    )
    bypass_tree = dict(instance.tree_at(head.git_oid))
    bypass_tree[claim_path(claim_id)] = render_claim(r2_bypass_claim)
    bypass_tree[att_path] = render_claim_evidence(retired_att)
    bypass_sub = instance.proposal_service().submit(
        actor=OWNER,
        request=ProposalAdmissionRequest(
            target_ref="refs/proposals/owner/r2-bypass-drop-c3",
            proposed_base_oid=head.git_oid,
        ),
        candidate_tree=bypass_tree,
        timestamp="2026-12-03T12:12:00.000000Z",
    )
    assert bypass_sub.candidate is None
    assert any(
        d.code == "cruxible.claim.rebind_unmatched" for d in bypass_sub.evaluation.diagnostics
    )

    # 2 (#2): Valid partial multi-citation R1 rebind replacing c2 -> c2_v2 while retaining c3!
    partial_rebind = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Rebind c2 -> c2 v2 while preserving c3 on the same attachment.",
                "sources": [src4],
                "changes": [
                    {
                        "op": "rebind",
                        "target": claim_id,
                        "citation": cit_c2.citation_id.partition(":")[2][:12],
                        "evidence": ev4,
                    }
                ],
                "full_ids": True,
            }
        ),
        caller=caller(),
    )
    assert partial_rebind.status == "accepted", partial_rebind.model_dump(mode="json")
    assert partial_rebind.changes[0].verdict == expected_verdict
    head_after_partial = instance.accepted_coordinate()
    # Claim artifact itself was NOT rewritten (R1 attachment-only rebind).
    assert instance.blob_at(head_after_partial.git_oid, claim_path(claim_id)) == instance.blob_at(
        head.git_oid, claim_path(claim_id)
    )
    atts_after_partial = active_claim_evidence_attachments(
        instance, head_after_partial, claim_obj.identity.qualified
    )
    assert len(atts_after_partial) == 1
    new_att_path, new_att_obj = atts_after_partial[0]
    new_att_cits = {c.citation_id for c in new_att_obj.backing.citations}
    assert cit_c3.citation_id in new_att_cits
    assert cit_c2.citation_id not in new_att_cits
    assert len(new_att_cits) == 2

    # 3 (#8): Retirement-only R1 rebind (held-citation drop) AND copy-only R1 rebind both
    #         return the Claim's exact verdict (never an empty verdict map).
    src5, ev5 = _stage_snapshot(instance, source_id="snap.c3", payload=b"c3 v2\n", replace=True)
    add_c3_v2 = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Add second snap.c3 capture as a live attachment.",
                "sources": [src5],
                "changes": [
                    {
                        "op": "set",
                        "subject": WI1,
                        "field": "status",
                        "value": "ready",
                        "evidence": ev5,
                    }
                ],
                "full_ids": True,
            }
        ),
        caller=caller(),
    )
    assert add_c3_v2.status == "accepted", add_c3_v2
    head_c3_v2 = instance.accepted_coordinate()
    c3_v2_att = next(
        att
        for _p, att in active_claim_evidence_attachments(
            instance, head_c3_v2, claim_obj.identity.qualified
        )
        if len(att.backing.citations) == 1
    )
    cit_c3_v2 = c3_v2_att.backing.citations[0]
    # Now drop c3_v2 (retirement-only R1 rebind onto already-held c3 in new_att_obj!).
    retire_only_rebind = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Drop c3 v2 onto already-held c3 v1 (retirement-only R1).",
                "changes": [
                    {
                        "op": "rebind",
                        "target": claim_id,
                        "citation": cit_c3_v2.citation_id.partition(":")[2][:12],
                        "evidence": {"kind": "capture", "capture": cit_c3.capture_digest},
                    }
                ],
                "full_ids": True,
            }
        ),
        caller=caller(),
    )
    assert retire_only_rebind.status == "accepted", retire_only_rebind
    assert retire_only_rebind.changes[0].verdict == expected_verdict

    # Also verify insufficient-support R1 attachment (attachment_supports=False) resolves verdict.
    src6, ev6 = _stage_snapshot(instance, source_id="snap.insuff", payload=b"insuff text v1\n")
    src7, ev7 = _stage_snapshot(
        instance, source_id="snap.insuff", payload=b"insuff text v2\n", replace=True
    )
    add_insuff = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Attach insufficient-support citation.",
                "sources": [src6],
                "changes": [
                    {
                        "op": "set",
                        "subject": WI1,
                        "field": "status",
                        "value": "ready",
                        "evidence": ev6,
                    }
                ],
                "full_ids": True,
            }
        ),
        caller=caller(),
    )
    assert add_insuff.status == "accepted", add_insuff.model_dump(mode="json")
    assert add_insuff.changes[0].verdict == expected_verdict
    head_insuff = instance.accepted_coordinate()
    insuff_att = next(
        att
        for _p, att in active_claim_evidence_attachments(
            instance, head_insuff, claim_obj.identity.qualified
        )
        if len(att.backing.citations) == 1
    )
    cit_insuff = insuff_att.backing.citations[0]
    rebind_insuff = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Rebind insufficient-support attachment (attachment_supports=False).",
                "sources": [src7],
                "changes": [
                    {
                        "op": "rebind",
                        "target": claim_id,
                        "citation": cit_insuff.citation_id.partition(":")[2][:12],
                        "evidence": ev7,
                    }
                ],
                "full_ids": True,
            }
        ),
        caller=caller(),
    )
    assert rebind_insuff.status == "accepted", rebind_insuff.model_dump(mode="json")
    assert rebind_insuff.changes[0].verdict == expected_verdict

    # 4 (#1b): Older accumulate attachment retirement after value change MUST refuse without match.
    src8, ev8 = _stage_snapshot(instance, source_id="snap.valchange", payload=b"done now\n")
    val_change = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Advance Claim under accumulate so attachment anchor differs from HEAD.",
                "sources": [src8],
                "changes": [
                    {
                        "op": "set",
                        "subject": WI1,
                        "field": "status",
                        "value": "done",
                        "evidence": ev8,
                    }
                ],
                "full_ids": True,
            }
        ),
        caller=caller(),
    )
    assert val_change.status == "accepted", val_change
    head_done = instance.accepted_coordinate()
    retire_old_att = new_att_obj.model_copy(
        update={
            "lifecycle": ArtifactLifecycle(
                state="retired",
                predecessor_digest=claim_evidence_digest(new_att_obj).tagged,
            )
        }
    )
    old_retire_tree = dict(instance.tree_at(head_done.git_oid))
    old_retire_tree[new_att_path] = render_claim_evidence(retire_old_att)
    old_retire_sub = instance.proposal_service().submit(
        actor=OWNER,
        request=ProposalAdmissionRequest(
            target_ref="refs/proposals/owner/unbacked-old-accumulate-retire",
            proposed_base_oid=head_done.git_oid,
        ),
        candidate_tree=old_retire_tree,
        timestamp="2026-12-03T12:18:00.000000Z",
    )
    assert old_retire_sub.candidate is None
    assert any(
        d.code == "cruxible.claim.rebind_unmatched" for d in old_retire_sub.evaluation.diagnostics
    )


def test_replace_carry_preserves_attachments_and_unretired_replace_refuses(tmp_path: Path) -> None:
    """Cover W3D R1 #3: description-only carry keeps attachments; replacing must retire them."""

    instance, _ = seed_write_surface(tmp_path)
    ct_path = claim_type_path(f"{KIND}.status")
    head0 = instance.accepted_coordinate()
    tree0 = dict(instance.tree_at(head0.git_oid))
    ct0 = parse_claim_type(tree0[ct_path], path=ct_path)
    ct_replace = ct0.model_copy(
        update={
            "revision_evidence": "replace",
            "lifecycle": ArtifactLifecycle(
                state="live",
                predecessor_digest=claim_type_digest(ct0).tagged,
            ),
        }
    )
    tree0[ct_path] = render_claim_type(ct_replace)
    sub0 = instance.proposal_service().submit(
        actor=OWNER,
        request=ProposalAdmissionRequest(
            target_ref="refs/proposals/owner/status-replace",
            proposed_base_oid=head0.git_oid,
        ),
        candidate_tree=tree0,
        timestamp="2026-12-03T12:01:00.000000Z",
    )
    assert sub0.candidate is not None, sub0.evaluation
    service_activate_playbill_proposal(
        instance, proposal_id=sub0.admission.proposal_id, activated_by=OWNER.actor_id
    )

    src1, ev1 = _stage_snapshot(instance, source_id="snap.r1", payload=b"replace 1\n")
    src2, ev2 = _stage_snapshot(instance, source_id="snap.r2", payload=b"replace 2\n")
    w1 = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Seed Claim under replace.",
                "sources": [src1],
                "changes": [
                    {
                        "op": "set",
                        "subject": WI1,
                        "field": "status",
                        "value": "ready",
                        "evidence": ev1,
                    }
                ],
                "full_ids": True,
            }
        ),
        caller=caller(),
    )
    assert w1.status == "accepted", w1
    claim_id = w1.changes[0].claim
    assert claim_id is not None
    w2 = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Attach second evidence under replace.",
                "sources": [src2],
                "changes": [
                    {
                        "op": "set",
                        "subject": WI1,
                        "field": "status",
                        "value": "ready",
                        "evidence": ev2,
                    }
                ],
                "full_ids": True,
            }
        ),
        caller=caller(),
    )
    assert w2.status == "accepted", w2

    # Description-only ClaimType succession carries the Claim (new claim_artifact_digest)
    # and MUST keep the attached evidence visible and active!
    head_att = instance.accepted_coordinate()
    base_tree = dict(instance.tree_at(head_att.git_oid))
    ct_cur = parse_claim_type(base_tree[ct_path], path=ct_path)
    ct_desc = ct_cur.model_copy(
        update={
            "description": "Updated description only.",
            "lifecycle": ArtifactLifecycle(
                state="live",
                predecessor_digest=claim_type_digest(ct_cur).tagged,
            ),
        }
    )
    changed_desc = {ct_path: render_claim_type(ct_desc)}
    inv_desc = dependent_closure_inventory(
        base_tree, roots=(ct_desc.identity,), fixed_paths=frozenset(changed_desc)
    )
    settled_desc, _ = build_dependent_closure_candidate(
        tree=base_tree,
        changed=changed_desc,
        inventory=inv_desc,
        dispositions=tuple(
            ClaimTypeDependentDisposition(identity=item.identity, disposition="successor")
            for item in inv_desc
        ),
    )
    sub_desc = instance.proposal_service().submit(
        actor=OWNER,
        request=ProposalAdmissionRequest(
            target_ref="refs/proposals/owner/status-desc-carry",
            proposed_base_oid=head_att.git_oid,
        ),
        candidate_tree={**base_tree, **settled_desc, **changed_desc},
        timestamp="2026-12-03T12:04:00.000000Z",
    )
    assert sub_desc.candidate is not None, sub_desc.evaluation
    service_activate_playbill_proposal(
        instance, proposal_id=sub_desc.admission.proposal_id, activated_by=OWNER.actor_id
    )
    head_carried = instance.accepted_coordinate()
    claim_carried = parse_claim(
        instance.blob_at(head_carried.git_oid, claim_path(claim_id)) or b"",
        path=claim_path(claim_id),
    )
    from cruxible_core.service.evidence.attachments import active_claim_evidence_attachments

    atts_carried = active_claim_evidence_attachments(
        instance, head_carried, claim_carried.identity.qualified
    )
    assert len(atts_carried) == 1
    with instance.bind_accepted_projection(head_carried) as proj_carried:
        uses_carried = proj_carried.typed.connection.execute(
            "SELECT capture_digest FROM citation_uses WHERE owner_kind='Claim' AND owner_key=?",
            (claim_carried.identity.qualified,),
        ).fetchall()
        assert len(uses_carried) == 2

    # Hand-authored value change under replace that leaves the live attachment unretired
    # MUST be refused by evaluate_claim_law!
    next_observed_at = claim_carried.backing.referent_context.observed_at.replace(
        microsecond=123456
    )
    replacing_claim = claim_carried.model_copy(
        update={
            "statement": claim_carried.statement.model_copy(
                update={
                    "object": claim_carried.statement.object.model_copy(update={"value": "done"})
                }
            ),
            "backing": claim_carried.backing.model_copy(
                update={
                    "referent_context": claim_carried.backing.referent_context.model_copy(
                        update={"observed_at": next_observed_at}
                    )
                }
            ),
            "lifecycle": ArtifactLifecycle(
                state="live",
                predecessor_digest=claim_artifact_digest(claim_carried).tagged,
            ),
        }
    )
    unretired_tree = dict(instance.tree_at(head_carried.git_oid))
    unretired_tree[claim_path(claim_id)] = render_claim(replacing_claim)
    unretired_sub = instance.proposal_service().submit(
        actor=OWNER,
        request=ProposalAdmissionRequest(
            target_ref="refs/proposals/owner/unretired-replace-refuse",
            proposed_base_oid=head_carried.git_oid,
        ),
        candidate_tree=unretired_tree,
        timestamp="2026-12-03T12:06:00.000000Z",
    )
    assert unretired_sub.candidate is None
    assert any(
        d.code == "cruxible.claim.unretired_evidence_attachments"
        for d in unretired_sub.evaluation.diagnostics
    )


def test_query_and_repin_verdicts_include_attached_captures_and_reobservations(
    tmp_path: Path,
) -> None:
    """Cover W3D R1 #4: query and repin agree with direct verdicts on attached captures."""

    from datetime import UTC, datetime, timedelta

    from cruxible_client.contracts.claim_types import ClaimEvidenceFreshness, ClaimFreshnessDuration
    from cruxible_client.contracts.claim_verdicts import evaluate_claim_verdict
    from cruxible_core.evidence.claim_reobservations import ClaimReobservationStore
    from cruxible_core.indexes.projection import AcceptedCoordinate
    from cruxible_core.service.authoring.repin import _RepinPlanner
    from cruxible_core.service.discovery.query import _AcceptedQueryFactsRead
    from cruxible_core.service.evidence.attachments import active_claim_evidence_attachments
    from cruxible_core.service.evidence.evidence import (
        accepted_claim_providers,
        service_evaluate_playbill_claim_verdict,
    )
    from tests.core_support._write_support import report_evidence

    instance, _ = seed_write_surface(tmp_path)
    # Give measured a 1-hour freshness window so we can test reobservations on an attached Capture.
    ct_path = claim_type_path(f"{KIND}.measured")
    head0 = instance.accepted_coordinate()
    tree0 = dict(instance.tree_at(head0.git_oid))
    ct0 = parse_claim_type(tree0[ct_path], path=ct_path)
    ct_fresh = ct0.model_copy(
        update={
            "evidence_freshness": ClaimEvidenceFreshness(
                stale_after=ClaimFreshnessDuration(microseconds=3_600_000_000)
            ),
            "lifecycle": ArtifactLifecycle(
                state="live",
                predecessor_digest=claim_type_digest(ct0).tagged,
            ),
        }
    )
    tree0[ct_path] = render_claim_type(ct_fresh)
    sub_ct = instance.proposal_service().submit(
        actor=OWNER,
        request=ProposalAdmissionRequest(
            target_ref="refs/proposals/owner/measured-freshness",
            proposed_base_oid=head0.git_oid,
        ),
        candidate_tree=tree0,
        timestamp="2026-12-03T12:00:30.000000Z",
    )
    assert sub_ct.candidate is not None, sub_ct.evaluation
    service_activate_playbill_proposal(
        instance, proposal_id=sub_ct.admission.proposal_id, activated_by=OWNER.actor_id
    )

    # 1. Seed Claim with own words only -> inline verdict is uncovered.
    w_own = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Own words seed on measured.",
                "changes": [{"op": "set", "subject": WI1, "field": "measured", "value": 42}],
                "full_ids": True,
            }
        ),
        caller=caller(),
    )
    assert w_own.status == "accepted", w_own.model_dump(mode="json")
    claim_id = w_own.changes[0].claim
    assert claim_id is not None
    assert w_own.changes[0].verdict == "uncovered"

    # 2. Attach admitted report evidence -> Claim becomes supported via attachment.
    workspace = tmp_path / "ws"
    w_att = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Attach admitted report evidence.",
                "changes": [
                    {
                        "op": "set",
                        "subject": WI1,
                        "field": "measured",
                        "value": 42,
                        "evidence": report_evidence(workspace, "measured forty two"),
                    }
                ],
                "full_ids": True,
            }
        ),
        caller=caller(),
    )
    assert w_att.status == "accepted", w_att.model_dump(mode="json")
    assert w_att.changes[0].verdict == "supported"

    head = instance.accepted_coordinate()
    claim = parse_claim(
        instance.blob_at(head.git_oid, claim_path(claim_id)) or b"", path=claim_path(claim_id)
    )
    atts = active_claim_evidence_attachments(instance, head, claim.identity.qualified)
    assert len(atts) == 1
    att_cap_digest = atts[0][1].backing.capture_digests[0]
    now = datetime.now(UTC)

    direct = service_evaluate_playbill_claim_verdict(
        instance,
        claim_identity=claim.identity.qualified,
        evaluation_time=now,
        at=AcceptedCoordinate.from_internal(head),
    ).verdict
    assert direct.verdict == "supported"
    assert direct.currency == "current"

    # Query facts read matches direct verdict and records attachment cache invalidation keys.
    from cruxible_core.service.discovery.query import SharedQueryReadCache
    from cruxible_core.service.evidence.evidence import (
        ClaimVerdictReadContext,
        _claim_read_history_index,
    )

    qctx = ClaimVerdictReadContext(instance, head)
    qrec = qctx.record()
    qcache = SharedQueryReadCache(
        context=qctx, history=_claim_read_history_index(instance, coordinate=head)
    )
    qread = _AcceptedQueryFactsRead(
        instance, coordinate=head, predicates=(f"{KIND}.measured",), shared_cache=qcache
    )
    facts = qread.build()
    qctx.stop()
    assert claim.identity.qualified in qrec.claim_attachments
    qrow = next(r for r in facts.claims if r.accepted.claim.identity == claim.identity)
    assert any(c.capture_digest == att_cap_digest for c in qrow.captures)
    providers = accepted_claim_providers(instance, coordinate=head)
    qverdict = evaluate_claim_verdict(
        claim_statement_digest=qrow.accepted.statement_digest,
        rule=qrow.rule,
        evaluation_time=now,
        captures=qrow.captures,
        attestations=qrow.attestations,
        providers=providers,
        claim_effective_from=qrow.accepted.claim.statement.effective_from,
        claim_effective_until=qrow.accepted.claim.statement.effective_until,
        referent_current=qrow.referent_current,
        resolved_authority_basis=qrow.resolved_authority_basis,
        reobservations=qrow.reobservations_at(now),
    )
    assert qverdict.verdict == direct.verdict == "supported"
    assert qverdict.currency == direct.currency == "current"

    # Repin planner matches direct verdict and records attachment cache invalidation keys.
    from cruxible_client.contracts.repin import RepinRequest
    from cruxible_core.evidence.claim_reobservations import ObservedContent

    planner = _RepinPlanner(
        instance,
        head=head,
        read_at=head,
        evaluation_time=now,
        request=RepinRequest(because="test"),
    )
    prec = planner.read_context.record()
    repin_check = planner._evaluate_claim_evidence(claim)
    planner.read_context.stop()
    assert repin_check is not None
    assert repin_check.current_verdict.verdict == direct.verdict == "supported"
    assert repin_check.current_verdict.currency == direct.currency == "current"
    assert claim.identity.qualified in prec.claim_attachments

    # 3. Past freshness horizon, record a content reobservation on the attached Capture ->
    #    direct, query, and repin MUST all agree on current + supported!
    future = now + timedelta(hours=3)
    from cruxible_client.contracts.captures import observed_content, parse_capture_envelope
    from cruxible_client.contracts.cas_contracts import BodyAccessContext

    env = parse_capture_envelope(
        instance.body_store().read(
            att_cap_digest, access=BodyAccessContext(principal_id="test", can_read_body=True)
        )
    )
    reobs_at = future - timedelta(minutes=5)
    instance.recording_clock = lambda: reobs_at
    seq = ClaimReobservationStore(instance).observe(
        [
            ObservedContent(
                contract_digest=env.capture_contract_digest,
                observed_content_digest=observed_content(env).digest,
                capture_digest=att_cap_digest,
            )
        ],
        earliest=reobs_at,
        latest=reobs_at,
        run_id="RUN-w3d-reobs",
        node_id="observe",
        actor_id="owner",
    )
    assert seq is not None
    direct_future = service_evaluate_playbill_claim_verdict(
        instance,
        claim_identity=claim.identity.qualified,
        evaluation_time=future,
        at=AcceptedCoordinate.from_internal(head),
    ).verdict
    assert direct_future.verdict == "supported"
    assert direct_future.currency == "current"

    qread_future = _AcceptedQueryFactsRead(
        instance, coordinate=head, predicates=(f"{KIND}.measured",)
    )
    qrow_future = next(
        r for r in qread_future.build().claims if r.accepted.claim.identity == claim.identity
    )
    qverdict_future = evaluate_claim_verdict(
        claim_statement_digest=qrow_future.accepted.statement_digest,
        rule=qrow_future.rule,
        evaluation_time=future,
        captures=qrow_future.captures,
        attestations=qrow_future.attestations,
        providers=providers,
        claim_effective_from=qrow_future.accepted.claim.statement.effective_from,
        claim_effective_until=qrow_future.accepted.claim.statement.effective_until,
        referent_current=qrow_future.referent_current,
        resolved_authority_basis=qrow_future.resolved_authority_basis,
        reobservations=qrow_future.reobservations_at(future),
    )
    assert qverdict_future.verdict == "supported"
    assert qverdict_future.currency == "current"

    planner_future = _RepinPlanner(
        instance,
        head=head,
        read_at=head,
        evaluation_time=future,
        request=RepinRequest(because="test"),
    )
    repin_future = planner_future._evaluate_claim_evidence(claim)
    assert repin_future is not None
    assert repin_future.current_verdict.verdict == "supported"
    assert repin_future.current_verdict.currency == "current"


def test_backlinks_incremental_and_cold_role_parity_on_attachments(tmp_path: Path) -> None:
    """Cover W3D R1 #5: deterministic evidence > copy backlink role on cold & incremental paths."""

    from cruxible_client.contracts.write import SectionEvidence
    from tests.test_service.test_notes import SOURCE, observed

    instance, _ = seed_write_surface(tmp_path)
    sec_obs = SectionEvidence(
        file=SOURCE,
        section=("Reason",),
        observation=observed(b"# Reason\nmeasured section body\n"),
    )

    # Create Claim with inline section evidence (role='evidence').
    w1 = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Seed section evidence Claim.",
                "changes": [
                    {
                        "op": "set",
                        "subject": WI1,
                        "field": "status",
                        "value": "ready",
                        "evidence": sec_obs.model_dump(mode="json"),
                    }
                ],
                "full_ids": True,
            }
        ),
        caller=caller(),
    )
    assert w1.status == "accepted", w1.model_dump(mode="json")
    claim_id = w1.changes[0].claim
    assert claim_id is not None

    # Attach the exact same Capture as role='copy' (distinct citation_id!).
    head1 = instance.accepted_coordinate()
    base_claim = parse_claim(
        instance.blob_at(head1.git_oid, claim_path(claim_id)) or b"", path=claim_path(claim_id)
    )
    cap_digest = base_claim.backing.capture_digests[0]
    cit_copy = build_claim_citation(
        base_claim.identity,
        capture_digest=cap_digest,
        role="copy",
        origin="independent",
    )
    base_art_digest = claim_artifact_digest(base_claim).tagged
    base_stmt_digest = claim_statement_digest(base_claim.statement).tagged
    att_id = claim_evidence_id(
        base_claim.identity,
        claim_artifact_digest=base_art_digest,
        claim_statement_digest=base_stmt_digest,
        citations=(cit_copy,),
    )
    att = ClaimEvidenceAttachment(
        identity=ArtifactIdentity(kind="ClaimEvidence", name=att_id),
        claim=base_claim.identity,
        claim_artifact_digest=base_art_digest,
        claim_statement_digest=base_stmt_digest,
        backing=ClaimBacking(
            referent_context=base_claim.backing.referent_context,
            capture_digests=(cap_digest,),
            citations=(cit_copy,),
        ),
        pins=tuple(
            p
            for p in base_claim.pins
            if p.role in {"capture-contract", "provider", "procedure", "line"}
        ),
    )
    tree = dict(instance.tree_at(head1.git_oid))
    tree[claim_evidence_path(att_id)] = render_claim_evidence(att)
    sub = instance.proposal_service().submit(
        actor=OWNER,
        request=ProposalAdmissionRequest(
            target_ref="refs/proposals/owner/attach-section-copy",
            proposed_base_oid=head1.git_oid,
        ),
        candidate_tree=tree,
        timestamp="2026-12-03T12:20:00.000000Z",
    )
    assert sub.candidate is not None, sub.evaluation
    service_activate_playbill_proposal(
        instance, proposal_id=sub.admission.proposal_id, activated_by=OWNER.actor_id
    )

    head2 = instance.accepted_coordinate()
    with instance.bind_accepted_projection(head2) as inc_proj:
        inc_role = inc_proj.typed.connection.execute(
            "SELECT role FROM backlinks "
            "WHERE relation='cites' AND source_identity=? AND link_key=?",
            (base_claim.identity.qualified, cap_digest),
        ).fetchone()
        assert inc_role is not None and str(inc_role[0]) == "evidence"
        inc_digest = inc_proj.manifest.logical_digest

    # Wipe projections and rebuild cold -> role MUST stay 'evidence' with identical logical_digest!
    proj_dir = instance.root / "projections"
    for p in list(proj_dir.iterdir()):
        if p.is_file():
            p.unlink()
    reopened = PlaybillInstance.open(instance.root, trust_root=instance.trust_root)
    with reopened.bind_accepted_projection(head2) as cold_proj:
        cold_role = cold_proj.typed.connection.execute(
            "SELECT role FROM backlinks "
            "WHERE relation='cites' AND source_identity=? AND link_key=?",
            (base_claim.identity.qualified, cap_digest),
        ).fetchone()
        assert cold_role is not None and str(cold_role[0]) == "evidence"
        assert cold_proj.manifest.logical_digest == inc_digest


def test_historical_snapshot_erasure_proves_attachment_only_provenance(tmp_path: Path) -> None:
    """Cover W3D R1 #9: snapshot Capture cited only via a retired attachment stays erasable."""

    from cruxible_client.contracts.capture_erasure import CaptureEraseRequest
    from cruxible_core.service.evidence.attachments import active_claim_evidence_attachments
    from cruxible_core.service.evidence.capture_erasure import service_erase_capture

    instance, _ = seed_write_surface(tmp_path)
    # Switch status to replace so changing value retires the attachment cleanly.
    ct_path = claim_type_path(f"{KIND}.status")
    head0 = instance.accepted_coordinate()
    tree0 = dict(instance.tree_at(head0.git_oid))
    ct0 = parse_claim_type(tree0[ct_path], path=ct_path)
    ct_rep = ct0.model_copy(
        update={
            "revision_evidence": "replace",
            "lifecycle": ArtifactLifecycle(
                state="live",
                predecessor_digest=claim_type_digest(ct0).tagged,
            ),
        }
    )
    tree0[ct_path] = render_claim_type(ct_rep)
    sub0 = instance.proposal_service().submit(
        actor=OWNER,
        request=ProposalAdmissionRequest(
            target_ref="refs/proposals/owner/status-replace-erasure",
            proposed_base_oid=head0.git_oid,
        ),
        candidate_tree=tree0,
        timestamp="2026-12-03T12:01:00.000000Z",
    )
    assert sub0.candidate is not None, sub0.evaluation
    service_activate_playbill_proposal(
        instance, proposal_id=sub0.admission.proposal_id, activated_by=OWNER.actor_id
    )

    src1, ev1 = _stage_snapshot(instance, source_id="snap.er1", payload=b"erasure base\n")
    src2, ev2 = _stage_snapshot(instance, source_id="snap.er2", payload=b"erasure attached only\n")
    src3, ev3 = _stage_snapshot(instance, source_id="snap.er3", payload=b"erasure replacement\n")

    w1 = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Seed Claim with er1.",
                "sources": [src1],
                "changes": [
                    {
                        "op": "set",
                        "subject": WI1,
                        "field": "status",
                        "value": "ready",
                        "evidence": ev1,
                    }
                ],
                "full_ids": True,
            }
        ),
        caller=caller(),
    )
    assert w1.status == "accepted", w1.model_dump(mode="json")
    claim_id = w1.changes[0].claim
    assert claim_id is not None

    # Attach er2 exclusively via ClaimEvidenceAttachment (never inline on claims/<id>.json!).
    w2 = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Attach er2 via attachment only.",
                "sources": [src2],
                "changes": [
                    {
                        "op": "set",
                        "subject": WI1,
                        "field": "status",
                        "value": "ready",
                        "evidence": ev2,
                    }
                ],
                "full_ids": True,
            }
        ),
        caller=caller(),
    )
    assert w2.status == "accepted", w2.model_dump(mode="json")
    head_att = instance.accepted_coordinate()
    atts = active_claim_evidence_attachments(instance, head_att, f"Claim:{claim_id}")
    assert len(atts) == 1
    cap2_digest = atts[0][1].backing.capture_digests[0]

    # Replace value -> er2 attachment retires and leaves active citation_uses!
    w3 = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Replace value so er2 attachment retires.",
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
    assert w3.status == "accepted", w3.model_dump(mode="json")
    head_after = instance.accepted_coordinate()
    with instance.bind_accepted_projection(head_after) as proj:
        still_cited = proj.typed.connection.execute(
            "SELECT 1 FROM citation_uses WHERE capture_digest = ?",
            (cap2_digest,),
        ).fetchone()
        assert still_cited is None

    # Historical erasure MUST prove provenance from attachment member history and erase cleanly!
    erased = service_erase_capture(
        instance,
        request=CaptureEraseRequest(
            capture_digest=cap2_digest,
            because="Erase snapshot whose only provenance was a retired attachment.",
        ),
        actor_id="owner",
        previewing=False,
        observe=lambda _coord: None,
    )
    assert erased.status == "erased"


def test_equal_backing_replace_revision_requires_attachment_retirement(tmp_path: Path) -> None:
    """Cover W3D R2 #1: equal inline backing under replace still requires retiring attachments."""

    from cruxible_client.contracts.claim_evidence_attachments import (
        claim_evidence_digest,
        render_claim_evidence,
    )
    from cruxible_client.contracts.claims import (
        LiteralClaimObject,
        claim_artifact_digest,
        render_claim,
    )
    from cruxible_core.service.evidence.attachments import active_claim_evidence_attachments

    instance, _ = seed_write_surface(tmp_path)
    # Switch status to revision_evidence="replace" so ready -> done is a replacing revision.
    ct_path = claim_type_path(f"{KIND}.status")
    head0 = instance.accepted_coordinate()
    tree0 = dict(instance.tree_at(head0.git_oid))
    ct0 = parse_claim_type(tree0[ct_path], path=ct_path)
    ct_rep = ct0.model_copy(
        update={
            "revision_evidence": "replace",
            "lifecycle": ArtifactLifecycle(
                state="live",
                predecessor_digest=claim_type_digest(ct0).tagged,
            ),
        }
    )
    tree0[ct_path] = render_claim_type(ct_rep)
    sub0 = instance.proposal_service().submit(
        actor=OWNER,
        request=ProposalAdmissionRequest(
            target_ref="refs/proposals/owner/status-replace-eq-backing",
            proposed_base_oid=head0.git_oid,
        ),
        candidate_tree=tree0,
        timestamp="2026-12-03T12:01:00.000000Z",
    )
    assert sub0.candidate is not None, sub0.evaluation
    service_activate_playbill_proposal(
        instance, proposal_id=sub0.admission.proposal_id, activated_by=OWNER.actor_id
    )

    src1, ev1 = _stage_snapshot(instance, source_id="snap.eq1", payload=b"initial replace evidence")
    src2, ev2 = _stage_snapshot(
        instance, source_id="snap.eq2", payload=b"attached replace evidence"
    )

    w1 = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Create status=ready Claim with inline evidence.",
                "sources": [src1],
                "changes": [
                    {
                        "op": "set",
                        "subject": WI1,
                        "field": "status",
                        "value": "ready",
                        "evidence": ev1,
                    }
                ],
                "full_ids": True,
            }
        ),
        caller=caller(),
    )
    assert w1.status == "accepted", w1.model_dump(mode="json")
    claim_id = w1.changes[0].claim
    assert claim_id is not None

    # Attach second evidence to the same status=ready Claim.
    w2 = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Attach second evidence to status=ready Claim.",
                "sources": [src2],
                "changes": [
                    {
                        "op": "set",
                        "subject": WI1,
                        "field": "status",
                        "value": "ready",
                        "evidence": ev2,
                    }
                ],
                "full_ids": True,
            }
        ),
        caller=caller(),
    )
    assert w2.status == "accepted", w2.model_dump(mode="json")
    head = instance.accepted_coordinate()
    c_path = claim_path(claim_id)
    prev_claim = parse_claim(instance.blob_at(head.git_oid, c_path) or b"", path=c_path)
    atts = active_claim_evidence_attachments(instance, head, prev_claim.identity.qualified)
    assert len(atts) == 1
    att_path, live_att = atts[0]

    # Revise ready -> done keeping EXACT same inline backing (carry == True) without retiring att.
    revised_claim = prev_claim.model_copy(
        update={
            "statement": prev_claim.statement.model_copy(
                update={"object": LiteralClaimObject(value="done")}
            ),
            "lifecycle": ArtifactLifecycle(
                state="live",
                predecessor_digest=claim_artifact_digest(prev_claim).tagged,
            ),
        }
    )
    tree_unretired = dict(instance.tree_at(head.git_oid))
    tree_unretired[c_path] = render_claim(revised_claim)
    sub_bad = instance.proposal_service().submit(
        actor=OWNER,
        request=ProposalAdmissionRequest(
            target_ref="refs/proposals/owner/equal-backing-replace-unretired",
            proposed_base_oid=head.git_oid,
        ),
        candidate_tree=tree_unretired,
        timestamp="2026-12-03T12:05:00.000000Z",
    )
    assert sub_bad.candidate is None
    assert any(
        d.code == "cruxible.claim.unretired_evidence_attachments"
        for d in sub_bad.evaluation.diagnostics
    ), sub_bad.evaluation.diagnostics

    # Retiring the live attachment alongside the exact same equal-backing revision MUST succeed.
    retired_att = live_att.model_copy(
        update={
            "lifecycle": ArtifactLifecycle(
                state="retired",
                predecessor_digest=claim_evidence_digest(live_att).tagged,
            ),
        }
    )
    tree_retired = dict(tree_unretired)
    tree_retired[att_path] = render_claim_evidence(retired_att)
    sub_ok = instance.proposal_service().submit(
        actor=OWNER,
        request=ProposalAdmissionRequest(
            target_ref="refs/proposals/owner/equal-backing-replace-retired",
            proposed_base_oid=head.git_oid,
        ),
        candidate_tree=tree_retired,
        timestamp="2026-12-03T12:05:01.000000Z",
    )
    assert sub_ok.candidate is not None, sub_ok.evaluation.diagnostics


def test_attachment_retirement_preserves_folded_inline_citation_incremental_and_cold(
    tmp_path: Path,
) -> None:
    """Cover W3D R2 #2: retiring an attachment folded inline keeps 2 -> 2 -> 2 citation rows."""

    from cruxible_client.contracts.claim_evidence_attachments import (
        claim_evidence_digest,
        render_claim_evidence,
    )
    from cruxible_client.contracts.claims import (
        claim_artifact_digest,
        render_claim,
    )
    from cruxible_core.service.evidence.attachments import active_claim_evidence_attachments

    instance, _ = seed_write_surface(tmp_path)
    src_a, ev_a = _stage_snapshot(instance, source_id="snap.folda", payload=b"inline evidence A")
    src_b, ev_b = _stage_snapshot(instance, source_id="snap.foldb", payload=b"attached evidence B")

    w1 = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Seed Claim citing A.",
                "sources": [src_a],
                "changes": [
                    {
                        "op": "set",
                        "subject": WI1,
                        "field": "status",
                        "value": "ready",
                        "evidence": ev_a,
                    }
                ],
                "full_ids": True,
            }
        ),
        caller=caller(),
    )
    assert w1.status == "accepted", w1.model_dump(mode="json")
    claim_id = w1.changes[0].claim
    assert claim_id is not None

    w2 = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Attach B to Claim citing A.",
                "sources": [src_b],
                "changes": [
                    {
                        "op": "set",
                        "subject": WI1,
                        "field": "status",
                        "value": "ready",
                        "evidence": ev_b,
                    }
                ],
                "full_ids": True,
            }
        ),
        caller=caller(),
    )
    assert w2.status == "accepted", w2.model_dump(mode="json")
    head_attached = instance.accepted_coordinate()
    c_path = claim_path(claim_id)
    claim_v1 = parse_claim(instance.blob_at(head_attached.git_oid, c_path) or b"", path=c_path)
    atts = active_claim_evidence_attachments(instance, head_attached, claim_v1.identity.qualified)
    assert len(atts) == 1
    att_path, live_att = atts[0]

    with instance.bind_accepted_projection(head_attached) as proj:
        count_attached = proj.typed.connection.execute(
            "SELECT count(*) FROM citation_uses WHERE owner_kind='Claim' AND owner_key=?",
            (claim_v1.identity.qualified,),
        ).fetchone()[0]
    assert count_attached == 2

    # Fold B inline into the Claim while retaining the live attachment.
    from cruxible_core.service.evidence.attachments import merge_claim_with_attachments

    folded = merge_claim_with_attachments(claim_v1, (live_att,))
    claim_v2 = folded.model_copy(
        update={
            "lifecycle": ArtifactLifecycle(
                state="live",
                predecessor_digest=claim_artifact_digest(claim_v1).tagged,
            ),
        }
    )
    tree_fold = dict(instance.tree_at(head_attached.git_oid))
    tree_fold[c_path] = render_claim(claim_v2)
    sub_fold = instance.proposal_service().submit(
        actor=OWNER,
        request=ProposalAdmissionRequest(
            target_ref="refs/proposals/owner/fold-b-inline",
            proposed_base_oid=head_attached.git_oid,
        ),
        candidate_tree=tree_fold,
        timestamp="2026-12-03T12:06:00.000000Z",
    )
    assert sub_fold.candidate is not None, sub_fold.evaluation.diagnostics
    service_activate_playbill_proposal(
        instance, proposal_id=sub_fold.admission.proposal_id, activated_by=OWNER.actor_id
    )
    head_folded = instance.accepted_coordinate()

    # Retire ONLY the attachment (Claim untouched in batch) -> incremental MVCC MUST keep 2 rows.
    retired_att = live_att.model_copy(
        update={
            "lifecycle": ArtifactLifecycle(
                state="retired",
                predecessor_digest=claim_evidence_digest(live_att).tagged,
            ),
        }
    )
    tree_retire = dict(instance.tree_at(head_folded.git_oid))
    tree_retire[att_path] = render_claim_evidence(retired_att)
    sub_retire = instance.proposal_service().submit(
        actor=OWNER,
        request=ProposalAdmissionRequest(
            target_ref="refs/proposals/owner/retire-folded-att-only",
            proposed_base_oid=head_folded.git_oid,
        ),
        candidate_tree=tree_retire,
        timestamp="2026-12-03T12:06:01.000000Z",
    )
    assert sub_retire.candidate is not None, sub_retire.evaluation.diagnostics
    service_activate_playbill_proposal(
        instance, proposal_id=sub_retire.admission.proposal_id, activated_by=OWNER.actor_id
    )
    head_retired = instance.accepted_coordinate()

    with instance.bind_accepted_projection(head_retired) as proj:
        inc_rows = sorted(
            (str(r[0]), str(r[1]))
            for r in proj.typed.connection.execute(
                "SELECT use_key, capture_digest FROM citation_uses "
                "WHERE owner_kind='Claim' AND owner_key=?",
                (claim_v1.identity.qualified,),
            ).fetchall()
        )
        inline_rows = sorted(
            str(r[0])
            for r in proj.typed.connection.execute(
                "SELECT citation_id FROM claim_inline_citations WHERE claim_identity=?",
                (claim_v1.identity.qualified,),
            ).fetchall()
        )
        inc_digest = proj.manifest.logical_digest
    assert len(inc_rows) == 2
    assert len(inline_rows) == 2

    # Wipe projections and rebuild cold -> MUST match incremental rows and logical_digest!
    proj_dir = instance.root / "projections"
    for p in list(proj_dir.iterdir()):
        if p.is_file():
            p.unlink()
    reopened = PlaybillInstance.open(instance.root, trust_root=instance.trust_root)
    with reopened.bind_accepted_projection(head_retired) as cold_proj:
        cold_rows = sorted(
            (str(r[0]), str(r[1]))
            for r in cold_proj.typed.connection.execute(
                "SELECT use_key, capture_digest FROM citation_uses "
                "WHERE owner_kind='Claim' AND owner_key=?",
                (claim_v1.identity.qualified,),
            ).fetchall()
        )
        assert inc_rows == cold_rows
        assert cold_proj.manifest.logical_digest == inc_digest


def test_staged_repin_commitments_exclude_superseded_accepted_inline_citations(
    tmp_path: Path,
) -> None:
    """Cover W3D R2 #3: staged repin commitments omit superseded accepted inline copies."""

    from datetime import UTC, datetime

    from cruxible_client.contracts.claims import build_claim_citation, claim_artifact_digest
    from cruxible_client.contracts.repin import RepinRequest
    from cruxible_core.service.authoring.repin import _RepinPlanner
    from cruxible_core.service.discovery.next import claim_citation_commitments
    from cruxible_core.service.evidence.attachments import active_claim_evidence_attachments

    instance, _ = seed_write_surface(tmp_path)
    src_a, ev_a = _stage_snapshot(instance, source_id="snap.rebinda", payload=b"old copy body")
    src_b, ev_b = _stage_snapshot(
        instance, source_id="snap.rebindb", payload=b"surviving attachment body"
    )

    w1 = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Seed Claim with inline copy citation.",
                "sources": [src_a],
                "changes": [
                    {
                        "op": "set",
                        "subject": WI1,
                        "field": "status",
                        "value": "ready",
                        "evidence": ev_a,
                    }
                ],
                "full_ids": True,
            }
        ),
        caller=caller(),
    )
    assert w1.status == "accepted", w1.model_dump(mode="json")
    claim_id = w1.changes[0].claim
    assert claim_id is not None

    w2 = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Attach surviving evidence.",
                "sources": [src_b],
                "changes": [
                    {
                        "op": "set",
                        "subject": WI1,
                        "field": "status",
                        "value": "ready",
                        "evidence": ev_b,
                    }
                ],
                "full_ids": True,
            }
        ),
        caller=caller(),
    )
    assert w2.status == "accepted", w2.model_dump(mode="json")
    head = instance.accepted_coordinate()
    c_path = claim_path(claim_id)
    accepted_claim = parse_claim(instance.blob_at(head.git_oid, c_path) or b"", path=c_path)
    old_inline_cit = accepted_claim.backing.citations[0]
    atts = active_claim_evidence_attachments(instance, head, accepted_claim.identity.qualified)
    assert len(atts) == 1
    att_cit = atts[0][1].backing.citations[0]

    # Build a staged successor that replaces the inline citation with the surviving capture
    # (dropping old_inline_cit) and simulate old_inline_cit's body being unavailable.
    replacement_cit = build_claim_citation(
        accepted_claim.identity,
        capture_digest=att_cit.capture_digest,
        origin=old_inline_cit.origin,
        role="copy",
    )
    staged_claim = accepted_claim.model_copy(
        update={
            "backing": accepted_claim.backing.model_copy(
                update={
                    "citations": (replacement_cit,),
                    "capture_digests": (att_cit.capture_digest,),
                }
            ),
            "lifecycle": ArtifactLifecycle(
                state="live",
                predecessor_digest=claim_artifact_digest(accepted_claim).tagged,
            ),
        }
    )

    # Remove old_inline_cit's body from CAS so reading superseded inline citation fails.
    old_body_path = instance.body_store()._path(old_inline_cit.capture_digest)
    old_body_path.unlink()

    # Direct commitment call with effective_captures_override MUST exclude superseded inline copy
    # and include surviving attachment citation without reporting old_inline_cit unavailable.
    commitments, unavailable = claim_citation_commitments(
        instance,
        claim=staged_claim,
        coordinate=head,
        store=instance.body_store(),
        claim_types={},
        effective_captures_override=set(staged_claim.backing.capture_digests),
    )
    assert unavailable == ()
    assert all(c.citation_id != old_inline_cit.citation_id for c in commitments)
    assert any(c.citation_id == att_cit.citation_id for c in commitments)

    # Repin planner's staged _citation_drift_reason MUST also pass cleanly (None, not unavailable).
    planner = _RepinPlanner(
        instance,
        head=head,
        read_at=head,
        evaluation_time=datetime.now(UTC),
        request=RepinRequest(because="staged rebind check"),
    )
    assert planner._citation_drift_reason(staged_claim, rebind_predecessor=accepted_claim) is None


def test_staged_repin_does_not_scan_unrelated_candidate_tree_paths(tmp_path: Path) -> None:
    """Cover W3D R2 #4: staged repin never scans full candidate_tree across 4/40/400 paths."""

    from collections.abc import Iterator, Mapping
    from datetime import UTC, datetime

    from cruxible_client.contracts.repin import RepinRequest
    from cruxible_core.service.authoring.repin import _RepinPlanner

    class _CountingMapping(Mapping[str, bytes]):
        def __init__(self, data: dict[str, bytes], watched_unrelated: set[str]) -> None:
            self._data = data
            self._watched = watched_unrelated
            self.iter_calls = 0
            self.unrelated_lookups = 0

        def __getitem__(self, key: str) -> bytes:
            if key in self._watched:
                self.unrelated_lookups += 1
            return self._data[key]

        def __iter__(self) -> Iterator[str]:
            self.iter_calls += 1
            return iter(self._data)

        def __len__(self) -> int:
            return len(self._data)

    instance, _ = seed_write_surface(tmp_path)
    src1, ev1 = _stage_snapshot(instance, source_id="snap.scan1", payload=b"scan check evidence")
    w1 = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Seed Claim for staged repin scan check.",
                "sources": [src1],
                "changes": [
                    {
                        "op": "set",
                        "subject": WI1,
                        "field": "status",
                        "value": "ready",
                        "evidence": ev1,
                    }
                ],
                "full_ids": True,
            }
        ),
        caller=caller(),
    )
    assert w1.status == "accepted", w1.model_dump(mode="json")
    claim_id = w1.changes[0].claim
    assert claim_id is not None
    head = instance.accepted_coordinate()
    c_path = claim_path(claim_id)
    claim = parse_claim(instance.blob_at(head.git_oid, c_path) or b"", path=c_path)
    base_tree = dict(instance.tree_at(head.git_oid))

    for n_unrelated in (4, 40, 400):
        padded = dict(base_tree)
        unrelated_keys = {f"unrelated/noise-{i}.json" for i in range(n_unrelated)}
        for k in unrelated_keys:
            padded[k] = b"{}"
        counting = _CountingMapping(padded, unrelated_keys)
        planner = _RepinPlanner(
            instance,
            head=head,
            read_at=head,
            evaluation_time=datetime.now(UTC),
            request=RepinRequest(because="scan bound check"),
            staged_source_tree=counting,
            staged_changed_paths=(c_path,),
        )
        assert planner._live_attachments_for_claim(claim) == ()
        assert counting.iter_calls == 0
        assert counting.unrelated_lookups == 0
