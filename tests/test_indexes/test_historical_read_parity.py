"""Semantic parity and O(1) scale tests for F1 & F2 historical reads.

Extends ``dev.law/bounded-historical-projection-builds`` coverage across:
1. F1: ``get(CLM-..., detail="summary", at=...)`` and ``detail="dependents"``
   preserving the ``detail="dependents"`` hint for digest-only links to prior
   Claim revisions (both ``predecessor_digest`` and 2+ revisions back, on the
   same Subject AND on another Subject), plus conservative inconclusive-probe
   parity with bounded history lookups (never unbounded ``occurrences``).
2. F2: Consolidated Path B ``get(CLM-..., detail="evidence", at=...)`` across
   unrestricted live evidence, restricted intact withheld Captures, missing and
   corrupt CAS bodies/envelopes on withheld and non-withheld Captures,
   ``prefer_direct_ledger`` notice parity, and typed refusal parity — comparing
   genuine retained MVCC against evicted direct-ledger reads at identical
   pinned ``evaluation_time``, accepted coordinate, compiler revision, and
   ``BodyAccessContext``.
3. Two-size 10x scale verification (4 vs 40 unrelated Subjects/Claims/Captures
   and deeper history) proving BOTH F1 (``detail="summary"``) and F2
   (``detail="evidence"``) stay strictly O(1) bounded in SQL VM steps, Git blob
   reads, CAS body reads, blobs loaded into the ``:memory:`` handle, and zero
   full projection builds.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import pytest

from cruxible_client.contracts.captures import (
    capture_contract_path,
    foreign_source_capture_contract,
    render_capture_contract,
)
from cruxible_client.contracts.cas_contracts import BodyAccessContext
from cruxible_client.contracts.claim_types import (
    claim_type_digest,
    claim_type_path,
    parse_claim_type,
    render_claim_type,
)
from cruxible_client.contracts.claims import (
    ClaimRetirementAttribution,
    claim_artifact_digest,
    claim_path,
    parse_claim,
    render_claim,
)
from cruxible_client.contracts.errors import ProjectionCoordinateError, ReadRefusalError
from cruxible_client.contracts.get_reads import (
    GetClaimCard,
    GetEvidence,
    GetRequest,
    GetSubjectCard,
    GetSubjectEvidence,
)
from cruxible_client.contracts.workspace_advertisement import NOT_ATTACHED_ADVERTISEMENT
from cruxible_client.contracts.write import RetireChange, SectionEvidence, SetChange, WriteRequest
from cruxible_core.runtime.historical_projections import (
    EPHEMERAL_DIR_PREFIX,
    HistoricalProjectionBudget,
    HistoricalProjectionCoordinator,
)
from cruxible_core.runtime.instance import PlaybillInstance
from cruxible_core.runtime.retention import RetentionSettings
from cruxible_core.service.authoring.write_verbs import service_playbill_write
from cruxible_core.service.discovery import blast_radius as blast_radius_mod
from cruxible_core.service.discovery.get import service_playbill_get
from cruxible_core.storage import capture_metadata as cm_mod
from cruxible_core.storage.cas import ContentAddressedBodyStore
from tests.core_support._identity_support import accept_tree
from tests.core_support._write_support import KIND, caller, seed_write_surface
from tests.test_claims.test_claim_retirement import _accept_historical_derivation_tree
from tests.test_service.test_notes import SOURCE, observed

WI1 = f"{KIND}/wi-1"
WI2 = f"{KIND}/wi-2"
WI3 = f"{KIND}/wi-3"
WI4 = f"{KIND}/wi-4"
FIXED_EVAL_TIME = "2026-12-14T12:00:00Z"


@pytest.fixture(autouse=True)
def _no_background_git(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        PlaybillInstance, "advertise_workspace", lambda self: NOT_ATTACHED_ADVERTISEMENT
    )


def _projections(instance: PlaybillInstance) -> Path:
    return instance._validated_paths(instance.root, instance.descriptor.storage)["projections"]


def _write(instance: PlaybillInstance, *changes: Any, because: str = "step") -> Any:
    res = service_playbill_write(
        instance,
        request=WriteRequest(because=because, changes=changes),
        caller=caller(),
    )
    assert res.status == "accepted", res.model_dump(mode="json")
    return res


def _allow_derivation_on_field(instance: PlaybillInstance, field: str) -> None:
    ct_path = claim_type_path(f"{KIND}.{field}")
    ct = parse_claim_type(
        instance.tree_at(instance.accepted_coordinate().git_oid)[ct_path], path=ct_path
    )
    ct_v2 = ct.model_copy(
        update={
            "permitted_roles": ("derivation", "observation"),
            "lifecycle": ct.lifecycle.model_copy(
                update={"predecessor_digest": claim_type_digest(ct).tagged}
            ),
        }
    )
    accept_tree(instance, {ct_path: render_claim_type(ct_v2)}, name=f"allow-derivation-{field}")


def _claim_id_for(instance: PlaybillInstance, subject_ref: str, field: str) -> str:
    card = service_playbill_get(
        instance,
        request=GetRequest(ref=subject_ref, full_ids=True),
        access=BodyAccessContext(principal_id="reader", can_read_body=True),
    ).card
    assert isinstance(card, GetSubjectCard)
    return next(c.claim for c in card.claims if c.predicate == field)


def _attach_digest_only_input(
    instance: PlaybillInstance,
    *,
    dependent_claim_id: str,
    consumed_digest: str,
    retire: bool = False,
) -> None:
    """Update ``dependent_claim_id`` into a digest-only derivation consuming ``consumed_digest``.

    Keeps only non-Claim pins (such as the ClaimType pin) so the link exists ONLY
    via ``backing.input_claim_digests``.
    """
    tree = dict(instance.tree_at(instance.accepted_coordinate().git_oid))
    dep_path = claim_path(dependent_claim_id)
    dep = parse_claim(tree[dep_path], path=dep_path)
    non_claim_pins = tuple(pin for pin in dep.pins if pin.role != "input-claim")
    updated = dep.model_copy(
        update={
            "pins": non_claim_pins,
            "statement": dep.statement.model_copy(update={"role": "derivation"}),
            "backing": dep.backing.model_copy(
                update={
                    "input_claim_digests": (consumed_digest,),
                    "reducer_digest": "sha256:" + "8" * 64,
                }
            ),
            "lifecycle": dep.lifecycle.model_copy(
                update={
                    "state": "live",
                    "predecessor_digest": claim_artifact_digest(dep).tagged,
                }
            ),
        }
    )
    assert not any(pin.role == "input-claim" for pin in updated.pins)
    tree[dep_path] = render_claim(updated)
    _accept_historical_derivation_tree(instance, tree)
    if retire:
        tree_after = dict(instance.tree_at(instance.accepted_coordinate().git_oid))
        live_dep = parse_claim(tree_after[dep_path], path=dep_path)
        retired = live_dep.model_copy(
            update={
                "lifecycle": live_dep.lifecycle.model_copy(
                    update={
                        "state": "retired",
                        "predecessor_digest": claim_artifact_digest(live_dep).tagged,
                    }
                ),
                "retirement": ClaimRetirementAttribution(reason="was-rescinded"),
            }
        )
        tree_after[dep_path] = render_claim(retired)
        _accept_historical_derivation_tree(instance, tree_after)


def _has_dependents_hint(card: GetClaimCard) -> bool:
    return any('detail="dependents"' in step or "detail='dependents'" in step for step in card.next)


def _clear_read_memos(instance: PlaybillInstance) -> None:
    instance._blob_bytes_memo.clear()
    instance.claim_law_memo.clear()
    instance.query_vocabulary_memo.clear()
    instance.parsed_claim_memo.clear()
    instance.admission_artifact_memo.clear()


def _clear_all_cold_caches(instance: PlaybillInstance) -> None:
    """Clear instance memos plus ALL THREE process-level verdict/envelope caches."""
    from cruxible_core.service.discovery.claim_status import reset_claim_resolution_memo
    from cruxible_core.service.evidence import evidence as evidence_mod

    _clear_read_memos(instance)
    cm_mod._ENVELOPES.clear()
    evidence_mod._AVAILABILITY_MEMO.clear()
    reset_claim_resolution_memo(slots=True)


def test_f1_prior_revision_dependents_hint_and_dependents_detail_parity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F1 parity: retained MVCC vs evicted direct-ledger on prior-revision digest-only dependents.

    Verifies:
    1. Live dependent on ANOTHER Subject consuming ``predecessor_digest`` (rev 1 when Claim is at
       rev 2) preserves the ``detail="dependents"`` hint and ``detail="dependents"`` result.
    2. Live dependent on ANOTHER Subject consuming a 3-revisions-back digest (rev 1 when Claim is
       at rev 4) preserves the ``detail="dependents"`` hint and ``detail="dependents"`` result.
    3. Live dependent on the SAME Subject consuming a prior digest preserves the hint identically.
    4. Claim revised 4 times with ONLY a retired digest-only dependent on another Subject omits
       the hint on both retained MVCC and evicted direct-ledger.
    5. Conservative inconclusive-probe parity: when prior-digest history exceeds
       ``_MAX_PRIOR_DIGESTS``, both retained MVCC and evicted direct-ledger preserve the
       ``detail="dependents"`` hint using only bounded ``recent_digests_by_path`` (never an
       unbounded ``HistoryReader.occurrences`` walk).
    """
    from cruxible_core.indexes.history.history_index import HistoryReader

    inst, _owner = seed_write_surface(tmp_path)
    inst.retention = RetentionSettings(generations=2)
    access = BodyAccessContext(principal_id="reader", can_read_body=True)

    _allow_derivation_on_field(inst, "title")
    _allow_derivation_on_field(inst, "status")

    # Seed:
    # - root_other (wi-1#title): live digest-only dependent on ANOTHER Subject (wi-2)
    # - root_same  (wi-3#title): live digest-only dependent on the SAME Subject (wi-3)
    # - root_nodep (wi-4#title): retired digest-only dependent on wi-2
    _write(
        inst,
        SetChange(subject=WI1, field="title", value="root-other-v1"),
        SetChange(subject=WI2, field="title", value="dep-other-init"),
        SetChange(subject=WI2, field="status", value="blocked"),
        SetChange(subject=WI3, field="title", value="root-same-v1"),
        SetChange(subject=WI3, field="status", value="ready"),
        SetChange(subject=WI4, field="title", value="root-nodep-v1"),
    )
    root_other_id = _claim_id_for(inst, WI1, "title")
    dep_other_id = _claim_id_for(inst, WI2, "title")
    dep_retired_id = _claim_id_for(inst, WI2, "status")
    root_same_id = _claim_id_for(inst, WI3, "title")
    dep_same_id = _claim_id_for(inst, WI3, "status")
    root_nodep_id = _claim_id_for(inst, WI4, "title")

    tree_v1 = inst.tree_at(inst.accepted_coordinate().git_oid)
    root_other_v1_digest = claim_artifact_digest(
        parse_claim(tree_v1[claim_path(root_other_id)], path=claim_path(root_other_id))
    ).tagged
    root_same_v1_digest = claim_artifact_digest(
        parse_claim(tree_v1[claim_path(root_same_id)], path=claim_path(root_same_id))
    ).tagged
    root_nodep_v1_digest = claim_artifact_digest(
        parse_claim(tree_v1[claim_path(root_nodep_id)], path=claim_path(root_nodep_id))
    ).tagged

    # Create digest-only links (NO pins!):
    # - dep_other_id   (on WI2) -> root_other_v1_digest (on WI1) [cross-Subject ONLY!]
    # - dep_same_id    (on WI3) -> root_same_v1_digest  (on WI3) [same-Subject ONLY!]
    # - dep_retired_id (on WI2, retired) -> root_nodep_v1_digest (on WI4)
    _attach_digest_only_input(
        inst, dependent_claim_id=dep_other_id, consumed_digest=root_other_v1_digest
    )
    _attach_digest_only_input(
        inst, dependent_claim_id=dep_same_id, consumed_digest=root_same_v1_digest
    )
    _attach_digest_only_input(
        inst,
        dependent_claim_id=dep_retired_id,
        consumed_digest=root_nodep_v1_digest,
        retire=True,
    )

    # Revise roots to revision 2 (predecessor_digest == v1 digest).
    _write(
        inst,
        SetChange(subject=WI1, field="title", value="root-other-v2"),
        SetChange(subject=WI3, field="title", value="root-same-v2"),
        SetChange(subject=WI4, field="title", value="root-nodep-v2"),
    )
    coord_rev2 = inst.accepted_coordinate()
    assert inst.has_retained_projection(coord_rev2)

    # Capture GENUINE RETAINED MVCC baselines at coord_rev2 (0 builds).
    ret_before = inst.historical_projections.stats()
    ret_rev2_summary = service_playbill_get(
        inst,
        request=GetRequest(
            ref=root_other_id,
            detail="summary",
            at=coord_rev2.git_oid,
            evaluation_time=FIXED_EVAL_TIME,
            full_coordinate=True,
            full_ids=True,
        ),
        access=access,
    )
    ret_rev2_deps = service_playbill_get(
        inst,
        request=GetRequest(
            ref=root_other_id,
            detail="dependents",
            at=coord_rev2.git_oid,
            evaluation_time=FIXED_EVAL_TIME,
            full_coordinate=True,
            full_ids=True,
        ),
        access=access,
    )
    ret_rev2_same_summary = service_playbill_get(
        inst,
        request=GetRequest(
            ref=root_same_id,
            detail="summary",
            at=coord_rev2.git_oid,
            evaluation_time=FIXED_EVAL_TIME,
            full_coordinate=True,
            full_ids=True,
        ),
        access=access,
    )
    assert inst.historical_projections.stats().builds_started == ret_before.builds_started
    assert isinstance(ret_rev2_summary.card, GetClaimCard)
    assert _has_dependents_hint(ret_rev2_summary.card), (
        f"Expected dependents hint on retained rev-2 card: {ret_rev2_summary.card.next}"
    )
    assert ret_rev2_deps.dependents is not None
    assert [d.claim for d in ret_rev2_deps.dependents.dependents] == [dep_other_id]
    assert isinstance(ret_rev2_same_summary.card, GetClaimCard)
    assert _has_dependents_hint(ret_rev2_same_summary.card)

    # Revise roots to revision 3 and revision 4 so v1 digest is 3 revisions back (> predecessor).
    _write(
        inst,
        SetChange(subject=WI1, field="title", value="root-other-v3"),
        SetChange(subject=WI3, field="title", value="root-same-v3"),
        SetChange(subject=WI4, field="title", value="root-nodep-v3"),
    )
    _write(
        inst,
        SetChange(subject=WI1, field="title", value="root-other-v4"),
        SetChange(subject=WI3, field="title", value="root-same-v4"),
        SetChange(subject=WI4, field="title", value="root-nodep-v4"),
    )
    coord_rev4 = inst.accepted_coordinate()
    assert inst.has_retained_projection(coord_rev4)

    # Capture GENUINE RETAINED MVCC baselines at coord_rev4 (positive, negative, inconclusive).
    ret_rev4_other_summary = service_playbill_get(
        inst,
        request=GetRequest(
            ref=root_other_id,
            detail="summary",
            at=coord_rev4.git_oid,
            evaluation_time=FIXED_EVAL_TIME,
            full_coordinate=True,
            full_ids=True,
        ),
        access=access,
    )
    ret_rev4_other_deps = service_playbill_get(
        inst,
        request=GetRequest(
            ref=root_other_id,
            detail="dependents",
            at=coord_rev4.git_oid,
            evaluation_time=FIXED_EVAL_TIME,
            full_coordinate=True,
            full_ids=True,
        ),
        access=access,
    )
    ret_rev4_same_summary = service_playbill_get(
        inst,
        request=GetRequest(
            ref=root_same_id,
            detail="summary",
            at=coord_rev4.git_oid,
            evaluation_time=FIXED_EVAL_TIME,
            full_coordinate=True,
            full_ids=True,
        ),
        access=access,
    )
    ret_rev4_same_deps = service_playbill_get(
        inst,
        request=GetRequest(
            ref=root_same_id,
            detail="dependents",
            at=coord_rev4.git_oid,
            evaluation_time=FIXED_EVAL_TIME,
            full_coordinate=True,
            full_ids=True,
        ),
        access=access,
    )
    ret_rev4_nodep_summary = service_playbill_get(
        inst,
        request=GetRequest(
            ref=root_nodep_id,
            detail="summary",
            at=coord_rev4.git_oid,
            evaluation_time=FIXED_EVAL_TIME,
            full_coordinate=True,
            full_ids=True,
        ),
        access=access,
    )
    assert isinstance(ret_rev4_other_summary.card, GetClaimCard)
    assert _has_dependents_hint(ret_rev4_other_summary.card)
    assert ret_rev4_other_deps.dependents is not None
    assert [d.claim for d in ret_rev4_other_deps.dependents.dependents] == [dep_other_id]
    assert isinstance(ret_rev4_same_summary.card, GetClaimCard)
    assert _has_dependents_hint(ret_rev4_same_summary.card)
    assert ret_rev4_same_deps.dependents is not None
    assert [d.claim for d in ret_rev4_same_deps.dependents.dependents] == [dep_same_id]
    assert isinstance(ret_rev4_nodep_summary.card, GetClaimCard)
    assert not _has_dependents_hint(ret_rev4_nodep_summary.card)

    # Conservative inconclusive-probe baseline on retained MVCC: cap prior digests to 2 on a
    # 4-revision Claim with 0 live dependents -> truncated=True -> hint MUST be preserved!
    with monkeypatch.context() as patch:
        patch.setattr(blast_radius_mod, "_MAX_PRIOR_DIGESTS", 2)
        ret_rev4_inconclusive = service_playbill_get(
            inst,
            request=GetRequest(
                ref=root_nodep_id,
                detail="summary",
                at=coord_rev4.git_oid,
                evaluation_time=FIXED_EVAL_TIME,
                full_coordinate=True,
                full_ids=True,
            ),
            access=access,
        )
    assert isinstance(ret_rev4_inconclusive.card, GetClaimCard)
    assert _has_dependents_hint(ret_rev4_inconclusive.card)

    # Advance unrelated generations and evict BOTH coord_rev2 and coord_rev4.
    for step in range(4):
        _write(inst, SetChange(subject=f"{KIND}/wi-advance", field="title", value=f"adv-{step}"))
    inst.evict_projection_pieces()
    assert not inst.has_retained_projection(coord_rev2)
    assert not inst.has_retained_projection(coord_rev4)
    with inst.accepted_history_reader():
        pass

    # Forbid unbounded HistoryReader.occurrences during Claim summary reads!
    orig_occurrences = HistoryReader.occurrences

    def _forbid_occurrences(self: HistoryReader, identity: str) -> Any:
        if identity.startswith("Claim:"):
            raise AssertionError(
                f"Unbounded HistoryReader.occurrences({identity}) must not be called on Claim reads"
            )
        return orig_occurrences(self, identity)

    # 1. Default production routing on evicted coord_rev2 & coord_rev4: 0 builds for summaries!
    with monkeypatch.context() as patch:
        patch.setattr(HistoryReader, "occurrences", _forbid_occurrences)
        before = inst.historical_projections.stats()
        _clear_read_memos(inst)
        ev_rev2_summary = service_playbill_get(
            inst,
            request=GetRequest(
                ref=root_other_id,
                detail="summary",
                at=coord_rev2.git_oid,
                evaluation_time=FIXED_EVAL_TIME,
                full_coordinate=True,
                full_ids=True,
            ),
            access=access,
        )
        _clear_read_memos(inst)
        ev_rev2_same_summary = service_playbill_get(
            inst,
            request=GetRequest(
                ref=root_same_id,
                detail="summary",
                at=coord_rev2.git_oid,
                evaluation_time=FIXED_EVAL_TIME,
                full_coordinate=True,
                full_ids=True,
            ),
            access=access,
        )
        _clear_read_memos(inst)
        ev_rev4_other_summary = service_playbill_get(
            inst,
            request=GetRequest(
                ref=root_other_id,
                detail="summary",
                at=coord_rev4.git_oid,
                evaluation_time=FIXED_EVAL_TIME,
                full_coordinate=True,
                full_ids=True,
            ),
            access=access,
        )
        _clear_read_memos(inst)
        ev_rev4_same_summary = service_playbill_get(
            inst,
            request=GetRequest(
                ref=root_same_id,
                detail="summary",
                at=coord_rev4.git_oid,
                evaluation_time=FIXED_EVAL_TIME,
                full_coordinate=True,
                full_ids=True,
            ),
            access=access,
        )
        _clear_read_memos(inst)
        ev_rev4_nodep_summary = service_playbill_get(
            inst,
            request=GetRequest(
                ref=root_nodep_id,
                detail="summary",
                at=coord_rev4.git_oid,
                evaluation_time=FIXED_EVAL_TIME,
                full_coordinate=True,
                full_ids=True,
            ),
            access=access,
        )
        after = inst.historical_projections.stats()

    assert after.builds_started - before.builds_started == 0
    assert after.total_temp_bytes == 0
    assert ev_rev2_summary.model_dump(mode="json") == ret_rev2_summary.model_dump(mode="json")
    assert ev_rev2_same_summary.model_dump(mode="json") == ret_rev2_same_summary.model_dump(
        mode="json"
    )
    assert ev_rev4_other_summary.model_dump(mode="json") == ret_rev4_other_summary.model_dump(
        mode="json"
    )
    assert ev_rev4_same_summary.model_dump(mode="json") == ret_rev4_same_summary.model_dump(
        mode="json"
    )
    assert ev_rev4_nodep_summary.model_dump(mode="json") == ret_rev4_nodep_summary.model_dump(
        mode="json"
    )

    # 2. Conservative inconclusive-probe parity on evicted direct-ledger (0 builds, bounded probe!).
    with monkeypatch.context() as patch:
        patch.setattr(HistoryReader, "occurrences", _forbid_occurrences)
        patch.setattr(blast_radius_mod, "_MAX_PRIOR_DIGESTS", 2)
        before_inc = inst.historical_projections.stats()
        _clear_read_memos(inst)
        ev_rev4_inconclusive = service_playbill_get(
            inst,
            request=GetRequest(
                ref=root_nodep_id,
                detail="summary",
                at=coord_rev4.git_oid,
                evaluation_time=FIXED_EVAL_TIME,
                full_coordinate=True,
                full_ids=True,
            ),
            access=access,
        )
        after_inc = inst.historical_projections.stats()
    assert after_inc.builds_started - before_inc.builds_started == 0
    assert ev_rev4_inconclusive.model_dump(mode="json") == ret_rev4_inconclusive.model_dump(
        mode="json"
    )

    # 3. `detail="dependents"` parity on evicted coordinates under both preferred direct-ledger
    #    (0 builds) and default ephemeral routing.
    pref_mgr = HistoricalProjectionCoordinator(
        budget=HistoricalProjectionBudget(prefer_direct_ledger=True, cache_max_bytes=0)
    )
    inst.set_historical_projection_coordinator(pref_mgr)
    ev_rev2_deps_direct = service_playbill_get(
        inst,
        request=GetRequest(
            ref=root_other_id,
            detail="dependents",
            at=coord_rev2.git_oid,
            evaluation_time=FIXED_EVAL_TIME,
            full_coordinate=True,
            full_ids=True,
        ),
        access=access,
    )
    ev_rev4_deps_direct = service_playbill_get(
        inst,
        request=GetRequest(
            ref=root_other_id,
            detail="dependents",
            at=coord_rev4.git_oid,
            evaluation_time=FIXED_EVAL_TIME,
            full_coordinate=True,
            full_ids=True,
        ),
        access=access,
    )
    ev_rev4_same_deps_direct = service_playbill_get(
        inst,
        request=GetRequest(
            ref=root_same_id,
            detail="dependents",
            at=coord_rev4.git_oid,
            evaluation_time=FIXED_EVAL_TIME,
            full_coordinate=True,
            full_ids=True,
        ),
        access=access,
    )
    assert pref_mgr.stats().builds_started == 0
    assert ev_rev2_deps_direct.model_dump(
        mode="json", exclude={"notices"}
    ) == ret_rev2_deps.model_dump(mode="json", exclude={"notices"})
    assert ev_rev4_deps_direct.model_dump(
        mode="json", exclude={"notices"}
    ) == ret_rev4_other_deps.model_dump(mode="json", exclude={"notices"})
    assert ev_rev4_same_deps_direct.model_dump(
        mode="json", exclude={"notices"}
    ) == ret_rev4_same_deps.model_dump(mode="json", exclude={"notices"})
    assert any("direct ledger" in n for n in ev_rev2_deps_direct.notices)
    assert any("direct ledger" in n for n in ev_rev4_deps_direct.notices)
    assert any("direct ledger" in n for n in ev_rev4_same_deps_direct.notices)


