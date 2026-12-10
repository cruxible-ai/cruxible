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


def test_tx_rebind_unit_validation_and_receipt_summary(
    playbill_http: tuple[TestClient, str, Path], tmp_path: Path
) -> None:
    """Unit validation for tx.rebind() target/evidence combinations and TxReceipt summary."""
    from cruxible_client.authoring.sdk_types import ClaimRef
    from cruxible_client.contracts.write import RebindChange, SelfEvidence, SlotRef

    receipt = TxReceipt(status="accepted", claims_rebound=3)
    assert receipt.claims_rebound == 3
    assert "rebound=3" in receipt.summary()

    client, instance_id, _key = playbill_http
    ws = tmp_path / "ws_unit"
    cx = _make_sdk(client, instance_id, ws)
    (ws / "spec.md").write_text("# Spec\n\nRule line.\n", encoding="utf-8")

    tx = cx.tx(because="Validate tx.rebind inputs", dry_run=True)
    with pytest.raises(ValueError, match="target or from_capture"):
        tx.rebind(file="spec.md:3")
    with pytest.raises(ValueError, match="target or from_capture"):
        tx.rebind("CLM-0123456789ab", from_capture="CAP-0123456789ab", capture="CAP-fedcba987654")
    with pytest.raises(ValueError, match="not both"):
        tx.rebind("CLM-0123456789ab", cite=cite("spec.md:3"), file="spec.md:3")
    with pytest.raises(ValueError, match="not both"):
        tx.rebind("CLM-0123456789ab", cite=cite("spec.md:3"), snapshot_replace=True)
    with pytest.raises(ValueError, match="single citation"):
        tx.rebind("CLM-0123456789ab", cite=[cite("spec.md:3")])  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="requires file, section, snapshot, or capture"):
        tx.rebind("CLM-0123456789ab", cite=SelfEvidence(self="own words"))
    with pytest.raises(TypeError, match="tx.rebind\\(\\) target"):
        tx.rebind(123, file="spec.md:3")  # type: ignore[arg-type]

    # Valid target shapes append RebindChange entries cleanly.
    tx.rebind("CLM-0123456789ab", cite=cite("spec.md:3"))
    tx.rebind(ClaimRef(address="CLM-abcdef012345", coordinate=cx.coordinate), file="spec.md:3")
    tx.rebind(SlotRef(subject="mitigation/m1", field="owner"), section="spec.md#Spec")
    tx.rebind((Ref("mitigation", "m2"), "owner"), cite=cite("spec.md#Rule line."))
    tx.rebind(from_capture="CAP-0123456789ab", capture="CAP-fedcba987654")
    assert len(tx._changes) == 5  # noqa: SLF001
    assert all(isinstance(ch, RebindChange) for ch in tx._changes)  # noqa: SLF001


def test_tx_rebind_batches_multiple_rebinds_atomically_and_clears_drift(
    playbill_http: tuple[TestClient, str, Path], tmp_path: Path
) -> None:
    """Multiple tx.rebind() calls batch into one proposal (dry_run, never, if_allowed)."""
    from cruxible_client.authoring.signing import LocalEd25519ApprovalSigner
    from cruxible_client.contracts.attestations import ApprovalStatement

    client, instance_id, reviewer_key_path = playbill_http
    ws = tmp_path / "ws_rebind"
    cx = _make_sdk(client, instance_id, ws)
    policy = ws / "policy.md"
    policy.write_text(
        "# Policy\n\n"
        "Alpha control owner is secops.\n"
        "Beta control owner is platform.\n"
        "Gamma control owner is infra.\n",
        encoding="utf-8",
    )

    with cx.tx(because="Seed three mitigations backed by policy.md") as seed_tx:
        seed_tx.schema(Mitigation)
        r1 = seed_tx.put(
            Mitigation(id="m1", owner="secops", active=True),
            cite=cite("policy.md:3"),
        )
        seed_tx.put(
            Mitigation(id="m2", owner="platform", active=True),
            cite=cite("policy.md#Beta control owner is platform."),
        )
        r3 = seed_tx.put(
            Mitigation(id="m3", owner="infra", active=True),
            cite=cite("policy.md", section="Policy"),
        )
    assert seed_tx.receipt is not None and seed_tx.receipt.status == "accepted"

    m1_owner_claim = cx.get(Mitigation, "m1").proof("owner")
    m2_owner_claim = cx.get(Mitigation, "m2").proof("owner")
    m3_owner_claim = cx.get(Mitigation, "m3").proof("owner")
    assert m1_owner_claim is not None and m2_owner_claim is not None and m3_owner_claim is not None

    # Edit policy.md so every cited span drifts.
    policy.write_text(
        "# Policy\n\n"
        "Updated header preamble line.\n"
        "Alpha control owner is secops (v2).\n"
        "Beta control owner is platform (v2).\n"
        "Gamma control owner is infra (v2).\n",
        encoding="utf-8",
    )
    drifted_before = [item for item in cx.next().items if item.reason == "citation_drifted"]
    assert len(drifted_before) >= 6

    # 1. dry_run=True previews all batched rebinds without advancing head.
    gen_before = _gen_seq(instance_id)
    with cx.tx(because="Dry-run batched rebind", dry_run=True) as dry_tx:
        dry_tx.rebind(m1_owner_claim, cite=cite("policy.md:4"))
        dry_tx.rebind(m2_owner_claim.claim, file="policy.md#Beta control owner is platform (v2).")
        dry_tx.rebind((r3, "owner"), section="policy.md#Policy")
    assert dry_tx.receipt is not None
    assert dry_tx.receipt.status == "would_accept"
    assert dry_tx.receipt.claims_rebound == 3
    assert dry_tx.receipt.proposal_id is None
    assert _gen_seq(instance_id) == gen_before

    # 2. accept="never" batches all 6 drifted claims + a mixed update into ONE single proposal.
    m1_active_claim = cx.get(Mitigation, "m1").proof("active")
    m2_active_claim = cx.get(Mitigation, "m2").proof("active")
    m3_active_claim = cx.get(Mitigation, "m3").proof("active")
    assert (
        m1_active_claim is not None and m2_active_claim is not None and m3_active_claim is not None
    )

    with cx.tx(because="Batch drifted rebinds plus update in one proposal", accept="never") as p_tx:
        p_tx.rebind(m1_owner_claim, cite=cite("policy.md:4"))
        p_tx.rebind(m2_owner_claim.claim, file="policy.md#Beta control owner is platform (v2).")
        p_tx.rebind(m2_active_claim.claim, file="policy.md#Beta control owner is platform (v2).")
        p_tx.rebind((r3, "owner"), section="policy.md#Policy")
        p_tx.rebind(m3_active_claim, section="policy.md#Policy")
        p_tx.update(Mitigation, r1, active=False, cite=cite("policy.md:4"))
    assert p_tx.receipt is not None
    assert p_tx.receipt.status == "proposed"
    assert p_tx.receipt.proposal_id is not None
    assert p_tx.receipt.claims_rebound == 5
    assert p_tx.receipt.claims_written == 1
    assert "rebound=5" in p_tx.receipt.summary()
    assert _gen_seq(instance_id) == gen_before

    # Approve and activate that single proposal; head advances by 1 and all drift clears.
    from cruxible_core.governance.keys import public_key_hex_from_private_file

    signer = LocalEd25519ApprovalSigner.open(
        signer_id="reviewer",
        private_key_path=reviewer_key_path,
        expected_public_key=public_key_hex_from_private_file(reviewer_key_path),
        forbidden_roots=(),
    )

    def _sign_reviewer(stmt: dict[str, object]) -> dict[str, object]:
        return signer.sign(ApprovalStatement.model_validate(stmt)).model_dump(mode="json")

    cx._client.approve_proposal(
        instance_id,
        p_tx.receipt.proposal_id,
        signer_id="reviewer",
        signer=_sign_reviewer,
        workspace=ws,
    )
    assert _gen_seq(instance_id) == gen_before + 1
    assert cx.get(Mitigation, "m1").active is False
    assert [item for item in cx.next().items if item.reason == "citation_drifted"] == []

    # 3. accept="if_allowed" batches rebinds + a new put atomically into ONE accepted generation.
    policy.write_text(
        "# Policy\n\n"
        "Third revision header.\n"
        "Alpha control owner is secops (v3).\n"
        "Beta control owner is platform (v3).\n"
        "Gamma control owner is infra (v3).\n"
        "Delta control owner is sre (v3).\n",
        encoding="utf-8",
    )
    drifted_v3 = [item for item in cx.next().items if item.reason == "citation_drifted"]
    assert len(drifted_v3) == 6

    gen_v3 = _gen_seq(instance_id)
    with cx.tx(because="Accept batched rebinds and new mitigation in one generation") as ok_tx:
        for mid, target_cite in (
            ("m1", cite("policy.md:4")),
            ("m2", cite("policy.md#Beta control owner is platform (v3).")),
            ("m3", cite("policy.md", section="Policy")),
        ):
            rec = cx.get(Mitigation, mid)
            for fname in ("owner", "active"):
                proof = rec.proof(fname)
                assert proof is not None
                ok_tx.rebind(proof, cite=target_cite)
        ok_tx.put(
            Mitigation(id="m4", owner="sre", active=True),
            cite=cite("policy.md:7"),
        )
    assert ok_tx.receipt is not None
    assert ok_tx.receipt.status == "accepted"
    assert ok_tx.receipt.claims_rebound == 6
    assert ok_tx.receipt.claims_written == 2
    assert "rebound=6" in ok_tx.receipt.summary()
    assert _gen_seq(instance_id) == gen_v3 + 1
    assert cx.get(Mitigation, "m4").owner == "sre"
    assert [item for item in cx.next().items if item.reason == "citation_drifted"] == []


