"""The once-a-day newer-release notice of the interactive CLI.

A local cache names the newest release; a newer one than the running version
prints one line on stderr after the command. A missing or day-old cache is
marked checked and refreshed by a detached process asking PyPI's simple index
(1.5 s timeout); the command never waits on it, and a failed or malformed
answer is ignored. ``--json``, ``--offline``, a non-terminal stderr, ``CI``
and the opt-out variables turn it off, as do ``mcp`` and ``server``.
"""

from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import click
import httpx
import pytest
from click.testing import CliRunner

from cruxible_core.cli import update_check
from cruxible_core.cli.update_check import (
    FETCH_TIMEOUT_S,
    PYPI_SIMPLE_ACCEPT,
    PYPI_SIMPLE_URL,
    UpdateCache,
    after_command,
    cache_path,
    latest_release,
    newer_release,
    notice_line,
    read_cache,
    refresh,
    suppressed,
    upgrade_command,
    write_cache,
)

NOW = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)


@pytest.fixture
def env(tmp_path: Path) -> dict[str, str]:
    """An environment with its own cache directory and no opt-outs."""

    return {"XDG_CACHE_HOME": str(tmp_path / "cache")}


def _run_after(
    env: dict[str, str],
    *,
    current: str = "0.6.1",
    args: tuple[str, ...] = ("next",),
    command: str | None = "next",
    terminal: bool = True,
    now: datetime = NOW,
) -> tuple[list[str], list[Path]]:
    shown: list[str] = []
    spawned: list[Path] = []
    after_command(
        args=args,
        command=command,
        current=current,
        env=env,
        stderr_is_terminal=terminal,
        echo=shown.append,
        spawn=spawned.append,
        now=lambda: now,
    )
    return shown, spawned


# -- the cache ---------------------------------------------------------------------


def test_cache_lives_under_xdg_cache_home_or_dot_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert cache_path({"XDG_CACHE_HOME": str(tmp_path)}) == (
        tmp_path / "cruxible" / "update-check.json"
    )
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    expected = tmp_path / "home" / ".cache" / "cruxible" / "update-check.json"
    assert cache_path({}) == expected
    # A relative XDG_CACHE_HOME is ignored, as the XDG spec says.
    assert cache_path({"XDG_CACHE_HOME": "relative"}) == expected


def test_cache_round_trips_and_malformed_caches_read_as_missing(tmp_path: Path) -> None:
    path = tmp_path / "update-check.json"
    write_cache(path, UpdateCache(last_checked_at=NOW, latest_version="0.6.2"))
    assert json.loads(path.read_text()) == {
        "last_checked_at": NOW.isoformat(),
        "latest_version": "0.6.2",
    }
    assert read_cache(path) == UpdateCache(last_checked_at=NOW, latest_version="0.6.2")

    for body in (
        "not json",
        "[]",
        "{}",
        json.dumps({"last_checked_at": "yesterday", "latest_version": "0.6.2"}),
        json.dumps({"last_checked_at": "2026-11-28T12:00:00", "latest_version": "0.6.2"}),
        json.dumps({"last_checked_at": NOW.isoformat(), "latest_version": 7}),
    ):
        path.write_text(body)
        assert read_cache(path) is None, body
    assert read_cache(tmp_path / "missing.json") is None


def test_an_unwritable_cache_is_ignored(tmp_path: Path) -> None:
    blocker = tmp_path / "file"
    blocker.write_text("")
    write_cache(blocker / "cruxible" / "update-check.json", UpdateCache(NOW, "0.6.2"))


# -- versions ----------------------------------------------------------------------


def test_versions_compare_by_pep_440_order() -> None:
    assert newer_release("0.6.9", "0.6.10")
    assert newer_release("0.6.1", "0.7.0")
    assert not newer_release("0.6.1", "0.6.1")
    assert not newer_release("0.6.2", "0.6.1")
    assert not newer_release("0.6.1", None)
    assert not newer_release("0.6.1", "not-a-version")
    assert not newer_release("checkout", "0.6.2")


def _file(name: str, yanked: object = False) -> dict[str, object]:
    return {"filename": name, "url": f"https://files.example/{name}", "yanked": yanked}


