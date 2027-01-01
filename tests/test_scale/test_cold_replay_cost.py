"""Cold replay should pay for changed members and consulted dependencies only."""

from collections import Counter
from dataclasses import replace

from cruxible_client.contracts import candidates
from cruxible_client.contracts.claim_types import claim_type_path, render_claim_type
from cruxible_client.contracts.claims import claim_path, render_claim
from cruxible_client.contracts.persistent import PersistentMap
from cruxible_client.contracts.subjects import render_subject, subject_path
from cruxible_core.claims import closure
from cruxible_core.derived.derived_rows import CanonicalRowMutation, CanonicalRows, PathBuckets
from cruxible_core.proposals.proposals import (
    EvaluatedTreeState,
    SnapshotTree,
    advance_tree_members,
    advance_tree_state,
    build_tree_state,
)
from tests.test_claims.test_claim_policy_value_demand import _make_claim
from tests.test_claims.test_claims import _claim_type, _subject
from tests.test_claims.test_incremental_closure import _assert_same_index


def _claims(count: int) -> dict[str, bytes]:
    subject = _subject()
    claim_type = _claim_type()
    tree = {
        subject_path(subject.subject_kind, subject.subject_id): render_subject(subject),
        claim_type_path(claim_type.predicate): render_claim_type(claim_type),
    }
    for i in range(count):
        claim = _make_claim(i)
        tree[claim_path(claim.identity.name)] = render_claim(claim)
    return tree


def test_descriptor_resolves_its_claim_type_without_listing_the_catalog():
    from cruxible_client.contracts.claims import _resolved_referent
    from cruxible_client.contracts.semantic import SemanticAddress
    from cruxible_core.proposals.proposals import _resolved_artifacts

    tree = SnapshotTree(_claims(1))
    state = build_tree_state(tree, by_name=True)
    owners = _resolved_artifacts(tree, state.dependencies, state.references)
    target = _claim_type()
    address = SemanticAddress.whole_artifact(claim_type_path(target.predicate))
    owner = owners.claim_types[target.identity.qualified]
    expected = _resolved_referent(address, {}, {owner.path: owner}, descriptor=True)
    assert expected is not None

    def unexpected():
        raise AssertionError("descriptor enumerated all ClaimTypes")

    from cruxible_core.indexes.evaluated_state import SelectedRows

    selected = SelectedRows(owners.claim_types.__getitem__, unexpected)
    assert _resolved_referent(address, owners.subjects, selected, descriptor=True) == expected


def test_owner_probe_for_a_different_family_never_decodes_the_row(monkeypatch):
    """Each citation can probe a non-Provider executable in the Provider view."""
    from cruxible_core.proposals.proposals import _resolved_artifacts

    tree = SnapshotTree(_claims(1))
    state = build_tree_state(tree, by_name=True)
    owners = _resolved_artifacts(tree, state.dependencies, state.references)
    key = _claim_type().identity.qualified
    assert key in state.dependencies.paths_by_identity

    def unexpected(*args):
        raise AssertionError("a wrong-family probe decoded an unrelated artifact")

    with monkeypatch.context() as patch:
        patch.setattr(CanonicalRows, "__getitem__", unexpected)
        for _ in range(10):
            assert owners.providers.get(key) is None
    assert owners.claim_types[key].claim_type == _claim_type()


def test_one_more_pin_never_decodes_or_copies_the_other_sources(monkeypatch):
    """Every Claim shares a Subject and ClaimType, including the new one."""
    measurements = []
    for size in (10, 100):
        parent = SnapshotTree(_claims(size))
        state = build_tree_state(parent, by_name=True)
        change = parent.fork()
        claim = _make_claim(size)
        change[claim_path(claim.identity.name)] = render_claim(claim)
        successor = change.snapshot()
        counts = Counter()

        def count_reads(cls):
            original = cls.__getitem__

            def read(self, key):
                counts[cls.__name__] += 1
                result = original(self, key)
                if cls is PathBuckets:
                    counts["bucket members"] += len(result)
                return result

            return read

        def normalize(paths):
            counts["paths"] += len(paths)
            return normalize_paths(paths)

        normalize_paths = closure.normalize_manifest_paths
        with monkeypatch.context() as patch:
            for cls in (CanonicalRows, CanonicalRowMutation, PathBuckets):
                patch.setattr(cls, "__getitem__", count_reads(cls))
            patch.setattr(closure, "normalize_manifest_paths", normalize)
            patch.setattr(candidates, "normalize_manifest_paths", normalize)
            advanced = advance_tree_members(state, previous_tree=parent, tree=successor)
            updated = advance_tree_state(state, tree=successor, advanced=advanced)
        measurements.append(counts)
        oracle = build_tree_state(successor, by_name=True)
        assert updated.merkle == oracle.merkle
        assert updated.claim_subjects == oracle.claim_subjects
        _assert_same_index(updated.dependencies, oracle.dependencies)
        _assert_same_index(state.dependencies, closure.build_dependency_index(parent, by_name=True))
    assert measurements[0]["paths"] > 0
    assert measurements[0] == measurements[1]


