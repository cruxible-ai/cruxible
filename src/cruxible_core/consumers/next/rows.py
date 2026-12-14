"""Layer 2 of incremental next: each Claim row family's rows, kept per key.

next's Claim rows come from four families, each a function of a few keys'
inputs: a Claim's attestation threshold, a (predicate, qualifier, Subject)
slot's conflict and evidence rows, a Claim's new-capture door, and a dependent
Claim's stale backing inputs. Each key is derived by the very function the
full fold (``next``'s oracle) uses for it, from Layer 1's facts, and stored
with the half-open interval its answer holds on and the order the fold emits
it in (``emit_order``), so the stored rows, read in that order, are the rows
the fold would produce.

A Layer 1 change, a door event, a body landing or the passage of an interval
dirties only the keys that read it; a dependency source keeps the stale-input
entries it hands each dependent (``dependency_contributions``), so a source's
move rewrites only its dependents' rows. Every derivation here reads the
facts through one connection, so it sees Layer 1 exactly as the same
transaction is about to leave it.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from functools import partial
from typing import TYPE_CHECKING, Any

from pydantic import TypeAdapter

from cruxible_client.contracts.canonical import canonical_bytes
from cruxible_client.contracts.claim_verdicts import (
    ClaimVerdictResult,
    EvidenceFreshnessExpiration,
)
from cruxible_client.contracts.claims import (
    ClaimArtifact,
    claim_artifact_digest,
    claim_path,
    claim_statement_digest,
)
from cruxible_client.contracts.errors import ClaimNotFoundError
from cruxible_client.contracts.primitives import canonical_json
from cruxible_client.contracts.projection import AcceptedCoordinate
from cruxible_client.contracts.semantic import SemanticAddress
from cruxible_core.indexes.typed_state import LIVE_SELECTED_SLOT_CLAIMS_SQL, utc_microseconds

if TYPE_CHECKING:
    from cruxible_client.contracts.captures import CanonicalDuration
    from cruxible_core.indexes.projection import AcceptedProjectionCoordinate
    from cruxible_core.service.discovery.next import PlaybillNextItemV1
    from cruxible_core.service.evidence.evidence import ClaimVerdictReadContext

THRESHOLD = "threshold"
SLOT = "slot"
#: One live Claim's slot rows when its ClaimType has ``cardinality == "many"``.
SLOT_CLAIM = "slot_claim"
DOOR = "door"
SOURCE = "source"
DEPENDENCY = "dependency"
#: A governed snapshot SourceRegistration's citing-Claim drift rows, keyed per (source_id, Claim).
SNAPSHOT_SOURCE = "snapshot_source"
#: A (subject end, Subject keyed by it) link: its pair's subject-end entries.
END = "end"
#: The order the fold emits its families in; within one, ``emit_order`` decides.
FAMILY_RANK = {THRESHOLD: 0, SLOT: 1, SLOT_CLAIM: 1, DOOR: 2, DEPENDENCY: 3, SNAPSHOT_SOURCE: 4}

SCHEMA = """
CREATE TABLE row_keys (
 family TEXT NOT NULL, key TEXT NOT NULL, lower_us INTEGER, upper_us INTEGER,
 error_code TEXT, error_detail TEXT,
 PRIMARY KEY(family,key)
) STRICT;
CREATE INDEX row_keys_by_upper ON row_keys(upper_us) WHERE upper_us IS NOT NULL;
CREATE INDEX row_keys_by_lower ON row_keys(lower_us) WHERE lower_us IS NOT NULL;
CREATE INDEX row_keys_with_errors ON row_keys(family,key) WHERE error_code IS NOT NULL;
CREATE TABLE claim_rows (
 family TEXT NOT NULL, key TEXT NOT NULL, ordinal INTEGER NOT NULL,
 emit_order TEXT NOT NULL, row_json TEXT NOT NULL, PRIMARY KEY(family,key,ordinal)
) STRICT;
CREATE TABLE row_reads (
 read_key TEXT NOT NULL, family TEXT NOT NULL, key TEXT NOT NULL,
 PRIMARY KEY(read_key,family,key)
) STRICT, WITHOUT ROWID;
CREATE INDEX row_reads_by_key ON row_reads(family,key);
CREATE TABLE dependency_contributions (
 source TEXT NOT NULL, dependent TEXT NOT NULL, ordinal INTEGER NOT NULL,
 entry_json TEXT NOT NULL, PRIMARY KEY(source,dependent,ordinal)
) STRICT;
CREATE INDEX contributions_by_dependent ON dependency_contributions(dependent,source);
"""
#: The Layer 2 tables, in the order a dump lists them.
TABLES = ("row_keys", "claim_rows", "row_reads", "dependency_contributions")

_VERDICTS: TypeAdapter[ClaimVerdictResult] = TypeAdapter(ClaimVerdictResult)
_FACT_COLUMNS = (
    "claim_id",
    "path",
    "artifact_digest",
    "lifecycle",
    "res_slot",
    "conflict_slot",
    "claim_type_digest",
    "input_digests",
    "lineage_digests",
    "lineage_complete",
    "verdict_json",
    "verdict",
    "currency",
    "status",
    "visible",
    "lower_us",
    "upper_us",
    "error_code",
    "subject_path",
    "object_path",
    "pin_targets",
    "is_key",
)


def _json(value: object) -> str:
    return canonical_json(value)


def _error_code(exc: BaseException) -> str:
    code = getattr(exc, "code", None) or getattr(exc, "error_code", None)
    return type(exc).__name__ if not isinstance(code, str) else f"{type(exc).__name__}:{code}"


def _intersect(
    intervals: Iterable[tuple[int | None, int | None]],
) -> tuple[int | None, int | None]:
    lower: int | None = None
    upper: int | None = None
    for low, high in intervals:
        if low is not None and (lower is None or low > lower):
            lower = low
        if high is not None and (upper is None or high < upper):
            upper = high
    return lower, upper


@dataclass
class KeyRows:
    """One key's derived rows, the interval they hold on, and what they read."""

    family: str
    key: str
    rows: list[tuple[tuple[Any, ...], PlaybillNextItemV1]] = field(default_factory=list)
    lower: int | None = None
    upper: int | None = None
    reads: set[str] = field(default_factory=set)
    error: tuple[str, str] | None = None
    #: A dependency source's stale-input entries, by dependent.
    contributions: list[tuple[str, dict[str, object]]] = field(default_factory=list)


@dataclass
class RowsDelta:
    """The keys one pass derived again; ``None`` deletes a key."""

    keys: dict[tuple[str, str], KeyRows | None] = field(default_factory=dict)


