"""Coverage reads authoritative artifacts once without retaining mutable read state."""

from __future__ import annotations

import copy
import hashlib
from pathlib import Path

import pytest

from cruxible_client.contracts.captures import (
    capture_contract_digest,
    capture_contract_is_self_asserted,
    parse_capture_contract,
    parse_capture_envelope,
)
from cruxible_client.contracts.claim_verdicts import observation_trust_grade
from cruxible_client.contracts.claims import (
    AcceptedClaim,
    claim_artifact_digest,
    claim_statement_digest,
)
from cruxible_client.contracts.errors import FormatError
from cruxible_core.coverage.adapter import (
    WorkingSourceObservation,
    observe_working_source,
)
from cruxible_core.coverage.contracts import LogicalSourceIdentity
from cruxible_core.indexes.evidence import citation_sql
from cruxible_core.service.authoring.documents import AcceptedCoordinate
from cruxible_core.service.claims.claims import _claim_from_view, service_list_playbill_claims
from cruxible_core.service.discovery import coverage as coverage
from cruxible_core.storage.cas import BodyAccessContext
from cruxible_core.storage.read_positions import body_present
from tests.core_support._citation_index_oracle import (
    CaptureCitationInputV2,
    build_evidence_citation_index_v2,
)
from tests.core_support._subject_kind_support import fixture_key_claims
from tests.test_authoring.test_authoring_existing_capture import shared_capture_world
from tests.test_evidence.test_citation_retirement_relations import _retire_claim
from tests.test_indexes.test_projection_scanner_integration import _foreign_world


def _projected_index(instance, *, at):  # type: ignore[no-untyped-def]
    """The previous projection-to-artifact route, retained only as a differential oracle."""
    listing = service_list_playbill_claims(instance, at=at, include_retired=True)
    contracts = {}
    for path, content in instance.tree_at(at.git_oid).items():
        if path.startswith("capture-contracts/"):
            contract = parse_capture_contract(content, path=path)
            contracts[capture_contract_digest(contract).tagged] = contract
    claims = []
    captures = {}
    for view in listing.claims:
        artifact = _claim_from_view(view)
        claims.append(
            AcceptedClaim(
                path=view.envelope["path"],
                claim=artifact,
                statement_digest=claim_statement_digest(artifact.statement).tagged,
                artifact_digest=claim_artifact_digest(artifact).tagged,
            )
        )
        for digest in artifact.backing.capture_digests:
            if digest in captures or body_present(instance.body_store(), digest) is False:
                continue
            envelope = parse_capture_envelope(
                instance.body_store().read(
                    digest,
                    access=BodyAccessContext(principal_id="coverage-test", can_read_body=True),
                )
            )
            provenance = (
                "self-asserted"
                if capture_contract_is_self_asserted(contracts[envelope.capture_contract_digest])
                else "daemon-fetched"
            )
            captures[digest] = CaptureCitationInputV2(
                capture_digest=digest,
                envelope=envelope,
                access_class=coverage.COVERAGE_EVIDENCE_ACCESS_CLASS,
                observation_trust=observation_trust_grade(provenance),
            )
    return build_evidence_citation_index_v2(
        at=at,
        captures=tuple(captures[digest] for digest in sorted(captures)),
        claims=tuple(claims),
    )


def test_tree_inputs_equal_projection_inputs_before_and_after_retirement(tmp_path: Path) -> None:
    instance, owner, _actor, first, _second, *_rest = shared_capture_world(tmp_path)
    previous = AcceptedCoordinate.from_internal(instance.accepted_coordinate())
    before = coverage.build_accepted_evidence_index_v2(instance, at=previous)
    assert before == _projected_index(instance, at=previous)

    _retire_claim(instance, owner, first)
    current = AcceptedCoordinate.from_internal(instance.accepted_coordinate())
    assert coverage.build_accepted_evidence_index_v2(instance, at=previous) == before
    after = coverage.build_accepted_evidence_index_v2(instance, at=current)
    assert after == _projected_index(instance, at=current)
    # The two stated Claims' associations, beside the Subject's key Claim's one.
    keys = len(fixture_key_claims(instance.tree_at(instance.accepted_coordinate().git_oid)))
    assert sum(len(row.citation_associations) for row in before.citations) == 2 + keys
    assert sum(len(row.citation_associations) for row in after.citations) == 1 + keys
    assert {d for row in after.citations for d in row.capture_digests} == {
        d for row in before.citations for d in row.capture_digests
    }
    forged = current.model_copy(update={"semantic_root": "sha256:" + "f" * 64})
    with pytest.raises(FormatError):
        coverage.build_accepted_evidence_index_v2(instance, at=forged)


