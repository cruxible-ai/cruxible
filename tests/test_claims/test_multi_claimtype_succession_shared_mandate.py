"""Coalesced multi-ClaimType successions sharing a ProcedureMandate (B4)."""

from __future__ import annotations

import base64
import itertools
import typing
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import BaseModel

from cruxible_client.contracts.artifacts import ArtifactIdentity, ArtifactLifecycle, ArtifactPin
from cruxible_client.contracts.authoring.models import (
    AuthoringClaimStatement,
    ChangeSetAuthoringPayload,
    ClaimAuthoringPayload,
    ClaimRetirementMember,
    ClaimTypeSuccessionDependent,
    ClaimTypeSuccessionMember,
    LineAuthoringPayload,
    MandateScopeAuthoring,
    ProcedureMandateAuthoringPayload,
    SelfSourceBody,
    authoring_member_identity,
)
from cruxible_client.contracts.captures import (
    CaptureContract,
    capture_contract_path,
    render_capture_contract,
)
from cruxible_client.contracts.claim_types import (
    ClaimType,
    claim_type_digest,
    claim_type_path,
    render_claim_type,
)
from cruxible_client.contracts.claims import (
    LiteralClaimObject,
    claim_artifact_digest,
    claim_path,
    parse_claim,
)
from cruxible_client.contracts.mandate_scope import MandateValueCondition
from cruxible_client.contracts.policies import (
    CaptureContractAdmission,
    ClaimEvidenceAdmissionPolicy,
    ClaimEvidenceAdmissionRule,
)
from cruxible_client.contracts.procedure_mandates import (
    MandateClaimScope,
    MandateCondition,
    ProcedureMandate,
    parse_procedure_mandate_any,
    procedure_mandate_digest,
    procedure_mandate_path,
    render_procedure_mandate,
)
from cruxible_client.contracts.procedures.artifacts import (
    AcceptedProcedure,
    procedure_artifact_digest,
    procedure_path,
)
from cruxible_client.contracts.procedures.line_specs import (
    LineSpec,
    line_spec_digest,
    line_spec_path,
    render_line_spec,
)
from cruxible_client.contracts.procedures.models import ProjectNode
from cruxible_client.contracts.provider_operations import LineBinding
from cruxible_client.contracts.query.definitions import (
    QueryDefinition,
    QueryEvaluationPolicy,
    query_definition_digest,
    query_definition_path,
    render_query_definition,
)
from cruxible_client.contracts.query.grammar import (
    QueryBudgets,
    QueryClaimValueRef,
    QueryEntry,
    QueryParameterDeclaration,
    QueryParameterRef,
    QueryProjection,
    QueryProjectionField,
)
from cruxible_client.contracts.semantic import SemanticAddress
from cruxible_client.contracts.subjects import SubjectShell, render_subject, subject_path
from cruxible_core.authoring.coordinator import AuthoringIntentCoordinator
from cruxible_core.authoring.lowering import AuthoringLoweringError, lower_authoring
from cruxible_core.authoring.store import AuthoringIntentStore
from cruxible_core.claims.artifact_references import (
    REFERENCE_FIELDS,
    move_references,
    referenced_digests,
)
from cruxible_core.claims.claim_type_migrations import (
    ClaimTypeDependentDisposition,
    ClaimTypeMigrationDependentInvalid,
    build_dependent_closure_candidate,
    dependent_closure_inventory,
)
from cruxible_core.proposals.proposals import AuthenticatedActor
from cruxible_core.runtime.instance import PlaybillInstance
from cruxible_core.service.authoring.documents import (
    service_activate_playbill_proposal,
    service_submit_playbill_approval,
)
from tests.core_support._support import initialize_local
from tests.support.claim_types import claim_type_changes
from tests.support.lines import line_budgets, line_spec
from tests.support.mandates import procedure_mandate, scope_changes
from tests.support.procedures import procedure_members
from tests.test_authoring.test_authoring_preflight import TIMESTAMP
from tests.test_claims.test_claims import _claim_type
from tests.test_indexes.test_resolution_contracts import _accept_tree
from tests.test_ledger.test_activation import _sign
from tests.test_procedures.test_procedure_artifacts import _artifact, _definition

SUBJECT_KIND = "project.work_item"
CONTRACT_A = "acme.scan-v1"
CONTRACT_B = "acme.scan-v2"


def _claim_ids() -> Iterator[str]:
    for index in itertools.count(1):
        yield f"CLM-{index:032x}"


def _coordinator(instance: PlaybillInstance) -> AuthoringIntentCoordinator:
    exhaust = instance.root / instance.descriptor.storage.exhaust
    identities = _claim_ids()
    tokens = (f"{index:032x}" for index in itertools.count(1))
    return AuthoringIntentCoordinator(
        instance=instance,
        store=AuthoringIntentStore(exhaust, token_factory=lambda: next(tokens)),
        claim_id_factory=lambda: next(identities),
        clock=lambda: datetime(2026, 8, 22, 12, tzinfo=UTC),
    )


def _change_set(*members: object) -> ChangeSetAuthoringPayload:
    return ChangeSetAuthoringPayload(
        members=tuple(  # type: ignore[arg-type]
            sorted(
                members,  # type: ignore[type-var]
                key=lambda member: authoring_member_identity(member).encode("utf-8"),  # type: ignore[arg-type]
            )
        )
    )


def _accept(
    instance: PlaybillInstance,
    owner: object,
    coordinator: AuthoringIntentCoordinator,
    intent_id: str,
    actor: AuthenticatedActor,
) -> None:
    submitted = coordinator.submit(intent_id, actor=actor)
    assert submitted.status.proposal_id is not None, submitted.intent.last_preflight
    assert submitted.status.candidate_digest is not None
    approval = _sign(
        owner,
        submitted.status.candidate_digest,
        instance.accepted_coordinate().semantic_root,
    )
    service_submit_playbill_approval(
        instance,
        proposal_id=submitted.status.proposal_id,
        attestation=approval.attestation,
        authenticated_submitter="owner",
    )
    activated = service_activate_playbill_proposal(
        instance,
        proposal_id=submitted.status.proposal_id,
        activated_by="owner",
    )
    assert activated.status == "accepted", activated


def _capture_contract(name: str) -> CaptureContract:
    from cruxible_client.contracts.capture_contract_inputs import (
        CaptureContractInputRecord,
        lower_capture_contract_input,
    )

    return lower_capture_contract_input(
        CaptureContractInputRecord(name=name, shape="foreign_span", replay="attested"),
        named=True,
    )


def _evidence_policy(*contracts: str) -> ClaimEvidenceAdmissionPolicy:
    return ClaimEvidenceAdmissionPolicy(
        rules=(
            ClaimEvidenceAdmissionRule(
                rule_id="evidence",
                claim_roles=("observation",),
                admission="direct",
                subject_binding="exact_claim_subject",
                capture_contracts=tuple(
                    CaptureContractAdmission(
                        role="capture-contract",
                        target=ArtifactIdentity(kind="CaptureContract", name=name),
                    )
                    for name in sorted(contracts)
                ),
            ),
        )
    )


def _make_claim_type(
    predicate: str,
    *,
    value_type: object = None,
    evidence_contracts: tuple[str, ...] = (CONTRACT_A,),
    description: str = "Field under mandate.",
) -> ClaimType:
    values = _claim_type().model_dump(mode="python")
    values["identity"] = ArtifactIdentity(kind="ClaimType", name=predicate)
    values["predicate"] = predicate
    values["description"] = description
    values["evidence_admission_policy"] = _evidence_policy(*evidence_contracts)
    values.update(
        claim_type_changes(
            value_type=value_type
            if value_type is not None
            else {"type": "string", "enum": ["a", "b", "c"]}
        )
    )
    return ClaimType.model_validate(values)


def _make_procedure() -> AcceptedProcedure:
    defn = _definition(
        terminal_capability=3,
        nodes=(ProjectNode(node_id="shape", fields={"rows": []}, as_="result"),),
    )
    artifact = _artifact(defn)
    return AcceptedProcedure(
        path=procedure_path(artifact.identity.name),
        procedure=artifact,
        artifact_digest=procedure_artifact_digest(artifact).tagged,
    )


def _make_line(procedure: AcceptedProcedure, *, name: str = "triage-line") -> LineSpec:
    return line_spec(
        name,
        procedure=ArtifactPin(
            role="procedure",
            target=procedure.procedure.identity,
            artifact_digest=procedure.artifact_digest,
        ),
        max_authority="settle",
        budgets=line_budgets(caps=procedure.procedure.definition.hard_caps),
    )


