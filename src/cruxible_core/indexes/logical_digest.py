"""Combinable logical digest of a typed projection (``playbill-projection-logical-v4``).

Each logical table's rows form a multiset hashed additively: a row contributes
SHAKE-128 of its domain-separated encoding read as a 16384-bit integer, and the
table's sum is taken modulo 2**16384. A successor's sum is its parent's plus the
rows inserted minus the rows deleted, so an incremental build maintains the
digest in O(changed rows), and a full recomputation over every row yields the
same value. At this width Wagner's generalized-birthday attack on additive
hashing costs about 2**(2*sqrt(16384)) = 2**256 work.

The per-table sums live in ``logical_accumulators``, which the logical digest
itself excludes. A first bind recomputes them from the rows and refuses a piece
whose stored sums differ, so a successor never carries forward an unverified sum.
"""

from __future__ import annotations

import functools
import hashlib
import json
import sqlite3

from cruxible_client.contracts.canonical import LogicalDigest, typed_digest
from cruxible_client.contracts.errors import ProjectionIntegrityError
from cruxible_core.indexes.projection import PROJECTION_STORAGE_SCHEMA_VERSION

LOGICAL_DIGEST_DOMAIN = "playbill-projection-logical-v4"
ROW_DOMAIN = b"playbill-projection-logical-v4-row\x00"
_BITS = 16384
_BYTES = _BITS // 8
_MASK = (1 << _BITS) - 1
# Binding metadata, the carried tree inventory and the accumulators are not
# logical rows.
NON_LOGICAL_TABLES = frozenset(
    {"generation_metadata", "assembler_metadata", "tree_inventory", "logical_accumulators"}
)

TableSums = dict[str, tuple[int, int]]


def _encode_value(value: object) -> object:
    if isinstance(value, bytes):
        return {"$bytes": value.hex()}
    raise TypeError(f"projection value is not encodable: {type(value).__name__}")


def row_term(table: str, row: tuple[object, ...] | list[object]) -> int:
    """One row's additive contribution; STRICT tables fix each value's storage class."""

    encoded = json.dumps(
        [table, list(row)], separators=(",", ":"), ensure_ascii=False, default=_encode_value
    ).encode("utf-8")
    return int.from_bytes(hashlib.shake_128(ROW_DOMAIN + encoded).digest(_BYTES), "little")


#: A table's columns by its name and exact ``CREATE TABLE`` text, which fixes them:
#: read once per process, not once per table per publication.
_COLUMNS: dict[tuple[str, str], tuple[str, ...]] = {}
_COLUMNS_CAPACITY = 4096


def logical_tables(connection: sqlite3.Connection) -> tuple[tuple[str, str, tuple[str, ...]], ...]:
    """(name, sql, columns) of every logical table, in schema order."""

    tables = []
    for name, sql in connection.execute(
        "SELECT name,sql FROM main.sqlite_master WHERE type='table' "
        "AND name NOT LIKE 'sqlite_%' ORDER BY name"
    ):
        if name in NON_LOGICAL_TABLES:
            continue
        key = (str(name), str(sql))
        columns = _COLUMNS.get(key)
        if columns is None:
            columns = tuple(
                str(row[1]) for row in connection.execute(f"PRAGMA main.table_info({name})")
            )
            if len(_COLUMNS) >= _COLUMNS_CAPACITY:
                _COLUMNS.clear()
            _COLUMNS[key] = columns
        tables.append((key[0], key[1], columns))
    return tuple(tables)


def compute_table_sums(connection: sqlite3.Connection) -> TableSums:
    """Recompute every logical table's (row count, row sum) from its rows."""

    sums: TableSums = {}
    for name, _sql, _columns in logical_tables(connection):
        count = total = 0
        for row in connection.execute(f"SELECT * FROM main.{name}"):
            total += row_term(name, row)
            count += 1
        sums[name] = (count, total & _MASK)
    return sums


@functools.cache
def _reference_digest_schema() -> tuple[
    tuple[tuple[object, ...], ...], tuple[tuple[str, str, tuple[str, ...]], ...]
]:
    """Canonical logical schema metadata cached once per process for MVCC digest parity."""
    from cruxible_core.indexes.typed_sqlite import complete_schema_sql, schema_objects

    ref = sqlite3.connect(":memory:")
    try:
        ref.executescript(complete_schema_sql())
        return tuple(schema_objects(ref)), logical_tables(ref)
    finally:
        ref.close()


def logical_digest_from_reference(sums: TableSums) -> LogicalDigest:
    """Bind per-table row sums to the canonical logical schema (independent of storage layout)."""
    schema, tables = _reference_digest_schema()
    if set(sums) != {name for name, _sql, _columns in tables}:
        raise ProjectionIntegrityError("projection logical sums do not cover its tables")
    return typed_digest(
        LogicalDigest,
        LOGICAL_DIGEST_DOMAIN,
        {
            "storage_schema_version": PROJECTION_STORAGE_SCHEMA_VERSION,
            "schema": [list(row) for row in schema],
            "tables": [
                {
                    "name": name,
                    "sql": sql,
                    "rows": sums[name][0],
                    "sum": sums[name][1].to_bytes(_BYTES, "little").hex(),
                }
                for name, sql, _columns in tables
            ],
        },
    )


__all__ = [
    "LOGICAL_DIGEST_DOMAIN",
    "NON_LOGICAL_TABLES",
    "TableSums",
    "compute_table_sums",
    "logical_digest_from_reference",
    "logical_tables",
    "row_term",
]
