"""Shared dispatch and formatting helpers for the CLI."""

from __future__ import annotations

import functools
import json
import os
import re
import shlex
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, NoReturn, TypeVar, cast

import click

from cruxible_core.cli.context import (
    CliContextState,
    clear_cli_context,
    load_cli_context,
    normalized_transport,
    principal_binding,
    save_cli_context,
)
from cruxible_core.cli.handles import human_text
from cruxible_core.server.config import get_runtime_bearer_token

if TYPE_CHECKING:
    from cruxible_client import CruxibleClient
    from cruxible_client.transport.lifecycle import DaemonLifecycleClient
    from cruxible_core.server.bootstrap_secret import LocalOperatorKey


def _cruxible_client_cls() -> type[CruxibleClient]:
    cached = globals().get("CruxibleClient")
    if cached is not None:
        return cast("type[CruxibleClient]", cached)
    from cruxible_client import CruxibleClient as cls

    globals()["CruxibleClient"] = cls
    return cls


def _lifecycle_client_cls() -> type[DaemonLifecycleClient]:
    cached = globals().get("DaemonLifecycleClient")
    if cached is not None:
        return cast("type[DaemonLifecycleClient]", cached)
    from cruxible_client.transport.lifecycle import DaemonLifecycleClient as cls

    globals()["DaemonLifecycleClient"] = cls
    return cls


def _client_compatibility() -> Any:
    cached = globals().get("client_compatibility")
    if cached is not None:
        return cached
    import cruxible_client.compatibility as mod

    globals()["client_compatibility"] = mod
    return mod


def __getattr__(name: str) -> Any:
    if name == "CruxibleClient":
        return _cruxible_client_cls()
    if name == "DaemonLifecycleClient":
        return _lifecycle_client_cls()
    if name == "client_compatibility":
        return _client_compatibility()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


LocalResultT = TypeVar("LocalResultT")
RemoteResultT = TypeVar("RemoteResultT")

SERVER_MODE_REQUIRED_MESSAGE = (
    "Server mode is required. Set CRUXIBLE_SERVER_SOCKET or CRUXIBLE_SERVER_URL."
)


#: Set to 1/true/yes/on to stop the CLI from starting a local daemon (also
#: ``--no-autostart``); tests and CI set it globally.
NO_AUTOSTART_ENV = "CRUXIBLE_NO_AUTOSTART"


def no_daemon_message(command_name: str) -> str:
    """Why a command that needs a daemon found none, and how to give it one."""

    from cruxible_core.errors import CoreError
    from cruxible_core.mcp.daemon import default_socket_path
    from cruxible_core.server.config import get_server_state_root

    try:
        state_root = get_server_state_root()
    except CoreError:
        socket = "<CRUXIBLE_STATE_ROOT>/run/daemon.sock"
    else:
        from cruxible_core.cli.commands.server import _starting_daemon_note

        starting = _starting_daemon_note(state_root)
        if starting is not None:
            return starting
        socket = str(default_socket_path(state_root))
    return (
        f"{command_name} needs server mode: the CLI sends the command to a running "
        "Cruxible daemon, which holds the state; nothing runs in this process. No daemon "
        "was found: no --server-socket/--server-url, no CRUXIBLE_SERVER_SOCKET/"
        f"CRUXIBLE_SERVER_URL, no remembered context, and none answering at {socket}. "
        f"Start one with `cruxible server start --socket {socket}` (the CLI and an MCP "
        f"adapter start one there by themselves unless --no-autostart or {NO_AUTOSTART_ENV} "
        "turns that off), or pass --server-socket PATH."
    )


def autostart_disabled() -> bool:
    """Whether this invocation may not start a local daemon (``--no-autostart`` or env)."""

    if _root_ctx_obj().get("no_autostart"):
        return True
    return os.environ.get(NO_AUTOSTART_ENV, "").strip().lower() in {"1", "true", "yes", "on"}


def _same_socket(left: str, right: Path) -> bool:
    try:
        return Path(left).expanduser().resolve(strict=False) == right.resolve(strict=False)
    except (OSError, RuntimeError):
        return False


def _store_probed_version(
    obj: dict[str, Any],
    payload: dict[str, Any] | None,
    *,
    server_url: str | None = None,
    server_socket: str | None = None,
) -> None:
    if payload is None or not isinstance(payload.get("version"), str):
        return
    from cruxible_core.mcp import daemon

    daemon.consume_probed_version(server_url=server_url, server_socket=server_socket)
    obj["_probed_version"] = payload
    obj["_probed_version_transport"] = (server_url, server_socket)