def _make_condition_query(name: str, predicate: str) -> QueryDefinition:
    return QueryDefinition(
        identity=ArtifactIdentity(kind="QueryDefinition", name=name),
        entry=QueryEntry(
            binding="item",
            subject_kinds=(SUBJECT_KIND,),
            subject_id=QueryParameterRef(parameter="item_id"),
        ),
        result_binding="item",
        result_shape="subject",
        result_cardinality="one",
        dedupe="subject",
        projection=QueryProjection(
            fields=(
                QueryProjectionField(
                    name="status",
                    value=QueryClaimValueRef(binding="item", predicate=predicate),
                ),
            )
        ),
        parameters=(
            QueryParameterDeclaration(name="item_id", value_type="string"),
            QueryParameterDeclaration(name="note", value_type="string"),
        ),
        evaluation_policy=QueryEvaluationPolicy(
            visible_verdicts=("supported",),
            visible_currency=("current",),
            conflict_behavior="refuse_on_conflict",
        ),
        default_budgets=QueryBudgets(max_results=1, max_traversal_depth=0),
        maximum_budgets=QueryBudgets(max_results=1, max_traversal_depth=0),
    )


def _make_settle_mandate(
    name: str,
    *,
    line: LineSpec,
    claim_types: tuple[ClaimType, ...],
    value_bounds: dict[str, MandateValueCondition] | None = None,
    binding_roles: dict[str, str] | None = None,
    condition_query: QueryDefinition | None = None,
    fixed_note: str = "keep-me",
) -> ProcedureMandate:
    scopes = tuple(
        MandateClaimScope(
            claim_type=ArtifactPin(
                role="claim-type",
                target=ct.identity,
                artifact_digest=claim_type_digest(ct).tagged,
            ),
            changes=scope_changes("create", "revise"),
            binding_subject_role=(binding_roles or {}).get(ct.predicate, "subject"),  # type: ignore[arg-type]
            value=(value_bounds or {}).get(ct.predicate),
        )
        for ct in sorted(claim_types, key=lambda item: item.identity.qualified.encode("utf-8"))
    )
    condition = (
        None
        if condition_query is None
        else MandateCondition(
            query=ArtifactPin(
                role="condition-query",
                target=condition_query.identity,
                artifact_digest=query_definition_digest(condition_query).tagged,
            ),
            binding_parameter="item_id",
            fixed_parameters={"note": fixed_note},
            required_fields=("status",),
            fallback="propose",
        )
    )
    return procedure_mandate(
        name,
        line=ArtifactPin(
            role="line",
            target=line.identity,
            artifact_digest=line_spec_digest(line).tagged,
        ),
        grants="settle",
        namespace=("claims",),
        scope=scopes,
        condition=condition,
    )


def _seed_world(
    tmp_path: Path,
    *,
    claim_types: tuple[ClaimType, ...],
    mandates: tuple[
        tuple[
            str,
            tuple[str, ...],
            dict[str, MandateValueCondition] | None,
            dict[str, str] | None,
            bool,
        ],
        ...,
    ],
    subjects: tuple[tuple[str, str], ...] = ((SUBJECT_KIND, "wi-1"), (SUBJECT_KIND, "wi-2")),
) -> tuple[
    PlaybillInstance,
    object,
    AuthoringIntentCoordinator,
    LineSpec,
    AcceptedProcedure,
    QueryDefinition,
]:
    instance, owner = initialize_local(tmp_path)
    tree = instance.tree_at(instance.accepted_coordinate().git_oid)
    for contract_name in (CONTRACT_A, CONTRACT_B):
        contract = _capture_contract(contract_name)
        tree[capture_contract_path(contract_name)] = render_capture_contract(contract)
    for kind, sid in subjects:
        shell = SubjectShell(
            identity=ArtifactIdentity(kind="Subject", name=f"{kind}/{sid}"),
            subject_kind=kind,
            subject_id=sid,
        )
        tree[subject_path(kind, sid)] = render_subject(shell)
    by_pred: dict[str, ClaimType] = {}
    for ct in claim_types:
        by_pred[ct.predicate] = ct
        tree[claim_type_path(ct.predicate)] = render_claim_type(ct)
    proc = _make_procedure()
    tree.update(procedure_members(proc.procedure))
    line = _make_line(proc, name="triage-line")
    tree[line_spec_path(line.identity.name)] = render_line_spec(line)
    query = _make_condition_query("triage.cond", claim_types[0].predicate)
    if any(with_cond for _, _, _, _, with_cond in mandates):
        tree[query_definition_path(query.identity.name)] = render_query_definition(query)
    first_digest = claim_type_digest(claim_types[0]).tagged
    for m_name, preds, bounds, roles, with_cond in mandates:
        mandate = _make_settle_mandate(
            m_name,
            line=line,
            claim_types=tuple(by_pred[p] for p in preds),
            value_bounds=bounds,
            binding_roles=roles,
            condition_query=query if with_cond else None,
            # Embed a digest-looking literal equal to an old ClaimType digest to prove
            # typed reference rewriting never mutates user values.
            fixed_note=first_digest,
        )
        tree[procedure_mandate_path(m_name)] = render_procedure_mandate(mandate)
    _accept_tree(
        instance,
        owner,
        tree,
        timestamp="2026-08-21T12:00:00.000000Z",
        proposal_name="seed-shared-mandate-world",
    )
    return instance, owner, _coordinator(instance), line, proc, query


def _digest_fields(
    model: type[BaseModel],
    prefix: tuple[str, ...] = (),
    seen: frozenset[type[BaseModel]] = frozenset(),
) -> set[tuple[str, ...]]:
    found: set[tuple[str, ...]] = set()
    if model in seen:
        return found
    for name, field in model.model_fields.items():
        path = (*prefix, name)
        if name.endswith(("_digest", "_digests")) and name != "predecessor_digest":
            found.add(path)
        stack = [field.annotation]
        while stack:
            annotation = stack.pop()
            if isinstance(annotation, type) and issubclass(annotation, BaseModel):
                found |= _digest_fields(annotation, path, seen | {model})
            stack.extend(typing.get_args(annotation))
    return found


def test_reference_table_covers_procedure_mandates_and_lines_without_touching_user_values() -> None:
    for prefix, model in (
        ("procedure-mandates/", ProcedureMandate),
        ("lines/", LineSpec),
    ):
        table = {
            tuple(step for step in steps if not step.startswith("*"))
            for steps in REFERENCE_FIELDS[prefix]
        }
        assert table == _digest_fields(model), prefix

    old_ct = "sha256:" + "1" * 64
    new_ct = "sha256:" + "2" * 64
    old_line = "sha256:" + "3" * 64
    new_line = "sha256:" + "4" * 64
    old_query = "sha256:" + "5" * 64
    new_query = "sha256:" + "6" * 64
    old_proc = "sha256:" + "7" * 64
    new_proc = "sha256:" + "8" * 64
    old_build = "sha256:" + "9" * 64
    new_build = "sha256:" + "a" * 64

    mandate = procedure_mandate(
        "m",
        line=ArtifactPin(
            role="line",
            target=ArtifactIdentity(kind="Line", name="triage-line"),
            artifact_digest=old_line,
        ),
        grants="settle",
        scope=(
            MandateClaimScope(
                claim_type=ArtifactPin(
                    role="claim-type",
                    target=ArtifactIdentity(kind="ClaimType", name="project.work_item.alpha"),
                    artifact_digest=old_ct,
                ),
                changes=scope_changes("revise"),
                value=MandateValueCondition(to=(old_ct,)),
            ),
        ),
        condition=MandateCondition(
            query=ArtifactPin(
                role="condition-query",
                target=ArtifactIdentity(kind="QueryDefinition", name="triage.cond"),
                artifact_digest=old_query,
            ),
            binding_parameter="item_id",
            fixed_parameters={"literal_digest": old_ct},
            required_fields=("status",),
            fallback="propose",
        ),
    )
    mandate_payload = mandate.model_dump(mode="json")
    assert set(referenced_digests("procedure-mandates/m.json", mandate_payload)) == {
        old_line,
        old_ct,
        old_query,
    }
    moved_mandate = move_references(
        "procedure-mandates/m.json",
        mandate_payload,
        {old_ct: new_ct, old_line: new_line, old_query: new_query},
    )
    assert moved_mandate["line"]["artifact_digest"] == new_line
    assert moved_mandate["scope"][0]["claim_type"]["artifact_digest"] == new_ct
    assert moved_mandate["condition"]["query"]["artifact_digest"] == new_query
    # Literal user values holding the exact old digest string must NEVER be rewritten.
    assert moved_mandate["scope"][0]["value"]["to"] == [old_ct]
    assert moved_mandate["condition"]["fixed_parameters"]["literal_digest"] == old_ct

    proc = _make_procedure()
    line = line_spec(
        "triage-line",
        procedure=ArtifactPin(
            role="procedure",
            target=proc.procedure.identity,
            artifact_digest=old_proc,
        ),
        parameters={"literal_digest": old_proc, "build_literal": old_build},
        bindings={
            "fetch": LineBinding(
                build=ArtifactPin(
                    role="provider",
                    target=ArtifactIdentity(kind="Provider", name="acme.fetch"),
                    artifact_digest=old_build,
                ),
                operation="fetch",
            )
        },
        max_authority="settle",
        budgets=line_budgets(caps=proc.procedure.definition.hard_caps),
    )
    line_payload = line.model_dump(mode="json")
    assert set(referenced_digests("lines/triage-line.json", line_payload)) == {old_proc, old_build}
    moved_line = move_references(
        "lines/triage-line.json",
        line_payload,
        {old_proc: new_proc, old_build: new_build},
    )
    assert moved_line["procedure"]["artifact_digest"] == new_proc
    assert moved_line["bindings"]["fetch"]["build"]["artifact_digest"] == new_build
    assert moved_line["parameters"] == {"literal_digest": old_proc, "build_literal": old_build}


