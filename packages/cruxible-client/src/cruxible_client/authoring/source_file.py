"""Governed SourceRegistration operations, `.cruxible/files.yaml` view, and root aliases.

The ledger (`sources/<source_id>.json`) is the sole authority for governed sources
(`workspace`, `remote`, `snapshot`). `.cruxible/files.yaml` is an optional declarative
Git-tracked view managed by `cruxible source export|plan|apply` (mirroring
`.cruxible/vocabulary.yaml`). Legacy `catalog_kind: portable` `.cruxible/files.yaml`
catalogs are accepted directly by `plan` and `apply` for one-command migration
(`cruxible source apply`).

Machine-local root aliases live in gitignored `.cruxible/files.local.yaml`:

```yaml
root_aliases:
  partner-repo: /abs/path/to/partner-repo
```
"""

from __future__ import annotations

import hashlib
import os
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path, PurePosixPath
from tempfile import NamedTemporaryFile
from typing import TYPE_CHECKING, Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from cruxible_client._error_base import CoreError
from cruxible_client._safe_files import read_regular_file
from cruxible_client.authoring.files import catalog_step, media_type_for
from cruxible_client.authoring.floor_apply import write_workspace_file
from cruxible_client.contracts.authoring.inputs import SourceInput
from cruxible_client.contracts.authoring.models import SourceAuthoringPayload
from cruxible_client.contracts.authoring_landing import AuthoringLanding, landing_from_write_outcome
from cruxible_client.contracts.documents import DocumentLink
from cruxible_client.contracts.file_catalog import (
    FileCatalog,
    FileCatalogEntry,
    ProcedureProjectionCatalogEntry,
)
from cruxible_client.contracts.projection import AcceptedCoordinate
from cruxible_client.contracts.sources import (
    SNAPSHOT_SOURCE_MAX_BYTES,
    RemoteSourceSpec,
    SnapshotSourceSpec,
    SourceClass,
    SourceFormatError,
    SourceListResponse,
    SourceRegistration,
    SourceSpec,
    WorkspaceSourceSpec,
    default_snapshot_source_id,
    default_workspace_source_id,
    source_digest,
    source_path,
)
from cruxible_client.contracts.workspace_layout import (
    WORKSPACE_DIRECTORY,
    ensure_workspace_directory,
    workspace_path,
)
from cruxible_client.contracts.write import (
    WriteAccept,
    WriteOutcome,
    WriteRequest,
    WriteSourceRegistration,
    write_accept,
)

if TYPE_CHECKING:  # pragma: no cover - typing only
    from cruxible_client.authoring.sdk import Cruxible
    from cruxible_client.contracts.get_reads import GetCoordinate
    from cruxible_client.contracts.operational_reads import SourceCaptureLandings
    from cruxible_client.transport.http import CruxibleClient

SOURCES_FILE_FORMAT = "cruxible-sources-v1"
SOURCES_FILE_PATH = f"{WORKSPACE_DIRECTORY}/files.yaml"
SOURCES_LOCAL_FILE_PATH = f"{WORKSPACE_DIRECTORY}/files.local.yaml"

_EXPORT_HEADER = (
    "# Cruxible governed sources: workspace files, remote sources, and CAS snapshots.",
    "# Written by `cruxible source export`. Edit it, then `cruxible source plan`",
    "# and `cruxible source apply`. A source left out is untouched; only",
    "# `retired: true` retires.",
)


class SourceFileError(CoreError):
    """Typed refusal for `.cruxible/files.yaml` or `cruxible source` client operations."""

    def __init__(self, code: str, message: str, *, repair_line: str | None = None) -> None:
        self.error_code = code
        self.repair_line = repair_line
        full = f"{code}: {message}" + (f"; repair: {repair_line}" if repair_line else "")
        super().__init__(full)


class _StrictSourceModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class SourceFileEntry(_StrictSourceModel):
    """One declarative source entry parsed from `.cruxible/files.yaml`."""

    source_id: str
    spec: SourceSpec | None = None
    media_type: str | None = None
    document_id: str | None = None
    document_kind: str | None = None
    title: str | None = None
    governance_scope: tuple[str, ...] | None = None
    compiler_profile: Literal["document-v1"] | None = None
    required_tier: Literal["governed_write", "graph_write", "admin"] | None = None
    public_uri: str | None = None
    links: tuple[DocumentLink, ...] = ()
    retired: bool = False

    @property
    def has_document_declaration(self) -> bool:
        """Whether this entry carries full local Document compilation metadata."""

        return (
            self.document_id is not None
            and self.document_kind is not None
            and self.title is not None
            and self.media_type is not None
            and self.governance_scope is not None
        )


class ParsedSourceFile(_StrictSourceModel):
    """Full parsed `.cruxible/files.yaml`, preserving Document metadata and projections."""

    entries: dict[str, SourceFileEntry]
    procedure_projections: tuple[ProcedureProjectionCatalogEntry, ...] = ()
    legacy_format: bool = False
    based_on_git_oid: str | None = None


class SourcePlanEntry(_StrictSourceModel):
    """One planned change between `.cruxible/files.yaml` and accepted ledger sources."""

    action: Literal["add", "replace", "retire", "unchanged", "left_as_is"]
    source_id: str
    source_class: SourceClass | None = None
    summary: str
    expected_predecessor_digest: str | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class SourcePlan(_StrictSourceModel):
    """Diff between `.cruxible/files.yaml` and the daemon's governed sources."""

    coordinate: AcceptedCoordinate
    path: str
    legacy_format: bool = False
    entries: tuple[SourcePlanEntry, ...] = ()

    @property
    def actionable(self) -> tuple[SourcePlanEntry, ...]:
        return tuple(e for e in self.entries if e.action in ("add", "replace", "retire"))

    def __str__(self) -> str:
        lines: list[str] = []
        if self.legacy_format:
            lines.append(
                f"Legacy catalog {self.path} (run `cruxible source apply` to import into ledger):"
            )
        else:
            lines.append(f"Source plan for {self.path}:")
        counts = {
            kind: sum(1 for e in self.entries if e.action == kind)
            for kind in ("add", "replace", "retire", "unchanged", "left_as_is")
        }
        for entry in self.actionable:
            lines.append(f"  {entry.action:7s} {entry.source_id}  ({entry.summary})")
        if not self.actionable:
            lines.append("  No changes (all declared sources match accepted state).")
        lines.append(
            f"Summary: {counts['add']} add, {counts['replace']} replace, "
            f"{counts['retire']} retire, {counts['unchanged']} unchanged, "
            f"{counts['left_as_is']} left as is."
        )
        return "\n".join(lines)


class SourceExportResult(_StrictSourceModel):
    """Outcome of `cruxible source export`."""

    coordinate: AcceptedCoordinate
    path: str
    sources: int
    written: bool = True

    def __str__(self) -> str:
        return f"Exported {self.sources} governed source(s) to {self.path}"


class SourceApplyResult(_StrictSourceModel):
    """Outcome of `cruxible source apply`."""

    status: Literal["unchanged", "landed", "proposed", "would_land", "refused"]
    plan: SourcePlan
    outcome: AuthoringLanding | None = None
    diagnostics: tuple[str, ...] = ()
    next: str | None = None

    def __str__(self) -> str:
        if self.status == "unchanged":
            return f"No changes to apply from {self.plan.path}."
        if self.status == "would_land":
            return f"Dry run OK: {len(self.plan.actionable)} source change(s) ready to apply."
        if self.status == "refused":
            detail = "; ".join(self.diagnostics) or "preflight refused"
            return f"Source apply refused: {detail}"
        if self.status == "landed":
            suffix = f"\nnext: {self.next}" if self.next else ""
            return (
                f"Applied {len(self.plan.actionable)} source change(s) from {self.plan.path}."
                f"{suffix}"
            )
        return (
            f"Proposed {len(self.plan.actionable)} source change(s) from {self.plan.path} "
            "(awaiting approval)."
        )


class SourceMutationResult(_StrictSourceModel):
    """Outcome of `cruxible source ingest`, `add`, or `remove`."""

    status: Literal["landed", "proposed", "would_land", "refused"]
    source_id: str
    source_class: SourceClass | None = None
    body_digest: str | None = None
    byte_length: int | None = None
    outcome: AuthoringLanding | None = None
    diagnostics: tuple[str, ...] = ()
    coordinate: AcceptedCoordinate | None = None

    def __str__(self) -> str:
        if self.status == "refused":
            detail = "; ".join(self.diagnostics) or "preflight refused"
            return f"Refused Source:{self.source_id}: {detail}"
        if self.status == "would_land":
            return f"Dry run OK for Source:{self.source_id}."
        extra = ""
        if self.body_digest is not None and self.byte_length is not None:
            extra = f" ({self.body_digest[:19]}..., {self.byte_length} bytes)"
        verb = "Accepted" if self.status == "landed" else "Proposed"
        return f"{verb} Source:{self.source_id}{extra}"


class SourceBatchMutationResult(_StrictSourceModel):
    """Outcome of multi-path `cruxible source add PATH [PATH ...]`."""

    status: Literal["landed", "unchanged", "proposed", "would_land", "refused"]
    source_ids: tuple[str, ...]
    source_class: SourceClass = "workspace"
    outcome: WriteOutcome | None = None
    diagnostics: tuple[str, ...] = ()
    coordinate: AcceptedCoordinate | None = None

    def __str__(self) -> str:
        if self.status == "refused":
            detail = "; ".join(self.diagnostics) or "preflight refused"
            return f"Refused {len(self.source_ids)} source(s): {detail}"
        if self.status == "unchanged":
            return f"Unchanged ({len(self.source_ids)} source(s) already registered): " + ", ".join(
                self.source_ids
            )
        if self.status == "would_land":
            return f"Dry run OK for {len(self.source_ids)} source(s): " + ", ".join(self.source_ids)
        verb = "Accepted" if self.status == "landed" else "Proposed"
        return f"{verb} {len(self.source_ids)} source(s): " + ", ".join(self.source_ids)


# -- local root aliases (.cruxible/files.local.yaml) ---------------------------------


def load_local_root_aliases(workspace: Path) -> dict[str, Path]:
    """Read machine-local `root_aliases` from gitignored `.cruxible/files.local.yaml`.

    Always includes `"default": workspace.resolve()`. Compatible with legacy
    `catalog_kind: local` files (which have no `root_aliases` mapping and return
    only `{"default": root}`).
    """

    root = workspace.expanduser().resolve()
    aliases: dict[str, Path] = {"default": root}
    local_path = workspace_path(root, "files.local.yaml")
    if not local_path.is_file():
        return aliases
    try:
        loaded = yaml.safe_load(read_regular_file(local_path))
    except (OSError, ValueError, yaml.YAMLError):
        return aliases
    if not isinstance(loaded, Mapping):
        return aliases
    raw_aliases = loaded.get("root_aliases")
    if not isinstance(raw_aliases, Mapping):
        return aliases
    for name, value in raw_aliases.items():
        if not isinstance(name, str) or not name or name == "default" or not isinstance(value, str):
            continue
        candidate = Path(value).expanduser()
        resolved = (candidate if candidate.is_absolute() else root / candidate).resolve()
        aliases[name] = resolved
    return aliases


def local_observed_roots(workspace: Path) -> tuple[str, ...]:
    """Sorted unique root names currently mapped to existing directories on this host."""

    aliases = load_local_root_aliases(workspace)
    present = [name for name, directory in aliases.items() if directory.is_dir()]
    return tuple(sorted(set(present), key=lambda item: item.encode("utf-8")))