def pop_probed_version(
    obj: dict[str, Any],
    *,
    server_url: str | None = None,
    server_socket: str | None = None,
) -> dict[str, Any] | None:
    """Consume a cached ``/version`` probe captured earlier in this CLI invocation."""

    transport = obj.get("_probed_version_transport")
    payload = obj.get("_probed_version")
    if isinstance(payload, dict) and transport == (server_url, server_socket):
        obj.pop("_probed_version", None)
        obj.pop("_probed_version_transport", None)
        return payload
    if "cruxible_core.mcp.daemon" not in sys.modules:
        return None
    from cruxible_core.mcp import daemon

    return daemon.consume_probed_version(server_url=server_url, server_socket=server_socket)


def ensure_cli_daemon() -> bool:
    """Give this invocation a daemon: start the local one when it targets nothing answering.

    Only the default local socket (``<state root>/run/daemon.sock``) is ever
    started, and only when nothing names another transport: a ``--server-url``
    or TCP target, or a socket that is not the default, keeps today's refusal.
    The start is the MCP adapter's (`cruxible_core.mcp.daemon.ensure_local_daemon`:
    reuse a live daemon holding the state root, else the installed user
    service, else ``cruxible server start`` detached), and one line on standard
    error says so; ``cruxible server stop`` stops it. Returns whether a
    transport is selected afterwards. Commands that need a daemon call this
    (``_get_client`` does); ``cruxible console`` can too.
    """

    obj = _root_ctx_obj()
    if obj.get("server_url"):
        return True
    socket = obj.get("server_socket")
    if click.get_current_context(silent=True) is None:
        return bool(socket)
    if obj.get("_daemon_ensured"):
        return bool(socket)
    obj["_daemon_ensured"] = True
    if autostart_disabled():
        return bool(socket)
    if socket:
        from cruxible_client.contracts.workspace_layout import daemon_state_root

        try:
            default = daemon_state_root(os.environ) / "run" / "daemon.sock"
        except (OSError, ValueError):
            default = None
        if default is not None and not _same_socket(str(socket), default):
            return True
    from cruxible_core.errors import CoreError
    from cruxible_core.mcp import daemon
    from cruxible_core.server.config import get_server_state_root

    try:
        state_root = get_server_state_root()
    except CoreError:
        return bool(socket)
    default = daemon.default_socket_path(state_root)
    if socket and not _same_socket(str(socket), default):
        return True
    if socket:
        if obj.get("target_transport_source") == "state_root":
            cached = daemon.consume_probed_version(server_socket=str(socket))
            _store_probed_version(obj, cached, server_socket=str(socket))
            return True
        answered, probed = daemon.probe_daemon_version(server_socket=str(socket))
        if answered:
            _store_probed_version(obj, probed, server_socket=str(socket))
            return True
    try:
        target = daemon.ensure_local_daemon(state_root, environ=os.environ)
    except daemon.DaemonUnavailableError as exc:
        raise click.UsageError(str(exc)) from exc
    obj["server_url"] = target.server_url
    obj["server_socket"] = target.server_socket
    _store_probed_version(
        obj,
        target.version_payload,
        server_url=target.server_url,
        server_socket=target.server_socket,
    )
    if target.source == "started":
        obj["target_transport_source"] = "autostart"
        click.echo(
            f"Started a Cruxible daemon on {target.label} (state root {state_root}); "
            "`cruxible server stop` stops it.",
            err=True,
        )
    elif target.source == "service":
        obj["target_transport_source"] = "autostart"
        click.echo(
            f"Started the installed Cruxible service on {target.label} (state root {state_root}).",
            err=True,
        )
    else:
        obj["target_transport_source"] = "state_root"
    return True


json_option = click.option(
    "--json",
    "output_json",
    is_flag=True,
    default=False,
    help="Output as JSON.",
)


#: ``ctx.meta`` keys: whether this invocation offers to commit its preview, and
#: the coordinate a preview answered with when it does.
_COMMIT_OFFER_KEY = "cruxible.change_control.offer_commit"
_COMMIT_PIN_KEY = "cruxible.change_control.preview_pin"


def _interactive_terminal() -> bool:
    """Whether a person is at this invocation: standard input and output are both a TTY."""

    return sys.stdin.isatty() and sys.stdout.isatty()


def _can_confirm() -> bool:
    """Whether a prompt on standard error can be answered: stdin and stderr are a TTY.

    A command whose prompt goes to stderr keeps stdout for its output (``--json``
    piped elsewhere), so only the prompt's own streams need a person.
    """

    return sys.stdin.isatty() and sys.stderr.isatty()


