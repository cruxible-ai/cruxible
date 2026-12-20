"""CLI entry point and error handling."""

from __future__ import annotations

import dataclasses
import functools
import importlib
import os
import shlex
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, NoReturn, cast

import click

from cruxible_core.cli.context import (
    CliContextState,
    load_cli_context,
    normalized_transport,
    principal_binding,
)
from cruxible_core.errors import ConfigError

if TYPE_CHECKING:
    import httpx

    from cruxible_client.contracts.repairs import RepairOperation


# Authoritative CLI inventory for commands that write authoritative state or
# write an artifact from a selected instance. ``handle_errors`` consults this
# mapping immediately before invoking the command callback, which keeps target
# visibility centralized and leaves every unlisted read command silent.
#
# Modes:
# - active: acts on the selected instance.
# - create: creates/restores an instance and therefore has no instance ID yet.
# - manual: the command resolves its target from command-specific inputs and
#   emits the notice itself immediately before the write.
MUTATING_COMMAND_TARGETS: dict[tuple[str, ...], str] = {
    ("host", "create"): "create",
    ("workspace", "attach"): "manual",
    ("workspace", "detach"): "manual",
    ("floor", "delivery"): "manual",
    ("init",): "active",
    ("instance", "decommission"): "active",
    ("instance", "rebuild-next"): "active",
    ("body", "store"): "active",
    ("provider", "install"): "active",
    ("provider", "move"): "active",
    ("provider", "publish"): "active",
    ("provider", "retire"): "active",
    ("kit", "add"): "active",
    ("kit", "remove"): "active",
    ("ledger", "set-mirror"): "active",
    ("ledger", "publish"): "active",
    ("document", "propose"): "active",
    ("claim-type", "migrate"): "active",
    ("claim-type", "retire"): "active",
    ("block", "depublish"): "active",
    ("set",): "active",
    ("add",): "active",
    ("retire",): "active",
    ("rebind",): "active",
    ("repin",): "active",
    ("write",): "active",
    ("claim", "attest"): "active",
    ("action", "run"): "active",
    ("prediction", "propose"): "active",
    ("prediction", "settle"): "active",
    ("procedure", "run"): "active",
    ("procedure", "measure"): "active",
    ("procedure", "dispose"): "active",
    ("pipeline", "stage"): "active",
    ("line", "run"): "active",
    ("runbook", "run"): "active",
    ("line", "enable"): "active",
    ("line", "disable"): "active",
    ("line", "evaluate"): "active",
    ("line", "dispatch"): "active",
    ("inbox", "ack"): "active",
    ("inbox", "dismiss"): "active",
    ("inbox", "link"): "active",
    ("proposal", "approve"): "active",
    ("proposal", "activate"): "active",
    ("proposal", "readmit"): "active",
    ("proposal", "withdraw"): "active",
    ("proposal", "reject"): "active",
    ("lease", "claim"): "active",
    ("lease", "renew"): "active",
    ("lease", "release"): "active",
    ("lease", "policy"): "active",
    ("files", "propose"): "active",
    ("compiler", "upgrade"): "active",
    ("principal", "add"): "active",
    ("principal", "rotate"): "active",
    ("principal", "recover"): "active",
    ("principal", "revoke"): "active",
    ("credential", "claim-bootstrap"): "active",
    ("credential", "mint"): "active",
    ("credential", "recover-admin"): "manual",
    ("credential", "revoke"): "active",
    ("credential", "rotate"): "active",
}

#: Whether a command runs without the folder binding, from its keyword
#: arguments and the root context object.
WorkspaceIndependence = Callable[[dict[str, Any], dict[str, Any]], bool]


def _always(kwargs: dict[str, Any], obj: dict[str, Any]) -> bool:
    return True


def _with_option(name: str) -> WorkspaceIndependence:
    def check(kwargs: dict[str, Any], obj: dict[str, Any]) -> bool:
        return bool(kwargs.get(name))

    return check


def _with_named_transport(kwargs: dict[str, Any], obj: dict[str, Any]) -> bool:
    return obj.get("target_transport_source") in {"explicit", "environment"}


# Commands that run when workspace discovery refuses (a marker in a folder
# another user owns, an unreadable binding). The CLI root resolves discovery,
# but holds its refusal back; ``handle_errors`` raises it immediately before a
# command's callback unless the command is listed here and its condition
# holds. A listed command never reads the folder binding: not its workspace
# files, not the instance or daemon it binds. When discovery refused, the root
# resolves with no workspace and no remembered context, so a remembered
# instance is never used in its place: only an explicit or environment target
# (or the daemon answering at the state root's default socket) reaches a
# command. `cruxible mcp` reads none of this (the root returns early for it),
# and `--help`/`--version` exit before any callback runs.
#
# Conditions:
# - always: the command acts on a state root, the remembered-context file, a
#   daemon it reports on, or nothing at all.
# - with option X: given X, the command reads only its own named target or
#   prints a local template.
# - named transport: a daemon lifecycle change runs only on a daemon named by
#   --server-url/--server-socket or the matching environment variables.
WORKSPACE_INDEPENDENT_COMMANDS: dict[tuple[str, ...], WorkspaceIndependence] = {
    ("server", "start"): _always,
    ("server", "install-service"): _always,
    ("server", "status"): _always,
    ("server", "stop"): _with_named_transport,
    ("server", "restart"): _with_named_transport,
    ("credential", "recover-admin"): _always,
    ("context", "connect"): _always,
    ("context", "use"): _always,
    ("context", "clear"): _always,
    ("document", "propose"): _with_option("template"),
    ("write",): _with_option("schema"),
    ("console",): _with_option("instance"),
    ("pipeline", "test"): _with_option("isolated"),
}


def _raise_held_workspace_refusal(
    ctx: click.Context, command_path: tuple[str, ...], kwargs: dict[str, Any]
) -> None:
    """Raise the root's held-back discovery refusal unless this command runs without it."""

    root = ctx.find_root()
    obj = root.obj if isinstance(root.obj, dict) else {}
    refusal = obj.get("workspace_refusal")
    if refusal is None:
        return
    independent = WORKSPACE_INDEPENDENT_COMMANDS.get(command_path)
    if independent is not None and independent(kwargs, obj):
        return
    raise click.UsageError(str(refusal))


#: Top-level commands that run without resolving any daemon, workspace or
#: remembered context: the root callback returns before resolution for them.
LOCAL_COMMANDS: frozenset[str] = frozenset(
    {"skills", "docs", "hook", "secret", "login", "deploy", "pull"}
)


#: The change control a re-run sets afresh: its own dry run, pin and consent.
_RERUN_RESET_PARAMS = frozenset({"dry_run", "at", "yes"})


def cli_repair_line(repair: RepairOperation) -> str:
    """A served repair as the ``cruxible ...`` command that performs it.

    A repair that runs the refused command again (a preview to take afresh,
    or the same change once more) is the caller's own command line with its
    change control reset, so every operand it named is kept; any other repair
    is spelled by the shared renderer.
    """

    from cruxible_client.contracts.repair_spelling import render_repair

    ctx = click.get_current_context(silent=True)
    rerun = None if ctx is None else _rerun_line(ctx, repair)
    return rerun or render_repair(repair, surface="cli")


def _rerun_line(ctx: click.Context, repair: RepairOperation) -> str | None:
    from cruxible_client.contracts.repair_spelling import repair_spelling

    spelling = repair_spelling(repair.operation)
    path = _command_path(ctx)
    if spelling is None or spelling.cli != " ".join(path):
        return None
    if not set(repair.arguments) <= {"dry_run"}:
        return None
    # Every level's own parameters, root first: the target and identity
    # selectors the caller typed (--server-url, --instance-id, --principal-id)
    # are part of what the command meant.
    chain: list[click.Context] = []
    current: click.Context | None = ctx
    while current is not None:
        chain.append(current)
        current = current.parent
    parts = ["cruxible"]
    for level in reversed(chain):
        if level.parent is not None and level.command.name:
            parts.append(level.command.name)
        rendered = _typed_parameters(level, leaf=level is ctx)
        if rendered is None:
            return None
        parts.extend(rendered)
    dry_run = repair.arguments.get("dry_run")
    switch = spelling.cli_flags.get("dry_run", "")
    if dry_run is True and switch:
        parts.append("--dry-run")
    elif dry_run is False and "/" in switch:
        parts.append("--commit")
    return " ".join(parts)


def _secret_parameter(name: str) -> bool:
    """A parameter whose value is a credential itself (never a path to one)."""

    return name in {"token", "secret", "password"} or name.endswith(("_token", "_secret"))