_FORBIDDEN_RESOLVED_COMPONENTS = frozenset({".git", ".cruxible"})


def read_bounded_snapshot_file(path: Path, *, max_bytes: int = SNAPSHOT_SOURCE_MAX_BYTES) -> bytes:
    """Read a regular local file up to ``max_bytes`` without loading unbounded files into RAM.

    Raises ``SourceFileError`` for missing/non-regular/empty/oversized files.
    """

    import stat as stat_mod

    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise SourceFileError(
            "cruxible.snapshot.file_missing",
            f"Cannot open {path}: {exc.strerror or exc}.",
            repair_line="Pass the path to an existing regular file.",
        ) from exc
    try:
        st = os.fstat(fd)
        if not stat_mod.S_ISREG(st.st_mode):
            raise SourceFileError(
                "cruxible.snapshot.file_missing",
                f"{path} is not a regular file.",
                repair_line="Pass the path to an existing regular file.",
            )
        if st.st_size == 0:
            raise SourceFileError(
                "cruxible.snapshot.empty",
                f"{path} is empty; snapshots must hold at least one byte.",
                repair_line="Snapshot a nonempty file.",
            )
        if st.st_size > max_bytes:
            raise SourceFileError(
                "cruxible.snapshot.too_large",
                f"{path} holds {st.st_size} bytes, exceeding the {max_bytes}-byte limit.",
                repair_line=f"Keep snapshots at or under {max_bytes} bytes.",
            )
        chunks: list[bytes] = []
        total = 0
        limit = max_bytes + 1
        while total < limit:
            chunk = os.read(fd, min(65536, limit - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
    finally:
        os.close(fd)
    content = b"".join(chunks)
    if not content:
        raise SourceFileError(
            "cruxible.snapshot.empty",
            f"{path} is empty; snapshots must hold at least one byte.",
            repair_line="Snapshot a nonempty file.",
        )
    if len(content) > max_bytes:
        raise SourceFileError(
            "cruxible.snapshot.too_large",
            f"{path} exceeds the {max_bytes}-byte limit.",
            repair_line=f"Keep snapshots at or under {max_bytes} bytes.",
        )
    return content


def resolve_workspace_source_path(
    workspace: Path,
    *,
    root: str,
    path: str,
    aliases: Mapping[str, Path] | None = None,
) -> Path | None:
    """Resolve a governed workspace Source's `(root, path)` on this machine, or None if unmapped."""

    from cruxible_client.contracts.sources import validate_workspace_relative_path

    try:
        validated = validate_workspace_relative_path(path)
    except ValueError:
        return None
    resolved_aliases = dict(aliases) if aliases is not None else load_local_root_aliases(workspace)
    base = resolved_aliases.get(root)
    if base is None:
        return None
    base_resolved = base.expanduser().resolve()
    candidate = (base_resolved / PurePosixPath(validated)).resolve()
    if not candidate.is_relative_to(base_resolved):
        return None
    rel_resolved = candidate.relative_to(base_resolved)
    if any(part.casefold() in _FORBIDDEN_RESOLVED_COMPONENTS for part in rel_resolved.parts):
        return None
    return candidate


# -- reading governed sources ---------------------------------------------------------


def read_governed_sources(
    client: Any,
    instance_id: str,
    *,
    source_class: SourceClass | None = None,
    include_retired: bool = False,
    cited_only: bool = False,
    at: str | None = None,
    need_coordinate: bool = True,
    unregistered_out: set[str] | None = None,
    unregistered_supported_out: list[bool] | None = None,
    citation_digests_out: dict[str, str] | None = None,
    citation_digests_supported_out: list[bool] | None = None,
    initial_page: Any = None,
) -> tuple[AcceptedCoordinate, dict[str, SourceRegistration]]:
    """Page all governed SourceRegistrations from the daemon at one consistent coordinate."""

    coordinate: AcceptedCoordinate | None = None
    pinned_at = at
    if need_coordinate and hasattr(client, "head"):
        head = client.head(instance_id, at=at)
        coordinate = AcceptedCoordinate.model_validate(head.coordinate.model_dump(mode="json"))
        pinned_at = coordinate.git_oid
    sources: dict[str, SourceRegistration] = {}
    after: str | None = None
    first_page = True
    wants_unregistered = cited_only and (
        unregistered_out is not None or unregistered_supported_out is not None
    )
    wants_digests = cited_only and (
        citation_digests_out is not None or citation_digests_supported_out is not None
    )
    supports_unregistered_kw = False
    supports_digests_kw = False
    if wants_unregistered or wants_digests:
        import inspect

        sig_params: Mapping[str, inspect.Parameter] = {}
        try:
            sig_params = inspect.signature(client.list_sources).parameters
        except (TypeError, ValueError):
            sig_params = {}
        has_var_kw = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in sig_params.values())
        supports_unregistered_kw = "include_unregistered_cited" in sig_params or has_var_kw
        supports_digests_kw = "include_citation_digests" in sig_params or has_var_kw
    pending_first = initial_page
    all_pages_supported_digests = wants_digests
    while True:
        if pending_first is not None:
            page = pending_first
            pending_first = None
        else:
            list_kwargs: dict[str, Any] = {
                "source_class": source_class,
                "include_retired": include_retired,
                "after": after,
                "limit": 200,
                "at": pinned_at,
            }
            if cited_only:
                list_kwargs["cited_only"] = True
            if wants_unregistered and supports_unregistered_kw:
                list_kwargs["include_unregistered_cited"] = True
            if wants_digests and supports_digests_kw:
                list_kwargs["include_citation_digests"] = True
            page = client.list_sources(instance_id, **list_kwargs)
        page_oid = getattr(page, "git_oid", None)
        if pinned_at is None:
            if isinstance(page_oid, str) and page_oid:
                pinned_at = page_oid
        elif page_oid != pinned_at:
            raise SourceFileError(
                "cruxible.source_file.coordinate_skew",
                f"Governed source listing shifted coordinate from {pinned_at} to {page_oid!r}.",
            )
        if coordinate is None:
            coordinate = AcceptedCoordinate(
                git_oid=page_oid if isinstance(page_oid, str) and page_oid else "0" * 40,
                semantic_root="sha256:" + "0" * 64,
                generation_root="sha256:" + "0" * 64,
                compiler_digest="sha256:" + "0" * 64,
            )
        extra_unregistered = getattr(page, "unregistered_cited_ids", None)
        extra_digests = getattr(page, "citation_source_digests", None)
        if first_page and unregistered_supported_out is not None:
            unregistered_supported_out.append(extra_unregistered is not None)
        if wants_digests:
            if isinstance(extra_digests, Mapping):
                if citation_digests_out is not None:
                    for sid, dig in extra_digests.items():
                        if isinstance(sid, str) and isinstance(dig, str):
                            citation_digests_out[sid] = dig
            else:
                all_pages_supported_digests = False
        first_page = False
        if unregistered_out is not None and extra_unregistered:
            unregistered_out.update(
                str(item) for item in extra_unregistered if isinstance(item, str)
            )
        for item in page.items:
            reg = SourceRegistration.model_validate(item.source.model_dump(mode="json"))
            sources[reg.source_id] = reg
        if page.next_cursor is None:
            break
        after = page.next_cursor
    if citation_digests_supported_out is not None:
        citation_digests_supported_out.append(all_pages_supported_digests)
    if not all_pages_supported_digests and citation_digests_out is not None:
        citation_digests_out.clear()
    assert coordinate is not None
    return coordinate, sources


def load_local_workspace_sources(
    workspace: Path,
    *,
    legacy_only: bool = False,
) -> dict[str, tuple[str, Path]]:
    """Map `source_id -> (display_path, local_path)` from local workspace files (no daemon calls).

    Reads (in priority order):
    1. `.cruxible/floor/sources/LEDGER` (`workspace:<root>:<path>` + `files.local.yaml`)
    2. `.cruxible/files.yaml` (both `cruxible-sources-v1` and legacy `catalog_kind: portable`)

    When ``legacy_only=True``, skips floor ledger mirrors and modern ``cruxible-sources-v1``
    exports so historical/pinned daemon reads never leak later-registered governed sources.
    """

    from cruxible_client.authoring._floor_ledger import read_floor_ledger_workspace_sources

    root = workspace.expanduser().resolve()
    aliases = load_local_root_aliases(root)
    resolved: dict[str, tuple[str, Path]] = (
        {} if legacy_only else read_floor_ledger_workspace_sources(root, aliases)
    )

    files_yaml = _default_sources_file_path(root)
    if files_yaml.is_file():
        try:
            entries, is_legacy = load_source_file(files_yaml)
        except SourceFileError:
            entries, is_legacy = {}, False
        if legacy_only and not is_legacy:
            entries = {}
        for sid, entry in entries.items():
            if sid in resolved or entry.retired or not isinstance(entry.spec, WorkspaceSourceSpec):
                continue
            local_p = resolve_workspace_source_path(
                root, root=entry.spec.root, path=entry.spec.path, aliases=aliases
            )
            if local_p is not None:
                display = (
                    local_p.relative_to(root).as_posix()
                    if local_p.is_relative_to(root)
                    else str(local_p)
                )
                resolved[sid] = (display, local_p)

    return resolved


def _assert_source_page_at(page: Any, at_arg: str | None) -> None:
    if at_arg is None:
        return
    page_oid = getattr(page, "git_oid", None)
    if not isinstance(page_oid, str) or not page_oid:
        return
    matches = page_oid == at_arg if len(at_arg) == 40 else page_oid.startswith(at_arg)
    if not matches:
        raise SourceFileError(
            "cruxible.source_file.coordinate_skew",
            f"Governed source listing shifted coordinate from {at_arg} to {page_oid!r}.",
        )


def resolve_workspace_sources_with_known(
    workspace: Path,
    *,
    client: Any = None,
    instance_id: str | None = None,
    at: Any = None,
) -> tuple[dict[str, tuple[str, Path]], frozenset[str]]:
    """Map `source_id -> (display_path, local_path)` plus all ledger-known source_ids.

    When ``client`` and ``instance_id`` are supplied (and expose ``list_sources``),
    accepted ledger sources (live and retired across all classes) are authoritative:
    retired or replaced source_ids never fall back to stale local `.cruxible/files.yaml`
    or floor mirrors. Local files only supply entries not yet in the ledger. When
    ``at`` is specified, only genuine legacy catalogs may fill in local entries so
    live-head exports never leak into historical reads.
    """

    root = workspace.expanduser().resolve()
    aliases = load_local_root_aliases(root)
    result: dict[str, tuple[str, Path]] = {}
    ledger_known: set[str] = set()
    at_arg = _at_oid_text(at)
    if client is not None and instance_id is not None and hasattr(client, "list_sources"):
        try:
            _coord, governed = read_governed_sources(
                client,
                instance_id,
                source_class=None,
                include_retired=True,
                at=at_arg,
                need_coordinate=False,
            )
        except CoreError:
            if at_arg is not None:
                raise
            governed = {}
        except Exception:  # noqa: BLE001 - fall back to local metadata when daemon unreachable
            governed = {}
        ledger_known.update(governed)
        for sid, reg in governed.items():
            if reg.lifecycle.state != "live" or not isinstance(reg.spec, WorkspaceSourceSpec):
                continue
            local_p = resolve_workspace_source_path(
                root, root=reg.spec.root, path=reg.spec.path, aliases=aliases
            )
            if local_p is not None:
                display = (
                    local_p.relative_to(root).as_posix()
                    if local_p.is_relative_to(root)
                    else str(local_p)
                )
                result[sid] = (display, local_p)
    local_map = load_local_workspace_sources(root, legacy_only=(at_arg is not None))
    for sid, item in local_map.items():
        if sid not in ledger_known:
            result.setdefault(sid, item)
    return result, frozenset(ledger_known)


def _at_oid_text(at: Any) -> str | None:
    if at is None:
        return None
    if isinstance(at, str):
        return at
    git_oid = getattr(at, "git_oid", None)
    return str(git_oid) if isinstance(git_oid, str) and git_oid else None


def resolve_workspace_sources_for_ids(
    workspace: Path,
    source_ids: Iterable[str],
    *,
    client: Any = None,
    instance_id: str | None = None,
    at: Any = None,
) -> dict[str, tuple[str, Path]]:
    """Resolve ``source_id -> (display_path, local_path)`` only for ``source_ids``.

    O(len(source_ids)) keyed ``list_sources(source_id=...)`` lookups; never
    pages the full governed source registry. Retired or replaced governed IDs
    never fall back to stale local ``files.yaml`` entries.
    """

    ids = sorted({sid for sid in source_ids if sid})
    if not ids:
        return {}
    root = workspace.expanduser().resolve()
    aliases = load_local_root_aliases(root)
    result: dict[str, tuple[str, Path]] = {}
    ledger_known: set[str] = set()
    at_arg = _at_oid_text(at)
    if client is not None and instance_id is not None and hasattr(client, "list_sources"):
        for sid in ids:
            try:
                kwargs: dict[str, Any] = {
                    "source_id": sid,
                    "include_retired": True,
                    "limit": 1,
                }
                if at_arg is not None:
                    kwargs["at"] = at_arg
                page = client.list_sources(instance_id, **kwargs)
                _assert_source_page_at(page, at_arg)
            except CoreError:
                if at_arg is not None:
                    raise
                continue
            except Exception:  # noqa: BLE001 - fall back to local metadata when daemon unreachable
                continue
            if not page.items:
                continue
            ledger_known.add(sid)
            reg = SourceRegistration.model_validate(page.items[0].source.model_dump(mode="json"))
            if reg.lifecycle.state != "live" or not isinstance(reg.spec, WorkspaceSourceSpec):
                continue
            local_p = resolve_workspace_source_path(
                root, root=reg.spec.root, path=reg.spec.path, aliases=aliases
            )
            if local_p is not None:
                display = (
                    local_p.relative_to(root).as_posix()
                    if local_p.is_relative_to(root)
                    else str(local_p)
                )
                result[sid] = (display, local_p)
    missing = [sid for sid in ids if sid not in ledger_known]
    if missing:
        local_map = load_local_workspace_sources(root, legacy_only=(at_arg is not None))
        for sid in missing:
            if sid in local_map:
                result[sid] = local_map[sid]
    return result


def resolve_workspace_source_ref(
    workspace: Path,
    file: str,
    *,
    client: Any = None,
    instance_id: str | None = None,
    at: Any = None,
    allow_multiple: bool = False,
) -> str:
    """Resolve ``file`` (source_id or path) via O(1) keyed lookups at ``at``.

    - Exact governed ``source_id`` match returns ``file`` unchanged.
    - Path matching a single live governed registration returns its ``source_id``.
    - Path matching multiple live governed registrations returns the normalized
      default-root POSIX path when ``allow_multiple`` is true (so the daemon
      pages across every matching registration), or ``file`` otherwise.
    - Never pages the full governed source registry.
    """

    root = workspace.expanduser().resolve()
    aliases = load_local_root_aliases(root)
    at_arg = _at_oid_text(at)
    has_daemon = client is not None and instance_id is not None and hasattr(client, "list_sources")

    if has_daemon:
        if "/" not in file and "\\" not in file and not file.startswith("."):
            try:
                kwargs: dict[str, Any] = {
                    "source_id": file,
                    "include_retired": True,
                    "limit": 1,
                }
                if at_arg is not None:
                    kwargs["at"] = at_arg
                page = client.list_sources(instance_id, **kwargs)
                _assert_source_page_at(page, at_arg)
                if page.items:
                    return file
            except CoreError:
                if at_arg is not None:
                    raise
            except Exception:  # noqa: BLE001
                pass

        raw_p = Path(file).expanduser()
        target = raw_p.resolve() if raw_p.is_absolute() else (root / raw_p).resolve()
        alias_order = [
            ("default", aliases["default"]),
            *(
                (k, aliases[k])
                for k in sorted(aliases, key=lambda item: item.encode("utf-8"))
                if k != "default"
            ),
        ]
        for alias_name, alias_dir in alias_order:
            if not target.is_relative_to(alias_dir):
                continue
            rel_posix = target.relative_to(alias_dir).as_posix()
            try:
                loc_kwargs: dict[str, Any] = {
                    "source_class": "workspace",
                    "root": alias_name,
                    "path": rel_posix,
                    "include_retired": False,
                    "limit": 2,
                }
                if at_arg is not None:
                    loc_kwargs["at"] = at_arg
                page = client.list_sources(instance_id, **loc_kwargs)
                _assert_source_page_at(page, at_arg)
            except CoreError:
                if at_arg is not None:
                    raise
                continue
            except Exception:  # noqa: BLE001
                continue
            if len(page.items) == 1:
                return str(page.items[0].source.source_id)
            if len(page.items) > 1:
                if allow_multiple and alias_name == "default":
                    return rel_posix
                return file
        if target.is_relative_to(root):
            default_rel = target.relative_to(root).as_posix()
        else:
            default_rel = None
    else:
        default_rel = None

    local_map = load_local_workspace_sources(root, legacy_only=(at_arg is not None))
    if file in local_map:
        return file
    raw_p = Path(file).expanduser()
    target = raw_p.resolve() if raw_p.is_absolute() else (root / raw_p).resolve()
    local_matches = [sid for sid, (_shown, local_p) in local_map.items() if local_p == target]
    if len(local_matches) == 1:
        return local_matches[0]
    if at_arg is not None and has_daemon:
        files_yaml = _default_sources_file_path(root)
        if files_yaml.is_file():
            try:
                _entries, is_legacy = load_source_file(files_yaml)
            except SourceFileError:
                is_legacy = False
            if not is_legacy:
                return default_rel if (allow_multiple and default_rel is not None) else file
    from cruxible_client.authoring.selectors import workspace_files

    try:
        catalog = workspace_files(root)
    except ValueError:
        return default_rel if (allow_multiple and default_rel is not None) else file
    if file in {entry.name for entry in catalog.file_entries}:
        return file
    legacy_matches = catalog.entries_for_path(
        raw_p if raw_p.is_absolute() else catalog.workspace / raw_p
    )
    if len(legacy_matches) == 1:
        return legacy_matches[0].name
    if allow_multiple and default_rel is not None:
        return default_rel
    return file


def resolve_workspace_sources(
    workspace: Path,
    *,
    client: Any = None,
    instance_id: str | None = None,
    at: Any = None,
) -> dict[str, tuple[str, Path]]:
    """Map `source_id -> (display_path, local_path)` from governed ledger sources and local files.

    When ``client`` and ``instance_id`` are supplied (and expose ``list_sources``),
    accepted ledger SourceRegistrations are authoritative; local files only fill in
    entries not yet in the ledger (e.g. unimported legacy catalogs).
    """

    resolved, _known = resolve_workspace_sources_with_known(
        workspace, client=client, instance_id=instance_id, at=at
    )
    return resolved


def find_workspace_source_by_path(
    governed: Mapping[str, SourceRegistration],
    *,
    root: str,
    rel_path: str,
) -> SourceRegistration | None:
    """Find a live governed workspace SourceRegistration matching `(root, rel_path)`."""

    normalized = PurePosixPath(rel_path).as_posix()
    for reg in governed.values():
        if (
            reg.lifecycle.state == "live"
            and isinstance(reg.spec, WorkspaceSourceSpec)
            and reg.spec.root == root
            and reg.spec.path == normalized
        ):
            return reg
    return None


# -- declarative .cruxible/files.yaml parsing & rendering -----------------------------


def _default_sources_file_path(workspace: Path) -> Path:
    root = workspace.expanduser().resolve()
    candidates = (workspace_path(root, "files.yaml"), root / "files.yaml")
    for item in candidates:
        if item.is_file():
            return item
    return workspace_path(root, "files.yaml")


_ALLOWED_TOP_LEVEL_KEYS = frozenset({"format", "based_on", "sources", "procedure_projections"})
_ALLOWED_ENTRY_KEYS = frozenset(
    {
        "class",
        "source_class",
        "root",
        "path",
        "uri",
        "provider",
        "body_digest",
        "byte_length",
        "label",
        "media_type",
        "document_id",
        "document_kind",
        "title",
        "governance_scope",
        "compiler_profile",
        "required_tier",
        "public_uri",
        "links",
        "retired",
    }
)
_DOC_DECLARATION_KEYS = frozenset(
    {
        "document_kind",
        "title",
        "governance_scope",
        "compiler_profile",
        "required_tier",
        "public_uri",
        "links",
    }
)


class _NoDuplicateKeysLoader(yaml.SafeLoader):
    """YAML SafeLoader that refuses duplicate mapping keys at every nesting level."""


def _construct_mapping_no_duplicates(
    loader: Any, node: yaml.nodes.MappingNode, deep: bool = False
) -> dict[Any, Any]:
    mapping: dict[Any, Any] = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in mapping:
            raise yaml.constructor.ConstructorError(
                "while constructing a mapping",
                node.start_mark,
                f"found duplicate key {key!r}",
                key_node.start_mark,
            )
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping


_NoDuplicateKeysLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,
    _construct_mapping_no_duplicates,
)


