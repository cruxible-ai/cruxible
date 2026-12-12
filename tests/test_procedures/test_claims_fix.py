"""Review regressions: core-only receipts, conservative bases and bounded diagnostics."""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from cruxible_client.contracts.artifacts import ArtifactPin
from cruxible_client.contracts.claim_types import (
    claim_type_digest,
    claim_type_path,
    parse_claim_type,
)
from cruxible_client.contracts.procedures.line_specs import (
    line_spec_digest,
    line_spec_path,
    parse_line_spec,
)
from cruxible_core.exhaust.line_inbox import LineInboxStore
from tests.core_support._identity_support import accept_tree
from tests.support.operation_world import NOW, Invoker, Operator, actor, author_procedure
from tests.support.procedures import procedure_spec
from tests.test_procedures.test_claims_terminal import (
    KIND,
    PREDICATE,
    activate,
    candidate_claims,
    claim_type,
    claims_spec,
    claims_world,
    install,
    run,
)

# Executor-only fixtures: these tests author Procedure step kinds the template
# closes at authoring (D-R37 h1) to cover their executor handlers (h3).
pytestmark = pytest.mark.executor_only


class _MixedInvoker(Invoker):
    def invoke_provider(self, **kwargs: Any) -> Any:
        from tests.test_procedures.test_procedure_source_runs import _WorkspaceInvoker

        if "bytes" in kwargs["context"].input:
            return _WorkspaceInvoker().invoke_provider(**kwargs)
        return super().invoke_provider(**kwargs)


def _reader(instance: Any, root: Path) -> Any:
    from cruxible_core.documents.workspace_file import WorkspaceFileReader

    return WorkspaceFileReader(
        instance_id=instance.descriptor.instance_id,
        operating_profile="local",
        attached_roots=(root,),
        managed_roots=(instance.root,),
    )


def _direct(instance: Any, root: Path, spec: Any, payload: object) -> Any:
    from cruxible_core.service.procedures.procedure_runs import (
        ProcedureRunRequest,
        service_run_playbill_procedure,
    )

    author_procedure(instance, spec)
    return service_run_playbill_procedure(
        instance,
        name=spec.procedure,
        request=ProcedureRunRequest(input=payload, evaluation_time=NOW),
        actor_context=actor(),
        caller_rung=2,
        provider_runtime_operator=Operator(_MixedInvoker()),
        workspace_file_reader=_reader(instance, root),
    )


def _inbox(instance: Any) -> tuple[Any, ...]:
    store = LineInboxStore(instance)
    page, _ = store.page(line=None, status=None, limit=1000, cursor=None)
    return tuple(store.get(item.envelope.item_id) for item in page)


def _grant_settle(
    instance: Any,
    line_name: str,
    predicate: str,
    *,
    changes: Any = None,
    value: Any = None,
    subjects: str | None = None,
    with_condition: bool = True,
) -> str:
    """Accept a settle grant over one ClaimType; return its digest."""
    from cruxible_client.contracts.procedure_mandates import (
        MandateClaimScope,
        MandateCondition,
        procedure_mandate_path,
        render_procedure_mandate,
    )
    from cruxible_client.contracts.query.definitions import (
        query_definition_digest,
        query_definition_path,
        render_query_definition,
    )
    from tests.support.mandates import procedure_mandate, scope_changes
    from tests.test_procedures.test_procedure_settlement_delivery import _condition

    tree = instance.tree_at(instance.accepted_coordinate().git_oid)
    line = parse_line_spec(tree[line_spec_path(line_name)], path=line_spec_path(line_name))
    ct = parse_claim_type(tree[claim_type_path(predicate)], path=claim_type_path(predicate))
    query = _condition(only_subject=None)
    query = query.model_copy(
        update={"entry": query.entry.model_copy(update={"subject_kinds": (KIND,)})}
    )
    mandate = procedure_mandate(
        line_name + "-settle",
        grants="settle",
        namespace=("claims",),
        line=ArtifactPin(
            role="line", target=line.identity, artifact_digest=line_spec_digest(line).tagged
        ),
        scope=(
            MandateClaimScope(
                claim_type=ArtifactPin(
                    role="claim-type",
                    target=ct.identity,
                    artifact_digest=claim_type_digest(ct).tagged,
                ),
                changes=changes or scope_changes("create", "revise"),
                value=value,
            ),
        ),
        subjects=subjects,
        condition=MandateCondition(
            query=ArtifactPin(
                role="condition-query",
                target=query.identity,
                artifact_digest=query_definition_digest(query).tagged,
            ),
            binding_parameter="advisory_id",
            required_fields=("id",),
            fallback="propose",
        )
        if with_condition
        else None,
    )
    accept_tree(
        instance,
        {
            query_definition_path(query.identity.name): render_query_definition(query),
            procedure_mandate_path(mandate.identity.name): render_procedure_mandate(mandate),
        },
        name="settle-grant",
    )
    from cruxible_client.contracts.procedure_mandates import procedure_mandate_digest

    return procedure_mandate_digest(mandate).tagged


