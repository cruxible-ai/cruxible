"""Bounded read-only SQL queries over accepted projection logical tables and views.

Security and compatibility invariants:
- Queries ONLY logical projection table names (``claims``, ``subjects``, ``claim_types``,
  ``subject_kinds``, ``pins``, ``sources``, ``capture_contracts``, ``citation_uses``,
  ``captures``, ``source_references``) so it stays compatible with MVCC ``TEMP VIEW``
  connections.
- Installs a strict SQLite ``set_authorizer`` allowing only ``SQLITE_SELECT``,
  ``SQLITE_RECURSIVE``, allowlisted pure functions, and ``SQLITE_READ`` on an explicit
  table/column allowlist (direct access to raw ``captures``, ``source_references``,
  ``citation_uses``, ``principals``, ``sqlite_master``, and internal tables is denied,
  including when those tables are themselves ``TEMP VIEW``s).
- Enforces C14 restricted-capture redaction (and D-R37 d6 derived-capture fail-closed
  redaction) inside the ``citations`` temporary view whenever ``can_read_restricted``
  is false, so restricted locators and spans cannot even be filtered in ``WHERE``.
- Bounds execution with ``threading.Timer(..., conn.interrupt)``, ``limit + 1``
  truncation probing, single-statement execution, and a 2 MiB response byte cap.
"""

from __future__ import annotations

import json
import re
import sqlite3
import threading
from collections.abc import Mapping, Sequence
from typing import Any

from cruxible_client.contracts.errors import ReadRefusalError
from cruxible_client.contracts.projection import AcceptedCoordinate
from cruxible_client.contracts.sql_read import (
    SQL_MAX_RESPONSE_BYTES,
    SqlParam,
    SqlReadRequest,
    SqlReadResponse,
)
from cruxible_core.runtime.instance import PlaybillInstance
from cruxible_core.service.read_refusals import resolve_read_coordinate

_SQLITE_RECURSIVE = getattr(sqlite3, "SQLITE_RECURSIVE", 33)
_SAFE_KIND_RE = re.compile(r"^[a-zA-Z0-9._-]+$")
_NON_IDENT_RE = re.compile(r"[^a-z0-9]+")

