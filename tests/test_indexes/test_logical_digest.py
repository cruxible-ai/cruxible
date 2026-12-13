"""The combinable logical digest: incremental MVCC sums equal a full recomputation."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from cruxible_client.contracts.errors import ProjectionIntegrityError
from cruxible_core.indexes.logical_digest import row_term
from cruxible_core.indexes.mvcc import (
    _install_temp_views,
    compute_mvcc_table_sums,
    read_mvcc_accumulators,
    write_mvcc_accumulators,
)
from cruxible_core.indexes.sqlite import reset_projection_verification_memo
from tests.core_support._write_support import KIND, seed_write_surface
from tests.test_floor.test_floor_index import _set, _write

WI1 = f"{KIND}/wi-1"


def test_order_and_table_membership_are_bound() -> None:
    assert row_term("owners", ("a", "b")) != row_term("pins", ("a", "b"))
    assert row_term("owners", ("a", "b")) != row_term("owners", ("b", "a"))
    assert row_term("owners", (1,)) != row_term("owners", ("1",))
    assert row_term("owners", (b"\x01",)) != row_term("owners", ("01",))


def test_incremental_mvcc_accumulators_match_full_recomputation_and_refuse_tamper(
    tmp_path: Path,
) -> None:
    instance, _owner = seed_write_surface(tmp_path)
    _write(instance, _set(WI1, "status", "ready"))
    _write(instance, _set(WI1, "status", "done"))
    coord = instance.accepted_coordinate()

    with instance.bind_accepted_projection(coord) as handle:
        db_path = handle.index_path
        mvcc_gen = handle.manifest.pieces[0].mvcc_gen

    with closing(sqlite3.connect(db_path)) as connection:
        _install_temp_views(connection, mvcc_gen=mvcc_gen, head_fast_path=True)
        stored = read_mvcc_accumulators(connection)
        recomputed = compute_mvcc_table_sums(connection)
        assert stored == recomputed

        count, total = stored["claims"]
        write_mvcc_accumulators(connection, {**stored, "claims": (count, total + 1)})
        connection.commit()

    reset_projection_verification_memo()
    with pytest.raises(ProjectionIntegrityError, match="sums differ"):
        with instance.bind_accepted_projection(coord):
            pass

    with closing(sqlite3.connect(db_path)) as connection:
        write_mvcc_accumulators(connection, stored)
        connection.execute(
            "UPDATE _mvcc_subjects SET revision = revision + 1 WHERE until_gen IS NULL"
        )
        connection.commit()

    reset_projection_verification_memo()
    with pytest.raises(ProjectionIntegrityError, match="sums differ"):
        with instance.bind_accepted_projection(coord):
            pass
