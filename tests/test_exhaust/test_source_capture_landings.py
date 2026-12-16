"""A late history page seeks through equal timestamps, even across contracts."""

from pathlib import Path

from cruxible_core.exhaust import (
    PROCEDURE_EXHAUST_JOURNAL_FAMILY,
    JournalStreamIdentityV1,
    LocalJournalBackend,
)
from cruxible_core.exhaust.records import journal_stream_key


def test_tied_landing_page_does_not_walk_newer_records(tmp_path: Path) -> None:
    stream = JournalStreamIdentityV1(
        instance_id="instance-a",
        journal_family=PROCEDURE_EXHAUST_JOURNAL_FAMILY,
        stream_id="procedures",
    )
    index = LocalJournalBackend(tmp_path).index
    instant = "2026-12-16T00:00:00Z"
    steps = 0

    def count() -> int:
        nonlocal steps
        steps += 1
        return 0

    work = []
    with index.connection() as db:
        db.execute("INSERT INTO streams VALUES (1,?)", (journal_stream_key(stream),))
        db.execute("INSERT INTO partition_names VALUES (1,'source:test')")
        db.execute("INSERT INTO run_names VALUES (1,'source:test')")
        # Seed a caught-up projection. Only the keyset query runs under the counter.
        start = 1
        for size in (40, 4000):
            db.executemany(
                "INSERT INTO records VALUES (?,1,1,?,0,1,'x','y','produced_capture',1,NULL,'p',?)",
                ((i, i, instant) for i in range(start, size + 1)),
            )
            db.executemany(
                "INSERT INTO source_capture_landings VALUES (?,1,'test','test',?,NULL,'a',?)",
                ((i, str(i % 2), instant) for i in range(start, size + 1)),
            )
            db.execute("INSERT OR REPLACE INTO capture_progress VALUES (1,?)", (size,))
            start = size + 1
            steps = 0
            db.set_progress_handler(count, 1)
            try:
                _, rows = index.source_capture_landings(
                    stream, source_id="test", bodies=None, limit=2, before=(instant, 8)
                )
            finally:
                db.set_progress_handler(None, 0)
            assert [row.record_id for row in rows] == [7, 6]
            work.append(steps)
    assert work[1] <= work[0] * 1.1
