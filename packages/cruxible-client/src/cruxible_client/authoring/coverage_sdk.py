"""High-level SDK coverage resolution (``cx.coverage(...)``) and file bundle workflows.

Shares CLI binding, observation, verification, and file-bundle compilation semantics
without importing daemon-internal packages (client-only boundary).
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, TypeAlias, cast

from cruxible_client._safe_files import read_regular_file
from cruxible_client.authoring.files import (
    WorkspaceFileError,
    compile_client_file_context,
    load_file_catalog,
    mapped_root_aliases,
    resolve_propose_file,
    root_aliases,
)
from cruxible_client.authoring.sdk_types import SourceSelectionError
from cruxible_client.authoring.selectors import (
    EvidenceSelection,
    FileSelector,
    WorkspaceFiles,
    _line_count,
    _line_starts,
)
from cruxible_client.authoring.source_file import (
    load_local_root_aliases,
    load_source_file,
    resolve_workspace_sources,
)
from cruxible_client.authoring.workspace import _manifest_observation
from cruxible_client.contracts._root import CoverageResult, FileCheckResult, ProposalInspection
from cruxible_client.contracts.errors import CruxibleError
from cruxible_client.contracts.file_catalog import FileCatalog, FileCompilationBundle
from cruxible_client.contracts.projection import AcceptedCoordinate
from cruxible_client.contracts.read_values import ClaimLine
from cruxible_client.contracts.workspace_layout import workspace_path
from cruxible_client.contracts.write import WriteAccept, write_accept

if TYPE_CHECKING:  # pragma: no cover - typing only
    from cruxible_client.authoring.sdk import Cruxible, Proposal

CoverageHealth: TypeAlias = Literal["complete", "partial", "stale", "denied", "unavailable"]
CoverageMatchState: TypeAlias = Literal["exact", "drifted", "candidate", "none"]
CoverageCardMatchState: TypeAlias = Literal["exact", "drifted", "candidate"]
CoverageTargetAtom: TypeAlias = str | Path | EvidenceSelection | FileSelector
CoverageTarget: TypeAlias = CoverageTargetAtom | Sequence[CoverageTargetAtom]

_RANGE_SUFFIX_RE = re.compile(r"^(?P<path>.+?):(?P<start>[1-9][0-9]*)(?:-(?P<end>[1-9][0-9]*))?$")
_MATCH_STATE_ORDER: Mapping[str, int] = {"drifted": 0, "exact": 1, "candidate": 2}


class CoverageSdkError(CruxibleError, ValueError):
    """A high-level SDK coverage request could not be bound or observed deterministically."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        repair_line: str | None = None,
    ) -> None:
        self.error_code = code
        self.code = code
        self.detail = message
        self.repair_line = repair_line
        suffix = f" Repair: {repair_line}" if repair_line else ""
        super().__init__(f"{code}: {message}{suffix}")


@dataclass(frozen=True)
class CoverageCompleteness:
    """Global scan completeness, span/card budget, access omission, and watcher health."""

    global_scan_complete: bool
    truncation_reason_codes: tuple[str, ...]
    watcher_health: str
    absence_is_factual: bool
    only_observed_sources: bool = True
    health: str = "complete"
    omitted_card_count: int = 0
    truncated_facets: tuple[str, ...] = ()
    omitted_for_access: tuple[str, ...] = ()
    span_healths: tuple[str, ...] = ()
    span_truncated_facets: tuple[str, ...] = ()
    span_reason_codes: tuple[str, ...] = ()

    @property
    def complete(self) -> bool:
        return (
            self.global_scan_complete
            and self.health == "complete"
            and not self.truncation_reason_codes
            and not self.truncated_facets
            and not self.omitted_for_access
            and self.omitted_card_count == 0
            and all(h == "complete" for h in self.span_healths)
            and not self.span_truncated_facets
            and not self.span_reason_codes
        )

    @property
    def observed_sources_complete(self) -> bool:
        """True when observed sources scanned completely with no omitted cards or degradation."""
        if self.complete:
            return True
        if (
            not self.only_observed_sources
            or self.omitted_card_count > 0
            or bool(self.omitted_for_access)
            or bool(self.span_truncated_facets)
            or self.health not in ("complete", "partial")
            or any(h not in ("complete", "partial") for h in self.span_healths)
        ):
            return False
        all_reasons = set(self.truncation_reason_codes) | set(self.span_reason_codes)
        return all_reasons == {"evidence_index_truncated"}

    def __bool__(self) -> bool:
        return self.complete

    def to_dict(self) -> dict[str, Any]:
        return {
            "complete": self.complete,
            "observed_sources_complete": self.observed_sources_complete,
            "global_scan_complete": self.global_scan_complete,
            "health": self.health,
            "omitted_card_count": self.omitted_card_count,
            "truncation_reason_codes": list(self.truncation_reason_codes),
            "truncated_facets": list(self.truncated_facets),
            "omitted_for_access": list(self.omitted_for_access),
            "span_healths": list(self.span_healths),
            "span_truncated_facets": list(self.span_truncated_facets),
            "span_reason_codes": list(self.span_reason_codes),
            "watcher_health": self.watcher_health,
            "absence_is_factual": self.absence_is_factual,
            "only_observed_sources": self.only_observed_sources,
        }


@dataclass(frozen=True)
class CoverageSummary:
    """Counts across returned coverage spans."""

    exact: int
    drifted: int
    candidate: int
    none: int
    returned_spans: int
    omitted_card_count: int = 0

    def to_dict(self) -> dict[str, int]:
        return {
            "exact": self.exact,
            "drifted": self.drifted,
            "candidate": self.candidate,
            "none": self.none,
            "returned_spans": self.returned_spans,
            "omitted_card_count": self.omitted_card_count,
        }


