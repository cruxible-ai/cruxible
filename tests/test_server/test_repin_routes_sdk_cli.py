"""End-to-end HTTP route, permission, SDK (`cx.repin`), and CLI (`cruxible repin`) tests."""

from __future__ import annotations

import base64
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from cruxible_client import CruxibleClient
from cruxible_client.authoring.sdk_types import ClaimRef
from cruxible_client.contracts.authoring.models import (
    AuthoringClaimStatement,
    ChangeSetAuthoringPayload,
    ClaimAuthoringPayload,
    SelfSourceBody,
)
from cruxible_client.contracts.claims import (
    BASED_ON_CLAIM_PIN_ROLE,
    claim_artifact_digest,
    claim_path,
    parse_claim,
)
from cruxible_client.contracts.errors import WriteRefusalError
from cruxible_client.contracts.repin import RepinRequest
from cruxible_client.contracts.write import FileEvidence, SlotRef
from cruxible_core.authoring.coordinator import AuthoringIntentCoordinator
from cruxible_core.cli.main import cli
from cruxible_core.proposals.proposals import AuthenticatedActor
from cruxible_core.runtime.permissions import (
    PermissionMode,
    request_permission_scope,
    reset_permissions,
)
from cruxible_core.runtime.playbill_manager import get_playbill_manager
from cruxible_core.service.authoring.documents import service_activate_playbill_proposal
from tests.core_support._write_support import KIND
from tests.test_server.test_doc_writes import _context


def _owner_actor(instance: Any) -> AuthenticatedActor:
    principals = instance.trust_root.principals
    return AuthenticatedActor(actor_id=principals[0].principal_id)


def _revise_meaning_preserving(instance: Any, claim_id: str, *, note: str = "v2") -> str:
    """Create a meaning-preserving revision of a live Claim (same value/meaning, fresh backing)."""
    actor = _owner_actor(instance)
    bare = claim_id.removeprefix("Claim:")
    tree = instance.tree_at(instance.accepted_coordinate().git_oid)
    old = parse_claim(tree[claim_path(bare)], path=claim_path(bare))
    body = f"Meaning-preserving review: {note}".encode()
    coord = AuthoringIntentCoordinator.for_instance(instance)
    ts = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    view = coord.create(
        actor=actor,
        payload=ChangeSetAuthoringPayload(
            members=(
                ClaimAuthoringPayload(
                    statement=AuthoringClaimStatement(
                        subject=old.statement.subject,
                        predicate=old.statement.predicate,
                        qualifier=old.statement.qualifier,
                        object=old.statement.object,
                        role=old.statement.role,
                    ),
                    rationale=f"Re-assert {note}.",
                    source=SelfSourceBody(content_base64=base64.b64encode(body).decode("ascii")),
                    revises=bare,
                ),
            ),
            rationale=f"Re-assert {note}.",
        ),
        canonical_timestamp=ts,
    )
    sub = coord.submit(view.intent.intent_id, actor=actor)
    assert sub.status.proposal_id is not None
    receipt = service_activate_playbill_proposal(
        instance, proposal_id=sub.status.proposal_id, activated_by=actor.actor_id
    )
    assert getattr(receipt, "status", None) == "accepted"
    new_tree = instance.tree_at(instance.accepted_coordinate().git_oid)
    return claim_artifact_digest(
        parse_claim(new_tree[claim_path(bare)], path=claim_path(bare))
    ).tagged


def _based_on_map(instance: Any, claim_id: str) -> dict[str, str]:
    bare = claim_id.removeprefix("Claim:")
    tree = instance.tree_at(instance.accepted_coordinate().git_oid)
    claim = parse_claim(tree[claim_path(bare)], path=claim_path(bare))
    return {
        pin.target.name: pin.artifact_digest
        for pin in claim.pins
        if pin.role == BASED_ON_CLAIM_PIN_ROLE
    }


def _full_claim_id(instance: Any, short_or_full: str) -> str:
    bare = short_or_full.removeprefix("Claim:")
    if len(bare) == 36:
        return bare
    tree = instance.tree_at(instance.accepted_coordinate().git_oid)
    prefix = f"claims/{bare[4:6]}/{bare}"
    matches = [p for p in tree if p.startswith(prefix) and p.endswith(".json")]
    assert len(matches) == 1, matches
    return parse_claim(tree[matches[0]], path=matches[0]).identity.name


