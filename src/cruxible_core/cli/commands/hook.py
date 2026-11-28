"""`cruxible hook`: a coding-agent ``SessionStart`` hook that surfaces Cruxible attention.

``hook session-start`` reads ``cruxible next`` for the instance the current
folder is attached to and prints a short attention summary, three to five
lines, only when there is something a new session should know: drifted
citations, stale dependencies, unread inbox items, or proposals awaiting
review. Everything else prints nothing and exits 0: a clean queue, a folder
with no attached workspace, no daemon answering, a daemon on another contract,
any error, or a read that does not finish within ``--timeout`` seconds. It
never starts a daemon and never writes.

``hook install`` adds the command to a Claude Code settings file
(``.claude/settings.json`` by default) as a ``SessionStart`` hook, or prints the
snippet for another host with ``--print``. Hosts that follow the same
convention add a hook command's stdout to the session's context.
"""

from __future__ import annotations

import json
import os
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import click

from cruxible_core.cli.commands._common import _emit_json
from cruxible_core.cli.main import handle_errors

DEFAULT_HOOK_COMMAND = "cruxible hook session-start"
DEFAULT_SETTINGS = Path(".claude") / "settings.json"
DEFAULT_TIMEOUT_S = 8.0
#: The page size read; a larger queue reports its counts with a ``+``.
_PAGE = 200

#: The ``next`` reasons a new session is told about, by summary line.
ATTENTION_REASONS: Mapping[str, tuple[str, ...]] = {
    "drifted citations": ("citation_drifted",),
    "stale dependencies": ("claim_dependency_stale",),
    "unread inbox items": ("line_inbox_unread",),
    "proposals awaiting review": ("proposal_awaiting_approval", "proposal_awaiting_activation"),
}
_SINGULAR = {
    "drifted citations": "drifted citation",
    "stale dependencies": "stale dependency",
    "unread inbox items": "unread inbox item",
    "proposals awaiting review": "proposal awaiting review",
}


@dataclass(frozen=True)
class AttentionTarget:
    """The instance a folder is attached to and the daemon that already answers for it."""

    instance_id: str
    workspace: Path
    server_url: str | None
    server_socket: str | None
    principal_id: str | None = None


def attention_target(cwd: Path) -> AttentionTarget | None:
    """The attached workspace's instance and an answering daemon, or None.

    Only a folder bound to an instance (``.cruxible/`` with an attached
    binding, found from ``cwd`` upward) has a target. Transport follows the
    CLI's order (environment, binding, remembered context) and falls back to a
    daemon already answering on the default socket; none is ever started.
    """

    from cruxible_client.authoring.context import resolve_context
    from cruxible_core.cli.context import load_cli_context
    from cruxible_core.mcp.daemon import answering_default_socket
    from cruxible_core.server.config import resolve_server_settings

    stored = load_cli_context()
    resolved = resolve_context(remembered=stored.as_json(), cwd=cwd)
    if not resolved.workspace_attached or not resolved.instance_id:
        return None
    settings = resolve_server_settings(
        server_url=resolved.server_url, server_socket=resolved.server_socket
    )
    server_url, server_socket = settings.server_url, settings.server_socket
    if not (server_url or server_socket):
        server_socket = answering_default_socket()
        if server_socket is None:
            return None
    return AttentionTarget(
        resolved.instance_id,
        resolved.workspace,
        server_url,
        server_socket,
        _session_principal(stored, resolved.instance_id, server_url, server_socket, resolved),
    )


def _session_principal(
    stored: Any,
    instance_id: str,
    server_url: str | None,
    server_socket: str | None,
    resolved: Any,
) -> str | None:
    """Who a session started here acts as, so ``next`` ranks the proposals that
    principal can act on: ``CRUXIBLE_PRINCIPAL_ID``, else the principal the CLI
    context remembers for this instance, else the folder identity record."""

    from cruxible_client.authoring.folder_identity import read_bound_folder_identity
    from cruxible_core.cli.context import normalized_transport, principal_binding

    named = (os.environ.get("CRUXIBLE_PRINCIPAL_ID") or "").strip()
    if named:
        return named
    transport = normalized_transport(server_url, server_socket)
    if transport is not None:
        entry = stored.principals.get(principal_binding(transport, instance_id))
        if entry is not None and entry.active is not None:
            return str(entry.active)
    if resolved.instance_source == "workspace":
        try:
            record = read_bound_folder_identity(resolved.workspace, instance_id=instance_id)
        except Exception:  # noqa: BLE001 - an unusable record names no one
            return None
        if record is not None:
            return str(record.principal_id)
    return None


