"""Changeset successor compilation equals cold reconstruction, including presentation rows."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from cruxible_client.contracts.authoring.models import ClaimRetirementMember
from cruxible_client.contracts.errors import ProjectionIntegrityError, SettlementIntegrityError
from cruxible_core.compiler.assembler import ProjectionAssembler
from cruxible_core.proposals.proposals import AuthenticatedActor
from tests.core_support._support import initialize_local
from tests.test_authoring.test_authoring_change_set_intents import (
    _accept,
    _change_set,
    _claim,
    _coordinator,
)
from tests.test_authoring.test_authoring_preflight import TIMESTAMP, _seed_claim_surface


def _rows(path, *, mvcc_gen=None):
    target = Path(path)
    with sqlite3.connect(f"file:{target}?mode=ro", uri=True) as db:
        if target.name == "projection.sqlite3":
            from cruxible_core.indexes.mvcc import (
                _METADATA_VIEW_NAMES,
                _install_temp_views,
                mvcc_schema_specs,
            )

            head = int(
                db.execute("SELECT head_gen FROM main.mvcc_state WHERE singleton = 1").fetchone()[0]
            )
            gen = head if mvcc_gen is None else int(mvcc_gen)
            _install_temp_views(db, mvcc_gen=gen, head_fast_path=(gen == head))
            specs, _by_name, _lookup, _names = mvcc_schema_specs()
            out = {
                spec.name: sorted(db.execute(f"SELECT * FROM temp.{spec.name}").fetchall())
                for spec in specs
            }
            for meta in _METADATA_VIEW_NAMES:
                out[meta] = sorted(db.execute(f"SELECT * FROM temp.{meta}").fetchall())
            if gen == head:
                out["logical_accumulators"] = sorted(
                    db.execute("SELECT * FROM main.logical_accumulators").fetchall()
                )
            return out
        names = [
            r[0]
            for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")
            if r[0] != "sqlite_stat1"
        ]
        return {name: sorted(db.execute(f"SELECT * FROM {name}").fetchall()) for name in names}


def test_standalone_cold_preserves_historical_consumed_input_resolution(tmp_path):
    from cruxible_core.indexes.sqlite import bind_projection
    from tests.test_claims.test_claim_retirement import _accepted_dependency_world

    instance, *_ = _accepted_dependency_world(tmp_path)
    directory = tmp_path / "standalone-cold"
    directory.mkdir()
    assembler = ProjectionAssembler(
        instance._ledger,
        accepted=instance.accepted_coordinate(),
        publication_directory=directory,
        bodies=instance.body_store(),
        accepted_coordinates_by_sequence=instance._accepted_coordinates_by_sequence(),
    )
    rebuilt = assembler.assemble(
        assembler.request(output_staging_directory=directory / ".stage-cold")
    )
    with instance.bind_accepted_projection(instance.accepted_coordinate()) as published:
        with bind_projection(
            directory / rebuilt.manifest_path, expected=instance.accepted_coordinate()
        ) as cold:
            sql = "SELECT * FROM pins ORDER BY source_identity,edge_kind,ordinal"
            assert [tuple(row) for row in cold._connection.execute(sql)] == [
                tuple(row) for row in published._connection.execute(sql)
            ]
            assert cold.manifest.logical_digest == published.manifest.logical_digest


def test_successor_matches_every_cold_row_across_create_revise_and_retire(tmp_path, monkeypatch):
    from cruxible_core.ledger import activation as activation_module

    instance, owner = initialize_local(tmp_path)
    _seed_claim_surface(instance, owner)
    coordinator = _coordinator(instance)
    actor = AuthenticatedActor(actor_id="owner")
    prebuild = activation_module.ActivationPublisher.prebuild
    stage = activation_module.stage_mvcc_successor
    seen = []
    staged_count = [0]
    compiled_paths = []
    parse = activation_module.parse_projection_tree

    def bounded_parse(blobs, **kwargs):
        compiled_paths.append(set(blobs))
        return parse(blobs, **kwargs)

    def counted_stage(*args, **kwargs):
        out = stage(*args, **kwargs)
        if out is not None:
            staged_count[0] += 1
        return out

    def checked_prebuild(self, bundle, *, base, crash_hook=None):
        inventories = []
        listing = self.ledger.list_tree_with_sizes

        def counted(oid):
            inventories.append(oid)
            return listing(oid)

        before_staged = staged_count[0]
        with monkeypatch.context() as patch:
            patch.setattr(self.ledger, "list_tree_with_sizes", counted)
            result = prebuild(self, bundle, base=base, crash_hook=crash_hook)
        assert staged_count[0] == before_staged + 1
        # The successor is gated through Git's diff and the parent's carried
        # inventory, never by listing its whole tree.
        assert inventories.count(bundle.oid) == 0
        assert compiled_paths[-1] <= {m.path for m in bundle.record.members}
        seen.append(result)
        return result

    monkeypatch.setattr(activation_module, "parse_projection_tree", bounded_parse)
    monkeypatch.setattr(activation_module, "stage_mvcc_successor", counted_stage)
    monkeypatch.setattr(activation_module.ActivationPublisher, "prebuild", checked_prebuild)

    def assert_matches_cold(label):
        coord = instance.accepted_coordinate()
        directory = tmp_path / f"cold-{label}"
        directory.mkdir()
        cold = ProjectionAssembler(
            instance._ledger,
            accepted=coord,
            publication_directory=directory,
            bodies=instance.body_store(),
            accepted_coordinates_by_sequence=instance._accepted_coordinates_by_sequence(),
        )
        rebuilt = cold.assemble(cold.request(output_staging_directory=directory / ".stage-cold"))
        pub_db = Path(instance.inspect().storage_directories["projections"]) / "projection.sqlite3"
        with instance.bind_accepted_projection(coord) as handle:
            assert handle.manifest.logical_digest == rebuilt.logical_digest
            assert handle.manifest.row_counts == rebuilt.row_counts
        assert _rows(pub_db) == _rows(directory / rebuilt.manifest.pieces[0].name)

    def accept(payload, label):
        intent = coordinator.create(
            actor=actor, payload=payload, canonical_timestamp=TIMESTAMP
        ).intent
        _accept(instance, owner, coordinator, intent.intent_id, actor)
        assert_matches_cold(label)
        return intent

    first = accept(_change_set(_claim(qualifier="a"), _claim(qualifier="b")), "create")
    first_coord = instance.accepted_coordinate()
    first_gen = seen[0].manifest.pieces[0].mvcc_gen
    pub_db = Path(instance.inspect().storage_directories["projections"]) / "projection.sqlite3"
    first_rows = _rows(pub_db, mvcc_gen=first_gen)
    first_rows.pop("logical_accumulators", None)
    from cruxible_client.contracts.claims import claim_path, parse_claim

    ids_by_qualifier = {
        parse_claim(
            instance.tree_at(first_coord.git_oid)[claim_path(i.claim_id)],
            path=claim_path(i.claim_id),
        ).statement.qualifier: i.claim_id
        for i in first.change_set_claim_identities
    }
    ids = [ids_by_qualifier["a"], ids_by_qualifier["b"]]
    accept(_change_set(_claim(qualifier="a", revises=ids[0], value="done")), "revise")
    accept(_change_set(ClaimRetirementMember(retires=ids[1], reason="was-rescinded")), "retire")
    assert len(seen) == 3
    # Historical generation remains bit-for-bit identical under MVCC temporal views.
    assert _rows(pub_db, mvcc_gen=first_gen) == first_rows


def test_delta_rejects_wrong_successor_before_consuming_artifacts(tmp_path, monkeypatch):
    from cruxible_core.ledger import activation as activation_module

    instance, owner = initialize_local(tmp_path)
    _seed_claim_surface(instance, owner)
    coordinator = _coordinator(instance)
    actor = AuthenticatedActor(actor_id="owner")
    prebuild = activation_module.ActivationPublisher.prebuild

    def wrong(self, bundle, *, base, crash_hook=None):
        bad_base = base.model_copy(update={"git_oid": "0" * 40})
        return prebuild(self, bundle, base=bad_base, crash_hook=crash_hook)

    monkeypatch.setattr(activation_module.ActivationPublisher, "prebuild", wrong)
    before = instance.accepted_coordinate()
    intent = coordinator.create(
        actor=actor, payload=_change_set(_claim()), canonical_timestamp=TIMESTAMP
    ).intent
    with pytest.raises(
        (ProjectionIntegrityError, SettlementIntegrityError), match="base|successor"
    ):
        _accept(instance, owner, coordinator, intent.intent_id, actor)
    assert instance.accepted_coordinate() == before


@pytest.mark.parametrize("parent_state", ["missing", "corrupt"])
def test_parent_recovery_or_refusal_preserves_authority(tmp_path, monkeypatch, parent_state):
    from cruxible_core.indexes.projection import AssemblerRequest, projection_manifest_name
    from cruxible_core.ledger import activation as activation_module

    instance, owner = initialize_local(tmp_path)
    _seed_claim_surface(instance, owner)
    coordinator = _coordinator(instance)
    actor = AuthenticatedActor(actor_id="owner")
    existing = coordinator.create(
        actor=actor,
        payload=_change_set(_claim(qualifier="existing")),
        canonical_timestamp=TIMESTAMP,
    ).intent
    _accept(instance, owner, coordinator, existing.intent_id, actor)
    prebuild = activation_module.ActivationPublisher.prebuild
    stage_inc = activation_module.stage_mvcc_successor
    stage_cold = activation_module.stage_mvcc_cold_successor
    outcomes = []

    def tracked_inc(*args, **kwargs):
        out = stage_inc(*args, **kwargs)
        outcomes.append("incremental" if out is not None else None)
        return out

    def tracked_cold(*args, **kwargs):
        out = stage_cold(*args, **kwargs)
        outcomes.append("cold")
        return out

    def damaged(self, bundle, *, base, crash_hook=None):
        parent_request = AssemblerRequest(
            instance_id=base.instance_id,
            repository_path=base.repository_path,
            git_object_format=base.git_object_format,
            git_oid=base.git_oid,
            semantic_root=base.semantic_root,
            generation_root=base.generation_root,
            compiler_digest=base.compiler.rule_digest,
            schema_version=base.compiler.schema_version,
            output_staging_directory=str(self.publication_directory / ".parent"),
        )
        manifest = self.publication_directory / projection_manifest_name(parent_request)
        if parent_state == "missing":
            manifest.unlink()
        else:
            manifest.chmod(0o600)
            manifest.write_bytes(b"corrupt")
        return prebuild(self, bundle, base=base, crash_hook=crash_hook)

    monkeypatch.setattr(activation_module, "stage_mvcc_successor", tracked_inc)
    monkeypatch.setattr(activation_module, "stage_mvcc_cold_successor", tracked_cold)
    monkeypatch.setattr(activation_module.ActivationPublisher, "prebuild", damaged)
    before = instance.accepted_coordinate()
    intent = coordinator.create(
        actor=actor, payload=_change_set(_claim()), canonical_timestamp=TIMESTAMP
    ).intent
    if parent_state == "corrupt":
        with pytest.raises(ProjectionIntegrityError, match="manifest"):
            _accept(instance, owner, coordinator, intent.intent_id, actor)
        assert instance.accepted_coordinate() == before
    else:
        _accept(instance, owner, coordinator, intent.intent_id, actor)
        assert outcomes == ["cold"]
        assert instance.accepted_coordinate() != before
        recovered = type(instance).open(instance.root, trust_root=instance.trust_root)
        assert recovered.accepted_coordinate() == instance.accepted_coordinate()


def test_unrelated_document_carries_nonempty_citation_relations_without_rebuild(
    tmp_path, monkeypatch
):
    from cruxible_client.contracts.documents import (
        DocumentAuthority,
        DocumentLifecycle,
        DocumentShell,
        render_document,
    )
    from cruxible_core.indexes.serving import bind_current_projection
    from tests.test_indexes.test_resolution_contracts import _accept_tree

    instance, owner = initialize_local(tmp_path)
    _seed_claim_surface(instance, owner)
    coordinator = _coordinator(instance)
    actor = AuthenticatedActor(actor_id="owner")
    intent = coordinator.create(
        actor=actor, payload=_change_set(_claim()), canonical_timestamp=TIMESTAMP
    ).intent
    _accept(instance, owner, coordinator, intent.intent_id, actor)
    publication = Path(instance.inspect().storage_directories["projections"])
    with bind_current_projection(publication, expected=instance.accepted_coordinate()) as handle:
        prior_uses = tuple(
            tuple(row)
            for row in handle._connection.execute(
                "SELECT * FROM citation_uses ORDER BY owner_kind,owner_key,use_key"
            )
        )
        assert prior_uses
    body = instance.store_document_body(b"unrelated document")
    document = DocumentShell(
        identity="document:unrelated",
        document_kind="note",
        title="Unrelated",
        media_type="text/plain",
        body_digest=body.digest,
        authority=DocumentAuthority(required_tier="governed_write"),
        governance_scope=("project:test",),
        lifecycle=DocumentLifecycle(revision=1),
    )
    with monkeypatch.context() as patch:

        def forbidden(*args, **kwargs):
            raise AssertionError("unrelated members cannot require citation reconstruction")

        from cruxible_core.indexes import typed_sqlite

        original_populate = typed_sqlite.populate_citations

        def only_unrelated(connection, sources, **kwargs):
            assert not any(path.startswith("claims/") for path in sources)
            return original_populate(connection, sources, **kwargs)

        patch.setattr(typed_sqlite, "populate_citations", only_unrelated)
        _accept_tree(
            instance,
            owner,
            {
                **instance.tree_at(instance.accepted_coordinate().git_oid),
                "documents/unrelated.json": render_document(document),
            },
            timestamp=TIMESTAMP,
            proposal_name="unrelated-document",
        )
    with bind_current_projection(publication, expected=instance.accepted_coordinate()) as handle:
        assert (
            tuple(
                tuple(row)
                for row in handle._connection.execute(
                    "SELECT * FROM citation_uses ORDER BY owner_kind,owner_key,use_key"
                )
            )
            == prior_uses
        )
        expected = _rows(handle.index_path)
    directory = tmp_path / "cold-oracle"
    directory.mkdir()
    assembler = ProjectionAssembler(
        instance._ledger,
        accepted=instance.accepted_coordinate(),
        publication_directory=directory,
        bodies=instance.body_store(),
        accepted_coordinates_by_sequence=instance._accepted_coordinates_by_sequence(),
    )
    rebuilt = assembler.assemble(
        assembler.request(output_staging_directory=directory / ".stage-cold")
    )
    assert _rows(directory / rebuilt.manifest.pieces[0].name) == expected


def test_warm_citation_successor_reconstructs_only_changed_claims(tmp_path, monkeypatch):
    from cruxible_core.indexes import typed_sqlite

    instance, owner = initialize_local(tmp_path)
    _seed_claim_surface(instance, owner)
    coordinator = _coordinator(instance)
    actor = AuthenticatedActor(actor_id="owner")
    first = coordinator.create(
        actor=actor, payload=_change_set(_claim(qualifier="first")), canonical_timestamp=TIMESTAMP
    ).intent
    _accept(instance, owner, coordinator, first.intent_id, actor)
    before = instance.accepted_coordinate()
    with instance.bind_accepted_projection(before) as handle:
        assert handle._connection.execute("SELECT count(*) FROM citation_uses").fetchone()[0] > 0
    original = typed_sqlite.populate_citations
    selected_sources = []

    def bounded(connection, sources, **kwargs):
        claim_paths = tuple(path for path in sources if path.startswith("claims/"))
        assert len(claim_paths) <= 1
        selected_sources.append(claim_paths)
        return original(connection, sources, **kwargs)

    second = coordinator.create(
        actor=actor, payload=_change_set(_claim(qualifier="second")), canonical_timestamp=TIMESTAMP
    ).intent
    with monkeypatch.context() as patch:
        patch.setattr(typed_sqlite, "populate_citations", bounded)
        _accept(instance, owner, coordinator, second.intent_id, actor)
    assert any(selected_sources)
    with instance.bind_accepted_projection(instance.accepted_coordinate()) as handle:
        assert handle._connection.execute("SELECT count(*) FROM citation_uses").fetchone()[0] > 0
    with instance.bind_accepted_projection(before) as handle:
        assert handle._connection.execute("SELECT count(*) FROM citation_uses").fetchone()[0] > 0
