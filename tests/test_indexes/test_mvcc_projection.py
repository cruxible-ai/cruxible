"""End-to-end tests for the single WAL temporal MVCC projection DB (D1a + D1b)."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from cruxible_client.contracts.cas_contracts import BodyAccessContext
from cruxible_client.contracts.get_reads import GetRequest, GetSubjectCard
from cruxible_core.compiler.assembler import ProjectionAssembler
from cruxible_core.indexes.mvcc import (
    MVCC_APPLICATION_ID,
    MVCC_DATABASE_FILE,
    MVCCReadConnection,
    compact_mvcc_retired_rows,
    mvcc_database_path,
    mvcc_generation_count_and_dict_size,
    mvcc_retained_info,
)
from cruxible_core.indexes.projection import (
    PROJECTION_STORAGE_SCHEMA_VERSION,
    AcceptedProjectionCoordinate,
    MVCCProjectionPiece,
    ProjectionManifest,
)
from cruxible_core.indexes.serving import (
    SERVING_MANIFEST_FILE,
    ServingManifestV2,
    bind_current_projection,
    load_serving_manifest,
)
from cruxible_core.indexes.sqlite import (
    detect_projection_orphans,
    load_projection_manifest,
)
from cruxible_core.runtime.instance import PlaybillInstance
from cruxible_core.runtime.retention import DEFAULT_RETENTION, RetentionSettings
from cruxible_core.service.discovery.get import service_playbill_get
from tests.core_support._write_support import KIND, seed_write_surface
from tests.test_floor.test_floor_index import _set, _write

WI1 = f"{KIND}/wi-1"
ACCESS = BodyAccessContext(principal_id="reader", can_read_body=True)


class _SimulatedCrash(RuntimeError):
    pass


def _projections_dir(instance: PlaybillInstance) -> Path:
    return instance._validated_paths(instance.root, instance.descriptor.storage)["projections"]


def _title_at(instance: PlaybillInstance, *, at: str | None = None) -> list[Any]:
    response = service_playbill_get(
        instance,
        request=GetRequest(ref=WI1, at=at),
        access=ACCESS,
    )
    assert isinstance(response.card, GetSubjectCard)
    return [claim.value for claim in response.card.claims if claim.predicate == "title"]


def _cold_digest(
    instance: PlaybillInstance,
    coordinate: AcceptedProjectionCoordinate,
    work_dir: Path,
) -> str:
    work_dir.mkdir(parents=True, exist_ok=True)
    assembler = ProjectionAssembler(
        instance._ledger,
        accepted=coordinate,
        publication_directory=work_dir,
        bodies=instance.body_store(),
        accepted_coordinates_by_sequence=instance._accepted_coordinates_by_sequence(),
    )
    rebuilt = assembler.assemble(
        assembler.request(output_staging_directory=work_dir / ".stage-cold")
    )
    return rebuilt.logical_digest


def test_multigen_at_isolation_head_retained_and_evicted(tmp_path: Path) -> None:
    """Across 14 generations with default retention=8, head, retained, and evicted reads isolate."""
    instance, _owner = seed_write_surface(tmp_path)
    assert DEFAULT_RETENTION.generations == 8
    assert instance.retention.generations == 8

    directory = _projections_dir(instance)
    coords: list[tuple[str, AcceptedProjectionCoordinate]] = []
    for index in range(14):
        label = f"gen-title-{index:02d}"
        _write(instance, _set(WI1, "title", label))
        coords.append((label, instance.accepted_coordinate()))

    instance.evict_projection_pieces()
    assert list(directory.glob("piece-*.sqlite")) == []
    serving = load_serving_manifest(directory)
    assert isinstance(serving, ServingManifestV2)
    assert serving.database_name == MVCC_DATABASE_FILE
    assert serving.storage_schema_version == PROJECTION_STORAGE_SCHEMA_VERSION

    info = mvcc_retained_info(directory)
    assert info is not None
    retained_oids = {entry["git_oid"] for entry in info["generations"]}
    assert len(retained_oids) == 8

    # Head fast path (WHERE until_gen IS NULL).
    head_label, head_coord = coords[-1]
    assert _title_at(instance) == [head_label]
    with instance.bind_accepted_projection(head_coord) as handle:
        assert isinstance(handle._connection, MVCCReadConnection)
        assert handle._connection.head_fast_path is True
        assert handle.manifest.logical_digest == _cold_digest(
            instance, head_coord, tmp_path / "cold-head"
        )

    # Retained historical coordinates (temporal TEMP VIEW, head_fast_path=False).
    retained_checked = 0
    for idx, (label, coord) in enumerate(coords[:-1]):
        if coord.git_oid not in retained_oids:
            continue
        retained_checked += 1
        assert _title_at(instance, at=coord.git_oid) == [label]
        with instance.bind_accepted_projection(coord) as handle:
            assert isinstance(handle._connection, MVCCReadConnection)
            assert handle._connection.head_fast_path is False
            if retained_checked in (1, 7):
                assert handle.manifest.logical_digest == _cold_digest(
                    instance, coord, tmp_path / f"cold-retained-{idx}"
                )
    assert retained_checked == 7

    # Evicted ancient coordinates rebuild cleanly into ephemeral read-only DBs
    # without mutating projection.sqlite3 or leaving persistent manifests behind.
    db_path = mvcc_database_path(directory)
    st_before = db_path.stat()
    info_before = mvcc_retained_info(directory)
    manifests_before = {p.name for p in directory.glob("projection-*.json")}

    evicted_pairs = [
        (label, coord) for label, coord in coords if coord.git_oid not in retained_oids
    ]
    assert len(evicted_pairs) == 6
    for idx, (label, coord) in enumerate((evicted_pairs[0], evicted_pairs[-1])):
        assert _title_at(instance, at=coord.git_oid) == [label]
        with instance.bind_accepted_projection(coord, allow_historical_build=True) as handle:
            ephemeral_dir = handle.manifest_path.parent
            assert ephemeral_dir.name.startswith(".stage-ephemeral-")
            assert handle.manifest.logical_digest == _cold_digest(
                instance, coord, tmp_path / f"cold-evicted-{idx}"
            )
        instance.clear_ephemeral_projections()
        assert not ephemeral_dir.exists()

    st_after = db_path.stat()
    assert (st_after.st_dev, st_after.st_ino, st_after.st_size) == (
        st_before.st_dev,
        st_before.st_ino,
        st_before.st_size,
    )
    assert mvcc_retained_info(directory) == info_before
    assert {p.name for p in directory.glob("projection-*.json")} == manifests_before
    instance.clear_ephemeral_projections()
    assert list(directory.glob(".stage-ephemeral-*")) == []


def test_in_process_reader_pin_protects_retired_rows_and_reclaims_dict_on_release(
    tmp_path: Path,
) -> None:
    """An open ProjectionHandle pins retired rows and _str_dict refs until closed."""
    instance, _owner = seed_write_surface(tmp_path)
    instance.retention = RetentionSettings(generations=2)
    directory = _projections_dir(instance)
    db_path = mvcc_database_path(directory)

    _write(instance, _set(WI1, "title", "pinned-original-title"))
    pinned_coord = instance.accepted_coordinate()
    pinned_handle = instance.bind_accepted_projection(pinned_coord)
    piece = pinned_handle.manifest.pieces[0]
    assert isinstance(piece, MVCCProjectionPiece)
    pinned_gen = piece.mvcc_gen
    try:
        for i in range(6):
            _write(instance, _set(WI1, "title", f"newer-title-{i}"))
        instance.evict_projection_pieces()

        info = mvcc_retained_info(directory)
        assert info is not None
        assert info["min_retained_gen"] <= pinned_gen
        assert pinned_handle.manifest_path.exists()

        # The pinned handle still reads its exact original claim value.
        rows = pinned_handle._connection.execute(
            "SELECT literal_text FROM claims WHERE predicate = 'project.work_item.title'"
        ).fetchall()
        assert [r[0] for r in rows] == ["pinned-original-title"]

        with sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True) as raw:
            retired_before = raw.execute(
                "SELECT count(*) FROM _mvcc_claims WHERE until_gen IS NOT NULL"
            ).fetchone()[0]
        assert retired_before >= 5
        _gen_cnt_before, dict_before = mvcc_generation_count_and_dict_size(directory)
    finally:
        pinned_handle.close()

    # Once released, eviction removes the manifest, compacts retired rows,
    # and decrements/prunes unreferenced _str_dict entries.
    evicted = instance.evict_projection_pieces()
    assert pinned_handle.manifest_path.name in evicted
    assert not pinned_handle.manifest_path.exists()

    info_after = mvcc_retained_info(directory)
    assert info_after is not None
    assert info_after["min_retained_gen"] > pinned_gen

    with sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True) as raw:
        retired_after = raw.execute(
            "SELECT count(*) FROM _mvcc_claims WHERE until_gen IS NOT NULL"
        ).fetchone()[0]
        zero_refs = raw.execute("SELECT count(*) FROM _str_dict WHERE refs <= 0").fetchone()[0]
    assert retired_after < retired_before
    assert zero_refs == 0
    _gen_cnt_after, dict_after = mvcc_generation_count_and_dict_size(directory)
    assert dict_after <= dict_before


def test_cross_process_flock_pin_protects_generation_until_exit(tmp_path: Path) -> None:
    """A separate process holding shared flock on .mvcc-pin-<gen>.lock blocks eviction."""
    instance, _owner = seed_write_surface(tmp_path)
    instance.retention = RetentionSettings(generations=2)
    directory = _projections_dir(instance)

    _write(instance, _set(WI1, "title", "cross-proc-pinned"))
    pinned_coord = instance.accepted_coordinate()
    with instance.bind_accepted_projection(pinned_coord) as handle:
        manifest_path = handle.manifest_path
        piece = handle.manifest.pieces[0]
        assert isinstance(piece, MVCCProjectionPiece)
        pinned_gen = piece.mvcc_gen

    pin_file = directory / f".mvcc-pin-{pinned_gen}.lock"
    ready_file = tmp_path / "pin-ready"
    script = (
        "import fcntl, os, pathlib, sys, time\n"
        "fd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT, 0o600)\n"
        "fcntl.flock(fd, fcntl.LOCK_SH)\n"
        "pathlib.Path(sys.argv[2]).write_text('ok')\n"
        "while True:\n"
        "    time.sleep(0.1)\n"
    )
    proc = subprocess.Popen([sys.executable, "-c", script, str(pin_file), str(ready_file)])
    try:
        deadline = time.monotonic() + 10.0
        while not ready_file.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert ready_file.exists(), "helper subprocess failed to acquire shared flock"

        for i in range(4):
            _write(instance, _set(WI1, "title", f"after-pin-{i}"))
        instance.evict_projection_pieces()

        assert manifest_path.exists()
        info = mvcc_retained_info(directory)
        assert info is not None
        assert info["min_retained_gen"] <= pinned_gen
        assert _title_at(instance, at=pinned_coord.git_oid) == ["cross-proc-pinned"]
    finally:
        proc.terminate()
        proc.wait(timeout=10)

    # After the external process releases its flock, a reopen + eviction reclaims it.
    reopened = PlaybillInstance.open(instance.root, trust_root=instance.trust_root)
    reopened.retention = RetentionSettings(generations=2)
    reopened.evict_projection_pieces()
    assert not manifest_path.exists()
    info_after = mvcc_retained_info(directory)
    assert info_after is not None
    assert info_after["min_retained_gen"] > pinned_gen


@pytest.mark.parametrize(
    "crash_point",
    ["before:mvcc.commit", "after:mvcc.commit", "before:serving.publication"],
)
def test_mid_commit_wal_rollback_and_crash_recovery(
    tmp_path: Path,
    crash_point: str,
) -> None:
    """Crashes around MVCC WAL commit and serving.json replace preserve old readers and recover."""
    from tests.test_ledger.test_recovery import _prepared

    instance, base, bundle = _prepared(tmp_path)
    directory = _projections_dir(instance)
    publisher = instance.activation_publisher()
    projection = publisher.prebuild(bundle, base=base)
    before_serving = load_serving_manifest(directory)
    assert isinstance(before_serving, ServingManifestV2)
    before_info = mvcc_retained_info(directory)
    assert before_info is not None

    def crash(actual: str) -> None:
        if actual == crash_point:
            raise _SimulatedCrash(actual)

    with pytest.raises(_SimulatedCrash):
        publisher.activate(bundle, projection, base=base, crash_hook=crash)

    # serving.json has not flipped yet, so any reader binding current serving
    # sees exact base without leakage (even when WAL already committed new_gen).
    assert load_serving_manifest(directory) == before_serving
    with bind_current_projection(directory, expected=base) as current_handle:
        assert current_handle.manifest.git_oid == base.git_oid
        if crash_point == "after:mvcc.commit":
            assert isinstance(current_handle._connection, MVCCReadConnection)
            assert current_handle._connection.head_fast_path is False

    if crash_point == "before:mvcc.commit":
        # WAL transaction rolled back atomically: head_gen stayed at base.
        rolled_info = mvcc_retained_info(directory)
        assert rolled_info is not None
        assert rolled_info["head_gen"] == before_info["head_gen"]

    # Reopen heals forward cleanly to the accepted Git commit with zero orphans.
    reopened = PlaybillInstance.open(instance.root, trust_root=instance.trust_root)
    assert reopened.accepted_coordinate().git_oid == bundle.oid
    assert detect_projection_orphans(directory) == ()
    assert list(directory.glob("piece-*.sqlite")) == []
    assert isinstance(load_serving_manifest(directory), ServingManifestV2)
    with reopened.bind_accepted_projection(reopened.accepted_coordinate()) as handle:
        assert handle.manifest.git_oid == bundle.oid
        assert handle.manifest.logical_digest == _cold_digest(
            reopened, reopened.accepted_coordinate(), tmp_path / "cold-verify"
        )


def test_lost_cas_does_not_mutate_mvcc_database(tmp_path: Path) -> None:
    """A losing concurrent prebuild/activate removes only its stage and keeps MVCC DB clean."""
    from cruxible_core.proposals.settlement import ChangeActorBinding, prepare_generation
    from tests.test_ledger.test_recovery import _candidate, _instance, _sign

    instance, _owner, reviewer = _instance(tmp_path)
    directory = _projections_dir(instance)
    base, winner_tree, winner_candidate = _candidate(instance, title="Winner")
    _same, loser_tree, loser_candidate = _candidate(instance, title="Loser")

    def make_bundle(tree: Any, candidate: Any) -> Any:
        approvals = (_sign(reviewer, candidate.candidate_digest, base.semantic_root),)
        return prepare_generation(
            instance._ledger,
            base=base,
            candidate_tree=tree,
            candidate=candidate,
            approval_submissions=approvals,
            bodies=instance.body_store(),
            actor_binding=ChangeActorBinding(actor_id="owner"),
            proposal_actor_id="owner",
            sequence=len(instance.accepted_history()),
        )

    winner = make_bundle(winner_tree, winner_candidate)
    loser = make_bundle(loser_tree, loser_candidate)

    publisher = instance.activation_publisher()
    winner_proj = publisher.prebuild(winner, base=base)
    loser_proj = publisher.prebuild(loser, base=base)
    assert publisher.activate(winner, winner_proj, base=base).status == "accepted"
    info_after_winner = mvcc_retained_info(directory)

    assert publisher.activate(loser, loser_proj, base=base).status == "lost_cas"
    assert not Path(loser_proj.manifest_path).exists()
    assert list(directory.glob(".stage-mvcc-*")) == []
    assert mvcc_retained_info(directory) == info_after_winner
    assert detect_projection_orphans(directory) == ()


def test_legacy_v1_directory_and_corrupt_mvcc_db_auto_rebuild(tmp_path: Path) -> None:
    """Both a legacy v1 (schema 43 + piece-*.sqlite) dir and a truncated DB rebuild cleanly."""
    instance, _owner = seed_write_surface(tmp_path)
    _write(instance, _set(WI1, "title", "survives-upgrade"))
    head = instance.accepted_coordinate()
    directory = _projections_dir(instance)

    # 1. Construct a legacy v1 projection directory (schema 43, piece-*.sqlite, serving v1).
    legacy_dir = tmp_path / "legacy-build"
    legacy_dir.mkdir()
    assembler = ProjectionAssembler(
        instance._ledger,
        accepted=head,
        publication_directory=legacy_dir,
        bodies=instance.body_store(),
        accepted_coordinates_by_sequence=instance._accepted_coordinates_by_sequence(),
    )
    built = assembler.assemble(
        assembler.request(output_staging_directory=legacy_dir / ".stage-legacy")
    )
    for item in list(directory.iterdir()):
        if item.is_file() and (
            item.name.startswith("projection")
            or item.name == SERVING_MANIFEST_FILE
            or item.name.startswith(".mvcc-pin-")
        ):
            item.unlink()
    import hashlib

    legacy_piece_bytes = b"legacy-v1-piece-payload"
    legacy_piece_name = f"piece-{'a' * 64}-0000.sqlite"
    (directory / legacy_piece_name).write_bytes(legacy_piece_bytes)
    raw_manifest = json.loads(Path(built.manifest_path).read_bytes())
    raw_manifest["storage_schema_version"] = 43
    raw_manifest["pieces"] = [
        {
            "ordinal": 0,
            "name": legacy_piece_name,
            "format": "sqlite-v3",
            "byte_length": len(legacy_piece_bytes),
            "physical_digest": "sha256:" + hashlib.sha256(legacy_piece_bytes).hexdigest(),
        }
    ]
    legacy_manifest_name = Path(built.manifest_path).name
    legacy_manifest_bytes = json.dumps(raw_manifest, sort_keys=True, separators=(",", ":")).encode()
    (directory / legacy_manifest_name).write_bytes(legacy_manifest_bytes)

    v1_serving_payload = {
        "tag": "playbill-serving-manifest-v1",
        "instance_id": head.instance_id,
        "git_object_format": head.git_object_format,
        "git_oid": head.git_oid,
        "semantic_root": head.semantic_root,
        "generation_root": head.generation_root,
        "compiler_digest": head.compiler.rule_digest,
        "schema_version": head.compiler.schema_version,
        "projection_manifest_name": legacy_manifest_name,
        "projection_manifest_digest": "sha256:" + hashlib.sha256(legacy_manifest_bytes).hexdigest(),
        "logical_digest": built.logical_digest,
    }
    (directory / SERVING_MANIFEST_FILE).write_bytes(
        json.dumps(v1_serving_payload, sort_keys=True, separators=(",", ":")).encode() + b"\n"
    )
    assert not mvcc_database_path(directory).exists()

    upgraded = PlaybillInstance.open(instance.root, trust_root=instance.trust_root)
    assert upgraded.accepted_coordinate() == head
    assert mvcc_database_path(directory).is_file()
    assert list(directory.glob("piece-*.sqlite")) == []
    assert isinstance(load_serving_manifest(directory), ServingManifestV2)
    assert detect_projection_orphans(directory) == ()
    assert _title_at(upgraded) == ["survives-upgrade"]

    # 2. Truncate/corrupt projection.sqlite3 and verify clean recovery on open.
    db_path = mvcc_database_path(directory)
    db_path.chmod(0o600)
    db_path.write_bytes(b"not a valid sqlite database header!")
    for suffix in ("-wal", "-shm"):
        Path(f"{db_path}{suffix}").unlink(missing_ok=True)

    healed = PlaybillInstance.open(instance.root, trust_root=instance.trust_root)
    assert healed.accepted_coordinate() == head
    assert mvcc_database_path(directory).is_file()
    assert list(directory.glob("piece-*.sqlite")) == []
    assert isinstance(load_serving_manifest(directory), ServingManifestV2)
    assert detect_projection_orphans(directory) == ()
    assert _title_at(healed) == ["survives-upgrade"]
    reloaded_manifest = load_projection_manifest(
        directory / load_serving_manifest(directory).projection_manifest_name
    )
    assert isinstance(reloaded_manifest, ProjectionManifest)
    assert reloaded_manifest.logical_digest == built.logical_digest


def test_mvcc_disk_size_and_explain_query_plan_across_8_gens_325_claims(tmp_path: Path) -> None:
    """325+ claims across 8 retained generations stay O(N + G * delta) with indexed seeks."""
    instance, _owner = seed_write_surface(tmp_path)
    assert instance.retention.generations == 8

    # Seed 82 work_item subjects x 4 claims (slug + status + priority + title) = 328 claims.
    subject_ids = [f"item-{i:03d}" for i in range(82)]
    initial_changes: list[dict[str, Any]] = []
    for i, sid in enumerate(subject_ids):
        ref = f"{KIND}/{sid}"
        initial_changes.append(_set(ref, "status", "ready" if i % 2 == 0 else "blocked"))
        initial_changes.append(_set(ref, "priority", f"p{i % 4}", role="observation"))
        initial_changes.append(_set(ref, "title", f"Work item {i:03d} initial title"))
    _write(instance, *initial_changes)

    # Advance 7 more generations with 15 claim updates per generation -> 8 full retained gens.
    historical_coord: AcceptedProjectionCoordinate | None = None
    for g in range(1, 8):
        churn = [
            _set(
                f"{KIND}/{subject_ids[(g * 15 + k) % len(subject_ids)]}",
                "title",
                f"Work item churn gen-{g} slot-{k}",
            )
            for k in range(15)
        ]
        _write(instance, *churn)
        if g == 2:
            historical_coord = instance.accepted_coordinate()
    assert historical_coord is not None

    instance.evict_projection_pieces()
    directory = _projections_dir(instance)
    compact_mvcc_retired_rows(directory)
    assert list(directory.glob("piece-*.sqlite")) == []

    db_path = mvcc_database_path(directory)
    mvcc_bytes = sum(
        p.stat().st_size
        for p in (db_path, Path(f"{db_path}-wal"), Path(f"{db_path}-shm"))
        if p.is_file()
    )

    # Verify SQLite PRAGMAs on projection.sqlite3.
    with sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True) as raw:
        assert raw.execute("PRAGMA application_id").fetchone()[0] == MVCC_APPLICATION_ID
        assert raw.execute("PRAGMA auto_vacuum").fetchone()[0] == 2  # INCREMENTAL
        assert raw.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        live_claims = raw.execute(
            "SELECT count(*) FROM _mvcc_claims WHERE until_gen IS NULL"
        ).fetchone()[0]
        assert live_claims >= 325

    info = mvcc_retained_info(directory)
    assert info is not None
    assert len(info["generations"]) == 8

    # Build one standalone cold sqlite-v3 piece at head for direct size comparison.
    cold_dir = tmp_path / "cold-size-baseline"
    cold_dir.mkdir()
    head = instance.accepted_coordinate()
    assembler = ProjectionAssembler(
        instance._ledger,
        accepted=head,
        publication_directory=cold_dir,
        bodies=instance.body_store(),
        accepted_coordinates_by_sequence=instance._accepted_coordinates_by_sequence(),
    )
    rebuilt = assembler.assemble(
        assembler.request(output_staging_directory=cold_dir / ".stage-cold")
    )
    single_piece_bytes = (cold_dir / rebuilt.manifest.pieces[0].name).stat().st_size
    v1_8gen_bytes = single_piece_bytes * 8
    assert mvcc_bytes < v1_8gen_bytes / 6.0, (
        f"MVCC 8-gen DB ({mvcc_bytes} B) should be >6x smaller than 8x piece ({v1_8gen_bytes} B)"
    )
    assert mvcc_bytes < single_piece_bytes * 1.5, (
        f"MVCC 8-gen DB ({mvcc_bytes} B) should stay near 1x piece ({single_piece_bytes} B)"
    )

    # Verify EXPLAIN QUERY PLAN uses indexed SEARCH seeks (zero full-table SCANs).
    head_queries: list[tuple[str, str, tuple[Any, ...], str]] = [
        (
            "claims_by_identity",
            "SELECT * FROM claims WHERE identity = ?",
            ("Claim:missing",),
            "_mvcc_claims_live",
        ),
        (
            "claims_by_digest",
            "SELECT identity FROM claims WHERE artifact_digest = ?",
            ("sha256:" + "0" * 64,),
            "_mvcc_claims_by_digest",
        ),
        (
            "claims_by_subject_predicate",
            "SELECT identity FROM claims WHERE subject_path = ? AND predicate = ?",
            (f"subjects/{KIND}/item-000.json", f"{KIND}.title"),
            "_mvcc_claims_by_subject_predicate",
        ),
        (
            "claims_by_predicate_in",
            "SELECT path FROM claims WHERE predicate IN (?, ?) AND lifecycle = 'live'",
            (f"{KIND}.title", f"{KIND}.status"),
            "_mvcc_claims_by_predicate",
        ),
        (
            "claims_by_literal_text",
            "SELECT subject_path FROM claims "
            "WHERE predicate = ? AND literal_type = ? AND literal_text = ? AND lifecycle = 'live'",
            (f"{KIND}.status", "string", "ready"),
            "_mvcc_claims_by_literal_text",
        ),
        (
            "claims_by_literal_integer",
            "SELECT subject_path FROM claims "
            "WHERE predicate = ? AND literal_type = ? AND literal_integer_text = ? "
            "AND lifecycle = 'live'",
            (f"{KIND}.measured", "integer", "42"),
            "_mvcc_claims_by_literal_integer",
        ),
        (
            "claims_by_literal_boolean",
            "SELECT subject_path FROM claims "
            "WHERE predicate = ? AND literal_type = ? AND literal_boolean = ? "
            "AND lifecycle = 'live'",
            (f"{KIND}.flag", "boolean", 1),
            "_mvcc_claims_by_literal_boolean",
        ),
        (
            "claims_by_object_subject",
            "SELECT identity FROM claims WHERE object_kind = 'subject' AND object_path = ?",
            (f"subjects/{KIND}/item-000.json",),
            "_mvcc_claims_by_object_subject",
        ),
        (
            "claims_first_envelope",
            "SELECT identity, artifact_digest FROM claims "
            "ORDER BY artifact_digest, identity LIMIT 1",
            (),
            "_mvcc_claims_by_digest",
        ),
        (
            "pins_by_source",
            "SELECT target_identity FROM pins WHERE source_identity = ? AND edge_kind = ?",
            ("Claim:x", "required_pin"),
            "PRIMARY KEY",
        ),
        (
            "pins_by_target",
            "SELECT source_identity FROM pins WHERE target_identity = ?",
            (f"Subject:{KIND}/item-000",),
            "_mvcc_pins_by_target",
        ),
        (
            "pins_by_target_digest",
            "SELECT source_identity FROM pins WHERE target_digest = ?",
            ("sha256:" + "0" * 64,),
            "_mvcc_pins_by_target_digest",
        ),
        (
            "captures_by_logical_source",
            "SELECT capture_digest FROM captures WHERE logical_source_id = ?",
            ("src:0",),
            "_mvcc_captures_by_logical_source",
        ),
        (
            "captures_by_commitment",
            "SELECT capture_digest FROM captures WHERE evidence_commitment_digest = ?",
            ("sha256:" + "0" * 64,),
            "_mvcc_captures_by_commitment",
        ),
        (
            "citation_uses_by_capture",
            "SELECT owner_key FROM citation_uses WHERE capture_digest = ?",
            ("sha256:" + "0" * 64,),
            "_mvcc_citations_by_capture",
        ),
        (
            "source_claim_uses_join",
            "SELECT u.owner_key FROM captures c "
            "JOIN citation_uses u ON u.capture_digest = c.capture_digest "
            "WHERE c.logical_source_id = ?",
            ("src:0",),
            "_mvcc_citations_by_capture",
        ),
        (
            "citation_group_conflict",
            "SELECT m2.claim_identity FROM citation_group_members m1 "
            "JOIN citation_group_members m2 "
            "ON m2.group_kind = m1.group_kind AND m2.group_key = m1.group_key "
            "WHERE m1.claim_identity = ?",
            ("Claim:x",),
            "_mvcc_citation_groups_by_use",
        ),
        (
            "subjects_by_kind_lifecycle_path",
            "SELECT path FROM subjects WHERE subject_kind = ? AND lifecycle = 'live' ORDER BY path",
            (KIND,),
            "_mvcc_subjects_by_kind_lifecycle_path",
        ),
        (
            "backlinks_by_claim_subject",
            "SELECT source_identity FROM backlinks WHERE claim_subject = ?",
            (f"subjects/{KIND}/item-000.json",),
            "_mvcc_backlinks_by_claim_subject",
        ),
        (
            "backlinks_by_section",
            "SELECT source_identity FROM backlinks WHERE source_id = ? AND section = ?",
            ("doc:1", "sec-1"),
            "_mvcc_backlinks_by_section",
        ),
        (
            "backlinks_by_source",
            "SELECT target FROM backlinks WHERE source_identity = ?",
            ("Claim:x",),
            "_mvcc_backlinks_by_source",
        ),
    ]

    with instance.bind_accepted_projection(head) as handle:
        for label, sql, params, expected_idx in head_queries:
            details = [
                str(r[3])
                for r in handle._connection.execute(f"EXPLAIN QUERY PLAN {sql}", params).fetchall()
            ]
            joined = " | ".join(details)
            assert expected_idx in joined, f"{label}: expected {expected_idx} in {joined}"
            if label == "claims_first_envelope":
                assert "TEMP B-TREE" not in joined, f"{label}: unexpected temp sort in {joined}"
            else:
                assert not any(
                    d.startswith("SCAN _mvcc_") or d.startswith("SCAN _str_dict") for d in details
                ), f"{label}: accidental full-table SCAN in {joined}"

    # Historical temporal view PK seek.
    with instance.bind_accepted_projection(historical_coord) as hist_handle:
        assert isinstance(hist_handle._connection, MVCCReadConnection)
        assert hist_handle._connection.head_fast_path is False
        hist_details = [
            str(r[3])
            for r in hist_handle._connection.execute(
                "EXPLAIN QUERY PLAN SELECT * FROM claims WHERE identity = ?",
                ("Claim:missing",),
            ).fetchall()
        ]
        hist_joined = " | ".join(hist_details)
        assert "SEARCH" in hist_joined and not any(
            d.startswith("SCAN _mvcc_") for d in hist_details
        ), f"historical PK seek failed: {hist_joined}"

    # Eviction partial retired index seek.
    with sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True) as raw:
        for table in ("claims", "pins", "subjects", "members", "citation_uses"):
            evict_details = [
                str(r[3])
                for r in raw.execute(
                    f"EXPLAIN QUERY PLAN SELECT 1 FROM _mvcc_{table} "
                    "WHERE until_gen IS NOT NULL AND until_gen <= ?",
                    (1,),
                ).fetchall()
            ]
            joined = " | ".join(evict_details)
            assert f"_mvcc_{table}_retired" in joined, (
                f"eviction on {table} did not use partial retired index: {joined}"
            )
