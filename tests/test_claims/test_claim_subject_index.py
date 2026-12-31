"""Subject indexes preserve policy results while excluding unrelated Claim bytes."""

from datetime import UTC, datetime

import pytest

from cruxible_client.contracts.artifacts import ArtifactIdentity, ArtifactLifecycle
from cruxible_client.contracts.claim_types import (
    AcceptedClaimType,
    claim_type_digest,
    claim_type_path,
    render_claim_type,
)
from cruxible_client.contracts.claims import (
    ClaimArtifact,
    ClaimRetirementAttribution,
    LiteralClaimObject,
    claim_artifact_digest,
    claim_path,
    render_claim,
)
from cruxible_client.contracts.policies import ClaimAdmissionPolicy, FreezeRequirement
from cruxible_client.contracts.semantic import SemanticAddress
from cruxible_client.contracts.subjects import AcceptedSubject, subject_digest, subject_path
from cruxible_core.indexes.claims import claim_subject_index as index_module
from cruxible_core.indexes.claims.claim_subject_index import (
    build_claim_subject_index,
    update_claim_subject_index,
)
from cruxible_core.proposals import proposals
from tests.core_support._support import initialize_local
from tests.test_claims.test_claim_policy_value_demand import _make_claim
from tests.test_claims.test_claims import _claim_type, _subject

AT = "2026-08-21T12:00:00.000000Z"
OTHER = "subjects/project.work_item/other.json"


def _at_subject(claim, subject):
    return claim.model_copy(
        update={
            "statement": claim.statement.model_copy(
                update={"subject": SemanticAddress.whole_artifact(subject)}
            )
        }
    )


def _tree(*claims):
    return {claim_path(c.identity.name): render_claim(c) for c in claims}


def _retire(claim):
    return ClaimArtifact(
        identity=claim.identity,
        statement=claim.statement,
        backing=claim.backing,
        pins=claim.pins,
        lifecycle=ArtifactLifecycle(
            state="retired", predecessor_digest=claim_artifact_digest(claim).tagged
        ),
        retirement=ClaimRetirementAttribution(reason="was-rescinded"),
    )


def test_incremental_subject_membership_matches_cold_across_move_retire_remove_and_rewind(
    monkeypatch,
):
    first, second = _make_claim(1), _make_claim(2)
    moved = _at_subject(first, OTHER)  # Pins still name the old Subject on purpose.
    states = [
        _tree(first, second),
        _tree(moved, second),
        _tree(_retire(moved), second),
        _tree(second),
        {},
        _tree(first, second),
    ]
    previous = {}
    index = build_claim_subject_index(previous)
    original = index_module.parse_claim
    calls = []

    def parse(content, *, path):
        calls.append(path)
        return original(content, path=path)

    for tree in states:
        changed = {p for p in previous.keys() | tree.keys() if previous.get(p) != tree.get(p)}
        expected = build_claim_subject_index(tree)
        calls.clear()
        with monkeypatch.context() as guarded:
            guarded.setattr(index_module, "parse_claim", parse)
            result = update_claim_subject_index(index, tree=tree, changed=changed)
        assert result == expected
        assert set(calls) == changed & tree.keys()
        assert index == build_claim_subject_index(previous)  # Caller-owned prior state unchanged.
        if claim_path(first.identity.name) in tree and tree[
            claim_path(first.identity.name)
        ] != render_claim(first):
            assert result.subject_by_claim[claim_path(first.identity.name)] == OTHER
        previous, index = tree, result


@pytest.mark.parametrize(
    "at",
    [
        "2026-08-20T23:59:59.000000Z",
        "2026-08-21T00:00:00.000000Z",
        "2026-08-22T00:00:00.000000Z",
    ],
)
def test_index_keeps_time_and_lifecycle_filtering_fresh_and_matches_full_values(at):
    first = _make_claim(1)
    timed = first.model_copy(
        update={
            "statement": first.statement.model_copy(
                update={
                    "effective_from": datetime(2026, 8, 21, tzinfo=UTC),
                    "effective_until": datetime(2026, 8, 22, tzinfo=UTC),
                }
            )
        }
    )
    tree = _tree(timed, _retire(_make_claim(2)), _at_subject(_make_claim(3), OTHER))
    index = build_claim_subject_index(tree)
    assert len(index.subject_by_claim) == 3
    expected = proposals._effective_claim_values(tree, evaluation_time=at)
    for subject, paths in index.claims_by_subject.items():
        actual = proposals._effective_claim_values({p: tree[p] for p in paths}, evaluation_time=at)
        assert actual.get(subject, {}) == expected.get(subject, {})


