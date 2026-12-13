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


def _closed_node_cases() -> list[tuple[str, str, tuple[Any, ...], str | None, tuple[Any, ...]]]:
    capture_contract_pin = _pin("capture-contract", "CaptureContract", "test.emitted")
    child_pin = _pin("procedure", "Procedure", "test.child")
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
