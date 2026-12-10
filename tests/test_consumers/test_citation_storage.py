"""A Claim's repair value occupies the same space at one and many citations."""

import sqlite3
from pathlib import Path

from cruxible_core.consumers.next import facts
from cruxible_core.service.discovery.next import _CitationCommitment


def test_citations_store_the_claim_repair_value_once(tmp_path: Path) -> None:
    size_delta = []
    for count in (1, 16):
        sizes = []
        for length in (16, 65536):
            database = tmp_path / f"{count}-{length}.sqlite3"
            conn = sqlite3.connect(database)
            try:
                conn.executescript(facts._SCHEMA)
                arguments = {"field": "title", "subject": "work/one", "value": "x" * length}
                digest_id = facts._intern_digest(conn, "d")
                slot_id = facts._intern(conn, "intern_slots", "slot", "r")
                cursor = conn.execute(
                    "INSERT INTO claim_facts(claim_id,path,artifact_digest_id,lifecycle,predicate,"
                    "subject_path,res_slot_id,set_args_json)"
                    " VALUES ('one','p',?,'live','title','work/one',?,?)",
                    (digest_id, slot_id, facts._json(arguments)),
                )
                claim_rowid = cursor.lastrowid
                citations = [f"cite-{i}" for i in range(count)]
                for citation in citations:
                    commitment = _CitationCommitment(
                        citation,
                        "digest",
                        10,
                        "one",
                        None,
                        None,
                        set_arguments=tuple(sorted(arguments.items())),
                    )
                    row = facts._citation_row("one", commitment)
                    stored_row = (
                        claim_rowid,
                        row[1],
                        facts._pack_digest(str(row[2])),
                        row[3],
                        row[4],
                        None if row[5] is None else facts._intern_digest(conn, str(row[5])),
                        *row[6:],
                    )
                    marks = ",".join("?" for _ in stored_row)
                    conn.execute(
                        f"INSERT INTO citation_commitments VALUES ({marks})",
                        stored_row,
                    )
                found, error, missing = facts._served_citations(conn, tuple(citations))
                assert not error and not missing and found is not None
                assert len(found) == count
                assert all(
                    item.set_arguments == commitment.set_arguments for item in found.values()
                )
                conn.commit()
            finally:
                conn.close()
            sizes.append(database.stat().st_size)
        size_delta.append(sizes[1] - sizes[0])
    assert size_delta[0] == size_delta[1]
    assert 60 * 1024 <= size_delta[0] <= 68 * 1024, size_delta