def test_service_reuses_captures_and_matches_projection_route(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    instance, source, _workspace = _foreign_world(tmp_path)
    observation = observe_working_source(
        LogicalSourceIdentity(plane="external", identity="corpus.runbook"), source.read_bytes()
    )
    at = AcceptedCoordinate.from_internal(instance.accepted_coordinate())
    expected_index = _projected_index(instance, at=at)
    capture_count = len({d for row in expected_index.citations for d in row.capture_digests})
    original_parse = citation_sql.capture_envelope
    parsed = 0

    def counted(*args, **kwargs):  # type: ignore[no-untyped-def]
        nonlocal parsed
        parsed += 1
        return original_parse(*args, **kwargs)

    def forbidden(*args, **kwargs):  # type: ignore[no-untyped-def]
        raise AssertionError("coverage must not materialize inspection projections")

    monkeypatch.setattr(citation_sql, "capture_envelope", counted)
    monkeypatch.setattr(
        "cruxible_core.service.claims.claims.service_list_playbill_claims", forbidden
    )
    arguments = dict(
        instance_id=instance.descriptor.instance_id, observations=(observation,), at=at
    )
    with monkeypatch.context() as scoped:
        scoped.setattr(instance, "tree_at", forbidden)
        scoped_actual = coverage.service_resolve_playbill_coverage(instance, **arguments)
    # Default served resolve scopes to observed sources (O(observed), not all Captures).
    assert parsed == 1
    assert scoped_actual.spans

    parsed = 0
    with monkeypatch.context() as scoped:
        scoped.setattr(instance, "tree_at", forbidden)
        actual = coverage.service_resolve_playbill_coverage(
            instance, **arguments, only_observed_sources=False
        )
    assert parsed == capture_count

    def projected_inputs(instance, *, at, access=None):  # type: ignore[no-untyped-def]
        index = _projected_index(instance, at=at)
        return index, coverage._capture_envelopes(instance, index=index)

    monkeypatch.setattr(coverage, "_accepted_evidence_inputs_v2", projected_inputs)
    assert (
        coverage.service_resolve_playbill_coverage(
            instance, **arguments, only_observed_sources=False
        )
        == actual
    )


def test_subsequent_reads_recheck_source_bytes_and_capture_cas(tmp_path: Path) -> None:
    instance, source, _workspace = _foreign_world(tmp_path)
    logical = LogicalSourceIdentity(plane="external", identity="corpus.runbook")
    arguments = dict(instance_id=instance.descriptor.instance_id)
    before = coverage.service_resolve_playbill_coverage(
        instance, observations=(observe_working_source(logical, source.read_bytes()),), **arguments
    )
    source.write_bytes(source.read_bytes().replace(b"ready", b"other"))
    after = coverage.service_resolve_playbill_coverage(
        instance, observations=(observe_working_source(logical, source.read_bytes()),), **arguments
    )
    assert before.at == after.at
    assert before != after
    at = AcceptedCoordinate.from_internal(instance.accepted_coordinate())
    index, first = coverage._accepted_evidence_inputs_v2(instance, at=at)
    # The runbook's Capture (the Subject's key Claim cites one of its own).
    digest = next(d for d, envelope in first.items() if envelope.source.kind == "external")
    # A read's envelope is sealed: it refuses an in-place change, and a caller's
    # changed copy never reaches a later read.
    with pytest.raises(TypeError, match="sealed artifact cannot change in place"):
        first[digest].source.selector["test_mutation"] = True
    changed = copy.deepcopy(first[digest])
    changed.source.selector["test_mutation"] = True
    _, second = coverage._accepted_evidence_inputs_v2(instance, at=at)
    assert "test_mutation" not in second[digest].source.selector
    assert second[digest] == first[digest] != changed
    path = instance.body_store()._path(digest)
    content = path.read_bytes()
    path.unlink()
    # Metadata reads retain their indexed answer until verification observes damage.
    assert coverage.build_accepted_evidence_index_v2(instance, at=at) == index
    assert instance.body_store().availability(digest) == "missing"
    missing = coverage.build_accepted_evidence_index_v2(instance, at=at)
    assert missing == _projected_index(instance, at=at)
    assert digest not in {d for row in missing.citations for d in row.capture_digests}
    path.write_bytes(b"corrupt")
    assert instance.body_store().availability(digest) == "corrupt"
    assert coverage.build_accepted_evidence_index_v2(instance, at=at) == missing
    path.write_bytes(content)
    assert instance.body_store().availability(digest) == "present"
    assert coverage.build_accepted_evidence_index_v2(instance, at=at) == index


def test_many_citation_windows_decode_each_source_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    instance, source, _workspace = _foreign_world(tmp_path)
    at = AcceptedCoordinate.from_internal(instance.accepted_coordinate())
    index, envelopes = coverage._accepted_evidence_inputs_v2(instance, at=at)
    logical = LogicalSourceIdentity(plane="external", identity="corpus.runbook")
    observation = observe_working_source(logical, source.read_bytes())
    digest = next(d for d, envelope in envelopes.items() if envelope.source.kind == "external")
    retired = tuple(
        (logical, "sha256:" + hashlib.sha256(str(n).encode()).hexdigest(), digest)
        for n in range(20)
    )
    original = WorkingSourceObservation.content.fget
    calls = 0

    def counted(self):  # type: ignore[no-untyped-def]
        nonlocal calls
        calls += 1
        return original(self)

    monkeypatch.setattr(WorkingSourceObservation, "content", property(counted))
    windows = coverage._citation_window_observations(
        index=index,
        observations=(observation,),
        envelopes=envelopes,
        retired_associations=retired,
    )
    assert len(windows) == 21
    assert calls == 1


def test_scoped_coverage_rows_scales_linearly_across_many_digests_on_one_source(
    tmp_path: Path,
) -> None:
    """Finding #6 P2: scoped coverage_rows fetches captures in one indexed pass (O(G))."""

    import sqlite3

    from cruxible_client.contracts.artifacts import ArtifactIdentity
    from cruxible_client.contracts.claims import claim_citation_id, claim_path
    from cruxible_core.indexes.evidence.citation_coverage import CitationAccess, coverage_rows
    from cruxible_core.indexes.evidence.citation_sql import SCHEMA_SQL, CitationReader

    def _measure_groups(group_count: int) -> tuple[int, int, int, int]:
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.executescript(SCHEMA_SQL)
        conn.execute(
            "CREATE TABLE claims (identity TEXT PRIMARY KEY, path TEXT NOT NULL, "
            "lifecycle TEXT NOT NULL) STRICT"
        )
        contract_digest = "sha256:" + "c" * 64
        for idx in range(group_count):
            src_ref_key = f"sha256:{idx:064x}"
            cap_digest = f"sha256:{idx + 1000:064x}"
            content_digest = f"sha256:{idx + 2000:064x}"
            bare_id = f"CLM-{idx + 1:032x}"
            claim_id = f"Claim:{bare_id}"
            c_path = claim_path(bare_id)
            conn.execute(
                "INSERT INTO source_references VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    src_ref_key,
                    "external",
                    "src.hot",
                    None,
                    "content",
                    None,
                    "lines",
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    "replayable",
                    None,
                ),
            )
            conn.execute(
                "INSERT INTO captures VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    cap_digest,
                    contract_digest,
                    content_digest,
                    "16",
                    "src.hot",
                    src_ref_key,
                    "Principal:owner",
                    1_700_000_000_000_000 + idx,
                    "exact_bytes",
                    content_digest,
                ),
            )
            conn.execute(
                "INSERT INTO claims VALUES (?,?,?)",
                (claim_id, c_path, "live"),
            )
            use_key = claim_citation_id(
                ArtifactIdentity(kind="Claim", name=bare_id),
                capture_digest=cap_digest,
                role="evidence",
                origin="independent",
            ).tagged
            conn.execute(
                "INSERT INTO citation_uses VALUES (?,?,?,?,?,?)",
                ("Claim", claim_id, use_key, cap_digest, "independent", "evidence"),
            )
            conn.execute(
                "INSERT OR IGNORE INTO claim_cited_captures VALUES (?,?,?,?)",
                (cap_digest, "src.hot", content_digest, "exact_bytes"),
            )

        # Also add unrelated sources to prove scoped query ignores them completely.
        for u_idx in range(group_count * 2):
            u_ref = f"sha256:{u_idx + 90000:064x}"
            u_cap = f"sha256:{u_idx + 95000:064x}"
            u_dig = f"sha256:{u_idx + 99000:064x}"
            u_bare = f"CLM-{u_idx + 100000:032x}"
            u_clm = f"Claim:{u_bare}"
            conn.execute(
                "INSERT INTO source_references VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    u_ref,
                    "external",
                    f"src.unrelated.{u_idx}",
                    None,
                    "content",
                    None,
                    "lines",
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    "replayable",
                    None,
                ),
            )
            conn.execute(
                "INSERT INTO captures VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    u_cap,
                    contract_digest,
                    u_dig,
                    "16",
                    f"src.unrelated.{u_idx}",
                    u_ref,
                    "Principal:owner",
                    1_700_000_000_000_000 + u_idx,
                    "exact_bytes",
                    u_dig,
                ),
            )
            conn.execute(
                "INSERT INTO claims VALUES (?,?,?)",
                (u_clm, claim_path(u_bare), "live"),
            )
            u_use_key = claim_citation_id(
                ArtifactIdentity(kind="Claim", name=u_bare),
                capture_digest=u_cap,
                role="evidence",
                origin="independent",
            ).tagged
            conn.execute(
                "INSERT INTO citation_uses VALUES (?,?,?,?,?,?)",
                ("Claim", u_clm, u_use_key, u_cap, "independent", "evidence"),
            )
            conn.execute(
                "INSERT OR IGNORE INTO claim_cited_captures VALUES (?,?,?,?)",
                (u_cap, f"src.unrelated.{u_idx}", u_dig, "exact_bytes"),
            )

        captures_queries = 0
        total_queries = 0
        vm_steps = 0

        class _CountingReader(CitationReader):
            def _rows(
                self, sql: str, params: tuple[object, ...] = ()
            ) -> tuple[dict[str, object], ...]:
                nonlocal captures_queries, total_queries
                total_queries += 1
                if "FROM claim_cited_captures cc " in sql:
                    captures_queries += 1
                return super()._rows(sql, params)

        def _progress() -> int:
            nonlocal vm_steps
            vm_steps += 1
            return 0

        conn.set_progress_handler(_progress, 1)
        reader = _CountingReader(conn, exact_source=lambda _path: b"")
        at = AcceptedCoordinate(
            git_oid="a" * 40,
            semantic_root="sha256:" + "1" * 64,
            generation_root="sha256:" + "2" * 64,
            compiler_digest="sha256:" + "3" * 64,
        )
        # Withhold all captures so envelopes come straight from the index without CAS I/O.
        access = CitationAccess(
            restricted=lambda digests: set(digests),
            self_asserted=lambda _cd: False,
            withhold=True,
        )
        idx, _envs = coverage_rows(
            reader,
            bodies=None,  # type: ignore[arg-type]
            at=at,
            version=2,
            access=access,
            only_logical_sources=(LogicalSourceIdentity(plane="external", identity="src.hot"),),
        )
        conn.set_progress_handler(None, 0)
        conn.close()
        assert len(idx.citations) == group_count
        assert idx.truncated is True
        return captures_queries, total_queries, vm_steps, len(idx.citations)

    cap_q_10, tot_q_10, vm_10, count_10 = _measure_groups(10)
    cap_q_100, tot_q_100, vm_100, count_100 = _measure_groups(100)
    assert count_10 == 10 and count_100 == 100
    # Claim-cited captures (one batched fetch), claim_cited_captures omission probe,
    # and citation_uses stay O(1) in query count regardless of group count.
    assert cap_q_10 == 1 and cap_q_100 == 1
    assert tot_q_10 == 3 and tot_q_100 == 3
    # 10x more digest groups must scale linearly in SQLite VM steps (ratio < 15x,
    # never the ~59x quadratic blowup from per-group rescans).
    assert vm_10 > 0
    assert vm_100 / vm_10 < 15.0, f"quadratic VM blowup: vm_10={vm_10}, vm_100={vm_100}"


