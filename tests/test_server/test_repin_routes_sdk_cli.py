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
                    replaces_citations=tuple(
                        c.citation_id
                        for c in old.backing.citations
                        if c.origin == "self_source" and c.role == "copy"
                    ),
                ),
            ),
            rationale=f"Re-assert {note}.",
        ),
        canonical_timestamp=ts,
    )
    old_digest = claim_artifact_digest(old).tagged
    sub = coord.submit(view.intent.intent_id, actor=actor)
    assert sub.status.proposal_id is not None
    receipt = service_activate_playbill_proposal(
        instance, proposal_id=sub.status.proposal_id, activated_by=actor.actor_id
    )
    assert getattr(receipt, "status", None) == "accepted"
    new_tree = instance.tree_at(instance.accepted_coordinate().git_oid)
    new_digest = claim_artifact_digest(
        parse_claim(new_tree[claim_path(bare)], path=claim_path(bare))
    ).tagged
    assert new_digest != old_digest, "meaning-preserving revision must produce a new Claim digest"
    return new_digest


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
    with cx.tx(because="Create branch C and join D.") as create_tx:
        create_tx.put_raw(KIND, "wi-3")
        create_tx.put_raw(KIND, "wi-4")
    assert create_tx.receipt is not None and create_tx.receipt.status == "accepted"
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
    from cruxible_client.contracts.artifacts import ArtifactRef
    from cruxible_client.contracts.authoring.inputs import (
        ChangeSetInput,
        ClaimTypeInput,
        lower_authoring_input,
    )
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
    assert "citation_drifted" in cli_act_drift.output
    assert instance.accepted_coordinate().git_oid == head_before

    cli_app_drift = runner.invoke(
        cli,
        [
            *prefix,
            "proposal",
            "approve",
            pid_approve,
            "--signer-id",
            "reviewer",
            "--key",
            str(reviewer_key_path),
            "--yes",
            "--json",
        ],
    )
    assert cli_app_drift.exit_code != 0
    assert "citation_drifted" in cli_app_drift.output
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

    import threading

    from cruxible_client.authoring import workspace as workspace_mod
    from cruxible_core.indexes.evidence.citation_sql import CitationReader
    from cruxible_core.service.discovery import coverage as coverage_service_mod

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

    # Helper to add unrelated workspace-cited Claims on distinct files and populate
    # .cruxible/files.yaml with all N entries to prove scoped observation never parses it.
    def _write_populated_files_yaml(total_unrelated: int) -> None:
        lines = [
            "tag: playbill-source-catalog-v1",
            "catalog_kind: portable",
            "entries:",
            "  - name: target.only",
            "    locator: docs/target_only.md",
            "    document_id: target-only",
            "    document_kind: note",
            "    title: Target Only",
            "    media_type: text/markdown",
            "    governance_scope: [Document:target-only]",
        ]
        for idx in range(total_unrelated):
            lines.extend(
                [
                    f"  - name: unrelated.doc_{idx}",
                    f"    locator: docs/unrelated_{idx}.md",
                    f"    document_id: unrelated-{idx}",
                    "    document_kind: note",
                    f"    title: Unrelated {idx}",
                    "    media_type: text/markdown",
                    f"    governance_scope: [Document:unrelated-{idx}]",
                ]
            )
        cat_path = workspace / ".cruxible" / "files.yaml"
        cat_path.parent.mkdir(parents=True, exist_ok=True)
        cat_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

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
        _write_populated_files_yaml(end_idx)

    def _measure_targeted() -> dict[str, int]:
        list_calls = 0
        file_reads = 0
        coverage_obs = 0
        catalog_inits = 0
        policy_calls = 0
        daemon_citations = 0
        daemon_envelopes = 0
        daemon_cov_sql_queries = 0
        daemon_cov_sql_rows = 0
        coverage_thread_id: int | None = None
        orig_list = cx._client.list_sources
        orig_read = workspace_mod.read_projection_source
        orig_cov = cx._client.resolve_coverage
        orig_ws_init = workspace_mod.WorkspaceFiles.__init__
        orig_policy = workspace_mod._observe_presentation_policy
        orig_cov_rows = coverage_service_mod.coverage_rows
        orig_reader_rows = CitationReader._rows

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

        def _count_ws_init(self: Any, *args: Any, **kwargs: Any) -> None:
            nonlocal catalog_inits
            catalog_inits += 1
            orig_ws_init(self, *args, **kwargs)

        def _count_policy(*args: Any, **kwargs: Any) -> Any:
            nonlocal policy_calls
            policy_calls += 1
            return orig_policy(*args, **kwargs)

        def _count_reader_rows(self: Any, *args: Any, **kwargs: Any) -> Any:
            nonlocal daemon_cov_sql_queries, daemon_cov_sql_rows
            rows = orig_reader_rows(self, *args, **kwargs)
            if coverage_thread_id is not None and threading.get_ident() == coverage_thread_id:
                daemon_cov_sql_queries += 1
                daemon_cov_sql_rows += len(rows)
            return rows

        def _count_cov_rows(*args: Any, **kwargs: Any) -> Any:
            nonlocal daemon_citations, daemon_envelopes, coverage_thread_id
            prev_tid = coverage_thread_id
            coverage_thread_id = threading.get_ident()
            try:
                idx, envs = orig_cov_rows(*args, **kwargs)
            finally:
                coverage_thread_id = prev_tid
            daemon_citations += len(idx.citations)
            daemon_envelopes += len(envs)
            return idx, envs

        monkeypatch.setattr(cx._client, "list_sources", _count_list)
        monkeypatch.setattr(workspace_mod, "read_projection_source", _count_read)
        monkeypatch.setattr(cx._client, "resolve_coverage", _count_cov)
        monkeypatch.setattr(workspace_mod.WorkspaceFiles, "__init__", _count_ws_init)
        monkeypatch.setattr(workspace_mod, "_observe_presentation_policy", _count_policy)
        monkeypatch.setattr(CitationReader, "_rows", _count_reader_rows)
        monkeypatch.setattr(coverage_service_mod, "coverage_rows", _count_cov_rows)

        # 1. Targeted non-workspace repin dry-run: zero workspace I/O.
        plain_out = cx.repin(targets=[down_plain], because="Plain dry-run.", dry_run=True)
        assert plain_out.status == "would_accept"
        plain_list, plain_reads, plain_cov = list_calls, file_reads, coverage_obs
        plain_cat, plain_pol = catalog_inits, policy_calls
        plain_daemon_cit, plain_daemon_env = daemon_citations, daemon_envelopes
        plain_sql_q, plain_sql_r = daemon_cov_sql_queries, daemon_cov_sql_rows

        # 2. Targeted workspace-backed repin dry-run: strictly O(1) affected source
        # on BOTH client (files read / observations sent) AND daemon (citation rows /
        # Capture envelopes / SQLite queries & rows), zero WorkspaceFiles parses.
        list_calls = file_reads = coverage_obs = catalog_inits = policy_calls = 0
        daemon_citations = daemon_envelopes = 0
        daemon_cov_sql_queries = daemon_cov_sql_rows = 0
        ws_out = cx.repin(targets=[down_ws], because="Workspace dry-run.", dry_run=True)
        assert ws_out.status == "would_accept"
        monkeypatch.undo()
        return {
            "plain_list": plain_list,
            "plain_reads": plain_reads,
            "plain_cov": plain_cov,
            "plain_cat": plain_cat,
            "plain_pol": plain_pol,
            "plain_daemon_citations": plain_daemon_cit,
            "plain_daemon_envelopes": plain_daemon_env,
            "plain_sql_queries": plain_sql_q,
            "plain_sql_rows": plain_sql_r,
            "ws_list": list_calls,
            "ws_reads": file_reads,
            "ws_cov": coverage_obs,
            "ws_cat": catalog_inits,
            "ws_pol": policy_calls,
            "ws_daemon_citations": daemon_citations,
            "ws_daemon_envelopes": daemon_envelopes,
            "ws_sql_queries": daemon_cov_sql_queries,
            "ws_sql_rows": daemon_cov_sql_rows,
        }

    # Size N=2 unrelated workspace-cited files.
    _add_unrelated_workspace_claims(0, 2)
    _revise_meaning_preserving(instance, up_plain, note="v2")
    instance.settled_workspace_advertisement()
    cx.refresh()
    small = _measure_targeted()

    # Grow to N=20 unrelated workspace-cited files (10x).
    _add_unrelated_workspace_claims(2, 20)
    instance.settled_workspace_advertisement()
    cx.refresh()
    large = _measure_targeted()

    assert small == large
    assert small["plain_list"] == 0
    assert small["plain_reads"] == 0
    assert small["plain_cov"] == 0
    assert small["plain_cat"] == 0
    assert small["plain_pol"] == 0
    assert small["plain_daemon_citations"] == 0
    assert small["plain_daemon_envelopes"] == 0
    assert small["plain_sql_queries"] == 0
    assert small["plain_sql_rows"] == 0
    assert small["ws_list"] == 1
    assert small["ws_reads"] == 1
    assert small["ws_cov"] == 1
    assert small["ws_cat"] == 0
    assert small["ws_pol"] == 0
    assert small["ws_daemon_citations"] == 1
    assert small["ws_daemon_envelopes"] == 1
    # Bounded O(1) scoped queries: logical-source lookup + content-digest lookup +
    # bounded exact_bytes omission probe + batched citation_uses lookup = 4 queries total.
    assert small["ws_sql_queries"] == 4
    assert small["ws_sql_rows"] == 4


