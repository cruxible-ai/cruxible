"""Tests for ``playbill-merkle-node-v2`` (Option 10B O(log N) chunked interior hashing).

Covers:
- Canonical preimage layout and domain separation (``playbill-merkle-node-v2``,
  ``playbill-merkle-chunk-v2``, ``playbill-merkle-root-v2``) vs frozen v1.
- Order-independence and seeded random incremental walk crossing the 16 -> 17
  split boundary, 17 -> 16 collapse boundary, and subtree-emptying removals.
- Single-Claim and unsharded-Subject inclusion proof size at scale: strictly
  ``O(log N)`` vs frozen v1's ``O(N)``, with dramatic proof-byte reduction.
- Strictly ``O(log N)`` incremental update cost on large directories.
- Adversarial inclusion proof tampering and v1/v2 cross-domain refusals.
- Frozen v1 compatibility and end-to-end governed compiler upgrade from
  revision 77 (v1) to revision 78 (v2) with genesis-rooted replay and
  verified replay checkpoints.
"""

from __future__ import annotations

import hashlib
import random
from collections.abc import Mapping
from pathlib import Path

import pytest

from cruxible_client.contracts import merkle as merkle_mod
from cruxible_client.contracts.canonical import (
    SemanticMerkleRoot,
    canonical_bytes,
    semantic_projection,
)
from cruxible_client.contracts.errors import CanonicalEncodingError, MerkleIntegrityError
from cruxible_client.contracts.merkle import (
    EMPTY_MERKLE_ROOT,
    EMPTY_MERKLE_V2_ROOT,
    MANIFEST_MERKLE_DOMAINS,
    MANIFEST_MERKLE_V2_DOMAINS,
    MERKLE_CHUNK_V2_DOMAIN,
    MERKLE_LEAF_DOMAIN,
    MERKLE_NODE_V2_DOMAIN,
    MERKLE_PROOF_V1_TAG,
    MERKLE_PROOF_V2_TAG,
    MERKLE_ROOT_V2_DOMAIN,
    MERKLE_V2_CHUNK_FANOUT,
    MerkleChunkProofStep,
    MerkleDirectoryProofStep,
    MerkleInclusionProof,
    build_merkle_inclusion_proof,
    build_merkle_manifest,
    build_merkle_manifest_v2,
    merkle_manifest_root,
    merkle_manifest_v2_root,
    update_merkle_manifest,
    verify_merkle_inclusion_proof,
    verify_merkle_manifest,
    verify_merkle_manifest_v2,
    verify_merkle_nodes_v2,
)
from cruxible_core.compiler.compiler import (
    COMPILER_REVISION_77,
    CURRENT_COMPILER,
    admits_revision_78,
    merkle_domains_for_compiler,
    merkle_domains_for_generation,
)
from cruxible_core.ledger.bootstrap import genesis_semantic_root, verify_genesis
from cruxible_core.ledger.checkpoints import checkpoint_body, checkpoint_path, write_checkpoint
from cruxible_core.proposals.settlement import ChangeSetRecord
from cruxible_core.runtime.instance import PlaybillInstance
from cruxible_core.service.authoring.documents import (
    AcceptedCoordinate,
    service_activate_playbill_proposal,
    service_propose_compiler_upgrade,
    service_submit_playbill_approval,
)
from tests.core_support._write_support import KIND, seed_write_surface
from tests.test_floor.test_floor_index import _set, _write
from tests.test_ledger.test_activation import TIMESTAMP, _sign

PROPERTY_SEED = 20261212


def _digest(domain: str, payload: Mapping[str, object]) -> str:
    return hashlib.sha256(canonical_bytes({"tag": domain, **payload})).hexdigest()


def _nibble_key(segment: str) -> str:
    return hashlib.sha256(segment.encode("utf-8")).hexdigest()


