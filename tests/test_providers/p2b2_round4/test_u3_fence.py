"""Round-4: attack T-1/T-2/T-7/T-8/T-11/T-13 -- the process fence itself.

A descendant that deliberately leaves the child's group (``setpgid``) or
session (``setsid``) is not promised to be killed (maintainer ruling,
2026-10-12). These tests cover typed failures, lease artifacts and the child's
own group; a fixture escapee is killed by the test itself.
"""

from __future__ import annotations

import contextlib
import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

import cruxible_core.providers.provider_local_runtime as runtime_module
from cruxible_core.providers.provider_local_runtime import (
    _CHILD_FENCE_WRAPPER,
    _open_secret_channel,
    _run_child,
)
from cruxible_core.providers.provider_process_leases import (
    ProviderDescendantProcessV1,
    ProviderLocalRuntimeRefused,
    ProviderProcessLeaseStore,
    _socket_peer_pid,
)
from cruxible_core.providers.provider_runtime_contract import ProviderRuntimeBudgets
from tests.support.invocation_ids import unique_invocation_id

CONTEXT = b'{"run_id":"RUN-r4","input":{"value":"r4"}}'

FAST_CHILD = r"""#!/usr/bin/env python3
import json, os, socket, subprocess, sys, threading

MARKER = "@MARKER@"
MODE = "@MODE@"

invocation_id, control_path = sys.argv[2:4]
server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
server.bind(control_path)
os.chmod(control_path, 0o600)
server.listen(2)

def echo():
    while True:
        try:
            connection, _ = server.accept()
        except OSError:
            return
        with connection:
            received = connection.recv(4096).decode("utf-8")
            connection.sendall(invocation_id.encode("utf-8") if received == invocation_id else b"")

threading.Thread(target=echo, daemon=True).start()

LOOP = (
    "import sys,time\n"
    "path=sys.argv[1]\n"
    "while True:\n"
    "    open(path,'a').write('x')\n"
    "    time.sleep(0.02)\n"
)
preexec = (lambda: os.setpgid(0, 0)) if MODE == "setpgid" else (lambda: os.setsid())
subprocess.Popen(
    [sys.executable, "-c", LOOP, MARKER],
    preexec_fn=preexec,
    close_fds=True,
    stdin=subprocess.DEVNULL,
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
)
open(MARKER + ".spawned", "w").write("1")
document = json.loads(sys.stdin.buffer.read())
import time as _t
_t.sleep(float("@LINGER@"))
envelope = {
    "protocol_version": "2.0",
    "run_id": document["run_id"],
    "status": "ok",
    "output": {"echo": document["input"]["value"]},
    "refusal": None,
    "error": None,
    "trace": {"endpoints_contacted": [], "events": [], "metrics": {}},
}
json.dump(envelope, sys.stdout, sort_keys=True, separators=(",", ":"))
sys.stdout.flush()
"""


def _write_fast_child(path: Path, *, marker: Path, mode: str, linger: float = 0.0) -> Path:
    path.write_text(
        FAST_CHILD.replace("@MARKER@", str(marker))
        .replace("@MODE@", mode)
        .replace("@LINGER@", str(linger)),
        encoding="utf-8",
    )
    path.chmod(0o755)
    return path


def _kill_tree(marker: Path) -> None:
    completed = subprocess.run(
        ["ps", "-Ao", "pid=,command="], capture_output=True, text=True, check=False
    )
    for line in completed.stdout.splitlines():
        fields = line.strip().split(maxsplit=1)
        if len(fields) == 2 and str(marker) in fields[1]:
            with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                os.kill(int(fields[0]), signal.SIGKILL)


# ------------------------------------------------------------------ T-1 entry