#: Commands decorated with ``change_control_options`` that commit directly by default.
_DIRECT_COMMIT_COMMANDS: frozenset[tuple[str, ...]] = frozenset(
    {
        ("line", "enable"),
        ("line", "disable"),
        ("proposal", "readmit"),
        ("proposal", "withdraw"),
        ("proposal", "reject"),
        ("provider", "install"),
        ("ledger", "publish"),
        ("host", "create"),
        ("workspace", "attach"),
        ("workspace", "detach"),
        ("credential", "mint"),
        ("credential", "claim-bootstrap"),
        ("credential", "recover-admin"),
        ("block", "depublish"),
        ("block", "detach"),
    }
)


#: Commands decorated with ``change_control_options`` that accept ``--yes`` alongside ``--json``
#: as explicit non-interactive confirmation.
_YES_WITH_JSON_COMMANDS: frozenset[tuple[str, ...]] = frozenset(
    {
        ("provider", "publish"),
    }
)


def _ctx_command_path(ctx: click.Context) -> tuple[str, ...]:
    names: list[str] = []
    current: click.Context | None = ctx
    while current is not None and current.parent is not None:
        if current.command.name:
            names.append(current.command.name)
        current = current.parent
    return tuple(reversed(names))


def change_control_options(fn: Callable[..., Any]) -> Callable[..., Any]:
    """``--dry-run/--commit``, ``--at`` and ``--yes``: the R12 change control on every change.

    Neither flag: the operation's default (a change derived across several
    artifacts, or one that cannot be undone, previews). ``--commit --at OID``
    commits exactly the preview that answered at OID.

    At an interactive terminal (no ``--json``), a change that previews by
    default renders the preview and asks ``Commit this change? [y/N]``; yes
    commits against the exact coordinate the preview answered with, and so
    refuses the same way ``--commit --at OID`` would if that state moved.
    ``--yes`` commits the preview without asking; with ``--commit`` it is a
    no-op, since ``--commit`` already commits. Anywhere else the preview
    prints the ``--commit --at`` hint, unchanged.
    """

    @functools.wraps(fn)
    def run(*args: Any, **kwargs: Any) -> Any:
        yes = bool(kwargs.pop("yes", False))
        output_json = bool(kwargs.get("output_json", False))
        if yes and kwargs.get("dry_run") is False:
            # --commit already commits without a preview to confirm: --yes adds nothing.
            yes = False
        ctx = click.get_current_context()
        path = _ctx_command_path(ctx)
        if yes and path in _DIRECT_COMMIT_COMMANDS:
            if kwargs.get("dry_run") is True:
                raise click.UsageError("--yes commits a change; drop --dry-run")
            # Direct-commit commands have no preview prompt to confirm: --yes is a no-op.
            yes = False
        if yes and output_json:
            if path in _YES_WITH_JSON_COMMANDS:
                if kwargs.get("dry_run") is not None:
                    raise click.UsageError("--yes commits a change; drop --dry-run")
                kwargs["dry_run"] = False
                yes = False
            else:
                cmd = " ".join(("cruxible", *path)) if path else "cruxible"
                raise click.UsageError(
                    "--yes renders a human preview and then commits it, so --yes cannot be "
                    "combined with --json.\n"
                    f"Repair: preview with `{cmd} --json`, "
                    "then commit with `--commit --at OID --json`"
                )
        if yes and kwargs.get("dry_run") is not None:
            raise click.UsageError(
                "--yes commits a change that previews by default; drop --dry-run"
            )
        offer = kwargs.get("dry_run") is None and not output_json
        offer = offer and (yes or _interactive_terminal())
        ctx.meta[_COMMIT_OFFER_KEY] = offer
        ctx.meta.pop(_COMMIT_PIN_KEY, None)
        result = fn(*args, **kwargs)
        ctx.meta[_COMMIT_OFFER_KEY] = False
        pin = ctx.meta.pop(_COMMIT_PIN_KEY, None)
        if not offer or pin is None:
            return result
        if not yes and not click.confirm("Commit this change?", default=False):
            click.echo(f"Not committed. Commit it later: rerun with --commit --at {pin}")
            _echo_commit_command(pin)
            return result
        return fn(*args, **{**kwargs, "dry_run": False, "at": pin})

    command = click.option(
        "--yes",
        "yes",
        is_flag=True,
        default=False,
        help=(
            "Commit the preview without asking (a change that previews by default); "
            "at an interactive terminal it otherwise asks."
        ),
    )(run)
    command = click.option(
        "--at",
        "at",
        default=None,
        metavar="OID",
        help=(
            "The coordinate a preview answered with (a git oid, or for operational state "
            "its digest); the commit refuses if that state moved since. Required to commit "
            "a change that cannot be undone."
        ),
    )(command)
    return click.option(
        "--dry-run/--commit",
        "dry_run",
        default=None,
        help=(
            "--dry-run: run every check and write nothing. --commit: make the change. "
            "Default: preview a change derived across several artifacts or one that "
            "cannot be undone; commit anything else."
        ),
    )(command)


