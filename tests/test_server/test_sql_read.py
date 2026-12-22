"""End-to-end, CTE-safety, MVCC visibility, direct-ledger fallback, and MCP tests for cx.sql."""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import ClassVar, Literal

import pytest
from fastapi.testclient import TestClient
from mcp.shared.memory import create_connected_server_and_client_session

from cruxible_client import Cruxible, Ref, Subject, cite
from cruxible_client.contracts.authoring.inputs import CaptureContractInput
from cruxible_client.contracts.capture_contract_inputs import CaptureContractInputRecord
from cruxible_client.contracts.errors import ReadRefusalError
from cruxible_client.transport.http import CruxibleClient
from cruxible_core.runtime import permissions, playbill_api
from cruxible_core.runtime.permissions import PermissionMode
from cruxible_core.service.discovery.sql_read import execute_bounded_sql


class Mitigation(Subject):
    kind: ClassVar[str] = "sec.mitigation"
    owner: str
    active: bool


class Decision(Subject):
    kind: ClassVar[str] = "sec.decision"
    status: Literal["active", "waived", "invalidated"]
    depends_on: list[Ref[Mitigation]] = []


def _make_sdk(client: TestClient, instance_id: str, workspace: Path) -> Cruxible:
    transport = CruxibleClient(base_url="http://testserver")
    transport._client._client = client  # type: ignore[attr-defined]  # noqa: SLF001
    workspace.mkdir(parents=True, exist_ok=True)
    return Cruxible._from_client(  # noqa: SLF001
        transport,
        instance_id=instance_id,
        workspace=workspace,
        clock=lambda: datetime(2026, 10, 5, 12, tzinfo=UTC),
    )