def test_tx_repin_batches_atomically_and_enforces_safety_invariants(
    playbill_http: tuple[TestClient, str, Path], tmp_path: Path
) -> None:
    """tx.repin() batches with tx.update() and tx.rebind() under all Astra Run 4 repin laws."""
    client, instance_id, reviewer_key_path = playbill_http
    ws = tmp_path / "ws"
    ws.mkdir(parents=True, exist_ok=True)
    p1_file = ws / "p1.md"
    p1_file.write_text("# P1\n\nHost check holds (v1).\n", encoding="utf-8")
    p2_file = ws / "p2.md"
    p2_file.write_text("# P2\n\nUnrelated control holds (v1).\n", encoding="utf-8")
    d_file = ws / "d.md"
    d_file.write_text("# Decision\n\nIngress relies on P1.\n", encoding="utf-8")

    cx = _make_sdk(client, instance_id, ws)
    with cx.tx(because="Seed premises and dependent decision") as seed:
        seed.schema(Premise, Mitigation, Decision)
        m1 = seed.put(Mitigation(id="m1", owner="sec", active=True), cite=cite("p1.md:3"))
        m2 = seed.put(Mitigation(id="m2", owner="ops", active=True), cite=cite("p2.md:3"))
        seed.put(
            Decision(id="d1", status="active", note="Use strict host checks", depends_on=[m1]),
            cite=cite("d.md:3"),
            based_on=[(m1, "active")],
        )
        _ = m2

    # When nothing is stale, standalone tx.repin(all_stale=True) is unchanged.
    with cx.tx(because="No-op repin when nothing is stale") as noop_tx:
        noop_tx.repin(all_stale=True)
    assert noop_tx.receipt is not None
    assert noop_tx.receipt.status == "unchanged"
    assert noop_tx.receipt.claims_repinned == 0

    # Meaning-preserving rebind of m1#active creates a stale based-on pin on d1.
    p1_file.write_text("# P1\n\nHeader added.\nHost check holds (v2).\n", encoding="utf-8")
    m1_active = cx.get(Mitigation, "m1").proof("active")
    assert m1_active is not None
    with cx.tx(because="Rebind m1#active after header shift") as rb_tx:
        rb_tx.rebind(m1_active, cite=cite("p1.md:4"))
    assert rb_tx.receipt is not None and rb_tx.receipt.status == "accepted"

    stale_before = [item for item in cx.next().items if item.reason == "claim_dependency_stale"]
    assert stale_before, "expected stale dependency after m1#active rebind"

    # Also drift m2#owner so we combine tx.repin + tx.rebind + tx.update in ONE generation.
    p2_file.write_text("# P2\n\nShifted.\nUnrelated control holds (v2).\n", encoding="utf-8")
    m2_owner = cx.get(Mitigation, "m2").proof("owner")
    assert m2_owner is not None

    # Refuses when same write modifies an upstream Claim that tx.repin depends on.
    with pytest.raises(TxRefusalError) as up_exc:
        with cx.tx(because="Conflicting upstream update and repin") as bad_tx:
            bad_tx.update(Mitigation, "m1", active=False, cite=cite("p1.md:4"))
            bad_tx.repin(all_stale=True)
    assert up_exc.value.error_code == "cruxible.repin.upstream_changed_in_same_write"

    # Refuses when same write also modifies the repin target Claim itself.
    with pytest.raises(TxRefusalError) as dup_exc:
        with cx.tx(because="Conflicting target update and repin") as bad_tx2:
            bad_tx2.update(Decision, "d1", status="waived_temporary", cite=cite("d.md:3"))
            bad_tx2.repin("decision/d1#status")
    assert dup_exc.value.error_code == "cruxible.write.claim_changed_twice"

    # Dry-run reports would_accept and claims_repinned without advancing generation.
    gen_before = _gen_seq(instance_id)
    with cx.tx(because="Preview atomic upkeep batch", dry_run=True) as dry_tx:
        dry_tx.repin(all_stale=True)
        dry_tx.rebind(m2_owner, cite=cite("p2.md:4"))
        dry_tx.update(Mitigation, "m2", active=False, cite=cite("p2.md:4"))
    assert dry_tx.receipt is not None
    assert dry_tx.receipt.status == "would_accept"
    assert dry_tx.receipt.claims_repinned == 3
    assert dry_tx.receipt.claims_rebound == 1
    assert dry_tx.receipt.claims_written == 1
    assert "repinned=3" in dry_tx.receipt.summary()
    assert _gen_seq(instance_id) == gen_before

    # Live commit lands repin + rebind + update in ONE single generation.
    with cx.tx(because="Atomic upkeep: repin d1, rebind m2#owner, update m2#active") as ok_tx:
        ok_tx.repin(all_stale=True)
        ok_tx.rebind(m2_owner, cite=cite("p2.md:4"))
        ok_tx.update(Mitigation, "m2", active=False, cite=cite("p2.md:4"))
    assert ok_tx.receipt is not None
    assert ok_tx.receipt.status == "accepted"
    assert ok_tx.receipt.claims_repinned == 3
    assert ok_tx.receipt.claims_rebound == 1
    assert ok_tx.receipt.claims_written == 1
    assert _gen_seq(instance_id) == gen_before + 1
    assert [item for item in cx.next().items if item.reason == "claim_dependency_stale"] == []

    # Value-changed upstream refuses unless allow_value_changed=True on an explicit Claim ID.
    with cx.tx(because="Flip m1#active to false") as flip_tx:
        flip_tx.update(Mitigation, "m1", active=False, cite=cite("p1.md:4"))
    assert flip_tx.receipt is not None and flip_tx.receipt.status == "accepted"

    d1_status_proof = cx.get(Decision, "d1").proof("status")
    assert d1_status_proof is not None
    with pytest.raises(TxRefusalError) as vc_exc:
        with cx.tx(because="Disallow silent value_changed repin") as vc_bad:
            vc_bad.repin(d1_status_proof)
    assert vc_exc.value.error_code == "cruxible.repin.value_changed"

    with cx.tx(because="Explicitly allow value_changed repin on d1#status") as vc_ok:
        vc_ok.repin(d1_status_proof, allow_value_changed=True)
    assert vc_ok.receipt is not None
    assert vc_ok.receipt.status == "accepted"
    assert vc_ok.receipt.claims_repinned == 1

    # accept="never" stages repin + update in one proposal approved and activated by reviewer.
    d1_note_proof = cx.get(Decision, "d1").proof("note")
    assert d1_note_proof is not None
    gen_prop = _gen_seq(instance_id)
    with cx.tx(because="Propose value_changed repin plus note update", accept="never") as prop_tx:
        prop_tx.repin(d1_note_proof, allow_value_changed=True)
        prop_tx.update(Mitigation, "m2", owner="sre", cite=cite("p2.md:4"))
    assert prop_tx.receipt is not None
    assert prop_tx.receipt.status == "proposed"
    assert prop_tx.receipt.proposal_id is not None
    assert prop_tx.receipt.claims_repinned == 1
    assert prop_tx.receipt.claims_written == 1

    from cruxible_client.authoring.signing import LocalEd25519ApprovalSigner
    from cruxible_client.contracts.attestations import ApprovalStatement
    from cruxible_core.governance.keys import public_key_hex_from_private_file

    signer = LocalEd25519ApprovalSigner.open(
        signer_id="reviewer",
        private_key_path=reviewer_key_path,
        expected_public_key=public_key_hex_from_private_file(reviewer_key_path),
        forbidden_roots=(),
    )
    cx._client.approve_proposal(
        instance_id,
        prop_tx.receipt.proposal_id,
        signer_id="reviewer",
        signer=lambda stmt: signer.sign(ApprovalStatement.model_validate(stmt)).model_dump(
            mode="json"
        ),
        workspace=ws,
    )
    assert _gen_seq(instance_id) == gen_prop + 1
    assert cx.get(Mitigation, "m2").owner == "sre"


