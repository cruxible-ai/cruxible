"""Single WAL temporal MVCC SQLite projection database (schema v2).

Replaces ``G`` full cloned ``piece-*.sqlite`` files with one WAL-mode database
(``projection.sqlite3``) holding versioned backing tables ``_mvcc_<table>``
with ``(since_gen INTEGER NOT NULL, until_gen INTEGER)`` where
``until_gen IS NULL`` marks live head rows.

Storage compaction (D1a inside MVCC v2):
- Repeated ``sha256:`` digests and low/medium-cardinality strings are
  dictionary-interned as ``INTEGER`` foreign keys into ``_str_dict(id, val,
  refs)``, decoded via ``LEFT JOIN`` inside per-connection ``TEMP VIEW``s so
  SQLite omits unused joins and pushes equality/range filters into
  ``_str_dict(val)`` followed by indexed seeks on ``_mvcc_<table>``.
- Unique non-indexed ``sha256:`` digests (``file_digest``, ``statement_digest``,
  ``predecessor_digest``, etc.) are stored as 32-byte raw
  ``BLOB``s and decoded via ``'sha256:' || lower(hex(...))``.
- ``artifact_digest`` stays ``TEXT`` so ``ORDER BY artifact_digest, identity
  LIMIT 1`` remains an ``O(1)`` one-row index seek with no temp B-tree sort.
- Partial live indexes (``WHERE until_gen IS NULL``) keep head reads fast, and
  partial retired indexes (``WHERE until_gen IS NOT NULL``) keep eviction
  strictly ``O(retired delta)`` with zero live-row overhead.
- Constant-time structural ``sqlite_stat1`` hints are seeded once on empty DB
  creation so the planner selects indexed seeks through ``TEMP VIEW``s without
  requiring ``INDEXED BY`` or per-accept ``ANALYZE`` scans.
- ``PRAGMA auto_vacuum = INCREMENTAL``, ``PRAGMA journal_size_limit``, bounded
  non-blocking ``wal_checkpoint(TRUNCATE)``, and ``incremental_vacuum`` reclaim
  space on eviction without stalling behind active readers.

Logical digests (``playbill-projection-logical-v4``) are computed over decoded
logical rows bound to the canonical logical schema, so an MVCC generation
produces the exact same ``LogicalDigest`` as a cold standalone piece build.
"""

from __future__ import annotations

import fcntl
import functools
import hashlib
import json
import os
import re
import secrets
import shutil
import sqlite3
import stat
import threading
import time
from collections import Counter, OrderedDict
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, cast

from cruxible_client.contracts.canonical import LogicalDigest, Sha256Value, canonical_bytes
from cruxible_client.contracts.errors import ProjectionIntegrityError, ProjectionPublicationError
from cruxible_client.contracts.primitives import canonical_json
from cruxible_core.compiler.projection_artifacts import ParsedProjectionTree
from cruxible_core.derived.memo import memo_clear, memo_delete_where, memo_get, memo_put
from cruxible_core.indexes.logical_digest import (
    NON_LOGICAL_TABLES,
    TableSums,
    logical_digest_from_reference,
    row_term,
)
from cruxible_core.indexes.projection import (
    PROJECTION_STORAGE_SCHEMA_VERSION,
    AcceptedProjectionCoordinate,
    AssemblerRequest,
    MVCCProjectionPiece,
    ProjectionBuildInputGuard,
    ProjectionManifest,
    projection_manifest_name,
    render_projection_manifest,
)
from cruxible_core.indexes.sql_batch import execute_in, execute_values, insert_rows, select_in
from cruxible_core.storage import fsync_directory as _fsync_directory
from cruxible_core.storage.preview_fence import is_previewing, refuse_write_while_previewing

MVCC_DATABASE_FILE = "projection.sqlite3"
MVCC_FORMAT_VERSION = 2
MVCC_APPLICATION_ID = 0x43525832  # ASCII "CRX2"
MVCC_JOURNAL_SIZE_LIMIT = 4 * 1024 * 1024
MVCC_VACUUM_PAGES = 64
MVCC_STAGE_DELTA_FILE = "delta.json"
_PIN_PREFIX = ".mvcc-pin-"
_PIN_SUFFIX = ".lock"
_SHA256_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_SQL_BYTES_TAG = "$b64h"
_LOGICAL_SUM_BYTES = 16384 // 8
_LOGICAL_SUM_MASK = (1 << 16384) - 1

ColumnEncoding = Literal["raw", "dict", "sha256_blob"]

# Repeated 71-char digests and repeated identity/vocabulary strings interned
# into _str_dict(id, val, refs) and exposed via LEFT JOIN in TEMP VIEWs.
_DICT_INTERNED_COLUMNS: Mapping[str, frozenset[str]] = {
    "claims": frozenset(
        {
            "format_tag",
            "claim_type_identity",
            "claim_type_digest",
            "subject_path",
            "subject_selector_scheme",
            "predicate",
            "role",
            "object_selector_scheme",
            "shell_context_digest",
        }
    ),
    "subjects": frozenset({"format_tag", "subject_kind"}),
    "pins": frozenset({"target_identity", "target_digest", "pin_role"}),
    "captures": frozenset(
        {
            "contract_digest",
            "evidence_commitment_digest",
            "logical_source_id",
            "source_ref_key",
            "producer_identity",
            "observed_content_digest",
        }
    ),
    "source_references": frozenset(
        {
            "source_ref_key",
            "source_identity",
            "producer_binding_digest",
            "coordinate_type",
            "source_version_key",
            "selector_type",
            "ledger_semantic_root",
            "ledger_generation_root",
            "ledger_compiler_digest",
            "cas_content_digest",
            "replayability",
            "external_source_content_digest",
        }
    ),
    "citation_uses": frozenset({"capture_digest"}),
    "citation_group_members": frozenset({"group_key"}),
    "backlinks": frozenset({"source_id", "cited_digest", "capture_digest", "claim_subject"}),
    "live_file_citations": frozenset({"logical_source_id", "subject_path", "commitment_digest"}),
    "claim_units": frozenset({"subject_path", "predicate", "object_path"}),
    "attestations": frozenset(
        {
            "format_tag",
            "principal_id",
            "signing_key_digest",
            "subject_shell_digest",
            "object_shell_digest",
            "referent_semantic_root",
            "referent_generation_root",
            "referent_compiler_digest",
            "claim_artifact_digest",
            "claim_statement_digest",
        }
    ),
    "resolution_contracts": frozenset(
        {
            "format_tag",
            "hypothesis_semantic_root",
            "hypothesis_generation_root",
            "hypothesis_compiler_digest",
        }
    ),
    "predicate_subjects": frozenset({"predicate", "subject_path"}),
    "pair_ends": frozenset({"part"}),
    "pair_units": frozenset({"part", "predicate"}),
    "notes": frozenset({"format_tag", "source_id", "capture_digest", "section_digest"}),
    "provider_pinners": frozenset({"target_identity", "target_digest", "provider_name"}),
    "documents": frozenset({"body_digest", "format_tag", "document_kind", "media_type"}),
    "procedure_mandates": frozenset({"format_tag", "line_identity", "line_digest"}),
    "lines": frozenset({"format_tag", "procedure_identity", "procedure_digest"}),
    "sources": frozenset({"format_tag", "snapshot_digest", "media_type"}),
    "claim_evidence": frozenset(
        {
            "format_tag",
            "claim_identity",
            "claim_artifact_digest",
            "claim_statement_digest",
        }
    ),
    "claim_evidence_uses": frozenset({"claim_identity", "capture_digest"}),
}

# Unique non-indexed sha256:<64hex> columns stored directly as 32-byte BLOBs.
_BLOB_SHA256_COLUMNS: Mapping[str, frozenset[str]] = {
    "members": frozenset({"file_digest"}),
    "claims": frozenset({"statement_digest", "predecessor_digest"}),
    "claim_evidence": frozenset({"predecessor_digest"}),
    "attestations": frozenset({"statement_digest"}),
    "resolution_contracts": frozenset({"predecessor_digest"}),
    "procedures": frozenset({"predecessor_digest", "definition_digest"}),
    "lines": frozenset({"predecessor_digest"}),
    "triggers": frozenset({"predecessor_digest"}),
    "runbooks": frozenset({"predecessor_digest"}),
    "sources": frozenset({"predecessor_digest"}),
    "subjects": frozenset({"predecessor_digest"}),
    "subject_kinds": frozenset({"predecessor_digest"}),
    "documents": frozenset({"predecessor_digest"}),
    "notes": frozenset({"predecessor_digest"}),
    "claim_types": frozenset({"predecessor_digest"}),
    "providers": frozenset({"predecessor_digest"}),
    "procedure_mandates": frozenset({"predecessor_digest"}),
    "query_definitions": frozenset({"predecessor_digest"}),
    "contracts": frozenset({"predecessor_digest"}),
    "capabilities": frozenset({"predecessor_digest"}),
    "capture_contracts": frozenset(
        {"predecessor_digest", "replay_policy_digest", "provenance_rule_digest"}
    ),
    "exhaust_promotions": frozenset(
        {
            "predecessor_digest",
            "output_digest",
            "reducer_digest",
            "receipt_set_manifest_digest",
        }
    ),
}

_MVCC_METADATA_SQL = """
CREATE TABLE _str_dict (
    id INTEGER PRIMARY KEY,
    val TEXT NOT NULL UNIQUE,
    refs INTEGER NOT NULL CHECK(refs >= 0)
) STRICT;
CREATE TABLE mvcc_state (
    singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
    format_version INTEGER NOT NULL,
    storage_schema_version INTEGER NOT NULL,
    instance_id TEXT NOT NULL,
    git_object_format TEXT NOT NULL,
    head_gen INTEGER NOT NULL CHECK(head_gen >= 0),
    min_retained_gen INTEGER NOT NULL CHECK(min_retained_gen >= 0)
) STRICT;
CREATE TABLE generations (
    mvcc_gen INTEGER PRIMARY KEY CHECK(mvcc_gen >= 0),
    sequence INTEGER,
    instance_id TEXT NOT NULL,
    git_object_format TEXT NOT NULL,
    git_oid TEXT NOT NULL,
    semantic_root TEXT NOT NULL,
    generation_root TEXT NOT NULL,
    compiler_digest TEXT NOT NULL,
    schema_version INTEGER NOT NULL,
    storage_schema_version INTEGER NOT NULL,
    assembler_implementation TEXT NOT NULL,
    contract_version INTEGER NOT NULL,
    file_count INTEGER NOT NULL CHECK(file_count >= 0),
    byte_total INTEGER NOT NULL CHECK(byte_total >= 0),
    logical_digest TEXT NOT NULL,
    row_counts_json TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('accepted', 'evicted')),
    source_authenticated INTEGER NOT NULL CHECK(source_authenticated IN (0, 1))
) STRICT;
CREATE UNIQUE INDEX generations_by_coordinate
    ON generations(git_oid, semantic_root, generation_root, compiler_digest, schema_version)
    WHERE status = 'accepted';
CREATE TABLE logical_accumulators (
    table_name TEXT PRIMARY KEY,
    row_count INTEGER NOT NULL CHECK(row_count >= 0),
    row_sum BLOB NOT NULL
) STRICT, WITHOUT ROWID;
"""

_COUNTER_TABLES = frozenset(
    {
        "query_subject_counts",
        "predicate_subjects",
        "predicate_counts",
        "capability_count",
        "runbook_live_count",
        "source_live_count",
        "trigger_aim_counts",
        "capture_count",
    }
)

_METADATA_VIEW_NAMES = frozenset({"generation_metadata", "assembler_metadata", "tree_inventory"})

_FK_REFERENCES_RE = re.compile(r"\s+REFERENCES\s+[A-Za-z_][A-Za-z0-9_]*\s*\([^)]*\)", re.IGNORECASE)
_CREATE_INDEX_RE = re.compile(
    r"^CREATE\s+(UNIQUE\s+)?INDEX\s+([A-Za-z_][A-Za-z0-9_]*)\s+ON\s+"
    r"([A-Za-z_][A-Za-z0-9_]*)\s*\((.+?)\)(?:\s+WHERE\s+(.+))?$",
    re.IGNORECASE | re.DOTALL,
)


@dataclass(frozen=True)
class ColumnSpec:
    name: str
    logical_type: str
    storage_type: str
    notnull: bool
    pk_pos: int
    encoding: ColumnEncoding


@dataclass(frozen=True)
class TableSpec:
    name: str
    backing: str
    logical_sql: str
    temp_buf_sql: str
    temp_tomb_sql: str
    columns: tuple[ColumnSpec, ...]
    pk_columns: tuple[str, ...]
    pk_indices: tuple[int, ...]
    col_index: Mapping[str, int]
    dict_columns: tuple[str, ...]
    dict_indices: tuple[int, ...]
    blob_indices: tuple[int, ...]
    without_rowid: bool
    unique_column_sets: tuple[tuple[str, ...], ...]
    create_sql: str
    index_sqls: tuple[str, ...]

    def head_view_sql(self, view_name: str | None = None) -> str:
        return self._view_sql(view_name or self.name, "t.until_gen IS NULL")

    def temporal_view_sql(self, mvcc_gen: int, view_name: str | None = None) -> str:
        gen = int(mvcc_gen)
        if gen < 0:
            raise ValueError("mvcc_gen must be nonnegative")
        return self._view_sql(
            view_name or self.name,
            f"t.since_gen <= {gen} AND (t.until_gen IS NULL OR t.until_gen > {gen})",
        )

    def scalar_head_view_sql(self, view_name: str) -> str:
        return self._scalar_view_sql(view_name, "t.until_gen IS NULL")

    def scalar_temporal_view_sql(self, mvcc_gen: int, view_name: str) -> str:
        gen = int(mvcc_gen)
        if gen < 0:
            raise ValueError("mvcc_gen must be nonnegative")
        return self._scalar_view_sql(
            view_name,
            f"t.since_gen <= {gen} AND (t.until_gen IS NULL OR t.until_gen > {gen})",
        )

    def _scalar_view_sql(self, view_name: str, predicate: str) -> str:
        """Single-table view using scalar dict subqueries so SQLite flattens LEFT JOIN."""
        selects: list[str] = []
        for col in self.columns:
            if col.encoding == "dict":
                selects.append(
                    f"(SELECT val FROM main._str_dict WHERE id = t.{col.name}) AS {col.name}"
                )
            elif col.encoding == "sha256_blob":
                if col.notnull:
                    selects.append(f"'sha256:' || lower(hex(t.{col.name})) AS {col.name}")
                else:
                    selects.append(
                        f"CASE WHEN t.{col.name} IS NULL THEN NULL "
                        f"ELSE 'sha256:' || lower(hex(t.{col.name})) END AS {col.name}"
                    )
            else:
                selects.append(f"t.{col.name}")
        return (
            f"CREATE TEMP VIEW {view_name} AS "
            f"SELECT {', '.join(selects)} FROM main.{self.backing} AS t "
            f"WHERE {predicate}"
        )

    def _view_sql(self, view_name: str, predicate: str) -> str:
        selects: list[str] = []
        joins: list[str] = []
        for idx, col in enumerate(self.columns):
            if col.encoding == "dict":
                alias = f"_d{idx}"
                selects.append(f"{alias}.val AS {col.name}")
                joins.append(f"LEFT JOIN main._str_dict AS {alias} ON {alias}.id = t.{col.name}")
            elif col.encoding == "sha256_blob":
                if col.notnull:
                    selects.append(f"'sha256:' || lower(hex(t.{col.name})) AS {col.name}")
                else:
                    selects.append(
                        f"CASE WHEN t.{col.name} IS NULL THEN NULL "
                        f"ELSE 'sha256:' || lower(hex(t.{col.name})) END AS {col.name}"
                    )
            else:
                selects.append(f"t.{col.name}")
        join_sql = (" " + " ".join(joins)) if joins else ""
        return (
            f"CREATE TEMP VIEW {view_name} AS "
            f"SELECT {', '.join(selects)} FROM main.{self.backing} AS t{join_sql} "
            f"WHERE {predicate}"
        )


def _strip_fk_references(sql: str) -> str:
    return _FK_REFERENCES_RE.sub("", sql)


@functools.cache
def mvcc_schema_specs() -> tuple[
    tuple[TableSpec, ...], Mapping[str, TableSpec], str, frozenset[str]
]:
    """Derive MVCC backing table specs deterministically from the logical schema."""
    from cruxible_core.indexes.typed_sqlite import complete_schema_sql
    from cruxible_core.indexes.typed_state import OWNER_CODECS

    ref = sqlite3.connect(":memory:")
    try:
        ref.executescript(complete_schema_sql())
        raw_tables = ref.execute(
            "SELECT name, sql FROM sqlite_master WHERE type='table' "
            "AND name NOT LIKE 'sqlite_%' ORDER BY name"
        ).fetchall()
        raw_indexes = ref.execute(
            "SELECT name, tbl_name, sql FROM sqlite_master WHERE type='index' "
            "AND sql IS NOT NULL AND name NOT LIKE 'sqlite_%' ORDER BY name"
        ).fetchall()
        indexes_by_table: dict[str, list[tuple[str, str]]] = {}
        for idx_name, tbl_name, idx_sql in raw_indexes:
            indexes_by_table.setdefault(str(tbl_name), []).append((str(idx_name), str(idx_sql)))

        specs: list[TableSpec] = []
        for raw_name, raw_sql in raw_tables:
            name = str(raw_name)
            if name in NON_LOGICAL_TABLES:
                continue
            logical_sql = str(raw_sql)
            backing = f"_mvcc_{name}"
            dict_set = _DICT_INTERNED_COLUMNS.get(name, frozenset())
            blob_set = _BLOB_SHA256_COLUMNS.get(name, frozenset())
            assert not (dict_set & blob_set), (
                f"overlapping encoding on {name}: {dict_set & blob_set}"
            )
            info = ref.execute(f"PRAGMA table_info({name})").fetchall()
            cols: list[ColumnSpec] = []
            for _cid, col_name, col_type, notnull, _dflt, pk_pos in info:
                cname = str(col_name)
                ltype = str(col_type) or "TEXT"
                if cname in dict_set:
                    enc: ColumnEncoding = "dict"
                    stype = "INTEGER"
                elif cname in blob_set:
                    enc = "sha256_blob"
                    stype = "BLOB"
                else:
                    enc = "raw"
                    stype = ltype
                cols.append(
                    ColumnSpec(
                        name=cname,
                        logical_type=ltype,
                        storage_type=stype,
                        notnull=bool(notnull) or bool(pk_pos),
                        pk_pos=int(pk_pos),
                        encoding=enc,
                    )
                )
            pk_cols = tuple(c.name for c in sorted(cols, key=lambda c: c.pk_pos) if c.pk_pos)
            assert pk_cols, f"logical table {name} lacks PRIMARY KEY"
            col_index = {c.name: i for i, c in enumerate(cols)}
            pk_indices = tuple(col_index[k] for k in pk_cols)
            dict_cols = tuple(c.name for c in cols if c.encoding == "dict")
            dict_indices = tuple(i for i, c in enumerate(cols) if c.encoding == "dict")
            blob_indices = tuple(i for i, c in enumerate(cols) if c.encoding == "sha256_blob")
            without_rowid = "WITHOUT ROWID" in logical_sql.upper()

            # Discover inline UNIQUE constraints (origin == 'u').
            unique_sets: list[tuple[str, ...]] = []
            for _seq, iname, is_unique, origin, _partial in ref.execute(
                f"PRAGMA index_list({name})"
            ).fetchall():
                if is_unique and origin == "u":
                    icols = tuple(
                        str(r[2])
                        for r in sorted(
                            ref.execute(f"PRAGMA index_info({iname})").fetchall(),
                            key=lambda r: int(r[0]),
                        )
                    )
                    unique_sets.append(icols)

            col_defs = [
                "since_gen INTEGER NOT NULL CHECK(since_gen >= 0)",
                "until_gen INTEGER CHECK(until_gen IS NULL OR until_gen > since_gen)",
            ]
            for c in cols:
                nn = " NOT NULL" if c.notnull else ""
                col_defs.append(f"{c.name} {c.storage_type}{nn}")
            pk_sql = ", ".join((*pk_cols, "since_gen"))
            suffix = "STRICT, WITHOUT ROWID" if without_rowid else "STRICT"
            create_sql = (
                f"CREATE TABLE {backing} ({', '.join(col_defs)}, PRIMARY KEY({pk_sql})) {suffix}"
            )

            idx_sqls: list[str] = []
            if not without_rowid:
                idx_sqls.append(
                    f"CREATE UNIQUE INDEX {backing}_live ON {backing}({', '.join(pk_cols)}) "
                    "WHERE until_gen IS NULL"
                )
            for u_idx, ucols in enumerate(unique_sets):
                idx_sqls.append(
                    f"CREATE UNIQUE INDEX {backing}_uniq_{u_idx} ON {backing}({', '.join(ucols)}) "
                    "WHERE until_gen IS NULL"
                )
                if name == "subjects" and ucols == ("path",):
                    # Partial retired path index: zero bytes for live rows,
                    # O(1) historical LEFT JOIN subjects s ON s.path = c.object_path.
                    idx_sqls.append(
                        f"CREATE INDEX {backing}_uniq_{u_idx}_retired "
                        f"ON {backing}({', '.join(ucols)}, since_gen, until_gen) "
                        "WHERE until_gen IS NOT NULL"
                    )
            for idx_name, idx_sql in indexes_by_table.get(name, ()):
                match = _CREATE_INDEX_RE.fullmatch(" ".join(idx_sql.split()))
                assert match is not None, f"unparsed index SQL: {idx_sql}"
                unique_kw = "UNIQUE " if match.group(1) else ""
                cols_expr = match.group(4).strip()
                where_expr = match.group(5)
                if where_expr:
                    pred = f"({where_expr.strip()}) AND until_gen IS NULL"
                else:
                    pred = "until_gen IS NULL"
                idx_sqls.append(
                    f"CREATE {unique_kw}INDEX _mvcc_{idx_name} "
                    f"ON {backing}({cols_expr}) WHERE {pred}"
                )
                if idx_name == f"{name}_by_digest":
                    # Partial retired digest index: zero bytes for live rows,
                    # O(1) historical artifact_digest seeks via MULTI-INDEX OR.
                    idx_sqls.append(
                        f"CREATE INDEX _mvcc_{idx_name}_retired "
                        f"ON {backing}(artifact_digest, since_gen, until_gen) "
                        "WHERE until_gen IS NOT NULL"
                    )
                elif idx_name in _HISTORICAL_RETIRED_INDEXES:
                    # Partial retired companion index: zero bytes for live rows,
                    # O(1) historical temporal-view seeks via MULTI-INDEX OR.
                    ret_pred = (
                        f"({where_expr.strip()}) AND until_gen IS NOT NULL"
                        if where_expr
                        else "until_gen IS NOT NULL"
                    )
                    idx_sqls.append(
                        f"CREATE INDEX _mvcc_{idx_name}_retired "
                        f"ON {backing}({cols_expr}, since_gen, until_gen) "
                        f"WHERE {ret_pred}"
                    )
            # Partial retired index: zero bytes for live rows, O(retired delta) eviction.
            idx_sqls.append(
                f"CREATE INDEX {backing}_retired ON {backing}(until_gen) "
                "WHERE until_gen IS NOT NULL"
            )

            temp_buf_sql = re.sub(
                rf"^CREATE\s+TABLE\s+{re.escape(name)}\b",
                f"CREATE TEMP TABLE _buf_{name}",
                _strip_fk_references(logical_sql),
                count=1,
                flags=re.IGNORECASE,
            )
            tomb_col_defs = ", ".join(
                f"{cols[col_index[k]].name} {cols[col_index[k]].logical_type} NOT NULL"
                for k in pk_cols
            )
            temp_tomb_sql = (
                f"CREATE TEMP TABLE _tomb_{name} ({tomb_col_defs}, "
                f"PRIMARY KEY({', '.join(pk_cols)})) STRICT, WITHOUT ROWID"
            )
            specs.append(
                TableSpec(
                    name=name,
                    backing=backing,
                    logical_sql=logical_sql,
                    temp_buf_sql=temp_buf_sql,
                    temp_tomb_sql=temp_tomb_sql,
                    columns=tuple(cols),
                    pk_columns=pk_cols,
                    pk_indices=pk_indices,
                    col_index=col_index,
                    dict_columns=dict_cols,
                    dict_indices=dict_indices,
                    blob_indices=blob_indices,
                    without_rowid=without_rowid,
                    unique_column_sets=tuple(unique_sets),
                    create_sql=create_sql,
                    index_sqls=tuple(idx_sqls),
                )
            )
    finally:
        ref.close()

    by_name = {spec.name: spec for spec in specs}
    branches = []
    for owner in OWNER_CODECS:
        lifecycle = "lifecycle" if owner.lifecycle else "NULL AS lifecycle"
        version = (
            "predecessor_digest,revision"
            if owner.versioned
            else "NULL AS predecessor_digest,1 AS revision"
        )
        branches.append(
            f"SELECT identity,'{owner.kind}' AS kind,format_tag,path,artifact_digest,"
            f"{version},{lifecycle} FROM temp.{{prefix}}{owner.table}"
        )
    artifact_lookup_template = " UNION ALL ".join(branches)
    logical_names = frozenset(by_name) | {"artifact_lookup"} | _METADATA_VIEW_NAMES
    return tuple(specs), by_name, artifact_lookup_template, logical_names


