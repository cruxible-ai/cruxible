"""Bounded, CTE-safe read-only SQL queries over accepted projection logical views.

Security and MVCC compatibility invariants
(``dev.roadmap_item/core-071-sql-read-cte-safe-authorizer``):
- Eliminates SQLite ``set_authorizer`` view/CTE ambiguity via per-query 128-bit
  nonce-prefixed backing ``TEMP VIEW``s (``__cx_sql_<32hex>_<name>``):
  - Every exposed public logical view (``claims``, ``subjects``, ``claim_types``,
    ``subject_kinds``, ``pins``, ``sources``, ``capture_contracts``, ``citations``,
    and referenced per-kind views ``v_<kind>`` / ``<kind_with_underscores>``) is
    wrapped behind a per-query random nonce ``TEMP VIEW`` that reads the pinned
    MVCC view SQL (or plain ``main`` table on a direct-ledger in-memory handle).
  - SQLite sets ``set_authorizer``'s 5th argument (``view_name``) to the
    innermost expanding view or CTE name. Only our per-query nonce views may
    read internal backing tables (``_mvcc_*``, ``_str_dict``, ``captures``,
    ``citation_uses``, ``source_references``). Because user SQL cannot know
    (and is pre-rejected from naming) the ``__cx_sql_`` nonce prefix, a user CTE
    such as ``WITH claims AS (SELECT * FROM _mvcc_captures)`` can NEVER spoof a
    trusted view context, while legitimate simple, chained, materialized, and
    recursive CTEs (even benign CTEs shadowing a logical view name) work cleanly.
  - Direct reads are restricted strictly to ``dbname == "temp"`` and the active
    public logical view + column allowlist, so raw ``main.*`` tables, internal
    MVCC tables, ``captures``, ``source_references``, ``citation_uses``,
    ``principals``, ``sqlite_master``, ``sqlite_temp_master``, and ``pragma_*``
    table-valued functions are all refused.
- Enforces C14 restricted-capture redaction (and D-R37 d6 derived-capture
  fail-closed redaction) inside the nonce-backed ``citations`` view whenever
  ``can_read_restricted`` is false, so restricted locators and spans cannot be
  filtered or leaked via ``WHERE`` or subqueries.
- Bounds concurrent executions, expression and result sizes, TEMP pages and
  execution time. The interrupt is disarmed before releasing the pooled reader.
- Restores every original MVCC ``TEMP VIEW`` definition cleanly in ``finally:``.
"""

from __future__ import annotations

import re
import secrets
import sqlite3
import threading
from collections.abc import Mapping, Sequence
from typing import Any

from cruxible_client.contracts.errors import ReadRefusalError
from cruxible_client.contracts.primitives import canonical_json
from cruxible_client.contracts.projection import AcceptedCoordinate
from cruxible_client.contracts.sql_read import (
    SQL_MAX_PARAMS,
    SQL_MAX_RESPONSE_BYTES,
    SqlParam,
    SqlReadRequest,
    SqlReadResponse,
)
from cruxible_core.runtime.direct_ledger import run_with_direct_ledger_fallback, scope_for_sql
from cruxible_core.runtime.instance import PlaybillInstance
from cruxible_core.service.read_refusals import resolve_read_coordinate

# Limit work inside SQLite, before Python can see and budget the first row.
# A 64-column SELECT can materialize at most 16 MiB of scalar result data.
_SQL_MAX_VALUE_BYTES = 256 * 1024
_SQL_MAX_COLUMNS = 64
_SQL_MAX_COMPOUND = 16
_SQL_MAX_TEMP_BYTES = 16 * 1024 * 1024
_SQL_SLOTS = threading.BoundedSemaphore(4)

_SQLITE_RECURSIVE = getattr(sqlite3, "SQLITE_RECURSIVE", 33)
_SAFE_KIND_RE = re.compile(r"^[a-zA-Z0-9._-]+$")
_NON_IDENT_RE = re.compile(r"[^a-z0-9]+")
_NONCE_SENTINEL = "__cx_sql_"
# Built-in and common SQLite virtual-table / table-valued-function modules that must
# never be mistaken for ephemeral CTEs even on SQLite builds compiled without
# SQLITE_INTROSPECTION_PRAGMAS (where PRAGMA module_list is unavailable or empty).
_KNOWN_SQLITE_VIRTUAL_TABLES = frozenset(
    {
        "bytecode",
        "carray",
        "completion",
        "csv",
        "dbpage",
        "dbstat",
        "eval",
        "fsdir",
        "fts3",
        "fts3tokenize",
        "fts4",
        "fts4aux",
        "fts5",
        "fts5vocab",
        "generate_series",
        "geopoly",
        "json_each",
        "json_tree",
        "memstat",
        "rtree",
        "rtree_i32",
        "sqlite_dbdata",
        "sqlite_dbpage",
        "sqlite_dbptr",
        "sqlite_stmt",
        "tables_used",
        "zipfile",
    }
)

_COMMON_COLS = frozenset(
    {
        "identity",
        "format_tag",
        "path",
        "artifact_digest",
        "predecessor_digest",
        "revision",
        "lifecycle",
    }
)

_ALLOWED_DIRECT_COLUMNS: Mapping[str, frozenset[str]] = {
    "claims": _COMMON_COLS
    | {
        "statement_digest",
        "claim_type_identity",
        "claim_type_digest",
        "subject_path",
        "subject_selector_scheme",
        "subject_selector_value",
        "predicate",
        "qualifier",
        "role",
        "object_kind",
        "object_path",
        "object_selector_scheme",
        "object_selector_value",
        "literal_type",
        "literal_text",
        "literal_boolean",
        "literal_integer_text",
        "literal_digest",
        "none_of",
        "effective_from_us",
        "effective_until_us",
        "shell_context_digest",
    },
    "subjects": _COMMON_COLS | {"subject_kind", "subject_id"},
    "claim_types": _COMMON_COLS
    | {
        "predicate",
        "object_kind",
        "cardinality",
        "referent_sensitivity",
        "revision_evidence",
        "inverse_key",
        "inverse_key_predicate",
    },
    "subject_kinds": _COMMON_COLS | {"rule", "uniqueness", "key_predicates"},
    "pins": frozenset(
        {
            "source_identity",
            "edge_kind",
            "ordinal",
            "target_identity",
            "target_digest",
            "resolution_status",
            "pin_role",
        }
    ),
    "sources": _COMMON_COLS
    | {
        "source_class",
        "observation",
        "workspace_root",
        "workspace_path",
        "remote_uri",
        "remote_provider",
        "snapshot_digest",
        "snapshot_bytes",
        "snapshot_label",
        "media_type",
        "document_id",
    },
    "capture_contracts": _COMMON_COLS
    | {
        "epistemic_grade",
        "replay_policy_digest",
        "provenance_rule_digest",
        "body_access",
    },
    "citations": frozenset(
        {
            "owner_kind",
            "owner_key",
            "use_key",
            "capture_digest",
            "origin",
            "role",
            "contract_digest",
            "evidence_commitment_digest",
            "observed_content_digest",
            "producer_identity",
            "observed_at_us",
            "logical_source_id",
            "capture_contract_identity",
            "body_access",
            "epistemic_grade",
            "source_kind",
            "source_identity",
            "coordinate_type",
            "source_version_key",
            "selector_type",
            "start_byte",
            "end_byte",
            "start_byte_decimal",
            "end_byte_decimal",
            "ledger_path",
            "cas_content_digest",
            "replayability",
            "redacted",
        }
    ),
}