def test_v2_empty_and_small_directory_preimages_are_domain_separated_from_v1() -> None:
    empty_v2 = build_merkle_manifest_v2({})
    assert empty_v2.root == EMPTY_MERKLE_V2_ROOT
    assert empty_v2.root != EMPTY_MERKLE_ROOT
    empty_node = _digest(MERKLE_NODE_V2_DOMAIN, {"entries": []})
    assert empty_v2.root == SemanticMerkleRoot(_digest(MERKLE_ROOT_V2_DOMAIN, {"node": empty_node}))
    verify_merkle_nodes_v2(empty_v2.nodes, claimed_root=empty_v2.root.tagged)

    members = {"a/b.json": "11" * 32, "a/c.json": "22" * 32}
    v1 = build_merkle_manifest(members)
    v2 = build_merkle_manifest_v2(members)
    assert v1.root != v2.root

    leaf_b = _digest(MERKLE_LEAF_DOMAIN, {"path": "a/b.json", "member_digest": "11" * 32})
    leaf_c = _digest(MERKLE_LEAF_DOMAIN, {"path": "a/c.json", "member_digest": "22" * 32})
    dir_a = _digest(MERKLE_NODE_V2_DOMAIN, {"entries": [["b.json", leaf_b], ["c.json", leaf_c]]})
    root_node = _digest(MERKLE_NODE_V2_DOMAIN, {"entries": [["a", dir_a]]})
    expected_root = SemanticMerkleRoot(_digest(MERKLE_ROOT_V2_DOMAIN, {"node": root_node}))
    assert v2.node("a").digest.value == dir_a
    assert v2.root == expected_root
    verify_merkle_manifest_v2(members, claimed_root=expected_root.tagged)

    # Cross-version verification refuses cleanly!
    with pytest.raises(MerkleIntegrityError):
        verify_merkle_manifest(members, claimed_root=v2.root.tagged)
    with pytest.raises(MerkleIntegrityError):
        verify_merkle_manifest_v2(members, claimed_root=v1.root.tagged)


def test_v2_branch_chunk_preimage_splits_over_16_entries_deterministically() -> None:
    members = {f"subjects/item/item-{i:04d}.json": f"{i:064x}" for i in range(40)}
    shuffled = dict(reversed(list(members.items())))
    left = build_merkle_manifest_v2(members)
    right = build_merkle_manifest_v2(shuffled)
    assert left.root == right.root
    assert left.nodes == right.nodes
    verify_merkle_nodes_v2(left.nodes, claimed_root=left.root.tagged)

    # Recompute directory digest from scratch using documented 16-way nibble chunking.
    leaf_digests = [
        (
            f"item-{i:04d}.json",
            _digest(
                MERKLE_LEAF_DOMAIN,
                {"path": f"subjects/item/item-{i:04d}.json", "member_digest": f"{i:064x}"},
            ),
        )
        for i in range(40)
    ]

    def _ref_chunk(entries: list[tuple[str, str]], depth: int) -> str:
        tag = MERKLE_NODE_V2_DOMAIN if depth == 0 else MERKLE_CHUNK_V2_DOMAIN
        if len(entries) <= MERKLE_V2_CHUNK_FANOUT:
            ordered = sorted(entries, key=lambda kv: kv[0].encode("utf-8"))
            return _digest(tag, {"entries": [[k, v] for k, v in ordered]})
        buckets: dict[str, list[tuple[str, str]]] = {}
        for seg, dig in entries:
            buckets.setdefault(_nibble_key(seg)[depth], []).append((seg, dig))
        branches = [[nib, _ref_chunk(buckets[nib], depth + 1)] for nib in sorted(buckets)]
        return _digest(tag, {"branches": branches})

    assert left.node("subjects/item").digest.value == _ref_chunk(leaf_digests, 0)


