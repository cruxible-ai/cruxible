"""Tests for sdk-subject-key-roundtrip: .key accessor, default/explicit/composite/minted
round-trips, numeric-leading keys, distinct colliding keys, and ambiguity refusal."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, ClassVar

import pytest
from fastapi.testclient import TestClient

from cruxible_client import (
    ContendedClaimError,
    Cruxible,
    Field,
    Ref,
    SchemaDefinitionError,
    Subject,
    TxRefusalError,
    ref,
)
from cruxible_client.contracts.errors import ReadRefusalError
from cruxible_client.contracts.write import CreateChange, CreateKeyPart, SetChange, WriteRequest
from cruxible_client.transport.http import CruxibleClient
from tests.test_server.conftest import playbill_http  # noqa: F401


class Advisory(Subject):
    kind: ClassVar[str] = "sk.advisory"
    status: str
    note: str | None = None


class AdvisoryLink(Subject):
    kind: ClassVar[str] = "sk.advisory_link"
    target: Ref[Advisory]


class ExplicitField(Subject):
    kind: ClassVar[str] = "sk.explicit_field"
    code: Annotated[str, Field(key=True)]
    status: str


class ExplicitTuple(Subject):
    kind: ClassVar[str] = "sk.explicit_tuple"
    key: ClassVar[tuple[str, ...]] = ("code",)
    code: str
    status: str


class PriceTuple(Subject):
    kind: ClassVar[str] = "sk.price_tuple"
    key: ClassVar[tuple[str, ...]] = ("ticker", "date")
    ticker: str
    date: str
    amount: int


class ExtendedPriceTuple(PriceTuple):
    kind: ClassVar[str] = "sk.price_tuple_ext"
    currency: str = "USD"


class PriceField(Subject):
    kind: ClassVar[str] = "sk.price_field"
    ticker: Annotated[str, Field(key=True)]
    date: Annotated[str, Field(key=True)]
    amount: int


class MintedTicket(Subject):
    kind: ClassVar[str] = "sk.minted_ticket"
    minted: ClassVar[bool] = True
    title: str


class HintAdvisory(Subject):
    kind: ClassVar[str] = "sk.hint_advisory"
    uniqueness: ClassVar[str] = "hint"  # type: ignore[assignment]
    status: str


def _make_sdk(client: TestClient, instance_id: str, workspace: Path) -> Cruxible:
    transport = CruxibleClient(base_url="http://testserver")
    transport._client._client = client  # type: ignore[attr-defined]  # noqa: SLF001
    workspace.mkdir(parents=True, exist_ok=True)
    return Cruxible._from_client(  # noqa: SLF001
        transport,
        instance_id=instance_id,
        workspace=workspace,
        clock=lambda: datetime(2026, 12, 11, 12, tzinfo=UTC),
    )


def test_subject_class_key_declarations_and_instance_key_accessor_unit() -> None:
    """Class .key stays a tuple of declared key names while instance .key exposes authored key."""
    # Class-level declarations preserved across all styles & inheritance.
    assert Advisory.key == ()
    assert Advisory.key_fields() == ()
    assert ExplicitField.key == ()
    assert [f.name for f in ExplicitField.key_fields()] == ["code"]
    assert ExplicitTuple.key == ("code",)
    assert [f.name for f in ExplicitTuple.key_fields()] == ["code"]
    assert PriceTuple.key == ("ticker", "date")
    assert [f.name for f in PriceTuple.key_fields()] == ["ticker", "date"]
    assert ExtendedPriceTuple.key == ("ticker", "date")
    assert [f.name for f in ExtendedPriceTuple.key_fields()] == ["ticker", "date"]
    assert PriceField.key == ()
    assert [f.name for f in PriceField.key_fields()] == ["ticker", "date"]
    assert MintedTicket.key == ()
    assert MintedTicket.key_fields() == ()

    # Default-key instance accessor.
    adv = Advisory(id="ADV-004", status="open")
    assert adv.id == "ADV-004"
    assert adv.key == "ADV-004"
    assert adv.to_dict() == {"id": "ADV-004", "key": "ADV-004", "status": "open", "note": None}

    adv_by_key = Advisory(key="ADV-004", status="open")
    assert adv_by_key.id == ""
    assert adv_by_key.key == "ADV-004"

    adv_canon = Advisory(id="adv-004", key="ADV-004", status="open")
    assert adv_canon.id == "adv-004"
    assert adv_canon.key == "ADV-004"
    assert adv_canon.ref == Ref("sk.advisory", "adv-004")
    assert Advisory(**adv_canon.to_dict()) == adv_canon

    adv_unkeyed = Advisory(status="open")
    assert adv_unkeyed.id == ""
    assert adv_unkeyed.key is None

    # Explicit single-key instance accessor (both declaration styles).
    exp_f = ExplicitField(code="ADV-004", status="open")
    assert exp_f.key == "ADV-004"
    assert exp_f.key == exp_f.code
    exp_t = ExplicitTuple(code="ADV-004", status="open")
    assert exp_t.key == "ADV-004"
    assert exp_t.key == exp_t.code

    # Composite-key instance accessor (mapping of declared key fields only).
    pt = PriceTuple(id="aapl--2026-12-11", ticker="AAPL", date="2026-12-11", amount=195)
    assert pt.key == {"ticker": "AAPL", "date": "2026-12-11"}
    assert list(pt.key.keys()) == ["ticker", "date"]
    mutated = pt.key
    mutated["ticker"] = "MSFT"
    assert pt.key == {"ticker": "AAPL", "date": "2026-12-11"}

    pf = PriceField(id="aapl--2026-12-11", ticker="AAPL", date="2026-12-11", amount=195)
    assert pf.key == {"ticker": "AAPL", "date": "2026-12-11"}
    assert list(pf.key.keys()) == ["ticker", "date"]

    ext = ExtendedPriceTuple(ticker="AAPL", date="2026-12-11", amount=195)
    assert ext.key == {"ticker": "AAPL", "date": "2026-12-11"}

    # Minted instance accessor.
    minted = MintedTicket(title="rotate-key")
    assert minted.key is None
    assert minted.to_dict() == {"id": "", "title": "rotate-key"}

    # .key is read-only on instances.
    with pytest.raises(AttributeError):
        adv.key = "OTHER"  # type: ignore[misc]

    # Reject invalid key= kwargs and bad class declarations.
    with pytest.raises(TypeError, match="declares key field"):
        ExplicitField(code="ADV-004", key="ADV-004", status="open")
    with pytest.raises(TypeError, match="declares key field"):
        PriceTuple(ticker="AAPL", date="2026-12-11", amount=1, key={"ticker": "AAPL"})
    with pytest.raises(TypeError, match="minted"):
        MintedTicket(key="x", title="bad")
    with pytest.raises(TypeError, match="expected str, int, bool, or None"):
        Advisory(key=1.5, status="open")
    with pytest.raises(TypeError, match="expected str, int, bool, or None"):
        Advisory(key=["bad"], status="open")
    with pytest.raises(ValueError, match="non-empty string"):
        Advisory(key="", status="open")
    # Native scalar int/bool default keys preserve type and falsy values (0 vs False).
    zero_key = Advisory(key=0, status="open")
    false_key = Advisory(key=False, status="open")
    assert zero_key.key == 0 and type(zero_key.key) is int
    assert false_key.key is False and type(false_key.key) is bool
    assert zero_key != false_key
    assert zero_key.to_dict()["key"] == 0 and type(zero_key.to_dict()["key"]) is int
    assert false_key.to_dict()["key"] is False and type(false_key.to_dict()["key"]) is bool
    assert Advisory(**zero_key.to_dict()) == zero_key
    assert Advisory(**false_key.to_dict()) == false_key
    with pytest.raises(SchemaDefinitionError, match=r"tuple of field name strings"):

        class _BadKey(Subject):
            kind: ClassVar[str] = "sk.bad_key"
            key = "code"  # type: ignore[assignment]
            code: str

    # Contended default key Claim refuses safely on .key and .to_dict().
    contended = Advisory._from_read(  # noqa: SLF001
        subject_id="adv-004",
        values={"status": "open", "note": None},
        claims_by_field={},
        conflicts_by_field={},
        default_key=None,
        default_key_conflict=("claim-a", "claim-b"),
    )
    with pytest.raises(ContendedClaimError, match="sk.advisory/adv-004#id"):
        _ = contended.key
    with pytest.raises(ContendedClaimError, match="sk.advisory/adv-004#id"):
        _ = contended.to_dict()


def test_default_key_case_preserving_and_numeric_leading_roundtrip(
    playbill_http: tuple[TestClient, str, Path],  # noqa: F811
    tmp_path: Path,
) -> None:
    """Default-key ADV-004 and numeric-leading hashes round-trip cleanly without extra claims."""
    client, instance_id, _key = playbill_http
    cx = _make_sdk(client, instance_id, tmp_path / "ws")

    with cx.tx(because="Seed default-key Advisory schema") as tx:
        tx.schema(Advisory, AdvisoryLink)
    assert tx.receipt is not None and tx.receipt.status == "accepted"

    # Confirm no extra key ClaimType exists beyond the existing {kind}.id ClaimType.
    advisory_cts = sorted(
        row["predicate"]
        for row in cx.query("ClaimType").rows
        if str(row.get("predicate", "")).startswith("sk.advisory.")
    )
    assert advisory_cts == ["sk.advisory.id", "sk.advisory.note", "sk.advisory.status"]

    # 1. Mixed-case default key: ADV-004 -> canonical adv-004.
    with cx.tx(because="Create ADV-004") as tx:
        adv_ref = tx.put(Advisory(id="ADV-004", status="open", note="initial"))
    assert adv_ref == Ref("sk.advisory", "adv-004")

    listed = cx.list(Advisory)
    assert len(listed) == 1
    row = listed[0]
    assert row.id == "adv-004"
    assert row.ref == Ref("sk.advisory", "adv-004")
    assert row.key == "ADV-004"
    assert row.status == "open"
    assert row.note == "initial"
    assert row.to_dict() == {
        "id": "adv-004",
        "key": "ADV-004",
        "status": "open",
        "note": "initial",
    }
    assert Advisory(**row.to_dict()) == row

    # Direct cx.get by canonical ID and by original authored key both preserve .id/.ref/.key.
    by_id = cx.get(Advisory, "adv-004")
    by_key = cx.get(Advisory, "ADV-004")
    assert by_id == row and by_key == row
    assert by_key.id == "adv-004" and by_key.key == "ADV-004"

    # Round-trip unchanged to_dict() -> 1 Subject, no duplicate adv-004-<hex>.
    with cx.tx(because="Round-trip unchanged ADV-004") as tx:
        rt_ref = tx.put(Advisory(**row.to_dict()))
    assert rt_ref == Ref("sk.advisory", "adv-004")
    after_rt = cx.list(Advisory)
    assert len(after_rt) == 1
    assert after_rt[0].id == "adv-004" and after_rt[0].key == "ADV-004"

    # Round-trip modified to_dict() -> updates in place preserving key.
    with cx.tx(because="Update ADV-004 through reconstructed dict") as tx:
        tx.put(Advisory(**dict(row.to_dict(), status="triaged")))
    after_upd = cx.list(Advisory)
    assert len(after_upd) == 1
    assert after_upd[0].id == "adv-004"
    assert after_upd[0].key == "ADV-004"
    assert after_upd[0].status == "triaged"
    assert after_upd[0].note == "initial"

    # Put using explicit key= kwarg updates the same Subject and reconciles note=None.
    with cx.tx(because="Update ADV-004 by key= and clear note") as tx:
        tx.put(Advisory(key="ADV-004", status="closed", note=None))
    after_key_put = cx.list(Advisory)
    assert len(after_key_put) == 1
    assert after_key_put[0].id == "adv-004"
    assert after_key_put[0].key == "ADV-004"
    assert after_key_put[0].status == "closed"
    assert after_key_put[0].note is None

    # 2. Numeric-leading hash key: canonical ID gets 'x' prefix, .key preserves raw hash.
    raw_hash = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
    with cx.tx(because="Create numeric-leading hash advisory") as tx:
        hash_ref = tx.put(Advisory(id=raw_hash, status="open"))
    assert hash_ref.id == f"x{raw_hash}"
    hash_row = cx.get(Advisory, raw_hash)
    assert hash_row.id == f"x{raw_hash}"
    assert hash_row.ref == Ref("sk.advisory", f"x{raw_hash}")
    assert hash_row.key == raw_hash

    with cx.tx(because="Round-trip numeric-leading hash") as tx:
        tx.put(Advisory(**dict(hash_row.to_dict(), status="verified")))
    hash_again = cx.get(Advisory, hash_row.ref)
    assert hash_again.id == f"x{raw_hash}"
    assert hash_again.key == raw_hash
    assert hash_again.status == "verified"
    assert len(cx.list(Advisory)) == 2

    # Distinct literal 'x'-prefixed key collides in slug with numeric-leading hash safely.
    with cx.tx(because="Create distinct literal x-prefixed key") as tx:
        x_ref = tx.put(Advisory(id=f"x{raw_hash}", status="literal_x"))
    assert x_ref.id != f"x{raw_hash}"
    x_row = cx.get(Advisory, x_ref)
    assert x_row.key == f"x{raw_hash}"
    assert x_row.status == "literal_x"
    assert cx.get(Advisory, hash_row.ref).status == "verified"

    # Round-trip both colliding hash rows -> still distinct, zero conflation.
    with cx.tx(because="Round-trip both numeric-leading and literal-x keys") as tx:
        tx.put(Advisory(**hash_again.to_dict()))
        tx.put(Advisory(**x_row.to_dict()))
    all_rows = {r.key: r for r in cx.list(Advisory)}
    assert set(all_rows) == {"ADV-004", raw_hash, f"x{raw_hash}"}
    assert all_rows[raw_hash].id == f"x{raw_hash}"
    assert all_rows[f"x{raw_hash}"].id == x_ref.id


def test_distinct_colliding_keys_do_not_conflate_and_same_tx_refs_stay_isolated(
    playbill_http: tuple[TestClient, str, Path],  # noqa: F811
    tmp_path: Path,
) -> None:
    """Distinct keys whose normalized slugs collide stay separate on default and explicit models."""
    client, instance_id, _key = playbill_http
    cx = _make_sdk(client, instance_id, tmp_path / "ws")

    with cx.tx(because="Seed default and explicit models") as tx:
        tx.schema(Advisory, AdvisoryLink, ExplicitField, ExplicitTuple)

    # Seed ADV-004 with note="keep-me" on default-key Advisory.
    with cx.tx(because="Seed uppercase ADV-004") as tx:
        tx.put(Advisory(id="ADV-004", status="open", note="keep-me"))
        tx.put(ExplicitField(code="ADV-004", status="open"))
        tx.put(ExplicitTuple(code="ADV-004", status="open"))

    # Deliberately add distinct lowercase adv-004 AND link to existing canonical adv-004 in same tx.
    with cx.tx(because="Add distinct lowercase adv-004 without conflating ADV-004") as tx:
        lower_ref = tx.put(Advisory(id="adv-004", status="closed", note=None))
        # Existing canonical ref("sk.advisory/adv-004") must still point to ADV-004, not lower_ref!
        tx.put(AdvisoryLink(id="link-upper", target=ref(Advisory, "adv-004")))
        tx.put(AdvisoryLink(id="link-lower", target=lower_ref))
        tx.put(ExplicitField(code="adv-004", status="closed"))
        tx.put(ExplicitTuple(code="adv-004", status="closed"))

    assert lower_ref.id != "adv-004" and lower_ref.id.startswith("adv-004-")
    advisories = {r.key: r for r in cx.list(Advisory)}
    assert set(advisories) == {"ADV-004", "adv-004"}
    assert advisories["ADV-004"].id == "adv-004"
    assert advisories["ADV-004"].status == "open"
    assert advisories["ADV-004"].note == "keep-me"
    assert advisories["adv-004"].id == lower_ref.id
    assert advisories["adv-004"].status == "closed"
    assert advisories["adv-004"].note is None

    assert cx.get(AdvisoryLink, "link-upper").target == Ref("sk.advisory", "adv-004")
    assert cx.get(AdvisoryLink, "link-lower").target == lower_ref

    # Round-tripping both colliding default-key rows preserves both Subjects distinctly.
    with cx.tx(because="Round-trip both colliding default-key advisories") as tx:
        tx.put(Advisory(**advisories["ADV-004"].to_dict()))
        tx.put(Advisory(**advisories["adv-004"].to_dict()))
    advisories_after = {r.key: r for r in cx.list(Advisory)}
    assert len(advisories_after) == 2
    assert advisories_after["ADV-004"].id == "adv-004"
    assert advisories_after["ADV-004"].note == "keep-me"
    assert advisories_after["adv-004"].id == lower_ref.id
    assert advisories_after["adv-004"].status == "closed"

    # Punctuation-colliding default keys ("A_B" vs "A-B") stay distinct too.
    with cx.tx(because="Add punctuation-colliding keys") as tx:
        tx.put(Advisory(id="A_B", status="underscore"))
        tx.put(Advisory(id="A-B", status="hyphen"))
    punct_rows = {r.key: r for r in cx.list(Advisory) if r.key in {"A_B", "A-B"}}
    assert len(punct_rows) == 2
    assert punct_rows["A_B"].id != punct_rows["A-B"].id
    with cx.tx(because="Round-trip punctuation-colliding keys") as tx:
        for row in punct_rows.values():
            tx.put(Advisory(**row.to_dict()))
    assert len([r for r in cx.list(Advisory) if r.key in {"A_B", "A-B"}]) == 2

    # Explicit single-key models (Field(key=True) and class key tuple) preserve both keys & .key.
    for explicit_cls in (ExplicitField, ExplicitTuple):
        rows = {r.key: r for r in cx.list(explicit_cls)}
        assert set(rows) == {"ADV-004", "adv-004"}
        assert rows["ADV-004"].id == "adv-004"
        assert rows["ADV-004"].key == rows["ADV-004"].code == "ADV-004"
        assert rows["adv-004"].id != "adv-004"
        assert rows["adv-004"].key == rows["adv-004"].code == "adv-004"
        with cx.tx(because=f"Round-trip {explicit_cls.__name__}") as tx:
            for row in rows.values():
                tx.put(explicit_cls(**row.to_dict()))
        assert len(cx.list(explicit_cls)) == 2


def test_composite_keys_and_minted_subject_key_roundtrip(
    playbill_http: tuple[TestClient, str, Path],  # noqa: F811
    tmp_path: Path,
) -> None:
    """Composite keys (tuple & Field(key=True)) return named mapping; minted returns None."""
    client, instance_id, _key = playbill_http
    cx = _make_sdk(client, instance_id, tmp_path / "ws")

    with cx.tx(because="Seed composite and minted models") as tx:
        tx.schema(PriceTuple, PriceField, MintedTicket)

    # Confirm no synthetic key ClaimTypes were created for composite or minted models.
    all_preds = {str(row.get("predicate", "")) for row in cx.query("ClaimType").rows}
    assert "sk.price_tuple.id" not in all_preds
    assert "sk.price_field.id" not in all_preds
    assert "sk.minted_ticket.id" not in all_preds

    # Composite keys: both class tuple and Field(key=True) declarations.
    for model_cls in (PriceTuple, PriceField):
        with cx.tx(because=f"Seed {model_cls.__name__}") as tx:
            tx.put(model_cls(ticker="AAPL", date="2026-12-11", amount=195))
        (row,) = cx.list(model_cls)
        assert row.id == "aapl--2026-12-11"
        assert row.ref == Ref(model_cls.subject_kind(), "aapl--2026-12-11")
        assert row.key == {"ticker": "AAPL", "date": "2026-12-11"}
        assert "amount" not in row.key and "id" not in row.key

        with cx.tx(because=f"Round-trip {model_cls.__name__}") as tx:
            tx.put(model_cls(**row.to_dict()))
        (rt_row,) = cx.list(model_cls)
        assert rt_row.id == "aapl--2026-12-11"
        assert rt_row.key == {"ticker": "AAPL", "date": "2026-12-11"}
        assert rt_row.amount == 195

        with cx.tx(because=f"Update {model_cls.__name__} via reconstructed dict") as tx:
            tx.put(model_cls(**dict(rt_row.to_dict(), amount=201)))
        (updated,) = cx.list(model_cls)
        assert updated.id == "aapl--2026-12-11"
        assert updated.key == {"ticker": "AAPL", "date": "2026-12-11"}
        assert updated.amount == 201

        # Distinct lowercase ticker creates a second distinct Subject without conflation.
        with cx.tx(because=f"Create lowercase ticker collision for {model_cls.__name__}") as tx:
            tx.put(model_cls(ticker="aapl", date="2026-12-11", amount=10))
        by_ticker = {r.key["ticker"]: r for r in cx.list(model_cls)}
        assert set(by_ticker) == {"AAPL", "aapl"}
        assert by_ticker["AAPL"].id == "aapl--2026-12-11"
        assert by_ticker["aapl"].id != "aapl--2026-12-11"

    # Minted Subject: .key is None, .id/.ref and to_dict() round-trip cleanly.
    with cx.tx(because="Create minted ticket") as tx:
        ticket_ref = tx.put(MintedTicket(title="original"))
    (first,) = cx.list(MintedTicket)
    assert first.key is None
    assert first.id == ticket_ref.id and first.ref == ticket_ref
    assert first.to_dict() == {"id": ticket_ref.id, "title": "original"}

    with cx.tx(because="Round-trip minted ticket") as tx:
        tx.put(MintedTicket(**first.to_dict()))
    (second,) = cx.list(MintedTicket)
    assert second.key is None
    assert second.id == first.id and second.ref == first.ref
    assert second.title == "original"

    with cx.tx(because="Update minted ticket via reconstructed dict") as tx:
        tx.put(MintedTicket(**dict(second.to_dict(), title="updated")))
    (last,) = cx.list(MintedTicket)
    assert last.key is None
    assert last.id == first.id and last.ref == first.ref
    assert last.title == "updated"


def test_ambiguous_key_holders_refuse_safely(
    playbill_http: tuple[TestClient, str, Path],  # noqa: F811
    tmp_path: Path,
) -> None:
    """When two live Subjects hold the same hint key, lookup and put refuse ambiguity safely."""
    client, instance_id, _key = playbill_http
    cx = _make_sdk(client, instance_id, tmp_path / "ws")

    with cx.tx(because="Seed hint-uniqueness advisory model") as tx:
        tx.schema(HintAdvisory)
        first_ref = tx.put(HintAdvisory(id="ADV-004", status="first"))
    assert first_ref == Ref("sk.hint_advisory", "adv-004")

    # Explicitly create a second live holder of the same authored key "ADV-004".
    raw = cx._client.write(  # noqa: SLF001
        instance_id,
        request=WriteRequest(
            because="Create deliberate second hint holder of ADV-004",
            changes=(
                CreateChange(
                    subject_kind="sk.hint_advisory",
                    label="second_holder",
                    key=(CreateKeyPart(predicate="sk.hint_advisory.id", value="ADV-004"),),
                    create_new=True,
                ),
                SetChange(
                    subject={"created": "second_holder"},  # type: ignore[arg-type]
                    field="sk.hint_advisory.status",
                    value="second",
                ),
            ),
        ),
    )
    assert raw.status == "accepted", raw

    rows = sorted(cx.list(HintAdvisory), key=lambda r: r.id)
    assert len(rows) == 2
    assert all(r.key == "ADV-004" for r in rows)

    # Resolving by ambiguous authored key refuses safely.
    with pytest.raises(ReadRefusalError) as get_refused:
        cx.get(HintAdvisory, "ADV-004")
    assert "ambiguous" in get_refused.value.error_code

    # Putting by ambiguous authored key refuses safely (never silently overwrites one).
    with pytest.raises(TxRefusalError) as put_refused:
        with cx.tx(because="Attempt ambiguous put") as tx:
            tx.put(HintAdvisory(id="ADV-004", status="ambiguous"))
    assert "ambiguous" in put_refused.value.error_code

    with pytest.raises(TxRefusalError) as rt_refused:
        with cx.tx(because="Attempt ambiguous round-trip put") as tx:
            tx.put(HintAdvisory(**rows[0].to_dict()))
    assert "ambiguous" in rt_refused.value.error_code

    # Targeting an exact holder by canonical ref succeeds cleanly.
    with cx.tx(because="Update exact holder by canonical ref") as tx:
        tx.update(HintAdvisory, rows[0].ref, status="updated-first")
    assert cx.get(HintAdvisory, rows[0].ref).status == "updated-first"
    assert cx.get(HintAdvisory, rows[1].ref).status == "second"


@pytest.mark.parametrize("owner_form", ["typed", "raw_key", "raw_positional"])
def test_restaged_existing_key_endpoint_reconciles_optional_and_many_removals(
    owner_form: str,
    playbill_http: tuple[TestClient, str, Path],  # noqa: F811
    tmp_path: Path,
) -> None:
    """Re-staging an existing Subject key endpoint still reconciles note=None and list removals."""

    class KeyOwner(Subject):
        kind: ClassVar[str] = "sk.key_owner"
        name: str

    class OwnedSlot(Subject):
        kind: ClassVar[str] = "sk.owned_slot"
        key: ClassVar[tuple[str, ...]] = ("owner", "code")
        owner: Ref[KeyOwner]
        code: str
        note: str | None = None
        tags: list[str] = []
        reviewers: list[Ref[KeyOwner]] = []

    client, instance_id, _key = playbill_http
    cx = _make_sdk(client, instance_id, tmp_path / "ws")

    with cx.tx(because="Seed owner and composite owned slot") as tx:
        tx.schema(KeyOwner, OwnedSlot)
        o1 = tx.put(KeyOwner(id="OWN-1", name="Alice"))
        o2 = tx.put(KeyOwner(id="OWN-2", name="Bob"))
        tx.put(
            OwnedSlot(
                owner=o1,
                code="C-1",
                note="keep-until-cleared",
                tags=["alpha", "beta"],
                reviewers=[o1, o2],
            )
        )

    (before,) = cx.list(OwnedSlot)
    assert before.note == "keep-until-cleared"
    assert sorted(before.tags) == ["alpha", "beta"]
    assert {r.id for r in before.reviewers} == {"own-1", "own-2"}

    # Re-stage the existing owner in the same tx as updating the composite record to clear note,
    # drop "beta" from tags, and keep o1 while dropping o2 from reviewers.
    with cx.tx(because="Re-stage existing owner and clear optional/many fields on pair") as tx:
        if owner_form == "raw_positional":
            o1_again = tx.put_raw(KeyOwner.kind, "OWN-1", name="Alice-2")
        elif owner_form == "raw_key":
            o1_again = tx.put_raw(KeyOwner.kind, create_key={"id": "OWN-1"}, name="Alice-2")
        else:
            owner_row = cx.get(KeyOwner, "own-1")
            o1_again = tx.put(KeyOwner(**dict(owner_row.to_dict(), name="Alice-2")))
        tx.put(
            OwnedSlot(
                **dict(
                    before.to_dict(),
                    owner=o1_again,
                    note=None,
                    tags=["alpha"],
                    reviewers=[o1_again],
                )
            )
        )

    (after,) = cx.list(OwnedSlot)
    assert after.id == before.id
    assert after.note is None
    assert after.tags == ["alpha"]
    assert [r.id for r in after.reviewers] == ["own-1"]
    (retained,) = after.claims("reviewers")
    assert retained.claim_id in {claim.claim_id for claim in before.claims("reviewers")}
    assert cx.get(KeyOwner, "own-1").name == "Alice-2"


def test_native_int_and_bool_implicit_id_schemas_roundtrip(
    playbill_http: tuple[TestClient, str, Path],  # noqa: F811
    tmp_path: Path,
) -> None:
    """Existing implicit .id schemas typed as int or bool round-trip falsy and truthy keys."""
    from cruxible_client.contracts.authoring.inputs import (
        ClaimTypeInput,
        SubjectKindInput,
    )
    from cruxible_client.contracts.claim_type_inputs import (
        ClaimTypeInputRecord,
        lower_claim_type_input,
    )
    from cruxible_client.contracts.shapes import BoolType, IntType

    class IntKeyed(Subject):
        kind: ClassVar[str] = "sk.int_keyed"
        label: str

    class BoolKeyed(Subject):
        kind: ClassVar[str] = "sk.bool_keyed"
        label: str

    client, instance_id, _key = playbill_http
    cx = _make_sdk(client, instance_id, tmp_path / "ws")

    with cx.tx(because="Seed int and bool implicit .id schemas") as tx:
        tx.add_definitions(
            ClaimTypeInput(
                kind="claim_type",
                claim_type=lower_claim_type_input(
                    ClaimTypeInputRecord(
                        predicate="sk.int_keyed.id",
                        cardinality="one",
                        allowed_subject_kinds=("sk.int_keyed",),
                        value=IntType(),
                        evidence_requirement="none",
                    ),
                    tree={},
                ),
            ),
            SubjectKindInput(
                kind="subject_kind",
                name="sk.int_keyed",
                keys=("sk.int_keyed.id",),
                uniqueness="unique",
            ),
            ClaimTypeInput(
                kind="claim_type",
                claim_type=lower_claim_type_input(
                    ClaimTypeInputRecord(
                        predicate="sk.bool_keyed.id",
                        cardinality="one",
                        allowed_subject_kinds=("sk.bool_keyed",),
                        value=BoolType(),
                        evidence_requirement="none",
                    ),
                    tree={},
                ),
            ),
            SubjectKindInput(
                kind="subject_kind",
                name="sk.bool_keyed",
                keys=("sk.bool_keyed.id",),
                uniqueness="unique",
            ),
        )
    with cx.tx(because="Add label fields onto existing int/bool .id schemas") as tx:
        tx.schema(IntKeyed, BoolKeyed)

    with cx.tx(because="Write falsy and truthy native scalar keys") as tx:
        r_zero = tx.put(IntKeyed(key=0, label="zero"))
        r_42 = tx.put(IntKeyed(key=42, label="forty-two"))
        r_false = tx.put(BoolKeyed(key=False, label="no"))
        r_true = tx.put(BoolKeyed(key=True, label="yes"))

    int_rows = {r.key: r for r in cx.list(IntKeyed)}
    assert set(int_rows) == {0, 42}
    assert type(int_rows[0].key) is int and int_rows[0].id == r_zero.id
    assert type(int_rows[42].key) is int and int_rows[42].id == r_42.id

    bool_rows = {r.key: r for r in cx.list(BoolKeyed)}
    assert set(bool_rows) == {False, True}
    assert type(bool_rows[False].key) is bool and bool_rows[False].id == r_false.id
    assert type(bool_rows[True].key) is bool and bool_rows[True].id == r_true.id

    # Round-trip and update via to_dict() preserving identity and native scalar keys.
    with cx.tx(because="Round-trip native int and bool keys") as tx:
        tx.put(IntKeyed(**dict(int_rows[0].to_dict(), label="zero-v2")))
        tx.put(IntKeyed(**int_rows[42].to_dict()))
        tx.put(BoolKeyed(**dict(bool_rows[False].to_dict(), label="no-v2")))
        tx.put(BoolKeyed(**bool_rows[True].to_dict()))

    int_after = {r.key: r for r in cx.list(IntKeyed)}
    assert len(int_after) == 2
    assert int_after[0].id == r_zero.id and int_after[0].label == "zero-v2"
    assert int_after[42].id == r_42.id and int_after[42].label == "forty-two"

    bool_after = {r.key: r for r in cx.list(BoolKeyed)}
    assert len(bool_after) == 2
    assert bool_after[False].id == r_false.id and bool_after[False].label == "no-v2"
    assert bool_after[True].id == r_true.id and bool_after[True].label == "yes"


@pytest.mark.parametrize(
    "target_form",
    ["authored", "qualified_authored", "canonical", "ref_canonical", "ref_authored"],
)
def test_tx_update_reconciles_authored_keys_clears_and_collections(
    target_form: str,
    playbill_http: tuple[TestClient, str, Path],  # noqa: F811
    tmp_path: Path,
) -> None:
    """tx.update resolves authored/canonical/Ref targets once for mixed and removal-only writes."""

    class Reviewer(Subject):
        kind: ClassVar[str] = "sk.upd_reviewer"
        name: str

    class Case(Subject):
        kind: ClassVar[str] = "sk.upd_case"
        status: str
        note: str | None = None
        tags: list[str] = []
        reviewers: list[Ref[Reviewer]] = []

    client, instance_id, _key = playbill_http
    cx = _make_sdk(client, instance_id, tmp_path / "ws")

    with cx.tx(because="Seed case and reviewers for update reconciliation") as tx:
        tx.schema(Reviewer, Case)
        r1 = tx.put(Reviewer(id="REV-1", name="Alice"))
        r2 = tx.put(Reviewer(id="REV-2", name="Bob"))
        tx.put(
            Case(
                id="ADV-004",
                status="open",
                note="old",
                tags=["x", "y"],
                reviewers=[r1, r2],
            )
        )
        tx.put(Case(id="OTHER", status="open", tags=["x"]))

    before = cx.get(Case, "adv-004")
    before_tag_x_id = next(c.claim_id for c in before.claims("tags") if c.value == "x")
    before_rev_1_id = next(
        c.claim_id
        for c in before.claims("reviewers")
        if str(c.value).endswith("/rev-1.json") or c.value == "sk.upd_reviewer/rev-1"
    )

    if target_form == "authored":
        target_arg: str | Ref[Case] = "ADV-004"
    elif target_form == "qualified_authored":
        target_arg = "sk.upd_case/ADV-004"
    elif target_form == "canonical":
        target_arg = "adv-004"
    elif target_form == "ref_canonical":
        target_arg = before.ref
    else:
        target_arg = Ref("sk.upd_case", "ADV-004")

    # Mixed update: scalar set + optional scalar clear + scalar & ref collection removals.
    # Also pass an authored-key Ref for the retained reviewer to verify ref-item resolution.
    with cx.tx(because="Clear note, remove tag and reviewer, mark reviewed") as tx:
        updated_ref = tx.update(
            Case,
            target_arg,
            status="reviewed",
            note=None,
            tags=["x"],
            reviewers=[ref(Reviewer, "REV-1")],
        )
    assert tx.receipt is not None and tx.receipt.status == "accepted"
    assert updated_ref == Ref("sk.upd_case", "adv-004")

    after = cx.get(Case, "adv-004")
    assert after.status == "reviewed"
    assert after.note is None
    assert after.tags == ["x"]
    assert after.reviewers == [r1]
    # Surviving collection members keep their original Claim identities unchanged.
    assert [c.claim_id for c in after.claims("tags")] == [before_tag_x_id]
    assert [c.claim_id for c in after.claims("reviewers")] == [before_rev_1_id]

    # Removal-only writes via authored key: scalar clear alone, scalar list clear, ref list clear.
    with cx.tx(because="Restore note to test solo optional clear via authored key") as tx:
        tx.update(Case, "ADV-004", note="temp")
    assert cx.get(Case, "adv-004").note == "temp"

    with cx.tx(because="Solo optional clear via authored key") as tx:
        tx.update(Case, "ADV-004", note=None)
    assert tx.receipt is not None and tx.receipt.status == "accepted"
    assert cx.get(Case, "adv-004").note is None

    # Repeat solo clear on now-empty slot via authored key -> unchanged.
    with cx.tx(because="Repeat solo clear on empty slot via authored key") as tx:
        tx.update(Case, "ADV-004", note=None)
    assert tx.receipt is not None and tx.receipt.status == "unchanged"

    with cx.tx(because="Solo scalar collection removal via authored key") as tx:
        tx.update(Case, "ADV-004", tags=[])
    assert tx.receipt is not None and tx.receipt.status == "accepted"
    assert cx.get(Case, "adv-004").tags == []

    with cx.tx(because="Solo ref collection removal via authored key") as tx:
        tx.update(Case, "ADV-004", reviewers=[])
    assert tx.receipt is not None and tx.receipt.status == "accepted"
    assert cx.get(Case, "adv-004").reviewers == []

    # Missing Subject refuses instead of silently returning unchanged on removal-only writes.
    with pytest.raises(TxRefusalError):
        with cx.tx(because="Clear note on missing subject") as tx:
            tx.update(Case, "DOES-NOT-EXIST", note=None)
    with pytest.raises(TxRefusalError) as missing_exc:
        with cx.tx(because="Clear tags on missing subject") as tx:
            tx.update(Case, "DOES-NOT-EXIST", tags=[])
    assert missing_exc.value.error_code == "cruxible.write.subject_not_found"


def test_tx_update_collisions_ambiguity_survivor_staged_refs_and_no_scans(
    playbill_http: tuple[TestClient, str, Path],  # noqa: F811
    tmp_path: Path,
) -> None:
    """tx.update preserves literal IDs, survivors, staged refs, ambiguity refusal, and no scans."""
    from cruxible_client.contracts.write import AddChange

    class Member(Subject):
        kind: ClassVar[str] = "sk.upd_member"
        name: str

    class Case(Subject):
        kind: ClassVar[str] = "sk.upd_prec_case"
        status: str
        note: str | None = None
        tags: list[str] = []
        members: list[Ref[Member]] = []

    class HintCase(Subject):
        kind: ClassVar[str] = "sk.upd_hint_case"
        uniqueness: ClassVar[str] = "hint"  # type: ignore[assignment]
        status: str
        note: str | None = None
        tags: list[str] = []

    client, instance_id, _key = playbill_http
    cx = _make_sdk(client, instance_id, tmp_path / "ws")

    with cx.tx(because="Seed colliding cases, members, and hint cases") as tx:
        tx.schema(Member, Case, HintCase)
        m1 = tx.put(Member(id="MEM-1", name="One"))
        m2 = tx.put(Member(id="MEM-2", name="Two"))
        upper_ref = tx.put(
            Case(
                id="ADV-004", status="upper", note="upper-note", tags=["u1", "u2"], members=[m1, m2]
            )
        )
        # Seed extra subjects so any hidden scan would stand out.
        for idx in range(5):
            tx.put(Case(id=f"FILL-{idx}", status="open", tags=["f"]))

    assert upper_ref == Ref("sk.upd_prec_case", "adv-004")

    # 1. Colliding lowercase key gets a suffixed canonical ID; literal "adv-004" stays upper_ref.
    with cx.tx(because="Create colliding lowercase adv-004 while updating literal adv-004") as tx:
        lower_ref = tx.put(
            Case(
                id="adv-004", status="lower", note="lower-note", tags=["l1", "l2"], members=[m1, m2]
            )
        )
        # Same-tx literal canonical ID "adv-004" MUST still target existing upper_ref!
        tx.update(Case, "adv-004", status="upper-same-tx", note=None, tags=["u1"])
    assert lower_ref.id != "adv-004" and lower_ref.id.startswith("adv-004-")
    upper_after_same_tx = cx.get(Case, "adv-004")
    lower_after_same_tx = cx.get(Case, lower_ref)
    assert upper_after_same_tx.status == "upper-same-tx"
    assert upper_after_same_tx.note is None
    assert upper_after_same_tx.tags == ["u1"]
    assert lower_after_same_tx.status == "lower"
    assert lower_after_same_tx.note == "lower-note"
    assert sorted(lower_after_same_tx.tags) == ["l1", "l2"]

    # Subsequent update by authored "ADV-004" targets upper_ref; by lower_ref targets lower_ref.
    with cx.tx(because="Restore upper note") as tx:
        tx.update(Case, "ADV-004", note="upper-restored", tags=["u1", "u2"])
    with cx.tx(because="Update colliding lower via returned Ref") as tx:
        tx.update(Case, lower_ref, status="lower-updated", note=None, tags=["l1"], members=[m2])
    assert cx.get(Case, "adv-004").note == "upper-restored"
    assert sorted(cx.get(Case, "adv-004").tags) == ["u1", "u2"]
    lower_final = cx.get(Case, lower_ref)
    assert lower_final.status == "lower-updated"
    assert lower_final.note is None
    assert lower_final.tags == ["l1"]
    assert lower_final.members == [m2]

    # 2. Same-tx staged Refs: freshly created and re-staged existing Subject.
    with cx.tx(because="Fresh staged Ref and re-staged existing Ref updates") as tx:
        fresh_ref = tx.put(Case(id="NEW-CASE", status="draft"))
        tx.update(Case, fresh_ref, note="created", tags=["t1", "t2"])
        restaged_ref = tx.put_raw(Case.kind, "ADV-004", status="restaged")
        tx.update(Case, restaged_ref, note=None, tags=["u1"], members=[m1])
    fresh_row = cx.get(Case, fresh_ref)
    assert fresh_row.status == "draft" and fresh_row.note == "created"
    assert sorted(fresh_row.tags) == ["t1", "t2"]
    upper_restaged = cx.get(Case, "adv-004")
    assert upper_restaged.status == "restaged"
    assert upper_restaged.note is None
    assert upper_restaged.tags == ["u1"]
    assert upper_restaged.members == [m1]

    # 3. Survivor identity (merge: retire old with_claims=False + semantic.alias on survivor).
    with cx.tx(because="Seed old and survivor cases for merge") as tx:
        old_ref = tx.put(
            Case(id="OLD-1", status="old", note="old-note", tags=["old1", "old2"], members=[m1, m2])
        )
        surv_ref = tx.put(
            Case(id="SURV-1", status="live", note="surv-note", tags=["s1", "s2"], members=[m1, m2])
        )
    surv_before = cx.get(Case, surv_ref)
    surv_s1_id = next(c.claim_id for c in surv_before.claims("tags") if c.value == "s1")
    surv_m1_id = next(
        c.claim_id
        for c in surv_before.claims("members")
        if str(c.value).endswith("/mem-1.json") or c.value == "sk.upd_member/mem-1"
    )
    # Alias old ID onto survivor and retire old Subject so old_ref resolves to survivor.
    merge_res = cx._client.write(  # noqa: SLF001
        instance_id,
        request=WriteRequest(
            because="Merge OLD-1 into SURV-1 via semantic.alias",
            changes=(
                AddChange(
                    subject=f"sk.upd_prec_case/{surv_ref.id}",
                    field="semantic.alias",
                    value=old_ref.id,
                ),
            ),
        ),
    )
    assert merge_res.status == "accepted", merge_res
    with cx.tx(because="Retire merged source subject so alias resolves to survivor") as tx:
        tx.retire(Case, old_ref.id, with_claims=True, reason="superseded")

    with cx.tx(because="Update retired old_ref ID resolves to survivor") as tx:
        returned_surv = tx.update(
            Case, old_ref.id, status="merged-reviewed", note=None, tags=["s1"], members=[m1]
        )
    assert returned_surv == surv_ref
    surv_after = cx.get(Case, surv_ref)
    assert surv_after.status == "merged-reviewed"
    assert surv_after.note is None
    assert surv_after.tags == ["s1"]
    assert surv_after.members == [m1]
    assert [c.claim_id for c in surv_after.claims("tags")] == [surv_s1_id]
    assert [c.claim_id for c in surv_after.claims("members")] == [surv_m1_id]

    # 4. Ambiguous hint key holders refuse atomically (both mixed and removal-only updates).
    with cx.tx(because="Seed first hint holder") as tx:
        h1 = tx.put(HintCase(id="DUP-1", status="first", note="n1", tags=["a", "b"]))
    raw = cx._client.write(  # noqa: SLF001
        instance_id,
        request=WriteRequest(
            because="Seed second hint holder of DUP-1",
            changes=(
                CreateChange(
                    subject_kind="sk.upd_hint_case",
                    label="second_holder",
                    key=(CreateKeyPart(predicate="sk.upd_hint_case.id", value="DUP-1"),),
                    create_new=True,
                ),
                SetChange(
                    subject={"created": "second_holder"},  # type: ignore[arg-type]
                    field="sk.upd_hint_case.status",
                    value="second",
                ),
                SetChange(
                    subject={"created": "second_holder"},  # type: ignore[arg-type]
                    field="sk.upd_hint_case.note",
                    value="n2",
                ),
            ),
        ),
    )
    assert raw.status == "accepted", raw

    for kwargs in (
        {"status": "bad", "note": None, "tags": ["a"]},
        {"note": None},
        {"tags": ["a"]},
    ):
        with pytest.raises(TxRefusalError) as amb_exc:
            with cx.tx(because="Attempt ambiguous key update") as tx:
                tx.update(HintCase, "DUP-1", **kwargs)
        assert "ambiguous" in amb_exc.value.error_code
        assert amb_exc.value.candidates

    # Neither holder was partially modified.
    assert cx.get(HintCase, h1).status == "first"
    assert cx.get(HintCase, h1).note == "n1"
    assert sorted(cx.get(HintCase, h1).tags) == ["a", "b"]

    # 5. No-scan & bounded-RPC verification: 1 get_batch (subject_suggestions=False),
    # at most 1 predicate-scoped read_claim_batch, 0 query/orient calls.
    get_batch_calls: list[object] = []
    claim_batch_calls: list[object] = []
    scan_calls: list[str] = []
    orig_get_batch = cx._client.get_batch  # noqa: SLF001
    orig_read_claims = cx._client.read_claim_batch  # noqa: SLF001
    orig_query = cx._client.query  # noqa: SLF001
    orig_orient = cx._client.orient  # noqa: SLF001

    def _spy_get_batch(inst: str, *, request: object) -> object:
        get_batch_calls.append(request)
        return orig_get_batch(inst, request=request)  # type: ignore[arg-type]

    def _spy_read_claims(inst: str, *, request: object) -> object:
        claim_batch_calls.append(request)
        return orig_read_claims(inst, request=request)  # type: ignore[arg-type]

    def _forbid_scan(name: str) -> object:
        scan_calls.append(name)
        raise AssertionError(f"unexpected scan call: {name}")

    cx._client.get_batch = _spy_get_batch  # type: ignore[method-assign]  # noqa: SLF001
    cx._client.read_claim_batch = _spy_read_claims  # type: ignore[method-assign]  # noqa: SLF001
    cx._client.query = lambda *a, **kw: _forbid_scan("query")  # type: ignore[method-assign]  # noqa: SLF001
    cx._client.orient = lambda *a, **kw: _forbid_scan("orient")  # type: ignore[method-assign]  # noqa: SLF001
    try:
        # Pure scalar sets still need no client reads.
        with cx.tx(because="Scalar-only update spy check") as tx:
            tx.update(Case, "ADV-004", status="spied")
        assert not get_batch_calls
        assert not claim_batch_calls
        assert scan_calls == []

        # Mixed clear + collection update: 1 get_batch (target + ref item), 1 scoped claim read.
        get_batch_calls.clear()
        claim_batch_calls.clear()
        with cx.tx(because="Mixed clear and collection update spy check") as tx:
            tx.update(Case, "ADV-004", note=None, tags=["u1"], members=[ref(Member, "MEM-1")])
        assert len(get_batch_calls) == 1
        assert getattr(get_batch_calls[0], "subject_suggestions") is False
        assert len(claim_batch_calls) == 1
        assert getattr(claim_batch_calls[0], "subject_paths") == (
            "subjects/sk.upd_prec_case/adv-004.json",
        )
        assert sorted(getattr(claim_batch_calls[0], "predicates")) == [
            "sk.upd_prec_case.members",
            "sk.upd_prec_case.note",
            "sk.upd_prec_case.tags",
        ]
        assert scan_calls == []
    finally:
        cx._client.get_batch = orig_get_batch  # type: ignore[method-assign]  # noqa: SLF001
        cx._client.read_claim_batch = orig_read_claims  # type: ignore[method-assign]  # noqa: SLF001
        cx._client.query = orig_query  # type: ignore[method-assign]  # noqa: SLF001
        cx._client.orient = orig_orient  # type: ignore[method-assign]  # noqa: SLF001


def test_update_explicit_pin_matches_cached_coordinate_after_concurrent_clear(
    playbill_http: tuple[TestClient, str, Path],  # noqa: F811
    tmp_path: Path,
) -> None:
    """An explicit at= must survive a second writer advancing the daemon head."""
    from cruxible_client.contracts.write import RetireChange

    class Case(Subject):
        kind: ClassVar[str] = "sk.pinned_case"
        note: str | None = None
        tags: list[str] = []

    client, instance_id, _key = playbill_http
    cx = _make_sdk(client, instance_id, tmp_path / "first")
    with cx.tx(because="Seed two slots at the original coordinate") as tx:
        tx.schema(Case)
        tx.put(Case(id="ADV-004", note="old", tags=["x", "y"]))
    original = cx.coordinate

    other = _make_sdk(client, instance_id, tmp_path / "second")
    with other.tx(because="Remove both slots concurrently") as tx:
        tx.update(Case, "adv-004", note=None, tags=["x"])
    assert cx.coordinate.git_oid == original.git_oid != other.coordinate.git_oid

    for at in (original, original.git_oid, original.git_oid[:12]):
        pinned = cx.tx(because="Reconcile as seen by the first reader", at=at, dry_run=True)
        pinned.update(Case, "ADV-004", note=None, tags=["x"])
        assert sum(isinstance(ch, RetireChange) for ch in pinned._changes) == 2  # noqa: SLF001