@pytest.mark.parametrize("kind", ["propose_change_set", "settle_change_set"])
def test_authored_command_terminals_are_retired(kind: str) -> None:
    from cruxible_client.contracts.procedures.nodes import RetiredNodeKind, refuse_retired_kinds

    with pytest.raises(RetiredNodeKind, match="claims"):
        refuse_retired_kinds(
            [
                {
                    "kind": kind,
                    "node_id": "write",
                    "candidate_templates": [{"procedure_evidence": {}}],
                }
            ]
        )


@pytest.mark.parametrize(
    "field",
    [
        "revises",
        "retires",
        "source",
        "citation_role",
        "existing_claim_dispositions",
        "procedure_evidence",
    ],
)
def test_provider_data_cannot_supply_claim_commands(tmp_path: Path, field: str) -> None:
    instance, root = claims_world(
        tmp_path, {"entries": [{"id": "CVE-2026-0001", "status": "open", field: "forged"}]}
    )
    install(instance, claims_spec())
    state = run(instance, root)
    assert state.status == "succeeded", state.terminal
    (claim,) = candidate_claims(instance, state)
    assert claim.statement.object.value == "open"
    assert claim.lifecycle.predecessor_digest is None
    assert claim.backing.procedure_evidence.value.basis == "extracted"
    assert claim.backing.procedure_evidence.value.extractor_version != "forged"


def test_authored_literal_receipt_is_refused_before_acceptance(tmp_path: Path) -> None:
    from cruxible_core.authoring.lowering import AuthoringLoweringError

    instance, _root = claims_world(tmp_path, {"entries": []})
    base = claims_spec().model_dump(mode="python", by_alias=True)
    base["steps"][-1] = {
        "id": "write",
        "propose": [{"procedure_evidence": {"value": {"basis": "extracted"}}}],
        "result": {},
    }
    before = instance.accepted_coordinate()
    with pytest.raises(
        (AuthoringLoweringError, ValidationError), match="procedure_node_kind_retired.*claims"
    ):
        author_procedure(instance, procedure_spec(base=base))
    assert instance.accepted_coordinate() == before


@pytest.mark.parametrize("feature", ["when_absent", "covers", "enumeration", "mirror"])
def test_misplaced_or_unpaired_absence_in_authored_spec_is_refused(feature: str) -> None:
    base = claims_spec().model_dump(mode="python", by_alias=True)
    base["steps"][-1][feature] = "mirror"
    with pytest.raises(ValidationError):
        procedure_spec(base=base, reference_text=True)


@pytest.mark.parametrize("capture", [True, False], ids=["extract-row", "no-capture"])
def test_input_value_is_inadmissible_not_extracted(tmp_path: Path, capture: bool) -> None:
    instance, root = claims_world(
        tmp_path, {"entries": [{"id": "CVE-2026-0001", "status": "open"}]}
    )
    base = claims_spec().model_dump(mode="python", by_alias=True)
    base["input"] = {"status": "enum[open, closed, unknown]"}
    base["steps"][-1]["claims"][0]["value"] = "$input.status"
    if not capture:
        base["slots"] = {}
        terminal = base["steps"][-1]
        terminal["for_each"] = "$steps.rows.rows"
        terminal["subject"]["key"] = {"cve_id": "$item.key"}
        base["steps"] = [
            {"project": "rows", "fields": {"rows": [{"key": "CVE-2026-0001"}]}},
            terminal,
        ]
    state = _direct(
        instance, root, procedure_spec(base=base, reference_text=True), {"status": "closed"}
    )
    assert state.status == "succeeded", state.terminal
    assert state.terminal_egress[0].proposal_id is None
    (diagnostic,) = state.terminal_egress[0].claims_diagnostics
    assert diagnostic.kind == "extract_refused" and diagnostic.problem == "basis_unsupported"


