"""F3.4 CLI parity, compact readmit JSON, protected paths, and explicit repair hints."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner
from pydantic import TypeAdapter

from cruxible_client import contracts
from cruxible_client.authoring.doc_writes import write_workspace
from cruxible_client.authoring.examples import (
    AUTHORING_EXAMPLE_NAMES,
    authoring_example,
)
from cruxible_client.authoring.files import FileCatalogEditError, WorkspaceCatalog
from cruxible_client.authoring.inputs import (
    AuthoringInput,
    CapabilityInput,
    CaptureContractInput,
    ChangeSetInput,
    ContractInput,
    ProcedureMandateInput,
    lower_authoring_input,
)
from cruxible_client.authoring.section_read import SectionReadError, read_section
from cruxible_client.authoring.source_file import (
    SourceFileError,
    source_add_for,
    source_ingest_for,
)
from cruxible_client.contracts.errors import WriteRefusalError
from cruxible_client.contracts.write import (
    AppendSection,
    FileEvidence,
    SectionEvidence,
    SetChange,
    SnapshotEvidence,
    WriteRequest,
)
from cruxible_core.cli.main import cli
from cruxible_core.mcp import handlers

COORDINATE = contracts.AcceptedCoordinate(
    git_oid="1" * 40,
    semantic_root="sha256:" + "2" * 64,
    generation_root="sha256:" + "3" * 64,
    compiler_digest="sha256:" + "4" * 64,
)
SOURCE_ID = "sha256:" + "11" * 32
NEW_ID = "sha256:" + "22" * 32
OPERATION = "sha256:" + "33" * 32
CANDIDATE_DIGEST = "sha256:" + "44" * 32
BASE = ["--server-url", "https://playbill.invalid", "--instance-id", "inst_test"]


def test_change_set_input_accepts_capture_contract_wrapped_and_flat() -> None:
    adapter: TypeAdapter[AuthoringInput] = TypeAdapter(AuthoringInput)

    wrapped = adapter.validate_python(
        {
            "kind": "change_set",
            "rationale": "Declare capture contract via wrapped form.",
            "members": [
                {
                    "kind": "capture_contract",
                    "capture_contract": {
                        "name": "project.feed",
                        "shape": "http_response",
                        "grade": "observed",
                        "retention": "P30D",
                    },
                }
            ],
        }
    )
    assert isinstance(wrapped, ChangeSetInput)
    assert len(wrapped.members) == 1
    assert isinstance(wrapped.members[0], CaptureContractInput)
    lowered_wrapped = lower_authoring_input(wrapped)
    assert lowered_wrapped.tag == "playbill-change-set-authoring-payload-v1"
    assert lowered_wrapped.members[0].tag == "playbill-capture-contract-authoring-payload-v1"

    flat = adapter.validate_python(
        {
            "kind": "change_set",
            "rationale": "Declare capture contract via flat form.",
            "members": [
                {
                    "kind": "capture_contract",
                    "name": "project.feed-flat",
                    "shape": "http_response",
                    "grade": "observed",
                }
            ],
        }
    )
    assert isinstance(flat, ChangeSetInput)
    assert isinstance(flat.members[0], CaptureContractInput)
    lowered_flat = lower_authoring_input(flat)
    assert lowered_flat.tag == "playbill-change-set-authoring-payload-v1"
    assert lowered_flat.members[0].tag == "playbill-capture-contract-authoring-payload-v1"


@pytest.mark.parametrize(
    ("arg", "expected_cls", "expected_kind", "expected_tag"),
    [
        (
            "capability",
            CapabilityInput,
            "capability",
            "cruxible-capability-authoring-payload-v1",
        ),
        (
            "procedure_mandate",
            ProcedureMandateInput,
            "procedure_mandate",
            "cruxible-procedure-mandate-authoring-payload-v3",
        ),
        (
            "procedure-mandate",
            ProcedureMandateInput,
            "procedure_mandate",
            "cruxible-procedure-mandate-authoring-payload-v3",
        ),
        (
            "capture_contract",
            CaptureContractInput,
            "capture_contract",
            "playbill-capture-contract-authoring-payload-v1",
        ),
        (
            "capture-contract",
            CaptureContractInput,
            "capture_contract",
            "playbill-capture-contract-authoring-payload-v1",
        ),
        ("contract", ContractInput, "contract", "cruxible-contract-authoring-payload-v1"),
        ("subject_kind", ChangeSetInput, "change_set", "playbill-change-set-authoring-payload-v1"),
    ],
)
def test_authoring_example_cli_supports_capability_and_snake_case_names(
    arg: str, expected_cls: type[Any], expected_kind: str, expected_tag: str
) -> None:
    adapter: TypeAdapter[AuthoringInput] = TypeAdapter(AuthoringInput)
    result = CliRunner().invoke(cli, ["authoring", "example", arg])
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert data["kind"] == expected_kind
    if arg == "capability":
        assert "in" in data
        assert "in_" not in data
    parsed = adapter.validate_python(data)
    assert isinstance(parsed, expected_cls)
    lowered = lower_authoring_input(parsed)
    assert lowered.tag == expected_tag


def test_authoring_example_list_and_mcp_parity() -> None:
    listed = CliRunner().invoke(cli, ["authoring", "example"])
    assert listed.exit_code == 0, listed.output
    assert tuple(listed.stdout.split()) == AUTHORING_EXAMPLE_NAMES
    assert "capability" in AUTHORING_EXAMPLE_NAMES
    assert "capture-contract" in AUTHORING_EXAMPLE_NAMES
    assert "contract" in AUTHORING_EXAMPLE_NAMES

    cap = handlers.handle_playbill_authoring_example("capability")
    assert cap.name == "capability"
    assert cap.payload == authoring_example("capability")
    assert "in" in cap.payload.model_dump(mode="json")

    mandate = handlers.handle_playbill_authoring_example(
        "procedure_mandate"  # type: ignore[arg-type]
    )
    assert mandate.name == "procedure-mandate"
    assert mandate.payload == authoring_example("procedure-mandate")


def test_proposal_readmit_json_is_compact_by_default_and_full_with_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    huge_members = [{"path": f"claims/c-{idx:03d}.json", "blob": "x" * 1000} for idx in range(70)]
    wire = contracts.ProposalReadmitResult(
        tag="playbill-proposal-readmit-result-v1",
        status="readmitted",
        source_proposal_id=SOURCE_ID,
        operation_digest=OPERATION,
        proposal=contracts.ProposalInspection(
            status="admitted",
            proposal={
                "admission": {
                    "proposal_id": NEW_ID,
                    "target_ref": "refs/proposals/operator/readmitted",
                },
                "evaluation": {
                    "verdict": "candidate",
                    "candidate_digest": CANDIDATE_DIGEST,
                },
                "candidate": {
                    "candidate_digest": CANDIDATE_DIGEST,
                    "members": huge_members,
                },
            },
            accepted_coordinate=COORDINATE,
        ),
    )

    class StubClient:
        def resolve_proposal_selector(self, _instance_id: str, selector: str) -> Any:
            return contracts.ProposalSelectorResult(selector=selector, proposal_id=SOURCE_ID)

        def readmit_proposal(self, _instance_id: str, _proposal_id: str, **_control: Any) -> Any:
            return wire

    monkeypatch.setattr("cruxible_core.cli.commands._common._get_client", lambda: StubClient())

    compact = CliRunner().invoke(cli, [*BASE, "proposal", "readmit", SOURCE_ID, "--json"])
    assert compact.exit_code == 0, compact.output
    assert len(compact.stdout.encode("utf-8")) < 2048
    compact_data = json.loads(compact.stdout)
    assert compact_data["tag"] == "playbill-proposal-readmit-result-v1"
    assert compact_data["status"] == "readmitted"
    assert compact_data["proposal_status"] == "admitted"
    assert compact_data["source_proposal_id"] == SOURCE_ID
    assert compact_data["proposal_id"] == NEW_ID
    assert compact_data["verdict"] == "candidate"
    assert compact_data["candidate_digest"] == CANDIDATE_DIGEST
    assert compact_data["member_count"] == 70
    assert "candidate" not in compact_data
    assert "proposal" not in compact_data

    full = CliRunner().invoke(cli, [*BASE, "proposal", "readmit", SOURCE_ID, "--json", "--full"])
    assert full.exit_code == 0, full.output
    assert len(full.stdout.encode("utf-8")) > 60_000
    assert json.loads(full.stdout) == wire.model_dump(mode="json")

    human = CliRunner().invoke(cli, [*BASE, "proposal", "readmit", SOURCE_ID])
    assert human.exit_code == 0, human.output
    assert f"candidate  {NEW_ID[7:19]}  from {SOURCE_ID[7:19]}" in human.stdout


def test_proposal_readmit_compact_json_keeps_refusal_diagnostics(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wire = contracts.ProposalReadmitResult(
        tag="playbill-proposal-readmit-result-v1",
        status="readmitted",
        source_proposal_id=SOURCE_ID,
        operation_digest=OPERATION,
        proposal=contracts.ProposalInspection(
            status="would_block",
            proposal={
                "admission": {},
                "evaluation": {
                    "verdict": "refused",
                    "diagnostics": [
                        {
                            "code": "cruxible.change_set.incomplete_closure",
                            "message": "missing dependent Line",
                            "extra_blob": "y" * 5000,
                        }
                    ],
                },
                "candidate": {"members": [{"blob": "z" * 20_000}]},
            },
            accepted_coordinate=COORDINATE,
        ),
    )

    class StubClient:
        def resolve_proposal_selector(self, _instance_id: str, selector: str) -> Any:
            return contracts.ProposalSelectorResult(selector=selector, proposal_id=SOURCE_ID)

        def readmit_proposal(self, _instance_id: str, _proposal_id: str, **_control: Any) -> Any:
            return wire

    monkeypatch.setattr("cruxible_core.cli.commands._common._get_client", lambda: StubClient())

    result = CliRunner().invoke(
        cli, [*BASE, "proposal", "readmit", SOURCE_ID, "--dry-run", "--json"]
    )
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert data["proposal_status"] == "would_block"
    assert data["verdict"] == "refused"
    assert data["diagnostics"] == [
        {
            "code": "cruxible.change_set.incomplete_closure",
            "message": "missing dependent Line",
        }
    ]
    assert len(result.stdout.encode("utf-8")) < 2048


def test_protected_cruxible_paths_return_typed_refusals_never_value_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "ws"
    (workspace / ".cruxible").mkdir(parents=True)
    protected = workspace / ".cruxible" / "vocabulary.yaml"
    protected.write_text("schema_version: 1\n", encoding="utf-8")
    (workspace / "docs").mkdir()
    (workspace / "docs" / "ok.md").write_text("# OK\n", encoding="utf-8")

    # 1. SDK/helper source_add_for and source_ingest_for raise typed SourceFileError.
    with pytest.raises(SourceFileError) as add_exc:
        source_add_for(
            object(),  # type: ignore[arg-type]
            "inst_test",
            workspace=workspace,
            file_path=".cruxible/vocabulary.yaml",
        )
    assert add_exc.value.error_code == "cruxible.doc.protected_path"

    with pytest.raises(SourceFileError) as ingest_exc:
        source_ingest_for(
            object(),  # type: ignore[arg-type]
            "inst_test",
            file_path=Path(".cruxible/vocabulary.yaml"),
        )
    assert ingest_exc.value.error_code == "cruxible.doc.protected_path"

    # 2. CLI source add (single & batch) and source ingest refuse cleanly with exit 1.
    monkeypatch.setattr("cruxible_core.cli.commands._common._get_client", lambda: object())
    for argv in (
        [*BASE, "source", "add", "--workspace-root", str(workspace), ".cruxible/vocabulary.yaml"],
        [
            *BASE,
            "source",
            "add",
            "--workspace-root",
            str(workspace),
            ".cruxible/vocabulary.yaml",
            "docs/ok.md",
        ],
        [*BASE, "source", "ingest", ".cruxible/vocabulary.yaml"],
    ):
        res = CliRunner().invoke(cli, argv)
        assert res.exit_code == 1, (argv, res.output)
        assert res.exception is None or isinstance(res.exception, SystemExit)
        assert "cruxible.doc.protected_path" in res.stderr
        assert "ValueError" not in res.stderr

    # 3. Section read raises typed SectionReadError.
    with pytest.raises(SectionReadError) as sec_exc:
        read_section(workspace, ".cruxible/vocabulary.yaml#Heading")
    assert sec_exc.value.code == "cruxible.doc.protected_path"

    # 4. WorkspaceCatalog.add raises typed FileCatalogEditError.
    with pytest.raises(FileCatalogEditError) as cat_exc:
        WorkspaceCatalog(workspace).add(".cruxible/vocabulary.yaml")
    assert cat_exc.value.reason == "protected_path"

    # 5. Doc writes, FileEvidence, SectionEvidence, and SnapshotEvidence raise WriteRefusalError.
    for req in (
        WriteRequest(
            because="Attempt to write protected doc.",
            docs=(
                AppendSection(
                    op="append",
                    file=".cruxible/notes.md",
                    under=("Notes",),
                    heading="Item",
                    text="Body.",
                ),
            ),
            changes=(),
        ),
        WriteRequest(
            because="Attempt to cite protected file.",
            changes=(
                SetChange(
                    op="set",
                    subject="dev.item/a",
                    field="status",
                    value="open",
                    evidence=FileEvidence(file=".cruxible/vocabulary.yaml", lines=(1, 1)),
                ),
            ),
        ),
        WriteRequest(
            because="Attempt to cite protected section.",
            changes=(
                SetChange(
                    op="set",
                    subject="dev.item/a",
                    field="status",
                    value="open",
                    evidence=SectionEvidence(file=".cruxible/notes.md", section=("Notes",)),
                ),
            ),
        ),
        WriteRequest(
            because="Attempt to snapshot protected file.",
            changes=(
                SetChange(
                    op="set",
                    subject="dev.item/a",
                    field="status",
                    value="open",
                    evidence=SnapshotEvidence(snapshot=".cruxible/vocabulary.yaml"),
                ),
            ),
        ),
    ):
        with pytest.raises(WriteRefusalError) as write_exc:
            write_workspace(
                req,
                workspace=workspace,
                submit=lambda _submitted: (_ for _ in ()).throw(AssertionError("must not submit")),
            )
        assert write_exc.value.error_code == "cruxible.doc.protected_path"


@pytest.mark.parametrize(
    ("argv", "expected_fragments"),
    [
        (
            ["orient", "--section", "automation"],
            (
                "procedures",
                "lines",
                "runbooks",
                "mandates",
                "Repair: cruxible orient --section lines",
            ),
        ),
        (
            ["capture", "read", "sha256:abcd", "--json"],
            ("always outputs JSON", "Repair: cruxible capture read sha256:abcd"),
        ),
        (
            ["kit", "remove", "acme", "--yes", "--json"],
            (
                "--yes cannot be combined with --json",
                "Repair: preview with `cruxible kit remove --json`, "
                "then commit with `--commit --at OID --json`",
            ),
        ),
    ],
    ids=[
        "orient-section-automation",
        "capture-read-json",
        "kit-remove-yes-json",
    ],
)
def test_common_cli_guesses_emit_explicit_repair_hints(
    argv: list[str], expected_fragments: tuple[str, ...]
) -> None:
    result = CliRunner().invoke(cli, argv)
    assert result.exit_code == 2, result.output
    for fragment in expected_fragments:
        assert fragment in result.stderr, (argv, fragment, result.stderr)


def test_direct_commit_yes_is_noop_including_with_json(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A6: --yes is a harmless no-op on direct-commit commands, even with --json."""
    from cruxible_core.cli.commands import playbill as playbill_cli

    called: list[str] = []

    class _DummyModel:
        def model_dump(self, *, mode: str = "json") -> dict[str, object]:
            return {"ok": True, "mode": mode}

    def _fake_server_call(_fn: object, *, command_name: str = "") -> object:
        called.append(command_name)
        return _DummyModel()

    monkeypatch.setattr(playbill_cli, "_server_call", _fake_server_call)
    result = CliRunner().invoke(cli, ["line", "enable", "daily-sync", "--yes", "--json"])
    assert result.exit_code == 0, result.output
    assert called == ["cruxible line enable"]

    # Contradictory --yes --dry-run still fails with UsageError.
    conflict = CliRunner().invoke(
        cli, ["line", "enable", "daily-sync", "--yes", "--dry-run", "--json"]
    )
    assert conflict.exit_code == 2
    assert "drop --dry-run" in conflict.stderr


