"""Thin read CLI commands (orient, query, sql, get, next, since, backlinks).

Kept separate from ``playbill.py`` so common read invocations avoid loading
authoring, signing, block-detach, kit, and procedure command modules.
"""

from __future__ import annotations

import json
import math
import os
import shlex
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, TypeVar, cast, get_args

import click

from cruxible_client import contracts
from cruxible_client.contracts._read_limits import (
    ORIENT_DEFAULT_LIMIT,
    ORIENT_MAX_LIMIT,
    QUERY_ANSWER_MAX_RESULTS,
    QUERY_DEFAULT_LIMIT,
    QUERY_MAX_LIMIT,
    WHERE_SYNTAX,
    OrientSection,
)
from cruxible_core.cli.commands._common import (
    _dispatch_cli,
    _emit_json,
    _emit_json_refusal,
    _emit_json_refusal_error,
    _require_instance_id,
    _root_ctx_obj,
    brief_option,
    json_option,
)
from cruxible_core.cli.handles import (
    echo_human,
    full_ids_option,
    full_ids_requested,
    handles_shown,
    short_handles,
)
from cruxible_core.cli.inspect_export import inline_option
from cruxible_core.cli.main import handle_errors
from cruxible_core.cli.payloads import PayloadFile
from cruxible_core.cli.payloads import model_field_errors as _model_field_errors
from cruxible_core.cli.payloads import read_mapping as _read_mapping
from cruxible_core.cli.payloads import read_model as _read_model
from cruxible_core.cli.payloads import read_payload_text as _read_payload_text

if TYPE_CHECKING:
    from pydantic import ValidationError

    from cruxible_client import CruxibleClient
    from cruxible_client.authoring.workspace import (
        observe_next_workspace as observe_next_workspace,
    )
    from cruxible_client.authoring.workspace import (
        observe_next_workspace_with_coverage as observe_next_workspace_with_coverage,
    )
    from cruxible_client.contracts.workspace_root import WorkspaceRootSource

ResultT = TypeVar("ResultT")


def _observe_next_workspace_fn() -> Callable[..., Any]:
    cached = globals().get("observe_next_workspace")
    if cached is not None:
        return cast("Callable[..., Any]", cached)
    from cruxible_client.authoring.workspace import observe_next_workspace as fn

    globals()["observe_next_workspace"] = fn
    return fn


def _observe_next_workspace_with_coverage_fn() -> Callable[..., Any]:
    cached = globals().get("observe_next_workspace_with_coverage")
    if cached is not None:
        return cast("Callable[..., Any]", cached)
    from cruxible_client.authoring.workspace import (
        observe_next_workspace_with_coverage as fn,
    )

    globals()["observe_next_workspace_with_coverage"] = fn
    return fn


def _render_orient_fn() -> Callable[[Mapping[str, Any]], str]:
    cached = globals().get("_render_orient")
    if cached is not None:
        return cast("Callable[[Mapping[str, Any]], str]", cached)
    from cruxible_client.contracts.text_display import render_orient as fn

    globals()["_render_orient"] = fn
    return fn


def __getattr__(name: str) -> Any:
    if name == "observe_next_workspace":
        return _observe_next_workspace_fn()
    if name == "observe_next_workspace_with_coverage":
        return _observe_next_workspace_with_coverage_fn()
    if name == "_render_orient":
        return _render_orient_fn()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _parse_expiring_duration(
    _context: click.Context,
    _parameter: click.Parameter,
    value: str,
) -> int:
    from cruxible_client.contracts.temporal import parse_iso_duration_microseconds

    try:
        return parse_iso_duration_microseconds(value)
    except ValueError as exc:
        raise click.BadParameter(str(exc)) from exc


def _dispatch_server_call(
    operation: Callable[[CruxibleClient, str], ResultT],
    *,
    command_name: str,
) -> ResultT:
    instance_id = _require_instance_id()
    result = _dispatch_cli(
        lambda client: operation(client, instance_id),
        lambda: None,
        allow_local=False,
        command_name=command_name,
    )
    return cast(ResultT, result)


def _server_call(
    operation: Callable[[CruxibleClient, str], ResultT],
    *,
    command_name: str,
) -> ResultT:
    playbill_mod = sys.modules.get("cruxible_core.cli.commands.playbill")
    if playbill_mod is not None:
        override = getattr(playbill_mod, "_server_call", None)
        if (
            override is not None
            and override is not _dispatch_server_call
            and override is not _server_call
        ):
            return cast(ResultT, override(operation, command_name=command_name))
    return _dispatch_server_call(operation, command_name=command_name)


def _read_since_access_profile(path: str) -> dict[str, Any]:
    """Read a CoverageAccessProfile file for since, filling model defaults.

    A file that is not a valid profile surfaces the same typed since refusal
    the daemon would give, before any request is built.
    """
    from pydantic import ValidationError

    from cruxible_client.contracts.errors import SinceRequestInvalid
    from cruxible_client.contracts.next_reads import CoverageAccessProfile

    payload = _read_mapping(path)
    try:
        return CoverageAccessProfile.model_validate(payload).model_dump(mode="json")
    except ValidationError as exc:
        raise SinceRequestInvalid.from_validation_errors(
            [
                {**err, "loc": ("access_profile", *err.get("loc", ()))}
                for err in exc.errors(include_url=False)
            ]
        ) from exc


@dataclass(frozen=True)
class _GitWorkspaceEnvironmentNote:
    """Advisory that ambient Git repository selection lost to the process CWD."""

    code: Literal["inherited_git_workspace_ignored"]
    cwd_workspace_root: Path
    inherited_workspace_root: Path


@dataclass(frozen=True)
class _LocalWorkspaceResult:
    """The workspace root this command runs in, and any ignored ambient-repository advisory.

    ``git_root`` is the Git worktree the start directory lies in, whether or not
    the workspace root is that worktree (a TCP daemon cannot attach one).
    """

    workspace_root: Path | None
    note: _GitWorkspaceEnvironmentNote | None
    source: WorkspaceRootSource | None = None
    git_root: Path | None = None


def _inherited_git_workspace_root() -> Path | None:
    """Resolve only the advisory root selected by ambient Git variables."""

    try:
        completed = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            check=False,
            capture_output=True,
            cwd=Path.cwd(),
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if completed.returncode != 0:
        return None
    try:
        return Path(completed.stdout.strip()).resolve(strict=True)
    except (OSError, RuntimeError):
        return None


