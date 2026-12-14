"""Two-size counted regressions for Core 0.8 W0 #4b Part 1 served ``next`` reads.

Covers:
- H1: ``line_arm_health`` & ``line_attention`` scaling across historical Line sessions
  (``S=10`` vs ``S=100``).
- H5: ``_readmissions_by_source`` scaling across historical readmissions (``R=5`` vs
  ``R=50``) + shared ``_bound_inventory`` / ``overlap_check`` / ``ordinary_principal_ids``
  across ``_proposal_items``, ``_approval_items``, ``_stale_approval_items``, and
  ``_activation_items`` in one ``service_playbill_next`` pass (``overlap_calls == 1``).
- H8: ``unenabled_lines`` single dispatch-store open + ``settled_refusals_with_coverage``
  empty-table short-circuit across live unenabled Lines (``L=10`` vs ``L=100``).
- H4: ``_source_citation_item`` pre-indexed per observed source so ``C=20`` vs ``C=200``
  citations on 1 modified workspace source scales linearly (not quadratically).
- H11: ``_projection_items`` resolves registered block declarations only for observed
  sources (``B=10`` vs ``B=100`` unrelated declared blocks, flat ``file_opens``).
"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from cruxible_client.authoring.write_evidence import observe_evidence
from cruxible_client.contracts.artifacts import ArtifactIdentity
from cruxible_client.contracts.captures import foreign_source_capture_contract
from cruxible_client.contracts.declared_blocks import (
    ProjectionBlockStampV1,
    ProjectionClaimBacking,
)
from cruxible_client.contracts.documents import (
    DocumentAuthority,
    DocumentLifecycle,
    DocumentShell,
)
from cruxible_client.contracts.line_dispatch import LineEvaluateRequest
from cruxible_client.contracts.policies import (
    ClaimEvidenceAdmissionPolicy,
    ClaimEvidenceAdmissionRule,
)
from cruxible_client.contracts.procedures.line_specs import (
    line_spec_path,
    render_line_spec,
)
from cruxible_client.contracts.projection import AcceptedCoordinate
from cruxible_client.contracts.temporal import parse_datetime
from cruxible_client.contracts.triggers import CaptureLandingSchedule, GenerationAcceptedSchedule
from cruxible_client.contracts.write import FileEvidence, WriteRequest
from cruxible_core.authoring.registrations import _declaration_root
from cruxible_core.consumers.next import NEXT_QUEUE, line_upgrades
from cruxible_core.consumers.next.facts import served_claim_rows
from cruxible_core.consumers.next.line_upgrades import disabled_upgrades, unenabled_lines
from cruxible_core.coverage.contracts import (
    CitationWindowObservation,
    CoverageAccessProfile,
    CoverageCommitmentScanProof,
    CoverageLineOverlay,
    LogicalSourceIdentity,
    occurrence_identity_digest,
)
from cruxible_core.coverage.indexes import WorkingOccurrence
from cruxible_core.exhaust.line_dispatch import LineDispatchStore, dispatch_root
from cruxible_core.runtime.instance import PlaybillInstance
from cruxible_core.service.authoring.documents import (
    service_activate_playbill_proposal,
    service_propose_playbill_document,
    service_store_playbill_body,
    service_submit_playbill_approval,
)
from cruxible_core.service.authoring.write_verbs import service_playbill_write
from cruxible_core.service.discovery import next as next_module
from cruxible_core.service.discovery.next import (
    NEXT_MAX_LIMIT,
    NextRequest,
    NextSourceObservation,
    NextWorkspaceObservation,
    ProjectionMarkerSummary,
    _citation_commitments,
    _citation_request,
    _line_settled_refusal_items,
    _projection_items,
    _source_citation_item,
    _workspace_items,
    service_playbill_next,
)
from cruxible_core.service.procedures.line_dispatch import (
    LineCoverageGap,
    _uncovered,
    line_arm_health,
    line_attention,
    service_disable_line,
    service_enable_line,
    service_evaluate_line,
    service_match_listening_lines,
)
from cruxible_core.service.proposals import proposals as proposals_module
from cruxible_core.service.proposals import staleness as staleness_module
from cruxible_core.service.proposals.proposals import (
    proposal_readmission,
    service_readmit_playbill_proposal,
    stale_unreadmitted_proposals,
)
from cruxible_core.service.proposals.publications import (
    registered_projection_blocks,
    service_declare_playbill_block,
)
from tests.core_support._support import (
    client_material,
    every_moved_base_overlaps,
    initialize_local,
)
from tests.core_support._write_support import (
    CLAIM_TYPES,
    KIND,
    SELF_SOURCE,
    caller,
    seed_write_surface,
    seed_write_vocabulary,
)
from tests.support.claim_types import claim_type as build_claim_type
from tests.test_indexes.test_resolution_contracts import _accept_tree
from tests.test_ledger.test_activation import _sign
from tests.test_procedures.test_line_arming import LOCAL
from tests.test_procedures.test_line_triggers import SELECTOR, line_world
from tests.test_procedures.test_procedure_run_surface import READ_TIME, _actor
from tests.test_scale._counters import counting, trace_sqlite
from tests.test_scale.test_scale_guard import RATIO, SLACK

_PROFILE = CoverageAccessProfile(
    profile_id="next-scale",
    permitted_access_classes=("instance", "public"),
)


def _drain_next_worker(instance: PlaybillInstance, *, now: datetime) -> None:
    manager = SimpleNamespace(get=lambda _instance_id: instance)
    for _ in range(10):
        NEXT_QUEUE.match(instance, now=now, daemon_id="scale-worker")
        units = tuple(NEXT_QUEUE.due(instance, now=now))
        if not units:
            break
        for work in units:
            NEXT_QUEUE.run(manager, instance.descriptor.instance_id, work, now=now)


def _instant(text: str) -> datetime:
    value = parse_datetime(text)
    assert value is not None
    return value


def _oracle_line_arm_health(
    instance: PlaybillInstance, *, now: datetime, stall_after: timedelta
) -> tuple[tuple[str, Any], ...]:
    """Reference oracle matching the pre-index correlated subquery over sessions."""

    if not dispatch_root(instance).exists():
        return ()
    from cruxible_core.service.procedures.line_dispatch import _arm_view

    store = LineDispatchStore(instance)
    arms: list[tuple[str, Any]] = []
    with store.locked() as conn:
        latest = conn.execute(
            "SELECT s.payload FROM sessions s WHERE s.rowid = "
            "(SELECT max(rowid) FROM sessions WHERE line_id=s.line_id)"
        ).fetchall()
        for (payload,) in latest:
            data = json.loads(payload)
            if data["stops_at"] is not None:
                if data.get("stop_reason") not in {None, "disabled"}:
                    arms.append(("stopped", _arm_view(store, conn, data)))
                continue
            oldest = conn.execute(
                "SELECT min(eligible_at) FROM pending WHERE session_id=? AND disposition='pending'",
                (data["session_id"],),
            ).fetchone()[0]
            due = None if oldest is None else parse_datetime(oldest)
            stalled = due is not None and due <= now - stall_after
            arms.append(("stalled" if stalled else "running", _arm_view(store, conn, data)))
    return tuple(sorted(arms, key=lambda item: item[1].line.encode("utf-8")))


def _oracle_line_attention_gaps(instance: PlaybillInstance) -> tuple[LineCoverageGap, ...]:
    """Reference oracle recomputing coverage gaps from full sessions and evaluated tables."""

    if not dispatch_root(instance).exists():
        return ()
    gaps: list[LineCoverageGap] = []
    store = LineDispatchStore(instance)
    with store.locked() as conn:
        active = [
            json.loads(row[0])
            for row in conn.execute("SELECT payload FROM sessions WHERE active=1").fetchall()
        ]
        for session in sorted(active, key=lambda item: item["line"].encode("utf-8")):
            by_enablement: dict[str, list[dict[str, Any]]] = {}
            for (payload,) in conn.execute(
                "SELECT payload FROM sessions WHERE line_id=? AND epoch=?",
                (session["line_id"], session["occurrence_epoch"]),
            ).fetchall():
                data = json.loads(payload)
                by_enablement.setdefault(data["arm_id"], []).append(data)
            covered = sorted(
                (_instant(since), _instant(until))
                for since, until in conn.execute(
                    "SELECT since,until FROM evaluated WHERE line_id=? AND epoch=?",
                    (session["line_id"], session["occurrence_epoch"]),
                ).fetchall()
            )
            line_gaps: list[LineCoverageGap] = []
            for segments in by_enablement.values():
                segments.sort(key=lambda data: data["starts_at"])
                for before, after in zip(segments, segments[1:], strict=False):
                    if before["stops_at"] is None or before.get("stop_reason") is not None:
                        continue
                    line_gaps.extend(
                        LineCoverageGap(session["line"], session["line_id"], since, until)
                        for since, until in _uncovered(
                            _instant(before["stops_at"]), _instant(after["starts_at"]), covered
                        )
                    )
            gaps.extend(sorted(line_gaps, key=lambda gap: (gap.since, gap.until)))
    return tuple(gaps)


# -- H1: line_arm_health & line_attention scaling across Line sessions ----------------


def _build_sessions_world(root: Path, sessions: int) -> tuple[PlaybillInstance, Any, datetime]:
    """Build an instance with ``sessions`` historical Line sessions in one epoch.

    Alternates disable/enable cycles and daemon rollovers (whose empty gaps are
    covered by ``evaluated``), leaving the Line actively armed at the end.
    """

    root.mkdir(parents=True, exist_ok=True)
    instance, line, _accepted = line_world(root, CaptureLandingSchedule(event=SELECTOR))
    actor = _actor(instance)
    now = READ_TIME + timedelta(seconds=10)
    daemon_counter = 0

    service_enable_line(
        instance,
        line.identity.name,
        principal=LOCAL,
        actor=actor,
        now=now,
        daemon_id=f"daemon-{daemon_counter}",
    )
    created = 1
    while created < sessions:
        now += timedelta(seconds=2)
        if created % 2 == 1:
            # Daemon rollover: stops current segment with stop_reason=None and opens a
            # successor under the same arm_id; nothing was due so evaluated covers the gap.
            daemon_counter += 1
            service_match_listening_lines(
                instance,
                actor=actor,
                now=now,
                daemon_id=f"daemon-{daemon_counter}",
            )
        else:
            # Deliberate disable + fresh enable (new arm_id).
            service_disable_line(instance, line.identity.name, actor=actor, now=now)
            now += timedelta(seconds=1)
            daemon_counter += 1
            service_enable_line(
                instance,
                line.identity.name,
                principal=LOCAL,
                actor=actor,
                now=now,
                daemon_id=f"daemon-{daemon_counter}",
            )
        created += 1

    with LineDispatchStore(instance).locked() as conn:
        count = int(conn.execute("SELECT count(*) FROM sessions").fetchone()[0])
    assert count == sessions
    read_at = now + timedelta(seconds=5)
    _drain_next_worker(instance, now=read_at)
    return instance, line, read_at


def test_h1_line_arm_health_and_attention_scale_in_sessions(tmp_path: Path) -> None:
    """H1: ``line_arm_health``, ``line_attention`` and ``next`` stay flat from S=10 to S=100."""

    with trace_sqlite(tmp_path):
        small_inst, _small_line, small_at = _build_sessions_world(tmp_path / "s10", 10)
        large_inst, _large_line, large_at = _build_sessions_world(tmp_path / "s100", 100)

        # Warm one read before measuring so cold projection/cache init does not skew.
        small_health_oracle = _oracle_line_arm_health(
            small_inst, now=small_at, stall_after=timedelta(minutes=5)
        )
        large_health_oracle = _oracle_line_arm_health(
            large_inst, now=large_at, stall_after=timedelta(minutes=5)
        )
        small_gaps_oracle = _oracle_line_attention_gaps(small_inst)
        large_gaps_oracle = _oracle_line_attention_gaps(large_inst)

        with counting(small_inst.root) as c_health_small:
            small_health = line_arm_health(
                small_inst, now=small_at, stall_after=timedelta(minutes=5)
            )
        with counting(large_inst.root) as c_health_large:
            large_health = line_arm_health(
                large_inst, now=large_at, stall_after=timedelta(minutes=5)
            )

        with counting(small_inst.root) as c_attn_small:
            small_attn = line_attention(small_inst, now=small_at)
        with counting(large_inst.root) as c_attn_large:
            large_attn = line_attention(large_inst, now=large_at)

        small_req = NextRequest(evaluation_time=small_at, access_profile=_PROFILE)
        large_req = NextRequest(evaluation_time=large_at, access_profile=_PROFILE)
        service_playbill_next(small_inst, request=small_req)
        service_playbill_next(large_inst, request=large_req)

        with counting(small_inst.root) as c_next_small:
            small_next = service_playbill_next(small_inst, request=small_req)
        with counting(large_inst.root) as c_next_large:
            large_next = service_playbill_next(large_inst, request=large_req)

    # Exact output parity against oracle.
    assert small_health == small_health_oracle
    assert large_health == large_health_oracle
    assert small_attn[0] == small_gaps_oracle == ()
    assert large_attn[0] == large_gaps_oracle == ()
    assert [i.reason for i in small_next.items] == [i.reason for i in large_next.items]

    # Counted bounds: S=100 must stay bounded relative to S=10.
    assert c_health_large.counts["sql_vm_steps"] <= (
        c_health_small.counts["sql_vm_steps"] * RATIO + SLACK["sql_vm_steps"]
    ), f"line_arm_health sql_vm_steps grew: {c_health_small.counts} -> {c_health_large.counts}"
    assert c_attn_large.counts["sql_vm_steps"] <= (
        c_attn_small.counts["sql_vm_steps"] * RATIO + SLACK["sql_vm_steps"]
    ), f"line_attention sql_vm_steps grew: {c_attn_small.counts} -> {c_attn_large.counts}"
    assert c_next_large.counts["sql_vm_steps"] <= (
        c_next_small.counts["sql_vm_steps"] * RATIO + SLACK["sql_vm_steps"]
    ), f"next sql_vm_steps grew: {c_next_small.counts} -> {c_next_large.counts}"


def test_h1_coverage_gaps_oracle_parity_across_partial_and_full_evaluation(
    tmp_path: Path,
) -> None:
    """Uncovered restart gaps, partial splits, and full closure match the oracle exactly."""

    gap_root = tmp_path / "gap-parity"
    gap_root.mkdir(parents=True, exist_ok=True)
    instance, line, _accepted, owner = line_world(
        gap_root, GenerationAcceptedSchedule(), with_owner=True
    )
    actor = _actor(instance)
    start = READ_TIME + timedelta(seconds=10)
    service_enable_line(
        instance, line.identity.name, principal=LOCAL, actor=actor, now=start, daemon_id="d1"
    )
    service_match_listening_lines(
        instance, actor=actor, now=start + timedelta(seconds=1), daemon_id="d1"
    )
    # Accept a generation while daemon is down so restart leaves a real uncovered gap.
    body = service_store_playbill_body(instance, content=b"gap-gen").digest
    doc = DocumentShell(
        identity="document:gap-gen",
        document_kind="design",
        title="Gap Gen",
        media_type="text/markdown",
        body_digest=body,
        authority=DocumentAuthority(required_tier="graph_write"),
        governance_scope=("project:playbill",),
        lifecycle=DocumentLifecycle(revision=1),
    )
    prop = service_propose_playbill_document(
        instance,
        shell=doc,
        actor_id=owner.principal.principal_id,
        proposal_name="gap-gen",
        timestamp=(start + timedelta(seconds=3))
        .isoformat(timespec="microseconds")
        .replace("+00:00", "Z"),
    )
    _accept_inspection(instance, prop, owner.principal.principal_id)

    restarted = start + timedelta(seconds=10)
    service_match_listening_lines(instance, actor=actor, now=restarted, daemon_id="d2")
    gaps, _ = line_attention(instance, now=restarted)
    assert len(gaps) == 1
    assert gaps == _oracle_line_attention_gaps(instance)

    # Partial middle evaluation splits the gap into two uncovered fragments.
    gap = gaps[0]
    mid_a = gap.since + timedelta(seconds=2)
    mid_b = gap.since + timedelta(seconds=5)
    service_evaluate_line(
        instance,
        line.identity.name,
        LineEvaluateRequest(since=mid_a, until=mid_b),
        actor=actor,
        now=restarted + timedelta(seconds=1),
    )
    split_gaps, _ = line_attention(instance, now=restarted + timedelta(seconds=1))
    assert len(split_gaps) == 2
    assert split_gaps == _oracle_line_attention_gaps(instance)

    # Rebuild from journal (delete disposable SQLite) and re-check exact parity.
    LineDispatchStore(instance).path.unlink()
    rebuilt_gaps, _ = line_attention(instance, now=restarted + timedelta(seconds=1))
    assert rebuilt_gaps == split_gaps == _oracle_line_attention_gaps(instance)

    # Full evaluation closes all remaining fragments.
    service_evaluate_line(
        instance,
        line.identity.name,
        LineEvaluateRequest(since=gap.since, until=gap.until),
        actor=actor,
        now=restarted + timedelta(seconds=2),
    )
    closed_gaps, _ = line_attention(instance, now=restarted + timedelta(seconds=2))
    assert closed_gaps == () == _oracle_line_attention_gaps(instance)


# -- H5: proposal readmissions + shared _bound_inventory / overlap_check --------------


def _accept_inspection(instance: PlaybillInstance, inspection: Any, activated_by: str) -> None:
    candidate = inspection.proposal.candidate
    assert candidate is not None
    approver = client_material(instance.root.parent, instance)
    approval = _sign(
        approver,
        candidate.candidate_digest,
        candidate.candidate.parent_semantic_root,
    )
    service_submit_playbill_approval(
        instance,
        proposal_id=inspection.proposal.admission.proposal_id,
        attestation=approval.attestation,
        authenticated_submitter=approver.principal.principal_id,
    )
    outcome = service_activate_playbill_proposal(
        instance,
        proposal_id=inspection.proposal.admission.proposal_id,
        activated_by=activated_by,
    )
    assert outcome.status == "accepted", outcome


def _build_readmissions_world(
    root: Path, readmissions: int
) -> tuple[PlaybillInstance, str, str, datetime]:
    """Create ``readmissions`` historical readmissions + 1 open stale proposal."""

    root.mkdir(parents=True, exist_ok=True)
    instance, owner = seed_write_surface(root)
    actor_id = owner.principal.principal_id
    subject = f"{KIND}/shared"
    now = datetime(2026, 9, 15, 12, 0, 0, tzinfo=UTC)

    # Initial Claim on subject so subsequent competing writes touch the same slot.
    first = service_playbill_write(
        instance,
        request=WriteRequest(
            changes=({"op": "set", "subject": subject, "field": "title", "value": "init"},),
            because="seed",
            accept="if_allowed",
        ),
        caller=caller(),
    )
    assert first.status == "accepted", first

    behind_ids: list[str] = []
    for idx in range(readmissions):
        behind = service_playbill_write(
            instance,
            request=WriteRequest(
                changes=(
                    {
                        "op": "set",
                        "subject": f"{KIND}/re-{idx}",
                        "field": "title",
                        "value": f"re-{idx}",
                    },
                ),
                because=f"re-{idx}",
                accept="never",
            ),
            caller=caller(),
        )
        assert behind.proposal is not None
        behind_ids.append(behind.proposal.proposal_id)

    # Advance head once so all ``behind_ids`` are behind head and cleanly readmit.
    winner = service_playbill_write(
        instance,
        request=WriteRequest(
            changes=({"op": "set", "subject": f"{KIND}/win", "field": "title", "value": "win"},),
            because="win",
            accept="if_allowed",
        ),
        caller=caller(),
    )
    assert winner.status == "accepted", winner

    for behind_id in behind_ids:
        now += timedelta(seconds=2)
        readmitted = service_readmit_playbill_proposal(
            instance, proposal_id=behind_id, actor_id=actor_id
        )
        assert readmitted.proposal is not None
        readmitted_id = readmitted.proposal.proposal.admission.proposal_id
        assert (
            service_activate_playbill_proposal(
                instance, proposal_id=readmitted_id, activated_by=actor_id
            ).status
            == "accepted"
        )

    # Leave 1 open stale proposal authored by owner.
    now += timedelta(seconds=2)
    final_win = service_playbill_write(
        instance,
        request=WriteRequest(
            changes=({"op": "set", "subject": subject, "field": "title", "value": "final-win"},),
            because="final-win",
            accept="never",
        ),
        caller=caller(),
    )
    open_stale = service_playbill_write(
        instance,
        request=WriteRequest(
            changes=({"op": "set", "subject": subject, "field": "title", "value": "open-stale"},),
            because="open-stale",
            accept="never",
        ),
        caller=caller(),
    )
    assert final_win.proposal is not None and open_stale.proposal is not None
    assert (
        service_activate_playbill_proposal(
            instance, proposal_id=final_win.proposal.proposal_id, activated_by=actor_id
        ).status
        == "accepted"
    )
    read_at = now + timedelta(seconds=5)
    _drain_next_worker(instance, now=read_at)
    return instance, actor_id, open_stale.proposal.proposal_id, read_at


def _standalone_proposal_items(instance: PlaybillInstance, *, actor_id: str) -> tuple[Any, ...]:
    """Reference oracle: call the three proposal item builders standalone (unshared)."""

    coord = instance.accepted_coordinate()
    pub = AcceptedCoordinate.from_internal(coord)
    return (
        *next_module._proposal_items(  # noqa: SLF001
            instance, coordinate=pub, caller_principal_id=actor_id, access_profile=_PROFILE
        ),
        *next_module._approval_items(  # noqa: SLF001
            instance, coordinate=coord, caller_principal_id=actor_id, access_profile=_PROFILE
        ),
        *next_module._activation_items(  # noqa: SLF001
            instance, coordinate=coord, caller_principal_id=actor_id, access_profile=_PROFILE
        ),
    )


def test_h5_proposal_readmissions_and_shared_overlap_scale(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """H5: ``file_opens`` stays flat across R=5 vs R=50 readmissions, ``overlap_calls == 1``."""

    with trace_sqlite(tmp_path):
        small_inst, actor_s, stale_s, small_at = _build_readmissions_world(tmp_path / "r5", 5)
        large_inst, actor_l, stale_l, large_at = _build_readmissions_world(tmp_path / "r50", 50)

        real_overlap = staleness_module.overlap_check
        overlap_contexts = {"count": 0}
        overlap_checks = {"count": 0}

        @contextmanager
        def counted_overlap(
            instance: PlaybillInstance, coordinate: AcceptedCoordinate
        ) -> Iterator[Any]:
            overlap_contexts["count"] += 1
            with real_overlap(instance, coordinate) as check:

                def wrapped(
                    *, proposal_id: str, candidate_digest: str, parent_semantic_root: str
                ) -> tuple[str, ...]:
                    overlap_checks["count"] += 1
                    return check(
                        proposal_id=proposal_id,
                        candidate_digest=candidate_digest,
                        parent_semantic_root=parent_semantic_root,
                    )

                yield wrapped

        monkeypatch.setattr(staleness_module, "overlap_check", counted_overlap)

        req_s = NextRequest(evaluation_time=small_at, access_profile=_PROFILE, limit=NEXT_MAX_LIMIT)
        req_l = NextRequest(evaluation_time=large_at, access_profile=_PROFILE, limit=NEXT_MAX_LIMIT)
        # Warm one read so cold caches do not skew.
        service_playbill_next(small_inst, request=req_s, caller_principal_id=actor_s)
        service_playbill_next(large_inst, request=req_l, caller_principal_id=actor_l)

        overlap_contexts["count"] = 0
        overlap_checks["count"] = 0
        with counting(small_inst.root) as c_small:
            res_small = service_playbill_next(
                small_inst, request=req_s, caller_principal_id=actor_s
            )
        small_overlap_contexts = overlap_contexts["count"]
        small_overlap_checks = overlap_checks["count"]

        overlap_contexts["count"] = 0
        overlap_checks["count"] = 0
        with counting(large_inst.root) as c_large:
            res_large = service_playbill_next(
                large_inst, request=req_l, caller_principal_id=actor_l
            )
        large_overlap_contexts = overlap_contexts["count"]
        large_overlap_checks = overlap_checks["count"]

        monkeypatch.undo()

    # Exact output parity against standalone builders + expected open stale proposal.
    proposal_reasons = {
        "proposal_stale",
        "proposal_awaiting_approval",
        "proposal_awaiting_activation",
    }
    small_prop_items = tuple(i for i in res_small.items if i.reason in proposal_reasons)
    large_prop_items = tuple(i for i in res_large.items if i.reason in proposal_reasons)
    assert [i.subject_identity for i in small_prop_items] == [stale_s]
    assert [i.subject_identity for i in large_prop_items] == [stale_l]
    assert small_prop_items == _standalone_proposal_items(small_inst, actor_id=actor_s)
    assert large_prop_items == _standalone_proposal_items(large_inst, actor_id=actor_l)

    # overlap_check entered once and called once per next pass, not 4x.
    assert small_overlap_contexts == 1 and small_overlap_checks == 1, (
        f"small overlap_calls: contexts={small_overlap_contexts}, checks={small_overlap_checks}"
    )
    assert large_overlap_contexts == 1 and large_overlap_checks == 1, (
        f"large overlap_calls: contexts={large_overlap_contexts}, checks={large_overlap_checks}"
    )
    # file_opens flat across R=5 vs R=50 historical readmissions.
    assert c_large.counts["file_opens"] <= (
        c_small.counts["file_opens"] * RATIO + SLACK["file_opens"]
    ), f"file_opens grew with readmissions: {c_small.counts} -> {c_large.counts}"


def test_h5_exact_byte_readmission_and_impostor_ref_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``_readmissions_by_source`` via ``proposal_readmissions`` keeps exact-byte & F-002 parity."""

    every_moved_base_overlaps(monkeypatch)
    exact_root = tmp_path / "exact-byte"
    exact_root.mkdir(parents=True, exist_ok=True)
    instance, owner = initialize_local(exact_root)
    actor_id = owner.principal.principal_id

    def shell(doc_id: str, content: bytes) -> DocumentShell:
        body = service_store_playbill_body(instance, content=content).digest
        return DocumentShell(
            identity=f"document:{doc_id}",
            document_kind="design",
            title=doc_id,
            media_type="text/markdown",
            body_digest=body,
            authority=DocumentAuthority(required_tier="graph_write"),
            governance_scope=("project:playbill",),
            lifecycle=DocumentLifecycle(revision=1),
        )

    first = service_propose_playbill_document(
        instance,
        shell=shell("first", b"a"),
        actor_id=actor_id,
        proposal_name="first",
        timestamp="2026-08-22T12:00:00.000000Z",
    )
    source = service_propose_playbill_document(
        instance,
        shell=shell("source", b"b"),
        actor_id=actor_id,
        proposal_name="source",
        timestamp="2026-08-22T12:00:00.000000Z",
    )
    source_id = source.proposal.admission.proposal_id
    _accept_inspection(instance, first, actor_id)

    head = AcceptedCoordinate.from_internal(instance.accepted_coordinate())
    digest = proposals_module.readmission_operation_digest(source_id, head)
    impostor = service_propose_playbill_document(
        instance,
        shell=shell("impostor", b"c"),
        actor_id=actor_id,
        proposal_name="readmit-" + digest.removeprefix("sha256:")[:24],
        timestamp="2026-08-22T12:00:00.000000Z",
    )
    _accept_inspection(instance, impostor, actor_id)
    head = AcceptedCoordinate.from_internal(instance.accepted_coordinate())
    assert proposal_readmission(instance, head, source_id) is None
    assert [p.proposal_id for p in stale_unreadmitted_proposals(instance, head)] == [source_id]

    readmitted = service_readmit_playbill_proposal(
        instance, proposal_id=source_id, actor_id=actor_id
    )
    assert readmitted.proposal is not None
    landed_id = readmitted.proposal.proposal.admission.proposal_id
    _accept_inspection(instance, readmitted.proposal, actor_id)
    head = AcceptedCoordinate.from_internal(instance.accepted_coordinate())
    carried = proposal_readmission(instance, head, source_id)
    assert carried is not None and carried.proposal_id == landed_id and carried.accepted
    assert stale_unreadmitted_proposals(instance, head) == ()