@pytest.mark.parametrize("reverse_order", [False, True])
def test_two_carry_all_successions_sharing_mandate_succeed_in_both_root_orders(
    tmp_path: Path,
    reverse_order: bool,
) -> None:
    pred_a = "project.work_item.alpha"
    pred_b = "project.work_item.beta"
    pred_keep = "project.work_item.gamma"
    ct_a = _make_claim_type(pred_a)
    ct_b = _make_claim_type(pred_b)
    ct_keep = _make_claim_type(pred_keep)
    bounds = {
        pred_a: MandateValueCondition(from_=("a",), to=("b",)),
        pred_b: MandateValueCondition(to=("b", "c")),
    }
    instance, owner, coordinator, line, proc, query = _seed_world(
        tmp_path,
        claim_types=(ct_a, ct_b, ct_keep),
        mandates=(("shared", (pred_a, pred_b, pred_keep), bounds, None, True),),
    )
    tree_before = instance.tree_at(instance.accepted_coordinate().git_oid)
    m_path = procedure_mandate_path("shared")
    mandate_before = parse_procedure_mandate_any(tree_before[m_path], path=m_path)
    mandate_before_digest = procedure_mandate_digest(mandate_before).tagged
    old_a_digest = claim_type_digest(ct_a).tagged
    old_keep_digest = claim_type_digest(ct_keep).tagged
    query_before_bytes = tree_before[query_definition_path(query.identity.name)]
    proc_before_bytes = tree_before[proc.path]

    succ_a = ct_a.model_copy(
        update={
            "evidence_admission_policy": _evidence_policy(CONTRACT_A, CONTRACT_B),
            "lifecycle": ArtifactLifecycle(predecessor_digest=old_a_digest),
        }
    )
    succ_b = ct_b.model_copy(
        update={
            "evidence_admission_policy": _evidence_policy(CONTRACT_A, CONTRACT_B),
            "lifecycle": ArtifactLifecycle(predecessor_digest=claim_type_digest(ct_b).tagged),
        }
    )

    # Verify direct multi-root closure is byte-identical in both (A, B) and (B, A) root orders.
    changed = {
        claim_type_path(pred_a): render_claim_type(succ_a),
        claim_type_path(pred_b): render_claim_type(succ_b),
    }
    roots = (ct_b.identity, ct_a.identity) if reverse_order else (ct_a.identity, ct_b.identity)
    inv_one = dependent_closure_inventory(
        tree_before, roots=roots, fixed_paths=frozenset(changed), by_name=True
    )
    inv_other = dependent_closure_inventory(
        tree_before, roots=tuple(reversed(roots)), fixed_paths=frozenset(changed), by_name=True
    )
    assert [item.path for item in inv_one] == [m_path]
    assert [item.path for item in inv_other] == [m_path]
    writes_one, norm_one = build_dependent_closure_candidate(
        tree=tree_before,
        changed=changed,
        inventory=inv_one,
        dispositions=(
            ClaimTypeDependentDisposition(
                identity=mandate_before.identity, disposition="successor"
            ),
        ),
    )
    writes_other, norm_other = build_dependent_closure_candidate(
        tree=tree_before,
        changed=changed,
        inventory=inv_other,
        dispositions=(
            ClaimTypeDependentDisposition(
                identity=mandate_before.identity, disposition="successor"
            ),
        ),
    )
    assert writes_one == writes_other
    assert norm_one == norm_other

    # Full change-set lowering + proposal evaluation + acceptance in one generation.
    actor = AuthenticatedActor(actor_id="owner")
    members = (
        (
            ClaimTypeSuccessionMember(successor=succ_b, carry_all=True),
            ClaimTypeSuccessionMember(successor=succ_a, carry_all=True),
        )
        if reverse_order
        else (
            ClaimTypeSuccessionMember(successor=succ_a, carry_all=True),
            ClaimTypeSuccessionMember(successor=succ_b, carry_all=True),
        )
    )
    generations_before = len(instance.accepted_history())
    intent = coordinator.create(
        actor=actor,
        payload=_change_set(*members),
        canonical_timestamp=TIMESTAMP,
    ).intent
    _accept(instance, owner, coordinator, intent.intent_id, actor)

    assert len(instance.accepted_history()) == generations_before + 1
    tree_after = instance.tree_at(instance.accepted_coordinate().git_oid)
    mandate_after = parse_procedure_mandate_any(tree_after[m_path], path=m_path)
    assert mandate_after.lifecycle.state == "live"
    assert mandate_after.lifecycle.predecessor_digest == mandate_before_digest
    assert mandate_after.grants == "settle"
    assert mandate_after.line == mandate_before.line
    assert mandate_after.namespace == mandate_before.namespace
    assert mandate_after.valid_from == mandate_before.valid_from
    assert mandate_after.expires_at == mandate_before.expires_at
    assert mandate_after.condition == mandate_before.condition
    assert mandate_after.condition is not None
    assert mandate_after.condition.fixed_parameters["note"] == old_a_digest

    pins_by_pred = {item.claim_type.target.name: item for item in mandate_after.scope}
    assert pins_by_pred[pred_a].claim_type.artifact_digest == claim_type_digest(succ_a).tagged
    assert pins_by_pred[pred_b].claim_type.artifact_digest == claim_type_digest(succ_b).tagged
    assert pins_by_pred[pred_keep].claim_type.artifact_digest == old_keep_digest
    assert pins_by_pred[pred_a].value == bounds[pred_a]
    assert pins_by_pred[pred_b].value == bounds[pred_b]
    assert pins_by_pred[pred_a].changes == scope_changes("create", "revise")

    # By-name Query and Procedure stay out of the migration closure.
    assert tree_after[query_definition_path(query.identity.name)] == query_before_bytes
    assert tree_after[proc.path] == proc_before_bytes

    # Full replay matches byte-identically.
    reopened = PlaybillInstance.open(instance.root, trust_root=instance.trust_root)
    assert reopened.accepted_coordinate() == instance.accepted_coordinate()
    assert reopened.tree_at(reopened.accepted_coordinate().git_oid) == tree_after


