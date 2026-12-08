"""Exact-range ExhaustPromotion law and canonical track-record visibility."""

from __future__ import annotations

from cruxible_client.contracts.artifacts import ArtifactIdentity, ArtifactPin
from cruxible_client.contracts.canonical import canonical_bytes
from cruxible_client.contracts.procedures.artifacts import (
    AcceptedProcedure,
    procedure_artifact_digest,
)
from cruxible_core.exhaust import (
    PROCEDURE_EXHAUST_JOURNAL_FAMILY,
    AcceptedExhaustPromotionV1,
    ExhaustPromotionV1,
    ExhaustReceiptSetManifestV1,
    JournalStreamIdentityV1,
    LocalJournalBackend,
    ProcedureExhaustWriter,
    evaluate_exhaust_promotion_law,
    exhaust_promotion_digest,
    exhaust_promotion_path,
    exhaust_receipt_set_manifest_digest,
    procedure_track_record_facts,
    render_exhaust_promotion,
)
from cruxible_core.indexes.projection import AcceptedCoordinate
from cruxible_core.runtime.instance import PlaybillInstance
from cruxible_core.service.floor.floor import _procedure_track_records
from cruxible_core.service.procedures.procedures import (
    ExhaustReducerRegistry,
    LocalExhaustPromotionVerifier,
)
from cruxible_core.storage.cas import ContentAddressedBodyStore
from tests.core_support._support import initialize_local
from tests.support.procedures import procedure_members
from tests.test_indexes.test_resolution_contracts import (
    NOW,
    _accept_tree,
    _accepted,
    _actor,
    _coordinate,
    _digest,
)


class _Reducer:
    reducer_digest = _digest("reducer")

    def reduce(self, records):
        return {
            "event_count": len(records),
            "events": [item.event_kind for item in records],
        }


def _pin(role: str, kind: str, name: str, digest: str) -> ArtifactPin:
    return ArtifactPin(
        role=role,
        target=ArtifactIdentity(kind=kind, name=name),
        artifact_digest=digest,
    )


def _fixture(tmp_path):
    accepted = _accepted()
    journal_root = tmp_path / "journal"
    journal_root.mkdir()
    cas_root = tmp_path / "cas"
    cas_root.mkdir()
    journal = LocalJournalBackend(journal_root)
    bodies = ContentAddressedBodyStore(cas_root)
    stream = JournalStreamIdentityV1(
        instance_id="instance-a",
        journal_family=PROCEDURE_EXHAUST_JOURNAL_FAMILY,
        stream_id="procedures",
    )
    journal.activate_writer(
        stream,
        "runs",
        fencing_token="writer",
        expected_head=journal.read_head(stream, "runs"),
    )
    writer = ProcedureExhaustWriter(
        journal=journal,
        bodies=bodies,
        fencing_token="writer",
    )
    for index in range(2):
        writer.append(
            stream=stream,
            partition_id="runs",
            event_kind="node_fired",
            accepted_coordinate=_coordinate(),
            procedure_artifact_digest=accepted.artifact_digest,
            definition_digest=accepted.procedure.definition_digest,
            actor_context=_actor(),
            recorded_at=NOW,
            payload={"node_id": f"node-{index}", "verdict": "succeeded"},
            run_id="run-a",
            admission_binding_digest=_digest("admission"),
        )
    records = journal.all_records(stream, "runs")
    manifest = ExhaustReceiptSetManifestV1(
        stream_id=stream.stream_id,
        partition_id="runs",
        first_sequence=1,
        last_sequence=2,
        record_digests=tuple(item.record_digest for item in records),
        payload_digests=tuple(item.record.payload_digest for item in records),
    )
    reducer = _Reducer()
    output = {"event_count": 2, "events": ["node_fired", "node_fired"]}
    stored_output = bodies.store(canonical_bytes(output))
    manifest_digest = exhaust_receipt_set_manifest_digest(manifest)
    assert bodies.store(canonical_bytes(manifest.model_dump(mode="json"))).digest == manifest_digest
    pins = tuple(
        sorted(
            (
                _pin(
                    "procedure",
                    "Procedure",
                    accepted.procedure.identity.name,
                    accepted.artifact_digest,
                ),
                _pin("reducer", "ExhaustReducer", "count-events", reducer.reducer_digest),
                _pin(
                    "receipt-set-manifest",
                    "ReceiptSetManifest",
                    "run-a",
                    manifest_digest,
                ),
            ),
            key=lambda pin: (
                pin.role.encode(),
                pin.target.qualified.encode(),
                pin.artifact_digest.encode(),
            ),
        )
    )
    promotion = ExhaustPromotionV1(
        identity=ArtifactIdentity(kind="ExhaustPromotion", name="run-a"),
        stream_id=stream.stream_id,
        partition_id="runs",
        first_sequence=1,
        last_sequence=2,
        chain_head_digest=records[-1].record_digest,
        receipt_set_manifest_digest=manifest_digest,
        reducer_digest=reducer.reducer_digest,
        output_digest=stored_output.digest,
        bound_generation_digests=(_coordinate().generation_root,),
        pins=pins,
    )
    return accepted, bodies, records, reducer, promotion


