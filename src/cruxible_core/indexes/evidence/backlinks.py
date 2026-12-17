"""The backlink index: every pointer into a target, keyed by the target (D-R12, D-R17).

Three pointer kinds, one table:

- ``cites``: a live Claim cites a workspace section (``write --section``). The
  target is the section (its catalogued source and heading path); the row also
  carries the citing Claim's Subject, so "sections citing X's Claims" is one
  indexed range.
- ``about``: a live note links a workspace section about a Subject, or a
  governed Document links ``about`` a Subject.
- ``guides``: a governed Document links ``guides`` a ClaimType or Procedure
  (review guidance).

Core relation vocabulary is closed (``about``, ``guides``); any other Document
link relation is a label and is not indexed. Rows are derived from accepted
artifacts alone and maintained inside the typed projection's publication
transaction, O(the owners a delta changes): a Claim's section citations are
found by one batched join over the citation index's own rows (only workspace
section Captures are opened, to read their heading-path label), a note's from
its own artifact, a Document's from its links.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from typing import Any

from cruxible_client.contracts.canonical import canonical_bytes
from cruxible_client.contracts.captures import FOREIGN_SOURCE_SELECTOR_TYPE, parse_capture_envelope
from cruxible_client.contracts.cas_contracts import BodyAccessContext
from cruxible_client.contracts.documents import parse_document
from cruxible_client.contracts.notes import capture_section, parse_note
from cruxible_core.compiler.projection_artifacts import ParsedProjectionTree
from cruxible_core.indexes.projection import ProjectionBuildInputGuard
from cruxible_core.indexes.sql_batch import execute_in, insert_rows, select_in

_ACCESS = BodyAccessContext(principal_id="playbill-backlink-index", can_read_body=True)
_OWNER_KINDS = {"claim": "Claim", "note": "Note", "document": "Document"}

SCHEMA_SQL = """
CREATE TABLE backlinks (
 relation TEXT NOT NULL CHECK(relation IN ('cites','about','guides')),
 target TEXT NOT NULL,
 source_kind TEXT NOT NULL CHECK(source_kind IN ('Claim','Note','Document')),
 source_identity TEXT NOT NULL,
 link_key TEXT NOT NULL,
 source_id TEXT, section TEXT, cited_digest TEXT, capture_digest TEXT, role TEXT,
 claim_subject TEXT, observed_at_us INTEGER,
 PRIMARY KEY(target,relation,source_identity,link_key),
 CHECK ((relation='cites') = (source_kind='Claim')),
 CHECK ((source_kind='Document') = (source_id IS NULL)),
 CHECK ((relation='cites') = (claim_subject IS NOT NULL))
) STRICT;
CREATE INDEX backlinks_by_source ON backlinks(source_identity);
CREATE INDEX backlinks_by_claim_subject ON backlinks
 (claim_subject,source_identity,link_key) WHERE claim_subject IS NOT NULL;
CREATE INDEX backlinks_by_section ON backlinks
 (source_id,section,observed_at_us) WHERE source_id IS NOT NULL;
