"""An unchanged Line run stores what the run itself is, never one more record per item.

``dev.roadmap_item/unchanged-run-cost``: a Line run whose source bytes and
every Claim are unchanged must not grow the instance's stored bytes (CAS,
exhaust, projections, journals and their indexes) with its items, Claims or
fetched responses. This route builds one settle world at two sizes, SMALL and
LARGE (ten times SMALL) live Claims fed by one workspace file, settles them
once, runs the Line once more unchanged (warm-up: the bodies an unchanged run
can repeat land here), and measures a third, unchanged run.

Counted over the measured run, by snapshotting the managed root around it:

- ``cas_files``: new files under ``cas/`` (each a 4 KiB allocation at least);
- ``stored_bytes``: growth of every file under the managed root (CAS objects,
  journal logs, SQLite indexes and their WAL files, projections);
- ``journal_appends``: journal records appended, every journal included;
- ``index_rows``: growth of the row count of every SQLite table under the root.

The rule, for every counter: ``LARGE <= SMALL * RATIO + SLACK``. An unchanged
run reuses the held Capture (ruling 1c), records its fetch as one content
observation (1a), and its claims terminal, whose every item restates exactly
what is live, journals one short record (1e): nothing it stores is per item.
"""

from __future__ import annotations

import sqlite3
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from cruxible_client.contracts import canonical
from cruxible_client.contracts.subjects import subject_path
from cruxible_core.exhaust.backends import LocalJournalBackend
from tests.test_procedures import test_procedure_settlement_delivery as settle_support
from tests.test_procedures import test_procedure_source_runs as fixtures
from tests.test_procedures.test_procedure_proposal_delivery import SUBJECT_KIND
from tests.test_scale.test_settle_per_item import (
    _advertise_on_the_measuring_thread,
    _create_subjects,
    _item,
    _roomy_selection_budget,
    _subject_id,
)

SMALL, LARGE = 12, 120
RATIO = 1.5
SLACK = {"cas_files": 4, "stored_bytes": 64 * 1024, "journal_appends": 4, "index_rows": 16}
COUNTED = tuple(SLACK)


def _files(root: Path) -> dict[str, int]:
    return {str(path): path.stat().st_size for path in root.rglob("*") if path.is_file()}


def _rows(root: Path) -> int:
    total = 0
    for path in root.rglob("*.sqlite*"):
        if path.suffix in {".sqlite-wal", ".sqlite-shm"} or path.name.endswith(("-wal", "-shm")):
            continue
        try:
            conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        except sqlite3.Error:
            continue
        try:
            tables = [
                str(name)
                for (name,) in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                )
            ]
            for table in tables:
                total += int(conn.execute(f'SELECT count(*) FROM "{table}"').fetchone()[0])
        except sqlite3.DatabaseError:
            continue
        finally:
            conn.close()
    return total


@contextmanager
def _appends_counted() -> Iterator[Counter[str]]:
    """Journal records appended: a single append goes through append_many, counted once."""

    counts: Counter[str] = Counter()
    append_many = LocalJournalBackend.append_many

    def many(self: Any, drafts: Any, **kwargs: Any) -> Any:
        counts["journal_appends"] += len(drafts)
        return append_many(self, drafts, **kwargs)

    LocalJournalBackend.append_many = many  # type: ignore[method-assign]
    try:
        yield counts
    finally:
        LocalJournalBackend.append_many = append_many  # type: ignore[method-assign]


def _run(instance: Any, root: Path, line: Any, *, minutes: int) -> Any:
    instance.settled_workspace_advertisement()
    state = settle_support.run_settle(
        instance, root, line, now=fixtures.NOW + timedelta(minutes=minutes)
    )
    assert state.status == "succeeded", state.terminal
    return state


def _measure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, count: int) -> Counter[str]:
    tmp_path.mkdir(parents=True)
    _roomy_selection_budget(monkeypatch)
    _advertise_on_the_measuring_thread(monkeypatch)
    instance, root, line = settle_support.settle_world(
        tmp_path,
        claims_terminal=True,
        claims_within=tuple(subject_path(SUBJECT_KIND, _subject_id(i)) for i in range(count)),
    )
    _create_subjects(instance, settle_support.OWNERS[instance.root], count)
    (root / fixtures.RELATIVE_PATH).write_bytes(
        canonical.canonical_bytes({"proposals": [_item(index) for index in range(count)]})
    )
    settled = _run(instance, root, line, minutes=10)
    (egress,) = settled.terminal_egress
    assert egress.settle_outcome == "settled" and len(egress.target_paths) == count, egress
    _run(instance, root, line, minutes=20)  # the first unchanged run: warm-up
    head = instance.accepted_coordinate()
    managed = Path(instance.root)
    files, rows = _files(managed), _rows(managed)
    with _appends_counted() as counts:
        state = _run(instance, root, line, minutes=30)
    # Unchanged: no proposal, no generation, and every item restated what is
    # live, so the terminal carries no child (ruling 1e).
    (egress,) = state.terminal_egress
    assert egress.proposal_id is None and egress.children == (), egress
    assert instance.accepted_coordinate() == head
    after = _files(managed)
    counts["cas_files"] = sum(
        1 for path in after if path not in files and "/cas/" in path.replace("\\", "/")
    )
    counts["stored_bytes"] = sum(after.values()) - sum(files.values())
    counts["index_rows"] = _rows(managed) - rows
    return counts


