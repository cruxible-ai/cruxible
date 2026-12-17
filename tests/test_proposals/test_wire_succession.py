"""The accepted-generation wire formats, their verifiers, and the producer.

`playbill-candidate-v2`, `playbill-sroot-v2`, `playbill-dependency-graph-v3`, and
`playbill-changeset-v3` are pinned here against their goldens, and every one of
them is what a new proposal produces. Genesis is named by the same
`playbill-sroot-v2` derivation with a typed `bootstrap` parent; no flat manifest
root, and no other receipt or candidate version, parses.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, cast

import pytest
from pydantic import ValidationError

from cruxible_client.contracts.candidates import (
    CandidateRecord,
    ClosureProof,
    SemanticCandidate,
    candidate_digest,
    render_candidate_record,
)
from cruxible_client.contracts.canonical import (
    BootstrapRoot,
    DependencyEdgeRoot,
    GenerationRoot,
    SemanticMerkleRoot,
    SemanticRoot,
    canonical_bytes,
    semantic_projection,
)
from cruxible_client.contracts.documents import (
    DocumentAuthority,
    DocumentLifecycle,
    DocumentShell,
    render_document,
)
from cruxible_client.contracts.errors import SettlementIntegrityError
from cruxible_client.contracts.merkle import merkle_manifest_root
from cruxible_client.contracts.types import GenerationDescriptor
from cruxible_core.claims.closure import (
    ClosureEvaluationV3,
    dependency_edge_root,
    evaluate_dependency_closure,
)
from cruxible_core.ledger.semantic_root import SEMANTIC_ROOT_DOMAIN, compute_semantic_root
from cruxible_core.proposals.proposals import evaluate_proposal_tree
from cruxible_core.proposals.settlement import (
    ChangeActorBinding,
    ChangeSetRecord,
    build_change_set_record,
    change_set_digest,
    parse_change_set_record,
    render_change_set,
)
from tests.core_support._support import initialize_local

DOCUMENT_PATH = "documents/playbill-design.json"
GOLDENS = Path(__file__).parents[1] / "goldens" / "playbill"
CANDIDATE_GOLDEN = GOLDENS / "candidate-v2.json"
SROOT_GOLDEN = GOLDENS / "sroot-v2.json"
CHANGESET_GOLDEN = GOLDENS / "changeset-v3.json"

FLAT_ROOT = "sha256:" + "22" * 32
MERKLE_ROOT = "merkle-sha256:" + "22" * 32
PARENT_ROOT = "sha256:" + "11" * 32
DIFF_DIGEST = "sha256:" + "33" * 32
CHANGESET_DIGEST = "sha256:" + "44" * 32
APPROVALS = ("sha256:" + "55" * 32, "sha256:" + "66" * 32)
TIMESTAMP = "2026-08-19T09:15:00.000000Z"


def _document_tree(instance: Any) -> tuple[dict[str, bytes], dict[str, bytes]]:
    """Return the accepted tree and a one-Document successor tree."""

    base_tree = instance.proposal_service().transport.read_tree(instance.inspect().head_oid)
    body = instance.store_document_body(b"proposed")
    shell = DocumentShell(
        identity="document:playbill-design",
        document_kind="design",
        title="Cruxible design",
        media_type="text/markdown",
        body_digest=body.digest,
        authority=DocumentAuthority(
            required_tier="graph_write",
        ),
        governance_scope=("project:playbill",),
        lifecycle=DocumentLifecycle(revision=1),
    )
    return base_tree, {**base_tree, DOCUMENT_PATH: render_document(shell)}


def _candidate_v2(**overrides: object) -> SemanticCandidate:
    values: dict[str, object] = {
        "parent_semantic_root": PARENT_ROOT,
        "candidate_manifest_root": MERKLE_ROOT,
        "semantic_diff_digest": DIFF_DIGEST,
        "scope": ("claims/alpha.json",),
        "timestamp": TIMESTAMP,
    }
    return SemanticCandidate.model_validate({**values, **overrides})


def _record_v3() -> ChangeSetRecord:
    golden = json.loads(CHANGESET_GOLDEN.read_bytes())
    record = parse_change_set_record(golden["canonical_bytes"].encode(), path="changesets/x.json")
    assert isinstance(record, ChangeSetRecord)
    return record


def _candidate_record_v3() -> CandidateRecord:
    record = _record_v3()
    return CandidateRecord(
        tag="playbill-validated-candidate-v3",
        candidate=record.candidate,
        candidate_digest=record.candidate_digest,
        required_tier=record.required_tier,
        approval_requirements=record.approval_requirements,
        activation_policy=record.activation_policy,
        closure_proof=record.closure_proof,
        members=record.members,
        law_evidence=record.law_evidence,
        law_digests=record.law_digests,
        compiler_digest=record.compiler_digest,
    )


# --------------------------------------------------------------------------
# playbill-candidate-v2
# --------------------------------------------------------------------------


def test_candidate_v2_carries_the_merkle_root_and_never_the_flat_one() -> None:
    candidate = _candidate_v2()
    assert candidate.tag == "playbill-candidate-v2"
    assert candidate.candidate_manifest_root == MERKLE_ROOT
    SemanticMerkleRoot.from_tagged(candidate.candidate_manifest_root)

    with pytest.raises(ValidationError, match="candidate_manifest_root"):
        _candidate_v2(candidate_manifest_root=FLAT_ROOT)


def test_candidate_v2_keeps_every_other_v1_field_law() -> None:
    with pytest.raises(ValidationError, match="scope"):
        _candidate_v2(scope=())
    with pytest.raises(ValidationError, match="scope"):
        _candidate_v2(scope=("b.json", "a.json"))
    with pytest.raises(ValidationError, match="timestamp"):
        _candidate_v2(timestamp="2026-08-19T09:15:00Z")
    with pytest.raises(ValidationError):
        _candidate_v2(parent_semantic_root=MERKLE_ROOT)
    with pytest.raises(ValidationError):
        SemanticCandidate.model_validate(
            {**_candidate_v2().model_dump(mode="json"), "base_oid": "0" * 40}
        )


def test_candidate_v2_preimage_and_digest_match_golden() -> None:
    golden = json.loads(CANDIDATE_GOLDEN.read_bytes())
    assert golden["format"] == "playbill-candidate-v2-golden-v1"
    candidate = SemanticCandidate.model_validate(golden["candidate"])
    payload = candidate.model_dump(mode="json")
    payload.pop("tag")
    assert (
        canonical_bytes({"tag": "playbill-candidate-v2", **payload}).decode()
        == golden["canonical_preimage"]
    )
    assert candidate_digest(candidate).tagged == golden["candidate_digest"]


# --------------------------------------------------------------------------
# playbill-sroot-v2
# --------------------------------------------------------------------------


def _sroot_v2(**overrides: object) -> str:
    values: dict[str, object] = {
        "manifest_root": MERKLE_ROOT,
        "changeset_digest": CHANGESET_DIGEST,
        "approval_digests": APPROVALS,
        "parent": SemanticRoot.from_tagged(PARENT_ROOT),
    }
    return compute_semantic_root(**cast(Any, {**values, **overrides})).tagged


def test_sroot_v2_hashes_tagged_spellings() -> None:
    preimage = canonical_bytes(
        {
            "tag": SEMANTIC_ROOT_DOMAIN,
            "manifest_root": MERKLE_ROOT,
            "changeset_digest": CHANGESET_DIGEST,
            "approval_digests": list(APPROVALS),
            "parent_semantic_root": PARENT_ROOT,
            "parent_derivation": "playbill-sroot-v2",
        }
    )
    assert SEMANTIC_ROOT_DOMAIN == "playbill-sroot-v2"
    assert b"merkle-sha256:" in preimage
    assert _sroot_v2() == "sha256:" + hashlib.sha256(preimage).hexdigest()


def test_sroot_v2_requires_a_merkle_manifest_root() -> None:
    with pytest.raises(ValueError, match="merkle-sha256"):
        _sroot_v2(manifest_root=FLAT_ROOT)


def test_sroot_v2_refuses_every_wrong_digest_kind() -> None:
    with pytest.raises(ValueError, match="change-set digest must use the 'sha256'"):
        _sroot_v2(changeset_digest=MERKLE_ROOT)
    with pytest.raises(ValueError, match="merkle-sha256"):
        _sroot_v2(manifest_root="depgraph-sha256:" + "22" * 32)
    with pytest.raises(SettlementIntegrityError, match="bootstrap root or a semantic root"):
        _sroot_v2(parent=GenerationRoot("11" * 32))


def test_the_chain_rule_distinguishes_a_bootstrap_parent_from_a_semantic_root() -> None:
    from_bootstrap = _sroot_v2(parent=BootstrapRoot("11" * 32))
    from_root = _sroot_v2(parent=SemanticRoot("11" * 32))
    # The same 32-byte parent value, and yet two different children: a chain
    # cannot be re-narrated after the fact.
    assert from_bootstrap != from_root


def test_sroot_v2_keeps_the_approval_digest_laws() -> None:
    with pytest.raises(SettlementIntegrityError, match="sorted and unique"):
        _sroot_v2(approval_digests=(APPROVALS[1], APPROVALS[0]))
    with pytest.raises(SettlementIntegrityError, match="sorted and unique"):
        _sroot_v2(approval_digests=(APPROVALS[0], APPROVALS[0]))
    with pytest.raises(ValueError):
        _sroot_v2(approval_digests=("merkle-sha256:" + "55" * 32,))
    assert _sroot_v2(approval_digests=()) != _sroot_v2()


def test_a_v2_semantic_root_is_still_an_ordinary_generation_descriptor_value() -> None:
    root = compute_semantic_root(
        manifest_root=MERKLE_ROOT,
        changeset_digest=CHANGESET_DIGEST,
        approval_digests=(),
        parent=BootstrapRoot("11" * 32),
    )
    descriptor = GenerationDescriptor(
        semantic_root=root.value,
        git_oid="aa" * 20,
        parent_generation_root="77" * 32,
    )
    # The descriptor preimage is untouched: only the derivation of the value
    # inside `semantic_root` is the sroot-v2 one.
    assert sorted(descriptor.model_dump(mode="json")) == [
        "git_oid",
        "parent_generation_root",
        "semantic_root",
        "tag",
    ]
    assert descriptor.tag == "playbill-gen-v1"


def test_sroot_v2_vectors_match_golden() -> None:
    golden = json.loads(SROOT_GOLDEN.read_bytes())
    assert golden["format"] == "playbill-sroot-v2-golden-v2"
    names = set()
    for vector in golden["vectors"]:
        names.add(vector["name"])
        arguments = dict(vector["input"])
        parent_kind = (
            BootstrapRoot if arguments["parent_derivation"] == "bootstrap" else SemanticRoot
        )
        root = compute_semantic_root(
            manifest_root=arguments["manifest_root"],
            changeset_digest=arguments["changeset_digest"],
            approval_digests=tuple(arguments["approval_digests"]),
            parent=parent_kind.from_tagged(arguments["parent_semantic_root"]),  # type: ignore[arg-type]
        )
        assert root.tagged == vector["semantic_root"]
        assert (
            canonical_bytes(
                {
                    "tag": SEMANTIC_ROOT_DOMAIN,
                    "manifest_root": arguments["manifest_root"],
                    "changeset_digest": arguments["changeset_digest"],
                    "approval_digests": list(arguments["approval_digests"]),
                    "parent_semantic_root": arguments["parent_semantic_root"],
                    "parent_derivation": arguments["parent_derivation"],
                }
            ).decode()
            == vector["preimage"]
        )
        assert root.tagged == "sha256:" + hashlib.sha256(vector["preimage"].encode()).hexdigest()
    assert names == {"bootstrap_parent", "steady_state_v2_parent", "no_approvals"}


# --------------------------------------------------------------------------
# playbill-dependency-graph-v3 in the closure evaluation
# --------------------------------------------------------------------------


def test_closure_v3_commits_to_the_candidate_edge_root(tmp_path: Path) -> None:
    instance, _owner = initialize_local(tmp_path)
    base_tree, proposed = _document_tree(instance)
    scope = (DOCUMENT_PATH,)

    v3 = evaluate_dependency_closure(parent_tree=base_tree, candidate_tree=proposed, scope=scope)
    assert isinstance(v3, ClosureEvaluationV3)
    assert v3.tag == "playbill-closure-evaluation-v3"
    assert (v3.verdict, v3.paths) == ("complete", scope)
    DependencyEdgeRoot.from_tagged(v3.dependency_edge_root)
    with pytest.raises(ValidationError):
        ClosureEvaluationV3.model_validate(
            {**v3.model_dump(mode="json"), "dependency_edge_root": "sha256:" + "ab" * 32}
        )


def test_closure_proof_v3_refuses_a_root_from_any_other_family() -> None:
    proof = _record_v3().closure_proof
    assert proof.strategy == "dependency-closure-v3"
    DependencyEdgeRoot.from_tagged(proof.dependency_edge_root)
    for wrong in ("sha256:" + "ab" * 32, "merkle-sha256:" + "ab" * 32):
        with pytest.raises(ValidationError, match="dependency_edge_root"):
            ClosureProof.model_validate(
                {**proof.model_dump(mode="json"), "dependency_edge_root": wrong}
            )


# --------------------------------------------------------------------------
# playbill-changeset-v3 and the inert gate
# --------------------------------------------------------------------------


def test_record_v3_round_trips_and_matches_golden() -> None:
    golden = json.loads(CHANGESET_GOLDEN.read_bytes())
    assert golden["format"] == "playbill-changeset-v3-golden-v1"
    content = golden["canonical_bytes"].encode()

    record = parse_change_set_record(content, path="changesets/cs-1.json")
    assert isinstance(record, ChangeSetRecord)
    assert render_change_set(record) == content
    assert record.changeset_digest == golden["changeset_digest"]
    assert change_set_digest(record).tagged == golden["recomputed_changeset_digest"]
    assert record.candidate_digest == golden["candidate_digest"]
    assert record.model_dump(mode="json") == golden["record"]

    # The embedded versions are exactly the two that moved.
    assert isinstance(record.candidate, SemanticCandidate)
    assert record.closure_proof.tag == "playbill-closure-proof-v3"
    assert record.members[0].tag == "playbill-candidate-member-law-evidence-v2"
    assert record.law_evidence[0].tag == "playbill-member-law-evaluation-v2"


def test_record_v3_closes_its_candidate_correspondence() -> None:
    record = _record_v3()
    payload = record.model_dump(mode="json")
    with pytest.raises(ValidationError, match="self digest does not reproduce"):
        ChangeSetRecord.model_validate({**payload, "changeset_digest": "sha256:" + "ff" * 32})
    with pytest.raises(ValidationError):
        ChangeSetRecord.model_validate({**payload, "candidate_digest": "sha256:" + "ff" * 32})
    with pytest.raises(ValidationError):
        ChangeSetRecord.model_validate({**payload, "law_digests": {}})

    candidate_record = _candidate_record_v3()
    assert render_candidate_record(candidate_record).endswith(b"\n")
    with pytest.raises(ValidationError, match="v3 closure member-evidence digest"):
        CandidateRecord.model_validate(
            {
                **candidate_record.model_dump(mode="json"),
                "closure_proof": {
                    **candidate_record.closure_proof.model_dump(mode="json"),
                    "member_evidence_digest": "sha256:" + "ff" * 32,
                },
            }
        )


def test_a_v3_receipt_is_recognized_by_shared_parsing() -> None:
    content = render_change_set(_record_v3())
    recognized = parse_change_set_record(content, path="changesets/cs-1.json")
    assert isinstance(recognized, ChangeSetRecord)
    assert recognized.tag == "playbill-changeset-v3"


def test_a_new_proposal_produces_the_whole_succession_and_nothing_older(
    tmp_path: Path,
) -> None:
    """One evaluation, one wire version: the three commitments move together.

    The candidate's merkle manifest root, the closure proof's edge root, and the
    receipt that carries both are one succession, so a build that produced any
    two of them without the third would leave a receipt whose own evidence it
    could not verify. This is the test that they arrive together.
    """

    instance, _owner = initialize_local(tmp_path)
    base_tree, proposed = _document_tree(instance)
    evaluation = evaluate_proposal_tree(
        base_tree=base_tree,
        current_tree=base_tree,
        proposed_tree=proposed,
        current=instance.accepted_coordinate(),
        bodies=instance.body_store(),
        timestamp=TIMESTAMP,
        rebased=False,
        actor_id="owner",
    )
    candidate = evaluation.candidate
    assert isinstance(candidate, CandidateRecord)
    assert candidate.tag == "playbill-validated-candidate-v4"
    assert isinstance(candidate.candidate, SemanticCandidate)
    SemanticMerkleRoot.from_tagged(candidate.candidate.candidate_manifest_root)
    assert candidate.closure_proof.tag == "playbill-closure-proof-v4"
    assert candidate.closure_proof.strategy == "dependency-closure-v4"
    assert candidate.law_evidence[0].tag == "playbill-member-law-evaluation-v3"
    assert "dependency_proof_refs" not in candidate.law_evidence[0].model_dump(mode="json")
    DependencyEdgeRoot.from_tagged(candidate.closure_proof.dependency_edge_root)

    record = build_change_set_record(
        candidate,
        sequence=1,
        approvals=(),
        actor_binding=ChangeActorBinding(actor_id="owner"),
    )
    assert isinstance(record, ChangeSetRecord)
    assert record.tag == "playbill-changeset-v4"
    content = render_change_set(record)
    assert parse_change_set_record(content, path="changesets/cs-1.json") == record

    # A single-member Document change is an ordinary change set now: it is judged
    # by the Document law through the one evaluator, not by a separate one.
    assert len(candidate.members) == 1
    assert candidate.members[0].artifact_kind == "document"
    assert candidate.closure_proof.paths == candidate.candidate.scope


def test_the_manifest_root_a_new_candidate_signs_is_the_trie_over_its_own_members(
    tmp_path: Path,
) -> None:
    instance, _owner = initialize_local(tmp_path)
    base_tree, proposed = _document_tree(instance)
    evaluation = evaluate_proposal_tree(
        base_tree=base_tree,
        current_tree=base_tree,
        proposed_tree=proposed,
        current=instance.accepted_coordinate(),
        bodies=instance.body_store(),
        timestamp=TIMESTAMP,
        rebased=False,
        actor_id="owner",
    )
    from cruxible_core.compiler.compiler import CURRENT_COMPILER, merkle_domains_for_compiler

    candidate = evaluation.candidate
    assert isinstance(candidate, CandidateRecord)
    assert candidate.candidate.candidate_manifest_root == (
        merkle_manifest_root(
            semantic_projection(proposed),
            domains=merkle_domains_for_compiler(CURRENT_COMPILER),
        ).tagged
    )
    # A `sha256:` spelling of the same 32 bytes never parses in that field.
    merkle = SemanticMerkleRoot.from_tagged(candidate.candidate.candidate_manifest_root)
    with pytest.raises(ValueError, match="merkle-sha256"):
        SemanticMerkleRoot.from_tagged("sha256:" + merkle.value)


def test_the_v3_edge_root_reproduces_from_the_receipt_it_travels_in() -> None:
    record = _record_v3()
    edges = record.members[0].dependency_proof_refs
    assert dependency_edge_root(edges).tagged == record.closure_proof.dependency_edge_root


def test_manifest_roots_stay_disjoint_from_every_other_digest_spelling() -> None:
    with pytest.raises(ValueError):
        SemanticRoot.from_tagged(MERKLE_ROOT)
    with pytest.raises(ValueError):
        SemanticMerkleRoot.from_tagged(FLAT_ROOT)
    with pytest.raises(ValueError):
        DependencyEdgeRoot.from_tagged(FLAT_ROOT)
    with pytest.raises(ValueError):
        DependencyEdgeRoot.from_tagged(MERKLE_ROOT)


def test_v4_deduplicates_proof_edges_across_members_and_refuses_duplicates(
    tmp_path: Path,
) -> None:
    from cruxible_client.contracts.artifacts import ArtifactPin
    from cruxible_client.contracts.candidates import dependency_proof_order
    from cruxible_client.contracts.claim_types import render_claim_type
    from cruxible_client.contracts.subjects import render_subject, subject_digest
    from tests.test_proposals.test_change_set_closure import (
        SUBJECT_PATH,
        claim_type,
        core_assigned,
        subject,
    )

    instance, _owner = initialize_local(tmp_path)
    base_tree = instance.tree_at(instance.accepted_coordinate().git_oid)
    subj = subject()
    ct = claim_type(
        "project.work_item.status",
        pins=(
            ArtifactPin(
                role="example-subject",
                target=subj.identity,
                artifact_digest=subject_digest(subj).tagged,
            ),
        ),
    )
    proposed = core_assigned(
        instance,
        {
            **base_tree,
            SUBJECT_PATH: render_subject(subj),
            "claim-types/project.work_item/status.json": render_claim_type(ct),
        },
    )
    eval_v3 = evaluate_proposal_tree(
        base_tree=base_tree,
        current_tree=base_tree,
        proposed_tree=proposed,
        current=instance.accepted_coordinate(),
        bodies=instance.body_store(),
        timestamp=TIMESTAMP,
        rebased=False,
        actor_id="owner",
        candidate_record_tag="playbill-validated-candidate-v3",
    )
    eval_v4 = evaluate_proposal_tree(
        base_tree=base_tree,
        current_tree=base_tree,
        proposed_tree=proposed,
        current=instance.accepted_coordinate(),
        bodies=instance.body_store(),
        timestamp=TIMESTAMP,
        rebased=False,
        actor_id="owner",
        candidate_record_tag="playbill-validated-candidate-v4",
    )
    cand_v3 = eval_v3.candidate
    cand_v4 = eval_v4.candidate
    assert cand_v3 is not None and cand_v4 is not None
    assert cand_v3.tag == "playbill-validated-candidate-v3"
    assert cand_v4.tag == "playbill-validated-candidate-v4"
    # Same edge commitment and exact same union of dependency proof edges.
    assert cand_v4.closure_proof.dependency_edge_root == cand_v3.closure_proof.dependency_edge_root
    v3_edges = [ref for member in cand_v3.members for ref in member.dependency_proof_refs]
    v4_edges = [ref for member in cand_v4.members for ref in member.dependency_proof_refs]
    assert len(v3_edges) > len(v4_edges)
    assert {dependency_proof_order(ref) for ref in v4_edges} == {
        dependency_proof_order(ref) for ref in v3_edges
    }
    assert len(v4_edges) == len({dependency_proof_order(ref) for ref in v4_edges})
    assert all(
        "dependency_proof_refs" not in ev.model_dump(mode="json") for ev in cand_v4.law_evidence
    )
    rec_v3 = build_change_set_record(
        cand_v3, sequence=1, approvals=(), actor_binding=ChangeActorBinding(actor_id="owner")
    )
    rec_v4 = build_change_set_record(
        cand_v4, sequence=1, approvals=(), actor_binding=ChangeActorBinding(actor_id="owner")
    )
    assert rec_v3.tag == "playbill-changeset-v3"
    assert rec_v4.tag == "playbill-changeset-v4"
    assert len(render_change_set(rec_v4)) < len(render_change_set(rec_v3))

    # A v4 candidate carrying a duplicated or mis-owned edge is refused.
    tampered = cand_v4.model_dump(mode="json")
    scope_set = set(tampered["candidate"]["scope"])
    edge = next(
        ref
        for m in tampered["members"]
        for ref in m["dependency_proof_refs"]
        if ref["source_path"] == m["path"]
        and ref["target_path"] in scope_set
        and ref["target_path"] != ref["source_path"]
    )
    target_member = next(m for m in tampered["members"] if m["path"] == edge["target_path"])
    target_member["dependency_proof_refs"] = sorted(
        [*target_member["dependency_proof_refs"], edge],
        key=lambda item: canonical_bytes(item),
    )
    with pytest.raises(ValidationError, match="not owned by"):
        CandidateRecord.model_validate(tampered)


def test_mixed_v3_and_v4_ledger_replays_from_genesis(tmp_path: Path) -> None:
    from cruxible_core.ledger.checkpoints import checkpoint_path
    from cruxible_core.runtime.instance import PlaybillInstance

    instance, _owner = initialize_local(tmp_path)
    base1 = instance.accepted_coordinate()
    tree1 = instance.tree_at(base1.git_oid)
    body1 = instance.store_document_body(b"# Historical v3 doc\n")
    shell1 = DocumentShell(
        identity="document:hist-v3",
        document_kind="design",
        title="Historical v3",
        media_type="text/markdown",
        body_digest=body1.digest,
        authority=DocumentAuthority(required_tier="graph_write"),
        governance_scope=("project:playbill",),
        lifecycle=DocumentLifecycle(revision=1),
    )
    eval_v3 = evaluate_proposal_tree(
        base_tree=tree1,
        current_tree=tree1,
        proposed_tree={**tree1, "documents/hist-v3.json": render_document(shell1)},
        current=base1,
        bodies=instance.body_store(),
        timestamp=TIMESTAMP,
        rebased=False,
        actor_id="owner",
        candidate_record_tag="playbill-validated-candidate-v3",
    )
    assert eval_v3.candidate is not None
    settled_v3 = instance.settle_and_activate(
        base=base1,
        candidate_tree=eval_v3.tree,
        candidate=eval_v3.candidate,
        approvals=(),
        actor_binding=ChangeActorBinding(actor_id="owner"),
        proposal_actor_id="owner",
    )
    assert settled_v3.status == "accepted"

    base2 = instance.accepted_coordinate()
    tree2 = instance.tree_at(base2.git_oid)
    body2 = instance.store_document_body(b"# Current v4 doc\n")
    shell2 = DocumentShell(
        identity="document:curr-v4",
        document_kind="design",
        title="Current v4",
        media_type="text/markdown",
        body_digest=body2.digest,
        authority=DocumentAuthority(required_tier="graph_write"),
        governance_scope=("project:playbill",),
        lifecycle=DocumentLifecycle(revision=1),
    )
    eval_v4 = evaluate_proposal_tree(
        base_tree=tree2,
        current_tree=tree2,
        proposed_tree={**tree2, "documents/curr-v4.json": render_document(shell2)},
        current=base2,
        bodies=instance.body_store(),
        timestamp=TIMESTAMP,
        rebased=False,
        actor_id="owner",
    )
    assert eval_v4.candidate is not None
    settled_v4 = instance.settle_and_activate(
        base=base2,
        candidate_tree=eval_v4.tree,
        candidate=eval_v4.candidate,
        approvals=(),
        actor_binding=ChangeActorBinding(actor_id="owner"),
        proposal_actor_id="owner",
    )
    assert settled_v4.status == "accepted"

    # Drop checkpoint to force complete genesis-to-HEAD replay across v3 + v4.
    checkpoint_path(instance._checkpoint_directory(instance.root)).unlink(missing_ok=True)
    reopened = PlaybillInstance.open(instance.root, trust_root=instance.trust_root)
    history = reopened.accepted_history()
    assert history[-2].record is not None
    assert history[-2].record.tag == "playbill-changeset-v3"
    assert history[-1].record is not None
    assert history[-1].record.tag == "playbill-changeset-v4"
    assert reopened.accepted_coordinate() == instance.accepted_coordinate()


def test_v4_candidate_duplicate_proof_dedup_uses_single_domain_across_subclasses(
    tmp_path: Path,
) -> None:
    """Subclass proofs and str-subclass proof fields cannot bypass v4 duplicate detection."""
    from cruxible_client.contracts.candidates import (
        CandidateMemberLawEvidence,
        CandidateRecord,
        DependencyProofReference,
        candidate_member_evidence_digest,
        render_candidate_record,
    )

    class _ProofSubclass(DependencyProofReference):
        pass

    class _RichProofSubclass(DependencyProofReference):
        note: str = "foo"

    class _StrSubclass(str):
        pass

    instance, _owner = initialize_local(tmp_path)
    base = instance.accepted_coordinate()
    tree = instance.tree_at(base.git_oid)
    body = instance.store_document_body(b"# Proof dedup check\n")
    shell = DocumentShell(
        identity="document:proof-dedup",
        document_kind="design",
        title="Proof dedup",
        media_type="text/markdown",
        body_digest=body.digest,
        authority=DocumentAuthority(required_tier="graph_write"),
        governance_scope=("project:playbill",),
        lifecycle=DocumentLifecycle(revision=1),
    )
    evaluated = evaluate_proposal_tree(
        base_tree=tree,
        current_tree=tree,
        proposed_tree={**tree, "documents/proof-dedup.json": render_document(shell)},
        current=base,
        bodies=instance.body_store(),
        timestamp=TIMESTAMP,
        rebased=False,
        actor_id="owner",
    )
    assert evaluated.candidate is not None
    valid = evaluated.candidate
    assert valid.tag == "playbill-validated-candidate-v4"
    assert CandidateRecord.model_validate_json(render_candidate_record(valid)) == valid

    member = valid.members[0]
    plain_ref = DependencyProofReference(
        source_path=member.path,
        source_artifact_digest="sha256:" + "11" * 32,
        target_path="subjects/example.json",
        target_artifact_digest="sha256:" + "22" * 32,
        pin_role="subject",
    )
    subclass_ref = _ProofSubclass.model_construct(**plain_ref.model_dump())
    rich_dup_ref = _RichProofSubclass(**plain_ref.model_dump(), note="foo")
    str_sub_ref = DependencyProofReference.model_construct(
        tag=plain_ref.tag,
        source_path=_StrSubclass(plain_ref.source_path),
        source_artifact_digest=plain_ref.source_artifact_digest,
        target_path=plain_ref.target_path,
        target_artifact_digest=plain_ref.target_artifact_digest,
        pin_role=plain_ref.pin_role,
    )

    # Extra-field subclass with identical wire fields must fail both member-level
    # and candidate-level deduplication so wire JSON can never emit duplicates.
    with pytest.raises(ValueError, match="sorted and unique"):
        CandidateMemberLawEvidence(
            **{**member.model_dump(), "dependency_proof_refs": (plain_ref, rich_dup_ref)}
        )

    for dup_ref in (subclass_ref, rich_dup_ref, str_sub_ref):
        copied_member = member.model_copy(update={"dependency_proof_refs": (plain_ref, dup_ref)})
        members = (copied_member, *valid.members[1:])
        closure = valid.closure_proof.model_copy(
            update={"member_evidence_digest": candidate_member_evidence_digest(members)}
        )
        with pytest.raises(ValueError, match="duplicate dependency proof reference across members"):
            CandidateRecord(
                tag=valid.tag,
                candidate=valid.candidate,
                candidate_digest=valid.candidate_digest,
                required_tier=valid.required_tier,
                approval_requirements=valid.approval_requirements,
                activation_policy=valid.activation_policy,
                closure_proof=closure,
                members=members,
                law_evidence=valid.law_evidence,
                law_digests=valid.law_digests,
                compiler_digest=valid.compiler_digest,
            )

    # Distinct subclass/str-subclass/extra-field-subclass proofs sort by wire fields
    # (never flipped by extra subclass fields like "note" < "pin_role") and round-trip cleanly.
    distinct_ref = DependencyProofReference.model_construct(
        tag=plain_ref.tag,
        source_path=_StrSubclass(plain_ref.source_path),
        source_artifact_digest=plain_ref.source_artifact_digest,
        target_path="subjects/other.json",
        target_artifact_digest="sha256:" + "33" * 32,
        pin_role="subject",
    )
    rich_distinct_ref = _RichProofSubclass(
        source_path=member.path,
        source_artifact_digest="sha256:" + "11" * 32,
        target_path="subjects/zeta.json",
        target_artifact_digest="sha256:" + "44" * 32,
        pin_role="z_role",
        note="foo",
    )
    with pytest.raises(ValueError, match="sorted and unique"):
        CandidateMemberLawEvidence(
            **{**member.model_dump(), "dependency_proof_refs": (rich_distinct_ref, plain_ref)}
        )

    ordered = tuple(
        sorted(
            (plain_ref, distinct_ref, rich_distinct_ref),
            key=lambda r: (r.pin_role, r.target_path),
        )
    )
    ok_member = CandidateMemberLawEvidence(
        **{**member.model_dump(), "dependency_proof_refs": ordered}
    )
    ok_members = (ok_member, *valid.members[1:])
    ok_closure = valid.closure_proof.model_copy(
        update={"member_evidence_digest": candidate_member_evidence_digest(ok_members)}
    )
    ok_record = CandidateRecord(
        tag=valid.tag,
        candidate=valid.candidate,
        candidate_digest=valid.candidate_digest,
        required_tier=valid.required_tier,
        approval_requirements=valid.approval_requirements,
        activation_policy=valid.activation_policy,
        closure_proof=ok_closure,
        members=ok_members,
        law_evidence=valid.law_evidence,
        law_digests=valid.law_digests,
        compiler_digest=valid.compiler_digest,
    )
    rendered = render_candidate_record(ok_record)
    reparsed = CandidateRecord.model_validate_json(rendered)
    assert render_candidate_record(reparsed) == rendered
    assert reparsed.model_dump(mode="json") == ok_record.model_dump(mode="json")
