"""Backlinks over HTTP through the SDK: the daemon's index, the workspace's drift."""

import pytest
import yaml

from cruxible_client.contracts.backlinks import BacklinksRequest
from tests.core_support._write_support import KIND
from tests.test_server.test_doc_writes import _batch, _context


def test_sdk_backlinks_read_the_index_and_check_drift_in_the_workspace(playbill_http, tmp_path):
    cx, _instance, workspace = _context(playbill_http, tmp_path)
    written = _batch(cx).write()
    assert written.status == "accepted", written
    claim = written.changes[0].claim
    by_subject = cx.backlinks(f"{KIND}/wi-1")
    (link,) = by_subject.links
    assert (link.relation, link.source, link.drift) == ("cites", claim, "unchanged")
    by_section = cx.backlinks(file="notes.md", section=("Decision",))
    assert [item.source for item in by_section.links] == [claim]
    (workspace / "notes.md").write_text("# Decision\nThe basis was edited by hand.\n")
    (drifted,) = cx.backlinks(file="notes.md", section=("Decision",)).links
    assert drifted.drift == "changed_since_cited"
    # The raw route answers without a workspace: the daemon cannot see the file.
    _client, instance_id, _ = playbill_http
    raw = cx._client.backlinks(instance_id, request=BacklinksRequest(ref=f"{KIND}/wi-1"))
    assert raw.links[0].drift == "unknown"


def test_sdk_note_appends_the_section_and_links_it_in_one_write(playbill_http, tmp_path):
    cx, instance, workspace = _context(playbill_http, tmp_path)
    before = instance.accepted_coordinate()
    outcome = cx.note(
        "notes.md",
        text="# Triage\nNot reachable from the entry point.\n",
        about=(f"{KIND}/wi-2",),
        because="Triage context",
    )
    assert outcome.status == "accepted" and outcome.docs[0].written, outcome
    assert instance.accepted_coordinate() != before
    (change,) = outcome.changes
    assert change.op == "about" and change.about == (f"{KIND}/wi-2",) and change.claim is None
    assert "# Triage" in (workspace / "notes.md").read_text()
    (link,) = cx.backlinks(f"{KIND}/wi-2").links
    assert (link.relation, link.source_kind, link.source) == ("about", "Note", change.note)
    assert link.drift == "unchanged"


def test_sdk_link_about_a_section_and_guides_a_claim_type(playbill_http, tmp_path):
    from cruxible_client.authoring.links import GuidanceLinkOutcome

    cx, _instance, workspace = _context(playbill_http, tmp_path)
    noted = cx.note(
        "notes.md",
        text="# Triage\nNot reachable.\n",
        about=(f"{KIND}/wi-1",),
        because="Triage context",
    )
    assert noted.status == "accepted", noted
    # The section by its catalog name, linked about one more Subject.
    linked = cx.link("doc-notes.md#Triage", about=(f"{KIND}/wi-2",), because="Also wi-2")
    assert linked.status == "accepted", linked
    (row,) = cx.backlinks(f"{KIND}/wi-2").links
    assert row.relation == "about"

    # The whole page as guidance of a ClaimType: one catalog entry, one Document.
    target = f"ClaimType:{KIND}.status"
    guided = cx.link("notes.md", guides=(target,))
    assert isinstance(guided, GuidanceLinkOutcome) and guided.catalog_written, guided
    assert guided.proposal.outcome is not None and guided.proposal.outcome.status == "landed"
    catalog = yaml.safe_load((workspace / ".cruxible" / "files.yaml").read_text())
    (entry,) = catalog["entries"]
    assert entry["links"] == [{"relation": "guides", "target_identity": target}]
    (guide,) = cx.backlinks(target).links
    assert guide.relation == "guides"


def test_sdk_guides_link_holds_the_context_coordinate(playbill_http, tmp_path):
    """Omitted at pins the context's coordinate, as the about lane and every write do."""

    cx, _instance, workspace = _context(playbill_http, tmp_path)
    noted = cx.note("notes.md", text="# Guide\nText.\n", about=(f"{KIND}/wi-1",), because="x")
    assert noted.status == "accepted", noted
    target = f"ClaimType:{KIND}.status"
    pinned = cx.at(cx.coordinate)
    # The head moves past the pinned context.
    moved = cx.note("other.md", text="# Other\nMore.\n", about=(f"{KIND}/wi-2",), because="y")
    assert moved.status == "accepted", moved
    files_yaml = workspace / ".cruxible" / "files.yaml"
    assert not files_yaml.exists()
    with pytest.raises(Exception, match="state_moved"):
        pinned.link("notes.md", guides=(target,))
    assert not files_yaml.exists()
    # at=None deliberately opts out of the pin; the current context holds the head.
    assert pinned.link("notes.md", guides=(target,), at=None).catalog_written
    assert files_yaml.exists()


