"""Regression tests reproducing all 9 Round 2 Codex verification blockers."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest
import yaml
from tests.core_support._write_support import KIND, cited_captures
from tests.test_sources.test_source_cli_sdk_and_floor import WI1, _context, _patch_cli

from cruxible_client import SnapshotEvidence
from cruxible_client.advanced import FileEvidence
from cruxible_client.authoring import workspace as ws_mod
from cruxible_client.authoring.sdk_types import SourceSelectionError
from cruxible_client.authoring.selectors import WorkspaceFiles
from cruxible_client.authoring.source_file import SourceFileError
from cruxible_client.authoring.workspace import (
    observe_next_workspace_with_coverage,
    write_workspace_floor,
    write_workspace_floor_delta,
)
from cruxible_client.contracts.capture_erasure import CaptureEraseRefusedError, CaptureEraseRequest
from cruxible_client.contracts.errors import WriteRefusalError
from cruxible_core.cli.main import cli
from cruxible_core.service.discovery.source_reads import list_registered_sources
from cruxible_core.service.evidence.capture_erasure import service_erase_capture

WI2 = f"{KIND}/wi-2"


def _sha256(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def test_r2_b1_post_rebind_snapshot_erasure_and_shared_whole_body_lock(
    playbill_http: tuple[Any, str, Path], tmp_path: Path
) -> None:
    """R2 #1: post-rebind snapshot erasure keeps accepted provenance; span whole-body lock holds."""

    cx, instance, workspace = _context(playbill_http, tmp_path)
    store = instance.body_store()

    # Part 1a: Cite named snapshot v1, replace to v2, rebind the ONLY citation -> v1 stays erasable!
    snap_file = tmp_path / "slot_src.md"
    v1_bytes = b"# Slot\nVersion one secret line.\n"
    v2_bytes = b"# Slot\nVersion two updated line.\n"
    snap_file.write_bytes(v1_bytes)
    assert cx.sources.ingest(snap_file, source_id="slot-a").status == "landed"

    c1 = cx.set(
        WI1,
        "evidence_note",
        "v1",
        because="Cite v1",
        evidence=cx.snapshot("slot-a#Version one secret line."),
    )
    assert c1.status == "accepted", c1
    claim_id = c1.changes[0].claim
    assert claim_id is not None
    cap_v1 = next(iter(cited_captures(instance, claim_id)))
    d_v1 = _sha256(v1_bytes)

    # Preview before rebind -> would_erase
    prev_before = service_erase_capture(
        instance,
        request=CaptureEraseRequest(capture_digest=cap_v1, because="Preview v1"),
        actor_id="owner",
        previewing=True,
        observe=lambda _c: None,
    )
    assert prev_before.status == "would_erase"

    # Replace snapshot to v2 and rebind the ONLY citing Claim to v2 (removes cap_v1 from `captures`)
    snap_file.write_bytes(v2_bytes)
    assert cx.sources.ingest(snap_file, source_id="slot-a", replace=True).status == "landed"
    rebound = cx.rebind(
        claim_id,
        snapshot="slot-a#Version two updated line.",
        because="Move citation to v2",
    )
    assert rebound.status == "accepted", rebound

    # Preview & erase OLD cap_v1 AFTER rebind MUST STILL SUCCEED!
    prev_after = service_erase_capture(
        instance,
        request=CaptureEraseRequest(capture_digest=cap_v1, because="Erase superseded v1"),
        actor_id="owner",
        previewing=True,
        observe=lambda _c: None,
    )
    assert prev_after.status == "would_erase"
    erased = service_erase_capture(
        instance,
        request=CaptureEraseRequest(capture_digest=cap_v1, because="Erase superseded v1"),
        actor_id="owner",
        previewing=False,
        observe=lambda _c: None,
    )
    assert erased.status == "erased"
    assert not store.verify(d_v1)

    # Part 1b: Shared whole body held by a non-erasable workspace span Capture MUST block erase!
    shared_text = "# Shared\nExact shared span line.\n"
    shared_bytes = shared_text.encode("utf-8")
    (workspace / "shared.md").write_bytes(shared_bytes)
    shared_digest = _sha256(shared_bytes)

    # Cite a span of shared.md via non-erasable workspace FileEvidence (records content_digest).
    ws_out = cx.set(
        WI2,
        "evidence_note",
        "from-ws",
        because="Non-erasable workspace span",
        evidence=FileEvidence(file="shared.md#Exact shared span line."),
    )
    assert ws_out.status == "accepted", ws_out

    # Also ingest the exact same bytes as an erasable snapshot and cite it via a span!
    ext_shared = tmp_path / "ext_shared.md"
    ext_shared.write_bytes(shared_bytes)
    snap_out = cx.set(
        WI1,
        "title",
        "from-snap",
        because="Erasable snapshot sharing whole bytes",
        evidence=cx.snapshot(f"{ext_shared}#Exact shared span line."),
    )
    assert snap_out.status == "accepted", snap_out
    snap_cap = next(iter(cited_captures(instance, snap_out.changes[0].claim)))

    with pytest.raises(CaptureEraseRefusedError) as refused:
        service_erase_capture(
            instance,
            request=CaptureEraseRequest(capture_digest=snap_cap, because="Try erase shared whole"),
            actor_id="owner",
            previewing=False,
            observe=lambda _c: None,
        )
    assert refused.value.error_code == "cruxible.capture.erasure_prohibited"
    assert store.verify(shared_digest)


