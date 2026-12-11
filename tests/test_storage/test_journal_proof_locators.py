"""A citation's proof lookup is a range of its own run, whatever other runs share.

Repeated runs of one Procedure name the same Source occurrence paths, and a
run may hold proof records the index could not project yet. Neither may make
one citation's lookup visit other runs, or the deferred records of its own.
The SQLite VM steps of the lookup's statements are counted at two sizes.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable

from cruxible_core.exhaust.journal_index import (
    _SCHEMA,
    _SCHEMA_VERSION,
    _cited_rows,
    _intern_partition,
    _intern_run,
    _intern_stream,
    _pending_rows,
    _statements,
)

STREAM = "stream-a"
OCCURRENCE = "occurrence:sources/kev"
_ids = iter(range(1, 1_000_000))


def _index() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:", isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    _statements(conn, _SCHEMA)
    conn.execute(f"PRAGMA user_version={_SCHEMA_VERSION}")
    return conn


def _record(conn: sqlite3.Connection, run_id: str, kind: str, *locators: str) -> int:
    record_id = next(_ids)
    stream_id = _intern_stream(conn, STREAM)
    part_id = _intern_partition(conn, f"part-{run_id}")
    run_ref = _intern_run(conn, run_id)
    conn.execute(
        "INSERT INTO records(id,stream_id,part_id,sequence,offset,size,digest,previous,"
        "event_kind,run_ref,occurrence_id,payload_digest,recorded_at) "
        "VALUES (?,?,?,?,0,1,'d','p',?,?,NULL,?,'2026-11-02T00:00:00Z')",
        (record_id, stream_id, part_id, record_id, kind, run_ref, f"payload-{record_id}"),
    )
    conn.execute("DELETE FROM proof_pending WHERE record_id=?", (record_id,))
    for locator in locators:
        conn.execute(
            "INSERT INTO proof_locators VALUES (?,?,?,?)", (record_id, stream_id, run_ref, locator)
        )
    return record_id


def _run(conn: sqlite3.Connection, run_id: str) -> None:
    """One run of the same Procedure: its admission and one Provider occurrence."""

    _record(conn, run_id, "admission_bound")
    _record(conn, run_id, "source_request_derived", OCCURRENCE)
    _record(conn, run_id, "source_read", OCCURRENCE)
    _record(conn, run_id, "provider_invocation_completed", f"receipt:{run_id}", OCCURRENCE)
    _record(conn, run_id, "produced_capture", f"capture:{run_id}")


def _steps(conn: sqlite3.Connection, statement: Callable[[], list[sqlite3.Row]]) -> int:
    counted = [0]

    def step() -> int:
        counted[0] += 1
        return 0

    conn.set_progress_handler(step, 1)
    try:
        statement()
    finally:
        conn.set_progress_handler(None, 1)
    return counted[0]


def test_occurrence_expansion_stays_within_the_cited_run() -> None:
    measured = []
    for runs in (50, 500):
        conn = _index()
        for index in range(runs):
            _run(conn, f"RUN-{index}")
        rows = _cited_rows(conn, STREAM, "RUN-7", ("receipt:RUN-7",))
        # The completion, the occurrence's derived request and Source read, and
        # the admission: four records of the cited run, none of another.
        assert [(row["run_id"], row["event_kind"]) for row in rows] == [
            ("RUN-7", "admission_bound"),
            ("RUN-7", "source_request_derived"),
            ("RUN-7", "source_read"),
            ("RUN-7", "provider_invocation_completed"),
        ]
        measured.append(
            _steps(conn, lambda: _cited_rows(conn, STREAM, "RUN-7", ("receipt:RUN-7",)))
        )
    # Ten times as many runs sharing the occurrence path: the same SQL work.
    assert measured[0] == measured[1], measured


def test_records_deferred_under_the_current_head_are_not_visited() -> None:
    measured = []
    for deferred in (10, 100):
        conn = _index()
        _run(conn, "RUN-1")
        stream_id = _intern_stream(conn, STREAM)
        run_ref = _intern_run(conn, "RUN-1")
        for _ in range(deferred):
            record_id = _record(conn, "RUN-1", "produced_capture")
            conn.execute(
                "INSERT INTO proof_pending VALUES (?,?,?,?,?)",
                (record_id, stream_id, run_ref, "produced_capture", "h:4"),
            )
        fresh = _record(conn, "RUN-1", "produced_capture")
        conn.execute(
            "INSERT INTO proof_pending VALUES (?,?,?,?,NULL)",
            (fresh, stream_id, run_ref, "produced_capture"),
        )
        assert [row["id"] for row in _pending_rows(conn, STREAM, "RUN-1", head="h:4")] == [fresh]
        measured.append(_steps(conn, lambda: _pending_rows(conn, STREAM, "RUN-1", head="h:4")))
        # Once the head moves, or on a retry, every deferred record is tried again.
        assert len(_pending_rows(conn, STREAM, "RUN-1", head="h:5")) == deferred + 1
        assert len(_pending_rows(conn, STREAM, "RUN-1", head=None)) == deferred + 1
    assert measured[0] == measured[1], measured


def test_deferred_proof_kinds_and_incremental_first_match_are_o1_in_pending_count() -> None:
    """Astra R6 P2 #1 & #2: per-kind deferred checks and chunked first-match pending
    iteration use ``proof_pending_run_kind`` in O(1) across 10 vs 1,000 pending rows."""

    from cruxible_core.exhaust.journal_index import (
        PROOF_LOCATOR_KINDS,
        _iter_pending_rows_by_kinds,
    )

    def _measure(n_pending: int) -> tuple[int, int, int, int]:
        conn = _index()
        stream_id = _intern_stream(conn, STREAM)
        run_ref = _intern_run(conn, "RUN-1")
        for i in range(n_pending):
            kind = "source_read" if i % 2 == 0 else "source_request_derived"
            rec_id = _record(conn, "RUN-1", kind)
            deferred_val = None if i == 0 else f"h:{i % 3}"
            conn.execute(
                "INSERT INTO proof_pending VALUES (?,?,?,?,?)",
                (rec_id, stream_id, run_ref, kind, deferred_val),
            )

        def _probe_kinds() -> list[sqlite3.Row]:
            found = [
                k
                for k in sorted(PROOF_LOCATOR_KINDS)
                if conn.execute(
                    "SELECT 1 FROM proof_pending INDEXED BY proof_pending_run_kind "
                    "WHERE stream_id=? AND run_ref=? AND event_kind=? LIMIT 1",
                    (stream_id, run_ref, k),
                ).fetchone()
                is not None
            ]
            assert found == ["source_read", "source_request_derived"]
            return []

        def _first_source_read() -> list[sqlite3.Row]:
            row = next(
                _iter_pending_rows_by_kinds(
                    conn,
                    stream_id,
                    run_ref,
                    head="h:1",
                    event_kinds=frozenset({"source_read"}),
                    chunk_size=1,
                )
            )
            assert row["event_kind"] == "source_read"
            return [row]

        def _first_source_read_no_head() -> list[sqlite3.Row]:
            row = next(
                _iter_pending_rows_by_kinds(
                    conn,
                    stream_id,
                    run_ref,
                    head=None,
                    event_kinds=frozenset({"source_read"}),
                    chunk_size=1,
                )
            )
            assert row["event_kind"] == "source_read"
            return [row]

        def _first_non_null_no_head() -> list[sqlite3.Row]:
            # source_request_derived has ONLY non-NULL deferred_at across multiple values;
            # take 3 chunks (chunk_size=1) to verify Partition 2 keyset seeks stay O(1).
            it = _iter_pending_rows_by_kinds(
                conn,
                stream_id,
                run_ref,
                head=None,
                event_kinds=frozenset({"source_request_derived"}),
                chunk_size=1,
            )
            rows = [next(it), next(it), next(it)]
            assert all(r["event_kind"] == "source_request_derived" for r in rows)
            assert len({int(r["id"]) for r in rows}) == 3
            return rows

        def_steps = _steps(conn, _probe_kinds)
        first_steps = _steps(conn, _first_source_read)
        no_head_steps = _steps(conn, _first_source_read_no_head)
        non_null_no_head_steps = _steps(conn, _first_non_null_no_head)
        conn.close()
        return def_steps, first_steps, no_head_steps, non_null_no_head_steps

    def_10, first_10, no_head_10, non_null_10 = _measure(10)
    def_1000, first_1000, no_head_1000, non_null_1000 = _measure(1_000)
    assert def_10 == def_1000, (def_10, def_1000)
    assert first_10 == first_1000, (first_10, first_1000)
    assert no_head_10 == no_head_1000, (no_head_10, no_head_1000)
    assert non_null_1000 <= non_null_10 + 50, (non_null_10, non_null_1000)


def test_no_head_and_retry_proof_passes_visit_unavailable_records_once() -> None:
    """Astra R8 P2 #7: when payloads are unavailable and caller re-defers to ``head or ''``,
    neither head=None nor retry=True visits any row twice in the same pass."""

    from cruxible_core.exhaust.journal_index import _iter_pending_rows_by_kinds

    for head, retry, initial_deferred in (
        (None, False, [None] * 100),
        ("h:1", True, [None] * 40 + ["h:0"] * 30 + ["h:1"] * 15 + ["h:2"] * 15),
    ):
        conn = _index()
        stream_id = _intern_stream(conn, STREAM)
        run_ref = _intern_run(conn, "RUN-ONCE")
        for dval in initial_deferred:
            rec_id = _record(conn, "RUN-ONCE", "source_read")
            conn.execute(
                "INSERT INTO proof_pending VALUES (?,?,?,?,?)",
                (rec_id, stream_id, run_ref, "source_read", dval),
            )
        seen: list[int] = []
        for row in _iter_pending_rows_by_kinds(
            conn,
            stream_id,
            run_ref,
            head=head,
            event_kinds=frozenset({"source_read"}),
            chunk_size=8,
            retry=retry,
        ):
            seen.append(int(row["id"]))
            # Mirror read_for_citation's exact re-deferral mutation on unavailable payload.
            conn.execute(
                "UPDATE proof_pending SET deferred_at=? WHERE record_id=?",
                (head or "", row["id"]),
            )
        conn.close()
        assert len(seen) == len(initial_deferred), (head, retry, len(seen))
        assert len(set(seen)) == len(initial_deferred), (head, retry, len(seen), len(set(seen)))