def test_v2_seeded_walk_matches_cold_builds_across_splits_collapses_and_prunes() -> None:
    rng = random.Random(PROPERTY_SEED)
    members: dict[str, str] = {}
    tree = build_merkle_manifest_v2(members)
    saw_split = False
    saw_collapse = False
    saw_prune = False
    max_shard_count = 0

    for step in range(300):
        updates: dict[str, str] = {}
        removals: set[str] = set()
        # Bias early steps toward growth (> 16 in one shard) and later steps toward shrinks (<= 16).
        remove_prob = 0.2 if step < 120 else (0.75 if step < 210 else 0.4)
        for _ in range(rng.randrange(1, 5)):
            if members and rng.random() < remove_prob:
                path = rng.choice(sorted(members))
                if path not in updates:
                    removals.add(path)
            else:
                if rng.random() < 0.7:
                    path = f"claims/ab/CLM-{rng.randrange(48):04d}.json"
                else:
                    path = f"subjects/item/s-{rng.randrange(24):03d}.json"
                if path not in removals:
                    updates[path] = f"{rng.randrange(1 << 64):016x}" * 4

        prev_ab = sum(1 for p in members if p.startswith("claims/ab/"))
        before_nodes = set(tree.nodes)
        tree = update_merkle_manifest(tree, updated=updates, removed=sorted(removals))
        for path in removals:
            members.pop(path)
        members.update(updates)

        cur_ab = sum(1 for p in members if p.startswith("claims/ab/"))
        max_shard_count = max(max_shard_count, cur_ab)
        if prev_ab <= MERKLE_V2_CHUNK_FANOUT < cur_ab:
            saw_split = True
        if cur_ab <= MERKLE_V2_CHUNK_FANOUT < prev_ab:
            saw_collapse = True
        if before_nodes - set(tree.nodes) - removals:
            saw_prune = True

        rebuilt = build_merkle_manifest_v2(members)
        assert tree.root == rebuilt.root
        assert tree.members() == dict(sorted(members.items()))
        verify_merkle_nodes_v2(tree.nodes, claimed_root=tree.root.tagged)
        if members:
            sample_path = sorted(members)[step % len(members)]
            proof = build_merkle_inclusion_proof(tree, sample_path)
            assert proof.tag == MERKLE_PROOF_V2_TAG
            verify_merkle_inclusion_proof(proof, claimed_root=tree.root.tagged)

    assert max_shard_count > MERKLE_V2_CHUNK_FANOUT
    assert saw_split, "walk must cross 16 -> 17 chunk split"
    assert saw_collapse, "walk must cross 17 -> 16 chunk collapse"
    assert saw_prune, "walk must prune emptied directories"


@pytest.mark.parametrize(
    "dir_prefix",
    [
        "claims/ab",
        "subjects/bench.item",
    ],
)
def test_v2_inclusion_proof_size_is_logarithmic_vs_v1_linear_fanout(dir_prefix: str) -> None:
    """Single-member proof size in both claims/{ab}/ and subjects/{kind}/ is O(log N)."""
    small_n = 256
    large_n = 4096
    small_members = {f"{dir_prefix}/m-{i:06d}.json": f"{i + 1:064x}" for i in range(small_n)}
    large_members = {f"{dir_prefix}/m-{i:06d}.json": f"{i + 1:064x}" for i in range(large_n)}

    target = f"{dir_prefix}/m-000123.json"
    v1_large = build_merkle_manifest(large_members)
    v2_small = build_merkle_manifest_v2(small_members)
    v2_large = build_merkle_manifest_v2(large_members)

    proof_v1_large = build_merkle_inclusion_proof(v1_large, target)
    proof_v2_small = build_merkle_inclusion_proof(v2_small, target)
    proof_v2_large = build_merkle_inclusion_proof(v2_large, target)

    # Both frozen v1 verifier and v2 verifier accept their own proofs cleanly.
    verify_merkle_inclusion_proof(proof_v1_large, claimed_root=v1_large.root.tagged)
    verify_merkle_inclusion_proof(proof_v2_small, claimed_root=v2_small.root.tagged)
    verify_merkle_inclusion_proof(proof_v2_large, claimed_root=v2_large.root.tagged)

    # v1 scales linearly (4,095 siblings in the directory), while v2 stays O(log_16 N).
    assert proof_v1_large.tag == MERKLE_PROOF_V1_TAG
    assert proof_v2_large.tag == MERKLE_PROOF_V2_TAG
    assert proof_v1_large.sibling_count() >= large_n - 1
    assert proof_v2_large.sibling_count() < 80
    assert proof_v2_large.canonical_size_bytes() * 30 < proof_v1_large.canonical_size_bytes()

    # 16x growth in directory size adds ~1 chunk hop (< 2.5x proof bytes, never 16x!).
    assert proof_v2_large.canonical_size_bytes() < proof_v2_small.canonical_size_bytes() * 2.5


