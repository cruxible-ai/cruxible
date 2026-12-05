"""Read one Markdown section of a catalogued workspace file: ``cruxible section``.

The read behind a section locator (``FILE#Heading/Path``, ``FILE#`` for the
preamble) that ``get``, ``backlinks`` and floor cards print. It runs beside the
workspace -- the daemon never reads workspace files -- and returns the section's
own body (its heading line and prose, up to its first subsection), the digest a
citation or a note records for exactly those bytes, and the subsections' names,
so a long file is read one section at a time.

Cost: one catalog parse (cached by revision) and one parse of the one file.
"""

from __future__ import annotations

import difflib
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from cruxible_client._safe_files import read_regular_file
from cruxible_client.authoring.sdk_types import SourceSelectionError
from cruxible_client.authoring.selectors import workspace_files
from cruxible_client.contracts.doc_sections import (
    DocSectionError,
    SectionPath,
    parse_sections,
    section_digest,
)

#: Nearest heading paths a refusal names.
_NEAREST = 5
#: Top-level headings a refusal lists when nothing is near.
_TOP_LEVEL = 10


class SectionRead(BaseModel):
    """One section's own body, as read from the workspace now."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    file: str = Field(description="The catalogued file (files.yaml name).")
    path: str = Field(description="Where the catalog locates it, workspace-relative when inside.")
    section: SectionPath = Field(description="The heading path; empty for the preamble.")
    digest: str = Field(description="sha256 of the section's own body, as a citation records it.")
    text: str = Field(description="The section's own body: its heading line and prose.")
    subsections: tuple[str, ...] = Field(
        default=(), description="Its direct subsections' headings, each readable as FILE#Path/Name."
    )


class SectionReadError(ValueError):
    """A section read that cannot answer, with its code, nearest names and one repair."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        candidates: tuple[str, ...] = (),
        repair: str | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.candidates = candidates
        self.repair = repair


def parse_section_locator(locator: str) -> tuple[str, SectionPath]:
    """``FILE#Heading/Path`` as (file, heading path); ``FILE#`` names the preamble."""

    file, mark, rest = locator.partition("#")
    if not file or not mark:
        raise SectionReadError(
            "cruxible.doc.locator_invalid",
            f"{locator!r} is not a section locator",
            repair=(
                "Pass FILE#Heading/Path (FILE# for the preamble), as get and backlinks print it."
            ),
        )
    return file, tuple(item.strip() for item in rest.split("/") if item.strip())


