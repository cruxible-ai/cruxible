"""PC-F dependency impact: what is standing on a Claim that moved.

The law under test is the one that makes this surface usable at all: an impact
rendering pairs the exact artifact each dependent *used* -- historical and
immutable -- with the *current* standing of the source at one explicit
evaluation time. A later backing successor must expose the downstream impacts
and the repair candidates without retroactively relabelling a single recorded
dependency coordinate.

The rest is ordinary Cruxible discipline: one accepted coordinate, one absolute
instant, deterministic order, stated truncation, and a read that writes nothing.
"""

from __future__ import annotations

from contextlib import nullcontext
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from cruxible_client.contracts.artifacts import (
    ArtifactIdentity,
    ArtifactLifecycle,
    ArtifactPin,
)
from cruxible_client.contracts.canonical import canonical_bytes
from cruxible_client.contracts.claim_types import claim_type_digest
from cruxible_client.contracts.claims import (
    AcceptedClaim,
    ClaimArtifact,
    ClaimBacking,
    ClaimReferentContext,
    ClaimRetirementAttribution,
    ClaimStatement,
    LiteralClaimObject,
    claim_artifact_digest,
    claim_path,
    claim_statement_digest,
    render_claim,
)
from cruxible_client.contracts.semantic import SemanticAddress
from cruxible_client.contracts.subjects import subject_path
from cruxible_core.coverage.contracts import CoverageAccessProfile
from cruxible_core.indexes.projection import AcceptedCoordinate
from cruxible_core.query.backends import ClaimFactRowV1, ClaimQueryFactsV1
from cruxible_core.query.impact import (
    SOURCE_SUPERSEDED,
    SOURCE_UNCOVERED,
    DependencyImpactBudgetV1,
    DependencyImpactError,
    DependencyImpactRequestV1,
    DependencyImpactV1,
    build_dependency_impact,
)
from cruxible_core.service.discovery.next import (
    _bounded_claim_lineages,
    _claim_dependency_items,
)
from tests.test_claims.test_claim_query_engine import (
    NOW,
    coordinate,
    rule_for,
    subject,
)
from tests.test_query.test_query_definitions import (
    STATUS_PREDICATE,
    claim_type,
)

SOURCE_INDEX = 1
DERIVED_INDEX = 2
UNRELATED_INDEX = 3
SOURCE_PATH = claim_path(f"CLM-{SOURCE_INDEX:032x}")
DERIVED_PATH = claim_path(f"CLM-{DERIVED_INDEX:032x}")
REDUCER_DIGEST = claim_type_digest(claim_type(STATUS_PREDICATE)).tagged
PIN_ROLE = "input-claim"


# -- fixtures -------------------------------------------------------------


def _claim(
    index: int,
    *,
    item: str,
    value: str,
    lifecycle: ArtifactLifecycle = ArtifactLifecycle(),
    input_digests: tuple[str, ...] = (),
    supported: bool = True,
) -> ClaimFactRowV1:
    """One accepted Claim with explicit lifecycle and derivation backing.

    ``supported=False`` withholds the resolved authority basis, which is the
    cheapest honest way to make a source stop being supported without inventing
    Capture evidence the fixture does not need.
    """

    contract = claim_type(STATUS_PREDICATE)
    digest = claim_type_digest(contract).tagged
    claim_id = f"CLM-{index:032x}"
    subject_row = subject("project.work_item", item)
    artifact = ClaimArtifact(
        identity=ArtifactIdentity(kind="Claim", name=claim_id),
        statement=ClaimStatement(
            subject=SemanticAddress.whole_artifact(subject_row.path),
            claim_type=contract.identity,
            claim_type_digest=digest,
            predicate=STATUS_PREDICATE,
            object=LiteralClaimObject(value=value),
            role="derivation" if input_digests else "normative",
        ),
        backing=ClaimBacking(
            referent_context=ClaimReferentContext(
                subject_content_digest=subject_row.artifact_digest,
                observed_at=NOW,
            ),
            input_claim_digests=input_digests,
            reducer_digest=REDUCER_DIGEST if input_digests else None,
        ),
        pins=(ArtifactPin(role="claim-type", target=contract.identity, artifact_digest=digest),),
        lifecycle=lifecycle,
        retirement=(
            ClaimRetirementAttribution(reason="was-rescinded")
            if lifecycle.state == "retired"
            else None
        ),
    )
    return ClaimFactRowV1(
        accepted=AcceptedClaim(
            path=claim_path(claim_id),
            claim=artifact,
            statement_digest=claim_statement_digest(artifact.statement).tagged,
            artifact_digest=claim_artifact_digest(artifact).tagged,
        ),
        rule=rule_for(STATUS_PREDICATE),
        resolved_authority_basis=("authority:owner",) if supported else (),
    )


