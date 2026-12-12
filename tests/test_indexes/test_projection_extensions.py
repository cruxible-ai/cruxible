"""PB-B additive fact registry and canonical logical export tests."""

from __future__ import annotations

import hashlib
import shutil
import sqlite3
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

import pytest

from cruxible_client.contracts.errors import ProjectionFormatError
from cruxible_client.contracts.projection_extensions import (
    ProjectionExtensionRegistry,
    ProjectionFact,
    ProjectionFactDeclaration,
    current_extension_registry,
    normalize_projection_value,
)
from cruxible_core.compiler.assembler import ProjectionAssembler
from cruxible_core.indexes.sqlite import (
    canonical_logical_export,
    projection_logical_digest,
)
from tests.core_support._projection_support import (
    MemoryLedger,
    accepted_coordinate,
    subject_bytes,
)


def _build(
    tmp_path: Path,
    tree: dict[str, bytes],
    *,
    name: str,
    oid_seed: str,
):
    repository = MemoryLedger(tmp_path / f"repository-{name}", tree, oid_seed=oid_seed)
    publication = tmp_path / f"published-{name}"
    publication.mkdir()
    assembler = ProjectionAssembler(
        repository,
        accepted=accepted_coordinate(repository, generation_byte=("2" if name == "a" else "3") * 2),
        publication_directory=publication,
    )
    result = assembler.assemble(
        assembler.request(output_staging_directory=publication / f".stage-{name}")
    )
    return assembler, result


def test_projection_value_normalization_is_closed_and_explicit() -> None:
    assert normalize_projection_value(Decimal("1.2300")) == {"$decimal": "1.23"}
    assert normalize_projection_value({"$decimal": "-0.000"}) == {"$decimal": "0"}
    assert normalize_projection_value(datetime(2026, 8, 11, 12, 30, tzinfo=timezone.utc)) == {
        "$timestamp": "2026-08-11T12:30:00Z"
    }
    assert normalize_projection_value({"$timestamp": "2026-08-11T08:30:00-04:00"}) == {
        "$timestamp": "2026-08-11T12:30:00Z"
    }
    assert normalize_projection_value({"$digest": "sha256:" + "a" * 64}) == {
        "$digest": "sha256:" + "a" * 64
    }
    assert normalize_projection_value({"$path": "subjects/project.work_item/one.json"}) == {
        "$path": "subjects/project.work_item/one.json"
    }
    assert normalize_projection_value({"$name": "fixture.one"}) == {"$name": "fixture.one"}
    assert list(normalize_projection_value({"z": 1, "a": 2})) == ["a", "z"]

    for refused in (1.5, float("nan"), (1, 2), {"$unknown": "value"}):
        with pytest.raises(ProjectionFormatError):
            normalize_projection_value(refused)


def test_duplicate_extension_fact_refuses_at_registry_boundary() -> None:
    registry = current_extension_registry()
    fact = ProjectionFact(
        schema_id="cruxible.subject.identity",
        schema_version=1,
        subject_identity="one",
        fact_key="value",
        value=1,
    )
    with pytest.raises(ProjectionFormatError, match="duplicate projection fact"):
        registry.validate((fact, fact), classification="semantic")


def test_registry_can_carry_additive_versions_but_refuses_undeclared_version() -> None:
    registry = ProjectionExtensionRegistry(
        (
            ProjectionFactDeclaration(
                schema_id="test.versioned",
                schema_version=1,
                classification="semantic",
            ),
            ProjectionFactDeclaration(
                schema_id="test.versioned",
                schema_version=2,
                classification="semantic",
            ),
        )
    )
    version_two = ProjectionFact(
        schema_id="test.versioned",
        schema_version=2,
        subject_identity="one",
        fact_key="value",
        value=None,
    )
    assert registry.validate((version_two,), classification="semantic") == (version_two,)
    with pytest.raises(ProjectionFormatError, match="expected one of 1, 2"):
        registry.validate(
            (version_two.model_copy(update={"schema_version": 3}),),
            classification="semantic",
        )


def test_semantic_fact_change_changes_logical_digest(tmp_path: Path) -> None:
    _assembler_a, result_a = _build(
        tmp_path,
        {"subjects/project.work_item/one.json": subject_bytes("one")},
        name="a",
        oid_seed="a",
    )
    _assembler_b, result_b = _build(
        tmp_path,
        {"subjects/project.work_item/one.json": subject_bytes("one", retired=True)},
        name="b",
        oid_seed="b",
    )
    assert result_a.logical_digest != result_b.logical_digest


def test_tree_and_fact_row_iteration_order_do_not_change_logical_digest(tmp_path: Path) -> None:
    first = subject_bytes("first")
    second = subject_bytes("second")
    _assembler_a, result_a = _build(
        tmp_path,
        {
            "subjects/project.work_item/second.json": second,
            "subjects/project.work_item/first.json": first,
        },
        name="a",
        oid_seed="order-a",
    )
    _assembler_b, result_b = _build(
        tmp_path,
        {
            "subjects/project.work_item/first.json": first,
            "subjects/project.work_item/second.json": second,
        },
        name="b",
        oid_seed="order-b",
    )
    assert result_a.logical_digest == result_b.logical_digest


