"""A typed slot uses its model's predicate for pending and accepted references."""

from pathlib import Path
from typing import Annotated, ClassVar

import pytest
from fastapi.testclient import TestClient

from cruxible_client import Field, Ref, Subject
from tests.test_client.test_parity_papercuts_and_based_on import _make_sdk
from tests.test_server.conftest import playbill_http  # noqa: F401


class Entry(Subject):
    kind: ClassVar[str] = "slot.entry"
    title: Annotated[str, Field(predicate="slot.caption")]
    labels: Annotated[list[str], Field(predicate="slot.tags")] = []


class Memo(Subject):
    kind: ClassVar[str] = "slot.memo"
    heading: Annotated[str, Field(predicate="slot.caption")]


def test_typed_slots_across_transaction_boundary(
    playbill_http: tuple[TestClient, str, Path],  # noqa: F811
    tmp_path: Path,
) -> None:
    client, instance, _ = playbill_http
    workspace = tmp_path / "ws"
    cx = _make_sdk(client, instance, workspace)
    with cx.tx(because="Declare shared caption") as tx:
        tx.schema(Entry, Memo)
    with cx.tx(because="Create and pin the shared caption") as tx:
        ref = tx.put(Entry(id="one", title="First"))
        for operation in (tx.rebind, tx.repin):
            with pytest.raises(ValueError, match="pending"):
                operation((ref, "title"))
        with pytest.raises(ValueError, match="pending"):
            cx.set(ref, "title", "Other", because="Too early")
        memo = tx.put(Memo(id="two", heading="Second"), based_on=(ref, "title"))
        assert tx._changes[-1].based_on == (f"{ref._target.created}#slot.caption",)
    assert not ref.pending and not memo.pending

    (workspace / "caption.txt").write_text("First\nSecond\n")
    for source, name in ((ref, "title"), (memo, "heading"), (Ref(Entry, "one"), "title")):
        slot = f"{source.canonical}#slot.caption"
        tx = cx.tx(because="Check every slot form")
        tx.rebind((source, name), file="caption.txt#First")
        tx.rebind(slot, file="caption.txt#First")
        assert tx._changes[-2] == tx._changes[-1]
        tx.repin((source, name))
        tx.repin(slot)
        assert tx._changes[-2] == tx._changes[-1]
        tx.repin(from_upstream=(source, name))
        assert tx._changes[-1].from_upstream == slot
        tx.put(Entry(id="three", title="Third"), based_on=(source, name))
        assert tx._changes[-1].based_on == (slot,)
        before = list(tx._changes)
        for operation in (tx.rebind, tx.repin):
            with pytest.raises(TypeError, match="missing.*available fields"):
                operation((source, "missing"))
        with pytest.raises(TypeError, match="missing.*available fields"):
            tx.put(Entry(id="bad", title="Third"), based_on=(source, "missing"))
        assert tx._changes == before
    raw = Ref("slot.entry", "one")
    tx.repin((raw, "legacy"))
    assert tx._changes[-1].targets == ("slot.entry/one#legacy",)
    tx.rebind((raw, "legacy"), file="caption.txt#First")
    assert tx._changes[-1].target == "slot.entry/one#legacy"
    tx.put(Entry(id="four", title="Fourth"), based_on=(raw, "legacy"))
    assert tx._changes[-1].based_on == ("slot.entry/one#legacy",)

    cx.set(ref, "title", "Revised", because="Revise caption")
    cx.add(ref, (Entry, "labels"), "new", because="Classify", based_on=(memo, "heading"))
    result = cx.get(Entry, ref)
    memo_read = cx.get(Memo, memo)
    assert result.title == "Revised" and result.labels == ["new"]

    # (SubjectInstance, field) works identically to (Ref, field) across tx.put, tx.update,
    # cx.set, and cx.add, resolving custom Field(predicate=...) and refusing unknown fields
    # or unpersisted Subjects without an id.
    tx_inst = cx.tx(because="Pin from read Subject instances")
    tx_inst.put(Entry(id="five", title="Fifth"), based_on=[(memo_read, "heading")])
    assert tx_inst._changes[-1].based_on == (f"{memo.canonical}#slot.caption",)
    tx_inst.update(Entry, "one", {"title": "Updated"}, based_on=(memo_read, "heading"))
    assert tx_inst._changes[-1].based_on == (f"{memo.canonical}#slot.caption",)
    with pytest.raises(TypeError, match="Memo.*missing.*available fields"):
        tx_inst.put(Entry(id="bad2", title="Bad"), based_on=(memo_read, "missing"))
    with pytest.raises(ValueError, match="no id yet"):
        tx_inst.put(Entry(id="bad3", title="Bad"), based_on=(Memo(heading="Unsaved"), "heading"))
    with pytest.raises(ValueError, match="bare Memo"):
        tx_inst.put(Entry(id="bad4", title="Bad"), based_on=memo_read)
    with pytest.raises(TypeError, match="str"):
        tx_inst.put(Entry(id="bad5", title="Bad"), based_on=(memo_read, 42))

    cx.set(
        ref, "title", "FromSubject", based_on=[(memo_read, "heading")], because="Set via Subject"
    )
    cx.add(ref, "labels", "subj-pin", based_on=(memo_read, "heading"), because="Add via Subject")
    updated = cx.get(Entry, ref)
    assert updated.title == "FromSubject" and "subj-pin" in updated.labels
    with pytest.raises(TypeError, match="based_on requires"):
        cx.set(ref, "title", "Nope", based_on=memo_read, because="Reject bare Subject")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="Memo.*missing.*available fields"):
        cx.set(ref, "title", "Nope", based_on=(memo_read, "missing"), because="Reject unknown")
    with pytest.raises(ValueError, match="no id yet"):
        cx.set(
            ref,
            "title",
            "Nope",
            based_on=[(Memo(heading="Unsaved"), "heading")],
            because="Reject unsaved",
        )

    with pytest.raises(TypeError, match="Entry.*missing"):
        tx.retire(Entry, "one", "missing")
    for bad_pin in (
        (raw, 42),
        (raw, ref),
        (ref, "title", "extra"),
    ):
        with pytest.raises(TypeError):
            cx.set(ref, "title", "Nope", based_on=bad_pin, because="Reject bad pin")  # type: ignore[arg-type]
        with pytest.raises(TypeError):
            cx.set(ref, "title", "Nope", based_on=[bad_pin], because="Reject bad pin")  # type: ignore[list-item]
    with pytest.raises(TypeError):
        cx.set(
            ref,
            "title",
            "Nope",
            based_on=[("slot.entry/one", "title")],  # type: ignore[list-item]
            because="Reject bad pin",
        )
