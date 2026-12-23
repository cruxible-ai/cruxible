"""`cruxible hook`: coding-agent lifecycle hooks that surface Cruxible state.

``hook session-start`` reads ``cruxible next`` for the instance the current
folder is attached to. When there is attention work a new session should know
about (drifted citations, stale dependencies, unread inbox items, or proposals
awaiting review), it prints a short attention summary of three to five lines.
When the queue is clean, it prints one quiet orientation line naming the
attached instance, claim count, and live Subject kinds so a new session still
knows Cruxible tracks this workspace (pass ``--quiet-when-clean`` to print
nothing on a clean queue). Everything else stays silent (or emits an empty
harness JSON no-op when ``--format`` selects a JSON harness) and exits 0: a
folder with no attached workspace, no daemon answering, a daemon on another
contract, any error, or a read that does not finish within ``--timeout``
seconds. It never starts a daemon and never writes.

``hook install`` writes hook entries for a supported coding-agent harness
(``claude``, ``codex``, ``gemini``, or ``antigravity``; default ``claude`` in
``.claude/settings.json``), or prints the JSON snippet with ``--print``.
``--format`` on ``session-start`` and ``check`` adapts stdout to each harness's
context-injection contract (plain text for Claude Code and Codex CLI, or strict
JSON envelopes for Gemini CLI, Antigravity, Cursor, VS Code/GitHub Copilot, and
Cline).
"""

from __future__ import annotations

import hashlib
import json
import os
import shlex
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import click

from cruxible_core.cli.commands._common import _emit_json
from cruxible_core.cli.commands._event_cursor import cursor_lock, load_cursor, save_cursor
from cruxible_core.cli.main import handle_errors

if TYPE_CHECKING:
    from cruxible_client.contracts import InstanceEventsResponseV1

CHECK_COMMAND = "cruxible hook check"
DEFAULT_HOOK_COMMAND = "cruxible hook session-start"
DEFAULT_SETTINGS = Path(".claude") / "settings.json"
DEFAULT_TIMEOUT_S = 8.0
HOOK_FORMATS = ("text", "gemini", "antigravity", "cursor", "copilot", "cline")
HOOK_HARNESSES = ("claude", "codex", "gemini", "antigravity")
_HARNESS_SETTINGS: Mapping[str, Path] = {
    "claude": DEFAULT_SETTINGS,
    "codex": Path(".codex") / "hooks.json",
    "gemini": Path(".gemini") / "settings.json",
    "antigravity": Path(".agents") / "hooks.json",
}
_HARNESS_FORMATS: Mapping[str, str] = {
    "claude": "text",
    "codex": "text",
    "gemini": "gemini",
    "antigravity": "antigravity",
}
_STDIN_READ_CAP_BYTES = 1024 * 1024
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
            allow_unchanged_shortcut=True,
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


def _read_hook_stdin() -> dict[str, Any] | None:
    """Read an optional JSON hook payload from non-interactive stdin."""

    try:
        if sys.stdin is None or sys.stdin.isatty():
            return None
        raw = sys.stdin.read(_STDIN_READ_CAP_BYTES)
    except Exception:  # noqa: BLE001 - hooks must never fail on stdin issues
        return None
    if not raw or not raw.strip():
        return None
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _cwd_from_stdin(payload: Mapping[str, Any] | None) -> Path | None:
    """Extract an existing workspace directory from a harness stdin payload."""

    if not payload:
        return None
    raw_cwd = payload.get("cwd")
    if isinstance(raw_cwd, str) and raw_cwd.strip():
        candidate = Path(raw_cwd).expanduser()
        if candidate.is_dir():
            return candidate
    for list_key in ("workspacePaths", "workspaceRoots"):
        workspaces = payload.get(list_key)
        if isinstance(workspaces, list):
            for item in workspaces:
                if isinstance(item, str) and item.strip():
                    candidate = Path(item).expanduser()
                    if candidate.is_dir():
                        return candidate
    return None


