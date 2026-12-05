"""End-to-end tests for atomic cx.tx (T-S3), cite(), and plain-value cx.get / cx.list reads."""

from __future__ import annotations

from datetime import UTC, date, datetime
from pathlib import Path
from typing import Annotated, ClassVar, Literal

import pytest
from fastapi.testclient import TestClient

from cruxible_client import (
    ContendedClaimError,
    Cruxible,
    Field,
    Ref,
    Subject,
    TxReceipt,
    TxRefusalError,
    cite,
)
from cruxible_client.transport.http import CruxibleClient
from cruxible_core.runtime.playbill_manager import get_playbill_manager


class Premise(Subject):
    statement: str
    valid: bool = True


class Mitigation(Subject):
    owner: Annotated[str, Field(max_len=64)]
    active: bool


class Decision(Subject):
    status: Literal["active", "waived_temporary", "accepted_risk", "invalidated"]
    note: str | None = None
    decided_on: date | None = None
    depends_on: list[Ref[Premise | Mitigation]] = []


class MintedTicket(Subject):
    minted: ClassVar[bool] = True
    title: str


def _make_sdk(client: TestClient, instance_id: str, workspace: Path) -> Cruxible:
    transport = CruxibleClient(base_url="http://testserver")
    transport._client._client = client  # type: ignore[attr-defined]  # noqa: SLF001
    workspace.mkdir(parents=True, exist_ok=True)
    return Cruxible._from_client(  # noqa: SLF001
        transport,
        instance_id=instance_id,
        workspace=workspace,
        clock=lambda: datetime(2026, 10, 1, 12, tzinfo=UTC),
    )


def _gen_seq(instance_id: str) -> int:
    instance = get_playbill_manager().get(instance_id)
    with instance.accepted_history_reader() as history:
        return int(history.sequence)


def test_atomic_schema_and_value_writes_in_single_proposal_and_plain_reads(
    playbill_http: tuple[TestClient, str, Path], tmp_path: Path
) -> None:
    client, instance_id, _key = playbill_http
    workspace = tmp_path / "ws"
    cx = _make_sdk(client, instance_id, workspace)

    spec = workspace / "spec.md"
    spec.write_text(
        "# Security Policy\n\nAll critical controls require an owner.\nWaivers need review.\n",
        encoding="utf-8",
    )
    ext = tmp_path / "external_report.txt"
    ext.write_text("External audit confirmation 2026.\n", encoding="utf-8")

    gen_before = _gen_seq(instance_id)
    long_statement = "S" * 600  # Exceeds old 256-char cap; succeeds under physical byte bound.

    # T-S3: schema + puts + cross-references land in ONE atomic generation!
    with cx.tx(because="Seed premise, mitigation, and decision atomically") as tx:
        tx.schema(Premise, Mitigation, Decision)
        p1 = tx.put(
            Premise(id="p1", statement=long_statement, valid=True),
            cite=cite("spec.md:3"),
        )
        m01 = tx.put(
            Mitigation(id="m01", owner="secops", active=True),
            cite=cite("spec.md#All critical controls require an owner."),
        )
        d04 = tx.put(
            Decision(
                id="d04",
                status="accepted_risk",
                note="Covered by WAF mitigation",
                decided_on=date(2026, 10, 1),
                depends_on=[p1, m01],
            ),
            cite=[cite("spec.md", section="Security Policy"), cite(ext)],
        )

    assert tx.receipt is not None
    assert isinstance(tx.receipt, TxReceipt)
    assert tx.receipt.status == "accepted"
    assert tx.receipt.definitions > 0
    assert tx.receipt.claims_written >= 7
    assert _gen_seq(instance_id) == gen_before + 1
    assert p1 == "premise/p1" and str(p1) == "premise/p1"
    assert m01 == "mitigation/m01" and d04 == "decision/d04"

    # Plain-value reads via cx.get(Model, id)
    got_p = cx.get(Premise, "p1")
    assert got_p.id == "p1"
    assert got_p.statement == long_statement
    assert got_p.valid is True
    assert got_p.proof("statement") is not None
    assert len(got_p.proof("statement").captures) == 1

    got_d = cx.get(Decision, "d04")
    assert got_d.status == "accepted_risk"
    assert got_d.note == "Covered by WAF mitigation"
    assert got_d.decided_on == date(2026, 10, 1)
    assert sorted(got_d.depends_on) == [Ref("mitigation/m01"), Ref("premise/p1")]
    for dep in got_d.depends_on:
        assert isinstance(dep, Ref)
        assert not str(dep).startswith("subjects/")
    assert len(got_d.proof("status").captures) == 2

    # cx.list(Model, where=...) returns plain typed instances
    listed = cx.list(Decision, where={"status": "accepted_risk"})
    assert [item.id for item in listed] == ["d04"]
    assert listed[0].status == "accepted_risk"
    assert cx.list(Decision, where={"status": "invalidated"}) == []

    # Partial update does NOT clobber omitted fields
    with cx.tx(because="Update decision status only") as tx_upd:
        tx_upd.update(Decision, "d04", status="waived_temporary")
    assert tx_upd.receipt is not None and tx_upd.receipt.status == "accepted"
    after_upd = cx.get(Decision, "d04")
    assert after_upd.status == "waived_temporary"
    assert after_upd.note == "Covered by WAF mitigation"
    assert sorted(after_upd.depends_on) == [Ref("mitigation/m01"), Ref("premise/p1")]

    # Updating list[Ref[...]] retires removed item
    with cx.tx(because="Drop premise dependency") as tx_list:
        tx_list.update(Decision, "d04", depends_on=[m01])
    assert cx.get(Decision, "d04").depends_on == [Ref("mitigation/m01")]

    # Retire one field, then retire subject
    with cx.tx(because="Retire note field") as tx_ret_field:
        tx_ret_field.retire(Decision, "d04", field="note")
    assert cx.get(Decision, "d04").note is None

    # Idempotent tx.schema emits no redundant definitions
    with cx.tx(because="No-op schema recheck") as tx_noop:
        tx_noop.schema(Premise, Mitigation, Decision)
    assert tx_noop.receipt is not None and tx_noop.receipt.status == "unchanged"


