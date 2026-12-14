"""Incremental citation scaling and lifecycle parity for ``next/facts``.

Enforces ``dev.law/per-change-cost-invariant-at-scale`` for
``dev.roadmap_item/core-080-facts-citation-scaling-followup``: attaching or
retiring a single ``ClaimEvidenceAttachment`` on a live Claim with N existing
citations (4 -> 40 -> 400) runs in bounded O(1) work across full worker
catch-up (SQLite VM steps/statements, CAS/Capture envelope reads, attachment
blob reads, and derived row writes), prepares Claim-level repair arguments
once per Claim, reuses immutable Capture metadata, and maintains bit-for-bit
parity with ``rebuilt_tables`` and ``_oracle_claim_rows`` across add, retire,
Claim revision/replacement/retirement, evidence unavailability/recovery,
workspace and snapshot source drift, and ``next.expire`` freshness deadlines.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from cruxible_client.authoring.write_evidence import observe_evidence
from cruxible_client.contracts import claim_evidence_attachments
from cruxible_client.contracts.artifacts import ArtifactIdentity, ArtifactLifecycle
from cruxible_client.contracts.authoring.models import (
    SnapshotSelectionObservation,
    SnapshotSelectionSelector,
)
from cruxible_client.contracts.captures import (
    capture_contract_path,
    parse_capture_envelope,
    render_capture_contract,
    render_capture_envelope,
    snapshot_source_capture_contract,
)
from cruxible_client.contracts.cas_contracts import BodyAccessContext
from cruxible_client.contracts.claim_evidence_attachments import (
    ClaimEvidenceAttachment,
    claim_evidence_id,
    claim_evidence_path,
    parse_claim_evidence,
    render_claim_evidence,
)
from cruxible_client.contracts.claim_types import (
    ClaimEvidenceFreshness,
    ClaimFreshnessDuration,
    ClaimType,
    claim_type_path,
    render_claim_type,
)
from cruxible_client.contracts.claims import (
    ClaimBacking,
    build_claim_citation,
    claim_artifact_digest,
    claim_path,
    claim_statement_digest,
    parse_claim,
)
from cruxible_client.contracts.proposal_models import AuthenticatedActor
from cruxible_client.contracts.sources import SnapshotSourceSpec
from cruxible_client.contracts.write import FileEvidence, WriteRequest
from cruxible_core.consumers.next import NEXT_QUEUE, facts
from cruxible_core.evidence.claim_reobservations import (
    ClaimReobservationStore,
    ObservedContent,
    cited_content_keys,
)
from cruxible_core.governance.keys import generate_client_principal_key
from cruxible_core.indexes.projection import AcceptedCoordinate
from cruxible_core.indexes.typed_state import utc_microseconds
from cruxible_core.proposals.proposals import evaluate_proposal_tree
from cruxible_core.proposals.settlement import ChangeActorBinding
from cruxible_core.runtime import playbill_api
from cruxible_core.runtime.instance import PlaybillInstance
from cruxible_core.runtime.permissions import reset_permissions
from cruxible_core.runtime.playbill_manager import get_playbill_manager
from cruxible_core.server.credentials import reset_runtime_credential_store
from cruxible_core.server.registry import get_registry, reset_registry
from cruxible_core.service.authoring.write_verbs import WriteCaller, service_playbill_write
from cruxible_core.service.discovery import next as next_module
from cruxible_core.service.discovery.next import (
    NextDriftObservation,
    NextRequest,
    NextWorkspaceObservation,
    claim_citation_commitments,
    service_playbill_next,
)
from cruxible_core.service.evidence import evidence as ev_mod
from cruxible_core.storage import capture_metadata
from cruxible_core.triggers.journal import journal_path
from tests.core_support._write_support import _REPORTS_CATALOG, KIND, seed_write_vocabulary
from tests.support.internal_triggers import fire_internal_triggers
from tests.test_consumers.test_next_queue import _maintained_workspace_reads, _oracle_only
from tests.test_evidence.test_slot_verdict_reuse import _rewrite_in_place
from tests.test_integration.test_next_closed_loop import _access
from tests.test_scale import _counters
from tests.test_scale._counters import counting, trace_sqlite

_READ = BodyAccessContext(principal_id="citation-scaling-test", can_read_body=True)
_WI1 = f"{KIND}/wi-1"


def _caller(actor_id: str = "operator") -> WriteCaller:
    return WriteCaller(
        actor=AuthenticatedActor(actor_id=actor_id),
        may_approve=True,
        may_activate=True,
    )


@contextmanager
def _isolated_state(tmp_path: Path) -> Iterator[Path]:
    state = tmp_path / "state"
    prev_env = os.environ.get("CRUXIBLE_STATE_ROOT")
    os.environ["CRUXIBLE_STATE_ROOT"] = str(state)
    orig_prefixes = _counters._prefixes
    _counters._prefixes = lambda path: (*orig_prefixes(path), "/dev/fd", "/proc/self/fd")
    reset_permissions()
    reset_registry()
    reset_runtime_credential_store()
    get_playbill_manager().clear()
    try:
        with trace_sqlite(state):
            yield state
    finally:
        _counters._prefixes = orig_prefixes
        get_playbill_manager().clear()
        reset_runtime_credential_store()
        reset_registry()
        reset_permissions()
        if prev_env is None:
            os.environ.pop("CRUXIBLE_STATE_ROOT", None)
        else:
            os.environ["CRUXIBLE_STATE_ROOT"] = prev_env


def _init_world(
    tmp_path: Path,
    *,
    inst_id: str,
    stale_after_seconds: int | None = None,
    include_replace: bool = False,
    include_snap: bool = False,
    extra_principals: tuple[str, ...] = (),
) -> tuple[PlaybillInstance, Path]:
    reg = get_registry().create_governed_instance_with_id(inst_id)
    principals = [
        generate_client_principal_key(
            tmp_path / f"custody-{inst_id}-{pid}",
            principal_id=pid,
            kind="ordinary",
            forbidden_roots=(Path(reg.record.location),),
        ).principal
        for pid in ("operator", *extra_principals)
    ]
    playbill_api.playbill_init(inst_id, principals=tuple(principals))
    instance = get_playbill_manager().get(inst_id)
    seed_write_vocabulary(instance, actor_id="operator")

    head = instance.accepted_coordinate()
    tree = dict(instance.tree_at(head.git_oid))
    base_ct = ClaimType.model_validate_json(tree[claim_type_path(f"{KIND}.measured")])
    title_ct = ClaimType.model_validate_json(tree[claim_type_path(f"{KIND}.title")])

    accum_update: dict[str, Any] = {
        "identity": title_ct.identity.model_copy(update={"name": f"{KIND}.accum_metric"}),
        "predicate": f"{KIND}.accum_metric",
        "revision_evidence": "accumulate",
        "evidence_requirement": "captured",
        "evidence_admission_policy": base_ct.evidence_admission_policy,
    }
    if stale_after_seconds is not None:
        accum_update["evidence_freshness"] = ClaimEvidenceFreshness(
            stale_after=ClaimFreshnessDuration(microseconds=stale_after_seconds * 1_000_000)
        )
    accum_ct = title_ct.model_copy(update=accum_update)
    tree[claim_type_path(f"{KIND}.accum_metric")] = render_claim_type(accum_ct)

    if include_replace:
        replace_ct = title_ct.model_copy(
            update={
                "identity": title_ct.identity.model_copy(update={"name": f"{KIND}.replace_metric"}),
                "predicate": f"{KIND}.replace_metric",
                "revision_evidence": "replace",
                "evidence_requirement": "captured",
                "evidence_admission_policy": base_ct.evidence_admission_policy,
            }
        )
        tree[claim_type_path(f"{KIND}.replace_metric")] = render_claim_type(replace_ct)

    if include_snap:
        snap_contract = snapshot_source_capture_contract("snap.shared")
        tree[capture_contract_path(snap_contract.identity.name)] = render_capture_contract(
            snap_contract
        )
        base_policy = base_ct.evidence_admission_policy
        assert base_policy is not None
        snap_rule = base_policy.rules[0].model_copy(
            update={
                "capture_contracts": (
                    base_policy.rules[0]
                    .capture_contracts[0]
                    .model_copy(update={"target": snap_contract.identity}),
                )
            }
        )
        snap_policy = base_policy.model_copy(update={"rules": (snap_rule,)})
        snap_ct = title_ct.model_copy(
            update={
                "identity": title_ct.identity.model_copy(update={"name": f"{KIND}.snap_metric"}),
                "predicate": f"{KIND}.snap_metric",
                "revision_evidence": "accumulate",
                "evidence_requirement": "captured",
                "evidence_admission_policy": snap_policy,
            }
        )
        tree[claim_type_path(f"{KIND}.snap_metric")] = render_claim_type(snap_ct)

    evaluated = evaluate_proposal_tree(
        base_tree=instance.tree_at(head.git_oid),
        current_tree=instance.tree_at(head.git_oid),
        proposed_tree=tree,
        current=head,
        bodies=instance.body_store(),
        timestamp="2026-12-03T12:00:00.000000Z",
        rebased=False,
        actor_id="operator",
    )
    assert evaluated.candidate is not None
    instance.settle_and_activate(
        base=head,
        candidate_tree=evaluated.tree,
        candidate=evaluated.candidate,
        approvals=(),
        actor_binding=ChangeActorBinding(actor_id="operator"),
        proposal_actor_id="operator",
    )

    ws = tmp_path / f"ws-{inst_id}"
    (ws / ".cruxible").mkdir(parents=True, exist_ok=True)
    (ws / ".cruxible" / "files.yaml").write_text(_REPORTS_CATALOG, encoding="utf-8")
    return instance, ws


def _catch_up_facts(instance: PlaybillInstance, *, inst_id: str, now: datetime) -> None:
    facts._PART.match(instance, now=now, daemon_id="test")
    mgr = SimpleNamespace(get=lambda _id: instance)
    for work in facts._PART.due(instance, now=now):
        facts._PART.run(mgr, inst_id, work, now=now)


def _drain_next_queue(instance: PlaybillInstance, *, inst_id: str, now: datetime) -> None:
    fire_internal_triggers(instance, now=now)
    mgr = SimpleNamespace(get=lambda _id: instance)
    for _pass in range(16):
        NEXT_QUEUE.match(instance, now=now, daemon_id="test")
        units = tuple(NEXT_QUEUE.due(instance, now=now))
        if not units:
            return
        for work in units:
            NEXT_QUEUE.run(mgr, inst_id, work, now=now)
    raise AssertionError("NEXT_QUEUE did not quiesce")


def _assert_facts_and_oracle_parity(
    instance: PlaybillInstance,
    *,
    at: datetime,
    workspace_observation: NextWorkspaceObservation | None = None,
) -> Any:
    stored = facts.stored_tables(instance)
    assert stored is not None
    rebuilt = facts.rebuilt_tables(instance, at=at)
    for table in facts.TABLES:
        assert stored[table] == rebuilt[table], f"rebuilt parity mismatch on {table}"

    request = NextRequest(
        at=AcceptedCoordinate.from_internal(instance.accepted_coordinate()),
        evaluation_time=at,
        access_profile=_access(),
        workspace_observation=workspace_observation,
    )
    with (
        patch.object(next_module, "_oracle_claim_rows", side_effect=AssertionError("folded")),
        _maintained_workspace_reads(),
    ):
        served = service_playbill_next(instance, request=request)
    with _oracle_only():
        oracle = service_playbill_next(instance, request=request)
    assert served.model_dump_json() == oracle.model_dump_json()
    assert served.result_digest == oracle.result_digest
    return served


def _write_file_evidence(
    instance: PlaybillInstance,
    ws: Path,
    *,
    subject: str,
    field: str,
    value: Any,
    line_text: str,
    because: str,
    full_ids: bool = True,
    actor_id: str = "operator",
) -> Any:
    (ws / "reports.md").write_text(f"# Reports\n\n{line_text}\n", encoding="utf-8")
    ev = observe_evidence(FileEvidence.parse(f"reports.md#{line_text}"), workspace=ws)
    assert ev is not None
    req = WriteRequest.model_validate(
        {
            "changes": [
                {
                    "op": "set",
                    "subject": subject,
                    "field": field,
                    "value": value,
                    "evidence": ev.model_dump(mode="json"),
                }
            ],
            "because": because,
            "accept": "if_allowed",
            "surface": "sdk",
            "full_ids": full_ids,
        }
    )
    out = service_playbill_write(instance, request=req, caller=_caller(actor_id))
    assert out.status == "accepted", out
    return out


def _seed_many_distinct_attachments(
    instance: PlaybillInstance,
    ws: Path,
    *,
    target_citations: int,
    field: str = "accum_metric",
    value: str = "steady",
) -> str:
    """Seed 1 inline citation + ``target_citations - 1`` distinct ClaimEvidenceAttachments.

    Produces genuine daemon-signed workspace-file Captures in batches of 32
    (``MAX_WRITE_EVIDENCE_ITEMS``) through ``service_playbill_write`` on a
    staging Subject, then activates ``target_citations - 1`` distinct single-citation
    ``ClaimEvidenceAttachment`` artifacts on ``_WI1`` in one governed proposal and
    retires the staging Claim so every citation is a real accepted ledger artifact.
    """

    assert target_citations >= 1
    first = _write_file_evidence(
        instance,
        ws,
        subject=_WI1,
        field=field,
        value=value,
        line_text="observation line 0000 payload",
        because="Seed base Claim",
    )
    claim_id = first.changes[0].claim
    assert claim_id is not None
    if target_citations == 1:
        return claim_id

    needed = target_citations - 1
    batch_size = 32
    produced_count = 0
    idx = 1
    while produced_count < needed:
        chunk = min(batch_size, needed - produced_count)
        lines = [f"observation line {idx + k:04d} payload" for k in range(chunk)]
        idx += chunk
        (ws / "reports.md").write_text("# Reports\n\n" + "\n".join(lines) + "\n", encoding="utf-8")
        evs = []
        for line in lines:
            ev = observe_evidence(FileEvidence.parse(f"reports.md#{line}"), workspace=ws)
            assert ev is not None
            evs.append(ev.model_dump(mode="json"))
        req = WriteRequest.model_validate(
            {
                "changes": [
                    {
                        "op": "set",
                        "subject": _WI1,
                        "field": field,
                        "value": value,
                        "evidence": evs if len(evs) > 1 else evs[0],
                    }
                ],
                "because": f"Seed capture batch {produced_count}",
                "accept": "if_allowed",
                "surface": "sdk",
                "full_ids": True,
            }
        )
        out = service_playbill_write(instance, request=req, caller=_caller())
        assert out.status == "accepted", out
        produced_count += chunk

    # Split the batched ClaimEvidenceAttachments into one live attachment per
    # Capture so ``claim_evidence`` also scales 4 -> 40 -> 400 (all direct-admitted).
    head = instance.accepted_coordinate()
    base_raw = instance.blob_at(head.git_oid, claim_path(claim_id))
    assert base_raw is not None
    base_claim = parse_claim(base_raw, path=claim_path(claim_id))
    inline_captures = set(base_claim.backing.capture_digests)
    with instance.bind_accepted_projection(head) as proj:
        batch_att_paths = [
            str(r[0])
            for r in proj.typed.connection.execute(
                "SELECT path FROM claim_evidence WHERE claim_identity=? AND lifecycle='live' "
                "ORDER BY path",
                (f"Claim:{claim_id}",),
            ).fetchall()
        ]
    produced_citations: list[tuple[str, Any, tuple[Any, ...]]] = []
    provenance_pins: tuple[Any, ...] = ()
    store = instance.body_store()
    tree = dict(instance.tree_at(head.git_oid))
    for att_path in batch_att_paths:
        batch_att = parse_claim_evidence(tree[att_path], path=att_path)
        if not provenance_pins:
            provenance_pins = batch_att.pins
        if len(batch_att.backing.capture_digests) == 1:
            continue
        for cit in batch_att.backing.citations:
            if cit.capture_digest not in inline_captures:
                commitment_d = parse_capture_envelope(
                    store.read(cit.capture_digest, access=_READ)
                ).commitment.digest
                matching_mappings = tuple(
                    m.model_copy(update={"spans": kept_spans})
                    for m in batch_att.backing.source_mappings
                    if (kept_spans := tuple(s for s in m.spans if s.content_digest == commitment_d))
                )
                produced_citations.append((cit.capture_digest, cit, matching_mappings))
        retired_batch = batch_att.model_copy(
            update={
                "lifecycle": ArtifactLifecycle(
                    state="retired",
                    predecessor_digest=claim_evidence_attachments.claim_evidence_digest(
                        batch_att
                    ).tagged,
                )
            }
        )
        tree[att_path] = render_claim_evidence(retired_batch)

    if produced_citations:
        base_artifact_digest = claim_artifact_digest(base_claim).tagged
        base_statement_digest = claim_statement_digest(base_claim.statement).tagged
        for cap_d, cit, source_mappings in produced_citations:
            ev_id = claim_evidence_id(
                base_claim.identity,
                claim_artifact_digest=base_artifact_digest,
                claim_statement_digest=base_statement_digest,
                citations=(cit,),
            )
            attachment = ClaimEvidenceAttachment(
                identity=ArtifactIdentity(kind="ClaimEvidence", name=ev_id),
                claim=base_claim.identity,
                claim_artifact_digest=base_artifact_digest,
                claim_statement_digest=base_statement_digest,
                backing=ClaimBacking(
                    referent_context=base_claim.backing.referent_context,
                    capture_digests=(cap_d,),
                    citations=(cit,),
                    source_mappings=source_mappings,
                ),
                pins=provenance_pins,
            )
            tree[claim_evidence_path(ev_id)] = render_claim_evidence(attachment)

        evaluated = evaluate_proposal_tree(
            base_tree=instance.tree_at(head.git_oid),
            current_tree=instance.tree_at(head.git_oid),
            proposed_tree=tree,
            current=head,
            bodies=instance.body_store(),
            producer_receipt_resolver=instance.capture_verification_context(),
            timestamp=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
            rebased=False,
            actor_id="operator",
        )
        assert evaluated.candidate is not None, evaluated.diagnostics
        instance.settle_and_activate(
            base=head,
            candidate_tree=evaluated.tree,
            candidate=evaluated.candidate,
            approvals=(),
            actor_binding=ChangeActorBinding(actor_id="operator"),
            proposal_actor_id="operator",
        )
    return claim_id


def _retire_attachments(
    instance: PlaybillInstance,
    att_paths: tuple[str, ...],
    *,
    timestamp: str,
) -> None:
    head = instance.accepted_coordinate()
    tree = dict(instance.tree_at(head.git_oid))
    for att_path in att_paths:
        raw = tree[att_path]
        att = parse_claim_evidence(raw, path=att_path)
        retired = att.model_copy(
            update={
                "lifecycle": ArtifactLifecycle(
                    state="retired",
                    predecessor_digest=claim_evidence_attachments.claim_evidence_digest(att).tagged,
                )
            }
        )
        tree[att_path] = render_claim_evidence(retired)
    evaluated = evaluate_proposal_tree(
        base_tree=instance.tree_at(head.git_oid),
        current_tree=instance.tree_at(head.git_oid),
        proposed_tree=tree,
        current=head,
        bodies=instance.body_store(),
        producer_receipt_resolver=instance.capture_verification_context(),
        timestamp=timestamp,
        rebased=False,
        actor_id="operator",
    )
    assert evaluated.candidate is not None, evaluated.diagnostics
    instance.settle_and_activate(
        base=head,
        candidate_tree=evaluated.tree,
        candidate=evaluated.candidate,
        approvals=(),
        actor_binding=ChangeActorBinding(actor_id="operator"),
        proposal_actor_id="operator",
    )


def _statement_runs(window: Any, needle: str) -> int:
    total = 0
    for stmt, paths in window.paths.items():
        if needle in stmt:
            total += sum(count for (kind, _), count in paths.items() if kind == "runs")
    return total


def _deadline(instance: PlaybillInstance) -> datetime | None:
    if not journal_path(instance).exists():
        return None
    with sqlite3.connect(journal_path(instance)) as conn:
        row = conn.execute(
            "SELECT due_at FROM deadlines WHERE name=?", (facts.NEXT_EXPIRE,)
        ).fetchone()
    return None if row is None else datetime.fromisoformat(str(row[0]).replace("Z", "+00:00"))


def _stage_snapshot(
    instance: PlaybillInstance, *, source_id: str, payload: bytes, replace: bool = False
) -> tuple[dict[str, Any], dict[str, Any]]:
    digest = "sha256:" + hashlib.sha256(payload).hexdigest()
    instance.body_store().store(payload)
    src: dict[str, Any] = {
        "source_id": source_id,
        "spec": SnapshotSourceSpec(body_digest=digest, byte_length=len(payload)).model_dump(
            mode="json"
        ),
    }
    if replace:
        src["replace"] = True
    obs = SnapshotSelectionObservation(
        source_id=source_id,
        source_content_digest=digest,
        source_byte_length=len(payload),
        selector=SnapshotSelectionSelector(mode="whole"),
        selected_bytes_digest=digest,
    )
    ev: dict[str, Any] = {
        "kind": "snapshot",
        "source_id": source_id,
        "whole": True,
        "observation": obs.model_dump(mode="json"),
    }
    if replace:
        ev["replace"] = True
    return src, ev


def _stage_snapshot_span(
    instance: PlaybillInstance,
    *,
    source_id: str,
    payload: bytes,
    anchor: str,
    include_source: bool = False,
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    digest = "sha256:" + hashlib.sha256(payload).hexdigest()
    instance.body_store().store(payload)
    anchor_bytes = anchor.encode("utf-8")
    start_byte = payload.index(anchor_bytes)
    end_byte = start_byte + len(anchor_bytes)
    selected_digest = "sha256:" + hashlib.sha256(anchor_bytes).hexdigest()
    src: dict[str, Any] | None = (
        {
            "source_id": source_id,
            "spec": SnapshotSourceSpec(body_digest=digest, byte_length=len(payload)).model_dump(
                mode="json"
            ),
        }
        if include_source
        else None
    )
    obs = SnapshotSelectionObservation(
        source_id=source_id,
        source_content_digest=digest,
        source_byte_length=len(payload),
        selector=SnapshotSelectionSelector(
            mode="span",
            anchor=anchor,
            start_byte=start_byte,
            end_byte=end_byte,
            observed_occurrence_count=1,
        ),
        selected_bytes_digest=selected_digest,
    )
    ev: dict[str, Any] = {
        "kind": "snapshot",
        "source_id": source_id,
        "anchor": anchor,
        "observation": obs.model_dump(mode="json"),
    }
    return src, ev


def _seed_many_shared_snapshot_attachments(
    instance: PlaybillInstance,
    *,
    source_id: str,
    payload: bytes,
    target_citations: int,
    field: str = "snap_metric",
    value: str = "steady",
) -> str:
    """Seed ``target_citations`` distinct single-citation attachments on one SnapshotSourceSpec."""

    assert target_citations >= 1
    src0, ev0 = _stage_snapshot_span(
        instance,
        source_id=source_id,
        payload=payload,
        anchor="snapshot anchor 0000 payload",
        include_source=True,
    )
    assert src0 is not None
    first = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Seed base snapshot Claim",
                "sources": [src0],
                "changes": [
                    {
                        "op": "set",
                        "subject": _WI1,
                        "field": field,
                        "value": value,
                        "evidence": ev0,
                    }
                ],
                "accept": "if_allowed",
                "surface": "sdk",
                "full_ids": True,
            }
        ),
        caller=_caller(),
    )
    assert first.status == "accepted", first
    claim_id = first.changes[0].claim
    assert claim_id is not None
    if target_citations == 1:
        return claim_id

    needed = target_citations - 1
    batch_size = 32
    produced_count = 0
    idx = 1
    while produced_count < needed:
        chunk = min(batch_size, needed - produced_count)
        evs = []
        for k in range(chunk):
            _s, ev = _stage_snapshot_span(
                instance,
                source_id=source_id,
                payload=payload,
                anchor=f"snapshot anchor {idx + k:04d} payload",
            )
            evs.append(ev)
        idx += chunk
        out = service_playbill_write(
            instance,
            request=WriteRequest.model_validate(
                {
                    "because": f"Seed snapshot capture batch {produced_count}",
                    "changes": [
                        {
                            "op": "set",
                            "subject": _WI1,
                            "field": field,
                            "value": value,
                            "evidence": evs if len(evs) > 1 else evs[0],
                        }
                    ],
                    "accept": "if_allowed",
                    "surface": "sdk",
                    "full_ids": True,
                }
            ),
            caller=_caller(),
        )
        assert out.status == "accepted", out
        produced_count += chunk

    # Split batched ClaimEvidenceAttachments into one live attachment per Capture.
    head = instance.accepted_coordinate()
    base_raw = instance.blob_at(head.git_oid, claim_path(claim_id))
    assert base_raw is not None
    base_claim = parse_claim(base_raw, path=claim_path(claim_id))
    inline_captures = set(base_claim.backing.capture_digests)
    with instance.bind_accepted_projection(head) as proj:
        batch_att_paths = [
            str(r[0])
            for r in proj.typed.connection.execute(
                "SELECT path FROM claim_evidence WHERE claim_identity=? AND lifecycle='live' "
                "ORDER BY path",
                (f"Claim:{claim_id}",),
            ).fetchall()
        ]
    produced_citations: list[tuple[str, Any, tuple[Any, ...]]] = []
    provenance_pins: tuple[Any, ...] = ()
    store = instance.body_store()
    tree = dict(instance.tree_at(head.git_oid))
    for att_path in batch_att_paths:
        batch_att = parse_claim_evidence(tree[att_path], path=att_path)
        if not provenance_pins:
            provenance_pins = batch_att.pins
        if len(batch_att.backing.capture_digests) == 1:
            continue
        for cit in batch_att.backing.citations:
            if cit.capture_digest not in inline_captures:
                commitment_d = parse_capture_envelope(
                    store.read(cit.capture_digest, access=_READ)
                ).commitment.digest
                matching_mappings = tuple(
                    m.model_copy(update={"spans": kept_spans})
                    for m in batch_att.backing.source_mappings
                    if (kept_spans := tuple(s for s in m.spans if s.content_digest == commitment_d))
                )
                produced_citations.append((cit.capture_digest, cit, matching_mappings))
        retired_batch = batch_att.model_copy(
            update={
                "lifecycle": ArtifactLifecycle(
                    state="retired",
                    predecessor_digest=claim_evidence_attachments.claim_evidence_digest(
                        batch_att
                    ).tagged,
                )
            }
        )
        tree[att_path] = render_claim_evidence(retired_batch)

    if produced_citations:
        base_artifact_digest = claim_artifact_digest(base_claim).tagged
        base_statement_digest = claim_statement_digest(base_claim.statement).tagged
        for cap_d, cit, source_mappings in produced_citations:
            ev_id = claim_evidence_id(
                base_claim.identity,
                claim_artifact_digest=base_artifact_digest,
                claim_statement_digest=base_statement_digest,
                citations=(cit,),
            )
            attachment = ClaimEvidenceAttachment(
                identity=ArtifactIdentity(kind="ClaimEvidence", name=ev_id),
                claim=base_claim.identity,
                claim_artifact_digest=base_artifact_digest,
                claim_statement_digest=base_statement_digest,
                backing=ClaimBacking(
                    referent_context=base_claim.backing.referent_context,
                    capture_digests=(cap_d,),
                    citations=(cit,),
                    source_mappings=source_mappings,
                ),
                pins=provenance_pins,
            )
            tree[claim_evidence_path(ev_id)] = render_claim_evidence(attachment)

        evaluated = evaluate_proposal_tree(
            base_tree=instance.tree_at(head.git_oid),
            current_tree=instance.tree_at(head.git_oid),
            proposed_tree=tree,
            current=head,
            bodies=instance.body_store(),
            producer_receipt_resolver=instance.capture_verification_context(),
            timestamp=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
            rebased=False,
            actor_id="operator",
        )
        assert evaluated.candidate is not None, evaluated.diagnostics
        instance.settle_and_activate(
            base=head,
            candidate_tree=evaluated.tree,
            candidate=evaluated.candidate,
            approvals=(),
            actor_binding=ChangeActorBinding(actor_id="operator"),
            proposal_actor_id="operator",
        )
    return claim_id


def _measure_full_queue_drain(
    instance: PlaybillInstance,
    *,
    state: Path,
    inst_id: str,
    claim_id: str,
    now: datetime,
    cold_capture_cache: bool,
) -> dict[str, int]:
    """Drain the full ``NEXT_QUEUE`` inside ``counting(..., count_python_calls=True)``."""

    with instance.bind_accepted_projection(instance.accepted_coordinate()):
        pass
    if cold_capture_cache:
        capture_metadata._ENVELOPES.clear()
        ev_mod._AVAILABILITY_MEMO.clear()

    extra: Counter[str] = Counter()
    orig_parse_att = claim_evidence_attachments.parse_claim_evidence

    def counted_parse_att(*args: Any, **kwargs: Any) -> Any:
        extra["parse_claim_evidence"] += 1
        return orig_parse_att(*args, **kwargs)

    with (
        patch.object(claim_evidence_attachments, "parse_claim_evidence", counted_parse_att),
        counting(state, count_python_calls=True) as window,
    ):
        _drain_next_queue(instance, inst_id=inst_id, now=now)

    stored_after = facts.stored_tables(instance)
    assert stored_after is not None
    vi = facts._FACT_COLUMNS.index("verdict_json")
    claim_rows = [r for r in stored_after["claim_facts"] if r[0] == f"Claim:{claim_id}"]
    assert len(claim_rows) == 1
    verdict_raw = str(claim_rows[0][vi])
    return {
        "sql_vm_steps": window.counts["sql_vm_steps"],
        "sql_statements": window.counts["sql_statements"],
        "cas_body_reads": window.counts["cas_body_reads"],
        "file_opens": window.counts["file_opens"],
        "git_blob_reads": window.counts["git_blob_reads"],
        "python_calls": window.counts["python_calls"],
        "canonical_encodes": window.counts["canonical_encodes"],
        "canonical_digests": window.counts["canonical_digests"],
        "verdict_json_bytes": len(verdict_raw.encode("utf-8")),
        "parse_claim_evidence": extra["parse_claim_evidence"],
        "cit_inserts": _statement_runs(window, "INSERT INTO citation_commitments"),
        "cit_deletes": _statement_runs(window, "DELETE FROM citation_commitments"),
        "cb_inserts": _statement_runs(window, "INSERT INTO capture_bodies"),
        "cb_deletes": _statement_runs(window, "DELETE FROM capture_bodies"),
        "fr_inserts": _statement_runs(window, "INSERT OR IGNORE INTO fact_reads"),
        "fr_deletes": _statement_runs(window, "DELETE FROM fact_reads"),
        "mvcc_ce_scans": _statement_runs(window, "FROM claim_evidence"),
        "snap_source_scans": _statement_runs(window, "citation_commitments_by_snapshot_source"),
    }


def test_incremental_attachment_add_is_o1_across_4_40_400_citations(tmp_path: Path) -> None:
    """dev.law/per-change-cost-invariant-at-scale: +1 citation full-queue drain is O(1)."""

    warm_metrics: dict[int, dict[str, int]] = {}
    cold_metrics: dict[int, dict[str, int]] = {}
    now = datetime.now(UTC) + timedelta(minutes=1)
    for n in (4, 40, 400):
        with _isolated_state(tmp_path / f"run_{n}") as state:
            inst_id = f"inst_scale_{n}"
            instance, ws = _init_world(tmp_path / f"run_{n}", inst_id=inst_id)
            claim_id = _seed_many_distinct_attachments(instance, ws, target_citations=n)
            _drain_next_queue(instance, inst_id=inst_id, now=now)

            head = instance.accepted_coordinate()
            with instance.bind_accepted_projection(head) as proj:
                att_count = int(
                    proj.typed.connection.execute(
                        "SELECT count(*) FROM claim_evidence "
                        "WHERE claim_identity=? AND lifecycle='live'",
                        (f"Claim:{claim_id}",),
                    ).fetchone()[0]
                )
                use_count = int(
                    proj.typed.connection.execute(
                        "SELECT count(*) FROM citation_uses "
                        "WHERE owner_kind='Claim' AND owner_key=?",
                        (f"Claim:{claim_id}",),
                    ).fetchone()[0]
                )
            assert att_count == n - 1
            assert use_count == n

            # 1. Warm Capture cache: attach ONE new citation and drain full NEXT_QUEUE.
            _write_file_evidence(
                instance,
                ws,
                subject=_WI1,
                field="accum_metric",
                value="steady",
                line_text=f"measured warm incremental citation {n:04d}",
                because=f"Measured warm +1 citation at N={n}",
            )
            warm_metrics[n] = _measure_full_queue_drain(
                instance,
                state=state,
                inst_id=inst_id,
                claim_id=claim_id,
                now=now,
                cold_capture_cache=False,
            )
            _assert_facts_and_oracle_parity(instance, at=now)

            # 2. Cold Capture cache: attach ONE more citation, clear Capture/availability
            #    memos, and drain full NEXT_QUEUE.
            _write_file_evidence(
                instance,
                ws,
                subject=_WI1,
                field="accum_metric",
                value="steady",
                line_text=f"measured cold incremental citation {n:04d}",
                because=f"Measured cold +1 citation at N={n}",
            )
            cold_metrics[n] = _measure_full_queue_drain(
                instance,
                state=state,
                inst_id=inst_id,
                claim_id=claim_id,
                now=now,
                cold_capture_cache=True,
            )
            _assert_facts_and_oracle_parity(instance, at=now)

            stored_after = facts.stored_tables(instance)
            assert stored_after is not None
            vi = facts._FACT_COLUMNS.index("verdict_json")
            claim_rows = [r for r in stored_after["claim_facts"] if r[0] == f"Claim:{claim_id}"]
            assert len(claim_rows) == 1
            summary_after = json.loads(str(claim_rows[0][vi]))
            assert summary_after["fmt"] == facts._VERDICT_SUMMARY_FORMAT
            dc_after = summary_after["dc"]
            assert summary_after["sc"] == 1
            assert sum(pair[1] for pair in dc_after.values()) == n + 2
            assert sum(pair[0] for pair in dc_after.values()) == n + 2
            assert (
                len(
                    [r for r in stored_after["citation_commitments"] if r[0] == f"Claim:{claim_id}"]
                )
                == n + 2
            )

    for label, series in (("warm", warm_metrics), ("cold", cold_metrics)):
        for n in (4, 40, 400):
            m = series[n]
            assert m["parse_claim_evidence"] == 1, (label, n, m)
            # Full NEXT_QUEUE drain reads only the 1 new attachment blob plus a constant
            # handful of metadata blobs for the other queue parts (constant across 4/40/400).
            assert m["git_blob_reads"] <= 6, (label, n, m)
            assert m["cit_inserts"] == 7, (label, n, m)
            assert m["cit_deletes"] == 1, (label, n, m)
            assert m["cb_inserts"] == 8, (label, n, m)
            assert m["cb_deletes"] == 0, (label, n, m)
            assert m["fr_inserts"] <= 12, (label, n, m)
            assert m["fr_deletes"] == 0, (label, n, m)
            assert m["mvcc_ce_scans"] == 0, (label, n, m)
            assert m["verdict_json_bytes"] <= 320, (label, n, m)
            # Full NEXT_QUEUE drain: EvidencePart checks the 1 newly attached Capture's
            # envelope + CAS body (2 O(1) reads) plus FactsPart reads 0 (warm) or 1 (cold).
            expected_cas = 2 if label == "warm" else 3
            assert m["cas_body_reads"] == expected_cas, (label, n, m)

        # Bounded O(1) SQL, blob, CAS, file-open, Python, canonical, and serialized-byte
        # work across 100x growth (4 -> 40 -> 400).
        for big in (40, 400):
            assert series[big]["sql_statements"] <= series[4]["sql_statements"] + 15, (
                label,
                series,
            )
            assert series[big]["sql_vm_steps"] <= int(series[4]["sql_vm_steps"] * 1.15) + 600, (
                label,
                series,
            )
            assert series[big]["file_opens"] <= series[4]["file_opens"] + 4, (label, series)
            assert series[big]["python_calls"] <= int(series[4]["python_calls"] * 1.15) + 500, (
                label,
                series,
            )
            assert series[big]["canonical_encodes"] <= series[4]["canonical_encodes"] + 4, (
                label,
                series,
            )
            assert series[big]["canonical_digests"] <= series[4]["canonical_digests"] + 4, (
                label,
                series,
            )
            # Serialized verdict_json size is O(1) (integer digit growth <= 4 bytes).
            assert series[big]["verdict_json_bytes"] <= series[4]["verdict_json_bytes"] + 4, (
                label,
                series,
            )
            assert series[big]["cas_body_reads"] == series[4]["cas_body_reads"], (label, series)
            assert series[big]["git_blob_reads"] == series[4]["git_blob_reads"], (label, series)
            assert series[big]["cit_inserts"] == series[4]["cit_inserts"], (label, series)
            assert series[big]["cb_inserts"] == series[4]["cb_inserts"], (label, series)
            assert series[big]["fr_inserts"] == series[4]["fr_inserts"], (label, series)


def test_freshness_incremental_attachment_add_is_o1_across_4_40_400_citations(
    tmp_path: Path,
) -> None:
    """Freshness-enabled Claim (+claim_freshness + slot_rows) stays O(1) across 4 -> 40 -> 400."""

    metrics: dict[int, dict[str, int]] = {}
    now = datetime.now(UTC) + timedelta(minutes=1)
    for n in (4, 40, 400):
        with _isolated_state(tmp_path / f"fresh_{n}") as state:
            inst_id = f"inst_fresh_scale_{n}"
            instance, ws = _init_world(
                tmp_path / f"fresh_{n}", inst_id=inst_id, stale_after_seconds=3600
            )
            claim_id = _seed_many_distinct_attachments(instance, ws, target_citations=n)
            _drain_next_queue(instance, inst_id=inst_id, now=now)

            _write_file_evidence(
                instance,
                ws,
                subject=_WI1,
                field="accum_metric",
                value="steady",
                line_text=f"freshness incremental citation {n:04d}",
                because=f"Measured freshness +1 citation at N={n}",
            )
            metrics[n] = _measure_full_queue_drain(
                instance,
                state=state,
                inst_id=inst_id,
                claim_id=claim_id,
                now=now,
                cold_capture_cache=True,
            )
            _assert_facts_and_oracle_parity(instance, at=now)
            stored_after = facts.stored_tables(instance)
            assert stored_after is not None
            assert (
                len([r for r in stored_after["claim_freshness"] if r[0] == f"Claim:{claim_id}"])
                == n + 1
            )

    for n in (4, 40, 400):
        # 2 EvidencePart checks (envelope + CAS body for the 1 new Capture) + 1 cold FactsPart read.
        assert metrics[n]["cas_body_reads"] == 3, (n, metrics)
    for big in (40, 400):
        assert metrics[big]["sql_statements"] <= metrics[4]["sql_statements"] + 15, metrics
        assert metrics[big]["sql_vm_steps"] <= int(metrics[4]["sql_vm_steps"] * 1.15) + 600, metrics
        assert metrics[big]["file_opens"] <= metrics[4]["file_opens"] + 4, metrics
        assert metrics[big]["python_calls"] <= int(metrics[4]["python_calls"] * 1.15) + 500, metrics
        assert metrics[big]["canonical_encodes"] <= metrics[4]["canonical_encodes"] + 4, metrics
        assert metrics[big]["canonical_digests"] <= metrics[4]["canonical_digests"] + 4, metrics
        assert metrics[big]["verdict_json_bytes"] <= metrics[4]["verdict_json_bytes"] + 4, metrics
        assert metrics[big]["verdict_json_bytes"] <= 320, metrics


def test_shared_unchanged_snapshot_source_attachment_is_o1_across_4_40_400(
    tmp_path: Path,
) -> None:
    """Attaching a citation to an unchanged SnapshotSourceSpec skips source-wide drift scans."""

    payload = ("\n".join(f"snapshot anchor {i:04d} payload" for i in range(410)) + "\n").encode(
        "utf-8"
    )
    source_id = "snap.shared"
    metrics: dict[int, dict[str, int]] = {}
    now = datetime.now(UTC) + timedelta(minutes=1)
    for n in (4, 40, 400):
        with _isolated_state(tmp_path / f"snap_{n}") as state:
            inst_id = f"inst_snap_scale_{n}"
            instance, _ws = _init_world(tmp_path / f"snap_{n}", inst_id=inst_id, include_snap=True)
            claim_id = _seed_many_shared_snapshot_attachments(
                instance,
                source_id=source_id,
                payload=payload,
                target_citations=n,
            )
            _drain_next_queue(instance, inst_id=inst_id, now=now)

            _s, ev_new = _stage_snapshot_span(
                instance,
                source_id=source_id,
                payload=payload,
                anchor="snapshot anchor 0405 payload",
            )
            out = service_playbill_write(
                instance,
                request=WriteRequest.model_validate(
                    {
                        "because": f"Attach +1 unchanged snapshot citation at N={n}",
                        "changes": [
                            {
                                "op": "set",
                                "subject": _WI1,
                                "field": "snap_metric",
                                "value": "steady",
                                "evidence": ev_new,
                            }
                        ],
                        "accept": "if_allowed",
                        "surface": "sdk",
                        "full_ids": True,
                    }
                ),
                caller=_caller(),
            )
            assert out.status == "accepted", out

            metrics[n] = _measure_full_queue_drain(
                instance,
                state=state,
                inst_id=inst_id,
                claim_id=claim_id,
                now=now,
                cold_capture_cache=True,
            )
            served_clean = _assert_facts_and_oracle_parity(instance, at=now)
            assert not any(item.reason == "citation_drifted" for item in served_clean.items)

            # On n=40, also verify replacing the SnapshotSourceSpec STILL detects drift!
            if n == 40:
                updated_payload = payload.replace(
                    b"snapshot anchor 0405 payload", b"snapshot anchor 0405 DRIFTED"
                )
                src_v2, ev_v2 = _stage_snapshot(
                    instance,
                    source_id=source_id,
                    payload=updated_payload,
                    replace=True,
                )
                upd = service_playbill_write(
                    instance,
                    request=WriteRequest.model_validate(
                        {
                            "because": "Replace shared snapshot source to trigger drift",
                            "sources": [src_v2],
                            "changes": [
                                {
                                    "op": "set",
                                    "subject": f"{KIND}/wi-2",
                                    "field": "status",
                                    "value": "done",
                                    "evidence": ev_v2,
                                }
                            ],
                            "accept": "if_allowed",
                            "surface": "sdk",
                        }
                    ),
                    caller=_caller(),
                )
                assert upd.status == "accepted", upd
                t_drift = now + timedelta(seconds=2)
                _drain_next_queue(instance, inst_id=inst_id, now=t_drift)
                served_drift = _assert_facts_and_oracle_parity(instance, at=t_drift)
                assert any(item.reason == "citation_drifted" for item in served_drift.items)

    for n in (4, 40, 400):
        assert metrics[n]["snap_source_scans"] == 0, (n, metrics[n])
        # 2 EvidencePart checks (envelope + CAS body for the 1 new Capture) + 1 cold FactsPart read.
        assert metrics[n]["cas_body_reads"] == 3, (n, metrics[n])
        assert metrics[n]["mvcc_ce_scans"] == 0, (n, metrics[n])
        assert metrics[n]["verdict_json_bytes"] <= 320, (n, metrics[n])

    for big in (40, 400):
        assert metrics[big]["sql_statements"] <= metrics[4]["sql_statements"] + 15, metrics
        assert metrics[big]["sql_vm_steps"] <= int(metrics[4]["sql_vm_steps"] * 1.15) + 600, metrics
        assert metrics[big]["file_opens"] <= metrics[4]["file_opens"] + 4, metrics
        assert metrics[big]["python_calls"] <= int(metrics[4]["python_calls"] * 1.15) + 500, metrics
        assert metrics[big]["canonical_encodes"] <= metrics[4]["canonical_encodes"] + 4, metrics
        assert metrics[big]["canonical_digests"] <= metrics[4]["canonical_digests"] + 4, metrics
        assert metrics[big]["verdict_json_bytes"] <= metrics[4]["verdict_json_bytes"] + 4, metrics


def test_claim_citation_commitments_reuses_capture_metadata_and_preps_repair_args_once(
    tmp_path: Path,
) -> None:
    """Repair arguments are computed once per Claim and Capture envelopes are reused."""

    with _isolated_state(tmp_path) as state:
        instance, ws = _init_world(tmp_path, inst_id="inst_helper_reuse")
        claim_id = _seed_many_distinct_attachments(instance, ws, target_citations=40)
        head = instance.accepted_coordinate()
        raw = instance.blob_at(head.git_oid, claim_path(claim_id))
        assert raw is not None
        claim = parse_claim(raw, path=claim_path(claim_id))

        set_arg_calls = 0
        orig_set_args = next_module._claim_set_arguments

        def counted_set_args(*args: Any, **kwargs: Any) -> Any:
            nonlocal set_arg_calls
            set_arg_calls += 1
            return orig_set_args(*args, **kwargs)

        capture_metadata._ENVELOPES.clear()
        store = instance.body_store()
        with patch.object(next_module, "_claim_set_arguments", counted_set_args):
            first_cits, first_unavail = claim_citation_commitments(
                instance, claim=claim, coordinate=head, store=store, claim_types={}
            )
        assert len(first_cits) == 40
        assert first_unavail == ()
        assert set_arg_calls == 1

        # Second call reuses immutable Capture metadata from capture_envelope cache.
        with counting(state) as window:
            second_cits, second_unavail = claim_citation_commitments(
                instance, claim=claim, coordinate=head, store=store, claim_types={}
            )
        assert second_cits == first_cits
        assert second_unavail == ()
        assert window.counts["cas_body_reads"] == 0


def test_attachment_retirement_middle_rebind_and_final_parity(tmp_path: Path) -> None:
    """Retiring middle, rebinding, or retiring all attachments stays exact with oracle."""

    with _isolated_state(tmp_path) as state:
        inst_id = "inst_retire"
        instance, ws = _init_world(tmp_path, inst_id=inst_id)
        claim_id = _seed_many_distinct_attachments(instance, ws, target_citations=12)
        # Capture the older attachment paths BEFORE adding the newest anchor so
        # retirement deterministically targets an older attachment (never relying
        # on hash-ordered attachment paths).
        with instance.bind_accepted_projection(instance.accepted_coordinate()) as proj:
            older_att_paths = [
                str(r[0])
                for r in proj.typed.connection.execute(
                    "SELECT path FROM claim_evidence WHERE claim_identity=? AND lifecycle='live' "
                    "ORDER BY path",
                    (f"Claim:{claim_id}",),
                ).fetchall()
            ]
        assert len(older_att_paths) == 11

        # Add one more citation later so its observed_at is the active lower_us;
        # earlier attachments do not sit on lower_us and retire via O(1) patch.
        _write_file_evidence(
            instance,
            ws,
            subject=_WI1,
            field="accum_metric",
            value="steady",
            line_text="newest anchor observation",
            because="Add newest attachment",
        )
        now = datetime.now(UTC) + timedelta(minutes=2)
        _drain_next_queue(instance, inst_id=inst_id, now=now)
        _assert_facts_and_oracle_parity(instance, at=now)

        # Deterministically retire a known older attachment (never the newest anchor).
        middle_path = older_att_paths[0]
        _retire_attachments(
            instance,
            (middle_path,),
            timestamp=(now + timedelta(seconds=1)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        )
        t1 = now + timedelta(seconds=2)
        with counting(state) as window:
            _drain_next_queue(instance, inst_id=inst_id, now=t1)
        # 1 deleted citation row (+7 SQLite trigger sub-statements = 8 runs), 0 rewrites.
        assert _statement_runs(window, "DELETE FROM citation_commitments") == 8
        assert _statement_runs(window, "INSERT INTO citation_commitments") == 0
        assert _statement_runs(window, "FROM claim_evidence") == 0
        assert window.counts["cas_body_reads"] == 0
        _assert_facts_and_oracle_parity(instance, at=t1)

        # Rebind another known older live attached citation through the public rebind verb.
        target_att = parse_claim_evidence(
            instance.blob_at(instance.accepted_coordinate().git_oid, older_att_paths[1]) or b"",
            path=older_att_paths[1],
        )
        target_cit_id = target_att.backing.citations[0].citation_id
        (ws / "reports.md").write_text("# Reports\n\nrebound citation line\n", encoding="utf-8")
        rebound_ev = observe_evidence(
            FileEvidence.parse("reports.md#rebound citation line"), workspace=ws
        )
        assert rebound_ev is not None
        rebound = service_playbill_write(
            instance,
            request=WriteRequest.model_validate(
                {
                    "changes": [
                        {
                            "op": "rebind",
                            "target": claim_id,
                            "citation": target_cit_id,
                            "evidence": rebound_ev.model_dump(mode="json"),
                        }
                    ],
                    "because": "Rebind one attached citation",
                    "accept": "if_allowed",
                    "surface": "sdk",
                }
            ),
            caller=_caller(),
        )
        assert rebound.status == "accepted", rebound
        t2 = now + timedelta(seconds=4)
        _catch_up_facts(instance, inst_id=inst_id, now=t2)
        _assert_facts_and_oracle_parity(instance, at=t2)

        # Retire ALL remaining live attachments (including the final attachment).
        head2 = instance.accepted_coordinate()
        with instance.bind_accepted_projection(head2) as proj:
            remaining = tuple(
                str(r[0])
                for r in proj.typed.connection.execute(
                    "SELECT path FROM claim_evidence WHERE claim_identity=? AND lifecycle='live' "
                    "ORDER BY path",
                    (f"Claim:{claim_id}",),
                ).fetchall()
            )
        assert remaining
        _retire_attachments(
            instance,
            remaining,
            timestamp=(t2 + timedelta(seconds=1)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        )
        t3 = t2 + timedelta(seconds=2)
        _catch_up_facts(instance, inst_id=inst_id, now=t3)
        stored = facts.stored_tables(instance)
        assert stored is not None
        # Only the original inline citation remains for this Claim.
        claim_cits = [r for r in stored["citation_commitments"] if r[0] == f"Claim:{claim_id}"]
        assert len(claim_cits) == 1
        _assert_facts_and_oracle_parity(instance, at=t3)


def test_claim_revision_replace_and_retirement_clear_superseded_attachments(tmp_path: Path) -> None:
    """Replace A -> B -> A clears superseded attachments; retiring Claim clears all citations."""

    with _isolated_state(tmp_path):
        inst_id = "inst_replace_retire"
        instance, ws = _init_world(tmp_path, inst_id=inst_id, include_replace=True)
        now = datetime.now(UTC) + timedelta(minutes=1)

        out_a1 = _write_file_evidence(
            instance,
            ws,
            subject=_WI1,
            field="replace_metric",
            value="alpha",
            line_text="alpha evidence one",
            because="Set alpha first",
        )
        claim_id = out_a1.changes[0].claim
        assert claim_id is not None
        _write_file_evidence(
            instance,
            ws,
            subject=_WI1,
            field="replace_metric",
            value="alpha",
            line_text="alpha evidence two",
            because="Attach second alpha evidence",
        )
        _catch_up_facts(instance, inst_id=inst_id, now=now)
        stored_a = facts.stored_tables(instance)
        assert stored_a is not None
        assert (
            len([r for r in stored_a["citation_commitments"] if r[0] == f"Claim:{claim_id}"]) == 2
        )
        _assert_facts_and_oracle_parity(instance, at=now)

        # Revise alpha -> beta under replace: supersedes prior alpha attachments.
        _write_file_evidence(
            instance,
            ws,
            subject=_WI1,
            field="replace_metric",
            value="beta",
            line_text="beta evidence one",
            because="Revise alpha -> beta",
        )
        t1 = now + timedelta(seconds=2)
        _catch_up_facts(instance, inst_id=inst_id, now=t1)
        stored_b = facts.stored_tables(instance)
        assert stored_b is not None
        assert (
            len([r for r in stored_b["citation_commitments"] if r[0] == f"Claim:{claim_id}"]) == 1
        )
        _assert_facts_and_oracle_parity(instance, at=t1)

        # Revise beta -> alpha: must NEVER resurrect superseded alpha attachments.
        _write_file_evidence(
            instance,
            ws,
            subject=_WI1,
            field="replace_metric",
            value="alpha",
            line_text="alpha evidence three",
            because="Revise beta -> alpha",
        )
        t2 = now + timedelta(seconds=4)
        _catch_up_facts(instance, inst_id=inst_id, now=t2)
        stored_a2 = facts.stored_tables(instance)
        assert stored_a2 is not None
        assert (
            len([r for r in stored_a2["citation_commitments"] if r[0] == f"Claim:{claim_id}"]) == 1
        )
        _assert_facts_and_oracle_parity(instance, at=t2)

        # Retire the Claim itself: all citation commitments and unavailable rows clear.
        retired = service_playbill_write(
            instance,
            request=WriteRequest.model_validate(
                {
                    "changes": [{"op": "retire", "target": claim_id, "reason": "was-rescinded"}],
                    "because": "Retire Claim completely",
                    "accept": "if_allowed",
                    "surface": "sdk",
                }
            ),
            caller=_caller(),
        )
        assert retired.status == "accepted", retired
        t3 = now + timedelta(seconds=6)
        _catch_up_facts(instance, inst_id=inst_id, now=t3)
        stored_ret = facts.stored_tables(instance)
        assert stored_ret is not None
        assert [r for r in stored_ret["citation_commitments"] if r[0] == f"Claim:{claim_id}"] == []
        assert [r for r in stored_ret["citation_unavailable"] if r[0] == f"Claim:{claim_id}"] == []
        _assert_facts_and_oracle_parity(instance, at=t3)


def test_evidence_unavailability_and_recovery_parity(tmp_path: Path) -> None:
    """Erase, in-place corruption sweep, pre-catchup missing body, and recovery match oracle."""

    with _isolated_state(tmp_path):
        inst_id = "inst_unavail"
        instance, ws = _init_world(tmp_path, inst_id=inst_id)
        claim_id = _seed_many_distinct_attachments(instance, ws, target_citations=6)
        now = datetime.now(UTC) + timedelta(minutes=1)
        _drain_next_queue(instance, inst_id=inst_id, now=now)
        _assert_facts_and_oracle_parity(instance, at=now)

        head = instance.accepted_coordinate()
        with instance.bind_accepted_projection(head) as proj:
            att_rows = proj.typed.connection.execute(
                "SELECT path FROM claim_evidence WHERE claim_identity=? AND lifecycle='live' "
                "ORDER BY path",
                (f"Claim:{claim_id}",),
            ).fetchall()
        att0 = parse_claim_evidence(
            instance.blob_at(head.git_oid, str(att_rows[0][0])) or b"",
            path=str(att_rows[0][0]),
        )
        att1 = parse_claim_evidence(
            instance.blob_at(head.git_oid, str(att_rows[1][0])) or b"",
            path=str(att_rows[1][0]),
        )
        cap0 = att0.backing.citations[0].capture_digest
        cit0 = att0.backing.citations[0].citation_id
        cap1 = att1.backing.citations[0].capture_digest
        cit1 = att1.backing.citations[0].citation_id

        store = instance.body_store()
        env0_bytes = store.read(cap0, access=_READ)
        env0 = parse_capture_envelope(env0_bytes)
        env1_bytes = store.read(cap1, access=_READ)
        env1 = parse_capture_envelope(env1_bytes)

        # Case A: Erase cap0 via CAS erase (landing-log damage record).
        store.erase(cap0)
        t1 = now + timedelta(seconds=5)
        _catch_up_facts(instance, inst_id=inst_id, now=t1)
        stored = facts.stored_tables(instance)
        assert stored is not None
        assert {(r[1], r[2]) for r in stored["citation_unavailable"]} == {(cit0, cap0)}
        assert len([r for r in stored["citation_commitments"] if r[0] == f"Claim:{claim_id}"]) == 5
        obs0 = NextWorkspaceObservation(
            drift_observations=(
                NextDriftObservation(
                    citation_id=cit0,
                    expected_commitment_digest=env0.commitment.digest,
                    observed_commitment_digest=env0.commitment.digest,
                ),
            )
        )
        served_unavail = _assert_facts_and_oracle_parity(
            instance, at=t1, workspace_observation=obs0
        )
        assert any(
            item.reason == "evidence_unavailable" and item.subject_identity == f"Capture:{cap0}"
            for item in served_unavail.items
        )

        # Case B: Restore cap0 -> clears unavailability and restores commitment.
        store.store(env0_bytes)
        t2 = t1 + timedelta(seconds=5)
        _catch_up_facts(instance, inst_id=inst_id, now=t2)
        stored_rec = facts.stored_tables(instance)
        assert stored_rec is not None
        assert stored_rec["citation_unavailable"] == []
        assert (
            len([r for r in stored_rec["citation_commitments"] if r[0] == f"Claim:{claim_id}"]) == 6
        )
        served_rec = _assert_facts_and_oracle_parity(instance, at=t2, workspace_observation=obs0)
        assert not any(item.reason == "evidence_unavailable" for item in served_rec.items)

        # Case C: Corrupt cap1 envelope in place + trigger evidence sweep -> marks unavailable.
        _rewrite_in_place(store._path(cap1), keep_mtime=True)
        t3 = now + timedelta(days=1)
        assert any(
            event.action == facts.EVIDENCE_SWEEP
            for event in fire_internal_triggers(instance, now=t3)
        )
        _drain_next_queue(instance, inst_id=inst_id, now=t3)
        obs1 = NextWorkspaceObservation(
            drift_observations=(
                NextDriftObservation(
                    citation_id=cit1,
                    expected_commitment_digest=env1.commitment.digest,
                    observed_commitment_digest=env1.commitment.digest,
                ),
            )
        )
        served_corrupt = _assert_facts_and_oracle_parity(
            instance, at=t3, workspace_observation=obs1
        )
        assert any(
            item.reason == "evidence_unavailable" and item.subject_identity == f"Capture:{cap1}"
            for item in served_corrupt.items
        )

        # Recover cap1 bytes and run sweep -> clears unavailability.
        store._path(cap1).chmod(0o600)
        store._path(cap1).write_bytes(env1_bytes)
        t4 = now + timedelta(days=2)
        assert any(
            event.action == facts.EVIDENCE_SWEEP
            for event in fire_internal_triggers(instance, now=t4)
        )
        _drain_next_queue(instance, inst_id=inst_id, now=t4)
        served_clean = _assert_facts_and_oracle_parity(instance, at=t4, workspace_observation=obs1)
        assert not any(item.reason == "evidence_unavailable" for item in served_clean.items)

        # Case D: Attach a NEW citation, then erase its envelope BEFORE worker catch-up.
        _write_file_evidence(
            instance,
            ws,
            subject=_WI1,
            field="accum_metric",
            value="steady",
            line_text="attached then immediately missing",
            because="Attach citation whose envelope disappears before catch-up",
        )
        head_new = instance.accepted_coordinate()
        with instance.bind_accepted_projection(head_new) as proj:
            new_paths = {
                str(r[0])
                for r in proj.typed.connection.execute(
                    "SELECT path FROM claim_evidence WHERE claim_identity=? AND lifecycle='live'",
                    (f"Claim:{claim_id}",),
                ).fetchall()
            } - {str(r[0]) for r in att_rows}
        (new_att_path,) = tuple(new_paths)
        new_att = parse_claim_evidence(
            instance.blob_at(head_new.git_oid, new_att_path) or b"", path=new_att_path
        )
        new_cit_id = new_att.backing.citations[0].citation_id
        new_cap = new_att.backing.citations[0].capture_digest
        new_env_bytes = store.read(new_cap, access=_READ)
        new_env = parse_capture_envelope(new_env_bytes)
        store.erase(new_cap)

        t5 = t4 + timedelta(seconds=5)
        _catch_up_facts(instance, inst_id=inst_id, now=t5)
        stored_new_unavail = facts.stored_tables(instance)
        assert stored_new_unavail is not None
        assert {(r[1], r[2]) for r in stored_new_unavail["citation_unavailable"]} == {
            (new_cit_id, new_cap)
        }
        obs_new = NextWorkspaceObservation(
            drift_observations=(
                NextDriftObservation(
                    citation_id=new_cit_id,
                    expected_commitment_digest=new_env.commitment.digest,
                    observed_commitment_digest=new_env.commitment.digest,
                ),
            )
        )
        served_new = _assert_facts_and_oracle_parity(instance, at=t5, workspace_observation=obs_new)
        assert any(
            item.reason == "evidence_unavailable" and item.subject_identity == f"Capture:{new_cap}"
            for item in served_new.items
        )


def test_source_drift_workspace_and_snapshot_after_incremental_attachment(tmp_path: Path) -> None:
    """Both workspace-file drift and governed snapshot drift work after incremental attach."""

    with _isolated_state(tmp_path):
        inst_id = "inst_drift"
        instance, ws = _init_world(tmp_path, inst_id=inst_id)
        claim_id = _seed_many_distinct_attachments(instance, ws, target_citations=5)
        now = datetime.now(UTC) + timedelta(minutes=1)
        _catch_up_facts(instance, inst_id=inst_id, now=now)

        # 1. Incremental workspace-file attachment -> observe drift on that citation.
        _write_file_evidence(
            instance,
            ws,
            subject=_WI1,
            field="accum_metric",
            value="steady",
            line_text="workspace drift target line",
            because="Attach workspace citation for drift test",
        )
        t1 = now + timedelta(seconds=2)
        _catch_up_facts(instance, inst_id=inst_id, now=t1)
        head1 = instance.accepted_coordinate()
        with instance.bind_accepted_projection(head1) as proj:
            use_rows = proj.typed.connection.execute(
                "SELECT use_key, capture_digest FROM citation_uses "
                "WHERE owner_kind='Claim' AND owner_key=?",
                (f"Claim:{claim_id}",),
            ).fetchall()
        store = instance.body_store()
        drifted_cit_id: str | None = None
        expected_digest: str | None = None
        for cit_id, cap_d in use_rows:
            env = parse_capture_envelope(store.read(str(cap_d), access=_READ))
            body = store.read(env.commitment.digest, access=_READ)
            if b"workspace drift target line" in body:
                drifted_cit_id = str(cit_id)
                expected_digest = env.commitment.digest
                break
        assert drifted_cit_id is not None and expected_digest is not None

        obs_drift = NextWorkspaceObservation(
            drift_observations=(
                NextDriftObservation(
                    citation_id=drifted_cit_id,
                    expected_commitment_digest=expected_digest,
                    observed_commitment_digest="sha256:" + "f" * 64,
                ),
            )
        )
        served_ws_drift = _assert_facts_and_oracle_parity(
            instance, at=t1, workspace_observation=obs_drift
        )
        assert any(
            item.reason == "citation_drifted" and drifted_cit_id in item.related_identities
            for item in served_ws_drift.items
        )

        # 2. Incremental governed SnapshotSourceSpec attachment -> update source -> snapshot drift.
        src_v1, ev_v1 = _stage_snapshot(
            instance, source_id="snap.metric", payload=b"snapshot metric payload v1\n"
        )
        attach_snap = service_playbill_write(
            instance,
            request=WriteRequest.model_validate(
                {
                    "because": "Attach governed snapshot citation incrementally",
                    "sources": [src_v1],
                    "changes": [
                        {
                            "op": "set",
                            "subject": _WI1,
                            "field": "accum_metric",
                            "value": "steady",
                            "evidence": ev_v1,
                        }
                    ],
                    "accept": "if_allowed",
                    "surface": "sdk",
                }
            ),
            caller=_caller(),
        )
        assert attach_snap.status == "accepted", attach_snap
        t2 = t1 + timedelta(seconds=2)
        _catch_up_facts(instance, inst_id=inst_id, now=t2)
        served_snap_clean = _assert_facts_and_oracle_parity(instance, at=t2)
        assert not any(item.reason == "citation_drifted" for item in served_snap_clean.items)

        # Update the governed snapshot source on another Claim so snap.metric drifts.
        src_v2, ev_v2 = _stage_snapshot(
            instance,
            source_id="snap.metric",
            payload=b"snapshot metric payload v2 (drifted)\n",
            replace=True,
        )
        update_snap = service_playbill_write(
            instance,
            request=WriteRequest.model_validate(
                {
                    "because": "Update governed snapshot source to trigger drift",
                    "sources": [src_v2],
                    "changes": [
                        {
                            "op": "set",
                            "subject": f"{KIND}/wi-2",
                            "field": "status",
                            "value": "done",
                            "evidence": ev_v2,
                        }
                    ],
                    "accept": "if_allowed",
                    "surface": "sdk",
                }
            ),
            caller=_caller(),
        )
        assert update_snap.status == "accepted", update_snap
        t3 = t2 + timedelta(seconds=2)
        _catch_up_facts(instance, inst_id=inst_id, now=t3)
        served_snap_drift = _assert_facts_and_oracle_parity(instance, at=t3)
        assert any(item.reason == "citation_drifted" for item in served_snap_drift.items)


def test_freshness_expiration_and_next_expire_deadline_add_and_retire(tmp_path: Path) -> None:
    """next.expire deadline stays exact when earliest-expiring citation is added or retired."""

    with _isolated_state(tmp_path):
        inst_id = "inst_fresh_deadline"
        # stale_after = 40s -> lead is clamped to 1/4 horizon = 10s, so lead starts at obs + 30s.
        instance, ws = _init_world(tmp_path, inst_id=inst_id, stale_after_seconds=40)
        t_base = datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)

        # Create _WI1 at t_base (lead starts at base_obs + 30s).
        with patch("cruxible_core.service.authoring.write_verbs.utc_now", return_value=t_base):
            base_out = _write_file_evidence(
                instance,
                ws,
                subject=_WI1,
                field="accum_metric",
                value="steady",
                line_text="base capture line",
                because="Create base Claim at t_base",
            )
        claim_id = base_out.changes[0].claim
        assert claim_id is not None
        base_raw = instance.blob_at(instance.accepted_coordinate().git_oid, claim_path(claim_id))
        assert base_raw is not None
        base_claim = parse_claim(base_raw, path=claim_path(claim_id))
        base_obs = parse_capture_envelope(
            instance.body_store().read(base_claim.backing.capture_digests[0], access=_READ)
        ).observed_at

        eval_at = base_obs + timedelta(seconds=10)
        _catch_up_facts(instance, inst_id=inst_id, now=eval_at)
        assert _deadline(instance) == base_obs + timedelta(seconds=30)
        _assert_facts_and_oracle_parity(instance, at=eval_at)

        # 1. Attach a LATER-expiring citation (obs = base_obs + 6s) -> deadline stays at base + 30s.
        with patch(
            "cruxible_core.service.authoring.write_verbs.utc_now",
            return_value=base_obs + timedelta(seconds=6),
        ):
            _write_file_evidence(
                instance,
                ws,
                subject=_WI1,
                field="accum_metric",
                value="steady",
                line_text="later capture line",
                because="Attach later-expiring citation",
            )
        _catch_up_facts(instance, inst_id=inst_id, now=eval_at)
        assert _deadline(instance) == base_obs + timedelta(seconds=30)
        _assert_facts_and_oracle_parity(instance, at=eval_at)

        with instance.bind_accepted_projection(instance.accepted_coordinate()) as proj:
            prior_att_paths = {
                str(r[0])
                for r in proj.typed.connection.execute(
                    "SELECT path FROM claim_evidence WHERE claim_identity=? AND lifecycle='live'",
                    (f"Claim:{claim_id}",),
                ).fetchall()
            }

        # 2. Attach an EARLIER-expiring citation directly onto _WI1 (obs = base_obs - 6s)
        #    -> deadline MUST tighten earlier to early_obs + 30s!
        early_obs = base_obs - timedelta(seconds=6)
        with patch("cruxible_core.service.authoring.write_verbs.utc_now", return_value=early_obs):
            _write_file_evidence(
                instance,
                ws,
                subject=_WI1,
                field="accum_metric",
                value="steady",
                line_text="early capture line",
                because="Attach earlier-expiring citation",
            )
        with instance.bind_accepted_projection(instance.accepted_coordinate()) as proj:
            new_att_paths = {
                str(r[0])
                for r in proj.typed.connection.execute(
                    "SELECT path FROM claim_evidence WHERE claim_identity=? AND lifecycle='live'",
                    (f"Claim:{claim_id}",),
                ).fetchall()
            } - prior_att_paths
        (early_att_path,) = tuple(new_att_paths)

        _catch_up_facts(instance, inst_id=inst_id, now=eval_at)
        assert _deadline(instance) == early_obs + timedelta(seconds=30)
        _assert_facts_and_oracle_parity(instance, at=eval_at)

        # 3. Retire that earliest-expiring citation -> deadline moves back to exact base_obs + 30s!
        _retire_attachments(
            instance,
            (early_att_path,),
            timestamp=eval_at.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        )
        _catch_up_facts(instance, inst_id=inst_id, now=eval_at)
        assert _deadline(instance) == base_obs + timedelta(seconds=30)
        _assert_facts_and_oracle_parity(instance, at=eval_at)

        # 4. Advance past all citations' expiry (base_obs + 60s), fire next.expire, catch up
        #    -> transitions to stale_evidence with exact oracle parity!
        after_all_expired = base_obs + timedelta(seconds=60)
        fire_internal_triggers(instance, now=after_all_expired)
        _catch_up_facts(instance, inst_id=inst_id, now=after_all_expired)
        while (due := _deadline(instance)) is not None and due <= after_all_expired:
            fire_internal_triggers(instance, now=after_all_expired)
            _catch_up_facts(instance, inst_id=inst_id, now=after_all_expired)
        served_stale = _assert_facts_and_oracle_parity(instance, at=after_all_expired)
        assert any(item.reason == "claim_stale_evidence" for item in served_stale.items)


def test_shared_content_reobservation_before_attachment_add_preserves_exact_upper_bound(
    tmp_path: Path,
) -> None:
    """Finding #2 Scenario 1: shared re-obs t=20, new attach t=21, eval t=22 -> upper=40."""

    with _isolated_state(tmp_path):
        inst_id = "inst_reobs_sc1"
        instance, ws = _init_world(tmp_path, inst_id=inst_id, stale_after_seconds=40)
        t0 = datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)

        with patch("cruxible_core.service.authoring.write_verbs.utc_now", return_value=t0):
            base_out = _write_file_evidence(
                instance,
                ws,
                subject=_WI1,
                field="accum_metric",
                value="steady",
                line_text="shared reobs scenario 1 base",
                because="Create base Claim at t=0",
            )
        claim_id = base_out.changes[0].claim
        assert claim_id is not None
        base_raw = instance.blob_at(instance.accepted_coordinate().git_oid, claim_path(claim_id))
        assert base_raw is not None
        base_claim = parse_claim(base_raw, path=claim_path(claim_id))
        base_cap = base_claim.backing.capture_digests[0]
        base_obs = parse_capture_envelope(
            instance.body_store().read(base_cap, access=_READ)
        ).observed_at

        _drain_next_queue(instance, inst_id=inst_id, now=base_obs)
        assert _deadline(instance) == base_obs + timedelta(seconds=30)

        # Record a shared content re-observation at t=20s (does not immediately touch
        # supported-and-current Claims, which omit observed:* subscriptions).
        t20 = base_obs + timedelta(seconds=20)
        (reobs_key,) = cited_content_keys(
            instance, coordinate=instance.accepted_coordinate(), capture_digests=(base_cap,)
        )
        assert reobs_key.observed_content_digest is not None
        instance.recording_clock = lambda: t20
        reobs_store = ClaimReobservationStore(instance)
        seq = reobs_store.observe(
            [
                ObservedContent(
                    reobs_key.contract_digest, reobs_key.observed_content_digest, base_cap
                )
            ],
            earliest=t20,
            latest=t20,
            run_id="RUN-sc1",
            node_id="fetch",
            actor_id="operator",
        )
        assert seq is not None

        # Attach a new Capture observed at t=21s and evaluate at t=22s.
        t21 = base_obs + timedelta(seconds=21)
        t22 = base_obs + timedelta(seconds=22)
        with patch("cruxible_core.service.authoring.write_verbs.utc_now", return_value=t21):
            _write_file_evidence(
                instance,
                ws,
                subject=_WI1,
                field="accum_metric",
                value="steady",
                line_text="shared reobs scenario 1 added",
                because="Attach new citation at t=21",
            )
        _drain_next_queue(instance, inst_id=inst_id, now=t22)

        stored = facts.stored_tables(instance)
        assert stored is not None
        ui = facts._FACT_COLUMNS.index("upper_us")
        (claim_row,) = [r for r in stored["claim_facts"] if r[0] == f"Claim:{claim_id}"]
        assert claim_row[ui] == utc_microseconds(base_obs + timedelta(seconds=40))
        assert _deadline(instance) == base_obs + timedelta(seconds=40)
        _assert_facts_and_oracle_parity(instance, at=t22)


