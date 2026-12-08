"""The daemon a stdio MCP adapter talks to: configured, found, or started.

Every MCP tool runs through a daemon; there is no in-process mode. The adapter
selects its daemon in this order and stops at the first that applies:

1. ``environment``: ``CRUXIBLE_SERVER_URL`` or ``CRUXIBLE_SERVER_SOCKET`` in the
   adapter's own environment.
2. ``workspace``: the transport the MCP workspace's ``.cruxible/coverage.json``
   binds together with an instance, whichever socket it names.
3. ``default_socket``: ``<state root>/run/daemon.sock`` when a daemon answers there.
4. auto-start under the state root (``CRUXIBLE_STATE_ROOT``, else ``~/.cruxible``),
   holding ``<state root>/run/autostart.lock`` so two adapters never race two
   starts: the live daemon already holding the state root is reused
   (``state_root_holder``); else the installed user service is started
   (``service``); else ``cruxible server start --socket <default socket>`` is
   spawned detached (``started``).

A configured transport (1 or 2) that does not answer is refused by name; the
adapter never starts a daemon in its place.
"""

from __future__ import annotations

import fcntl
import os
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Literal

import httpx

from cruxible_client.authoring.context import ContextResolutionError, resolve_context
from cruxible_core.errors import ConfigError
from cruxible_core.mcp.workspace import mcp_workspace_root
from cruxible_core.server.config import get_server_state_root, resolve_server_settings
from cruxible_core.server.service_install import (
    installed_service_config,
    start_installed_service,
)
from cruxible_core.server.state_lock import read_state_lock, state_lock_holder_is_alive

DaemonSource = Literal[
    "environment",
    "workspace",
    "default_socket",
    "state_root_holder",
    "service",
    "started",
]

#: The default daemon socket, relative to the state root.
DEFAULT_SOCKET_RELATIVE = Path("run") / "daemon.sock"
AUTOSTART_LOCK_RELATIVE = Path("run") / "autostart.lock"
AUTOSTART_LOG_RELATIVE = Path("run") / "daemon.out"
_TARGET_ENV = ("CRUXIBLE_SERVER_URL", "CRUXIBLE_SERVER_SOCKET")
_PROBE_TIMEOUT_S = 2.0
_START_TIMEOUT_S = 30.0
_POLL_INTERVAL_S = 0.1


class DaemonUnavailableError(ConfigError):
    """No daemon answers and none could be started; the message names the repair.

    The code leads the message, so it reaches an MCP caller, whose error is the
    exception's text.
    """

    error_code = "cruxible.mcp.daemon_unavailable"

    def __init__(self, message: str) -> None:
        super().__init__(f"{self.error_code}: {message}")


@dataclass(frozen=True)
class DaemonTarget:
    """One daemon transport and why the adapter selected it."""

    server_url: str | None
    server_socket: str | None
    source: DaemonSource
    #: Parsed ``/version`` payload from the liveness probe that selected this target, if any.
    version_payload: dict[str, Any] | None = field(default=None, compare=False, repr=False)

    @property
    def label(self) -> str:
        return self.server_url if self.server_url else f"unix socket {self.server_socket}"


def default_socket_path(state_root: Path) -> Path:
    return state_root / DEFAULT_SOCKET_RELATIVE


_local_lock = threading.Lock()
_local_target: tuple[Path, DaemonTarget] | None = None


def forget_local_daemon() -> None:
    """Drop the found or started daemon, so the next call looks for one again."""

    global _local_target
    with _local_lock:
        _local_target = None


def resolve_daemon_target(environ: Mapping[str, str] | None = None) -> DaemonTarget:
    """The daemon this adapter talks to, starting a local one when nothing is configured."""

    global _local_target
    env = os.environ if environ is None else environ
    configured = configured_daemon_target(env)
    if configured is not None:
        return configured
    state_root = get_server_state_root(env)
    with _local_lock:
        if _local_target is not None and _local_target[0] == state_root:
            return _local_target[1]
        target = ensure_local_daemon(state_root, environ=env)
        _local_target = (state_root, target)
        return target


