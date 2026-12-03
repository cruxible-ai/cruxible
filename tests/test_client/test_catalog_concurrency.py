"""Parallel writers sharing one checkout never lose a catalog entry or a note write.

Each writer is its own process (as parallel agents sharing a checkout are),
citing overlapping and disjoint uncatalogued files and creating notes files,
some shared with another writer, while every other writer does the same.
"""

from __future__ import annotations

import json
import subprocess
import sys
import textwrap
from pathlib import Path

import yaml

from cruxible_client.authoring.files import ensure_catalog_entries

_WORKER = textwrap.dedent(
    """
    import json, sys, time
    from pathlib import Path

    from cruxible_client.authoring.doc_writes import write_workspace
    from cruxible_client.contracts.get_reads import GetCoordinate
    from cruxible_client.contracts.write import (
        AppendSection, FileEvidence, SetChange, WriteOutcome, WriteRequest,
    )

    workspace, index, go = Path(sys.argv[1]), int(sys.argv[2]), Path(sys.argv[3])
    shared = [f"shared/s{n}.py" for n in range(6)]
    own = [f"own/w{index}-{n}.py" for n in range(2)]
    changes = tuple(
        SetChange(
            subject=f"dev.item/w{index}-{n}",
            field="status",
            value="x",
            evidence=FileEvidence(file=f"{relative}#value = {relative!r}"),
        )
        for n, relative in enumerate([*shared, *own])
    )
    docs = (
        AppendSection(file=f"notes/own-{index}.md", text=f"# Worker {index}\\nmine"),
        AppendSection(file=f"notes/pair-{index // 2}.md", text=f"# Worker {index}\\npaired"),
    )
    request = WriteRequest(because="stress", changes=changes, docs=docs)

    submitted_sources = []

    def submit(observed):
        submitted_sources.extend(
            [item.source_id, item.spec.path] for item in observed.sources
        )
        return WriteOutcome(
            status="accepted", coordinate=GetCoordinate(git_oid="a" * 12, generation=1)
        )

    while not go.exists():
        time.sleep(0.001)
    outcome = write_workspace(request, workspace=workspace, submit=submit)
    print(json.dumps({
        "catalogued": [[item.name, item.written] for item in outcome.catalogued],
        "registered": submitted_sources,
        "docs": [
            [doc.written, None if doc.refusal is None else doc.refusal.code]
            for doc in outcome.docs
        ],
    }))
    """
)

_WRITERS = 8


def test_parallel_processes_lose_no_entries_and_raise_no_spurious_conflicts(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    relatives = [f"shared/s{n}.py" for n in range(6)] + [
        f"own/w{index}-{n}.py" for index in range(_WRITERS) for n in range(2)
    ]
    for relative in relatives:
        path = workspace / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"value = {relative!r}\n")
    script = tmp_path / "worker.py"
    script.write_text(_WORKER)
    go = tmp_path / "go"
    workers = [
        subprocess.Popen(
            [sys.executable, str(script), str(workspace), str(index), str(go)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for index in range(_WRITERS)
    ]
    go.touch()
    reports = []
    for worker in workers:
        out, err = worker.communicate(timeout=120)
        assert worker.returncode == 0, err
        reports.append(json.loads(out.strip().splitlines()[-1]))

    # Zero spurious conflicts: every note write landed and nothing was refused.
    for report in reports:
        assert report["docs"] == [[True, None], [True, None]], report
        assert all(written for _, written in report["catalogued"]), report

    # Writes register workspace sources in the ledger payload without mutating
    # `.cruxible/files.yaml`; deterministic source_ids agree across all writers.
    assert not (workspace / ".cruxible" / "files.yaml").exists()
    by_locator: dict[str, set[str]] = {}
    by_name: dict[str, set[str]] = {}
    for report in reports:
        for source_id, locator in report["registered"]:
            by_locator.setdefault(locator, set()).add(source_id)
            by_name.setdefault(source_id, set()).add(locator)
    notes = [f"notes/own-{index}.md" for index in range(_WRITERS)] + [
        f"notes/pair-{index}.md" for index in range(_WRITERS // 2)
    ]
    assert sorted(by_locator) == sorted([*relatives, *notes])
    assert all(len(ids) == 1 for ids in by_locator.values()), by_locator
    assert all(len(paths) == 1 for paths in by_name.values()), by_name

    # Both writers' sections are in each shared notes file.
    for pair in range(_WRITERS // 2):
        text = (workspace / f"notes/pair-{pair}.md").read_text()
        assert f"# Worker {2 * pair}\n" in text and f"# Worker {2 * pair + 1}\n" in text


def test_ensure_is_idempotent_batched_and_refuses_only_a_taken_name(tmp_path: Path) -> None:
    for relative in ("a.py", "b.py", "c.py"):
        (tmp_path / relative).write_text("x\n")
    first = ensure_catalog_entries(
        tmp_path, [("doc-a.py", tmp_path / "a.py"), ("doc-b.py", tmp_path / "b.py")]
    )
    assert [item.status for item in first] == ["added", "added"]
    catalog = tmp_path / ".cruxible" / "files.yaml"
    before = catalog.stat().st_ino

    again = ensure_catalog_entries(
        tmp_path,
        [
            ("doc-a.py", tmp_path / "a.py"),  # identical: unchanged, not entry_exists
            ("doc-b.py", tmp_path / "c.py"),  # name held by another path: refused
            ("other-a", tmp_path / "a.py"),  # path already named: no second name
        ],
    )
    assert [item.status for item in again] == ["unchanged", "refused", "path_catalogued"]
    assert again[1].error is not None and again[1].error.reason == "entry_exists"
    assert again[2].catalogued_as == "doc-a.py"
    # Nothing new: the catalog file was not rewritten.
    assert catalog.stat().st_ino == before

    mixed = ensure_catalog_entries(
        tmp_path, [("doc-c.py", tmp_path / "c.py"), ("doc-b.py", tmp_path / "c.py")]
    )
    assert [item.status for item in mixed] == ["added", "refused"]
    entries = yaml.safe_load(catalog.read_text())["entries"]
    assert {item["name"]: item["locator"] for item in entries} == {
        "doc-a.py": "a.py",
        "doc-b.py": "b.py",
        "doc-c.py": "c.py",
    }