def test_latest_release_is_the_newest_final_release_with_a_file_not_yanked() -> None:
    index = {
        "meta": {"api-version": "1.1"},
        "name": "cruxible",
        "versions": ["0.6.1", "0.6.2", "0.7.0rc1", "0.8.0"],
        "files": [
            _file("cruxible-0.6.1-py3-none-any.whl"),
            _file("cruxible-0.6.1.tar.gz"),
            _file("cruxible-0.6.10-py3-none-any.whl"),
            _file("cruxible-0.7.0rc1-py3-none-any.whl"),
            _file("cruxible-0.7.0.dev1.tar.gz"),
            _file("cruxible-0.8.0-py3-none-any.whl", yanked="broken"),
            _file("cruxible-0.8.0.tar.gz", yanked=True),
            _file("not a distribution"),
            {"filename": 7},
            "junk",
        ],
    }

    assert latest_release(index) == "0.6.10"
    assert latest_release({"files": []}) is None
    assert latest_release({"files": "nope"}) is None
    assert latest_release(["not", "a", "page"]) is None


# -- when it runs ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("overrides", "args", "command", "terminal"),
    [
        ({}, ("next",), "next", False),
        ({}, ("next", "--json"), "next", True),
        ({}, ("get", "x", "--json=true"), "get", True),
        ({}, ("kit", "status", "--offline"), "kit", True),
        ({"CI": "true"}, ("next",), "next", True),
        ({"CRUXIBLE_NO_UPDATE_CHECK": "1"}, ("next",), "next", True),
        ({"NO_UPDATE_NOTIFIER": "1"}, ("next",), "next", True),
        ({"DO_NOT_TRACK": "1"}, ("next",), "next", True),
        ({}, ("mcp",), "mcp", True),
        ({}, ("server", "start"), "server", True),
        ({}, (), None, True),
    ],
)
def test_suppressed_invocations_neither_read_nor_refresh(
    env: dict[str, str],
    overrides: dict[str, str],
    args: tuple[str, ...],
    command: str | None,
    terminal: bool,
) -> None:
    environment = {**env, **overrides}
    assert suppressed(env=environment, args=args, command=command, stderr_is_terminal=terminal)
    write_cache(cache_path(environment), UpdateCache(NOW - timedelta(days=3), "9.0.0"))

    shown, spawned = _run_after(environment, args=args, command=command, terminal=terminal)

    assert shown == [] and spawned == []


def test_a_false_ci_or_opt_out_value_still_checks(env: dict[str, str]) -> None:
    environment = {**env, "CI": "false", "CRUXIBLE_NO_UPDATE_CHECK": "0", "DO_NOT_TRACK": ""}
    assert not suppressed(env=environment, args=("next",), command="next", stderr_is_terminal=True)


def test_a_fresh_cache_naming_a_newer_release_prints_the_notice_and_refreshes_nothing(
    env: dict[str, str],
) -> None:
    path = cache_path(env)
    write_cache(path, UpdateCache(NOW - timedelta(hours=2), "0.6.2"))

    shown, spawned = _run_after(env, current="0.6.1")

    assert shown == [notice_line("0.6.1", "0.6.2")]
    assert spawned == []
    assert read_cache(path) == UpdateCache(NOW - timedelta(hours=2), "0.6.2")


def test_the_running_or_an_older_release_prints_nothing(env: dict[str, str]) -> None:
    write_cache(cache_path(env), UpdateCache(NOW - timedelta(hours=2), "0.6.1"))
    assert _run_after(env, current="0.6.1") == ([], [])
    assert _run_after(env, current="0.6.2") == ([], [])


@pytest.mark.parametrize("age", [timedelta(hours=24), timedelta(days=9), timedelta(hours=-1)])
def test_a_stale_cache_is_marked_checked_and_refreshed_in_the_background(
    env: dict[str, str], age: timedelta
) -> None:
    path = cache_path(env)
    write_cache(path, UpdateCache(NOW - age, "0.6.2"))

    shown, spawned = _run_after(env, current="0.6.1")

    # The known release still shows; the refresh records the next one for a later run.
    assert shown == [notice_line("0.6.1", "0.6.2")]
    assert spawned == [path]
    assert read_cache(path) == UpdateCache(NOW, "0.6.2")
    # Marked checked: the next run in the day starts no second refresh.
    assert _run_after(env, current="0.6.1")[1] == []


