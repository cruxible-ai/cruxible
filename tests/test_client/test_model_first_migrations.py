"""A selector identifies a ClaimType. Only an explicit successor supplies its value."""

from pathlib import Path
from typing import Annotated, ClassVar, Literal

import pytest
from fastapi.testclient import TestClient

from cruxible_client import Field, Subject
from tests.test_client.test_parity_papercuts_and_based_on import _make_sdk
from tests.test_server.conftest import playbill_http  # noqa: F401


class Record(Subject):
    kind: ClassVar[str] = "sample.record"
    status: Annotated[Literal["open", "closed"], Field(predicate="sample.phase")]
    number: str | None = None


class Successor(Subject):
    kind: ClassVar[str] = "sample.record"
    status: Annotated[Literal["open", "done"], Field(predicate="sample.phase")]
    number: int | None = None


class OrderedRenamedSuccessor(Subject):
    kind: ClassVar[str] = "sample.record"
    phase: Annotated[Literal["open", "done"], Field(predicate="sample.phase", ordered=True)]


class Other(Subject):
    kind: ClassVar[str] = "sample.other"
    status: str


def test_model_migration_and_retirement_match_raw_previews(
    playbill_http: tuple[TestClient, str, Path],  # noqa: F811
    tmp_path: Path,
) -> None:
    client, instance, _ = playbill_http
    cx = _make_sdk(client, instance, tmp_path / "ws")
    with cx.tx(because="Register records") as tx:
        tx.schema(Record)
        tx.put(Record(id="a", status="closed"))

    previews = []
    for args, options in (
        (("sample.phase",), {"members": ("open", "done")}),
        ((Record, "status"), {"members": ("open", "done")}),
        (((Record, "status"),), {"from_model": Successor}),
        (("ClaimType:sample.phase",), {"from_model": Successor}),
    ):
        with cx.tx(because="Preview succession", dry_run=True) as tx:
            tx.migrate_claim_type(
                *args,
                **options,
                allowed_subject_kinds=[Record] if args[0] != "sample.phase" else ["sample.record"],
                dispositions={"closed": "becomes:done"},
            )
        assert tx.receipt and len(tx.receipt.affected_claims) == 1
        previews.append(
            (tx.receipt.resolved["sample.phase"].claim_type, tx.receipt.affected_claims)
        )
    assert all(item == previews[0] for item in previews)
    assert previews[0][0].value.members == ("open", "done")

    with cx.tx(because="Change value", dry_run=True) as tx:
        tx.migrate_claim_type(Record, "number", from_model=Successor)
    assert tx.receipt.resolved["sample.record.number"].claim_type.value.kind == "int"

    # Renamed attribute + Field(ordered=True) resolves identically for string and model selectors.
    ordered_previews = []
    for args in (("sample.phase",), (Record, "status")):
        with cx.tx(because="Preview ordered rename", dry_run=True) as tx:
            tx.migrate_claim_type(
                *args,
                from_model=OrderedRenamedSuccessor,
                dispositions={"closed": "becomes:done"},
            )
        ct = tx.receipt.resolved["sample.phase"].claim_type
        assert ct.value.members == ("open", "done")
        assert ct.value.ordered is True
        ordered_previews.append((ct, tx.receipt.affected_claims))
    assert ordered_previews[0] == ordered_previews[1]

    with pytest.raises(Exception, match="ordered="):
        with cx.tx(because="Reject ordered on non-enum", dry_run=True) as tx:
            tx.migrate_claim_type(Record, "number", from_model=Successor, ordered=True)

    retired = []
    for args in (("sample.phase",), (Record, "status"), ((Record, "status"),)):
        with cx.tx(because="Preview retirement", dry_run=True) as tx:
            tx.retire_claim_type(*args)
        assert tx.receipt.resolved["sample.phase"].action == "retired"
        retired.append(tx.receipt.affected_claims)
    assert retired[0] == retired[1] == retired[2]

    with cx.tx(because="Change members") as tx:
        tx.migrate_claim_type(Record, "status", members=("open", "closed", "extra"))
    with cx.tx(because="Use stale selector for a metadata edit", dry_run=True) as tx:
        tx.migrate_claim_type(Record, "status", description="New wording")
    assert "extra" in tx.receipt.resolved["sample.phase"].claim_type.value.members


def test_invalid_selectors_do_not_stage(
    playbill_http: tuple[TestClient, str, Path],  # noqa: F811
    tmp_path: Path,
) -> None:
    client, instance, _ = playbill_http
    cx = _make_sdk(client, instance, tmp_path / "ws")
    tx = cx.tx(because="Reject invalid migrations")
    for operation in (tx.migrate_claim_type, tx.retire_claim_type):
        with pytest.raises(TypeError, match="Record.*missing.*available fields: status, number"):
            operation((Record, "missing"))
        with pytest.raises(TypeError, match="field name"):
            operation(Record)
        with pytest.raises(TypeError, match="separate field"):
            operation("sample.phase", "status")
    for options in ({"members": ("open",)}, {"value": "string"}):
        with pytest.raises(ValueError, match="from_model"):
            tx.migrate_claim_type(Record, "status", from_model=Successor, **options)
    with pytest.raises(ValueError, match="must declare one field for 'sample.phase'"):
        tx.migrate_claim_type(Record, "status", from_model=Other)
    with pytest.raises(ValueError, match="must declare one field for 'sample.record.number'"):
        tx.migrate_claim_type(Record, "number", from_model=Other)
    with pytest.raises(TypeError, match="Subject subclass"):
        tx.migrate_claim_type("sample.phase", from_model=object)  # type: ignore[arg-type]
    assert not tx._definitions