def format_hook_output(
    text: str | None,
    *,
    output_format: str = "text",
    event: str = "session-start",
) -> str | None:
    """Format a hook message (or silence) for the target harness stdout contract."""

    fmt = output_format.lower()
    if fmt == "text":
        return text
    if fmt == "gemini":
        if not text:
            return "{}"
        event_name = "SessionStart" if event == "session-start" else "BeforeAgent"
        return json.dumps(
            {
                "hookSpecificOutput": {
                    "hookEventName": event_name,
                    "additionalContext": text,
                }
            }
        )
    if fmt == "antigravity":
        if not text:
            return "{}"
        return json.dumps({"injectSteps": [{"systemMessage": {"systemMessage": text}}]})
    if fmt == "cursor":
        payload: dict[str, Any] = {"continue": True}
        if text:
            payload["additional_context"] = text
        return json.dumps(payload)
    if fmt == "copilot":
        if not text:
            return "{}"
        return json.dumps({"additionalContext": text})
    if fmt == "cline":
        payload = {"cancel": False}
        if text:
            payload["contextModification"] = text
        return json.dumps(payload)
    raise click.BadParameter(f"unsupported format: {output_format}")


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
@click.option(
    "--format",
    "output_format",
    type=click.Choice(HOOK_FORMATS, case_sensitive=False),
    default="text",
    show_default=True,
    help=(
        "Output envelope for the target harness "
        "(text, gemini, antigravity, cursor, copilot, cline)."
    ),
)
@handle_errors
def hook_session_start(
    directory: Path | None, timeout: float, quiet_when_clean: bool, output_format: str
) -> None:
    """Print an attention summary or one-line orientation for the attached instance.

    Prints a three-to-five-line attention summary when the queue holds drifted
    citations, stale dependencies, unread inbox items, or proposals awaiting
    review; prints one quiet orientation line when the queue is clean (unless
    ``--quiet-when-clean`` is set). Silent (or empty JSON no-op for JSON
    formats), exit 0, when no workspace is attached, no daemon answers, or
    anything fails.
    """

    fmt = output_format.lower()
    stdin_payload = _read_hook_stdin() if fmt != "text" else None
    resolved_dir = directory or _cwd_from_stdin(stdin_payload) or Path.cwd()
    summary = session_start_summary(
        resolved_dir.resolve(),
        timeout=timeout,
        quiet_when_clean=quiet_when_clean,
    )
    rendered = format_hook_output(summary, output_format=fmt, event="session-start")
    if rendered is not None:
        click.echo(rendered)


def session_start_hook_entry(
    command: str = DEFAULT_HOOK_COMMAND,
    *,
    harness: str = "claude",
    name: str | None = None,
) -> dict[str, Any]:
    """The harness hook entry that runs ``command``."""

    target = harness.lower()
    if target == "antigravity":
        return {"type": "command", "command": command, "timeout": 15}
    handler: dict[str, Any] = {
        "type": "command",
        "command": command,
        "timeout": 15000 if target == "gemini" else 15,
    }
    if target == "gemini" and name:
        handler["name"] = name
    return {"hooks": [handler]}


def _has_command(groups: object, command: str, *, flat: bool = False) -> bool:
    if not isinstance(groups, list):
        return False
    if flat:
        return any(isinstance(entry, dict) and entry.get("command") == command for entry in groups)
    for group in groups:
        hooks = group.get("hooks") if isinstance(group, dict) else None
        if isinstance(hooks, list) and any(
            isinstance(hook, dict) and hook.get("command") == command for hook in hooks
        ):
            return True
    return False


def _with_format_flag(command: str, fmt: str) -> str:
    if fmt == "text":
        return command
    try:
        tokens = shlex.split(command)
    except ValueError:
        tokens = command.split()
    if any(token == "--format" or token.startswith("--format=") for token in tokens):
        return command
    return f"{command} --format {fmt}"


def _derive_check_command(command: str) -> str:
    if command.endswith("hook session-start"):
        return command.removesuffix("session-start") + "check"
    marker = " hook session-start "
    if marker in command:
        prefix = command.split(marker, 1)[0]
        return f"{prefix} hook check"
    return CHECK_COMMAND


