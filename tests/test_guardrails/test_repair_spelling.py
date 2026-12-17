"""Every served repair is printed in the spelling of the client that shows it.

The CLI line parses against the live command, the MCP call names the tool's own
arguments, and the SDK call is Python naming a ``Cruxible`` method. Every
operation id a producer emits renders on every client: in its own spelling, or
as another client's form that says which client has it.
"""

from __future__ import annotations

import re
from pathlib import Path

import click
import pytest

from cruxible_client.contracts.repair_spelling import (
    REPAIR_SPELLINGS,
    RepairSpelling,
    render_repair,
)
from cruxible_client.contracts.repairs import RepairOperation
from cruxible_core.cli.main import cli

_ROOT = Path(__file__).resolve().parents[2]

#: ``operation=`` literals that name no served repair: consumption records,
#: changeset rationales, refusal-index actions and next's hand-edit marker.
_NOT_REPAIR_OPERATIONS = frozenset(
    {
        "get",
        "hand_edit",
        "preview",
        "playbill_authoring_submit",
        "playbill.claim.get",
        "playbill.procedure.run.resolve",
        "playbill.query.run",
    }
)


def _sample(spelling: RepairSpelling, *, dry_run: bool) -> dict[str, object]:
    keys = {*spelling.cli_args, *spelling.cli_flags, *spelling.mcp_args, *spelling.required}
    values: dict[str, object] = {key: f"sample-{key}" for key in keys}
    if "dry_run" in values:
        values["dry_run"] = dry_run
    for key in ("replace", "auth", "all", "clear_claims"):
        if key in values:
            values[key] = True
    return values


def _command(path: str) -> click.Command:
    ctx = click.Context(cli)
    command: click.Command = cli
    for name in path.split():
        assert isinstance(command, click.Group), path
        found = command.get_command(ctx, name)
        assert found is not None, f"no CLI command `cruxible {path}`"
        command, ctx = found, click.Context(found, parent=ctx)
    return command


def _produced_operations() -> set[str]:
    pattern = re.compile(r'operation="([a-z_.-]+)"')
    found: set[str] = set()
    from tests.test_guardrails.test_repair_surfaces import UNSERVED_SOURCES

    for root in (_ROOT / "src", _ROOT / "packages" / "cruxible-client" / "src"):
        for path in root.rglob("*.py"):
            if path.relative_to(_ROOT).as_posix() in UNSERVED_SOURCES:
                continue
            found.update(pattern.findall(path.read_text(encoding="utf-8")))
    return found - _NOT_REPAIR_OPERATIONS


def test_every_produced_operation_renders_on_every_client() -> None:
    """No client prints a bare operation id and its JSON arguments."""

    produced = _produced_operations()
    assert "cruxible.proposal.readmit" in produced
    for operation in sorted(produced):
        spelling = REPAIR_SPELLINGS.get(operation)
        previews = spelling is not None and "dry_run" in {*spelling.cli_flags, *spelling.mcp_args}
        # A preview of an operation that has none has no form anywhere, by design.
        cases = ({}, {"dry_run": False}, *(({"dry_run": True},) if previews else ()))
        for arguments in cases:
            for surface in ("cli", "mcp", "sdk"):
                line = render_repair(
                    RepairOperation(operation=operation, arguments=arguments),
                    surface=surface,  # type: ignore[arg-type]
                )
                assert not line.startswith(operation), (operation, surface, line)


def test_a_form_another_client_has_says_which_client() -> None:
    mint = RepairOperation(
        operation="credential.mint",
        arguments={"principal_id": "agent", "permission_mode": "read_only"},
    )

    cli_line = "cruxible credential mint --principal-id agent --mode read_only"
    assert render_repair(mint, surface="cli") == cli_line
    assert render_repair(mint, surface="mcp") == (
        f"{cli_line}  (on the CLI; the MCP has no form for credential.mint)"
    )


def test_repair_spellings_name_only_registered_mcp_tools() -> None:
    """Zero dangling MCP tool names in REPAIR_SPELLINGS after pruning the MCP surface."""

    from cruxible_core.runtime.permissions import TOOL_PERMISSIONS

    dangling = {
        operation: spelling.mcp
        for operation, spelling in REPAIR_SPELLINGS.items()
        if spelling.mcp is not None and spelling.mcp not in TOOL_PERMISSIONS
    }
    assert dangling == {}