def test_eleven_carry_all_successions_sharing_two_mandates_land_atomically(
    tmp_path: Path,
) -> None:
    preds = tuple(f"project.work_item.f{idx:02d}" for idx in range(1, 12))
    claim_types = tuple(_make_claim_type(pred) for pred in preds)
    instance, owner, coordinator, _line, _proc, _query = _seed_world(
        tmp_path,
        claim_types=claim_types,
        mandates=(
            ("mandate-a", preds[:6], None, None, True),
            ("mandate-b", preds[5:], None, None, False),
        ),
    )
    tree_before = instance.tree_at(instance.accepted_coordinate().git_oid)
    before_digests = {
        name: procedure_mandate_digest(
            parse_procedure_mandate_any(
                tree_before[procedure_mandate_path(name)], path=procedure_mandate_path(name)
            )
        ).tagged
        for name in ("mandate-a", "mandate-b")
    }
    successors: dict[str, ClaimType] = {}
    members = []
    for ct in claim_types:
        succ = ct.model_copy(
            update={
                "evidence_admission_policy": _evidence_policy(CONTRACT_A, CONTRACT_B),
                "lifecycle": ArtifactLifecycle(predecessor_digest=claim_type_digest(ct).tagged),
            }
        )
        successors[ct.predicate] = succ
        members.append(ClaimTypeSuccessionMember(successor=succ, carry_all=True))

    actor = AuthenticatedActor(actor_id="owner")
    generations_before = len(instance.accepted_history())
    intent = coordinator.create(
        actor=actor,
        payload=_change_set(*members),
        canonical_timestamp=TIMESTAMP,
    ).intent
    _accept(instance, owner, coordinator, intent.intent_id, actor)

    assert len(instance.accepted_history()) == generations_before + 1
    tree_after = instance.tree_at(instance.accepted_coordinate().git_oid)
    for name, expected_preds in (("mandate-a", preds[:6]), ("mandate-b", preds[5:])):
        m_path = procedure_mandate_path(name)
        mandate = parse_procedure_mandate_any(tree_after[m_path], path=m_path)
        assert mandate.lifecycle.predecessor_digest == before_digests[name]
        assert mandate.grants == "settle"
        assert {
            item.claim_type.target.name: item.claim_type.artifact_digest for item in mandate.scope
        } == {pred: claim_type_digest(successors[pred]).tagged for pred in expected_preds}


def test_explicit_mandate_revision_coalesces_with_claimtype_succession_in_one_change_set(
    tmp_path: Path,
) -> None:
    pred_a = "project.work_item.alpha"
    pred_b = "project.work_item.beta"
    ct_a = _make_claim_type(pred_a)
    ct_b = _make_claim_type(pred_b)
    instance, owner, coordinator, line, _proc, _query = _seed_world(
        tmp_path,
        claim_types=(ct_a, ct_b),
        mandates=(("shared", (pred_a, pred_b), None, None, False),),
    )
    tree_before = instance.tree_at(instance.accepted_coordinate().git_oid)
    mandate_before = parse_procedure_mandate_any(
        tree_before[procedure_mandate_path("shared")], path=procedure_mandate_path("shared")
    )
    mandate_before_digest = procedure_mandate_digest(mandate_before).tagged
    generations_before = len(instance.accepted_history())

    succ_a = ct_a.model_copy(
        update={
            "evidence_admission_policy": _evidence_policy(CONTRACT_A, CONTRACT_B),
            "lifecycle": ArtifactLifecycle(predecessor_digest=claim_type_digest(ct_a).tagged),
        }
    )
    succ_b = ct_b.model_copy(
        update={
            "evidence_admission_policy": _evidence_policy(CONTRACT_A, CONTRACT_B),
            "lifecycle": ArtifactLifecycle(predecessor_digest=claim_type_digest(ct_b).tagged),
        }
    )
    explicit_mandate = ProcedureMandateAuthoringPayload(
        name="shared",
        line_name=line.identity.name,
        grants="settle",
        namespace=("claims",),
        valid_from=datetime(2026, 1, 1, tzinfo=UTC),
        expires_at=datetime(2028, 1, 1, tzinfo=UTC),
        scope=(
            MandateScopeAuthoring(
                claim_type=pred_a,
                changes=scope_changes("create", "revise"),
            ),
            MandateScopeAuthoring(
                claim_type=pred_b,
                changes=scope_changes("create", "revise"),
            ),
        ),
    )
    actor = AuthenticatedActor(actor_id="owner")
    payload = _change_set(
        ClaimTypeSuccessionMember(successor=succ_a, carry_all=True),
        ClaimTypeSuccessionMember(successor=succ_b, carry_all=True),
        explicit_mandate,
    )
    intent = coordinator.create(
        actor=actor,
        payload=payload,
        canonical_timestamp=TIMESTAMP,
    ).intent
    _accept(instance, owner, coordinator, intent.intent_id, actor)

    assert len(instance.accepted_history()) == generations_before + 1
    tree_after = instance.tree_at(instance.accepted_coordinate().git_oid)
    mandate_after = parse_procedure_mandate_any(
        tree_after[procedure_mandate_path("shared")], path=procedure_mandate_path("shared")
    )
    assert mandate_after.lifecycle.predecessor_digest == mandate_before_digest
    assert mandate_after.expires_at == datetime(2028, 1, 1, tzinfo=UTC)
    assert {
        item.claim_type.target.name: item.claim_type.artifact_digest for item in mandate_after.scope
    } == {
        pred_a: claim_type_digest(succ_a).tagged,
        pred_b: claim_type_digest(succ_b).tagged,
    }


def test_claimtype_enum_narrowing_with_explicit_mandate_update_succeeds_same_change_set(
    tmp_path: Path,
) -> None:
    pred_a = "project.work_item.alpha"
    ct_a = _make_claim_type(pred_a, value_type={"type": "string", "enum": ["a", "b", "c"]})
    instance, owner, coordinator, line, _proc, _query = _seed_world(
        tmp_path,
        claim_types=(ct_a,),
        mandates=(
            (
                "shared",
                (pred_a,),
                {pred_a: MandateValueCondition(to=("c",))},
                None,
                False,
            ),
        ),
    )
    tree_before = instance.tree_at(instance.accepted_coordinate().git_oid)
    mandate_before_digest = procedure_mandate_digest(
        parse_procedure_mandate_any(
            tree_before[procedure_mandate_path("shared")], path=procedure_mandate_path("shared")
        )
    ).tagged
    narrowed_a = ct_a.model_copy(
        update=claim_type_changes(
            value_type={"type": "string", "enum": ["a", "b"]},
            lifecycle=ArtifactLifecycle(predecessor_digest=claim_type_digest(ct_a).tagged),
        )
    )
    updated_mandate = ProcedureMandateAuthoringPayload(
        name="shared",
        line_name=line.identity.name,
        grants="settle",
        namespace=("claims",),
        valid_from=datetime(2026, 1, 1, tzinfo=UTC),
        expires_at=datetime(2028, 1, 1, tzinfo=UTC),
        scope=(
            MandateScopeAuthoring(
                claim_type=pred_a,
                changes=scope_changes("create", "revise"),
                value=MandateValueCondition(to=("b",)),
            ),
        ),
    )
    actor = AuthenticatedActor(actor_id="owner")
    intent = coordinator.create(
        actor=actor,
        payload=_change_set(
            ClaimTypeSuccessionMember(successor=narrowed_a, carry_all=True),
            updated_mandate,
        ),
        canonical_timestamp=TIMESTAMP,
    ).intent
    _accept(instance, owner, coordinator, intent.intent_id, actor)

    tree_after = instance.tree_at(instance.accepted_coordinate().git_oid)
    mandate_after = parse_procedure_mandate_any(
        tree_after[procedure_mandate_path("shared")], path=procedure_mandate_path("shared")
    )
    assert mandate_after.lifecycle.predecessor_digest == mandate_before_digest
    assert mandate_after.scope[0].claim_type.artifact_digest == claim_type_digest(narrowed_a).tagged
    assert mandate_after.scope[0].value == MandateValueCondition(to=("b",))


