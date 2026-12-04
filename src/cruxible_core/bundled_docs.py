"""The user-facing Markdown documentation this release ships, read from the wheel or checkout.

The 23 git-tracked top-level Markdown files under ``docs/`` are the single
source. The wheel carries them at ``cruxible_core/bundled_docs/<name>.md``
(Hatch ``force-include`` in ``pyproject.toml``); an editable source checkout
reads ``docs/`` directly. Developer notes under ``docs/dev/`` and web assets
under ``docs/assets/`` are never included.

Nothing here touches the network or a daemon: the docs are offline and
version-locked to the installed ``cruxible`` package.
"""

from __future__ import annotations

import functools
import re
from collections.abc import Sequence
from dataclasses import dataclass
from difflib import get_close_matches
from pathlib import Path
from typing import Literal

#: Canonical sorted filenames of the 23 git-tracked user Markdown docs.
BUNDLED_DOC_NAMES: tuple[str, ...] = (
    "architecture.md",
    "asking-questions.md",
    "building-team-knowledge.md",
    "cli-reference.md",
    "concepts.md",
    "data-and-network.md",
    "documents-and-notes.md",
    "evidence-and-admission.md",
    "evolving-your-vocabulary.md",
    "for-ai-agents.md",
    "hosted-runtime-image.md",
    "index.md",
    "iot-fleet-walkthrough.md",
    "isolated-deployment.md",
    "keeping-knowledge-current.md",
    "kits.md",
    "lines-and-automation.md",
    "mcp-tools.md",
    "project-state-walkthrough.md",
    "quickstart.md",
    "review-and-governance.md",
    "security-walkthrough.md",
    "upgrading.md",
)

#: Where the wheel carries the docs, inside the ``cruxible_core`` package.
BUNDLED_DOCS_DIRECTORY = "bundled_docs"

_FENCE_RE = re.compile(r"^[ \t]{0,3}(`{3,}|~{3,})(.*)$")
_HEADING_RE = re.compile(r"^(#{1,6})[ \t]+(.+?)(?:[ \t]+#+[ \t]*)?$")
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")
_WHITESPACE_RE = re.compile(r"\s+")
_SLUG_STRIP_RE = re.compile(r"[^\w\s-]", re.UNICODE)


class DocBundleError(Exception):
    """A shipped doc is missing or malformed (a broken build, not a user error)."""


class DocLookupError(ValueError):
    """Base error for unknown or ambiguous document/section references."""


class DocNotFoundError(DocLookupError):
    """Raised when a document reference does not match any bundled doc."""


class DocSectionNotFoundError(DocLookupError):
    """Raised when a section query matches no heading in the document."""


class DocSectionAmbiguousError(DocLookupError):
    """Raised when a section query matches more than one heading."""


@dataclass(frozen=True)
class DocSection:
    """One ATX Markdown heading section within a bundled document."""

    level: int
    title: str
    slug: str
    start_line: int
    end_line: int


@dataclass(frozen=True)
class BundledDoc:
    """One bundled user-facing Markdown document."""

    name: str
    slug: str
    title: str
    path: Path
    content: str
    byte_length: int
    line_count: int
    sections: tuple[DocSection, ...]

    @property
    def top_level_sections(self) -> tuple[DocSection, ...]:
        """All level-2 (``##``) headings in document order."""

        return tuple(section for section in self.sections if section.level == 2)


SearchMatchKind = Literal["title", "heading", "body"]


@dataclass(frozen=True)
class DocSearchHit:
    """One ranked, bounded match returned by ``search_bundled_docs``."""

    doc_slug: str
    doc_name: str
    doc_title: str
    section_title: str | None
    section_slug: str | None
    line: int
    match_kind: SearchMatchKind
    excerpt: str


def github_heading_slug(title: str) -> str:
    """Compute a GitHub-style heading anchor slug from a Markdown heading title."""

    text = _MD_LINK_RE.sub(r"\1", title).strip().lower()
    text = text.replace("`", "")
    text = _SLUG_STRIP_RE.sub("", text)
    text = _WHITESPACE_RE.sub("-", text.strip())
    return re.sub(r"-{2,}", "-", text).strip("-")


