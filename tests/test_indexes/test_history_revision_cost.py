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