class RowContext:
    """What one pass's derivations share: the coordinate, the instant and the facts."""

    def __init__(
        self,
        instance: Any,
        coordinate: AcceptedProjectionCoordinate,
        connection: sqlite3.Connection,
        *,
        at: datetime,
        expiring_within: CanonicalDuration,
    ) -> None:
        from cruxible_core.service.evidence.evidence import ClaimVerdictReadContext

        self.instance = instance
        self.coordinate = coordinate
        self.public = AcceptedCoordinate.from_internal(coordinate)
        self.connection = connection
        self.at = at
        self.at_us = utc_microseconds(at)
        self.expiring_within = expiring_within
        self.reads: ClaimVerdictReadContext = ClaimVerdictReadContext(instance, coordinate)
        self.threshold_types: dict[str, Any] = {}
        self._threshold_law: Mapping[str, Any] | None = None
        self.set_types: dict[str, Any] = {}
        #: Raise a derivation's error instead of recording it (a read refusing as the fold does).
        self.strict = False
        self._facts: dict[str, dict[str, Any] | None] = {}

    # -- facts --------------------------------------------------------------

    def facts(
        self, claim_ids: Iterable[str], *, include_lineage: bool = False
    ) -> dict[str, dict[str, Any] | None]:
        from cruxible_core.consumers.next import facts as next_facts

        claim_ids = tuple(claim_ids)
        wanted = sorted(
            {
                claim_id
                for claim_id in claim_ids
                if claim_id not in self._facts
                or (
                    include_lineage
                    and (cached := self._facts[claim_id]) is not None
                    and cached["lineage_complete"] is not None
                    and cached["lineage_digests"] is None
                )
            }
        )
        if wanted:
            found = next_facts._stored_facts(
                self.connection, wanted, include_lineage=include_lineage
            )
            for claim_id in wanted:
                self._facts[claim_id] = found.get(claim_id)
        return {claim_id: self._facts[claim_id] for claim_id in claim_ids}

    def fact(self, claim_id: str) -> dict[str, Any] | None:
        return self.facts((claim_id,))[claim_id]

    def verdict(self, fact: Mapping[str, Any] | None) -> ClaimVerdictResult | None:
        from cruxible_core.consumers.next import facts as next_facts

        if fact is None or fact["verdict_json"] is None:
            return None
        return next_facts.decode_verdict(fact["verdict_json"], evaluation_time=self.at)

    def verdict_for_slot(
        self,
        fact: Mapping[str, Any] | None,
        *,
        expiring_within: CanonicalDuration,
        boundaries: set[datetime],
    ) -> ClaimVerdictResult | None:
        """Return a Claim's verdict for ``slot_rows`` in O(1) when not emitting freshness rows.

        Horizon-free Claims and non-expiring freshness Claims under the default lead use
        only the O(1) verdict summary plus up to 4 ``LIMIT 1`` index seeks on
        ``claim_freshness`` to preserve exact time boundaries. Full hydration from
        ``claim_freshness`` runs only when emitting ``evidence_expiring`` or
        ``claim_stale_evidence`` rows, or when serving a custom ``expiring_within``.
        """

        from cruxible_core.consumers.next import facts as next_facts
        from cruxible_core.service.discovery.next import DEFAULT_EXPIRING_WITHIN_MICROSECONDS

        if fact is None or fact["verdict_json"] is None:
            return None
        raw = str(fact["verdict_json"])
        parsed = json.loads(raw)
        if parsed.get("fmt") != next_facts._VERDICT_SUMMARY_FORMAT:
            return next_facts.decode_verdict(raw, evaluation_time=self.at)
        if not parsed.get("fe"):
            return next_facts._summary_to_verdict(parsed, evaluation_time=self.at)
        claim_rowid = fact.get("_rowid")
        if claim_rowid is None:
            row = self.connection.execute(
                "SELECT id FROM claim_facts WHERE claim_id=?", (str(fact["claim_id"]),)
            ).fetchone()
            if row is None:
                return next_facts._summary_to_verdict(parsed, evaluation_time=self.at)
            claim_rowid = int(row[0])
        else:
            claim_rowid = int(claim_rowid)

        verdict_val = parsed["v"]
        at_us = self.at_us
        if (
            at_us is not None
            and expiring_within.microseconds == DEFAULT_EXPIRING_WITHIN_MICROSECONDS
            and verdict_val != "stale_evidence"
        ):
            next_lead_row = self.connection.execute(
                "SELECT lead_start_us FROM claim_freshness "
                "INDEXED BY claim_freshness_by_lead "
                "WHERE claim_rowid=? AND lead_start_us>? "
                "ORDER BY lead_start_us ASC LIMIT 1",
                (claim_rowid, at_us),
            ).fetchone()
            next_exp_row = self.connection.execute(
                "SELECT expires_at_us FROM claim_freshness "
                "INDEXED BY claim_freshness_by_expiry "
                "WHERE claim_rowid=? AND expires_at_us>? "
                "ORDER BY expires_at_us ASC LIMIT 1",
                (claim_rowid, at_us),
            ).fetchone()
            if (
                verdict_val not in {"supported", "contradicted", "unresolved"}
                or next_lead_row is not None
                or next_exp_row is None
            ):
                prev_lead_row = self.connection.execute(
                    "SELECT lead_start_us FROM claim_freshness "
                    "INDEXED BY claim_freshness_by_lead "
                    "WHERE claim_rowid=? AND lead_start_us<=? "
                    "ORDER BY lead_start_us DESC LIMIT 1",
                    (claim_rowid, at_us),
                ).fetchone()
                prev_exp_row = self.connection.execute(
                    "SELECT expires_at_us FROM claim_freshness "
                    "INDEXED BY claim_freshness_by_expiry "
                    "WHERE claim_rowid=? AND expires_at_us<=? "
                    "ORDER BY expires_at_us DESC LIMIT 1",
                    (claim_rowid, at_us),
                ).fetchone()
                for found_row in (prev_lead_row, next_lead_row, prev_exp_row, next_exp_row):
                    if found_row is not None:
                        boundaries.add(next_facts._us_to_datetime(int(found_row[0])))
                return next_facts._summary_to_verdict(parsed, evaluation_time=self.at)

        fresh_rows = self.connection.execute(
            "SELECT cd.digest,cf.observed_at_us,cf.expires_at_us,rd.digest,cf.reobserved_at_us,"
            "cf.observed_tz_offset_s,cf.reobserved_tz_offset_s "
            "FROM claim_freshness cf "
            "JOIN intern_digests cd ON cd.id=cf.capture_id "
            "LEFT JOIN intern_digests rd ON rd.id=cf.reobserved_by_id "
            "WHERE cf.claim_rowid=?",
            (claim_rowid,),
        ).fetchall()
        expirations = tuple(
            sorted(
                (
                    EvidenceFreshnessExpiration(
                        capture_digest=next_facts._unpack_digest(f_row[0]),
                        observed_at=next_facts._us_to_datetime(
                            int(f_row[1]), None if f_row[5] is None else int(f_row[5])
                        ),
                        expires_at=next_facts._us_to_datetime(
                            int(f_row[2]),
                            (
                                (None if f_row[5] is None else int(f_row[5]))
                                if f_row[4] is None
                                else (None if f_row[6] is None else int(f_row[6]))
                            ),
                        ),
                        reobserved_by=(
                            None if f_row[3] is None else next_facts._unpack_digest(f_row[3])
                        ),
                        reobserved_at=(
                            None
                            if f_row[4] is None
                            else next_facts._us_to_datetime(
                                int(f_row[4]), None if f_row[6] is None else int(f_row[6])
                            )
                        ),
                    )
                    for f_row in fresh_rows
                ),
                key=lambda item: item.capture_digest.encode("ascii"),
            )
        )
        supporting = tuple(item.capture_digest for item in expirations)
        return next_facts._summary_to_verdict(
            parsed,
            evaluation_time=self.at,
            freshness_expirations=expirations,
            supporting_evidence_digests=supporting,
        )

    def claim(self, claim_id: str) -> ClaimArtifact | None:
        try:
            return self.reads.claim(claim_id)
        except ClaimNotFoundError:
            return None

    def interval(self, fact: Mapping[str, Any] | None) -> tuple[int | None, int | None]:
        return (None, None) if fact is None else (fact["lower_us"], fact["upper_us"])

    def claims_by(self, table: str, column: str, values: Iterable[str]) -> set[str]:
        wanted = sorted(set(values))
        found: set[str] = set()
        for start in range(0, len(wanted), 500):
            chunk = wanted[start : start + 500]
            found.update(
                str(row[0])
                for row in self.connection.execute(
                    f"SELECT claim_id FROM {table} "
                    f"WHERE {column} IN ({','.join('?' for _ in chunk)})",
                    chunk,
                )
            )
        return found

    def slot_members(self, res_slot: str) -> list[ClaimArtifact]:
        """The live Claims of one (predicate, Subject) slot at the coordinate: one seek."""

        key = json.loads(res_slot)
        subject = SemanticAddress.model_validate(key["subject"])
        with self.instance.bind_accepted_projection(self.coordinate) as projection:
            identities = tuple(
                str(row[0])
                for row in projection.typed.connection.execute(
                    LIVE_SELECTED_SLOT_CLAIMS_SQL,
                    (
                        subject.artifact_path,
                        key["predicate"],
                        subject.selector.scheme,
                        subject.selector.value,
                    ),
                )
            )
        members = [self.reads.claim(identity) for identity in identities]
        # The index only locates rows; the parsed statement is the authority.
        return [claim for claim in members if slot_key(claim, qualifier=False) == res_slot]

    def threshold_law(self) -> Mapping[str, Any]:
        """The lazy law-evidence map the threshold fold reads, through the fold's own accessor."""

        from cruxible_core.service.discovery.next import _claim_threshold_evidence

        if self._threshold_law is None:
            self._threshold_law = _claim_threshold_evidence(self.instance, at=self.coordinate)
        return self._threshold_law

    # -- the door -----------------------------------------------------------

    def door_events(
        self, claim_id: str, *, basis: str, artifact_digest: str | None = None
    ) -> list[tuple[int, Any, Any]]:
        """This Claim's door events of one basis (of one version), in chain order."""

        rows = self.connection.execute(
            "SELECT chain_pos,event_digest FROM door_events WHERE claim_identity=? AND basis=?"
            + ("" if artifact_digest is None else " AND claim_artifact_digest=?")
            + " ORDER BY chain_pos",
            (claim_id, basis) if artifact_digest is None else (claim_id, basis, artifact_digest),
        ).fetchall()
        if not rows:
            return []
        pairs = self.instance.claim_attestation_evidence_store().event_pairs(
            str(row[1]) for row in rows
        )
        return [
            (int(row[0]), event, payload) for row, (event, payload) in zip(rows, pairs, strict=True)
        ]