@pytest.fixture(scope="module")
def measured(tmp_path_factory: pytest.TempPathFactory) -> dict[int, Counter[str]]:
    monkeypatch = pytest.MonkeyPatch()
    try:
        root = tmp_path_factory.mktemp("unchanged-run")
        return {size: _measure(root / str(size), monkeypatch, size) for size in (SMALL, LARGE)}
    finally:
        monkeypatch.undo()


@pytest.mark.parametrize("counter", COUNTED)
def test_an_unchanged_line_run_stores_the_same_at_ten_times_the_items(
    measured: dict[int, Counter[str]], counter: str
) -> None:
    small, large = measured[SMALL][counter], measured[LARGE][counter]
    assert large <= small * RATIO + SLACK[counter], (counter, small, large, measured)


def _measure_unchanged_glob(tmp_path: Path, file_count: int) -> tuple[Counter[str], dict[str, str]]:
    """Run an unchanged workspace.files@1 glob over ``file_count`` files and count work."""

    from cruxible_core.documents.workspace_file import WorkspaceFileReader
    from cruxible_core.procedures.run_index import ProcedureRunIndex
    from cruxible_core.runtime.provider_runtime import ProviderRuntimeOperator
    from cruxible_core.service.procedures.procedure_runs import (
        LineRunRequest,
        service_run_playbill_line,
    )
    from tests.support.operation_world import NOW, actor
    from tests.test_procedures.test_batched_glob_and_admission_v11 import _glob_world
    from tests.test_procedures.test_completeness_transfer import _Clock

    tmp_path.mkdir(parents=True)
    instance, root = _glob_world(tmp_path, glob="pkg/*.txt", max_files=100)
    (root / "pkg").mkdir()
    for idx in range(file_count):
        (root / "pkg" / f"doc_{idx:03d}.txt").write_text(f"unchanged file {idx}\n")

    def run_once(minutes: int) -> Any:
        state = service_run_playbill_line(
            instance,
            path_identity_digest="test.read-line",
            request=LineRunRequest(line="test.read-line"),
            actor_context=actor().model_copy(
                update={"timestamp": NOW + timedelta(minutes=minutes)}
            ),
            caller_rung=2,
            daemon_clock=_Clock(NOW + timedelta(minutes=minutes)),
            provider_runtime_operator=ProviderRuntimeOperator(root.parent / "state"),
            workspace_file_reader=WorkspaceFileReader(
                instance_id=instance.descriptor.instance_id,
                operating_profile="local",
                attached_roots=(root,),
                managed_roots=(instance.root,),
            ),
        )
        assert state.status == "succeeded", state.terminal
        assert isinstance(state.result, dict) and len(state.result["documents"]) == file_count
        return state

    run_once(0)  # initial run lands all file bodies, Capture envelopes, and manifest entries
    run_once(10)  # warm-up unchanged run

    managed = Path(instance.root)
    files_before = _files(managed)
    sqlite_commits = 0
    orig_apply_records = ProcedureRunIndex.apply_records
    orig_apply_record = ProcedureRunIndex.apply_record
    orig_append_many = LocalJournalBackend.append_many

    def counted_apply_records(self: Any, items: Any) -> Any:
        nonlocal sqlite_commits
        if items:
            sqlite_commits += 1
        return orig_apply_records(self, items)

    def counted_apply_record(self: Any, stored: Any, *, payload: Any) -> Any:
        nonlocal sqlite_commits
        sqlite_commits += 1
        return orig_apply_record(self, stored, payload=payload)

    def counted_append_many(self: Any, drafts: Any, **kwargs: Any) -> Any:
        nonlocal sqlite_commits
        if drafts:
            sqlite_commits += 1
        return orig_append_many(self, drafts, **kwargs)

    ProcedureRunIndex.apply_records = counted_apply_records  # type: ignore[method-assign]
    ProcedureRunIndex.apply_record = counted_apply_record  # type: ignore[method-assign]
    LocalJournalBackend.append_many = counted_append_many  # type: ignore[method-assign]
    try:
        with _appends_counted() as counts:
            run_once(20)
    finally:
        ProcedureRunIndex.apply_records = orig_apply_records  # type: ignore[method-assign]
        ProcedureRunIndex.apply_record = orig_apply_record  # type: ignore[method-assign]
        LocalJournalBackend.append_many = orig_append_many  # type: ignore[method-assign]

    files_after = _files(managed)
    counts["cas_files"] = sum(
        1 for path in files_after if path not in files_before and "/cas/" in path.replace("\\", "/")
    )
    counts["sqlite_commits"] = sqlite_commits

    journal_modes: dict[str, str] = {}
    exhaust_dir = managed / instance.descriptor.storage.exhaust / "procedure-runs"
    for db_name in ("event-index.sqlite3", "procedure-run-index.sqlite"):
        conn = sqlite3.connect(exhaust_dir / db_name)
        try:
            journal_modes[db_name] = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
        finally:
            conn.close()
    return counts, journal_modes