def _source_v1() -> ClaimFactRowV1:
    return _claim(SOURCE_INDEX, item="wi-1", value="ready")


def _source_v2() -> ClaimFactRowV1:
    """The later backing successor: same path, new digest, no longer supported."""

    return _claim(
        SOURCE_INDEX,
        item="wi-1",
        value="blocked",
        lifecycle=ArtifactLifecycle(predecessor_digest=_source_v1().accepted.artifact_digest),
        supported=False,
    )


def _derived() -> ClaimFactRowV1:
    return _claim(
        DERIVED_INDEX,
        item="wi-2",
        value="derived-from-wi-1",
        input_digests=(_source_v1().accepted.artifact_digest,),
    )


def _claim_pin(row: ClaimFactRowV1) -> ArtifactPin:
    return ArtifactPin(
        role=PIN_ROLE,
        target=row.accepted.claim.identity,
        artifact_digest=row.accepted.artifact_digest,
    )


def _facts(claims: tuple[ClaimFactRowV1, ...], *, generation: str = "22") -> ClaimQueryFactsV1:
    subjects = tuple(
        sorted(
            (subject("project.work_item", item) for item in ("wi-1", "wi-2", "wi-3")),
            key=lambda item: item.path.encode("utf-8"),
        )
    )
    return ClaimQueryFactsV1(
        coordinate=coordinate(generation=generation),
        subjects=subjects,
        claims=tuple(sorted(claims, key=lambda item: item.accepted.path.encode("utf-8"))),
    )


def _request(facts: ClaimQueryFactsV1, **overrides: object) -> DependencyImpactRequestV1:
    fields: dict[str, object] = {
        "at": AcceptedCoordinate.from_internal(facts.coordinate),
        "address": SemanticAddress.claim_statement(SOURCE_PATH),
        "evaluation_time": NOW,
    }
    fields.update(overrides)
    return DependencyImpactRequestV1(**fields)  # type: ignore[arg-type]


def _impact(facts: ClaimQueryFactsV1, source: ClaimFactRowV1, **overrides: object):
    # Queries name predicates, and cannot carry Claim pins. Preserve two real
    # dependencies for ordering/budget guards with another derived Claim.
    second = _claim(
        4, item="wi-3", value="also-derived", input_digests=(source.accepted.artifact_digest,)
    )
    facts = facts.model_copy(update={"claims": (*facts.claims, second)})
    return build_dependency_impact(_request(facts, **overrides), facts=facts)


def _historical(result: DependencyImpactV1) -> list[tuple[str, str, str, str | None, str]]:
    """The recorded dependency coordinates, which no later read may rewrite."""

    return [
        (
            item.kind,
            item.address.artifact_path,
            item.dependency_kind,
            item.used_pin_role,
            item.used_artifact_digest,
        )
        for item in result.dependents
    ]


# -- the walk --------------------------------------------------------------


def test_the_walk_reaches_each_backing_claim_and_excludes_unrelated_claims() -> None:
    v1 = _source_v1()
    facts = _facts((v1, _derived(), _claim(UNRELATED_INDEX, item="wi-3", value="unrelated")))
    result = _impact(facts, v1)

    # Procedures, Lines and Queries cannot pin individual Claims.
    assert [item.kind for item in result.dependents] == ["Claim", "Claim"]
    claim_dependent = result.dependents[0]
    assert claim_dependent.address.artifact_path == DERIVED_PATH
    assert claim_dependent.dependency_kind == "backing_input"
    assert claim_dependent.used_pin_role is None
    assert all(item.dependency_kind == "backing_input" for item in result.dependents)
    assert all(item.used_pin_role is None for item in result.dependents)
    # A Claim that neither derives from the source nor pins it is not a
    # dependent; an impact surface that returned it would be noise.
    assert all(
        item.address.artifact_path != claim_path(f"CLM-{UNRELATED_INDEX:032x}")
        for item in result.dependents
    )
    assert result.sources[0].claim_path == SOURCE_PATH
    assert result.sources[0].verdict == "supported"