# -- H8: unenabled_lines & empty line_settled_refusals scaling ------------------------


def _build_unenabled_lines_world(
    root: Path, line_count: int, *, with_dispatch_store: bool
) -> tuple[PlaybillInstance, tuple[str, ...]]:
    """Build an instance with ``line_count`` live unenabled Lines and 0 settled refusals."""

    root.mkdir(parents=True, exist_ok=True)
    instance, base_line, _accepted, owner = line_world(
        root, CaptureLandingSchedule(event=SELECTOR), with_owner=True
    )
    # Add (line_count - 1) additional live Lines in one bulk generation.
    extra_members: dict[str, bytes] = {}
    expected_names = [base_line.identity.qualified]
    for idx in range(line_count - 1):
        name = f"unenabled-line-{idx:03d}"
        spec = base_line.model_copy(update={"identity": ArtifactIdentity(kind="Line", name=name)})
        extra_members[line_spec_path(name)] = render_line_spec(spec)
        expected_names.append(spec.identity.qualified)
    if extra_members:
        tree = instance.tree_at(instance.accepted_coordinate().git_oid)
        tree.update(extra_members)
        _accept_tree(
            instance,
            owner,
            tree,
            timestamp="2026-08-24T16:00:00.000000Z",
            proposal_name=f"add-{line_count}-lines",
        )

    if with_dispatch_store:
        # Touch LineDispatchStore so dispatch_root exists and the single-locked() path is
        # measured too.
        with LineDispatchStore(instance).locked():
            pass

    # Warm line-upgrades catch_up and refusal index before measuring reads.
    expected = tuple(sorted(expected_names))
    assert unenabled_lines(instance) == expected
    instance.refusal_index().coverage(instance)
    return instance, expected