def mvcc_complete_schema_sql() -> str:
    specs, _by_name, _lookup, _names = mvcc_schema_specs()
    statements = [_MVCC_METADATA_SQL.strip()]
    for spec in specs:
        statements.append(spec.create_sql + ";")
        for idx_sql in spec.index_sqls:
            statements.append(idx_sql + ";")
    return "\n".join(statements) + "\n"


@functools.cache
def _reference_mvcc_schema_objects() -> tuple[tuple[object, ...], ...]:
    ref = sqlite3.connect(":memory:")
    try:
        ref.executescript(mvcc_complete_schema_sql())
        return tuple(_mvcc_schema_objects(ref))
    finally:
        ref.close()


def _mvcc_schema_objects(connection: sqlite3.Connection) -> list[tuple[object, ...]]:
    return [
        tuple(row)
        for row in connection.execute(
            "SELECT type, name, tbl_name, sql FROM main.sqlite_master "
            "WHERE name NOT LIKE 'sqlite_%' ORDER BY type, name"
        )
    ]


def verify_mvcc_schema(connection: sqlite3.Connection) -> None:
    if connection.execute("PRAGMA main.user_version").fetchone()[0] != (
        PROJECTION_STORAGE_SCHEMA_VERSION
    ):
        raise ProjectionIntegrityError("MVCC projection SQLite schema version is unsupported")
    if connection.execute("PRAGMA main.application_id").fetchone()[0] != MVCC_APPLICATION_ID:
        raise ProjectionIntegrityError("MVCC projection SQLite application id is unsupported")
    if tuple(_mvcc_schema_objects(connection)) != _reference_mvcc_schema_objects():
        raise ProjectionIntegrityError("MVCC projection SQLite schema differs from its registry")


# Logical indexes that also carry a partial ``until_gen IS NOT NULL`` retired
# companion index so historical ``temporal_view_sql`` seeks execute in O(1)
# via SQLite MULTI-INDEX OR while adding zero bytes for live rows.
_HISTORICAL_RETIRED_INDEXES: frozenset[str] = frozenset(
    {
        "claims_by_live_slot_identity",
        "claims_by_live_slot_object",
        "claims_by_live_slot_literal_digest",
        "claims_by_live_slot_none",
        "claims_by_literal_text",
        "claims_by_literal_integer",
        "claims_by_literal_boolean",
        "claims_by_subject_predicate",
        "claim_units_by_unit",
        "claim_evidence_by_claim",
    }
)

# Constant-time structural selectivity hints seeded once on empty DB creation.
_SYNTHETIC_STAT1: tuple[tuple[str, str, str], ...] = (
    ("_str_dict", "sqlite_autoindex__str_dict_1", "10000 1"),
    ("_mvcc_claims", "_mvcc_claims_live", "10000 1"),
    ("_mvcc_claims", "_mvcc_claims_uniq_0", "10000 1"),
    ("_mvcc_claims", "_mvcc_claims_by_digest", "10000 1 1"),
    ("_mvcc_claims", "_mvcc_claims_by_digest_retired", "500 1 1 1"),
    ("_mvcc_claims", "_mvcc_claims_by_subject_predicate", "10000 5 2 2 2 1"),
    ("_mvcc_claims", "_mvcc_claims_by_subject_predicate_retired", "500 5 2 2 2 1 1 1"),
    ("_mvcc_claims", "_mvcc_claims_by_predicate", "10000 500 500 1"),
    ("_mvcc_claims", "_mvcc_claims_by_lifecycle", "10000 5000 1"),
    ("_mvcc_claims", "_mvcc_claims_by_object_subject", "2000 4 1"),
    ("_mvcc_claims", "_mvcc_claims_by_live_slot_identity", "8000 10 5 5 1"),
    ("_mvcc_claims", "_mvcc_claims_by_live_slot_identity_retired", "500 5 2 2 1 1 1"),
    ("_mvcc_claims", "_mvcc_claims_by_live_slot_object", "2000 4 2 1 1 1"),
    ("_mvcc_claims", "_mvcc_claims_by_live_slot_object_retired", "500 2 1 1 1 1 1 1"),
    ("_mvcc_claims", "_mvcc_claims_by_live_slot_literal_digest", "500 5 2 2 1 1 1"),
    ("_mvcc_claims", "_mvcc_claims_by_live_slot_literal_digest_retired", "500 2 1 1 1 1 1 1 1"),
    ("_mvcc_claims", "_mvcc_claims_by_live_slot_none", "200 2 1 1 1"),
    ("_mvcc_claims", "_mvcc_claims_by_live_slot_none_retired", "200 2 1 1 1 1 1"),
    ("_mvcc_claims", "_mvcc_claims_by_literal_text", "8000 400 400 2 2 1"),
    ("_mvcc_claims", "_mvcc_claims_by_literal_text_retired", "500 20 20 1 1 1 1 1"),
    ("_mvcc_claims", "_mvcc_claims_by_literal_integer", "1000 200 200 2 2 1"),
    ("_mvcc_claims", "_mvcc_claims_by_literal_integer_retired", "200 10 10 1 1 1 1 1"),
    ("_mvcc_claims", "_mvcc_claims_by_literal_boolean", "1000 200 200 100 100 1"),
    ("_mvcc_claims", "_mvcc_claims_by_literal_boolean_retired", "200 10 10 5 1 1 1 1"),
    ("_mvcc_claims", "_mvcc_claims_retired", "500 20"),
    ("_mvcc_claim_units", "_mvcc_claim_units_by_unit_retired", "200 2 1 1 1 1 1 1 1"),
    ("_mvcc_claim_evidence", "_mvcc_claim_evidence_by_claim_retired", "200 2 1 1 1 1 1"),
    ("_mvcc_subjects", "_mvcc_subjects_live", "2000 1"),
    ("_mvcc_subjects", "_mvcc_subjects_uniq_0", "2000 1"),
    ("_mvcc_subjects", "_mvcc_subjects_uniq_0_retired", "500 1 1 1"),
    ("_mvcc_subjects", "_mvcc_subjects_retired", "500 20"),
    ("_mvcc_subjects", "_mvcc_subjects_by_digest", "2000 1 1"),
    ("_mvcc_subjects", "_mvcc_subjects_by_digest_retired", "500 1 1 1"),
    ("_mvcc_subjects", "_mvcc_subjects_by_kind_id", "2000 200 1 1"),
    ("_mvcc_subjects", "_mvcc_subjects_by_kind_lifecycle_path", "2000 200 200 1"),
    ("_mvcc_pins", "_mvcc_pins", "30000 3 3 1 1"),
    ("_mvcc_pins", "_mvcc_pins_required_target_unique", "30000 3 1 1"),
    ("_mvcc_pins", "_mvcc_pins_by_target", "30000 15 15 1 1"),
    ("_mvcc_pins", "_mvcc_pins_by_target_digest", "30000 15 15 1 1"),
    ("_mvcc_pins", "_mvcc_pins_retired", "500 20"),
    ("_mvcc_captures", "_mvcc_captures_live", "4000 1"),
    ("_mvcc_captures", "_mvcc_captures_by_logical_source", "4000 4 1"),
    ("_mvcc_captures", "_mvcc_captures_by_commitment", "4000 4 1"),
    ("_mvcc_captures", "_mvcc_captures_by_observed_content", "4000 4 1"),
    ("_mvcc_captures", "_mvcc_captures_by_source_ref", "4000 4 1"),
    ("_mvcc_claim_cited_captures", "_mvcc_claim_cited_captures_live", "4000 1"),
    ("_mvcc_claim_cited_captures", "_mvcc_claim_cited_captures_by_logical_source", "4000 4 1"),
    ("_mvcc_claim_cited_captures", "_mvcc_claim_cited_captures_by_commitment", "4000 4 1"),
    ("_mvcc_claim_cited_captures", "_mvcc_claim_cited_captures_exact_bytes", "4000 1"),
    ("_mvcc_source_references", "_mvcc_source_references_live", "1000 1"),
    ("_mvcc_source_references", "_mvcc_source_spans_by_version", "1000 4 1 1 1"),
    ("_mvcc_source_references", "_mvcc_source_references_by_cas_digest", "1000 2 1"),
    ("_mvcc_source_references", "_mvcc_source_references_by_external_content", "1000 2 1"),
    ("_mvcc_citation_uses", "_mvcc_citation_uses", "10000 9900 2 1 1"),
    ("_mvcc_citation_uses", "_mvcc_citations_by_capture", "10000 3 3 1 1"),
    ("_mvcc_claim_inline_citations", "_mvcc_claim_inline_citations", "10000 2 1"),
    ("_mvcc_citation_group_members", "_mvcc_citation_group_members", "20000 10000 3 1 1 1"),
    ("_mvcc_citation_group_members", "_mvcc_citation_groups_by_use", "20000 2 2 1 1"),
    ("_mvcc_backlinks", "_mvcc_backlinks_live", "2000 10 5 1 1"),
    ("_mvcc_backlinks", "_mvcc_backlinks_by_source", "2000 2"),
    ("_mvcc_backlinks", "_mvcc_backlinks_by_claim_subject", "2000 4 1 1"),
    ("_mvcc_backlinks", "_mvcc_backlinks_by_section", "2000 20 5 1"),
    ("_mvcc_live_file_citations", "_mvcc_live_file_citations_live", "2000 10 2 1"),
    ("_mvcc_live_file_citations", "_mvcc_live_file_citations_by_claim", "2000 2"),
    ("_mvcc_claim_units", "_mvcc_claim_units_live", "2000 1"),
    ("_mvcc_claim_units", "_mvcc_claim_units_by_unit", "2000 4 2 2 2 1 1"),
    ("_mvcc_claim_units", "_mvcc_claim_units_by_object", "2000 4 1"),
    ("_mvcc_claim_units", "_mvcc_claim_units_by_predicate", "2000 200 1"),
    ("_mvcc_claim_type_names", "_mvcc_claim_type_names_live", "500 2 2 1"),
    ("_mvcc_claim_type_names", "_mvcc_claim_type_names_by_name", "500 2 2 1"),
    ("_mvcc_claim_type_names", "_mvcc_claim_type_names_by_leaf", "500 2 2 1 1"),
    ("_mvcc_claim_type_names", "_mvcc_claim_type_names_by_reversed", "500 250 1 1"),
    ("_mvcc_attestations", "_mvcc_attestations_live", "1000 1"),
    ("_mvcc_attestations", "_mvcc_attestations_by_claim_version", "1000 2 1 1 1"),
    ("_mvcc_attestations", "_mvcc_attestations_contradicting", "50 1"),
    ("_mvcc_contracts", "_mvcc_contracts_by_name_version", "200 2 1"),
    ("_mvcc_capabilities", "_mvcc_capabilities_by_name_version", "200 2 1"),
    ("_mvcc_providers", "_mvcc_providers_live", "100 1"),
    ("_mvcc_providers", "_mvcc_providers_by_name", "100 2 1"),
    ("_mvcc_providers", "_mvcc_providers_by_registration", "100 2 1 1"),
    ("_mvcc_providers", "_mvcc_providers_by_lock", "100 2 1"),
    ("_mvcc_vocabulary_terms", "_mvcc_vocabulary_terms_by_term", "500 2 2 1"),
    ("_mvcc_subject_keys", "_mvcc_subject_keys_by_key", "2000 200 1 1"),
    ("_mvcc_lines", "_mvcc_lines_by_procedure", "200 2 1"),
    ("_mvcc_triggers", "_mvcc_triggers_by_target", "200 2 2 1"),
    ("_mvcc_triggers", "_mvcc_triggers_by_schedule", "200 50 1"),
    ("_mvcc_procedure_mandates", "_mvcc_procedure_mandates_by_line", "200 2 2 1 1"),
    ("_mvcc_sources", "_mvcc_sources_by_workspace_locator", "200 200 1 1"),
    ("_mvcc_sources", "_mvcc_sources_by_document", "200 1 1"),
    ("_mvcc_notes", "_mvcc_notes_by_source_id", "200 5 1"),
    ("_mvcc_runbook_lines", "_mvcc_runbook_lines_by_line", "200 2 1"),
    ("_mvcc_claim_evidence", "_mvcc_claim_evidence_live", "2000 1"),
    ("_mvcc_claim_evidence", "_mvcc_claim_evidence_by_claim", "2000 4 4 2 1"),
    ("_mvcc_claim_evidence_uses", "_mvcc_claim_evidence_uses", "2000 1 1"),
    ("_mvcc_claim_evidence_uses", "_mvcc_claim_evidence_uses_by_claim", "2000 4 1 1"),
    (
        "_mvcc_claim_independent_evidence_counts",
        "_mvcc_claim_independent_evidence_counts",
        "10000 1",
    ),
    (
        "_mvcc_claim_type_evidence_counts",
        "_mvcc_claim_type_evidence_counts",
        "200 1",
    ),
    ("_mvcc_pair_ends", "_mvcc_pair_ends_live", "4000 2 1"),
    ("_mvcc_pair_slot_live", "_mvcc_pair_slot_live_live", "4000 2 1"),
    ("_mvcc_pair_units", "_mvcc_pair_units_live", "8000 4 2 1 1"),
    ("_mvcc_pair_end_unobserved", "_mvcc_pair_end_unobserved_live", "1000 1"),
    ("_mvcc_stale_based_on_pins", "_mvcc_stale_based_on_pins_by_target", "200 2 1"),
    ("_mvcc_subject_observations", "_mvcc_subject_observations_live", "2000 1"),
    ("_mvcc_provider_pinners", "_mvcc_provider_pinners_live", "200 2 1"),
    ("_mvcc_provider_pinners", "_mvcc_provider_pinners_by_name", "200 4 2 1"),
    ("_mvcc_provider_pinners", "_mvcc_provider_pinners_by_target", "200 2 1"),
    ("_mvcc_provider_retained_locks", "_mvcc_provider_retained_locks_live", "200 2 1 1"),
    ("_mvcc_provider_retained_locks", "_mvcc_provider_retained_locks_by_name", "200 4 2 1 1"),
    ("_mvcc_provider_retained_locks", "_mvcc_provider_retained_locks_by_target", "200 2 1 1"),
    ("_mvcc_members", "_mvcc_members_live", "12000 1"),
    ("_mvcc_members", "_mvcc_members_retired", "500 20"),
)


def _seed_stat1(connection: sqlite3.Connection) -> None:
    """Populate sqlite_stat1 once on an empty MVCC DB (O(1), no data scan)."""
    connection.execute("ANALYZE")
    connection.execute("DELETE FROM main.sqlite_stat1")
    existing = {
        str(row[0])
        for row in connection.execute(
            "SELECT name FROM main.sqlite_master WHERE type IN ('table', 'index')"
        )
    }
    rows = [
        (tbl, idx, stat_text)
        for tbl, idx, stat_text in _SYNTHETIC_STAT1
        if tbl in existing and (idx in existing or idx.startswith("sqlite_autoindex_"))
    ]
    connection.executemany("INSERT INTO main.sqlite_stat1(tbl, idx, stat) VALUES (?,?,?)", rows)
    connection.commit()
    connection.execute("ANALYZE sqlite_schema")


def _encode_sha256_blob(value: object) -> bytes | None:
    if value is None:
        return None
    if not isinstance(value, str) or not _SHA256_RE.fullmatch(value):
        raise ProjectionIntegrityError(
            f"expected canonical sha256 digest for BLOB column: {value!r}"
        )
    return bytes.fromhex(value[7:])


def _configure_writer_pragmas(connection: sqlite3.Connection, *, creating: bool = False) -> None:
    if creating:
        connection.execute("PRAGMA auto_vacuum = INCREMENTAL")
        connection.execute(f"PRAGMA user_version = {PROJECTION_STORAGE_SCHEMA_VERSION}")
        connection.execute(f"PRAGMA application_id = {MVCC_APPLICATION_ID}")
    connection.execute("PRAGMA journal_mode = WAL")
    connection.execute("PRAGMA synchronous = FULL")
    connection.execute(f"PRAGMA journal_size_limit = {MVCC_JOURNAL_SIZE_LIMIT}")
    connection.execute("PRAGMA busy_timeout = 5000")


def _install_temp_views(
    connection: sqlite3.Connection,
    *,
    mvcc_gen: int,
    head_fast_path: bool,
    prefix: str = "",
    include_left_join: bool = False,
) -> int:
    """Create per-connection TEMP VIEWs pinning all logical table names to ``mvcc_gen``."""
    specs, _by_name, lookup_template, _names = mvcc_schema_specs()
    gen = int(mvcc_gen)
    count = 0
    for spec in specs:
        vname = f"{prefix}{spec.name}"
        sql = spec.head_view_sql(vname) if head_fast_path else spec.temporal_view_sql(gen, vname)
        connection.execute(sql)
        count += 1
        if include_left_join and spec.dict_columns:
            lj_name = f"{prefix}_lj_{spec.name}"
            lj_sql = (
                spec.scalar_head_view_sql(lj_name)
                if head_fast_path
                else spec.scalar_temporal_view_sql(gen, lj_name)
            )
            connection.execute(lj_sql)
            count += 1
    connection.execute(
        f"CREATE TEMP VIEW {prefix}artifact_lookup AS " + lookup_template.format(prefix=prefix)
    )
    count += 1
    connection.execute(
        f"CREATE TEMP VIEW {prefix}generation_metadata AS "
        "SELECT 1 AS singleton, instance_id, git_object_format, git_oid, "
        f"semantic_root, generation_root FROM main.generations WHERE mvcc_gen = {gen}"
    )
    connection.execute(
        f"CREATE TEMP VIEW {prefix}assembler_metadata AS "
        "SELECT 1 AS singleton, assembler_implementation AS implementation, "
        f"contract_version FROM main.generations WHERE mvcc_gen = {gen}"
    )
    connection.execute(
        f"CREATE TEMP VIEW {prefix}tree_inventory AS "
        "SELECT 1 AS singleton, file_count, byte_total "
        f"FROM main.generations WHERE mvcc_gen = {gen}"
    )
    return count + 3


def _drop_temp_views(connection: sqlite3.Connection, *, prefix: str = "") -> None:
    specs, _by_name, _lookup, _names = mvcc_schema_specs()
    connection.execute(f"DROP VIEW IF EXISTS temp.{prefix}artifact_lookup")
    for mname in _METADATA_VIEW_NAMES:
        connection.execute(f"DROP VIEW IF EXISTS temp.{prefix}{mname}")
    for spec in specs:
        connection.execute(f"DROP VIEW IF EXISTS temp.{prefix}{spec.name}")
        if spec.dict_columns:
            connection.execute(f"DROP VIEW IF EXISTS temp.{prefix}_lj_{spec.name}")


# -- String-literal-safe SQL rewriting for TEMP VIEW compatibility --------------------

_SQL_CLAUSE_KEYWORDS = frozenset(
    {
        "ON",
        "USING",
        "WHERE",
        "LEFT",
        "RIGHT",
        "FULL",
        "INNER",
        "OUTER",
        "CROSS",
        "NATURAL",
        "JOIN",
        "ORDER",
        "GROUP",
        "HAVING",
        "LIMIT",
        "OFFSET",
        "UNION",
        "INTERSECT",
        "EXCEPT",
        "SET",
        "VALUES",
        "INDEXED",
        "NOT",
    }
)
_DICT_TABLE_NAMES = frozenset(_DICT_INTERNED_COLUMNS)

_SQL_TOKEN_RE = re.compile(
    r"'(?:''|[^'])*'"
    r'|"(?:""|[^"])*"'
    r"|--[^\n]*"
    r"|/\*.*?\*/"
    r"|\bINDEXED\s+BY\s+[A-Za-z_][A-Za-z0-9_]*\b"
    r"|\bNOT\s+INDEXED\b"
    r"|\bLEFT\s+(?:OUTER\s+)?JOIN\s+(?:(main|temp)\.)?([A-Za-z_][A-Za-z0-9_]*)\b"
    r"|\bmain\.([A-Za-z_][A-Za-z0-9_]*)\b",
    re.IGNORECASE | re.DOTALL,
)
_NEXT_WORD_RE = re.compile(r"\s*([A-Za-z_][A-Za-z0-9_]*)?")
_REWRITE_CACHE: OrderedDict[tuple[str, str, bool], str] = OrderedDict()
_REWRITE_CACHE_CAPACITY = 1024
_REWRITE_LOCK = threading.Lock()


def rewrite_mvcc_read_sql(
    sql: str, *, base_prefix: str = "temp.", rewrite_left_join: bool = False
) -> str:
    """Strip ``INDEXED BY``, route ``main.<logical>``, and flatten ``LEFT JOIN`` dict views."""
    upper = sql.upper()
    has_lj = rewrite_left_join and "LEFT" in upper and "JOIN" in upper
    if "INDEXED" not in upper and "MAIN." not in upper and not has_lj:
        return sql
    cache_key = (sql, base_prefix, rewrite_left_join)
    with _REWRITE_LOCK:
        cached = _REWRITE_CACHE.get(cache_key)
        if cached is not None:
            _REWRITE_CACHE.move_to_end(cache_key)
            return cached
    _specs, _by_name, _lookup, logical_names = mvcc_schema_specs()

    def _replace(match: re.Match[str]) -> str:
        text = match.group(0)
        first = text[0]
        if first in ("'", '"') or text.startswith("--") or text.startswith("/*"):
            return text
        lj_tbl = match.group(2)
        if lj_tbl is not None:
            lj_qual = (match.group(1) or "").lower()
            is_overlay = base_prefix != "temp."
            if (
                rewrite_left_join
                and lj_tbl in _DICT_TABLE_NAMES
                and (not is_overlay or lj_qual == "main")
            ):
                nxt = _NEXT_WORD_RE.match(sql, match.end())
                nxt_word = (nxt.group(1) or "").upper() if nxt is not None else ""
                has_alias = bool(nxt_word) and nxt_word not in _SQL_CLAUSE_KEYWORDS
                alias_suffix = "" if has_alias else f" AS {lj_tbl}"
                return f"LEFT JOIN {base_prefix}_lj_{lj_tbl}{alias_suffix}"
            if lj_qual == "main" and lj_tbl in logical_names:
                return f"LEFT JOIN {base_prefix}{lj_tbl}"
            return text
        main_tbl = match.group(3)
        if main_tbl is not None:
            if main_tbl in logical_names:
                return f"{base_prefix}{main_tbl}"
            return text
        return ""

    rewritten = _SQL_TOKEN_RE.sub(_replace, sql)
    with _REWRITE_LOCK:
        if len(_REWRITE_CACHE) >= _REWRITE_CACHE_CAPACITY:
            _REWRITE_CACHE.popitem(last=False)
        _REWRITE_CACHE[cache_key] = rewritten
    return rewritten


def _split_sql_statements(script: str) -> list[str]:
    """Split semicolon-terminated SQL statements without matching inside literals/blocks."""
    statements: list[str] = []
    start = 0
    i = 0
    n = len(script)
    depth = 0
    while i < n:
        ch = script[i]
        if ch == "'":
            i += 1
            while i < n:
                if script[i] == "'":
                    if i + 1 < n and script[i + 1] == "'":
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
        elif ch == '"':
            i += 1
            while i < n:
                if script[i] == '"':
                    if i + 1 < n and script[i + 1] == '"':
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
        elif ch == "-" and i + 1 < n and script[i + 1] == "-":
            end = script.find("\n", i + 2)
            i = n if end == -1 else end + 1
        elif ch == "/" and i + 1 < n and script[i + 1] == "*":
            end = script.find("*/", i + 2)
            i = n if end == -1 else end + 2
        elif ch.isalpha() or ch == "_":
            j = i + 1
            while j < n and (script[j].isalnum() or script[j] == "_"):
                j += 1
            word = script[i:j].upper()
            if word == "BEGIN":
                depth += 1
            elif word == "END" and depth > 0:
                depth -= 1
            i = j
        elif ch == ";" and sqlite3.complete_statement(script[start : i + 1]):
            chunk = script[start:i].strip()
            if chunk:
                statements.append(chunk)
            i += 1
            start = i
        else:
            i += 1
    tail = script[start:].strip()
    if tail:
        statements.append(tail)
    return statements