def test_r2_b2_refused_multi_change_batch_uploads_zero_bytes_to_cas(
    playbill_http: tuple[Any, str, Path], tmp_path: Path
) -> None:
    """R2 #2 (#13): if change 2 fails locally, change 1's snapshot is NOT uploaded to CAS."""

    cx, instance, _workspace = _context(playbill_http, tmp_path)
    f1 = tmp_path / "good_snap.md"
    f2 = tmp_path / "bad_snap.md"
    f1_bytes = b"# Good\nAlpha valid line.\n"
    f1.write_bytes(f1_bytes)
    f2.write_bytes(b"# Bad\nOther text.\n")
    d1 = _sha256(f1_bytes)
    before_head = instance.accepted_coordinate().git_oid

    with pytest.raises(WriteRefusalError) as refused:
        with cx.tx(because="Batch where second change fails locally") as tx:
            tx.update_raw(
                KIND,
                "wi-1",
                evidence_note="alpha",
                cite=SnapshotEvidence(snapshot=f"{f1}#Alpha valid line."),
            )
            tx.update_raw(
                KIND,
                "wi-2",
                evidence_note="missing",
                cite=SnapshotEvidence(snapshot=f"{f2}#MISSING_ANCHOR_TEXT"),
            )
    assert refused.value.error_code == "cruxible.snapshot.anchor_not_found"
    assert instance.accepted_coordinate().git_oid == before_head
    assert not instance.body_store().verify(d1), "refused batch must leave 0 bytes in CAS"


def test_r2_b3_failed_baseline_read_refuses_apply_instead_of_overwriting_concurrent_edit(
    playbill_http: tuple[Any, str, Path], tmp_path: Path
) -> None:
    """R2 #3 (#7): if reading `based_on` coordinate fails, `source apply` fails closed."""

    cx, instance, workspace = _context(playbill_http, tmp_path)
    for name in ("first.md", "second.md", "third.md"):
        (workspace / name).write_text(f"# {name}\n")

    assert cx.sources.add("slot", "first.md").status == "landed"
    base_oid = instance.accepted_coordinate().git_oid
    cx.sources.export()

    # Concurrent writer advances `slot` to `third.md`.
    assert cx.sources.add("slot", "third.md", replace=True).status == "landed"

    # Local edit changes `slot` to `second.md`.
    files_yaml = workspace / ".cruxible" / "files.yaml"
    data = yaml.safe_load(files_yaml.read_text())
    data["sources"]["slot"]["path"] = "second.md"
    files_yaml.write_text(yaml.safe_dump(data, sort_keys=False))

    # Simulate transient failure ONLY when reading the exported `based_on` coordinate.
    orig_list = cx._client.list_sources

    def failing_baseline_list(*args: Any, **kwargs: Any) -> Any:
        if kwargs.get("at") == base_oid:
            raise ConnectionError("simulated baseline read failure")
        return orig_list(*args, **kwargs)

    cx._client.list_sources = failing_baseline_list  # type: ignore[method-assign]
    try:
        with pytest.raises(SourceFileError) as err:
            cx.sources.apply()
        assert err.value.error_code == "cruxible.source_file.baseline_unreadable"
    finally:
        cx._client.list_sources = orig_list  # type: ignore[method-assign]

    # Concurrent writer's `third.md` MUST still be intact!
    live = {
        item.source.source_id: item.source.spec.path  # type: ignore[union-attr]
        for item in cx.sources.list(source_class="workspace").items
    }
    assert live["slot"] == "third.md"