def test_shared_content_reobservation_after_lead_start_before_older_attachment_add(
    tmp_path: Path,
) -> None:
    """Finding #2 Scenario 2: eval t=31, re-obs t=32, older attach t=-4, eval t=34."""

    with _isolated_state(tmp_path):
        inst_id = "inst_reobs_sc2"
        instance, ws = _init_world(tmp_path, inst_id=inst_id, stale_after_seconds=40)
        t0 = datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)

        with patch("cruxible_core.service.authoring.write_verbs.utc_now", return_value=t0):
            base_out = _write_file_evidence(
                instance,
                ws,
                subject=_WI1,
                field="accum_metric",
                value="steady",
                line_text="shared reobs scenario 2 base",
                because="Create base Claim at t=0",
            )
        claim_id = base_out.changes[0].claim
        assert claim_id is not None
        base_raw = instance.blob_at(instance.accepted_coordinate().git_oid, claim_path(claim_id))
        assert base_raw is not None
        base_claim = parse_claim(base_raw, path=claim_path(claim_id))
        base_cap = base_claim.backing.capture_digests[0]
        base_obs = parse_capture_envelope(
            instance.body_store().read(base_cap, access=_READ)
        ).observed_at

        # Evaluate at t=31s (past lead_start=30s -> emitting evidence_expiring).
        t31 = base_obs + timedelta(seconds=31)
        _drain_next_queue(instance, inst_id=inst_id, now=t31)
        served_t31 = _assert_facts_and_oracle_parity(instance, at=t31)
        assert any(item.reason == "evidence_expiring" for item in served_t31.items)

        # Shared content re-observation at t=32s refreshes existing Capture to expires_at=t+72s.
        t32 = base_obs + timedelta(seconds=32)
        (reobs_key,) = cited_content_keys(
            instance, coordinate=instance.accepted_coordinate(), capture_digests=(base_cap,)
        )
        assert reobs_key.observed_content_digest is not None
        instance.recording_clock = lambda: t32
        reobs_store = ClaimReobservationStore(instance)
        seq = reobs_store.observe(
            [
                ObservedContent(
                    reobs_key.contract_digest, reobs_key.observed_content_digest, base_cap
                )
            ],
            earliest=t32,
            latest=t32,
            run_id="RUN-sc2",
            node_id="fetch",
            actor_id="operator",
        )
        assert seq is not None

        # Attach an older Capture observed at t=-4s (expires_at=t+36s) before evaluating at t=34s.
        t_minus4 = base_obs - timedelta(seconds=4)
        t34 = base_obs + timedelta(seconds=34)
        with patch("cruxible_core.service.authoring.write_verbs.utc_now", return_value=t_minus4):
            _write_file_evidence(
                instance,
                ws,
                subject=_WI1,
                field="accum_metric",
                value="steady",
                line_text="shared reobs scenario 2 older attachment",
                because="Attach older citation at t=-4",
            )
        _drain_next_queue(instance, inst_id=inst_id, now=t34)

        stored = facts.stored_tables(instance)
        assert stored is not None
        fresh_expiries = sorted(
            r[3] for r in stored["claim_freshness"] if r[0] == f"Claim:{claim_id}"
        )
        assert fresh_expiries == [
            utc_microseconds(base_obs + timedelta(seconds=36)),
            utc_microseconds(base_obs + timedelta(seconds=72)),
        ]
        served_t34 = _assert_facts_and_oracle_parity(instance, at=t34)
        assert not any(item.reason == "evidence_expiring" for item in served_t34.items)