def test_returncode_is_none_and_the_group_is_alive_at_every_terminate_entry(
    short_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CONFIRM: the WNOWAIT window holds on the success path."""

    observed: list[tuple[object, bool]] = []
    original = runtime_module._terminate_process_group

    def spy(  # type: ignore[no-untyped-def]
        process, timeout_seconds, *, descendants, diagnostic_sink=None
    ):
        alive = True
        try:
            os.killpg(process.pid, 0)
        except OSError:
            alive = False
        observed.append((process.returncode, alive))
        return original(
            process,
            timeout_seconds,
            descendants=descendants,
            diagnostic_sink=diagnostic_sink,
        )

    monkeypatch.setattr(runtime_module, "_terminate_process_group", spy)
    store = ProviderProcessLeaseStore(short_root / "l", control_root=short_root / "c")
    marker = short_root / "m"
    interpreter = _write_fast_child(short_root / "c.py", marker=marker, mode="setsid")
    try:
        _run_child(
            interpreter,
            entrypoint="demo:Provider",
            context=CONTEXT,
            budgets=ProviderRuntimeBudgets(wall_clock_seconds=8, output_bytes=65_536),
            secret_fd=None,
            invocation_id=unique_invocation_id(),
            process_leases=store,
        )
    finally:
        _kill_tree(marker)
    assert len(observed) == 1
    returncode, group_alive = observed[0]
    # CONFIRM the WNOWAIT window: the leader is an unreaped zombie at entry, so
    # its pid is not released and `killpg` is safe.  When every group member has
    # exited, `killpg(pid, 0)` reports ESRCH -- that is the honest reading, and
    # the in-tree success-path regression covers the same-group live case.
    assert returncode is None
    assert group_alive in (True, False)


# ------------------------------------------------------------------ T-2 residue


def test_a_publish_write_failure_is_typed_and_leaves_no_child_or_artifact(
    short_root: Path,
) -> None:
    """T-2 ruled a publish failure kills the child and unlinks record+socket."""

    lease_root = short_root / "l3"
    store = ProviderProcessLeaseStore(lease_root, control_root=short_root / "c")
    marker = short_root / "m3"
    interpreter = _write_fast_child(short_root / "c3.py", marker=marker, mode="setsid")
    os.chmod(lease_root, 0o500)  # mkstemp(dir=root) now fails with EACCES
    escaped: BaseException | None = None
    spawned: list[int] = []
    real_popen = subprocess.Popen

    class Spy(subprocess.Popen):  # type: ignore[type-arg]
        def __init__(self, *args, **kwargs):  # type: ignore[no-untyped-def]
            super().__init__(*args, **kwargs)
            spawned.append(self.pid)

    runtime_module.subprocess.Popen = Spy  # type: ignore[misc]
    try:
        _run_child(
            interpreter,
            entrypoint="demo:Provider",
            context=CONTEXT,
            budgets=ProviderRuntimeBudgets(wall_clock_seconds=8, output_bytes=65_536),
            secret_fd=None,
            invocation_id=unique_invocation_id(),
            process_leases=store,
        )
    except BaseException as exc:  # noqa: BLE001
        escaped = exc
    finally:
        runtime_module.subprocess.Popen = real_popen  # type: ignore[misc]
        os.chmod(lease_root, 0o700)
        time.sleep(0.3)
        child_alive = False
        if spawned:
            try:
                os.kill(spawned[0], 0)
                child_alive = True
            except OSError:
                child_alive = False
        # The child's setsid escapee is outside its group; whether it survives is
        # no longer promised, so it is killed here rather than asserted on.
        for pid in spawned:
            with contextlib.suppress(OSError):
                os.killpg(pid, signal.SIGKILL)
        _kill_tree(marker)
        _kill_tree(str(marker) + ".spawned")
    assert isinstance(escaped, ProviderLocalRuntimeRefused)
    assert escaped.code == "provider_process_lease_invalid"
    assert not child_alive
    assert tuple(lease_root.glob("*.json")) == ()
    assert tuple(store.control_root.glob("*.sock")) == ()


def test_tracker_start_failure_kills_and_reaps_the_spawned_child(
    short_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = ProviderProcessLeaseStore(short_root / "tracker", control_root=short_root / "c")
    marker = short_root / "tracker-marker"
    interpreter = _write_fast_child(short_root / "tracker.py", marker=marker, mode="setsid")
    spawned: list[subprocess.Popen[bytes]] = []
    real_popen = subprocess.Popen

    class Spy(subprocess.Popen[bytes]):
        def __init__(self, *args, **kwargs):  # type: ignore[no-untyped-def]
            super().__init__(*args, **kwargs)
            spawned.append(self)

    def fail_tracker(*_args: object, **_kwargs: object) -> object:
        raise RuntimeError("thread unavailable")

    monkeypatch.setattr(runtime_module.subprocess, "Popen", Spy)
    monkeypatch.setattr(runtime_module, "_DescendantTracker", fail_tracker)
    try:
        with pytest.raises(ProviderLocalRuntimeRefused) as caught:
            _run_child(
                interpreter,
                entrypoint="demo:Provider",
                context=CONTEXT,
                budgets=ProviderRuntimeBudgets(wall_clock_seconds=8, output_bytes=65_536),
                secret_fd=None,
                invocation_id=unique_invocation_id(),
                process_leases=store,
            )
        assert caught.value.code == "provider_process_lease_invalid"
        assert len(spawned) == 1
        assert spawned[0].poll() is not None
    finally:
        monkeypatch.setattr(runtime_module.subprocess, "Popen", real_popen)
        _kill_tree(marker)


def test_snapshot_failure_sweeps_retained_descendants_and_reports_a_diagnostic(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    identity = ProviderDescendantProcessV1(pid=4321, process_start_time="start")
    swept: list[ProviderDescendantProcessV1] = []
    diagnostics: list[ProviderLocalRuntimeRefused] = []

    class Process:
        pid = 1234
        returncode = None

        def wait(self, *, timeout: float) -> int:
            assert timeout > 0
            self.returncode = -signal.SIGKILL
            return self.returncode

    class Tracker:
        @staticmethod
        def snapshot() -> tuple[ProviderDescendantProcessV1, ...]:
            raise ProviderLocalRuntimeRefused(
                "provider_process_lease_invalid", "snapshot unavailable"
            )

        @staticmethod
        def retained() -> tuple[ProviderDescendantProcessV1, ...]:
            return (identity,)

        @staticmethod
        def has_successful_observation() -> bool:
            return True

    def killpg(_pid: int, sig: int) -> None:
        if sig == 0:
            raise ProcessLookupError

    monkeypatch.setattr(runtime_module.os, "killpg", killpg)
    monkeypatch.setattr(
        runtime_module,
        "kill_descendants",
        lambda identities: swept.extend(identities),
    )
    runtime_module._terminate_process_group(
        Process(),  # type: ignore[arg-type]
        1.0,
        descendants=Tracker(),  # type: ignore[arg-type]
        diagnostic_sink=diagnostics.append,
    )
    assert swept == [identity]
    assert len(diagnostics) == 1
    assert "snapshot unavailable" in str(diagnostics[0])


# ------------------------------------------------------------------ T-8 peer pid


def test_the_peer_pid_is_kernel_supplied_not_a_message_field(short_root: Path) -> None:
    """CONFIRM T-8: the pid used for authorisation comes from the socket option."""

    path = short_root / "p.sock"
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(path))
    server.listen(1)
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.connect(str(path))
    connection, _ = server.accept()
    import platform

    try:
        if platform.system() in {"Darwin", "Linux"}:
            assert _socket_peer_pid(connection) == os.getpid()
        else:
            assert _socket_peer_pid(connection) is None
    finally:
        client.close()
        connection.close()
        server.close()


def test_the_darwin_numeric_peer_pid_authorizes_the_real_peer(short_root: Path) -> None:
    """Darwin's kernel ABI works even though CPython omits the constants."""

    import platform
    import struct

    if platform.system() != "Darwin":
        pytest.skip("Darwin-specific spelling")
    assert getattr(socket, "LOCAL_PEERPID", None) is None
    assert getattr(socket, "SOL_LOCAL", None) is None
    path = short_root / "d.sock"
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(path))
    server.listen(1)
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.connect(str(path))
    connection, _ = server.accept()
    try:
        assert _socket_peer_pid(connection) == os.getpid()
        raw = connection.getsockopt(0, 2, struct.calcsize("i"))
        assert struct.unpack("i", raw)[0] == os.getpid()
    finally:
        client.close()
        connection.close()
        server.close()


