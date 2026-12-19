"""Obsolete derived schemas refuse live binding and auto-rebuild cleanly on open/start.

Both coordinates belong to the current compiler. Earlier accepted compiler
formats require reseeding, so an old signed instance is not a cache fixture.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from cruxible_client.contracts.artifacts import ArtifactIdentity
from cruxible_client.contracts.canonical import canonical_bytes
from cruxible_client.contracts.subjects import SubjectShell, render_subject, subject_path
from cruxible_core.indexes.history.history_index import detached_history_reads
from cruxible_core.indexes.mvcc import close_idle_mvcc_connections, mvcc_database_path
from cruxible_core.indexes.projection import PROJECTION_STORAGE_SCHEMA_VERSION
from cruxible_core.indexes.proposal_review import (
    REVIEW_PROJECTION_VERSION,
    cached_review_candidates,
    initialize_review_projection,
    prune_review_projection,
)
from cruxible_core.indexes.serving import (
    SERVING_MANIFEST_FILE,
    ServingManifestV2,
    load_serving_manifest,
)
from cruxible_core.indexes.sqlite import (
    SOURCE_AUTHENTICATION_STAMPS,
    ProjectionIntegrityError,
    bind_projection,
    detect_projection_orphans,
    reset_projection_verification_memo,
)
from cruxible_core.ledger.checkpoints import reset_trusted_checkpoints
from cruxible_core.runtime.instance import PlaybillInstance
from cruxible_core.storage.preview_fence import PreviewWriteRefused, previewing

# Counts projections and Documents from genesis: no base kit add.
from tests.core_support._support import initialize_without_base_kit as initialize_local
from tests.support.store_snapshot import assert_writes_nothing
from tests.test_indexes.test_resolution_contracts import _accept_tree


def _manifests(root: Path) -> dict[str, int]:
    return {
        path.name: json.loads(path.read_bytes())["storage_schema_version"]
        for path in (root / "projections").glob("projection-*.json")
    }


def _write_serving_bytes(directory: Path, payload: bytes) -> Path:
    path = directory / SERVING_MANIFEST_FILE
    if path.exists() or path.is_symlink():
        path.unlink()
    path.write_bytes(payload)
    path.chmod(0o400)
    return path


def _historical_manifest_name(raw_manifest: dict[str, Any]) -> str:
    digest = hashlib.sha256(canonical_bytes(raw_manifest)).hexdigest()
    return f"projection-{digest}.json"


def _downgrade_mvcc_derived_caches(directory: Path, *, prior_version: int) -> dict[str, Any]:
    """Rewrite every derived file under ``projections/`` to ``prior_version``.

    Regenerates historical manifest filenames (matching real schema-version bumps)
    and injects both obsolete and malformed-float authentication stamps. Leaves
    authoritative Git ledger, CAS, and trust state completely untouched.
    """
    close_idle_mvcc_connections(directory)
    serving_raw = json.loads((directory / SERVING_MANIFEST_FILE).read_bytes())
    head_manifest_name = serving_raw["projection_manifest_name"]
    new_head_manifest_name: str | None = None
    new_head_manifest_digest: str | None = None

    for manifest_path in sorted(directory.glob("projection-*.json")):
        raw = json.loads(manifest_path.read_bytes())
        raw["storage_schema_version"] = prior_version
        rendered = canonical_bytes(raw) + b"\n"
        historical_name = _historical_manifest_name(raw)
        historical_path = directory / historical_name
        manifest_path.chmod(0o600)
        manifest_path.unlink()
        historical_path.write_bytes(rendered)
        if manifest_path.name == head_manifest_name:
            new_head_manifest_name = historical_name
            new_head_manifest_digest = "sha256:" + hashlib.sha256(rendered).hexdigest()

    assert new_head_manifest_name is not None
    assert new_head_manifest_digest is not None
    assert new_head_manifest_name != head_manifest_name

    db_path = mvcc_database_path(directory)
    db_path.chmod(0o600)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(f"PRAGMA user_version = {prior_version}")
        conn.execute(
            "UPDATE mvcc_state SET storage_schema_version = ? WHERE singleton = 1",
            (prior_version,),
        )
        conn.execute(
            "UPDATE generations SET storage_schema_version = ?",
            (prior_version,),
        )
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()

    stamps_path = directory / SOURCE_AUTHENTICATION_STAMPS
    stamps: list[dict[str, Any]] = []
    if stamps_path.exists():
        loaded = json.loads(stamps_path.read_bytes())
        if isinstance(loaded, list):
            for stamp in loaded:
                if isinstance(stamp, dict):
                    stamp["storage_schema_version"] = prior_version
                    stamps.append(stamp)
    # Include a parseable-JSON malformed float stamp to verify rebuild discards it
    # cleanly rather than failing with CanonicalEncodingError during stamp merge.
    stamps.append(
        {
            "authenticator": "playbill-typed-source-authentication-v1",
            "storage_schema_version": float(prior_version),
            "bad_float": 1.5,
        }
    )
    if stamps_path.exists():
        stamps_path.chmod(0o600)
    stamps_path.write_bytes(json.dumps(stamps).encode("utf-8") + b"\n")

    serving_raw["storage_schema_version"] = prior_version
    serving_raw["projection_manifest_name"] = new_head_manifest_name
    serving_raw["projection_manifest_digest"] = new_head_manifest_digest
    _write_serving_bytes(directory, canonical_bytes(serving_raw) + b"\n")
    return serving_raw


def test_an_obsolete_derived_schema_refuses_and_current_coordinates_rebuild(tmp_path: Path) -> None:
    current = PROJECTION_STORAGE_SCHEMA_VERSION
    instance, owner = initialize_local(tmp_path)
    genesis = instance.accepted_coordinate()
    tree = instance.tree_at(genesis.git_oid)
    subject = SubjectShell(
        identity=ArtifactIdentity(kind="Subject", name="cache.test/one"),
        subject_kind="cache.test",
        subject_id="one",
    )
    tree[subject_path("cache.test", "one")] = render_subject(subject)
    _accept_tree(
        instance, owner, tree, timestamp="2026-08-28T15:01:00.000000Z", proposal_name="cache-head"
    )
    head = instance.accepted_coordinate()
    assert head != genesis and head.compiler == genesis.compiler
    root = instance.root
    directory = root / "projections"
    stale = {}
    retained = _manifests(root)
    assert len(retained) == 2 and set(retained.values()) == {current}
    for label, coordinate in (("genesis", genesis), ("head", head)):
        manifest = next(
            path
            for path in directory.glob("projection-*.json")
            if json.loads(path.read_bytes())["git_oid"] == coordinate.git_oid
        )
        data = json.loads(manifest.read_bytes())
        # Damage only disposable cache metadata. No ledger/compiler/receipt bytes
        # are changed or reinterpreted under a historical schema.
        data["storage_schema_version"] = current - 1
        obsolete = directory / f"projection-obsolete-{label}.json"
        obsolete.write_text(json.dumps(data))
        stale[obsolete] = obsolete.read_bytes()
        with pytest.raises(ProjectionIntegrityError, match="malformed"):
            bind_projection(obsolete, expected=coordinate)
        manifest.unlink()  # Explicit cache repair: remove the missing-current pointer target.

    reopened = PlaybillInstance.open(root, trust_root=instance.trust_root)
    assert reopened.accepted_coordinate() == head
    with reopened.bind_accepted_projection(head) as projection:
        assert projection.typed.connection.execute("SELECT count(*) FROM subject_keys").fetchone()
        assert (
            projection.typed.envelope(subject.identity.qualified).identity
            == subject.identity.qualified
        )
    with reopened.bind_accepted_projection(genesis, allow_historical_build=True) as projection:
        assert projection.manifest.storage_schema_version == current
        tables = {
            str(row[0])
            for row in projection.typed.connection.execute(
                "SELECT name FROM sqlite_master WHERE type IN ('table','index')"
            )
        }
        assert {
            "_mvcc_subject_keys",
            "_mvcc_subject_keys_by_key",
            "_mvcc_claims_by_predicate",
        } <= tables
        assert projection.typed.envelope(subject.identity.qualified) is None
    rebuilt = _manifests(root)
    # Under MVCC, head persists in projection.sqlite3 while evicted historical
    # coordinates rebuild into ephemeral read-only DBs cleaned up on close.
    assert sorted(version for version in rebuilt.values() if version == current) == [current]
    assert any(name in rebuilt for name in retained)
    for path, original in stale.items():
        if path.exists():
            assert path.read_bytes() == original
    assert reopened.accepted_coordinate() == head


def test_physical_v51_to_v52_projection_rebuild_serves_new_indexes(tmp_path: Path) -> None:
    """An actual on-disk v51 SQLite projection automatically rebuilds cleanly to v52."""
    from cruxible_client.contracts.write import WriteRequest
    from cruxible_core.service.authoring.write_verbs import (
        _slot_claims_for_value_at,
        _slot_sample_claims_at,
        service_playbill_write,
    )
    from cruxible_core.service.discovery.query_vocabulary import load_query_vocabulary
    from tests.core_support._write_support import KIND, caller, seed_write_surface

    assert PROJECTION_STORAGE_SCHEMA_VERSION == 52
    instance = seed_write_surface(tmp_path)[0]
    wi1 = f"{KIND}/wi-1"
    wi1_path = f"subjects/{wi1}.json"

    # Write gen A (urgent + later), capture historical coordinate, then retire later & add blocked.
    r1 = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Seed v51->v52 rebuild labels.",
                "changes": [
                    {"op": "add", "subject": wi1, "field": "labels", "value": "urgent"},
                    {"op": "add", "subject": wi1, "field": "labels", "value": "later"},
                ],
            }
        ),
        caller=caller(),
    )
    assert r1.status == "accepted", (r1, r1.refusal)
    hist_coord = instance.accepted_coordinate()

    r2 = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Advance head for historical vs head index checks.",
                "changes": [
                    {
                        "op": "retire",
                        "target": {"subject": wi1, "field": "labels", "value": "later"},
                        "reason": "superseded",
                    },
                    {"op": "add", "subject": wi1, "field": "labels", "value": "blocked"},
                ],
            }
        ),
        caller=caller(),
    )
    assert r2.status == "accepted", (r2, r2.refusal)
    head = instance.accepted_coordinate()
    root = instance.root
    trust_root = instance.trust_root

    # Mutate the physical on-disk projection directory to an actual v51 SQLite DB
    # (missing the v52 live-slot & retired companion indexes, PRAGMA user_version=51,
    # mvcc_state/generations storage_schema_version=51, and canonical v51 manifest + serving).
    directory = root / "projections"
    head_manifest = next(
        path
        for path in directory.glob("projection-*.json")
        if json.loads(path.read_bytes())["git_oid"] == head.git_oid
    )
    manifest_data = json.loads(head_manifest.read_bytes())
    db_file = directory / manifest_data["pieces"][0]["name"]
    v52_indexes = (
        "_mvcc_claims_by_live_slot_identity",
        "_mvcc_claims_by_live_slot_identity_retired",
        "_mvcc_claims_by_live_slot_object",
        "_mvcc_claims_by_live_slot_object_retired",
        "_mvcc_claims_by_live_slot_literal_digest",
        "_mvcc_claims_by_live_slot_literal_digest_retired",
        "_mvcc_claims_by_live_slot_none",
        "_mvcc_claims_by_live_slot_none_retired",
        "_mvcc_claims_by_literal_text_retired",
        "_mvcc_claims_by_literal_integer_retired",
        "_mvcc_claims_by_literal_boolean_retired",
        "_mvcc_claims_by_subject_predicate_retired",
        "_mvcc_claim_units_by_unit_retired",
        "_mvcc_claim_evidence_by_claim_retired",
        "_mvcc_subjects_uniq_0_retired",
    )

    # Close any pooled idle MVCC handles before rewriting the physical SQLite DB on disk.
    close_idle_mvcc_connections(directory)
    db_file.chmod(0o600)
    with sqlite3.connect(db_file) as conn:
        for idx_name in v52_indexes:
            conn.execute(f"DROP INDEX IF EXISTS {idx_name}")
        conn.execute("UPDATE mvcc_state SET storage_schema_version = 51")
        conn.execute("UPDATE generations SET storage_schema_version = 51")
        conn.execute("PRAGMA user_version = 51")
        conn.commit()
    for suffix in ("-wal", "-shm"):
        Path(f"{db_file}{suffix}").unlink(missing_ok=True)

    # Rewrite head manifest & serving pointer in place as canonical v51 artifacts.
    manifest_data["storage_schema_version"] = 51
    head_manifest.chmod(0o600)
    head_manifest.write_bytes(canonical_bytes(manifest_data) + b"\n")
    for other_manifest in directory.glob("projection-*.json"):
        if other_manifest != head_manifest:
            other_manifest.unlink()
    serving_path = directory / SERVING_MANIFEST_FILE
    if serving_path.exists():
        serving_path.chmod(0o600)
        serving_data = json.loads(serving_path.read_bytes())
        serving_data["storage_schema_version"] = 51
        serving_data["projection_manifest_name"] = head_manifest.name
        serving_data["projection_manifest_digest"] = (
            f"sha256:{hashlib.sha256(head_manifest.read_bytes()).hexdigest()}"
        )
        serving_path.write_bytes(canonical_bytes(serving_data) + b"\n")

    # Confirm the v51 on-disk artifact itself is refused directly.
    with pytest.raises(ProjectionIntegrityError):
        bind_projection(head_manifest, expected=head)

    # Re-open under v52: automatic rebuild must upgrade cleanly to schema version 52.
    reopened = PlaybillInstance.open(root, trust_root=trust_root)
    assert reopened.accepted_coordinate() == head
    with reopened.bind_accepted_projection(head) as rebuilt:
        assert rebuilt.manifest.storage_schema_version == 52
        conn = rebuilt.typed.connection
        assert int(conn.execute("PRAGMA main.user_version").fetchone()[0]) == 52
        existing_indexes = {
            str(row[0])
            for row in conn.execute(
                "SELECT name FROM main.sqlite_master WHERE type='index'"
            ).fetchall()
        }
        assert set(v52_indexes) <= existing_indexes, (
            f"missing v52 indexes after rebuild: {set(v52_indexes) - existing_indexes}"
        )

    # Verify head and historical lookups serve exact values accurately on the rebuilt DB.
    vocab = load_query_vocabulary(reopened, head)
    labels_info = vocab.predicates[f"{KIND}.labels"]
    head_blocked = _slot_claims_for_value_at(
        reopened, head, wi1_path, labels_info.predicate, labels_info, "blocked"
    )
    head_later = _slot_claims_for_value_at(
        reopened, head, wi1_path, labels_info.predicate, labels_info, "later"
    )
    with reopened.historical_read(hist_coord):
        hist_later = _slot_claims_for_value_at(
            reopened, hist_coord, wi1_path, labels_info.predicate, labels_info, "later"
        )
    assert head_blocked is not None and len(head_blocked) == 1
    assert head_later == ()
    assert hist_later is not None and len(hist_later) == 1
    sample = _slot_sample_claims_at(reopened, head, wi1_path, labels_info.predicate, limit=8)
    assert {item.value for item in sample} == {"urgent", "blocked"}


@pytest.mark.parametrize("prior_version", sorted({44, 49, PROJECTION_STORAGE_SCHEMA_VERSION - 1}))
def test_obsolete_mvcc_derived_cache_and_serving_manifest_auto_rebuild_on_open(
    tmp_path: Path, prior_version: int
) -> None:
    """Upgrading across shipped PROJECTION_STORAGE_SCHEMA_VERSION bumps heals automatically."""
    current = PROJECTION_STORAGE_SCHEMA_VERSION
    instance, owner = initialize_local(tmp_path)
    genesis = instance.accepted_coordinate()
    tree = instance.tree_at(genesis.git_oid)
    subject_one = SubjectShell(
        identity=ArtifactIdentity(kind="Subject", name="cache.test/one"),
        subject_kind="cache.test",
        subject_id="one",
    )
    tree[subject_path("cache.test", "one")] = render_subject(subject_one)
    _accept_tree(
        instance, owner, tree, timestamp="2026-08-28T15:01:00.000000Z", proposal_name="cache-head"
    )
    head = instance.accepted_coordinate()
    directory = instance.root / "projections"

    _downgrade_mvcc_derived_caches(directory, prior_version=prior_version)

    # Live readers must still refuse the obsolete serving manifest directly.
    with pytest.raises(ProjectionIntegrityError, match="malformed"):
        load_serving_manifest(directory)

    # Opening the instance runs startup recovery and heals all disposable caches.
    reopened = PlaybillInstance.open(instance.root, trust_root=instance.trust_root)
    assert reopened.accepted_coordinate() == head
    rebuilt_serving = load_serving_manifest(directory)
    assert isinstance(rebuilt_serving, ServingManifestV2)
    assert rebuilt_serving.storage_schema_version == current
    assert detect_projection_orphans(directory) == ()

    # Malformed float and obsolete stamps must be purged from the stamp ring.
    rebuilt_stamps = json.loads((directory / SOURCE_AUTHENTICATION_STAMPS).read_bytes())
    assert rebuilt_stamps
    assert all(
        isinstance(item, dict) and item.get("storage_schema_version") == current
        for item in rebuilt_stamps
    )

    conn = sqlite3.connect(f"{mvcc_database_path(directory).as_uri()}?mode=ro", uri=True)
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == current
        assert (
            conn.execute(
                "SELECT storage_schema_version FROM mvcc_state WHERE singleton = 1"
            ).fetchone()[0]
            == current
        )
    finally:
        conn.close()

    with reopened.bind_accepted_projection(head) as projection:
        assert (
            projection.typed.envelope(subject_one.identity.qualified).identity
            == subject_one.identity.qualified
        )

    # Subsequent writes settle cleanly onto the upgraded MVCC database.
    next_tree = reopened.tree_at(head.git_oid)
    subject_two = SubjectShell(
        identity=ArtifactIdentity(kind="Subject", name="cache.test/two"),
        subject_kind="cache.test",
        subject_id="two",
    )
    next_tree[subject_path("cache.test", "two")] = render_subject(subject_two)
    _accept_tree(
        reopened,
        owner,
        next_tree,
        timestamp="2026-08-28T15:02:00.000000Z",
        proposal_name="post-upgrade",
    )
    with reopened.bind_accepted_projection(reopened.accepted_coordinate()) as projection:
        assert (
            projection.typed.envelope(subject_two.identity.qualified).identity
            == subject_two.identity.qualified
        )


def test_legacy_v1_schema_40_directory_auto_upgrades_to_mvcc(tmp_path: Path) -> None:
    """A pre-0.7 v1 directory (0.6.5 schema 40, piece-*.sqlite, serving v1) upgrades cleanly."""
    current = PROJECTION_STORAGE_SCHEMA_VERSION
    instance, owner = initialize_local(tmp_path)
    tree = instance.tree_at(instance.accepted_coordinate().git_oid)
    subject = SubjectShell(
        identity=ArtifactIdentity(kind="Subject", name="cache.test/v1"),
        subject_kind="cache.test",
        subject_id="v1",
    )
    tree[subject_path("cache.test", "v1")] = render_subject(subject)
    _accept_tree(
        instance, owner, tree, timestamp="2026-08-28T15:01:30.000000Z", proposal_name="v1-head"
    )
    head = instance.accepted_coordinate()
    directory = instance.root / "projections"
    current_serving = load_serving_manifest(directory)
    current_manifest = json.loads(
        (directory / current_serving.projection_manifest_name).read_bytes()
    )

    close_idle_mvcc_connections(directory)
    for item in list(directory.iterdir()):
        if item.is_file() and (
            item.name.startswith("projection")
            or item.name == SERVING_MANIFEST_FILE
            or item.name.startswith(".mvcc-pin-")
        ):
            item.unlink()

    piece_bytes = b"legacy-065-piece-payload"
    piece_name = f"piece-{'b' * 64}-0000.sqlite"
    (directory / piece_name).write_bytes(piece_bytes)
    legacy_manifest = {
        **current_manifest,
        "storage_schema_version": 40,
        "pieces": [
            {
                "ordinal": 0,
                "name": piece_name,
                "format": "sqlite-v3",
                "byte_length": len(piece_bytes),
                "physical_digest": "sha256:" + hashlib.sha256(piece_bytes).hexdigest(),
            }
        ],
    }
    legacy_manifest_bytes = canonical_bytes(legacy_manifest) + b"\n"
    legacy_manifest_name = _historical_manifest_name(legacy_manifest)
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
        "logical_digest": current_serving.logical_digest,
    }
    _write_serving_bytes(directory, canonical_bytes(v1_serving_payload) + b"\n")

    upgraded = PlaybillInstance.open(instance.root, trust_root=instance.trust_root)
    assert upgraded.accepted_coordinate() == head
    serving = load_serving_manifest(directory)
    assert isinstance(serving, ServingManifestV2)
    assert serving.storage_schema_version == current
    assert list(directory.glob("piece-*.sqlite")) == []
    assert list(directory.glob(".mvcc-pin-*.lock")) != []
    assert detect_projection_orphans(directory) == ()
    with upgraded.bind_accepted_projection(head) as projection:
        assert (
            projection.typed.envelope(subject.identity.qualified).identity
            == subject.identity.qualified
        )


def test_stale_proposal_review_projection_guards_inventory_prune_and_reinit(tmp_path: Path) -> None:
    """Stale proposal-review.sqlite3 skips housekeeping cleanly and rebuilds on init."""
    digest = "sha256:" + "a" * 64

    # 1. Empty DB at an older user_version (missing review_builds table).
    empty_db = tmp_path / "empty-review.sqlite3"
    conn = sqlite3.connect(empty_db)
    try:
        conn.execute("PRAGMA user_version = 1")
        conn.commit()
    finally:
        conn.close()
    assert cached_review_candidates(empty_db) == ()
    prune_review_projection(empty_db, digest)

    # 2. Old-schema DB with a stale review_builds table and stale row.
    stale_db = tmp_path / "stale-review.sqlite3"
    conn = sqlite3.connect(stale_db)
    try:
        conn.execute("CREATE TABLE review_builds (candidate TEXT PRIMARY KEY)")
        conn.execute("INSERT INTO review_builds VALUES (?)", (digest,))
        conn.execute("PRAGMA user_version = 1")
        conn.commit()
    finally:
        conn.close()
    assert cached_review_candidates(stale_db) == ()
    prune_review_projection(stale_db, digest)

    # 3. initialize_review_projection drops stale tables, sets current version, and works.
    minimal_schema = """
    CREATE TABLE IF NOT EXISTS review_builds (candidate TEXT PRIMARY KEY);
    CREATE TABLE IF NOT EXISTS review_groups (candidate TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS review_rows (candidate TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS review_kinds (candidate TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS review_findings (candidate TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS review_changes (candidate TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS review_change_counts (candidate TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS review_definitions (candidate TEXT NOT NULL);
    """
    conn = sqlite3.connect(stale_db)
    try:
        initialize_review_projection(conn, minimal_schema)
        assert conn.execute("PRAGMA user_version").fetchone()[0] == REVIEW_PROJECTION_VERSION
        assert conn.execute("SELECT count(*) FROM review_builds").fetchone()[0] == 0
        conn.execute("INSERT INTO review_builds VALUES (?)", (f"{digest};view",))
        conn.commit()
    finally:
        conn.close()

    assert cached_review_candidates(stale_db) == (digest,)
    prune_review_projection(stale_db, digest)
    assert cached_review_candidates(stale_db) == ()


def test_daemon_startup_recovery_heals_obsolete_serving_manifest_and_caches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Daemon startup (server start / restart) migrates obsolete derived caches end-to-end."""
    from fastapi.testclient import TestClient

    from cruxible_core.governance.keys import generate_client_principal_key
    from cruxible_core.runtime.permissions import reset_permissions
    from cruxible_core.runtime.playbill_manager import get_playbill_manager
    from cruxible_core.server.app import create_app
    from cruxible_core.server.credentials import reset_runtime_credential_store
    from cruxible_core.server.registry import get_registry, reset_registry

    current = PROJECTION_STORAGE_SCHEMA_VERSION
    state_root = tmp_path / "state"
    monkeypatch.setenv("CRUXIBLE_STATE_ROOT", str(state_root))
    monkeypatch.delenv("CRUXIBLE_SERVER_AUTH", raising=False)
    monkeypatch.delenv("CRUXIBLE_SERVER_TOKEN", raising=False)
    reset_permissions()
    reset_registry()
    reset_runtime_credential_store()
    get_playbill_manager().clear()

    try:
        registered = get_registry().create_governed_instance_with_id("inst_upgrade_smoke")
        instance_id = registered.record.instance_id
        managed = Path(registered.record.location)
        owner = generate_client_principal_key(
            tmp_path / "owner-custody",
            principal_id="operator",
            kind="ordinary",
            forbidden_roots=(managed,),
        )
        with TestClient(create_app()) as client:
            initialized = client.post(
                f"/api/v1/{instance_id}/init",
                json={
                    "require_independent_approval": False,
                    "principals": [owner.principal.model_dump(mode="json")],
                },
            )
            assert initialized.status_code == 200, initialized.text
            head_oid = client.get(f"/api/v1/{instance_id}/head").json()["coordinate"]["git_oid"]

        get_playbill_manager().clear()
        directory = managed / "projections"
        _downgrade_mvcc_derived_caches(directory, prior_version=49)
        # Also simulate an older derived proposal-review SQLite cache.
        review_db = directory / "proposal-review.sqlite3"
        conn = sqlite3.connect(review_db)
        try:
            conn.execute("PRAGMA user_version = 1")
            conn.commit()
        finally:
            conn.close()

        reset_permissions()
        reset_registry()
        reset_runtime_credential_store()
        get_playbill_manager().clear()

        with TestClient(create_app()) as client:
            head_resp = client.get(f"/api/v1/{instance_id}/head")
            assert head_resp.status_code == 200, head_resp.text
            assert head_resp.json()["coordinate"]["git_oid"] == head_oid

            orient_resp = client.get(f"/api/v1/{instance_id}/orient")
            assert orient_resp.status_code == 200, orient_resp.text

            next_resp = client.post(
                f"/api/v1/{instance_id}/next",
                json={
                    "evaluation_time": "2026-08-28T15:05:00Z",
                    "access_profile": {
                        "profile_id": "upgrade-smoke",
                        "permitted_access_classes": ["instance", "public"],
                    },
                },
            )
            assert next_resp.status_code == 200, next_resp.text

        rebuilt = load_serving_manifest(directory)
        assert isinstance(rebuilt, ServingManifestV2)
        assert rebuilt.storage_schema_version == current
    finally:
        get_playbill_manager().clear()
        reset_runtime_credential_store()
        reset_registry()
        reset_permissions()


@pytest.mark.parametrize(
    "tamper_case",
    [
        "garbage_json",
        "non_canonical_obsolete",
        "unknown_tag",
        "future_schema_version",
        "zero_schema_version",
        "negative_schema_version",
        "bool_schema_version",
        "foreign_instance_id",
        "current_version_foreign_instance_id",
        "current_version_wrong_object_format",
        "v1_foreign_instance_id",
        "extra_field_obsolete",
        "malformed_oid_obsolete",
        "missing_database_name_obsolete",
        "string_mvcc_gen_obsolete",
        "bool_mvcc_gen_obsolete",
        "bool_schema_version_obsolete",
        "float_mvcc_gen_obsolete",
        "symlink_obsolete",
        "dangling_symlink",
        "current_version_corrupt_digest",
        "corrupt_legacy_v1_missing_fields",
    ],
)
def test_corrupt_or_untrusted_serving_manifest_still_fails_closed(
    tmp_path: Path, tamper_case: str
) -> None:
    """Only canonical prior-release pointers of the same instance auto-republish."""
    current = PROJECTION_STORAGE_SCHEMA_VERSION
    instance, _owner = initialize_local(tmp_path)
    directory = instance.root / "projections"
    raw = json.loads((directory / SERVING_MANIFEST_FILE).read_bytes())

    if tamper_case == "garbage_json":
        _write_serving_bytes(directory, b"{not valid json\n")
    elif tamper_case == "non_canonical_obsolete":
        raw["storage_schema_version"] = 49
        _write_serving_bytes(directory, json.dumps(raw, indent=2).encode("utf-8") + b"\n")
    elif tamper_case == "unknown_tag":
        raw["tag"] = "playbill-serving-manifest-v99"
        raw["storage_schema_version"] = 49
        _write_serving_bytes(directory, canonical_bytes(raw) + b"\n")
    elif tamper_case == "future_schema_version":
        raw["storage_schema_version"] = current + 1
        _write_serving_bytes(directory, canonical_bytes(raw) + b"\n")
    elif tamper_case == "zero_schema_version":
        raw["storage_schema_version"] = 0
        _write_serving_bytes(directory, canonical_bytes(raw) + b"\n")
    elif tamper_case == "negative_schema_version":
        raw["storage_schema_version"] = -1
        _write_serving_bytes(directory, canonical_bytes(raw) + b"\n")
    elif tamper_case == "bool_schema_version":
        raw["storage_schema_version"] = True
        _write_serving_bytes(directory, canonical_bytes(raw) + b"\n")
    elif tamper_case == "foreign_instance_id":
        raw["storage_schema_version"] = 49
        raw["instance_id"] = "inst_foreign_00000000"
        _write_serving_bytes(directory, canonical_bytes(raw) + b"\n")
    elif tamper_case == "current_version_foreign_instance_id":
        raw["instance_id"] = "inst_foreign_00000000"
        _write_serving_bytes(directory, canonical_bytes(raw) + b"\n")
    elif tamper_case == "current_version_wrong_object_format":
        wrong_format = "sha1" if raw["git_object_format"] == "sha256" else "sha256"
        raw["git_object_format"] = wrong_format
        raw["git_oid"] = "a" * (40 if wrong_format == "sha1" else 64)
        _write_serving_bytes(directory, canonical_bytes(raw) + b"\n")
    elif tamper_case == "v1_foreign_instance_id":
        v1 = {
            "tag": "playbill-serving-manifest-v1",
            "instance_id": "inst_foreign_00000000",
            "git_object_format": raw["git_object_format"],
            "git_oid": raw["git_oid"],
            "semantic_root": raw["semantic_root"],
            "generation_root": raw["generation_root"],
            "compiler_digest": raw["compiler_digest"],
            "schema_version": raw["schema_version"],
            "projection_manifest_name": raw["projection_manifest_name"],
            "projection_manifest_digest": raw["projection_manifest_digest"],
            "logical_digest": raw["logical_digest"],
        }
        _write_serving_bytes(directory, canonical_bytes(v1) + b"\n")
    elif tamper_case == "extra_field_obsolete":
        raw["storage_schema_version"] = 49
        raw["tampered"] = True
        _write_serving_bytes(directory, canonical_bytes(raw) + b"\n")
    elif tamper_case == "malformed_oid_obsolete":
        raw["storage_schema_version"] = 49
        raw["git_oid"] = "not-a-git-oid"
        _write_serving_bytes(directory, canonical_bytes(raw) + b"\n")
    elif tamper_case == "missing_database_name_obsolete":
        raw["storage_schema_version"] = 49
        del raw["database_name"]
        _write_serving_bytes(directory, canonical_bytes(raw) + b"\n")
    elif tamper_case == "string_mvcc_gen_obsolete":
        raw["storage_schema_version"] = 49
        raw["mvcc_gen"] = str(raw["mvcc_gen"])
        _write_serving_bytes(directory, canonical_bytes(raw) + b"\n")
    elif tamper_case == "bool_mvcc_gen_obsolete":
        raw["storage_schema_version"] = 49
        raw["mvcc_gen"] = True
        _write_serving_bytes(directory, canonical_bytes(raw) + b"\n")
    elif tamper_case == "bool_schema_version_obsolete":
        raw["storage_schema_version"] = 49
        raw["schema_version"] = True
        _write_serving_bytes(directory, canonical_bytes(raw) + b"\n")
    elif tamper_case == "float_mvcc_gen_obsolete":
        raw["storage_schema_version"] = 49
        raw["mvcc_gen"] = 1.0
        _write_serving_bytes(
            directory,
            json.dumps(raw, sort_keys=True, separators=(",", ":")).encode("utf-8") + b"\n",
        )
    elif tamper_case == "symlink_obsolete":
        raw["storage_schema_version"] = 49
        target = tmp_path / "external-serving.json"
        target.write_bytes(canonical_bytes(raw) + b"\n")
        serving_path = directory / SERVING_MANIFEST_FILE
        serving_path.unlink()
        serving_path.symlink_to(target)
    elif tamper_case == "dangling_symlink":
        serving_path = directory / SERVING_MANIFEST_FILE
        serving_path.unlink()
        serving_path.symlink_to(tmp_path / "does-not-exist.json")
    elif tamper_case == "current_version_corrupt_digest":
        raw["logical_digest"] = "not-a-digest"
        _write_serving_bytes(directory, canonical_bytes(raw) + b"\n")
    elif tamper_case == "corrupt_legacy_v1_missing_fields":
        _write_serving_bytes(
            directory,
            canonical_bytes(
                {
                    "tag": "playbill-serving-manifest-v1",
                    "instance_id": raw["instance_id"],
                    "git_object_format": raw["git_object_format"],
                }
            )
            + b"\n",
        )
    else:
        raise AssertionError(f"unhandled tamper_case: {tamper_case}")

    with pytest.raises(ProjectionIntegrityError):
        PlaybillInstance.open(instance.root, trust_root=instance.trust_root)


@pytest.mark.parametrize(
    "vector",
    [
        "missing_pin",
        "existing_pin_obsolete_serving",
        "missing_stamps_clean_serving",
    ],
)
def test_preview_fence_isolated_vectors_write_nothing(tmp_path: Path, vector: str) -> None:
    """Each preview fence vector is tested independently without short-circuiting."""
    instance, owner = initialize_local(tmp_path)
    tree = instance.tree_at(instance.accepted_coordinate().git_oid)
    subject = SubjectShell(
        identity=ArtifactIdentity(kind="Subject", name="cache.test/preview"),
        subject_kind="cache.test",
        subject_id="preview",
    )
    tree[subject_path("cache.test", "preview")] = render_subject(subject)
    _accept_tree(
        instance, owner, tree, timestamp="2026-08-28T15:04:00.000000Z", proposal_name="preview-head"
    )
    head = instance.accepted_coordinate()

    directory = instance.root / "projections"
    checkpoints_dir = instance.root / "checkpoints"
    checkpoints_dir.mkdir(exist_ok=True)
    for verified_marker in checkpoints_dir.glob("*.verified"):
        verified_marker.unlink()
    (checkpoints_dir / "replay-checkpoint-v2.json").write_bytes(b"{}\n")
    close_idle_mvcc_connections(directory)

    if vector == "missing_pin":
        for pin_file in directory.glob(".mvcc-pin-*.lock"):
            pin_file.unlink()
    elif vector == "existing_pin_obsolete_serving":
        assert list(directory.glob(".mvcc-pin-*.lock")) != []
        raw = json.loads((directory / SERVING_MANIFEST_FILE).read_bytes())
        raw["storage_schema_version"] = 49
        _write_serving_bytes(directory, canonical_bytes(raw) + b"\n")
    elif vector == "missing_stamps_clean_serving":
        assert list(directory.glob(".mvcc-pin-*.lock")) != []
        (directory / SOURCE_AUTHENTICATION_STAMPS).unlink(missing_ok=True)
    else:
        raise AssertionError(f"unhandled vector: {vector}")

    reset_trusted_checkpoints()
    reset_projection_verification_memo()

    def _run_preview() -> None:
        with detached_history_reads(), previewing():
            if vector == "missing_pin":
                with pytest.raises(PreviewWriteRefused) as exc_info:
                    PlaybillInstance.open(instance.root, trust_root=instance.trust_root)
                assert exc_info.value.door == "MVCC reader pin"
            elif vector == "existing_pin_obsolete_serving":
                with pytest.raises(PreviewWriteRefused) as exc_info:
                    PlaybillInstance.open(instance.root, trust_root=instance.trust_root)
                assert exc_info.value.door == "projection serving manifest"
            else:
                reopened = PlaybillInstance.open(instance.root, trust_root=instance.trust_root)
                with reopened.bind_accepted_projection(head) as proj:
                    assert (
                        proj.typed.envelope(subject.identity.qualified).identity
                        == subject.identity.qualified
                    )

    assert_writes_nothing([instance.root], _run_preview)
    if vector == "missing_stamps_clean_serving":
        assert not (directory / SOURCE_AUTHENTICATION_STAMPS).exists()
        assert (checkpoints_dir / "replay-checkpoint-v2.json").exists()
        assert list(checkpoints_dir.glob("*.verified")) == []


def test_http_exact_preview_warm_and_cold_write_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cold obsolete serving and warm missing-pin previews both return 409 and write nothing."""
    from fastapi.testclient import TestClient

    from cruxible_core.governance.keys import generate_client_principal_key
    from cruxible_core.runtime.permissions import reset_permissions
    from cruxible_core.runtime.playbill_manager import get_playbill_manager
    from cruxible_core.server.app import create_app
    from cruxible_core.server.credentials import reset_runtime_credential_store
    from cruxible_core.server.registry import get_registry, reset_registry

    state_root = tmp_path / "state"
    monkeypatch.setenv("CRUXIBLE_STATE_ROOT", str(state_root))
    monkeypatch.delenv("CRUXIBLE_SERVER_AUTH", raising=False)
    monkeypatch.delenv("CRUXIBLE_SERVER_TOKEN", raising=False)
    reset_permissions()
    reset_registry()
    reset_runtime_credential_store()
    get_playbill_manager().clear()

    try:
        registered = get_registry().create_governed_instance_with_id("inst_preview_upgrade")
        instance_id = registered.record.instance_id
        managed = Path(registered.record.location)
        owner = generate_client_principal_key(
            tmp_path / "owner-custody",
            principal_id="operator",
            kind="ordinary",
            forbidden_roots=(managed,),
        )
        newcomer = generate_client_principal_key(
            tmp_path / "newcomer-custody",
            principal_id="newcomer",
            kind="ordinary",
            forbidden_roots=(managed,),
        )
        with TestClient(create_app()) as client:
            init_resp = client.post(
                f"/api/v1/{instance_id}/init",
                json={
                    "require_independent_approval": False,
                    "principals": [owner.principal.model_dump(mode="json")],
                },
            )
            assert init_resp.status_code == 200, init_resp.text
            assert client.get(f"/api/v1/{instance_id}/head").status_code == 200
            get_playbill_manager().consumer_runner.close()

            directory = managed / "projections"
            checkpoints_dir = managed / "checkpoints"
            checkpoints_dir.mkdir(exist_ok=True)
            for verified_marker in checkpoints_dir.glob("*.verified"):
                verified_marker.unlink()
            (checkpoints_dir / "replay-checkpoint-v2.json").write_bytes(b"{}\n")

            # 1. Warm cached manager + missing MVCC pin -> 409 recovery_pending (never HTTP 500).
            close_idle_mvcc_connections(directory)
            for pin_file in directory.glob(".mvcc-pin-*.lock"):
                pin_file.unlink()
            warm_refused = assert_writes_nothing(
                [tmp_path],
                lambda: client.post(
                    f"/api/v1/{instance_id}/principals/proposals",
                    json={
                        "principal": newcomer.principal.model_dump(mode="json"),
                        "proposal_name": "warm-missing-pin",
                        "dry_run": True,
                    },
                ),
            )
            assert warm_refused.status_code == 409, warm_refused.text
            assert warm_refused.json()["error_code"] == "cruxible.preview.recovery_pending"
            assert "MVCC reader pin" in warm_refused.json()["message"]

            # Re-establish pin via an ordinary read, then downgrade ONLY serving.json.
            assert client.get(f"/api/v1/{instance_id}/orient").status_code == 200
            get_playbill_manager().consumer_runner.close()
            assert list(directory.glob(".mvcc-pin-*.lock")) != []

            # 2. Cold open + existing pin + obsolete serving.json -> hits _repair_serving fence.
            raw = json.loads((directory / SERVING_MANIFEST_FILE).read_bytes())
            raw["storage_schema_version"] = 49
            _write_serving_bytes(directory, canonical_bytes(raw) + b"\n")
            get_playbill_manager().clear()
            reset_trusted_checkpoints()
            reset_projection_verification_memo()

            cold_refused = assert_writes_nothing(
                [tmp_path],
                lambda: client.post(
                    f"/api/v1/{instance_id}/instance/decommission",
                    json={"reason": "cold"},
                ),
            )
            assert cold_refused.status_code == 409, cold_refused.text
            assert cold_refused.json()["error_code"] == "cruxible.preview.recovery_pending"
            assert "projection serving manifest" in cold_refused.json()["message"]
    finally:
        get_playbill_manager().clear()
        reset_runtime_credential_store()
        reset_registry()
        reset_permissions()


def test_forged_boolean_coordinate_stamp_cannot_bypass_source_authentication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """JSON true in a persisted stamp coordinate must never alias integer 1."""
    from cruxible_core.indexes import typed_sqlite

    instance, _owner = initialize_local(tmp_path)
    coordinate = instance.accepted_coordinate()
    stamps_path = instance.root / "projections" / SOURCE_AUTHENTICATION_STAMPS
    assert stamps_path.is_file()

    recorded = json.loads(stamps_path.read_bytes())
    assert recorded
    for item in recorded:
        assert item["coordinate"][-1] == 1
        item["coordinate"][-1] = True
    stamps_path.chmod(0o600)
    stamps_path.write_bytes(canonical_bytes(recorded) + b"\n")

    calls: list[int] = []
    original = typed_sqlite.authenticate_source_rows

    def _counted(*args: Any, **kwargs: Any) -> Any:
        calls.append(1)
        return original(*args, **kwargs)

    monkeypatch.setattr(typed_sqlite, "authenticate_source_rows", _counted)
    reset_projection_verification_memo()

    with instance.bind_accepted_projection(coordinate):
        pass
    assert calls == [1]


def test_deeply_nested_json_in_serving_and_stamps_fails_cleanly(tmp_path: Path) -> None:
    """Deeply nested JSON never escapes as RecursionError from serving or stamp readers."""
    instance, _owner = initialize_local(tmp_path)
    head = instance.accepted_coordinate()
    directory = instance.root / "projections"
    nested = b"[" * 20_000 + b"]" * 20_000

    stamps_path = directory / SOURCE_AUTHENTICATION_STAMPS
    stamps_path.chmod(0o600)
    stamps_path.write_bytes(nested)
    reset_projection_verification_memo()
    reopened = PlaybillInstance.open(instance.root, trust_root=instance.trust_root)
    assert reopened.accepted_coordinate() == head

    _write_serving_bytes(directory, nested)
    with pytest.raises(ProjectionIntegrityError, match="canonical serving manifest"):
        PlaybillInstance.open(instance.root, trust_root=instance.trust_root)
