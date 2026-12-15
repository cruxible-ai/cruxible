"""Active ClaimEvidenceAttachment reads, merges, and O(1) citation SQL helpers."""

from __future__ import annotations

import pickle
import sqlite3
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import TYPE_CHECKING, cast

from cruxible_client.contracts.artifacts import ArtifactPin
from cruxible_client.contracts.canonical import canonical_bytes
from cruxible_client.contracts.captures import FOREIGN_SOURCE_COORDINATE_TYPE
from cruxible_client.contracts.claim_evidence_attachments import (
    ClaimEvidenceAttachment,
    ClaimEvidenceLawEvidence,
    parse_claim_evidence,
    parse_claim_evidence_law_evidence,
)
from cruxible_client.contracts.claim_verdicts import CaptureVerdictEvidence
from cruxible_client.contracts.claims import (
    ClaimArtifact,
    ClaimBacking,
    _pin_key,
    merge_claim_citations,
)
from cruxible_client.contracts.errors import ProposalIntegrityError
from cruxible_client.contracts.semantic import SourceMapping
from cruxible_core.indexes.projection import AcceptedCoordinate, AcceptedProjectionCoordinate
from cruxible_core.indexes.sql_batch import select_in

if TYPE_CHECKING:
    from cruxible_core.indexes.history.history_index import HistoryReader, RetainedRecordReader
    from cruxible_core.runtime.instance import PlaybillInstance


def active_claim_evidence_rows(
    connection: sqlite3.Connection,
    claim_identities: Sequence[str],
) -> dict[str, list[tuple[str, str]]]:
    """Return active live ``(path, artifact_digest)`` pairs grouped by Claim identity.

    Matches the pure HEAD-tree active rule used by ``citation_sql``:
    every ``claim_evidence`` row with ``lifecycle = 'live'`` is active (carries
    preserve attachments across Claim digest changes, and replacing revisions
    retire prior attachments explicitly in the same ChangeSet).
    """

    if not claim_identities:
        return {}
    rows = select_in(
        connection,
        "SELECT ce.claim_identity, ce.path, ce.artifact_digest "
        "FROM claim_evidence ce "
        "WHERE ce.lifecycle = 'live' AND ce.claim_identity IN ({}) "
        "ORDER BY ce.claim_identity, ce.path",
        sorted(set(claim_identities)),
    )
    grouped: dict[str, list[tuple[str, str]]] = {}
    for claim_identity, path, artifact_digest in rows:
        grouped.setdefault(str(claim_identity), []).append((str(path), str(artifact_digest)))
    return grouped


def batch_active_claim_evidence_attachments(
    instance: PlaybillInstance,
    coordinate: AcceptedProjectionCoordinate,
    claim_identities: Sequence[str],
    *,
    connection: sqlite3.Connection | None = None,
) -> dict[str, tuple[tuple[str, ClaimEvidenceAttachment], ...]]:
    """Read and parse active live ClaimEvidenceAttachments for many Claims in one batch.

    Uses ``connection`` when already bound (zero extra projection binds), fetches all
    cache-miss attachment blobs in one ``blobs_at`` call, and caches sealed parses in
    ``instance.parsed_claim_memo`` keyed by immutable ``(path, artifact_digest)``.
    """

    if not claim_identities:
        return {}
    qualified = sorted(
        {cid if cid.startswith("Claim:") else f"Claim:{cid}" for cid in claim_identities}
    )
    if connection is not None:
        grouped_rows = active_claim_evidence_rows(connection, qualified)
    else:
        with instance.bind_accepted_projection(coordinate) as projection:
            grouped_rows = active_claim_evidence_rows(projection.typed.connection, qualified)
    if not grouped_rows:
        return {}
    from cruxible_client.contracts.content_memo import is_sealed, seal

    memo = getattr(instance, "parsed_claim_memo", None)
    parsed_by_path: dict[str, ClaimEvidenceAttachment] = {}
    digest_by_path: dict[str, str] = {}
    missing_paths: list[str] = []
    for rows in grouped_rows.values():
        for path, artifact_digest in rows:
            if path in digest_by_path:
                continue
            digest_by_path[path] = artifact_digest
            cached = memo.get((path, artifact_digest)) if memo is not None else None
            if isinstance(cached, ClaimEvidenceAttachment):
                parsed_by_path[path] = cached
            else:
                missing_paths.append(path)
    if missing_paths:
        ordered_missing = tuple(sorted(missing_paths))
        blobs = instance.blobs_at(coordinate.git_oid, ordered_missing)
        for path in ordered_missing:
            raw = blobs.get(path)
            if raw is None:
                raise ProposalIntegrityError(f"active ClaimEvidenceAttachment is absent: {path}")
            att = parse_claim_evidence(raw, path=path)
            if memo is not None and (is_sealed(att) or seal(att)):
                memo.put((path, digest_by_path[path]), att, weight=len(raw) * 5 + len(path))
            parsed_by_path[path] = att
    return {
        claim_id: tuple((path, parsed_by_path[path]) for path, _digest in rows)
        for claim_id, rows in grouped_rows.items()
    }


