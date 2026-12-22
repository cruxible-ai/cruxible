"""Narrowed ``next`` for one Subject or Claim: parity, surfaces, coherence, and refusals."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient

from cruxible_client.authoring.sdk import Cruxible
from cruxible_client.authoring.workspace import observe_next_workspace_with_coverage
from cruxible_client.authoring.write_evidence import observe_evidence
from cruxible_client.contracts import AcceptedCoordinate
from cruxible_client.contracts.captures import foreign_source_capture_contract
from cruxible_client.contracts.claim_types import ClaimEvidenceFreshness, ClaimFreshnessDuration
from cruxible_client.contracts.errors import ReadRefusalError
from cruxible_client.contracts.policies import (
    ClaimEvidenceAdmissionPolicy,
    ClaimEvidenceAdmissionRule,
)
from cruxible_client.contracts.write import FileEvidence, WriteRequest
from cruxible_client.transport.http import CruxibleClient
from cruxible_core.cli.main import cli
from cruxible_core.consumers.next import facts as next_facts
from cruxible_core.coverage.contracts import CoverageAccessProfile
from cruxible_core.mcp import handlers
from cruxible_core.service.authoring.write_verbs import service_playbill_write
from cruxible_core.service.discovery.next import (
    NextCursorMismatch,
    NextRequest,
    NextWorkspaceObservation,
    PlaybillNextItemV1,
    service_playbill_next,
)
from cruxible_core.service.evidence.claim_attestations import service_append_claim_attestation
from tests.core_support._support import initialize_local
from tests.core_support._write_support import KIND, SELF_SOURCE, caller, seed_write_vocabulary
from tests.support.claim_types import claim_type as build_claim_type
from tests.test_claims.test_claim_attestation_service import _request as _attestation

_ACCESS = CoverageAccessProfile(
    profile_id="test-next-ref",
    permitted_access_classes=("instance", "public"),
)
_WI1_CHANGED_CONTRACT = foreign_source_capture_contract("ws.wi1_changed")
_WI1_GONE_CONTRACT = foreign_source_capture_contract("ws.wi1_gone")
_WI2_OTHER_CONTRACT = foreign_source_capture_contract("ws.wi2_other")


def _files_catalog(workspace: Path, entries: tuple[tuple[str, str], ...]) -> None:
    (workspace / ".cruxible").mkdir(parents=True, exist_ok=True)
    lines = ["tag: playbill-source-catalog-v1", "catalog_kind: portable", "entries:"]
    for name, locator in entries:
        lines.extend([f"  - name: {name}", f"    locator: {locator}"])
    (workspace / ".cruxible" / "files.yaml").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _file_ev(workspace: Path, filename: str, anchor: str) -> dict[str, Any]:
    obs = observe_evidence(FileEvidence(file=f"{filename}#{anchor}"), workspace=workspace)
    assert obs is not None
    return obs.model_dump(mode="json")


def _build_rich_world(tmp_path: Path) -> dict[str, Any]:
    """Build a world exercising multiple next causes across two Subjects and multiple files."""
    instance, owner = initialize_local(tmp_path)
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)

    def _rule(*contracts: str) -> ClaimEvidenceAdmissionRule:
        return ClaimEvidenceAdmissionRule(
            rule_id="source",
            claim_roles=("observation",),
            capture_contracts=contracts,
            admission="direct",
            subject_binding="exact_claim_subject",
        )

    ws_contracts = (
        _WI1_CHANGED_CONTRACT.identity.name,
        _WI1_GONE_CONTRACT.identity.name,
        _WI2_OTHER_CONTRACT.identity.name,
    )
    claim_types = (
        build_claim_type(
            predicate=f"{KIND}.status",
            allowed_subject_kinds=(KIND,),
            value_type={"enum": ["ready", "blocked", "done"], "type": "string"},
            cardinality="one",
            permitted_roles=("observation",),
            evidence_admission_policy=ClaimEvidenceAdmissionPolicy(
                rules=(_rule(SELF_SOURCE.identity.name),)
            ),
        ),
        build_claim_type(
            predicate=f"{KIND}.uncovered_field",
            allowed_subject_kinds=(KIND,),
            value_type={"type": "string"},
            cardinality="one",
            permitted_roles=("observation",),
            evidence_admission_policy=ClaimEvidenceAdmissionPolicy(rules=(_rule(*ws_contracts),)),
        ),
        build_claim_type(
            predicate=f"{KIND}.cited_field",
            allowed_subject_kinds=(KIND,),
            value_type={"type": "string"},
            cardinality="one",
            permitted_roles=("observation",),
            evidence_admission_policy=ClaimEvidenceAdmissionPolicy(rules=(_rule(*ws_contracts),)),
        ),
        build_claim_type(
            predicate=f"{KIND}.gone_field",
            allowed_subject_kinds=(KIND,),
            value_type={"type": "string"},
            cardinality="one",
            permitted_roles=("observation",),
            evidence_admission_policy=ClaimEvidenceAdmissionPolicy(rules=(_rule(*ws_contracts),)),
        ),
        build_claim_type(
            predicate=f"{KIND}.fresh_field",
            allowed_subject_kinds=(KIND,),
            value_type={"type": "string"},
            cardinality="one",
            permitted_roles=("observation",),
            evidence_admission_policy=ClaimEvidenceAdmissionPolicy(
                rules=(_rule(SELF_SOURCE.identity.name),)
            ),
            evidence_freshness=ClaimEvidenceFreshness(
                stale_after=ClaimFreshnessDuration(microseconds=60 * 1_000_000)
            ),
        ),
        build_claim_type(
            predicate=f"{KIND}.derived_field",
            allowed_subject_kinds=(KIND,),
            value_type={"type": "string"},
            cardinality="one",
            permitted_roles=("observation",),
            evidence_admission_policy=ClaimEvidenceAdmissionPolicy(
                rules=(_rule(SELF_SOURCE.identity.name),)
            ),
        ),
        build_claim_type(
            predicate=f"{KIND}.door_field",
            allowed_subject_kinds=(KIND,),
            value_type={"type": "string"},
            cardinality="one",
            permitted_roles=("observation",),
            evidence_admission_policy=ClaimEvidenceAdmissionPolicy(rules=(_rule(*ws_contracts),)),
        ),
    )
    seed_write_vocabulary(
        instance,
        claim_types=claim_types,
        capture_contracts=(_WI1_CHANGED_CONTRACT, _WI1_GONE_CONTRACT, _WI2_OTHER_CONTRACT),
    )
    _files_catalog(
        workspace,
        (
            ("ws.wi1_changed", "wi1_changed.md"),
            ("ws.wi1_gone", "wi1_gone.md"),
            ("ws.wi2_other", "wi2_other.md"),
        ),
    )
    (workspace / "wi1_changed.md").write_text("# Doc\nalpha-anchor\n", encoding="utf-8")
    (workspace / "wi1_gone.md").write_text("# Gone\ngone-anchor\n", encoding="utf-8")
    (workspace / "wi2_other.md").write_text("# Other\nother-anchor\n", encoding="utf-8")

    # Seed upstream Claim on wi-2, and multiple Claims on wi-1 + wi-2.
    first_write = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Seed upstream and initial claims.",
                "full_ids": True,
                "changes": [
                    {
                        "op": "set",
                        "subject": f"{KIND}/wi-2",
                        "field": "status",
                        "value": "ready",
                    },
                    {
                        "op": "set",
                        "subject": f"{KIND}/wi-2",
                        "field": "cited_field",
                        "value": "v2",
                        "evidence": _file_ev(workspace, "wi2_other.md", "other-anchor"),
                    },
                    {
                        "op": "set",
                        "subject": f"{KIND}/wi-2",
                        "field": "uncovered_field",
                        "value": "unbacked-2",
                    },
                    {
                        "op": "set",
                        "subject": f"{KIND}/wi-1",
                        "field": "status",
                        "value": "ready",
                    },
                    {
                        "op": "set",
                        "subject": f"{KIND}/wi-1",
                        "field": "uncovered_field",
                        "value": "unbacked-1",
                    },
                    {
                        "op": "set",
                        "subject": f"{KIND}/wi-1",
                        "field": "cited_field",
                        "value": "v1",
                        "evidence": _file_ev(workspace, "wi1_changed.md", "alpha-anchor"),
                    },
                    {
                        "op": "set",
                        "subject": f"{KIND}/wi-1",
                        "field": "gone_field",
                        "value": "g1",
                        "evidence": _file_ev(workspace, "wi1_gone.md", "gone-anchor"),
                    },
                    {
                        "op": "set",
                        "subject": f"{KIND}/wi-1",
                        "field": "fresh_field",
                        "value": "expires-soon",
                    },
                    {
                        "op": "set",
                        "subject": f"{KIND}/wi-1",
                        "field": "door_field",
                        "value": "door-val",
                        "evidence": _file_ev(workspace, "wi1_changed.md", "alpha-anchor"),
                    },
                ],
            }
        ),
        caller=caller(),
    )
    assert first_write.status == "accepted", first_write
    claims_map = {
        (change.subject, change.predicate): f"Claim:{change.claim}"
        for change in first_write.changes
        if change.claim
    }
    wi2_status = claims_map[(f"{KIND}/wi-2", f"{KIND}.status")]
    wi1_status_1 = claims_map[(f"{KIND}/wi-1", f"{KIND}.status")]

    # Add a dependent Claim on wi-1 based_on wi-2#status, and a conflicting Claim on wi-1#status.
    second_write = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Add based_on claim and contending status.",
                "full_ids": True,
                "changes": [
                    {
                        "op": "set",
                        "subject": f"{KIND}/wi-1",
                        "field": "derived_field",
                        "value": "depends-on-wi2",
                        "based_on": [wi2_status.removeprefix("Claim:")],
                    },
                    {
                        "op": "set",
                        "subject": f"{KIND}/wi-1",
                        "field": "status",
                        "value": "blocked",
                        "contend": True,
                    },
                ],
            }
        ),
        caller=caller(),
    )
    assert second_write.status == "accepted", second_write
    for change in second_write.changes:
        if change.claim and change.predicate == f"{KIND}.derived_field":
            claims_map[(f"{KIND}/wi-1", f"{KIND}.derived_field")] = f"Claim:{change.claim}"
        elif change.claim and change.predicate == f"{KIND}.status":
            wi1_status_2 = f"Claim:{change.claim}"

    # Revise upstream wi-2#status so wi-1#derived_field becomes claim_dependency_stale.
    third_write = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Revise upstream status to make dependent stale.",
                "full_ids": True,
                "changes": [
                    {
                        "op": "set",
                        "subject": f"{KIND}/wi-2",
                        "field": "status",
                        "value": "done",
                    }
                ],
            }
        ),
        caller=caller(),
    )
    assert third_write.status == "accepted", third_write

    # Add a contradicting door attestation on wi-1#door_field.
    wi1_door = claims_map[(f"{KIND}/wi-1", f"{KIND}.door_field")]
    now = datetime.now(UTC) + timedelta(minutes=2)
    service_append_claim_attestation(
        instance,
        request=_attestation(
            instance,
            owner,
            wi1_door.removeprefix("Claim:"),
            tmp_path,
            basis="examined_existing",
            stance="contradict",
            attested_at=now - timedelta(seconds=10),
        ),
        actor_id="owner",
        recorded_at=now - timedelta(seconds=10),
    )

    # Mutate workspace files: replace anchor in wi1_changed.md, remove wi1_gone.md, edit wi2.
    (workspace / "wi1_changed.md").write_text("# Doc\nbeta-replaced\n", encoding="utf-8")
    (workspace / "wi1_gone.md").unlink()
    (workspace / "wi2_other.md").write_text("# Other\nother-replaced\n", encoding="utf-8")

    # Catch up next worker so warm Layer 2 is populated.
    next_facts.catch_up(instance, now=now)

    return {
        "instance": instance,
        "owner": owner,
        "workspace": workspace,
        "now": now,
        "claims": claims_map,
        "wi1_status_1": wi1_status_1,
        "wi1_status_2": wi1_status_2,
    }


def _filter_full_queue_for_subject(
    items: tuple[PlaybillNextItemV1, ...],
    *,
    subject_identity: str,
    subject_path: str,
    subject_claims: set[str],
) -> tuple[PlaybillNextItemV1, ...]:
    return tuple(
        item
        for item in items
        if item.subject_identity in {subject_identity, subject_path}
        or item.subject_identity in subject_claims
        or any(rel in subject_claims for rel in item.related_identities)
    )


def _filter_full_queue_for_claim(
    items: tuple[PlaybillNextItemV1, ...], *, claim_identity: str
) -> tuple[PlaybillNextItemV1, ...]:
    return tuple(
        item
        for item in items
        if item.subject_identity == claim_identity or claim_identity in item.related_identities
    )


def test_narrowed_next_matches_filtered_full_queue_warm_and_cold(tmp_path: Path) -> None:
    """Parity over conflict, uncovered, stale evidence, dependency stale, door, and file drift."""
    world = _build_rich_world(tmp_path)
    instance = world["instance"]
    workspace = world["workspace"]
    now = world["now"]
    claims = world["claims"]

    from cruxible_core.runtime import playbill_api
    from cruxible_core.server.app import create_app
    from cruxible_core.server.routes import playbill as playbill_routes

    # Build a full-workspace observation via an in-process HTTP client.
    with (
        patch.object(
            playbill_api,
            "get_playbill_manager",
            return_value=type("M", (), {"get": lambda self, _id: instance})(),
        ),
        patch.object(playbill_routes, "resolve_server_instance_id", side_effect=lambda x: x),
    ):
        app = create_app()
        with TestClient(app) as http:
            client = CruxibleClient(base_url="http://testserver")
            client._client = http  # type: ignore[assignment]
            full_obs_dict, full_coord = observe_next_workspace_with_coverage(
                client,
                instance.descriptor.instance_id,
                workspace,
                access_profile=_ACCESS.model_dump(mode="json"),
            )
            wi1_obs_dict, wi1_coord = observe_next_workspace_with_coverage(
                client,
                instance.descriptor.instance_id,
                workspace,
                access_profile=_ACCESS.model_dump(mode="json"),
                ref=f"{KIND}/wi-1",
            )
            # Only wi-1's cited files were scoped (ws.wi2_other was NOT scanned).
            assert wi1_obs_dict["observed_source_ids"] == ["ws.wi1_changed", "ws.wi1_gone"]
            assert [item["source_id"] for item in wi1_obs_dict["source_observations"]] == [
                "ws.wi1_changed"
            ]

            derived_claim = claims[(f"{KIND}/wi-1", f"{KIND}.derived_field")]
            derived_obs_dict, derived_coord = observe_next_workspace_with_coverage(
                client,
                instance.descriptor.instance_id,
                workspace,
                access_profile=_ACCESS.model_dump(mode="json"),
                ref=derived_claim,
            )
            # derived_field cites no workspace files -> zero files scanned!
            assert derived_obs_dict["observed_source_ids"] == []
            assert derived_obs_dict["source_observations"] == []

    full_obs = NextWorkspaceObservation.model_validate(full_obs_dict)
    wi1_obs = NextWorkspaceObservation.model_validate(wi1_obs_dict)
    derived_obs = NextWorkspaceObservation.model_validate(derived_obs_dict)

    wi1_claims = {
        *(v for (subj, _pred), v in claims.items() if subj == f"{KIND}/wi-1"),
        world["wi1_status_1"],
        world["wi1_status_2"],
    }

    for mode in ("warm", "cold"):
        cm = (
            patch.object(next_facts, "served_claim_rows", return_value=None)
            if mode == "cold"
            else patch("builtins.id", wraps=id)
        )
        with cm:
            full = service_playbill_next(
                instance,
                request=NextRequest(
                    at=AcceptedCoordinate.model_validate(full_coord.model_dump(mode="json"))
                    if full_coord
                    else None,
                    evaluation_time=now,
                    access_profile=_ACCESS,
                    workspace_observation=full_obs,
                    full_ids=True,
                ),
            )
            wi1_narrow = service_playbill_next(
                instance,
                request=NextRequest(
                    ref=f"{KIND}/wi-1",
                    at=AcceptedCoordinate.model_validate(wi1_coord.model_dump(mode="json"))
                    if wi1_coord
                    else None,
                    evaluation_time=now,
                    access_profile=_ACCESS,
                    workspace_observation=wi1_obs,
                    full_ids=True,
                ),
            )
            assert wi1_narrow.ref == f"Subject:{KIND}/wi-1"
            expected_wi1 = _filter_full_queue_for_subject(
                full.items,
                subject_identity=f"Subject:{KIND}/wi-1",
                subject_path=f"subjects/{KIND}/wi-1.json",
                subject_claims=wi1_claims,
            )
            assert wi1_narrow.items == expected_wi1, (mode, wi1_narrow.items, expected_wi1)
            reasons = {item.reason for item in wi1_narrow.items}
            assert {
                "claim_conflicted",
                "claim_uncovered",
                "claim_stale_evidence",
                "claim_dependency_stale",
                "citation_drifted",
            }.issubset(reasons), (mode, reasons)

            # Check single-Claim parity for EVERY Claim on wi-1 (including contenders,
            # stale dependency, drifted file, gone file, uncovered, stale evidence).
            for claim_id in sorted(wi1_claims):
                obs_for_claim = derived_obs if claim_id == derived_claim else wi1_obs
                narrow_claim = service_playbill_next(
                    instance,
                    request=NextRequest(
                        ref=claim_id,
                        at=AcceptedCoordinate.model_validate(derived_coord.model_dump(mode="json"))
                        if derived_coord
                        else None,
                        evaluation_time=now,
                        access_profile=_ACCESS,
                        workspace_observation=obs_for_claim,
                        full_ids=True,
                    ),
                )
                assert narrow_claim.ref == claim_id
                expected_claim = _filter_full_queue_for_claim(full.items, claim_identity=claim_id)
                assert narrow_claim.items == expected_claim, (
                    mode,
                    claim_id,
                    narrow_claim.items,
                    expected_claim,
                )


def test_narrowed_next_includes_subject_level_undeclared_kind_row(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """A Subject whose kind is undeclared includes the subject_kind_undeclared row."""
    from cruxible_client.contracts.artifacts import ArtifactIdentity
    from cruxible_client.contracts.subjects import SubjectShell, render_subject, subject_path
    from cruxible_core.proposals import proposals as proposals_module
    from cruxible_core.proposals.proposals import AuthenticatedActor, ProposalAdmissionRequest
    from cruxible_core.service.authoring.documents import service_activate_playbill_proposal

    instance, _owner = initialize_local(tmp_path)
    monkeypatch.setattr(proposals_module, "candidate_identity_issues", lambda *_a, **_k: ())
    base = instance.accepted_coordinate()
    tree = instance.tree_at(base.git_oid)
    for sid in ("u-1", "u-2"):
        shell = SubjectShell(
            identity=ArtifactIdentity(kind="Subject", name=f"orphan.thing/{sid}"),
            subject_kind="orphan.thing",
            subject_id=sid,
        )
        tree[subject_path("orphan.thing", sid)] = render_subject(shell)
    raw = instance.proposal_service().submit(
        actor=AuthenticatedActor(actor_id="owner"),
        request=ProposalAdmissionRequest(
            target_ref="refs/proposals/owner/undeclared-kind",
            proposed_base_oid=base.git_oid,
        ),
        candidate_tree=tree,
        timestamp="2026-08-28T15:01:00.000000Z",
    )
    assert raw.candidate is not None, raw.evaluation.diagnostics
    service_activate_playbill_proposal(
        instance, proposal_id=raw.admission.proposal_id, activated_by="owner"
    )
    monkeypatch.undo()
    now = datetime.now(UTC)
    next_facts.catch_up(instance, now=now)

    full = service_playbill_next(
        instance,
        request=NextRequest(evaluation_time=now, access_profile=_ACCESS, full_ids=True),
    )
    first_narrow = service_playbill_next(
        instance,
        request=NextRequest(
            ref="orphan.thing/u-1", evaluation_time=now, access_profile=_ACCESS, full_ids=True
        ),
    )
    second_narrow = service_playbill_next(
        instance,
        request=NextRequest(
            ref="orphan.thing/u-2", evaluation_time=now, access_profile=_ACCESS, full_ids=True
        ),
    )
    assert [i.reason for i in first_narrow.items] == ["subject_kind_undeclared"]
    assert first_narrow.items == tuple(
        i for i in full.items if i.subject_identity == "Subject:orphan.thing/u-1"
    )
    assert second_narrow.items == ()


def test_narrowed_next_paging_delta_leases_holds_and_digest_coherence(tmp_path: Path) -> None:
    """Paging, since_result_digest, leases, unsure holds, and result_digest stay coherent."""
    world = _build_rich_world(tmp_path)
    instance = world["instance"]
    owner = world["owner"]
    now = world["now"]

    # 1. Distinct result_digest for distinct refs (even when empty / different subsets).
    wi1_full = service_playbill_next(
        instance,
        request=NextRequest(
            ref=f"{KIND}/wi-1", evaluation_time=now, access_profile=_ACCESS, full_ids=True
        ),
    )
    wi2_full = service_playbill_next(
        instance,
        request=NextRequest(
            ref=f"{KIND}/wi-2", evaluation_time=now, access_profile=_ACCESS, full_ids=True
        ),
    )
    wi3_empty = service_playbill_next(
        instance,
        request=NextRequest(
            ref=f"{KIND}/wi-3", evaluation_time=now, access_profile=_ACCESS, full_ids=True
        ),
    )
    assert wi1_full.result_digest != wi2_full.result_digest
    assert wi1_full.result_digest != wi3_empty.result_digest
    assert len(wi1_full.items) >= 3

    # 2. Paging + cursor mismatch across different ref / unscoped.
    page1 = service_playbill_next(
        instance,
        request=NextRequest(
            ref=f"{KIND}/wi-1",
            evaluation_time=now,
            access_profile=_ACCESS,
            limit=1,
            full_ids=True,
        ),
    )
    assert len(page1.items) == 1
    assert page1.total_items == len(wi1_full.items)
    assert page1.next_cursor is not None
    page2 = service_playbill_next(
        instance,
        request=NextRequest(
            ref=f"{KIND}/wi-1",
            evaluation_time=now,
            access_profile=_ACCESS,
            limit=1,
            cursor=page1.next_cursor,
            full_ids=True,
        ),
    )
    assert len(page2.items) == 1
    assert page2.items[0] == wi1_full.items[1]
    assert page2.result_digest == page1.result_digest

    with pytest.raises(NextCursorMismatch):
        service_playbill_next(
            instance,
            request=NextRequest(
                ref=f"{KIND}/wi-2",
                evaluation_time=now,
                access_profile=_ACCESS,
                limit=1,
                cursor=page1.next_cursor,
                full_ids=True,
            ),
        )
    with pytest.raises(NextCursorMismatch):
        service_playbill_next(
            instance,
            request=NextRequest(
                evaluation_time=now,
                access_profile=_ACCESS,
                limit=1,
                cursor=page1.next_cursor,
                full_ids=True,
            ),
        )

    # 3. Delta coherence (same scope yields empty delta; cross-scope falls back to full).
    delta_same = service_playbill_next(
        instance,
        request=NextRequest(
            ref=f"{KIND}/wi-1",
            evaluation_time=now,
            access_profile=_ACCESS,
            since_result_digest=wi1_full.result_digest,
            full_ids=True,
        ),
    )
    assert delta_same.delta_since == wi1_full.result_digest
    assert delta_same.items == ()
    assert delta_same.removed_item_ids == ()

    delta_cross = service_playbill_next(
        instance,
        request=NextRequest(
            ref=f"{KIND}/wi-2",
            evaluation_time=now,
            access_profile=_ACCESS,
            since_result_digest=wi1_full.result_digest,
            full_ids=True,
        ),
    )
    assert delta_cross.delta_since is None
    assert delta_cross.items == wi2_full.items

    # 4. Leases hide/include identically on narrowed reads.
    from cruxible_core.service.discovery.work_leases import service_work_lease

    first_id = wi1_full.items[0].item_id
    service_work_lease(
        instance,
        action="claim",
        item_id=first_id,
        principal_id="owner",
        ttl_seconds=300,
    )
    without_claimed = service_playbill_next(
        instance,
        request=NextRequest(
            ref=f"{KIND}/wi-1",
            evaluation_time=now,
            access_profile=_ACCESS,
            full_ids=True,
        ),
    )
    assert without_claimed.leased_count == 1
    assert all(item.item_id != first_id for item in without_claimed.items)
    with_claimed = service_playbill_next(
        instance,
        request=NextRequest(
            ref=f"{KIND}/wi-1",
            evaluation_time=now,
            access_profile=_ACCESS,
            include_claimed=True,
            full_ids=True,
        ),
    )
    assert with_claimed.leased_count == 1
    leased_row = next(item for item in with_claimed.items if item.item_id == first_id)
    assert leased_row.lease is not None

    # 5. Unsure holds park contested rows on narrowed reads.
    for contender in (world["wi1_status_1"], world["wi1_status_2"]):
        service_append_claim_attestation(
            instance,
            request=_attestation(
                instance,
                owner,
                contender.removeprefix("Claim:"),
                tmp_path,
                basis="examined_existing",
                stance="unsure",
                attested_at=now - timedelta(seconds=5),
            ),
            actor_id="owner",
            recorded_at=now - timedelta(seconds=5),
        )
    after_hold = service_playbill_next(
        instance,
        request=NextRequest(
            ref=f"{KIND}/wi-1",
            evaluation_time=now,
            access_profile=_ACCESS,
            include_claimed=True,
            full_ids=True,
        ),
    )
    assert after_hold.status.held >= 1
    assert not any(item.reason == "claim_conflicted" for item in after_hold.items)


def test_narrowed_next_wrong_refs_refuse_with_named_repair(tmp_path: Path) -> None:
    """Unknown, malformed, ambiguous, or non-Subject/non-Claim refs refuse with a named repair."""
    world = _build_rich_world(tmp_path)
    instance = world["instance"]
    now = world["now"]

    for bad_ref, expected_codes in (
        ("   ", {"cruxible.get.ref_malformed"}),
        (f"{KIND}/does-not-exist", {"cruxible.get.ref_not_found"}),
        ("CLM-00000000000000000000000000000000", {"cruxible.get.ref_not_found"}),
        (f"{KIND}/wi-1#status", {"cruxible.get.ref_ambiguous"}),
        (f"ClaimType:{KIND}.status", {"cruxible.next.ref_unsupported"}),
    ):
        with pytest.raises(ReadRefusalError) as caught:
            service_playbill_next(
                instance,
                request=NextRequest(ref=bad_ref, evaluation_time=now, access_profile=_ACCESS),
            )
        assert caught.value.error_code in expected_codes, (bad_ref, caught.value.error_code)
        assert caught.value.repair_line or caught.value.repair is not None, (bad_ref, caught.value)


def test_narrowed_next_cli_sdk_and_mcp_surfaces(tmp_path: Path, monkeypatch: Any) -> None:
    """CLI `cruxible next REF`, SDK `cx.next(ref)`, and MCP `cruxible_next(ref=...)` agree."""
    world = _build_rich_world(tmp_path)
    instance = world["instance"]
    workspace = world["workspace"]
    now_iso = world["now"].isoformat().replace("+00:00", "Z")
    derived_claim = world["claims"][(f"{KIND}/wi-1", f"{KIND}.derived_field")]

    from cruxible_core.runtime import playbill_api
    from cruxible_core.server.app import create_app
    from cruxible_core.server.routes import playbill as playbill_routes

    class _FakeManager:
        def get(self, _id: str) -> Any:
            return instance

        def provider_runtime_operator(self) -> Any:
            return type("Op", (), {"lane_status": lambda self: ("available", None, None)})()

        consumer_runner = type("R", (), {"running": False})()

        def workspace_file_reader(self, *_args: Any) -> Any:
            return None

    with (
        patch.object(playbill_api, "get_playbill_manager", return_value=_FakeManager()),
        patch.object(playbill_routes, "resolve_server_instance_id", side_effect=lambda x: x),
    ):
        app = create_app()
        with TestClient(app) as http:
            client = CruxibleClient(base_url="http://testserver")
            client._client = http  # type: ignore[assignment]
            monkeypatch.setattr("cruxible_core.cli.commands._common._get_client", lambda: client)
            monkeypatch.setattr(handlers, "_get_client", lambda: client)
            monkeypatch.setattr(handlers, "mcp_workspace_root", lambda guard=False: workspace)

            # CLI
            cli_res = CliRunner().invoke(
                cli,
                [
                    "--server-url",
                    "http://testserver",
                    "--instance-id",
                    instance.descriptor.instance_id,
                    "next",
                    f"{KIND}/wi-1",
                    "--workspace-root",
                    str(workspace),
                    "--evaluation-time",
                    now_iso,
                    "--json",
                    "--inline",
                ],
            )
            assert cli_res.exit_code == 0, cli_res.output
            cli_payload = json.loads(cli_res.stdout)
            assert cli_payload["ref"] == f"Subject:{KIND}/wi-1"
            cli_ids = {item["item_id"] for item in cli_payload["items"]}

            # SDK (Subject ref string + ClaimView)
            pb = Cruxible._from_client(
                client,
                instance_id=instance.descriptor.instance_id,
                workspace=workspace,
            )
            monkeypatch.setattr(pb, "_evaluation_time", lambda: now_iso)
            sdk_page = pb.next(f"{KIND}/wi-1")
            assert sdk_page.ref == f"Subject:{KIND}/wi-1"
            assert {item.item_id for item in sdk_page.items} == cli_ids

            claim_card = pb.get(derived_claim)
            sdk_claim_page = pb.next(claim_card)
            assert sdk_claim_page.ref == derived_claim
            assert [item.reason for item in sdk_claim_page.items] == ["claim_dependency_stale"]

            # MCP
            mcp_res = handlers.handle_playbill_next(
                instance.descriptor.instance_id,
                ref=f"{KIND}/wi-1",
                evaluation_time=now_iso,
            )
            assert mcp_res.ref == f"Subject:{KIND}/wi-1"
            assert {item.item_id for item in mcp_res.items} == cli_ids

            # Wrong ref refuses across SDK too (without swallowing in workspace scan).
            with pytest.raises(ReadRefusalError) as bad:
                pb.next(f"ClaimType:{KIND}.status")
            assert bad.value.error_code == "cruxible.next.ref_unsupported"