_KIND_VIEW_COLUMNS = frozenset(
    {
        "subject_id",
        "subject_kind",
        "ref",
        "lifecycle",
        "subject_digest",
        "claim_identity",
        "predicate",
        "qualifier",
        "role",
        "object_kind",
        "value",
        "literal_type",
        "literal_text",
        "literal_boolean",
        "literal_integer_text",
        "literal_digest",
        "object_ref",
        "claim_lifecycle",
        "effective_from_us",
        "effective_until_us",
    }
)

_BASE_LOGICAL_TABLES = (
    "claims",
    "subjects",
    "claim_types",
    "subject_kinds",
    "pins",
    "sources",
    "capture_contracts",
)

_RESERVED_VIEW_NAMES = frozenset(_BASE_LOGICAL_TABLES) | frozenset(
    {
        "attestations",
        "backlinks",
        "capabilities",
        "captures",
        "citation_group_members",
        "citation_uses",
        "citations",
        "contracts",
        "documents",
        "exhaust_promotions",
        "lines",
        "live_file_citations",
        "notes",
        "principals",
        "procedure_mandates",
        "procedures",
        "provider_operations",
        "providers",
        "query_definitions",
        "resolution_contracts",
        "runbooks",
        "source_references",
        "triggers",
    }
)

_ALLOWED_FUNCTIONS = frozenset(
    {
        # Scalar & string
        "abs",
        "char",
        "coalesce",
        "concat",
        "concat_ws",
        "glob",
        "hex",
        "ifnull",
        "iif",
        "instr",
        "length",
        "like",
        "lower",
        "ltrim",
        "max",
        "min",
        "nullif",
        "octet_length",
        "replace",
        "round",
        "rtrim",
        "sign",
        "substr",
        "substring",
        "trim",
        "typeof",
        "unicode",
        "upper",
        # Math
        "ceil",
        "ceiling",
        "floor",
        "mod",
        "pow",
        "power",
        "sqrt",
        "trunc",
        # Date/time (deterministic over passed values)
        "date",
        "datetime",
        "julianday",
        "strftime",
        "time",
        "timediff",
        "unixepoch",
        # Aggregates & windows
        "avg",
        "count",
        "cume_dist",
        "dense_rank",
        "first_value",
        "group_concat",
        "lag",
        "last_value",
        "lead",
        "nth_value",
        "ntile",
        "percent_rank",
        "rank",
        "row_number",
        "string_agg",
        "sum",
        "total",
        # JSON scalar & aggregate helpers (no virtual tables)
        "json",
        "json_array",
        "json_array_length",
        "json_extract",
        "json_group_array",
        "json_group_object",
        "json_object",
        "json_quote",
        "json_type",
        "json_valid",
    }
)

_CREATE_VIEW_PREFIX_RE = re.compile(
    r"^\s*CREATE\s+(?:TEMP(?:ORARY)?\s+)?VIEW\s+(?:IF\s+NOT\s+EXISTS\s+)?"
    r"(?:(?:\"[^\"]+\"|`[^`]+`|\[[^\]]+\]|[A-Za-z_][A-Za-z0-9_]*)\s*\.\s*)?"
    r"(?:\"[^\"]+\"|`[^`]+`|\[[^\]]+\]|[A-Za-z_][A-Za-z0-9_]*)\s+AS\s+",
    re.IGNORECASE,
)
_MVCC_MAIN_TABLE_RE = re.compile(r"\bFROM\s+main\._mvcc_\w+\s+AS\s+t\b", re.IGNORECASE)
_MVCC_DICT_ALIAS_RE = re.compile(r"\bLEFT\s+JOIN\s+main\._str_dict\s+AS\s+(_d\d+)\b", re.IGNORECASE)
_TABLE_ANCHOR_COLS: Mapping[str, str] = {
    "claims": "identity",
    "subjects": "identity",
    "claim_types": "identity",
    "subject_kinds": "identity",
    "pins": "source_identity",
    "sources": "identity",
    "capture_contracts": "identity",
    "citation_uses": "owner_kind",
    "captures": "capture_digest",
    "source_references": "source_ref_key",
}


def _harden_select_for_authorizer(select_sql: str, *, anchor_col: str) -> str:
    """Reference one non-rowid column on each backing source inside the trusted view.

    SQLite invokes ``SQLITE_READ(table, "", dbname, outer_view)`` when a flattened
    ``FROM`` table has zero non-rowid columns authorized during expression resolution
    (such as ``SELECT COUNT(*)`` or an unused ``LEFT JOIN main._str_dict`` arm).
    Adding ``typeof(col) IS NOT NULL`` (which is true for every SQLite value including
    ``NULL`` and never constant-folds away) forces every backing table and dictionary
    alias to authorize inside our nonce view context, eliminating any need for
    lexical ``_str_dict`` exceptions while preserving covering-index pushdown.
    """
    if _MVCC_MAIN_TABLE_RE.search(select_sql) and re.search(r"\bWHERE\b", select_sql, re.I):
        clauses = [f'typeof(t."{anchor_col}") IS NOT NULL']
        for alias in _MVCC_DICT_ALIAS_RE.findall(select_sql):
            clauses.append(f"typeof({alias}.val) IS NOT NULL")
        return f"{select_sql} AND " + " AND ".join(clauses)
    return f'SELECT * FROM ({select_sql}) WHERE typeof("{anchor_col}") IS NOT NULL'


