"""End-to-end Subject Ref[K] and canonical Subject handle round-trip tests."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import ClassVar, Literal

import pytest
from fastapi.testclient import TestClient

from cruxible_client import Cruxible, Field, Ref, Subject
from cruxible_client.authoring.sdk_types import SubjectRef
from cruxible_client.contracts.authoring.inputs import (
    ChangeSetInput,
    ClaimTypeInput,
    SubjectKindInput,
    lower_authoring_input,
)
from cruxible_client.transport.http import CruxibleClient
from cruxible_core.authoring.coordinator import AuthoringIntentCoordinator
from cruxible_core.proposals.proposals import AuthenticatedActor
from cruxible_core.runtime.instance import PlaybillInstance
from cruxible_core.runtime.playbill_manager import get_playbill_manager
from cruxible_core.service.authoring.documents import service_activate_playbill_proposal
from tests.core_support._identity_support import identity_claim_type
from tests.core_support._write_support import KIND, seed_write_vocabulary

LINK_KIND = "dev.link"


class WorkItem(Subject):
    kind: ClassVar[str] = KIND
    slug: str = Field(key=True)
    title: str | None = None
    status: Literal["ready", "blocked", "done"] | None = None
    governs: list[Ref[WorkItem]] = []


def _accept_link_kind(instance: PlaybillInstance, *, actor_id: str) -> None:
    from tests.test_service.test_subject_identity import _field

    payload = lower_authoring_input(
        ChangeSetInput(
            kind="change_set",
            members=(
                ClaimTypeInput(
                    kind="claim_type",
                    claim_type=identity_claim_type(
                        "left",
                        predicate=f"{LINK_KIND}.left",
                        value_type=(KIND,),
                        canonical_form=None,
                        subject_kinds=(LINK_KIND,),
                    ),
                ),
                ClaimTypeInput(
                    kind="claim_type",
                    claim_type=identity_claim_type(
                        "right",
                        predicate=f"{LINK_KIND}.right",
                        value_type=(KIND,),
                        canonical_form=None,
                        subject_kinds=(LINK_KIND,),
                    ),
                ),
                ClaimTypeInput(
                    kind="claim_type",
                    claim_type=_field(LINK_KIND, "summary"),
                ),
                SubjectKindInput(
                    kind="subject_kind",
                    name=LINK_KIND,
                    keys=(f"{LINK_KIND}.left", f"{LINK_KIND}.right"),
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


def _sdk(client: TestClient, instance_id: str, workspace: Path) -> Cruxible:
    transport = CruxibleClient(base_url="http://testserver")
    transport._client._client = client  # type: ignore[attr-defined]  # noqa: SLF001
    workspace.mkdir(parents=True, exist_ok=True)
    return Cruxible._from_client(  # noqa: SLF001
        transport,
        instance_id=instance_id,
        workspace=workspace,
        clock=lambda: datetime(2026, 9, 29, 12, tzinfo=UTC),
    )


@pytest.fixture
def sdk_pair(
    playbill_http: tuple[TestClient, str, Path], tmp_path: Path
) -> tuple[Cruxible, TestClient, str, Path]:
    client, instance_id, _key = playbill_http
    actor = client.get(f"/api/v1/{instance_id}/whoami").json()["actor_id"]
    instance = get_playbill_manager().get(instance_id)
    seed_write_vocabulary(instance, actor_id=actor)
    _accept_link_kind(instance, actor_id=actor)
    cx = _sdk(client, instance_id, tmp_path / "workspace")
    return cx, client, instance_id, tmp_path


def test_tx_round_trip_bare_refs_composite_key_and_note(
    sdk_pair: tuple[Cruxible, TestClient, str, Path],
) -> None:
    cx, _client, _instance_id, _tmp = sdk_pair
    notes = cx._workspace_root / "notes.md"  # noqa: SLF001
    notes.write_text("# Notes\n\n## Log\n\nInitial log.\n", encoding="utf-8")

    p_ref: Ref[WorkItem] = Ref(KIND, "wi-1")
    c_ref: Ref[WorkItem] = Ref(KIND, "wi-2")

    with cx.tx(because="Preview edit roundtrip.", dry_run=True) as preview_tx:
        preview_tx.update(WorkItem, "wi-1", status="ready")
        preview_tx.update(WorkItem, "wi-2", status="blocked", governs=[p_ref])
        preview_tx.note(
            "notes.md",
            under=("Notes", "Log"),
            heading="Roundtrip Link",
            text="Linked parent and child via tx.",
            about=[p_ref, c_ref],
        )
    assert preview_tx.receipt is not None and preview_tx.receipt.status == "would_accept"

    with cx.tx(because="Apply edit roundtrip atomically.") as tx:
        tx.update(WorkItem, "wi-1", status="ready", title="One")
        tx.update(WorkItem, "wi-2", status="blocked", title="Two", governs=[p_ref])
        tx.note(
            "notes.md",
            under=("Notes", "Log"),
            heading="Roundtrip Link",
            text="Linked parent and child via tx.",
            about=[p_ref, c_ref],
        )
    assert tx.receipt is not None and tx.receipt.status == "accepted"

    # Plain typed reads return bare canonical Ref[WorkItem], never subjects/...json!
    parent = cx.get(WorkItem, "wi-1")
    child = cx.get(WorkItem, "wi-2")
    assert parent.status == "ready"
    assert child.status == "blocked"
    assert child.governs == [Ref(KIND, "wi-1")]
    assert str(child.governs[0]) == f"{KIND}/wi-1"
    assert not str(child.governs[0]).startswith("subjects/")

    # Backlinks land on both subjects.
    for addr in (str(p_ref), str(c_ref)):
        backlinks = cx.backlinks(addr)
        assert any("Roundtrip Link" in str(item) for item in backlinks.links)

    # Canonical SubjectRef normalization & pinned coordinate safety.
    raw_path = f"subjects/{KIND}/wi-1.json"
    old_coord = cx.coordinate
    ref_from_path = SubjectRef(raw_path, old_coord)
    assert ref_from_path.address == f"{KIND}/wi-1"
    assert cx.get(ref_from_path).ref == ref_from_path

    # Round-trip raw path into write and filter queries cleanly.
    cx.add(f"{KIND}/wi-3", "governs", raw_path, because="Roundtrip path value.")
    assert cx.get(WorkItem, "wi-3").governs == [Ref(KIND, "wi-1")]
    rows = cx.query(KIND, where=[{"field": "governs", "eq": raw_path}], select=["title"]).rows
    assert {r["subject"] for r in rows} == {f"{KIND}/wi-2", f"{KIND}/wi-3"}

    # Pinned session refuses foreign SubjectRef with clear pinned-session repair.
    new_ref = SubjectRef(f"{KIND}/wi-1", cx.coordinate)
    with pytest.raises(
        ValueError,
        match=rf"pinned to {old_coord.git_oid}.*{cx.coordinate.git_oid}.*cx\.at\(",
    ):
        cx.at(old_coord).get(new_ref)