def test_a_supported_unmoved_source_produces_no_repair_candidate() -> None:
    v1 = _source_v1()
    result = _impact(_facts((v1, _derived())), v1)

    assert all(item.stale is False for item in result.dependents)
    assert all(item.impact_reasons == () for item in result.dependents)
    assert result.repair_candidates == ()


def test_only_a_claim_dependent_carries_an_evidence_relative_verdict() -> None:
    v1 = _source_v1()
    result = _impact(_facts((v1, _derived())), v1)
    claim_dependent = result.dependents[0]

    assert (claim_dependent.dependent_verdict, claim_dependent.dependent_currency) == (
        "supported",
        "current",
    )
    assert all(
        item.dependent_verdict is None and item.dependent_currency is None
        for item in result.dependents
        if item.kind != "Claim"
    )


def test_a_source_can_be_named_by_statement_digest_instead_of_address() -> None:
    v1 = _source_v1()
    facts = _facts((v1, _derived()))
    by_address = _impact(facts, v1)
    by_statement = _impact(
        facts,
        v1,
        address=None,
        statement_digest=v1.accepted.statement_digest,
    )

    assert canonical_bytes(by_address.model_dump(mode="json")) == canonical_bytes(
        by_statement.model_dump(mode="json")
    )


# -- the successor scenario ------------------------------------------------


def test_a_later_successor_exposes_impacts_without_relabelling_what_was_used() -> None:
    v1 = _source_v1()
    v2 = _source_v2()
    before = _impact(_facts((v1, _derived())), v1)
    after = _impact(_facts((v2, _derived()), generation="33"), v1)

    # The historical half of every dependent is byte-for-byte what it was: the
    # generation each dependent recorded did not move because the source did.
    assert _historical(after) == _historical(before)
    assert all(
        item.used_artifact_digest == v1.accepted.artifact_digest for item in after.dependents
    )

    # The current half moved, and says exactly how.
    assert after.sources[0].accepted_artifact_digest == v2.accepted.artifact_digest
    assert after.sources[0].predecessor_digest == v1.accepted.artifact_digest
    assert after.sources[0].verdict == "uncovered"
    assert all(
        item.current_artifact_digest == v2.accepted.artifact_digest for item in after.dependents
    )
    assert all(item.stale is True for item in after.dependents)
    expected = tuple(sorted((SOURCE_SUPERSEDED, SOURCE_UNCOVERED)))
    assert all(item.impact_reasons == expected for item in after.dependents)
    assert after.repair_candidates == after.dependents


def test_the_successor_lineage_the_walk_searched_is_stated_not_implied() -> None:
    v1 = _source_v1()
    v2 = _source_v2()
    after = _impact(_facts((v2, _derived()), generation="33"), v1)

    # Backing edges name inputs by digest alone, so the source states the exact
    # digest set the walk matched rather than implying a lineage it cannot read.
    assert after.sources[0].searched_artifact_digests == tuple(
        sorted(
            (v1.accepted.artifact_digest, v2.accepted.artifact_digest),
            key=lambda item: item.encode("utf-8"),
        )
    )


def test_explicit_bounded_lineage_reaches_a_two_successor_old_backing_input() -> None:
    v1 = _source_v1()
    v2 = _source_v2()
    v3 = _claim(
        SOURCE_INDEX,
        item="wi-1",
        value="done",
        lifecycle=ArtifactLifecycle(predecessor_digest=v2.accepted.artifact_digest),
        supported=False,
    )
    facts = _facts((v3, _derived()), generation="44")

    result = build_dependency_impact(
        _request(facts),
        facts=facts,
        source_lineages={
            SOURCE_PATH: (
                v1.accepted.artifact_digest,
                v2.accepted.artifact_digest,
                v3.accepted.artifact_digest,
            )
        },
    )

    (dependent,) = result.dependents
    assert dependent.identity == _derived().accepted.claim.identity.qualified
    assert dependent.used_artifact_digest == v1.accepted.artifact_digest
    assert dependent.current_artifact_digest == v3.accepted.artifact_digest
    assert dependent.stale is True


