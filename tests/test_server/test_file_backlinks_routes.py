"""End-to-end HTTP, SDK, and CLI tests for `cruxible backlinks --file PATH`."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from cruxible_client.advanced import FileEvidence
from cruxible_client.contracts.backlinks import BacklinksRequest
from cruxible_client.contracts.get_text import backlink_line
from cruxible_client.contracts.write import SectionEvidence
from cruxible_core.cli.main import cli
from cruxible_core.runtime.playbill_manager import get_playbill_manager
from cruxible_core.service.discovery.backlinks import service_playbill_backlinks
from cruxible_core.storage.cas import BodyAccessContext
from tests.core_support._write_support import KIND, seed_write_vocabulary
from tests.test_server.test_playbill_sdk_write import _sdk

_SHORT_CLAIM_RE = re.compile(r"^CLM-[0-9a-f]{12}$")
_FULL_CLAIM_RE = re.compile(r"^CLM-[0-9a-f]{32}$")
_KEY = BodyAccessContext(principal_id="owner", can_read_body=True, can_read_restricted=True)


def _setup_sdk(playbill_http: tuple[Any, str, Path], tmp_path: Path) -> tuple[Any, Any, Path]:
    client, instance_id, _ = playbill_http
    actor = client.get(f"/api/v1/{instance_id}/whoami").json()["actor_id"]
    instance = get_playbill_manager().get(instance_id)
    seed_write_vocabulary(instance, actor_id=actor)
    cx = _sdk(client, instance_id, tmp_path)
    cx._clock = lambda: datetime.now(UTC)
    return cx, instance, tmp_path / "sdk-workspace"


def test_file_backlinks_across_file_section_snapshot_cli_sdk_and_handles(
    playbill_http: tuple[Any, str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cx, instance, workspace = _setup_sdk(playbill_http, tmp_path)
    docs_dir = workspace / "docs"
    docs_dir.mkdir(parents=True, exist_ok=True)
    spec_file = docs_dir / "spec.md"
    spec_text = (
        "# Spec\n\n"
        "## Overview\n"
        "Anchor line alpha governs service retries.\n"
        "Line five defines timeout budget.\n\n"
        "## Quota\n"
        "Max quota is 100 req/s.\n"
    )
    spec_file.write_text(spec_text, encoding="utf-8")
    assert cx.sources.add("spec-doc", "docs/spec.md").status == "landed"

    # Cite the same workspace file four ways: anchor, line-span, whole-file, section,
    # plus one retired Claim that must be excluded.
    c_anchor = cx.set(
        f"{KIND}/wi-1",
        "status",
        "ready",
        because="Anchor citation",
        evidence=FileEvidence(file="docs/spec.md#Anchor line alpha governs service retries."),
    )
    c_lines = cx.set(
        f"{KIND}/wi-2",
        "status",
        "ready",
        because="Line span citation",
        evidence=FileEvidence(file="docs/spec.md", lines=(4, 5)),
    )
    c_whole = cx.set(
        f"{KIND}/wi-3",
        "status",
        "ready",
        because="Whole file line-range citation",
        evidence=FileEvidence(file="docs/spec.md", lines=(1, 8)),
    )
    c_section = cx.set(
        f"{KIND}/wi-4",
        "status",
        "ready",
        because="Section citation",
        evidence=SectionEvidence(file="docs/spec.md", section=("Spec", "Quota")),
    )
    c_retired = cx.set(
        f"{KIND}/wi-5",
        "status",
        "ready",
        because="Temporary citation to retire",
        evidence=FileEvidence(file="docs/spec.md#Max quota is 100 req/s."),
    )
    for out in (c_anchor, c_lines, c_whole, c_section, c_retired):
        assert out.status == "accepted", out
    retired_claim = c_retired.changes[0].claim
    assert retired_claim is not None
    assert cx.retire(retired_claim, because="No longer active").status == "accepted"

    expected_subjects = {f"{KIND}/wi-1", f"{KIND}/wi-2", f"{KIND}/wi-3", f"{KIND}/wi-4"}

    # 1. Service resolution by source_id, Source:<id>, and default-root repo-relative path.
    for target in ("spec-doc", "Source:spec-doc", "docs/spec.md", "./docs/spec.md"):
        res = service_playbill_backlinks(
            instance, request=BacklinksRequest(file=target), access=_KEY
        )
        assert res.target == "spec-doc"
        assert not res.truncated and res.next_cursor is None
        assert len(res.links) == 4, (target, res.links)
        assert {link.subject for link in res.links} == expected_subjects
        assert all(_SHORT_CLAIM_RE.fullmatch(link.source) for link in res.links)
        assert all(link.file == "spec-doc" for link in res.links)
        # Exactly one section row (not duplicated); non-section rows have section=None, drift=None.
        section_rows = [link for link in res.links if link.section is not None]
        non_section_rows = [link for link in res.links if link.section is None]
        assert len(section_rows) == 1
        assert section_rows[0].subject == f"{KIND}/wi-4"
        assert section_rows[0].section == ("Spec", "Quota")
        assert section_rows[0].drift == "unknown"
        assert len(non_section_rows) == 3
        assert all(link.drift is None for link in non_section_rows)
        assert all(link.cited_digest is not None for link in non_section_rows)

    # full_ids=True returns full 32-hex Claim IDs.
    res_full = service_playbill_backlinks(
        instance, request=BacklinksRequest(file="docs/spec.md", full_ids=True), access=_KEY
    )
    assert len(res_full.links) == 4
    assert all(_FULL_CLAIM_RE.fullmatch(link.source) for link in res_full.links)

    # 2. SDK `cx.backlinks(file=...)` resolves path & observes workspace section drift.
    sdk_res = cx.backlinks(file="docs/spec.md")
    assert sdk_res.target == "spec-doc"
    assert {link.subject for link in sdk_res.links} == expected_subjects
    sec_link = next(link for link in sdk_res.links if link.subject == f"{KIND}/wi-4")
    assert sec_link.drift == "unchanged"
    # Mutate section -> SDK reports changed_since_cited on section row only.
    spec_file.write_text(spec_text.replace("100 req/s", "200 req/s"), encoding="utf-8")
    sdk_drifted = cx.backlinks(file="docs/spec.md")
    sec_drifted = next(link for link in sdk_drifted.links if link.subject == f"{KIND}/wi-4")
    assert sec_drifted.drift == "changed_since_cited"
    assert all(link.drift is None for link in sdk_drifted.links if link.section is None)

    # 3. Snapshot source citations via direct source_id (service, SDK, and CLI).
    ext = tmp_path / "vendor-note.md"
    ext.write_text("# Vendor\nSLA is 99.95%.\n", encoding="utf-8")
    assert cx.sources.ingest(ext, source_id="vendor-sla").status == "landed"
    c_snap = cx.set(
        f"{KIND}/wi-6",
        "status",
        "ready",
        because="Snapshot SLA anchor citation",
        evidence=cx.snapshot("vendor-sla#SLA is 99.95%."),
    )
    c_snap_whole = cx.set(
        f"{KIND}/wi-7",
        "status",
        "ready",
        because="Whole snapshot citation",
        evidence=cx.snapshot("vendor-sla", whole=True),
    )
    assert c_snap.status == "accepted" and c_snap_whole.status == "accepted"
    snap_sdk = cx.backlinks(file="vendor-sla")
    assert snap_sdk.target == "vendor-sla"
    assert len(snap_sdk.links) == 2
    assert {link.subject for link in snap_sdk.links} == {f"{KIND}/wi-6", f"{KIND}/wi-7"}
    assert all(link.file == "vendor-sla" and link.section is None for link in snap_sdk.links)

    # 4. CLI `cruxible backlinks --file PATH` (workspace path + snapshot source_id + formatting).
    monkeypatch.setattr("cruxible_core.cli.commands._common._get_client", lambda: cx._client)
    monkeypatch.setenv("CRUXIBLE_INSTANCE_ID", cx._instance_id)
    monkeypatch.chdir(workspace)
    runner = CliRunner()
    prefix = ["--instance-id", cx._instance_id]

    cli_text = runner.invoke(cli, [*prefix, "backlinks", "--file", "docs/spec.md"])
    assert cli_text.exit_code == 0, cli_text.output
    assert "backlinks of docs/spec.md" in cli_text.output
    assert "docs/spec.md#Spec/Quota" in cli_text.output
    assert "changed_since_cited" in cli_text.output
    # Non-section rows must NOT have a trailing '#'.
    assert "docs/spec.md# " not in cli_text.output and "docs/spec.md#\n" not in cli_text.output

    cli_json = runner.invoke(cli, [*prefix, "backlinks", "--file", "docs/spec.md", "--json"])
    assert cli_json.exit_code == 0, cli_json.output
    payload = json.loads(cli_json.stdout)
    assert payload["target"] == "spec-doc"
    assert len(payload["links"]) == 4

    cli_full = runner.invoke(
        cli, [*prefix, "backlinks", "--file", "docs/spec.md", "--full-ids", "--json"]
    )
    assert cli_full.exit_code == 0, cli_full.output
    full_payload = json.loads(cli_full.stdout)
    assert all(_FULL_CLAIM_RE.fullmatch(row["source"]) for row in full_payload["links"])

    cli_snap = runner.invoke(cli, [*prefix, "backlinks", "--file", "vendor-sla", "--json"])
    assert cli_snap.exit_code == 0, cli_snap.output
    snap_payload = json.loads(cli_snap.stdout)
    assert snap_payload["target"] == "vendor-sla"
    assert {row["subject"] for row in snap_payload["links"]} == {f"{KIND}/wi-6", f"{KIND}/wi-7"}

    # Mutually exclusive CLI target combinations refuse cleanly.
    for bad_args in (
        ["backlinks"],
        ["backlinks", f"{KIND}/wi-1", "--file", "docs/spec.md"],
        ["backlinks", "--file", "docs/spec.md", "--section", "docs/spec.md#Spec/Quota"],
    ):
        refused = runner.invoke(cli, [*prefix, *bad_args])
        assert refused.exit_code != 0

    # Direct formatter check: non-section backlink_line has no dangling '#'.
    non_sec_line = backlink_line(snap_sdk.links[0])
    assert "vendor-sla" in non_sec_line and "vendor-sla#" not in non_sec_line
