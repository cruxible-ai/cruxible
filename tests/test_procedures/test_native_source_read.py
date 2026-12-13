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
        assert submitted.status.proposal_id is not None, submitted.diagnostics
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