def test_finding5_repin_rejects_raw_drift_observations_and_replayed_or_forged_receipts(
    playbill_http: tuple[Any, str, Path],
    tmp_path: Path,
) -> None:
    """Residual #5 P1: reject raw drift_observations, replayed receipts, and forged proofs."""

    import copy

    from cruxible_client.authoring.signing import LocalEd25519ApprovalSigner
    from cruxible_client.authoring.workspace import observe_next_workspace_with_coverage
    from cruxible_client.contracts.attestations import ApprovalStatement
    from cruxible_client.contracts.errors import ProposalStale
    from cruxible_core.service.evidence.evidence import BodyAccessContext
    from cruxible_core.service.proposals.review import service_prepare_playbill_approval

    http, instance_id, reviewer_key_path = playbill_http
    cx, instance, workspace = _context(playbill_http, tmp_path)
    _define_workspace_backed_field(instance, "ws_note")
    cx.refresh()

    policy_file = workspace / "docs" / "freshness_policy.md"
    policy_file.parent.mkdir(parents=True, exist_ok=True)
    original_bytes = b"# Freshness Policy\nRule: verify fresh scan.\nFooter.\n"
    policy_file.write_bytes(original_bytes)

    w_up = cx.set(f"{KIND}/wi-1", "status", "ready", because="Seed upstream.")
    up_id = _full_claim_id(instance, w_up.changes[0].claim or "")
    w_down = cx.set(
        f"{KIND}/wi-2",
        "ws_note",
        "fresh-anchored",
        evidence=FileEvidence.from_lines("docs/freshness_policy.md", 1, 2),
        based_on=[up_id],
        because="Seed workspace-backed downstream.",
    )
    down_id = _full_claim_id(instance, w_down.changes[0].claim or "")
    _revise_meaning_preserving(instance, up_id, note="meaning-preserving-v2")
    cx.refresh()

    transport = CruxibleClient(base_url="http://cruxible")
    transport._client = http  # type: ignore[assignment]

    from cruxible_client.contracts.repin import RepinRequest

    # Discover the required workspace source ID via a dry-run refusal without observation.
    missing_obs = transport.repin(
        instance_id,
        request=RepinRequest(
            targets=(down_id,),
            because="Discover required source.",
            dry_run=True,
        ),
    )
    assert missing_obs.status == "would_refuse"
    assert missing_obs.required_workspace_sources
    required_sources = frozenset(missing_obs.required_workspace_sources)

    # 1. Self-asserted raw drift_observations without coverage scan are refused at planning.
    raw_drift_obs = {
        "tag": "playbill-next-workspace-observation-v1",
        "floor_status": "not_configured",
        "installed_coordinate": None,
        "drift_observations": [
            {
                "citation_id": "sha256:" + "1" * 64,
                "expected_commitment_digest": "sha256:" + "2" * 64,
                "observed_commitment_digest": "sha256:" + "2" * 64,
            }
        ],
    }
    drift_refused = transport.repin(
        instance_id,
        request=RepinRequest(
            targets=(down_id,),
            because="Raw drift observation bypass attempt.",
            workspace_observation=raw_drift_obs,
            dry_run=True,
        ),
    )
    assert drift_refused.status == "would_refuse"
    assert drift_refused.refusal is not None
    assert drift_refused.refusal.code == "cruxible.repin.workspace_observation_stale"

    # 2. Pre-fetch TWO clean coverage observations BEFORE creating the repin proposal:
    # plan_obs is used to plan; prefetched_pre_proposal_obs is never consumed at planning,
    # yet must STILL be refused at settlement because its epoch predates proposal creation.
    plan_obs, _ = observe_next_workspace_with_coverage(
        transport, instance_id, workspace, only_source_ids=required_sources
    )
    prefetched_pre_proposal_obs, _ = observe_next_workspace_with_coverage(
        transport, instance_id, workspace, only_source_ids=required_sources
    )
    assert plan_obs.get("observation_receipt")
    assert prefetched_pre_proposal_obs.get("observation_receipt")

    pending = transport.repin(
        instance_id,
        request=RepinRequest(
            targets=(down_id,),
            because="Plan pending workspace repin.",
            accept="never",
            workspace_observation=plan_obs,
        ),
    )
    assert pending.status == "awaiting_approval" and pending.proposal is not None
    pid = pending.proposal.proposal_id

    reviewer_record = next(
        p for p in instance.trust_root.principals if p.principal_id == "reviewer"
    )
    reviewer_signer = LocalEd25519ApprovalSigner.open(
        signer_id="reviewer",
        private_key_path=reviewer_key_path,
        expected_public_key=reviewer_record.public_key,
        forbidden_roots=(workspace, instance.root),
    )
    challenge = service_prepare_playbill_approval(
        instance,
        proposal_id=pid,
        signer_id="reviewer",
        access=BodyAccessContext(principal_id="reviewer"),
    )
    attestation_json = reviewer_signer.sign(
        ApprovalStatement.model_validate(challenge.statement)
    ).model_dump(mode="json")
    head_before = instance.accepted_coordinate().git_oid

    # 3. Edit the file AFTER planning, then try replaying plan_obs (consumed),
    # prefetched_pre_proposal_obs (predates proposal creation), and raw_drift_obs.
    policy_file.write_bytes(b"# Freshness Policy\nRule: EDITED AFTER PLANNING.\nFooter.\n")
    for stale_payload in (plan_obs, prefetched_pre_proposal_obs, raw_drift_obs):
        with pytest.raises(ProposalStale) as exc_info:
            transport.submit_approval(
                instance_id,
                pid,
                attestation=attestation_json,
                workspace_observation=stale_payload,
            )
        assert exc_info.value.reason == "cruxible.repin.workspace_observation_stale"
        assert instance.accepted_coordinate().git_oid == head_before

    # 4. Restore file, mint TWO post-proposal observations (hold_obs and prefetched_pre_hold_obs),
    # submit hold=True approval with hold_obs, then edit the file. Neither hold_obs (consumed)
    # nor prefetched_pre_hold_obs (predates the held approval epoch bump) may settle activation.
    policy_file.write_bytes(original_bytes)
    hold_obs, _ = observe_next_workspace_with_coverage(
        transport, instance_id, workspace, only_source_ids=required_sources
    )
    prefetched_pre_hold_obs, _ = observe_next_workspace_with_coverage(
        transport, instance_id, workspace, only_source_ids=required_sources
    )
    held = transport.submit_approval(
        instance_id,
        pid,
        attestation=attestation_json,
        hold=True,
        workspace_observation=hold_obs,
    )
    assert getattr(held, "not_activated", None) == "held"

    policy_file.write_bytes(b"# Freshness Policy\nRule: EDITED AFTER HOLD.\nFooter.\n")
    for stale_act_payload in (hold_obs, prefetched_pre_hold_obs, raw_drift_obs):
        with pytest.raises(ProposalStale) as act_exc:
            transport.activate_proposal(
                instance_id,
                pid,
                workspace_observation=stale_act_payload,
            )
        assert act_exc.value.reason == "cruxible.repin.workspace_observation_stale"
        assert instance.accepted_coordinate().git_oid == head_before

    # 5. Fresh coverage scan on the EDITED file + tampered occurrences/proofs claiming an
    # unchanged match while carrying the fresh receipt must ALSO be refused because the server
    # checks verified commitments recorded by playbill_resolve_coverage itself.
    edited_fresh_obs, _ = observe_next_workspace_with_coverage(
        transport, instance_id, workspace, only_source_ids=required_sources
    )
    forged_obs = copy.deepcopy(hold_obs)
    forged_obs["observation_receipt"] = edited_fresh_obs["observation_receipt"]
    edited_sources = edited_fresh_obs["source_observations"]
    forged_sources = forged_obs["source_observations"]
    assert isinstance(edited_sources, list) and isinstance(forged_sources, list)
    forged_sources[0]["observed_source_digest"] = edited_sources[0]["observed_source_digest"]
    with pytest.raises(ProposalStale) as forged_exc:
        transport.activate_proposal(
            instance_id,
            pid,
            workspace_observation=forged_obs,
        )
    assert forged_exc.value.reason == "cruxible.repin.workspace_observation_stale"
    assert instance.accepted_coordinate().git_oid == head_before

    # 6. Restoring original bytes and scanning fresh settles cleanly.
    policy_file.write_bytes(original_bytes)
    fresh_final_obs, _ = observe_next_workspace_with_coverage(
        transport, instance_id, workspace, only_source_ids=required_sources
    )
    activated = transport.activate_proposal(
        instance_id,
        pid,
        workspace_observation=fresh_final_obs,
    )
    assert getattr(activated, "status", None) == "accepted"
    assert instance.accepted_coordinate().git_oid != head_before


