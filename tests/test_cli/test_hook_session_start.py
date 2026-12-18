"""`cruxible hook session-start|install`: coding-agent SessionStart hook.

The end-to-end test runs a real daemon on a Unix socket and the real
``cruxible`` executable in a fresh workspace: a folder with no attached
workspace prints nothing, a clean attached instance prints one orientation line
(or nothing with ``--quiet-when-clean``), and a proposal awaiting the session
principal's review prints the attention summary. The unit tests pin both
shapes, the reasons counted, the timeout and ``hook install``.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from click.testing import CliRunner

from cruxible_core.cli.commands import hook
from cruxible_core.cli.main import cli
from tests.support.short_temporary_root import short_temporary_directory

REPO = Path(__file__).resolve().parents[2]


# -- end to end ------------------------------------------------------------------


@pytest.fixture
def live(tmp_path: Path) -> Iterator[dict[str, Any]]:
    """A real daemon on a short socket path and an environment isolated from the user's."""

    executable = Path(sys.executable).parent / "cruxible"
    if not executable.is_file():
        pytest.skip("needs the cruxible executable to start a daemon")
    scratch = short_temporary_directory("cxh")
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("CRUXIBLE_") and key != "PYTHONPATH"
    }
    env.update(
        {
            "HOME": str(scratch),
            "XDG_CONFIG_HOME": str(scratch / "config"),
            "CRUXIBLE_STATE_ROOT": str(scratch / "s"),
            "CRUXIBLE_CLI_CONTEXT_PATH": str(scratch / "context.json"),
            "PYTHONPATH": os.pathsep.join(
                (str(REPO / "src"), str(REPO / "packages/cruxible-client/src"))
            ),
        }
    )
    socket = scratch / "s" / "run" / "daemon.sock"
    daemon = subprocess.Popen(
        [str(executable), "server", "start", "--socket", str(socket)],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 60
        while not socket.exists():
            assert daemon.poll() is None, daemon.stderr.read() if daemon.stderr else ""
            assert time.monotonic() < deadline, "daemon did not start"
            time.sleep(0.1)
        workspace = scratch / "w"
        workspace.mkdir()
        yield {"env": env, "exe": str(executable), "workspace": workspace, "scratch": scratch}
    finally:
        daemon.terminate()
        try:
            daemon.wait(timeout=20)
        except subprocess.TimeoutExpired:
            daemon.kill()
        shutil.rmtree(scratch, ignore_errors=True)


def _cruxible(
    live: dict[str, Any], *args: str, cwd: Path, **env: str
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [live["exe"], *args],
        cwd=cwd,
        env={**live["env"], **env},
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


def test_session_start_orients_when_clean_and_summarizes_review_work(
    live: dict[str, Any],
) -> None:
    workspace = live["workspace"]
    # Not attached yet: nothing to say, even with a daemon answering.
    bare = _cruxible(live, "hook", "session-start", cwd=workspace)
    assert (bare.returncode, bare.stdout, bare.stderr) == (0, "", "")

    created = _cruxible(live, "init", "--require-independent-approval", cwd=workspace)
    assert created.returncode == 0, created.stdout + created.stderr

    # The owner authored the base-kit proposal: nothing in its queue, so one quiet orientation line.
    clean = _cruxible(live, "hook", "session-start", cwd=workspace)
    assert clean.returncode == 0, clean.stderr
    assert clean.stderr == ""
    clean_lines = clean.stdout.splitlines()
    assert len(clean_lines) == 1
    assert clean_lines[0].startswith("Cruxible attached (inst_")
    assert "queue clean" in clean_lines[0]
    assert "`cruxible orient`" in clean_lines[0]

    # Opt-in silence on a clean queue.
    quiet = _cruxible(live, "hook", "session-start", "--quiet-when-clean", cwd=workspace)
    assert (quiet.returncode, quiet.stdout, quiet.stderr) == (0, "", "")

    # A session acting as the reviewer is told the proposal awaits its review.
    dirty = _cruxible(
        live, "hook", "session-start", cwd=workspace, CRUXIBLE_PRINCIPAL_ID="reviewer"
    )
    assert dirty.returncode == 0, dirty.stderr
    lines = dirty.stdout.splitlines()
    assert 3 <= len(lines) <= 5
    assert lines[0].startswith("Cruxible attention in inst_")
    assert lines[1] == "- 1 proposal awaiting review"
    assert "cruxible next" in lines[-1]

    # A subfolder of the workspace is the same workspace.
    nested = workspace / "src" / "pkg"
    nested.mkdir(parents=True)
    again = _cruxible(live, "hook", "session-start", cwd=nested, CRUXIBLE_PRINCIPAL_ID="reviewer")
    assert again.stdout == dirty.stdout


def test_session_start_is_silent_without_an_answering_daemon(tmp_path: Path) -> None:
    """An attached workspace whose daemon is gone, and a folder that is no workspace."""

    executable = Path(sys.executable).parent / "cruxible"
    if not executable.is_file():
        pytest.skip("needs the cruxible executable")
    workspace = tmp_path / "w"
    (workspace / ".cruxible").mkdir(parents=True)
    (workspace / ".cruxible" / "coverage.json").write_text(
        json.dumps(
            {
                "tag": "playbill-coverage-workspace-config-v2",
                "instance_id": "inst_0123456789abcdef",
                "server_socket": str(tmp_path / "gone.sock"),
                "floor_output": {
                    "format": "playbill-floor-export-v7",
                    "tag": "playbill-floor-output-v1",
                },
            }
        )
    )
    env = {
        **{key: value for key, value in os.environ.items() if not key.startswith("CRUXIBLE_")},
        "HOME": str(tmp_path),
        "XDG_CONFIG_HOME": str(tmp_path / "config"),
        "CRUXIBLE_STATE_ROOT": str(tmp_path / "s"),
        "CRUXIBLE_CLI_CONTEXT_PATH": str(tmp_path / "context.json"),
    }
    for folder in (workspace, tmp_path / "elsewhere"):
        folder.mkdir(exist_ok=True)
        started = time.monotonic()
        result = subprocess.run(
            [str(executable), "hook", "session-start"],
            cwd=folder,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        assert (result.returncode, result.stdout, result.stderr) == (0, "", "")
        assert time.monotonic() - started < 30
    assert not (tmp_path / "s").exists(), "the hook must never start a daemon"


# -- summary shape ----------------------------------------------------------------


def _item(reason: str, **detail: Any) -> SimpleNamespace:
    return SimpleNamespace(reason=reason, detail=detail)


def test_attention_counts_only_the_four_kinds_and_inbox_volume() -> None:
    counts = hook.attention_counts(
        [
            _item("citation_drifted"),
            _item("citation_drifted"),
            _item("claim_dependency_stale"),
            _item("line_inbox_unread", unread=4),
            _item("line_inbox_unread", availability="unavailable"),
            _item("proposal_awaiting_approval"),
            _item("proposal_awaiting_activation"),
            _item("projection_dirty"),
            _item("line_not_enabled"),
        ]
    )
    assert counts == {
        "drifted citations": 2,
        "stale dependencies": 1,
        "unread inbox items": 5,
        "proposals awaiting review": 2,
    }


def test_render_is_none_when_clean_and_three_to_six_lines_otherwise() -> None:
    assert hook.render_attention("inst_x", {}, truncated=False) is None
    one = hook.render_attention("inst_x", {"stale dependencies": 1}, truncated=False)
    assert one == (
        "Cruxible attention in inst_x:\n"
        "- 1 stale dependency\n"
        "Run `cruxible next` for the rows and their repairs before related work."
    )
    every = hook.render_attention(
        "inst_x", {label: 3 for label in hook.ATTENTION_REASONS}, truncated=True
    )
    assert every is not None
    assert every.splitlines()[1:5] == [
        "- 3+ drifted citations",
        "- 3+ stale dependencies",
        "- 3+ unread inbox items",
        "- 3+ proposals awaiting review",
    ]


def test_clean_orientation_formats_populated_declared_and_empty_instances() -> None:
    populated_orient = SimpleNamespace(
        artifacts=SimpleNamespace(claims=SimpleNamespace(accepted=142)),
        kinds=(
            SimpleNamespace(kind="dev.incident", subjects=0),
            SimpleNamespace(kind="dev.batch", subjects=5),
            SimpleNamespace(kind="dev.release", subjects=6),
            SimpleNamespace(kind="biz.metric", subjects=12),
            SimpleNamespace(kind="dev.decision", subjects=40),
            SimpleNamespace(kind="dev.roadmap_item", subjects=70),
            SimpleNamespace(kind="biz.hypothesis", subjects=2),
        ),
        truncated=False,
    )
    orientation = hook.clean_orientation_from_orient(populated_orient)
    line = hook.render_clean_orientation("inst_x", orientation)
    assert "\n" not in line
    assert line == (
        "Cruxible attached (inst_x: 142 claims across "
        "dev.roadmap_item, dev.decision, biz.metric, dev.release, dev.batch +1 more; "
        "queue clean). Check `cruxible orient` or `cruxible query` before decisions or "
        "re-deriving settled facts."
    )

    declared_only = hook.clean_orientation_from_orient(
        SimpleNamespace(
            artifacts=SimpleNamespace(claims=SimpleNamespace(accepted=0)),
            kinds=(
                SimpleNamespace(kind="invariant", subjects=0),
                SimpleNamespace(kind="decision", subjects=0),
            ),
            truncated=False,
        )
    )
    assert hook.render_clean_orientation("inst_x", declared_only) == (
        "Cruxible attached (inst_x: 0 claims; kinds: decision, invariant; queue clean). "
        "Check `cruxible orient` before decisions or re-deriving settled facts."
    )

    empty = hook.clean_orientation_from_orient(
        SimpleNamespace(artifacts=None, kinds=(), truncated=False)
    )
    assert hook.render_clean_orientation("inst_x", empty) == (
        "Cruxible attached (inst_x: 0 claims; queue clean). "
        "Check `cruxible orient` before decisions or re-deriving settled facts."
    )

    one_claim = hook.CleanOrientation(
        claims=1, kinds=("decision",), more_kinds=0, kinds_truncated=True, populated_kinds=True
    )
    assert "1 claim across decision +more; queue clean" in hook.render_clean_orientation(
        "inst_x", one_claim
    )


def test_session_start_prints_the_summary_and_nothing_on_error_or_timeout(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    target = hook.AttentionTarget("inst_x", tmp_path, None, "/nowhere.sock")
    monkeypatch.setattr(hook, "attention_target", lambda cwd: target)
    monkeypatch.setattr(
        hook,
        "read_attention",
        lambda target, *, include_orientation=True: hook.SessionAttention(
            counts={"drifted citations": 2}, truncated=False
        ),
    )
    result = CliRunner().invoke(cli, ["hook", "session-start", "--dir", str(tmp_path)])
    assert result.exit_code == 0
    assert result.output.splitlines()[1] == "- 2 drifted citations"

    seen_include: list[bool] = []

    def clean_read(target: Any, *, include_orientation: bool = True) -> hook.SessionAttention:
        seen_include.append(include_orientation)
        return hook.SessionAttention(
            counts={},
            truncated=False,
            orientation=(
                hook.CleanOrientation(claims=9, kinds=("decision",), populated_kinds=True)
                if include_orientation
                else None
            ),
        )

    monkeypatch.setattr(hook, "read_attention", clean_read)
    clean_out = CliRunner().invoke(cli, ["hook", "session-start", "--dir", str(tmp_path)])
    assert clean_out.exit_code == 0
    assert clean_out.output.strip().startswith(
        "Cruxible attached (inst_x: 9 claims across decision"
    )
    quiet_out = CliRunner().invoke(
        cli, ["hook", "session-start", "--dir", str(tmp_path), "--quiet-when-clean"]
    )
    assert (quiet_out.exit_code, quiet_out.output) == (0, "")
    assert seen_include == [True, False]

    def broken(target: Any, *, include_orientation: bool = True) -> Any:
        raise RuntimeError("daemon on another contract")

    monkeypatch.setattr(hook, "read_attention", broken)
    result = CliRunner().invoke(cli, ["hook", "session-start", "--dir", str(tmp_path)])
    assert (result.exit_code, result.output) == (0, "")

    def slow(target: Any, *, include_orientation: bool = True) -> Any:
        time.sleep(5)
        return hook.SessionAttention(counts={"drifted citations": 1}, truncated=False)

    monkeypatch.setattr(hook, "read_attention", slow)
    started = time.monotonic()
    result = CliRunner().invoke(
        cli, ["hook", "session-start", "--dir", str(tmp_path), "--timeout", "0.2"]
    )
    assert (result.exit_code, result.output) == (0, "")
    assert time.monotonic() - started < 3


# -- install ----------------------------------------------------------------------


def test_install_writes_the_hook_once_and_keeps_other_settings(tmp_path: Path) -> None:
    settings = tmp_path / ".claude" / "settings.json"
    settings.parent.mkdir()
    settings.write_text(
        json.dumps(
            {
                "permissions": {"allow": ["Bash(ls)"]},
                "hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": "x"}]}]},
            }
        )
    )
    runner = CliRunner()
    first = runner.invoke(cli, ["hook", "install", "--settings", str(settings), "--json"])
    assert first.exit_code == 0, first.output
    assert json.loads(first.output)["added"] is True
    second = runner.invoke(cli, ["hook", "install", "--settings", str(settings), "--json"])
    assert json.loads(second.output)["added"] is False
    written = json.loads(settings.read_text())
    assert written["permissions"] == {"allow": ["Bash(ls)"]}
    commands = [
        hook_entry["command"]
        for group in written["hooks"]["SessionStart"]
        for hook_entry in group["hooks"]
    ]
    assert commands == ["x", "cruxible hook session-start"]