def configured_daemon_target(environ: Mapping[str, str] | None = None) -> DaemonTarget | None:
    """The environment's transport, else the workspace binding's; never starts anything."""

    env = os.environ if environ is None else environ
    settings = resolve_server_settings(environ=env)
    if settings.enabled:
        return DaemonTarget(settings.server_url, settings.server_socket, "environment")
    return _workspace_transport(env)


def _workspace_transport(env: Mapping[str, str]) -> DaemonTarget | None:
    """The transport the MCP workspace binds with an instance, if any."""

    bare = {key: value for key, value in env.items() if key not in _TARGET_ENV}
    try:
        resolved = resolve_context(
            environ=bare,
            remembered={},
            workspace=mcp_workspace_root(env),
        )
    except (ContextResolutionError, ConfigError, OSError, RuntimeError, ValueError):
        # An unreadable or malformed binding selects nothing, as for the instance.
        return None
    if resolved.transport_source != "workspace":
        return None
    return DaemonTarget(resolved.server_url, resolved.server_socket, "workspace")


_PROBED_VERSION_TTL_S = 10.0
_PROBED_VERSIONS_LOCK = threading.Lock()
_PROBED_VERSIONS: dict[tuple[str | None, str | None], tuple[float, dict[str, Any]]] = {}


def _probe_key(
    *, server_url: str | None = None, server_socket: str | None = None
) -> tuple[str | None, str | None]:
    if server_socket is not None:
        try:
            normalized = str(Path(server_socket).expanduser().resolve(strict=False))
        except (OSError, RuntimeError):
            normalized = server_socket
        return (None, normalized)
    return (server_url.rstrip("/") if server_url is not None else None, None)


def _remember_probed_version(
    payload: dict[str, Any],
    *,
    server_url: str | None = None,
    server_socket: str | None = None,
) -> None:
    if not isinstance(payload.get("version"), str):
        return
    key = _probe_key(server_url=server_url, server_socket=server_socket)
    with _PROBED_VERSIONS_LOCK:
        _PROBED_VERSIONS[key] = (time.monotonic(), dict(payload))


def consume_probed_version(
    *, server_url: str | None = None, server_socket: str | None = None
) -> dict[str, Any] | None:
    """Pop the fresh ``/version`` payload captured by a recent liveness probe, if any."""

    key = _probe_key(server_url=server_url, server_socket=server_socket)
    with _PROBED_VERSIONS_LOCK:
        entry = _PROBED_VERSIONS.pop(key, None)
    if entry is None:
        return None
    recorded_at, payload = entry
    if time.monotonic() - recorded_at > _PROBED_VERSION_TTL_S:
        return None
    return payload


def _probe_version(
    *, server_url: str | None = None, server_socket: str | None = None
) -> dict[str, Any] | None:
    """Probe ``GET /version`` and return its parsed JSON object (``{}`` on non-JSON 200)."""

    try:
        if server_socket is not None:
            if not os.path.exists(server_socket):
                return None
            probe = httpx.Client(
                base_url="http://cruxible",
                transport=httpx.HTTPTransport(uds=server_socket),
                timeout=_PROBE_TIMEOUT_S,
            )
        else:
            assert server_url is not None
            probe = httpx.Client(base_url=server_url, timeout=_PROBE_TIMEOUT_S)
        with probe:
            response = probe.get("/version")
    except (httpx.HTTPError, OSError):
        return None
    if response.status_code != 200:
        return None
    try:
        decoded = response.json()
    except ValueError:
        return {}
    if isinstance(decoded, dict):
        _remember_probed_version(decoded, server_url=server_url, server_socket=server_socket)
        return decoded
    return {}


def _answers(*, server_url: str | None = None, server_socket: str | None = None) -> bool:
    """Whether a Cruxible daemon answers its public version probe there."""

    return _probe_version(server_url=server_url, server_socket=server_socket) is not None


_DEFAULT_ANSWERS = _answers