def test_tx_accept_never_dry_run_abort_and_refusal_contract(
    playbill_http: tuple[TestClient, str, Path], tmp_path: Path
) -> None:
    client, instance_id, _key = playbill_http
    cx = _make_sdk(client, instance_id, tmp_path / "ws")
    gen_before = _gen_seq(instance_id)

    # dry_run yields would_accept and does not advance head
    with cx.tx(because="Dry run schema and record", dry_run=True) as dry:
        dry.schema(Mitigation)
        dry.put(Mitigation(id="m99", owner="ops", active=True))
    assert dry.receipt is not None and dry.receipt.status == "would_accept"
    assert _gen_seq(instance_id) == gen_before

    # accept="never" creates ONE proposal for schema + values
    with cx.tx(because="Propose schema and record together", accept="never") as prop:
        prop.schema(Mitigation)
        prop.put(Mitigation(id="m99", owner="ops", active=True))
    assert prop.receipt is not None
    assert prop.receipt.status == "proposed"
    assert prop.receipt.proposal_id is not None
    assert _gen_seq(instance_id) == gen_before

    # Exception inside block aborts without writing
    with pytest.raises(RuntimeError, match="boom"):
        with cx.tx(because="Aborted tx") as aborted:
            aborted.schema(Mitigation)
            aborted.put(Mitigation(id="m02", owner="ops", active=False))
            raise RuntimeError("boom")
    assert aborted.receipt is None
    assert _gen_seq(instance_id) == gen_before

    # Refusal always raises typed TxRefusalError (zero silent rc=0 refusals)
    with pytest.raises(TxRefusalError) as exc_info:
        with cx.tx(because="Exceed opt-in Field max_len=64") as bad:
            bad.schema(Mitigation)
            bad.put(Mitigation(id="m03", owner="x" * 100, active=True))
    assert exc_info.value.code == "cruxible.write.value_type_mismatch"
    assert "max_len 64" in str(exc_info.value)


def test_contended_single_valued_field_raises_on_read_and_exposes_conflicts(
    playbill_http: tuple[TestClient, str, Path], tmp_path: Path
) -> None:
    client, instance_id, _key = playbill_http
    cx = _make_sdk(client, instance_id, tmp_path / "ws")

    with cx.tx(because="Seed mitigation") as tx:
        tx.schema(Mitigation)
        tx.put(Mitigation(id="m10", owner="team-a", active=True))

    # Add a contending live claim on owner
    cx.set("mitigation/m10", "owner", "team-b", contend=True, because="Disputed ownership")

    rec = cx.get(Mitigation, "m10")
    assert rec.active is True
    assert "owner" in rec.conflicts
    assert len(rec.conflicts["owner"]) == 2
    assert len(rec.claims("owner")) == 2
    with pytest.raises(ContendedClaimError, match="mitigation/m10#owner"):
        _ = rec.owner


