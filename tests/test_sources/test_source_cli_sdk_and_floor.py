"""End-to-end tests for Slice 4: CLI `cruxible source`, SDK `cx.sources`, floor, `files.yaml`."""

from __future__ import annotations

import hashlib
import json
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml
from click.testing import CliRunner
from tests.core_support._write_support import (
    CLAIM_TYPES,
    KIND,
    SELF_SOURCE,
    cited_captures,
    seed_write_vocabulary,
)
from tests.support.claim_types import claim_type as build_claim_type
from tests.test_server.test_playbill_sdk_write import _sdk

from cruxible_client import SnapshotEvidence
from cruxible_client.advanced import FileEvidence
from cruxible_client.authoring.sdk_types import Duration
from cruxible_client.authoring.source_file import SourceFileError
from cruxible_client.authoring.workspace import (
    _ensure_workspace_config_ignored,
    write_projection_index,
    write_workspace_floor,
    write_workspace_floor_delta,
)
from cruxible_client.contracts.errors import WriteRefusalError
from cruxible_client.contracts.policies import (
    ClaimEvidenceAdmissionPolicy,
    ClaimEvidenceAdmissionRule,
)
from cruxible_client.contracts.sources import WorkspaceSourceSpec
from cruxible_client.contracts.write import SectionEvidence
from cruxible_core.cli.main import cli
from cruxible_core.runtime.playbill_manager import get_playbill_manager

WI1 = f"{KIND}/wi-1"
WI2 = f"{KIND}/wi-2"

_EVIDENCE_NOTE_CT = build_claim_type(
    predicate=f"{KIND}.evidence_note",
    allowed_subject_kinds=(KIND,),
    value_type={"type": "string"},
    cardinality="one",
    permitted_roles=("observation",),
    evidence_admission_policy=ClaimEvidenceAdmissionPolicy(
        rules=(
            ClaimEvidenceAdmissionRule(
                rule_id="source",
                claim_roles=("observation",),
                capture_contracts=(SELF_SOURCE.identity.name,),
                capture_contract_families=("workspace_file",),
                admission="direct",
                subject_binding="exact_claim_subject",
            ),
        )
    ),
)


def _context(playbill_http: tuple[Any, str, Path], tmp_path: Path) -> tuple[Any, Any, Path]:
    client, instance_id, _ = playbill_http
    actor = client.get(f"/api/v1/{instance_id}/whoami").json()["actor_id"]
    instance = get_playbill_manager().get(instance_id)
    seed_write_vocabulary(
        instance,
        actor_id=actor,
        claim_types=(*CLAIM_TYPES, _EVIDENCE_NOTE_CT),
    )
    cx = _sdk(client, instance_id, tmp_path)
    cx._clock = lambda: datetime.now(UTC)
    return cx, instance, tmp_path / "sdk-workspace"


def _patch_cli(
    monkeypatch: pytest.MonkeyPatch, cx: Any, workspace: Path
) -> tuple[CliRunner, list[str]]:
    """Wire Click CLI to the live HTTP test client for end-to-end CLI verification."""

    monkeypatch.setattr("cruxible_core.cli.commands._common._get_client", lambda: cx._client)
    monkeypatch.setenv("CRUXIBLE_INSTANCE_ID", cx._instance_id)
    monkeypatch.chdir(workspace)
    return CliRunner(), ["--instance-id", cx._instance_id]


def test_zero_overlap_cli_split() -> None:
    """`cruxible files` owns only compile|check|propose; `cruxible source` owns registry + view."""

    runner = CliRunner()
    files_help = runner.invoke(cli, ["files", "--help"])
    assert files_help.exit_code == 0, files_help.output
    for expected in ("compile", "check", "propose"):
        assert expected in files_help.output
    assert runner.invoke(cli, ["files", "add"]).exit_code == 2
    assert runner.invoke(cli, ["files", "remove"]).exit_code == 2

    source_help = runner.invoke(cli, ["source", "--help"])
    assert source_help.exit_code == 0, source_help.output
    for expected in ("ingest", "add", "remove", "list", "show", "export", "plan", "apply"):
        assert expected in source_help.output