def test_sdk_repin_end_to_end_diamond_value_changed_and_propose_only(
    playbill_http: tuple[Any, str, Path],
    tmp_path: Path,
) -> None:
    cx, instance, _workspace = _context(playbill_http, tmp_path)

    # Seed diamond: A -> B -> D and A -> C -> D using wi-1, wi-2, and two new items.
    w_a = cx.set(f"{KIND}/wi-1", "status", "ready", because="Initial upstream A.")
    a_id = _full_claim_id(instance, w_a.changes[0].claim or "")
    w_b = cx.set(
        f"{KIND}/wi-2", "status", "ready", based_on=[a_id], because="Branch B depends on A."
    )
    b_id = _full_claim_id(instance, w_b.changes[0].claim or "")
    batch_builder = cx.changes(because="Create branch C and join D.")
    batch_builder.create(KIND, key="wi-3")
    batch_builder.create(KIND, key="wi-4")
    batch = batch_builder.write()
    assert batch.status == "accepted"
    w_c = cx.set(
        f"{KIND}/wi-3", "status", "ready", based_on=[a_id], because="Branch C depends on A."
    )
    c_id = _full_claim_id(instance, w_c.changes[0].claim or "")
    w_d = cx.set(
        f"{KIND}/wi-4",
        "status",
        "ready",
        based_on=[b_id, c_id],
        because="Join D depends on B and C.",
    )
    d_id = _full_claim_id(instance, w_d.changes[0].claim or "")

    # 1. Meaning-preserving revision of A -> dry-run preview writes nothing.
    a_v2 = _revise_meaning_preserving(instance, a_id, note="v2")
    head_before = instance.accepted_coordinate().git_oid
    cx.refresh()
    preview = cx.repin(all_stale=True, because="Preview diamond repin.", dry_run=True)
    assert preview.status == "would_accept"
    assert instance.accepted_coordinate().git_oid == head_before
    assert len(preview.closure) == 3
    assert preview.summary.repinned == 3
    assert preview.summary.blocked == 0
    assert preview.next is not None

    # 2. Commit atomic diamond closure in one write.
    done = cx.repin(all_stale=True, because="Repin unchanged diamond.")
    assert done.status == "accepted"
    assert len(done.repinned) == 3
    assert _based_on_map(instance, b_id) == {a_id: a_v2}
    assert _based_on_map(instance, c_id) == {a_id: a_v2}
    b_v2 = claim_artifact_digest(
        parse_claim(
            instance.tree_at(instance.accepted_coordinate().git_oid)[claim_path(b_id)],
            path=claim_path(b_id),
        )
    ).tagged
    c_v2 = claim_artifact_digest(
        parse_claim(
            instance.tree_at(instance.accepted_coordinate().git_oid)[claim_path(c_id)],
            path=claim_path(c_id),
        )
    ).tagged
    assert _based_on_map(instance, d_id) == {b_id: b_v2, c_id: c_v2}

    # 3. Retry immediately yields unchanged with zero writes.
    head_after = instance.accepted_coordinate().git_oid
    retry = cx.repin(all_stale=True, because="Retry after repin.")
    assert retry.status == "unchanged"
    assert retry.repinned == ()
    assert instance.accepted_coordinate().git_oid == head_after

    # 4. Canonical value change on A -> blocked under all_stale, refused on whole Subject,
    #    accepted with allow_value_changed=True on unambiguous ClaimRef / SlotRef.
    cx.set(f"{KIND}/wi-1", "status", "blocked", because="Change upstream value.")
    blocked_bulk = cx.repin(all_stale=True, because="Bulk skips value_changed.")
    assert blocked_bulk.status == "unchanged"
    assert blocked_bulk.summary.blocked == 3

    with pytest.raises(WriteRefusalError) as whole_err:
        cx.repin(
            f"{KIND}/wi-2",
            allow_value_changed=True,
            because="Whole subject must refuse.",
        )
    assert whole_err.value.error_code == "cruxible.repin.value_changed_requires_claim_target"
    assert whole_err.value.outcome is not None
    assert whole_err.value.outcome.refused

    # Propose-only with accept="never" using ClaimRef + SlotRef.
    proposed = cx.repin(
        [
            ClaimRef(address=b_id, coordinate=cx.coordinate),
            SlotRef(subject=f"{KIND}/wi-3", field="status"),
        ],
        allow_value_changed=True,
        because="Propose reviewed repin.",
        accept="never",
    )
    assert proposed.status == "awaiting_approval"
    assert proposed.proposal is not None

    # Accept the reviewed repin for B and C (propagates to D atomically).
    reviewed = cx.repin(
        [
            ClaimRef(address=b_id, coordinate=cx.coordinate),
            SlotRef(subject=f"{KIND}/wi-3", field="status"),
        ],
        allow_value_changed=True,
        because="Reviewed value change accepted.",
    )
    assert reviewed.status == "accepted"
    assert len(reviewed.repinned) == 3


