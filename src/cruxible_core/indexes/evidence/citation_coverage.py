"""Coverage's retained full export, assembled from the shared SQL relationships.

The historical digest commits the complete accepted citation set. Exporting it
must visit that set, but does not decode all Claims or rebuild a second reverse
index. Capture availability and contract trust are checked for this read.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, overload

from cruxible_client.contracts.captures import (
    CaptureEnvelopeAny,
    capture_contract_digest,
    capture_contract_is_self_asserted,
    parse_capture_contract,
)
from cruxible_client.contracts.cas_contracts import BodyAccessContext, BodyProjectionProtocol
from cruxible_client.contracts.claim_verdicts import ObservationTrustGrade, observation_trust_grade
from cruxible_client.contracts.claims import (
    ClaimCitation,
)
from cruxible_client.contracts.errors import CasError, ProjectionFormatError
from cruxible_client.contracts.semantic import SemanticAddress
from cruxible_core.coverage.contracts import CoverageClaimCitationV2, LogicalSourceIdentity
from cruxible_core.coverage.indexes import (
    EvidenceCitationIndexV1,
    EvidenceCitationIndexV2,
    EvidenceCitationV1,
    EvidenceCitationV2,
    accepted_logical_source,
)
from cruxible_core.indexes.projection import AcceptedCoordinate

if TYPE_CHECKING:
    from cruxible_core.indexes.evidence.citation_sql import CitationReader


@dataclass(frozen=True)
class CitationAccess:
    """How one read classifies cited Captures (C14), from maintained metadata only.

    ``restricted`` names the restricted Captures among those asked (unknown
    kinds included: fail closed); ``self_asserted`` grades an exact kind
    version, superseded ones included (None: unresolved); ``withhold`` says
    whether this reader is denied restricted Captures, whose envelopes and
    bodies are then never read: their rows come from the index alone.
    """

    restricted: Callable[[Sequence[str]], set[str]]
    self_asserted: Callable[[str], bool | None]
    withhold: bool


@overload
def coverage_rows(
    reader: CitationReader,
    *,
    bodies: BodyProjectionProtocol,
    at: AcceptedCoordinate,
    version: Literal[1],
    access: CitationAccess | None = None,
    only_logical_sources: Sequence[LogicalSourceIdentity] | None = None,
    only_content_digests: Sequence[str] | None = None,
) -> tuple[EvidenceCitationIndexV1, dict[str, CaptureEnvelopeAny]]: ...


@overload
def coverage_rows(
    reader: CitationReader,
    *,
    bodies: BodyProjectionProtocol,
    at: AcceptedCoordinate,
    version: Literal[2] = 2,
    access: CitationAccess | None = None,
    only_logical_sources: Sequence[LogicalSourceIdentity] | None = None,
    only_content_digests: Sequence[str] | None = None,
) -> tuple[EvidenceCitationIndexV2, dict[str, CaptureEnvelopeAny]]: ...


def coverage_rows(
    reader: CitationReader,
    *,
    bodies: BodyProjectionProtocol,
    at: AcceptedCoordinate,
    version: Literal[1, 2] = 2,
    access: CitationAccess | None = None,
    only_logical_sources: Sequence[LogicalSourceIdentity] | None = None,
    only_content_digests: Sequence[str] | None = None,
) -> tuple[EvidenceCitationIndexV1 | EvidenceCitationIndexV2, dict[str, CaptureEnvelopeAny]]:
    """Reproduce retained V1/V2 bytes using indexed joins and exact CAS envelopes.

    V1 groups Captures by their commitment. V2 groups them by observed content
    (``captures.observed_content_digest``), which is the digest of the exact
    payload a Capture committed. With ``access`` (every served read), a row's
    access class is its Captures' kinds' (restricted if any is), and a Capture
    withheld from the reader contributes from the index without being read.
    Without it (index-level tests) every row is ``instance`` and trust reads
    the current contract. When ``only_logical_sources`` is given, the query
    uses ``captures_by_logical_source`` (and, when ``only_content_digests`` is
    also given, ``captures_by_commitment``) to load only citations relevant to
    those observed sources in O(affected).
    """
    group_column = "evidence_commitment_digest" if version == 1 else "observed_content_digest"
    grouped_captures: dict[tuple[str, str, int, str], list[dict[str, object]]] = {}

    def _group_key(row: dict[str, object]) -> tuple[str, str, int, str]:
        logical_id = row["logical_source_id"]
        if isinstance(logical_id, str):
            return (str(row["group_digest"]), str(row["source_kind"]), 1, logical_id)
        return (str(row["group_digest"]), str(row["source_kind"]), 0, "")

    truncated = False
    if only_logical_sources is None:
        all_rows = reader._rows(
            f"SELECT p.{group_column} AS group_digest,p.capture_digest,p.contract_digest,"
            "p.evidence_commitment_digest,p.commitment_byte_length_decimal,"
            "p.commitment_digest_kind,s.kind AS source_kind,s.source_identity,"
            "s.ledger_path,p.logical_source_id "
            "FROM captures p JOIN source_references s USING(source_ref_key) WHERE EXISTS "
            "(SELECT 1 FROM citation_uses u WHERE u.capture_digest=p.capture_digest "
            "AND u.owner_kind='Claim') "
            f"ORDER BY p.{group_column},s.kind,p.logical_source_id,p.capture_digest"
        )
        for row in all_rows:
            grouped_captures.setdefault(_group_key(row), []).append(row)
    else:
        wanted_pairs = {(src.plane, src.identity) for src in only_logical_sources}
        source_ids = sorted(
            {src.identity for src in only_logical_sources},
            key=lambda item: item.encode("utf-8"),
        )
        seen_digests: set[str] = set()
        seen_exact_bytes: set[str] = set()
        # Fetch all cited captures for the observed sources in one indexed pass
        # per chunk and group in memory, avoiding O(G^2) rescans of
        # captures_by_logical_source when one source carries many content digests.
        for offset in range(0, len(source_ids), 500):
            chunk = source_ids[offset : offset + 500]
            placeholders = ",".join("?" for _ in chunk)
            chunk_rows = reader._rows(
                f"SELECT p.{group_column} AS group_digest,p.capture_digest,p.contract_digest,"
                "p.evidence_commitment_digest,p.commitment_byte_length_decimal,"
                "p.commitment_digest_kind,s.kind AS source_kind,s.source_identity,"
                "s.ledger_path,p.logical_source_id "
                "FROM captures p INDEXED BY captures_by_logical_source "
                "JOIN source_references s USING(source_ref_key) "
                f"WHERE p.logical_source_id IN ({placeholders}) AND EXISTS "
                "(SELECT 1 FROM citation_uses u WHERE u.capture_digest=p.capture_digest "
                "AND u.owner_kind='Claim') "
                "ORDER BY p.capture_digest",
                tuple(chunk),
            )
            for row in chunk_rows:
                plane = str(row["source_kind"])
                logical_id = row["logical_source_id"]
                digest = str(row["capture_digest"])
                if (
                    isinstance(logical_id, str)
                    and (plane, logical_id) in wanted_pairs
                    and digest not in seen_digests
                ):
                    seen_digests.add(digest)
                    if str(row["commitment_digest_kind"]) == "exact_bytes":
                        seen_exact_bytes.add(digest)
                    grouped_captures.setdefault(_group_key(row), []).append(row)
        if only_content_digests:
            commitment_digests = sorted(set(only_content_digests))
            for offset in range(0, len(commitment_digests), 500):
                chunk = commitment_digests[offset : offset + 500]
                placeholders = ",".join("?" for _ in chunk)
                chunk_rows = reader._rows(
                    f"SELECT p.{group_column} AS group_digest,p.capture_digest,p.contract_digest,"
                    "p.evidence_commitment_digest,p.commitment_byte_length_decimal,"
                    "p.commitment_digest_kind,s.kind AS source_kind,s.source_identity,"
                    "s.ledger_path,p.logical_source_id "
                    "FROM captures p INDEXED BY captures_by_commitment "
                    "JOIN source_references s USING(source_ref_key) "
                    f"WHERE p.evidence_commitment_digest IN ({placeholders}) AND EXISTS "
                    "(SELECT 1 FROM citation_uses u WHERE u.capture_digest=p.capture_digest "
                    "AND u.owner_kind='Claim') "
                    "ORDER BY p.capture_digest",
                    tuple(chunk),
                )
                for row in chunk_rows:
                    digest = str(row["capture_digest"])
                    if digest not in seen_digests:
                        seen_digests.add(digest)
                        if str(row["commitment_digest_kind"]) == "exact_bytes":
                            seen_exact_bytes.add(digest)
                        grouped_captures.setdefault(_group_key(row), []).append(row)
        # Bounded O(observed) omission probe: a scoped index cannot establish
        # factual absence across the whole instance if any accepted Claim-cited
        # exact_bytes Capture was excluded (for example, a self-source passage
        # that might sit inside an observed file between other lines).
        probe_rows = reader._rows(
            "SELECT p.capture_digest "
            "FROM captures p INDEXED BY captures_by_exact_bytes "
            "WHERE p.commitment_digest_kind='exact_bytes' AND EXISTS ("
            "SELECT 1 FROM citation_uses u INDEXED BY citations_by_capture "
            "WHERE u.capture_digest=p.capture_digest AND u.owner_kind='Claim'"
            ") LIMIT ?",
            (len(seen_exact_bytes) + 1,),
        )
        truncated = any(str(row["capture_digest"]) not in seen_exact_bytes for row in probe_rows)
        for bucket in grouped_captures.values():
            bucket.sort(key=lambda item: str(item["capture_digest"]))

    capture_batches: list[tuple[dict[str, object], ...]] = [
        tuple(grouped_captures[key]) for key in sorted(grouped_captures)
    ]
    body_access = BodyAccessContext(principal_id="playbill-coverage", can_read_body=True)
    envelopes: dict[str, CaptureEnvelopeAny] = {}
    trust_by_contract: dict[str, ObservationTrustGrade] = {}
    citations: list[EvidenceCitationV1] = []

    def trust_of(contract_digest: str) -> ObservationTrustGrade:
        known_trust = trust_by_contract.get(contract_digest)
        if known_trust is not None:
            return known_trust
        if access is not None:
            asserted = access.self_asserted(contract_digest)
            if asserted is None:
                raise ProjectionFormatError("accepted CaptureContract is unavailable")
        else:
            path = reader.capture_contract_path(contract_digest)
            if path is None:
                raise ProjectionFormatError("accepted CaptureContract is unavailable")
            contract = parse_capture_contract(reader.exact_source(path), path=path)
            if capture_contract_digest(contract).tagged != contract_digest:
                raise ProjectionFormatError("accepted CaptureContract differs from its digest")
            asserted = capture_contract_is_self_asserted(contract)
        known_trust = observation_trust_grade("self-asserted" if asserted else "daemon-fetched")
        trust_by_contract[contract_digest] = known_trust
        return known_trust

    # Pass 1: classify restriction once across all matched Captures, then
    # resolve envelopes, withholding, and trust per batch while collecting all
    # available Capture digests so citation_uses can be fetched in batched SQL.
    all_candidate_digests = [
        str(capture["capture_digest"]) for captures in capture_batches for capture in captures
    ]
    all_restricted = (
        set()
        if access is None or not all_candidate_digests
        else access.restricted(all_candidate_digests)
    )
    all_withheld = all_restricted if access is not None and access.withhold else set()
    resolved_batches: list[
        tuple[
            list[tuple[str, ObservationTrustGrade]],
            set[str],
            CaptureEnvelopeAny | None,
            dict[str, object] | None,
        ]
    ] = []
    all_listed_digests: set[str] = set()
    for captures in capture_batches:
        digests = [str(capture["capture_digest"]) for capture in captures]
        restricted = all_restricted.intersection(digests)
        withheld = all_withheld.intersection(digests)
        first: CaptureEnvelopeAny | None = None
        first_row: dict[str, object] | None = None
        listed_with_trust: list[tuple[str, ObservationTrustGrade]] = []
        for capture in captures:
            digest = str(capture["capture_digest"])
            if digest in withheld:
                # C14: described from the index; its envelope is not read.
                first_row = first_row or capture
            else:
                try:
                    envelope = reader._envelope(digest, bodies, envelopes, access=body_access)
                except CasError:
                    continue
                if first is None:
                    first = envelope
            trust: ObservationTrustGrade = "proposer_observed"
            if version == 2:
                trust = trust_of(str(capture["contract_digest"]))
            listed_with_trust.append((digest, trust))
            all_listed_digests.add(digest)
        if first is None and first_row is None:
            continue
        resolved_batches.append((listed_with_trust, restricted, first, first_row))

    # Pass 2: batched citation_uses lookup in chunks of 500 (O(observed) SQL queries).
    uses_by_capture: dict[str, list[dict[str, object]]] = {}
    sorted_listed = sorted(all_listed_digests)
    for offset in range(0, len(sorted_listed), 500):
        chunk = sorted_listed[offset : offset + 500]
        placeholders = ",".join("?" for _ in chunk)
        for use in reader._rows(
            "SELECT u.capture_digest,u.use_key,u.role,u.origin,c.path "
            "FROM citation_uses u INDEXED BY citations_by_capture "
            "CROSS JOIN claims c ON c.identity=u.owner_key "
            f"WHERE u.capture_digest IN ({placeholders}) "
            "AND u.owner_kind='Claim' AND c.lifecycle='live' "
            "ORDER BY u.capture_digest,c.path,u.use_key",
            tuple(chunk),
        ):
            uses_by_capture.setdefault(str(use["capture_digest"]), []).append(use)

    # Pass 3: assemble citation rows.
    for listed_with_trust, restricted, first, first_row in resolved_batches:
        addresses: set[str] = set()
        associations: dict[tuple[bytes, bytes], CoverageClaimCitationV2] = {}
        listed: list[str] = []
        for digest, trust in listed_with_trust:
            listed.append(digest)
            for use in uses_by_capture.get(digest, ()):
                path = str(use["path"])
                addresses.add(path)
                if version == 1:
                    continue
                reference = ClaimCitation.model_validate(
                    {
                        "citation_id": use["use_key"],
                        "capture_digest": digest,
                        "role": use["role"],
                        "origin": use["origin"],
                    }
                )
                association = CoverageClaimCitationV2(
                    claim_address=SemanticAddress.claim_statement(path),
                    capture_digest=digest,
                    reference=reference,
                    observation_trust=trust,
                )
                associations[association.sort_key] = association
        if first is not None:
            described: dict[str, object] = dict(
                commitment_digest=first.commitment.digest,
                digest_kind=first.commitment.digest_kind,
                byte_length=first.commitment.byte_length,
                accepted_source=accepted_logical_source(first.source),
            )
        elif first_row is not None:
            described = _indexed_description(first_row)
        else:
            continue
        values = dict(
            **described,
            access_class="restricted" if restricted & set(listed) else "instance",
            capture_digests=tuple(listed),
            claim_addresses=tuple(
                SemanticAddress.claim_statement(path) for path in sorted(addresses)
            ),
        )
        if version == 2:
            citations.append(
                EvidenceCitationV2.model_validate(
                    {
                        **values,
                        "citation_associations": tuple(
                            associations[key] for key in sorted(associations)
                        ),
                    }
                )
            )
        else:
            citations.append(EvidenceCitationV1.model_validate(values))
    ordered = tuple(sorted(citations, key=lambda item: item.sort_key))
    if version == 2:
        return (
            EvidenceCitationIndexV2.model_validate(
                {"at": at, "citations": ordered, "truncated": truncated}
            ),
            envelopes,
        )
    return EvidenceCitationIndexV1(at=at, citations=ordered, truncated=truncated), envelopes


def _indexed_description(row: dict[str, object]) -> dict[str, object]:
    """A withheld Capture's row described by the citation index alone (no envelope read)."""

    from cruxible_core.coverage.contracts import LogicalSourceIdentity

    length = row["commitment_byte_length_decimal"]
    source: LogicalSourceIdentity | None = None
    if row["source_kind"] == "external":
        source = LogicalSourceIdentity(plane="external", identity=str(row["source_identity"]))
    elif row["source_kind"] == "ledger":
        source = LogicalSourceIdentity(plane="ledger", identity=str(row["ledger_path"]))
    return dict(
        commitment_digest=str(row["evidence_commitment_digest"]),
        digest_kind=str(row["commitment_digest_kind"]),
        byte_length=None if length is None else int(str(length)),
        accepted_source=source,
    )
