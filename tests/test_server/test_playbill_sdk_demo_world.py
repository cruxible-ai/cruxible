"""S1 acceptance: demo-world beat 1 through the public SDK and HTTP daemon."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated

import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient

from cruxible_client import Cruxible, Field, Subject
from cruxible_client.advanced import (
    Duration,
    SubjectRef,
)
from cruxible_client.authoring.bind import bind_working_selection_input
from cruxible_client.authoring.examples import authoring_example
from cruxible_client.authoring.sdk_types import ClaimRole
from cruxible_client.contracts import ClaimViewRecord
from cruxible_client.contracts.artifacts import ArtifactIdentity
from cruxible_client.contracts.attestations import ApprovalStatement
from cruxible_client.contracts.authoring.inputs import (
    ClaimDispositionInput,
    ClaimInput,
    ClaimTypeInput,
    ContractInput,
    LiteralObjectInput,
    ProcedureInput,
    QueryDefinitionInput,
    SelfSourceInput,
    SubjectInput,
)
from cruxible_client.contracts.captures import (
    COORDINATOR_SELF_SOURCE_CAPTURE_CONTRACT,
    capture_contract_digest,
    capture_contract_path,
    render_capture_contract,
)
from cruxible_client.contracts.claim_type_inputs import (
    ClaimTypeInputRecord,
    lower_claim_type_input,
)
from cruxible_client.contracts.claim_types import ClaimEvidenceFreshness, ClaimType
from cruxible_client.contracts.get_reads import GetProcedureCard, GetRequest
from cruxible_client.contracts.policies import (
    ClaimAdmissionPolicy,
    ClaimEvidenceAdmissionPolicy,
    ClaimEvidenceAdmissionRule,
    ClaimResolutionPolicy,
)
from cruxible_client.contracts.procedures.authored import ProjectStep, ReadStep
from cruxible_client.contracts.query.definitions import QueryDefinition, QueryEvaluationPolicy
from cruxible_client.contracts.query.grammar import (
    QueryBudgets,
    QueryClaimPresenceFilter,
    QueryEntry,
    QueryProjection,
    QueryProjectionField,
    QuerySubjectFieldRef,
)
from cruxible_client.contracts.shapes import ContractRef, NestedType
from cruxible_client.contracts.write import FileEvidence, WriteRequest
from cruxible_client.transport.http import CruxibleClient
from cruxible_core.cli.main import cli
from cruxible_core.ledger.signing import LocalEd25519ApprovalSigner
from cruxible_core.proposals.proposals import AuthenticatedActor, ProposalAdmissionRequest
from cruxible_core.runtime.playbill_manager import get_playbill_manager
from tests.core_support._claim_type_support import (
    claim_type_input_example,
    defaulted_claim_type_input_example,
)
from tests.support.procedures import (
    MAX_WALL_CLOCK,
    procedure_limits,
    procedure_spec_data,
)
from tests.support.scoped_query_oracle import _scoped_facts_answer_as_whole_facts  # noqa: F401

# Executor-only fixtures: these tests author Procedure step kinds the template
# closes at authoring (D-R37 h1) to cover their executor handlers (h3).
pytestmark = pytest.mark.executor_only


def _catalog(workspace: Path) -> None:
    (workspace / ".cruxible").mkdir()
    (workspace / "corpus").mkdir()
    (workspace / ".cruxible" / "files.yaml").write_text(
        """\
tag: playbill-source-catalog-v1
catalog_kind: portable
entries:
  - name: corpus.escalation-policy
    locator: corpus/escalation-policy.md
    document_id: escalation-policy
    document_kind: policy
    title: Escalation policy
    media_type: text/markdown
    governance_scope: [Document:escalation-policy]
  - name: corpus.infra-inventory
    locator: corpus/infra-inventory.md
    document_id: infra-inventory
    document_kind: inventory
    title: Infrastructure inventory
    media_type: text/markdown
    governance_scope: [Document:infra-inventory]
  - name: corpus.vuln-response-runbook
    locator: corpus/vuln-response-runbook.md
    document_id: vuln-response-runbook
    document_kind: runbook
    title: Vulnerability response runbook
    media_type: text/markdown
    governance_scope: [Document:vuln-response-runbook]