def _table_columns(conn: sqlite3.Connection, table_name: str) -> tuple[str, ...]:
    """Return column names declared on ``main."table_name"`` in schema order."""
    rows = conn.execute(f'PRAGMA main.table_info("{table_name}")').fetchall()
    return tuple(str(row[1]) for row in rows)


def _tokenize_sql_for_analysis(sql: str) -> list[tuple[str, str]]:
    """Tokenize SQLite identifiers and structural punctuation, skipping strings/comments."""
    tokens: list[tuple[str, str]] = []
    i = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        # Line comment: -- ...\n
        if ch == "-" and i + 1 < n and sql[i + 1] == "-":
            nl = sql.find("\n", i + 2)
            i = n if nl == -1 else nl + 1
            continue
        # Block comment: /* ... */
        if ch == "/" and i + 1 < n and sql[i + 1] == "*":
            end = sql.find("*/", i + 2)
            i = n if end == -1 else end + 2
            continue
        # Single-quoted string literal (including '' escapes)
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
            continue
        # Double-quoted or backtick-quoted identifier (doubled delimiter escapes)
        if ch in ('"', "`"):
            quote = ch
            i += 1
            buf: list[str] = []
            while i < n:
                if sql[i] == quote:
                    if i + 1 < n and sql[i + 1] == quote:
                        buf.append(quote)
                        i += 2
                        continue
                    i += 1
                    break
                buf.append(sql[i])
                i += 1
            if buf:
                tokens.append(("quoted_ident", "".join(buf).lower()))
            continue
        # Bracket-quoted identifier: [...]
        if ch == "[":
            end = sql.find("]", i + 1)
            if end == -1:
                ident = sql[i + 1 :]
                i = n
            else:
                ident = sql[i + 1 : end]
                i = end + 1
            if ident:
                tokens.append(("quoted_ident", ident.lower()))
            continue
        # Bare SQLite identifier
        if ch.isalpha() or ch == "_" or ord(ch) >= 0x80:
            start = i
            i += 1
            while i < n and (sql[i].isalnum() or sql[i] in ("_", "$") or ord(sql[i]) >= 0x80):
                i += 1
            tokens.append(("ident", sql[start:i].lower()))
            continue
        if ch in ("(", ")", ","):
            tokens.append(("punct", ch))
        i += 1
    return tokens


def _extract_declared_cte_names(tokens: Sequence[tuple[str, str]]) -> frozenset[str]:
    """Extract lowercase CTE names declared via ``WITH [RECURSIVE] name [(...)] AS (...)``.

    Used as a positive allowlist for unqualified ephemeral CTE probes so SQLite
    builds lacking ``PRAGMA module_list`` can never treat eponymous virtual tables
    (such as ``json_each`` or ``dbstat``) as ephemeral CTEs.
    """
    ctes: set[str] = set()
    n = len(tokens)

    def _skip_parens(pos: int) -> int:
        depth = 0
        while pos < n:
            tok = tokens[pos]
            if tok == ("punct", "("):
                depth += 1
            elif tok == ("punct", ")"):
                depth -= 1
                if depth == 0:
                    return pos + 1
            pos += 1
        return n

    def _scan_range(start: int, end: int) -> None:
        pos = start
        while pos < end:
            if tokens[pos] == ("ident", "with"):
                pos += 1
                if pos < end and tokens[pos] == ("ident", "recursive"):
                    pos += 1
                while pos < end and tokens[pos][0] in ("ident", "quoted_ident"):
                    cte_name = tokens[pos][1]
                    pos += 1
                    if pos < end and tokens[pos] == ("punct", "("):
                        pos = _skip_parens(pos)
                    if pos >= end or tokens[pos] != ("ident", "as"):
                        break
                    pos += 1
                    if pos < end and tokens[pos] == ("ident", "not"):
                        pos += 1
                    if pos < end and tokens[pos] == ("ident", "materialized"):
                        pos += 1
                    if pos >= end or tokens[pos] != ("punct", "("):
                        break
                    ctes.add(cte_name)
                    body_start = pos + 1
                    body_end = _skip_parens(pos)
                    _scan_range(body_start, max(body_start, body_end - 1))
                    pos = body_end
                    if pos < end and tokens[pos] == ("punct", ","):
                        pos += 1
                        continue
                    break
                continue
            pos += 1

    _scan_range(0, n)
    return frozenset(ctes)


def _temp_view_select_map(
    conn: sqlite3.Connection,
    names: Sequence[str],
) -> dict[str, str]:
    """Return ``{view_name: select_sql}`` for existing TEMP VIEWs in ``names``."""
    if not names:
        return {}
    placeholders = ", ".join("?" for _ in names)
    rows = conn.execute(
        "SELECT name, sql FROM sqlite_temp_master "
        f"WHERE type = 'view' AND name IN ({placeholders})",
        tuple(names),
    ).fetchall()
    out: dict[str, str] = {}
    for raw_name, raw_sql in rows:
        name = str(raw_name)
        if not isinstance(raw_sql, str):
            continue
        match = _CREATE_VIEW_PREFIX_RE.match(raw_sql)
        if match is not None:
            select_sql = raw_sql[match.end() :].strip().rstrip(";")
            if select_sql:
                out[name] = select_sql
    return out


def _inline_source(select_map: Mapping[str, str], name: str) -> str:
    """Return a hardened ``(SELECT ...)`` subquery for an MVCC view or plain main table."""
    anchor_col = _TABLE_ANCHOR_COLS[name]
    select_sql = select_map.get(name)
    if select_sql is not None:
        hardened = _harden_select_for_authorizer(select_sql, anchor_col=anchor_col)
        return f"({hardened})"
    return f'(SELECT * FROM main."{name}" WHERE typeof("{anchor_col}") IS NOT NULL)'


def _build_citations_select_sql(
    conn: sqlite3.Connection,
    *,
    can_read_restricted: bool,
) -> str:
    """Build the ``SELECT`` body for ``citations``, inlining MVCC raw evidence views."""
    select_map = _temp_view_select_map(
        conn, ("citation_uses", "captures", "source_references", "capture_contracts")
    )
    template = _CITATIONS_OPEN_SELECT if can_read_restricted else _CITATIONS_REDACTED_SELECT
    return template.format(
        citation_uses_src=_inline_source(select_map, "citation_uses"),
        captures_src=_inline_source(select_map, "captures"),
        source_references_src=_inline_source(select_map, "source_references"),
        capture_contracts_src=_inline_source(select_map, "capture_contracts"),
    )


