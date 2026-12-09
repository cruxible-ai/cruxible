"""After a mixed tick revises one Claim, a repeated input takes the unchanged path."""

from pathlib import Path

import pytest

from cruxible_client.contracts.canonical import canonical_bytes
from cruxible_client.contracts.subjects import subject_path
from tests.test_procedures import test_procedure_settlement_delivery as settle
from tests.test_procedures.test_procedure_proposal_delivery import SUBJECT_KIND
from tests.test_procedures.test_procedure_source_runs import RELATIVE_PATH
from tests.test_scale.test_settle_per_item import (
    _advertise_on_the_measuring_thread,
    _create_subjects,
    _item,
    _roomy_selection_budget,
    _subject_id,
)
from tests.test_scale.test_unchanged_run_cost import _appends_counted, _run


def test_unchanged_run_after_a_mixed_tick_has_bounded_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    appends = []
    _roomy_selection_budget(monkeypatch)
    _advertise_on_the_measuring_thread(monkeypatch)
    for count in (3, 30):
        directory = tmp_path / str(count)
        directory.mkdir()
        instance, root, line = settle.settle_world(
            directory,
            claims_terminal=True,
            claims_within=tuple(subject_path(SUBJECT_KIND, _subject_id(i)) for i in range(count)),
        )
        _create_subjects(instance, settle.OWNERS[instance.root], count)
        items = [_item(i) for i in range(count)]
        source = root / RELATIVE_PATH
        source.write_bytes(canonical_bytes({"proposals": items}))
        first = _run(instance, root, line, minutes=10)
        assert len(first.terminal_egress[0].target_paths) == count
        items[0] = _item(0, revise=True)
        source.write_bytes(canonical_bytes({"proposals": items}))
        mixed = _run(instance, root, line, minutes=20)
        assert len(mixed.terminal_egress[0].target_paths) == 1
        head = instance.accepted_coordinate()
        with instance.accepted_history_reader():
            pass
        index = instance._accepted_history_index
        checked = index.generations_checked
        with _appends_counted() as work:
            unchanged = _run(instance, root, line, minutes=30).terminal_egress[0]
        assert unchanged.proposal_id is None and unchanged.children == ()
        assert not unchanged.target_paths
        assert instance.accepted_coordinate() == head
        assert index.generations_checked == checked
        appends.append(work["journal_appends"])
    assert appends[0] == appends[1] > 0, appends