def active_claim_evidence_attachments(
    instance: PlaybillInstance,
    coordinate: AcceptedProjectionCoordinate,
    claim_identity: str,
    *,
    connection: sqlite3.Connection | None = None,
) -> tuple[tuple[str, ClaimEvidenceAttachment], ...]:
    """Read and parse every active live ClaimEvidenceAttachment for ``claim_identity``."""

    qualified = claim_identity if claim_identity.startswith("Claim:") else f"Claim:{claim_identity}"
    return batch_active_claim_evidence_attachments(
        instance,
        coordinate,
        (qualified,),
        connection=connection,
    ).get(qualified, ())


def _merge_source_mappings(
    groups: Iterable[tuple[SourceMapping, ...]],
) -> tuple[SourceMapping, ...]:
    by_wire: dict[bytes, SourceMapping] = {}
    for group in groups:
        for item in group:
            by_wire[canonical_bytes(item.model_dump(mode="json"))] = item
    return tuple(by_wire[key] for key in sorted(by_wire))


def _merge_artifact_pins(groups: Iterable[tuple[ArtifactPin, ...]]) -> tuple[ArtifactPin, ...]:
    by_key: dict[tuple[bytes, bytes, bytes], ArtifactPin] = {}
    for group in groups:
        for pin in group:
            by_key[_pin_key(pin)] = pin
    return tuple(by_key[key] for key in sorted(by_key))


def merge_claim_with_attachments(
    claim: ClaimArtifact,
    attachments: Sequence[ClaimEvidenceAttachment],
) -> ClaimArtifact:
    """Return a virtual ClaimArtifact whose backing includes ``attachments``.

    Callers that need the accepted Claim's own ``claim_artifact_digest`` (such as
    attestations or predecessor links) must compute it from the unmerged Claim.
    """

    if not attachments:
        return claim
    citations = merge_claim_citations(
        claim.backing.citations,
        *(att.backing.citations for att in attachments),
    )
    capture_digests = tuple(
        sorted(
            {
                *claim.backing.capture_digests,
                *(digest for att in attachments for digest in att.backing.capture_digests),
            },
            key=lambda item: item.encode("ascii"),
        )
    )
    source_mappings = _merge_source_mappings(
        (claim.backing.source_mappings, *(att.backing.source_mappings for att in attachments))
    )
    pins = _merge_artifact_pins((claim.pins, *(att.pins for att in attachments)))
    backing = ClaimBacking.model_construct(
        procedure_evidence=claim.backing.procedure_evidence,
        referent_context=claim.backing.referent_context,
        capture_digests=capture_digests,
        citations=citations,
        attestation_digests=claim.backing.attestation_digests,
        input_claim_digests=claim.backing.input_claim_digests,
        reducer_digest=claim.backing.reducer_digest,
        source_mappings=source_mappings,
    )
    return claim.model_copy(update={"backing": backing, "pins": pins})


def claim_with_active_attachments(
    instance: PlaybillInstance,
    coordinate: AcceptedProjectionCoordinate,
    claim: ClaimArtifact,
    *,
    connection: sqlite3.Connection | None = None,
) -> ClaimArtifact:
    """Return ``claim`` augmented with its active live attachments (or ``claim`` itself if none)."""

    attached = active_claim_evidence_attachments(
        instance,
        coordinate,
        claim.identity.qualified,
        connection=connection,
    )
    if not attached:
        return claim
    return merge_claim_with_attachments(claim, tuple(att for _path, att in attached))


_ADMISSION_RANK: dict[str, int] = {"origin_only": 0, "direct": 1, "derivational": 2}