def test_minted_subject_ref_resolves_and_raw_escape_hatch(
    playbill_http: tuple[TestClient, str, Path], tmp_path: Path
) -> None:
    client, instance_id, _key = playbill_http
    cx = _make_sdk(client, instance_id, tmp_path / "ws")

    with cx.tx(because="Create minted ticket and update via raw") as tx:
        tx.schema(MintedTicket)
        t_ref = tx.put(MintedTicket(title="Rotate signing key"))
    assert tx.receipt is not None and tx.receipt.status == "accepted"
    assert not t_ref.pending
    assert t_ref.kind == "minted_ticket"
    assert cx.get(MintedTicket, t_ref).title == "Rotate signing key"

    with cx.tx(because="Update via update_raw escape hatch") as tx_raw:
        tx_raw.update_raw("minted_ticket", t_ref, {"title": "Rotated signing key"})
    assert cx.get(MintedTicket, t_ref).title == "Rotated signing key"


def test_review1b_put_clears_optional_and_many_list_prefix_proof_verdict_dry_run_and_o1_vocab(
    playbill_http: tuple[TestClient, str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review 1B P1 #3, #4, #5, #9, #10, #11 regressions."""
    ws = tmp_path / "ws"
    ws.mkdir(parents=True)
    (ws / "policy.md").write_text("# Policy\n\nTLS is mandatory.\n", encoding="utf-8")
    client, instance_id, _key = playbill_http
    cx = _make_sdk(client, instance_id, ws)

    with cx.tx(because="Seed mitigation and decision with optional note and dep") as tx1:
        tx1.schema(Mitigation, Decision)
        m1 = tx1.put(Mitigation(id="m1", owner="sec", active=True), cite=cite("policy.md:3"))
        d1 = tx1.put(
            Decision(id="d1", status="active", note="old", depends_on=[m1]),
            cite=cite("policy.md:3"),
            based_on=[(m1, "owner")],
        )
    assert tx1.receipt is not None and tx1.receipt.coordinate is not None
    v1_prefix = tx1.receipt.coordinate.git_oid[:12]
    assert d1 == Ref("decision/d1")

    # P1 #5: typed proof(field) verdict and capture contract address match direct claim read.
    read_v1 = cx.get(Decision, "d1")
    proof_view = read_v1.proof("status")
    assert proof_view is not None
    direct_card = cx._get(proof_view.claim_id, "proof", None, None)  # noqa: SLF001
    assert direct_card.proof is not None
    direct_verdict = next(
        f["value"]["verdict"]
        for f in direct_card.proof["facts"]
        if f.get("schema_id") == "cruxible.claim.current_verdict"
    )
    assert proof_view.verdict == direct_verdict
    assert proof_view.verdict != "unknown"
    assert proof_view.verdict != ""
    assert proof_view.captures
    assert proof_view.captures[0].contract_address.startswith("capture-contracts/")

    # P1 #3: tx.put() with note=None and depends_on=[] clears prior values on existing subject.
    with cx.tx(because="Replace decision clearing optional note and dependencies") as tx2:
        tx2.put(
            Decision(id="d1", status="waived_temporary", note=None, depends_on=[]),
            cite=cite("policy.md:3"),
        )
    assert tx2.receipt is not None and tx2.receipt.status == "accepted"
    read_v2 = cx.get(Decision, "d1")
    assert read_v2.status == "waived_temporary"
    assert read_v2.note is None
    assert read_v2.depends_on == []

    # P1 #4: cx.list() with a 12-char historical prefix hydrates at the historical coordinate.
    hist_list = cx.list(Decision, at=v1_prefix)
    assert len(hist_list) == 1
    assert hist_list[0].status == "active"
    assert hist_list[0].note == "old"
    assert hist_list[0].depends_on == [Ref("mitigation/m1")]

    # P1 #9: dry_run=True + accept="never" returns distinct would_await_approval (not proposed).
    cx.refresh()
    with cx.tx(because="Dry run proposal check", dry_run=True, accept="never") as dry_prop:
        dry_prop.update(Decision, "d1", status="active", cite=cite("policy.md:3"))
    assert dry_prop.receipt is not None
    assert dry_prop.receipt.status == "would_await_approval"
    assert dry_prop.receipt.proposal_id is None

    # P1 #11: routine tx.put() and tx.schema() do NOT scan vocabulary via orient.
    def fail_orient(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("tx must use keyed lookups instead of scanning vocabulary via orient")

    monkeypatch.setattr(cx._client, "orient", fail_orient)
    with cx.tx(because="Keyed lookup only") as tx3:
        tx3.schema(Mitigation)
        tx3.put(Mitigation(id="m2", owner="secops", active=False), cite=cite("policy.md:3"))
    assert tx3.receipt is not None and tx3.receipt.status == "accepted"


def test_recheck2b_keyed_put_isolation_reused_ref_and_exact_claim_type_lookup(
    playbill_http, tmp_path: Path
) -> None:
    """Re-Check 2B P1 #3, #10, #11: key-based put reconciliation, cross-tx Ref, exact lookup."""
    ws = tmp_path / "ws"
    ws.mkdir(parents=True)
    (ws / "notes.md").write_text("# Notes\n\nRecord note.\n", encoding="utf-8")
    client, instance_id, _key = playbill_http
    cx = _make_sdk(client, instance_id, ws)

    class KeyedItem(Subject):
        kind: ClassVar[str] = "rc2b.item"
        slug: Annotated[str, Field(key=True)]
        note: str | None = None

    class CompositeItem(Subject):
        kind: ClassVar[str] = "rc2b.comp"
        key: ClassVar[tuple[str, ...]] = ("org", "slug")
        org: str
        slug: str
        note: str | None = None

    class OpsTicket(Subject):
        kind: ClassVar[str] = "ops.ticket"
        name: str

    class PlainTicket(Subject):
        kind: ClassVar[str] = "ticket"
        name: str

    with cx.tx(because="Seed keyed and composite items") as tx1:
        tx1.schema(KeyedItem, CompositeItem, OpsTicket)
        item_a = tx1.put(KeyedItem(slug="a", note="keep-a"), cite=cite("notes.md:3"))
        item_b = tx1.put(KeyedItem(slug="b", note="drop-b"), cite=cite("notes.md:3"))
        tx1.put(
            CompositeItem(org="acme", slug="x", note="drop-comp"),
            cite=cite("notes.md:3"),
        )
        t_ops = tx1.put(OpsTicket(id="t1", name="ops-one"), cite=cite("notes.md:3"))
    assert tx1.receipt is not None and tx1.receipt.status == "accepted"
    assert item_a.id == "a" and item_b.id == "b"

    # P1 #3: passing id="a" with slug="b" must reconcile slug="b", leaving slug="a" untouched.
    with cx.tx(because="Clear note on slug=b and composite item") as tx2:
        tx2.put(KeyedItem(id="a", slug="b", note=None), cite=cite("notes.md:3"))
        tx2.put(CompositeItem(org="acme", slug="x", note=None), cite=cite("notes.md:3"))
    assert tx2.receipt is not None and tx2.receipt.status == "accepted"
    assert cx.get(KeyedItem, "a").note == "keep-a"
    assert cx.get(KeyedItem, "b").note is None
    comp_rows = cx.list(CompositeItem)
    assert len(comp_rows) == 1 and comp_rows[0].note is None

    # P1 #10: reusing an explicit-ID Ref returned by an earlier tx in based_on=(ref, field).
    with cx.tx(because="Reuse prior tx Ref in based_on") as tx3:
        tx3.put(
            OpsTicket(id="t2", name="ops-two"),
            cite=cite("notes.md:3"),
            based_on=[(t_ops, "name")],
        )
    assert tx3.receipt is not None and tx3.receipt.status == "accepted"

    # P1 #11: ops.ticket.name must NOT satisfy exact lookup for distinct ticket.name.
    with cx.tx(because="Register distinct ticket kind despite ops.ticket.name") as tx4:
        tx4.schema(PlainTicket)
    assert tx4.receipt is not None and tx4.receipt.status == "accepted"
    assert tx4.receipt.definitions >= 2
