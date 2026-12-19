"""Batch reads retain single-read semantics and bounded selection at one coordinate."""

from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from cruxible_client.contracts.claim_reads import ClaimBackingsRequest, ClaimReadBatchRequest
from cruxible_client.contracts.errors import ClaimNotFoundError, FormatError
from cruxible_core.service.authoring.documents import AcceptedCoordinate
from cruxible_core.service.claims.claim_reads import (
    service_read_claim_backings,
    service_read_claim_batch,
)
from cruxible_core.service.claims.claims import service_get_playbill_claim
from tests.core_support._knowledge_loop_support import seed_claims

TIME = datetime(2026, 8, 21, 14, tzinfo=UTC)
PATHS = ("subjects/project.work_item/wi-42.json", "subjects/project.work_item/wi-43.json")
# What the world states about its work items; each also holds its slug, the key
# Claim core wrote when it created it.
STATED = ("project.work_item.status",)


@pytest.fixture(scope="module")
def seeded(tmp_path_factory):
    instance, _ = seed_claims(tmp_path_factory.mktemp("batch-claims"))
    return instance


def request(instance, **kwargs):
    return ClaimReadBatchRequest(
        at=AcceptedCoordinate.from_internal(instance.accepted_coordinate()).model_dump(),
        evaluation_time=TIME,
        **kwargs,
    )


def test_selected_pages_equal_single_views_and_bind_once(seeded, monkeypatch):
    from cruxible_core.indexes.sqlite import ProjectionHandle
    from cruxible_core.indexes.typed_state import TypedStateReader

    def forbidden(*args, **kwargs):
        raise AssertionError("batch must not materialize the Claim population")

    monkeypatch.setattr(ProjectionHandle, "list_claims", forbidden)
    req = request(seeded, subject_paths=PATHS, predicates=STATED, limit=1)
    first = service_read_claim_batch(seeded, request=req)
    assert first.truncated and first.cursor
    second = service_read_claim_batch(
        seeded, request=req.model_copy(update={"cursor": first.cursor})
    )
    assert not second.truncated and second.cursor is None
    assert len(first.claims) == len(second.claims) == 1
    selected = first.claims + second.claims
    assert len({view.envelope["identity"] for view in selected}) == 2
    for view in selected:
        old = service_get_playbill_claim(
            seeded, identity=view.envelope["identity"], evaluation_time=TIME
        )
        assert view.model_dump(mode="json") == old.model_dump(mode="json")
    binds = 0
    original = seeded.bind_accepted_projection

    def counted(coordinate, **kwargs):
        nonlocal binds
        binds += 1
        return original(coordinate, **kwargs)

    monkeypatch.setattr(seeded, "bind_accepted_projection", counted)
    monkeypatch.setattr(seeded, "accepted_history", forbidden)
    monkeypatch.setattr(seeded, "paths_at", forbidden)
    monkeypatch.setattr(seeded, "tree_at", forbidden)
    monkeypatch.setattr(TypedStateReader, "envelopes", forbidden)
    ids = tuple(view.envelope["identity"] for view in reversed(selected))
    all_views = service_read_claim_batch(seeded, request=request(seeded, claim_ids=ids))
    assert binds == 1
    assert all_views.claims == tuple(reversed(selected))


def test_cursor_cannot_be_reused_for_other_selection(seeded):
    req = request(seeded, subject_paths=PATHS, predicates=STATED, limit=1)
    first = service_read_claim_batch(seeded, request=req)
    changed = req.model_copy(update={"cursor": first.cursor, "predicates": ("other.status",)})
    with pytest.raises(FormatError, match="cursor"):
        service_read_claim_batch(seeded, request=changed)
    with pytest.raises(FormatError, match="cursor"):
        service_read_claim_batch(seeded, request=req.model_copy(update={"cursor": "invalid!"}))
    empty = service_read_claim_batch(
        seeded, request=req.model_copy(update={"predicates": ("absent",)})
    )
    assert empty.claims == () and not empty.truncated


def test_latest_batch_resolves_once_and_returns_the_resolved_coordinate(seeded, monkeypatch):
    from cruxible_core.service.claims import claim_reads as playbill_claim_reads

    earlier = seeded.coordinate_for_oid(seeded.accepted_history()[-2].oid)
    latest = seeded.accepted_coordinate()
    coordinates = iter((earlier, latest))
    calls = []

    def resolve(instance, at):
        assert instance is seeded
        calls.append(at)
        return next(coordinates)

    monkeypatch.setattr(playbill_claim_reads, "accepted_coordinate_at", resolve)
    req = ClaimReadBatchRequest(subject_paths=PATHS, predicates=STATED, evaluation_time=TIME)
    first = service_read_claim_batch(seeded, request=req)
    second = service_read_claim_batch(seeded, request=req)
    assert calls == [None, None]
    assert len(first.claims) == 1 and len(second.claims) == 2
    for result, coordinate in ((first, earlier), (second, latest)):
        assert (
            result.coordinate.model_dump()
            == AcceptedCoordinate.from_internal(coordinate).model_dump()
        )
        assert all(view.coordinate == result.coordinate for view in result.claims)