def _strip_inline_markdown(text: str) -> str:
    plain = _MD_LINK_RE.sub(r"\1", text)
    return plain.replace("`", "").strip()


def _parse_sections(lines: Sequence[str]) -> tuple[DocSection, ...]:
    """Parse ATX Markdown headings outside fenced code blocks with exact line spans."""

    raw_headings: list[tuple[int, str, str, int]] = []
    slug_counts: dict[str, int] = {}
    fence_char: str | None = None
    fence_len = 0

    for lineno, line in enumerate(lines, start=1):
        fence_match = _FENCE_RE.match(line)
        if fence_match is not None:
            marker = fence_match.group(1)
            trailing = fence_match.group(2)
            if fence_char is None:
                if marker[0] == "`" and "`" in trailing:
                    pass
                else:
                    fence_char = marker[0]
                    fence_len = len(marker)
                    continue
            elif marker[0] == fence_char and len(marker) >= fence_len and not trailing.strip():
                fence_char = None
                fence_len = 0
                continue
        if fence_char is not None:
            continue

        heading_match = _HEADING_RE.match(line)
        if heading_match is None:
            continue
        level = len(heading_match.group(1))
        title = heading_match.group(2).strip()
        base_slug = github_heading_slug(title) or f"section-{lineno}"
        count = slug_counts.get(base_slug, 0)
        slug_counts[base_slug] = count + 1
        slug = base_slug if count == 0 else f"{base_slug}-{count}"
        raw_headings.append((level, title, slug, lineno))

    total_lines = len(lines)
    sections: list[DocSection] = []
    for idx, (level, title, slug, start_line) in enumerate(raw_headings):
        end_line = total_lines
        for next_level, _next_title, _next_slug, next_start in raw_headings[idx + 1 :]:
            if next_level <= level:
                end_line = next_start - 1
                break
        sections.append(
            DocSection(
                level=level,
                title=title,
                slug=slug,
                start_line=start_line,
                end_line=end_line,
            )
        )
    return tuple(sections)


def _real_directory(path: Path) -> bool:
    if path.is_symlink():
        raise DocBundleError(f"bundled docs root {path} is a symbolic link")
    return path.is_dir()


def bundled_docs_root() -> Path:
    """The packaged ``bundled_docs/`` folder, else a source checkout's ``docs/``."""

    packaged = Path(__file__).resolve().parent / BUNDLED_DOCS_DIRECTORY
    if _real_directory(packaged):
        return packaged
    checkout = Path(__file__).resolve().parents[2] / "docs"
    if _real_directory(checkout):
        return checkout
    raise DocBundleError(
        f"no bundled docs: neither {packaged} nor {checkout} exists (reinstall cruxible)"
    )


def _read_bundled_doc(root: Path, filename: str) -> BundledDoc:
    path = root / filename
    if path.is_symlink():
        raise DocBundleError(f"{path} is a symbolic link")
    if not path.is_file():
        raise DocBundleError(f"bundled doc {filename!r} is missing at {path}")
    raw = path.read_bytes()
    try:
        content = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise DocBundleError(f"bundled doc {path} is not valid UTF-8") from exc
    lines = content.splitlines()
    sections = _parse_sections(lines)
    slug = filename.removesuffix(".md")
    title = next((sec.title for sec in sections if sec.level == 1), slug)
    return BundledDoc(
        name=filename,
        slug=slug,
        title=title,
        path=path.resolve(),
        content=content,
        byte_length=len(raw),
        line_count=len(lines),
        sections=sections,
    )


@functools.cache
def _load_bundled_docs(root: Path) -> tuple[BundledDoc, ...]:
    return tuple(_read_bundled_doc(root, name) for name in BUNDLED_DOC_NAMES)


def bundled_docs() -> tuple[BundledDoc, ...]:
    """All 23 bundled user Markdown docs, read once per process."""

    return _load_bundled_docs(bundled_docs_root())