@pytest.mark.parametrize("damage", ("missing", "corrupt"))
def test_f2_evidence_parity_retained_vs_evicted_across_access_damage_and_notices(
    tmp_path: Path,
    damage: str,
) -> None:
    """F2 parity: consolidated Path B ``detail="evidence"`` vs genuine retained MVCC.

    Compares genuine retained MVCC (captured before eviction) against evicted
    direct-ledger at identical pinned ``evaluation_time``, accepted coordinate,
    compiler revision, and ``BodyAccessContext`` across:
    (a) unrestricted access with intact live evidence,
    (b) restricted access with intact withheld Capture,
    (c) restricted access with missing/corrupt CAS observed body AND missing/corrupt
        Capture envelope (confirming withheld metadata row is never dropped on damaged
        body and never crashes on damaged envelope),
    (d) unrestricted access with missing/corrupt CAS observed body AND missing/corrupt
        Capture envelope (explicit unavailability parity),
    (e) ``prefer_direct_ledger`` notice parity and typed refusal parity.
    """
    inst, _owner = seed_write_surface(tmp_path)
    inst.retention = RetentionSettings(generations=2)
    assert inst._historical_projections is None

    sealed = foreign_source_capture_contract(SOURCE).model_copy(
        update={"body_access": "restricted"}
    )
    accept_tree(
        inst,
        {capture_contract_path(sealed.identity.name): render_capture_contract(sealed)},
        name=f"sealed-{damage}",
    )
    _write(
        inst,
        SetChange(
            subject=WI1,
            field="status",
            value="ready",
            evidence=SectionEvidence(
                file=SOURCE,
                section=("Reason",),
                observation=observed(b"# Reason\nWithheldParitySecret\n", ("Reason",)),
            ),
        ),
        because="Seed restricted Claim for F2 parity.",
    )
    target_coord = inst.accepted_coordinate()
    assert inst.has_retained_projection(target_coord)

    keyholder = BodyAccessContext(
        principal_id="keyholder", can_read_body=True, can_read_restricted=True
    )
    unprivileged = BodyAccessContext(
        principal_id="reader", can_read_body=True, can_read_restricted=False
    )

    claim_id = _claim_id_for(inst, WI1, "status")
    with inst.bind_accepted_projection(target_coord, allow_historical_build=True) as proj:
        claim_obj = proj.typed.source(f"Claim:{claim_id}")
    cap_digest = claim_obj.backing.capture_digests[0]
    env = cm_mod.capture_envelope(inst.body_store(), cap_digest, access=keyholder)
    body_digest = env.commitment.digest

    def _get_ev(acc: BodyAccessContext) -> Any:
        return service_playbill_get(
            inst,
            request=GetRequest(
                ref=claim_id,
                detail="evidence",
                at=target_coord.git_oid,
                evaluation_time=FIXED_EVAL_TIME,
                full_coordinate=True,
                full_ids=True,
            ),
            access=acc,
        )

    def _get_subj_ev(acc: BodyAccessContext) -> Any:
        return service_playbill_get(
            inst,
            request=GetRequest(
                ref=WI1,
                detail="evidence",
                at=target_coord.git_oid,
                evaluation_time=FIXED_EVAL_TIME,
                full_coordinate=True,
                full_ids=True,
            ),
            access=acc,
        )

    store = inst.body_store()
    body_path = store._path(body_digest)
    cap_path = store._path(cap_digest)
    orig_body = body_path.read_bytes()
    orig_cap = cap_path.read_bytes()

    def _apply_damage(path: Path) -> None:
        if damage == "missing":
            path.unlink()
        else:
            path.write_bytes(b"corrupt-bytes")

    # --- Capture GENUINE RETAINED MVCC baselines across (a)-(d) ---
    ret_before = inst.historical_projections.stats()
    # (a) Unrestricted intact & (b) Restricted intact
    ret_intact_priv = _get_ev(keyholder)
    ret_intact_unpriv = _get_ev(unprivileged)
    assert isinstance(ret_intact_priv.evidence, GetEvidence)
    assert isinstance(ret_intact_unpriv.evidence, GetEvidence)
    assert len(ret_intact_priv.evidence.captures) == 1
    assert ret_intact_priv.evidence.captures[0].passage is not None
    assert "WithheldParitySecret" in ret_intact_priv.evidence.captures[0].passage
    assert ret_intact_priv.evidence.captures[0].byte_length == len(orig_body)
    assert len(ret_intact_unpriv.evidence.captures) == 1
    assert ret_intact_unpriv.evidence.captures[0].passage is None
    assert ret_intact_unpriv.evidence.captures[0].byte_length is None

    # (c1)/(d1) Missing or corrupt OBSERVED CONTENT BODY (`body_digest`)
    _apply_damage(body_path)
    assert store.availability(body_digest) == damage
    ret_body_dmg_unpriv = _get_ev(unprivileged)
    ret_body_dmg_priv = _get_ev(keyholder)
    assert isinstance(ret_body_dmg_unpriv.evidence, GetEvidence)
    assert isinstance(ret_body_dmg_priv.evidence, GetEvidence)
    assert len(ret_body_dmg_unpriv.evidence.captures) == 1
    assert ret_body_dmg_unpriv.evidence.captures[0].passage is None
    assert ret_body_dmg_unpriv.evidence.captures[0].byte_length is None
    assert len(ret_body_dmg_priv.evidence.captures) == 1
    assert ret_body_dmg_priv.evidence.captures[0].passage is None
    assert ret_body_dmg_priv.evidence.captures[0].byte_length == len(orig_body)
    body_path.write_bytes(orig_body)
    assert store.availability(body_digest) == "present"

    # (c2)/(d2) Missing or corrupt CAPTURE ENVELOPE (`cap_digest`) + recorded damage
    _apply_damage(cap_path)
    assert store.availability(cap_digest) == damage
    cm_mod._ENVELOPES.clear()
    ret_cap_dmg_unpriv = _get_ev(unprivileged)
    ret_cap_dmg_priv = _get_ev(keyholder)
    ret_cap_dmg_subj_unpriv = _get_subj_ev(unprivileged)
    ret_cap_dmg_subj_priv = _get_subj_ev(keyholder)
    assert isinstance(ret_cap_dmg_unpriv.evidence, GetEvidence)
    assert ret_cap_dmg_unpriv.evidence.captures == ret_intact_unpriv.evidence.captures, (
        "Withheld Capture metadata row must be preserved even when its CAS envelope is damaged"
    )
    assert isinstance(ret_cap_dmg_priv.evidence, GetEvidence)
    assert ret_cap_dmg_priv.evidence.captures == ()
    assert isinstance(ret_cap_dmg_subj_unpriv.evidence, GetSubjectEvidence)
    assert any(
        c.digest == cap_digest and c.withheld is True
        for c in ret_cap_dmg_subj_unpriv.evidence.captures
    )
    cap_path.write_bytes(orig_cap)
    assert store.availability(cap_digest) == "present"
    assert inst.historical_projections.stats().builds_started == ret_before.builds_started

    # --- Advance generations and evict target_coord ---
    for step in range(4):
        _write(inst, SetChange(subject=WI1, field="title", value=f"evict-f2-{step}"))
    inst.evict_projection_pieces()
    assert not inst.has_retained_projection(target_coord)
    with inst.accepted_history_reader():
        pass

    # --- Verify EVICTED DIRECT-LEDGER (Path B) parity across (a)-(d) with ZERO builds ---
    before = inst.historical_projections.stats()
    # (a) Unrestricted intact & (b) Restricted intact
    _clear_read_memos(inst)
    cm_mod._ENVELOPES.clear()
    ev_intact_priv = _get_ev(keyholder)
    _clear_read_memos(inst)
    cm_mod._ENVELOPES.clear()
    ev_intact_unpriv = _get_ev(unprivileged)
    assert ev_intact_priv.model_dump(mode="json") == ret_intact_priv.model_dump(mode="json")
    assert ev_intact_unpriv.model_dump(mode="json") == ret_intact_unpriv.model_dump(mode="json")

    # (c1)/(d1) Missing or corrupt OBSERVED CONTENT BODY (`body_digest`)
    _apply_damage(body_path)
    assert store.availability(body_digest) == damage
    try:
        _clear_read_memos(inst)
        cm_mod._ENVELOPES.clear()
        ev_body_dmg_unpriv = _get_ev(unprivileged)
        _clear_read_memos(inst)
        cm_mod._ENVELOPES.clear()
        ev_body_dmg_priv = _get_ev(keyholder)
    finally:
        body_path.write_bytes(orig_body)
        assert store.availability(body_digest) == "present"
    assert ev_body_dmg_unpriv.model_dump(mode="json") == ret_body_dmg_unpriv.model_dump(mode="json")
    assert ev_body_dmg_priv.model_dump(mode="json") == ret_body_dmg_priv.model_dump(mode="json")

    # (c3) Unrecorded Capture envelope damage on disk while `_ENVELOPES` metadata is warm:
    #      evicted direct-ledger still renders withheld metadata identically to retained MVCC!
    cm_mod.capture_envelope(store, cap_digest, access=keyholder)
    _apply_damage(cap_path)
    try:
        _clear_read_memos(inst)
        ev_warm_cap_unpriv = _get_ev(unprivileged)
    finally:
        cap_path.write_bytes(orig_cap)
    assert ev_warm_cap_unpriv.model_dump(mode="json") == ret_intact_unpriv.model_dump(mode="json")

    # (c2)/(d2) Recorded Capture envelope damage (`store.availability(cap_digest)`):
    #           zero CasError crash, exact parity on Claim evidence and Subject evidence!
    _apply_damage(cap_path)
    assert store.availability(cap_digest) == damage
    cm_mod._ENVELOPES.clear()
    try:
        _clear_read_memos(inst)
        ev_cap_dmg_unpriv = _get_ev(unprivileged)
        _clear_read_memos(inst)
        ev_cap_dmg_priv = _get_ev(keyholder)
        _clear_read_memos(inst)
        ev_cap_dmg_subj_unpriv = _get_subj_ev(unprivileged)
        _clear_read_memos(inst)
        ev_cap_dmg_subj_priv = _get_subj_ev(keyholder)
    finally:
        cap_path.write_bytes(orig_cap)
        assert store.availability(cap_digest) == "present"

    assert ev_cap_dmg_unpriv.model_dump(mode="json") == ret_cap_dmg_unpriv.model_dump(mode="json")
    assert ev_cap_dmg_priv.model_dump(mode="json") == ret_cap_dmg_priv.model_dump(mode="json")
    assert ev_cap_dmg_subj_unpriv.model_dump(mode="json") == ret_cap_dmg_subj_unpriv.model_dump(
        mode="json"
    )
    assert ev_cap_dmg_subj_priv.model_dump(mode="json") == ret_cap_dmg_subj_priv.model_dump(
        mode="json"
    )

    after = inst.historical_projections.stats()
    assert after.builds_started - before.builds_started == 0
    assert after.total_temp_bytes == 0
    assert list(_projections(inst).glob(f"{EPHEMERAL_DIR_PREFIX}*")) == []

    # (e) `prefer_direct_ledger=True` notice parity & typed refusal parity (0 builds!)
    pref_mgr = HistoricalProjectionCoordinator(
        budget=HistoricalProjectionBudget(prefer_direct_ledger=True, cache_max_bytes=0)
    )
    inst.set_historical_projection_coordinator(pref_mgr)
    pref_ev = _get_ev(unprivileged)
    pref_sum = service_playbill_get(
        inst,
        request=GetRequest(
            ref=claim_id,
            detail="summary",
            at=target_coord.git_oid,
            evaluation_time=FIXED_EVAL_TIME,
            full_coordinate=True,
            full_ids=True,
        ),
        access=unprivileged,
    )
    assert pref_mgr.stats().builds_started == 0
    assert pref_ev.notices, (
        "prefer_direct_ledger must emit direct_ledger_preferred notice on evidence"
    )
    assert pref_ev.notices == pref_sum.notices
    assert any("direct ledger" in n for n in pref_ev.notices)
    assert pref_ev.model_dump(mode="json", exclude={"notices"}) == ret_intact_unpriv.model_dump(
        mode="json", exclude={"notices"}
    )

    # Typed refusal parity on unknown Claim ID and unknown coordinate.
    with pytest.raises(ReadRefusalError) as missing_exc:
        service_playbill_get(
            inst,
            request=GetRequest(
                ref="CLM-" + "0" * 32,
                detail="evidence",
                at=target_coord.git_oid,
                evaluation_time=FIXED_EVAL_TIME,
            ),
            access=unprivileged,
        )
    assert missing_exc.value.error_code == "cruxible.get.ref_not_found"
    assert missing_exc.value.http_status == 404
    with pytest.raises((ReadRefusalError, ProjectionCoordinateError)):
        service_playbill_get(
            inst,
            request=GetRequest(
                ref=claim_id,
                detail="evidence",
                at="0" * 40,
                evaluation_time=FIXED_EVAL_TIME,
            ),
            access=unprivileged,
        )
    assert pref_mgr.stats().builds_started == 0