def slot_key(claim: ClaimArtifact, *, qualifier: bool) -> str:
    key: dict[str, object] = {
        "predicate": claim.statement.predicate,
        "subject": claim.statement.subject.model_dump(mode="json"),
    }
    if qualifier:
        key["qualifier"] = claim.statement.qualifier
    return canonical_bytes(key).decode("utf-8")


def res_slot_of(conflict_slot: str) -> str:
    key = json.loads(conflict_slot)
    key.pop("qualifier")
    return canonical_bytes(key).decode("utf-8")


# -- the families -------------------------------------------------------------


def threshold_key(context: RowContext, claim_id: str) -> KeyRows | None:
    """One live Claim's attestation-threshold rows, rule by rule."""

    from cruxible_core.service.discovery.next import _claim_threshold_rows

    claim = context.claim(claim_id)
    if claim is None or claim.lifecycle.state != "live":
        return None
    result = KeyRows(THRESHOLD, claim_id)
    boundaries: set[datetime] = set()
    try:
        events = context.door_events(
            claim_id,
            basis="examined_existing",
            artifact_digest=claim_artifact_digest(claim).tagged,
        )
        rows = _claim_threshold_rows(
            context.instance,
            accepted=context.coordinate,
            tree=context.reads.tree,
            claim=claim,
            law_evidence=context.threshold_law(),
            claim_types=context.threshold_types,
            evaluation_time=context.at,
            door_events=[(event, payload) for _position, event, payload in events],
            time_boundaries=boundaries,
        )
    except Exception as exc:  # noqa: BLE001 - recorded, and raised again on read
        if context.strict:
            raise
        result.error = (_error_code(exc), str(exc))
        return result
    if not rows and not boundaries:
        return None
    result.rows = [
        ((FAMILY_RANK[THRESHOLD], claim_id, ordinal), row) for ordinal, row in enumerate(rows)
    ]
    result.lower, result.upper = _boundary_interval(boundaries, context.at)
    return result


