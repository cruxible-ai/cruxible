"""Live end-to-end coverage for every production Capture verifier caller."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from cruxible_client.contracts.authoring.models import (
    ClaimAuthoringPayload,
    ClaimDependencyDrafts,
    ExistingCaptureCitationSource,
)
from cruxible_client.contracts.canonical import Sha256Value, canonical_bytes, typed_digest
from cruxible_client.contracts.capture_contract_inputs import (
    CaptureContractInputRecord,
    lower_capture_contract_input,
)
from cruxible_client.contracts.captures import (
    CaptureContract,
    CaptureRunCoordinate,
    build_procedure_capture_v2,
    capture_components,
    capture_contract_digest,
    capture_contract_path,
    render_capture_contract,
)
from cruxible_client.contracts.claim_types import claim_type_path, render_claim_type
from cruxible_client.contracts.policies import (
    ClaimEvidenceAdmissionPolicy,
    ClaimEvidenceAdmissionRule,
)
from cruxible_client.contracts.providers import provider_path, render_provider
from cruxible_client.contracts.subjects import render_subject, subject_path
from cruxible_client.contracts.temporal import format_datetime
from cruxible_core.authoring.coordinator import AuthoringIntentCoordinator
from cruxible_core.authoring.lowering import lower_authoring
from cruxible_core.authoring.store import AuthoringIntentStore
from cruxible_core.exhaust import (
    LocalJournalBackend,
    ProcedureJournalRecordDraftV1,
    journal_payload_bytes,
)
from cruxible_core.procedures.egress import (
    ProcedureProducerReceiptV1,
    TerminalEgressChildReceiptV1,
    TerminalEgressReceiptV2,
    procedure_producer_receipt_digest,
)
from cruxible_core.procedures.execution import ProcedureExecutor
from cruxible_core.procedures.reference_binding import authored_procedure
from cruxible_core.proposals.proposals import AuthenticatedActor
from cruxible_core.runtime.instance import PlaybillInstance
from cruxible_core.service.evidence.claim_attestations import service_append_claim_attestation
from tests.core_support._light_capture_support import record_contract as capture_contract
from tests.core_support._support import generate_client
from tests.support.procedures import procedure_members
from tests.test_authoring.test_authoring_existing_capture import _activate
from tests.test_authoring.test_authoring_preflight import _working_payload
from tests.test_claims.test_claim_attestation_service import _request
from tests.test_claims.test_claims import _claim_type, _subject
from tests.test_indexes.test_resolution_contracts import _accept_tree
from tests.test_procedures.p2b4_unit1.test_source_v4_runtime import (
    _acquisition_rules,
    _payloads,
    _source_fixture,
    _source_provider,
    _SourceInvoker,
    source_contract_files,
)
from tests.test_procedures.test_procedure_execution import _Authority, _Contracts


def _instance(root: Path) -> tuple[PlaybillInstance, object]:
    managed = root / "managed"
    owner = generate_client(
        root,
        managed_root=managed,
        principal_id="owner",
        roles=("owner",),
    )
    reviewer = generate_client(
        root,
        managed_root=managed,
        principal_id="reviewer",
        roles=("reviewer",),
    )
    return (
        PlaybillInstance.initialize(
            managed,
            instance_id="instance-a",
            client_principals=(owner.principal, reviewer.principal),
            workspace_roots=(root / "workspace",),
            timestamp="2026-09-02T12:00:00.000000Z",
        ),
        owner,
    )


@dataclass(frozen=True)
class ProducedCaptures:
    """An instance whose accepted Procedure ran once and journaled what it produced."""

    instance: PlaybillInstance
    owner: object
    contract: CaptureContract
    terminal_contract: CaptureContract
    records: tuple[Any, ...]
    payloads: tuple[Any, ...]
    run_id: str

    def contract_for(self, envelope):
        return (
            self.contract
            if envelope.capture_contract_digest == capture_contract_digest(self.contract).tagged
            else self.terminal_contract
        )

    def payload(self, event_kind: str) -> dict[str, Any]:
        kinds = [stored.record.event_kind for stored in self.records]
        value = self.payloads[kinds.index(event_kind)]
        assert isinstance(value, dict)
        return value


def run_capture_producers(
    tmp_path: Path,
    *,
    include_terminal: bool = True,
) -> ProducedCaptures:
    """Accept a Source Procedure under an admitting ClaimType and run it once.

    The Source acquisition journals ``produced_capture`` when its rule selects
    the read; with ``include_terminal`` an ``emit_capture`` terminal emits a v2
    Procedure Capture of the same result.
    """

    instance, owner = _instance(tmp_path)
    contract = capture_contract()
    terminal_contract = lower_capture_contract_input(
        CaptureContractInputRecord(
            name="test.procedure-output", shape="procedure_output", max_bytes=4096
        ),
        named=True,
    )
    contract_digest = capture_contract_digest(contract).tagged
    shell = _subject()
    claim_type = _claim_type().model_copy(
        update={
            "evidence_admission_policy": ClaimEvidenceAdmissionPolicy(
                rules=(
                    ClaimEvidenceAdmissionRule(
                        rule_id="live-v2-capture",
                        claim_roles=("normative", "observation"),
                        capture_contracts=tuple(
                            sorted((contract.identity.name, terminal_contract.identity.name))
                        ),
                        admission="direct",
                        subject_binding="exact_claim_subject",
                    ),
                )
            )
        }
    )
    tree = instance.tree_at(instance.accepted_coordinate().git_oid)
    tree[subject_path(shell.subject_kind, shell.subject_id)] = render_subject(shell)
    tree[claim_type_path(claim_type.predicate)] = render_claim_type(claim_type)
    tree[capture_contract_path(contract.identity.name)] = render_capture_contract(contract)
    tree[capture_contract_path(terminal_contract.identity.name)] = render_capture_contract(
        terminal_contract
    )
    _accept_tree(
        instance,
        owner,
        tree,
        timestamp="2026-09-02T12:01:00.000000Z",
        proposal_name="v2-capture-surface",
    )

    runtime_root = tmp_path / "runtime"
    runtime_root.mkdir()
    accepted, prepared, fixture, policy, _contract = _source_fixture(
        runtime_root,
        include_terminal=False,
        contract=contract,
        terminal_contract=terminal_contract,
    )
    provider = _source_provider()
    tree = instance.tree_at(instance.accepted_coordinate().git_oid)
    tree.update(source_contract_files())
    tree[provider_path(provider.provider.identity.name)] = render_provider(provider.provider)
    tree.update(procedure_members(authored_procedure(accepted)))
    _accept_tree(
        instance,
        owner,
        tree,
        timestamp="2026-09-02T12:02:00.000000Z",
        proposal_name="v2-capture-producers",
    )

    journal_root = instance.root / instance.descriptor.storage.exhaust / "procedure-runs"
    journal_root.mkdir()
    fixture.journal = LocalJournalBackend(journal_root)
    fixture.bodies = instance.body_store()
    head = fixture.journal.read_head(
        prepared.admission.journal_stream,
        prepared.admission.journal_partition_id,
    )
    fixture.journal.activate_writer(
        prepared.admission.journal_stream,
        prepared.admission.journal_partition_id,
        fencing_token="writer",
        expected_head=head,
    )
    result = ProcedureExecutor(
        journal=fixture.journal,
        bodies=fixture.bodies,
        run_index=fixture.run_index,
        fencing_token="writer",
        activation_authority=_Authority(accepted.artifact_digest),
        contract_validator=_Contracts(),
        provider_runtime_invoker=_SourceInvoker(
            observed_at=prepared.admission.occurrence_evaluation_time,
            coordinate_type=capture_components(contract).coordinate_schema_pins[0].target.name,
        ),
        capture_contracts={
            contract_digest: contract,
            capture_contract_digest(terminal_contract).tagged: terminal_contract,
        },
        acquisition_rules=_acquisition_rules(policy),
    ).execute(prepared, accepted)
    assert result.status == "succeeded", result
    if include_terminal:
        # Synthesize one frozen historical emit_capture terminal_egress record so
        # production-proof consumers keep verifying both live CallNode and historical
        # emit_capture arms after CaptureEgressNode execution retirement.
        terminal_contract_digest = capture_contract_digest(terminal_contract).tagged
        item_manifest_digest = typed_digest(
            Sha256Value,
            "playbill-test-terminal-item-manifest-v1",
            {"run_id": prepared.admission.run_id, "node_id": "emit"},
        ).tagged
        producer_receipt = ProcedureProducerReceiptV1(
            admission_binding_digest=prepared.admission.admission_binding_digest,
            run_id=prepared.admission.run_id,
            accepted_coordinate=prepared.admission.accepted_coordinate,
            procedure_identity=accepted.procedure.identity,
            procedure_artifact_digest=accepted.artifact_digest,
            terminal_node_id="emit",
            item_manifest_digests=(item_manifest_digest,),
            capture_contract_digest=terminal_contract_digest,
        )
        producer_receipt_digest = procedure_producer_receipt_digest(producer_receipt)
        built = build_procedure_capture_v2(
            store=fixture.bodies,
            contract=terminal_contract,
            source_body=canonical_bytes({"answer": 42}),
            run_coordinate=CaptureRunCoordinate(
                run_kind="procedure",
                run_id=prepared.admission.run_id,
                bound_generation=prepared.admission.accepted_coordinate.generation_root,
                executable_identity=accepted.procedure.identity,
                executable_digest=accepted.artifact_digest,
            ),
            producer_receipt_digest=producer_receipt_digest,
            producer=accepted.procedure.identity,
            producer_binding_digest=accepted.artifact_digest,
            observed_at=prepared.admission.occurrence_evaluation_time,
        )
        terminal_receipt = TerminalEgressReceiptV2(
            kind="emit_capture",
            run_id=prepared.admission.run_id,
            node_id="emit",
            disposition="emitted",
            bound_artifact_digest=terminal_contract_digest,
            children=(
                TerminalEgressChildReceiptV1(
                    child_index=0,
                    item_key="result",
                    egress_digest=built.capture_digest,
                ),
            ),
            producer_receipt_digest=producer_receipt_digest,
        )
        for event_kind, event_payload in (
            (
                "terminal_egress",
                {
                    "node_id": "emit",
                    "kind": "emit_capture",
                    "verdict": "delivered",
                    "children": [
                        {
                            "child_index": 0,
                            "item_key": "result",
                            "manifest_digest": item_manifest_digest,
                        }
                    ],
                    "receipt": terminal_receipt.model_dump(mode="json"),
                },
            ),
            (
                "produced_capture",
                {
                    "tag": "playbill-procedure-produced-capture-v1",
                    "node_id": "emit",
                    "capture_digest": built.capture_digest,
                    "capture_contract_digest": terminal_contract_digest,
                    "producer_receipt_digest": producer_receipt_digest,
                    "observed_at": format_datetime(prepared.admission.occurrence_evaluation_time),
                },
            ),
        ):
            stored_payload = fixture.bodies.store(
                journal_payload_bytes(event_payload), journal_payload=True
            )
            fixture.journal.append(
                ProcedureJournalRecordDraftV1(
                    stream=prepared.admission.journal_stream,
                    partition_id=prepared.admission.journal_partition_id,
                    event_kind=event_kind,  # type: ignore[arg-type]
                    accepted_coordinate=prepared.admission.accepted_coordinate,
                    definition_digest=prepared.admission.definition_digest,
                    actor_context=prepared.admission.actor_context,
                    recorded_at=prepared.admission.occurrence_evaluation_time,
                    payload_digest=stored_payload.digest,
                    run_id=prepared.admission.run_id,
                    procedure_artifact_digest=accepted.artifact_digest,
                    admission_binding_digest=prepared.admission.admission_binding_digest,
                ),
                fencing_token="writer",
                expected_head=fixture.journal.read_head(
                    prepared.admission.journal_stream, prepared.admission.journal_partition_id
                ),
            )
    records, payloads = _payloads(prepared, fixture)
    return ProducedCaptures(
        instance=instance,
        owner=owner,
        contract=contract,
        terminal_contract=terminal_contract,
        records=tuple(records),
        payloads=tuple(payloads),
        run_id=prepared.admission.run_id,
    )


def test_both_v2_producer_arms_verify_through_every_live_production_consumer(
    tmp_path: Path,
) -> None:
    produced_world = run_capture_producers(tmp_path)
    instance, owner = produced_world.instance, produced_world.owner
    records, payloads = produced_world.records, produced_world.payloads
    kinds = [stored.record.event_kind for stored in records]
    produced = payloads[kinds.index("produced_capture")]
    terminal = payloads[kinds.index("terminal_egress")]
    assert isinstance(produced, dict) and isinstance(terminal, dict)
    terminal_receipt = TerminalEgressReceiptV2.model_validate(terminal["receipt"])
    capture_digests = (
        str(produced["capture_digest"]),
        terminal_receipt.children[0].egress_digest,
    )

    actor = AuthenticatedActor(actor_id="owner")
    for index, capture_digest_value in enumerate(capture_digests, start=1):
        claim_id = "CLM-" + str(index) * 32
        coordinator = AuthoringIntentCoordinator(
            instance=instance,
            store=AuthoringIntentStore(instance.root / instance.descriptor.storage.exhaust),
            claim_id_factory=lambda claim_id=claim_id: claim_id,
        )
        payload = ClaimAuthoringPayload(
            statement=_working_payload(occurrence_count=1).statement.model_copy(
                update={"qualifier": f"v2-arm-{index}"}
            ),
            rationale="Exercise the exact live v2 Capture verifier chain.",
            source=ExistingCaptureCitationSource(capture_digest=capture_digest_value),
            citation_role="evidence",
            dependency_drafts=ClaimDependencyDrafts(),
        )
        intent = coordinator.create(
            actor=actor,
            payload=payload,
            canonical_timestamp=f"2026-09-02T12:0{index + 2}:00.000000Z",
        ).intent

        lowered = lower_authoring(instance, intent=intent, actor_id=actor.actor_id)
        assert lowered.resolved_authoring["capture_digest"] == capture_digest_value
        submitted = coordinator.submit(intent.intent_id, actor=actor)
        assert submitted.status.proposal_id is not None, (
            None
            if submitted.intent.last_preflight is None
            else submitted.intent.last_preflight.frontier.diagnostics
        )
        _activate(instance, submitted)
        instance.refresh()

        attested_at = datetime(2026, 9, 2, 13, index, tzinfo=UTC)
        appended = service_append_claim_attestation(
            instance,
            request=_request(
                instance,
                owner,
                claim_id,
                tmp_path,
                basis="new_capture",
                captures=(capture_digest_value,),
                attested_at=attested_at,
            ),
            actor_id="owner",
            recorded_at=attested_at,
        )
        assert appended.submitted_by == "owner"

    reopened = PlaybillInstance.open(instance.root, trust_root=instance.trust_root)
    assert reopened.accepted_coordinate() == instance.accepted_coordinate()