def test_f1_and_f2_two_size_o1_bounded_work_across_10x_scale(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two-size (10x) scale guard proving BOTH F1 summary and F2 evidence stay O(1) bounded.

    Measures across small (4 unrelated subjects/captures) vs 10x larger (40 unrelated
    subjects/captures and deeper history):
    - SQL VM steps (across both the throwaway ``:memory:`` handle and ``history.sqlite3``),
    - Git blob reads (OIDs & bytes),
    - CAS body reads (count & bytes),
    - blobs loaded into the ``:memory:`` handle (``len(_direct_ledger_sources)``),
    - zero full projection builds and zero temporary disk bytes.
    """
    from cruxible_core.ledger.git import GitLedger
    from cruxible_core.runtime import direct_ledger as dl_mod

    access = BodyAccessContext(principal_id="reader", can_read_body=True)

    def _measure_world(
        subdir: str, *, unrelated_count: int, extra_generations: int
    ) -> dict[str, dict[str, int]]:
        work_dir = tmp_path / subdir
        work_dir.mkdir(parents=True)
        inst, _owner = seed_write_surface(work_dir)
        inst.retention = RetentionSettings(generations=2)
        assert inst._historical_projections is None

        open_contract = foreign_source_capture_contract(SOURCE).model_copy(
            update={"body_access": "open"}
        )
        accept_tree(
            inst,
            {
                capture_contract_path(open_contract.identity.name): render_capture_contract(
                    open_contract
                )
            },
            name=f"open-scale-{subdir}",
        )
        _allow_derivation_on_field(inst, "title")

        # Seed fixed target Claims in their own bounded ChangeSet (size-invariant across scales).
        _write(
            inst,
            SetChange(subject=WI1, field="title", value="f1-root-v1"),
            SetChange(
                subject=WI1,
                field="status",
                value="ready",
                evidence=SectionEvidence(
                    file=SOURCE,
                    section=("Reason",),
                    observation=observed(b"# Reason\nScaleTargetPassage\n", ("Reason",)),
                ),
            ),
            SetChange(subject=WI2, field="title", value="f1-dep-init"),
            because="Seed fixed F1+F2 target Claims.",
        )
        f1_root_id = _claim_id_for(inst, WI1, "title")
        f2_ev_id = _claim_id_for(inst, WI1, "status")
        f1_dep_id = _claim_id_for(inst, WI2, "title")

        tree_v1 = inst.tree_at(inst.accepted_coordinate().git_oid)
        f1_root_v1_digest = claim_artifact_digest(
            parse_claim(tree_v1[claim_path(f1_root_id)], path=claim_path(f1_root_id))
        ).tagged
        _attach_digest_only_input(
            inst, dependent_claim_id=f1_dep_id, consumed_digest=f1_root_v1_digest
        )
        _write(inst, SetChange(subject=WI1, field="title", value="f1-root-v2"))
        _write(inst, SetChange(subject=WI1, field="title", value="f1-root-v3"))

        # Seed scaling unrelated population: 10x more Subjects, Claims, AND cited Captures.
        bg_changes: list[Any] = []
        for idx in range(unrelated_count):
            ref = f"{KIND}/bg-{idx:03d}"
            bg_changes.append(SetChange(subject=ref, field="title", value=f"bg-title-{idx:03d}"))
            bg_changes.append(
                SetChange(
                    subject=ref,
                    field="status",
                    value="ready" if idx % 2 == 0 else "blocked",
                    evidence=SectionEvidence(
                        file=SOURCE,
                        section=("Detail",),
                        observation=observed(
                            f"# Detail\nUnrelatedCapture-{idx:03d}\n".encode(), ("Detail",)
                        ),
                    ),
                )
            )
        _write(inst, *bg_changes, because=f"Seed {unrelated_count} unrelated subjects + captures.")
        evicted = inst.accepted_coordinate()

        # Advance history past retention and evict.
        for step in range(extra_generations):
            _write(inst, SetChange(subject=f"{KIND}/bg-000", field="title", value=f"later-{step}"))
        inst.evict_projection_pieces()
        inst._accepted_history_index.close()
        inst = PlaybillInstance.open(inst.root, trust_root=inst.trust_root)
        inst.retention = RetentionSettings(generations=2)
        assert not inst.has_retained_projection(evicted)
        with inst.accepted_history_reader():
            pass

        counters: dict[str, int] = {
            "vm_steps": 0,
            "git_blob_oids": 0,
            "git_blob_bytes": 0,
            "cas_reads": 0,
            "cas_bytes": 0,
            "handle_blobs": 0,
            "builds_started": 0,
            "temp_bytes": 0,
        }
        orig_connect = sqlite3.connect
        orig_read_blobs = GitLedger.read_blobs
        orig_cas = ContentAddressedBodyStore._verified_bytes
        orig_build = dl_mod._build_scoped_in_memory_handle

        def _tick() -> int:
            counters["vm_steps"] += 1
            return 0

        def _tracing_connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
            conn = orig_connect(*args, **kwargs)
            conn.set_progress_handler(_tick, 1)
            return conn

        def _counting_read_blobs(self: GitLedger, oids: Any) -> dict[str, bytes]:
            res = orig_read_blobs(self, oids)
            counters["git_blob_oids"] += len(res)
            counters["git_blob_bytes"] += sum(len(v) for v in res.values())
            return res

        def _counting_cas(
            self: ContentAddressedBodyStore, digest: str, *args: Any, **kwargs: Any
        ) -> bytes:
            raw = orig_cas(self, digest, *args, **kwargs)
            counters["cas_reads"] += 1
            counters["cas_bytes"] += len(raw)
            return raw

        def _counting_build(*args: Any, **kwargs: Any) -> Any:
            handle, notice = orig_build(*args, **kwargs)
            counters["handle_blobs"] += len(getattr(handle, "_direct_ledger_sources", ()))
            return handle, notice

        # Attach progress handler to the already-open resident history connection too.
        with inst.accepted_history_reader() as hr:
            hist_conn = hr._connection

        results: dict[str, dict[str, int]] = {}
        try:
            with monkeypatch.context() as patch:
                patch.setattr(sqlite3, "connect", _tracing_connect)
                patch.setattr(GitLedger, "read_blobs", _counting_read_blobs)
                patch.setattr(ContentAddressedBodyStore, "_verified_bytes", _counting_cas)
                patch.setattr(dl_mod, "_build_scoped_in_memory_handle", _counting_build)
                hist_conn.set_progress_handler(_tick, 1)
                try:
                    for label, req in (
                        (
                            "f1_summary",
                            GetRequest(
                                ref=f1_root_id,
                                detail="summary",
                                at=evicted.git_oid,
                                evaluation_time=FIXED_EVAL_TIME,
                                full_ids=True,
                            ),
                        ),
                        (
                            "f2_evidence",
                            GetRequest(
                                ref=f2_ev_id,
                                detail="evidence",
                                at=evicted.git_oid,
                                evaluation_time=FIXED_EVAL_TIME,
                                full_ids=True,
                            ),
                        ),
                    ):
                        _clear_read_memos(inst)
                        cm_mod._ENVELOPES.clear()
                        for key in counters:
                            counters[key] = 0
                        before = inst.historical_projections.stats()
                        res = service_playbill_get(inst, request=req, access=access)
                        after = inst.historical_projections.stats()
                        counters["builds_started"] = after.builds_started - before.builds_started
                        counters["temp_bytes"] = after.total_temp_bytes
                        if label == "f1_summary":
                            assert isinstance(res.card, GetClaimCard)
                            assert _has_dependents_hint(res.card)
                        else:
                            assert isinstance(res.evidence, GetEvidence)
                            assert len(res.evidence.captures) == 1
                            assert res.evidence.captures[0].passage is not None
                            assert "ScaleTargetPassage" in res.evidence.captures[0].passage
                        results[label] = dict(counters)
                finally:
                    hist_conn.set_progress_handler(None, 0)
        finally:
            inst._accepted_history_index.close()
        return results

    small = _measure_world("small", unrelated_count=4, extra_generations=4)
    large = _measure_world("large", unrelated_count=40, extra_generations=20)

    for label in ("f1_summary", "f2_evidence"):
        s = small[label]
        lg = large[label]
        assert s["builds_started"] == 0 and lg["builds_started"] == 0
        assert s["temp_bytes"] == 0 and lg["temp_bytes"] == 0
        assert lg["handle_blobs"] == s["handle_blobs"], (
            f"{label} :memory: handle_blobs grew across 10x scale: small={s} large={lg}"
        )
        assert lg["git_blob_oids"] == s["git_blob_oids"], (
            f"{label} git_blob_oids grew across 10x scale: small={s} large={lg}"
        )
        assert lg["git_blob_bytes"] <= s["git_blob_bytes"] + 512, (
            f"{label} git_blob_bytes grew across 10x scale: small={s} large={lg}"
        )
        assert lg["cas_reads"] == s["cas_reads"], (
            f"{label} cas_reads grew across 10x scale: small={s} large={lg}"
        )
        assert lg["cas_bytes"] == s["cas_bytes"], (
            f"{label} cas_bytes grew across 10x scale: small={s} large={lg}"
        )
        assert lg["vm_steps"] <= int(s["vm_steps"] * 1.25) + 512, (
            f"{label} SQL VM steps grew across 10x scale: small={s} large={lg}"
        )


def test_f1_bounded_retired_dependents_4_40_400_and_repeated_edge_4_vs_4000(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding 1: F1 reverse-link work stays bounded across 4/40/400 retired dependents
    and 4 vs 4,000 repeated revisions of one historical edge, and non-summary detail
    modes skip dependent discovery completely.
    """
    from cruxible_core.indexes.history.history_index import HistoryReader
    from cruxible_core.ledger.git import GitLedger

    access = BodyAccessContext(principal_id="reader", can_read_body=True)

    # Part A: 4 vs 40 vs 400 retired cross-Subject digest-only dependents under 6 MiB budget.
    part_a: dict[int, dict[str, Any]] = {}
    for dep_count in (4, 40, 400):
        work_dir = tmp_path / f"ret-{dep_count}"
        work_dir.mkdir(parents=True)
        inst, _owner = seed_write_surface(work_dir)
        inst.retention = RetentionSettings(generations=2)
        _allow_derivation_on_field(inst, "title")

        _write(
            inst,
            SetChange(subject=WI1, field="title", value="root-v1"),
            *(
                SetChange(subject=f"{KIND}/dep-{i:03d}", field="title", value=f"dep-{i:03d}")
                for i in range(dep_count)
            ),
            because=f"Seed root + {dep_count} dependent subjects.",
        )
        root_id = _claim_id_for(inst, WI1, "title")
        tree_v1 = dict(inst.tree_at(inst.accepted_coordinate().git_oid))
        root_v1_digest = claim_artifact_digest(
            parse_claim(tree_v1[claim_path(root_id)], path=claim_path(root_id))
        ).tagged

        # Attach all `dep_count` digest-only links in one tree update, then retire all in one.
        dep_paths = [
            p
            for p in sorted(tree_v1)
            if p.startswith("claims/")
            and p != claim_path(root_id)
            and parse_claim(tree_v1[p], path=p).statement.subject.artifact_path.startswith(
                f"subjects/{KIND}/dep-"
            )
            and parse_claim(tree_v1[p], path=p).statement.predicate == f"{KIND}.title"
        ]
        assert len(dep_paths) == dep_count
        live_tree = dict(tree_v1)
        for dp in dep_paths:
            dep = parse_claim(live_tree[dp], path=dp)
            non_claim_pins = tuple(pin for pin in dep.pins if pin.role != "input-claim")
            live_tree[dp] = render_claim(
                dep.model_copy(
                    update={
                        "pins": non_claim_pins,
                        "statement": dep.statement.model_copy(update={"role": "derivation"}),
                        "backing": dep.backing.model_copy(
                            update={
                                "input_claim_digests": (root_v1_digest,),
                                "reducer_digest": "sha256:" + "8" * 64,
                            }
                        ),
                        "lifecycle": dep.lifecycle.model_copy(
                            update={"predecessor_digest": claim_artifact_digest(dep).tagged}
                        ),
                    }
                )
            )
        _accept_historical_derivation_tree(inst, live_tree)

        ret_tree = dict(inst.tree_at(inst.accepted_coordinate().git_oid))
        for dp in dep_paths:
            dep = parse_claim(ret_tree[dp], path=dp)
            ret_tree[dp] = render_claim(
                dep.model_copy(
                    update={
                        "lifecycle": dep.lifecycle.model_copy(
                            update={
                                "state": "retired",
                                "predecessor_digest": claim_artifact_digest(dep).tagged,
                            }
                        ),
                        "retirement": ClaimRetirementAttribution(reason="was-rescinded"),
                    }
                )
            )
        _accept_historical_derivation_tree(inst, ret_tree)

        # Revise root to rev 2 so dependents consume predecessor_digest.
        _write(inst, SetChange(subject=WI1, field="title", value="root-v2"))
        target_coord = inst.accepted_coordinate()
        assert inst.has_retained_projection(target_coord)
        ret_summary = service_playbill_get(
            inst,
            request=GetRequest(
                ref=root_id,
                detail="summary",
                at=target_coord.git_oid,
                evaluation_time=FIXED_EVAL_TIME,
                full_coordinate=True,
                full_ids=True,
            ),
            access=access,
        )
        assert isinstance(ret_summary.card, GetClaimCard)
        ret_hint = _has_dependents_hint(ret_summary.card)
        assert ret_hint is (dep_count > 64)

        for step in range(4):
            _write(inst, SetChange(subject=f"{KIND}/adv", field="title", value=f"adv-{step}"))
        inst.evict_projection_pieces()
        assert not inst.has_retained_projection(target_coord)

        # Enforce tight 6 MiB memory cap: 4, 40, AND 400 must all succeed without 503!
        tight_mgr = HistoricalProjectionCoordinator(
            budget=HistoricalProjectionBudget(
                max_build_memory_bytes=6 * 1024 * 1024,
                cache_max_bytes=0,
            )
        )
        inst.set_historical_projection_coordinator(tight_mgr)
        with inst.accepted_history_reader():
            pass

        blob_oids_read = 0
        dep_probes = 0
        orig_read_blobs = GitLedger.read_blobs
        orig_bounded = HistoryReader.linked_paths_bounded

        def _count_blobs(self: GitLedger, oids: Any) -> dict[str, bytes]:
            nonlocal blob_oids_read
            res = orig_read_blobs(self, oids)
            blob_oids_read += len(res)
            return res

        def _count_bounded(self: HistoryReader, *args: Any, **kwargs: Any) -> Any:
            nonlocal dep_probes
            dep_probes += 1
            return orig_bounded(self, *args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(GitLedger, "read_blobs", _count_blobs)
            patch.setattr(HistoryReader, "linked_paths_bounded", _count_bounded)
            _clear_read_memos(inst)
            ev_summary = service_playbill_get(
                inst,
                request=GetRequest(
                    ref=root_id,
                    detail="summary",
                    at=target_coord.git_oid,
                    evaluation_time=FIXED_EVAL_TIME,
                    full_coordinate=True,
                    full_ids=True,
                ),
                access=access,
            )
            summary_blobs = blob_oids_read
            assert tight_mgr.stats().builds_started == 0
            assert ev_summary.model_dump(mode="json") == ret_summary.model_dump(mode="json")

            # Non-summary details must skip dependent reverse-link probes completely!
            for non_sum_detail in ("evidence", "proof", "history"):
                blob_oids_read = 0
                dep_probes = 0
                _clear_read_memos(inst)
                service_playbill_get(
                    inst,
                    request=GetRequest(
                        ref=root_id,
                        detail=non_sum_detail,
                        at=target_coord.git_oid,
                        evaluation_time=FIXED_EVAL_TIME,
                        full_coordinate=True,
                        full_ids=True,
                    ),
                    access=access,
                )
                assert dep_probes == 0, (
                    f"detail={non_sum_detail} must not run dependent reverse-link probes"
                )
                assert blob_oids_read <= 12, (
                    f"detail={non_sum_detail} read {blob_oids_read} blobs with {dep_count} deps"
                )

        part_a[dep_count] = {"blobs": summary_blobs, "hint": _has_dependents_hint(ev_summary.card)}
        inst._accepted_history_index.close()

    assert part_a[4]["hint"] is False
    assert part_a[40]["hint"] is False
    assert part_a[400]["hint"] is True
    # At 400 retired dependents, bounded truncation short-circuits with 0 dependent blob reads!
    assert part_a[400]["blobs"] <= part_a[4]["blobs"], (
        f"400 retired dependents must short-circuit before materializing blobs: {part_a}"
    )

    # Part B: 4 vs 4,000 repeated historical rows of one live edge stay O(1) in SQL VM steps.
    edge_metrics: dict[int, dict[str, int]] = {}
    for repeat_count in (4, 4000):
        work_dir = tmp_path / f"repeat-{repeat_count}"
        work_dir.mkdir(parents=True)
        inst, _owner = seed_write_surface(work_dir)
        inst.retention = RetentionSettings(generations=2)
        _allow_derivation_on_field(inst, "title")
        _write(
            inst,
            SetChange(subject=WI1, field="title", value="edge-root-v1"),
            SetChange(subject=WI2, field="title", value="edge-dep-init"),
        )
        root_id = _claim_id_for(inst, WI1, "title")
        dep_id = _claim_id_for(inst, WI2, "title")
        tree_v1 = inst.tree_at(inst.accepted_coordinate().git_oid)
        root_v1_digest = claim_artifact_digest(
            parse_claim(tree_v1[claim_path(root_id)], path=claim_path(root_id))
        ).tagged
        _attach_digest_only_input(inst, dependent_claim_id=dep_id, consumed_digest=root_v1_digest)
        _write(inst, SetChange(subject=WI1, field="title", value="edge-root-v2"))
        target_coord = inst.accepted_coordinate()
        ret_card = service_playbill_get(
            inst,
            request=GetRequest(
                ref=root_id,
                detail="summary",
                at=target_coord.git_oid,
                evaluation_time=FIXED_EVAL_TIME,
                full_coordinate=True,
                full_ids=True,
            ),
            access=access,
        )
        for step in range(4):
            _write(inst, SetChange(subject=WI3, field="title", value=f"evict-rep-{step}"))
        inst.evict_projection_pieces()
        assert not inst.has_retained_projection(target_coord)
        with inst.accepted_history_reader() as hr:
            target_seq = hr.sequence

        # Seed negative-sequence historical link rows (all <= target_seq) directly into
        # artifact_links on the already-ready history index to simulate 4 vs 4,000 revisions
        # of the exact same edge without paying 4,000 Git commits in test setup.
        writer = inst._accepted_history_index._writer
        assert writer is not None
        writer.execute("PRAGMA foreign_keys=OFF")
        dep_path = claim_path(dep_id)
        writer.executemany(
            "INSERT OR IGNORE INTO artifact_links(sequence,target_key,source_path,link_kind) "
            "VALUES (?,?,?,?)",
            [(-i, root_v1_digest, dep_path, "claim_input_digest") for i in range(1, repeat_count)],
        )
        writer.commit()
        inst._accepted_history_index._stamp = inst._accepted_history_index._file_stamp()
        inst._accepted_history_index.invalidate()

        vm_steps = 0
        blob_oids = 0
        orig_read_blobs = GitLedger.read_blobs

        def _tick() -> int:
            nonlocal vm_steps
            vm_steps += 1
            return 0

        def _count_rep_blobs(self: GitLedger, oids: Any) -> dict[str, bytes]:
            nonlocal blob_oids
            res = orig_read_blobs(self, oids)
            blob_oids += len(res)
            return res

        with inst.accepted_history_reader() as hr:
            hist_conn = hr._connection
            assert target_seq >= 0
        with monkeypatch.context() as patch:
            patch.setattr(GitLedger, "read_blobs", _count_rep_blobs)
            hist_conn.set_progress_handler(_tick, 1)
            try:
                _clear_read_memos(inst)
                ev_card = service_playbill_get(
                    inst,
                    request=GetRequest(
                        ref=root_id,
                        detail="summary",
                        at=target_coord.git_oid,
                        evaluation_time=FIXED_EVAL_TIME,
                        full_coordinate=True,
                        full_ids=True,
                    ),
                    access=access,
                )
            finally:
                hist_conn.set_progress_handler(None, 0)
        assert ev_card.model_dump(mode="json") == ret_card.model_dump(mode="json")
        edge_metrics[repeat_count] = {"vm_steps": vm_steps, "blobs": blob_oids}
        inst._accepted_history_index.close()

    # 4,000 repeated edge rows must stay strictly O(1) bounded (never ~16,500 VM steps)!
    assert edge_metrics[4000]["vm_steps"] <= edge_metrics[4]["vm_steps"] + 2500, (
        f"Repeated historical edge SQLite work grew linearly: {edge_metrics}"
    )
    assert edge_metrics[4000]["blobs"] <= edge_metrics[4]["blobs"] + 1, (
        f"Repeated historical edge blob reads grew: {edge_metrics}"
    )


def test_f2_lazy_vocabulary_o1_across_unrelated_claim_types_and_capture_contracts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding 2: exact Claim reads stay flat in blob paths, bytes, and SQL VM steps across
    4 vs 40 unrelated ClaimTypes and 4 vs 40 unrelated CaptureContracts under a 2 MiB budget.
    """
    from cruxible_core.ledger.git import GitLedger
    from cruxible_core.runtime import direct_ledger as dl_mod
    from tests.core_support._write_support import _claim_type as write_claim_type

    access = BodyAccessContext(principal_id="reader", can_read_body=True)

    def _run_vocab_scale(subdir: str, *, extra_vocab: int) -> dict[str, dict[str, int]]:
        work_dir = tmp_path / subdir
        work_dir.mkdir(parents=True)
        inst, _owner = seed_write_surface(work_dir)
        inst.retention = RetentionSettings(generations=2)

        open_contract = foreign_source_capture_contract(SOURCE).model_copy(
            update={"body_access": "open"}
        )
        vocab_tree: dict[str, bytes] = {
            capture_contract_path(open_contract.identity.name): render_capture_contract(
                open_contract
            )
        }
        for i in range(extra_vocab):
            ct_name = f"extra_field_{i:03d}"
            ct = write_claim_type(ct_name, value_type={"type": "string"})
            vocab_tree[claim_type_path(f"{KIND}.{ct_name}")] = render_claim_type(ct)
            cc = foreign_source_capture_contract(f"repo.unrelated-{i:03d}").model_copy(
                update={"body_access": "open"}
            )
            vocab_tree[capture_contract_path(cc.identity.name)] = render_capture_contract(cc)
        accept_tree(inst, vocab_tree, name=f"vocab-{extra_vocab}")

        _write(
            inst,
            SetChange(
                subject=WI1,
                field="status",
                value="ready",
                evidence=SectionEvidence(
                    file=SOURCE,
                    section=("Reason",),
                    observation=observed(b"# Reason\nLazyVocabPassage\n", ("Reason",)),
                ),
            ),
            because="Seed target Claim for lazy vocabulary test.",
        )
        claim_id = _claim_id_for(inst, WI1, "status")
        target_coord = inst.accepted_coordinate()

        # Capture retained MVCC baselines.
        retained: dict[str, Any] = {}
        for detail in ("evidence", "summary", "proof"):
            retained[detail] = service_playbill_get(
                inst,
                request=GetRequest(
                    ref=claim_id,
                    detail=detail,
                    at=target_coord.git_oid,
                    evaluation_time=FIXED_EVAL_TIME,
                    full_coordinate=True,
                    full_ids=True,
                ),
                access=access,
            )

        for step in range(4):
            _write(inst, SetChange(subject=WI1, field="title", value=f"evict-vocab-{step}"))
        inst.evict_projection_pieces()
        assert not inst.has_retained_projection(target_coord)

        # Tight 2 MiB budget — must succeed cleanly even with 40 unrelated ClaimTypes + Contracts!
        tight_mgr = HistoricalProjectionCoordinator(
            budget=HistoricalProjectionBudget(
                max_build_memory_bytes=2 * 1024 * 1024,
                cache_max_bytes=0,
            )
        )
        inst.set_historical_projection_coordinator(tight_mgr)
        with inst.accepted_history_reader():
            pass

        counters = {"vm_steps": 0, "git_blob_oids": 0, "git_blob_bytes": 0, "handle_blobs": 0}
        orig_connect = sqlite3.connect
        orig_read_blobs = GitLedger.read_blobs
        orig_build = dl_mod._build_scoped_in_memory_handle

        def _tick() -> int:
            counters["vm_steps"] += 1
            return 0

        def _trace_conn(*args: Any, **kwargs: Any) -> sqlite3.Connection:
            c = orig_connect(*args, **kwargs)
            c.set_progress_handler(_tick, 1)
            return c

        def _count_blobs(self: GitLedger, oids: Any) -> dict[str, bytes]:
            res = orig_read_blobs(self, oids)
            counters["git_blob_oids"] += len(res)
            counters["git_blob_bytes"] += sum(len(v) for v in res.values())
            return res

        def _count_build(*args: Any, **kwargs: Any) -> Any:
            h, n = orig_build(*args, **kwargs)
            counters["handle_blobs"] += len(getattr(h, "_direct_ledger_sources", ()))
            return h, n

        with inst.accepted_history_reader() as hr:
            hist_conn = hr._connection

        out: dict[str, dict[str, int]] = {}
        try:
            with monkeypatch.context() as patch:
                patch.setattr(sqlite3, "connect", _trace_conn)
                patch.setattr(GitLedger, "read_blobs", _count_blobs)
                patch.setattr(dl_mod, "_build_scoped_in_memory_handle", _count_build)
                hist_conn.set_progress_handler(_tick, 1)
                try:
                    for detail in ("evidence", "summary", "proof"):
                        _clear_read_memos(inst)
                        cm_mod._ENVELOPES.clear()
                        for k in counters:
                            counters[k] = 0
                        ev = service_playbill_get(
                            inst,
                            request=GetRequest(
                                ref=claim_id,
                                detail=detail,
                                at=target_coord.git_oid,
                                evaluation_time=FIXED_EVAL_TIME,
                                full_coordinate=True,
                                full_ids=True,
                            ),
                            access=access,
                        )
                        assert tight_mgr.stats().builds_started == 0
                        assert ev.model_dump(mode="json") == retained[detail].model_dump(
                            mode="json"
                        )
                        out[detail] = dict(counters)
                finally:
                    hist_conn.set_progress_handler(None, 0)
        finally:
            inst._accepted_history_index.close()
        return out

    small = _run_vocab_scale("vocab-small", extra_vocab=4)
    large = _run_vocab_scale("vocab-large", extra_vocab=40)
    for detail in ("evidence", "summary", "proof"):
        s, lg = small[detail], large[detail]
        assert lg["handle_blobs"] == s["handle_blobs"], (
            f"{detail} handle_blobs grew with unrelated vocabulary: small={s} large={lg}"
        )
        assert lg["git_blob_oids"] == s["git_blob_oids"], (
            f"{detail} git_blob_oids grew with unrelated vocabulary: small={s} large={lg}"
        )
        assert lg["git_blob_bytes"] <= s["git_blob_bytes"] + 512, (
            f"{detail} git_blob_bytes grew with unrelated vocabulary: small={s} large={lg}"
        )
        assert lg["vm_steps"] <= int(s["vm_steps"] * 1.25) + 512, (
            f"{detail} SQL VM steps grew with unrelated vocabulary: small={s} large={lg}"
        )


def test_f3_unindexed_withheld_zero_cas_reads_across_evidence_summary_and_proof(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding 1 (R2) + Finding 3 (R1): with ALL THREE caches cold (_ENVELOPES,
    _AVAILABILITY_MEMO, and reset_claim_resolution_memo(slots=True)), unindexed withheld
    Captures trigger ZERO CAS envelope/byte reads across ALL THREE detail modes
    (evidence, summary, proof) for both unprivileged BodyAccessContext and access=None,
    AND shared _RESOLUTION_MEMO / _SLOT_MEMO never contaminate verdicts across callers
    in EITHER order (unprivileged->privileged AND privileged->unprivileged) on BOTH
    retained MVCC and evicted direct-ledger paths.
    """
    import hashlib
    from datetime import UTC, datetime, timedelta

    from cruxible_client.contracts.authoring.models import (
        SnapshotSelectionObservation,
        SnapshotSelectionSelector,
    )
    from cruxible_client.contracts.captures import snapshot_source_capture_contract
    from cruxible_client.contracts.policies import (
        ClaimEvidenceAdmissionPolicy,
        ClaimEvidenceAdmissionRule,
    )
    from cruxible_client.contracts.sources import SnapshotSourceSpec
    from cruxible_core.service.discovery.claim_status import reset_claim_resolution_memo
    from cruxible_core.service.discovery.get import service_playbill_get_with_path
    from cruxible_core.service.evidence import evidence as evidence_mod
    from cruxible_core.storage.capture_envelope_index import CaptureEnvelopeIndex
    from tests.core_support._write_support import _claim_type as write_claim_type

    inst, _owner = seed_write_surface(tmp_path)
    inst.retention = RetentionSettings(generations=2)

    sealed = snapshot_source_capture_contract("snap.f3-secret").model_copy(
        update={"body_access": "restricted"}
    )
    sealed_pred = f"{KIND}.f3_sealed_status"
    sealed_ct = write_claim_type("f3_sealed_status", value_type={"type": "string"}).model_copy(
        update={
            "evidence_admission_policy": ClaimEvidenceAdmissionPolicy(
                rules=(
                    ClaimEvidenceAdmissionRule(
                        rule_id="f3-sealed-direct",
                        claim_roles=("observation",),
                        capture_contracts=(sealed.identity.name,),
                        admission="direct",
                        subject_binding="exact_claim_subject",
                    ),
                )
            ),
        }
    )
    accept_tree(
        inst,
        {
            claim_type_path(sealed_pred): render_claim_type(sealed_ct),
            capture_contract_path(sealed.identity.name): render_capture_contract(sealed),
        },
        name="sealed-f3",
    )
    sec_payload = b"UnindexedF3SecretPayload\n"
    sec_digest = "sha256:" + hashlib.sha256(sec_payload).hexdigest()
    inst.body_store().store(sec_payload)
    w_f3 = service_playbill_write(
        inst,
        request=WriteRequest.model_validate(
            {
                "because": "Seed restricted Claim for Finding 3.",
                "sources": [
                    {
                        "source_id": "snap.f3-secret",
                        "spec": SnapshotSourceSpec(
                            body_digest=sec_digest, byte_length=len(sec_payload)
                        ).model_dump(mode="json"),
                    }
                ],
                "changes": [
                    {
                        "op": "set",
                        "subject": WI1,
                        "field": "f3_sealed_status",
                        "value": "ready",
                        "evidence": {
                            "kind": "snapshot",
                            "source_id": "snap.f3-secret",
                            "whole": True,
                            "observation": SnapshotSelectionObservation(
                                source_id="snap.f3-secret",
                                source_content_digest=sec_digest,
                                source_byte_length=len(sec_payload),
                                selector=SnapshotSelectionSelector(mode="whole"),
                                selected_bytes_digest=sec_digest,
                            ).model_dump(mode="json"),
                        },
                    }
                ],
                "full_ids": True,
            }
        ),
        caller=caller(),
    )
    assert w_f3.status == "accepted", w_f3.model_dump(mode="json")
    claim_id = w_f3.changes[0].claim
    assert claim_id is not None
    target_coord = inst.accepted_coordinate()
    eval_iso = (datetime.now(UTC) + timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ")

    unprivileged = BodyAccessContext(
        principal_id="reader", can_read_body=True, can_read_restricted=False
    )
    privileged = BodyAccessContext(
        principal_id="owner", can_read_body=True, can_read_restricted=True
    )

    def _assert_zero_cas_and_memo_isolation(phase: str) -> None:
        env_reads: list[str] = []
        cas_reads: list[str] = []
        orig_cm = cm_mod.capture_envelope
        orig_ev = evidence_mod.capture_envelope
        orig_cas = ContentAddressedBodyStore._verified_bytes

        def _spy_cm(store: Any, digest: str, *args: Any, **kwargs: Any) -> Any:
            env_reads.append(f"cm:{digest}")
            return orig_cm(store, digest, *args, **kwargs)

        def _spy_ev(store: Any, digest: str, *args: Any, **kwargs: Any) -> Any:
            env_reads.append(f"ev:{digest}")
            return orig_ev(store, digest, *args, **kwargs)

        def _spy_cas(
            self: ContentAddressedBodyStore, digest: str, *args: Any, **kwargs: Any
        ) -> bytes:
            cas_reads.append(digest)
            return orig_cas(self, digest, *args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(CaptureEnvelopeIndex, "contracts_of", lambda _self, _digests: {})
            patch.setattr(cm_mod, "capture_envelope", _spy_cm)
            patch.setattr(evidence_mod, "capture_envelope", _spy_ev)
            patch.setattr(ContentAddressedBodyStore, "_verified_bytes", _spy_cas)
            # 1. Cold-cache zero CAS/envelope reads across ALL THREE detail modes.
            for detail in ("evidence", "summary", "proof"):
                for acc_label, acc in (("unprivileged", unprivileged), ("none", None)):
                    env_reads.clear()
                    cas_reads.clear()
                    _clear_all_cold_caches(inst)
                    before = inst.historical_projections.stats()
                    res, _ = service_playbill_get_with_path(
                        inst,
                        request=GetRequest(
                            ref=claim_id,
                            detail=detail,
                            at=target_coord.git_oid,
                            evaluation_time=eval_iso,
                            full_coordinate=True,
                            full_ids=True,
                        ),
                        access=acc,  # type: ignore[arg-type]
                    )
                    after = inst.historical_projections.stats()
                    assert after.builds_started - before.builds_started == 0
                    assert not env_reads, (
                        f"[{phase}] detail={detail} access={acc_label} opened envelope: {env_reads}"
                    )
                    assert not cas_reads, (
                        f"[{phase}] detail={detail} access={acc_label} read CAS bytes: {cas_reads}"
                    )
                    if detail == "evidence":
                        assert isinstance(res.evidence, GetEvidence)
                        assert res.evidence.captures == ()
                    elif detail == "summary":
                        assert isinstance(res.card, GetClaimCard)
                        assert res.card.verdict in {"stale", "stale_evidence"}
                        assert "stale" in res.card.flags

            # 2. Cross-caller memo isolation: Order A (cold unprivileged -> immediate privileged).
            _clear_all_cold_caches(inst)
            env_reads.clear()
            cas_reads.clear()
            unpriv_first, _ = service_playbill_get_with_path(
                inst,
                request=GetRequest(
                    ref=claim_id,
                    detail="summary",
                    at=target_coord.git_oid,
                    evaluation_time=eval_iso,
                    full_coordinate=True,
                    full_ids=True,
                ),
                access=unprivileged,
            )
            assert isinstance(unpriv_first.card, GetClaimCard)
            assert "stale" in unpriv_first.card.flags
            assert not env_reads and not cas_reads

            # Immediately call privileged WITHOUT clearing _RESOLUTION_MEMO or _SLOT_MEMO!
            priv_second, _ = service_playbill_get_with_path(
                inst,
                request=GetRequest(
                    ref=claim_id,
                    detail="summary",
                    at=target_coord.git_oid,
                    evaluation_time=eval_iso,
                    full_coordinate=True,
                    full_ids=True,
                ),
                access=privileged,
            )
            assert isinstance(priv_second.card, GetClaimCard)
            assert priv_second.card.verdict == "supported", (
                f"[{phase}] privileged caller contaminated by unprivileged memo: {priv_second.card}"
            )
            assert "stale" not in priv_second.card.flags
            assert priv_second.card.status == "accepted"

            # 3. Cross-caller memo isolation: Order B (cold privileged -> immediate unprivileged),
            #    verifying BOTH _RESOLUTION_MEMO AND _SLOT_MEMO cannot contaminate unprivileged!
            _clear_all_cold_caches(inst)
            priv_first, _ = service_playbill_get_with_path(
                inst,
                request=GetRequest(
                    ref=claim_id,
                    detail="summary",
                    at=target_coord.git_oid,
                    evaluation_time=eval_iso,
                    full_coordinate=True,
                    full_ids=True,
                ),
                access=privileged,
            )
            assert isinstance(priv_first.card, GetClaimCard)
            assert priv_first.card.verdict == "supported"
            assert "stale" not in priv_first.card.flags
            assert priv_first.card.status == "accepted"

            # Immediately call unprivileged WITHOUT clearing _RESOLUTION_MEMO or _SLOT_MEMO!
            env_reads.clear()
            cas_reads.clear()
            unpriv_second, _ = service_playbill_get_with_path(
                inst,
                request=GetRequest(
                    ref=claim_id,
                    detail="summary",
                    at=target_coord.git_oid,
                    evaluation_time=eval_iso,
                    full_coordinate=True,
                    full_ids=True,
                ),
                access=unprivileged,
            )
            assert isinstance(unpriv_second.card, GetClaimCard)
            assert "stale" in unpriv_second.card.flags, (
                f"[{phase}] unprivileged caller contaminated by privileged _RESOLUTION_MEMO: "
                f"{unpriv_second.card}"
            )
            assert not env_reads and not cas_reads

            # Also clear ONLY _RESOLUTION_MEMO (keeping _SLOT_MEMO warm from privileged!) and
            # confirm _SLOT_MEMO never contaminates unprivileged or reopens the withheld envelope.
            reset_claim_resolution_memo(slots=False)
            env_reads.clear()
            cas_reads.clear()
            unpriv_slot, _ = service_playbill_get_with_path(
                inst,
                request=GetRequest(
                    ref=claim_id,
                    detail="summary",
                    at=target_coord.git_oid,
                    evaluation_time=eval_iso,
                    full_coordinate=True,
                    full_ids=True,
                ),
                access=unprivileged,
            )
            assert isinstance(unpriv_slot.card, GetClaimCard)
            assert "stale" in unpriv_slot.card.flags, (
                f"[{phase}] unprivileged caller contaminated by privileged _SLOT_MEMO: "
                f"{unpriv_slot.card}"
            )
            assert not env_reads and not cas_reads

    # Retained MVCC check
    assert inst.has_retained_projection(target_coord)
    _assert_zero_cas_and_memo_isolation("retained_mvcc")

    # Evicted direct-ledger check
    for step in range(4):
        _write(inst, SetChange(subject=WI1, field="title", value=f"evict-f3-{step}"))
    inst.evict_projection_pieces()
    assert not inst.has_retained_projection(target_coord)
    _assert_zero_cas_and_memo_isolation("evicted_direct_ledger")


def test_f4_freshness_horizon_missing_restricted_envelope_and_mixed_capture_proof_parity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding 4:
    (a) Claim with 1-hour freshness horizon + missing restricted Capture envelope preserves
        exact parity on detail="evidence" and detail="why" without raising
        cruxible.claim.evidence_freshness_invalid, keeping the withheld Capture metadata row.
    (b) Mixed-Capture proof (1 readable open Capture + 1 unavailable withheld restricted
        Capture) preserves the 1 readable span and redacts the restricted span identically
        on both retained MVCC and evicted direct-ledger.
    """
    import hashlib
    from datetime import UTC, datetime, timedelta

    from cruxible_client.contracts.authoring.models import (
        SnapshotSelectionObservation,
        SnapshotSelectionSelector,
    )
    from cruxible_client.contracts.captures import snapshot_source_capture_contract
    from cruxible_client.contracts.claim_types import (
        ClaimEvidenceFreshness,
        ClaimFreshnessDuration,
    )
    from cruxible_client.contracts.policies import (
        ClaimEvidenceAdmissionPolicy,
        ClaimEvidenceAdmissionRule,
    )
    from cruxible_client.contracts.sources import SnapshotSourceSpec
    from tests.core_support._write_support import _claim_type as write_claim_type

    inst, _owner = seed_write_surface(tmp_path)
    inst.retention = RetentionSettings(generations=2)

    open_snap_cc = snapshot_source_capture_contract("snap.f4-open").model_copy(
        update={"body_access": "open"}
    )
    sealed_snap_cc = snapshot_source_capture_contract("snap.f4-secret").model_copy(
        update={"body_access": "restricted"}
    )
    sealed_snap_cc_b = snapshot_source_capture_contract("snap.f4-secret-b").model_copy(
        update={"body_access": "restricted"}
    )
    fresh_pred = f"{KIND}.fresh_mix"
    fresh_ct = write_claim_type("fresh_mix", value_type={"type": "string"}).model_copy(
        update={
            "evidence_admission_policy": ClaimEvidenceAdmissionPolicy(
                rules=(
                    ClaimEvidenceAdmissionRule(
                        rule_id="f4-direct",
                        claim_roles=("observation",),
                        capture_contracts=(
                            open_snap_cc.identity.name,
                            sealed_snap_cc.identity.name,
                            sealed_snap_cc_b.identity.name,
                        ),
                        admission="direct",
                        subject_binding="exact_claim_subject",
                    ),
                )
            ),
            "evidence_freshness": ClaimEvidenceFreshness(
                stale_after=ClaimFreshnessDuration(microseconds=3_600_000_000)
            ),
        }
    )
    accept_tree(
        inst,
        {
            claim_type_path(fresh_pred): render_claim_type(fresh_ct),
            capture_contract_path(open_snap_cc.identity.name): render_capture_contract(
                open_snap_cc
            ),
            capture_contract_path(sealed_snap_cc.identity.name): render_capture_contract(
                sealed_snap_cc
            ),
            capture_contract_path(sealed_snap_cc_b.identity.name): render_capture_contract(
                sealed_snap_cc_b
            ),
        },
        name="f4-fresh-and-mixed-contracts",
    )

    def _stage_snap(source_id: str, payload: bytes) -> tuple[dict[str, Any], dict[str, Any], str]:
        digest = "sha256:" + hashlib.sha256(payload).hexdigest()
        inst.body_store().store(payload)
        src = {
            "source_id": source_id,
            "spec": SnapshotSourceSpec(body_digest=digest, byte_length=len(payload)).model_dump(
                mode="json"
            ),
        }
        obs = SnapshotSelectionObservation(
            source_id=source_id,
            source_content_digest=digest,
            source_byte_length=len(payload),
            selector=SnapshotSelectionSelector(mode="whole"),
            selected_bytes_digest=digest,
        )
        ev = {
            "kind": "snapshot",
            "source_id": source_id,
            "whole": True,
            "observation": obs.model_dump(mode="json"),
        }
        return src, ev, digest

    # (a) Single restricted Capture with 1-hour freshness horizon on WI1#fresh_mix
    src_sec_a, ev_sec_a, _ = _stage_snap("snap.f4-secret", b"FreshRestrictedPayloadA\n")
    w_a = service_playbill_write(
        inst,
        request=WriteRequest.model_validate(
            {
                "because": "Seed freshness-bound restricted Claim.",
                "sources": [src_sec_a],
                "changes": [
                    {
                        "op": "set",
                        "subject": WI1,
                        "field": "fresh_mix",
                        "value": "fresh-ok",
                        "evidence": ev_sec_a,
                    }
                ],
                "full_ids": True,
            }
        ),
        caller=caller(),
    )
    assert w_a.status == "accepted", w_a
    claim_fresh_id = w_a.changes[0].claim
    assert claim_fresh_id is not None

    # (b) Mixed-Capture Claim on WI2#fresh_mix: open + restricted Captures inline on one Claim
    #     so proof source_mappings carries BOTH spans before redaction.
    src_open_b, ev_open_b, commit_open_b = _stage_snap("snap.f4-open", b"OpenReadableSpanB\n")
    src_sec_b, ev_sec_b, commit_sec_b = _stage_snap("snap.f4-secret-b", b"SecretWithheldSpanB\n")
    w_b = service_playbill_write(
        inst,
        request=WriteRequest.model_validate(
            {
                "because": "Seed mixed open+restricted Claim for mixed proof.",
                "sources": [src_open_b, src_sec_b],
                "changes": [
                    {
                        "op": "set",
                        "subject": WI2,
                        "field": "fresh_mix",
                        "value": "mixed-ok",
                        "evidence": [ev_open_b, ev_sec_b],
                    }
                ],
                "full_ids": True,
            }
        ),
        caller=caller(),
    )
    assert w_b.status == "accepted", w_b
    claim_mixed_id = w_b.changes[0].claim
    assert claim_mixed_id is not None
    target_coord = inst.accepted_coordinate()
    assert inst.has_retained_projection(target_coord)

    # Locate restricted Capture digests for (a) and (b) by commitment digest (never sort order).
    from cruxible_client.contracts.claims import claim_citation_references

    with inst.bind_accepted_projection(target_coord, allow_historical_build=True) as proj:
        c_fresh = proj.typed.source(f"Claim:{claim_fresh_id}")
        c_mixed_raw = proj.typed.source(f"Claim:{claim_mixed_id}")
    fresh_cap_digest = c_fresh.backing.capture_digests[0]
    mixed_digests = [ref.capture_digest for ref in claim_citation_references(c_mixed_raw)]
    assert len(mixed_digests) == 2
    owner_access = BodyAccessContext(
        principal_id="owner", can_read_body=True, can_read_restricted=True
    )
    mixed_by_commit = {
        cm_mod.capture_envelope(inst.body_store(), d, access=owner_access).commitment.digest: d
        for d in mixed_digests
    }
    mixed_open_digest = mixed_by_commit[commit_open_b]
    mixed_sec_digest = mixed_by_commit[commit_sec_b]
    assert mixed_open_digest != mixed_sec_digest

    unprivileged = BodyAccessContext(
        principal_id="reader", can_read_body=True, can_read_restricted=False
    )
    eval_iso = (datetime.now(UTC) + timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
    store = inst.body_store()
    fresh_cap_path = store._path(fresh_cap_digest)
    mixed_sec_path = store._path(mixed_sec_digest)
    orig_fresh_cap = fresh_cap_path.read_bytes()
    orig_mixed_sec = mixed_sec_path.read_bytes()

    def _collect_span_digests(node: Any) -> list[str]:
        found: list[str] = []
        if isinstance(node, dict):
            for k, v in node.items():
                if k == "spans" and isinstance(v, list):
                    for s in v:
                        if isinstance(s, dict) and isinstance(s.get("content_digest"), str):
                            found.append(s["content_digest"])
                else:
                    found.extend(_collect_span_digests(v))
        elif isinstance(node, list):
            for item in node:
                found.extend(_collect_span_digests(item))
        return found

    # Verify BEFORE deletion that privileged owner proof truly carries BOTH spans.
    owner_mixed_proof = service_playbill_get(
        inst,
        request=GetRequest(
            ref=claim_mixed_id,
            detail="proof",
            at=target_coord.git_oid,
            evaluation_time=eval_iso,
            full_coordinate=True,
            full_ids=True,
        ),
        access=owner_access,
    )
    assert owner_mixed_proof.proof is not None
    assert set(_collect_span_digests(owner_mixed_proof.proof)) == {commit_open_b, commit_sec_b}

    # Retire claim_fresh at the next generation (while target_coord is still retained under
    # generations=2) so HEAD's MVCC projection no longer holds fresh_cap_digest in `captures`.
    _write(inst, RetireChange(target=claim_fresh_id), because="Retire fresh Claim at HEAD.")
    assert inst.has_retained_projection(target_coord)

    # Delete BOTH restricted Capture envelopes and record missing availability.
    fresh_cap_path.unlink()
    mixed_sec_path.unlink()
    assert store.availability(fresh_cap_digest) == "missing"
    assert store.availability(mixed_sec_digest) == "missing"
    cm_mod._ENVELOPES.clear()

    try:
        # Capture retained MVCC baselines while restricted envelopes are missing.
        ret_fresh_ev = service_playbill_get(
            inst,
            request=GetRequest(
                ref=claim_fresh_id,
                detail="evidence",
                at=target_coord.git_oid,
                evaluation_time=eval_iso,
                full_coordinate=True,
                full_ids=True,
            ),
            access=unprivileged,
        )
        ret_fresh_why = service_playbill_get(
            inst,
            request=GetRequest(
                ref=claim_fresh_id,
                detail="why",
                at=target_coord.git_oid,
                evaluation_time=eval_iso,
                full_coordinate=True,
                full_ids=True,
            ),
            access=unprivileged,
        )
        ret_mixed_proof = service_playbill_get(
            inst,
            request=GetRequest(
                ref=claim_mixed_id,
                detail="proof",
                at=target_coord.git_oid,
                evaluation_time=eval_iso,
                full_coordinate=True,
                full_ids=True,
            ),
            access=unprivileged,
        )
        assert isinstance(ret_fresh_ev.evidence, GetEvidence)
        assert len(ret_fresh_ev.evidence.captures) == 1
        assert ret_fresh_ev.evidence.captures[0].status == "admitted"
        assert ret_fresh_ev.evidence.captures[0].passage is None
        assert ret_fresh_why.why is not None
        assert len(ret_fresh_why.why["freshness"]) == 1
        assert ret_mixed_proof.proof is not None
        ret_span_digests = _collect_span_digests(ret_mixed_proof.proof)
        assert set(ret_span_digests) == {commit_open_b}, (
            f"Retained mixed proof must preserve readable open span only: {ret_span_digests}"
        )
        assert commit_sec_b not in ret_span_digests

        # Advance unrelated generations and evict target_coord.
        for step in range(3):
            _write(inst, SetChange(subject=WI3, field="title", value=f"evict-f4-{step}"))
        inst.evict_projection_pieces()
        assert not inst.has_retained_projection(target_coord)

        # Verify evicted direct-ledger parity with 0 builds while envelopes stay missing!
        before = inst.historical_projections.stats()
        _clear_read_memos(inst)
        cm_mod._ENVELOPES.clear()
        ev_fresh_ev = service_playbill_get(
            inst,
            request=GetRequest(
                ref=claim_fresh_id,
                detail="evidence",
                at=target_coord.git_oid,
                evaluation_time=eval_iso,
                full_coordinate=True,
                full_ids=True,
            ),
            access=unprivileged,
        )
        _clear_read_memos(inst)
        cm_mod._ENVELOPES.clear()
        ev_fresh_why = service_playbill_get(
            inst,
            request=GetRequest(
                ref=claim_fresh_id,
                detail="why",
                at=target_coord.git_oid,
                evaluation_time=eval_iso,
                full_coordinate=True,
                full_ids=True,
            ),
            access=unprivileged,
        )
        _clear_read_memos(inst)
        cm_mod._ENVELOPES.clear()
        ev_mixed_proof = service_playbill_get(
            inst,
            request=GetRequest(
                ref=claim_mixed_id,
                detail="proof",
                at=target_coord.git_oid,
                evaluation_time=eval_iso,
                full_coordinate=True,
                full_ids=True,
            ),
            access=unprivileged,
        )
        # Also verify parity for freshness_ev + freshness_why even when HEAD MVCC does NOT
        # carry the historical Capture row (pure metadata fallback, zero CAS reads).
        from cruxible_core.runtime import direct_ledger as dl_mod

        with monkeypatch.context() as patch:
            patch.setattr(dl_mod, "_read_retained_mvcc_captures", lambda *_a, **_kw: ([], [], {}))
            _clear_read_memos(inst)
            cm_mod._ENVELOPES.clear()
            ev_fresh_ev_no_hyd = service_playbill_get(
                inst,
                request=GetRequest(
                    ref=claim_fresh_id,
                    detail="evidence",
                    at=target_coord.git_oid,
                    evaluation_time=eval_iso,
                    full_coordinate=True,
                    full_ids=True,
                ),
                access=unprivileged,
            )
            _clear_read_memos(inst)
            cm_mod._ENVELOPES.clear()
            ev_fresh_why_no_hyd = service_playbill_get(
                inst,
                request=GetRequest(
                    ref=claim_fresh_id,
                    detail="why",
                    at=target_coord.git_oid,
                    evaluation_time=eval_iso,
                    full_coordinate=True,
                    full_ids=True,
                ),
                access=unprivileged,
            )
        after = inst.historical_projections.stats()
    finally:
        fresh_cap_path.write_bytes(orig_fresh_cap)
        mixed_sec_path.write_bytes(orig_mixed_sec)
        assert store.availability(fresh_cap_digest) == "present"
        assert store.availability(mixed_sec_digest) == "present"

    assert after.builds_started - before.builds_started == 0
    assert ev_fresh_ev.model_dump(mode="json") == ret_fresh_ev.model_dump(mode="json")
    assert ev_fresh_why.model_dump(mode="json") == ret_fresh_why.model_dump(mode="json")
    assert ev_fresh_ev_no_hyd.model_dump(mode="json") == ret_fresh_ev.model_dump(mode="json")
    assert ev_fresh_why_no_hyd.model_dump(mode="json") == ret_fresh_why.model_dump(mode="json")
    assert ev_mixed_proof.model_dump(mode="json") == ret_mixed_proof.model_dump(mode="json")


def test_f5_unindexed_withheld_attachment_never_bypasses_claim_wide_integrity_checks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding 5: one unindexed withheld attachment Capture must NEVER bypass Claim-wide
    attachment-law validation or verdict freshness verification.
    """
    import hashlib
    from datetime import UTC, datetime, timedelta

    from cruxible_client.contracts.authoring.models import (
        SnapshotSelectionObservation,
        SnapshotSelectionSelector,
    )
    from cruxible_client.contracts.captures import snapshot_source_capture_contract
    from cruxible_client.contracts.claim_types import (
        ClaimEvidenceFreshness,
        ClaimFreshnessDuration,
    )
    from cruxible_client.contracts.claim_verdicts import EvidenceFreshnessExpiration
    from cruxible_client.contracts.claims import claim_citation_references
    from cruxible_client.contracts.errors import ProposalIntegrityError
    from cruxible_client.contracts.policies import (
        ClaimEvidenceAdmissionPolicy,
        ClaimEvidenceAdmissionRule,
    )
    from cruxible_client.contracts.sources import SnapshotSourceSpec
    from cruxible_core.service.evidence import attachments as att_mod
    from cruxible_core.service.evidence import evidence as evidence_mod
    from cruxible_core.storage.capture_envelope_index import CaptureEnvelopeIndex
    from tests.core_support._write_support import _claim_type as write_claim_type

    inst, _owner = seed_write_surface(tmp_path)
    inst.retention = RetentionSettings(generations=2)

    open_cc = snapshot_source_capture_contract("snap.f5-open").model_copy(
        update={"body_access": "open"}
    )
    sealed_cc = snapshot_source_capture_contract("snap.f5-sealed").model_copy(
        update={"body_access": "restricted"}
    )
    fresh_pred = f"{KIND}.f5_guarded"
    fresh_ct = write_claim_type("f5_guarded", value_type={"type": "string"}).model_copy(
        update={
            "evidence_admission_policy": ClaimEvidenceAdmissionPolicy(
                rules=(
                    ClaimEvidenceAdmissionRule(
                        rule_id="f5-direct",
                        claim_roles=("observation",),
                        capture_contracts=(
                            open_cc.identity.name,
                            sealed_cc.identity.name,
                        ),
                        admission="direct",
                        subject_binding="exact_claim_subject",
                    ),
                )
            ),
            "evidence_freshness": ClaimEvidenceFreshness(
                stale_after=ClaimFreshnessDuration(microseconds=3_600_000_000)
            ),
        }
    )
    accept_tree(
        inst,
        {
            claim_type_path(fresh_pred): render_claim_type(fresh_ct),
            capture_contract_path(open_cc.identity.name): render_capture_contract(open_cc),
            capture_contract_path(sealed_cc.identity.name): render_capture_contract(sealed_cc),
        },
        name="f5-contracts",
    )

    def _stage(source_id: str, payload: bytes) -> tuple[dict[str, Any], dict[str, Any]]:
        digest = "sha256:" + hashlib.sha256(payload).hexdigest()
        inst.body_store().store(payload)
        src = {
            "source_id": source_id,
            "spec": SnapshotSourceSpec(body_digest=digest, byte_length=len(payload)).model_dump(
                mode="json"
            ),
        }
        obs = SnapshotSelectionObservation(
            source_id=source_id,
            source_content_digest=digest,
            source_byte_length=len(payload),
            selector=SnapshotSelectionSelector(mode="whole"),
            selected_bytes_digest=digest,
        )
        return src, {
            "kind": "snapshot",
            "source_id": source_id,
            "whole": True,
            "observation": obs.model_dump(mode="json"),
        }

    src_open, ev_open = _stage("snap.f5-open", b"F5OpenInline\n")
    src_sec, ev_sec = _stage("snap.f5-sealed", b"F5SealedAttachment\n")
    w1 = service_playbill_write(
        inst,
        request=WriteRequest.model_validate(
            {
                "because": "Seed open inline Claim.",
                "sources": [src_open],
                "changes": [
                    {
                        "op": "set",
                        "subject": WI1,
                        "field": "f5_guarded",
                        "value": "intact",
                        "evidence": ev_open,
                    }
                ],
                "full_ids": True,
            }
        ),
        caller=caller(),
    )
    assert w1.status == "accepted", w1
    claim_id = w1.changes[0].claim
    assert claim_id is not None
    w2 = service_playbill_write(
        inst,
        request=WriteRequest.model_validate(
            {
                "because": "Attach restricted Capture.",
                "sources": [src_sec],
                "changes": [
                    {
                        "op": "set",
                        "subject": WI1,
                        "field": "f5_guarded",
                        "value": "intact",
                        "evidence": ev_sec,
                    }
                ],
                "full_ids": True,
            }
        ),
        caller=caller(),
    )
    assert w2.status == "accepted", w2
    evicted = inst.accepted_coordinate()

    with inst.bind_accepted_projection(evicted, allow_historical_build=True) as proj:
        raw_c = proj.typed.source(f"Claim:{claim_id}")
        eff_c = att_mod.claim_with_active_attachments(
            inst, evicted, raw_c, connection=proj.typed.connection
        )
    open_digest = raw_c.backing.capture_digests[0]
    att_digest = next(
        ref.capture_digest
        for ref in claim_citation_references(eff_c)
        if ref.capture_digest != open_digest
    )

    for step in range(4):
        _write(inst, SetChange(subject=WI2, field="title", value=f"evict-f5-{step}"))
    inst.evict_projection_pieces()
    assert not inst.has_retained_projection(evicted)

    unprivileged = BodyAccessContext(
        principal_id="reader", can_read_body=True, can_read_restricted=False
    )
    eval_iso = (datetime.now(UTC) + timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
    orig_contracts_of = CaptureEnvelopeIndex.contracts_of

    def _hide_attachment_only(self: CaptureEnvelopeIndex, digests: Any) -> dict[str, str]:
        full = orig_contracts_of(self, digests)
        return {k: v for k, v in full.items() if k != att_digest}

    # Positive: with intact law evidence and unindexed attachment Capture, inline open Capture
    # still renders while the unindexed attachment Capture is suppressed (0 CAS reads on it).
    att_cas_reads: list[str] = []
    orig_cas = ContentAddressedBodyStore._verified_bytes

    def _spy_cas(self: ContentAddressedBodyStore, digest: str, *args: Any, **kwargs: Any) -> bytes:
        if digest == att_digest:
            att_cas_reads.append(digest)
        return orig_cas(self, digest, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(CaptureEnvelopeIndex, "contracts_of", _hide_attachment_only)
        patch.setattr(ContentAddressedBodyStore, "_verified_bytes", _spy_cas)
        _clear_read_memos(inst)
        cm_mod._ENVELOPES.clear()
        ok_res = service_playbill_get(
            inst,
            request=GetRequest(
                ref=claim_id,
                detail="evidence",
                at=evicted.git_oid,
                evaluation_time=eval_iso,
                full_ids=True,
            ),
            access=unprivileged,
        )
    assert isinstance(ok_res.evidence, GetEvidence)
    open_rows = [c for c in ok_res.evidence.captures if c.passage is not None]
    assert len(open_rows) == 1
    assert "F5OpenInline" in (open_rows[0].passage or "")
    assert not att_cas_reads

    # Negative control A: live attachment missing law evidence MUST STILL raise
    # ProposalIntegrityError even when that attachment Capture is unindexed-withheld!
    from cruxible_core.indexes.history.history_index import RetainedRecordReader

    orig_reader_law = RetainedRecordReader.law_evidence

    def _missing_att_law(
        self: RetainedRecordReader, generation: Any, path: str, *args: Any, **kwargs: Any
    ) -> Any:
        if path.startswith("claim-evidence/"):
            return ()
        return orig_reader_law(self, generation, path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(CaptureEnvelopeIndex, "contracts_of", _hide_attachment_only)
        patch.setattr(RetainedRecordReader, "law_evidence", _missing_att_law)
        _clear_read_memos(inst)
        cm_mod._ENVELOPES.clear()
        with pytest.raises(ProposalIntegrityError):
            service_playbill_get(
                inst,
                request=GetRequest(
                    ref=claim_id,
                    detail="evidence",
                    at=evicted.git_oid,
                    evaluation_time=eval_iso,
                    full_ids=True,
                ),
                access=unprivileged,
            )

    # Negative control B: tampered freshness expiration on the Claim MUST STILL refuse
    # even when the attachment Capture is unindexed-withheld!
    orig_law_ev = evidence_mod._claim_read_history_index

    def _tampered_freshness(*args: Any, **kwargs: Any) -> Any:
        hist = orig_law_ev(*args, **kwargs)
        c_path = claim_path(claim_id)
        law = hist.law_evidence.get(c_path)
        if law is not None and law.verdict_result is not None:
            bogus_exp = EvidenceFreshnessExpiration(
                capture_digest="sha256:" + "e" * 64,
                observed_at=datetime.now(UTC),
                expires_at=datetime.now(UTC) + timedelta(hours=1),
            )
            tampered_law = law.model_copy(
                update={
                    "verdict_result": law.verdict_result.model_copy(
                        update={"freshness_expirations": (bogus_exp,)}
                    )
                }
            )
            hist.law_evidence = {**hist.law_evidence, c_path: tampered_law}
        return hist

    with monkeypatch.context() as patch:
        patch.setattr(CaptureEnvelopeIndex, "contracts_of", _hide_attachment_only)
        patch.setattr(evidence_mod, "_claim_read_history_index", _tampered_freshness)
        _clear_read_memos(inst)
        cm_mod._ENVELOPES.clear()
        with pytest.raises(
            (ProposalIntegrityError, ValueError), match="evidence_freshness_invalid"
        ):
            service_playbill_get(
                inst,
                request=GetRequest(
                    ref=claim_id,
                    detail="evidence",
                    at=evicted.git_oid,
                    evaluation_time=eval_iso,
                    full_ids=True,
                ),
                access=unprivileged,
            )


def test_f6_ledger_replay_size_guard_fail_closed_on_git_error_and_empty_listing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding 6: ledger replay fails closed BEFORE calling blob_at on transient GitError
    and empty size listings for existing paths, and treats genuinely missing paths as
    unavailable without calling blob_at.
    """
    from cruxible_client.contracts.errors import GitError
    from cruxible_client.contracts.projection import AcceptedCoordinate
    from cruxible_client.contracts.semantic import SemanticAddress
    from cruxible_client.contracts.source_references import LedgerSourceReference
    from cruxible_core.ledger.git import GitLedger

    inst, _owner = seed_write_surface(tmp_path)
    inst.retention = RetentionSettings(generations=2)
    open_cc = foreign_source_capture_contract(SOURCE).model_copy(update={"body_access": "open"})
    accept_tree(
        inst,
        {capture_contract_path(open_cc.identity.name): render_capture_contract(open_cc)},
        name="f6-open",
    )
    _write(
        inst,
        SetChange(
            subject=WI1,
            field="status",
            value="ready",
            evidence=SectionEvidence(
                file=SOURCE,
                section=("Reason",),
                observation=observed(b"# Reason\nF6ReplayBody\n", ("Reason",)),
            ),
        ),
        because="Seed Claim for Finding 6 ledger replay test.",
    )
    claim_id = _claim_id_for(inst, WI1, "status")
    evicted = inst.accepted_coordinate()
    for step in range(4):
        _write(inst, SetChange(subject=WI1, field="title", value=f"evict-f6-{step}"))
    inst.evict_projection_pieces()
    assert not inst.has_retained_projection(evicted)

    tight_mgr = HistoricalProjectionCoordinator(
        budget=HistoricalProjectionBudget(
            max_build_memory_bytes=4 * 1024 * 1024,
            cache_max_bytes=0,
        )
    )
    inst.set_historical_projection_coordinator(tight_mgr)

    fake_source_path = "documents/unverified-5mib-replay.json"
    fake_source = LedgerSourceReference(
        address=SemanticAddress.whole_artifact(fake_source_path),
        coordinate=AcceptedCoordinate.from_internal(evicted),
    )
    orig_cap_env = cm_mod.capture_envelope
    orig_list_tree = GitLedger.list_tree_with_sizes
    orig_tree_has_path = GitLedger.tree_has_path
    orig_blob_at = PlaybillInstance.blob_at
    access = BodyAccessContext(principal_id="reader", can_read_body=True)

    def _ledger_env(store: Any, digest: str, *args: Any, **kwargs: Any) -> Any:
        env = orig_cap_env(store, digest, *args, **kwargs)
        return env.model_copy(update={"source": fake_source})

    # (a) Transient GitError during size preflight -> typed 503 refusal, NEVER calls blob_at!
    blob_calls: list[str] = []

    def _git_error_list(self: GitLedger, oid: str, *args: Any, **kwargs: Any) -> Any:
        paths = kwargs.get("paths")
        if paths and fake_source_path in paths:
            raise GitError("transient git ls-tree failure")
        return orig_list_tree(self, oid, *args, **kwargs)

    def _spy_blob(self: PlaybillInstance, oid: str, path: str) -> bytes | None:
        blob_calls.append(path)
        return orig_blob_at(self, oid, path)

    with monkeypatch.context() as patch:
        patch.setattr(cm_mod, "capture_envelope", _ledger_env)
        patch.setattr(GitLedger, "list_tree_with_sizes", _git_error_list)
        patch.setattr(PlaybillInstance, "blob_at", _spy_blob)
        _clear_read_memos(inst)
        with pytest.raises(ReadRefusalError) as err_exc:
            service_playbill_get(
                inst,
                request=GetRequest(ref=claim_id, detail="evidence", at=evicted.git_oid),
                access=access,
            )
    assert err_exc.value.http_status == 503
    assert err_exc.value.error_code == "cruxible.read.historical_build_memory_budget_exceeded"
    assert fake_source_path not in blob_calls

    # (b) Empty size listing for an existing path -> typed 503 refusal, NEVER calls blob_at!
    blob_calls.clear()

    def _empty_list(self: GitLedger, oid: str, *args: Any, **kwargs: Any) -> Any:
        paths = kwargs.get("paths")
        if paths and fake_source_path in paths:
            return ()
        return orig_list_tree(self, oid, *args, **kwargs)

    def _exists_true(self: GitLedger, oid: str, path: str) -> bool:
        if path == fake_source_path:
            return True
        return orig_tree_has_path(self, oid, path)

    with monkeypatch.context() as patch:
        patch.setattr(cm_mod, "capture_envelope", _ledger_env)
        patch.setattr(GitLedger, "list_tree_with_sizes", _empty_list)
        patch.setattr(GitLedger, "tree_has_path", _exists_true)
        patch.setattr(PlaybillInstance, "blob_at", _spy_blob)
        _clear_read_memos(inst)
        with pytest.raises(ReadRefusalError) as empty_exc:
            service_playbill_get(
                inst,
                request=GetRequest(ref=claim_id, detail="evidence", at=evicted.git_oid),
                access=access,
            )
    assert empty_exc.value.http_status == 503
    assert empty_exc.value.error_code == "cruxible.read.historical_build_memory_budget_exceeded"
    assert fake_source_path not in blob_calls

    # (c) Direct _replay_available checks (bypassing preflight) prove the actual replay
    #     read itself fails closed BEFORE blob_at on GitError, empty listing for existing
    #     path, AND treats genuinely missing paths as unavailable (False) with 0 blob_at!
    from cruxible_core.runtime import direct_ledger as dl_mod
    from cruxible_core.service.evidence import evidence as evidence_mod
    from cruxible_core.service.evidence.evidence import _replay_available

    with inst.bind_accepted_projection(inst.accepted_coordinate()) as proj:
        c_obj = proj.typed.source(f"Claim:{claim_id}")
    cap_d = c_obj.backing.capture_digests[0]

    for mode in ("git_error", "empty_existing", "missing"):
        blob_calls.clear()
        guard = dl_mod.DirectLedgerBudgetGuard(
            inst,
            evicted,
            budget=tight_mgr.budget,
            narrow=True,
            reason=f"f6_direct_{mode}",
        )
        with monkeypatch.context() as patch:
            patch.setattr(cm_mod, "capture_envelope", _ledger_env)
            patch.setattr(evidence_mod, "capture_envelope", _ledger_env)
            patch.setattr(PlaybillInstance, "blob_at", _spy_blob)
            if mode == "git_error":
                patch.setattr(GitLedger, "list_tree_with_sizes", _git_error_list)
            elif mode == "empty_existing":
                patch.setattr(GitLedger, "list_tree_with_sizes", _empty_list)
                patch.setattr(GitLedger, "tree_has_path", _exists_true)
            else:
                patch.setattr(GitLedger, "list_tree_with_sizes", _empty_list)
            token = dl_mod._ACTIVE_DIRECT_LEDGER_GUARD.set(guard)
            try:
                if mode == "missing":
                    avail = _replay_available(inst, cap_d, readers={})
                    assert avail is False
                else:
                    with pytest.raises(ReadRefusalError) as direct_exc:
                        _replay_available(inst, cap_d, readers={})
                    assert direct_exc.value.http_status == 503
                    assert (
                        direct_exc.value.error_code
                        == "cruxible.read.historical_build_memory_budget_exceeded"
                    )
            finally:
                dl_mod._ACTIVE_DIRECT_LEDGER_GUARD.reset(token)
        assert fake_source_path not in blob_calls


def test_f7_sqlite_write_tx_headroom_refuses_120_captures_under_4mib_while_allowing_1mib_passage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding 7 + M1: SQLite write-phase rollback-journal headroom stays reserved through
    an explicit BEGIN transaction across citation population until pre-commit sampling and
    COMMIT complete — refusing a 120-Capture Claim under a 4 MiB cap with 503 while still
    allowing a valid 1 MiB mapped-passage read under the same 4 MiB cap.
    """
    import hashlib

    from cruxible_client.contracts.authoring.models import (
        SnapshotSelectionObservation,
        SnapshotSelectionSelector,
    )
    from cruxible_client.contracts.captures import snapshot_source_capture_contract
    from cruxible_client.contracts.sources import SnapshotSourceSpec
    from cruxible_core.runtime import direct_ledger as dl_mod

    inst, _owner = seed_write_surface(tmp_path)
    inst.retention = RetentionSettings(generations=2)
    open_cc = foreign_source_capture_contract(SOURCE).model_copy(update={"body_access": "open"})
    big_snap_cc = snapshot_source_capture_contract("snap.f7-1mib").model_copy(
        update={"body_access": "open"}
    )
    accept_tree(
        inst,
        {
            capture_contract_path(open_cc.identity.name): render_capture_contract(open_cc),
            capture_contract_path(big_snap_cc.identity.name): render_capture_contract(big_snap_cc),
        },
        name="f7-contracts",
    )

    # 1. Seed a single Claim with 120 distinct working-selection Captures in one write +
    #    119 attached evidence writes? Even faster: attach 119 distinct ClaimEvidenceAttachments
    #    on WI1#status in ONE accepted tree!
    _write(
        inst,
        SetChange(
            subject=WI1,
            field="status",
            value="ready",
            evidence=SectionEvidence(
                file=SOURCE,
                section=("S000",),
                observation=observed(b"# S000\nCapture-000\n", ("S000",)),
            ),
        ),
        because="Seed base Claim for 120-Capture write-tx test.",
    )
    claim_120_id = _claim_id_for(inst, WI1, "status")

    # Seed a separate valid Claim with a 1 MiB mapped passage on WI2#status.
    one_mib_body = b"ValidOneMiBPassage-" + (b"X" * (1024 * 1024 - 19))
    one_mib_digest = "sha256:" + hashlib.sha256(one_mib_body).hexdigest()
    inst.body_store().store(one_mib_body)
    w_1mib = service_playbill_write(
        inst,
        request=WriteRequest.model_validate(
            {
                "because": "Seed valid 1 MiB mapped-passage Claim.",
                "sources": [
                    {
                        "source_id": "snap.f7-1mib",
                        "spec": SnapshotSourceSpec(
                            body_digest=one_mib_digest, byte_length=len(one_mib_body)
                        ).model_dump(mode="json"),
                    }
                ],
                "changes": [
                    {
                        "op": "set",
                        "subject": WI2,
                        "field": "status",
                        "value": "ready",
                        "evidence": {
                            "kind": "snapshot",
                            "source_id": "snap.f7-1mib",
                            "whole": True,
                            "observation": SnapshotSelectionObservation(
                                source_id="snap.f7-1mib",
                                source_content_digest=one_mib_digest,
                                source_byte_length=len(one_mib_body),
                                selector=SnapshotSelectionSelector(mode="whole"),
                                selected_bytes_digest=one_mib_digest,
                            ).model_dump(mode="json"),
                        },
                    }
                ],
                "full_ids": True,
            }
        ),
        caller=caller(),
    )
    assert w_1mib.status == "accepted", w_1mib
    claim_1mib_id = w_1mib.changes[0].claim
    assert claim_1mib_id is not None

    # Write 119 distinct additional working-selection inline Captures on claim_120_id
    # (120 distinct Captures total) in one accepted tree.
    from cruxible_client.contracts.captures import capture_digest as compute_capture_digest
    from cruxible_client.contracts.captures import render_capture_envelope
    from cruxible_client.contracts.claims import ClaimCitation, claim_citation_id

    tree_cur = dict(inst.tree_at(inst.accepted_coordinate().git_oid))
    c_path = claim_path(claim_120_id)
    base_claim = parse_claim(tree_cur[c_path], path=c_path)
    base_cap_digest = base_claim.backing.capture_digests[0]
    base_env = cm_mod.capture_envelope(
        inst.body_store(),
        base_cap_digest,
        access=BodyAccessContext(principal_id="owner", can_read_body=True),
    )
    extra_digests: list[str] = [base_cap_digest]
    extra_citations: list[ClaimCitation] = list(base_claim.backing.citations)
    for idx in range(1, 120):
        body_i = f"# S{idx:03d}\nCapture-{idx:03d}-" + ("z" * 128) + "\n"
        body_bytes = body_i.encode("utf-8")
        body_dig = inst.body_store().store(body_bytes).digest
        new_source = base_env.source.model_copy(
            update={
                "selector": {
                    **dict(base_env.source.selector),
                    "section": [f"S{idx:03d}"],
                },
            }
        )
        new_commitment = base_env.commitment.model_copy(
            update={"digest": body_dig, "byte_length": len(body_bytes)}
        )
        new_env = base_env.model_copy(update={"source": new_source, "commitment": new_commitment})
        raw_env = render_capture_envelope(new_env)
        cap_dig = compute_capture_digest(new_env).tagged
        inst.body_store().store(raw_env)
        extra_digests.append(cap_dig)
        extra_citations.append(
            ClaimCitation(
                citation_id=claim_citation_id(
                    base_claim.identity,
                    capture_digest=cap_dig,
                    role="copy",
                    origin="independent",
                ).tagged,
                capture_digest=cap_dig,
                role="copy",
                origin="independent",
            )
        )
    updated_120 = base_claim.model_copy(
        update={
            "backing": base_claim.backing.model_copy(
                update={
                    "capture_digests": tuple(sorted(set(extra_digests))),
                    "citations": tuple(sorted(extra_citations, key=lambda c: c.citation_id)),
                }
            ),
            "lifecycle": base_claim.lifecycle.model_copy(
                update={"predecessor_digest": claim_artifact_digest(base_claim).tagged}
            ),
        }
    )
    tree_cur[c_path] = render_claim(updated_120)
    _accept_historical_derivation_tree(inst, tree_cur)
    evicted = inst.accepted_coordinate()

    for step in range(4):
        _write(inst, SetChange(subject=WI3, field="title", value=f"evict-f7-{step}"))
    inst.evict_projection_pieces()
    assert not inst.has_retained_projection(evicted)

    cap_4mib = HistoricalProjectionCoordinator(
        budget=HistoricalProjectionBudget(
            max_build_memory_bytes=4 * 1024 * 1024,
            cache_max_bytes=0,
        )
    )
    inst.set_historical_projection_coordinator(cap_4mib)
    access = BodyAccessContext(principal_id="reader", can_read_body=True)

    # 1. Valid 1 MiB mapped-passage read MUST succeed under 4 MiB with 0 full builds,
    #    and M1: SQLite memory resampling during citation population must observe
    #    `conn.in_transaction is True` until COMMIT completes (then `False` post-commit).
    tx_states: list[tuple[str, bool]] = []
    orig_mem_usage = dl_mod._sqlite_memory_usage_bytes
    orig_end_tx = dl_mod.DirectLedgerBudgetGuard.end_sqlite_write_transaction

    def _spy_mem_usage(conn: sqlite3.Connection, *, include_journal: bool = True) -> int:
        tx_states.append(("sample", bool(conn.in_transaction)))
        return orig_mem_usage(conn, include_journal=include_journal)

    def _spy_end_tx(self: Any, *args: Any, **kwargs: Any) -> Any:
        tx_states.append(("end_tx", bool(self._sqlite_write_tx_active)))
        return orig_end_tx(self, *args, **kwargs)

    _clear_all_cold_caches(inst)
    with monkeypatch.context() as patch:
        patch.setattr(dl_mod, "_sqlite_memory_usage_bytes", _spy_mem_usage)
        patch.setattr(dl_mod.DirectLedgerBudgetGuard, "end_sqlite_write_transaction", _spy_end_tx)
        ok_1mib = service_playbill_get(
            inst,
            request=GetRequest(
                ref=claim_1mib_id,
                detail="evidence",
                at=evicted.git_oid,
                evaluation_time=FIXED_EVAL_TIME,
                full_ids=True,
            ),
            access=access,
        )
    assert isinstance(ok_1mib.evidence, GetEvidence)
    assert len(ok_1mib.evidence.captures) == 1
    assert ok_1mib.evidence.captures[0].passage is not None
    assert ok_1mib.evidence.captures[0].passage.startswith("ValidOneMiBPassage-")
    assert cap_4mib.stats().builds_started == 0
    # Verify explicit BEGIN transaction ordering: every pre-commit sample in Phase 1 and
    # Phase 2b saw `in_transaction=True`, followed by post-commit `in_transaction=False`
    # immediately before `end_sqlite_write_transaction`.
    end_indices = [idx for idx, (kind, _flag) in enumerate(tx_states) if kind == "end_tx"]
    assert len(end_indices) >= 2, f"Expected Phase 1 + Phase 2b transactions: {tx_states}"
    prev = 0
    for end_idx in end_indices:
        phase_samples = [flag for kind, flag in tx_states[prev:end_idx] if kind == "sample"]
        assert len(phase_samples) >= 2, (
            f"Missing pre/post-commit samples: {tx_states[prev:end_idx]}"
        )
        assert all(phase_samples[:-1]), (
            f"All write-phase samples before COMMIT must have in_transaction=True: {phase_samples}"
        )
        assert phase_samples[-1] is False, (
            f"Post-commit sample before end_sqlite_write_transaction must have "
            f"in_transaction=False: {phase_samples}"
        )
        prev = end_idx + 1

    # 2. 120-Capture Claim MUST be refused with typed 503 BEFORE COMMIT under the same 4 MiB cap!
    _clear_all_cold_caches(inst)
    with pytest.raises(ReadRefusalError) as cap_exc:
        service_playbill_get(
            inst,
            request=GetRequest(
                ref=claim_120_id,
                detail="evidence",
                at=evicted.git_oid,
                evaluation_time=FIXED_EVAL_TIME,
                full_ids=True,
            ),
            access=access,
        )
    assert cap_exc.value.http_status == 503
    assert cap_exc.value.error_code == "cruxible.read.historical_build_memory_budget_exceeded"
    assert cap_4mib.stats().builds_started == 0


def test_r3_mixed_proof_after_replace_fails_closed_when_metadata_missing(
    tmp_path: Path,
) -> None:
    """R3 Finding 1 (1A — strict C14 fail-closed): replacing a mixed Claim (1 open readable +
    1 restricted Capture) under revision_evidence='replace' removes the restricted Capture from
    HEAD. When the historical restricted Capture envelope is also missing from CAS (`not complete`),
    evicted direct-ledger MUST fail closed on ALL spans (`every_span=True`):
    (a) identical-content open + restricted Captures: BOTH retained MVCC and evicted direct-ledger
        strip all spans (`[[], []]`) — exact parity and zero C14 leak of shared content;
    (b) distinct-content open + restricted Captures: evicted direct-ledger strips all spans
        fail-closed (`[[], []]`, zero builds, preserving BodyRestricted notice) rather than
        risking disclosure of an ambiguous span, while privileged reads and restored-CAS reads
        preserve exact byte-for-byte parity with retained MVCC.
    """
    import hashlib

    from cruxible_client.contracts.authoring.models import (
        SnapshotSelectionObservation,
        SnapshotSelectionSelector,
    )
    from cruxible_client.contracts.captures import snapshot_source_capture_contract
    from cruxible_client.contracts.claims import claim_citation_references
    from cruxible_client.contracts.policies import (
        ClaimEvidenceAdmissionPolicy,
        ClaimEvidenceAdmissionRule,
    )
    from cruxible_client.contracts.sources import SnapshotSourceSpec
    from tests.core_support._write_support import _claim_type as write_claim_type

    def _span_lists(node: Any) -> list[list[str]]:
        out: list[list[str]] = []
        if isinstance(node, dict):
            for k, v in node.items():
                if k == "spans" and isinstance(v, list):
                    out.append(
                        [
                            str(s["content_digest"])
                            for s in v
                            if isinstance(s, dict) and isinstance(s.get("content_digest"), str)
                        ]
                    )
                else:
                    out.extend(_span_lists(v))
        elif isinstance(node, list):
            for item in node:
                out.extend(_span_lists(item))
        return out

    owner = BodyAccessContext(principal_id="owner", can_read_body=True, can_read_restricted=True)
    unpriv = BodyAccessContext(principal_id="reader", can_read_body=True, can_read_restricted=False)

    for case_name, open_bytes, sec_bytes in (
        ("identical", b"R3SharedSecretPayload\n", b"R3SharedSecretPayload\n"),
        ("distinct", b"R3OpenReadableSpan\n", b"R3SecretWithheldSpan\n"),
    ):
        case_dir = tmp_path / f"case-{case_name}"
        case_dir.mkdir(parents=True)
        inst, _owner = seed_write_surface(case_dir)
        inst.retention = RetentionSettings(generations=3)

        open_cc = snapshot_source_capture_contract("snap.r2-open").model_copy(
            update={"body_access": "open"}
        )
        open_cc_v2 = snapshot_source_capture_contract("snap.r2-open-v2").model_copy(
            update={"body_access": "open"}
        )
        sealed_cc = snapshot_source_capture_contract("snap.r2-secret").model_copy(
            update={"body_access": "restricted"}
        )
        pred = f"{KIND}.r2_replace_mix"
        ct = write_claim_type("r2_replace_mix", value_type={"type": "string"}).model_copy(
            update={
                "revision_evidence": "replace",
                "evidence_admission_policy": ClaimEvidenceAdmissionPolicy(
                    rules=(
                        ClaimEvidenceAdmissionRule(
                            rule_id="r2-direct",
                            claim_roles=("observation",),
                            capture_contracts=(
                                open_cc.identity.name,
                                open_cc_v2.identity.name,
                                sealed_cc.identity.name,
                            ),
                            admission="direct",
                            subject_binding="exact_claim_subject",
                        ),
                    )
                ),
            }
        )
        accept_tree(
            inst,
            {
                claim_type_path(pred): render_claim_type(ct),
                capture_contract_path(open_cc.identity.name): render_capture_contract(open_cc),
                capture_contract_path(open_cc_v2.identity.name): render_capture_contract(
                    open_cc_v2
                ),
                capture_contract_path(sealed_cc.identity.name): render_capture_contract(sealed_cc),
            },
            name=f"r3-replace-contracts-{case_name}",
        )

        def _stage_snap(
            source_id: str, payload: bytes, _inst: PlaybillInstance = inst
        ) -> tuple[dict[str, Any], dict[str, Any], str]:
            digest = "sha256:" + hashlib.sha256(payload).hexdigest()
            _inst.body_store().store(payload)
            src = {
                "source_id": source_id,
                "spec": SnapshotSourceSpec(body_digest=digest, byte_length=len(payload)).model_dump(
                    mode="json"
                ),
            }
            obs = SnapshotSelectionObservation(
                source_id=source_id,
                source_content_digest=digest,
                source_byte_length=len(payload),
                selector=SnapshotSelectionSelector(mode="whole"),
                selected_bytes_digest=digest,
            )
            return (
                src,
                {
                    "kind": "snapshot",
                    "source_id": source_id,
                    "whole": True,
                    "observation": obs.model_dump(mode="json"),
                },
                digest,
            )

        src_open, ev_open, commit_open = _stage_snap("snap.r2-open", open_bytes)
        src_sec, ev_sec, commit_sec = _stage_snap("snap.r2-secret", sec_bytes)
        w1 = service_playbill_write(
            inst,
            request=WriteRequest.model_validate(
                {
                    "because": f"Seed mixed open+restricted Claim ({case_name}).",
                    "sources": [src_open, src_sec],
                    "changes": [
                        {
                            "op": "set",
                            "subject": WI1,
                            "field": "r2_replace_mix",
                            "value": f"v1-mixed-{case_name}",
                            "evidence": [ev_open, ev_sec],
                        }
                    ],
                    "full_ids": True,
                }
            ),
            caller=caller(),
        )
        assert w1.status == "accepted", w1
        claim_id = w1.changes[0].claim
        assert claim_id is not None
        target_coord = inst.accepted_coordinate()

        with inst.bind_accepted_projection(target_coord, allow_historical_build=True) as proj:
            raw_c = proj.typed.source(f"Claim:{claim_id}")
        digests = [ref.capture_digest for ref in claim_citation_references(raw_c)]
        sec_digests = [
            d
            for d in digests
            if cm_mod.capture_envelope(inst.body_store(), d, access=owner).source.source_identity
            == "snap.r2-secret"
        ]
        assert len(sec_digests) == 1
        sec_digest = sec_digests[0]

        # Revise Claim at HEAD with revision_evidence="replace" so restricted Capture leaves HEAD!
        src_v2, ev_v2, _ = _stage_snap("snap.r2-open-v2", b"R3ReplacementOpenOnly\n")
        w2 = service_playbill_write(
            inst,
            request=WriteRequest.model_validate(
                {
                    "because": "Replace mixed Claim evidence so restricted Capture leaves HEAD.",
                    "sources": [src_v2],
                    "changes": [
                        {
                            "op": "set",
                            "subject": WI1,
                            "field": "r2_replace_mix",
                            "value": f"v2-open-only-{case_name}",
                            "evidence": ev_v2,
                        }
                    ],
                    "full_ids": True,
                }
            ),
            caller=caller(),
        )
        assert w2.status == "accepted", w2
        head_coord = inst.accepted_coordinate()
        assert inst.has_retained_projection(target_coord)
        with inst.bind_accepted_projection(head_coord) as head_proj:
            assert (
                head_proj.typed.connection.execute(
                    "SELECT 1 FROM captures WHERE capture_digest = ?", (sec_digest,)
                ).fetchone()
                is None
            ), "Restricted Capture must have left HEAD captures table"

        # Delete historical restricted Capture envelope from CAS (`complete=False` on evicted read).
        store = inst.body_store()
        sec_path = store._path(sec_digest)
        orig_sec = sec_path.read_bytes()
        sec_path.unlink()
        assert store.availability(sec_digest) == "missing"

        try:
            _clear_all_cold_caches(inst)
            ret_proof = service_playbill_get(
                inst,
                request=GetRequest(
                    ref=claim_id,
                    detail="proof",
                    at=target_coord.git_oid,
                    evaluation_time=FIXED_EVAL_TIME,
                    full_coordinate=True,
                    full_ids=True,
                ),
                access=unpriv,
            )
            assert ret_proof.proof is not None
            ret_spans = _span_lists(ret_proof.proof)
            if case_name == "identical":
                assert ret_spans and all(s == [] for s in ret_spans), ret_spans
            else:
                ret_nonempty = [s for s in ret_spans if s]
                assert len(ret_nonempty) >= 2 and all(s == [commit_open] for s in ret_nonempty)
                assert all(commit_sec not in s for s in ret_spans)

            for step in range(4):
                _write(
                    inst,
                    SetChange(subject=WI2, field="title", value=f"evict-r3-{case_name}-{step}"),
                )
            inst.evict_projection_pieces()
            assert not inst.has_retained_projection(target_coord)

            before = inst.historical_projections.stats()
            _clear_all_cold_caches(inst)
            ev_proof = service_playbill_get(
                inst,
                request=GetRequest(
                    ref=claim_id,
                    detail="proof",
                    at=target_coord.git_oid,
                    evaluation_time=FIXED_EVAL_TIME,
                    full_coordinate=True,
                    full_ids=True,
                ),
                access=unpriv,
            )
            after = inst.historical_projections.stats()
            assert after.builds_started - before.builds_started == 0
            assert ev_proof.proof is not None
            ev_spans = _span_lists(ev_proof.proof)
            # Strict 1A C14 fail-closed: when restricted metadata is unavailable (`not complete`),
            # ALL spans are withheld on BOTH identical-content AND distinct-content mixed Claims!
            assert ev_spans and all(s == [] for s in ev_spans), (
                f"Expected strict fail-closed empty spans for {case_name}: {ev_spans}"
            )
            assert isinstance(ev_proof.proof.get("withheld"), dict)
            assert sec_digest in ev_proof.proof["withheld"]["capture_digests"]
            if case_name == "identical":
                assert ev_proof.model_dump(mode="json") == ret_proof.model_dump(mode="json")
        finally:
            sec_path.write_bytes(orig_sec)
            assert store.availability(sec_digest) == "present"

        # Once the restricted envelope is restored in CAS, privileged owner reads preserve
        # exact parity with zero builds.
        _clear_all_cold_caches(inst)
        priv_ev = service_playbill_get(
            inst,
            request=GetRequest(
                ref=claim_id,
                detail="proof",
                at=target_coord.git_oid,
                evaluation_time=FIXED_EVAL_TIME,
                full_coordinate=True,
                full_ids=True,
            ),
            access=owner,
        )
        assert priv_ev.proof is not None
        priv_spans = _span_lists(priv_ev.proof)
        assert any(commit_open in s for s in priv_spans)
        inst._accepted_history_index.close()


def test_r2_historical_why_preserves_retirement_context_span_and_shared_restricted_capture(
    tmp_path: Path,
) -> None:
    """R2 Finding 3: evicted historical detail='why' preserves retirement_context identically
    to retained MVCC for BOTH:
    (a) same_version_span across cross-predicate same-Subject retired + live Claims;
    (b) shared restricted Capture ('capture' relation) on both same-Subject and cross-Subject
        Claims hydrated from HEAD with zero CAS reads on the restricted Capture.
    """
    import hashlib

    from cruxible_client.contracts.authoring.models import (
        SnapshotSelectionObservation,
        SnapshotSelectionSelector,
    )
    from cruxible_client.contracts.captures import snapshot_source_capture_contract
    from cruxible_client.contracts.policies import (
        ClaimEvidenceAdmissionPolicy,
        ClaimEvidenceAdmissionRule,
    )
    from cruxible_client.contracts.sources import SnapshotSourceSpec
    from cruxible_client.contracts.write import CaptureEvidence
    from tests.core_support._write_support import _claim_type as write_claim_type

    inst, _owner = seed_write_surface(tmp_path)
    inst.retention = RetentionSettings(generations=2)

    open_cc = foreign_source_capture_contract(SOURCE).model_copy(update={"body_access": "open"})
    sealed_src = "snap.r2-sealed-why"
    sealed_cc = snapshot_source_capture_contract(sealed_src).model_copy(
        update={"body_access": "restricted"}
    )
    shared_rule = ClaimEvidenceAdmissionRule(
        rule_id="r2-why-shared",
        claim_roles=("observation",),
        capture_contracts=(sealed_cc.identity.name,),
        admission="direct",
        subject_binding="exact_claim_subject",
    )
    shared_orig_ct = write_claim_type(
        "shared_cap_origin", value_type={"type": "string"}
    ).model_copy(
        update={
            "evidence_requirement": "captured",
            "evidence_admission_policy": ClaimEvidenceAdmissionPolicy(rules=(shared_rule,)),
        }
    )
    shared_ct = write_claim_type("shared_cap_note", value_type={"type": "string"}).model_copy(
        update={
            "evidence_requirement": "captured",
            "evidence_admission_policy": ClaimEvidenceAdmissionPolicy(rules=(shared_rule,)),
        }
    )
    accept_tree(
        inst,
        {
            claim_type_path(f"{KIND}.shared_cap_origin"): render_claim_type(shared_orig_ct),
            claim_type_path(f"{KIND}.shared_cap_note"): render_claim_type(shared_ct),
            capture_contract_path(open_cc.identity.name): render_capture_contract(open_cc),
            capture_contract_path(sealed_cc.identity.name): render_capture_contract(sealed_cc),
        },
        name="r2-why-contracts",
    )

    # (a) Cross-predicate same-Subject Claims sharing overlapping spans of the SAME source version
    #     via two distinct sections (`Shared` and `Shared > Sub`) -> `same_version_span`!
    shared_doc = b"# Shared\nParent lead.\n## Sub\nNested detail.\n"
    _write(
        inst,
        SetChange(
            subject=WI1,
            field="status",
            value="ready",
            evidence=SectionEvidence(
                file=SOURCE,
                section=("Shared",),
                observation=observed(shared_doc, ("Shared",)),
            ),
        ),
        SetChange(
            subject=WI1,
            field="title",
            value="shared-span-title",
            evidence=SectionEvidence(
                file=SOURCE,
                section=("Shared", "Sub"),
                observation=observed(shared_doc, ("Shared", "Sub")),
            ),
        ),
        because="Seed cross-predicate same-Subject Claims on overlapping spans.",
    )
    retired_span_id = _claim_id_for(inst, WI1, "status")
    live_span_id = _claim_id_for(inst, WI1, "title")
    _write(inst, RetireChange(target=retired_span_id), because="Retire status Claim.")

    # (b) Claims sharing ONE restricted Capture (same-Subject AND cross-Subject!),
    #     one retired and two live, with the restricted Capture remaining live at HEAD.
    sealed_doc = b"Shared restricted snapshot observation.\n"
    sealed_dig = "sha256:" + hashlib.sha256(sealed_doc).hexdigest()
    inst.body_store().store(sealed_doc)
    w_orig = service_playbill_write(
        inst,
        request=WriteRequest.model_validate(
            {
                "because": "Seed retired restricted Claim.",
                "sources": [
                    {
                        "source_id": sealed_src,
                        "spec": SnapshotSourceSpec(
                            body_digest=sealed_dig, byte_length=len(sealed_doc)
                        ).model_dump(mode="json"),
                    }
                ],
                "changes": [
                    {
                        "op": "set",
                        "subject": WI2,
                        "field": "shared_cap_origin",
                        "value": "origin-sealed",
                        "evidence": {
                            "kind": "snapshot",
                            "source_id": sealed_src,
                            "whole": True,
                            "observation": SnapshotSelectionObservation(
                                source_id=sealed_src,
                                source_content_digest=sealed_dig,
                                source_byte_length=len(sealed_doc),
                                selector=SnapshotSelectionSelector(mode="whole"),
                                selected_bytes_digest=sealed_dig,
                            ).model_dump(mode="json"),
                        },
                    }
                ],
                "full_ids": True,
            }
        ),
        caller=caller(),
    )
    assert w_orig.status == "accepted", w_orig.model_dump(mode="json")
    retired_cap_id = w_orig.changes[0].claim
    assert retired_cap_id is not None
    with inst.bind_accepted_projection(inst.accepted_coordinate()) as proj:
        shared_cap_digest = proj.typed.source(f"Claim:{retired_cap_id}").backing.capture_digests[0]
    _write(
        inst,
        SetChange(
            subject=WI2,
            field="shared_cap_note",
            value="same-subj-shared-restricted",
            evidence=CaptureEvidence(capture=shared_cap_digest),
        ),
        SetChange(
            subject=WI3,
            field="shared_cap_note",
            value="cross-subj-shared-restricted",
            evidence=CaptureEvidence(capture=shared_cap_digest),
        ),
        because="Share exact restricted Capture across same-Subject and cross-Subject live Claims.",
    )
    live_same_subj_cap_id = _claim_id_for(inst, WI2, "shared_cap_note")
    live_cross_subj_cap_id = _claim_id_for(inst, WI3, "shared_cap_note")
    _write(inst, RetireChange(target=retired_cap_id), because="Retire original restricted Claim.")

    target_coord = inst.accepted_coordinate()
    assert inst.has_retained_projection(target_coord)

    unpriv = BodyAccessContext(principal_id="reader", can_read_body=True, can_read_restricted=False)
    priv = BodyAccessContext(principal_id="owner", can_read_body=True, can_read_restricted=True)

    # Capture retained MVCC baselines for all 3 Claims under both unprivileged & privileged callers.
    retained: dict[tuple[str, str], Any] = {}
    for cid in (live_span_id, live_same_subj_cap_id, live_cross_subj_cap_id):
        for acc_label, acc in (("unpriv", unpriv), ("priv", priv)):
            res = service_playbill_get(
                inst,
                request=GetRequest(
                    ref=cid,
                    detail="why",
                    at=target_coord.git_oid,
                    evaluation_time=FIXED_EVAL_TIME,
                    full_coordinate=True,
                    full_ids=True,
                ),
                access=acc,
            )
            assert res.why is not None
            rc = res.why.get("retirement_context")
            assert rc is not None, f"Expected retirement_context for {cid} ({acc_label})"
            kinds = {item["relation_kind"] for item in rc["shared_with_retired"]}
            if cid == live_span_id:
                assert "same_version_span" in kinds, rc
            else:
                assert "capture" in kinds, rc
            retained[(cid, acc_label)] = res

    for step in range(4):
        _write(inst, SetChange(subject=WI4, field="title", value=f"evict-r2-why-{step}"))
    inst.evict_projection_pieces()
    assert not inst.has_retained_projection(target_coord)

    before = inst.historical_projections.stats()
    for cid in (live_span_id, live_same_subj_cap_id, live_cross_subj_cap_id):
        for acc_label, acc in (("unpriv", unpriv), ("priv", priv)):
            _clear_all_cold_caches(inst)
            ev = service_playbill_get(
                inst,
                request=GetRequest(
                    ref=cid,
                    detail="why",
                    at=target_coord.git_oid,
                    evaluation_time=FIXED_EVAL_TIME,
                    full_coordinate=True,
                    full_ids=True,
                ),
                access=acc,
            )
            assert ev.model_dump(mode="json") == retained[(cid, acc_label)].model_dump(
                mode="json"
            ), f"Historical why parity mismatch for {cid} ({acc_label})"
    after = inst.historical_projections.stats()
    assert after.builds_started - before.builds_started == 0


def test_r2_hydrated_restricted_capture_respects_max_citation_envelope_bytes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R2 Finding 4: a ~1,920-byte hydrated restricted Capture MUST NOT bypass
    max_citation_envelope_bytes=64 for EITHER unprivileged or privileged callers across
    evidence, proof, and summary — refusing with typed 503 BEFORE reading CAS bytes.
    """
    inst, _owner = seed_write_surface(tmp_path)
    inst.retention = RetentionSettings(generations=2)

    sealed = foreign_source_capture_contract(SOURCE).model_copy(
        update={"body_access": "restricted"}
    )
    accept_tree(
        inst,
        {capture_contract_path(sealed.identity.name): render_capture_contract(sealed)},
        name="r2-f4-sealed",
    )
    long_heading = "BudgetCheck-" + ("Q" * 900)
    doc_bytes = f"# {long_heading}\nOversized restricted envelope body.\n".encode("utf-8")
    _write(
        inst,
        SetChange(
            subject=WI1,
            field="status",
            value="ready",
            evidence=SectionEvidence(
                file=SOURCE,
                section=(long_heading,),
                observation=observed(doc_bytes, (long_heading,)),
            ),
        ),
        because="Seed hydrated restricted Capture > 1500 bytes for max_citation_envelope_bytes.",
    )
    claim_id = _claim_id_for(inst, WI1, "status")
    target_coord = inst.accepted_coordinate()
    with inst.bind_accepted_projection(target_coord, allow_historical_build=True) as proj:
        cap_digest = proj.typed.source(f"Claim:{claim_id}").backing.capture_digests[0]
    env_size = inst.body_store()._path(cap_digest).stat().st_size
    assert env_size >= 1500, f"Expected envelope >= 1500 bytes, got {env_size}"

    for step in range(4):
        _write(inst, SetChange(subject=WI2, field="title", value=f"evict-r2-f4-{step}"))
    inst.evict_projection_pieces()
    assert not inst.has_retained_projection(target_coord)
    # Confirm Capture is still present in HEAD captures table so unprivileged path hydrates it!
    with inst.bind_accepted_projection(inst.accepted_coordinate()) as head_proj:
        assert (
            head_proj.typed.connection.execute(
                "SELECT 1 FROM captures WHERE capture_digest = ?", (cap_digest,)
            ).fetchone()
            is not None
        )

    tight_mgr = HistoricalProjectionCoordinator(
        budget=HistoricalProjectionBudget(
            max_citation_envelope_bytes=64,
            cache_max_bytes=0,
        )
    )
    inst.set_historical_projection_coordinator(tight_mgr)

    unpriv = BodyAccessContext(principal_id="reader", can_read_body=True, can_read_restricted=False)
    priv = BodyAccessContext(principal_id="owner", can_read_body=True, can_read_restricted=True)

    cas_reads: list[str] = []
    orig_cas = ContentAddressedBodyStore._verified_bytes

    def _spy_cas(self: ContentAddressedBodyStore, digest: str, *args: Any, **kwargs: Any) -> bytes:
        if digest == cap_digest:
            cas_reads.append(digest)
        return orig_cas(self, digest, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(ContentAddressedBodyStore, "_verified_bytes", _spy_cas)
        for detail in ("evidence", "proof", "summary"):
            for acc_label, acc in (("unprivileged", unpriv), ("privileged", priv)):
                cas_reads.clear()
                _clear_all_cold_caches(inst)
                with pytest.raises(ReadRefusalError) as exc_info:
                    service_playbill_get(
                        inst,
                        request=GetRequest(
                            ref=claim_id,
                            detail=detail,
                            at=target_coord.git_oid,
                            evaluation_time=FIXED_EVAL_TIME,
                            full_coordinate=True,
                            full_ids=True,
                        ),
                        access=acc,
                    )
                assert exc_info.value.http_status == 503, (detail, acc_label, exc_info.value)
                assert (
                    exc_info.value.error_code
                    == "cruxible.read.historical_build_memory_budget_exceeded"
                )
                assert not cas_reads, (
                    f"detail={detail} access={acc_label} opened over-budget envelope: {cas_reads}"
                )
    assert tight_mgr.stats().builds_started == 0


def test_r2_bounded_dependent_hint_mvcc_and_direct_ledger_5a_parity(
    tmp_path: Path,
) -> None:
    """R2 Finding 5 (Maintainer Ruling 5a): BOTH retained MVCC and evicted direct-ledger
    evaluate the exact same bounded candidate/row policy and return IDENTICAL hints +
    bounded SQLite VM steps across:
    (a) 43 retired dependents x 3 historical edges each (= 129 rows > row_cap=128) -> True == True;
    (b) 1 retired edge repeated 129 vs 4,000 times -> True == True with flat VM steps on BOTH;
    (c) live-edge control -> True == True, and below-cap retired control -> False == False.
    """
    access = BodyAccessContext(principal_id="reader", can_read_body=True)

    def _measure_summary(inst: PlaybillInstance, *, root_id: str, oid: str) -> tuple[Any, int]:
        vm_steps = 0

        def _tick() -> int:
            nonlocal vm_steps
            vm_steps += 1
            return 0

        with inst.accepted_history_reader() as hr:
            hist_conn = hr._connection
        hist_conn.set_progress_handler(_tick, 1)
        try:
            _clear_all_cold_caches(inst)
            res = service_playbill_get(
                inst,
                request=GetRequest(
                    ref=root_id,
                    detail="summary",
                    at=oid,
                    evaluation_time=FIXED_EVAL_TIME,
                    full_coordinate=True,
                    full_ids=True,
                ),
                access=access,
            )
        finally:
            hist_conn.set_progress_handler(None, 0)
        return res, vm_steps

    # (a) 43 retired dependents x 3 historical edges each (= 129 rows > row_cap=128)
    dir_a = tmp_path / "case-43x3"
    dir_a.mkdir(parents=True)
    inst_a, _ = seed_write_surface(dir_a)
    inst_a.retention = RetentionSettings(generations=2)
    _allow_derivation_on_field(inst_a, "title")
    _write(
        inst_a,
        SetChange(subject=WI1, field="title", value="r5a-root-v1"),
        *(
            SetChange(subject=f"{KIND}/d43-{i:02d}", field="title", value=f"d43-{i:02d}")
            for i in range(43)
        ),
        because="Seed root + 43 dependents.",
    )
    root_a = _claim_id_for(inst_a, WI1, "title")
    root_a_digests: list[str] = []
    tree_a = dict(inst_a.tree_at(inst_a.accepted_coordinate().git_oid))
    root_a_digests.append(
        claim_artifact_digest(
            parse_claim(tree_a[claim_path(root_a)], path=claim_path(root_a))
        ).tagged
    )
    for root_rev in ("r5a-root-v2", "r5a-root-v3"):
        _write(inst_a, SetChange(subject=WI1, field="title", value=root_rev))
        cur_root_tree = inst_a.tree_at(inst_a.accepted_coordinate().git_oid)
        root_a_digests.append(
            claim_artifact_digest(
                parse_claim(cur_root_tree[claim_path(root_a)], path=claim_path(root_a))
            ).tagged
        )
    dep_paths_a = [
        p
        for p in sorted(tree_a)
        if p.startswith("claims/")
        and parse_claim(tree_a[p], path=p).statement.subject.artifact_path.startswith(
            f"subjects/{KIND}/d43-"
        )
        and parse_claim(tree_a[p], path=p).statement.predicate == f"{KIND}.title"
    ]
    assert len(dep_paths_a) == 43
    # Create 3 distinct input-digest edges per dependent (across root_a's 3 revisions) + retire
    # so delta artifact_links records 3 distinct historical edges x 43 = 129 rows (> row_cap=128)
    # across 43 distinct paths (< distinct_cap=64).
    for rev_idx in range(4):
        cur_tree = dict(inst_a.tree_at(inst_a.accepted_coordinate().git_oid))
        is_retire = rev_idx == 3
        for dp in dep_paths_a:
            dep = parse_claim(cur_tree[dp], path=dp)
            if is_retire:
                updated_dep = dep.model_copy(
                    update={
                        "lifecycle": dep.lifecycle.model_copy(
                            update={
                                "state": "retired",
                                "predecessor_digest": claim_artifact_digest(dep).tagged,
                            }
                        ),
                        "retirement": ClaimRetirementAttribution(reason="was-rescinded"),
                    }
                )
            else:
                non_claim_pins = tuple(pin for pin in dep.pins if pin.role != "input-claim")
                updated_dep = dep.model_copy(
                    update={
                        "pins": non_claim_pins,
                        "statement": dep.statement.model_copy(
                            update={
                                "role": "derivation",
                                "object": dep.statement.object.model_copy(
                                    update={"value": f"d43-rev-{rev_idx}"}
                                ),
                            }
                        ),
                        "backing": dep.backing.model_copy(
                            update={
                                "input_claim_digests": tuple(sorted(root_a_digests[: rev_idx + 1])),
                                "reducer_digest": "sha256:" + "8" * 64,
                            }
                        ),
                        "lifecycle": dep.lifecycle.model_copy(
                            update={
                                "state": "live",
                                "predecessor_digest": claim_artifact_digest(dep).tagged,
                            }
                        ),
                    }
                )
            cur_tree[dp] = render_claim(updated_dep)
        _accept_historical_derivation_tree(inst_a, cur_tree)

    coord_a = inst_a.accepted_coordinate()
    assert inst_a.has_retained_projection(coord_a)
    ret_a, _ = _measure_summary(inst_a, root_id=root_a, oid=coord_a.git_oid)
    assert isinstance(ret_a.card, GetClaimCard)
    assert _has_dependents_hint(ret_a.card) is True

    for step in range(4):
        _write(inst_a, SetChange(subject=WI2, field="title", value=f"evict-43x3-{step}"))
    inst_a.evict_projection_pieces()
    assert not inst_a.has_retained_projection(coord_a)
    before_a = inst_a.historical_projections.stats()
    ev_a, _ = _measure_summary(inst_a, root_id=root_a, oid=coord_a.git_oid)
    assert inst_a.historical_projections.stats().builds_started - before_a.builds_started == 0
    assert isinstance(ev_a.card, GetClaimCard)
    assert _has_dependents_hint(ev_a.card) is True
    assert ev_a.model_dump(mode="json") == ret_a.model_dump(mode="json")
    inst_a._accepted_history_index.close()

    # (b) 1 retired edge repeated 129 vs 4,000 times -> BOTH MVCC and direct-ledger return True
    #     with flat O(1) SQLite VM steps across 129 vs 4,000!
    rep_vm: dict[str, dict[int, int]] = {"mvcc": {}, "direct": {}}
    for repeat_count in (129, 4000):
        dir_b = tmp_path / f"case-rep-{repeat_count}"
        dir_b.mkdir(parents=True)
        inst_b, _ = seed_write_surface(dir_b)
        inst_b.retention = RetentionSettings(generations=2)
        _allow_derivation_on_field(inst_b, "title")
        _write(
            inst_b,
            SetChange(subject=WI1, field="title", value="rep-root-v1"),
            SetChange(subject=WI2, field="title", value="rep-dep-v1"),
        )
        root_b = _claim_id_for(inst_b, WI1, "title")
        dep_b = _claim_id_for(inst_b, WI2, "title")
        tree_b = inst_b.tree_at(inst_b.accepted_coordinate().git_oid)
        root_b_digest = claim_artifact_digest(
            parse_claim(tree_b[claim_path(root_b)], path=claim_path(root_b))
        ).tagged
        _attach_digest_only_input(
            inst_b, dependent_claim_id=dep_b, consumed_digest=root_b_digest, retire=True
        )
        coord_b = inst_b.accepted_coordinate()
        assert inst_b.has_retained_projection(coord_b)

        # Inject historical duplicate rows for the single retired edge into artifact_links.
        with inst_b.accepted_history_reader():
            pass
        writer = inst_b._accepted_history_index._writer
        assert writer is not None
        writer.execute("PRAGMA foreign_keys=OFF")
        dep_path_b = claim_path(dep_b)
        existing_rows = int(
            writer.execute(
                "SELECT COUNT(*) FROM artifact_links "
                "WHERE target_key = ? AND link_kind = 'claim_input_digest'",
                (root_b_digest,),
            ).fetchone()[0]
        )
        to_insert = max(0, repeat_count - existing_rows)
        writer.executemany(
            "INSERT OR IGNORE INTO artifact_links(sequence,target_key,source_path,link_kind) "
            "VALUES (?,?,?,?)",
            [
                (-i, root_b_digest, dep_path_b, "claim_input_digest")
                for i in range(1, to_insert + 1)
            ],
        )
        writer.commit()
        total_rows = int(
            writer.execute(
                "SELECT COUNT(*) FROM artifact_links "
                "WHERE target_key = ? AND link_kind = 'claim_input_digest'",
                (root_b_digest,),
            ).fetchone()[0]
        )
        assert total_rows == repeat_count, f"Expected exact {repeat_count} rows, got {total_rows}"
        inst_b._accepted_history_index._stamp = inst_b._accepted_history_index._file_stamp()
        inst_b._accepted_history_index.invalidate()

        ret_b, vm_mvcc = _measure_summary(inst_b, root_id=root_b, oid=coord_b.git_oid)
        assert isinstance(ret_b.card, GetClaimCard)
        assert _has_dependents_hint(ret_b.card) is True

        for step in range(4):
            _write(inst_b, SetChange(subject=WI3, field="title", value=f"evict-rep-{step}"))
        inst_b.evict_projection_pieces()
        assert not inst_b.has_retained_projection(coord_b)
        before_b = inst_b.historical_projections.stats()
        ev_b, vm_dl = _measure_summary(inst_b, root_id=root_b, oid=coord_b.git_oid)
        assert inst_b.historical_projections.stats().builds_started - before_b.builds_started == 0
        assert isinstance(ev_b.card, GetClaimCard)
        assert _has_dependents_hint(ev_b.card) is True
        assert ev_b.model_dump(mode="json") == ret_b.model_dump(mode="json")
        rep_vm["mvcc"][repeat_count] = vm_mvcc
        rep_vm["direct"][repeat_count] = vm_dl
        inst_b._accepted_history_index.close()

    assert rep_vm["mvcc"][4000] <= rep_vm["mvcc"][129] + 2500, f"MVCC VM steps grew: {rep_vm}"
    assert rep_vm["direct"][4000] <= rep_vm["direct"][129] + 2500, f"DL VM steps grew: {rep_vm}"

    # (c) Live-edge control + below-cap retired control -> exact True == True / False == False.
    dir_c = tmp_path / "case-controls"
    dir_c.mkdir(parents=True)
    inst_c, _ = seed_write_surface(dir_c)
    inst_c.retention = RetentionSettings(generations=2)
    _allow_derivation_on_field(inst_c, "title")
    _write(
        inst_c,
        SetChange(subject=WI1, field="title", value="ctrl-live-root"),
        SetChange(subject=WI2, field="title", value="ctrl-live-dep"),
        SetChange(subject=WI3, field="title", value="ctrl-ret-root"),
        SetChange(subject=WI4, field="title", value="ctrl-ret-dep"),
    )
    live_root = _claim_id_for(inst_c, WI1, "title")
    live_dep = _claim_id_for(inst_c, WI2, "title")
    ret_root = _claim_id_for(inst_c, WI3, "title")
    ret_dep = _claim_id_for(inst_c, WI4, "title")
    tree_c = inst_c.tree_at(inst_c.accepted_coordinate().git_oid)
    live_root_dig = claim_artifact_digest(
        parse_claim(tree_c[claim_path(live_root)], path=claim_path(live_root))
    ).tagged
    ret_root_dig = claim_artifact_digest(
        parse_claim(tree_c[claim_path(ret_root)], path=claim_path(ret_root))
    ).tagged
    _attach_digest_only_input(
        inst_c, dependent_claim_id=live_dep, consumed_digest=live_root_dig, retire=False
    )
    _attach_digest_only_input(
        inst_c, dependent_claim_id=ret_dep, consumed_digest=ret_root_dig, retire=True
    )
    coord_c = inst_c.accepted_coordinate()
    ret_live_c, _ = _measure_summary(inst_c, root_id=live_root, oid=coord_c.git_oid)
    ret_ret_c, _ = _measure_summary(inst_c, root_id=ret_root, oid=coord_c.git_oid)
    assert _has_dependents_hint(ret_live_c.card) is True
    assert _has_dependents_hint(ret_ret_c.card) is False

    for step in range(4):
        _write(inst_c, SetChange(subject=f"{KIND}/adv-c", field="title", value=f"adv-{step}"))
    inst_c.evict_projection_pieces()
    assert not inst_c.has_retained_projection(coord_c)
    ev_live_c, _ = _measure_summary(inst_c, root_id=live_root, oid=coord_c.git_oid)
    ev_ret_c, _ = _measure_summary(inst_c, root_id=ret_root, oid=coord_c.git_oid)
    assert ev_live_c.model_dump(mode="json") == ret_live_c.model_dump(mode="json")
    assert ev_ret_c.model_dump(mode="json") == ret_ret_c.model_dump(mode="json")
    inst_c._accepted_history_index.close()


def test_r3_historical_why_cross_subject_span_historical_only_link_and_completeness_bounds(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R3 Finding 2 (2A): bounded cross-Subject same_version_span/exact_external discovery,
    strict verification at coordinate `at`, historical-only link removal at HEAD, and
    completeness fallback (`direct_ledger_exact`) / typed 503 refusal (`prefer_direct_ledger`).
    """
    from dataclasses import replace

    from cruxible_client.contracts.policies import (
        ClaimEvidenceAdmissionPolicy,
        ClaimEvidenceAdmissionRule,
    )
    from cruxible_core.runtime import direct_ledger as dl_mod
    from tests.core_support._write_support import _claim_type as write_claim_type

    access = BodyAccessContext(principal_id="reader", can_read_body=True)
    inst, _owner = seed_write_surface(tmp_path)
    inst.retention = RetentionSettings(generations=2)

    open_cc = foreign_source_capture_contract(SOURCE).model_copy(update={"body_access": "open"})
    replace_ct = write_claim_type("r3_span_target", value_type={"type": "string"}).model_copy(
        update={
            "revision_evidence": "replace",
            "evidence_admission_policy": ClaimEvidenceAdmissionPolicy(
                rules=(
                    ClaimEvidenceAdmissionRule(
                        rule_id="r3-span-direct",
                        claim_roles=("observation",),
                        capture_contracts=(open_cc.identity.name,),
                        admission="direct",
                        subject_binding="exact_claim_subject",
                    ),
                )
            ),
        }
    )
    accept_tree(
        inst,
        {
            claim_type_path(f"{KIND}.r3_span_target"): render_claim_type(replace_ct),
            capture_contract_path(open_cc.identity.name): render_capture_contract(open_cc),
        },
        name="r3-span-contracts",
    )

    import base64
    import hashlib

    shared_doc = (
        b"# Intro\nLead.\n# Shared\nParent lead.\n## Sub\nNested detail.\n### Leaf\nLeaf text.\n"
    )
    alt_doc = b"# Other\nCompletely unrelated document.\n"

    def _span_obs(section: tuple[str, ...], start_byte: int, end_byte: int) -> Any:
        obs = observed(shared_doc, section)
        slice_bytes = shared_doc[start_byte:end_byte]
        return obs.model_copy(
            update={
                "selector": obs.selector.model_copy(
                    update={"start_byte": start_byte, "end_byte": end_byte}
                ),
                "selected_bytes_digest": "sha256:" + hashlib.sha256(slice_bytes).hexdigest(),
                "selected_content_base64": base64.b64encode(slice_bytes).decode("ascii"),
            }
        )

    sub_start = shared_doc.index(b"## Sub")
    leaf_start = shared_doc.index(b"### Leaf")
    doc_end = len(shared_doc)
    # 2 retired Claims on DIFFERENT Subjects (WI2, WI3) citing distinct overlapping parent spans
    # starting before WI1 (`[0, end)` and `[sub_start, end)`), 1 live Claim on WI4 citing
    # `[0, end)` that will ONLY be retired AFTER `target_coord`, and 1 live target Claim on WI1
    # citing `[leaf_start, end)` -> distinct Capture overlapping BOTH retired cross-Subject spans!
    _write(
        inst,
        SetChange(
            subject=WI2,
            field="status",
            value="ready",
            evidence=SectionEvidence(
                file=SOURCE,
                section=("Shared",),
                observation=_span_obs(("Shared",), 0, doc_end),
            ),
        ),
        SetChange(
            subject=WI3,
            field="status",
            value="ready",
            evidence=[
                SectionEvidence(
                    file=SOURCE,
                    section=("Intro",),
                    observation=_span_obs(("Intro",), 0, shared_doc.index(b"# Shared")),
                ),
                SectionEvidence(
                    file=SOURCE,
                    section=("Shared", "Sub"),
                    observation=_span_obs(("Shared", "Sub"), sub_start, doc_end),
                ),
            ],
        ),
        SetChange(
            subject=WI4,
            field="status",
            value="ready",
            evidence=SectionEvidence(
                file=SOURCE,
                section=("Shared",),
                observation=_span_obs(("Shared",), 0, doc_end),
            ),
        ),
        SetChange(
            subject=WI1,
            field="r3_span_target",
            value="live-cross-subject-span",
            evidence=SectionEvidence(
                file=SOURCE,
                section=("Shared", "Sub", "Leaf"),
                observation=_span_obs(("Shared", "Sub", "Leaf"), leaf_start, doc_end),
            ),
        ),
        because="Seed cross-Subject overlapping span Claims.",
    )
    ret_wi2 = _claim_id_for(inst, WI2, "status")
    ret_wi3 = _claim_id_for(inst, WI3, "status")
    later_ret_wi4 = _claim_id_for(inst, WI4, "status")
    live_wi1 = _claim_id_for(inst, WI1, "r3_span_target")

    _write(
        inst,
        RetireChange(target=ret_wi2),
        RetireChange(target=ret_wi3),
        because="Retire WI2 and WI3 Claims before target coordinate.",
    )
    target_coord = inst.accepted_coordinate()
    assert inst.has_retained_projection(target_coord)

    # Capture retained MVCC baseline at `target_coord`.
    ret_why = service_playbill_get(
        inst,
        request=GetRequest(
            ref=live_wi1,
            detail="why",
            at=target_coord.git_oid,
            evaluation_time=FIXED_EVAL_TIME,
            full_coordinate=True,
            full_ids=True,
        ),
        access=access,
    )
    assert ret_why.why is not None
    ret_rc = ret_why.why.get("retirement_context")
    assert ret_rc is not None
    span_rels = [
        item
        for item in ret_rc["shared_with_retired"]
        if item["relation_kind"] == "same_version_span"
    ]
    assert len(span_rels) == 1
    assert span_rels[0]["retired_claim_count"] == 2
    assert set(span_rels[0]["retired_claim_witnesses"]) == {
        f"Claim:{ret_wi2}",
        f"Claim:{ret_wi3}",
    }

    # Post-`target_coord` mutations:
    # (1) Retire WI4 AFTER `target_coord` (must NOT leak into `target_coord` retirement_context!).
    # (2) Replace WI1's evidence under `revision_evidence="replace"` so its old Capture
    #     LEAVES HEAD `captures` & `citation_group_members` completely!
    # (3) Evict `target_coord` from retained MVCC.
    with inst.bind_accepted_projection(target_coord, allow_historical_build=True) as proj:
        old_target_cap = proj.typed.source(f"Claim:{live_wi1}").backing.capture_digests[0]
    _write(inst, RetireChange(target=later_ret_wi4), because="Retire WI4 after target coordinate.")
    _write(
        inst,
        SetChange(
            subject=WI1,
            field="r3_span_target",
            value="replaced-head-value",
            evidence=SectionEvidence(
                file=SOURCE,
                section=("Other",),
                observation=observed(alt_doc, ("Other",)),
            ),
        ),
        because="Replace WI1 evidence so old target Capture leaves HEAD.",
    )
    for step in range(4):
        _write(inst, SetChange(subject=f"{KIND}/evict-2a", field="title", value=f"ev-{step}"))
    inst.evict_projection_pieces()
    assert not inst.has_retained_projection(target_coord)
    with inst.bind_accepted_projection(inst.accepted_coordinate()) as head_proj:
        assert (
            head_proj.typed.connection.execute(
                "SELECT 1 FROM captures WHERE capture_digest = ?", (old_target_cap,)
            ).fetchone()
            is None
        ), "Old target Capture must have left HEAD captures table"

    # 1. Evicted direct-ledger read: 0 builds, exact parity with retained MVCC
    #    (finds BOTH cross-Subject retired Claims WI2 & WI3, excludes post-`at` WI4!).
    before = inst.historical_projections.stats()
    _clear_all_cold_caches(inst)
    ev_why = service_playbill_get(
        inst,
        request=GetRequest(
            ref=live_wi1,
            detail="why",
            at=target_coord.git_oid,
            evaluation_time=FIXED_EVAL_TIME,
            full_coordinate=True,
            full_ids=True,
        ),
        access=access,
    )
    after = inst.historical_projections.stats()
    assert after.builds_started - before.builds_started == 0
    assert ev_why.model_dump(mode="json") == ret_why.model_dump(mode="json")

    # 2. Completeness bounds: when post-`at` delta cap, HEAD group row cap, OR missing HEAD
    #    retained projection prevents proving completeness:
    #    - `prefer_direct_ledger=True` refuses explicitly with typed 503 (never partial);
    #    - default `direct_ledger_exact` falls back cleanly to a bounded ephemeral build
    #      with exact parity!
    orig_budget = inst.historical_projections.budget
    for mode_name in ("post_at_cap", "group_row_cap", "missing_head_projection"):
        inst.historical_projections.clear()
        with monkeypatch.context() as mp:
            if mode_name == "post_at_cap":
                mp.setattr(dl_mod, "_POST_AT_MUTATION_ROW_CAP", 2)
            elif mode_name == "group_row_cap":
                mp.setattr(dl_mod, "_CITATION_NEIGHBOR_ROW_CAP", 2)
            else:
                mp.setattr(inst, "has_retained_projection", lambda _coord: False)
            inst.historical_projections._budget = replace(orig_budget, prefer_direct_ledger=True)
            _clear_all_cold_caches(inst)
            with pytest.raises(ReadRefusalError) as exc_info:
                service_playbill_get(
                    inst,
                    request=GetRequest(
                        ref=live_wi1,
                        detail="why",
                        at=target_coord.git_oid,
                        evaluation_time=FIXED_EVAL_TIME,
                        full_coordinate=True,
                        full_ids=True,
                    ),
                    access=access,
                )
            assert exc_info.value.http_status == 503, mode_name
            assert (
                exc_info.value.error_code == "cruxible.read.historical_build_memory_budget_exceeded"
            )

            inst.historical_projections._budget = replace(orig_budget, prefer_direct_ledger=False)
            _clear_all_cold_caches(inst)
            before_fb = inst.historical_projections.stats()
            fb_why = service_playbill_get(
                inst,
                request=GetRequest(
                    ref=live_wi1,
                    detail="why",
                    at=target_coord.git_oid,
                    evaluation_time=FIXED_EVAL_TIME,
                    full_coordinate=True,
                    full_ids=True,
                ),
                access=access,
            )
            after_fb = inst.historical_projections.stats()
            assert after_fb.builds_started - before_fb.builds_started == 1, mode_name
            assert fb_why.model_dump(mode="json") == ret_why.model_dump(mode="json")
    inst.historical_projections._budget = orig_budget
    inst._accepted_history_index.close()


def test_r3_why_shared_capture_neighbor_lookup_is_bounded_and_never_partial(
    tmp_path: Path,
) -> None:
    """R3 Finding 3: BOTH newly added `artifact_links` lookups in Follow-up 4a
    (`claim_capture`/`claim_evidence_capture` and `claim_evidence_claim`) use
    `linked_paths_bounded`:
    - Across 129 vs 4,000 repeated rows, `prefer_direct_ledger=True` stays flat O(1) in
      SQLite VM steps and refuses explicitly with typed 503 (never returning partial witnesses);
    - Under default `direct_ledger_exact`, truncation falls back cleanly to a bounded
      ephemeral build (`builds_started == 1`) with exact MVCC parity.
    """
    from dataclasses import replace

    from cruxible_client.contracts.policies import (
        ClaimEvidenceAdmissionPolicy,
        ClaimEvidenceAdmissionRule,
    )
    from cruxible_client.contracts.write import CaptureEvidence
    from tests.core_support._write_support import _claim_type as write_claim_type

    access = BodyAccessContext(principal_id="reader", can_read_body=True)

    for link_kind_case in ("claim_capture", "claim_evidence_claim"):
        vm_by_rows: dict[int, int] = {}
        for repeat_count in (129, 4000):
            case_dir = tmp_path / f"{link_kind_case}-{repeat_count}"
            case_dir.mkdir(parents=True)
            inst, _owner = seed_write_surface(case_dir)
            inst.retention = RetentionSettings(generations=2)
            open_cc = foreign_source_capture_contract(SOURCE).model_copy(
                update={"body_access": "open"}
            )
            shared_ct = write_claim_type("r3_shared_cap", value_type={"type": "string"}).model_copy(
                update={
                    "evidence_requirement": "captured",
                    "evidence_admission_policy": ClaimEvidenceAdmissionPolicy(
                        rules=(
                            ClaimEvidenceAdmissionRule(
                                rule_id="r3-f3-shared",
                                claim_roles=("observation",),
                                capture_contracts=(open_cc.identity.name,),
                                admission="direct",
                                subject_binding="exact_claim_subject",
                            ),
                        )
                    ),
                }
            )
            accept_tree(
                inst,
                {
                    claim_type_path(f"{KIND}.r3_shared_cap"): render_claim_type(shared_ct),
                    capture_contract_path(open_cc.identity.name): render_capture_contract(open_cc),
                },
                name=f"r3-f3-cc-{repeat_count}",
            )
            doc = b"# CapBound\nShared capture body.\n"
            _write(
                inst,
                SetChange(
                    subject=WI1,
                    field="status",
                    value="ready",
                    evidence=SectionEvidence(
                        file=SOURCE,
                        section=("CapBound",),
                        observation=observed(doc, ("CapBound",)),
                    ),
                ),
                because="Seed retired shared-Capture Claim.",
            )
            ret_id = _claim_id_for(inst, WI1, "status")
            with inst.bind_accepted_projection(inst.accepted_coordinate()) as proj:
                shared_cap = proj.typed.source(f"Claim:{ret_id}").backing.capture_digests[0]
            _write(
                inst,
                SetChange(
                    subject=WI2,
                    field="r3_shared_cap",
                    value="live-sharing-cap",
                    evidence=CaptureEvidence(capture=shared_cap),
                ),
                because="Share Capture with live Claim on WI2.",
            )
            live_id = _claim_id_for(inst, WI2, "r3_shared_cap")
            _write(inst, RetireChange(target=ret_id), because="Retire WI1 Claim.")
            target_coord = inst.accepted_coordinate()

            ret_why = service_playbill_get(
                inst,
                request=GetRequest(
                    ref=live_id,
                    detail="why",
                    at=target_coord.git_oid,
                    evaluation_time=FIXED_EVAL_TIME,
                    full_coordinate=True,
                    full_ids=True,
                ),
                access=access,
            )
            assert ret_why.why is not None
            assert ret_why.why.get("retirement_context") is not None

            for step in range(4):
                _write(inst, SetChange(subject=WI3, field="title", value=f"evict-f3-{step}"))
            inst.evict_projection_pieces()
            assert not inst.has_retained_projection(target_coord)

            # Inject exact `repeat_count` rows into `artifact_links` for the target link kind.
            with inst.accepted_history_reader():
                pass
            writer = inst._accepted_history_index._writer
            assert writer is not None
            writer.execute("PRAGMA foreign_keys=OFF")
            if link_kind_case == "claim_capture":
                t_key = shared_cap
                src_path = claim_path(ret_id)
            else:
                t_key = f"Claim:{ret_id}"
                src_path = "claim-evidence/00/CEV-" + "0" * 32 + ".json"
            existing = int(
                writer.execute(
                    "SELECT COUNT(*) FROM artifact_links WHERE target_key = ? AND link_kind = ?",
                    (t_key, link_kind_case),
                ).fetchone()[0]
            )
            to_insert = max(0, repeat_count - existing)
            writer.executemany(
                "INSERT OR IGNORE INTO artifact_links(sequence,target_key,source_path,link_kind) "
                "VALUES (?,?,?,?)",
                [(-i, t_key, src_path, link_kind_case) for i in range(1, to_insert + 1)],
            )
            writer.commit()
            total = int(
                writer.execute(
                    "SELECT COUNT(*) FROM artifact_links WHERE target_key = ? AND link_kind = ?",
                    (t_key, link_kind_case),
                ).fetchone()[0]
            )
            assert total == repeat_count, f"Expected exact {repeat_count} rows, got {total}"
            inst._accepted_history_index._stamp = inst._accepted_history_index._file_stamp()
            inst._accepted_history_index.invalidate()

            # 1. prefer_direct_ledger=True -> explicit typed 503 with flat O(1) SQLite VM steps!
            orig_budget = inst.historical_projections.budget
            inst.historical_projections._budget = replace(orig_budget, prefer_direct_ledger=True)
            _clear_all_cold_caches(inst)
            vm_steps = 0

            def _tick() -> int:
                nonlocal vm_steps
                vm_steps += 1
                return 0

            with inst.accepted_history_reader() as hr:
                hist_conn = hr._connection
            hist_conn.set_progress_handler(_tick, 1)
            try:
                with pytest.raises(ReadRefusalError) as exc_info:
                    service_playbill_get(
                        inst,
                        request=GetRequest(
                            ref=live_id,
                            detail="why",
                            at=target_coord.git_oid,
                            evaluation_time=FIXED_EVAL_TIME,
                            full_coordinate=True,
                            full_ids=True,
                        ),
                        access=access,
                    )
            finally:
                hist_conn.set_progress_handler(None, 0)
            assert exc_info.value.http_status == 503
            assert (
                exc_info.value.error_code == "cruxible.read.historical_build_memory_budget_exceeded"
            )
            assert vm_steps > 0, "Expected non-zero SQLite VM steps on history connection"
            vm_by_rows[repeat_count] = vm_steps

            # 2. Default direct_ledger_exact -> clean ephemeral fallback, exact MVCC parity!
            inst.historical_projections._budget = replace(orig_budget, prefer_direct_ledger=False)
            _clear_all_cold_caches(inst)
            before = inst.historical_projections.stats()
            fb_why = service_playbill_get(
                inst,
                request=GetRequest(
                    ref=live_id,
                    detail="why",
                    at=target_coord.git_oid,
                    evaluation_time=FIXED_EVAL_TIME,
                    full_coordinate=True,
                    full_ids=True,
                ),
                access=access,
            )
            after = inst.historical_projections.stats()
            assert after.builds_started - before.builds_started == 1
            assert fb_why.model_dump(mode="json") == ret_why.model_dump(mode="json")
            inst._accepted_history_index.close()

        assert vm_by_rows[4000] <= vm_by_rows[129] + 2500, (
            f"SQLite VM steps grew across 129 vs 4,000 rows for {link_kind_case}: {vm_by_rows}"
        )


def test_bug_s5_01_single_vs_batched_claim_and_get_batch_restricted_parity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """BUG-S5-01 (dev.law/bounded-historical-projection-builds): single-vs-batched parity
    across BOTH ``POST /claims/read-batch`` AND ``POST /get-batch`` vs single ``get``
    (plus direct ``service_get_playbill_claim``) for retained vs evicted coordinates,
    indexed vs unindexed Captures, and privileged vs unprivileged / ``access=None`` callers.
    Asserts ``cas_reads == 0`` on unindexed withheld reads and identical ``admission_accounts``
    and ``withheld`` across every path.
    """
    import hashlib
    from datetime import UTC, datetime, timedelta

    from fastapi.testclient import TestClient

    from cruxible_client.contracts.authoring.models import (
        SnapshotSelectionObservation,
        SnapshotSelectionSelector,
    )
    from cruxible_client.contracts.captures import snapshot_source_capture_contract
    from cruxible_client.contracts.claim_reads import ClaimReadBatchRequest
    from cruxible_client.contracts.policies import (
        ClaimEvidenceAdmissionPolicy,
        ClaimEvidenceAdmissionRule,
    )
    from cruxible_client.contracts.sources import SnapshotSourceSpec
    from cruxible_core.indexes.projection import AcceptedCoordinate
    from cruxible_core.runtime import playbill_api
    from cruxible_core.runtime.direct_ledger import (
        needs_historical_rebuild,
        run_with_direct_ledger_fallback,
        scope_for_claim_reads,
    )
    from cruxible_core.runtime.playbill_manager import get_playbill_manager
    from cruxible_core.server.app import create_app
    from cruxible_core.service.claims.claim_reads import service_read_claim_batch
    from cruxible_core.service.claims.claims import service_get_playbill_claim
    from cruxible_core.service.discovery.get import service_playbill_get_with_path
    from cruxible_core.service.evidence import evidence as evidence_mod
    from cruxible_core.storage.capture_envelope_index import CaptureEnvelopeIndex
    from tests.core_support._write_support import _claim_type as write_claim_type

    inst, _owner = seed_write_surface(tmp_path)
    inst.retention = RetentionSettings(generations=2)

    # 1. Contract check: run_with_direct_ledger_fallback requires explicit access=.
    with pytest.raises(TypeError, match="access"):
        run_with_direct_ledger_fallback(  # type: ignore[call-arg]
            inst,
            inst.accepted_coordinate(),
            scope_factory=lambda: scope_for_claim_reads(),
            operation=lambda: None,
        )

    open_cc = snapshot_source_capture_contract("snap.s5-open")
    restricted_cc = snapshot_source_capture_contract("snap.s5-restricted").model_copy(
        update={"body_access": "restricted"}
    )
    open_pred = f"{KIND}.s5_open_status"
    restricted_pred = f"{KIND}.s5_restricted_status"
    open_ct = write_claim_type("s5_open_status", value_type={"type": "string"}).model_copy(
        update={
            "evidence_admission_policy": ClaimEvidenceAdmissionPolicy(
                rules=(
                    ClaimEvidenceAdmissionRule(
                        rule_id="s5-open-direct",
                        claim_roles=("observation",),
                        capture_contracts=(open_cc.identity.name,),
                        admission="direct",
                        subject_binding="exact_claim_subject",
                    ),
                )
            )
        }
    )
    restricted_ct = write_claim_type(
        "s5_restricted_status", value_type={"type": "string"}
    ).model_copy(
        update={
            "evidence_admission_policy": ClaimEvidenceAdmissionPolicy(
                rules=(
                    ClaimEvidenceAdmissionRule(
                        rule_id="s5-restricted-direct",
                        claim_roles=("observation",),
                        capture_contracts=(restricted_cc.identity.name,),
                        admission="direct",
                        subject_binding="exact_claim_subject",
                    ),
                )
            )
        }
    )
    accept_tree(
        inst,
        {
            claim_type_path(open_pred): render_claim_type(open_ct),
            claim_type_path(restricted_pred): render_claim_type(restricted_ct),
            capture_contract_path(open_cc.identity.name): render_capture_contract(open_cc),
            capture_contract_path(restricted_cc.identity.name): render_capture_contract(
                restricted_cc
            ),
        },
        name="s5-batch-parity-vocab",
    )

    open_payload = b"OpenS5BatchPayload\n"
    open_digest = "sha256:" + hashlib.sha256(open_payload).hexdigest()
    restricted_payload = b"RestrictedS5BatchPayload\n"
    restricted_digest = "sha256:" + hashlib.sha256(restricted_payload).hexdigest()
    inst.body_store().store(open_payload)
    inst.body_store().store(restricted_payload)

    w_seed = service_playbill_write(
        inst,
        request=WriteRequest.model_validate(
            {
                "because": "Seed open and restricted Claims for BUG-S5-01 parity.",
                "sources": [
                    {
                        "source_id": "snap.s5-open",
                        "spec": SnapshotSourceSpec(
                            body_digest=open_digest, byte_length=len(open_payload)
                        ).model_dump(mode="json"),
                    },
                    {
                        "source_id": "snap.s5-restricted",
                        "spec": SnapshotSourceSpec(
                            body_digest=restricted_digest, byte_length=len(restricted_payload)
                        ).model_dump(mode="json"),
                    },
                ],
                "changes": [
                    {
                        "op": "set",
                        "subject": WI1,
                        "field": "s5_open_status",
                        "value": "open-ok",
                        "evidence": {
                            "kind": "snapshot",
                            "source_id": "snap.s5-open",
                            "whole": True,
                            "observation": SnapshotSelectionObservation(
                                source_id="snap.s5-open",
                                source_content_digest=open_digest,
                                source_byte_length=len(open_payload),
                                selector=SnapshotSelectionSelector(mode="whole"),
                                selected_bytes_digest=open_digest,
                            ).model_dump(mode="json"),
                        },
                    },
                    {
                        "op": "set",
                        "subject": WI1,
                        "field": "s5_restricted_status",
                        "value": "restricted-ok",
                        "evidence": {
                            "kind": "snapshot",
                            "source_id": "snap.s5-restricted",
                            "whole": True,
                            "observation": SnapshotSelectionObservation(
                                source_id="snap.s5-restricted",
                                source_content_digest=restricted_digest,
                                source_byte_length=len(restricted_payload),
                                selector=SnapshotSelectionSelector(mode="whole"),
                                selected_bytes_digest=restricted_digest,
                            ).model_dump(mode="json"),
                        },
                    },
                ],
                "full_ids": True,
            }
        ),
        caller=caller(),
    )
    assert w_seed.status == "accepted", w_seed.model_dump(mode="json")
    open_claim_id = w_seed.changes[0].claim
    restricted_claim_id = w_seed.changes[1].claim
    assert open_claim_id is not None and restricted_claim_id is not None
    target_coord = inst.accepted_coordinate()
    eval_iso = (datetime.now(UTC) + timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
    eval_dt = datetime.fromisoformat(eval_iso.replace("Z", "+00:00"))

    unprivileged = BodyAccessContext(
        principal_id="reader", can_read_body=True, can_read_restricted=False
    )
    privileged = BodyAccessContext(
        principal_id="owner", can_read_body=True, can_read_restricted=True
    )

    def _norm_accounts(payload: dict[str, Any]) -> list[dict[str, Any]]:
        accts = payload.get("admission_accounts") or []
        return sorted(
            [
                {
                    "contract": a.get("capture_contract_identity"),
                    "status": a.get("status"),
                }
                for a in accts
            ],
            key=lambda x: (str(x["contract"]), str(x["status"])),
        )

    def _norm_withheld(payload: dict[str, Any]) -> dict[str, Any] | None:
        w = payload.get("withheld")
        if w is None:
            return None
        return {
            "capture_digests": sorted(w.get("capture_digests") or ()),
            "capture_kinds": sorted(w.get("capture_kinds") or ()),
        }

    # Wire the seeded instance into FastAPI routes for live HTTP parity checks.
    instance_id = "inst_bug_s5_01_parity"
    active_http_access: dict[str, BodyAccessContext] = {"value": unprivileged}

    def _run_phase(phase: str, http: TestClient) -> None:
        env_reads: list[str] = []
        cas_reads: list[str] = []
        orig_cm = cm_mod.capture_envelope
        orig_ev = evidence_mod.capture_envelope
        orig_cas = ContentAddressedBodyStore._verified_bytes

        def _spy_cm(store: Any, digest: str, *args: Any, **kwargs: Any) -> Any:
            env_reads.append(f"cm:{digest}")
            return orig_cm(store, digest, *args, **kwargs)

        def _spy_ev(store: Any, digest: str, *args: Any, **kwargs: Any) -> Any:
            env_reads.append(f"ev:{digest}")
            return orig_ev(store, digest, *args, **kwargs)

        def _spy_cas(
            self: ContentAddressedBodyStore, digest: str, *args: Any, **kwargs: Any
        ) -> bytes:
            cas_reads.append(digest)
            return orig_cas(self, digest, *args, **kwargs)

        scenarios = (
            ("open_indexed", open_claim_id, False, False),
            ("restricted_indexed", restricted_claim_id, False, True),
            ("restricted_unindexed", restricted_claim_id, True, True),
        )
        for scen_name, cid, unindexed, is_restricted in scenarios:
            with monkeypatch.context() as patch:
                if unindexed:
                    patch.setattr(CaptureEnvelopeIndex, "contracts_of", lambda _self, _digests: {})
                patch.setattr(cm_mod, "capture_envelope", _spy_cm)
                patch.setattr(evidence_mod, "capture_envelope", _spy_ev)
                patch.setattr(ContentAddressedBodyStore, "_verified_bytes", _spy_cas)

                for acc_label, acc in (
                    ("privileged", privileged),
                    ("unprivileged", unprivileged),
                    ("none", None),
                ):
                    expect_withheld = is_restricted and (acc is None or not acc.can_read_restricted)
                    expect_zero_cas = unindexed and expect_withheld

                    # A. Single service_playbill_get_with_path(detail="proof")
                    _clear_all_cold_caches(inst)
                    env_reads.clear()
                    cas_reads.clear()
                    before = inst.historical_projections.stats()
                    single_res, _ = service_playbill_get_with_path(
                        inst,
                        request=GetRequest(
                            ref=cid,
                            detail="proof",
                            at=target_coord.git_oid,
                            evaluation_time=eval_iso,
                            full_coordinate=True,
                            full_ids=True,
                        ),
                        access=acc,  # type: ignore[arg-type]
                    )
                    assert (
                        inst.historical_projections.stats().builds_started == before.builds_started
                    )
                    assert isinstance(single_res.proof, dict)
                    if expect_zero_cas:
                        assert not cas_reads and not env_reads, (phase, scen_name, acc_label)
                    single_accts = _norm_accounts(single_res.proof)
                    single_withheld = _norm_withheld(single_res.proof)

                    # B. Direct service_read_claim_batch
                    _clear_all_cold_caches(inst)
                    env_reads.clear()
                    cas_reads.clear()
                    before = inst.historical_projections.stats()
                    batch_res = service_read_claim_batch(
                        inst,
                        request=ClaimReadBatchRequest(
                            claim_ids=(cid,),
                            at=target_coord.git_oid,
                            evaluation_time=eval_dt,
                        ),
                        access=acc,
                    )
                    assert (
                        inst.historical_projections.stats().builds_started == before.builds_started
                    )
                    assert len(batch_res.claims) == 1
                    if expect_zero_cas:
                        assert not cas_reads and not env_reads, (
                            f"[{phase}/{scen_name}/{acc_label}] service_read_claim_batch "
                            f"touched CAS: env={env_reads} cas={cas_reads}"
                        )
                    batch_top_dump = batch_res.model_dump(mode="json")
                    batch_dump = batch_top_dump["claims"][0]
                    assert _norm_accounts(batch_dump) == single_accts, (
                        phase,
                        scen_name,
                        acc_label,
                        batch_dump.get("admission_accounts"),
                        single_accts,
                    )
                    assert _norm_withheld(batch_top_dump) == single_withheld, (
                        phase,
                        scen_name,
                        acc_label,
                        batch_top_dump.get("withheld"),
                        single_withheld,
                    )

                    # C. Direct in-process service_get_playbill_claim (no outer scoped_body_access)
                    _clear_all_cold_caches(inst)
                    env_reads.clear()
                    cas_reads.clear()
                    before = inst.historical_projections.stats()
                    direct_view = service_get_playbill_claim(
                        inst,
                        identity=cid,
                        at=AcceptedCoordinate.from_internal(target_coord),
                        evaluation_time=eval_dt,
                        access=acc,
                    )
                    assert (
                        inst.historical_projections.stats().builds_started == before.builds_started
                    )
                    if expect_zero_cas:
                        assert not cas_reads and not env_reads, (
                            f"[{phase}/{scen_name}/{acc_label}] service_get_playbill_claim "
                            f"touched CAS: env={env_reads} cas={cas_reads}"
                        )
                    direct_dump = direct_view.model_dump(mode="json")
                    assert _norm_accounts(direct_dump) == single_accts, (
                        phase,
                        scen_name,
                        acc_label,
                    )

                    # D. Live HTTP routes: POST /get vs POST /claims/read-batch vs POST /get-batch
                    if acc is not None:
                        active_http_access["value"] = acc

                        _clear_all_cold_caches(inst)
                        env_reads.clear()
                        cas_reads.clear()
                        r_get = http.post(
                            f"/api/v1/{instance_id}/get",
                            json={
                                "ref": cid,
                                "detail": "proof",
                                "at": target_coord.git_oid,
                                "evaluation_time": eval_iso,
                                "full_coordinate": True,
                                "full_ids": True,
                            },
                        )
                        assert r_get.status_code == 200, r_get.text
                        if expect_zero_cas:
                            assert not cas_reads and not env_reads
                        http_get_proof = r_get.json()["proof"]

                        _clear_all_cold_caches(inst)
                        env_reads.clear()
                        cas_reads.clear()
                        r_cbatch = http.post(
                            f"/api/v1/{instance_id}/claims/read-batch",
                            json={
                                "claim_ids": [cid],
                                "at": target_coord.git_oid,
                                "evaluation_time": eval_iso,
                            },
                        )
                        assert r_cbatch.status_code == 200, r_cbatch.text
                        if expect_zero_cas:
                            assert not cas_reads and not env_reads, (
                                f"[{phase}/{scen_name}/{acc_label}] HTTP /claims/read-batch "
                                f"touched CAS: env={env_reads} cas={cas_reads}"
                            )
                        http_cbatch_top = r_cbatch.json()
                        http_cbatch_claim = http_cbatch_top["claims"][0]
                        assert _norm_accounts(http_cbatch_claim) == _norm_accounts(http_get_proof)
                        assert _norm_withheld(http_cbatch_top) == _norm_withheld(http_get_proof)

                        _clear_all_cold_caches(inst)
                        env_reads.clear()
                        cas_reads.clear()
                        r_gbatch = http.post(
                            f"/api/v1/{instance_id}/get-batch",
                            json={
                                "refs": [cid],
                                "detail": "proof",
                                "at": target_coord.git_oid,
                                "evaluation_time": eval_iso,
                            },
                        )
                        assert r_gbatch.status_code == 200, r_gbatch.text
                        if expect_zero_cas:
                            assert not cas_reads and not env_reads, (
                                f"[{phase}/{scen_name}/{acc_label}] HTTP /get-batch "
                                f"touched CAS: env={env_reads} cas={cas_reads}"
                            )
                        http_gbatch_proof = r_gbatch.json()["results"][0]["proof"]
                        assert _norm_accounts(http_gbatch_proof) == _norm_accounts(http_get_proof)
                        assert _norm_withheld(http_gbatch_proof) == _norm_withheld(http_get_proof)

                        if is_restricted and acc.can_read_restricted:
                            assert _norm_accounts(http_cbatch_claim) == [
                                {
                                    "contract": f"CaptureContract:{restricted_cc.identity.name}",
                                    "status": "admitted",
                                }
                            ]
                            assert _norm_withheld(http_cbatch_top) is None
                        elif expect_withheld:
                            assert _norm_withheld(http_cbatch_top) is not None
                            if unindexed:
                                assert _norm_accounts(http_cbatch_claim) == []

    from types import SimpleNamespace

    from cruxible_core.server.registry import GOVERNED_DAEMON_BACKEND, get_registry

    with monkeypatch.context() as http_patch:
        manager = get_playbill_manager()
        registry = get_registry()
        http_patch.setattr(manager, "get", lambda _iid: inst)
        http_patch.setattr(
            registry,
            "get",
            lambda _iid: SimpleNamespace(backend=GOVERNED_DAEMON_BACKEND),
        )
        http_patch.setattr(playbill_api, "check_permission", lambda *_a, **_kw: None)
        http_patch.setattr(playbill_api, "_access", lambda *_a, **_kw: active_http_access["value"])
        http_patch.setattr(playbill_api, "_record_consumed_paths", lambda *_a, **_kw: None)
        with TestClient(create_app()) as http:
            # Phase 1: Retained MVCC
            _run_phase("retained", http)

            # Evict target_coord out of retention (retention=2 -> advance 4 generations)
            for idx in range(4):
                w_adv = service_playbill_write(
                    inst,
                    request=WriteRequest.model_validate(
                        {
                            "because": f"Evict target coordinate ({idx})",
                            "changes": [
                                {
                                    "op": "set",
                                    "subject": WI2,
                                    "field": "title",
                                    "value": f"evict-{idx}",
                                }
                            ],
                        }
                    ),
                    caller=caller(),
                )
                assert w_adv.status == "accepted"
            assert needs_historical_rebuild(inst, target_coord)

            # Phase 2: Evicted direct-ledger
            _run_phase("evicted", http)


def test_s4_u1_direct_ledger_listed_kind_exhaustiveness_and_evicted_mandate_query(
    tmp_path: Path,
) -> None:
    """S4-U1 (dev.law/bounded-historical-projection-builds): direct-ledger query scopes
    derive listed kinds exhaustively from ``listed_kinds.LISTED_KINDS`` and return exact
    parity for evicted ``query(kind="ProcedureMandate")`` across default,
    ``prefer_direct_ledger=True``, and tight-budget automatic fallback modes.
    """
    from dataclasses import replace
    from datetime import UTC, datetime

    from cruxible_client.contracts.compact_query import QueryRequest
    from cruxible_core.runtime.direct_ledger import (
        _ALL_SEMANTIC_PREFIXES,
        listed_kind_tree_prefixes,
        needs_historical_rebuild,
        scope_for_query,
    )
    from cruxible_core.service.discovery.compact_query import service_playbill_query
    from cruxible_core.service.discovery.listed_kinds import LISTED_KINDS
    from tests.core_support._write_support import _shell, render_subject, subject_path
    from tests.test_proposals.test_delegated_settlement import _world as settle_world

    # 1. Structural exhaustiveness check: every listed kind maps to its canonical ledger folder.
    folder_map = listed_kind_tree_prefixes()
    assert set(folder_map) == set(LISTED_KINDS)
    for listed_kind, folder in folder_map.items():
        scope = scope_for_query(QueryRequest(kind=listed_kind))
        assert folder in scope.tree_prefixes, (listed_kind, folder, scope.tree_prefixes)
        assert folder in _ALL_SEMANTIC_PREFIXES, (listed_kind, folder)

    # 2. Live evicted parity for query(kind="ProcedureMandate") across all 3 budget modes.
    d = tmp_path / "s4_u1"
    d.mkdir(parents=True, exist_ok=True)
    inst, *_ = settle_world(d)
    inst.retention = RetentionSettings(generations=2)
    target_coord = inst.accepted_coordinate()
    when = datetime(2026, 6, 1, tzinfo=UTC)

    ret_pm = service_playbill_query(
        inst,
        request=QueryRequest.model_validate(
            {"kind": "ProcedureMandate", "at": target_coord.git_oid, "evaluation_time": when}
        ),
    )
    assert [r.get("name") for r in ret_pm.rows] == ["triage"]

    for i in range(4):
        sid = f"evict-s4-u1-{i}"
        accept_tree(
            inst,
            {subject_path(KIND, sid): render_subject(_shell(sid))},
            name=f"evict-s4-u1-{i}",
        )
    inst.evict_projection_pieces()
    assert needs_historical_rebuild(inst, target_coord)

    orig_budget = inst.historical_projections._budget
    for label, budget in (
        ("default", orig_budget),
        ("prefer_direct_ledger", replace(orig_budget, prefer_direct_ledger=True)),
        ("tight_temp_fallback", replace(orig_budget, max_temp_bytes=1)),
    ):
        inst.historical_projections._budget = budget
        inst.historical_projections.clear()
        st0 = inst.historical_projections.stats()
        q = service_playbill_query(
            inst,
            request=QueryRequest.model_validate(
                {"kind": "ProcedureMandate", "at": target_coord.git_oid, "evaluation_time": when}
            ),
        )
        st1 = inst.historical_projections.stats()
        assert [r.get("name") for r in q.rows] == ["triage"], (label, q.rows)
        assert q.rows == ret_pm.rows, label
        if label == "prefer_direct_ledger":
            assert st1.builds_started - st0.builds_started == 0
        elif label == "tight_temp_fallback":
            assert q.notes, "Expected direct-ledger fallback notice under tight temp budget"
    inst.historical_projections._budget = orig_budget


def test_s4_u2_evicted_subject_field_why_cross_subject_retired_citation_neighbors(
    tmp_path: Path,
) -> None:
    """S4-U2 (dev.law/bounded-historical-projection-builds): evicted
    ``get("kind/id#field", detail="why")`` and ``get("kind/id", detail="why")`` discover
    cross-Subject retired citation neighbors under default exact direct-ledger routing
    (zero projection builds), matching retained MVCC identically.
    """
    from datetime import UTC, datetime, timedelta

    from cruxible_client.contracts.policies import (
        ClaimEvidenceAdmissionPolicy,
        ClaimEvidenceAdmissionRule,
    )
    from cruxible_client.contracts.write import CaptureEvidence
    from cruxible_core.runtime.direct_ledger import needs_historical_rebuild
    from cruxible_core.service.discovery.get import service_playbill_get_with_path
    from tests.core_support._write_support import _claim_type as write_claim_type

    inst, _owner = seed_write_surface(tmp_path)
    inst.retention = RetentionSettings(generations=2)
    access = BodyAccessContext(principal_id="owner", can_read_body=True, can_read_restricted=True)

    open_cc = foreign_source_capture_contract(SOURCE).model_copy(update={"body_access": "open"})
    shared_ct = write_claim_type("s4_u2_shared", value_type={"type": "string"}).model_copy(
        update={
            "evidence_requirement": "captured",
            "evidence_admission_policy": ClaimEvidenceAdmissionPolicy(
                rules=(
                    ClaimEvidenceAdmissionRule(
                        rule_id="s4-u2-shared",
                        claim_roles=("observation",),
                        capture_contracts=(open_cc.identity.name,),
                        admission="direct",
                        subject_binding="exact_claim_subject",
                    ),
                )
            ),
        }
    )
    accept_tree(
        inst,
        {
            claim_type_path(f"{KIND}.s4_u2_shared"): render_claim_type(shared_ct),
            capture_contract_path(open_cc.identity.name): render_capture_contract(open_cc),
        },
        name="s4-u2-cc",
    )

    doc = b"# S4U2Shared\nShared capture body for cross-Subject citation neighbor.\n"
    w_wi2 = service_playbill_write(
        inst,
        request=WriteRequest(
            because="Write WI2#status creating the shared Capture.",
            changes=(
                SetChange(
                    subject=WI2,
                    field="status",
                    value="ready",
                    evidence=SectionEvidence(
                        file=SOURCE,
                        section=("S4U2Shared",),
                        observation=observed(doc, ("S4U2Shared",)),
                    ),
                ),
            ),
            full_ids=True,
        ),
        caller=caller(),
    )
    assert w_wi2.status == "accepted", w_wi2.model_dump(mode="json")
    wi2_claim_id = w_wi2.changes[0].claim
    assert wi2_claim_id is not None
    with inst.bind_accepted_projection(inst.accepted_coordinate()) as proj:
        c2_art = proj.typed.source(f"Claim:{wi2_claim_id}")
    shared_cap_digest = c2_art.backing.capture_digests[0]

    w_wi1 = service_playbill_write(
        inst,
        request=WriteRequest(
            because="Write WI1#s4_u2_shared citing the exact same Capture.",
            changes=(
                SetChange(
                    subject=WI1,
                    field="s4_u2_shared",
                    value="wi1-shared",
                    evidence=CaptureEvidence(capture=shared_cap_digest),
                ),
            ),
            full_ids=True,
        ),
        caller=caller(),
    )
    assert w_wi1.status == "accepted", w_wi1.model_dump(mode="json")
    wi1_claim_id = w_wi1.changes[0].claim
    assert wi1_claim_id is not None

    # Retire the cross-Subject neighbor Claim on WI2 so WI1#s4_u2_shared has a
    # cross-Subject retired neighbor.
    w_ret = service_playbill_write(
        inst,
        request=WriteRequest(
            because="Retire cross-subject WI2 citation neighbor.",
            changes=(RetireChange(target=wi2_claim_id, reason="was-wrong"),),
            full_ids=True,
        ),
        caller=caller(),
    )
    assert w_ret.status == "accepted", w_ret.model_dump(mode="json")
    target_coord = inst.accepted_coordinate()
    eval_iso = (datetime.now(UTC) + timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")

    def _read_why(ref: str) -> tuple[dict[str, Any], int]:
        _clear_all_cold_caches(inst)
        st0 = inst.historical_projections.stats()
        res, _ = service_playbill_get_with_path(
            inst,
            request=GetRequest(
                ref=ref,
                detail="why",
                at=target_coord.git_oid,
                evaluation_time=eval_iso,
                full_coordinate=True,
                full_ids=True,
            ),
            access=access,
        )
        st1 = inst.historical_projections.stats()
        return res.model_dump(mode="json"), st1.builds_started - st0.builds_started

    ret_slot, _ = _read_why(f"{WI1}#s4_u2_shared")
    ret_subject, _ = _read_why(WI1)
    ret_claim, _ = _read_why(wi1_claim_id)
    assert ret_slot.get("why") is not None
    assert ret_subject.get("why") is not None
    # Confirm retained baseline actually carries the cross-Subject retired witness!
    assert wi2_claim_id in str(ret_slot["why"]), ret_slot["why"]
    assert wi2_claim_id in str(ret_claim["why"]), ret_claim["why"]

    # Evict target_coord out of retention (retention=2 -> 4 writes on WI3)
    for i in range(4):
        w_ev = service_playbill_write(
            inst,
            request=WriteRequest(
                because=f"Evict S4-U2 coordinate ({i})",
                changes=(SetChange(subject=WI3, field="title", value=f"ev-u2-{i}"),),
            ),
            caller=caller(),
        )
        assert w_ev.status == "accepted", w_ev.model_dump(mode="json")
    inst.evict_projection_pieces()
    assert needs_historical_rebuild(inst, target_coord)

    # Production default direct-ledger exact lookup: zero builds + exact MVCC parity!
    ev_slot, builds_slot = _read_why(f"{WI1}#s4_u2_shared")
    ev_subject, builds_subject = _read_why(WI1)
    ev_claim, builds_claim = _read_why(wi1_claim_id)
    assert builds_slot == 0
    assert builds_subject == 0
    assert builds_claim == 0
    assert ev_slot == ret_slot
    assert ev_subject == ret_subject
    assert ev_claim == ret_claim


def test_r1_evicted_empty_slot_why_never_triggers_unrelated_citation_budget(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Astra R1 #7: an evicted `kind/id#empty_field` `detail='why'` read under
    `prefer_direct_ledger=True` must NOT fall back to unrelated live Claims on the Subject
    when narrowing citation neighbor seeds (avoiding spurious citation-budget refusals).
    """
    from datetime import UTC, datetime, timedelta

    from cruxible_client.contracts.captures import foreign_source_capture_contract
    from cruxible_client.contracts.policies import (
        ClaimEvidenceAdmissionPolicy,
        ClaimEvidenceAdmissionRule,
    )
    from cruxible_client.contracts.write import CaptureEvidence
    from cruxible_core.runtime import direct_ledger as dl_mod
    from cruxible_core.runtime.direct_ledger import needs_historical_rebuild
    from cruxible_core.service.discovery.get import service_playbill_get_with_path
    from tests.core_support._write_support import _claim_type as write_claim_type

    inst, _owner = seed_write_surface(tmp_path)
    inst.retention = RetentionSettings(generations=2)
    access = BodyAccessContext(principal_id="owner", can_read_body=True, can_read_restricted=True)

    open_cc = foreign_source_capture_contract(SOURCE).model_copy(update={"body_access": "open"})
    shared_ct = write_claim_type("r1_shared_slot", value_type={"type": "string"}).model_copy(
        update={
            "evidence_requirement": "captured",
            "evidence_admission_policy": ClaimEvidenceAdmissionPolicy(
                rules=(
                    ClaimEvidenceAdmissionRule(
                        rule_id="r1-shared-slot",
                        claim_roles=("observation",),
                        capture_contracts=(open_cc.identity.name,),
                        admission="direct",
                        subject_binding="exact_claim_subject",
                    ),
                )
            ),
        }
    )
    empty_ct = write_claim_type("r1_empty_slot", value_type={"type": "string"})
    accept_tree(
        inst,
        {
            claim_type_path(f"{KIND}.r1_shared_slot"): render_claim_type(shared_ct),
            claim_type_path(f"{KIND}.r1_empty_slot"): render_claim_type(empty_ct),
            capture_contract_path(open_cc.identity.name): render_capture_contract(open_cc),
        },
        name="r1-empty-slot-cc",
    )

    doc = b"# R1EmptySlot\nShared capture body on unrelated slot.\n"
    w_wi2 = service_playbill_write(
        inst,
        request=WriteRequest(
            because="Write WI2#status creating the shared Capture.",
            changes=(
                SetChange(
                    subject=WI2,
                    field="status",
                    value="ready",
                    evidence=SectionEvidence(
                        file=SOURCE,
                        section=("R1EmptySlot",),
                        observation=observed(doc, ("R1EmptySlot",)),
                    ),
                ),
            ),
            full_ids=True,
        ),
        caller=caller(),
    )
    assert w_wi2.status == "accepted"
    wi2_claim_id = w_wi2.changes[0].claim
    assert wi2_claim_id is not None
    with inst.bind_accepted_projection(inst.accepted_coordinate()) as proj:
        c2_art = proj.typed.source(f"Claim:{wi2_claim_id}")
    shared_cap_digest = c2_art.backing.capture_digests[0]

    # Populate WI1#r1_shared_slot and WI3#r1_shared_slot citing shared_cap_digest;
    # leave WI1#r1_empty_slot completely EMPTY!
    for subj, val in ((WI1, "wi1-val"), (WI3, "wi3-val")):
        w_s = service_playbill_write(
            inst,
            request=WriteRequest(
                because=f"Populate {subj}#r1_shared_slot",
                changes=(
                    SetChange(
                        subject=subj,
                        field="r1_shared_slot",
                        value=val,
                        evidence=CaptureEvidence(capture=shared_cap_digest),
                    ),
                ),
                full_ids=True,
            ),
            caller=caller(),
        )
        assert w_s.status == "accepted"

    target_coord = inst.accepted_coordinate()
    eval_iso = (datetime.now(UTC) + timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")

    # Retained baseline: empty slot raises cruxible.get.ref_not_found.
    with pytest.raises(ReadRefusalError) as ret_exc:
        service_playbill_get_with_path(
            inst,
            request=GetRequest(
                ref=f"{WI1}#r1_empty_slot",
                detail="why",
                at=target_coord.git_oid,
                evaluation_time=eval_iso,
                full_coordinate=True,
                full_ids=True,
            ),
            access=access,
        )
    assert ret_exc.value.error_code == "cruxible.get.ref_not_found"

    # Evict target_coord out of retention.
    for i in range(4):
        w_ev = service_playbill_write(
            inst,
            request=WriteRequest(
                because=f"Evict R1 empty-slot coordinate ({i})",
                changes=(SetChange(subject=WI3, field="title", value=f"ev-r1-{i}"),),
            ),
            caller=caller(),
        )
        assert w_ev.status == "accepted"
    inst.evict_projection_pieces()
    assert needs_historical_rebuild(inst, target_coord)

    # Tighten citation neighbor caps to 1 under prefer_direct_ledger=True: any fallback to
    # WI1#r1_shared_slot (3 claims sharing shared_cap_digest) would hit a 503 budget refusal!
    from dataclasses import replace

    monkeypatch.setattr(
        inst.historical_projections,
        "_budget",
        replace(inst.historical_projections._budget, prefer_direct_ledger=True),
    )
    monkeypatch.setattr(dl_mod, "_CITATION_NEIGHBOR_PATH_CAP", 1)
    monkeypatch.setattr(dl_mod, "_CITATION_NEIGHBOR_ROW_CAP", 1)
    _clear_all_cold_caches(inst)

    st0 = inst.historical_projections.stats()
    with pytest.raises(ReadRefusalError) as ev_exc:
        service_playbill_get_with_path(
            inst,
            request=GetRequest(
                ref=f"{WI1}#r1_empty_slot",
                detail="why",
                at=target_coord.git_oid,
                evaluation_time=eval_iso,
                full_coordinate=True,
                full_ids=True,
            ),
            access=access,
        )
    assert ev_exc.value.error_code == "cruxible.get.ref_not_found"
    assert inst.historical_projections.stats().builds_started == st0.builds_started


def test_r2_evicted_slot_why_resolves_bare_vs_prefixed_predicate_precedence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Astra R2 #4: when BOTH a bare predicate (`probe.shared`) and a kind-prefixed
    predicate (`project.work_item.probe.shared`) are live on the same Subject kind,
    evicted `kind/id#probe.shared` `detail='why'` must follow `get.py:731` precedence
    (bare wins over prefixed) both when bare is empty and when both have live Claims.
    """
    from dataclasses import replace
    from datetime import UTC, datetime, timedelta

    from cruxible_client.contracts.captures import foreign_source_capture_contract
    from cruxible_client.contracts.policies import (
        ClaimEvidenceAdmissionPolicy,
        ClaimEvidenceAdmissionRule,
    )
    from cruxible_client.contracts.write import CaptureEvidence
    from cruxible_core.runtime import direct_ledger as dl_mod
    from cruxible_core.runtime.direct_ledger import needs_historical_rebuild
    from cruxible_core.service.discovery.get import service_playbill_get_with_path
    from tests.core_support._write_support import build_claim_type

    inst, _owner = seed_write_surface(tmp_path)
    inst.retention = RetentionSettings(generations=2)
    access = BodyAccessContext(principal_id="owner", can_read_body=True, can_read_restricted=True)

    open_cc = foreign_source_capture_contract(SOURCE).model_copy(update={"body_access": "open"})
    policy = ClaimEvidenceAdmissionPolicy(
        rules=(
            ClaimEvidenceAdmissionRule(
                rule_id="r2-collision-direct",
                claim_roles=("observation",),
                capture_contracts=(open_cc.identity.name,),
                admission="direct",
                subject_binding="exact_claim_subject",
            ),
        )
    )
    bare_pred = "probe.shared"
    prefixed_pred = f"{KIND}.probe.shared"
    bare_ct = build_claim_type(
        predicate=bare_pred,
        allowed_subject_kinds=(KIND,),
        value_type={"type": "string"},
        cardinality="one",
        permitted_roles=("observation",),
    ).model_copy(update={"evidence_requirement": "captured", "evidence_admission_policy": policy})
    prefixed_ct = build_claim_type(
        predicate=prefixed_pred,
        allowed_subject_kinds=(KIND,),
        value_type={"type": "string"},
        cardinality="one",
        permitted_roles=("observation",),
    ).model_copy(update={"evidence_requirement": "captured", "evidence_admission_policy": policy})
    accept_tree(
        inst,
        {
            claim_type_path(bare_pred): render_claim_type(bare_ct),
            claim_type_path(prefixed_pred): render_claim_type(prefixed_ct),
            capture_contract_path(open_cc.identity.name): render_capture_contract(open_cc),
        },
        name="r2-pred-collision",
    )

    doc = b"# R2PredCollision\nShared capture body for bare vs prefixed predicate collision.\n"
    w_wi2 = service_playbill_write(
        inst,
        request=WriteRequest(
            because="Write WI2#status creating the shared Capture.",
            changes=(
                SetChange(
                    subject=WI2,
                    field="status",
                    value="ready",
                    evidence=SectionEvidence(
                        file=SOURCE,
                        section=("R2PredCollision",),
                        observation=observed(doc, ("R2PredCollision",)),
                    ),
                ),
            ),
            full_ids=True,
        ),
        caller=caller(),
    )
    assert w_wi2.status == "accepted"
    wi2_claim_id = w_wi2.changes[0].claim
    assert wi2_claim_id is not None
    with inst.bind_accepted_projection(inst.accepted_coordinate()) as proj:
        c2_art = proj.typed.source(f"Claim:{wi2_claim_id}")
    shared_cap = c2_art.backing.capture_digests[0]

    # Case A: Populate ONLY the prefixed predicate (WI1 + WI3 sharing shared_cap); bare is EMPTY.
    for subj, val in ((WI1, "prefixed-wi1"), (WI3, "prefixed-wi3")):
        w_pref = service_playbill_write(
            inst,
            request=WriteRequest(
                because=f"Populate prefixed {prefixed_pred} on {subj}",
                changes=(
                    SetChange(
                        subject=subj,
                        field=prefixed_pred,
                        value=val,
                        evidence=CaptureEvidence(capture=shared_cap),
                    ),
                ),
                full_ids=True,
            ),
            caller=caller(),
        )
        assert w_pref.status == "accepted"
    coord_bare_empty = inst.accepted_coordinate()
    eval_iso = (datetime.now(UTC) + timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")

    # Retained baseline for Case A: bare `probe.shared` wins and is empty -> ref_not_found.
    with pytest.raises(ReadRefusalError) as ret_empty_exc:
        service_playbill_get_with_path(
            inst,
            request=GetRequest(
                ref=f"{WI1}#{bare_pred}",
                detail="why",
                at=coord_bare_empty.git_oid,
                evaluation_time=eval_iso,
                full_coordinate=True,
                full_ids=True,
            ),
            access=access,
        )
    assert ret_empty_exc.value.error_code == "cruxible.get.ref_not_found"

    # Case B: Now populate bare `probe.shared` on WI1 citing shared_cap AND retire WI2's neighbor!
    w_bare = service_playbill_write(
        inst,
        request=WriteRequest(
            because=f"Populate bare {bare_pred} on {WI1}",
            changes=(
                SetChange(
                    subject=WI1,
                    field=bare_pred,
                    value="bare-wi1",
                    evidence=CaptureEvidence(capture=shared_cap),
                ),
            ),
            full_ids=True,
        ),
        caller=caller(),
    )
    assert w_bare.status == "accepted"
    w_ret = service_playbill_write(
        inst,
        request=WriteRequest(
            because="Retire cross-subject WI2 citation neighbor.",
            changes=(RetireChange(target=wi2_claim_id, reason="was-wrong"),),
            full_ids=True,
        ),
        caller=caller(),
    )
    assert w_ret.status == "accepted"
    coord_both_live = inst.accepted_coordinate()

    # Retained baseline for Case B: bare `probe.shared` has why.retirement_context with WI2!
    _clear_all_cold_caches(inst)
    ret_both, _ = service_playbill_get_with_path(
        inst,
        request=GetRequest(
            ref=f"{WI1}#{bare_pred}",
            detail="why",
            at=coord_both_live.git_oid,
            evaluation_time=eval_iso,
            full_coordinate=True,
            full_ids=True,
        ),
        access=access,
    )
    ret_both_json = ret_both.model_dump(mode="json")
    assert wi2_claim_id in str(ret_both_json.get("why")), ret_both_json.get("why")

    # Evict BOTH coordinates out of retention.
    for i in range(4):
        w_ev = service_playbill_write(
            inst,
            request=WriteRequest(
                because=f"Evict R2 collision coordinates ({i})",
                changes=(SetChange(subject=WI3, field="title", value=f"ev-r2-col-{i}"),),
            ),
            caller=caller(),
        )
        assert w_ev.status == "accepted"
    inst.evict_projection_pieces()
    assert needs_historical_rebuild(inst, coord_bare_empty)
    assert needs_historical_rebuild(inst, coord_both_live)

    # Verify Case B (both live) under default direct-ledger routing: exact MVCC parity (no silent
    # omission of shared_with_retired!) and zero projection builds!
    _clear_all_cold_caches(inst)
    st_b0 = inst.historical_projections.stats()
    ev_both, _ = service_playbill_get_with_path(
        inst,
        request=GetRequest(
            ref=f"{WI1}#{bare_pred}",
            detail="why",
            at=coord_both_live.git_oid,
            evaluation_time=eval_iso,
            full_coordinate=True,
            full_ids=True,
        ),
        access=access,
    )
    assert inst.historical_projections.stats().builds_started == st_b0.builds_started
    assert ev_both.model_dump(mode="json") == ret_both_json

    # Verify Case A (bare empty, prefixed populated) under tight citation caps +
    # prefer_direct_ledger: must return ref_not_found matching MVCC (never a budget refusal).
    monkeypatch.setattr(
        inst.historical_projections,
        "_budget",
        replace(inst.historical_projections._budget, prefer_direct_ledger=True),
    )
    monkeypatch.setattr(dl_mod, "_CITATION_NEIGHBOR_PATH_CAP", 1)
    monkeypatch.setattr(dl_mod, "_CITATION_NEIGHBOR_ROW_CAP", 1)
    _clear_all_cold_caches(inst)
    st_a0 = inst.historical_projections.stats()
    with pytest.raises(ReadRefusalError) as ev_empty_exc:
        service_playbill_get_with_path(
            inst,
            request=GetRequest(
                ref=f"{WI1}#{bare_pred}",
                detail="why",
                at=coord_bare_empty.git_oid,
                evaluation_time=eval_iso,
                full_coordinate=True,
                full_ids=True,
            ),
            access=access,
        )
    assert ev_empty_exc.value.error_code == "cruxible.get.ref_not_found"
    assert inst.historical_projections.stats().builds_started == st_a0.builds_started