def test_sql_queries_logical_tables_kind_views_ctes_params_limit_and_at(
    playbill_http: tuple[TestClient, str, Path], tmp_path: Path
) -> None:
    client, instance_id, _key = playbill_http
    ws = tmp_path / "ws"
    ws.mkdir(parents=True)
    (ws / "notes.md").write_text("# Policy\n\nAll services require TLS.\n", encoding="utf-8")
    cx = _make_sdk(client, instance_id, ws)

    with cx.tx(because="Seed security schema and first subjects") as tx1:
        tx1.schema(Mitigation, Decision)
        m1 = tx1.put(Mitigation(id="m01", owner="secops", active=True), cite=cite("notes.md:3"))
        tx1.put(
            Decision(id="d01", status="active", depends_on=[m1]),
            cite=cite("notes.md:3"),
        )
    assert tx1.receipt is not None and tx1.receipt.coordinate is not None
    coord_v1 = tx1.receipt.coordinate.git_oid

    with cx.tx(because="Add second decision and update first") as tx2:
        tx2.update(Decision, "d01", status="waived", cite=cite("notes.md:3"))
        tx2.put(Decision(id="d02", status="active"), cite=cite("notes.md:3"))
        tx2.put(Decision(id="d03", status="invalidated"), cite=cite("notes.md:3"))

    # Parameterized SELECT on logical claims/subjects tables
    res = cx.sql(
        "SELECT subject_id, subject_kind FROM subjects "
        "WHERE subject_kind = ? AND lifecycle = 'live' ORDER BY subject_id",
        ("sec.decision",),
    )
    assert res.columns == ("subject_id", "subject_kind")
    assert res.row_count == 3
    assert res.truncated is False
    assert [r["subject_id"] for r in res.rows] == ["d01", "d02", "d03"]

    # Truncation probe via limit
    paged = cx.sql(
        "SELECT subject_id FROM subjects WHERE subject_kind = 'sec.decision' ORDER BY subject_id",
        limit=2,
    )
    assert paged.row_count == 2
    assert paged.truncated is True
    assert [r["subject_id"] for r in paged.rows] == ["d01", "d02"]

    # Per-kind logical view (both v_<kind> and non-colliding <kind_with_underscores>)
    kv = cx.sql(
        "SELECT ref, predicate, value, object_ref FROM sec_decision "
        "WHERE subject_id = 'd01' ORDER BY predicate"
    )
    by_pred = {r["predicate"]: r for r in kv.rows}
    assert by_pred["sec.decision.status"]["value"] == "waived"
    assert by_pred["sec.decision.depends_on"]["object_ref"] == "sec.mitigation/m01"

    kv_prefixed = cx.sql(
        "SELECT subject_id, value FROM v_sec_mitigation WHERE predicate = 'sec.mitigation.owner'"
    )
    assert kv_prefixed.rows == ({"subject_id": "m01", "value": "secops"},)

    # Simple, chained, MATERIALIZED, recursive, and view-shadowing CTEs all work cleanly on MVCC
    simple_cte = cx.sql(
        "WITH decs AS (SELECT subject_id FROM subjects WHERE subject_kind = 'sec.decision') "
        "SELECT subject_id FROM decs ORDER BY subject_id"
    )
    assert [r["subject_id"] for r in simple_cte.rows] == ["d01", "d02", "d03"]

    chained_cte = cx.sql(
        "WITH live_claims AS (SELECT subject_path, predicate, literal_text FROM claims "
        "WHERE lifecycle = 'live' AND predicate = 'sec.decision.status'), "
        "joined AS (SELECT s.subject_id, lc.literal_text AS status FROM subjects s "
        "JOIN live_claims lc ON lc.subject_path = s.path) "
        "SELECT subject_id, status FROM joined ORDER BY subject_id"
    )
    assert chained_cte.rows == (
        {"subject_id": "d01", "status": "waived"},
        {"subject_id": "d02", "status": "active"},
        {"subject_id": "d03", "status": "invalidated"},
    )

    materialized_cte = cx.sql(
        "WITH m AS MATERIALIZED (SELECT predicate, literal_text FROM claims "
        "WHERE lifecycle = 'live' AND predicate = 'sec.mitigation.owner') "
        "SELECT predicate, literal_text FROM m"
    )
    assert materialized_cte.rows == (
        {"predicate": "sec.mitigation.owner", "literal_text": "secops"},
    )

    recursive_cte = cx.sql(
        "WITH RECURSIVE graph(path, depth) AS ("
        "  SELECT path, 0 FROM subjects WHERE subject_kind = 'sec.decision' AND subject_id = 'd01' "
        "  UNION ALL "
        "  SELECT c.object_path, g.depth + 1 FROM graph g "
        "  JOIN claims c ON c.subject_path = g.path AND c.lifecycle = 'live' "
        "  WHERE c.object_kind = 'subject' AND g.depth < 3"
        ") SELECT path, depth FROM graph ORDER BY depth"
    )
    assert recursive_cte.rows == (
        {"path": "subjects/sec.decision/d01.json", "depth": 0},
        {"path": "subjects/sec.mitigation/m01.json", "depth": 1},
    )

    benign_shadow_view = cx.sql("WITH claims AS (SELECT 1 AS a) SELECT a FROM claims")
    assert benign_shadow_view.rows == ({"a": 1},)

    benign_shadow_internal = cx.sql(
        "WITH _mvcc_captures AS (SELECT 42 AS answer) SELECT answer FROM _mvcc_captures"
    )
    assert benign_shadow_internal.rows == ({"answer": 42},)

    shadow_subjects_read_kind_view = cx.sql(
        "WITH subjects AS (SELECT 'local' AS tag) "
        "SELECT v.subject_id, s.tag FROM v_sec_mitigation v CROSS JOIN subjects s "
        "WHERE v.predicate = 'sec.mitigation.owner'"
    )
    assert shadow_subjects_read_kind_view.rows == ({"subject_id": "m01", "tag": "local"},)

    # Historical --at read sees v1 status ('active') and only 1 decision (both direct & via CTE)
    hist = cx.sql(
        "SELECT subject_id, value FROM sec_decision WHERE predicate = 'sec.decision.status'",
        at=coord_v1,
    )
    assert hist.coordinate.git_oid == coord_v1
    assert hist.rows == ({"subject_id": "d01", "value": "active"},)

    hist_cte = cx.sql(
        "WITH v1_claims AS (SELECT subject_path, literal_text FROM claims "
        "WHERE lifecycle = 'live' AND predicate = 'sec.decision.status') "
        "SELECT s.subject_id, c.literal_text FROM subjects s "
        "JOIN v1_claims c ON c.subject_path = s.path ORDER BY s.subject_id",
        at=coord_v1,
    )
    assert hist_cte.coordinate.git_oid == coord_v1
    assert hist_cte.rows == ({"subject_id": "d01", "literal_text": "active"},)

    # Duplicate output column names are disambiguated deterministically
    dups = cx.sql("SELECT 1 AS x, 2 AS x")
    assert dups.columns == ("x", "x_2")
    assert dups.rows == ({"x": 1, "x_2": 2},)

    # Allowed read of citations view and pins table
    cites = cx.sql("SELECT owner_kind, role, redacted FROM citations LIMIT 5")
    assert cites.row_count >= 1
    assert cites.rows[0]["owner_kind"] == "Claim"
    assert cites.redacted_restricted_citations is False

    pins = cx.sql("SELECT edge_kind, pin_role FROM pins LIMIT 5")
    assert pins.row_count >= 1

    # String literal containing '_str_dict' is not mistaken for an internal table ref
    lit = cx.sql(
        "SELECT subject_id FROM subjects WHERE subject_kind = 'sec.decision' "
        "AND subject_id != '_str_dict' ORDER BY subject_id"
    )
    assert [r["subject_id"] for r in lit.rows] == ["d01", "d02", "d03"]

    # COUNT(*) over exposed logical views and MATERIALIZED / recursive CTEs works cleanly
    assert cx.sql("SELECT COUNT(*) AS n FROM subjects").rows == ({"n": 4},)
    assert cx.sql("SELECT COUNT(*) AS n FROM claims").rows[0]["n"] >= 4
    assert cx.sql(
        "WITH m AS MATERIALIZED (SELECT subject_id FROM subjects) SELECT COUNT(*) AS n FROM m"
    ).rows == ({"n": 4},)
    assert cx.sql(
        "WITH RECURSIVE r(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM r WHERE x < 4) "
        "SELECT COUNT(*) AS n FROM r"
    ).rows == ({"n": 4},)