def _typed_parameters(level: click.Context, *, leaf: bool) -> list[str] | None:
    """The parameters the caller typed at one command level, as it typed them.

    Only values given on the command line are repeated: remembered context and
    the environment supply the rest again on their own. A credential value is
    never repeated; a path to one the caller typed is. None when a value cannot
    be spelled back (a stream, say).
    """

    parts: list[str] = []
    for param in level.command.params:
        name = param.name
        if name is None or (leaf and name in _RERUN_RESET_PARAMS) or _secret_parameter(name):
            continue
        if isinstance(param, click.Option) and param.is_eager:
            continue
        if level.get_parameter_source(name) != click.core.ParameterSource.COMMANDLINE:
            continue
        value = level.params.get(name)
        values = list(value) if isinstance(value, list | tuple) else [value]
        if any(
            item is not None and not isinstance(item, str | int | float | Path) for item in values
        ):
            return None
        if isinstance(param, click.Argument):
            parts.extend(shlex.quote(str(item)) for item in values if item is not None)
            continue
        if not isinstance(param, click.Option) or value in (None, ()):
            continue
        flag = next((opt for opt in param.opts if opt.startswith("--")), param.opts[0])
        if param.is_flag:
            if value is True:
                parts.append(flag)
            elif param.secondary_opts:
                parts.append(param.secondary_opts[0])
            continue
        for item in values:
            parts.extend([flag, shlex.quote(str(item))])
    return parts


def _command_path(ctx: click.Context) -> tuple[str, ...]:
    """Return the registered command path below the root CLI group."""
    names: list[str] = []
    current: click.Context | None = ctx
    while current is not None and current.parent is not None:
        if current.command.name:
            names.append(current.command.name)
        current = current.parent
    return tuple(reversed(names))


def _active_transport_label(exc: httpx.TransportError) -> str:
    ctx = click.get_current_context(silent=True)
    root_obj = {}
    if ctx is not None:
        root = ctx.find_root()
        if isinstance(root.obj, dict):
            root_obj = root.obj
    server_url = root_obj.get("server_url")
    server_socket = root_obj.get("server_socket")
    if server_url:
        return str(server_url)
    if server_socket:
        return f"unix socket {server_socket}"
    request = getattr(exc, "request", None)
    if request is not None:
        return str(request.url)
    return "configured Cruxible server"


def _is_local_socket_connect_error(exc: BaseException) -> bool:
    """True when the exception chain stems from a missing or refused Unix socket."""

    import errno

    seen: set[int] = set()
    queue: list[BaseException] = [exc]
    while queue:
        current = queue.pop()
        obj_id = id(current)
        if obj_id in seen:
            continue
        seen.add(obj_id)
        if isinstance(current, FileNotFoundError | ConnectionRefusedError):
            return True
        if isinstance(current, OSError) and current.errno in (errno.ENOENT, errno.ECONNREFUSED):
            return True
        if current.__cause__ is not None:
            queue.append(current.__cause__)
        if current.__context__ is not None:
            queue.append(current.__context__)
    return False


def _starting_daemon_note_for_local_socket(exc: BaseException) -> str | None:
    """Return the startup progress note when a local Unix-socket connect fails during start."""

    if not _is_local_socket_connect_error(exc):
        return None
    ctx = click.get_current_context(silent=True)
    root_obj: dict[str, Any] = {}
    if ctx is not None:
        root = ctx.find_root()
        if isinstance(root.obj, dict):
            root_obj = root.obj
    if root_obj.get("server_url") and not root_obj.get("server_socket"):
        return None
    raw_socket = root_obj.get("server_socket")
    if not raw_socket:
        target = getattr(exc, "target", None)
        if isinstance(target, str):
            if target.startswith("unix socket "):
                raw_socket = target.removeprefix("unix socket ").strip()
            elif target.startswith("unix:"):
                raw_socket = target.removeprefix("unix:").strip()
    if not raw_socket:
        return None
    try:
        sock_path = Path(str(raw_socket)).expanduser().resolve(strict=False)
    except (OSError, RuntimeError):
        return None

    from cruxible_core.errors import CoreError
    from cruxible_core.server.config import get_server_state_root
    from cruxible_core.server.state_lock import read_state_lock, state_lock_holder_is_alive

    candidates: list[Path] = []
    if sock_path.parent.name == "run":
        candidates.append(sock_path.parent.parent)
    try:
        default_root = get_server_state_root()
    except CoreError:
        default_root = None
    if default_root is not None and default_root not in candidates:
        matches_default = False
        try:
            matches_default = (default_root / "run" / "daemon.sock").expanduser().resolve(
                strict=False
            ) == sock_path
        except (OSError, RuntimeError):
            matches_default = False
        if not matches_default:
            holder = read_state_lock(default_root)
            if holder is not None and holder.transport.startswith("unix socket "):
                held_raw = holder.transport.removeprefix("unix socket ").strip()
                try:
                    matches_default = Path(held_raw).expanduser().resolve(strict=False) == sock_path
                except (OSError, RuntimeError):
                    matches_default = False
        if matches_default:
            candidates.append(default_root)

    live_candidates = [c for c in candidates if state_lock_holder_is_alive(c)]
    if not live_candidates:
        return None
    from cruxible_core.cli.commands.server import _starting_daemon_note

    for candidate in live_candidates:
        note = _starting_daemon_note(candidate)
        if note is not None:
            return note
    return None


def _active_target_source() -> str:
    ctx = click.get_current_context(silent=True)
    if ctx is None or not isinstance(ctx.find_root().obj, dict):
        return "local"
    obj = ctx.find_root().obj
    instance_source = str(obj.get("target_instance_source") or "local")
    transport_source = str(obj.get("target_transport_source") or "local")
    if instance_source == transport_source:
        return instance_source
    return f"instance={instance_source}, transport={transport_source}"


LONG_RUNNING_MARKER = "_cruxible_long_running"


def long_running_command(f: Any) -> Any:
    """Document that a callback owns the process for its lifetime."""
    setattr(f, LONG_RUNNING_MARKER, True)
    return f


def _is_permission_denied(exc: BaseException) -> bool:
    from cruxible_client.errors import PermissionDeniedError as ClientPermissionDenied
    from cruxible_core.errors import PermissionDeniedError as CorePermissionDenied

    return isinstance(exc, (ClientPermissionDenied, CorePermissionDenied))


def _json_command_error(exc: Exception) -> NoReturn:
    """Supply the shared refusal envelope when a verb has no more specific one."""
    import httpx
    from pydantic import ValidationError

    from cruxible_client.contracts.validation_messages import validation_summary
    from cruxible_client.errors import AuthenticationError, CoreError, ServerUnreachableError
    from cruxible_core.cli.commands._common import _emit_json_refusal, _emit_json_refusal_error
    from cruxible_core.cli.payloads import model_field_errors

    if isinstance(exc, ServerUnreachableError | httpx.TransportError):
        starting = _starting_daemon_note_for_local_socket(exc)
        message = (
            str(exc)
            if isinstance(exc, ServerUnreachableError)
            else f"could not reach Cruxible server at {_active_transport_label(exc)}: {exc}"
        )
        _emit_json_refusal(
            code="cruxible.cli.server_unreachable",
            message=starting or message,
            repair=None if starting else "cruxible server start",
        )
    if isinstance(exc, CoreError):
        code = "cruxible.cli.refused"
        if isinstance(exc, AuthenticationError):
            code = "cruxible.auth.unauthenticated"
        elif _is_permission_denied(exc):
            code = "cruxible.permission.denied"
        _emit_json_refusal_error(exc, default_code=code)
    if isinstance(exc, click.ClickException):
        _emit_json_refusal(
            code="cruxible.cli.usage"
            if isinstance(exc, click.UsageError)
            else "cruxible.cli.refused",
            message=exc.format_message(),
            exit_code=exc.exit_code,
        )
    if os.environ.get("CRUXIBLE_DEBUG"):
        raise exc
    if isinstance(exc, ValidationError):
        _emit_json_refusal(
            code="cruxible.cli.invalid_input",
            message=validation_summary(exc),
            errors=model_field_errors(exc),
        )
    if isinstance(exc, OSError):
        _emit_json_refusal(code="cruxible.cli.io_error", message=str(exc))
    _emit_json_refusal(
        code="cruxible.cli.unexpected_error",
        message=f"{exc.__class__.__name__}: {exc}",
        repair="Rerun with CRUXIBLE_DEBUG=1 to see where it failed.",
    )