def echo_preview_next(status: str, coordinate: Any) -> None:
    """After a preview, say nothing was written and how to commit exactly it.

    When the invocation offers to commit its preview (an interactive terminal,
    or ``--yes``), the pin is handed to ``change_control_options``, which asks
    once the command has rendered everything.
    """

    if not status.startswith("would_") or coordinate is None:
        return
    # An accepted coordinate pins by its git oid; operational state by its digest.
    pin = getattr(coordinate, "git_oid", None) or getattr(coordinate, "digest", None)
    if pin is None:
        return
    click.echo(f"Preview at {pin}; nothing was written.")
    if status == "would_block" or status == "would_refuse":
        return
    ctx = click.get_current_context(silent=True)
    if ctx is not None and ctx.meta.get(_COMMIT_OFFER_KEY):
        ctx.meta[_COMMIT_PIN_KEY] = pin
        return
    click.echo(f"Commit it: rerun the same command with --commit --at {pin}")
    _echo_commit_command(pin)


#: Change-control parameters the follow-up command spells itself.
_CHANGE_CONTROL_PARAMS = frozenset({"dry_run", "at", "yes", "output_json"})

_RERUN_ROOT_SELECTORS = (
    ("server_url", "--server-url"),
    ("server_socket", "--server-socket"),
    ("instance_id", "--instance-id"),
    ("principal_id", "--principal-id"),
    ("env_file", "--env-file"),
)


def _rerun_selectors() -> list[str]:
    """The non-secret root selectors given on this command line, as argv tokens."""

    ctx = click.get_current_context(silent=True)
    if ctx is None:
        return []
    root = ctx.find_root()
    argv: list[str] = []
    for name, flag in _RERUN_ROOT_SELECTORS:
        if root.get_parameter_source(name) != click.core.ParameterSource.COMMANDLINE:
            continue
        value = root.params.get(name)
        if value not in (None, ""):
            argv.extend([flag, str(value)])
    if root.get_parameter_source(
        "no_workspace"
    ) == click.core.ParameterSource.COMMANDLINE and root.params.get("no_workspace"):
        argv.append("--no-workspace")
    return argv


def commit_command(pin: str) -> str | None:
    """This invocation as the exact command that commits its preview at ``pin``.

    The root selectors it was given (instance, daemon, principal), the command
    path, and every argument and option given on the command line, then
    ``--commit --at PIN``. Hidden-input and secret-named options are left out.
    None outside a click command.
    """

    ctx = click.get_current_context(silent=True)
    if ctx is None:
        return None

    chain: list[click.Context] = []
    node: click.Context | None = ctx
    while node is not None:
        chain.append(node)
        node = node.parent
    path = [item.info_name or "" for item in reversed(chain)][1:]
    argv = ["cruxible", *_rerun_selectors(), *path]
    for param in ctx.command.params:
        name = param.name or ""
        if name in _CHANGE_CONTROL_PARAMS or ctx.get_parameter_source(name) != (
            click.core.ParameterSource.COMMANDLINE
        ):
            continue
        value = ctx.params.get(name)
        values: tuple[Any, ...] = (
            tuple(value or ()) if param.multiple or param.nargs != 1 else (value,)
        )
        if isinstance(param, click.Argument):
            argv.extend(str(item) for item in values)
            continue
        if not isinstance(param, click.Option) or param.hide_input:
            continue
        if any(word in name for word in ("secret", "token", "password")):
            continue
        if param.is_flag:
            if value:
                argv.append(param.opts[0])
            elif param.secondary_opts:
                argv.append(param.secondary_opts[0])
            continue
        for item in values:
            argv.extend([param.opts[0], str(item)])
    return shlex.join([*argv, "--commit", "--at", pin])


def _echo_commit_command(pin: str) -> None:
    command = commit_command(pin)
    if command is not None:
        click.echo(f"  {command}")


brief_option = click.option(
    "--brief",
    "output_brief",
    is_flag=True,
    default=False,
    help="Render only the outcome, the ids, and the command to run next.",
)


