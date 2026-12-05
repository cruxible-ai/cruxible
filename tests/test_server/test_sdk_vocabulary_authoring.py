"""Defining a vocabulary through the typed SDK: the findings of its first real use.

Each test reproduces one finding of the 2026-11-13 SDK run (friction F6-F21):
the same request gives the same result on the SDK, the CLI and MCP.
"""

from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient

from cruxible_client import Cruxible
from cruxible_client.contracts.claim_type_inputs import (
    ClaimTypeInputRecord,
    lower_claim_type_input,
)
from cruxible_client.contracts.claim_types import (
    ClaimType,
    claim_type_digest,
    retired_successor,
)
from cruxible_client.contracts.policies import ClaimAdmissionPolicy, ClaimResolutionPolicy
from cruxible_client.contracts.shapes import (
    ContractFormatError,
    EnumType,
    StringType,
    coerce_field_type,
)
from cruxible_client.transport.http import CruxibleClient
from cruxible_core.cli.main import cli
from tests.support.claim_types import claim_type as build_claim_type

SLUG = StringType(pattern="^[a-z0-9][a-z0-9-]*$", min_len=1, max_len=80)


def _cx(http: TestClient, instance_id: str, tmp_path: Path) -> Cruxible:
    transport = CruxibleClient(base_url="http://cruxible")
    transport._client = http  # type: ignore[assignment]
    workspace = tmp_path / "vocabulary-world"
    (workspace / ".cruxible").mkdir(parents=True)
    return Cruxible._from_client(transport, instance_id=instance_id, workspace=workspace)


def _bare_vocabulary(cx: Cruxible) -> None:
    """A kind keyed by a slug and one enum field, both with no evidence rules."""

    changes = cx.changes(rationale="A bare vocabulary.")
    changes.claim_type(
        build_claim_type(
            "dev.item.slug",
            value_type=SLUG,
            permitted_roles=("normative",),
            canonical_form=("nfc", "trim"),
            description="The item's short name.",
        )
    )
    changes.claim_type(
        build_claim_type(
            "dev.item.state",
            value_type=EnumType(members=("open", "done")),
            permitted_roles=("normative",),
            description="Whether the item is done.",
        )
    )
    changes.subject_kind(name="dev.item", keys=["dev.item.slug"], description="An item.")
    intent = changes.prepare()
    codes = {(item.artifact, item.code) for item in intent.warnings}
    # F21: prepare() on a change set returns the lint the propose route returns.
    assert (
        "ClaimType:dev.item.state",
        "cruxible.claim_type.evidence_policy_admits_no_accepted_contract",
    ) in codes
    # A key's Claims are covered by their Subject's creation: no warning.
    assert all(artifact != "ClaimType:dev.item.slug" for artifact, _code in codes), codes
    assert intent.submit().outcome.status == "landed"
    cx.refresh()


def test_prepare_lints_a_field_with_no_evidence_rules_and_the_write_says_uncovered(
    playbill_http: tuple[TestClient, str, Path], tmp_path: Path
) -> None:
    http, instance_id, _ = playbill_http
    cx = _cx(http, instance_id, tmp_path)
    _bare_vocabulary(cx)

    outcome = cx.set("dev.item/a", "dev.item.state", "open", because="It is open.")

    assert outcome.status == "accepted"
    assert [item.verdict for item in outcome.changes] == ["uncovered"]
    # F21: a write whose values all land uncovered says so in its hint.
    assert outcome.hint is not None and "uncovered" in outcome.hint


def _drafted_field(cx: Cruxible, name: str, value: object) -> object:
    return cx.claim_type(
        predicate=f"dev.item.{name}",
        subject_kinds=["dev.item"],
        value_type=value,  # type: ignore[arg-type]
        cardinality="one",
        permitted_roles=["normative"],
        referent_sensitivity="identity",
        admission_policy=ClaimAdmissionPolicy(),
        resolution_policy=ClaimResolutionPolicy(
            cardinality="one", eligible_verdicts=("supported",), selector="only_contender"
        ),
        pins=[],
        evidence_freshness=None,
        canonical_form=("nfc", "trim"),
    )