def test_install_defaults_to_the_project_settings_and_print_writes_nothing(
    tmp_path: Path,
) -> None:
    runner = CliRunner()
    with runner.isolated_filesystem(temp_dir=tmp_path) as cwd:
        printed = runner.invoke(
            cli, ["hook", "install", "--print", "--command", "uvx cruxible hook session-start"]
        )
        assert printed.exit_code == 0
        snippet = json.loads(printed.output)
        assert snippet["hooks"]["SessionStart"][0]["hooks"][0]["command"] == (
            "uvx cruxible hook session-start"
        )
        assert not (Path(cwd) / ".claude").exists()
        installed = runner.invoke(cli, ["hook", "install"])
        assert installed.exit_code == 0, installed.output
        assert (Path(cwd) / ".claude" / "settings.json").is_file()


def test_install_refuses_a_settings_file_that_is_not_json(tmp_path: Path) -> None:
    settings = tmp_path / "settings.json"
    settings.write_text("{not json")
    result = CliRunner().invoke(cli, ["hook", "install", "--settings", str(settings)])
    assert result.exit_code != 0
    assert "not valid JSON" in result.output
    assert settings.read_text() == "{not json"


@pytest.mark.parametrize(
    ("fmt", "expected_present", "expected_silent"),
    [
        (
            "gemini",
            {
                "hookSpecificOutput": {
                    "hookEventName": "SessionStart",
                    "additionalContext": "hello",
                }
            },
            {},
        ),
        (
            "antigravity",
            {"injectSteps": [{"systemMessage": {"systemMessage": "hello"}}]},
            {},
        ),
        (
            "cursor",
            {"continue": True, "additional_context": "hello"},
            {"continue": True},
        ),
        (
            "copilot",
            {"additionalContext": "hello"},
            {},
        ),
        (
            "cline",
            {"cancel": False, "contextModification": "hello"},
            {"cancel": False},
        ),
    ],
)
def test_session_start_formats_harness_envelopes_and_silent_noops(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    fmt: str,
    expected_present: dict[str, Any],
    expected_silent: dict[str, Any],
) -> None:
    monkeypatch.setattr(hook, "session_start_summary", lambda *_a, **_kw: "hello")
    present = CliRunner().invoke(
        cli, ["hook", "session-start", "--dir", str(tmp_path), "--format", fmt]
    )
    assert present.exit_code == 0, present.output
    assert json.loads(present.output) == expected_present

    monkeypatch.setattr(hook, "session_start_summary", lambda *_a, **_kw: None)
    silent = CliRunner().invoke(
        cli, ["hook", "session-start", "--dir", str(tmp_path), "--format", fmt]
    )
    assert silent.exit_code == 0, silent.output
    assert json.loads(silent.output) == expected_silent


