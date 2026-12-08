"""Tests for E3 ledger compaction stride and SQLite WAL size bounds."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from cruxible_core.indexes.history import history_index as history_module
from cruxible_core.indexes.history.history_index import (
    WORKING_WAL_CHECKPOINT_STRIDE,
    WORKING_WAL_JOURNAL_SIZE_LIMIT,
    commit_working_write,
    configure_working_wal,
    working_file_stamp,
)
from cruxible_core.runtime.instance import LEDGER_COMPACTION_STRIDE
from tests.core_support._support import initialize_local


def test_ledger_compaction_stride_lowered_to_16() -> None:
    assert LEDGER_COMPACTION_STRIDE == 16


def test_working_indexes_apply_wal_journal_size_limit(tmp_path: Path) -> None:
    instance, _owner = initialize_local(tmp_path)

    history_writer = instance._accepted_history_index._write_connection()
    assert history_writer.execute("PRAGMA journal_size_limit").fetchone() == (
        WORKING_WAL_JOURNAL_SIZE_LIMIT,
    )

    proposal_index = instance.proposal_evidence().index
    assert proposal_index is not None
    proposal_writer = proposal_index._writer()
    assert proposal_writer.execute("PRAGMA journal_size_limit").fetchone() == (
        WORKING_WAL_JOURNAL_SIZE_LIMIT,
    )

    refusal_writer = instance.refusal_index()._open_writer()
    assert refusal_writer.execute("PRAGMA journal_size_limit").fetchone() == (
        WORKING_WAL_JOURNAL_SIZE_LIMIT,
    )
    assert WORKING_WAL_JOURNAL_SIZE_LIMIT == 4 * 1024 * 1024


def test_commit_working_write_runs_bounded_periodic_wal_checkpoint(
    tmp_path: Path, monkeypatch
) -> None:
    db_path = tmp_path / "working.sqlite3"
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        configure_working_wal(conn)
        conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, body TEXT)")
        conn.commit()
        monkeypatch.setattr(history_module, "WORKING_WAL_CHECKPOINT_STRIDE", 4)
        for index in range(1, 9):
            conn.execute("BEGIN IMMEDIATE")
            before = working_file_stamp(db_path)
            conn.execute("INSERT INTO items VALUES (?, ?)", (index, "x" * 2048))
            after = commit_working_write(conn, lambda: working_file_stamp(db_path), before)
            conn.rollback()
            assert after is not None and before is not None
            assert after[:2] == before[:2]

        # Force over-limit branch with a tiny limit and confirm WAL truncates cleanly.
        monkeypatch.setattr(history_module, "WORKING_WAL_JOURNAL_SIZE_LIMIT", 1)
        conn.execute("PRAGMA journal_size_limit=4096")
        conn.execute("BEGIN IMMEDIATE")
        before = working_file_stamp(db_path)
        conn.execute("INSERT INTO items VALUES (?, ?)", (9, "y" * 8192))
        after = commit_working_write(conn, lambda: working_file_stamp(db_path), before)
        conn.rollback()
        assert after is not None
        wal_path = tmp_path / "working.sqlite3-wal"
        assert not wal_path.exists() or wal_path.stat().st_size <= 4096
    finally:
        conn.close()


def test_refusal_index_periodic_checkpoint_preserves_fold_counter(
    tmp_path: Path, monkeypatch
) -> None:
    instance, _owner = initialize_local(tmp_path)
    index = instance.refusal_index()
    assert WORKING_WAL_CHECKPOINT_STRIDE == 16
    before_checkpoints = index.checkpoints
    writer = index._open_writer()
    monkeypatch.setattr(
        "cruxible_core.proposals.refusal_index.WORKING_WAL_CHECKPOINT_STRIDE",
        2,
    )
    index._maybe_checkpoint_wal(writer)
    index._maybe_checkpoint_wal(writer)
    # Periodic passive upkeep does not inflate fold_settled_log()'s checkpoint counter.
    assert index.checkpoints == before_checkpoints
    assert index._wal_commits == 2