""",
        encoding="utf-8",
    )
    (workspace / "corpus" / "escalation-policy.md").write_text(
        "# Escalation and change policy\n\n"
        "Emergency changes require one approver from the platform-leads group.\n",
        encoding="utf-8",
    )
    (workspace / "corpus" / "infra-inventory.md").write_text(
        "# Service inventory — edge tier\n\n"
        "## payments-edge\n"
        "Runs nginx 1.24.0 with the lua-gateway module in the request path. "
        "Reachable from the public internet.\n\n"
        "## partner-api\n"
        "Runs nginx 1.24.0. The lua-gateway module is installed but disabled. VPN-only.\n\n"
        "## batch-ingest\n"
        "Runs nginx 1.22.1 without lua-gateway. Internal subnet only.\n",
        encoding="utf-8",
    )
    (workspace / "corpus" / "vuln-response-runbook.md").write_text(
        "# Vulnerability response runbook\n\n"
        "Critical internet-facing systems must patch within seventy-two hours.\n"
        "The KEV patch deadline tightens to forty-eight hours.\n"
        "Similarity is not verification: confirm the exact deployed version.\n",
        encoding="utf-8",
    )


def _claim_type_input_from_record(record: object) -> ClaimTypeInput:
    """Wrap a ClaimTypeInputRecord into a ClaimTypeInput definition for POST /write."""

    parsed = ClaimTypeInputRecord.model_validate(record.model_dump(mode="json"))  # type: ignore[attr-defined]
    return ClaimTypeInput(kind="claim_type", claim_type=lower_claim_type_input(parsed, tree={}))


def _land_subjects(
    pb: Cruxible,
    client: TestClient,
    instance_id: str,
    private_key_path: Path,
    *refs: str,
) -> None:
    """Accept the demo's Subjects first, each kind named by its slug (identity D1, D6).

    A Claim never creates the Subject it is about; core names new Subjects, so
    the world declares each kind and creates its Subjects by key in one change.
    """

    from tests.core_support._subject_kind_support import declare_by_slug

    with pb.tx(because="Name the demo's Subjects by their slugs.", accept="never") as tx:
        declare_by_slug(tx, *sorted({ref.partition("/")[0] for ref in refs}))
        for ref in refs:
            kind, _, slug = ref.partition("/")
            tx.add_definitions(SubjectInput(kind="subject", subject_kind=kind, key=slug))
    assert tx.receipt is not None and tx.receipt.proposal_id is not None, tx.receipt
    _approve_and_activate(client, instance_id, private_key_path, tx.receipt.proposal_id)
    pb.refresh()


def _approve_and_activate(
    client: TestClient,
    instance_id: str,
    private_key_path: Path,
    proposal_id: str,
) -> None:
    challenge_response = client.post(
        f"/api/v1/{instance_id}/proposals/{proposal_id}/approval-challenge",
        json={"signer_id": "reviewer"},
    )
    assert challenge_response.status_code == 200, challenge_response.text
    challenge = challenge_response.json()
    signer = LocalEd25519ApprovalSigner.open(
        signer_id="reviewer",
        private_key_path=private_key_path,
        expected_public_key=challenge["signer_principal"]["public_key"],
        forbidden_roots=(),
    )
    attestation = signer.sign(ApprovalStatement.model_validate(challenge["statement"]))
    approved = client.post(
        f"/api/v1/{instance_id}/proposals/{proposal_id}/approvals",
        json={"attestation": attestation.model_dump(mode="json")},
    )
    assert approved.status_code == 200, approved.text
    activated = approved.json()["activation"]
    assert activated["status"] == "accepted", approved.text


def _install_direct_capture_contract(
    client: TestClient,
    instance_id: str,
    private_key_path: Path,
) -> str:
    """Accept the built-in direct contract so lint has a real replacement target."""

    instance = get_playbill_manager().get(instance_id)
    base = instance.accepted_coordinate()
    tree = instance.tree_at(base.git_oid)
    from cruxible_client.contracts.captures import builtin_contract_for_write

    contract = builtin_contract_for_write(COORDINATOR_SELF_SOURCE_CAPTURE_CONTRACT, None)
    tree[capture_contract_path(contract.identity.name)] = render_capture_contract(contract)
    submitted = instance.proposal_service().submit(
        actor=AuthenticatedActor(actor_id="operator"),
        request=ProposalAdmissionRequest(
            target_ref="refs/proposals/operator/install-direct-capture-contract",
            proposed_base_oid=base.git_oid,
        ),
        candidate_tree=tree,
        timestamp="2026-08-29T12:00:00.000000Z",
    )
    assert submitted.candidate is not None
    _approve_and_activate(
        client,
        instance_id,
        private_key_path,
        submitted.admission.proposal_id,
    )
    instance.refresh()
    return capture_contract_digest(contract).tagged


def _claim_proof(transport: CruxibleClient, instance_id: str, claim_id: str) -> ClaimViewRecord:
    """One accepted Claim's full read, through get(detail="proof")."""

    proof = transport.get(instance_id, request=GetRequest(ref=claim_id, detail="proof")).proof
    return ClaimViewRecord.model_validate(proof)


def _accepted_claims(pb: Cruxible, predicate: str) -> list[str]:
    """Every accepted Claim of ``predicate`` across the demo's two Subject kinds."""

    return [
        entry.claim
        for kind in ("secops.policy", "secops.service")
        for row in pb.query(kind, select=[predicate], claims=True, limit=500).rows
        for entries in (row.get("claims") or {}).values()
        for entry in entries
        if entry.status == "accepted"
    ]