def test_latest_page_continuation_is_bound_to_returned_coordinate(seeded, monkeypatch):
    from cruxible_core.service.claims import claim_reads as playbill_claim_reads

    req = ClaimReadBatchRequest(
        subject_paths=PATHS, predicates=STATED, evaluation_time=TIME, limit=1
    )
    first = service_read_claim_batch(seeded, request=req)
    assert first.truncated and first.cursor
    original = playbill_claim_reads.accepted_coordinate_at

    def pinned_only(instance, at):
        assert at is not None, "a continuation must not discover a newer head"
        return original(instance, at)

    monkeypatch.setattr(playbill_claim_reads, "accepted_coordinate_at", pinned_only)
    continuation = req.model_copy(update={"at": first.coordinate, "cursor": first.cursor})
    second = service_read_claim_batch(seeded, request=continuation)
    assert second.coordinate == first.coordinate
    assert not second.truncated
    assert first.claims[0].envelope["identity"] != second.claims[0].envelope["identity"]
    earlier = type(first.coordinate).model_validate(
        AcceptedCoordinate.from_internal(
            seeded.coordinate_for_oid(seeded.accepted_history()[-2].oid)
        ).model_dump()
    )
    with pytest.raises(FormatError, match="cursor"):
        service_read_claim_batch(seeded, request=continuation.model_copy(update={"at": earlier}))
    empty = type(first.coordinate).model_validate(
        AcceptedCoordinate.from_internal(
            seeded.coordinate_for_oid(seeded.accepted_history()[0].oid)
        ).model_dump()
    )
    with pytest.raises(FormatError, match="cursor"):
        service_read_claim_batch(seeded, request=continuation.model_copy(update={"at": empty}))


def test_cursor_without_coordinate_is_rejected_before_source_work(seeded, monkeypatch):
    from cruxible_core.service.claims import claim_reads as playbill_claim_reads

    with pytest.raises(ValidationError, match="continuation requires"):
        ClaimReadBatchRequest(subject_paths=PATHS, predicates=STATED, cursor="cursor")

    def forbidden(*args, **kwargs):
        raise AssertionError("invalid continuation must fail before resolving accepted state")

    monkeypatch.setattr(playbill_claim_reads, "accepted_coordinate_at", forbidden)
    # Internal callers using model_copy/model_construct receive the same guard.
    req = ClaimReadBatchRequest(subject_paths=PATHS, predicates=STATED).model_copy(
        update={"cursor": "cursor"}
    )
    with pytest.raises(FormatError, match="explicit accepted coordinate"):
        service_read_claim_batch(seeded, request=req)


def test_latest_identity_read_matches_explicit_snapshot(seeded):
    selected = service_read_claim_batch(
        seeded, request=request(seeded, subject_paths=PATHS, predicates=STATED)
    )
    ids = tuple(view.envelope["identity"] for view in selected.claims)
    latest = service_read_claim_batch(
        seeded, request=ClaimReadBatchRequest(claim_ids=ids, evaluation_time=TIME)
    )
    assert latest == selected


def test_latest_empty_generation_returns_its_full_coordinate(tmp_path):
    from tests.core_support._support import initialize_local

    instance, _ = initialize_local(tmp_path)
    result = service_read_claim_batch(
        instance, request=ClaimReadBatchRequest(subject_paths=PATHS, predicates=STATED)
    )
    assert result.claims == () and not result.truncated and result.cursor is None
    assert (
        result.coordinate.model_dump()
        == AcceptedCoordinate.from_internal(instance.accepted_coordinate()).model_dump()
    )


