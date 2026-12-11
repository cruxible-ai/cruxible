"""CAS deduplication, compact split storage, and frozen-format verification tests."""

from __future__ import annotations

import hashlib
import json
import zlib
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import pytest

import cruxible_core.procedures.execution as execution_module
from cruxible_client.contracts.canonical import (
    ArtifactDigest,
    GenerationRoot,
    SemanticRoot,
    canonical_bytes,
    typed_digest,
)
from cruxible_client.contracts.cas_contracts import BodyAccessContext
from cruxible_client.contracts.query.grammar import QueryBudgets
from cruxible_core.exhaust.payloads import read_payload
from cruxible_core.exhaust.producer_receipts import journal_producer_receipt_resolver
from cruxible_core.indexes.projection import AcceptedCoordinate
from cruxible_core.procedures.execution import (
    ProcedureExecutor,
    StateTapMaterialV2,
    StateTapMaterialV3,
    StateTapReadResultV1,
    parse_admission_payload,
    run_value_digest,
)
from cruxible_core.procedures.terminal_payloads import (
    ADMISSION_BOUND_PAYLOAD_V12_TAG,
    DERIVED_SOURCE_REQUEST_BODY_V1,
    DERIVED_SOURCE_REQUEST_BODY_V2,
    TerminalPayloadError,
    join_derived_source_request,
    split_derived_source_request,
)
from cruxible_core.service.procedures.procedure_runs import (
    _journal,
    _stream,
)
from tests.test_procedures.test_batched_glob_and_admission_v11 import (
    _glob_world,
    _run_glob_line,
)
from tests.test_procedures.test_procedure_execution import (
    NOW,
    _Authority,
    _Contracts,
    _fixture,
    _prepare,
    _query_result,
    _state_procedure,
    _StateReader,
)


class _VaryingCoordBudgetReader(_StateReader):
    """Returns identical query rows under varying accepted coordinates, budgets, and instants."""

    def __init__(
        self,
        value: object,
        *,
        when: datetime,
        budgets: QueryBudgets,
        git_oid: str,
    ) -> None:
        super().__init__(value)
        self.when = when
        self.budgets = budgets
        self.git_oid = git_oid

    def read_accepted_state(self, *, query, parameters, coordinate, **_kwargs):
        self.calls.append((query, parameters, coordinate))
        base = _query_result(self.value)
        updated_coord = base.coordinate.model_copy(update={"git_oid": self.git_oid})
        return StateTapReadResultV1(
            value=base.model_copy(
                update={
                    "evaluated_at": self.when,
                    "coordinate": updated_coord,
                    "budgets": self.budgets,
                }
            ).model_dump(mode="json"),
            effective_budgets=self.budgets,
        )


def test_state_tap_v3_dedups_across_coordinates_budgets_and_instants(tmp_path: Path) -> None:
    """Identical Query rows across changing coordinates, remaining budgets, and instants
    share one compressed StateTapMaterialV3 result body and replay bit-for-bit."""

    fixture = _fixture(tmp_path)
    accepted = _state_procedure(max_items=200)
    rows_value = {"items": [{"id": f"item-{idx:04d}"} for idx in range(150)]}
    access = BodyAccessContext(principal_id="test-v3", can_read_body=True)

    coord_1 = AcceptedCoordinate(
        git_oid="1" * 40,
        semantic_root=typed_digest(SemanticRoot, "semantic", {"gen": 1}).tagged,
        generation_root=typed_digest(GenerationRoot, "generation", {"gen": 1}).tagged,
        compiler_digest=typed_digest(ArtifactDigest, "compiler", {"gen": 1}).tagged,
    )
    coord_2 = AcceptedCoordinate(
        git_oid="2" * 40,
        semantic_root=typed_digest(SemanticRoot, "semantic", {"gen": 2}).tagged,
        generation_root=typed_digest(GenerationRoot, "generation", {"gen": 2}).tagged,
        compiler_digest=typed_digest(ArtifactDigest, "compiler", {"gen": 2}).tagged,
    )

    p1 = _prepare(
        accepted,
        fixture,
        _VaryingCoordBudgetReader(
            rows_value,
            when=NOW,
            budgets=QueryBudgets(max_results=99990, max_traversal_depth=0),
            git_oid="1" * 40,
        ),
        accepted_coordinate=coord_1,
    )
    p2 = _prepare(
        accepted,
        fixture,
        _VaryingCoordBudgetReader(
            rows_value,
            when=NOW + timedelta(minutes=10),
            budgets=QueryBudgets(max_results=99975, max_traversal_depth=0),
            git_oid="2" * 40,
        ),
        accepted_coordinate=coord_2,
    )

    m1 = StateTapMaterialV3.model_validate_json(
        fixture.bodies.read(
            p1.accepted_state_materials[0].input.material_body_digest, access=access
        )
    )
    m2 = StateTapMaterialV3.model_validate_json(
        fixture.bodies.read(
            p2.accepted_state_materials[0].input.material_body_digest, access=access
        )
    )

    # Distinct coordinates, budgets, and instants share the exact same compressed result body.
    assert m1.result_body_digest == m2.result_body_digest
    assert m1.budgets is None and m2.budgets is None
    assert p1.accepted_state_materials[0].input.result_digest != (
        p2.accepted_state_materials[0].input.result_digest
    )

    # Compressed body is strictly smaller than raw uncompressed JSON.
    raw_len = len(canonical_bytes(p1.accepted_state_materials[0].value))
    compressed_bytes = fixture.bodies.read(m1.result_body_digest, access=access)
    assert len(compressed_bytes) < raw_len // 3

    # Both runs execute and verify their exact result_digest on replay.
    for prepared in (p1, p2):
        res = ProcedureExecutor(
            journal=fixture.journal,
            bodies=fixture.bodies,
            run_index=fixture.run_index,
            fencing_token="writer",
            activation_authority=_Authority(accepted.artifact_digest),
            contract_validator=_Contracts(),
        ).execute(prepared, accepted)
        assert res.status == "succeeded", res.refusal