_ADVERSARIAL_SQL = (
    # Writes, DDL, PRAGMA, ATTACH, multi-statement, unsafe functions
    "INSERT INTO subjects(identity) VALUES ('x')",
    "UPDATE claims SET literal_text = 'pwned'",
    "DELETE FROM claims",
    "DROP TABLE claims",
    "ALTER TABLE claims ADD COLUMN evil TEXT",
    "CREATE TEMP VIEW leak AS SELECT * FROM captures",
    "CREATE TABLE evil(x INT)",
    "PRAGMA table_info(claims)",
    "PRAGMA journal_mode",
    "SELECT * FROM pragma_table_info('claims')",
    "ATTACH DATABASE ':memory:' AS other",
    "VACUUM",
    "BEGIN TRANSACTION",
    "SELECT 1; SELECT 2",
    "SELECT load_extension('evil.so')",
    "SELECT randomblob(16)",
    "SELECT zeroblob(16)",
    # Direct access to internal/unexposed tables and schema tables
    "SELECT * FROM captures",
    "SELECT COUNT(*) FROM captures",
    "SELECT 1 FROM captures",
    "SELECT (SELECT COUNT(*) FROM captures), owner_key FROM citations",
    "SELECT * FROM main.captures",
    "SELECT * FROM main.claims",
    "SELECT * FROM main.subjects",
    "SELECT * FROM temp.captures",
    "SELECT * FROM temp._lj_claims",
    "SELECT * FROM source_references",
    "SELECT COUNT(*) FROM source_references",
    "SELECT 1 FROM source_references",
    "SELECT * FROM citation_uses",
    "SELECT COUNT(*) FROM citation_uses",
    "SELECT * FROM principals",
    "SELECT * FROM artifact_lookup",
    "SELECT * FROM sqlite_master",
    "SELECT * FROM sqlite_temp_master",
    "SELECT * FROM _mvcc_subjects",
    "SELECT COUNT(*) FROM _mvcc_subjects",
    "SELECT * FROM _mvcc_claims",
    "SELECT * FROM _mvcc_captures",
    "SELECT * FROM _str_dict",
    "SELECT COUNT(*) FROM _str_dict",
    "SELECT COUNT(*) FROM main._str_dict",
    "SELECT COUNT(*) FROM '_str_dict'",
    'SELECT COUNT(*) FROM "_str_dict"',
    "SELECT COUNT(*) FROM [_str_dict]",
    "SELECT COUNT(*) FROM `_str_dict`",
    "SELECT COUNT(*) FROM subjects, main._str_dict",
    "SELECT COUNT(*) FROM 'captures'",
    "SELECT COUNT(*) FROM 'sqlite_master'",
    "SELECT COUNT(*) FROM dbstat",
    "SELECT COUNT(*) FROM json_each('[1,2]')",
    "SELECT (WITH _str_dict AS MATERIALIZED (SELECT 1) SELECT COUNT(*) FROM _str_dict), "
    "(SELECT COUNT(*) FROM _str_dict)",
    "SELECT (WITH _str_dict AS MATERIALIZED (SELECT 1) SELECT 1), "
    "(SELECT COUNT(*) FROM '_str_dict')",
    "SELECT * FROM generations",
    "SELECT * FROM mvcc_state",
    "SELECT * FROM logical_accumulators",
    "SELECT * FROM _lj_claims",
    "SELECT COUNT(*) FROM _lj_claims",
    "SELECT * FROM __cx_sql_fake",
    # Adversarial CTE spoofing attempts (including CTE names matching exposed logical views!)
    "WITH sneaky AS (SELECT * FROM captures) SELECT * FROM sneaky",
    "WITH claims AS (SELECT * FROM captures) SELECT * FROM claims",
    "WITH claims AS (SELECT * FROM _mvcc_captures) SELECT * FROM claims",
    "WITH claims AS (SELECT * FROM _mvcc_claims) SELECT * FROM claims",
    "WITH claims AS (SELECT * FROM _str_dict) SELECT * FROM claims",
    "WITH claims AS (SELECT * FROM main._str_dict) SELECT * FROM claims",
    "WITH claims AS (SELECT * FROM principals) SELECT * FROM claims",
    "WITH claims AS (SELECT * FROM sqlite_master) SELECT * FROM claims",
    "WITH claims AS (SELECT * FROM sqlite_temp_master) SELECT * FROM claims",
    "WITH citations AS (SELECT * FROM captures) SELECT * FROM citations",
    "WITH citations AS (SELECT * FROM _mvcc_captures) SELECT * FROM citations",
    "WITH subjects AS (SELECT * FROM _mvcc_subjects) SELECT * FROM subjects",
    "WITH claims AS (WITH inner_cte AS (SELECT * FROM _mvcc_captures) "
    "SELECT * FROM inner_cte) SELECT * FROM claims",
    "WITH v_sec_decision AS (SELECT * FROM _mvcc_captures) SELECT * FROM v_sec_decision",
    "WITH claims AS MATERIALIZED (SELECT * FROM _mvcc_captures) SELECT * FROM claims",
    "SELECT (SELECT source_identity FROM source_references LIMIT 1)",
)


def test_sql_rejects_writes_ddl_pragmas_functions_raw_tables_and_cte_spoofing(
    playbill_http: tuple[TestClient, str, Path], tmp_path: Path
) -> None:
    client, instance_id, _key = playbill_http
    cx = _make_sdk(client, instance_id, tmp_path / "ws")

    for bad_sql in _ADVERSARIAL_SQL:
        with pytest.raises(ReadRefusalError, match=".") as exc_info:
            cx.sql(bad_sql)
        assert exc_info.value.error_code in {
            "cruxible.sql.disallowed",
            "cruxible.sql.invalid",
        }, (bad_sql, exc_info.value.error_code)