def test_moving_clock_with_unrelated_shared_reobservation_is_o1_across_4_40_400(
    tmp_path: Path,
) -> None:
    """R2 Finding #1: moving clock (t=10 -> t=11) + unrelated shared re-obs stays O(1)."""

    metrics: dict[int, dict[str, int]] = {}
    t_seed = datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)
    t5 = t_seed + timedelta(seconds=5)
    t10 = t_seed + timedelta(seconds=10)
    t11 = t_seed + timedelta(seconds=11)
    for n in (4, 40, 400):
        with _isolated_state(tmp_path / f"clk_{n}") as state:
            inst_id = f"inst_clk_{n}"
            instance, ws = _init_world(
                tmp_path / f"clk_{n}", inst_id=inst_id, stale_after_seconds=3600
            )
            with patch("cruxible_core.service.authoring.write_verbs.utc_now", return_value=t_seed):
                claim_id = _seed_many_distinct_attachments(instance, ws, target_citations=n)
                # Seed an unrelated Claim + shared content re-observation so
                # ReobservationReader.content_observed() is True across the instance.
                unrelated_out = _write_file_evidence(
                    instance,
                    ws,
                    subject=f"{KIND}/wi-2",
                    field="accum_metric",
                    value="other",
                    line_text="unrelated shared reobs content",
                    because="Seed unrelated Claim for shared re-observation",
                )
            unrelated_cid = unrelated_out.changes[0].claim
            assert unrelated_cid is not None
            unrelated_claim = parse_claim(
                instance.blob_at(instance.accepted_coordinate().git_oid, claim_path(unrelated_cid))
                or b"",
                path=claim_path(unrelated_cid),
            )
            unrelated_cap = unrelated_claim.backing.capture_digests[0]
            (unrelated_key,) = cited_content_keys(
                instance,
                coordinate=instance.accepted_coordinate(),
                capture_digests=(unrelated_cap,),
            )
            assert unrelated_key.observed_content_digest is not None
            instance.recording_clock = lambda: t5
            seq = ClaimReobservationStore(instance).observe(
                [
                    ObservedContent(
                        unrelated_key.contract_digest,
                        unrelated_key.observed_content_digest,
                        unrelated_cap,
                    )
                ],
                earliest=t5,
                latest=t5,
                run_id=f"RUN-unrelated-{n}",
                node_id="fetch",
                actor_id="operator",
            )
            assert seq is not None

            # Initial full catch-up at t=10s writes claim_reobs_sync=(seq, t10).
            _drain_next_queue(instance, inst_id=inst_id, now=t10)

            # Attach ONE new citation and advance the evaluation clock from t=10 to t=11.
            with patch("cruxible_core.service.authoring.write_verbs.utc_now", return_value=t11):
                _write_file_evidence(
                    instance,
                    ws,
                    subject=_WI1,
                    field="accum_metric",
                    value="steady",
                    line_text=f"moving clock citation {n:04d}",
                    because=f"Measured +1 moving-clock citation at N={n}",
                )
            metrics[n] = _measure_full_queue_drain(
                instance,
                state=state,
                inst_id=inst_id,
                claim_id=claim_id,
                now=t11,
                cold_capture_cache=True,
            )
            _assert_facts_and_oracle_parity(instance, at=t11)

    for n in (4, 40, 400):
        m = metrics[n]
        # 2 EvidencePart checks (envelope + CAS body for the 1 new Capture) + 1 cold FactsPart read.
        assert m["cas_body_reads"] == 3, (n, m)
        assert m["mvcc_ce_scans"] == 0, (n, m)
        assert m["cit_inserts"] == 7, (n, m)
        assert m["cb_inserts"] == 8, (n, m)
        assert m["verdict_json_bytes"] <= 340, (n, m)
    for big in (40, 400):
        assert metrics[big]["sql_statements"] <= metrics[4]["sql_statements"] + 15, metrics
        assert metrics[big]["sql_vm_steps"] <= int(metrics[4]["sql_vm_steps"] * 1.15) + 600, metrics
        assert metrics[big]["file_opens"] <= metrics[4]["file_opens"] + 4, metrics
        assert metrics[big]["python_calls"] <= int(metrics[4]["python_calls"] * 1.15) + 500, metrics
        assert metrics[big]["canonical_encodes"] <= metrics[4]["canonical_encodes"] + 4, metrics
        assert metrics[big]["canonical_digests"] <= metrics[4]["canonical_digests"] + 4, metrics
        assert metrics[big]["verdict_json_bytes"] <= metrics[4]["verdict_json_bytes"] + 4, metrics