def slot_rows(
    context: RowContext, conflict_slot: str, *, expiring_within: CanonicalDuration
) -> KeyRows | None:
    """One (predicate, qualifier, Subject) slot's rows: its conflict, else its members'."""

    from cruxible_client.contracts.claim_types import claim_type_path
    from cruxible_client.contracts.errors import CruxibleError
    from cruxible_core.service.discovery.next import _claim_slot_rows

    parsed_slot = json.loads(conflict_slot)
    predicate = str(parsed_slot["predicate"])
    try:
        claim_type = context.reads.claim_type(claim_type_path(predicate))
    except CruxibleError:
        claim_type = None
    if claim_type is not None and claim_type.cardinality == "many":
        return None
    res_slot = res_slot_of(conflict_slot)
    contenders = context.slot_members(res_slot)
    members = [claim for claim in contenders if slot_key(claim, qualifier=True) == conflict_slot]
    if not members:
        return None
    facts = context.facts(claim.identity.qualified for claim in contenders)
    result = KeyRows(SLOT, conflict_slot)
    boundaries: set[datetime] = set()
    verdicts = {
        claim.identity.qualified: verdict
        for claim in members
        if (
            verdict := context.verdict_for_slot(
                facts[claim.identity.qualified],
                expiring_within=expiring_within,
                boundaries=boundaries,
            )
        )
        is not None
    }
    statuses = {
        claim.identity.name: fact["status"]
        for claim in members
        if (fact := facts[claim.identity.qualified]) is not None
    }
    try:
        rows = _claim_slot_rows(
            context.instance,
            coordinate=context.public,
            internal=context.coordinate,
            group=members,
            resolution_statuses=statuses,
            verdicts_by_identity=verdicts,
            evaluation_time=context.at,
            expiring_within=expiring_within,
            time_boundaries=boundaries,
            claim_types=context.set_types,
        )
    except Exception as exc:  # noqa: BLE001 - recorded, and raised again on read
        if context.strict:
            raise
        result.error = (_error_code(exc), str(exc))
        return result
    first = members[0].identity.qualified
    result.rows = [((FAMILY_RANK[SLOT], first, ordinal), row) for ordinal, row in enumerate(rows)]
    # Its statuses rest on every contender's verdict in the (predicate, Subject) slot.
    result.lower, result.upper = _intersect(
        (
            _boundary_interval(boundaries, context.at),
            *(context.interval(fact) for fact in facts.values()),
        )
    )
    return result


def slot_claim_rows(
    context: RowContext, claim_id: str, *, expiring_within: CanonicalDuration
) -> KeyRows | None:
    """One live Claim's rows in a ``cardinality == "many"`` slot, isolated from siblings.

    Many-valued ClaimTypes always use ``selector == "all"`` and never emit cross-Claim
    ``claim_conflicted`` rows, so each Claim's slot rows depend solely on its own fact,
    verdict, and ClaimType.
    """

    from cruxible_core.service.discovery.next import _claim_slot_rows

    fact = context.fact(claim_id)
    if fact is None or fact["lifecycle"] != "live" or fact.get("cardinality") != "many":
        return None
    result = KeyRows(SLOT_CLAIM, claim_id)
    boundaries: set[datetime] = set()
    verdict = context.verdict_for_slot(
        fact,
        expiring_within=expiring_within,
        boundaries=boundaries,
    )
    if (
        verdict is not None
        and fact["error_code"] is None
        and verdict.verdict not in {"stale_evidence", "uncovered"}
        and not verdict.freshness_expirations
    ):
        lower, upper = _intersect(
            (_boundary_interval(boundaries, context.at), context.interval(fact))
        )
        if lower is None and upper is None:
            return None
        result.lower, result.upper = lower, upper
        return result
    claim = context.claim(claim_id)
    if claim is None or claim.lifecycle.state != "live":
        return None
    verdicts = {} if verdict is None else {claim_id: verdict}
    statuses = {} if fact["status"] is None else {claim.identity.name: fact["status"]}
    try:
        derived = _claim_slot_rows(
            context.instance,
            coordinate=context.public,
            internal=context.coordinate,
            group=[claim],
            resolution_statuses=statuses,
            verdicts_by_identity=verdicts,
            evaluation_time=context.at,
            expiring_within=expiring_within,
            time_boundaries=boundaries,
            claim_types=context.set_types,
        )
    except Exception as exc:  # noqa: BLE001 - recorded, and raised again on read
        if context.strict:
            raise
        result.error = (_error_code(exc), str(exc))
        return result
    lower, upper = _intersect((_boundary_interval(boundaries, context.at), context.interval(fact)))
    if not derived and lower is None and upper is None:
        return None
    result.rows = [
        ((FAMILY_RANK[SLOT_CLAIM], claim_id, ordinal), row) for ordinal, row in enumerate(derived)
    ]
    result.lower, result.upper = lower, upper
    return result


def door_key(context: RowContext, claim_id: str) -> KeyRows | None:
    """One Claim's new-capture door rows, in the fold's observation order."""

    return door_keys(context, (claim_id,))[claim_id]


@dataclass
class _DoorPlan:
    """One Claim's door derivation in progress: its fold and what it has produced."""

    result: KeyRows
    fold: Any
    boundaries: set[datetime] = field(default_factory=set)


def door_keys(context: RowContext, claim_ids: Iterable[str]) -> dict[str, KeyRows | None]:
    """These Claims' door rows, their observations taken in the fold's one global order.

    The fold takes every new-capture observation in a single sequence: the door
    events in chain order, then the accepted attestations no event carries, by
    attestation instant and envelope digest. Each Claim keeps its own rows and
    reads, exactly as a key derived alone; taking the observations of several
    Claims together, in that sequence, means a strict derivation fails at the
    observation the fold first fails at, however the Claims interleave.
    """

    from cruxible_client.contracts.claim_attestations import claim_attestation_v2_envelope_digest
    from cruxible_core.service.claims.claims import claim_law_evidence_by_artifact_for_path
    from cruxible_core.service.discovery.next import _DoorFold

    found: dict[str, KeyRows | None] = {}
    plans: dict[str, _DoorPlan] = {}
    observations: list[tuple[tuple[Any, ...], str, Any, str | None, bool | None]] = []
    for claim_id in sorted(set(claim_ids)):
        result = KeyRows(DOOR, claim_id)
        try:
            events = context.door_events(claim_id, basis="new_capture")
            with context.instance.bind_accepted_projection(context.coordinate) as projection:
                accepted = projection.typed.claim_attestations(
                    basis="new_capture", claim_identities=(claim_id,)
                )
            seen = {
                claim_attestation_v2_envelope_digest(payload.attestation)
                for _position, _event, payload in events
            }
            mine: list[tuple[tuple[Any, ...], str, Any, str | None, bool | None]] = [
                (
                    (0, position),
                    claim_id,
                    payload.attestation,
                    event.event_digest,
                    payload.current_at_append,
                )
                for position, event, payload in events
            ]
            mine.extend(
                (
                    (
                        1,
                        utc_microseconds(envelope.statement.attested_at),
                        claim_attestation_v2_envelope_digest(envelope),
                    ),
                    claim_id,
                    envelope,
                    None,
                    None,
                )
                for envelope in accepted
                if claim_attestation_v2_envelope_digest(envelope) not in seen
            )
            if not mine:
                found[claim_id] = None
                continue
            fold = _DoorFold(
                context.instance,
                context.coordinate,
                law_by_artifact=partial(
                    claim_law_evidence_by_artifact_for_path,
                    context.instance,
                    at=context.coordinate,
                    path=claim_path(claim_id.removeprefix("Claim:")),
                ),
                claim_types=context.set_types,
            )
        except Exception as exc:  # noqa: BLE001 - recorded, and raised again on read
            if context.strict:
                raise
            result.error = (_error_code(exc), str(exc))
            found[claim_id] = result
            continue
        plans[claim_id] = _DoorPlan(result, fold)
        observations.extend(mine)
    for order, claim_id, envelope, event_digest, current_at_append in sorted(
        observations, key=lambda observation: observation[0]
    ):
        plan = plans[claim_id]
        if plan.result.error is not None:
            continue
        try:
            rows = plan.fold.rows(
                envelope,
                event_digest=event_digest,
                current_at_append=current_at_append,
                evaluation_time=context.at,
                time_boundaries=plan.boundaries,
            )
        except Exception as exc:  # noqa: BLE001 - recorded, and raised again on read
            if context.strict:
                raise
            plan.result.rows = []
            plan.result.error = (_error_code(exc), str(exc))
            continue
        plan.result.rows.extend(
            ((FAMILY_RANK[DOOR], *order, ordinal), row) for ordinal, row in enumerate(rows)
        )
        plan.result.reads.update(
            f"capture:{digest}" for digest in envelope.statement.cited_capture_digests
        )
    for claim_id, plan in plans.items():
        if plan.result.error is None:
            plan.result.reads.update(
                f"capture:{digest}" for digest in plan.fold.read_captures(claim_id)
            )
            plan.result.lower, plan.result.upper = _boundary_interval(plan.boundaries, context.at)
        found[claim_id] = plan.result
    return found