def merge_verdict_captures(
    base_captures: tuple[CaptureVerdictEvidence, ...],
    extra_captures: tuple[CaptureVerdictEvidence, ...],
) -> tuple[CaptureVerdictEvidence, ...]:
    """Merge attachment verdict captures with Claim verdict captures, deduplicating by digest."""

    if not extra_captures:
        return base_captures
    by_digest: dict[str, CaptureVerdictEvidence] = {
        item.capture_digest: item for item in base_captures
    }
    for item in extra_captures:
        existing = by_digest.get(item.capture_digest)
        if existing is None:
            by_digest[item.capture_digest] = item
            continue
        if (
            _ADMISSION_RANK.get(item.admission, -1),
            item.observed_at,
        ) > (
            _ADMISSION_RANK.get(existing.admission, -1),
            existing.observed_at,
        ):
            by_digest[item.capture_digest] = item
    return tuple(by_digest[key] for key in sorted(by_digest, key=lambda d: d.encode("ascii")))


def _read_attachment_law_evidence_at(
    instance: PlaybillInstance,
    history: HistoryReader,
    records: RetainedRecordReader,
    path: str,
    location: object,
) -> ClaimEvidenceLawEvidence:
    from cruxible_core.indexes.history.history_index import AcceptedMemberLocation

    if not isinstance(location, AcceptedMemberLocation) or not location.has_law_evidence:
        raise ProposalIntegrityError(
            f"accepted ClaimEvidenceAttachment has no law evidence: {path}"
        )
    memo = instance.claim_law_memo
    key = (f"claim-evidence:{path}", location.sequence)
    cached = memo.get(key)
    if cached is not None:
        return cast(ClaimEvidenceLawEvidence, pickle.loads(cached))
    history.read_member(location, records)
    law = records.law_evidence(history.generation(location.sequence), path)
    raw = law[-1].result.get("claim_evidence_attachment") if law else None
    if not isinstance(raw, Mapping):
        raise ProposalIntegrityError(
            f"accepted ClaimEvidenceAttachment law locator has no retained evidence: {path}"
        )
    parsed = parse_claim_evidence_law_evidence(raw)
    frozen = pickle.dumps(parsed, protocol=pickle.HIGHEST_PROTOCOL)
    memo.put(key, frozen, weight=len(frozen))
    return parsed


def batch_active_attachment_verdict_captures(
    instance: PlaybillInstance,
    coordinate: AcceptedProjectionCoordinate,
    claim_identities: Sequence[str],
    *,
    connection: sqlite3.Connection | None = None,
    history: HistoryReader | None = None,
    records: RetainedRecordReader | None = None,
    note_paths: Callable[[str], None] | None = None,
) -> dict[str, tuple[CaptureVerdictEvidence, ...]]:
    """Read accepted ``verdict_captures`` for all active live attachments across many Claims."""

    if not claim_identities:
        return {}
    qualified = sorted(
        {cid if cid.startswith("Claim:") else f"Claim:{cid}" for cid in claim_identities}
    )
    if connection is not None:
        grouped_rows = active_claim_evidence_rows(connection, qualified)
    else:
        with instance.bind_accepted_projection(coordinate) as projection:
            grouped_rows = active_claim_evidence_rows(projection.typed.connection, qualified)
    if not grouped_rows:
        return {}
    all_paths = tuple(
        sorted({att_path for rows in grouped_rows.values() for att_path, _digest in rows})
    )
    if note_paths is not None:
        for att_path in all_paths:
            note_paths(att_path)
    reader = records if records is not None else instance.retained_record_reader()

    def _resolve(hist: HistoryReader) -> dict[str, tuple[CaptureVerdictEvidence, ...]]:
        locs_by_path = hist.member_locations(all_paths)
        law_by_path: dict[str, ClaimEvidenceLawEvidence] = {}
        for att_path in all_paths:
            locs = locs_by_path.get(att_path, ())
            latest = locs[-1] if locs else None
            law_by_path[att_path] = _read_attachment_law_evidence_at(
                instance, hist, reader, att_path, latest
            )
        result: dict[str, tuple[CaptureVerdictEvidence, ...]] = {}
        for claim_id, rows in grouped_rows.items():
            captures: list[CaptureVerdictEvidence] = []
            for att_path, _digest in rows:
                captures.extend(law_by_path[att_path].verdict_captures)
            if captures:
                result[claim_id] = tuple(captures)
        return result

    if history is not None:
        return _resolve(history)
    with instance.accepted_history_reader(
        at=AcceptedCoordinate.from_internal(coordinate)
    ) as opened:
        return _resolve(opened)


def active_attachment_verdict_captures(
    instance: PlaybillInstance,
    coordinate: AcceptedProjectionCoordinate,
    claim_identity: str,
    *,
    connection: sqlite3.Connection | None = None,
    history: HistoryReader | None = None,
    records: RetainedRecordReader | None = None,
    note_paths: Callable[[str], None] | None = None,
) -> tuple[CaptureVerdictEvidence, ...]:
    """Read accepted ``verdict_captures`` for every active live attachment on ``claim_identity``."""

    qualified = claim_identity if claim_identity.startswith("Claim:") else f"Claim:{claim_identity}"
    return batch_active_attachment_verdict_captures(
        instance,
        coordinate,
        (qualified,),
        connection=connection,
        history=history,
        records=records,
        note_paths=note_paths,
    ).get(qualified, ())