def test_scoped_coverage_omission_probe_does_not_scan_attestation_only_captures() -> None:
    """Astra R3 P1 #1: attestation-only exact_bytes Captures never inflate the scoped
    coverage omission probe (VM steps stay O(1) across 10 vs 1,000 attestation-only
    Captures and truncated remains False)."""

    import sqlite3

    from cruxible_core.indexes.evidence.citation_coverage import CitationAccess, coverage_rows
    from cruxible_core.indexes.evidence.citation_sql import SCHEMA_SQL, CitationReader

    def _measure_attestations(n_attestations: int) -> int:
        conn = sqlite3.connect(":memory:")
        conn.executescript(
            "CREATE TABLE claims (identity TEXT PRIMARY KEY, path TEXT NOT NULL, "
            "lifecycle TEXT NOT NULL) STRICT;\n" + SCHEMA_SQL
        )
        contract_digest = "sha256:" + "c" * 64
        for i in range(n_attestations):
            ref = f"sha256:{i + 1:064x}"
            cap = f"sha256:{i + 10_001:064x}"
            dig = f"sha256:{i + 20_001:064x}"
            att = f"sha256:{i + 30_001:064x}"
            conn.execute(
                "INSERT INTO source_references VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    ref,
                    "external",
                    f"src.att.{i}",
                    None,
                    "content",
                    None,
                    "lines",
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    "replayable",
                    None,
                ),
            )
            conn.execute(
                "INSERT INTO captures VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    cap,
                    contract_digest,
                    dig,
                    "16",
                    f"src.att.{i}",
                    ref,
                    "Principal:owner",
                    1_700_000_000_000_000 + i,
                    "exact_bytes",
                    dig,
                ),
            )
            conn.execute(
                "INSERT INTO citation_uses VALUES ('attestation',?,?,?,NULL,NULL)",
                (att, cap, cap),
            )

        vm = 0

        def _tick() -> int:
            nonlocal vm
            vm += 1
            return 0

        conn.set_progress_handler(_tick, 1)
        reader = CitationReader(conn, exact_source=lambda _p: b"")
        at = AcceptedCoordinate(
            git_oid="a" * 40,
            semantic_root="sha256:" + "1" * 64,
            generation_root="sha256:" + "2" * 64,
            compiler_digest="sha256:" + "3" * 64,
        )
        access = CitationAccess(
            restricted=lambda _digests: set(),
            self_asserted=lambda _cd: False,
            withhold=False,
        )
        idx, _envs = coverage_rows(
            reader,
            bodies=None,  # type: ignore[arg-type]
            at=at,
            version=2,
            access=access,
            only_logical_sources=(LogicalSourceIdentity(plane="external", identity="src.obs"),),
        )
        conn.set_progress_handler(None, 0)
        conn.close()
        assert idx.citations == ()
        assert idx.truncated is False
        return vm

    vm_10 = _measure_attestations(10)
    vm_1000 = _measure_attestations(1_000)
    assert vm_10 > 0
    assert vm_1000 <= vm_10 * 2 + 50, (vm_10, vm_1000)


