"""Per-ClaimType evidence counts over live Claims, maintained per change (W8).

``claim_independent_evidence_counts`` holds, per Claim identity, the number of
``citation_uses`` rows with ``owner_kind='Claim'``, ``role='evidence'`` and
``origin='independent'`` (a Capture other than its author's own words),
maintained O(delta) inside ``citation_sql``.

``claim_type_evidence_counts`` holds, per predicate, the live Claims and how
many of them cite independent evidence. A publication reads the state of only
the Claims it replaces or writes, before and after (O(1) PK lookups against
``claims`` and ``claim_independent_evidence_counts``, independent of how many
citations each Claim carries), and writes the changed predicates' rows in one
statement: no per-Claim scan, no trigger program, never a recount. Cold
construction counts once from the rows.

A read splits the rest by the ClaimType's ``evidence_requirement``: a live Claim
without captured evidence is ``own_word`` where the rule permits a Claim on its
own words (``self`` or ``none``), and ``unmet`` where it requires a Capture
(``captured``). Accepted citations were admitted at acceptance, so a cited
independent Capture is ``admitted``.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable, Mapping

from cruxible_core.indexes.sql_batch import execute_in, insert_rows, select_in

SCHEMA_SQL = """
CREATE TABLE claim_type_evidence_counts (
    predicate TEXT PRIMARY KEY,
    live INTEGER NOT NULL CHECK(live > 0),
    captured INTEGER NOT NULL CHECK(captured >= 0 AND captured <= live)
) STRICT, WITHOUT ROWID;
CREATE TABLE claim_independent_evidence_counts (
    claim_identity TEXT PRIMARY KEY,
    amount INTEGER NOT NULL CHECK(amount > 0)
) STRICT, WITHOUT ROWID;
"""

#: A Claim's state for the counts: its predicate and whether it cites
#: independent evidence; absent when it is not a live Claim.
EvidenceStates = dict[str, tuple[str, bool]]


def remove_independent_evidence_counts(
    connection: sqlite3.Connection, claim_identities: Iterable[str]
) -> None:
    """Drop per-Claim independent evidence counts for removed Claim owners."""

    keys = sorted(set(claim_identities))
    if keys:
        try:
            execute_in(
                connection,
                "DELETE FROM claim_independent_evidence_counts WHERE claim_identity IN ({})",
                keys,
            )
        except sqlite3.OperationalError as exc:
            if "no such table: claim_independent_evidence_counts" not in str(exc):
                raise


def replace_independent_evidence_counts(
    connection: sqlite3.Connection,
    claim_identities: Iterable[str],
    counts: Mapping[str, int],
) -> None:
    """Replace per-Claim independent evidence counts for rewritten Claim owners."""

    keys = sorted(set(claim_identities))
    if not keys:
        return
    try:
        held = {
            str(claim_id): int(amount)
            for claim_id, amount in select_in(
                connection,
                "SELECT claim_identity, amount FROM claim_independent_evidence_counts "
                "WHERE claim_identity IN ({})",
                keys,
            )
        }
    except sqlite3.OperationalError as exc:
        if "no such table: claim_independent_evidence_counts" in str(exc):
            return
        raise
    to_delete: list[str] = []
    to_insert: list[tuple[str, int]] = []
    for claim_id in keys:
        new_amount = int(counts.get(claim_id, 0))
        old_amount = held.get(claim_id, 0)
        if new_amount == old_amount:
            continue
        if claim_id in held:
            to_delete.append(claim_id)
        if new_amount > 0:
            to_insert.append((claim_id, new_amount))
    if to_delete:
        execute_in(
            connection,
            "DELETE FROM claim_independent_evidence_counts WHERE claim_identity IN ({})",
            to_delete,
        )
    if to_insert:
        insert_rows(connection, "claim_independent_evidence_counts", to_insert)


def apply_independent_evidence_deltas(
    connection: sqlite3.Connection, deltas: Mapping[str, int]
) -> None:
    """Apply O(delta) independent-evidence citation count adjustments per Claim."""

    moved = sorted(claim_id for claim_id, delta in deltas.items() if delta != 0)
    if not moved:
        return
    try:
        held = {
            str(claim_id): int(amount)
            for claim_id, amount in select_in(
                connection,
                "SELECT claim_identity, amount FROM claim_independent_evidence_counts "
                "WHERE claim_identity IN ({})",
                moved,
            )
        }
    except sqlite3.OperationalError as exc:
        if "no such table: claim_independent_evidence_counts" in str(exc):
            return
        raise
    to_delete: list[str] = []
    to_insert: list[tuple[str, int]] = []
    for claim_id in moved:
        new_amount = held.get(claim_id, 0) + int(deltas[claim_id])
        if new_amount < 0:
            raise ValueError(f"independent evidence count underflow for {claim_id}: {new_amount}")
        if claim_id in held:
            to_delete.append(claim_id)
        if new_amount > 0:
            to_insert.append((claim_id, new_amount))
    if to_delete:
        execute_in(
            connection,
            "DELETE FROM claim_independent_evidence_counts WHERE claim_identity IN ({})",
            to_delete,
        )
    if to_insert:
        insert_rows(connection, "claim_independent_evidence_counts", to_insert)


def evidence_states(connection: sqlite3.Connection, identities: Iterable[str]) -> EvidenceStates:
    """The live Claims among ``identities``, each with its predicate and captured flag."""

    wanted = sorted(set(identities))
    if not wanted:
        return {}
    live = {
        str(identity): str(predicate)
        for identity, predicate in select_in(
            connection,
            "SELECT identity,predicate FROM claims WHERE lifecycle='live' AND identity IN ({})",
            wanted,
        )
    }
    captured = {
        str(row[0])
        for row in select_in(
            connection,
            "SELECT claim_identity FROM claim_independent_evidence_counts "
            "WHERE claim_identity IN ({})",
            sorted(live),
        )
    }
    return {identity: (predicate, identity in captured) for identity, predicate in live.items()}


def apply_evidence_changes(
    connection: sqlite3.Connection, before: Mapping[str, tuple[str, bool]], after: EvidenceStates
) -> None:
    """Move each changed predicate's counts by the Claims that left and entered it."""

    deltas: dict[str, list[int]] = {}
    for states, sign in ((before, -1), (after, 1)):
        for predicate, captured in states.values():
            delta = deltas.setdefault(predicate, [0, 0])
            delta[0] += sign
            delta[1] += sign * int(captured)
    moved = sorted(predicate for predicate, delta in deltas.items() if delta != [0, 0])
    if not moved:
        return
    held = {
        str(predicate): (int(live), int(captured))
        for predicate, live, captured in select_in(
            connection,
            "SELECT predicate,live,captured FROM claim_type_evidence_counts "
            "WHERE predicate IN ({})",
            moved,
        )
    }
    rows = []
    for predicate in moved:
        was_live, was_captured = held.get(predicate, (0, 0))
        rows.append(
            (predicate, was_live + deltas[predicate][0], was_captured + deltas[predicate][1])
        )
    execute_in(
        connection,
        "DELETE FROM claim_type_evidence_counts WHERE predicate IN ({})",
        [predicate for predicate in moved if predicate in held],
    )
    insert_rows(connection, "claim_type_evidence_counts", [row for row in rows if row[1] > 0])


def rebuild_evidence_counts(connection: sqlite3.Connection) -> None:
    """Count every live Claim once: cold construction only."""

    connection.execute("DELETE FROM claim_independent_evidence_counts")
    connection.execute(
        "INSERT INTO claim_independent_evidence_counts "
        "SELECT owner_key, count(*) FROM citation_uses "
        "WHERE owner_kind='Claim' AND role='evidence' AND origin='independent' "
        "GROUP BY owner_key"
    )
    connection.execute("DELETE FROM claim_type_evidence_counts")
    connection.execute(
        "INSERT INTO claim_type_evidence_counts "
        "SELECT c.predicate, count(*), sum(i.claim_identity IS NOT NULL) "
        "FROM claims c "
        "LEFT JOIN claim_independent_evidence_counts i ON i.claim_identity = c.identity "
        "WHERE c.lifecycle='live' "
        "GROUP BY c.predicate"
    )


__all__ = [
    "SCHEMA_SQL",
    "apply_evidence_changes",
    "apply_independent_evidence_deltas",
    "evidence_states",
    "rebuild_evidence_counts",
    "remove_independent_evidence_counts",
    "replace_independent_evidence_counts",
]
