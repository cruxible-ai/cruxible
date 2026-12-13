"""Typed accepted citation relationships; exact envelopes remain authoritative.

No conflict results or CAS availability are stored here. Group reads feed the
frozen relation computation, and callers retain only their request's results.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterable, Mapping
from datetime import UTC, datetime
from typing import Any, Literal

from cruxible_client.contracts.captures import (
    FOREIGN_SOURCE_SELECTOR_TYPE,
    CaptureEnvelopeAny,
    capture_digest,
    observed_content,
    parse_capture_envelope,
)
from cruxible_client.contracts.cas_contracts import BodyAccessContext, BodyProjectionProtocol
from cruxible_client.contracts.claim_evidence_attachments import (
    ClaimEvidenceAttachment,
    parse_claim_evidence,
)
from cruxible_client.contracts.claims import claim_citation_references, parse_claim
from cruxible_client.contracts.errors import ProjectionFormatError
from cruxible_client.contracts.notes import capture_section
from cruxible_client.contracts.projection_extensions import ProjectionFact
from cruxible_client.contracts.source_references import (
    CasSourceReference,
    ExternalSourceReference,
    LedgerSourceReference,
)
from cruxible_core.evidence.citation_relations import (
    _conflict_group_facts,
    _digest_identity,
    _same_version_span_key,
    external_source_relation_subject,
)
from cruxible_core.indexes.evidence.evidence_counts import (
    apply_independent_evidence_deltas,
    remove_independent_evidence_counts,
    replace_independent_evidence_counts,
)
from cruxible_core.indexes.projection import ProjectionBuildInputGuard
from cruxible_core.indexes.sql_batch import (
    execute_in,
    replace_owned_rows,
    select_in,
)
from cruxible_core.storage.capture_metadata import capture_envelope

OwnerKind = Literal["Claim", "attestation"]
OwnerExists = Callable[[str, str], bool]
_ACCESS = BodyAccessContext(principal_id="playbill-citation-relation", can_read_body=True)
_MAX_SQL_INTEGER = (1 << 63) - 1

SCHEMA_SQL = """
CREATE TABLE source_references (
 source_ref_key TEXT PRIMARY KEY, kind TEXT NOT NULL CHECK(kind IN ('external','ledger','cas')),
 source_identity TEXT, producer_binding_digest TEXT, coordinate_type TEXT,
 source_version_key TEXT, selector_type TEXT, start_byte INTEGER, end_byte INTEGER,
 start_byte_decimal TEXT, end_byte_decimal TEXT,
 ledger_git_oid TEXT, ledger_semantic_root TEXT, ledger_generation_root TEXT,
 ledger_compiler_digest TEXT, ledger_path TEXT, cas_content_digest TEXT, replayability TEXT,
 external_source_content_digest TEXT,
 CHECK ((start_byte IS NULL AND end_byte IS NULL) OR
        (start_byte IS NOT NULL AND end_byte IS NOT NULL
         AND 0 <= start_byte AND start_byte < end_byte)),
 CHECK ((start_byte_decimal IS NULL AND end_byte_decimal IS NULL) OR
        (start_byte IS NULL AND end_byte IS NULL
         AND start_byte_decimal IS NOT NULL AND end_byte_decimal IS NOT NULL))
) STRICT;
CREATE INDEX source_spans_by_version ON source_references
 (source_version_key,start_byte,end_byte,source_ref_key) WHERE source_version_key IS NOT NULL;
CREATE INDEX source_references_by_cas_digest ON source_references
 (cas_content_digest,source_ref_key) WHERE cas_content_digest IS NOT NULL;
CREATE INDEX source_references_by_external_content ON source_references
 (external_source_content_digest,source_ref_key) WHERE external_source_content_digest IS NOT NULL;
CREATE TABLE captures (
 capture_digest TEXT PRIMARY KEY, contract_digest TEXT NOT NULL,
 evidence_commitment_digest TEXT NOT NULL, commitment_byte_length_decimal TEXT,
 logical_source_id TEXT,
 source_ref_key TEXT NOT NULL REFERENCES source_references(source_ref_key),
 producer_identity TEXT NOT NULL, observed_at_us INTEGER NOT NULL,
 commitment_digest_kind TEXT NOT NULL,
 observed_content_digest TEXT NOT NULL
) STRICT;
CREATE INDEX captures_by_commitment ON captures(evidence_commitment_digest,capture_digest);
CREATE INDEX captures_by_observed_content ON captures(observed_content_digest,capture_digest);
CREATE INDEX captures_by_logical_source ON captures(logical_source_id,capture_digest);
CREATE INDEX captures_by_source_ref ON captures(source_ref_key,capture_digest);
CREATE TABLE claim_cited_captures (
 capture_digest TEXT PRIMARY KEY,
 logical_source_id TEXT,
 evidence_commitment_digest TEXT NOT NULL,
 commitment_digest_kind TEXT NOT NULL
) STRICT;
CREATE INDEX claim_cited_captures_by_logical_source
 ON claim_cited_captures(logical_source_id,capture_digest);
