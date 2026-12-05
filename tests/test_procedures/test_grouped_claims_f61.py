"""Wave 3 F6.1: Compiler rev 77 atomic grouped-target ClaimsStep delivery."""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from cruxible_client.contracts.artifacts import ArtifactIdentity, ArtifactPin
from cruxible_client.contracts.authoring.inputs import (
    ProcedureInput,
    ProcedureMandateInput,
    SubjectInput,
)
from cruxible_client.contracts.authoring.models import MandateScopeAuthoring
from cruxible_client.contracts.captures import capture_contract_path, render_capture_contract
from cruxible_client.contracts.claim_types import (
    ClaimType,
    claim_type_digest,
    claim_type_path,
    render_claim_type,
)
from cruxible_client.contracts.claims import parse_claim
from cruxible_client.contracts.policies import (
    ClaimEvidenceAdmissionPolicy,
    ClaimEvidenceAdmissionRule,
)
from cruxible_client.contracts.procedure_mandates import (
    MandateClaimScope,
    procedure_mandate_path,
    render_procedure_mandate,
)
from cruxible_client.contracts.procedures.artifacts import (
    ProcedureArtifact,
    procedure_path,
)
from cruxible_client.contracts.procedures.authored import (
    ClaimsStep,
    ClaimsSubjectSpec,
    ClaimsTargetGroupSpec,
    ClaimTemplateSpec,
    lower_procedure_spec,
)
from cruxible_client.contracts.procedures.claims import ClaimsNode
from cruxible_client.contracts.procedures.decompile import decompile_procedure
from cruxible_client.contracts.procedures.graph import (
    ProcedureGraphFormatError,
    compute_procedure_definition_digest,
)
from cruxible_client.contracts.procedures.line_specs import (
    line_spec_digest,
    line_spec_path,
    parse_line_spec,
)
from cruxible_client.contracts.procedures.models import ProcedureDefinition
from cruxible_client.contracts.refs import item_ref, step_ref
from cruxible_client.contracts.shapes import Contract, contract_path, parse_type, render_contract
from cruxible_client.contracts.subject_kinds import render_subject_kind, subject_kind_path
from cruxible_core.compiler.compiler import (
    COMPILER_REVISION_76,
    CURRENT_COMPILER,
    admits_revision_77,
)
from cruxible_core.documents.workspace_file import WorkspaceFileReader
from cruxible_core.runtime.provider_runtime import ProviderRuntimeOperator
from cruxible_core.service.authoring.documents import (
    AcceptedCoordinate,
    service_activate_playbill_proposal,
    service_propose_compiler_upgrade,
    service_submit_playbill_approval,
)
from cruxible_core.service.procedures.procedure_runs import (
    LineRunRequest,
    service_run_playbill_line,
)
from tests.core_support._identity_support import accept_tree
from tests.core_support._light_capture_support import file_contract
from tests.core_support._subject_kind_support import keyed_subject_kind
from tests.support.claim_types import claim_type as build_claim_type
from tests.support.layouts import record_set, with_layout
from tests.support.mandates import procedure_mandate, scope_changes
from tests.support.operation_world import (
    NOW,
    actor,
    author,
    author_line,
    author_procedure,
    operation_build,
    world,
)
from tests.support.procedures import procedure_limits, procedure_spec
from tests.test_ledger.test_activation import TIMESTAMP, _sign
from tests.test_procedures.test_completeness_transfer import _Clock

ADV_KIND = "sec.advisory"
ADV_KEY = f"{ADV_KIND}.slug"
ADV_STATUS = f"{ADV_KIND}.status"
ADV_NOTES = f"{ADV_KIND}.notes"

TICK_KIND = "sec.tick"
TICK_KEY = f"{TICK_KIND}.tick_id"
TICK_VERDICT = f"{TICK_KIND}.verdict"

ADV_ROW = Contract.model_validate(
    {
        "name": "test.f61.advisory.row",
        "version": 1,
        "fields": {
            "status": "enum[open, closed, unknown]",
            "notes": "string{max_len: 128}?",
        },
    }
)
TICK_ROW = Contract.model_validate(
    {
        "name": "test.f61.tick.row",
        "version": 1,
        "fields": {"verdict": "enum[pass, hold, fail]"},
    }
)


def _ct(
    predicate: str,
    *,
    kind: str,
    value: str,
    capture_contract: str | None = "test.orders-v1",
    evidence_requirement: str = "captured",
) -> ClaimType:
    typed = parse_type(value)
    from cruxible_client.contracts.shapes import EnumType

    schema: dict[str, Any] = {"type": "string"}
    if isinstance(typed, EnumType):
        schema["enum"] = list(typed.members)
    rules = (
        (
            ClaimEvidenceAdmissionRule(
                rule_id="fixture",
                claim_roles=("derivation", "normative", "observation"),
                capture_contracts=(capture_contract,),
                admission="direct",
                subject_binding="exact_claim_subject",
            ),
        )
        if capture_contract is not None
        else ()
    )
    return build_claim_type(
        predicate=predicate,
        allowed_subject_kinds=[kind],
        value=typed,
        value_type=schema,
        permitted_roles=["derivation", "normative", "observation"],
        default_role="observation",
        revision_evidence="replace",
        evidence_requirement=evidence_requirement,
        evidence_admission_policy=ClaimEvidenceAdmissionPolicy(rules=rules),
    )