def _resolve_section_file(
    workspace: Path,
    file: str,
    *,
    surface: Literal["cli", "mcp", "sdk"],
    client: Any = None,
    instance_id: str | None = None,
) -> tuple[str, Path, Path]:
    """Resolve ``file`` (source_id or path) from governed sources or local metadata."""

    from cruxible_client.authoring.files import catalog_step
    from cruxible_client.authoring.source_file import (
        load_local_root_aliases,
        load_local_workspace_sources,
        resolve_workspace_source_path,
    )
    from cruxible_client.contracts.sources import SourceRegistration, WorkspaceSourceSpec

    root = workspace.expanduser().resolve()
    raw_probe = Path(file).expanduser()
    resolved_probe = (
        raw_probe.resolve() if raw_probe.is_absolute() else (root / raw_probe).resolve()
    )
    if resolved_probe.is_relative_to(root) and any(
        part.casefold() in {".cruxible", ".git"} for part in resolved_probe.relative_to(root).parts
    ):
        raise SectionReadError(
            "cruxible.doc.protected_path",
            f"{file!r} targets a protected directory.",
            repair="Choose a regular Markdown file outside .cruxible/ and .git/.",
        )
    aliases = load_local_root_aliases(root)

    # Configured daemon path: O(1) keyed source lookups; fail closed on registry errors.
    if client is not None and instance_id is not None and hasattr(client, "list_sources"):

        def _lookup_by_id(sid: str) -> SourceRegistration | None:
            try:
                page = client.list_sources(
                    instance_id, source_id=sid, include_retired=True, limit=1
                )
            except Exception as exc:  # noqa: BLE001 - never silently serve stale local mirror
                raise SectionReadError(
                    "cruxible.doc.registry_unavailable",
                    f"Cannot verify governed source {sid!r} from the daemon: {exc}",
                    repair="Restore daemon connectivity and retry.",
                ) from exc
            if not page.items:
                return None
            return SourceRegistration.model_validate(page.items[0].source.model_dump(mode="json"))

        def _lookup_by_locator(root_name: str, rel_posix: str) -> SourceRegistration | None:
            try:
                page = client.list_sources(
                    instance_id,
                    source_class="workspace",
                    root=root_name,
                    path=rel_posix,
                    include_retired=False,
                    limit=1,
                )
            except Exception as exc:  # noqa: BLE001 - never silently serve stale local mirror
                raise SectionReadError(
                    "cruxible.doc.registry_unavailable",
                    f"Cannot verify governed source for {rel_posix!r} from the daemon: {exc}",
                    repair="Restore daemon connectivity and retry.",
                ) from exc
            if not page.items:
                return None
            return SourceRegistration.model_validate(page.items[0].source.model_dump(mode="json"))

        if "/" not in file and "\\" not in file and not file.startswith("."):
            reg = _lookup_by_id(file)
            if reg is not None:
                if reg.lifecycle.state != "live" or not isinstance(reg.spec, WorkspaceSourceSpec):
                    raise SectionReadError(
                        "cruxible.doc.file_not_catalogued",
                        f"{file!r} is retired or not a live local workspace source in "
                        "accepted state.",
                        repair=(
                            "Name a live registered workspace source by its path or source_id, "
                            "or register it: " + catalog_step(surface, "add", file)
                        ),
                    )
                local_p = resolve_workspace_source_path(
                    root, root=reg.spec.root, path=reg.spec.path, aliases=aliases
                )
                if local_p is None:
                    raise SectionReadError(
                        "cruxible.doc.file_not_catalogued",
                        f"{file!r} lives in root {reg.spec.root!r}, which is unmapped or "
                        "targets a protected path on this host.",
                        repair=(
                            f"Map {reg.spec.root!r} under root_aliases in "
                            ".cruxible/files.local.yaml."
                        ),
                    )
                return reg.source_id, local_p, root

        raw_p = Path(file).expanduser()
        candidate = raw_p.resolve() if raw_p.is_absolute() else (root / raw_p).resolve()
        alias_order = [
            ("default", aliases["default"]),
            *(
                (k, aliases[k])
                for k in sorted(aliases, key=lambda item: item.encode("utf-8"))
                if k != "default"
            ),
        ]
        for alias_name, alias_dir in alias_order:
            if not candidate.is_relative_to(alias_dir):
                continue
            rel_posix = candidate.relative_to(alias_dir).as_posix()
            reg = _lookup_by_locator(alias_name, rel_posix)
            if reg is not None and isinstance(reg.spec, WorkspaceSourceSpec):
                local_p = resolve_workspace_source_path(
                    root, root=reg.spec.root, path=reg.spec.path, aliases=aliases
                )
                if local_p is not None:
                    return reg.source_id, local_p, root

        # Unimported legacy local catalog fallback: verify the name is not superseded in ledger.
        if (root / ".cruxible" / "files.yaml").is_file() or (root / "files.yaml").is_file():
            try:
                catalog = workspace_files(root)
                name = catalog.file_name(file)
                if _lookup_by_id(name) is not None:
                    raise SectionReadError(
                        "cruxible.doc.file_not_catalogued",
                        f"{name!r} is retired or moved in accepted state; local files.yaml "
                        "is stale.",
                        repair=(
                            f"Refresh local files.yaml ({catalog_step(surface, 'export')}) or "
                            "name a live registered workspace source."
                        ),
                    )
                located = catalog.path_for_file(name)
                return name, located, catalog.workspace
            except SourceSelectionError as exc:
                raise SectionReadError(
                    "cruxible.doc.file_not_catalogued",
                    str(exc).removeprefix(f"{exc.code}: "),
                    repair=(
                        "Name a registered workspace source by its path or source_id, "
                        "or register it: " + catalog_step(surface, "add", file)
                    ),
                ) from None
            except ValueError:
                pass

        sample_names: list[str] = []
        try:
            sample_page = client.list_sources(
                instance_id, source_class="workspace", include_retired=False, limit=5
            )
            sample_names = [str(item.source.source_id) for item in sample_page.items[:5]]
        except Exception:  # noqa: BLE001 - error hint only
            sample_names = []
        if sample_names:
            known = ", ".join(sorted(sample_names))
            raise SectionReadError(
                "cruxible.doc.file_not_catalogued",
                f"{file!r} is not a registered workspace source (registered: {known}).",
                repair=(
                    "Name a registered workspace source by its path or source_id, "
                    "or register it: " + catalog_step(surface, "add", file)
                ),
            )
        raise SectionReadError(
            "cruxible.doc.file_not_catalogued",
            f"{file!r} is not registered as a workspace source.",
            repair="Register it first: " + catalog_step(surface, "add", file),
        )

    # Offline / unconfigured local-only path.
    resolved_sources = load_local_workspace_sources(root)
    if file in resolved_sources:
        _shown, local_p = resolved_sources[file]
        return file, local_p, root

    raw_p = Path(file).expanduser()
    candidate = raw_p.resolve() if raw_p.is_absolute() else (root / raw_p).resolve()
    matches = [
        (sid, local_p)
        for sid, (_shown, local_p) in resolved_sources.items()
        if local_p == candidate
    ]
    if len(matches) == 1:
        return matches[0][0], matches[0][1], root
    if len(matches) > 1:
        names = ", ".join(sid for sid, _ in sorted(matches))
        raise SectionReadError(
            "cruxible.doc.file_not_catalogued",
            f"{file!r} matches multiple registered sources ({names}); name one source_id directly.",
            repair=f"Pass one source_id (e.g. {sorted(matches)[0][0]}#Heading).",
        )

    if (root / ".cruxible" / "files.yaml").is_file() or (root / "files.yaml").is_file():
        try:
            catalog = workspace_files(root)
            name = catalog.file_name(file)
            located = catalog.path_for_file(name)
            return name, located, catalog.workspace
        except SourceSelectionError as exc:
            raise SectionReadError(
                "cruxible.doc.file_not_catalogued",
                str(exc).removeprefix(f"{exc.code}: "),
                repair=(
                    "Name a registered workspace source by its path or source_id, "
                    "or register it: " + catalog_step(surface, "add", file)
                ),
            ) from None
        except ValueError:
            pass
    if resolved_sources:
        known = ", ".join(sorted(resolved_sources)[:5])
        raise SectionReadError(
            "cruxible.doc.file_not_catalogued",
            f"{file!r} is not a registered workspace source (registered: {known}).",
            repair=(
                "Name a registered workspace source by its path or source_id, "
                "or register it: " + catalog_step(surface, "add", file)
            ),
        )
    raise SectionReadError(
        "cruxible.doc.file_not_catalogued",
        f"{file!r} is not registered as a workspace source.",
        repair="Register it first: " + catalog_step(surface, "add", file),
    )