@pytest.mark.parametrize("value_source", ["read", "literal", "params"])
def test_query_joined_basis_and_unchanged_constant_handling(
    tmp_path: Path, value_source: str
) -> None:
    from tests.test_pilot.support import kev_spec, pilot_world

    base = kev_spec().model_dump(mode="python", by_alias=True)
    base["procedure"] = "test.query-joined"
    base["params"]["constant"] = "string{max_len: 256}"
    base["steps"].insert(
        -1,
        {
            "transform": "keyed",
            "kind": "shape",
            "spec": {
                "input": "$steps.entries.records",
                "fields": {"cve_id": {"from": "$item.key.cve_id"}},
            },
        },
    )
    base["steps"].insert(
        -1,
        {
            "transform": "joined",
            "kind": "join",
            "spec": {
                "left": "$steps.keyed.records",
                "right": "$steps.watched.rows",
                "left_field": "cve_id",
                "right_field": "cve_id",
                "right_fields": {"from_read": "subject_id"},
            },
        },
    )
    base["steps"].insert(
        -1,
        {
            "transform": "typed",
            "kind": "shape",
            "spec": {
                "input": "$steps.joined.records",
                "fields": {
                    "from_read": {"from": "$item.fields.from_read", "as": "string{max_len: 256}"}
                },
            },
        },
    )
    terminal = base["steps"][-1]
    terminal["for_each"] = "$steps.typed.records"
    terminal["subject"]["key"] = {"cve_id": "CVE-2026-0001"}
    value = {
        "read": "$item.fields.from_read",
        "literal": "A declared constant.",
        "params": "$params.constant",
    }[value_source]
    terminal["claims"] = [{"type": KIND + ".notes", "value": value}]
    instance, root = pilot_world(tmp_path, "kev.json")
    # One matched row keeps a constant from restating the same slot twice.
    document = json.loads((root / "data/kev.json").read_text())
    document["vulnerabilities"] = document["vulnerabilities"][:1]
    document["count"] = 1
    (root / "data/kev.json").write_text(json.dumps(document))
    from cruxible_client.contracts.claim_types import render_claim_type

    note = claim_type(KIND + ".notes", "string", evidence_requirement="none")
    accept_tree(instance, {claim_type_path(note.predicate): render_claim_type(note)}, name="notes")
    base["steps"][-1]["claims"][0]["type"] = note.predicate
    spec = procedure_spec(base=base, reference_text=True)
    install(
        instance,
        spec,
        line_name="test.joined",
        parameters={
            "logical_source": "commerce.production.orders",
            "relative_path": "data/kev.json",
            "constant": "A declared parameter.",
        },
    )
    state = run(instance, root, line="test.joined")
    assert state.status == "succeeded", state.terminal
    if value_source == "read":
        assert state.terminal_egress[0].proposal_id is None
        assert {d.problem for d in state.terminal_egress[0].claims_diagnostics} == {
            "basis_unsupported"
        }
    else:
        (claim,) = candidate_claims(instance, state)
        assert claim.backing.procedure_evidence.value.basis == "extracted"
        assert claim.statement.object.value == (
            value if value_source == "literal" else "A declared parameter."
        )


def test_diagnostics_are_typed_bounded_and_not_reposted(tmp_path: Path) -> None:
    from cruxible_client.contracts.claim_evidence import ClaimsDiagnostic

    instance, root = claims_world(
        tmp_path, {"entries": [{"id": f"CVE-2026-{i:04d}", "status": "Maybe"} for i in range(1, 6)]}
    )
    install(
        instance,
        claims_spec(mappings=[{"type": PREDICATE, "value": "$item.fields.status"}] * 201),
        findings=("extract_refused",),
    )
    first = run(instance, root)
    assert first.status == "succeeded", first.terminal
    (egress,) = first.terminal_egress
    assert egress.claims_diagnostics_count == 1005
    assert len(egress.claims_diagnostics) == 100 and egress.claims_diagnostics_truncated == 905
    assert egress.claims_diagnostics_inbox_truncation.selected == 1005
    assert egress.claims_diagnostics_inbox_truncation.posted == 1000
    before = _inbox(instance)
    assert len(before) == 5
    diagnostics = [ClaimsDiagnostic.model_validate(item.payload) for item in before]
    # A posted finding carries only the fields it has: no null, empty or zero field.
    for item in before:
        assert all(value not in (None, [], 0) for value in item.payload.values()), item.payload
        assert item.payload == diagnostics[before.index(item)].model_dump(mode="json")
    assert {d.target for d in diagnostics} == {
        KIND + ':{"cve_id":"CVE-2026-' + f"{i:04d}" + '"}:' + PREDICATE for i in range(1, 6)
    }
    store = LineInboxStore(instance)
    with store.locked() as conn:
        sequence = conn.execute("SELECT sequence FROM progress").fetchone()[0]
    second = run(instance, root, minute=1)
    assert second.status == "succeeded", second.terminal
    assert _inbox(instance) == before
    with store.locked() as conn:
        assert conn.execute("SELECT sequence FROM progress").fetchone()[0] == sequence


def test_diagnostics_are_not_posted_before_refused_delivery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cruxible_core.procedures.proposal_delivery import (
        ProposalDeliveryRefused,
        ProposalTerminalEgressSink,
    )

    note = claim_type(KIND + ".note", "string")
    instance, root = claims_world(
        tmp_path,
        {"entries": [{"id": "CVE-2026-0001", "status": "Maybe", "note": "valid"}]},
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
    )

    def refuse(*args: Any, **kwargs: Any) -> Any:
        raise ProposalDeliveryRefused("proposal_item_invalid", "refused delivery")

    monkeypatch.setattr(ProposalTerminalEgressSink, "prepare_terminal_egress", refuse)
    state = run(instance, root)
    assert state.status == "node_refused"
    assert state.findings_count == 1
    assert state.findings[0].kind == "extract_refused"
    assert not _inbox(instance)