@dataclass(frozen=True)
class CoverageClaim:
    """One accepted Claim affected by or citing the observed files/passages."""

    claim_id: str
    subject: str | None
    field: str | None
    value: Any
    qualifier: str | None
    match_state: CoverageCardMatchState
    source_id: str
    path: str | None
    capture_digests: tuple[str, ...] = ()
    citation_ids: tuple[str, ...] = ()
    start_line: int | None = None
    end_line: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "claim_id": self.claim_id,
            "subject": self.subject,
            "field": self.field,
            "value": self.value,
            "qualifier": self.qualifier,
            "match_state": self.match_state,
            "source_id": self.source_id,
            "path": self.path,
            "capture_digests": list(self.capture_digests),
            "citation_ids": list(self.citation_ids),
            "start_line": self.start_line,
            "end_line": self.end_line,
        }


@dataclass(frozen=True)
class CoverageCitedPassage:
    """One cited passage occurrence observed in the inspected sources."""

    source_id: str
    plane: Literal["ledger", "external"]
    path: str | None
    match_state: CoverageCardMatchState
    claim_ids: tuple[str, ...]
    capture_digests: tuple[str, ...]
    expected_commitment_digest: str
    observed_commitment_digest: str | None = None
    occurrence_identity_digest: str | None = None
    start_byte: int | None = None
    end_byte: int | None = None
    start_line: int | None = None
    end_line: int | None = None
    dependent_claim_count: int | None = None
    reason_codes: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_id": self.source_id,
            "plane": self.plane,
            "path": self.path,
            "match_state": self.match_state,
            "claim_ids": list(self.claim_ids),
            "capture_digests": list(self.capture_digests),
            "expected_commitment_digest": self.expected_commitment_digest,
            "observed_commitment_digest": self.observed_commitment_digest,
            "occurrence_identity_digest": self.occurrence_identity_digest,
            "start_byte": self.start_byte,
            "end_byte": self.end_byte,
            "start_line": self.start_line,
            "end_line": self.end_line,
            "dependent_claim_count": self.dependent_claim_count,
            "reason_codes": list(self.reason_codes),
        }


@dataclass(frozen=True)
class CoverageSpan:
    """One resolved source or selection span in a :class:`CoverageReport`."""

    source_id: str
    plane: Literal["ledger", "external"]
    path: str | None
    selection_start_byte: int | None
    selection_end_byte: int | None
    match_state: CoverageMatchState
    health: CoverageHealth
    absence_is_factual: bool
    cards: tuple[CoverageCitedPassage, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_id": self.source_id,
            "plane": self.plane,
            "path": self.path,
            "selection_start_byte": self.selection_start_byte,
            "selection_end_byte": self.selection_end_byte,
            "match_state": self.match_state,
            "health": self.health,
            "absence_is_factual": self.absence_is_factual,
            "cards": [card.to_dict() for card in self.cards],
        }


@dataclass(frozen=True)
class CoverageReport:
    """Typed coverage report returned by ``cx.coverage(...)``.

    Exposes ``affected_claims``, ``cited_passages``, ``completeness``, and ``health``
    alongside the exact frozen ``result`` payload (matching ``cruxible coverage resolve --json``).
    """

    coordinate: AcceptedCoordinate
    health: CoverageHealth
    completeness: CoverageCompleteness
    summary: CoverageSummary
    affected_claims: tuple[CoverageClaim, ...]
    cited_passages: tuple[CoverageCitedPassage, ...]
    spans: tuple[CoverageSpan, ...]
    claims: tuple[ClaimLine, ...]
    result: dict[str, Any]
    epoch: int | None = None
    index_digest: str | None = None
    overlay_digest: str | None = None
    manifest_digest: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "coordinate": self.coordinate.model_dump(mode="json"),
            "health": self.health,
            "completeness": self.completeness.to_dict(),
            "summary": self.summary.to_dict(),
            "affected_claims": [c.to_dict() for c in self.affected_claims],
            "cited_passages": [p.to_dict() for p in self.cited_passages],
            "spans": [s.to_dict() for s in self.spans],
            "epoch": self.epoch,
        }

    def __str__(self) -> str:
        return (
            f"CoverageReport(health={self.health}, "
            f"complete={self.completeness.complete}, "
            f"exact={self.summary.exact}, drifted={self.summary.drifted}, "
            f"candidate={self.summary.candidate}, none={self.summary.none}, "
            f"affected_claims={len(self.affected_claims)}, "
            f"cited_passages={len(self.cited_passages)})"
        )

    def __repr__(self) -> str:
        return str(self)


def _sha256_tagged(content: bytes) -> str:
    return "sha256:" + hashlib.sha256(content).hexdigest()


def _parse_binding_spec(path: str, value: str) -> tuple[Literal["ledger", "external"], str]:
    plane, sep, identity = value.partition(":")
    if not sep or plane not in {"ledger", "external"} or not identity:
        raise CoverageSdkError(
            "cruxible.coverage.invalid_binding",
            f"binding for {path!r} must be 'external:<source_id>' or 'ledger:<path>', "
            f"got {value!r}",
            repair_line="Pass bindings={'path/to/file': 'external:<source_id>'}.",
        )
    return cast(Literal["ledger", "external"], plane), identity


def _normalize_relative_posix(raw: str | Path, *, root: Path) -> str:
    candidate = Path(raw).expanduser()
    resolved = candidate.resolve() if candidate.is_absolute() else (root / candidate).resolve()
    if resolved == root or not resolved.is_relative_to(root):
        raise CoverageSdkError(
            "cruxible.coverage.path_outside_workspace",
            f"working path escapes the workspace root: {raw!s}",
            repair_line="Pass a file path inside the workspace root.",
        )
    return resolved.relative_to(root).as_posix()


def _selection_for_lines(
    content: bytes, *, start_line: int, end_line: int, label: str
) -> tuple[int, int]:
    if start_line < 1 or end_line < start_line:
        raise SourceSelectionError(
            f"{label}: lines {start_line}-{end_line} must be a 1-based increasing range"
        )
    total = _line_count(content)
    if not content or end_line > total:
        raise SourceSelectionError(
            f"{label}: lines {start_line}-{end_line} exceed the file's {total} lines"
        )
    starts = _line_starts(content, up_to_line=end_line)
    start_byte = starts[start_line - 1]
    end_byte = starts[end_line] if end_line < len(starts) else len(content)
    if end_byte <= start_byte:
        raise SourceSelectionError(
            f"{label}: lines {start_line}-{end_line} must cover at least one byte"
        )
    return start_byte, end_byte


