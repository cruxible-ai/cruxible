"""The SDK write verbs over a daemon: cx.set, cx.retire, cx.changes(because=...), World writes."""

from __future__ import annotations

import ast
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from cruxible_client.authoring.sdk import ChangeSetDraft, Cruxible, WriteBatch
from cruxible_client.contracts.errors import WriteRefusalError
from cruxible_client.contracts.write import SlotRef, WriteOutcome
from cruxible_client.transport.http import CruxibleClient
from cruxible_core.runtime.playbill_manager import get_playbill_manager
from tests.core_support._write_support import (
    KIND,
    REPORTS,
    cited_captures,
    report_evidence,
    seed_write_vocabulary,
)

WI1 = f"{KIND}/wi-1"


def _sdk(client: TestClient, instance_id: str, tmp_path: Path, name: str = "sdk") -> Cruxible:
    transport = CruxibleClient(base_url="http://testserver")
    transport._client._client = client  # type: ignore[attr-defined]  # noqa: SLF001
    workspace = tmp_path / f"{name}-workspace"
    workspace.mkdir()
    return Cruxible._from_client(  # noqa: SLF001
        transport,
        instance_id=instance_id,
        workspace=workspace,
        clock=lambda: datetime(2026, 9, 29, 12, tzinfo=UTC),
    )


@pytest.fixture
def pb(playbill_http: tuple[TestClient, str, Path], tmp_path: Path) -> Cruxible:
    client, instance_id, _key = playbill_http
    actor = client.get(f"/api/v1/{instance_id}/whoami").json()["actor_id"]
    seed_write_vocabulary(get_playbill_manager().get(instance_id), actor_id=actor)
    return _sdk(client, instance_id, tmp_path)


def test_set_accepts_revises_and_advances_the_connection(pb: Cruxible) -> None:
    first = pb.set(WI1, "status", "ready", because="Checked.")
    assert isinstance(first, WriteOutcome) and first.status == "accepted"
    assert first.accepted_coordinate is not None
    assert pb.coordinate.git_oid == first.accepted_coordinate.git_oid

    second = pb.set(WI1, "status", "done", because="Shipped.")
    assert second.changes[0].revises == first.changes[0].claim
    assert second.changes[0].verdict == "supported"


def test_a_stale_set_refuses_then_setting_again_replaces_the_value_it_showed(
    pb: Cruxible, playbill_http: tuple[TestClient, str, Path], tmp_path: Path
) -> None:
    first = pb.set(WI1, "status", "ready", because="Checked.")
    client, instance_id, _key = playbill_http
    _sdk(client, instance_id, tmp_path, name="other").set(
        WI1, "status", "blocked", because="Someone else."
    )
    with pytest.raises(WriteRefusalError) as caught:
        pb.set(WI1, "status", "done", because="Stale.")
    assert caught.value.error_code == "cruxible.write.slot_changed"
    assert "'blocked'" in str(caught.value)
    again = pb.set(WI1, "status", "done", because="Seen it; replacing.")
    assert again.status == "accepted"
    assert again.changes[0].before == "blocked"
    assert again.changes[0].revises == first.changes[0].claim


def test_a_refusal_raises_a_typed_error_carrying_the_outcome(pb: Cruxible) -> None:
    with pytest.raises(WriteRefusalError) as caught:
        pb.set(WI1, "status", "dne", because="x")
    error = caught.value
    assert error.error_code == "cruxible.write.value_not_member"
    assert error.candidates == ("done",)
    assert "blocked, done, ready" in str(error)
    assert isinstance(error.outcome, WriteOutcome) and error.outcome.status == "refused"


def test_a_batch_writes_two_adds_and_a_retire_as_one_change_set(pb: Cruxible) -> None:
    status = pb.set(WI1, "status", "ready", because="x").changes[0].claim
    batch = pb.changes(because="Linked and cleaned.")
    assert isinstance(batch, WriteBatch)
    outcome = (
        batch.add(WI1, "governs", f"{KIND}/wi-2")
        .add(WI1, "governs", f"{KIND}/wi-3")
        .retire(SlotRef(subject=WI1, field="status"))
        .write()
    )
    assert outcome.status == "accepted", outcome
    assert [item.op for item in outcome.changes] == ["add", "add", "retire"]
    assert outcome.changes[2].claim == status
    assert "WriteBatch(because='Linked and cleaned.'" in repr(batch)
    # The full authoring changeset is still what changes(rationale=...) opens.
    assert isinstance(pb.changes(rationale="Author by hand."), ChangeSetDraft)
    assert isinstance(pb.changes(), ChangeSetDraft)