def _multi_target_fixture(
    tmp_path: Path,
    document: dict[str, Any],
    *,
    seed_advisories: bool = False,
    seed_ticks: bool = False,
    compiler: Any = None,
    monkeypatch: pytest.MonkeyPatch | None = None,
) -> tuple[Any, Path, dict[str, ClaimType]]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    if compiler is not None and monkeypatch is not None:
        with monkeypatch.context() as patch:
            patch.setattr(
                "cruxible_core.runtime.instance.current_compiler_coordinate",
                lambda: compiler,
            )
            instance = world(tmp_path, operation_build())
    else:
        instance = world(tmp_path, operation_build())

    root = tmp_path / "workspace"
    (root / "data").mkdir(parents=True)
    (root / "data" / "doc.json").write_text(json.dumps(document), encoding="utf-8")

    adv_sk = keyed_subject_kind(ADV_KIND, (ADV_KEY,))
    tick_sk = keyed_subject_kind(TICK_KIND, (TICK_KEY,))
    adv_key_ct = _ct(
        ADV_KEY, kind=ADV_KIND, value="string", capture_contract=None, evidence_requirement="none"
    )
    adv_status_ct = _ct(ADV_STATUS, kind=ADV_KIND, value="enum[open, closed, unknown]")
    adv_notes_ct = _ct(ADV_NOTES, kind=ADV_KIND, value="string{max_len: 128}")
    tick_key_ct = _ct(
        TICK_KEY, kind=TICK_KIND, value="string", capture_contract=None, evidence_requirement="none"
    )
    tick_verdict_ct = _ct(TICK_VERDICT, kind=TICK_KIND, value="enum[pass, hold, fail]")

    capture = with_layout(
        file_contract(),
        {
            "advisories": record_set(
                at="/advisories/*",
                row=ADV_ROW.ref.spelling,
                key={"slug": {"at": "slug", "type": f"key_part<{ADV_KIND}:slug>"}},
                fields={"status": {"at": "status"}, "notes": {"at": "notes"}},
                count_at="/advisory_count",
            ),
            "advisories_extra": record_set(
                at="/advisories_extra/*",
                row=ADV_ROW.ref.spelling,
                key={"slug": {"at": "slug", "type": f"key_part<{ADV_KIND}:slug>"}},
                fields={"status": {"at": "status"}, "notes": {"at": "notes"}},
                count_at="/advisory_extra_count",
            ),
            "ticks": record_set(
                at="/ticks/*",
                row=TICK_ROW.ref.spelling,
                key={"tick_id": {"at": "tick_id", "type": f"key_part<{TICK_KIND}:tick_id>"}},
                fields={"verdict": {"at": "verdict"}},
                count_at="/tick_count",
            ),
        },
        {},
    )
    cts = {
        ADV_KEY: adv_key_ct,
        ADV_STATUS: adv_status_ct,
        ADV_NOTES: adv_notes_ct,
        TICK_KEY: tick_key_ct,
        TICK_VERDICT: tick_verdict_ct,
    }
    accept_tree(
        instance,
        {
            capture_contract_path(capture.identity.name): render_capture_contract(capture),
            contract_path(ADV_ROW.name, ADV_ROW.version): render_contract(ADV_ROW),
            contract_path(TICK_ROW.name, TICK_ROW.version): render_contract(TICK_ROW),
            subject_kind_path(ADV_KIND): render_subject_kind(adv_sk),
            subject_kind_path(TICK_KIND): render_subject_kind(tick_sk),
            **{claim_type_path(ct.predicate): render_claim_type(ct) for ct in cts.values()},
        },
        name="f61-vocabulary",
    )
    if seed_advisories:
        for idx, row in enumerate(document.get("advisories", [])):
            author(
                instance,
                SubjectInput(
                    kind="subject",
                    subject_kind=ADV_KIND,
                    key={"slug": row["slug"]},
                    rationale="Seed advisory subject.",
                ),
                name=f"seed-adv-{idx}",
            )
    if seed_ticks:
        for idx, row in enumerate(document.get("ticks", [])):
            author(
                instance,
                SubjectInput(
                    kind="subject",
                    subject_kind=TICK_KIND,
                    key={"tick_id": row["tick_id"]},
                    rationale="Seed tick subject.",
                ),
                name=f"seed-tick-{idx}",
            )
    return instance, root, cts


def _grouped_spec(
    *,
    name: str = "test.f61.grouped",
    adv_create: str = "if_absent",
    tick_create: str = "if_absent",
    max_items: int | None = None,
    groups: list[dict[str, Any]] | None = None,
    extra_steps: list[dict[str, Any]] | None = None,
    params: dict[str, Any] | None = None,
) -> Any:
    caps_kwargs: dict[str, Any] = {"provider_calls": 1, "capture_bytes": 65536}
    if max_items is not None:
        caps_kwargs["items"] = max_items
    steps: list[dict[str, Any]] = [
        {
            "call": "doc",
            "slot": "fetch",
            "captures": {"capture": "test.orders-v1"},
            "input": {
                "logical_source": "commerce.production.orders",
                "relative_path": "data/doc.json",
            },
        },
        {"extract": "adv_rows", "capture": "$steps.doc.capture", "records": "advisories"},
        {"extract": "tick_rows", "capture": "$steps.doc.capture", "records": "ticks"},
    ]
    if extra_steps:
        steps.extend(extra_steps)
    steps.append(
        {
            "id": "write",
            "groups": groups
            or [
                {
                    "name": "advisories",
                    "for_each": "$steps.adv_rows.records",
                    "subject": {
                        "kind": ADV_KIND,
                        "key": {"slug": "$item.key.slug"},
                        "create": adv_create,
                    },
                    "claims": [{"type": ADV_STATUS, "value": "$item.fields.status"}],
                },
                {
                    "name": "ticks",
                    "for_each": "$steps.tick_rows.records",
                    "subject": {
                        "kind": TICK_KIND,
                        "key": {"tick_id": "$item.key.tick_id"},
                        "create": tick_create,
                    },
                    "claims": [{"type": TICK_VERDICT, "value": "$item.fields.verdict"}],
                },
            ],
        }
    )
    return procedure_spec(
        name,
        reference_text=True,
        input={},
        params=params or {},
        output={},
        slots={"fetch": {"capability": "workspace.file@1"}},
        hard_caps=procedure_limits(**caps_kwargs),
        steps=steps,
    )


def _run_line(
    instance: Any,
    root: Path,
    *,
    line: str,
    minute: int = 0,
    caller_rung: int = 3,
    occurrence_id: str | None = None,
) -> Any:
    return service_run_playbill_line(
        instance,
        path_identity_digest=line,
        request=LineRunRequest(line=line, occurrence_id=occurrence_id),
        actor_context=actor(),
        caller_rung=caller_rung,
        daemon_clock=_Clock(NOW + timedelta(minutes=minute)),
        provider_runtime_operator=ProviderRuntimeOperator(root.parent / "state"),
        workspace_file_reader=WorkspaceFileReader(
            instance_id=instance.descriptor.instance_id,
            operating_profile="local",
            attached_roots=(root,),
            managed_roots=(instance.root,),
        ),
    )


