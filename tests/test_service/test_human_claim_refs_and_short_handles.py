"""End-to-end coverage for 0.7.0 human-readable Claim refs and 12-hex return payloads.

Verifies:
1. Default return payloads (service, CLI text/--json, MCP text/structured, SDK)
   emit zero 32-hex ``CLM-<32 hex>`` IDs, using ``kind/id#field`` and 12-hex
   ``CLM-<12 hex>`` handles instead.
2. Provenance integrity and explicit full-ID opt-in: Git ledger blobs,
   ``detail="proof"`` envelopes, signed attestations, ``full_ids=True``, and
   user-authored Claim values containing 32-hex strings stay untouched.
3. ``kind/id#field`` and 12-hex ``CLM-`` prefixes are accepted across every
   Claim verb (``rebind``, ``retire``, ``based_on``, ``claim attest``,
   ``resolve_claim_version``, ``read_claim_backings``, ``get``), with clear
   empty-slot and ambiguity refusals naming short candidates.
4. ``cruxible next`` surfaces ``kind/id#field`` and emits runnable repair
   commands for unambiguous slots, while falling back to ``CLM-<12 hex>`` for
   contested/many-valued slots so emitted commands never fail with ambiguity.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from cruxible_client.contracts.backlinks import BacklinksRequest
from cruxible_client.contracts.claim_handles import CLAIM_FULL_RE
from cruxible_client.contracts.claim_reads import ClaimBackingsRequest
from cruxible_client.contracts.claims import claim_path, parse_claim
from cruxible_client.contracts.compact_query import QueryRequest
from cruxible_client.contracts.errors import CoreError
from cruxible_client.contracts.get_reads import GetClaimCard, GetRequest, GetSubjectCard
from cruxible_client.contracts.write import WriteRequest
from cruxible_core.coverage.contracts import CoverageAccessProfile
from cruxible_core.indexes.projection import AcceptedCoordinate
from cruxible_core.runtime.instance import PlaybillInstance
from cruxible_core.service.authoring.write_verbs import service_playbill_write
from cruxible_core.service.claims.claim_reads import service_read_claim_backings
from cruxible_core.service.claims.claim_refs import resolve_claim_ref
from cruxible_core.service.discovery.backlinks import service_playbill_backlinks
from cruxible_core.service.discovery.compact_query import service_playbill_query
from cruxible_core.service.discovery.get import service_playbill_get
from cruxible_core.service.discovery.next import (
    NextRequest,
    service_playbill_next,
    validate_playbill_next_request,
)
from cruxible_core.service.discovery.orient import service_playbill_orient
from cruxible_core.service.evidence.claim_attestations import (
    service_prepare_claim_attestation_evidence,
)
from cruxible_core.service.procedures.resolution_contracts import resolve_claim_version
from cruxible_core.service.proposals.summary import service_review_summary
from cruxible_core.storage.cas import BodyAccessContext
from tests.core_support._write_support import (
    KIND,
    OWNER,
    caller,
    report_evidence,
    seed_write_surface,
)

WI1 = f"{KIND}/wi-1"
WI2 = f"{KIND}/wi-2"

_FULL_CLAIM_RE = re.compile(r"CLM-[0-9a-f]{32}")
_SHORT_CLAIM_RE = re.compile(r"^CLM-[0-9a-f]{12}$")
_READER = BodyAccessContext(principal_id=OWNER.actor_id, can_read_body=True)
_PROFILE = CoverageAccessProfile(
    profile_id="test",
    permitted_access_classes=("instance", "public"),
).model_dump(mode="json")


def _write(
    instance: PlaybillInstance,
    *changes: dict[str, Any],
    because: str = "Record.",
    **extra: Any,
) -> Any:
    request = WriteRequest.model_validate({"because": because, "changes": list(changes), **extra})
    return service_playbill_write(instance, request=request, caller=caller())


def _next(
    instance: PlaybillInstance,
    *,
    surface: str = "cli",
    full_ids: bool = False,
    workspace_observation: dict[str, Any] | None = None,
) -> Any:
    req = validate_playbill_next_request(
        NextRequest(
            evaluation_time=datetime.now(UTC),
            access_profile=_PROFILE,
            caller_surface=surface,  # type: ignore[arg-type]
            full_ids=full_ids,
            workspace_observation=workspace_observation,
        )
    )
    return service_playbill_next(instance, request=req, caller_rung=3)


def _assert_no_32hex(payload: Any, *, allow_literal: str | None = None) -> None:
    text = payload if isinstance(payload, str) else json.dumps(payload, default=str)
    if allow_literal is not None:
        text = text.replace(allow_literal, "<ALLOWED>")
    # Git ledger file paths (claims/<shard>/CLM-<32 hex>.json) are storage paths, not IDs.
    text = re.sub(r"claims/[0-9a-f]{2}/CLM-[0-9a-f]{32}\.json", "<LEDGER_PATH>", text)
    matches = [m.group(0) for m in re.finditer(r".{0,30}CLM-[0-9a-f]{32}.{0,20}", text)]
    assert not matches, f"Unexpected 32-hex Claim IDs in default payload: {matches[:5]}"


def test_default_return_payloads_have_no_32hex_while_preserving_provenance_and_values(
    tmp_path: Path,
) -> None:
    """Every default read/write/review/next payload omits 32-hex; proof/full_ids/values keep it."""

    instance, _ = seed_write_surface(tmp_path)
    workspace = tmp_path / "ws"
    literal_with_32hex = "See legacy ref CLM-" + "ab" * 16 + " in notes."

    first = _write(
        instance,
        {
            "op": "set",
            "subject": WI1,
            "field": "status",
            "value": "ready",
        },
        {
            "op": "set",
            "subject": WI1,
            "field": "title",
            "value": literal_with_32hex,
        },
        {
            "op": "set",
            "subject": WI1,
            "field": "measured",
            "value": 5,
            "evidence": report_evidence(workspace, "measured five"),
        },
        because="Seed work item.",
    )
    assert first.status == "accepted", first
    _assert_no_32hex(first.model_dump(mode="json"), allow_literal=literal_with_32hex)
    status_handle = first.changes[0].claim
    title_handle = first.changes[1].claim
    assert status_handle is not None and _SHORT_CLAIM_RE.fullmatch(status_handle)
    assert title_handle is not None and _SHORT_CLAIM_RE.fullmatch(title_handle)

    # Dependent Claim pinned via kind/id#field for blast radius & proposal review coverage.
    dep = _write(
        instance,
        {
            "op": "set",
            "subject": WI2,
            "field": "status",
            "value": "ready",
            "based_on": [f"{WI1}#status"],
        },
        because="Depends on wi-1 status.",
    )
    assert dep.status == "accepted", dep
    _assert_no_32hex(dep.model_dump(mode="json"))
    assert dep.changes[0].based_on == (status_handle,)

    # 1. get (summary, why, history, dependents, evidence) -> no 32-hex; value literal preserved!
    for detail in ("summary", "why", "history", "dependents", "evidence"):
        res = service_playbill_get(
            instance,
            request=GetRequest(ref=f"{WI1}#title", detail=detail, surface="cli"),
            access=_READER,
        )
        _assert_no_32hex(res.model_dump(mode="json"), allow_literal=literal_with_32hex)
        if detail == "summary":
            assert isinstance(res.card, GetSubjectCard)
            assert res.card.claims[0].value == literal_with_32hex

    dep_res = service_playbill_get(
        instance,
        request=GetRequest(ref=f"{WI1}#status", detail="dependents", surface="cli"),
        access=_READER,
    )
    _assert_no_32hex(dep_res.model_dump(mode="json"))
    assert dep_res.dependents is not None and len(dep_res.dependents.dependents) == 1
    assert _SHORT_CLAIM_RE.fullmatch(dep_res.dependents.dependents[0].claim)

    # 2. detail="proof" preserves full 32-hex identity in envelope & ledger blob.
    proof = service_playbill_get(
        instance,
        request=GetRequest(ref=f"{WI1}#status", detail="proof", surface="cli"),
        access=_READER,
    )
    assert proof.proof is not None
    full_identity = proof.proof["envelope"]["identity"]
    assert full_identity.startswith(f"Claim:{status_handle}")
    full_claim_id = full_identity.removeprefix("Claim:")
    assert CLAIM_FULL_RE.fullmatch(full_claim_id)
    raw_blob = instance.blob_at(instance.accepted_coordinate().git_oid, claim_path(full_claim_id))
    assert raw_blob is not None
    assert parse_claim(raw_blob, path=claim_path(full_claim_id)).identity.name == full_claim_id

    # 3. full_ids=True returns full 32-hex on get, query, write, backlinks, orient, next.
    full_card = service_playbill_get(
        instance,
        request=GetRequest(ref=status_handle, detail="summary", surface="cli", full_ids=True),
        access=_READER,
    )
    assert isinstance(full_card.card, GetClaimCard) and full_card.card.claim == full_claim_id

    # 4. query --claims -> 12-hex by default, 32-hex with full_ids=True.
    q_short = service_playbill_query(
        instance,
        request=QueryRequest(kind=KIND, claims=True),
    )
    _assert_no_32hex(q_short.model_dump(mode="json"), allow_literal=literal_with_32hex)
    q_full = service_playbill_query(
        instance,
        request=QueryRequest(kind=KIND, claims=True, full_ids=True),
    )
    assert any(
        (entry["claim"] if isinstance(entry, dict) else entry.claim) == full_claim_id
        for row in q_full.rows
        for entries in (row.get("claims") or {}).values()
        for entry in entries
    )

    # 5. backlinks & orient -> no 32-hex by default.
    bl = service_playbill_backlinks(
        instance,
        request=BacklinksRequest(ref=WI1),
        access=_READER,
    )
    _assert_no_32hex(bl.model_dump(mode="json"))
    orient_res = service_playbill_orient(instance, section="activity", surface="cli")
    _assert_no_32hex(orient_res.model_dump(mode="json"))

    # 6. Pending proposal review summary -> no 32-hex in changes, based_on, or blast_radius.
    proposed = _write(
        instance,
        {"op": "set", "subject": WI1, "field": "status", "value": "done"},
        because="Complete work item.",
        accept="never",
    )
    assert proposed.status == "awaiting_approval" and proposed.proposal is not None
    _assert_no_32hex(proposed.model_dump(mode="json"))
    summary = service_review_summary(
        instance, proposal_id=proposed.proposal.proposal_id, access=_READER
    )
    _assert_no_32hex(summary.model_dump(mode="json"))
    assert summary.blast_radius is not None and len(summary.blast_radius.dependents) == 1
    assert _SHORT_CLAIM_RE.fullmatch(summary.blast_radius.dependents[0].claim)


def test_all_claim_verbs_accept_slot_refs_and_12hex_prefixes_with_clear_refusals(
    tmp_path: Path,
) -> None:
    """rebind, retire, based_on, attest, resolve_claim_version, backings take slot/12-hex refs."""

    instance, _ = seed_write_surface(tmp_path)
    workspace = tmp_path / "ws"
    seeded = _write(
        instance,
        {
            "op": "set",
            "subject": WI1,
            "field": "measured",
            "value": 5,
            "evidence": report_evidence(workspace, "initial reading"),
        },
        {"op": "set", "subject": WI1, "field": "status", "value": "ready"},
        {"op": "add", "subject": WI1, "field": "labels", "value": "alpha"},
        {"op": "add", "subject": WI1, "field": "labels", "value": "beta"},
        because="Seed multi-field work item.",
    )
    assert seeded.status == "accepted", seeded
    measured_handle = seeded.changes[0].claim
    status_handle = seeded.changes[1].claim
    assert measured_handle is not None and _SHORT_CLAIM_RE.fullmatch(measured_handle)
    assert status_handle is not None and _SHORT_CLAIM_RE.fullmatch(status_handle)

    # 1. rebind via kind/id#field (string)
    rebound_slot = _write(
        instance,
        {
            "op": "rebind",
            "target": f"{WI1}#measured",
            "evidence": report_evidence(workspace, "rebound via slot"),
        },
        because="Rebind by slot ref.",
    )
    assert rebound_slot.status == "accepted", rebound_slot
    assert rebound_slot.changes[0].claim == measured_handle

    # 2. rebind via 12-hex handle
    rebound_handle = _write(
        instance,
        {
            "op": "rebind",
            "target": measured_handle,
            "evidence": report_evidence(workspace, "rebound via 12-hex"),
        },
        because="Rebind by 12-hex handle.",
    )
    assert rebound_handle.status == "accepted", rebound_handle
    assert rebound_handle.changes[0].claim == measured_handle

    # 3. rebind on empty slot -> slot_empty; on multi-claim slot -> slot_ambiguous w/ short ids
    empty_rebind = _write(
        instance,
        {
            "op": "rebind",
            "target": f"{WI1}#title",
            "evidence": report_evidence(workspace, "missing"),
        },
        because="Empty slot.",
    )
    assert (
        empty_rebind.refusal is not None
        and empty_rebind.refusal.code == "cruxible.write.slot_empty"
    )

    ambig_rebind = _write(
        instance,
        {
            "op": "rebind",
            "target": f"{WI1}#labels",
            "evidence": report_evidence(workspace, "ambiguous"),
        },
        because="Ambiguous slot.",
    )
    assert (
        ambig_rebind.refusal is not None
        and ambig_rebind.refusal.code == "cruxible.write.slot_ambiguous"
    )
    assert len(ambig_rebind.refusal.candidates) == 2
    assert all(_SHORT_CLAIM_RE.fullmatch(c) for c in ambig_rebind.refusal.candidates)

    # 4. based_on via kind/id#field AND 12-hex handle
    pinned = _write(
        instance,
        {
            "op": "set",
            "subject": WI2,
            "field": "status",
            "value": "ready",
            "based_on": [f"{WI1}#status", measured_handle],
        },
        because="Pin by slot and 12-hex.",
    )
    assert pinned.status == "accepted", pinned
    assert set(pinned.changes[0].based_on) == {status_handle, measured_handle}

    # 5. claim attest evidence prep accepts kind/id#field and 12-hex, returns canonical 32-hex
    from cruxible_client.contracts.attestation_evidence import ClaimAttestationEvidenceRequest

    coord = AcceptedCoordinate.from_internal(instance.accepted_coordinate())
    ev_slot = service_prepare_claim_attestation_evidence(
        instance,
        request=ClaimAttestationEvidenceRequest(
            claim_id=f"{WI1}#status",
            because="Checked slot.",
        ),
        actor_id=OWNER.actor_id,
    )
    ev_handle = service_prepare_claim_attestation_evidence(
        instance,
        request=ClaimAttestationEvidenceRequest(
            claim_id=status_handle,
            because="Checked handle.",
        ),
        actor_id=OWNER.actor_id,
    )
    assert ev_slot.claim_id == ev_handle.claim_id
    assert CLAIM_FULL_RE.fullmatch(ev_slot.claim_id.removeprefix("Claim:"))
    with pytest.raises(CoreError, match="cruxible.get.ref_ambiguous"):
        service_prepare_claim_attestation_evidence(
            instance,
            request=ClaimAttestationEvidenceRequest(
                claim_id=f"{WI1}#labels",
                because="Ambiguous.",
            ),
            actor_id=OWNER.actor_id,
        )

    # 6. resolve_claim_version (prediction / resolution contract) accepts slot & 12-hex
    ver_slot = resolve_claim_version(instance, f"{WI1}#status")
    ver_handle = resolve_claim_version(instance, status_handle)
    assert ver_slot == ver_handle
    assert ver_slot.identity.name == ev_slot.claim_id
    backings_id = ver_slot.identity.qualified

    # 7. service_read_claim_backings (block repin --claim) accepts slot & 12-hex
    backings = service_read_claim_backings(
        instance,
        request=ClaimBackingsRequest(
            at=coord,
            claim_ids=(f"{WI1}#status", measured_handle),
        ),
    )
    assert len(backings.backings) == 2
    assert backings.backings[0].identity.qualified == backings_id

    # 8. retire accepts kind/id#field and 12-hex handle, and refuses ambiguous/empty slots
    ambig_retire = _write(
        instance,
        {"op": "retire", "target": f"{WI1}#labels", "reason": "superseded"},
        because="Ambiguous retire.",
    )
    assert (
        ambig_retire.refusal is not None
        and ambig_retire.refusal.code == "cruxible.write.slot_ambiguous"
    )
    assert all(_SHORT_CLAIM_RE.fullmatch(c) for c in ambig_retire.refusal.candidates)

    retired_slot = _write(
        instance,
        {"op": "retire", "target": f"{WI2}#status", "reason": "superseded"},
        because="Retire via slot ref.",
    )
    assert retired_slot.status == "accepted", retired_slot

    retired_handle = _write(
        instance,
        {"op": "retire", "target": status_handle, "reason": "superseded"},
        because="Retire via 12-hex handle.",
    )
    assert retired_handle.status == "accepted", retired_handle

    # After retiring wi-1#status, rebind/retire on the empty slot refuses cleanly.
    post_empty = _write(
        instance,
        {"op": "retire", "target": f"{WI1}#status", "reason": "superseded"},
        because="Already retired.",
    )
    assert post_empty.refusal is not None and post_empty.refusal.code == "cruxible.write.slot_empty"


def test_next_surfaces_slot_refs_for_unambiguous_slots_and_12hex_for_multi_claim_slots(
    tmp_path: Path,
) -> None:
    """next emits kind/id#field for single-claim slots and CLM-<12> for multi-claim slots."""

    instance, _ = seed_write_surface(tmp_path)
    # measured has an evidence rule, so writing without evidence lands uncovered in next!
    # labels is many-valued and also lands uncovered -> 2 live Claims on wi-1#labels.
    seeded = _write(
        instance,
        {"op": "set", "subject": WI1, "field": "measured", "value": 42},
        {"op": "add", "subject": WI1, "field": "labels", "value": "urgent"},
        {"op": "add", "subject": WI1, "field": "labels", "value": "blocker"},
        because="Seed uncovered single-claim and multi-claim slots.",
    )
    assert seeded.status == "accepted", seeded
    measured_handle = seeded.changes[0].claim
    label_handles = {seeded.changes[1].claim, seeded.changes[2].claim}
    assert measured_handle is not None and _SHORT_CLAIM_RE.fullmatch(measured_handle)
    assert all(h is not None and _SHORT_CLAIM_RE.fullmatch(h) for h in label_handles)

    queue_cli = _next(instance, surface="cli")
    _assert_no_32hex(queue_cli.model_dump(mode="json"))

    uncovered = [item for item in queue_cli.items if item.reason == "claim_uncovered"]
    by_subject = {item.subject_identity: item for item in uncovered}

    # Single-live-Claim slot: surfaced as kind/id#field with 12-hex handle in detail!
    assert f"{WI1}#measured" in by_subject, list(by_subject)
    single_item = by_subject[f"{WI1}#measured"]
    assert single_item.detail.get("claim") == measured_handle
    assert single_item.detail["subject"] == f"subjects/{WI1}.json"
    assert single_item.detail["subject"] in single_item.related_identities
    assert single_item.repair is not None and single_item.repair.command is not None
    assert "CLM-" not in single_item.repair.command or measured_handle in single_item.repair.command
    _assert_no_32hex(single_item.repair.command)

    # Multi-claim slot: MUST NOT surface wi-1#labels as subject_identity (would be ambiguous);
    # falls back to CLM-<12 hex> with detail["field_ref"] == wi-1#labels!
    assert f"{WI1}#labels" not in by_subject
    for handle in label_handles:
        assert handle in by_subject, (handle, list(by_subject))
        multi_item = by_subject[handle]
        assert multi_item.detail.get("field_ref") == f"{WI1}#labels"
        assert multi_item.repair is not None
        assert _SHORT_CLAIM_RE.fullmatch(multi_item.repair.target)
        # Retire alternative targets the unambiguous 12-hex handle, not wi-1#labels!
        retire_alts = [
            alt
            for alt in multi_item.repair.alternatives
            if alt.operation == "cruxible.claim.retire"
        ]
        assert retire_alts and retire_alts[0].command is not None
        assert handle in retire_alts[0].command
        assert f"{WI1}#labels" not in retire_alts[0].command

    # full_ids=True restores canonical Claim:CLM-<32 hex> identities in next.
    queue_full = _next(instance, surface="cli", full_ids=True)
    full_measured = resolve_claim_ref(
        instance, instance.accepted_coordinate(), f"{WI1}#measured"
    ).claim_id
    assert any(item.subject_identity == f"Claim:{full_measured}" for item in queue_full.items)