@pytest.mark.parametrize("only_observed_sources", [False, True])
def test_service_resolve_hashes_index_and_overlay_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    only_observed_sources: bool,
) -> None:
    from cruxible_core.coverage import manifest as manifest_module
    from cruxible_core.coverage import resolver as resolver_module
    from cruxible_core.coverage.indexes import (
        evidence_citation_index_digest,
        working_occurrence_overlay_digest,
    )

    instance, source, _workspace = _foreign_world(tmp_path)
    logical = LogicalSourceIdentity(plane="external", identity="corpus.runbook")
    observation = observe_working_source(logical, source.read_bytes())
    calls = {"index": 0, "overlay": 0}

    def counted_index(idx: object) -> str:
        calls["index"] += 1
        return evidence_citation_index_digest(idx)  # type: ignore[arg-type]

    def counted_overlay(ovl: object) -> str:
        calls["overlay"] += 1
        return working_occurrence_overlay_digest(ovl)  # type: ignore[arg-type]

    for mod in (coverage, manifest_module, resolver_module):
        monkeypatch.setattr(mod, "evidence_citation_index_digest", counted_index)
        monkeypatch.setattr(mod, "working_occurrence_overlay_digest", counted_overlay)

    result = coverage.service_resolve_playbill_coverage(
        instance,
        instance_id=instance.descriptor.instance_id,
        observations=(observation,),
        only_observed_sources=only_observed_sources,
    )
    assert result.spans
    assert calls == {"index": 1, "overlay": 1}


