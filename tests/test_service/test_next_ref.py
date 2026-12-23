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
from cruxible_client.contracts.artifacts import ArtifactIdentity
from cruxible_client.contracts.captures import CanonicalDuration, foreign_source_capture_contract
from cruxible_client.contracts.claim_types import ClaimEvidenceFreshness, ClaimFreshnessDuration
from cruxible_client.contracts.claims import claim_path, claim_statement_digest, parse_claim
from cruxible_client.contracts.declared_blocks import (
    ProjectionBlockStamp,
    ProjectionClaimBacking,
    frame_projection_block,
)
from cruxible_client.contracts.errors import ReadRefusalError
from cruxible_client.contracts.policies import (
    ClaimEvidenceAdmissionPolicy,
    ClaimEvidenceAdmissionRule,
)
from cruxible_client.contracts.sources import WorkspaceSourceSpec
from cruxible_client.contracts.write import FileEvidence, WriteRequest, WriteSourceRegistration
from cruxible_client.transport.http import CruxibleClient
from cruxible_core.authoring.registrations import write_projection_block_declaration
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
_SHARED_DOC_CONTRACT = foreign_source_capture_contract("ws.shared_doc")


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

    ws_contracts = tuple(
        sorted(
            (
                _WI1_CHANGED_CONTRACT.identity.name,
                _WI1_GONE_CONTRACT.identity.name,
                _WI2_OTHER_CONTRACT.identity.name,
                _SHARED_DOC_CONTRACT.identity.name,
            )
        )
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
            predicate=f"{KIND}.shared_field",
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
            predicate=f"{KIND}.expiring_field",
            allowed_subject_kinds=(KIND,),
            value_type={"type": "string"},
            cardinality="one",
            permitted_roles=("observation",),
            evidence_admission_policy=ClaimEvidenceAdmissionPolicy(
                rules=(_rule(SELF_SOURCE.identity.name),)
            ),
            evidence_freshness=ClaimEvidenceFreshness(
                stale_after=ClaimFreshnessDuration(microseconds=150 * 1_000_000)
            ),
        ),
        build_claim_type(
            predicate=f"{KIND}.ephemeral_field",
            allowed_subject_kinds=(KIND,),
            value_type={"type": "string"},
            cardinality="one",
            permitted_roles=("observation",),
            evidence_admission_policy=ClaimEvidenceAdmissionPolicy(
                rules=(_rule(SELF_SOURCE.identity.name),)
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
            predicate=f"{KIND}.retired_dep_field",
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
        capture_contracts=(
            _WI1_CHANGED_CONTRACT,
            _WI1_GONE_CONTRACT,
            _WI2_OTHER_CONTRACT,
            _SHARED_DOC_CONTRACT,
        ),
    )
    _files_catalog(
        workspace,
        (
            ("ws.wi1_changed", "wi1_changed.md"),
            ("ws.wi1_gone", "wi1_gone.md"),
            ("ws.wi2_other", "wi2_other.md"),
            ("ws.shared_doc", "shared_doc.md"),
            ("ws.board", "board.md"),
        ),
    )
    (workspace / "wi1_changed.md").write_text("# Doc\nalpha-anchor\n", encoding="utf-8")
    (workspace / "wi1_gone.md").write_text("# Gone\ngone-anchor\n", encoding="utf-8")
    (workspace / "wi2_other.md").write_text("# Other\nother-anchor\n", encoding="utf-8")
    (workspace / "shared_doc.md").write_text("# Shared\nshared-anchor\n", encoding="utf-8")
    (workspace / "board.md").write_text("# Board\ninitial\n", encoding="utf-8")

    # Register ws.board as a governed workspace source (never cited by any Claim) so
    # projection_dirty and projection_backing_stale on a separate file are exercised.
    board_reg = WriteSourceRegistration(
        source_id="ws.board",
        spec=WorkspaceSourceSpec(root="default", path="board.md"),
    ).model_dump(mode="json")

    # Seed upstream Claims on wi-2, and multiple Claims on wi-1 + wi-2.
    first_write = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Seed upstream and initial claims.",
                "full_ids": True,
                "sources": [board_reg],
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
                        "field": "ephemeral_field",
                        "value": "will-be-retired",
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
                        "field": "shared_field",
                        "value": "shared-v2",
                        "evidence": _file_ev(workspace, "shared_doc.md", "shared-anchor"),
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
                        "field": "shared_field",
                        "value": "shared-v1",
                        "evidence": _file_ev(workspace, "shared_doc.md", "shared-anchor"),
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
                        "field": "expiring_field",
                        "value": "expiring-within-window",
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
    early_coord = AcceptedCoordinate.from_internal(instance.accepted_coordinate())
    claims_map = {
        (change.subject, change.predicate): f"Claim:{change.claim}"
        for change in first_write.changes
        if change.claim
    }
    wi2_status = claims_map[(f"{KIND}/wi-2", f"{KIND}.status")]
    wi2_ephemeral = claims_map[(f"{KIND}/wi-2", f"{KIND}.ephemeral_field")]
    wi1_status_1 = claims_map[(f"{KIND}/wi-1", f"{KIND}.status")]

    # Stamp and register a projection block in board.md backed by wi-2#status BEFORE revising it.
    import hashlib

    wi2_status_raw = instance.blob_at(
        early_coord.git_oid, claim_path(wi2_status.removeprefix("Claim:"))
    )
    assert wi2_status_raw is not None
    wi2_status_art = parse_claim(wi2_status_raw, path=claim_path(wi2_status.removeprefix("Claim:")))
    initial_block_body = b"Status summary: ready.\n"
    block_stamp = ProjectionBlockStamp(
        source_id="ws.board",
        block_id="wi2_summary",
        declared_generation=1,
        declared_coordinate=early_coord,
        backing=(
            ProjectionClaimBacking(
                identity=ArtifactIdentity(kind="Claim", name=wi2_status.removeprefix("Claim:")),
                statement_digest=claim_statement_digest(wi2_status_art.statement).tagged,
            ),
        ),
        body_digest="sha256:" + hashlib.sha256(initial_block_body).hexdigest(),
    )
    framed_board = frame_projection_block(stamp=block_stamp, body=initial_block_body)
    # Edit the prose inside the framed block so board.md is BOTH projection_dirty AND
    # (after wi-2#status is revised below) projection_backing_stale!
    dirty_board = framed_board.replace(b"Status summary: ready.\n", b"Status summary: edited.\n")
    (workspace / "board.md").write_bytes(dirty_board)
    write_projection_block_declaration(
        instance,
        source_id="ws.board",
        block_id="wi2_summary",
        declared_generation=1,
        declared_coordinate=early_coord,
        declared_by="owner",
        declared_at="2026-10-21T00:00:00Z",
        stamp_digest="sha256:" + "5" * 64,
    )

    # Add dependent Claims on wi-1 based_on wi-2#status and wi-2#ephemeral_field, plus conflict.
    second_write = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Add based_on claims and contending status.",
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
                        "field": "retired_dep_field",
                        "value": "depends-on-retired",
                        "based_on": [wi2_ephemeral.removeprefix("Claim:")],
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
        elif change.claim and change.predicate == f"{KIND}.retired_dep_field":
            claims_map[(f"{KIND}/wi-1", f"{KIND}.retired_dep_field")] = f"Claim:{change.claim}"
        elif change.claim and change.predicate == f"{KIND}.status":
            wi1_status_2 = f"Claim:{change.claim}"

    # Revise upstream wi-2#status and retire wi-2#ephemeral_field so both dependents go stale.
    third_write = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Revise upstream status and retire ephemeral claim.",
                "full_ids": True,
                "changes": [
                    {
                        "op": "set",
                        "subject": f"{KIND}/wi-2",
                        "field": "status",
                        "value": "done",
                    },
                    {
                        "op": "retire",
                        "target": wi2_ephemeral.removeprefix("Claim:"),
                        "reason": "was-rescinded",
                    },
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
        "early_coord": early_coord,
        "claims": claims_map,
        "wi1_status_1": wi1_status_1,
        "wi1_status_2": wi1_status_2,
        "wi2_status": wi2_status,
        "wi2_ephemeral": wi2_ephemeral,
    }


def _diff_filter(
    items: tuple[PlaybillNextItemV1, ...], members: set[str]
) -> tuple[PlaybillNextItemV1, ...]:
    """Reference membership rule applied to the full queue for differential testing."""

    def _matches(row: Any) -> bool:
        return row.subject_identity in members or any(
            rel in members for rel in row.related_identities
        )

    return tuple(
        item for item in items if _matches(item) or any(_matches(f) for f in item.findings)
    )


def test_differential_narrowed_next_matches_filtered_full_queue(tmp_path: Path) -> None:
    """Differential test: full queue filtered by membership == narrowed read across warm, cold,
    lagging, and historical reads, both ends of dependencies, retired Claims, conflicted slots,
    separate projection-block files, grouped rows, and unobserved-source safety."""

    world = _build_rich_world(tmp_path)
    instance = world["instance"]
    workspace = world["workspace"]
    now = world["now"]
    early_coord = world["early_coord"]
    claims = world["claims"]
    wi2_status = world["wi2_status"]
    wi2_ephemeral = world["wi2_ephemeral"]
    derived_claim = claims[(f"{KIND}/wi-1", f"{KIND}.derived_field")]

    from cruxible_core.runtime import playbill_api
    from cruxible_core.server.app import create_app
    from cruxible_core.server.routes import playbill as playbill_routes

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
            profile = _ACCESS.model_dump(mode="json")

            full_obs_dict, full_coord = observe_next_workspace_with_coverage(
                client, instance.descriptor.instance_id, workspace, access_profile=profile
            )
            wi1_obs_dict, wi1_coord = observe_next_workspace_with_coverage(
                client,
                instance.descriptor.instance_id,
                workspace,
                access_profile=profile,
                ref=f"{KIND}/wi-1",
            )
            wi2_obs_dict, wi2_coord = observe_next_workspace_with_coverage(
                client,
                instance.descriptor.instance_id,
                workspace,
                access_profile=profile,
                ref=f"{KIND}/wi-2",
            )
            wi2_status_obs_dict, _ = observe_next_workspace_with_coverage(
                client,
                instance.descriptor.instance_id,
                workspace,
                access_profile=profile,
                ref=wi2_status,
            )
            derived_obs_dict, _ = observe_next_workspace_with_coverage(
                client,
                instance.descriptor.instance_id,
                workspace,
                access_profile=profile,
                ref=derived_claim,
            )

            # File scan scoping: wi-1 scans its cited files + ws.board, NEVER ws.wi2_other.
            assert wi1_obs_dict["observed_source_ids"] == [
                "ws.board",
                "ws.shared_doc",
                "ws.wi1_changed",
                "ws.wi1_gone",
            ]
            # wi-2 scans its cited files + ws.board, NEVER ws.wi1_changed or ws.wi1_gone.
            assert wi2_obs_dict["observed_source_ids"] == [
                "ws.board",
                "ws.shared_doc",
                "ws.wi2_other",
            ]
            # wi2_status cites 0 files itself, yet ws.board (projection block) IS scanned!
            assert wi2_status_obs_dict["observed_source_ids"] == ["ws.board"]
            assert derived_obs_dict["observed_source_ids"] == ["ws.board"]

    full_obs = NextWorkspaceObservation.model_validate(full_obs_dict)
    wi1_obs = NextWorkspaceObservation.model_validate(wi1_obs_dict)
    wi2_obs = NextWorkspaceObservation.model_validate(wi2_obs_dict)
    wi2_status_obs = NextWorkspaceObservation.model_validate(wi2_status_obs_dict)
    derived_obs = NextWorkspaceObservation.model_validate(derived_obs_dict)

    wi1_members = {
        f"Subject:{KIND}/wi-1",
        *(v for (subj, _pred), v in claims.items() if subj == f"{KIND}/wi-1"),
        world["wi1_status_1"],
        world["wi1_status_2"],
    }
    wi2_members = {
        f"Subject:{KIND}/wi-2",
        *(v for (subj, _pred), v in claims.items() if subj == f"{KIND}/wi-2"),
    }
    expiring = CanonicalDuration(microseconds=86_400 * 1_000_000)

    # 1. Warm AND cold differential checks across Subject refs, upstream/downstream dependency refs,
    #    retired Claim ref, conflicted contenders, and projection-backed Claim ref.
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
                    expiring_within=expiring,
                    access_profile=_ACCESS,
                    workspace_observation=full_obs,
                    full_ids=True,
                ),
            )
            # Check Subject wi-1
            wi1_res = service_playbill_next(
                instance,
                request=NextRequest(
                    ref=f"{KIND}/wi-1",
                    at=AcceptedCoordinate.model_validate(wi1_coord.model_dump(mode="json"))
                    if wi1_coord
                    else None,
                    evaluation_time=now,
                    expiring_within=expiring,
                    access_profile=_ACCESS,
                    workspace_observation=wi1_obs,
                    full_ids=True,
                ),
            )
            assert wi1_res.items == _diff_filter(full.items, wi1_members), mode
            wi1_reasons = {item.reason for item in wi1_res.items}
            assert {
                "claim_conflicted",
                "claim_uncovered",
                "claim_stale_evidence",
                "evidence_expiring",
                "claim_dependency_stale",
                "claim_contradicting_evidence_available",
                "citation_drifted",
            }.issubset(wi1_reasons), (mode, wi1_reasons)

            # Check Subject wi-2 (reproduced miss: MUST include wi-1#derived_field's and
            # wi-1#retired_dep_field's claim_dependency_stale rows AND ws.board's projection rows!)
            wi2_res = service_playbill_next(
                instance,
                request=NextRequest(
                    ref=f"{KIND}/wi-2",
                    at=AcceptedCoordinate.model_validate(wi2_coord.model_dump(mode="json"))
                    if wi2_coord
                    else None,
                    evaluation_time=now,
                    expiring_within=expiring,
                    access_profile=_ACCESS,
                    workspace_observation=wi2_obs,
                    full_ids=True,
                ),
            )
            assert wi2_res.items == _diff_filter(full.items, wi2_members), mode
            wi2_reasons = {
                reason
                for item in wi2_res.items
                for reason in (item.reason, *(f.reason for f in item.findings))
            }
            assert {
                "claim_dependency_stale",
                "projection_dirty",
                "projection_backing_stale",
                "citation_drifted",
                "claim_uncovered",
            }.issubset(wi2_reasons), (mode, wi2_reasons)

            # Upstream revised Claim wi-2#status MUST return claim_dependency_stale AND projection!
            up_res = service_playbill_next(
                instance,
                request=NextRequest(
                    ref=f"{KIND}/wi-2#status",
                    at=AcceptedCoordinate.model_validate(wi2_coord.model_dump(mode="json"))
                    if wi2_coord
                    else None,
                    evaluation_time=now,
                    expiring_within=expiring,
                    access_profile=_ACCESS,
                    workspace_observation=wi2_status_obs,
                    full_ids=True,
                ),
            )
            assert up_res.ref == wi2_status
            assert up_res.items == _diff_filter(full.items, {wi2_status}), mode
            up_reasons = {
                r
                for item in up_res.items
                for r in (item.reason, *(f.reason for f in item.findings))
            }
            assert {"claim_dependency_stale", "projection_dirty", "projection_backing_stale"} <= (
                up_reasons
            ), (mode, up_reasons)

            # Retired Claim wi-2#ephemeral_field MUST resolve and return claim_dependency_stale!
            ret_res = service_playbill_next(
                instance,
                request=NextRequest(
                    ref=wi2_ephemeral,
                    at=AcceptedCoordinate.model_validate(wi2_coord.model_dump(mode="json"))
                    if wi2_coord
                    else None,
                    evaluation_time=now,
                    expiring_within=expiring,
                    access_profile=_ACCESS,
                    workspace_observation=wi2_status_obs,
                    full_ids=True,
                ),
            )
            assert ret_res.ref == wi2_ephemeral
            assert ret_res.items == _diff_filter(full.items, {wi2_ephemeral}), mode
            assert [i.reason for i in ret_res.items] == ["claim_dependency_stale"]

            # Downstream Claim & both conflicted slot contenders match filtered full queue!
            for claim_id, obs_choice in (
                (derived_claim, derived_obs),
                (world["wi1_status_1"], derived_obs),
                (world["wi1_status_2"], derived_obs),
            ):
                narrow_c = service_playbill_next(
                    instance,
                    request=NextRequest(
                        ref=claim_id,
                        at=AcceptedCoordinate.model_validate(wi1_coord.model_dump(mode="json"))
                        if wi1_coord
                        else None,
                        evaluation_time=now,
                        expiring_within=expiring,
                        access_profile=_ACCESS,
                        workspace_observation=obs_choice,
                        full_ids=True,
                    ),
                )
                assert narrow_c.items == _diff_filter(full.items, {claim_id}), (mode, claim_id)

    # 2. Grouped row (unobserved shared_doc cited by BOTH wi-1 and wi-2): asking about wi-1
    #    keeps the entire grouped row intact (with wi-2's Claim preserved, never misattributed).
    unobserved_shared_obs = NextWorkspaceObservation(
        observed_roots=None,
        observed_source_ids=None,
        source_observations=(),
    )
    full_unobs = service_playbill_next(
        instance,
        request=NextRequest(
            evaluation_time=now,
            access_profile=_ACCESS,
            workspace_observation=unobserved_shared_obs,
            full_ids=True,
        ),
    )
    wi1_unobs = service_playbill_next(
        instance,
        request=NextRequest(
            ref=f"{KIND}/wi-1",
            evaluation_time=now,
            access_profile=_ACCESS,
            workspace_observation=unobserved_shared_obs,
            full_ids=True,
        ),
    )
    assert wi1_unobs.items == _diff_filter(full_unobs.items, wi1_members)
    shared_groups = [
        item
        for item in wi1_unobs.items
        if item.reason == "citation_source_unobserved"
        and isinstance(item.detail, dict)
        and item.detail.get("source_id") == "ws.shared_doc"
    ]
    assert len(shared_groups) == 1
    assert len(shared_groups[0].findings) >= 1  # sibling wi-2 finding preserved intact!

    # 3. Unobserved relevant sources are NEVER silently clean: omitting wi-1's cited files or
    #    omitting ws.board sets citation_source_unobserved / unobserved_sources_omitted=True.
    partial_obs = NextWorkspaceObservation(
        observed_roots=("default",),
        observed_source_ids=(),
        source_observations=(),
    )
    partial_wi1 = service_playbill_next(
        instance,
        request=NextRequest(
            ref=f"{KIND}/wi-1",
            evaluation_time=now,
            access_profile=_ACCESS,
            workspace_observation=partial_obs,
            full_ids=True,
        ),
    )
    assert partial_wi1.status.unobserved_sources_omitted is True
    assert any(item.reason == "citation_source_unobserved" for item in partial_wi1.items)

    # 4. Historical `at` coordinate (before mutations) matches filtered full queue at `early_coord`.
    full_hist = service_playbill_next(
        instance,
        request=NextRequest(
            at=early_coord, evaluation_time=now, access_profile=_ACCESS, full_ids=True
        ),
    )
    wi1_hist = service_playbill_next(
        instance,
        request=NextRequest(
            ref=f"{KIND}/wi-1",
            at=early_coord,
            evaluation_time=now,
            access_profile=_ACCESS,
            full_ids=True,
        ),
    )
    assert wi1_hist.items == _diff_filter(full_hist.items, wi1_members)

    # 5. Lagging worker (new write lands without catch_up): narrowed read still matches full queue.
    lag_write = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Advance head without catching up next_facts worker.",
                "full_ids": True,
                "changes": [
                    {
                        "op": "set",
                        "subject": f"{KIND}/wi-2",
                        "field": "uncovered_field",
                        "value": "still-unbacked-lagging",
                    }
                ],
            }
        ),
        caller=caller(),
    )
    assert lag_write.status == "accepted", lag_write
    full_lag = service_playbill_next(
        instance,
        request=NextRequest(evaluation_time=now, access_profile=_ACCESS, full_ids=True),
    )
    wi2_lag = service_playbill_next(
        instance,
        request=NextRequest(
            ref=f"{KIND}/wi-2", evaluation_time=now, access_profile=_ACCESS, full_ids=True
        ),
    )
    assert wi2_lag.items == _diff_filter(full_lag.items, wi2_members)


