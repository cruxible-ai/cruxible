"""`cruxible hook`: a coding-agent ``SessionStart`` hook that surfaces Cruxible state.

``hook session-start`` reads ``cruxible next`` for the instance the current
folder is attached to. When there is attention work a new session should know
about (drifted citations, stale dependencies, unread inbox items, or proposals
awaiting review), it prints a short attention summary of three to five lines.
When the queue is clean, it prints one quiet orientation line naming the
attached instance, claim count, and live Subject kinds so a new session still
knows Cruxible tracks this workspace (pass ``--quiet-when-clean`` to print
nothing on a clean queue). Everything else prints nothing and exits 0: a folder
with no attached workspace, no daemon answering, a daemon on another contract,
any error, or a read that does not finish within ``--timeout`` seconds. It
never starts a daemon and never writes.

``hook install`` adds the command to a Claude Code settings file
(``.claude/settings.json`` by default) as a ``SessionStart`` hook, or prints the
snippet for another host with ``--print``. Hosts that follow the same
convention add a hook command's stdout to the session's context.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import click

from cruxible_core.cli.commands._common import _emit_json
from cruxible_core.cli.commands._event_cursor import load_cursor, save_cursor
from cruxible_core.cli.main import handle_errors

if TYPE_CHECKING:
    from cruxible_client.contracts import InstanceEventsResponseV1

CHECK_COMMAND = "cruxible hook check"
DEFAULT_HOOK_COMMAND = "cruxible hook session-start"
DEFAULT_SETTINGS = Path(".claude") / "settings.json"
DEFAULT_TIMEOUT_S = 8.0
#: The page size read; a larger queue reports its counts with a ``+``.
_PAGE = 200
#: Maximum kinds fetched on a clean queue to summarize what the instance tracks.
_ORIENT_KINDS_LIMIT = 50
#: Maximum kind names printed inline on the one-line clean-queue orientation.
_MAX_ORIENT_KINDS = 5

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


@dataclass(frozen=True)
class CleanOrientation:
    """Compact instance summary printed on one line when the attention queue is clean."""

    claims: int
    kinds: tuple[str, ...]
    more_kinds: int = 0
    kinds_truncated: bool = False
    populated_kinds: bool = False


@dataclass(frozen=True)
class SessionAttention:
    """Attention counts from ``next`` plus optional clean-queue orientation."""

    counts: dict[str, int]
    truncated: bool
    orientation: CleanOrientation | None = None


def clean_orientation_from_orient(orient: Any) -> CleanOrientation:
    """Distill an ``orient`` response into the claim count and top kind names."""

    claims = 0
    artifacts = getattr(orient, "artifacts", None)
    claim_counts = getattr(artifacts, "claims", None) if artifacts is not None else None
    if claim_counts is not None and isinstance(claim_counts.accepted, int):
        claims = claim_counts.accepted
    raw_kinds = tuple(getattr(orient, "kinds", None) or ())
    truncated = bool(getattr(orient, "truncated", False))
    populated = [item for item in raw_kinds if item.subjects > 0]
    if populated:
        ordered = sorted(populated, key=lambda item: (-item.subjects, item.kind))
        shown = tuple(item.kind for item in ordered[:_MAX_ORIENT_KINDS])
        more = max(0, len(ordered) - len(shown))
        return CleanOrientation(
            claims=claims,
            kinds=shown,
            more_kinds=more,
            kinds_truncated=truncated,
            populated_kinds=True,
        )
    ordered = sorted(raw_kinds, key=lambda item: item.kind)
    shown = tuple(item.kind for item in ordered[:_MAX_ORIENT_KINDS])
    more = max(0, len(ordered) - len(shown))
    return CleanOrientation(
        claims=claims,
        kinds=shown,
        more_kinds=more,
        kinds_truncated=truncated,
        populated_kinds=False,
    )


def read_attention(
    target: AttentionTarget, *, include_orientation: bool = True
) -> SessionAttention:
    """Counts per summary line from one ``next`` page, plus clean orientation when empty."""

    from cruxible_client.authoring.workspace import observe_next_workspace_with_coverage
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
        counts = attention_counts(result.items)
        truncated = result.next_cursor is not None
        orientation: CleanOrientation | None = None
        if not counts and include_orientation:
            orient = client.orient(
                target.instance_id,
                at=coordinate,
                limit=_ORIENT_KINDS_LIMIT,
            )
            orientation = clean_orientation_from_orient(orient)
    return SessionAttention(counts=counts, truncated=truncated, orientation=orientation)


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


def render_clean_orientation(instance_id: str, orientation: CleanOrientation) -> str:
    """One quiet orientation line when an attached instance's attention queue is clean."""

    claim_noun = "claim" if orientation.claims == 1 else "claims"
    parts = [f"{orientation.claims} {claim_noun}"]
    if orientation.kinds:
        shown = ", ".join(orientation.kinds)
        if orientation.more_kinds > 0:
            suffix = (
                f" +{orientation.more_kinds}+ more"
                if orientation.kinds_truncated
                else f" +{orientation.more_kinds} more"
            )
            shown += suffix
        elif orientation.kinds_truncated:
            shown += " +more"
        if orientation.populated_kinds:
            parts[0] = f"{orientation.claims} {claim_noun} across {shown}"
        else:
            parts.append(f"kinds: {shown}")
    parts.append("queue clean")
    detail = "; ".join(parts)
    if orientation.claims > 0:
        hint = (
            "Check `cruxible orient` or `cruxible query` before decisions or "
            "re-deriving settled facts."
        )
    else:
        hint = "Check `cruxible orient` before decisions or re-deriving settled facts."
    return f"Cruxible attached ({instance_id}: {detail}). {hint}"