def _emit_brief(
    *,
    outcome: str,
    ids: Mapping[str, str | None],
    next_command: str | None,
    reason: str | None = None,
) -> None:
    """Render the three things a caller acts on: what happened, what to name, what to run.

    Full JSON stays the default because it is the record; this is the read.
    """

    # Ids print as 12-hex handles (whole under --full-ids); a named sha256 id is
    # shortened wherever the next command repeats it.
    digests = tuple(value for value in ids.values() if value)
    click.echo(f"outcome: {outcome}")
    for label, value in ids.items():
        if value:
            click.echo(human_text(f"{label}: {value}", digests))
    if reason:
        click.echo(f"reason: {reason}")
    click.echo(
        human_text(f"next: {next_command}", digests) if next_command else "next: nothing to run"
    )


def _echo_refusal(
    where: str,
    *,
    code: str,
    message: str,
    change: int | None = None,
    candidates: tuple[str, ...] = (),
    repair: str | None = None,
) -> None:
    """Render one refusal as value writes do: where, code and message, nearest, repair."""

    click.echo(f"refused ({where})", err=True)
    at = "" if change is None else f" (change {change})"
    click.echo(f"{code}{at}: {message}", err=True)
    if candidates:
        click.echo(f"  nearest: {', '.join(candidates)}", err=True)
    if repair:
        click.echo(f"  repair: {repair}", err=True)


_CODED_MESSAGE_RE = re.compile(r"^(cruxible\.[a-z0-9_.-]+):\s*(.*)$", re.DOTALL)


def _refusal_error_payload(
    exc: Exception,
    *,
    default_code: str = "cruxible.cli.refused",
    default_repair: str | None = None,
) -> dict[str, Any]:
    """Build a structured, actionable JSON refusal envelope from a client/core exception."""

    from cruxible_client.contracts.repairs import (
        UNDECLARED_HAND_EDIT_CHANGE,
        HandEditRepair,
        RepairOperation,
    )
    from cruxible_core.cli.main import cli_repair_line

    raw_message = str(exc)
    raw_code = getattr(exc, "error_code", None)
    if not isinstance(raw_code, str) or not raw_code:
        raw_code = getattr(exc, "code", None)
    code_match = _CODED_MESSAGE_RE.match(raw_message)
    if isinstance(raw_code, str) and raw_code:
        code = raw_code
    elif code_match is not None:
        code = code_match.group(1)
    else:
        code = default_code

    message = raw_message
    if message.startswith(f"{code}:"):
        message = message.removeprefix(f"{code}:").lstrip()

    repairs: list[str] = []

    def _add_repair(text: str | None) -> None:
        if isinstance(text, str):
            cleaned = text.strip()
            if cleaned and cleaned != UNDECLARED_HAND_EDIT_CHANGE and cleaned not in repairs:
                repairs.append(cleaned)

    for cmd in getattr(exc, "repair_commands", ()):
        _add_repair(str(cmd))

    served = getattr(exc, "repair", None)
    if isinstance(served, RepairOperation):
        _add_repair(cli_repair_line(served))

    served_line = getattr(exc, "repair_line", None)
    if isinstance(served_line, str) and served_line:
        _add_repair(served_line)

    if isinstance(served, HandEditRepair):
        _add_repair(served.hand_edit.required_change)

    if not repairs:
        _add_repair(default_repair)

    for candidate_repair in (
        served_line if isinstance(served_line, str) else None,
        served.hand_edit.required_change if isinstance(served, HandEditRepair) else None,
    ):
        if not candidate_repair:
            continue
        if message.endswith(f" {candidate_repair}"):
            message = message.removesuffix(f" {candidate_repair}").rstrip()
        elif message.endswith(f". {candidate_repair}"):
            message = message.removesuffix(f". {candidate_repair}").rstrip()

    raw_context = getattr(exc, "context", None)
    context: dict[str, Any] = dict(raw_context) if isinstance(raw_context, Mapping) else {}
    for attr in ("field_path", "law_code", "dependent_identity", "dependent_path"):
        val = getattr(exc, attr, None)
        if val is not None and attr not in context:
            context[attr] = val

    candidates_raw = getattr(exc, "candidates", ()) or context.pop("candidates", ())
    if not candidates_raw:
        candidates_raw = context.pop("nearest", ())
    candidates = [str(item) for item in candidates_raw] if candidates_raw else []
    context.pop("repair_line", None)
    context.pop("repair_commands", None)

    raw_errors = getattr(exc, "errors", ())
    errors = [str(item) for item in raw_errors] if raw_errors else []

    payload: dict[str, Any] = {
        "status": "refused",
        "refused": True,
        "error_code": code,
        "message": message or raw_message,
    }
    if repairs:
        payload["repair"] = repairs[0]
        if len(repairs) > 1:
            payload["repairs"] = repairs
    if candidates:
        payload["candidates"] = candidates
    if errors:
        payload["errors"] = errors
    if context:
        payload["context"] = context
    return payload