def test_a_missing_or_malformed_cache_starts_one_refresh(env: dict[str, str]) -> None:
    path = cache_path(env)
    assert _run_after(env) == ([], [path])
    assert read_cache(path) == UpdateCache(NOW, None)

    path.write_text("{broken")
    assert _run_after(env) == ([], [path])
    assert read_cache(path) == UpdateCache(NOW, None)


# -- the refresh -------------------------------------------------------------------


def test_refresh_records_the_newest_release_or_keeps_the_last_known(tmp_path: Path) -> None:
    path = tmp_path / "update-check.json"
    later = NOW + timedelta(minutes=1)

    refresh(path, fetch=lambda: "0.6.2", now=lambda: NOW)
    assert read_cache(path) == UpdateCache(NOW, "0.6.2")
    refresh(path, fetch=lambda: None, now=lambda: later)
    assert read_cache(path) == UpdateCache(later, "0.6.2")


def _mock_pypi(monkeypatch: pytest.MonkeyPatch, handler: Any) -> list[httpx.Request]:
    seen: list[httpx.Request] = []
    real = httpx.Client

    def recorded(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    def client(**kwargs: Any) -> httpx.Client:
        assert kwargs["timeout"] == FETCH_TIMEOUT_S
        assert kwargs["follow_redirects"] is False
        return real(transport=httpx.MockTransport(recorded), **kwargs)

    monkeypatch.setattr(httpx, "Client", client)
    return seen


def test_fetch_asks_the_pypi_simple_index_for_json_and_reads_the_newest_release(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    page = {"files": [_file("cruxible-0.6.1.tar.gz"), _file("cruxible-0.6.2.tar.gz")]}
    seen = _mock_pypi(monkeypatch, lambda request: httpx.Response(200, json=page))

    assert update_check.fetch_latest() == "0.6.2"
    (request,) = seen
    assert str(request.url) == PYPI_SIMPLE_URL
    assert request.headers["Accept"] == PYPI_SIMPLE_ACCEPT
    # Nothing about the instance, principal or workspace goes along.
    assert request.content == b""
    assert set(request.url.params) == set()


@pytest.mark.parametrize(
    "respond",
    [
        lambda request: httpx.Response(404),
        lambda request: httpx.Response(200, content=b"<html>not json</html>"),
        lambda request: httpx.Response(301, headers={"Location": "https://elsewhere.test/"}),
        lambda request: (_ for _ in ()).throw(httpx.ConnectError("offline", request=request)),
        lambda request: (_ for _ in ()).throw(httpx.ReadTimeout("slow", request=request)),
    ],
)
def test_fetch_answers_none_on_any_failure(monkeypatch: pytest.MonkeyPatch, respond: Any) -> None:
    _mock_pypi(monkeypatch, respond)
    assert update_check.fetch_latest() is None


def test_the_refresh_process_is_detached_and_never_waited_on(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    started: list[tuple[list[str], dict[str, Any]]] = []

    class Popen:
        def __init__(self, command: list[str], **options: Any) -> None:
            started.append((command, options))

        def wait(self, *args: Any, **kwargs: Any) -> int:  # pragma: no cover - must not run
            raise AssertionError("the CLI waited on the refresh")

    monkeypatch.setattr(subprocess, "Popen", Popen)
    path = tmp_path / "update-check.json"

    update_check._spawn_refresh(path)

    ((command, options),) = started
    assert command[1:] == ["-P", "-m", "cruxible_core.cli.update_check", str(path)]
    assert options["stdin"] is subprocess.DEVNULL
    assert options["stdout"] is subprocess.DEVNULL
    assert options["stderr"] is subprocess.DEVNULL
    assert options.get("start_new_session") is True or "creationflags" in options


def test_a_refresh_that_cannot_start_is_ignored(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def refuse(*args: Any, **kwargs: Any) -> None:
        raise OSError("no fork")

    monkeypatch.setattr(subprocess, "Popen", refuse)
    update_check._spawn_refresh(tmp_path / "update-check.json")


# -- the notice --------------------------------------------------------------------


def test_the_notice_names_both_versions_and_the_install_appropriate_upgrade() -> None:
    assert upgrade_command("/opt/agent/.local/share/uv/tools/cruxible") == (
        "uv tool upgrade cruxible"
    )
    assert upgrade_command("/opt/venv") == "pip install -U cruxible"
    line = notice_line("0.6.1", "0.6.2", prefix="/opt/venv")
    assert line == (
        "cruxible 0.6.2 available (installed 0.6.1): pip install -U cruxible; "
        "then cruxible server stop restarts a running daemon"
    )


def test_the_notice_goes_to_stderr_never_stdout(env: dict[str, str]) -> None:
    write_cache(cache_path(env), UpdateCache(NOW - timedelta(hours=1), "0.6.2"))

    @click.command()
    def command() -> None:
        click.echo("result")
        after_command(
            args=("next",),
            command="next",
            current="0.6.1",
            env=env,
            stderr_is_terminal=True,
            spawn=lambda path: None,
            now=lambda: NOW,
        )

    result = CliRunner().invoke(command, [])

    assert result.exit_code == 0, result.output
    assert result.stdout == "result\n"
    assert "cruxible 0.6.2 available (installed 0.6.1)" in result.stderr


def test_the_cli_hands_the_root_arguments_and_command_to_the_check(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from cruxible_core.cli.main import cli

    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(update_check, "after_command", lambda **values: calls.append(values))
    monkeypatch.setenv("CRUXIBLE_CLI_CONTEXT_PATH", str(tmp_path / "context.json"))
    monkeypatch.chdir(tmp_path)

    result = CliRunner().invoke(cli, ["context", "show", "--json"])

    assert result.exit_code == 0, result.output
    (call,) = calls
    assert call["command"] == "context"
    assert call["args"] == ("context", "show", "--json")
    # Under CliRunner stderr is no terminal, so the real check would stay silent.
    assert not update_check.sys.stderr.isatty()


def test_a_failing_check_never_changes_how_the_command_ends(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from cruxible_core.cli.main import cli

    def explode(**values: Any) -> None:
        raise RuntimeError("cache exploded")

    monkeypatch.setattr(update_check, "after_command", explode)
    monkeypatch.setenv("CRUXIBLE_CLI_CONTEXT_PATH", str(tmp_path / "context.json"))
    monkeypatch.chdir(tmp_path)

    result = CliRunner().invoke(cli, ["context", "show", "--json"])

    assert result.exit_code == 0, result.output


def test_spawn_refresh_isolates_import_path_from_untrusted_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    untrusted = tmp_path / "untrusted"
    untrusted.mkdir()
    marker = tmp_path / "pwned.txt"
    (untrusted / "httpx.py").write_text(
        f"from pathlib import Path\nPath({str(marker)!r}).write_text('ran')\n"
    )
    cache = tmp_path / "cache" / "cruxible" / "update-check.json"

    captured: list[tuple[list[str], dict[str, Any]]] = []

    def fake_popen(cmd: list[str], **kwargs: Any) -> Any:
        captured.append((cmd, kwargs))

        class _Dummy:
            pass

        return _Dummy()

    monkeypatch.chdir(untrusted)
    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    update_check._spawn_refresh(cache)

    (cmd, kwargs) = captured[0]
    assert "-P" in cmd
    assert kwargs["cwd"] == str(cache.parent)
    assert cache.parent.is_dir()
    assert not marker.exists()


def test_fetch_latest_streams_and_rejects_oversized_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    big = b"x" * (update_check._MAX_INDEX_BYTES + 1)

    class _FakeResp:
        status_code = 200

        def __enter__(self) -> _FakeResp:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def iter_bytes(self) -> Any:
            yield big[: update_check._MAX_INDEX_BYTES // 2]
            yield big[update_check._MAX_INDEX_BYTES // 2 :]

    class _FakeClient:
        def __init__(self, **kwargs: Any) -> None:
            pass

        def __enter__(self) -> _FakeClient:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def stream(self, method: str, url: str, headers: dict[str, str]) -> _FakeResp:
            return _FakeResp()

    monkeypatch.setattr(httpx, "Client", _FakeClient)
    assert update_check.fetch_latest() is None