def _require_str_field(source_id: str, raw: Mapping[str, Any], field: str) -> str:
    value = raw.get(field)
    if not isinstance(value, str) or not value:
        raise SourceFileError(
            "cruxible.source_file.invalid",
            f"Source {source_id!r} requires a nonempty string {field!r}.",
            repair_line=f"Add `{field}: ...` to source {source_id!r} in .cruxible/files.yaml.",
        )
    return value


def _require_int_field(source_id: str, raw: Mapping[str, Any], field: str) -> int:
    value = raw.get(field)
    if isinstance(value, bool) or not isinstance(value, int):
        raise SourceFileError(
            "cruxible.source_file.invalid",
            f"Source {source_id!r} requires an integer {field!r}.",
            repair_line=(
                f"Add integer `{field}: ...` to source {source_id!r} in .cruxible/files.yaml."
            ),
        )
    return value


def _parse_entry_dict(source_id: str, raw: Mapping[str, Any]) -> SourceFileEntry:
    source_path(source_id)
    unknown = sorted(k for k in raw if k not in _ALLOWED_ENTRY_KEYS)
    if unknown:
        raise SourceFileError(
            "cruxible.source_file.invalid",
            f"Source {source_id!r} has unknown field(s): {', '.join(str(k) for k in unknown)}.",
            repair_line=(
                "Remove unrecognized fields from this source entry in .cruxible/files.yaml."
            ),
        )
    retired_val = raw.get("retired")
    if retired_val is True:
        return SourceFileEntry(source_id=source_id, retired=True)
    if retired_val is not None and not isinstance(retired_val, bool):
        raise SourceFileError(
            "cruxible.source_file.invalid",
            f"Source {source_id!r}: `retired` must be a boolean.",
            repair_line="Use `retired: true` or omit `retired`.",
        )
    source_class = raw.get("class") or raw.get("source_class")
    media_type = raw.get("media_type")
    document_id = raw.get("document_id")
    if source_class == "workspace" or (source_class is None and "path" in raw):
        root_val = raw.get("root", "default")
        if not isinstance(root_val, str) or not root_val:
            raise SourceFileError(
                "cruxible.source_file.invalid",
                f"Source {source_id!r}: `root` must be a nonempty string.",
                repair_line="Use a valid workspace root name or omit `root` for 'default'.",
            )
        spec: SourceSpec = _validated_workspace_source_spec(
            root=root_val,
            path=_require_str_field(source_id, raw, "path"),
            error_code="cruxible.source_file.invalid",
        )
    elif source_class == "remote" or (source_class is None and "uri" in raw):
        spec = RemoteSourceSpec(
            uri=_require_str_field(source_id, raw, "uri"),
            provider=_require_str_field(source_id, raw, "provider"),
        )
    elif source_class == "snapshot" or (source_class is None and "body_digest" in raw):
        spec = SnapshotSourceSpec(
            body_digest=_require_str_field(source_id, raw, "body_digest"),
            byte_length=_require_int_field(source_id, raw, "byte_length"),
            label=_require_str_field(source_id, raw, "label"),
        )
    else:
        raise SourceFileError(
            "cruxible.source_file.invalid",
            f"Source {source_id!r} must declare class workspace, remote, snapshot, "
            "or retired: true.",
            repair_line="Specify `class: workspace|remote|snapshot` or `retired: true`.",
        )

    doc_kind = raw.get("document_kind")
    title = raw.get("title")
    raw_scope = raw.get("governance_scope")
    gov_scope = (
        tuple(str(item) for item in raw_scope)
        if isinstance(raw_scope, Sequence) and not isinstance(raw_scope, (str, bytes))
        else None
    )
    if raw_scope is not None and gov_scope is None:
        raise SourceFileError(
            "cruxible.source_file.invalid",
            f"Source {source_id!r}: `governance_scope` must be a list of scope strings.",
            repair_line="Pass `governance_scope` as a YAML list.",
        )
    compiler_profile = raw.get("compiler_profile")
    required_tier = raw.get("required_tier")
    public_uri = raw.get("public_uri")
    raw_links = raw.get("links")
    links: tuple[DocumentLink, ...] = ()
    if raw_links is not None:
        if not isinstance(raw_links, Sequence) or isinstance(raw_links, (str, bytes)):
            raise SourceFileError(
                "cruxible.source_file.invalid",
                f"Source {source_id!r}: `links` must be a list of document links.",
                repair_line="Pass `links` as a YAML list of `{relation, target_identity}` items.",
            )
        links = tuple(DocumentLink.model_validate(item) for item in raw_links)

    has_doc_meta = any(raw.get(k) is not None for k in _DOC_DECLARATION_KEYS)
    if has_doc_meta:
        if not isinstance(spec, WorkspaceSourceSpec):
            raise SourceFileError(
                "cruxible.source_file.invalid",
                f"Source {source_id!r}: Document compilation metadata is only valid on "
                "workspace sources.",
                repair_line="Remove Document declaration fields from non-workspace sources.",
            )
        # Validate full Document declaration consistency against FileCatalogEntry rules.
        FileCatalogEntry(
            name=source_id,
            locator=spec.path,
            root_alias=None if spec.root == "default" else spec.root,
            document_id=None if document_id is None else str(document_id),
            document_kind=None if doc_kind is None else str(doc_kind),
            title=None if title is None else str(title),
            media_type=None if media_type is None else str(media_type),
            governance_scope=gov_scope,
            compiler_profile=compiler_profile or "document-v1",
            required_tier=required_tier or "graph_write",
            public_uri=None if public_uri is None else str(public_uri),
            links=links,
        )

    return SourceFileEntry(
        source_id=source_id,
        spec=spec,
        media_type=None if media_type is None else str(media_type),
        document_id=None if document_id is None else str(document_id),
        document_kind=None if doc_kind is None else str(doc_kind),
        title=None if title is None else str(title),
        governance_scope=gov_scope,
        compiler_profile=compiler_profile,
        required_tier=required_tier,
        public_uri=None if public_uri is None else str(public_uri),
        links=links,
        retired=False,
    )


