"""Current-state completeness, change rationale, and rebuild parity."""

from __future__ import annotations

import json
from pathlib import Path

from cruxible_client.contracts.proposal_models import ProposalAdmissionRecord
from cruxible_client.contracts.write import WriteRequest
from cruxible_core.proposals.proposal_notes import admission_bytes
from cruxible_core.service.authoring.write_verbs import service_playbill_write
from cruxible_core.service.floor.floor import service_export_playbill_floor
from cruxible_core.service.floor.floor_content import change_rationales
from tests.core_support._knowledge_loop_support import seed_claims
from tests.core_support._write_support import KIND, caller, seed_write_surface
from tests.test_floor.test_floor_notes_and_retention import review_notes_oid


def test_floor_v5_rebuild_scopes_and_warm_reuse(tmp_path: Path, monkeypatch) -> None:
    instance, _ = seed_claims(tmp_path)
    files = service_export_playbill_floor(instance)
    manifest = json.loads(files["manifest.json"])
    assert manifest["format"] == "playbill-floor-export-v7"
    assert manifest["generation"] == len(instance.accepted_history()) - 1
    assert b"\nstatus: ready  # CLM-" in files["current/project.work_item/wi-42.yaml"]
    # No source content and no provenance mirror: the ledger clone is the audit path.
    assert not any(path.startswith(("provenance/", "documents/")) for path in files)
    changes = [
        json.loads(body)
        for path, body in files.items()
        if path.startswith("changes/") and path.endswith(".json")
    ]
    # One change file per accepted generation after genesis.
    assert len(changes) == len(instance.accepted_history()) - 1
    assert all(change["actor"] == "owner" for change in changes)
    # No boilerplate and no digests in the grep path.
    assert all(
        set(change) == {"sequence", "timestamp", "actor", "rationale", "changed"}
        for change in changes
    )
    assert not any(
        b"sha256:" in body for path, body in files.items() if path.startswith("changes/")
    )
    assert not any(path.startswith(("history/", "evidence/", "cas/")) for path in files)
    # The evidence body is the bytes "status: ready". current/ shows the Claim's
    # value "ready" under its field "status", which spells the same; nothing
    # else may carry those bytes.
    assert not any(
        b"status: ready" in body for path, body in files.items() if not path.startswith("current/")
    )
    # A rebuild from cold memos reproduces the same bytes.
    instance.floor_structure_memo.clear()
    instance.floor_current_memo.clear()
    assert service_export_playbill_floor(instance) == files

    def no_tree(*args, **kwargs):
        raise AssertionError("warm export reconstructed accepted content")

    monkeypatch.setattr(instance, "tree_at", no_tree)
    assert service_export_playbill_floor(instance) == files
    # Returned maps are caller-owned; mutation must not poison cached exports.
    files.pop("README.md")
    assert "README.md" in service_export_playbill_floor(instance)


def test_floor_changes_reverify_no_change_set_record(tmp_path: Path, monkeypatch) -> None:
    instance, _ = seed_claims(tmp_path)
    expected = service_export_playbill_floor(instance)
    instance.floor_current_memo.clear()

    def no_records(*args, **kwargs):
        raise AssertionError("floor changes re-verified a change-set record")

    def no_history(*args, **kwargs):
        raise AssertionError("floor changes scanned accepted history")

    # A change's members come from the history index and its time from the
    # replayed generation, never from a re-verified record.
    monkeypatch.setattr(instance, "retained_record_reader", no_records)
    monkeypatch.setattr(instance, "tree_at", no_history)
    monkeypatch.setattr(instance, "immutable_tree_at", no_history)
    assert service_export_playbill_floor(instance) == expected
    changes = [
        json.loads(body)
        for path, body in expected.items()
        if path.startswith("changes/") and path.endswith(".json")
    ]
    assert changes and all(change["changed"] for change in changes)


def test_change_rationale_is_the_one_get_shows(tmp_path: Path, monkeypatch) -> None:
    """The floor's changes/ file and get name one reason: the accepting admission's."""

    from cruxible_client.contracts.get_reads import GetRequest
    from cruxible_core.service.discovery.get import service_playbill_get
    from cruxible_core.storage.cas import BodyAccessContext

    instance, _ = seed_write_surface(tmp_path)
    request = WriteRequest.model_validate(
        {
            "because": "The writer checked it.",
            "changes": [
                {"op": "set", "subject": f"{KIND}/wi-1", "field": "status", "value": "ready"}
            ],
        }
    )
    written = service_playbill_write(instance, request=request, caller=caller())
    assert written.status == "accepted"
    notes_oid = review_notes_oid(instance)
    assert notes_oid is not None
    with instance.accepted_history_reader() as history:
        generations = [history.generation(item) for item in range(1, history.sequence + 1)]
    expected = change_rationales(instance, generations)
    assert expected[generations[-1].sequence] == ("The writer checked it.",)
    files = service_export_playbill_floor(instance)
    (change,) = (
        json.loads(body)
        for path, body in files.items()
        if path.startswith("changes/") and path.endswith(".json") and b"checked" in body
    )
    assert change["rationale"] == ["The writer checked it."]
    (written_change,) = written.changes
    evidence = service_playbill_get(
        instance,
        request=GetRequest(ref=str(written_change.claim), detail="evidence"),
        access=BodyAccessContext(principal_id="owner", can_read_body=True),
    ).evidence
    assert evidence is not None and [evidence.rationale] == change["rationale"]
    # A note revised after acceptance moves nothing: the admission is the source.
    notes = instance._ledger.read_tree(notes_oid)
    content = next(body for body in notes.values() if b"The writer checked it." in body)
    lines = content.splitlines(keepends=True)
    admission = ProposalAdmissionRecord.model_validate_json(lines[0])
    revised = admission.model_copy(update={"rationale": "Later review text."})
    instance._ledger.write_proposal_note(
        "evaluation", admission.candidate_commit_oid, admission_bytes(revised) + lines[1]
    )
    assert review_notes_oid(instance) != notes_oid
    assert change_rationales(instance, generations) == expected

    # The notes are never read for a rationale, whole or by path.
    def no_tree(_oid):
        raise AssertionError("floor read the notes tree")

    monkeypatch.setattr(instance._ledger, "read_tree", no_tree)
    monkeypatch.setattr(instance, "read_proposal_notes", no_tree)
    assert change_rationales(instance, generations) == expected
