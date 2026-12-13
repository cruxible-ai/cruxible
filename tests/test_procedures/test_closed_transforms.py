"""TransformNode is closed at authoring and retired from execution; frozen v4 parses stay intact."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from cruxible_client.contracts.procedures.artifacts import (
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
from cruxible_client.contracts.procedures.models import ProjectNode, TransformNode
from cruxible_client.contracts.procedures.nodes import TransformDeriveSpec, TransformFilterSpec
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
    _prepare,
    _StateReader,
)


def _transform(node_id: str, kind: str, spec: dict[str, Any], **extra: Any) -> TransformNode:
    return TransformNode(
        node_id=node_id,
        transform_kind=kind,
        spec={"tag": f"cruxible-transform-{kind}-spec-v1", **spec},
        as_=node_id,
        **extra,
    )


def _feed() -> ProjectNode:
    return ProjectNode(
        node_id="feed", literal={"rows": {"records": [], "complete": True}}, as_="feed"
    )


def _returned(alias: str) -> ProjectNode:
    return ProjectNode(node_id="result", fields={"value": f"$steps.{alias}"}, as_="result")


@pytest.mark.parametrize(
    ("kind", "spec"),
    [
        (
            "filter",
            {
                "input": "$steps.feed.rows",
                "where": {"op": "present", "of": {"$ref": "item", "path": ["fields", "status"]}},
            },
        ),
        ("dedupe", {"input": "$steps.feed.rows", "keys": ["status"]}),
        (
            "shape",
            {"input": "$steps.feed.rows", "fields": {"status": {"from": "$item.fields.status"}}},
        ),
        ("union", {"inputs": ["$steps.feed.rows", "$steps.feed.rows"]}),
        (
            "join",
            {
                "left": "$steps.feed.rows",
                "right": "$steps.feed.rows",
                "left_field": "status",
                "right_field": "status",
                "right_fields": {"other": "status"},
            },
        ),
        ("aggregate", {"input": "$steps.feed.rows", "op": "count"}),
        (
            "derive",
            {
                "input": {"rows": "$steps.feed.rows"},
                "cases": [
                    {
                        "when": {"op": "eq", "left": {"literal": 1}, "right": {"literal": 1}},
                        "value": "fixed",
                    }
                ],
                "else": "open",
            },
        ),
    ],
)
def test_historical_transform_v4_parses_and_digests_but_cannot_execute(
    tmp_path: Path, kind: str, spec: dict[str, Any]
) -> None:
    """Provenance integrity stays intact while execution and runnability refuse TransformNode."""

    empty = _owned_contract("empty", {})
    out = _owned_contract("result", {})
    entry, out_pin = _owned_pin("contract-in", empty), _owned_pin("contract-out", out)
    definition = procedure_definition(
        name=f"historical-{kind}",
        contract_in=named(entry),
        contract_out=named(out_pin),
        nodes=(_feed(), _transform("step", kind, spec), _returned("step")),
        returns="result",
        hard_caps=_hard_caps(),
    )
    from cruxible_client.contracts.artifacts import ArtifactIdentity
    from cruxible_client.contracts.procedures.artifacts import ProcedureArtifact

    accepted = _owned_accepted(definition, contracts=(empty, out), pins=(entry, out_pin))
    stored = ProcedureArtifact(
        identity=ArtifactIdentity(kind="Procedure", name=definition.name),
        definition=definition,
        definition_digest=compute_procedure_definition_digest(definition).tagged,
        activation_policy="snapshot",
    )

    # Frozen v4 parser, renderer, graph analyzer, and digest verifiers stay intact.
    raw = render_procedure(stored)
    reparsed = parse_procedure(raw, path=procedure_path(definition.name))
    assert reparsed.definition_digest == compute_procedure_definition_digest(definition).tagged
    assert procedure_artifact_digest(reparsed).tagged == procedure_artifact_digest(stored).tagged
    analyze_procedure(reparsed.definition)

    # Runnability marks TransformNode unsupported.
    runnable, support = procedure_runnability(reparsed.definition)
    assert runnable == "unsupported"
    assert ProcedureNodeSupport(node_id="step", kind="transform", runs_on="nowhere") in support

    # Direct executor call fails closed rather than executing a retired TransformNode.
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


def test_a_derive_without_else_is_refused() -> None:
    with pytest.raises(ValidationError, match="derive_else_required"):
        TransformDeriveSpec.model_validate(
            {
                "input": {"open": "$steps.count"},
                "cases": [
                    {
                        "when": {
                            "op": "eq",
                            "left": {"$ref": "item", "path": ["fields", "open"]},
                            "right": {"literal": 0},
                        },
                        "value": "fixed",
                    }
                ],
            }
        )


@pytest.mark.parametrize(
    "where",
    [
        "matches($item.fields.status, 'o.*')",
        'eq(concat($item.fields.status, "x"), "openx")',
        {"op": "regex", "field": "status"},
    ],
    ids=["unknown-call", "string-building", "unknown-op"],
)
def test_a_predicate_outside_the_closed_grammar_is_refused(where: object) -> None:
    with pytest.raises(ValidationError):
        TransformFilterSpec.model_validate({"input": "$steps.feed.rows", "where": where})


def test_a_predicate_outside_the_closed_grammar_is_refused_by_the_graph() -> None:
    payload = _transform(
        "kept",
        "filter",
        {
            "input": "$steps.feed.rows",
            "where": {"op": "present", "of": {"$ref": "item", "path": ["fields", "status"]}},
        },
    ).model_dump(mode="json", by_alias=True)
    payload["spec"]["where"] = "loop($item.fields.status)"
    with pytest.raises(ValidationError, match="predicate_outside_closed_grammar"):
        TransformNode.model_validate(payload)