def _leading_sql_keyword(sql: str) -> str:
    """Return the uppercased first SQL keyword after whitespace and SQL comments."""
    i = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        if ch.isspace():
            i += 1
            continue
        if ch == "-" and i + 1 < n and sql[i + 1] == "-":
            end = sql.find("\n", i + 2)
            if end == -1:
                return ""
            i = end + 1
            continue
        if ch == "/" and i + 1 < n and sql[i + 1] == "*":
            end = sql.find("*/", i + 2)
            if end == -1:
                return ""
            i = end + 2
            continue
        break
    j = i
    while j < n and (sql[j].isalnum() or sql[j] == "_"):
        j += 1
    return sql[i:j].upper()


class _MVCCReadCursor:
    """Thin cursor proxy applying MVCC read-SQL rewriting."""

    __slots__ = ("_cursor", "_owner")

    def __init__(self, cursor: sqlite3.Cursor, owner: MVCCReadConnection) -> None:
        self._cursor = cursor
        self._owner = owner

    def execute(self, sql: str, parameters: Any = (), /) -> _MVCCReadCursor:
        self._owner._ensure_snapshot_pinned()
        self._owner._note_sql(sql)
        try:
            self._cursor.execute(
                rewrite_mvcc_read_sql(
                    sql, base_prefix=self._owner._base_prefix, rewrite_left_join=True
                ),
                parameters,
            )
        finally:
            self._owner._downgrade_if_transaction_ended()
        return self

    def executemany(self, sql: str, seq_of_parameters: Iterable[Any], /) -> _MVCCReadCursor:
        self._owner._ensure_snapshot_pinned()
        self._owner._note_sql(sql)
        try:
            self._cursor.executemany(
                rewrite_mvcc_read_sql(
                    sql, base_prefix=self._owner._base_prefix, rewrite_left_join=True
                ),
                seq_of_parameters,
            )
        finally:
            self._owner._downgrade_if_transaction_ended()
        return self

    def executescript(self, sql_script: str, /) -> _MVCCReadCursor:
        self._owner._ensure_snapshot_pinned()
        self._owner._dirty_temp = True
        for statement in _split_sql_statements(sql_script):
            self._owner._ensure_snapshot_pinned()
            self._owner._note_sql(statement)
            try:
                self._cursor.execute(
                    rewrite_mvcc_read_sql(
                        statement,
                        base_prefix=self._owner._base_prefix,
                        rewrite_left_join=True,
                    )
                )
            finally:
                self._owner._downgrade_if_transaction_ended()
        return self

    def __iter__(self) -> Iterator[Any]:
        return iter(self._cursor)

    def fetchone(self) -> Any:
        return self._cursor.fetchone()

    def fetchall(self) -> list[Any]:
        return self._cursor.fetchall()

    def fetchmany(self, size: int = 1) -> list[Any]:
        return self._cursor.fetchmany(size)

    def close(self) -> None:
        self._cursor.close()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._cursor, name)


class MVCCReadConnection:
    """Read-only SQLite connection wrapper pinned to one MVCC generation via TEMP VIEWs.

    Does not subclass ``sqlite3.Connection`` or pass ``factory=``, so the scale
    guard's ``sqlite3.connect`` wrapper traces every statement and VM step.
    """

    def __init__(
        self,
        raw: sqlite3.Connection,
        *,
        db_path: Path,
        mvcc_gen: int,
        head_fast_path: bool,
        expected_temp_count: int,
        snapshot_open: bool,
        pool_key: tuple[str, int, int, int, int, bool] | None = None,
    ) -> None:
        self._raw = raw
        self._db_path = db_path
        self._mvcc_gen = mvcc_gen
        self._head_fast_path = head_fast_path
        self._expected_temp_count = expected_temp_count
        self._snapshot_open = snapshot_open
        self._pool_key = pool_key
        self._dir_key = pool_key[0] if pool_key is not None else _dir_key(db_path.parent)
        self._trust_epoch = (
            pool_key[3] if pool_key is not None else _current_trust_epoch_by_key(self._dir_key)
        )
        self._base_prefix = "temp."
        self._overlay_active = False
        self._dirty_temp = False
        self._pool_poisoned = False
        self._closed = False

    def _note_sql(self, sql: str) -> None:
        if self._pool_poisoned:
            return
        keyword = _leading_sql_keyword(sql)
        if keyword in ("SELECT", "WITH", "EXPLAIN", "VALUES"):
            return
        self._dirty_temp = True
        self._pool_poisoned = True

    def _downgrade_to_temporal_views(self) -> None:
        """Replace head-only views with temporal views pinned to ``self._mvcc_gen``."""
        prefix = "_base_" if self._overlay_active else ""
        _drop_temp_views(self._raw, prefix=prefix)
        count = _install_temp_views(
            self._raw,
            mvcc_gen=self._mvcc_gen,
            head_fast_path=False,
            prefix=prefix,
            include_left_join=True,
        )
        self._raw.commit()
        if not self._overlay_active:
            self._expected_temp_count = count
        self._head_fast_path = False
        self._pool_key = None

    def _downgrade_if_transaction_ended(self) -> None:
        if (
            not self._closed
            and self._head_fast_path
            and self._snapshot_open
            and not self._raw.in_transaction
        ):
            self._snapshot_open = False
            self._downgrade_to_temporal_views()

    def is_trust_epoch_current(self) -> bool:
        """Return True iff this connection's directory trust epoch is still current."""
        return not self._closed and self._trust_epoch == _current_trust_epoch_by_key(self._dir_key)

    def _ensure_snapshot_pinned(self) -> None:
        """Guarantee head-fast-path views never read without an open WAL snapshot."""
        if self._closed or not self._head_fast_path:
            return
        if self._snapshot_open and self._raw.in_transaction:
            return
        self._snapshot_open = False
        self.resume_snapshot()

    @property
    def raw_connection(self) -> sqlite3.Connection:
        return self._raw

    @property
    def mvcc_gen(self) -> int:
        return self._mvcc_gen

    @property
    def head_fast_path(self) -> bool:
        return self._head_fast_path

    @property
    def in_transaction(self) -> bool:
        if self._closed:
            return False
        return bool(self._raw.in_transaction) and not self._snapshot_open

    @property
    def row_factory(self) -> Any:
        return self._raw.row_factory

    @row_factory.setter
    def row_factory(self, value: Any) -> None:
        self._raw.row_factory = value

    def execute(self, sql: str, parameters: Any = (), /) -> _MVCCReadCursor:
        self._ensure_snapshot_pinned()
        self._note_sql(sql)
        try:
            cursor = self._raw.execute(
                rewrite_mvcc_read_sql(sql, base_prefix=self._base_prefix, rewrite_left_join=True),
                parameters,
            )
        finally:
            self._downgrade_if_transaction_ended()
        return _MVCCReadCursor(cursor, self)

    def executemany(self, sql: str, seq_of_parameters: Iterable[Any], /) -> _MVCCReadCursor:
        self._ensure_snapshot_pinned()
        self._note_sql(sql)
        try:
            cursor = self._raw.executemany(
                rewrite_mvcc_read_sql(sql, base_prefix=self._base_prefix, rewrite_left_join=True),
                seq_of_parameters,
            )
        finally:
            self._downgrade_if_transaction_ended()
        return _MVCCReadCursor(cursor, self)

    def executescript(self, sql_script: str, /) -> _MVCCReadCursor:
        # Execute statement by statement to preserve an open WAL read snapshot
        # (sqlite3.Connection.executescript issues an implicit COMMIT first).
        self._ensure_snapshot_pinned()
        self._dirty_temp = True
        cursor = self._raw.cursor()
        for statement in _split_sql_statements(sql_script):
            self._ensure_snapshot_pinned()
            self._note_sql(statement)
            try:
                cursor.execute(
                    rewrite_mvcc_read_sql(
                        statement, base_prefix=self._base_prefix, rewrite_left_join=True
                    )
                )
            finally:
                self._downgrade_if_transaction_ended()
        return _MVCCReadCursor(cursor, self)

    def cursor(self) -> _MVCCReadCursor:
        return _MVCCReadCursor(self._raw.cursor(), self)

    def prepare_overlay_base(self) -> None:
        """Move base snapshot TEMP VIEWs to ``temp._base_*`` so overlay can create TEMP TABLEs."""
        if self._overlay_active:
            return
        self._ensure_snapshot_pinned()
        _install_temp_views(
            self._raw,
            mvcc_gen=self._mvcc_gen,
            head_fast_path=self._head_fast_path,
            prefix="_base_",
            include_left_join=True,
        )
        _drop_temp_views(self._raw)
        self._base_prefix = "temp._base_"
        self._overlay_active = True

    def is_pool_clean(self) -> bool:
        if (
            self._closed
            or self._overlay_active
            or self._pool_poisoned
            or self._raw.row_factory is not sqlite3.Row
        ):
            return False
        if not self._dirty_temp:
            return True
        try:
            temp_count = self._raw.execute("SELECT count(*) FROM temp.sqlite_master").fetchone()[0]
            dbs = {row[1] for row in self._raw.execute("PRAGMA database_list")}
            clean = temp_count == self._expected_temp_count and dbs <= {"main", "temp"}
            if clean:
                self._dirty_temp = False
            return clean
        except sqlite3.Error:
            return False

    def pause_snapshot(self) -> None:
        """Release the WAL read mark while idle in ProjectionPool."""
        if self._snapshot_open and not self._closed:
            self._raw.rollback()
            self._snapshot_open = False

    def resume_snapshot(self) -> None:
        """Re-pin the WAL snapshot on checkout from ProjectionPool.

        If a writer advanced ``head_gen`` past this handle's ``mvcc_gen`` while
        it was idle, replace ``WHERE until_gen IS NULL`` views with temporal
        views pinned to ``self._mvcc_gen`` so the handle keeps exact isolation.
        """
        if self._closed or not self._head_fast_path or self._snapshot_open:
            return
        self._raw.execute("BEGIN DEFERRED")
        row = self._raw.execute(
            "SELECT head_gen FROM main.mvcc_state WHERE singleton = 1"
        ).fetchone()
        if row is not None and int(row[0]) == self._mvcc_gen:
            self._snapshot_open = True
            return
        # Head moved while idle: switch to temporal views and drop WAL read mark.
        self._raw.rollback()
        self._downgrade_to_temporal_views()

    def rollback(self) -> None:
        self._raw.rollback()
        self._snapshot_open = False
        if not self._closed and self._head_fast_path:
            self._downgrade_to_temporal_views()

    def commit(self) -> None:
        self._raw.commit()
        self._snapshot_open = False
        if not self._closed and self._head_fast_path:
            self._downgrade_to_temporal_views()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if (
            self._pool_key is not None
            and self._pool_key[3] == _current_trust_epoch_by_key(self._pool_key[0])
            and self.is_pool_clean_for_reuse()
        ):
            try:
                if self._snapshot_open:
                    self._raw.rollback()
                    self._snapshot_open = False
                if _READER_POOL.put(self._pool_key, self._raw, self._expected_temp_count):
                    return
            except sqlite3.Error:
                pass
        try:
            if self._snapshot_open:
                self._raw.rollback()
                self._snapshot_open = False
        except sqlite3.Error:
            pass
        self._raw.close()

    def is_pool_clean_for_reuse(self) -> bool:
        if self._overlay_active or self._pool_poisoned or self._raw.row_factory is not sqlite3.Row:
            return False
        if not self._dirty_temp:
            return True
        try:
            temp_count = self._raw.execute("SELECT count(*) FROM temp.sqlite_master").fetchone()[0]
            dbs = {row[1] for row in self._raw.execute("PRAGMA database_list")}
            clean = temp_count == self._expected_temp_count and dbs <= {"main", "temp"}
            if clean:
                self._dirty_temp = False
            return clean
        except sqlite3.Error:
            return False

    def __getattr__(self, name: str) -> Any:
        return getattr(self._raw, name)


# -- File stamps, verification memo, and idle reader pool -----------------------------

MVCCFileStamp = tuple[int, int, int, int, bytes, int, int, int, int]


def mvcc_file_stamp(db_path: Path) -> MVCCFileStamp | None:
    """Compact physical identity of ``projection.sqlite3`` and its ``-wal`` file."""
    try:
        st = os.lstat(db_path)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(st.st_mode):
        return None
    try:
        fd = os.open(db_path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        try:
            header = os.pread(fd, 100, 0)
        finally:
            os.close(fd)
    except OSError:
        return None
    wal_path = Path(f"{db_path}-wal")
    try:
        wst = os.lstat(wal_path)
        wal_part = (
            (wst.st_dev, wst.st_ino, wst.st_size, wst.st_mtime_ns)
            if wst.st_size > 0
            else (0, 0, 0, 0)
        )
    except FileNotFoundError:
        wal_part = (0, 0, 0, 0)
    return (
        st.st_dev,
        st.st_ino,
        st.st_size,
        st.st_mtime_ns,
        header[24:28] + header[92:96],
        *wal_part,
    )


_VERIFIED_MVCC_CAPACITY = 64
_VERIFIED_MVCC_GENS: "OrderedDict[tuple[object, ...], str]" = OrderedDict()
_KNOWN_STAMPS_LOCK = threading.Lock()
_WRITER_COND = threading.Condition(_KNOWN_STAMPS_LOCK)
# dir_key -> OrderedDict of physical stamps verified or produced by this process in current epoch.
_KNOWN_STAMPS: dict[str, "OrderedDict[MVCCFileStamp, None]"] = {}
# dir_key -> monotonically increasing trust epoch; incremented on any unannounced stamp drift
# or full DB replacement so stale per-generation proofs and pooled readers are never reused.
_TRUST_EPOCHS: dict[str, int] = {}
# dir_key -> count of active in-process writers mutating projection.sqlite3.
_ACTIVE_WRITERS: dict[str, int] = {}
# dir_key -> (st_dev, st_ino) observed when the active in-process writer began.
_ACTIVE_WRITER_INODE: dict[str, tuple[int, int]] = {}
# dir_key -> monotonic counter incremented whenever an in-process writer completes.
_WRITER_SEQ: dict[str, int] = {}
_KNOWN_STAMPS_PER_DIR = 64
_WRITER_WAIT_TIMEOUT_S = 5.0
_WRITER_TURN_TIMEOUT_S = 30.0


def _dir_key(directory: Path) -> str:
    return os.path.abspath(directory)


def _current_trust_epoch_by_key(key: str) -> int:
    with _KNOWN_STAMPS_LOCK:
        return _TRUST_EPOCHS.get(key, 0)


def _invalidate_directory_trust(directory: Path) -> int:
    """Clear known stamps, bump trust epoch, and drop idle pooled readers for ``directory``."""
    key = _dir_key(directory)
    with _KNOWN_STAMPS_LOCK:
        _KNOWN_STAMPS.pop(key, None)
        epoch = _TRUST_EPOCHS.get(key, 0) + 1
        _TRUST_EPOCHS[key] = epoch
    _READER_POOL.clear(directory)
    return epoch


def _check_stamp_and_epoch(directory: Path, stamp: MVCCFileStamp | None) -> tuple[bool, int]:
    key = _dir_key(directory)
    with _KNOWN_STAMPS_LOCK:
        epoch = _TRUST_EPOCHS.get(key, 0)
        if stamp is None:
            return False, epoch
        ring = _KNOWN_STAMPS.get(key)
        return (ring is not None and stamp in ring), epoch


def _record_known_stamp(
    directory: Path,
    stamp: MVCCFileStamp | None,
    *,
    expected_epoch: int | None = None,
) -> bool:
    if stamp is None:
        return False
    key = _dir_key(directory)
    with _KNOWN_STAMPS_LOCK:
        if expected_epoch is not None and _TRUST_EPOCHS.get(key, 0) != expected_epoch:
            return False
        ring = _KNOWN_STAMPS.setdefault(key, OrderedDict())
        ring[stamp] = None
        ring.move_to_end(stamp)
        while len(ring) > _KNOWN_STAMPS_PER_DIR:
            ring.popitem(last=False)
        return True


def _record_writer_transition_locked(
    key: str,
    before_stamp: MVCCFileStamp | None,
    after_stamp: MVCCFileStamp,
) -> bool:
    ring = _KNOWN_STAMPS.get(key)
    if before_stamp is None or (ring is not None and before_stamp in ring):
        target = _KNOWN_STAMPS.setdefault(key, OrderedDict())
        target[after_stamp] = None
        target.move_to_end(after_stamp)
        while len(target) > _KNOWN_STAMPS_PER_DIR:
            target.popitem(last=False)
        return False
    _KNOWN_STAMPS.pop(key, None)
    _TRUST_EPOCHS[key] = _TRUST_EPOCHS.get(key, 0) + 1
    return True


def _record_writer_transition(
    directory: Path,
    before_stamp: MVCCFileStamp | None,
    after_stamp: MVCCFileStamp | None,
) -> None:
    if after_stamp is None:
        return
    key = _dir_key(directory)
    with _KNOWN_STAMPS_LOCK:
        invalidated = _record_writer_transition_locked(key, before_stamp, after_stamp)
    if invalidated:
        _READER_POOL.clear(directory)


@contextmanager
def _in_process_writer(directory: Path, db_path: Path) -> Iterator[MVCCFileStamp | None]:
    """Track an in-process MVCC writer from before_stamp through transition recording."""
    key = _dir_key(directory)
    with _WRITER_COND:
        deadline = time.monotonic() + _WRITER_TURN_TIMEOUT_S
        while _ACTIVE_WRITERS.get(key, 0) > 0:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            _WRITER_COND.wait(timeout=remaining)
        _ACTIVE_WRITERS[key] = _ACTIVE_WRITERS.get(key, 0) + 1
    before_stamp: MVCCFileStamp | None = None
    body_exc: BaseException | None = None
    try:
        before_stamp = mvcc_file_stamp(db_path)
        if before_stamp is not None:
            with _WRITER_COND:
                _ACTIVE_WRITER_INODE.setdefault(key, (before_stamp[0], before_stamp[1]))
        yield before_stamp
    except BaseException as exc:
        body_exc = exc
        raise
    finally:
        after_stamp: MVCCFileStamp | None = None
        stamp_failed = False
        stamp_exc: BaseException | None = None
        invalidated = False
        try:
            after_stamp = mvcc_file_stamp(db_path)
        except BaseException as exc:
            stamp_failed = True
            stamp_exc = exc
        finally:
            with _WRITER_COND:
                if stamp_failed:
                    _KNOWN_STAMPS.pop(key, None)
                    _TRUST_EPOCHS[key] = _TRUST_EPOCHS.get(key, 0) + 1
                    invalidated = True
                elif after_stamp is not None and (
                    before_stamp is None or after_stamp != before_stamp
                ):
                    invalidated = _record_writer_transition_locked(key, before_stamp, after_stamp)
                _WRITER_SEQ[key] = _WRITER_SEQ.get(key, 0) + 1
                remaining_writers = _ACTIVE_WRITERS.get(key, 0) - 1
                if remaining_writers <= 0:
                    _ACTIVE_WRITERS.pop(key, None)
                    _ACTIVE_WRITER_INODE.pop(key, None)
                else:
                    _ACTIVE_WRITERS[key] = remaining_writers
                _WRITER_COND.notify_all()
            if invalidated:
                _READER_POOL.clear(directory)
        if stamp_exc is not None and body_exc is None:
            raise stamp_exc


def _observe_stamp_waiting_for_writer(
    directory: Path,
    db_path: Path,
    *,
    timeout_s: float = _WRITER_WAIT_TIMEOUT_S,
) -> tuple[MVCCFileStamp | None, bool, int]:
    """Observe ``db_path`` stamp, waiting briefly if an in-process writer is active."""
    key = _dir_key(directory)
    deadline: float | None = None
    while True:
        with _WRITER_COND:
            seq_before = _WRITER_SEQ.get(key, 0)
        stamp = mvcc_file_stamp(db_path)
        with _WRITER_COND:
            epoch = _TRUST_EPOCHS.get(key, 0)
            ring = _KNOWN_STAMPS.get(key)
            known = stamp is not None and ring is not None and stamp in ring
            if known:
                return stamp, True, epoch
            if _WRITER_SEQ.get(key, 0) != seq_before:
                if deadline is None:
                    deadline = time.monotonic() + timeout_s
                if time.monotonic() < deadline:
                    continue
                return stamp, False, epoch
            active = _ACTIVE_WRITERS.get(key, 0)
            writer_inode = _ACTIVE_WRITER_INODE.get(key)
            same_inode = (
                stamp is not None
                and writer_inode is not None
                and (stamp[0], stamp[1]) == writer_inode
            )
            if active <= 0 or not same_inode:
                return stamp, False, epoch
            now = time.monotonic()
            if deadline is None:
                deadline = now + timeout_s
            remaining = deadline - now
            if remaining <= 0:
                return stamp, False, epoch
            _WRITER_COND.wait(timeout=remaining)


def _mvcc_verification_key(
    db_path: Path,
    st_dev: int,
    st_ino: int,
    mvcc_gen: int,
    expected: AcceptedProjectionCoordinate,
    logical_digest: str,
    trust_epoch: int = 0,
) -> tuple[object, ...]:
    return (
        os.path.abspath(db_path),
        st_dev,
        st_ino,
        trust_epoch,
        mvcc_gen,
        expected.instance_id,
        expected.git_object_format,
        expected.git_oid,
        expected.semantic_root,
        expected.generation_root,
        expected.compiler.rule_digest,
        expected.compiler.schema_version,
        logical_digest,
    )


def mvcc_is_source_authenticated(key: tuple[object, ...]) -> bool:
    return memo_get(_VERIFIED_MVCC_GENS, key) == "source-authenticated"


def record_verified_mvcc_gen(
    key: tuple[object, ...], *, source_authenticated: bool = False
) -> None:
    previous = memo_get(_VERIFIED_MVCC_GENS, key)
    value = (
        "source-authenticated"
        if source_authenticated or previous == "source-authenticated"
        else "verified"
    )
    memo_put(_VERIFIED_MVCC_GENS, key, value, capacity=_VERIFIED_MVCC_CAPACITY)


def reset_mvcc_verification_memo() -> None:
    memo_clear(_VERIFIED_MVCC_GENS)
    with _KNOWN_STAMPS_LOCK:
        _KNOWN_STAMPS.clear()
        _TRUST_EPOCHS.clear()
    _READER_POOL.clear()


def forget_ephemeral_mvcc_directory(directory: Path) -> None:
    """Close idle readers and scrub in-process MVCC metadata for one ephemeral directory."""
    keys = {os.path.abspath(directory)}
    try:
        keys.add(str(directory.resolve(strict=True)))
    except OSError:
        pass
    prefixes = tuple(k.rstrip(os.sep) + os.sep for k in keys)
    _READER_POOL.clear(directory)
    for key in keys:
        _READER_POOL.clear(Path(key))
    with _KNOWN_STAMPS_LOCK:
        for key in keys:
            _KNOWN_STAMPS.pop(key, None)
            _TRUST_EPOCHS.pop(key, None)
            _WRITER_SEQ.pop(key, None)
    with _MVCC_PINS._lock:
        for key in keys:
            _MVCC_PINS._released.pop(key, None)
    memo_delete_where(
        _VERIFIED_MVCC_GENS,
        lambda identity: (
            bool(identity)
            and isinstance(identity[0], str)
            and (identity[0] in keys or identity[0].startswith(prefixes))
        ),
    )


_INHERITED_CONNECTIONS: list[sqlite3.Connection] = []


class _MVCCReaderPool:
    """Small per-process pool of idle read-only MVCC connections with TEMP VIEWs built."""

    def __init__(self, capacity: int = 8) -> None:
        self._lock = threading.Lock()
        self._idle: OrderedDict[
            tuple[str, int, int, int, int, bool], list[tuple[sqlite3.Connection, int]]
        ] = OrderedDict()
        self._capacity = capacity
        self._total = 0
        self._pid = os.getpid()

    def _forget_parent(self) -> None:
        if self._pid == os.getpid():
            return
        for bucket in self._idle.values():
            _INHERITED_CONNECTIONS.extend(conn for conn, _cnt in bucket)
        self._idle = OrderedDict()
        self._total = 0
        self._lock = threading.Lock()
        self._pid = os.getpid()

    def take(
        self, key: tuple[str, int, int, int, int, bool]
    ) -> tuple[sqlite3.Connection, int] | None:
        self._forget_parent()
        with self._lock:
            bucket = self._idle.get(key)
            if not bucket:
                return None
            item = bucket.pop()
            self._total -= 1
            if not bucket:
                del self._idle[key]
            else:
                self._idle.move_to_end(key)
            return item

    def put(
        self,
        key: tuple[str, int, int, int, int, bool],
        conn: sqlite3.Connection,
        temp_count: int,
    ) -> bool:
        self._forget_parent()
        evicted: list[sqlite3.Connection] = []
        with self._lock:
            if self._capacity <= 0:
                return False
            while self._total >= self._capacity and self._idle:
                oldest_key, oldest_bucket = next(iter(self._idle.items()))
                old_conn, _cnt = oldest_bucket.pop(0)
                evicted.append(old_conn)
                self._total -= 1
                if not oldest_bucket:
                    del self._idle[oldest_key]
            self._idle.setdefault(key, []).append((conn, temp_count))
            self._idle.move_to_end(key)
            self._total += 1
        for old_conn in evicted:
            try:
                old_conn.close()
            except sqlite3.Error:
                pass
        return True

    def clear(self, directory: Path | None = None) -> None:
        self._forget_parent()
        target = None if directory is None else _dir_key(directory)
        closing: list[sqlite3.Connection] = []
        with self._lock:
            keys = [k for k in self._idle if target is None or k[0] == target]
            for k in keys:
                bucket = self._idle.pop(k)
                self._total -= len(bucket)
                closing.extend(conn for conn, _cnt in bucket)
        for conn in closing:
            try:
                conn.close()
            except sqlite3.Error:
                pass


_READER_POOL = _MVCCReaderPool(capacity=8)


def close_idle_mvcc_connections(directory: Path | None = None) -> None:
    _READER_POOL.clear(directory)


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_READER_POOL._forget_parent)


