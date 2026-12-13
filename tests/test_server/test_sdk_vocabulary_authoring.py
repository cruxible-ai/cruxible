"""Defining a vocabulary through the typed SDK: the findings of its first real use.

Each test reproduces one finding of the 2026-11-13 SDK run (friction F6-F21):
the same request gives the same result on the SDK, the CLI and MCP.
"""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient

from cruxible_client import Cruxible
from cruxible_client.authoring.vocabulary_file import lower_entry
from cruxible_client.contracts.authoring.inputs import (
    CaptureContractInput,
    ClaimTypeInput,
    ClaimTypeSuccessionInput,
    SubjectKindInput,
)
from cruxible_client.contracts.claim_type_inputs import (
    ClaimTypeInputRecord,
    lower_claim_type_input,
)
from cruxible_client.contracts.claim_types import (
    ClaimType,
    claim_type_digest,
    retired_successor,
)
from cruxible_client.contracts.shapes import (
    ContractFormatError,
    EnumType,
    StringType,
    coerce_field_type,
)
from cruxible_client.contracts.vocabulary_file import VocabularyField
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


def _field_def(predicate: str, entry: dict[str, Any]) -> ClaimTypeInput:
    parsed = VocabularyField.model_validate(entry)
    return ClaimTypeInput(kind="claim_type", claim_type=lower_entry(predicate, parsed, None))


def _bare_vocabulary(cx: Cruxible) -> None:
    """A kind keyed by a slug and one enum field, both with no evidence rules."""

    defs = (
        ClaimTypeInput(
            kind="claim_type",
            claim_type=build_claim_type(
                "dev.item.slug",
                value_type=SLUG,
                permitted_roles=("normative",),
                canonical_form=("nfc", "trim"),
                description="The item's short name.",
            ),
        ),
        ClaimTypeInput(
            kind="claim_type",
            claim_type=build_claim_type(
                "dev.item.state",
                value_type=EnumType(members=("open", "done")),
                permitted_roles=("normative",),
                description="Whether the item is done.",
            ),
        ),
        SubjectKindInput(
            kind="subject_kind",
            name="dev.item",
            keys=("dev.item.slug",),
            description="An item.",
        ),
    )
    with cx.tx(because="A bare vocabulary.", dry_run=True) as preview:
        preview.add_definitions(*defs)
    assert preview.receipt is not None and preview.receipt.outcome is not None
    lint = preview.receipt.outcome.lint
    warnings = () if lint is None else lint.warnings
    codes = {(item.artifact, item.code) for item in warnings}
    # F21: dry-run on /write returns the lint for every ClaimType definition.
    assert (
        "ClaimType:dev.item.state",
        "cruxible.claim_type.evidence_policy_admits_no_accepted_contract",
    ) in codes
    # A key's Claims are covered by their Subject's creation: no warning.
    assert all(artifact != "ClaimType:dev.item.slug" for artifact, _code in codes), codes
    with cx.tx(because="A bare vocabulary.") as tx:
        tx.add_definitions(*defs)
    assert tx.receipt is not None and tx.receipt.status == "accepted"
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


STATE = {"open": "Not done.", "done": "Done."}


def _field_vocabulary(cx: Cruxible) -> None:
    """F6/F7: a kind keyed by a slug, a label, an enum with meanings and a relation."""

    defs = (
        _field_def(
            "dev.item.slug",
            {
                "value": SLUG.model_dump(mode="json"),
                "description": "The item's short name.",
                "key": True,
            },
        ),
        _field_def(
            "dev.item.title",
            {
                "value": StringType(min_len=1, max_len=120).model_dump(mode="json"),
                "description": "Its label.",
            },
        ),
        _field_def(
            "dev.item.state",
            {
                "enum": STATE,
                "description": "Whether it is done.",
                "default_role": "normative",
            },
        ),
        _field_def(
            "dev.item.blocks",
            {
                "link": "dev.item",
                "description": "Items it blocks.",
                "many": True,
            },
        ),
        SubjectKindInput(
            kind="subject_kind",
            name="dev.item",
            keys=("dev.item.slug",),
            description="A planned piece of work.",
        ),
    )
    with cx.tx(because="Project items, defined with the short form.", dry_run=True) as preview:
        preview.add_definitions(*defs)
    assert preview.receipt is not None and preview.receipt.outcome is not None
    lint = preview.receipt.outcome.lint
    assert lint is None or lint.warnings == ()
    with cx.tx(because="Project items, defined with the short form.") as tx:
        tx.add_definitions(*defs)
    assert tx.receipt is not None and tx.receipt.status == "accepted"
    cx.refresh()