def test_scoped_coverage_ignores_attestation_only_captures_on_observed_source() -> None:
    """Astra R4 P1 #3: attestation-only Captures on the observed source itself and matching
    its commitment digest never inflate scoped coverage (driven by claim_cited_captures)."""

    import sqlite3

    from cruxible_core.indexes.evidence.citation_coverage import CitationAccess, coverage_rows
    from cruxible_core.indexes.evidence.citation_sql import SCHEMA_SQL, CitationReader

    obs_source = "src.observed"
    obs_commitment = "sha256:" + "9" * 64

    def _measure(n_attestations: int) -> int:
        conn = sqlite3.connect(":memory:")
        conn.executescript(
            "CREATE TABLE claims (identity TEXT PRIMARY KEY, path TEXT NOT NULL, "
            "lifecycle TEXT NOT NULL) STRICT;\n" + SCHEMA_SQL
        )
        contract_digest = "sha256:" + "c" * 64
        for i in range(n_attestations):
            ref = f"sha256:{i + 5000:064x}"
            cap = f"sha256:{i + 25000:064x}"
            att = f"sha256:{i + 45000:064x}"
            conn.execute(
                "INSERT INTO source_references VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    ref,
                    "external",
                    obs_source,
                    None,
                    "content",
                    None,
                    "lines",
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    "replayable",
                    None,
                ),
            )
            conn.execute(
                "INSERT INTO captures VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    cap,
                    contract_digest,
                    obs_commitment,
                    "16",
                    obs_source,
                    ref,
                    "Principal:owner",
                    1_700_000_000_000_000 + i,
                    "exact_bytes",
                    obs_commitment,
                ),
            )
            conn.execute(
                "INSERT INTO citation_uses VALUES ('attestation',?,?,?,NULL,NULL)",
                (att, cap, cap),
            )

        vm = 0

        def _tick() -> int:
            nonlocal vm
            vm += 1
            return 0

        conn.set_progress_handler(_tick, 1)
        reader = CitationReader(conn, exact_source=lambda _p: b"")
        at = AcceptedCoordinate(
            git_oid="a" * 40,
            semantic_root="sha256:" + "1" * 64,
            generation_root="sha256:" + "2" * 64,
            compiler_digest="sha256:" + "3" * 64,
        )
        access = CitationAccess(
            restricted=lambda _digests: set(),
            self_asserted=lambda _cd: False,
            withhold=False,
        )
        idx, _envs = coverage_rows(
            reader,
            bodies=None,  # type: ignore[arg-type]
            at=at,
            version=2,
            access=access,
            only_logical_sources=(LogicalSourceIdentity(plane="external", identity=obs_source),),
            only_content_digests=(obs_commitment,),
        )
        conn.set_progress_handler(None, 0)
        conn.close()
        assert idx.citations == ()
        assert idx.truncated is False
        return vm

    vm_10 = _measure(10)
    vm_1000 = _measure(1_000)
    assert vm_10 > 0
    assert vm_1000 <= vm_10 * 2 + 50, (vm_10, vm_1000)