def test_sql_direct_ledger_fallback_preserves_visibility_notices_and_cte_safety(
    playbill_http: tuple[TestClient, str, Path], tmp_path: Path
) -> None:
    client, instance_id, _key = playbill_http
    ws = tmp_path / "ws"
    ws.mkdir(parents=True)
    (ws / "notes.md").write_text("# Policy\n\nAll services require TLS.\n", encoding="utf-8")
    cx = _make_sdk(client, instance_id, ws)

    with cx.tx(because="Seed initial decision") as tx1:
        tx1.schema(Mitigation, Decision)
        tx1.put(Decision(id="d01", status="active"), cite=cite("notes.md:3"))
    assert tx1.receipt is not None and tx1.receipt.coordinate is not None
    coord_v1 = tx1.receipt.coordinate.git_oid

    with cx.tx(because="Update decision status") as tx2:
        tx2.update(Decision, "d01", status="waived", cite=cite("notes.md:3"))
    with cx.tx(because="Advance past retention window") as tx3:
        tx3.put(Decision(id="d02", status="invalidated"), cite=cite("notes.md:3"))

    # Evict historical generation from MVCC and force direct-ledger fallback path.
    from cruxible_core.runtime.historical_projections import (
        HistoricalProjectionBudget,
        HistoricalProjectionCoordinator,
    )
    from cruxible_core.runtime.retention import RetentionSettings

    instance = playbill_api.get_playbill_manager().get(instance_id)
    prev_retention = instance.retention
    prev_coordinator = instance._historical_projections  # noqa: SLF001
    instance.retention = RetentionSettings(generations=2)
    instance.evict_projection_pieces()
    coord_v1_obj = instance.coordinate_for_oid(coord_v1)
    assert not instance.has_retained_projection(coord_v1_obj)
    instance._historical_projections = HistoricalProjectionCoordinator(  # noqa: SLF001
        budget=HistoricalProjectionBudget(prefer_direct_ledger=True)
    )
    try:
        res = cx.sql(
            "WITH v1 AS (SELECT subject_id, value FROM sec_decision "
            "WHERE predicate = 'sec.decision.status') "
            "SELECT subject_id, value FROM v1",
            at=coord_v1,
        )
        assert res.coordinate.git_oid == coord_v1
        assert res.rows == ({"subject_id": "d01", "value": "active"},)
        assert res.notices and any("direct ledger" in n.lower() for n in res.notices)

        # Direct-ledger path STILL refuses main.* bypasses and CTE spoofing!
        for bad_sql in (
            "SELECT * FROM main.claims",
            "SELECT * FROM captures",
            "WITH claims AS (SELECT * FROM captures) SELECT * FROM claims",
            "DELETE FROM claims",
        ):
            with pytest.raises(ReadRefusalError) as exc_info:
                cx.sql(bad_sql, at=coord_v1)
            assert exc_info.value.error_code in {
                "cruxible.sql.disallowed",
                "cruxible.sql.invalid",
            }
    finally:
        instance.retention = prev_retention
        instance._historical_projections = prev_coordinator  # noqa: SLF001