def test_expect_compares_by_value_on_set_retire_and_a_batch(
    pb: Cruxible, playbill_http: tuple[TestClient, str, Path], tmp_path: Path
) -> None:
    pb.set(WI1, "status", "ready", because="Checked.", expect=[])
    client, instance_id, _key = playbill_http
    _sdk(client, instance_id, tmp_path, name="other").set(
        WI1, "status", "blocked", because="Someone else."
    )
    with pytest.raises(WriteRefusalError) as caught:
        pb.set(WI1, "status", "done", because="Stale.", expect="ready", at=None)
    assert caught.value.error_code == "cruxible.write.slot_changed"
    assert "holds 'blocked'" in str(caught.value)
    replaced = pb.set(WI1, "status", "done", because="Seen.", expect="blocked", at=None)
    assert replaced.status == "accepted" and replaced.changes[0].before == "blocked"

    linked = (
        pb.changes(because="Linked.")
        .add(WI1, "governs", f"{KIND}/wi-2", expect_absent=True)
        .write()
    )
    assert linked.status == "accepted", linked
    with pytest.raises(WriteRefusalError) as present:
        pb.changes(because="Again.").add(WI1, "governs", f"{KIND}/wi-2", expect_absent=True).write()
    assert present.value.error_code == "cruxible.write.value_already_present"
    ended = pb.retire(SlotRef(subject=WI1, field="status"), because="Withdrawn.", expect="done")
    assert ended.status == "accepted", ended
    batch = pb.changes(because="Unlinked.").retire(
        SlotRef(subject=WI1, field="governs"), expect=[f"{KIND}/wi-2"]
    )
    assert batch.changes[0].expect == (f"{KIND}/wi-2",)  # type: ignore[union-attr]
    assert batch.write().status == "accepted"


def test_a_batch_names_its_subject_once(pb: Cruxible) -> None:
    pb.set(WI1, "title", "Old", because="x")
    batch = pb.changes(because="Triaged.", subject=WI1)
    batch.set("status", "ready").add("governs", f"{KIND}/wi-2")
    batch.set("status", "done", subject=f"{KIND}/wi-3").retire(SlotRef(field="title"))
    assert "subject='project.work_item/wi-1'" in repr(batch)
    outcome = batch.write()
    assert outcome.status == "accepted", outcome
    assert [item.subject for item in outcome.changes] == [WI1, WI1, f"{KIND}/wi-3", WI1]
    with pytest.raises(TypeError, match="names its subject once"):
        batch.set(WI1, "status", "ready", subject=WI1)  # type: ignore[call-overload]
    with pytest.raises(WriteRefusalError) as caught:
        pb.changes(because="No subject.").set("status", "ready").write()
    assert caught.value.error_code == "cruxible.write.subject_required"
    with pytest.raises(ValueError, match="write batch"):
        pb.changes(rationale="x", subject=WI1)  # type: ignore[call-overload]


def test_capture_handles_and_contract_evidence_from_the_sdk(
    pb: Cruxible, playbill_http: tuple[TestClient, str, Path], tmp_path: Path
) -> None:
    from cruxible_client.contracts.write import (
        CaptureEvidence,
        ContractEvidence,
        FileEvidence,
        capture_handle,
    )

    workspace = pb._workspace  # noqa: SLF001
    report_evidence(workspace, "Count: 3")
    first = pb.set(
        WI1, "measured", 3, because="Counted.", evidence=FileEvidence(file="reports.md#Count: 3")
    )
    assert first.changes[0].verdict == "supported", first
    _client, instance_id, _key = playbill_http
    instance = get_playbill_manager().get(instance_id)
    (digest,) = cited_captures(instance, first.changes[0].claim or "")
    handle = capture_handle(digest)
    cited = pb.set(
        f"{KIND}/wi-2",
        "measured",
        3,
        because="Same report.",
        evidence=CaptureEvidence(capture=handle),
    )
    assert cited.changes[0].capture == handle
    batch = pb.changes(because="Counted.", subject=WI1).add(
        "labels", "counted", evidence=ContractEvidence(contract=REPORTS.identity.name)
    )
    assert batch.write().changes[0].capture == handle
    with pytest.raises(WriteRefusalError) as caught:
        pb.set(
            f"{KIND}/wi-3",
            "measured",
            3,
            because="x",
            evidence=CaptureEvidence(capture="CAP-" + "0" * 12),
        )
    assert caught.value.error_code == "cruxible.write.capture_not_found"