def read_section(
    workspace: Path,
    locator: str,
    *,
    surface: Literal["cli", "mcp", "sdk"] = "cli",
    client: Any = None,
    instance_id: str | None = None,
) -> SectionRead:
    """The section a locator names, read from the registered workspace file as it is now.

    ``surface`` words a refusal's repair for the caller's own client.
    """

    file, heading = parse_section_locator(locator)
    name, located, root = _resolve_section_file(
        workspace, file, surface=surface, client=client, instance_id=instance_id
    )
    shown = located.relative_to(root).as_posix() if located.is_relative_to(root) else str(located)
    try:
        content = read_regular_file(located)
    except OSError as exc:
        raise SectionReadError(
            "cruxible.doc.file_missing",
            f"{name} is catalogued at {shown}, which cannot be read: {exc.strerror or exc}",
            repair="Restore the file, or point its catalog entry at where it is now.",
        ) from None
    try:
        document = parse_sections(content, file=str(located))
    except DocSectionError as exc:
        raise SectionReadError(exc.code, str(exc), repair=exc.repair) from None
    try:
        found = document.section(heading)
    except DocSectionError as exc:
        if exc.code != "cruxible.doc.section_not_found":
            raise SectionReadError(exc.code, str(exc), repair=exc.repair) from None
        paths = ["/".join(item.path) for item in document.sections]
        wanted = "/".join(heading)
        nearest = tuple(difflib.get_close_matches(wanted, paths, n=_NEAREST, cutoff=0.4))
        top = [item.path[0] for item in document.sections if len(item.path) == 1]
        listed = "; ".join(top[:_TOP_LEVEL]) + (" (and more)" if len(top) > _TOP_LEVEL else "")
        raise SectionReadError(
            exc.code,
            f"{shown} has no section {wanted!r}",
            candidates=tuple(f"{name}#{item}" for item in nearest),
            repair="Name the section by its full heading path, joined with /"
            + (f"; top-level headings: {listed}" if listed else "; the file has no headings")
            + ".",
        ) from None
    body = content[found.start : found.own_end]
    depth = len(heading)
    children = tuple(
        item.path[-1]
        for item in document.sections
        if len(item.path) == depth + 1 and item.path[:depth] == heading
    )
    return SectionRead(
        file=name,
        path=shown,
        section=heading,
        digest=section_digest(body),
        text=body.decode("utf-8"),
        subsections=children,
    )


__all__ = ["SectionRead", "SectionReadError", "parse_section_locator", "read_section"]