def test_mvcc_head_views_skip_retired_rows_for_scoped_coverage_and_retained_locks() -> None:
    """Astra R4 P1 #2: claim_cited_captures and provider_retained_locks use live-only MVCC
    indexes so head-view lookups stay O(1) across 10 vs 1,000 retired MVCC rows."""

    import sqlite3

    from cruxible_core.indexes.evidence.citation_coverage import CitationAccess, coverage_rows
    from cruxible_core.indexes.evidence.citation_sql import CitationReader
    from cruxible_core.indexes.mvcc import (
        _seed_stat1,
        mvcc_complete_schema_sql,
        mvcc_schema_specs,
        rewrite_mvcc_read_sql,
    )

    obs_source = "src.mvcc.obs"
    obs_commitment = "sha256:" + "7" * 64
    target_lock = "sha256:" + "8" * 64

    class _MvccReader(CitationReader):
        def _rows(self, sql: str, values: tuple[object, ...] = ()) -> tuple[dict[str, object], ...]:
            return super()._rows(rewrite_mvcc_read_sql(sql), values)

    def _measure_mvcc(n_retired: int) -> tuple[int, int]:
        conn = sqlite3.connect(":memory:")
        conn.executescript(mvcc_complete_schema_sql())
        _seed_stat1(conn)
        specs, _, _, _ = mvcc_schema_specs()
        for spec in specs:
            conn.execute(spec.head_view_sql())
        for i in range(n_retired):
            conn.execute(
                "INSERT INTO _mvcc_claim_cited_captures("
                "since_gen,until_gen,capture_digest,logical_source_id,"
                "evidence_commitment_digest,commitment_digest_kind"
                ") VALUES (0, 1, ?, ?, ?, ?)",
                (f"sha256:{i:064x}", obs_source, obs_commitment, "exact_bytes"),
            )
            conn.execute(
                "INSERT INTO _mvcc_provider_retained_locks("
                "since_gen,until_gen,lock_sha256,target_identity,reason,provider_name,path"
                ") VALUES (0, 1, ?, ?, 'head', 'p', ?)",
                (target_lock, f"Provider:p/b{i}", f"providers/p/b{i}.json"),
            )

        vm = 0

        def _tick() -> int:
            nonlocal vm
            vm += 1
            return 0

        reader = _MvccReader(conn, exact_source=lambda _p: b"")
        at = AcceptedCoordinate(
            git_oid="a" * 40,
            semantic_root="sha256:" + "1" * 64,
            generation_root="sha256:" + "2" * 64,
            compiler_digest="sha256:" + "3" * 64,
        )
        access = CitationAccess(
            restricted=lambda _digests: set(),
            self_asserted=lambda _cd: False,
            withhold=False,
        )
        conn.set_progress_handler(_tick, 1)
        idx, _envs = coverage_rows(
            reader,
            bodies=None,  # type: ignore[arg-type]
            at=at,
            version=2,
            access=access,
            only_logical_sources=(LogicalSourceIdentity(plane="external", identity=obs_source),),
            only_content_digests=(obs_commitment,),
        )
        cov_vm = vm
        assert idx.citations == ()
        assert idx.truncated is False

        vm = 0
        lock_rows = conn.execute(
            rewrite_mvcc_read_sql(
                "SELECT DISTINCT path FROM main.provider_retained_locks WHERE lock_sha256 IN (?)"
            ),
            (target_lock,),
        ).fetchall()
        lock_vm = vm
        assert lock_rows == []
        conn.set_progress_handler(None, 0)
        conn.close()
        return cov_vm, lock_vm

    cov_10, lock_10 = _measure_mvcc(10)
    cov_1000, lock_1000 = _measure_mvcc(1_000)
    assert cov_10 > 0 and lock_10 > 0
    assert cov_1000 <= cov_10 * 2 + 50, (cov_10, cov_1000)
    assert lock_1000 <= lock_10 * 2 + 50, (lock_10, lock_1000)