@pytest.mark.parametrize("with_dispatch_store", [False, True])
def test_h8_unenabled_lines_and_empty_settled_refusals_scale(
    tmp_path: Path, with_dispatch_store: bool
) -> None:
    """H8: ``unenabled_lines`` SQL stays flat and empty settled refusals takes <= 1 probe."""

    tag = "with_store" if with_dispatch_store else "no_store"
    with trace_sqlite(tmp_path):
        small_inst, small_expected = _build_unenabled_lines_world(
            tmp_path / f"{tag}-l10", 10, with_dispatch_store=with_dispatch_store
        )
        large_inst, large_expected = _build_unenabled_lines_world(
            tmp_path / f"{tag}-l100", 100, with_dispatch_store=with_dispatch_store
        )

        with counting(small_inst.root) as c_unenabled_small:
            small_unenabled = unenabled_lines(small_inst)
        with counting(large_inst.root) as c_unenabled_large:
            large_unenabled = unenabled_lines(large_inst)

        small_idx = small_inst.refusal_index()
        large_idx = large_inst.refusal_index()
        before_small_probes = small_idx.line_probes
        with counting(small_inst.root) as c_ref_small:
            small_ref_items = _line_settled_refusal_items(
                small_inst, coordinate=small_inst.accepted_coordinate(), access_profile=_PROFILE
            )
        small_probes = small_idx.line_probes - before_small_probes

        before_large_probes = large_idx.line_probes
        with counting(large_inst.root) as c_ref_large:
            large_ref_items = _line_settled_refusal_items(
                large_inst, coordinate=large_inst.accepted_coordinate(), access_profile=_PROFILE
            )
        large_probes = large_idx.line_probes - before_large_probes

    assert small_unenabled == small_expected
    assert large_unenabled == large_expected
    assert small_ref_items == ()
    assert large_ref_items == ()

    assert c_unenabled_large.counts["sql_statements"] <= (
        c_unenabled_small.counts["sql_statements"] * RATIO + SLACK["sql_statements"]
    ), (
        f"unenabled_lines sql_statements grew ({tag}): "
        f"{c_unenabled_small.counts} -> {c_unenabled_large.counts}"
    )
    assert small_probes <= 1, f"small line_probes={small_probes}"
    assert large_probes <= 1, f"large line_probes={large_probes}"
    assert c_ref_large.counts["sql_statements"] <= (
        c_ref_small.counts["sql_statements"] * RATIO + SLACK["sql_statements"]
    ), (
        f"_line_settled_refusal_items sql_statements grew ({tag}): "
        f"{c_ref_small.counts} -> {c_ref_large.counts}"
    )