def claim_has_citation_id_sql(
    connection: sqlite3.Connection,
    claim_identity: str,
    citation_id: str,
) -> bool:
    """O(1) PK check whether ``claim_identity`` holds ``citation_id`` (inline or attached)."""

    return (
        connection.execute(
            "SELECT 1 FROM citation_uses "
            "WHERE owner_kind='Claim' AND owner_key=? AND use_key=? LIMIT 1",
            (claim_identity, citation_id),
        ).fetchone()
        is not None
    )


def claim_has_capture_digest_sql(
    connection: sqlite3.Connection,
    claim_identity: str,
    capture_digest: str,
) -> bool:
    """O(1) indexed check whether ``claim_identity`` cites ``capture_digest``."""

    return (
        connection.execute(
            "SELECT 1 FROM citation_uses INDEXED BY citations_by_capture "
            "WHERE capture_digest=? AND owner_kind='Claim' AND owner_key=? LIMIT 1",
            (capture_digest, claim_identity),
        ).fetchone()
        is not None
    )


def claim_has_citation_association_sql(
    connection: sqlite3.Connection,
    claim_identity: str,
    *,
    contract_digest: str,
    observed_content_digest: str,
    role: str,
    origin: str,
) -> bool:
    """O(1) indexed check whether ``claim_identity`` holds this exact citation association."""

    return (
        connection.execute(
            "SELECT 1 "
            "FROM captures c INDEXED BY captures_by_observed_content "
            "JOIN citation_uses u INDEXED BY citations_by_capture "
            "  ON u.capture_digest = c.capture_digest "
            " AND u.owner_kind = 'Claim' "
            " AND u.owner_key = ? "
            "WHERE c.observed_content_digest = ? "
            "  AND c.contract_digest = ? "
            "  AND u.role = ? "
            "  AND u.origin = ? "
            "LIMIT 1",
            (claim_identity, observed_content_digest, contract_digest, role, origin),
        ).fetchone()
        is not None
    )


def claim_has_held_location_sql(
    connection: sqlite3.Connection,
    claim_identity: str,
    *,
    content_digest: str,
    source_id: str,
) -> bool:
    """O(1) indexed check whether ``claim_identity`` locates ``content_digest`` in ``source_id``."""

    return (
        connection.execute(
            "SELECT 1 "
            "FROM captures c INDEXED BY captures_by_observed_content "
            "JOIN citation_uses u INDEXED BY citations_by_capture "
            "  ON u.capture_digest = c.capture_digest "
            " AND u.owner_kind = 'Claim' "
            " AND u.owner_key = ? "
            "JOIN source_references s ON s.source_ref_key = c.source_ref_key "
            "WHERE c.observed_content_digest = ? "
            "  AND u.role = 'copy' "
            "  AND s.kind = 'external' "
            "  AND s.coordinate_type = ? "
            "  AND s.source_identity = ? "
            "LIMIT 1",
            (claim_identity, content_digest, FOREIGN_SOURCE_COORDINATE_TYPE, source_id),
        ).fetchone()
        is not None
    )


def claim_has_non_supporting_attestation_sql(
    connection: sqlite3.Connection,
    claim_identity: str,
    claim_artifact_digest: str,
) -> bool:
    """O(1) indexed check whether a Claim version has any contradict/unsure attestation."""

    return (
        connection.execute(
            "SELECT 1 FROM attestations INDEXED BY attestations_by_claim_version "
            "WHERE claim_identity = ? AND claim_artifact_digest = ? "
            "AND stance IN ('contradict', 'unsure') LIMIT 1",
            (claim_identity, claim_artifact_digest),
        ).fetchone()
        is not None
    )


__all__ = [
    "active_attachment_verdict_captures",
    "active_claim_evidence_attachments",
    "active_claim_evidence_rows",
    "batch_active_attachment_verdict_captures",
    "batch_active_claim_evidence_attachments",
    "claim_has_capture_digest_sql",
    "claim_has_citation_association_sql",
    "claim_has_citation_id_sql",
    "claim_has_held_location_sql",
    "claim_has_non_supporting_attestation_sql",
    "claim_with_active_attachments",
    "merge_claim_with_attachments",
    "merge_verdict_captures",
]