def _emit_json_refusal(
    *,
    code: str,
    message: str,
    repair: str | None = None,
    errors: Sequence[str] = (),
    context: Mapping[str, Any] | None = None,
    exit_code: int = 1,
) -> NoReturn:
    """Emit a structured JSON refusal to stdout, preserving Click usage exits."""

    payload: dict[str, Any] = {
        "status": "refused",
        "refused": True,
        "error_code": code,
        "message": message,
    }
    if repair:
        payload["repair"] = repair
    if errors:
        payload["errors"] = list(errors)
    if context:
        payload["context"] = dict(context)
    _emit_json(payload)
    raise SystemExit(exit_code)


def _emit_json_refusal_error(
    exc: Exception,
    *,
    default_code: str = "cruxible.cli.refused",
    default_repair: str | None = None,
) -> NoReturn:
    """Emit a structured JSON refusal envelope for ``exc`` to stdout and exit 1."""

    _emit_json(
        _refusal_error_payload(
            exc,
            default_code=default_code,
            default_repair=default_repair,
        )
    )
    raise SystemExit(1)


def _root_ctx_obj() -> dict[str, Any]:
    ctx = click.get_current_context(silent=True)
    if ctx is None:
        return {}
    root = ctx.find_root()
    root.ensure_object(dict)
    return cast(dict[str, Any], root.obj)


def _json_compact_enabled() -> bool:
    obj = _root_ctx_obj()
    if obj.get("json_pretty"):
        return False
    context_value = obj.get("json_compact")
    if context_value is not None:
        return bool(context_value)
    pretty_env = os.environ.get("CRUXIBLE_JSON_PRETTY", "").strip().lower()
    if pretty_env in {"1", "true", "yes", "on"}:
        return False
    compact_env = os.environ.get("CRUXIBLE_JSON_COMPACT", "").strip().lower()
    if compact_env in {"0", "false", "no", "off"}:
        return False
    return True


def _emit_json(
    data: Any,
    *,
    sort_keys: bool = False,
    category: str = "output",
    slug: str | None = None,
    inline: bool = False,
    pretty: bool = False,
    allow_export: bool = False,
) -> None:
    from cruxible_client.contracts.primitives import compact_json
    from cruxible_core.cli.inspect_export import (
        CLI_INLINE_MAX_BYTES,
        export_json_payload,
        inline_output_enabled,
        inspect_workspace_root,
    )

    use_compact = _json_compact_enabled() and not pretty
    compact_text = compact_json(data, default=str, sort_keys=sort_keys)
    if (
        allow_export
        and not inline_output_enabled(flag=inline)
        and len(compact_text.encode("utf-8")) > CLI_INLINE_MAX_BYTES
    ):
        workspace = inspect_workspace_root()
        if workspace is not None:
            ctx = click.get_current_context(silent=True)
            default_slug = (ctx.info_name if ctx and ctx.info_name else "output") or "output"
            try:
                receipt = export_json_payload(
                    data,
                    workspace=workspace,
                    category=category,
                    slug=slug or default_slug,
                )
            except OSError as exc:
                raise click.ClickException(
                    f"refusing to write inspect export under .cruxible/inspect/: {exc}"
                ) from exc
            if use_compact:
                click.echo(compact_json(receipt, default=str, sort_keys=sort_keys))
            else:
                click.echo(json.dumps(receipt, indent=2, sort_keys=sort_keys, default=str))
            return
    if use_compact:
        click.echo(compact_text)
        return
    click.echo(json.dumps(data, indent=2, sort_keys=sort_keys, default=str))


def _transport_target(obj: Mapping[str, Any]) -> str | None:
    return normalized_transport(obj.get("server_url"), obj.get("server_socket"))


def _target_source_qualifier(instance_source: str, transport_source: str) -> str:
    if instance_source == transport_source:
        return instance_source
    return f"instance={instance_source}, transport={transport_source}"


def _echo_target(message: str) -> None:
    ctx = click.get_current_context(silent=True)
    if ctx is not None and (ctx.params.get("output_json") or _root_ctx_obj().get("quiet")):
        return
    click.echo(message, err=True)


def _echo_active_write_target(
    *,
    instance_id: str | None = None,
    instance_source: str | None = None,
) -> None:
    obj = _root_ctx_obj()
    transport = _transport_target(obj)
    selected = instance_id or obj.get("instance_id")
    if transport is not None and selected:
        qualifier = _target_source_qualifier(
            instance_source or str(obj.get("target_instance_source") or "explicit"),
            str(obj.get("target_transport_source") or "explicit"),
        )
        _echo_target(f"target: {selected} @ {transport} ({qualifier})")