CREATE INDEX claim_cited_captures_by_commitment
 ON claim_cited_captures(evidence_commitment_digest,capture_digest);
CREATE INDEX claim_cited_captures_exact_bytes
 ON claim_cited_captures(capture_digest) WHERE commitment_digest_kind='exact_bytes';
CREATE TABLE capture_count (
 singleton INTEGER PRIMARY KEY CHECK(singleton=1), amount INTEGER NOT NULL CHECK(amount>0)
) STRICT;
CREATE TRIGGER capture_count_insert AFTER INSERT ON captures BEGIN
 INSERT INTO capture_count VALUES (1,1) ON CONFLICT(singleton) DO UPDATE SET amount=amount+1;
END;
CREATE TRIGGER capture_count_delete AFTER DELETE ON captures BEGIN
 DELETE FROM capture_count WHERE singleton=1 AND amount=1;
 UPDATE capture_count SET amount=amount-1 WHERE singleton=1;
END;
CREATE TABLE citation_uses (
 owner_kind TEXT NOT NULL CHECK(owner_kind IN ('Claim','attestation')),
 owner_key TEXT NOT NULL, use_key TEXT NOT NULL,
 capture_digest TEXT NOT NULL REFERENCES captures(capture_digest), origin TEXT, role TEXT,
 PRIMARY KEY(owner_kind,owner_key,use_key),
 CHECK ((owner_kind='Claim' AND origin IS NOT NULL AND role IS NOT NULL) OR
        (owner_kind='attestation' AND origin IS NULL AND role IS NULL AND use_key=capture_digest))
) STRICT, WITHOUT ROWID;
CREATE INDEX citations_by_capture ON citation_uses(capture_digest,owner_kind,owner_key,use_key);
CREATE TABLE claim_inline_citations (
 claim_identity TEXT NOT NULL, citation_id TEXT NOT NULL,
 PRIMARY KEY(claim_identity,citation_id)
) STRICT, WITHOUT ROWID;
CREATE TABLE citation_group_members (
 group_kind TEXT NOT NULL CHECK(group_kind IN ('capture','exact_external','same_version_span')),
 group_key TEXT NOT NULL, claim_identity TEXT NOT NULL, citation_id TEXT NOT NULL,
 PRIMARY KEY(group_kind,group_key,claim_identity,citation_id)
) STRICT, WITHOUT ROWID;
CREATE INDEX citation_groups_by_use ON citation_group_members
 (claim_identity,citation_id,group_kind,group_key);
