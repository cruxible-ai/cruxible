"""The typed write contracts: discriminated unions, patterns, and the batch lowering."""

from __future__ import annotations

import pytest
from pydantic import TypeAdapter, ValidationError

from cruxible_client.contracts.errors import WriteRefusalError
from cruxible_client.contracts.write import (
    AddChange,
    CaptureEvidence,
    Change,
    Evidence,
    FileEvidence,
    RetireChange,
    RetireRequest,
    SelfEvidence,
    SetChange,
    SetRequest,
    SlotRef,
    WriteOutcome,
    WriteRequest,
    as_write_request,
)

_CLAIM = "CLM-" + "a" * 32


def test_changes_discriminate_on_op_and_evidence_on_kind() -> None:
    changes = TypeAdapter(tuple[Change, ...]).validate_python(
        [
            {"op": "set", "subject": "dev.item/a", "field": "status", "value": "done"},
            {"op": "add", "subject": "dev.item/a", "field": "governs", "value": "dev.item/b"},
            {"op": "retire", "target": _CLAIM},
            {"op": "retire", "target": {"subject": "dev.item/a", "field": "status"}},
        ]
    )
    assert [type(item) for item in changes] == [SetChange, AddChange, RetireChange, RetireChange]
    assert isinstance(changes[3], RetireChange) and isinstance(changes[3].target, SlotRef)
    evidence = TypeAdapter(tuple[Evidence, ...]).validate_python(
        [
            {"kind": "self", "self": "I saw it."},
            {"kind": "capture", "capture": "sha256:" + "b" * 64},
            {"kind": "file", "file": "docs/plan.md#Status: done"},
        ]
    )
    assert [type(item) for item in evidence] == [SelfEvidence, CaptureEvidence, FileEvidence]
    file_evidence = evidence[2]
    assert isinstance(file_evidence, FileEvidence)
    assert (file_evidence.path, file_evidence.anchor) == ("docs/plan.md", "Status: done")