# -- Cross-thread and cross-process reader pins ---------------------------------------

_PIN_OPEN_FLAGS = (
    os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
)
_PIN_PROBE_FLAGS = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)


def _pin_file(directory: Path, mvcc_gen: int) -> Path:
    return directory / f"{_PIN_PREFIX}{mvcc_gen}{_PIN_SUFFIX}"


class _MVCCPinRegistry:
    """In-process refcounts + shared ``flock`` files protecting retained MVCC generations."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._counts: dict[tuple[str, int], int] = {}
        self._fds: dict[tuple[str, int], int] = {}
        self._waiting: dict[tuple[str, int], tuple[str, int]] = {}
        self._released: dict[str, dict[str, int]] = {}
        self._pid = os.getpid()

    def _forget_parent(self) -> None:
        if self._pid == os.getpid():
            return
        self._counts = {}
        self._fds = {}
        self._waiting = {}
        self._released = {}
        self._lock = threading.Lock()
        self._pid = os.getpid()

    def acquire(self, directory: Path, mvcc_gen: int) -> tuple[str, int]:
        self._forget_parent()
        dkey = _dir_key(directory)
        key = (dkey, mvcc_gen)
        with self._lock:
            existing = self._counts.get(key, 0)
            if existing > 0:
                self._counts[key] = existing + 1
                return key
        pin_path = _pin_file(directory, mvcc_gen)
        preview = is_previewing()
        open_flags = _PIN_PROBE_FLAGS if preview else _PIN_OPEN_FLAGS
        for _attempt in range(32):
            try:
                fd = os.open(pin_path, open_flags, 0o600)
            except FileNotFoundError:
                if preview:
                    refuse_write_while_previewing("MVCC reader pin")
                raise
            try:
                fcntl.flock(fd, fcntl.LOCK_SH)
                held = os.fstat(fd)
                try:
                    named = os.stat(pin_path, follow_symlinks=False)
                except FileNotFoundError:
                    os.close(fd)
                    continue
                if (held.st_dev, held.st_ino) != (named.st_dev, named.st_ino):
                    os.close(fd)
                    continue
            except BaseException:
                os.close(fd)
                raise
            with self._lock:
                if self._counts.get(key, 0) > 0:
                    self._counts[key] += 1
                    os.close(fd)
                else:
                    self._counts[key] = 1
                    self._fds[key] = fd
            return key
        raise ProjectionIntegrityError(f"could not acquire MVCC pin lock for gen {mvcc_gen}")

    def release(self, key: tuple[str, int]) -> None:
        self._forget_parent()
        close_fd: int | None = None
        with self._lock:
            left = self._counts.get(key, 0) - 1
            if left > 0:
                self._counts[key] = left
                return
            self._counts.pop(key, None)
            close_fd = self._fds.pop(key, None)
            waited = self._waiting.pop(key, None)
            if waited is not None:
                manifest_name, sequence = waited
                self._released.setdefault(key[0], {})[manifest_name] = sequence
        if close_fd is not None:
            try:
                os.close(close_fd)
            except OSError:
                pass

    def is_pinned_here(
        self, directory: Path, mvcc_gen: int, *, wait_manifest: str | None = None, sequence: int = 0
    ) -> bool:
        self._forget_parent()
        dkey = _dir_key(directory)
        key = (dkey, mvcc_gen)
        with self._lock:
            if self._counts.get(key, 0) > 0:
                if wait_manifest is not None:
                    self._waiting[key] = (wait_manifest, sequence)
                return True
            return False

    def min_pinned_here(self, directory: Path) -> int | None:
        self._forget_parent()
        dkey = _dir_key(directory)
        with self._lock:
            gens = [gen for (dk, gen), cnt in self._counts.items() if dk == dkey and cnt > 0]
            return min(gens) if gens else None

    def take_released(self, directory: Path, *, through: int | None = None) -> dict[str, int]:
        self._forget_parent()
        dkey = _dir_key(directory)
        with self._lock:
            if through is None:
                return self._released.pop(dkey, {})
            entries = self._released.get(dkey)
            if not entries:
                return {}
            taken = {name: seq for name, seq in entries.items() if seq <= through}
            for name in taken:
                del entries[name]
            if not entries:
                self._released.pop(dkey, None)
            return taken


_MVCC_PINS = _MVCCPinRegistry()
if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_MVCC_PINS._forget_parent)


def _acquire_pin_exclusive(directory: Path, mvcc_gen: int) -> int | None:
    """Acquire non-blocking ``LOCK_EX`` on the live ``.mvcc-pin-<gen>.lock`` inode.

    Creates the pin file if absent so concurrent readers opening the same path
    block on ``LOCK_SH`` until eviction completes SQLite row deletion and
    manifest removal. Returns the open locked descriptor, or ``None`` if held.
    """
    pin_path = _pin_file(directory, mvcc_gen)
    for _attempt in range(32):
        fd = os.open(pin_path, _PIN_OPEN_FLAGS, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                os.close(fd)
                return None
            held = os.fstat(fd)
            try:
                named = os.stat(pin_path, follow_symlinks=False)
            except FileNotFoundError:
                os.close(fd)
                continue
            if (held.st_dev, held.st_ino) != (named.st_dev, named.st_ino):
                os.close(fd)
                continue
            return fd
        except BaseException:
            os.close(fd)
            raise
    return None


def released_mvcc_manifests(directory: Path, *, through: int | None = None) -> dict[str, int]:
    return _MVCC_PINS.take_released(directory, through=through)


def _min_pinned_elsewhere(directory: Path) -> int | None:
    found: int | None = None
    try:
        names = os.listdir(directory)
    except OSError:
        return None
    for name in names:
        if not (name.startswith(_PIN_PREFIX) and name.endswith(_PIN_SUFFIX)):
            continue
        middle = name[len(_PIN_PREFIX) : -len(_PIN_SUFFIX)]
        if not middle.isdecimal():
            continue
        gen = int(middle)
        if _MVCC_PINS.is_pinned_here(directory, gen):
            continue
        pin_path = directory / name
        try:
            fd = os.open(pin_path, _PIN_PROBE_FLAGS)
        except FileNotFoundError:
            continue
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                found = gen if found is None else min(found, gen)
        finally:
            os.close(fd)
    return found


def _cleanup_evicted_pin_files(directory: Path, *, below_gen: int) -> None:
    """Remove unheld pin lock files strictly below ``min_retained_gen``."""
    try:
        names = os.listdir(directory)
    except OSError:
        return
    for name in names:
        if not (name.startswith(_PIN_PREFIX) and name.endswith(_PIN_SUFFIX)):
            continue
        middle = name[len(_PIN_PREFIX) : -len(_PIN_SUFFIX)]
        if not middle.isdecimal():
            continue
        gen = int(middle)
        if gen >= below_gen or _MVCC_PINS.is_pinned_here(directory, gen):
            continue
        pin_path = directory / name
        try:
            fd = os.open(pin_path, _PIN_PROBE_FLAGS)
        except FileNotFoundError:
            continue
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                continue
            held = os.fstat(fd)
            try:
                named = os.stat(pin_path, follow_symlinks=False)
            except FileNotFoundError:
                continue
            if (held.st_dev, held.st_ino) == (named.st_dev, named.st_ino):
                pin_path.unlink(missing_ok=True)
        finally:
            os.close(fd)


def mvcc_pin_count(directory: Path, mvcc_gen: int) -> int:
    """Test helper: active in-process reader pin count for ``mvcc_gen``."""
    dkey = _dir_key(directory)
    with _MVCC_PINS._lock:
        return _MVCC_PINS._counts.get((dkey, mvcc_gen), 0)


# -- Dictionary interning & row encoding helpers --------------------------------------


class _DictInterner:
    """Batch-friendly string interner against ``main._str_dict`` inside one write tx."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self._conn = connection
        self._cache: dict[str, int] = {}
        self._increments: Counter[int] = Counter()

    def preload(self, values: Iterable[str]) -> None:
        missing = sorted({v for v in values if v not in self._cache})
        if not missing:
            return
        for val, ident in select_in(
            self._conn, "SELECT val, id FROM main._str_dict WHERE val IN ({})", missing
        ):
            self._cache[str(val)] = int(ident)
        still_missing = [v for v in missing if v not in self._cache]
        if still_missing:
            insert_rows(
                self._conn,
                "main._str_dict (val, refs)",
                [(v, 0) for v in still_missing],
                verb="INSERT OR IGNORE",
            )
            for val, ident in select_in(
                self._conn, "SELECT val, id FROM main._str_dict WHERE val IN ({})", still_missing
            ):
                self._cache[str(val)] = int(ident)

    def lookup_only(self, values: Iterable[str]) -> dict[str, int]:
        missing = sorted({v for v in values if v not in self._cache})
        if missing:
            for val, ident in select_in(
                self._conn, "SELECT val, id FROM main._str_dict WHERE val IN ({})", missing
            ):
                self._cache[str(val)] = int(ident)
        return self._cache

    def intern(self, value: object) -> int | None:
        if value is None:
            return None
        text = str(value)
        ident = self._cache.get(text)
        if ident is None:
            self.preload((text,))
            ident = self._cache[text]
        self._increments[ident] += 1
        return ident

    def flush_increments(self) -> None:
        if not self._increments:
            return
        pairs = sorted(self._increments.items())
        execute_values(
            self._conn,
            "WITH inc(id, n) AS (VALUES {}) "
            "UPDATE main._str_dict SET refs = refs + "
            "(SELECT n FROM inc WHERE inc.id = _str_dict.id) "
            "WHERE id IN (SELECT id FROM inc)",
            pairs,
        )
        self._increments.clear()


def _encode_row_for_insert(
    spec: TableSpec, row: Sequence[Any], interner: _DictInterner, since_gen: int
) -> tuple[Any, ...]:
    out: list[Any] = [since_gen, None]
    for col, val in zip(spec.columns, row, strict=True):
        if col.encoding == "dict":
            out.append(interner.intern(val))
        elif col.encoding == "sha256_blob":
            out.append(_encode_sha256_blob(val))
        else:
            out.append(val)
    return tuple(out)


def _encode_pk_for_delete(
    spec: TableSpec, pk: Sequence[Any], lookup: Mapping[str, int]
) -> tuple[Any, ...] | None:
    out: list[Any] = []
    for k_idx, val in zip(spec.pk_indices, pk, strict=True):
        col = spec.columns[k_idx]
        if col.encoding == "dict":
            ident = lookup.get(str(val))
            if ident is None:
                return None
            out.append(ident)
        elif col.encoding == "sha256_blob":
            out.append(_encode_sha256_blob(val))
        else:
            out.append(val)
    return tuple(out)


# -- Logical digest computation over MVCC TEMP VIEWs ----------------------------------


def compute_mvcc_table_sums(connection: sqlite3.Connection, *, prefix: str = "temp.") -> TableSums:
    specs, _by_name, _lookup, _names = mvcc_schema_specs()
    sums: TableSums = {}
    for spec in specs:
        count = 0
        total = 0
        for row in connection.execute(f"SELECT * FROM {prefix}{spec.name}"):
            total += row_term(spec.name, tuple(row))
            count += 1
        sums[spec.name] = (count, total & _LOGICAL_SUM_MASK)
    return sums


def read_mvcc_accumulators(connection: sqlite3.Connection) -> TableSums:
    return {
        str(name): (int(count), int.from_bytes(total, "little"))
        for name, count, total in connection.execute(
            "SELECT table_name, row_count, row_sum FROM main.logical_accumulators"
        )
    }


def write_mvcc_accumulators(
    connection: sqlite3.Connection,
    sums: Mapping[str, tuple[int, int]],
    *,
    changed_tables: Collection[str] | None = None,
) -> None:
    if changed_tables is None:
        connection.execute("DELETE FROM main.logical_accumulators")
        items = sorted(sums.items())
    else:
        ordered = sorted(changed_tables)
        if not ordered:
            return
        items = [(name, sums[name]) for name in ordered]
    insert_rows(
        connection,
        "main.logical_accumulators",
        [
            (name, count, total.to_bytes(_LOGICAL_SUM_BYTES, "little"))
            for name, (count, total) in items
        ],
        suffix=(
            " ON CONFLICT(table_name) DO UPDATE SET "
            "row_count=excluded.row_count, row_sum=excluded.row_sum"
        ),
    )


def mvcc_logical_digest_from_sums(sums: TableSums) -> LogicalDigest:
    return logical_digest_from_reference(sums)


def _row_counts_from_mvcc_sums(sums: Mapping[str, tuple[int, int]]) -> dict[str, int]:
    counts = {name: count for name, (count, _total) in sums.items()}
    counts["assembler_metadata"] = 1
    counts["generation_metadata"] = 1
    counts["tree_inventory"] = 1
    counts["logical_accumulators"] = len(sums)
    return dict(sorted(counts.items(), key=lambda item: item[0].encode("utf-8")))


# -- Staged MVCC delta (computed read-only during prebuild, committed on publish) -----


@dataclass(frozen=True)
class StagedMVCCDelta:
    base_gen: int | None  # None indicates a full cold replacement generation
    new_gen: int
    sequence: int | None
    instance_id: str
    git_object_format: str
    git_oid: str
    semantic_root: str
    generation_root: str
    compiler_digest: str
    schema_version: int
    assembler_implementation: str
    contract_version: int
    file_count: int
    byte_total: int
    logical_digest: str
    row_counts: dict[str, int]
    # table_name -> tuple of natural PK tuples to close (until_gen = new_gen)
    deleted_pks: Mapping[str, tuple[tuple[Any, ...], ...]]
    # table_name -> tuple of full decoded logical rows to insert (since_gen = new_gen)
    inserted_rows: Mapping[str, tuple[tuple[Any, ...], ...]]
    # Updated sums for ONLY changed tables (or all tables when base_gen is None)
    updated_sums: Mapping[str, tuple[int, int]]
    full_reset: bool = False

    def to_bytes(self) -> bytes:
        def _enc_val(v: Any) -> Any:
            if isinstance(v, bytes):
                return {_SQL_BYTES_TAG: v.hex()}
            return v

        def _enc_rows(rows: Iterable[Sequence[Any]]) -> list[list[Any]]:
            return [[_enc_val(x) for x in r] for r in rows]

        payload = {
            "v": MVCC_FORMAT_VERSION,
            "base_gen": self.base_gen,
            "new_gen": self.new_gen,
            "sequence": self.sequence,
            "instance_id": self.instance_id,
            "git_object_format": self.git_object_format,
            "git_oid": self.git_oid,
            "semantic_root": self.semantic_root,
            "generation_root": self.generation_root,
            "compiler_digest": self.compiler_digest,
            "schema_version": self.schema_version,
            "assembler_implementation": self.assembler_implementation,
            "contract_version": self.contract_version,
            "file_count": self.file_count,
            "byte_total": self.byte_total,
            "logical_digest": self.logical_digest,
            "row_counts": self.row_counts,
            "deleted_pks": {k: _enc_rows(v) for k, v in sorted(self.deleted_pks.items())},
            "inserted_rows": {k: _enc_rows(v) for k, v in sorted(self.inserted_rows.items())},
            "updated_sums": {
                k: [cnt, total.to_bytes(_LOGICAL_SUM_BYTES, "little").hex()]
                for k, (cnt, total) in sorted(self.updated_sums.items())
            },
            "full_reset": self.full_reset,
        }
        return canonical_json(payload).encode("utf-8")

    @classmethod
    def from_bytes(cls, data: bytes) -> StagedMVCCDelta:
        def _dec_val(v: Any) -> Any:
            if isinstance(v, dict) and len(v) == 1 and _SQL_BYTES_TAG in v:
                return bytes.fromhex(v[_SQL_BYTES_TAG])
            return v

        def _dec_rows(rows: list[list[Any]]) -> tuple[tuple[Any, ...], ...]:
            return tuple(tuple(_dec_val(x) for x in r) for r in rows)

        raw = json.loads(data.decode("utf-8"))
        if raw.get("v") != MVCC_FORMAT_VERSION:
            raise ProjectionIntegrityError("staged MVCC delta version is unsupported")
        return cls(
            base_gen=raw["base_gen"],
            new_gen=int(raw["new_gen"]),
            sequence=raw["sequence"],
            instance_id=str(raw["instance_id"]),
            git_object_format=str(raw["git_object_format"]),
            git_oid=str(raw["git_oid"]),
            semantic_root=str(raw["semantic_root"]),
            generation_root=str(raw["generation_root"]),
            compiler_digest=str(raw["compiler_digest"]),
            schema_version=int(raw["schema_version"]),
            assembler_implementation=str(raw["assembler_implementation"]),
            contract_version=int(raw["contract_version"]),
            file_count=int(raw["file_count"]),
            byte_total=int(raw["byte_total"]),
            logical_digest=str(raw["logical_digest"]),
            row_counts={str(k): int(v) for k, v in raw["row_counts"].items()},
            deleted_pks={str(k): _dec_rows(v) for k, v in raw["deleted_pks"].items()},
            inserted_rows={str(k): _dec_rows(v) for k, v in raw["inserted_rows"].items()},
            updated_sums={
                str(k): (int(pair[0]), int.from_bytes(bytes.fromhex(pair[1]), "little"))
                for k, pair in raw["updated_sums"].items()
            },
            full_reset=bool(raw.get("full_reset", False)),
        )


# -- Read-only TEMP shadow delta recorder for typed_sqlite.replace_rows ---------------

_SAVEPOINT_RE = re.compile(r"^SAVEPOINT\s+([A-Za-z_][A-Za-z0-9_]*)$", re.IGNORECASE)
_RELEASE_RE = re.compile(r"^RELEASE\s+(?:SAVEPOINT\s+)?([A-Za-z_][A-Za-z0-9_]*)$", re.IGNORECASE)
_ROLLBACK_TO_RE = re.compile(
    r"^ROLLBACK\s+(?:TRANSACTION\s+)?TO\s+(?:SAVEPOINT\s+)?([A-Za-z_][A-Za-z0-9_]*)$",
    re.IGNORECASE,
)
_INSERT_HEAD_RE = re.compile(
    r"^INSERT\s+(OR\s+IGNORE\s+)?INTO\s+(?:main\.)?([A-Za-z_][A-Za-z0-9_]*)"
    r"(?:\s*\(([^)]+)\))?\s+(.+)$",
    re.IGNORECASE | re.DOTALL,
)
_UPDATE_HEAD_RE = re.compile(
    r"^(?:(WITH\s+.+?)\s+)?UPDATE\s+(?:main\.)?([A-Za-z_][A-Za-z0-9_]*)\s+SET\s+(.+)$",
    re.IGNORECASE | re.DOTALL,
)


def _count_qmarks(sql: str) -> int:
    """Count ``?`` bind parameters outside single/double quotes and SQL comments."""
    count = 0
    i = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        if ch == "'":
            i += 1
            while i < n:
                if sql[i] == "'":
                    if i + 1 < n and sql[i + 1] == "'":
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
        elif ch == '"':
            i += 1
            while i < n:
                if sql[i] == '"':
                    if i + 1 < n and sql[i + 1] == '"':
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
        elif ch == "-" and i + 1 < n and sql[i + 1] == "-":
            end = sql.find("\n", i + 2)
            i = n if end == -1 else end + 1
        elif ch == "/" and i + 1 < n and sql[i + 1] == "*":
            end = sql.find("*/", i + 2)
            i = n if end == -1 else end + 2
        elif ch == "?":
            count += 1
            i += 1
        else:
            i += 1
    return count


def _find_top_level_keyword(sql: str, keyword: str, start: int = 0) -> int:
    """Find ``keyword`` at parenthesis depth 0 outside quotes/comments, else -1."""
    target = keyword.upper()
    tlen = len(target)
    i = start
    n = len(sql)
    depth = 0
    while i < n:
        ch = sql[i]
        if ch == "'":
            i += 1
            while i < n:
                if sql[i] == "'":
                    if i + 1 < n and sql[i + 1] == "'":
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
        elif ch == '"':
            i += 1
            while i < n:
                if sql[i] == '"':
                    if i + 1 < n and sql[i + 1] == '"':
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
        elif ch == "-" and i + 1 < n and sql[i + 1] == "-":
            end = sql.find("\n", i + 2)
            i = n if end == -1 else end + 1
        elif ch == "/" and i + 1 < n and sql[i + 1] == "*":
            end = sql.find("*/", i + 2)
            i = n if end == -1 else end + 2
        elif ch == "(":
            depth += 1
            i += 1
        elif ch == ")":
            depth -= 1
            i += 1
        elif depth == 0 and sql[i : i + tlen].upper() == target:
            before_ok = i == 0 or not (sql[i - 1].isalnum() or sql[i - 1] == "_")
            after_ok = i + tlen == n or not (sql[i + tlen].isalnum() or sql[i + tlen] == "_")
            if before_ok and after_ok:
                return i
            i += 1
        else:
            i += 1
    return -1


def _split_cte_prefix(sql: str) -> tuple[str | None, str]:
    """If ``sql`` starts with ``WITH ...``, split off the CTE header before the DML verb."""
    stripped = sql.lstrip()
    if not re.match(r"^WITH\b", stripped, re.IGNORECASE):
        return None, stripped
    # Walk depth-0 tokens to locate the main SELECT / INSERT / UPDATE / DELETE.
    i = 4
    n = len(stripped)
    depth = 0
    while i < n:
        ch = stripped[i]
        if ch == "'":
            i += 1
            while i < n:
                if stripped[i] == "'":
                    if i + 1 < n and stripped[i + 1] == "'":
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
        elif ch == '"':
            i += 1
            while i < n:
                if stripped[i] == '"':
                    if i + 1 < n and stripped[i + 1] == '"':
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
        elif ch == "(":
            depth += 1
            i += 1
        elif ch == ")":
            depth -= 1
            i += 1
        elif depth == 0 and (ch.isalpha() or ch == "_"):
            j = i + 1
            while j < n and (stripped[j].isalnum() or stripped[j] == "_"):
                j += 1
            word = stripped[i:j].upper()
            if word in ("SELECT", "INSERT", "UPDATE", "DELETE"):
                return stripped[:i].strip(), stripped[i:].strip()
            i = j
        else:
            i += 1
    return None, stripped


def _replace_table_qualifier(sql: str, old_name: str, new_name: str) -> str:
    """Replace ``old_name.<col>`` with ``new_name.<col>`` outside string literals."""
    pattern = re.compile(
        r"'(?:''|[^'])*'|\"(?:\"\"|[^\"])*\"|\b" + re.escape(old_name) + r"\.(?=[A-Za-z_])"
    )
    return pattern.sub(
        lambda m: m.group(0) if m.group(0)[0] in ("'", '"') else f"{new_name}.",
        sql,
    )


def _kind_of_subject_path(subject_path: str) -> str:
    if subject_path.startswith("subjects/"):
        rest = subject_path[9:]
        slash = rest.find("/")
        if slash > 0:
            return rest[:slash]
    return ""