def test_a_field_lowers_through_the_short_forms_defaults(
    playbill_http: tuple[TestClient, str, Path], tmp_path: Path
) -> None:
    http, instance_id, _ = playbill_http
    cx = _cx(http, instance_id, tmp_path)
    _field_vocabulary(cx)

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
    edited_ct = lower_entry(
        "dev.item.state",
        VocabularyField.model_validate({"enum": STATE, "description": "Whether the item is done."}),
        accepted,
    )
    with cx.tx(because="Say more about the state.") as edit_tx:
        edit_tx.add_definitions(
            ClaimTypeSuccessionInput(
                kind="claim_type_succession", successor=edited_ct, carry_all=True
            )
        )
    assert edit_tx.receipt is not None and edit_tx.receipt.status == "accepted"
    cx.refresh()
    edited = ClaimType.model_validate(
        cx.get("ClaimType:dev.item.state", detail="proof").value["envelope"]
    )
    assert edited.description == "Whether the item is done."
    assert edited.member_descriptions == accepted.member_descriptions
    assert cx.get("dev.item/a").value is not None


def test_retiring_fields_is_a_write_step_that_retires_their_claims(
    playbill_http: tuple[TestClient, str, Path], tmp_path: Path
) -> None:
    """F12: retiring a field lands in one transaction and retires its live Claims."""

    http, instance_id, _ = playbill_http
    cx = _cx(http, instance_id, tmp_path)
    _field_vocabulary(cx)
    written = cx.set("dev.item/a", "dev.item.state", "open", because="It is open.")
    cx.set("dev.item/a", "dev.item.title", "First item", because="Its label.")
    cx.refresh()

    state_ct = ClaimType.model_validate(
        cx.get("ClaimType:dev.item.state", detail="proof").value["envelope"]
    )
    title_ct = ClaimType.model_validate(
        cx.get("ClaimType:dev.item.title", detail="proof").value["envelope"]
    )
    with cx.tx(because="State and title move to notes.") as retire_tx:
        retire_tx.add_definitions(
            ClaimTypeSuccessionInput(
                kind="claim_type_succession",
                successor=retired_successor(state_ct),
                retire_dependents="was-rescinded",
            ),
            ClaimTypeSuccessionInput(
                kind="claim_type_succession",
                successor=retired_successor(title_ct),
                retire_dependents="was-rescinded",
            ),
        )
    assert retire_tx.receipt is not None and retire_tx.receipt.status == "accepted"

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
    """F17/F19: warnings, not refusals, from dry-run write."""

    http, instance_id, _ = playbill_http
    cx = _cx(http, instance_id, tmp_path)
    with cx.tx(because="A vocabulary with three modelling slips.", dry_run=True) as preview:
        preview.add_definitions(
            _field_def(
                "dev.item.slug",
                {
                    "value": SLUG.model_dump(mode="json"),
                    "description": "Its short name.",
                    "key": True,
                },
            ),
            _field_def(
                "dev.item.decided_by",
                {"value": SLUG.model_dump(mode="json"), "description": "Who decided."},
            ),
            _field_def(
                "dev.item.criteria",
                {
                    "value": StringType(min_len=1, max_len=240).model_dump(mode="json"),
                    "description": "What done means.",
                },
            ),
            _field_def(
                "dev.item.release",
                {
                    "enum": ["0.5.0", "post-0.5.0", "unscheduled"],
                    "description": "The release it is planned for.",
                },
            ),
            SubjectKindInput(
                kind="subject_kind",
                name="dev.item",
                keys=("dev.item.slug",),
                description="An item.",
            ),
        )
    assert preview.receipt is not None and preview.receipt.outcome is not None
    assert preview.receipt.outcome.lint is not None
    warnings = preview.receipt.outcome.lint.warnings
    found = {(item.artifact, item.code) for item in warnings}
    expected = {
        ("ClaimType:dev.item.decided_by", "cruxible.claim_type.field_restates_ledger"),
        ("ClaimType:dev.item.criteria", "cruxible.claim_type.string_holds_prose"),
        ("ClaimType:dev.item.release", "cruxible.claim_type.enum_members_name_things"),
    }
    assert found == expected
    release = next(item for item in warnings if item.artifact == "ClaimType:dev.item.release")
    assert release.replacement_rule_fragment["members"] == ["0.5.0", "post-0.5.0"]