def test_source_claim_uses_retired_windows_ignore_attestation_only_captures_on_mvcc() -> None:
    """Astra R8 P1 #3: retired citation-window lookup (source_claim_uses) starts from
    claim_cited_captures on MVCC head views so attestation-only Captures on the observed
    source never cause linear scanning."""

    import sqlite3

    from cruxible_core.indexes.evidence.citation_coverage import CitationAccess, coverage_rows
    from cruxible_core.indexes.evidence.citation_sql import CitationReader
    from cruxible_core.indexes.mvcc import (
        _DictInterner,
        _seed_stat1,
        mvcc_complete_schema_sql,
        mvcc_schema_specs,
        rewrite_mvcc_read_sql,
    )

    obs_source = "src.mvcc.retired"

    class _MvccReader(CitationReader):
        def _rows(self, sql: str, values: tuple[object, ...] = ()) -> tuple[dict[str, object], ...]:
            return super()._rows(rewrite_mvcc_read_sql(sql), values)

    def _measure(n_attestations: int) -> tuple[int, int]:
        conn = sqlite3.connect(":memory:")
        conn.executescript(mvcc_complete_schema_sql())
        _seed_stat1(conn)
        specs, _, _, _ = mvcc_schema_specs()
        for spec in specs:
            conn.execute(spec.head_view_sql())
        interner = _DictInterner(conn)
        src_id = interner.intern(obs_source)
        contract_id = interner.intern("sha256:" + "c" * 64)
        prod_id = interner.intern("Principal:owner")
        kind_id = interner.intern("exact_bytes")
        for i in range(n_attestations):
            ref_id = interner.intern(f"ref:{i}")
            cap_dig = f"sha256:{i:064x}"
            cap_id = interner.intern(cap_dig)
            att_key = f"att:{i}"
            conn.execute(
                "INSERT INTO _mvcc_source_references("
                "since_gen,until_gen,source_ref_key,kind,source_identity"
                ") VALUES (0, NULL, ?, 'external', ?)",
                (ref_id, src_id),
            )
            conn.execute(
                "INSERT INTO _mvcc_captures("
                "since_gen,until_gen,capture_digest,contract_digest,evidence_commitment_digest,"
                "commitment_byte_length_decimal,logical_source_id,source_ref_key,producer_identity,"
                "observed_at_us,commitment_digest_kind,observed_content_digest"
                ") VALUES (0, NULL, ?, ?, ?, '10', ?, ?, ?, ?, ?, ?)",
                (cap_dig, contract_id, cap_id, src_id, ref_id, prod_id, i, kind_id, cap_id),
            )
            conn.execute(
                "INSERT INTO _mvcc_citation_uses("
                "since_gen,until_gen,owner_kind,owner_key,use_key,capture_digest,origin,role"
                ") VALUES (0, NULL, 'attestation', ?, ?, ?, NULL, NULL)",
                (att_key, cap_dig, cap_id),
            )
        reader = _MvccReader(conn, exact_source=lambda _p: b"")
        at = AcceptedCoordinate(
            git_oid="a" * 40,
            semantic_root="sha256:" + "1" * 64,
            generation_root="sha256:" + "2" * 64,
            compiler_digest="sha256:" + "3" * 64,
        )
        access = CitationAccess(
            restricted=lambda _digests: set(),
            self_asserted=lambda _cd: False,
            withhold=False,
        )
        vm = 0

        def _tick() -> int:
            nonlocal vm
            vm += 1
            return 0

        conn.set_progress_handler(_tick, 1)
        idx, _envs = coverage_rows(
            reader,
            bodies=None,  # type: ignore[arg-type]
            at=at,
            version=2,
            access=access,
            only_logical_sources=(LogicalSourceIdentity(plane="external", identity=obs_source),),
        )
        cov_vm = vm
        assert idx.citations == ()
        assert idx.truncated is False

        vm = 0
        rows = reader.source_claim_uses(obs_source, lifecycle="retired")
        retired_vm = vm
        conn.set_progress_handler(None, 0)
        conn.close()
        assert rows == ()
        return cov_vm, retired_vm

    cov_10, ret_10 = _measure(10)
    cov_1000, ret_1000 = _measure(1_000)
    assert cov_10 > 0 and ret_10 > 0
    assert cov_1000 <= cov_10 * 2 + 50, (cov_10, cov_1000)
    assert ret_1000 <= ret_10 * 2 + 50, (ret_10, ret_1000)