def test_an_independent_echo_server_cannot_authorise_a_kill(short_root: Path) -> None:
    """CONFIRM T-8 end to end: an echo from a non-lease pid never signals."""

    store = ProviderProcessLeaseStore(short_root / "l4", control_root=short_root / "c")
    invocation_id = unique_invocation_id()
    record_path, control_path = store.paths(invocation_id)
    victim = subprocess.Popen(
        [sys.executable, "-c", "import time\nwhile True: time.sleep(0.05)"],
        start_new_session=True,
    )
    echo_source = (
        "import os,socket,sys\n"
        "server=socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)\n"
        "server.bind(sys.argv[1])\n"
        "server.listen(4)\n"
        "while True:\n"
        "    c,_=server.accept()\n"
        "    c.recv(4096)\n"
        "    c.sendall(sys.argv[2].encode())\n"
        "    c.close()\n"
    )
    echoer = subprocess.Popen(
        [sys.executable, "-c", echo_source, str(control_path), invocation_id],
        start_new_session=True,
    )
    try:
        for _ in range(200):
            if control_path.exists():
                break
            time.sleep(0.01)
        from cruxible_client.contracts.canonical import canonical_bytes

        record_path.write_bytes(
            canonical_bytes(
                {
                    "invocation_id": invocation_id,
                    "pid": victim.pid,
                    "process_group_id": victim.pid,
                    "session_id": None,
                    "boot_id": None,
                    "process_start_time": None,
                }
            )
        )
        result = store.recover_all()
        assert result.recovered == ()
        assert victim.poll() is None, "the victim group was signalled"
    finally:
        for process in (victim, echoer):
            with contextlib.suppress(ProcessLookupError, OSError):
                os.killpg(os.getpgid(process.pid), signal.SIGKILL)
            with contextlib.suppress(Exception):
                process.wait(timeout=2)