def test_next_facts_state_sqlite_density_and_leaf_fill_at_100_and_1000_live_claims(
    tmp_path: Path,
) -> None:
    """B3 storage density law (``dev.law/next-facts-citation-value-dedup``):
    ``exhaust/next/facts/state.sqlite3`` stays ``<= 3 KiB/live-claim`` and
    ``claim_facts`` leaf-page fill stays ``>= 70%`` across N=100 and N=1,000 live claims."""

    from datetime import UTC, datetime, timedelta

    now = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)
    sizes: dict[int, int] = {}
    for count in (100, 1_000):
        database = tmp_path / f"state-{count}.sqlite3"
        conn = sqlite3.connect(database)
        try:
            conn.executescript(facts._SCHEMA)
            slot_cache: dict[str, int] = {}
            rk_cache: dict[str, int] = {}
            d_cache: dict[str, int] = {}
            ct_id = facts._intern_digest(conn, "sha256:" + "c" * 64, d_cache)
            cap_d = "sha256:" + "d" * 64
            body_d = "sha256:" + "b" * 64
            src_d = "sha256:" + "e" * 64
            cap_id = facts._intern_digest(conn, cap_d, d_cache)
            body_id = facts._intern_digest(conn, body_d, d_cache)
            src_id = facts._intern_digest(conn, src_d, d_cache)
            rk_ct = facts._intern(
                conn, "intern_read_keys", "read_key", "path:claim-types/severity.json", rk_cache
            )
            rk_sk = facts._intern(
                conn, "intern_read_keys", "read_key", "path:subject-kinds/finding.json", rk_cache
            )
            rk_bk = facts._intern(
                conn, "intern_read_keys", "read_key", f"backing:{cap_d}", rk_cache
            )
            rk_cp = facts._intern(
                conn, "intern_read_keys", "read_key", f"capture:{cap_d}", rk_cache
            )
            for i in range(count):
                cid = f"Claim:CLM-{i:032x}"
                path = f"claims/{i % 256:02x}/CLM-{i:032x}.json"
                subj = f"subjects/finding/item-{i:04d}.json"
                ad_id = facts._intern_digest(conn, f"sha256:{i:064x}", d_cache)
                res_slot = facts._json(
                    {
                        "predicate": "severity",
                        "subject": {
                            "artifact_path": subj,
                            "selector": {"scheme": "whole", "value": ""},
                        },
                    }
                )
                rs_id = facts._intern(conn, "intern_slots", "slot", res_slot, slot_cache)
                verdict = facts._VERDICTS.validate_python(
                    {
                        "tag": "cruxible-claim-verdict-v3",
                        "claim_statement_digest": f"sha256:{(i + 10_000):064x}",
                        "adjudication_rule_digest": "sha256:" + "1" * 64,
                        "evaluation_time": now,
                        "verdict": "supported",
                        "currency": "current",
                        "basis_kinds": ["replay_verified"],
                        "authority_basis": ["captured_evidence"],
                        "provenance_grades": ["daemon-fetched"],
                        "epistemic_grades": ["observed"],
                        "supporting_evidence_digests": [cap_d],
                        "contradicting_evidence_digests": [],
                        "unsure_evidence_digests": [],
                        "control_components": [
                            {
                                "evidence_digests": [cap_d],
                                "control_domains": ["workspace"],
                                "provider_identities": ["Provider:workspace.file@1"],
                            }
                        ],
                        "freshness_expirations": [
                            {
                                "tag": "playbill-evidence-freshness-expiration-v1",
                                "capture_digest": cap_d,
                                "observed_at": now,
                                "expires_at": now + timedelta(days=30),
                            }
                        ],
                        "refusal_codes": [],
                    }
                )
                verdict_json = facts.encode_verdict(verdict)
                if i == 0:
                    assert facts.decode_verdict(verdict_json, evaluation_time=now) == verdict
                cursor = conn.execute(
                    f"INSERT INTO claim_facts({','.join(facts._CLAIM_FACTS_COLUMNS)}) "
                    f"VALUES ({','.join('?' for _ in facts._CLAIM_FACTS_COLUMNS)})",
                    (
                        cid,
                        path,
                        ad_id,
                        "live",
                        "severity",
                        None,
                        subj,
                        None,
                        rs_id,
                        ct_id,
                        1,
                        verdict_json,
                        "supported",
                        "current",
                        "accepted",
                        1,
                        int((now + timedelta(days=30)).timestamp() * 1_000_000),
                        facts._json(
                            {
                                "field": "severity",
                                "subject": f"finding/item-{i:04d}",
                                "value": "high",
                            }
                        ),
                        int(now.timestamp() * 1_000_000),
                        int((now + timedelta(days=23)).timestamp() * 1_000_000),
                        None,
                        None,
                        None,
                        None,
                        0,
                    ),
                )
                rowid = cursor.lastrowid
                rk_subj = facts._intern(
                    conn, "intern_read_keys", "read_key", f"path:{subj}", rk_cache
                )
                conn.executemany(
                    "INSERT INTO fact_reads VALUES (?,?)",
                    [
                        (rk_ct, rowid),
                        (rk_sk, rowid),
                        (rk_bk, rowid),
                        (rk_cp, rowid),
                        (rk_subj, rowid),
                    ],
                )
                conn.execute("INSERT INTO claim_lineage VALUES (?,?)", (ad_id, rowid))
                conn.execute(
                    "INSERT INTO capture_bodies VALUES (?,?,?,?)",
                    (body_id, cap_id, rowid, "[1,2,3,4]"),
                )
                conn.execute(
                    "INSERT INTO citation_commitments VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        rowid,
                        f"CIT-{i:032x}",
                        facts._pack_digest(f"sha256:{(i + 20_000):064x}"),
                        120,
                        "src.items",
                        src_id,
                        0,
                        120,
                        None,
                        1,
                        None,
                        "workspace",
                        '{"kind":"span"}',
                        0,
                    ),
                )
                conn.execute(
                    "INSERT INTO slot_status VALUES (?,?,?,?,?,?,?,?,?)",
                    (
                        rs_id,
                        facts._json([cid]),
                        "single",
                        ct_id,
                        facts._json({cid: "accepted"}),
                        0,
                        1000,
                        None,
                        None,
                    ),
                )
                conn.execute("INSERT INTO subject_shells VALUES (?,?)", (subj, "finding"))
                cslot = facts._conflict_slot(res_slot, None)
                conn.execute(
                    "INSERT INTO row_keys VALUES (?,?,?,?,NULL,NULL)", ("slot", cslot, 0, 1000)
                )
            conn.commit()
            leaf_pages, payload_bytes, pg_bytes = conn.execute(
                "SELECT count(*), sum(payload), sum(pgsize) FROM dbstat "
                "WHERE name='claim_facts' AND pagetype='leaf'"
            ).fetchone()
            assert leaf_pages > 0
            leaf_fill = payload_bytes / pg_bytes
            assert leaf_fill >= 0.70, (count, leaf_pages, leaf_fill)
        finally:
            conn.close()
        sizes[count] = database.stat().st_size

    bytes_per_claim_1000 = sizes[1_000] / 1_000
    marginal_bytes_per_claim = (sizes[1_000] - sizes[100]) / 900
    assert bytes_per_claim_1000 <= 3 * 1024, bytes_per_claim_1000
    assert marginal_bytes_per_claim <= 3 * 1024, marginal_bytes_per_claim