def test_many_value_canonical_refresh_respects_protected_holder(tmp_path: Path) -> None:
    from cruxible_client.contracts.claim_types import ClaimPrecedence
    from cruxible_client.contracts.policies import ClaimResolutionPolicy

    ct = claim_type(
        value="string",
        canonical_form=("casefold",),
        cardinality="many",
        precedence=ClaimPrecedence(revisable_by_procedures=()),
        resolution_policy=ClaimResolutionPolicy(
            cardinality="many", eligible_verdicts=("supported",), selector="all"
        ),
    )
    instance, root = claims_world(
        tmp_path,
        {"entries": [{"id": "CVE-2026-0001", "status": "open", "note": "open"}]},
        types=(ct,),
    )
    install(instance, claims_spec(mappings=[{"type": PREDICATE, "value": "$item.fields.note"}]))
    activate(instance, run(instance, root))
    before = instance.accepted_coordinate()
    (root / "data/doc.json").write_text(
        json.dumps({"entries": [{"id": "CVE-2026-0001", "status": "open", "note": "OPEN"}]})
    )
    state = run(instance, root, minute=1)
    assert state.status == "succeeded", state.terminal
    assert state.terminal_egress[0].proposal_id is None
    assert not state.terminal_egress[0].claims_diagnostics
    assert state.terminal_egress[0].claims_same_count == 1
    assert instance.accepted_coordinate() == before
    assert not _inbox(instance)


def test_a_diagnostic_serializes_only_the_fields_it_has() -> None:
    from cruxible_client.contracts.claim_evidence import ClaimsDiagnostic, CompletenessReason

    bare = ClaimsDiagnostic(kind="slot_contested", target="subjects/x.json:x.status")
    assert bare.model_dump(mode="json") == {
        "kind": "slot_contested",
        "target": "subjects/x.json:x.status",
    }
    incomplete = ClaimsDiagnostic(
        kind="incomplete_source",
        target="write",
        problem="source_incomplete",
        source_incomplete=True,
        incomplete_reasons=(CompletenessReason(node="entries", kind="count_mismatch"),),
    )
    assert incomplete.model_dump(mode="json") == {
        "kind": "incomplete_source",
        "target": "write",
        "problem": "source_incomplete",
        "source_incomplete": True,
        "incomplete_reasons": [{"node": "entries", "kind": "count_mismatch", "inputs": []}],
    }
    # A payload posted before nulls were left out still reads as the same finding.
    legacy = {
        "kind": "incomplete_source",
        "target": "write",
        "field": None,
        "problem": "source_incomplete",
        "lexeme": None,
        "input": None,
        "claim": None,
        "role": None,
        "source_incomplete": True,
        "key": None,
        "record_locators": [],
        "record_count": 0,
        "held_value": None,
        "incoming_value": None,
    }
    assert ClaimsDiagnostic.model_validate(legacy).model_dump(mode="json") == {
        "kind": "incomplete_source",
        "target": "write",
        "problem": "source_incomplete",
        "source_incomplete": True,
    }


def test_incomplete_reasons_follow_the_lineage_to_its_root() -> None:
    from cruxible_client.contracts.claim_evidence import CompletenessReason
    from cruxible_core.procedures.completeness import Completeness

    completeness = Completeness()
    completeness.mark("doc", False)
    completeness.note("fetch_doc", "may_truncate")
    completeness.mark("entries", False)
    completeness.mark("unrelated", False)
    completeness.note("unrelated_node", "count_mismatch")
    reasons = completeness.reasons_for(
        (("entries", ()), ("fine", ())),
        producers={"doc": "fetch_doc"},
        upstream={"entries": ("doc",)},
    )
    assert reasons == (
        CompletenessReason(node="entries", kind="incomplete_input"),
        CompletenessReason(node="fetch_doc", kind="may_truncate"),
    )
    assert completeness.reasons_for((("fine", ()),)) == ()


def test_incomplete_source_names_only_own_aliases() -> None:
    from cruxible_core.procedures.completeness import Completeness

    completeness = Completeness(incomplete={"own", "unrelated"})
    assert completeness.incomplete_inputs((("own", ()), ("complete", ()))) == ["own"]