def _echo_creation_write_target(params: Mapping[str, Any]) -> None:
    obj = _root_ctx_obj()
    transport = _transport_target(obj)
    if transport is not None:
        target = params.get("instance_id") or "<new Cruxible host>"
        transport_source = str(obj.get("target_transport_source") or "explicit")
        _echo_target(f"target: {target} @ {transport} (transport={transport_source})")


def _echo_write_target(mode: str, params: Mapping[str, Any]) -> None:
    if mode == "active":
        _echo_active_write_target()
        return
    if mode == "create":
        _echo_creation_write_target(params)
        return
    raise AssertionError(f"Unknown write target mode: {mode}")


def _echo_explicit_write_target(instance_id: str, location: str | Path) -> None:
    _echo_target(f"target: {instance_id} @ {Path(location).expanduser().resolve()} (explicit)")


def _get_client() -> CruxibleClient | None:
    obj = _root_ctx_obj()
    if not obj.get("no_autostart_here"):
        ensure_cli_daemon()
    server_url = obj.get("server_url")
    server_socket = obj.get("server_socket")
    if not server_url and not server_socket:
        return None
    refused = obj.get("folder_identity_refused")
    if refused is not None:
        raise refused
    client_cls = _cruxible_client_cls()
    client = obj.get("_client")
    if isinstance(client, client_cls):
        if obj.get("_client_principal_id") == obj.get("principal_id"):
            return client
        # The command now acts as another principal (init retargeted to another
        # folder): a client never carries the previous one's identity.
        client.close()
        obj.pop("_client", None)
    client = client_cls(
        base_url=server_url,
        socket_path=server_socket,
        token=get_runtime_bearer_token(),
        principal_id=obj.get("principal_id"),
    )
    probed_version = pop_probed_version(obj, server_url=server_url, server_socket=server_socket)
    try:
        compat = _client_compatibility()
        if probed_version is not None:
            compat.check_daemon_compatibility(client, version_payload=probed_version)
        else:
            compat.check_daemon_compatibility(client)
        _verify_folder_identity(obj, client)
    except Exception:
        client.close()
        raise
    obj["_client"] = client
    obj["_client_principal_id"] = obj.get("principal_id")
    return client


def _verify_folder_identity(obj: dict[str, Any], client: CruxibleClient) -> None:
    """Check the folder record this command acts by, before its first daemon call.

    The MCP server's check (`check_folder_identity`): key custody, the daemon's
    principal registry, the key's public half. A refusal sticks for the rest of
    the command, so no later call acts as the record's principal either.
    """

    pending = obj.get("folder_identity")
    if pending is None:
        return
    from cruxible_client.authoring.folder_identity import (
        FolderIdentityRefused,
        check_folder_identity,
    )
    from cruxible_client.contracts.workspace_root import containing_git_workspace_root

    record, path, folder = pending
    git_root = containing_git_workspace_root(folder)
    roots = (folder,) if git_root is None or git_root == folder else (folder, git_root)
    try:
        check_folder_identity(record, path=path, client=client, forbidden_roots=roots)
    except FolderIdentityRefused as refused:
        obj["folder_identity_refused"] = refused
        raise
    obj.pop("folder_identity", None)


def _set_aside_folder_identity() -> Exception | None:
    """For `cruxible init`, which repairs a folder: check its record, never refuse on it.

    Returns the record's refusal (to report), or None when there is no record
    or it checks out. Later daemon calls in this command no longer check it.
    """

    obj = _root_ctx_obj()
    refused = obj.pop("folder_identity_refused", None)
    pending = obj.pop("folder_identity", None)
    if refused is not None or pending is None:
        return cast("Exception | None", refused)
    client = _get_client()
    if client is None:
        return None
    from cruxible_client.authoring.folder_identity import FolderIdentityRefused

    obj["folder_identity"] = pending
    try:
        _verify_folder_identity(obj, client)
    except FolderIdentityRefused as refusal:
        obj.pop("folder_identity_refused", None)
        obj.pop("folder_identity", None)
        return refusal
    return None


def _get_lifecycle_client(state_root: Path | None = None) -> DaemonLifecycleClient | None:
    """An unchecked client whose interface only permits lifecycle endpoints.

    ``state_root`` is where the local daemon keeps its bootstrap secret, when it
    is not the configured one (``server start --state-root``).
    """
    obj = _root_ctx_obj()
    server_url = obj.get("server_url")
    server_socket = obj.get("server_socket")
    if not server_url and not server_socket:
        return None
    lifecycle_cls = _lifecycle_client_cls()
    client = obj.get("_lifecycle_client")
    if isinstance(client, lifecycle_cls):
        return client
    token = get_runtime_bearer_token()
    key = (
        None
        if token is not None
        else _local_operator_key(
            server_url=server_url, server_socket=server_socket, state_root=state_root
        )
    )
    client = lifecycle_cls(
        base_url=server_url,
        socket_path=server_socket,
        token=token,
        operator_secret=None if key is None else key.secret,
        operator_boot_id=None if key is None else key.boot_id,
    )
    obj["_lifecycle_client"] = client
    return client


