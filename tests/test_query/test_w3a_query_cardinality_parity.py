"""Query v1 receipt digest parity & inverse-only collection shaping (W3A-1 R2 Item 1).

Verifies that:
1. Direct ``evaluate_claim_query(definition, facts=build_accepted_query_facts(...), ...)``
   and service ``evaluate_accepted_query`` / ``service_run_playbill_query`` produce
   bit-for-bit identical ``ClaimQueryResult`` and v1 ``QueryExecutionReceipt.result_digest``
   across empty, singleton, and multi-element ``cardinality="many"`` slots as well as
   absent ``cardinality="one"`` slots (including when zero Claims are loaded).
2. Inverse-only (``NoneClaimObject``) ``cardinality="many"`` collections project as
   ``[]`` (never ``[None]``), and mixed positive + inverse collections project only
   the positive members while preserving the inverse Claim in ``row.read_claims``.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from cruxible_client.contracts.artifacts import ArtifactIdentity, ArtifactRef
from cruxible_client.contracts.claim_types import (
    ClaimEvidenceFreshness,
    ClaimFreshnessDuration,
    ClaimInverse,
    ClaimType,
    claim_type_path,
    render_claim_type,
)
from cruxible_client.contracts.policies import (
    CAPTURE_CONTRACT_REF_ROLE,
    ClaimEvidenceAdmissionPolicy,
    ClaimEvidenceAdmissionRule,
)
from cruxible_client.contracts.query.definitions import (
    AcceptedQueryDefinition,
    QueryDefinition,
    QueryDefinitionSpec,
    QueryEvaluationPolicy,
    query_definition_digest,
    query_definition_path,
    render_query_definition,
)
from cruxible_client.contracts.query.grammar import (
    QueryBudgets,
    QueryClaimValueRef,
    QueryComparisonFilter,
    QueryEntry,
    QueryLiteralRef,
    QueryProjection,
    QueryProjectionField,
    QuerySubjectFieldRef,
)
from cruxible_client.contracts.write import WriteOutcome, WriteRequest
from cruxible_core.proposals.proposals import ProposalAdmissionRequest
from cruxible_core.query.engine import evaluate_claim_query, query_execution_receipt
from cruxible_core.runtime.instance import PlaybillInstance
from cruxible_core.service.authoring.documents import service_activate_playbill_proposal
from cruxible_core.service.authoring.write_verbs import service_playbill_write
from cruxible_core.service.discovery.query import (
    build_accepted_query_facts,
    evaluate_accepted_query,
    service_run_playbill_query,
)
from tests.core_support._write_support import (
    KIND,
    OWNER,
    REPORTS,
    caller,
    report_evidence,
    seed_write_surface,
)
from tests.support.claim_types import claim_type as build_claim_type

PRIORITY = f"{KIND}.priority"
LABELS = f"{KIND}.labels"
TAGS = f"{KIND}.tags"
HOUR = 3_600_000_000
EVAL_TIME = datetime(2026, 10, 1, 12, 0, tzinfo=UTC)


def _write(instance: PlaybillInstance, *changes: dict[str, Any]) -> WriteOutcome:
    request = WriteRequest.model_validate(
        {"because": "Seed parity test state.", "changes": list(changes), "full_ids": True}
    )
    outcome = service_playbill_write(instance, request=request, caller=caller())
    assert outcome.status == "accepted", (outcome, outcome.refusal)
    return outcome


def _inverse_tags_type() -> ClaimType:
    roles = ("observation",)
    return build_claim_type(
        predicate=TAGS,
        allowed_subject_kinds=(KIND,),
        value_type={"type": "string"},
        cardinality="many",
        permitted_roles=roles,
        evidence_admission_policy=ClaimEvidenceAdmissionPolicy(
            rules=(
                ClaimEvidenceAdmissionRule(
                    rule_id="source",
                    claim_roles=roles,
                    capture_contracts=(
                        ArtifactRef(role=CAPTURE_CONTRACT_REF_ROLE, target=REPORTS.identity),
                    ),
                    admission="direct",
                    subject_binding="exact_claim_subject",
                ),
            )
        ),
        evidence_freshness=ClaimEvidenceFreshness(
            stale_after=ClaimFreshnessDuration(microseconds=30 * 24 * HOUR)
        ),
        revision_evidence="replace",
        inverse=ClaimInverse.model_validate(
            {"key": {"kind": "object"}, "evidence_rules": ["source"]}
        ),
    )


def _seed_query_world(tmp_path: Path) -> tuple[PlaybillInstance, AcceptedQueryDefinition]:
    instance = seed_write_surface(tmp_path)[0]
    base = instance.accepted_coordinate()
    tree = instance.tree_at(base.git_oid)
    tags_type = _inverse_tags_type()
    tree[claim_type_path(tags_type.predicate)] = render_claim_type(tags_type)
    spec = QueryDefinitionSpec.model_validate(
        dict(
            artifact_format="cruxible-query-definition-v3",
            identity=ArtifactIdentity(kind="QueryDefinition", name="project.parity_probe"),
            entry=QueryEntry(binding="item", subject_kinds=(KIND,)),
            result_binding="item",
            result_shape="subject",
            result_cardinality="many",
            dedupe="subject",
            evaluation_policy=QueryEvaluationPolicy(
                visible_verdicts=("contradicted", "stale", "supported", "uncovered", "unresolved"),
                visible_currency=("current", "not_applicable", "stale"),
                conflict_behavior="surface_conflicts",
            ),
            default_budgets=QueryBudgets(max_results=50, max_traversal_depth=0),
            maximum_budgets=QueryBudgets(max_results=50, max_traversal_depth=0),
            projection=QueryProjection(
                fields=(
                    QueryProjectionField(
                        name="item",
                        value=QuerySubjectFieldRef(binding="item", field="subject_id"),
                    ),
                    QueryProjectionField(
                        name="labels",
                        value=QueryClaimValueRef(binding="item", predicate=LABELS),
                    ),
                    QueryProjectionField(
                        name="priority",
                        value=QueryClaimValueRef(binding="item", predicate=PRIORITY),
                    ),
                    QueryProjectionField(
                        name="tags",
                        value=QueryClaimValueRef(binding="item", predicate=TAGS),
                    ),
                )
            ),
        )
    )
    query_def = QueryDefinition.model_validate(spec.model_dump(mode="json"))
    qpath = query_definition_path(query_def.identity.name)
    tree[qpath] = render_query_definition(query_def)
    proposed = instance.proposal_service().submit(
        actor=OWNER,
        request=ProposalAdmissionRequest(
            target_ref="refs/proposals/owner/w3a-parity-seed",
            proposed_base_oid=base.git_oid,
        ),
        candidate_tree=tree,
        timestamp="2026-09-29T11:59:40.000000Z",
    )
    assert proposed.candidate is not None, proposed.evaluation
    receipt = service_activate_playbill_proposal(
        instance, proposal_id=proposed.admission.proposal_id, activated_by="owner"
    )
    assert receipt.status == "accepted"
    accepted = AcceptedQueryDefinition(
        path=qpath,
        query=query_def,
        artifact_digest=query_definition_digest(query_def).tagged,
    )
    return instance, accepted


def test_direct_and_service_query_v1_receipt_digests_match_across_cardinalities(
    tmp_path: Path,
) -> None:
    """Direct evaluation and service evaluation produce identical v1 receipt digests."""
    instance, accepted = _seed_query_world(tmp_path)
    # wi-1: empty many (labels=[], tags=[]), absent scalar priority
    # wi-2: singleton many (labels=["urgent"]), present scalar priority="high"
    # wi-3: multi many (labels=["later", "urgent"])
    _write(
        instance,
        {
            "op": "set",
            "subject": f"{KIND}/wi-2",
            "field": "priority",
            "value": "high",
            "role": "normative",
        },
        {"op": "add", "subject": f"{KIND}/wi-2", "field": "labels", "value": "urgent"},
        {"op": "add", "subject": f"{KIND}/wi-3", "field": "labels", "value": "urgent"},
        {"op": "add", "subject": f"{KIND}/wi-3", "field": "labels", "value": "later"},
    )
    coord = instance.accepted_coordinate()

    # 1. Service named query run
    named_run = service_run_playbill_query(
        instance, name="project.parity_probe", evaluation_time=EVAL_TIME
    )
    # 2. Service evaluate_accepted_query
    served_result = evaluate_accepted_query(
        instance, accepted, coordinate=coord, evaluation_time=EVAL_TIME
    )
    served_receipt = query_execution_receipt(served_result)
    # 3. Direct evaluation with whole facts
    whole_facts = build_accepted_query_facts(instance, coordinate=coord)
    direct_whole = evaluate_claim_query(
        accepted, facts=whole_facts, coordinate=coord, evaluation_time=EVAL_TIME
    )
    direct_whole_receipt = query_execution_receipt(direct_whole)
    # 4. Direct evaluation with predicate-scoped facts
    scoped_facts = build_accepted_query_facts(
        instance, coordinate=coord, predicates=accepted.query.referenced_predicates
    )
    direct_scoped = evaluate_claim_query(
        accepted, facts=scoped_facts, coordinate=coord, evaluation_time=EVAL_TIME
    )
    direct_scoped_receipt = query_execution_receipt(direct_scoped)

    assert named_run.receipt.result_digest == served_receipt.result_digest
    assert direct_whole_receipt.result_digest == served_receipt.result_digest
    assert direct_scoped_receipt.result_digest == served_receipt.result_digest
    assert direct_whole_receipt == served_receipt
    assert direct_scoped_receipt == served_receipt

    rows_by_id = {
        row.fields[0].value: {f.name: (f.state, f.value) for f in row.fields}
        for row in direct_whole.rows
    }
    assert rows_by_id["wi-1"]["priority"] == ("absent", None)
    assert rows_by_id["wi-1"]["labels"] == ("present", [])
    assert rows_by_id["wi-1"]["tags"] == ("present", [])
    assert rows_by_id["wi-2"]["priority"] == ("present", "high")
    assert rows_by_id["wi-2"]["labels"] == ("present", ["urgent"])
    assert rows_by_id["wi-3"]["labels"] == ("present", ["later", "urgent"])

    # Also verify exact parity when the query selects ONLY an empty-many Subject
    # (zero Claims loaded in facts.claims!).
    empty_only_query = accepted.query.model_copy(
        update={
            "where": QueryComparisonFilter(
                left=QuerySubjectFieldRef(binding="item", field="subject_id"),
                operator="eq",
                right=QueryLiteralRef(value="wi-1"),
                value_type="string",
            )
        }
    )
    empty_accepted = AcceptedQueryDefinition(
        path=accepted.path,
        query=empty_only_query,
        artifact_digest=query_definition_digest(empty_only_query).tagged,
    )
    served_empty = evaluate_accepted_query(
        instance, empty_accepted, coordinate=coord, evaluation_time=EVAL_TIME
    )
    direct_empty = evaluate_claim_query(
        empty_accepted,
        facts=build_accepted_query_facts(
            instance,
            coordinate=coord,
            predicates=empty_only_query.referenced_predicates,
            claim_paths=(),
        ),
        coordinate=coord,
        evaluation_time=EVAL_TIME,
    )
    empty_fields = {f.name: (f.state, f.value) for f in direct_empty.rows[0].fields}
    assert empty_fields["labels"] == ("present", [])
    assert empty_fields["tags"] == ("present", [])
    assert empty_fields["priority"] == ("absent", None)
    assert (
        query_execution_receipt(direct_empty).result_digest
        == query_execution_receipt(served_empty).result_digest
    )


def test_inverse_only_and_mixed_many_collections_never_yield_none(tmp_path: Path) -> None:
    """Inverse-only many-valued collections yield [] (never [None]) and preserve provenance."""
    instance, accepted = _seed_query_world(tmp_path)
    # wi-1: inverse-only collection ({"none": "urgent"} only -> must project [], NEVER [None])
    # wi-2: mixed positive + inverse collection ("alpha" + {"none": "urgent"} -> ["alpha"])
    _write(
        instance,
        {
            "op": "add",
            "subject": f"{KIND}/wi-1",
            "field": "tags",
            "value": {"none": "urgent"},
            "evidence": report_evidence(tmp_path, "not urgent"),
        },
        {
            "op": "add",
            "subject": f"{KIND}/wi-2",
            "field": "tags",
            "value": "alpha",
            "evidence": report_evidence(tmp_path, "has alpha"),
        },
        {
            "op": "add",
            "subject": f"{KIND}/wi-2",
            "field": "tags",
            "value": {"none": "urgent"},
            "evidence": report_evidence(tmp_path, "not urgent on wi-2"),
        },
    )
    coord = instance.accepted_coordinate()

    served_result = evaluate_accepted_query(
        instance, accepted, coordinate=coord, evaluation_time=EVAL_TIME
    )
    direct_result = evaluate_claim_query(
        accepted,
        facts=build_accepted_query_facts(instance, coordinate=coord),
        coordinate=coord,
        evaluation_time=EVAL_TIME,
    )

    assert (
        query_execution_receipt(direct_result).result_digest
        == query_execution_receipt(served_result).result_digest
    )

    by_id = {row.fields[0].value: row for row in served_result.rows}
    wi1_fields = {f.name: (f.state, f.value) for f in by_id["wi-1"].fields}
    wi2_fields = {f.name: (f.state, f.value) for f in by_id["wi-2"].fields}
    wi3_fields = {f.name: (f.state, f.value) for f in by_id["wi-3"].fields}

    # Inverse-only yields [] (never [None]) and still records the inverse Claim in read_claims.
    assert wi1_fields["tags"] == ("present", [])
    assert None not in wi1_fields["tags"][1]  # type: ignore[operator]
    assert any(c.predicate == TAGS for c in by_id["wi-1"].read_claims)

    # Mixed positive + inverse yields ["alpha"] (never [None, "alpha"]) and records both Claims.
    assert wi2_fields["tags"] == ("present", ["alpha"])
    assert len([c for c in by_id["wi-2"].read_claims if c.predicate == TAGS]) == 2

    # Unpopulated many yields [] cleanly.
    assert wi3_fields["tags"] == ("present", [])