class _MVCCDeltaConnection:
    """Runs ``typed_sqlite.replace_rows`` against a read-only MVCC snapshot using TEMP buffers.

    Never writes to ``main`` (``projection.sqlite3`` stays ``?mode=ro``), keeping
    ``prebuild`` completely free of write locks and lost-CAS mutations.
    """

    def __init__(self, raw: sqlite3.Connection, *, mvcc_gen: int, head_fast_path: bool) -> None:
        self._raw = raw
        self._mvcc_gen = mvcc_gen
        self._head_fast_path = head_fast_path
        specs, by_name, lookup_template, _names = mvcc_schema_specs()
        self._specs = specs
        self._by_name = by_name
        self._lookup_template = lookup_template
        self._buffered: set[str] = set()
        self._savepoints: list[tuple[str, frozenset[str]]] = []
        # Install _base_<T> views and pass-through <T> views initially.
        _install_temp_views(raw, mvcc_gen=mvcc_gen, head_fast_path=head_fast_path, prefix="_base_")
        for spec in specs:
            raw.execute(f"CREATE TEMP VIEW {spec.name} AS SELECT * FROM temp._base_{spec.name}")
        raw.execute("CREATE TEMP VIEW artifact_lookup AS " + lookup_template.format(prefix=""))
        for meta in _METADATA_VIEW_NAMES:
            raw.execute(f"CREATE TEMP VIEW {meta} AS SELECT * FROM temp._base_{meta}")

    def _ensure_buffered(self, table: str) -> TableSpec:
        spec = self._by_name[table]
        if table in self._buffered:
            return spec
        self._raw.execute(spec.temp_buf_sql)
        self._raw.execute(spec.temp_tomb_sql)
        self._raw.execute(f"DROP VIEW IF EXISTS temp.{table}")
        tomb_match = " AND ".join(f"_d.{k} = _b.{k}" for k in spec.pk_columns)
        self._raw.execute(
            f"CREATE TEMP VIEW {table} AS "
            f"SELECT _b.* FROM temp._base_{table} AS _b "
            f"WHERE NOT EXISTS (SELECT 1 FROM temp._tomb_{table} AS _d WHERE {tomb_match}) "
            f"UNION ALL SELECT * FROM temp._buf_{table}"
        )
        self._buffered.add(table)
        return spec

    def _pull_pks_from_base(self, spec: TableSpec, pks: Sequence[tuple[Any, ...]]) -> None:
        unique_pks = list(dict.fromkeys(pks))
        if not unique_pks:
            return
        kcols = ", ".join(spec.pk_columns)
        if len(spec.pk_columns) == 1:
            k = spec.pk_columns[0]
            flat = [pk[0] for pk in unique_pks]
            rows = select_in(
                self._raw,
                f"SELECT _b.* FROM temp._base_{spec.name} AS _b "
                f"WHERE _b.{k} IN ({{}}) "
                f"AND NOT EXISTS "
                f"(SELECT 1 FROM temp._tomb_{spec.name} AS _d WHERE _d.{k} = _b.{k})",
                flat,
            )
        else:
            match_w = " AND ".join(f"_w.{k} = _b.{k}" for k in spec.pk_columns)
            match_d = " AND ".join(f"_d.{k} = _b.{k}" for k in spec.pk_columns)
            rows = execute_values(
                self._raw,
                f"WITH _w({kcols}) AS (VALUES {{}}) "
                f"SELECT _b.* FROM _w "
                f"CROSS JOIN temp._base_{spec.name} AS _b ON {match_w} "
                f"WHERE NOT EXISTS (SELECT 1 FROM temp._tomb_{spec.name} AS _d WHERE {match_d})",
                unique_pks,
            )
        if rows:
            raw_rows = [tuple(r) for r in rows]
            insert_rows(self._raw, f"temp._buf_{spec.name}", raw_rows, verb="INSERT OR IGNORE")
            insert_rows(
                self._raw,
                f"temp._tomb_{spec.name}",
                [tuple(r[i] for i in spec.pk_indices) for r in raw_rows],
                verb="INSERT OR IGNORE",
            )

    def _assert_pks_absent_from_base(self, spec: TableSpec, pks: Sequence[tuple[Any, ...]]) -> None:
        unique_pks = list(dict.fromkeys(pks))
        if not unique_pks:
            return
        if len(spec.pk_columns) == 1:
            k = spec.pk_columns[0]
            found = select_in(
                self._raw,
                f"SELECT 1 FROM temp._base_{spec.name} AS _b "
                f"WHERE _b.{k} IN ({{}}) "
                f"AND NOT EXISTS "
                f"(SELECT 1 FROM temp._tomb_{spec.name} AS _d WHERE _d.{k} = _b.{k}) "
                "LIMIT 1",
                [pk[0] for pk in unique_pks],
            )
        else:
            kcols = ", ".join(spec.pk_columns)
            match_w = " AND ".join(f"_w.{k} = _b.{k}" for k in spec.pk_columns)
            match_d = " AND ".join(f"_d.{k} = _b.{k}" for k in spec.pk_columns)
            found = execute_values(
                self._raw,
                f"WITH _w({kcols}) AS (VALUES {{}}) "
                f"SELECT 1 FROM _w CROSS JOIN temp._base_{spec.name} AS _b ON {match_w} "
                f"WHERE NOT EXISTS (SELECT 1 FROM temp._tomb_{spec.name} AS _d WHERE {match_d}) "
                "LIMIT 1",
                unique_pks,
            )
        if found:
            raise sqlite3.IntegrityError(f"UNIQUE constraint failed: {spec.name}")

    def execute(self, sql: str, parameters: Any = (), /) -> sqlite3.Cursor:
        stripped = sql.strip()
        params = tuple(parameters) if not isinstance(parameters, tuple) else parameters

        sp = _SAVEPOINT_RE.fullmatch(stripped)
        if sp is not None:
            self._savepoints.append((sp.group(1).lower(), frozenset(self._buffered)))
            return self._raw.execute(stripped)
        rel = _RELEASE_RE.fullmatch(stripped)
        if rel is not None:
            name = rel.group(1).lower()
            while self._savepoints:
                top_name, _snap = self._savepoints.pop()
                if top_name == name:
                    break
            return self._raw.execute(stripped)
        rb = _ROLLBACK_TO_RE.fullmatch(stripped)
        if rb is not None:
            name = rb.group(1).lower()
            for idx in range(len(self._savepoints) - 1, -1, -1):
                if self._savepoints[idx][0] == name:
                    self._buffered = set(self._savepoints[idx][1])
                    del self._savepoints[idx + 1 :]
                    break
            return self._raw.execute(stripped)

        cte_prefix, body = _split_cte_prefix(stripped)
        lead = body.split(None, 1)[0].upper() if body else ""
        if lead == "DELETE":
            return self._exec_delete(cte_prefix, body, params)
        if lead == "INSERT":
            assert cte_prefix is None, f"unexpected WITH ... INSERT: {sql}"
            return self._exec_insert(body, params)
        if lead == "UPDATE":
            return self._exec_update(cte_prefix, body, params)
        return self._raw.execute(rewrite_mvcc_read_sql(sql), params)

    def executemany(self, sql: str, seq_of_parameters: Iterable[Any], /) -> sqlite3.Cursor:
        cursor = self._raw.cursor()
        for item in seq_of_parameters:
            cursor = self.execute(sql, item)
        return cursor

    def _exec_delete(
        self, cte_prefix: str | None, body: str, params: tuple[Any, ...]
    ) -> sqlite3.Cursor:
        match = re.fullmatch(
            r"DELETE\s+FROM\s+(?:main\.)?([A-Za-z_][A-Za-z0-9_]*)(?:\s+WHERE\s+(.+))?",
            body,
            re.IGNORECASE | re.DOTALL,
        )
        assert match is not None, f"unhandled DELETE SQL: {body}"
        table = match.group(1)
        where = match.group(2)
        spec = self._ensure_buffered(table)
        prefix_sql = f"{rewrite_mvcc_read_sql(cte_prefix)} " if cte_prefix else ""
        pk_select = ", ".join(f"_base_{table}.{k}" for k in spec.pk_columns)
        if where is not None:
            where_rw = rewrite_mvcc_read_sql(where)
            where_base = _replace_table_qualifier(where_rw, table, f"_base_{table}")
            where_buf = _replace_table_qualifier(where_rw, table, f"_buf_{table}")
            self._raw.execute(
                f"{prefix_sql}INSERT OR IGNORE INTO temp._tomb_{table} "
                f"SELECT {pk_select} FROM temp._base_{table} WHERE {where_base}",
                params,
            )
            return self._raw.execute(
                f"{prefix_sql}DELETE FROM _buf_{table} WHERE {where_buf}",
                params,
            )
        self._raw.execute(
            f"{prefix_sql}INSERT OR IGNORE INTO temp._tomb_{table} "
            f"SELECT {pk_select} FROM temp._base_{table}",
            params,
        )
        return self._raw.execute(f"{prefix_sql}DELETE FROM _buf_{table}", params)

    def _exec_insert(self, body: str, params: tuple[Any, ...]) -> sqlite3.Cursor:
        match = _INSERT_HEAD_RE.fullmatch(body)
        assert match is not None, f"unhandled INSERT SQL: {body}"
        or_ignore = bool(match.group(1))
        table = match.group(2)
        col_list_raw = match.group(3)
        rest = match.group(4).strip()
        spec = self._ensure_buffered(table)

        if col_list_raw is not None:
            cols = tuple(c.strip().strip('"') for c in col_list_raw.split(","))
            col_clause = f" ({', '.join(cols)})"
        else:
            cols = tuple(c.name for c in spec.columns)
            col_clause = ""
        pk_pos_in_cols = tuple(cols.index(k) for k in spec.pk_columns)

        conflict_clause = ""
        source_sql = rest
        search_from = 0
        while True:
            on_idx = _find_top_level_keyword(rest, "ON", search_from)
            if on_idx == -1:
                break
            after_on = rest[on_idx + 2 :].lstrip()
            if re.match(r"^CONFLICT\b", after_on, re.IGNORECASE):
                source_sql = rest[:on_idx].strip()
                conflict_clause = " " + _replace_table_qualifier(
                    rewrite_mvcc_read_sql(rest[on_idx:].strip()),
                    table,
                    f"_buf_{table}",
                )
                break
            search_from = on_idx + 2

        n_src = _count_qmarks(source_sql)
        src_params = params[:n_src]
        conflict_params = params[n_src:]
        source_rw = rewrite_mvcc_read_sql(source_sql)

        # Evaluate incoming rows once when SELECT or VALUES contains expressions.
        if source_rw.upper().startswith("SELECT"):
            candidate_rows = [tuple(r) for r in self._raw.execute(source_rw, src_params).fetchall()]
            if not candidate_rows:
                return self._raw.cursor()
            pks = [tuple(r[i] for i in pk_pos_in_cols) for r in candidate_rows]
            if or_ignore or conflict_clause:
                self._pull_pks_from_base(spec, pks)
            else:
                self._assert_pks_absent_from_base(spec, pks)
            verb = "INSERT OR IGNORE" if or_ignore else "INSERT"
            if conflict_params:
                width = len(cols)
                marks = "(" + ",".join("?" * width) + ")"
                return self._raw.execute(
                    f"{verb} INTO temp._buf_{table}{col_clause} VALUES "
                    + ",".join(marks for _ in candidate_rows)
                    + conflict_clause,
                    [v for r in candidate_rows for v in r] + list(conflict_params),
                )
            insert_rows(
                self._raw,
                f"temp._buf_{table}{col_clause}",
                candidate_rows,
                verb=verb,
                suffix=conflict_clause,
            )
            return self._raw.cursor()

        # VALUES (...) branch: evaluate incoming PKs via SQLite if literals are mixed with '?'.
        if source_rw.upper().startswith("VALUES"):
            width = len(cols)
            if len(src_params) % width == 0 and _is_pure_qmark_values(source_rw, width):
                pks = [
                    tuple(src_params[offset + i] for i in pk_pos_in_cols)
                    for offset in range(0, len(src_params), width)
                ]
            else:
                eval_rows = self._raw.execute(source_rw, src_params).fetchall()
                pks = [tuple(r[i] for i in pk_pos_in_cols) for r in eval_rows]
            if or_ignore or conflict_clause:
                self._pull_pks_from_base(spec, pks)
            else:
                self._assert_pks_absent_from_base(spec, pks)
            verb = "INSERT OR IGNORE" if or_ignore else "INSERT"
            return self._raw.execute(
                f"{verb} INTO temp._buf_{table}{col_clause} {source_rw}{conflict_clause}",
                params,
            )

        raise AssertionError(f"unhandled INSERT source: {body}")

    def _exec_update(
        self, cte_prefix: str | None, body: str, params: tuple[Any, ...]
    ) -> sqlite3.Cursor:
        match = _UPDATE_HEAD_RE.fullmatch(body)
        assert match is not None, f"unhandled UPDATE SQL: {body}"
        if cte_prefix is None and match.group(1) is not None:
            cte_prefix = match.group(1)
        table = match.group(2)
        tail = match.group(3).strip()
        spec = self._ensure_buffered(table)

        from_idx = _find_top_level_keyword(tail, "FROM")
        where_idx = _find_top_level_keyword(tail, "WHERE")
        if from_idx != -1 and (where_idx == -1 or from_idx < where_idx):
            set_clause = tail[:from_idx].strip()
            if where_idx != -1:
                from_clause = tail[from_idx + 4 : where_idx].strip()
                where_clause: str | None = tail[where_idx + 5 :].strip()
            else:
                from_clause = tail[from_idx + 4 :].strip()
                where_clause = None
        else:
            from_clause = None
            if where_idx != -1:
                set_clause = tail[:where_idx].strip()
                where_clause = tail[where_idx + 5 :].strip()
            else:
                set_clause = tail
                where_clause = None

        n_cte = _count_qmarks(cte_prefix) if cte_prefix else 0
        n_set = _count_qmarks(set_clause)
        pull_params = params[:n_cte] + params[n_cte + n_set :]

        prefix_sql = f"{rewrite_mvcc_read_sql(cte_prefix)} " if cte_prefix else ""
        from_sql = f"temp._base_{table}"
        if from_clause is not None:
            from_sql += f", {rewrite_mvcc_read_sql(from_clause)}"
        tomb_match = " AND ".join(f"_d.{k} = _base_{table}.{k}" for k in spec.pk_columns)
        not_tomb = f"NOT EXISTS (SELECT 1 FROM temp._tomb_{table} AS _d WHERE {tomb_match})"
        if where_clause is not None:
            where_rw = rewrite_mvcc_read_sql(where_clause)
            where_base = _replace_table_qualifier(where_rw, table, f"_base_{table}")
            pull_buf_where = f"({where_base}) AND {not_tomb}"
            pull_tomb_where = where_base
            upd_where = f" WHERE {_replace_table_qualifier(where_rw, table, f'_buf_{table}')}"
        else:
            pull_buf_where = not_tomb
            pull_tomb_where = "1"
            upd_where = ""

        pk_select = ", ".join(f"_base_{table}.{k}" for k in spec.pk_columns)
        self._raw.execute(
            f"{prefix_sql}INSERT OR IGNORE INTO temp._buf_{table} "
            f"SELECT _base_{table}.* FROM {from_sql} WHERE {pull_buf_where}",
            pull_params,
        )
        self._raw.execute(
            f"{prefix_sql}INSERT OR IGNORE INTO temp._tomb_{table} "
            f"SELECT {pk_select} FROM {from_sql} WHERE {pull_tomb_where}",
            pull_params,
        )
        set_buf = _replace_table_qualifier(
            rewrite_mvcc_read_sql(set_clause), table, f"_buf_{table}"
        )
        upd_from = f" FROM {rewrite_mvcc_read_sql(from_clause)}" if from_clause is not None else ""
        return self._raw.execute(
            f"{prefix_sql}UPDATE _buf_{table} SET {set_buf}{upd_from}{upd_where}",
            params,
        )

    def finalize_delta(
        self, parent_sums: TableSums
    ) -> tuple[
        dict[str, tuple[tuple[Any, ...], ...]],
        dict[str, tuple[tuple[Any, ...], ...]],
        TableSums,
        frozenset[str],
    ]:
        """Compute exact net deletions, insertions, counter table deltas, FKs, and sums."""
        deleted_rows_by_table: dict[str, dict[tuple[Any, ...], tuple[Any, ...]]] = {}
        inserted_rows_by_table: dict[str, dict[tuple[Any, ...], tuple[Any, ...]]] = {}

        for table in sorted(self._buffered):
            if table in _COUNTER_TABLES:
                continue
            spec = self._by_name[table]
            tomb_match = " AND ".join(f"_d.{k} = _b.{k}" for k in spec.pk_columns)
            old_rows = {
                tuple(r[i] for i in spec.pk_indices): tuple(r)
                for r in self._raw.execute(
                    f"SELECT _b.* FROM temp._tomb_{table} AS _d "
                    f"CROSS JOIN temp._base_{table} AS _b ON {tomb_match}"
                )
            }
            new_rows = {
                tuple(r[i] for i in spec.pk_indices): tuple(r)
                for r in self._raw.execute(f"SELECT * FROM temp._buf_{table}")
            }
            dels: dict[tuple[Any, ...], tuple[Any, ...]] = {}
            ins: dict[tuple[Any, ...], tuple[Any, ...]] = {}
            for pk, old_row in old_rows.items():
                new_row = new_rows.get(pk)
                if new_row is None:
                    dels[pk] = old_row
                elif new_row != old_row:
                    dels[pk] = old_row
                    ins[pk] = new_row
            for pk, new_row in new_rows.items():
                if pk not in old_rows:
                    ins[pk] = new_row
            if dels:
                deleted_rows_by_table[table] = dels
            if ins:
                inserted_rows_by_table[table] = ins

        # Derive the 8 trigger-maintained counter tables strictly from net deltas.
        self._apply_counter_deltas(deleted_rows_by_table, inserted_rows_by_table)

        # Verify foreign keys and secondary UNIQUE constraints on changed rows only.
        self._verify_delta_foreign_keys(deleted_rows_by_table, inserted_rows_by_table)
        self._verify_delta_uniques(inserted_rows_by_table)

        sums = dict(parent_sums)
        changed_tables: set[str] = set()
        deleted_pks: dict[str, tuple[tuple[Any, ...], ...]] = {}
        inserted_rows: dict[str, tuple[tuple[Any, ...], ...]] = {}

        for table in sorted(set(deleted_rows_by_table) | set(inserted_rows_by_table)):
            if table not in sums:
                raise ProjectionIntegrityError(
                    f"parent MVCC projection has no logical sum for table {table}"
                )
            dels = deleted_rows_by_table.get(table, {})
            ins = inserted_rows_by_table.get(table, {})
            count, total = sums[table]
            for old_row in dels.values():
                count -= 1
                total -= row_term(table, old_row)
            for new_row in ins.values():
                count += 1
                total += row_term(table, new_row)
            if count < 0:
                raise ProjectionIntegrityError(f"MVCC row delta removes absent rows from {table}")
            sums[table] = (count, total & _LOGICAL_SUM_MASK)
            changed_tables.add(table)
            if dels:
                deleted_pks[table] = tuple(dels.keys())
            if ins:
                inserted_rows[table] = tuple(ins.values())

        return deleted_pks, inserted_rows, sums, frozenset(changed_tables)

    def _diff_counter_table(
        self,
        table: str,
        deltas: Mapping[tuple[Any, ...], int],
        deleted_rows_by_table: dict[str, dict[tuple[Any, ...], tuple[Any, ...]]],
        inserted_rows_by_table: dict[str, dict[tuple[Any, ...], tuple[Any, ...]]],
        *,
        singleton: bool = False,
    ) -> None:
        moved = {k: d for k, d in deltas.items() if d != 0}
        if not moved:
            return
        spec = self._by_name[table]
        current: dict[tuple[Any, ...], int] = {}
        if singleton:
            row = self._raw.execute(
                f"SELECT amount FROM temp._base_{table} WHERE singleton = 1"
            ).fetchone()
            if row is not None:
                current[(1,)] = int(row[0])
        else:
            kcols = ", ".join(spec.pk_columns)
            match_w = " AND ".join(f"_w.{k} = _b.{k}" for k in spec.pk_columns)
            for row in execute_values(
                self._raw,
                f"WITH _w({kcols}) AS (VALUES {{}}) "
                f"SELECT {', '.join(f'_b.{c.name}' for c in spec.columns)} "
                f"FROM _w CROSS JOIN temp._base_{table} AS _b ON {match_w}",
                list(moved.keys()),
            ):
                pk = tuple(row[: len(spec.pk_columns)])
                current[pk] = int(row[-1])
        dels: dict[tuple[Any, ...], tuple[Any, ...]] = {}
        ins: dict[tuple[Any, ...], tuple[Any, ...]] = {}
        for pk, delta in sorted(moved.items()):
            old_val = current.get(pk, 0)
            new_val = old_val + delta
            if new_val < 0:
                raise ProjectionIntegrityError(f"counter table {table} count fell below zero")
            if old_val > 0:
                dels[pk] = (*pk, old_val)
            if new_val > 0:
                ins[pk] = (*pk, new_val)
        if dels:
            deleted_rows_by_table[table] = dels
        if ins:
            inserted_rows_by_table[table] = ins

    def _apply_counter_deltas(
        self,
        deleted_rows_by_table: dict[str, dict[tuple[Any, ...], tuple[Any, ...]]],
        inserted_rows_by_table: dict[str, dict[tuple[Any, ...], tuple[Any, ...]]],
    ) -> None:
        # 1. query_subject_counts(subject_kind, lifecycle, amount)
        if "subjects" in deleted_rows_by_table or "subjects" in inserted_rows_by_table:
            s_spec = self._by_name["subjects"]
            i_kind = s_spec.col_index["subject_kind"]
            i_lc = s_spec.col_index["lifecycle"]
            s_delta: Counter[tuple[Any, ...]] = Counter()
            for r in deleted_rows_by_table.get("subjects", {}).values():
                s_delta[(r[i_kind], r[i_lc])] -= 1
            for r in inserted_rows_by_table.get("subjects", {}).values():
                s_delta[(r[i_kind], r[i_lc])] += 1
            self._diff_counter_table(
                "query_subject_counts", s_delta, deleted_rows_by_table, inserted_rows_by_table
            )

        # 2. predicate_subjects(predicate, subject_path, claims) & predicate_counts
        if "claims" in deleted_rows_by_table or "claims" in inserted_rows_by_table:
            c_spec = self._by_name["claims"]
            i_lc = c_spec.col_index["lifecycle"]
            i_pred = c_spec.col_index["predicate"]
            i_sp = c_spec.col_index["subject_path"]
            ps_delta: Counter[tuple[str, str]] = Counter()
            for r in deleted_rows_by_table.get("claims", {}).values():
                if r[i_lc] == "live":
                    ps_delta[(str(r[i_pred]), str(r[i_sp]))] -= 1
            for r in inserted_rows_by_table.get("claims", {}).values():
                if r[i_lc] == "live":
                    ps_delta[(str(r[i_pred]), str(r[i_sp]))] += 1
            moved_ps = {k: d for k, d in ps_delta.items() if d != 0}
            if moved_ps:
                cur_ps: dict[tuple[str, str], int] = {}
                for pred, sp, cnt in execute_values(
                    self._raw,
                    "WITH _w(predicate, subject_path) AS (VALUES {}) "
                    "SELECT _b.predicate, _b.subject_path, _b.claims "
                    "FROM _w CROSS JOIN temp._base_predicate_subjects AS _b "
                    "ON _w.predicate = _b.predicate AND _w.subject_path = _b.subject_path",
                    list(moved_ps.keys()),
                ):
                    cur_ps[(str(pred), str(sp))] = int(cnt)
                ps_dels: dict[tuple[Any, ...], tuple[Any, ...]] = {}
                ps_ins: dict[tuple[Any, ...], tuple[Any, ...]] = {}
                pc_delta: dict[tuple[str, str], list[int]] = {}
                for (pred, sp), d in sorted(moved_ps.items()):
                    old_c = cur_ps.get((pred, sp), 0)
                    new_c = old_c + d
                    if new_c < 0:
                        raise ProjectionIntegrityError("predicate_subjects count fell below zero")
                    if old_c > 0:
                        ps_dels[(pred, sp)] = (pred, sp, old_c)
                    if new_c > 0:
                        ps_ins[(pred, sp)] = (pred, sp, new_c)
                    subj_d = (1 if old_c == 0 and new_c > 0 else 0) - (
                        1 if old_c > 0 and new_c == 0 else 0
                    )
                    pc_key = (_kind_of_subject_path(sp), pred)
                    entry = pc_delta.setdefault(pc_key, [0, 0])
                    entry[0] += d
                    entry[1] += subj_d
                if ps_dels:
                    deleted_rows_by_table["predicate_subjects"] = ps_dels
                if ps_ins:
                    inserted_rows_by_table["predicate_subjects"] = ps_ins
                moved_pc = {k: v for k, v in pc_delta.items() if v != [0, 0]}
                if moved_pc:
                    cur_pc: dict[tuple[str, str], tuple[int, int]] = {}
                    for sk, pred, cl, sb in execute_values(
                        self._raw,
                        "WITH _w(subject_kind, predicate) AS (VALUES {}) "
                        "SELECT _b.subject_kind, _b.predicate, _b.claims, _b.subjects "
                        "FROM _w CROSS JOIN temp._base_predicate_counts AS _b "
                        "ON _w.subject_kind = _b.subject_kind "
                        "AND _w.predicate = _b.predicate",
                        list(moved_pc.keys()),
                    ):
                        cur_pc[(str(sk), str(pred))] = (int(cl), int(sb))
                    pc_dels: dict[tuple[Any, ...], tuple[Any, ...]] = {}
                    pc_ins: dict[tuple[Any, ...], tuple[Any, ...]] = {}
                    for (sk, pred), (dc, ds) in sorted(moved_pc.items()):
                        oc, os_ = cur_pc.get((sk, pred), (0, 0))
                        nc, ns = oc + dc, os_ + ds
                        if nc < 0 or ns < 0 or ns > nc:
                            raise ProjectionIntegrityError("predicate_counts invariant violated")
                        if oc > 0:
                            pc_dels[(sk, pred)] = (sk, pred, oc, os_)
                        if nc > 0:
                            pc_ins[(sk, pred)] = (sk, pred, nc, ns)
                    if pc_dels:
                        deleted_rows_by_table["predicate_counts"] = pc_dels
                    if pc_ins:
                        inserted_rows_by_table["predicate_counts"] = pc_ins

        # 3. Simple singleton counts (capabilities, captures)
        for src_tbl, cnt_tbl in (
            ("capabilities", "capability_count"),
            ("captures", "capture_count"),
        ):
            if src_tbl in deleted_rows_by_table or src_tbl in inserted_rows_by_table:
                d = len(inserted_rows_by_table.get(src_tbl, ())) - len(
                    deleted_rows_by_table.get(src_tbl, ())
                )
                if d:
                    self._diff_counter_table(
                        cnt_tbl,
                        {(1,): d},
                        deleted_rows_by_table,
                        inserted_rows_by_table,
                        singleton=True,
                    )

        # 4. Live singleton counts (runbooks, sources)
        for src_tbl, cnt_tbl in (
            ("runbooks", "runbook_live_count"),
            ("sources", "source_live_count"),
        ):
            if src_tbl in deleted_rows_by_table or src_tbl in inserted_rows_by_table:
                i_lc = self._by_name[src_tbl].col_index["lifecycle"]
                d = sum(
                    1 for r in inserted_rows_by_table.get(src_tbl, {}).values() if r[i_lc] == "live"
                ) - sum(
                    1 for r in deleted_rows_by_table.get(src_tbl, {}).values() if r[i_lc] == "live"
                )
                if d:
                    self._diff_counter_table(
                        cnt_tbl,
                        {(1,): d},
                        deleted_rows_by_table,
                        inserted_rows_by_table,
                        singleton=True,
                    )

        # 5. trigger_aim_counts(target_kind, target, schedule_kind, amount)
        if "triggers" in deleted_rows_by_table or "triggers" in inserted_rows_by_table:
            t_spec = self._by_name["triggers"]
            i_lc = t_spec.col_index["lifecycle"]
            i_tk = t_spec.col_index["target_kind"]
            i_tg = t_spec.col_index["target"]
            i_sk = t_spec.col_index["schedule_kind"]
            t_delta: Counter[tuple[Any, ...]] = Counter()
            for r in deleted_rows_by_table.get("triggers", {}).values():
                if r[i_lc] == "live":
                    t_delta[(r[i_tk], r[i_tg], r[i_sk])] -= 1
            for r in inserted_rows_by_table.get("triggers", {}).values():
                if r[i_lc] == "live":
                    t_delta[(r[i_tk], r[i_tg], r[i_sk])] += 1
            self._diff_counter_table(
                "trigger_aim_counts", t_delta, deleted_rows_by_table, inserted_rows_by_table
            )

    def _verify_delta_foreign_keys(
        self,
        deleted_rows_by_table: Mapping[str, Mapping[tuple[Any, ...], tuple[Any, ...]]],
        inserted_rows_by_table: Mapping[str, Mapping[tuple[Any, ...], tuple[Any, ...]]],
    ) -> None:
        from cruxible_core.indexes.typed_state import OWNER_CODECS

        fk_edges: list[tuple[str, str, str, str]] = [
            (owner.table, "path", "members", "path") for owner in OWNER_CODECS
        ]
        fk_edges.extend(
            (
                ("principals", "path", "members", "path"),
                ("provider_operations", "source_identity", "providers", "identity"),
                ("claim_type_names", "source_identity", "claim_types", "identity"),
                ("claim_evidence_uses", "evidence_identity", "claim_evidence", "identity"),
                ("promotion_subjects", "promotion_identity", "exhaust_promotions", "identity"),
                ("captures", "source_ref_key", "source_references", "source_ref_key"),
                ("citation_uses", "capture_digest", "captures", "capture_digest"),
            )
        )
        for child, child_col, parent, parent_col in fk_edges:
            if child in inserted_rows_by_table:
                ci = self._by_name[child].col_index[child_col]
                vals = sorted(
                    {r[ci] for r in inserted_rows_by_table[child].values() if r[ci] is not None}
                )
                if vals:
                    present = {
                        row[0]
                        for row in select_in(
                            self._raw,
                            f"SELECT {parent_col} FROM temp.{parent} WHERE {parent_col} IN ({{}})",
                            vals,
                        )
                    }
                    if len(present) != len(vals):
                        raise sqlite3.IntegrityError(
                            f"FOREIGN KEY constraint failed: "
                            f"{child}.{child_col} -> {parent}.{parent_col}"
                        )
            if parent in deleted_rows_by_table:
                pi = self._by_name[parent].col_index[parent_col]
                gone = sorted(
                    {r[pi] for r in deleted_rows_by_table[parent].values() if r[pi] is not None}
                )
                # Exclude parent keys that were re-inserted in the same delta.
                if parent in inserted_rows_by_table:
                    reinserted = {r[pi] for r in inserted_rows_by_table[parent].values()}
                    gone = [v for v in gone if v not in reinserted]
                if gone:
                    dangling = select_in(
                        self._raw,
                        f"SELECT 1 FROM temp.{child} WHERE {child_col} IN ({{}}) LIMIT 1",
                        gone,
                    )
                    if dangling:
                        raise sqlite3.IntegrityError(
                            f"FOREIGN KEY constraint failed on delete: "
                            f"{parent}.{parent_col} <- {child}.{child_col}"
                        )

    def _verify_delta_uniques(
        self,
        inserted_rows_by_table: Mapping[str, Mapping[tuple[Any, ...], tuple[Any, ...]]],
    ) -> None:
        for table, ins in inserted_rows_by_table.items():
            spec = self._by_name[table]
            for ucols in spec.unique_column_sets:
                if len(ucols) == 1:
                    col = ucols[0]
                    ci = spec.col_index[col]
                    vals = [r[ci] for r in ins.values() if r[ci] is not None]
                    if len(vals) != len(set(vals)):
                        raise sqlite3.IntegrityError(f"UNIQUE constraint failed: {table}.{col}")
                    dups = select_in(
                        self._raw,
                        f"SELECT {col}, count(*) FROM temp.{table} WHERE {col} IN ({{}}) "
                        f"GROUP BY {col} HAVING count(*) > 1",
                        vals,
                    )
                    if dups:
                        raise sqlite3.IntegrityError(f"UNIQUE constraint failed: {table}.{col}")