def test_session_start_resolves_workspace_from_stdin_cwd_for_json_formats(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    seen: list[Path] = []

    def fake_summary(cwd: Path, **_kw: Any) -> str:
        seen.append(cwd)
        return "ok"

    monkeypatch.setattr(hook, "session_start_summary", fake_summary)
    res = CliRunner().invoke(
        cli,
        ["hook", "session-start", "--format", "antigravity"],
        input=json.dumps({"cwd": str(repo), "workspacePaths": [str(repo)]}),
    )
    assert res.exit_code == 0, res.output
    assert seen == [repo.resolve()]
    assert json.loads(res.output) == {"injectSteps": [{"systemMessage": {"systemMessage": "ok"}}]}


def test_install_supports_codex_gemini_and_antigravity_harnesses(tmp_path: Path) -> None:
    runner = CliRunner()
    with runner.isolated_filesystem(temp_dir=tmp_path) as cwd:
        root = Path(cwd)

        # Codex: same JSON layout as Claude, written to .codex/hooks.json.
        codex_res = runner.invoke(cli, ["hook", "install", "--harness", "codex", "--active"])
        assert codex_res.exit_code == 0, codex_res.output
        assert "/hooks" in codex_res.output
        codex_data = json.loads((root / ".codex" / "hooks.json").read_text())
        assert codex_data == {
            "hooks": {
                "SessionStart": [hook.session_start_hook_entry("cruxible hook session-start")],
                "UserPromptSubmit": [hook.session_start_hook_entry("cruxible hook check")],
            }
        }

        # Gemini: .gemini/settings.json, BeforeAgent, timeout in ms, --format gemini.
        gemini_res = runner.invoke(
            cli,
            [
                "hook",
                "install",
                "--harness",
                "gemini",
                "--active",
                "--command",
                "uvx cruxible hook session-start",
            ],
        )
        assert gemini_res.exit_code == 0, gemini_res.output
        gemini_data = json.loads((root / ".gemini" / "settings.json").read_text())
        assert gemini_data == {
            "hooks": {
                "SessionStart": [
                    {
                        "hooks": [
                            {
                                "name": "cruxible-session-start",
                                "type": "command",
                                "command": "uvx cruxible hook session-start --format gemini",
                                "timeout": 15000,
                            }
                        ]
                    }
                ],
                "BeforeAgent": [
                    {
                        "hooks": [
                            {
                                "name": "cruxible-check",
                                "type": "command",
                                "command": "uvx cruxible hook check --format gemini",
                                "timeout": 15000,
                            }
                        ]
                    }
                ],
            }
        }
        # Idempotent re-run leaves file unchanged.
        gemini_again = runner.invoke(
            cli,
            [
                "hook",
                "install",
                "--harness",
                "gemini",
                "--active",
                "--command",
                "uvx cruxible hook session-start",
                "--json",
            ],
        )
        assert json.loads(gemini_again.output) == {
            "harness": "gemini",
            "settings": str(root / ".gemini" / "settings.json"),
            "command": "uvx cruxible hook session-start --format gemini",
            "added": False,
        }

        # Antigravity: .agents/hooks.json top-level named map with flat handler lists,
        # preserving unrelated named hooks.
        agents_hooks = root / ".agents" / "hooks.json"
        agents_hooks.parent.mkdir()
        agents_hooks.write_text(json.dumps({"lint-checker": {"enabled": True}}))
        ag_first = runner.invoke(cli, ["hook", "install", "--harness", "antigravity"])
        assert ag_first.exit_code == 0, ag_first.output
        ag_active = runner.invoke(cli, ["hook", "install", "--harness", "antigravity", "--active"])
        assert ag_active.exit_code == 0, ag_active.output
        ag_noop = runner.invoke(
            cli, ["hook", "install", "--harness", "antigravity", "--active", "--json"]
        )
        assert json.loads(ag_noop.output)["added"] is False
        assert json.loads(agents_hooks.read_text()) == {
            "lint-checker": {"enabled": True},
            "cruxible": {
                "SessionStart": [
                    {
                        "type": "command",
                        "command": "cruxible hook session-start --format antigravity",
                        "timeout": 15,
                    }
                ],
                "PreInvocation": [
                    {
                        "type": "command",
                        "command": "cruxible hook check --format antigravity",
                        "timeout": 15,
                    }
                ],
            },
        }

        # --print emits harness-native snippet without writing.
        printed = runner.invoke(
            cli, ["hook", "install", "--harness", "antigravity", "--active", "--print"]
        )
        assert printed.exit_code == 0
        assert "PreInvocation" in json.loads(printed.output)["cruxible"]