def test_v2_incremental_update_does_o_log_n_chunk_hashes_on_large_directory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Single-leaf insert/update/delete in a 2,048-entry directory hashes only O(log N) chunks."""
    n = 2048
    members = {f"claims/ab/CLM-{i:06d}.json": f"{i + 1:064x}" for i in range(n)}
    tree = build_merkle_manifest_v2(members)

    hash_calls = 0
    orig_list_digest = merkle_mod.canonical_list_digest

    def _counting_digest(domain: str, field: str, items: object) -> str:
        nonlocal hash_calls
        hash_calls += 1
        return orig_list_digest(domain, field, items)  # type: ignore[arg-type]

    monkeypatch.setattr(merkle_mod, "canonical_list_digest", _counting_digest)

    # 1. Update one existing leaf -> touches root + claims + claims/ab (~3-4 chunk levels)
    updated = update_merkle_manifest(tree, updated={"claims/ab/CLM-000000.json": "aa" * 32})
    assert hash_calls <= 10, f"expected O(log N) chunk hashes, got {hash_calls}"
    assert (
        updated.root
        == build_merkle_manifest_v2({**members, "claims/ab/CLM-000000.json": "aa" * 32}).root
    )

    # 2. Insert a new leaf at lexicographic index 0 -> STILL O(log N) chunk hashes!
    hash_calls = 0
    inserted = update_merkle_manifest(tree, updated={"claims/ab/CLM-000000-aaa.json": "bb" * 32})
    assert hash_calls <= 12, f"expected O(log N) chunk hashes on insert, got {hash_calls}"
    assert (
        inserted.root
        == build_merkle_manifest_v2({**members, "claims/ab/CLM-000000-aaa.json": "bb" * 32}).root
    )

    # 3. Delete one leaf -> STILL O(log N) chunk hashes!
    hash_calls = 0
    deleted = update_merkle_manifest(tree, removed=["claims/ab/CLM-000000.json"])
    assert hash_calls <= 12, f"expected O(log N) chunk hashes on delete, got {hash_calls}"
    expected_del = {k: v for k, v in members.items() if k != "claims/ab/CLM-000000.json"}
    assert deleted.root == build_merkle_manifest_v2(expected_del).root


def test_v2_incremental_update_stays_o_log_n_without_global_cache_or_chunk_enumeration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Persistent folded index on ``_NodeRow`` eliminates O(N) enumeration with empty caches."""
    assert not hasattr(merkle_mod, "_V2_INTERIOR_FOLDED")

    def _measure(size: int) -> tuple[int, int]:
        members = {f"claims/ab/CLM-{i:06d}.json": f"{i + 1:064x}" for i in range(size)}
        tree = build_merkle_manifest_v2(members)

        # Clear every process-global interior cache before measuring updates.
        with merkle_mod._INTERIOR_LOCK:
            merkle_mod._INTERIOR_LISTINGS.clear()
            merkle_mod._INTERIOR_ENTRIES = 0

        enumerations = 0
        hash_calls = 0
        orig_collect = merkle_mod._collect_chunk_entries
        orig_digest = merkle_mod.canonical_list_digest

        def _counting_collect(node: object) -> list[tuple[str, str]]:
            nonlocal enumerations
            out = orig_collect(node)  # type: ignore[arg-type]
            enumerations += len(out)
            return out

        def _counting_digest(domain: str, field: str, items: object) -> str:
            nonlocal hash_calls
            hash_calls += 1
            return orig_digest(domain, field, items)  # type: ignore[arg-type]

        with monkeypatch.context() as patch:
            patch.setattr(merkle_mod, "_collect_chunk_entries", _counting_collect)
            patch.setattr(merkle_mod, "canonical_list_digest", _counting_digest)

            t1 = update_merkle_manifest(tree, updated={"claims/ab/CLM-000000.json": "aa" * 32})
            t2 = update_merkle_manifest(t1, updated={"claims/ab/CLM-999999.json": "bb" * 32})
            t3 = update_merkle_manifest(t2, removed=["claims/ab/CLM-999999.json"])
            with pytest.raises(CanonicalEncodingError):
                update_merkle_manifest(t3, updated={"claims/ab/clm-000000.json": "cc" * 32})

        assert t3.root == t1.root
        return enumerations, hash_calls

    small_enum, small_hashes = _measure(32)
    large_enum, large_hashes = _measure(512)
    assert small_enum == 0
    assert large_enum == 0
    assert large_hashes <= small_hashes + 8