def _is_pure_qmark_values(values_sql: str, width: int) -> bool:
    """True when ``values_sql`` is ``VALUES (?,?),(?,?)`` with pure ``?`` items."""
    body = values_sql[6:].strip()
    expected_tuple = "(" + ",".join("?" * width) + ")"
    if not body:
        return False
    # Fast exact check matching sql_batch.insert_rows format.
    step = len(expected_tuple) + 1
    if (len(body) + 1) % step != 0:
        return False
    count = (len(body) + 1) // step
    return body == ",".join([expected_tuple] * count)


# -- Core MVCC DB operations: initialize, prebuild, commit, bind, evict ---------------


def mvcc_database_path(publication_directory: Path) -> Path:
    return publication_directory / MVCC_DATABASE_FILE


def has_mvcc_database(publication_directory: Path) -> bool:
    path = mvcc_database_path(publication_directory)
    return path.is_file() and not path.is_symlink()


def mvcc_stage_dir_for_manifest(publication_directory: Path, manifest_name: str) -> Path:
    stem = manifest_name.removesuffix(".json").removeprefix("projection-")
    return publication_directory / f".stage-mvcc-{stem}"


def _emit_prebuild_checkpoint(
    crash_hook: Callable[[str], None] | None, phase: str, point: str
) -> None:
    if crash_hook is not None:
        crash_hook(f"{phase}:{point}")


def _write_canonical_file(path: Path, content: bytes, *, mode: int = 0o400) -> None:
    tmp = path.parent / f".{path.name}.{secrets.token_hex(8)}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        view = memoryview(content)
        while view:
            written = os.write(fd, view)
            if written <= 0:
                raise ProjectionPublicationError("projection manifest write made no progress")
            view = view[written:]
        os.fsync(fd)
    finally:
        os.close(fd)
    os.chmod(tmp, mode)
    os.replace(tmp, path)
    _fsync_directory(path.parent)


def _fsync_file(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _checkpoint_nonblocking(connection: sqlite3.Connection, *, vacuum_pages: int = 0) -> None:
    """Truncate the WAL when no reader pins it, without stalling on busy_timeout."""
    prev_timeout = connection.execute("PRAGMA busy_timeout").fetchone()[0]
    try:
        connection.execute("PRAGMA busy_timeout = 0")
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        if vacuum_pages > 0:
            connection.execute(f"PRAGMA incremental_vacuum({int(vacuum_pages)})")
    except sqlite3.OperationalError:
        pass
    finally:
        connection.execute(f"PRAGMA busy_timeout = {int(prev_timeout)}")


_MVCC_COPY_BATCH_ROWS = 512


def _estimate_rows_bytes(rows: Sequence[tuple[Any, ...]]) -> int:
    """Conservative byte estimate for in-memory Python row copies."""
    total = 0
    for row in rows:
        total += 64 + len(row) * 8
        for value in row:
            if isinstance(value, str):
                total += 48 + len(value.encode("utf-8"))
            elif isinstance(value, (bytes, bytearray, memoryview)):
                total += 32 + len(value)
            elif value is not None:
                total += 28
    return total


def _write_fresh_mvcc_database(
    tmp_db: Path,
    *,
    mvcc_gen: int,
    sequence: int | None,
    instance_id: str,
    git_object_format: str,
    git_oid: str,
    semantic_root: str,
    generation_root: str,
    compiler_digest: str,
    schema_version: int,
    assembler_implementation: str,
    contract_version: int,
    file_count: int,
    byte_total: int,
    prepare_rows: Callable[
        [],
        tuple[
            TableSums,
            str,
            Mapping[str, int],
            Callable[[TableSpec], Iterable[Sequence[tuple[Any, ...]]]],
            Callable[[], None] | None,
        ],
    ],
    max_database_bytes: int | None = None,
    progress_check: Callable[[int], None] | None = None,
    before_commit: Callable[[], None] | None = None,
    timings: dict[str, int] | None = None,
) -> tuple[str, dict[str, int]]:
    """Populate a brand-new ``projection.sqlite3`` file directly from decoded logical rows."""
    if max_database_bytes is not None and max_database_bytes < 4096:
        raise sqlite3.OperationalError("database or disk is full (budget smaller than one page)")
    specs, _by_name, _lookup, _names = mvcc_schema_specs()
    dst = sqlite3.connect(tmp_db)
    progress_error: list[BaseException] = []
    cleanup_rows: Callable[[], None] | None = None
    try:
        dst.execute("PRAGMA auto_vacuum = INCREMENTAL")
        dst.execute(f"PRAGMA user_version = {PROJECTION_STORAGE_SCHEMA_VERSION}")
        dst.execute(f"PRAGMA application_id = {MVCC_APPLICATION_ID}")
        max_pages: int | None = None
        if max_database_bytes is not None:
            page_size = int(dst.execute("PRAGMA page_size").fetchone()[0])
            max_pages = max_database_bytes // max(page_size, 512)
            if max_pages < 1:
                raise sqlite3.OperationalError(
                    "database or disk is full (budget smaller than one page)"
                )
            dst.execute("PRAGMA journal_mode = MEMORY")
            dst.execute("PRAGMA temp_store = MEMORY")
            dst.execute("PRAGMA cache_size = -2048")
            dst.execute(f"PRAGMA max_page_count = {max_pages}")
        else:
            _configure_writer_pragmas(dst, creating=True)
        if progress_check is not None:

            def _dst_progress() -> int:
                if progress_error:
                    return 0
                try:
                    try:
                        size = tmp_db.stat().st_size
                    except FileNotFoundError:
                        size = 0
                    progress_check(size)
                except BaseException as exc:
                    progress_error.append(exc)
                    return 1
                return 0

            dst.set_progress_handler(_dst_progress, 5_000)

        dst.executescript(mvcc_complete_schema_sql())
        if max_pages is not None:
            dst.execute("PRAGMA journal_mode = MEMORY")
            dst.execute("PRAGMA temp_store = MEMORY")
            dst.execute("PRAGMA cache_size = -2048")
            dst.execute(f"PRAGMA max_page_count = {max_pages}")
        _seed_stat1(dst)

        sums, logical_digest, row_counts, iter_row_batches, cleanup_rows = prepare_rows()
        t_write = time.perf_counter_ns()
        dst.execute("BEGIN IMMEDIATE")
        interner = _DictInterner(dst)
        for spec in specs:
            for batch in iter_row_batches(spec):
                if not batch:
                    continue
                if spec.dict_indices:
                    interner.preload(
                        str(r[idx])
                        for r in batch
                        for idx in spec.dict_indices
                        if r[idx] is not None
                    )
                encoded = [_encode_row_for_insert(spec, r, interner, mvcc_gen) for r in batch]
                insert_rows(dst, f"main.{spec.backing}", encoded)
        if cleanup_rows is not None:
            cleanup_rows()
            cleanup_rows = None
        interner.flush_increments()
        write_mvcc_accumulators(dst, sums)
        counts_dict = dict(row_counts)
        dst.execute(
            "INSERT INTO main.generations VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                mvcc_gen,
                sequence,
                instance_id,
                git_object_format,
                git_oid,
                semantic_root,
                generation_root,
                compiler_digest,
                schema_version,
                PROJECTION_STORAGE_SCHEMA_VERSION,
                assembler_implementation,
                contract_version,
                file_count,
                byte_total,
                logical_digest,
                canonical_bytes(counts_dict).decode("utf-8"),
                "accepted",
                1,
            ),
        )
        dst.execute(
            "INSERT INTO main.mvcc_state VALUES (1,?,?,?,?,?,?)",
            (
                MVCC_FORMAT_VERSION,
                PROJECTION_STORAGE_SCHEMA_VERSION,
                instance_id,
                git_object_format,
                mvcc_gen,
                mvcc_gen,
            ),
        )
        if before_commit is not None:
            before_commit()
        dst.commit()
        if progress_check is not None:
            page_count = int(dst.execute("PRAGMA page_count").fetchone()[0])
            page_size = int(dst.execute("PRAGMA page_size").fetchone()[0])
            try:
                disk_size = tmp_db.stat().st_size
            except FileNotFoundError:
                disk_size = 0
            progress_check(max(disk_size, page_count * page_size))
        verify_mvcc_schema(dst)
        if max_database_bytes is not None:
            dst.execute("PRAGMA journal_mode = WAL")
            dst.execute("PRAGMA synchronous = FULL")
            dst.execute(f"PRAGMA journal_size_limit = {MVCC_JOURNAL_SIZE_LIMIT}")
        dst.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        if timings is not None:
            timings["sqlite_load"] += time.perf_counter_ns() - t_write
        return logical_digest, counts_dict
    except sqlite3.Error:
        if progress_error:
            raise progress_error[0] from None
        raise
    finally:
        if cleanup_rows is not None:
            cleanup_rows()
        if progress_check is not None:
            try:
                dst.set_progress_handler(None, 0)
            except sqlite3.Error:
                pass
        dst.close()
        if tmp_db.exists():
            os.chmod(tmp_db, 0o600)


def initialize_mvcc_database(
    publication_directory: Path,
    *,
    request: AssemblerRequest,
    parsed: ParsedProjectionTree,
    sources: Mapping[str, bytes],
    repository: Any,
    sequence: int = 0,
    assembler_implementation: str = "python-reference",
    bodies: Any = None,
    resolve_digest: Callable[[str], Iterable[str]] | None = None,
    staging_directory: Path | None = None,
    max_database_bytes: int | None = None,
    progress_check: Callable[[int], None] | None = None,
    memory_progress_check: Callable[[int], None] | None = None,
    on_sqlite_loaded: Callable[[int], None] | None = None,
    input_guard: ProjectionBuildInputGuard | None = None,
    crash_hook: Callable[[str], None] | None = None,
    timings: dict[str, int] | None = None,
) -> tuple[ProjectionManifest, Path]:
    """Cold-build ``projection.sqlite3`` directly from an accepted Git tree."""
    from cruxible_core.indexes.typed_sqlite import populate_logical_connection

    if max_database_bytes is not None and max_database_bytes < 4096:
        raise sqlite3.OperationalError("database or disk is full (budget smaller than one page)")

    directory = publication_directory.resolve(strict=True)
    mvcc_gen = max(0, int(sequence))
    manifest_name = projection_manifest_name(request)
    final_manifest = directory / manifest_name
    final_db = mvcc_database_path(directory)
    stage_dir = (
        staging_directory
        if staging_directory is not None
        else directory / f".stage-mvcc-init-{secrets.token_hex(8)}"
    )

    _emit_prebuild_checkpoint(crash_hook, "before", "projection.prebuild")
    stage_dir.mkdir(mode=0o700)
    os.chmod(stage_dir, 0o700)
    _fsync_directory(directory)
    _emit_prebuild_checkpoint(crash_hook, "after", "projection.prebuild")

    tmp_db = stage_dir / MVCC_DATABASE_FILE
    file_count = len(sources)
    byte_total = sum(len(content) for content in sources.values())

    def _prepare_rows() -> tuple[
        TableSums,
        str,
        dict[str, int],
        Callable[[TableSpec], Iterable[Sequence[tuple[Any, ...]]]],
        Callable[[], None],
    ]:
        t_load = time.perf_counter_ns()
        mem = sqlite3.connect(":memory:")
        mem_progress_error: list[BaseException] = []
        try:
            if max_database_bytes is not None:
                mem_page_size = int(mem.execute("PRAGMA page_size").fetchone()[0])
                mem_max_pages = max_database_bytes // max(mem_page_size, 512)
                if mem_max_pages < 1:
                    raise sqlite3.OperationalError(
                        "database or disk is full (budget smaller than one page)"
                    )
                mem.execute("PRAGMA temp_store = MEMORY")
                mem.execute("PRAGMA cache_size = -2048")
                mem.execute(f"PRAGMA max_page_count = {mem_max_pages}")
            if progress_check is not None:

                def _mem_progress() -> int:
                    if mem_progress_error:
                        return 0
                    try:
                        progress_check(0)
                    except BaseException as exc:
                        mem_progress_error.append(exc)
                        return 1
                    return 0

                mem.set_progress_handler(_mem_progress, 5_000)
            try:
                sums = populate_logical_connection(
                    mem,
                    request=request,
                    parsed=parsed,
                    sources=sources,
                    repository=repository,
                    resolve_digest=resolve_digest,
                    bodies=bodies,
                    input_guard=input_guard,
                    on_memory_check=memory_progress_check,
                )
            except sqlite3.Error:
                if mem_progress_error:
                    raise mem_progress_error[0] from None
                raise
            if progress_check is not None:
                try:
                    mem.set_progress_handler(None, 0)
                except sqlite3.Error:
                    pass
            mem_page_count = int(mem.execute("PRAGMA page_count").fetchone()[0])
            mem_page_size = int(mem.execute("PRAGMA page_size").fetchone()[0])
            mem_db_bytes = mem_page_count * mem_page_size
            if memory_progress_check is not None:
                memory_progress_check(mem_db_bytes)
            if timings is not None:
                timings["sqlite_load"] += time.perf_counter_ns() - t_load
            t_digest = time.perf_counter_ns()
            logical = mvcc_logical_digest_from_sums(sums).tagged
            counts = _row_counts_from_mvcc_sums(sums)
            if timings is not None:
                timings["logical_export_digest"] += time.perf_counter_ns() - t_digest

            def _iter_row_batches(spec: TableSpec) -> Iterable[Sequence[tuple[Any, ...]]]:
                cursor = mem.execute(f"SELECT * FROM main.{spec.name}")
                while True:
                    chunk = cursor.fetchmany(_MVCC_COPY_BATCH_ROWS)
                    if not chunk:
                        break
                    batch = [tuple(r) for r in chunk]
                    if memory_progress_check is not None:
                        memory_progress_check(mem_db_bytes + _estimate_rows_bytes(batch))
                    yield batch

            return (
                sums,
                logical,
                counts,
                _iter_row_batches,
                mem.close,
            )
        except BaseException:
            mem.close()
            raise

    logical, counts = _write_fresh_mvcc_database(
        tmp_db,
        mvcc_gen=mvcc_gen,
        sequence=int(sequence),
        instance_id=request.instance_id,
        git_object_format=request.git_object_format,
        git_oid=request.git_oid,
        semantic_root=request.semantic_root,
        generation_root=request.generation_root,
        compiler_digest=request.compiler_digest,
        schema_version=request.schema_version,
        assembler_implementation=assembler_implementation,
        contract_version=request.contract_version,
        file_count=file_count,
        byte_total=byte_total,
        prepare_rows=_prepare_rows,
        max_database_bytes=max_database_bytes,
        progress_check=progress_check,
        timings=timings,
    )

    if on_sqlite_loaded is not None:
        try:
            staged_size = tmp_db.stat().st_size
        except OSError:
            staged_size = 0
        on_sqlite_loaded(staged_size)

    t_fsync = time.perf_counter_ns()
    _emit_prebuild_checkpoint(crash_hook, "before", "projection.piece_file_fsync")
    _fsync_file(tmp_db)
    _emit_prebuild_checkpoint(crash_hook, "after", "projection.piece_file_fsync")
    if final_manifest.exists():
        raise ProjectionPublicationError(
            "immutable projection manifest already exists for this coordinate"
        )
    _emit_prebuild_checkpoint(crash_hook, "before", "projection.piece_directory_fsync")
    close_idle_mvcc_connections(directory)
    Path(f"{final_db}-wal").unlink(missing_ok=True)
    Path(f"{final_db}-shm").unlink(missing_ok=True)
    os.replace(tmp_db, final_db)
    _fsync_directory(directory)
    _invalidate_directory_trust(directory)
    _record_known_stamp(directory, mvcc_file_stamp(final_db))
    _emit_prebuild_checkpoint(crash_hook, "after", "projection.piece_directory_fsync")
    if timings is not None:
        timings["fsync"] += time.perf_counter_ns() - t_fsync

    mvcc_manifest = ProjectionManifest(
        instance_id=request.instance_id,
        git_object_format=request.git_object_format,
        git_oid=request.git_oid,
        semantic_root=request.semantic_root,
        generation_root=request.generation_root,
        compiler_digest=request.compiler_digest,
        schema_version=request.schema_version,
        pieces=(MVCCProjectionPiece(ordinal=0, mvcc_gen=mvcc_gen),),
        logical_digest=logical,
        row_counts=counts,
    )
    staged_manifest = stage_dir / manifest_name
    t_pub = time.perf_counter_ns()
    _emit_prebuild_checkpoint(crash_hook, "before", "projection.manifest_write")
    _write_canonical_file(staged_manifest, render_projection_manifest(mvcc_manifest))
    _emit_prebuild_checkpoint(crash_hook, "after", "projection.manifest_write")
    _emit_prebuild_checkpoint(crash_hook, "before", "projection.manifest_publication")
    try:
        os.link(staged_manifest, final_manifest)
    except FileExistsError as exc:
        raise ProjectionPublicationError(
            "immutable projection manifest already exists for this coordinate"
        ) from exc
    _fsync_directory(directory)
    _emit_prebuild_checkpoint(crash_hook, "after", "projection.manifest_publication")
    if timings is not None:
        timings["publication"] += time.perf_counter_ns() - t_pub

    staged_manifest.unlink(missing_ok=True)
    shutil.rmtree(stage_dir, ignore_errors=True)
    _fsync_directory(directory)
    return mvcc_manifest, final_manifest