# -- H4: _source_citation_item linear scaling across C citations on 1 source ---------


_H4_SOURCE_ID = "workspace.spec"
_H4_REL_PATH = "docs/spec.md"


def _build_single_source_citations_world(
    root: Path, citation_count: int
) -> tuple[PlaybillInstance, NextWorkspaceObservation, datetime]:
    """Create 1 workspace source with ``citation_count`` exact-byte citations & mixed drift."""

    root.mkdir(parents=True, exist_ok=True)
    instance, _owner = initialize_local(root)
    workspace = root / "workspace"
    (workspace / "docs").mkdir(parents=True, exist_ok=True)
    (workspace / ".cruxible").mkdir(parents=True, exist_ok=True)
    (workspace / ".cruxible" / "files.yaml").write_text(
        "\n".join(
            [
                "tag: playbill-source-catalog-v1",
                "catalog_kind: portable",
                "entries:",
                f"  - name: {_H4_SOURCE_ID}",
                f"    locator: {_H4_REL_PATH}",
                "",
            ]
        ),
        encoding="utf-8",
    )

    lines = [
        f"clause-{idx:04d}: original verified text for citation {idx:04d}\n"
        for idx in range(citation_count)
    ]
    (workspace / _H4_REL_PATH).write_text("".join(lines), encoding="utf-8")

    contract = foreign_source_capture_contract(_H4_SOURCE_ID)
    evidence_field = build_claim_type(
        f"{KIND}.evidence_note",
        allowed_subject_kinds=(KIND,),
        value_type={"type": "string"},
        cardinality="many",
        permitted_roles=("observation",),
        evidence_admission_policy=ClaimEvidenceAdmissionPolicy(
            rules=(
                ClaimEvidenceAdmissionRule(
                    rule_id="workspace-citations",
                    claim_roles=("observation",),
                    capture_contracts=(SELF_SOURCE.identity.name, contract.identity.name),
                    admission="direct",
                    subject_binding="exact_claim_subject",
                ),
            )
        ),
    )
    seed_write_vocabulary(
        instance,
        claim_types=(*CLAIM_TYPES, evidence_field),
        capture_contracts=(contract,),
    )

    changes: list[dict[str, Any]] = []
    for idx in range(citation_count):
        subj = f"{KIND}/cit-{idx:04d}"
        ev = observe_evidence(
            FileEvidence(file=f"{_H4_REL_PATH}#clause-{idx:04d}"),
            workspace=workspace,
        )
        assert ev is not None
        changes.append({"op": "set", "subject": subj, "field": "title", "value": f"Item {idx}"})
        changes.append(
            {
                "op": "add",
                "subject": subj,
                "field": "evidence_note",
                "value": f"note-{idx:04d}",
                "evidence": ev.model_dump(mode="json"),
            }
        )
    outcome = service_playbill_write(
        instance,
        request=WriteRequest(changes=tuple(changes), because="seed-citations", accept="if_allowed"),
        caller=caller(),
    )
    assert outcome.status == "accepted", outcome

    read_at = datetime(2026, 9, 20, 12, 0, 0, tzinfo=UTC)
    _drain_next_worker(instance, now=read_at)

    coord = AcceptedCoordinate.from_internal(instance.accepted_coordinate())
    inventory = _citation_commitments(instance, coordinate=coord, evaluation_time=read_at)
    logical_source = LogicalSourceIdentity(plane="external", identity=_H4_SOURCE_ID)

    proofs: list[CoverageCommitmentScanProof] = []
    occurrences: list[WorkingOccurrence] = []
    windows: list[CitationWindowObservation] = []
    sorted_ids = sorted(
        (
            cid
            for cid, commitment in inventory.by_id.items()
            if commitment.source_id == _H4_SOURCE_ID
        ),
        key=lambda cid: cid.encode("ascii"),
    )
    assert len(sorted_ids) == citation_count

    for pos, citation_id in enumerate(sorted_ids):
        c = inventory.by_id[citation_id]
        assert c.commitment_digest is not None and c.byte_length is not None
        assert c.original_start is not None and c.original_end is not None
        proofs.append(
            CoverageCommitmentScanProof(
                source=logical_source,
                commitment_digest=c.commitment_digest,
                byte_length=c.byte_length,
            )
        )
        bucket = pos % 10
        if bucket < 5:
            # Intact (single occurrence, shifted offset).
            occurrences.append(
                WorkingOccurrence(
                    source=logical_source,
                    observed_commitment_digest=c.commitment_digest,
                    byte_length=c.byte_length,
                    ordinal=0,
                    identity_digest=occurrence_identity_digest(
                        source=logical_source,
                        observed_commitment_digest=c.commitment_digest,
                        ordinal=0,
                    ),
                    line_overlay=CoverageLineOverlay(
                        start_byte=c.original_start + 16,
                        end_byte=c.original_end + 16,
                        start_line=pos + 2,
                        end_line=pos + 2,
                    ),
                )
            )
        elif bucket == 5:
            # Ambiguous (two occurrences).
            for ordinal in (0, 1):
                occurrences.append(
                    WorkingOccurrence(
                        source=logical_source,
                        observed_commitment_digest=c.commitment_digest,
                        byte_length=c.byte_length,
                        ordinal=ordinal,
                        identity_digest=occurrence_identity_digest(
                            source=logical_source,
                            observed_commitment_digest=c.commitment_digest,
                            ordinal=ordinal,
                        ),
                        line_overlay=CoverageLineOverlay(
                            start_byte=c.original_start + ordinal * 64,
                            end_byte=c.original_end + ordinal * 64,
                            start_line=pos + 1 + ordinal,
                            end_line=pos + 1 + ordinal,
                        ),
                    )
                )
        elif bucket < 8:
            # Changed (zero occurrences, addressable window with different digest).
            changed_digest = "sha256:" + hashlib.sha256(f"mutated-{pos}".encode()).hexdigest()
            windows.append(
                CitationWindowObservation(
                    source=logical_source,
                    citation_id=citation_id,
                    commitment_digest=c.commitment_digest,
                    original_start=c.original_start,
                    original_end=c.original_end,
                    addressable=True,
                    observed_window_digest=changed_digest,
                )
            )
        else:
            # Gone (zero occurrences, unaddressable window).
            windows.append(
                CitationWindowObservation(
                    source=logical_source,
                    citation_id=citation_id,
                    commitment_digest=c.commitment_digest,
                    original_start=c.original_start,
                    original_end=c.original_end,
                    addressable=False,
                    observed_window_digest=None,
                )
            )

    max_end = max(
        [
            citation_count * 64,
            *(occ.line_overlay.end_byte for occ in occurrences),
            *(win.original_end for win in windows if win.addressable),
        ]
    )
    modified_digest = "sha256:" + hashlib.sha256(f"modified-{citation_count}".encode()).hexdigest()
    src_obs = NextSourceObservation(
        source_id=_H4_SOURCE_ID,
        observed_source_digest=modified_digest,
        byte_length=max_end,
        marker_summaries=(),
        occurrences=tuple(sorted(occurrences, key=lambda item: item.sort_key)),
        commitment_scan_proofs=tuple(sorted(proofs, key=lambda item: item.sort_key)),
        citation_window_observations=tuple(
            sorted(
                windows,
                key=lambda item: (
                    item.source.sort_key,
                    item.citation_id.encode("ascii"),
                    item.original_start,
                    item.original_end,
                ),
            )
        ),
        scan_notes=(),
        marker_notes=(),
    )
    obs = NextWorkspaceObservation(
        floor_status="not_configured",
        source_observations=(src_obs,),
    )
    return instance, obs, read_at