def test_inbox_reasons_stay_with_their_own_node() -> None:
    from cruxible_client.contracts.procedures.models import InboxEgressNode
    from cruxible_client.contracts.shapes import Contract
    from cruxible_core.procedures.execution import _inbox_items, _RunState

    contract = Contract.model_validate(
        {
            "name": "test.requires_complete_input",
            "version": 1,
            "fields": {
                "status": {
                    "type": "enum[open, closed, unknown]",
                    "requires_complete_input": ["closed"],
                    "incomplete_fallback": "unknown",
                },
            },
        }
    )
    state = _RunState(outputs={"own": {"status": "closed"}}, input_payload={}, parameters={})
    state.completeness.incomplete.update({"own", "unrelated"})
    state.completeness.note("own", "invalid_record")
    state.completeness.note("unrelated", "count_mismatch")
    for node_id in ("first", "second"):
        node = InboxEgressNode(
            node_id=node_id, contract=contract.ref, fields={"status": "$steps.own.status"}
        )
        values, _tokens = _inbox_items(
            node, state=state, contract=contract, resolve=lambda _ref: None, enums=None, keys=None
        )
        assert values == [{"status": "unknown"}]
    assert set(state.claims_diagnostics) == {"first", "second"}
    for reasons in state.claims_diagnostics.values():
        assert reasons.count == 1
        assert reasons.reasons[0].input == "own"
        assert [(r.node, r.kind) for r in reasons.reasons[0].incomplete_reasons] == [
            ("own", "invalid_record")
        ]
        assert reasons.findings == reasons.reasons


def measured_line(tmp_path: Path) -> tuple[Any, Path, Any]:
    """A settle Line whose one Claim value a provider operation computes (basis measured)."""

    score = claim_type(KIND + ".score", "int", value_type={"type": "integer"})
    instance, root = claims_world(
        tmp_path, {"entries": [{"id": "CVE-2026-0001", "status": "open"}]}, types=(score,)
    )
    base = claims_spec().model_dump(mode="python", by_alias=True)
    base["slots"]["compute"] = {"capability": "test.compute@1"}
    base["hard_caps"]["provider_calls"] = 2
    base["steps"].insert(-1, {"call": "computed", "slot": "compute", "input": {"value": 1}})
    base["steps"].insert(
        -1,
        {
            "project": "rows",
            "fields": {
                "rows": [
                    {
                        "key": "CVE-2026-0001",
                        "value": "$steps.computed.value",
                        "observation": "$steps.entries.header",
                    }
                ]
            },
        },
    )
    base["steps"][-1].update(
        for_each="$steps.rows.rows",
        subject={"kind": KIND, "key": {"cve_id": "$item.key"}},
        claims=[{"type": score.predicate, "value": "$item.value"}],
    )
    spec = procedure_spec(base=base, reference_text=True)
    install(instance, spec, authority="settle")
    return instance, root, score


def run_measured(instance: Any, root: Path, *, minute: int = 1, value: int = 1) -> Any:
    """Run the measured Line once; the provider answers ``value + 1``."""

    from cruxible_core.service.procedures.procedure_runs import (
        LineRunRequest,
        service_run_playbill_line,
    )
    from tests.test_procedures.test_completeness_transfer import _Clock

    return service_run_playbill_line(
        instance,
        path_identity_digest="test.claims-line",
        request=LineRunRequest(line="test.claims-line"),
        actor_context=actor(),
        caller_rung=2,
        daemon_clock=_Clock(NOW + timedelta(minutes=minute)),
        provider_runtime_operator=Operator(_MixedInvoker(output=lambda _c: {"value": value + 1})),
        workspace_file_reader=_reader(instance, root),
    )


@pytest.mark.parametrize("listed", (False, True))
def test_measured_receipt_settles_only_when_the_scope_lists_measured(
    tmp_path: Path, listed: bool
) -> None:
    from tests.support.mandates import scope_changes

    instance, root, score = measured_line(tmp_path)
    basis = ("extracted", "measured") if listed else ("extracted",)
    _grant_settle(
        instance, "test.claims-line", score.predicate, changes=scope_changes("create", basis=basis)
    )
    before = instance.accepted_coordinate()
    state = run_measured(instance, root)
    (measured,) = candidate_claims(instance, state)
    receipt = measured.backing.procedure_evidence.value
    assert receipt.basis == "measured"
    assert receipt.operation == "compute" and receipt.build.target.kind == "Provider"
    tree = instance.tree_at(before.git_oid)
    line = parse_line_spec(
        tree[line_spec_path("test.claims-line")], path=line_spec_path("test.claims-line")
    )
    assert receipt.build == line.bindings["compute"].build
    assert receipt.capture_digest == measured.backing.capture_digests[0]
    assert receipt.enumerates is None and receipt.declared_fields == {}
    assert receipt.field_path == "$item.value" and receipt.transform_node_ids == ()
    if listed:
        assert state.terminal_egress[0].settle_outcome == "settled"
        assert instance.accepted_coordinate() != before
        return
    assert state.terminal_egress[0].settle_outcome == "proposed"
    # A measured value settles only under a scope that lists measured.
    (gap,) = state.terminal_egress[0].outside_scope
    assert (gap.claim_type, gap.change, gap.basis, gap.term) == (
        f"ClaimType:{score.predicate}",
        "create",
        "measured",
        "basis",
    )
    assert instance.accepted_coordinate() == before


