"""Tests for multi-path `cruxible source add PATH [PATH ...]` and `--id`."""

from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml
from click.testing import CliRunner
from tests.core_support._write_support import CLAIM_TYPES, seed_write_vocabulary
from tests.test_server.test_playbill_sdk_write import _sdk

from cruxible_client.authoring.source_file import (
    SourceBatchMutationResult,
    SourceFileError,
)
from cruxible_client.contracts.sources import WorkspaceSourceSpec, default_workspace_source_id
from cruxible_core.cli.main import cli
from cruxible_core.runtime.playbill_manager import get_playbill_manager


def _context(playbill_http: tuple[Any, str, Path], tmp_path: Path) -> tuple[Any, Any, Path]:
    client, instance_id, _ = playbill_http
    actor = client.get(f"/api/v1/{instance_id}/whoami").json()["actor_id"]
    instance = get_playbill_manager().get(instance_id)
    seed_write_vocabulary(instance, actor_id=actor, claim_types=CLAIM_TYPES)
    cx = _sdk(client, instance_id, tmp_path)
    cx._clock = lambda: datetime.now(UTC)
    return cx, instance, tmp_path / "sdk-workspace"


def _patch_cli(
    monkeypatch: pytest.MonkeyPatch, cx: Any, workspace: Path
) -> tuple[CliRunner, list[str]]:
    monkeypatch.setattr("cruxible_core.cli.commands._common._get_client", lambda: cx._client)
    monkeypatch.setenv("CRUXIBLE_INSTANCE_ID", cx._instance_id)
    monkeypatch.chdir(workspace)
    return CliRunner(), ["--instance-id", cx._instance_id]


def _generations_between(instance: Any, before_oid: str, after_oid: str) -> int:
    if before_oid == after_oid:
        return 0
    out = subprocess.check_output(
        [
            "git",
            "--git-dir",
            str(instance._ledger.path),
            "rev-list",
            "--count",
            f"{before_oid}..{after_oid}",
        ],
        text=True,
    )
    return int(out.strip())