def _oracle_workspace_citation_items(
    instance: PlaybillInstance, observation: NextWorkspaceObservation, *, read_at: datetime
) -> tuple[Any, ...]:
    """Reference oracle calling unindexed ``_source_citation_item`` per citation."""

    coord = AcceptedCoordinate.from_internal(instance.accepted_coordinate())
    inventory = _citation_commitments(instance, coordinate=coord, evaluation_time=read_at)
    assert observation.source_observations is not None
    by_source = {src.source_id: src for src in observation.source_observations}
    items = []
    for citation_id in sorted(inventory.by_id, key=lambda cid: cid.encode("ascii")):
        commitment = inventory.by_id[citation_id]
        if commitment.source_id is None or commitment.source_digest is None:
            continue
        item = _source_citation_item(
            citation_id=citation_id,
            commitment=commitment,
            observed=by_source.get(commitment.source_id),
            coordinate=coord,
        )
        if item is not None:
            items.append(item)
    return tuple(items)


def test_h4_source_citation_item_linear_in_citations(tmp_path: Path) -> None:
    """H4: ``C=20`` vs ``C=200`` citations on 1 modified source scales linearly (not O(C^2))."""

    with trace_sqlite(tmp_path):
        small_inst, small_obs, small_at = _build_single_source_citations_world(tmp_path / "c20", 20)
        large_inst, large_obs, large_at = _build_single_source_citations_world(
            tmp_path / "c200", 200
        )

        # Warm one served `next` pass before measuring.
        small_req = NextRequest(
            evaluation_time=small_at,
            access_profile=_PROFILE,
            workspace_observation=small_obs,
            limit=NEXT_MAX_LIMIT,
        )
        large_req = NextRequest(
            evaluation_time=large_at,
            access_profile=_PROFILE,
            workspace_observation=large_obs,
            limit=NEXT_MAX_LIMIT,
        )
        service_playbill_next(small_inst, request=small_req)
        service_playbill_next(large_inst, request=large_req)

        small_stored = served_claim_rows(
            small_inst,
            coordinate=None,
            door_head=None,
            evaluation_time=small_at,
            expiring_within=small_req.expiring_within,
            citations=_citation_request(small_obs),
            backed=(),
        )
        large_stored = served_claim_rows(
            large_inst,
            coordinate=None,
            door_head=None,
            evaluation_time=large_at,
            expiring_within=large_req.expiring_within,
            citations=_citation_request(large_obs),
            backed=(),
        )
        small_internal = small_inst.accepted_coordinate()
        large_internal = large_inst.accepted_coordinate()
        small_pub = AcceptedCoordinate.from_internal(small_internal)
        large_pub = AcceptedCoordinate.from_internal(large_internal)

        with counting(small_inst.root, count_python_calls=True) as c_ws_small:
            _, small_ws_items, _, _, _ = _workspace_items(
                small_inst,
                coordinate=small_pub,
                internal_coordinate=small_internal,
                evaluation_time=small_at,
                access_profile=_PROFILE,
                observation=small_obs,
                served=small_stored,
            )
        with counting(large_inst.root, count_python_calls=True) as c_ws_large:
            _, large_ws_items, _, _, _ = _workspace_items(
                large_inst,
                coordinate=large_pub,
                internal_coordinate=large_internal,
                evaluation_time=large_at,
                access_profile=_PROFILE,
                observation=large_obs,
                served=large_stored,
            )

        with counting(small_inst.root, count_python_calls=True) as c_small:
            small_res = service_playbill_next(small_inst, request=small_req)
        with counting(large_inst.root, count_python_calls=True) as c_large:
            large_res = service_playbill_next(large_inst, request=large_req)

    small_items = tuple(i for i in small_res.items if i.reason == "citation_drifted")
    large_items = tuple(i for i in large_res.items if i.reason == "citation_drifted")

    # Exact output parity against unindexed oracle: exact tuple order & items on
    # `_workspace_items`, plus drift signatures on served `service_playbill_next`.
    def _drift_sig(item: Any) -> tuple[Any, ...]:
        d = item.detail
        return (
            d["citation_id"],
            d["drift_state"],
            d["exact_occurrence_count"],
            d["exact_occurrence_spans"],
            d.get("observed_window_digest"),
        )

    small_oracle = _oracle_workspace_citation_items(small_inst, small_obs, read_at=small_at)
    large_oracle = _oracle_workspace_citation_items(large_inst, large_obs, read_at=large_at)
    assert small_ws_items == small_oracle
    assert large_ws_items == large_oracle
    assert sorted(_drift_sig(i) for i in small_items) == sorted(_drift_sig(i) for i in small_oracle)
    assert sorted(_drift_sig(i) for i in large_items) == sorted(_drift_sig(i) for i in large_oracle)
    # 50% of citations have drift (10% ambiguous + 20% changed + 20% gone).
    assert len(small_items) == 10
    assert len(large_items) == 100

    # 10x citations must scale linearly (< 12x on _workspace_items, < 15x on full next),
    # not quadratically.
    ws_small_calls = c_ws_small.counts["python_calls"]
    ws_large_calls = c_ws_large.counts["python_calls"]
    assert ws_large_calls <= ws_small_calls * 12.0 + 1024, (
        f"_workspace_items python_calls grew super-linearly: "
        f"C=20 -> {ws_small_calls}, C=200 -> {ws_large_calls} "
        f"({ws_large_calls / max(ws_small_calls, 1):.2f}x)"
    )
    small_calls = c_small.counts["python_calls"]
    large_calls = c_large.counts["python_calls"]
    assert large_calls <= small_calls * 15.0 + 2048, (
        f"service_playbill_next python_calls grew super-linearly: "
        f"C=20 -> {small_calls}, C=200 -> {large_calls} ({large_calls / max(small_calls, 1):.2f}x)"
    )