def test_unchanged_workspace_files_glob_is_constant_from_5_to_50_files(tmp_path: Path) -> None:
    """``workspace.files@1`` unchanged runs stay O(1) in journal records, CAS writes,
    and SQLite commits across N=5 vs N=50 files, with WAL mode on derived exhaust indexes."""

    small_counts, small_modes = _measure_unchanged_glob(tmp_path / "n5", 5)
    large_counts, large_modes = _measure_unchanged_glob(tmp_path / "n50", 50)

    for modes in (small_modes, large_modes):
        assert modes == {
            "event-index.sqlite3": "wal",
            "procedure-run-index.sqlite": "wal",
        }, modes

    # Exact O(1): 50 unchanged files must emit the exact same number of journal records,
    # CAS writes, and SQLite commits as 5 unchanged files.
    assert large_counts["journal_appends"] == small_counts["journal_appends"], (
        small_counts,
        large_counts,
    )
    assert large_counts["cas_files"] <= small_counts["cas_files"] + 1, (
        small_counts,
        large_counts,
    )
    assert large_counts["sqlite_commits"] == small_counts["sqlite_commits"], (
        small_counts,
        large_counts,
    )


def test_fresh_capture_with_identical_reducer_output_writes_zero_new_terminal_item_cas_blobs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Re-running a claims terminal over a fresh Capture with identical reducer output
    reuses every per-item terminal CAS body (``playbill-terminal-request-items-v4`` and v3
    prepared/children/receipt bodies) and writes 0 new per-item terminal CAS blobs."""

    import json

    from cruxible_core.procedures.terminal_payloads import (
        TERMINAL_PREPARED_ITEMS_V3,
        TERMINAL_RECEIPT_CHILDREN_V3,
        TERMINAL_REQUEST_ITEMS_V4,
        read_terminal_body,
    )

    count = 16
    _roomy_selection_budget(monkeypatch)
    _advertise_on_the_measuring_thread(monkeypatch)
    instance, root, line = settle_support.settle_world(
        tmp_path,
        max_authority="propose",
        claims_terminal=True,
        claims_within=tuple(subject_path(SUBJECT_KIND, _subject_id(i)) for i in range(count)),
    )
    _create_subjects(instance, settle_support.OWNERS[instance.root], count)
    items = [_item(index) for index in range(count)]

    from cruxible_core.service.authoring.documents import service_activate_playbill_proposal
    from cruxible_core.service.proposals.proposals import service_withdraw_playbill_proposal

    # Run 1: propose and activate initial 16 claims so every Claim has a settled CLM-* path.
    (root / fixtures.RELATIVE_PATH).write_bytes(canonical.canonical_bytes({"proposals": items}))
    run1 = _run(instance, root, line, minutes=10)
    assert run1.status == "succeeded"
    (egress1,) = run1.terminal_egress
    assert egress1.proposal_id is not None
    activated = service_activate_playbill_proposal(
        instance, proposal_id=egress1.proposal_id, activated_by="owner"
    )
    assert activated.status == "accepted", activated

    # Run 2: revise all 16 existing claims (propose only) -> lands v3/v2 per-item CAS bodies.
    revised_items = [
        {**item, "severity": "low" if item["severity"] == "high" else "high"} for item in items
    ]
    (root / fixtures.RELATIVE_PATH).write_bytes(
        canonical.canonical_bytes({"proposals": revised_items})
    )
    run2 = _run(instance, root, line, minutes=20)
    assert run2.status == "succeeded"
    (egress2,) = run2.terminal_egress
    assert egress2.proposal_id is not None
    # Withdraw run 2's open proposal so run 3 executes the full proposal-submission path
    # rather than returning a deduplicated-open-proposal receipt.
    service_withdraw_playbill_proposal(
        instance,
        proposal_id=egress2.proposal_id,
        actor_id="owner",
        reason="re-run for CAS dedup check",
        withdrawn_at=(fixtures.NOW + timedelta(minutes=25)).strftime("%Y-%m-%dT%H:%M:%S.000000Z"),
        dry_run=False,
    )

    # Run 3: re-run at a later instant with identical reducer output -> must reuse EVERY
    # per-item terminal CAS body (0 new per-item terminal CAS blobs).
    cas_before = {
        path for path in _files(Path(instance.root)) if "/cas/" in path.replace("\\", "/")
    }
    run3 = _run(instance, root, line, minutes=30)
    assert run3.status == "succeeded"
    cas_after = {path for path in _files(Path(instance.root)) if "/cas/" in path.replace("\\", "/")}
    new_cas_digests = {Path(path).name for path in cas_after - cas_before}

    # Inspect the raw terminal_egress journal payloads for run 2 and run 3 in CAS.
    from cruxible_core.exhaust.records import JournalStreamIdentityV1

    backend = LocalJournalBackend(
        instance.root / instance.descriptor.storage.exhaust / "procedure-runs"
    )
    assert run2.receipt is not None
    stream = JournalStreamIdentityV1(
        instance_id=instance.descriptor.instance_id,
        journal_family=run2.receipt.journal_family,
        stream_id=run2.receipt.stream_id,
    )
    from cruxible_core.storage.cas import BodyAccessContext

    bodies = instance.body_store()
    access = BodyAccessContext(
        principal_id="unchanged_run_cost_test",
        can_read_body=True,
        can_read_restricted=True,
    )

    def _terminal_digests(run_id: str) -> tuple[dict[str, str], set[str]]:
        digests: dict[str, str] = {}
        captures: set[str] = set()
        for row in backend.select_records(stream, run_id=run_id, event_kind="terminal_egress"):
            envelope = json.loads(bodies.read(row.record.payload_digest, access=access))
            payload = envelope.get("payload", envelope)
            verdict = payload.get("verdict")
            captures.update(payload.get("capture_digests", ()))
            if isinstance(payload.get("request"), dict) and "items_digest" in payload["request"]:
                digests[f"{verdict}:request.items_digest"] = payload["request"]["items_digest"]
            if isinstance(payload.get("prepared"), dict) and "items_digest" in payload["prepared"]:
                digests[f"{verdict}:prepared.items_digest"] = payload["prepared"]["items_digest"]
            if "children_digest" in payload:
                digests[f"{verdict}:children_digest"] = payload["children_digest"]
            if "evidence_digest" in payload:
                digests[f"{verdict}:evidence_digest"] = payload["evidence_digest"]
            receipt = payload.get("receipt")
            if isinstance(receipt, dict) and "children_digest" in receipt:
                digests[f"{verdict}:receipt.children_digest"] = receipt["children_digest"]
        return digests, captures

    digests2, captures2 = _terminal_digests(run2.run_id)
    digests3, captures3 = _terminal_digests(run3.run_id)
    assert digests2 and digests3
    assert captures2 and captures3
    reused_keys = (
        "prepared:request.items_digest",
        "prepared:prepared.items_digest",
        "prepared:children_digest",
        "prepared:evidence_digest",
        "delivered:children_digest",
    )
    for key in reused_keys:
        assert key in digests2 and digests3[key] == digests2[key], (key, digests2, digests3)
    # None of the reused per-item terminal CAS bodies were newly written on run 3.
    assert {digests3[k].removeprefix("sha256:") for k in reused_keys}.isdisjoint(new_cas_digests)

    # Verify the stored CAS bodies use the additive v4/v3 compressed-capable dedup formats.
    def _read_body(digest: str) -> bytes:
        return bodies.read(digest, access=access)

    req_tag, _ = read_terminal_body(
        _read_body,
        digests3["prepared:request.items_digest"],
        tag=TERMINAL_REQUEST_ITEMS_V4,
    )
    prep_tag, _ = read_terminal_body(
        _read_body,
        digests3["prepared:prepared.items_digest"],
        tag=TERMINAL_PREPARED_ITEMS_V3,
    )
    rcpt_tag, _ = read_terminal_body(
        _read_body,
        digests3["delivered:receipt.children_digest"],
        tag=TERMINAL_RECEIPT_CHILDREN_V3,
    )
    assert req_tag == TERMINAL_REQUEST_ITEMS_V4
    assert prep_tag == TERMINAL_PREPARED_ITEMS_V3
    assert rcpt_tag == TERMINAL_RECEIPT_CHILDREN_V3