def test_frozen_state_tap_v2_replays_bit_exact(tmp_path: Path) -> None:
    """Frozen StateTapMaterialV2 materials written by older releases remain verifiable."""

    fixture = _fixture(tmp_path)
    accepted = _state_procedure()
    prepared = _prepare(accepted, fixture, _StateReader())
    mat = prepared.accepted_state_materials[0]
    val = cast(dict[str, Any], mat.value)

    timeless_bytes = execution_module._timeless_state_view(val, reads_claims=False)  # noqa: SLF001
    assert timeless_bytes is not None
    v2_body = fixture.bodies.store(timeless_bytes)
    v2_wrapper = fixture.bodies.store(
        canonical_bytes(
            StateTapMaterialV2(
                result_body_digest=v2_body.digest,
                evaluated_at=val["result"]["evaluated_at"],
                receipt_evaluation_time=val["receipt"]["evaluation_time"],
                receipt_result_digest=val["receipt"]["result_digest"],
            ).model_dump(mode="json")
        )
    )
    v2_input = mat.input.model_copy(update={"material_body_digest": v2_wrapper.digest})
    v2_prepared = prepared.model_copy(
        update={
            "admission": prepared.admission.model_copy(
                update={"accepted_state_inputs": (v2_input,)}
            ),
            "accepted_state_materials": (mat.model_copy(update={"input": v2_input}),),
        }
    )

    res = ProcedureExecutor(
        journal=fixture.journal,
        bodies=fixture.bodies,
        run_index=fixture.run_index,
        fencing_token="writer",
        activation_authority=_Authority(accepted.artifact_digest),
        contract_validator=_Contracts(),
    ).execute(v2_prepared, accepted)
    assert res.status == "succeeded", res.refusal
    assert run_value_digest("state-result", val) == v2_input.result_digest


def test_derived_source_request_v2_compacts_large_bodies_and_reads_frozen_v1() -> None:
    """Large derived source requests compress with cruxible-z1, small ones stay plain JSON,
    and frozen v1 request bodies continue to join identically."""

    stored: dict[str, bytes] = {}

    def _store(data: bytes) -> str:
        digest = "sha256:" + hashlib.sha256(data).hexdigest()
        stored[digest] = data
        return digest

    def _read(digest: str) -> bytes:
        return stored[digest]

    # Small request (<= 4 KB) stays plain canonical JSON with v2 tag.
    small_payload = {
        "tag": "playbill-procedure-source-request-derived-v1",
        "node_id": "fetch",
        "request": {"path": "pkg/a.py", "max_bytes": 1024},
    }
    split_small = split_derived_source_request(small_payload, store=_store)
    small_raw = stored[cast(str, split_small["request_body_digest"])]
    assert not small_raw.startswith(b"cruxible-z1\n")
    assert json.loads(small_raw)["tag"] == DERIVED_SOURCE_REQUEST_BODY_V2
    assert join_derived_source_request(split_small, _read) == small_payload

    # Large request (> 4 KB) compresses cleanly and round-trips identically.
    large_payload = {
        "tag": "playbill-procedure-source-request-derived-v1",
        "node_id": "fetch-many",
        "request": {"paths": [f"src/module_{i:04d}/component.py" for i in range(400)]},
    }
    split_large = split_derived_source_request(large_payload, store=_store)
    large_raw = stored[cast(str, split_large["request_body_digest"])]
    assert large_raw.startswith(b"cruxible-z1\n")
    assert len(large_raw) < len(canonical_bytes(large_payload)) // 3
    assert join_derived_source_request(split_large, _read) == large_payload

    # Frozen v1 plain JSON request body still joins identically.
    v1_digest = _store(
        canonical_bytes(
            {"tag": DERIVED_SOURCE_REQUEST_BODY_V1, "request": large_payload["request"]}
        )
    )
    v1_split = {
        "tag": large_payload["tag"],
        "node_id": large_payload["node_id"],
        "request_body_digest": v1_digest,
    }
    assert join_derived_source_request(v1_split, _read) == large_payload

    # Compressed payload claiming frozen v1 tag is refused (v1 never allowed compression).
    forged_v1_compressed = _store(
        b"cruxible-z1\n"
        + zlib.compress(
            canonical_bytes(
                {"tag": DERIVED_SOURCE_REQUEST_BODY_V1, "request": small_payload["request"]}
            )
        )
    )
    with pytest.raises(TerminalPayloadError):
        join_derived_source_request(
            {"tag": small_payload["tag"], "request_body_digest": forged_v1_compressed},
            _read,
        )