CREATE TABLE live_file_citations (
 logical_source_id TEXT NOT NULL,
 capture_digest TEXT NOT NULL,
 claim_identity TEXT NOT NULL,
 role TEXT NOT NULL,
 subject_path TEXT NOT NULL,
 commitment_digest TEXT NOT NULL,
 PRIMARY KEY(logical_source_id, capture_digest, claim_identity)
) STRICT;
CREATE INDEX live_file_citations_by_claim ON live_file_citations(claim_identity);
"""


def section_target(source_id: str, section: Iterable[str]) -> str:
    """The canonical key of one workspace section: its source and heading path."""

    return canonical_bytes([source_id, list(section)]).decode("utf-8")


def _section_text(section: Iterable[str]) -> str:
    return canonical_bytes(list(section)).decode("utf-8")


def _microseconds(value: datetime) -> int:
    delta = value.astimezone(UTC) - datetime(1970, 1, 1, tzinfo=UTC)
    return (delta.days * 86400 + delta.seconds) * 1000000 + delta.microseconds


def _subject_identity(subject_path: str) -> str:
    return "Subject:" + subject_path.removeprefix("subjects/").removesuffix(".json")


def refresh_backlinks(
    connection: sqlite3.Connection,
    *,
    parsed: ParsedProjectionTree,
    sources: Mapping[str, bytes],
    replaced: Iterable[tuple[str, str, str]],
    bodies: Any,
    input_guard: ProjectionBuildInputGuard | None = None,
    capture_sections: dict[str, tuple[str, tuple[str, ...], str] | None] | None = None,
    capture_observed_at: dict[str, int] | None = None,
    attached_live_claims: Iterable[tuple[str, tuple[tuple[str, str, str], ...]]] = (),
    refresh_claims: Iterable[str] = (),
) -> None:
    """Re-derive the rows of the owners this publication replaces or writes.

    ``replaced`` is (path, identity, kind) of every artifact the delta replaces;
    ``parsed`` carries the artifacts it writes. A retired owner leaves no rows.
    ``bodies`` is the publication's CAS reader; without one (no citation index
    either) only Document links are indexed.
    """

    incoming = [row for row in parsed.envelopes if row.kind in _OWNER_KINDS]
    extra_refresh = sorted(set(refresh_claims))
    owners = sorted(
        {identity for _path, identity, kind in replaced if kind in _OWNER_KINDS}
        | {row.identity for row in incoming}
        | set(extra_refresh)
    )
    execute_in(connection, "DELETE FROM backlinks WHERE source_identity IN ({})", owners)
    claim_owners = sorted(
        {identity for _path, identity, kind in replaced if kind == "claim"}
        | {row.identity for row in incoming if row.kind == "claim"}
        | set(extra_refresh)
    )
    execute_in(
        connection,
        "DELETE FROM live_file_citations WHERE claim_identity IN ({})",
        claim_owners,
    )
    rows: list[tuple[object, ...]] = []
    for row in incoming:
        if row.kind == "document":
            document = parse_document(sources[row.path], path=row.path)
            rows.extend(
                (link.relation, link.target_identity, "Document", row.identity, "") + (None,) * 7
                for link in document.links
                if link.indexed
            )
        elif row.kind == "note":
            note = parse_note(sources[row.path], path=row.path)
            if note.lifecycle.state != "live":
                continue
            observed = None
            if bodies is not None:
                if capture_observed_at is not None and note.capture_digest in capture_observed_at:
                    observed = capture_observed_at[note.capture_digest]
                else:
                    if input_guard is not None:
                        input_guard.before_citation_envelope(note.capture_digest, bodies)
                    raw = bodies.read(note.capture_digest, access=_ACCESS)
                    if input_guard is not None:
                        input_guard.record_retained_citation_envelope(note.capture_digest, len(raw))
                    envelope = parse_capture_envelope(raw)
                    observed = _microseconds(envelope.observed_at)
                    if capture_observed_at is not None:
                        capture_observed_at[note.capture_digest] = observed
            rows.extend(
                (
                    "about",
                    target.qualified,
                    "Note",
                    row.identity,
                    "",
                    note.source_id,
                    _section_text(note.section),
                    note.section_digest,
                    note.capture_digest,
                    None,
                    None,
                    observed,
                )
                for target in note.about
            )
    claims = sorted({row.identity for row in incoming if row.kind == "claim"} | set(extra_refresh))
    claims_set = set(claims)
    if bodies is not None and claims:
        rows.extend(
            _claim_section_rows(
                connection,
                claims,
                bodies,
                input_guard=input_guard,
                capture_sections=capture_sections,
            )
        )
        insert_rows(
            connection, "live_file_citations", _claim_file_citation_rows(connection, claims)
        )
    # O(attached citations) incremental backlinks & live_file_citations for
    # live ClaimEvidenceAttachments whose target Claim was not rewritten.
    incremental = [
        (claim_id, items) for claim_id, items in attached_live_claims if claim_id not in claims_set
    ]
    if bodies is not None and incremental:
        inc_sections, inc_file_rows = _incremental_attached_claim_rows(
            connection,
            incremental,
            bodies,
            input_guard=input_guard,
            capture_sections=capture_sections,
        )
        rows.extend(inc_sections)
        if inc_file_rows:
            for file_row in inc_file_rows:
                (
                    logical_source_id,
                    capture_digest,
                    claim_identity,
                    role_text,
                    subject_path,
                    commitment,
                ) = file_row
                existing = connection.execute(
                    "SELECT role FROM live_file_citations "
                    "WHERE logical_source_id=? AND capture_digest=? AND claim_identity=?",
                    (logical_source_id, capture_digest, claim_identity),
                ).fetchone()
                if existing is None:
                    connection.execute(
                        "INSERT INTO live_file_citations VALUES (?,?,?,?,?,?)",
                        file_row,
                    )
                elif role_text == "evidence" and str(existing[0]) != "evidence":
                    connection.execute(
                        "UPDATE live_file_citations SET role=? "
                        "WHERE logical_source_id=? AND capture_digest=? AND claim_identity=?",
                        (role_text, logical_source_id, capture_digest, claim_identity),
                    )
    insert_rows(connection, "backlinks", rows)


def _incremental_attached_claim_rows(
    connection: sqlite3.Connection,
    attached: list[tuple[str, tuple[tuple[str, str, str], ...]]],
    bodies: Any,
    *,
    input_guard: ProjectionBuildInputGuard | None = None,
    capture_sections: dict[str, tuple[str, tuple[str, ...], str] | None] | None = None,
) -> tuple[list[tuple[object, ...]], list[tuple[str, str, str, str, str, str]]]:
    live_subjects = {
        str(identity): str(subject_path)
        for identity, subject_path in select_in(
            connection,
            "SELECT identity, subject_path FROM claims "
            "WHERE lifecycle = 'live' AND identity IN ({})",
            sorted({claim_id for claim_id, _ in attached}),
        )
    }
    if not live_subjects:
        return [], []
    digests = sorted(
        {
            capture_digest
            for claim_id, items in attached
            if claim_id in live_subjects
            for _cit_id, capture_digest, _role in items
        }
    )
    if not digests:
        return [], []
    captures = {
        str(digest): (
            None if logical_source_id is None else str(logical_source_id),
            str(commitment_digest),
            None if ref_key is None else str(ref_key),
            observed,
        )
        for digest, logical_source_id, commitment_digest, ref_key, observed in select_in(
            connection,
            "SELECT capture_digest, logical_source_id, evidence_commitment_digest, "
            "source_ref_key, observed_at_us FROM captures WHERE capture_digest IN ({})",
            digests,
        )
    }
    ref_keys = sorted({cap[2] for cap in captures.values() if cap[2] is not None})
    foreign_refs = (
        {
            str(row[0])
            for row in select_in(
                connection,
                "SELECT source_ref_key FROM source_references "
                "WHERE selector_type = ? AND source_ref_key IN ({})",
                ref_keys,
                prefix=(FOREIGN_SOURCE_SELECTOR_TYPE,),
            )
        }
        if ref_keys
        else set()
    )
    sections: dict[str, tuple[str, tuple[str, ...], str] | None] = (
        capture_sections if capture_sections is not None else {}
    )
    section_rows_map: dict[tuple[str, str, str], tuple[object, ...]] = {}
    file_rows_map: dict[tuple[str, str, str], tuple[str, str, str, str, str, str]] = {}
    for claim_id, items in attached:
        subject_path = live_subjects.get(claim_id)
        if subject_path is None:
            continue
        for cit_id, capture_digest, role in items:
            # Only index citations that actually landed in citation_uses (active).
            present = connection.execute(
                "SELECT 1 FROM citation_uses "
                "WHERE owner_kind='Claim' AND owner_key=? AND use_key=?",
                (claim_id, cit_id),
            ).fetchone()
            if present is None:
                continue
            cap = captures.get(capture_digest)
            if cap is None:
                continue
            logical_source_id, commitment_digest, ref_key, observed = cap
            if logical_source_id is not None:
                key = (logical_source_id, capture_digest, claim_id)
                prev = file_rows_map.get(key)
                if prev is None or (role == "evidence" and prev[3] != "evidence"):
                    file_rows_map[key] = (
                        logical_source_id,
                        capture_digest,
                        claim_id,
                        role,
                        subject_path,
                        commitment_digest,
                    )
            if ref_key in foreign_refs:
                if capture_digest not in sections:
                    if input_guard is not None:
                        input_guard.before_citation_envelope(capture_digest, bodies)
                    raw = bodies.read(capture_digest, access=_ACCESS)
                    if input_guard is not None:
                        input_guard.record_retained_citation_envelope(capture_digest, len(raw))
                    envelope = parse_capture_envelope(raw)
                    sections[capture_digest] = capture_section(envelope)
                found = sections[capture_digest]
                if found is not None:
                    source_id, section, digest = found
                    target = section_target(source_id, section)
                    # Deterministic role rule matching cold rebuild & live_file_citations:
                    # 'evidence' always takes precedence over 'copy'.
                    exists_bl = connection.execute(
                        "SELECT role FROM backlinks "
                        "WHERE target=? AND relation='cites' AND source_identity=? AND link_key=?",
                        (target, claim_id, capture_digest),
                    ).fetchone()
                    if exists_bl is None:
                        bl_key = (target, claim_id, capture_digest)
                        prev_bl = section_rows_map.get(bl_key)
                        if prev_bl is None or (role == "evidence" and prev_bl[9] != "evidence"):
                            section_rows_map[bl_key] = (
                                "cites",
                                target,
                                "Claim",
                                claim_id,
                                capture_digest,
                                source_id,
                                _section_text(section),
                                digest,
                                capture_digest,
                                role,
                                _subject_identity(subject_path),
                                observed,
                            )
                    elif role == "evidence" and str(exists_bl[0]) != "evidence":
                        connection.execute(
                            "UPDATE backlinks SET role=? "
                            "WHERE target=? AND relation='cites' AND source_identity=? "
                            "AND link_key=?",
                            (role, target, claim_id, capture_digest),
                        )
    return list(section_rows_map.values()), list(file_rows_map.values())


def _claim_file_citation_rows(
    connection: sqlite3.Connection, claims: list[str]
) -> list[tuple[object, ...]]:
    """Each live Claim's citations keyed by logical source, collapsed to one row per Capture."""

    live_subjects = {
        str(identity): str(subject_path)
        for identity, subject_path in select_in(
            connection,
            "SELECT identity, subject_path FROM claims "
            "WHERE lifecycle = 'live' AND identity IN ({})",
            claims,
        )
    }
    if not live_subjects:
        return []
    uses = select_in(
        connection,
        "SELECT owner_key, use_key, capture_digest, role FROM citation_uses "
        "WHERE owner_kind = 'Claim' AND owner_key IN ({})",
        list(live_subjects),
    )
    if not uses:
        return []
    capture_digests = sorted({str(row[2]) for row in uses})
    captures = {
        str(digest): (str(logical_source_id), str(commitment_digest))
        for digest, logical_source_id, commitment_digest in select_in(
            connection,
            "SELECT capture_digest, logical_source_id, evidence_commitment_digest "
            "FROM captures WHERE logical_source_id IS NOT NULL AND capture_digest IN ({})",
            capture_digests,
        )
    }
    cited: list[tuple[str, str, str, str, str, str, str]] = []
    for owner_key, use_key, capture_digest, role in uses:
        cap = captures.get(str(capture_digest))
        if cap is None:
            continue
        logical_source_id, commitment_digest = cap
        owner_text = str(owner_key)
        cited.append(
            (
                logical_source_id,
                str(capture_digest),
                owner_text,
                str(use_key),
                str(role),
                live_subjects[owner_text],
                commitment_digest,
            )
        )
    cited.sort(key=lambda item: (item[0], item[1], item[2], item[3]))
    deduped: dict[tuple[str, str, str], tuple[str, str, str, str, str, str]] = {}
    for (
        logical_source_id,
        capture_digest,
        owner_key,
        _use_key,
        role_text,
        subject_path,
        commitment_digest,
    ) in cited:
        key = (logical_source_id, capture_digest, owner_key)
        existing = deduped.get(key)
        if existing is None or (role_text == "evidence" and existing[3] != "evidence"):
            deduped[key] = (
                key[0],
                key[1],
                key[2],
                role_text,
                subject_path,
                commitment_digest,
            )
    return list(deduped.values())