def test_r5_client_validation_contracts_at_suffix_because_limit_and_rebind_repair(
    playbill_http: tuple[TestClient, str, Path], tmp_path: Path
) -> None:
    """Catch versioned contracts=@N, invalid tx because=, and clarify cross-origin rebind."""
    from cruxible_client import SchemaDefinitionError

    with pytest.raises(
        SchemaDefinitionError, match=r"unversioned CaptureContract names.*sec\.scan"
    ):
        Field(role="observation", contracts=("sec.scan@1",))

    with pytest.raises(
        SchemaDefinitionError, match=r"unversioned CaptureContract names.*sec\.scan"
    ):
        Field(role="observation", contracts="sec.scan@2")

    client, instance_id, _key = playbill_http
    ws = tmp_path / "ws_val"
    ws.mkdir(parents=True, exist_ok=True)
    doc = ws / "doc.md"
    doc.write_text("# Doc\n\nFact text.\n", encoding="utf-8")
    ext = tmp_path / "external.md"
    ext.write_text("External packet body.\n", encoding="utf-8")
    cx = _make_sdk(client, instance_id, ws)

    # Fails immediately client-side with exact length before contacting the daemon.
    long_because = "x" * 409
    with pytest.raises(TxRefusalError) as len_exc:
        with cx.tx(because=long_because) as tx:
            tx.put(Mitigation(id="m1", owner="sec", active=True))
    assert len_exc.value.error_code == "cruxible.claim.rationale_invalid"
    assert "409 character(s)" in str(len_exc.value)
    assert "280" in str(len_exc.value)

    with pytest.raises(TxRefusalError) as nl_exc:
        with cx.tx(because="line one\nline two") as tx:
            tx.update(Mitigation, "m1", active=False)
    assert nl_exc.value.error_code == "cruxible.claim.rationale_invalid"

    # Cross-origin rebind (workspace -> snapshot) names tx.update(..., cite=...) in repair line.
    with cx.tx(because="Seed mitigation on workspace file") as seed:
        seed.schema(Mitigation)
        seed.put(Mitigation(id="m1", owner="sec", active=True), cite=cite("doc.md:3"))
    owner_proof = cx.get(Mitigation, "m1").proof("owner")
    assert owner_proof is not None
    with pytest.raises(TxRefusalError) as rebind_exc:
        with cx.tx(because="Attempt cross-origin rebind") as rb:
            rb.rebind(owner_proof, cite=cite(str(ext)))
    assert "tx.update(..., cite=...)" in (rebind_exc.value.repair_line or "")


