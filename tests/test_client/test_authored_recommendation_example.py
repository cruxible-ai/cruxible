"""The example retains authored input and only stages explicitly revised fields."""

import json
import runpy
from dataclasses import replace
from pathlib import Path

import pytest

from cruxible_client import Cruxible
from cruxible_client.advanced import SubjectRef
from cruxible_client.authoring.sdk import ClaimView
from cruxible_client.authoring.sdk_types import ClaimTypeRef
from tests.test_client.test_playbill_sdk import _Client, _workspace

EXAMPLE = runpy.run_path(
    str(
        Path(__file__).resolve().parents[2]
        / "packages/cruxible-client/examples/authored_recommendation.py"
    )
)
Recommendation = EXAMPLE["Recommendation"]
stage = EXAMPLE["stage"]
render = EXAMPLE["render"]


def test_author_once_and_revise_only_changed_field(tmp_path):
    _workspace(tmp_path)
    client = _Client()
    pb = Cruxible._from_client(client, instance_id="inst_test", workspace=tmp_path)
    subject = SubjectRef("program.recommendation/projection-refresh", pb.coordinate)
    fields = {
        name: ClaimTypeRef("program.recommendation." + name, pb.coordinate)
        for name in ("rule", "rationale")
    }
    record = Recommendation("Refresh with a receipt.", "Routine refresh should be cheap.")
    tx = pb.tx(because=record.rationale)
    staged = stage(tx, subject, fields, record)
    assert len(staged) == 2
    for change in staged:
        authored = json.loads(change.evidence.self)
        assert authored == {
            "kind": "authored-recommendation",
            "subject": subject.address,
            "rule": record.rule,
            "rationale": record.rationale,
        }
    updated = replace(record, rule="Refresh with a receipt; review when required.")
    tx2 = pb.tx(because=updated.rationale)
    revised = stage(tx2, subject, fields, updated, previous=record)
    assert len(revised) == 1
    assert revised[0].value == updated.rule
    assert revised[0].expect == record.rule
    with pytest.raises(ValueError, match="unchanged"):
        stage(pb.tx(because=record.rationale), subject, fields, record, previous=record)


def rows():
    return [
        ClaimView(
            claim_id="CLM-" + digit * 32,
            revision=1,
            subject="subjects/program.recommendation/projection-refresh.json",
            predicate="program.recommendation." + name,
            qualifier=None,
            role="normative",
            object_kind="literal",
            value=value,
            lifecycle_state="live",
            verdict="supported",
            captures=(),
        )
        for digit, name, value in (
            ("a", "rule", "Refresh with a receipt."),
            ("b", "rationale", "Routine refresh should be cheap."),
        )
    ]


def test_render_follows_read_values_and_refuses_incomplete_or_competing_state():
    original = rows()
    fields = {name: "program.recommendation." + name for name in ("rule", "rationale")}

    def body(selected):
        return render(original[0].subject, fields, selected)

    assert "Refresh with a receipt." in body(original)
    assert "Updated rule." in body([replace(original[0], value="Updated rule."), original[1]])
    for invalid in (
        original[:1],
        [*original, original[0]],
        [replace(original[0], verdict="unresolved"), original[1]],
        [replace(original[0], lifecycle_state="retired"), original[1]],
    ):
        with pytest.raises(ValueError):
            body(invalid)