def test_promotion_verifies_exact_range_chain_receipts_reducer_and_output(tmp_path) -> None:
    _accepted_procedure, bodies, records, reducer, promotion = _fixture(tmp_path)
    result = evaluate_exhaust_promotion_law(
        promotion,
        records=records,
        bodies=bodies,
        reducer=reducer,
    )
    assert result.verdict == "accepted"
    assert result.artifact_digest == exhaust_promotion_digest(promotion)

    omitted = evaluate_exhaust_promotion_law(
        promotion,
        records=records[:1],
        bodies=bodies,
        reducer=reducer,
    )
    assert omitted.verdict == "refused"
    assert omitted.refusal_code == "promotion.range_mismatch"

    wrong_output = promotion.model_copy(update={"output_digest": _digest("wrong-output")})
    mismatch = evaluate_exhaust_promotion_law(
        wrong_output,
        records=records,
        bodies=bodies,
        reducer=reducer,
    )
    assert mismatch.verdict == "refused"
    assert mismatch.refusal_code == "promotion.output_mismatch"

    wrong_procedure_pins = tuple(
        pin.model_copy(update={"artifact_digest": _digest("wrong-procedure")})
        if pin.role == "procedure"
        else pin
        for pin in promotion.pins
    )
    wrong_procedure = promotion.model_copy(update={"pins": wrong_procedure_pins})
    procedure_mismatch = evaluate_exhaust_promotion_law(
        wrong_procedure,
        records=records,
        bodies=bodies,
        reducer=reducer,
    )
    assert procedure_mismatch.refusal_code == "promotion.procedure_set_mismatch"


def test_only_accepted_promotion_produces_canonical_track_record_fact(tmp_path) -> None:
    accepted_procedure, _bodies, _records, _reducer, promotion = _fixture(tmp_path)
    accepted = AcceptedExhaustPromotionV1(
        path=exhaust_promotion_path(promotion.identity.name),
        promotion=promotion,
        artifact_digest=exhaust_promotion_digest(promotion),
        accepted_coordinate=_coordinate(),
    )
    output = {"event_count": 2, "events": ["node_fired", "node_fired"]}
    facts = procedure_track_record_facts(accepted, output=output)

    assert len(facts) == 1
    assert facts[0].subject_identity == accepted_procedure.procedure.identity.qualified
    assert facts[0].schema_id == "cruxible.procedure.track_record"
    assert facts[0].value["promotion_digest"] == {"$digest": accepted.artifact_digest}
    assert facts[0].value["output"] == output