def test_same_write_subject_and_note_via_world_sdk_and_cli_json(
    playbill_http, tmp_path, monkeypatch
):
    """D3 end-to-end: minted, keyed, existing, note-only draft, dry_run/submit, SDK & CLI."""
    import json

    from click.testing import CliRunner

    from cruxible_client.transport.http import CruxibleClient
    from cruxible_core.cli.main import cli

    cx, _instance, workspace = _context(playbill_http, tmp_path)
    http, instance_id, _ = playbill_http

    # Register one minted kind alongside the seeded keyed project.work_item kind.
    minted_kind = "project.finding"
    kind_changes = cx.changes(rationale="Register minted finding kind.")
    kind_changes.field(
        minted_kind,
        "summary",
        "string{min_len: 1, max_len: 200}",
        description="Finding summary.",
    )
    kind_changes.subject_kind(name=minted_kind, minted=True)
    seeded_kind = kind_changes.submit()
    assert seeded_kind.outcome is not None and seeded_kind.outcome.status == "landed"
    cx.refresh()
    w = cx.world()

    # 1. SDK w.write(): minted Subject + Note with dry_run / submit parity.
    finding = w.project.finding.define(summary="Heap spike in worker")
    finding_note = w.note(
        "triage.md",
        heading="Minted Finding",
        text="Observed in prod.",
        about=[finding, f"{KIND}/wi-1"],
    )
    dry_m = w.write(finding, finding_note, because="Preview minted + note.", dry_run=True)
    assert dry_m.status == "would_accept"
    assert finding.address is None
    assert dry_m.changes[-1].about is None
    assert not (workspace / "triage.md").exists()

    live_m = w.write(finding, finding_note, because="Create minted + note.")
    assert live_m.status == "accepted" and live_m.docs[0].written
    assert finding.address is not None and finding.address.startswith(f"{minted_kind}/")
    assert live_m.changes[-1].about == tuple(sorted([finding.address, f"{KIND}/wi-1"]))
    assert "# Minted Finding" in (workspace / "triage.md").read_text()
    cx.refresh()
    assert any(link.relation == "about" for link in cx.backlinks(finding.address).links)

    # 2. SDK w.write(): keyed Subject + Note, then keyed create resolving to existing Subject.
    wi_new = w.project.work_item.define("wi-alpha").set(status="ready")
    wi_note = w.note("triage.md", heading="Keyed Item", text="Alpha rationale.", about=[wi_new])
    dry_k = w.write(wi_new, wi_note, because="Preview keyed + note.", dry_run=True)
    assert dry_k.status == "would_accept"
    assert dry_k.changes[0].subject == f"{KIND}/wi-alpha"
    assert dry_k.changes[-1].about == (f"{KIND}/wi-alpha",)

    live_k = w.write(wi_new, wi_note, because="Create keyed + note.")
    assert live_k.status == "accepted"
    assert wi_new.address == f"{KIND}/wi-alpha"
    assert live_k.changes[-1].about == (f"{KIND}/wi-alpha",)

    w2 = cx.world()
    wi_existing = w2.project.work_item.define("wi-alpha")
    reused_note = w2.note(
        "triage.md", heading="Existing Reuse", text="Second note.", about=[wi_existing]
    )
    live_reused = w2.write(wi_existing, reused_note, because="Reuse existing + note.")
    assert live_reused.status == "accepted"
    assert live_reused.changes[0].resolved == "existing"
    assert live_reused.subjects_added == ()
    assert live_reused.changes[-1].about == (f"{KIND}/wi-alpha",)

    # 3. SDK w.write(): draft mentioned ONLY by the Note.
    orphan = w2.project.work_item.define("wi-orphan").set(status="blocked")
    orphan_note = w2.note(
        "triage.md", heading="Orphan Note", text="Creates orphan.", about=[orphan]
    )
    live_orphan = w2.write(orphan_note, because="Create draft via note only.")
    assert live_orphan.status == "accepted"
    assert orphan.address == f"{KIND}/wi-orphan"
    assert live_orphan.changes[-1].about == (f"{KIND}/wi-orphan",)
    cx.refresh()
    assert any(link.relation == "about" for link in cx.backlinks(f"{KIND}/wi-orphan").links)

    # 4. CLI `cruxible write` JSON: minted + keyed new + keyed existing (dry-run & submit).
    transport = CruxibleClient(base_url="http://cruxible")
    transport._client = http  # type: ignore[assignment]
    monkeypatch.setattr("cruxible_core.cli.commands._common._get_client", lambda: transport)
    monkeypatch.chdir(workspace)

    def run_cli_write(payload: dict[str, object], *, dry_run: bool = False) -> dict[str, object]:
        path = workspace / "write_req.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        args = [
            "--server-url",
            "http://cruxible",
            "--instance-id",
            instance_id,
            "write",
            str(path),
            "--json",
        ]
        if dry_run:
            args.append("--dry-run")
        result = CliRunner().invoke(cli, args)
        assert result.exit_code == 0, result.output
        return json.loads(result.stdout)

    cli_payload = {
        "because": "CLI same-write minted + keyed + existing + note",
        "docs": [
            {
                "op": "append",
                "id": "cli-note",
                "file": "cli_notes.md",
                "heading": "CLI Context",
                "text": "Created via CLI JSON.",
            }
        ],
        "changes": [
            {"op": "create", "label": "m", "subject_kind": minted_kind},
            {"op": "create", "label": "k", "subject_kind": KIND, "key": "wi-cli"},
            {"op": "create", "label": "e", "subject_kind": KIND, "key": "wi-1"},
            {
                "op": "about",
                "ref": "cli-note",
                "subjects": [{"created": "m"}, {"created": "k"}, {"created": "e"}],
            },
        ],
    }
    cli_dry = run_cli_write(cli_payload, dry_run=True)
    assert cli_dry["status"] == "would_accept"
    assert not (workspace / "cli_notes.md").exists()
    assert cli_dry["changes"][3].get("about") is None

    cli_live = run_cli_write(cli_payload, dry_run=False)
    assert cli_live["status"] == "accepted"
    assert (workspace / "cli_notes.md").exists()
    created_minted = cli_live["changes"][0]["subject"]
    assert created_minted.startswith(f"{minted_kind}/")
    assert cli_live["changes"][2]["resolved"] == "existing"
    assert cli_live["changes"][3]["about"] == sorted(
        [created_minted, f"{KIND}/wi-1", f"{KIND}/wi-cli"]
    )