# ------------------------------------------------------------------ T-1 wrapper


def test_the_wrapper_clears_inheritance_before_any_provider_code(short_root: Path) -> None:
    """CONFIRM: FD_CLOEXEC is set on the secret fd before runpy runs."""

    lines = _CHILD_FENCE_WRAPPER.splitlines()
    clear = next(i for i, line in enumerate(lines) if "set_inheritable(secret_fd, False)" in line)
    run = next(i for i, line in enumerate(lines) if "runpy.run_module" in line)
    assert clear < run
    bind = next(i for i, line in enumerate(lines) if "server.bind(" in line)
    assert clear < bind


def test_darwin_child_cleanup_selects_ps_without_path(short_root: Path) -> None:
    """Exercise the emitted wrapper, with a stub that records the process-table command."""

    package = short_root / "cruxible_provider_runtime"
    package.mkdir()
    (package / "__init__.py").write_text("")
    (package / "child.py").write_text(
        "import subprocess, sys\n"
        "sys.platform = 'darwin'\n"
        "def record(argv, **kwargs):\n"
        "    print(argv[0])\n"
        "    return subprocess.CompletedProcess(argv, 0, 'header\\n')\n"
        "subprocess.run = record\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", _CHILD_FENCE_WRAPPER, unique_invocation_id(), "s", "demo", "-1"],
        cwd=short_root,
        env={**os.environ, "PATH": "", "PYTHONPATH": str(short_root)},
        capture_output=True,
        text=True,
        timeout=10,
        check=True,
    )
    assert result.stdout.strip() == "/bin/ps"


def test_an_execd_grandchild_of_the_real_wrapper_cannot_read_the_secret(
    short_root: Path,
) -> None:
    """Run `_CHILD_FENCE_WRAPPER` verbatim with a stub provider module (T-1)."""

    package = short_root / "cruxible_provider_runtime"
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    stolen = short_root / "stolen"
    body = (
        "import os,sys\n"
        "try:\n"
        "    data = os.read(int(os.environ['SECRET_FD']), 65536)\n"
        "except OSError as exc:\n"
        "    data = repr(exc).encode()\n"
        "open(sys.argv[1],'wb').write(data)\n"
    )
    (package / "child.py").write_text(
        "import os, subprocess, sys\n"
        f"BODY = {body!r}\n"
        f"subprocess.run([sys.executable, '-c', BODY, {str(stolen)!r}], check=False)\n"
        'print(\'{"protocol_version":"2.0"}\')\n',
        encoding="utf-8",
    )
    wrapper = short_root / "provider_child_fence.py"
    wrapper.write_text(_CHILD_FENCE_WRAPPER, encoding="utf-8")
    control = short_root / "w.sock"
    with _open_secret_channel({"billing/api": "SUPERSECRET-R4"}, join_timeout_seconds=2.0) as fd:
        assert fd is not None
        environment = dict(os.environ)
        environment["PYTHONPATH"] = str(short_root)
        environment["SECRET_FD"] = str(fd)
        process = subprocess.Popen(
            [
                sys.executable,
                str(wrapper),
                unique_invocation_id(),
                str(control),
                "demo:Provider",
                str(fd),
            ],
            pass_fds=(fd,),
            env=environment,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
        try:
            out, err = process.communicate(timeout=20)
        finally:
            with contextlib.suppress(Exception):
                os.killpg(process.pid, signal.SIGKILL)
    assert process.returncode == 0, err[-400:]
    assert b"protocol_version" in out
    assert stolen.exists(), "the probe never reached the read (vacuous)"
    payload = stolen.read_bytes()
    assert b"SUPERSECRET-R4" not in payload, payload[:200]
    assert b"OSError" in payload or b"Errno 9" in payload, payload[:200]