def test_v2_inclusion_proof_refuses_tampering_and_cross_domain_confusion() -> None:
    members = {f"claims/ab/CLM-{i:04d}.json": f"{i + 1:064x}" for i in range(64)}
    v1 = build_merkle_manifest(members)
    v2 = build_merkle_manifest_v2(members)
    target = "claims/ab/CLM-0010.json"
    proof = build_merkle_inclusion_proof(v2, target)
    verify_merkle_inclusion_proof(proof, claimed_root=v2.root.tagged)

    # 1. Wrong claimed root (e.g., v1 root)
    with pytest.raises(MerkleIntegrityError):
        verify_merkle_inclusion_proof(proof, claimed_root=v1.root.tagged)

    # 2. Wrong domain family
    with pytest.raises(MerkleIntegrityError):
        verify_merkle_inclusion_proof(proof, domains=MANIFEST_MERKLE_DOMAINS)

    # 3. Tampered member digest
    bad_member = MerkleInclusionProof(
        tag=proof.tag,
        path=proof.path,
        member_digest="ff" * 32,
        root=proof.root,
        steps=proof.steps,
    )
    with pytest.raises(MerkleIntegrityError):
        verify_merkle_inclusion_proof(bad_member)

    # 4. Tampered sibling digest in first directory step
    first_step = proof.steps[0]
    first_chunk = first_step.chunk_steps[0]
    assert first_chunk.siblings
    bad_sibs = ((first_chunk.siblings[0][0], "ff" * 32), *first_chunk.siblings[1:])
    bad_steps = (
        MerkleDirectoryProofStep(
            prefix=first_step.prefix,
            segment=first_step.segment,
            chunk_steps=(
                MerkleChunkProofStep(
                    kind=first_chunk.kind, depth=first_chunk.depth, siblings=bad_sibs
                ),
                *first_step.chunk_steps[1:],
            ),
        ),
        *proof.steps[1:],
    )
    with pytest.raises(MerkleIntegrityError):
        verify_merkle_inclusion_proof(
            MerkleInclusionProof(
                tag=proof.tag,
                path=proof.path,
                member_digest=proof.member_digest,
                root=proof.root,
                steps=bad_steps,
            )
        )

    # 5. Case-fold collision refusal in v2 update
    with pytest.raises(CanonicalEncodingError):
        update_merkle_manifest(v2, updated={"claims/ab/clm-0010.json": "aa" * 32})


