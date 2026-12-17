"""Shared client-owned workspace and floor mechanics."""

from __future__ import annotations

import base64
import hashlib
import json
import subprocess
from pathlib import Path

import pytest

from cruxible_client import contracts
from cruxible_client.authoring.workspace import (
    WorkspaceError,
    inspect_workspace_floor,
    materialize_floor,
    observe_next_workspace,
    record_floor_output,
    write_workspace_config,
)
from cruxible_client.contracts.canonical import Sha256Value, typed_digest
from cruxible_client.contracts.floor import FloorDelta
from tests.support.floor_exports import delta_from_export, floor_v5_export


def _coordinate(seed: str = "1") -> contracts.AcceptedCoordinate:
    return contracts.AcceptedCoordinate(
        git_oid=seed * 40,
        semantic_root="sha256:" + "2" * 64,
        generation_root="sha256:" + "3" * 64,
        compiler_digest="sha256:" + "4" * 64,
    )


def _delta(*, content: bytes = b'{"fresh":true}\n') -> FloorDelta:
    """The full floor delta the daemon serves the default floor refresh."""

    return delta_from_export(
        floor_v5_export({"cards/fresh.json": content}, coordinate=_coordinate())
    )


def _export(*, content: bytes = b'{"fresh":true}\n') -> contracts.FloorExport:
    inventory = [
        {
            "path": "cards/fresh.json",
            "content_digest": "sha256:" + hashlib.sha256(content).hexdigest(),
            "byte_length": len(content),
            "changed_at": 1,
        }
    ]
    floor_digest = typed_digest(
        Sha256Value,
        "playbill-floor-export-v7",
        {"files": inventory},
    ).tagged
    checksums = {
        "tag": "playbill-floor-checksums-v1",
        "format": "playbill-floor-export-v7",
        "files": inventory,
        "floor_digest": floor_digest,
    }
    checksums_bytes = json.dumps(checksums).encode()
    manifest = {
        "tag": "playbill-floor-manifest-v7",
        "format": "playbill-floor-export-v7",
        "coordinate": _coordinate().model_dump(mode="json"),
        "file_count": len(inventory),
        "checksums_digest": "sha256:" + hashlib.sha256(checksums_bytes).hexdigest(),
        "floor_digest": floor_digest,
    }
    return contracts.FloorExport(
        coordinate=_coordinate(),
        manifest=manifest,
        files=[
            contracts.FloorFile(
                path="manifest.json",
                content_base64=base64.b64encode(json.dumps(manifest).encode()).decode(),
            ),
            contracts.FloorFile(
                path="checksums.json",
                content_base64=base64.b64encode(checksums_bytes).decode(),
            ),
            contracts.FloorFile(
                path="cards/fresh.json",
                content_base64=base64.b64encode(content).decode(),
            ),
        ],
    )


def _workspace(tmp_path: Path) -> Path:
    workspace = tmp_path / "workspace"
    (workspace / ".cruxible").mkdir(parents=True)
    (workspace / ".cruxible/coverage.json").write_text(
        json.dumps(
            {
                "tag": "playbill-coverage-workspace-config-v2",
                "floor_output": {
                    "tag": "playbill-floor-output-v1",
                    "format": "playbill-floor-export-v7",
                },
            }
        ),
        encoding="utf-8",
    )
    return workspace