def _install_settle_mandate(
    instance: Any,
    *,
    line_name: str,
    mandate_name: str,
    cts: dict[str, ClaimType],
    scoped_predicates: tuple[str, ...],
    subject_creation: tuple[str, ...] = (),
    subjects: str | None = None,
    suspended: bool = False,
) -> None:
    tree = instance.tree_at(instance.accepted_coordinate().git_oid)
    l_path = line_spec_path(line_name)
    line = parse_line_spec(tree[l_path], path=l_path)
    scope = tuple(
        MandateClaimScope(
            claim_type=ArtifactPin(
                role="claim-type",
                target=cts[pred].identity,
                artifact_digest=claim_type_digest(cts[pred]).tagged,
            ),
            changes=scope_changes("create", "revise", basis=("extracted", "derived")),
        )
        for pred in sorted(scoped_predicates, key=lambda p: f"ClaimType:{p}".encode("utf-8"))
    )
    mandate = procedure_mandate(
        mandate_name,
        grants="settle",
        namespace=("claims",),
        line=ArtifactPin(
            role="line",
            target=line.identity,
            artifact_digest=line_spec_digest(line).tagged,
        ),
        scope=scope,
        subject_creation=tuple(sorted(subject_creation)),
        subjects=subjects,
        suspended=suspended,
    )
    accept_tree(
        instance,
        {procedure_mandate_path(mandate.identity.name): render_procedure_mandate(mandate)},
        name=f"mandate-{mandate_name}",
    )


def _accepted_claims_by_predicate(instance: Any) -> dict[str, list[Any]]:
    tree = instance.tree_at(instance.accepted_coordinate().git_oid)
    out: dict[str, list[Any]] = {}
    for path, blob in tree.items():
        if not path.startswith("claims/") or not path.endswith(".json"):
            continue
        claim = parse_claim(blob, path=path)
        out.setdefault(claim.statement.predicate, []).append(claim)
    return out


# ---------------------------------------------------------------------------
# 1. Graph format 8 preservation, graph format 9 round-trip, R5, rev 77 gate
# ---------------------------------------------------------------------------


def test_grouped_claims_lowers_to_format_9_roundtrips_and_preserves_format_8() -> None:
    single = procedure_spec(
        "test.single.f8",
        reference_text=True,
        input={},
        output={},
        slots={"fetch": {"capability": "workspace.file@1"}},
        hard_caps=procedure_limits(provider_calls=1, capture_bytes=65536),
        steps=[
            {
                "call": "doc",
                "slot": "fetch",
                "captures": {"capture": "test.orders-v1"},
                "input": {
                    "logical_source": "commerce.production.orders",
                    "relative_path": "data/doc.json",
                },
            },
            {"extract": "adv_rows", "capture": "$steps.doc.capture", "records": "advisories"},
            {
                "id": "write",
                "for_each": "$steps.adv_rows.records",
                "subject": {"kind": ADV_KIND, "key": {"slug": "$item.key.slug"}},
                "claims": [{"type": ADV_STATUS, "value": "$item.fields.status"}],
            },
        ],
    )
    single_defn = ProcedureDefinition.model_validate(lower_procedure_spec(single).definition)
    assert single_defn.graph_format == 8
    single_claims = [n for n in single_defn.nodes if isinstance(n, ClaimsNode)][0]
    dumped_single = single_claims.model_dump(mode="json")
    assert "groups" not in dumped_single
    assert "where" in dumped_single and dumped_single["where"] is None

    grouped = _grouped_spec()
    grouped_defn = ProcedureDefinition.model_validate(lower_procedure_spec(grouped).definition)
    assert grouped_defn.graph_format == 9
    grouped_claims = [n for n in grouped_defn.nodes if isinstance(n, ClaimsNode)][0]
    assert grouped_claims.is_grouped
    dumped_grouped = grouped_claims.model_dump(mode="json")
    assert set(dumped_grouped.keys()) == {"kind", "node_id", "where", "groups"}
    assert dumped_grouped["where"] is None
    assert [g["name"] for g in dumped_grouped["groups"]] == ["advisories", "ticks"]

    # Round-trip through JSON and decompile back to grouped ClaimsStep.
    reparsed = ProcedureDefinition.model_validate(grouped_defn.model_dump(mode="json"))
    assert reparsed == grouped_defn
    decompiled = decompile_procedure(
        ProcedureArtifact(
            identity=ArtifactIdentity(kind="Procedure", name=grouped.procedure),
            definition=reparsed,
            definition_digest=compute_procedure_definition_digest(reparsed).tagged,
            activation_policy="snapshot",
        )
    )
    term_step = decompiled.steps[-1]
    assert isinstance(term_step, ClaimsStep)
    assert term_step.groups is not None
    assert [g.name for g in term_step.groups] == ["advisories", "ticks"]
    assert (
        ProcedureDefinition.model_validate(lower_procedure_spec(decompiled).definition)
        == grouped_defn
    )

    # Grouped ClaimsNode is forbidden under graph_format=8.
    with pytest.raises(ValidationError, match="graph_format 9"):
        ProcedureDefinition.model_validate(
            {**grouped_defn.model_dump(mode="json"), "graph_format": 8}
        )

    # Duplicate group names are forbidden.
    with pytest.raises(ValidationError, match="unique"):
        ClaimsStep(
            groups=(
                ClaimsTargetGroupSpec(
                    name="dup",
                    for_each=step_ref("adv_rows", "records"),
                    subject=ClaimsSubjectSpec(kind=ADV_KIND, key={"slug": item_ref("key", "slug")}),
                    claims=(
                        ClaimTemplateSpec(type=ADV_STATUS, value=item_ref("fields", "status")),
                    ),
                ),
                ClaimsTargetGroupSpec(
                    name="dup",
                    for_each=step_ref("tick_rows", "records"),
                    subject=ClaimsSubjectSpec(
                        kind=TICK_KIND, key={"tick_id": item_ref("key", "tick_id")}
                    ),
                    claims=(
                        ClaimTemplateSpec(type=TICK_VERDICT, value=item_ref("fields", "verdict")),
                    ),
                ),
            )
        )

    # Graph rule R5: grouped ClaimsNode remains a single terminal with no terminal successors.
    r5_bad = procedure_spec(
        "test.r5.bad",
        reference_text=True,
        input={},
        output={},
        slots={"fetch": {"capability": "workspace.file@1"}},
        hard_caps=procedure_limits(provider_calls=1, capture_bytes=65536),
        steps=[
            {
                "call": "doc",
                "slot": "fetch",
                "captures": {"capture": "test.orders-v1"},
                "input": {
                    "logical_source": "commerce.production.orders",
                    "relative_path": "data/doc.json",
                },
            },
            {"extract": "adv_rows", "capture": "$steps.doc.capture", "records": "advisories"},
            {
                "id": "write",
                "groups": [
                    {
                        "name": "advisories",
                        "for_each": "$steps.adv_rows.records",
                        "subject": {"kind": ADV_KIND, "key": {"slug": "$item.key.slug"}},
                        "claims": [{"type": ADV_STATUS, "value": "$item.fields.status"}],
                    }
                ],
            },
            {"halt": "after_terminal"},
        ],
    )
    with pytest.raises(ProcedureGraphFormatError, match="R3|unreachable"):
        ProcedureDefinition.model_validate(lower_procedure_spec(r5_bad).definition)

    # Also test R5 directly: a grouped ClaimsNode has no outgoing edge field (forbids `next`).
    r5_edge_defn = grouped_defn.model_dump(mode="json")
    r5_edge_defn["nodes"][-1]["next"] = "after_write"
    with pytest.raises(ValidationError, match="next|Extra inputs"):
        ProcedureDefinition.model_validate(r5_edge_defn)