def _flatten_targets(targets: Sequence[CoverageTarget]) -> list[CoverageTargetAtom]:
    out: list[CoverageTargetAtom] = []
    for item in targets:
        if isinstance(item, (str, Path, EvidenceSelection, FileSelector)):
            out.append(item)
        elif isinstance(item, Sequence) and not isinstance(item, (bytes, bytearray)):
            for sub in item:
                if not isinstance(sub, (str, Path, EvidenceSelection, FileSelector)):
                    raise TypeError(
                        "cx.coverage() expects paths, EvidenceSelection, FileSelector, "
                        f"or sequences thereof; got {type(sub).__name__}"
                    )
                out.append(sub)
        else:
            raise TypeError(
                "cx.coverage() expects paths, EvidenceSelection, FileSelector, "
                f"or sequences thereof; got {type(item).__name__}"
            )
    return out


def _collect_declared_bindings(
    cx: Cruxible,
    *,
    root: Path,
    source_at: AcceptedCoordinate | str | None,
    explicit_bindings: Mapping[str, str] | None,
) -> tuple[dict[str, tuple[Literal["ledger", "external"], str]], dict[str, tuple[str, Path]]]:
    """Collect declared path -> (plane, identity) bindings matching CLI/workspace precedence."""
    bindings_by_path: dict[str, tuple[Literal["ledger", "external"], str]] = {}

    # 1. Governed workspace sources from ledger / local source file.
    resolved_sources = resolve_workspace_sources(
        root,
        client=cx._client,
        instance_id=cx._instance_id,
        at=source_at,
    )
    for sid, (_shown, local_p) in sorted(resolved_sources.items()):
        if local_p.is_relative_to(root):
            rel = local_p.relative_to(root).as_posix()
            bindings_by_path[rel] = ("external", sid)

    # 2. Local file catalog bindings (skipping modern files.yaml when pinned, matching cx.file).
    for catalog_path in (workspace_path(root, "files.yaml"), root / "files.yaml"):
        if not catalog_path.is_file():
            continue
        if cx._pinned:
            try:
                _entries, is_legacy = load_source_file(catalog_path)
            except Exception:  # noqa: BLE001
                is_legacy = False
            if not is_legacy:
                break
        try:
            catalog_bindings = WorkspaceFiles(root).coverage_bindings()
        except SourceSelectionError:
            catalog_bindings = {}
        for rel_path, spec in catalog_bindings.items():
            bindings_by_path.setdefault(rel_path, _parse_binding_spec(rel_path, spec))
        break

    # 3. Explicit caller bindings override path by path.
    if explicit_bindings is not None:
        for raw_path, spec in explicit_bindings.items():
            rel = _normalize_relative_posix(raw_path, root=root)
            bindings_by_path[rel] = _parse_binding_spec(rel, str(spec))

    # Enforce uniqueness: a logical source may be bound to at most one working path.
    seen_sources: dict[tuple[str, str], str] = {}
    for rel_path, source_key in sorted(bindings_by_path.items()):
        existing = seen_sources.get(source_key)
        if existing is not None and existing != rel_path:
            raise CoverageSdkError(
                "cruxible.coverage.duplicate_source_binding",
                f"logical source {source_key[0]}:{source_key[1]} is bound to multiple paths "
                f"({existing!r} and {rel_path!r})",
                repair_line="Bind each logical source to at most one workspace path.",
            )
        seen_sources[source_key] = rel_path

    return bindings_by_path, dict(resolved_sources)


def _claim_id_from_address(address: Mapping[str, Any]) -> str | None:
    artifact_path = address.get("artifact_path")
    if not isinstance(artifact_path, str):
        return None
    name = artifact_path.rsplit("/", 1)[-1].removesuffix(".json")
    return name if name.startswith("CLM-") else None