def _export_force_step(surface: Literal["cli", "mcp", "sdk"]) -> str:
    if surface == "sdk":
        return "cx.sources.export(force=True)"
    return catalog_step(surface, "export", "--force")


def load_source_file_full(
    path: Path,
    *,
    surface: Literal["cli", "mcp", "sdk"] = "cli",
) -> ParsedSourceFile:
    """Parse `.cruxible/files.yaml` (v1 or legacy `FileCatalog`) preserving all metadata."""

    if not path.is_file():
        raise SourceFileError(
            "cruxible.source_file.missing",
            f"No source file found at {path}.",
            repair_line=(
                f"Create .cruxible/files.yaml from the ledger: {catalog_step(surface, 'export')}."
            ),
        )
    try:
        loaded = yaml.load(read_regular_file(path), Loader=_NoDuplicateKeysLoader)  # noqa: S506
    except yaml.constructor.ConstructorError as exc:
        raise SourceFileError(
            "cruxible.source_file.invalid",
            f"{path}: {exc}",
            repair_line=f"Remove duplicate keys or regenerate: {_export_force_step(surface)}.",
        ) from exc
    except (OSError, ValueError, yaml.YAMLError) as exc:
        raise SourceFileError(
            "cruxible.source_file.unreadable",
            f"{path}: {exc}",
            repair_line=f"Fix YAML syntax or regenerate it: {_export_force_step(surface)}.",
        ) from exc
    if not isinstance(loaded, Mapping):
        raise SourceFileError(
            "cruxible.source_file.invalid",
            f"{path} must hold a YAML mapping.",
            repair_line=f"Regenerate .cruxible/files.yaml: {_export_force_step(surface)}.",
        )

    # Legacy FileCatalog format (`catalog_kind: portable`, `entries: [...]`) -> lossless import!
    if "catalog_kind" in loaded or ("entries" in loaded and "sources" not in loaded):
        try:
            catalog = FileCatalog.model_validate(loaded)
        except ValidationError as exc:
            raise SourceFileError(
                "cruxible.source_file.invalid",
                f"{path}: invalid legacy file catalog: {exc}",
                repair_line=(
                    "Fix the legacy catalog entries before running "
                    f"{catalog_step(surface, 'apply')}."
                ),
            ) from exc
        entries: dict[str, SourceFileEntry] = {}
        proc_entries: list[ProcedureProjectionCatalogEntry] = []
        for item in catalog.entries:
            if isinstance(item, ProcedureProjectionCatalogEntry):
                proc_entries.append(item)
                continue
            entries[item.name] = SourceFileEntry(
                source_id=item.name,
                spec=_validated_workspace_source_spec(
                    root=item.root_alias or "default",
                    path=PurePosixPath(item.locator).as_posix(),
                    error_code="cruxible.source_file.invalid",
                ),
                media_type=item.media_type,
                document_id=item.document_id,
                document_kind=item.document_kind,
                title=item.title,
                governance_scope=item.governance_scope,
                compiler_profile=item.compiler_profile if item.is_document else None,
                required_tier=item.required_tier if item.is_document else None,
                public_uri=item.public_uri,
                links=item.links,
                retired=False,
            )
        return ParsedSourceFile(
            entries=entries,
            procedure_projections=tuple(proc_entries),
            legacy_format=True,
            based_on_git_oid=None,
        )

    fmt = loaded.get("format")
    if fmt != SOURCES_FILE_FORMAT:
        raise SourceFileError(
            "cruxible.source_file.unsupported_format",
            f"{path} declares format {fmt!r}; expected {SOURCES_FILE_FORMAT!r}.",
            repair_line=f"Regenerate .cruxible/files.yaml: {_export_force_step(surface)}.",
        )
    unknown_top = sorted(k for k in loaded if k not in _ALLOWED_TOP_LEVEL_KEYS)
    if unknown_top:
        raise SourceFileError(
            "cruxible.source_file.invalid",
            f"{path}: unknown top-level key(s): {', '.join(str(k) for k in unknown_top)}.",
            repair_line=f"Remove unrecognized keys or regenerate: {_export_force_step(surface)}.",
        )
    based_on_git_oid: str | None = None
    raw_based_on = loaded.get("based_on")
    if raw_based_on is not None:
        if not isinstance(raw_based_on, Mapping):
            raise SourceFileError(
                "cruxible.source_file.invalid",
                f"{path}: `based_on` must be a mapping.",
                repair_line=f"Regenerate .cruxible/files.yaml: {_export_force_step(surface)}.",
            )
        oid = raw_based_on.get("git_oid")
        if oid is not None:
            if not isinstance(oid, str) or not oid:
                raise SourceFileError(
                    "cruxible.source_file.invalid",
                    f"{path}: `based_on.git_oid` must be a nonempty string.",
                    repair_line=f"Regenerate .cruxible/files.yaml: {_export_force_step(surface)}.",
                )
            based_on_git_oid = oid
    raw_sources = loaded.get("sources", {})
    if raw_sources is None:
        raw_sources = {}
    if not isinstance(raw_sources, Mapping):
        raise SourceFileError(
            "cruxible.source_file.invalid",
            f"{path}: `sources` must be a mapping of source_id to definition.",
            repair_line=f"Regenerate .cruxible/files.yaml: {_export_force_step(surface)}.",
        )
    entries = {}
    for source_id, raw in raw_sources.items():
        if not isinstance(source_id, str) or not isinstance(raw, Mapping):
            raise SourceFileError(
                "cruxible.source_file.invalid",
                f"{path}: each entry under `sources` must map source_id to a mapping.",
                repair_line="Check entries under `sources:` in .cruxible/files.yaml.",
            )
        try:
            entries[source_id] = _parse_entry_dict(source_id, raw)
        except SourceFileError:
            raise
        except (ValidationError, ValueError, KeyError, TypeError) as exc:
            raise SourceFileError(
                "cruxible.source_file.invalid",
                f"{path}: source {source_id!r}: {exc}",
                repair_line="Fix the source definition in .cruxible/files.yaml.",
            ) from exc

    raw_procs = loaded.get("procedure_projections")
    proc_entries = []
    if raw_procs is not None:
        if not isinstance(raw_procs, Sequence) or isinstance(raw_procs, (str, bytes)):
            raise SourceFileError(
                "cruxible.source_file.invalid",
                f"{path}: `procedure_projections` must be a list.",
                repair_line="Fix `procedure_projections:` in .cruxible/files.yaml.",
            )
        for idx, raw_proc in enumerate(raw_procs):
            try:
                proc_entries.append(ProcedureProjectionCatalogEntry.model_validate(raw_proc))
            except (ValidationError, ValueError, TypeError) as exc:
                raise SourceFileError(
                    "cruxible.source_file.invalid",
                    f"{path}: procedure_projections[{idx}]: {exc}",
                    repair_line="Fix `procedure_projections:` in .cruxible/files.yaml.",
                ) from exc

    return ParsedSourceFile(
        entries=entries,
        procedure_projections=tuple(proc_entries),
        legacy_format=False,
        based_on_git_oid=based_on_git_oid,
    )