def test_one_repair_in_each_spelling() -> None:
    readmit = RepairOperation(
        operation="cruxible.proposal.readmit", arguments={"proposal_id": "PRP-1", "dry_run": True}
    )

    assert render_repair(readmit, surface="cli") == "cruxible proposal readmit PRP-1 --dry-run"
    assert render_repair(readmit, surface="mcp") == (
        "cruxible proposal readmit PRP-1 --dry-run  "
        "(on the CLI; the MCP has no form for cruxible.proposal.readmit)"
    )
    assert render_repair(readmit, surface="sdk") == 'cx.proposal("PRP-1").readmit(dry_run=True)'
    withdraw = RepairOperation(
        operation="cruxible.proposal.withdraw",
        arguments={"proposal_id": "PRP-1", "reason": "Superseded.", "dry_run": True},
    )
    assert render_repair(withdraw, surface="mcp") == (
        'cruxible_proposal_withdraw(dry_run=true, proposal_id="PRP-1", reason="Superseded.")'
    )
    # Context the producer carries for the reader is not an operand.
    orient = RepairOperation(
        operation="cruxible.orient",
        arguments={"section": "principals", "revoked_principal_id": "ops2"},
    )
    assert render_repair(orient, surface="cli") == "cruxible orient --section principals"
    # Removed MCP tools cleanly fall back to the CLI spelling.
    repin = RepairOperation(
        operation="cruxible.block.repin", arguments={"source_id": "status", "block_id": "tiers"}
    )
    assert render_repair(repin, surface="mcp") == (
        "cruxible block repin status tiers  "
        "(on the CLI; the MCP has no form for cruxible.block.repin)"
    )


def test_each_client_prints_a_refusal_repair_in_its_own_spelling() -> None:
    """The SDK as a traceback note, MCP in the tool failure, the CLI as a command."""

    from cruxible_client.errors import ErrorResponse, response_to_error
    from cruxible_core.mcp.server import ToolError, _tool_failure_message

    repair = RepairOperation(
        operation="cruxible.line.enable", arguments={"line": "security.kev-triage"}
    )
    exc = response_to_error(
        409,
        ErrorResponse(
            error_type="CoreError",
            message="cruxible.line.not_enabled: the Line is not enabled",
            error_code="cruxible.line.not_enabled",
            repair=repair,
        ),
    )
    assert exc.__notes__ == ['Repair: cx.line("security.kev-triage").enable()']
    assert "Repair" not in str(exc)

    failure = ToolError(str(exc))
    failure.__cause__ = exc
    assert _tool_failure_message("cruxible_write", failure).endswith(
        " Repair: cruxible line enable security.kev-triage  "
        "(on the CLI; the MCP has no form for cruxible.line.enable)"
    )

    review_repair = RepairOperation(
        operation="cruxible.proposal.review", arguments={"proposal_id": "PRP-1"}
    )
    review_exc = response_to_error(
        409,
        ErrorResponse(
            error_type="CoreError",
            message="cruxible.approval.reviewed_candidate_changed: review again",
            error_code="cruxible.approval.reviewed_candidate_changed",
            repair=review_repair,
        ),
    )
    review_failure = ToolError(str(review_exc))
    review_failure.__cause__ = review_exc
    assert _tool_failure_message("cruxible_proposal_approve", review_failure).endswith(
        ' Repair: cruxible_proposal_review(proposal_id="PRP-1")'
    )


# -- round 2: placeholders fail closed, controls survive, SDK preflight -----------------


def _all_operations() -> list[str]:
    from cruxible_client.contracts.repairs import REPAIR_COMMAND_PATHS

    return sorted(set(REPAIR_SPELLINGS) | set(REPAIR_COMMAND_PATHS) | _produced_operations())


def _emitted_placeholders() -> set[str]:
    """Every placeholder the renderer emits for an operand a repair does not carry."""

    from cruxible_client.contracts.placeholders import PLACEHOLDER_PATTERN

    found: set[str] = set()
    for operation in _all_operations():
        for arguments in ({}, {"dry_run": True}):
            for surface in ("cli", "mcp", "sdk"):
                line = render_repair(
                    RepairOperation(operation=operation, arguments=arguments),
                    surface=surface,  # type: ignore[arg-type]
                )
                found.update(PLACEHOLDER_PATTERN.findall(line))
    return found


def test_every_placeholder_is_one_refused_form_and_the_cli_quotes_it() -> None:
    """A placeholder never reads as a value: <NAME>, quoted on the CLI so the shell passes it."""

    emitted = _emitted_placeholders()
    assert {"<TEXT>", "<SIGNER_ID>", "<PROPOSAL_ID>", "<CREDENTIAL_ID>", "<KIT>"} <= emitted
    for operation in _all_operations():
        line = render_repair(RepairOperation(operation=operation), surface="cli")
        for token in line.split():
            if "<" in token and not token.startswith("'<") and token != "<<<":
                raise AssertionError(f"{operation}: unquoted placeholder in {line!r}")


