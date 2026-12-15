"""Core 0.8 W4B tests for ``dev.roadmap_item/sdk-claim-type-migration-retirement``.

Covers ``tx.migrate_claim_type(...)``, ``tx.retire_claim_type(...)``, and
``dev.law/claim-type-policy-patch-preserves-siblings``:
- Dry-run preview (zero proposals / zero ledger mutations) exposing ``affected_claims``
  and ``resolved``
- Governed application (``accept="never"`` review + approve + activate, and auto-accept)
- Enum member removal/renaming with ``becomes:`` and ``retire:`` dispositions, plus
  per-Claim ID overrides
- Preserving omitted ClaimType policy siblings and supporting ``CLEAR``
- Clear refusals on missing or invalid dependent dispositions
- Explicit ClaimType retirement (bulk ``reason=`` and per-Claim ``dispositions=``)
- CLI parity with ``cruxible claim-type retire`` and ``cruxible claim-type migrate``
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated, Any, ClassVar, Literal

import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient

from cruxible_client import (
    CLEAR,
    AffectedClaimDisposition,
    ClaimPolicy,
    Cruxible,
    Field,
    ResolvedReviewedProposal,
    Subject,
    TxRefusalError,
)
from cruxible_client.contracts.claim_types import ClaimType, claim_type_digest
from cruxible_client.contracts.get_reads import GetRequest
from cruxible_client.contracts.shapes import EnumType
from cruxible_client.transport.http import CruxibleClient
from cruxible_core.cli.main import cli
from tests.test_server.conftest import _fresh_playbill_http


class Waiver(Subject):
    kind = "waiver"
    status: Annotated[
        Literal["active", "expired", "revoked"] | None,
        Field(
            description="Current waiver lifecycle state",
            policy=ClaimPolicy(
                conflict_result="refuse",
                evidence_stale_after="P30D",
                unsure_hold_for="P7D",
                precedence={"revisable_by_procedures": ("derivation",)},
            ),
        ),
    ] = None
    note: Annotated[
        str | None,
        Field(description="Optional waiver note"),
    ] = None


def _make_world(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    require_independent_approval: bool = False,
) -> tuple[Any, TestClient, Cruxible, CruxibleClient, str, Path, Path]:
    gen = _fresh_playbill_http(
        tmp_path / "server",
        monkeypatch,
        require_independent_approval=require_independent_approval,
    )
    test_client, instance_id, reviewer_key = next(gen)
    http_client = CruxibleClient(base_url="http://testserver")
    http_client._client._client = test_client  # type: ignore[attr-defined]  # noqa: SLF001
    ws = tmp_path / "ws"
    ws.mkdir()
    cx = Cruxible._from_client(http_client, instance_id=instance_id, workspace=ws)  # noqa: SLF001
    return gen, test_client, cx, http_client, instance_id, ws, reviewer_key


def _close_world(gen: Any) -> None:
    try:
        next(gen)
    except StopIteration:
        pass


def _read_claim_type(http_client: CruxibleClient, instance_id: str, predicate: str) -> ClaimType:
    res = http_client.get(
        instance_id,
        request=GetRequest(ref=f"ClaimType:{predicate}", detail="proof"),
    )
    assert isinstance(res.proof, dict) and isinstance(res.proof.get("envelope"), dict)
    return ClaimType.model_validate(res.proof["envelope"])


def _seed_waivers(
    cx: Cruxible,
    *,
    signer: Any | None = None,
) -> dict[str, str]:
    """Seed Waiver schema (with member descriptions & policy siblings) and 4 waivers."""
    with cx.tx(
        because="Seed Waiver schema",
        accept="never" if signer is not None else "if_allowed",
    ) as tx:
        tx.schema(Waiver)
    assert tx.receipt is not None
    if signer is not None:
        assert tx.receipt.proposal_id is not None
        p = cx.proposal(tx.receipt.proposal_id)
        p.approve(signer=signer, reviewed=p.review())

    # Add member_descriptions so we verify kept descriptions survive & dropped ones prune cleanly.
    with cx.tx(
        because="Document waiver status enum members",
        accept="never" if signer is not None else "if_allowed",
    ) as tx_desc:
        tx_desc.migrate_claim_type(
            "waiver.status",
            member_descriptions={
                "active": "Currently in effect",
                "expired": "Past validity window",
                "revoked": "Explicitly cancelled",
            },
        )
    assert tx_desc.receipt is not None
    if signer is not None:
        assert tx_desc.receipt.proposal_id is not None
        p = cx.proposal(tx_desc.receipt.proposal_id)
        p.approve(signer=signer, reviewed=p.review())

    with cx.tx(
        because="Seed sample waivers",
        accept="never" if signer is not None else "if_allowed",
    ) as tx_data:
        tx_data.put(Waiver(id="w-1", status="active", note="keep active"))
        tx_data.put(Waiver(id="w-2", status="revoked", note="revoked one"))
        tx_data.put(Waiver(id="w-3", status="revoked", note="revoked two"))
        tx_data.put(Waiver(id="w-4", status="expired", note="already expired"))
    assert tx_data.receipt is not None
    if signer is not None:
        assert tx_data.receipt.proposal_id is not None
        p = cx.proposal(tx_data.receipt.proposal_id)
        p.approve(signer=signer, reviewed=p.review())

    claim_ids: dict[str, str] = {}
    for wid in ("w-1", "w-2", "w-3", "w-4"):
        rec = cx.get(Waiver, wid)
        status_claims = rec.claims("status")
        assert len(status_claims) == 1
        claim_ids[f"{wid}.status"] = status_claims[0].claim_id.removeprefix("Claim:")
        note_claims = rec.claims("note")
        assert len(note_claims) == 1
        claim_ids[f"{wid}.note"] = note_claims[0].claim_id.removeprefix("Claim:")
    return claim_ids


def test_migrate_claim_type_dry_run_preview_and_governed_apply(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Preview writes zero state, exposes affected_claims + resolved, and governs cleanly."""
    gen, _tc, cx, http_client, instance_id, _ws, reviewer_key = _make_world(
        tmp_path, monkeypatch, require_independent_approval=True
    )
    try:
        signer = cx.signer("reviewer", key=reviewer_key)
        claim_ids = _seed_waivers(cx, signer=signer)
        before_ct = _read_claim_type(http_client, instance_id, "waiver.status")
        before_head = http_client.head(instance_id).coordinate.git_oid
        before_open = list(cx.proposals(status="open").entries)

        # 1. Dry-run preview: ZERO proposals and ZERO ledger state written!
        with cx.tx(because="Preview waiver enum migration", dry_run=True) as preview:
            preview.migrate_claim_type(
                "waiver.status",
                members=("active", "expired"),
                dispositions={"revoked": "becomes:expired"},
            )
        assert preview.receipt is not None
        assert preview.receipt.status in ("would_accept", "would_await_approval")
        assert preview.receipt.proposal_id is None
        assert http_client.head(instance_id).coordinate.git_oid == before_head
        assert list(cx.proposals(status="open").entries) == before_open

        # Affected claims list ONLY the two revoked claims with exact metadata.
        affected = preview.receipt.affected_claims
        assert len(affected) == 2
        assert all(isinstance(item, AffectedClaimDisposition) for item in affected)
        assert {item.claim_id for item in affected} == {
            claim_ids["w-2.status"],
            claim_ids["w-3.status"],
        }
        assert {item.subject for item in affected} == {"waiver/w-2", "waiver/w-3"}
        for item in affected:
            assert item.predicate == "waiver.status"
            assert item.current_value == "revoked"
            assert item.disposition == "re_author"
            assert item.new_value == "expired"
            assert item.capture is not None
            assert item.to_dict()["new_value"] == "expired"

        # Resolved ClaimType shows exact successor & preserves ALL omitted policy siblings.
        resolved = preview.receipt.resolved["waiver.status"]
        assert resolved.action == "revised"
        assert isinstance(resolved.claim_type.value, EnumType)
        assert resolved.claim_type.value.members == ("active", "expired")
        assert resolved.claim_type.resolution_policy == before_ct.resolution_policy
        assert resolved.claim_type.evidence_freshness == before_ct.evidence_freshness
        assert resolved.claim_type.unsure_hold_for == before_ct.unsure_hold_for
        assert resolved.claim_type.precedence == before_ct.precedence
        assert resolved.claim_type.description == before_ct.description
        # Kept member_descriptions preserved; dropped member 'revoked' pruned.
        assert {m.member: m.description for m in resolved.claim_type.member_descriptions} == {
            "active": "Currently in effect",
            "expired": "Past validity window",
        }
        assert resolved.policy_deltas == ()

        # 2. Propose with accept="never", review, approve & activate!
        with cx.tx(because="Retire revoked waiver status", accept="never") as tx:
            tx.migrate_claim_type(
                "waiver.status",
                members=("active", "expired"),
                dispositions={"revoked": "becomes:expired"},
            )
        assert tx.receipt is not None
        assert tx.receipt.status == "proposed"
        assert tx.receipt.proposal_id is not None
        assert len(tx.receipt.affected_claims) == 2
        assert "affected_claims=2" in tx.receipt.summary()

        prop = cx.proposal(tx.receipt.proposal_id)
        reviewed = prop.review()
        assert isinstance(reviewed, ResolvedReviewedProposal)
        assert "waiver.status" in reviewed.resolved
        assert reviewed.policy_deltas == ()

        approval_receipt = prop.approve(signer=signer, reviewed=reviewed)
        assert approval_receipt.activation is not None

        # 3. Verify accepted ClaimType & migrated live Claims.
        after_ct = _read_claim_type(http_client, instance_id, "waiver.status")
        assert isinstance(after_ct.value, EnumType)
        assert after_ct.value.members == ("active", "expired")
        assert after_ct.lifecycle.predecessor_digest == claim_type_digest(before_ct).tagged
        assert after_ct.resolution_policy == before_ct.resolution_policy
        assert after_ct.evidence_freshness == before_ct.evidence_freshness
        assert after_ct.unsure_hold_for == before_ct.unsure_hold_for
        assert after_ct.precedence == before_ct.precedence
        assert after_ct.description == before_ct.description

        assert cx.get(Waiver, "w-1").status == "active"
        assert cx.get(Waiver, "w-2").status == "expired"
        assert cx.get(Waiver, "w-3").status == "expired"
        assert cx.get(Waiver, "w-4").status == "expired"
        # Re-authored Claims keep their original Claim IDs via revision.
        assert (
            cx.get(Waiver, "w-2").claims("status")[0].claim_id.removeprefix("Claim:")
            == claim_ids["w-2.status"]
        )
        assert (
            cx.get(Waiver, "w-3").claims("status")[0].claim_id.removeprefix("Claim:")
            == claim_ids["w-3.status"]
        )
    finally:
        _close_world(gen)