"""


def _capture_logical_source_id(envelope: CaptureEnvelopeAny) -> str | None:
    source = envelope.source
    if isinstance(source, ExternalSourceReference):
        return source.source_identity
    if isinstance(source, LedgerSourceReference):
        return source.address.artifact_path
    return None


_CaptureSummary = tuple[str | None, str, str, list[tuple[str, str]]]


def _insert_capture(
    connection: sqlite3.Connection,
    digest: str,
    bodies: BodyProjectionProtocol,
    *,
    input_guard: ProjectionBuildInputGuard | None = None,
    capture_sections: dict[str, tuple[str, tuple[str, ...], str] | None] | None = None,
    capture_observed_at: dict[str, int] | None = None,
) -> _CaptureSummary:
    if input_guard is not None:
        input_guard.before_citation_envelope(digest, bodies)
    raw = bodies.read(digest, access=_ACCESS)
    if input_guard is not None:
        input_guard.record_retained_citation_envelope(digest, len(raw))
    envelope = parse_capture_envelope(raw)
    if capture_digest(envelope).tagged != digest:
        raise ProjectionFormatError("citation Capture digest differs from its exact envelope")
    source = envelope.source
    # Source locators commit the full source contract. Conflict grouping keeps
    # its original narrower derivation, including its producer-binding exclusion.
    source_dump = source.model_dump(mode="json")
    key = _digest_identity("source-reference", source_dump)
    span = _same_version_span_key({"source": source_dump})
    version, start, end = span if span is not None else (None, None, None)
    start_decimal = end_decimal = None
    if end is not None and end > _MAX_SQL_INTEGER:
        # Canonical source extensions allow arbitrary exact integers. Retain the
        # exact decimal offsets and version. INTEGER columns only accelerate
        # candidate selection; accepted conflict findings do not depend on CAS.
        start_decimal, end_decimal = str(start), str(end)
        start = end = None
    external = source if isinstance(source, ExternalSourceReference) else None
    ledger = source if isinstance(source, LedgerSourceReference) else None
    cas = source if isinstance(source, CasSourceReference) else None
    external_content_digest: str | None = None
    if external is not None and isinstance(external.coordinate, dict):
        raw_ext_digest = external.coordinate.get(
            "source_content_digest"
        ) or external.coordinate.get("content_digest")
        if isinstance(raw_ext_digest, str) and raw_ext_digest.startswith("sha256:"):
            external_content_digest = raw_ext_digest
    connection.execute(
        "INSERT OR IGNORE INTO source_references VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            key,
            source.kind,
            external.source_identity if external else None,
            external.producer_binding_digest if external else None,
            external.coordinate_type if external else None,
            version,
            external.selector_type if external else None,
            start,
            end,
            start_decimal,
            end_decimal,
            ledger.coordinate.git_oid if ledger else None,
            ledger.coordinate.semantic_root if ledger else None,
            ledger.coordinate.generation_root if ledger else None,
            ledger.coordinate.compiler_digest if ledger else None,
            ledger.address.artifact_path if ledger else None,
            cas.content_digest if cas else None,
            external.replayability if external else None,
            external_content_digest,
        ),
    )
    elapsed = envelope.observed_at.astimezone(UTC) - datetime(1970, 1, 1, tzinfo=UTC)
    observed_us = (elapsed.days * 86400 + elapsed.seconds) * 1000000 + elapsed.microseconds
    logical_source_id = _capture_logical_source_id(envelope)
    commitment_digest = envelope.commitment.digest
    digest_kind = envelope.commitment.digest_kind
    connection.execute(
        "INSERT OR IGNORE INTO captures VALUES (?,?,?,?,?,?,?,?,?,?)",
        (
            digest,
            envelope.capture_contract_digest,
            commitment_digest,
            None
            if envelope.commitment.byte_length is None
            else str(envelope.commitment.byte_length),
            logical_source_id,
            key,
            envelope.producer.qualified,
            observed_us,
            # Access is never stored: it is the Capture's exact kind version's,
            # resolved per read (service/evidence/body_access.py, C14). The
            # commitment kind lets a withheld row be described without its envelope.
            digest_kind,
            observed_content(envelope).digest,
        ),
    )
    groups: list[tuple[str, str]] = [("capture", digest)]
    if external is not None:
        groups.append(("exact_external", external_source_relation_subject(external)))
        if span is not None:
            groups.append(("same_version_span", span[0]))
        if capture_sections is not None and external.selector_type == FOREIGN_SOURCE_SELECTOR_TYPE:
            capture_sections[digest] = capture_section(envelope)
    if capture_observed_at is not None:
        capture_observed_at[digest] = observed_us
    return (logical_source_id, commitment_digest, digest_kind, groups)


def _prune_claim_cited_captures(connection: sqlite3.Connection, captures: Iterable[str]) -> None:
    """Drop Capture digests from ``claim_cited_captures`` once no Claim cites them."""

    unique = sorted(set(captures))
    if not unique:
        return
    execute_in(
        connection,
        "DELETE FROM claim_cited_captures WHERE capture_digest IN ({}) "
        "AND NOT EXISTS (SELECT 1 FROM citation_uses u "
        "WHERE u.capture_digest=claim_cited_captures.capture_digest "
        "AND u.owner_kind='Claim')",
        unique,
    )


def _cleanup_captures(connection: sqlite3.Connection, captures: Iterable[str]) -> None:
    # Only removed uses can orphan a Capture. Resolve the selected orphan set
    # before deleting it, then clean its source references once per source.
    orphaned = select_in(
        connection,
        "SELECT capture_digest,source_ref_key FROM captures WHERE capture_digest IN ({}) "
        "AND NOT EXISTS (SELECT 1 FROM citation_uses u "
        "WHERE u.capture_digest=captures.capture_digest)",
        list(set(captures)),
    )
    execute_in(
        connection, "DELETE FROM captures WHERE capture_digest IN ({})", [r[0] for r in orphaned]
    )
    execute_in(
        connection,
        "DELETE FROM source_references WHERE source_ref_key IN ({}) AND NOT EXISTS "
        "(SELECT 1 FROM captures c WHERE c.source_ref_key=source_references.source_ref_key)",
        [r[1] for r in orphaned],
    )


def remove_owner_citations(
    connection: sqlite3.Connection, owners: Iterable[tuple[str, str]]
) -> None:
    """Remove selected owner relationships inside the caller's publication transaction."""
    selected: dict[str, list[str]] = {"Claim": [], "attestation": []}
    for kind, key in owners:
        if kind not in selected:
            raise ProjectionFormatError("unknown citation owner kind")
        selected[kind].append(key)
    connection.execute("SAVEPOINT remove_citations")
    try:
        captures: list[str] = []
        claim_captures: list[str] = []
        for kind, keys in selected.items():
            found = [
                str(r[0])
                for r in select_in(
                    connection,
                    "SELECT capture_digest FROM citation_uses "
                    "WHERE owner_kind=? AND owner_key IN ({})",
                    keys,
                    prefix=(kind,),
                )
            ]
            captures.extend(found)
            if kind == "Claim":
                claim_captures.extend(found)
            execute_in(
                connection,
                "DELETE FROM citation_uses WHERE owner_kind=? AND owner_key IN ({})",
                keys,
                prefix=(kind,),
            )
        remove_independent_evidence_counts(connection, selected["Claim"])
        _prune_claim_cited_captures(connection, claim_captures)
        execute_in(
            connection,
            "DELETE FROM claim_inline_citations WHERE claim_identity IN ({})",
            selected["Claim"],
        )
        execute_in(
            connection,
            "DELETE FROM citation_group_members WHERE claim_identity IN ({})",
            selected["Claim"],
        )
        _cleanup_captures(connection, captures)
        connection.execute("RELEASE remove_citations")
    except BaseException:
        connection.execute("ROLLBACK TO remove_citations")
        connection.execute("RELEASE remove_citations")
        raise