def test_claimtype_retire_and_carry_with_explicit_mandate_scope_update_succeeds_same_change_set(
    tmp_path: Path,
) -> None:
    pred_a = "project.work_item.alpha"
    pred_b = "project.work_item.beta"
    ct_a = _make_claim_type(pred_a)
    ct_b = _make_claim_type(pred_b)
    instance, owner, coordinator, line, _proc, _query = _seed_world(
        tmp_path,
        claim_types=(ct_a, ct_b),
        mandates=(("shared", (pred_a, pred_b), None, None, False),),
    )
    retired_a = ct_a.model_copy(
        update={
            "lifecycle": ArtifactLifecycle(
                state="retired", predecessor_digest=claim_type_digest(ct_a).tagged
            )
        }
    )
    succ_b = ct_b.model_copy(
        update={
            "description": "Updated beta.",
            "lifecycle": ArtifactLifecycle(predecessor_digest=claim_type_digest(ct_b).tagged),
        }
    )
    updated_mandate = ProcedureMandateAuthoringPayload(
        name="shared",
        line_name=line.identity.name,
        grants="settle",
        namespace=("claims",),
        valid_from=datetime(2026, 1, 1, tzinfo=UTC),
        expires_at=datetime(2028, 1, 1, tzinfo=UTC),
        scope=(
            MandateScopeAuthoring(
                claim_type=pred_b,
                changes=scope_changes("create", "revise"),
            ),
        ),
    )
    actor = AuthenticatedActor(actor_id="owner")
    intent = coordinator.create(
        actor=actor,
        payload=_change_set(
            ClaimTypeSuccessionMember(successor=retired_a, retire_dependents="superseded"),
            ClaimTypeSuccessionMember(successor=succ_b, carry_all=True),
            updated_mandate,
        ),
        canonical_timestamp=TIMESTAMP,
    ).intent
    _accept(instance, owner, coordinator, intent.intent_id, actor)

    tree_after = instance.tree_at(instance.accepted_coordinate().git_oid)
    mandate_after = parse_procedure_mandate_any(
        tree_after[procedure_mandate_path("shared")], path=procedure_mandate_path("shared")
    )
    assert mandate_after.lifecycle.state == "live"
    assert [s.claim_type.target.name for s in mandate_after.scope] == [pred_b]
    assert mandate_after.scope[0].claim_type.artifact_digest == claim_type_digest(succ_b).tagged


def test_claimtype_succession_with_explicit_line_and_mandate_revision_succeeds_same_change_set(
    tmp_path: Path,
) -> None:
    from cruxible_client.contracts.procedures.line_specs import LineBudgetsInput, parse_line_spec

    pred_a = "project.work_item.alpha"
    ct_a = _make_claim_type(pred_a)
    instance, owner, coordinator, line, proc, _query = _seed_world(
        tmp_path,
        claim_types=(ct_a,),
        mandates=(("shared", (pred_a,), None, None, False),),
    )
    tree_before = instance.tree_at(instance.accepted_coordinate().git_oid)
    mandate_before_digest = procedure_mandate_digest(
        parse_procedure_mandate_any(
            tree_before[procedure_mandate_path("shared")], path=procedure_mandate_path("shared")
        )
    ).tagged
    succ_a = ct_a.model_copy(
        update={
            "description": "Updated alpha.",
            "lifecycle": ArtifactLifecycle(predecessor_digest=claim_type_digest(ct_a).tagged),
        }
    )
    edited_line = LineAuthoringPayload(
        name=line.identity.name,
        procedure_name=proc.procedure.identity.name,
        max_authority="settle",
        budgets=LineBudgetsInput(
            max_wall_clock_microseconds=line.budgets.max_wall_clock_microseconds - 1,
        ),
    )
    # Ruling C3: a Line edit carries its Mandate as propose-only in the same
    # change set; ClaimType succession + Line edit + explicit propose Mandate
    # all coalesce in one generation with predecessor anchored to base.
    updated_mandate = ProcedureMandateAuthoringPayload(
        name="shared",
        line_name=line.identity.name,
        grants="propose",
        namespace=("claims",),
        valid_from=datetime(2026, 1, 1, tzinfo=UTC),
        expires_at=datetime(2028, 1, 1, tzinfo=UTC),
    )
    actor = AuthenticatedActor(actor_id="owner")
    intent = coordinator.create(
        actor=actor,
        payload=_change_set(
            ClaimTypeSuccessionMember(successor=succ_a, carry_all=True),
            edited_line,
            updated_mandate,
        ),
        canonical_timestamp=TIMESTAMP,
    ).intent
    _accept(instance, owner, coordinator, intent.intent_id, actor)

    tree_after = instance.tree_at(instance.accepted_coordinate().git_oid)
    line_after = parse_line_spec(
        tree_after[line_spec_path(line.identity.name)], path=line_spec_path(line.identity.name)
    )
    mandate_after = parse_procedure_mandate_any(
        tree_after[procedure_mandate_path("shared")], path=procedure_mandate_path("shared")
    )
    assert mandate_after.lifecycle.predecessor_digest == mandate_before_digest
    assert mandate_after.grants == "propose"
    assert mandate_after.line.artifact_digest == line_spec_digest(line_after).tagged
    assert mandate_after.expires_at == datetime(2028, 1, 1, tzinfo=UTC)


def test_claimtype_succession_conflicting_disposition_and_duplicate_mandates_still_refuse(
    tmp_path: Path,
) -> None:
    pred_a = "project.work_item.alpha"
    ct_a = _make_claim_type(pred_a)
    instance, _owner, coordinator, line, _proc, _query = _seed_world(
        tmp_path,
        claim_types=(ct_a,),
        mandates=(("shared", (pred_a,), None, None, False),),
    )
    succ_a = ct_a.model_copy(
        update={
            "description": "Updated alpha.",
            "lifecycle": ArtifactLifecycle(predecessor_digest=claim_type_digest(ct_a).tagged),
        }
    )
    explicit_mandate = ProcedureMandateAuthoringPayload(
        name="shared",
        line_name=line.identity.name,
        grants="settle",
        namespace=("claims",),
        valid_from=datetime(2026, 1, 1, tzinfo=UTC),
        expires_at=datetime(2028, 1, 1, tzinfo=UTC),
        scope=(
            MandateScopeAuthoring(
                claim_type=pred_a,
                changes=scope_changes("create", "revise"),
            ),
        ),
    )
    actor = AuthenticatedActor(actor_id="owner")
    # Conflicting explicit disposition on the Mandate dependent refuses cleanly.
    conflict_intent = coordinator.create(
        actor=actor,
        payload=_change_set(
            ClaimTypeSuccessionMember(
                successor=succ_a,
                dependents=(
                    ClaimTypeSuccessionDependent(
                        identity=ArtifactIdentity(kind="ProcedureMandate", name="shared"),
                        disposition="retire",
                    ),
                ),
            ),
            explicit_mandate,
        ),
        canonical_timestamp=TIMESTAMP,
    ).intent
    with pytest.raises(AuthoringLoweringError) as conflict_err:
        lower_authoring(instance, intent=conflict_intent, actor_id="owner")
    assert conflict_err.value.code == "cruxible.authoring.claim_type_succession_dependent_invalid"

    # Duplicate explicit Mandate members targeting the same identity still refuse.
    second_mandate = explicit_mandate.model_copy(
        update={"expires_at": datetime(2029, 1, 1, tzinfo=UTC)}
    )
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match="must be unique"):
        _change_set(
            ClaimTypeSuccessionMember(successor=succ_a, carry_all=True),
            explicit_mandate,
            second_mandate,
        )

    # Real path collision (defining and succeeding the same ClaimType in one set) still refuses.
    from cruxible_client.contracts.authoring.models import ClaimTypeAuthoringPayload

    dup_intent = coordinator.create(
        actor=actor,
        payload=_change_set(
            ClaimTypeAuthoringPayload(claim_type=ct_a),
            ClaimTypeSuccessionMember(successor=succ_a, carry_all=True),
        ),
        canonical_timestamp=TIMESTAMP,
    ).intent
    with pytest.raises(AuthoringLoweringError) as dup_err:
        lower_authoring(instance, intent=dup_intent, actor_id="owner")
    assert dup_err.value.code == "cruxible.authoring.change_set_member_path_collision"