def test_query_help_mentions_max_limit_and_all() -> None:
    """A6: cruxible query --help states max limit 5000 and --all."""
    result = CliRunner().invoke(cli, ["query", "--help"])
    assert result.exit_code == 0, result.output
    assert "5000" in result.output
    assert "--all" in result.output


def test_principal_list_delegates_to_orient_principals(monkeypatch: pytest.MonkeyPatch) -> None:
    import json

    from cruxible_client.contracts import AcceptedCoordinate
    from cruxible_client.contracts.orient import OrientResult
    from cruxible_client.contracts.types import PrincipalRecord

    seen: list[dict[str, object]] = []

    class StubClient:
        def orient(self, _instance_id: str, **kwargs: object) -> OrientResult:
            seen.append(dict(kwargs))
            return OrientResult.model_validate(
                {
                    "instance": "inst_test",
                    "coordinate": AcceptedCoordinate(
                        git_oid="a" * 40,
                        semantic_root="sha256:" + "1" * 64,
                        generation_root="sha256:" + "2" * 64,
                        compiler_digest="sha256:" + "3" * 64,
                    ).model_dump(mode="json"),
                    "generation": 1,
                    "proposed_at": "2026-11-16T00:00:00Z",
                    "evaluation_time": "2026-11-16T00:00:00Z",
                    "section": "principals",
                    "principals": [
                        PrincipalRecord(
                            principal_id="owner",
                            public_key="ab" * 32,
                            kind="ordinary",
                            status="active",
                        ).model_dump(mode="json")
                    ],
                }
            )

    monkeypatch.setattr("cruxible_core.cli.commands._common._get_client", lambda: StubClient())
    base = ["--server-url", "https://example.invalid", "--instance-id", "inst_test"]
    runner = CliRunner()

    text = runner.invoke(cli, [*base, "principal", "list"])
    assert text.exit_code == 0, text.output
    assert "owner" in text.stdout

    as_json = runner.invoke(cli, [*base, "principal", "list", "--json"])
    assert as_json.exit_code == 0, as_json.output
    payload = json.loads(as_json.stdout)
    assert payload["section"] == "principals"
    assert payload["principals"][0]["principal_id"] == "owner"
    assert [call["section"] for call in seen] == ["principals", "principals"]