def source_file_to_file_catalog(
    path: Path,
    *,
    local: FileCatalog | None = None,
) -> FileCatalog:
    """Convert a `cruxible-sources-v1` or legacy file into a `FileCatalog` with named roots."""

    from cruxible_client.contracts.file_catalog import (
        FileCatalogEntryAny,
        merge_file_catalogs,
    )

    parsed = load_source_file_full(path)
    entries: list[FileCatalogEntryAny] = []
    for sid, item in parsed.entries.items():
        if not item.retired and isinstance(item.spec, WorkspaceSourceSpec):
            root_alias = None if item.spec.root == "default" else item.spec.root
            if item.has_document_declaration:
                entries.append(
                    FileCatalogEntry(
                        name=sid,
                        locator=item.spec.path,
                        root_alias=root_alias,
                        document_id=item.document_id,
                        document_kind=item.document_kind,
                        title=item.title,
                        media_type=item.media_type,
                        governance_scope=item.governance_scope,
                        compiler_profile=item.compiler_profile or "document-v1",
                        required_tier=item.required_tier or "graph_write",
                        public_uri=item.public_uri,
                        links=item.links,
                    )
                )
            else:
                entries.append(
                    FileCatalogEntry(
                        name=sid,
                        locator=item.spec.path,
                        root_alias=root_alias,
                    )
                )
    entries.extend(parsed.procedure_projections)
    has_named_root = any(
        entry.root_alias is not None or Path(entry.locator).is_absolute() for entry in entries
    )
    if not has_named_root:
        portable = FileCatalog(catalog_kind="portable", entries=tuple(entries))
        return merge_file_catalogs(portable, local)
    if local is None:
        return FileCatalog(catalog_kind="merged", entries=tuple(entries))
    if local.catalog_kind != "local":
        raise SourceFileError("cruxible.source_file.invalid", "file-catalog overlay must be local")
    merged: dict[tuple[str, str], FileCatalogEntryAny] = {}
    for entry in entries:
        key = (
            ("document", entry.name)
            if isinstance(entry, FileCatalogEntry)
            else ("procedure", entry.procedure_identity.qualified)
        )
        merged[key] = entry
    for entry in local.entries:
        key = (
            ("document", entry.name)
            if isinstance(entry, FileCatalogEntry)
            else ("procedure", entry.procedure_identity.qualified)
        )
        previous = merged.get(key)
        if previous is not None:
            if not isinstance(previous, type(entry)):
                raise SourceFileError(
                    "cruxible.source_file.invalid",
                    "local catalog ambiguously changes an entry kind",
                )
            if isinstance(entry, FileCatalogEntry) and isinstance(previous, FileCatalogEntry):
                if (
                    previous.document_id != entry.document_id
                    or previous.compiler_profile != entry.compiler_profile
                ):
                    raise SourceFileError(
                        "cruxible.source_file.invalid",
                        "local catalog ambiguously changes a file target/profile",
                    )
        merged[key] = entry
    return FileCatalog(catalog_kind="merged", entries=tuple(merged.values()))


def load_source_file(
    path: Path,
    *,
    surface: Literal["cli", "mcp", "sdk"] = "cli",
) -> tuple[dict[str, SourceFileEntry], bool]:
    """Parse `.cruxible/files.yaml` in either `cruxible-sources-v1` or legacy `FileCatalog` format.

    Returns ``(entries_by_source_id, is_legacy)``.
    """

    parsed = load_source_file_full(path, surface=surface)
    return parsed.entries, parsed.legacy_format


def _entry_summary(entry: SourceFileEntry | SourceRegistration) -> str:
    if isinstance(entry, SourceFileEntry) and entry.retired:
        return "retire"
    spec = entry.spec
    if isinstance(spec, WorkspaceSourceSpec):
        return f"workspace {spec.root}:{spec.path}"
    if isinstance(spec, RemoteSourceSpec):
        return f"remote {spec.provider} {spec.uri}"
    if isinstance(spec, SnapshotSourceSpec):
        return f"snapshot {spec.label} ({spec.byte_length} bytes)"
    return "unknown"


def _same_entry(entry: SourceFileEntry, current: SourceRegistration) -> bool:
    return (
        current.lifecycle.state == "live"
        and not entry.retired
        and entry.spec == current.spec
        and entry.media_type == current.media_type
        and entry.document_id == current.document_id
    )


def _render_sources_yaml(
    coordinate: AcceptedCoordinate,
    governed: Mapping[str, SourceRegistration],
    *,
    existing_entries: Mapping[str, SourceFileEntry] | None = None,
    procedure_projections: Sequence[ProcedureProjectionCatalogEntry] = (),
) -> str:
    rendered_sources: dict[str, dict[str, object]] = {}
    for source_id in sorted(governed, key=lambda item: item.encode("utf-8")):
        reg = governed[source_id]
        if reg.lifecycle.state != "live":
            continue
        spec = reg.spec
        entry: dict[str, object] = {"class": reg.source_class}
        if isinstance(spec, WorkspaceSourceSpec):
            if spec.root != "default":
                entry["root"] = spec.root
            entry["path"] = spec.path
        elif isinstance(spec, RemoteSourceSpec):
            entry["uri"] = spec.uri
            entry["provider"] = spec.provider
        elif isinstance(spec, SnapshotSourceSpec):
            entry["body_digest"] = spec.body_digest
            entry["byte_length"] = spec.byte_length
            entry["label"] = spec.label
        if reg.media_type is not None:
            entry["media_type"] = reg.media_type
        if reg.document_id is not None:
            entry["document_id"] = reg.document_id
            prev = None if existing_entries is None else existing_entries.get(source_id)
            if (
                prev is not None
                and isinstance(spec, WorkspaceSourceSpec)
                and prev.document_id == reg.document_id
                and prev.has_document_declaration
            ):
                assert prev.document_kind is not None
                assert prev.title is not None
                assert prev.governance_scope is not None
                entry["document_kind"] = prev.document_kind
                entry["title"] = prev.title
                entry["governance_scope"] = list(prev.governance_scope)
                if prev.compiler_profile is not None and prev.compiler_profile != "document-v1":
                    entry["compiler_profile"] = prev.compiler_profile
                if prev.required_tier is not None and prev.required_tier != "graph_write":
                    entry["required_tier"] = prev.required_tier
                if prev.public_uri is not None:
                    entry["public_uri"] = prev.public_uri
                if prev.links:
                    entry["links"] = [link.model_dump(mode="json") for link in prev.links]
        rendered_sources[source_id] = entry
    payload: dict[str, object] = {
        "format": SOURCES_FILE_FORMAT,
        "based_on": {
            "git_oid": coordinate.git_oid,
            "semantic_root": coordinate.semantic_root,
            "generation_root": coordinate.generation_root,
            "compiler_digest": coordinate.compiler_digest,
        },
        "sources": rendered_sources,
    }
    if procedure_projections:
        payload["procedure_projections"] = [
            item.model_dump(mode="json", exclude_none=True) for item in procedure_projections
        ]
    body = yaml.safe_dump(payload, sort_keys=False, allow_unicode=True)
    return "\n".join(_EXPORT_HEADER) + "\n" + body


def submit_source_members(
    client: Any,
    instance_id: str,
    members: Sequence[SourceAuthoringPayload],
    *,
    rationale: str,
    dry_run: bool = False,
    accept: WriteAccept = "if_allowed",
    surface: Literal["cli", "sdk", "mcp"] = "cli",
    ignore_diagnostic_codes: frozenset[str] = frozenset(),
) -> tuple[
    Literal["landed", "proposed", "would_land", "refused"],
    AuthoringLanding | None,
    tuple[str, ...],
    AcceptedCoordinate | None,
]:
    """Preflight and (unless dry_run) submit governed SourceAuthoringPayloads via POST /write."""

    definitions = tuple(
        SourceInput(
            kind="source",
            source_id=member.source_id,
            spec=member.spec,
            media_type=member.media_type,
            document_id=member.document_id,
            replace=member.replace,
            retire=member.retire,
            predecessor_digest=member.predecessor_digest,
        )
        for member in members
    )
    request = WriteRequest(
        because=rationale,
        definitions=definitions,
        dry_run=dry_run,
        accept=write_accept(accept),
        surface=surface,
        full_coordinate=True,
    )
    outcome = client.write(instance_id, request=request)
    if dry_run:
        if outcome.refused:
            raw_diags = outcome.frontier.diagnostics if outcome.frontier else ()
            kept = [item for item in raw_diags if item.code not in ignore_diagnostic_codes]
            if kept:
                return "refused", None, tuple(f"{item.code}: {item.message}" for item in kept), None
            if not raw_diags and (
                outcome.refusal is None or outcome.refusal.code not in ignore_diagnostic_codes
            ):
                diags = (
                    (f"{outcome.refusal.code}: {outcome.refusal.message}",)
                    if outcome.refusal is not None
                    else ()
                )
                return "refused", None, diags, None
        return "would_land", None, (), None

    if outcome.refused:
        raw_diags = outcome.frontier.diagnostics if outcome.frontier else ()
        err_diags: tuple[str, ...]
        if raw_diags:
            err_diags = tuple(f"{item.code}: {item.message}" for item in raw_diags)
        elif outcome.refusal is not None:
            err_diags = (f"{outcome.refusal.code}: {outcome.refusal.message}",)
        else:
            err_diags = ()
        return "refused", None, err_diags, None

    landing = landing_from_write_outcome(outcome)
    if landing.status == "landed":
        coord = AcceptedCoordinate.model_validate(
            landing.accepted_coordinate.model_dump(mode="json")
        )
        return "landed", landing, (), coord
    return "proposed", landing, (), None


# -- export / plan / apply ------------------------------------------------------------