def test_subjects_expected_refuses_a_claims_node_without_within(tmp_path: Path) -> None:
    """``subjects: expected`` holds structurally only where every write is fenced."""

    instance, _root, score = measured_line(tmp_path)
    with pytest.raises(AssertionError) as refused:
        _grant_settle(instance, "test.claims-line", score.predicate, subjects="expected")
    assert "cruxible.procedure_mandate.subjects_unfenced" in str(refused.value)


def test_within_is_resolved_once_for_all_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cruxible_core.procedures import execution
    from tests.test_pilot.support import pilot_world

    instance, root = pilot_world(tmp_path, "kev.json")
    original = execution._resolve_template
    calls = 0

    def counted(value: object, **kwargs: Any) -> Any:
        nonlocal calls
        if value == "$steps.watched.rows":
            calls += 1
        return original(value, **kwargs)

    monkeypatch.setattr(execution, "_resolve_template", counted)
    assert len(candidate_claims(instance, run(instance, root))) == 8
    assert calls == 1


def test_routed_item_held_dedup_unread_unrouted_unreadable_and_capped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """End-to-end Line regression for item_held attention and fail-closed safety invariants."""
    import sqlite3

    from cruxible_client.contracts.gate_outcome import gate_outcome_for_procedure_run
    from cruxible_client.contracts.line_inbox import (
        InboxAcknowledged,
        InboxLinked,
        InboxLinkSubject,
    )
    from cruxible_client.contracts.projection import AcceptedCoordinate
    from cruxible_core.procedures import execution
    from cruxible_core.service.procedures.procedure_runs import service_get_playbill_procedure_run

    instance, root = claims_world(
        tmp_path,
        {"entries": [{"id": "CVE-2026-0001", "status": "open"}]},
    )

    def _holds_spec(
        proc_name: str,
        holds: list[dict[str, str]],
    ) -> Any:
        from tests.support.procedures import procedure_limits

        return procedure_spec(
            proc_name,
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
                {"extract": "entries", "capture": "$steps.doc.capture", "records": "entries"},
                {
                    "project": "reduce",
                    "literal": {"holds": holds},
                },
                {
                    "id": "write",
                    "for_each": "$steps.entries.records",
                    "subject": {
                        "kind": KIND,
                        "key": {"cve_id": "$item.key.cve_id"},
                        "create": "never",
                    },
                    "claims": [{"type": PREDICATE, "value": "$item.fields.status"}],
                },
            ],
            annotations={"cruxible_pipeline_v1": {"item_holds": True}},
        )

    hold_a = {"target": "ATT-YAML", "reason": "attestation expired"}
    hold_b = {"target": "ATT-AUTH", "reason": "attestation drifted"}

    # Install a Line with default item_held inbox routing and a settle mandate.
    spec_v1 = _holds_spec("test.holds.v1", [hold_a])
    install(
        instance,
        spec_v1,
        line_name="test.holds-routed",
        authority="settle",
        findings=("item_held",),
    )
    _grant_settle(instance, "test.holds-routed", PREDICATE, with_condition=False)

    # Run 1: first sighting of hold_a -> inbox_new == 1, needs_attention == True.
    run1 = run(instance, root, minute=0, line="test.holds-routed")
    assert run1.status == "succeeded", run1.terminal
    assert run1.counts is not None
    assert (
        run1.counts.held,
        run1.counts.inbox,
        run1.counts.inbox_new,
        run1.counts.inbox_seen_again,
        run1.counts.inbox_unposted,
        run1.counts.needs_attention,
    ) == (1, 1, 1, 0, 0, True)
    gate1 = gate_outcome_for_procedure_run(run1)
    assert gate1 is not None
    assert (gate1.status, gate1.cause) == ("review_required", "attention_required")
    assert gate1.written_coordinate is not None

    store = LineInboxStore(instance)
    assert store.unread_by_line() == (("Line:test.holds-routed", 1),)
    (item_a,) = _inbox(instance)
    assert item_a.envelope.status == "unread"

    # Run 2 while item_a is STILL unread: the existing unread item stays surfaced by
    # unread_by_line() / cruxible next, while the routine tick itself does not spam wakes.
    (root / "data" / "doc.json").write_text(
        json.dumps({"entries": [{"id": "CVE-2026-0001", "status": "closed"}]})
    )
    run2 = run(instance, root, minute=1, line="test.holds-routed")
    assert run2.status == "succeeded", run2.terminal
    assert run2.counts is not None
    assert (
        run2.counts.held,
        run2.counts.inbox,
        run2.counts.inbox_new,
        run2.counts.inbox_unposted,
        run2.counts.needs_attention,
    ) == (1, 0, 0, 0, False)
    gate2 = gate_outcome_for_procedure_run(run2)
    assert gate2 is not None
    assert (gate2.status, gate2.cause) == ("settled", "settled")
    assert gate2.written_coordinate is not None
    assert store.unread_by_line() == (("Line:test.holds-routed", 1),)

    # Operator links item_a to the Subject (mirroring cruxible inbox link INB-... --subject ...).
    store.record_disposition(
        item_a.envelope.item_id,
        InboxLinked(
            actor_id="operator",
            decided_at=NOW + timedelta(minutes=2),
            target=InboxLinkSubject(subject=f"{KIND}/CVE-2026-0001"),
        ),
        actor=actor(),
        now=NOW + timedelta(minutes=2),
        coordinate=AcceptedCoordinate.from_internal(instance.accepted_coordinate()),
    )
    assert store.unread_by_line() == ()

    # Run 3 after disposition: same ongoing hold alongside a clean settled update ->
    # held == 1, inbox_new == 0, needs_attention == False, gate_outcome.status == "settled".
    (root / "data" / "doc.json").write_text(
        json.dumps({"entries": [{"id": "CVE-2026-0001", "status": "open"}]})
    )
    run3 = run(instance, root, minute=3, line="test.holds-routed")
    assert run3.status == "succeeded", run3.terminal
    assert run3.counts is not None
    assert (
        run3.counts.held,
        run3.counts.inbox,
        run3.counts.inbox_new,
        run3.counts.inbox_unposted,
        run3.counts.needs_attention,
    ) == (1, 0, 0, 0, False)
    gate3 = gate_outcome_for_procedure_run(run3)
    assert gate3 is not None
    assert (gate3.status, gate3.cause) == ("settled", "settled")
    assert gate3.written_coordinate is not None
    assert store.get(item_a.envelope.item_id).envelope.status == "linked"
    assert store.unread_by_line() == ()

    # Run 4 with unchanged data and same ongoing hold -> no_changes (not review_required).
    run4 = run(instance, root, minute=4, line="test.holds-routed")
    assert run4.status == "succeeded", run4.terminal
    assert run4.counts is not None
    assert (run4.counts.held, run4.counts.inbox_new, run4.counts.needs_attention) == (1, 0, False)
    gate4 = gate_outcome_for_procedure_run(run4)
    assert gate4 is not None
    assert (gate4.status, gate4.cause) == ("no_changes", "no_changes")

    # Run 5: unreadable inbox fails closed (inbox is None, needs_attention == True)
    # even when the Line routes item_held and the hold was already seen.
    def _unreadable(self: Any, run_id: str) -> tuple[int, int | None]:
        raise sqlite3.OperationalError("inbox locked")

    with monkeypatch.context() as mp:
        mp.setattr(LineInboxStore, "posted_by_run", _unreadable)
        reread_unreadable = service_get_playbill_procedure_run(instance, run_id=run4.run_id)
        assert reread_unreadable.counts is not None
        assert (
            reread_unreadable.counts.held,
            reread_unreadable.counts.inbox,
            reread_unreadable.counts.inbox_new,
            reread_unreadable.counts.needs_attention,
        ) == (1, None, None, True)
        gate_unreadable = gate_outcome_for_procedure_run(reread_unreadable)
        assert gate_unreadable is not None
        assert (gate_unreadable.status, gate_unreadable.cause) == (
            "review_required",
            "attention_required",
        )

    # Run 6: brand-new hold_b emitted alongside recurring hold_a -> inbox_new == 1, wakes operator.
    from cruxible_client.contracts.claim_types import (
        claim_type_digest,
        claim_type_path,
        parse_claim_type,
    )
    from cruxible_client.contracts.procedure_mandates import (
        MandateClaimScope,
        procedure_mandate_path,
        render_procedure_mandate,
    )
    from tests.support.mandates import procedure_mandate, scope_changes
    from tests.support.operation_world import author_line

    spec_v2 = _holds_spec("test.holds.v2", [hold_a, hold_b])
    author_procedure(instance, spec_v2)
    author_line(
        instance,
        name="test.holds-routed",
        procedure=spec_v2.procedure,
        parameters={},
        max_authority="settle",
        findings={"inbox": ["item_held"]},
    )
    tree = instance.tree_at(instance.accepted_coordinate().git_oid)
    line_v2 = parse_line_spec(
        tree[line_spec_path("test.holds-routed")], path=line_spec_path("test.holds-routed")
    )
    ct = parse_claim_type(tree[claim_type_path(PREDICATE)], path=claim_type_path(PREDICATE))
    mandate_v2 = procedure_mandate(
        "test.holds-routed-settle-v2",
        grants="settle",
        namespace=("claims",),
        line=ArtifactPin(
            role="line",
            target=line_v2.identity,
            artifact_digest=line_spec_digest(line_v2).tagged,
        ),
        scope=(
            MandateClaimScope(
                claim_type=ArtifactPin(
                    role="claim-type",
                    target=ct.identity,
                    artifact_digest=claim_type_digest(ct).tagged,
                ),
                changes=scope_changes("create", "revise"),
            ),
        ),
    )
    accept_tree(
        instance,
        {procedure_mandate_path(mandate_v2.identity.name): render_procedure_mandate(mandate_v2)},
        name="settle-grant-v2",
    )
    run6 = run(instance, root, minute=6, line="test.holds-routed")
    assert run6.status == "succeeded", run6.terminal
    assert run6.counts is not None
    assert (
        run6.counts.held,
        run6.counts.inbox,
        run6.counts.inbox_new,
        run6.counts.needs_attention,
    ) == (2, 1, 1, True)
    gate6 = gate_outcome_for_procedure_run(run6)
    assert gate6 is not None
    assert (gate6.status, gate6.cause) == ("review_required", "attention_required")
    assert store.unread_by_line() == (("Line:test.holds-routed", 1),)

    # Acknowledge hold_b so both hold_a and hold_b are already in the inbox.
    unread_page, _ = store.page(
        line="Line:test.holds-routed", status="unread", limit=10, cursor=None
    )
    (item_b,) = unread_page
    store.record_disposition(
        item_b.envelope.item_id,
        InboxAcknowledged(actor_id="operator", decided_at=NOW + timedelta(minutes=7)),
        actor=actor(),
        now=NOW + timedelta(minutes=7),
        coordinate=AcceptedCoordinate.from_internal(instance.accepted_coordinate()),
    )
    assert store.unread_by_line() == ()

    # Cap-truncated routed hold: even when the hold that fit under the cap was deduped
    # (inbox_new == 0), dropping the second hold sets inbox_unposted == 1 and fails closed.
    with monkeypatch.context() as mp:
        mp.setattr(execution, "INBOX_RUN_ITEM_CAP_MAX", 1)
        run_capped = run(instance, root, minute=8, line="test.holds-routed")
    assert run_capped.status == "succeeded", run_capped.terminal
    assert run_capped.counts is not None
    assert (
        run_capped.counts.held,
        run_capped.counts.inbox,
        run_capped.counts.inbox_new,
        run_capped.counts.inbox_unposted,
        run_capped.counts.needs_attention,
    ) == (2, 0, 0, 1, True)
    gate_capped = gate_outcome_for_procedure_run(run_capped)
    assert gate_capped is not None
    assert (gate_capped.status, gate_capped.cause) == ("review_required", "attention_required")

    # Unrouted holds: a Line explicitly configuring LineFindings(inbox=()) must fail closed
    # (held > 0, inbox == 0, inbox_new == 0, needs_attention == True).
    author_line(
        instance,
        name="test.holds-unrouted",
        procedure=spec_v1.procedure,
        parameters={},
        max_authority="settle",
        findings={"inbox": []},
    )
    _grant_settle(instance, "test.holds-unrouted", PREDICATE, with_condition=False)
    (root / "data" / "doc.json").write_text(
        json.dumps({"entries": [{"id": "CVE-2026-0001", "status": "closed"}]})
    )
    run_unrouted = run(instance, root, minute=9, line="test.holds-unrouted")
    assert run_unrouted.status == "succeeded", run_unrouted.terminal
    assert run_unrouted.counts is not None
    assert (
        run_unrouted.counts.held,
        run_unrouted.counts.inbox,
        run_unrouted.counts.inbox_new,
        run_unrouted.counts.inbox_unposted,
        run_unrouted.counts.needs_attention,
    ) == (1, 0, 0, 0, True)
    gate_unrouted = gate_outcome_for_procedure_run(run_unrouted)
    assert gate_unrouted is not None
    assert (gate_unrouted.status, gate_unrouted.cause) == ("review_required", "attention_required")

    # Direct Procedure run (no Line inbox) with item_held also fails closed.
    from cruxible_core.service.procedures.procedure_runs import (
        ProcedureRunRequest,
        service_run_playbill_procedure,
    )

    run_direct = service_run_playbill_procedure(
        instance,
        name=spec_v1.procedure,
        request=ProcedureRunRequest(input={}, evaluation_time=NOW + timedelta(minutes=10)),
        actor_context=actor(),
        caller_rung=2,
        provider_runtime_operator=Operator(_MixedInvoker()),
        workspace_file_reader=_reader(instance, root),
    )
    assert run_direct.status == "succeeded", run_direct.terminal
    assert run_direct.counts is not None
    assert (
        run_direct.counts.held,
        run_direct.counts.inbox,
        run_direct.counts.inbox_new,
        run_direct.counts.needs_attention,
    ) == (1, 0, 0, True)
    gate_direct = gate_outcome_for_procedure_run(run_direct)
    assert gate_direct is not None
    assert (gate_direct.status, gate_direct.cause) == ("review_required", "attention_required")
