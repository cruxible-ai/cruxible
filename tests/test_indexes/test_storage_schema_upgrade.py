"""Obsolete derived schemas refuse; missing current caches rebuild from authority.

Both coordinates belong to the current compiler. Earlier accepted compiler
formats require reseeding, so an old signed instance is not a cache fixture.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from cruxible_client.contracts.artifacts import ArtifactIdentity
from cruxible_client.contracts.subjects import SubjectShell, render_subject, subject_path
from cruxible_core.indexes.projection import PROJECTION_STORAGE_SCHEMA_VERSION
from cruxible_core.indexes.sqlite import ProjectionIntegrityError, bind_projection
from cruxible_core.runtime.instance import PlaybillInstance

# Counts projections and Documents from genesis: no base kit add.
from tests.core_support._support import initialize_without_base_kit as initialize_local
from tests.test_indexes.test_resolution_contracts import _accept_tree


def _manifests(root: Path) -> dict[str, int]:
    return {
        path.name: json.loads(path.read_bytes())["storage_schema_version"]
        for path in (root / "projections").glob("projection-*.json")
    }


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


def test_physical_v51_to_v52_projection_rebuild_serves_new_indexes(tmp_path: Path) -> None:
    """An actual on-disk v51 SQLite projection automatically rebuilds cleanly to v52."""
    import sqlite3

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
    # mvcc_state/generations storage_schema_version=51, and v51 manifest + serving pointer).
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

    from cruxible_core.indexes.mvcc import close_idle_mvcc_connections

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

    # Rewrite head manifest & serving pointer in place to v51 (exact on-disk v51 layout).
    manifest_data["storage_schema_version"] = 51
    head_manifest.chmod(0o600)
    head_manifest.write_text(json.dumps(manifest_data))
    for other_manifest in directory.glob("projection-*.json"):
        if other_manifest != head_manifest:
            other_manifest.unlink()
    serving_path = directory / "serving.json"
    if serving_path.exists():
        import hashlib

        serving_path.chmod(0o600)
        serving_data = json.loads(serving_path.read_bytes())
        serving_data["storage_schema_version"] = 51
        serving_data["projection_manifest_name"] = head_manifest.name
        serving_data["projection_manifest_digest"] = (
            f"sha256:{hashlib.sha256(head_manifest.read_bytes()).hexdigest()}"
        )
        serving_path.write_text(json.dumps(serving_data))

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
    hist_later = _slot_claims_for_value_at(
        reopened, hist_coord, wi1_path, labels_info.predicate, labels_info, "later"
    )
    assert head_blocked is not None and len(head_blocked) == 1
    assert head_later == ()
    assert hist_later is not None and len(hist_later) == 1
    sample = _slot_sample_claims_at(reopened, head, wi1_path, labels_info.predicate, limit=8)
    assert {item.value for item in sample} == {"urgent", "blocked"}