def _build_source_plan(
    client: Any,
    instance_id: str,
    *,
    target: Path,
    parsed: ParsedSourceFile,
    coordinate: AcceptedCoordinate,
    governed: Mapping[str, SourceRegistration],
    at: str | None = None,
    surface: Literal["cli", "mcp", "sdk"] = "cli",
) -> SourcePlan:
    base_governed: dict[str, SourceRegistration] | None = None
    if (
        at is None
        and parsed.based_on_git_oid is not None
        and parsed.based_on_git_oid != coordinate.git_oid
    ):
        try:
            _, base_governed = read_governed_sources(
                client,
                instance_id,
                include_retired=True,
                at=parsed.based_on_git_oid,
                need_coordinate=False,
            )
        except Exception as exc:  # noqa: BLE001 - fail closed so concurrent edits are never clobbered
            raise SourceFileError(
                "cruxible.source_file.baseline_unreadable",
                f"{target}: cannot read baseline sources at based_on coordinate "
                f"{parsed.based_on_git_oid}: {exc}",
                repair_line=(
                    "Retry when the daemon can read the baseline coordinate, or re-export "
                    f"from current accepted state: {_export_force_step(surface)}."
                ),
            ) from exc

    plan_entries: list[SourcePlanEntry] = []
    entries = parsed.entries
    for source_id in sorted(entries, key=lambda item: item.encode("utf-8")):
        entry = entries[source_id]
        current = governed.get(source_id)
        base_raw = None if base_governed is None else base_governed.get(source_id)
        base_live = (
            base_raw if (base_raw is not None and base_raw.lifecycle.state == "live") else None
        )
        if entry.retired:
            if current is None:
                plan_entries.append(
                    SourcePlanEntry(
                        action="unchanged",
                        source_id=source_id,
                        summary="already absent/retired",
                    )
                )
            else:
                expected_pred = (
                    source_digest(base_live).tagged
                    if base_live is not None
                    else source_digest(current).tagged
                )
                plan_entries.append(
                    SourcePlanEntry(
                        action="retire",
                        source_id=source_id,
                        source_class=current.source_class,
                        summary=_entry_summary(current),
                        expected_predecessor_digest=expected_pred,
                    )
                )
        elif current is None:
            assert entry.spec is not None
            if base_live is not None and _same_entry(entry, base_live):
                plan_entries.append(
                    SourcePlanEntry(
                        action="left_as_is",
                        source_id=source_id,
                        source_class=entry.spec.source_class,
                        summary="retired concurrently; re-export to drop",
                    )
                )
            else:
                plan_entries.append(
                    SourcePlanEntry(
                        action="add",
                        source_id=source_id,
                        source_class=entry.spec.source_class,
                        summary=_entry_summary(entry),
                    )
                )
        elif _same_entry(entry, current):
            plan_entries.append(
                SourcePlanEntry(
                    action="unchanged",
                    source_id=source_id,
                    source_class=current.source_class,
                    summary=_entry_summary(current),
                )
            )
        elif base_live is not None and _same_entry(entry, base_live):
            plan_entries.append(
                SourcePlanEntry(
                    action="left_as_is",
                    source_id=source_id,
                    source_class=current.source_class,
                    summary=f"updated concurrently to {_entry_summary(current)}",
                )
            )
        elif base_governed is not None and base_live is None:
            assert entry.spec is not None
            plan_entries.append(
                SourcePlanEntry(
                    action="add",
                    source_id=source_id,
                    source_class=entry.spec.source_class,
                    summary=f"{_entry_summary(entry)} (conflicts with concurrent add)",
                )
            )
        else:
            assert entry.spec is not None
            expected_pred = (
                source_digest(base_live).tagged
                if base_live is not None
                else source_digest(current).tagged
            )
            plan_entries.append(
                SourcePlanEntry(
                    action="replace",
                    source_id=source_id,
                    source_class=entry.spec.source_class,
                    summary=_entry_summary(entry),
                    expected_predecessor_digest=expected_pred,
                )
            )
    for source_id in sorted(governed, key=lambda item: item.encode("utf-8")):
        if source_id not in entries:
            current = governed[source_id]
            plan_entries.append(
                SourcePlanEntry(
                    action="left_as_is",
                    source_id=source_id,
                    source_class=current.source_class,
                    summary=_entry_summary(current),
                )
            )
    return SourcePlan(
        coordinate=coordinate,
        path=str(target),
        legacy_format=parsed.legacy_format,
        entries=tuple(plan_entries),
    )


def source_plan_for(
    client: CruxibleClient,
    instance_id: str,
    *,
    workspace: Path,
    path: Path | None = None,
    at: str | None = None,
    surface: Literal["cli", "mcp", "sdk"] = "cli",
) -> SourcePlan:
    """Compare `.cruxible/files.yaml` (or FILE) against governed ledger sources; writes nothing."""

    target = (
        path.expanduser().resolve() if path is not None else _default_sources_file_path(workspace)
    )
    parsed = load_source_file_full(target, surface=surface)
    coordinate, governed = read_governed_sources(client, instance_id, include_retired=False, at=at)
    return _build_source_plan(
        client,
        instance_id,
        target=target,
        parsed=parsed,
        coordinate=coordinate,
        governed=governed,
        at=at,
        surface=surface,
    )


def source_export_for(
    client: CruxibleClient,
    instance_id: str,
    *,
    workspace: Path,
    path: Path | None = None,
    force: bool = False,
    at: str | None = None,
    surface: Literal["cli", "mcp", "sdk"] = "cli",
) -> SourceExportResult:
    """Write governed sources to `.cruxible/files.yaml` (or existing root `files.yaml` / PATH).

    Without ``force=True``, refuses if an existing file has unapplied changes,
    malformed YAML, or unimported legacy `.cruxible/files.yaml` entries. Preserves
    local Document compilation metadata and Procedure projection entries losslessly.
    """

    root = workspace.expanduser().resolve()
    ensure_workspace_directory(root)
    target = path.expanduser().resolve() if path is not None else _default_sources_file_path(root)
    coordinate, governed = read_governed_sources(client, instance_id, include_retired=False, at=at)
    existing_parsed: ParsedSourceFile | None = None
    if target.is_file():
        if not force:
            try:
                existing_parsed = load_source_file_full(target, surface=surface)
            except SourceFileError as exc:
                raise SourceFileError(
                    "cruxible.source_file.export_refused",
                    f"{target} cannot be read cleanly: {exc}",
                    repair_line=(
                        "Fix the file or overwrite it from accepted state: "
                        f"{_export_force_step(surface)}."
                    ),
                ) from exc
            existing_plan = _build_source_plan(
                client,
                instance_id,
                target=target,
                parsed=existing_parsed,
                coordinate=coordinate,
                governed=governed,
                at=at,
                surface=surface,
            )
            if existing_plan.actionable:
                if existing_plan.legacy_format:
                    raise SourceFileError(
                        "cruxible.source_file.legacy_unimported",
                        f"{target} holds {len(existing_plan.actionable)} legacy file catalog "
                        "entry/entries not yet imported into the ledger.",
                        repair_line=(
                            f"Import them first with {catalog_step(surface, 'apply')}, or "
                            f"overwrite with {_export_force_step(surface)}."
                        ),
                    )
                raise SourceFileError(
                    "cruxible.source_file.unapplied_changes",
                    f"{target} holds {len(existing_plan.actionable)} change(s) not in "
                    "accepted state.",
                    repair_line=(
                        f"Submit them first with {catalog_step(surface, 'apply')}, or "
                        f"overwrite with {_export_force_step(surface)}."
                    ),
                )
        else:
            try:
                existing_parsed = load_source_file_full(target, surface=surface)
            except SourceFileError:
                existing_parsed = None
    content = _render_sources_yaml(
        coordinate,
        governed,
        existing_entries=None if existing_parsed is None else existing_parsed.entries,
        procedure_projections=(
            () if existing_parsed is None else existing_parsed.procedure_projections
        ),
    ).encode("utf-8")
    if target.is_relative_to(root):
        written = write_workspace_file(root, target.relative_to(root).as_posix(), content)
    else:
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.is_file() and read_regular_file(target) == content:
            written = False
        else:
            with NamedTemporaryFile(
                dir=target.parent, prefix=f".{target.name}.", delete=False
            ) as tmp:
                tmp.write(content)
                tmp.flush()
                os.fsync(tmp.fileno())
                tmp_path = Path(tmp.name)
            os.replace(tmp_path, target)
            written = True
    return SourceExportResult(
        coordinate=coordinate,
        path=str(target),
        sources=len(governed),
        written=written,
    )


def source_apply_for(
    client: CruxibleClient,
    instance_id: str,
    *,
    workspace: Path,
    path: Path | None = None,
    because: str | None = None,
    accept: WriteAccept = "if_allowed",
    dry_run: bool = False,
    surface: Literal["cli", "sdk", "mcp"] = "cli",
) -> SourceApplyResult:
    """Submit all changes in `.cruxible/files.yaml` (or FILE) as one governed change set."""

    root = workspace.expanduser().resolve()
    target = path.expanduser().resolve() if path is not None else _default_sources_file_path(root)
    parsed = load_source_file_full(target, surface=surface)
    coordinate, governed = read_governed_sources(client, instance_id, include_retired=False)
    plan = _build_source_plan(
        client,
        instance_id,
        target=target,
        parsed=parsed,
        coordinate=coordinate,
        governed=governed,
        surface=surface,
    )
    actionable = plan.actionable
    if not actionable:
        return SourceApplyResult(status="unchanged", plan=plan)
    entries = parsed.entries
    members: list[SourceAuthoringPayload] = []
    for item in actionable:
        entry = entries[item.source_id]
        if item.action == "retire":
            members.append(
                SourceAuthoringPayload(
                    source_id=item.source_id,
                    retire=True,
                    predecessor_digest=item.expected_predecessor_digest,
                )
            )
        else:
            assert entry.spec is not None
            members.append(
                SourceAuthoringPayload(
                    source_id=item.source_id,
                    spec=entry.spec,
                    media_type=entry.media_type,
                    document_id=entry.document_id,
                    replace=item.action == "replace",
                    predecessor_digest=item.expected_predecessor_digest,
                )
            )
    rationale = because or (
        f"Import {len(members)} legacy source(s) from {target.name}."
        if plan.legacy_format
        else f"Apply {len(members)} source change(s) from {target.name}."
    )
    status, outcome, diagnostics, _coord = submit_source_members(
        client,
        instance_id,
        members,
        rationale=rationale,
        dry_run=dry_run,
        accept=accept,
        surface=surface,
    )
    next_hint = "cruxible source export" if status == "landed" else None
    return SourceApplyResult(
        status=status,
        plan=plan,
        outcome=outcome,
        diagnostics=diagnostics,
        next=next_hint,
    )


# -- single-source governed mutations (ingest / add / remove) -------------------------


def source_ingest_for(
    client: CruxibleClient,
    instance_id: str,
    *,
    file_path: Path,
    source_id: str | None = None,
    label: str | None = None,
    media_type: str | None = None,
    replace: bool = False,
    because: str | None = None,
    dry_run: bool = False,
    accept: WriteAccept = "if_allowed",
    surface: Literal["cli", "sdk", "mcp"] = "cli",
) -> SourceMutationResult:
    """Upload a local file (UTF-8 or binary, up to 16 MiB) to CAS as a snapshot Source."""

    for part in file_path.parts:
        if part.casefold() in _FORBIDDEN_RESOLVED_COMPONENTS:
            raise SourceFileError(
                "cruxible.doc.protected_path",
                f"Path {file_path.as_posix()!r} targets protected directory {part!r}.",
                repair_line="Choose a regular file outside .cruxible/ and .git/.",
            )
    resolved = file_path.expanduser().resolve()
    content = read_bounded_snapshot_file(resolved, max_bytes=SNAPSHOT_SOURCE_MAX_BYTES)
    digest = "sha256:" + hashlib.sha256(content).hexdigest()
    display_label = label or resolved.name
    chosen_id = source_id or default_snapshot_source_id(display_label, body_digest=digest)
    try:
        source_path(chosen_id)
    except (SourceFormatError, ValueError) as exc:
        raise SourceFileError(
            "cruxible.source.id_invalid",
            str(exc),
            repair_line="Pass a valid lowercase source_id with --id.",
        ) from exc
    chosen_media = media_type or media_type_for(resolved)

    ignore_codes: frozenset[str] = frozenset()
    if not dry_run:
        stored = client.upload_cas_bytes(instance_id, content, filename=display_label)
        if stored.digest != digest:
            raise SourceFileError(
                "cruxible.snapshot.digest_mismatch",
                "Uploaded CAS digest did not match local bytes.",
            )
    else:
        # Dry run writes nothing to CAS: preflight still checks compiler rev,
        # permissions, conflict, revival, and class invariants on the daemon.
        ignore_codes = frozenset({"cruxible.source.snapshot_body_missing"})

    member = SourceAuthoringPayload(
        source_id=chosen_id,
        spec=SnapshotSourceSpec(
            body_digest=digest,
            byte_length=len(content),
            label=display_label,
        ),
        media_type=chosen_media,
        replace=replace,
    )
    rationale = because or (
        f"{'Replace' if replace else 'Ingest'} snapshot {chosen_id} ({display_label})."
    )
    status, outcome, diagnostics, coord = submit_source_members(
        client,
        instance_id,
        (member,),
        rationale=rationale,
        dry_run=dry_run,
        accept=accept,
        surface=surface,
        ignore_diagnostic_codes=ignore_codes,
    )
    return SourceMutationResult(
        status=status,
        source_id=chosen_id,
        source_class="snapshot",
        body_digest=digest,
        byte_length=len(content),
        outcome=outcome,
        diagnostics=diagnostics,
        coordinate=coord,
    )