def _build_coverage_report(
    raw_cov: CoverageResult,
    *,
    paths_by_source: Mapping[tuple[str, str], str],
    only_observed_sources: bool = True,
) -> CoverageReport:
    payload = raw_cov.result
    claims_by_id: dict[str, ClaimLine] = {}
    for line in raw_cov.claims:
        cid = line.claim.removeprefix("Claim:")
        claims_by_id[cid] = line

    raw_summary = payload.get("summary") or {}
    summary = CoverageSummary(
        exact=int(raw_summary.get("exact", 0)),
        drifted=int(raw_summary.get("drifted", 0)),
        candidate=int(raw_summary.get("candidate", 0)),
        none=int(raw_summary.get("none", 0)),
        returned_spans=int(raw_summary.get("returned_spans", 0)),
        omitted_card_count=int(raw_summary.get("omitted_card_count", 0)),
    )

    health = cast(CoverageHealth, str(payload.get("health", "unavailable")))
    global_scan_complete = bool(payload.get("global_scan_complete", False))
    truncation_reasons = tuple(str(r) for r in (payload.get("truncation_reason_codes") or ()))
    watcher_health = str(payload.get("watcher_health", "absent"))

    spans_out: list[CoverageSpan] = []
    passages_out: list[CoverageCitedPassage] = []
    # Aggregate affected claims across cards, prioritizing drifted > exact > candidate.
    claim_agg: dict[str, dict[str, Any]] = {}
    all_absence_factual = True

    for raw_span in payload.get("spans") or ():
        if not isinstance(raw_span, Mapping):
            continue
        req = raw_span.get("request") or {}
        src = req.get("source") or {}
        plane = cast(Literal["ledger", "external"], str(src.get("plane", "external")))
        source_id = str(src.get("identity", ""))
        path = paths_by_source.get((plane, source_id))
        sel = req.get("selection")
        sel_start = (
            int(sel["start_byte"]) if isinstance(sel, Mapping) and "start_byte" in sel else None
        )
        sel_end = int(sel["end_byte"]) if isinstance(sel, Mapping) and "end_byte" in sel else None
        span_state = cast(CoverageMatchState, str(raw_span.get("match_state", "none")))
        span_health = cast(CoverageHealth, str(raw_span.get("health", health)))
        absence_factual = bool(raw_span.get("absence_is_factual", False))
        if span_state == "none" and not absence_factual:
            all_absence_factual = False

        span_cards: list[CoverageCitedPassage] = []
        for raw_card in raw_span.get("cards") or ():
            if not isinstance(raw_card, Mapping):
                continue
            card_state = cast(CoverageCardMatchState, str(raw_card.get("match_state", "candidate")))
            card_src = raw_card.get("observed_source") or src
            card_plane = cast(Literal["ledger", "external"], str(card_src.get("plane", plane)))
            card_source_id = str(card_src.get("identity", source_id))
            card_path = paths_by_source.get((card_plane, card_source_id), path)
            overlay = raw_card.get("line_overlay")
            start_byte = (
                int(overlay["start_byte"])
                if isinstance(overlay, Mapping) and "start_byte" in overlay
                else None
            )
            end_byte = (
                int(overlay["end_byte"])
                if isinstance(overlay, Mapping) and "end_byte" in overlay
                else None
            )
            start_line = (
                int(overlay["start_line"])
                if isinstance(overlay, Mapping) and "start_line" in overlay
                else None
            )
            end_line = (
                int(overlay["end_line"])
                if isinstance(overlay, Mapping) and "end_line" in overlay
                else None
            )

            card_claim_ids: list[str] = []
            for addr in raw_card.get("claim_addresses") or ():
                if isinstance(addr, Mapping):
                    addr_cid = _claim_id_from_address(addr)
                    if addr_cid is not None and addr_cid not in card_claim_ids:
                        card_claim_ids.append(addr_cid)
            capture_digests = tuple(str(d) for d in (raw_card.get("capture_digests") or ()))
            reason_codes = tuple(str(r) for r in (raw_card.get("reason_codes") or ()))

            # Map per-claim citation ids from citation_associations when present.
            cits_by_claim: dict[str, set[str]] = {}
            caps_by_claim: dict[str, set[str]] = {}
            for assoc in raw_card.get("citation_associations") or ():
                if not isinstance(assoc, Mapping):
                    continue
                addr = assoc.get("claim_address")
                assoc_cid = _claim_id_from_address(addr) if isinstance(addr, Mapping) else None
                if assoc_cid is None:
                    continue
                cap = assoc.get("capture_digest")
                if isinstance(cap, str):
                    caps_by_claim.setdefault(assoc_cid, set()).add(cap)
                ref = assoc.get("reference")
                if isinstance(ref, Mapping) and isinstance(ref.get("citation_id"), str):
                    cits_by_claim.setdefault(assoc_cid, set()).add(ref["citation_id"])

            passage = CoverageCitedPassage(
                source_id=card_source_id,
                plane=card_plane,
                path=card_path,
                match_state=card_state,
                claim_ids=tuple(card_claim_ids),
                capture_digests=capture_digests,
                expected_commitment_digest=str(raw_card.get("expected_commitment_digest", "")),
                observed_commitment_digest=(
                    str(raw_card["observed_commitment_digest"])
                    if raw_card.get("observed_commitment_digest") is not None
                    else None
                ),
                occurrence_identity_digest=(
                    str(raw_card["occurrence_identity_digest"])
                    if raw_card.get("occurrence_identity_digest") is not None
                    else None
                ),
                start_byte=start_byte,
                end_byte=end_byte,
                start_line=start_line,
                end_line=end_line,
                dependent_claim_count=(
                    int(raw_card["dependent_claim_count"])
                    if raw_card.get("dependent_claim_count") is not None
                    else None
                ),
                reason_codes=reason_codes,
            )
            span_cards.append(passage)
            passages_out.append(passage)

            for cid in card_claim_ids:
                entry = claim_agg.get(cid)
                if entry is None:
                    line_info = claims_by_id.get(cid)
                    if line_info is None:
                        # Fallback to short-prefix lookup when ClaimLine carries CLM-<12 hex>.
                        line_info = next(
                            (
                                cl
                                for key, cl in claims_by_id.items()
                                if cid.startswith(key) or key.startswith(cid)
                            ),
                            None,
                        )
                    claim_agg[cid] = {
                        "claim_id": cid,
                        "subject": None if line_info is None else line_info.subject,
                        "field": None if line_info is None else line_info.field,
                        "value": None if line_info is None else line_info.value,
                        "qualifier": None if line_info is None else line_info.qualifier,
                        "match_state": card_state,
                        "source_id": card_source_id,
                        "path": card_path,
                        "captures": set(caps_by_claim.get(cid) or capture_digests),
                        "citations": set(cits_by_claim.get(cid) or ()),
                        "start_line": start_line,
                        "end_line": end_line,
                    }
                else:
                    if _MATCH_STATE_ORDER[card_state] < _MATCH_STATE_ORDER[entry["match_state"]]:
                        entry["match_state"] = card_state
                        entry["source_id"] = card_source_id
                        entry["path"] = card_path
                        entry["start_line"] = start_line
                        entry["end_line"] = end_line
                    entry["captures"].update(caps_by_claim.get(cid) or capture_digests)
                    entry["citations"].update(cits_by_claim.get(cid) or ())

        spans_out.append(
            CoverageSpan(
                source_id=source_id,
                plane=plane,
                path=path,
                selection_start_byte=sel_start,
                selection_end_byte=sel_end,
                match_state=span_state,
                health=span_health,
                absence_is_factual=absence_factual,
                cards=tuple(span_cards),
            )
        )

    affected_claims = tuple(
        CoverageClaim(
            claim_id=data["claim_id"],
            subject=data["subject"],
            field=data["field"],
            value=data["value"],
            qualifier=data["qualifier"],
            match_state=data["match_state"],
            source_id=data["source_id"],
            path=data["path"],
            capture_digests=tuple(sorted(data["captures"])),
            citation_ids=tuple(sorted(data["citations"])),
            start_line=data["start_line"],
            end_line=data["end_line"],
        )
        for data in sorted(
            claim_agg.values(),
            key=lambda d: (_MATCH_STATE_ORDER[d["match_state"]], d["claim_id"]),
        )
    )

    raw_top_cov = payload.get("coverage")
    top_coverage: Mapping[str, Any] = raw_top_cov if isinstance(raw_top_cov, Mapping) else {}
    top_truncated_facets = tuple(str(f) for f in (top_coverage.get("truncated_facets") or ()))
    top_omitted_for_access = tuple(str(f) for f in (top_coverage.get("omitted_for_access") or ()))
    top_cov_reasons = tuple(str(r) for r in (top_coverage.get("reason_codes") or ()))
    all_truncation_reasons = tuple(sorted(set(truncation_reasons) | set(top_cov_reasons)))

    span_healths: list[str] = []
    span_truncated_facets_set: set[str] = set()
    span_omitted_for_access_set: set[str] = set(top_omitted_for_access)
    span_reason_codes_set: set[str] = set()
    total_span_omitted = 0
    for raw_span in payload.get("spans") or ():
        if not isinstance(raw_span, Mapping):
            continue
        span_healths.append(str(raw_span.get("health", "complete")))
        total_span_omitted += int(raw_span.get("omitted_card_count", 0))
        raw_span_cov = raw_span.get("coverage")
        span_cov: Mapping[str, Any] = raw_span_cov if isinstance(raw_span_cov, Mapping) else {}
        span_truncated_facets_set.update(str(f) for f in (span_cov.get("truncated_facets") or ()))
        span_omitted_for_access_set.update(
            str(f) for f in (span_cov.get("omitted_for_access") or ())
        )
        span_reason_codes_set.update(str(r) for r in (span_cov.get("reason_codes") or ()))

    total_omitted_cards = max(summary.omitted_card_count, total_span_omitted)
    all_spans_complete = all(h == "complete" for h in span_healths)

    completeness = CoverageCompleteness(
        global_scan_complete=global_scan_complete,
        truncation_reason_codes=all_truncation_reasons,
        watcher_health=watcher_health,
        absence_is_factual=(
            all_absence_factual
            and health == "complete"
            and total_omitted_cards == 0
            and all_spans_complete
            and not top_truncated_facets
            and not span_omitted_for_access_set
        ),
        only_observed_sources=only_observed_sources,
        health=health,
        omitted_card_count=total_omitted_cards,
        truncated_facets=top_truncated_facets,
        omitted_for_access=tuple(sorted(span_omitted_for_access_set)),
        span_healths=tuple(span_healths),
        span_truncated_facets=tuple(sorted(span_truncated_facets_set)),
        span_reason_codes=tuple(sorted(span_reason_codes_set)),
    )

    return CoverageReport(
        coordinate=raw_cov.coordinate,
        health=health,
        completeness=completeness,
        summary=summary,
        affected_claims=affected_claims,
        cited_passages=tuple(passages_out),
        spans=tuple(spans_out),
        claims=tuple(raw_cov.claims),
        result=dict(payload),
        epoch=int(payload["epoch"]) if payload.get("epoch") is not None else None,
        index_digest=(
            str(payload["index_digest"]) if payload.get("index_digest") is not None else None
        ),
        overlay_digest=(
            str(payload["overlay_digest"]) if payload.get("overlay_digest") is not None else None
        ),
        manifest_digest=(
            str(payload["manifest_digest"]) if payload.get("manifest_digest") is not None else None
        ),
    )