def source_edge_key(source_id: str, dependent_id: str) -> str:
    """The dependency-source key of one (source Claim, dependent Claim) edge."""

    return f"{source_id}|{dependent_id}"


def source_key(context: RowContext, key: str) -> KeyRows | None:
    """One (source, dependent) edge's stale-input entries."""

    return source_keys(context, (key,))[key]


def source_keys(context: RowContext, keys: Iterable[str]) -> dict[str, KeyRows | None]:
    """Each (source, dependent) edge's stale-input entries, unbounded across dependents.

    Grouped by source so a hub change reads the source's fact, Claim and
    lineage once and batch-reads the dirtied dependents' facts, while a
    single-leaf refresh reads only that one source and that one leaf.
    """

    from cruxible_client.contracts.artifacts import ArtifactIdentity
    from cruxible_client.contracts.query.grammar import byte_sorted
    from cruxible_core.query.impact import (
        DependencyImpactSourceV1,
        _dependent,
        _dependent_order,
        _matching_pins,
    )
    from cruxible_core.service.discovery.next import stale_input_entries

    found: dict[str, KeyRows | None] = {}
    by_source: dict[str, list[tuple[str, str]]] = {}
    needed_ids: set[str] = set()
    for key in sorted(set(keys)):
        found[key] = None
        source_id, sep, dep_id = key.partition("|")
        if not sep or not source_id or not dep_id or source_id == dep_id:
            continue
        by_source.setdefault(source_id, []).append((key, dep_id))
        needed_ids.add(source_id)
        needed_ids.add(dep_id)
    if not by_source:
        return found
    from cruxible_core.consumers.next import facts as next_facts

    facts = context.facts(needed_ids)
    for source_id, items in sorted(by_source.items()):
        source_fact = facts.get(source_id)
        if source_fact is None or source_fact["lineage_complete"] is None:
            continue
        source_rowid = int(source_fact["_rowid"])
        dep_rowids = sorted(
            {
                int(dep_fact["_rowid"])
                for _key, dep_id in items
                if (dep_fact := facts.get(dep_id)) is not None
            }
        )
        matched_by_dep_rowid: dict[int, list[str]] = {}
        for start in range(0, len(dep_rowids), 400):
            chunk = dep_rowids[start : start + 400]
            marks = ",".join("?" for _ in chunk)
            for dep_rowid, raw_digest in context.connection.execute(
                "SELECT sd.dep_rowid, d.digest "
                "FROM source_dependents sd INDEXED BY source_dependents_by_dep "
                "JOIN intern_digests d ON d.id = sd.digest_id "
                f"WHERE sd.dep_rowid IN ({marks}) AND sd.source_rowid = ?",
                (*chunk, source_rowid),
            ):
                matched_by_dep_rowid.setdefault(int(dep_rowid), []).append(
                    next_facts._unpack_digest(raw_digest)
                )
        source_interval = context.interval(source_fact)
        source_visible = source_fact["visible"] == 1 and source_fact["error_code"] is None
        source_claim: ClaimArtifact | None = None
        source_loaded = False
        source_view: DependencyImpactSourceV1 | None = None
        pinned: ArtifactIdentity | None = None
        source_identity = source_id
        for key, dep_id in items:
            dep_fact = facts.get(dep_id)
            if dep_fact is None:
                continue
            matched_inputs = matched_by_dep_rowid.get(int(dep_fact["_rowid"]), ())
            dep_pins = json.loads(dep_fact["pin_targets"])
            if not (matched_inputs or source_id in dep_pins):
                continue
            lower, upper = _intersect((source_interval, context.interval(dep_fact)))
            contributions: list[tuple[str, dict[str, object]]] = []
            if source_visible and dep_fact["lifecycle"] == "live" and dep_fact["visible"] == 1:
                if not source_loaded:
                    source_loaded = True
                    source_claim = context.claim(source_id)
                    if source_claim is not None:
                        identity = source_claim.identity
                        source_identity = identity.qualified
                        path = claim_path(identity.name)
                        accepted_digest = claim_artifact_digest(source_claim).tagged
                        source_view = DependencyImpactSourceV1(
                            address=SemanticAddress.claim_statement(path),
                            claim_path=path,
                            identity=source_identity,
                            statement_digest=claim_statement_digest(source_claim.statement).tagged,
                            accepted_artifact_digest=accepted_digest,
                            lifecycle_state=source_claim.lifecycle.state,
                            predecessor_digest=source_claim.lifecycle.predecessor_digest,
                            searched_artifact_digests=(accepted_digest,),
                            verdict=str(source_fact["verdict"]),
                            currency=str(source_fact["currency"]),
                        )
                        pinned = ArtifactIdentity(kind=identity.kind, name=identity.name)
                if source_view is not None and pinned is not None:
                    dep_claim = context.claim(dep_id)
                    if dep_claim is not None:
                        used_inputs = byte_sorted(
                            tuple(
                                set(matched_inputs).intersection(
                                    dep_claim.backing.input_claim_digests
                                )
                            )
                        )
                        pins = _matching_pins(dep_claim.pins, pinned)
                        if used_inputs or pins:
                            address = SemanticAddress.claim_statement(str(dep_fact["path"]))
                            edge_dependents = [
                                *(
                                    _dependent(
                                        kind="Claim",
                                        address=address,
                                        identity=dep_claim.identity.qualified,
                                        artifact_digest=str(dep_fact["artifact_digest"]),
                                        dependency_kind="backing_input",
                                        used_pin_role=None,
                                        source=source_view,
                                        used_artifact_digest=digest,
                                        dependent_verdict=dep_fact["verdict"],
                                        dependent_currency=dep_fact["currency"],
                                    )
                                    for digest in used_inputs
                                ),
                                *(
                                    _dependent(
                                        kind="Claim",
                                        address=address,
                                        identity=dep_claim.identity.qualified,
                                        artifact_digest=str(dep_fact["artifact_digest"]),
                                        dependency_kind="pin",
                                        used_pin_role=pin.role,
                                        source=source_view,
                                        used_artifact_digest=pin.artifact_digest,
                                        dependent_verdict=dep_fact["verdict"],
                                        dependent_currency=dep_fact["currency"],
                                    )
                                    for pin in pins
                                ),
                            ]
                            edge_dependents.sort(key=_dependent_order)
                            contributions = stale_input_entries(
                                source_identity,
                                edge_dependents,
                                lineage_complete=bool(source_fact["lineage_complete"]),
                            )
            if contributions or lower is not None or upper is not None:
                found[key] = KeyRows(
                    SOURCE,
                    key,
                    lower=lower,
                    upper=upper,
                    contributions=contributions,
                )
    return found


