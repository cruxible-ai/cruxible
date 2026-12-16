"""`cruxible source`: governed source registry (workspace, remote, snapshot) and `files.yaml` view.

Zero-overlap split with `cruxible files`:
- `cruxible source` owns the governed `SourceRegistration` ledger registry
  (`ingest`, `add`, `remove`, `list`, `show`) and optional `.cruxible/files.yaml`
  declarative view (`export`, `plan`, `apply`).
- `cruxible files` compiles local checkout files into governed Documents
  (`compile`, `check`, `propose`).
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Literal, cast

import click

from cruxible_core.cli.commands._common import (
    _emit_json,
    json_option,
)
from cruxible_core.cli.commands.read_commands import (
    _emit_git_workspace_note,
    _local_workspace_root,
    _server_call,
)
from cruxible_core.cli.main import handle_errors

if TYPE_CHECKING:
    from cruxible_client.authoring.source_file import (
        SourceApplyResult,
        SourceBatchMutationResult,
        SourceMutationResult,
    )
    from cruxible_client.contracts.sources import SourceClass, SourceListResponse


def _workspace_dir(
    repository_root: str | None, *, command_name: str, required: bool = False
) -> Path:
    if repository_root is not None:
        return Path(repository_root).expanduser().resolve()
    resolution = _local_workspace_root(required=command_name if required else None)
    _emit_git_workspace_note(resolution)
    if resolution.workspace_root is not None:
        return Path(resolution.workspace_root)
    return Path.cwd().resolve()


def _finish_mutation(
    result: SourceMutationResult | SourceBatchMutationResult, *, output_json: bool
) -> None:
    if output_json:
        _emit_json(result.model_dump(mode="json"))
    else:
        click.echo(str(result))
    if result.status == "refused":
        raise SystemExit(1)


def _finish_apply(result: SourceApplyResult, *, output_json: bool) -> None:
    if output_json:
        _emit_json(result.model_dump(mode="json"))
    else:
        click.echo(str(result))
    if result.status == "refused":
        raise SystemExit(1)


class _AliasedSourceGroup(click.Group):
    """Click group for ``cruxible source`` with ``register`` aliased to ``add``."""

    _ALIASES: Mapping[str, str] = {"register": "add"}

    def resolve_command(
        self, ctx: click.Context, args: list[str]
    ) -> tuple[str | None, click.Command | None, list[str]]:
        if args and args[0] in self._ALIASES:
            target = self._ALIASES[args[0]]
            cmd = self.get_command(ctx, target)
            if cmd is not None:
                return target, cmd, args[1:]
        return super().resolve_command(ctx, args)


@click.group("source", cls=_AliasedSourceGroup)
def source_group() -> None:
    """Governed source registry (workspace, remote, snapshot) and .cruxible/files.yaml view.

    `ingest` uploads any local/external file to CAS as a governed snapshot; `add`
    (alias: `register`) registers a workspace or remote source; `remove` retires one;
    `list` and `show` read the registry; `export`, `plan`, and `apply` manage
    `.cruxible/files.yaml` as an optional declarative view (and import legacy
    `.cruxible/files.yaml` catalogs in one command).
    """


@source_group.command("ingest")
@click.argument("path", type=click.Path(dir_okay=False))
@click.option(
    "--id",
    "source_id",
    default=None,
    help="Explicit source_id for an updatable named snapshot slot (default: snap-<stem>-<12hex>).",
)
@click.option(
    "--label",
    default=None,
    help="Human label on the snapshot (default: filename only, never host directory paths).",
)
@click.option("--media-type", default=None, help="MIME media type (default: inferred from suffix).")
@click.option(
    "--replace",
    is_flag=True,
    help="Update an existing named snapshot slot in place (triggers incremental drift check).",
)
@click.option("--because", default=None, help="Why this snapshot is being ingested.")
@click.option("--dry-run", is_flag=True, help="Preflight without writing to the ledger.")
@click.option("--no-accept", is_flag=True, help="Keep the proposal instead of landing it.")
@json_option
@handle_errors
def source_ingest(
    path: str,
    source_id: str | None,
    label: str | None,
    media_type: str | None,
    replace: bool,
    because: str | None,
    dry_run: bool,
    no_accept: bool,
    output_json: bool,
) -> None:
    """Upload PATH (UTF-8 or binary, up to 16 MiB) to CAS as a governed snapshot Source."""

    from cruxible_client.authoring.source_file import source_ingest_for

    result = _server_call(
        lambda client, instance_id: source_ingest_for(
            client,
            instance_id,
            file_path=Path(path),
            source_id=source_id,
            label=label,
            media_type=media_type,
            replace=replace,
            because=because,
            dry_run=dry_run,
            accept="never" if no_accept else "if_allowed",
            surface="cli",
        ),
        command_name="cruxible source ingest",
    )
    _finish_mutation(result, output_json=output_json)


@source_group.command("add")
@click.argument("args", nargs=-1, required=False, metavar="PATH [PATH ...] | [ID] PATH | ID")
@click.option(
    "--id",
    "source_id",
    default=None,
    help="Explicit source_id for a single workspace or remote source.",
)
@click.option(
    "--root",
    "source_root",
    default="default",
    show_default=True,
    help=(
        "Logical workspace root name (e.g. 'default' or a named alias in "
        ".cruxible/files.local.yaml)."
    ),
)
@click.option("--uri", default=None, help="Remote source URI (with --provider).")
@click.option("--provider", default=None, help="Remote source provider name (with --uri).")
@click.option("--media-type", default=None, help="Optional MIME media type.")
@click.option(
    "--document-id",
    default=None,
    help="Optional governed Document ID linked to a single workspace source.",
)
@click.option("--replace", is_flag=True, help="Update an existing source of the same class.")
@click.option("--because", default=None, help="Why this source is being registered.")
@click.option(
    "--workspace-root",
    default=None,
    type=click.Path(file_okay=False),
    help="Local workspace root used to normalize repo-relative paths (default: this workspace).",
)
@click.option("--dry-run", is_flag=True, help="Preflight without writing to the ledger.")
@click.option("--no-accept", is_flag=True, help="Keep the proposal instead of landing it.")
@json_option
@handle_errors
def source_add(
    args: tuple[str, ...],
    source_id: str | None,
    source_root: str,
    uri: str | None,
    provider: str | None,
    media_type: str | None,
    document_id: str | None,
    replace: bool,
    because: str | None,
    workspace_root: str | None,
    dry_run: bool,
    no_accept: bool,
    output_json: bool,
) -> None:
    """Register one or more governed workspace Sources, or one remote Source, in the ledger.

    Alias: `cruxible source register`.

    Workspace (single): `cruxible source add [--id ID] PATH [--root NAME] [--document-id ID]`
    Workspace (batch):  `cruxible source add PATH PATH [PATH ...] [--root NAME]`
    Remote:             `cruxible source add [--id] ID --uri URL --provider PROVIDER`
    """

    is_remote = uri is not None or provider is not None
    if is_remote:
        if source_id is not None:
            if args:
                raise click.UsageError(
                    "Remote sources take either --id ID or positional ID, not both"
                )
            chosen_id: str | None = source_id
        else:
            if len(args) != 1:
                raise click.UsageError("Remote sources take exactly one ID (positional or --id)")
            chosen_id = args[0]
        file_path: str | None = None
        batch_paths: tuple[str, ...] | None = None
    else:
        if not args:
            raise click.UsageError("Workspace sources require at least one PATH")
        if source_id is not None:
            if len(args) != 1:
                raise click.UsageError(
                    "--id applies to a single PATH; omit --id to register multiple paths"
                )
            chosen_id = source_id
            file_path = args[0]
            batch_paths = None
        elif len(args) == 1:
            chosen_id = None
            file_path = args[0]
            batch_paths = None
        else:
            if document_id is not None:
                raise click.UsageError(
                    "--document-id is only supported when registering a single source path "
                    "(pass --id ID PATH to set an explicit source_id)"
                )
            chosen_id = None
            file_path = None
            batch_paths = args

    ws = _workspace_dir(
        workspace_root,
        command_name="cruxible source add",
        required=not is_remote,
    )
    from cruxible_client.authoring.source_file import (
        source_add_for,
        source_add_many_for,
    )

    if batch_paths is not None:
        batch_result = _server_call(
            lambda client, instance_id: source_add_many_for(
                client,
                instance_id,
                workspace=ws,
                file_paths=batch_paths,
                root=source_root,
                media_type=media_type,
                document_id=document_id,
                replace=replace,
                because=because,
                dry_run=dry_run,
                accept="never" if no_accept else "if_allowed",
                surface="cli",
            ),
            command_name="cruxible source add",
        )
        _finish_mutation(batch_result, output_json=output_json)
        return

    result = _server_call(
        lambda client, instance_id: source_add_for(
            client,
            instance_id,
            workspace=ws,
            source_id=chosen_id,
            file_path=file_path,
            root=source_root,
            uri=uri,
            provider=provider,
            media_type=media_type,
            document_id=document_id,
            replace=replace,
            because=because,
            dry_run=dry_run,
            accept="never" if no_accept else "if_allowed",
            surface="cli",
        ),
        command_name="cruxible source add",
    )
    _finish_mutation(result, output_json=output_json)


@source_group.command("remove")
@click.argument("source_id")
@click.option("--because", default=None, help="Why this source is being retired.")
@click.option("--dry-run", is_flag=True, help="Preflight without writing to the ledger.")
@click.option("--no-accept", is_flag=True, help="Keep the proposal instead of landing it.")
@json_option
@handle_errors
def source_remove(
    source_id: str,
    because: str | None,
    dry_run: bool,
    no_accept: bool,
    output_json: bool,
) -> None:
    """Retire SOURCE_ID from the governed source registry."""

    from cruxible_client.authoring.source_file import source_remove_for

    result = _server_call(
        lambda client, instance_id: source_remove_for(
            client,
            instance_id,
            source_id=source_id,
            because=because,
            dry_run=dry_run,
            accept="never" if no_accept else "if_allowed",
            surface="cli",
        ),
        command_name="cruxible source remove",
    )
    _finish_mutation(result, output_json=output_json)


@source_group.command("list")
@click.option(
    "--class",
    "source_class",
    type=click.Choice(["workspace", "remote", "snapshot"]),
    default=None,
    help="Filter by source class.",
)
@click.option(
    "--root",
    "source_root",
    default=None,
    help="Filter workspace sources by logical root name.",
)
@click.option(
    "--path",
    "source_path_filter",
    default=None,
    help="Filter workspace sources by normalized repo-relative POSIX path.",
)
@click.option("--include-retired", is_flag=True, help="Include retired sources.")
@click.option("--limit", default=200, show_default=True, type=int, help="Maximum rows per page.")
@click.option("--cursor", default=None, help="Keyset pagination cursor from a previous page.")
@click.option("--at", "at_oid", default=None, help="Read at an explicit accepted Git OID.")
@json_option
@handle_errors
def source_list(
    source_class: str | None,
    source_root: str | None,
    source_path_filter: str | None,
    include_retired: bool,
    limit: int,
    cursor: str | None,
    at_oid: str | None,
    output_json: bool,
) -> None:
    """List governed SourceRegistrations from accepted state."""

    from cruxible_client.contracts.sources import (
        RemoteSourceSpec,
        SnapshotSourceSpec,
        WorkspaceSourceSpec,
    )

    response = cast(
        "SourceListResponse",
        _server_call(
            lambda client, instance_id: client.list_sources(
                instance_id,
                source_class=cast("SourceClass | None", source_class),
                include_retired=include_retired,
                root=source_root,
                path=source_path_filter,
                after=cursor,
                limit=limit,
                at=at_oid,
            ),
            command_name="cruxible source list",
        ),
    )
    if output_json:
        _emit_json(response.model_dump(mode="json"))
        return
    if not response.items:
        click.echo("No governed sources registered.")
        return
    for item in response.items:
        reg = item.source
        spec = reg.spec
        if isinstance(spec, WorkspaceSourceSpec):
            loc = f"{spec.root}:{spec.path}"
        elif isinstance(spec, RemoteSourceSpec):
            loc = f"{spec.provider} {spec.uri}"
        else:
            assert isinstance(spec, SnapshotSourceSpec)
            loc = f"{spec.label} ({spec.byte_length} bytes, {spec.body_digest[:19]}...)"
        state = f" [{reg.lifecycle.state}]" if reg.lifecycle.state != "live" else ""
        click.echo(f"{reg.source_id}\t{reg.source_class}\t{reg.observation}\t{loc}{state}")
    if response.next_cursor is not None:
        click.echo(f"next_cursor: {response.next_cursor}")


@source_group.command("show")
@click.argument("source_id")
@click.option(
    "--detail",
    type=click.Choice(["summary", "history", "proof"]),
    default="summary",
    show_default=True,
    help="Level of detail to display.",
)
@click.option("--at", "at_oid", default=None, help="Read at an explicit accepted Git OID.")
@json_option
@handle_errors
def source_show(source_id: str, detail: str, at_oid: str | None, output_json: bool) -> None:
    """Show one governed SourceRegistration (`Source:<source_id>`)."""

    from cruxible_client.contracts.get_reads import GetRequest, GetSourceCard

    ref = source_id if source_id.startswith("Source:") else f"Source:{source_id}"
    request = GetRequest(
        ref=ref,
        detail=cast(Literal["summary", "history", "proof"], detail),
        at=at_oid,
        surface="cli",
    )
    result = _server_call(
        lambda client, instance_id: client.get(instance_id, request=request),
        command_name="cruxible source show",
    )
    if output_json:
        _emit_json(result.model_dump(mode="json"))
        return
    card = result.card
    if isinstance(card, GetSourceCard):
        click.echo(f"{card.source} ({card.source_class}, {card.observation}, {card.lifecycle})")
        if card.root is not None and card.path is not None:
            click.echo(f"  workspace: {card.root}:{card.path}")
        if card.uri is not None and card.provider is not None:
            click.echo(f"  remote: {card.provider} {card.uri}")
        if card.body_digest is not None:
            click.echo(f"  snapshot: {card.label} ({card.byte_length} bytes, {card.body_digest})")
        if card.media_type is not None:
            click.echo(f"  media_type: {card.media_type}")
        if card.document_id is not None:
            click.echo(f"  document_id: {card.document_id}")
        if card.artifact_digest is not None:
            click.echo(f"  digest: {card.artifact_digest}")
    else:
        _emit_json(result.model_dump(mode="json"))


@source_group.command("export")
@click.argument("file", required=False, type=click.Path(dir_okay=False))
@click.option(
    "--file",
    "file_path",
    default=None,
    type=click.Path(dir_okay=False),
    help="Target YAML path (default: .cruxible/files.yaml).",
)
@click.option(
    "--force",
    is_flag=True,
    help="Overwrite an existing file holding unapplied or legacy entries.",
)
@click.option(
    "--workspace-root",
    default=None,
    type=click.Path(file_okay=False),
    help="Workspace root (default: this workspace).",
)
@json_option
@handle_errors
def source_export(
    file: str | None,
    file_path: str | None,
    force: bool,
    workspace_root: str | None,
    output_json: bool,
) -> None:
    """Export governed SourceRegistrations to .cruxible/files.yaml."""

    from cruxible_client.authoring.source_file import source_export_for

    chosen = file_path if file_path is not None else file
    ws = _workspace_dir(workspace_root, command_name="cruxible source export", required=False)
    result = _server_call(
        lambda client, instance_id: source_export_for(
            client,
            instance_id,
            workspace=ws,
            path=None if chosen is None else Path(chosen),
            force=force,
        ),
        command_name="cruxible source export",
    )
    if output_json:
        _emit_json(result.model_dump(mode="json"))
        return
    click.echo(str(result))


@source_group.command("plan")
@click.argument("file", required=False, type=click.Path(dir_okay=False))
@click.option(
    "--workspace-root",
    default=None,
    type=click.Path(file_okay=False),
    help="Workspace root (default: this workspace).",
)
@json_option
@handle_errors
def source_plan(
    file: str | None,
    workspace_root: str | None,
    output_json: bool,
) -> None:
    """Show what applying .cruxible/files.yaml (or FILE) would add, replace, or retire."""

    from cruxible_client.authoring.source_file import source_plan_for

    ws = _workspace_dir(workspace_root, command_name="cruxible source plan", required=False)
    plan = _server_call(
        lambda client, instance_id: source_plan_for(
            client,
            instance_id,
            workspace=ws,
            path=None if file is None else Path(file),
        ),
        command_name="cruxible source plan",
    )
    if output_json:
        _emit_json(plan.model_dump(mode="json"))
        return
    click.echo(str(plan))


@source_group.command("apply")
@click.argument("file", required=False, type=click.Path(dir_okay=False))
@click.option("--because", default=None, help="Why the source registry is changing.")
@click.option("--dry-run", is_flag=True, help="Preflight without writing to the ledger.")
@click.option("--no-accept", is_flag=True, help="Keep the proposal instead of landing it.")
@click.option(
    "--workspace-root",
    default=None,
    type=click.Path(file_okay=False),
    help="Workspace root (default: this workspace).",
)
@json_option
@handle_errors
def source_apply(
    file: str | None,
    because: str | None,
    dry_run: bool,
    no_accept: bool,
    workspace_root: str | None,
    output_json: bool,
) -> None:
    """Apply .cruxible/files.yaml (or legacy catalog FILE) changes as one governed change set."""

    from cruxible_client.authoring.source_file import source_apply_for

    ws = _workspace_dir(workspace_root, command_name="cruxible source apply", required=False)
    result = _server_call(
        lambda client, instance_id: source_apply_for(
            client,
            instance_id,
            workspace=ws,
            path=None if file is None else Path(file),
            because=because,
            dry_run=dry_run,
            accept="never" if no_accept else "if_allowed",
            surface="cli",
        ),
        command_name="cruxible source apply",
    )
    _finish_apply(result, output_json=output_json)


@source_group.command("landings")
@click.argument("source_id")
@click.option(
    "--limit",
    default=50,
    show_default=True,
    type=click.IntRange(1, 500),
    help="Maximum capture landing events per page.",
)
@click.option("--cursor", default=None, help="Continuation cursor from a previous page.")
@json_option
@handle_errors
def source_landings(
    source_id: str,
    limit: int,
    cursor: str | None,
    output_json: bool,
) -> None:
    """List chronological Capture landing history for one governed SOURCE_ID (newest first)."""

    result = _server_call(
        lambda client, instance_id: client.source_capture_landings(
            instance_id,
            source_id,
            limit=limit,
            cursor=cursor,
        ),
        command_name="cruxible source landings",
    )
    if output_json:
        _emit_json(result.model_dump(mode="json"))
        return
    if not result.landings:
        click.echo(f"No capture landings recorded for source {result.source_id}.")
        return
    click.echo(f"Source: {result.source_id} ({len(result.landings)} landing(s))")
    for row in result.landings:
        landed_at = row.landed_at.isoformat().replace("+00:00", "Z")
        ref_part = row.ref or "unavailable"
        extra_parts: list[str] = []
        if row.size is not None:
            extra_parts.append(f"{row.size} bytes")
        if row.status is not None:
            extra_parts.append(row.status)
        if row.line is not None:
            extra_parts.append(f"line={row.line}")
        extra = f"  ({' '.join(extra_parts)})" if extra_parts else ""
        click.echo(f"  {landed_at}  record={row.record_id}  {ref_part}  run={row.run}{extra}")
    if result.next_cursor is not None:
        click.echo(f"Next: --cursor {result.next_cursor}")


__all__ = [
    "source_add",
    "source_apply",
    "source_export",
    "source_group",
    "source_ingest",
    "source_landings",
    "source_list",
    "source_plan",
    "source_remove",
    "source_show",
]