def session_start_summary(
    cwd: Path,
    *,
    timeout: float = DEFAULT_TIMEOUT_S,
    quiet_when_clean: bool = False,
) -> str | None:
    """The summary for ``cwd``, or None on no target, any error, timeout, or quiet clean queue."""

    outcome: list[str | None] = []

    def work() -> None:
        try:
            from cruxible_client.authoring.env_file import apply_env_file

            apply_env_file(None)
            target = attention_target(cwd)
            if target is None:
                outcome.append(None)
                return
            attention = read_attention(target, include_orientation=not quiet_when_clean)
            rendered = render_attention(
                target.instance_id, attention.counts, truncated=attention.truncated
            )
            if rendered is None and not quiet_when_clean and attention.orientation is not None:
                rendered = render_clean_orientation(target.instance_id, attention.orientation)
            outcome.append(rendered)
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
@click.option(
    "--quiet-when-clean",
    is_flag=True,
    default=False,
    help="Print nothing when the attention queue is clean.",
)
@handle_errors
def hook_session_start(directory: Path | None, timeout: float, quiet_when_clean: bool) -> None:
    """Print an attention summary or one-line orientation for the attached instance.

    Prints a three-to-five-line attention summary when the queue holds drifted
    citations, stale dependencies, unread inbox items, or proposals awaiting
    review; prints one quiet orientation line when the queue is clean (unless
    ``--quiet-when-clean`` is set). Silent, exit 0, when no workspace is
    attached, no daemon answers, or anything fails.
    """

    summary = session_start_summary(
        (directory or Path.cwd()).resolve(),
        timeout=timeout,
        quiet_when_clean=quiet_when_clean,
    )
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


def _entries(command: str, active: bool) -> dict[str, str]:
    entries = {"SessionStart": command}
    if active:
        check_command = (
            command.removesuffix("session-start") + "check"
            if command.endswith("hook session-start")
            else CHECK_COMMAND
        )
        entries["UserPromptSubmit"] = check_command
    return entries


def install_session_start_hook(settings_path: Path, command: str, *, active: bool = False) -> bool:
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
    added = False
    for event, cmd in _entries(command, active).items():
        groups = hooks.setdefault(event, [])
        if not isinstance(groups, list):
            raise click.ClickException(f"{settings_path}: hooks.{event} is not a list")
        if not _has_command(groups, cmd):
            groups.append(session_start_hook_entry(cmd))
            added = True
    if not added:
        return False
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    staged = settings_path.with_name(f".{settings_path.name}.{os.getpid()}.tmp")
    staged.write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")
    staged.replace(settings_path)
    return True