def test_workspace_config_writer_refuses_differences_and_never_carries_secrets(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    written = write_workspace_config(
        workspace,
        instance_id="inst_one",
        server_url="https://one.example.test",
    )
    original = written.read_bytes()

    with pytest.raises(WorkspaceError, match="--replace"):
        write_workspace_config(
            workspace,
            instance_id="inst_two",
            server_url="https://two.example.test",
        )
    assert written.read_bytes() == original

    written.write_text(
        json.dumps(
            {
                "tag": "playbill-coverage-workspace-config-v2",
                "server_url": "https://one.example.test",
                "instance_id": "inst_one",
                "bearer_token": "must-not-survive",
            }
        ),
        encoding="utf-8",
    )
    write_workspace_config(
        workspace,
        instance_id="inst_two",
        server_socket=str(tmp_path / "daemon.sock"),
        replace=True,
    )
    payload = json.loads(written.read_text(encoding="utf-8"))
    assert payload == {
        "floor_output": {
            "format": "playbill-floor-export-v7",
            "tag": "playbill-floor-output-v1",
        },
        "instance_id": "inst_two",
        "server_socket": str(tmp_path / "daemon.sock"),
        "tag": "playbill-coverage-workspace-config-v2",
    }
    assert "must-not-survive" not in written.read_text(encoding="utf-8")


def test_workspace_config_writer_refuses_credentials_embedded_in_url(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    with pytest.raises(WorkspaceError, match="CRUXIBLE_SERVER_BEARER_TOKEN"):
        write_workspace_config(
            workspace,
            instance_id="inst_secret",
            server_url="https://agent:secret@example.test",
        )

    assert not (workspace / ".cruxible" / "coverage.json").exists()


def test_workspace_config_writer_adds_machine_local_git_exclusion(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    subprocess.run(["git", "init", "-q", str(workspace)], check=True)

    write_workspace_config(
        workspace,
        instance_id="inst_local",
        server_url="https://playbill.example.test",
    )

    excluded = subprocess.run(
        ["git", "-C", str(workspace), "check-ignore", "--quiet", ".cruxible/coverage.json"],
        check=False,
    )
    assert excluded.returncode == 0
    assert b"/.cruxible/coverage.json\n" in (workspace / ".git/info/exclude").read_bytes()
    # The derived world stub stays out of Git too.
    stub_excluded = subprocess.run(
        ["git", "-C", str(workspace), "check-ignore", "--quiet", ".cruxible/world.pyi"],
        check=False,
    )
    assert stub_excluded.returncode == 0
    # So does the file catalog's edit lock, beside the tracked catalog.
    for path, ignored in ((".cruxible/files.yaml.lock", 0), (".cruxible/files.yaml", 1)):
        checked = subprocess.run(
            ["git", "-C", str(workspace), "check-ignore", "--quiet", path], check=False
        )
        assert checked.returncode == ignored, path


def test_an_existing_exclusion_gains_the_catalog_lock_on_the_next_config_write(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    subprocess.run(["git", "init", "-q", str(workspace)], check=True)
    exclude = workspace / ".git/info/exclude"
    older = b"# mine\n/.cruxible/coverage.json\n/.cruxible/identity.json\n/.cruxible/world.pyi\n"
    exclude.write_bytes(older)

    write_workspace_config(
        workspace, instance_id="inst_local", server_url="https://playbill.example.test"
    )

    assert exclude.read_bytes() == (
        older
        + b"/.cruxible/schema.py\n/.cruxible/schema_types.py\n"
        + b"/.cruxible/files.local.yaml\n/.cruxible/files.yaml.lock\n"
        + b"/.cruxible/floor-index.cache.json\n"
        + b"/.cruxible/floor/\n/.cruxible/inspect/\n/.cruxible/.ignore\n"
    )


@pytest.mark.parametrize(
    "existing_floor",
    [None, "playbill-floor-export-v2", "playbill-floor-export-v5", "playbill-floor-export-v6"],
)
def test_floor_output_writer_upgrades_the_config_and_keeps_its_root(
    tmp_path: Path, existing_floor: str | None
) -> None:
    workspace = tmp_path / "workspace"
    config_path = workspace / ".cruxible" / "coverage.json"
    config_path.parent.mkdir(parents=True)
    config_path.write_text(
        json.dumps(
            {
                "tag": "playbill-coverage-workspace-config-v1",
                "server_url": "https://playbill.example.test",
                "instance_id": "inst_floor",
                "root": "docs",
                **(
                    {"floor_output": {"tag": "playbill-floor-output-v1", "format": existing_floor}}
                    if existing_floor is not None
                    else {}
                ),
            }
        ),
        encoding="utf-8",
    )

    record_floor_output(
        workspace,
        instance_id="inst_floor",
        server_url="https://playbill.example.test",
    )

    payload = json.loads(config_path.read_text(encoding="utf-8"))
    assert payload["tag"] == "playbill-coverage-workspace-config-v2"
    assert payload["root"] == "docs"
    assert payload["floor_output"] == {
        "tag": "playbill-floor-output-v1",
        "format": "playbill-floor-export-v7",
    }


def test_replace_upgrades_v1_config_without_dropping_coverage_fields(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    config_path = workspace / ".cruxible" / "coverage.json"
    config_path.parent.mkdir(parents=True)
    preserved = {"root": "docs"}
    config_path.write_text(
        json.dumps(
            {
                "tag": "playbill-coverage-workspace-config-v1",
                "instance_id": "inst_old",
                "server_url": "https://old.example.test",
                **preserved,
            }
        ),
        encoding="utf-8",
    )

    write_workspace_config(
        workspace,
        instance_id="inst_new",
        server_socket=str(tmp_path / "daemon.sock"),
        replace=True,
    )

    payload = json.loads(config_path.read_text(encoding="utf-8"))
    assert payload["tag"] == "playbill-coverage-workspace-config-v2"
    assert payload["instance_id"] == "inst_new"
    assert payload["server_socket"] == str(tmp_path / "daemon.sock")
    assert "server_url" not in payload
    assert {key: payload[key] for key in preserved} == preserved


def test_a_config_carrying_cut_hook_rules_is_refused_with_the_repair(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    config_path = workspace / ".cruxible" / "coverage.json"
    config_path.parent.mkdir(parents=True)
    config_path.write_text(
        json.dumps({"tag": "playbill-coverage-workspace-config-v2", "rules": []}),
        encoding="utf-8",
    )

    with pytest.raises(WorkspaceError, match="catalog the files in .cruxible/files.yaml"):
        record_floor_output(workspace, instance_id="inst_floor", server_url="https://x.test")


def test_materialization_exactly_replaces_and_reports_current(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path)
    destination = workspace / ".cruxible/floor"
    destination.mkdir()
    (destination / "stale.json").write_text("old", encoding="utf-8")

    result = materialize_floor(
        workspace,
        export=_export(),
    )
    status = inspect_workspace_floor(workspace, current_coordinate=_coordinate())

    assert result.floor_digest.startswith("sha256:")
    assert not (destination / "stale.json").exists()
    assert (destination / "cards/fresh.json").read_bytes() == b'{"fresh":true}\n'
    assert status.status == "current"
    assert status.installed_coordinate == _coordinate()
    observation = observe_next_workspace(workspace)
    assert observation["installed_coordinate"] == _coordinate().model_dump(mode="json")
    assert observation["drift_observations"] is None


def test_materialization_refuses_symlink_escape(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (workspace / ".cruxible/floor").symlink_to(outside, target_is_directory=True)

    with pytest.raises(WorkspaceError, match="escapes"):
        materialize_floor(
            workspace,
            export=_export(),
        )


def test_config_refuses_the_obsolete_arbitrary_output_path(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path)
    config_path = workspace / ".cruxible/coverage.json"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    config["floor_output"]["path"] = "other-floor"
    config_path.write_text(json.dumps(config), encoding="utf-8")

    status = inspect_workspace_floor(workspace, current_coordinate=_coordinate())

    assert status.status == "invalid"
    assert "path is obsolete" in (status.message or "")


@pytest.mark.parametrize(
    "exported_path",
    [
        "../outside.json",
        "/" + "tmp/outside.json",
        "cards/../outside.json",
        "cards//outside.json",
    ],
)
def test_materialization_refuses_export_file_escape_forms(
    tmp_path: Path,
    exported_path: str,
) -> None:
    workspace = _workspace(tmp_path)
    export = _export()
    malicious_export = export.model_copy(
        update={
            "files": [
                export.files[0],
                export.files[1],
                export.files[2].model_copy(update={"path": exported_path}),
            ]
        }
    )

    with pytest.raises(WorkspaceError, match="escapes its root"):
        materialize_floor(
            workspace,
            export=malicious_export,
        )


def test_floor_refresh_reuses_verified_files_and_repairs_local_edits(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path)
    export = _export()
    result = materialize_floor(workspace, export=export)
    destination = Path(result.destination)
    card = destination / "cards/fresh.json"
    original = card.stat()
    materialize_floor(workspace, export=export)
    assert card.stat().st_ino == original.st_ino
    assert card.stat().st_mtime_ns == original.st_mtime_ns
    card.write_bytes(b"local corruption")
    extra = destination / "extra.json"
    extra.write_bytes(b"extra")
    materialize_floor(workspace, export=export)
    assert card.read_bytes() == b'{"fresh":true}\n'
    assert not extra.exists()
    # A symlink with matching bytes must be replaced by a regular owned file.
    external = tmp_path / "external.json"
    external.write_bytes(card.read_bytes())
    card.unlink()
    card.symlink_to(external)
    materialize_floor(workspace, export=export)
    assert not card.is_symlink()
    assert external.read_bytes() == card.read_bytes()


@pytest.mark.parametrize(
    "legacy_format",
    [
        "playbill-floor-export-v2",
        "playbill-floor-export-v5",
        "playbill-floor-export-v6",
    ],
)
def test_legacy_floor_profiles_are_refused_with_rewrite_repair(
    tmp_path: Path, legacy_format: str
) -> None:
    from cruxible_client.authoring.workspace import configured_floor_output

    workspace = tmp_path / "workspace"
    config_path = workspace / ".cruxible" / "coverage.json"
    config_path.parent.mkdir(parents=True)
    config_path.write_text(
        json.dumps(
            {
                "tag": "playbill-coverage-workspace-config-v2",
                "instance_id": "inst_floor",
                "floor_output": {"tag": "playbill-floor-output-v1", "format": legacy_format},
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(WorkspaceError, match="floor export --force"):
        configured_floor_output(workspace)


def test_current_v7_floor_profile_reads(tmp_path: Path) -> None:
    from cruxible_client.authoring.workspace import configured_floor_output

    workspace = tmp_path / "workspace"
    config_path = workspace / ".cruxible" / "coverage.json"
    config_path.parent.mkdir(parents=True)
    config_path.write_text(
        json.dumps(
            {
                "tag": "playbill-coverage-workspace-config-v2",
                "instance_id": "inst_floor",
                "floor_output": {
                    "tag": "playbill-floor-output-v1",
                    "format": "playbill-floor-export-v7",
                },
            }
        ),
        encoding="utf-8",
    )
    assert configured_floor_output(workspace) is not None


def test_verified_floor_files_refuses_tampered_or_missing_checksums() -> None:
    from cruxible_client.authoring.workspace import verified_floor_files

    export = _export()
    verified = verified_floor_files(export)
    assert set(verified) == {"manifest.json", "checksums.json", "cards/fresh.json"}

    without_checksums = export.model_copy(
        update={"files": [item for item in export.files if item.path != "checksums.json"]}
    )
    with pytest.raises(WorkspaceError, match="checksums.json"):
        verified_floor_files(without_checksums)

    tampered_checksums = export.model_copy(
        update={
            "files": [
                item.model_copy(
                    update={"content_base64": base64.b64encode(b'{"tampered":true}\n').decode()}
                )
                if item.path == "checksums.json"
                else item
                for item in export.files
            ]
        }
    )
    with pytest.raises(WorkspaceError, match="checksums digest differs"):
        verified_floor_files(tampered_checksums)

    # Duplicate checksum rows with matching file_count and digests must be rejected.
    from cruxible_client.contracts.canonical import Sha256Value

    cards_bytes = b'{"fresh":true}\n'
    cards_digest = "sha256:" + hashlib.sha256(cards_bytes).hexdigest()
    dup_entry = {
        "path": "cards/fresh.json",
        "byte_length": len(cards_bytes),
        "content_digest": cards_digest,
    }
    dup_inventory = [dup_entry, dup_entry]
    dup_floor_digest = typed_digest(
        Sha256Value, "playbill-floor-export-v7", {"files": dup_inventory}
    ).tagged
    dup_checksums_bytes = json.dumps(
        {
            "tag": "playbill-floor-checksums-v1",
            "format": "playbill-floor-export-v7",
            "floor_digest": dup_floor_digest,
            "files": dup_inventory,
        },
        sort_keys=True,
    ).encode("utf-8")
    dup_checksums_digest = "sha256:" + hashlib.sha256(dup_checksums_bytes).hexdigest()
    orig_manifest = json.loads(
        base64.b64decode(
            next(item.content_base64 for item in export.files if item.path == "manifest.json")
        )
    )
    dup_manifest = {
        **orig_manifest,
        "file_count": 2,
        "checksums_digest": dup_checksums_digest,
        "floor_digest": dup_floor_digest,
    }
    dup_manifest_bytes = json.dumps(dup_manifest, sort_keys=True).encode("utf-8")
    dup_export = export.model_copy(
        update={
            "floor_digest": dup_floor_digest,
            "manifest": dup_manifest,
            "files": [
                contracts.FloorFile(
                    path="cards/fresh.json",
                    content_base64=base64.b64encode(cards_bytes).decode(),
                ),
                contracts.FloorFile(
                    path="checksums.json",
                    content_base64=base64.b64encode(dup_checksums_bytes).decode(),
                ),
                contracts.FloorFile(
                    path="manifest.json",
                    content_base64=base64.b64encode(dup_manifest_bytes).decode(),
                ),
            ],
        }
    )
    with pytest.raises(WorkspaceError, match="invalid|duplicate"):
        verified_floor_files(dup_export)


def test_inspect_workspace_floor_rejects_deleted_or_corrupted_checksums(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path)
    materialize_floor(workspace, export=_export())
    assert inspect_workspace_floor(workspace, current_coordinate=_coordinate()).status == "current"

    checksums = workspace / ".cruxible/floor/checksums.json"
    original = checksums.read_bytes()
    checksums.write_bytes(b'{"broken":true}\n')
    corrupted = inspect_workspace_floor(workspace, current_coordinate=_coordinate())
    assert corrupted.status == "invalid"

    checksums.unlink()
    missing = inspect_workspace_floor(workspace, current_coordinate=_coordinate())
    assert missing.status == "invalid"

    checksums.write_bytes(original)
    assert inspect_workspace_floor(workspace, current_coordinate=_coordinate()).status == "current"


def test_write_workspace_floor_delta_recovers_interrupted_v7_commit_without_force(
    tmp_path: Path,
) -> None:
    from cruxible_client.authoring.workspace import write_workspace_floor_delta
    from cruxible_client.contracts.floor import (
        FloorEntry,
        seal_floor_delta,
    )
    from cruxible_client.contracts.floor_inventory import (
        FloorInventory,
        floor_manifest_state,
    )

    workspace = _workspace(tmp_path)
    renderer = "sha256:" + "a" * 64
    notes_digest = "sha256:" + "b" * 64
    c0 = _coordinate("0")
    c1 = _coordinate("1")
    f0 = b'{"v":0}\n'
    f1 = b'{"v":1}\n'
    inv0 = FloorInventory.from_entries(
        (
            FloorEntry(
                path="cards/a.json",
                byte_length=len(f0),
                content_digest="sha256:" + hashlib.sha256(f0).hexdigest(),
                changed_at=0,
            ),
        )
    )
    inv1 = FloorInventory.from_entries(
        (
            FloorEntry(
                path="cards/a.json",
                byte_length=len(f1),
                content_digest="sha256:" + hashlib.sha256(f1).hexdigest(),
                changed_at=1,
            ),
        )
    )
    s0 = floor_manifest_state(
        inv0, renderer=renderer, coordinate=c0, generation=0, notes_digest=notes_digest
    )
    s1 = floor_manifest_state(
        inv1, renderer=renderer, coordinate=c1, generation=1, notes_digest=notes_digest
    )
    full0 = seal_floor_delta(
        {
            "kind": "full",
            "renderer": renderer,
            "head": {
                "generation": 0,
                "git_oid": c0.git_oid,
                "semantic_root": c0.semantic_root,
                "generation_root": c0.generation_root,
                "compiler_digest": c0.compiler_digest,
                "notes_digest": notes_digest,
            },
            "head_manifest_digest": s0.digest,
            "files": [
                {
                    "path": "cards/a.json",
                    "sha256": "sha256:" + hashlib.sha256(f0).hexdigest(),
                    "content_b64": base64.b64encode(f0).decode(),
                    "changed_at": 0,
                }
            ],
        }
    )
    delta01 = seal_floor_delta(
        {
            "kind": "delta",
            "renderer": renderer,
            "base_generation": 0,
            "base_manifest_digest": s0.digest,
            "head": {
                "generation": 1,
                "git_oid": c1.git_oid,
                "semantic_root": c1.semantic_root,
                "generation_root": c1.generation_root,
                "compiler_digest": c1.compiler_digest,
                "notes_digest": notes_digest,
            },
            "head_manifest_digest": s1.digest,
            "files": [
                {
                    "path": "cards/a.json",
                    "sha256": "sha256:" + hashlib.sha256(f1).hexdigest(),
                    "content_b64": base64.b64encode(f1).decode(),
                    "changed_at": 1,
                }
            ],
        }
    )
    floor_dir = workspace / ".cruxible/floor"
    write_workspace_floor_delta(
        lambda base_gen, base_ren: full0,
        instance_id="inst_floor",
        workspace=workspace,
        force=False,
    )
    # Simulate a crash after writing updated files + checksums.json, before writing manifest.json.
    (floor_dir / "cards/a.json").write_bytes(f1)
    (floor_dir / "checksums.json").write_bytes(s1.checksums_content)

    seen_bases: list[tuple[int | None, str | None]] = []

    def fetch(base_gen: int | None, base_ren: str | None):
        seen_bases.append((base_gen, base_ren))
        assert base_gen == 0 and base_ren == renderer
        return delta01

    _delta, written = write_workspace_floor_delta(
        fetch, instance_id="inst_floor", workspace=workspace, force=False
    )
    assert seen_bases == [(0, renderer)]
    assert written.status == "written"
    assert (floor_dir / "manifest.json").read_bytes() == s1.content
    assert inspect_workspace_floor(workspace, current_coordinate=c1).status == "current"

    # A tampered checksums.json that does NOT match head must still refuse without --force.
    f_other = b'{"tampered":true}\n'
    s_other = floor_manifest_state(
        FloorInventory.from_entries(
            (
                FloorEntry(
                    path="cards/a.json",
                    byte_length=len(f_other),
                    content_digest="sha256:" + hashlib.sha256(f_other).hexdigest(),
                    changed_at=1,
                ),
            )
        ),
        renderer=renderer,
        coordinate=c1,
        generation=1,
        notes_digest=notes_digest,
    )
    (floor_dir / "manifest.json").write_bytes(s0.content)
    (floor_dir / "checksums.json").write_bytes(s_other.checksums_content)
    with pytest.raises(WorkspaceError, match="non-empty directory"):
        write_workspace_floor_delta(
            lambda base_gen, base_ren: delta01 if base_gen == 0 else full0,
            instance_id="inst_floor",
            workspace=workspace,
            force=False,
        )


def test_clean_floor_observation_avoids_root_contract_import_and_walk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    workspace = _workspace(tmp_path)
    materialize_floor(workspace, export=_export())

    def unexpected(*args: object, **kwargs: object) -> None:
        pytest.fail("a clean floor scan must not walk the inventory")

    monkeypatch.setattr(os, "walk", unexpected)
    # Resolve the lazy namespace as on a cold CLI invocation.
    monkeypatch.delitem(vars(contracts), "FloorExportPart", raising=False)
    original = contracts.__getattr__

    def lookup(name: str) -> object:
        assert name != "FloorExportPart"
        return original(name)

    monkeypatch.setattr(contracts, "__getattr__", lookup)
    observation = observe_next_workspace(workspace)
    assert observation["installed_coordinate"] == _coordinate().model_dump(mode="json")
    (workspace / ".cruxible/floor/manifest.json").write_text("{")
    assert observe_next_workspace(workspace)["floor_status"] == "invalid"


def test_exported_vocabulary_fast_path_and_strict_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cruxible_client.authoring.vocabulary_file import vocabulary_file_observation
    from cruxible_client.contracts import vocabulary_file

    workspace = _workspace(tmp_path)
    path = workspace / ".cruxible/vocabulary.yaml"
    coord = _coordinate("a")
    header = (
        "# An exported vocabulary\nformat: cruxible-vocabulary-v1\ninstance: inst_demo\nbased_on:\n"
        + "".join(f"  {k}: {v}\n" for k, v in coord.model_dump(exclude={"tag"}).items())
        + f"  vocabulary_digest: {coord.semantic_root}\nkinds: {{}}\n"
    )
    path.write_text(header)
    expected = vocabulary_file_observation(workspace)
    with monkeypatch.context() as patch:
        patch.setattr(
            vocabulary_file,
            "read_vocabulary_header",
            lambda _: pytest.fail("loaded full vocabulary parser"),
        )
        assert observe_next_workspace(workspace)["vocabulary_file"] == expected
    for altered in (
        header.replace("inst_demo", "'inst_demo'"),
        header.replace("git_oid:", "git_oid: invalid\n  git_oid:"),
        header.replace(coord.git_oid, "1" * 40),
        header.replace(coord.git_oid, "0b" + "1" * 38),
    ):
        path.write_text(altered)
        assert observe_next_workspace(workspace)["vocabulary_file"] == vocabulary_file_observation(
            workspace
        )