def _types():
    status = _claim_type().model_copy(
        update={
            "admission_policy": ClaimAdmissionPolicy(
                freeze_requirements=(
                    FreezeRequirement(
                        requirement_id="done-freezes-summary",
                        while_predicate="project.work_item.status",
                        while_values=("done",),
                        frozen_predicates=("project.work_item.summary",),
                    ),
                )
            )
        }
    )
    summary = status.model_copy(
        update={
            "identity": ArtifactIdentity(kind="ClaimType", name="project.work_item.summary"),
            "predicate": "project.work_item.summary",
        }
    )
    return status, summary


def _evaluate(instance, parent, candidate, scope, types, *, indexed):
    shells = [
        _subject(),
        _subject().model_copy(
            update={
                "identity": ArtifactIdentity(kind="Subject", name="project.work_item/other"),
                "subject_id": "other",
            }
        ),
    ]
    references = None
    if indexed:
        definitions = {claim_type_path(t.predicate): render_claim_type(t) for t in types}
        references = proposals.build_tree_state(definitions, by_name=True).references
    return proposals._claim_admission_evaluations(
        current_tree=parent,
        candidate_tree=candidate,
        scope=scope,
        timestamp=AT,
        subjects={
            subject_path(s.subject_kind, s.subject_id): AcceptedSubject(
                path=subject_path(s.subject_kind, s.subject_id),
                shell=s,
                artifact_digest=subject_digest(s).tagged,
            )
            for s in shells
        },
        claim_types={
            t.identity.qualified: AcceptedClaimType(
                path=claim_type_path(t.predicate),
                claim_type=t,
                artifact_digest=claim_type_digest(t).tagged,
            )
            for t in types
        },
        current=instance.accepted_coordinate(),
        query_facts_provider=None,
        replay_accounts=None,
        parent_claim_index=build_claim_subject_index(parent) if indexed else None,
        candidate_claim_index=build_claim_subject_index(candidate) if indexed else None,
        candidate_references=references,
    )


@pytest.mark.parametrize("status", ["done", "ready"])
def test_indexed_freeze_matches_full_oracle_without_parsing_unrelated_claims(
    tmp_path, monkeypatch, status
):
    instance, _ = initialize_local(tmp_path)
    types = _types()
    governing = _make_claim(1, claim_type=types[0], value=status)
    previous = _make_claim(2, claim_type=types[1])
    unrelated = _at_subject(_make_claim(3, claim_type=types[0], value="done"), OTHER)
    title = _claim_type().model_copy(
        update={
            "identity": ArtifactIdentity(kind="ClaimType", name="project.work_item.title"),
            "predicate": "project.work_item.title",
        }
    )
    types = (*types, title)
    same_subject = _make_claim(4, claim_type=title)
    parent = _tree(governing, previous, unrelated, same_subject)
    revised = previous.model_copy(
        update={
            "statement": previous.statement.model_copy(
                update={"object": LiteralClaimObject(value="blocked")}
            )
        }
    )
    candidate = {**parent, **_tree(revised)}
    scope = (claim_path(previous.identity.name),)
    expected = _evaluate(instance, parent, candidate, scope, types, indexed=False)
    original = proposals.parse_claim
    calls = []

    def parse(content, *, path):
        assert path != claim_path(unrelated.identity.name), "policy parsed an unrelated Subject"
        assert path != claim_path(same_subject.identity.name), "policy parsed an unrelated field"
        calls.append(path)
        return original(content, path=path)

    with monkeypatch.context() as guarded:
        guarded.setattr(proposals, "parse_claim", parse)
        actual = _evaluate(instance, parent, candidate, scope, types, indexed=True)
    assert actual == expected
    assert claim_path(governing.identity.name) in calls  # Unchanged cross-type input still read.
    assert bool(actual[-1]) == (status == "done")


def test_multiple_changed_subjects_and_retargeting_match_full_oracle(tmp_path):
    instance, _ = initialize_local(tmp_path)
    types = _types()
    first = _make_claim(1, claim_type=types[1])
    second = _at_subject(_make_claim(2, claim_type=types[1]), OTHER)
    parent = _tree(_make_claim(3, claim_type=types[0], value="done"), first, second)
    # Move one Claim out and revise the other; both parent/candidate buckets matter.
    candidate = {
        **parent,
        **_tree(
            _at_subject(first, OTHER), _at_subject(second, first.statement.subject.artifact_path)
        ),
    }
    scope = tuple(_tree(first, second))
    assert _evaluate(instance, parent, candidate, scope, types, indexed=True) == _evaluate(
        instance, parent, candidate, scope, types, indexed=False
    )