def test_differential_narrowed_next_pair_subject_and_evidence_rows(tmp_path: Path) -> None:
    """Differential test for pair Subject (SUBJECT_END_UNOBSERVED), evidence_unavailable, and
    claim_evidence_erased."""

    from cruxible_core.service.authoring.write_verbs import service_playbill_write as _write
    from tests.core_support._pair_world import (
        COMPONENT,
        INVENTORY,
        OCCURRENCE,
        VULN,
        create,
        pair_world,
    )

    # A. Pair Subject with retired endpoint Claim -> SUBJECT_END_UNOBSERVED claim_dependency_stale.
    pair_dir = tmp_path / "pair"
    pair_dir.mkdir()
    p_inst = pair_world(pair_dir)

    def _pw(*changes: dict[str, Any]) -> Any:
        out = _write(
            p_inst,
            request=WriteRequest.model_validate(
                {"because": "pair differential setup", "full_ids": True, "changes": list(changes)}
            ),
            caller=caller(),
        )
        assert out.status == "accepted", out
        return out

    built = _pw(
        create("c", COMPONENT, "pkg:maven/log4j-core@2.14.1"),
        create("i", INVENTORY, "web"),
        create("v", VULN, "CVE-2021-44832"),
        create("o", OCCURRENCE, {"inventory": {"created": "i"}, "component": {"created": "c"}}),
        {"op": "set", "subject": {"created": "o"}, "field": "scope", "value": "required"},
    )
    comp = next(
        ch.subject
        for ch in built.changes
        if ch.op == "create" and ch.subject and ch.subject.startswith(COMPONENT)
    )
    vuln = next(
        ch.subject
        for ch in built.changes
        if ch.op == "create" and ch.subject and ch.subject.startswith(VULN)
    )
    occ = next(
        ch.subject
        for ch in built.changes
        if ch.op == "create" and ch.subject and ch.subject.startswith(OCCURRENCE)
    )
    scope_claim = next(
        f"Claim:{ch.claim}"
        for ch in built.changes
        if ch.op == "set" and ch.field == "scope" and ch.claim
    )
    end_res = _pw({"op": "add", "subject": comp, "field": "affected_by", "value": vuln})
    end_obs_claim = f"Claim:{end_res.changes[0].claim}"
    _pw({"op": "retire", "target": end_obs_claim.removeprefix("Claim:"), "reason": "was-rescinded"})

    p_now = datetime.now(UTC) + timedelta(minutes=1)
    next_facts.catch_up(p_inst, now=p_now)
    p_full = service_playbill_next(
        p_inst, request=NextRequest(evaluation_time=p_now, access_profile=_ACCESS, full_ids=True)
    )
    assert any(item.reason == "claim_dependency_stale" for item in p_full.items)

    # Query from: pair Subject, pair Subject's Claim, retired endpoint Claim, AND endpoint Subject!
    with p_inst.bind_accepted_projection(p_inst.accepted_coordinate()) as proj:
        occ_claims = {
            str(r[0])
            for r in proj.typed.connection.execute(
                "SELECT identity FROM claims WHERE subject_path=?",
                (f"subjects/{occ}.json",),
            ).fetchall()
        }
        comp_claims = {
            str(r[0])
            for r in proj.typed.connection.execute(
                "SELECT identity FROM claims WHERE subject_path=?",
                (f"subjects/{comp}.json",),
            ).fetchall()
        }
    for ref, members in (
        (occ, {f"Subject:{occ}", *occ_claims}),
        (scope_claim, {scope_claim}),
        (end_obs_claim, {end_obs_claim}),
        (comp, {f"Subject:{comp}", *comp_claims}),
    ):
        res = service_playbill_next(
            p_inst,
            request=NextRequest(
                ref=ref, evaluation_time=p_now, access_profile=_ACCESS, full_ids=True
            ),
        )
        assert res.items == _diff_filter(p_full.items, members), ref
        assert any(item.reason == "claim_dependency_stale" for item in res.items), ref

    # B. evidence_unavailable (grouped across 2 Claims on same Capture) & claim_evidence_erased.
    from tests.support.capture_erasure_world import erasure_world
    from tests.test_consumers.test_evidence_availability import _drain
    from tests.test_procedures.test_procedure_source_runs import NOW as ERASE_NOW
    from tests.test_service.test_capture_erasure import _erase

    ev_dir = tmp_path / "ev"
    ev_dir.mkdir()
    world = _build_rich_world(ev_dir)
    e_inst = world["instance"]
    e_now = world["now"] + timedelta(minutes=1)
    wi1_shared = world["claims"][(f"{KIND}/wi-1", f"{KIND}.shared_field")]
    with e_inst.bind_accepted_projection(e_inst.accepted_coordinate()) as proj:
        shared_cap = str(
            proj.typed.connection.execute(
                "SELECT capture_digest FROM citation_uses "
                "WHERE owner_kind='Claim' AND owner_key=? LIMIT 1",
                (wi1_shared,),
            ).fetchone()[0]
        )
    # Remove the shared Capture object from CAS so evidence sweep reports evidence_unavailable
    # naming BOTH wi1_shared and wi2_shared in related_identities!
    e_inst.body_store().erase(shared_cap)
    _drain(e_inst, now=e_now)
    next_facts.catch_up(e_inst, now=e_now)

    e_full = service_playbill_next(
        e_inst, request=NextRequest(evaluation_time=e_now, access_profile=_ACCESS, full_ids=True)
    )
    assert any(item.reason == "evidence_unavailable" for item in e_full.items)

    # Asking about wi1_shared returns evidence_unavailable matching filtered full queue!
    narrow_shared = service_playbill_next(
        e_inst,
        request=NextRequest(
            ref=wi1_shared, evaluation_time=e_now, access_profile=_ACCESS, full_ids=True
        ),
    )
    assert narrow_shared.items == _diff_filter(e_full.items, {wi1_shared})
    unavail_rows = [i for i in narrow_shared.items if i.reason == "evidence_unavailable"]
    assert len(unavail_rows) == 1
    assert wi1_shared in unavail_rows[0].related_identities

    # C. claim_evidence_erased via governed capture erase.
    er_dir = tmp_path / "erased"
    er_dir.mkdir()
    er_world = erasure_world(er_dir)
    er_inst = er_world.instance
    _drain(er_inst, now=ERASE_NOW)
    _erase(er_world, dry_run=False, at=_erase(er_world).coordinate.digest)
    _drain(er_inst, now=ERASE_NOW + timedelta(minutes=1))
    er_time = ERASE_NOW + timedelta(hours=1)
    next_facts.catch_up(er_inst, now=er_time)
    er_full = service_playbill_next(
        er_inst, request=NextRequest(evaluation_time=er_time, access_profile=_ACCESS, full_ids=True)
    )
    assert any(item.reason == "claim_evidence_erased" for item in er_full.items)
    narrow_erased = service_playbill_next(
        er_inst,
        request=NextRequest(
            ref=er_world.claim, evaluation_time=er_time, access_profile=_ACCESS, full_ids=True
        ),
    )
    assert narrow_erased.ref is not None and narrow_erased.ref.startswith("Claim:")
    assert narrow_erased.items == _diff_filter(er_full.items, {narrow_erased.ref})
    assert any(i.reason == "claim_evidence_erased" for i in narrow_erased.items)


