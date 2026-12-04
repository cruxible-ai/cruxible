"""`cruxible docs`: browse and search the user docs bundled with this release.

The docs come from the installed ``cruxible`` package itself
(``cruxible_core.bundled_docs``): no network, no daemon, no initialized
workspace, and always version-locked to the running CLI.
"""

from __future__ import annotations

import click

from cruxible_core.bundled_docs import (
    BundledDoc,
    DocLookupError,
    DocSearchHit,
    DocSection,
    bundled_docs,
    bundled_docs_root,
    doc_sections,
    get_bundled_doc,
    search_bundled_docs,
    slice_doc_section,
    split_doc_ref,
)
from cruxible_core.cli.commands._common import _emit_json
from cruxible_core.cli.main import handle_errors


@click.group("docs")
def docs_group() -> None:
    """Browse and search the user documentation bundled with this release."""


def _section_row(section: DocSection) -> dict[str, object]:
    return {
        "level": section.level,
        "title": section.title,
        "slug": section.slug,
        "start_line": section.start_line,
        "end_line": section.end_line,
    }


def _doc_list_row(doc: BundledDoc) -> dict[str, object]:
    return {
        "slug": doc.slug,
        "name": doc.name,
        "title": doc.title,
        "path": str(doc.path),
        "line_count": doc.line_count,
        "byte_length": doc.byte_length,
        "sections": [
            {"title": sec.title, "slug": sec.slug, "line": sec.start_line}
            for sec in doc.top_level_sections
        ],
    }


def _search_hit_row(hit: DocSearchHit) -> dict[str, object]:
    return {
        "doc": hit.doc_slug,
        "name": hit.doc_name,
        "title": hit.doc_title,
        "section_title": hit.section_title,
        "section_slug": hit.section_slug,
        "line": hit.line,
        "match_kind": hit.match_kind,
        "excerpt": hit.excerpt,
    }


@docs_group.command("list")
@click.option("--json", "output_json", is_flag=True, default=False, help="Emit JSON.")
@handle_errors
def docs_list(output_json: bool) -> None:
    """List the bundled user documentation."""

    from cruxible_core import __version__

    docs = bundled_docs()
    root = bundled_docs_root()
    if output_json:
        _emit_json(
            {
                "version": __version__,
                "root": str(root),
                "count": len(docs),
                "docs": [_doc_list_row(doc) for doc in docs],
            }
        )
        return
    slug_width = max(len(doc.slug) for doc in docs)
    for doc in docs:
        size_kib = doc.byte_length / 1024
        click.echo(
            f"{doc.slug:<{slug_width}}  {doc.name}  "
            f"({doc.line_count} lines, {size_kib:.1f} KiB)  {doc.title}"
        )
        top_sections = doc.top_level_sections
        if top_sections:
            preview = ", ".join(sec.slug for sec in top_sections[:8])
            if len(top_sections) > 8:
                preview += f", ... (+{len(top_sections) - 8} more)"
            click.echo(f"  sections: {preview}")


@docs_group.command("show")
@click.argument("doc", metavar="DOC")
@click.option(
    "--section",
    "section_query",
    default=None,
    help="Extract one heading section by slug, title, or unambiguous substring.",
)
@click.option(
    "--sections",
    "outline_only",
    is_flag=True,
    default=False,
    help="Print the heading outline (#, ##, ###) with line numbers and slugs.",
)
@click.option("--json", "output_json", is_flag=True, default=False, help="Emit JSON.")
@handle_errors
def docs_show(
    doc: str,
    section_query: str | None,
    outline_only: bool,
    output_json: bool,
) -> None:
    """Show a bundled doc, its heading outline, or one section.

    DOC accepts a slug (``lines-and-automation``), a filename
    (``lines-and-automation.md``), or ``DOC#SECTION`` shorthand.
    """

    from cruxible_core import __version__

    doc_ref, inline_section = split_doc_ref(doc)
    if inline_section is not None and section_query is not None:
        raise click.UsageError("pass either DOC#SECTION or --section, not both")
    effective_section = section_query if section_query is not None else inline_section
    if outline_only and effective_section is not None:
        raise click.UsageError("--sections and --section (or DOC#SECTION) are mutually exclusive")

    try:
        bundled = get_bundled_doc(doc_ref)
    except DocLookupError as exc:
        raise click.BadParameter(str(exc), param_hint="DOC") from exc

    if outline_only:
        outline = doc_sections(bundled, max_level=3)
        if output_json:
            _emit_json(
                {
                    "version": __version__,
                    "name": bundled.name,
                    "slug": bundled.slug,
                    "title": bundled.title,
                    "path": str(bundled.path),
                    "line_count": bundled.line_count,
                    "byte_length": bundled.byte_length,
                    "sections": [_section_row(sec) for sec in outline],
                }
            )
            return
        click.echo(
            f"{bundled.title} ({bundled.name}, {bundled.line_count} lines, "
            f"{bundled.byte_length} bytes)"
        )
        for sec in outline:
            indent = "  " * (sec.level - 1)
            hashes = "#" * sec.level
            click.echo(f"L{sec.start_line:<5} {indent}{hashes} {sec.title}  [#{sec.slug}]")
        return

    if effective_section is not None:
        try:
            matched, content = slice_doc_section(bundled, effective_section)
        except DocLookupError as exc:
            raise click.BadParameter(str(exc), param_hint="--section") from exc
        if output_json:
            _emit_json(
                {
                    "version": __version__,
                    "name": bundled.name,
                    "slug": bundled.slug,
                    "title": bundled.title,
                    "path": str(bundled.path),
                    "section": _section_row(matched),
                    "content": content,
                }
            )
            return
        click.echo(content, nl=False)
        return

    if output_json:
        _emit_json(
            {
                "version": __version__,
                "name": bundled.name,
                "slug": bundled.slug,
                "title": bundled.title,
                "path": str(bundled.path),
                "line_count": bundled.line_count,
                "byte_length": bundled.byte_length,
                "content": bundled.content,
                "sections": [_section_row(sec) for sec in doc_sections(bundled, max_level=3)],
            }
        )
        return
    click.echo(bundled.content, nl=False)