def end_key(end: str, pair: str) -> str:
    """The subject-end key of one (end, Subject keyed by it) link."""

    return _json([end, pair])


#: Linked Subjects an end key batch reads per query (a hub's fan-out is paged).
END_PAGE = 500


def end_keys(context: RowContext, keys: Iterable[str]) -> dict[str, KeyRows | None]:
    """Each (end, pair) key's subject-end entries (``subject_end_entries``).

    Per end: one indexed probe for a live observation (an observed end has no
    entries, whatever its pairs hold) and one read of its retired observations;
    then the pairs in pages of ``END_PAGE``, one query a page over those pairs'
    own Claims. A key's
    contributions are the entries of that one pair's Claims, so a change to one
    pair re-derives one key.
    """

    from cruxible_core.service.discovery.next import SubjectEndClaim, subject_end_entries

    found: dict[str, KeyRows | None] = {}
    by_end: dict[str, list[tuple[str, str]]] = {}
    for key in sorted(set(keys)):
        found[key] = None
        end, pair = json.loads(key)
        by_end.setdefault(str(end), []).append((key, str(pair)))
    connection = context.connection
    for end, items in sorted(by_end.items()):
        observed = connection.execute(
            "SELECT 1 FROM claim_facts WHERE subject_path=? AND lifecycle='live' AND is_key=0 "
            "LIMIT 1",
            (end,),
        ).fetchone()
        if observed is not None:
            continue
        sources = []
        for row in connection.execute(
            "SELECT claim_id FROM claim_facts WHERE subject_path=? AND lifecycle='retired' "
            "AND is_key=0 ORDER BY claim_id",
            (end,),
        ):
            claim = context.claim(str(row[0]))
            sources.append(
                SubjectEndClaim(
                    identity=str(row[0]),
                    lifecycle="retired",
                    is_key=False,
                    visible=False,
                    predecessor_digest=(
                        None if claim is None else claim.lifecycle.predecessor_digest
                    ),
                )
            )
        if not sources:
            continue
        for start in range(0, len(items), END_PAGE):
            page = items[start : start + END_PAGE]
            pairs = sorted({pair for _key, pair in page})
            # One read of the page's own Claims, by Subject: each pair's link to
            # the end comes from its key parts, never from a scan of the end's keys.
            linked: set[str] = set()
            about: dict[str, list[SubjectEndClaim]] = {}
            for row in connection.execute(
                "SELECT subject_path,claim_id,lifecycle,is_key,visible,object_path "
                f"FROM claim_facts WHERE subject_path IN ({','.join('?' for _ in pairs)})",
                pairs,
            ):
                pair = str(row[0])
                if row[3] and row[2] == "live" and row[5] == end:
                    linked.add(pair)
                about.setdefault(pair, []).append(
                    SubjectEndClaim(
                        identity=str(row[1]),
                        lifecycle=str(row[2]),
                        is_key=bool(row[3]),
                        visible=row[4] == 1,
                    )
                )
            for key, pair in page:
                if pair not in linked:
                    continue
                contributions = [
                    entry
                    for source in sources
                    for entry in subject_end_entries(
                        source, end_path=end, end_claims=(), pair_claims=about.get(pair, ())
                    )
                ]
                if contributions:
                    found[key] = KeyRows(END, key, contributions=contributions)
    return found


def dependency_rows(connection: sqlite3.Connection, dependent: str) -> KeyRows | None:
    """One dependent's stale-dependency row, from every source's stored entries."""

    from cruxible_core.service.discovery.next import claim_dependency_row

    entries = [
        json.loads(row[0])
        for row in connection.execute(
            "SELECT entry_json FROM dependency_contributions WHERE dependent=? "
            "ORDER BY source,ordinal",
            (dependent,),
        )
    ]
    if not entries:
        return None
    result = KeyRows(DEPENDENCY, dependent)
    result.rows = [
        ((FAMILY_RANK[DEPENDENCY], dependent, 0), claim_dependency_row(dependent, entries))
    ]
    return result


def _boundary_interval(boundaries: set[datetime], at: datetime) -> tuple[int | None, int | None]:
    from cruxible_core.service.claims.verdict_memo import invariance_interval

    lower, upper = invariance_interval(boundaries, evaluation_time=at)
    return utc_microseconds(lower), utc_microseconds(upper)


def snapshot_source_claim_key(source_id: str, claim_id: str) -> str:
    """The snapshot-source drift key of one ``(source_id, Claim)`` pair."""

    return _json([source_id, claim_id])


def _snapshot_needs_old_bytes(commitment: Any) -> bool:
    if commitment.selector_json is None:
        return False
    parsed = json.loads(commitment.selector_json)
    return (
        isinstance(parsed, Mapping)
        and parsed.get("mode") == "span"
        and parsed.get("selector_kind") == "anchor"
        and not isinstance(parsed.get("anchor"), str)
    )


def snapshot_source_key(context: RowContext, key: str) -> KeyRows | None:
    """One ``(source_id, Claim)`` snapshot-source drift key."""

    return snapshot_source_keys(context, (key,))[key]


