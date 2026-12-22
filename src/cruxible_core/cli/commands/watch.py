"""Stream resumable instance notifications, optionally forwarding each to a command."""

from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path
from typing import get_args

import click

from cruxible_client.contracts.events import InstanceEventType, InstanceEventV1
from cruxible_client.errors import ServerUnreachableError
from cruxible_core.cli.commands._common import _get_client, _require_instance_id
from cruxible_core.cli.commands._event_cursor import cursor_lock, load_cursor, save_cursor
from cruxible_core.cli.main import handle_errors


def _deliver(event: InstanceEventV1, command: str | None, output_json: bool) -> None:
    if command is None:
        click.echo(event.model_dump_json() if output_json else event.summary)
        return
    env = {
        **os.environ,
        "CRUXIBLE_EVENT_TYPE": event.event_type,
        "CRUXIBLE_EVENT_CURSOR": event.cursor,
        "CRUXIBLE_EVENT_SEQ": str(event.seq),
        "CRUXIBLE_INSTANCE_ID": event.instance_id,
        "CRUXIBLE_PROPOSAL_ID": event.proposal_id or "",
        "CRUXIBLE_GENERATION_GIT_OID": event.generation_git_oid or "",
    }
    # Only the local command is shell syntax. Event content is always data.
    result = subprocess.run(
        command, shell=True, env=env, input=event.model_dump_json() + "\n", text=True, check=False
    )
    if result.returncode:
        click.echo(f"watch command exited with status {result.returncode}", err=True)


STREAM_READ_TIMEOUT_S = 45.0
MAX_RECONNECT_DELAY_S = 30.0


@click.command("watch")
@click.option("--on", "types", type=click.Choice(get_args(InstanceEventType)), multiple=True)
@click.option("--exec", "command", help="Run this shell command with event JSON on stdin.")
@click.option("--after", help="Resume after this cursor, overriding the cursor file.")
@click.option("--cursor-file", type=click.Path(path_type=Path, dir_okay=False))
@click.option("--once", is_flag=True, help="Stop after one matching event.")
@click.option("--json", "output_json", is_flag=True)
@click.option("--reconnect-delay", type=click.FloatRange(min=0.0), default=1.0, show_default=True)
@handle_errors
def watch(
    types: tuple[str, ...],
    command: str | None,
    after: str | None,
    cursor_file: Path | None,
    once: bool,
    output_json: bool,
    reconnect_delay: float,
) -> None:
    """Stream instance events from now or after a saved cursor."""
    instance_id = _require_instance_id()
    delay = reconnect_delay
    override = after is not None

    def advance(previous: str | None, new: str) -> str:
        nonlocal override
        if cursor_file is not None:
            # Never hold a directory lock over an SSE wait or a user's command.
            # Refuse a stale update instead of comparing opaque event cursors.
            with cursor_lock(cursor_file):
                if not override and load_cursor(cursor_file) not in (previous, new):
                    raise ValueError(
                        f"Another reader moved {cursor_file}. Restart watch with its own "
                        "--cursor-file."
                    )
                save_cursor(cursor_file, new)
                override = False
        return new

    try:
        cursor = after if after is not None else load_cursor(cursor_file)
        while True:
            received = False
            try:
                client = _get_client()
                if client is None:
                    raise click.UsageError("Choose a daemon with --server-url or --server-socket.")
                # Reconnect can race even the first event, so seed before opening SSE.
                if cursor is None:
                    cursor = advance(cursor, client.read_events(instance_id).cursor)
                for event in client.iter_events(
                    instance_id, after=cursor, types=types, timeout=STREAM_READ_TIMEOUT_S
                ):
                    received = True
                    delay = reconnect_delay
                    if isinstance(event, dict):
                        cursor = advance(cursor, event["cursor"])
                        click.echo("Events missed. Run `cruxible next` to refresh.", err=True)
                    else:
                        _deliver(event, command, output_json)
                        cursor = advance(cursor, event.cursor)
                    if once and not isinstance(event, dict):
                        return
            except ServerUnreachableError as exc:
                click.echo(f"{exc}. Reconnecting.", err=True)
            time.sleep(delay)
            if not received and reconnect_delay > 0:
                delay = min(max(delay * 2.0, reconnect_delay), MAX_RECONNECT_DELAY_S)
    except KeyboardInterrupt:
        return
    except (OSError, ValueError) as exc:
        raise click.ClickException(str(exc)) from exc