def _active_claim_evidence_citations(
    connection: sqlite3.Connection, claim_identities: list[str]
) -> dict[str, list[tuple[str, str, str, str]]]:
    """Return active live ClaimEvidenceAttachment citations grouped by Claim identity."""

    if not claim_identities:
        return {}
    try:
        rows = select_in(
            connection,
            "SELECT ce.claim_identity, u.citation_id, u.capture_digest, u.origin, u.role "
            "FROM claim_evidence ce "
            "JOIN claim_evidence_uses u ON u.evidence_identity = ce.identity "
            "WHERE ce.lifecycle = 'live' AND ce.claim_identity IN ({}) "
            "ORDER BY ce.claim_identity, u.citation_id",
            sorted(set(claim_identities)),
        )
    except sqlite3.OperationalError as exc:
        if "no such table: claim_evidence" in str(exc):
            return {}
        raise
    grouped: dict[str, list[tuple[str, str, str, str]]] = {}
    for claim_identity, citation_id, cap_digest, origin, role in rows:
        grouped.setdefault(str(claim_identity), []).append(
            (str(citation_id), str(cap_digest), str(origin), str(role))
        )
    return grouped


def _attachment_is_active(connection: sqlite3.Connection, claim_identity: str) -> bool:
    """Whether a live attachment on ``claim_identity`` has a published Claim row."""

    return (
        connection.execute(
            "SELECT 1 FROM claims WHERE identity = ? LIMIT 1",
            (claim_identity,),
        ).fetchone()
        is not None
    )


def _cached_capture_summary(
    connection: sqlite3.Connection,
    claim_identity: str,
    citation_id: str,
    digest: str,
) -> _CaptureSummary | None:
    """Reuse existing SQL capture + group rows without rereading CAS when already indexed."""

    row = connection.execute(
        "SELECT logical_source_id, evidence_commitment_digest, commitment_digest_kind "
        "FROM captures WHERE capture_digest = ?",
        (digest,),
    ).fetchone()
    if row is None:
        return None
    groups = [
        (str(kind), str(key))
        for kind, key in connection.execute(
            "SELECT group_kind, group_key FROM citation_group_members "
            "WHERE claim_identity = ? AND citation_id = ?",
            (claim_identity, citation_id),
        )
    ]
    if not groups:
        return None
    return (
        None if row[0] is None else str(row[0]),
        str(row[1]),
        str(row[2]),
        groups,
    )