def handle_errors(f: Any) -> Any:
    """Decorator that catches any Cruxible error and prints a friendly message.

    Core errors subclass the client base, so the client hierarchy is the
    single catch surface for local and remote failures.
    """

    def run_with_error_handling(*args: Any, **kwargs: Any) -> Any:
        try:
            ctx = click.get_current_context(silent=True)
            if ctx is not None:
                command_path = _command_path(ctx)
                _raise_held_workspace_refusal(ctx, command_path, kwargs)
                target_mode = MUTATING_COMMAND_TARGETS.get(command_path)
                if command_path == ("write",) and kwargs.get("schema"):
                    target_mode = None
                if command_path in {
                    ("line", "evaluate"),
                    ("runbook", "run"),
                    ("pipeline", "stage"),
                } and kwargs.get("dry_run"):
                    target_mode = None
                if (
                    command_path == ("lease", "policy")
                    and kwargs.get("default_ttl_seconds") is None
                    and kwargs.get("max_ttl_seconds") is None
                ):
                    target_mode = None
                if target_mode is not None and target_mode != "manual":
                    # Runtime import avoids the main <-> commands import cycle.
                    from cruxible_core.cli.commands._common import _echo_write_target

                    _echo_write_target(target_mode, kwargs)
            return f(*args, **kwargs)
        except Exception as exc:
            # Error packages and HTTP transport support stay off the import path
            # until a command actually fails. Core errors share the client base,
            # so this remains one catch surface for local and remote execution.
            from cruxible_client.errors import (
                AuthenticationError,
                ServerUnreachableError,
                permission_denied_message,
            )
            from cruxible_client.errors import CoreError as ClientCoreError

            if (kwargs.get("output_json") or kwargs.get("as_json")) and not isinstance(
                exc, click.exceptions.Exit | click.Abort
            ):
                _json_command_error(exc)

            if isinstance(exc, ServerUnreachableError):
                starting = _starting_daemon_note_for_local_socket(exc)
                if starting is not None:
                    click.secho(f"Error: {starting}", fg="red", err=True)
                    sys.exit(1)
                # Transport failures already render as a friendly single line;
                # the class-name prefix would only add noise.
                click.secho(
                    f"Error: {exc} (target source: {_active_target_source()})",
                    fg="red",
                    err=True,
                )
                sys.exit(1)
            if isinstance(exc, AuthenticationError):
                # Keep server-auth refusals actionable without obscuring the
                # daemon-reachable signal behind a redundant exception name.
                from cruxible_core.server.auth import MISSING_BEARER_CREDENTIAL_MESSAGE

                if str(exc) == MISSING_BEARER_CREDENTIAL_MESSAGE:
                    click.secho(f"Error: {exc}", fg="red", err=True)
                    sys.exit(1)
            if isinstance(exc, ClientCoreError) and _is_permission_denied(exc):
                # Name the verb the caller ran, not the MCP tool behind it.
                ctx = click.get_current_context(silent=True)
                path = _command_path(ctx) if ctx is not None else ()
                label = " ".join(("cruxible", *path)) if path else None
                click.secho(
                    "Error: "
                    + permission_denied_message(
                        getattr(exc, "tool_name", "unknown"),
                        getattr(exc, "current_mode", "unknown"),
                        getattr(exc, "required_mode", "unknown"),
                        getattr(exc, "ceiling_mode", None),
                        label=label,
                    ),
                    fg="red",
                    err=True,
                )
                sys.exit(1)
            if isinstance(exc, ClientCoreError):
                from cruxible_client.contracts.repairs import HandEditRepair, RepairOperation

                # A refusal rebuilt from the wire is the bare base class, and a
                # typed one (a registry refusal) may lead with its code too; then
                # the class name would be noise.
                code = getattr(exc, "error_code", None)
                message = str(exc)
                leads_with_code = isinstance(code, str) and message.startswith(f"{code}:")
                prefix = (
                    ""
                    if type(exc) is ClientCoreError or leads_with_code
                    else f"{exc.__class__.__name__}: "
                )
                served = getattr(exc, "repair", None)
                repairs = tuple(getattr(exc, "repair_commands", ()))
                repair_line = (
                    served.hand_edit.required_change
                    if isinstance(served, HandEditRepair) and not repairs
                    else None
                )
                if repair_line is not None and message.endswith(f" {repair_line}"):
                    # A message that ends with its hand edit (an erase refusal's
                    # repair line) prints that line on its own Repair line.
                    message = message.removesuffix(f" {repair_line}")
                else:
                    repair_line = None
                served_line = getattr(exc, "repair_line", None)
                if (
                    isinstance(served, RepairOperation)
                    and not repairs
                    and isinstance(served_line, str)
                    and served_line
                    and message.endswith(f" {served_line}")
                ):
                    # A read refusal's prose repair is spelled for the surface
                    # the daemon assumed; the Repair line below spells the same
                    # operation as a command this CLI runs.
                    message = message.removesuffix(f" {served_line}")
                click.secho(f"Error: {prefix}{message}", fg="red", err=True)
                for repair in repairs:
                    click.secho(f"Repair: {repair}", fg="red", err=True)
                if not repairs and isinstance(served, RepairOperation):
                    click.secho(f"Repair: {cli_repair_line(served)}", fg="red", err=True)
                if repair_line is not None:
                    click.secho(f"Repair: {repair_line}", fg="red", err=True)
                sys.exit(1)

            import httpx

            if isinstance(exc, httpx.TransportError):
                starting = _starting_daemon_note_for_local_socket(exc)
                if starting is not None:
                    click.secho(f"Error: {starting}", fg="red", err=True)
                    sys.exit(1)
                click.secho(
                    "Error: could not reach Cruxible server at "
                    f"{_active_transport_label(exc)}: {exc} "
                    f"(target source: {_active_target_source()}). "
                    "Repair: run `cruxible server start`",
                    fg="red",
                    err=True,
                )
                sys.exit(1)
            if isinstance(exc, click.exceptions.ClickException | click.exceptions.Exit):
                raise
            if os.environ.get("CRUXIBLE_DEBUG"):
                raise
            # Rule R10: no traceback and no pydantic dump reaches a user. What is
            # left is said in one line; CRUXIBLE_DEBUG=1 shows where it failed.
            from pydantic import ValidationError

            from cruxible_client.contracts.validation_messages import validation_summary

            if isinstance(exc, ValidationError):
                click.secho(f"Error: invalid input: {validation_summary(exc)}", fg="red", err=True)
            elif isinstance(exc, OSError):
                target = "" if exc.filename is None else f": {exc.filename}"
                reason = exc.strerror or str(exc) or exc.__class__.__name__
                click.secho(f"Error: {reason}{target}", fg="red", err=True)
            else:
                click.secho(f"Error: {exc.__class__.__name__}: {exc}", fg="red", err=True)
                click.secho(
                    "This is not a refusal Cruxible names; rerun with CRUXIBLE_DEBUG=1 "
                    "to see where it failed.",
                    fg="red",
                    err=True,
                )
            sys.exit(1)

    @functools.wraps(f)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        return run_with_error_handling(*args, **kwargs)

    return wrapper


@dataclass(frozen=True)
class LazyCommandSpec:
    """Import target plus static help metadata for one CLI command."""

    module: str | None
    attr: str | None
    help: str
    commands: dict[str, LazyCommandSpec] | None = None


class LazyCommand(click.Command):
    """Lightweight command placeholder that delegates on first real access."""

    def __init__(self, name: str, spec: LazyCommandSpec) -> None:
        super().__init__(name=name, help=spec.help)
        self._lazy_spec = spec
        self._lazy_loaded: click.Command | None = None

    def _load(self) -> click.Command:
        command = self._lazy_loaded
        if command is None:
            spec = self._lazy_spec
            if spec.module is None or spec.attr is None:
                raise RuntimeError(f"Lazy command {self.name!r} has no import target")
            module = importlib.import_module(spec.module)
            command = getattr(module, spec.attr)
            if not isinstance(command, click.Command):
                raise TypeError(f"{spec.module}:{spec.attr} is not a Click command")
            self._lazy_loaded = command
        return command

    def __getattribute__(self, name: str) -> Any:
        # A few tests and Click completion integrations inspect command
        # callbacks/options through ``cli.commands`` instead of invoking the
        # command. Treat that as first access and preserve the public behavior.
        if name in {"callback", "params"} and "_lazy_spec" in vars(self):
            return getattr(self._load(), name)
        return super().__getattribute__(name)

    def make_context(self, *args: Any, **kwargs: Any) -> click.Context:
        return self._load().make_context(*args, **kwargs)

    def shell_complete(self, *args: Any, **kwargs: Any) -> list[Any]:
        return self._load().shell_complete(*args, **kwargs)


_ROOT_ARGS_META = "cruxible.root_args"


def _after_command_update_check(ctx: click.Context) -> None:
    """Once the command ran: a newer-release notice and, when stale, a detached refresh."""

    from cruxible_core import __version__
    from cruxible_core.cli.update_check import after_command

    try:
        after_command(
            args=ctx.meta.get(_ROOT_ARGS_META, ()),
            command=ctx.invoked_subcommand,
            current=__version__,
        )
    except Exception:  # noqa: BLE001 - a notice never changes how a command ends
        return


_MISSING_SUBCOMMAND_HINTS: dict[tuple[str, str], str] = {}

_ROOT_HELP_SECTIONS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "Everyday Commands",
        (
            "init",
            "orient",
            "status",
            "next",
            "watch",
            "lease",
            "get",
            "query",
            "list",
            "sql",
            "python",
            "stub",
            "floor",
            "note",
            "rebind",
            "repin",
            "set",
            "add",
            "retire",
            "write",
        ),
    ),
    (
        "Governance & Provenance",
        (
            "proposal",
            "principal",
            "claim",
            "source",
            "capture",
            "audit",
            "since",
            "backlinks",
            "coverage",
            "document",
            "files",
            "section",
            "link",
            "ledger",
            "whoami",
        ),
    ),
    (
        "Automation & Vocabulary",
        (
            "pipeline",
            "line",
            "procedure",
            "provider",
            "inbox",
            "runbook",
            "action",
            "claim-type",
            "vocabulary",
            "kit",
            "prediction",
            "duplicates",
            "block",
        ),
    ),
    (
        "Cruxible Cloud",
        ("login", "deploy", "pull"),
    ),
    (
        "Server, Clients & Admin",
        (
            "server",
            "mcp",
            "skills",
            "hook",
            "console",
            "context",
            "workspace",
            "instance",
            "host",
            "credential",
            "secret",
            "compiler",
            "body",
        ),
    ),
)