def test_governed_upgrade_from_rev77_v1_to_rev78_v2_replays_from_genesis_and_checkpoint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Rev 77 commits v1 roots; upgrading to Rev 78 switches to v2 while v1 history replays."""
    assert not admits_revision_78(COMPILER_REVISION_77)
    assert admits_revision_78(CURRENT_COMPILER)
    assert merkle_domains_for_compiler(COMPILER_REVISION_77) == MANIFEST_MERKLE_DOMAINS
    assert merkle_domains_for_compiler(CURRENT_COMPILER) == MANIFEST_MERKLE_V2_DOMAINS

    # 1. Seed a Rev 77 instance (frozen v1 Merkle).
    with monkeypatch.context() as patch:
        patch.setattr(
            "cruxible_core.runtime.instance.current_compiler_coordinate",
            lambda: COMPILER_REVISION_77,
        )
        instance, owner = seed_write_surface(tmp_path)

    assert instance.accepted_coordinate().compiler == COMPILER_REVISION_77
    _write(instance, _set(f"{KIND}/wi-v1", "title", "written-under-rev77"))
    gen_v1 = instance.accepted_history()[-1]
    rec_v1 = gen_v1.record
    assert isinstance(rec_v1, ChangeSetRecord)
    tree_v1 = semantic_projection(instance.tree_at(gen_v1.oid))
    assert rec_v1.candidate.candidate_manifest_root == merkle_manifest_root(tree_v1).tagged
    assert rec_v1.candidate.candidate_manifest_root != merkle_manifest_v2_root(tree_v1).tagged

    # 2. Governed compiler upgrade from Rev 77 -> Rev 78 (merkle-node-v2).
    inspection = service_propose_compiler_upgrade(
        instance,
        target=CURRENT_COMPILER,
        actor_id="owner",
        proposal_name="upgrade-to-merkle-v2",
        timestamp=TIMESTAMP,
        base=AcceptedCoordinate.from_internal(instance.accepted_coordinate()),
    )
    cand = inspection.proposal.candidate
    assert cand is not None
    proposal_id = inspection.proposal.admission.proposal_id
    sig = _sign(owner, cand.candidate_digest, cand.candidate.parent_semantic_root)
    service_submit_playbill_approval(
        instance,
        proposal_id=proposal_id,
        attestation=sig.attestation,
        authenticated_submitter=owner.principal.principal_id,
    )
    receipt = service_activate_playbill_proposal(
        instance,
        proposal_id=proposal_id,
        activated_by="owner",
    )
    assert receipt.status == "accepted"
    assert instance.accepted_coordinate().compiler == CURRENT_COMPILER

    # 3. Subsequent writes under Rev 78 commit playbill-merkle-node-v2 roots!
    _write(instance, _set(f"{KIND}/wi-v2", "title", "written-under-rev78"))
    gen_v2 = instance.accepted_history()[-1]
    rec_v2 = gen_v2.record
    assert isinstance(rec_v2, ChangeSetRecord)
    tree_v2 = semantic_projection(instance.tree_at(gen_v2.oid))
    assert rec_v2.candidate.candidate_manifest_root == merkle_manifest_v2_root(tree_v2).tagged
    assert rec_v2.candidate.candidate_manifest_root != merkle_manifest_root(tree_v2).tagged

    # 4. Genesis-rooted replay (no checkpoint) verifies BOTH v1 prefix and v2 suffix!
    ckpt_dir = instance._checkpoint_directory(instance.root)
    checkpoint_path(ckpt_dir).unlink(missing_ok=True)
    reopened_genesis = PlaybillInstance.open(instance.root, trust_root=instance.trust_root)
    assert reopened_genesis.accepted_coordinate() == instance.accepted_coordinate()

    # 5. Checkpoint at head verifies v2 root and reopens cleanly!
    head = reopened_genesis.accepted_history()[-1]
    parent_gen = reopened_genesis.accepted_history()[-2]
    body = checkpoint_body(
        instance_id=reopened_genesis.descriptor.instance_id,
        object_format=reopened_genesis.descriptor.git_object_format,
        compiler=reopened_genesis.accepted_coordinate().compiler,
        genesis=reopened_genesis.descriptor.genesis,
        sequence=head.sequence,
        git_oid=head.oid,
        semantic_root=head.semantic_root.tagged,
        generation_root=head.generation_root.tagged,
        parent_generation_root=parent_gen.generation_root.tagged,
        tree=reopened_genesis.tree_at(head.oid),
    )
    assert body.merkle_root == rec_v2.candidate.candidate_manifest_root
    write_checkpoint(ckpt_dir, body, written_at="2026-12-12T00:00:00.000000Z")
    reopened_ckpt = PlaybillInstance.open(instance.root, trust_root=instance.trust_root)
    assert reopened_ckpt.accepted_coordinate() == instance.accepted_coordinate()


def test_rev78_pins_genesis_to_merkle_v1_and_transitions_to_v2_at_gen1(
    tmp_path: Path,
) -> None:
    """Option A: gen 0 (genesis) stays pinned to Merkle v1 across compiler revisions;
    gen 1+ under compiler revision 78 transitions cleanly to playbill-merkle-node-v2."""
    from cruxible_core.ledger.bootstrap import bootstrap_root
    from cruxible_core.ledger.semantic_root import compute_semantic_root
    from tests.core_support._support import initialize_local

    # Domain selection explicitly pins sequence=0 to v1 across both rev 77 and rev 78.
    assert (
        merkle_domains_for_generation(COMPILER_REVISION_77, sequence=0) == MANIFEST_MERKLE_DOMAINS
    )
    assert merkle_domains_for_generation(CURRENT_COMPILER, sequence=0) == MANIFEST_MERKLE_DOMAINS
    assert (
        merkle_domains_for_generation(COMPILER_REVISION_77, sequence=1) == MANIFEST_MERKLE_DOMAINS
    )
    assert merkle_domains_for_generation(CURRENT_COMPILER, sequence=1) == MANIFEST_MERKLE_V2_DOMAINS
    with pytest.raises(ValueError, match="non-negative"):
        merkle_domains_for_generation(CURRENT_COMPILER, sequence=-1)

    # 1. Fresh instance initialized directly on Rev 78 (CURRENT_COMPILER).
    #    Creation records gen 0 (genesis, pinned to Merkle v1) and gen 1 (base kit, Merkle v2).
    instance, _owner = initialize_local(tmp_path)
    assert instance.accepted_coordinate().compiler == CURRENT_COMPILER
    history_init = instance.accepted_history()
    assert len(history_init) >= 2
    gen0 = history_init[0]
    assert gen0.sequence == 0
    gen1 = history_init[1]
    assert gen1.sequence == 1
    gen1_rec = gen1.record
    assert isinstance(gen1_rec, ChangeSetRecord)
    projected_gen1 = semantic_projection(instance.tree_at(gen1.oid))
    assert (
        gen1_rec.candidate.candidate_manifest_root == merkle_manifest_v2_root(projected_gen1).tagged
    )
    assert gen1_rec.candidate.candidate_manifest_root != merkle_manifest_root(projected_gen1).tagged

    genesis_tree = instance.tree_at(gen0.oid)
    projected_gen0 = semantic_projection(genesis_tree)
    v1_gen0_root = merkle_manifest_root(projected_gen0, domains=MANIFEST_MERKLE_DOMAINS).tagged
    v2_gen0_root = merkle_manifest_v2_root(projected_gen0).tagged
    assert v1_gen0_root != v2_gen0_root

    # Genesis semantic_root uses Merkle v1 explicitly and verifies identically.
    parent = bootstrap_root(
        instance_id=instance.descriptor.instance_id,
        daemon_public_key=instance.trust_root.daemon_public_key,
    )
    changeset_digest, expected_semantic = genesis_semantic_root(genesis_tree, parent=parent)
    expected_v1_semantic = compute_semantic_root(
        manifest_root=v1_gen0_root,
        changeset_digest=changeset_digest.tagged,
        approval_digests=(),
        parent=parent,
    )
    expected_v2_semantic = compute_semantic_root(
        manifest_root=v2_gen0_root,
        changeset_digest=changeset_digest.tagged,
        approval_digests=(),
        parent=parent,
    )
    assert expected_semantic == expected_v1_semantic
    assert expected_semantic != expected_v2_semantic
    assert gen0.semantic_root == expected_v1_semantic

    verified_gen0 = verify_genesis(instance._ledger, gen0.oid, trust_root=instance.trust_root)
    assert verified_gen0.semantic_root == expected_v1_semantic
    assert verified_gen0.generation_root == gen0.generation_root

    # Cold genesis-rooted recovery of the fresh Rev 78 instance verifies gen 0 (v1) -> gen 1 (v2).
    init_ckpt_dir = instance._checkpoint_directory(instance.root)
    checkpoint_path(init_ckpt_dir).unlink(missing_ok=True)
    reopened_init = PlaybillInstance.open(instance.root, trust_root=instance.trust_root)
    assert reopened_init.accepted_coordinate() == instance.accepted_coordinate()
    assert reopened_init.accepted_history()[0].semantic_root == expected_v1_semantic
    assert reopened_init.accepted_history()[0].generation_root == gen0.generation_root

    # Checkpoint summary at gen 1 commits to the v2 manifest root.
    gen1_ckpt = checkpoint_body(
        instance_id=instance.descriptor.instance_id,
        object_format=instance.descriptor.git_object_format,
        compiler=CURRENT_COMPILER,
        genesis=instance.descriptor.genesis,
        sequence=1,
        git_oid=gen1.oid,
        semantic_root=gen1.semantic_root.tagged,
        generation_root=gen1.generation_root.tagged,
        parent_generation_root=gen0.generation_root.tagged,
        tree=instance.tree_at(gen1.oid),
    )
    assert gen1_ckpt.merkle_root == gen1_rec.candidate.candidate_manifest_root

    # 2. Seed vocabulary + two accepted generations directly on Rev 78: gen 1+ use Merkle v2,
    #    while gen 0's v1 semantic_root and generation_root remain unchanged.
    transition_dir = tmp_path / "transition"
    transition_dir.mkdir()
    seeded, _seeded_owner = seed_write_surface(transition_dir)
    assert seeded.accepted_coordinate().compiler == CURRENT_COMPILER
    _write(seeded, _set(f"{KIND}/wi-gen1", "title", "first-under-rev78"))
    _write(seeded, _set(f"{KIND}/wi-gen2", "title", "second-under-rev78"))
    hist = seeded.accepted_history()
    assert len(hist) >= 3
    seeded_gen0 = hist[0]
    seeded_gen0_tree = semantic_projection(seeded.tree_at(seeded_gen0.oid))
    seeded_parent = bootstrap_root(
        instance_id=seeded.descriptor.instance_id,
        daemon_public_key=seeded.trust_root.daemon_public_key,
    )
    assert (
        seeded_gen0.semantic_root
        == genesis_semantic_root(seeded_gen0_tree, parent=seeded_parent)[1]
    )

    for gen in hist[1:]:
        rec = gen.record
        assert isinstance(rec, ChangeSetRecord)
        proj = semantic_projection(seeded.tree_at(gen.oid))
        assert rec.candidate.candidate_manifest_root == merkle_manifest_v2_root(proj).tagged
        assert rec.candidate.candidate_manifest_root != merkle_manifest_root(proj).tagged

    # 3. Cold genesis-rooted recovery replays gen 0 (v1) -> gen 1+ (v2) with identical coordinates.
    ckpt_dir = seeded._checkpoint_directory(seeded.root)
    checkpoint_path(ckpt_dir).unlink(missing_ok=True)
    cold = PlaybillInstance.open(seeded.root, trust_root=seeded.trust_root)
    assert cold.accepted_coordinate() == seeded.accepted_coordinate()
    assert cold.accepted_history()[0].semantic_root == seeded_gen0.semantic_root
    assert cold.accepted_history()[0].generation_root == seeded_gen0.generation_root

    # 4. Verified replay checkpoint at head reproduces v2 root and reopens cleanly.
    head = cold.accepted_history()[-1]
    prev = cold.accepted_history()[-2]
    head_rec = head.record
    assert isinstance(head_rec, ChangeSetRecord)
    head_ckpt = checkpoint_body(
        instance_id=cold.descriptor.instance_id,
        object_format=cold.descriptor.git_object_format,
        compiler=cold.accepted_coordinate().compiler,
        genesis=cold.descriptor.genesis,
        sequence=head.sequence,
        git_oid=head.oid,
        semantic_root=head.semantic_root.tagged,
        generation_root=head.generation_root.tagged,
        parent_generation_root=prev.generation_root.tagged,
        tree=cold.tree_at(head.oid),
    )
    assert head_ckpt.merkle_root == head_rec.candidate.candidate_manifest_root
    write_checkpoint(ckpt_dir, head_ckpt, written_at="2026-12-12T00:00:00.000000Z")
    warm = PlaybillInstance.open(seeded.root, trust_root=seeded.trust_root)
    assert warm.accepted_coordinate() == seeded.accepted_coordinate()