def test_backing_reads_use_one_blob_batch_without_admission_or_projection(seeded, monkeypatch):
    selected = service_read_claim_batch(
        seeded, request=request(seeded, subject_paths=PATHS, predicates=STATED)
    )
    ids = tuple(view.envelope["identity"] for view in selected.claims)

    def forbidden(*args, **kwargs):
        raise AssertionError("backing metadata must read original accepted artifacts only")

    monkeypatch.setattr(seeded, "bind_accepted_projection", forbidden)
    calls = []
    original = seeded.blobs_at

    def counted(oid, paths):
        calls.append(tuple(paths))
        return original(oid, paths)

    monkeypatch.setattr(seeded, "blobs_at", counted)
    result = service_read_claim_backings(
        seeded, request=ClaimBackingsRequest(at=selected.coordinate, claim_ids=ids)
    )
    assert tuple(str(item.identity) for item in result.backings)  # typed backings, same order
    assert tuple("Claim:" + item.identity.name for item in result.backings) == ids
    assert len(calls) == 1 and len(calls[0]) == 2
    with pytest.raises(ClaimNotFoundError):
        service_read_claim_backings(
            seeded,
            request=ClaimBackingsRequest(at=selected.coordinate, claim_ids=("CLM-" + "0" * 32,)),
        )
    from cruxible_client.contracts.errors import ReadRefusalError

    with pytest.raises(ReadRefusalError) as malformed:
        service_read_claim_backings(
            seeded, request=ClaimBackingsRequest(at=selected.coordinate, claim_ids=("CLM-abc",))
        )
    assert malformed.value.error_code == "cruxible.get.ref_malformed"


@pytest.mark.parametrize(
    "updates",
    [
        {"claim_ids": tuple(f"CLM-{i:032x}" for i in range(257))},
        {"subject_paths": PATHS, "limit": 257},
        {"claim_ids": ("a",), "subject_paths": PATHS},
        {"subject_paths": ()},
        {"subject_paths": PATHS, "evaluation_time": datetime(2026, 8, 21)},
    ],
)
def test_bounds_and_ambiguous_selection_are_refused(seeded, updates):
    with pytest.raises(ValidationError):
        ClaimReadBatchRequest.model_validate(
            {"at": request(seeded, subject_paths=PATHS, predicates=STATED).at, **updates}
        )


def test_runtime_checks_read_permission_before_instance_lookup(monkeypatch):
    from cruxible_core.runtime import playbill_api

    def denied(tool, *, instance_id):
        assert tool == "cruxible_read" and instance_id == "restricted"
        raise PermissionError("denied")

    monkeypatch.setattr(playbill_api, "check_permission", denied)
    for method in (
        playbill_api.playbill_read_claim_batch,
        playbill_api.playbill_read_claim_backings,
    ):
        with pytest.raises(PermissionError):
            method("restricted", request=None)


def test_explicit_older_coordinate_does_not_read_current_head(seeded):
    earlier = seeded.coordinate_for_oid(seeded.accepted_history()[-2].oid)
    req = request(seeded, subject_paths=PATHS, predicates=STATED)
    req = ClaimReadBatchRequest.model_validate(
        {
            **req.model_dump(mode="json"),
            "at": AcceptedCoordinate.from_internal(earlier).model_dump(mode="json"),
        }
    )
    result = service_read_claim_batch(seeded, request=req)
    assert len(result.claims) == 1
    assert result.coordinate.git_oid == earlier.git_oid
    assert result.coordinate.git_oid != seeded.accepted_coordinate().git_oid


def test_retired_claim_cannot_be_pinned_as_live_backing(seeded, monkeypatch):
    from cruxible_client.contracts.artifacts import ArtifactLifecycle
    from cruxible_client.contracts.claims import (
        ClaimRetirementAttribution,
        claim_artifact_digest,
        parse_claim,
        render_claim,
    )

    selected = service_read_claim_batch(
        seeded, request=request(seeded, subject_paths=PATHS, predicates=STATED)
    )
    identity = selected.claims[0].envelope["identity"]
    path = selected.claims[0].envelope["path"]
    claim = parse_claim(seeded.blob_at(selected.coordinate.git_oid, path), path=path)
    retired = claim.model_copy(
        update={
            "lifecycle": ArtifactLifecycle(
                state="retired", predecessor_digest=claim_artifact_digest(claim).tagged
            ),
            "retirement": ClaimRetirementAttribution(reason="was-rescinded"),
        }
    )
    monkeypatch.setattr(seeded, "blobs_at", lambda _oid, _paths: {path: render_claim(retired)})
    with pytest.raises(FormatError, match="live Claim"):
        service_read_claim_backings(
            seeded,
            request=ClaimBackingsRequest(
                at=selected.coordinate,
                claim_ids=(identity,),
            ),
        )