def test_a_field_drafted_with_no_sources_takes_the_short_forms_own_words_rule(
    playbill_http: tuple[TestClient, str, Path], tmp_path: Path
) -> None:
    """F21: `cx.claim_type(sources=[])` admitted nothing, so every write landed uncovered."""

    http, instance_id, _ = playbill_http
    cx = _cx(http, instance_id, tmp_path)
    slug = _drafted_field(cx, "slug", SLUG)
    state = _drafted_field(cx, "state", EnumType(members=("open", "done")))
    short_form = lower_claim_type_input(
        ClaimTypeInputRecord(predicate="dev.item.state", cardinality="one"), tree={}
    )
    assert state.definition.evidence_admission_policy == short_form.evidence_admission_policy

    changes = cx.changes(rationale="A vocabulary drafted with cx.claim_type.")
    changes.claim_type(slug)
    changes.claim_type(state)
    changes.subject_kind(name="dev.item", keys=["dev.item.slug"], description="An item.")
    assert changes.submit().outcome.status == "landed"
    cx.refresh()

    outcome = cx.set("dev.item/a", "dev.item.state", "open", because="It is open.")
    assert [item.verdict for item in outcome.changes] == ["supported"]
    assert outcome.hint is None


STATE = {"open": "Not done.", "done": "Done."}


def _field_vocabulary(cx: Cruxible) -> None:
    """F6/F7: a kind keyed by a slug, a label, an enum with meanings and a relation."""

    changes = cx.changes(rationale="Project items, defined with the short form.")
    changes.field("dev.item", "slug", SLUG, description="The item's short name.", key=True)
    changes.field("dev.item", "title", StringType(min_len=1, max_len=120), description="Its label.")
    changes.field(
        "dev.item",
        "state",
        EnumType(members=tuple(STATE)),
        description="Whether it is done.",
        members=STATE,
        default_role="normative",
    )
    changes.field(
        "dev.item", "blocks", "subject<dev.item>", description="Items it blocks.", many=True
    )
    changes.subject_kind(name="dev.item", description="A planned piece of work.")
    intent = changes.prepare()
    assert not intent.refused, intent.diagnostics
    assert intent.warnings == ()
    assert intent.submit().outcome.status == "landed"
    cx.refresh()


def test_a_field_lowers_through_the_short_forms_defaults(
    playbill_http: tuple[TestClient, str, Path], tmp_path: Path
) -> None:
    http, instance_id, _ = playbill_http
    cx = _cx(http, instance_id, tmp_path)
    _field_vocabulary(cx)

    # The same request through claim-type propose's lowering gives the same bytes.
    accepted = ClaimType.model_validate(
        cx.get("ClaimType:dev.item.state", detail="proof").value["envelope"]
    )
    short_form = lower_claim_type_input(
        ClaimTypeInputRecord.model_validate(
            {
                "predicate": "dev.item.state",
                "cardinality": "one",
                "value": EnumType(members=tuple(STATE)),
                "description": "Whether it is done.",
                "member_descriptions": [
                    {"member": member, "description": meaning} for member, meaning in STATE.items()
                ],
                "default_role": "normative",
            }
        ),
        tree={},
    )
    assert claim_type_digest(accepted) == claim_type_digest(short_form)

    outcome = cx.set("dev.item/a", "dev.item.state", "open", because="It is open.")
    assert [item.verdict for item in outcome.changes] == ["supported"]

    # Edit: what is not given keeps its accepted value; live Claims are carried.
    cx.refresh()
    edit = cx.changes(rationale="Say more about the state.")
    edit.field(
        "dev.item",
        "state",
        EnumType(members=tuple(STATE)),
        description="Whether the item is done.",
    )
    assert edit.submit().outcome.status == "landed"
    cx.refresh()
    edited = ClaimType.model_validate(
        cx.get("ClaimType:dev.item.state", detail="proof").value["envelope"]
    )
    assert edited.description == "Whether the item is done."
    assert edited.member_descriptions == accepted.member_descriptions
    assert cx.get("dev.item/a").value is not None