def test_carried_mandate_revalidation_refuses_removed_enum_value(tmp_path: Path) -> None:
    pred_a = "project.work_item.alpha"
    pred_b = "project.work_item.beta"
    ct_a = _make_claim_type(pred_a, value_type={"type": "string", "enum": ["a", "b", "c"]})
    ct_b = _make_claim_type(pred_b, value_type={"type": "string", "enum": ["a", "b", "c"]})
    instance, _owner, coordinator, _line, _proc, _query = _seed_world(
        tmp_path,
        claim_types=(ct_a, ct_b),
        mandates=(
            (
                "shared",
                (pred_a, pred_b),
                {pred_a: MandateValueCondition(to=("c",))},
                None,
                False,
            ),
        ),
    )
    narrowed_a = ct_a.model_copy(
        update=claim_type_changes(
            value_type={"type": "string", "enum": ["a", "b"]},
            lifecycle=ArtifactLifecycle(predecessor_digest=claim_type_digest(ct_a).tagged),
        )
    )
    edited_b = ct_b.model_copy(
        update={
            "description": "Updated description.",
            "lifecycle": ArtifactLifecycle(predecessor_digest=claim_type_digest(ct_b).tagged),
        }
    )

    # Direct multi-root builder revalidates carried Mandate and refuses removed enum member.
    tree = instance.tree_at(instance.accepted_coordinate().git_oid)
    changed = {
        claim_type_path(pred_a): render_claim_type(narrowed_a),
        claim_type_path(pred_b): render_claim_type(edited_b),
    }
    inv = dependent_closure_inventory(
        tree, roots=(ct_a.identity, ct_b.identity), fixed_paths=frozenset(changed), by_name=True
    )
    with pytest.raises(ClaimTypeMigrationDependentInvalid) as direct:
        build_dependent_closure_candidate(
            tree=tree,
            changed=changed,
            inventory=inv,
            dispositions=tuple(
                ClaimTypeDependentDisposition(identity=item.identity, disposition="successor")
                for item in inv
            ),
        )
    assert direct.value.law_code == "cruxible.procedure_mandate.value_condition_member_unknown"

    # Preflight surfaces the exact Mandate refusal code.
    actor = AuthenticatedActor(actor_id="owner")
    intent = coordinator.create(
        actor=actor,
        payload=_change_set(
            ClaimTypeSuccessionMember(successor=narrowed_a, carry_all=True),
            ClaimTypeSuccessionMember(successor=edited_b, carry_all=True),
        ),
        canonical_timestamp=TIMESTAMP,
    ).intent
    preflight = coordinator.preflight(intent.intent_id, actor=actor)
    assert preflight.verdict == "refused"
    codes = {diag.code for diag in preflight.frontier.diagnostics}
    assert "cruxible.procedure_mandate.value_condition_member_unknown" in codes


def test_carried_mandate_revalidation_refuses_lost_object_binding_role(tmp_path: Path) -> None:
    pred_link = "project.work_item.owner_ref"
    ct_link = _make_claim_type(pred_link, value_type=(SUBJECT_KIND,))
    instance, _owner, coordinator, _line, _proc, _query = _seed_world(
        tmp_path,
        claim_types=(ct_link,),
        mandates=(("shared", (pred_link,), None, {pred_link: "object"}, False),),
    )
    literal_succ = ct_link.model_copy(
        update=claim_type_changes(
            value_type={"type": "string"},
            lifecycle=ArtifactLifecycle(predecessor_digest=claim_type_digest(ct_link).tagged),
        )
    )
    actor = AuthenticatedActor(actor_id="owner")
    intent = coordinator.create(
        actor=actor,
        payload=_change_set(ClaimTypeSuccessionMember(successor=literal_succ, carry_all=True)),
        canonical_timestamp=TIMESTAMP,
    ).intent
    preflight = coordinator.preflight(intent.intent_id, actor=actor)
    assert preflight.verdict == "refused"
    codes = {diag.code for diag in preflight.frontier.diagnostics}
    assert "cruxible.procedure_mandate.binding_role_unavailable" in codes


def test_conflicting_retire_and_carry_on_shared_mandate_refuses(tmp_path: Path) -> None:
    pred_a = "project.work_item.alpha"
    pred_b = "project.work_item.beta"
    ct_a = _make_claim_type(pred_a)
    ct_b = _make_claim_type(pred_b)
    instance, _owner, coordinator, _line, _proc, _query = _seed_world(
        tmp_path,
        claim_types=(ct_a, ct_b),
        mandates=(("shared", (pred_a, pred_b), None, None, False),),
    )
    retired_a = ct_a.model_copy(
        update={
            "lifecycle": ArtifactLifecycle(
                state="retired", predecessor_digest=claim_type_digest(ct_a).tagged
            )
        }
    )
    carried_b = ct_b.model_copy(
        update={
            "description": "Updated.",
            "lifecycle": ArtifactLifecycle(predecessor_digest=claim_type_digest(ct_b).tagged),
        }
    )
    actor = AuthenticatedActor(actor_id="owner")
    intent = coordinator.create(
        actor=actor,
        payload=_change_set(
            ClaimTypeSuccessionMember(successor=retired_a, retire_dependents="superseded"),
            ClaimTypeSuccessionMember(successor=carried_b, carry_all=True),
        ),
        canonical_timestamp=TIMESTAMP,
    ).intent
    with pytest.raises(AuthoringLoweringError) as raised:
        lower_authoring(instance, intent=intent, actor_id="owner")
    error = raised.value
    assert error.code == "cruxible.authoring.claim_type_succession_dependent_invalid"
    assert "disagree on the disposition" in error.message
    assert "ProcedureMandate:shared" in error.message
    assert isinstance(error.repairs[0].replacement, dict)
    assert error.repairs[0].replacement["path"] == procedure_mandate_path("shared")


def test_compatible_retirements_sharing_mandate_retire_it_once(tmp_path: Path) -> None:
    pred_a = "project.work_item.alpha"
    pred_b = "project.work_item.beta"
    ct_a = _make_claim_type(pred_a)
    ct_b = _make_claim_type(pred_b)
    instance, owner, coordinator, _line, _proc, _query = _seed_world(
        tmp_path,
        claim_types=(ct_a, ct_b),
        mandates=(("shared", (pred_a, pred_b), None, None, False),),
    )
    tree_before = instance.tree_at(instance.accepted_coordinate().git_oid)
    m_path = procedure_mandate_path("shared")
    before_digest = procedure_mandate_digest(
        parse_procedure_mandate_any(tree_before[m_path], path=m_path)
    ).tagged
    retired_a = ct_a.model_copy(
        update={
            "lifecycle": ArtifactLifecycle(
                state="retired", predecessor_digest=claim_type_digest(ct_a).tagged
            )
        }
    )
    retired_b = ct_b.model_copy(
        update={
            "lifecycle": ArtifactLifecycle(
                state="retired", predecessor_digest=claim_type_digest(ct_b).tagged
            )
        }
    )
    actor = AuthenticatedActor(actor_id="owner")
    intent = coordinator.create(
        actor=actor,
        payload=_change_set(
            ClaimTypeSuccessionMember(successor=retired_a, retire_dependents="superseded"),
            ClaimTypeSuccessionMember(successor=retired_b, retire_dependents="superseded"),
        ),
        canonical_timestamp=TIMESTAMP,
    ).intent
    _accept(instance, owner, coordinator, intent.intent_id, actor)

    tree_after = instance.tree_at(instance.accepted_coordinate().git_oid)
    mandate_after = parse_procedure_mandate_any(tree_after[m_path], path=m_path)
    assert mandate_after.lifecycle.state == "retired"
    assert mandate_after.lifecycle.predecessor_digest == before_digest