@pytest.mark.parametrize(
    "model_path,field",
    [
        ("cruxible_client.contracts.write:WriteRequest", "because"),
        ("cruxible_client.contracts.capture_erasure:CaptureEraseRequest", "because"),
        ("cruxible_client.contracts.line_inbox:InboxDismissRequest", "reason"),
        ("cruxible_core.server.playbill_request_models:ProposalRejectRequest", "reason"),
        ("cruxible_core.server.playbill_request_models:ProposalWithdrawRequest", "reason"),
        ("cruxible_core.server.playbill_request_models:InstanceDecommissionRequest", "reason"),
    ],
)
def test_a_placeholder_reason_is_refused_where_the_reason_is_read(
    model_path: str, field: str
) -> None:
    """Review round 2, finding 2: `because="<TEXT>"` once wrote a Claim; now it refuses."""

    import importlib

    from pydantic import ValidationError

    module, name = model_path.split(":")
    model = getattr(importlib.import_module(module), name)
    errors: list[str] = []
    for text in ("<TEXT>", "<REASON>"):
        try:
            model.model_validate({field: text})
        except ValidationError as exc:
            errors.extend(str(item["msg"]) for item in exc.errors() if item["loc"][:1] == (field,))
        else:  # pragma: no cover - decisive guard
            raise AssertionError(f"{name}.{field} accepted {text!r}")
    assert errors and all("placeholder" in message for message in errors), errors
    # Ordinary text, including text that mentions a placeholder, still passes the field.
    for text in ("Reviewer confirmed the fix.", "replace <TEXT> later", " <TEXT> ", "<HTML>"):
        try:
            model.model_validate({field: text})
        except ValidationError as exc:
            assert not any(
                item["loc"][:1] == (field,) and "placeholder" in str(item["msg"])
                for item in exc.errors()
            ), exc


def test_identifier_placeholders_fail_their_own_formats() -> None:
    """The rest refuse by format, lookup or file read; none reads as a valid operand."""

    from pydantic import ValidationError

    from cruxible_client.contracts.predictions import SettleRequest
    from cruxible_client.contracts.principals import is_canonical_principal_id
    from cruxible_client.contracts.write import WriteRequest

    with pytest.raises(ValidationError):
        SettleRequest(observation="<CLAIM_ID>")
    with pytest.raises(ValidationError):
        WriteRequest.model_validate(
            {"because": "a real reason", "changes": [{"op": "retire", "target": "<CLAIM_ID>"}]}
        )
    for principal in ("<SIGNER_ID>", "<PRINCIPAL_ID>"):
        assert not is_canonical_principal_id(principal)
    assert not Path("<DIR>").exists() and not Path("<KIT>").exists()