def test_mixed_independent_control_domains_attachment_add_is_o1_across_4_40_400(
    tmp_path: Path,
) -> None:
    """R2 Finding #2: Claim backed by 2 independent domains stays O(1) on +1 add."""

    metrics: dict[int, dict[str, int]] = {}
    now = datetime.now(UTC) + timedelta(minutes=1)
    for n in (4, 40, 400):
        with _isolated_state(tmp_path / f"mixed_{n}") as state:
            inst_id = f"inst_mixed_{n}"
            instance, ws = _init_world(
                tmp_path / f"mixed_{n}", inst_id=inst_id, extra_principals=("auditor",)
            )
            claim_id = _seed_many_distinct_attachments(instance, ws, target_citations=n - 1)
            # Attach one independent-domain citation from principal "auditor" so the
            # Claim has 2 independent control domains in its fmt=2 summary.
            _write_file_evidence(
                instance,
                ws,
                subject=_WI1,
                field="accum_metric",
                value="steady",
                line_text=f"auditor independent domain seed {n:04d}",
                because="Seed second independent control domain",
                actor_id="auditor",
            )
            _drain_next_queue(instance, inst_id=inst_id, now=now)

            stored_before = facts.stored_tables(instance)
            assert stored_before is not None
            vi = facts._FACT_COLUMNS.index("verdict_json")
            (before_row,) = [r for r in stored_before["claim_facts"] if r[0] == f"Claim:{claim_id}"]
            summary_before = json.loads(str(before_row[vi]))
            assert summary_before["sc"] == 2
            assert summary_before["dc"] == {
                "principal.auditor": [1, 1],
                "principal.operator": [n - 1, n - 1],
            }

            # Attach ONE new citation from "operator" (and verify cold cache + O(1) work).
            _write_file_evidence(
                instance,
                ws,
                subject=_WI1,
                field="accum_metric",
                value="steady",
                line_text=f"mixed domain measured add {n:04d}",
                because=f"Measured +1 mixed-domain citation at N={n}",
                actor_id="operator",
            )
            metrics[n] = _measure_full_queue_drain(
                instance,
                state=state,
                inst_id=inst_id,
                claim_id=claim_id,
                now=now,
                cold_capture_cache=True,
            )
            _assert_facts_and_oracle_parity(instance, at=now)

            stored_after = facts.stored_tables(instance)
            assert stored_after is not None
            (after_row,) = [r for r in stored_after["claim_facts"] if r[0] == f"Claim:{claim_id}"]
            summary_after = json.loads(str(after_row[vi]))
            assert summary_after["sc"] == 2
            assert summary_after["dc"] == {
                "principal.auditor": [1, 1],
                "principal.operator": [n, n],
            }

    for n in (4, 40, 400):
        m = metrics[n]
        # 2 EvidencePart checks (envelope + CAS body for the 1 new Capture) + 1 cold FactsPart read.
        assert m["cas_body_reads"] == 3, (n, m)
        assert m["mvcc_ce_scans"] == 0, (n, m)
        assert m["cit_inserts"] == 7, (n, m)
        assert m["cb_inserts"] == 8, (n, m)
        assert m["verdict_json_bytes"] <= 360, (n, m)
    for big in (40, 400):
        assert metrics[big]["sql_statements"] <= metrics[4]["sql_statements"] + 15, metrics
        assert metrics[big]["sql_vm_steps"] <= int(metrics[4]["sql_vm_steps"] * 1.15) + 600, metrics
        assert metrics[big]["file_opens"] <= metrics[4]["file_opens"] + 4, metrics
        assert metrics[big]["python_calls"] <= int(metrics[4]["python_calls"] * 1.15) + 500, metrics
        assert metrics[big]["canonical_encodes"] <= metrics[4]["canonical_encodes"] + 4, metrics
        assert metrics[big]["canonical_digests"] <= metrics[4]["canonical_digests"] + 4, metrics
        assert metrics[big]["verdict_json_bytes"] <= metrics[4]["verdict_json_bytes"] + 4, metrics


