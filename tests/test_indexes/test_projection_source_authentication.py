"""Accepted Git authenticates the complete static selection, not a rewritten manifest."""

import json
import os
import sqlite3
from pathlib import Path

import pytest

from cruxible_client.contracts.errors import ProjectionIntegrityError
from cruxible_client.contracts.subjects import render_subject
from cruxible_core.compiler.assembler import ProjectionAssembler
from cruxible_core.compiler.compiler import CURRENT_COMPILER
from cruxible_core.indexes import mvcc as mvcc_module
from cruxible_core.indexes import sqlite as storage
from cruxible_core.indexes.projection import render_projection_manifest
from tests.core_support._projection_support import MemoryLedger, accepted_coordinate
from tests.test_claims.test_incremental_closure import _path, _pin_to, _subject


def _tree():
    anchor = _subject("anchor")
    return {
        _path("anchor"): render_subject(anchor),
        _path("dependent"): render_subject(_subject("dependent", pins=(_pin_to(anchor),))),
        _path("unrelated"): render_subject(_subject("unrelated")),
    }


def _publication(tmp_path):
    repository = MemoryLedger(
        tmp_path / "repository", {**_tree(), "cards/documents/review.md": b"review card"}
    )
    coordinate = accepted_coordinate(repository).model_copy(update={"compiler": CURRENT_COMPILER})
    directory = tmp_path / "projection"
    directory.mkdir()
    assembler = ProjectionAssembler(
        repository, accepted=coordinate, publication_directory=directory
    )
    result = assembler.assemble(
        assembler.request(output_staging_directory=directory / ".stage-source")
    )
    return repository, coordinate, result


@pytest.mark.parametrize(
    "mutation",
    [
        "DELETE FROM _mvcc_pins",
        "INSERT INTO _mvcc_claim_type_names VALUES "
        "(0,NULL,'ClaimType:forged','subject_kind','forged','forged','degrof')",
        "UPDATE _mvcc_subjects SET revision=100",
        "DELETE FROM _mvcc_subjects WHERE identity='Subject:test/dependent'",
        "UPDATE _mvcc_members SET byte_length=byte_length+1",
        "INSERT INTO _mvcc_vocabulary_terms VALUES "
        "(0,NULL,'Claim:forged','subjects/test/anchor.json','alias','forged','forged')",
        "UPDATE generations SET file_count=0, byte_total=0 WHERE mvcc_gen=0",
    ],
)
def test_self_consistent_forged_rows_and_manifest_refuse_source_authentication(tmp_path, mutation):
    repository, coordinate, result = _publication(tmp_path)
    manifest_path = Path(result.manifest_path)
    db_path = manifest_path.parent / result.manifest.pieces[0].name
    mvcc_gen = result.manifest.pieces[0].mvcc_gen
    os.chmod(db_path, 0o600)
    with sqlite3.connect(db_path) as connection:
        if mutation.startswith("DELETE FROM _mvcc_subjects"):
            connection.execute("DELETE FROM _mvcc_subjects WHERE path LIKE '%dependent.json'")
        else:
            connection.execute(mutation)
        # Self-consistent: recompute logical accumulators, counts, and generation digest.
        mvcc_module._install_temp_views(connection, mvcc_gen=mvcc_gen, head_fast_path=True)
        sums = mvcc_module.compute_mvcc_table_sums(connection)
        mvcc_module.write_mvcc_accumulators(connection, sums)
        counts = mvcc_module._row_counts_from_mvcc_sums(sums)
        new_digest = mvcc_module.mvcc_logical_digest_from_sums(sums).tagged
        connection.execute(
            "UPDATE generations SET logical_digest=?, row_counts_json=? WHERE mvcc_gen=?",
            (new_digest, json.dumps(counts, sort_keys=True, separators=(",", ":")), mvcc_gen),
        )
        connection.commit()
    manifest = result.manifest.model_copy(
        update={
            "row_counts": counts,
            "logical_digest": new_digest,
        }
    )
    os.chmod(manifest_path, 0o600)
    manifest_path.write_bytes(render_projection_manifest(manifest))
    os.chmod(manifest_path, 0o400)
    storage.reset_projection_verification_memo()
    with storage.bind_projection(manifest_path, expected=coordinate) as projection:
        with pytest.raises(ProjectionIntegrityError, match="differ from accepted source"):
            projection.require_source_authentication(repository=repository)