def populate_citations(
    connection: sqlite3.Connection,
    sources: Mapping[str, bytes],
    *,
    bodies: BodyProjectionProtocol,
    owner_exists: OwnerExists,
    input_guard: ProjectionBuildInputGuard | None = None,
    capture_sections: dict[str, tuple[str, tuple[str, ...], str] | None] | None = None,
    capture_observed_at: dict[str, int] | None = None,
    reconcile_claim_evidence: Iterable[str] = (),
) -> None:
    """Replace changed Claim owners after typed owner publication, with exact source IDs."""
    # SAVEPOINT composes with a larger transaction and rolls back a partial owner
    # replacement on failed/missing CAS reads without committing caller writes.
    connection.execute("SAVEPOINT populate_citations")
    # One Capture cited by many changed owners is read, verified and inserted
    # once per call, and its citation groups derived once without retaining full
    # parsed CaptureEnvelope objects across distinct Captures. A row inserted
    # here keeps the citation use inserted right after it, so no owner's cleanup
    # in this call can remove it before a later owner cites it again.
    capture_summaries: dict[str, _CaptureSummary] = {}
    claims: list[tuple[str, Any]] = []
    attachments: list[ClaimEvidenceAttachment] = []

    def insert_capture(digest: str) -> _CaptureSummary:
        summary = capture_summaries.get(digest)
        if summary is None:
            if input_guard is None and capture_sections is None and capture_observed_at is None:
                summary = _insert_capture(connection, digest, bodies)
            else:
                summary = _insert_capture(
                    connection,
                    digest,
                    bodies,
                    input_guard=input_guard,
                    capture_sections=capture_sections,
                    capture_observed_at=capture_observed_at,
                )
            capture_summaries[digest] = summary
        return summary

    try:
        for path, content in sorted(sources.items()):
            if path.startswith("attestations/"):
                from cruxible_client.contracts.accepted_attestations import (
                    parse_accepted_attestation,
                )
                from cruxible_client.contracts.claim_attestations import (
                    claim_attestation_v2_envelope_digest,
                )

                value = parse_accepted_attestation(content, path=path)
                key = claim_attestation_v2_envelope_digest(value)
                if not owner_exists("attestation", key):
                    raise ProjectionFormatError("citation attestation owner is not published")
                remove_owner_citations(connection, (("attestation", key),))
                for digest in value.statement.cited_capture_digests:
                    insert_capture(digest)
                    connection.execute(
                        "INSERT INTO citation_uses VALUES ('attestation',?,?,?,NULL,NULL)",
                        (key, digest, digest),
                    )
                continue
            if path.startswith("claim-evidence/"):
                attachments.append(parse_claim_evidence(content, path=path))
                continue
            if not path.startswith("claims/"):
                continue
            claim = parse_claim(content, path=path)
            identity = claim.identity.qualified
            if not owner_exists("Claim", identity):
                raise ProjectionFormatError("citation Claim owner is not published")
            claims.append((identity, claim))
        # Preserve inherited citations and groups. Their identities commit their
        # exact values; only relationships removed or added by this batch change.
        owned = [identity for identity, _claim in claims]
        owned_set = set(owned)
        active_attached = _active_claim_evidence_citations(connection, owned)
        uses: list[tuple[object, ...]] = []
        inline_rows: list[tuple[object, ...]] = []
        members: list[tuple[object, ...]] = []
        added_claim_captures: dict[str, tuple[str | None, str, str]] = {}
        for identity, claim in claims:
            seen_citation_ids: set[str] = set()
            for reference in claim_citation_references(claim):
                seen_citation_ids.add(reference.citation_id)
                inline_rows.append((identity, reference.citation_id))
                digest = reference.capture_digest
                logical_source_id, commitment_digest, digest_kind, groups = insert_capture(digest)
                if digest not in added_claim_captures:
                    added_claim_captures[digest] = (
                        logical_source_id,
                        commitment_digest,
                        digest_kind,
                    )
                uses.append(
                    (
                        "Claim",
                        identity,
                        reference.citation_id,
                        digest,
                        reference.origin,
                        reference.role,
                    )
                )
                members.extend((kind, key, identity, reference.citation_id) for kind, key in groups)
            for citation_id, digest, origin, role in active_attached.get(identity, ()):
                if citation_id in seen_citation_ids:
                    continue
                seen_citation_ids.add(citation_id)
                cached = _cached_capture_summary(connection, identity, citation_id, digest)
                if cached is None:
                    logical_source_id, commitment_digest, digest_kind, groups = insert_capture(
                        digest
                    )
                else:
                    logical_source_id, commitment_digest, digest_kind, groups = cached
                if digest not in added_claim_captures:
                    added_claim_captures[digest] = (
                        logical_source_id,
                        commitment_digest,
                        digest_kind,
                    )
                uses.append(("Claim", identity, citation_id, digest, origin, role))
                members.extend((kind, key, identity, citation_id) for kind, key in groups)
        removed = replace_owned_rows(
            connection,
            "citation_uses",
            uses,
            owner_column="owner_key",
            owners=owned,
            key_columns=("owner_kind", "owner_key", "use_key"),
            predicate="owner_kind='Claim'",
        )
        replace_owned_rows(
            connection,
            "claim_inline_citations",
            inline_rows,
            owner_column="claim_identity",
            owners=owned,
            key_columns=("claim_identity", "citation_id"),
        )
        owned_independent_counts: dict[str, int] = {}
        for _owner_kind, owner_key, _use_key, _digest, row_origin, row_role in uses:
            if row_origin == "independent" and row_role == "evidence":
                key_str = str(owner_key)
                owned_independent_counts[key_str] = owned_independent_counts.get(key_str, 0) + 1
        replace_independent_evidence_counts(connection, owned, owned_independent_counts)
        replace_owned_rows(
            connection,
            "citation_group_members",
            members,
            owner_column="claim_identity",
            owners=owned,
            key_columns=("group_kind", "group_key", "claim_identity", "citation_id"),
        )
        removed_digests: list[str] = [str(row[3]) for row in removed]

        # Incremental ClaimEvidenceAttachment updates whose target Claim was not
        # modified in this batch: O(attached citations), never touching prior citations.
        independent_deltas: dict[str, int] = {}
        retired_candidates: list[tuple[str, str, str]] = []
        for attachment in attachments:
            claim_id = attachment.claim.qualified
            if claim_id in owned_set:
                continue
            if attachment.lifecycle.state == "live":
                if not _attachment_is_active(connection, claim_id):
                    continue
                for citation in attachment.backing.citations:
                    existing = connection.execute(
                        "SELECT 1 FROM citation_uses "
                        "WHERE owner_kind='Claim' AND owner_key=? AND use_key=?",
                        (claim_id, citation.citation_id),
                    ).fetchone()
                    if existing is not None:
                        continue
                    digest = citation.capture_digest
                    logical_source_id, commitment_digest, digest_kind, groups = insert_capture(
                        digest
                    )
                    if digest not in added_claim_captures:
                        added_claim_captures[digest] = (
                            logical_source_id,
                            commitment_digest,
                            digest_kind,
                        )
                    connection.execute(
                        "INSERT OR IGNORE INTO citation_uses VALUES ('Claim',?,?,?,?,?)",
                        (claim_id, citation.citation_id, digest, citation.origin, citation.role),
                    )
                    if citation.origin == "independent" and citation.role == "evidence":
                        independent_deltas[claim_id] = independent_deltas.get(claim_id, 0) + 1
                    connection.executemany(
                        "INSERT OR IGNORE INTO citation_group_members VALUES (?,?,?,?)",
                        [(kind, key, claim_id, citation.citation_id) for kind, key in groups],
                    )
            else:
                for citation in attachment.backing.citations:
                    retired_candidates.append(
                        (claim_id, citation.citation_id, citation.capture_digest)
                    )

        # Reconcile Claims whose ClaimType toggled revision_evidence without
        # rewriting the Claims themselves.
        reconcile_ids = sorted(set(reconcile_claim_evidence) - owned_set)
        if reconcile_ids:
            reconcile_active = _active_claim_evidence_citations(connection, reconcile_ids)
            active_pairs: set[tuple[str, str]] = set()
            for claim_id, items in reconcile_active.items():
                for citation_id, digest, origin, role in items:
                    active_pairs.add((claim_id, citation_id))
                    existing = connection.execute(
                        "SELECT 1 FROM citation_uses "
                        "WHERE owner_kind='Claim' AND owner_key=? AND use_key=?",
                        (claim_id, citation_id),
                    ).fetchone()
                    if existing is not None:
                        continue
                    logical_source_id, commitment_digest, digest_kind, groups = insert_capture(
                        digest
                    )
                    if digest not in added_claim_captures:
                        added_claim_captures[digest] = (
                            logical_source_id,
                            commitment_digest,
                            digest_kind,
                        )
                    connection.execute(
                        "INSERT OR IGNORE INTO citation_uses VALUES ('Claim',?,?,?,?,?)",
                        (claim_id, citation_id, digest, origin, role),
                    )
                    if origin == "independent" and role == "evidence":
                        independent_deltas[claim_id] = independent_deltas.get(claim_id, 0) + 1
                    connection.executemany(
                        "INSERT OR IGNORE INTO citation_group_members VALUES (?,?,?,?)",
                        [(kind, key, claim_id, citation_id) for kind, key in groups],
                    )
            all_live_uses = select_in(
                connection,
                "SELECT claim_identity, citation_id, capture_digest FROM claim_evidence_uses "
                "WHERE claim_identity IN ({})",
                reconcile_ids,
            )
            for claim_id, citation_id, digest in all_live_uses:
                if (str(claim_id), str(citation_id)) not in active_pairs:
                    retired_candidates.append((str(claim_id), str(citation_id), str(digest)))

        if retired_candidates:
            for claim_id, citation_id, digest in retired_candidates:
                still_inline = connection.execute(
                    "SELECT 1 FROM claim_inline_citations "
                    "WHERE claim_identity = ? AND citation_id = ? LIMIT 1",
                    (claim_id, citation_id),
                ).fetchone()
                if still_inline is not None:
                    continue
                still_live = connection.execute(
                    "SELECT 1 FROM claim_evidence_uses u "
                    "JOIN claim_evidence ce ON ce.identity = u.evidence_identity "
                    "WHERE u.claim_identity = ? AND u.citation_id = ? AND ce.lifecycle = 'live' "
                    "LIMIT 1",
                    (claim_id, citation_id),
                ).fetchone()
                if still_live is not None:
                    continue
                previous = connection.execute(
                    "SELECT origin, role FROM citation_uses "
                    "WHERE owner_kind='Claim' AND owner_key=? AND use_key=?",
                    (claim_id, citation_id),
                ).fetchone()
                if previous is None:
                    continue
                connection.execute(
                    "DELETE FROM citation_uses "
                    "WHERE owner_kind='Claim' AND owner_key=? AND use_key=?",
                    (claim_id, citation_id),
                )
                if previous[0] == "independent" and previous[1] == "evidence":
                    independent_deltas[claim_id] = independent_deltas.get(claim_id, 0) - 1
                connection.execute(
                    "DELETE FROM citation_group_members WHERE claim_identity=? AND citation_id=?",
                    (claim_id, citation_id),
                )
                removed_digests.append(digest)

        apply_independent_evidence_deltas(connection, independent_deltas)

        if added_claim_captures:
            connection.executemany(
                "INSERT OR IGNORE INTO claim_cited_captures VALUES (?,?,?,?)",
                [
                    (digest, logical_id, commitment_digest, digest_kind)
                    for digest, (logical_id, commitment_digest, digest_kind) in sorted(
                        added_claim_captures.items()
                    )
                ],
            )
        _prune_claim_cited_captures(connection, removed_digests)
        _cleanup_captures(connection, removed_digests)
        connection.execute("RELEASE populate_citations")
    except BaseException:
        connection.execute("ROLLBACK TO populate_citations")
        connection.execute("RELEASE populate_citations")
        raise