def resolve_sdk_coverage(
    cx: Cruxible,
    *targets: CoverageTarget,
    bindings: Mapping[str, str] | None = None,
    all_files: bool = False,
    at: AcceptedCoordinate | str | None = None,
    only_observed_sources: bool = True,
) -> CoverageReport:
    """Resolve coverage for paths, selections, or batches against accepted state."""
    root = cx._workspace_root
    resolve_at: AcceptedCoordinate | str | None = at if isinstance(at, str) else cx._read_at(at)
    source_at = cx._resolve_source_at(at) if (at is not None or cx._pinned) else None

    flat_targets = _flatten_targets(targets)
    if not flat_targets and not all_files:
        raise CoverageSdkError(
            "cruxible.coverage.empty_request",
            "cx.coverage() requires at least one path, selection, or all_files=True",
            repair_line=(
                "Pass a file path, cx.file(...).lines(...), a batch of targets, or all_files=True."
            ),
        )

    bindings_by_path, resolved_sources = _collect_declared_bindings(
        cx,
        root=root,
        source_at=source_at,
        explicit_bindings=bindings,
    )
    paths_by_source: dict[tuple[str, str], str] = {
        source_key: rel_path for rel_path, source_key in bindings_by_path.items()
    }

    # Accumulate per logical source: whole-source beats windows; multiple windows collapse.
    source_contents: dict[tuple[Literal["ledger", "external"], str], bytes] = {}
    whole_sources: set[tuple[Literal["ledger", "external"], str]] = set()
    window_map: dict[tuple[Literal["ledger", "external"], str], set[tuple[int, int]]] = {}

    def _record_content(
        source_key: tuple[Literal["ledger", "external"], str],
        content: bytes,
        rel_path: str | None,
    ) -> None:
        if rel_path is not None:
            paths_by_source.setdefault(source_key, rel_path)
        existing = source_contents.get(source_key)
        if existing is not None and existing != content:
            raise CoverageSdkError(
                "cruxible.coverage.inconsistent_source_snapshot",
                f"source {source_key[0]}:{source_key[1]} was observed with conflicting bytes "
                "within one coverage batch",
                repair_line=(
                    "Reselect the file so every selection in the batch reads the same bytes."
                ),
            )
        source_contents[source_key] = content

    if all_files:
        if not bindings_by_path:
            raise CoverageSdkError(
                "cruxible.coverage.no_bindings",
                "coverage with all_files=True found no declared workspace source bindings",
                repair_line=(
                    "Register files with cx.sources.add(path) / cx.files.add(...) "
                    "or pass bindings={...}."
                ),
            )
        for rel_path, source_key in sorted(bindings_by_path.items()):
            file_path = (root / rel_path).resolve()
            try:
                content = read_regular_file(file_path)
            except OSError as exc:
                raise CoverageSdkError(
                    "cruxible.coverage.unreadable_path",
                    f"working path could not be read: {rel_path} ({exc})",
                    repair_line="Verify the workspace file exists and is readable.",
                ) from exc
            _record_content(source_key, content, rel_path)
            whole_sources.add(source_key)

    for target in flat_targets:
        if isinstance(target, EvidenceSelection):
            start_byte, end_byte = target.coverage_window()
            opt_rel_path: str | None = (
                target.path.relative_to(root).as_posix()
                if target.path.is_relative_to(root)
                else None
            )
            target_source_key: tuple[Literal["ledger", "external"], str] = (
                bindings_by_path[opt_rel_path]
                if opt_rel_path is not None and opt_rel_path in bindings_by_path
                else ("external", target.source_id)
            )
            _record_content(target_source_key, target.content, opt_rel_path)
            if target_source_key not in whole_sources:
                window_map.setdefault(target_source_key, set()).add((start_byte, end_byte))
            continue

        if isinstance(target, FileSelector):
            target.verify_fresh()
            opt_rel_path = (
                target.path.relative_to(root).as_posix()
                if target.path.is_relative_to(root)
                else None
            )
            target_source_key = (
                bindings_by_path[opt_rel_path]
                if opt_rel_path is not None and opt_rel_path in bindings_by_path
                else ("external", target.source_id)
            )
            _record_content(target_source_key, target.content, opt_rel_path)
            whole_sources.add(target_source_key)
            window_map.pop(target_source_key, None)
            continue

        # str | Path (supports optional inline PATH:START-END or PATH:LINE shorthand).
        raw_str = str(target)
        line_span: tuple[int, int] | None = None
        path_part = raw_str
        if isinstance(target, str) and ":" in raw_str:
            literal_candidate = Path(raw_str).expanduser()
            literal_exists = (
                literal_candidate.exists()
                if literal_candidate.is_absolute()
                else (root / literal_candidate).exists()
            )
            if not literal_exists:
                matched = _RANGE_SUFFIX_RE.fullmatch(raw_str)
                if matched is not None:
                    path_part = matched.group("path")
                    start_ln = int(matched.group("start"))
                    end_ln = int(matched.group("end") or matched.group("start"))
                    line_span = (start_ln, end_ln)

        # Allow passing a registered source_id directly, matching cx.file(source_id).
        if path_part in resolved_sources and not (root / path_part).exists():
            _shown, file_path = resolved_sources[path_part]
            target_rel_path = (
                file_path.relative_to(root).as_posix()
                if file_path.is_relative_to(root)
                else path_part
            )
            target_source_key = ("external", path_part)
        else:
            target_rel_path = _normalize_relative_posix(path_part, root=root)
            if target_rel_path not in bindings_by_path:
                raise CoverageSdkError(
                    "cruxible.coverage.unbound_path",
                    f"working path has no declared logical source binding: {target_rel_path}. "
                    "Coverage never infers a binding from a filename.",
                    repair_line=(
                        f"Register {target_rel_path!r} with cx.sources.add({target_rel_path!r}) / "
                        "cx.files.add(...) or pass "
                        f"bindings={{{target_rel_path!r}: 'external:<source_id>'}}."
                    ),
                )
            target_source_key = bindings_by_path[target_rel_path]
            file_path = (root / target_rel_path).resolve()

        try:
            content = read_regular_file(file_path)
        except OSError as exc:
            raise CoverageSdkError(
                "cruxible.coverage.unreadable_path",
                f"working path could not be read: {target_rel_path} ({exc})",
                repair_line="Verify the workspace file exists and is readable.",
            ) from exc
        _record_content(target_source_key, content, target_rel_path)
        if line_span is None:
            whole_sources.add(target_source_key)
            window_map.pop(target_source_key, None)
        elif target_source_key not in whole_sources:
            window = _selection_for_lines(
                content,
                start_line=line_span[0],
                end_line=line_span[1],
                label=target_rel_path,
            )
            window_map.setdefault(target_source_key, set()).add(window)

    observations: list[dict[str, Any]] = []
    for source_key in sorted(source_contents):
        plane, identity = source_key
        content = source_contents[source_key]
        selections = (
            []
            if source_key in whole_sources
            else [
                {
                    "tag": "playbill-coverage-selection-v1",
                    "start_byte": start_b,
                    "end_byte": end_b,
                }
                for start_b, end_b in sorted(window_map.get(source_key, ()))
            ]
        )
        observations.append(
            {
                "tag": "playbill-coverage-working-source-observation-v1",
                "source": {
                    "tag": "playbill-logical-source-identity-v1",
                    "plane": plane,
                    "identity": identity,
                },
                "content_base64": base64.b64encode(content).decode("ascii"),
                **_manifest_observation(root, content),
                "content_digest": _sha256_tagged(content),
                "byte_length": len(content),
                "selections": selections,
            }
        )

    # Resolve coordinate argument (string git_oid vs AcceptedCoordinate).
    at_arg: AcceptedCoordinate | dict[str, Any] | None = None
    if isinstance(resolve_at, AcceptedCoordinate):
        at_arg = resolve_at
    elif isinstance(resolve_at, str):
        # Resolve short or full coordinate string to full AcceptedCoordinate via get_batch/head.
        head = cx._client.head(cx._instance_id)
        if head.coordinate.git_oid.startswith(resolve_at):
            at_arg = head.coordinate
        else:
            from cruxible_client.contracts.get_reads import GetBatchRequest

            batch = cx._client.get_batch(
                cx._instance_id,
                request=GetBatchRequest(
                    refs=("ApprovalPolicy:instance",),
                    detail="summary",
                    at=resolve_at,
                    surface="sdk",
                    allow_missing=True,
                ),
            )
            at_arg = batch.coordinate

    raw_result = cx._client.resolve_coverage(
        cx._instance_id,
        observations=observations,
        at=at_arg,
        only_observed_sources=only_observed_sources,
    )
    return _build_coverage_report(
        raw_result,
        paths_by_source=paths_by_source,
        only_observed_sources=only_observed_sources,
    )