@pytest.mark.parametrize("a_before_b", [True, False])
def test_multi_succession_with_re_author_retired_claims_and_shared_mandate(
    tmp_path: Path,
    a_before_b: bool,
) -> None:
    pred_a = "project.work_item.alpha"
    pred_b = "project.work_item.beta"
    ct_a = _make_claim_type(pred_a, value_type={"type": "string", "enum": ["a", "b", "c"]})
    ct_b = _make_claim_type(pred_b, value_type={"type": "string", "enum": ["a", "b", "c"]})
    instance, owner, coordinator, _line, _proc, _query = _seed_world(
        tmp_path,
        claim_types=(ct_a, ct_b),
        mandates=(
            (
                "shared",
                (pred_a, pred_b),
                {pred_a: MandateValueCondition(to=("a", "b"))},
                None,
                False,
            ),
        ),
    )
    actor = AuthenticatedActor(actor_id="owner")

    def _make_claim(
        pred: str,
        sid: str,
        val: str,
        revises: str | None = None,
        based_on: tuple[str, ...] | None = None,
    ) -> ClaimAuthoringPayload:
        return ClaimAuthoringPayload(
            statement=AuthoringClaimStatement(
                subject=SemanticAddress.whole_artifact(subject_path(SUBJECT_KIND, sid)),
                predicate=pred,
                object=LiteralClaimObject(value=val),
                role="observation",
            ),
            rationale="Recorded value.",
            source=SelfSourceBody(
                content_base64=base64.b64encode(f"{pred}: {val}\n".encode()).decode()
            ),
            revises=revises,
            based_on=based_on,
        )

    c_a1 = _make_claim(pred_a, "wi-1", "c")
    c_a2 = _make_claim(pred_a, "wi-2", "a")
    c_b1 = _make_claim(pred_b, "wi-1", "b")
    seed_intent = coordinator.create(
        actor=actor,
        payload=_change_set(c_a1, c_a2, c_b1),
        canonical_timestamp=TIMESTAMP,
    ).intent
    _accept(instance, owner, coordinator, seed_intent.intent_id, actor)
    minted = {
        item.member_identity: item.claim_id for item in seed_intent.change_set_claim_identities
    }
    id_a1 = minted[authoring_member_identity(c_a1)]
    id_a2 = minted[authoring_member_identity(c_a2)]
    id_b1 = minted[authoring_member_identity(c_b1)]

    # Retire c_a2 first so a retired Claim is also carried alongside re_author & Mandate.
    retire_intent = coordinator.create(
        actor=actor,
        payload=_change_set(ClaimRetirementMember(retires=id_a2, reason="was-wrong")),
        canonical_timestamp="2026-08-22T12:01:00.000000Z",
    ).intent
    _accept(instance, owner, coordinator, retire_intent.intent_id, actor)

    tree_before = instance.tree_at(instance.accepted_coordinate().git_oid)
    m_path = procedure_mandate_path("shared")
    mandate_before_digest = procedure_mandate_digest(
        parse_procedure_mandate_any(tree_before[m_path], path=m_path)
    ).tagged

    succ_a = ct_a.model_copy(
        update=claim_type_changes(
            value_type={"type": "string", "enum": ["a", "b"]},
            lifecycle=ArtifactLifecycle(predecessor_digest=claim_type_digest(ct_a).tagged),
        )
    )
    succ_b = ct_b.model_copy(
        update={
            "evidence_admission_policy": _evidence_policy(CONTRACT_A, CONTRACT_B),
            "lifecycle": ArtifactLifecycle(predecessor_digest=claim_type_digest(ct_b).tagged),
        }
    )
    # Drive both succession staging orders via cross-succession based_on!
    if a_before_b:
        re_authored_a1 = _make_claim(pred_a, "wi-1", "b", revises=id_a1)
        re_authored_b1 = _make_claim(pred_b, "wi-1", "a", revises=id_b1, based_on=(id_a1,))
    else:
        re_authored_a1 = _make_claim(pred_a, "wi-1", "b", revises=id_a1, based_on=(id_b1,))
        re_authored_b1 = _make_claim(pred_b, "wi-1", "a", revises=id_b1)

    intent = coordinator.create(
        actor=actor,
        payload=_change_set(
            ClaimTypeSuccessionMember(
                successor=succ_a,
                carry_all=True,
                dependents=(
                    ClaimTypeSuccessionDependent(
                        identity=ArtifactIdentity(kind="Claim", name=id_a1),
                        disposition="re_author",
                        successor_claim_id=id_a1,
                    ),
                ),
            ),
            ClaimTypeSuccessionMember(
                successor=succ_b,
                carry_all=True,
                dependents=(
                    ClaimTypeSuccessionDependent(
                        identity=ArtifactIdentity(kind="Claim", name=id_b1),
                        disposition="re_author",
                        successor_claim_id=id_b1,
                    ),
                ),
            ),
            re_authored_a1,
            re_authored_b1,
        ),
        canonical_timestamp="2026-08-22T12:02:00.000000Z",
    ).intent
    _accept(instance, owner, coordinator, intent.intent_id, actor)

    tree_after = instance.tree_at(instance.accepted_coordinate().git_oid)
    mandate_after = parse_procedure_mandate_any(tree_after[m_path], path=m_path)
    assert mandate_after.lifecycle.predecessor_digest == mandate_before_digest
    assert mandate_after.grants == "settle"
    assert {
        item.claim_type.target.name: item.claim_type.artifact_digest for item in mandate_after.scope
    } == {
        pred_a: claim_type_digest(succ_a).tagged,
        pred_b: claim_type_digest(succ_b).tagged,
    }
    claim_a1 = parse_claim(tree_after[claim_path(id_a1)], path=claim_path(id_a1))
    claim_a2 = parse_claim(tree_after[claim_path(id_a2)], path=claim_path(id_a2))
    claim_b1 = parse_claim(tree_after[claim_path(id_b1)], path=claim_path(id_b1))
    assert claim_a1.statement.object == LiteralClaimObject(value="b")
    assert claim_a2.lifecycle.state == "retired"
    assert claim_a2.statement.claim_type_digest == claim_type_digest(succ_a).tagged
    assert claim_b1.statement.object == LiteralClaimObject(value="a")
    if a_before_b:
        assert any(
            pin.role == "based-on"
            and pin.target.name == id_a1
            and pin.artifact_digest == claim_artifact_digest(claim_a1).tagged
            for pin in claim_b1.pins
        )
    else:
        assert any(
            pin.role == "based-on"
            and pin.target.name == id_b1
            and pin.artifact_digest == claim_artifact_digest(claim_b1).tagged
            for pin in claim_a1.pins
        )


def test_ordinary_succession_still_refuses_automatic_procedure_migration(tmp_path: Path) -> None:
    pred = "project.work_item.alpha"
    ct = _make_claim_type(pred)
    instance, _owner, _coordinator, _line, proc, _query = _seed_world(
        tmp_path,
        claim_types=(ct,),
        mandates=(),
    )
    tree = instance.tree_at(instance.accepted_coordinate().git_oid)
    succ = ct.model_copy(
        update={
            "description": "Updated.",
            "lifecycle": ArtifactLifecycle(predecessor_digest=claim_type_digest(ct).tagged),
        }
    )
    from cruxible_core.claims.claim_type_migrations import ClaimTypeMigrationInventoryItemV1

    proc_item = ClaimTypeMigrationInventoryItemV1(
        identity=proc.procedure.identity,
        path=proc.path,
        artifact_kind="procedure",
        current_artifact_digest=proc.artifact_digest,
        triggering_identity=ct.identity,
        dependency_edge_role="claim-type",
        permitted_dispositions=("retire", "successor"),
    )
    with pytest.raises(
        ClaimTypeMigrationDependentInvalid,
        match="automatic migration of Procedure dependent",
    ):
        build_dependent_closure_candidate(
            tree=tree,
            changed={claim_type_path(pred): render_claim_type(succ)},
            inventory=(proc_item,),
            dispositions=(
                ClaimTypeDependentDisposition(
                    identity=proc.procedure.identity, disposition="successor"
                ),
            ),
            move_graphs=False,
        )


def test_changed_line_cannot_silently_keep_settle_across_claimtype_succession(
    tmp_path: Path,
) -> None:
    pred_a = "project.work_item.alpha"
    ct_a = _make_claim_type(pred_a)
    instance, _owner, coordinator, line, proc, _query = _seed_world(
        tmp_path,
        claim_types=(ct_a,),
        mandates=(("shared", (pred_a,), None, None, False),),
    )
    succ_a = ct_a.model_copy(
        update={
            "description": "Updated.",
            "lifecycle": ArtifactLifecycle(predecessor_digest=claim_type_digest(ct_a).tagged),
        }
    )
    from cruxible_client.contracts.procedures.line_specs import LineBudgetsInput

    edited_line = LineAuthoringPayload(
        name=line.identity.name,
        procedure_name=proc.procedure.identity.name,
        max_authority="settle",
        budgets=LineBudgetsInput(
            max_wall_clock_microseconds=line.budgets.max_wall_clock_microseconds - 1,
        ),
    )
    actor = AuthenticatedActor(actor_id="owner")
    intent = coordinator.create(
        actor=actor,
        payload=_change_set(
            ClaimTypeSuccessionMember(successor=succ_a, carry_all=True),
            edited_line,
        ),
        canonical_timestamp=TIMESTAMP,
    ).intent
    preflight = coordinator.preflight(intent.intent_id, actor=actor)
    assert preflight.verdict == "refused"
    codes = {diag.code for diag in preflight.frontier.diagnostics}
    assert codes & {
        "cruxible.procedure_mandate.line_mismatch",
        "cruxible.procedure_mandate.successor_pair_required",
    }, codes