@hook_group.command("install")
@click.option("--active", is_flag=True, help="Also check for events on UserPromptSubmit.")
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
    settings_path: Path | None, command: str, print_only: bool, output_json: bool, active: bool
) -> None:
    """Add the session-start hook to a Claude Code settings file.

    Idempotent: a file that already runs the command is left unchanged.
    """

    snippet = {
        "hooks": {
            event: [session_start_hook_entry(cmd)]
            for event, cmd in _entries(command, active).items()
        }
    }
    if print_only:
        _emit_json(snippet)
        return
    path = settings_path or Path.cwd() / DEFAULT_SETTINGS
    added = install_session_start_hook(path, command, active=active)
    if output_json:
        _emit_json({"settings": str(path), "command": command, "added": added})
        return
    label = (
        "SessionStart and UserPromptSubmit hooks" if active else f"SessionStart hook {command!r}"
    )
    click.echo(f"{'added' if added else 'unchanged'}: {label} in {path}")


def _check_events(
    directory: Path | None, cursor_file: Path | None
) -> tuple[Path, InstanceEventsResponseV1] | None:
    from cruxible_client.authoring.env_file import apply_env_file
    from cruxible_client.errors import DataValidationError
    from cruxible_client.transport.http import CruxibleClient
    from cruxible_core.server.config import get_runtime_bearer_token

    apply_env_file(None)
    target = attention_target((directory or Path.cwd()).resolve())
    if target is None:
        return None
    if cursor_file is None:
        key = hashlib.sha256(f"{target.instance_id}{target.workspace}".encode()).hexdigest()[:16]
        cursor_file = Path.home() / ".cruxible" / "hook-cursors" / f"{key}.json"
    try:
        after = load_cursor(cursor_file)
    except (ValueError, json.JSONDecodeError):
        after = None
    with CruxibleClient(
        base_url=target.server_url,
        socket_path=target.server_socket,
        token=get_runtime_bearer_token(),
        principal_id=target.principal_id,
        permission_ceiling="read_only",
    ) as client:
        try:
            page = client.read_events(target.instance_id, after=after, wait=0)
        except DataValidationError:
            if after is None:
                raise
            after = None
            page = client.read_events(target.instance_id, after=None, wait=0)
    return (cursor_file, page) if page.cursor != after or page.resync_required else None


@hook_group.command("check")
@click.option("--directory", type=click.Path(path_type=Path, file_okay=False))
@click.option("--cursor-file", type=click.Path(path_type=Path, dir_okay=False))
@click.option("--timeout", type=click.FloatRange(min=0.0), default=5.0, show_default=True)
@click.option("--json", "output_json", is_flag=True)
def hook_check(
    directory: Path | None, cursor_file: Path | None, timeout: float, output_json: bool
) -> None:
    """Report new instance events since the previous check. The first check is silent."""
    outcome: list[tuple[Path, InstanceEventsResponseV1]] = []

    def work() -> None:
        try:
            result = _check_events(directory, cursor_file)
            if result:
                outcome.append(result)
        except Exception:
            return  # Never interrupt the host.

    try:
        thread = threading.Thread(target=work, daemon=True, name="cruxible-hook-check")
        thread.start()
        thread.join(timeout)
        if thread.is_alive() or not outcome:
            return
        # A late worker must never advance a cursor past an unreported event.
        path, page = outcome[0]
        save_cursor(path, page.cursor)
        if page.resync_required:
            message = "events missed since last check"
        elif page.events:
            summaries = "; ".join(e.summary for e in page.events[:3])
            count = len(page.events)
            message = (
                f"{count}{'+' if page.has_more else ''} new event{'s' if count != 1 else ''} — "
                f"{summaries}"
            )
        else:
            return
        click.echo(
            page.model_dump_json()
            if output_json
            else f"Cruxible ({page.instance_id}): {message}. Run `cruxible next`."
        )
    except Exception:
        return