class LazyGroup(click.Group):
    """Click group whose registry is visible without importing command modules."""

    def __init__(
        self,
        *args: Any,
        lazy_spec: LazyCommandSpec | None = None,
        lazy_subcommands: dict[str, LazyCommandSpec] | None = None,
        **kwargs: Any,
    ) -> None:
        self._lazy_spec = lazy_spec
        self._lazy_loaded: click.Group | None = None
        super().__init__(*args, **kwargs)
        if lazy_subcommands:
            self._install_lazy_commands(lazy_subcommands)

    def resolve_command(
        self, ctx: click.Context, args: list[str]
    ) -> tuple[str | None, click.Command | None, list[str]]:
        try:
            return super().resolve_command(ctx, args)
        except click.UsageError:
            if args and self.name is not None:
                hint = _MISSING_SUBCOMMAND_HINTS.get((self.name, args[0]))
                if hint is not None:
                    ctx.fail(hint)
            raise

    def parse_args(self, ctx: click.Context, args: list[str]) -> list[str]:
        if ctx.parent is None:
            # The root's whole argument list, for checks made after the command
            # ran (the update notice skips --json and --offline invocations).
            ctx.meta[_ROOT_ARGS_META] = tuple(args)
        return super().parse_args(ctx, args)

    def _install_lazy_commands(self, specs: dict[str, LazyCommandSpec]) -> None:
        for name, spec in specs.items():
            if spec.commands is None:
                command: click.Command = LazyCommand(name, spec)
            else:
                command = LazyGroup(
                    name=name,
                    help=spec.help,
                    lazy_spec=spec,
                    lazy_subcommands=spec.commands,
                )
            self.add_command(command, name)

    def _load(self) -> click.Group:
        group = self._lazy_loaded
        if group is None:
            spec = self._lazy_spec
            if spec is None or spec.module is None or spec.attr is None:
                return self
            module = importlib.import_module(spec.module)
            group = getattr(module, spec.attr)
            if not isinstance(group, click.Group):
                raise TypeError(f"{spec.module}:{spec.attr} is not a Click group")
            for name, command in self.commands.items():
                if name not in group.commands:
                    group.add_command(command, name)
            self._lazy_loaded = group
        return group

    def make_context(self, *args: Any, **kwargs: Any) -> click.Context:
        group = self._load()
        if group is not self:
            return group.make_context(*args, **kwargs)
        return super().make_context(*args, **kwargs)

    def shell_complete(self, *args: Any, **kwargs: Any) -> list[Any]:
        group = self._load()
        if group is not self:
            return group.shell_complete(*args, **kwargs)
        return super().shell_complete(*args, **kwargs)

    def format_commands(self, ctx: click.Context, formatter: click.HelpFormatter) -> None:
        """Group root CLI commands by workflow while leaving subcommand groups standard."""
        if ctx.parent is not None:
            super().format_commands(ctx, formatter)
            return
        all_names = list(self.list_commands(ctx))
        if not all_names:
            return
        max_len = max(len(name) for name in all_names)
        limit = formatter.width - 6 - max_len
        rows_by_name: dict[str, tuple[str, str]] = {}
        for subcommand in all_names:
            cmd = self.get_command(ctx, subcommand)
            if cmd is None or cmd.hidden:
                continue
            rows_by_name[subcommand] = (subcommand, cmd.get_short_help_str(limit))

        placed: set[str] = set()
        for heading, names in _ROOT_HELP_SECTIONS:
            section_rows = [rows_by_name[n] for n in names if n in rows_by_name]
            if section_rows:
                placed.update(n for n, _ in section_rows)
                with formatter.section(heading):
                    formatter.write_dl(section_rows)
        remaining = [rows_by_name[n] for n in all_names if n in rows_by_name and n not in placed]
        if remaining:
            with formatter.section("Other Commands"):
                formatter.write_dl(remaining)


_COMMAND_PACKAGE = "cruxible_core.cli.commands"


def _command(module: str, attr: str, help: str) -> LazyCommandSpec:
    return LazyCommandSpec(f"{_COMMAND_PACKAGE}.{module}", attr, help)


def _group(
    help: str,
    commands: dict[str, LazyCommandSpec],
    *,
    module: str | None = None,
    attr: str | None = None,
) -> LazyCommandSpec:
    module_path = f"{_COMMAND_PACKAGE}.{module}" if module is not None else None
    return LazyCommandSpec(module_path, attr, help, commands)