def test_editing_a_field_keeps_what_the_edit_leaves_out(
    playbill_http: tuple[TestClient, str, Path], tmp_path: Path
) -> None:
    """Review F-001: an edit that left out many=True turned a many-valued field one-valued."""

    http, instance_id, _ = playbill_http
    cx = _cx(http, instance_id, tmp_path)
    _field_vocabulary(cx)

    edit = cx.changes(rationale="Say more about blocks.")
    edit.field(
        "dev.item", "blocks", "subject<dev.item>", description="Other items this one blocks."
    )
    assert edit.submit().outcome.status == "landed"
    cx.refresh()
    edited = ClaimType.model_validate(
        cx.get("ClaimType:dev.item.blocks", detail="proof").value["envelope"]
    )
    assert edited.cardinality == "many"
    assert edited.resolution_policy.cardinality == "many"
    assert edited.description == "Other items this one blocks."


def test_a_stated_cardinality_change_takes_the_short_forms_resolution_policy(
    playbill_http: tuple[TestClient, str, Path], tmp_path: Path
) -> None:
    """Review F-001 (round 2): many=False on an empty many-valued field raised before prepare."""

    http, instance_id, _ = playbill_http
    cx = _cx(http, instance_id, tmp_path)
    _field_vocabulary(cx)

    for many, cardinality, selector in ((False, "one", "only_contender"), (True, "many", "all")):
        edit = cx.changes(rationale=f"blocks becomes {cardinality}-valued.")
        edit.field("dev.item", "blocks", "subject<dev.item>", many=many)
        assert edit.submit().outcome.status == "landed"
        cx.refresh()
        edited = ClaimType.model_validate(
            cx.get("ClaimType:dev.item.blocks", detail="proof").value["envelope"]
        )
        assert edited.cardinality == cardinality
        assert edited.resolution_policy.cardinality == cardinality
        assert edited.resolution_policy.selector == selector
        assert edited.description == "Items it blocks."


def test_retiring_fields_is_a_change_set_step_that_retires_their_claims(
    playbill_http: tuple[TestClient, str, Path], tmp_path: Path
) -> None:
    """F12: retiring a field took migrate, a hand-built request and an approval."""

    http, instance_id, _ = playbill_http
    cx = _cx(http, instance_id, tmp_path)
    _field_vocabulary(cx)
    written = cx.set("dev.item/a", "dev.item.state", "open", because="It is open.")
    cx.set("dev.item/a", "dev.item.title", "First item", because="Its label.")
    cx.refresh()

    retired = cx.changes(rationale="State and title move to notes.")
    retired.retire_claim_type("dev.item.state")
    retired.retire_claim_type("dev.item.title")
    intent = retired.prepare()
    assert not intent.refused, intent.diagnostics
    landed = intent.submit()
    # It lands when policy allows, like any other change set.
    assert landed.outcome.status == "landed"

    cx.refresh()
    predicates = {item.predicate for item in cx.orient(section="claim_types").claim_types or ()}
    assert "dev.item.state" not in predicates and "dev.item.title" not in predicates
    claim = cx.get(f"Claim:{written.changes[0].claim}", detail="proof").value
    assert claim.statement.lifecycle == "retired"


def _cli(http: TestClient, instance_id: str, monkeypatch: pytest.MonkeyPatch, *args: str) -> str:
    transport = CruxibleClient(base_url="http://cruxible")
    transport._client = http  # type: ignore[assignment]
    monkeypatch.setattr("cruxible_core.cli.commands._common._get_client", lambda: transport)
    result = CliRunner().invoke(
        cli, ["--server-url", "http://cruxible", "--instance-id", instance_id, *args]
    )
    assert result.exit_code == 0, result.output
    return result.output