def probe_daemon_version(
    *, server_url: str | None = None, server_socket: str | None = None
) -> tuple[bool, dict[str, Any] | None]:
    """Check whether a daemon answers, returning its parsed ``/version`` payload when available.

    Respects monkeypatched ``daemon._answers`` in unit tests without extra probes.
    """

    if _answers is _DEFAULT_ANSWERS:
        payload = _probe_version(server_url=server_url, server_socket=server_socket)
        if payload is None:
            return False, None
        return True, payload if isinstance(payload.get("version"), str) else None
    answered = _answers(server_url=server_url, server_socket=server_socket)
    return answered, None


def answering_default_socket(environ: Mapping[str, str] | None = None) -> str | None:
    """``<state root>/run/daemon.sock`` when a daemon answers there (step 3), else None.

    The CLI's fallback when nothing names a transport, so it reaches the daemon an
    MCP adapter found or started under the same ``CRUXIBLE_STATE_ROOT``. Never starts one.
    """

    env = os.environ if environ is None else environ
    try:
        socket_path = default_socket_path(get_server_state_root(env))
    except ConfigError:
        return None
    if not socket_path.exists() or not _answers(server_socket=str(socket_path)):
        return None
    return str(socket_path)


def _holder_target(transport: str) -> DaemonTarget:
    """The lock record's transport (``unix socket PATH`` or ``HOST:PORT``) as a target."""

    if transport.startswith("unix socket "):
        return DaemonTarget(None, transport.removeprefix("unix socket "), "state_root_holder")
    return DaemonTarget(f"http://{transport}", None, "state_root_holder")


@contextmanager
def _autostart_lock(state_root: Path, socket_path: Path) -> Iterator[None]:
    path = state_root / AUTOSTART_LOCK_RELATIVE
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        descriptor = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    except OSError as exc:
        raise DaemonUnavailableError(
            f"could not open the auto-start lock {path}: {exc}; repair: make "
            f"{path.parent} a directory you own, or {_repair(state_root, socket_path)}"
        ) from exc
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
        except OSError as exc:
            raise DaemonUnavailableError(
                f"could not take the auto-start lock {path}: {exc}; repair: "
                f"{_repair(state_root, socket_path)}"
            ) from exc
        try:
            yield
        finally:
            _unlock(descriptor, path)
    finally:
        # Closed whatever happened above; closing also drops a lock unlock left.
        try:
            os.close(descriptor)
        except OSError:
            pass


def _unlock(descriptor: int, path: Path) -> None:
    """Release a lock this process acquired; a failure stays the typed refusal."""

    try:
        fcntl.flock(descriptor, fcntl.LOCK_UN)
    except OSError as exc:
        raise DaemonUnavailableError(
            f"could not release the auto-start lock {path}: {exc}; repair: retry, and "
            "check the state root's filesystem supports file locks"
        ) from exc


def _repair(state_root: Path, socket_path: Path) -> str:
    return (
        f"start a daemon with `cruxible server start --state-root {state_root} "
        f"--socket {socket_path}`, or install one with `cruxible server install-service "
        f"--state-root {state_root} --socket {socket_path}`; or point this MCP server at a "
        "running daemon with CRUXIBLE_SERVER_SOCKET or CRUXIBLE_SERVER_URL"
    )


def ensure_local_daemon(
    state_root: Path, *, environ: Mapping[str, str] | None = None
) -> DaemonTarget:
    """Reuse the daemon on the default socket or state root, or start one."""

    env = os.environ if environ is None else environ
    socket_path = default_socket_path(state_root)
    answered, payload = probe_daemon_version(server_socket=str(socket_path))
    if answered:
        return DaemonTarget(None, str(socket_path), "default_socket", version_payload=payload)
    with _autostart_lock(state_root, socket_path):
        return _start_under_lock(state_root, socket_path, env)