_CITATIONS_OPEN_SELECT = """
SELECT
  u.owner_kind,
  u.owner_key,
  u.use_key,
  u.capture_digest,
  u.origin,
  u.role,
  c.contract_digest,
  c.evidence_commitment_digest,
  c.observed_content_digest,
  c.producer_identity,
  c.observed_at_us,
  c.logical_source_id,
  cc.identity AS capture_contract_identity,
  COALESCE(cc.body_access, 'restricted') AS body_access,
  cc.epistemic_grade,
  sr.kind AS source_kind,
  sr.source_identity,
  sr.coordinate_type,
  sr.source_version_key,
  sr.selector_type,
  sr.start_byte,
  sr.end_byte,
  sr.start_byte_decimal,
  sr.end_byte_decimal,
  sr.ledger_path,
  sr.cas_content_digest,
  sr.replayability,
  0 AS redacted
FROM {citation_uses_src} u
JOIN {captures_src} c ON c.capture_digest = u.capture_digest
JOIN {source_references_src} sr ON sr.source_ref_key = c.source_ref_key
LEFT JOIN {capture_contracts_src} cc ON cc.artifact_digest = c.contract_digest
"""

# C14 + D-R37 d6 fail-closed projection: missing/superseded CaptureContracts and derived
# Captures (which may transitively depend on restricted inputs) are redacted when the caller
# lacks cruxible_body_read_restricted.
_OPEN_PRED = "(cc.body_access = 'open' AND cc.epistemic_grade != 'derived')"
_CITATIONS_REDACTED_SELECT = f"""
SELECT
  u.owner_kind,
  u.owner_key,
  u.use_key,
  u.capture_digest,
  u.origin,
  u.role,
  c.contract_digest,
  c.evidence_commitment_digest,
  c.observed_content_digest,
  c.producer_identity,
  c.observed_at_us,
  CASE WHEN {_OPEN_PRED} THEN c.logical_source_id ELSE NULL END AS logical_source_id,
  cc.identity AS capture_contract_identity,
  CASE WHEN {_OPEN_PRED} THEN 'open' ELSE 'restricted' END AS body_access,
  cc.epistemic_grade,
  sr.kind AS source_kind,
  CASE WHEN {_OPEN_PRED} THEN sr.source_identity ELSE NULL END AS source_identity,
  CASE WHEN {_OPEN_PRED} THEN sr.coordinate_type ELSE NULL END AS coordinate_type,
  CASE WHEN {_OPEN_PRED} THEN sr.source_version_key ELSE NULL END AS source_version_key,
  CASE WHEN {_OPEN_PRED} THEN sr.selector_type ELSE NULL END AS selector_type,
  CASE WHEN {_OPEN_PRED} THEN sr.start_byte ELSE NULL END AS start_byte,
  CASE WHEN {_OPEN_PRED} THEN sr.end_byte ELSE NULL END AS end_byte,
  CASE WHEN {_OPEN_PRED} THEN sr.start_byte_decimal ELSE NULL END AS start_byte_decimal,
  CASE WHEN {_OPEN_PRED} THEN sr.end_byte_decimal ELSE NULL END AS end_byte_decimal,
  CASE WHEN {_OPEN_PRED} THEN sr.ledger_path ELSE NULL END AS ledger_path,
  CASE WHEN {_OPEN_PRED} THEN sr.cas_content_digest ELSE NULL END AS cas_content_digest,
  sr.replayability,
  CASE WHEN {_OPEN_PRED} THEN 0 ELSE 1 END AS redacted
FROM {{citation_uses_src}} u
JOIN {{captures_src}} c ON c.capture_digest = u.capture_digest
JOIN {{source_references_src}} sr ON sr.source_ref_key = c.source_ref_key
LEFT JOIN {{capture_contracts_src}} cc ON cc.artifact_digest = c.contract_digest
"""


def _normalize_single_sql(raw: str) -> str:
    stripped = raw.strip()
    if stripped.endswith(";"):
        stripped = stripped[:-1].rstrip()
    if not stripped:
        raise ReadRefusalError(
            "cruxible.sql.invalid",
            "SQL query must be a non-empty single SELECT statement.",
            repair_line="Pass a single SELECT (or WITH ... SELECT) statement.",
        )
    return stripped


def _disambiguate_columns(raw_names: Sequence[str]) -> tuple[str, ...]:
    seen: dict[str, int] = {}
    out: list[str] = []
    for name in raw_names:
        count = seen.get(name, 0) + 1
        seen[name] = count
        out.append(name if count == 1 else f"{name}_{count}")
    return tuple(out)


def _discover_referenced_kind_views(
    conn: sqlite3.Connection,
    tokens: frozenset[str],
    existing_names: set[str],
) -> list[tuple[str, str]]:
    """Return ``[(view_name, kind_name), ...]`` for live SubjectKinds referenced in ``tokens``."""
    try:
        rows = conn.execute(
            "SELECT identity FROM subject_kinds WHERE lifecycle = 'live' ORDER BY identity"
        ).fetchall()
    except sqlite3.Error:
        return []
    # Reserve the connection's actual schema too. This includes private MVCC
    # views added since the public list was written. v_<kind> remains available.
    taken = existing_names.union(_RESERVED_VIEW_NAMES)
    matched: list[tuple[str, str]] = []
    for (identity,) in rows:
        if not isinstance(identity, str):
            continue
        kind = identity.removeprefix("SubjectKind:")
        if not _SAFE_KIND_RE.match(kind):
            continue
        base = _NON_IDENT_RE.sub("_", kind.lower()).strip("_")
        if not base or base[0].isdigit():
            base = f"k_{base}"
        candidates = [f"v_{base}"]
        if base not in taken:
            candidates.append(base)
        for view_name in candidates:
            if view_name in taken:
                continue
            taken.add(view_name)
            if view_name in tokens:
                matched.append((view_name, kind))
    return matched