def _claim_section_rows(
    connection: sqlite3.Connection,
    claims: list[str],
    bodies: Any,
    *,
    input_guard: ProjectionBuildInputGuard | None = None,
    capture_sections: dict[str, tuple[str, tuple[str, ...], str] | None] | None = None,
) -> list[tuple[object, ...]]:
    """Each live Claim's citations of a workspace section, from the citation index.

    Batched indexed lookups select the citations of workspace Captures (the
    foreign-source selector); only those envelopes are opened, for their
    heading-path label. A Procedure's Claims cite provider Captures, so their
    settle path opens none.
    """

    live_subjects = {
        str(identity): str(subject_path)
        for identity, subject_path in select_in(
            connection,
            "SELECT identity, subject_path FROM claims "
            "WHERE lifecycle = 'live' AND identity IN ({})",
            claims,
        )
    }
    if not live_subjects:
        return []
    uses = select_in(
        connection,
        "SELECT owner_key, capture_digest, role FROM citation_uses "
        "WHERE owner_kind = 'Claim' AND owner_key IN ({})",
        list(live_subjects),
    )
    if not uses:
        return []
    capture_digests = sorted({str(row[1]) for row in uses})
    captures = {
        str(digest): (None if ref_key is None else str(ref_key), observed)
        for digest, ref_key, observed in select_in(
            connection,
            "SELECT capture_digest, source_ref_key, observed_at_us "
            "FROM captures WHERE capture_digest IN ({})",
            capture_digests,
        )
    }
    ref_keys = sorted({ref_key for ref_key, _obs in captures.values() if ref_key is not None})
    if not ref_keys:
        return []
    foreign_refs = {
        str(row[0])
        for row in select_in(
            connection,
            "SELECT source_ref_key FROM source_references "
            "WHERE selector_type = ? AND source_ref_key IN ({})",
            ref_keys,
            prefix=(FOREIGN_SOURCE_SELECTOR_TYPE,),
        )
    }
    if not foreign_refs:
        return []
    cited: list[tuple[str, str, str, str, Any]] = []
    for owner_key, capture_digest, role in uses:
        cap = captures.get(str(capture_digest))
        if cap is None or cap[0] not in foreign_refs:
            continue
        owner_text = str(owner_key)
        cited.append(
            (owner_text, str(capture_digest), str(role), live_subjects[owner_text], cap[1])
        )
    sections: dict[str, tuple[str, tuple[str, ...], str] | None] = (
        capture_sections if capture_sections is not None else {}
    )
    rows: list[tuple[object, ...]] = []
    for owner, capture, role, subject_path, observed in cited:
        if capture not in sections:
            if input_guard is not None:
                input_guard.before_citation_envelope(capture, bodies)
            raw = bodies.read(capture, access=_ACCESS)
            if input_guard is not None:
                input_guard.record_retained_citation_envelope(capture, len(raw))
            envelope = parse_capture_envelope(raw)
            sections[capture] = capture_section(envelope)
        found = sections[capture]
        if found is None:
            continue
        source_id, section, digest = found
        rows.append(
            (
                "cites",
                section_target(source_id, section),
                "Claim",
                owner,
                capture,
                source_id,
                _section_text(section),
                digest,
                capture,
                role,
                _subject_identity(str(subject_path)),
                observed,
            )
        )
    # One Claim may cite one Capture in two roles (evidence and copy): one row.
    # Deterministic role rule matching incremental updates & live_file_citations:
    # 'evidence' always takes precedence over non-'evidence'.
    rows.sort(key=lambda row: (str(row[1]), str(row[3]), str(row[4]), str(row[9])))
    deduped_sections: dict[tuple[object, object, object], tuple[object, ...]] = {}
    for row in rows:
        key = (row[1], row[3], row[4])
        existing = deduped_sections.get(key)
        if existing is None or (row[9] == "evidence" and existing[9] != "evidence"):
            deduped_sections[key] = row
    return list(deduped_sections.values())


__all__ = ["SCHEMA_SQL", "refresh_backlinks", "section_target"]