def test_clean_read_batch_skips_withhold_roundtrip_and_reuses_parsed_memos(
    seeded, monkeypatch
) -> None:
    from cruxible_client.contracts import ClaimViewRecord
    from cruxible_core.service.claims import claim_reads as claim_reads_mod

    req = request(seeded, subject_paths=PATHS, predicates=STATED)
    seeded.derived.clear()
    first = service_read_claim_batch(seeded, request=req)
    assert first.claims
    assert first.withheld is None

    def forbidden_withhold(*args, **kwargs):
        raise AssertionError("unwithheld read-batch must not dump/revalidate via withhold")

    blob_reads: list[tuple[str, ...]] = []
    original_read_blobs = seeded._ledger.read_blobs

    def counting_read_blobs(oids):
        blob_reads.append(tuple(oids))
        return original_read_blobs(oids)

    monkeypatch.setattr(claim_reads_mod, "withhold_evidence_payload", forbidden_withhold)
    monkeypatch.setattr(seeded._ledger, "read_blobs", counting_read_blobs)

    second = service_read_claim_batch(seeded, request=req)
    assert blob_reads == []
    assert [v.model_dump(mode="json") for v in second.claims] == [
        ClaimViewRecord.model_validate(v.model_dump(mode="json")).model_dump(mode="json")
        for v in first.claims
    ]

    seeded.derived.clear()
    third = service_read_claim_batch(seeded, request=req)
    assert len(blob_reads) >= 1
    assert [v.model_dump(mode="json") for v in third.claims] == [
        v.model_dump(mode="json") for v in first.claims
    ]