@docs_group.command("search")
@click.argument("query", metavar="QUERY")
@click.option(
    "--doc",
    "doc_ref",
    default=None,
    help="Restrict search to one bundled document (slug or filename).",
)
@click.option(
    "--limit",
    default=10,
    show_default=True,
    type=int,
    help="Maximum number of matches to return.",
)
@click.option(
    "--max-chars",
    default=240,
    show_default=True,
    type=int,
    help="Maximum characters per returned excerpt.",
)
@click.option("--json", "output_json", is_flag=True, default=False, help="Emit JSON.")
@handle_errors
def docs_search(
    query: str,
    doc_ref: str | None,
    limit: int,
    max_chars: int,
    output_json: bool,
) -> None:
    """Search bundled documentation with ranked, bounded excerpts."""

    from cruxible_core import __version__

    resolved_doc: str | None = None
    if doc_ref is not None:
        try:
            resolved_doc = get_bundled_doc(doc_ref).slug
        except DocLookupError as exc:
            raise click.BadParameter(str(exc), param_hint="--doc") from exc

    try:
        hits, total = search_bundled_docs(
            query,
            doc_ref=resolved_doc,
            limit=limit,
            max_chars=max_chars,
        )
    except ValueError as exc:
        raise click.BadParameter(str(exc)) from exc

    if output_json:
        _emit_json(
            {
                "version": __version__,
                "query": query,
                "doc": resolved_doc,
                "limit": limit,
                "max_chars": max_chars,
                "total_matches": total,
                "truncated": total > len(hits),
                "hits": [_search_hit_row(hit) for hit in hits],
            }
        )
        return

    if not hits:
        click.echo(f"No matches for {query!r}.")
        return
    for hit in hits:
        anchor = f"{hit.doc_slug}#{hit.section_slug}" if hit.section_slug else hit.doc_slug
        heading = f" ({hit.section_title})" if hit.section_title else ""
        click.echo(f"{anchor}  L{hit.line} [{hit.match_kind}]{heading}")
        click.echo(f"  {hit.excerpt}")
    if total > len(hits):
        click.echo(f"... showing {len(hits)} of {total} matches (pass --limit or --doc to narrow)")


@docs_group.command("path")
@click.argument("doc", required=False, default=None, metavar="[DOC]")
@click.option("--json", "output_json", is_flag=True, default=False, help="Emit JSON.")
@handle_errors
def docs_path(doc: str | None, output_json: bool) -> None:
    """Print the local filesystem path to bundled documentation."""

    from cruxible_core import __version__

    root = bundled_docs_root().resolve()
    if doc is None:
        if output_json:
            _emit_json({"version": __version__, "root": str(root), "path": str(root)})
            return
        click.echo(str(root))
        return

    try:
        bundled = get_bundled_doc(doc)
    except DocLookupError as exc:
        raise click.BadParameter(str(exc), param_hint="DOC") from exc

    if output_json:
        _emit_json(
            {
                "version": __version__,
                "root": str(root),
                "name": bundled.name,
                "slug": bundled.slug,
                "path": str(bundled.path),
            }
        )
        return
    click.echo(str(bundled.path))