# The registry is the authoritative import-free command inventory. Command
# names and first-paragraph help live here so top-level help and completion can
# enumerate the full surface without importing any domain command module.
CLI_COMMANDS: dict[str, LazyCommandSpec] = {
    "login": _command("cloud", "login", "Manage a Cruxible Cloud device session."),
    "deploy": _command("cloud", "deploy", "Deploy a spec or verified snapshot to Cruxible Cloud."),
    "pull": _command("cloud", "pull", "Download and verify a Cloud world at one generation."),
    "host": _group(
        "Allocate daemon-owned Cruxible hosts.",
        {
            "create": _command("playbill", "create_host", "Allocate an empty host for Cruxible."),
            "show": _command("playbill", "show_host", "Inspect one registered Cruxible host."),
        },
        module="playbill",
        attr="host_group",
    ),
    "workspace": _group(
        "Bind local configuration to a registered Cruxible host.",
        {
            "attach": _command(
                "playbill",
                "attach_workspace",
                "Attach this Git worktree to an existing host.",
            ),
            "detach": _command(
                "playbill",
                "detach_workspace",
                "Release a host from the Git worktree it registers.",
            ),
        },
        module="playbill",
        attr="workspace_group",
    ),
    "init": _command("playbill", "init_playbill", "Bootstrap Cruxible state."),
    "whoami": _command("playbill", "whoami", "Explain the active writer identity and permissions."),
    "capture": _group(
        "Read verified retained Capture evidence, or erase a retained body.",
        {
            "read": _command("playbill", "read_capture", "Read one retained Capture."),
            "erase": _command(
                "playbill", "erase_capture", "Erase one Capture's retained body (irreversible)."
            ),
        },
        module="playbill",
        attr="capture_group",
    ),
    "body": _group(
        "Store inert Document body bytes.",
        {
            "store": _command(
                "playbill", "store_body", "Store exact bytes without creating authority."
            )
        },
        module="playbill",
        attr="body_group",
    ),
    "instance": _group(
        "Read and end the lifecycle of one governed instance.",
        {
            "decommission": _command(
                "playbill",
                "decommission_instance",
                "End this instance's governed writes without deleting anything.",
            ),
            "rebuild-next": _command(
                "playbill",
                "rebuild_next",
                "Drop the next worker's facts and rows and derive them again from nothing.",
            ),
        },
        module="playbill",
        attr="instance_group",
    ),
    "ledger": _group(
        "Publish this instance's ledger to a mirror reviewers can clone.",
        {
            "set-mirror": _command(
                "playbill",
                "set_ledger_mirror",
                "Bind (or --clear) the remote this ledger publishes to.",
            ),
            "publish": _command(
                "playbill",
                "ledger_publish",
                "Wait for publication to the configured ledger mirror.",
            ),
        },
        module="playbill",
        attr="ledger_group",
    ),
    "provider": _group(
        "Manage governed Provider artifacts.",
        {
            "list": _command(
                "playbill",
                "list_provider_packages",
                "List installed Providers and repository packages.",
            ),
            "install": _command(
                "playbill", "install_provider", "Install and register a provider package."
            ),
            "move": _command("playbill", "move_provider", "Move Lines to a provider build."),
            "publish": _command(
                "playbill",
                "publish_provider",
                "Build a provider from one Python file and install it.",
            ),
            "retire": _command("playbill", "retire_provider", "Retire an unpinned provider build."),
        },
        module="playbill",
        attr="provider_group",
    ),
    "kit": _group(
        "Export and import definition kits.",
        {
            "build": _command(
                "playbill", "build_kit", "Export owned definitions as a kit release."
            ),
            "add": _command("playbill", "add_kit", "Install or upgrade a kit as one change set."),
            "status": _command(
                "playbill", "kit_status", "List installed kits and newer releases available."
            ),
            "pull": _command(
                "playbill", "pull_kit", "Fetch and verify a kit without installing it."
            ),
            "remove": _command("playbill", "remove_kit", "Retire what a kit installed."),
            "adopt": _command(
                "playbill",
                "adopt_kit",
                "Render an installed kit's recipe and submit it as your change.",
            ),
            "run": _command(
                "playbill", "run_kit_script", "Run an installed kit's verified script locally."
            ),
        },
        module="playbill",
        attr="kit_group",
    ),
    "block": _group(
        "Maintain client-owned declared projection blocks.",
        {
            "depublish": _command(
                "playbill",
                "depublish_projection",
                "Release the registration that demands one published block.",
            ),
            "repin": _command(
                "playbill",
                "repin_projection",
                "Refresh one declaration marker without editing its prose.",
            ),
            "sync": _command(
                "playbill",
                "sync_projection",
                "Report whether each declared block still reads as its stamp says.",
            ),
            "detach": _command(
                "playbill",
                "detach_projection",
                "Strip retired blocks' markers from pages, keeping their prose.",
            ),
        },
        module="playbill",
        attr="block_group",
    ),
    "document": _group(
        "Propose governed Documents.",
        {
            "propose": _command("playbill", "propose_document", "Propose a Document envelope."),
        },
        module="playbill",
        attr="document_group",
    ),
    "proposal": _group(
        "Inspect, review, approve, and activate candidates.",
        {
            "list": _command("playbill", "list_proposals", "List open or settled proposals."),
            "readmit": _command(
                "playbill",
                "readmit_proposal",
                "Re-admit one stale proposal at the current head.",
            ),
            "withdraw": _command(
                "playbill",
                "withdraw_proposal",
                "Retire an open proposal that will never activate.",
            ),
            "reject": _command(
                "playbill",
                "reject_proposal",
                "Reject another actor's open proposal, with a reason.",
            ),
            "review": _command(
                "playbill", "review_proposal", "Render structured candidate review."
            ),
            "approve": _command(
                "playbill",
                "approve_proposal",
                "Sign locally; activates a candidate the signature completes.",
            ),
            "activate": _command(
                "playbill", "activate_proposal", "Settle a held or approval-free candidate."
            ),
        },
        module="playbill",
        attr="proposal_group",
    ),
    "claim-type": _group(
        "Upgrade and retire the governed predicate vocabulary.",
        {
            "migrate": _command(
                "playbill",
                "migrate_claim_type",
                "Atomically succeed a ClaimType and dispose dependents.",
            ),
            "retire": _command(
                "playbill",
                "retire_claim_type",
                "Retire fields and their live Claims as one change set.",
            ),
        },
        module="playbill",
        attr="claim_type_group",
    ),
    "claim": _group(
        "Attest to first-class Claims.",
        {
            "attest": _command(
                "playbill",
                "attest_claim",
                "Sign that this caller examined the current exact Claim.",
            ),
        },
        module="playbill",
        attr="claim_group",
    ),
    "action": _group(
        "Fire a registered internal action on demand.",
        {
            "run": _command(
                "playbill",
                "run_action",
                "Fire one registered internal action by hand.",
            ),
        },
        module="playbill",
        attr="action_group",
    ),
    "prediction": _group(
        "Propose, settle and list predictions.",
        {
            "propose": _command(
                "playbill", "propose_prediction", "Propose a prediction about a Claim."
            ),
            "settle": _command(
                "playbill", "settle_prediction", "Settle a prediction from a later observation."
            ),
            "list": _command(
                "playbill",
                "list_predictions",
                "List the accepted predictions that test one Claim.",
            ),
        },
        module="playbill",
        attr="prediction_group",
    ),
    "compiler": _group(
        "Propose a governed compiler upgrade.",
        {
            "upgrade": _command(
                "playbill", "propose_compiler_upgrade", "Propose a compiler upgrade."
            )
        },
        module="playbill",
        attr="compiler_group",
    ),
    "query": _command(
        "read_commands",
        "query_group",
        "Query accepted state: values with flags, a spec, or a named query.",
    ),
    "list": _command("read_commands", "query_group", "List accepted values (alias for query)."),
    "sql": _command(
        "read_commands",
        "sql",
        "Run one bounded read-only SQL query over logical ledger views.",
    ),
    "pipeline": _group(
        "Plan, test, stage, and replay declarative Python Pipelines.",
        {
            "plan": _command(
                "playbill",
                "pipeline_plan_cmd",
                "Diagnose resolved pipeline bindings, grant preview, and generated type drift.",
            ),
            "test": _command(
                "playbill",
                "pipeline_test_cmd",
                "Simulate a pipeline locally (daemon-backed, --isolated, or --from-run).",
            ),
            "stage": _command(
                "playbill",
                "pipeline_stage_cmd",
                "Stage pipeline creation or revision as a governed proposal.",
            ),
            "replay": _command(
                "playbill",
                "pipeline_replay_cmd",
                "Re-execute a recorded run's pinned original Provider code (read-only).",
            ),
        },
        module="playbill",
        attr="pipeline_group",
    ),
    "procedure": _group(
        "Run and measure accepted Procedures; read one with cruxible get Procedure:<name>.",
        {
            "run": _command("playbill", "run_procedure", "Run an accepted Procedure."),
            "measure": _command(
                "playbill",
                "procedure_measure",
                "Evaluate due measurements and credit one run's exact grain.",
            ),
            "dispose": _command(
                "playbill",
                "procedure_dispose",
                "Record an upheld or overturned judgment on a measurement resolution.",
            ),
            "readings": _command(
                "playbill",
                "procedure_readings",
                "Inspect measurement standing and retained readings.",
            ),
        },
        module="playbill",
        attr="procedure_group",
    ),
    "line": _group(
        "Enable, run, grant and recover accepted Lines.",
        {
            "list": _command(
                "playbill",
                "list_lines",
                "List accepted Lines (same data as orient --section lines).",
            ),
            "enable": _command(
                "playbill", "enable_line", "Enable a Line so its Triggers admit work."
            ),
            "disable": _command(
                "playbill", "disable_line", "Stop a Line admitting work automatically."
            ),
            "run": _command("playbill", "run_line", "Run a Line once now (manual occurrence)."),
            "evaluate": _command(
                "playbill", "evaluate_line", "Turn a missed range into pending Line work."
            ),
            "dispatch": _command("playbill", "dispatch_line", "Run a Line's pending work."),
            "grant": _command(
                "playbill", "grant_line", "Grant a Line settle over the observations it writes."
            ),
        },
        module="playbill",
        attr="line_group",
    ),
    "runbook": _group(
        "Run or preview an accepted Runbook.",
        {
            "run": _command("playbill", "run_runbook", "Run a Runbook's steps in order now."),
            "preview": _command(
                "playbill", "preview_runbook", "Show what a Runbook's steps can do."
            ),
        },
        module="playbill",
        attr="runbook_group",
    ),
    "inbox": _group(
        "Judge what Lines sent to intelligence.",
        {
            "list": _command("playbill", "inbox_list", "List inbox items, most recent first."),
            "get": _command("playbill", "inbox_get", "Read one inbox item whole."),
            "ack": _command("playbill", "inbox_ack", "Acknowledge an inbox item."),
            "dismiss": _command(
                "playbill", "inbox_dismiss", "Dismiss an inbox item, with a reason."
            ),
            "link": _command(
                "playbill", "inbox_link", "Link an inbox item to a proposal or Subject."
            ),
        },
        module="playbill",
        attr="inbox_group",
    ),
    "watch": _command("watch", "watch", "Stream instance events and optionally run a command."),
    "next": _command("read_commands", "next_work", "Read the deterministic repair queue."),
    "lease": _group(
        "Reserve, renew, release, or configure work-queue leases for next.",
        {
            "claim": _command(
                "read_commands",
                "lease_claim",
                "Claim one next work item for this principal.",
            ),
            "renew": _command(
                "read_commands",
                "lease_renew",
                "Extend an active next work lease.",
            ),
            "release": _command(
                "read_commands",
                "lease_release",
                "Release an active next work lease.",
            ),
            "policy": _command(
                "read_commands",
                "lease_policy",
                "Read or update the instance work-lease TTL policy.",
            ),
        },
        module="read_commands",
        attr="lease_group",
    ),
    "audit": _command("playbill", "audit", "Read ranked Claim verification work."),
    "duplicates": _command(
        "playbill",
        "duplicates_audit",
        "List possible duplicates of one kind for an agent to resolve.",
    ),
    "get": _command(
        "read_commands", "get_by_ref", "Read one governed thing by reference, values first."
    ),
    "backlinks": _command(
        "read_commands",
        "backlinks",
        "What points into a Subject, ClaimType, Procedure, file/source, or workspace section.",
    ),
    "section": _command(
        "playbill", "section_read", "Read one section of a catalogued file: FILE#Heading/Path."
    ),
    "note": _command(
        "playbill", "note", "Append a workspace section linked about Subjects (no Claim)."
    ),
    "link": _command(
        "playbill",
        "link",
        "Link a section about Subjects, or a registered page as a definition's guidance.",
    ),
    "set": _command("playbill", "set_value", "Set one field of one Subject, replacing its value."),
    "add": _command(
        "playbill", "add_value", "Add one value to a many-valued field of one Subject."
    ),
    "retire": _command(
        "playbill", "retire", "Retire one live Claim (by ID or Subject and field), or a Subject."
    ),
    "rebind": _command(
        "playbill", "rebind", "Re-cite a drifted Claim on the text it rests on now."
    ),
    "repin": _command(
        "repin",
        "repin",
        "Re-pin stale based-on Claims onto current upstream versions.",
    ),
    "write": _command(
        "playbill",
        "write_changes",
        "Apply create, set, add, retire and rebind changes as one change set.",
    ),
    "since": _command("read_commands", "since", "Read accepted ChangeSet history."),
    "orient": _command(
        "read_commands", "orient", "Map accepted state: kinds, attention and next commands."
    ),
    "status": _command(
        "read_commands", "orient", "Show accepted state and queue attention (alias for orient)."
    ),
    "stub": _command(
        "playbill",
        "world_stub",
        "Write a compact schema.py module typing the accepted vocabulary.",
    ),
    "vocabulary": _group(
        "Export, plan and apply the vocabulary file (.cruxible/vocabulary.yaml).",
        {
            "export": _command(
                "playbill", "export_vocabulary", "Write the accepted vocabulary to the file."
            ),
            "plan": _command(
                "playbill", "plan_vocabulary", "Show what applying the file would change."
            ),
            "apply": _command(
                "playbill", "apply_vocabulary", "Submit the file's changes as one change set."
            ),
        },
        module="playbill",
        attr="vocabulary_group",
    ),
    "floor": _group(
        "Export the greppable floor, and choose who delivers it.",
        {
            "export": _command(
                "playbill", "export_floor", "Write the accepted floor to a directory."
            ),
            "delivery": _command(
                "playbill",
                "floor_delivery",
                "Turn the local daemon's floor delivery on or off.",
            ),
        },
        module="playbill",
        attr="floor_group",
    ),
    "coverage": _group(
        "Deliver what working files have to do with accepted state.",
        {
            "resolve": _command(
                "playbill", "resolve_coverage", "Resolve coverage for working sources."
            ),
        },
        module="playbill",
        attr="coverage_group",
    ),
    "files": _group(
        "Compile catalogued workspace files into exact-byte Document proposals.",
        {
            "compile": _command("playbill", "compile_files", "Compile a read-only frozen bundle."),
            "check": _command(
                "playbill", "check_files", "Compare local bytes with accepted state."
            ),
            "propose": _command("playbill", "propose_files", "Propose one exact compiled file."),
        },
        module="playbill",
        attr="files_group",
    ),
    "source": _group(
        "Manage governed sources (workspace, remote, snapshot) and .cruxible/files.yaml view.",
        {
            "ingest": _command(
                "source_commands",
                "source_ingest",
                "Upload a file to CAS and register a governed snapshot source.",
            ),
            "add": _command(
                "source_commands",
                "source_add",
                "Register a governed workspace or remote source in the ledger.",
            ),
            "remove": _command(
                "source_commands",
                "source_remove",
                "Retire a governed source from the ledger.",
            ),
            "list": _command(
                "source_commands",
                "source_list",
                "List governed sources from accepted state.",
            ),
            "show": _command(
                "source_commands",
                "source_show",
                "Show one governed source registration.",
            ),
            "landings": _command(
                "source_commands",
                "source_landings",
                "List chronological Capture landing history for one governed source.",
            ),
            "export": _command(
                "source_commands",
                "source_export",
                "Export governed sources to .cruxible/files.yaml.",
            ),
            "plan": _command(
                "source_commands",
                "source_plan",
                "Show what applying .cruxible/files.yaml would change.",
            ),
            "apply": _command(
                "source_commands",
                "source_apply",
                "Apply .cruxible/files.yaml changes as one governed change set.",
            ),
        },
        module="source_commands",
        attr="source_group",
    ),
    "principal": _group(
        "Govern owner, reviewer, and recovery public keys.",
        {
            "add": _command("playbill", "add_principal", "Propose an owner-approved principal."),
            "rotate": _command(
                "playbill",
                "rotate_principal",
                "Propose a new principal key (rotation when that principal acts).",
            ),
            "recover": _command(
                "playbill",
                "recover_principal",
                "Replace a lost key as an active recovery principal.",
            ),
            "revoke": _command("playbill", "revoke_principal", "Propose principal revocation."),
        },
        module="playbill",
        attr="principal_group",
    ),
    "context": _group(
        "Manage remembered daemon and instance context.",
        {
            "show": _command("context", "context_show", "Show resolved CLI context."),
            "connect": _command("context", "context_connect", "Persist daemon context."),
            "use": _command("context", "context_use", "Set the active instance or principal."),
            "clear": _command("context", "context_clear", "Clear remembered context."),
        },
        module="context",
        attr="connect_group",
    ),
    "credential": _group(
        "Manage daemon transport credentials.",
        {
            "claim-bootstrap": _command(
                "credentials", "claim_bootstrap_cmd", "Claim the initial ADMIN token."
            ),
            "mint": _command("credentials", "mint_cmd", "Mint a runtime credential."),
            "list": _command("credentials", "list_cmd", "List runtime credentials."),
            "recover-admin": _command(
                "credentials", "recover_admin_cmd", "Recover ADMIN from local custody."
            ),
            "revoke": _command("credentials", "revoke_cmd", "Revoke a runtime credential."),
            "rotate": _command("credentials", "rotate_cmd", "Rotate a runtime credential."),
        },
        module="credentials",
        attr="credential_group",
    ),
    "server": _group(
        "Launch and inspect the Cruxible daemon.",
        {
            "start": _command("server", "server_start_cmd", "Launch the daemon in the foreground."),
            "install-service": _command(
                "server", "server_install_service_cmd", "Install a user daemon service."
            ),
            "status": _command("server", "server_status_cmd", "Report daemon status."),
            "restart": _command("server", "server_restart_cmd", "Re-exec the daemon in place."),
            "stop": _command(
                "server", "server_stop_cmd", "Stop the daemon and release its state root."
            ),
        },
        module="server",
        attr="server_group",
    ),
    "python": _command(
        "python_runner", "python_cmd", "Run or --check a script with Cruxible's interpreter."
    ),
    "mcp": _command("mcp", "mcp_cmd", "Serve the MCP tools over stdio."),
    "skills": _group(
        "List and install the agent skills bundled with this release.",
        {
            "list": _command("skills", "skills_list", "List the bundled skills."),
            "install": _command(
                "skills", "skills_install", "Install bundled skills into an agent folder."
            ),
        },
        module="skills",
        attr="skills_group",
    ),
    "secret": _group(
        "Manage local operator-custody Provider secrets.",
        {
            "set": _command(
                "secret", "secret_set", "Store a credential epoch in local custody and mark active."
            ),
            "list": _command(
                "secret", "secret_list", "List locally stored Provider secret metadata."
            ),
            "remove": _command(
                "secret", "secret_remove", "Remove one epoch or all epochs of a stored secret."
            ),
        },
        module="secret",
        attr="secret_group",
    ),
    "hook": _group(
        "Coding-agent session hooks.",
        {
            "check": _command("hook", "hook_check", "Report new instance events."),
            "session-start": _command(
                "hook", "hook_session_start", "Print attention a new agent session needs."
            ),
            "install": _command(
                "hook", "hook_install", "Add the session-start hook to agent settings."
            ),
        },
        module="hook",
        attr="hook_group",
    ),
    "console": _command(
        "console", "console_cmd", "Open the read-only console in a browser (loopback only)."
    ),
}