def test_source_add_multipath_atomic_idempotent_and_backward_compatible(
    playbill_http: tuple[Any, str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Multi-path `source add` lands in 1 generation, stays idempotent, keeps legacy ID PATH."""

    cx, instance, workspace = _context(playbill_http, tmp_path)
    runner, prefix = _patch_cli(monkeypatch, cx, workspace)

    docs = workspace / "docs"
    docs.mkdir(parents=True, exist_ok=True)
    for name in ("a.md", "b.md", "c.md", "d.md", "e.md", "f.md", "spec.md"):
        (docs / name).write_text(f"# {name}\nBody for {name}.\n", encoding="utf-8")

    # 1. Single path with explicit `--id`.
    res_single = runner.invoke(
        cli,
        [*prefix, "source", "add", "--id", "custom-spec", "docs/spec.md", "--json"],
    )
    assert res_single.exit_code == 0, res_single.output
    single_payload = json.loads(res_single.stdout)
    assert single_payload["status"] == "landed"
    assert single_payload["source_id"] == "custom-spec"

    # 2. Missing first path in a 2-path call stays a batch (never registers arg 2 under ID arg 1).
    res_missing = runner.invoke(
        cli,
        [*prefix, "source", "add", "missing.md", "docs/spec.md", "--json"],
    )
    assert res_missing.exit_code == 0, res_missing.output
    missing_payload = json.loads(res_missing.stdout)
    assert missing_payload["status"] == "landed"
    assert missing_payload["source_ids"] == [
        default_workspace_source_id("missing.md"),
        default_workspace_source_id("docs/spec.md"),
    ]
    listed_after_missing = cx.sources.list().items
    assert "missing.md" not in {item.source.source_id for item in listed_after_missing}

    # 2b. Single path with explicit `--id` and `--document-id` works cleanly.
    res_with_doc = runner.invoke(
        cli,
        [
            *prefix,
            "source",
            "add",
            "--id",
            "explicit-alias",
            "docs/spec.md",
            "--document-id",
            "doc-explicit",
            "--json",
        ],
    )
    assert res_with_doc.exit_code == 0, res_with_doc.output
    doc_payload = json.loads(res_with_doc.stdout)
    assert doc_payload["status"] == "landed"
    assert doc_payload["source_id"] == "explicit-alias"

    # 3. Two existing workspace files -> auto-derived IDs in ONE atomic generation!
    id_a = default_workspace_source_id("docs/a.md")
    id_b = default_workspace_source_id("docs/b.md")
    id_c = default_workspace_source_id("docs/c.md")
    id_d = default_workspace_source_id("docs/d.md")
    id_e = default_workspace_source_id("docs/e.md")
    id_f = default_workspace_source_id("docs/f.md")

    before_two = instance.accepted_coordinate().git_oid
    res_two = runner.invoke(
        cli,
        [*prefix, "source", "add", "docs/a.md", "docs/b.md", "--json"],
    )
    assert res_two.exit_code == 0, res_two.output
    two_payload = json.loads(res_two.stdout)
    assert two_payload["status"] == "landed"
    assert two_payload["source_ids"] == [id_a, id_b]
    after_two = instance.accepted_coordinate().git_oid
    assert _generations_between(instance, before_two, after_two) == 1

    # 4. Three+ workspace files -> ONE atomic generation!
    before_three = instance.accepted_coordinate().git_oid
    res_three = runner.invoke(
        cli,
        [*prefix, "source", "add", "docs/c.md", "docs/d.md", "docs/e.md", "--json"],
    )
    assert res_three.exit_code == 0, res_three.output
    three_payload = json.loads(res_three.stdout)
    assert three_payload["status"] == "landed"
    assert three_payload["source_ids"] == [id_c, id_d, id_e]
    after_three = instance.accepted_coordinate().git_oid
    assert _generations_between(instance, before_three, after_three) == 1

    # 5. Idempotency: re-running same multi-path batch writes ZERO new generations.
    res_idem = runner.invoke(
        cli,
        [*prefix, "source", "add", "docs/c.md", "docs/d.md", "docs/e.md", "--json"],
    )
    assert res_idem.exit_code == 0, res_idem.output
    idem_payload = json.loads(res_idem.stdout)
    assert idem_payload["status"] == "unchanged"
    assert idem_payload["source_ids"] == [id_c, id_d, id_e]
    assert instance.accepted_coordinate().git_oid == after_three

    # 5b. Text output for idempotent batch is concise and readable.
    res_idem_txt = runner.invoke(
        cli,
        [*prefix, "source", "add", "docs/a.md", "docs/b.md"],
    )
    assert res_idem_txt.exit_code == 0, res_idem_txt.output
    assert "Unchanged" in res_idem_txt.output
    assert id_a in res_idem_txt.output and id_b in res_idem_txt.output

    # 5c. Duplicate path in the same batch deduplicates cleanly.
    res_dup = runner.invoke(
        cli,
        [*prefix, "source", "add", "docs/a.md", "docs/a.md", "--json"],
    )
    assert res_dup.exit_code == 0, res_dup.output
    dup_payload = json.loads(res_dup.stdout)
    assert dup_payload["status"] == "unchanged"
    assert dup_payload["source_ids"] == [id_a]
    assert instance.accepted_coordinate().git_oid == after_three

    # 6. Partial overlap: existing paths skipped, new path lands in 1 generation.
    before_partial = instance.accepted_coordinate().git_oid
    res_partial = runner.invoke(
        cli,
        [*prefix, "source", "add", "docs/c.md", "docs/d.md", "docs/f.md", "--json"],
    )
    assert res_partial.exit_code == 0, res_partial.output
    partial_payload = json.loads(res_partial.stdout)
    assert partial_payload["status"] == "landed"
    assert partial_payload["source_ids"] == [id_c, id_d, id_f]
    after_partial = instance.accepted_coordinate().git_oid
    assert _generations_between(instance, before_partial, after_partial) == 1

    live = {item.source.source_id: item.source for item in cx.sources.list().items}
    assert {
        "custom-spec",
        "explicit-alias",
        default_workspace_source_id("missing.md"),
        id_a,
        id_b,
        id_c,
        id_d,
        id_e,
        id_f,
    } <= set(live)
    assert isinstance(live[id_f].spec, WorkspaceSourceSpec)
    assert live[id_f].spec.path == "docs/f.md"


def test_source_add_multipath_flags_refusals_root_alias_and_sdk(
    playbill_http: tuple[Any, str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify --dry-run, --no-accept, --root alias, remote --id, refusals, and SDK add_many."""

    cx, instance, workspace = _context(playbill_http, tmp_path)
    runner, prefix = _patch_cli(monkeypatch, cx, workspace)

    (workspace / "p1.md").write_text("# P1\n", encoding="utf-8")
    (workspace / "p2.md").write_text("# P2\n", encoding="utf-8")
    (workspace / "p3.md").write_text("# P3\n", encoding="utf-8")
    (workspace / "p4.md").write_text("# P4\n", encoding="utf-8")

    # Refusal: --document-id with 2 existing files or 3+ files.
    for extra in (["p1.md", "p2.md"], ["p1.md", "p2.md", "p3.md"]):
        bad_doc = runner.invoke(cli, [*prefix, "source", "add", *extra, "--document-id", "doc-1"])
        assert bad_doc.exit_code == 2, bad_doc.output
        assert "--document-id" in bad_doc.output

    # Refusal: --id with 2+ paths.
    bad_id = runner.invoke(cli, [*prefix, "source", "add", "--id", "one", "p1.md", "p2.md"])
    assert bad_id.exit_code == 2, bad_id.output
    assert "--id" in bad_id.output

    # Refusal: no args.
    no_args = runner.invoke(cli, [*prefix, "source", "add"])
    assert no_args.exit_code == 2, no_args.output

    # Remote with --id works; remote with BOTH --id and positional ID refuses.
    remote_ok = runner.invoke(
        cli,
        [
            *prefix,
            "source",
            "add",
            "--id",
            "jira-1",
            "--uri",
            "https://jira.example/1",
            "--provider",
            "jira",
            "--json",
        ],
    )
    assert remote_ok.exit_code == 0, remote_ok.output
    assert json.loads(remote_ok.stdout)["source_id"] == "jira-1"

    remote_both = runner.invoke(
        cli,
        [
            *prefix,
            "source",
            "add",
            "--id",
            "jira-2",
            "jira-pos",
            "--uri",
            "https://jira.example/2",
            "--provider",
            "jira",
        ],
    )
    assert remote_both.exit_code == 2, remote_both.output

    # --dry-run writes ZERO generations and returns would_land.
    before_dry = instance.accepted_coordinate().git_oid
    dry = runner.invoke(cli, [*prefix, "source", "add", "p1.md", "p2.md", "--dry-run", "--json"])
    assert dry.exit_code == 0, dry.output
    assert json.loads(dry.stdout)["status"] == "would_land"
    assert instance.accepted_coordinate().git_oid == before_dry

    # --no-accept creates a proposal without advancing accepted head.
    proposed = runner.invoke(
        cli, [*prefix, "source", "add", "p1.md", "p2.md", "--no-accept", "--json"]
    )
    assert proposed.exit_code == 0, proposed.output
    assert json.loads(proposed.stdout)["status"] == "proposed"
    assert instance.accepted_coordinate().git_oid == before_dry

    # Atomic refusal: pre-register p1's auto-ID pointing at `p4.md`, then batch-add p1 + p2
    # without `--replace` -> refused, and `p2.md` must NOT land either!
    id_p1 = default_workspace_source_id("p1.md")
    id_p2 = default_workspace_source_id("p2.md")
    id_p3 = default_workspace_source_id("p3.md")
    assert cx.sources.add(id_p1, "p4.md").status == "landed"
    before_conflict = instance.accepted_coordinate().git_oid
    conflict = runner.invoke(cli, [*prefix, "source", "add", "p1.md", "p2.md", "--json"])
    assert conflict.exit_code == 1, conflict.output
    conflict_payload = json.loads(conflict.stdout)
    assert conflict_payload["status"] == "refused"
    assert instance.accepted_coordinate().git_oid == before_conflict
    live_ids = {item.source.source_id for item in cx.sources.list().items}
    assert id_p2 not in live_ids

    # Escape outside workspace refuses cleanly with zero writes.
    outside = tmp_path / "outside.md"
    outside.write_text("# Outside\n", encoding="utf-8")
    escaped = runner.invoke(cli, [*prefix, "source", "add", "p2.md", "p3.md", str(outside)])
    assert escaped.exit_code != 0
    assert instance.accepted_coordinate().git_oid == before_conflict

    # With `--replace`, the same batch updates `id_p1` -> `p1.md` and adds `id_p2` in 1 generation.
    replaced_batch = runner.invoke(
        cli, [*prefix, "source", "add", "--replace", "p1.md", "p2.md", "--json"]
    )
    assert replaced_batch.exit_code == 0, replaced_batch.output
    replaced_payload = json.loads(replaced_batch.stdout)
    assert replaced_payload["status"] == "landed"
    assert replaced_payload["source_ids"] == [id_p1, id_p2]
    assert (
        _generations_between(instance, before_conflict, instance.accepted_coordinate().git_oid) == 1
    )
    live_after_replace = {item.source.source_id: item.source for item in cx.sources.list().items}
    assert isinstance(live_after_replace[id_p1].spec, WorkspaceSourceSpec)
    assert live_after_replace[id_p1].spec.path == "p1.md"
    assert id_p2 in live_after_replace

    # Named `--root` alias disambiguates 2 existing files under the alias root!
    partner_repo = tmp_path / "partner"
    partner_repo.mkdir()
    (partner_repo / "alpha.md").write_text("# Alpha\n", encoding="utf-8")
    (partner_repo / "beta.md").write_text("# Beta\n", encoding="utf-8")
    (workspace / ".cruxible").mkdir(parents=True, exist_ok=True)
    (workspace / ".cruxible" / "files.local.yaml").write_text(
        yaml.safe_dump({"root_aliases": {"partner": str(partner_repo)}}, sort_keys=False),
        encoding="utf-8",
    )
    before_partner = instance.accepted_coordinate().git_oid
    res_partner = runner.invoke(
        cli,
        [*prefix, "source", "add", "--root", "partner", "alpha.md", "beta.md", "--json"],
    )
    assert res_partner.exit_code == 0, res_partner.output
    partner_payload = json.loads(res_partner.stdout)
    assert partner_payload["status"] == "landed"
    assert partner_payload["source_ids"] == [
        default_workspace_source_id("alpha.md", root="partner"),
        default_workspace_source_id("beta.md", root="partner"),
    ]
    assert (
        _generations_between(instance, before_partner, instance.accepted_coordinate().git_oid) == 1
    )

    # SDK `cx.sources.add_many(...)` registers atomically and is idempotent on re-run.
    before_sdk = instance.accepted_coordinate().git_oid
    sdk_res = cx.sources.add_many(["p2.md", "p3.md"])
    assert isinstance(sdk_res, SourceBatchMutationResult)
    assert sdk_res.status == "landed"
    assert sdk_res.source_ids == (id_p2, id_p3)
    after_sdk = instance.accepted_coordinate().git_oid
    assert _generations_between(instance, before_sdk, after_sdk) == 1

    sdk_idem = cx.sources.add_many(["p2.md", "p3.md"])
    assert sdk_idem.status == "unchanged"
    assert instance.accepted_coordinate().git_oid == after_sdk

    with pytest.raises(SourceFileError) as empty_err:
        cx.sources.add_many([])
    assert empty_err.value.error_code == "cruxible.source.path_required"