def test_sql_enforces_c14_redaction_and_read_only_tier(
    playbill_http: tuple[TestClient, str, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, instance_id, _key = playbill_http
    ws = tmp_path / "ws"
    ws.mkdir(parents=True)
    (ws / "secret-audit.txt").write_text("TOP SECRET LINE\n", encoding="utf-8")
    (ws / "public-notes.txt").write_text("PUBLIC LINE\n", encoding="utf-8")
    cx = _make_sdk(client, instance_id, ws)

    with cx.tx(because="Seed restricted contract and cited claims") as tx:
        tx.add_definitions(
            CaptureContractInput(
                kind="capture_contract",
                capture_contract=CaptureContractInputRecord(
                    name="sec.restricted_file",
                    shape="foreign_span",
                    grade="observed",
                    body_access="restricted",
                ),
            )
        )
        tx.schema(Mitigation)
        tx.put(Mitigation(id="m_open", owner="pub", active=True), cite=cite("public-notes.txt:1"))
        tx.put(
            Mitigation(id="m_secret", owner="sec", active=True),
            cite=cite("secret-audit.txt:1"),
        )

    monkeypatch.setattr(permissions, "get_current_mode", lambda: PermissionMode.READ_ONLY)
    monkeypatch.setattr(playbill_api, "get_current_mode", lambda: PermissionMode.READ_ONLY)
    ro_res = cx.sql(
        "WITH c AS (SELECT owner_key, body_access, source_identity, start_byte, redacted "
        "FROM citations) SELECT * FROM c ORDER BY owner_key"
    )
    assert ro_res.redacted_restricted_citations is True
    assert ro_res.row_count >= 1


def test_sql_mvcc_temp_view_c14_dr37_cte_spoof_bounds_and_timeout() -> None:
    """Unit test over simulated MVCC TEMP VIEWs: C14, D-R37 d6, CTE spoofing, caps, timeout."""
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    try:
        conn.executescript(
            """
            CREATE TABLE mvcc_subjects (
                identity TEXT, format_tag TEXT, path TEXT,
                artifact_digest TEXT, predecessor_digest TEXT, revision INTEGER,
                lifecycle TEXT, subject_kind TEXT, subject_id TEXT
            );
            CREATE TABLE mvcc_claims (
                identity TEXT, format_tag TEXT, path TEXT,
                artifact_digest TEXT, predecessor_digest TEXT, revision INTEGER,
                lifecycle TEXT, statement_digest TEXT, claim_type_identity TEXT,
                claim_type_digest TEXT, subject_path TEXT, subject_selector_scheme TEXT,
                subject_selector_value TEXT, predicate TEXT, qualifier TEXT, role TEXT,
                object_kind TEXT, object_path TEXT, object_selector_scheme TEXT,
                object_selector_value TEXT, literal_type TEXT, literal_text TEXT,
                literal_boolean INTEGER, literal_integer_text TEXT, literal_digest TEXT,
                none_of INTEGER, effective_from_us INTEGER, effective_until_us INTEGER,
                shell_context_digest TEXT
            );
            CREATE TABLE mvcc_capture_contracts (
                identity TEXT, format_tag TEXT, path TEXT,
                artifact_digest TEXT, predecessor_digest TEXT, revision INTEGER,
                lifecycle TEXT, epistemic_grade TEXT, replay_policy_digest TEXT,
                provenance_rule_digest TEXT, body_access TEXT
            );
            CREATE TABLE mvcc_source_references (
                source_ref_key TEXT PRIMARY KEY, kind TEXT, source_identity TEXT,
                coordinate_type TEXT, source_version_key TEXT, selector_type TEXT,
                start_byte INTEGER, end_byte INTEGER, start_byte_decimal TEXT,
                end_byte_decimal TEXT, ledger_path TEXT, cas_content_digest TEXT,
                replayability TEXT
            );
            CREATE TABLE mvcc_captures (
                capture_digest TEXT PRIMARY KEY, contract_digest TEXT,
                evidence_commitment_digest TEXT, observed_content_digest TEXT,
                producer_identity TEXT, observed_at_us INTEGER,
                logical_source_id TEXT, source_ref_key TEXT
            );
            CREATE TABLE mvcc_citation_uses (
                owner_kind TEXT, owner_key TEXT, use_key TEXT,
                capture_digest TEXT, origin TEXT, role TEXT
            );
            CREATE TEMP VIEW subjects AS SELECT * FROM main.mvcc_subjects;
            CREATE TEMP VIEW claims AS SELECT * FROM main.mvcc_claims;
            CREATE TEMP VIEW capture_contracts AS SELECT * FROM main.mvcc_capture_contracts;
            CREATE TEMP VIEW source_references AS SELECT * FROM main.mvcc_source_references;
            CREATE TEMP VIEW captures AS SELECT * FROM main.mvcc_captures;
            CREATE TEMP VIEW citation_uses AS SELECT * FROM main.mvcc_citation_uses;

            INSERT INTO mvcc_capture_contracts VALUES
                ('CaptureContract:open.obs', 't', 'p1', 'sha256:open',
                 NULL, 1, 'live', 'observed', 'r', 'p', 'open'),
                ('CaptureContract:sec.rest', 't', 'p2', 'sha256:rest',
                 NULL, 1, 'live', 'observed', 'r', 'p', 'restricted'),
                ('CaptureContract:open.der', 't', 'p3', 'sha256:der',
                 NULL, 1, 'live', 'derived', 'r', 'p', 'open');
            INSERT INTO mvcc_source_references VALUES
                ('sr1', 'external', 'public.md', 'file', 'v1', 'byte', 0, 10,
                 NULL, NULL, NULL, NULL, 'replayable'),
                ('sr2', 'external', 'vault/secret.txt', 'file', 'v1', 'byte',
                 12, 99, NULL, NULL, NULL, NULL, 'replayable'),
                ('sr3', 'external', 'derived/from-secret.json', 'file', 'v1', 'byte',
                 0, 50, NULL, NULL, NULL, NULL, 'replayable'),
                ('sr4', 'external', 'historical/superseded.txt', 'file', 'v1', 'byte',
                 5, 20, NULL, NULL, NULL, NULL, 'replayable');
            INSERT INTO mvcc_captures VALUES
                ('cap:open', 'sha256:open', 'ev:1', 'obs:1', 'p1', 1, 'src.public', 'sr1'),
                ('cap:rest', 'sha256:rest', 'ev:2', 'obs:2', 'p1', 2, 'src.secret', 'sr2'),
                ('cap:der', 'sha256:der', 'ev:3', 'obs:3', 'p1', 3, 'src.derived', 'sr3'),
                ('cap:hist', 'sha256:missing', 'ev:4', 'obs:4', 'p1', 4, 'src.hist', 'sr4');
            INSERT INTO mvcc_citation_uses VALUES
                ('Claim', 'CLM-1', 'u1', 'cap:open', 'proposer', 'supports'),
                ('Claim', 'CLM-2', 'u2', 'cap:rest', 'proposer', 'supports'),
                ('Claim', 'CLM-3', 'u3', 'cap:der', 'proposer', 'supports'),
                ('Claim', 'CLM-4', 'u4', 'cap:hist', 'proposer', 'supports');
            """
        )

        # Direct and CTE-spoofed access to MVCC TEMP VIEW `captures` or `mvcc_captures` is DENIED.
        for forbidden in (
            "SELECT * FROM captures",
            "SELECT COUNT(*) FROM captures",
            "SELECT * FROM mvcc_captures",
            "SELECT * FROM source_references",
            "WITH claims AS (SELECT * FROM captures) SELECT * FROM claims",
            "WITH claims AS (SELECT * FROM mvcc_captures) SELECT * FROM claims",
            "WITH citations AS (SELECT * FROM captures) SELECT * FROM citations",
            "WITH citations AS (SELECT * FROM mvcc_source_references) SELECT * FROM citations",
        ):
            with pytest.raises(ReadRefusalError) as exc_info:
                execute_bounded_sql(conn, sql=forbidden, can_read_restricted=False)
            assert exc_info.value.error_code == "cruxible.sql.disallowed", forbidden

        # Without restricted permission: ONLY open observed shows locator/span;
        # restricted, derived (D-R37 d6), and superseded/unindexed fail closed to NULL!
        _cols, rows, _trunc = execute_bounded_sql(
            conn,
            sql=(
                "WITH cte AS (SELECT owner_key, body_access, logical_source_id, source_identity, "
                "start_byte, end_byte, redacted FROM citations) "
                "SELECT * FROM cte ORDER BY owner_key"
            ),
            can_read_restricted=False,
        )
        by_claim = {r["owner_key"]: r for r in rows}
        assert by_claim["CLM-1"]["source_identity"] == "public.md"
        assert by_claim["CLM-1"]["start_byte"] == 0
        assert by_claim["CLM-1"]["redacted"] == 0
        for cid in ("CLM-2", "CLM-3", "CLM-4"):
            assert by_claim[cid]["source_identity"] is None
            assert by_claim[cid]["logical_source_id"] is None
            assert by_claim[cid]["start_byte"] is None
            assert by_claim[cid]["end_byte"] is None
            assert by_claim[cid]["body_access"] == "restricted"
            assert by_claim[cid]["redacted"] == 1

        # Oracle leak check: WHERE source_identity LIKE '%secret%' returns ZERO rows!
        _c, leak_rows, _t = execute_bounded_sql(
            conn,
            sql="SELECT owner_key FROM citations WHERE source_identity LIKE '%secret%'",
            can_read_restricted=False,
        )
        assert leak_rows == ()

        # With restricted permission: locators and spans are visible.
        _c, priv_rows, _t = execute_bounded_sql(
            conn,
            sql=(
                "SELECT owner_key, source_identity, redacted FROM citations "
                "WHERE owner_key = 'CLM-2'"
            ),
            can_read_restricted=True,
        )
        assert priv_rows == (
            {"owner_key": "CLM-2", "source_identity": "vault/secret.txt", "redacted": 0},
        )

        # Response byte cap check (including envelope accounting)
        with pytest.raises(ReadRefusalError) as size_exc:
            execute_bounded_sql(
                conn,
                sql="SELECT 'abcdefghij' AS s FROM citations",
                max_response_bytes=64,
            )
        assert size_exc.value.error_code == "cruxible.sql.response_too_large"

        # Recursive CTE timeout check via conn.interrupt()
        with pytest.raises(ReadRefusalError) as timeout_exc:
            execute_bounded_sql(
                conn,
                sql=(
                    "WITH RECURSIVE r(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM r) "
                    "SELECT sum(x) FROM r"
                ),
                timeout_ms=60,
            )
        assert timeout_exc.value.error_code == "cruxible.sql.timeout"
        assert timeout_exc.value.http_status == 408

        # Verify TEMP VIEW cleanup: `citations` and all nonce views dropped, MVCC views restored!
        temp_views = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM temp.sqlite_master WHERE type='view'"
            ).fetchall()
        }
        assert "citations" not in temp_views
        assert not any(v.startswith("__cx_sql_") for v in temp_views)
        assert {"claims", "subjects", "captures"}.issubset(temp_views)
    finally:
        conn.close()