def test_non_utc_expiration_hydration_preserves_byte_parity_and_digest(tmp_path: Path) -> None:
    """R2 Finding #3: non-UTC (-05:00) observation hydrates byte-identically vs oracle."""

    with _isolated_state(tmp_path):
        inst_id = "inst_non_utc"
        instance, ws = _init_world(tmp_path, inst_id=inst_id, stale_after_seconds=40)
        t_minus5 = datetime(2026, 12, 10, 7, 0, 0, tzinfo=timezone(timedelta(hours=-5)))
        t_utc = datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)

        # Seed a base Claim via the write verb, then replace its inline Capture with an
        # identical CaptureEnvelope carrying observed_at=07:00:00-05:00 (still valid and
        # direct-admitted) so evidence_expiring serializes non-UTC timestamps.
        with patch("cruxible_core.service.authoring.write_verbs.utc_now", return_value=t_utc):
            base_out = _write_file_evidence(
                instance,
                ws,
                subject=_WI1,
                field="accum_metric",
                value="steady",
                line_text="non-utc capture payload",
                because="Seed base Claim for non-UTC hydration test",
            )
        claim_id = base_out.changes[0].claim
        assert claim_id is not None
        head = instance.accepted_coordinate()
        store = instance.body_store()
        base_claim = parse_claim(
            instance.blob_at(head.git_oid, claim_path(claim_id)) or b"", path=claim_path(claim_id)
        )
        orig_cap = base_claim.backing.capture_digests[0]
        orig_env = parse_capture_envelope(store.read(orig_cap, access=_READ))
        non_utc_env = orig_env.model_copy(update={"observed_at": t_minus5})
        non_utc_cap = store.store(render_capture_envelope(non_utc_env)).digest

        # Drain before attaching att_m5 so the -05:00 Capture lands via Path 1 incremental
        # maintenance (not just cold rebuild), then verify byte-identical hydration against
        # _oracle_only() and rebuilt_tables.
        t_eval = t_utc + timedelta(seconds=35)
        _drain_next_queue(instance, inst_id=inst_id, now=t_eval)
        _assert_facts_and_oracle_parity(instance, at=t_eval)

        # Attach the -05:00 Capture via a live ClaimEvidenceAttachment with matching source
        # mapping (direct-admitted) and also test incremental hydration on evidence_expiring.
        cit_m5 = build_claim_citation(
            base_claim.identity,
            capture_digest=non_utc_cap,
            role="evidence",
            origin="independent",
        )
        base_art_d = claim_artifact_digest(base_claim).tagged
        base_stmt_d = claim_statement_digest(base_claim.statement).tagged
        ev_id = claim_evidence_id(
            base_claim.identity,
            claim_artifact_digest=base_art_d,
            claim_statement_digest=base_stmt_d,
            citations=(cit_m5,),
        )
        att_m5 = ClaimEvidenceAttachment(
            identity=ArtifactIdentity(kind="ClaimEvidence", name=ev_id),
            claim=base_claim.identity,
            claim_artifact_digest=base_art_d,
            claim_statement_digest=base_stmt_d,
            backing=ClaimBacking(
                referent_context=base_claim.backing.referent_context,
                capture_digests=(non_utc_cap,),
                citations=(cit_m5,),
                source_mappings=base_claim.backing.source_mappings,
            ),
            pins=tuple(p for p in base_claim.pins if p.role == "capture-contract"),
        )
        tree = dict(instance.tree_at(head.git_oid))
        tree[claim_evidence_path(ev_id)] = render_claim_evidence(att_m5)
        evaluated = evaluate_proposal_tree(
            base_tree=instance.tree_at(head.git_oid),
            current_tree=instance.tree_at(head.git_oid),
            proposed_tree=tree,
            current=head,
            bodies=store,
            producer_receipt_resolver=instance.capture_verification_context(),
            timestamp="2026-12-10T12:00:01.000000Z",
            rebased=False,
            actor_id="operator",
        )
        assert evaluated.candidate is not None, evaluated.diagnostics
        instance.settle_and_activate(
            base=head,
            candidate_tree=evaluated.tree,
            candidate=evaluated.candidate,
            approvals=(),
            actor_binding=ChangeActorBinding(actor_id="operator"),
            proposal_actor_id="operator",
        )

        # Evaluate at t=12:00:35Z (within 10s expiring lead for both captures):
        # Path 1 incrementally inserts the -05:00 freshness row (no full verdict fallback)
        # and served evidence_expiring JSON + result_digest MUST match _oracle_only() byte-for-byte!
        with patch(
            "cruxible_core.service.evidence.evidence.service_evaluate_playbill_claim_verdict",
            side_effect=AssertionError("unexpected full verdict fallback"),
        ):
            _drain_next_queue(instance, inst_id=inst_id, now=t_eval)
        served = _assert_facts_and_oracle_parity(instance, at=t_eval)
        expiring_items = [item for item in served.items if item.reason == "evidence_expiring"]
        assert len(expiring_items) == 1
        dumped_exp = expiring_items[0].model_dump_json()
        assert "2026-12-10T07:00:00-05:00" in dumped_exp
        assert "2026-12-10T07:00:40-05:00" in dumped_exp


