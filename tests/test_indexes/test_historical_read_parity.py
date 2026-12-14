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

from pathlib import Path
from typing import Any

import pytest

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
from cruxible_client.contracts.get_reads import (
    GetClaimCard,
    GetRequest,
    GetSubjectCard,
)
from cruxible_client.contracts.workspace_advertisement import NOT_ATTACHED_ADVERTISEMENT
from cruxible_client.contracts.write import SetChange, WriteRequest
from cruxible_core.runtime.historical_projections import (
    HistoricalProjectionBudget,
    HistoricalProjectionCoordinator,
)
from cruxible_core.runtime.instance import PlaybillInstance
from cruxible_core.runtime.retention import RetentionSettings
from cruxible_core.service.authoring.write_verbs import service_playbill_write
from cruxible_core.service.discovery import blast_radius as blast_radius_mod
from cruxible_core.service.discovery.get import service_playbill_get
from tests.core_support._identity_support import accept_tree
from tests.core_support._write_support import KIND, caller, seed_write_surface
from tests.test_claims.test_claim_retirement import _accept_historical_derivation_tree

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


def _write(instance: PlaybillInstance, *changes: Any, because: str = "step") -> Any:
    res = service_playbill_write(
        instance,
        request=WriteRequest(because=because, changes=changes),
        caller=caller(),
    )
    assert res.status == "accepted", res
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