@pytest.mark.parametrize(
    "change",
    [
        {"op": "set", "subject": "no-slash", "field": "status", "value": "x"},
        {"op": "set", "subject": "dev.item/a", "field": "", "value": "x"},
        {"op": "set", "subject": "dev.item/a", "field": "f", "value": {"nested": 1}},
        {"op": "retire", "target": "CLM-short"},
        {"op": "move", "subject": "dev.item/a"},
        {"op": "set", "subject": "dev.item/a", "field": "f", "value": 1, "extra": True},
    ],
)
def test_malformed_changes_refuse_at_the_schema(change: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        WriteRequest.model_validate({"because": "why", "changes": [change]})


def test_scalar_values_keep_their_types() -> None:
    assert SetChange(subject="a/b", field="f", value=True).value is True
    assert type(SetChange(subject="a/b", field="f", value=1).value) is int
    # Claim values hold integers only (canonical JSON has no fractions; Q7 refuses
    # decimals in v1), so a fractional number refuses at the schema.
    with pytest.raises(ValidationError):
        SetChange(subject="a/b", field="f", value=1.5)


def test_set_and_retire_are_batches_of_one() -> None:
    lowered = as_write_request(
        SetRequest(because="why", subject="dev.item/a", field="status", value="done", at="0" * 12)
    )
    assert lowered.changes == (SetChange(subject="dev.item/a", field="status", value="done"),)
    assert lowered.at == "0" * 12 and lowered.because == "why"
    retired = as_write_request(
        RetireRequest(because="gone", target=_CLAIM, reason="was-wrong", dry_run=True)
    )
    assert retired.changes == (RetireChange(target=_CLAIM, reason="was-wrong"),)
    assert retired.dry_run is True


def test_outcome_omits_empty_fields_and_says_when_it_refused() -> None:
    outcome = WriteOutcome.model_validate(
        {
            "status": "would_refuse",
            "coordinate": {"git_oid": "a" * 12, "generation": 3},
            "refusal": {"code": "cruxible.write.unknown_field", "message": "no field"},
        }
    )
    assert outcome.refused
    dumped = outcome.model_dump(mode="json")
    assert set(dumped) == {"tag", "status", "changes", "coordinate", "refusal"}


def test_write_refusal_error_carries_its_repair() -> None:
    error = WriteRefusalError(
        "cruxible.write.value_not_member",
        "'dne' is not a member",
        change=0,
        candidates=("done",),
        repair_line="Use one of: blocked, done, ready",
    )
    assert error.error_code == "cruxible.write.value_not_member"
    assert "nearest: done" in str(error) and "Use one of" in str(error)
    assert error.context == {
        "change": 0,
        "candidates": ["done"],
        "repair_line": "Use one of: blocked, done, ready",
    }


def test_one_slot_ref_names_a_subject_field_everywhere() -> None:
    """R11: one SlotRef, the write contract's, everywhere; no Procedure slot reference ships."""

    import cruxible_client
    from cruxible_client import advanced
    from cruxible_client.authoring import sdk, sdk_types

    assert advanced.SlotRef is SlotRef
    assert sdk.SlotRef is SlotRef
    assert not hasattr(sdk_types, "SlotRef")
    assert not hasattr(sdk, "WriteSlotRef")
    assert not hasattr(cruxible_client, "ProcedureSlotRef")
    assert not hasattr(sdk_types, "ProcedureSlotRef")


def test_expect_is_one_value_or_every_value_and_travels_through_the_batch() -> None:
    one = SetChange(subject="dev.item/a", field="n", value=2, expect=1)
    assert one.expect == 1 and not isinstance(one.expect, bool)
    flag = SetChange(subject="dev.item/a", field="f", value=False, expect=True)
    assert flag.expect is True
    many = TypeAdapter(Change).validate_python(
        {"op": "retire", "target": _CLAIM, "expect": ["dev.item/b", "dev.item/c"]}
    )
    assert isinstance(many, RetireChange) and many.expect == ("dev.item/b", "dev.item/c")
    none = SetChange(subject="dev.item/a", field="f", value="x", expect=[])
    assert none.expect == ()
    assert SetChange(subject="dev.item/a", field="f", value="x").expect is None
    add = AddChange(subject="dev.item/a", field="g", value="dev.item/b", expect_absent=True)
    assert add.expect_absent
    with pytest.raises(ValidationError):
        SetChange(subject="dev.item/a", field="f", value="x", expect={"nested": 1})  # type: ignore[arg-type]
    lowered = as_write_request(
        SetRequest(subject="dev.item/a", field="f", value="x", because="y", expect="w")
    )
    assert lowered.changes[0].expect == "w"  # type: ignore[union-attr]
    retired = as_write_request(RetireRequest(target=_CLAIM, because="y", expect=["w"]))
    assert retired.changes[0].expect == ("w",)  # type: ignore[union-attr]


def test_a_write_may_name_its_subject_once() -> None:
    request = WriteRequest.model_validate(
        {
            "because": "x",
            "subject": "dev.item/a",
            "changes": [
                {"op": "set", "field": "status", "value": "done"},
                {"op": "retire", "target": {"field": "status"}},
            ],
        }
    )
    assert request.subject == "dev.item/a"
    assert request.changes[0].subject is None  # type: ignore[union-attr]
    target = request.changes[1].target  # type: ignore[union-attr]
    assert isinstance(target, SlotRef) and target.subject is None
    with pytest.raises(ValidationError):
        WriteRequest.model_validate(
            {"because": "x", "subject": "no-slash", "changes": [{"op": "retire", "target": _CLAIM}]}
        )


def test_capture_evidence_takes_a_handle_and_contract_evidence_a_name() -> None:
    from cruxible_client.contracts.write import ContractEvidence, capture_handle

    evidence = TypeAdapter(tuple[Evidence, ...]).validate_python(
        [
            {"kind": "capture", "capture": "CAP-0123456789ab"},
            {"kind": "capture", "capture": "CAP-" + "0" * 64},
            {"kind": "contract", "contract": "repo.reports"},
        ]
    )
    assert [type(item) for item in evidence] == [CaptureEvidence, CaptureEvidence, ContractEvidence]
    for bad in ("CAP-0123", "CAP-0123456789AB", "cap-0123456789ab", "sha256:abc"):
        with pytest.raises(ValidationError):
            CaptureEvidence(capture=bad)
    with pytest.raises(ValidationError):
        TypeAdapter(Evidence).validate_python({"kind": "contract", "contract": ""})
    assert capture_handle("sha256:" + "0123456789ab" + "f" * 52) == "CAP-0123456789ab"
    assert capture_handle("sha256:" + "a" * 64, length=16) == "CAP-" + "a" * 16


def test_a_warning_is_one_flat_variant_per_code() -> None:
    from cruxible_client.contracts.write import (
        CitationsRetainedWarning,
        NewerCaptureNotCitableWarning,
        VerdictNotSupportedWarning,
        WriteWarning,
    )

    adapter = TypeAdapter(WriteWarning)
    verdict = adapter.validate_python(
        {
            "code": "cruxible.write.verdict_not_supported",
            "change": 0,
            "verdict": "uncovered",
            "message": "m",
        }
    )
    assert isinstance(verdict, VerdictNotSupportedWarning)
    newer = adapter.validate_python(
        {
            "code": "cruxible.write.newer_capture_not_citable",
            "change": 0,
            "capture": "CAP-0123456789ab",
            "message": "m",
        }
    )
    assert isinstance(newer, NewerCaptureNotCitableWarning)
    retained = adapter.validate_python(
        {
            "code": "cruxible.write.citations_retained",
            "change": 0,
            "claim": "CLM-0123456789ab",
            "retained_citations": ["abcdef012345"],
            "message": "m",
            "repair": (
                "cruxible rebind CLM-0123456789ab --citation abcdef012345 "
                "--file 'a.md#b' --because '<TEXT>'"
            ),
        }
    )
    assert isinstance(retained, CitationsRetainedWarning)
    invalid = [
        # An R05 warning without the verdict it is about.
        {"code": "cruxible.write.verdict_not_supported", "change": 0, "message": "m"},
        # An uncitable-Capture warning with a verdict and no Capture.
        {
            "code": "cruxible.write.newer_capture_not_citable",
            "change": 0,
            "verdict": "uncovered",
            "message": "m",
        },
        # A citations-retained warning with no retained citations or no repair.
        {
            "code": "cruxible.write.citations_retained",
            "change": 0,
            "claim": "CLM-0123456789ab",
            "retained_citations": [],
            "message": "m",
            "repair": (
                "cruxible rebind CLM-0123456789ab --citation abcdef012345 "
                "--capture '<CAP>' --because '<TEXT>'"
            ),
        },
        {
            "code": "cruxible.write.citations_retained",
            "change": 0,
            "claim": "CLM-0123456789ab",
            "retained_citations": ["abcdef012345"],
            "message": "m",
        },
        # Each variant forbids the other's field.
        {
            "code": "cruxible.write.verdict_not_supported",
            "change": 0,
            "verdict": "uncovered",
            "capture": "CAP-0123456789ab",
            "message": "m",
        },
        {
            "code": "cruxible.write.newer_capture_not_citable",
            "change": 0,
            "capture": "sha256:" + "0" * 64,
            "message": "m",
        },
        {"code": "cruxible.write.something_else", "change": 0, "message": "m"},
    ]
    for payload in invalid:
        with pytest.raises(ValidationError):
            adapter.validate_python(payload)
        with pytest.raises(ValidationError):
            WriteOutcome.model_validate(
                {
                    "status": "accepted",
                    "coordinate": {"git_oid": "0123456789ab", "generation": 1},
                    "warnings": [payload],
                }
            )


def test_the_outcome_schema_discriminates_warnings_by_code() -> None:
    schema = WriteOutcome.model_json_schema()
    defs = schema["$defs"]
    items = schema["properties"]["warnings"]["items"]
    assert items["discriminator"]["propertyName"] == "code"
    assert set(items["discriminator"]["mapping"]) == {
        "cruxible.write.verdict_not_supported",
        "cruxible.write.newer_capture_not_citable",
        "cruxible.write.citations_retained",
    }
    verdict = defs["VerdictNotSupportedWarning"]
    newer = defs["NewerCaptureNotCitableWarning"]
    retained = defs["CitationsRetainedWarning"]
    assert "verdict" in verdict["required"] and "capture" not in verdict["properties"]
    assert "capture" in newer["required"] and "verdict" not in newer["properties"]
    assert "retained_citations" in retained["required"] and "verdict" not in retained["properties"]
    assert (
        verdict["additionalProperties"] is False
        and newer["additionalProperties"] is False
        and retained["additionalProperties"] is False
    )


def test_an_at_sign_subject_is_the_same_subject_reference() -> None:
    """``@kind/id`` validates as ``kind/id`` wherever a Subject is named."""

    from cruxible_client.contracts.write import subject_reference

    assert subject_reference("@dev.roadmap_item/x") == "dev.roadmap_item/x"
    assert subject_reference("dev.roadmap_item/x") == "dev.roadmap_item/x"
    # Only a Subject reference loses the sigil; any other text is left alone.
    assert subject_reference("@not a subject") == "@not a subject"
    assert subject_reference("@@dev.roadmap_item/x") == "@@dev.roadmap_item/x"
    assert SetChange(subject="@dev.roadmap_item/x", field="title", value="t").subject == (
        "dev.roadmap_item/x"
    )
    assert SlotRef(subject="@dev.roadmap_item/x", field="title").subject == "dev.roadmap_item/x"
    with pytest.raises(ValidationError):
        SetChange(subject="@@dev.roadmap_item/x", field="title", value="t")


def test_a_create_key_takes_each_field_by_name_or_predicate() -> None:
    """Walkthrough S10: the mapping ``cx.new_subject`` takes is a key on every surface."""

    from cruxible_client.contracts.write import CreateChange, CreatedSubject, CreateKeyPart

    change = CreateChange.model_validate(
        {
            "label": "pair",
            "subject_kind": "sec.app_exposure",
            "key": {
                "occurrence": "sec.occurrence/web--pkg-a",
                "sec.app_exposure.vulnerability": {"created": "v"},
            },
        }
    )
    assert change.key == (
        CreateKeyPart(predicate="sec.app_exposure.occurrence", value="sec.occurrence/web--pkg-a"),
        CreateKeyPart(
            predicate="sec.app_exposure.vulnerability", value=CreatedSubject(created="v")
        ),
    )
    # The other forms stand: one value, parts, none; a lone part needs no list.
    assert CreateChange(label="a", subject_kind="k.x", key="v").key == "v"
    assert CreateChange.model_validate(
        {"label": "a", "subject_kind": "k.x", "key": {"predicate": "k.x.id", "value": 3}}
    ).key == (CreateKeyPart(predicate="k.x.id", value=3),)
    assert CreateChange.model_validate(change.model_dump(mode="json")) == change
    schema = CreateChange.model_json_schema()["properties"]["key"]
    assert any(branch.get("type") == "object" for branch in schema["anyOf"])


@pytest.mark.parametrize("key", [[{"field": "x"}], 1.5, ["v"], [[1]]])
def test_a_wrong_create_key_shape_answers_with_the_shapes_once(key: object) -> None:
    """Walkthrough S11: one sentence with the accepted shapes, not a union dump."""

    from cruxible_client.contracts.write import CREATE_KEY_SHAPES

    with pytest.raises(ValidationError) as refused:
        WriteRequest.model_validate(
            {
                "because": "x",
                "changes": [{"op": "create", "label": "a", "subject_kind": "k.x", "key": key}],
            }
        )
    (error,) = refused.value.errors()
    assert error["loc"] == ("changes", 0, "create", "key")
    assert CREATE_KEY_SHAPES in error["msg"]


def test_a_bad_key_part_names_only_that_part() -> None:
    with pytest.raises(ValidationError) as refused:
        WriteRequest.model_validate(
            {
                "because": "x",
                "changes": [
                    {
                        "op": "create",
                        "label": "a",
                        "subject_kind": "k.x",
                        "key": [{"predicate": "Bad", "value": "v"}],
                    }
                ],
            }
        )
    (error,) = refused.value.errors()
    assert error["loc"][-2:] == (0, "predicate")


def test_a_key_field_named_created_is_a_field_not_a_handle() -> None:
    """Review: {created: ...} as the whole key names the kind's field ``created``."""

    from cruxible_client.contracts.write import CreateChange, CreateKeyPart

    change = WriteRequest.model_validate(
        {
            "because": "x",
            "changes": [
                {"op": "create", "label": "s", "subject_kind": "dev.stamp", "key": {"created": "a"}}
            ],
        }
    ).changes[0]
    assert isinstance(change, CreateChange)
    assert change.key == (CreateKeyPart(predicate="dev.stamp.created", value="a"),)


def test_collection_literals_round_trip_and_refuse_unordered_or_structured_items() -> None:
    """F2.1: ClaimValue carries typed list literals while refusing floats, dicts, and sets."""

    assert SetChange(subject="a/b", field="tags", value=["x", "y"]).value == ["x", "y"]
    assert SetChange(subject="a/b", field="nums", value=(1, 2)).value == [1, 2]
    assert SetChange(subject="a/b", field="flags", value=[True, False]).value == [True, False]
    assert SetChange(subject="a/b", field="empty", value=[]).value == []
    assert SetChange(subject="a/b", field="nested", value=[["a"], ["b"]]).value == [["a"], ["b"]]
    # Ordinary strings starting with "[" remain plain strings on the wire.
    assert SetChange(subject="a/b", field="note", value="[draft] keep").value == "[draft] keep"
    assert SetChange(subject="a/b", field="note", value='["a", "b"]').value == '["a", "b"]'
    # Unordered sets, floats, and dicts are rejected at the schema.
    for bad in ({"a", "b"}, [{"a"}], [1.5], [{"nested": 1}], [None]):
        with pytest.raises(ValidationError):
            SetChange(subject="a/b", field="tags", value=bad)  # type: ignore[arg-type]
    # ExpectedValue preserves list-of-values tuple shape while admitting nested collection values.
    list_expect = SetChange(subject="a/b", field="tags", value=["b"], expect=[["a"]])
    assert list_expect.expect == (["a"],)
    with pytest.raises(ValidationError):
        SetChange(subject="a/b", field="tags", value=["b"], expect={"a"})  # type: ignore[arg-type]