def test_narrowed_next_includes_subject_level_undeclared_kind_row(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """A Subject or Claim ref of an undeclared kind matches subject_kind_undeclared via the
    shared membership rule while keeping the full-list row identical to base a3b3bb776."""
    from cruxible_client.contracts.artifacts import ArtifactIdentity
    from cruxible_client.contracts.claim_types import claim_type_path, render_claim_type
    from cruxible_client.contracts.subjects import SubjectShell, render_subject, subject_path
    from cruxible_core.proposals import proposals as proposals_module
    from cruxible_core.proposals.proposals import AuthenticatedActor, ProposalAdmissionRequest
    from cruxible_core.service.authoring.documents import service_activate_playbill_proposal
    from cruxible_core.service.discovery.next import (
        PlaybillNextItemV1,
        PlaybillNextRepairV1,
        playbill_next_item_id,
    )

    instance, _owner = initialize_local(tmp_path)
    orphan_note_ct = build_claim_type(
        predicate="orphan.thing.note",
        allowed_subject_kinds=("orphan.thing",),
        value_type={"type": "string"},
        cardinality="one",
        permitted_roles=("observation",),
    )
    declared_note_ct = build_claim_type(
        predicate=f"{KIND}.note",
        allowed_subject_kinds=(KIND,),
        value_type={"type": "string"},
        cardinality="one",
        permitted_roles=("observation",),
    )
    seed_write_vocabulary(instance, claim_types=(declared_note_ct,))

    monkeypatch.setattr(proposals_module, "candidate_identity_issues", lambda *_a, **_k: ())
    base = instance.accepted_coordinate()
    tree = instance.tree_at(base.git_oid)
    tree[claim_type_path(orphan_note_ct.predicate)] = render_claim_type(orphan_note_ct)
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

    # Write a live Claim on the second undeclared-kind Subject and a Subject of a declared kind.
    write_res = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Add a Claim on orphan.thing/u-2 and a declared-kind Subject.",
                "full_ids": True,
                "changes": [
                    {
                        "op": "set",
                        "subject": "orphan.thing/u-2",
                        "field": "note",
                        "value": "on-second-orphan",
                    },
                    {
                        "op": "set",
                        "subject": f"{KIND}/wi-1",
                        "field": "note",
                        "value": "on-declared-kind",
                    },
                ],
            }
        ),
        caller=caller(),
    )
    assert write_res.status == "accepted", write_res
    u2_claim_id = next(
        ch.claim for ch in write_res.changes if ch.subject == "orphan.thing/u-2" and ch.claim
    )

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
    claim_narrow = service_playbill_next(
        instance,
        request=NextRequest(
            ref=u2_claim_id, evaluation_time=now, access_profile=_ACCESS, full_ids=True
        ),
    )
    other_kind_narrow = service_playbill_next(
        instance,
        request=NextRequest(
            ref=f"{KIND}/wi-1",
            evaluation_time=now,
            access_profile=_ACCESS,
            full_ids=True,
        ),
    )

    assert [i.reason for i in full.items if i.reason == "subject_kind_undeclared"] == [
        "subject_kind_undeclared"
    ]
    (undeclared_row,) = [i for i in full.items if i.reason == "subject_kind_undeclared"]

    # Full-list row is unchanged from base a3b3bb776: first live Subject, empty
    # related_identities, exact detail dict, and identical item_id.
    assert undeclared_row.subject_identity == "Subject:orphan.thing/u-1"
    assert undeclared_row.related_identities == ()
    assert undeclared_row.detail == {
        "kind": "orphan.thing",
        "live_subjects": 2,
        "author": {
            "kind": "subject_kind",
            "name": "orphan.thing",
            "keys": ["orphan.thing.slug"],
            "uniqueness": "unique",
        },
    }
    base_provisional = PlaybillNextItemV1.model_construct(
        _fields_set=None,
        item_id="sha256:" + "0" * 64,
        severity="warning",
        reason="subject_kind_undeclared",
        subject_identity="Subject:orphan.thing/u-1",
        related_identities=(),
        detail={
            "kind": "orphan.thing",
            "live_subjects": 2,
            "author": {
                "kind": "subject_kind",
                "name": "orphan.thing",
                "keys": ["orphan.thing.slug"],
                "uniqueness": "unique",
            },
        },
        repair=PlaybillNextRepairV1(
            operation="cruxible.write",
            target="SubjectKind:orphan.thing",
            required_change="author_a_subject_kind_declaring_how_new_subjects_are_named",
        ),
    )
    assert undeclared_row.item_id == playbill_next_item_id(base_provisional)

    # Both Subjects of orphan.thing and a Claim on u-2 match the undeclared-kind row;
    # a Subject of a declared kind does not.
    assert undeclared_row in first_narrow.items
    assert undeclared_row in second_narrow.items
    assert undeclared_row in claim_narrow.items
    assert all(i.reason != "subject_kind_undeclared" for i in other_kind_narrow.items)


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


