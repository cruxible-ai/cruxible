"""A once-a-day newer-release notice for a person at an interactive CLI.

After an interactive command, the CLI reads a small local cache and, when it
names a newer ``cruxible`` release than the one running, prints one muted line
on stderr. When the cache is missing or older than 24 hours, the CLI marks it
checked and starts a detached process that asks PyPI's simple index for the
release list (1.5 s timeout) and records the newest; the notice shows on a
later run. The command never waits on the network, and a failed or malformed
answer is ignored.

Nothing runs for ``--json``, ``--offline``, a non-terminal stderr, ``CI``,
``CRUXIBLE_NO_UPDATE_CHECK=1``, ``NO_UPDATE_NOTIFIER=1`` or ``DO_NOT_TRACK=1``,
nor in ``cruxible mcp``, the daemon (``cruxible server ...``) or the SDK.
The request goes to PyPI only and carries no instance, principal or usage data.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

#: PyPI's simple index for the package, asked for its JSON form (PEP 691).
PYPI_SIMPLE_URL = "https://pypi.org/simple/cruxible/"
PYPI_SIMPLE_ACCEPT = "application/vnd.pypi.simple.v1+json"
CACHE_TTL = timedelta(hours=24)
FETCH_TIMEOUT_S = 1.5
#: Bytes of index JSON read at most; the release list is far smaller.
_MAX_INDEX_BYTES = 8 << 20

#: Any of these set to a non-empty value other than 0/false turns the check off.
OPT_OUT_ENV = ("CRUXIBLE_NO_UPDATE_CHECK", "NO_UPDATE_NOTIFIER", "DO_NOT_TRACK")
#: Top-level commands that never check: the MCP server and the daemon.
_SKIPPED_COMMANDS = frozenset({"mcp", "server"})
#: Arguments that turn the check off for one invocation.
_SKIPPED_FLAGS = frozenset({"--json", "--offline"})


@dataclass(frozen=True)
class UpdateCache:
    last_checked_at: datetime
    latest_version: str | None


def cache_path(env: Mapping[str, str] = os.environ) -> Path:
    """``$XDG_CACHE_HOME/cruxible/update-check.json``, else under ``~/.cache``."""

    base = (env.get("XDG_CACHE_HOME") or "").strip()
    root = Path(base) if base and Path(base).is_absolute() else Path.home() / ".cache"
    return root / "cruxible" / "update-check.json"


def read_cache(path: Path) -> UpdateCache | None:
    """The cache, or None when it is missing, unreadable or malformed."""

    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        checked = datetime.fromisoformat(str(raw["last_checked_at"]))
        latest = raw.get("latest_version")
    except (OSError, ValueError, TypeError, KeyError):
        return None
    if checked.tzinfo is None or not (latest is None or isinstance(latest, str)):
        return None
    return UpdateCache(last_checked_at=checked, latest_version=latest)


def write_cache(path: Path, cache: UpdateCache) -> None:
    """Replace the cache atomically; a failure to write is ignored."""

    body = json.dumps(
        {
            "last_checked_at": cache.last_checked_at.isoformat(),
            "latest_version": cache.latest_version,
        }
    )
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        temporary.write_text(body, encoding="utf-8")
        os.replace(temporary, path)
    except OSError:
        return


def _truthy(value: str | None) -> bool:
    return (value or "").strip().lower() not in {"", "0", "false", "no", "off"}


def suppressed(
    *,
    env: Mapping[str, str],
    args: Sequence[str],
    command: str | None,
    stderr_is_terminal: bool,
) -> bool:
    """Whether this invocation skips the check altogether."""

    if not stderr_is_terminal or command is None or command in _SKIPPED_COMMANDS:
        return True
    if _truthy(env.get("CI")) or any(_truthy(env.get(name)) for name in OPT_OUT_ENV):
        return True
    return any(arg in _SKIPPED_FLAGS or arg.startswith("--json=") for arg in args)


def _version(text: str | None) -> Any:
    from packaging.version import InvalidVersion, Version

    if text is None:
        return None
    try:
        return Version(text)
    except InvalidVersion:
        return None


def newer_release(current: str, latest: str | None) -> bool:
    """Whether ``latest`` is a later release than ``current`` (PEP 440 order)."""

    current_version, latest_version = _version(current), _version(latest)
    return (
        current_version is not None
        and latest_version is not None
        and latest_version > current_version
    )


def latest_release(index: object) -> str | None:
    """The newest final release a PEP 691 simple-index page lists with a file not yanked."""

    from packaging.utils import (
        InvalidSdistFilename,
        InvalidWheelFilename,
        parse_sdist_filename,
        parse_wheel_filename,
    )

    if not isinstance(index, Mapping) or not isinstance(index.get("files"), list):
        return None
    best: Any = None
    for item in index["files"]:
        if not isinstance(item, Mapping) or item.get("yanked") not in (None, False):
            continue
        filename = item.get("filename")
        if not isinstance(filename, str):
            continue
        try:
            version = (
                parse_wheel_filename(filename)[1]
                if filename.endswith(".whl")
                else parse_sdist_filename(filename)[1]
            )
        except (InvalidWheelFilename, InvalidSdistFilename):
            continue
        if version.is_prerelease or version.is_devrelease:
            continue
        if best is None or version > best:
            best = version
    return None if best is None else str(best)


def fetch_latest(timeout: float = FETCH_TIMEOUT_S) -> str | None:
    """Ask PyPI for the newest release; None on any failure."""

    import httpx

    try:
        with (
            httpx.Client(timeout=timeout, follow_redirects=False) as client,
            client.stream("GET", PYPI_SIMPLE_URL, headers={"Accept": PYPI_SIMPLE_ACCEPT}) as resp,
        ):
            if resp.status_code != 200:
                return None
            chunks: list[bytes] = []
            total = 0
            for chunk in resp.iter_bytes():
                total += len(chunk)
                if total > _MAX_INDEX_BYTES:
                    return None
                chunks.append(chunk)
        return latest_release(json.loads(b"".join(chunks)))
    except (httpx.HTTPError, ValueError):
        return None


def refresh(
    path: Path,
    *,
    fetch: Callable[[], str | None] = fetch_latest,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> None:
    """Record the newest release PyPI names; keep the last known one when it cannot say."""

    previous = read_cache(path)
    latest = fetch()
    if latest is None and previous is not None:
        latest = previous.latest_version
    write_cache(path, UpdateCache(last_checked_at=now(), latest_version=latest))


def _spawn_refresh(path: Path) -> None:
    """Start the refresh in a detached process the command never waits for."""

    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        return
    options: dict[str, Any] = {
        "cwd": str(path.parent),
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if os.name == "nt":
        options["creationflags"] = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(
            subprocess, "CREATE_NEW_PROCESS_GROUP", 0
        )
    else:
        options["start_new_session"] = True
    try:
        subprocess.Popen(  # noqa: S603 - a fixed module of this package
            [sys.executable, "-P", "-m", "cruxible_core.cli.update_check", str(path)], **options
        )
    except OSError:
        return


def upgrade_command(prefix: str = sys.prefix) -> str:
    """``uv tool upgrade cruxible`` for a uv tool install, else ``pip install -U cruxible``."""

    if "/uv/tools/" in Path(prefix).as_posix() + "/":
        return "uv tool upgrade cruxible"
    return "pip install -U cruxible"


def notice_line(current: str, latest: str, *, prefix: str = sys.prefix) -> str:
    return (
        f"cruxible {latest} available (installed {current}): {upgrade_command(prefix)}; "
        "then cruxible server stop restarts a running daemon"
    )


def after_command(
    *,
    args: Sequence[str],
    command: str | None,
    current: str,
    env: Mapping[str, str] = os.environ,
    stderr_is_terminal: bool | None = None,
    echo: Callable[[str], None] | None = None,
    spawn: Callable[[Path], None] = _spawn_refresh,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> None:
    """Show a known newer release, and start a refresh when the cache is stale.

    Reads one local file; never touches the network itself.
    """

    terminal = sys.stderr.isatty() if stderr_is_terminal is None else stderr_is_terminal
    if suppressed(env=env, args=args, command=command, stderr_is_terminal=terminal):
        return
    path = cache_path(env)
    cache = read_cache(path)
    if cache is not None and cache.latest_version is not None:
        if newer_release(current, cache.latest_version):
            if echo is None:
                import click

                click.echo(
                    click.style(notice_line(current, cache.latest_version), dim=True), err=True
                )
            else:
                echo(notice_line(current, cache.latest_version))
    moment = now()
    if cache is not None and timedelta(0) <= moment - cache.last_checked_at < CACHE_TTL:
        return
    # Marked checked first, so concurrent or failing runs start at most one
    # refresh a day; the refresh keeps the last known release on failure.
    write_cache(
        path,
        UpdateCache(
            last_checked_at=moment,
            latest_version=None if cache is None else cache.latest_version,
        ),
    )
    spawn(path)


if __name__ == "__main__":  # the detached refresh
    if len(sys.argv) == 2:
        refresh(Path(sys.argv[1]))
