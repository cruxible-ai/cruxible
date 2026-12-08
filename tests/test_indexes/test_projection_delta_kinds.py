"""Every newly delta-built member kind's successor equals cold reconstruction (perf B10).

Each test accepts one kind through the ordinary activation path while every
delta-built successor projection is rebuilt cold beside it and compared row
for row, by logical digest and by row counts.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from cruxible_client.contracts.artifacts import ArtifactIdentity
from cruxible_client.contracts.subjects import SubjectShell, render_subject, subject_path
from cruxible_core.compiler.assembler import ProjectionAssembler
from tests.core_support._support import initialize_local

TIMESTAMP = "2026-08-28T15:01:00.000000Z"


def _world(tmp_path: Path) -> Path:
    world = tmp_path / "world"
    world.mkdir()
    return world


def _rows(path: Path) -> dict[str, list[tuple[object, ...]]]:
    from tests.test_indexes.test_projection_delta import _rows as logical_rows

    return logical_rows(path)


@pytest.fixture
def delta_kinds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> set[str]:
    """The member kinds of every delta-built successor, each checked against a cold build."""
    from cruxible_core.indexes.projection import AcceptedCoordinate
    from cruxible_core.ledger import activation as activation_module
    from cruxible_core.runtime import instance as instance_module

    kinds: set[str] = set()
    pending: dict[str, tuple[frozenset[str], object, object, object, dict[int, object]]] = {}
    staged_hits = [0]
    stage = instance_module.stage_mvcc_successor
    prebuild = instance_module._MVCCActivationPublisher.prebuild
    publish = activation_module.publish_serving_manifest
    counter = [0]

    def counted_stage(*args, **kwargs):  # type: ignore[no-untyped-def]
        out = stage(*args, **kwargs)
        if out is not None:
            staged_hits[0] += 1
        return out

    def checked_prebuild(self, bundle, *, base, crash_hook=None):  # type: ignore[no-untyped-def]
        before = staged_hits[0]
        result = prebuild(self, bundle, base=base, crash_hook=crash_hook)
        if staged_hits[0] > before:
            coord = bundle.projection_coordinate(base=base)
            coords = dict(self.accepted_coordinates_by_sequence)
            coords.setdefault(
                bundle.record.sequence - 1,
                AcceptedCoordinate(
                    git_oid=base.git_oid,
                    semantic_root=base.semantic_root,
                    generation_root=base.generation_root,
                    compiler_digest=base.compiler.rule_digest,
                ),
            )
            coords[bundle.record.sequence] = AcceptedCoordinate(
                git_oid=coord.git_oid,
                semantic_root=coord.semantic_root,
                generation_root=coord.generation_root,
                compiler_digest=coord.compiler.rule_digest,
            )
            pending[result.git_oid] = (
                frozenset(member.artifact_kind for member in bundle.record.members),
                self.ledger,
                self.bodies,
                base,
                coords,
            )
        return result

    def checked_publish(publication_directory, result, *, crash_hook=None):  # type: ignore[no-untyped-def]
        serving = publish(publication_directory, result, crash_hook=crash_hook)
        info = pending.pop(result.git_oid, None)
        if info is None:
            return serving
        member_kinds, ledger, bodies, base, coords = info
        counter[0] += 1
        directory = tmp_path / f"cold-{counter[0]}"
        directory.mkdir()
        accepted_coord = base.model_copy(
            update={
                "git_oid": result.git_oid,
                "semantic_root": result.semantic_root,
                "generation_root": result.generation_root,
            }
        )
        cold = ProjectionAssembler(
            ledger,
            accepted=accepted_coord,
            publication_directory=directory,
            bodies=bodies,
            accepted_coordinates_by_sequence=coords,
        )
        rebuilt = cold.assemble(cold.request(output_staging_directory=directory / ".stage-cold"))
        assert result.logical_digest == rebuilt.logical_digest
        assert result.row_counts == rebuilt.row_counts
        assert _rows(Path(publication_directory) / "projection.sqlite3") == _rows(
            directory / rebuilt.manifest.pieces[0].name
        )
        kinds.update(member_kinds)
        return serving

    monkeypatch.setattr(instance_module, "stage_mvcc_successor", counted_stage)
    monkeypatch.setattr(instance_module._MVCCActivationPublisher, "prebuild", checked_prebuild)
    monkeypatch.setattr(activation_module, "publish_serving_manifest", checked_publish)
    return kinds


def test_a_subject_kind_successor_equals_cold(tmp_path: Path, delta_kinds: set[str]) -> None:
    from tests.test_indexes.test_resolution_contracts import _accept_tree

    instance, owner = initialize_local(_world(tmp_path))
    tree = instance.tree_at(instance.accepted_coordinate().git_oid)
    tree[subject_path("delta.kind", "one")] = render_subject(
        SubjectShell(
            identity=ArtifactIdentity(kind="Subject", name="delta.kind/one"),
            subject_kind="delta.kind",
            subject_id="one",
        )
    )
    _accept_tree(instance, owner, tree, timestamp=TIMESTAMP, proposal_name="subject-kind")
    assert "subject-kind" in delta_kinds


def test_an_open_procedure_and_exact_line_successors_equal_cold(
    tmp_path: Path, delta_kinds: set[str]
) -> None:
    from tests.support.operation_world import (
        author_line,
        author_procedure,
        operation_build,
        slotted_spec,
        world,
    )

    instance = world(_world(tmp_path), operation_build())
    author_procedure(instance, slotted_spec())
    author_line(instance)
    assert {"procedure", "line"} <= delta_kinds


def test_a_resolution_contract_successor_equals_cold(tmp_path: Path, delta_kinds: set[str]) -> None:
    from tests.test_procedures.test_independent_resolution_contracts import (
        accept_contract,
        contract_world,
    )

    instance, owner, contract = contract_world(_world(tmp_path))
    accept_contract(instance, owner, contract)
    assert "resolution-contract" in delta_kinds


def test_an_attestation_successor_equals_cold(tmp_path: Path, delta_kinds: set[str]) -> None:
    from cruxible_client.contracts.accepted_attestations import (
        attestation_path,
        render_accepted_attestation,
    )
    from cruxible_client.contracts.claim_attestations import claim_attestation_v2_envelope_digest
    from tests.test_claims.test_claim_attestation_service import RECORDED_AT, _request
    from tests.test_claims.test_claim_type_migrations import _accepted_claim_world
    from tests.test_indexes.test_resolution_contracts import _accept_tree

    world = _world(tmp_path)
    instance, claim_id, owner = _accepted_claim_world(world)
    record = _request(
        instance, owner, claim_id, world, stance="support", attested_at=RECORDED_AT
    ).attestation
    tree = instance.tree_at(instance.accepted_coordinate().git_oid)
    tree[attestation_path(claim_attestation_v2_envelope_digest(record))] = (
        render_accepted_attestation(record)
    )
    _accept_tree(instance, owner, tree, timestamp=TIMESTAMP, proposal_name="attestation")
    assert "attestation" in delta_kinds


def test_an_exhaust_promotion_successor_equals_cold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, delta_kinds: set[str]
) -> None:
    from tests.test_exhaust import test_exhaust_promotions as promotions

    promotions.test_promotion_passes_proposal_replay_and_projects_canonical_output(
        _world(tmp_path), monkeypatch
    )
    assert "exhaust-promotion" in delta_kinds


def test_a_trigger_successor_equals_cold(tmp_path: Path, delta_kinds: set[str]) -> None:
    from tests.test_procedures.test_procedure_settlement_delivery import settle_world

    settle_world(_world(tmp_path), capture_triggered=True)
    assert "trigger" in delta_kinds


def test_revisions_timestamps_and_coordinates_read_one_path_index() -> None:
    """The per-path member index answers what scanning every record's members did."""

    from types import SimpleNamespace

    from cruxible_core.compiler import projection_artifacts as artifacts

    def member(path: str, digest: str | None):  # type: ignore[no-untyped-def]
        return SimpleNamespace(path=path, candidate_artifact_digest=digest)

    records = tuple(
        (
            f"changesets/cs-{sequence:020d}.json",
            SimpleNamespace(
                sequence=sequence,
                members=members,
                candidate=SimpleNamespace(timestamp=f"2026-08-{sequence:02d}T00:00:00.000000Z"),
                law_evidence=(SimpleNamespace(path="a", result={"sequence": sequence}),),
            ),
        )
        for sequence, members in (
            (1, (member("a", "d1"), member("b", None))),
            (2, (member("a", "d2"),)),
            (3, (member("b", "d3"), member("a", "d2"))),
            (4, (member("c", "d4"),)),
        )
    )

    def scanned_revision(path, artifact_digest):  # type: ignore[no-untyped-def]
        history = tuple(
            item for _path, record in records for item in record.members if item.path == path
        )
        if any(item.candidate_artifact_digest == artifact_digest for item in history):
            return len(history)
        return len(history) + 1

    coordinates = {sequence: f"coordinate-{sequence}" for sequence in range(1, 5)}
    for path, digest in (
        ("a", "d2"),
        ("a", "d1"),
        ("a", "dz"),
        ("b", "d0"),
        ("b", "d3"),
        ("c", "d4"),
        ("z", "d9"),
    ):
        assert artifacts.projected_revision(
            records, path=path, artifact_digest=digest
        ) == scanned_revision(path, digest)
        newest = next(
            (
                record
                for _path, record in reversed(records)
                if any(
                    item.path == path and item.candidate_artifact_digest == digest
                    for item in record.members
                )
            ),
            None,
        )
        assert artifacts._accepted_artifact_coordinate(
            records, path=path, artifact_digest=digest, coordinates_by_sequence=coordinates
        ) == (None if newest is None else coordinates[newest.sequence])
        stamp = artifacts._accepted_artifact_timestamp(records, path=path, artifact_digest=digest)
        assert (stamp is None) == (newest is None)
        if newest is not None:
            assert stamp is not None and stamp.day == newest.sequence