def test_one_step_inline_snapshot_utf8_binary_dry_run_and_strict_file_evidence(
    playbill_http: tuple[Any, str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Inline snapshot handles UTF-8 + binary; dry-run writes 0 CAS bytes; FileEvidence refuses."""

    cx, instance, workspace = _context(playbill_http, tmp_path)
    runner, prefix = _patch_cli(monkeypatch, cx, workspace)

    # Create external files outside workspace.
    external_dir = tmp_path / "outside"
    external_dir.mkdir()
    ext_md = external_dir / "vendor-spec.md"
    ext_md.write_text("# Policy\n\n## Quota\nLimit is 42 req/s.\n\n## Notes\nFooter.\n")
    ext_pdf = external_dir / "invoice.pdf"
    pdf_bytes = b"%PDF-1.4\n\x00\xfe\xffbinary-invoice-payload\n%%EOF\n"
    ext_pdf.write_bytes(pdf_bytes)
    pdf_digest = "sha256:" + hashlib.sha256(pdf_bytes).hexdigest()
    md_digest = "sha256:" + hashlib.sha256(ext_md.read_bytes()).hexdigest()

    # Strict FileEvidence: NEVER silently promotes external paths to snapshot.
    with pytest.raises(WriteRefusalError) as refused_file:
        cx.set(
            WI1,
            "status",
            "ready",
            because="External file must refuse under FileEvidence",
            evidence=FileEvidence(file=f"{ext_md}#Limit is 42 req/s."),
        )
    assert refused_file.value.error_code == "cruxible.doc.path_outside_workspace"
    assert "--evidence-snapshot" in (refused_file.value.repair_line or "")
    assert not instance.body_store().verify(md_digest)

    # Dry-run inline snapshot writes ZERO bytes to CAS and ZERO ledger generations.
    before_head = instance.accepted_coordinate().git_oid
    dry = cx.set(
        WI1,
        "evidence_note",
        "42 req/s",
        because="Dry run external UTF-8 snapshot",
        evidence=cx.snapshot(f"{ext_md}#Limit is 42 req/s."),
        dry_run=True,
    )
    assert dry.status == "would_accept", dry
    assert not instance.body_store().verify(md_digest)
    assert instance.accepted_coordinate().git_oid == before_head

    # Dry-run `cruxible source ingest --dry-run` also writes ZERO bytes to CAS.
    dry_ingest = runner.invoke(
        cli, [*prefix, "source", "ingest", str(ext_pdf), "--dry-run", "--json"]
    )
    assert dry_ingest.exit_code == 0, dry_ingest.output
    assert json.loads(dry_ingest.stdout)["status"] == "would_land"
    assert not instance.body_store().verify(pdf_digest)

    # Live one-step inline UTF-8 snapshot via CLI `--evidence-snapshot PATH#ANCHOR`.
    set_utf8 = runner.invoke(
        cli,
        [
            *prefix,
            "set",
            WI1,
            "evidence_note",
            "42 req/s",
            "--because",
            "Cited external vendor spec",
            "--evidence-snapshot",
            f"{ext_md}#Limit is 42 req/s.",
            "--workspace-root",
            str(workspace),
            "--json",
        ],
    )
    assert set_utf8.exit_code == 0, set_utf8.output
    outcome_utf8 = json.loads(set_utf8.stdout)
    assert outcome_utf8["status"] == "accepted"
    assert outcome_utf8["changes"][0]["verdict"] == "supported"
    assert instance.body_store().verify(md_digest)
    assert not (workspace / ".cruxible" / "files.yaml").exists()
    # Snapshot label stores basename only, never host directory paths.
    snaps = cx.sources.list(source_class="snapshot").items
    assert len(snaps) == 1
    assert snaps[0].source.spec.label == "vendor-spec.md"  # type: ignore[union-attr]
    assert str(external_dir) not in str(snaps[0].source.model_dump(mode="json"))

    # Binary snapshot with selector refuses deterministically.
    with pytest.raises(WriteRefusalError) as binary_sel:
        cx.set(
            WI2,
            "evidence_note",
            "invoice",
            because="Binary selector must refuse",
            evidence=SnapshotEvidence(snapshot=f"{ext_pdf}#invoice"),
        )
    assert binary_sel.value.error_code == "cruxible.snapshot.binary_selector_unsupported"

    # Whole-file binary PDF snapshot succeeds via SDK `cx.snapshot(ext_pdf)`.
    pdf_out = cx.set(
        WI2,
        "evidence_note",
        "invoice-paid",
        because="Whole binary PDF evidence",
        evidence=cx.snapshot(ext_pdf),
    )
    assert pdf_out.status == "accepted", pdf_out
    assert pdf_out.changes[0].verdict == "supported"
    assert instance.body_store().verify(pdf_digest)
    assert len(cited_captures(instance, pdf_out.changes[0].claim)) == 1


def test_two_step_named_snapshot_reuse_replace_drift_and_rebind(
    playbill_http: tuple[Any, str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ingest named slot -> cite by ID -> replace -> drift only on changed span -> rebind."""

    cx, _instance, workspace = _context(playbill_http, tmp_path)
    runner, prefix = _patch_cli(monkeypatch, cx, workspace)

    ext = tmp_path / "external_brief.md"
    ext.write_text("# Brief\n\n## Alpha\nAlpha stays fixed.\n\n## Beta\nBeta v1 value.\n")

    # Step 1: Ingest named snapshot slot via CLI.
    ingested = runner.invoke(
        cli, [*prefix, "source", "ingest", str(ext), "--id", "brief-slot", "--json"]
    )
    assert ingested.exit_code == 0, ingested.output
    ingested_json = json.loads(ingested.stdout)
    assert ingested_json["status"] == "landed"
    assert ingested_json["source_id"] == "brief-slot"

    # Step 2: Cite the registered snapshot slot twice (Alpha via section, Beta via anchor).
    c1 = cx.set(
        WI1,
        "status",
        "ready",
        because="Alpha section",
        evidence=cx.snapshot("brief-slot", section="Brief/Alpha"),
    )
    c2 = cx.set(
        WI2,
        "status",
        "ready",
        because="Beta anchor",
        evidence=cx.snapshot("brief-slot#Beta v1 value."),
    )
    assert c1.status == "accepted" and c2.status == "accepted"
    claim_alpha = c1.changes[0].claim
    claim_beta = c2.changes[0].claim
    assert claim_alpha and claim_beta

    # Clean before replacement.
    page_before = cx.next(expiring_within=Duration.days(count=1))
    assert not any(item.reason == "citation_drifted" for item in page_before.items)

    # Step 3: Replace named snapshot slot (Beta changed, Alpha unchanged).
    ext.write_text("# Brief\n\n## Alpha\nAlpha stays fixed.\n\n## Beta\nBeta v2 updated.\n")
    replaced = cx.sources.ingest(ext, source_id="brief-slot", replace=True)
    assert replaced.status == "landed", replaced

    # Only Beta drifted; Alpha stayed unchanged!
    page_after = cx.next(expiring_within=Duration.days(count=1))
    drifted_claims = {
        item.subject_identity for item in page_after.items if item.reason == "citation_drifted"
    }
    assert drifted_claims == {"project.work_item/wi-2#status"}, (
        drifted_claims,
        page_after.items,
    )

    # Step 4: Rebind Beta onto the updated named snapshot slot -> drift clears!
    rebound = cx.rebind(
        claim_beta,
        snapshot="brief-slot#Beta v2 updated.",
        because="Rebind onto v2 snapshot",
    )
    assert rebound.status == "accepted", rebound
    page_clean = cx.next(expiring_within=Duration.days(count=1))
    assert not any(item.reason == "citation_drifted" for item in page_clean.items)

    # `cruxible source show` displays the snapshot card.
    shown = runner.invoke(cli, [*prefix, "source", "show", "brief-slot"])
    assert shown.exit_code == 0, shown.output
    assert "brief-slot" in shown.output and "snapshot" in shown.output


def test_source_export_plan_apply_and_legacy_one_command_migration(
    playbill_http: tuple[Any, str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Optional `.cruxible/files.yaml` supports export/plan/apply and imports legacy catalogs."""

    cx, _instance, workspace = _context(playbill_http, tmp_path)
    runner, prefix = _patch_cli(monkeypatch, cx, workspace)

    (workspace / "docs").mkdir(parents=True, exist_ok=True)
    (workspace / "docs" / "a.md").write_text("# A\nAlpha.\n")
    (workspace / "docs" / "b.md").write_text("# B\nBeta.\n")
    (workspace / "docs" / "c.md").write_text("# C\nGamma.\n")

    # 1. Start with a legacy `catalog_kind: portable` `.cruxible/files.yaml`.
    files_yaml = workspace / ".cruxible" / "files.yaml"
    files_yaml.parent.mkdir(parents=True, exist_ok=True)
    files_yaml.write_text(
        yaml.safe_dump(
            {
                "catalog_kind": "portable",
                "entries": [
                    {"name": "legacy-a", "locator": "docs/a.md"},
                    {"name": "legacy-b", "locator": "docs/b.md"},
                ],
            },
            sort_keys=False,
        )
    )

    # `export` without `--force` refuses legacy unimported entries, worded for the caller's surface.
    with pytest.raises(SourceFileError) as legacy_refused:
        cx.sources.export()
    assert legacy_refused.value.error_code == "cruxible.source_file.legacy_unimported"
    assert "cx.sources.apply()" in (legacy_refused.value.repair_line or "")

    cli_legacy_refused = runner.invoke(
        cli, [*prefix, "source", "export", "--workspace-root", str(workspace)]
    )
    assert cli_legacy_refused.exit_code != 0
    assert "cruxible source apply" in cli_legacy_refused.output

    # `plan` previews importing both legacy entries.
    legacy_plan = cx.sources.plan()
    assert legacy_plan.legacy_format is True
    assert [(e.action, e.source_id) for e in legacy_plan.actionable] == [
        ("add", "legacy-a"),
        ("add", "legacy-b"),
    ]

    # One-command migration: `cruxible source apply` imports both into the ledger!
    migrated = runner.invoke(
        cli, [*prefix, "source", "apply", "--workspace-root", str(workspace), "--json"]
    )
    assert migrated.exit_code == 0, migrated.output
    assert json.loads(migrated.stdout)["status"] == "landed"
    ids = {item.source.source_id for item in cx.sources.list().items}
    assert ids == {"legacy-a", "legacy-b"}

    # Export `cruxible-sources-v1` (legacy entries are now imported and unchanged).
    exported = cx.sources.export()
    assert exported.written and exported.sources == 2
    parsed_export = yaml.safe_load(files_yaml.read_text())
    assert parsed_export["format"] == "cruxible-sources-v1"
    assert set(parsed_export["sources"]) == {"legacy-a", "legacy-b"}

    # Edit declarative `.cruxible/files.yaml`: add workspace c, add remote jira, retire legacy-b.
    parsed_export["sources"]["doc-c"] = {"class": "workspace", "path": "docs/c.md"}
    parsed_export["sources"]["jira-core"] = {
        "class": "remote",
        "uri": "https://example.atlassian.net/browse/CORE",
        "provider": "jira",
    }
    parsed_export["sources"]["legacy-b"] = {"retired": True}
    files_yaml.write_text(yaml.safe_dump(parsed_export, sort_keys=False))

    # `export` refuses while unapplied changes exist.
    with pytest.raises(SourceFileError) as unapplied:
        cx.sources.export()
    assert unapplied.value.error_code == "cruxible.source_file.unapplied_changes"

    # `plan` shows add + add + retire; `apply` lands them in one governed change set!
    plan = cx.sources.plan()
    assert [(e.action, e.source_id) for e in plan.actionable] == [
        ("add", "doc-c"),
        ("add", "jira-core"),
        ("retire", "legacy-b"),
    ]
    applied = cx.sources.apply()
    assert applied.status == "landed", applied
    live = {item.source.source_id: item.source for item in cx.sources.list().items}
    assert set(live) == {"legacy-a", "doc-c", "jira-core"}
    assert live["jira-core"].source_class == "remote"
    assert isinstance(live["doc-c"].spec, WorkspaceSourceSpec)


def test_floor_sources_ledger_index_local_aliases_and_git_exclude(
    playbill_http: tuple[Any, str, Path], tmp_path: Path
) -> None:
    """Floor mirrors governed sources into `sources/LEDGER` and client-joins `sources/INDEX`."""

    cx, _instance, workspace = _context(playbill_http, tmp_path)
    # Initialize a real git repo so `_ensure_workspace_config_ignored` updates `.git/info/exclude`.
    subprocess.run(["git", "init", "-q"], cwd=workspace, check=True)
    _ensure_workspace_config_ignored(workspace)
    exclude_text = (workspace / ".git" / "info" / "exclude").read_text(encoding="utf-8")
    assert "/.cruxible/files.local.yaml" in exclude_text

    # Configure a machine-local root alias in gitignored `.cruxible/files.local.yaml`.
    partner_repo = tmp_path / "partner-repo"
    partner_repo.mkdir()
    (partner_repo / "spec.md").write_text("# Partner\nLine one.\n")
    (workspace / "local.md").write_text("# Local\nLine one.\n")
    (workspace / ".cruxible").mkdir(parents=True, exist_ok=True)
    (workspace / ".cruxible" / "files.local.yaml").write_text(
        yaml.safe_dump({"root_aliases": {"partner": str(partner_repo)}}, sort_keys=False)
    )

    # Register workspace (default + partner root), remote, and snapshot sources.
    assert cx.sources.add("local-doc", "local.md").status == "landed"
    assert cx.sources.add("partner-spec", "spec.md", root="partner").status == "landed"
    assert (
        cx.sources.add("ext-jira", uri="https://jira.example/CORE", provider="jira").status
        == "landed"
    )
    ext_snap = tmp_path / "release.txt"
    ext_snap.write_text("release notes\n")
    assert cx.sources.ingest(ext_snap, source_id="rel-snap").status == "landed"

    # Full floor export -> verify `sources/LEDGER` & client-joined `sources/INDEX`.
    write_workspace_floor(
        lambda: cx._client.export_floor(cx._instance_id),
        instance_id=cx._instance_id,
        workspace=workspace,
    )
    write_projection_index(workspace)

    ledger_path = workspace / ".cruxible" / "floor" / "sources" / "LEDGER"
    index_path = workspace / ".cruxible" / "floor" / "sources" / "INDEX"
    assert ledger_path.is_file()
    ledger_text = ledger_path.read_text(encoding="utf-8")
    assert "local-doc\t-\tworkspace:default:local.md" in ledger_text
    assert "partner-spec\t-\tworkspace:partner:spec.md" in ledger_text
    assert "ext-jira\t-\tremote:jira:https://jira.example/CORE" in ledger_text
    assert "rel-snap\t-\tsnapshot:" in ledger_text

    assert index_path.is_file()
    index_text = index_path.read_text(encoding="utf-8")
    assert "local-doc\t" in index_text and "local.md" in index_text
    assert (
        "partner-spec\t" in index_text and str((partner_repo / "spec.md").resolve()) in index_text
    )

    # Incremental floor delta when retiring a source removes it from `sources/LEDGER`.
    assert cx.sources.remove("ext-jira").status == "landed"
    write_workspace_floor_delta(
        lambda generation, renderer: cx._client.floor_delta(
            cx._instance_id, base_generation=generation, base_renderer=renderer
        ),
        instance_id=cx._instance_id,
        workspace=workspace,
    )
    ledger_after = ledger_path.read_text(encoding="utf-8")
    assert "ext-jira" not in ledger_after
    assert "partner-spec\t-\tworkspace:partner:spec.md" in ledger_after


def test_dry_run_mixed_snapshot_and_foreign_source_same_unuploaded_file(
    playbill_http: tuple[Any, str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Dry-run tx citing one un-uploaded workspace file as Snapshot + File + Section succeeds."""

    from cruxible_client.contracts.errors import CasError
    from cruxible_core.storage.cas import BodyAccessContext, DryRunBodyStore

    cx, instance, workspace = _context(playbill_http, tmp_path)

    shared_file = workspace / "shared.md"
    shared_text = "# Policy\n\n## Quota\nLimit is 42 req/s.\n\n## Notes\nFooter.\n"
    shared_file.write_text(shared_text, encoding="utf-8")
    shared_bytes = shared_file.read_bytes()
    shared_digest = "sha256:" + hashlib.sha256(shared_bytes).hexdigest()

    base_store = instance.body_store()
    assert not base_store.verify(shared_digest)

    damaged_calls: list[tuple[str, str]] = []
    orig_damaged = base_store._damaged

    def _spy_damaged(digest: str, state: Any) -> None:
        damaged_calls.append((digest, str(state)))
        orig_damaged(digest, state)

    monkeypatch.setattr(base_store, "_damaged", _spy_damaged)

    # Unit check on DryRunBodyStore: virtual_byte_length is virtual-only and
    # read does not call _damaged.
    dry_store = DryRunBodyStore(
        base_store,
        {},
        virtual_sizes={shared_digest: len(shared_bytes)},
    )
    assert dry_store.virtual_byte_length(shared_digest) == len(shared_bytes)
    with pytest.raises(CasError, match="CAS object is missing"):
        dry_store.read(
            shared_digest,
            access=BodyAccessContext(principal_id="test", can_read_body=True),
        )
    assert damaged_calls == []

    # Once held in memory, virtual_byte_length returns None and read returns the held bytes.
    dry_store_held = DryRunBodyStore(
        base_store,
        {shared_digest: shared_bytes},
        virtual_sizes={shared_digest: len(shared_bytes)},
    )
    assert dry_store_held.virtual_byte_length(shared_digest) is None
    assert (
        dry_store_held.read(
            shared_digest,
            access=BodyAccessContext(principal_id="test", can_read_body=True),
        )
        == shared_bytes
    )

    # End-to-end dry_run=True transaction mixing SnapshotEvidence (whole),
    # FileEvidence, and SectionEvidence for the same un-uploaded workspace file.
    before_head = instance.accepted_coordinate().git_oid
    with cx.tx(because="Preview mixed snapshot and foreign citations", dry_run=True) as dry_tx:
        dry_tx.update_raw(
            KIND,
            "wi-1",
            evidence_note="42 req/s whole snapshot",
            cite=cx.snapshot(shared_file),
        )
        dry_tx.update_raw(
            KIND,
            "wi-2",
            evidence_note="42 req/s file citation",
            cite=FileEvidence(file="shared.md#Limit is 42 req/s."),
        )
        dry_tx.update_raw(
            KIND,
            "wi-2",
            status="ready",
            cite=SectionEvidence(file="shared.md", section=("Policy", "Quota")),
        )
    assert dry_tx.receipt is not None
    assert dry_tx.receipt.status == "would_accept", dry_tx.receipt
    assert damaged_calls == []
    assert not base_store.verify(shared_digest)
    assert instance.accepted_coordinate().git_oid == before_head
    damaged_calls.clear()

    # Also verify accept="never" previews cleanly as would_await_approval.
    with cx.tx(
        because="Preview mixed citations awaiting approval",
        dry_run=True,
        accept="never",
    ) as dry_prop:
        dry_prop.update_raw(
            KIND,
            "wi-1",
            evidence_note="42 req/s snapshot proposal",
            cite=cx.snapshot(shared_file),
        )
        dry_prop.update_raw(
            KIND,
            "wi-2",
            evidence_note="42 req/s file proposal",
            cite=FileEvidence(file="shared.md#Limit is 42 req/s."),
        )
    assert dry_prop.receipt is not None
    assert dry_prop.receipt.status == "would_await_approval", dry_prop.receipt
    assert damaged_calls == []
    assert not base_store.verify(shared_digest)
    assert instance.accepted_coordinate().git_oid == before_head

    # Also check DryRunBodyStore.virtual_byte_length returns None once bytes exist in base store.
    base_store.store(shared_bytes)
    assert base_store.verify(shared_digest)
    dry_store_present = DryRunBodyStore(
        base_store,
        {},
        virtual_sizes={shared_digest: len(shared_bytes)},
    )
    assert dry_store_present.virtual_byte_length(shared_digest) is None
    assert (
        dry_store_present.read(
            shared_digest,
            access=BodyAccessContext(principal_id="test", can_read_body=True),
        )
        == shared_bytes
    )

    # Stale landing record (physical CAS object unlinked after landing) must stay virtual
    # in preview and must never invoke base_store._damaged() on dry-run reads.
    from cruxible_core.storage.cas import CasError

    damaged_calls.clear()
    base_store._path(shared_digest).unlink()
    assert dry_store_present.virtual_byte_length(shared_digest) == len(shared_bytes)
    with pytest.raises(CasError, match="CAS object is missing"):
        dry_store_present.read(
            shared_digest,
            access=BodyAccessContext(principal_id="test", can_read_body=True),
        )
    assert damaged_calls == []
    # Live store still refuses missing objects and records damage.
    with pytest.raises(CasError, match="CAS object is missing"):
        base_store.read(
            shared_digest,
            access=BodyAccessContext(principal_id="test", can_read_body=True),
        )
    assert len(damaged_calls) >= 1