def test_empty_evidence_policy_is_candidate_through_cli_and_sdk(
    playbill_http: tuple[TestClient, str, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    http, instance_id, private_key_path = playbill_http
    _install_direct_capture_contract(http, instance_id, private_key_path)
    transport = CruxibleClient(base_url="http://cruxible")
    transport._client = http  # type: ignore[assignment]
    monkeypatch.setattr("cruxible_core.cli.commands._common._get_client", lambda: transport)
    definition = _claim_type_input_from_record(claim_type_input_example())
    write_doc = {
        "because": "Propose a ClaimType with an empty evidence policy.",
        "definitions": [definition.model_dump(mode="json")],
    }
    input_path = tmp_path / "claim-type-write.json"
    input_path.write_text(json.dumps(write_doc), encoding="utf-8")

    cli_result = CliRunner().invoke(
        cli,
        [
            "--server-url",
            "http://cruxible",
            "--instance-id",
            instance_id,
            "write",
            str(input_path),
            "--no-accept",
            "--json",
        ],
    )
    assert cli_result.exit_code == 0, cli_result.output
    cli_outcome = json.loads(cli_result.stdout)
    assert cli_outcome["status"] == "awaiting_approval"
    assert cli_outcome["proposal"] is not None

    workspace = tmp_path / "sdk-workspace"
    workspace.mkdir()
    _catalog(workspace)
    pb = Cruxible._from_client(transport, instance_id=instance_id, workspace=workspace)

    http_response = http.post(
        f"/api/v1/{instance_id}/write",
        json={
            "because": "Propose a ClaimType with an empty evidence policy.",
            "definitions": [definition.model_dump(mode="json")],
            "accept": "never",
        },
    )
    assert http_response.status_code == 200, http_response.text
    http_outcome = http_response.json()
    assert http_outcome["status"] == "awaiting_approval"

    with pb.tx(
        because="Propose a ClaimType with an empty evidence policy.",
        accept="never",
    ) as tx:
        tx.add_definitions(definition)
    assert tx.receipt is not None and tx.receipt.outcome is not None
    assert tx.receipt.outcome.status == "awaiting_approval"
    assert tx.receipt.proposal_id is not None

    # get is the one proposal read; the write outcome carries the ClaimType lint.
    assert pb.get(tx.receipt.proposal_id).value.verdict == "candidate"
    assert cli_outcome["lint"]["warnings"]
    assert len(cli_outcome["lint"]["warnings"]) == 2
    assert {warning["code"] for warning in cli_outcome["lint"]["warnings"]} == {
        "cruxible.claim_type.evidence_policy_admits_no_accepted_contract",
        "cruxible.claim_type.description_missing",
    }
    # Warning parity: CLI, HTTP and SDK lint the same definition identically.
    assert tx.receipt.outcome.lint is not None
    sdk_warnings = [item.model_dump(mode="json") for item in tx.receipt.outcome.lint.warnings]
    assert sdk_warnings == http_outcome["lint"]["warnings"]
    assert sdk_warnings == cli_outcome["lint"]["warnings"]


def test_cli_claim_type_input_is_accepted_in_a_fresh_world(
    playbill_http: tuple[TestClient, str, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    http, instance_id, private_key_path = playbill_http
    _install_direct_capture_contract(http, instance_id, private_key_path)
    transport = CruxibleClient(base_url="http://cruxible")
    transport._client = http  # type: ignore[assignment]
    monkeypatch.setattr("cruxible_core.cli.commands._common._get_client", lambda: transport)
    runner = CliRunner()
    example_payload = defaulted_claim_type_input_example().model_dump(mode="json")
    # The rule also names the accepted direct contract, by identity.
    rule = example_payload["evidence_admission_policy"]["rules"][0]
    rule["capture_contracts"] = sorted(
        [*rule["capture_contracts"], COORDINATOR_SELF_SOURCE_CAPTURE_CONTRACT.identity.qualified]
    )
    lowered = lower_claim_type_input(ClaimTypeInputRecord.model_validate(example_payload), tree={})
    write_doc = {
        "because": "Land the defaulted ClaimType example in a fresh world.",
        "definitions": [{"kind": "claim_type", "claim_type": lowered.model_dump(mode="json")}],
    }
    input_path = tmp_path / "claim-type-write.json"
    input_path.write_text(json.dumps(write_doc), encoding="utf-8")

    written = runner.invoke(
        cli,
        [
            "--server-url",
            "http://cruxible",
            "--instance-id",
            instance_id,
            "write",
            str(input_path),
            "--json",
        ],
    )

    assert written.exit_code == 0, written.output
    payload = json.loads(written.stdout)
    assert payload["status"] == "accepted"
    (warning,) = payload["lint"]["warnings"]
    assert warning["code"] == "cruxible.claim_type.description_missing"
    assert warning["field_path"] == "$.description"
    assert warning["replacement_rule_fragment"] == {
        "description": "<what one value of this field means>"
    }


def _assess_procedure(query: str) -> ProcedureInput:
    """The assess Procedure over the accepted policy query: one typed spec."""

    return ProcedureInput.model_validate(
        {
            "kind": "procedure",
            **procedure_spec_data(
                procedure="secops.vuln.assess",
                description="Classify a vulnerability from governed policy and service facts.",
                input={},
                output={"lane": "string"},
                activation="drain",
                steps=[
                    ReadStep(
                        read="policy_rows",
                        id="read-policy",
                        query=query.removeprefix("QueryDefinition:"),
                    ),
                    ProjectStep(
                        project="decision",
                        id="classify",
                        fields={
                            "truncated": {
                                "$ref": "step",
                                "step": "policy_rows",
                                "path": ["truncated"],
                            },
                            "lane": "standard",
                        },
                        output={"truncated": "bool", "lane": "string"},
                    ),
                    ProjectStep(
                        project="result",
                        fields={"lane": {"$ref": "step", "step": "decision", "path": ["lane"]}},
                        output={"lane": "string"},
                    ),
                ],
                returns="result",
                hard_caps=procedure_limits(
                    wall_clock=f"PT{MAX_WALL_CLOCK.microseconds // 1_000_000}S",
                    provider_calls=0,
                    capture_bytes=0,
                    items=200,
                    repeat_attempts=1,
                ),
            ),
        }
    )


class PatchSlaPolicy(Subject):
    """A security policy with a patch SLA deadline."""

    kind = "secops.policy"
    slug: Annotated[str, Field(key=True, max_len=128)]
    patch_sla: Annotated[int, Field(role="normative")]


def test_sdk_cold_claim_citing_a_file_needs_no_source_rule_and_passes_preflight(
    playbill_http: tuple[TestClient, str, Path],
    tmp_path: Path,
) -> None:
    http, instance_id, _private_key_path = playbill_http
    workspace = tmp_path / "lint-world"
    workspace.mkdir()
    _catalog(workspace)
    transport = CruxibleClient(base_url="http://cruxible")
    transport._client = http  # type: ignore[assignment]
    pb = Cruxible._from_client(transport, instance_id=instance_id, workspace=workspace)

    with pb.tx(because="The runbook fixes the KEV deadline.", dry_run=True) as tx:
        tx.schema(PatchSlaPolicy)
        tx.put(
            PatchSlaPolicy(slug="patch-sla", patch_sla=48),
            cite=FileEvidence(file="corpus/vuln-response-runbook.md", anchor="forty-eight hours"),
        )

    assert tx.receipt is not None and tx.receipt.outcome is not None
    assert tx.receipt.status == "would_accept", tx.receipt
    # A file citation needs no rule (2026-11-16): the field's default rule admits
    # workspace citations, so the lint proposes no per-source rule.
    warnings = tx.receipt.outcome.lint.warnings if tx.receipt.outcome.lint is not None else ()
    assert "cruxible.claim_type.anticipated_source_contract_omitted" not in {
        warning.code for warning in warnings
    }


def test_sdk_revises_an_existing_claim_using_refs_without_dependency_drafts(
    playbill_http: tuple[TestClient, str, Path],
    tmp_path: Path,
) -> None:
    http, instance_id, private_key_path = playbill_http
    workspace = tmp_path / "supersession-world"
    workspace.mkdir()
    _catalog(workspace)
    transport = CruxibleClient(base_url="http://cruxible")
    transport._client = http  # type: ignore[assignment]
    pb = Cruxible._from_client(transport, instance_id=instance_id, workspace=workspace)
    with pb.tx(
        because="The original runbook records a forty-eight-hour deadline.",
        accept="never",
    ) as tx:
        tx.schema(PatchSlaPolicy)
        tx.put(
            PatchSlaPolicy(slug="patch-sla", patch_sla=48),
            cite=FileEvidence(file="corpus/vuln-response-runbook.md", anchor="forty-eight hours"),
        )
    assert tx.receipt is not None and tx.receipt.proposal_id is not None, tx.receipt
    assert tx.receipt.outcome is not None
    original_coordinate = pb.coordinate
    _approve_and_activate(http, instance_id, private_key_path, tx.receipt.proposal_id)
    assert pb.coordinate == original_coordinate
    claim_id = next(
        change.claim
        for change in tx.receipt.outcome.changes
        if change.field == "patch_sla" and change.claim is not None
    )

    # Without refreshing, at="head" resolves against the daemon's current head.
    with pb.tx(
        at="head",
        because="Resolve accepted dependencies at the daemon's current coordinate.",
        accept="never",
    ) as unrefreshed_tx:
        unrefreshed_tx.update_raw(
            "secops.policy",
            "patch-sla",
            patch_sla=72,
            role="normative",
            cite=FileEvidence(file="corpus/vuln-response-runbook.md", anchor="seventy-two hours"),
        )
    assert unrefreshed_tx.receipt is not None
    assert unrefreshed_tx.receipt.status == "proposed"
    assert unrefreshed_tx.receipt.outcome is not None
    assert unrefreshed_tx.receipt.outcome.status == "awaiting_approval"
    assert pb.coordinate == original_coordinate

    missing_revision_id = "CLM-" + "f" * 32
    missing_outcome = transport.write(
        instance_id,
        request=WriteRequest.model_validate(
            {
                "because": "A missing revision remains a located authoring refusal.",
                "definitions": [
                    {
                        "kind": "claim",
                        "subject": "secops.policy/patch-sla",
                        "predicate": "secops.policy.patch_sla",
                        "object": {"kind": "literal", "value": 72},
                        "role": "normative",
                        "rationale": "A missing revision remains a located authoring refusal.",
                        "source": {
                            "kind": "self_source",
                            "body": "seventy-two hours\n",
                        },
                        "revises": missing_revision_id,
                    }
                ],
                "dry_run": True,
            }
        ),
    )
    assert missing_outcome.refused
    assert missing_outcome.frontier is not None
    assert any(
        item.code
        in {
            "cruxible.authoring.claim_predecessor_not_found",
            "cruxible.authoring.reference_absent_at_minted_coordinate",
        }
        for item in missing_outcome.frontier.diagnostics
    )

    pb.refresh()
    predecessor = _claim_proof(transport, instance_id, claim_id)

    current = pb.next(expiring_within=Duration.days(count=7))
    assert "workspace_sources" in current.observed_domains
    assert not any(item.reason == "citation_drifted" for item in current.items)
    runbook = workspace / "corpus" / "vuln-response-runbook.md"
    original_runbook = runbook.read_text(encoding="utf-8")
    runbook.write_text(original_runbook + "\nAn ungoverned source edit.\n", encoding="utf-8")
    unrelated = pb.next(expiring_within=Duration.days(count=7))
    assert not any(item.reason == "citation_drifted" for item in unrelated.items)
    runbook.write_text(
        original_runbook.replace("forty-eight hours", "forty-nine hours"),
        encoding="utf-8",
    )
    drifted = pb.next(expiring_within=Duration.days(count=7))
    drift = next(item for item in drifted.items if item.reason == "citation_drifted")
    assert drift.subject_identity == "secops.policy/patch-sla#patch_sla"
    assert drift.detail["drift_state"] == "changed"
    assert drift.detail["logical_source"] == {
        "tag": "playbill-logical-source-identity-v1",
        "plane": "external",
        "identity": "corpus.vuln-response-runbook",
    }
    # The repair re-binds the Claim to the redrifted source (the value stays):
    # one change of the typed write on every profile, retire beside it.
    from cruxible_client.contracts.claim_handles import short_claim_id

    expected_handle = short_claim_id(claim_id)
    assert drift.repair.operation == "cruxible.rebind"
    assert drift.repair.required_change == "rebind_or_retire_drifted_claim"
    assert drift.repair.arguments["source_id"] == "corpus.vuln-response-runbook"
    assert drift.repair.arguments["claim_id"] == expected_handle
    assert drift.repair.command is not None
    assert drift.repair.command.startswith(f'cx.rebind("{expected_handle}", citation=')
    runbook.write_text(original_runbook, encoding="utf-8")
    reverted = pb.next(expiring_within=Duration.days(count=7))
    assert not any(item.reason == "citation_drifted" for item in reverted.items)

    # Because POST /write registered corpus.vuln-response-runbook as a governed
    # Source, removing the legacy files.yaml entry still observes the file on
    # disk; moving the file away makes the citation unobserved.
    catalog = workspace / ".cruxible" / "files.yaml"
    original_catalog = catalog.read_text(encoding="utf-8")
    catalog.write_text(
        original_catalog.split("  - name: corpus.vuln-response-runbook\n", maxsplit=1)[0],
        encoding="utf-8",
    )
    still_governed = pb.next(expiring_within=Duration.days(count=7))
    assert not any(item.reason == "citation_drifted" for item in still_governed.items)
    catalog.write_text(original_catalog, encoding="utf-8")

    runbook.rename(workspace / "temporarily-unavailable-runbook.md")
    unavailable = pb.next(expiring_within=Duration.days(count=7))
    gone_drift = next(
        item
        for item in unavailable.items
        if item.reason == "citation_drifted" and item.detail.get("drift_state") == "gone"
    )
    assert gone_drift.subject_identity == "secops.policy/patch-sla#patch_sla"
    assert gone_drift.detail["logical_source"] == {
        "tag": "playbill-logical-source-identity-v1",
        "plane": "external",
        "identity": "corpus.vuln-response-runbook",
    }
    missing_binding = next(
        item for item in unavailable.items if item.reason == "workspace_binding_missing"
    )
    assert missing_binding.detail["source_id"] == "corpus.vuln-response-runbook"
    (workspace / "temporarily-unavailable-runbook.md").rename(runbook)

    with pb.tx(
        because="The existing governed policy now uses its seventy-two-hour boundary.",
        accept="never",
    ) as rev_tx:
        rev_tx.update_raw(
            "secops.policy",
            "patch-sla",
            patch_sla=72,
            role="normative",
            cite=FileEvidence(file="corpus/vuln-response-runbook.md", anchor="seventy-two hours"),
        )
    assert rev_tx.receipt is not None and rev_tx.receipt.proposal_id is not None, rev_tx.receipt
    _approve_and_activate(http, instance_id, private_key_path, rev_tx.receipt.proposal_id)

    successor = _claim_proof(transport, instance_id, claim_id)
    facts = {fact["schema_id"]: fact["value"] for fact in successor.facts}
    assert facts["cruxible.claim.statement"]["object"]["value"] == 72
    assert successor.envelope["predecessor_digest"] is not None
    assert successor.envelope["identity"] == predecessor.envelope["identity"]

    # The successor retains the predecessor's historical citation, but only the
    # new revision's admitted verdict Capture belongs in the repair inventory.
    pb.refresh()
    runbook.write_text(
        original_runbook.replace("forty-eight hours", "forty-nine hours"),
        encoding="utf-8",
    )
    after_successor = pb.next(expiring_within=Duration.days(count=7))
    assert all(item.reason != "citation_drifted" for item in after_successor.items)


def test_shipped_claim_type_and_flow_a_examples_compose_to_a_supported_claim(
    playbill_http: tuple[TestClient, str, Path],
    tmp_path: Path,
) -> None:
    http, instance_id, private_key_path = playbill_http
    transport = CruxibleClient(base_url="http://cruxible")
    transport._client = http  # type: ignore[assignment]
    workspace = tmp_path / "example-workspace"
    workspace.mkdir()
    _catalog(workspace)
    pb = Cruxible._from_client(transport, instance_id=instance_id, workspace=workspace)

    _land_subjects(pb, http, instance_id, private_key_path, "project.work_item/replace-me")
    pb.refresh()

    claim_type_input = defaulted_claim_type_input_example()
    ct_outcome = transport.write(
        instance_id,
        request=WriteRequest(
            because="Land example ClaimType.",
            definitions=(_claim_type_input_from_record(claim_type_input),),
            accept="never",
        ),
    )
    assert ct_outcome.proposal is not None, ct_outcome
    _approve_and_activate(
        http,
        instance_id,
        private_key_path,
        ct_outcome.proposal.proposal_id,
    )

    claim_input = ClaimInput.model_validate(
        authoring_example("claim-flow-a").model_dump(mode="json")
    )
    assert claim_input.predicate == claim_type_input.predicate
    bound = bind_working_selection_input(
        claim_input,
        content=b"status: replace-me\n",
        anchor="replace-me",
    )
    assert bound.statement.predicate == claim_type_input.predicate
    (workspace / "status.md").write_text("status: replace-me\n", encoding="utf-8")
    with pb.tx(because="Land Flow-A example Claim.", accept="never") as claim_tx:
        claim_tx.update_raw(
            "project.work_item",
            "replace-me",
            {claim_input.predicate: "replace-me"},
            role=claim_input.role,
            cite=FileEvidence(file="status.md", anchor="replace-me"),
        )
    assert claim_tx.receipt is not None and claim_tx.receipt.proposal_id is not None, (
        claim_tx.receipt
    )
    _approve_and_activate(
        http,
        instance_id,
        private_key_path,
        claim_tx.receipt.proposal_id,
    )
    pb.refresh()
    rows = pb.query(
        "project.work_item",
        select=["project.work_item.status"],
        claims=True,
        limit=10,
    ).rows
    claim_id = next(
        entry.claim
        for row in rows
        for entries in (row.get("claims") or {}).values()
        for entry in entries
        if entry.status == "accepted"
    )
    explained = transport.get(instance_id, request=GetRequest(ref=claim_id, detail="why")).why
    assert explained is not None and explained["verdict"]["verdict"] == "supported"


def test_demo_world_beat_one_converts_corpus_through_one_sdk_program(
    playbill_http: tuple[TestClient, str, Path],
    tmp_path: Path,
) -> None:
    http, instance_id, private_key_path = playbill_http
    workspace = tmp_path / "demo-world"
    workspace.mkdir()
    _catalog(workspace)
    transport = CruxibleClient(base_url="http://cruxible")
    transport._client = http  # type: ignore[assignment]
    pb = Cruxible._from_client(transport, instance_id=instance_id, workspace=workspace)
    _land_subjects(
        pb,
        http,
        instance_id,
        private_key_path,
        "secops.policy/patch-sla",
        "secops.policy/exposure",
        "secops.policy/response-guidance",
        "secops.service/payments-edge",
        "secops.service/partner-api",
        "secops.service/batch-ingest",
    )

    shape = ContractInput(
        kind="contract",
        name="secops.triage-fact",
        version=1,
        fields={
            "fact": "string{max_len: 256}?",
            "hours": "int?",
            "deadline_hours": "int?",
            "value": "bool?",
            "nginx": "string{max_len: 256}?",
            "lua_gateway": "enum[request_path, disabled, absent]?",
            "reachable": "enum[internet, vpn_only, internal]?",
        },
    )
    triage_predicate = "secops.vuln.triage_decision"
    triage_type = ClaimTypeInput(
        kind="claim_type",
        claim_type=ClaimType(
            identity=ArtifactIdentity(kind="ClaimType", name=triage_predicate),
            predicate=triage_predicate,
            allowed_subject_kinds=("secops.policy", "secops.service"),
            value=NestedType(contract=ContractRef(name="secops.triage-fact", version=1)),
            cardinality="many",
            permitted_roles=("normative", "observation"),
            evidence_admission_policy=ClaimEvidenceAdmissionPolicy(
                rules=(
                    ClaimEvidenceAdmissionRule(
                        rule_id="self",
                        claim_roles=("normative", "observation"),
                        capture_contracts=(COORDINATOR_SELF_SOURCE_CAPTURE_CONTRACT.identity.name,),
                        capture_contract_families=("workspace_file",),
                        admission="direct",
                        subject_binding="exact_claim_subject",
                    ),
                )
            ),
            admission_policy=ClaimAdmissionPolicy(),
            resolution_policy=ClaimResolutionPolicy(
                cardinality="many",
                eligible_verdicts=("supported",),
                selector="all",
            ),
            default_role="normative",
            evidence_requirement="self",
            revision_evidence="replace",
            evidence_freshness=ClaimEvidenceFreshness.model_validate(
                {"stale_after": {"microseconds": 90 * 86_400 * 1_000_000}}
            ),
        ),
    )

    with pb.tx(because="Declare triage Contract.", accept="never") as shape_tx:
        shape_tx.add_definitions(shape)
    assert shape_tx.receipt is not None and shape_tx.receipt.proposal_id is not None, (
        shape_tx.receipt
    )
    _approve_and_activate(http, instance_id, private_key_path, shape_tx.receipt.proposal_id)
    pb.refresh()

    with pb.tx(because="Declare triage ClaimType.", accept="never") as tx:
        tx.add_definitions(triage_type)
    assert tx.receipt is not None and tx.receipt.proposal_id is not None, tx.receipt
    _approve_and_activate(http, instance_id, private_key_path, tx.receipt.proposal_id)
    pb.refresh()

    def _anchor_line(rel_path: str, anchor: str) -> str:
        text = (workspace / rel_path).read_text(encoding="utf-8")
        assert anchor in text
        return f"{rel_path}: {anchor}\n"

    with pb.tx(
        because="The runbook fixes the KEV deadline independently of severity.",
        accept="never",
    ) as kev_tx:
        kev_tx.add_definitions(
            ClaimInput(
                kind="claim",
                subject="secops.policy/patch-sla",
                predicate=triage_predicate,
                object=LiteralObjectInput(
                    kind="literal",
                    value={"fact": "kev_listed_deadline", "hours": 48},
                ),
                role="normative",
                rationale="The runbook fixes the KEV deadline independently of severity.",
                source=SelfSourceInput(
                    kind="self_source",
                    body=_anchor_line(
                        "corpus/vuln-response-runbook.md",
                        "tightens to forty-eight hours",
                    ),
                ),
            )
        )
    assert kev_tx.receipt is not None and kev_tx.receipt.proposal_id is not None, kev_tx.receipt
    _approve_and_activate(http, instance_id, private_key_path, kev_tx.receipt.proposal_id)
    pb.refresh()
    kev_handle = _accepted_claims(pb, triage_predicate)[0]
    kev_identity = str(
        _claim_proof(transport, instance_id, kev_handle).envelope["identity"]
    ).removeprefix("Claim:")

    with pb.tx(
        because="The runbook fixes the exposed critical deadline.",
        accept="never",
    ) as crit_tx:
        crit_tx.add_definitions(
            ClaimInput(
                kind="claim",
                subject="secops.policy/patch-sla",
                predicate=triage_predicate,
                object=LiteralObjectInput(
                    kind="literal",
                    value={"fact": "exposed_critical_deadline", "hours": 72},
                ),
                role="normative",
                rationale="The runbook fixes the exposed critical deadline.",
                source=SelfSourceInput(
                    kind="self_source",
                    body=_anchor_line(
                        "corpus/vuln-response-runbook.md",
                        "within seventy-two hours",
                    ),
                ),
                dispositions=(ClaimDispositionInput(claim_id=kev_identity, disposition="support"),),
            )
        )
    assert crit_tx.receipt is not None and crit_tx.receipt.proposal_id is not None, crit_tx.receipt
    _approve_and_activate(http, instance_id, private_key_path, crit_tx.receipt.proposal_id)
    pb.refresh()

    remaining_facts = (
        (
            "secops.policy",
            "exposure",
            ClaimRole.NORMATIVE.value,
            {"fact": "similar_version_is_verification", "value": False},
            "corpus/vuln-response-runbook.md",
            "Similarity is not verification",
        ),
        (
            "secops.service",
            "payments-edge",
            ClaimRole.OBSERVATION.value,
            {
                "nginx": "1.24.0",
                "lua_gateway": "request_path",
                "reachable": "internet",
            },
            "corpus/infra-inventory.md",
            "Runs nginx 1.24.0 with the lua-gateway module in the request path",
        ),
        (
            "secops.service",
            "partner-api",
            ClaimRole.OBSERVATION.value,
            {"nginx": "1.24.0", "lua_gateway": "disabled", "reachable": "vpn_only"},
            "corpus/infra-inventory.md",
            "The lua-gateway module is installed but disabled",
        ),
        (
            "secops.service",
            "batch-ingest",
            ClaimRole.OBSERVATION.value,
            {"nginx": "1.22.1", "lua_gateway": "absent", "reachable": "internal"},
            "corpus/infra-inventory.md",
            "Runs nginx 1.22.1 without lua-gateway",
        ),
    )
    for kind, subject_id, role, value, source_path, anchor in remaining_facts:
        with pb.tx(
            because="Compile one explicit demo-world fact from its corpus sentence.",
            accept="never",
        ) as fact_tx:
            fact_tx.add_definitions(
                ClaimInput(
                    kind="claim",
                    subject=f"{kind}/{subject_id}",
                    predicate=triage_predicate,
                    object=LiteralObjectInput(kind="literal", value=value),
                    role=role,
                    rationale="Compile one explicit demo-world fact from its corpus sentence.",
                    source=SelfSourceInput(
                        kind="self_source",
                        body=_anchor_line(source_path, anchor),
                    ),
                )
            )
        assert fact_tx.receipt is not None and fact_tx.receipt.proposal_id is not None, (
            fact_tx.receipt
        )
        _approve_and_activate(http, instance_id, private_key_path, fact_tx.receipt.proposal_id)
        pb.refresh()

    assert len(_accepted_claims(pb, triage_predicate)) == 6
    with pb.tx(
        because="Expose the governed emergency deadline as an ordinary sourced Claim.",
        accept="never",
    ) as guidance_tx:
        guidance_tx.add_definitions(
            ClaimInput(
                kind="claim",
                subject="secops.policy/response-guidance",
                predicate=triage_predicate,
                object=LiteralObjectInput(
                    kind="literal",
                    value={"deadline_hours": 48, "fact": "governed_emergency_deadline"},
                ),
                role="normative",
                rationale="Expose the governed emergency deadline as an ordinary sourced Claim.",
                source=SelfSourceInput(
                    kind="self_source",
                    body=_anchor_line(
                        "corpus/vuln-response-runbook.md",
                        "forty-eight hours",
                    ),
                ),
            )
        )
    assert guidance_tx.receipt is not None and guidance_tx.receipt.proposal_id is not None
    _approve_and_activate(http, instance_id, private_key_path, guidance_tx.receipt.proposal_id)
    pb.refresh()

    query = QueryDefinition(
        identity=ArtifactIdentity(kind="QueryDefinition", name="secops.policy.guidance"),
        description="List policy subjects that carry governed response decisions.",
        entry=QueryEntry(binding="policy", subject_kinds=("secops.policy",)),
        where=QueryClaimPresenceFilter(binding="policy", predicate=triage_predicate),
        result_binding="policy",
        result_shape="subject",
        result_cardinality="many",
        dedupe="subject",
        projection=QueryProjection(
            fields=(
                QueryProjectionField(
                    name="policy_id",
                    value=QuerySubjectFieldRef(binding="policy", field="subject_id"),
                ),
            )
        ),
        evaluation_policy=QueryEvaluationPolicy(
            visible_verdicts=("supported",),
            visible_currency=("current",),
            conflict_behavior="surface_conflicts",
        ),
        default_budgets=QueryBudgets(max_results=10, max_traversal_depth=0),
        maximum_budgets=QueryBudgets(max_results=50, max_traversal_depth=0),
    )
    with pb.tx(because="Declare demo policy guidance query.", accept="never") as query_tx:
        query_tx.add_definitions(
            QueryDefinitionInput(kind="query_definition", query_definition=query)
        )
    assert query_tx.receipt is not None and query_tx.receipt.proposal_id is not None
    _approve_and_activate(http, instance_id, private_key_path, query_tx.receipt.proposal_id)
    pb.refresh()
    queried = pb.query(name=query.identity.name, receipt="full").page.receipt.replay
    assert queried is not None
    assert queried.result.verdict == "completed"
    assert "response-guidance" in {
        field.value
        for row in queried.result.rows
        for field in row.fields
        if field.name == "policy_id"
    }

    with pb.tx(because="Declare assess Procedure.", accept="never") as proc_tx:
        proc_tx.add_definitions(_assess_procedure(query.identity.qualified))
    assert proc_tx.receipt is not None and proc_tx.receipt.proposal_id is not None
    _approve_and_activate(http, instance_id, private_key_path, proc_tx.receipt.proposal_id)
    pb.refresh()

    policy_address = "secops.policy/patch-sla"
    assert pb.get(SubjectRef(policy_address, pb.coordinate)).ref.address == policy_address
    accepted = pb.accepted_procedure("secops.vuln.assess")
    card = pb.get(accepted.ref).value
    assert isinstance(card, GetProcedureCard)
    assert card.runnable == "direct"
    assert card.unsupported_nodes == ()
