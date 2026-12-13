"""Proposal and policy lists answer bounded pages with cursors."""

from __future__ import annotations

from pathlib import Path

import pytest

from cruxible_client import contracts
from cruxible_core.service.claims.policies import service_playbill_policies_in_force
from cruxible_core.service.list_pages import (
    ListCursorMismatch,
    ListCursorStale,
)
from cruxible_core.service.proposals.proposals import (
    service_list_playbill_proposals,
    service_withdraw_playbill_proposal,
)
from tests.core_support._claim_authoring_support import service_propose_playbill_claim
from tests.core_support._knowledge_loop_support import TIMESTAMP, activate, authoring, seed_claims


def _subjects(instance, *subject_ids: str) -> None:  # type: ignore[no-untyped-def]
    """Accept the work items the proposals below talk about, before any is proposed.

    A Claim never creates its Subject, so each lands first; proposing against a
    head that then moves would make the earlier proposals stale.
    """

    from tests.core_support._claim_authoring_support import create_subjects
    from tests.core_support._knowledge_loop_support import subject_shell

    create_subjects(
        instance, tuple(subject_shell(item) for item in subject_ids), timestamp=TIMESTAMP
    )


def _propose(instance, name: str, subject_id: str):  # type: ignore[no-untyped-def]
    return service_propose_playbill_claim(
        instance,
        authoring=authoring(subject_id, "ready", with_claim_type=False),
        actor_id="owner",
        proposal_name=name,
        timestamp=TIMESTAMP,
    )


def test_proposal_pages_walk_the_whole_list_at_one_pinned_coordinate(tmp_path: Path) -> None:
    instance, owner = seed_claims(tmp_path)
    _subjects(instance, "wi-50", "wi-51")
    _propose(instance, "page-a", "wi-50")
    later = _propose(instance, "page-b", "wi-51")
    whole = service_list_playbill_proposals(instance)
    assert len(whole.entries) >= 3
    assert whole.truncated is False and whole.next_cursor is None

    first = service_list_playbill_proposals(instance, limit=1)
    assert first.truncated is True and first.next_cursor is not None
    # Accepted state moves between pages; the cursor keeps reading its own coordinate.
    activate(instance, owner, later)
    walked = list(first.entries)
    cursor = first.next_cursor
    while cursor is not None:
        page = service_list_playbill_proposals(instance, limit=1, cursor=cursor)
        assert page.coordinate == first.coordinate
        walked.extend(page.entries)
        cursor = page.next_cursor
    assert walked == list(whole.entries)


def test_a_proposal_cursor_is_bound_to_its_selection(tmp_path: Path) -> None:
    instance, _owner = seed_claims(tmp_path)
    _propose(instance, "page-a", "wi-50")
    first = service_list_playbill_proposals(instance, limit=1)
    assert first.next_cursor is not None

    with pytest.raises(ListCursorMismatch, match="different selection"):
        service_list_playbill_proposals(instance, status="open", limit=1, cursor=first.next_cursor)
    with pytest.raises(ListCursorMismatch, match="not a list cursor"):
        service_list_playbill_proposals(instance, limit=1, cursor="not-a-cursor")


def test_withdrawing_an_unseen_proposal_between_pages_makes_the_cursor_stale(
    tmp_path: Path,
) -> None:
    instance, _owner = seed_claims(tmp_path)
    _subjects(instance, "wi-50", "wi-51")
    _propose(instance, "open-a", "wi-50")
    _propose(instance, "open-b", "wi-51")
    first = service_list_playbill_proposals(instance, status="open", limit=1)
    assert first.next_cursor is not None
    seen = {entry.proposal_id for entry in first.entries}
    unseen = next(
        entry.proposal_id
        for entry in service_list_playbill_proposals(instance, status="open").entries
        if entry.proposal_id not in seen
    )

    service_withdraw_playbill_proposal(
        instance,
        proposal_id=unseen,
        actor_id="owner",
        reason="superseded",
        withdrawn_at=TIMESTAMP,
    )

    with pytest.raises(ListCursorStale, match="listing changed") as caught:
        service_list_playbill_proposals(instance, status="open", limit=1, cursor=first.next_cursor)
    assert caught.value.error_code == "cruxible.list.cursor_stale"


def test_policy_pages_walk_the_whole_inventory(tmp_path: Path) -> None:
    instance, _owner = seed_claims(tmp_path)
    whole = service_playbill_policies_in_force(instance)
    assert len(whole.policies) >= 3
    assert whole.truncated is False

    first = service_playbill_policies_in_force(instance, limit=2)
    walked = list(first.policies)
    cursor = first.next_cursor
    assert first.truncated is True and cursor is not None
    while cursor is not None:
        page = service_playbill_policies_in_force(instance, limit=2, cursor=cursor)
        walked.extend(page.policies)
        cursor = page.next_cursor
    assert walked == list(whole.policies)

    other = contracts.AcceptedCoordinate(
        git_oid="1" * 64,
        semantic_root="sha256:" + "2" * 64,
        generation_root="sha256:" + "3" * 64,
        compiler_digest="sha256:" + "4" * 64,
    )
    with pytest.raises(ListCursorMismatch, match="different coordinate"):
        service_playbill_policies_in_force(instance, at=other, cursor=first.next_cursor)
    with pytest.raises(ListCursorMismatch, match="policies-in-force"):
        service_list_playbill_proposals(instance, cursor=first.next_cursor)
