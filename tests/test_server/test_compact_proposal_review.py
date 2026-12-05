"""D4 compact ``cruxible proposal review --json`` tests on a 25-Claim / 47-dependent succession."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient

from cruxible_client import Cruxible, CruxibleClient
from cruxible_client.advanced import FileEvidence
from cruxible_client.contracts.artifacts import ArtifactLifecycle
from cruxible_client.contracts.authoring.inputs import ChangeSetInput, ClaimTypeSuccessionInput
from cruxible_client.contracts.claim_types import claim_type_digest
from cruxible_client.contracts.claims import ClaimType
from cruxible_client.contracts.proposal_summary import ProposalReviewSummary
from cruxible_client.contracts.shapes import EnumType
from cruxible_core.cli.main import cli


def test_compact_proposal_review_json_on_25_claim_47_dependent_succession(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify compact ``proposal review --json`` trims bulky lists while preserving governance.

    Exercises a 25-Claim / 47-dependent ClaimType succession:
    - Default ``proposal review --json`` is compact (no ``groups``, no ``changes`` page,
      counts-only ``blast_radius``), stays a valid ``ProposalReviewSummary``, keeps exact
      counts/definitions/candidate_digest/governance, and cuts serialized bytes dramatically.
    - Explicit expansion flags (``--include-changes``, ``--changes-from 0``,
      ``--include-groups``, ``--include-blast-radius``, ``--expand all``) restore each section.
    - HTTP default (``client.review_proposal``) stays backward-compatible, ``--detail --json``
      still returns the full ``ProposalReview``, and candidate-bound approval succeeds.
    """
    from cruxible_core.governance.keys import generate_client_principal_key
    from cruxible_core.runtime.permissions import reset_permissions
    from cruxible_core.runtime.playbill_manager import get_playbill_manager
    from cruxible_core.server.app import create_app
    from cruxible_core.server.credentials import reset_runtime_credential_store
    from cruxible_core.server.registry import get_registry, reset_registry

    state = tmp_path / "state"
    monkeypatch.setenv("CRUXIBLE_STATE_ROOT", str(state))
    monkeypatch.delenv("CRUXIBLE_SERVER_AUTH", raising=False)
    monkeypatch.delenv("CRUXIBLE_SERVER_TOKEN", raising=False)
    monkeypatch.delenv("CRUXIBLE_JSON_COMPACT", raising=False)
    reset_permissions()
    reset_registry()
    reset_runtime_credential_store()
    get_playbill_manager().clear()

    registered = get_registry().create_governed_instance_with_id("inst_compact_review")
    instance_id = registered.record.instance_id
    managed = Path(registered.record.location)

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "spec.md").write_text(
        "# Spec\n\n## Details\n"
        + ("Evidence sentence describing item triage status and review rules. " * 6)
        + "\n",
        encoding="utf-8",
    )

    owner = generate_client_principal_key(
        tmp_path / "owner-custody",
        principal_id="operator",
        kind="ordinary",
        forbidden_roots=(managed,),
    )
    reviewer = generate_client_principal_key(
        tmp_path / "reviewer-custody",
        principal_id="reviewer",
        kind="ordinary",
        forbidden_roots=(managed,),
    )

    try:
        with TestClient(create_app()) as http:
            init_resp = http.post(
                f"/api/v1/{instance_id}/init",
                json={
                    "principals": [
                        owner.principal.model_dump(mode="json"),
                        reviewer.principal.model_dump(mode="json"),
                    ],
                },
            )
            assert init_resp.status_code == 200, init_resp.text

            transport = CruxibleClient(base_url="http://cruxible")
            transport._client = http  # type: ignore[assignment]
            cx = Cruxible._from_client(transport, instance_id=instance_id, workspace=workspace)

            # Seed vocabulary and 25 root Claims with 47 downstream based_on dependents.
            seed = cx.change_set(rationale="Seed demo.item vocabulary.")
            seed.field("demo.item", "slug", "string{min_len: 1, max_len: 64}", key=True)
            seed.field("demo.item", "status", "enum[draft, active]", description="Current status.")
            seed.field("demo.item", "summary", "string{min_len: 1, max_len: 200}")
            seed.field("demo.item", "notes", "string{min_len: 1, max_len: 200}")
            seed.subject_kind(name="demo.item", description="Tracked item.")
            assert seed.submit().outcome.status == "landed"
            cx.refresh()

            batch = cx.changes(because="Create 25 items with initial status.")
            for i in range(25):
                batch.create("demo.item", key=f"item-{i:02d}")
                batch.set(
                    f"demo.item/item-{i:02d}",
                    "status",
                    "draft",
                    evidence=FileEvidence(file="spec.md#Details"),
                )
            written = batch.write()
            assert written.status == "accepted", written
            status_claims = [c.claim for c in written.changes if c.field == "status"]
            assert len(status_claims) == 25
            cx.refresh()

            dep_batch = cx.changes(because="Create 47 dependent Claims.")
            dep_count = 0
            for i in range(25):
                if dep_count < 47:
                    dep_batch.set(
                        f"demo.item/item-{i:02d}",
                        "summary",
                        f"Summary derived from item-{i:02d} status",
                        based_on=[status_claims[i]],
                        evidence=FileEvidence(file="spec.md#Details"),
                    )
                    dep_count += 1
                if dep_count < 47:
                    dep_batch.set(
                        f"demo.item/item-{i:02d}",
                        "notes",
                        f"Secondary note derived from item-{i:02d} status",
                        based_on=[status_claims[i]],
                        evidence=FileEvidence(file="spec.md#Details"),
                    )
                    dep_count += 1
            dep_written = dep_batch.write()
            assert dep_written.status == "accepted", dep_written
            cx.refresh()

            # Propose ClaimType succession carrying all 25 Claims (kept pending for review).
            env = cx._accepted_claim_type_envelope("demo.item.status", cx.coordinate)
            current_ct = ClaimType.model_validate(env)
            successor_ct = current_ct.model_copy(
                update={
                    "value": current_ct.value.model_copy(
                        update={"type": EnumType(members=("draft", "active", "archived"))}
                    ),
                    "lifecycle": ArtifactLifecycle(
                        predecessor_digest=claim_type_digest(current_ct).tagged
                    ),
                }
            )
            cs = ChangeSetInput(
                kind="change_set",
                rationale="Add archived state to demo.item.status.",
                members=(
                    ClaimTypeSuccessionInput(
                        kind="claim_type_succession",
                        successor=successor_ct,
                        carry_all=True,
                    ),
                ),
            )
            submitted = http.post(
                f"/api/v1/{instance_id}/authoring/submit",
                json={"input": cs.model_dump(mode="json"), "accept": "never"},
            )
            assert submitted.status_code == 200, submitted.text
            body = submitted.json()
            proposal_id = (
                body.get("proposal_id")
                or (body.get("outcome") or {}).get("proposal_id")
                or (body.get("intent") or {}).get("proposal_id")
            )
            assert proposal_id, body

            monkeypatch.setattr(
                "cruxible_core.cli.commands._common._get_client",
                lambda: transport,
            )

            def _run_cli(*extra: str) -> str:
                res = CliRunner().invoke(
                    cli,
                    [
                        "--server-url",
                        "http://cruxible",
                        "--instance-id",
                        instance_id,
                        "proposal",
                        "review",
                        proposal_id,
                        "--workspace-root",
                        str(workspace),
                        *extra,
                    ],
                )
                assert res.exit_code == 0, res.output
                return res.output

            # 1. Default `--json` is compact and stays a valid ProposalReviewSummary.
            compact_out = _run_cli("--json")
            compact_bytes = len(compact_out.encode("utf-8"))
            compact_data = json.loads(compact_out)
            compact_model = ProposalReviewSummary.model_validate(compact_data)

            assert compact_model.proposal_id == proposal_id
            assert compact_model.candidate_digest.startswith("sha256:")
            assert compact_model.counts.created == 0
            assert compact_model.counts.revised == 26
            assert compact_model.counts.retired == 0
            assert compact_model.change_count == 25
            assert compact_model.changes == ()
            assert compact_model.changes_next == 0
            assert compact_model.change_counts
            assert compact_model.definition_count == 1
            assert len(compact_model.definitions) == 1
            assert compact_model.group_count == 2
            assert compact_model.groups == ()
            assert compact_model.required_tier == "governed_write"
            assert compact_model.activation_policy == "snapshot"
            assert compact_model.blast_radius is not None
            assert compact_model.blast_radius.direct_count == 47
            assert compact_model.blast_radius.affected_subject_count == 24
            assert compact_model.blast_radius.roots == ()
            assert compact_model.blast_radius.dependents == ()
            assert compact_model.blast_radius.affected_subjects == ()
            # Even str() on the compacted summary surfaces the blast-radius count line.
            assert "47 downstream Claims across 24 Subjects" in str(compact_model)

            # 2. `--expand all` reproduces the full pre-D4 payload; compact is >10x smaller.
            full_out = _run_cli("--json", "--expand", "all")
            full_bytes = len(full_out.encode("utf-8"))
            full_model = ProposalReviewSummary.model_validate_json(full_out)
            assert len(full_model.changes) == 10
            assert len(full_model.groups) == 2
            assert full_model.blast_radius is not None
            assert len(full_model.blast_radius.roots) == 25
            assert len(full_model.blast_radius.dependents) == 47
            assert compact_bytes < 4_000, f"expected compact JSON < 4 KB, got {compact_bytes}"
            assert full_bytes > 35_000, f"expected full JSON > 35 KB, got {full_bytes}"
            assert full_bytes / compact_bytes > 10

            # 3. Granular expansion flags expand only the requested sections.
            changes_only = ProposalReviewSummary.model_validate_json(
                _run_cli("--json", "--include-changes")
            )
            assert len(changes_only.changes) == 10
            assert changes_only.groups == ()
            assert changes_only.blast_radius is not None
            assert changes_only.blast_radius.dependents == ()

            paged_changes = ProposalReviewSummary.model_validate_json(
                _run_cli("--json", "--changes-from", "0")
            )
            assert len(paged_changes.changes) == 10
            assert paged_changes.groups == ()

            groups_only = ProposalReviewSummary.model_validate_json(
                _run_cli("--json", "--include-groups")
            )
            assert groups_only.changes == ()
            assert len(groups_only.groups) == 2
            assert groups_only.blast_radius is not None
            assert groups_only.blast_radius.dependents == ()

            blast_only = ProposalReviewSummary.model_validate_json(
                _run_cli("--json", "--include-blast-radius")
            )
            assert blast_only.changes == ()
            assert blast_only.groups == ()
            assert blast_only.blast_radius is not None
            assert len(blast_only.blast_radius.roots) == 25
            assert len(blast_only.blast_radius.dependents) == 47

            # 4. Backward compatibility: HTTP default returns full summary; --detail --json works.
            http_default = transport.review_proposal(instance_id, proposal_id)
            assert isinstance(http_default, ProposalReviewSummary)
            assert len(http_default.changes) == 10
            assert len(http_default.groups) == 2
            assert http_default.blast_radius is not None
            assert len(http_default.blast_radius.dependents) == 47

            detail_out = json.loads(_run_cli("--detail", "--json"))
            assert detail_out["tag"] == "playbill-proposal-review-v1"
            assert detail_out["candidate_digest"] == compact_model.candidate_digest

            # 5. Candidate-bound approval using the digest from compact --json lands cleanly.
            approve_res = CliRunner().invoke(
                cli,
                [
                    "--server-url",
                    "http://cruxible",
                    "--instance-id",
                    instance_id,
                    "proposal",
                    "approve",
                    proposal_id,
                    "--candidate-digest",
                    compact_model.candidate_digest,
                    "--signer-id",
                    "reviewer",
                    "--key",
                    str(reviewer.private_key_path),
                    "--yes",
                    "--json",
                ],
            )
            assert approve_res.exit_code == 0, approve_res.output
            approved_payload = json.loads(approve_res.stdout)
            assert approved_payload["candidate_digest"] == compact_model.candidate_digest
            assert approved_payload["activation"] is not None
            assert approved_payload["activation"]["accepted_coordinate"]["git_oid"]
    finally:
        get_playbill_manager().clear()
        reset_runtime_credential_store()
        reset_registry()
        reset_permissions()