def _workspace_discovery_off() -> bool:
    if _root_ctx_obj().get("no_workspace"):
        return True
    return os.environ.get("CRUXIBLE_NO_WORKSPACE", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _local_workspace_root(
    *,
    fallback_to_start: bool = True,
    required: str | None = None,
    custody: bool = False,
) -> _LocalWorkspaceResult:
    """Resolve this command's workspace root from the CWD (`cruxible_core.workspace_root`).

    The nearest ancestor holding ``.cruxible/``, else the enclosing Git worktree,
    else (with ``fallback_to_start``) the CWD itself. An inherited repository
    selector (``GIT_DIR``) never chooses it. A root that is no workspace (home, a
    filesystem root, the state root) is None, or with ``required`` (the command
    name) a refusal naming why; so is any root while workspace discovery is off,
    except for ``custody``: keys stay out of a workspace whether or not this
    command uses it.
    """

    if _workspace_discovery_off() and not custody:
        if required is not None:
            raise click.UsageError(
                f"{required} needs a workspace folder, but workspace discovery is off "
                "(--no-workspace or CRUXIBLE_NO_WORKSPACE)"
            )
        return _LocalWorkspaceResult(workspace_root=None, note=None)
    from cruxible_client.contracts.workspace_layout import WorkspaceDirectoryConflict
    from cruxible_client.contracts.workspace_root import (
        WorkspaceBoundaryRefused,
        WorkspaceRoot,
        containing_git_workspace_root,
        refuse_unusable_root,
        resolve_workspace_root,
    )

    named = os.environ.get("CRUXIBLE_WORKSPACE")
    try:
        start = Path(named).expanduser() if named else Path.cwd()
    except OSError as exc:
        if required is not None:
            raise click.UsageError(f"{required} needs a workspace folder: {exc}") from exc
        return _LocalWorkspaceResult(workspace_root=None, note=None)
    git_root = containing_git_workspace_root(start)
    try:
        # CRUXIBLE_WORKSPACE names the root itself: trusted whoever owns it.
        found = resolve_workspace_root(
            start,
            fallback_to_start=fallback_to_start or bool(named),
            trust=start if named else None,
        )
        if named and found is not None and found.root != start.resolve():
            found = WorkspaceRoot(refuse_unusable_root(start.resolve()), "directory")
    except OSError as exc:
        if required is not None:
            raise click.UsageError(f"{required} needs a workspace folder: {exc}") from exc
        return _LocalWorkspaceResult(workspace_root=None, note=None, git_root=git_root)
    except WorkspaceBoundaryRefused as exc:
        if required is not None or not custody:
            raise click.UsageError(str(exc)) from exc
        # Keys stay out of the untrusted workspace too.
        return _LocalWorkspaceResult(
            workspace_root=Path(exc.workspace), note=None, git_root=git_root
        )
    except WorkspaceDirectoryConflict as exc:
        if required is not None:
            raise click.UsageError(f"{required} needs a workspace folder: {exc}") from exc
        return _LocalWorkspaceResult(workspace_root=None, note=None, git_root=git_root)
    if found is None:
        return _LocalWorkspaceResult(workspace_root=None, note=None, git_root=git_root)
    repository_selectors = ("GIT_DIR", "GIT_WORK_TREE")
    note = None
    if found.source == "git" and any(name in os.environ for name in repository_selectors):
        inherited_root = _inherited_git_workspace_root()
        if inherited_root is not None and inherited_root != found.root:
            note = _GitWorkspaceEnvironmentNote(
                code="inherited_git_workspace_ignored",
                cwd_workspace_root=found.root,
                inherited_workspace_root=inherited_root,
            )
    return _LocalWorkspaceResult(
        workspace_root=found.root, note=note, source=found.source, git_root=git_root
    )


def _emit_git_workspace_note(resolution: _LocalWorkspaceResult) -> None:
    _root_ctx_obj()["git_workspace_note"] = (
        None
        if resolution.note is None
        else contracts.GitWorkspaceNote(
            code=resolution.note.code,
            cwd_workspace_root=str(resolution.note.cwd_workspace_root),
            inherited_workspace_root=str(resolution.note.inherited_workspace_root),
        )
    )
    if resolution.note is None:
        return
    note = resolution.note
    click.echo(
        f"Note [{note.code}]: CWD worktree {str(note.cwd_workspace_root)!r} takes "
        f"precedence over inherited Git worktree {str(note.inherited_workspace_root)!r}.",
        err=True,
    )


def _display_file_paths_for_ids(
    workspace: Path | None,
    source_ids: Sequence[str],
    *,
    client: Any = None,
    instance_id: str | None = None,
    at: Any = None,
) -> Mapping[str, str]:
    """Map only the ``source_ids`` present on one read page to workspace display paths."""

    from cruxible_client.authoring.selectors import catalog_file_paths
    from cruxible_client.authoring.source_file import resolve_workspace_sources_for_ids

    if not source_ids:
        return {}
    if workspace is None:
        try:
            workspace = _local_workspace_root(fallback_to_start=False).workspace_root
        except click.UsageError:
            return {}
    if workspace is None:
        return {}
    resolved = resolve_workspace_sources_for_ids(
        workspace, source_ids, client=client, instance_id=instance_id, at=at
    )
    if resolved:
        paths = {sid: shown for sid, (shown, _local) in resolved.items()}
        for sid, shown in catalog_file_paths(workspace).items():
            if sid in source_ids:
                paths.setdefault(sid, shown)
        return paths
    legacy = catalog_file_paths(workspace)
    return {sid: legacy[sid] for sid in source_ids if sid in legacy}


def _display_file_paths(
    workspace: Path | None = None,
    *,
    client: Any = None,
    instance_id: str | None = None,
) -> Mapping[str, str]:
    """Registered workspace source IDs to local display paths, read once for one command's text.

    Text names a cited file by its path; JSON keeps the stored name. ``workspace``
    is the command's own ``--workspace-root``; without one, the workspace around
    the CWD. No workspace or registered sources maps nothing, and text shows names.
    """

    from cruxible_client.authoring.selectors import catalog_file_paths
    from cruxible_client.authoring.source_file import resolve_workspace_sources

    if workspace is None:
        try:
            workspace = _local_workspace_root(fallback_to_start=False).workspace_root
        except click.UsageError:
            return {}
    if workspace is None:
        return {}
    resolved = resolve_workspace_sources(workspace, client=client, instance_id=instance_id)
    if resolved:
        paths = {sid: shown for sid, (shown, _local) in resolved.items()}
        for sid, shown in catalog_file_paths(workspace).items():
            paths.setdefault(sid, shown)
        return paths
    return catalog_file_paths(workspace)


def _page_bounds(max_rows: int, max_bytes: int) -> list[str]:
    """The page bounds a continuation repeats: a cursor continues the page it was cut from."""

    return ["--max-rows", str(max_rows), "--max-bytes", str(max_bytes)]


def _profile_flag(access_profile_path: str | None) -> list[str]:
    """The access profile a continuation repeats (the cursor binds it), when named by path."""

    if access_profile_path is None or access_profile_path == "-":
        return []
    return ["--access-profile", shlex.quote(access_profile_path)]


def _cursor_page_line(command: list[str], cursor: Mapping[str, Any]) -> str:
    """The next page as one command: the cursor travels on stdin, so no file is needed."""

    from cruxible_client.contracts.primitives import canonical_json

    return " ".join(
        ["cruxible", *command, "--cursor", "-", "<<<", shlex.quote(canonical_json(cursor))]
    )


# -- get ----------------------------------------------------------------------


@click.command("get")
@click.argument("ref")
@click.option(
    "--detail",
    type=click.Choice(
        [
            "summary",
            "evidence",
            "why",
            "history",
            "incoming",
            "dependents",
            "pairs",
            "runs",
            "backlinks",
            "notes",
            "proof",
            "proof-full",
            "proof_full",
            "full",
            "body",
        ]
    ),
    default="summary",
    show_default=True,
    help=(
        "How deep to read the one thing REF names. On a Claim, proof is its verdict and "
        "cited Captures; proof-full (aliases: proof_full, full) is the whole envelope and facts."
    ),
)
@click.option(
    "--range",
    "byte_range",
    default=None,
    help="Document body bytes start:end (with --detail body).",
)
@click.option(
    "--at",
    "at_oid",
    default=None,
    help=(
        "Accepted git oid, a unique 12+ hex prefix, or a generation number (all digits, "
        "11 or fewer, is always a generation); default head."
    ),
)
@click.option("--evaluation-time", default=None, help="Explicit ISO-8601 evaluation time.")
@click.option(
    "--limit",
    type=int,
    default=None,
    help="Rows per --detail history, incoming, pairs, runs, backlinks or notes page (default 20).",
)
@click.option(
    "--cursor",
    default=None,
    help="Continue --detail history, incoming, pairs, runs or backlinks from its next_cursor.",
)
@click.option(
    "--field",
    "field_name",
    default=None,
    help="With --detail history on a Subject: only this field's events.",
)
@click.option(
    "--output",
    "output_path",
    type=click.Path(dir_okay=False),
    default=None,
    help="With --detail body: write the body's exact bytes to this new file (read in ranges).",
)
@click.option(
    "--raw",
    "output_raw",
    is_flag=True,
    default=False,
    help=(
        "Print un-truncated raw value text without card formatting or escaping "
        "(for a Claim, kind/id#field slot, Document body, or Subject fields)."
    ),
)
@click.option(
    "--inline",
    "output_inline",
    is_flag=True,
    default=False,
    help="Print full output inline instead of exporting heavy payloads to .cruxible/inspect/.",
)
@full_ids_option
@json_option
@handle_errors
def get_by_ref(
    ref: str,
    detail: str,
    byte_range: str | None,
    at_oid: str | None,
    evaluation_time: str | None,
    limit: int | None,
    cursor: str | None,
    field_name: str | None,
    output_path: str | None,
    output_raw: bool,
    output_inline: bool,
    output_json: bool,
) -> None:
    """Read one governed thing by reference, values first.

    REF is any reference form: CLM-... (or a unique prefix), kind/id[#field], a predicate,
    ClaimType:/Document:/Procedure:/query:/CaptureContract:<name>, Provider:NAME
    or Provider:NAME/BUILD, Contract:/Capability:<name>[@N], an artifact
    path, a proposal id or prefix, or an operational reference: Line:<name> (or
    the Line identity digest next names), CAP-<12+ hex> or Capture:<digest>,
    ResolutionContract:<name>, Mandate:<name>, or a note's NOTE-<32 hex>.
    """

    from pydantic import ValidationError

    from cruxible_client.contracts.get_request import ByteRange, GetRequest

    if output_raw:
        if output_json:
            raise click.UsageError("pass --raw or --json, not both")
        if output_path is not None:
            raise click.UsageError("pass --raw or --output, not both")
        if detail not in {"summary", "evidence", "body"}:
            raise click.UsageError(
                "--raw applies to summary, evidence, or body reads "
                "(omit --detail or pass --detail evidence/body)"
            )
    proof_full = detail in {"proof-full", "proof_full", "full"}
    effective_detail = detail
    if output_raw and detail == "summary":
        if ref.removeprefix("Claim:").startswith("CLM-") or "#" in ref:
            effective_detail = "evidence"
        elif ref.startswith("Document:"):
            effective_detail = "body"
    try:
        request = GetRequest.model_validate(
            {
                "ref": ref,
                "detail": "proof" if proof_full else effective_detail,
                "range": None if byte_range is None else ByteRange.parse(byte_range),
                "at": at_oid,
                "evaluation_time": evaluation_time,
                "surface": "cli",
                "limit": limit,
                "cursor": cursor,
                "field": field_name,
                "full_ids": full_ids_requested(),
            }
        )
    except (ValidationError, ValueError) as exc:
        errors = _model_field_errors(exc) if isinstance(exc, ValidationError) else [str(exc)]
        raise click.UsageError(
            "; ".join(errors) + " (example: cruxible get Document:design "
            "--detail body --range 0:4096)"
        ) from None
    if output_path is not None:
        if detail != "body":
            raise click.UsageError("--output writes a Document body; pass --detail body")
        _write_body(request, Path(output_path), whole=byte_range is None)
        return
    if output_raw:
        _emit_get_raw(request)
        return

    def _get_with_context(
        client: Any, instance_id: str
    ) -> tuple[Any, Mapping[str, str] | None, bool]:
        if (
            output_json
            and type(client).__name__ == "CruxibleClient"
            and hasattr(client, "_get_raw_json")
        ):
            raw = client._get_raw_json(instance_id, request=request)
            needs_drift = (
                raw.get("backlinks") is not None
                or raw.get("notes") is not None
                or (
                    raw.get("kind") == "subject"
                    and isinstance(raw.get("card"), Mapping)
                    and (bool(raw["card"].get("notes")) or bool(raw["card"].get("cited")))
                )
            )
            needs_proof_summary = (
                raw.get("kind") == "claim"
                and raw.get("detail") == "proof"
                and not proof_full
                and raw.get("proof") is not None
            )
            if not needs_drift and not needs_proof_summary:
                return raw, None, True
            from cruxible_client.contracts.get_reads import GetResult

            res = GetResult.model_validate(raw)
        else:
            res = client.get(instance_id, request=request)
        if res.backlinks is not None or res.notes is not None or res.kind == "subject":
            from cruxible_client.authoring.backlink_sections import observe_get_drift

            # Section rows and note pointers checked against the workspace here,
            # as `backlinks` does.
            res = observe_get_drift(res, Path("."), client=client, instance_id=instance_id)
        names_files = not output_json and (
            res.evidence is not None
            or res.backlinks is not None
            or getattr(res, "notes", None) is not None
            or bool(getattr(res.card, "notes", ()))
            or bool(getattr(res.card, "cited", ()))
        )
        file_paths = (
            _display_file_paths(Path("."), client=client, instance_id=instance_id)
            if names_files
            else None
        )
        return res, file_paths, False

    result, resolved_file_paths, is_raw_json = _server_call(
        _get_with_context,
        command_name="cruxible get",
    )
    if is_raw_json:
        _emit_json(
            result,
            category=str(result.get("kind") or "output"),
            slug=f"{result.get('ref', ref)}.{result.get('detail', detail)}",
            inline=output_inline,
            allow_export=True,
        )
        return
    proof = result.proof
    claim_summary = result.kind == "claim" and result.detail == "proof" and not proof_full
    context = (
        _based_on_context(proof, result.coordinate.git_oid)
        if claim_summary and proof is not None
        else None
    )
    if output_json:
        if claim_summary and proof is not None:
            from cruxible_client.contracts.get_text import claim_proof_summary

            result = result.model_copy(
                update={
                    "proof": claim_proof_summary(
                        proof, based_on_context=context, short_ids=not full_ids_requested()
                    )
                }
            )
        _emit_json(
            result.model_dump(mode="json"),
            category=result.kind,
            slug=f"{result.ref}.{result.detail}",
            inline=output_inline,
            allow_export=True,
        )
        return
    if claim_summary and proof is not None:
        from cruxible_client.contracts.get_text import claim_proof_summary_lines

        echo_human(f"{result.ref}  ({result.coordinate.git_oid})")
        for line in claim_proof_summary_lines(
            proof, based_on_context=context, short_ids=not full_ids_requested()
        ):
            echo_human(line)
        return
    _emit_get_text(
        result,
        evidence_erased=_stale_claim_evidence_erased(request, result),
        file_paths=resolved_file_paths,
        inline=output_inline,
    )
    if result.next_cursor is not None:
        narrowed = "" if field_name is None else f" --field {shlex.quote(field_name)}"
        click.echo(
            f"next: cruxible get {shlex.quote(ref)} --detail {detail}{narrowed} "
            f"--cursor {result.next_cursor}"
        )


def _emit_raw_value(value: Any) -> None:
    """Emit one Claim or payload value verbatim without escaping or truncation."""

    from cruxible_client.contracts.read_values import ShownObject

    if isinstance(value, ShownObject):
        value = value.object
    if isinstance(value, str):
        click.echo(value, nl=False)
        return
    if value is None:
        click.echo("null")
        return
    if isinstance(value, bool):
        click.echo("true" if value else "false")
        return
    if isinstance(value, dict | list):
        click.echo(json.dumps(value, ensure_ascii=False, indent=2))
        return
    click.echo(str(value))


def _resolve_raw_value(
    client: Any, instance_id: str, value: Any, *, at: str, evaluation_time: Any
) -> Any:
    """Replace any ``TruncatedText`` previews with their whole values at ``at``."""

    from cruxible_client.contracts.get_reads import GetEvidence, GetRequest
    from cruxible_client.contracts.read_values import ShownObject, TruncatedText

    if isinstance(value, TruncatedText):
        if value.read_whole is not None:
            ev = client.get(
                instance_id,
                request=GetRequest(
                    ref=value.read_whole.ref,
                    detail="evidence",
                    at=value.read_whole.at,
                    evaluation_time=evaluation_time,
                    surface="cli",
                ),
            )
            if isinstance(ev.evidence, GetEvidence):
                return ev.evidence.value
        return value.preview
    if isinstance(value, ShownObject):
        return value.object
    if isinstance(value, list):
        return [
            _resolve_raw_value(client, instance_id, item, at=at, evaluation_time=evaluation_time)
            for item in value
        ]
    return value


def _read_body_bytes(
    client: Any,
    instance_id: str,
    body_request: Any,
    *,
    whole: bool,
) -> tuple[Any, bytes]:
    """Read a Document body's exact bytes using coordinate-pinned ranged reads."""

    import base64

    from cruxible_client.contracts.get_reads import GET_BODY_RANGE_MAX_BYTES, ByteRange

    def read(window: Any, at: Any) -> Any:
        ranged = body_request.model_copy(update={"detail": "body", "range": window, "at": at})
        result = client.get(instance_id, request=ranged)
        assert result.body is not None
        return result

    first = read(
        ByteRange(start=0, end=GET_BODY_RANGE_MAX_BYTES) if whole else body_request.range,
        body_request.at,
    )
    body = first.body
    pinned = first.coordinate.git_oid
    chunks: list[bytes] = []

    def chunk(part: Any) -> bytes:
        if part.text is not None:
            return str(part.text).encode("utf-8")
        return base64.b64decode(part.content_base64 or "", validate=True)

    chunks.append(chunk(body))
    end = body.size if body.range is None else body.range.end
    while whole and end < body.size:
        window = ByteRange(start=end, end=min(end + GET_BODY_RANGE_MAX_BYTES, body.size))
        part = read(window, pinned).body
        chunks.append(chunk(part))
        next_end = body.size if part.range is None else part.range.end
        if next_end <= end:
            break
        end = next_end
    return body, b"".join(chunks)


def _emit_get_raw(request: Any) -> None:
    """Fetch and print the un-truncated raw text for ``cruxible get --raw``."""

    from cruxible_client.contracts.get_reads import GetEvidence, GetSubjectCard

    def _run(client: Any, instance_id: str) -> tuple[str, Any]:
        if request.detail == "body" and request.range is None:
            return ("body_bytes", _read_body_bytes(client, instance_id, request, whole=True))
        result = client.get(instance_id, request=request)
        if isinstance(result.evidence, GetEvidence):
            return ("value", result.evidence.value)
        if result.body is not None:
            return ("body", result)
        if result.kind == "claim":
            ev_req = request.model_copy(
                update={
                    "ref": result.ref,
                    "detail": "evidence",
                    "at": result.coordinate.git_oid,
                    "evaluation_time": result.evaluation_time,
                }
            )
            ev = client.get(instance_id, request=ev_req)
            if isinstance(ev.evidence, GetEvidence):
                return ("value", ev.evidence.value)
        if result.kind == "document":
            body_req = request.model_copy(
                update={
                    "ref": result.ref,
                    "detail": "body",
                    "at": result.coordinate.git_oid,
                }
            )
            return (
                "body_bytes",
                _read_body_bytes(client, instance_id, body_req, whole=request.range is None),
            )
        if result.kind == "subject" and isinstance(result.card, GetSubjectCard):
            expanded: list[tuple[str, Any]] = []
            for row in result.card.claims:
                if not row.claim:
                    continue
                whole = _resolve_raw_value(
                    client,
                    instance_id,
                    row.value,
                    at=result.coordinate.git_oid,
                    evaluation_time=result.evaluation_time,
                )
                expanded.append((row.predicate, whole))
            return ("subject", expanded)
        return ("result", result)

    mode, payload = _server_call(_run, command_name="cruxible get --raw")
    if mode == "value":
        _emit_raw_value(payload)
        return
    if mode == "body":
        _emit_get_text(payload)
        return
    if mode == "body_bytes":
        _body, raw_bytes = payload
        try:
            text = raw_bytes.decode("utf-8")
        except UnicodeDecodeError:
            click.get_binary_stream("stdout").write(raw_bytes)
        else:
            click.echo(text, nl=False)
        return
    if mode == "subject":
        if len(payload) == 1 and isinstance(payload[0][1], str):
            _emit_raw_value(payload[0][1])
            return
        for predicate, whole in payload:
            if isinstance(whole, str):
                click.echo(f"{predicate}: {whole}")
            else:
                click.echo(f"{predicate}: {json.dumps(whole, ensure_ascii=False)}")
        return
    _emit_get_text(payload)


def _based_on_context(
    proof: Mapping[str, Any], at: str
) -> dict[str, tuple[str | None, str | None]] | None:
    """Each Claim a proof's based_on pins name, as (Subject, field), in one batched read.

    None when the Claim pins nothing; a pin whose Claim does not read keeps its id alone.
    """

    from cruxible_client.contracts.get_reads import (
        GET_BATCH_MAX_REFS,
        GetBatchRequest,
        GetClaimCard,
    )
    from cruxible_client.contracts.get_text import claim_proof_based_on
    from cruxible_core.errors import CoreError

    pinned = claim_proof_based_on(proof)[:GET_BATCH_MAX_REFS]
    if not pinned:
        return None
    request = GetBatchRequest(refs=pinned, detail="summary", at=at, surface="cli")
    try:
        batch = _server_call(
            lambda client, instance_id: client.get_batch(instance_id, request=request),
            command_name="cruxible get",
        )
    except (CoreError, click.ClickException):
        return {}
    context: dict[str, tuple[str | None, str | None]] = {}
    for claim, item in zip(pinned, batch.results, strict=False):
        if isinstance(item.card, GetClaimCard):
            context[claim] = (item.card.subject, item.card.predicate)
    return context


def _write_body(request: Any, destination: Path, *, whole: bool) -> None:
    """Write a Document body's exact bytes to a new file, binary-safe.

    Without a range the whole body is read range by range at the first read's
    coordinate, so a body past the whole-body cap still lands in one file.
    """

    body, raw_bytes = _server_call(
        lambda client, instance_id: _read_body_bytes(client, instance_id, request, whole=whole),
        command_name="cruxible get",
    )
    with destination.open("xb") as handle:
        handle.write(raw_bytes)
    click.echo(f"wrote {len(raw_bytes)} bytes to {destination} ({body.body_digest})")


def _stale_claim_evidence_erased(request: Any, result: Any) -> bool:
    """Whether a stale Claim card reads stale because a cited Capture's body was erased.

    The summary card carries no erasure; only a stale Claim's card asks, with
    one evidence read pinned to the generation and time the card answered at.
    """

    card = result.card
    if result.kind != "claim" or card is None or getattr(card, "verdict", None) != "stale":
        return False
    evidence_request = request.model_copy(
        update={
            "detail": "evidence",
            "at": result.coordinate.git_oid,
            "evaluation_time": result.evaluation_time,
        }
    )
    from cruxible_client.contracts.get_reads import GetEvidence

    evidence = _server_call(
        lambda client, instance_id: client.get(instance_id, request=evidence_request),
        command_name="cruxible get",
    ).evidence
    return isinstance(evidence, GetEvidence) and any(
        item.erased is not None for item in evidence.captures
    )


def _emit_get_text(
    result: Any,
    *,
    evidence_erased: bool = False,
    file_paths: Mapping[str, str] | None = None,
    inline: bool = False,
) -> None:
    """Print one ``get`` answer through the shared renderer; ``--json`` carries it whole.

    ``evidence_erased`` marks a stale Claim's verdict as read from erased evidence.
    """

    from cruxible_client.contracts.get_text import render_get

    names_files = (
        result.evidence is not None
        or result.backlinks is not None
        or getattr(result, "notes", None) is not None
        or bool(getattr(result.card, "notes", ()))
        or bool(getattr(result.card, "cited", ()))
    )
    structured_card_ids = result.card is not None and result.kind in {"subject", "claim"}
    shown_paths = (
        file_paths if file_paths is not None else (_display_file_paths() if names_files else None)
    )
    text = render_get(
        result,
        evidence_erased=evidence_erased,
        file_paths=shown_paths,
        short_id=(
            (lambda value: short_handles(value, (value,)))
            if structured_card_ids and handles_shown()
            else None
        ),
    )
    if text is None:
        _emit_json(
            result.proof,
            category=result.kind,
            slug=f"{result.ref}.{result.detail}",
            inline=inline,
            allow_export=True,
        )
        return
    body = getattr(result, "body", None)
    if body is None:
        if structured_card_ids:
            # Subject and Claim cards already formatted their structured IDs via
            # short_id, leaving Claim values and section headings verbatim.
            click.echo(text)
            return
        # Runs, generations, evidence, history and a proposal card's id by their
        # handles (--full-ids keeps them whole); a Document body prints as stored.
        proposal = getattr(result.card, "proposal", None) if result.kind == "proposal" else None
        echo_human(text, digests=(proposal,))
        return
    from cruxible_core.cli.inspect_export import (
        CLI_INLINE_MAX_BYTES,
        export_text_payload,
        inline_output_enabled,
        inspect_workspace_root,
    )

    if not inline_output_enabled(flag=inline) and len(text.encode("utf-8")) > CLI_INLINE_MAX_BYTES:
        workspace = inspect_workspace_root()
        if workspace is not None:
            ext = ".md" if "markdown" in str(getattr(body, "media_type", "")).lower() else ".txt"
            range_suffix = f".{body.range.start}-{body.range.end}" if body.range is not None else ""
            try:
                receipt = export_text_payload(
                    text,
                    workspace=workspace,
                    category="documents",
                    slug=f"{result.ref}.body{range_suffix}",
                    ext=ext,
                )
            except OSError as exc:
                raise click.ClickException(
                    f"refusing to write inspect export under .cruxible/inspect/: {exc}"
                ) from exc
            click.echo(
                f"Exported {receipt['bytes']} bytes ({receipt['lines']} lines) to "
                f"{receipt['exported_to']}"
            )
            click.echo(receipt["hint"])
            if body.range is not None and body.range.end < body.size:
                following = min(body.size, 2 * body.range.end - body.range.start)
                click.echo(
                    f"(bytes {body.range.start}:{body.range.end} of {body.size}; next: "
                    f"--range {body.range.end}:{following})",
                    err=True,
                )
            return
    click.echo(text, nl=False)
    if body.range is not None and body.range.end < body.size:
        following = min(body.size, 2 * body.range.end - body.range.start)
        click.echo(
            f"\n(bytes {body.range.start}:{body.range.end} of {body.size}; next: "
            f"--range {body.range.end}:{following})",
            err=True,
        )


# -- query --------------------------------------------------------------------


class _QueryCommand(click.Command):
    """``cruxible query [KIND] ...``: KIND, when given, comes before every option."""

    def parse_args(self, ctx: click.Context, args: list[str]) -> list[str]:
        if not args:
            click.echo(ctx.get_help(), color=ctx.color)
            ctx.exit()
        ctx.meta["playbill_query_args"] = list(args)
        if not args[0].startswith("-"):
            ctx.meta["playbill_query_kind"] = args[0]
            args = args[1:]
        return super().parse_args(ctx, args)


def _split_fields(values: Sequence[str]) -> list[str]:
    return [part.strip() for value in values for part in value.split(",") if part.strip()]


def _query_param_value(raw: str) -> object:
    try:
        decoded = json.loads(raw)
    except ValueError:
        return raw
    # JSON null binds an optional parameter explicitly (omitting it takes the
    # default); pass '"null"' for the four-letter string.
    return decoded if decoded is None or isinstance(decoded, str | int | bool) else raw


def _without_cursor(args: Sequence[str]) -> list[str]:
    kept: list[str] = []
    skip = False
    for item in args:
        if skip:
            skip = False
            continue
        if item == "--cursor":
            skip = True
            continue
        if item.startswith("--cursor="):
            continue
        kept.append(item)
    return kept


def _validation_problems(exc: ValidationError) -> str:
    return "; ".join(
        f"{'.'.join(str(part) for part in error['loc']) or 'request'}: {error['msg']}"
        for error in exc.errors()
    )


_FOLLOW_OPTIONS = {"--follow": "forward", "--follow-in": "reverse"}


def _follow_order(
    raw: Sequence[str], forward: Sequence[str], reverse: Sequence[str]
) -> list[tuple[str, str]]:
    """Every follow as (option, spec), in command-line order.

    The order is read back from the raw arguments and used only when it names
    exactly the specs click parsed; otherwise forward follows come first.
    """

    parsed = [
        *(("--follow", item) for item in forward),
        *(("--follow-in", item) for item in reverse),
    ]
    seen: list[tuple[str, str]] = []
    index = 0
    while index < len(raw):
        token = raw[index]
        name, equals, value = token.partition("=")
        if name in _FOLLOW_OPTIONS and equals:
            seen.append((name, value))
        elif token in _FOLLOW_OPTIONS and index + 1 < len(raw):
            seen.append((token, raw[index + 1]))
            index += 1
        index += 1
    if all(
        [item for item in seen if item[0] == option] == [i for i in parsed if i[0] == option]
        for option in _FOLLOW_OPTIONS
    ):
        return seen
    return parsed


def _follow_entry(spec: str, option: str) -> dict[str, str]:
    field, _, alias = spec.partition(":")
    if not field or not alias:
        example = "project.task.part_of:task" if option == "--follow-in" else "closed_by:batch"
        raise click.BadParameter(
            f"{spec!r} is not field:alias, for example {example}", param_hint=option
        )
    entry = {"field": field, "as": alias}
    if _FOLLOW_OPTIONS[option] == "reverse":
        entry["direction"] = "reverse"
    return entry


@click.command("query", cls=_QueryCommand, context_settings={"allow_extra_args": True})
@click.option(
    "--where",
    "where_expressions",
    multiple=True,
    help=f"Filter, repeatable (all-of): {WHERE_SYNTAX}.",
)
@click.option("--contains", default=None, help="Case-insensitive text in any live Claim value.")
@click.option("--select", "select_fields", multiple=True, help="Columns: a,b (repeatable).")
@click.option(
    "--follow",
    "follow_specs",
    multiple=True,
    help="Follow a relation forward (repeatable): field:alias, a predicate of KIND.",
)
@click.option(
    "--follow-in",
    "follow_in_specs",
    multiple=True,
    help=(
        "Follow a relation backwards (repeatable): field:alias, another kind's predicate "
        "that points at KIND, e.g. project.task.part_of:task."
    ),
)
@click.option(
    "--order-by",
    "order_fields",
    multiple=True,
    help="Order: f or -f (repeatable); -last_changed first lists recent changes first.",
)
@click.option(
    "--limit",
    type=click.IntRange(1, QUERY_ANSWER_MAX_RESULTS),
    default=None,
    help=(
        f"Rows to show (default {QUERY_DEFAULT_LIMIT}, max {QUERY_ANSWER_MAX_RESULTS}); "
        f"past {QUERY_MAX_LIMIT} the CLI follows the cursor page by page, "
        f"or pass --all for up to {QUERY_ANSWER_MAX_RESULTS} rows."
    ),
)
@click.option(
    "--all",
    "all_rows",
    is_flag=True,
    help=(f"Follow the cursor to the end of the answer (at most {QUERY_ANSWER_MAX_RESULTS} rows)."),
)
@click.option("--cursor", default=None, help="Continue a truncated page.")
@click.option(
    "--spec",
    "spec_path",
    type=PayloadFile(),
    default=None,
    help="A QueryDefinitionSpec file (JSON or YAML).",
)
@click.option(
    "--status",
    "statuses",
    multiple=True,
    type=click.Choice(["live", "ineligible", "overturned", "retired"]),
    help="Which Claims cells show (repeatable): live (default), overturned, ineligible, retired.",
)
@click.option("--claims", "with_claims", is_flag=True, help="Also show each cell's Claims.")
@click.option("--name", "query_name", default=None, help="Run an accepted named query.")
@click.option("--param", "param_pairs", multiple=True, help="Named query parameter k=v.")
@click.option(
    "--budgets",
    "budgets_json",
    default=None,
    help='Named query budgets as JSON, e.g. \'{"max_results": 100, "max_traversal_depth": 0}\'.',
)
@click.option(
    "--receipt",
    type=click.Choice(["compact", "full"]),
    default="compact",
    help="full adds a named query's replay receipt (Claims read, paths, verdict).",
)
@click.option(
    "--at",
    "at_oid",
    default=None,
    help=(
        "Read at this accepted git oid (or a unique 12+ hex prefix), or a generation "
        "number (all digits, 11 or fewer, is always a generation)."
    ),
)
@click.option("--evaluation-time", default=None, help="ISO-8601 instant; default now.")
@click.option(
    "--no-truncate",
    "no_truncate",
    is_flag=True,
    help="Show every cell whole (by default a cell past 60 characters is cut; ids never are).",
)
@full_ids_option
@inline_option
@json_option
@click.pass_context
@handle_errors
def query_group(
    ctx: click.Context,
    where_expressions: tuple[str, ...],
    contains: str | None,
    select_fields: tuple[str, ...],
    follow_specs: tuple[str, ...],
    follow_in_specs: tuple[str, ...],
    order_fields: tuple[str, ...],
    limit: int | None,
    all_rows: bool,
    cursor: str | None,
    spec_path: str | None,
    statuses: tuple[str, ...],
    with_claims: bool,
    query_name: str | None,
    param_pairs: tuple[str, ...],
    budgets_json: str | None,
    receipt: str,
    at_oid: str | None,
    evaluation_time: str | None,
    no_truncate: bool,
    output_json: bool,
) -> None:
    """Query accepted state: cruxible query [KIND] [--where 'f=v']...

    This answers one query and prints its values as a table with flags, then
    the next command when the page is truncated. KIND is a Subject kind or a
    definition kind: ClaimType, Procedure, Trigger, Line, SubjectKind,
    CaptureContract, ProcedureMandate or QueryDefinition (each lists its
    definitions with typed columns; --select adds the rest, such as a
    ClaimType's role, stale_after or kit, or a Trigger's cron); --name runs
    an accepted named query (orient --section queries lists them), and so
    does a positional NAME given --param (cruxible query NAME --param k=v);
    --spec runs a full definition. A page holds at most 500 rows: --limit above that, or
    --all, follows the cursor and prints the pages as one table.
    """

    from pydantic import TypeAdapter, ValidationError

    from cruxible_client.contracts.compact_query import QueryClaim, QueryRequest

    if all_rows and limit is not None:
        raise click.UsageError("pass --limit or --all, not both", ctx=ctx)
    if ctx.args:
        raise click.UsageError(
            f"{ctx.args[0]!r} is not an option; put KIND first: cruxible query KIND [--where ...]",
            ctx=ctx,
        )
    where = []
    if where_expressions:
        from cruxible_client.authoring.compact_query import parse_where

        try:
            where = [parse_where(expression) for expression in where_expressions]
        except ValueError as exc:
            raise click.BadParameter(str(exc), param_hint="--where") from exc
    follow = [
        _follow_entry(spec, option)
        for option, spec in _follow_order(
            ctx.meta.get("playbill_query_args", []), follow_specs, follow_in_specs
        )
    ]
    params: dict[str, object] | None = None
    if param_pairs:
        params = {}
        for pair in param_pairs:
            key, sep, raw = pair.partition("=")
            if not sep or not key:
                raise click.BadParameter(f"{pair!r} is not k=v", param_hint="--param")
            params[key] = _query_param_value(raw)
    spec: object = None
    if spec_path is not None:
        from cruxible_client.contracts.query.definitions import (
            QueryDefinitionSpec,
        )

        try:
            spec = TypeAdapter(QueryDefinitionSpec).validate_python(_read_mapping(spec_path))
        except ValidationError as exc:
            raise click.ClickException(
                f"{spec_path} is not a QueryDefinitionSpec: {_validation_problems(exc)}"
            ) from exc
    kind = ctx.meta.get("playbill_query_kind")
    compact_options = (
        where_expressions,
        contains,
        select_fields,
        follow,
        order_fields,
        statuses,
        with_claims,
        spec,
    )
    if (
        query_name is None
        and kind is not None
        and (params is not None or budgets_json is not None or receipt != "compact")
        and not any(compact_options)
    ):
        # `cruxible query NAME --param k=v`: only a named query takes params,
        # budgets or a receipt, so the positional is the query's name.
        query_name, kind = kind, None
    parsed_evaluation_time = None
    if evaluation_time is not None:
        from cruxible_client.contracts.temporal import parse_datetime

        parsed_evaluation_time = parse_datetime(evaluation_time)
    fields: dict[str, object] = {
        "kind": kind,
        "where": [item.model_dump(mode="json", by_alias=True) for item in where],
        "contains": contains,
        "select": _split_fields(select_fields),
        "follow": follow,
        "order_by": _split_fields(order_fields),
        "cursor": cursor,
        "spec": spec,
        "name": query_name,
        "params": params,
        "claims": with_claims,
        "receipt": receipt,
        "at": at_oid,
        "evaluation_time": parsed_evaluation_time,
    }
    wanted = QUERY_ANSWER_MAX_RESULTS if all_rows else limit
    if wanted is not None:
        fields["limit"] = min(wanted, QUERY_MAX_LIMIT)
    if statuses:
        fields["status"] = list(dict.fromkeys(statuses))
    if budgets_json is not None:
        try:
            fields["budgets"] = json.loads(budgets_json)
        except ValueError as exc:
            raise click.BadParameter(str(exc), param_hint="--budgets") from exc
    try:
        if full_ids_requested():
            fields["full_ids"] = True
        request = QueryRequest.model_validate(fields)
    except ValidationError as exc:
        raise click.ClickException(f"invalid query: {_validation_problems(exc)}") from exc
    result = _server_call(
        lambda client, instance_id: _query_rows(client, instance_id, request, wanted=wanted),
        command_name="cruxible query",
    )
    if output_json:
        _emit_json(
            result.model_dump(mode="json"),
            category="query",
            slug=kind or "query",
            allow_export=True,
        )
        return
    from cruxible_client.authoring.compact_query import render_query_table

    click.echo(render_query_table(result, truncate=not no_truncate))
    for row in result.rows if with_claims else ():
        cells = row.get("claims") or {}
        for column, entries in cells.items() if isinstance(cells, dict) else ():
            for entry in entries if isinstance(entries, list) else ():
                claim = QueryClaim.model_validate(entry)
                click.echo(
                    f"claim {row.get('subject', '')} {column}: {claim.claim} "
                    f"{claim.status} {claim.verdict} {claim.role}"
                )
    if result.truncated and result.next_cursor is not None:
        again = _without_cursor(ctx.meta.get("playbill_query_args", []))
        click.echo(
            f"truncated: {result.remaining} more row{'' if result.remaining == 1 else 's'}; "
            "narrow with --where field=value; next: cruxible query "
            + " ".join(shlex.quote(item) for item in again)
            + f" --cursor {result.next_cursor}"
        )
    elif result.truncated:
        click.echo(
            f"truncated: capped at {', '.join(result.capped) or 'the server cap'}; "
            "narrow the query with --where field=value"
        )


def _query_rows(
    client: CruxibleClient,
    instance_id: str,
    request: contracts.QueryRequest,
    *,
    wanted: int | None,
) -> contracts.QueryResultRecord:
    """Up to ``wanted`` rows of one answer: its pages, following the cursor, as one page.

    ``None`` reads the one page the request names.

    Every page is read at the coordinate and evaluation time the first page
    served (the cursor pins both), so the rows are one answer. The result is the
    last page with every row read before it; its cursor continues after them.
    """

    page = client.query(instance_id, request=request)
    rows = list(page.rows)
    while (
        wanted is not None
        and page.truncated
        and page.next_cursor is not None
        and len(rows) < wanted
    ):
        step = min(wanted - len(rows), QUERY_MAX_LIMIT)
        page = client.query(
            instance_id,
            request=request.model_copy(update={"cursor": page.next_cursor, "limit": step}),
        )
        rows.extend(page.rows)
    if len(rows) == len(page.rows):
        return page
    return page.model_copy(update={"rows": tuple(rows)})


# -- next ---------------------------------------------------------------------


def _parse_next_delta(ctx: click.Context, param: click.Parameter, value: str | None) -> str | None:
    if value is None:
        return None
    from cruxible_client.contracts.canonical import Sha256Value

    cleaned = value.strip()
    try:
        Sha256Value.from_tagged(cleaned)
    except ValueError as exc:
        raise click.BadParameter(
            f"expected a prior result_digest in 'sha256:<64 lowercase hex>' form "
            f"(not {value!r}); obtain it from `cruxible next --json` -> `result_digest` "
            "(for history since a generation or git OID, use `cruxible since <GEN_OR_OID>`).",
            ctx=ctx,
            param=param,
        ) from exc
    return cleaned


@click.command("next")
@click.argument("ref", required=False, default=None)
@click.option(
    "--evaluation-time",
    default=None,
    help="Explicit ISO-8601 evaluation time; otherwise the client stamps the current UTC time.",
)
@click.option(
    "--access-profile",
    "access_profile_path",
    default=None,
    type=PayloadFile(),
    help="CoverageAccessProfile JSON/YAML; defaults to public and instance access.",
)
@click.option(
    "--expiring-within",
    callback=_parse_expiring_duration,
    default="P7D",
    show_default=True,
    help="ISO-8601 lead window for evidence-expiration warnings (for example P7D or PT12H).",
)
@click.option(
    "--workspace-root",
    default=".",
    show_default=True,
    type=click.Path(file_okay=False),
    help="Workspace whose configured floor is observed locally.",
)
@click.option(
    "--delta",
    "since_result_digest",
    callback=_parse_next_delta,
    default=None,
    help=(
        "A prior result_digest (sha256:<64 hex> from `cruxible next --json`); "
        "return only the rows new since that queue."
    ),
)
@click.option(
    "--limit",
    default=contracts.NEXT_DEFAULT_LIMIT,
    show_default=True,
    type=click.IntRange(1, contracts.NEXT_MAX_LIMIT),
    help="Rows per page.",
)
@click.option("--cursor", default=None, help="Continue a previous page of the same queue.")
@click.option(
    "--include-claimed",
    is_flag=True,
    default=False,
    help="Include work items currently held by active leases.",
)
@click.option(
    "--skip-workspace-scan",
    is_flag=True,
    default=False,
    help="Skip local floor and source observations (for fast follow-up polls).",
)
@click.option(
    "--verbose",
    is_flag=True,
    default=False,
    help="Include full repair alternatives and pretty-printed indentation in --json output.",
)
@brief_option
@full_ids_option
@inline_option
@json_option
@handle_errors
def next_work(
    ref: str | None,
    evaluation_time: str | None,
    access_profile_path: str | None,
    expiring_within: int,
    workspace_root: str,
    since_result_digest: str | None,
    limit: int,
    cursor: str | None,
    include_claimed: bool,
    skip_workspace_scan: bool,
    verbose: bool,
    output_brief: bool,
    output_json: bool,
) -> None:
    from cruxible_client.contracts.next_reads import CoverageAccessProfile

    stamped_evaluation_time = (
        datetime.now(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")
        if evaluation_time is None
        else evaluation_time
    )
    profile = (
        CoverageAccessProfile(
            profile_id="cli-next",
            permitted_access_classes=("instance", "public"),
        ).model_dump(mode="json")
        if access_profile_path is None
        else _read_model(access_profile_path, CoverageAccessProfile).model_dump(mode="json")
    )

    def _next_at_scanned_coordinate(
        client: CruxibleClient, instance_id: str
    ) -> contracts.NextResult:
        if skip_workspace_scan:
            observed, coordinate = None, None
        else:
            workspace_observation = None
            if ref is None and "observe_next_workspace" in globals():
                from cruxible_client.authoring.workspace import (
                    observe_next_workspace as _default_observe_next_workspace,
                )

                observe_fn = globals()["observe_next_workspace"]
                if observe_fn is not _default_observe_next_workspace:
                    workspace_observation = observe_fn(Path(workspace_root))
            observe_kwargs: dict[str, Any] = {
                "observation": workspace_observation,
                "access_profile": profile,
                "allow_unchanged_shortcut": True,
            }
            if ref is not None:
                observe_kwargs["ref"] = ref
            observed, coordinate = _observe_next_workspace_with_coverage_fn()(
                client,
                instance_id,
                Path(workspace_root),
                **observe_kwargs,
            )
        next_kwargs: dict[str, Any] = {
            "evaluation_time": stamped_evaluation_time,
            "access_profile": profile,
            "at": coordinate,
            "expiring_within": {"microseconds": expiring_within},
            "workspace_observation": observed,
            "since_result_digest": since_result_digest,
            "include_claimed": include_claimed,
            "limit": limit,
            "cursor": cursor,
            "full_ids": full_ids_requested(),
        }
        if ref is not None:
            next_kwargs["ref"] = ref
        return client.next(instance_id, **next_kwargs)

    result = _server_call(
        _next_at_scanned_coordinate,
        command_name="cruxible next",
    )
    if output_json:
        payload = result.model_dump(mode="json")
        if verbose:
            _emit_json(payload, category="next", slug="queue", pretty=True)
        else:
            for item in payload.get("items", ()):
                if not isinstance(item, dict):
                    continue
                detail_obj = item.get("detail")
                if isinstance(detail_obj, dict):
                    detail_obj.pop("accepted_coordinate", None)
                    detail_obj.pop("expected_coordinate", None)
                repair_obj = item.get("repair")
                if isinstance(repair_obj, dict):
                    repair_obj.pop("alternatives", None)
            _emit_json(payload, category="next", slug="queue")
        return
    from cruxible_client.authoring.workspace import next_unobserved_reasons
    from cruxible_client.contracts.text_display import next_lines

    rendered = "\n".join(
        next_lines(
            status=result.status,
            items=result.items,
            delta_since=result.delta_since,
            removed_item_ids=result.removed_item_ids,
            unobserved=(
                tuple(result.unobserved_domains)
                if skip_workspace_scan
                else next_unobserved_reasons(result.unobserved_domains, Path(workspace_root))
            ),
            brief=output_brief,
            total_items=result.total_items,
            next_cursor=result.next_cursor,
            leased_count=result.leased_count,
            include_claimed=include_claimed,
        )
    )
    # A proposal row names its proposal, and its repair command, by the 12-character
    # handle, as it does Claims, runs and generations; --full-ids and --json keep
    # the full ids.
    echo_human(rendered, digests=_next_proposal_ids(result.items))


def _next_proposal_ids(items: Sequence[contracts.NextItem]) -> set[str]:
    """The proposals a ``next`` page's rows (and their findings) are about. O(rows)."""

    found: set[str] = set()
    for item in items:
        if item.reason.startswith("proposal_"):
            found.add(item.subject_identity)
        for finding in item.findings:
            if finding.reason.startswith("proposal_"):
                found.add(finding.subject_identity)
    return found


# -- since --------------------------------------------------------------------


@click.command("since")
@click.argument("generation", type=click.IntRange(min=0))
@click.option(
    "--limit",
    "--max-rows",
    "max_rows",
    default=100,
    show_default=True,
    type=click.IntRange(1, 1000),
    help="Rows per page; a truncated page prints the command that continues it.",
)
@click.option("--max-bytes", default=65_536, show_default=True, type=click.IntRange(1, 1_048_576))
@click.option(
    "--access-profile",
    "access_profile_path",
    default=None,
    type=PayloadFile(),
    help="CoverageAccessProfile JSON/YAML; defaults to public and instance access.",
)
@click.option(
    "--cursor",
    "cursor_path",
    default=None,
    type=PayloadFile(),
    help="SinceCursor JSON/YAML returned by a prior page.",
)
@inline_option
@json_option
@handle_errors
def since(
    generation: int,
    max_rows: int,
    max_bytes: int,
    access_profile_path: str | None,
    cursor_path: str | None,
    output_json: bool,
) -> None:
    from cruxible_client.contracts.next_reads import CoverageAccessProfile

    profile = (
        CoverageAccessProfile(
            profile_id="cli-since",
            permitted_access_classes=("instance", "public"),
        ).model_dump(mode="json")
        if access_profile_path is None
        else _read_since_access_profile(access_profile_path)
    )
    cursor = None if cursor_path is None else _read_mapping(cursor_path)
    result = _server_call(
        lambda client, instance_id: client.since(
            instance_id,
            generation=generation,
            access_profile=profile,
            max_rows=max_rows,
            max_bytes=max_bytes,
            cursor=cursor,
        ),
        command_name="cruxible since",
    )
    if output_json:
        _emit_json(
            result.model_dump(mode="json"),
            category="since",
            slug=f"gen-{generation}",
        )
        return
    from cruxible_client.contracts.get_display import render_claim_line
    from cruxible_client.contracts.public_names import public_name as _public_name

    for row in result.rows:
        lead = f"{row.generation}  {row.disposition}"
        if row.statement is not None:
            # What changed, not where it is stored: `--json` keeps paths and digests.
            click.echo(render_claim_line(row.statement, lead=lead))
            continue
        name = row.member_path.split("/", 1)[-1].removesuffix(".json")
        click.echo(f"{lead}  {row.artifact_kind} {_public_name(name)}")
    if result.next_cursor is not None:
        click.echo(
            "More: "
            + _cursor_page_line(
                [
                    "since",
                    str(generation),
                    *_page_bounds(max_rows, max_bytes),
                    *_profile_flag(access_profile_path),
                ],
                result.next_cursor.model_dump(mode="json"),
            )
        )


# -- orient -------------------------------------------------------------------


if TYPE_CHECKING:
    _OrientChoiceBase = click.Choice[str]
else:
    _OrientChoiceBase = click.Choice


class _OrientSectionChoice(_OrientChoiceBase):
    """Click Choice for ``orient --section`` with explicit hints for common guesses."""

    def convert(self, value: Any, param: click.Parameter | None, ctx: click.Context | None) -> Any:
        if isinstance(value, str) and value.strip().lower() == "automation":
            self.fail(
                "'automation' is not a single orient section. Use one of: "
                "procedures, lines, runbooks, mandates, runs, running.\n"
                "Repair: cruxible orient --section lines",
                param,
                ctx,
            )
        return super().convert(value, param, ctx)


@click.command("orient")
@click.option("--kind", default=None, help="Read one Subject kind in full.")
@click.option(
    "--section",
    type=_OrientSectionChoice(list(get_args(OrientSection))),
    default=None,
    help=(
        "Page one artifact family, graph (live Subjects, then the Claims between them), "
        "pins (what each live definition pins), activity (what just happened, newest first) "
        "or sources (each logical source's landings: count, latest, contracts)."
    ),
)
@click.option(
    "--limit",
    type=click.IntRange(1, ORIENT_MAX_LIMIT),
    default=ORIENT_DEFAULT_LIMIT,
    show_default=True,
)
@click.option("--cursor", default=None, help="next_cursor from the previous page.")
@click.option(
    "--at",
    "at_oid",
    default=None,
    help=(
        "An accepted generation's Git OID, a unique 12+ hex prefix, or its number "
        "(all digits, 11 or fewer, is always a generation number)."
    ),
)
@click.option("--evaluation-time", default=None, help="Explicit ISO-8601 evaluation time.")
@full_ids_option
@inline_option
@json_option
@handle_errors
def orient(
    kind: str | None,
    section: str | None,
    limit: int,
    cursor: str | None,
    at_oid: str | None,
    evaluation_time: str | None,
    output_json: bool,
) -> None:
    """Map accepted state: kinds, predicates, artifacts, attention and next commands.

    The map prints one line per kind (its first fields, then a count);
    --kind prints one kind's every field, and --json carries everything.
    """

    workspace_root = _local_workspace_root(fallback_to_start=False).workspace_root
    vocabulary_at = None
    if workspace_root is not None:
        from cruxible_client.contracts.workspace_layout import VOCABULARY_FILE_PATH

        if (workspace_root / VOCABULARY_FILE_PATH).exists():
            from cruxible_client.authoring.workspace import workspace_vocabulary_at

            vocabulary_at = workspace_vocabulary_at(workspace_root)

    def _run_orient(client: Any, instance_id: str) -> tuple[Any, bool]:
        if (
            output_json
            and type(client).__name__ == "CruxibleClient"
            and hasattr(client, "_orient_raw_json")
        ):
            return (
                client._orient_raw_json(
                    instance_id,
                    kind=kind,
                    section=cast(Any, section),
                    limit=limit,
                    cursor=cursor,
                    at=at_oid,
                    evaluation_time=evaluation_time,
                    surface="cli",
                    vocabulary_at=vocabulary_at,
                    full_ids=full_ids_requested(),
                ),
                True,
            )
        return (
            client.orient(
                instance_id,
                kind=kind,
                section=cast(Any, section),
                limit=limit,
                cursor=cursor,
                at=at_oid,
                evaluation_time=evaluation_time,
                surface="cli",
                vocabulary_at=vocabulary_at,
                full_ids=full_ids_requested(),
            ),
            False,
        )

    result, is_raw_json = _server_call(_run_orient, command_name="cruxible orient")
    if is_raw_json:
        rendered = result
        if workspace_root is not None:
            from cruxible_client.authoring.workspace import enrich_orient_payload_dict

            rendered = enrich_orient_payload_dict(workspace_root, rendered)
        _emit_json(
            rendered,
            category="orient",
            slug=section or kind or "map",
        )
        return
    if workspace_root is not None:
        from cruxible_client.authoring.workspace import (
            workspace_catalog_files,
            workspace_floor_freshness,
            workspace_vocabulary_freshness,
        )

        result = workspace_catalog_files(
            workspace_root,
            workspace_vocabulary_freshness(
                workspace_root, workspace_floor_freshness(workspace_root, result)
            ),
        )
    rendered = result.model_dump(mode="json")
    if output_json:
        _emit_json(
            rendered,
            category="orient",
            slug=section or kind or "map",
        )
        return
    click.echo(_render_orient_fn()(rendered))
    if workspace_root is not None:
        from cruxible_client.contracts.workspace_layout import SCHEMA_PATH

        if (workspace_root / SCHEMA_PATH).is_file():
            # The typed authoring surface, when this folder has its vocabulary schema stub.
            click.echo(f"SDK: cruxible python SCRIPT (types: {SCHEMA_PATH})")
    from cruxible_core.bundled_docs import (
        DocBundleError,
        bundled_docs_root,
        bundled_python_sdk_doc,
    )

    try:
        docs_root = bundled_docs_root().resolve()
    except DocBundleError:
        docs_root = None
    try:
        sdk_doc = bundled_python_sdk_doc()
    except DocBundleError:
        sdk_doc = None
    if docs_root is not None:
        click.echo(f"Docs: {docs_root} (grep with rg; do not cat whole files)")
    if sdk_doc is not None:
        click.echo(f"SDK doc: {sdk_doc}")


# -- backlinks ----------------------------------------------------------------


@click.command("backlinks")
@click.argument("ref", required=False)
@click.option(
    "--file",
    "file_ref",
    default=None,
    help=(
        "PATH or source_id: live Claims citing that file or governed source "
        "(whole-file, line-span, anchor, snapshot, or section; instead of REF)."
    ),
)
@click.option(
    "--section",
    "section_ref",
    default=None,
    help="FILE#Heading/Path: the Claims resting on that workspace section (instead of REF).",
)
@click.option("--limit", type=click.IntRange(1, 100), default=25, show_default=True)
@click.option("--cursor", default=None, help="next_cursor of the previous page.")
@click.option("--at", "at_oid", default=None, help="Accepted git oid or generation; default head.")
@click.option(
    "--workspace-root",
    default=".",
    show_default=True,
    type=click.Path(file_okay=False),
    help="Workspace whose files section rows are checked against for drift.",
)
@full_ids_option
@json_option
@handle_errors
def backlinks(
    ref: str | None,
    file_ref: str | None,
    section_ref: str | None,
    limit: int,
    cursor: str | None,
    at_oid: str | None,
    workspace_root: str,
    output_json: bool,
) -> None:
    """What points into REF, --file PATH, or --section FILE#Heading/Path.

    REF is a Subject (kind/id) -- the notes about it, Documents linked about
    it, and the workspace sections its live Claims cite -- or a ClaimType or
    Procedure: the Documents that guide it. --file PATH (or source_id) lists
    every live Claim citing that workspace file or governed source across
    whole-file, line-span, anchor, snapshot, and section citations. --section
    FILE#Heading/Path lists the live Claims resting on that section. Each
    section row says whether it changed since it was cited, against the file
    in the workspace now.
    """

    from pydantic import ValidationError

    from cruxible_client.authoring.backlink_sections import observe_drift, section_source
    from cruxible_client.contracts.backlinks import BacklinksRequest

    targets = sum(item is not None for item in (ref, file_ref, section_ref))
    if targets != 1:
        raise click.UsageError("pass REF, --file PATH, or --section FILE#Heading/Path")
    workspace = Path(workspace_root)
    section_parts: tuple[str, tuple[str, ...]] | None = None
    if section_ref is not None:
        path, mark, rest = section_ref.partition("#")
        heading = tuple(item for item in rest.split("/") if item)
        if not path or not mark or not heading:
            raise click.UsageError("--section takes FILE#Heading/Path")
        section_parts = (path, heading)

    def _run_backlinks(client: Any, instance_id: str) -> tuple[Any, Mapping[str, str]]:
        fields: dict[str, Any] = {"ref": ref}
        if file_ref is not None:
            fields = {
                "file": section_source(
                    workspace,
                    file_ref,
                    client=client,
                    instance_id=instance_id,
                    at=at_oid,
                    cursor=cursor,
                    allow_multiple=True,
                ),
            }
        elif section_parts is not None:
            src_path, heading = section_parts
            fields = {
                "file": section_source(
                    workspace,
                    src_path,
                    client=client,
                    instance_id=instance_id,
                    at=at_oid,
                    cursor=cursor,
                ),
                "section": heading,
            }
        try:
            req = BacklinksRequest(
                **fields,
                limit=limit,
                cursor=cursor,
                at=at_oid,
                surface="cli",
                full_ids=full_ids_requested(),
            )
        except ValidationError as exc:
            raise click.UsageError(str(exc)) from None
        raw = client.backlinks(instance_id, request=req)
        observed = observe_drift(raw, workspace, client=client, instance_id=instance_id)
        page_source_ids: set[str] = {link.file for link in observed.links if link.file}
        if file_ref is not None or section_parts is not None:
            target_head = observed.target.partition("#")[0]
            if target_head:
                page_source_ids.add(target_head)
        paths = _display_file_paths_for_ids(
            workspace,
            sorted(page_source_ids),
            client=client,
            instance_id=instance_id,
            at=observed.coordinate.git_oid,
        )
        return observed, paths

    result, file_paths = _server_call(_run_backlinks, command_name="cruxible backlinks")
    if output_json:
        _emit_json(result.model_dump(mode="json", exclude_none=True))
        return
    from cruxible_client.contracts.get_text import backlink_line, file_ref_shown

    click.echo(
        f"backlinks of {file_ref_shown(result.target, file_paths)} "
        f"(generation {result.coordinate.generation}, "
        f"{result.coordinate.git_oid}): {len(result.links)}"
    )
    for link in result.links:
        click.echo("  " + backlink_line(link, file_paths=file_paths))
    if result.next_cursor is not None:
        click.echo(f"next: cruxible backlinks ... --cursor {result.next_cursor}")


# -- sql ----------------------------------------------------------------------

_SQL_CELL_WIDTH = 60
_SQL_MAX_PAD_WIDTH = 48
_SQLITE_INT64_MIN = -(1 << 63)
_SQLITE_INT64_MAX = (1 << 63) - 1
_SQL_INT64_REPAIR = (
    "Pass an integer within [-9223372036854775808, 9223372036854775807], "
    "or quote it as a string (for example `--param '\"9223372036854775808\"'`)."
)
_SQL_WHOLE_COLUMNS = frozenset(
    {
        "subject_id",
        "subject_kind",
        "ref",
        "identity",
        "claim_identity",
        "predicate",
        "object_ref",
        "path",
        "artifact_digest",
        "capture_digest",
    }
)


def _is_json_int_literal(text: str) -> bool:
    """Return True when ``text`` matches RFC 8259 JSON integer syntax."""
    if not text:
        return False
    digits = text[1:] if text[0] == "-" else text
    if not digits or not digits.isascii() or not digits.isdigit():
        return False
    return digits == "0" or digits[0] != "0"


def _sql_param_value(raw: str) -> str | int | float | bool | None:
    """Parse one CLI ``--param`` scalar value for read-only SQL binding.

    JSON scalar literals (integers within SQLite's signed 64-bit range, finite
    floats, booleans, null, or double-quoted strings) decode to typed SQLite
    bindings; any other text binds verbatim as a string (e.g.
    ``--param waiver.status`` -> ``"waiver.status"``). Pass a JSON-quoted
    string like ``--param '"true"'`` or ``--param '"42"'`` to force a string
    binding when the text would otherwise parse as a boolean, number, or null.
    """
    stripped = raw.strip()
    if _is_json_int_literal(stripped):
        digits = stripped[1:] if stripped[0] == "-" else stripped
        if len(digits) > 19:
            preview = f"{stripped[:24]}... ({len(digits)} digits)" if len(stripped) > 32 else raw
            raise ValueError(
                f"--param {preview!r} is outside SQLite's signed 64-bit integer range "
                f"[{_SQLITE_INT64_MIN}, {_SQLITE_INT64_MAX}]."
            )
    try:
        decoded = json.loads(raw)
    except ValueError:
        return raw
    if isinstance(decoded, int) and not isinstance(decoded, bool):
        if not (_SQLITE_INT64_MIN <= decoded <= _SQLITE_INT64_MAX):
            raise ValueError(
                f"--param {raw!r} is outside SQLite's signed 64-bit integer range "
                f"[{_SQLITE_INT64_MIN}, {_SQLITE_INT64_MAX}]."
            )
        return decoded
    if decoded is None or isinstance(decoded, str | bool):
        return decoded
    if isinstance(decoded, float) and math.isfinite(decoded):
        return decoded
    return raw


def _sql_cell_text(
    value: object,
    *,
    max_width: int | None,
    sanitize: Callable[[str], str],
) -> str:
    if value is None:
        text = "null"
    elif isinstance(value, bool):
        text = "true" if value else "false"
    elif isinstance(value, int | float):
        text = str(value)
    else:
        collapsed = " ".join(str(value).replace("\r", " ").replace("\n", " ").split("\t"))
        text = sanitize(collapsed)
    if max_width is not None and len(text) > max_width:
        return text[: max_width - 3] + "..."
    return text


def _render_sql_table(result: contracts.SqlReadResponse, *, truncate: bool = True) -> str:
    """Render a ``SqlReadResponse`` as an aligned plain-text table plus summary."""
    from cruxible_client._error_base import printable

    columns = list(result.columns)
    rows = list(result.rows)
    lines: list[str] = []
    if columns:
        cells = [
            [
                _sql_cell_text(
                    row.get(col),
                    max_width=(
                        None if not truncate or col in _SQL_WHOLE_COLUMNS else _SQL_CELL_WIDTH
                    ),
                    sanitize=printable,
                )
                for col in columns
            ]
            for row in rows
        ]
        # Cap alignment padding width independently of content truncation (for
        # both headers and cells) so one wide column alias or untruncated value
        # never multiplies whitespace across all other rows.
        widths = [
            min(_SQL_MAX_PAD_WIDTH, max([len(col), *(len(line[idx]) for line in cells)]))
            for idx, col in enumerate(columns)
        ]
        last_col = len(columns) - 1
        lines.append(
            "  ".join(
                col if i == last_col else col.ljust(widths[i]) for i, col in enumerate(columns)
            ).rstrip()
        )
        lines.extend(
            "  ".join(
                val if i == last_col else val.ljust(widths[i]) for i, val in enumerate(line)
            ).rstrip()
            for line in cells
        )
    if not rows:
        lines.append("(no rows)")
    coord = result.coordinate.git_oid
    shown_coord = coord if full_ids_requested() else coord[:12]
    plural = "" if result.row_count == 1 else "s"
    trunc = " (truncated; pass --limit N or narrow with WHERE)" if result.truncated else ""
    lines.append(f"{result.row_count} row{plural} at {shown_coord}{trunc}")
    for notice in result.notices:
        lines.append(f"note: {printable(notice)}")
    return "\n".join(lines)


@click.command("sql")
@click.argument("query", required=False, default=None)
@click.option(
    "-f",
    "--file",
    "query_file",
    type=PayloadFile(),
    default=None,
    help="Read SQL from FILE (or - for stdin) instead of positional QUERY.",
)
@click.option(
    "--param",
    "raw_params",
    multiple=True,
    help=(
        "Positional parameter bound to '?' (repeatable). JSON scalar literals "
        "(signed 64-bit integers, finite numbers, true, false, null, or quoted "
        "strings) bind as typed values; other text binds as strings. Quote a "
        "value as JSON to force string binding (for example --param '\"true\"' "
        "or --param '\"42\"')."
    ),
)
@click.option(
    "--limit",
    type=int,
    default=contracts.SQL_DEFAULT_LIMIT,
    show_default=True,
    help=f"Maximum rows to return (1..{contracts.SQL_MAX_LIMIT}).",
)
@click.option(
    "--at",
    "at_oid",
    default=None,
    help=(
        "Read at this accepted git oid (or a unique 12+ hex prefix), or a generation "
        "number (all digits, 11 or fewer, is always a generation)."
    ),
)
@click.option(
    "--timeout-ms",
    "timeout_ms",
    type=int,
    default=contracts.SQL_DEFAULT_TIMEOUT_MS,
    show_default=True,
    help=f"Maximum query execution time in milliseconds (50..{contracts.SQL_MAX_TIMEOUT_MS}).",
)
@click.option(
    "--no-truncate",
    "no_truncate",
    is_flag=True,
    help="Show every cell whole in text output.",
)
@full_ids_option
@json_option
@handle_errors
def sql(
    query: str | None,
    query_file: str | None,
    raw_params: tuple[str, ...],
    limit: int,
    at_oid: str | None,
    timeout_ms: int,
    no_truncate: bool,
    output_json: bool,
) -> None:
    """Run one bounded read-only SQL query over logical ledger views.

    Exploratory inspection over raw logical views (``claims``, ``subjects``,
    ``claim_types``, ``subject_kinds``, ``pins``, ``sources``,
    ``capture_contracts``, ``citations``, and per-kind ``v_<kind>`` views).
    Shares the exact CTE-safe read-only authorizer, row/byte bounds, and
    historical ``--at`` resolution of SDK ``cx.sql(...)`` and MCP
    ``cruxible_sql``. Pass ``-`` as QUERY or ``--file PATH`` to read SQL from
    stdin or a file.
    """
    from pydantic import ValidationError

    from cruxible_client.contracts.sql_read import SqlReadRequest
    from cruxible_client.errors import CoreError as ClientCoreError

    if query is not None and query_file is not None:
        if output_json:
            _emit_json_refusal(
                code="cruxible.sql.invalid",
                message="pass QUERY or --file, not both.",
                repair=(
                    "Pass either a positional SQL string or --file PATH "
                    '(example: cruxible sql "SELECT 1").'
                ),
            )
        raise click.UsageError("pass QUERY or --file, not both")
    if query is None and query_file is None:
        if output_json:
            _emit_json_refusal(
                code="cruxible.sql.invalid",
                message="a SQL QUERY argument or --file PATH is required.",
                repair=(
                    "Pass a single read-only SELECT query "
                    '(example: cruxible sql "SELECT * FROM subjects LIMIT 10").'
                ),
            )
        raise click.UsageError(
            "provide a SQL QUERY argument or --file PATH "
            '(example: cruxible sql "SELECT * FROM subjects LIMIT 10")'
        )
    try:
        if query_file is not None:
            sql_text = _read_payload_text(query_file)
        elif query == "-":
            sql_text = _read_payload_text("-")
        else:
            assert query is not None
            sql_text = query
    except click.ClickException as exc:
        if output_json:
            _emit_json_refusal(
                code="cruxible.sql.invalid",
                message=exc.format_message(),
                repair="Pass a readable UTF-8 SQL file or inline query string.",
            )
        raise

    try:
        params = tuple(_sql_param_value(raw) for raw in raw_params)
    except ValueError as exc:
        message = str(exc)
        if output_json:
            _emit_json_refusal(
                code="cruxible.sql.invalid",
                message=message,
                repair=_SQL_INT64_REPAIR,
            )
        click.echo(f"Error: cruxible.sql.invalid: {message}", err=True)
        click.echo(f"Repair: {_SQL_INT64_REPAIR}", err=True)
        raise SystemExit(1) from None

    try:
        if not sql_text.strip():
            raise ValueError("sql: SQL query must be a non-empty single SELECT statement")
        request = SqlReadRequest(
            sql=sql_text,
            params=params,
            limit=limit,
            at=at_oid,
            timeout_ms=timeout_ms,
        )
    except (ValidationError, ValueError) as exc:
        errors = _model_field_errors(exc) if isinstance(exc, ValidationError) else [str(exc)]
        summary = "; ".join(errors)
        repair = (
            f"Pass a single SELECT statement (1..{contracts.SQL_MAX_QUERY_CHARS} chars), "
            f"at most {contracts.SQL_MAX_PARAMS} --param values, "
            f"--limit 1..{contracts.SQL_MAX_LIMIT}, and "
            f"--timeout-ms 50..{contracts.SQL_MAX_TIMEOUT_MS}."
        )
        if output_json:
            _emit_json_refusal(
                code="cruxible.sql.invalid",
                message=summary,
                repair=repair,
                errors=errors,
            )
        raise click.UsageError(f"{summary}\nRepair: {repair}") from None

    try:
        result = _server_call(
            lambda client, instance_id: client.sql(instance_id, request=request),
            command_name="cruxible sql",
        )
    except ClientCoreError as exc:
        if output_json:
            _emit_json_refusal_error(exc, default_code="cruxible.sql.refused")
        raise

    if output_json:
        _emit_json(result.model_dump(mode="json"), category="sql", slug="sql")
        return
    click.echo(_render_sql_table(result, truncate=not no_truncate))


@click.group("lease")
def lease_group() -> None:
    """Reserve, renew, release, or configure work-queue leases for ``cruxible next``."""


@lease_group.command("claim")
@click.argument("item_id")
@click.option(
    "--ttl",
    "ttl_seconds",
    type=int,
    default=None,
    help="Lease duration in seconds (bounded by instance work-lease policy).",
)
@json_option
@handle_errors
def lease_claim(
    item_id: str,
    ttl_seconds: int | None,
    output_json: bool,
) -> None:
    """Claim one ``next`` work item for this principal with a server-time TTL."""

    result = _server_call(
        lambda client, instance_id: client.next_claim(
            instance_id,
            item_id,
            ttl_seconds=ttl_seconds,
        ),
        command_name="cruxible lease claim",
    )
    if output_json:
        _emit_json(result.model_dump(mode="json"))
        return
    lease = result.lease
    if lease is not None:
        token_part = f" (token: {result.lease_token})" if result.lease_token else ""
        click.echo(
            f"Claimed {result.item_id} as {lease.principal_id} until {lease.expires_at}{token_part}"
        )
    else:
        click.echo(f"Claimed {result.item_id}")


@lease_group.command("renew")
@click.argument("item_id")
@click.option(
    "--ttl",
    "ttl_seconds",
    type=int,
    default=None,
    help="Extended lease duration in seconds.",
)
@click.option(
    "--token",
    "lease_token",
    default=None,
    help="Opaque lease token returned when claiming this item.",
)
@json_option
@handle_errors
def lease_renew(
    item_id: str,
    ttl_seconds: int | None,
    lease_token: str | None,
    output_json: bool,
) -> None:
    """Extend an active ``next`` work lease held by this principal."""

    result = _server_call(
        lambda client, instance_id: client.next_renew(
            instance_id,
            item_id,
            ttl_seconds=ttl_seconds,
            lease_token=lease_token,
        ),
        command_name="cruxible lease renew",
    )
    if output_json:
        _emit_json(result.model_dump(mode="json"))
        return
    lease = result.lease
    if lease is not None:
        click.echo(f"Renewed {result.item_id} as {lease.principal_id} until {lease.expires_at}")
    else:
        click.echo(f"Renewed {result.item_id}")


@lease_group.command("release")
@click.argument("item_id")
@click.option(
    "--token",
    "lease_token",
    default=None,
    help="Opaque lease token returned when claiming this item.",
)
@click.option(
    "--force",
    is_flag=True,
    default=False,
    help="Force-release another principal's lease (requires ADMIN).",
)
@json_option
@handle_errors
def lease_release(
    item_id: str,
    lease_token: str | None,
    force: bool,
    output_json: bool,
) -> None:
    """Release an active ``next`` work lease."""

    result = _server_call(
        lambda client, instance_id: client.next_release(
            instance_id,
            item_id,
            lease_token=lease_token,
            force=force,
        ),
        command_name="cruxible lease release",
    )
    if output_json:
        _emit_json(result.model_dump(mode="json"))
        return
    click.echo(f"Released {result.item_id}")


@lease_group.command("policy")
@click.option(
    "--default-ttl",
    "default_ttl_seconds",
    type=int,
    default=None,
    help="Set default lease TTL in seconds (requires ADMIN).",
)
@click.option(
    "--max-ttl",
    "max_ttl_seconds",
    type=int,
    default=None,
    help="Set maximum lease TTL in seconds (requires ADMIN).",
)
@json_option
@handle_errors
def lease_policy(
    default_ttl_seconds: int | None,
    max_ttl_seconds: int | None,
    output_json: bool,
) -> None:
    """Read or update this instance's server-time work-lease TTL policy (requires ADMIN)."""

    if default_ttl_seconds is None and max_ttl_seconds is None:
        policy = _server_call(
            lambda client, instance_id: client.get_work_lease_policy(instance_id),
            command_name="cruxible lease policy",
        )
    else:
        from pydantic import ValidationError

        from cruxible_client.contracts.types import WorkLeasePolicy

        def _update_policy(client: CruxibleClient, instance_id: str) -> WorkLeasePolicy:
            if default_ttl_seconds is None or max_ttl_seconds is None:
                current = client.get_work_lease_policy(instance_id)
                resolved_default = (
                    current.default_ttl_seconds
                    if default_ttl_seconds is None
                    else default_ttl_seconds
                )
                resolved_max = (
                    current.max_ttl_seconds if max_ttl_seconds is None else max_ttl_seconds
                )
            else:
                resolved_default = default_ttl_seconds
                resolved_max = max_ttl_seconds
            try:
                desired = WorkLeasePolicy(
                    default_ttl_seconds=resolved_default,
                    max_ttl_seconds=resolved_max,
                )
            except ValidationError as exc:
                raise click.UsageError("; ".join(_model_field_errors(exc))) from None
            return client.set_work_lease_policy(instance_id, desired)

        policy = _server_call(_update_policy, command_name="cruxible lease policy")

    if output_json:
        _emit_json(policy.model_dump(mode="json"))
        return
    click.echo(
        f"Work lease policy: default_ttl={policy.default_ttl_seconds}s, "
        f"max_ttl={policy.max_ttl_seconds}s"
    )


__all__ = [
    "backlinks",
    "get_by_ref",
    "lease_claim",
    "lease_group",
    "lease_policy",
    "lease_release",
    "lease_renew",
    "next_work",
    "orient",
    "query_group",
    "since",
    "sql",
]