def _local_operator_key(
    *, server_url: str | None, server_socket: str | None, state_root: Path | None = None
) -> LocalOperatorKey | None:
    """The bootstrap secret and boot id of the local daemon this command targets.

    Lifecycle commands (`server status`, `restart`, `stop`) fall back to it when
    no bearer token is configured, so a local restart needs no credential typed
    in. It keys a per-request MAC, bound to the boot id the live daemon wrote in
    its lock record, and never goes on the wire. It is read only while a live
    daemon holds the state-root lock on this exact transport.
    """

    from cruxible_core.errors import CoreError
    from cruxible_core.server.bootstrap_secret import read_local_operator_key
    from cruxible_core.server.config import get_server_state_root

    if state_root is None:
        try:
            state_root = get_server_state_root()
        except CoreError:
            return None
    return read_local_operator_key(
        state_root.expanduser().resolve(), server_url=server_url, server_socket=server_socket
    )


def _current_cli_context() -> CliContextState:
    obj = _root_ctx_obj()
    return CliContextState(
        server_url=obj.get("server_url"),
        server_socket=obj.get("server_socket"),
        instance_id=obj.get("instance_id"),
        instance_transport=obj.get("instance_transport"),
    )


@dataclass(frozen=True)
class ActiveInstanceChange:
    previous: str | None
    current: str


def _activate_server_instance(instance_id: str) -> ActiveInstanceChange | None:

    state = _current_cli_context()
    if not state.server_url and not state.server_socket:
        return None
    save_cli_context(
        replace(
            load_cli_context(),
            server_url=state.server_url,
            server_socket=state.server_socket,
            instance_id=instance_id,
            instance_transport=(
                state.server_url.rstrip("/")
                if state.server_url
                else (
                    f"unix://{Path(state.server_socket).expanduser().resolve()}"
                    if state.server_socket
                    else None
                )
            ),
        )
    )
    _root_ctx_obj()["instance_id"] = instance_id
    return ActiveInstanceChange(previous=state.instance_id, current=instance_id)


def _persist_cli_context(
    *,
    server_url: str | None,
    server_socket: str | None,
    instance_id: str | None,
    instance_transport: str | None = None,
) -> None:
    """Remember transport and instance; the principals the context knows are kept."""

    save_cli_context(
        replace(
            load_cli_context(),
            server_url=server_url,
            server_socket=server_socket,
            instance_id=instance_id,
            instance_transport=instance_transport,
        )
    )


def _remember_principal_settings(
    instance_id: str, principal_id: str, settings_path: Path, *, activate: bool
) -> None:
    """Remember a principal's settings file so the CLI can load it (and act as it)."""

    transport = _transport_target(_root_ctx_obj())
    if transport is None:  # pragma: no cover - settings are written only in server mode
        return
    save_cli_context(
        load_cli_context().remember_principal(
            principal_binding(transport, instance_id),
            principal_id,
            settings_path,
            activate=activate,
        )
    )


def _clear_persisted_cli_context() -> None:
    clear_cli_context()


def _load_persisted_cli_context() -> CliContextState:
    return load_cli_context()


def _dispatch_cli(
    remote_call: Callable[[CruxibleClient], RemoteResultT],
    local_call: Callable[[], LocalResultT],
    *,
    allow_local: bool = True,
    command_name: str | None = None,
) -> RemoteResultT | LocalResultT:
    client = _get_client()
    if client is not None:
        return remote_call(client)
    if not allow_local:
        raise click.UsageError(no_daemon_message(command_name or "this command"))
    if _root_ctx_obj().get("require_server"):
        raise click.UsageError(SERVER_MODE_REQUIRED_MESSAGE)
    return local_call()


def _require_instance_id() -> str:
    instance_id = _root_ctx_obj().get("instance_id")
    if not instance_id:
        obj = _root_ctx_obj()
        if mismatch := obj.get("context_instance_transport_mismatch"):
            raise click.UsageError(str(mismatch))
        source = _target_source_qualifier(
            str(obj.get("target_instance_source") or "local"),
            str(obj.get("target_transport_source") or "local"),
        )
        raise click.UsageError(
            f"--instance-id is required in server mode (target source: {source})"
        )
    return str(instance_id)
