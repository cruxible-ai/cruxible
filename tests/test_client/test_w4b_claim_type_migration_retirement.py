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
from typing import Annotated, Any, Literal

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