def test_malformed_changed_claim_preserves_predecessor_index():
    tree = _tree(_make_claim(1), _make_claim(2))
    index = build_claim_subject_index(tree)
    path = next(iter(tree))
    malformed = {**tree, path: b"{}\n"}
    with pytest.raises(Exception) as cold:
        build_claim_subject_index(malformed)
    with pytest.raises(type(cold.value)) as incremental:
        update_claim_subject_index(index, tree=malformed, changed=(path,))
    assert str(incremental.value) == str(cold.value)
    assert index == build_claim_subject_index(tree)


def test_subject_index_remains_immutable_in_cold_evaluation_oracle():
    from cruxible_core.proposals.proposals import build_tree_state

    tree = _tree(_make_claim(1))
    state = build_tree_state(tree)
    with pytest.raises((TypeError, AttributeError)):
        state.claim_subjects.subject_by_claim.clear()
    with pytest.raises((TypeError, AttributeError)):
        state.claim_subjects.claims_by_subject.clear()
    assert build_tree_state(tree).claim_subjects == build_claim_subject_index(tree)


def test_warm_subject_update_does_not_iterate_retained_maps(monkeypatch):
    from cruxible_client.contracts.persistent import PersistentMap

    first, second = _make_claim(1), _at_subject(_make_claim(2), OTHER)
    tree = _tree(first, second)
    index = build_claim_subject_index(tree)
    revised = _tree(_at_subject(first, OTHER), second)
    expected = build_claim_subject_index(revised)

    def refuse_iteration(self):
        raise AssertionError("warm Subject update iterated an unrelated retained map")

    with monkeypatch.context() as guarded:
        guarded.setattr(PersistentMap, "__iter__", refuse_iteration)
        result = update_claim_subject_index(
            index, tree=revised, changed=(claim_path(first.identity.name),)
        )
    assert result == expected
    assert index == build_claim_subject_index(tree)


def test_statement_slot_moves_only_when_the_predicate_or_subject_moves():
    status, summary = _types()
    first = _make_claim(1, claim_type=status)
    changed = _make_claim(1, claim_type=summary)
    path = claim_path(first.identity.name)
    subject = first.statement.subject.artifact_path
    index = build_claim_subject_index(_tree(first))
    moved = update_claim_subject_index(index, tree=_tree(changed), changed=(path,))
    assert moved == build_claim_subject_index(_tree(changed))
    assert moved.claims_by_subject is index.claims_by_subject
    assert index.paths_for(subject, (status.predicate,)) == {path}
    assert not moved.paths_for(subject, (status.predicate,))
    assert moved.paths_for(subject, (summary.predicate,)) == {path}
    retired = update_claim_subject_index(moved, tree=_tree(_retire(changed)), changed=(path,))
    assert retired.slots is moved.slots


def test_cold_policy_lookups_follow_definition_revisions_and_removals():
    from cruxible_client.contracts.query.definitions import (
        query_definition_digest,
        query_definition_path,
        render_query_definition,
    )
    from cruxible_core.derived.derived_state import SnapshotTree
    from tests.test_claims.test_claim_corroboration_integration import _corroborated_type, _query

    status, summary = _types()
    kind = _subject().subject_kind
    status_path = claim_type_path(status.predicate)
    summary_path = claim_type_path(summary.predicate)
    query = _query()
    digest = query_definition_digest(query).tagged
    query_path = query_definition_path(query.identity.name)
    corroborated = _corroborated_type(digest)
    parent = SnapshotTree(
        {
            status_path: render_claim_type(status),
            summary_path: render_claim_type(summary),
        }
    )
    state = proposals.build_tree_state(parent, by_name=True)
    initial = state.references
    assert initial.select("freeze", kind) == (status.identity.qualified, summary.identity.qualified)
    for changes in (
        {status_path: render_claim_type(corroborated), query_path: render_query_definition(query)},
        {summary_path: None},
        {status_path: render_claim_type(status), query_path: None},
    ):
        draft = parent.fork()
        for path, content in changes.items():
            if content is None:
                del draft[path]
            else:
                draft[path] = content
        candidate = draft.snapshot()
        advanced = proposals.advance_tree_members(state, previous_tree=parent, tree=candidate)
        state = proposals.advance_tree_state(state, tree=candidate, advanced=advanced)
        index = state.references
        assert index == proposals.build_tree_state(candidate, by_name=True).references
        assert proposals._accepted_query(candidate, digest, index) == proposals._accepted_query(
            candidate, digest
        )
        assert index.select("corroboration", digest) == (
            (status.identity.qualified,) if query_path in candidate else ()
        )
        assert index.select("freeze", kind) == tuple(
            sorted(
                name
                for path, name in (
                    (status_path, status.identity.qualified),
                    (summary_path, summary.identity.qualified),
                )
                if path in candidate and (path != status_path or query_path not in candidate)
            )
        )
        parent = candidate.as_root()
    assert initial.select("freeze", kind) == (status.identity.qualified, summary.identity.qualified)