def stage_mvcc_successor(
    publication_directory: Path,
    *,
    base: AcceptedProjectionCoordinate,
    request: AssemblerRequest,
    parsed: ParsedProjectionTree,
    changed_paths: frozenset[str],
    sources: Mapping[str, bytes],
    inventory: tuple[int, int],
    sequence: int,
    assembler_implementation: str = "python-reference",
    bodies: Any = None,
    resolve_digest: Callable[[str], tuple[str, ...]] | None = None,
    crash_hook: Callable[[str], None] | None = None,
) -> tuple[ProjectionManifest, Path, StagedMVCCDelta] | None:
    """Compute one verified O(delta) successor read-only against ``projection.sqlite3``.

    Returns ``None`` if ``projection.sqlite3`` is absent or does not hold ``base``
    as its current ``head_gen`` (caller falls back to cold assembly).
    """
    from cruxible_client.contracts.types import CompilerCoordinate
    from cruxible_core.compiler.compiler import require_installed_compiler
    from cruxible_core.indexes.typed_sqlite import replace_rows
    from cruxible_core.indexes.typed_state import principal_registry

    require_installed_compiler(CompilerCoordinate(rule_digest=request.compiler_digest))
    directory = publication_directory.resolve(strict=True)
    db_path = mvcc_database_path(directory)
    if not db_path.is_file() or db_path.is_symlink():
        return None

    raw = sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True)
    try:
        raw.row_factory = sqlite3.Row
        raw.execute("BEGIN DEFERRED")
        state = raw.execute(
            "SELECT format_version, storage_schema_version, instance_id, git_object_format, "
            "head_gen, min_retained_gen FROM main.mvcc_state WHERE singleton = 1"
        ).fetchone()
        if state is None:
            return None
        if (
            int(state[0]) != MVCC_FORMAT_VERSION
            or int(state[1]) != PROJECTION_STORAGE_SCHEMA_VERSION
            or str(state[2]) != base.instance_id
            or str(state[3]) != base.git_object_format
        ):
            return None
        head_gen = int(state[4])
        gen_row = raw.execute(
            "SELECT mvcc_gen, git_oid, semantic_root, generation_root, compiler_digest, "
            "schema_version, status FROM main.generations WHERE mvcc_gen = ?",
            (head_gen,),
        ).fetchone()
        if gen_row is None or str(gen_row[6]) != "accepted":
            return None
        if (
            str(gen_row[1]),
            str(gen_row[2]),
            str(gen_row[3]),
            str(gen_row[4]),
            int(gen_row[5]),
        ) != (
            base.git_oid,
            base.semantic_root,
            base.generation_root,
            base.compiler.rule_digest,
            base.compiler.schema_version,
        ):
            return None

        parent_sums = read_mvcc_accumulators(raw)
        delta_conn = _MVCCDeltaConnection(raw, mvcc_gen=head_gen, head_fast_path=True)
        replace_rows(
            cast(sqlite3.Connection, delta_conn),
            request=request,
            parsed=parsed,
            sources=sources,
            changed_paths=changed_paths,
            bodies=bodies,
            resolve_digest=resolve_digest,
            whole_checks=False,
        )
        deleted_pks, inserted_rows, new_sums, changed_tables = delta_conn.finalize_delta(
            parent_sums
        )
        if "principals" in changed_tables:
            principal_registry(cast(sqlite3.Connection, delta_conn), request.semantic_root)
    except sqlite3.DatabaseError as exc:
        if isinstance(exc, sqlite3.IntegrityError):
            raise ProjectionIntegrityError(
                f"MVCC delta violated integrity constraint: {exc}"
            ) from exc
        raise
    finally:
        try:
            raw.rollback()
        except sqlite3.Error:
            pass
        raw.close()

    new_gen = head_gen + 1
    logical = mvcc_logical_digest_from_sums(new_sums).tagged
    counts = _row_counts_from_mvcc_sums(new_sums)
    staged = StagedMVCCDelta(
        base_gen=head_gen,
        new_gen=new_gen,
        sequence=sequence,
        instance_id=request.instance_id,
        git_object_format=request.git_object_format,
        git_oid=request.git_oid,
        semantic_root=request.semantic_root,
        generation_root=request.generation_root,
        compiler_digest=request.compiler_digest,
        schema_version=request.schema_version,
        assembler_implementation=assembler_implementation,
        contract_version=request.contract_version,
        file_count=int(inventory[0]),
        byte_total=int(inventory[1]),
        logical_digest=logical,
        row_counts=counts,
        deleted_pks=deleted_pks,
        inserted_rows=inserted_rows,
        updated_sums={name: new_sums[name] for name in changed_tables},
    )
    _emit_prebuild_checkpoint(crash_hook, "before", "projection.prebuild")
    delta_bytes = staged.to_bytes()
    delta_digest = Sha256Value(hashlib.sha256(delta_bytes).hexdigest()).tagged
    manifest = ProjectionManifest(
        instance_id=request.instance_id,
        git_object_format=request.git_object_format,
        git_oid=request.git_oid,
        semantic_root=request.semantic_root,
        generation_root=request.generation_root,
        compiler_digest=request.compiler_digest,
        schema_version=request.schema_version,
        pieces=(
            MVCCProjectionPiece(
                ordinal=0,
                mvcc_gen=new_gen,
                byte_length=len(delta_bytes),
                stage_digest=delta_digest,
            ),
        ),
        logical_digest=logical,
        row_counts=counts,
    )
    manifest_name = projection_manifest_name(manifest)
    stage_dir = mvcc_stage_dir_for_manifest(directory, manifest_name)
    final_manifest = directory / manifest_name
    stage_dir.mkdir(mode=0o700, exist_ok=False)
    _emit_prebuild_checkpoint(crash_hook, "after", "projection.prebuild")
    _emit_prebuild_checkpoint(crash_hook, "before", "projection.piece_file_fsync")
    _write_canonical_file(stage_dir / MVCC_STAGE_DELTA_FILE, delta_bytes, mode=0o600)
    _emit_prebuild_checkpoint(crash_hook, "after", "projection.piece_file_fsync")
    _emit_prebuild_checkpoint(crash_hook, "before", "projection.piece_directory_fsync")
    _fsync_directory(stage_dir)
    _emit_prebuild_checkpoint(crash_hook, "after", "projection.piece_directory_fsync")
    staged_manifest = stage_dir / manifest_name
    _emit_prebuild_checkpoint(crash_hook, "before", "projection.manifest_write")
    _write_canonical_file(staged_manifest, render_projection_manifest(manifest))
    _emit_prebuild_checkpoint(crash_hook, "after", "projection.manifest_write")
    _emit_prebuild_checkpoint(crash_hook, "before", "projection.manifest_publication")
    try:
        os.link(staged_manifest, final_manifest)
    except FileExistsError as exc:
        raise ProjectionPublicationError(
            "immutable projection manifest already exists for this coordinate"
        ) from exc
    _fsync_directory(directory)
    staged_manifest.unlink(missing_ok=True)
    _emit_prebuild_checkpoint(crash_hook, "after", "projection.manifest_publication")
    return manifest, final_manifest, staged


def stage_mvcc_cold_successor(
    publication_directory: Path,
    *,
    request: AssemblerRequest,
    parsed: ParsedProjectionTree,
    sources: Mapping[str, bytes],
    repository: Any,
    sequence: int,
    assembler_implementation: str = "python-reference",
    bodies: Any = None,
    resolve_digest: Callable[[str], Iterable[str]] | None = None,
    crash_hook: Callable[[str], None] | None = None,
) -> tuple[ProjectionManifest, Path, StagedMVCCDelta]:
    """Build a full-reset staged MVCC generation directly in memory (no temp piece DB)."""
    from cruxible_core.indexes.typed_sqlite import populate_logical_connection

    directory = publication_directory.resolve(strict=True)
    db_path = mvcc_database_path(directory)
    base_gen: int | None = None
    if db_path.is_file() and not db_path.is_symlink():
        raw = sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True)
        try:
            state = raw.execute(
                "SELECT head_gen FROM main.mvcc_state WHERE singleton = 1"
            ).fetchone()
            if state is not None:
                base_gen = int(state[0])
        finally:
            raw.close()
    new_gen = base_gen + 1 if base_gen is not None else max(0, int(sequence))

    manifest_name = projection_manifest_name(request)
    stage_dir = mvcc_stage_dir_for_manifest(directory, manifest_name)
    _emit_prebuild_checkpoint(crash_hook, "before", "projection.prebuild")
    stage_dir.mkdir(mode=0o700, exist_ok=False)
    specs, _by_name, _lookup, _names = mvcc_schema_specs()
    mem = sqlite3.connect(":memory:")
    try:
        sums = populate_logical_connection(
            mem,
            request=request,
            parsed=parsed,
            sources=sources,
            repository=repository,
            resolve_digest=resolve_digest,
            bodies=bodies,
        )
        inserted: dict[str, tuple[tuple[Any, ...], ...]] = {}
        for spec in specs:
            rows = tuple(tuple(r) for r in mem.execute(f"SELECT * FROM main.{spec.name}"))
            if rows:
                inserted[spec.name] = rows
    finally:
        mem.close()

    file_count = len(sources)
    byte_total = sum(len(content) for content in sources.values())
    logical = mvcc_logical_digest_from_sums(sums).tagged
    counts = _row_counts_from_mvcc_sums(sums)
    staged = StagedMVCCDelta(
        base_gen=base_gen,
        new_gen=new_gen,
        sequence=sequence,
        instance_id=request.instance_id,
        git_object_format=request.git_object_format,
        git_oid=request.git_oid,
        semantic_root=request.semantic_root,
        generation_root=request.generation_root,
        compiler_digest=request.compiler_digest,
        schema_version=request.schema_version,
        assembler_implementation=assembler_implementation,
        contract_version=request.contract_version,
        file_count=file_count,
        byte_total=byte_total,
        logical_digest=logical,
        row_counts=counts,
        deleted_pks={},
        inserted_rows=inserted,
        updated_sums=sums,
        full_reset=True,
    )
    delta_bytes = staged.to_bytes()
    delta_digest = Sha256Value(hashlib.sha256(delta_bytes).hexdigest()).tagged
    _emit_prebuild_checkpoint(crash_hook, "after", "projection.prebuild")
    _emit_prebuild_checkpoint(crash_hook, "before", "projection.piece_file_fsync")
    _write_canonical_file(stage_dir / MVCC_STAGE_DELTA_FILE, delta_bytes, mode=0o600)
    _emit_prebuild_checkpoint(crash_hook, "after", "projection.piece_file_fsync")
    _emit_prebuild_checkpoint(crash_hook, "before", "projection.piece_directory_fsync")
    _fsync_directory(stage_dir)
    _emit_prebuild_checkpoint(crash_hook, "after", "projection.piece_directory_fsync")
    manifest = ProjectionManifest(
        instance_id=request.instance_id,
        git_object_format=request.git_object_format,
        git_oid=request.git_oid,
        semantic_root=request.semantic_root,
        generation_root=request.generation_root,
        compiler_digest=request.compiler_digest,
        schema_version=request.schema_version,
        pieces=(
            MVCCProjectionPiece(
                ordinal=0,
                mvcc_gen=new_gen,
                byte_length=len(delta_bytes),
                stage_digest=delta_digest,
            ),
        ),
        logical_digest=logical,
        row_counts=counts,
    )
    staged_manifest = stage_dir / manifest_name
    final_manifest = directory / manifest_name
    _emit_prebuild_checkpoint(crash_hook, "before", "projection.manifest_write")
    _write_canonical_file(staged_manifest, render_projection_manifest(manifest))
    _emit_prebuild_checkpoint(crash_hook, "after", "projection.manifest_write")
    _emit_prebuild_checkpoint(crash_hook, "before", "projection.manifest_publication")
    try:
        os.link(staged_manifest, final_manifest)
    except FileExistsError as exc:
        raise ProjectionPublicationError(
            "immutable projection manifest already exists for this coordinate"
        ) from exc
    _fsync_directory(directory)
    staged_manifest.unlink(missing_ok=True)
    _emit_prebuild_checkpoint(crash_hook, "after", "projection.manifest_publication")
    return manifest, final_manifest, staged


def load_staged_mvcc_delta(manifest_path: Path, manifest: ProjectionManifest) -> StagedMVCCDelta:
    piece = manifest.pieces[0]
    if not isinstance(piece, MVCCProjectionPiece) or piece.stage_digest is None:
        raise ProjectionIntegrityError("manifest does not carry a staged MVCC delta")
    if manifest_path.parent.name.startswith(".stage-mvcc-"):
        delta_path = manifest_path.parent / MVCC_STAGE_DELTA_FILE
    else:
        delta_path = (
            mvcc_stage_dir_for_manifest(manifest_path.parent, manifest_path.name)
            / MVCC_STAGE_DELTA_FILE
        )
    if delta_path.is_symlink() or not delta_path.is_file():
        raise ProjectionIntegrityError("staged MVCC delta file is missing")
    data = delta_path.read_bytes()
    actual = Sha256Value(hashlib.sha256(data).hexdigest()).tagged
    if actual != piece.stage_digest or len(data) != piece.byte_length:
        raise ProjectionIntegrityError("staged MVCC delta digest mismatch")
    delta = StagedMVCCDelta.from_bytes(data)
    if (
        delta.new_gen != piece.mvcc_gen
        or delta.logical_digest != manifest.logical_digest
        or delta.git_oid != manifest.git_oid
        or delta.semantic_root != manifest.semantic_root
        or delta.generation_root != manifest.generation_root
        or delta.compiler_digest != manifest.compiler_digest
        or delta.schema_version != manifest.schema_version
        or delta.row_counts != manifest.row_counts
    ):
        raise ProjectionIntegrityError("staged MVCC delta differs from its manifest")
    return delta


def commit_mvcc_delta(
    publication_directory: Path,
    delta: StagedMVCCDelta,
    *,
    stage_dir: Path | None = None,
    crash_hook: Callable[[str], None] | None = None,
) -> tuple[ProjectionManifest, Path]:
    """Commit one staged MVCC delta into ``projection.sqlite3`` in ONE atomic WAL tx."""
    directory = publication_directory.resolve(strict=True)
    db_path = mvcc_database_path(directory)
    if not db_path.is_file() or db_path.is_symlink():
        if delta.base_gen is None and delta.full_reset:
            commit_stage = (
                stage_dir
                if stage_dir is not None and stage_dir.is_dir()
                else directory / f".stage-mvcc-commit-{secrets.token_hex(8)}"
            )
            created_commit_stage = not commit_stage.exists()
            if created_commit_stage:
                commit_stage.mkdir(mode=0o700)
            tmp_db = commit_stage / f".{MVCC_DATABASE_FILE}.{secrets.token_hex(8)}.tmp"
            try:
                _write_fresh_mvcc_database(
                    tmp_db,
                    mvcc_gen=delta.new_gen,
                    sequence=delta.sequence,
                    instance_id=delta.instance_id,
                    git_object_format=delta.git_object_format,
                    git_oid=delta.git_oid,
                    semantic_root=delta.semantic_root,
                    generation_root=delta.generation_root,
                    compiler_digest=delta.compiler_digest,
                    schema_version=delta.schema_version,
                    assembler_implementation=delta.assembler_implementation,
                    contract_version=delta.contract_version,
                    file_count=delta.file_count,
                    byte_total=delta.byte_total,
                    prepare_rows=lambda: (
                        dict(delta.updated_sums),
                        delta.logical_digest,
                        delta.row_counts,
                        lambda spec: (
                            (rows,) if (rows := delta.inserted_rows.get(spec.name, ())) else ()
                        ),
                        None,
                    ),
                    before_commit=(
                        None if crash_hook is None else lambda: crash_hook("before:mvcc.commit")
                    ),
                )
                _fsync_file(tmp_db)
                close_idle_mvcc_connections(directory)
                Path(f"{db_path}-wal").unlink(missing_ok=True)
                Path(f"{db_path}-shm").unlink(missing_ok=True)
                os.replace(tmp_db, db_path)
                _fsync_directory(directory)
                _invalidate_directory_trust(directory)
                _record_known_stamp(directory, mvcc_file_stamp(db_path))
                if crash_hook is not None:
                    crash_hook("after:mvcc.commit")
            except BaseException:
                tmp_db.unlink(missing_ok=True)
                if created_commit_stage:
                    shutil.rmtree(commit_stage, ignore_errors=True)
                raise
            finally:
                if created_commit_stage:
                    shutil.rmtree(commit_stage, ignore_errors=True)
            committed_gen = delta.new_gen
            sealed_manifest = ProjectionManifest(
                instance_id=delta.instance_id,
                git_object_format=cast(Any, delta.git_object_format),
                git_oid=delta.git_oid,
                semantic_root=delta.semantic_root,
                generation_root=delta.generation_root,
                compiler_digest=delta.compiler_digest,
                schema_version=cast(Any, delta.schema_version),
                pieces=(MVCCProjectionPiece(ordinal=0, mvcc_gen=committed_gen),),
                logical_digest=delta.logical_digest,
                row_counts=delta.row_counts,
            )
            final_manifest_path = directory / projection_manifest_name(sealed_manifest)
            _write_canonical_file(final_manifest_path, render_projection_manifest(sealed_manifest))
            if stage_dir is not None and stage_dir.name.startswith(".stage-mvcc-"):
                shutil.rmtree(stage_dir, ignore_errors=True)
            return sealed_manifest, final_manifest_path
        raise ProjectionPublicationError("MVCC projection database is absent")

    specs, by_name, _lookup, _names = mvcc_schema_specs()
    with _in_process_writer(directory, db_path):
        conn = sqlite3.connect(db_path)
        try:
            _configure_writer_pragmas(conn)
            conn.execute("BEGIN IMMEDIATE")
            state = conn.execute(
                "SELECT head_gen, instance_id, git_object_format "
                "FROM main.mvcc_state WHERE singleton = 1"
            ).fetchone()
            if state is None:
                raise ProjectionPublicationError("MVCC state header is missing")
            head_gen = int(state[0])
            if str(state[1]) != delta.instance_id or str(state[2]) != delta.git_object_format:
                raise ProjectionPublicationError("MVCC database belongs to another instance")

            # Idempotent if already committed at this exact coordinate, digest, and inventory.
            existing = conn.execute(
                "SELECT mvcc_gen, logical_digest, file_count, byte_total FROM main.generations "
                "WHERE git_oid=? AND semantic_root=? AND generation_root=? "
                "AND compiler_digest=? AND schema_version=? AND status='accepted'",
                (
                    delta.git_oid,
                    delta.semantic_root,
                    delta.generation_root,
                    delta.compiler_digest,
                    delta.schema_version,
                ),
            ).fetchone()
            if existing is not None:
                if (
                    str(existing[1]) != delta.logical_digest
                    or int(existing[2]) != delta.file_count
                    or int(existing[3]) != delta.byte_total
                ):
                    raise ProjectionIntegrityError(
                        "MVCC generation digest or tree inventory conflict"
                    )
                committed_gen = int(existing[0])
                conn.rollback()
            else:
                if delta.base_gen is not None and head_gen != delta.base_gen:
                    raise ProjectionPublicationError(
                        "MVCC head moved before commit: "
                        f"expected {delta.base_gen}, found {head_gen}"
                    )
                new_gen = head_gen + 1
                if delta.base_gen is not None and new_gen != delta.new_gen:
                    raise ProjectionPublicationError(
                        "MVCC generation sequence mismatch: "
                        f"expected {new_gen}, got {delta.new_gen}"
                    )
                interner = _DictInterner(conn)
                if delta.full_reset:
                    # Close all currently live rows atomically under until_gen = new_gen.
                    for spec in specs:
                        conn.execute(
                            f"UPDATE main.{spec.backing} SET until_gen = ? WHERE until_gen IS NULL",
                            (new_gen,),
                        )
                else:
                    # Close only deleted/replaced live rows: O(delta).
                    for table, pks in delta.deleted_pks.items():
                        if not pks:
                            continue
                        spec = by_name[table]
                        lookup: Mapping[str, int] = {}
                        dict_pk_pos = [
                            pos
                            for pos, k_idx in enumerate(spec.pk_indices)
                            if spec.columns[k_idx].encoding == "dict"
                        ]
                        if dict_pk_pos:
                            lookup = interner.lookup_only(
                                str(pk[pos]) for pk in pks for pos in dict_pk_pos
                            )
                        encoded_pks = []
                        for pk in pks:
                            enc = _encode_pk_for_delete(spec, pk, lookup)
                            if enc is None:
                                raise ProjectionIntegrityError(
                                    f"MVCC delta deletes absent dict key from {table}"
                                )
                            encoded_pks.append(enc)
                        if len(spec.pk_columns) == 1:
                            k = spec.pk_columns[0]
                            cur_count = 0
                            flat = [epk[0] for epk in encoded_pks]
                            for start in range(0, len(flat), 899):
                                chunk = flat[start : start + 899]
                                marks = ",".join("?" for _ in chunk)
                                cur = conn.execute(
                                    f"UPDATE main.{spec.backing} SET until_gen = ? "
                                    f"WHERE {k} IN ({marks}) AND until_gen IS NULL",
                                    (new_gen, *chunk),
                                )
                                cur_count += cur.rowcount
                            if cur_count != len(encoded_pks):
                                raise ProjectionIntegrityError(
                                    f"MVCC delta close count mismatch on {table}: "
                                    f"expected {len(encoded_pks)}, closed {cur_count}"
                                )
                        else:
                            where_pk = " AND ".join(f"{k} = ?" for k in spec.pk_columns)
                            sql = (
                                f"UPDATE main.{spec.backing} SET until_gen = ? "
                                f"WHERE {where_pk} AND until_gen IS NULL"
                            )
                            cur_count = 0
                            for epk in encoded_pks:
                                cur = conn.execute(sql, (new_gen, *epk))
                                cur_count += cur.rowcount
                            if cur_count != len(encoded_pks):
                                raise ProjectionIntegrityError(
                                    f"MVCC delta close count mismatch on {table}: "
                                    f"expected {len(encoded_pks)}, closed {cur_count}"
                                )

                # Insert new/updated live rows: O(delta).
                for table, rows in delta.inserted_rows.items():
                    if not rows:
                        continue
                    spec = by_name[table]
                    if spec.dict_indices:
                        interner.preload(
                            str(r[idx])
                            for r in rows
                            for idx in spec.dict_indices
                            if r[idx] is not None
                        )
                    encoded_rows = [
                        _encode_row_for_insert(spec, r, interner, new_gen) for r in rows
                    ]
                    insert_rows(conn, f"main.{spec.backing}", encoded_rows)
                interner.flush_increments()

                write_mvcc_accumulators(
                    conn,
                    delta.updated_sums,
                    changed_tables=None if delta.full_reset else delta.updated_sums.keys(),
                )
                conn.execute(
                    "INSERT INTO main.generations VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        new_gen,
                        delta.sequence,
                        delta.instance_id,
                        delta.git_object_format,
                        delta.git_oid,
                        delta.semantic_root,
                        delta.generation_root,
                        delta.compiler_digest,
                        delta.schema_version,
                        PROJECTION_STORAGE_SCHEMA_VERSION,
                        delta.assembler_implementation,
                        delta.contract_version,
                        delta.file_count,
                        delta.byte_total,
                        delta.logical_digest,
                        canonical_bytes(delta.row_counts).decode("utf-8"),
                        "accepted",
                        1,
                    ),
                )
                conn.execute(
                    "UPDATE main.mvcc_state SET head_gen = ? WHERE singleton = 1", (new_gen,)
                )
                if crash_hook is not None:
                    crash_hook("before:mvcc.commit")
                conn.commit()
                committed_gen = new_gen
                if crash_hook is not None:
                    crash_hook("after:mvcc.commit")
        except BaseException:
            try:
                conn.rollback()
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    sealed_manifest = ProjectionManifest(
        instance_id=delta.instance_id,
        git_object_format=cast(Any, delta.git_object_format),
        git_oid=delta.git_oid,
        semantic_root=delta.semantic_root,
        generation_root=delta.generation_root,
        compiler_digest=delta.compiler_digest,
        schema_version=cast(Any, delta.schema_version),
        pieces=(MVCCProjectionPiece(ordinal=0, mvcc_gen=committed_gen),),
        logical_digest=delta.logical_digest,
        row_counts=delta.row_counts,
    )
    final_manifest_path = directory / projection_manifest_name(sealed_manifest)
    _write_canonical_file(final_manifest_path, render_projection_manifest(sealed_manifest))
    if stage_dir is not None and stage_dir.name.startswith(".stage-mvcc-"):
        shutil.rmtree(stage_dir, ignore_errors=True)
    return sealed_manifest, final_manifest_path


def mvcc_retained_info(publication_directory: Path) -> dict[str, Any] | None:
    """Return ``head_gen``, ``min_retained_gen``, and accepted ``generations`` list."""
    db_path = mvcc_database_path(publication_directory)
    if not db_path.is_file() or db_path.is_symlink():
        return None
    raw = sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True)
    try:
        st = raw.execute(
            "SELECT head_gen, min_retained_gen, storage_schema_version "
            "FROM main.mvcc_state WHERE singleton = 1"
        ).fetchone()
        if st is None:
            return None
        gens = [
            {
                "mvcc_gen": int(r[0]),
                "sequence": r[1],
                "git_oid": str(r[2]),
                "logical_digest": str(r[3]),
            }
            for r in raw.execute(
                "SELECT mvcc_gen, sequence, git_oid, logical_digest "
                "FROM main.generations WHERE status = 'accepted' ORDER BY mvcc_gen"
            )
        ]
        return {
            "head_gen": int(st[0]),
            "min_retained_gen": int(st[1]),
            "storage_schema_version": int(st[2]),
            "generations": gens,
        }
    except sqlite3.DatabaseError:
        return None
    finally:
        raw.close()