def _refuse_protected_workspace_path(rel_posix: str) -> None:
    """Refuse workspace source paths that target protected .cruxible or .git directories."""

    for part in PurePosixPath(rel_posix).parts:
        if part.casefold() in _FORBIDDEN_RESOLVED_COMPONENTS:
            raise SourceFileError(
                "cruxible.doc.protected_path",
                f"Workspace path {rel_posix!r} targets protected directory {part!r}.",
                repair_line="Choose a regular workspace file outside .cruxible/ and .git/.",
            )


def _validated_workspace_source_spec(
    *, root: str, path: str, error_code: str = "cruxible.source.path_invalid"
) -> WorkspaceSourceSpec:
    """Build a WorkspaceSourceSpec, turning protected-path or format errors into SourceFileError."""

    _refuse_protected_workspace_path(path)
    try:
        return WorkspaceSourceSpec(root=root, path=path)
    except (ValidationError, ValueError) as exc:
        raise SourceFileError(
            error_code,
            f"Invalid workspace source path {path!r}: {exc}",
            repair_line="Use a normalized repo-relative POSIX path outside .cruxible/ and .git/.",
        ) from exc


def _resolve_workspace_source_spec(
    workspace: Path,
    *,
    file_path: str,
    root: str,
    source_id: str | None = None,
    media_type: str | None = None,
    surface: Literal["cli", "sdk", "mcp"] = "cli",
    aliases: Mapping[str, Path] | None = None,
) -> tuple[str, WorkspaceSourceSpec, str | None]:
    """Validate and normalize one workspace source path into ``(source_id, spec, media_type)``."""

    ws_root = workspace.expanduser().resolve()
    resolved_aliases = aliases if aliases is not None else load_local_root_aliases(ws_root)
    base_dir = resolved_aliases.get(root)
    raw_p = Path(file_path).expanduser()
    if raw_p.is_absolute():
        resolved = raw_p.resolve()
        if base_dir is None or not resolved.is_relative_to(base_dir):
            raise SourceFileError(
                "cruxible.doc.path_outside_workspace",
                f"Path {file_path!r} is outside root {root!r}.",
                repair_line=(
                    "Snapshot the external file into CAS with "
                    f"{catalog_step(surface, 'ingest', file_path)} (or SnapshotEvidence / "
                    "--evidence-snapshot), or configure a root alias in "
                    ".cruxible/files.local.yaml."
                ),
            )
        rel_posix = resolved.relative_to(base_dir).as_posix()
        chosen_media = media_type or media_type_for(resolved)
    else:
        if base_dir is not None:
            resolved = (base_dir / raw_p).resolve()
            if not resolved.is_relative_to(base_dir):
                raise SourceFileError(
                    "cruxible.doc.path_outside_workspace",
                    f"Path {file_path!r} escapes root {root!r}.",
                    repair_line=(
                        f"Snapshot the external file into CAS with "
                        f"{catalog_step(surface, 'ingest', file_path)} (or SnapshotEvidence / "
                        "--evidence-snapshot)."
                    ),
                )
            rel_posix = resolved.relative_to(base_dir).as_posix()
            chosen_media = media_type or media_type_for(resolved)
        else:
            posix = PurePosixPath(file_path)
            if posix.is_absolute() or any(part in ("", ".", "..") for part in posix.parts):
                raise SourceFileError(
                    "cruxible.source.path_invalid",
                    f"Workspace path {file_path!r} must be a normalized repo-relative path.",
                    repair_line="Use a clean POSIX path relative to the named root.",
                )
            rel_posix = posix.as_posix()
            chosen_media = media_type or media_type_for(Path(rel_posix))
    spec = _validated_workspace_source_spec(root=root, path=rel_posix)
    try:
        chosen_id = source_id or default_workspace_source_id(rel_posix, root=root)
        source_path(chosen_id)
    except (SourceFormatError, ValueError) as exc:
        raise SourceFileError(
            "cruxible.source.id_invalid",
            str(exc),
            repair_line="Pass a valid lowercase source_id with --id.",
        ) from exc
    return chosen_id, spec, chosen_media


def source_add_for(
    client: CruxibleClient,
    instance_id: str,
    *,
    workspace: Path,
    source_id: str | None = None,
    file_path: str | None = None,
    root: str = "default",
    uri: str | None = None,
    provider: str | None = None,
    media_type: str | None = None,
    document_id: str | None = None,
    replace: bool = False,
    because: str | None = None,
    dry_run: bool = False,
    accept: WriteAccept = "if_allowed",
    surface: Literal["cli", "sdk", "mcp"] = "cli",
) -> SourceMutationResult:
    """Register a governed `workspace` or `remote` SourceRegistration in the ledger."""

    is_remote = uri is not None or provider is not None
    if is_remote:
        if uri is None or provider is None:
            raise SourceFileError(
                "cruxible.source.remote_incomplete",
                "Remote sources require both --uri and --provider.",
                repair_line="Pass both --uri URL and --provider PROVIDER_NAME.",
            )
        if file_path is not None:
            raise SourceFileError(
                "cruxible.source.class_conflict",
                "Pass either a workspace PATH or --uri/--provider for a remote source, not both.",
                repair_line="Omit PATH when registering a remote source.",
            )
        if document_id is not None:
            raise SourceFileError(
                "cruxible.source.document_id_workspace_only",
                "document_id is only supported on workspace sources.",
                repair_line="Drop --document-id on remote sources.",
            )
        if not source_id:
            raise SourceFileError(
                "cruxible.source.id_required",
                "Remote sources require an explicit SOURCE_ID.",
                repair_line=(
                    "Pass an explicit source_id with uri and provider: "
                    + (
                        'cx.sources.add("ID", uri="https://...", provider="NAME")'
                        if surface == "sdk"
                        else catalog_step(
                            surface, "add", "ID", "--uri", "URL", "--provider", "NAME"
                        )
                    )
                ),
            )
        try:
            source_path(source_id)
            spec: SourceSpec = RemoteSourceSpec(uri=uri, provider=provider)
        except (SourceFormatError, ValidationError, ValueError) as exc:
            raise SourceFileError(
                "cruxible.source.remote_invalid",
                str(exc),
                repair_line="Pass a valid source_id, --uri URL, and --provider NAME.",
            ) from exc
        chosen_id = source_id
        chosen_media = media_type
    else:
        if file_path is None:
            raise SourceFileError(
                "cruxible.source.path_required",
                "Workspace sources require a repo-relative PATH.",
                repair_line="Pass a workspace path: " + catalog_step(surface, "add", "PATH"),
            )
        chosen_id, spec, chosen_media = _resolve_workspace_source_spec(
            workspace,
            file_path=file_path,
            root=root,
            source_id=source_id,
            media_type=media_type,
            surface=surface,
        )

    member = SourceAuthoringPayload(
        source_id=chosen_id,
        spec=spec,
        media_type=chosen_media,
        document_id=document_id,
        replace=replace,
    )
    rationale = because or (
        f"{'Update' if replace else 'Register'} {spec.source_class} source {chosen_id}."
    )
    status, outcome, diagnostics, coord = submit_source_members(
        client,
        instance_id,
        (member,),
        rationale=rationale,
        dry_run=dry_run,
        accept=accept,
        surface=surface,
    )
    return SourceMutationResult(
        status=status,
        source_id=chosen_id,
        source_class=spec.source_class,
        outcome=outcome,
        diagnostics=diagnostics,
        coordinate=coord,
    )


def source_add_many_for(
    client: CruxibleClient,
    instance_id: str,
    *,
    workspace: Path,
    file_paths: Sequence[str],
    root: str = "default",
    media_type: str | None = None,
    document_id: str | None = None,
    replace: bool = False,
    because: str | None = None,
    dry_run: bool = False,
    accept: WriteAccept = "if_allowed",
    surface: Literal["cli", "sdk", "mcp"] = "cli",
) -> SourceBatchMutationResult:
    """Register multiple workspace paths atomically in one `WriteRequest(sources=...)` write.

    Idempotent when paths are already registered live with matching specs:
    unchanged paths are skipped and an all-unchanged call returns ``unchanged``
    with zero new ledger generations.
    """

    if not file_paths:
        raise SourceFileError(
            "cruxible.source.path_required",
            "Workspace sources require at least one repo-relative PATH.",
            repair_line="Pass one or more workspace paths: " + catalog_step(surface, "add", "PATH"),
        )
    if document_id is not None and len(file_paths) > 1:
        raise SourceFileError(
            "cruxible.source.document_id_single_only",
            "--document-id is only supported when registering a single source path.",
            repair_line=(
                "Omit --document-id for multi-path registration, or register each path "
                "individually."
            ),
        )

    ws_root = workspace.expanduser().resolve()
    aliases = load_local_root_aliases(ws_root)
    seen: dict[str, WriteSourceRegistration] = {}
    ordered_regs: list[WriteSourceRegistration] = []
    for raw_path in file_paths:
        chosen_id, spec, chosen_media = _resolve_workspace_source_spec(
            ws_root,
            file_path=raw_path,
            root=root,
            source_id=None,
            media_type=media_type,
            surface=surface,
            aliases=aliases,
        )
        reg = WriteSourceRegistration(
            source_id=chosen_id,
            spec=spec,
            media_type=chosen_media,
            document_id=document_id,
            replace=replace,
        )
        prior = seen.get(chosen_id)
        if prior is not None:
            if (
                prior.spec == reg.spec
                and prior.media_type == reg.media_type
                and prior.document_id == reg.document_id
            ):
                continue
            raise SourceFileError(
                "cruxible.source.conflict",
                f"Multiple paths map to conflicting definitions for Source:{chosen_id}.",
                repair_line="Register conflicting paths with explicit --id NAME separately.",
            )
        seen[chosen_id] = reg
        ordered_regs.append(reg)

    if len(ordered_regs) > 500:
        raise SourceFileError(
            "cruxible.source.too_many",
            f"Cannot register {len(ordered_regs)} sources in one write (max 500).",
            repair_line="Split the registration into batches of at most 500 paths.",
        )

    source_ids = tuple(reg.source_id for reg in ordered_regs)
    rationale = because or (
        f"{'Update' if replace else 'Register'} {len(ordered_regs)} workspace "
        f"source{'' if len(ordered_regs) == 1 else 's'}."
    )
    request = WriteRequest(
        because=rationale,
        sources=tuple(ordered_regs),
        dry_run=dry_run,
        accept=accept,
        surface=surface,
        full_coordinate=True,
    )
    write_outcome = client.write(instance_id, request=request)
    status_map: dict[str, Literal["landed", "unchanged", "proposed", "would_land", "refused"]] = {
        "accepted": "landed",
        "unchanged": "unchanged",
        "awaiting_approval": "proposed",
        "would_accept": "would_land",
        "would_await_approval": "would_land",
        "refused": "refused",
        "would_refuse": "refused",
    }
    mapped_status = status_map[write_outcome.status]
    diagnostics: tuple[str, ...] = ()
    if mapped_status == "refused" and write_outcome.refusal is not None:
        diagnostics = (f"{write_outcome.refusal.code}: {write_outcome.refusal.message}",)
    coord = (
        None
        if write_outcome.accepted_coordinate is None
        else AcceptedCoordinate.model_validate(
            write_outcome.accepted_coordinate.model_dump(mode="json")
        )
    )
    return SourceBatchMutationResult(
        status=mapped_status,
        source_ids=source_ids,
        source_class="workspace",
        outcome=write_outcome,
        diagnostics=diagnostics,
        coordinate=coord,
    )