def test_rev_76_refuses_format_9_and_governed_upgrade_to_77_admits_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cruxible_client.contracts.authoring.inputs import (
        ChangeSetInput,
        lower_authoring_input,
    )
    from cruxible_core.authoring.coordinator import AuthoringIntentCoordinator
    from cruxible_core.authoring.lowering import AuthoringLoweringError, lower_authoring
    from cruxible_core.proposals.proposals import AuthenticatedActor
    from tests.test_ledger.test_activation import _instance as _ledger_instance

    # 1. Create a genuine rev-76 instance and verify rev-76 refuses graph_format=9.
    instance, root, _cts = _multi_target_fixture(
        tmp_path / "rev76",
        {
            "advisories": [{"slug": "ADV-1", "status": "open"}],
            "advisory_count": 1,
            "ticks": [{"tick_id": "T-1", "verdict": "pass"}],
            "tick_count": 1,
        },
        compiler=COMPILER_REVISION_76,
        monkeypatch=monkeypatch,
    )
    assert instance.accepted_coordinate().compiler == COMPILER_REVISION_76
    assert not admits_revision_77(instance.accepted_coordinate().compiler)

    # Format-8 single-target Procedure still succeeds on rev 76.
    single_spec = procedure_spec(
        "test.f8.on.rev76",
        reference_text=True,
        input={},
        output={},
        slots={"fetch": {"capability": "workspace.file@1"}},
        hard_caps=procedure_limits(provider_calls=1, capture_bytes=65536),
        steps=[
            {
                "call": "doc",
                "slot": "fetch",
                "captures": {"capture": "test.orders-v1"},
                "input": {
                    "logical_source": "commerce.production.orders",
                    "relative_path": "data/doc.json",
                },
            },
            {"extract": "adv_rows", "capture": "$steps.doc.capture", "records": "advisories"},
            {
                "id": "write",
                "for_each": "$steps.adv_rows.records",
                "subject": {"kind": ADV_KIND, "key": {"slug": "$item.key.slug"}},
                "claims": [{"type": ADV_STATUS, "value": "$item.fields.status"}],
            },
        ],
    )
    author_procedure(instance, single_spec)

    # Format-9 grouped Procedure is refused on rev 76 with requires_compiler_upgrade.
    grouped_spec = _grouped_spec()
    grouped_input = ProcedureInput(kind="procedure", spec=grouped_spec)
    coordinator = AuthoringIntentCoordinator.for_instance(instance)
    staged = coordinator.create(
        actor=AuthenticatedActor(actor_id="owner"),
        payload=lower_authoring_input(
            ChangeSetInput(
                kind="change_set",
                members=(grouped_input,),
                rationale="Attempt format-9 on rev 76.",
            )
        ),
        canonical_timestamp="2026-10-29T11:00:00.000000Z",
    ).intent
    with pytest.raises(AuthoringLoweringError) as refused_rev76:
        lower_authoring(instance, intent=staged, actor_id="owner")
    assert refused_rev76.value.code == "cruxible.procedure.requires_compiler_upgrade"

    # Upgrade a rev-76 instance with a reviewer to rev 77 via governed compiler upgrade.
    upg_dir = tmp_path / "upg76"
    upg_dir.mkdir(parents=True, exist_ok=True)
    with monkeypatch.context() as patch:
        patch.setattr(
            "cruxible_core.runtime.instance.current_compiler_coordinate",
            lambda: COMPILER_REVISION_76,
        )
        upg_inst, _owner, reviewer = _ledger_instance(upg_dir)
    assert upg_inst.accepted_coordinate().compiler == COMPILER_REVISION_76
    inspection = service_propose_compiler_upgrade(
        upg_inst,
        target=CURRENT_COMPILER,
        actor_id="owner",
        proposal_name="upgrade-to-77",
        timestamp=TIMESTAMP,
        base=AcceptedCoordinate.from_internal(upg_inst.accepted_coordinate()),
    )
    assert inspection.compiler_upgrade is not None
    assert inspection.compiler_upgrade.source_revision == "source-registry"
    assert inspection.compiler_upgrade.target_revision == "grouped-claims-terminal"
    cand = inspection.proposal.candidate
    assert cand is not None
    sig = _sign(reviewer, cand.candidate_digest, cand.candidate.parent_semantic_root)
    service_submit_playbill_approval(
        upg_inst,
        proposal_id=inspection.proposal.admission.proposal_id,
        attestation=sig.attestation,
        authenticated_submitter="reviewer",
    )
    receipt = service_activate_playbill_proposal(
        upg_inst,
        proposal_id=inspection.proposal.admission.proposal_id,
        activated_by="owner",
    )
    assert receipt.status == "accepted"
    assert upg_inst.accepted_coordinate().compiler == CURRENT_COMPILER
    assert admits_revision_77(upg_inst.accepted_coordinate().compiler)

    # Confirm landing a format-9 Procedure succeeds on a rev-77 instance.
    rev77_inst, _root77, _cts77 = _multi_target_fixture(
        tmp_path / "rev77",
        {
            "advisories": [{"slug": "ADV-1", "status": "open"}],
            "advisory_count": 1,
            "ticks": [{"tick_id": "T-1", "verdict": "pass"}],
            "tick_count": 1,
        },
    )
    proc_bytes = author_procedure(rev77_inst, grouped_spec)
    assert b'"graph_format": 9' in proc_bytes or b'"graph_format":9' in proc_bytes
    assert procedure_path(grouped_spec.procedure) in rev77_inst.tree_at(
        rev77_inst.accepted_coordinate().git_oid
    )