def _start_under_lock(state_root: Path, socket_path: Path, env: Mapping[str, str]) -> DaemonTarget:
    """Reuse or start the daemon while holding the auto-start lock; never two."""

    # Another adapter may have started it while this one waited for the lock.
    answered, payload = probe_daemon_version(server_socket=str(socket_path))
    if answered:
        return DaemonTarget(None, str(socket_path), "default_socket", version_payload=payload)
    holder = read_state_lock(state_root) if state_lock_holder_is_alive(state_root) else None
    if holder is not None:
        target = _holder_target(holder.transport)
        holder_answered, holder_payload = probe_daemon_version(
            server_url=target.server_url, server_socket=target.server_socket
        )
        if holder_answered:
            return replace(target, version_payload=holder_payload)
        raise DaemonUnavailableError(
            f"state root {state_root} is held by daemon pid {holder.pid} on "
            f"{holder.transport}, which does not answer; repair: wait for it to finish "
            "starting, or stop it with `cruxible server stop` and retry"
        )
    try:
        service = installed_service_config(state_root)
    except (ConfigError, OSError) as exc:
        # A recorded service that cannot be read is refused, never bypassed by
        # spawning a second daemon beside it.
        raise DaemonUnavailableError(
            f"the installed Cruxible service for {state_root} cannot be read: {exc}; "
            "repair: rerun `cruxible server install-service --replace`, or remove "
            f"{state_root / 'daemon' / 'service-install-v1.json'}"
        ) from exc
    if service is not None:
        target = (
            DaemonTarget(None, service.socket_path, "service")
            if service.socket_path is not None
            else DaemonTarget(f"http://{service.host}:{service.port}", None, "service")
        )
        try:
            start_installed_service(service)
        except (OSError, subprocess.CalledProcessError) as exc:
            raise DaemonUnavailableError(
                f"the installed Cruxible service for {state_root} did not start: {exc}; "
                f"repair: {_repair(state_root, socket_path)}"
            ) from exc
        service_payload = _wait_until_answering(target, state_root, socket_path, process=None)
        return replace(target, version_payload=service_payload)
    process = _spawn_daemon(state_root, socket_path, env)
    target = DaemonTarget(None, str(socket_path), "started")
    started_payload = _wait_until_answering(target, state_root, socket_path, process=process)
    return replace(target, version_payload=started_payload)


def _cruxible_executable() -> str | None:
    beside = Path(sys.executable).parent / "cruxible"
    if beside.is_file() and os.access(beside, os.X_OK):
        return str(beside)
    return shutil.which("cruxible")


def _spawn_daemon(
    state_root: Path, socket_path: Path, env: Mapping[str, str]
) -> subprocess.Popen[bytes]:
    executable = _cruxible_executable()
    if executable is None:
        raise DaemonUnavailableError(
            "no daemon answers and the cruxible executable is not installed beside this "
            f"interpreter or on PATH, so none can be started; repair: "
            f"{_repair(state_root, socket_path)}"
        )
    child_env = daemon_child_environment(env)
    log_path = state_root / AUTOSTART_LOG_RELATIVE
    try:
        log = open(log_path, "ab")
    except OSError as exc:
        raise DaemonUnavailableError(
            f"could not open the auto-start log {log_path}: {exc}; repair: make "
            f"{log_path.parent} writable, or {_repair(state_root, socket_path)}"
        ) from exc
    try:
        return subprocess.Popen(
            [
                executable,
                "server",
                "start",
                "--state-root",
                str(state_root),
                "--socket",
                str(socket_path),
                "--capability-ceiling",
                "admin",
            ],
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            env=child_env,
            start_new_session=True,
        )
    except (OSError, ValueError) as exc:
        raise DaemonUnavailableError(
            f"could not launch {executable} to start a daemon for {state_root}: {exc}; "
            f"repair: {_repair(state_root, socket_path)}"
        ) from exc
    finally:
        log.close()


#: Process basics a daemon needs to run as this user and find its own install.
PROCESS_BASICS_ENV = frozenset(
    {
        "PATH",
        "HOME",
        "USER",
        "LOGNAME",
        "SHELL",
        "TMPDIR",
        "TMP",
        "TEMP",
        "SYSTEMROOT",
        "LANG",
        "TZ",
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
        "XDG_CACHE_HOME",
        "XDG_RUNTIME_DIR",
        "VIRTUAL_ENV",
        # The daemon runs the same code as the adapter that started it.
        "PYTHONPATH",
    }
)