def split_doc_ref(ref: str) -> tuple[str, str | None]:
    """Split ``doc#section`` shorthand into ``(doc_ref, section_query)``."""

    cleaned = ref.strip()
    if "#" in cleaned:
        doc_part, section_part = cleaned.split("#", 1)
        return doc_part.strip(), section_part.strip() or None
    return cleaned, None


def get_bundled_doc(ref: str) -> BundledDoc:
    """Resolve a bundled doc by slug (``lines-and-automation``) or filename (``.md``)."""

    raw_doc, _section = split_doc_ref(ref)
    normalized = raw_doc.strip().removeprefix("docs/").removesuffix(".md").lower()
    docs = bundled_docs()
    for doc in docs:
        if doc.slug == normalized or doc.name.lower() == raw_doc.strip().lower():
            return doc
    slugs = [doc.slug for doc in docs]
    nearest = get_close_matches(normalized, slugs, n=3, cutoff=0.4)
    hint = f" Closest: {', '.join(nearest)}." if nearest else ""
    raise DocNotFoundError(
        f"unknown doc {ref!r}.{hint} Available docs ({len(slugs)}): {', '.join(slugs)}"
    )


def doc_sections(doc: BundledDoc, *, max_level: int | None = None) -> tuple[DocSection, ...]:
    """Return parsed heading sections for ``doc``, optionally capped at ``max_level``."""

    if max_level is None:
        return doc.sections
    return tuple(section for section in doc.sections if section.level <= max_level)


def _format_section_choices(sections: Sequence[DocSection], *, limit: int = 30) -> str:
    shown = sections[:limit]
    formatted = ", ".join(f"{section.slug} (L{section.start_line})" for section in shown)
    if len(sections) > limit:
        formatted += f", ... (+{len(sections) - limit} more)"
    return formatted


def _resolve_section(doc: BundledDoc, section_query: str) -> DocSection:
    query = section_query.strip()
    if not query:
        raise DocSectionNotFoundError(
            f"empty section query for {doc.slug}; run `cruxible docs show {doc.slug} --sections`"
        )
    query_lower = query.lower()
    query_slug = github_heading_slug(query)
    sections = doc.sections

    exact_slug = [section for section in sections if section.slug == query_lower]
    if len(exact_slug) == 1:
        return exact_slug[0]

    exact_title = [
        section
        for section in sections
        if section.title.strip().lower() == query_lower
        or _strip_inline_markdown(section.title).lower() == query_lower
        or (query_slug and section.slug == query_slug)
    ]
    if len(exact_title) == 1:
        return exact_title[0]
    if len(exact_title) > 1:
        choices = _format_section_choices(exact_title)
        raise DocSectionAmbiguousError(
            f"section {section_query!r} in {doc.slug} is ambiguous: {choices}. "
            f"Pass an exact slug or run `cruxible docs show {doc.slug} --sections`."
        )

    substring_matches = [
        section
        for section in sections
        if query_lower in section.slug
        or query_lower in section.title.lower()
        or query_lower in _strip_inline_markdown(section.title).lower()
        or (query_slug and query_slug in section.slug)
    ]
    if len(substring_matches) == 1:
        return substring_matches[0]
    if len(substring_matches) > 1:
        choices = _format_section_choices(substring_matches)
        raise DocSectionAmbiguousError(
            f"section {section_query!r} in {doc.slug} matched {len(substring_matches)} sections: "
            f"{choices}. Pass an exact slug or run `cruxible docs show {doc.slug} --sections`."
        )

    outline = doc_sections(doc, max_level=3)
    available = _format_section_choices(outline)
    raise DocSectionNotFoundError(
        f"section {section_query!r} not found in {doc.slug}. "
        f"Available sections: {available}. "
        f"Run `cruxible docs show {doc.slug} --sections` to list all headings."
    )


def slice_doc_section(doc: BundledDoc, section_query: str) -> tuple[DocSection, str]:
    """Extract one heading section from ``doc`` down to the next equal/shallower heading."""

    section = _resolve_section(doc, section_query)
    lines = doc.content.splitlines()
    sliced = lines[section.start_line - 1 : section.end_line]
    while sliced and not sliced[-1].strip():
        sliced.pop()
    return section, "\n".join(sliced) + ("\n" if sliced else "")