def test_batch_read_with_active_attachments_binds_once_and_stays_flat_across_instance_sizes(
    tmp_path, monkeypatch
) -> None:
    """Two-size cost guard (N=4 vs N=40 Claims + active attachments) for a fixed 2-Claim page."""
    import hashlib

    from cruxible_client.contracts.authoring.models import (
        SnapshotSelectionObservation,
        SnapshotSelectionSelector,
    )
    from cruxible_client.contracts.sources import SnapshotSourceSpec
    from cruxible_client.contracts.write import WriteRequest
    from cruxible_core.service.authoring.write_verbs import service_playbill_write
    from cruxible_core.service.evidence.attachments import active_claim_evidence_attachments
    from tests.core_support._write_support import KIND, caller, seed_write_surface
    from tests.test_scale._counters import counting, trace_sqlite

    def _stage_snapshot(instance, *, source_id: str, payload: bytes):
        digest = "sha256:" + hashlib.sha256(payload).hexdigest()
        instance.body_store().store(payload)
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
        return src, ev

    def _measure_size(count: int) -> dict[str, int]:
        root = tmp_path / f"batch-att-{count}"
        root.mkdir(parents=True, exist_ok=True)
        instance, _ = seed_write_surface(root)
        src1, ev1 = _stage_snapshot(
            instance, source_id=f"snap.init.{count}", payload=f"initial-{count}\n".encode()
        )
        src2, ev2 = _stage_snapshot(
            instance, source_id=f"snap.reobs.{count}", payload=f"reobserved-{count}\n".encode()
        )
        subjects = [f"{KIND}/item-{i:03d}" for i in range(count)]
        create_changes = [
            {
                "op": "create",
                "label": f"i{idx}",
                "subject_kind": KIND,
                "key": f"item-{idx:03d}",
            }
            for idx in range(count)
        ]
        w0 = service_playbill_write(
            instance,
            request=WriteRequest.model_validate(
                {"because": "Seed Subjects.", "changes": create_changes}
            ),
            caller=caller(),
        )
        assert w0.status == "accepted"

        init_changes = [
            {
                "op": "set",
                "subject": subj,
                "field": "status",
                "value": "ready",
                "evidence": [ev1],
            }
            for subj in subjects
        ]
        w1 = service_playbill_write(
            instance,
            request=WriteRequest.model_validate(
                {"because": "Seed initial Claims.", "sources": [src1], "changes": init_changes}
            ),
            caller=caller(),
        )
        assert w1.status == "accepted"

        reobs_changes = [
            {
                "op": "set",
                "subject": subj,
                "field": "status",
                "value": "ready",
                "evidence": [ev2],
            }
            for subj in subjects
        ]
        w2 = service_playbill_write(
            instance,
            request=WriteRequest.model_validate(
                {
                    "because": "Attach second evidence to every Claim.",
                    "sources": [src2],
                    "changes": reobs_changes,
                }
            ),
            caller=caller(),
        )
        assert w2.status == "accepted"

        head = instance.accepted_coordinate()
        target_paths = (
            f"subjects/{KIND}/item-000.json",
            f"subjects/{KIND}/item-001.json",
        )
        probe = service_read_claim_batch(
            instance,
            request=ClaimReadBatchRequest(
                at=AcceptedCoordinate.from_internal(head).model_dump(),
                subject_paths=target_paths,
                predicates=(f"{KIND}.status",),
                limit=2,
                evaluation_time=TIME,
            ),
        )
        assert len(probe.claims) == 2
        claim_ids = tuple(view.envelope["identity"] for view in probe.claims)
        for cid in claim_ids:
            assert len(active_claim_evidence_attachments(instance, head, cid)) == 1
        for view in probe.claims:
            assert len(view.admission_accounts) == 2
            single = service_get_playbill_claim(
                instance, identity=view.envelope["identity"], evaluation_time=TIME
            )
            assert view.model_dump(mode="json") == single.model_dump(mode="json")

        req = ClaimReadBatchRequest(
            at=AcceptedCoordinate.from_internal(head).model_dump(),
            claim_ids=claim_ids,
            evaluation_time=TIME,
        )

        # Reopen inside trace_sqlite so SQLite connections are traced and assert
        # real non-zero SQL statement / VM step counts on both cold-memo and warm reads.
        from cruxible_core.runtime.instance import PlaybillInstance

        with trace_sqlite(root):
            reopened = PlaybillInstance.open(instance.root, trust_root=instance.trust_root)
            with reopened.bind_accepted_projection(head):
                pass
            reopened.derived.clear()
            binds = 0
            orig_bind = reopened.bind_accepted_projection

            def counted_bind(coord, **kwargs):
                nonlocal binds
                binds += 1
                return orig_bind(coord, **kwargs)

            att_blob_batches = 0
            orig_blobs_at = reopened.blobs_at

            def counted_blobs_at(oid, paths):
                nonlocal att_blob_batches
                if any(p.startswith("claim-evidence/") for p in paths):
                    att_blob_batches += 1
                return orig_blobs_at(oid, paths)

            with monkeypatch.context() as mp:
                mp.setattr(reopened, "bind_accepted_projection", counted_bind)
                mp.setattr(reopened, "blobs_at", counted_blobs_at)
                with counting(root) as cold_window:
                    cold = service_read_claim_batch(reopened, request=req)
                cold_binds = binds
                cold_att_batches = att_blob_batches
                binds = 0
                att_blob_batches = 0
                with counting(root) as warm_window:
                    warm = service_read_claim_batch(reopened, request=req)
                warm_binds = binds
                warm_att_batches = att_blob_batches

        assert not cold_window.unexplained, cold_window.unexplained
        assert not warm_window.unexplained, warm_window.unexplained
        assert cold_window.counts["sql_statements"] > 0, cold_window.counts
        assert cold_window.counts["sql_vm_steps"] > 0, cold_window.counts
        assert warm_window.counts["sql_statements"] > 0, warm_window.counts
        assert warm_window.counts["sql_vm_steps"] > 0, warm_window.counts
        assert [v.model_dump(mode="json") for v in cold.claims] == [
            v.model_dump(mode="json") for v in probe.claims
        ]
        assert [v.model_dump(mode="json") for v in warm.claims] == [
            v.model_dump(mode="json") for v in probe.claims
        ]
        assert cold_binds == 1, f"expected 1 bind on cold read at N={count}, got {cold_binds}"
        assert warm_binds == 1, f"expected 1 bind on warm read at N={count}, got {warm_binds}"
        assert cold_att_batches == 1, f"expected 1 batched attachment read, got {cold_att_batches}"
        assert warm_att_batches == 0, (
            f"expected 0 attachment blob reads on warm memo, got {warm_att_batches}"
        )
        assert warm_window.counts["git_blob_reads"] == 0
        return {
            "binds": cold_binds,
            "att_blob_batches": cold_att_batches,
            "sql_statements": int(cold_window.counts["sql_statements"]),
            "sql_vm_steps": int(cold_window.counts["sql_vm_steps"]),
            "git_blob_reads": int(cold_window.counts["git_blob_reads"]),
            "warm_sql_statements": int(warm_window.counts["sql_statements"]),
            "warm_sql_vm_steps": int(warm_window.counts["sql_vm_steps"]),
        }

    small = _measure_size(4)
    large = _measure_size(40)
    assert small["binds"] == large["binds"] == 1
    assert small["att_blob_batches"] == large["att_blob_batches"] == 1
    assert large["git_blob_reads"] <= small["git_blob_reads"] + 2, (small, large)
    assert large["sql_statements"] <= small["sql_statements"] + 4, (small, large)
    assert large["sql_vm_steps"] <= int(small["sql_vm_steps"] * 1.35) + 128, (small, large)
    assert large["warm_sql_vm_steps"] <= int(small["warm_sql_vm_steps"] * 1.35) + 128, (
        small,
        large,
    )
