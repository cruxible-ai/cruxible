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
from cruxible_core.indexes.mvcc import close_idle_mvcc_connections, mvcc_database_path
from cruxible_core.indexes.projection import PROJECTION_STORAGE_SCHEMA_VERSION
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
)
from cruxible_core.runtime.instance import PlaybillInstance
from cruxible_core.storage.preview_fence import PreviewWriteRefused, previewing

# Counts projections and Documents from genesis: no base kit add.
from tests.core_support._support import initialize_without_base_kit as initialize_local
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


def _downgrade_mvcc_derived_caches(directory: Path, *, prior_version: int) -> dict[str, Any]:
    """Rewrite every derived file under ``projections/`` to ``prior_version``.

    Leaves authoritative Git ledger, CAS, and trust state completely untouched,
    matching the exact on-disk layout left by a previous release (for example
    0.7.3/0.7.4 at schema 49 upgraded to 0.8.0 at schema 50).
    """
    close_idle_mvcc_connections(directory)
    serving_raw = json.loads((directory / SERVING_MANIFEST_FILE).read_bytes())
    head_manifest_name = serving_raw["projection_manifest_name"]
    head_manifest_digest: str | None = None

    for manifest_path in sorted(directory.glob("projection-*.json")):
        raw = json.loads(manifest_path.read_bytes())
        raw["storage_schema_version"] = prior_version
        rendered = canonical_bytes(raw) + b"\n"
        manifest_path.chmod(0o600)
        manifest_path.write_bytes(rendered)
        if manifest_path.name == head_manifest_name:
            head_manifest_digest = "sha256:" + hashlib.sha256(rendered).hexdigest()

    assert head_manifest_digest is not None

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
    if stamps_path.exists():
        stamps = json.loads(stamps_path.read_bytes())
        for stamp in stamps:
            if isinstance(stamp, dict):
                stamp["storage_schema_version"] = prior_version
        stamps_path.chmod(0o600)
        stamps_path.write_bytes(canonical_bytes(stamps) + b"\n")

    serving_raw["storage_schema_version"] = prior_version
    serving_raw["projection_manifest_digest"] = head_manifest_digest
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
    with reopened.bind_accepted_projection(genesis) as projection:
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


def test_obsolete_mvcc_derived_cache_and_serving_manifest_auto_rebuild_on_open(
    tmp_path: Path,
) -> None:
    """Upgrading across PROJECTION_STORAGE_SCHEMA_VERSION heals without manual cache deletion."""
    current = PROJECTION_STORAGE_SCHEMA_VERSION
    prior = current - 1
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

    _downgrade_mvcc_derived_caches(directory, prior_version=prior)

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
        _downgrade_mvcc_derived_caches(directory, prior_version=current - 1)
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
        "extra_field_obsolete",
        "malformed_oid_obsolete",
        "symlink_obsolete",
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
        raw["storage_schema_version"] = current - 1
        _write_serving_bytes(directory, json.dumps(raw, indent=2).encode("utf-8") + b"\n")
    elif tamper_case == "unknown_tag":
        raw["tag"] = "playbill-serving-manifest-v99"
        raw["storage_schema_version"] = current - 1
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
        raw["storage_schema_version"] = current - 1
        raw["instance_id"] = "inst_foreign_00000000"
        _write_serving_bytes(directory, canonical_bytes(raw) + b"\n")
    elif tamper_case == "extra_field_obsolete":
        raw["storage_schema_version"] = current - 1
        raw["tampered"] = True
        _write_serving_bytes(directory, canonical_bytes(raw) + b"\n")
    elif tamper_case == "malformed_oid_obsolete":
        raw["storage_schema_version"] = current - 1
        raw["git_oid"] = "not-a-git-oid"
        _write_serving_bytes(directory, canonical_bytes(raw) + b"\n")
    elif tamper_case == "symlink_obsolete":
        raw["storage_schema_version"] = current - 1
        target = tmp_path / "external-serving.json"
        target.write_bytes(canonical_bytes(raw) + b"\n")
        serving_path = directory / SERVING_MANIFEST_FILE
        serving_path.unlink()
        serving_path.symlink_to(target)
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

    with pytest.raises(ProjectionIntegrityError, match="canonical serving manifest"):
        PlaybillInstance.open(instance.root, trust_root=instance.trust_root)


def test_preview_fence_refuses_mutation_when_serving_manifest_is_obsolete(tmp_path: Path) -> None:
    """Preview mode never mutates disk to heal an obsolete serving manifest."""
    current = PROJECTION_STORAGE_SCHEMA_VERSION
    instance, _owner = initialize_local(tmp_path)
    directory = instance.root / "projections"
    raw = json.loads((directory / SERVING_MANIFEST_FILE).read_bytes())
    raw["storage_schema_version"] = current - 1
    obsolete_bytes = canonical_bytes(raw) + b"\n"
    serving_path = _write_serving_bytes(directory, obsolete_bytes)

    with previewing():
        with pytest.raises(PreviewWriteRefused):
            PlaybillInstance.open(instance.root, trust_root=instance.trust_root)

    assert serving_path.read_bytes() == obsolete_bytes
