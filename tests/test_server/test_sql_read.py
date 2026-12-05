"""End-to-end and adversarial security tests for bounded read-only cx.sql."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import ClassVar, Literal

import pytest
from fastapi.testclient import TestClient

from cruxible_client import Cruxible, Ref, Subject, cite
from cruxible_client.advanced import CaptureContractInput, CaptureContractInputRecord
from cruxible_client.contracts.errors import ReadRefusalError
from cruxible_client.transport.http import CruxibleClient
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


def test_sql_queries_logical_tables_kind_views_params_limit_and_at(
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

    # Historical --at read sees v1 status ('active') and only 1 decision
    hist = cx.sql(
        "SELECT subject_id, value FROM sec_decision WHERE predicate = 'sec.decision.status'",
        at=coord_v1,
    )
    assert hist.coordinate.git_oid == coord_v1
    assert hist.rows == ({"subject_id": "d01", "value": "active"},)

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


_ADVERSARIAL_SQL = (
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
    "SELECT * FROM captures",
    "SELECT COUNT(*) FROM captures",
    "SELECT 1 FROM captures",
    "SELECT (SELECT COUNT(*) FROM captures), owner_key FROM citations",
    "SELECT * FROM main.captures",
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
    'SELECT COUNT(*) FROM "_str_dict"',
    "SELECT COUNT(*) FROM [_str_dict]",
    "SELECT COUNT(*) FROM `_str_dict`",
    "SELECT COUNT(*) FROM subjects, main._str_dict",
    "SELECT * FROM generations",
    "SELECT * FROM mvcc_state",
    "SELECT * FROM logical_accumulators",
    "SELECT * FROM _lj_claims",
    "SELECT COUNT(*) FROM _lj_claims",
    "WITH sneaky AS (SELECT * FROM captures) SELECT * FROM sneaky",
    "SELECT (SELECT source_identity FROM source_references LIMIT 1)",
)


def test_sql_rejects_writes_ddl_pragmas_functions_and_raw_tables(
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


def test_sql_enforces_c14_redaction_and_read_only_tier(
    playbill_http: tuple[TestClient, str, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, instance_id, _key = playbill_http
    ws = tmp_path / "ws"
    ws.mkdir(parents=True)
    secret_file = ws / "secret-audit.txt"
    secret_file.write_text("TOP SECRET LINE\n", encoding="utf-8")
    open_file = ws / "public-notes.txt"
    open_file.write_text("PUBLIC LINE\n", encoding="utf-8")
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
    # Verify a READ_ONLY caller can run cx.sql and gets redacted_restricted_citations=True.
    from cruxible_core.runtime import permissions, playbill_api
    from cruxible_core.runtime.permissions import PermissionMode

    monkeypatch.setattr(permissions, "get_current_mode", lambda: PermissionMode.READ_ONLY)
    monkeypatch.setattr(playbill_api, "get_current_mode", lambda: PermissionMode.READ_ONLY)
    ro_res = cx.sql(
        "SELECT owner_key, body_access, source_identity, start_byte, redacted "
        "FROM citations ORDER BY owner_key"
    )
    assert ro_res.redacted_restricted_citations is True
    assert ro_res.row_count >= 1


def test_sql_mvcc_temp_view_compatibility_c14_derived_redaction_and_timeout() -> None:
    """Simulate Track A's MVCC TEMP VIEW layer and verify authorizer + C14 + derived fail-closed."""
    conn = sqlite3.connect(":memory:")
    try:
        conn.executescript(
            """
            CREATE TABLE mvcc_subject_kinds (
                identity TEXT, kind TEXT, format_tag TEXT, path TEXT,
                artifact_digest TEXT, predecessor_digest TEXT, revision INTEGER,
                lifecycle TEXT, rule TEXT, uniqueness TEXT, key_predicates TEXT
            );
            CREATE TABLE mvcc_subjects (
                identity TEXT, kind TEXT, format_tag TEXT, path TEXT,
                artifact_digest TEXT, predecessor_digest TEXT, revision INTEGER,
                lifecycle TEXT, subject_kind TEXT, subject_id TEXT
            );
            CREATE TABLE mvcc_claims (
                identity TEXT, kind TEXT, format_tag TEXT, path TEXT,
                artifact_digest TEXT, predecessor_digest TEXT, revision INTEGER,
                lifecycle TEXT, statement_digest TEXT, claim_type_identity TEXT,
                claim_type_digest TEXT, subject_path TEXT, subject_selector_scheme TEXT,
                subject_selector_value TEXT, predicate TEXT, qualifier TEXT, role TEXT,
                object_kind TEXT, object_path TEXT, object_selector_scheme TEXT,
                object_selector_value TEXT, literal_type TEXT, literal_text TEXT,
                literal_boolean INTEGER, literal_integer_text TEXT, literal_digest TEXT,
                none_of TEXT, effective_from_us INTEGER, effective_until_us INTEGER,
                shell_context_digest TEXT
            );
            CREATE TABLE mvcc_capture_contracts (
                identity TEXT, artifact_digest TEXT, epistemic_grade TEXT, body_access TEXT
            );
            CREATE TABLE mvcc_source_references (
                source_ref_key TEXT, kind TEXT, source_identity TEXT, coordinate_type TEXT,
                source_version_key TEXT, selector_type TEXT, start_byte INTEGER, end_byte INTEGER,
                start_byte_decimal TEXT, end_byte_decimal TEXT, ledger_path TEXT,
                cas_content_digest TEXT, replayability TEXT
            );
            CREATE TABLE mvcc_captures (
                capture_digest TEXT, contract_digest TEXT, evidence_commitment_digest TEXT,
                observed_content_digest TEXT, producer_identity TEXT, observed_at_us INTEGER,
                logical_source_id TEXT, source_ref_key TEXT
            );
            CREATE TABLE mvcc_citation_uses (
                owner_kind TEXT, owner_key TEXT, use_key TEXT,
                capture_digest TEXT, origin TEXT, role TEXT
            );
            CREATE TEMP VIEW subject_kinds AS SELECT * FROM mvcc_subject_kinds;
            CREATE TEMP VIEW subjects AS SELECT * FROM mvcc_subjects;
            CREATE TEMP VIEW claims AS SELECT * FROM mvcc_claims;
            CREATE TEMP VIEW capture_contracts AS SELECT * FROM mvcc_capture_contracts;
            CREATE TEMP VIEW source_references AS SELECT * FROM mvcc_source_references;
            CREATE TEMP VIEW captures AS SELECT * FROM mvcc_captures;
            CREATE TEMP VIEW citation_uses AS SELECT * FROM mvcc_citation_uses;

            INSERT INTO mvcc_capture_contracts VALUES
                ('CaptureContract:open.obs', 'sha256:open', 'observed', 'open'),
                ('CaptureContract:rest.obs', 'sha256:rest', 'observed', 'restricted'),
                ('CaptureContract:open.der', 'sha256:der', 'derived', 'open');
            INSERT INTO mvcc_source_references VALUES
                ('sr1', 'external', 'public.md', 'file', 'v1', 'byte',
                 0, 10, NULL, NULL, NULL, NULL, 'replayable'),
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

        # Direct access to MVCC TEMP VIEW `captures` or physical `mvcc_captures` is DENIED!
        for forbidden in (
            "SELECT * FROM captures",
            "SELECT COUNT(*) FROM captures",
            "SELECT * FROM mvcc_captures",
            "SELECT * FROM source_references",
        ):
            with pytest.raises(ReadRefusalError) as exc_info:
                execute_bounded_sql(conn, sql=forbidden, can_read_restricted=False)
            assert exc_info.value.error_code == "cruxible.sql.disallowed"

        # Without restricted permission: ONLY open observed shows locator/span;
        # restricted, derived (D-R37 d6), and superseded/unindexed fail closed to NULL!
        _cols, rows, _trunc = execute_bounded_sql(
            conn,
            sql=(
                "SELECT owner_key, body_access, logical_source_id, source_identity, "
                "start_byte, end_byte, redacted FROM citations ORDER BY owner_key"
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

        # Response byte cap check
        with pytest.raises(ReadRefusalError) as size_exc:
            execute_bounded_sql(
                conn,
                sql="SELECT 'abcdefghij' AS s FROM citations",
                max_response_bytes=16,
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

        # Verify TEMP VIEW cleanup: `citations` was dropped, MVCC views untouched!
        temp_views = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM temp.sqlite_master WHERE type='view'"
            ).fetchall()
        }
        assert "citations" not in temp_views
        assert {"claims", "subjects", "captures"}.issubset(temp_views)
    finally:
        conn.close()