def test_cli_repin_end_to_end_json_human_and_refusals(
    playbill_http: tuple[Any, str, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cx, instance, workspace = _context(playbill_http, tmp_path)
    http, instance_id, _ = playbill_http

    w_up = cx.set(f"{KIND}/wi-1", "status", "ready", because="Seed upstream.")
    up_id = _full_claim_id(instance, w_up.changes[0].claim or "")
    w_down = cx.set(f"{KIND}/wi-2", "status", "ready", based_on=[up_id], because="Seed dependent.")
    down_id = _full_claim_id(instance, w_down.changes[0].claim or "")
    _revise_meaning_preserving(instance, up_id, note="cli-v2")

    transport = CruxibleClient(base_url="http://cruxible")
    transport._client = http  # type: ignore[assignment]
    monkeypatch.setattr("cruxible_core.cli.commands._common._get_client", lambda: transport)
    monkeypatch.setenv("CRUXIBLE_CLI_CONTEXT_PATH", str(tmp_path / "cli-context.json"))
    monkeypatch.chdir(workspace)
    runner = CliRunner()
    prefix = ["--server-url", "http://cruxible", "--instance-id", instance_id]

    # 1. --help renders cleanly.
    help_res = runner.invoke(cli, ["repin", "--help"])
    assert help_res.exit_code == 0, help_res.output
    assert "--all-unchanged" in help_res.output
    assert "--from-upstream" in help_res.output
    assert "--allow-value-changed" in help_res.output

    # 2. Dry-run JSON via --from-upstream.
    dry_res = runner.invoke(
        cli,
        [
            *prefix,
            "repin",
            "--from-upstream",
            up_id,
            "--because",
            "Dry run repin.",
            "--dry-run",
            "--json",
        ],
    )
    assert dry_res.exit_code == 0, dry_res.output
    dry_data = json.loads(dry_res.stdout)
    assert dry_data["status"] == "would_accept"
    assert dry_data["summary"]["repinned"] == 1

    # 3. Live human-mode repin via --all-unchanged.
    live_res = runner.invoke(
        cli,
        [*prefix, "repin", "--all-unchanged", "--because", "Commit repin."],
    )
    assert live_res.exit_code == 0, live_res.output
    assert "accepted at" in live_res.output
    assert "repin " in live_res.output

    # 4. Retry yields unchanged with zero writes.
    retry_res = runner.invoke(
        cli,
        [*prefix, "repin", "--all-unchanged", "--because", "Retry.", "--json"],
    )
    assert retry_res.exit_code == 0, retry_res.output
    assert json.loads(retry_res.stdout)["status"] == "unchanged"

    # 5. Value change refused on whole Subject with exit code 1, accepted on explicit Claim ID.
    cx.refresh()
    cx.set(f"{KIND}/wi-1", "status", "blocked", because="Move upstream value.")
    refused_res = runner.invoke(
        cli,
        [
            *prefix,
            "repin",
            f"{KIND}/wi-2",
            "--allow-value-changed",
            "--because",
            "Must refuse subject expansion.",
            "--json",
        ],
    )
    assert refused_res.exit_code == 1
    refused_data = json.loads(refused_res.stdout)
    assert refused_data["status"] == "refused"
    assert refused_data["refusal"]["code"] == "cruxible.repin.value_changed_requires_claim_target"

    ok_res = runner.invoke(
        cli,
        [
            *prefix,
            "repin",
            down_id,
            "--allow-value-changed",
            "--because",
            "Reviewed explicit repin.",
            "--json",
            "--full-ids",
        ],
    )
    assert ok_res.exit_code == 0, ok_res.output
    ok_data = json.loads(ok_res.stdout)
    assert ok_data["status"] == "accepted"
    assert ok_data["repinned"][0]["claim"] == down_id


def test_repin_http_route_enforces_permission_tiers(
    playbill_http: tuple[Any, str, Path],
    tmp_path: Path,
) -> None:
    cx, instance, _workspace = _context(playbill_http, tmp_path)
    http, instance_id, _ = playbill_http

    w_up = cx.set(f"{KIND}/wi-1", "status", "ready", because="Seed upstream.")
    up_id = _full_claim_id(instance, w_up.changes[0].claim or "")
    cx.set(f"{KIND}/wi-2", "status", "ready", based_on=[up_id], because="Seed dependent.")
    _revise_meaning_preserving(instance, up_id, note="perm-v2")

    # 1. READ_ONLY is refused with HTTP 403.
    with request_permission_scope(PermissionMode.READ_ONLY):
        resp = http.post(
            f"/api/v1/{instance_id}/repin",
            json={"all_stale": True, "because": "Read only should fail."},
        )
        assert resp.status_code == 403, resp.text

    # 2. GOVERNED_WRITE can propose (awaiting_approval) but cannot activate directly.
    with request_permission_scope(PermissionMode.GOVERNED_WRITE):
        resp = http.post(
            f"/api/v1/{instance_id}/repin",
            json={"all_stale": True, "because": "Governed write proposes."},
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["status"] == "awaiting_approval"
        assert data["proposal"] is not None
        assert data["approval"]["reason"] == "activation_not_permitted"

    # 3. Default ADMIN tier accepts directly (also verify manager lookup matches).
    assert get_playbill_manager().get(instance_id) is instance
    resp = http.post(
        f"/api/v1/{instance_id}/repin",
        json={"all_stale": True, "because": "Admin activates."},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "accepted"
    reset_permissions()


def _define_workspace_backed_field(instance: Any, field: str) -> None:
    """Register a ClaimType on KIND admitting own-words and workspace file citations."""
    from cruxible_client.authoring.inputs import (
        ChangeSetInput,
        ClaimTypeInput,
        lower_authoring_input,
    )
    from cruxible_client.contracts.artifacts import ArtifactRef
    from cruxible_client.contracts.captures import COORDINATOR_SELF_SOURCE_CAPTURE_CONTRACT
    from cruxible_client.contracts.policies import (
        CAPTURE_CONTRACT_REF_ROLE,
        ClaimEvidenceAdmissionPolicy,
        ClaimEvidenceAdmissionRule,
    )
    from tests.core_support._identity_support import identity_claim_type

    actor = _owner_actor(instance)
    ct = identity_claim_type(
        field,
        value_type={"type": "string"},
        canonical_form=None,
        predicate=f"{KIND}.{field}",
        subject_kinds=(KIND,),
    ).model_copy(
        update={
            "evidence_admission_policy": ClaimEvidenceAdmissionPolicy(
                rules=(
                    ClaimEvidenceAdmissionRule(
                        rule_id="self-or-workspace",
                        claim_roles=("observation",),
                        capture_contracts=(
                            ArtifactRef(
                                role=CAPTURE_CONTRACT_REF_ROLE,
                                target=COORDINATOR_SELF_SOURCE_CAPTURE_CONTRACT.identity,
                            ),
                        ),
                        capture_contract_families=("workspace_file",),
                        admission="direct",
                        subject_binding="exact_claim_subject",
                    ),
                )
            )
        }
    )
    coord = AuthoringIntentCoordinator.for_instance(instance)
    ts = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    view = coord.create(
        actor=actor,
        payload=lower_authoring_input(
            ChangeSetInput(
                kind="change_set",
                rationale=f"Add workspace-backed field {field}.",
                members=(ClaimTypeInput(kind="claim_type", claim_type=ct),),
            )
        ),
        canonical_timestamp=ts,
    )
    sub = coord.submit(view.intent.intent_id, actor=actor)
    assert sub.status.proposal_id is not None
    receipt = service_activate_playbill_proposal(
        instance, proposal_id=sub.status.proposal_id, activated_by=actor.actor_id
    )
    assert getattr(receipt, "status", None) == "accepted"


def test_finding5_workspace_file_anchor_drift_refuses_repin_across_sdk_cli_and_http(
    playbill_http: tuple[Any, str, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding #5: drifted or unobserved workspace citations refuse repin even with live CAS."""

    cx, instance, workspace = _context(playbill_http, tmp_path)
    http, instance_id, _ = playbill_http
    _define_workspace_backed_field(instance, "ws_note")
    cx.refresh()

    policy_file = workspace / "docs" / "policy.md"
    policy_file.parent.mkdir(parents=True, exist_ok=True)
    original_bytes = b"# Policy\nRule: status must remain ready.\nFooter line.\n"
    policy_file.write_bytes(original_bytes)

    w_up = cx.set(f"{KIND}/wi-1", "status", "ready", because="Seed upstream.")
    up_id = _full_claim_id(instance, w_up.changes[0].claim or "")
    w_down = cx.set(
        f"{KIND}/wi-2",
        "ws_note",
        "ready-policy",
        based_on=[up_id],
        evidence=FileEvidence.from_lines("docs/policy.md", 1, 2),
        because="Seed workspace-cited dependent.",
    )
    down_id = _full_claim_id(instance, w_down.changes[0].claim or "")
    _revise_meaning_preserving(instance, up_id, note="ws-drift-v2")
    cx.refresh()

    transport = CruxibleClient(base_url="http://cruxible")
    transport._client = http  # type: ignore[assignment]
    monkeypatch.setattr("cruxible_core.cli.commands._common._get_client", lambda: transport)
    monkeypatch.setenv("CRUXIBLE_CLI_CONTEXT_PATH", str(tmp_path / "cli-context.json"))
    monkeypatch.chdir(workspace)
    runner = CliRunner()
    prefix = ["--server-url", "http://cruxible", "--instance-id", instance_id]

    # 1. With unmodified workspace file, SDK and CLI dry-run both verify current bytes and pass.
    ok_preview = cx.repin(targets=[down_id], because="Verify current workspace file.", dry_run=True)
    assert ok_preview.status == "would_accept"
    assert ok_preview.summary.repinned == 1
    assert ok_preview.summary.blocked == 0

    cli_ok = runner.invoke(
        cli,
        [*prefix, "repin", down_id, "--because", "CLI verify current.", "--dry-run", "--json"],
    )
    assert cli_ok.exit_code == 0, cli_ok.output
    assert json.loads(cli_ok.stdout)["status"] == "would_accept"

    # 2. Direct HTTP repin without workspace_observation cannot establish workspace evidence.
    no_obs = transport.repin(
        instance_id,
        request=RepinRequest(targets=(down_id,), because="No workspace observation.", dry_run=True),
    )
    assert no_obs.refused
    assert no_obs.refusal is not None
    assert no_obs.refusal.code == "cruxible.repin.citation_drifted"
    assert no_obs.blocked[0].reason == "citation_drifted"

    # 3. Malformed workspace_observation refuses cleanly with workspace_observation_invalid.
    bad_obs = transport.repin(
        instance_id,
        request=RepinRequest(
            targets=(down_id,),
            because="Malformed observation.",
            dry_run=True,
            workspace_observation={"tag": "not-valid-observation"},
        ),
    )
    assert bad_obs.refused
    assert bad_obs.refusal is not None
    assert bad_obs.refusal.code == "cruxible.repin.workspace_observation_invalid"

    # 4. Edit the cited lines on disk while the retained Capture in CAS stays completely intact.
    policy_file.write_bytes(b"# Policy\nRule: status changed to blocked.\nFooter line.\n")
    with pytest.raises(WriteRefusalError) as sdk_drifted:
        cx.repin(targets=[down_id], because="Must refuse drifted workspace anchor.")
    assert sdk_drifted.value.outcome.refusal is not None
    assert sdk_drifted.value.outcome.refusal.code == "cruxible.repin.citation_drifted"
    assert sdk_drifted.value.outcome.blocked[0].reason == "citation_drifted"

    bulk_drifted = cx.repin(all_stale=True, because="Bulk skips drifted workspace citation.")
    assert bulk_drifted.status == "unchanged"
    assert bulk_drifted.summary.repinned == 0
    assert bulk_drifted.summary.blocked == 1
    assert bulk_drifted.blocked[0].reason == "citation_drifted"

    cli_drifted = runner.invoke(
        cli,
        [*prefix, "repin", down_id, "--because", "CLI must refuse drifted file.", "--json"],
    )
    assert cli_drifted.exit_code == 1
    cli_drifted_data = json.loads(cli_drifted.stdout)
    assert cli_drifted_data["status"] == "refused"
    assert cli_drifted_data["refusal"]["code"] == "cruxible.repin.citation_drifted"

    # 5. Deleting the cited file on disk also refuses repin.
    policy_file.unlink()
    with pytest.raises(WriteRefusalError) as sdk_gone:
        cx.repin(targets=[down_id], because="Must refuse deleted workspace file.")
    assert sdk_gone.value.outcome.refusal is not None
    assert sdk_gone.value.outcome.refusal.code == "cruxible.repin.citation_drifted"

    # 6. Restoring exact cited bytes allows repin to succeed cleanly.
    policy_file.write_bytes(original_bytes)
    accepted = cx.repin(targets=[down_id], because="Workspace bytes restored.")
    assert accepted.status == "accepted"
    assert accepted.summary.repinned == 1


def test_finding5_upstream_workspace_citation_drift_blocks_repin(
    playbill_http: tuple[Any, str, Path],
    tmp_path: Path,
) -> None:
    """Finding #5: drifted workspace citation on an upstream Claim routes edge to unverified."""

    cx, instance, workspace = _context(playbill_http, tmp_path)
    _define_workspace_backed_field(instance, "ws_note")
    cx.refresh()

    up_file = workspace / "docs" / "upstream.md"
    up_file.parent.mkdir(parents=True, exist_ok=True)
    up_file.write_bytes(b"Upstream spec v1.\nLine two.\n")

    w_up = cx.set(
        f"{KIND}/wi-1",
        "ws_note",
        "spec-v1",
        evidence=FileEvidence.from_lines("docs/upstream.md", 1, 2),
        because="Seed workspace-cited upstream.",
    )
    up_id = _full_claim_id(instance, w_up.changes[0].claim or "")
    w_down = cx.set(
        f"{KIND}/wi-2",
        "status",
        "ready",
        based_on=[up_id],
        because="Seed self-sourced downstream.",
    )
    down_id = _full_claim_id(instance, w_down.changes[0].claim or "")

    # Update up_id to a fresh revision citing up_file (still matching on disk right now).
    cx.set(
        f"{KIND}/wi-1",
        "ws_note",
        "spec-v2",
        evidence=FileEvidence.from_lines("docs/upstream.md", 1, 2),
        because="Move upstream citing workspace file.",
    )
    cx.refresh()

    # Now drift docs/upstream.md on disk!
    up_file.write_bytes(b"Upstream spec DRIFTED.\nLine two.\n")
    with pytest.raises(WriteRefusalError) as refused:
        cx.repin(
            targets=[down_id],
            allow_value_changed=True,
            because="Upstream workspace file drifted.",
        )
    assert refused.value.outcome.refusal is not None
    assert refused.value.outcome.blocked[0].reason == "retired_or_unverified"
    assert refused.value.outcome.blocked[0].edges[0].reason == "upstream_workspace_citation_drifted"


def test_finding5_pending_workspace_repin_refuses_settlement_after_file_drift_or_delete(
    playbill_http: tuple[Any, str, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Residual #5: pending workspace-backed repin refuses settlement after file edit or delete."""

    from cruxible_client.authoring.signing import LocalEd25519ApprovalSigner
    from cruxible_client.contracts.attestations import ApprovalStatement
    from cruxible_client.contracts.errors import ProposalStale
    from cruxible_core.service.evidence.evidence import BodyAccessContext
    from cruxible_core.service.proposals.review import service_prepare_playbill_approval

    http, instance_id, reviewer_key_path = playbill_http
    cx, instance, workspace = _context(playbill_http, tmp_path)
    _define_workspace_backed_field(instance, "ws_note")
    cx.refresh()

    policy_file = workspace / "docs" / "settle_policy.md"
    policy_file.parent.mkdir(parents=True, exist_ok=True)
    original_bytes = b"# Settlement Policy\nRule: stay anchored.\nFooter.\n"
    policy_file.write_bytes(original_bytes)

    w_up = cx.set(f"{KIND}/wi-1", "status", "ready", because="Seed upstream.")
    up_id = _full_claim_id(instance, w_up.changes[0].claim or "")
    w_down = cx.set(
        f"{KIND}/wi-2",
        "ws_note",
        "anchored-at-settle",
        evidence=FileEvidence.from_lines("docs/settle_policy.md", 1, 2),
        based_on=[up_id],
        because="Seed workspace-backed downstream.",
    )
    down_id = _full_claim_id(instance, w_down.changes[0].claim or "")
    _revise_meaning_preserving(instance, up_id, note="meaning-preserving-v2")
    cx.refresh()

    reviewer_record = next(
        p for p in instance.trust_root.principals if p.principal_id == "reviewer"
    )
    reviewer_signer = LocalEd25519ApprovalSigner.open(
        signer_id="reviewer",
        private_key_path=reviewer_key_path,
        expected_public_key=reviewer_record.public_key,
        forbidden_roots=(workspace, instance.root),
    )

    transport = CruxibleClient(base_url="http://cruxible")
    transport._client = http  # type: ignore[assignment]
    cx_reviewer = cx

    # Plan two pending workspace-backed repin proposals (accept="never") while file is clean.
    pending_approve = cx.repin(
        targets=[down_id],
        accept="never",
        because="Repin for approval drift check.",
    )
    assert pending_approve.status == "awaiting_approval" and pending_approve.proposal is not None
    pid_approve = pending_approve.proposal.proposal_id

    pending_activate = cx.repin(
        targets=[down_id],
        accept="never",
        because="Repin for activation drift check.",
    )
    assert pending_activate.status == "awaiting_approval" and pending_activate.proposal is not None
    pid_activate = pending_activate.proposal.proposal_id

    # Hold approval on pending_activate while file is still clean.
    rev_activate = cx_reviewer.proposal(pid_activate).review()
    held = cx_reviewer.proposal(pid_activate).approve(
        signer=reviewer_signer, reviewed=rev_activate, hold=True
    )
    assert getattr(held, "not_activated", None) == "held"

    head_before = instance.accepted_coordinate().git_oid

    # 1. Raw HTTP approval and activation WITHOUT workspace_observation must fail closed
    # and report required_workspace_sources.
    challenge = service_prepare_playbill_approval(
        instance,
        proposal_id=pid_approve,
        signer_id="reviewer",
        access=BodyAccessContext(principal_id="reviewer"),
    )
    raw_attestation = reviewer_signer.sign(ApprovalStatement.model_validate(challenge.statement))
    with pytest.raises(ProposalStale) as raw_app_exc:
        transport.submit_approval(
            instance_id,
            pid_approve,
            attestation=raw_attestation.model_dump(mode="json"),
        )
    assert raw_app_exc.value.reason == "cruxible.repin.workspace_observation_required"
    assert raw_app_exc.value.required_workspace_sources
    assert instance.accepted_coordinate().git_oid == head_before

    with pytest.raises(ProposalStale) as raw_act_exc:
        transport.activate_proposal(instance_id, pid_activate)
    assert raw_act_exc.value.reason == "cruxible.repin.workspace_observation_required"
    assert raw_act_exc.value.required_workspace_sources
    assert instance.accepted_coordinate().git_oid == head_before

    # 2. Edit the cited workspace file AFTER planning and BEFORE approval / activation!
    policy_file.write_bytes(b"# Settlement Policy\nRule: EDITED AFTER PLANNING.\nFooter.\n")

    rev_approve = cx_reviewer.proposal(pid_approve).review()
    with pytest.raises(ProposalStale) as sdk_app_drift:
        cx_reviewer.proposal(pid_approve).approve(signer=reviewer_signer, reviewed=rev_approve)
    assert sdk_app_drift.value.reason == "cruxible.repin.citation_drifted"
    assert instance.accepted_coordinate().git_oid == head_before

    with pytest.raises(ProposalStale) as sdk_act_drift:
        cx_reviewer.activate(pid_activate)
    assert sdk_act_drift.value.reason == "cruxible.repin.citation_drifted"
    assert instance.accepted_coordinate().git_oid == head_before

    # CLI proposal approve and proposal activate must ALSO refuse drifted workspace file.
    monkeypatch.setattr("cruxible_core.cli.commands._common._get_client", lambda: transport)
    monkeypatch.setenv("CRUXIBLE_CLI_CONTEXT_PATH", str(tmp_path / "cli-context.json"))
    monkeypatch.setenv("CRUXIBLE_APPROVAL_KEY_DIR", str(reviewer_key_path.parent))
    monkeypatch.chdir(workspace)
    runner = CliRunner()
    prefix = ["--server-url", "http://cruxible", "--instance-id", instance_id]

    cli_act_drift = runner.invoke(cli, [*prefix, "proposal", "activate", pid_activate, "--json"])
    assert cli_act_drift.exit_code != 0
    assert instance.accepted_coordinate().git_oid == head_before

    cli_app_drift = runner.invoke(
        cli,
        [*prefix, "proposal", "approve", pid_approve, "--signer-id", "reviewer", "--yes", "--json"],
    )
    assert cli_app_drift.exit_code != 0
    assert instance.accepted_coordinate().git_oid == head_before

    # 3. Delete the cited workspace file AFTER planning: both SDK approve and activate refuse.
    policy_file.unlink()
    with pytest.raises(ProposalStale) as sdk_app_del:
        cx_reviewer.proposal(pid_approve).approve(signer=reviewer_signer, reviewed=rev_approve)
    assert sdk_app_del.value.reason == "cruxible.repin.citation_drifted"
    assert instance.accepted_coordinate().git_oid == head_before

    with pytest.raises(ProposalStale) as sdk_act_del:
        cx_reviewer.activate(pid_activate)
    assert sdk_act_del.value.reason == "cruxible.repin.citation_drifted"
    assert instance.accepted_coordinate().git_oid == head_before

    # 4. Restore exact cited bytes: activation of the held proposal succeeds cleanly!
    policy_file.write_bytes(original_bytes)
    settled = cx_reviewer.activate(pid_activate)
    assert getattr(settled, "status", None) == "accepted"
    assert instance.accepted_coordinate().git_oid != head_before


def test_finding6_targeted_repin_observes_only_affected_workspace_sources_across_two_sizes(
    playbill_http: tuple[Any, str, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Residual #6: targeted SDK repin reads O(affected) workspace sources at N=2 vs N=20."""

    from cruxible_client.authoring import workspace as workspace_mod

    cx, instance, workspace = _context(playbill_http, tmp_path)
    _define_workspace_backed_field(instance, "ws_note")
    cx.refresh()

    # Seed one non-workspace pair and one workspace-backed pair.
    target_file = workspace / "docs" / "target_only.md"
    target_file.parent.mkdir(parents=True, exist_ok=True)
    target_file.write_bytes(b"Target line one.\nTarget line two.\n")

    w_up_plain = cx.set(f"{KIND}/wi-1", "status", "ready", because="Plain upstream.")
    up_plain = _full_claim_id(instance, w_up_plain.changes[0].claim or "")
    w_down_plain = cx.set(
        f"{KIND}/wi-2",
        "status",
        "ready",
        based_on=[up_plain],
        because="Plain downstream.",
    )
    down_plain = _full_claim_id(instance, w_down_plain.changes[0].claim or "")

    w_down_ws = cx.set(
        f"{KIND}/wi-2",
        "ws_note",
        "target-ws",
        evidence=FileEvidence.from_lines("docs/target_only.md", 1, 2),
        based_on=[up_plain],
        because="Workspace-backed downstream.",
    )
    down_ws = _full_claim_id(instance, w_down_ws.changes[0].claim or "")

    # Helper to add unrelated workspace-cited Claims on distinct files.
    def _add_unrelated_workspace_claims(start_idx: int, end_idx: int) -> None:
        for idx in range(start_idx, end_idx):
            rel = f"docs/unrelated_{idx}.md"
            path = workspace / rel
            path.write_bytes(f"Unrelated doc {idx} line 1.\nLine 2.\n".encode())
            cx.set(
                f"{KIND}/wi-1",
                "ws_note",
                f"unrelated-val-{idx}",
                evidence=FileEvidence.from_lines(rel, 1, 2),
                contend=(idx > 0),
                because=f"Unrelated workspace claim {idx}.",
            )

    def _measure_targeted() -> dict[str, int]:
        list_calls = 0
        file_reads = 0
        coverage_obs = 0
        orig_list = cx._client.list_sources
        orig_read = workspace_mod.read_projection_source
        orig_cov = cx._client.resolve_coverage

        def _count_list(*args: Any, **kwargs: Any) -> Any:
            nonlocal list_calls
            list_calls += 1
            return orig_list(*args, **kwargs)

        def _count_read(path: Path) -> bytes:
            nonlocal file_reads
            file_reads += 1
            return orig_read(path)

        def _count_cov(*args: Any, **kwargs: Any) -> Any:
            nonlocal coverage_obs
            obs = kwargs.get("observations")
            if obs is not None:
                coverage_obs += len(obs)
            return orig_cov(*args, **kwargs)

        monkeypatch.setattr(cx._client, "list_sources", _count_list)
        monkeypatch.setattr(workspace_mod, "read_projection_source", _count_read)
        monkeypatch.setattr(cx._client, "resolve_coverage", _count_cov)

        # 1. Targeted non-workspace repin dry-run: zero workspace I/O.
        plain_out = cx.repin(targets=[down_plain], because="Plain dry-run.", dry_run=True)
        assert plain_out.status == "would_accept"
        plain_list, plain_reads, plain_cov = list_calls, file_reads, coverage_obs

        # 2. Targeted workspace-backed repin dry-run: strictly O(1) affected source.
        list_calls = file_reads = coverage_obs = 0
        ws_out = cx.repin(targets=[down_ws], because="Workspace dry-run.", dry_run=True)
        assert ws_out.status == "would_accept"
        monkeypatch.undo()
        return {
            "plain_list": plain_list,
            "plain_reads": plain_reads,
            "plain_cov": plain_cov,
            "ws_list": list_calls,
            "ws_reads": file_reads,
            "ws_cov": coverage_obs,
        }

    # Size N=2 unrelated workspace-cited files.
    _add_unrelated_workspace_claims(0, 2)
    _revise_meaning_preserving(instance, up_plain, note="v2")
    cx.refresh()
    small = _measure_targeted()

    # Grow to N=20 unrelated workspace-cited files (10x).
    _add_unrelated_workspace_claims(2, 20)
    cx.refresh()
    large = _measure_targeted()

    assert small == large
    assert small["plain_list"] == 0
    assert small["plain_reads"] == 0
    assert small["plain_cov"] == 0
    assert small["ws_list"] == 1
    assert small["ws_reads"] == 1
    assert small["ws_cov"] == 1