def test_horizon_free_added_capture_reobservation_preserves_lower_bound(tmp_path: Path) -> None:
    """R2 Finding #4(a): horizon-free +1 capture re-observed at t=20 yields lower_us=20 at t=22."""

    with _isolated_state(tmp_path):
        inst_id = "inst_hf_reobs"
        instance, ws = _init_world(tmp_path, inst_id=inst_id, stale_after_seconds=None)
        t0 = datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)
        t5 = t0 + timedelta(seconds=5)
        t20 = t0 + timedelta(seconds=20)
        t21 = t0 + timedelta(seconds=21)
        t22 = t0 + timedelta(seconds=22)

        with patch("cruxible_core.service.authoring.write_verbs.utc_now", return_value=t0):
            base_out = _write_file_evidence(
                instance,
                ws,
                subject=_WI1,
                field="accum_metric",
                value="steady",
                line_text="horizon free base line",
                because="Seed base Claim at t=0",
            )
        claim_id = base_out.changes[0].claim
        assert claim_id is not None

        # Produce a shared-content Capture on _WI2 at t=5 and record a shared re-observation
        # of that content at t=20 BEFORE catching up _WI1 at t=21 (so _WI1 stays on Path 1
        # when that same content is attached to _WI1 at t=5 / evaluated at t=22).
        with patch("cruxible_core.service.authoring.write_verbs.utc_now", return_value=t5):
            other_out = _write_file_evidence(
                instance,
                ws,
                subject=f"{KIND}/wi-2",
                field="accum_metric",
                value="other",
                line_text="horizon free shared reobserved line",
                because="Seed shared content at t=5",
            )
        other_cid = other_out.changes[0].claim
        assert other_cid is not None
        other_claim = parse_claim(
            instance.blob_at(instance.accepted_coordinate().git_oid, claim_path(other_cid)) or b"",
            path=claim_path(other_cid),
        )
        shared_cap = other_claim.backing.capture_digests[0]
        (shared_key,) = cited_content_keys(
            instance, coordinate=instance.accepted_coordinate(), capture_digests=(shared_cap,)
        )
        assert shared_key.observed_content_digest is not None
        instance.recording_clock = lambda: t20
        seq = ClaimReobservationStore(instance).observe(
            [
                ObservedContent(
                    shared_key.contract_digest, shared_key.observed_content_digest, shared_cap
                )
            ],
            earliest=t20,
            latest=t20,
            run_id="RUN-hf-reobs",
            node_id="fetch",
            actor_id="operator",
        )
        assert seq is not None

        _drain_next_queue(instance, inst_id=inst_id, now=t21)

        # Attach a new Capture of that same content observed at t=5 onto _WI1 and evaluate at t=22.
        # Verify Path 1 (not full _claim_facts fallback) handles the attachment incrementally.
        with patch("cruxible_core.service.authoring.write_verbs.utc_now", return_value=t5):
            _write_file_evidence(
                instance,
                ws,
                subject=_WI1,
                field="accum_metric",
                value="steady",
                line_text="horizon free shared reobserved line",
                because="Attach capture observed at t=5 with shared re-obs at t=20",
            )
        with patch(
            "cruxible_core.service.evidence.evidence.service_evaluate_playbill_claim_verdict",
            side_effect=AssertionError("unexpected full verdict fallback"),
        ):
            _drain_next_queue(instance, inst_id=inst_id, now=t22)

        stored = facts.stored_tables(instance)
        assert stored is not None
        li = facts._FACT_COLUMNS.index("lower_us")
        (claim_row,) = [r for r in stored["claim_facts"] if r[0] == f"Claim:{claim_id}"]
        assert claim_row[li] == utc_microseconds(t20)
        _assert_facts_and_oracle_parity(instance, at=t22)