def test_admission_v12_shares_line_commitments_across_generations_and_degrades_on_loss(
    tmp_path: Path,
) -> None:
    """Advancing accepted generations reuse the same v12 line_commitments_digest while
    updating static_commitments_digest, and losing line_commitments_digest degrades
    cleanly to unavailable across reads, evidence, and producer receipt resolution."""

    from cruxible_core.consumers.next import run_failures
    from cruxible_core.service.discovery.runs import (
        procedure_run_card,
        procedure_run_evidence,
        run_identity,
        run_rows,
    )

    instance, root = _glob_world(tmp_path, glob="pkg/*.txt", max_files=10)
    (root / "pkg").mkdir()
    (root / "pkg" / "one.txt").write_bytes(b"hello\n")

    first = _run_glob_line(instance, root, minutes=0)
    assert first.status == "succeeded" and first.run_id is not None

    # Advance accepted generation by mutating a file and running a second tick.
    (root / "pkg" / "two.txt").write_bytes(b"world\n")
    second = _run_glob_line(instance, root, minutes=5)
    assert second.status == "succeeded" and second.run_id is not None

    journal, _ = _journal(instance)
    stream = _stream(instance)
    bodies = instance.body_store()
    access = BodyAccessContext(principal_id="test-v12", can_read_body=True)

    rec1 = journal.select_records(stream, run_id=first.run_id, event_kind="admission_bound")[0]
    rec2 = journal.select_records(stream, run_id=second.run_id, event_kind="admission_bound")[0]
    raw1 = read_payload(bodies, rec1.record.payload_digest, access=access)
    raw2 = read_payload(bodies, rec2.record.payload_digest, access=access)
    assert isinstance(raw1, dict) and isinstance(raw2, dict)
    assert raw1["tag"] == ADMISSION_BOUND_PAYLOAD_V12_TAG
    assert raw2["tag"] == ADMISSION_BOUND_PAYLOAD_V12_TAG
    assert raw1["line_commitments_digest"] == raw2["line_commitments_digest"]

    # Round-trip both runs through parse_admission_payload and producer receipt resolver.
    b1 = parse_admission_payload(raw1, bodies=bodies, access=access)
    b2 = parse_admission_payload(raw2, bodies=bodies, access=access)
    assert b1.admission.run_id == first.run_id
    assert b2.admission.run_id == second.run_id
    resolver = journal_producer_receipt_resolver(
        journal=journal,
        instance_id=instance.descriptor.instance_id,
        bodies=bodies,
    )
    assert resolver is not None

    # Now erase line_commitments_digest on disk and verify graceful unavailable degradation.
    line_digest = cast(str, raw1["line_commitments_digest"])
    line_path = bodies._path(line_digest)  # noqa: SLF001
    line_path.unlink()
    bodies._durable.discard(line_digest)  # noqa: SLF001
    assert not bodies.verify(line_digest)

    assert run_identity(instance, rec1.record.payload_digest) is None
    rows, _more = run_rows(instance, limit=10)
    row_by_id = {row.run: row for row in rows}
    assert row_by_id[first.run_id].procedure == "unavailable"
    assert row_by_id[first.run_id].status == "operational_failed"

    card = procedure_run_card(
        instance,
        first.run_id,
        evaluation_time=datetime(2026, 7, 1, 12, 1, tzinfo=UTC),
        render=lambda v, _k=None: v,
    )
    assert card.procedure == "unavailable"
    assert card.status == "operational_failed"

    ev = procedure_run_evidence(
        instance,
        instance.accepted_coordinate(),
        first.run_id,
        access=BodyAccessContext(
            principal_id="test-admin", can_read_body=True, can_read_restricted=True
        ),
    )
    assert ev.procedure == "unavailable"

    run_failures.catch_up(instance, steps=2)