def test_event_index_sqlite_density_at_100_and_1000_records(tmp_path: Path) -> None:
    """B3 storage density law: ``exhaust/procedure-runs/event-index.sqlite3`` stays
    ``<= 800 B/journal-record`` at scale (N=100 vs N=1,000 realistic journal records)."""

    from cruxible_core.exhaust.journal_index import (
        _SCHEMA as JI_SCHEMA,
    )
    from cruxible_core.exhaust.journal_index import (
        _SCHEMA_VERSION as JI_SCHEMA_VERSION,
    )
    from cruxible_core.exhaust.journal_index import (
        _intern_partition,
        _intern_run,
        _intern_stream,
        _pack_digest,
        _statements,
    )

    kinds = (
        "admission_bound",
        "source_request_derived",
        "source_read",
        "provider_invocation_started",
        "provider_invocation_completed",
        "produced_capture",
        "terminal_egress",
        "attempt_finalized",
    )
    sizes: dict[int, int] = {}
    for count in (100, 1_000):
        database = tmp_path / f"event-index-{count}.sqlite3"
        conn = sqlite3.connect(database)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            _statements(conn, JI_SCHEMA)
            conn.execute(f"PRAGMA user_version={JI_SCHEMA_VERSION}")
            stream_id = _intern_stream(
                conn,
                '{"instance_id":"inst_test","journal_family":"procedure-exhaust-v1",'
                '"stream_id":"procedures"}',
            )
            part_id = _intern_partition(conn, "line:proc-line-alpha")
            run_cache: dict[str, int] = {}
            rows = []
            for i in range(count):
                run_id = f"RUN-{i // len(kinds):064x}"
                run_ref = run_cache.get(run_id)
                if run_ref is None:
                    run_ref = _intern_run(conn, run_id)
                    run_cache[run_id] = run_ref
                kind = kinds[i % len(kinds)]
                occurrence = f"occ-{i // len(kinds):06d}" if kind == "admission_bound" else None
                rows.append(
                    (
                        stream_id,
                        part_id,
                        i + 1,
                        i * 256,
                        256,
                        _pack_digest(f"sha256:{i:064x}"),
                        _pack_digest(f"sha256:{max(0, i - 1):064x}"),
                        kind,
                        run_ref,
                        occurrence,
                        _pack_digest(f"sha256:{(i * 7):064x}"),
                        "2026-11-01T00:00:00Z",
                    )
                )
            conn.executemany(
                "INSERT INTO records(stream_id,part_id,sequence,offset,size,digest,previous,"
                "event_kind,run_ref,occurrence_id,payload_digest,recorded_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                rows,
            )
            conn.commit()
            assert str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower() == "wal"
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            conn.close()
        sizes[count] = database.stat().st_size

    bytes_per_record_1000 = sizes[1_000] / 1_000
    marginal_bytes_per_record = (sizes[1_000] - sizes[100]) / 900
    assert bytes_per_record_1000 <= 800.0, bytes_per_record_1000
    assert marginal_bytes_per_record <= 800.0, marginal_bytes_per_record