def version_line() -> str:
    """What ``cruxible --version`` prints: enough to tell two builds apart.

    The package version, the authoring contract digest's first 12 hex (what a
    daemon must match), and in a source checkout the Git commit, read from the
    checkout's own files (no Git subprocess). Computed only for ``--version``.
    """

    from cruxible_client.contracts.authoring.snapshot_digest import (
        AUTHORING_SDK_CONTRACT_SNAPSHOT_DIGEST,
    )
    from cruxible_core import __version__

    digest = AUTHORING_SDK_CONTRACT_SNAPSHOT_DIGEST.removeprefix("sha256:")[:12]
    commit = _source_checkout_commit()
    return f"cruxible {__version__} (contract {digest}" + (
        f", git {commit[:9]})" if commit else ")"
    )


def _source_checkout_commit() -> str | None:
    """The commit a source checkout's HEAD names, read from its files; None for a wheel."""

    from cruxible_client.contracts.workspace_root import git_repository_directories

    root = Path(__file__).resolve().parents[3]
    if not (root / "pyproject.toml").is_file() or not (root / ".git").exists():
        return None
    try:
        gitdir, common = git_repository_directories(root)
        head = (gitdir / "HEAD").read_text(encoding="utf-8").strip()
        if not head.startswith("ref: "):
            return head or None
        ref = head.removeprefix("ref: ")
        for base in (gitdir, common):
            loose = base / ref
            if loose.is_file():
                return loose.read_text(encoding="utf-8").strip() or None
        packed = common / "packed-refs"
        if packed.is_file():
            for line in packed.read_text(encoding="utf-8").splitlines():
                oid, _, name = line.partition(" ")
                if name == ref:
                    return oid
    except (OSError, RuntimeError, ValueError):
        return None
    return None


def _print_version(ctx: click.Context, _param: click.Parameter, value: bool) -> None:
    if not value or ctx.resilient_parsing:
        return
    click.echo(version_line())
    ctx.exit()