def read_attention(target: AttentionTarget) -> tuple[dict[str, int], bool]:
    """Counts per summary line from one ``next`` page, and whether the page was cut."""

    from cruxible_client.authoring.workspace import (
        observe_next_workspace,
        observe_next_workspace_with_coverage,
    )
    from cruxible_client.compatibility import check_daemon_compatibility
    from cruxible_client.transport.http import CruxibleClient
    from cruxible_core.coverage.contracts import CoverageAccessProfile
    from cruxible_core.server.config import get_runtime_bearer_token

    profile = CoverageAccessProfile(
        profile_id="hook-session-start", permitted_access_classes=("instance", "public")
    ).model_dump(mode="json")
    stamped = datetime.now(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")
    with CruxibleClient(
        base_url=target.server_url,
        socket_path=target.server_socket,
        token=get_runtime_bearer_token(),
        principal_id=target.principal_id,
        permission_ceiling="read_only",
    ) as client:
        check_daemon_compatibility(client)
        observed, coordinate = observe_next_workspace_with_coverage(
            client,
            target.instance_id,
            target.workspace,
            observation=observe_next_workspace(target.workspace),
            access_profile=profile,
        )
        result = client.next(
            target.instance_id,
            evaluation_time=stamped,
            access_profile=profile,
            at=coordinate,
            workspace_observation=observed,
            limit=_PAGE,
        )
    return attention_counts(result.items), result.next_cursor is not None


def attention_counts(items: Sequence[Any]) -> dict[str, int]:
    """How many of each attention kind the rows name; inbox rows count their unread items."""

    counts: dict[str, int] = {}
    by_reason = {
        reason: label for label, reasons in ATTENTION_REASONS.items() for reason in reasons
    }
    for item in items:
        label = by_reason.get(item.reason)
        if label is None:
            continue
        weight = 1
        if item.reason == "line_inbox_unread" and isinstance(item.detail, Mapping):
            unread = item.detail.get("unread")
            if isinstance(unread, int) and unread > 0:
                weight = unread
        counts[label] = counts.get(label, 0) + weight
    return counts


def render_attention(instance_id: str, counts: Mapping[str, int], *, truncated: bool) -> str | None:
    """The summary a session starts with (header, one line per kind, footer), or None."""

    lines = []
    for label in ATTENTION_REASONS:
        count = counts.get(label, 0)
        if count:
            noun = _SINGULAR[label] if count == 1 and not truncated else label
            lines.append(f"- {count}{'+' if truncated else ''} {noun}")
    if not lines:
        return None
    return "\n".join(
        [
            f"Cruxible attention in {instance_id}:",
            *lines,
            "Run `cruxible next` for the rows and their repairs before related work.",
        ]
    )


def session_start_summary(cwd: Path, *, timeout: float = DEFAULT_TIMEOUT_S) -> str | None:
    """The summary for ``cwd``, or None on a clean queue, no target, any error or timeout."""

    outcome: list[str | None] = []

    def work() -> None:
        try:
            from cruxible_client.authoring.env_file import apply_env_file

            apply_env_file(None)
            target = attention_target(cwd)
            if target is None:
                outcome.append(None)
                return
            counts, truncated = read_attention(target)
            outcome.append(render_attention(target.instance_id, counts, truncated=truncated))
        except Exception:  # noqa: BLE001 - a session hook never fails its host
            outcome.append(None)

    thread = threading.Thread(target=work, name="cruxible-session-start", daemon=True)
    thread.start()
    thread.join(timeout)
    return outcome[0] if outcome else None


@click.group("hook")
def hook_group() -> None:
    """Coding-agent session hooks."""


@hook_group.command("session-start")
@click.option(
    "--dir",
    "directory",
    type=click.Path(path_type=Path, file_okay=False),
    default=None,
    help="Folder to check instead of the current directory.",
)
@click.option(
    "--timeout",
    type=click.FloatRange(min=0.1),
    default=DEFAULT_TIMEOUT_S,
    show_default=True,
    help="Seconds to wait for the daemon before printing nothing.",
)
@handle_errors
def hook_session_start(directory: Path | None, timeout: float) -> None:
    """Print a short attention summary when the attached instance needs it.

    Silent, exit 0, when the queue holds none of: drifted citations, stale
    dependencies, unread inbox items, proposals awaiting review; and when no
    workspace is attached, no daemon answers, or anything fails.
    """

    summary = session_start_summary((directory or Path.cwd()).resolve(), timeout=timeout)
    if summary:
        click.echo(summary)


def session_start_hook_entry(command: str = DEFAULT_HOOK_COMMAND) -> dict[str, Any]:
    """The Claude Code ``SessionStart`` hook group that runs ``command``."""

    return {"hooks": [{"type": "command", "command": command, "timeout": 15}]}


def _has_command(groups: object, command: str) -> bool:
    if not isinstance(groups, list):
        return False
    for group in groups:
        hooks = group.get("hooks") if isinstance(group, dict) else None
        if isinstance(hooks, list) and any(
            isinstance(hook, dict) and hook.get("command") == command for hook in hooks
        ):
            return True
    return False


def install_session_start_hook(settings_path: Path, command: str) -> bool:
    """Add the hook to ``settings_path`` (created when absent); False when already there.

    Every other setting and hook is kept. A file that is not a JSON object is
    refused, never overwritten.
    """

    settings: dict[str, Any] = {}
    if settings_path.exists():
        try:
            loaded = json.loads(settings_path.read_text(encoding="utf-8") or "{}")
        except json.JSONDecodeError as exc:
            raise click.ClickException(
                f"{settings_path} is not valid JSON ({exc}); fix it, or add the hook by hand "
                "(cruxible hook install --print)"
            ) from exc
        if not isinstance(loaded, dict):
            raise click.ClickException(f"{settings_path} is not a JSON object")
        settings = loaded
    hooks = settings.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        raise click.ClickException(f"{settings_path}: hooks is not a JSON object")
    groups = hooks.setdefault("SessionStart", [])
    if not isinstance(groups, list):
        raise click.ClickException(f"{settings_path}: hooks.SessionStart is not a list")
    if _has_command(groups, command):
        return False
    groups.append(session_start_hook_entry(command))
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    staged = settings_path.with_name(f".{settings_path.name}.{os.getpid()}.tmp")
    staged.write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")
    staged.replace(settings_path)
    return True


@hook_group.command("install")
@click.option(
    "--settings",
    "settings_path",
    type=click.Path(path_type=Path, dir_okay=False),
    default=None,
    help="Settings file to edit (default .claude/settings.json in the current directory).",
)
@click.option(
    "--command",
    "command",
    default=DEFAULT_HOOK_COMMAND,
    show_default=True,
    help="Command the hook runs (for example 'uvx cruxible hook session-start').",
)
@click.option(
    "--print", "print_only", is_flag=True, default=False, help="Print the snippet; write nothing."
)
@click.option("--json", "output_json", is_flag=True, default=False, help="Emit JSON.")
@handle_errors
def hook_install(
    settings_path: Path | None, command: str, print_only: bool, output_json: bool
) -> None:
    """Add the session-start hook to a Claude Code settings file.

    Idempotent: a file that already runs the command is left unchanged.
    """

    snippet = {"hooks": {"SessionStart": [session_start_hook_entry(command)]}}
    if print_only:
        _emit_json(snippet)
        return
    path = settings_path or Path.cwd() / DEFAULT_SETTINGS
    added = install_session_start_hook(path, command)
    if output_json:
        _emit_json({"settings": str(path), "command": command, "added": added})
        return
    click.echo(f"{'added' if added else 'unchanged'}: SessionStart hook {command!r} in {path}")