def test_explicit_retired_source_scope_keeps_only_live_claim_dependents() -> None:
    v1 = _source_v1()
    retired = _claim(
        SOURCE_INDEX,
        item="wi-1",
        value="ready",
        lifecycle=ArtifactLifecycle(
            state="retired",
            predecessor_digest=v1.accepted.artifact_digest,
        ),
        supported=False,
    )
    retired_dependent = _claim(
        UNRELATED_INDEX,
        item="wi-3",
        value="old derivative",
        lifecycle=ArtifactLifecycle(state="retired", predecessor_digest="sha256:" + "ee" * 32),
        input_digests=(v1.accepted.artifact_digest,),
    )
    facts = _facts((retired, _derived(), retired_dependent), generation="55")

    result = build_dependency_impact(
        _request(facts),
        facts=facts,
        source_lineages={
            SOURCE_PATH: (
                v1.accepted.artifact_digest,
                retired.accepted.artifact_digest,
            )
        },
        include_retired_sources=True,
    )

    assert result.sources[0].lifecycle_state == "retired"
    assert [item.identity for item in result.dependents] == [
        _derived().accepted.claim.identity.qualified
    ]


def test_next_coalesces_multiple_stale_inputs_into_one_derived_claim_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first_old = _source_v1()
    first_current = _source_v2()
    second_old = _claim(4, item="wi-3", value="queued")
    second_current = _claim(
        4,
        item="wi-3",
        value="done",
        lifecycle=ArtifactLifecycle(predecessor_digest=second_old.accepted.artifact_digest),
        supported=False,
    )
    dependent = _claim(
        DERIVED_INDEX,
        item="wi-2",
        value="derived from both",
        input_digests=tuple(
            sorted(
                (
                    first_old.accepted.artifact_digest,
                    second_old.accepted.artifact_digest,
                )
            )
        ),
    )
    unrelated = _claim(5, item="wi-3", value="unrelated")
    facts = _facts((first_current, dependent, second_current, unrelated), generation="66")
    lineages = {
        first_current.accepted.path: (
            first_old.accepted.artifact_digest,
            first_current.accepted.artifact_digest,
        ),
        second_current.accepted.path: (
            second_old.accepted.artifact_digest,
            second_current.accepted.artifact_digest,
        ),
        dependent.accepted.path: (dependent.accepted.artifact_digest,),
        unrelated.accepted.path: (unrelated.accepted.artifact_digest,),
    }
    monkeypatch.setattr(
        "cruxible_core.service.discovery.next.build_accepted_query_facts",
        lambda *_args, **_kwargs: facts,
    )
    monkeypatch.setattr(
        "cruxible_core.service.discovery.next._bounded_claim_lineages",
        lambda *_args, **_kwargs: (lineages, frozenset()),
    )
    walked_sources: list[str] = []
    original_impact = build_dependency_impact

    def observed_impact(request, **kwargs):  # type: ignore[no-untyped-def]
        assert request.address is not None
        walked_sources.append(request.address.artifact_path)
        return original_impact(request, **kwargs)

    monkeypatch.setattr(
        "cruxible_core.service.discovery.next.build_dependency_impact",
        observed_impact,
    )

    rows = _claim_dependency_items(
        object(),  # type: ignore[arg-type]
        coordinate=facts.coordinate,
        evaluation_time=NOW,
        access_profile=CoverageAccessProfile(
            profile_id="dependency-next-test",
            permitted_access_classes=("instance", "public"),
        ),
    )

    assert len(rows) == 1
    (row,) = rows
    assert row.reason == "claim_dependency_stale"
    assert row.severity == "repair"
    assert row.subject_identity == dependent.accepted.claim.identity.qualified
    assert row.related_identities == tuple(
        sorted(
            (
                first_current.accepted.claim.identity.qualified,
                second_current.accepted.claim.identity.qualified,
            )
        )
    )
    assert row.repair.operation == "cruxible.get"
    assert row.repair.required_change == "read_what_changed_then_judge_the_claim"
    assert [alt.operation for alt in row.repair.alternatives] == [
        "cruxible.get",
        "cruxible.claim.retire",
    ]
    assert row.repair.alternatives[-1].required_change == "retire_claim_with_attribution"
    assert walked_sources == [first_current.accepted.path, second_current.accepted.path]