def test_retire_dry_run_and_proposal_activate(pb: Cruxible) -> None:
    claim = pb.set(WI1, "title", "Old", because="x").changes[0].claim
    assert claim is not None
    preview = pb.retire(claim, because="Gone.", dry_run=True)
    assert preview.status == "would_accept"
    proposed = pb.retire(claim, because="Gone.", accept="never")
    assert proposed.status == "awaiting_approval" and proposed.proposal is not None
    proposal = pb.proposal(proposed.proposal.proposal_id)
    assert repr(proposal) == f"Proposal({proposed.proposal.proposal_id!r})"
    listed = pb.proposals(status="open")
    assert proposal.proposal_id in [entry.proposal_id for entry in listed.entries]
    receipt = proposal.activate()
    assert receipt.status == "accepted"
    assert proposal.proposal_id not in [
        entry.proposal_id for entry in pb.proposals(status="open").entries
    ]


def test_sequential_writes_and_stale_slot_refusal(
    pb: Cruxible, playbill_http: tuple[TestClient, str, Path], tmp_path: Path
) -> None:
    assert pb.set(WI1, "status", "ready", because="Checked.").status == "accepted"
    again = (
        pb.changes(because="Shipped.", subject=WI1)
        .set("status", "done")
        .set("title", "Tidy the CLI")
        .write()
    )
    assert again.status == "accepted", again
    assert [change.field for change in again.changes] == ["status", "title"]
    assert pb.add(WI1, "governs", f"{KIND}/wi-2", because="Linked.").status == "accepted"
    with pytest.raises(WriteRefusalError) as present:
        pb.add(WI1, "governs", f"{KIND}/wi-2", because="Again.", expect_absent=True)
    assert present.value.error_code == "cruxible.write.value_already_present"
    assert pb.add(WI1, "governs", f"{KIND}/wi-2", because="Linked.").changes[0].already_live
    preview = pb.retire(f"{WI1}#title", because="Untitled.", dry_run=True)
    assert preview.status == "would_accept"
    assert pb.retire(f"{WI1}#title", because="Untitled.").status == "accepted"

    pinned = pb.at(pb.coordinate)
    client, instance_id, _key = playbill_http
    other = _sdk(client, instance_id, tmp_path, name="other")
    other.set(WI1, "status", "blocked", because="Someone else.")
    with pytest.raises(WriteRefusalError) as caught:
        pinned.set(WI1, "status", "ready", because="Stale.")
    assert caught.value.error_code == "cruxible.write.slot_changed"
    assert pinned.set(f"{KIND}/wi-3", "status", "ready", because="x").status == "accepted"


def test_the_schema_stub_types_subject_fields_with_enum_literals(pb: Cruxible) -> None:
    from cruxible_client.authoring.schema_stub import RenderedSchemaStub

    stub = pb.stub()
    ast.parse(stub)
    assert "class WorkItem(Subject):" in stub
    assert isinstance(stub, RenderedSchemaStub) and stub.types_text is not None
    ast.parse(stub.types_text)
    assert "class WorkItemPatch(TypedDict, total=False):" in stub.types_text
    assert (
        "Literal['blocked', 'done', 'ready']" in stub
        or 'Literal["blocked", "done", "ready"]' in stub
    )
    assert "governs: list[Ref[WorkItem]]" in stub.types_text
    assert "ruling: str" in stub.types_text


def test_incoming_reads_the_edges_pointing_at_a_subject_over_http_and_the_sdk(
    pb: Cruxible, playbill_http: tuple[TestClient, str, Path]
) -> None:
    from cruxible_client.contracts.get_reads import GetIncoming

    target = f"{KIND}/wi-2"
    outcome = (
        pb.changes(because="Both govern wi-2.")
        .add(WI1, "governs", target)
        .add(f"{KIND}/wi-3", "governs", target)
        .write()
    )
    assert outcome.status == "accepted", outcome
    client, instance_id, _key = playbill_http
    url = f"/api/v1/{instance_id}/get"
    first = client.post(url, json={"ref": target, "detail": "incoming", "limit": 1})
    assert first.status_code == 200, first.text
    page = first.json()
    assert page["truncated"] is True and len(page["incoming"]["claims"]) == 1
    rest = client.post(
        url, json={"ref": target, "detail": "incoming", "cursor": page["next_cursor"]}
    )
    assert rest.status_code == 200, rest.text
    assert rest.json().get("next_cursor") is None
    assert len(rest.json()["incoming"]["claims"]) == 1

    # The SDK reads every page, pinned to the first page's coordinate.
    whole = pb.get(target, detail="incoming").value
    assert isinstance(whole, GetIncoming)
    assert sorted(row.subject for row in whole.claims) == [WI1, f"{KIND}/wi-3"]
    assert {row.predicate for row in whole.claims} == {f"{KIND}.governs"}


