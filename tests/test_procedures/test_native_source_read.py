"""Native SourceRegistration binding on ReadNode (replaces __cruxible_source__ sentinel)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from cruxible_client.authoring.procedures import Sequence
from cruxible_client.contracts.artifacts import ArtifactIdentity, ArtifactNameRef
from cruxible_client.contracts.capture_contract_inputs import (
    CaptureContractInputRecord,
    lower_capture_contract_input,
)
from cruxible_client.contracts.captures import name_capture_contract
from cruxible_client.contracts.procedures.acquisition_rules import LineAcquisitionRule
from cruxible_client.contracts.procedures.artifacts import (
    ProcedureArtifact,
    acquisition_keys,
    parse_procedure,
    procedure_artifact_digest,
    procedure_path,
    render_procedure,
)
from cruxible_client.contracts.procedures.authored import (
    ProcedureSpec,
    ProcedureSpecError,
    ReadStep,
    ReturnFields,
    lower_procedure_spec,
)
from cruxible_client.contracts.procedures.capture_outputs import (
    capture_output_descriptors,
    procedure_capture_problem,
    trigger_capture_output,
)
from cruxible_client.contracts.procedures.decompile import decompile_procedure
from cruxible_client.contracts.procedures.graph import (
    compute_procedure_definition_digest,
    late_state_taps,
)
from cruxible_client.contracts.procedures.models import (
    ProcedureDefinition,
    ReadNode,
    iter_references,
)
from cruxible_client.contracts.procedures.pin_expectations import (
    validate_procedure_pin_expectations,
)
from cruxible_client.contracts.projection import AcceptedCoordinate
from cruxible_client.contracts.query.grammar import QueryBudgets
from cruxible_core.procedures.input_planes import (
    AcceptedStateRunInputV2,
    LandedCaptureRunInputV1,
    validate_node_input_plane,
)


def _sha(ch: str) -> str:
    return "sha256:" + ch * 64


def _artifact_from_spec(seq: Sequence) -> ProcedureArtifact:
    lowered = lower_procedure_spec(seq.spec())
    definition = ProcedureDefinition.model_validate(lowered.definition)
    return ProcedureArtifact(
        identity=ArtifactIdentity(kind="Procedure", name=definition.name),
        definition=definition,
        definition_digest=compute_procedure_definition_digest(definition).tagged,
        activation_policy="drain",
    )


def test_read_source_lowers_round_trips_and_decompiles_without_sentinel() -> None:
    seq = Sequence(
        "sec.native_source_demo",
        output={"capture": "capture<sec.raw_feed>"},
    )
    feed = seq.read_source(
        "feed",
        source_id="snap-advisories",
        source_class="snapshot",
        capture_contract="sec.raw_feed",
        logical_source="advisories-snapshot",
        acquisition={"max_age": "PT60S", "origins": ("https://feeds.example.com",)},
    )
    seq.returns(ReturnFields(fields={"capture": feed["capture"]}))

    artifact = _artifact_from_spec(seq)
    rendered = render_procedure(artifact)
    assert b"__cruxible_source__" not in rendered
    assert b"workspace.file" not in rendered

    parsed = parse_procedure(rendered, path=procedure_path(artifact.identity.name))
    assert parsed == artifact
    assert procedure_artifact_digest(parsed) == procedure_artifact_digest(artifact)

    node = parsed.definition.nodes[0]
    assert isinstance(node, ReadNode)
    assert node.reads_source is True
    assert node.reads_claims is False
    assert node.source_id == "snap-advisories"
    assert node.source_class == "snapshot"
    assert node.capture_contract is not None
    assert node.capture_contract.target == ArtifactIdentity(
        kind="CaptureContract", name="sec.raw_feed"
    )
    assert node.logical_source == "advisories-snapshot"
    assert node.acquisition == LineAcquisitionRule.model_validate(
        {"max_age": "PT60S", "origins": ("https://feeds.example.com",)}
    )

    # Decompile round-trips back to the exact same graph digest.
    decomp = decompile_procedure(parsed)
    relowered = lower_procedure_spec(decomp)
    redef = ProcedureDefinition.model_validate(relowered.definition)
    assert compute_procedure_definition_digest(redef) == compute_procedure_definition_digest(
        parsed.definition
    )


def test_read_source_pins_capture_contract_not_source_and_declares_capture_output() -> None:
    seq = Sequence(
        "sec.native_source_outputs",
        output={"capture": "capture<sec.raw_feed>"},
    )
    feed = seq.read_source(
        "feed",
        source_id="remote-advisories",
        capture_contract="sec.raw_feed",
    )
    seq.returns(ReturnFields(fields={"capture": feed["capture"]}))
    artifact = _artifact_from_spec(seq)
    definition = artifact.definition

    validate_procedure_pin_expectations(definition)
    refs = iter_references(definition)
    ref_identities = {ref.target for ref in refs}
    assert ArtifactIdentity(kind="CaptureContract", name="sec.raw_feed") in ref_identities
    assert not any(ref.target.kind == "Source" for ref in refs)

    descriptors = capture_output_descriptors(definition)
    assert len(descriptors) == 1
    assert descriptors[0].acquisition_key == "feed.capture"
    assert descriptors[0].capture_kind == "sec.raw_feed"
    assert acquisition_keys(definition) == {"feed.capture"}
    assert trigger_capture_output(definition, "feed.capture") == descriptors[0]
    assert late_state_taps(definition) == frozenset()

    cc = name_capture_contract(
        lower_capture_contract_input(
            CaptureContractInputRecord(name="sec.raw_feed", shape="http_response", grade="observed")
        )
    )
    assert (
        procedure_capture_problem(
            definition,
            contract_lookup=None,
            capture_lookup=lambda name: cc if name == "sec.raw_feed" else None,
            capability_lookup=None,
            builtin_capabilities=(),
        )
        is None
    )
    missing = procedure_capture_problem(
        definition,
        contract_lookup=None,
        capture_lookup=lambda _name: None,
        capability_lookup=None,
        builtin_capabilities=(),
    )
    assert missing is not None
    assert missing[0] == "cruxible.procedure.capture_contract_unresolved"


def test_read_source_input_plane_and_validation_laws() -> None:
    node = ReadNode.model_validate(
        {
            "node_id": "feed",
            "source_id": "snap-1",
            "capture_contract": ArtifactNameRef(
                target=ArtifactIdentity(kind="CaptureContract", name="sec.raw_feed")
            ),
            "as": "feed",
        }
    )
    landed = LandedCaptureRunInputV1(
        input_name="feed.capture",
        capture_digest=_sha("1"),
        capture_contract_digest=_sha("2"),
        landing_cursor="source-snapshot:snap-1:" + _sha("3"),
    )
    validate_node_input_plane(node, landed)

    state_input = AcceptedStateRunInputV2(
        input_name="feed",
        read_coordinate=AcceptedCoordinate(
            git_oid="a" * 40,
            semantic_root=_sha("4"),
            generation_root=_sha("5"),
            compiler_digest=_sha("6"),
        ),
        query_definition_digest=_sha("7"),
        parameters_digest=_sha("8"),
        result_digest=_sha("9"),
        effective_query_budgets=QueryBudgets(max_results=10, max_traversal_depth=0),
        material_body_digest=_sha("a"),
    )
    with pytest.raises(ValueError, match="landed_capture"):
        validate_node_input_plane(node, state_input)

    # Mixing source_id with query/claim_type or omitting capture_contract refuses.
    with pytest.raises(ValueError, match="exactly one"):
        ReadNode.model_validate(
            {
                "node_id": "bad",
                "query": ArtifactNameRef(target=ArtifactIdentity(kind="QueryDefinition", name="q")),
                "source_id": "snap-1",
                "capture_contract": ArtifactNameRef(
                    target=ArtifactIdentity(kind="CaptureContract", name="sec.raw_feed")
                ),
                "as": "bad",
            }
        )
    with pytest.raises(ValueError, match="capture_contract"):
        ReadNode.model_validate({"node_id": "bad", "source_id": "snap-1", "as": "bad"})
    with pytest.raises(ValueError, match="source_id"):
        ReadNode.model_validate(
            {
                "node_id": "bad",
                "query": ArtifactNameRef(target=ArtifactIdentity(kind="QueryDefinition", name="q")),
                "capture_contract": ArtifactNameRef(
                    target=ArtifactIdentity(kind="CaptureContract", name="sec.raw_feed")
                ),
                "as": "bad",
            }
        )
    with pytest.raises(ProcedureSpecError, match="capture_contract"):
        lower_procedure_spec(
            ProcedureSpec(
                procedure="sec.bad_read_source",
                output={"x": "string"},
                steps=(ReadStep(read="feed", source_id="snap-1"),),
                returns="feed",
            )
        )


def test_query_read_node_wire_bytes_omit_source_fields() -> None:
    seq = Sequence("sec.query_only", output={"rows": "list<string>{max_items: 10}"})
    r = seq.read("q", query="sec.watched")
    seq.returns(ReturnFields(fields={"rows": r["rows"]}))
    artifact = _artifact_from_spec(seq)
    doc = json.loads(render_procedure(artifact))
    read_wire = doc["definition"]["nodes"][0]
    for absent_key in (
        "source_id",
        "source_class",
        "capture_contract",
        "logical_source",
        "acquisition",
    ):
        assert absent_key not in read_wire


def test_direct_read_source_executes_snapshot_and_workspace_sources(tmp_path: Path) -> None:
    from cruxible_client.contracts.authoring.inputs import (
        CaptureContractInput,
        ProcedureInput,
        SourceInput,
    )
    from cruxible_client.contracts.proposal_models import AuthenticatedActor
    from cruxible_client.contracts.sources import SnapshotSourceSpec, WorkspaceSourceSpec
    from cruxible_core.authoring.coordinator import AuthoringIntentCoordinator
    from cruxible_core.documents.workspace_file import WorkspaceFileReader
    from cruxible_core.governance.actor_context import GovernedActorContext
    from cruxible_core.service.authoring.documents import service_inspect_playbill_proposal
    from cruxible_core.service.procedures.procedure_runs import (
        ProcedureRunRequest,
        service_run_playbill_procedure,
    )
    from tests.core_support._knowledge_loop_support import accept_proposal
    from tests.core_support._support import initialize_fresh

    inst_dir = tmp_path / "inst"
    inst_dir.mkdir()
    instance, owner = initialize_fresh(inst_dir)
    ws_root = tmp_path / "ws"
    ws_root.mkdir()
    (ws_root / "feed.json").write_text('{"ok": true}\n', encoding="utf-8")

    snap_bytes = b'{"snapshot": 1}\n'
    snap_stored = instance.body_store().store(snap_bytes)

    now = datetime(2026, 8, 25, 12, 0, tzinfo=UTC)
    actor = GovernedActorContext(
        actor_type="human_user",
        actor_id="owner",
        org_id=instance.descriptor.instance_id,
        operation_id="op-native-source",
        timestamp=now,
    )

    coordinator = AuthoringIntentCoordinator.for_instance(instance)
    auth_actor = AuthenticatedActor(actor_id="owner")

    def _accept_input(authoring_input: object, _rationale: str) -> None:
        submitted = coordinator.submit_input(
            actor=auth_actor,
            input=authoring_input,  # type: ignore[arg-type]
            canonical_timestamp="2026-08-25T12:00:00.000000Z",
        )
        assert submitted.status.proposal_id is not None, submitted.intent.last_preflight
        accept_proposal(
            instance,
            owner,
            service_inspect_playbill_proposal(instance, proposal_id=submitted.status.proposal_id),
        )

    _accept_input(
        CaptureContractInput(
            kind="capture_contract",
            capture_contract=CaptureContractInputRecord(
                name="sec.raw_feed", shape="http_response", grade="observed", max_bytes=4096
            ),
        ),
        "Seed CaptureContract for native ReadNode test",
    )
    _accept_input(
        SourceInput(
            kind="source",
            source_id="snap-direct",
            spec=SnapshotSourceSpec(
                body_digest=snap_stored.digest,
                byte_length=len(snap_bytes),
                label="snap.json",
            ),
        ),
        "Seed snapshot Source for native ReadNode test",
    )
    _accept_input(
        SourceInput(
            kind="source",
            source_id="ws-direct",
            spec=WorkspaceSourceSpec(root="default", path="feed.json"),
        ),
        "Seed workspace Source for native ReadNode test",
    )

    seq = Sequence(
        "sec.direct_native_sources",
        output={
            "snap": "capture<sec.raw_feed>",
            "ws": "capture<sec.raw_feed>",
        },
    )
    snap_step = seq.read_source(
        "snap",
        source_id="snap-direct",
        source_class="snapshot",
        capture_contract="sec.raw_feed",
    )
    ws_step = seq.read_source(
        "ws",
        source_id="ws-direct",
        capture_contract="sec.raw_feed",
    )
    seq.returns(ReturnFields(fields={"snap": snap_step["capture"], "ws": ws_step["capture"]}))
    _accept_input(
        ProcedureInput(kind="procedure", spec=seq.spec()),
        "Author native ReadNode(reads_source) procedure",
    )

    reader = WorkspaceFileReader(
        instance_id=instance.descriptor.instance_id,
        operating_profile="local",
        attached_roots=(ws_root.resolve(),),
    )
    run = service_run_playbill_procedure(
        instance,
        name="sec.direct_native_sources",
        request=ProcedureRunRequest(input={}, evaluation_time=now),
        actor_context=actor,
        workspace_file_reader=reader,
    )
    assert run.status == "succeeded", run.terminal
    assert isinstance(run.result, dict)
    assert str(run.result["snap"]).startswith("sha256:")
    assert str(run.result["ws"]).startswith("sha256:")
    assert run.result["snap"] != run.result["ws"]
    nodes_by_id = {entry.node: entry for entry in run.nodes}
    assert nodes_by_id["snap"].kind == "read"
    assert nodes_by_id["snap"].verdict == "succeeded"
    assert nodes_by_id["ws"].kind == "read"
    assert nodes_by_id["ws"].verdict == "succeeded"


def test_read_source_feeds_extract_and_claims_with_capture_lineage(tmp_path: Path) -> None:
    """W2B R1 #3: native Sequence.read_source -> extract -> claims compiles, reviews, and
    executes end-to-end emitting Claims with verified Capture extraction lineage."""

    from datetime import timedelta
    from types import SimpleNamespace

    from cruxible_client.authoring.procedures import item as item_ref
    from cruxible_client.contracts.authoring.inputs import (
        CaptureContractInput,
        ChangeSetInput,
        ClaimTypeInput,
        ContractInput,
        LineInput,
        ProcedureInput,
        ProcedureMandateInput,
        SourceInput,
        SubjectKindInput,
    )
    from cruxible_client.contracts.claim_type_inputs import (
        ClaimTypeInputRecord,
        lower_claim_type_input,
    )
    from cruxible_client.contracts.procedures.authored import (
        ClaimsSubjectSpec,
        ClaimTemplateSpec,
    )
    from cruxible_client.contracts.proposal_models import AuthenticatedActor
    from cruxible_client.contracts.sources import WorkspaceSourceSpec
    from cruxible_core.authoring.coordinator import AuthoringIntentCoordinator
    from cruxible_core.documents.workspace_file import WorkspaceFileReader
    from cruxible_core.governance.actor_context import GovernedActorContext
    from cruxible_core.service.authoring.documents import service_inspect_playbill_proposal
    from cruxible_core.service.procedures.procedure_runs import (
        LineRunRequest,
        service_run_playbill_line,
    )
    from cruxible_core.service.proposals.review_view import _procedure_detail
    from tests.core_support._knowledge_loop_support import accept_proposal
    from tests.core_support._support import initialize_fresh

    inst_dir = tmp_path / "inst"
    inst_dir.mkdir()
    instance, owner = initialize_fresh(inst_dir)
    ws_root = tmp_path / "ws"
    ws_root.mkdir()
    (ws_root / "items.json").write_text(
        json.dumps({"items": [{"id": "item-1", "status": "open"}]}),
        encoding="utf-8",
    )

    now = datetime(2026, 8, 25, 12, 0, tzinfo=UTC)
    actor = GovernedActorContext(
        actor_type="human_user",
        actor_id="owner",
        org_id=instance.descriptor.instance_id,
        operation_id="op-native-extract",
        timestamp=now,
    )
    coordinator = AuthoringIntentCoordinator.for_instance(instance)
    auth_actor = AuthenticatedActor(actor_id="owner")

    def _accept(authoring_input: object) -> None:
        submitted = coordinator.submit_input(
            actor=auth_actor,
            input=authoring_input,  # type: ignore[arg-type]
            canonical_timestamp="2026-08-25T12:00:00.000000Z",
        )
        assert submitted.status.proposal_id is not None, submitted.intent.last_preflight
        accept_proposal(
            instance,
            owner,
            service_inspect_playbill_proposal(instance, proposal_id=submitted.status.proposal_id),
        )

    _accept(
        ContractInput(
            kind="contract",
            name="sec.item_row",
            version=1,
            fields={"status": "string"},
        )
    )
    _accept(
        CaptureContractInput(
            kind="capture_contract",
            capture_contract=CaptureContractInputRecord.model_validate(
                {
                    "name": "sec.items_feed",
                    "shape": "foreign_span",
                    "grade": "observed",
                    "max_bytes": 4096,
                    "decoding": {
                        "format": "json",
                        "limits": {"decoded_bytes": 4096, "depth": 16, "records": 100},
                    },
                    "layout": {
                        "records": {
                            "items": {
                                "at": "/items/*",
                                "row": "sec.item_row@1",
                                "key": {"id": {"at": "id", "type": "string"}},
                                "fields": {"status": {"at": "status"}},
                            }
                        }
                    },
                }
            ),
        )
    )
    from cruxible_client.contracts.captures import capture_contract_path

    cc_path = capture_contract_path("sec.items_feed")
    cc_bytes = instance.blob_at(instance.accepted_coordinate().git_oid, cc_path)
    assert cc_bytes is not None
    head_tree = {cc_path: cc_bytes}
    _accept(
        ChangeSetInput(
            kind="change_set",
            rationale="Seed item vocabulary for native source extract test.",
            members=(
                ClaimTypeInput(
                    kind="claim_type",
                    claim_type=lower_claim_type_input(
                        ClaimTypeInputRecord.model_validate(
                            {
                                "predicate": "sec.item.id",
                                "cardinality": "one",
                                "allowed_subject_kinds": ["sec.item"],
                                "value": "string",
                                "permitted_roles": ["observation"],
                                "evidence": ["sec.items_feed"],
                            }
                        ),
                        tree=head_tree,
                    ),
                ),
                ClaimTypeInput(
                    kind="claim_type",
                    claim_type=lower_claim_type_input(
                        ClaimTypeInputRecord.model_validate(
                            {
                                "predicate": "sec.item.status",
                                "cardinality": "one",
                                "allowed_subject_kinds": ["sec.item"],
                                "value": "string",
                                "permitted_roles": ["observation"],
                                "evidence_requirement": "captured",
                                "evidence": ["sec.items_feed"],
                            }
                        ),
                        tree=head_tree,
                    ),
                ),
                SubjectKindInput(
                    kind="subject_kind",
                    name="sec.item",
                    keys=("sec.item.id",),
                ),
            ),
        )
    )
    _accept(
        SourceInput(
            kind="source",
            source_id="ws-items",
            spec=WorkspaceSourceSpec(root="default", path="items.json"),
        )
    )

    seq = Sequence("sec.extract_from_source")
    feed = seq.read_source("feed", source_id="ws-items", capture_contract="sec.items_feed")
    rows = seq.extract("rows", capture=feed["capture"], records="items")
    seq.claims(
        (
            ClaimTemplateSpec.model_validate(
                {
                    "type": "sec.item.status",
                    "value": item_ref("fields", "status"),
                    "role": "observation",
                }
            ),
        ),
        for_each=rows["records"],
        subject=ClaimsSubjectSpec(
            kind="sec.item",
            key={"sec.item.id": item_ref("key", "id")},
            create="if_absent",
        ),
    )
    _accept(ProcedureInput(kind="procedure", spec=seq.spec()))

    # Proposal review summary recognizes the native Source read CaptureContract and grade.
    head = instance.accepted_coordinate()
    proc_raw = instance.blob_at(head.git_oid, procedure_path("sec.extract_from_source"))
    assert proc_raw is not None
    summary = _procedure_detail(
        json.loads(proc_raw),
        read_candidate=lambda path: instance.blob_at(head.git_oid, path),
    )
    assert len(summary.emissions) == 1
    assert summary.emissions[0].evidence_captures == ("sec.items_feed",)
    assert summary.emissions[0].evidence_grade == "observed"

    _accept(
        LineInput(
            kind="line",
            name="sec.extract_from_source.line",
            procedure_name="sec.extract_from_source",
        )
    )
    _accept(
        ProcedureMandateInput(
            kind="procedure_mandate",
            name="sec.extract_from_source.grant",
            line_name="sec.extract_from_source.line",
            grants="propose",
            namespace=("claims", "subjects"),
            valid_from=now - timedelta(days=1),
            expires_at=now + timedelta(days=30),
        )
    )

    reader = WorkspaceFileReader(
        instance_id=instance.descriptor.instance_id,
        operating_profile="local",
        attached_roots=(ws_root.resolve(),),
    )
    run = service_run_playbill_line(
        instance,
        path_identity_digest="sec.extract_from_source.line",
        request=LineRunRequest(line="sec.extract_from_source.line", evaluation_time=now),
        actor_context=actor,
        caller_rung=3,
        daemon_clock=SimpleNamespace(now=lambda: now),
        workspace_file_reader=reader,
    )
    assert run.status == "succeeded", run.terminal
    assert len(run.terminal_egress) == 1
    proposal_id = run.terminal_egress[0].proposal_id
    assert proposal_id is not None
    proposal = service_inspect_playbill_proposal(instance, proposal_id=proposal_id)
    assert proposal.proposal.evaluation.verdict == "candidate", proposal.proposal.evaluation
    assert proposal.proposal.candidate is not None
    claim_paths = [
        p for p in proposal.proposal.candidate.candidate.scope if p.startswith("claims/")
    ]
    assert claim_paths
    # Accept the proposed Claims and verify the extracted Claim carries Capture lineage.
    accept_proposal(instance, owner, proposal)
    post_head = instance.accepted_coordinate()
    status_claims = []
    for path in claim_paths:
        raw_claim = instance.blob_at(post_head.git_oid, path)
        assert raw_claim is not None
        parsed = json.loads(raw_claim)
        if parsed["statement"]["predicate"] == "sec.item.status":
            status_claims.append(parsed)
    assert len(status_claims) == 1
    assert status_claims[0]["statement"]["object"]["value"] == "open"
    assert status_claims[0]["backing"]["citations"]
    assert status_claims[0]["backing"]["citations"][0]["capture_digest"].startswith("sha256:")


def test_read_source_acquisition_policy_digest_parity_and_omit_refusal(tmp_path: Path) -> None:
    """W2B R1 #4: native Source acquisition rules are merged once before digesting, agree
    with enforcement, and explicitly reject unsupported omission policies."""

    from datetime import timedelta

    from pydantic import ValidationError

    from cruxible_client.contracts.authoring.inputs import (
        CaptureContractInput,
        ProcedureInput,
        SourceInput,
    )
    from cruxible_client.contracts.procedures.acquisition_rules import acquisition_rules_digest
    from cruxible_client.contracts.procedures.artifacts import AcceptedProcedure
    from cruxible_client.contracts.proposal_models import AuthenticatedActor
    from cruxible_client.contracts.sources import SnapshotSourceSpec
    from cruxible_core.authoring.coordinator import AuthoringIntentCoordinator
    from cruxible_core.governance.actor_context import GovernedActorContext
    from cruxible_core.service.authoring.documents import service_inspect_playbill_proposal
    from cruxible_core.service.procedures.procedure_runs import (
        ProcedureRunRequest,
        procedure_acquisition_rules,
        service_run_playbill_procedure,
    )
    from cruxible_core.service.procedures.source_inputs import (
        _effective_binding_rule,
        governed_source_bindings,
    )
    from tests.core_support._knowledge_loop_support import accept_proposal
    from tests.core_support._support import initialize_fresh

    # 1. Native ReadNode explicitly refuses on_stale/on_unavailable/on_oversized='omit'.
    for field_name in ("on_stale", "on_unavailable", "on_oversized"):
        with pytest.raises(ValidationError, match="omit"):
            ReadNode.model_validate(
                {
                    "node_id": "feed",
                    "source_id": "snap-1",
                    "capture_contract": ArtifactNameRef(
                        target=ArtifactIdentity(kind="CaptureContract", name="sec.raw_feed")
                    ),
                    "acquisition": {field_name: "omit"},
                    "as": "feed",
                }
            )

    # 2. Policy digest agrees identically with _effective_binding_rule enforcement.
    seq = Sequence("sec.acq_parity", output={"capture": "capture<sec.raw_feed>"})
    feed = seq.read_source(
        "feed",
        source_id="snap-aged",
        source_class="snapshot",
        capture_contract="sec.raw_feed",
        acquisition={"max_age": "PT60S", "origins": ("https://feeds.example.com",)},
    )
    seq.returns(ReturnFields(fields={"capture": feed["capture"]}))
    artifact = _artifact_from_spec(seq)
    accepted = AcceptedProcedure(
        path=procedure_path(artifact.identity.name),
        procedure=artifact,
        artifact_digest=procedure_artifact_digest(artifact).tagged,
    )
    resolved = procedure_acquisition_rules(accepted, None)
    bindings = governed_source_bindings(accepted)
    assert len(bindings) == 1
    enforced = {
        "feed.capture": _effective_binding_rule(resolved, "feed.capture", bindings[0]),
    }
    assert resolved == enforced
    assert acquisition_rules_digest(resolved) == acquisition_rules_digest(enforced)
    assert resolved["feed.capture"].max_age is not None
    assert resolved["feed.capture"].max_age.microseconds == 60_000_000
    assert resolved["feed.capture"].origins == ("https://feeds.example.com",)

    # 3. Runtime refuses direct override with on_stale='omit' and refuses stale snapshots.
    inst_dir = tmp_path / "inst"
    inst_dir.mkdir()
    instance, owner = initialize_fresh(inst_dir)
    snap_bytes = b'{"ok": true}\n'
    snap_stored = instance.body_store().store(snap_bytes)
    coordinator = AuthoringIntentCoordinator.for_instance(instance)
    auth_actor = AuthenticatedActor(actor_id="owner")

    def _accept(authoring_input: object) -> None:
        submitted = coordinator.submit_input(
            actor=auth_actor,
            input=authoring_input,  # type: ignore[arg-type]
            canonical_timestamp="2026-08-25T12:00:00.000000Z",
        )
        assert submitted.status.proposal_id is not None, submitted.intent.last_preflight
        accept_proposal(
            instance,
            owner,
            service_inspect_playbill_proposal(instance, proposal_id=submitted.status.proposal_id),
        )

    _accept(
        CaptureContractInput(
            kind="capture_contract",
            capture_contract=CaptureContractInputRecord(
                name="sec.raw_feed", shape="http_response", grade="observed", max_bytes=4096
            ),
        )
    )
    _accept(
        SourceInput(
            kind="source",
            source_id="snap-aged",
            spec=SnapshotSourceSpec(
                body_digest=snap_stored.digest,
                byte_length=len(snap_bytes),
                label="snap.json",
            ),
        )
    )
    seq_stale = Sequence("sec.snap_max_age", output={"capture": "capture<sec.raw_feed>"})
    feed_step = seq_stale.read_source(
        "feed",
        source_id="snap-aged",
        source_class="snapshot",
        capture_contract="sec.raw_feed",
        acquisition={"max_age": "PT60S"},
    )
    seq_stale.returns(ReturnFields(fields={"capture": feed_step["capture"]}))
    _accept(ProcedureInput(kind="procedure", spec=seq_stale.spec()))

    t_fresh = datetime(2026, 8, 25, 12, 0, 30, tzinfo=UTC)
    actor = GovernedActorContext(
        actor_type="human_user",
        actor_id="owner",
        org_id=instance.descriptor.instance_id,
        operation_id="op-acq-check",
        timestamp=t_fresh,
    )
    # Explicit direct override with on_stale='omit' refuses honestly instead of ignoring it.
    omit_run = service_run_playbill_procedure(
        instance,
        name="sec.snap_max_age",
        request=ProcedureRunRequest(
            input={},
            evaluation_time=t_fresh,
            acquisition={"feed.capture": LineAcquisitionRule(on_stale="omit")},
        ),
        actor_context=actor,
    )
    assert omit_run.status == "admission_refused"
    assert omit_run.terminal is not None
    assert omit_run.terminal.code == "trigger_capture_invalid"

    # Past max_age=PT60S refuses with trigger_capture_stale.
    t_stale = t_fresh + timedelta(minutes=5)
    stale_run = service_run_playbill_procedure(
        instance,
        name="sec.snap_max_age",
        request=ProcedureRunRequest(input={}, evaluation_time=t_stale),
        actor_context=actor,
    )
    assert stale_run.status == "admission_refused"
    assert stale_run.terminal is not None
    assert stale_run.terminal.code == "trigger_capture_stale"


def test_native_workspace_source_declared_in_runbook_preview_and_next_with_invalidation(
    tmp_path: Path,
) -> None:
    """W2B R1 #5: native workspace ReadNode appears in Runbook preview and next line_inputs,
    and updates/retirements to its SourceRegistration invalidate indexed workspace inputs."""

    from cruxible_client.contracts.authoring.inputs import (
        CaptureContractInput,
        LineInput,
        ProcedureInput,
        RunbookInput,
        SourceInput,
    )
    from cruxible_client.contracts.proposal_models import AuthenticatedActor
    from cruxible_client.contracts.sources import WorkspaceSourceSpec
    from cruxible_core.authoring.coordinator import AuthoringIntentCoordinator
    from cruxible_core.consumers.next.line_inputs import needed_workspace_inputs
    from cruxible_core.documents.workspace_file import WorkspaceFileReader
    from cruxible_core.service.authoring.documents import service_inspect_playbill_proposal
    from cruxible_core.service.runbook_preview import service_preview_runbook
    from tests.core_support._knowledge_loop_support import accept_proposal
    from tests.core_support._support import initialize_fresh

    inst_dir = tmp_path / "inst"
    inst_dir.mkdir()
    instance, owner = initialize_fresh(inst_dir)
    ws_root = tmp_path / "ws"
    (ws_root / "reports").mkdir(parents=True)
    (ws_root / "reports" / "v1.json").write_text('{"v": 1}\n', encoding="utf-8")

    coordinator = AuthoringIntentCoordinator.for_instance(instance)
    auth_actor = AuthenticatedActor(actor_id="owner")
    ts_counter = [0]

    def _accept(authoring_input: object) -> None:
        ts_counter[0] += 1
        submitted = coordinator.submit_input(
            actor=auth_actor,
            input=authoring_input,  # type: ignore[arg-type]
            canonical_timestamp=f"2026-08-25T12:00:{ts_counter[0]:02d}.000000Z",
        )
        assert submitted.status.proposal_id is not None, submitted.intent.last_preflight
        accept_proposal(
            instance,
            owner,
            service_inspect_playbill_proposal(instance, proposal_id=submitted.status.proposal_id),
        )

    _accept(
        CaptureContractInput(
            kind="capture_contract",
            capture_contract=CaptureContractInputRecord(
                name="sec.raw_feed", shape="http_response", grade="observed", max_bytes=4096
            ),
        )
    )
    _accept(
        SourceInput(
            kind="source",
            source_id="ws-report",
            spec=WorkspaceSourceSpec(root="default", path="reports/v1.json"),
        )
    )
    seq = Sequence("sec.ws_preview_proc", output={"capture": "capture<sec.raw_feed>"})
    feed = seq.read_source("feed", source_id="ws-report", capture_contract="sec.raw_feed")
    seq.returns(ReturnFields(fields={"capture": feed["capture"]}))
    _accept(ProcedureInput(kind="procedure", spec=seq.spec()))
    _accept(
        LineInput(
            kind="line",
            name="sec.ws_preview.line",
            procedure_name="sec.ws_preview_proc",
        )
    )
    _accept(
        RunbookInput.model_validate(
            {
                "kind": "runbook",
                "name": "sec.ws_preview.runbook",
                "description": "Runbook reading a native workspace Source.",
                "steps": [{"line": "sec.ws_preview.line"}],
            }
        )
    )

    reader = WorkspaceFileReader(
        instance_id=instance.descriptor.instance_id,
        operating_profile="local",
        attached_roots=(ws_root.resolve(),),
    )
    preview = service_preview_runbook(
        instance, name="sec.ws_preview.runbook", workspace_file_reader=reader
    )
    assert len(preview.steps) == 1
    assert len(preview.steps[0].inputs) == 1
    inp = preview.steps[0].inputs[0]
    assert inp.kind == "workspace_file"
    assert inp.location == "reports/v1.json"
    assert inp.state == "present"
    assert inp.capture_contract == "sec.raw_feed"

    needed_v1 = needed_workspace_inputs(instance)
    assert [(item.line, item.relative_path) for item in needed_v1] == [
        ("Line:sec.ws_preview.line", "reports/v1.json")
    ]

    # Updating Source:ws-report WITHOUT touching the Line invalidates and updates next + preview.
    _accept(
        SourceInput(
            kind="source",
            source_id="ws-report",
            spec=WorkspaceSourceSpec(root="default", path="reports/v2.json"),
            replace=True,
        )
    )
    needed_v2 = needed_workspace_inputs(instance)
    assert [(item.line, item.relative_path) for item in needed_v2] == [
        ("Line:sec.ws_preview.line", "reports/v2.json")
    ]
    preview_v2 = service_preview_runbook(
        instance, name="sec.ws_preview.runbook", workspace_file_reader=reader
    )
    assert preview_v2.steps[0].inputs[0].location == "reports/v2.json"
    assert preview_v2.steps[0].inputs[0].state == "absent"

    # Retiring Source:ws-report drops the workspace input from next + preview.
    _accept(SourceInput(kind="source", source_id="ws-report", retire=True))
    assert needed_workspace_inputs(instance) == ()
    preview_retired = service_preview_runbook(
        instance, name="sec.ws_preview.runbook", workspace_file_reader=reader
    )
    assert preview_retired.steps[0].inputs == ()


def test_native_read_source_acquisition_origin_distinguished_from_line_rule() -> None:
    """W2B R2 #2: Procedure-native ReadNode acquisition rules report declared_by='procedure_source'
    and produce a distinct policy digest from an explicit Line acquisition declaration."""

    from cruxible_client.contracts.procedures.acquisition_rules import (
        LineAcquisitionRule,
        acquisition_rules_digest,
    )
    from cruxible_client.contracts.procedures.artifacts import (
        AcceptedProcedure,
        procedure_artifact_digest,
        procedure_path,
    )
    from cruxible_core.service.procedures.procedure_runs import procedure_acquisition_rules

    seq = Sequence("sec.origin_proc", output={"snap": "capture<sec.raw_feed>"})
    snap_step = seq.read_source(
        "snap",
        source_id="snap-origin",
        source_class="snapshot",
        capture_contract="sec.raw_feed",
        acquisition={"max_age": "PT60S"},
    )
    seq.returns(ReturnFields(fields={"snap": snap_step["capture"]}))
    artifact = _artifact_from_spec(seq)
    accepted_proc = AcceptedProcedure(
        path=procedure_path(artifact.identity.name),
        procedure=artifact,
        artifact_digest=procedure_artifact_digest(artifact).tagged,
    )

    native_rules = procedure_acquisition_rules(accepted_proc, None)
    line_rules = procedure_acquisition_rules(
        accepted_proc, {"snap.capture": LineAcquisitionRule(max_age="PT60S")}
    )
    assert native_rules["snap.capture"].declared_by == "procedure_source"
    assert line_rules["snap.capture"].declared_by == "line"
    assert native_rules["snap.capture"].max_age == line_rules["snap.capture"].max_age
    assert acquisition_rules_digest(native_rules) != acquisition_rules_digest(line_rules)