@pytest.mark.parametrize("max_nodes", [32, 4096])
def test_indexed_claim_lineages_cross_old_generation_boundary(max_nodes: int) -> None:
    rows: list[ClaimFactRowV1] = []
    predecessor: str | None = None
    for generation in range(258):
        row = _claim(
            SOURCE_INDEX,
            item="wi-1",
            value=f"generation-{generation}",
            lifecycle=ArtifactLifecycle(predecessor_digest=predecessor),
        )
        rows.append(row)
        predecessor = row.accepted.artifact_digest

    oids = tuple(f"{generation + 1:064x}" for generation in range(len(rows)))
    trees = {
        oid: {SOURCE_PATH: render_claim(row.accepted.claim)}
        for oid, row in zip(oids, rows, strict=True)
    }
    lookups = []

    def artifact(digest, *, identity):
        lookups.append(digest)
        for index, row in enumerate(rows):
            if (
                row.accepted.artifact_digest == digest
                and row.accepted.claim.identity.qualified == identity
            ):
                return SimpleNamespace(occurrence_sequence=index, path=SOURCE_PATH)
        return None

    instance = SimpleNamespace(
        accepted_history_reader=lambda **kwargs: nullcontext(
            SimpleNamespace(
                artifact=artifact,
                generation=lambda sequence: SimpleNamespace(git_oid=oids[sequence]),
            )
        ),
        blob_at=lambda oid, path: trees[oid].get(path),
        coordinate_for_oid=lambda oid: accepted,
    )
    current = rows[-1]
    accepted = _facts((current,), generation="77").coordinate.model_copy(
        update={"git_oid": oids[-1]}
    )

    lineages, incomplete = _bounded_claim_lineages(
        instance,  # type: ignore[arg-type]
        coordinate=accepted,
        current_claims={SOURCE_PATH: current.accepted.claim},
        max_nodes=max_nodes,
    )

    assert len(lookups) == min(max_nodes, 257)
    assert len(lineages[SOURCE_PATH]) == min(max_nodes + 1, 258)
    assert incomplete == (frozenset({SOURCE_PATH}) if max_nodes < 257 else frozenset())
    assert (rows[0].accepted.artifact_digest in lineages[SOURCE_PATH]) == (max_nodes >= 257)


def test_each_lineage_has_its_own_traversal_budget() -> None:
    """Ruling R1: one Claim's lineage completeness never depends on another's length.

    Two lineages of four predecessors each, under a budget of four: a budget
    shared across Claims (the earlier behaviour) spent it all on the first and
    left the second incomplete; each lineage now has the whole budget.
    """

    lineage_rows: dict[str, list[ClaimFactRowV1]] = {}
    for index in (SOURCE_INDEX, UNRELATED_INDEX):
        predecessor: str | None = None
        versions: list[ClaimFactRowV1] = []
        for generation in range(5):
            row = _claim(
                index,
                item=f"wi-{index}",
                value=f"generation-{generation}",
                lifecycle=ArtifactLifecycle(predecessor_digest=predecessor),
            )
            versions.append(row)
            predecessor = row.accepted.artifact_digest
        lineage_rows[versions[0].accepted.path] = versions
    located = [row for versions in lineage_rows.values() for row in versions]
    oids = tuple(f"{sequence + 1:064x}" for sequence in range(len(located)))
    trees = {
        oid: {row.accepted.path: render_claim(row.accepted.claim)}
        for oid, row in zip(oids, located, strict=True)
    }

    def artifact(digest, *, identity):  # type: ignore[no-untyped-def]
        for sequence, row in enumerate(located):
            if (
                row.accepted.artifact_digest == digest
                and row.accepted.claim.identity.qualified == identity
            ):
                return SimpleNamespace(occurrence_sequence=sequence, path=row.accepted.path)
        return None

    current = {path: versions[-1] for path, versions in lineage_rows.items()}
    accepted = _facts(tuple(current.values()), generation="77").coordinate.model_copy(
        update={"git_oid": oids[-1]}
    )
    instance = SimpleNamespace(
        accepted_history_reader=lambda **kwargs: nullcontext(
            SimpleNamespace(
                artifact=artifact,
                generation=lambda sequence: SimpleNamespace(git_oid=oids[sequence]),
            )
        ),
        blob_at=lambda oid, path: trees[oid].get(path),
        coordinate_for_oid=lambda oid: accepted,
    )

    lineages, incomplete = _bounded_claim_lineages(
        instance,  # type: ignore[arg-type]
        coordinate=accepted,
        current_claims={path: row.accepted.claim for path, row in current.items()},
        max_nodes=4,
    )

    assert incomplete == frozenset()
    for path, versions in lineage_rows.items():
        assert lineages[path] == tuple(sorted(row.accepted.artifact_digest for row in versions))
    # A lineage longer than its own budget is still cut at that budget.
    _short, cut = _bounded_claim_lineages(
        instance,  # type: ignore[arg-type]
        coordinate=accepted,
        current_claims={path: row.accepted.claim for path, row in current.items()},
        max_nodes=3,
    )
    assert cut == frozenset(lineage_rows)