def test_r2_b4_exported_catalog_symlink_into_git_blocked_in_workspace_files_and_next(
    playbill_http: tuple[Any, str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R2 #4 (#5): WorkspaceFiles refuses symlinks resolving into .git or .cruxible."""

    cx, _instance, workspace = _context(playbill_http, tmp_path)
    (workspace / ".git").mkdir(parents=True, exist_ok=True)
    git_cfg = workspace / ".git" / "config"
    git_cfg.write_text("[core]\nsecret = yes\n")
    (workspace / "innocent.md").symlink_to(git_cfg)

    files_yaml = workspace / ".cruxible" / "files.yaml"
    files_yaml.parent.mkdir(parents=True, exist_ok=True)
    files_yaml.write_text(
        yaml.safe_dump(
            {
                "format": "cruxible-sources-v1",
                "sources": {"leak": {"class": "workspace", "path": "innocent.md"}},
            },
            sort_keys=False,
        )
    )

    wf = WorkspaceFiles(workspace)
    with pytest.raises(SourceSelectionError):
        wf.path_for_file("leak")

    read_paths: list[Path] = []
    orig_read = ws_mod.read_projection_source

    def spy_read(path: Path) -> bytes:
        read_paths.append(path.resolve())
        return orig_read(path)

    monkeypatch.setattr(ws_mod, "read_projection_source", spy_read)
    observe_next_workspace_with_coverage(cx._client, cx._instance_id, workspace)
    assert git_cfg.resolve() not in read_paths


def test_r2_b5_root_level_export_explicit_catalog_and_named_root_workflows(
    playbill_http: tuple[Any, str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R2 #5 (#6): root-level files.yaml, `--catalog` on v1, and named-root export all work."""

    cx, _instance, workspace = _context(playbill_http, tmp_path)
    runner, prefix = _patch_cli(monkeypatch, cx, workspace)

    # 5a: Root-level `files.yaml` -> apply -> default export updates root `files.yaml` in place!
    (workspace / "docs").mkdir(parents=True, exist_ok=True)
    (workspace / "docs" / "policy.md").write_text("# Policy\nBody.\n")
    root_yaml = workspace / "files.yaml"
    root_yaml.write_text(
        yaml.safe_dump(
            {
                "catalog_kind": "portable",
                "entries": [
                    {
                        "name": "policy-doc",
                        "locator": "docs/policy.md",
                        "document_id": "policy",
                        "document_kind": "policy",
                        "title": "Policy",
                        "media_type": "text/markdown",
                        "governance_scope": ["project.work_item"],
                    }
                ],
            },
            sort_keys=False,
        )
    )
    assert (
        runner.invoke(
            cli, [*prefix, "source", "apply", "--workspace-root", str(workspace)]
        ).exit_code
        == 0
    )
    exp = runner.invoke(cli, [*prefix, "source", "export", "--workspace-root", str(workspace)])
    assert exp.exit_code == 0, exp.output
    assert not (workspace / ".cruxible" / "files.yaml").exists(), (
        "must not create duplicate catalog"
    )
    assert yaml.safe_load(root_yaml.read_text())["format"] == "cruxible-sources-v1"
    chk = runner.invoke(cli, [*prefix, "files", "check", "--root", str(workspace), "--json"])
    assert chk.exit_code == 0, chk.output

    # 5b: Explicit `--catalog` pointing at exported `cruxible-sources-v1` succeeds!
    chk_explicit = runner.invoke(
        cli,
        [
            *prefix,
            "files",
            "check",
            "--catalog",
            str(root_yaml),
            "--root",
            str(workspace),
            "--json",
        ],
    )
    assert chk_explicit.exit_code == 0, chk_explicit.output

    # 5c: Named-root source in `cruxible-sources-v1` + `files.local.yaml` works in WorkspaceFiles.
    partner = tmp_path / "partner"
    partner.mkdir()
    (partner / "guide.md").write_text("# Guide\nPartner text.\n")
    (workspace / ".cruxible").mkdir(parents=True, exist_ok=True)
    (workspace / ".cruxible" / "files.local.yaml").write_text(
        yaml.safe_dump({"root_aliases": {"partner": str(partner)}}, sort_keys=False)
    )
    assert cx.sources.add("partner-guide", "guide.md", root="partner").status == "landed"
    cx.sources.export()
    wf = WorkspaceFiles(workspace)
    assert wf.path_for_file("partner-guide") == (partner / "guide.md").resolve()


def test_r2_b6_section_fails_closed_on_registry_error_and_fetches_o1_rows(
    playbill_http: tuple[Any, str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R2 #6 (#8): `section` refuses on live registry error and fetches O(1) rows at 5 vs 50."""

    cx, _instance, workspace = _context(playbill_http, tmp_path)
    runner, prefix = _patch_cli(monkeypatch, cx, workspace)

    (workspace / "old.md").write_text("# Intro\nOLD SUPERSEDED TEXT.\n")
    (workspace / "new.md").write_text("# Intro\nNEW LIVE TEXT.\n")
    assert cx.sources.add("slot", "old.md").status == "landed"
    cx.sources.export()
    assert cx.sources.add("slot", "new.md", replace=True).status == "landed"

    # Simulate connection failure on `list_sources` -> MUST exit non-zero and NEVER print old text!
    orig_list = cx._client.list_sources

    def broken_list(*_args: Any, **_kwargs: Any) -> Any:
        raise ConnectionError("daemon unreachable")

    cx._client.list_sources = broken_list  # type: ignore[method-assign]
    try:
        failed = runner.invoke(
            cli, [*prefix, "section", "slot#Intro", "--workspace-root", str(workspace)]
        )
        assert failed.exit_code != 0
        assert "OLD SUPERSEDED TEXT." not in failed.output
        assert "cruxible.doc.registry_unavailable" in failed.output
    finally:
        cx._client.list_sources = orig_list  # type: ignore[method-assign]

    # Seed 50 extra workspace sources and count fetched rows for one `cruxible section` call!
    docs = workspace / "many"
    docs.mkdir()
    sources_map = {}
    for i in range(50):
        (docs / f"m-{i:03d}.md").write_text(f"# M{i}\nLine {i}.\n")
        sources_map[f"many-{i:03d}"] = {"class": "workspace", "path": f"many/m-{i:03d}.md"}
    bulk_yaml = tmp_path / "bulk.yaml"
    bulk_yaml.write_text(yaml.safe_dump({"format": "cruxible-sources-v1", "sources": sources_map}))
    assert cx.sources.apply(bulk_yaml).status == "landed"

    fetched_rows = 0

    def counting_list(*args: Any, **kwargs: Any) -> Any:
        nonlocal fetched_rows
        resp = orig_list(*args, **kwargs)
        fetched_rows += len(resp.items)
        return resp

    cx._client.list_sources = counting_list  # type: ignore[method-assign]
    try:
        ok = runner.invoke(
            cli, [*prefix, "section", "slot#Intro", "--workspace-root", str(workspace)]
        )
        assert ok.exit_code == 0, ok.output
        assert "NEW LIVE TEXT." in ok.stdout
        assert fetched_rows == 1, f"expected O(1) fetch (1 row), got {fetched_rows}"
    finally:
        cx._client.list_sources = orig_list  # type: ignore[method-assign]


def test_r2_b7_idle_next_with_exported_files_yaml_and_sqlite_cited_only_plan(
    playbill_http: tuple[Any, str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R2 #7 (#10b): exported files.yaml causes 0 reads; SQLite cited_only never scans sources."""

    cx, instance, workspace = _context(playbill_http, tmp_path)

    def _seed_and_export(count: int) -> None:
        docs = workspace / "uncited"
        docs.mkdir(exist_ok=True)
        sources_map = {}
        for i in range(count):
            (docs / f"u-{i:03d}.md").write_text(f"# U{i}\nBody {i}.\n")
            sources_map[f"unc-{i:03d}"] = {"class": "workspace", "path": f"uncited/u-{i:03d}.md"}
        files_yaml = workspace / ".cruxible" / "files.yaml"
        files_yaml.parent.mkdir(parents=True, exist_ok=True)
        files_yaml.write_text(
            yaml.safe_dump({"format": "cruxible-sources-v1", "sources": sources_map})
        )
        assert cx.sources.apply().status == "landed"
        cx.sources.export()  # KEEP exported `.cruxible/files.yaml` on disk!

    reads: list[Path] = []
    orig_read = ws_mod.read_projection_source

    def spy_read(path: Path) -> bytes:
        reads.append(path)
        return orig_read(path)

    monkeypatch.setattr(ws_mod, "read_projection_source", spy_read)

    _seed_and_export(5)
    reads.clear()
    observe_next_workspace_with_coverage(cx._client, cx._instance_id, workspace)
    assert reads == [], f"idle next with 5 exported uncited sources read {len(reads)} files"

    # Verify SQLite EXPLAIN QUERY PLAN drives from MATERIALIZED relevant CTE via CROSS JOIN
    # AND executes the exact same SQLite VM instruction count at 5 vs 50 uncited sources!
    sql = (
        "WITH relevant(identity) AS MATERIALIZED ("
        "SELECT identity FROM sources INDEXED BY sources_by_document "
        "WHERE document_id IS NOT NULL "
        "UNION "
        "SELECT 'Source:' || logical_source_id FROM captures "
        "INDEXED BY captures_by_logical_source "
        "WHERE logical_source_id IS NOT NULL "
        "UNION "
        "SELECT 'Source:' || source_id FROM notes INDEXED BY notes_by_source_id "
        "WHERE lifecycle='live'"
        ") "
        "SELECT s.identity, s.artifact_digest FROM relevant r "
        "CROSS JOIN sources s ON s.identity = r.identity "
        "WHERE s.source_class='workspace' AND s.lifecycle='live' ORDER BY s.identity LIMIT 201"
    )

    def _measure_vm_steps() -> tuple[str, int]:
        steps = 0

        def _tick() -> int:
            nonlocal steps
            steps += 1
            return 0

        with instance.bind_accepted_projection(instance.accepted_coordinate()) as proj:
            conn = proj.typed.connection
            plan_lines = [
                str(row[3]) for row in conn.execute("EXPLAIN QUERY PLAN " + sql).fetchall()
            ]
            conn.set_progress_handler(_tick, 1)
            try:
                assert conn.execute(sql).fetchall() == []
            finally:
                conn.set_progress_handler(None, 0)
        return "\n".join(plan_lines), steps

    plan_5, steps_5 = _measure_vm_steps()
    assert "MATERIALIZE relevant" in plan_5, plan_5
    search_pos = (
        plan_5.index("SEARCH s USING INDEX")
        if "SEARCH s USING INDEX" in plan_5
        else plan_5.index("SEARCH t USING INDEX _mvcc_sources_by_class")
    )
    assert plan_5.index("SCAN r") < search_pos, plan_5
    assert "identity=?" in plan_5, plan_5

    # Scale to 50 exported uncited sources -> STILL 0 file reads and IDENTICAL SQLite VM steps!
    _seed_and_export(50)
    reads.clear()
    observe_next_workspace_with_coverage(cx._client, cx._instance_id, workspace)
    assert reads == [], f"idle next with 50 exported uncited sources read {len(reads)} files"
    _plan_50, steps_50 = _measure_vm_steps()
    assert steps_50 == steps_5, (
        f"SQLite VM steps grew from {steps_5} (5 sources) to {steps_50} (50)"
    )
    rows_50, _cursor = list_registered_sources(
        instance,
        instance.accepted_coordinate(),
        source_class="workspace",
        cited_only=True,
    )
    assert rows_50 == ()


def test_r2_b8_floor_delta_removes_deleted_file_and_reads_only_changed_source(
    playbill_http: tuple[Any, str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R2 #8 (#10c): unchanged delta drops deleted file; 1-source change reads 1 file at 5 & 50."""

    cx, _instance, workspace = _context(playbill_http, tmp_path)

    def _seed(count: int) -> None:
        docs = workspace / "fl"
        docs.mkdir(exist_ok=True)
        sources_map = {}
        for i in range(count):
            (docs / f"f-{i:03d}.md").write_text(f"# F{i}\nLine {i}.\n")
            sources_map[f"fl-{i:03d}"] = {"class": "workspace", "path": f"fl/f-{i:03d}.md"}
        tmp_cat = tmp_path / f"cat-{count}.yaml"
        tmp_cat.write_text(
            yaml.safe_dump({"format": "cruxible-sources-v1", "sources": sources_map})
        )
        assert cx.sources.apply(tmp_cat).status == "landed"

    _seed(5)
    write_workspace_floor(
        lambda: cx._client.export_floor(cx._instance_id),
        instance_id=cx._instance_id,
        workspace=workspace,
    )
    proj_index = workspace / ".cruxible" / "floor" / "projections" / "INDEX"
    assert "fl/f-004.md" in proj_index.read_text()

    reads: list[Path] = []
    orig_read = ws_mod.read_projection_source

    def spy_read(path: Path) -> bytes:
        reads.append(path)
        return orig_read(path)

    monkeypatch.setattr(ws_mod, "read_projection_source", spy_read)

    # 8a: Delete local file `fl/f-004.md`, apply unchanged floor delta -> removed with 0 reads!
    (workspace / "fl" / "f-004.md").unlink()
    _d, written = write_workspace_floor_delta(
        lambda g, r: cx._client.floor_delta(cx._instance_id, base_generation=g, base_renderer=r),
        instance_id=cx._instance_id,
        workspace=workspace,
    )
    assert written.status == "unchanged"
    assert "fl/f-004.md" not in proj_index.read_text()
    assert reads == [], f"unchanged delta with 1 deleted file should read 0 files, got {reads}"

    # 8b: Replace 1 locator at 5 sources -> incremental floor delta reads ONLY that 1 file!
    (workspace / "fl" / "f-000-v2.md").write_text("# F0 v2\nUpdated.\n")
    assert cx.sources.add("fl-000", "fl/f-000-v2.md", replace=True).status == "landed"
    reads.clear()
    write_workspace_floor_delta(
        lambda g, r: cx._client.floor_delta(cx._instance_id, base_generation=g, base_renderer=r),
        instance_id=cx._instance_id,
        workspace=workspace,
    )
    assert [p.name for p in reads] == ["f-000-v2.md"]

    # Scale to 50 sources, warm floor, replace 1 locator -> STILL reads ONLY 1 file!
    _seed(50)
    write_workspace_floor(
        lambda: cx._client.export_floor(cx._instance_id),
        instance_id=cx._instance_id,
        workspace=workspace,
    )
    (workspace / "fl" / "f-001-v2.md").write_text("# F1 v2\nUpdated.\n")
    assert cx.sources.add("fl-001", "fl/f-001-v2.md", replace=True).status == "landed"
    reads.clear()
    write_workspace_floor_delta(
        lambda g, r: cx._client.floor_delta(cx._instance_id, base_generation=g, base_renderer=r),
        instance_id=cx._instance_id,
        workspace=workspace,
    )
    assert [p.name for p in reads] == ["f-001-v2.md"]


def test_r2_b9_source_list_enforces_root_and_class_plus_path_filters(
    playbill_http: tuple[Any, str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R2 #9 (#16): `source list --root` and `--class ... --path` never return violating rows."""

    cx, _instance, workspace = _context(playbill_http, tmp_path)
    runner, prefix = _patch_cli(monkeypatch, cx, workspace)

    (workspace / "doc.md").write_text("# Doc\n")
    assert cx.sources.add("doc-one", "doc.md").status == "landed"

    # `--root unmapped` must return 0 items (NOT the `default`-root source)!
    r_unmapped = runner.invoke(cli, [*prefix, "source", "list", "--root", "unmapped", "--json"])
    assert r_unmapped.exit_code == 0, r_unmapped.output
    assert json.loads(r_unmapped.stdout)["items"] == []

    # `--class snapshot --path doc.md` must return 0 items (NOT the `workspace` source)!
    r_mismatch = runner.invoke(
        cli, [*prefix, "source", "list", "--class", "snapshot", "--path", "doc.md", "--json"]
    )
    assert r_mismatch.exit_code == 0, r_mismatch.output
    assert json.loads(r_mismatch.stdout)["items"] == []

    # `--root default` returns `doc-one`!
    r_default = runner.invoke(cli, [*prefix, "source", "list", "--root", "default", "--json"])
    assert r_default.exit_code == 0, r_default.output
    assert [i["source"]["identity"]["name"] for i in json.loads(r_default.stdout)["items"]] == [
        "doc-one"
    ]