def test_finding5_late_signer_prepare_approval_enforces_workspace_observation_and_lands_cleanly(
    playbill_http: tuple[Any, str, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Residual #5 P2: late-signer prepare_approval enforces workspace verification on landing."""

    from cruxible_client.contracts.errors import ProposalStale
    from cruxible_core.governance.keys import generate_client_principal_key
    from cruxible_core.runtime import playbill_api
    from tests.test_server.test_late_signer_landing import sign_and_submit

    http, instance_id, _reviewer_key_path = playbill_http
    cx, instance, workspace = _context(playbill_http, tmp_path)
    _define_workspace_backed_field(instance, "ws_note")
    cx.refresh()

    policy_file = workspace / "docs" / "late_policy.md"
    policy_file.parent.mkdir(parents=True, exist_ok=True)
    original_bytes = b"# Late Signer Policy\nRule: verify on landing.\nFooter.\n"
    policy_file.write_bytes(original_bytes)

    w_up = cx.set(f"{KIND}/wi-1", "status", "ready", because="Seed upstream.")
    up_id = _full_claim_id(instance, w_up.changes[0].claim or "")
    w_down = cx.set(
        f"{KIND}/wi-2",
        "ws_note",
        "late-anchored",
        evidence=FileEvidence.from_lines("docs/late_policy.md", 1, 2),
        based_on=[up_id],
        because="Seed workspace-backed downstream.",
    )
    down_id = _full_claim_id(instance, w_down.changes[0].claim or "")
    _revise_meaning_preserving(instance, up_id, note="meaning-preserving-v2")
    cx.refresh()

    # Plan a pending workspace-backed repin BEFORE principal `late` is registered.
    pending = cx.repin(
        targets=[down_id],
        accept="never",
        because="Repin before late signer exists.",
    )
    assert pending.status == "awaiting_approval" and pending.proposal is not None
    pid_before_late = pending.proposal.proposal_id

    # Register a brand-new active ordinary principal `late` AFTER pid_before_late's base!
    owner_key_path = tmp_path / "owner-custody" / "operator.ed25519"
    late = generate_client_principal_key(
        tmp_path / "late-custody",
        principal_id="late",
        kind="ordinary",
        forbidden_roots=(workspace, instance.root),
    )
    proposed_late = playbill_api.playbill_propose_principal_change(
        instance_id,
        principal=late.principal,
        proposal_name="register-late",
    )
    late_pid = proposed_late.proposal["admission"]["proposal_id"]
    reg_receipt = sign_and_submit(
        http, instance_id, late_pid, signer="operator", key=owner_key_path
    )
    assert reg_receipt["activation"]["status"] == "accepted", reg_receipt  # type: ignore[index]
    late_key_path = late.private_key_path
    head_after_late = instance.accepted_coordinate().git_oid

    transport = CruxibleClient(base_url="http://cruxible")
    transport._client = http  # type: ignore[assignment]

    # 1. Raw HTTP prepare_approval for `late` WITHOUT workspace_observation must fail
    # closed with workspace_observation_required and name the affected workspace source.
    with pytest.raises(ProposalStale) as prep_req:
        transport.prepare_approval(
            instance_id,
            pid_before_late,
            signer_id="late",
        )
    assert prep_req.value.reason == "cruxible.repin.workspace_observation_required"
    assert prep_req.value.required_workspace_sources
    assert instance.accepted_coordinate().git_oid == head_after_late

    # 2. Edit the cited workspace file on disk: CLI `proposal approve` for `late` must
    # refuse cleanly during prepare_approval and leave accepted head unchanged.
    policy_file.write_bytes(b"# Late Signer Policy\nRule: DRIFTED BEFORE LANDING.\nFooter.\n")
    monkeypatch.setattr("cruxible_core.cli.commands._common._get_client", lambda: transport)
    monkeypatch.setenv("CRUXIBLE_CLI_CONTEXT_PATH", str(tmp_path / "cli-late-context.json"))
    monkeypatch.setenv("CRUXIBLE_APPROVAL_KEY_DIR", str(late_key_path.parent))
    monkeypatch.chdir(workspace)
    runner = CliRunner()
    prefix = ["--server-url", "http://cruxible", "--instance-id", instance_id]

    cli_drifted = runner.invoke(
        cli,
        [
            *prefix,
            "proposal",
            "approve",
            pid_before_late,
            "--signer-id",
            "late",
            "--key",
            str(late_key_path),
            "--yes",
            "--json",
        ],
    )
    assert cli_drifted.exit_code != 0
    assert "citation_drifted" in cli_drifted.output
    assert instance.accepted_coordinate().git_oid == head_after_late

    # 3. Restore original bytes: CLI `proposal approve` for `late` lands the repin
    # at head with fresh scoped workspace verification, signs the landed successor, and
    # settles cleanly!
    policy_file.write_bytes(original_bytes)
    cli_ok = runner.invoke(
        cli,
        [
            *prefix,
            "proposal",
            "approve",
            pid_before_late,
            "--signer-id",
            "late",
            "--key",
            str(late_key_path),
            "--yes",
            "--json",
        ],
    )
    assert cli_ok.exit_code == 0, cli_ok.output
    assert instance.accepted_coordinate().git_oid != head_after_late


def test_finding5_abbreviated_hold_approval_bumps_canonical_epoch_before_publish(
    playbill_http: tuple[Any, str, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding #5 P1: abbreviated hold approval advances canonical epoch before write_approval."""

    import threading

    from cruxible_client.authoring.signing import LocalEd25519ApprovalSigner
    from cruxible_client.authoring.workspace import observe_next_workspace_with_coverage
    from cruxible_client.contracts.attestations import ApprovalStatement
    from cruxible_client.contracts.errors import ProposalStale
    from cruxible_client.contracts.repin import RepinRequest
    from cruxible_core.proposals.proposal_evidence import ProposalEvidenceStore
    from cruxible_core.service.authoring import documents as docs_mod
    from cruxible_core.service.authoring.documents import (
        service_activate_playbill_proposal,
        service_submit_playbill_approval,
    )
    from cruxible_core.service.evidence.evidence import BodyAccessContext
    from cruxible_core.service.proposals.review import service_prepare_playbill_approval

    http, instance_id, reviewer_key_path = playbill_http
    cx, instance, workspace = _context(playbill_http, tmp_path)
    _define_workspace_backed_field(instance, "ws_note")
    cx.refresh()

    policy_file = workspace / "docs" / "hold_race_policy.md"
    policy_file.parent.mkdir(parents=True, exist_ok=True)
    original_bytes = b"# Hold Race Policy\nRule: canonical epoch before publish.\n"
    policy_file.write_bytes(original_bytes)

    w_up = cx.set(f"{KIND}/wi-1", "status", "ready", because="Seed upstream.")
    up_id = _full_claim_id(instance, w_up.changes[0].claim or "")
    w_down = cx.set(
        f"{KIND}/wi-2",
        "ws_note",
        "anchored",
        evidence=FileEvidence.from_lines("docs/hold_race_policy.md", 1, 2),
        based_on=[up_id],
        because="Seed workspace-backed downstream.",
    )
    down_id = _full_claim_id(instance, w_down.changes[0].claim or "")
    _revise_meaning_preserving(instance, up_id, note="meaning-preserving-v2")
    cx.refresh()

    transport = CruxibleClient(base_url="http://cruxible")
    transport._client = http  # type: ignore[assignment]

    probe = transport.repin(
        instance_id,
        request=RepinRequest(targets=(down_id,), because="Probe required sources.", dry_run=True),
    )
    required_sources = frozenset(probe.required_workspace_sources)
    assert required_sources

    plan_obs, _ = observe_next_workspace_with_coverage(
        transport, instance_id, workspace, only_source_ids=required_sources
    )
    pending = transport.repin(
        instance_id,
        request=RepinRequest(
            targets=(down_id,),
            because="Plan pending workspace repin.",
            accept="never",
            workspace_observation=plan_obs,
        ),
    )
    assert pending.status == "awaiting_approval" and pending.proposal is not None
    canonical_pid = pending.proposal.proposal_id
    abbreviated_pid = canonical_pid[:20]
    assert abbreviated_pid != canonical_pid

    reviewer_record = next(
        p for p in instance.trust_root.principals if p.principal_id == "reviewer"
    )
    reviewer_signer = LocalEd25519ApprovalSigner.open(
        signer_id="reviewer",
        private_key_path=reviewer_key_path,
        expected_public_key=reviewer_record.public_key,
        forbidden_roots=(workspace, instance.root),
    )
    challenge = service_prepare_playbill_approval(
        instance,
        proposal_id=canonical_pid,
        signer_id="reviewer",
        access=BodyAccessContext(principal_id="reviewer"),
    )
    attestation = reviewer_signer.sign(ApprovalStatement.model_validate(challenge.statement))
    head_before = instance.accepted_coordinate().git_oid

    # Mint two post-proposal receipts: one for the held approval, and one unused
    # pre-hold receipt that a racing activator attempts to use immediately after
    # write_approval publishes the signature.
    hold_obs, _ = observe_next_workspace_with_coverage(
        transport, instance_id, workspace, only_source_ids=required_sources
    )
    prefetched_pre_hold_obs, _ = observe_next_workspace_with_coverage(
        transport, instance_id, workspace, only_source_ids=required_sources
    )

    before_write_approval = threading.Event()
    release_before_write = threading.Event()
    wrote_approval = threading.Event()
    release_after_write = threading.Event()
    hold_thread_ref: list[threading.Thread] = []
    event_order: list[str] = []
    orig_write_approval = ProposalEvidenceStore.write_approval
    orig_outstanding = docs_mod.outstanding_approvals

    def _paused_write_approval(self: Any, *args: Any, **kwargs: Any) -> Any:
        if hold_thread_ref and threading.current_thread() is hold_thread_ref[0]:
            # Runs inside coverage_observation_barrier() AFTER mark_repin_proposal_epoch
            # and immediately BEFORE the approval file is written to disk.
            before_write_approval.set()
            assert release_before_write.wait(timeout=10.0)
            result = orig_write_approval(self, *args, **kwargs)
            event_order.append("write_approval_done")
            return result
        return orig_write_approval(self, *args, **kwargs)

    def _paused_outstanding(*args: Any, **kwargs: Any) -> Any:
        # Runs immediately after write_approval + review_projection_lock release,
        # before service_submit_playbill_approval returns or consumes receipts.
        if hold_thread_ref and threading.current_thread() is hold_thread_ref[0]:
            wrote_approval.set()
            assert release_after_write.wait(timeout=10.0)
        return orig_outstanding(*args, **kwargs)

    monkeypatch.setattr(ProposalEvidenceStore, "write_approval", _paused_write_approval)
    monkeypatch.setattr(docs_mod, "outstanding_approvals", _paused_outstanding)

    hold_out: dict[str, Any] = {}
    mint_contended = threading.Event()
    mint_done = threading.Event()
    probe_blocked: list[bool] = []

    def _run_hold_approval() -> None:
        try:
            hold_out["result"] = service_submit_playbill_approval(
                instance,
                proposal_id=abbreviated_pid,
                attestation=attestation,
                authenticated_submitter="reviewer",
                activate_when_complete=False,
                may_activate=True,
                workspace_observation=hold_obs,
            )
        except BaseException as exc:
            hold_out["error"] = exc

    def _run_mid_window_mint() -> None:
        try:
            # Deterministically prove the barrier lock is actively held before
            # blocking on record_coverage_observation (no sleep-based race).
            acquired = instance._coverage_observation_lock.acquire(blocking=False)
            if acquired:
                instance._coverage_observation_lock.release()
            probe_blocked.append(not acquired)
            mint_contended.set()
            instance.record_coverage_observation(
                coordinate_oid=head_before,
                verified_sources={},
            )
            event_order.append("mint_completed")
        finally:
            mint_done.set()

    t_hold = threading.Thread(target=_run_hold_approval)
    hold_thread_ref.append(t_hold)
    t_mint = threading.Thread(target=_run_mid_window_mint)
    t_hold.start()
    try:
        assert before_write_approval.wait(timeout=10.0)
        # Attempt to mint a coverage receipt in the window between the epoch bump
        # and write_approval: the contender deterministically observes the held
        # barrier lock and blocks until write_approval finishes publishing.
        t_mint.start()
        assert mint_contended.wait(timeout=10.0)
        assert probe_blocked == [True]
        assert not mint_done.is_set()
        release_before_write.set()
        assert wrote_approval.wait(timeout=10.0)
        assert mint_done.wait(timeout=10.0)
        assert event_order == ["write_approval_done", "mint_completed"]

        # While service_submit_playbill_approval is STILL paused right after
        # write_approval (and even though it was called with abbreviated_pid),
        # the canonical proposal epoch must ALREADY be bumped so prefetched_pre_hold_obs
        # cannot settle activation.
        with pytest.raises(ProposalStale) as race_exc:
            service_activate_playbill_proposal(
                instance,
                proposal_id=canonical_pid,
                activated_by="reviewer",
                workspace_observation=prefetched_pre_hold_obs,
            )
        assert race_exc.value.reason == "cruxible.repin.workspace_observation_stale"
        assert instance.accepted_coordinate().git_oid == head_before
    finally:
        release_before_write.set()
        release_after_write.set()
        if t_mint.is_alive():
            t_mint.join(timeout=10.0)
        t_hold.join(timeout=10.0)

    assert "error" not in hold_out, hold_out.get("error")
    assert getattr(hold_out["result"], "not_activated", None) == "held"

    # A fresh post-hold observation still settles cleanly.
    fresh_obs, _ = observe_next_workspace_with_coverage(
        transport, instance_id, workspace, only_source_ids=required_sources
    )
    activated = service_activate_playbill_proposal(
        instance,
        proposal_id=canonical_pid,
        activated_by="reviewer",
        workspace_observation=fresh_obs,
    )
    assert getattr(activated, "status", None) == "accepted"
    assert instance.accepted_coordinate().git_oid != head_before


def test_finding5_concurrent_observation_receipt_reuse_is_atomically_rejected(
    playbill_http: tuple[Any, str, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding #5 P1: overlapping requests cannot share one coverage observation_receipt."""

    import threading

    from cruxible_client.authoring.signing import LocalEd25519ApprovalSigner
    from cruxible_client.authoring.workspace import observe_next_workspace_with_coverage
    from cruxible_client.contracts.attestations import ApprovalStatement
    from cruxible_client.contracts.errors import ProposalStale
    from cruxible_client.contracts.repin import RepinRequest
    from cruxible_core.service.authoring import documents as docs_mod
    from cruxible_core.service.authoring.documents import (
        service_activate_playbill_proposal,
        service_submit_playbill_approval,
    )
    from cruxible_core.service.evidence.evidence import BodyAccessContext
    from cruxible_core.service.proposals.review import service_prepare_playbill_approval

    http, instance_id, reviewer_key_path = playbill_http
    cx, instance, workspace = _context(playbill_http, tmp_path)
    _define_workspace_backed_field(instance, "ws_note")
    cx.refresh()

    policy_file = workspace / "docs" / "concurrent_receipt.md"
    policy_file.parent.mkdir(parents=True, exist_ok=True)
    policy_file.write_bytes(b"# Concurrent Receipt\nRule: single request reservation.\n")

    w_up1 = cx.set(f"{KIND}/wi-1", "status", "ready", because="Seed upstream 1.")
    w_up2 = cx.set(f"{KIND}/wi-2", "status", "ready", because="Seed upstream 2.")
    up1_id = _full_claim_id(instance, w_up1.changes[0].claim or "")
    up2_id = _full_claim_id(instance, w_up2.changes[0].claim or "")
    w_down1 = cx.set(
        f"{KIND}/wi-3",
        "ws_note",
        "dep1",
        evidence=FileEvidence.from_lines("docs/concurrent_receipt.md", 1, 2),
        based_on=[up1_id],
        because="Seed downstream 1.",
    )
    w_down2 = cx.set(
        f"{KIND}/wi-4",
        "ws_note",
        "dep2",
        evidence=FileEvidence.from_lines("docs/concurrent_receipt.md", 1, 2),
        based_on=[up2_id],
        because="Seed downstream 2.",
    )
    down1_id = _full_claim_id(instance, w_down1.changes[0].claim or "")
    down2_id = _full_claim_id(instance, w_down2.changes[0].claim or "")
    _revise_meaning_preserving(instance, up1_id, note="up1-v2")
    _revise_meaning_preserving(instance, up2_id, note="up2-v2")
    cx.refresh()

    transport = CruxibleClient(base_url="http://cruxible")
    transport._client = http  # type: ignore[assignment]
    probe = transport.repin(
        instance_id,
        request=RepinRequest(targets=(down1_id,), because="Probe required sources.", dry_run=True),
    )
    required_sources = frozenset(probe.required_workspace_sources)
    assert required_sources

    obs1, _ = observe_next_workspace_with_coverage(
        transport, instance_id, workspace, only_source_ids=required_sources
    )
    p1 = transport.repin(
        instance_id,
        request=RepinRequest(
            targets=(down1_id,),
            because="Plan p1.",
            accept="never",
            workspace_observation=obs1,
        ),
    )
    obs2, _ = observe_next_workspace_with_coverage(
        transport, instance_id, workspace, only_source_ids=required_sources
    )
    p2 = transport.repin(
        instance_id,
        request=RepinRequest(
            targets=(down2_id,),
            because="Plan p2.",
            accept="never",
            workspace_observation=obs2,
        ),
    )
    assert p1.proposal is not None and p2.proposal is not None
    pid1, pid2 = p1.proposal.proposal_id, p2.proposal.proposal_id

    reviewer_record = next(
        p for p in instance.trust_root.principals if p.principal_id == "reviewer"
    )
    reviewer_signer = LocalEd25519ApprovalSigner.open(
        signer_id="reviewer",
        private_key_path=reviewer_key_path,
        expected_public_key=reviewer_record.public_key,
        forbidden_roots=(workspace, instance.root),
    )
    # Hold approval on pid2 so it is ready to activate; prepare signature for pid1
    # so request A approves+activates pid1 while request B concurrently tries to
    # activate pid2 with the exact same observation_receipt token.
    ch1 = service_prepare_playbill_approval(
        instance,
        proposal_id=pid1,
        signer_id="reviewer",
        access=BodyAccessContext(principal_id="reviewer"),
    )
    att1 = reviewer_signer.sign(ApprovalStatement.model_validate(ch1.statement))
    ch2 = service_prepare_playbill_approval(
        instance,
        proposal_id=pid2,
        signer_id="reviewer",
        access=BodyAccessContext(principal_id="reviewer"),
    )
    att2 = reviewer_signer.sign(ApprovalStatement.model_validate(ch2.statement))
    hold2_obs, _ = observe_next_workspace_with_coverage(
        transport, instance_id, workspace, only_source_ids=required_sources
    )
    res2 = service_submit_playbill_approval(
        instance,
        proposal_id=pid2,
        attestation=att2,
        authenticated_submitter="reviewer",
        activate_when_complete=False,
        may_activate=True,
        workspace_observation=hold2_obs,
    )
    assert getattr(res2, "not_activated", None) == "held"

    # Mint ONE shared observation receipt. Pause request A in write_approval
    # AFTER validate_repin_settlement_eligibility reserved the token (and released
    # _state_lock) and BEFORE request A auto-activates and consumes the token in
    # finally:. Concurrently invoke request B (activate pid2) with the exact same
    # token: request B must be rejected as already in use, must NOT consume
    # request A's active reservation, and request A must finish activating pid1.
    shared_obs, _ = observe_next_workspace_with_coverage(
        transport, instance_id, workspace, only_source_ids=required_sources
    )
    token = shared_obs["observation_receipt"]
    assert isinstance(token, str) and token

    req_a_paused = threading.Event()
    release_req_a = threading.Event()
    req_a_thread_ref: list[threading.Thread] = []
    req_a_paused_once = False
    orig_outstanding = docs_mod.outstanding_approvals

    def _paused_outstanding(*args: Any, **kwargs: Any) -> Any:
        nonlocal req_a_paused_once
        # Pause ONLY request A's first outstanding_approvals call (right after
        # validate_repin_settlement_eligibility reserved shared_obs and after
        # write_approval released review_projection_lock, before auto-activate).
        if (
            not req_a_paused_once
            and req_a_thread_ref
            and threading.current_thread() is req_a_thread_ref[0]
        ):
            req_a_paused_once = True
            req_a_paused.set()
            assert release_req_a.wait(timeout=10.0)
        return orig_outstanding(*args, **kwargs)

    monkeypatch.setattr(docs_mod, "outstanding_approvals", _paused_outstanding)

    out_a: dict[str, Any] = {}
    out_b: dict[str, Any] = {}

    def _run_a() -> None:
        try:
            out_a["result"] = service_submit_playbill_approval(
                instance,
                proposal_id=pid1,
                attestation=att1,
                authenticated_submitter="reviewer",
                activate_when_complete=True,
                may_activate=True,
                workspace_observation=shared_obs,
            )
        except BaseException as exc:
            out_a["error"] = exc

    def _run_b() -> None:
        try:
            out_b["result"] = service_activate_playbill_proposal(
                instance,
                proposal_id=pid2,
                activated_by="reviewer",
                workspace_observation=shared_obs,
            )
        except BaseException as exc:
            out_b["error"] = exc

    t_a = threading.Thread(target=_run_a)
    req_a_thread_ref.append(t_a)
    t_b = threading.Thread(target=_run_b)
    t_a.start()
    try:
        assert req_a_paused.wait(timeout=10.0)
        t_b.start()
        t_b.join(timeout=10.0)
        assert not t_b.is_alive()
        assert isinstance(out_b.get("error"), ProposalStale), out_b
        assert out_b["error"].reason == "cruxible.repin.workspace_observation_stale"
        assert "in use" in (out_b["error"].detail or "")
    finally:
        release_req_a.set()
        t_a.join(timeout=10.0)

    assert not t_a.is_alive()
    assert "error" not in out_a, out_a.get("error")
    act_a = getattr(out_a["result"], "activation", out_a["result"])
    assert getattr(act_a, "status", None) == "accepted"

    # Once request A finishes, its finally block has consumed the token so even a
    # subsequent non-overlapping request cannot replay it.
    with pytest.raises(ProposalStale) as replay_exc:
        service_activate_playbill_proposal(
            instance,
            proposal_id=pid2,
            activated_by="reviewer",
            workspace_observation=shared_obs,
        )
    assert replay_exc.value.reason == "cruxible.repin.workspace_observation_stale"


def test_finding5_transport_approve_proposal_lands_late_signer_workspace_repin(
    playbill_http: tuple[Any, str, Path],
    tmp_path: Path,
) -> None:
    """Finding #5 P2: CruxibleClient.approve_proposal lands late signers with per-phase obs."""

    from cruxible_client.authoring.signing import LocalEd25519ApprovalSigner
    from cruxible_client.authoring.workspace import observe_next_workspace_with_coverage
    from cruxible_client.contracts.attestations import ApprovalStatement
    from cruxible_client.contracts.errors import ProposalStale
    from cruxible_core.governance.keys import generate_client_principal_key
    from cruxible_core.runtime import playbill_api
    from tests.test_server.test_late_signer_landing import sign_and_submit

    http, instance_id, _reviewer_key_path = playbill_http
    cx, instance, workspace = _context(playbill_http, tmp_path)
    _define_workspace_backed_field(instance, "ws_note")
    cx.refresh()

    policy_file = workspace / "docs" / "transport_late.md"
    policy_file.parent.mkdir(parents=True, exist_ok=True)
    policy_file.write_bytes(b"# Transport Late Signer\nRule: fresh per-phase observations.\n")

    w_up1 = cx.set(f"{KIND}/wi-1", "status", "ready", because="Seed up1.")
    w_up2 = cx.set(f"{KIND}/wi-2", "status", "ready", because="Seed up2.")
    up1_id = _full_claim_id(instance, w_up1.changes[0].claim or "")
    up2_id = _full_claim_id(instance, w_up2.changes[0].claim or "")
    w_down1 = cx.set(
        f"{KIND}/wi-3",
        "ws_note",
        "dep1",
        evidence=FileEvidence.from_lines("docs/transport_late.md", 1, 2),
        based_on=[up1_id],
        because="Seed down1.",
    )
    w_down2 = cx.set(
        f"{KIND}/wi-4",
        "ws_note",
        "dep2",
        evidence=FileEvidence.from_lines("docs/transport_late.md", 1, 2),
        based_on=[up2_id],
        because="Seed down2.",
    )
    down1_id = _full_claim_id(instance, w_down1.changes[0].claim or "")
    down2_id = _full_claim_id(instance, w_down2.changes[0].claim or "")
    _revise_meaning_preserving(instance, up1_id, note="up1-v2")
    _revise_meaning_preserving(instance, up2_id, note="up2-v2")
    cx.refresh()

    pending1 = cx.repin(targets=[down1_id], accept="never", because="Plan repin 1.")
    pending2 = cx.repin(targets=[down2_id], accept="never", because="Plan repin 2.")
    assert pending1.proposal is not None and pending2.proposal is not None
    pid1, pid2 = pending1.proposal.proposal_id, pending2.proposal.proposal_id

    # Register principal `late` AFTER both repin proposals were created.
    owner_key_path = tmp_path / "owner-custody" / "operator.ed25519"
    late = generate_client_principal_key(
        tmp_path / "late-custody",
        principal_id="late",
        kind="ordinary",
        forbidden_roots=(workspace, instance.root),
    )
    proposed_late = playbill_api.playbill_propose_principal_change(
        instance_id,
        principal=late.principal,
        proposal_name="register-late-transport",
    )
    late_pid = proposed_late.proposal["admission"]["proposal_id"]
    reg_receipt = sign_and_submit(
        http, instance_id, late_pid, signer="operator", key=owner_key_path
    )
    assert reg_receipt["activation"]["status"] == "accepted", reg_receipt  # type: ignore[index]
    late_signer = LocalEd25519ApprovalSigner.open(
        signer_id="late",
        private_key_path=late.private_key_path,
        expected_public_key=late.principal.public_key,
        forbidden_roots=(workspace, instance.root),
    )

    transport = CruxibleClient(base_url="http://cruxible")
    transport._client = http  # type: ignore[assignment]

    def _sign_stmt(stmt: dict[str, Any]) -> dict[str, Any]:
        return late_signer.sign(ApprovalStatement.model_validate(stmt)).model_dump(mode="json")

    # 1. With workspace=workspace, approve_proposal obtains independent fresh
    # observations for prepare_approval (landing) and submit_approval, submits to
    # challenge.proposal_id (the landed successor), and activates cleanly.
    head_before_1 = instance.accepted_coordinate().git_oid
    receipt1 = transport.approve_proposal(
        instance_id,
        pid1,
        signer_id="late",
        signer=_sign_stmt,
        workspace=workspace,
    )
    assert getattr(receipt1, "status", None) == "accepted" or (
        getattr(receipt1, "activation", None) is not None
        and receipt1.activation.status == "accepted"  # type: ignore[union-attr]
    )
    assert getattr(receipt1, "proposal_id", None) != pid1
    assert instance.accepted_coordinate().git_oid != head_before_1

    # 2. With ONLY one static workspace_observation (no workspace / observe_workspace),
    # prepare_approval consumes it to land the successor and submit_approval does NOT
    # replay the consumed receipt; it fails cleanly with workspace_observation_required.
    single_obs, _ = observe_next_workspace_with_coverage(transport, instance_id, workspace)
    with pytest.raises(ProposalStale) as second_phase_exc:
        transport.approve_proposal(
            instance_id,
            pid2,
            signer_id="late",
            signer=_sign_stmt,
            workspace_observation=single_obs,
        )
    assert second_phase_exc.value.reason == "cruxible.repin.workspace_observation_required"

    # 3. With BOTH a pre-landing static workspace_observation AND workspace=workspace,
    # the workspace observer takes precedence for BOTH phases and discards the
    # pre-landing static receipt so late-signer landing + submission succeeds cleanly.
    w_up3 = cx.set(f"{KIND}/wi-5", "status", "ready", because="Seed up3.")
    up3_id = _full_claim_id(instance, w_up3.changes[0].claim or "")
    w_down3 = cx.set(
        f"{KIND}/wi-6",
        "ws_note",
        "dep3",
        evidence=FileEvidence.from_lines("docs/transport_late.md", 1, 2),
        based_on=[up3_id],
        because="Seed down3.",
    )
    down3_id = _full_claim_id(instance, w_down3.changes[0].claim or "")
    _revise_meaning_preserving(instance, up3_id, note="up3-v2")
    cx.refresh()
    pending3 = cx.repin(targets=[down3_id], accept="never", because="Plan repin 3.")
    assert pending3.proposal is not None
    pid3 = pending3.proposal.proposal_id

    late2 = generate_client_principal_key(
        tmp_path / "late2-custody",
        principal_id="late2",
        kind="ordinary",
        forbidden_roots=(workspace, instance.root),
    )
    proposed_late2 = playbill_api.playbill_propose_principal_change(
        instance_id,
        principal=late2.principal,
        proposal_name="register-late2-transport",
    )
    late2_pid = proposed_late2.proposal["admission"]["proposal_id"]
    reg_receipt2 = sign_and_submit(
        http, instance_id, late2_pid, signer="operator", key=owner_key_path
    )
    assert reg_receipt2["activation"]["status"] == "accepted", reg_receipt2  # type: ignore[index]
    late2_signer = LocalEd25519ApprovalSigner.open(
        signer_id="late2",
        private_key_path=late2.private_key_path,
        expected_public_key=late2.principal.public_key,
        forbidden_roots=(workspace, instance.root),
    )

    def _sign_stmt2(stmt: dict[str, Any]) -> dict[str, Any]:
        return late2_signer.sign(ApprovalStatement.model_validate(stmt)).model_dump(mode="json")

    pre_landing_static_obs, _ = observe_next_workspace_with_coverage(
        transport, instance_id, workspace
    )
    head_before_3 = instance.accepted_coordinate().git_oid
    receipt3 = transport.approve_proposal(
        instance_id,
        pid3,
        signer_id="late2",
        signer=_sign_stmt2,
        workspace_observation=pre_landing_static_obs,
        workspace=workspace,
    )
    assert getattr(receipt3, "status", None) == "accepted" or (
        getattr(receipt3, "activation", None) is not None
        and receipt3.activation.status == "accepted"  # type: ignore[union-attr]
    )
    assert getattr(receipt3, "proposal_id", None) != pid3
    assert instance.accepted_coordinate().git_oid != head_before_3


def test_finding5_capacity_eviction_retains_active_reserved_observation_receipt(
    playbill_http: tuple[Any, str, Path],
    tmp_path: Path,
) -> None:
    """Finding #5 P1 availability: capacity churn never evicts an in-flight reserved receipt."""

    _cx, instance, _workspace = _context(playbill_http, tmp_path)
    coord = instance.accepted_coordinate().git_oid
    src_digest = "sha256:" + "a" * 64
    commit_digest = "sha256:" + "b" * 64
    commitments = {"doc.alpha": (src_digest, frozenset({(commit_digest, 42)}))}
    required = {"doc.alpha": (src_digest, {(commit_digest, 42)})}

    reserved_token = instance.record_coverage_observation(
        coordinate_oid=coord,
        verified_sources=commitments,
    )
    ok, err = instance.verify_coverage_observation_receipt(
        reserved_token,
        coordinate_oid=coord,
        required_commitments=required,
        request_id="req_inflight",
    )
    assert ok and err is None

    # Churn > 512 unreserved receipts to trigger capacity trimming.
    for _ in range(600):
        instance.record_coverage_observation(
            coordinate_oid=coord,
            verified_sources=commitments,
        )

    assert len(instance._coverage_observations) == 513
    assert reserved_token in instance._coverage_observations
    ok2, err2 = instance.verify_coverage_observation_receipt(
        reserved_token,
        coordinate_oid=coord,
        required_commitments=required,
        request_id="req_inflight",
    )
    assert ok2 and err2 is None

    # Once consumed by its owner, the receipt is eligible for eviction and cannot replay.
    instance.consume_coverage_observation_receipt(reserved_token, request_id="req_inflight")
    ok3, _err3 = instance.verify_coverage_observation_receipt(
        reserved_token,
        coordinate_oid=coord,
        required_commitments=required,
        request_id="req_inflight",
    )
    assert not ok3
    for _ in range(520):
        instance.record_coverage_observation(
            coordinate_oid=coord,
            verified_sources=commitments,
        )
    assert reserved_token not in instance._coverage_observations

    # Even when 512 older receipts are ALL actively reserved simultaneously,
    # issuing receipt 513 followed by receipt 514 (before 513 is reserved or any
    # older reservation finishes) must keep BOTH 513 and 514 alive until reserved,
    # and consuming reservations must reclaim consumed entries first and trim back <= 512.
    instance._coverage_observations.clear()
    live_tokens: list[tuple[str, str]] = []
    for idx in range(512):
        tok = instance.record_coverage_observation(
            coordinate_oid=coord,
            verified_sources=commitments,
        )
        req_id = f"req_live_{idx}"
        ok_i, err_i = instance.verify_coverage_observation_receipt(
            tok,
            coordinate_oid=coord,
            required_commitments=required,
            request_id=req_id,
        )
        assert ok_i and err_i is None
        live_tokens.append((tok, req_id))

    assert len(instance._coverage_observations) == 512
    token_513 = instance.record_coverage_observation(
        coordinate_oid=coord,
        verified_sources=commitments,
    )
    token_514 = instance.record_coverage_observation(
        coordinate_oid=coord,
        verified_sources=commitments,
    )
    assert token_513 in instance._coverage_observations
    assert token_514 in instance._coverage_observations
    assert len(instance._coverage_observations) == 514

    # Completing older reservations before 513/514 are reserved must never evict them.
    for tok, req_id in live_tokens[:2]:
        instance.consume_coverage_observation_receipt(tok, request_id=req_id)
    assert token_513 in instance._coverage_observations
    assert token_514 in instance._coverage_observations

    ok_513, err_513 = instance.verify_coverage_observation_receipt(
        token_513,
        coordinate_oid=coord,
        required_commitments=required,
        request_id="req_513",
    )
    assert ok_513 and err_513 is None
    ok_514, err_514 = instance.verify_coverage_observation_receipt(
        token_514,
        coordinate_oid=coord,
        required_commitments=required,
        request_id="req_514",
    )
    assert ok_514 and err_514 is None

    # Consuming all reservations trims capacity cleanly back to <= 512.
    instance.consume_coverage_observation_receipt(token_513, request_id="req_513")
    instance.consume_coverage_observation_receipt(token_514, request_id="req_514")
    for tok, req_id in live_tokens[2:]:
        instance.consume_coverage_observation_receipt(tok, request_id=req_id)
    assert len(instance._coverage_observations) <= 512


def test_approval_challenge_required_workspace_sources_avoids_409_and_batches_sources(
    playbill_http: tuple[Any, str, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A5: ApprovalChallenge surfaces required_workspace_sources and batches GET /sources."""
    from typing import ClassVar

    from cruxible_client import Subject, cite
    from cruxible_client.authoring.signing import LocalEd25519ApprovalSigner
    from cruxible_client.authoring.workspace import observe_next_workspace_with_coverage
    from cruxible_client.contracts.attestations import ApprovalStatement

    class SourceItem(Subject):
        kind: ClassVar[str] = "a5.item"
        status: str

    http, instance_id, reviewer_key_path = playbill_http
    cx, instance, workspace = _context(playbill_http, tmp_path)
    files = {}
    for name in ("s1.md", "s2.md", "s3.md", "s4.md"):
        p = workspace / name
        p.write_text(f"# {name}\n\n{name} initial.\n", encoding="utf-8")
        files[name] = p

    with cx.tx(because="Seed four workspace-backed claims") as seed:
        seed.schema(SourceItem)
        refs = [
            seed.put(SourceItem(id=f"u{i}", status="ok"), cite=cite(f"s{i}.md:3"))
            for i in range(1, 5)
        ]
        seed.put(
            SourceItem(id="dep", status="ready"),
            cite=cite("s4.md:3"),
            based_on=[(r, "status") for r in refs[:3]],
        )

    # Multi-source scoped observation issues 1 batched GET /sources instead of 4.
    transport = cx._client  # noqa: SLF001
    source_get_calls: list[str] = []
    orig_get = transport._client.get  # noqa: SLF001

    def _counting_get(url: str, *args: Any, **kwargs: Any) -> Any:
        if url.endswith("/sources"):
            source_get_calls.append(url)
        return orig_get(url, *args, **kwargs)

    monkeypatch.setattr(transport._client, "get", _counting_get)  # noqa: SLF001
    _obs, scanned = observe_next_workspace_with_coverage(
        transport,
        instance_id,
        workspace,
        only_source_ids=frozenset({"doc-s1.md", "doc-s2.md", "doc-s3.md", "doc-s4.md"}),
    )
    assert scanned is not None
    assert len(source_get_calls) == 1, source_get_calls

    # Rebind u1 so dep is pin-stale, then create a pending repin proposal.
    files["s1.md"].write_text("# s1.md\n\nHeader.\ns1.md v2.\n", encoding="utf-8")
    u1_proof = cx.get(SourceItem, "u1").proof("status")
    assert u1_proof is not None
    with cx.tx(because="Rebind u1 after header shift") as rb:
        rb.rebind(u1_proof, cite=cite("s1.md:4"))

    with cx.tx(because="Pending non-repin proposal", accept="never") as non_repin:
        non_repin.update(SourceItem, "u2", status="ok2", cite=cite("s2.md:3"))
    assert non_repin.receipt is not None and non_repin.receipt.proposal_id is not None
    non_repin_ch = transport.prepare_approval(
        instance_id, non_repin.receipt.proposal_id, signer_id="reviewer"
    )
    assert non_repin_ch.required_workspace_sources == ()
    assert "required_workspace_sources" not in non_repin_ch.model_dump(mode="json")

    with cx.tx(because="Pending repin proposal", accept="never") as prop_tx:
        prop_tx.repin(all_stale=True)
    assert prop_tx.receipt is not None and prop_tx.receipt.proposal_id is not None
    pid = prop_tx.receipt.proposal_id

    ch = transport.prepare_approval(instance_id, pid, signer_id="reviewer")
    assert ch.required_workspace_sources == (
        "doc-s1.md",
        "doc-s2.md",
        "doc-s3.md",
        "doc-s4.md",
    )

    reviewer_principal = instance.generation_for_semantic_root(
        instance.accepted_coordinate().semantic_root
    ).principals.require_active("reviewer")
    rev_signer = LocalEd25519ApprovalSigner.open(
        signer_id="reviewer",
        private_key_path=reviewer_key_path,
        expected_public_key=reviewer_principal.public_key,
        forbidden_roots=(workspace, instance.root),
    )

    def _sign(stmt: dict[str, Any]) -> dict[str, Any]:
        return rev_signer.sign(ApprovalStatement.model_validate(stmt)).model_dump(mode="json")

    approval_statuses: list[int] = []
    source_get_calls.clear()
    orig_post = transport._client.post  # noqa: SLF001

    def _counting_post(url: str, *args: Any, **kwargs: Any) -> Any:
        resp = orig_post(url, *args, **kwargs)
        if url.endswith("/approvals"):
            approval_statuses.append(resp.status_code)
        return resp

    monkeypatch.setattr(transport._client, "post", _counting_post)  # noqa: SLF001
    receipt = transport.approve_proposal(
        instance_id,
        pid,
        signer_id="reviewer",
        signer=_sign,
        workspace=workspace,
    )
    assert getattr(receipt, "activation", None) is not None
    assert receipt.activation.status == "accepted"  # type: ignore[union-attr]
    # Zero synthetic HTTP 409 responses on POST /approvals, and 1 batched GET /sources!
    assert approval_statuses == [200], approval_statuses
    assert len(source_get_calls) == 1, source_get_calls

    # Fallback retry on 409 still succeeds if challenge omits required_workspace_sources.
    files["s2.md"].write_text("# s2.md\n\nHeader.\ns2.md v2.\n", encoding="utf-8")
    u2_proof = cx.get(SourceItem, "u2").proof("status")
    assert u2_proof is not None
    with cx.tx(because="Rebind u2 for fallback check") as rb2:
        rb2.rebind(u2_proof, cite=cite("s2.md:4"))
    with cx.tx(because="Pending repin proposal 2", accept="never") as prop_tx2:
        prop_tx2.repin(all_stale=True)
    assert prop_tx2.receipt is not None and prop_tx2.receipt.proposal_id is not None
    pid2 = prop_tx2.receipt.proposal_id

    orig_prepare = transport.prepare_approval

    def _stripped_prepare(*args: Any, **kwargs: Any) -> Any:
        raw = orig_prepare(*args, **kwargs)
        return raw.model_copy(update={"required_workspace_sources": ()})

    monkeypatch.setattr(transport, "prepare_approval", _stripped_prepare)
    approval_statuses.clear()
    receipt2 = transport.approve_proposal(
        instance_id,
        pid2,
        signer_id="reviewer",
        signer=_sign,
        workspace=workspace,
    )
    assert getattr(receipt2, "activation", None) is not None
    assert receipt2.activation.status == "accepted"  # type: ignore[union-attr]
    assert approval_statuses == [409, 200], approval_statuses

    # Astra R1 P2 #6: source_ids batch reads honor limit/after pagination and empty list.
    empty_page = transport.list_sources(instance_id, source_ids=[])
    assert empty_page.items == ()
    assert empty_page.next_cursor is None
    two_ids = ("doc-s1.md", "doc-s2.md")
    first_page = transport.list_sources(instance_id, source_ids=two_ids, limit=1)
    assert len(first_page.items) == 1
    assert first_page.next_cursor is not None
    second_page = transport.list_sources(
        instance_id, source_ids=two_ids, limit=1, after=first_page.next_cursor
    )
    assert len(second_page.items) == 1
    assert second_page.next_cursor is None
    assert {first_page.items[0].source.source_id, second_page.items[0].source.source_id} == set(
        two_ids
    )