def _kind_view_select_sql(
    kind: str,
    *,
    subjects_src: str,
    claims_src: str,
) -> str:
    kind_sql = kind.replace("'", "''")
    return (
        "SELECT "
        "s.subject_id, "
        "s.subject_kind, "
        "s.subject_kind || '/' || s.subject_id AS ref, "
        "s.lifecycle, "
        "s.artifact_digest AS subject_digest, "
        "c.identity AS claim_identity, "
        "c.predicate, "
        "c.qualifier, "
        "c.role, "
        "c.object_kind, "
        "COALESCE("
        "c.literal_text, "
        "c.literal_integer_text, "
        "CASE c.literal_boolean WHEN 1 THEN 'true' WHEN 0 THEN 'false' END, "
        "CASE WHEN c.object_path LIKE 'subjects/%.json' "
        "THEN substr(c.object_path, 10, length(c.object_path) - 14) "
        "ELSE c.object_path END"
        ") AS value, "
        "c.literal_type, "
        "c.literal_text, "
        "c.literal_boolean, "
        "c.literal_integer_text, "
        "c.literal_digest, "
        "CASE WHEN c.object_path LIKE 'subjects/%.json' "
        "THEN substr(c.object_path, 10, length(c.object_path) - 14) "
        "ELSE c.object_path END AS object_ref, "
        "c.lifecycle AS claim_lifecycle, "
        "c.effective_from_us, "
        "c.effective_until_us "
        f"FROM {subjects_src} s "
        f"LEFT JOIN {claims_src} c ON c.subject_path = s.path AND c.lifecycle = 'live' "
        f"WHERE s.subject_kind = '{kind_sql}'"
    )


def _existing_main_tables(conn: sqlite3.Connection, names: Sequence[str]) -> frozenset[str]:
    if not names:
        return frozenset()
    placeholders = ", ".join("?" for _ in names)
    rows = conn.execute(
        f"SELECT name FROM sqlite_master WHERE type = 'table' AND name IN ({placeholders})",
        tuple(names),
    ).fetchall()
    return frozenset(str(row[0]) for row in rows)


_SQLITE_INT64_MIN = -(1 << 63)
_SQLITE_INT64_MAX = (1 << 63) - 1


def _validate_sql_params(params: Sequence[SqlParam]) -> None:
    for idx, value in enumerate(params):
        if isinstance(value, int) and not isinstance(value, bool):
            if not (_SQLITE_INT64_MIN <= value <= _SQLITE_INT64_MAX):
                display = (
                    str(value) if value.bit_length() <= 128 else f"<{value.bit_length()}-bit int>"
                )
                raise ReadRefusalError(
                    "cruxible.sql.invalid",
                    (
                        f"SQL parameter {idx} ({display}) is outside SQLite's signed 64-bit "
                        f"integer range [{_SQLITE_INT64_MIN}, {_SQLITE_INT64_MAX}]."
                    ),
                    repair_line=(
                        "Pass an integer within [-9223372036854775808, 9223372036854775807], "
                        "or quote it as a string (for example `--param '\"9223372036854775808\"'`)."
                    ),
                )