def test_promotion_passes_proposal_replay_and_projects_canonical_output(
    tmp_path, monkeypatch
) -> None:
    from tests.support.queries import subject_query_members

    instance, owner = initialize_local(tmp_path)
    from cruxible_core.procedures.reference_binding import authored_procedure

    base_procedure = authored_procedure(_accepted())
    accepted_procedure = AcceptedProcedure(
        path="procedures/measured-procedure.json",
        procedure=base_procedure,
        artifact_digest=procedure_artifact_digest(base_procedure).tagged,
    )
    _accept_tree(
        instance,
        owner,
        {
            **instance.tree_at(instance.accepted_coordinate().git_oid),
            **procedure_members(base_procedure),
            **subject_query_members(
                "state", "measure-arm-health", "measure-node-health", "measure-unit-health"
            ),
        },
        timestamp="2026-08-17T15:00:00.000000Z",
        proposal_name="promotion-procedure",
    )

    journal_root = tmp_path / "promotion-journal"
    journal_root.mkdir()
    journal = LocalJournalBackend(journal_root)
    bodies = instance.body_store()
    stream = JournalStreamIdentityV1(
        instance_id=instance.descriptor.instance_id,
        journal_family=PROCEDURE_EXHAUST_JOURNAL_FAMILY,
        stream_id="procedures",
    )
    journal.activate_writer(
        stream,
        "runs",
        fencing_token="writer",
        expected_head=journal.read_head(stream, "runs"),
    )
    writer = ProcedureExhaustWriter(journal=journal, bodies=bodies, fencing_token="writer")
    coordinate = AcceptedCoordinate.from_internal(instance.accepted_coordinate())
    for index in range(2):
        writer.append(
            stream=stream,
            partition_id="runs",
            event_kind="node_fired",
            accepted_coordinate=coordinate,
            procedure_artifact_digest=accepted_procedure.artifact_digest,
            definition_digest=accepted_procedure.procedure.definition_digest,
            actor_context=_actor(),
            recorded_at=NOW,
            payload={"node_id": f"node-{index}", "verdict": "succeeded"},
            run_id="run-a",
            admission_binding_digest=_digest("admission"),
        )
    records = journal.all_records(stream, "runs")
    manifest = ExhaustReceiptSetManifestV1(
        stream_id=stream.stream_id,
        partition_id="runs",
        first_sequence=1,
        last_sequence=2,
        record_digests=tuple(item.record_digest for item in records),
        payload_digests=tuple(item.record.payload_digest for item in records),
    )
    reducer = _Reducer()
    output = {"event_count": 2, "events": ["node_fired", "node_fired"]}
    output_digest = bodies.store(canonical_bytes(output)).digest
    manifest_digest = exhaust_receipt_set_manifest_digest(manifest)
    assert bodies.store(canonical_bytes(manifest.model_dump(mode="json"))).digest == manifest_digest
    pins = tuple(
        sorted(
            (
                _pin(
                    "procedure",
                    "Procedure",
                    accepted_procedure.procedure.identity.name,
                    accepted_procedure.artifact_digest,
                ),
                _pin("reducer", "ExhaustReducer", "count-events", reducer.reducer_digest),
                _pin(
                    "receipt-set-manifest",
                    "ReceiptSetManifest",
                    "run-a",
                    manifest_digest,
                ),
            ),
            key=lambda pin: (
                pin.role.encode(),
                pin.target.qualified.encode(),
                pin.artifact_digest.encode(),
            ),
        )
    )
    promotion = ExhaustPromotionV1(
        identity=ArtifactIdentity(kind="ExhaustPromotion", name="run-a"),
        stream_id=stream.stream_id,
        partition_id="runs",
        first_sequence=1,
        last_sequence=2,
        chain_head_digest=records[-1].record_digest,
        receipt_set_manifest_digest=manifest_digest,
        reducer_digest=reducer.reducer_digest,
        output_digest=output_digest,
        bound_generation_digests=(coordinate.generation_root,),
        pins=pins,
    )
    verifier = LocalExhaustPromotionVerifier(
        instance_id=instance.descriptor.instance_id,
        journal=journal,
        bodies=bodies,
        reducers=ExhaustReducerRegistry({reducer.reducer_digest: reducer}),
    )
    instance = PlaybillInstance.open(
        instance.root,
        trust_root=instance.trust_root,
        promotion_verifier=verifier,
    )
    _accept_tree(
        instance,
        owner,
        {
            **instance.tree_at(instance.accepted_coordinate().git_oid),
            exhaust_promotion_path(promotion.identity.name): render_exhaust_promotion(promotion),
        },
        timestamp="2026-08-17T16:00:00.000000Z",
        proposal_name="run-a-promotion",
    )

    promotion_coordinate = instance.accepted_coordinate()
    with instance.bind_accepted_projection(promotion_coordinate) as handle:
        facts = handle.typed.facts(
            "cruxible.procedure.track_record",
            identity=accepted_procedure.procedure.identity.qualified,
        )
    assert len(facts) == 1
    projected = facts[0].value
    assert projected["output"] == output
    assert projected["output_digest"] == {"$digest": output_digest}

    # `get` on the Procedure shows the same accepted track record, which the
    # SDK's ProcedureRun.track_record reads.
    from cruxible_client.contracts.get_reads import (
        GetProcedureCard,
        GetRequest,
    )
    from cruxible_core.service.discovery.get import service_playbill_get
    from cruxible_core.storage.cas import BodyAccessContext

    card = service_playbill_get(
        instance,
        request=GetRequest(ref=accepted_procedure.procedure.identity.qualified),
        access=BodyAccessContext(principal_id="test", can_read_body=False),
    ).card
    assert isinstance(card, GetProcedureCard)
    (entry,) = card.track_record
    assert entry.promotion == "run-a"
    assert (entry.first_sequence, entry.last_sequence) == (1, 2)
    assert entry.output == output
    assert entry.output_digest == output_digest

    # An unrelated delta must preserve this promotion's output and its original
    # accepting coordinate. Compare all rows against a ledger-only rebuild.
    from cruxible_core.compiler import projection_delta as delta_module
    from cruxible_core.compiler.assembler import ProjectionAssembler
    from cruxible_core.runtime import instance as instance_module
    from tests.test_indexes.test_projection_delta import _rows

    update = delta_module.update_projection_database
    stage_mvcc = instance_module.stage_mvcc_successor
    updates = []

    def tracked(*args, **kwargs):
        result = update(*args, **kwargs)
        updates.append(kwargs["changed_paths"])
        return result

    def tracked_mvcc(*args, **kwargs):
        result = stage_mvcc(*args, **kwargs)
        if result is not None:
            updates.append(kwargs["changed_paths"])
        return result

    monkeypatch.setattr(delta_module, "update_projection_database", tracked)
    monkeypatch.setattr(instance_module, "stage_mvcc_successor", tracked_mvcc)
    from cruxible_client.contracts.documents import (
        DocumentAuthority,
        DocumentLifecycle,
        DocumentShell,
        render_document,
    )

    body = instance.store_document_body(b"unrelated accepted state\n")
    document = DocumentShell(
        identity="document:unrelated",
        document_kind="note",
        title="Unrelated",
        media_type="text/plain",
        body_digest=body.digest,
        authority=DocumentAuthority(required_tier="governed_write"),
        governance_scope=("project:test",),
        lifecycle=DocumentLifecycle(revision=1),
    )
    _accept_tree(
        instance,
        owner,
        {
            **instance.tree_at(instance.accepted_coordinate().git_oid),
            "documents/unrelated.json": render_document(document),
        },
        timestamp="2026-08-17T17:00:00.000000Z",
        proposal_name="unrelated-document",
    )
    assert updates == [frozenset({"documents/unrelated.json"})]
    with instance.bind_accepted_projection(instance.accepted_coordinate()) as handle:
        facts = handle.typed.facts("cruxible.procedure.track_record")
        assert len(facts) == 1
        assert facts[0].value == projected
        expected_rows = _rows(handle.index_path)
    selected_paths = []
    original_blobs_at = instance._ledger.blobs_at
    original_record_at = instance._ledger.record_at

    def selected_blobs(oid, paths):
        selected_paths.extend(paths)
        return original_blobs_at(oid, paths)

    def selected_record(oid, path):
        selected_paths.append(path)
        return original_record_at(oid, path)

    def no_inventory(*args, **kwargs):
        raise AssertionError("floor track records scanned unrelated accepted state")

    with monkeypatch.context() as patch:
        patch.setattr(instance, "tree_at", no_inventory)
        patch.setattr(instance, "immutable_tree_at", no_inventory)
        patch.setattr(instance, "accepted_history", no_inventory)
        # blob_at delegates to blobs_at; record_at serves change-set records.
        patch.setattr(instance._ledger, "blobs_at", selected_blobs)
        patch.setattr(instance._ledger, "record_at", selected_record)
        records = _procedure_track_records(instance, coordinate=instance.accepted_coordinate())
        historical = _procedure_track_records(instance, coordinate=promotion_coordinate)
    assert records == historical
    assert records[accepted_procedure.procedure.identity.qualified][0].value == projected
    # Retained verified change-set records (d6c894080) may serve both reads
    # with no ledger read at all; any read that does happen stays selected.
    assert all(
        path == exhaust_promotion_path(promotion.identity.name) or path.startswith("changesets/")
        for path in selected_paths
    )
    assert "documents/unrelated.json" not in selected_paths
    cold_directory = tmp_path / "cold-rebuild"
    cold_directory.mkdir()
    assembler = ProjectionAssembler(
        instance._ledger,
        accepted=instance.accepted_coordinate(),
        publication_directory=cold_directory,
        bodies=instance.body_store(),
        accepted_coordinates_by_sequence=instance._accepted_coordinates_by_sequence(),
    )
    cold = assembler.assemble(
        assembler.request(output_staging_directory=cold_directory / ".stage-cold")
    )
    assert _rows(cold_directory / cold.manifest.pieces[0].name) == expected_rows