def test_narrowed_next_defective_scan_collapsed_row_matches_both_subjects_and_claims(
    tmp_path: Path,
) -> None:
    """A collapsed source_scan_incomplete row stays one row in full next while carrying every
    affected Claim and Subject in related_identities so narrowed next matches all of them."""

    import hashlib

    from cruxible_client.authoring.write_evidence import observe_evidence
    from cruxible_client.contracts.captures import foreign_source_capture_contract
    from cruxible_client.contracts.policies import (
        ClaimEvidenceAdmissionPolicy,
        ClaimEvidenceAdmissionRule,
    )
    from cruxible_client.contracts.sources import WorkspaceSourceSpec
    from cruxible_client.contracts.write import (
        FileEvidence,
        WriteRequest,
        WriteSourceRegistration,
    )
    from cruxible_core.service.discovery.next import NextSourceObservation
    from cruxible_core.service.discovery.work_leases import service_work_lease

    instance, _owner = initialize_local(tmp_path)
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    shared_contract = foreign_source_capture_contract("ws.shared_doc")
    other_contract = foreign_source_capture_contract("ws.other_doc")
    admitted = tuple(
        sorted(
            (SELF_SOURCE.identity.name, shared_contract.identity.name, other_contract.identity.name)
        )
    )
    note_ct = build_claim_type(
        predicate=f"{KIND}.note",
        allowed_subject_kinds=(KIND,),
        value_type={"type": "string"},
        cardinality="many",
        permitted_roles=("observation",),
        evidence_admission_policy=ClaimEvidenceAdmissionPolicy(
            rules=(
                ClaimEvidenceAdmissionRule(
                    rule_id="source",
                    claim_roles=("observation",),
                    capture_contracts=admitted,
                    admission="direct",
                    subject_binding="exact_claim_subject",
                ),
            )
        ),
    )
    seed_write_vocabulary(
        instance,
        claim_types=(note_ct,),
        capture_contracts=(shared_contract, other_contract),
    )
    (workspace / ".cruxible").mkdir(parents=True, exist_ok=True)
    (workspace / ".cruxible" / "files.yaml").write_text(
        "tag: playbill-source-catalog-v1\n"
        "catalog_kind: portable\n"
        "entries:\n"
        "  - name: ws.shared_doc\n"
        "    locator: shared.md\n"
        "  - name: ws.other_doc\n"
        "    locator: other.md\n",
        encoding="utf-8",
    )
    shared_text = (
        "# Shared\nCLAUSE_ALPHA: for wi-1.\nCLAUSE_BETA: for wi-2.\nCLAUSE_GAMMA: for wi-4.\n"
    )
    other_text = "# Other\nCLAUSE_OTHER: for wi-3.\n"
    (workspace / "shared.md").write_text(shared_text, encoding="utf-8")
    (workspace / "other.md").write_text(other_text, encoding="utf-8")

    def _obs(spec: str) -> dict[str, Any]:
        ev = observe_evidence(FileEvidence(file=spec), workspace=workspace)
        assert ev is not None
        return ev.model_dump(mode="json")

    seeded = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Two Subjects cite ws.shared_doc; wi-3 cites ws.other_doc.",
                "full_ids": True,
                "sources": [
                    WriteSourceRegistration(
                        source_id="ws.shared_doc",
                        spec=WorkspaceSourceSpec(root="default", path="shared.md"),
                    ).model_dump(mode="json"),
                    WriteSourceRegistration(
                        source_id="ws.other_doc",
                        spec=WorkspaceSourceSpec(root="default", path="other.md"),
                    ).model_dump(mode="json"),
                ],
                "changes": [
                    {
                        "op": "add",
                        "subject": f"{KIND}/wi-1",
                        "field": "note",
                        "value": "alpha",
                        "evidence": _obs("shared.md#CLAUSE_ALPHA"),
                    },
                    {
                        "op": "add",
                        "subject": f"{KIND}/wi-2",
                        "field": "note",
                        "value": "beta",
                        "evidence": _obs("shared.md#CLAUSE_BETA"),
                    },
                    {
                        "op": "add",
                        "subject": f"{KIND}/wi-3",
                        "field": "note",
                        "value": "other",
                        "evidence": _obs("other.md#CLAUSE_OTHER"),
                    },
                ],
            }
        ),
        caller=caller(),
    )
    assert seeded.status == "accepted", seeded
    claim_wi1 = seeded.changes[0].claim
    claim_wi2 = seeded.changes[1].claim
    assert claim_wi1 is not None and claim_wi2 is not None

    now = datetime.now(UTC) + timedelta(minutes=1)
    next_facts.catch_up(instance, now=now)

    shared_bytes = shared_text.encode("utf-8")
    other_bytes = other_text.encode("utf-8")
    shared_digest = "sha256:" + hashlib.sha256(shared_bytes).hexdigest()
    other_digest = "sha256:" + hashlib.sha256(other_bytes).hexdigest()

    def _defective_obs(
        *, observed_source_ids: tuple[str, ...] | None = None
    ) -> NextWorkspaceObservation:
        src_obs: list[NextSourceObservation] = []
        if observed_source_ids is None or "ws.shared_doc" in observed_source_ids:
            src_obs.append(
                NextSourceObservation(
                    source_id="ws.shared_doc",
                    observed_source_digest=shared_digest,
                    byte_length=len(shared_bytes),
                    marker_summaries=(),
                    occurrences=(),
                    commitment_scan_proofs=(),
                    citation_window_observations=(),
                    scan_notes=("coverage_span_missing",),
                    marker_notes=(),
                )
            )
        if observed_source_ids is None or "ws.other_doc" in observed_source_ids:
            src_obs.append(
                NextSourceObservation(
                    source_id="ws.other_doc",
                    observed_source_digest=other_digest,
                    byte_length=len(other_bytes),
                    marker_summaries=(),
                    occurrences=(),
                    commitment_scan_proofs=(),
                    citation_window_observations=(),
                    scan_notes=(),
                    marker_notes=(),
                    unchanged=True,
                )
            )
        src_obs.sort(key=lambda item: item.source_id.encode("utf-8"))
        return NextWorkspaceObservation(
            observed_roots=("default",),
            observed_source_ids=observed_source_ids,
            source_observations=tuple(src_obs),
        )

    full = service_playbill_next(
        instance,
        request=NextRequest(
            evaluation_time=now,
            access_profile=_ACCESS,
            workspace_observation=_defective_obs(),
            full_ids=True,
        ),
    )
    # Full queue keeps ONE collapsed row for ws.shared_doc.
    assert len(full.items) == 1
    (collapsed,) = full.items
    assert collapsed.reason == "citation_source_unobserved"
    assert isinstance(collapsed.detail, dict)
    assert collapsed.detail["source_id"] == "ws.shared_doc"
    assert collapsed.detail["unobserved_cause"] == "source_scan_incomplete"
    assert collapsed.detail["source_scan_notes"] == ["coverage_span_missing"]
    assert collapsed.detail["collapsed_citation_count"] == 2

    # Narrowed reads for BOTH Subjects and BOTH Claims separately match that exact collapsed row,
    # both with full_ids=True and full_ids=False, under scoped observed_source_ids.
    for target_ref in (f"{KIND}/wi-1", f"{KIND}/wi-2", claim_wi1, claim_wi2):
        narrow_full_ids = service_playbill_next(
            instance,
            request=NextRequest(
                ref=target_ref,
                evaluation_time=now,
                access_profile=_ACCESS,
                workspace_observation=_defective_obs(observed_source_ids=("ws.shared_doc",)),
                full_ids=True,
            ),
        )
        assert narrow_full_ids.status.unobserved_sources_omitted is False
        assert narrow_full_ids.items == (collapsed,), target_ref

        narrow_short_ids = service_playbill_next(
            instance,
            request=NextRequest(
                ref=target_ref,
                evaluation_time=now,
                access_profile=_ACCESS,
                workspace_observation=_defective_obs(observed_source_ids=("ws.shared_doc",)),
                full_ids=False,
            ),
        )
        assert len(narrow_short_ids.items) == 1, target_ref
        assert narrow_short_ids.items[0].item_id == collapsed.item_id, target_ref

    # Every affected Claim and Subject is carried in related_identities in deterministic byte order.
    expected_identities = {
        f"Claim:{claim_wi1}",
        f"Claim:{claim_wi2}",
        f"Subject:{KIND}/wi-1",
        f"Subject:{KIND}/wi-2",
    }
    assert expected_identities <= set(collapsed.related_identities)
    assert collapsed.related_identities == tuple(
        sorted(collapsed.related_identities, key=lambda item: item.encode("utf-8"))
    )

    # Unrelated Subject wi-3 (citing ws.other_doc) must not match the collapsed ws.shared_doc row.
    unrelated = service_playbill_next(
        instance,
        request=NextRequest(
            ref=f"{KIND}/wi-3",
            evaluation_time=now,
            access_profile=_ACCESS,
            workspace_observation=_defective_obs(observed_source_ids=("ws.other_doc",)),
            full_ids=True,
        ),
    )
    assert unrelated.items == ()

    # Determinism, delta, and lease coherence on the collapsed row.
    first_wi1 = service_playbill_next(
        instance,
        request=NextRequest(
            ref=f"{KIND}/wi-1",
            evaluation_time=now,
            access_profile=_ACCESS,
            workspace_observation=_defective_obs(observed_source_ids=("ws.shared_doc",)),
            full_ids=True,
        ),
    )
    repeat = service_playbill_next(
        instance,
        request=NextRequest(
            ref=f"{KIND}/wi-1",
            evaluation_time=now,
            access_profile=_ACCESS,
            workspace_observation=_defective_obs(observed_source_ids=("ws.shared_doc",)),
            since_result_digest=first_wi1.result_digest,
            full_ids=True,
        ),
    )
    assert repeat.delta_since == first_wi1.result_digest
    assert repeat.items == () and repeat.removed_item_ids == ()

    service_work_lease(
        instance,
        action="claim",
        item_id=collapsed.item_id,
        principal_id="owner",
        ttl_seconds=300,
    )
    for target_ref in (f"{KIND}/wi-1", f"{KIND}/wi-2"):
        hidden = service_playbill_next(
            instance,
            request=NextRequest(
                ref=target_ref,
                evaluation_time=now,
                access_profile=_ACCESS,
                workspace_observation=_defective_obs(observed_source_ids=("ws.shared_doc",)),
                full_ids=True,
            ),
        )
        assert hidden.items == ()
        assert hidden.leased_count == 1
        shown = service_playbill_next(
            instance,
            request=NextRequest(
                ref=target_ref,
                evaluation_time=now,
                access_profile=_ACCESS,
                workspace_observation=_defective_obs(observed_source_ids=("ws.shared_doc",)),
                include_claimed=True,
                full_ids=True,
            ),
        )
        assert len(shown.items) == 1
        assert shown.items[0].item_id == collapsed.item_id
        assert shown.items[0].lease is not None

    # Adding a 3rd Claim citing ws.shared_doc updates the group and item_id while staying one row.
    third = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Add 3rd citation to ws.shared_doc.",
                "full_ids": True,
                "changes": [
                    {
                        "op": "add",
                        "subject": f"{KIND}/wi-4",
                        "field": "note",
                        "value": "gamma",
                        "evidence": _obs("shared.md#CLAUSE_GAMMA"),
                    }
                ],
            }
        ),
        caller=caller(),
    )
    assert third.status == "accepted", third
    claim_wi4 = third.changes[0].claim
    assert claim_wi4 is not None
    now2 = now + timedelta(minutes=1)
    next_facts.catch_up(instance, now=now2)

    full_after = service_playbill_next(
        instance,
        request=NextRequest(
            evaluation_time=now2,
            access_profile=_ACCESS,
            workspace_observation=_defective_obs(),
            include_claimed=True,
            full_ids=True,
        ),
    )
    assert len(full_after.items) == 1
    (collapsed_after,) = full_after.items
    assert collapsed_after.detail["collapsed_citation_count"] == 3  # type: ignore[index]
    assert collapsed_after.item_id != collapsed.item_id
    assert {
        f"Claim:{claim_wi1}",
        f"Claim:{claim_wi2}",
        f"Claim:{claim_wi4}",
        f"Subject:{KIND}/wi-1",
        f"Subject:{KIND}/wi-2",
        f"Subject:{KIND}/wi-4",
    } <= set(collapsed_after.related_identities)
    narrow_wi4 = service_playbill_next(
        instance,
        request=NextRequest(
            ref=f"{KIND}/wi-4",
            evaluation_time=now2,
            access_profile=_ACCESS,
            workspace_observation=_defective_obs(observed_source_ids=("ws.shared_doc",)),
            full_ids=True,
        ),
    )
    assert narrow_wi4.items == (collapsed_after,)