def snapshot_source_keys(context: RowContext, keys: Iterable[str]) -> dict[str, KeyRows | None]:
    """Derive ``(source_id, Claim)`` snapshot-source drift keys, batched by ``source_id``.

    Repairing or retiring one drifted Claim derives only that Claim's key without reading
    sibling drifted Claims. When the ``SnapshotSourceSpec`` itself changes (dirtying all
    ``N`` citing Claims), grouping by ``source_id`` evaluates all dirty Claims in one
    ``snapshot_source_drift_rows`` call so the new target CAS body is loaded once rather
    than ``N`` times.
    """

    from cruxible_client.contracts.sources import (
        SnapshotSourceSpec,
        parse_source,
        source_path,
    )
    from cruxible_core.consumers.next import facts as next_facts
    from cruxible_core.service.discovery.next import (
        _CitationCommitment,
        snapshot_source_drift_rows,
    )

    found: dict[str, KeyRows | None] = {}
    by_source: dict[str, list[tuple[str, str]]] = {}
    for key in sorted(set(keys)):
        found[key] = None
        parsed_key = json.loads(key)
        if not isinstance(parsed_key, list) or len(parsed_key) != 2:
            continue
        source_id, claim_id = str(parsed_key[0]), str(parsed_key[1])
        by_source.setdefault(source_id, []).append((key, claim_id))
    if not by_source:
        return found

    def _build_commitment(row: tuple[Any, ...]) -> _CitationCommitment:
        (
            claim_id,
            citation_id,
            digest,
            length,
            row_source_id,
            row_source_digest,
            start,
            end,
            note,
            arguments,
            section,
            source_kind,
            selector_json,
            whole,
            subject_path,
            predicate,
        ) = row
        return _CitationCommitment(
            citation_id=str(citation_id),
            commitment_digest=next_facts._unpack_digest(digest),
            byte_length=int(length),
            claim_identity=str(claim_id),
            source_id=None if row_source_id is None else str(row_source_id),
            source_digest=(
                None if row_source_digest is None else next_facts._unpack_digest(row_source_digest)
            ),
            original_start=start,
            original_end=end,
            lineage_note=note,
            set_arguments=(
                None if arguments is None else tuple(sorted(json.loads(arguments).items()))
            ),
            section=None if section is None else tuple(str(item) for item in json.loads(section)),
            subject_path=None if subject_path is None else str(subject_path),
            predicate=None if predicate is None else str(predicate),
            source_kind=source_kind,
            selector_json=None if selector_json is None else str(selector_json),
            whole=bool(whole),
        )

    for source_id, items in sorted(by_source.items()):
        path = source_path(source_id)
        raw = context.reads.tree.get(path)
        if raw is None:
            continue
        try:
            registration = parse_source(raw, path=path)
        except Exception as exc:  # noqa: BLE001 - recorded, and raised again on read
            if context.strict:
                raise
            err = (_error_code(exc), str(exc))
            for key, _claim_id in items:
                found[key] = KeyRows(SNAPSHOT_SOURCE, key, error=err)
            continue
        if registration.lifecycle.state != "live" or not isinstance(
            registration.spec, SnapshotSourceSpec
        ):
            continue
        claim_ids = tuple(sorted({claim_id for _key, claim_id in items}))
        commitments_by_claim: dict[str, list[_CitationCommitment]] = {}
        for start in range(0, len(claim_ids), 400):
            chunk = claim_ids[start : start + 400]
            marks = ",".join("?" for _ in chunk)
            for row in context.connection.execute(
                "SELECT f.claim_id, c.citation_id, c.commitment_digest, c.byte_length, "
                "c.source_id, sd.digest, c.original_start, c.original_end, "
                "c.lineage_note, CASE WHEN c.restatable THEN f.set_args_json END, "
                "c.section, c.source_kind, c.selector_json, c.whole, "
                "f.subject_path, f.predicate "
                "FROM claim_facts f "
                "CROSS JOIN citation_commitments c "
                "INDEXED BY citation_commitments_by_snapshot_source "
                "ON c.source_id = ? AND c.claim_rowid = f.id AND c.source_kind = 'snapshot' "
                "LEFT JOIN intern_digests sd ON sd.id = c.source_digest_id "
                f"WHERE f.claim_id IN ({marks}) "
                "ORDER BY f.claim_id, c.citation_id",
                (source_id, *chunk),
            ):
                commitment = _build_commitment(row)
                commitments_by_claim.setdefault(commitment.claim_identity, []).append(commitment)
        if not commitments_by_claim:
            continue
        target_digest = registration.spec.body_digest
        all_commitments = [
            commitment
            for claim_id in claim_ids
            for commitment in commitments_by_claim.get(claim_id, ())
        ]
        try:
            all_items, all_reads = snapshot_source_drift_rows(
                context.instance,
                coordinate=context.public,
                source_id=source_id,
                registration=registration,
                commitments=all_commitments,
            )
        except Exception as exc:  # noqa: BLE001 - isolate failing Claim(s)
            if len(items) == 1:
                if context.strict:
                    raise
                found[items[0][0]] = KeyRows(
                    SNAPSHOT_SOURCE, items[0][0], error=(_error_code(exc), str(exc))
                )
                continue
            for key, claim_id in sorted(items, key=lambda pair: pair[1]):
                mine = commitments_by_claim.get(claim_id, ())
                if not mine:
                    continue
                try:
                    c_items, c_reads = snapshot_source_drift_rows(
                        context.instance,
                        coordinate=context.public,
                        source_id=source_id,
                        registration=registration,
                        commitments=mine,
                    )
                except Exception as inner:  # noqa: BLE001 - recorded, and raised again on read
                    if context.strict:
                        raise
                    found[key] = KeyRows(
                        SNAPSHOT_SOURCE, key, error=(_error_code(inner), str(inner))
                    )
                    continue
                if c_items or c_reads:
                    found[key] = KeyRows(
                        SNAPSHOT_SOURCE,
                        key,
                        rows=[
                            ((FAMILY_RANK[SNAPSHOT_SOURCE], source_id, claim_id, ordinal), item)
                            for ordinal, item in enumerate(c_items)
                        ],
                        reads=set(c_reads),
                    )
            continue

        all_reads_set = set(all_reads)
        items_by_claim: dict[str, list[PlaybillNextItemV1]] = {}
        for item in all_items:
            items_by_claim.setdefault(item.subject_identity, []).append(item)
        for key, claim_id in items:
            mine = commitments_by_claim.get(claim_id, ())
            if not mine:
                continue
            candidates = [
                c for c in mine if c.source_digest is not None and c.source_digest != target_digest
            ]
            claim_items = items_by_claim.get(claim_id, [])
            claim_reads: set[str] = set()
            if candidates:
                target_read = f"capture:{target_digest}"
                if target_read in all_reads_set:
                    claim_reads.add(target_read)
                for c in candidates:
                    if _snapshot_needs_old_bytes(c):
                        old_read = f"capture:{c.commitment_digest}"
                        if old_read in all_reads_set:
                            claim_reads.add(old_read)
            if not claim_items and not claim_reads:
                continue
            found[key] = KeyRows(
                SNAPSHOT_SOURCE,
                key,
                rows=[
                    ((FAMILY_RANK[SNAPSHOT_SOURCE], source_id, claim_id, ordinal), item)
                    for ordinal, item in enumerate(claim_items)
                ],
                reads=claim_reads,
            )
    return found


def derive_one(context: RowContext, family: str, key: str) -> KeyRows | None:
    """One key's rows, by its family's derivation."""

    if family == THRESHOLD:
        return threshold_key(context, key)
    if family == SLOT:
        return slot_rows(context, key, expiring_within=context.expiring_within)
    if family == SLOT_CLAIM:
        return slot_claim_rows(context, key, expiring_within=context.expiring_within)
    if family == DOOR:
        return door_key(context, key)
    if family == SOURCE:
        return source_key(context, key)
    if family == SNAPSHOT_SOURCE:
        return snapshot_source_key(context, key)
    if family == END:
        return end_keys(context, (key,))[key]
    raise ValueError(f"no derivation for row family {family}")