# -- H11: _projection_items scoped to observed sources --------------------------------


_H11_OBSERVED_SOURCE = "observed.page"
_H11_DECLARED_AT = "2026-09-20T12:00:00+00:00"


def _make_stamp(
    instance: PlaybillInstance, *, source_id: str, block_id: str
) -> ProjectionBlockStampV1:
    coord = AcceptedCoordinate.from_internal(instance.accepted_coordinate())
    return ProjectionBlockStampV1(
        source_id=source_id,
        block_id=block_id,
        declared_generation=0,
        declared_coordinate=coord,
        backing=(
            ProjectionClaimBacking(
                identity=ArtifactIdentity(kind="Claim", name="CLM-" + "0" * 32),
                statement_digest="sha256:" + "a" * 64,
            ),
        ),
        body_digest="sha256:" + "b" * 64,
    )


def _build_declared_blocks_world(
    root: Path, unrelated_blocks: int
) -> tuple[PlaybillInstance, NextWorkspaceObservation, datetime]:
    """Declare ``unrelated_blocks`` on other sources + 2 blocks on 1 observed source."""

    root.mkdir(parents=True, exist_ok=True)
    instance, _owner = initialize_local(root)
    # 2 declared blocks on the observed source: one present, one missing from page.
    present_stamp = _make_stamp(instance, source_id=_H11_OBSERVED_SOURCE, block_id="kept-block")
    missing_stamp = _make_stamp(instance, source_id=_H11_OBSERVED_SOURCE, block_id="missing-block")
    service_declare_playbill_block(
        instance, actor_id="owner", stamp=present_stamp, declared_at=_H11_DECLARED_AT
    )
    service_declare_playbill_block(
        instance, actor_id="owner", stamp=missing_stamp, declared_at=_H11_DECLARED_AT
    )
    # Unrelated declared blocks across B other sources.
    for idx in range(unrelated_blocks):
        stamp = _make_stamp(
            instance, source_id=f"unrelated.page-{idx:03d}", block_id=f"block-{idx:03d}"
        )
        service_declare_playbill_block(
            instance, actor_id="owner", stamp=stamp, declared_at=_H11_DECLARED_AT
        )

    # Observed page carries ``kept-block`` (registered) and ``rogue-block`` (unregistered);
    # ``missing-block`` is omitted so missing-marker detection is exercised too.
    rogue_stamp = _make_stamp(instance, source_id=_H11_OBSERVED_SOURCE, block_id="rogue-block")
    src_obs = NextSourceObservation(
        source_id=_H11_OBSERVED_SOURCE,
        observed_source_digest="sha256:" + "c" * 64,
        byte_length=256,
        marker_summaries=(
            ProjectionMarkerSummary(
                stamp=present_stamp,
                start_byte=0,
                end_byte=120,
                observed_body_digest=present_stamp.body_digest,
            ),
            ProjectionMarkerSummary(
                stamp=rogue_stamp,
                start_byte=128,
                end_byte=240,
                observed_body_digest=rogue_stamp.body_digest,
            ),
        ),
        occurrences=(),
        commitment_scan_proofs=(),
        citation_window_observations=(),
        scan_notes=(),
        marker_notes=(),
    )
    obs = NextWorkspaceObservation(
        floor_status="not_configured",
        source_observations=(src_obs,),
    )
    read_at = datetime(2026, 9, 20, 12, 5, 0, tzinfo=UTC)
    _drain_next_worker(instance, now=read_at)
    return instance, obs, read_at