# -- High-level File Bundle compile / check / propose -----------------------------------


@dataclass(frozen=True)
class FileBundleAlignment:
    """Alignment state of one catalogued Document against accepted and pending state."""

    name: str
    state: str
    document_id: str | None
    raw: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return dict(self.raw)


@dataclass(frozen=True)
class FileBundleCheckReport:
    """Typed result of ``cx.files.check(...)`` matching ``cruxible files check``."""

    compilation_digest: str
    coordinate: AcceptedCoordinate
    alignments: tuple[FileBundleAlignment, ...]
    bundle: FileCompilationBundle
    raw: FileCheckResult

    @property
    def by_name(self) -> Mapping[str, FileBundleAlignment]:
        return {item.name: item for item in self.alignments}

    def to_dict(self) -> dict[str, Any]:
        return self.raw.model_dump(mode="json")

    def __str__(self) -> str:
        if not self.alignments:
            return "No catalogued Documents to check."
        return "\n".join(f"{item.name}: {item.state}" for item in self.alignments)


@dataclass(frozen=True)
class FileBundleProposalResult:
    """Typed result of ``cx.files.propose(...)`` matching ``cruxible files propose``."""

    file: str
    proposal_name: str
    proposal_id: str | None
    status: str
    refused: bool
    coordinate: AcceptedCoordinate
    bundle: FileCompilationBundle
    inspection: ProposalInspection
    _cx: Cruxible

    def proposal(self) -> Proposal | None:
        """Return a :class:`Proposal` handle when a proposal was admitted."""
        if self.proposal_id is None:
            return None
        return self._cx.proposal(self.proposal_id)

    def to_dict(self) -> dict[str, Any]:
        return self.inspection.model_dump(mode="json")

    def __str__(self) -> str:
        return (
            f"FileBundleProposalResult(file={self.file!r}, status={self.status}, "
            f"proposal_id={self.proposal_id!r}, refused={self.refused})"
        )


