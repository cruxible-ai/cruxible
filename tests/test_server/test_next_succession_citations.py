"""Regression tests for ClaimType succession citation commitment visibility (A1)."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import ClassVar, Literal

from fastapi.testclient import TestClient

from cruxible_client import Cruxible, Subject, TxRefusalError, cite
from cruxible_client.contracts.claims import claim_path, parse_claim
from cruxible_client.transport.http import CruxibleClient
from cruxible_core.runtime.playbill_manager import get_playbill_manager
from cruxible_core.service.discovery.next import claim_citation_commitments


class UpstreamV1(Subject):
    kind: ClassVar[str] = "a1.upstream"
    status: str


class DependentV1(Subject):
    kind: ClassVar[str] = "a1.dependent"
    status: Literal["open", "closed"]


class DependentV2(Subject):
    kind: ClassVar[str] = "a1.dependent"
    status: Literal["open", "closed", "paused"]


def _make_sdk(client: TestClient, instance_id: str, workspace: Path) -> Cruxible:
    transport = CruxibleClient(base_url="http://testserver")
    transport._client._client = client  # type: ignore[attr-defined]  # noqa: SLF001
    workspace.mkdir(parents=True, exist_ok=True)
    return Cruxible._from_client(  # noqa: SLF001
        transport,
        instance_id=instance_id,
        workspace=workspace,
        clock=lambda: datetime(2026, 10, 5, 12, tzinfo=UTC),
    )


def _commitment_digests(instance_id: str, claim_id: str) -> tuple[str, set[tuple[str, str]]]:
    instance = get_playbill_manager().get(instance_id)
    coordinate = instance.accepted_coordinate()
    raw = instance.tree_at(coordinate.git_oid)[claim_path(claim_id)]
    claim = parse_claim(raw, path=claim_path(claim_id))
    commitments, _unavailable = claim_citation_commitments(
        instance,
        claim=claim,
        coordinate=coordinate,
        store=instance.body_store(),
        claim_types={},
    )
    return (
        claim.statement.claim_type_digest,
        {(item.citation_id, item.commitment_digest) for item in commitments},
    )


def test_claim_type_succession_neither_hides_nor_resurrects_drifted_citations(
    playbill_http: tuple[TestClient, str, Path], tmp_path: Path
) -> None:
    """A1: ClaimType succession keeps carried-over citations in effective commitments."""
    client, instance_id, _key = playbill_http
    ws = tmp_path / "ws"
    ws.mkdir(parents=True, exist_ok=True)
    up_file = ws / "up.md"
    up_file.write_text("# Upstream\n\nUpstream holds (v1).\n", encoding="utf-8")
    dep_file = ws / "dep.md"
    dep_file.write_text("# Dependent\n\nDependent stays open (v1).\n", encoding="utf-8")

    cx = _make_sdk(client, instance_id, ws)
    with cx.tx(because="Seed upstream and dependent claims") as seed:
        seed.schema(UpstreamV1, DependentV1)
        u1 = seed.put(UpstreamV1(id="u1", status="ok"), cite=cite("up.md:3"))
        seed.put(
            DependentV1(id="d1", status="open"),
            cite=cite("dep.md:3"),
            based_on=[(u1, "status")],
        )

    dep_proof = cx.get(DependentV1, "d1").proof("status")
    assert dep_proof is not None
    dep_claim_id = dep_proof.claim
    before_ct_digest, before_digests = _commitment_digests(instance_id, dep_claim_id)
    assert len(before_digests) == 1

    # Succeed a1.dependent.status by widening its enum (claim_type_digest changes, value stays).
    with cx.tx(because="Widen dependent status enum") as succ:
        succ.schema(DependentV2)
    assert succ.receipt is not None and succ.receipt.status == "accepted"

    after_ct_digest, after_succ_digests = _commitment_digests(instance_id, dep_claim_id)
    assert after_ct_digest != before_ct_digest
    assert after_succ_digests == before_digests

    # Drift dep.md after ClaimType succession: citation_drifted must be reported immediately,
    # not masked until a later statement-preserving repin.
    dep_file.write_text(
        "# Dependent\n\nHeader shifted.\nDependent stays open (v2).\n", encoding="utf-8"
    )
    drifted_after_succ = [item for item in cx.next().items if item.reason == "citation_drifted"]
    assert any(item.subject_identity == "a1.dependent/d1#status" for item in drifted_after_succ), (
        drifted_after_succ
    )

    # Also advance upstream via rebind so d1 becomes pin-stale; repin must see the drifted
    # citation rather than silently passing and resurrecting drift afterward.
    up_file.write_text("# Upstream\n\nHeader shifted.\nUpstream holds (v2).\n", encoding="utf-8")
    u1_proof = cx.get(UpstreamV1, "u1").proof("status")
    assert u1_proof is not None
    with cx.tx(because="Rebind upstream after header shift") as rb_up:
        rb_up.rebind(u1_proof, cite=cite("up.md:4"))
    assert rb_up.receipt is not None and rb_up.receipt.status == "accepted"

    try:
        with cx.tx(because="Attempt repin while dependent citation is drifted") as bad_repin:
            bad_repin.repin(dep_claim_id)
    except TxRefusalError as exc:
        assert exc.error_code == "cruxible.repin.citation_drifted"
    else:
        raise AssertionError("expected repin to refuse on drifted citation after succession")

    # Restore dep.md, perform statement-preserving repin, and confirm commitments stay stable
    # without resurrecting any hidden drift.
    dep_file.write_text("# Dependent\n\nDependent stays open (v1).\n", encoding="utf-8")
    with cx.tx(because="Repin dependent onto rebound upstream") as good_repin:
        good_repin.repin(dep_claim_id)
    assert good_repin.receipt is not None and good_repin.receipt.status == "accepted"
    assert _commitment_digests(instance_id, dep_claim_id) == (after_ct_digest, before_digests)
    assert not [item for item in cx.next().items if item.reason == "citation_drifted"]

    # A real statement value change must still drop predecessor captures from effective commitments.
    dep_file.write_text(
        "# Dependent\n\nDependent stays open (v1).\nDependent closed (v2).\n",
        encoding="utf-8",
    )
    with cx.tx(because="Close dependent on new evidence") as change_tx:
        change_tx.update(DependentV2, "d1", status="closed", cite=cite("dep.md:4"))
    assert change_tx.receipt is not None and change_tx.receipt.status == "accepted"
    _ct_after_change, after_change_digests = _commitment_digests(instance_id, dep_claim_id)
    assert len(after_change_digests) == 1
    assert after_change_digests.isdisjoint(before_digests)
