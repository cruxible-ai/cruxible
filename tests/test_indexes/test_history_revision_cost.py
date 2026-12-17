"""A successor touching a frequently revised Claim needs only its own record."""

from collections import Counter
from pathlib import Path
from typing import Any

import pytest

from cruxible_core.indexes.history import history_index
from cruxible_core.indexes.history.history_index import AcceptedHistoryIndex
from cruxible_core.ledger import recovery
from cruxible_core.proposals.settlement import parse_change_set_record
from tests.core_support._write_support import seed_write_surface
from tests.test_service.test_write_verbs import WI1, _set, _write


def test_accepted_history_reader_cost_is_flat_across_revisions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    instance, _owner = seed_write_surface(tmp_path)
    # Keep an independent history projection one generation behind the write.
    index = AcceptedHistoryIndex(instance._accepted_history_index.path.with_name("lagging.sqlite3"))
    measured = []
    try:
        for ordinal in range(21):
            previous = instance._recovered
            outcome = _write(instance, _set(WI1, "title", f"revision-{ordinal:02}"))
            assert outcome.status == "accepted"
            if ordinal not in (2, 20):
                continue
            record = instance._recovered.head.record
            assert record is not None
            (path,) = (m.path for m in record.members if m.artifact_kind == "claim")
            with monkeypatch.context() as patch:
                patch.setattr(instance, "_accepted_history_index", index)
                with instance._history_reader_for_epoch(previous):
                    pass
                recovery.reset_released_records()
                work: Counter[str] = Counter()

                def counted(raw: bytes, **kwargs: Any) -> Any:
                    work["records"] += 1
                    work["bytes"] += len(raw)
                    return parse_change_set_record(raw, **kwargs)

                def step() -> int:
                    work["steps"] += 1
                    return 0

                patch.setattr(recovery, "parse_change_set_record", counted)
                # Housekeeping checkpoints depend on earlier writes, outside the lookup.
                patch.setattr(history_index, "_maybe_checkpoint_working_wal", lambda *_: None)
                writer = index._write_connection()
                writer.set_progress_handler(step, 1)
                writer.set_trace_callback(lambda _: work.update(["sql"]))
                try:
                    with instance.accepted_history_reader() as reader:
                        latest = reader.latest_member(path)
                        assert latest is not None and latest.artifact_digest is not None
                        version = reader.artifact(latest.artifact_digest)
                        assert version is not None and version.artifact_revision == ordinal + 1
                finally:
                    writer.set_progress_handler(None, 0)
                    writer.set_trace_callback(None)
                measured.append(work)
    finally:
        index.close()
    small, large = measured
    assert small["records"] == large["records"] == small["bytes"] == large["bytes"] == 0
    assert small["sql"] == large["sql"] > 0
    assert large["steps"] <= small["steps"] + 50, measured


def test_history_rebuild_preserves_ordered_records_and_revisions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sqlite3

    from cruxible_core.indexes.history.history_index import ArtifactVersionLocation
    from cruxible_core.indexes.typed_sqlite import parse_static_owners

    instance, _owner = seed_write_surface(tmp_path)
    for title in ("first", "second", "third"):
        assert _write(instance, _set(WI1, "title", title)).status == "accepted"
    expected: list[ArtifactVersionLocation] = []
    retained = instance.accepted_history()
    for sequence, generation in enumerate(retained):
        at = instance.coordinate_for_oid(generation.oid)
        # The original full-record derivation is an independent cold oracle.
        parsed = parse_static_owners(instance.tree_at(generation.oid), accepted=at)
        changed = (
            None
            if sequence == 0
            else instance._ledger.changed_tree_paths(retained[sequence - 1].oid, generation.oid)
        )
        expected.extend(
            ArtifactVersionLocation(
                row.identity,
                row.artifact_digest,
                sequence,
                row.path,
                row.predecessor_digest,
                row.revision,
            )
            for row in sorted(
                parsed.envelopes, key=lambda r: (r.path, r.identity, r.artifact_digest)
            )
            if changed is None or row.path in changed
        )
    index = AcceptedHistoryIndex(instance._accepted_history_index.path.with_name("rebuilt.sqlite3"))
    monkeypatch.setattr(instance, "_accepted_history_index", index)
    try:
        for corrupt in (False, True):
            if corrupt:
                with sqlite3.connect(index.path) as db:
                    db.execute("UPDATE member_revision_counts SET member_count=900")
                    db.execute("UPDATE artifact_versions SET artifact_revision=901")
            with instance.accepted_history_reader() as reader:
                assert reader.artifact_occurrences() == tuple(expected)
                for generation in retained:
                    row = reader.generation(generation.sequence)
                    assert row.git_oid == generation.oid
                    assert row.source_record_digest == generation.record_digest
    finally:
        index.close()


def test_artifact_links_emit_deltas_without_duplicating_unchanged_edges(tmp_path: Path) -> None:
    """Revising an accumulating Claim emits only newly added artifact_links rows per generation."""
    from cruxible_client.contracts.claims import parse_claim

    instance, _owner = seed_write_surface(tmp_path)
    seq_after: list[int] = []
    for title in ("alpha", "beta", "gamma", "alpha"):
        assert _write(instance, _set(WI1, "title", title)).status == "accepted"
        seq_after.append(instance._recovered.head.sequence)

    head = instance._recovered.head
    record = head.record
    assert record is not None
    (claim_member_path,) = (m.path for m in record.members if m.artifact_kind == "claim")
    raw = instance._ledger.blobs_at(head.oid, (claim_member_path,))[claim_member_path]
    claim = parse_claim(raw, path=claim_member_path)
    captures = claim.backing.capture_digests
    assert len(captures) == 4

    with instance.accepted_history_reader() as reader:
        # Every capture from every revision is still discoverable via linked_paths/linked_pairs.
        for cap in captures:
            assert claim_member_path in reader.linked_paths(
                target_keys=(cap,), link_kinds=("claim_capture",)
            )
        assert claim_member_path in reader.linked_paths(
            target_keys=("subjects/project.work_item/wi-1.json",),
            link_kinds=("claim_subject",),
        )
        # Each capture was recorded once at the generation that introduced it (O(R), not O(R^2)).
        conn = instance._accepted_history_index._write_connection()
        capture_rows = conn.execute(
            "SELECT sequence, target_key FROM artifact_links "
            "WHERE source_path=? AND link_kind='claim_capture'",
            (claim_member_path,),
        ).fetchall()
        assert len(capture_rows) == 4
        # claim_subject is unchanged across revisions, so it appears only at creation.
        subject_rows = conn.execute(
            "SELECT sequence FROM artifact_links WHERE source_path=? AND link_kind='claim_subject'",
            (claim_member_path,),
        ).fetchall()
        assert subject_rows == [(seq_after[0],)]