def test_h11_projection_items_scoped_to_observed_sources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """H11: 1 observed source vs B=10 vs B=100 unrelated declared blocks keeps file_opens flat."""

    with trace_sqlite(tmp_path):
        small_inst, small_obs, small_at = _build_declared_blocks_world(tmp_path / "b10", 10)
        large_inst, large_obs, large_at = _build_declared_blocks_world(tmp_path / "b100", 100)

        # Warm one call so caches are settled.
        _projection_items(
            small_inst,
            coordinate=small_inst.accepted_coordinate(),
            evaluation_time=small_at,
            access_profile=_PROFILE,
            observation=small_obs,
        )
        _projection_items(
            large_inst,
            coordinate=large_inst.accepted_coordinate(),
            evaluation_time=large_at,
            access_profile=_PROFILE,
            observation=large_obs,
        )

        with counting(small_inst.root) as c_small:
            small_items = _projection_items(
                small_inst,
                coordinate=small_inst.accepted_coordinate(),
                evaluation_time=small_at,
                access_profile=_PROFILE,
                observation=small_obs,
            )
        with counting(large_inst.root) as c_large:
            large_items = _projection_items(
                large_inst,
                coordinate=large_inst.accepted_coordinate(),
                evaluation_time=large_at,
                access_profile=_PROFILE,
                observation=large_obs,
            )

        # Oracle parity against full registered_projection_blocks scan.
        full_small = registered_projection_blocks(small_inst)
        full_large = registered_projection_blocks(large_inst)
        monkeypatch.setattr(next_module, "_registered_blocks", lambda _inst: full_small)
        oracle_small = _projection_items(
            small_inst,
            coordinate=small_inst.accepted_coordinate(),
            evaluation_time=small_at,
            access_profile=_PROFILE,
            observation=small_obs,
        )
        monkeypatch.setattr(next_module, "_registered_blocks", lambda _inst: full_large)
        oracle_large = _projection_items(
            large_inst,
            coordinate=large_inst.accepted_coordinate(),
            evaluation_time=large_at,
            access_profile=_PROFILE,
            observation=large_obs,
        )
        monkeypatch.undo()

    assert small_items == oracle_small
    assert large_items == oracle_large
    assert any(
        i.reason == "projection_marker_invalid"
        and i.subject_identity == f"{_H11_OBSERVED_SOURCE}#missing-block"
        for i in small_items
    )
    assert any(
        i.reason == "unregistered_projection_block"
        and i.subject_identity == f"{_H11_OBSERVED_SOURCE}#rogue-block"
        for i in small_items
    )

    assert c_large.counts["file_opens"] <= (
        c_small.counts["file_opens"] * RATIO + SLACK["file_opens"]
    ), (
        f"_projection_items file_opens grew with unrelated blocks: "
        f"{c_small.counts} -> {c_large.counts}"
    )


def test_h11_fail_closed_when_declaration_root_or_file_unreadable(tmp_path: Path) -> None:
    """Unreadable declaration root or corrupt source declaration fails closed (``None``)."""

    inst, obs, read_at = _build_declared_blocks_world(tmp_path / "fail-closed", 5)
    decl_root = _declaration_root(inst)

    # Case 1a: unreadable & untraversable declaration root (chmod 0o000) -> fail-closed None:
    # tested WITH an actual observed projection marker on source A so ``None`` (fail-closed,
    # no false ``unregistered_projection_block``) is strictly distinguished from ``{}``
    # (which WOULD falsely emit ``unregistered_projection_block`` for the observed marker!).
    os.chmod(decl_root, 0o000)
    try:
        assert next_module._registered_blocks_for_sources(inst, (_H11_OBSERVED_SOURCE,)) is None
        items_000 = _projection_items(
            inst,
            coordinate=inst.accepted_coordinate(),
            evaluation_time=read_at,
            access_profile=_PROFILE,
            observation=obs,
        )
    finally:
        os.chmod(decl_root, 0o700)
    reasons_000 = {i.reason for i in items_000}
    assert "unregistered_projection_block" not in reasons_000, items_000
    assert "projection_marker_invalid" not in reasons_000, items_000

    # Case 1b: execute-only (non-enumerable, chmod 0o100) declaration root -> fail-closed None.
    os.chmod(decl_root, 0o100)
    try:
        assert next_module._registered_blocks_for_sources(inst, (_H11_OBSERVED_SOURCE,)) is None
        items_100 = _projection_items(
            inst,
            coordinate=inst.accepted_coordinate(),
            evaluation_time=read_at,
            access_profile=_PROFILE,
            observation=obs,
        )
    finally:
        os.chmod(decl_root, 0o700)
    reasons_100 = {i.reason for i in items_100}
    assert "unregistered_projection_block" not in reasons_100, items_100
    assert "projection_marker_invalid" not in reasons_100, items_100

    # Case 2: corrupt declaration JSON inside the observed source -> fail-closed None.
    (decl_root / _H11_OBSERVED_SOURCE / "kept-block.json").write_text("{corrupt", encoding="utf-8")
    assert next_module._registered_blocks_for_sources(inst, (_H11_OBSERVED_SOURCE,)) is None
    items_corrupt = _projection_items(
        inst,
        coordinate=inst.accepted_coordinate(),
        evaluation_time=read_at,
        access_profile=_PROFILE,
        observation=obs,
    )
    reasons_corrupt = {i.reason for i in items_corrupt}
    assert "unregistered_projection_block" not in reasons_corrupt
    assert "projection_marker_invalid" not in reasons_corrupt