def test_full_build_is_ready_and_unknown_persisted_piece_authenticates_once(tmp_path, monkeypatch):
    repository, coordinate, result = _publication(tmp_path)
    manifest = Path(result.manifest_path)
    repository.list_calls = repository.read_calls = 0
    with storage.bind_projection(manifest, expected=coordinate) as projection:
        projection.require_source_authentication(repository=repository)
    assert repository.list_calls == repository.read_calls == 0
    # Process restart loses the bounded verified-piece memo; the build's
    # persisted authentication record still covers this exact piece.
    storage.reset_projection_verification_memo()
    with storage.bind_projection(manifest, expected=coordinate) as projection:
        projection.require_source_authentication(repository=repository)
    assert repository.list_calls == repository.read_calls == 0
    # A piece no record covers authenticates once.
    (manifest.parent / storage.SOURCE_AUTHENTICATION_STAMPS).unlink()
    storage.reset_projection_verification_memo()  # a process that finds no record
    with storage.bind_projection(manifest, expected=coordinate) as projection:
        projection.require_source_authentication(repository=repository)
    assert repository.list_calls == 1
    # A legacy mvcc:v2 stamp without tree_inventory is invalidated and triggers
    # full re-authentication once, upgrading the persisted stamp to v3.
    piece = result.manifest.pieces[0]
    legacy_stamp = storage._authentication_stamp(coordinate, result.manifest)
    legacy_stamp.pop("tree_inventory", None)
    legacy_stamp["physical_digest"] = (
        f"mvcc:v2:gen={piece.mvcc_gen}:{result.manifest.logical_digest}"
    )
    (manifest.parent / storage.SOURCE_AUTHENTICATION_STAMPS).write_text(json.dumps([legacy_stamp]))
    repository.list_calls = repository.read_calls = 0
    storage.reset_projection_verification_memo()
    with storage.bind_projection(manifest, expected=coordinate) as projection:
        projection.require_source_authentication(repository=repository)
    assert repository.list_calls == 1
    upgraded = json.loads((manifest.parent / storage.SOURCE_AUTHENTICATION_STAMPS).read_text())
    assert any(
        str(item.get("physical_digest", "")).startswith("mvcc:v3:")
        and isinstance(item.get("tree_inventory"), list)
        for item in upgraded
    )
    assert repository.read_calls == 1  # One bulk source read covers the complete inventory.
    repository.list_calls = repository.read_calls = 0
    with storage.bind_projection(manifest, expected=coordinate) as projection:
        projection.attach_sources(repository, bodies=None, history=None)
        projection.require_source_authentication(repository=repository)
    assert repository.list_calls == repository.read_calls == 0
    with pytest.raises(ProjectionIntegrityError, match="bound typed projection"):
        projection.require_source_authentication(repository=repository)