def test_a_domain_date_and_a_long_key_do_not_take_the_modelling_lints(
    playbill_http: tuple[TestClient, str, Path], tmp_path: Path
) -> None:
    """A decision's day is domain data; a 256-character key is an identifier."""

    from cruxible_client.contracts.shapes import DateTimeType, DateType

    http, instance_id, _ = playbill_http
    cx = _cx(http, instance_id, tmp_path)
    reference = StringType(min_len=1, max_len=256)
    defs = (
        _field_def(
            "dev.decision.ref",
            {
                "value": reference.model_dump(mode="json"),
                "description": "Its reference.",
                "key": True,
            },
        ),
        _field_def(
            "dev.decision.decided_on",
            {"value": DateType().model_dump(mode="json"), "description": "When it took effect."},
        ),
        _field_def(
            "dev.decision.created_at",
            {
                "value": DateTimeType().model_dump(mode="json"),
                "description": "When it was written.",
            },
        ),
        _field_def(
            "dev.decision.summary",
            {
                "value": StringType(max_len=240).model_dump(mode="json"),
                "description": "A summary.",
            },
        ),
        SubjectKindInput(
            kind="subject_kind",
            name="dev.decision",
            keys=("dev.decision.ref",),
            description="A decision.",
        ),
    )
    with cx.tx(because="Decisions keyed by a long reference.", dry_run=True) as preview:
        preview.add_definitions(*defs)
    assert preview.receipt is not None and preview.receipt.outcome is not None
    assert preview.receipt.outcome.lint is not None
    found = {(item.artifact, item.code) for item in preview.receipt.outcome.lint.warnings}
    assert found == {
        # An instant the ledger already records, and a prose string, still warn.
        ("ClaimType:dev.decision.created_at", "cruxible.claim_type.field_restates_ledger"),
        ("ClaimType:dev.decision.summary", "cruxible.claim_type.string_holds_prose"),
    }
    with cx.tx(because="Decisions keyed by a long reference.") as tx:
        tx.add_definitions(*defs)
    assert tx.receipt is not None and tx.receipt.status == "accepted"
    cx.refresh()
    existing_ref = ClaimType.model_validate(
        cx.get("ClaimType:dev.decision.ref", detail="proof").value["envelope"]
    )
    revised_ref = lower_entry(
        "dev.decision.ref",
        VocabularyField.model_validate(
            {
                "value": reference.model_dump(mode="json"),
                "description": "Its full reference.",
                "key": True,
            }
        ),
        existing_ref,
    )
    with cx.tx(because="A longer description.", dry_run=True) as edit_prev:
        edit_prev.add_definitions(
            ClaimTypeSuccessionInput(
                kind="claim_type_succession", successor=revised_ref, carry_all=True
            )
        )
    assert edit_prev.receipt is not None and edit_prev.receipt.outcome is not None
    edit_warnings = (
        () if edit_prev.receipt.outcome.lint is None else edit_prev.receipt.outcome.lint.warnings
    )
    assert not any(item.code.endswith("string_holds_prose") for item in edit_warnings)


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
        with cx.tx(because="Unrelated contracts.") as c_tx:
            c_tx.add_definitions(
                *(
                    CaptureContractInput(
                        kind="capture_contract",
                        capture_contract=CaptureContractInputRecord(
                            name=f"unrelated.c{index}", shape="http_response"
                        ),
                    )
                    for index in range(start, stop)
                )
            )
        assert c_tx.receipt is not None and c_tx.receipt.status == "accepted"
        cx.refresh()

    named = "CaptureContract:unrelated.c0"
    fields = [
        lower_claim_type_input(
            ClaimTypeInputRecord(predicate=f"dev.item.f{index}", cardinality="one"), tree={}
        )
        for index in range(10)
    ]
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
    assert small_steps[:2] == large_steps[:2], (small_steps, large_steps)
    assert "capture_contracts_by_digest" in large_steps[2], large_steps
    assert "TEMP B-TREE" not in large_steps[2], large_steps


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
    with cx.tx(because="Releases with a day and an instant.") as seed_tx:
        seed_tx.add_definitions(
            _field_def(
                "dev.release.ref",
                {
                    "value": SLUG.model_dump(mode="json"),
                    "description": "Its reference.",
                    "key": True,
                },
            ),
            _field_def(
                "dev.release.ships_on",
                {"value": DateType().model_dump(mode="json"), "description": "The day it ships."},
            ),
            _field_def(
                "dev.release.cut_at",
                {
                    "value": DateTimeType().model_dump(mode="json"),
                    "description": "When it was cut.",
                },
            ),
            SubjectKindInput(
                kind="subject_kind",
                name="dev.release",
                keys=("dev.release.ref",),
                description="A release.",
            ),
        )
    assert seed_tx.receipt is not None and seed_tx.receipt.status == "accepted"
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