def test_mcp_cruxible_sql_tool_works_under_read_only_and_enforces_cte_safety(
    playbill_http: tuple[TestClient, str, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MCP ``cruxible_sql`` is advertised under READ_ONLY, runs CTEs, and blocks spoofing."""
    from cruxible_core.mcp import handlers as mcp_handlers
    from cruxible_core.mcp.server import create_server

    client, instance_id, _key = playbill_http
    ws = tmp_path / "ws"
    ws.mkdir(parents=True)
    (ws / "notes.md").write_text("# Policy\n\nAll services require TLS.\n", encoding="utf-8")
    cx = _make_sdk(client, instance_id, ws)

    with cx.tx(because="Seed mitigation for MCP SQL test") as tx:
        tx.schema(Mitigation)
        tx.put(Mitigation(id="m01", owner="secops", active=True), cite=cite("notes.md:3"))

    transport = CruxibleClient(base_url="http://testserver")
    transport._client._client = client  # type: ignore[attr-defined]  # noqa: SLF001

    monkeypatch.setenv("CRUXIBLE_MODE", "read_only")
    monkeypatch.delenv("CRUXIBLE_MCP_PROFILE", raising=False)
    permissions.reset_permissions()
    monkeypatch.setattr(permissions, "get_current_mode", lambda: PermissionMode.READ_ONLY)
    monkeypatch.setattr(playbill_api, "get_current_mode", lambda: PermissionMode.READ_ONLY)
    monkeypatch.setattr(mcp_handlers, "_get_client", lambda: transport)

    server = create_server()

    async def _exercise() -> tuple[set[str], dict[str, object], bool]:
        async with create_connected_server_and_client_session(server._mcp_server) as session:
            await session.initialize()
            listed = await session.list_tools()
            names = {tool.name for tool in listed.tools}

            ok_res = await session.call_tool(
                "cruxible_sql",
                {
                    "instance_id": instance_id,
                    "sql": (
                        "WITH owners AS (SELECT subject_id, value FROM v_sec_mitigation "
                        "WHERE predicate = ?) SELECT subject_id, value FROM owners"
                    ),
                    "params": ["sec.mitigation.owner"],
                    "limit": 10,
                },
            )
            assert not ok_res.isError
            structured = dict(ok_res.structuredContent or {})

            bad_res = await session.call_tool(
                "cruxible_sql",
                {
                    "instance_id": instance_id,
                    "sql": "WITH claims AS (SELECT * FROM _mvcc_captures) SELECT * FROM claims",
                },
            )
            return names, structured, bool(bad_res.isError)

    try:
        names, structured, bad_is_error = asyncio.run(_exercise())
    finally:
        permissions.reset_permissions()

    assert "cruxible_sql" in names
    assert structured["row_count"] == 1
    assert structured["rows"] == [{"subject_id": "m01", "value": "secops"}]
    assert structured["redacted_restricted_citations"] is True
    assert bad_is_error is True


def test_sql_direct_complete_schema_parity() -> None:
    """Direct ``complete_schema_sql()`` DB matches MVCC exposed columns and COUNT(*) behavior."""
    from cruxible_core.indexes.typed_sqlite import complete_schema_sql
    from cruxible_core.service.discovery.sql_read import (
        _ALLOWED_DIRECT_COLUMNS,
        _BASE_LOGICAL_TABLES,
    )

    conn = sqlite3.connect(":memory:", check_same_thread=False)
    try:
        conn.executescript(complete_schema_sql())
        # Exposed column allowlists match the actual logical schema with zero drift.
        for tbl in _BASE_LOGICAL_TABLES:
            actual_cols = {
                r[1] for r in conn.execute(f'PRAGMA main.table_info("{tbl}")').fetchall()
            }
            assert set(_ALLOWED_DIRECT_COLUMNS[tbl]) == actual_cols, tbl

        cols, rows, trunc = execute_bounded_sql(conn, sql="SELECT * FROM claims")
        assert set(cols) == set(_ALLOWED_DIRECT_COLUMNS["claims"])
        assert rows == ()
        assert trunc is False

        for tbl in (*_BASE_LOGICAL_TABLES, "citations"):
            c_cols, c_rows, _t = execute_bounded_sql(conn, sql=f"SELECT COUNT(*) AS n FROM {tbl}")
            assert c_cols == ("n",)
            assert c_rows == ({"n": 0},)

        _m_cols, m_rows, _m_t = execute_bounded_sql(
            conn,
            sql="WITH m AS MATERIALIZED (SELECT 1 AS x) SELECT COUNT(*) AS n FROM m",
        )
        assert m_rows == ({"n": 1},)

        for forbidden in (
            "SELECT * FROM main.claims",
            "SELECT COUNT(*) FROM captures",
            "SELECT COUNT(*) FROM 'captures'",
            "SELECT COUNT(*) FROM dbstat",
            "SELECT COUNT(*) FROM json_each('[1,2]')",
            "SELECT COUNT(*) FROM pragma_table_info('claims')",
        ):
            with pytest.raises(ReadRefusalError) as exc_info:
                execute_bounded_sql(conn, sql=forbidden)
            assert exc_info.value.error_code == "cruxible.sql.disallowed", forbidden
    finally:
        conn.close()


def test_sql_response_budget_streams_clamps_values_and_accounts_for_full_envelope(
    playbill_http: tuple[TestClient, str, Path], tmp_path: Path
) -> None:
    """Streaming aborts before later rows run, SQLite value sizes are clamped, and total
    serialized ``SqlReadResponse`` bytes stay <= ``SQL_MAX_RESPONSE_BYTES``."""
    from cruxible_client.contracts.sql_read import SQL_MAX_RESPONSE_BYTES

    # 1. Deterministic streaming proof: row 21 raises `malformed JSON` if materialized,
    #    but streaming aborts at row <= 6 on `response_too_large` before row 21 executes.
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    try:
        with pytest.raises(ReadRefusalError) as stream_exc:
            execute_bounded_sql(
                conn,
                sql=(
                    "WITH RECURSIVE r(x) AS ("
                    "  SELECT 1 UNION ALL SELECT x + 1 FROM r WHERE x < 500"
                    ") "
                    "SELECT CASE WHEN x > 20 THEN json('bad') "
                    "ELSE ? END AS s FROM r"
                ),
                params=("a" * 200,),
                limit=500,
                max_response_bytes=1024,
            )
        assert stream_exc.value.error_code == "cruxible.sql.response_too_large"

        # 2. Value size clamping via SQLITE_LIMIT_LENGTH refuses oversized values inside SQLite.
        with pytest.raises(ReadRefusalError) as clamp_exc:
            execute_bounded_sql(
                conn,
                sql=(
                    "SELECT replace(replace('aaaaaaaaaa', 'a', 'bbbbbbbbbb'), "
                    "'b', 'ccccccccccccc') AS big"
                ),
                max_response_bytes=1024,
            )
        assert clamp_exc.value.error_code == "cruxible.sql.response_too_large"
    finally:
        conn.close()

    # 3. Account for the full envelope across individually bounded values.
    client, instance_id, _key = playbill_http
    cx = _make_sdk(client, instance_id, tmp_path / "ws")
    query = (
        "WITH RECURSIVE r(x) AS (SELECT 1 UNION ALL SELECT x+1 FROM r WHERE x<16) "
        "SELECT substr(replace(?, 'a', ?), 1, ?) AS x FROM r"
    )
    with pytest.raises(ReadRefusalError) as over_exc:
        cx.sql(query, ("a" * 128, "b" * 1024, SQL_MAX_RESPONSE_BYTES // 16))
    assert over_exc.value.error_code == "cruxible.sql.response_too_large"

    ok_res = cx.sql(query, ("a" * 128, "b" * 1024, (SQL_MAX_RESPONSE_BYTES - 4096) // 16))
    assert ok_res.row_count == 16
    assert len(ok_res.model_dump_json().encode("utf-8")) <= SQL_MAX_RESPONSE_BYTES


def test_sql_blocks_virtual_tables_without_pragma_module_list() -> None:
    """Eponymous virtual tables stay refused even when PRAGMA module_list is unavailable."""

    class _NoModuleListConn(sqlite3.Connection):
        def execute(self, sql: str, *args: object) -> sqlite3.Cursor:
            if sql.strip().upper() == "PRAGMA MODULE_LIST":
                raise sqlite3.OperationalError("PRAGMA module_list unavailable")
            return super().execute(sql, *args)

    conn = sqlite3.connect(":memory:", factory=_NoModuleListConn, check_same_thread=False)
    try:
        for forbidden in (
            "SELECT COUNT(*) FROM json_each('[1,2]')",
            "SELECT COUNT(*) FROM json_tree('[1,2]')",
            "SELECT COUNT(*) FROM dbstat",
            "WITH json_each AS MATERIALIZED (SELECT 1) SELECT COUNT(*) FROM json_each",
        ):
            with pytest.raises(ReadRefusalError) as exc_info:
                execute_bounded_sql(conn, sql=forbidden)
            assert exc_info.value.error_code == "cruxible.sql.disallowed", forbidden

        # Legitimate materialized, chained, recursive, and quoted-keyword CTEs still work cleanly.
        _cols, rows, _trunc = execute_bounded_sql(
            conn,
            sql=(
                "WITH a AS MATERIALIZED (SELECT 1 AS x), "
                "b(y) AS (SELECT x + 1 FROM a) "
                "SELECT COUNT(*) AS n FROM b"
            ),
        )
        assert rows == ({"n": 1},)

        for quoted_cte_sql in (
            'WITH "recursive" AS MATERIALIZED (SELECT 1 AS x) SELECT x FROM "recursive"',
            "WITH [recursive] AS MATERIALIZED (SELECT 1 AS x) SELECT x FROM [recursive]",
            "WITH `recursive` AS MATERIALIZED (SELECT 1 AS x) SELECT x FROM `recursive`",
            'WITH RECURSIVE "recursive"(x) AS (SELECT 1) SELECT x FROM "recursive"',
        ):
            _cols_q, rows_q, _trunc_q = execute_bounded_sql(conn, sql=quoted_cte_sql)
            assert rows_q == ({"x": 1},), quoted_cte_sql
    finally:
        conn.close()


@pytest.mark.parametrize(
    "statement",
    [
        "EXPLAIN SELECT 1",
        "/* query */ -- comment\n ExPlAiN QUERY PLAN SELECT * FROM claims",
        "\ufeff; EXPLAIN SELECT 1",
    ],
)
def test_sql_refuses_explain_before_expanding_views(statement: str) -> None:
    conn = sqlite3.connect(":memory:")
    try:
        with pytest.raises(ReadRefusalError) as refusal:
            execute_bounded_sql(conn, sql=statement)
        assert refusal.value.error_code == "cruxible.sql.disallowed"
    finally:
        conn.close()


def test_sql_clamps_work_before_fetch_and_restores_borrowed_limits() -> None:
    from cruxible_core.service.discovery import sql_read

    conn = sqlite3.connect(":memory:")
    categories = (
        sqlite3.SQLITE_LIMIT_LENGTH,
        sqlite3.SQLITE_LIMIT_COLUMN,
        sqlite3.SQLITE_LIMIT_COMPOUND_SELECT,
        sqlite3.SQLITE_LIMIT_EXPR_DEPTH,
        sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER,
    )
    try:
        conn.setlimit(sqlite3.SQLITE_LIMIT_EXPR_DEPTH, 90)
        previous = [conn.getlimit(category) for category in categories]
        previous_temp = conn.execute("PRAGMA temp.max_page_count").fetchone()
        for query, params in (
            ("SELECT " + ",".join(["1"] * (sql_read._SQL_MAX_COLUMNS + 1)), ()),
            (" UNION ALL ".join(["SELECT 1"] * (sql_read._SQL_MAX_COMPOUND + 1)), ()),
            ("SELECT ?1 || ?1 || ?1 || ?1 || ?1 AS big ORDER BY big", ("a" * 65536,)),
        ):
            with pytest.raises(ReadRefusalError) as refusal:
                execute_bounded_sql(conn, sql=query, params=params)
            assert refusal.value.error_code in {
                "cruxible.sql.invalid",
                "cruxible.sql.response_too_large",
            }
            assert [conn.getlimit(category) for category in categories] == previous
            assert conn.execute("PRAGMA temp.max_page_count").fetchone() == previous_temp
            assert execute_bounded_sql(conn, sql="SELECT 1 AS n")[1] == ({"n": 1},)
    finally:
        conn.close()


def test_late_sql_timeout_cannot_interrupt_the_next_borrower(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cruxible_core.service.discovery import sql_read

    callbacks = []

    class LateTimer:
        def __init__(self, interval, function):
            callbacks.append(function)

        def start(self):
            pass

        def cancel(self):
            pass  # Callback has already been dispatched.

    class Reader(sqlite3.Connection):
        def interrupt(self) -> None:
            pytest.fail("a previous request interrupted this reader")

    monkeypatch.setattr(sql_read.threading, "Timer", LateTimer)
    conn = sqlite3.connect(":memory:", factory=Reader)
    try:
        execute_bounded_sql(conn, sql="SELECT 1")
        callbacks[0]()
        assert execute_bounded_sql(conn, sql="SELECT 2 AS n")[1] == ({"n": 2},)
    finally:
        conn.close()


def test_sql_capacity_refuses_immediately_and_releases_on_error(
    playbill_http: tuple[TestClient, str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cruxible_core.service.discovery import sql_read

    client, instance_id, _key = playbill_http
    cx = _make_sdk(client, instance_id, tmp_path / "ws")
    slots = sql_read.threading.BoundedSemaphore(1)
    monkeypatch.setattr(sql_read, "_SQL_SLOTS", slots)
    with slots:
        response = client.post(f"/api/v1/{instance_id}/sql", json={"sql": "SELECT 1"})
        assert response.status_code == 429
        assert "cruxible.sql.busy" in response.text
    with pytest.raises(ReadRefusalError):
        cx.sql("EXPLAIN SELECT 1")
    assert cx.sql("SELECT 1 AS n").rows == ({"n": 1},)


def test_kind_name_matching_private_mvcc_view_keeps_prefixed_alias(
    playbill_http: tuple[TestClient, str, Path], tmp_path: Path
) -> None:
    class Member(Subject):
        kind: ClassVar[str] = "members"
        title: str

    client, instance_id, _key = playbill_http
    cx = _make_sdk(client, instance_id, tmp_path / "ws")
    with cx.tx(because="Install a kind named like a private view") as tx:
        tx.schema(Member)
    with pytest.raises(ReadRefusalError):
        cx.sql("SELECT * FROM members")
    assert cx.sql("SELECT COUNT(*) AS n FROM v_members").rows == ({"n": 0},)