def test_bound_file_identity_change_invalidates_source_authentication(tmp_path):
    repository, coordinate, result = _publication(tmp_path)
    with storage.bind_projection(Path(result.manifest_path), expected=coordinate) as projection:
        projection.require_source_authentication(repository=repository)
        st = projection.index_path.stat()
        os.utime(projection.index_path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
        with pytest.raises(ProjectionIntegrityError, match="file identity changed"):
            projection.require_source_authentication(repository=repository)


def test_cold_binder_exports_only_the_opened_snapshot(tmp_path, monkeypatch):
    _repository, coordinate, result = _publication(tmp_path)
    manifest = Path(result.manifest_path)
    storage.reset_projection_verification_memo()
    connect = sqlite3.connect
    opens = []

    def record_open(database, *args, **kwargs):
        opens.append(str(database))
        return connect(database, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(sqlite3, "connect", record_open)
        with storage.bind_projection(manifest, expected=coordinate) as projection:
            assert (
                storage.projection_logical_digest(projection._connection).tagged
                == result.logical_digest
            )
    assert len([path for path in opens if path != ":memory:"]) == 1


def test_cold_logical_scan_does_not_hold_namespace_acquisition_guard(tmp_path, monkeypatch):
    _repository, coordinate, result = _publication(tmp_path)
    manifest = Path(result.manifest_path)
    storage.reset_projection_verification_memo()
    compute_sums = mvcc_module.compute_mvcc_table_sums

    def concurrent_unrelated_entry(connection, **kwargs):
        # Cold export can be long. An unrelated entry in an ancestor directory
        # after acquisition must not invalidate the already acquired snapshot.
        (tmp_path / "unrelated-entry").write_bytes(b"unrelated")
        return compute_sums(connection, **kwargs)

    monkeypatch.setattr(mvcc_module, "compute_mvcc_table_sums", concurrent_unrelated_entry)
    with storage.bind_projection(manifest, expected=coordinate) as projection:
        assert projection._connection.execute("SELECT COUNT(*) FROM pins").fetchone()[0] == 1


def test_idempotent_mvcc_commit_refuses_corrupted_inventory_and_never_blesses_db_totals(
    tmp_path,
):
    repository, coordinate, result = _publication(tmp_path)
    directory = Path(result.manifest_path).parent
    piece = result.manifest.pieces[0]
    db_path = mvcc_module.mvcc_database_path(directory)
    with sqlite3.connect(db_path) as conn:
        row = conn.execute(
            "SELECT sequence, assembler_implementation, contract_version, file_count, byte_total "
            "FROM main.generations WHERE mvcc_gen = ?",
            (piece.mvcc_gen,),
        ).fetchone()
        assert row is not None
        seq, assembler_impl, contract_ver, true_files, true_bytes = row
        conn.execute(
            "UPDATE main.generations SET byte_total = byte_total + 17 WHERE mvcc_gen = ?",
            (piece.mvcc_gen,),
        )
        conn.commit()

    # 1. Idempotent commit retry with the authoritative delta must reject corrupted DB inventory.
    delta = mvcc_module.StagedMVCCDelta(
        base_gen=None,
        new_gen=piece.mvcc_gen,
        sequence=int(seq),
        instance_id=coordinate.instance_id,
        git_object_format=coordinate.git_object_format,
        git_oid=coordinate.git_oid,
        semantic_root=coordinate.semantic_root,
        generation_root=coordinate.generation_root,
        compiler_digest=coordinate.compiler.rule_digest,
        schema_version=coordinate.compiler.schema_version,
        assembler_implementation=str(assembler_impl),
        contract_version=int(contract_ver),
        file_count=int(true_files),
        byte_total=int(true_bytes),
        logical_digest=result.manifest.logical_digest,
        row_counts=result.manifest.row_counts,
        deleted_pks={},
        inserted_rows={},
        updated_sums={},
        full_reset=False,
    )
    with pytest.raises(ProjectionIntegrityError, match="inventory conflict"):
        mvcc_module.commit_mvcc_delta(directory, delta)

    # 2. record_source_built_mvcc records the explicit trusted inventory rather than the DB's.
    stamp = storage.record_source_built_mvcc(
        directory,
        accepted=coordinate,
        manifest=result.manifest,
        inventory=(int(true_files), int(true_bytes)),
    )
    assert stamp["tree_inventory"] == [int(true_files), int(true_bytes)]
    assert f":files={true_files}:bytes={true_bytes}" in str(stamp["physical_digest"])
    storage.reset_projection_verification_memo()
    with storage.bind_projection(Path(result.manifest_path), expected=coordinate) as projection:
        with pytest.raises(ProjectionIntegrityError, match="tree_inventory"):
            projection.require_source_authentication(repository=repository)