def test_multi_succession_carry_a_and_retire_b_based_on_a_preserves_based_on_pin(
    tmp_path: Path,
) -> None:
    """Retiring Claim B while carrying Claim A preserves B's based-on provenance pin."""

    pred_a = "project.work_item.alpha"
    pred_b = "project.work_item.beta"
    ct_a = _make_claim_type(pred_a)
    ct_b = _make_claim_type(pred_b)
    instance, owner, coordinator, _line, _proc, _query = _seed_world(
        tmp_path, claim_types=(ct_a, ct_b), mandates=()
    )
    actor = AuthenticatedActor(actor_id="owner")

    def _claim_payload(
        pred: str, val: str, *, based_on: tuple[str, ...] | None = None
    ) -> ClaimAuthoringPayload:
        return ClaimAuthoringPayload(
            statement=AuthoringClaimStatement(
                subject=SemanticAddress.whole_artifact(subject_path(SUBJECT_KIND, "wi-1")),
                predicate=pred,
                object=LiteralClaimObject(value=val),
                role="observation",
            ),
            rationale="Recorded value.",
            source=SelfSourceBody(
                content_base64=base64.b64encode(f"{pred}: {val}\n".encode()).decode()
            ),
            based_on=based_on,
        )

    c_a = _claim_payload(pred_a, "a")
    seed_a = coordinator.create(
        actor=actor, payload=_change_set(c_a), canonical_timestamp=TIMESTAMP
    ).intent
    _accept(instance, owner, coordinator, seed_a.intent_id, actor)
    id_a = {item.member_identity: item.claim_id for item in seed_a.change_set_claim_identities}[
        authoring_member_identity(c_a)
    ]

    c_b = _claim_payload(pred_b, "b", based_on=(id_a,))
    seed_b = coordinator.create(
        actor=actor,
        payload=_change_set(c_b),
        canonical_timestamp="2026-08-22T12:01:00.000000Z",
    ).intent
    _accept(instance, owner, coordinator, seed_b.intent_id, actor)
    id_b = {item.member_identity: item.claim_id for item in seed_b.change_set_claim_identities}[
        authoring_member_identity(c_b)
    ]

    tree_before = instance.tree_at(instance.accepted_coordinate().git_oid)
    claim_a_before = parse_claim(tree_before[claim_path(id_a)], path=claim_path(id_a))
    digest_a_before = claim_artifact_digest(claim_a_before).tagged

    succ_a = ct_a.model_copy(
        update={
            "description": "Carried type A.",
            "lifecycle": ArtifactLifecycle(predecessor_digest=claim_type_digest(ct_a).tagged),
        }
    )
    retired_b = ct_b.model_copy(
        update={
            "lifecycle": ArtifactLifecycle(
                state="retired", predecessor_digest=claim_type_digest(ct_b).tagged
            )
        }
    )
    intent = coordinator.create(
        actor=actor,
        payload=_change_set(
            ClaimTypeSuccessionMember(successor=succ_a, carry_all=True),
            ClaimTypeSuccessionMember(successor=retired_b, retire_dependents="superseded"),
        ),
        canonical_timestamp="2026-08-22T12:02:00.000000Z",
    ).intent
    _accept(instance, owner, coordinator, intent.intent_id, actor)

    tree_after = instance.tree_at(instance.accepted_coordinate().git_oid)
    claim_a_after = parse_claim(tree_after[claim_path(id_a)], path=claim_path(id_a))
    claim_b_after = parse_claim(tree_after[claim_path(id_b)], path=claim_path(id_b))
    assert claim_a_after.lifecycle.state == "live"
    assert claim_b_after.lifecycle.state == "retired"
    assert any(
        pin.role == "based-on"
        and pin.target.name == id_a
        and pin.artifact_digest == digest_a_before
        for pin in claim_b_after.pins
    )


def test_multi_succession_cross_based_on_history_does_not_create_false_cycle(
    tmp_path: Path,
) -> None:
    """B based-on A1 and later A2 based-on B carries both ClaimTypes without a false cycle."""

    pred_a = "project.work_item.alpha"
    pred_b = "project.work_item.beta"
    ct_a = _make_claim_type(pred_a)
    ct_b = _make_claim_type(pred_b)
    instance, owner, coordinator, _line, _proc, _query = _seed_world(
        tmp_path, claim_types=(ct_a, ct_b), mandates=()
    )
    actor = AuthenticatedActor(actor_id="owner")

    def _claim_payload(
        pred: str,
        val: str,
        *,
        revises: str | None = None,
        based_on: tuple[str, ...] | None = None,
    ) -> ClaimAuthoringPayload:
        return ClaimAuthoringPayload(
            statement=AuthoringClaimStatement(
                subject=SemanticAddress.whole_artifact(subject_path(SUBJECT_KIND, "wi-1")),
                predicate=pred,
                object=LiteralClaimObject(value=val),
                role="observation",
            ),
            rationale="Recorded value.",
            source=SelfSourceBody(
                content_base64=base64.b64encode(f"{pred}: {val}\n".encode()).decode()
            ),
            revises=revises,
            based_on=based_on,
        )

    c_a1 = _claim_payload(pred_a, "a")
    i1 = coordinator.create(
        actor=actor, payload=_change_set(c_a1), canonical_timestamp=TIMESTAMP
    ).intent
    _accept(instance, owner, coordinator, i1.intent_id, actor)
    id_a = {item.member_identity: item.claim_id for item in i1.change_set_claim_identities}[
        authoring_member_identity(c_a1)
    ]

    c_b1 = _claim_payload(pred_b, "b", based_on=(id_a,))
    i2 = coordinator.create(
        actor=actor,
        payload=_change_set(c_b1),
        canonical_timestamp="2026-08-22T12:01:00.000000Z",
    ).intent
    _accept(instance, owner, coordinator, i2.intent_id, actor)
    id_b = {item.member_identity: item.claim_id for item in i2.change_set_claim_identities}[
        authoring_member_identity(c_b1)
    ]

    c_a2 = _claim_payload(pred_a, "c", revises=id_a, based_on=(id_b,))
    i3 = coordinator.create(
        actor=actor,
        payload=_change_set(c_a2),
        canonical_timestamp="2026-08-22T12:02:00.000000Z",
    ).intent
    _accept(instance, owner, coordinator, i3.intent_id, actor)

    succ_a = ct_a.model_copy(
        update={
            "description": "Carried A.",
            "lifecycle": ArtifactLifecycle(predecessor_digest=claim_type_digest(ct_a).tagged),
        }
    )
    succ_b = ct_b.model_copy(
        update={
            "description": "Carried B.",
            "lifecycle": ArtifactLifecycle(predecessor_digest=claim_type_digest(ct_b).tagged),
        }
    )
    intent = coordinator.create(
        actor=actor,
        payload=_change_set(
            ClaimTypeSuccessionMember(successor=succ_a, carry_all=True),
            ClaimTypeSuccessionMember(successor=succ_b, carry_all=True),
        ),
        canonical_timestamp="2026-08-22T12:03:00.000000Z",
    ).intent
    _accept(instance, owner, coordinator, intent.intent_id, actor)

    tree_after = instance.tree_at(instance.accepted_coordinate().git_oid)
    assert (
        parse_claim(tree_after[claim_path(id_a)], path=claim_path(id_a)).statement.claim_type_digest
        == claim_type_digest(succ_a).tagged
    )
    assert (
        parse_claim(tree_after[claim_path(id_b)], path=claim_path(id_b)).statement.claim_type_digest
        == claim_type_digest(succ_b).tagged
    )


def test_standalone_migration_builder_forks_snapshot_tree_without_materializing_all_paths(
    tmp_path: Path,
) -> None:
    """build_claim_type_migration_candidate uses fork_tree rather than dict(tree)."""

    from cruxible_core.claims.claim_type_migrations import (
        build_claim_type_migration_candidate,
        claim_type_migration_inventory,
    )
    from cruxible_core.derived.derived_state import CandidateTree

    pred_a = "project.work_item.alpha"
    ct_a = _make_claim_type(pred_a)
    instance, _owner, _coordinator, _line, _proc, _query = _seed_world(
        tmp_path,
        claim_types=(ct_a,),
        mandates=(("shared", (pred_a,), None, None, False),),
    )
    snapshot = instance.immutable_tree_at(instance.accepted_coordinate().git_oid)
    succ_a = ct_a.model_copy(
        update={
            "description": "Updated without full tree scan.",
            "lifecycle": ArtifactLifecycle(predecessor_digest=claim_type_digest(ct_a).tagged),
        }
    )
    inventory = claim_type_migration_inventory(snapshot, root=ct_a.identity, by_name=True)
    candidate, normalized, warnings = build_claim_type_migration_candidate(
        tree=snapshot,
        type_path=claim_type_path(pred_a),
        successor=succ_a,
        inventory=inventory,
        dispositions=tuple(
            ClaimTypeDependentDisposition(identity=item.identity, disposition="successor")
            for item in inventory
        ),
    )
    assert isinstance(candidate, CandidateTree)
    assert candidate._parent is snapshot
    assert warnings == ()
    assert len(normalized) == len(inventory)
    assert set(candidate._edits) == {claim_type_path(pred_a), *(item.path for item in inventory)}