def test_a_suggested_write_run_unchanged_refuses_before_it_is_sent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The CLI line next prints for a retire, run as printed, never reaches the daemon."""

    import shlex as _shlex

    from click.testing import CliRunner

    claim = "CLM-" + "1" * 32
    line = render_repair(
        RepairOperation(operation="cruxible.claim.retire", arguments={"claim_id": claim}),
        surface="cli",
    )
    assert line == f"cruxible retire {claim} --because '<TEXT>'"

    class Unreachable:
        def __getattr__(self, name: str) -> object:
            raise AssertionError(f"the placeholder write reached the client ({name})")

    monkeypatch.setattr("cruxible_core.cli.commands._common._get_client", lambda: Unreachable())
    result = CliRunner().invoke(
        cli,
        ["--server-url", "https://x.invalid", "--instance-id", "inst", *_shlex.split(line)[1:]],
    )
    assert result.exit_code != 0
    assert "placeholder" in result.output


def test_a_composed_repair_keeps_every_control_it_carries() -> None:
    repin = RepairOperation(
        operation="cruxible.block.repin",
        arguments={
            "source_id": "status",
            "block_id": "tiers",
            "dry_run": True,
            "clear_claims": True,
        },
    )
    assert render_repair(repin, surface="cli") == (
        "cruxible block repin status tiers --clear-claims --dry-run"
    )
    assert render_repair(repin, surface="mcp") == (
        "cruxible block repin status tiers --clear-claims --dry-run  "
        "(on the CLI; the MCP has no form for cruxible.block.repin)"
    )
    assert render_repair(repin, surface="sdk") == (
        'cx.block.repin("status", "tiers", claims=[], dry_run=True)'
    )
    # Without controls, the composer's line is unchanged.
    plain = RepairOperation(
        operation="cruxible.block.repin", arguments={"source_id": "status", "block_id": "tiers"}
    )
    assert render_repair(plain, surface="cli") == "cruxible block repin status tiers"


def test_next_rows_built_by_the_previous_derivation_are_rebuilt() -> None:
    """Review round 2, finding 4: the rows' commands changed, so the stored state rebuilds.

    The format is part of the schema text; a state built at 15 holds rows whose
    repairs lack their because operand and quoted placeholders.
    """

    from cruxible_core.consumers.next import facts

    # At least the rebuild that changed the rows' commands (16; 17 moved freshness).
    assert facts.FORMAT >= 16
    assert f"CHECK(v={facts.FORMAT})" in "".join(facts._SCHEMA)


def test_example_only_write_repairs_emit_commands_on_all_three_surfaces() -> None:
    """W2A R1 #5: example-only cruxible.write repairs compose usable next commands everywhere."""

    import json

    from pydantic import TypeAdapter

    from cruxible_client.contracts.repair_spelling import (
        _EXAMPLE_TO_DEFINITION_KIND,
        _mcp_example_definition,
        next_repair_command,
    )
    from cruxible_client.contracts.write import WriteDefinitionInput

    adapter: TypeAdapter[object] = TypeAdapter(WriteDefinitionInput)
    for example, extra in (
        ("line", {}),
        ("trigger", {}),
        ("subject-kind", {}),
        ("procedure-mandate", {}),
        ("claim-revision", {"claim_id": "CLM-" + "a" * 32}),
    ):
        args = {"example": example, **extra}
        cli_cmd = next_repair_command("cruxible.write", arguments=args, surface="cli")
        mcp_cmd = next_repair_command("cruxible.write", arguments=args, surface="mcp")
        sdk_cmd = next_repair_command("cruxible.write", arguments=args, surface="sdk")
        assert cli_cmd == "cruxible write --example", (example, cli_cmd)
        assert mcp_cmd is not None and mcp_cmd.startswith("cruxible_write("), (example, mcp_cmd)
        assert "<TEXT>" in mcp_cmd, (example, mcp_cmd)
        assert sdk_cmd is not None and "authoring_example(" in sdk_cmd, (example, sdk_cmd)
        # W2A R2 #1: validate the actual MCP definitions payload against WriteDefinitionInput.
        prefix = "cruxible_write(definitions="
        assert mcp_cmd.startswith(prefix), (example, mcp_cmd)
        defs_json = mcp_cmd.removeprefix(prefix).rsplit(", because=", 1)[0]
        parsed_defs = json.loads(defs_json)
        assert isinstance(parsed_defs, list) and len(parsed_defs) == 1
        adapter.validate_python(parsed_defs[0])

    # Every registered example kind produces a schema-valid WriteDefinitionInput.
    for example_name in _EXAMPLE_TO_DEFINITION_KIND:
        adapter.validate_python(_mcp_example_definition(example_name, {}))


def test_sdk_create_repair_uses_valid_put_raw_create_key() -> None:
    """W2A R1 #5: _sdk_create_repair emits create_key= (not key=) matching Tx.put_raw."""

    from cruxible_client.authoring.tx import Tx
    from cruxible_client.contracts.write import CreateChange
    from cruxible_core.service.authoring.write_verbs import _sdk_create_repair

    rendered = _sdk_create_repair("dev.item", ("dev.item.slug",), "dev.item/abc")
    assert 'tx.put_raw("dev.item", create_key={"slug": <value>})' in rendered
    assert ", key={" not in rendered

    # Calling Tx.put_raw with the exact rendered keyword produces a valid CreateChange.
    tx = Tx(None, because="test")  # type: ignore[arg-type]
    tx._resolve_existing_subject_id = lambda *_a, **_kw: None  # type: ignore[method-assign]
    tx.put_raw("dev.item", create_key={"slug": "abc"})
    assert len(tx._changes) == 1
    assert isinstance(tx._changes[0], CreateChange)


def test_block_repin_next_repair_preserves_clear_claims_on_cli_and_mcp_fallback() -> None:
    """W3A-2 R2 #3: block.repin next repair keeps --clear-claims on CLI and MCP fallback."""

    from cruxible_client.contracts.repair_spelling import next_repair_command

    args = {"source_id": "docs.guide", "block_id": "summary", "clear_claims": True}
    cli_cmd = next_repair_command("cruxible.block.repin", arguments=args, surface="cli")
    mcp_cmd = next_repair_command("cruxible.block.repin", arguments=args, surface="mcp")
    assert cli_cmd == "cruxible block repin docs.guide summary --clear-claims"
    assert mcp_cmd == (
        "cruxible block repin docs.guide summary --clear-claims  "
        "(on the CLI; the MCP has no form for cruxible.block.repin)"
    )
