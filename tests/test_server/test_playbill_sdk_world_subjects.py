"""Live/retired subject queries, identity rules, suggestions, and paged history over HTTP."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import ClassVar

import pytest
from fastapi.testclient import TestClient

from cruxible_client import Cruxible, Field, Subject
from cruxible_client.contracts.artifacts import ArtifactLifecycle
from cruxible_client.contracts.compact_query import QueryRequest
from cruxible_client.contracts.errors import ReadRefusalError, WriteRefusalError
from cruxible_client.contracts.get_reads import GetBatchRequest, GetRequest, GetSubjectHistory
from cruxible_client.contracts.subjects import (
    parse_subject,
    render_subject,
    subject_digest,
    subject_path,
)
from cruxible_client.transport.http import CruxibleClient
from cruxible_core.proposals.proposals import AuthenticatedActor, ProposalAdmissionRequest
from cruxible_core.runtime.instance import PlaybillInstance
from cruxible_core.runtime.playbill_manager import get_playbill_manager
from cruxible_core.service.authoring.documents import service_activate_playbill_proposal
from cruxible_core.service.discovery import compact_query as compact_module
from cruxible_core.service.discovery import get as get_module
from tests.core_support._write_support import KIND, seed_write_vocabulary

DECISION, TICKET, NOTE, PAIR = "dev.decision", "dev.ticket", "dev.note", "dev.pair"


class WorkItem(Subject):
    kind: ClassVar[str] = KIND
    slug: str = Field(key=True)
    title: str | None = None
    status: str | None = None


def _retire_subject(instance: PlaybillInstance, subject_id: str, *, actor_id: str) -> None:
    path = subject_path(KIND, subject_id)
    base = instance.accepted_coordinate()
    tree = instance.tree_at(base.git_oid)
    shell = parse_subject(tree[path], path=path)
    tree[path] = render_subject(
        shell.model_copy(
            update={
                "lifecycle": ArtifactLifecycle(
                    state="retired", predecessor_digest=subject_digest(shell).tagged
                )
            }
        )
    )
    proposed = instance.proposal_service().submit(
        actor=AuthenticatedActor(actor_id=actor_id),
        request=ProposalAdmissionRequest(
            target_ref=f"refs/proposals/{actor_id}/retire-{subject_id}",
            proposed_base_oid=base.git_oid,
        ),
        candidate_tree=tree,
        timestamp="2026-09-29T11:59:30.000000Z",
    )
    assert proposed.candidate is not None, proposed.evaluation
    receipt = service_activate_playbill_proposal(
        instance, proposal_id=proposed.admission.proposal_id, activated_by=actor_id
    )
    assert receipt.status == "accepted"


@pytest.fixture
def pb(playbill_http: tuple[TestClient, str, Path], tmp_path: Path) -> Cruxible:
    """wi-1, wi-2 and wi-3 accepted, then wi-3 retired."""
    client, instance_id, _key = playbill_http
    actor = client.get(f"/api/v1/{instance_id}/whoami").json()["actor_id"]
    instance = get_playbill_manager().get(instance_id)
    seed_write_vocabulary(instance, actor_id=actor)
    _retire_subject(instance, "wi-3", actor_id=actor)
    transport = CruxibleClient(base_url="http://testserver")
    transport._client._client = client  # type: ignore[attr-defined]  # noqa: SLF001
    workspace = tmp_path / "sdk-workspace"
    workspace.mkdir()
    return Cruxible._from_client(  # noqa: SLF001
        transport,
        instance_id=instance_id,
        workspace=workspace,
        clock=lambda: datetime(2026, 9, 29, 12, tzinfo=UTC),
    )


def _query(pb: Cruxible, **fields: object) -> object:
    return pb._client.query(  # noqa: SLF001
        pb._instance_id,  # noqa: SLF001
        request=QueryRequest.model_validate(fields),
    )


def _accept_identity_kinds(instance: PlaybillInstance, *, actor_id: str) -> None:
    from cruxible_client.contracts.authoring.inputs import (
        ChangeSetInput,
        ClaimTypeInput,
        SubjectKindInput,
        lower_authoring_input,
    )
    from cruxible_core.authoring.coordinator import AuthoringIntentCoordinator
    from tests.test_service.test_subject_identity import _field, _key

    payload = lower_authoring_input(
        ChangeSetInput(
            kind="change_set",
            members=(
                ClaimTypeInput(kind="claim_type", claim_type=_key(DECISION, "slug")),
                ClaimTypeInput(kind="claim_type", claim_type=_field(DECISION, "title")),
                SubjectKindInput(
                    kind="subject_kind",
                    name=DECISION,
                    keys=(f"{DECISION}.slug",),
                    uniqueness="unique",
                ),
                ClaimTypeInput(kind="claim_type", claim_type=_field(TICKET, "title")),
                SubjectKindInput(kind="subject_kind", name=TICKET, minted=True),
                ClaimTypeInput(kind="claim_type", claim_type=_key(NOTE, "title")),
                SubjectKindInput(
                    kind="subject_kind", name=NOTE, keys=(f"{NOTE}.title",), uniqueness="hint"
                ),
                ClaimTypeInput(kind="claim_type", claim_type=_key(PAIR, "left")),
                ClaimTypeInput(kind="claim_type", claim_type=_key(PAIR, "right")),
                SubjectKindInput(
                    kind="subject_kind",
                    name=PAIR,
                    keys=(f"{PAIR}.left", f"{PAIR}.right"),
                    uniqueness="unique",
                ),
            ),
        )
    )
    actor = AuthenticatedActor(actor_id=actor_id)
    submitted = AuthoringIntentCoordinator.for_instance(instance).compile_and_submit(
        actor=actor, payload=payload, canonical_timestamp="2026-09-29T11:59:40.000000Z"
    )
    assert submitted.status.proposal_id is not None, submitted.intent.last_preflight
    receipt = service_activate_playbill_proposal(
        instance, proposal_id=submitted.status.proposal_id, activated_by=actor_id
    )
    assert receipt.status == "accepted", receipt


@pytest.fixture
def typed(playbill_http: tuple[TestClient, str, Path], tmp_path: Path) -> Cruxible:
    client, instance_id, _key = playbill_http
    actor = client.get(f"/api/v1/{instance_id}/whoami").json()["actor_id"]
    instance = get_playbill_manager().get(instance_id)
    seed_write_vocabulary(instance, actor_id=actor)
    _accept_identity_kinds(instance, actor_id=actor)
    transport = CruxibleClient(base_url="http://testserver")
    transport._client._client = client  # type: ignore[attr-defined]  # noqa: SLF001
    workspace = tmp_path / "sdk-workspace"
    workspace.mkdir()
    return Cruxible._from_client(  # noqa: SLF001
        transport,
        instance_id=instance_id,
        workspace=workspace,
        clock=lambda: datetime(2026, 9, 29, 12, tzinfo=UTC),
    )


def test_list_excludes_retired_subjects_and_query_marks_retired_on_request(pb: Cruxible) -> None:
    items = pb.list(WorkItem)
    assert [item.id for item in items] == ["wi-1", "wi-2"]

    live = _query(pb, kind=KIND, select=["subject_id"])
    assert [row["subject_id"] for row in live.rows] == ["wi-1", "wi-2"]  # type: ignore[attr-defined]
    assert all("lifecycle" not in row for row in live.rows)  # type: ignore[attr-defined]

    every = _query(pb, kind=KIND, select=["subject_id"], status=["live", "retired"])
    assert [(row["subject_id"], row["lifecycle"]) for row in every.rows] == [  # type: ignore[attr-defined]
        ("wi-1", "live"),
        ("wi-2", "live"),
        ("wi-3", "retired"),
    ]


def test_a_retired_subject_takes_no_place_under_the_ceiling(
    pb: Cruxible,
    playbill_http: tuple[TestClient, str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, instance_id, _key = playbill_http
    actor = client.get(f"/api/v1/{instance_id}/whoami").json()["actor_id"]
    _retire_subject(get_playbill_manager().get(instance_id), "wi-1", actor_id=actor)
    monkeypatch.setattr(compact_module, "COMPACT_QUERY_MAX_RESULTS", 1)

    first = _query(pb, kind=KIND, select=["subject_id"])
    assert [row["subject_id"] for row in first.rows] == ["wi-2"]  # type: ignore[attr-defined]
    assert first.capped == ()  # type: ignore[attr-defined]


def test_one_tx_creates_typed_keyed_and_minted_subjects_and_updates_existing(
    typed: Cruxible,
) -> None:
    with typed.tx(because="Create decision, ticket, note, and update wi-1.") as tx:
        dec = tx.put_raw(DECISION, "d-01", title="Adopt schema.py")
        tkt = tx.put_raw(TICKET, title="Migrate scripts")
        note = tx.put_raw(NOTE, "Intake note")
        tx.update(WorkItem, "wi-1", status="ready")
    assert tx.receipt is not None and tx.receipt.status == "accepted"
    assert str(dec) == f"{DECISION}/d-01"
    assert str(tkt).startswith(f"{TICKET}/")
    assert str(note) == f"{NOTE}/intake-note"
    assert typed.get(WorkItem, "wi-1").status == "ready"


def test_key_starting_with_digit_gets_x_prefixed_id(typed: Cruxible) -> None:
    with typed.tx(because="Numeric slug.") as tx:
        tx.put_raw(DECISION, "123-abc")
    assert tx.receipt is not None and tx.receipt.status == "accepted"
    assert tx.receipt.outcome is not None
    assert tx.receipt.outcome.changes[0].subject == f"{DECISION}/x123-abc"


@pytest.mark.parametrize("reader", ["sdk", "low_level", "batch"])
def test_ordinary_sdk_get_keeps_nearest_subject_suggestions(typed: Cruxible, reader: str) -> None:
    with pytest.raises(ReadRefusalError) as missing:
        ref = f"Subject:{KIND}/wi-4"
        if reader == "sdk":
            typed.get(ref)
        elif reader == "low_level":
            typed._client.get(typed._instance_id, request=GetRequest(ref=ref))  # noqa: SLF001
        else:
            typed._client.get_batch(  # noqa: SLF001
                typed._instance_id,
                request=GetBatchRequest(refs=(ref,)),  # noqa: SLF001
            )
    assert missing.value.error_code == "cruxible.get.ref_not_found"
    assert f"{KIND}/wi-1" in missing.value.candidates
    assert missing.value.repair is not None
    assert missing.value.repair.operation == "cruxible.get"


def test_a_hint_key_two_subjects_hold_is_ambiguous_to_create_or_resolve(typed: Cruxible) -> None:
    from cruxible_client.contracts.write import CreateChange, WriteRequest

    with typed.tx(because="One.") as first_tx:
        first_tx.put_raw(NOTE, "Same")
    assert first_tx.receipt is not None and first_tx.receipt.status == "accepted"
    second = typed._write(  # noqa: SLF001
        WriteRequest(
            because="Another thing, same name.",
            changes=(CreateChange(label="c1", subject_kind=NOTE, key="same", create_new=True),),
        )
    )
    assert second.status == "accepted"
    assert second.changes[0].subject is not None and second.changes[0].subject != f"{NOTE}/same"
    with pytest.raises(WriteRefusalError) as refused:
        with typed.tx(because="Which one?") as amb_tx:
            amb_tx.put_raw(NOTE, "SAME")
    assert refused.value.error_code == "cruxible.subject.key_ambiguous"

    with pytest.raises(ReadRefusalError) as ambiguous:
        typed.get(f"{NOTE}/SAME")
    assert ambiguous.value.error_code == "cruxible.get.ref_ambiguous"


def test_the_sdk_reads_a_subject_s_whole_field_history_across_pages(
    pb: Cruxible, monkeypatch: pytest.MonkeyPatch
) -> None:
    for value, because in (("ready", "Started."), ("blocked", "Waiting."), ("done", "Shipped.")):
        pb.set(f"{KIND}/wi-1", "status", value, because=because)
    monkeypatch.setattr(get_module, "GET_HISTORY_DEFAULT_LIMIT", 2)

    history = pb.get(f"{KIND}/wi-1", detail="history", field="status").value
    assert isinstance(history, GetSubjectHistory)
    assert [(event.change, event.value) for event in history.events] == [
        ("changed", "done"),
        ("changed", "blocked"),
        ("stated", "ready"),
    ]
    assert [event.reason.text for event in history.events] == [  # type: ignore[union-attr]
        "Shipped.",
        "Waiting.",
        "Started.",
    ]
    assert history.events[0].before == "blocked"  # type: ignore[union-attr]