def test_h8_disabled_upgrades_concurrent_successor_survives(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R1 #1: concurrent reader observing enabled digest A must never delete newer successor B."""

    from cruxible_client.contracts.artifacts import ArtifactIdentity
    from cruxible_client.contracts.procedures.line_specs import line_identity_digest

    work_dir = tmp_path / "concurrent-disabled"
    work_dir.mkdir(parents=True, exist_ok=True)
    inst, _ = seed_write_surface(work_dir)
    line_identity = "Line:race-line"
    line_id = line_identity_digest(ArtifactIdentity(kind="Line", name="race-line"))
    digest_a = "sha256:" + "a" * 64
    digest_b = "sha256:" + "b" * 64
    proc_a = "sha256:" + "1" * 64
    proc_b = "sha256:" + "2" * 64
    since_ts = "2026-09-05T12:00:00.000000Z"

    # Seed line-upgrades state at head with disabled row for digest A.
    line_upgrades.catch_up(inst)
    with line_upgrades._STATE.open(inst) as conn:
        assert conn is not None
        conn.execute(
            "INSERT INTO disabled VALUES(?,?,?,?,?)",
            (line_identity, line_id, digest_a, proc_a, since_ts),
        )

    # Seed dispatch projection with a session proving digest A was enabled.
    with LineDispatchStore(inst).locked() as dispatch:
        session_payload = json.dumps(
            {
                "session_id": "ses-a",
                "line_id": line_id,
                "line_artifact_digest": digest_a,
                "occurrence_epoch": 1,
            }
        )
        dispatch.execute(
            "INSERT INTO sessions VALUES('ses-a',?,1,1,?)",
            (line_id, session_payload),
        )
        dispatch.commit()

    # Simulate a concurrent worker advancing disabled from digest A -> newer successor digest B
    # right after disabled_upgrades checks dispatch sessions for digest A, before its DELETE.
    orig_locked = LineDispatchStore.locked
    interleaved = False

    @contextmanager
    def interleaving_locked(self: LineDispatchStore) -> Iterator[Any]:
        nonlocal interleaved
        with orig_locked(self) as conn:
            yield conn
        if not interleaved:
            interleaved = True
            with line_upgrades._STATE.open(inst) as upgrade_conn:
                assert upgrade_conn is not None
                upgrade_conn.execute(
                    "UPDATE disabled SET digest=?,procedure=? WHERE identity=?",
                    (digest_b, proc_b, line_identity),
                )

    monkeypatch.setattr(LineDispatchStore, "locked", interleaving_locked)
    disabled_upgrades(inst)
    assert interleaved

    # Successor B must survive untouched and still be reported by disabled_upgrades!
    monkeypatch.setattr(LineDispatchStore, "locked", orig_locked)
    assert disabled_upgrades(inst) == ((line_identity, proc_b),)


def test_h1_cover_gaps_disjoint_evaluation_o1_across_unrelated_gaps(tmp_path: Path) -> None:
    """R1 #7: _cover_gaps uses indexed disjoint-interval seeks (O(1) across 10/100/1000 gaps)."""

    import sqlite3

    from cruxible_client.contracts.temporal import format_datetime
    from cruxible_core.exhaust.line_dispatch import _SCHEMA, _utc_microseconds

    def _measure_gaps(gap_count: int) -> tuple[int, int, list[str]]:
        conn = sqlite3.connect(":memory:")
        conn.executescript(_SCHEMA)
        base = datetime(2026, 9, 1, 0, 0, tzinfo=UTC)
        line_id = "sha256:" + "c" * 64
        # Insert gap_count pairwise-disjoint 10-minute gaps spaced 1 hour apart.
        rows = []
        for idx in range(gap_count):
            low = base + timedelta(hours=idx)
            high = low + timedelta(minutes=10)
            rows.append(
                (
                    line_id,
                    1,
                    format_datetime(low),
                    format_datetime(high),
                    _utc_microseconds(low),
                    _utc_microseconds(high),
                )
            )
        conn.executemany("INSERT INTO coverage_gaps VALUES(?,?,?,?,?,?)", rows)
        conn.execute("ANALYZE")

        # Verify EXPLAIN QUERY PLAN uses coverage_gaps_by_line index for both seeks.
        plan = [
            str(r[3])
            for r in conn.execute(
                "EXPLAIN QUERY PLAN "
                "SELECT rowid,since,until,since_us,until_us FROM coverage_gaps "
                "INDEXED BY coverage_gaps_by_line "
                "WHERE line_id=? AND epoch=? AND since_us<? ORDER BY since_us DESC LIMIT 1",
                (line_id, 1, _utc_microseconds(base + timedelta(hours=gap_count + 5))),
            ).fetchall()
        ]

        def _count_cover(since: datetime, until: datetime) -> int:
            steps = [0]

            def tick() -> int:
                steps[0] += 1
                return 0

            conn.set_progress_handler(tick, 1)
            try:
                LineDispatchStore._cover_gaps(conn, line_id, 1, since, until)
            finally:
                conn.set_progress_handler(None, 0)
            return steps[0]

        # Disjoint evaluation AFTER all gaps + disjoint evaluation BEFORE all gaps.
        after_steps = _count_cover(
            base + timedelta(hours=gap_count + 5),
            base + timedelta(hours=gap_count + 6),
        )
        before_steps = _count_cover(
            base - timedelta(hours=2),
            base - timedelta(hours=1),
        )
        assert conn.execute("SELECT count(*) FROM coverage_gaps").fetchone() == (gap_count,)

        # Correctness parity: partially covering gap 0 splits it into [00:00,00:03) & [00:07,00:10).
        LineDispatchStore._cover_gaps(
            conn,
            line_id,
            1,
            base + timedelta(minutes=3),
            base + timedelta(minutes=7),
        )
        assert conn.execute("SELECT count(*) FROM coverage_gaps").fetchone() == (gap_count + 1,)
        first_two = conn.execute(
            "SELECT since,until FROM coverage_gaps INDEXED BY coverage_gaps_by_line "
            "WHERE line_id=? AND epoch=? ORDER BY since_us LIMIT 2",
            (line_id, 1),
        ).fetchall()
        assert first_two == [
            (format_datetime(base), format_datetime(base + timedelta(minutes=3))),
            (
                format_datetime(base + timedelta(minutes=7)),
                format_datetime(base + timedelta(minutes=10)),
            ),
        ]
        conn.close()
        return after_steps, before_steps, plan

    after_10, before_10, plan = _measure_gaps(10)
    after_100, before_100, _ = _measure_gaps(100)
    after_1000, before_1000, _ = _measure_gaps(1000)

    assert any("coverage_gaps_by_line" in line for line in plan), plan
    assert after_1000 <= after_10 * 1.5 + 30, (after_10, after_100, after_1000)
    assert before_1000 <= before_10 * 1.5 + 30, (before_10, before_100, before_1000)