def _bound_excerpt(text: str, terms: Sequence[str], *, max_chars: int) -> str:
    collapsed = _WHITESPACE_RE.sub(" ", text).strip()
    if len(collapsed) <= max_chars:
        return collapsed
    lowered = collapsed.lower()
    first_pos = len(collapsed)
    for term in terms:
        idx = lowered.find(term)
        if 0 <= idx < first_pos:
            first_pos = idx
    if first_pos == len(collapsed):
        first_pos = 0

    budget = max(max_chars, 20)
    lead = max(0, first_pos - budget // 3)
    start = lead
    end = start + budget
    if end > len(collapsed):
        end = len(collapsed)
        start = max(0, end - budget)

    prefix = "..." if start > 0 else ""
    suffix = "..." if end < len(collapsed) else ""
    inner_budget = budget - len(prefix) - len(suffix)
    if inner_budget <= 0:
        return collapsed[:budget]
    snippet = collapsed[start : start + inner_budget].strip()
    result = f"{prefix}{snippet}{suffix}"
    if len(result) > budget:
        result = result[: max(0, budget - 3)].rstrip() + "..."
    return result


def _enclosing_sections_by_line(doc: BundledDoc) -> list[DocSection | None]:
    """Map 1-indexed line number to its innermost enclosing ``DocSection``."""

    enclosing: list[DocSection | None] = [None] * (doc.line_count + 1)
    by_start: dict[int, DocSection] = {section.start_line: section for section in doc.sections}
    current: DocSection | None = None
    for lineno in range(1, doc.line_count + 1):
        started = by_start.get(lineno)
        if started is not None:
            current = started
        enclosing[lineno] = current
    return enclosing


def _all_terms_present(haystack: str, terms: Sequence[str]) -> bool:
    return all(term in haystack for term in terms)


def search_bundled_docs(
    query: str,
    *,
    doc_ref: str | None = None,
    limit: int = 10,
    max_chars: int = 240,
) -> tuple[tuple[DocSearchHit, ...], int]:
    """Search bundled docs with multi-word matching, ranking, and bounded excerpts.

    Returns ``(hits, total_matches)`` where ``hits`` is truncated to ``limit``.
    Heading and title matches rank ahead of body matches.
    """

    terms = tuple(term for term in query.strip().lower().split() if term)
    if not terms:
        raise ValueError("search query must not be empty")
    if limit < 1:
        raise ValueError("limit must be at least 1")
    if max_chars < 20:
        raise ValueError("max_chars must be at least 20")

    phrase = " ".join(terms)
    targets = (get_bundled_doc(doc_ref),) if doc_ref is not None else bundled_docs()

    # Candidate tuple: (rank_tuple, doc_slug, line, DocSearchHit)
    # Higher rank_tuple sorts earlier; ties break by (doc_slug, line).
    candidates: list[tuple[tuple[int, int, int], str, int, DocSearchHit]] = []

    for doc in targets:
        lines = doc.content.splitlines()
        enclosing = _enclosing_sections_by_line(doc)
        heading_lines = {section.start_line for section in doc.sections}
        seen_lines: set[int] = set()

        # 1. Document title / slug match
        title_haystack = f"{doc.title} {doc.slug}".lower()
        if _all_terms_present(title_haystack, terms):
            title_section = next((s for s in doc.sections if s.level == 1), None)
            title_line = title_section.start_line if title_section is not None else 1
            exact = 1 if phrase in title_haystack else 0
            candidates.append(
                (
                    (3, exact, 1),
                    doc.slug,
                    title_line,
                    DocSearchHit(
                        doc_slug=doc.slug,
                        doc_name=doc.name,
                        doc_title=doc.title,
                        section_title=title_section.title if title_section else doc.title,
                        section_slug=title_section.slug if title_section else None,
                        line=title_line,
                        match_kind="title",
                        excerpt=_bound_excerpt(f"# {doc.title}", terms, max_chars=max_chars),
                    ),
                )
            )
            seen_lines.add(title_line)

        # 2. Section heading matches
        for section in doc.sections:
            if section.start_line in seen_lines:
                continue
            heading_haystack = f"{section.title} {section.slug}".lower()
            if _all_terms_present(heading_haystack, terms):
                exact = 1 if phrase in heading_haystack else 0
                raw_heading = lines[section.start_line - 1]
                candidates.append(
                    (
                        (2, exact, 1),
                        doc.slug,
                        section.start_line,
                        DocSearchHit(
                            doc_slug=doc.slug,
                            doc_name=doc.name,
                            doc_title=doc.title,
                            section_title=section.title,
                            section_slug=section.slug,
                            line=section.start_line,
                            match_kind="heading",
                            excerpt=_bound_excerpt(raw_heading, terms, max_chars=max_chars),
                        ),
                    )
                )
                seen_lines.add(section.start_line)

        # 3. Body paragraph / line matches (paragraphs bridge hard-wrapped lines)
        para_start: int | None = None
        para_lines: list[tuple[int, str]] = []
        para_section: DocSection | None = None

        def flush_paragraph() -> None:
            if not para_lines or para_start is None:
                return
            joined = " ".join(text.strip() for _, text in para_lines)
            joined_lower = joined.lower()
            if not _all_terms_present(joined_lower, terms):
                return
            best_line = para_lines[0][0]
            same_line = 0
            exact_phrase = 1 if phrase in joined_lower else 0
            for lineno, text in para_lines:
                line_lower = text.lower()
                if phrase in line_lower:
                    best_line = lineno
                    same_line = 1
                    exact_phrase = 1
                    break
                if _all_terms_present(line_lower, terms):
                    best_line = lineno
                    same_line = 1
                    break
            else:
                for lineno, text in para_lines:
                    line_lower = text.lower()
                    if any(term in line_lower for term in terms):
                        best_line = lineno
                        break
            if best_line in seen_lines:
                return
            seen_lines.add(best_line)
            sec = enclosing[best_line]
            candidates.append(
                (
                    (1, exact_phrase, same_line),
                    doc.slug,
                    best_line,
                    DocSearchHit(
                        doc_slug=doc.slug,
                        doc_name=doc.name,
                        doc_title=doc.title,
                        section_title=sec.title if sec else None,
                        section_slug=sec.slug if sec else None,
                        line=best_line,
                        match_kind="body",
                        excerpt=_bound_excerpt(joined, terms, max_chars=max_chars),
                    ),
                )
            )

        for lineno, line in enumerate(lines, start=1):
            sec = enclosing[lineno]
            if lineno in heading_lines or not line.strip():
                flush_paragraph()
                para_start = None
                para_lines = []
                para_section = None
                continue
            if para_section is not None and sec != para_section:
                flush_paragraph()
                para_start = None
                para_lines = []
            if para_start is None:
                para_start = lineno
            para_section = sec
            para_lines.append((lineno, line))
        flush_paragraph()

    candidates.sort(key=lambda item: (-item[0][0], -item[0][1], -item[0][2], item[1], item[2]))

    # Across all docs, keep results diverse by capping hits per section to 2.
    filtered: list[DocSearchHit] = []
    if doc_ref is None:
        per_section: dict[tuple[str, str | None], int] = {}
        for _rank, _slug, _line, hit in candidates:
            key = (hit.doc_slug, hit.section_slug)
            count = per_section.get(key, 0)
            if count >= 2:
                continue
            per_section[key] = count + 1
            filtered.append(hit)
    else:
        filtered = [hit for _rank, _slug, _line, hit in candidates]

    return tuple(filtered[:limit]), len(filtered)


__all__ = [
    "BUNDLED_DOCS_DIRECTORY",
    "BUNDLED_DOC_NAMES",
    "BundledDoc",
    "DocBundleError",
    "DocLookupError",
    "DocNotFoundError",
    "DocSearchHit",
    "DocSection",
    "DocSectionAmbiguousError",
    "DocSectionNotFoundError",
    "SearchMatchKind",
    "bundled_docs",
    "bundled_docs_root",
    "doc_sections",
    "get_bundled_doc",
    "github_heading_slug",
    "search_bundled_docs",
    "slice_doc_section",
    "split_doc_ref",
]
