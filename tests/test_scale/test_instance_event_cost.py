"""Appending to a full event ring uses the sequence index at either retention size."""

from pathlib import Path

from cruxible_core.exhaust.events import InstanceEventRing
from tests.test_scale._counters import counting, trace_sqlite


def test_event_append_prune_and_resume_are_flat(tmp_path: Path) -> None:
    def measured(size: int) -> tuple[int, int]:
        root = tmp_path / str(size)
        ring = InstanceEventRing(root, "inst_events", max_events=size)
        for _ in range(size):
            ring.append("next_changed")
        cursor = ring.read_after(None).cursor
        with counting(root) as write:
            ring.append("proposal_approved")
        with counting(root) as read:
            page = ring.read_after(cursor)
        assert [e.seq for e in page.events] == [size + 1]
        return write.counts["sql_vm_steps"], read.counts["sql_vm_steps"]

    with trace_sqlite(tmp_path):
        small = measured(16)
        large = measured(160)
    for before, after in zip(small, large, strict=True):
        assert 0 < after <= before + 10, (small, large)