def test_a_verdict_change_alone_makes_dependents_repair_candidates() -> None:
    unsupported = _claim(SOURCE_INDEX, item="wi-1", value="ready", supported=False)
    result = _impact(_facts((unsupported, _derived())), unsupported)

    # No successor: the artifact is unchanged, so nothing is superseded. The
    # source simply no longer stands, and that alone is an impact.
    assert result.sources[0].verdict == "uncovered"
    assert all(item.stale is False for item in result.dependents)
    assert all(item.impact_reasons == (SOURCE_UNCOVERED,) for item in result.dependents)
    assert result.repair_candidates == result.dependents


# -- determinism, budgets, and refusals -----------------------------------


def test_the_same_inputs_yield_a_byte_identical_impact_and_write_nothing() -> None:
    v1 = _source_v1()
    facts = _facts((v1, _derived()))
    before = canonical_bytes(facts.model_dump(mode="json"))

    first = _impact(facts, v1)
    second = _impact(_facts((_source_v1(), _derived())), _source_v1())

    assert canonical_bytes(first.model_dump(mode="json")) == canonical_bytes(
        second.model_dump(mode="json")
    )
    assert first.receipt_digest == second.receipt_digest
    assert canonical_bytes(facts.model_dump(mode="json")) == before


def test_a_clipped_impact_states_what_it_dropped() -> None:
    v1 = _source_v1()
    facts = _facts((v1, _derived()))
    result = _impact(facts, v1, budget=DependencyImpactBudgetV1(max_dependents=1))

    assert len(result.dependents) == 1
    assert result.candidate_dependent_count == 2
    assert result.coverage.truncated_facets == ("Claim",)
    assert result.coverage.reason_codes == ("dependent_budget_exceeded",)
    assert result.coverage.available_facets == ("Claim",)


def test_a_byte_clipped_impact_states_that_too() -> None:
    v1 = _source_v1()
    facts = _facts((v1, _derived()))
    result = _impact(facts, v1, budget=DependencyImpactBudgetV1(max_bytes=1_200))

    assert result.candidate_dependent_count > len(result.dependents)
    assert "byte_budget_exceeded" in result.coverage.reason_codes


def test_impact_refuses_an_unreadable_target_coordinate_or_instant() -> None:
    v1 = _source_v1()
    facts = _facts((v1, _derived()))

    with pytest.raises(DependencyImpactError, match="not live"):
        build_dependency_impact(
            _request(facts, address=SemanticAddress.claim_statement(claim_path("CLM-" + "f" * 32))),
            facts=facts,
        )
    with pytest.raises(DependencyImpactError, match="statement digest"):
        build_dependency_impact(
            _request(
                facts,
                address=None,
                statement_digest="sha256:" + "0" * 64,
            ),
            facts=facts,
        )
    with pytest.raises(DependencyImpactError, match="one accepted coordinate"):
        build_dependency_impact(
            _request(_facts((v1,), generation="44")),
            facts=facts,
        )
    with pytest.raises(ValueError, match="absolute instant"):
        _request(facts, evaluation_time=datetime(2026, 8, 16, 12, 0))
    with pytest.raises(ValueError, match="exactly one address or statement digest"):
        _request(facts, address=None)
    with pytest.raises(ValueError, match="Claim artifact or statement"):
        _request(
            facts, address=SemanticAddress.whole_artifact(subject_path("project.work_item", "wi-1"))
        )


