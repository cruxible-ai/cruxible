"""All retired non-pipeline graph IR node kinds refuse execution while frozen v4 digests verify."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from cruxible_client.contracts.artifacts import ArtifactIdentity
from cruxible_client.contracts.procedures.artifacts import (
    DIRECT_NODE_KINDS,
    LINE_NODE_KINDS,
    ProcedureArtifact,
    ProcedureNodeSupport,
    parse_procedure,
    procedure_artifact_digest,
    procedure_path,
    procedure_runnability,
    render_procedure,
)
from cruxible_client.contracts.procedures.graph import (
    analyze_procedure,
    compute_procedure_definition_digest,
)
from cruxible_client.contracts.procedures.models import (
    CaptureEgressNode,
    GuardNode,
    HaltNode,
    InvokeNode,
    ProjectNode,
    RepeatBodyNode,
    RepeatNode,
    SelectNode,
    TransformNode,
)
from cruxible_client.contracts.refs import step_ref
from cruxible_client.contracts.shapes import Comparison, LiteralOperand, Presence
from cruxible_core.procedures.execution import ProcedureExecutor
from tests.support.procedures import named, procedure_definition
from tests.test_procedures.test_procedure_execution import (
    _Authority,
    _Contracts,
    _fixture,
    _hard_caps,
    _owned_accepted,
    _owned_contract,
    _owned_pin,
    _pin,
    _prepare,
    _StateReader,
)


def _closed_node_cases(
    *,
    capture_contract_pin: Any | None = None,
    child_pin: Any | None = None,
) -> list[tuple[str, str, tuple[Any, ...], str | None, tuple[Any, ...]]]:
    capture_contract_pin = capture_contract_pin or _pin(
        "capture-contract", "CaptureContract", "test.emitted"
    )
    child_pin = child_pin or _pin("procedure", "Procedure", "test.child")
    return [
        (
            "guard",
            "gate",
            (
                ProjectNode(node_id="seed", literal={"n": 1}, as_="seed", next="gate"),
                GuardNode(
                    node_id="gate",
                    predicate=Comparison(
                        op="gt", left=step_ref("seed", "n"), right=LiteralOperand(literal=0)
                    ),
                    on_true="out",
                    on_false="$abort",
                    refusal_code="no_items",
                    message="stop",
                ),
                ProjectNode(node_id="out", literal={"ok": True}, as_="out"),
            ),
            "out",
            (),
        ),
        (
            "halt",
            "stop",
            (HaltNode(node_id="stop", reason="done"),),
            None,
            (),
        ),
        (
            "select",
            "joined",
            (
                ProjectNode(node_id="left", literal={"v": 1}, as_="left", next="gate"),
                GuardNode(
                    node_id="gate",
                    predicate=Comparison(
                        op="gt", left=step_ref("left", "v"), right=LiteralOperand(literal=0)
                    ),
                    on_true="arm_a",
                    on_false="arm_b",
                ),
                ProjectNode(node_id="arm_a", literal={"v": 1}, as_="arm_a", next="joined"),
                ProjectNode(node_id="arm_b", literal={"v": 2}, as_="arm_b", next="joined"),
                SelectNode(node_id="joined", sources=("arm_a", "arm_b"), as_="joined"),
            ),
            "joined",
            (),
        ),
        (
            "repeat",
            "loop",
            (
                RepeatNode(
                    node_id="loop",
                    max_attempts=2,
                    body=(
                        RepeatBodyNode(
                            node_id="body_t",
                            operation="transform",
                            transform_kind="filter",
                            spec={
                                "tag": "cruxible-transform-filter-spec-v1",
                                "input": [],
                                "where": {
                                    "op": "eq",
                                    "left": {"literal": 1},
                                    "right": {"literal": 1},
                                },
                            },
                            as_="kept",
                        ),
                    ),
                    until=Presence(op="present", of=step_ref("kept")),
                    as_="loop",
                ),
            ),
            "loop",
            (),
        ),
        (
            "invoke",
            "sub",
            (
                InvokeNode(
                    node_id="sub",
                    procedure=named(child_pin),
                    input={},
                    as_="sub",
                ),
            ),
            "sub",
            (child_pin,),
        ),
        (
            "emit_capture",
            "emit",
            (
                ProjectNode(node_id="seed", literal={"ok": True}, as_="seed", next="emit"),
                CaptureEgressNode(
                    node_id="emit",
                    capture_contract=named(capture_contract_pin),
                    input="$steps.seed",
                    result="$steps.seed",
                ),
            ),
            None,
            (capture_contract_pin,),
        ),
        (
            "transform",
            "narrow",
            (
                ProjectNode(node_id="seed", literal={"rows": []}, as_="seed", next="narrow"),
                TransformNode(
                    node_id="narrow",
                    transform_kind="filter",
                    spec={
                        "tag": "cruxible-transform-filter-spec-v1",
                        "input": "$steps.seed.rows",
                        "where": {"op": "eq", "left": {"literal": 1}, "right": {"literal": 1}},
                    },
                    as_="narrow",
                ),
            ),
            "narrow",
            (),
        ),
    ]


def test_runnable_node_sets_match_four_primitive_core_and_inbox() -> None:
    assert DIRECT_NODE_KINDS == frozenset({"read", "extract", "project", "call"})
    assert LINE_NODE_KINDS == frozenset({"claims", "post_inbox"})


@pytest.mark.parametrize(
    ("kind", "node_id", "nodes", "returns", "extra_pins"),
    _closed_node_cases(),
    ids=lambda item: item if isinstance(item, str) else None,
)
def test_retired_node_preserves_frozen_v4_digest_but_fails_closed(
    tmp_path: Path,
    kind: str,
    node_id: str,
    nodes: tuple[Any, ...],
    returns: str | None,
    extra_pins: tuple[Any, ...],
) -> None:
    empty = _owned_contract("empty", {})
    out = _owned_contract("out", {})
    in_pin, out_pin = _owned_pin("contract-in", empty), _owned_pin("contract-out", out)
    definition = procedure_definition(
        name=f"retired-{kind.replace('_', '-')}",
        contract_in=named(in_pin),
        contract_out=named(out_pin),
        nodes=nodes,
        returns=returns,
        hard_caps=_hard_caps(),
    )
    stored = ProcedureArtifact(
        identity=ArtifactIdentity(kind="Procedure", name=definition.name),
        definition=definition,
        definition_digest=compute_procedure_definition_digest(definition).tagged,
        activation_policy="snapshot",
    )

    # Provenance integrity: frozen v4 parser, renderer, graph analyzer, and digest verify cleanly.
    raw = render_procedure(stored)
    reparsed = parse_procedure(raw, path=procedure_path(definition.name))
    assert reparsed.definition_digest == compute_procedure_definition_digest(definition).tagged
    assert procedure_artifact_digest(reparsed).tagged == procedure_artifact_digest(stored).tagged
    analyze_procedure(reparsed.definition)

    # Runnability reports unsupported / runs_on="nowhere".
    runnable, support = procedure_runnability(reparsed.definition)
    assert runnable == "unsupported"
    assert ProcedureNodeSupport(node_id=node_id, kind=kind, runs_on="nowhere") in support

    # Direct executor call fails closed rather than executing any retired node kind.
    accepted = _owned_accepted(
        definition, contracts=(empty, out), pins=(in_pin, out_pin, *extra_pins)
    )
    fixture = _fixture(tmp_path)
    result = ProcedureExecutor(
        journal=fixture.journal,
        bodies=fixture.bodies,
        run_index=fixture.run_index,
        fencing_token="writer",
        activation_authority=_Authority(accepted.artifact_digest),
        contract_validator=_Contracts(),
    ).execute(_prepare(accepted, fixture, _StateReader(), invocation_input={}), accepted)
    assert result.status == "failed", result
    assert result.output is None and result.refusal is None


def test_historical_retired_procedures_and_csv_contracts_recover_end_to_end(
    tmp_path: Path,
) -> None:
    """Cover W2B R1 #1 and #2: frozen retired Procedures and CSV CaptureContracts recover intact."""

    from cruxible_client.contracts.artifacts import ArtifactLifecycle, ArtifactPin
    from cruxible_client.contracts.capture_contract_inputs import (
        CaptureContractInputRecord,
        lower_capture_contract_input,
    )
    from cruxible_client.contracts.captures import (
        CanonicalDuration,
        CaptureContract,
        CaptureContractV1,
        CaptureCsvDecoding,
        CaptureDecoding,
        CaptureDecodingLimits,
        CaptureFormatError,
        CaptureRetentionErasurePolicy,
        CaptureSelectionBudget,
        capture_contract_digest,
        capture_contract_path,
        capture_shape_components,
        name_capture_contract,
        parse_capture_contract,
        render_capture_contract,
    )
    from cruxible_client.contracts.procedures.artifacts import (
        historical_procedure_runnability,
    )
    from cruxible_client.contracts.procedures.authored import ProcedureSpecError, ReturnFields
    from cruxible_client.contracts.procedures.extract import CaptureLayout, ExtractField
    from cruxible_client.contracts.shapes import (
        Contract,
        ContractField,
        ContractRef,
        contract_digest,
        contract_identity,
        contract_path,
        render_contract,
    )
    from cruxible_core.authoring.procedure_spec import resolve_procedure_spec
    from cruxible_core.ledger.checkpoints import checkpoint_path
    from cruxible_core.procedures.claims_typing import absence_enumeration
    from cruxible_core.proposals.proposals import evaluate_proposal_tree
    from cruxible_core.proposals.settlement import ChangeActorBinding
    from cruxible_core.runtime.instance import PlaybillInstance
    from tests.core_support._support import initialize_local

    instance, _owner = initialize_local(tmp_path)

    # 1. Seed row + empty + out Contracts, a live child Procedure, and historical CSV
    #    CaptureContracts (both frozen v2 and named v4) in one accepted generation.
    row_contract = Contract(
        name="hist.csv.row",
        version=1,
        fields={"title": ContractField(type="string")},
    )
    empty_contract = Contract(name="hist.empty", version=1, fields={})
    out_contract = Contract(name="hist.out", version=1, fields={})

    csv_decoding = CaptureDecoding(
        format="csv",
        csv=CaptureCsvDecoding(header=True),
        limits=CaptureDecodingLimits(decoded_bytes=65536, depth=8, records=100),
    )
    csv_layout = CaptureLayout.model_validate(
        {
            "records": {
                "rows": {
                    "at": "/*",
                    "row": ContractRef(
                        name="hist.csv.row",
                        version=1,
                        digest=contract_digest(row_contract).tagged,
                    ).model_dump(mode="json"),
                    "fields": {"title": ExtractField(at="/title").model_dump(mode="json")},
                }
            }
        }
    )
    hist_csv_v2 = CaptureContract(
        identity=ArtifactIdentity(kind="CaptureContract", name="hist.csv.v2"),
        shape="foreign_span",
        replay="exact",
        components=capture_shape_components("foreign_span", "exact"),
        selection_budget=CaptureSelectionBudget(max_bytes=65536, max_rows=1, max_items=1),
        retention_erasure_policy=CaptureRetentionErasurePolicy(
            body_retention="required_for_duration",
            minimum_retention=CanonicalDuration(microseconds=86_400_000_000),
            erasure="prohibited",
            selector_privacy="direct_allowed",
        ),
        epistemic_grade="derived",
        decoding=csv_decoding,
        layout=csv_layout,
        lifecycle=ArtifactLifecycle(state="live"),
    )
    hist_csv_v4 = name_capture_contract(
        hist_csv_v2.model_copy(
            update={"identity": ArtifactIdentity(kind="CaptureContract", name="hist.csv.v4")}
        )
    )
    # Frozen v2 and v4 CSV contracts parse & round-trip cleanly with exact digests.
    for cc in (hist_csv_v2, hist_csv_v4):
        raw_cc = render_capture_contract(cc)
        reparsed_cc = parse_capture_contract(raw_cc, path=capture_contract_path(cc.identity.name))
        assert not isinstance(reparsed_cc, CaptureContractV1)
        assert reparsed_cc == cc
        assert capture_contract_digest(reparsed_cc) == capture_contract_digest(cc)

    # New CSV derived/layout authoring refuses, while retiring an existing historical CSV succeeds.
    with pytest.raises(CaptureFormatError, match="derived grade requires json"):
        lower_capture_contract_input(
            CaptureContractInputRecord(
                name="new.csv.derived",
                shape="procedure_output",
                grade="derived",
                decoding=csv_decoding,
            ),
            named=True,
        )
    with pytest.raises(CaptureFormatError, match="extract layouts require json"):
        lower_capture_contract_input(
            CaptureContractInputRecord(
                name="new.csv.layout",
                shape="http_response",
                decoding=csv_decoding,
                layout=csv_layout,
            ),
            named=True,
        )
    retired_csv = lower_capture_contract_input(
        CaptureContractInputRecord(name="hist.csv.v4", lifecycle="retired"),
        predecessor=hist_csv_v4,
        named=True,
    )
    assert retired_csv.lifecycle.state == "retired"

    # Seed base contracts + v4 CSV contract + child Procedure + emitted CaptureContract.
    emitted_cc = name_capture_contract(
        CaptureContract(
            identity=ArtifactIdentity(kind="CaptureContract", name="test.emitted"),
            shape="procedure_output",
            replay="exact",
            components=capture_shape_components("procedure_output", "exact"),
            selection_budget=CaptureSelectionBudget(max_bytes=65536, max_rows=1, max_items=1),
            retention_erasure_policy=CaptureRetentionErasurePolicy(
                body_retention="required_for_duration",
                minimum_retention=CanonicalDuration(microseconds=86_400_000_000),
                erasure="prohibited",
                selector_privacy="direct_allowed",
            ),
            epistemic_grade="observed",
            lifecycle=ArtifactLifecycle(state="live"),
        )
    )
    in_pin = ArtifactPin(
        role="contract-in",
        target=contract_identity("hist.empty", 1),
        artifact_digest=contract_digest(empty_contract).tagged,
    )
    out_pin = ArtifactPin(
        role="contract-out",
        target=contract_identity("hist.out", 1),
        artifact_digest=contract_digest(out_contract).tagged,
    )
    child_def = procedure_definition(
        name="test.child",
        contract_in=named(in_pin),
        contract_out=named(out_pin),
        nodes=(ProjectNode(node_id="out", literal={"ok": True}, as_="out"),),
        returns="out",
        hard_caps=_hard_caps(),
    )
    child_proc = ProcedureArtifact(
        identity=ArtifactIdentity(kind="Procedure", name="test.child"),
        definition=child_def,
        definition_digest=compute_procedure_definition_digest(child_def).tagged,
        activation_policy="snapshot",
    )

    def _settle(updates: dict[str, bytes], *, ts: str) -> Any:
        base = instance.accepted_coordinate()
        tree = dict(instance.tree_at(base.git_oid))
        tree.update(updates)
        ev = evaluate_proposal_tree(
            base_tree=instance.tree_at(base.git_oid),
            current_tree=instance.tree_at(base.git_oid),
            proposed_tree=tree,
            current=base,
            bodies=instance.body_store(),
            timestamp=ts,
            rebased=False,
            actor_id="owner",
        )
        assert ev.candidate is not None and not ev.diagnostics, ev.diagnostics
        res = instance.settle_and_activate(
            base=base,
            candidate_tree=ev.tree,
            candidate=ev.candidate,
            approvals=(),
            actor_binding=ChangeActorBinding(actor_id="owner"),
            proposal_actor_id="owner",
        )
        assert res.status == "accepted", res
        return ev.candidate

    _settle(
        {
            contract_path("hist.csv.row", 1): render_contract(row_contract),
            contract_path("hist.empty", 1): render_contract(empty_contract),
            contract_path("hist.out", 1): render_contract(out_contract),
            capture_contract_path("hist.csv.v4"): render_capture_contract(hist_csv_v4),
            capture_contract_path("test.emitted"): render_capture_contract(emitted_cc),
            procedure_path("test.child"): render_procedure(child_proc),
        },
        ts="2026-12-03T12:00:00.000000Z",
    )

    # Authoring a new extract over a historical CSV CaptureContract refuses at authoring time.
    from cruxible_client.authoring.procedures import Sequence

    base_after_seed = instance.accepted_coordinate()
    csv_seq = Sequence(
        "new-csv-extract",
        output={"ok": "bool"},
        slots={"src": {"capability": "workspace.file@1"}},
    )
    fetched = csv_seq.call(
        "fetch",
        slot="src",
        input={"logical_source": "test.csv", "relative_path": "data.csv"},
        captures={"capture": "hist.csv.v4"},
    )
    csv_seq.extract("rows", capture=fetched["capture"], records="rows")
    csv_seq.returns(ReturnFields(fields={"ok": True}))
    with pytest.raises(ProcedureSpecError) as csv_err:
        resolve_procedure_spec(
            instance,
            base_after_seed,
            instance.tree_at(base_after_seed.git_oid),
            csv_seq.spec(),
            (),
        )
    assert csv_err.value.code == "cruxible.authoring.extract_format_unsupported"

    # 2. Accept all 7 retired node forms via governed proposals, verifying frozen law-evidence
    #    runnability matches pre-0.8.0 classification while live procedure_runnability reports
    #    unsupported.
    expected_hist_runnable = {
        "guard": "direct",
        "halt": "direct",
        "select": "direct",
        "repeat": "direct",
        "invoke": "direct",
        "emit_capture": "line",
        "transform": "direct",
    }
    cc_pin = ArtifactPin(
        role="capture-contract",
        target=emitted_cc.identity,
        artifact_digest=capture_contract_digest(emitted_cc).tagged,
    )
    child_pin = ArtifactPin(
        role="procedure",
        target=child_proc.identity,
        artifact_digest=procedure_artifact_digest(child_proc).tagged,
    )
    retired_updates: dict[str, bytes] = {}
    for kind, _node_id, nodes, returns, _extra_pins in _closed_node_cases(
        capture_contract_pin=cc_pin, child_pin=child_pin
    ):
        name = f"hist-retired-{kind.replace('_', '-')}"
        definition = procedure_definition(
            name=name,
            contract_in=named(in_pin),
            contract_out=named(out_pin),
            nodes=nodes,
            returns=returns,
            hard_caps=_hard_caps(),
        )
        assert procedure_runnability(definition)[0] == "unsupported"
        assert historical_procedure_runnability(definition)[0] == expected_hist_runnable[kind]
        proc = ProcedureArtifact(
            identity=ArtifactIdentity(kind="Procedure", name=name),
            definition=definition,
            definition_digest=compute_procedure_definition_digest(definition).tagged,
            activation_policy="snapshot",
        )
        retired_updates[procedure_path(name)] = render_procedure(proc)

    cand = _settle(retired_updates, ts="2026-12-03T12:01:00.000000Z")
    law_by_path = {item.path: item for item in cand.law_evidence}
    for kind, expected_run in expected_hist_runnable.items():
        path = procedure_path(f"hist-retired-{kind.replace('_', '-')}")
        assert law_by_path[path].result["runnable"] == expected_run

    # 3. Verify historical filter/dedupe enumeration validation in claims_typing still resolves.
    from cruxible_client.contracts.procedures.layout_extract import LayoutExtractNode
    from cruxible_client.contracts.procedures.models import ClaimsNode

    ext = LayoutExtractNode.model_validate(
        {
            "node_id": "ext",
            "capture": "$steps.fetch.capture",
            "records": "rows",
            "row": ContractRef(name="hist.csv.row", version=1).model_dump(mode="json"),
            "as": "ext",
        }
    )
    filt = TransformNode(
        node_id="kept",
        transform_kind="filter",
        spec={
            "tag": "cruxible-transform-filter-spec-v1",
            "input": "$steps.ext.records",
            "where": {"op": "eq", "left": {"literal": 1}, "right": {"literal": 1}},
        },
        as_="kept",
    )
    claims_node = ClaimsNode.model_validate(
        {
            "node_id": "emit_claims",
            "for_each": "$steps.kept",
            "subject": {"kind": "demo", "key": {"demo.id": "$item.id"}},
            "claims": [
                {
                    "claim_type": {"target": {"kind": "ClaimType", "name": "demo.title"}},
                    "value": "$item.title",
                    "role": "observation",
                }
            ],
        }
    )
    assert absence_enumeration(claims_node, {"ext": ext, "kept": filt}) is ext

    # 4. Delete projection checkpoint and force full cold genesis-to-HEAD recovery replay.
    expected_coord = instance.accepted_coordinate()
    checkpoint_path(instance._checkpoint_directory(instance.root)).unlink(missing_ok=True)
    reopened = PlaybillInstance.open(instance.root, trust_root=instance.trust_root)
    assert reopened.accepted_coordinate() == expected_coord
    # Live SQLite projection still marks retired Procedures as unsupported for live execution.
    with reopened.bind_accepted_projection(expected_coord) as proj:
        for kind in expected_hist_runnable:
            row = proj.typed.connection.execute(
                "SELECT runnable FROM procedures WHERE identity=?",
                (f"Procedure:hist-retired-{kind.replace('_', '-')}",),
            ).fetchone()
            assert row is not None and tuple(row) == ("unsupported",)