def _manifest_name_from_generation_row(
    directory: Path,
    *,
    instance_id: str,
    git_object_format: str,
    git_oid: str,
    semantic_root: str,
    generation_root: str,
    compiler_digest: str,
    schema_version: int,
) -> str:
    req = AssemblerRequest(
        instance_id=instance_id,
        repository_path=str(directory),
        git_object_format=cast(Any, git_object_format),
        git_oid=git_oid,
        semantic_root=semantic_root,
        generation_root=generation_root,
        compiler_digest=compiler_digest,
        schema_version=cast(Any, schema_version),
        output_staging_directory=str(directory),
    )
    return projection_manifest_name(req)


def mvcc_generations_beyond_with_gens(
    publication_directory: Path,
    *,
    cutoff_sequence: int,
    by_oid: Mapping[str, int] | None = None,
) -> dict[str, tuple[int, int]]:
    """Return ``{manifest_name: (sequence, mvcc_gen)}`` for retained rows at or before cutoff.

    Allows cold retention passes to reconcile orphaned ``main.generations`` rows
    whose manifest file was already unlinked before a crash.
    """
    directory = publication_directory.resolve(strict=True)
    db_path = mvcc_database_path(directory)
    if not db_path.is_file() or db_path.is_symlink():
        return {}
    raw = sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True)
    try:
        rows = raw.execute(
            "SELECT g.mvcc_gen, g.sequence, g.instance_id, g.git_object_format, g.git_oid, "
            "g.semantic_root, g.generation_root, g.compiler_digest, g.schema_version "
            "FROM main.generations g, main.mvcc_state s "
            "WHERE s.singleton = 1 AND g.status = 'accepted' AND g.mvcc_gen < s.head_gen "
            "ORDER BY g.mvcc_gen"
        ).fetchall()
    except sqlite3.DatabaseError:
        return {}
    finally:
        raw.close()
    found: dict[str, tuple[int, int]] = {}
    for (
        gen,
        raw_seq,
        inst_id,
        fmt,
        oid,
        sem_root,
        gen_root,
        comp_digest,
        schema_ver,
    ) in rows:
        oid_str = str(oid)
        seq = by_oid.get(oid_str) if by_oid is not None else None
        if seq is None and raw_seq is not None:
            seq = int(raw_seq)
        if seq is None or seq > cutoff_sequence:
            continue
        mname = _manifest_name_from_generation_row(
            directory,
            instance_id=str(inst_id),
            git_object_format=str(fmt),
            git_oid=oid_str,
            semantic_root=str(sem_root),
            generation_root=str(gen_root),
            compiler_digest=str(comp_digest),
            schema_version=int(schema_ver),
        )
        found[mname] = (seq, int(gen))
    return found


def mvcc_generation_for_manifest_name(
    publication_directory: Path, manifest_name: str
) -> int | None:
    """Return retained ``mvcc_gen`` matching ``manifest_name`` even if its manifest is absent."""
    directory = publication_directory.resolve(strict=True)
    db_path = mvcc_database_path(directory)
    if not db_path.is_file() or db_path.is_symlink():
        return None
    raw = sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True)
    try:
        rows = raw.execute(
            "SELECT g.mvcc_gen, g.instance_id, g.git_object_format, g.git_oid, "
            "g.semantic_root, g.generation_root, g.compiler_digest, g.schema_version "
            "FROM main.generations g, main.mvcc_state s "
            "WHERE s.singleton = 1 AND g.status = 'accepted' AND g.mvcc_gen < s.head_gen "
            "ORDER BY g.mvcc_gen"
        ).fetchall()
    except sqlite3.DatabaseError:
        return None
    finally:
        raw.close()
    for (
        gen,
        inst_id,
        fmt,
        oid,
        sem_root,
        gen_root,
        comp_digest,
        schema_ver,
    ) in rows:
        mname = _manifest_name_from_generation_row(
            directory,
            instance_id=str(inst_id),
            git_object_format=str(fmt),
            git_oid=str(oid),
            semantic_root=str(sem_root),
            generation_root=str(gen_root),
            compiler_digest=str(comp_digest),
            schema_version=int(schema_ver),
        )
        if mname == manifest_name:
            return int(gen)
    return None


def bind_mvcc_generation(
    publication_directory: Path,
    *,
    manifest_path: Path,
    manifest: ProjectionManifest,
    expected: AcceptedProjectionCoordinate,
    mvcc_gen: int,
) -> tuple[MVCCReadConnection, tuple[str, int], tuple[object, ...], Path]:
    """Open, verify, pin, and attach per-connection TEMP VIEWs for ``mvcc_gen``."""
    from cruxible_core.indexes.sqlite import ProjectionEvicted

    directory = publication_directory.resolve(strict=True)
    db_path = mvcc_database_path(directory)
    if db_path.is_symlink() or not db_path.is_file():
        raise ProjectionIntegrityError("MVCC projection database is missing")

    pin_key = _MVCC_PINS.acquire(directory, mvcc_gen)
    raw: sqlite3.Connection | None = None
    try:
        stamp_before, known_stamp, trust_epoch = _observe_stamp_waiting_for_writer(
            directory, db_path
        )
        if stamp_before is None:
            raise ProjectionIntegrityError("MVCC projection database is unreadable")
        st_dev, st_ino = stamp_before[0], stamp_before[1]
        if not known_stamp:
            # Unannounced file-stamp drift (or cold open): invalidate all prior
            # generation verification proofs and idle pooled readers for this DB
            # so verifying one unaffected generation cannot bless stale proofs.
            trust_epoch = _invalidate_directory_trust(directory)
        vkey = _mvcc_verification_key(
            db_path, st_dev, st_ino, mvcc_gen, expected, manifest.logical_digest, trust_epoch
        )
        already_verified = known_stamp and memo_get(_VERIFIED_MVCC_GENS, vkey) is not None

        dkey = _dir_key(directory)
        # Try reusing a warm head connection first, then a warm temporal connection.
        pooled_head_key = (dkey, st_dev, st_ino, trust_epoch, mvcc_gen, True)
        pooled_temp_key = (dkey, st_dev, st_ino, trust_epoch, mvcc_gen, False)
        temp_count = 0
        head_fast_path = False
        reused = False
        if known_stamp:
            got = _READER_POOL.take(pooled_head_key)
            if got is not None:
                raw, temp_count = got
                head_fast_path = True
                reused = True
            else:
                got = _READER_POOL.take(pooled_temp_key)
                if got is not None:
                    raw, temp_count = got
                    head_fast_path = False
                    reused = True

        if raw is None:
            raw = sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True, check_same_thread=False)
        raw.row_factory = sqlite3.Row
        raw.execute("BEGIN DEFERRED")

        state = raw.execute(
            "SELECT format_version, storage_schema_version, instance_id, git_object_format, "
            "head_gen, min_retained_gen FROM main.mvcc_state WHERE singleton = 1"
        ).fetchone()
        if state is None:
            raise ProjectionIntegrityError("MVCC projection database lacks mvcc_state")
        if (
            int(state[0]) != MVCC_FORMAT_VERSION
            or int(state[1]) != PROJECTION_STORAGE_SCHEMA_VERSION
            or str(state[2]) != expected.instance_id
            or str(state[3]) != expected.git_object_format
        ):
            raise ProjectionIntegrityError(
                "MVCC projection database header differs from coordinate"
            )
        db_head_gen = int(state[4])
        db_min_gen = int(state[5])

        gen_row = raw.execute(
            "SELECT instance_id, git_object_format, git_oid, semantic_root, generation_root, "
            "compiler_digest, schema_version, storage_schema_version, "
            "assembler_implementation, contract_version, logical_digest, row_counts_json, status "
            "FROM main.generations WHERE mvcc_gen = ?",
            (mvcc_gen,),
        ).fetchone()
        if gen_row is None or str(gen_row[12]) != "accepted" or mvcc_gen < db_min_gen:
            raise ProjectionEvicted(f"MVCC generation {mvcc_gen} was evicted while binding")

        if (
            str(gen_row[0]),
            str(gen_row[1]),
            str(gen_row[2]),
            str(gen_row[3]),
            str(gen_row[4]),
            str(gen_row[5]),
            int(gen_row[6]),
            int(gen_row[7]),
        ) != (
            expected.instance_id,
            expected.git_object_format,
            expected.git_oid,
            expected.semantic_root,
            expected.generation_root,
            expected.compiler.rule_digest,
            expected.compiler.schema_version,
            PROJECTION_STORAGE_SCHEMA_VERSION,
        ):
            raise ProjectionIntegrityError(
                "MVCC generation metadata differs from expected coordinate"
            )

        stored_digest = str(gen_row[10])
        if stored_digest != manifest.logical_digest:
            raise ProjectionIntegrityError("MVCC generation logical digest differs from manifest")
        stored_counts = json.loads(str(gen_row[11]))
        if stored_counts != manifest.row_counts:
            raise ProjectionIntegrityError("MVCC generation row counts differ from manifest")

        want_fast_path = mvcc_gen == db_head_gen
        if reused and head_fast_path != want_fast_path:
            raw.rollback()
            raw.close()
            raw = sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True, check_same_thread=False)
            raw.row_factory = sqlite3.Row
            raw.execute("BEGIN DEFERRED")
            # Re-read head_gen under fresh snapshot.
            st2 = raw.execute(
                "SELECT head_gen, min_retained_gen FROM main.mvcc_state WHERE singleton = 1"
            ).fetchone()
            if st2 is None or mvcc_gen < int(st2[1]):
                raise ProjectionEvicted(f"MVCC generation {mvcc_gen} was evicted while binding")
            db_head_gen = int(st2[0])
            want_fast_path = mvcc_gen == db_head_gen
            reused = False

        if not reused:
            # Commit TEMP VIEW DDL outside the WAL read snapshot so subsequent
            # raw.rollback() calls only release the main read mark and never undo
            # the per-connection views.
            raw.rollback()
            head_fast_path = want_fast_path
            temp_count = _install_temp_views(
                raw, mvcc_gen=mvcc_gen, head_fast_path=head_fast_path, include_left_join=True
            )
            raw.commit()
            if head_fast_path or not already_verified:
                raw.execute("BEGIN DEFERRED")
                st_check = raw.execute(
                    "SELECT head_gen, min_retained_gen FROM main.mvcc_state WHERE singleton = 1"
                ).fetchone()
                if st_check is None or mvcc_gen < int(st_check[1]):
                    raise ProjectionEvicted(f"MVCC generation {mvcc_gen} was evicted while binding")
                if head_fast_path and int(st_check[0]) != mvcc_gen:
                    raw.rollback()
                    _drop_temp_views(raw)
                    head_fast_path = False
                    temp_count = _install_temp_views(
                        raw, mvcc_gen=mvcc_gen, head_fast_path=False, include_left_join=True
                    )
                    raw.commit()
                    if not already_verified:
                        raw.execute("BEGIN DEFERRED")

        if not already_verified:
            verify_mvcc_schema(raw)
            if not known_stamp:
                integrity = raw.execute("PRAGMA integrity_check").fetchone()
                if integrity is None or tuple(integrity) != ("ok",):
                    raise ProjectionIntegrityError("MVCC projection failed SQLite integrity_check")
            recomputed = compute_mvcc_table_sums(raw)
            if head_fast_path and read_mvcc_accumulators(raw) != recomputed:
                raise ProjectionIntegrityError(
                    "MVCC projection logical digest sums differ from its rows"
                )
            if mvcc_logical_digest_from_sums(recomputed).tagged != manifest.logical_digest:
                raise ProjectionIntegrityError("MVCC projection canonical logical digest mismatch")
            if _row_counts_from_mvcc_sums(recomputed) != manifest.row_counts:
                raise ProjectionIntegrityError("MVCC projection row counts differ from its rows")
            stamp_after = mvcc_file_stamp(db_path)
            if stamp_after == stamp_before:
                if _record_known_stamp(directory, stamp_after, expected_epoch=trust_epoch):
                    record_verified_mvcc_gen(vkey)
            elif known_stamp:
                record_verified_mvcc_gen(vkey)

        # Historical handles (G < head) release their WAL read mark immediately
        # so they never block WAL checkpointing; _MVCC_PINS protects their rows.
        if head_fast_path:
            snapshot_open = True
        else:
            raw.rollback()
            snapshot_open = False

        pool_key = (dkey, st_dev, st_ino, trust_epoch, mvcc_gen, head_fast_path)
        wrapped = MVCCReadConnection(
            raw,
            db_path=db_path,
            mvcc_gen=mvcc_gen,
            head_fast_path=head_fast_path,
            expected_temp_count=temp_count,
            snapshot_open=snapshot_open,
            pool_key=pool_key,
        )
        del manifest_path
        return wrapped, pin_key, vkey, db_path
    except (OSError, sqlite3.DatabaseError) as exc:
        if raw is not None:
            try:
                raw.rollback()
            except sqlite3.Error:
                pass
            raw.close()
        _MVCC_PINS.release(pin_key)
        raise ProjectionIntegrityError(
            "MVCC projection database is not a valid SQLite database"
        ) from exc
    except BaseException:
        if raw is not None:
            try:
                raw.rollback()
            except sqlite3.Error:
                pass
            raw.close()
        _MVCC_PINS.release(pin_key)
        raise


def evict_mvcc_generation(
    publication_directory: Path,
    manifest_name: str,
    sequence: int,
    *,
    mvcc_gen: int,
) -> Literal["evicted", "absent", "waiting", "held_elsewhere"]:
    """Mark one MVCC generation evicted unless pinned here or elsewhere.

    Holds an exclusive flock on the live ``.mvcc-pin-<gen>.lock`` inode through
    both SQLite generation-row deletion and manifest removal, preventing any
    concurrent reader from pinning a generation that is about to be deleted.
    Deletes the SQLite generation row before unlinking the manifest so a crash
    mid-eviction never leaves an orphaned SQLite row behind a missing manifest.
    """
    directory = publication_directory.resolve(strict=True)
    manifest_path = directory / manifest_name
    if _MVCC_PINS.is_pinned_here(
        directory, mvcc_gen, wait_manifest=manifest_name, sequence=sequence
    ):
        return "waiting"
    evict_fd = _acquire_pin_exclusive(directory, mvcc_gen)
    if evict_fd is None:
        if _MVCC_PINS.is_pinned_here(
            directory, mvcc_gen, wait_manifest=manifest_name, sequence=sequence
        ):
            return "waiting"
        return "held_elsewhere"
    try:
        # Re-check under exclusive pin lock before mutating SQLite or manifest.
        if _MVCC_PINS.is_pinned_here(
            directory, mvcc_gen, wait_manifest=manifest_name, sequence=sequence
        ):
            return "waiting"
        db_path = mvcc_database_path(directory)
        removed_row = False
        if db_path.is_file() and not db_path.is_symlink():
            is_head_or_newer = False
            with _in_process_writer(directory, db_path):
                conn = sqlite3.connect(db_path)
                try:
                    _configure_writer_pragmas(conn)
                    conn.execute("BEGIN IMMEDIATE")
                    state = conn.execute(
                        "SELECT head_gen FROM main.mvcc_state WHERE singleton = 1"
                    ).fetchone()
                    if state is not None and mvcc_gen >= int(state[0]):
                        is_head_or_newer = True
                        conn.rollback()
                    else:
                        cur = conn.execute(
                            "DELETE FROM main.generations WHERE mvcc_gen = ? AND mvcc_gen < "
                            "(SELECT head_gen FROM main.mvcc_state WHERE singleton = 1)",
                            (mvcc_gen,),
                        )
                        removed_row = cur.rowcount > 0
                        conn.commit()
                except BaseException:
                    try:
                        conn.rollback()
                    except sqlite3.Error:
                        pass
                    raise
                finally:
                    conn.close()
            if is_head_or_newer:
                return "absent"

        existed = manifest_path.exists()
        manifest_path.unlink(missing_ok=True)
        if existed:
            _fsync_directory(directory)
        # Unlink the pin file only after both SQLite row deletion and manifest
        # removal are durable, while still holding LOCK_EX on this inode.
        _pin_file(directory, mvcc_gen).unlink(missing_ok=True)
        return "evicted" if (existed or removed_row) else "absent"
    finally:
        os.close(evict_fd)


def compact_mvcc_retired_rows(
    publication_directory: Path,
    *,
    vacuum_pages: int = MVCC_VACUUM_PAGES,
) -> int:
    """Physically delete retired MVCC rows older than every retained or pinned generation.

    Uses each backing table's partial index ``WHERE until_gen IS NOT NULL``, so
    work is strictly ``O(retired delta)``. Reclaims unreferenced ``_str_dict``
    entries in ``O(retired delta)`` via ``DELETE ... RETURNING``.
    """
    directory = publication_directory.resolve(strict=True)
    db_path = mvcc_database_path(directory)
    if not db_path.is_file() or db_path.is_symlink():
        return 0

    close_idle_mvcc_connections(directory)
    min_here = _MVCC_PINS.min_pinned_here(directory)
    min_elsewhere = _min_pinned_elsewhere(directory)
    specs, _by_name, _lookup, _names = mvcc_schema_specs()

    deleted_total = 0
    cleanup_below_gen: int | None = None
    with _in_process_writer(directory, db_path):
        conn = sqlite3.connect(db_path)
        try:
            _configure_writer_pragmas(conn)
            conn.execute("BEGIN IMMEDIATE")
            state = conn.execute(
                "SELECT head_gen, min_retained_gen FROM main.mvcc_state WHERE singleton = 1"
            ).fetchone()
            if state is None:
                conn.rollback()
                return 0
            head_gen, current_min = int(state[0]), int(state[1])
            row = conn.execute(
                "SELECT min(mvcc_gen) FROM main.generations WHERE status = 'accepted'"
            ).fetchone()
            min_accepted = head_gen if (row is None or row[0] is None) else int(row[0])
            candidates = [min_accepted, head_gen]
            if min_here is not None:
                candidates.append(min_here)
            if min_elsewhere is not None:
                candidates.append(min_elsewhere)
            safe_min = min(candidates)
            if safe_min <= current_min:
                conn.rollback()
                _checkpoint_nonblocking(conn, vacuum_pages=0)
                cleanup_below_gen = current_min
            else:
                decrements: Counter[int] = Counter()
                for spec in specs:
                    if spec.dict_columns:
                        ret_cols = ", ".join(spec.dict_columns)
                        rows = conn.execute(
                            f"DELETE FROM main.{spec.backing} "
                            f"WHERE until_gen IS NOT NULL AND until_gen <= ? "
                            f"RETURNING {ret_cols}",
                            (safe_min,),
                        ).fetchall()
                        deleted_total += len(rows)
                        for r in rows:
                            for val in r:
                                if val is not None:
                                    decrements[int(val)] += 1
                    else:
                        cur = conn.execute(
                            f"DELETE FROM main.{spec.backing} "
                            "WHERE until_gen IS NOT NULL AND until_gen <= ?",
                            (safe_min,),
                        )
                        deleted_total += cur.rowcount

                if decrements:
                    pairs = sorted(decrements.items())
                    execute_values(
                        conn,
                        "WITH dec(id, n) AS (VALUES {}) "
                        "UPDATE main._str_dict SET refs = max(0, refs - "
                        "(SELECT n FROM dec WHERE dec.id = _str_dict.id)) "
                        "WHERE id IN (SELECT id FROM dec)",
                        pairs,
                    )
                    execute_in(
                        conn,
                        "DELETE FROM main._str_dict WHERE id IN ({}) AND refs <= 0",
                        [ident for ident, _n in pairs],
                    )
                conn.execute(
                    "UPDATE main.mvcc_state SET min_retained_gen = ? WHERE singleton = 1",
                    (safe_min,),
                )
                conn.commit()
                _checkpoint_nonblocking(conn, vacuum_pages=vacuum_pages if deleted_total > 0 else 0)
                cleanup_below_gen = safe_min
        except BaseException:
            try:
                conn.rollback()
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    if cleanup_below_gen is not None:
        _cleanup_evicted_pin_files(directory, below_gen=cleanup_below_gen)
    return deleted_total


def release_mvcc_pin(pin_key: tuple[str, int]) -> None:
    _MVCC_PINS.release(pin_key)


def mvcc_stamp_check(directory: Path, db_path: Path) -> bool:
    _stamp, known, _epoch = _observe_stamp_waiting_for_writer(directory, db_path)
    return known


def mark_mvcc_generation_authenticated(
    directory: Path,
    *,
    mvcc_gen: int,
    expected: AcceptedProjectionCoordinate,
    logical_digest: str,
) -> None:
    db_path = mvcc_database_path(directory)
    stamp = mvcc_file_stamp(db_path)
    if stamp is None:
        return
    known, trust_epoch = _check_stamp_and_epoch(directory, stamp)
    if not known:
        return
    vkey = _mvcc_verification_key(
        db_path, stamp[0], stamp[1], mvcc_gen, expected, logical_digest, trust_epoch
    )
    record_verified_mvcc_gen(vkey, source_authenticated=True)


def check_staged_mvcc_bind(
    manifest_path: Path,
    manifest: ProjectionManifest,
    expected: AcceptedProjectionCoordinate,
) -> StagedMVCCDelta:
    """Validate a prebuilt staged MVCC delta before ``compare_and_set_main``."""
    delta = load_staged_mvcc_delta(manifest_path, manifest)
    if (
        delta.instance_id != expected.instance_id
        or delta.git_object_format != expected.git_object_format
        or delta.git_oid != expected.git_oid
        or delta.semantic_root != expected.semantic_root
        or delta.generation_root != expected.generation_root
        or delta.compiler_digest != expected.compiler.rule_digest
        or delta.schema_version != expected.compiler.schema_version
    ):
        raise ProjectionIntegrityError("staged MVCC delta differs from accepted coordinate")
    return delta


def remove_legacy_v1_pieces(publication_directory: Path) -> int:
    """Remove superseded single-piece ``piece-*.sqlite`` files after MVCC migration."""
    removed = 0
    for path in publication_directory.iterdir():
        if path.name.startswith("piece-") and path.name.endswith(".sqlite") and path.is_file():
            path.unlink(missing_ok=True)
            removed += 1
    if removed:
        _fsync_directory(publication_directory)
    return removed


def mvcc_generation_count_and_dict_size(publication_directory: Path) -> tuple[int, int]:
    """Return ``(accepted_generation_count, str_dict_row_count)`` for tests/diagnostics."""
    db_path = mvcc_database_path(publication_directory)
    raw = sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True)
    try:
        gens = int(
            raw.execute(
                "SELECT count(*) FROM main.generations WHERE status = 'accepted'"
            ).fetchone()[0]
        )
        drows = int(raw.execute("SELECT count(*) FROM main._str_dict").fetchone()[0])
        return gens, drows
    finally:
        raw.close()


__all__ = [
    "MVCC_APPLICATION_ID",
    "MVCC_DATABASE_FILE",
    "MVCC_FORMAT_VERSION",
    "MVCC_JOURNAL_SIZE_LIMIT",
    "MVCC_STAGE_DELTA_FILE",
    "MVCC_VACUUM_PAGES",
    "MVCCReadConnection",
    "StagedMVCCDelta",
    "TableSpec",
    "bind_mvcc_generation",
    "check_staged_mvcc_bind",
    "close_idle_mvcc_connections",
    "compact_mvcc_retired_rows",
    "commit_mvcc_delta",
    "compute_mvcc_table_sums",
    "evict_mvcc_generation",
    "forget_ephemeral_mvcc_directory",
    "has_mvcc_database",
    "initialize_mvcc_database",
    "load_staged_mvcc_delta",
    "mark_mvcc_generation_authenticated",
    "mvcc_complete_schema_sql",
    "mvcc_database_path",
    "mvcc_file_stamp",
    "mvcc_generation_count_and_dict_size",
    "mvcc_generation_for_manifest_name",
    "mvcc_is_source_authenticated",
    "mvcc_logical_digest_from_sums",
    "mvcc_pin_count",
    "mvcc_retained_info",
    "mvcc_schema_specs",
    "mvcc_stage_dir_for_manifest",
    "mvcc_stamp_check",
    "read_mvcc_accumulators",
    "record_verified_mvcc_gen",
    "release_mvcc_pin",
    "released_mvcc_manifests",
    "remove_legacy_v1_pieces",
    "reset_mvcc_verification_memo",
    "rewrite_mvcc_read_sql",
    "stage_mvcc_cold_successor",
    "stage_mvcc_successor",
    "verify_mvcc_schema",
    "write_mvcc_accumulators",
]