def test_tx_repin_astra_soundness_regressions(
    playbill_http: tuple[TestClient, str, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression coverage for Astra review findings on RepinChange and Tx."""
    from cruxible_client.contracts.errors import ProposalStale
    from cruxible_client.contracts.text_display import change_outcome_line
    from cruxible_client.contracts.write import ChangeOutcome, RepinChange, SlotRef, WriteRequest

    class MintedNote(Subject):
        kind = "ast.note"
        minted = True
        body: str

    class TagHolder(Subject):
        kind = "ast.holder"
        tags: list[str] = []
        opt: str | None = None

    class ChainNode(Subject):
        kind = "ast.node"
        status: str

    client, instance_id, _key = playbill_http
    ws = tmp_path / "ws_astra"
    ws.mkdir(parents=True, exist_ok=True)
    doc = ws / "src.md"
    doc.write_text("# Src\n\nline alpha\nline beta\nline gamma\n", encoding="utf-8")
    cx = _make_sdk(client, instance_id, ws)

    with cx.tx(because="Seed regression models") as seed:
        seed.schema(MintedNote, TagHolder, ChainNode)
        seed.put(TagHolder(id="h1", tags=["red", "blue"], opt="present"), cite=cite("src.md:3"))
        seed.put(ChainNode(id="a", status="ready"), cite=cite("src.md:3"))

    # P1#1: no-op repin preceding two minted creates must map each Ref to its own Subject.
    with cx.tx(because="No-op repin plus two minted creates") as tx_mint:
        tx_mint.repin(all_stale=True)
        ref1 = tx_mint.put(MintedNote(body="first"), cite=cite("src.md:3"))
        ref2 = tx_mint.put(MintedNote(body="second"), cite=cite("src.md:4"))
    assert not ref1.pending and not ref2.pending
    assert ref1.id != ref2.id
    assert cx.get(MintedNote, ref1.id).body == "first"
    assert cx.get(MintedNote, ref2.id).body == "second"

    # P2#5: SlotRef(value=...) and pending Refs rejected before submission.
    with pytest.raises(ValueError, match=r"SlotRef\(value=\.\.\.\)"):
        with cx.tx(because="Reject value-scoped SlotRef") as tx_bad:
            tx_bad.repin(SlotRef(subject="ast.holder/h1", field="tags", value="red"))
    with pytest.raises(ValueError, match="pending same-transaction Ref"):
        with cx.tx(because="Reject pending Ref") as tx_bad2:
            pending_ref = tx_bad2.put(MintedNote(body="tmp"), cite=cite("src.md:3"))
            tx_bad2.repin(pending_ref)
    with pytest.raises(ValueError, match="pending same-transaction Ref"):
        with cx.tx(because="Reject pending tuple Ref") as tx_bad3:
            pending_ref2 = tx_bad3.put(MintedNote(body="tmp2"), cite=cite("src.md:3"))
            tx_bad3.repin((pending_ref2, "body"))

    # P2#10: retire-only tx.update(field=None) permits long/multiline change-set because=.
    long_reason = "retire optional field\n" + ("z" * 290)
    with cx.tx(because=long_reason) as tx_ret_only:
        tx_ret_only.update(TagHolder, "h1", opt=None)
    assert cx.get(TagHolder, "h1").opt is None

    # Adding a Claim-emitting change with the same long because= fails and rolls back cleanly.
    with pytest.raises(TxRefusalError) as rat_exc:
        with cx.tx(because=long_reason) as tx_mix_bad:
            tx_mix_bad.update(TagHolder, "h1", opt="back", cite=cite("src.md:3"))
    assert rat_exc.value.error_code == "cruxible.claim.rationale_invalid"

    # Build fresh chain B -> A and D -> (A, B).
    a_proof = cx.get(ChainNode, "a").proof("status")
    assert a_proof is not None
    with cx.tx(because="Create B resting on A") as tx_b:
        tx_b.put(ChainNode(id="b", status="ok"), cite=cite("src.md:3"), based_on=[a_proof.claim])
    b_proof = cx.get(ChainNode, "b").proof("status")
    assert b_proof is not None
    with cx.tx(because="Create D resting on A and B") as tx_d:
        tx_d.put(
            ChainNode(id="d", status="derived_ok"),
            cite=cite("src.md:3"),
            based_on=[a_proof.claim, b_proof.claim],
        )
    d_proof = cx.get(ChainNode, "d").proof("status")
    assert d_proof is not None

    # P1#3a: mixed write modifying A and explicitly repinning fresh D must refuse.
    with pytest.raises(TxRefusalError) as fresh_exc:
        with cx.tx(because="Change A and repin fresh D") as tx_fresh:
            tx_fresh.update(ChainNode, "a", status="changed", cite=cite("src.md:4"))
            tx_fresh.repin(d_proof.claim)
    assert fresh_exc.value.error_code == "cruxible.repin.upstream_changed_in_same_write"

    # P1#3b: retiring a sibling Claim in a many upstream slot while repinning dependent refuses.
    tag_claims = cx.get(TagHolder, "h1").claims("tags")
    red_claim = next(c.claim for c in tag_claims if c.value == "red")
    blue_claim = next(c.claim for c in tag_claims if c.value == "blue")
    with cx.tx(because="Create tag dependent resting on blue") as tx_td:
        tx_td.put(
            ChainNode(id="td", status="watching"), cite=cite("src.md:3"), based_on=[blue_claim]
        )
    td_proof = cx.get(ChainNode, "td").proof("status")
    assert td_proof is not None
    # Make blue stale via same-value reobservation? Also works while fresh!
    with pytest.raises(TxRefusalError) as sib_exc:
        with cx.tx(because="Retire red sibling and repin td", dry_run=True) as tx_sib:
            tx_sib._changes.append(  # noqa: SLF001
                __import__(
                    "cruxible_client.contracts.write", fromlist=["RetireChange"]
                ).RetireChange(target=red_claim, reason="was-rescinded")
            )
            tx_sib.repin(td_proof.claim)
    assert sib_exc.value.error_code == "cruxible.repin.upstream_changed_in_same_write"

    # Meaning-preserving revision to A so B and D become stale together.
    with cx.tx(because="Meaning-preserving reobservation of A") as tx_reobs:
        tx_reobs.rebind(a_proof.claim, cite=cite("src.md:4"))

    # P2#1: reversed selector order (D then B) succeeds identically to (B then D).
    with cx.tx(because="Chained repin reversed order", dry_run=True) as tx_rev:
        tx_rev.repin(d_proof.claim)
        tx_rev.repin(b_proof.claim)
    assert tx_rev.receipt is not None
    assert tx_rev.receipt.status == "would_accept"
    assert tx_rev.receipt.claims_repinned == 2

    # P3#1: repin outcome populates field and unchanged value (no false null).
    repin_outs = [ch for ch in tx_rev.receipt.outcome.changes if ch.op == "repin"]
    assert len(repin_outs) == 2
    by_sub = {ch.subject: ch for ch in repin_outs}
    assert by_sub["ast.node/b"].field == "status"
    assert by_sub["ast.node/b"].before == "ok"
    assert by_sub["ast.node/b"].after == "ok"
    rendered = change_outcome_line(by_sub["ast.node/b"])
    assert rendered.startswith("repin ast.node/b status: ok (value unchanged)"), rendered
    sparse = ChangeOutcome(op="repin", subject="ast.node/b", predicate="ast.node.status")
    assert change_outcome_line(sparse) == "repin ast.node/b ast.node.status (pins refreshed)"

    # P2#2: missing target in second change reports change == 1 (not None).
    raw_outcome = cx._client.write(  # noqa: SLF001
        instance_id,
        request=WriteRequest(
            because="Missing target in second repin change",
            dry_run=True,
            changes=(
                RepinChange(targets=(b_proof.claim,)),
                RepinChange(targets=("ast.node/does-not-exist#status",)),
            ),
        ),
    )
    assert raw_outcome.refused and raw_outcome.refusal is not None
    assert raw_outcome.refusal.change == 1

    # P2#3: dry-run forwards merged reference/slot expectations to coordinator.preview().
    from cruxible_core.authoring.coordinator import AuthoringIntentCoordinator

    seen_expectations: list[object] = []
    orig_preview = AuthoringIntentCoordinator.preview

    def _spy_preview(self: object, *args: object, **kwargs: object) -> object:
        seen_expectations.append(kwargs.get("reference_expectations"))
        return orig_preview(self, *args, **kwargs)

    monkeypatch.setattr(AuthoringIntentCoordinator, "preview", _spy_preview)
    with cx.tx(because="Dry-run repin checks expectations", dry_run=True) as tx_exp:
        tx_exp.repin(b_proof.claim)
    assert seen_expectations and seen_expectations[-1]
    monkeypatch.undo()

    # P2#4: immediate activation ProposalStale preserves required_workspace_sources
    # and maps input_unavailable.
    import cruxible_core.service.authoring.documents as docs_mod

    orig_activate = docs_mod.service_activate_playbill_proposal

    def _raise_ws_req(*_a: object, **_kw: object) -> object:
        raise ProposalStale(
            "PRP-test",
            reason="cruxible.repin.workspace_observation_required",
            detail="needs fresh workspace observation",
            required_workspace_sources=("src-ws-1",),
        )

    monkeypatch.setattr(docs_mod, "service_activate_playbill_proposal", _raise_ws_req)
    ws_out = cx._client.write(  # noqa: SLF001
        instance_id,
        request=WriteRequest(
            because="Trigger activation ws_req",
            changes=(RepinChange(targets=(b_proof.claim,)),),
            workspace_observation=cx._client.write(  # noqa: SLF001
                instance_id,
                request=WriteRequest(
                    because="probe",
                    dry_run=True,
                    changes=(RepinChange(targets=(b_proof.claim,)),),
                ),
            ).required_workspace_sources
            and None,
        ),
    )
    # Wait: if planning already needed workspace observation, pass a fresh one directly.
    from cruxible_client.authoring.workspace import observe_next_workspace_with_coverage

    assert ws_out.required_workspace_sources
    req_sources = ws_out.required_workspace_sources
    obs, _ = observe_next_workspace_with_coverage(
        cx._client,  # noqa: SLF001
        instance_id,
        ws,
        only_source_ids=frozenset(req_sources),
        resolve_coordinate=lambda: cx._client.whoami(instance_id).coordinate,  # noqa: SLF001
    )
    ws_out = cx._client.write(  # noqa: SLF001
        instance_id,
        request=WriteRequest(
            because="Trigger activation ws_req with obs",
            changes=(RepinChange(targets=(b_proof.claim,)),),
            workspace_observation=obs,
        ),
    )
    assert ws_out.refused and ws_out.refusal is not None
    assert ws_out.refusal.code == "cruxible.repin.workspace_observation_required"
    assert ws_out.required_workspace_sources == ("src-ws-1",)

    def _raise_unavail(*_a: object, **_kw: object) -> object:
        raise ProposalStale("PRP-test2", reason="input_unavailable", detail="origin missing")

    obs2, _ = observe_next_workspace_with_coverage(
        cx._client,  # noqa: SLF001
        instance_id,
        ws,
        only_source_ids=frozenset(req_sources),
        resolve_coordinate=lambda: cx._client.whoami(instance_id).coordinate,  # noqa: SLF001
    )
    monkeypatch.setattr(docs_mod, "service_activate_playbill_proposal", _raise_unavail)
    unavail_out = cx._client.write(  # noqa: SLF001
        instance_id,
        request=WriteRequest(
            because="Trigger activation input_unavailable",
            changes=(RepinChange(targets=(b_proof.claim,)),),
            workspace_observation=obs2,
        ),
    )
    assert unavail_out.refused and unavail_out.refusal is not None
    assert unavail_out.refusal.code == "cruxible.repin.inputs_moved"
    monkeypatch.setattr(docs_mod, "service_activate_playbill_proposal", orig_activate)

    # P2#1 per-selector allow_value_changed isolation: value-change A, allow on B, forbid on D.
    with cx.tx(because="Value change on A") as tx_vc:
        tx_vc.update(ChainNode, "a", status="v2", cite=cite("src.md:5"))
    with pytest.raises(TxRefusalError) as vc_exc:
        with cx.tx(because="Allow value change on B only", dry_run=True) as tx_vc_iso:
            tx_vc_iso.repin(b_proof.claim, allow_value_changed=True)
            tx_vc_iso.repin(d_proof.claim, allow_value_changed=False)
    assert vc_exc.value.error_code == "cruxible.repin.value_changed"

    # P2#7: all_stale at index 0 + explicit value-changed target at index 1 reports change == 1.
    with pytest.raises(TxRefusalError) as vc_origin_exc:
        with cx.tx(because="all_stale then explicit value-changed D", dry_run=True) as tx_origin:
            tx_origin.repin(all_stale=True)
            tx_origin.repin(d_proof.claim)
    assert vc_origin_exc.value.error_code == "cruxible.repin.value_changed"
    assert vc_origin_exc.value.outcome is not None
    assert vc_origin_exc.value.outcome.refusal is not None
    assert vc_origin_exc.value.outcome.refusal.change == 1

    # P2#2: ClaimTypeSuccessionMember on upstream predicate refuses at change=0.
    class ChainNodeV2(Subject):
        kind = "ast.node"
        status: Annotated[str, Field(max_len=120, description="Updated status predicate")]

    with pytest.raises(TxRefusalError) as succ_exc:
        with cx.tx(because="Succeed ast.node.status and repin B", dry_run=True) as tx_succ:
            tx_succ.schema(ChainNodeV2)
            tx_succ.repin(b_proof.claim, allow_value_changed=True)
    assert succ_exc.value.error_code == "cruxible.repin.upstream_changed_in_same_write"
    assert succ_exc.value.outcome is not None and succ_exc.value.outcome.refusal is not None
    assert succ_exc.value.outcome.refusal.change == 0


def test_tx_minted_ref_resolution_ownership_rollback_and_repin_slot_reads(
    playbill_http: tuple[TestClient, str, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Astra R2 P1#2, P2#2, and P2#8 regressions."""
    import cruxible_core.service.authoring.write_verbs as wv_mod
    from cruxible_client.authoring.tx import TxRefusalError

    class Item(Subject):
        kind = "r2.item"
        title: str

    class Ticket(Subject):
        kind = "r2.ticket"
        minted = True
        title: str
        linked: Ref[Ticket] | None = None

    class TagHolder(Subject):
        kind = "r2.tags"
        tags: list[str]

    client, instance_id, _key = playbill_http
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "notes.md").write_text("# Notes\n\nline one\nline two\n", encoding="utf-8")
    cx = _make_sdk(client, instance_id, ws)

    with cx.tx(because="Register r2 schemas") as s:
        s.schema(Item, Ticket, TagHolder)

    # P1#2a: keyed create + update_raw restating id (extra op='create' outcome) + minted create.
    with cx.tx(because="Restate key id alongside minted ticket") as tx_mix:
        m1 = tx_mix.put(Item(id="m1", title="first"))
        tx_mix.update_raw("r2.item", "m1", {"r2.item.id": "m1"})
        t1 = tx_mix.put(Ticket(title="minted-one"))
    assert tx_mix.receipt is not None and tx_mix.receipt.status == "accepted"
    assert sum(1 for ch in tx_mix.receipt.outcome.changes if ch.op == "create") == 3
    assert not m1.pending and m1.canonical == "r2.item/m1"
    assert not t1.pending and t1.kind == "r2.ticket" and not t1.id.startswith("tx_")
    assert cx.get(Ticket, t1.id).title == "minted-one"

    # P1#2b: unresolved pending Ref from tx1 cannot be linked inside tx2 (same tx_ticket_1 label).
    with cx.tx(because="Dry-run minted ticket", dry_run=True) as tx1:
        pending_ref = tx1.put(Ticket(title="ghost"))
    assert pending_ref.pending

    with cx.tx(because="Real tx with colliding label") as tx2:
        real_t = tx2.put(Ticket(title="real"))
        with pytest.raises(ValueError, match="another or uncommitted transaction"):
            tx2.put(Ticket(title="bad-link", linked=pending_ref))
        with pytest.raises(ValueError, match="another or uncommitted transaction"):
            tx2.update(Ticket, pending_ref, title="hijack")
        with pytest.raises(ValueError, match="another or uncommitted transaction"):
            tx2.put_raw("r2.ticket", None, {"title": "raw-bad", "linked": pending_ref})
        with pytest.raises(ValueError, match="another or uncommitted transaction"):
            tx2.update_raw("r2.ticket", pending_ref, {"title": "raw-hijack"})
        with pytest.raises(ValueError, match="another or uncommitted transaction"):
            tx2.note("notes.md", text="bad about", about=[pending_ref])
        with pytest.raises(ValueError, match="another or uncommitted transaction"):
            tx2.put(Item(id="m2", title="bad-pin"), based_on=(pending_ref, "title"))
    assert tx2.receipt is not None and tx2.receipt.status == "accepted"
    assert len(tx2.receipt.outcome.changes) == 2
    assert cx.get(Ticket, real_t.id).title == "real"

    # P2#2: update_raw(..., cite=cx.section(...)) with >280-char because= rolls back _docs.
    long_reason = "x" * 281
    with cx.tx(because=long_reason) as tx_rb:
        with pytest.raises(TxRefusalError):
            tx_rb.update_raw(
                "r2.item",
                "m1",
                {"title": "never"},
                cite=cx.section("notes.md", heading="Ghost", body="should not persist"),
            )
    assert tx_rb.receipt is not None and tx_rb.receipt.status == "unchanged"
    assert "should not persist" not in (ws / "notes.md").read_text(encoding="utf-8")

    # P2#8: repinning a many-valued slot formats before/after with zero slot_claims reads.
    with cx.tx(because="Seed upstream and many-valued dependent") as tx_seed:
        tx_seed.put(Item(id="up", title="v1"), cite=cite("notes.md:3"))
    up_claim = cx.get(Item, "up").proof("title")
    assert up_claim is not None
    with cx.tx(because="Seed dependent tags") as tx_tags:
        tx_tags.put(
            TagHolder(id="th1", tags=["alpha", "beta", "gamma"]),
            cite=cite("notes.md:3"),
            based_on=[up_claim.claim],
        )
    with cx.tx(because="Meaning-preserving rebind of upstream") as tx_rebind:
        tx_rebind.rebind(up_claim.claim, cite=cite("notes.md:4"))

    orig_slot_claims = wv_mod._Planner.slot_claims  # noqa: SLF001
    orig_plan_repins = wv_mod._Planner._plan_repins  # noqa: SLF001
    in_plan_repins = False
    slot_claims_calls = 0

    def _counting_slot_claims(self: object, *args: object, **kwargs: object) -> object:
        nonlocal slot_claims_calls
        if in_plan_repins:
            slot_claims_calls += 1
        return orig_slot_claims(self, *args, **kwargs)

    def _wrapped_plan_repins(self: object, *args: object, **kwargs: object) -> object:
        nonlocal in_plan_repins
        in_plan_repins = True
        try:
            return orig_plan_repins(self, *args, **kwargs)
        finally:
            in_plan_repins = False

    monkeypatch.setattr(wv_mod._Planner, "slot_claims", _counting_slot_claims)  # noqa: SLF001
    monkeypatch.setattr(wv_mod._Planner, "_plan_repins", _wrapped_plan_repins)  # noqa: SLF001
    with cx.tx(because="Repin all three tag claims") as tx_rep:
        tx_rep.repin("r2.tags/th1#tags")
    assert tx_rep.receipt is not None and tx_rep.receipt.status == "accepted"
    assert tx_rep.receipt.claims_repinned == 3
    assert slot_claims_calls == 0
    repin_vals = sorted(str(ch.after) for ch in tx_rep.receipt.outcome.changes if ch.op == "repin")
    assert repin_vals == ["alpha", "beta", "gamma"]
    assert all(ch.before == ch.after for ch in tx_rep.receipt.outcome.changes if ch.op == "repin")


def test_tx_update_none_noop_when_scalar_slot_empty(
    playbill_http: tuple[TestClient, str, Path], tmp_path: Path
) -> None:
    """A3: tx.update(..., field=None) is a no-op when the scalar slot has no live Claim."""
    client, instance_id, _key = playbill_http
    ws = tmp_path / "ws"
    ws.mkdir(parents=True, exist_ok=True)
    src = ws / "policy.md"
    src.write_text("# Policy\n\nInitial ruling.\nUpdated ruling.\n", encoding="utf-8")

    cx = _make_sdk(client, instance_id, ws)
    with cx.tx(because="Seed decision with empty note slot") as seed:
        seed.schema(Premise, Mitigation, Decision)
        seed.put(Decision(id="d1", status="active"), cite=cite("policy.md:3"))
    assert cx.get(Decision, "d1").note is None

    # Solo None patch on an already-empty scalar slot is unchanged (no slot_empty error).
    with cx.tx(because="Clear already empty note") as noop_tx:
        noop_tx.update(Decision, "d1", note=None)
    assert noop_tx.receipt is not None and noop_tx.receipt.status == "unchanged"

    # Mixed read-modify-write patch carrying an already-empty note=None succeeds cleanly.
    with cx.tx(because="Update status while leaving note empty") as patch_tx:
        patch_tx.update(Decision, "d1", status="accepted_risk", note=None, cite=cite("policy.md:4"))
    assert patch_tx.receipt is not None and patch_tx.receipt.status == "accepted"
    assert cx.get(Decision, "d1").status == "accepted_risk"
    assert cx.get(Decision, "d1").note is None

    # Setting a value and clearing it with None still retires the live Claim.
    with cx.tx(because="Set note value") as set_tx:
        set_tx.update(Decision, "d1", note="temporary exception", cite=cite("policy.md:4"))
    assert cx.get(Decision, "d1").note == "temporary exception"

    with cx.tx(because="Retire live note value") as retire_tx:
        retire_tx.update(Decision, "d1", note=None)
    assert retire_tx.receipt is not None and retire_tx.receipt.status == "accepted"
    assert cx.get(Decision, "d1").note is None

    # Clearing again after retirement is also a clean no-op.
    with cx.tx(because="Clear retired note slot") as second_noop:
        second_noop.update(Decision, "d1", note=None)
    assert second_noop.receipt is not None and second_noop.receipt.status == "unchanged"

    # Freshly created subject in same tx followed by string-id update(..., note=None).
    with cx.tx(because="Create d2 and patch empty note") as fresh_tx:
        fresh_tx.put(Decision(id="d2", status="active"), cite=cite("policy.md:3"))
        fresh_tx.update(Decision, "d2", note=None)
    assert fresh_tx.receipt is not None and fresh_tx.receipt.status == "accepted"
    assert cx.get(Decision, "d2").note is None


def test_same_tx_repin_over_citation_only_rebind_and_detailed_rebind_unmatched(
    playbill_http: tuple[TestClient, str, Path], tmp_path: Path
) -> None:
    """A2: allow same-tx tx.repin over pure tx.rebind; detail rebind_unmatched errors."""
    from cruxible_client.authoring.signing import LocalEd25519ApprovalSigner
    from cruxible_client.contracts.attestations import ApprovalStatement
    from cruxible_client.contracts.claims import claim_artifact_digest, claim_path, parse_claim
    from cruxible_client.contracts.errors import ProposalStale

    client, instance_id, reviewer_key_path = playbill_http
    ws = tmp_path / "ws"
    ws.mkdir(parents=True, exist_ok=True)
    p1 = ws / "p1.md"
    p1.write_text("# P1\n\nControl holds v1.\n", encoding="utf-8")
    p2 = ws / "p2.md"
    p2.write_text("# P2\n\nOther file v1.\n", encoding="utf-8")
    d1_f = ws / "d1.md"
    d1_f.write_text("# D1\n\nDecision 1 rests on P1.\n", encoding="utf-8")
    d2_f = ws / "d2.md"
    d2_f.write_text("# D2\n\nDecision 2 rests on D1.\n", encoding="utf-8")

    cx = _make_sdk(client, instance_id, ws)
    with cx.tx(because="Seed chain d2 -> d1 -> m1") as seed:
        seed.schema(Premise, Mitigation, Decision)
        m1 = seed.put(Mitigation(id="m1", owner="sec", active=True), cite=cite("p1.md:3"))
        d1 = seed.put(
            Decision(id="d1", status="active", depends_on=[m1]),
            cite=cite("d1.md:3"),
            based_on=[(m1, "active")],
        )
        seed.put(
            Decision(id="d2", status="active", depends_on=[m1]),
            cite=cite("d2.md:3"),
            based_on=[(d1, "status")],
        )

    m1_claim = cx.get(Mitigation, "m1").proof("active")
    d1_claim = cx.get(Decision, "d1").proof("status")
    d2_claim = cx.get(Decision, "d2").proof("status")
    assert m1_claim is not None and d1_claim is not None and d2_claim is not None

    # 1. Drift p1.md, dry-run then execute rebind(m1) + repin(all_stale=True) in ONE generation.
    p1.write_text("# P1\n\nAdded heading.\nControl holds v2.\n", encoding="utf-8")
    gen_before = _gen_seq(instance_id)
    with cx.tx(because="Preview rebind plus transitive repin", dry_run=True) as dry_tx:
        dry_tx.rebind(m1_claim.claim, cite=cite("p1.md:4"))
        dry_tx.repin(all_stale=True)
    assert dry_tx.receipt is not None and dry_tx.receipt.status == "would_accept"
    assert _gen_seq(instance_id) == gen_before

    with cx.tx(because="Atomic rebind plus transitive repin") as combo_tx:
        combo_tx.rebind(m1_claim.claim, cite=cite("p1.md:4"))
        combo_tx.repin(all_stale=True)
    assert combo_tx.receipt is not None and combo_tx.receipt.status == "accepted"
    assert combo_tx.receipt.claims_repinned == 4  # d1.{status,depends_on} + d2.{status,depends_on}
    assert _gen_seq(instance_id) == gen_before + 1

    instance = get_playbill_manager().get(instance_id)
    tree = instance.tree_at(instance.accepted_coordinate().git_oid)
    m1_art = parse_claim(tree[claim_path(m1_claim.claim)], path=claim_path(m1_claim.claim))
    d1_art = parse_claim(tree[claim_path(d1_claim.claim)], path=claim_path(d1_claim.claim))
    d2_art = parse_claim(tree[claim_path(d2_claim.claim)], path=claim_path(d2_claim.claim))
    d1_pins = {p.target.name: p.artifact_digest for p in d1_art.pins if p.role == "based-on"}
    d2_pins = {p.target.name: p.artifact_digest for p in d2_art.pins if p.role == "based-on"}
    assert d1_pins[m1_claim.claim] == claim_artifact_digest(m1_art).tagged
    assert d2_pins[d1_claim.claim] == claim_artifact_digest(d1_art).tagged
    next_items = cx.next().items
    drifted_subjects = {it.subject_identity for it in next_items if it.reason == "citation_drifted"}
    assert "mitigation/m1#active" not in drifted_subjects
    assert "claim_dependency_stale" not in {it.reason for it in next_items}

    # 2. Pending review (accept='never') rebind + repin(from_upstream=...) settles on approval.
    p1.write_text("# P1\n\nAdded heading.\nMore context.\nControl holds v3.\n", encoding="utf-8")
    with cx.tx(because="Propose atomic rebind plus repin", accept="never") as prop_tx:
        prop_tx.rebind(m1_claim.claim, cite=cite("p1.md:5"))
        prop_tx.repin(from_upstream=m1_claim.claim)
    assert prop_tx.receipt is not None and prop_tx.receipt.proposal_id is not None
    pid = prop_tx.receipt.proposal_id

    rev_principal = instance.generation_for_semantic_root(
        instance.accepted_coordinate().semantic_root
    ).principals.require_active("reviewer")
    rev_signer = LocalEd25519ApprovalSigner.open(
        signer_id="reviewer",
        private_key_path=reviewer_key_path,
        expected_public_key=rev_principal.public_key,
        forbidden_roots=(ws, instance.root),
    )

    def _sign(stmt: dict[str, object]) -> dict[str, object]:
        return rev_signer.sign(ApprovalStatement.model_validate(stmt)).model_dump(mode="json")

    gen_before_prop = _gen_seq(instance_id)
    approved = cx._client.approve_proposal(  # noqa: SLF001
        instance_id,
        pid,
        signer_id="reviewer",
        signer=_sign,
        workspace=ws,
    )
    assert getattr(approved, "activation", None) is not None
    assert approved.activation.status == "accepted"  # type: ignore[union-attr]
    assert _gen_seq(instance_id) == gen_before_prop + 1
    cx.refresh()

    # 3. If p1.md drifts again after proposal submission, approval fails closed.
    p1.write_text("# P1\n\nControl holds v4.\n", encoding="utf-8")
    with cx.tx(because="Propose rebind v4 plus repin", accept="never") as stale_prop:
        stale_prop.rebind(m1_claim.claim, cite=cite("p1.md:3"))
        stale_prop.repin(d1_claim.claim)
    assert stale_prop.receipt is not None and stale_prop.receipt.proposal_id is not None
    p1.write_text("# P1\n\nControl mutated to v5 before approval.\n", encoding="utf-8")
    with pytest.raises(ProposalStale):
        cx._client.approve_proposal(  # noqa: SLF001
            instance_id,
            stale_prop.receipt.proposal_id,
            signer_id="reviewer",
            signer=_sign,
            workspace=ws,
        )

    # 4. Value-changing tx.update + tx.repin STILL refuses upstream_changed_in_same_write.
    with pytest.raises(TxRefusalError) as val_exc:
        with cx.tx(because="Refuse value change plus repin") as bad_val:
            bad_val.update(Mitigation, "m1", active=False, cite=cite("p1.md:3"))
            bad_val.repin(d1_claim.claim)
    assert val_exc.value.error_code == "cruxible.repin.upstream_changed_in_same_write"

    # 5. Rebinding and repinning the exact same Claim STILL refuses claim_changed_twice.
    with pytest.raises(TxRefusalError) as twice_exc:
        with cx.tx(because="Refuse rebind and repin same claim") as bad_twice:
            bad_twice.rebind(d1_claim.claim, cite=cite("d1.md:3"))
            bad_twice.repin(d1_claim.claim)
    assert twice_exc.value.error_code == "cruxible.write.claim_changed_twice"

    # 6. cruxible.claim.rebind_unmatched names Claim ID and dropped vs replacement identities.
    m1_tree = instance.tree_at(instance.accepted_coordinate().git_oid)
    m1_live = parse_claim(m1_tree[claim_path(m1_claim.claim)], path=claim_path(m1_claim.claim))
    m1_cit_prefix = m1_live.backing.citations[0].citation_id.partition(":")[2][:12]
    with pytest.raises(TxRefusalError) as unmatched_exc:
        with cx.tx(because="Cross-file rebind should detail mismatch") as bad_rb:
            bad_rb.rebind(m1_claim.claim, citation=m1_cit_prefix, cite=cite("p2.md:3"))
    assert unmatched_exc.value.error_code == "cruxible.claim.rebind_unmatched"
    msg = str(unmatched_exc.value)
    assert m1_claim.claim in msg
    assert "doc-p1.md" in msg
    assert "doc-p2.md" in msg
    assert "origin=independent" in msg
    assert "CaptureContract:" in msg

    # Same detailed mismatch when paired with tx.repin in one tx.
    with pytest.raises(TxRefusalError) as unmatched_combo:
        with cx.tx(because="Cross-file rebind with repin details mismatch") as bad_combo:
            bad_combo.rebind(m1_claim.claim, citation=m1_cit_prefix, cite=cite("p2.md:3"))
            bad_combo.repin(d1_claim.claim)
    assert unmatched_combo.value.error_code == "cruxible.claim.rebind_unmatched"
    combo_msg = str(unmatched_combo.value)
    assert m1_claim.claim[:16] in combo_msg
    assert "doc-p1.md" in combo_msg
    assert "doc-p2.md" in combo_msg
    assert "CaptureContract:playbill.foreign-source.doc-p1.md" in combo_msg
    assert "CaptureContract:playbill.foreign-source.doc-p2.md" in combo_msg

    # Same detailed mismatch on rev-76 held-citation lowering path (A + B -> B cross-contract).
    with cx.tx(because="Accumulate p2 citation onto m1") as acc_tx:
        acc_tx.update(Mitigation, "m1", active=True, cite=cite("p2.md:3"))
    with pytest.raises(TxRefusalError) as held_exc:
        with cx.tx(because="Attempt cross-contract held rebind") as bad_held:
            bad_held.rebind(m1_claim.claim, citation=m1_cit_prefix, cite=cite("p2.md:3"))
    assert held_exc.value.error_code == "cruxible.claim.rebind_unmatched"
    held_msg = str(held_exc.value)
    assert m1_claim.claim[:16] in held_msg
    assert "doc-p1.md" in held_msg
    assert "doc-p2.md" in held_msg
    assert "CaptureContract:playbill.foreign-source.doc-p1.md" in held_msg
    assert "CaptureContract:playbill.foreign-source.doc-p2.md" in held_msg


def test_same_tx_repin_rejects_expired_capture_ambiguous_span_and_moved_source(
    playbill_http: tuple[TestClient, str, Path], tmp_path: Path
) -> None:
    """Astra R1 P1 #1/#2/#3: reject expired captures, ambiguous spans, and moved sources."""
    from datetime import UTC, datetime

    from cruxible_client.contracts.captures import (
        SourceEffectiveTime,
        capture_digest,
        parse_capture_envelope,
        render_capture_envelope,
    )
    from cruxible_client.contracts.claims import (
        claim_artifact_digest,
        claim_path,
        parse_claim,
    )
    from cruxible_client.contracts.repin import RepinRequest
    from cruxible_client.contracts.sources import WorkspaceSourceSpec
    from cruxible_client.contracts.write import WriteSourceRegistration
    from cruxible_core.service.authoring.repin import _RepinPlanner
    from cruxible_core.service.discovery.next import _CITATION_READER
    from cruxible_core.storage.read_positions import read_body

    client, instance_id, _reviewer_key = playbill_http
    ws = tmp_path / "ws"
    ws.mkdir(parents=True, exist_ok=True)
    p1 = ws / "p1.md"
    p1.write_text("# P1\n\nUnique control v1.\n", encoding="utf-8")
    p1_moved = ws / "p1_moved.md"
    p1_moved.write_text("# P1\n\nCompletely different moved file.\n", encoding="utf-8")
    d1_f = ws / "d1.md"
    d1_f.write_text("# D1\n\nDecision rests on P1.\n", encoding="utf-8")

    cx = _make_sdk(client, instance_id, ws)
    with cx.tx(because="Seed m1 and dependent d1") as seed:
        seed.schema(Premise, Mitigation, Decision)
        m1 = seed.put(Mitigation(id="m1", owner="sec", active=True), cite=cite("p1.md:3"))
        seed.put(
            Decision(id="d1", status="active", depends_on=[m1]),
            cite=cite("d1.md:3"),
            based_on=[(m1, "active")],
        )

    m1_claim = cx.get(Mitigation, "m1").proof("active")
    d1_claim = cx.get(Decision, "d1").proof("status")
    assert m1_claim is not None and d1_claim is not None

    # P1 #2: Ambiguous replacement span (bytes occur twice) MUST NOT pass server-side repin
    # verification even when a caller bypasses the client-side lines_not_unique helper.
    import hashlib

    from cruxible_client.authoring.workspace import observe_next_workspace_with_coverage
    from cruxible_core.storage.cas import dry_run_bodies

    p1_dup = b"# P1\n\nRepeated line.\nRepeated line.\n"
    p1.write_bytes(p1_dup)
    dup_digest = "sha256:" + hashlib.sha256(p1_dup).hexdigest()
    needle = b"Repeated line.\n"
    needle_digest = "sha256:" + hashlib.sha256(needle).hexdigest()
    instance = get_playbill_manager().get(instance_id)
    head = instance.accepted_coordinate()
    tree = instance.tree_at(head.git_oid)
    m1_art = parse_claim(tree[claim_path(m1_claim.claim)], path=claim_path(m1_claim.claim))
    orig_env = parse_capture_envelope(
        read_body(
            instance.body_store(),
            m1_art.backing.citations[0].capture_digest,
            access=_CITATION_READER,
        )
    )
    dup_coord = dict(orig_env.source.coordinate)  # type: ignore[union-attr]
    dup_coord["source_content_digest"] = dup_digest
    dup_env = orig_env.model_copy(
        update={
            "source": orig_env.source.model_copy(update={"coordinate": dup_coord}),
            "commitment": orig_env.commitment.model_copy(
                update={"digest": needle_digest, "byte_length": len(needle)}
            ),
        }
    )
    dup_cap_digest = capture_digest(dup_env).tagged
    dup_cap_bytes = render_capture_envelope(dup_env)
    dup_cit = m1_art.backing.citations[0].model_copy(
        update={"capture_digest": dup_cap_digest, "citation_id": f"cit:{dup_cap_digest[7:39]}"}
    )
    dup_mappings = tuple(
        mapping.model_copy(
            update={
                "source_capture_digest": dup_cap_digest,
                "spans": tuple(
                    sp.model_copy(update={"content_digest": needle_digest}) for sp in mapping.spans
                ),
            }
        )
        for mapping in m1_art.backing.source_mappings
    )
    staged_dup = m1_art.model_copy(
        update={
            "lifecycle": m1_art.lifecycle.model_copy(
                update={"predecessor_digest": claim_artifact_digest(m1_art).tagged}
            ),
            "backing": m1_art.backing.model_copy(
                update={
                    "capture_digests": (dup_cap_digest,),
                    "citations": (dup_cit,),
                    "source_mappings": dup_mappings,
                }
            ),
        }
    )
    ws_obs, _coord = observe_next_workspace_with_coverage(
        cx._client,  # noqa: SLF001
        instance_id,
        ws,
        only_source_ids=("doc-p1.md",),
    )
    with dry_run_bodies():
        dry_store = instance.body_store()
        dry_store.store(needle)
        dry_store.store(dup_cap_bytes)
        dup_planner = _RepinPlanner(
            instance,
            head=head,
            read_at=head,
            evaluation_time=datetime.now(UTC),
            request=RepinRequest(
                all_stale=True,
                because="check ambiguous staged span",
                workspace_observation=ws_obs,
            ),
            staged_rebinds={m1_claim.claim: staged_dup},
        )
        dup_ok, dup_reason = dup_planner._check_upstream_health(m1_art)  # noqa: SLF001
    assert not dup_ok
    assert dup_reason == "upstream_workspace_citation_drifted"

    # Whole-file replacement citation on the same file STILL succeeds via digest verification.
    with cx.tx(because="Whole-file rebind plus repin succeeds", dry_run=True) as whole_tx:
        whole_tx.rebind(m1_claim.claim, cite=cite("p1.md", whole=True))
        whole_tx.repin(d1_claim.claim)
    assert whole_tx.receipt is not None and whole_tx.receipt.status == "would_accept"

    # P1 #3: Moving workspace source locator in the same write MUST refuse repin.
    p1.write_text("# P1\n\nUnique control v2.\n", encoding="utf-8")
    with pytest.raises(TxRefusalError) as move_exc:
        with cx.tx(because="Move workspace source and repin in one tx") as move_tx:
            move_tx._sources.append(  # noqa: SLF001
                WriteSourceRegistration(
                    source_id="doc-p1.md",
                    spec=WorkspaceSourceSpec(root="default", path="p1_moved.md"),
                    replace=True,
                )
            )
            move_tx.rebind(m1_claim.claim, cite=cite("p1.md:3"))
            move_tx.repin(d1_claim.claim)
    assert move_exc.value.error_code == "cruxible.repin.workspace_observation_stale"
    assert "changed locator" in str(move_exc.value)

    # P1 #1: Staged rebind replacing a fresh Capture with an expired replayable Capture MUST fail
    # (with a positive control proving a future effective_until Capture passes proposed_verdict).
    from datetime import timedelta

    now = datetime.now(UTC)
    fresh_env = orig_env.model_copy(
        update={
            "source_effective_time": SourceEffectiveTime(
                effective_from=datetime(2019, 1, 1, tzinfo=UTC),
                effective_until=now + timedelta(hours=1),
            )
        }
    )
    expired_env = orig_env.model_copy(
        update={
            "source_effective_time": SourceEffectiveTime(
                effective_from=datetime(2019, 1, 1, tzinfo=UTC),
                effective_until=datetime(2020, 1, 1, tzinfo=UTC),
            )
        }
    )
    with dry_run_bodies():
        dry_store = instance.body_store()
        fresh_digest = capture_digest(fresh_env).tagged
        dry_store.store(render_capture_envelope(fresh_env))
        fresh_cit = m1_art.backing.citations[0].model_copy(
            update={"capture_digest": fresh_digest, "citation_id": f"cit:{fresh_digest[7:39]}"}
        )
        staged_fresh = m1_art.model_copy(
            update={
                "lifecycle": m1_art.lifecycle.model_copy(
                    update={"predecessor_digest": claim_artifact_digest(m1_art).tagged}
                ),
                "backing": m1_art.backing.model_copy(
                    update={"capture_digests": (fresh_digest,), "citations": (fresh_cit,)}
                ),
            }
        )
        fresh_planner = _RepinPlanner(
            instance,
            head=head,
            read_at=head,
            evaluation_time=now,
            request=RepinRequest(all_stale=True, because="check fresh staged capture"),
            staged_rebinds={m1_claim.claim: staged_fresh},
        )
        fresh_ev = fresh_planner._evaluate_claim_evidence(m1_art, successor=staged_fresh)  # noqa: SLF001
        assert fresh_ev is not None and fresh_ev.proposed_verdict is not None
        assert fresh_ev.proposed_verdict.verdict == "supported"
        assert fresh_ev.proposed_verdict.currency == "current"

        expired_digest = capture_digest(expired_env).tagged
        dry_store.store(render_capture_envelope(expired_env))
        expired_cit = m1_art.backing.citations[0].model_copy(
            update={
                "capture_digest": expired_digest,
                "citation_id": f"cit:{expired_digest[7:39]}",
            }
        )
        staged_expired = m1_art.model_copy(
            update={
                "lifecycle": m1_art.lifecycle.model_copy(
                    update={"predecessor_digest": claim_artifact_digest(m1_art).tagged}
                ),
                "backing": m1_art.backing.model_copy(
                    update={"capture_digests": (expired_digest,), "citations": (expired_cit,)}
                ),
            }
        )
        planner = _RepinPlanner(
            instance,
            head=head,
            read_at=head,
            evaluation_time=now,
            request=RepinRequest(all_stale=True, because="check expired staged capture"),
            staged_rebinds={m1_claim.claim: staged_expired},
        )
        ok, reason = planner._check_upstream_health(m1_art)  # noqa: SLF001
    assert not ok
    assert reason == "upstream_rebind_loses_support"


def test_scalar_clear_strict_coordinate_and_next_facts_format_bump(
    playbill_http: tuple[TestClient, str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Astra R1 P2 #1 & #2: facts.FORMAT bumped to 25; scalar clear is strict and pinned."""
    from cruxible_client.authoring import tx as tx_mod
    from cruxible_client.contracts.errors import CruxibleError
    from cruxible_client.contracts.write import RetireChange
    from cruxible_core.consumers.next import facts

    assert facts.FORMAT >= 25

    client, instance_id, _reviewer_key = playbill_http
    ws = tmp_path / "ws"
    ws.mkdir(parents=True, exist_ok=True)
    f = ws / "spec.md"
    f.write_text("# Spec\n\nFact one.\n", encoding="utf-8")
    cx = _make_sdk(client, instance_id, ws)

    class NoteItem(Subject):
        kind = "test.note_item"
        status: str
        note: str | None = None

    with cx.tx(because="Seed item with note") as seed:
        seed.schema(NoteItem)
        seed.put(NoteItem(id="n1", status="open", note="hi"), cite=cite("spec.md:3"))
    coord_with_note = cx._client.head(instance_id).coordinate  # noqa: SLF001

    with cx.tx(because="Clear note") as clear_tx:
        clear_tx.update(NoteItem, "n1", note=None)
    assert clear_tx.receipt is not None and clear_tx.receipt.status == "accepted"

    # Reading at the earlier coordinate (where note was live) MUST emit RetireChange.
    pinned = cx.tx(because="Pinned clear checks at=", at=coord_with_note, dry_run=True)
    pinned.update(NoteItem, "n1", status="closed", note=None)
    assert any(
        isinstance(ch, RetireChange) and ch.target == "test.note_item/n1#test.note_item.note"
        for ch in pinned._changes  # noqa: SLF001
    )

    # With unpinned at=None, skipping an empty clear records _observed_clear_at guard.
    guarded = cx.tx(because="Empty clear pins observed head", at=None, dry_run=True)
    guarded.update(NoteItem, "n1", status="closed", note=None)
    assert guarded._observed_clear_at is not None  # noqa: SLF001
    assert not any(isinstance(ch, RetireChange) for ch in guarded._changes)  # noqa: SLF001

    # Astra R2 P1: A-to-B race where an unpinned empty clear observes A, another writer fills
    # the slot at B, and the same tx then stages a pipeline previewed at B MUST refuse.
    mixed = cx.tx(because="Mixed unpinned clear at A plus pipeline at B", at=None)
    mixed.update(NoteItem, "n1", note=None)
    with cx.tx(because="Concurrent writer fills note at B") as fill_tx:
        fill_tx.update(NoteItem, "n1", note="filled-at-B", cite=cite("spec.md:3"))
    cx.refresh()
    pipe_b = cx.pipeline(
        "test.note_sync",
        inputs={
            "feed": cx.file_input(
                "feed",
                capture_contract="test.note_feed",
                logical_source="note-feed",
                path_param="path",
            )
        },
        outputs=[NoteItem.emit(cx, role="normative", fields=("status",))],
    )
    mixed.stage(pipe_b)
    with pytest.raises(TxRefusalError) as race_exc:
        mixed.commit()
    assert race_exc.value.error_code == "cruxible.write.slot_changed"
    assert cx.get(NoteItem, "n1").note == "filled-at-B"

    # On a read error, fail closed (emit RetireChange instead of silently dropping the clear).
    def _fail_fetch(*args: object, **kwargs: object) -> object:
        raise CruxibleError("transient read error")

    monkeypatch.setattr(tx_mod, "_fetch_live_claims_for_subjects", _fail_fetch)
    fallback = cx.tx(because="Read error must not drop clear", dry_run=True)
    fallback.update(NoteItem, "n1", status="closed", note=None)
    assert any(
        isinstance(ch, RetireChange) and ch.target == "test.note_item/n1#test.note_item.note"
        for ch in fallback._changes  # noqa: SLF001
    )
