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
from cruxible_client.contracts.write import SectionEvidence, SetChange, WriteRequest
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
    with inst.bind_accepted_projection(target_coord) as proj:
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
    assert ret_cap_dmg_unpriv.evidence.captures == ()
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