def test_impact_evaluation_time_is_explicit_and_carried_into_the_result() -> None:
    v1 = _source_v1()
    facts = _facts((v1, _derived()))
    later = datetime(2027, 1, 1, tzinfo=UTC)

    assert _impact(facts, v1).evaluated_at == NOW
    assert _impact(facts, v1, evaluation_time=later).evaluated_at == later


@pytest.mark.parametrize("mode", ["superseded", "contradicted"])
def test_next_backing_input_stale_detection_is_unbounded_while_public_impact_stays_budgeted(
    monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    """60 backing-input dependents surface in full in next while public impact stays capped."""

    from cruxible_client.contracts import claim_verdicts
    from cruxible_core.query.impact import SOURCE_CONTRADICTED

    count = 60
    source_v1 = _source_v1()
    source_current = _source_v2() if mode == "superseded" else source_v1
    dependents = tuple(
        _claim(
            100 + idx,
            item="wi-2",
            value=f"derived-{idx}",
            input_digests=(source_v1.accepted.artifact_digest,),
        )
        for idx in range(count)
    )
    facts = _facts((source_current, *dependents), generation="77")
    lineage = (
        (source_v1.accepted.artifact_digest, source_current.accepted.artifact_digest)
        if mode == "superseded"
        else (source_v1.accepted.artifact_digest,)
    )
    lineages = {
        source_current.accepted.path: lineage,
        **{dep.accepted.path: (dep.accepted.artifact_digest,) for dep in dependents},
    }

    original_eval = claim_verdicts.evaluate_claim_verdict

    def maybe_contradicted(*args: object, **kwargs: object) -> object:
        res = original_eval(*args, **kwargs)  # type: ignore[arg-type]
        if (
            mode == "contradicted"
            and kwargs.get("claim_statement_digest") == source_current.accepted.statement_digest
        ):
            return res.model_copy(update={"verdict": "contradicted"})
        return res

    monkeypatch.setattr("cruxible_core.query.impact.evaluate_claim_verdict", maybe_contradicted)
    monkeypatch.setattr(
        "cruxible_core.service.discovery.next.build_accepted_query_facts",
        lambda *_args, **_kwargs: facts,
    )
    monkeypatch.setattr(
        "cruxible_core.service.discovery.next._bounded_claim_lineages",
        lambda *_args, **_kwargs: (lineages, frozenset()),
    )

    # Public dependency-impact endpoint keeps default (50, 32 KiB) budget & truncation metadata.
    public_impact = build_dependency_impact(
        _request(facts, address=SemanticAddress.claim_statement(source_current.accepted.path)),
        facts=facts,
        source_lineages=lineages,
        include_retired_sources=True,
    )
    assert public_impact.candidate_dependent_count == count
    assert len(public_impact.dependents) < DependencyImpactBudgetV1().max_dependents
    assert public_impact.coverage.truncated_facets == ("Claim",)
    assert set(public_impact.coverage.reason_codes) == {
        "byte_budget_exceeded",
        "dependent_budget_exceeded",
    }

    # Internal next stale detection returns all 60 dependents without truncation.
    rows = _claim_dependency_items(
        object(),  # type: ignore[arg-type]
        coordinate=facts.coordinate,
        evaluation_time=NOW,
        access_profile=CoverageAccessProfile(
            profile_id="dependency-unbounded-test",
            permitted_access_classes=("instance", "public"),
        ),
    )
    assert len(rows) == count
    assert {row.subject_identity for row in rows} == {
        dep.accepted.claim.identity.qualified for dep in dependents
    }
    expected_reason = SOURCE_SUPERSEDED if mode == "superseded" else SOURCE_CONTRADICTED
    assert all(expected_reason in row.detail["stale_inputs"][0]["impact_reasons"] for row in rows)