#: Network, certificate and package-tool settings provider installs read (uv
#: inherits the daemon's environment); configuration only, never credentials.
NETWORK_AND_TOOL_ENV = frozenset(
    {
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "NO_PROXY",
        "http_proxy",
        "https_proxy",
        "no_proxy",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "REQUESTS_CA_BUNDLE",
        "UV_CACHE_DIR",
        "UV_INDEX_URL",
        "UV_EXTRA_INDEX_URL",
        # The ledger mirror's SSH transport (`ledger/ledger_mirror.py`); the
        # agent socket that would lend it a credential stays behind.
        "GIT_SSH_COMMAND",
    }
)

#: Daemon configuration an auto-started daemon inherits from the adapter. Every
#: other ``CRUXIBLE_*`` variable stays behind: the adapter's transport, tier,
#: instance, principal and workspace are its own, and its credentials (bearer
#: token, bootstrap secret, principal key, registry and mirror secrets) must
#: never configure or authenticate a shared daemon.
DAEMON_CONFIGURATION_ENV = frozenset(
    {
        "CRUXIBLE_ARTIFACT_CACHE",
        "CRUXIBLE_AUTHORING_INTENTS",
        "CRUXIBLE_CONSUMPTION_RECEIPTS",
        "CRUXIBLE_DEBUG",
        "CRUXIBLE_DISABLED_CONSUMERS",
        "CRUXIBLE_HOSTED_ISOLATED_EXECUTION_BACKEND",
        "CRUXIBLE_HOSTED_SERVER_PROFILE",
        "CRUXIBLE_ORIGIN_ALLOWLIST",
        "CRUXIBLE_PROJECTION_PROCESSING_MAX_BYTES",
        "CRUXIBLE_SERVER_LOG_PATH",
    }
)


def daemon_child_environment(env: Mapping[str, str]) -> dict[str, str]:
    """The environment of a spawned daemon, built from an allowlist.

    Process basics, locale (``LC_*``), network and tool settings, and daemon
    configuration pass; everything else -- API keys, cloud and forge tokens,
    the adapter's own Cruxible credentials -- stays with the adapter.
    """

    allowed = PROCESS_BASICS_ENV | NETWORK_AND_TOOL_ENV | DAEMON_CONFIGURATION_ENV
    return {key: value for key, value in env.items() if key in allowed or key.startswith("LC_")}


def _wait_until_answering(
    target: DaemonTarget,
    state_root: Path,
    socket_path: Path,
    *,
    process: subprocess.Popen[bytes] | None,
) -> dict[str, Any] | None:
    deadline = time.monotonic() + _START_TIMEOUT_S
    while time.monotonic() < deadline:
        answered, payload = probe_daemon_version(
            server_url=target.server_url, server_socket=target.server_socket
        )
        if answered:
            return payload
        if process is not None and process.poll() is not None:
            raise DaemonUnavailableError(
                f"the daemon started for {state_root} exited with status {process.returncode} "
                f"(its output is in {state_root / AUTOSTART_LOG_RELATIVE}); repair: "
                f"{_repair(state_root, socket_path)}"
            )
        time.sleep(_POLL_INTERVAL_S)
    raise DaemonUnavailableError(
        f"the daemon started for {state_root} did not answer on {target.label} within "
        f"{_START_TIMEOUT_S:.0f}s; repair: {_repair(state_root, socket_path)}"
    )


__all__ = [
    "DEFAULT_SOCKET_RELATIVE",
    "DaemonSource",
    "DaemonTarget",
    "DaemonUnavailableError",
    "configured_daemon_target",
    "daemon_child_environment",
    "answering_default_socket",
    "default_socket_path",
    "ensure_local_daemon",
    "forget_local_daemon",
    "resolve_daemon_target",
]
