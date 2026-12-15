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
    from cruxible_client.authoring.sdk import Cruxible

    pinned = cx.at(cx.coordinate)
    stale_unpinned = Cruxible._from_client(  # noqa: SLF001
        cx._client,  # noqa: SLF001
        instance_id=cx._instance_id,  # noqa: SLF001
        workspace=workspace,
    )
    stale_unpinned._coordinate = cx.coordinate  # noqa: SLF001
    # The head moves past both the pinned session and stale_unpinned's cached coordinate.
    moved = cx.note("other.md", text="# Other\nMore.\n", about=(f"{KIND}/wi-2",), because="y")
    assert moved.status == "accepted", moved
    files_yaml = workspace / ".cruxible" / "files.yaml"
    assert not files_yaml.exists()
    with pytest.raises(Exception, match="state_moved"):
        pinned.link("notes.md", guides=(target,))
    # A pinned session refuses conflicting at=None rather than silently escaping its pin.
    with pytest.raises(ValueError, match="pinned"):
        pinned.link("notes.md", guides=(target,), at=None)
    assert not files_yaml.exists()
    with pytest.raises(Exception, match="state_moved"):
        stale_unpinned.link("notes.md", guides=(target,))
    assert not files_yaml.exists()
    # On an unpinned context, at=None deliberately opts out of the stale cached coordinate.
    assert stale_unpinned.link("notes.md", guides=(target,), at=None).catalog_written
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
    from cruxible_client.contracts.authoring.inputs import ClaimTypeInput, SubjectKindInput
    from cruxible_client.contracts.claim_type_inputs import (
        ClaimTypeInputRecord,
        lower_claim_type_input,
    )

    minted_kind = "project.finding"
    summary_ct = lower_claim_type_input(
        ClaimTypeInputRecord.model_validate(
            {
                "predicate": f"{minted_kind}.summary",
                "allowed_subject_kinds": [minted_kind],
                "value": "string{min_len: 1, max_len: 200}",
                "cardinality": "one",
                "permitted_roles": ["normative"],
                "default_role": "normative",
                "description": "Finding summary.",
            }
        ),
        tree={},
    )
    with cx.tx(because="Register minted finding kind.") as seed_tx:
        seed_tx.add_definitions(
            SubjectKindInput(
                kind="subject_kind",
                name=minted_kind,
                minted=True,
                description="Minted finding subject.",
            ),
            ClaimTypeInput(kind="claim_type", claim_type=summary_ct),
        )
    assert seed_tx.receipt is not None and seed_tx.receipt.status == "accepted"
    cx.refresh()
    # 1. SDK cx.tx(): minted Subject + Note with dry_run / submit parity.
    with cx.tx(because="Preview minted + note.", dry_run=True) as dry_tx:
        dry_ref = dry_tx.put_raw(minted_kind, summary="Heap spike in worker")
        dry_tx.note(
            "triage.md",
            heading="Minted Finding",
            text="Observed in prod.",
            about=[dry_ref, f"{KIND}/wi-1"],
        )
    assert dry_tx.receipt is not None and dry_tx.receipt.status == "would_accept"
    assert not (workspace / "triage.md").exists()

    with cx.tx(because="Create minted + note.") as live_tx:
        finding = live_tx.put_raw(minted_kind, summary="Heap spike in worker")
        live_tx.note(
            "triage.md",
            heading="Minted Finding",
            text="Observed in prod.",
            about=[finding, f"{KIND}/wi-1"],
        )
    assert live_tx.receipt is not None and live_tx.receipt.status == "accepted"
    assert live_tx.receipt.outcome is not None and live_tx.receipt.outcome.docs[0].written
    finding_addr = str(finding)
    assert finding_addr.startswith(f"{minted_kind}/")
    assert live_tx.receipt.outcome.changes[-1].about == tuple(
        sorted([finding_addr, f"{KIND}/wi-1"])
    )
    assert "# Minted Finding" in (workspace / "triage.md").read_text()
    cx.refresh()
    assert any(link.relation == "about" for link in cx.backlinks(finding_addr).links)

    # 2. SDK cx.tx(): keyed Subject + Note, then keyed create resolving to existing Subject.
    with cx.tx(because="Preview keyed + note.", dry_run=True) as dry_ktx:
        wi_dry = dry_ktx.put_raw(KIND, "wi-alpha", status="ready")
        dry_ktx.note("triage.md", heading="Keyed Item", text="Alpha rationale.", about=[wi_dry])
    assert dry_ktx.receipt is not None and dry_ktx.receipt.status == "would_accept"
    assert dry_ktx.receipt.outcome is not None
    assert dry_ktx.receipt.outcome.changes[-1].about == (f"{KIND}/wi-alpha",)

    with cx.tx(because="Create keyed + note.") as live_ktx:
        wi_new = live_ktx.put_raw(KIND, "wi-alpha", status="ready")
        live_ktx.note("triage.md", heading="Keyed Item", text="Alpha rationale.", about=[wi_new])
    assert live_ktx.receipt is not None and live_ktx.receipt.status == "accepted"
    assert str(wi_new) == f"{KIND}/wi-alpha"
    assert live_ktx.receipt.outcome is not None
    assert live_ktx.receipt.outcome.changes[-1].about == (f"{KIND}/wi-alpha",)

    with cx.tx(because="Reuse existing + note.") as reuse_tx:
        reuse_tx.put_raw(KIND, "wi-alpha")
        reuse_tx.note(
            "triage.md", heading="Existing Reuse", text="Second note.", about=[f"{KIND}/wi-alpha"]
        )
    assert reuse_tx.receipt is not None and reuse_tx.receipt.status == "accepted"
    assert reuse_tx.receipt.outcome is not None
    assert reuse_tx.receipt.outcome.subjects_added == ()
    assert reuse_tx.receipt.outcome.changes[-1].about == (f"{KIND}/wi-alpha",)

    # 3. SDK cx.tx(): keyed Subject + Note in one transaction.
    with cx.tx(because="Create draft with note.") as orphan_tx:
        orphan = orphan_tx.put_raw(KIND, "wi-orphan", status="blocked")
        orphan_tx.note("triage.md", heading="Orphan Note", text="Creates orphan.", about=[orphan])
    assert orphan_tx.receipt is not None and orphan_tx.receipt.status == "accepted"
    assert str(orphan) == f"{KIND}/wi-orphan"
    assert orphan_tx.receipt.outcome is not None
    assert orphan_tx.receipt.outcome.changes[-1].about == (f"{KIND}/wi-orphan",)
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