def derive(context: RowContext, keys: Iterable[tuple[str, str]], delta: RowsDelta) -> None:
    """Derive these keys again into ``delta``, in any order: each reads only Layer 1.

    Dependent rows are not derived here; ``apply`` reports the dependents whose
    sources' entries moved, for ``apply_dependents``.
    """

    wanted = sorted(set(keys))
    for family, key in wanted:
        if family not in (DEPENDENCY, END, SOURCE, SNAPSHOT_SOURCE):
            delta.keys[(family, key)] = derive_one(context, family, key)
    for key, result in source_keys(
        context, (key for family, key in wanted if family == SOURCE)
    ).items():
        delta.keys[(SOURCE, key)] = result
    for key, result in end_keys(context, (key for family, key in wanted if family == END)).items():
        delta.keys[(END, key)] = result
    for key, result in snapshot_source_keys(
        context, (key for family, key in wanted if family == SNAPSHOT_SOURCE)
    ).items():
        delta.keys[(SNAPSHOT_SOURCE, key)] = result


def apply(connection: sqlite3.Connection, delta: RowsDelta) -> set[str]:
    """Write derived keys; returns the dependents whose sources' entries changed."""

    dependents: set[str] = set()
    for (family, key), result in sorted(delta.keys.items()):
        if family == DEPENDENCY:
            continue
        if family in (SOURCE, END):
            previous = connection.execute(
                "SELECT dependent,ordinal,entry_json FROM dependency_contributions WHERE source=? "
                "ORDER BY dependent,ordinal",
                (key,),
            ).fetchall()
            new_rows = _contribution_rows(key, () if result is None else result.contributions)
            prev_by_dep: dict[str, list[tuple[int, str]]] = {}
            for dep, ordinal, entry_json in previous:
                prev_by_dep.setdefault(str(dep), []).append((int(ordinal), str(entry_json)))
            new_by_dep: dict[str, list[tuple[int, str]]] = {}
            for _src, dep, ordinal, entry_json in new_rows:
                new_by_dep.setdefault(str(dep), []).append((int(ordinal), str(entry_json)))
            changed_deps = {
                dep
                for dep in set(prev_by_dep) | set(new_by_dep)
                if prev_by_dep.get(dep) != new_by_dep.get(dep)
            }
            if changed_deps:
                connection.execute("DELETE FROM dependency_contributions WHERE source=?", (key,))
                connection.executemany(
                    "INSERT INTO dependency_contributions VALUES (?,?,?,?)", new_rows
                )
                dependents |= changed_deps
        connection.execute("DELETE FROM claim_rows WHERE family=? AND key=?", (family, key))
        connection.execute("DELETE FROM row_reads WHERE family=? AND key=?", (family, key))
        if result is None:
            connection.execute("DELETE FROM row_keys WHERE family=? AND key=?", (family, key))
            continue
        _write_key(connection, result)
    return dependents


def apply_dependents(connection: sqlite3.Connection, dependents: Iterable[str]) -> None:
    """Rewrite each dependent's row from the entries every source now holds for it."""

    for dependent in sorted(set(dependents)):
        connection.execute(
            "DELETE FROM claim_rows WHERE family=? AND key=?", (DEPENDENCY, dependent)
        )
        connection.execute("DELETE FROM row_keys WHERE family=? AND key=?", (DEPENDENCY, dependent))
        result = dependency_rows(connection, dependent)
        if result is not None:
            _write_key(connection, result)


def _contribution_rows(
    source: str, contributions: Sequence[tuple[str, dict[str, object]]]
) -> list[tuple[str, str, int, str]]:
    ordinals: dict[str, int] = {}
    rows = []
    for dependent, entry in contributions:
        ordinal = ordinals.get(dependent, 0)
        ordinals[dependent] = ordinal + 1
        rows.append((source, dependent, ordinal, _json(entry)))
    return sorted(rows, key=lambda row: (row[1], row[2]))


def _write_key(connection: sqlite3.Connection, result: KeyRows) -> None:
    connection.execute(
        "INSERT INTO row_keys VALUES (?,?,?,?,?,?) ON CONFLICT(family,key) DO UPDATE SET "
        "lower_us=excluded.lower_us,upper_us=excluded.upper_us,"
        "error_code=excluded.error_code,error_detail=excluded.error_detail",
        (
            result.family,
            result.key,
            result.lower,
            result.upper,
            None if result.error is None else result.error[0],
            None if result.error is None else result.error[1],
        ),
    )
    connection.executemany(
        "INSERT INTO claim_rows VALUES (?,?,?,?,?)",
        (
            (result.family, result.key, ordinal, _json(list(order)), row.model_dump_json())
            for ordinal, (order, row) in enumerate(result.rows)
        ),
    )
    connection.executemany(
        "INSERT INTO row_reads VALUES (?,?,?)",
        ((read, result.family, result.key) for read in sorted(result.reads)),
    )


def _items(rows: Iterable[tuple[str, str]]) -> list[tuple[tuple[Any, ...], PlaybillNextItemV1]]:
    from cruxible_core.service.discovery.next import PlaybillNextItemV1

    return [
        (tuple(json.loads(order)), PlaybillNextItemV1.model_validate_json(row_json))
        for order, row_json in rows
    ]


def stored_rows(
    connection: sqlite3.Connection, keys: Iterable[tuple[str, str]] | None = None
) -> list[tuple[tuple[Any, ...], PlaybillNextItemV1]]:
    """Stored rows (of these keys, or all), in the fold's emit order."""

    if keys is None:
        found = _items(connection.execute("SELECT emit_order,row_json FROM claim_rows"))
    else:
        found = []
        for family, key in sorted(set(keys)):
            found.extend(
                _items(
                    connection.execute(
                        "SELECT emit_order,row_json FROM claim_rows WHERE family=? AND key=?",
                        (family, key),
                    )
                )
            )
    return sorted(found, key=lambda item: item[0])


__all__ = [
    "DEPENDENCY",
    "DOOR",
    "END",
    "FAMILY_RANK",
    "SCHEMA",
    "SLOT",
    "SLOT_CLAIM",
    "SNAPSHOT_SOURCE",
    "SOURCE",
    "TABLES",
    "THRESHOLD",
    "KeyRows",
    "RowContext",
    "RowsDelta",
    "apply",
    "apply_dependents",
    "derive",
    "derive_one",
    "door_keys",
    "end_key",
    "end_keys",
    "res_slot_of",
    "slot_claim_rows",
    "slot_key",
    "snapshot_source_claim_key",
    "snapshot_source_key",
    "snapshot_source_keys",
    "source_edge_key",
    "source_key",
    "source_keys",
    "stored_rows",
]
