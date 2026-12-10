"""Claims are templates: only core chooses identity, revisions, evidence and authority."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from cruxible_client.contracts.artifacts import ArtifactIdentity, ArtifactPin
from cruxible_client.contracts.authoring.inputs import SubjectInput
from cruxible_client.contracts.captures import capture_contract_path, render_capture_contract
from cruxible_client.contracts.claim_types import (
    ClaimPrecedence,
    ClaimType,
    claim_type_path,
    render_claim_type,
)
from cruxible_client.contracts.claims import parse_claim
from cruxible_client.contracts.policies import (
    ClaimEvidenceAdmissionPolicy,
    ClaimEvidenceAdmissionRule,
)
from cruxible_client.contracts.procedure_mandates import (
    procedure_mandate_path,
    render_procedure_mandate,
)
from cruxible_client.contracts.procedures.claims import ClaimsNode
from cruxible_client.contracts.procedures.line_specs import (
    line_spec_digest,
    line_spec_path,
    parse_line_spec,
)
from cruxible_client.contracts.shapes import Contract, contract_path, render_contract
from cruxible_client.contracts.subject_kinds import render_subject_kind, subject_kind_path
from cruxible_core.service.authoring.documents import service_activate_playbill_proposal
from tests.core_support._identity_support import accept_tree
from tests.core_support._light_capture_support import file_contract
from tests.core_support._subject_kind_support import keyed_subject_kind
from tests.support.claim_types import claim_type as build_claim_type
from tests.support.mandates import procedure_mandate
from tests.support.operation_world import (
    author,
    author_line,
    author_procedure,
    operation_build,
    world,
)
from tests.support.procedures import procedure_limits, procedure_spec

KIND = "security.vulnerability"
PREDICATE = KIND + ".status"
ROW = Contract.model_validate(
    {
        "name": "test.claims-terminal.row",
        "version": 1,
        "fields": {"status": "enum[open, closed, unknown]", "note": "string{max_len: 256}?"},
    }
)


def claim_type(
    name: str = PREDICATE, value: str = "enum[open, closed, unknown]", **changes: Any
) -> ClaimType:
    from cruxible_client.contracts.shapes import BoolType, EnumType, parse_type

    typed = parse_type(value)
    schema = {"type": "boolean"} if isinstance(typed, BoolType) else {"type": "string"}
    if isinstance(typed, EnumType):
        schema["enum"] = list(typed.members)
    return build_claim_type(
        **{
            "predicate": name,
            "allowed_subject_kinds": [KIND],
            "value": typed,
            "value_type": schema,
            "permitted_roles": ["derivation", "normative", "observation"],
            "default_role": "observation",
            "revision_evidence": "replace",
            "evidence_admission_policy": ClaimEvidenceAdmissionPolicy(
                rules=(
                    ClaimEvidenceAdmissionRule(
                        rule_id="fixture",
                        claim_roles=("derivation", "normative", "observation"),
                        capture_contracts=("test.orders-v1",),
                        admission="direct",
                        subject_binding="exact_claim_subject",
                    ),
                )
            ),
            **changes,
        }
    )


#: The document header fields a claims world's kind declares (each extract selects some).
ENTRIES_HEADER: dict[str, Any] = {
    "listed_from": {"at": "/listed_from", "parse": "datetime"},
    "snapshot": {"at": "/snapshot", "presence": "required"},
    "catalog_version": {"at": "/catalogVersion"},
    "catalog_date": {"at": "/catalogVersion", "parse": "date", "presence": "required"},
    "score_date": {"at": "/created", "parse": "datetime", "project": "utc_date"},
}


def entries_layout(
    capture: Any, rows: Contract = ROW, records: dict[str, Any] | None = None
) -> Any:
    """The world kind's layout: ``entries`` (every ``/entries/*`` record, keyed by its
    ``id``), ``entries_counted`` (the same, complete only when ``/count`` matches) and
    ``entries_unkeyed`` (no key); ``records`` adds or replaces record sets."""

    from tests.support.layouts import record_set, with_layout

    def entries(count_at: str | None, *, keyed: bool = True) -> dict[str, Any]:
        return record_set(
            at="/entries/*",
            row=rows.ref.spelling,
            key={"cve_id": {"at": "id", "type": f"key_part<{KIND}:cve_id>"}} if keyed else None,
            fields={name: {"at": name} for name in rows.fields},
            count_at=count_at,
        )

    return with_layout(
        capture,
        {
            "entries": entries(None),
            "entries_counted": entries("/count"),
            "entries_unkeyed": entries(None, keyed=False),
            **(records or {}),
        },
        ENTRIES_HEADER,
    )


def claims_world(
    tmp_path: Path,
    document: dict[str, Any],
    *,
    types: tuple[ClaimType, ...] = (),
    rows: Contract = ROW,
    capture_body_access: str = "open",
    seed_subjects: bool = True,
    records: dict[str, Any] | None = None,
) -> tuple[Any, Path]:
    import json

    instance = world(tmp_path, operation_build())
    root = tmp_path / "workspace"
    (root / "data").mkdir(parents=True)
    (root / "data" / "doc.json").write_text(json.dumps(document))
    kind = keyed_subject_kind(KIND, (KIND + ".cve_id",))
    key_type = claim_type(
        KIND + ".cve_id",
        "string",
        evidence_requirement="none",
        evidence_admission_policy=ClaimEvidenceAdmissionPolicy(rules=()),
    )
    capture = entries_layout(
        file_contract(
            **({} if capture_body_access == "open" else {"body_access": capture_body_access})
        ),
        rows,
        records,
    )
    all_types = types or (claim_type(),)
    accept_tree(
        instance,
        {
            capture_contract_path(capture.identity.name): render_capture_contract(capture),
            contract_path(rows.name, rows.version): render_contract(rows),
            subject_kind_path(KIND): render_subject_kind(kind),
            **{claim_type_path(t.predicate): render_claim_type(t) for t in (*all_types, key_type)},
        },
        name="claims-vocabulary",
    )
    if seed_subjects:
        for index, key in enumerate(dict.fromkeys(r["id"] for r in document.get("entries", []))):
            author(
                instance,
                SubjectInput(
                    kind="subject",
                    subject_kind=KIND,
                    key={"cve_id": key},
                    rationale="Watched vulnerability.",
                ),
                name=f"watched-{index}",
            )
    return instance, root


def claims_spec(
    *,
    mappings: list[dict[str, Any]] | None = None,
    steps: list[dict[str, Any]] | None = None,
    subject_create: str = "never",
    rows: Contract = ROW,
    **extra: Any,
) -> Any:
    return procedure_spec(
        "test.claims",
        reference_text=True,
        input={},
        output={},
        slots=extra.pop(
            "slots",
            {"fetch": {"capability": "workspace.file@1"}},
        ),
        hard_caps=procedure_limits(provider_calls=1, capture_bytes=65536),
        steps=steps
        or [
            {
                "call": "doc",
                "slot": "fetch",
                "captures": {"capture": "test.orders-v1"},
                "input": {
                    "logical_source": "commerce.production.orders",
                    "relative_path": "data/doc.json",
                },
            },
            {"extract": "entries", "capture": "$steps.doc.capture", "records": "entries"},
            {
                "id": "write",
                "for_each": "$steps.entries.records",
                "subject": {
                    "kind": KIND,
                    "key": {"cve_id": "$item.key.cve_id"},
                    "create": subject_create,
                },
                "claims": mappings or [{"type": PREDICATE, "value": "$item.fields.status"}],
            },
        ],
        **extra,
    )


def install(
    instance: Any,
    spec: Any,
    *,
    line_name: str = "test.claims-line",
    authority: str = "propose",
    parameters: dict[str, Any] | None = None,
    findings: tuple[str, ...] = (),
) -> None:
    author_procedure(instance, spec)
    author_line(
        instance,
        name=line_name,
        procedure=spec.procedure,
        parameters=parameters or {},
        max_authority=authority,
        findings={"inbox": list(findings)},
    )
    tree = instance.tree_at(instance.accepted_coordinate().git_oid)
    path = line_spec_path(line_name)
    line = parse_line_spec(tree[path], path=path)
    mandate = procedure_mandate(
        line_name,
        namespace=("claims", "subjects"),
        line=ArtifactPin(
            role="line", target=line.identity, artifact_digest=line_spec_digest(line).tagged
        ),
    )
    accept_tree(
        instance,
        {procedure_mandate_path(mandate.identity.name): render_procedure_mandate(mandate)},
        name=line_name + "-mandate",
    )


def run(instance: Any, root: Path, *, minute: int = 0, line: str = "test.claims-line") -> Any:
    from datetime import timedelta

    from cruxible_core.documents.workspace_file import WorkspaceFileReader
    from cruxible_core.runtime.provider_runtime import ProviderRuntimeOperator
    from cruxible_core.service.procedures.procedure_runs import (
        LineRunRequest,
        service_run_playbill_line,
    )
    from tests.support.operation_world import NOW, actor
    from tests.test_procedures.test_completeness_transfer import _Clock

    return service_run_playbill_line(
        instance,
        path_identity_digest=line,
        request=LineRunRequest(line=line),
        actor_context=actor(),
        caller_rung=2,
        daemon_clock=_Clock(NOW + timedelta(minutes=minute)),
        provider_runtime_operator=ProviderRuntimeOperator(root.parent / "state"),
        workspace_file_reader=WorkspaceFileReader(
            instance_id=instance.descriptor.instance_id,
            operating_profile="local",
            attached_roots=(root,),
            managed_roots=(instance.root,),
        ),
    )


def candidate_claims(instance: Any, state: Any) -> list[Any]:
    if state.status != "succeeded":
        raise AssertionError(str(state.terminal.model_dump(mode="json")))
    assert state.terminal_egress, state
    assert state.terminal_egress[0].proposal_id, state.terminal_egress
    evidence = instance.proposal_evidence()
    evaluation = evidence.read_evaluation(state.terminal_egress[0].proposal_id)
    candidate = evidence.read_candidate(evaluation.candidate_digest)
    tree = instance.proposal_tree(
        evaluation.evaluated_tree_oid, proposal_id=state.terminal_egress[0].proposal_id
    )
    return [
        parse_claim(tree[m.path], path=m.path)
        for m in candidate.members
        if m.path.startswith("claims/")
    ]


def activate(instance: Any, state: Any) -> None:
    service_activate_playbill_proposal(
        instance, proposal_id=state.terminal_egress[0].proposal_id, activated_by="owner"
    )


def test_claims_template_proposes_and_rerun_is_unchanged(tmp_path: Path) -> None:
    instance, root = claims_world(
        tmp_path, {"entries": [{"id": "CVE-2026-0001", "status": "open"}]}
    )
    install(instance, claims_spec())
    first = run(instance, root)
    (claim,) = candidate_claims(instance, first)
    assert claim.statement.object.value == "open"
    assert claim.backing.procedure_evidence.law == "claim-evidence-v2"
    assert claim.backing.procedure_evidence.value.basis == "extracted"
    activate(instance, first)
    second = run(instance, root, minute=1)
    assert second.status == "succeeded", second
    assert second.terminal_egress[0].proposal_id is None
    assert all(child.unchanged for child in second.terminal_egress[0].children)


@pytest.mark.parametrize("feature", ["when_absent", "covers", "enumeration", "mirror"])
def test_misplaced_or_unpaired_absence_instructions_are_refused(feature: str) -> None:
    from cruxible_client.contracts.artifacts import ArtifactNameRef

    with pytest.raises(ValidationError):
        ClaimsNode(
            node_id="write",
            for_each="$steps.entries.records",
            subject={"kind": KIND, "key": {"cve_id": "$item.key.cve_id"}},
            claims=(
                {
                    "type": ArtifactNameRef(
                        target=ArtifactIdentity(kind="ClaimType", name=PREDICATE)
                    ),
                    "value": "open",
                },
            ),
            **{feature: "mirror"},
        )


def test_replaces_is_one_role_policy() -> None:
    policy = ClaimPrecedence()
    assert policy.replacements("normative") == policy.roles
    assert "normative" not in policy.replacements("observation")
    assert policy.replacements("observation", ("observation",)) == ("observation",)
    with pytest.raises(ValueError, match="claims_replaces_forbidden"):
        policy.replacements("observation", ("normative",))


def test_invalid_mapping_is_excluded_and_valid_sibling_writes(tmp_path: Path) -> None:
    note = claim_type(KIND + ".note", "string")
    instance, root = claims_world(
        tmp_path,
        {"entries": [{"id": "CVE-2026-0001", "status": "Maybe", "note": "keep"}]},
        types=(claim_type(), note),
    )
    install(
        instance,
        claims_spec(
            mappings=[
                {"type": PREDICATE, "value": "$item.fields.status"},
                {"type": note.predicate, "value": "$item.fields.note"},
            ]
        ),
        findings=("extract_refused",),
    )
    state = run(instance, root)
    (claim,) = candidate_claims(instance, state)
    assert claim.statement.predicate == note.predicate
    (diagnostic,) = state.terminal_egress[0].claims_diagnostics
    assert diagnostic.kind == "extract_refused" and diagnostic.lexeme == "Maybe"
    assert diagnostic.problem == "not_in_enum"
    # The diagnostic is a typed inbox item, not a proposed invalid Claim.
    from cruxible_core.exhaust.line_inbox import LineInboxStore

    inbox = LineInboxStore(instance)
    with inbox.locked() as connection:
        assert connection.execute("SELECT COUNT(*) FROM items").fetchone()[0] == 1


def test_one_valued_change_revises_the_eligible_live_claim(tmp_path: Path) -> None:
    import json

    instance, root = claims_world(
        tmp_path, {"entries": [{"id": "CVE-2026-0001", "status": "open"}]}
    )
    install(instance, claims_spec())
    first = run(instance, root)
    (old,) = candidate_claims(instance, first)
    activate(instance, first)
    (root / "data/doc.json").write_text(
        json.dumps({"entries": [{"id": "CVE-2026-0001", "status": "closed"}]})
    )
    second = run(instance, root, minute=1)
    (revised,) = candidate_claims(instance, second)
    assert revised.identity == old.identity
    assert revised.statement.object.value == "closed"
    assert revised.lifecycle.predecessor_digest is not None


def test_a_normative_holder_is_protected_before_proposal(tmp_path: Path) -> None:
    instance, root = claims_world(
        tmp_path, {"entries": [{"id": "CVE-2026-0001", "status": "open"}]}
    )
    install(
        instance,
        claims_spec(
            mappings=[{"type": PREDICATE, "value": "$item.fields.status", "role": "normative"}]
        ),
    )
    first = run(instance, root)
    (held,) = candidate_claims(instance, first)
    activate(instance, first)
    # A second Procedure writes a different observation in the same slot.
    import json

    (root / "data/doc.json").write_text(
        json.dumps({"entries": [{"id": "CVE-2026-0001", "status": "closed"}]})
    )
    from tests.support.procedures import procedure_spec as spec_builder

    observed = claims_spec()
    observed = spec_builder(
        base=observed.model_dump(mode="python", by_alias=True), procedure="test.observed"
    )
    install(instance, observed, line_name="test.observed-line")
    state = run(instance, root, line="test.observed-line", minute=1)
    assert state.status == "succeeded", state.terminal
    egress = state.terminal_egress[0]
    assert egress.proposal_id is None
    (diagnostic,) = egress.claims_diagnostics
    from cruxible_client.contracts.procedures.node_summary import run_counts

    (refusal,) = run_counts((), findings=(diagnostic,)).top_refusals
    assert (refusal.target, refusal.held_role, refusal.incoming_role) == (
        diagnostic.target,
        "normative",
        "observation",
    )
    assert diagnostic.kind == "held_disagrees"
    assert diagnostic.claim == held.identity.name and diagnostic.role == "normative"


def test_cardinality_many_list_extraction_validation_and_repeat_runs(tmp_path: Path) -> None:
    """Cardinality=many accepts lists/empty lists, dedupes, and rejects bad/one-valued lists."""
    import json

    from cruxible_client.contracts.policies import ClaimResolutionPolicy

    imports_pred = KIND + ".import_names"
    imports_ct = claim_type(
        imports_pred,
        "string{max_len: 128}",
        cardinality="many",
        resolution_policy=ClaimResolutionPolicy(
            cardinality="many", eligible_verdicts=("supported",), selector="all"
        ),
    )
    row_contract = Contract.model_validate(
        {
            "name": "test.many-extract.row",
            "version": 1,
            "fields": {
                "status": "enum[open, closed, unknown]?",
                "import_names": "list<string{max_len: 128}>{max_items: 100}?",
                "single_import": "string{max_len: 128}?",
            },
        }
    )
    instance, root = claims_world(
        tmp_path,
        {
            "entries": [
                {
                    "id": "CVE-2026-0001",
                    "status": "open",
                    "import_names": ["jinja2", "itsdangerous", "jinja2"],
                },
                {"id": "CVE-2026-0002", "status": "open", "import_names": []},
                {"id": "CVE-2026-0003", "status": "open", "single_import": "solo"},
                {"id": "CVE-2026-0004", "status": "open", "import_names": ["ok", 123]},
                {"id": "CVE-2026-0005", "status": ["open"], "import_names": ["click"]},
            ]
        },
        types=(claim_type(), imports_ct),
        rows=row_contract,
    )
    # Admission MUST reject list<string> mapped to a cardinality="one" ClaimType.
    from cruxible_core.procedures.claims_typing import ClaimsTypingRefused

    with pytest.raises(Exception) as bad_admit:
        install(
            instance,
            claims_spec(
                mappings=[
                    {"type": PREDICATE, "value": "$item.fields.import_names"},
                ]
            ),
        )
    assert isinstance(bad_admit.value, ClaimsTypingRefused) or "not assignable" in str(
        bad_admit.value
    )

    install(
        instance,
        claims_spec(
            mappings=[
                {"type": PREDICATE, "value": "$item.fields.status"},
                {"type": imports_pred, "value": "$item.fields.import_names"},
                {"type": imports_pred, "value": "$item.fields.single_import"},
            ]
        ),
        findings=("extract_refused",),
    )

    first = run(instance, root)
    assert first.status == "succeeded", first.terminal
    claims = candidate_claims(instance, first)

    by_pred_subj: dict[tuple[str, str], list[Any]] = {}
    for claim in claims:
        subj = claim.statement.subject.artifact_path
        by_pred_subj.setdefault((claim.statement.predicate, subj), []).append(
            claim.statement.object.value
        )

    # CVE-2026-0001: deduplicated list ["itsdangerous", "jinja2"].
    subj1 = next(s for p, s in by_pred_subj if p == imports_pred and "0001" in s)
    assert sorted(by_pred_subj[(imports_pred, subj1)]) == ["itsdangerous", "jinja2"]
    # CVE-2026-0002: empty list [] emits zero import_names claims (and zero diagnostics).
    assert not any(p == imports_pred and "0002" in s for p, s in by_pred_subj)
    # CVE-2026-0003: scalar compatibility preserved.
    subj3 = next(s for p, s in by_pred_subj if p == imports_pred and "0003" in s)
    assert by_pred_subj[(imports_pred, subj3)] == ["solo"]
    # CVE-2026-0004: invalid element [123] refused; no partial "ok" emitted.
    assert not any(p == imports_pred and "0004" in s for p, s in by_pred_subj)
    # CVE-2026-0005: cardinality="one" status=["open"] refused; sibling import_names=["click"] kept.
    assert not any(p == PREDICATE and "0005" in s for p, s in by_pred_subj)
    subj5 = next(s for p, s in by_pred_subj if p == imports_pred and "0005" in s)
    assert by_pred_subj[(imports_pred, subj5)] == ["click"]

    diagnostics = first.terminal_egress[0].claims_diagnostics
    refused = [d for d in diagnostics if d.kind == "extract_refused"]
    assert len(refused) == 2
    assert {d.problem for d in refused} == {"type_mismatch"}
    assert any("0004" in d.target and imports_pred in d.target for d in refused)
    assert any("0005" in d.target and PREDICATE in d.target for d in refused)

    # Activate and run a deterministic repeat with reordered list elements -> unchanged.
    activate(instance, first)
    (root / "data/doc.json").write_text(
        json.dumps(
            {
                "entries": [
                    {
                        "id": "CVE-2026-0001",
                        "status": "open",
                        "import_names": ["itsdangerous", "jinja2"],
                    },
                    {"id": "CVE-2026-0002", "status": "open", "import_names": []},
                    {"id": "CVE-2026-0003", "status": "open", "single_import": "solo"},
                ]
            }
        )
    )
    second = run(instance, root, minute=1)
    assert second.status == "succeeded", second.terminal
    assert second.terminal_egress[0].proposal_id is None


def test_cardinality_many_list_update_replacement_with_mirror_absence(tmp_path: Path) -> None:
    """Cardinality=many list updates add new members and retire removed members under mirror."""
    import json

    from cruxible_client.contracts.policies import ClaimResolutionPolicy
    from tests.test_pilot.support import _watched

    def live_claim_values(inst: Any, predicate: str) -> set[Any]:
        tree = inst.tree_at(inst.accepted_coordinate().git_oid)
        values: set[Any] = set()
        for path, raw_bytes in tree.items():
            if not path.startswith("claims/"):
                continue
            claim = parse_claim(raw_bytes, path=path)
            if claim.statement.predicate == predicate and claim.lifecycle.state == "live":
                values.add(claim.statement.object.value)
        return values

    imports_pred = KIND + ".import_names"
    imports_ct = claim_type(
        imports_pred,
        "string{max_len: 128}",
        cardinality="many",
        resolution_policy=ClaimResolutionPolicy(
            cardinality="many", eligible_verdicts=("supported",), selector="all"
        ),
    )
    row_contract = Contract.model_validate(
        {
            "name": "test.many-mirror.row",
            "version": 1,
            "fields": {"import_names": "list<string{max_len: 128}>{max_items: 100}?"},
        }
    )
    instance, root = claims_world(
        tmp_path,
        {
            "count": 1,
            "entries": [{"id": "CVE-2026-0001", "import_names": ["itsdangerous", "jinja2"]}],
        },
        types=(imports_ct,),
        rows=row_contract,
    )
    _watched(instance)
    raw = claims_spec(
        mappings=[
            {
                "type": imports_pred,
                "value": "$item.fields.import_names",
            }
        ]
    ).model_dump(mode="python", by_alias=True)
    raw["steps"][-2]["records"] = "entries_counted"
    raw["steps"][-1]["claims"][0]["when_absent"] = "mirror"
    raw["steps"][-1]["expect"] = {"$ref": "step", "step": "watched", "path": ["rows"]}
    raw["steps"].insert(
        0,
        {
            "read": "watched",
            "query": "security.watched-vulnerabilities",
        },
    )
    install(instance, procedure_spec(base=raw))

    # Run 1: seeds ["itsdangerous", "jinja2"].
    first = run(instance, root)
    assert first.status == "succeeded", first.terminal
    activate(instance, first)
    assert live_claim_values(instance, imports_pred) == {"itsdangerous", "jinja2"}

    # Run 2: replaces set with ["jinja2", "werkzeug"]
    # (keeps jinja2, adds werkzeug, retires itsdangerous).
    (root / "data/doc.json").write_text(
        json.dumps(
            {
                "count": 1,
                "entries": [{"id": "CVE-2026-0001", "import_names": ["jinja2", "werkzeug"]}],
            }
        )
    )
    second = run(instance, root, minute=1)
    assert second.status == "succeeded", second.terminal
    activate(instance, second)
    assert live_claim_values(instance, imports_pred) == {"jinja2", "werkzeug"}

    # Run 3: empty list [] retires all remaining members cleanly.
    (root / "data/doc.json").write_text(
        json.dumps({"count": 1, "entries": [{"id": "CVE-2026-0001", "import_names": []}]})
    )
    third = run(instance, root, minute=2)
    assert third.status == "succeeded", third.terminal
    activate(instance, third)
    assert live_claim_values(instance, imports_pred) == set()


def test_cardinality_many_mirror_absence_preserves_subject_filtered_out_of_for_each(
    tmp_path: Path,
) -> None:
    """Filtering subject B out of for_each must NOT retire B's still-present list claims."""
    import json

    from cruxible_client.contracts.policies import ClaimResolutionPolicy
    from tests.test_pilot.support import _watched

    def live_claims_by_subject(inst: Any, predicate: str) -> dict[str, set[Any]]:
        tree = inst.tree_at(inst.accepted_coordinate().git_oid)
        out: dict[str, set[Any]] = {}
        for path, raw_bytes in tree.items():
            if not path.startswith("claims/"):
                continue
            claim = parse_claim(raw_bytes, path=path)
            if claim.statement.predicate == predicate and claim.lifecycle.state == "live":
                out.setdefault(claim.statement.subject.artifact_path, set()).add(
                    claim.statement.object.value
                )
        return out

    imports_pred = KIND + ".import_names"
    imports_ct = claim_type(
        imports_pred,
        "string{max_len: 128}",
        cardinality="many",
        resolution_policy=ClaimResolutionPolicy(
            cardinality="many", eligible_verdicts=("supported",), selector="all"
        ),
    )
    row_contract = Contract.model_validate(
        {
            "name": "test.many-filter.row",
            "version": 1,
            "fields": {
                "status": "enum[open, closed]?",
                "import_names": "list<string{max_len: 128}>{max_items: 100}?",
            },
        }
    )
    instance, root = claims_world(
        tmp_path,
        {
            "count": 2,
            "entries": [
                {
                    "id": "CVE-2026-0001",
                    "status": "open",
                    "import_names": ["alpha", "beta"],
                },
                {
                    "id": "CVE-2026-0002",
                    "status": "open",
                    "import_names": ["gamma", "delta"],
                },
            ],
        },
        types=(claim_type(), imports_ct),
        rows=row_contract,
    )
    _watched(instance)
    raw = claims_spec(
        mappings=[{"type": imports_pred, "value": "$item.fields.import_names"}]
    ).model_dump(mode="python", by_alias=True)
    raw["steps"][-2]["records"] = "entries_counted"
    extract_step = raw["steps"][-2]
    claims_step = raw["steps"][-1]
    filter_step = {
        "transform": "only_open",
        "kind": "filter",
        "spec": {
            "input": {"$ref": "step", "step": extract_step["extract"], "path": ["records"]},
            "where": {
                "op": "eq",
                "left": {"$ref": "item", "path": ["fields", "status"]},
                "right": {"literal": "open"},
            },
        },
    }
    claims_step["for_each"] = {"$ref": "step", "step": "only_open", "path": ["records"]}
    claims_step["claims"][0]["when_absent"] = "mirror"
    claims_step["expect"] = {"$ref": "step", "step": "watched", "path": ["rows"]}
    raw["steps"].insert(-1, filter_step)
    raw["steps"].insert(0, {"read": "watched", "query": "security.watched-vulnerabilities"})
    install(instance, procedure_spec(base=raw))

    # Run 1: both A and B have status="open", seeding both subjects' lists.
    first = run(instance, root)
    assert first.status == "succeeded", first.terminal
    activate(instance, first)
    seeded = live_claims_by_subject(instance, imports_pred)
    subj_a = next(k for k in seeded if "0001" in k)
    subj_b = next(k for k in seeded if "0002" in k)
    assert seeded[subj_a] == {"alpha", "beta"}
    assert seeded[subj_b] == {"gamma", "delta"}

    # Run 2: A stays "open" and shrinks to ["alpha"]; B becomes "closed" so it is filtered
    # out of for_each, while its full enumeration still lists ["gamma", "delta"].
    (root / "data/doc.json").write_text(
        json.dumps(
            {
                "count": 2,
                "entries": [
                    {"id": "CVE-2026-0001", "status": "open", "import_names": ["alpha"]},
                    {
                        "id": "CVE-2026-0002",
                        "status": "closed",
                        "import_names": ["gamma", "delta"],
                    },
                ],
            }
        )
    )
    second = run(instance, root, minute=1)
    assert second.status == "succeeded", second.terminal
    activate(instance, second)
    after = live_claims_by_subject(instance, imports_pred)
    assert after[subj_a] == {"alpha"}
    assert after[subj_b] == {"gamma", "delta"}