def _decimal_integer(value: object) -> int:
    if not isinstance(value, str) or not value.isascii() or not value.isdecimal():
        raise ProjectionFormatError("citation metadata requires an exact nonnegative integer")
    if len(value) > 1 and value.startswith("0"):
        raise ProjectionFormatError("citation integer metadata is not canonical")
    return int(value)


def _span_integer(row: Mapping[str, object], column: str) -> int:
    value = row[column]
    return value if type(value) is int else _decimal_integer(row[f"{column}_decimal"])


class CitationReader:
    """Read one bound SQLite publication; never establish acceptance or cache bodies."""

    def __init__(
        self, connection: sqlite3.Connection, exact_source: Callable[[str], bytes]
    ) -> None:
        self.connection = connection
        self.exact_source = exact_source

    def capture_contract_path(self, digest: str) -> str | None:
        row = self.connection.execute(
            "SELECT path FROM capture_contracts WHERE artifact_digest=?", (digest,)
        ).fetchone()
        return None if row is None else str(row[0])

    def owner_uses(self, kind: OwnerKind, key: str) -> tuple[dict[str, object], ...]:
        """SQL locator order; signed order belongs to the exact typed owner contract."""
        return self._rows(
            "SELECT owner_kind,owner_key,use_key,capture_digest,origin,role FROM citation_uses "
            "WHERE owner_kind=? AND owner_key=? ORDER BY use_key",
            (kind, key),
        )

    def _rows(self, sql: str, values: tuple[object, ...] = ()) -> tuple[dict[str, object], ...]:
        cursor = self.connection.execute(sql, values)
        names = tuple(column[0] for column in cursor.description)
        return tuple(dict(zip(names, row, strict=True)) for row in cursor)

    @staticmethod
    def _envelope(
        digest: str,
        bodies: BodyProjectionProtocol,
        envelopes: dict[str, CaptureEnvelopeAny],
        *,
        access: BodyAccessContext = _ACCESS,
    ) -> CaptureEnvelopeAny:
        envelope = envelopes.get(digest)
        if envelope is None:
            envelope = capture_envelope(bodies, digest, access=access)
            if capture_digest(envelope).tagged != digest:
                raise ProjectionFormatError("citation Capture differs from its exact envelope")
            envelopes[digest] = envelope
        return envelope

    def source_claim_uses(
        self,
        source_id: str,
        *,
        lifecycle: Literal["live", "retired"] | None = None,
    ) -> tuple[dict[str, object], ...]:
        """Return selected owner metadata without rereading immutable source bodies.

        Drives the lookup from ``claim_cited_captures`` (live-only MVCC index on
        ``logical_source_id``) so attestation-only Captures on the observed source
        are never scanned.
        """
        return self._rows(
            "SELECT u.*,c.path,c.artifact_digest,c.lifecycle,p.evidence_commitment_digest,"
            "p.commitment_byte_length_decimal,s.source_identity,s.coordinate_type,s.selector_type "
            "FROM claim_cited_captures cc INDEXED BY claim_cited_captures_by_logical_source "
            "CROSS JOIN captures p ON p.capture_digest=cc.capture_digest "
            "CROSS JOIN source_references s ON s.source_ref_key=p.source_ref_key "
            "CROSS JOIN citation_uses u INDEXED BY citations_by_capture "
            "ON u.capture_digest=cc.capture_digest "
            "CROSS JOIN claims c ON c.identity=u.owner_key "
            "WHERE cc.logical_source_id=? AND s.kind='external' AND u.owner_kind='Claim' "
            + ("AND c.lifecycle=? " if lifecycle is not None else "")
            + "ORDER BY c.path,u.use_key",
            (source_id,) if lifecycle is None else (source_id, lifecycle),
        )

    def conflicts(
        self,
        *,
        claim_identities: Iterable[str] | None = None,
    ) -> tuple[ProjectionFact, ...]:
        """Compute conflicts and witnesses together over complete relevant groups.

        Selected Claim queries read every group of each target, so capture
        precedence cannot hide an unvisited stronger conflict. A global worklist
        selects groups shared by live and retired Claims, not every Claim blob.
        """
        targets = None if claim_identities is None else set(claim_identities)
        groups: set[tuple[str, str]] = set()
        if targets is None:
            # Start at retired owners, then deduplicate before the live-member
            # probe. Probing before DISTINCT repeats a group scan for every
            # retired use and can make one large group quadratic.
            group_rows = self.connection.execute(
                "WITH retired_groups AS MATERIALIZED ("
                "SELECT DISTINCT r.group_kind,r.group_key "
                "FROM claims c INDEXED BY claims_by_lifecycle "
                "CROSS JOIN citation_group_members r ON r.claim_identity=c.identity "
                "WHERE c.lifecycle='retired') "
                "SELECT g.group_kind,g.group_key FROM retired_groups g "
                "WHERE EXISTS (SELECT 1 FROM citation_group_members l "
                "JOIN claims live ON live.identity=l.claim_identity "
                "WHERE l.group_kind=g.group_kind "
                "AND l.group_key=g.group_key AND live.lifecycle='live')"
            )
            groups.update((row[0], row[1]) for row in group_rows)
        else:
            for identity in sorted(targets):
                groups.update(
                    (row[0], row[1])
                    for row in self.connection.execute(
                        "SELECT group_kind,group_key FROM citation_group_members "
                        "WHERE claim_identity=?",
                        (identity,),
                    )
                )
        facts: list[ProjectionFact] = []
        for kind, key in sorted(groups):
            rows = self._rows(
                "SELECT u.*,c.path,c.artifact_digest,c.lifecycle,s.start_byte,s.end_byte,"
                "s.start_byte_decimal,s.end_byte_decimal FROM citation_group_members g "
                "JOIN citation_uses u ON u.owner_kind='Claim' AND u.owner_key=g.claim_identity "
                "AND u.use_key=g.citation_id JOIN claims c ON c.identity=g.claim_identity "
                "JOIN captures p USING(capture_digest) "
                "JOIN source_references s USING(source_ref_key) "
                "WHERE g.group_kind=? AND g.group_key=? ORDER BY c.path,u.use_key",
                (kind, key),
            )
            uses = [
                {
                    "capture_digest": {"$digest": row["capture_digest"]},
                    "citation_id": row["use_key"],
                    "claim_identity": row["owner_key"],
                    "claim_lifecycle": row["lifecycle"],
                    "claim_artifact_digest": {"$digest": row["artifact_digest"]},
                }
                for row in rows
            ]
            spans = (
                [
                    (_span_integer(row, "start_byte"), _span_integer(row, "end_byte"), use)
                    for row, use in zip(rows, uses, strict=True)
                ]
                if kind == "same_version_span"
                else []
            )
            facts.extend(
                _conflict_group_facts(
                    {key: uses} if kind == "capture" else {},
                    {key: uses} if kind == "exact_external" else {},
                    {key: spans} if kind == "same_version_span" else {},
                )
            )
        valued = [(fact, fact.value) for fact in facts if isinstance(fact.value, dict)]
        if targets is not None:
            valued = [
                (fact, value) for fact, value in valued if value["live_claim_identity"] in targets
            ]
        capture_precedence = {
            value["live_claim_identity"]
            for _, value in valued
            if value["relation_kind"] == "capture"
        }
        return tuple(
            sorted(
                (
                    fact
                    for fact, value in valued
                    if (
                        value["relation_kind"] == "capture"
                        or value["live_claim_identity"] not in capture_precedence
                    )
                ),
                key=lambda fact: fact.fact_key,
            )
        )


#: How many Captures accepted Claims cite: the one counter row their inserts and deletes keep.
CAPTURE_COUNT_SQL = "SELECT amount FROM capture_count WHERE singleton=1"