def test_logical_export_is_independent_of_sqlite_page_layout(tmp_path: Path) -> None:
    _assembler, result = _build(
        tmp_path,
        {"subjects/project.work_item/one.json": subject_bytes("one")},
        name="a",
        oid_seed="layout",
    )
    original = Path(result.manifest_path).parent / result.manifest.pieces[0].name
    repacked = tmp_path / "repacked.sqlite"
    shutil.copyfile(original, repacked)
    connection = sqlite3.connect(repacked)
    try:
        connection.execute("PRAGMA page_size=8192")
        connection.execute("VACUUM")
    finally:
        connection.close()

    assert (
        hashlib.sha256(original.read_bytes()).hexdigest()
        != hashlib.sha256(repacked.read_bytes()).hexdigest()
    )
    assert canonical_logical_export(original) == canonical_logical_export(repacked)
    assert projection_logical_digest(original) == projection_logical_digest(repacked)


def test_assembler_implementation_is_nonlogical_build_metadata(tmp_path: Path) -> None:
    _assembler, result = _build(
        tmp_path,
        {"subjects/project.work_item/one.json": subject_bytes("one")},
        name="a",
        oid_seed="assembler-metadata",
    )
    original = Path(result.manifest_path).parent / result.manifest.pieces[0].name
    alternate = tmp_path / "alternate-assembler.sqlite3"
    shutil.copyfile(original, alternate)
    connection = sqlite3.connect(alternate)
    try:
        connection.execute(
            "UPDATE generations SET assembler_implementation = 'rust-parity' WHERE mvcc_gen = 0"
        )
        connection.commit()
    finally:
        connection.close()

    exported = canonical_logical_export(original)
    compiler_table = next(
        table for table in exported["tables"] if table["name"] == "compiler_coordinates"
    )
    assert compiler_table["rows"][0][1] == 1
    assert all(table["name"] != "assembler_metadata" for table in exported["tables"])
    assert canonical_logical_export(alternate) == exported
    assert projection_logical_digest(alternate) == projection_logical_digest(original)
    assert original.read_bytes() != alternate.read_bytes()


@pytest.mark.parametrize(
    "raw",
    [
        None,
        True,
        3,
        "e\u0301",
        Decimal("1.2300"),
        {"$timestamp": "2026-08-11T08:30:00-04:00"},
        {"$digest": "sha256:" + "a" * 64},
        {"z": [{"a": "e\u0301"}, {"$decimal": "-0.00"}], "a": 1},
    ],
)
def test_carried_projection_subtrees_equal_cold_normalization(raw):
    from cruxible_client.contracts.projection_extensions import normalized_projection_value

    carried = normalized_projection_value(raw)
    assert normalize_projection_value(
        {"one": carried, "two": [carried]}
    ) == normalize_projection_value({"one": raw, "two": [raw]})


def test_carried_projection_subtrees_own_their_values_and_normalize_once(monkeypatch):
    from cruxible_client.contracts import projection_extensions as module

    raw = {"array": [{"value": "e\u0301"}]}
    carried = module.normalized_projection_value(raw)
    expected = module.normalize_projection_value(raw)
    raw["array"][0]["value"] = "changed"
    calls = []
    normalize = module.normalize_projection_value

    def counted(value, **kwargs):
        calls.append(value)
        return normalize(value, **kwargs)

    monkeypatch.setattr(module, "normalize_projection_value", counted)
    result = module.normalize_projection_value({"one": carried, "two": carried})
    assert result == {"one": expected, "two": expected}
    assert len(calls) == 3  # container and two carried roots; no subtree walks
    with pytest.raises(TypeError):
        result["one"]["array"][0]["value"] = "changed"
    with pytest.raises(TypeError):
        result["one"]["array"].append("changed")
    for refused in (1.5, {"$unknown": "value"}, {"$digest": "bad"}):
        with pytest.raises(ProjectionFormatError):
            module.normalized_projection_value(refused)


def test_normalized_carriers_stay_owned_after_copy_and_pickle():
    import copy
    import pickle
    from dataclasses import replace

    from cruxible_client.contracts.projection_extensions import normalized_projection_value

    carried = normalized_projection_value({"nested": [{"value": "original"}]})
    for restored in (
        copy.copy(carried),
        copy.deepcopy(carried),
        pickle.loads(pickle.dumps(carried)),
    ):
        value = normalize_projection_value(restored)
        assert value == {"nested": [{"value": "original"}]}
        with pytest.raises(TypeError):
            value["nested"][0]["value"] = "changed"
    with pytest.raises(ProjectionFormatError):
        replace(carried, value=1.5)


@pytest.mark.parametrize(
    "identity",
    [
        "Claim:CLM-" + "a" * 32,
        "Subject:project.work_item/wi-42",
        "Thing:a:b/c",
        "Bad Kind:name",
        "Thing:a//b",
        "Thing:trailing/",
        "Thing:e\u0301",
    ],
)
def test_fact_identity_validation_equals_the_full_identity_contract(identity):
    from cruxible_client.contracts.artifacts import parse_artifact_identity

    values = dict(
        schema_id="test.identity",
        schema_version=1,
        subject_identity=identity,
        fact_key="value",
        value=None,
    )
    try:
        expected = parse_artifact_identity(identity)
    except ValueError:
        with pytest.raises((ValueError, ProjectionFormatError)):
            ProjectionFact(**values)
    else:
        assert ProjectionFact(**values).subject_identity == expected.qualified