@click.group(cls=LazyGroup, lazy_subcommands=CLI_COMMANDS)
@click.option(
    "--version",
    is_flag=True,
    expose_value=False,
    is_eager=True,
    callback=_print_version,
    help="Show the version, its contract digest (and a checkout's commit) and exit.",
)
@click.option("--quiet", is_flag=True, help="Suppress the write target on stderr.")
@click.option("--server-url", default=None, help="Remote Cruxible server base URL.")
@click.option(
    "--server-socket",
    default=None,
    help="Local Cruxible server Unix socket path.",
)
@click.option(
    "--instance-id",
    default=None,
    help="Opaque server-mode instance ID. Defaults to remembered CLI context.",
)
@click.option(
    "--principal-id",
    default=None,
    envvar="CRUXIBLE_PRINCIPAL_ID",
    help=(
        "Principal this process acts as (also CRUXIBLE_PRINCIPAL_ID). With daemon auth "
        "off it is a claim of identity, not authentication."
    ),
)
@click.option(
    "--no-workspace",
    is_flag=True,
    default=False,
    help="Disable workspace binding discovery (also CRUXIBLE_NO_WORKSPACE=1).",
)
@click.option(
    "--no-autostart",
    is_flag=True,
    default=False,
    help=(
        "Never start a local daemon; a command with none to talk to refuses instead "
        "(also CRUXIBLE_NO_AUTOSTART=1)."
    ),
)
@click.option(
    "--env-file",
    "env_file",
    default=None,
    envvar="CRUXIBLE_ENV_FILE",
    help=(
        "Load Cruxible settings from a file (for example DIR/cruxible.env, also "
        "CRUXIBLE_ENV_FILE). Explicit flags and process environment take precedence."
    ),
)
@click.option(
    "--json-compact",
    is_flag=True,
    default=None,
    help="Emit compact single-line CLI JSON (default in 0.7.3+; kept for compatibility).",
)
@click.option(
    "--pretty",
    "json_pretty",
    is_flag=True,
    default=False,
    help="Pretty-print CLI JSON output with 2-space indentation (also CRUXIBLE_JSON_PRETTY=1).",
)
@click.option(
    "--inline",
    "cli_inline",
    is_flag=True,
    default=False,
    help=(
        "Print heavy CLI outputs inline instead of exporting to .cruxible/inspect/ "
        "(also CRUXIBLE_CLI_INLINE=1)."
    ),
)
@click.pass_context
def cli(
    ctx: click.Context,
    quiet: bool,
    server_url: str | None,
    server_socket: str | None,
    instance_id: str | None,
    principal_id: str | None,
    no_workspace: bool,
    no_autostart: bool,
    env_file: str | None,
    json_compact: bool | None,
    json_pretty: bool,
    cli_inline: bool,
) -> None:
    """Cruxible — hard state for AI agents: governed, queryable, durable, with receipts."""
    env_file_source = ctx.get_parameter_source("env_file")
    if env_file_source is click.core.ParameterSource.ENVIRONMENT and not (env_file or "").strip():
        env_file = None

    if ctx.invoked_subcommand == "mcp":
        # The MCP server reads only its own environment (plus --env-file /
        # CRUXIBLE_ENV_FILE); remembered CLI context, workspace discovery and
        # other root options must neither configure nor break it.
        if env_file is not None:
            ctx.ensure_object(dict)["mcp_env_file"] = env_file
        return
    if ctx.invoked_subcommand in LOCAL_COMMANDS:
        # Local commands read no daemon, workspace or remembered context, so a
        # broken binding or an unreachable daemon never stops them (and hooks
        # stay silent with no update notice).
        return
    # Interactive commands only; it reads a local file and never waits on the network.
    ctx.call_on_close(lambda: _after_command_update_check(ctx))

    from cruxible_client.authoring.context import ContextResolutionError, resolve_context
    from cruxible_client.contracts.workspace_layout import WorkspaceDirectoryConflict
    from cruxible_client.contracts.workspace_root import WorkspaceBoundaryRefused
    from cruxible_core.server.config import resolve_server_settings

    loaded_env_file: Path | None = None
    env_file_provided_principal = False
    if env_file is not None:
        from cruxible_client.authoring.env_file import EnvFileError, apply_env_file
        from cruxible_client.contracts.principals import PRINCIPAL_ID_ENV

        try:
            loaded_env_file, restore_env = apply_env_file(
                env_file,
                explicit_transport=bool(server_url or server_socket),
                explicit_principal=(principal_id or "").strip() or None,
            )
        except EnvFileError as exc:
            raise click.UsageError(str(exc)) from exc
        ctx.call_on_close(restore_env)
        if not (principal_id or "").strip() and (os.environ.get(PRINCIPAL_ID_ENV) or "").strip():
            principal_id = os.environ.get(PRINCIPAL_ID_ENV)
            env_file_provided_principal = True

    workspace_refusal: str | None = None
    try:
        stored = load_cli_context()
        try:
            try:
                resolved = resolve_context(
                    server_url=server_url,
                    server_socket=server_socket,
                    instance_id=instance_id,
                    remembered=stored.as_json(),
                    no_workspace=no_workspace,
                )
            except WorkspaceDirectoryConflict as conflict:
                # An implicitly selected directory that is no workspace (home, a 0.3
                # instance) still lets the command choose its daemon and instance: it
                # runs without a workspace, and any workspace read or write refuses by
                # name. A workspace named by CRUXIBLE_WORKSPACE refuses.
                if os.environ.get("CRUXIBLE_WORKSPACE"):
                    raise
                if conflict.reason != "home":
                    click.echo(f"warning: {conflict}; continuing without a workspace", err=True)
                resolved = resolve_context(
                    server_url=server_url,
                    server_socket=server_socket,
                    instance_id=instance_id,
                    remembered=stored.as_json(),
                    no_workspace=True,
                )
        except (
            ContextResolutionError,
            WorkspaceBoundaryRefused,
            WorkspaceDirectoryConflict,
        ) as refused:
            # Discovery refused. Every command that reads the folder binding
            # refuses with this before its callback (`handle_errors`); only one
            # listed in WORKSPACE_INDEPENDENT_COMMANDS runs. It sees no workspace
            # and no remembered context: a refused workspace never falls back to
            # a remembered instance. A refusal that does not come from discovery
            # or remembered context (two explicit transports) refuses here.
            workspace_refusal = str(refused)
            resolved = resolve_context(
                server_url=server_url,
                server_socket=server_socket,
                instance_id=instance_id,
                remembered={},
                no_workspace=True,
            )
        settings = resolve_server_settings(
            server_url=resolved.server_url,
            server_socket=resolved.server_socket,
        )
    except (
        ConfigError,
        ContextResolutionError,
        WorkspaceBoundaryRefused,
        WorkspaceDirectoryConflict,
    ) as exc:
        raise click.UsageError(str(exc)) from exc
    transport_source: str = resolved.transport_source
    if not (settings.server_url or settings.server_socket):
        # Nothing names a daemon: use the one answering at the state root's default
        # socket, the daemon an MCP adapter finds or starts. A command that needs
        # a daemon starts one there when none answers (`ensure_cli_daemon`).
        from cruxible_core.mcp.daemon import answering_default_socket

        found = answering_default_socket()
        if found is not None:
            settings = dataclasses.replace(settings, server_socket=found)
            transport_source = "state_root"

    for warning in resolved.warnings:
        click.echo(f"warning: {warning}", err=True)

    ctx.ensure_object(dict)
    ctx.obj.update(
        {
            "server_url": settings.server_url,
            "server_socket": settings.server_socket,
            "instance_id": resolved.instance_id,
            "principal_id": (principal_id or "").strip() or None,
            "require_server": settings.require_server,
            "quiet": quiet,
            "json_compact": json_compact,
            "json_pretty": json_pretty,
            "cli_inline": cli_inline,
            "target_transport_source": transport_source,
            "target_instance_source": resolved.instance_source,
            "instance_transport": (
                resolved.server_url.rstrip("/")
                if resolved.instance_id and resolved.server_url
                else (
                    f"unix://{Path(resolved.server_socket).expanduser().resolve()}"
                    if resolved.instance_id and resolved.server_socket
                    else None
                )
            ),
            "context_instance_transport_mismatch": (resolved.instance_transport_mismatch),
            "playbill_workspace": str(resolved.workspace),
            "workspace_source": resolved.workspace_source,
            "workspace_binding_path": (
                None
                if resolved.workspace_binding_path is None
                else str(resolved.workspace_binding_path)
            ),
            "workspace_attached": resolved.workspace_attached,
            "no_workspace": no_workspace or workspace_refusal is not None,
            "no_autostart": no_autostart,
            "workspace_refusal": workspace_refusal,
            "env_file": None if loaded_env_file is None else str(loaded_env_file),
            "env_file_provided_principal": env_file_provided_principal,
            **(
                {"principal_settings": str(loaded_env_file)}
                if env_file_provided_principal and loaded_env_file is not None
                else {}
            ),
        }
    )
    _load_remembered_principal(
        ctx,
        stored,
        resolved.instance_id,
        normalized_transport(settings.server_url, settings.server_socket),
        folder=resolved.workspace if resolved.instance_source == "workspace" else None,
    )