def test_next_stale_repair_priority_and_unambiguous_handles_on_many_valued_fields(
    tmp_path: Path,
) -> None:
    """D2 Phase 1: stale dependencies lead with inspect-first get (retire secondary), and
    rendered CLI/MCP repair claim_id/ref arguments always resolve uniquely to exact Claims."""

    instance, _ = seed_write_surface(tmp_path)
    workspace = tmp_path / "ws"

    # Seed WI2#status plus TWO live Claims on many-valued WI1#labels (both based_on WI2#status),
    # and a single-Claim many-valued slot WI2#labels (based_on WI2#status).
    seeded = _write(
        instance,
        {"op": "set", "subject": WI2, "field": "status", "value": "ready"},
        because="Seed upstream hub.",
    )
    assert seeded.status == "accepted", seeded
    hub_handle = seeded.changes[0].claim
    assert hub_handle is not None and _SHORT_CLAIM_RE.fullmatch(hub_handle)

    labels_write = _write(
        instance,
        {
            "op": "add",
            "subject": WI1,
            "field": "labels",
            "value": "alpha",
            "evidence": report_evidence(workspace, "label alpha evidence"),
            "based_on": [f"{WI2}#status"],
        },
        {
            "op": "add",
            "subject": WI1,
            "field": "labels",
            "value": "beta",
            "evidence": report_evidence(workspace, "label beta evidence"),
            "based_on": [f"{WI2}#status"],
        },
        {
            "op": "add",
            "subject": WI2,
            "field": "labels",
            "value": "gamma",
            "evidence": report_evidence(workspace, "label gamma evidence"),
            "based_on": [f"{WI2}#status"],
        },
        because="Seed two live Claims on WI1#labels and one on WI2#labels.",
    )
    assert labels_write.status == "accepted", labels_write
    alpha_handle = labels_write.changes[0].claim
    beta_handle = labels_write.changes[1].claim
    gamma_handle = labels_write.changes[2].claim
    assert alpha_handle is not None and beta_handle is not None and gamma_handle is not None

    # Also create WI2#title depending on `alpha` (one of the two live Claims in WI1#labels).
    dep_on_many = _write(
        instance,
        {
            "op": "set",
            "subject": WI2,
            "field": "title",
            "value": "depends on alpha label",
            "based_on": [alpha_handle],
        },
        because="Depend on one Claim inside a many-valued field.",
    )
    assert dep_on_many.status == "accepted", dep_on_many
    title_handle = dep_on_many.changes[0].claim
    assert title_handle is not None

    # Move both WI2#status (superseding the hub) and `alpha` (via rebind, keeping BOTH alpha and
    # beta live on WI1#labels so WI1#labels remains ambiguous).
    moved = _write(
        instance,
        {"op": "set", "subject": WI2, "field": "status", "value": "blocked"},
        {
            "op": "rebind",
            "target": alpha_handle,
            "evidence": report_evidence(workspace, "label alpha rebound evidence"),
        },
        because="Revise upstream hub and rebind alpha while beta stays live.",
    )
    assert moved.status == "accepted", moved

    coord = instance.accepted_coordinate()
    gamma_repair_args: dict[str, str] = {}

    for surface in ("cli", "mcp"):
        queue = _next(instance, surface=surface, full_ids=False)
        _assert_no_32hex(queue.model_dump(mode="json"))

        stale_items = [item for item in queue.items if item.reason == "claim_dependency_stale"]
        by_subject = {item.subject_identity: item for item in stale_items}

        # Multi-claim WI1#labels dependents surface under exact 12-hex handles, not WI1#labels.
        assert f"{WI1}#labels" not in by_subject
        assert alpha_handle in by_subject and beta_handle in by_subject
        # Single-live-Claim WI2#title surfaces as WI2#title for display, while executable repair
        # arguments stay exact 12-hex handles.
        assert f"{WI2}#title" in by_subject
        assert f"{WI2}#labels" in by_subject

        for item in stale_items:
            assert item.repair is not None and item.repair.command is not None
            # 1. Repair priority: inspect-first cruxible.get is primary, retire is secondary.
            assert item.repair.operation == "cruxible.get", (surface, item)
            assert item.repair.required_change == "read_what_changed_then_judge_the_claim"
            retire_alts = [
                alt for alt in item.repair.alternatives if alt.operation == "cruxible.claim.retire"
            ]
            assert len(retire_alts) == 1 and retire_alts[0].command is not None
            assert item.repair.alternatives[-1].operation == "cruxible.claim.retire"

            # 2. Executable claim_id / ref arguments MUST be exact 12-hex handles, NEVER
            # kind/id#field slot refs that could fail with cruxible.get.ref_ambiguous.
            for rep in (item.repair, *item.repair.alternatives):
                assert rep.command is not None
                assert f"{WI1}#labels" not in rep.command
                assert f"{WI2}#labels" not in rep.command
                assert f"{WI2}#status" not in rep.command
                assert f"{WI2}#title" not in rep.command
                if isinstance(rep.arguments, dict):
                    for key in ("claim_id", "ref"):
                        arg = rep.arguments.get(key)
                        if isinstance(arg, str):
                            assert _SHORT_CLAIM_RE.fullmatch(arg), (surface, key, arg, rep)
                            # Every emitted handle resolves uniquely to its exact Claim.
                            resolved = resolve_claim_ref(instance, coord, arg, require_live=True)
                            assert resolved.claim_id.startswith(arg)

            # Specifically verify WI2#title's inspect command opens `alpha` unambiguously via get
            # with detail="evidence" (which refuses kind/id#field on 2+ live Claims!).
            if item.subject_identity == f"{WI2}#title":
                ref_arg = item.repair.arguments["ref"]
                assert ref_arg == alpha_handle
                if surface == "cli":
                    assert item.repair.command == f"cruxible get {alpha_handle}"
                    assert (
                        retire_alts[0].command
                        == f"cruxible retire {title_handle} --because '<TEXT>'"
                    )
                else:
                    assert item.repair.command == f'cruxible_get(ref="{alpha_handle}")'
                    assert retire_alts[0].command == (
                        f'cruxible_write(changes=[{{"op": "retire", "target": "{title_handle}"}}], '
                        'because="<TEXT>")'
                    )
                ev = service_playbill_get(
                    instance,
                    request=GetRequest(ref=ref_arg, detail="evidence", surface=surface),
                    access=_READER,
                )
                assert ev.kind == "claim"

            if item.subject_identity == f"{WI2}#labels":
                gamma_repair_args[surface] = retire_alts[0].arguments["claim_id"]

    # 3. Even after adding a SECOND live Claim to WI2#labels later, the previously rendered
    # repair handle for `gamma` still resolves uniquely (never fails with ref_ambiguous).
    added_second = _write(
        instance,
        {
            "op": "add",
            "subject": WI2,
            "field": "labels",
            "value": "delta",
            "evidence": report_evidence(workspace, "label delta evidence"),
        },
        because="Make WI2#labels hold two live Claims after next ran.",
    )
    assert added_second.status == "accepted", added_second
    new_coord = instance.accepted_coordinate()
    for surface, handle_arg in gamma_repair_args.items():
        assert handle_arg == gamma_handle, surface
        resolved = resolve_claim_ref(instance, new_coord, handle_arg, require_live=True)
        assert resolved.claim_id.startswith(gamma_handle)

    # 4. READ_ONLY caller still sees inspect-first cruxible.get, with retire filtered out.
    ro_req = validate_playbill_next_request(
        NextRequest(
            evaluation_time=datetime.now(UTC),
            access_profile=_PROFILE,
            caller_surface="cli",
            full_ids=False,
        )
    )
    ro_queue = service_playbill_next(instance, request=ro_req, caller_rung=0)
    ro_stale = [item for item in ro_queue.items if item.reason == "claim_dependency_stale"]
    assert ro_stale
    for item in ro_stale:
        assert item.repair is not None and item.repair.operation == "cruxible.get"
        assert all(alt.operation != "cruxible.claim.retire" for alt in item.repair.alternatives)