# ---------------------------------------------------------------------------
# 2. Whole-candidate Mandate enforcement & decisive Astra acceptance test
# ---------------------------------------------------------------------------


def test_grouped_claims_settles_both_targets_atomically_in_one_generation(tmp_path: Path) -> None:
    doc = {
        "advisories": [{"slug": "ADV-101", "status": "open"}],
        "advisory_count": 1,
        "ticks": [{"tick_id": "TICK-01", "verdict": "pass"}],
        "tick_count": 1,
    }
    instance, root, cts = _multi_target_fixture(tmp_path, doc)
    spec = _grouped_spec()
    author_procedure(instance, spec)
    line_name = "test.f61.atomic-settle"
    author_line(
        instance, name=line_name, procedure=spec.procedure, parameters={}, max_authority="settle"
    )
    _install_settle_mandate(
        instance,
        line_name=line_name,
        mandate_name="f61-full-settle",
        cts=cts,
        scoped_predicates=(ADV_STATUS, TICK_VERDICT),
        subject_creation=(ADV_KIND, TICK_KIND),
    )

    head_before = instance.accepted_coordinate().git_oid
    gen_before = instance._generation_for_oid(head_before)  # noqa: SLF001
    state = _run_line(instance, root, line=line_name)
    assert state.status == "succeeded", state
    assert len(state.terminal_egress) == 1
    assert state.terminal_egress[0].settle_outcome == "settled"
    assert state.terminal_egress[0].accepted_git_oid is not None
    head_after = instance.accepted_coordinate().git_oid
    assert head_after == state.terminal_egress[0].accepted_git_oid
    assert head_after != head_before
    # Exactly ONE generation advanced.
    gen_after = instance._generation_for_oid(head_after)  # noqa: SLF001
    assert gen_before is not None and gen_after is not None
    assert gen_after.sequence == gen_before.sequence + 1

    # Both SubjectKinds and both Claims exist in that single accepted generation!
    tree = instance.tree_at(head_after)
    adv_subjects = [p for p in tree if p.startswith(f"subjects/{ADV_KIND}/")]
    tick_subjects = [p for p in tree if p.startswith(f"subjects/{TICK_KIND}/")]
    assert len(adv_subjects) == 1
    assert len(tick_subjects) == 1
    claims = _accepted_claims_by_predicate(instance)
    assert [c.statement.object.value for c in claims[ADV_STATUS]] == ["open"]
    assert [c.statement.object.value for c in claims[TICK_VERDICT]] == ["pass"]
    assert [c.statement.object.value for c in claims[ADV_KEY]] == ["ADV-101"]
    assert [c.statement.object.value for c in claims[TICK_KEY]] == ["TICK-01"]