def _load_remembered_principal(
    ctx: click.Context,
    stored: CliContextState,
    instance_id: str | None,
    transport: str | None,
    *,
    folder: Path | None = None,
) -> None:
    """Act as the principal the context remembers for this instance, as if its file was sourced.

    `cruxible init` and `cruxible principal add` remember the ``cruxible.env``
    they write; `cruxible context use --principal ID` picks the active one. A
    process that names its own principal (--principal-id, CRUXIBLE_PRINCIPAL_ID)
    or carries its own key or credential keeps them: an agent launched with its
    own settings file is never overridden. A process that names its principal
    and carries no key is given that principal's own key (and, carrying no
    credential either, its token) by the one key lookup every client uses
    (`cruxible_client.authoring.principal_settings.principal_key`): its
    remembered settings, else the folder record when it names that principal.
    It is never given another principal's.

    Settings are remembered per instance on one daemon endpoint, and the file
    must name that same endpoint: a credential is never offered to another
    daemon, whichever way (flag, environment or workspace) the command chose it.

    When the context remembers no principal for this instance, the bound
    ``folder``'s identity record (`.cruxible/identity.json`, written by `init`)
    names the default, as it does for the MCP server started there: over a local
    socket only, never with a bearer credential.
    """

    from cruxible_core.cli.principal_settings import (
        PRINCIPAL_KEY_ENV,
        PRINCIPAL_TOKEN_ENV,
    )

    obj = ctx.obj
    if obj.get("principal_id"):
        if obj.get("env_file_provided_principal"):
            obj["principal_source"] = "env_file"
        else:
            source = ctx.get_parameter_source("principal_id")
            obj["principal_source"] = (
                "environment" if source is click.core.ParameterSource.ENVIRONMENT else "explicit"
            )
        if instance_id is not None and transport is not None:
            _load_named_principal_key(ctx, stored, str(obj["principal_id"]), instance_id, folder)
        return
    if (
        instance_id is None
        or transport is None
        or any(os.environ.get(name) for name in (PRINCIPAL_KEY_ENV, PRINCIPAL_TOKEN_ENV))
    ):
        return
    entry = stored.principals.get(principal_binding(transport, instance_id))
    if entry is None or entry.active is None or entry.active not in entry.settings:
        if folder is not None and transport.startswith("unix://"):
            if _load_folder_principal(ctx, folder, instance_id):
                return
        elsewhere = sorted(
            key.partition("@")[2]
            for key, item in stored.principals.items()
            if key.partition("@")[0] == instance_id and item.active is not None
        )
        if elsewhere:
            click.echo(
                f"warning: principal settings for {instance_id} are remembered for "
                f"{', '.join(elsewhere)}, not {transport}; acting as no principal",
                err=True,
            )
        return
    path = Path(entry.settings[entry.active])
    try:
        settings = _read_principal_settings_fn()(path)
    except (OSError, ValueError) as exc:
        click.echo(
            f"warning: the remembered settings of principal {entry.active} are unreadable "
            f"({exc}); continuing without a principal. Repair: `cruxible context use "
            "--principal ID` for another principal",
            err=True,
        )
        return
    if (
        settings.instance_id != instance_id
        or settings.principal_id != entry.active
        or settings.transport != transport
    ):
        click.echo(
            f"warning: {path} names principal {settings.principal_id} of instance "
            f"{settings.instance_id} at {settings.transport}, not {entry.active} of "
            f"{instance_id} at {transport}; acting as no principal",
            err=True,
        )
        return
    _act_as(
        ctx,
        settings.environment(),
        principal_id=settings.principal_id,
        source="remembered",
        settings_path=str(settings.path),
    )


def _principal_key_fn() -> Callable[..., Any]:
    cached = globals().get("principal_key")
    if cached is not None:
        return cast("Callable[..., Any]", cached)
    from cruxible_client.authoring.principal_settings import principal_key as fn

    globals()["principal_key"] = fn
    return fn


def _read_principal_settings_fn() -> Callable[..., Any]:
    cached = globals().get("read_principal_settings")
    if cached is not None:
        return cast("Callable[..., Any]", cached)
    from cruxible_core.cli.principal_settings import read_principal_settings as fn

    globals()["read_principal_settings"] = fn
    return fn


def __getattr__(name: str) -> Any:
    if name == "principal_key":
        return _principal_key_fn()
    if name == "read_principal_settings":
        return _read_principal_settings_fn()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _load_named_principal_key(
    ctx: click.Context,
    stored: CliContextState,
    principal_id: str,
    instance_id: str,
    folder: Path | None,
) -> None:
    """Give a process that names its principal and no key that principal's own key.

    `CRUXIBLE_PRINCIPAL_ID=reviewer cruxible proposal approve ID` then signs
    wherever the reviewer's settings are remembered. A process that carries a
    key keeps it; a token is added only from the same principal's remembered
    settings, and only when the process carries none. The principal the
    process named stays its principal whatever the command turns out to do.

    The key is exported with the principal it belongs to (CRUXIBLE_PRINCIPAL_ID),
    as a sourced settings file sets both: a key the CLI loaded is never an
    unnamed key, so the lookup never offers it to another signer
    (`--principal-id owner ... --signer-id reviewer`).
    """

    from cruxible_core.cli.principal_settings import (
        PRINCIPAL_ID_ENV,
        PRINCIPAL_KEY_ENV,
        PRINCIPAL_TOKEN_ENV,
    )

    if os.environ.get(PRINCIPAL_KEY_ENV):
        return
    obj = ctx.obj
    key = _principal_key_fn()(
        principal_id,
        instance_id=instance_id,
        server_url=obj.get("server_url"),
        server_socket=obj.get("server_socket"),
        remembered=stored.as_json(),
        folder=folder,
    )
    if key is None or key.source not in ("remembered_settings", "folder"):
        # The default key directory is read where a key is needed, not exported.
        return
    environment = {
        PRINCIPAL_ID_ENV: principal_id,
        PRINCIPAL_KEY_ENV: str(key.private_key_path),
    }
    if key.token is not None and not os.environ.get(PRINCIPAL_TOKEN_ENV):
        # From the one read that verified the settings name this principal on
        # this instance and endpoint: the file is never read a second time.
        environment[PRINCIPAL_TOKEN_ENV] = key.token
    previous = {name: os.environ.get(name) for name in environment}

    def restore() -> None:
        for name, value in previous.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value

    def forget() -> None:
        # A command that turns out to act on another instance (init in a new
        # folder) drops the key and token it was handed, not the named principal.
        restore()
        for name in ("principal_settings", "principal_key_source"):
            obj.pop(name, None)

    os.environ.update(environment)
    ctx.call_on_close(restore)
    obj["principal_settings"] = None if key.settings_path is None else str(key.settings_path)
    obj["principal_key_source"] = key.source
    obj["forget_remembered_principal"] = forget


def _act_as(
    ctx: click.Context,
    environment: dict[str, str],
    *,
    principal_id: str,
    source: str,
    settings_path: str | None,
) -> None:
    """Act as ``principal_id`` for this command, as if its settings were sourced."""

    from cruxible_core.cli.principal_settings import (
        PRINCIPAL_ID_ENV,
        PRINCIPAL_KEY_ENV,
        PRINCIPAL_TOKEN_ENV,
    )

    obj = ctx.obj
    variables = (PRINCIPAL_ID_ENV, PRINCIPAL_KEY_ENV, PRINCIPAL_TOKEN_ENV)
    previous = {name: os.environ.get(name) for name in variables}

    def restore() -> None:
        for name, value in previous.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value

    def forget() -> None:
        # A command that turns out to act on another instance (init in a new
        # folder) drops the remembered principal it was handed.
        restore()
        for key in (
            "principal_id",
            "principal_source",
            "principal_settings",
            "principal_key_source",
            "folder_identity",
            "folder_identity_refused",
        ):
            obj.pop(key, None)

    os.environ.update(environment)
    ctx.call_on_close(restore)
    obj["principal_id"] = principal_id
    obj["principal_source"] = source
    obj["principal_settings"] = settings_path
    obj["principal_key_source"] = "folder" if source == "folder" else "remembered_settings"
    obj["forget_remembered_principal"] = forget


def _load_folder_principal(ctx: click.Context, folder: Path, instance_id: str) -> bool:
    """Act as the bound folder's default principal (`.cruxible/identity.json`), if it names one.

    The MCP server started in this folder acts as the same principal, after the
    same check (`cruxible_client.authoring.folder_identity.check_folder_identity`):
    key custody, then the daemon's principal registry and the key's public half.
    That check needs the daemon, so it runs before this command's first daemon
    call (`_common._get_client`), not here: a command that never calls the daemon
    (`server stop`, `context show`'s local half) still runs. A record that cannot
    be used is kept as its typed refusal, raised by that first daemon call.
    """

    from cruxible_client.authoring.folder_identity import (
        FolderIdentityRefused,
        folder_identity_path,
        read_bound_folder_identity,
    )
    from cruxible_core.cli.principal_settings import PRINCIPAL_ID_ENV, PRINCIPAL_KEY_ENV

    path = folder_identity_path(folder)
    try:
        record = read_bound_folder_identity(folder, instance_id=instance_id)
    except FolderIdentityRefused as refused:
        ctx.obj["folder_identity_refused"] = refused
        return True
    if record is None:
        return False
    settings = Path(record.key_dir) / "cruxible.env"
    _act_as(
        ctx,
        # The record names a principal and its key only; a token is never loaded from it.
        {PRINCIPAL_ID_ENV: record.principal_id, PRINCIPAL_KEY_ENV: str(record.private_key_path)},
        principal_id=record.principal_id,
        source="folder",
        settings_path=str(settings) if settings.is_file() else None,
    )
    ctx.obj["folder_identity"] = (record, path, folder)
    return True