def _entries(command: str, active: bool, *, harness: str = "claude") -> dict[str, str]:
    target = harness.lower()
    fmt = _HARNESS_FORMATS[target]
    start_cmd = _with_format_flag(command, fmt)
    entries = {"SessionStart": start_cmd}
    if active:
        check_cmd = _with_format_flag(_derive_check_command(command), fmt)
        active_event = {
            "claude": "UserPromptSubmit",
            "codex": "UserPromptSubmit",
            "gemini": "BeforeAgent",
            "antigravity": "PreInvocation",
        }[target]
        entries[active_event] = check_cmd
    return entries


def _hook_snippet(command: str, active: bool, *, harness: str = "claude") -> dict[str, Any]:
    target = harness.lower()
    entries = _entries(command, active, harness=target)
    if target == "antigravity":
        return {
            "cruxible": {
                event: [session_start_hook_entry(cmd, harness=target)]
                for event, cmd in entries.items()
            }
        }
    return {
        "hooks": {
            event: [
                session_start_hook_entry(
                    cmd,
                    harness=target,
                    name="cruxible-session-start" if event == "SessionStart" else "cruxible-check",
                )
            ]
            for event, cmd in entries.items()
        }
    }


def install_session_start_hook(
    settings_path: Path, command: str, *, active: bool = False, harness: str = "claude"
) -> bool:
    """Add the hook to ``settings_path`` (created when absent); False when already there.

    Every other setting and hook is kept. A file that is not a JSON object is
    refused, never overwritten.
    """

    target = harness.lower()
    settings: dict[str, Any] = {}
    if settings_path.exists():
        try:
            loaded = json.loads(settings_path.read_text(encoding="utf-8") or "{}")
        except json.JSONDecodeError as exc:
            raise click.ClickException(
                f"{settings_path} is not valid JSON ({exc}); fix it, or add the hook by hand "
                f"(cruxible hook install --harness {target} --print)"
            ) from exc
        if not isinstance(loaded, dict):
            raise click.ClickException(f"{settings_path} is not a JSON object")
        settings = loaded
    container_key = "cruxible" if target == "antigravity" else "hooks"
    hooks = settings.setdefault(container_key, {})
    if not isinstance(hooks, dict):
        raise click.ClickException(f"{settings_path}: {container_key} is not a JSON object")
    added = False
    flat = target == "antigravity"
    for event, cmd in _entries(command, active, harness=target).items():
        groups = hooks.setdefault(event, [])
        if not isinstance(groups, list):
            raise click.ClickException(f"{settings_path}: {container_key}.{event} is not a list")
        if not _has_command(groups, cmd, flat=flat):
            name = "cruxible-session-start" if event == "SessionStart" else "cruxible-check"
            groups.append(session_start_hook_entry(cmd, harness=target, name=name))
            added = True
    if not added:
        return False
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    staged = settings_path.with_name(f".{settings_path.name}.{os.getpid()}.tmp")
    staged.write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")
    staged.replace(settings_path)
    return True


@hook_group.command("install")
@click.option("--active", is_flag=True, help="Also check for events before each turn/prompt.")
@click.option(
    "--harness",
    type=click.Choice(HOOK_HARNESSES, case_sensitive=False),
    default="claude",
    show_default=True,
    help="Target coding-agent harness (claude, codex, gemini, antigravity).",
)
@click.option(
    "--settings",
    "settings_path",
    type=click.Path(path_type=Path, dir_okay=False),
    default=None,
    help="Settings file to edit (defaults to the harness's project hook config).",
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
    settings_path: Path | None,
    command: str,
    print_only: bool,
    output_json: bool,
    active: bool,
    harness: str,
) -> None:
    """Add Cruxible hooks to a coding-agent harness settings file.

    Idempotent: a file that already runs the command is left unchanged.
    """

    target = harness.lower()
    entries = _entries(command, active, harness=target)
    snippet = _hook_snippet(command, active, harness=target)
    if print_only:
        _emit_json(snippet)
        return
    path = settings_path or Path.cwd() / _HARNESS_SETTINGS[target]
    added = install_session_start_hook(path, command, active=active, harness=target)
    if output_json:
        _emit_json(
            {
                "harness": target,
                "settings": str(path),
                "command": entries["SessionStart"],
                "added": added,
            }
        )
        return
    events = list(entries)
    label = (
        f"{events[0]} and {events[1]} hooks"
        if len(events) == 2
        else f"{events[0]} hook {entries[events[0]]!r}"
    )
    click.echo(f"{'added' if added else 'unchanged'}: {label} in {path}")
    if target == "codex" and added:
        click.echo("Note: approve project hooks once via `/hooks` in Codex before they run.")