def test_source_register_aliases_source_add(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import json

    from cruxible_client.authoring import source_file

    note = tmp_path / "notes.md"
    note.write_text("# Notes\n", encoding="utf-8")
    seen: list[dict[str, object]] = []

    class StubResult:
        status = "accepted"

        def model_dump(self, *, mode: str = "json") -> dict[str, object]:
            return {"status": self.status, "source_id": "notes-doc"}

        def __str__(self) -> str:
            return "accepted notes-doc"

    def fake_add(_client: object, _instance_id: str, **kwargs: object) -> StubResult:
        seen.append(dict(kwargs))
        return StubResult()

    monkeypatch.setattr(source_file, "source_add_for", fake_add)
    monkeypatch.setattr("cruxible_core.cli.commands._common._get_client", lambda: object())

    runner = CliRunner()
    help_out = runner.invoke(cli, ["source", "register", "--help"])
    assert help_out.exit_code == 0, help_out.output
    assert "Register one or more governed workspace Sources" in help_out.output

    res = runner.invoke(
        cli,
        [
            "--server-url",
            "https://example.invalid",
            "--instance-id",
            "inst_test",
            "source",
            "register",
            "--id",
            "notes-doc",
            "--workspace-root",
            str(tmp_path),
            str(note),
            "--json",
        ],
    )
    assert res.exit_code == 0, res.output
    assert json.loads(res.stdout)["source_id"] == "notes-doc"
    assert len(seen) == 1
    assert seen[0]["source_id"] == "notes-doc"
    assert seen[0]["file_path"] == str(note)