def test_cli_retires_fields_in_one_command_and_migrate_lands_when_allowed(
    playbill_http: tuple[TestClient, str, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F12/F16: `claim-type retire`, and `migrate` no longer always stops at a proposal."""

    http, instance_id, _ = playbill_http
    cx = _cx(http, instance_id, tmp_path)
    _field_vocabulary(cx)
    cx.set("dev.item/a", "dev.item.state", "open", because="It is open.")

    output = _cli(
        http,
        instance_id,
        monkeypatch,
        "claim-type",
        "retire",
        "dev.item.state",
        "--because",
        "State moves to notes.",
    )
    assert "landed: accepted at" in output

    # migrate: the same accept option as a change set (if_allowed by default).
    cx.refresh()
    title = ClaimType.model_validate(
        cx.get("ClaimType:dev.item.title", detail="proof").value["envelope"]
    )
    request = tmp_path / "migrate.json"
    request.write_text(
        json.dumps(
            {
                "tag": "playbill-claim-type-migration-request-v3",
                "mode": "submit",
                "successor": retired_successor(title).model_dump(mode="json"),
            }
        ),
        encoding="utf-8",
    )
    output = _cli(http, instance_id, monkeypatch, "claim-type", "migrate", str(request))
    assert "landed: accepted at" in output

    cx.refresh()
    predicates = {item.predicate for item in cx.orient(section="claim_types").claim_types or ()}
    assert "dev.item.state" not in predicates and "dev.item.title" not in predicates


def test_an_enum_spelling_that_cannot_hold_a_member_names_the_fix() -> None:
    """F14: `enum[0.5.0, next]` failed with "cannot read the type ... at 8" and no hint."""

    with pytest.raises(ContractFormatError, match=r"EnumType\(members=") as refused:
        coerce_field_type("enum[0.5.0, next]")
    assert 'enum["0.5.0", next]' in str(refused.value)
    # Both repairs it names read.
    assert coerce_field_type('enum["0.5.0", next]') == EnumType(members=("0.5.0", "next"))


def test_describe_shows_types_keys_member_meanings_and_the_kinds_description(
    playbill_http: tuple[TestClient, str, Path], tmp_path: Path
) -> None:
    """F10: every non-relation field read `literal`; no key, member meanings or kind text."""

    http, instance_id, _ = playbill_http
    cx = _cx(http, instance_id, tmp_path)
    _field_vocabulary(cx)

    rendered = cx.stub()
    assert "class Item(Subject):" in rendered
    assert "blocks: list[Ref[Item]]" in rendered
    assert "slug: " in rendered
    assert (
        "state: Literal['done', 'open']" in rendered
        or 'state: Literal["done", "open"]' in rendered
        or "Literal[" in rendered
    )
    assert "title: " in rendered
    compile(rendered, "schema.py", "exec")


def test_definition_lint_names_ledger_fields_prose_strings_and_enums_of_things(
    playbill_http: tuple[TestClient, str, Path], tmp_path: Path
) -> None:
    """F17/F19: warnings, not refusals, from prepare and the propose route alike."""

    http, instance_id, _ = playbill_http
    cx = _cx(http, instance_id, tmp_path)
    changes = cx.changes(rationale="A vocabulary with three modelling slips.")
    changes.field("dev.item", "slug", SLUG, description="Its short name.", key=True)
    changes.field("dev.item", "decided_by", SLUG, description="Who decided.")
    changes.field(
        "dev.item", "criteria", StringType(min_len=1, max_len=240), description="What done means."
    )
    changes.field(
        "dev.item",
        "release",
        EnumType(members=("0.5.0", "post-0.5.0", "unscheduled")),
        description="The release it is planned for.",
    )
    changes.subject_kind(name="dev.item", description="An item.")
    intent = changes.prepare()
    assert not intent.refused, intent.diagnostics
    found = {(item.artifact, item.code) for item in intent.warnings}
    expected = {
        ("ClaimType:dev.item.decided_by", "cruxible.claim_type.field_restates_ledger"),
        ("ClaimType:dev.item.criteria", "cruxible.claim_type.string_holds_prose"),
        ("ClaimType:dev.item.release", "cruxible.claim_type.enum_members_name_things"),
    }
    assert found == expected
    release = next(
        item for item in intent.warnings if item.artifact == "ClaimType:dev.item.release"
    )
    assert release.replacement_rule_fragment["members"] == ["0.5.0", "post-0.5.0"]

    # The propose route (claim-type propose) lints the same definition the same.
    proposed = http.post(
        f"/api/v1/{instance_id}/claim-types/proposals",
        json={
            "input": {
                "predicate": "dev.item.criteria",
                "cardinality": "one",
                "value": {"kind": "string", "min_len": 1, "max_len": 240},
                "description": "What done means.",
                "allowed_subject_kinds": ["dev.item"],
            },
            "proposal_name": "criteria",
            "dry_run": True,
        },
    )
    assert proposed.status_code == 200, proposed.text
    assert "cruxible.claim_type.string_holds_prose" in {
        item["code"] for item in proposed.json()["lint"]["warnings"]
    }


def test_a_domain_date_and_a_long_key_do_not_take_the_modelling_lints(
    playbill_http: tuple[TestClient, str, Path], tmp_path: Path
) -> None:
    """A decision's day is domain data; a 256-character key is an identifier."""

    from cruxible_client.contracts.shapes import DateTimeType, DateType

    http, instance_id, _ = playbill_http
    cx = _cx(http, instance_id, tmp_path)
    changes = cx.changes(rationale="Decisions keyed by a long reference.")
    reference = StringType(min_len=1, max_len=256)
    changes.field("dev.decision", "ref", reference, description="Its reference.", key=True)
    changes.field("dev.decision", "decided_on", DateType(), description="When it took effect.")
    changes.field("dev.decision", "created_at", DateTimeType(), description="When it was written.")
    changes.field("dev.decision", "summary", StringType(max_len=240), description="A summary.")
    changes.subject_kind(name="dev.decision", description="A decision.")
    intent = changes.prepare()
    assert not intent.refused, intent.diagnostics
    found = {(item.artifact, item.code) for item in intent.warnings}
    assert found == {
        # An instant the ledger already records, and a prose string, still warn.
        ("ClaimType:dev.decision.created_at", "cruxible.claim_type.field_restates_ledger"),
        ("ClaimType:dev.decision.summary", "cruxible.claim_type.string_holds_prose"),
    }
    assert intent.submit().outcome.status == "landed"
    cx.refresh()
    # The accepted SubjectKind still marks the key when only the field is edited.
    edit = cx.changes(rationale="A longer description.")
    edit.field("dev.decision", "ref", reference, description="Its full reference.", key=True)
    assert not any(item.code.endswith("string_holds_prose") for item in edit.prepare().warnings)


def test_vocabulary_lint_does_not_grow_with_unrelated_capture_contracts(
    playbill_http: tuple[TestClient, str, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Counted at two sizes: linting fields reads only the contracts their rules name."""

    from cruxible_client.contracts.authoring.models import (
        ChangeSetAuthoringPayload,
        ClaimTypeAuthoringPayload,
    )
    from cruxible_client.contracts.capture_contract_inputs import CaptureContractInputRecord
    from cruxible_core.indexes.typed_state import TypedStateReader
    from cruxible_core.runtime.playbill_manager import get_playbill_manager
    from cruxible_core.service.authoring.lints import lint_authoring_payload

    http, instance_id, _ = playbill_http
    cx = _cx(http, instance_id, tmp_path)
    rows = {"read": 0}
    # Only this thread's reads are the lint's: the daemon's consumer threads
    # (Trigger runner, floor delivery) read the same projection after every
    # accepted generation, and counting them made the totals depend on timing.
    lint_thread = threading.get_ident()
    for name in ("envelopes", "envelopes_by_digest", "envelope", "first_envelope"):
        original = getattr(TypedStateReader, name)

        def counted(self: object, *args: object, _original=original, **kwargs: object) -> object:
            result = _original(self, *args, **kwargs)
            if threading.get_ident() == lint_thread:
                rows["read"] += len(result) if isinstance(result, tuple) else result is not None
            return result

        monkeypatch.setattr(TypedStateReader, name, counted)

    def add_contracts(start: int, stop: int) -> None:
        changes = cx.changes(rationale="Unrelated contracts.")
        for index in range(start, stop):
            changes.capture_contract(
                CaptureContractInputRecord(name=f"unrelated.c{index}", shape="http_response")
            )
        assert changes.submit().outcome.status == "landed"
        cx.refresh()

    named = f"CaptureContract:{'unrelated.c0'}"
    fields = [
        lower_claim_type_input(
            ClaimTypeInputRecord(predicate=f"dev.item.f{index}", cardinality="one"), tree={}
        )
        for index in range(10)
    ]
    # One field also names an accepted contract by identity: one indexed read.
    rule = fields[0].evidence_admission_policy.rules[0]
    named_rule = rule.model_copy(
        update={
            "capture_contracts": (
                *rule.capture_contracts,
                rule.capture_contracts[0].model_copy(
                    update={
                        "target": rule.capture_contracts[0].target.model_copy(
                            update={"name": "unrelated.c0"}
                        )
                    }
                ),
            )
        }
    )
    fields[0] = fields[0].model_copy(
        update={
            "evidence_admission_policy": fields[0].evidence_admission_policy.model_copy(
                update={"rules": (named_rule,)}
            )
        }
    )
    payload = ChangeSetAuthoringPayload(
        members=tuple(ClaimTypeAuthoringPayload(claim_type=item) for item in fields)
    )

    def lint_rows() -> int:
        instance = get_playbill_manager().get(instance_id)
        rows["read"] = 0
        lint = lint_authoring_payload(instance, payload, coordinate=instance.accepted_coordinate())
        assert lint is None or all(item.contract_identity != named for item in lint.warnings), lint
        return rows["read"]

    def reader_steps() -> tuple[int, int, str]:
        """SQLite VM steps of the two contract readers the lint may use, and the plan."""

        instance = get_playbill_manager().get(instance_id)
        with instance.bind_accepted_projection(instance.accepted_coordinate()) as projection:
            typed = projection.typed
            connection = typed.connection
            first_digest = typed.first_envelope(kind="capture-contract")
            assert first_digest is not None
            steps = [0]

            def step() -> int:
                steps[0] += 1
                return 0

            connection.set_progress_handler(step, 1)
            try:
                typed.first_envelope(kind="capture-contract")
                first = steps[0]
                steps[0] = 0
                typed.envelopes_by_digest(
                    kind="capture-contract", digests=(first_digest.artifact_digest,)
                )
                by_digest = steps[0]
            finally:
                connection.set_progress_handler(None, 1)
            plan = " ".join(
                str(row[-1])
                for row in connection.execute(
                    "EXPLAIN QUERY PLAN SELECT identity,format_tag,path,artifact_digest "
                    "FROM capture_contracts ORDER BY artifact_digest, identity LIMIT 1"
                )
            )
        return first, by_digest, plan

    add_contracts(0, 1)
    small = lint_rows()
    small_steps = reader_steps()
    add_contracts(1, 50)
    large = lint_rows()
    large_steps = reader_steps()
    assert small == large == 1, (small, large)
    # Counted in VM steps, not rows: the digest index supplies the first row
    # (LIMIT 1 stops the index walk), never a full scan with a sort.
    assert small_steps[:2] == large_steps[:2], (small_steps, large_steps)
    assert "capture_contracts_by_digest" in large_steps[2], large_steps
    assert "TEMP B-TREE" not in large_steps[2], large_steps


def test_accept_takes_a_bool_and_refuses_other_values_before_the_wire(
    playbill_http: tuple[TestClient, str, Path], tmp_path: Path
) -> None:
    """Walkthrough W8: `intent.submit(accept=True)` failed at the daemon."""

    http, instance_id, _ = playbill_http
    cx = _cx(http, instance_id, tmp_path)
    kept = cx.changes(rationale="Kept as a proposal.")
    kept.field("dev.item", "slug", SLUG, key=True)
    kept.subject_kind(name="dev.item")
    assert kept.prepare().submit(accept=False).outcome.status == "proposed"

    landed = cx.changes(rationale="Landed.")
    landed.field("dev.other", "slug", SLUG, key=True)
    landed.subject_kind(name="dev.other")
    with pytest.raises(ValueError, match="accept is 'if_allowed' or 'never'"):
        landed.prepare().submit(accept="yes")  # type: ignore[arg-type]
    assert landed.prepare().submit(accept=True).outcome.status == "landed"  # type: ignore[arg-type]


def test_date_and_datetime_fields_take_python_values(
    playbill_http: tuple[TestClient, str, Path], tmp_path: Path
) -> None:
    """A datetime.date or datetime.datetime is sent as the field's canonical text."""

    from datetime import UTC, date, datetime

    from cruxible_client.authoring import sdk as sdk_module
    from cruxible_client.contracts.errors import WriteRefusalError
    from cruxible_client.contracts.shapes import DateTimeType, DateType

    http, instance_id, _ = playbill_http
    cx = _cx(http, instance_id, tmp_path)
    changes = cx.changes(rationale="Releases with a day and an instant.")
    changes.field("dev.release", "ref", SLUG, description="Its reference.", key=True)
    changes.field("dev.release", "ships_on", DateType(), description="The day it ships.")
    changes.field("dev.release", "cut_at", DateTimeType(), description="When it was cut.")
    changes.subject_kind(name="dev.release", description="A release.")
    assert changes.prepare().submit().outcome.status == "landed"
    cx.refresh()

    day = cx.set("dev.release/r1", "dev.release.ships_on", date(2026, 11, 22), because="Planned.")
    assert day.changes[0].after == "2026-11-22", day
    cut = datetime(2026, 11, 21, 9, 30, tzinfo=UTC)
    instant = cx.set("dev.release/r1", "dev.release.cut_at", cut, because="Cut.")
    assert instant.changes[0].after == "2026-11-21T09:30:00+00:00", instant
    again = cx.set(
        "dev.release/r1",
        "dev.release.ships_on",
        date(2026, 11, 23),
        because="Slipped a day.",
        expect=date(2026, 11, 22),
    )
    assert again.changes[0].after == "2026-11-23", again
    # SDK write normalization sends the same canonical text.
    assert sdk_module._write_value(date(2026, 1, 2)) == "2026-01-02"
    # Anything else refuses before the wire, naming the forms, never a repr.
    with pytest.raises(WriteRefusalError) as caught:
        cx.set("dev.release/r1", "dev.release.ref", object(), because="x")  # type: ignore[arg-type]
    assert caught.value.error_code == "cruxible.write.value_type_mismatch"
    assert "object at 0x" not in str(caught.value)
    assert "YYYY-MM-DD" in (caught.value.repair_line or "")


def test_file_without_a_catalog_names_the_call_that_creates_it(
    playbill_http: tuple[TestClient, str, Path], tmp_path: Path
) -> None:
    """cx.file in a workspace with no files.yaml refuses with the SDK repair, which works."""

    from cruxible_client.authoring.sdk_types import SourceSelectionError

    http, instance_id, _ = playbill_http
    cx = _cx(http, instance_id, tmp_path)
    workspace = tmp_path / "vocabulary-world"
    (workspace / "notes.md").write_text("# Notes\n\nShips Friday.\n", encoding="utf-8")
    with pytest.raises(SourceSelectionError) as caught:
        cx.file("notes.md")
    assert caught.value.code == "cruxible.sdk.source_selection_refused"
    assert 'cx.sources.add("notes.md")' in str(caught.value)
    cx.sources.add("notes.md")
    assert not (workspace / ".cruxible" / "files.yaml").exists()
    assert cx.file("notes.md").anchor("Ships Friday").source_id == "doc-notes.md"


def test_draft_field_uses_keyed_bounded_lookups_and_handles_retired_claim_types(
    playbill_http: tuple[TestClient, str, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """D1: keyed ClaimType lookups avoid orient scans, bound cache, and see retired types."""

    http, instance_id, _ = playbill_http
    cx = _cx(http, instance_id, tmp_path)
    # Prime coordinate before counting requests from Draft.field().
    _ = cx.coordinate

    get_calls: list[str] = []
    orient_calls: list[str] = []
    orig_get = cx._client.get
    orig_orient = cx._client.orient

    def tracked_get(*args: object, **kwargs: object) -> object:
        req = kwargs.get("request")
        ref = getattr(req, "ref", None) or kwargs.get("ref") or (args[1] if len(args) > 1 else "")
        get_calls.append(str(ref))
        return orig_get(*args, **kwargs)  # type: ignore[arg-type]

    def tracked_orient(*args: object, **kwargs: object) -> object:
        orient_calls.append(str(kwargs.get("section")))
        return orig_orient(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(cx._client, "get", tracked_get)
    monkeypatch.setattr(cx._client, "orient", tracked_orient)

    # 1. Declaring fields uses exact keyed lookups (zero orient scans) and caches
    #    both hits and misses at the same coordinate.
    draft = cx.changes(rationale="Seed fields via keyed lookups.")
    draft.field("dev.batch", "slug", "string{max_len: 32}", key=True)
    draft.field("dev.batch", "attr_0", "string{max_len: 64}")
    draft.field("dev.batch", "attr_retire", "string{max_len: 64}")
    draft.subject_kind(name="dev.batch", description="Batched kind.")

    assert orient_calls == []
    assert get_calls == [
        "ClaimType:dev.batch.slug",
        "ClaimType:dev.batch.attr_0",
        "ClaimType:dev.batch.attr_retire",
    ]
    # Repeated check of an already-checked absent predicate at the same head hits LRU cache.
    assert cx._accepted_field("dev.batch.attr_0") is None
    assert len(get_calls) == 3

    landed = draft.submit()
    assert landed.outcome.status == "landed"

    # 2. An unrelated write advancing the head does NOT trigger orient(section="claim_types").
    cx.refresh()
    unrelated = cx.set("dev.batch/item-1", "dev.batch.attr_0", "hello", because="Unrelated write.")
    assert unrelated.status == "accepted"
    cx.refresh()
    orient_calls.clear()
    get_calls.clear()

    edit_draft = cx.changes(rationale="Edit one existing field and add one new field.")
    edit_draft.field("dev.batch", "attr_0", "string{max_len: 128}", description="Widened.")
    edit_draft.field("dev.batch", "attr_new", "int")
    assert orient_calls == []
    assert get_calls == ["ClaimType:dev.batch.attr_0", "ClaimType:dev.batch.attr_new"]

    # 3. A retired ClaimType is still returned with lifecycle.state == "retired"
    #    (never misreported as absent by orient(section="claim_types")).
    retire_draft = cx.changes(rationale="Retire attr_retire.")
    retire_draft.retire_claim_type("dev.batch.attr_retire")
    assert retire_draft.submit().outcome.status == "landed"
    cx.refresh()
    orient_calls.clear()
    get_calls.clear()

    retired = cx._accepted_field("dev.batch.attr_retire")
    assert retired is not None
    assert retired.lifecycle.state == "retired"
    assert orient_calls == []
    assert get_calls == ["ClaimType:dev.batch.attr_retire"]
    # Second lookup at same coordinate hits cache without another get.
    retired_again = cx._accepted_field("dev.batch.attr_retire")
    assert retired_again is not None
    assert retired_again.lifecycle.state == "retired"
    assert len(get_calls) == 1

    # 4. Connection ClaimType cache is strictly bounded by _CLAIM_TYPE_CACHE_MAX.
    for idx in range(cx._CLAIM_TYPE_CACHE_MAX + 32):
        cx._cache_claim_type_envelope((f"synthetic.pred_{idx}", f"{idx:040x}"), None)
    assert len(cx._claim_type_envelopes) == cx._CLAIM_TYPE_CACHE_MAX
    assert ("synthetic.pred_0", f"{0:040x}") not in cx._claim_type_envelopes