def _check_events(
    directory: Path | None,
    cursor_file: Path | None,
    publish: Callable[[Path, InstanceEventsResponseV1], None],
) -> None:
    from cruxible_client.authoring.env_file import apply_env_file
    from cruxible_client.errors import DataValidationError
    from cruxible_client.transport.http import CruxibleClient
    from cruxible_core.server.config import get_runtime_bearer_token

    apply_env_file(None)
    target = attention_target((directory or Path.cwd()).resolve())
    if target is None:
        return
    if cursor_file is None:
        key = hashlib.sha256(f"{target.instance_id}{target.workspace}".encode()).hexdigest()[:16]
        cursor_file = Path.home() / ".cruxible" / "hook-cursors" / f"{key}.json"
    with cursor_lock(cursor_file):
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
        if page.cursor != after or page.resync_required:
            publish(cursor_file, page)


@hook_group.command("check")
@click.option("--directory", type=click.Path(path_type=Path, file_okay=False))
@click.option("--cursor-file", type=click.Path(path_type=Path, dir_okay=False))
@click.option("--timeout", type=click.FloatRange(min=0.0), default=5.0, show_default=True)
@click.option(
    "--format",
    "output_format",
    type=click.Choice(HOOK_FORMATS, case_sensitive=False),
    default="text",
    show_default=True,
    help=(
        "Output envelope for the target harness "
        "(text, gemini, antigravity, cursor, copilot, cline)."
    ),
)
@click.option("--json", "output_json", is_flag=True)
@handle_errors
def hook_check(
    directory: Path | None,
    cursor_file: Path | None,
    timeout: float,
    output_format: str,
    output_json: bool,
) -> None:
    """Report new instance events since the previous check. The first check is silent."""
    fmt = output_format.lower()
    if output_json and fmt != "text":
        raise click.UsageError("--json and --format cannot be combined")

    def _emit_silent() -> None:
        if output_json:
            return
        silent = format_hook_output(None, output_format=fmt, event="check")
        if silent is not None:
            click.echo(silent)

    stdin_payload = _read_hook_stdin() if fmt != "text" else None
    if fmt == "antigravity":
        invocation = stdin_payload.get("invocationNum") if stdin_payload else None
        if isinstance(invocation, int) and not isinstance(invocation, bool) and invocation > 0:
            _emit_silent()
            return

    resolved_dir = directory or _cwd_from_stdin(stdin_payload)
    outcome: list[InstanceEventsResponseV1] = []
    deadline = time.monotonic() + timeout
    publishing = threading.Lock()

    def publish(path: Path, page: InstanceEventsResponseV1) -> None:
        # The directory lock is still held. A late read must never advance
        # the cursor past an unreported event.
        with publishing:
            if time.monotonic() < deadline:
                save_cursor(path, page.cursor)
                outcome.append(page)

    def work() -> None:
        try:
            _check_events(resolved_dir, cursor_file, publish)
        except Exception:
            return  # Never interrupt the host.

    try:
        thread = threading.Thread(target=work, daemon=True, name="cruxible-hook-check")
        thread.start()
        thread.join(timeout)
        # Finish any on-time publication already in progress before deciding
        # whether the hook is silent.
        with publishing:
            page = outcome[0] if outcome else None
        if page is None:
            _emit_silent()
            return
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
            _emit_silent()
            return
        if output_json:
            click.echo(page.model_dump_json())
            return
        rendered = format_hook_output(
            f"Cruxible ({page.instance_id}): {message}. Run `cruxible next`.",
            output_format=fmt,
            event="check",
        )
        if rendered is not None:
            click.echo(rendered)
    except Exception:
        _emit_silent()
        return