def test_migrate_claim_type_policy_patch_preserves_siblings_and_per_claim_overrides(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Explicit ClaimPolicy patch + CLEAR preserves omitted siblings; Claim ID overrides work."""
    gen, _tc, cx, http_client, instance_id, _ws, _key = _make_world(
        tmp_path, monkeypatch, require_independent_approval=False
    )
    try:
        claim_ids = _seed_waivers(cx)
        before_ct = _read_claim_type(http_client, instance_id, "waiver.status")

        # Mix per-Claim ID override + value default + partial policy patch with CLEAR.
        with cx.tx(because="Drop revoked and clear freshness only") as tx:
            tx.migrate_claim_type(
                "waiver.status",
                members=("active", "expired"),
                policy=ClaimPolicy(
                    conflict_result="unresolved",
                    evidence_stale_after=CLEAR,
                ),
                dispositions={
                    f"Claim:{claim_ids['w-2.status']}": "retire:was-rescinded",
                    "revoked": "becomes:expired",
                },
            )
        assert tx.receipt is not None
        assert tx.receipt.status == "accepted"

        by_cid = {item.claim_id: item for item in tx.receipt.affected_claims}
        assert by_cid[claim_ids["w-2.status"]].disposition == "retire"
        assert by_cid[claim_ids["w-2.status"]].reason == "was-rescinded"
        assert by_cid[claim_ids["w-3.status"]].disposition == "re_author"
        assert by_cid[claim_ids["w-3.status"]].new_value == "expired"

        # Verify ONLY conflict_result and evidence_freshness changed; siblings preserved!
        after_ct = _read_claim_type(http_client, instance_id, "waiver.status")
        assert after_ct.resolution_policy.conflict_result == "unresolved"
        assert after_ct.resolution_policy.selector == before_ct.resolution_policy.selector
        assert after_ct.resolution_policy.eligible_verdicts == (
            before_ct.resolution_policy.eligible_verdicts
        )
        assert after_ct.evidence_freshness is None
        assert after_ct.unsure_hold_for == before_ct.unsure_hold_for
        assert after_ct.precedence == before_ct.precedence
        assert after_ct.description == before_ct.description

        delta_fields = {d.field for d in tx.receipt.resolved["waiver.status"].policy_deltas}
        assert "resolution_policy.conflict_result" in delta_fields
        assert any("evidence_freshness" in f or "stale_after" in f for f in delta_fields)
        assert "precedence" not in delta_fields
        assert "unsure_hold_for" not in delta_fields

        # w-2 status retired -> reads None; w-3 re-authored -> reads expired.
        assert cx.get(Waiver, "w-2").status is None
        assert cx.get(Waiver, "w-3").status == "expired"
        assert cx.get(Waiver, "w-1").status == "active"
    finally:
        _close_world(gen)


def test_migrate_claim_type_refuses_missing_and_invalid_dispositions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Missing or invalid dispositions refuse without creating proposals or ledger writes."""
    gen, _tc, cx, http_client, instance_id, _ws, _key = _make_world(
        tmp_path, monkeypatch, require_independent_approval=False
    )
    try:
        claim_ids = _seed_waivers(cx)
        before_head = http_client.head(instance_id).coordinate.git_oid

        # 1. Missing disposition for stranded live 'revoked' Claims refuses.
        with pytest.raises(TxRefusalError) as missing_err:
            with cx.tx(because="Missing disposition", dry_run=True) as tx:
                tx.migrate_claim_type("waiver.status", members=("active", "expired"))
        assert missing_err.value.code == "cruxible.claim_type.migration_disposition_required"
        assert "revoked" in missing_err.value.message
        assert missing_err.value.repair is not None

        # 2. Target not in successor enum refuses.
        with pytest.raises(TxRefusalError) as bad_target:
            with cx.tx(because="Bad becomes target", dry_run=True) as tx:
                tx.migrate_claim_type(
                    "waiver.status",
                    members=("active", "expired"),
                    dispositions={"revoked": "becomes:nonexistent"},
                )
        assert bad_target.value.code == "cruxible.claim_type.migration_invalid"
        assert "nonexistent" in bad_target.value.message

        # 3. Unknown source enum member refuses.
        with pytest.raises(TxRefusalError) as bad_source:
            with cx.tx(because="Unknown source member", dry_run=True) as tx:
                tx.migrate_claim_type(
                    "waiver.status",
                    members=("active", "expired"),
                    dispositions={"ghost": "becomes:expired"},
                )
        assert bad_source.value.code == "cruxible.claim_type.migration_invalid"

        # 4. Invalid retirement reason refuses.
        with pytest.raises(TxRefusalError) as bad_reason:
            with cx.tx(because="Bad retire reason", dry_run=True) as tx:
                tx.migrate_claim_type(
                    "waiver.status",
                    members=("active", "expired"),
                    dispositions={"revoked": "retire:bogus"},
                )
        assert bad_reason.value.code == "cruxible.claim_type.migration_invalid"

        # 5. 'carry' on an incompatible Claim refuses.
        with pytest.raises(TxRefusalError) as bad_carry:
            with cx.tx(because="Carry dropped value", dry_run=True) as tx:
                tx.migrate_claim_type(
                    "waiver.status",
                    members=("active", "expired"),
                    dispositions={claim_ids["w-2.status"]: "carry", "revoked": "becomes:expired"},
                )
        assert bad_carry.value.code == "cruxible.claim_type.migration_invalid"

        # 6. Unknown ClaimType predicate refuses.
        with pytest.raises(TxRefusalError) as not_found:
            with cx.tx(because="Missing ClaimType", dry_run=True) as tx:
                tx.migrate_claim_type("waiver.missing", members=("a", "b"))
        assert not_found.value.code == "cruxible.claim_type.not_found"

        # Zero state mutated across all refusals.
        assert http_client.head(instance_id).coordinate.git_oid == before_head
        assert list(cx.proposals(status="open").entries) == []
    finally:
        _close_world(gen)


def test_retire_claim_type_preview_explicit_dispositions_and_apply(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Explicit ClaimType retirement supports preview, per-Claim dispositions, and validation."""
    gen, _tc, cx, http_client, instance_id, _ws, _key = _make_world(
        tmp_path, monkeypatch, require_independent_approval=False
    )
    try:
        claim_ids = _seed_waivers(cx)
        before_head = http_client.head(instance_id).coordinate.git_oid

        # 1. Dry-run preview with bulk reason= reports all 4 live Claims, writes nothing.
        with cx.tx(because="Preview retiring waiver.note", dry_run=True) as preview:
            preview.retire_claim_type("waiver.note", reason="was-rescinded")
        assert preview.receipt is not None
        assert preview.receipt.status == "would_accept"
        assert preview.receipt.proposal_id is None
        assert http_client.head(instance_id).coordinate.git_oid == before_head
        assert len(preview.receipt.affected_claims) == 4
        assert all(
            item.disposition == "retire" and item.reason == "was-rescinded"
            for item in preview.receipt.affected_claims
        )
        assert preview.receipt.resolved["waiver.note"].action == "retired"

        # 2. Partial dict dispositions missing live Claims refuses clearly.
        with pytest.raises(TxRefusalError) as partial_err:
            with cx.tx(because="Partial retirement map", dry_run=True) as tx:
                tx.retire_claim_type(
                    "waiver.note",
                    dispositions={claim_ids["w-1.note"]: "retire:was-wrong"},
                )
        assert partial_err.value.code == "cruxible.claim_type.retirement_disposition_required"

        # 3. Non-retire disposition ('becomes:' / 'carry') refuses on ClaimType retirement.
        with pytest.raises(TxRefusalError) as invalid_disp:
            with cx.tx(because="Invalid carry on retire", dry_run=True) as tx:
                tx.retire_claim_type(
                    "waiver.note",
                    dispositions={"*": "carry"},
                )
        assert invalid_disp.value.code == "cruxible.claim_type.retire_invalid"

        # 4. Apply with per-Claim explicit dispositions + wildcard fallback.
        with cx.tx(because="Retire waiver.note with explicit reasons") as tx:
            tx.retire_claim_type(
                "waiver.note",
                dispositions={
                    claim_ids["w-1.note"]: "retire:was-wrong",
                    claim_ids["w-2.note"]: "retire:was-rescinded",
                    "*": "retire:superseded",
                },
            )
        assert tx.receipt is not None
        assert tx.receipt.status == "accepted"
        by_cid = {item.claim_id: item for item in tx.receipt.affected_claims}
        assert by_cid[claim_ids["w-1.note"]].reason == "was-wrong"
        assert by_cid[claim_ids["w-2.note"]].reason == "was-rescinded"
        assert by_cid[claim_ids["w-3.note"]].reason == "superseded"
        assert by_cid[claim_ids["w-4.note"]].reason == "superseded"

        # Verify ClaimType is retired and retiring again refuses with already_retired.
        retired_ct = _read_claim_type(http_client, instance_id, "waiver.note")
        assert retired_ct.lifecycle.state == "retired"
        with pytest.raises(TxRefusalError) as already_err:
            with cx.tx(because="Retire again", dry_run=True) as tx2:
                tx2.retire_claim_type("waiver.note")
        assert already_err.value.code == "cruxible.claim_type.already_retired"
    finally:
        _close_world(gen)


def test_cli_parity_for_claim_type_retire_and_migrate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SDK ``tx.retire_claim_type`` & ``tx.migrate_claim_type`` match CLI behavior 100%."""
    from cruxible_core.cli.commands import playbill as playbill_cli

    gen, _tc, cx, http_client, instance_id, _ws, _key = _make_world(
        tmp_path, monkeypatch, require_independent_approval=False
    )
    try:
        claim_ids = _seed_waivers(cx)
        monkeypatch.setattr(
            playbill_cli,
            "_server_call",
            lambda fn, **_kw: fn(http_client, instance_id),
        )
        runner = CliRunner()

        # 1. Dry-run CLI `cruxible claim-type retire waiver.note` vs SDK `tx.retire_claim_type`.
        cli_retire_dry = runner.invoke(
            cli,
            [
                "claim-type",
                "retire",
                "waiver.note",
                "--because",
                "Retire waiver note field",
                "--reason",
                "was-wrong",
                "--dry-run",
                "--json",
            ],
        )
        assert cli_retire_dry.exit_code == 0, cli_retire_dry.output
        cli_retire_payload = json.loads(cli_retire_dry.output)

        with cx.tx(because="Retire waiver note field", dry_run=True) as sdk_retire_dry:
            sdk_retire_dry.retire_claim_type("waiver.note", reason="was-wrong")
        assert sdk_retire_dry.receipt is not None and sdk_retire_dry.receipt.outcome is not None
        assert cli_retire_payload["status"] == sdk_retire_dry.receipt.outcome.status
        assert cli_retire_payload["status"] == "would_accept"
        assert sdk_retire_dry.receipt.outcome.refused is False

        # 2. Dry-run CLI `cruxible claim-type migrate` vs SDK `tx.migrate_claim_type`:
        # both preflight the exact same successor digest and dependent closure.
        before_ct = _read_claim_type(http_client, instance_id, "waiver.status")
        with cx.tx(because="Drop revoked member", dry_run=True) as sdk_mig_dry:
            sdk_mig_dry.migrate_claim_type(
                "waiver.status",
                members=("active", "expired"),
                dispositions={"revoked": "retire:superseded"},
            )
        assert sdk_mig_dry.receipt is not None
        sdk_successor = sdk_mig_dry.receipt.resolved["waiver.status"].claim_type

        mig_file = tmp_path / "migration.json"
        mig_request = {
            "mode": "preflight",
            "successor": sdk_successor.model_dump(mode="json"),
            "dependents": [
                {
                    "tag": "playbill-claim-type-dependent-disposition-v3",
                    "identity": {"kind": "Claim", "name": cid},
                    "disposition": "retire"
                    if cid in {claim_ids["w-2.status"], claim_ids["w-3.status"]}
                    else "successor",
                    **(
                        {"claim_retirement_reason": "superseded"}
                        if cid in {claim_ids["w-2.status"], claim_ids["w-3.status"]}
                        else {}
                    ),
                }
                for cid in sorted(
                    [
                        claim_ids["w-1.status"],
                        claim_ids["w-2.status"],
                        claim_ids["w-3.status"],
                        claim_ids["w-4.status"],
                    ],
                    key=lambda x: x.encode("utf-8"),
                )
            ],
        }
        mig_file.write_text(json.dumps(mig_request), encoding="utf-8")
        cli_mig_dry = runner.invoke(
            cli,
            ["claim-type", "migrate", str(mig_file), "--dry-run", "--json"],
        )
        assert cli_mig_dry.exit_code == 0, cli_mig_dry.output
        cli_mig_payload = json.loads(cli_mig_dry.output)
        assert (
            cli_mig_payload["successor_artifact_digest"] == claim_type_digest(sdk_successor).tagged
        )
        assert all(not dep.get("diagnostics") for dep in cli_mig_payload["dependents"])
        # Confirm both SDK and CLI preserve all omitted siblings identically.
        assert sdk_successor.resolution_policy == before_ct.resolution_policy
        assert sdk_successor.evidence_freshness == before_ct.evidence_freshness
        assert sdk_successor.precedence == before_ct.precedence
    finally:
        _close_world(gen)


def test_migrate_claim_type_explicit_carry_dispositions_accept_with_carry_unspecified_false(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R1 P1 #5a: explicit 'carry' emits successor dispositions so carry_unspecified=False lands."""
    gen, _tc, cx, http_client, instance_id, _ws, _key = _make_world(
        tmp_path, monkeypatch, require_independent_approval=False
    )
    try:
        _seed_waivers(cx)
        # Revise one Claim so an already-retired historical Claim also pins waiver.status.
        with cx.tx(because="Revise w-4 status to create a retired historical Claim") as tx_rev:
            tx_rev.update(Waiver, "w-4", status="active")

        # 1. Pure-carry metadata migration with carry_unspecified=False (previously sent
        #    dependents=(), carry_all=False and failed daemon closure validation at lowering.py!).
        with cx.tx(because="Update description with explicit carry dispositions") as tx_meta:
            tx_meta.migrate_claim_type(
                "waiver.status",
                description="Documented explicit carry migration",
                dispositions={"active": "carry", "revoked": "carry"},
                carry_unspecified=False,
            )
        assert tx_meta.receipt is not None and tx_meta.receipt.status == "accepted"
        assert {item.disposition for item in tx_meta.receipt.affected_claims} == {"carry"}
        assert len(tx_meta.receipt.affected_claims) == 4
        assert _read_claim_type(http_client, instance_id, "waiver.status").description == (
            "Documented explicit carry migration"
        )

        # 2. Mixed carry + re_author enum migration with carry_unspecified=False.
        with cx.tx(because="Migrate revoked to expired while carrying active explicitly") as tx_mix:
            tx_mix.migrate_claim_type(
                "waiver.status",
                members=("active", "expired"),
                dispositions={"active": "carry", "revoked": "becomes:expired"},
                carry_unspecified=False,
            )
        assert tx_mix.receipt is not None and tx_mix.receipt.status == "accepted"
        by_sub = {item.subject: item for item in tx_mix.receipt.affected_claims}
        assert by_sub["waiver/w-1"].disposition == "carry"
        assert by_sub["waiver/w-4"].disposition == "carry"
        assert by_sub["waiver/w-2"].disposition == "re_author"
        assert by_sub["waiver/w-3"].disposition == "re_author"
        assert cx.get(Waiver, "w-1").status == "active"
        assert cx.get(Waiver, "w-2").status == "expired"
        assert cx.get(Waiver, "w-3").status == "expired"
        assert cx.get(Waiver, "w-4").status == "active"
    finally:
        _close_world(gen)


def test_migrate_and_retire_claim_type_discover_and_disposition_inverse_claims(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R1 P1 #5b: live inverse Claims (NoneClaimObject) are discovered and dispositioned."""
    from cruxible_client.contracts.authoring.inputs import ClaimTypeInput
    from cruxible_client.contracts.claim_type_inputs import (
        ClaimTypeInputRecord,
        lower_claim_type_input,
    )
    from cruxible_client.contracts.write import NoneValue, SetChange, WriteRequest

    class InvItem(Subject):
        kind = "w4b.inv_item"
        code: Annotated[str, Field(key=True)]

    gen, _tc, cx, http_client, instance_id, _ws, _key = _make_world(
        tmp_path, monkeypatch, require_independent_approval=False
    )
    try:
        with cx.tx(because="Define InvItem SubjectKind") as tx_sk:
            tx_sk.schema(InvItem)
        # Seed an inverse-capable enum ClaimType via write definitions.
        inv_ct = lower_claim_type_input(
            ClaimTypeInputRecord.model_validate(
                {
                    "predicate": "w4b.inv_state",
                    "value": {"kind": "enum", "members": ["open", "closed"]},
                    "cardinality": "one",
                    "allowed_subject_kinds": ["w4b.inv_item"],
                    "permitted_roles": ["observation"],
                    "evidence_requirement": "none",
                    "inverse": {"key": {"kind": "slot"}, "evidence_rules": ["self"]},
                }
            ),
            tree={},
        )
        seed_def = http_client.write(
            instance_id,
            request=WriteRequest(
                because="Seed inverse-capable ClaimType",
                definitions=(ClaimTypeInput(kind="claim_type", claim_type=inv_ct),),
            ),
        )
        assert seed_def.status == "accepted", seed_def

        # Write one positive Claim (inv-1=open) and one inverse-only Subject (inv-2=None).
        seed_vals = http_client.write(
            instance_id,
            request=WriteRequest(
                because="Seed positive and inverse Claims",
                changes=(
                    SetChange(subject="w4b.inv_item/inv-1", field="w4b.inv_state", value="open"),
                    SetChange(
                        subject="w4b.inv_item/inv-2",
                        field="w4b.inv_state",
                        value=NoneValue(none=None),
                    ),
                ),
            ),
        )
        assert seed_vals.status == "accepted", seed_vals
        cx.refresh()

        # 1. Migrating with carry_unspecified=False and omitting None refuses because the live
        #    inverse Claim on inv-2 is uncovered!
        with pytest.raises(TxRefusalError) as missing_inv:
            with cx.tx(because="Missing inverse disposition", dry_run=True) as tx_missing:
                tx_missing.migrate_claim_type(
                    "w4b.inv_state",
                    members=("open", "done"),
                    dispositions={"open": "carry"},
                    carry_unspecified=False,
                )
        assert missing_inv.value.code == "cruxible.claim_type.migration_disposition_required"

        # 2. Explicitly carrying the inverse Claim via None: "carry" succeeds on the live daemon!
        with cx.tx(because="Migrate inverse ClaimType carrying both Claims") as tx_mig:
            tx_mig.migrate_claim_type(
                "w4b.inv_state",
                members=("open", "done"),
                dispositions={"open": "carry", None: "carry"},
                carry_unspecified=False,
            )
        assert tx_mig.receipt is not None and tx_mig.receipt.status == "accepted"
        migrated_subjects = {item.subject: item for item in tx_mig.receipt.affected_claims}
        assert set(migrated_subjects) == {"w4b.inv_item/inv-1", "w4b.inv_item/inv-2"}
        assert migrated_subjects["w4b.inv_item/inv-2"].current_value is None
        assert migrated_subjects["w4b.inv_item/inv-2"].disposition == "carry"

        # 3. Retiring with an explicit mapping that omits None refuses because inv-2 is live!
        with pytest.raises(TxRefusalError) as retire_missing:
            with cx.tx(because="Retire omitting inverse Claim", dry_run=True) as tx_ret_miss:
                tx_ret_miss.retire_claim_type(
                    "w4b.inv_state",
                    dispositions={"open": "retire:superseded"},
                )
        assert retire_missing.value.code == "cruxible.claim_type.retirement_disposition_required"

        # 4. Retiring with explicit dispositions covering BOTH positive and inverse Claims lands!
        with cx.tx(because="Retire inverse ClaimType and all live Claims") as tx_ret:
            tx_ret.retire_claim_type(
                "w4b.inv_state",
                dispositions={"open": "retire:superseded", None: "retire:was-rescinded"},
            )
        assert tx_ret.receipt is not None and tx_ret.receipt.status == "accepted"
        retired_by_sub = {item.subject: item for item in tx_ret.receipt.affected_claims}
        assert set(retired_by_sub) == {"w4b.inv_item/inv-1", "w4b.inv_item/inv-2"}
        assert retired_by_sub["w4b.inv_item/inv-1"].reason == "superseded"
        assert retired_by_sub["w4b.inv_item/inv-2"].reason == "was-rescinded"
        assert _read_claim_type(http_client, instance_id, "w4b.inv_state").lifecycle.state == (
            "retired"
        )
    finally:
        _close_world(gen)


def test_duplicate_claim_type_migration_retirement_in_same_tx_and_pinned_tx_conflict_refused(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R1 P1 #6: (a) retire + no-op migrate in one Tx refused; (b) cx.at(A).tx(at=B) refused."""
    gen, _tc, cx, _http_client, _instance_id, _ws, _key = _make_world(
        tmp_path, monkeypatch, require_independent_approval=False
    )
    try:
        _seed_waivers(cx)
        coord_a = cx.coordinate

        # Advance state to coord_b so A != B.
        with cx.tx(because="Advance to coord_b") as tx_b:
            tx_b.update(Waiver, "w-1", note="Updated at gen B")
        coord_b = cx.coordinate
        assert coord_b != coord_a

        # (a1) Retire followed by a no-op migration of the same predicate MUST refuse
        #      instead of overwriting receipt.resolved with 'unchanged' while keeping retirement!
        with cx.tx(because="Retire then attempt no-op migrate", dry_run=True) as tx_dup:
            tx_dup.retire_claim_type("waiver.status")
            with pytest.raises(TxRefusalError) as dup_exc:
                tx_dup.migrate_claim_type("waiver.status")
            assert dup_exc.value.code == "cruxible.claim_type.duplicate_in_tx"
            # Verify the original retirement remained intact in tx._resolved!
            assert tx_dup._resolved["waiver.status"].action == "retired"  # noqa: SLF001

        # (a2) Migrate followed by retire on the same predicate also refuses cleanly.
        with cx.tx(because="Migrate then attempt retire", dry_run=True) as tx_dup2:
            tx_dup2.migrate_claim_type("waiver.status", description="First edit")
            with pytest.raises(TxRefusalError) as dup_exc2:
                tx_dup2.retire_claim_type("waiver.status")
            assert dup_exc2.value.code == "cruxible.claim_type.duplicate_in_tx"

        # (b) Pinned session cx.at(coord_a).tx(at=coord_b) MUST refuse conflicting coordinates!
        snap_a = cx.at(coord_a)
        for bad_at in (coord_b, coord_b.git_oid, coord_b.git_oid[:12], "head", None):
            with pytest.raises(ValueError) as pin_exc:
                snap_a.tx(because="Conflicting pinned tx", dry_run=True, at=bad_at)
            msg = str(pin_exc.value)
            assert coord_a.git_oid in msg
            assert "cx.at(target_coordinate)" in msg

        # Matching coordinate on the pinned session succeeds cleanly!
        with snap_a.tx(because="Matching pinned tx preview", dry_run=True, at=coord_a) as tx_ok:
            tx_ok.migrate_claim_type("waiver.note", description="Preview at pinned coord_a")
        assert tx_ok.receipt is not None
        assert tx_ok.receipt.resolved["waiver.note"].base_coordinate == coord_a
    finally:
        _close_world(gen)


def test_migrate_claim_type_accepts_field_type_inputs_and_batches_over_256_enum_members(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R1 P2 #1: value= coerces FieldType models/mappings/strings, and >256 enum drops batch."""
    from cruxible_client.contracts.authoring.inputs import ClaimTypeInput
    from cruxible_client.contracts.claim_type_inputs import (
        ClaimTypeInputRecord,
        lower_claim_type_input,
    )
    from cruxible_client.contracts.shapes import StringType
    from cruxible_client.contracts.write import SetChange, WriteRequest

    class BigEnumItem(Subject):
        kind = "w4b.big_enum"
        code: Annotated[str, Field(key=True)]

    gen, _tc, cx, http_client, instance_id, _ws, _key = _make_world(
        tmp_path, monkeypatch, require_independent_approval=False
    )
    try:
        _seed_waivers(cx)

        # 1. value= accepts FieldType model, string spelling, and mapping without TypeError!
        for val_arg in (
            StringType(min_len=1, max_len=200),
            "string",
            {"kind": "string", "min_len": 1},
        ):
            with cx.tx(because="Preview value= coercion", dry_run=True) as tx_val:
                tx_val.migrate_claim_type(
                    "waiver.note",
                    value=val_arg,
                    dispositions={"*": "carry"},
                )
            assert tx_val.receipt is not None
            assert tx_val.receipt.resolved["waiver.note"].claim_type.value.kind == "string"

        # 2. Enum ClaimType with 300 members (> 256 QueryFilterIn cap), dropping 270 members.
        all_members = tuple(f"m{i:03d}" for i in range(300))
        kept_members = all_members[:30]
        big_ct = lower_claim_type_input(
            ClaimTypeInputRecord.model_validate(
                {
                    "predicate": "w4b.big_code",
                    "value": {"kind": "enum", "members": list(all_members)},
                    "cardinality": "one",
                    "allowed_subject_kinds": ["w4b.big_enum"],
                    "permitted_roles": ["observation"],
                    "evidence_requirement": "none",
                }
            ),
            tree={},
        )
        with cx.tx(because="Define BigEnumItem SubjectKind") as tx_big_sk:
            tx_big_sk.schema(BigEnumItem)
        seed_big = http_client.write(
            instance_id,
            request=WriteRequest(
                because="Seed 300-member enum ClaimType",
                definitions=(ClaimTypeInput(kind="claim_type", claim_type=big_ct),),
            ),
        )
        assert seed_big.status == "accepted", seed_big

        seed_claims = http_client.write(
            instance_id,
            request=WriteRequest(
                because="Seed Claims spanning >256 enum batch boundary",
                changes=(
                    SetChange(subject="w4b.big_enum/b-0", field="w4b.big_code", value="m000"),
                    SetChange(subject="w4b.big_enum/b-260", field="w4b.big_code", value="m260"),
                    SetChange(subject="w4b.big_enum/b-299", field="w4b.big_code", value="m299"),
                ),
            ),
        )
        assert seed_claims.status == "accepted", seed_claims
        cx.refresh()

        # Drop 270 members (> 256 QueryFilterIn cap) with explicit member keys (no wildcard)
        # so _query_claim_ids(enum_values=...) chunks into 256 + 14 batches cleanly!
        dropped_members = all_members[30:]
        with cx.tx(because="Drop 270 enum members cleanly across batched queries") as tx_big:
            tx_big.migrate_claim_type(
                "w4b.big_code",
                members=kept_members,
                dispositions={member: "becomes:m000" for member in dropped_members},
            )
        assert tx_big.receipt is not None and tx_big.receipt.status == "accepted"
        affected_subs = {item.subject for item in tx_big.receipt.affected_claims}
        assert affected_subs == {"w4b.big_enum/b-260", "w4b.big_enum/b-299"}
    finally:
        _close_world(gen)


def test_migrate_claim_type_carries_object_key_inverse_claim_live(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R2 P1 #2: carrying a Subject-valued ClaimType with an ``object_key`` inverse succeeds."""
    from cruxible_client.contracts.authoring.inputs import ClaimTypeInput
    from cruxible_client.contracts.claim_type_inputs import (
        ClaimTypeInputRecord,
        lower_claim_type_input,
    )
    from cruxible_client.contracts.write import AddChange, NoneValue, WriteRequest

    class ObjTarget(Subject):
        kind = "w4b.obj_target"
        slug: Annotated[str, Field(key=True)]

    class ObjHolder(Subject):
        kind = "w4b.obj_holder"
        code: Annotated[str, Field(key=True)]

    gen, _tc, cx, http_client, instance_id, _ws, _key = _make_world(
        tmp_path, monkeypatch, require_independent_approval=False
    )
    try:
        with cx.tx(because="Define target and holder SubjectKinds") as tx_sk:
            tx_sk.schema(ObjTarget)
            tx_sk.schema(ObjHolder)

        links_ct = lower_claim_type_input(
            ClaimTypeInputRecord.model_validate(
                {
                    "predicate": "w4b.obj_holder.links_to",
                    "description": "Original object_key inverse ClaimType",
                    "value": {"kind": "subject", "subject_kinds": ["w4b.obj_target"]},
                    "cardinality": "many",
                    "allowed_subject_kinds": ["w4b.obj_holder"],
                    "permitted_roles": ["observation"],
                    "evidence_requirement": "none",
                    "inverse": {
                        "key": {"kind": "object_key", "predicate": "w4b.obj_target.slug"},
                        "evidence_rules": ["self"],
                    },
                }
            ),
            tree={},
        )
        seed_def = http_client.write(
            instance_id,
            request=WriteRequest(
                because="Define object_key inverse ClaimType",
                definitions=(ClaimTypeInput(kind="claim_type", claim_type=links_ct),),
            ),
        )
        assert seed_def.status == "accepted", seed_def
        cx.refresh()

        # Seed target Subject + one positive Subject link + one object_key inverse Claim.
        with cx.tx(because="Seed target subject") as tx_t:
            tx_t.put(ObjTarget(slug="t-1"))
        seed_claims = http_client.write(
            instance_id,
            request=WriteRequest(
                because="Seed positive and object_key inverse Claims",
                changes=(
                    AddChange(
                        subject="w4b.obj_holder/h-1",
                        field="w4b.obj_holder.links_to",
                        value="w4b.obj_target/t-1",
                    ),
                    AddChange(
                        subject="w4b.obj_holder/h-2",
                        field="w4b.obj_holder.links_to",
                        value=NoneValue(none="absent-target-slug"),
                    ),
                ),
            ),
        )
        assert seed_claims.status == "accepted", seed_claims
        cx.refresh()

        # Description-only migration with explicit carry (carry_unspecified=False) MUST accept
        # the object_key inverse Claim whose literal `of` validates against w4b.obj_target.slug!
        with cx.tx(because="Migrate object_key inverse ClaimType with explicit carry") as tx_mig:
            tx_mig.migrate_claim_type(
                "w4b.obj_holder.links_to",
                description="Updated object_key inverse ClaimType",
                dispositions={"*": "carry"},
                carry_unspecified=False,
            )
        assert tx_mig.receipt is not None and tx_mig.receipt.status == "accepted"
        by_sub = {item.subject: item for item in tx_mig.receipt.affected_claims}
        assert set(by_sub) == {"w4b.obj_holder/h-1", "w4b.obj_holder/h-2"}
        assert by_sub["w4b.obj_holder/h-2"].disposition == "carry"
        assert by_sub["w4b.obj_holder/h-2"].current_value is None

        migrated_ct = _read_claim_type(http_client, instance_id, "w4b.obj_holder.links_to")
        assert migrated_ct.description == "Updated object_key inverse ClaimType"
        assert migrated_ct.inverse is not None
        assert migrated_ct.inverse.key.kind == "object_key"
    finally:
        _close_world(gen)


def test_migrate_and_retire_list_valued_claim_type_with_unhashable_values(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R2 P2 #5: migrating (widening/carry) and retiring a list-valued ClaimType handles lists."""
    from cruxible_client.contracts.authoring.inputs import ClaimTypeInput
    from cruxible_client.contracts.claim_type_inputs import (
        ClaimTypeInputRecord,
        lower_claim_type_input,
    )
    from cruxible_client.contracts.write import SetChange, WriteRequest

    class TagItem(Subject):
        kind = "w4b.tag_item"
        code: Annotated[str, Field(key=True)]

    gen, _tc, cx, http_client, instance_id, _ws, _key = _make_world(
        tmp_path, monkeypatch, require_independent_approval=False
    )
    try:
        with cx.tx(because="Define TagItem SubjectKind") as tx_sk:
            tx_sk.schema(TagItem)

        tags_ct = lower_claim_type_input(
            ClaimTypeInputRecord.model_validate(
                {
                    "predicate": "w4b.tag_item.tags",
                    "description": "Original list-valued ClaimType",
                    "value": {
                        "kind": "list",
                        "item": {"kind": "string", "min_len": 1, "max_len": 32},
                        "max_items": 4,
                    },
                    "cardinality": "one",
                    "allowed_subject_kinds": ["w4b.tag_item"],
                    "permitted_roles": ["observation"],
                    "evidence_requirement": "none",
                }
            ),
            tree={},
        )
        seed_def = http_client.write(
            instance_id,
            request=WriteRequest(
                because="Define list-valued ClaimType",
                definitions=(ClaimTypeInput(kind="claim_type", claim_type=tags_ct),),
            ),
        )
        assert seed_def.status == "accepted", seed_def

        seed_vals = http_client.write(
            instance_id,
            request=WriteRequest(
                because="Seed live list-valued Claims",
                changes=(
                    SetChange(
                        subject="w4b.tag_item/t-1",
                        field="w4b.tag_item.tags",
                        value=["alpha", "beta"],
                    ),
                    SetChange(
                        subject="w4b.tag_item/t-2",
                        field="w4b.tag_item.tags",
                        value=["gamma"],
                    ),
                ),
            ),
        )
        assert seed_vals.status == "accepted", seed_vals
        cx.refresh()

        # 1. Widen list max_items (4 -> 8) with wildcard carry — previously raised
        #    TypeError: unhashable type: 'list'!
        with cx.tx(because="Widen list-valued ClaimType max_items") as tx_widen:
            tx_widen.migrate_claim_type(
                "w4b.tag_item.tags",
                value={
                    "kind": "list",
                    "item": {"kind": "string", "min_len": 1, "max_len": 32},
                    "max_items": 8,
                },
                dispositions={"*": "carry"},
                carry_unspecified=False,
            )
        assert tx_widen.receipt is not None and tx_widen.receipt.status == "accepted"
        assert {item.subject for item in tx_widen.receipt.affected_claims} == {
            "w4b.tag_item/t-1",
            "w4b.tag_item/t-2",
        }

        # 2. Preview retiring with a tuple-keyed list value disposition AND live retirement with
        #    wildcard mapping — neither raises TypeError on unhashable list values!
        with cx.tx(because="Preview tuple-keyed list retirement", dry_run=True) as tx_prev:
            tx_prev.retire_claim_type(
                "w4b.tag_item.tags",
                dispositions={
                    ("alpha", "beta"): "retire:was-wrong",
                    "*": "retire:superseded",
                },
            )
        assert tx_prev.receipt is not None
        prev_by_sub = {item.subject: item for item in tx_prev.receipt.affected_claims}
        assert prev_by_sub["w4b.tag_item/t-1"].reason == "was-wrong"
        assert prev_by_sub["w4b.tag_item/t-2"].reason == "superseded"

        with cx.tx(because="Retire list-valued ClaimType live") as tx_ret:
            tx_ret.retire_claim_type(
                "w4b.tag_item.tags",
                dispositions={"*": "retire:superseded"},
            )
        assert tx_ret.receipt is not None and tx_ret.receipt.status == "accepted"
        assert {item.subject for item in tx_ret.receipt.affected_claims} == {
            "w4b.tag_item/t-1",
            "w4b.tag_item/t-2",
        }
        assert _read_claim_type(http_client, instance_id, "w4b.tag_item.tags").lifecycle.state == (
            "retired"
        )
    finally:
        _close_world(gen)


def test_bug_s1_02_structural_narrowing_canonical_form_and_partial_set_replacements(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """BUG-S1-02: structural_narrowing catches canonical_form additions and partial
    set replacements on allowed_subject_kinds and permitted_roles (where successor is
    not a strict subset of current, so `<` falsely missed stranded live Claims).
    """

    class AltItem(Subject):
        kind: ClassVar[str] = "alt_item"

    gen, _tc, cx, _http_client, _instance_id, _ws, _key = _make_world(
        tmp_path, monkeypatch, require_independent_approval=False
    )
    try:
        _seed_waivers(cx)
        # Seed a second SubjectKind 'alt_item' and a non-lowercase note Claim on w-1.
        with cx.tx(because="Seed alt_item kind and uppercase note") as tx_seed:
            tx_seed.schema(AltItem)
            tx_seed.update(Waiver, "w-1", note="UPPER-CASE-NOTE")
        assert tx_seed.receipt is not None and tx_seed.receipt.status == "accepted"
        cx.refresh()

        # 1. canonical_form narrowing (-> ('casefold',)): MUST scan and flag UPPER-CASE-NOTE!
        with pytest.raises(TxRefusalError) as exc_cf:
            with cx.tx(
                because="Add casefold canonical_form without disposition", dry_run=True
            ) as tx_cf:
                tx_cf.migrate_claim_type("waiver.note", policy={"canonical_form": ("casefold",)})
        assert exc_cf.value.error_code == "cruxible.claim_type.migration_disposition_required"

        with cx.tx(
            because="Add casefold canonical_form with re_author disposition", dry_run=True
        ) as tx_cf_ok:
            tx_cf_ok.migrate_claim_type(
                "waiver.note",
                policy={"canonical_form": ("casefold",)},
                dispositions={"UPPER-CASE-NOTE": "becomes:upper-case-note"},
            )
        assert tx_cf_ok.receipt is not None and tx_cf_ok.receipt.status == "would_accept"
        assert any(
            d.subject == "waiver/w-1" and d.disposition == "re_author"
            for d in tx_cf_ok.receipt.affected_claims
        )

        # 2. allowed_subject_kinds partial replacement (('waiver',) -> ('alt_item',)):
        #    same cardinality 1 -> 1 (not a strict subset `<`), yet drops 'waiver'!
        with pytest.raises(TxRefusalError) as exc_sk:
            with cx.tx(
                because="Swap allowed_subject_kinds without disposition", dry_run=True
            ) as tx_sk:
                tx_sk.migrate_claim_type("waiver.note", allowed_subject_kinds=("alt_item",))
        assert exc_sk.value.error_code == "cruxible.claim_type.migration_disposition_required"

        with cx.tx(
            because="Swap allowed_subject_kinds retiring stranded waiver Claims", dry_run=True
        ) as tx_sk_ok:
            tx_sk_ok.migrate_claim_type(
                "waiver.note",
                allowed_subject_kinds=("alt_item",),
                dispositions={"*": "retire:superseded"},
            )
        assert tx_sk_ok.receipt is not None and tx_sk_ok.receipt.status == "would_accept"
        assert any(
            d.subject == "waiver/w-1" and d.disposition == "retire"
            for d in tx_sk_ok.receipt.affected_claims
        )

        # 3. permitted_roles partial replacement (('normative',) -> ('observation',)):
        #    drops 'normative' while adding 'observation' (not a strict subset `<`)!
        with pytest.raises(TxRefusalError) as exc_pr:
            with cx.tx(because="Swap permitted_roles without disposition", dry_run=True) as tx_pr:
                tx_pr.migrate_claim_type(
                    "waiver.note",
                    permitted_roles=("observation",),
                    default_role="observation",
                )
        assert exc_pr.value.error_code == "cruxible.claim_type.migration_disposition_required"

        with cx.tx(
            because="Swap permitted_roles retiring stranded normative Claims", dry_run=True
        ) as tx_pr_ok:
            tx_pr_ok.migrate_claim_type(
                "waiver.note",
                permitted_roles=("observation",),
                default_role="observation",
                dispositions={"*": "retire:superseded"},
            )
        assert tx_pr_ok.receipt is not None and tx_pr_ok.receipt.status == "would_accept"
        assert any(
            d.subject == "waiver/w-1" and d.disposition == "retire"
            for d in tx_pr_ok.receipt.affected_claims
        )
    finally:
        _close_world(gen)


def test_item12a_vocabulary_file_affected_claims_chunks_over_256_enum_members() -> None:
    """Item 12a: vocabulary_file._affected_claims delegates to the shared bounded 256-value
    Claim scanner so >256 dropped enum members chunk cleanly within QueryFilterIn's cap.
    """
    from types import SimpleNamespace

    from cruxible_client.authoring.vocabulary_file import _affected_claims
    from cruxible_client.contracts.projection import AcceptedCoordinate

    seen_batches: list[list[str]] = []

    class _FakeClient:
        def query(self, _instance_id: str, *, request: Any) -> Any:
            values = list(request.where[0].in_)
            assert len(values) <= 256
            seen_batches.append(values)
            rows: list[dict[str, Any]] = []
            if "m_000" in values:
                rows.append(
                    {"claims": {"demo.code": [{"claim": "Claim:CLM-001", "value": "m_000"}]}}
                )
            if "m_299" in values:
                rows.append(
                    {"claims": {"demo.code": [{"claim": "Claim:CLM-299", "value": "m_299"}]}}
                )
            return SimpleNamespace(rows=rows, truncated=False, next_cursor=None)

    fake_cx = SimpleNamespace(_client=_FakeClient(), _instance_id="inst_fake")
    coord = AcceptedCoordinate(
        git_oid="a" * 64,
        semantic_root="sha256:" + "b" * 64,
        generation_root="sha256:" + "c" * 64,
        compiler_digest="sha256:" + "d" * 64,
    )
    members = [f"m_{i:03d}" for i in range(300)]
    ct = SimpleNamespace(allowed_subject_kinds=("demo",))
    found = _affected_claims(
        fake_cx,  # type: ignore[arg-type]
        at=coord,
        predicate="demo.code",
        current=ct,  # type: ignore[arg-type]
        members=members,
    )
    assert [len(b) for b in seen_batches] == [256, 44]
    assert found == ["CLM-001", "CLM-299"]
    assert (
        _affected_claims(
            fake_cx,  # type: ignore[arg-type]
            at=coord,
            predicate="demo.code",
            current=ct,  # type: ignore[arg-type]
            members=[],
        )
        == []
    )