def test_retiring_origin_only_capture_relaxes_freshness_upper_bound(tmp_path: Path) -> None:
    """R2 Finding #4(b): retiring origin_only capture at t=-9 relaxes upper_us from 31 to 40."""

    with _isolated_state(tmp_path):
        inst_id = "inst_origin_only_retire"
        instance, ws = _init_world(
            tmp_path, inst_id=inst_id, stale_after_seconds=40, include_replace=True
        )
        t0 = datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)
        t_minus9 = t0 - timedelta(seconds=9)
        t30 = t0 + timedelta(seconds=30)

        with patch("cruxible_core.service.authoring.write_verbs.utc_now", return_value=t0):
            base_out = _write_file_evidence(
                instance,
                ws,
                subject=_WI1,
                field="accum_metric",
                value="steady",
                line_text="direct capture at t0",
                because="Seed direct capture at t=0",
            )
        claim_id = base_out.changes[0].claim
        assert claim_id is not None

        # Produce a Capture observed at t=-9 on _WI2's horizon-free field (replace_metric) so
        # only _WI1 governs next.expire, then attach that Capture to _WI1 WITHOUT source_mappings
        # so its ClaimEvidenceLawEvidence has admission="origin_only" (not in claim_freshness,
        # yet observed_at + 40s = t+31s constrains upper_us!).
        with patch("cruxible_core.service.authoring.write_verbs.utc_now", return_value=t_minus9):
            other_out = _write_file_evidence(
                instance,
                ws,
                subject=f"{KIND}/wi-2",
                field="replace_metric",
                value="other",
                line_text="origin only capture at t minus 9",
                because="Create capture observed at t=-9",
            )
        other_cid = other_out.changes[0].claim
        assert other_cid is not None
        head = instance.accepted_coordinate()
        base_claim = parse_claim(
            instance.blob_at(head.git_oid, claim_path(claim_id)) or b"", path=claim_path(claim_id)
        )
        other_claim = parse_claim(
            instance.blob_at(head.git_oid, claim_path(other_cid)) or b"",
            path=claim_path(other_cid),
        )
        origin_cap = other_claim.backing.capture_digests[0]
        origin_cit = build_claim_citation(
            base_claim.identity,
            capture_digest=origin_cap,
            role="evidence",
            origin="independent",
        )
        base_art_d = claim_artifact_digest(base_claim).tagged
        base_stmt_d = claim_statement_digest(base_claim.statement).tagged
        ev_id = claim_evidence_id(
            base_claim.identity,
            claim_artifact_digest=base_art_d,
            claim_statement_digest=base_stmt_d,
            citations=(origin_cit,),
        )
        origin_att = ClaimEvidenceAttachment(
            identity=ArtifactIdentity(kind="ClaimEvidence", name=ev_id),
            claim=base_claim.identity,
            claim_artifact_digest=base_art_d,
            claim_statement_digest=base_stmt_d,
            backing=ClaimBacking(
                referent_context=base_claim.backing.referent_context,
                capture_digests=(origin_cap,),
                citations=(origin_cit,),
            ),
            pins=tuple(p for p in base_claim.pins if p.role == "capture-contract"),
        )
        origin_path = claim_evidence_path(ev_id)
        tree = dict(instance.tree_at(head.git_oid))
        tree[origin_path] = render_claim_evidence(origin_att)
        evaluated = evaluate_proposal_tree(
            base_tree=instance.tree_at(head.git_oid),
            current_tree=instance.tree_at(head.git_oid),
            proposed_tree=tree,
            current=head,
            bodies=instance.body_store(),
            producer_receipt_resolver=instance.capture_verification_context(),
            timestamp=t0.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
            rebased=False,
            actor_id="operator",
        )
        assert evaluated.candidate is not None, evaluated.diagnostics
        instance.settle_and_activate(
            base=head,
            candidate_tree=evaluated.tree,
            candidate=evaluated.candidate,
            approvals=(),
            actor_binding=ChangeActorBinding(actor_id="operator"),
            proposal_actor_id="operator",
        )

        # At t=30s: direct capture's lead (30s) has passed, so origin_only's horizon
        # (t=-9 + 40s = t+31s) is the active upper_us!
        _drain_next_queue(instance, inst_id=inst_id, now=t30)
        stored_before = facts.stored_tables(instance)
        assert stored_before is not None
        ui = facts._FACT_COLUMNS.index("upper_us")
        (row_before,) = [r for r in stored_before["claim_facts"] if r[0] == f"Claim:{claim_id}"]
        assert row_before[ui] == utc_microseconds(t0 + timedelta(seconds=31))
        assert _deadline(instance) == t0 + timedelta(seconds=31)
        _assert_facts_and_oracle_parity(instance, at=t30)

        # Retire the origin_only attachment at t=30s -> upper_us MUST relax from 31 back to 40!
        _retire_attachments(
            instance,
            (origin_path,),
            timestamp=t30.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        )
        _drain_next_queue(instance, inst_id=inst_id, now=t30)
        stored_after = facts.stored_tables(instance)
        assert stored_after is not None
        (row_after,) = [r for r in stored_after["claim_facts"] if r[0] == f"Claim:{claim_id}"]
        assert row_after[ui] == utc_microseconds(t0 + timedelta(seconds=40))
        assert _deadline(instance) == t0 + timedelta(seconds=40)
        _assert_facts_and_oracle_parity(instance, at=t30)