def execute_bounded_sql(
    conn: sqlite3.Connection,
    *,
    sql: str,
    params: Sequence[SqlParam] = (),
    limit: int = 200,
    timeout_ms: int = 2000,
    can_read_restricted: bool = False,
    max_response_bytes: int = SQL_MAX_RESPONSE_BYTES,
    envelope_overhead_bytes: int = 0,
) -> tuple[tuple[str, ...], tuple[dict[str, Any], ...], bool]:
    """Execute one CTE-safe, authorizer-confined read-only SQL query."""
    statement = _normalize_single_sql(sql)
    _validate_sql_params(params)
    # EXPLAIN invokes the same authorizer actions as its underlying statement.
    # Check the leading keyword separately, ignoring SQLite comments and BOMs.
    analyzed = _tokenize_sql_for_analysis(statement.replace("\ufeff", " "))
    if not analyzed or analyzed[0] not in (("ident", "select"), ("ident", "with")):
        raise ReadRefusalError(
            "cruxible.sql.disallowed",
            "Only a single SELECT or WITH ... SELECT is permitted.",
            repair_line="Pass a SELECT query without EXPLAIN or other commands.",
        )
    tokens = frozenset(val for kind, val in analyzed if kind in ("ident", "quoted_ident"))
    declared_cte_names = _extract_declared_cte_names(analyzed)
    if _NONCE_SENTINEL in statement.lower() or any(t.startswith(_NONCE_SENTINEL) for t in tokens):
        raise ReadRefusalError(
            "cruxible.sql.disallowed",
            "SQL query references a reserved internal view prefix.",
            repair_line="Use only public logical view names without internal prefixes.",
        )

    # If conn is a pooled MVCCReadConnection, ensure its WAL snapshot is pinned
    # (or downgraded to temporal views) before inspecting temp views or reading.
    ensure_pinned = getattr(conn, "_ensure_snapshot_pinned", None)
    if ensure_pinned is not None:
        ensure_pinned()
    # Execute directly on the underlying sqlite3.Connection when given an
    # MVCCReadConnection so read-time SQL rewriting (such as rewriting LEFT JOIN
    # claims to _lj_claims) never runs behind the authorizer's back.
    raw_conn: sqlite3.Connection = getattr(conn, "raw_connection", conn)

    nonce_prefix = f"{_NONCE_SENTINEL}{secrets.token_hex(16)}_"
    # Track TEMP VIEWs created/swapped so finally: restores original MVCC TEMP VIEWs cleanly.
    restored_mvcc_views: list[tuple[str, str]] = []  # (view_name, original_select_sql)
    created_public_views: list[str] = []  # public temp views created purely for this query
    created_nonce_views: list[str] = []  # nonce-prefixed backing temp views
    allowed_public_cols: dict[str, frozenset[str]] = {}
    trusted_nonce_views: set[str] = set()
    previous_limits: dict[int, int] = {}
    previous_temp_pages: int | None = None
    value_limit = max(1, min(_SQL_MAX_VALUE_BYTES, max_response_bytes))

    timed_out = threading.Event()
    timer: threading.Timer | None = None

    interrupt_lock = threading.Lock()

    def _interrupt() -> None:
        with interrupt_lock:
            if timer is not None:
                timed_out.set()
                raw_conn.interrupt()

    try:
        mvcc_base_selects = _temp_view_select_map(raw_conn, _BASE_LOGICAL_TABLES)
        main_base_tables = _existing_main_tables(raw_conn, _BASE_LOGICAL_TABLES)

        # 1. Discover any referenced per-kind views BEFORE swapping temp.subject_kinds.
        db_object_names: set[str] = set(_KNOWN_SQLITE_VIRTUAL_TABLES) | {
            str(row[0]).lower()
            for row in raw_conn.execute(
                "SELECT name FROM sqlite_master UNION ALL SELECT name FROM sqlite_temp_master"
            ).fetchall()
        }
        kind_views = _discover_referenced_kind_views(raw_conn, tokens, db_object_names)

        # 2. Wrap ONLY referenced base logical views behind per-query 128-bit nonce TEMP VIEWs.
        #    When a view exists as an MVCC TEMP VIEW, preserve its exact SELECT definition
        #    (hardened with non-rowid column references) so MVCC generation visibility and
        #    indexed seeks are preserved 100% with zero authorizer bypass exceptions.
        for base_name in _BASE_LOGICAL_TABLES:
            if base_name not in tokens:
                continue
            orig_select = mvcc_base_selects.get(base_name)
            if orig_select is None and base_name not in main_base_tables:
                continue
            nonce_name = f"{nonce_prefix}{base_name}"
            if orig_select is not None:
                hardened_select = _harden_select_for_authorizer(
                    orig_select, anchor_col=_TABLE_ANCHOR_COLS[base_name]
                )
                raw_conn.execute(f'CREATE TEMP VIEW "{nonce_name}" AS {hardened_select}')
                created_nonce_views.append(nonce_name)
                raw_conn.execute(f'DROP VIEW temp."{base_name}"')
                restored_mvcc_views.append((base_name, orig_select))
                allowed_cols = _ALLOWED_DIRECT_COLUMNS[base_name]
            else:
                actual_cols = _table_columns(raw_conn, base_name)
                exposed_cols = tuple(
                    c for c in actual_cols if c in _ALLOWED_DIRECT_COLUMNS[base_name]
                )
                if not exposed_cols:
                    continue
                cols_sql = ", ".join(f'"{c}"' for c in exposed_cols)
                anchor_col = (
                    _TABLE_ANCHOR_COLS[base_name]
                    if _TABLE_ANCHOR_COLS[base_name] in exposed_cols
                    else exposed_cols[0]
                )
                raw_conn.execute(
                    f'CREATE TEMP VIEW "{nonce_name}" AS '
                    f'SELECT {cols_sql} FROM main."{base_name}" '
                    f'WHERE typeof("{anchor_col}") IS NOT NULL'
                )
                created_nonce_views.append(nonce_name)
                created_public_views.append(base_name)
                allowed_cols = frozenset(exposed_cols)
            raw_conn.execute(f'CREATE TEMP VIEW "{base_name}" AS SELECT * FROM temp."{nonce_name}"')
            trusted_nonce_views.add(nonce_name)
            allowed_public_cols[base_name] = allowed_cols

        # 3. Citations view (C14 & D-R37 d6 fail-closed redaction) behind its own nonce view.
        if "citations" in tokens:
            citations_select = _build_citations_select_sql(
                raw_conn, can_read_restricted=can_read_restricted
            )
            nonce_name = f"{nonce_prefix}citations"
            raw_conn.execute(f'CREATE TEMP VIEW "{nonce_name}" AS {citations_select}')
            created_nonce_views.append(nonce_name)
            raw_conn.execute(f'CREATE TEMP VIEW "citations" AS SELECT * FROM temp."{nonce_name}"')
            created_public_views.append("citations")
            trusted_nonce_views.add(nonce_name)
            allowed_public_cols["citations"] = _ALLOWED_DIRECT_COLUMNS["citations"]

        # 4. Per-kind views (v_<kind> and non-colliding <kind_with_underscores>) behind nonce views.
        if kind_views:
            subjects_src = _inline_source(mvcc_base_selects, "subjects")
            claims_src = _inline_source(mvcc_base_selects, "claims")
            for view_name, kind_name in kind_views:
                nonce_name = f"{nonce_prefix}{view_name}"
                select_sql = _kind_view_select_sql(
                    kind_name, subjects_src=subjects_src, claims_src=claims_src
                )
                raw_conn.execute(f'CREATE TEMP VIEW "{nonce_name}" AS {select_sql}')
                created_nonce_views.append(nonce_name)
                raw_conn.execute(
                    f'CREATE TEMP VIEW "{view_name}" AS SELECT * FROM temp."{nonce_name}"'
                )
                created_public_views.append(view_name)
                trusted_nonce_views.add(nonce_name)
                allowed_public_cols[view_name] = _KIND_VIEW_COLUMNS

        if (created_nonce_views or created_public_views or restored_mvcc_views) and hasattr(
            conn, "_dirty_temp"
        ):
            conn._dirty_temp = True  # noqa: SLF001

        # Snapshot every existing table/view across main and temp plus registered
        # virtual-table modules (e.g. json_each, dbstat) AND a static blocklist of
        # known SQLite virtual tables (for builds without SQLITE_INTROSPECTION_PRAGMAS)
        # so unqualified ``SQLITE_READ(name, "", None, None)`` probes for
        # MATERIALIZED/recursive CTEs can NEVER resolve to any real database object
        # or eponymous virtual table.
        db_object_names.update(trusted_nonce_views)
        db_object_names.update(allowed_public_cols)
        try:
            db_object_names.update(
                str(row[0]).lower() for row in raw_conn.execute("PRAGMA module_list").fetchall()
            )
        except sqlite3.Error:
            pass
        all_db_objects = frozenset(db_object_names)

        denied = False

        def _deny() -> int:
            nonlocal denied
            denied = True
            return sqlite3.SQLITE_DENY

        def _authorizer(
            action: int,
            arg1: str | None,
            arg2: str | None,
            dbname: str | None,
            view_name: str | None,
        ) -> int:
            if action in (sqlite3.SQLITE_SELECT, _SQLITE_RECURSIVE):
                return sqlite3.SQLITE_OK
            if action == sqlite3.SQLITE_FUNCTION:
                fn_name = (arg2 or "").lower()
                return sqlite3.SQLITE_OK if fn_name in _ALLOWED_FUNCTIONS else _deny()
            if action == sqlite3.SQLITE_READ:
                v = (view_name or "").lower()
                t = (arg1 or "").lower()
                c = (arg2 or "").lower()
                # 1. Inside one of our per-query 128-bit-nonce TEMP VIEWs:
                #    only our nonce views can ever produce this view_name, never a user CTE.
                if v in trusted_nonce_views:
                    return sqlite3.SQLITE_OK
                # 2. Expanding a public wrapper view into its exact nonce backing view.
                if t in trusted_nonce_views:
                    expected_wrapper = t.removeprefix(nonce_prefix)
                    if dbname == "temp" and v == expected_wrapper:
                        return sqlite3.SQLITE_OK
                    return _deny()
                # 3. Unqualified empty-column probe for ephemeral CTEs (e.g.
                #    ``WITH c AS MATERIALIZED (...) SELECT COUNT(*) FROM c`` or
                #    ``WITH RECURSIVE r(...) AS (...) SELECT COUNT(*) FROM r``).
                #    SQLite passes dbname=None for both CTEs and unqualified COUNT(*)
                #    on real tables / eponymous virtual tables, so allow ONLY names
                #    that cannot resolve to any unexposed object, module, or system table.
                if dbname is None and c == "":
                    if t in allowed_public_cols or (
                        t in declared_cte_names
                        and t not in all_db_objects
                        and not t.startswith(("sqlite_", "pragma_", _NONCE_SENTINEL))
                    ):
                        return sqlite3.SQLITE_OK
                    return _deny()
                # 4. Any user query, subquery, or CTE reading an exposed public logical
                #    view in schema "temp" on allowlisted columns only.
                if dbname == "temp":
                    allowed_cols = allowed_public_cols.get(t)
                    if allowed_cols is not None and (c == "" or c in allowed_cols):
                        return sqlite3.SQLITE_OK
                return _deny()
            return _deny()

        # Never relax a tighter limit on a borrowed connection. TEMP here
        # names the connection-local schema, never the accepted projection.
        page_size = raw_conn.execute("PRAGMA temp.page_size").fetchone()[0]
        temp_pages = raw_conn.execute("PRAGMA temp.max_page_count").fetchone()[0]
        max_pages = max(1, _SQL_MAX_TEMP_BYTES // page_size)
        if temp_pages > max_pages:
            previous_temp_pages = temp_pages
            raw_conn.execute(f"PRAGMA temp.max_page_count = {max_pages}").fetchone()

        for category, cap in (
            (sqlite3.SQLITE_LIMIT_LENGTH, value_limit),
            (sqlite3.SQLITE_LIMIT_COLUMN, _SQL_MAX_COLUMNS),
            (sqlite3.SQLITE_LIMIT_COMPOUND_SELECT, _SQL_MAX_COMPOUND),
            (sqlite3.SQLITE_LIMIT_EXPR_DEPTH, 128),
            (sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, SQL_MAX_PARAMS),
        ):
            if raw_conn.getlimit(category) > cap:
                previous_limits[category] = raw_conn.setlimit(category, cap)

        timer = threading.Timer(timeout_ms / 1000.0, _interrupt)
        timer.daemon = True
        raw_conn.set_authorizer(_authorizer)
        timer.start()

        cursor: sqlite3.Cursor | None = None
        try:
            cursor = raw_conn.execute(statement, tuple(params))
            if cursor.description is None:
                raise ReadRefusalError(
                    "cruxible.sql.disallowed",
                    "Only read-only SELECT statements are permitted.",
                    repair_line="Use a single SELECT (or WITH ... SELECT) statement.",
                )
            columns = _disambiguate_columns([desc[0] for desc in cursor.description])
            cols_bytes = len(canonical_json(list(columns)).encode("utf-8"))
            if envelope_overhead_bytes > 0:
                # envelope_overhead_bytes already includes empty "columns":[] (2 bytes)
                total_bytes = envelope_overhead_bytes + (cols_bytes - 2)
            else:
                total_bytes = len(
                    canonical_json(
                        {
                            "columns": list(columns),
                            "rows": [],
                            "row_count": limit,
                            "truncated": True,
                        }
                    ).encode("utf-8")
                )
            if total_bytes > max_response_bytes:
                raise ReadRefusalError(
                    "cruxible.sql.response_too_large",
                    f"SQL result exceeded maximum response size of {max_response_bytes} bytes.",
                    repair_line="Select fewer columns, filter rows, or pass a smaller limit.",
                )
            result_rows: list[dict[str, Any]] = []
            truncated = False
            while len(result_rows) < limit:
                raw_row = cursor.fetchone()
                if raw_row is None:
                    break
                row_dict: dict[str, Any] = {}
                for col, val in zip(columns, raw_row, strict=True):
                    if isinstance(val, (bytes, bytearray, memoryview)):
                        raise ReadRefusalError(
                            "cruxible.sql.disallowed",
                            "Binary BLOB values cannot be returned from read-only SQL.",
                            repair_line=(
                                "Select text, integer, real, or null columns (or wrap in hex())."
                            ),
                        )
                    row_dict[col] = val
                # Avoid constructing a large JSON string for a row whose text
                # alone already exceeds the remaining UTF-8 response budget.
                if sum(len(v) for v in row_dict.values() if isinstance(v, str)) > (
                    max_response_bytes - total_bytes
                ):
                    raise ReadRefusalError(
                        "cruxible.sql.response_too_large",
                        f"SQL result exceeded maximum response size of {max_response_bytes} bytes.",
                        repair_line="Select fewer columns, filter rows, or pass a smaller limit.",
                    )
                row_bytes = len(canonical_json(row_dict).encode("utf-8"))
                sep_bytes = 1 if result_rows else 0
                if total_bytes + sep_bytes + row_bytes > max_response_bytes:
                    raise ReadRefusalError(
                        "cruxible.sql.response_too_large",
                        f"SQL result exceeded maximum response size of {max_response_bytes} bytes.",
                        repair_line="Select fewer columns, filter rows, or pass a smaller limit.",
                    )
                total_bytes += sep_bytes + row_bytes
                result_rows.append(row_dict)
            else:
                truncated = cursor.fetchone() is not None
        except ReadRefusalError:
            raise
        except sqlite3.DataError as exc:
            msg = str(exc)
            if "too big" in msg.lower():
                raise ReadRefusalError(
                    "cruxible.sql.response_too_large",
                    f"SQL value or record exceeded the {value_limit}-byte SQLite limit.",
                    repair_line="Select fewer columns, shorter substrings, or a smaller limit.",
                ) from exc
            raise ReadRefusalError(
                "cruxible.sql.invalid",
                f"SQL query failed: {msg}",
                repair_line="Fix the SQL syntax, table/column names, or bound parameters.",
            ) from exc
        except sqlite3.OperationalError as exc:
            msg = str(exc)
            if timed_out.is_set() or "interrupted" in msg.lower():
                raise ReadRefusalError(
                    "cruxible.sql.timeout",
                    f"SQL query exceeded timeout of {timeout_ms} ms.",
                    http_status=408,
                    repair_line="Add a WHERE filter, reduce joins, or lower limit.",
                ) from exc
            if "too big" in msg.lower():
                raise ReadRefusalError(
                    "cruxible.sql.response_too_large",
                    f"SQL value or record exceeded the {value_limit}-byte SQLite limit.",
                    repair_line="Select fewer columns, shorter substrings, or a smaller limit.",
                ) from exc
            if denied or "not authorized" in msg.lower() or "prohibited" in msg.lower():
                raise ReadRefusalError(
                    "cruxible.sql.disallowed",
                    f"SQL query refused by read-only authorizer: {msg}",
                    repair_line=(
                        "Query only allowed logical views (claims, subjects, claim_types, "
                        "subject_kinds, pins, sources, capture_contracts, citations, or v_<kind>) "
                        "using SELECT (or WITH ... SELECT) and pure SQLite functions."
                    ),
                ) from exc
            raise ReadRefusalError(
                "cruxible.sql.invalid",
                f"SQL query failed: {msg}",
                repair_line="Fix the SQL syntax, table/column names, or bound parameters.",
            ) from exc
        except OverflowError as exc:
            raise ReadRefusalError(
                "cruxible.sql.invalid",
                (
                    f"SQL parameter is outside SQLite's signed 64-bit integer range "
                    f"[{_SQLITE_INT64_MIN}, {_SQLITE_INT64_MAX}]: {exc}"
                ),
                repair_line=(
                    "Pass an integer within [-9223372036854775808, 9223372036854775807], "
                    "or quote it as a string (for example `--param '\"9223372036854775808\"'`)."
                ),
            ) from exc
        except (sqlite3.ProgrammingError, sqlite3.DatabaseError, ValueError, TypeError) as exc:
            msg = str(exc)
            if denied or "not authorized" in msg.lower() or "prohibited" in msg.lower():
                raise ReadRefusalError(
                    "cruxible.sql.disallowed",
                    f"SQL query refused by read-only authorizer: {msg}",
                    repair_line="Use a single read-only SELECT over allowed logical views.",
                ) from exc
            raise ReadRefusalError(
                "cruxible.sql.invalid",
                f"SQL query rejected: {msg}",
                repair_line="Pass one valid SELECT statement and scalar positional params.",
            ) from exc
        finally:
            if cursor is not None:
                cursor.close()

        return columns, tuple(result_rows), truncated
    finally:
        # cancel() alone does not stop an already-dispatched callback. Wait
        # for an in-flight interrupt and disarm any late callback under the lock.
        with interrupt_lock:
            if timer is not None:
                timer.cancel()
                timer = None
        raw_conn.set_authorizer(None)
        cleanup_failed = False
        for category, previous in previous_limits.items():
            try:
                raw_conn.setlimit(category, previous)
            except sqlite3.Error:
                cleanup_failed = True
        if previous_temp_pages is not None:
            try:
                raw_conn.execute(f"PRAGMA temp.max_page_count = {previous_temp_pages}").fetchone()
            except sqlite3.Error:
                cleanup_failed = True
        # Drop temporary public views we created purely for this query.
        for view_name in reversed(created_public_views):
            try:
                raw_conn.execute(f'DROP VIEW IF EXISTS temp."{view_name}"')
            except sqlite3.Error:
                cleanup_failed = True
        # Restore every MVCC TEMP VIEW we temporarily wrapped.
        for view_name, orig_select in reversed(restored_mvcc_views):
            try:
                raw_conn.execute(f'DROP VIEW IF EXISTS temp."{view_name}"')
                raw_conn.execute(f'CREATE TEMP VIEW "{view_name}" AS {orig_select}')
            except sqlite3.Error:
                cleanup_failed = True
        # Drop all per-query nonce backing views.
        for nonce_name in reversed(created_nonce_views):
            try:
                raw_conn.execute(f'DROP VIEW IF EXISTS temp."{nonce_name}"')
            except sqlite3.Error:
                cleanup_failed = True
        if cleanup_failed and hasattr(conn, "_pool_poisoned"):
            conn._pool_poisoned = True  # noqa: SLF001


def service_playbill_sql(
    instance: PlaybillInstance,
    *,
    request: SqlReadRequest,
    can_read_restricted: bool,
) -> SqlReadResponse:
    """Run one bounded, CTE-safe read-only SQL query at an accepted coordinate."""
    if not _SQL_SLOTS.acquire(blocking=False):
        raise ReadRefusalError(
            "cruxible.sql.busy",
            "Concurrent SQL request limit reached.",
            http_status=429,
            repair_line="Retry after an active query finishes.",
        )
    try:
        return _run_admitted_sql(instance, request=request, can_read_restricted=can_read_restricted)
    finally:
        _SQL_SLOTS.release()


def _run_admitted_sql(
    instance: PlaybillInstance,
    *,
    request: SqlReadRequest,
    can_read_restricted: bool,
) -> SqlReadResponse:
    coordinate = resolve_read_coordinate(instance, at=request.at)
    public_coord = AcceptedCoordinate(
        git_oid=coordinate.git_oid,
        semantic_root=coordinate.semantic_root,
        generation_root=coordinate.generation_root,
        compiler_digest=coordinate.compiler.rule_digest,
    )
    shell_bytes = len(
        SqlReadResponse(
            coordinate=public_coord,
            columns=(),
            rows=(),
            row_count=request.limit,
            truncated=True,
            redacted_restricted_citations=not can_read_restricted,
        )
        .model_dump_json()
        .encode("utf-8")
    )

    def _run_sql() -> tuple[tuple[str, ...], tuple[dict[str, Any], ...], bool]:
        with instance.bind_accepted_projection(coordinate) as projection:
            return execute_bounded_sql(
                projection._connection,  # noqa: SLF001
                sql=request.sql,
                params=request.params,
                limit=request.limit,
                timeout_ms=request.timeout_ms,
                can_read_restricted=can_read_restricted,
                envelope_overhead_bytes=shell_bytes,
            )

    from cruxible_core.storage.cas import BodyAccessContext

    (columns, rows, truncated), notices = run_with_direct_ledger_fallback(
        instance,
        coordinate,
        scope_factory=scope_for_sql,
        operation=_run_sql,
        access=BodyAccessContext(
            principal_id="sql",
            can_read_body=True,
            can_read_restricted=can_read_restricted,
        ),
    )
    response = SqlReadResponse(
        coordinate=public_coord,
        columns=columns,
        rows=rows,
        row_count=len(rows),
        truncated=truncated,
        redacted_restricted_citations=not can_read_restricted,
        notices=notices,
    )
    if len(response.model_dump_json().encode("utf-8")) > SQL_MAX_RESPONSE_BYTES:
        raise ReadRefusalError(
            "cruxible.sql.response_too_large",
            f"SQL result exceeded maximum response size of {SQL_MAX_RESPONSE_BYTES} bytes.",
            repair_line="Select fewer columns, filter rows, or pass a smaller limit.",
        )
    return response


__all__ = ["execute_bounded_sql", "service_playbill_sql"]