def source_remove_for(
    client: CruxibleClient,
    instance_id: str,
    *,
    source_id: str,
    because: str | None = None,
    dry_run: bool = False,
    accept: WriteAccept = "if_allowed",
    surface: Literal["cli", "sdk", "mcp"] = "cli",
) -> SourceMutationResult:
    """Retire a governed SourceRegistration in the ledger."""

    source_path(source_id)
    member = SourceAuthoringPayload(source_id=source_id, retire=True)
    rationale = because or f"Retire source {source_id}."
    status, outcome, diagnostics, coord = submit_source_members(
        client,
        instance_id,
        (member,),
        rationale=rationale,
        dry_run=dry_run,
        accept=accept,
        surface=surface,
    )
    return SourceMutationResult(
        status=status,
        source_id=source_id,
        outcome=outcome,
        diagnostics=diagnostics,
        coordinate=coord,
    )


class Sources:
    """Governed source registry and optional `.cruxible/files.yaml` view: ``cx.sources``.

    Next: ``cx.sources.ingest(path)`` for detached snapshots, ``cx.sources.add(path)``
    for workspace/remote sources, ``cx.sources.list()``, or ``cx.sources.export()`` /
    ``plan()`` / ``apply()`` for the declarative `.cruxible/files.yaml` view.
    """

    def __init__(self, cx: Cruxible) -> None:
        self._cx = cx

    def _observe_landing(self, coord: AcceptedCoordinate | None) -> None:
        if coord is not None:
            from cruxible_client.authoring.sdk import _coordinate

            self._cx._observe_read(_coordinate(coord), expected=None)

    def ingest(
        self,
        path: str | Path,
        *,
        source_id: str | None = None,
        label: str | None = None,
        media_type: str | None = None,
        replace: bool = False,
        because: str | None = None,
        dry_run: bool = False,
        accept: WriteAccept = "if_allowed",
    ) -> SourceMutationResult:
        """Upload a local file (UTF-8 or binary, up to 16 MiB) to CAS as a snapshot Source."""

        result = source_ingest_for(
            self._cx._client,
            self._cx._instance_id,
            file_path=Path(path),
            source_id=source_id,
            label=label,
            media_type=media_type,
            replace=replace,
            because=because,
            dry_run=dry_run,
            accept=accept,
            surface="sdk",
        )
        self._observe_landing(result.coordinate)
        return result

    def add(
        self,
        name_or_path: str | Path | None = None,
        path: str | Path | None = None,
        *,
        source_id: str | None = None,
        root: str = "default",
        uri: str | None = None,
        provider: str | None = None,
        media_type: str | None = None,
        document_id: str | None = None,
        replace: bool = False,
        because: str | None = None,
        dry_run: bool = False,
        accept: WriteAccept = "if_allowed",
    ) -> SourceMutationResult:
        """Register a governed ``workspace`` or ``remote`` Source in the ledger.

        Workspace forms: ``cx.sources.add("docs/spec.md")`` or
        ``cx.sources.add("spec", "docs/spec.md", root="default")``.
        Remote form: ``cx.sources.add("jira-proj", uri="https://...", provider="jira")``.
        """

        is_remote = uri is not None or provider is not None
        chosen_id = source_id
        chosen_path: str | None = None
        if is_remote:
            if path is not None:
                raise TypeError("remote sources take (source_id, uri=..., provider=...), not path")
            if chosen_id is None and name_or_path is not None:
                chosen_id = str(name_or_path)
        else:
            if path is not None:
                if chosen_id is None and name_or_path is not None:
                    chosen_id = str(name_or_path)
                chosen_path = str(path)
            elif name_or_path is not None:
                chosen_path = str(name_or_path)
        result = source_add_for(
            self._cx._client,
            self._cx._instance_id,
            workspace=self._cx._workspace_root,
            source_id=chosen_id,
            file_path=chosen_path,
            root=root,
            uri=uri,
            provider=provider,
            media_type=media_type,
            document_id=document_id,
            replace=replace,
            because=because,
            dry_run=dry_run,
            accept=accept,
            surface="sdk",
        )
        self._observe_landing(result.coordinate)
        return result

    def add_many(
        self,
        paths: Sequence[str | Path],
        *,
        root: str = "default",
        media_type: str | None = None,
        replace: bool = False,
        because: str | None = None,
        dry_run: bool = False,
        accept: WriteAccept = "if_allowed",
    ) -> SourceBatchMutationResult:
        """Register multiple workspace paths atomically in one ledger write."""

        result = source_add_many_for(
            self._cx._client,
            self._cx._instance_id,
            workspace=self._cx._workspace_root,
            file_paths=tuple(str(item) for item in paths),
            root=root,
            media_type=media_type,
            replace=replace,
            because=because,
            dry_run=dry_run,
            accept=accept,
            surface="sdk",
        )
        self._observe_landing(result.coordinate)
        return result

    def remove(
        self,
        source_id: str,
        *,
        because: str | None = None,
        dry_run: bool = False,
        accept: WriteAccept = "if_allowed",
    ) -> SourceMutationResult:
        """Retire a governed Source from the ledger."""

        result = source_remove_for(
            self._cx._client,
            self._cx._instance_id,
            source_id=source_id,
            because=because,
            dry_run=dry_run,
            accept=accept,
            surface="sdk",
        )
        self._observe_landing(result.coordinate)
        return result

    def list(
        self,
        *,
        source_class: SourceClass | None = None,
        include_retired: bool = False,
        root: str | None = None,
        path: str | None = None,
        limit: int = 200,
        cursor: str | None = None,
        at: AcceptedCoordinate | GetCoordinate | Mapping[str, Any] | str | None = None,
    ) -> SourceListResponse:
        """List governed SourceRegistrations at this context's coordinate (or ``at``)."""

        pinned = self._cx._resolve_source_at(at)
        response: SourceListResponse = self._cx._client.list_sources(
            self._cx._instance_id,
            source_class=source_class,
            include_retired=include_retired,
            root=root,
            path=path,
            after=cursor,
            limit=limit,
            at=pinned,
        )
        if self._cx._pinned and response.git_oid != self._cx.coordinate.git_oid:
            raise ValueError("accepted read returned a different requested coordinate")
        return response

    def get(
        self,
        source_id: str,
        *,
        detail: Literal["summary", "history", "proof"] = "summary",
        at: AcceptedCoordinate | GetCoordinate | Mapping[str, Any] | str | None = None,
    ) -> Any:
        """Read one governed SourceRegistration (`Source:<source_id>`)."""

        ref = source_id if source_id.startswith("Source:") else f"Source:{source_id}"
        return self._cx.get(ref, detail=detail, at=at)

    def landings(
        self,
        source_id: str,
        *,
        limit: int = 50,
        cursor: str | None = None,
    ) -> SourceCaptureLandings:
        """Read chronological Capture landing history for one governed ``source_id``.

        Returns a :class:`cruxible_client.contracts.SourceCaptureLandings` page
        ordered newest-first, paged via ``limit`` and ``cursor``.
        """

        return self._cx._client.source_capture_landings(
            self._cx._instance_id,
            source_id,
            limit=limit,
            cursor=cursor,
        )

    def export(
        self,
        path: str | Path | None = None,
        *,
        force: bool = False,
        at: AcceptedCoordinate | GetCoordinate | Mapping[str, Any] | str | None = None,
    ) -> SourceExportResult:
        """Export governed sources to ``.cruxible/files.yaml`` (or ``path``)."""

        pinned = self._cx._resolve_source_at(at)
        result = source_export_for(
            self._cx._client,
            self._cx._instance_id,
            workspace=self._cx._workspace_root,
            path=None if path is None else Path(path),
            force=force,
            at=pinned,
            surface="sdk",
        )
        if self._cx._pinned and result.coordinate != self._cx.coordinate:
            raise ValueError("accepted read returned a different requested coordinate")
        return result

    def plan(
        self,
        path: str | Path | None = None,
        *,
        at: AcceptedCoordinate | GetCoordinate | Mapping[str, Any] | str | None = None,
    ) -> SourcePlan:
        """Preview what applying ``.cruxible/files.yaml`` (or ``path``) would change."""

        pinned = self._cx._resolve_source_at(at)
        result = source_plan_for(
            self._cx._client,
            self._cx._instance_id,
            workspace=self._cx._workspace_root,
            path=None if path is None else Path(path),
            at=pinned,
            surface="sdk",
        )
        if self._cx._pinned and result.coordinate != self._cx.coordinate:
            raise ValueError("accepted read returned a different requested coordinate")
        return result

    def apply(
        self,
        path: str | Path | None = None,
        *,
        because: str | None = None,
        dry_run: bool = False,
        accept: WriteAccept = "if_allowed",
    ) -> SourceApplyResult:
        """Submit changes in ``.cruxible/files.yaml`` (or legacy catalog) as one change set."""

        result = source_apply_for(
            self._cx._client,
            self._cx._instance_id,
            workspace=self._cx._workspace_root,
            path=None if path is None else Path(path),
            because=because,
            dry_run=dry_run,
            accept=accept,
            surface="sdk",
        )
        if result.outcome is not None and result.outcome.status == "landed":
            self._observe_landing(
                AcceptedCoordinate.model_validate(
                    result.outcome.accepted_coordinate.model_dump(mode="json")
                )
            )
        return result


__all__ = [
    "SOURCES_FILE_FORMAT",
    "SOURCES_FILE_PATH",
    "SOURCES_LOCAL_FILE_PATH",
    "ParsedSourceFile",
    "SourceApplyResult",
    "SourceBatchMutationResult",
    "SourceExportResult",
    "SourceFileEntry",
    "SourceFileError",
    "SourceMutationResult",
    "SourcePlan",
    "SourcePlanEntry",
    "Sources",
    "find_workspace_source_by_path",
    "load_local_root_aliases",
    "load_local_workspace_sources",
    "load_source_file",
    "load_source_file_full",
    "local_observed_roots",
    "read_governed_sources",
    "resolve_workspace_source_path",
    "resolve_workspace_source_ref",
    "resolve_workspace_sources",
    "resolve_workspace_sources_for_ids",
    "resolve_workspace_sources_with_known",
    "source_add_for",
    "source_add_many_for",
    "source_apply_for",
    "source_export_for",
    "source_file_to_file_catalog",
    "source_ingest_for",
    "source_plan_for",
    "source_remove_for",
    "submit_source_members",
]
