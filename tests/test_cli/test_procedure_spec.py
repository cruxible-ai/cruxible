"""Procedure text reads retain the complete authored form."""

from types import SimpleNamespace

from cruxible_client.contracts.get_reads import GetProcedureCard
from cruxible_client.contracts.procedures.authored import GuardStep, ProjectStep
from cruxible_core.cli.commands.playbill import _emit_get_text
from tests.support.procedures import procedure_spec


def test_procedure_get_text_keeps_every_authored_step(capsys):
    literal = "x" * 320
    spec = procedure_spec(
        procedure="readable",
        input={},
        returns={"from": "last"},
        steps=[
            ProjectStep(project="first", fields={"value": literal}),
            GuardStep(
                guard={
                    "op": "ne",
                    "left": {"$ref": "step", "step": "first", "path": ["value"]},
                    "right": {"literal": ""},
                },
                else_={"halt": "empty"},
            ),
            ProjectStep(
                project="last",
                fields={"value": {"$ref": "step", "step": "first", "path": ["value"]}},
            ),
        ],
    )
    card = GetProcedureCard(procedure="readable", inputs={}, runnable="direct", authored=spec)
    _emit_get_text(SimpleNamespace(card=card, kind="procedure", evidence=None, backlinks=None))
    shown = capsys.readouterr().out
    assert literal in shown
    assert '"project": "first"' in shown
    assert '"project": "last"' in shown
    # Review rendering: every typed reference reads as its concise $... text.
    assert '"value": "$steps.first.value"' in shown
    assert '"left": "$steps.first.value"' in shown
    assert '"$ref"' not in shown
    assert '"halt": "empty"' in shown
    assert '"from": "last"' in shown


def test_procedure_run_accepts_explicit_slot_bindings(tmp_path):
    from cruxible_core.cli.commands.playbill import run_procedure

    input_file = tmp_path / "input.json"
    input_file.write_text("{}")
    with run_procedure.make_context(
        "run", ["test.slotted", str(input_file), "--bind", "compute=test-provider/build"]
    ) as context:
        assert context.params["bind_values"] == ("compute=test-provider/build",)


def test_procedure_run_accepts_inline_json_file_and_stdin(monkeypatch, tmp_path):
    from click.testing import CliRunner

    from cruxible_core.cli.main import cli

    seen: list[dict[str, object]] = []

    class StubRunResult:
        status = "succeeded"
        run_id = "RUN-1"
        receipt_digest = None
        source_observations = ()
        output = {"ok": True}

        def model_dump(self, *, mode: str = "json") -> dict[str, object]:
            return {"status": self.status, "run_id": self.run_id}

    class StubClient:
        def run_procedure(self, _instance_id: str, name: str, **kwargs: object) -> StubRunResult:
            seen.append({"name": name, **kwargs})
            return StubRunResult()

    monkeypatch.setattr("cruxible_core.cli.commands._common._get_client", lambda: StubClient())
    base = [
        "--server-url",
        "https://example.invalid",
        "--instance-id",
        "inst_test",
        "procedure",
        "run",
    ]
    runner = CliRunner()

    # Empty inline JSON object works without creating a file.
    empty = runner.invoke(cli, [*base, "demo.proc", "{}", "--json"])
    assert empty.exit_code == 0, empty.output
    assert seen[-1]["input"] == {}

    # Whitespace-padded inline JSON object and inline --parameters work.
    padded = runner.invoke(
        cli,
        [
            *base,
            "demo.proc",
            '  {"x": 1, "label": "ok"}  ',
            "--parameters",
            '{"threshold": 5}',
            "--json",
        ],
    )
    assert padded.exit_code == 0, padded.output
    assert seen[-1]["input"] == {"x": 1, "label": "ok"}
    assert seen[-1]["parameters"] == {"threshold": 5}

    # Long (>255 byte) inline JSON does not raise ENAMETOOLONG on Path.exists().
    long_val = "z" * 300
    long_res = runner.invoke(cli, [*base, "demo.proc", f'{{"payload": "{long_val}"}}', "--json"])
    assert long_res.exit_code == 0, long_res.output
    assert seen[-1]["input"] == {"payload": long_val}

    # Existing file path and stdin '-' continue to work.
    input_file = tmp_path / "input.json"
    input_file.write_text('{"from": "file"}', encoding="utf-8")
    from_file = runner.invoke(cli, [*base, "demo.proc", str(input_file), "--json"])
    assert from_file.exit_code == 0, from_file.output
    assert seen[-1]["input"] == {"from": "file"}

    from_stdin = runner.invoke(cli, [*base, "demo.proc", "-", "--json"], input='{"from": "stdin"}')
    assert from_stdin.exit_code == 0, from_stdin.output
    assert seen[-1]["input"] == {"from": "stdin"}

    # Invalid inline JSON fails cleanly with a Click usage error.
    bad_json = runner.invoke(cli, [*base, "demo.proc", "{not-json"])
    assert bad_json.exit_code == 2
    assert "not valid JSON" in bad_json.output