def _load_catalog_and_aliases(
    workspace_root: Path,
    *,
    portable_catalog: str | Path | None,
    local_catalog: str | Path | None,
    aliases: Mapping[str, str | Path] | Sequence[str] | None,
    repository_root: str | Path | None,
) -> tuple[FileCatalog, Path, dict[str, Path]]:
    root = (
        Path(repository_root).expanduser().resolve()
        if repository_root is not None
        else workspace_root.expanduser().resolve()
    )
    if portable_catalog is not None:
        p_path = Path(portable_catalog).expanduser()
        if not p_path.is_absolute():
            p_path = root / p_path
        l_path: Path | None = None
        if local_catalog is not None:
            l_path = Path(local_catalog).expanduser()
            if not l_path.is_absolute():
                l_path = root / l_path
        catalog = load_file_catalog(p_path, l_path)
    elif local_catalog is not None:
        raise WorkspaceFileError(
            "local_catalog requires portable_catalog; omit both to discover workspace catalogs"
        )
    else:
        catalog = WorkspaceFiles(root).catalog

    merged_aliases: dict[str, Path] = load_local_root_aliases(root)
    if aliases is not None:
        if isinstance(aliases, Mapping):
            parsed = mapped_root_aliases({k: Path(v).expanduser() for k, v in aliases.items()})
        else:
            parsed = root_aliases(aliases)
        merged_aliases.update(parsed)
    return catalog, root, merged_aliases


def _load_frozen_bundle(
    bundle: FileCompilationBundle | str | Path,
    *,
    root: Path,
) -> FileCompilationBundle:
    if isinstance(bundle, FileCompilationBundle):
        return bundle
    path = Path(bundle).expanduser()
    if not path.is_absolute():
        path = root / path
    raw = json.loads(read_regular_file(path).decode("utf-8"))
    return FileCompilationBundle.model_validate(raw)


def _assert_pinned_response_coordinate(
    cx: Cruxible,
    pinned_coord: AcceptedCoordinate | None,
    returned_coord: AcceptedCoordinate,
    *,
    operation: str,
) -> None:
    """Refuse a response from a newer head if the live head moved after pinned preflight."""
    if pinned_coord is None:
        return
    if (
        returned_coord.git_oid != pinned_coord.git_oid
        or returned_coord.semantic_root != pinned_coord.semantic_root
        or returned_coord.generation_root != pinned_coord.generation_root
        or returned_coord.compiler_digest != pinned_coord.compiler_digest
    ):
        raise cx._pinned_conflict_error(
            returned_coord.git_oid,
            source="live_only",
            operation=operation,
        )


def compile_file_bundle(
    cx: Cruxible,
    *,
    workspace_root: Path,
    portable_catalog: str | Path | None = None,
    local_catalog: str | Path | None = None,
    root_aliases: Mapping[str, str | Path] | Sequence[str] | None = None,
    repository_root: str | Path | None = None,
    documents: Sequence[str] | None = None,
    output: str | Path | None = None,
) -> FileCompilationBundle:
    """Compile catalogued Documents against accepted head into a deterministic bundle."""
    pinned_coord = cx._assert_pinned_is_live_head("cx.files.compile()") if cx._pinned else None
    catalog, root, aliases = _load_catalog_and_aliases(
        workspace_root,
        portable_catalog=portable_catalog,
        local_catalog=local_catalog,
        aliases=root_aliases,
        repository_root=repository_root,
    )
    bundle = compile_client_file_context(
        cx._client,
        cx._instance_id,
        catalog=catalog,
        repository_root=root,
        aliases=aliases,
        documents=documents,
    )
    _assert_pinned_response_coordinate(
        cx,
        pinned_coord,
        bundle.manifest.accepted_base,
        operation="cx.files.compile()",
    )
    if output is not None:
        out_path = Path(output).expanduser()
        if not out_path.is_absolute():
            out_path = root / out_path
        out_path.parent.mkdir(parents=True, exist_ok=True)
        payload_text = json.dumps(bundle.model_dump(mode="json"), indent=2, sort_keys=True) + "\n"
        try:
            with out_path.open("x", encoding="utf-8") as handle:
                handle.write(payload_text)
        except FileExistsError as exc:
            raise WorkspaceFileError(
                f"bundle output path already exists: {out_path}; pass a new path"
            ) from exc
    return bundle