def test_cx_add_adds_one_value_beside_the_others_like_set(pb: Cruxible) -> None:
    first = pb.add(WI1, "governs", f"{KIND}/wi-2", because="Linked.")
    assert first.status == "accepted", first
    assert [item.op for item in first.changes] == ["add"]
    second = pb.add(WI1, "governs", f"{KIND}/wi-3", because="Linked too.")
    assert second.status == "accepted"
    again = pb.add(WI1, "governs", f"{KIND}/wi-2", because="Linked.")
    assert again.changes[0].already_live, again
    with pytest.raises(WriteRefusalError) as caught:
        pb.add(WI1, "governs", f"{KIND}/wi-2", because="x", expect_absent=True)
    assert caught.value.error_code == "cruxible.write.value_already_present"


# -- based_on a Claim the same World write makes -------------------------------------


def _based_on_pins(instance_id: str, claim: str | None) -> dict[str, str]:
    from cruxible_client.contracts.claim_handles import short_claim_id
    from cruxible_client.contracts.claims import (
        BASED_ON_CLAIM_PIN_ROLE,
        claim_path,
        parse_claim,
    )
    from cruxible_core.service.claims.claim_refs import resolve_claim_ref

    assert claim is not None
    instance = get_playbill_manager().get(instance_id)
    coord = instance.accepted_coordinate()
    full = resolve_claim_ref(instance, coord, claim, require_live=False).claim_id
    path = claim_path(full)
    content = instance.blob_at(coord.git_oid, path)
    assert content is not None
    return {
        short_claim_id(pin.target.name): pin.artifact_digest
        for pin in parse_claim(content, path=path).pins
        if pin.role == BASED_ON_CLAIM_PIN_ROLE
    }


def _digest(instance_id: str, claim: str | None) -> str:
    from cruxible_client.contracts.claims import claim_artifact_digest, claim_path, parse_claim
    from cruxible_core.service.claims.claim_refs import resolve_claim_ref

    assert claim is not None
    instance = get_playbill_manager().get(instance_id)
    coord = instance.accepted_coordinate()
    full = resolve_claim_ref(instance, coord, claim, require_live=False).claim_id
    path = claim_path(full)
    content = instance.blob_at(coord.git_oid, path)
    assert content is not None
    return claim_artifact_digest(parse_claim(content, path=path)).tagged


def _field_claim(outcome: WriteOutcome, field: str) -> str | None:
    (claim,) = [item.claim for item in outcome.changes if item.field == field]
    return None if claim is None else claim.removeprefix("Claim:")


def test_same_batch_based_on_pins_sibling_claim_revision_preview_and_self_refusal(
    pb: Cruxible, playbill_http: tuple[TestClient, str, Path]
) -> None:
    _client, instance_id, _key = playbill_http
    first = pb.set(WI1, "status", "ready", because="Checked.")
    status = _field_claim(first, "status")
    assert status is not None

    outcome = (
        pb.changes(because="Judged from the new status.")
        .set(WI1, "status", "done")
        .set(f"{KIND}/wi-2", "title", "Follows", based_on=[f"{WI1}#{KIND}.status"])
        .write()
    )
    assert outcome.status == "accepted", outcome
    assert _field_claim(outcome, "status") == status
    assert _based_on_pins(instance_id, _field_claim(outcome, "title")) == {
        status: _digest(instance_id, status)
    }

    preview = (
        pb.changes(because="Preview based_on.")
        .set(f"{KIND}/wi-2", "status", "ready")
        .set(f"{KIND}/wi-3", "title", "Ready", based_on=[f"{KIND}/wi-2#status"])
        .write(dry_run=True)
    )
    assert preview.status == "would_accept", preview
    (planned,) = [item for item in preview.changes if item.field == "title"]
    assert planned.based_on == (_field_claim(preview, "status"),)

    proposed = (
        pb.changes(because="Propose based_on.")
        .set(f"{KIND}/wi-2", "status", "ready")
        .set(f"{KIND}/wi-3", "title", "Ready", based_on=[f"{KIND}/wi-2#status"])
        .write(accept="never")
    )
    assert proposed.status == "awaiting_approval" and proposed.proposal is not None, proposed
    receipt = pb.proposal(proposed.proposal.proposal_id).activate()
    assert receipt.status == "accepted"

    with pytest.raises(WriteRefusalError) as caught:
        pb.set(WI1, "status", "blocked", based_on=[f"{WI1}#status"], because="Rests on itself.")
    assert caught.value.error_code == "cruxible.authoring.based_on_self"
