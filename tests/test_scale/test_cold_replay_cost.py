"""Cold replay should pay for changed members and consulted dependencies only."""

from collections import Counter

from cruxible_client.contracts import candidates
from cruxible_client.contracts.claim_types import claim_type_path, render_claim_type
from cruxible_client.contracts.claims import claim_path, render_claim
from cruxible_client.contracts.subjects import render_subject, subject_path
from cruxible_core.claims import closure
from cruxible_core.derived.derived_rows import CanonicalRowMutation, CanonicalRows, PathBuckets
from cruxible_core.derived.derived_state import SnapshotTree
from cruxible_core.proposals.proposals import (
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