def test_decisive_astra_out_of_scope_group2_never_settles_group1_alone_even_on_interrupt_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Decisive Astra acceptance test:
    Group 1 (advisories) is fully authorized by the live settle Mandate, while Group 2
    (ticks) is outside the Mandate scope. Under fallback=propose, fallback=refuse, and
    interruption + retry, Group 1 MUST NEVER settle alone into accepted state.
    """
    doc = {
        "advisories": [{"slug": "ADV-201", "status": "open"}],
        "advisory_count": 1,
        "ticks": [{"tick_id": "TICK-02", "verdict": "hold"}],
        "tick_count": 1,
    }

    # Case A: Group 1 fully authorized (ADV_STATUS + ADV_KIND creation), Group 2 predicate
    # (TICK_VERDICT) outside settle scope (tick Subject already exists) -> Group 1 MUST NOT
    # settle alone; ONE whole-candidate proposal opens with SETTLE_OUTSIDE_MANDATE_SCOPE.
    inst_a, root_a, cts_a = _multi_target_fixture(tmp_path / "case_a", doc, seed_ticks=True)
    spec = _grouped_spec(tick_create="never")
    author_procedure(inst_a, spec)
    line_a = "test.f61.partial-fallback"
    author_line(
        inst_a, name=line_a, procedure=spec.procedure, parameters={}, max_authority="settle"
    )
    # Mandate covers ONLY Group 1 (ADV_STATUS + ADV_KIND creation), NOT Group 2 (TICK_VERDICT)!
    _install_settle_mandate(
        inst_a,
        line_name=line_a,
        mandate_name="f61-group1-only-fallback",
        cts=cts_a,
        scoped_predicates=(ADV_STATUS,),
        subject_creation=(ADV_KIND,),
    )
    head_before_a = inst_a.accepted_coordinate().git_oid

    # Simulate an interruption right before proposal submission, then retry the same occurrence.
    from cruxible_core.procedures.proposal_delivery import ProposalTerminalEgressSink

    real_deliver = ProposalTerminalEgressSink.deliver_terminal_egress
    fail_once = {"armed": True}

    def _interrupt_once(self: Any, *args: Any, **kwargs: Any) -> Any:
        if fail_once["armed"]:
            fail_once["armed"] = False
            raise RuntimeError("simulated crash during grouped terminal delivery")
        return real_deliver(self, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(ProposalTerminalEgressSink, "deliver_terminal_egress", _interrupt_once)
        interrupted = _run_line(inst_a, root_a, line=line_a, minute=0)
    assert interrupted.status != "succeeded"
    # Accepted state MUST be untouched: Group 1 did NOT settle!
    assert inst_a.accepted_coordinate().git_oid == head_before_a
    assert ADV_STATUS not in _accepted_claims_by_predicate(inst_a)
    assert TICK_VERDICT not in _accepted_claims_by_predicate(inst_a)

    # Retry cleanly on a fresh run after the interruption: STILL does NOT settle Group 1
    # alone; opens ONE whole-candidate proposal with SETTLE_OUTSIDE_MANDATE_SCOPE!
    retried = _run_line(inst_a, root_a, line=line_a, minute=1)
    assert retried.status == "succeeded", retried
    assert inst_a.accepted_coordinate().git_oid == head_before_a
    assert ADV_STATUS not in _accepted_claims_by_predicate(inst_a)
    assert TICK_VERDICT not in _accepted_claims_by_predicate(inst_a)
    assert len(retried.terminal_egress) == 1
    assert retried.terminal_egress[0].settle_outcome == "proposed"
    assert retried.terminal_egress[0].fallback_reason == "cruxible.settle.outside_mandate_scope"
    assert retried.terminal_egress[0].outside_scope
    proposal_id = retried.terminal_egress[0].proposal_id
    assert proposal_id is not None

    # The single proposal contains BOTH Group 1 and Group 2 changes together.
    ev = inst_a.proposal_evidence()
    evaluation = ev.read_evaluation(proposal_id)
    cand = ev.read_candidate(evaluation.candidate_digest)
    prop_tree = inst_a.proposal_tree(evaluation.evaluated_tree_oid, proposal_id=proposal_id)
    prop_preds = {
        parse_claim(prop_tree[m.path], path=m.path).statement.predicate
        for m in cand.members
        if m.path.startswith("claims/")
    }
    assert {ADV_STATUS, TICK_VERDICT}.issubset(prop_preds), prop_preds

    # Activating that single reviewed proposal accepts BOTH targets together in ONE generation.
    service_activate_playbill_proposal(inst_a, proposal_id=proposal_id, activated_by="owner")
    claims_after = _accepted_claims_by_predicate(inst_a)
    assert [c.statement.object.value for c in claims_after[ADV_STATUS]] == ["open"]
    assert [c.statement.object.value for c in claims_after[TICK_VERDICT]] == ["hold"]

    # Case B: Group 2 creates an unauthorized SubjectKind (neither in subject_creation nor in
    # mandate namespace) -> Group 1 MUST NOT settle alone AND NO proposal is opened!
    inst_b, root_b, cts_b = _multi_target_fixture(tmp_path / "case_b", doc)
    spec_create_both = _grouped_spec(adv_create="if_absent", tick_create="if_absent")
    author_procedure(inst_b, spec_create_both)
    line_b = "test.f61.partial-refuse"
    author_line(
        inst_b,
        name=line_b,
        procedure=spec_create_both.procedure,
        parameters={},
        max_authority="settle",
    )
    _install_settle_mandate(
        inst_b,
        line_name=line_b,
        mandate_name="f61-group1-only-unauthorized-create",
        cts=cts_b,
        scoped_predicates=(ADV_STATUS,),
        subject_creation=(ADV_KIND,),
    )
    head_before_b = inst_b.accepted_coordinate().git_oid
    refused_run = _run_line(inst_b, root_b, line=line_b)
    assert refused_run.status != "succeeded"
    assert inst_b.accepted_coordinate().git_oid == head_before_b
    assert ADV_STATUS not in _accepted_claims_by_predicate(inst_b)
    assert TICK_VERDICT not in _accepted_claims_by_predicate(inst_b)
    assert not refused_run.terminal_egress or refused_run.terminal_egress[0].proposal_id is None


# ---------------------------------------------------------------------------
# 3. subjects: expected / within fencing across EVERY group
# ---------------------------------------------------------------------------


def test_mandate_subjects_expected_enforces_within_on_every_group(tmp_path: Path) -> None:
    from cruxible_client.contracts.authoring.inputs import lower_authoring_input
    from cruxible_core.authoring.coordinator import AuthoringIntentCoordinator
    from cruxible_core.authoring.lowering import lower_authoring
    from cruxible_core.proposals.proposals import AuthenticatedActor

    doc = {
        "advisories": [{"slug": "ADV-301", "status": "open"}],
        "advisory_count": 1,
        "ticks": [{"tick_id": "TICK-03", "verdict": "pass"}],
        "tick_count": 1,
    }
    instance, _root, _cts = _multi_target_fixture(
        tmp_path, doc, seed_advisories=True, seed_ticks=True
    )
    # Group 1 has within=$params.adv_expected, Group 2 omits within!
    unbounded_spec = _grouped_spec(
        name="test.f61.unbounded",
        adv_create="never",
        tick_create="never",
        params={
            "adv_expected": "list<string>{max_items: 16}",
            "tick_expected": "list<string>{max_items: 16}",
        },
        groups=[
            {
                "name": "advisories",
                "for_each": "$steps.adv_rows.records",
                "subject": {
                    "kind": ADV_KIND,
                    "key": {"slug": "$item.key.slug"},
                    "within": "$params.adv_expected",
                },
                "claims": [{"type": ADV_STATUS, "value": "$item.fields.status"}],
            },
            {
                "name": "ticks",
                "for_each": "$steps.tick_rows.records",
                "subject": {
                    "kind": TICK_KIND,
                    "key": {"tick_id": "$item.key.tick_id"},
                },
                "claims": [{"type": TICK_VERDICT, "value": "$item.fields.verdict"}],
            },
        ],
    )
    author_procedure(instance, unbounded_spec)
    author_line(
        instance,
        name="test.f61.unbounded-line",
        procedure=unbounded_spec.procedure,
        parameters={"adv_expected": ["ADV-301"], "tick_expected": ["TICK-03"]},
        max_authority="settle",
    )

    scope = tuple(
        MandateScopeAuthoring.model_validate(
            {
                "claim_type": pred,
                "changes": {
                    "create": {"basis": ["extracted", "derived"]},
                    "revise": {"basis": ["extracted", "derived"]},
                },
            }
        )
        for pred in (ADV_STATUS, TICK_VERDICT)
    )
    coord = AuthoringIntentCoordinator.for_instance(instance)
    bad_mandate = ProcedureMandateInput(
        kind="procedure_mandate",
        name="f61-expected-bad",
        line_name="test.f61.unbounded-line",
        grants="settle",
        namespace=("claims",),
        expires="P30D",
        scope=scope,
        subjects="expected",
    )
    staged_bad = coord.create(
        actor=AuthenticatedActor(actor_id="owner"),
        payload=lower_authoring_input(bad_mandate),
        canonical_timestamp="2026-10-29T11:00:00.000000Z",
    ).intent
    lowered_bad = lower_authoring(instance, intent=staged_bad, actor_id="owner")
    with pytest.raises(AssertionError, match="cruxible.procedure_mandate.subjects_unfenced"):
        accept_tree(instance, dict(lowered_bad.changed_members), name="bad-expected-mandate")

    # Now fence Group 2 with within as well -> subjects="expected" is admitted!
    bounded_spec = _grouped_spec(
        name="test.f61.bounded",
        adv_create="never",
        tick_create="never",
        params={
            "adv_expected": "list<string>{max_items: 16}",
            "tick_expected": "list<string>{max_items: 16}",
        },
        groups=[
            {
                "name": "advisories",
                "for_each": "$steps.adv_rows.records",
                "subject": {
                    "kind": ADV_KIND,
                    "key": {"slug": "$item.key.slug"},
                    "within": "$params.adv_expected",
                },
                "claims": [{"type": ADV_STATUS, "value": "$item.fields.status"}],
            },
            {
                "name": "ticks",
                "for_each": "$steps.tick_rows.records",
                "subject": {
                    "kind": TICK_KIND,
                    "key": {"tick_id": "$item.key.tick_id"},
                    "within": "$params.tick_expected",
                },
                "claims": [{"type": TICK_VERDICT, "value": "$item.fields.verdict"}],
            },
        ],
    )
    author_procedure(instance, bounded_spec)
    author_line(
        instance,
        name="test.f61.bounded-line",
        procedure=bounded_spec.procedure,
        parameters={"adv_expected": ["ADV-301"], "tick_expected": ["TICK-03"]},
        max_authority="settle",
    )
    ok_mandate = ProcedureMandateInput(
        kind="procedure_mandate",
        name="f61-expected-ok",
        line_name="test.f61.bounded-line",
        grants="settle",
        namespace=("claims",),
        expires="P30D",
        scope=scope,
        subjects="expected",
    )
    staged_ok = coord.create(
        actor=AuthenticatedActor(actor_id="owner"),
        payload=lower_authoring_input(ok_mandate),
        canonical_timestamp="2026-10-29T11:01:00.000000Z",
    ).intent
    lowered_ok = lower_authoring(instance, intent=staged_ok, actor_id="owner")
    changed_ok = dict(lowered_ok.changed_members)
    assert procedure_mandate_path("f61-expected-ok") in changed_ok
    accept_tree(instance, changed_ok, name="ok-expected-mandate")


# ---------------------------------------------------------------------------
# 4. Cross-group conflict refusal, shared Subject dedupe, combined max_items
# ---------------------------------------------------------------------------


def test_cross_group_write_conflict_is_refused_before_delivery(tmp_path: Path) -> None:
    doc = {
        "advisories": [{"slug": "ADV-401", "status": "open"}],
        "advisory_count": 1,
        "advisories_extra": [{"slug": "ADV-401", "status": "closed"}],
        "advisory_extra_count": 1,
        "ticks": [],
        "tick_count": 0,
    }
    instance, root, cts = _multi_target_fixture(tmp_path, doc, seed_advisories=True)
    spec = _grouped_spec(
        name="test.f61.conflict",
        extra_steps=[
            {
                "extract": "adv_extra_rows",
                "capture": "$steps.doc.capture",
                "records": "advisories_extra",
            }
        ],
        groups=[
            {
                "name": "primary",
                "for_each": "$steps.adv_rows.records",
                "subject": {"kind": ADV_KIND, "key": {"slug": "$item.key.slug"}},
                "claims": [{"type": ADV_STATUS, "value": "$item.fields.status"}],
            },
            {
                "name": "competing",
                "for_each": "$steps.adv_extra_rows.records",
                "subject": {"kind": ADV_KIND, "key": {"slug": "$item.key.slug"}},
                "claims": [{"type": ADV_STATUS, "value": "$item.fields.status"}],
            },
        ],
    )
    author_procedure(instance, spec)
    line_name = "test.f61.conflict-line"
    author_line(
        instance, name=line_name, procedure=spec.procedure, parameters={}, max_authority="settle"
    )
    _install_settle_mandate(
        instance,
        line_name=line_name,
        mandate_name="f61-conflict-mandate",
        cts=cts,
        scoped_predicates=(ADV_STATUS,),
    )
    head_before = instance.accepted_coordinate().git_oid
    state = _run_line(instance, root, line=line_name)
    assert state.status != "succeeded"
    assert state.terminal.code == "proposal_item_invalid"
    assert "Cross-group Claims conflict" in (state.terminal.message or "")
    assert instance.accepted_coordinate().git_oid == head_before
    assert not state.terminal_egress


def test_cross_group_shared_new_subject_deduplicates_creation(tmp_path: Path) -> None:
    doc = {
        "advisories": [{"slug": "ADV-501", "status": "open"}],
        "advisory_count": 1,
        "advisories_extra": [{"slug": "ADV-501", "status": "open", "notes": "triaged"}],
        "advisory_extra_count": 1,
        "ticks": [],
        "tick_count": 0,
    }
    instance, root, cts = _multi_target_fixture(tmp_path, doc)
    spec = _grouped_spec(
        name="test.f61.shared-subject",
        extra_steps=[
            {
                "extract": "adv_extra_rows",
                "capture": "$steps.doc.capture",
                "records": "advisories_extra",
            }
        ],
        groups=[
            {
                "name": "status_group",
                "for_each": "$steps.adv_rows.records",
                "subject": {
                    "kind": ADV_KIND,
                    "key": {"slug": "$item.key.slug"},
                    "create": "if_absent",
                },
                "claims": [{"type": ADV_STATUS, "value": "$item.fields.status"}],
            },
            {
                "name": "notes_group",
                "for_each": "$steps.adv_extra_rows.records",
                "subject": {
                    "kind": ADV_KIND,
                    "key": {"slug": "$item.key.slug"},
                    "create": "if_absent",
                },
                "claims": [{"type": ADV_NOTES, "value": "$item.fields.notes"}],
            },
        ],
    )
    author_procedure(instance, spec)
    line_name = "test.f61.shared-subject-line"
    author_line(
        instance, name=line_name, procedure=spec.procedure, parameters={}, max_authority="settle"
    )
    _install_settle_mandate(
        instance,
        line_name=line_name,
        mandate_name="f61-shared-mandate",
        cts=cts,
        scoped_predicates=(ADV_STATUS, ADV_NOTES),
        subject_creation=(ADV_KIND,),
    )
    state = _run_line(instance, root, line=line_name)
    assert state.status == "succeeded", state
    assert state.terminal_egress[0].settle_outcome == "settled"
    claims = _accepted_claims_by_predicate(instance)
    assert [c.statement.object.value for c in claims[ADV_STATUS]] == ["open"]
    assert [c.statement.object.value for c in claims[ADV_NOTES]] == ["triaged"]
    assert [c.statement.object.value for c in claims[ADV_KEY]] == ["ADV-501"]


def test_grouped_claims_enforces_combined_max_items_budget_across_groups(tmp_path: Path) -> None:
    doc = {
        "advisories": [
            {"slug": "ADV-601", "status": "open"},
            {"slug": "ADV-602", "status": "closed"},
        ],
        "advisory_count": 2,
        "ticks": [
            {"tick_id": "TICK-01", "verdict": "pass"},
            {"tick_id": "TICK-02", "verdict": "hold"},
        ],
        "tick_count": 2,
    }
    instance, root, cts = _multi_target_fixture(tmp_path, doc)
    # 2 rows in Group 1 + 2 rows in Group 2 = 4 > max_items=3!
    spec = _grouped_spec(name="test.f61.budget", max_items=3)
    author_procedure(instance, spec)
    line_name = "test.f61.budget-line"
    author_line(
        instance, name=line_name, procedure=spec.procedure, parameters={}, max_authority="settle"
    )
    _install_settle_mandate(
        instance,
        line_name=line_name,
        mandate_name="f61-budget-mandate",
        cts=cts,
        scoped_predicates=(ADV_STATUS, TICK_VERDICT),
        subject_creation=(ADV_KIND, TICK_KIND),
    )
    head_before = instance.accepted_coordinate().git_oid
    state = _run_line(instance, root, line=line_name)
    assert state.status != "succeeded"
    assert state.terminal.code == "budget_max_items_exceeded"
    assert instance.accepted_coordinate().git_oid == head_before
    assert not state.terminal_egress


def test_cross_group_absence_mirror_retirement_conflicts_with_positive_write(
    tmp_path: Path,
) -> None:
    # Seed ADV-701 with an extracted status Claim from the same logical_source first.
    doc_initial = {
        "advisories": [{"slug": "ADV-701", "status": "open"}],
        "advisory_count": 1,
        "advisories_extra": [],
        "advisory_extra_count": 0,
        "ticks": [],
        "tick_count": 0,
    }
    instance, root, cts = _multi_target_fixture(tmp_path, doc_initial, seed_advisories=True)
    seed_spec = procedure_spec(
        "test.f61.seed-adv",
        reference_text=True,
        input={},
        output={},
        slots={"fetch": {"capability": "workspace.file@1"}},
        hard_caps=procedure_limits(provider_calls=1, capture_bytes=65536),
        steps=[
            {
                "call": "doc",
                "slot": "fetch",
                "captures": {"capture": "test.orders-v1"},
                "input": {
                    "logical_source": "commerce.production.orders",
                    "relative_path": "data/doc.json",
                },
            },
            {"extract": "adv_rows", "capture": "$steps.doc.capture", "records": "advisories"},
            {
                "id": "write",
                "for_each": "$steps.adv_rows.records",
                "subject": {"kind": ADV_KIND, "key": {"slug": "$item.key.slug"}},
                "claims": [{"type": ADV_STATUS, "value": "$item.fields.status"}],
            },
        ],
    )
    author_procedure(instance, seed_spec)
    author_line(
        instance,
        name="test.f61.seed-line",
        procedure=seed_spec.procedure,
        parameters={},
        max_authority="settle",
    )
    _install_settle_mandate(
        instance,
        line_name="test.f61.seed-line",
        mandate_name="f61-seed-mandate",
        cts=cts,
        scoped_predicates=(ADV_STATUS,),
    )
    seeded = _run_line(instance, root, line="test.f61.seed-line", minute=0)
    assert seeded.status == "succeeded" and seeded.terminal_egress[0].settle_outcome == "settled"

    # Now doc has ADV-701 PRESENT in advisories (Group 1 writes "closed") AND ABSENT in
    # advisories_extra (Group 2 mirrors absence and tries to retire ADV-701's status Claim!).
    doc_conflict = {
        "advisories": [{"slug": "ADV-701", "status": "closed"}],
        "advisory_count": 1,
        "advisories_extra": [],
        "advisory_extra_count": 0,
        "ticks": [],
        "tick_count": 0,
    }
    (root / "data" / "doc.json").write_text(json.dumps(doc_conflict), encoding="utf-8")

    conflict_spec = _grouped_spec(
        name="test.f61.absence-conflict",
        params={"expected_adv": "list<string>{max_items: 16}"},
        extra_steps=[
            {
                "extract": "adv_extra_rows",
                "capture": "$steps.doc.capture",
                "records": "advisories_extra",
            }
        ],
        groups=[
            {
                "name": "writer",
                "for_each": "$steps.adv_rows.records",
                "subject": {"kind": ADV_KIND, "key": {"slug": "$item.key.slug"}},
                "claims": [{"type": ADV_STATUS, "value": "$item.fields.status"}],
            },
            {
                "name": "retirer",
                "for_each": "$steps.adv_extra_rows.records",
                "subject": {"kind": ADV_KIND, "key": {"slug": "$item.key.slug"}},
                "expect": "$params.expected_adv",
                "claims": [
                    {
                        "type": ADV_STATUS,
                        "value": "$item.fields.status",
                        "when_absent": "mirror",
                    }
                ],
            },
        ],
    )
    author_procedure(instance, conflict_spec)
    author_line(
        instance,
        name="test.f61.absence-conflict-line",
        procedure=conflict_spec.procedure,
        parameters={"expected_adv": ["ADV-701"]},
        max_authority="settle",
    )
    _install_settle_mandate(
        instance,
        line_name="test.f61.absence-conflict-line",
        mandate_name="f61-absence-conflict-mandate",
        cts=cts,
        scoped_predicates=(ADV_STATUS,),
    )
    head_before = instance.accepted_coordinate().git_oid
    state = _run_line(instance, root, line="test.f61.absence-conflict-line", minute=2)
    assert state.status != "succeeded"
    assert state.terminal.code == "proposal_item_invalid"
    assert "Cross-group Claims conflict" in (state.terminal.message or "")
    assert instance.accepted_coordinate().git_oid == head_before
