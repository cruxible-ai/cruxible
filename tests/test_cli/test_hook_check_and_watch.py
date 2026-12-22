"""Hook cursor safety, opt-in registration and SSE delivery to a local command."""

from __future__ import annotations

import json
import os
import shlex
import sys
import threading
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
from click.testing import CliRunner

from cruxible_client import contracts
from cruxible_client.transport.http import CruxibleClient
from cruxible_core.cli.commands import _event_cursor, hook, watch
from cruxible_core.cli.main import cli
from cruxible_core.exhaust.events import InstanceEventRing


def test_hook_seeds_outside_workspace_and_reports_once(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    workspace = tmp_path / "work"
    workspace.mkdir()
    target = hook.AttentionTarget("inst_example", workspace, "http://test", None)
    monkeypatch.setattr(hook, "attention_target", lambda cwd: target)
    ring = InstanceEventRing(tmp_path / "exhaust", target.instance_id, max_events=2)
    ring.append("generation_accepted")

    def read(self, iid, *, after, wait):
        assert iid == target.instance_id and wait == 0
        return ring.read_after(after)

    monkeypatch.setattr(CruxibleClient, "read_events", read)

    def check(*args):
        result = CliRunner().invoke(cli, ["hook", "check", "--directory", str(workspace), *args])
        assert result.exit_code == 0, result.exception
        return result.output

    assert check() == check() == ""
    (cursor,) = (home / ".cruxible" / "hook-cursors").glob("*.json")
    assert cursor.stat().st_mode & 0o777 == 0o600 and not list(workspace.iterdir())
    ring.append("proposal_approved", proposal_id="PRO-1", actor_principal_id="reviewer")
    ring.append("proposal_rejected", proposal_id="PRO-2")
    alert = check()
    assert "proposal_approved PRO-1 by reviewer" in alert and "proposal_rejected PRO-2" in alert
    assert "cruxible next" in alert and check() == ""
    ring.append("next_changed")
    assert json.loads(check("--json"))["events"][0]["event_type"] == "next_changed"
    for _ in range(3):
        ring.append("inbox_added")
    assert "events missed" in check() and check() == ""
    monkeypatch.setattr(hook, "attention_target", lambda cwd: None)
    assert check() == ""


def test_hook_timeout_and_error_are_silent(tmp_path, monkeypatch):
    path = tmp_path / "cursor"
    runner = CliRunner()
    args = ["hook", "check", "--cursor-file", str(path), "--timeout", "0.05"]

    def unavailable(*args):
        raise OSError("offline")

    monkeypatch.setattr(hook, "_check_events", unavailable)
    result = runner.invoke(cli, args)
    assert result.exit_code == 0 and result.output == ""
    gate = threading.Event()
    page = contracts.InstanceEventsResponseV1(instance_id="i", cursor="c", events=())

    done = threading.Event()

    def slow(directory, cursor_file, publish):
        gate.wait(3)
        publish(path, page)
        done.set()

    monkeypatch.setattr(hook, "_check_events", slow)
    result = runner.invoke(cli, args)
    gate.set()
    assert done.wait(3)
    assert result.exit_code == 0 and result.output == "" and not path.exists()


def test_active_hook_preserves_other_hooks(tmp_path):
    path = tmp_path / "settings.json"
    other = {"hooks": [{"type": "command", "command": "other"}]}
    path.write_text(json.dumps({"hooks": {"UserPromptSubmit": [other]}, "keep": 1}))
    runner = CliRunner()
    args = ["hook", "install", "--settings", str(path)]
    for flags in ([], ["--active"], ["--active"]):
        result = runner.invoke(cli, [*args, *flags])
        assert result.exit_code == 0, result.exception
    assert json.loads(path.read_text()) == {
        "keep": 1,
        "hooks": {
            "SessionStart": [hook.session_start_hook_entry()],
            "UserPromptSubmit": [other, hook.session_start_hook_entry("cruxible hook check")],
        },
    }


def test_watch_resumes_and_executes_once(monkeypatch, tmp_path):
    event = contracts.InstanceEventV1(
        seq=12,
        cursor="opaque-new",
        event_type="proposal_approved",
        instance_id="inst_example",
        proposal_id="PRO-1",
        occurred_at="2026-12-01T00:00:00Z",
        summary="Approved",
    )
    seed = contracts.InstanceEventsResponseV1(
        instance_id=event.instance_id, cursor="opaque-start", events=()
    )
    calls = []

    def handler(request):
        assert request.url.path == "/api/v1/inst_example/events"
        if "last-event-id" not in request.headers:
            assert request.url.params["wait"] == "0.0"
            return httpx.Response(200, json=seed.model_dump(mode="json"))
        assert request.url.params["types"] == "proposal_approved"
        assert request.headers["accept"] == "text/event-stream"
        calls.append(request.headers["last-event-id"])
        if len(calls) == 1:
            raise httpx.ReadError("disconnected")
        if len(calls) == 2:
            reset = seed.model_copy(update={"cursor": "fresh", "resync_required": True})
            body = f"event: resync_required\ndata: {reset.model_dump_json()}\n\n"
        else:
            body = (
                f": ready\n\nid: {event.cursor}\nevent: proposal_approved\n"
                f"data: {event.model_dump_json()}\n\n"
            )
        return httpx.Response(200, text=body, headers={"Content-Type": "text/event-stream"})

    client = CruxibleClient(base_url="http://test")
    client.close()
    client._client._client = httpx.Client(
        base_url="http://test", transport=httpx.MockTransport(handler)
    )
    monkeypatch.setattr(watch, "_get_client", lambda: client)
    monkeypatch.setattr(watch, "_require_instance_id", lambda: event.instance_id)
    out = tmp_path / "out.json"
    cursor = tmp_path / "cursor"
    script = """import json,os,sys
keys = ['EVENT_TYPE','EVENT_CURSOR','EVENT_SEQ','INSTANCE_ID','PROPOSAL_ID','GENERATION_GIT_OID']
with open(sys.argv[1],'w') as f:
    json.dump([json.load(sys.stdin),[os.environ['CRUXIBLE_'+k] for k in keys]],f)
"""
    command = shlex.join([sys.executable, "-c", script, str(out)])
    result = CliRunner().invoke(
        cli,
        [
            "watch",
            "--once",
            "--exec",
            command,
            "--on",
            "proposal_approved",
            "--cursor-file",
            str(cursor),
            "--reconnect-delay",
            "0",
        ],
    )
    assert result.exit_code == 0, (result.output, result.exception)
    assert calls == ["opaque-start", "opaque-start", "fresh"]
    assert json.loads(cursor.read_text()) == {"cursor": "opaque-new"}
    assert json.loads(out.read_text()) == [
        event.model_dump(mode="json"),
        ["proposal_approved", "opaque-new", "12", "inst_example", "PRO-1", ""],
    ]
    client.close()


def test_cursor_refuses_symlinks_and_hook_check_self_heals_corrupt_cursor(tmp_path, monkeypatch):
    real = tmp_path / "real.json"
    real.write_text('{"cursor": "ev1:abc:1"}', encoding="utf-8")
    link = tmp_path / "link.json"
    link.symlink_to(real)
    with pytest.raises(PermissionError):
        _event_cursor.load_cursor(link)
    with pytest.raises(PermissionError):
        _event_cursor.save_cursor(link, "ev1:abc:2")

    corrupt = tmp_path / "corrupt.json"
    corrupt.write_text("{not-json", encoding="utf-8")

    seed = contracts.InstanceEventsResponseV1(
        instance_id="inst_example", cursor="ev1:fresh:5", events=()
    )

    class StubClient:
        def __init__(self, **_kw):
            self.calls: list[str | None] = []

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def read_events(self, instance_id, *, after=None, wait=0):
            from cruxible_client.errors import DataValidationError

            self.calls.append(after)
            if after == "bad-cursor":
                raise DataValidationError("invalid cursor")
            return seed

    stub = StubClient()
    monkeypatch.setattr("cruxible_client.transport.http.CruxibleClient", lambda **kw: stub)
    monkeypatch.setattr(
        hook,
        "attention_target",
        lambda _cwd: hook.AttentionTarget(
            instance_id="inst_example",
            workspace=tmp_path,
            server_url="http://test",
            server_socket=None,
        ),
    )
    res = CliRunner().invoke(cli, ["hook", "check", "--cursor-file", str(corrupt)])
    assert res.exit_code == 0 and res.output == ""
    assert json.loads(corrupt.read_text()) == {"cursor": "ev1:fresh:5"}

    # Invalid cursor rejected by daemon (400 DataValidationError) also self-heals on retry.
    corrupt.write_text('{"cursor": "bad-cursor"}', encoding="utf-8")
    res2 = CliRunner().invoke(cli, ["hook", "check", "--cursor-file", str(corrupt)])
    assert res2.exit_code == 0 and res2.output == ""
    assert stub.calls[-2:] == ["bad-cursor", None]
    assert json.loads(corrupt.read_text()) == {"cursor": "ev1:fresh:5"}


def test_hook_install_active_derives_custom_prefix_and_watch_handles_sigint(tmp_path, monkeypatch):
    settings = tmp_path / "settings.json"
    res = CliRunner().invoke(
        cli,
        [
            "hook",
            "install",
            "--active",
            "--settings",
            str(settings),
            "--command",
            "uvx cruxible hook session-start",
        ],
    )
    assert res.exit_code == 0, res.output
    data = json.loads(settings.read_text())
    assert data["hooks"]["UserPromptSubmit"][0]["hooks"][0]["command"] == "uvx cruxible hook check"

    class InterruptClient:
        def read_events(self, _iid):
            return contracts.InstanceEventsResponseV1(
                instance_id="inst_example", cursor="c0", events=()
            )

        def iter_events(self, _iid, **_kw):
            raise KeyboardInterrupt

    monkeypatch.setattr(watch, "_get_client", lambda: InterruptClient())
    monkeypatch.setattr(watch, "_require_instance_id", lambda: "inst_example")
    interrupted = CliRunner().invoke(cli, ["watch"])
    assert interrupted.exit_code == 0 and "Aborted" not in interrupted.output


def test_hook_check_formats_envelopes_and_gates_antigravity_invocations(tmp_path, monkeypatch):
    workspace = tmp_path / "work"
    workspace.mkdir()
    cursor = tmp_path / "cursor.json"
    target = hook.AttentionTarget("inst_example", workspace, "http://test", None)
    seen_cwds = []

    def fake_target(cwd):
        seen_cwds.append(cwd)
        return target

    monkeypatch.setattr(hook, "attention_target", fake_target)
    ring = InstanceEventRing(tmp_path / "exhaust", target.instance_id, max_events=8)
    ring.append("generation_accepted")
    monkeypatch.setattr(
        CruxibleClient, "read_events", lambda self, iid, *, after, wait: ring.read_after(after)
    )
    runner = CliRunner()

    # --json and --format cannot be combined.
    bad = runner.invoke(cli, ["hook", "check", "--json", "--format", "gemini"])
    assert bad.exit_code != 0 and "cannot be combined" in bad.output

    # First check seeds cursor silently and still emits valid JSON no-op for Gemini.
    seed = runner.invoke(
        cli,
        [
            "hook",
            "check",
            "--directory",
            str(workspace),
            "--cursor-file",
            str(cursor),
            "--format",
            "gemini",
        ],
    )
    assert seed.exit_code == 0 and json.loads(seed.output) == {}

    # Gemini BeforeAgent envelope on new event.
    ring.append("proposal_approved", proposal_id="PRO-9", actor_principal_id="reviewer")
    gem = runner.invoke(
        cli,
        [
            "hook",
            "check",
            "--directory",
            str(workspace),
            "--cursor-file",
            str(cursor),
            "--format",
            "gemini",
        ],
    )
    assert gem.exit_code == 0
    gem_payload = json.loads(gem.output)
    assert gem_payload["hookSpecificOutput"]["hookEventName"] == "BeforeAgent"
    assert "PRO-9" in gem_payload["hookSpecificOutput"]["additionalContext"]

    # Antigravity PreInvocation skips daemon call when invocationNum > 0.
    ring.append("next_changed")
    before_calls = len(seen_cwds)
    skipped = runner.invoke(
        cli,
        ["hook", "check", "--cursor-file", str(cursor), "--format", "antigravity"],
        input=json.dumps({"invocationNum": 2, "cwd": str(workspace)}),
    )
    assert skipped.exit_code == 0 and json.loads(skipped.output) == {}
    assert len(seen_cwds) == before_calls

    # Antigravity PreInvocation runs on invocationNum == 0 and resolves cwd from stdin.
    fired = runner.invoke(
        cli,
        ["hook", "check", "--cursor-file", str(cursor), "--format", "antigravity"],
        input=json.dumps({"invocationNum": 0, "cwd": str(workspace)}),
    )
    assert fired.exit_code == 0
    ag_payload = json.loads(fired.output)
    msg = ag_payload["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "next_changed" in msg
    assert seen_cwds[-1] == workspace.resolve()

    # Copilot and Cline envelopes + silent no-ops.
    ring.append("inbox_added")
    cop = runner.invoke(
        cli,
        [
            "hook",
            "check",
            "--directory",
            str(workspace),
            "--cursor-file",
            str(cursor),
            "--format",
            "copilot",
        ],
    )
    assert "inbox_added" in json.loads(cop.output)["additionalContext"]

    ring.append("proposal_activated", proposal_id="PRO-10")
    cln = runner.invoke(
        cli,
        [
            "hook",
            "check",
            "--directory",
            str(workspace),
            "--cursor-file",
            str(cursor),
            "--format",
            "cline",
        ],
    )
    cln_payload = json.loads(cln.output)
    assert cln_payload["cancel"] is False and "PRO-10" in cln_payload["contextModification"]

    cln_quiet = runner.invoke(
        cli,
        [
            "hook",
            "check",
            "--directory",
            str(workspace),
            "--cursor-file",
            str(cursor),
            "--format",
            "cline",
        ],
    )
    assert json.loads(cln_quiet.output) == {"cancel": False}


def test_hook_serializes_load_read_and_atomic_replace(tmp_path, monkeypatch):
    import fcntl

    path = tmp_path / "cursor"
    target = hook.AttentionTarget("inst_example", tmp_path, "http://test", None)
    monkeypatch.setattr(hook, "attention_target", lambda cwd: target)
    # Observe contention on two separately opened descriptors, without relying
    # on the order in which the two threads are scheduled.
    first_read = threading.Event()
    contended = threading.Event()
    flock = fcntl.flock

    def observed_lock(fd, flags):
        try:
            flock(fd, flags | fcntl.LOCK_NB)
        except BlockingIOError:
            contended.set()
            flock(fd, flags)

    monkeypatch.setattr(fcntl, "flock", observed_lock)
    calls = []

    def read(self, iid, *, after, wait):
        calls.append(after)
        if after is None:
            first_read.set()
            assert contended.wait(5)
        return contracts.InstanceEventsResponseV1(
            instance_id=iid, cursor="one" if after is None else "two", events=()
        )

    monkeypatch.setattr(CruxibleClient, "read_events", read)

    def check():
        hook._check_events(
            tmp_path, path, lambda p, page: _event_cursor.save_cursor(p, page.cursor)
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(check)
        assert first_read.wait(5)
        second = pool.submit(check)
        first.result(timeout=10)
        second.result(timeout=10)
    assert calls == [None, "one"]
    assert _event_cursor.load_cursor(path) == "two"
    assert list(tmp_path.iterdir()) == [path]


def test_cursor_refuses_fifo_without_waiting_for_a_writer(tmp_path, monkeypatch):
    path = tmp_path / "cursor"
    os.mkfifo(path)
    real_open = os.open

    def checked_open(name, flags, *args, **kwargs):
        if name == path:
            assert flags & os.O_NONBLOCK
        return real_open(name, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", checked_open)
    with pytest.raises(PermissionError, match="regular file"):
        _event_cursor.load_cursor(path)


def test_cursor_parent_requires_owner_and_exclusive_write_access(tmp_path, monkeypatch):
    directory = tmp_path / "shared"
    directory.mkdir()
    path = directory / "cursor"
    for mode in (0o770, 0o707):
        directory.chmod(mode)
        with pytest.raises(PermissionError, match="writable only by you"):
            _event_cursor.save_cursor(path, "new")
    directory.chmod(0o700)
    owner = os.geteuid()
    monkeypatch.setattr(os, "geteuid", lambda: owner + 1)
    with pytest.raises(PermissionError, match="owned by you"):
        _event_cursor.save_cursor(path, "new")
    assert not path.exists()


def test_watch_does_not_overwrite_a_concurrently_advanced_cursor(tmp_path, monkeypatch):
    path = tmp_path / "cursor"
    _event_cursor.save_cursor(path, "start")

    class Client:
        def iter_events(self, instance_id, *, after, **kwargs):
            assert after == "start"
            with _event_cursor.cursor_lock(path):
                _event_cursor.save_cursor(path, "latest")
            yield {"cursor": "earlier"}

    monkeypatch.setattr(watch, "_get_client", Client)
    monkeypatch.setattr(watch, "_require_instance_id", lambda: "inst_example")
    result = CliRunner().invoke(cli, ["watch", "--cursor-file", str(path), "--once"])
    assert result.exit_code == 1
    assert "Another reader moved" in result.output
    assert _event_cursor.load_cursor(path) == "latest"