def test_external_replay_is_delta_only_and_reproduces_the_full_candidate(tmp_path, monkeypatch):
    """Replay the same signed Claim change with two sizes of unrelated live state."""
    from cruxible_core.compiler.compiler import INSTALLED_COMPILERS, merkle_domains_for_compiler
    from cruxible_core.ledger.recovery import candidate_from_change_set_record
    from cruxible_core.proposals import proposals
    from cruxible_core.proposals.settlement import parse_change_set_record
    from tests.core_support import _adoption_fixture as adoption

    fixture = adoption.build_fixture(tmp_path, adoption.MINIATURE)
    instance = fixture.instance
    ledger = instance._ledger
    before, after = ledger.main_history()[-2:]
    original = ledger.read_tree(before)
    successor = ledger.read_tree(after)
    path = f"changesets/cs-{fixture.head_sequence:020d}.json"
    record = parse_change_set_record(successor[path], path=path)
    basis = record.law_evidence[0].evaluation_coordinate
    coordinate = instance.accepted_coordinate().model_copy(
        update={
            "git_oid": before,
            "semantic_root": basis.semantic_root,
            "generation_root": basis.generation_root,
        }
    )
    delta = {p: b for p, b in successor.items() if original.get(p) != b}
    assert not (original.keys() - successor.keys())

    def evaluate(parent, child, compiler, *, state=None):
        return proposals.evaluate_proposal_tree(
            base_tree=parent,
            current_tree=parent,
            proposed_tree=child,
            current=coordinate.model_copy(update={"compiler": compiler}),
            bodies=instance.body_store(),
            timestamp=record.candidate.timestamp,
            rebased=False,
            actor_id=record.actor_binding.actor_id,
            replaying_accepted=True,
            parent_state=state,
        )

    def unexpected(*args, **kwargs):
        raise AssertionError("a replay delta enumerated the parent or the dependency table")

    read = CanonicalRows.__getitem__
    normalize_paths = closure.normalize_manifest_paths
    measurements = []
    for size in (0, 10, 100):
        data = original.copy()
        if size:
            data.update(_claims(size))
            for i in range(100, 100 + size):
                claim_type = adoption._claim_type(i)
                data[claim_type_path(claim_type.predicate)] = render_claim_type(claim_type)
                subject = adoption._subject(i)
                data[subject_path(subject.subject_kind, subject.subject_id)] = render_subject(
                    subject
                )
        parent = SnapshotTree(data)
        fork = parent.fork()
        fork.update(delta)
        proposed = fork.snapshot()
        for compiler in INSTALLED_COMPILERS if not size else (coordinate.compiler,):
            state = build_tree_state(
                parent, by_name=True, domains=merkle_domains_for_compiler(compiler)
            )
            counts = Counter()

            def counted(self, key):
                counts["decoded"] += 1
                return read(self, key)

            def normalize(paths):
                counts["normalized"] += len(paths)
                return normalize_paths(paths)

            def charge_inventory(method):
                # Snapshot equality and card derivation can consult raw rows
                # directly, bypassing both the tree and the dependency decoder.
                def measured(rows):
                    counts["map entries"] += len(rows)
                    return method(rows)

                return measured

            with monkeypatch.context() as patch:
                for name in ("__iter__", "values", "items"):
                    patch.setattr(SnapshotTree, name, unexpected)
                    patch.setattr(CanonicalRows, name, unexpected)
                    patch.setattr(
                        PersistentMap, name, charge_inventory(getattr(PersistentMap, name))
                    )
                patch.setattr(CanonicalRows, "__getitem__", counted)
                patch.setattr(closure, "normalize_manifest_paths", normalize)
                patch.setattr(candidates, "normalize_manifest_paths", normalize)
                patch.setattr(proposals, "accepted_referent_coordinates_from_tree", unexpected)
                carried = evaluate(parent, proposed, compiler, state=state)
                assert carried.tree == proposed
                next_parent = proposed.as_root()
                assert next_parent.edits_from(parent) is None
            if size:
                measurements.append(counts)
            # Plain mappings and no reference index force the full inventory
            # and original policy-selection fallbacks.
            cold = build_tree_state(
                data, by_name=True, domains=merkle_domains_for_compiler(compiler)
            )
            full = evaluate(data, {**data, **delta}, compiler, state=replace(cold, references=None))
            assert carried.candidate is not None, carried.diagnostics
            assert isinstance(carried.state, EvaluatedTreeState)
            assert carried.diagnostics == full.diagnostics == ()
            assert carried.candidate == full.candidate
            assert carried.tree == full.tree == next_parent
            if not size and compiler == coordinate.compiler:
                assert carried.candidate == candidate_from_change_set_record(record)
            oracle = build_tree_state(
                next_parent, by_name=True, domains=merkle_domains_for_compiler(compiler)
            )
            assert carried.state.merkle == oracle.merkle
            assert carried.state.claim_subjects == oracle.claim_subjects
            assert carried.state.references == oracle.references
            _assert_same_index(carried.state.dependencies, oracle.dependencies)

    assert measurements[0]["decoded"] > 0
    assert measurements[0]["map entries"] > 0
    assert measurements[0]["normalized"] > 0
    assert measurements[0] == measurements[1]


def test_path_buckets_build_omits_empty_iterables() -> None:
    from cruxible_core.derived.derived_rows import PathBuckets

    built = PathBuckets.build({"empty": (), "populated": ("claims/a.json",)})
    assert "empty" not in built
    assert built["populated"] == frozenset({"claims/a.json"})
    assert built.discard("populated", "claims/a.json") == PathBuckets()