_COMMON_COLS = frozenset(
    {
        "identity",
        "kind",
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

# Logical projection table names that may themselves be TEMP VIEWs under MVCC.
# Raw evidence tables (citation_uses, captures, source_references) are deliberately
# excluded so direct queries like `SELECT count(*) FROM captures` cannot bypass the
# authorizer via MVCC TEMP VIEW expansion; the `citations` TEMP VIEW inlines their
# pinned TEMP VIEW SELECT definitions directly.
_TRUSTED_INNER_VIEWS = frozenset(
    {
        "claims",
        "subjects",
        "claim_types",
        "subject_kinds",
        "pins",
        "sources",
        "capture_contracts",
    }
)

_RESERVED_VIEW_NAMES = _TRUSTED_INNER_VIEWS | frozenset(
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


def _extract_sql_identifiers(sql: str) -> frozenset[str]:
    """Extract lowercase SQLite identifiers, skipping string literals and comments."""
    idents: set[str] = set()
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
                idents.add("".join(buf).lower())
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
                idents.add(ident.lower())
            continue
        # Bare SQLite identifier
        if ch.isalpha() or ch == "_" or ord(ch) >= 0x80:
            start = i
            i += 1
            while i < n and (sql[i].isalnum() or sql[i] in ("_", "$") or ord(sql[i]) >= 0x80):
                i += 1
            idents.add(sql[start:i].lower())
            continue
        i += 1
    return frozenset(idents)


def _inline_temp_view_sources(
    conn: sqlite3.Connection,
    names: Sequence[str],
) -> dict[str, str]:
    """Return ``(SELECT ...)`` subquery text for MVCC TEMP VIEWs, or bare table names."""
    placeholders = ", ".join("?" for _ in names)
    rows = conn.execute(
        "SELECT name, sql FROM sqlite_temp_master "
        f"WHERE type = 'view' AND name IN ({placeholders})",
        tuple(names),
    ).fetchall()
    sources: dict[str, str] = {name: name for name in names}
    for raw_name, raw_sql in rows:
        name = str(raw_name)
        if not isinstance(raw_sql, str):
            continue
        match = _CREATE_VIEW_PREFIX_RE.match(raw_sql)
        if match is not None:
            select_sql = raw_sql[match.end() :].strip().rstrip(";")
            if select_sql:
                sources[name] = f"({select_sql})"
    return sources


def _build_citations_view_sql(
    conn: sqlite3.Connection,
    *,
    can_read_restricted: bool,
) -> str:
    """Build the ``citations`` TEMP VIEW, inlining MVCC raw evidence views."""
    src = _inline_temp_view_sources(conn, ("citation_uses", "captures", "source_references"))
    template = _CITATIONS_OPEN_SQL if can_read_restricted else _CITATIONS_REDACTED_SQL
    return template.format(
        citation_uses_src=src["citation_uses"],
        captures_src=src["captures"],
        source_references_src=src["source_references"],
    )


_CITATIONS_OPEN_SQL = """
CREATE TEMP VIEW citations AS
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
LEFT JOIN capture_contracts cc ON cc.artifact_digest = c.contract_digest
"""

# C14 + D-R37 d6 fail-closed projection: missing/superseded CaptureContracts and derived
# Captures (which may transitively depend on restricted inputs) are redacted when the caller
# lacks cruxible_body_read_restricted.
_OPEN_PRED = "(cc.body_access = 'open' AND cc.epistemic_grade != 'derived')"
_CITATIONS_REDACTED_SQL = f"""
CREATE TEMP VIEW citations AS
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
LEFT JOIN capture_contracts cc ON cc.artifact_digest = c.contract_digest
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


def _create_kind_views(
    conn: sqlite3.Connection,
    tokens: frozenset[str],
) -> list[str]:
    """Create temporary per-kind logical views only for kinds referenced in ``tokens``."""
    created: list[str] = []
    rows = conn.execute(
        "SELECT identity FROM subject_kinds WHERE lifecycle = 'live' ORDER BY identity"
    ).fetchall()
    taken = set(_RESERVED_VIEW_NAMES)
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
        kind_sql = kind.replace("'", "''")
        for view_name in candidates:
            if view_name in taken or view_name not in tokens:
                continue
            taken.add(view_name)
            conn.execute(
                f'CREATE TEMP VIEW "{view_name}" AS '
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
                "FROM subjects s "
                "LEFT JOIN claims c ON c.subject_path = s.path AND c.lifecycle = 'live' "
                f"WHERE s.subject_kind = '{kind_sql}'"
            )
            created.append(view_name)
    return created


def execute_bounded_sql(
    conn: sqlite3.Connection,
    *,
    sql: str,
    params: Sequence[SqlParam] = (),
    limit: int = 200,
    timeout_ms: int = 2000,
    can_read_restricted: bool = False,
    max_response_bytes: int = SQL_MAX_RESPONSE_BYTES,
) -> tuple[tuple[str, ...], tuple[dict[str, Any], ...], bool]:
    """Execute one authorizer-confined read-only SQL query on a projection connection."""
    statement = _normalize_single_sql(sql)
    tokens = _extract_sql_identifiers(statement)
    user_refs_str_dict = "_str_dict" in tokens
    # Execute directly on the underlying sqlite3.Connection when given an
    # MVCCReadConnection so read-time SQL rewriting (such as rewriting LEFT JOIN
    # claims to _lj_claims) never runs behind the authorizer's back.
    raw_conn: sqlite3.Connection = getattr(conn, "raw_connection", conn)
    created_views: list[str] = []
    timed_out = threading.Event()
    timer: threading.Timer | None = None

    def _interrupt() -> None:
        timed_out.set()
        raw_conn.interrupt()

    try:
        has_citations_view = "citations" in tokens
        if has_citations_view:
            raw_conn.execute(
                _build_citations_view_sql(raw_conn, can_read_restricted=can_read_restricted)
            )
            created_views.append("citations")
        kind_views = _create_kind_views(raw_conn, tokens)
        created_views.extend(kind_views)
        if created_views and hasattr(conn, "_dirty_temp"):
            conn._dirty_temp = True  # noqa: SLF001

        allowed_direct: dict[str, frozenset[str]] = {
            k: v for k, v in _ALLOWED_DIRECT_COLUMNS.items() if k != "citations"
        }
        if has_citations_view:
            allowed_direct["citations"] = _ALLOWED_DIRECT_COLUMNS["citations"]
        for vname in kind_views:
            allowed_direct[vname] = _KIND_VIEW_COLUMNS
        trusted_views = _TRUSTED_INNER_VIEWS | frozenset(created_views)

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
                if view_name is not None:
                    return sqlite3.SQLITE_OK if view_name.lower() in trusted_views else _deny()
                if dbname not in ("main", "temp", None):
                    return _deny()
                table = (arg1 or "").lower()
                col = (arg2 or "").lower()
                # SQLite's omit-noop-join optimizer emits SQLITE_READ("_str_dict", "",
                # "main", None) when flattening an MVCC TEMP VIEW's unused LEFT JOIN
                # main._str_dict arm. Allow that empty-column probe ONLY when the user
                # SQL never references _str_dict as an identifier.
                if (
                    table == "_str_dict"
                    and col == ""
                    and dbname == "main"
                    and not user_refs_str_dict
                ):
                    return sqlite3.SQLITE_OK
                allowed_cols = allowed_direct.get(table)
                if allowed_cols is None:
                    return _deny()
                return sqlite3.SQLITE_OK if (col == "" or col in allowed_cols) else _deny()
            return _deny()

        timer = threading.Timer(timeout_ms / 1000.0, _interrupt)
        timer.daemon = True
        raw_conn.set_authorizer(_authorizer)
        timer.start()

        try:
            cursor = raw_conn.execute(statement, tuple(params))
            if cursor.description is None:
                raise ReadRefusalError(
                    "cruxible.sql.disallowed",
                    "Only read-only SELECT statements are permitted.",
                    repair_line="Use a single SELECT (or WITH ... SELECT) statement.",
                )
            columns = _disambiguate_columns([desc[0] for desc in cursor.description])
            raw_rows = cursor.fetchmany(limit + 1)
        except ReadRefusalError:
            raise
        except sqlite3.OperationalError as exc:
            msg = str(exc)
            if timed_out.is_set() or "interrupted" in msg.lower():
                raise ReadRefusalError(
                    "cruxible.sql.timeout",
                    f"SQL query exceeded timeout of {timeout_ms} ms.",
                    http_status=408,
                    repair_line="Add a WHERE filter, reduce joins, or lower limit.",
                ) from exc
            if denied or "not authorized" in msg.lower() or "prohibited" in msg.lower():
                raise ReadRefusalError(
                    "cruxible.sql.disallowed",
                    f"SQL query refused by read-only authorizer: {msg}",
                    repair_line=(
                        "Query only allowed logical tables (claims, subjects, claim_types, "
                        "subject_kinds, pins, sources, capture_contracts, citations, or v_<kind>) "
                        "using SELECT and pure SQLite functions."
                    ),
                ) from exc
            raise ReadRefusalError(
                "cruxible.sql.invalid",
                f"SQL query failed: {msg}",
                repair_line="Fix the SQL syntax, table/column names, or bound parameters.",
            ) from exc
        except (sqlite3.ProgrammingError, sqlite3.DatabaseError, ValueError, TypeError) as exc:
            msg = str(exc)
            if denied or "not authorized" in msg.lower() or "prohibited" in msg.lower():
                raise ReadRefusalError(
                    "cruxible.sql.disallowed",
                    f"SQL query refused by read-only authorizer: {msg}",
                    repair_line="Use a single read-only SELECT over allowed logical tables.",
                ) from exc
            raise ReadRefusalError(
                "cruxible.sql.invalid",
                f"SQL query rejected: {msg}",
                repair_line="Pass one valid SELECT statement and scalar positional params.",
            ) from exc

        truncated = len(raw_rows) > limit
        kept = raw_rows[:limit]
        result_rows: list[dict[str, Any]] = []
        total_bytes = 2
        for raw_row in kept:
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
            total_bytes += len(
                json.dumps(row_dict, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
            )
            if total_bytes > max_response_bytes:
                raise ReadRefusalError(
                    "cruxible.sql.response_too_large",
                    f"SQL result exceeded maximum response size of {max_response_bytes} bytes.",
                    repair_line="Select fewer columns, filter rows, or pass a smaller limit.",
                )
            result_rows.append(row_dict)
        return columns, tuple(result_rows), truncated
    finally:
        if timer is not None:
            timer.cancel()
        raw_conn.set_authorizer(None)
        for view_name in reversed(created_views):
            try:
                raw_conn.execute(f'DROP VIEW IF EXISTS temp."{view_name}"')
            except sqlite3.Error:
                pass


def service_playbill_sql(
    instance: PlaybillInstance,
    *,
    request: SqlReadRequest,
    can_read_restricted: bool,
) -> SqlReadResponse:
    """Run one bounded read-only SQL query against an instance's accepted projection."""
    coordinate = resolve_read_coordinate(instance, at=request.at)
    with instance.bind_accepted_projection(coordinate) as projection:
        columns, rows, truncated = execute_bounded_sql(
            projection._connection,  # noqa: SLF001
            sql=request.sql,
            params=request.params,
            limit=request.limit,
            timeout_ms=request.timeout_ms,
            can_read_restricted=can_read_restricted,
        )
    return SqlReadResponse(
        coordinate=AcceptedCoordinate(
            git_oid=coordinate.git_oid,
            semantic_root=coordinate.semantic_root,
            generation_root=coordinate.generation_root,
            compiler_digest=coordinate.compiler.rule_digest,
        ),
        columns=columns,
        rows=rows,
        row_count=len(rows),
        truncated=truncated,
        redacted_restricted_citations=not can_read_restricted,
    )


__all__ = ["execute_bounded_sql", "service_playbill_sql"]