def check_file_bundle(
    cx: Cruxible,
    *,
    workspace_root: Path,
    bundle: FileCompilationBundle | str | Path | None = None,
    portable_catalog: str | Path | None = None,
    local_catalog: str | Path | None = None,
    root_aliases: Mapping[str, str | Path] | Sequence[str] | None = None,
    repository_root: str | Path | None = None,
) -> FileBundleCheckReport:
    """Compare catalogued Documents with accepted and pending state (writes nothing)."""
    pinned_coord = cx._assert_pinned_is_live_head("cx.files.check()") if cx._pinned else None
    bundle_root = (
        Path(repository_root).expanduser().resolve()
        if repository_root is not None
        else workspace_root.expanduser().resolve()
    )
    if bundle is not None:
        if portable_catalog is not None or local_catalog is not None or root_aliases is not None:
            raise WorkspaceFileError(
                "a frozen bundle is checked as written; do not combine bundle= with catalog options"
            )
        compiled = _load_frozen_bundle(bundle, root=bundle_root)
    else:
        compiled = compile_file_bundle(
            cx,
            workspace_root=workspace_root,
            portable_catalog=portable_catalog,
            local_catalog=local_catalog,
            root_aliases=root_aliases,
            repository_root=repository_root,
        )
    raw = cx._client.check_file_bundle(
        cx._instance_id,
        bundle=compiled.model_dump(mode="json"),
    )
    _assert_pinned_response_coordinate(
        cx,
        pinned_coord,
        raw.accepted_coordinate,
        operation="cx.files.check()",
    )
    alignments = tuple(
        FileBundleAlignment(
            name=str(item.get("name", "")),
            state=str(item.get("state", "")),
            document_id=(str(item["document_id"]) if item.get("document_id") is not None else None),
            raw=dict(item),
        )
        for item in raw.alignments
    )
    return FileBundleCheckReport(
        compilation_digest=raw.compilation_digest,
        coordinate=raw.accepted_coordinate,
        alignments=alignments,
        bundle=compiled,
        raw=raw,
    )


def _inspection_refused(inspection: ProposalInspection) -> bool:
    if inspection.status == "would_block":
        return True
    proposal_map = inspection.proposal
    evaluation = proposal_map.get("evaluation") if isinstance(proposal_map, Mapping) else None
    if isinstance(evaluation, Mapping) and evaluation.get("verdict") == "refused":
        return True
    if inspection.outcome is not None and getattr(inspection.outcome, "status", None) == "refused":
        return True
    return False


def propose_file_bundle(
    cx: Cruxible,
    file: str | Path,
    *,
    proposal_name: str,
    workspace_root: Path,
    bundle: FileCompilationBundle | str | Path | None = None,
    accept: WriteAccept | bool = "if_allowed",
    dry_run: bool | None = None,
    at: AcceptedCoordinate | str | None = None,
    portable_catalog: str | Path | None = None,
    local_catalog: str | Path | None = None,
    root_aliases: Mapping[str, str | Path] | Sequence[str] | None = None,
    repository_root: str | Path | None = None,
) -> FileBundleProposalResult:
    """Propose one catalogued file (by name or workspace path) as its Document's next revision."""
    if cx._pinned:
        if at is not None:
            cx._resolve_read_selector(at, source="request")
        pinned_live = cx._assert_pinned_is_live_head("cx.files.propose()")
    else:
        pinned_live = None
    if bundle is not None and (
        portable_catalog is not None
        or local_catalog is not None
        or root_aliases is not None
        or repository_root is not None
    ):
        raise WorkspaceFileError(
            "a frozen bundle is proposed as written; it takes no catalog or root options"
        )
    catalog: FileCatalog | None = None
    root: Path | None = None
    aliases: dict[str, Path] = {}
    bundle_root = workspace_root.expanduser().resolve()
    if bundle is not None:
        compiled = _load_frozen_bundle(bundle, root=bundle_root)
    else:
        catalog, root, aliases = _load_catalog_and_aliases(
            workspace_root,
            portable_catalog=portable_catalog,
            local_catalog=local_catalog,
            aliases=root_aliases,
            repository_root=repository_root,
        )
        compiled = compile_client_file_context(
            cx._client,
            cx._instance_id,
            catalog=catalog,
            repository_root=root,
            aliases=aliases,
        )

    target = resolve_propose_file(
        str(file),
        bundle=compiled,
        catalog=catalog,
        repository_root=root if root is not None else bundle_root,
        aliases=aliases,
        client=cx._client,
        instance_id=cx._instance_id,
    )
    if pinned_live is not None:
        at_str: str | None = pinned_live.git_oid
    else:
        at_str = at.git_oid if isinstance(at, AcceptedCoordinate) else at
    inspection = cx._client.propose_file_bundle(
        cx._instance_id,
        bundle=compiled.model_dump(mode="json"),
        file=target,
        proposal_name=proposal_name,
        dry_run=dry_run,
        at=at_str,
        accept=write_accept(accept),
    )
    refused = _inspection_refused(inspection)
    admission = (
        inspection.proposal.get("admission") if isinstance(inspection.proposal, Mapping) else None
    )
    proposal_id = (
        str(admission["proposal_id"])
        if isinstance(admission, Mapping) and isinstance(admission.get("proposal_id"), str)
        else None
    )
    if refused:
        status = "refused"
    elif inspection.status == "would_propose":
        status = "would_propose"
    elif inspection.outcome is not None:
        status = str(getattr(inspection.outcome, "status", inspection.status))
    else:
        status = inspection.status
    return FileBundleProposalResult(
        file=target,
        proposal_name=proposal_name,
        proposal_id=proposal_id,
        status=status,
        refused=refused,
        coordinate=inspection.accepted_coordinate,
        bundle=compiled,
        inspection=inspection,
        _cx=cx,
    )


__all__ = [
    "CoverageCardMatchState",
    "CoverageCitedPassage",
    "CoverageClaim",
    "CoverageCompleteness",
    "CoverageHealth",
    "CoverageMatchState",
    "CoverageReport",
    "CoverageSdkError",
    "CoverageSpan",
    "CoverageSummary",
    "CoverageTarget",
    "FileBundleAlignment",
    "FileBundleCheckReport",
    "FileBundleProposalResult",
    "check_file_bundle",
    "compile_file_bundle",
    "propose_file_bundle",
    "resolve_sdk_coverage",
]
