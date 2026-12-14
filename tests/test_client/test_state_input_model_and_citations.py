"""Commit 1 tests: multi-field cx.state_input(model=M), revision_evidence, keep_citations,
cx.run_source_captures, and dev.law/model-pipeline-state-symmetry."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Annotated, Any, ClassVar, Literal

import pytest
from fastapi.testclient import TestClient

from cruxible_client import (
    Cruxible,
    Field,
    Ref,
    RunSourceCapture,
    Subject,
    TxRefusalError,
    cite,
    ref,
)
from cruxible_client.contracts.artifacts import ArtifactPin
from cruxible_client.contracts.authoring.inputs import CaptureContractInput
from cruxible_client.contracts.capture_contract_inputs import CaptureContractInputRecord
from cruxible_client.contracts.get_reads import GetEvidence, GetRequest, GetRunEvidence
from cruxible_client.contracts.procedures.models import ReadNode
from cruxible_client.contracts.query.definitions import QueryDefinition
from cruxible_client.transport.http import CruxibleClient
from cruxible_core.procedures.execution import state_tap_view
from cruxible_core.runtime import host_api
from cruxible_core.runtime.playbill_manager import get_playbill_manager
from cruxible_core.service.discovery.get import service_playbill_get
from cruxible_core.service.procedures.procedures import PlaybillProcedureStateTapReader
from cruxible_core.storage.cas import BodyAccessContext
from tests.test_server.conftest import playbill_http  # noqa: F401
from tests.test_server.test_playbill_sdk_demo_world import _approve_and_activate
from tests.test_server.test_provider_installation import (  # noqa: F401
    installer_http,
)
from tests.test_server.test_provider_publish import publisher  # noqa: F401


class Owner(Subject):
    kind: ClassVar[str] = "sym.owner"
    name: str


class Item(Subject):
    kind: ClassVar[str] = "sym.item"
    status: Annotated[
        Literal["open", "triaged", "closed"],
        Field(
            role="normative",
            permitted_roles=("normative", "observation"),
            revision_evidence="accumulate",
        ),
    ]
    note: Annotated[
        str | None, Field(role="normative", permitted_roles=("normative", "observation"))
    ] = None
    tags: Annotated[
        list[str], Field(role="normative", permitted_roles=("normative", "observation"))
    ] = []
    aliases: Annotated[
        list[str],
        Field(list_value=True, role="normative", permitted_roles=("normative", "observation")),
    ] = []
    due_on: Annotated[
        date | None, Field(role="normative", permitted_roles=("normative", "observation"))
    ] = None
    owner: Annotated[
        Ref[Owner] | None, Field(role="normative", permitted_roles=("normative", "observation"))
    ] = None


class Summary(Subject):
    kind: ClassVar[str] = "sym.summary"
    digest_json: Annotated[
        str, Field(role="normative", permitted_roles=("normative", "observation"))
    ]


class ReplaceStatusItem(Subject):
    kind: ClassVar[str] = "sym.replace_item"
    status: Annotated[
        Literal["open", "in_review", "closed"],
        Field(role="normative", evidence="self", revision_evidence="replace"),
    ]
    free_status: Annotated[
        Literal["draft", "active", "archived"],
        Field(role="normative", evidence="self", revision_evidence="replace"),
    ] = "draft"


def _make_sdk(client: TestClient, instance_id: str, workspace: Path) -> Cruxible:
    transport = CruxibleClient(base_url="http://testserver")
    transport._client._client = client  # type: ignore[attr-defined]  # noqa: SLF001
    workspace.mkdir(parents=True, exist_ok=True)
    return Cruxible._from_client(  # noqa: SLF001
        transport,
        instance_id=instance_id,
        workspace=workspace,
    )


def _read_query_rows_as_procedure_runtime(
    instance_id: str,
    query_name: str,
    *,
    parameters: dict[str, Any] | None = None,
    at: Any = None,
) -> list[dict[str, Any]]:
    """Execute the synthesized QueryDefinition through the exact Procedure read_state path."""
    instance = get_playbill_manager().get(instance_id)
    if at is None:
        head = instance.accepted_coordinate()
    else:
        head = instance.resolve_accepted_coordinate(
            git_oid=at.git_oid,
            semantic_root=at.semantic_root,
            generation_root=at.generation_root,
            compiler_digest=at.compiler_digest,
        )
    from cruxible_client.contracts.projection import AcceptedCoordinate

    coord = AcceptedCoordinate.from_internal(head)
    with instance.bind_accepted_projection(head) as proj:
        q_row = proj.typed.envelope(f"QueryDefinition:{query_name}")
        assert q_row is not None, f"QueryDefinition:{query_name} not accepted"
        q_digest = q_row.artifact_digest

    reader = PlaybillProcedureStateTapReader(
        instance=instance,
        evaluation_time=datetime.now(UTC),
    )
    tap = reader.read_accepted_state(
        query=ArtifactPin(
            role="query-definition",
            target={"kind": "QueryDefinition", "name": query_name},
            artifact_digest=q_digest,
        ),
        parameters=parameters or {},
        coordinate=coord,
    )
    read_node = ReadNode(
        node_id="read_state",
        as_="state",
        query={"target": {"kind": "QueryDefinition", "name": query_name}},
        parameters=parameters or {},
    )
    view = state_tap_view(read_node, tap.value)
    assert isinstance(view, dict)
    rows = view["rows"]
    assert isinstance(rows, list)
    return list(rows)


def test_law_model_pipeline_state_symmetry(
    playbill_http: tuple[TestClient, str, Path],  # noqa: F811
    tmp_path: Path,
) -> None:
    """Enforces dev.law/model-pipeline-state-symmetry (ci_test).

    1. Multi-subject and single-subject cx.state_input(model=M) synthesize a governed
       QueryDefinition + row_contract (conflict_behavior='surface_conflicts', uniform
       list[dict], nullable model fields including cardinality='many' and list_value).
    2. pipe.test() produces identical list[dict] rows (subject_id + present fields,
       omitting absent ones) as the live Procedure state-tap query evaluator.
    3. Field(revision_evidence='accumulate') and tx.update(..., keep_citations=True)
       preserve primary citations across enum/value migrations.
    """
    client, instance_id, _key = playbill_http
    workspace = tmp_path / "ws"
    cx = _make_sdk(client, instance_id, workspace)

    # Seed schema including Field(revision_evidence="accumulate"), many-valued tags,
    # list_value aliases, optional fields, and Ref[Owner].
    with cx.tx(because="Seed model symmetry vocabulary") as tx:
        tx.schema(Owner, Item, Summary)
    assert tx.receipt is not None and tx.receipt.status == "accepted"

    # Verify Field(revision_evidence="accumulate") wired through tx.schema() and cx.stub().
    status_proof = cx.get("ClaimType:sym.item.status", detail="proof").value
    assert isinstance(status_proof, dict)
    assert status_proof["envelope"]["revision_evidence"] == "accumulate"
    rendered_stub = cx.stub()
    assert 'revision_evidence="accumulate"' in rendered_stub

    # Seed Subjects with a mix of present, absent, many-valued, list_value, date, and Ref fields.
    evidence_file = workspace / "report.txt"
    evidence_file.write_text("Primary finding: item-a requires triage.\n", encoding="utf-8")
    with cx.tx(because="Seed owner and items with primary file citation") as tx:
        o1 = tx.put(Owner(id="o1", name="Alice"))
        tx.put(
            Item(
                id="item-a",
                status="open",
                note="Needs work",
                tags=["zeta", "alpha"],
                aliases=["a-1", "a-2"],
                due_on=date(2026, 11, 1),
                owner=o1,
            ),
            cite=cite(evidence_file, whole=True),
        )
        tx.put(
            Item(
                id="item-b",
                status="closed",
                # note, due_on, owner are None (absent); tags is [] (absent for many-valued)
            )
        )
    assert tx.receipt is not None and tx.receipt.status == "accepted"

    # 1. Multi-subject cx.state_input(model=Item) + single-subject (subject=...)
    captured_test_rows: dict[str, list[dict[str, Any]]] = {}

    def reduce_state(
        all_items: list[dict[str, Any]],
        one_item: list[dict[str, Any]],
        second_item: list[dict[str, Any]],
        missing_item: list[dict[str, Any]],
        subset_items: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        captured_test_rows["all_items"] = all_items
        captured_test_rows["one_item"] = one_item
        captured_test_rows["second_item"] = second_item
        captured_test_rows["missing_item"] = missing_item
        captured_test_rows["subset_items"] = subset_items
        return [
            {
                "id": "snap",
                "digest_json": json.dumps(
                    {
                        "all": all_items,
                        "one": one_item,
                        "second": second_item,
                        "missing": missing_item,
                        "subset": subset_items,
                    },
                    sort_keys=True,
                ),
            }
        ]

    pipe = cx.pipeline(
        "sym.mirror",
        inputs=[
            cx.state_input("all_items", model=Item),
            cx.state_input("one_item", model=Item, subject=ref(Item, "item-a")),
            cx.state_input("second_item", model=Item, subject=ref(Item, "item-b")),
            cx.state_input("missing_item", model=Item, subject="item-missing"),
            cx.state_input("subset_items", model=Item, fields=["status", "tags"], max_rows=50),
        ],
        outputs=Summary.emit(cx, role="normative"),
        fn=reduce_state,
    )

    # Preview and stage the pipeline — verifying synthesized QueryDefinitions and row contracts.
    plan = pipe.plan()
    assert "Contract:sym.mirror.state.all_items.row@1" in plan.created_artifacts
    assert "QueryDefinition:sym.mirror.state.all_items" in plan.created_artifacts
    assert "QueryDefinition:sym.mirror.state.one_item" in plan.created_artifacts
    assert "QueryDefinition:sym.mirror.state.second_item" in plan.created_artifacts
    assert "QueryDefinition:sym.mirror.state.missing_item" in plan.created_artifacts
    assert "QueryDefinition:sym.mirror.state.subset_items" in plan.created_artifacts

    with cx.tx(because="Stage multi-field model state_input pipeline") as tx:
        tx.stage(pipe)
    assert tx.receipt is not None and tx.receipt.status == "accepted"

    # Verify synthesized QueryDefinition properties on accepted state.
    q_all_proof = cx.get("QueryDefinition:sym.mirror.state.all_items", detail="proof").value
    assert isinstance(q_all_proof, dict)
    q_all = QueryDefinition.model_validate(q_all_proof["envelope"])
    assert q_all.entry.live_subjects_only is True
    assert q_all.evaluation_policy.conflict_behavior == "surface_conflicts"
    assert q_all.result_cardinality == "many"
    assert q_all.row_contract is not None
    assert q_all.row_contract.name == "sym.mirror.state.all_items.row"
    # Read card preserves the typed definition (never silently drops live_subjects_only).
    q_all_card = cx.get("QueryDefinition:sym.mirror.state.all_items").value
    assert isinstance(q_all_card.definition, QueryDefinition)
    assert q_all_card.definition.entry.live_subjects_only is True

    # Run pipe.test() auto-hydrating from live accepted state.
    doc, outcome = pipe.test()
    assert outcome.status == "would_write" and outcome.settled is False
    assert doc is not None

    # Run exact Procedure runtime state-tap reader for all 5 synthesized queries and assert
    # byte-for-byte row equality with pipe.test()!
    runtime_all = _read_query_rows_as_procedure_runtime(instance_id, "sym.mirror.state.all_items")
    runtime_one = _read_query_rows_as_procedure_runtime(
        instance_id, "sym.mirror.state.one_item", parameters={"subject_id": "item-a"}
    )
    runtime_second = _read_query_rows_as_procedure_runtime(
        instance_id, "sym.mirror.state.second_item", parameters={"subject_id": "item-b"}
    )
    runtime_missing = _read_query_rows_as_procedure_runtime(
        instance_id, "sym.mirror.state.missing_item", parameters={"subject_id": "item-missing"}
    )
    runtime_subset = _read_query_rows_as_procedure_runtime(
        instance_id, "sym.mirror.state.subset_items"
    )

    assert captured_test_rows["all_items"] == runtime_all
    assert captured_test_rows["one_item"] == runtime_one
    assert captured_test_rows["second_item"] == runtime_second
    assert captured_test_rows["missing_item"] == runtime_missing == []
    assert captured_test_rows["subset_items"] == runtime_subset

    # Verify exact row structure: subject_id present, absent fields omitted, many-valued sorted.
    assert len(runtime_all) == 2
    row_a, row_b = runtime_all
    assert row_a == {
        "subject_id": "item-a",
        "status": "open",
        "note": "Needs work",
        "tags": ["alpha", "zeta"],
        "aliases": ["a-1", "a-2"],
        "due_on": "2026-11-01",
        "owner": "Subject:sym.owner/o1",
    }
    assert row_b == {
        "subject_id": "item-b",
        "status": "closed",
        "tags": [],
        "aliases": [],
    }
    assert "note" not in row_b
    assert "due_on" not in row_b
    assert "owner" not in row_b
    assert len(runtime_one) == 1 and runtime_one[0] == row_a
    assert runtime_subset == [
        {"subject_id": "item-a", "status": "open", "tags": ["alpha", "zeta"]},
        {"subject_id": "item-b", "status": "closed", "tags": []},
    ]

    # Also verify passing Subject instances explicitly to pipe.test() normalizes identically!
    explicit_item_a = Item(
        id="item-a",
        status="open",
        note="Needs work",
        tags=["zeta", "alpha"],
        aliases=["a-1", "a-2"],
        due_on=date(2026, 11, 1),
        owner=ref(Owner, "o1"),
    )
    explicit_item_b = Item(id="item-b", status="closed")
    pipe.test(all_items=[explicit_item_a, explicit_item_b])
    assert captured_test_rows["all_items"] == runtime_all

    # Re-planning the identical pipeline reuses the synthesized QueryDefinitions & row contracts.
    cx_fresh = _make_sdk(client, instance_id, workspace)
    pipe_again = cx_fresh.pipeline(
        "sym.mirror",
        inputs=[
            cx_fresh.state_input("all_items", model=Item),
            cx_fresh.state_input("one_item", model=Item, subject="item-a"),
            cx_fresh.state_input("second_item", model=Item, subject="item-b"),
            cx_fresh.state_input("missing_item", model=Item, subject="item-missing"),
            cx_fresh.state_input(
                "subset_items", model=Item, fields=["status", "tags"], max_rows=50
            ),
        ],
        outputs=Summary.emit(cx_fresh, role="normative"),
        fn=reduce_state,
    )
    plan_again = pipe_again.plan()
    assert "QueryDefinition:sym.mirror.state.all_items" in plan_again.reused_artifacts
    assert "Contract:sym.mirror.state.all_items.row@1" in plan_again.reused_artifacts

    # 2. Verify Field(revision_evidence="accumulate") preserves primary citation across manual
    # enum value migration without needing keep_citations.
    before_ev = cx.get("sym.item/item-a#status", detail="evidence").value
    assert isinstance(before_ev, GetEvidence)
    primary_caps = [c.capture for c in before_ev.captures if c.origin == "independent"]
    assert len(primary_caps) == 1

    with cx.tx(because="Migrate item-a status under accumulate policy") as tx:
        tx.update(Item, "item-a", status="triaged")
    assert tx.receipt is not None and tx.receipt.status == "accepted"

    after_ev = cx.get("sym.item/item-a#status", detail="evidence").value
    assert isinstance(after_ev, GetEvidence)
    assert after_ev.value == "triaged"
    after_independent = [c.capture for c in after_ev.captures if c.origin == "independent"]
    assert primary_caps[0] in after_independent

    # 3. Live model input parity after retirement (live-model-input-parity-073):
    # Retiring item-b must exclude it (no identity-only row) from cx.list, pipe.test(),
    # and live Procedure state-tap reads — both multi-Subject and subject-filtered — while
    # preserving pinned historical reads before retirement and explicit retired reads.
    before_retire = cx.refresh().coordinate
    row_a_triaged = {**row_a, "status": "triaged"}

    with cx.tx(because="Retire item-b for live-model-input-parity regression") as tx:
        tx.retire(Item, "item-b", with_claims=True, reason="superseded")
    assert tx.receipt is not None and tx.receipt.status == "accepted"

    # cx.list(Item) sees only live survivor item-a.
    live_listed = cx.list(Item)
    assert [item.id for item in live_listed] == ["item-a"]

    # pipe.test() and Procedure runtime state-tap agree after retirement (multi-Subject & filtered).
    doc_after_retire, outcome_after_retire = pipe.test()
    assert outcome_after_retire.status == "would_write" and outcome_after_retire.settled is False
    assert doc_after_retire is not None

    runtime_all_after = _read_query_rows_as_procedure_runtime(
        instance_id, "sym.mirror.state.all_items"
    )
    runtime_one_after = _read_query_rows_as_procedure_runtime(
        instance_id, "sym.mirror.state.one_item", parameters={"subject_id": "item-a"}
    )
    runtime_second_after = _read_query_rows_as_procedure_runtime(
        instance_id, "sym.mirror.state.second_item", parameters={"subject_id": "item-b"}
    )
    runtime_subset_after = _read_query_rows_as_procedure_runtime(
        instance_id, "sym.mirror.state.subset_items"
    )

    assert captured_test_rows["all_items"] == runtime_all_after == [row_a_triaged]
    assert captured_test_rows["one_item"] == runtime_one_after == [row_a_triaged]
    assert captured_test_rows["second_item"] == runtime_second_after == []
    assert (
        captured_test_rows["subset_items"]
        == runtime_subset_after
        == [{"subject_id": "item-a", "status": "triaged", "tags": ["alpha", "zeta"]}]
    )
    assert all(r["subject_id"] != "item-b" for r in runtime_all_after)

    # Explicit retired reads remain preserved via cx.list(..., include_retired=True),
    # while direct named execution of the synthesized model query agrees with
    # cx.list(Item), pipe.test(), and live Procedure state-tap (live-only).
    with_retired_ids = {item.id for item in cx.list(Item, include_retired=True)}
    assert with_retired_ids == {"item-a", "item-b"}
    from cruxible_core.service.discovery.query import service_run_playbill_query
    from cruxible_core.service.procedures.measurements import (
        RetainedQueryEvidenceV1,
        reconstruct_query_evidence,
    )

    inst = get_playbill_manager().get(instance_id)
    when_after = datetime.now(UTC)
    direct_synth_run = service_run_playbill_query(
        inst,
        name="sym.mirror.state.all_items",
        evaluation_time=when_after,
    )
    assert [r.bindings[0].subject_id for r in direct_synth_run.result.rows] == ["item-a"]
    direct_compact = cx.query(name="sym.mirror.state.all_items")
    assert [row["subject_id"] for row in direct_compact.rows] == ["item-a"]
    # Retained receipt recorded for the synthesized live-only query reproduces cleanly
    # at both post-retirement and pre-retirement coordinates.
    retained_after = RetainedQueryEvidenceV1(
        stored=None,  # type: ignore[arg-type]
        receipt=direct_synth_run.receipt,
    )
    assert reconstruct_query_evidence(inst, evidence=retained_after) is True
    direct_synth_before = service_run_playbill_query(
        inst,
        name="sym.mirror.state.all_items",
        evaluation_time=when_after,
        at=before_retire,
    )
    assert [r.bindings[0].subject_id for r in direct_synth_before.result.rows] == [
        "item-a",
        "item-b",
    ]
    retained_before = RetainedQueryEvidenceV1(
        stored=None,  # type: ignore[arg-type]
        receipt=direct_synth_before.receipt,
    )
    assert reconstruct_query_evidence(inst, evidence=retained_before) is True

    # Pinned historical reads before retirement still see BOTH item-a and item-b.
    hist_listed = cx.list(Item, at=before_retire)
    assert sorted(item.id for item in hist_listed) == ["item-a", "item-b"]

    cx_before = cx.at(before_retire)
    pipe_before = cx_before.pipeline(
        "sym.mirror",
        inputs=[
            cx_before.state_input("all_items", model=Item),
            cx_before.state_input("one_item", model=Item, subject="item-a"),
            cx_before.state_input("second_item", model=Item, subject="item-b"),
            cx_before.state_input("missing_item", model=Item, subject="item-missing"),
            cx_before.state_input(
                "subset_items", model=Item, fields=["status", "tags"], max_rows=50
            ),
        ],
        outputs=Summary.emit(cx_before, role="normative"),
        fn=reduce_state,
    )
    pipe_before.test()
    runtime_all_before = _read_query_rows_as_procedure_runtime(
        instance_id, "sym.mirror.state.all_items", at=before_retire
    )
    runtime_second_before = _read_query_rows_as_procedure_runtime(
        instance_id,
        "sym.mirror.state.second_item",
        parameters={"subject_id": "item-b"},
        at=before_retire,
    )
    assert captured_test_rows["all_items"] == runtime_all_before == [row_a_triaged, row_b]
    assert captured_test_rows["one_item"] == [row_a_triaged]
    assert captured_test_rows["second_item"] == runtime_second_before == [row_b]


def test_filtered_state_input_resolves_retired_id_to_surviving_key_holder(
    playbill_http: tuple[TestClient, str, Path],  # noqa: F811
    tmp_path: Path,
) -> None:
    """When retired canonical ID 'adv-004' resolves through a surviving lowercase key holder,
    pipe.test() and live Procedure state-tap both hydrate the survivor (never a retired stub)."""

    class CollideItem(Subject):
        kind: ClassVar[str] = "sym.collide_item"
        status: str

    client, instance_id, _key = playbill_http
    workspace = tmp_path / "ws"
    cx = _make_sdk(client, instance_id, workspace)

    with cx.tx(because="Seed colliding uppercase and lowercase keys") as tx:
        tx.schema(CollideItem, Summary)
        upper_ref = tx.put(CollideItem(id="ADV-004", status="upper"))
    assert upper_ref == Ref("sym.collide_item", "adv-004")

    with cx.tx(because="Add distinct lowercase adv-004 holder") as tx:
        lower_ref = tx.put(CollideItem(id="adv-004", status="lower-survivor"))
    assert lower_ref.id != "adv-004" and lower_ref.id.startswith("adv-004-")

    # Retire the original canonical 'adv-004' (ADV-004); the spelling 'adv-004' now resolves
    # through the surviving lowercase key holder lower_ref.
    with cx.tx(because="Retire canonical adv-004 leaving lowercase survivor") as tx:
        tx.retire(CollideItem, "adv-004", with_claims=True, reason="superseded")

    captured: list[dict[str, Any]] = []

    def reduce_one(filtered: list[dict[str, Any]]) -> list[dict[str, Any]]:
        captured.clear()
        captured.extend(filtered)
        return [{"id": "snap", "digest_json": json.dumps(filtered, sort_keys=True)}]

    pipe = cx.pipeline(
        "sym.collide_filter",
        inputs=[cx.state_input("filtered", model=CollideItem, subject="adv-004")],
        outputs=Summary.emit(cx, role="normative"),
        fn=reduce_one,
    )
    with cx.tx(because="Stage filtered collide pipeline") as tx:
        tx.stage(pipe)

    doc, outcome = pipe.test()
    assert outcome.status == "would_write" and outcome.settled is False
    assert doc is not None
    runtime_rows = _read_query_rows_as_procedure_runtime(
        instance_id,
        "sym.collide_filter.state.filtered",
        parameters={"subject_id": "adv-004"},
    )
    from cruxible_core.service.discovery.query import service_run_playbill_query

    direct_collide = service_run_playbill_query(
        get_playbill_manager().get(instance_id),
        name="sym.collide_filter.state.filtered",
        evaluation_time=datetime.now(UTC),
        parameters={"subject_id": "adv-004"},
    )
    direct_collide_rows = [
        {f.name: f.value for f in row.fields if f.state == "present"}
        for row in direct_collide.result.rows
    ]
    expected = [{"subject_id": lower_ref.id, "status": "lower-survivor"}]
    assert captured == runtime_rows == direct_collide_rows == expected


def test_independent_authored_state_input_query_preserves_declared_lifecycle_in_procedure_reader(
    playbill_http: tuple[TestClient, str, Path],  # noqa: F811
    tmp_path: Path,
) -> None:
    """An independently authored QueryDefinition wired through cx.state_input(query=...)
    produces identical rows directly and through PlaybillProcedureStateTapReader at the same
    coordinate, evaluation time, parameters, and bounds — including intentional retired reads."""
    from cruxible_client.contracts.artifacts import ArtifactIdentity
    from cruxible_client.contracts.authoring.inputs import (
        ContractFieldInput,
        ContractInput,
        QueryDefinitionInput,
    )
    from cruxible_client.contracts.procedures.artifacts import parse_procedure, procedure_path
    from cruxible_client.contracts.projection import AcceptedCoordinate
    from cruxible_client.contracts.query.definitions import (
        QueryDefinitionSpec,
        QueryEvaluationPolicy,
    )
    from cruxible_client.contracts.query.grammar import (
        QueryBudgets,
        QueryClaimValueRef,
        QueryEntry,
        QueryOrdering,
        QueryProjection,
        QueryProjectionField,
        QuerySubjectFieldRef,
    )
    from cruxible_core.query.engine import ProcedureReadCeiling
    from cruxible_core.service.discovery.query import service_run_playbill_query
    from cruxible_core.service.procedures.measurements import (
        RetainedQueryEvidenceV1,
        reconstruct_query_evidence,
    )

    client, instance_id, _key = playbill_http
    workspace = tmp_path / "ws"
    cx = _make_sdk(client, instance_id, workspace)

    row_contract_name = "sym.indep.item_row"
    # Deliberately use a `.state.` name for the default (all-Subjects) independent query
    # so we prove nothing infers live-only behavior from query naming or caller.
    all_query_name = "sym.indep.state.all_including_retired"
    live_query_name = "sym.indep.live_only_explicit"

    def _build_spec(name: str, *, live_subjects_only: bool) -> QueryDefinitionSpec:
        return QueryDefinitionSpec(
            identity=ArtifactIdentity(kind="QueryDefinition", name=name),
            entry=QueryEntry(
                binding="s",
                subject_kinds=(Item.subject_kind(),),
                live_subjects_only=live_subjects_only,
            ),
            result_binding="s",
            result_shape="subject",
            result_cardinality="many",
            dedupe="subject",
            projection=QueryProjection(
                fields=(
                    QueryProjectionField(
                        name="status",
                        value=QueryClaimValueRef(
                            binding="s", predicate=f"{Item.subject_kind()}.status"
                        ),
                    ),
                    QueryProjectionField(
                        name="subject_id",
                        value=QuerySubjectFieldRef(binding="s", field="subject_id"),
                    ),
                )
            ),
            orderings=(
                QueryOrdering(
                    key=QuerySubjectFieldRef(binding="s", field="subject_id"),
                    direction="ascending",
                    value_type="string",
                ),
            ),
            row_contract=f"{row_contract_name}@1",  # type: ignore[arg-type]
            evaluation_policy=QueryEvaluationPolicy(
                visible_verdicts=("supported",),
                visible_currency=("current",),
                conflict_behavior="surface_conflicts",
            ),
            default_budgets=QueryBudgets(max_results=500, max_traversal_depth=0),
            maximum_budgets=QueryBudgets(max_results=500, max_traversal_depth=0),
        )

    with cx.tx(because="Seed vocabulary and independent named queries") as tx:
        tx.schema(Owner, Item, Summary)
        tx.add_definitions(
            ContractInput(
                kind="contract",
                name=row_contract_name,
                version=1,
                fields={
                    "subject_id": ContractFieldInput(type="string"),
                    "status": ContractFieldInput(type="enum[open, triaged, closed]?"),
                },
            ),
            QueryDefinitionInput(
                kind="query_definition",
                query_definition=_build_spec(all_query_name, live_subjects_only=False),
            ),
            QueryDefinitionInput(
                kind="query_definition",
                query_definition=_build_spec(live_query_name, live_subjects_only=True),
            ),
        )
    assert tx.receipt is not None and tx.receipt.status == "accepted"

    with cx.tx(because="Seed two items before retiring one") as tx:
        tx.put(Item(id="item-a", status="open"))
        tx.put(Item(id="item-b", status="closed"))
    assert tx.receipt is not None and tx.receipt.status == "accepted"

    def reduce_independent(
        raw_items: list[dict[str, Any]],
        live_items: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        return [
            {
                "id": "snap",
                "digest_json": json.dumps({"raw": raw_items, "live": live_items}, sort_keys=True),
            }
        ]

    pipe = cx.pipeline(
        "sym.indep_pipe",
        inputs=[
            cx.state_input("raw_items", query=all_query_name),
            cx.state_input("live_items", query=live_query_name),
        ],
        outputs=Summary.emit(cx, role="normative"),
        fn=reduce_independent,
    )
    with cx.tx(
        because="Stage pipeline referencing independently authored state_input(query=...)"
    ) as tx:
        tx.stage(pipe)
    assert tx.receipt is not None and tx.receipt.status == "accepted"

    before_retire = cx.refresh().coordinate
    with cx.tx(because="Retire item-b") as tx:
        tx.retire(Item, "item-b", with_claims=True, reason="superseded")
    assert tx.receipt is not None and tx.receipt.status == "accepted"

    inst = get_playbill_manager().get(instance_id)
    head = inst.accepted_coordinate()
    head_coord = AcceptedCoordinate.from_internal(head)
    tree = inst.immutable_tree_at(head.git_oid)
    proc_path = procedure_path("sym.indep_pipe")
    proc_artifact = parse_procedure(tree[proc_path], path=proc_path)

    # Verify the staged Procedure's actual ReadNodes reference both independent QueryDefinitions,
    # and resolve their exact accepted digests at the admitted coordinate (as execution does).
    read_nodes_by_query = {
        node.query.target.name: node
        for node in proc_artifact.definition.nodes
        if isinstance(node, ReadNode)
    }
    assert all_query_name in read_nodes_by_query
    assert live_query_name in read_nodes_by_query
    pins_by_name: dict[str, ArtifactPin] = {}
    with inst.bind_accepted_projection(head) as proj:
        for q_name in (all_query_name, live_query_name):
            env = proj.typed.envelope(f"QueryDefinition:{q_name}")
            assert env is not None
            pins_by_name[q_name] = ArtifactPin(
                role="query-definition",
                target={"kind": "QueryDefinition", "name": q_name},
                artifact_digest=env.artifact_digest,
            )

    when = datetime.now(UTC)
    ceiling = 500
    reader = PlaybillProcedureStateTapReader(instance=inst, evaluation_time=when)

    # 1. Independently authored default query (live_subjects_only=False):
    # direct service execution (interactive and procedure-bounded), direct compact named
    # query, and Procedure reader all return BOTH item-a and retired item-b with matching rows,
    # identical receipt result_digest under equivalent bounds, and reproducible evidence replay.
    direct_all_interactive = service_run_playbill_query(
        inst,
        name=all_query_name,
        evaluation_time=when,
        parameters={},
        at=head_coord,
    )
    direct_all = service_run_playbill_query(
        inst,
        name=all_query_name,
        evaluation_time=when,
        parameters={},
        at=head_coord,
        procedure_read=ProcedureReadCeiling(rows=ceiling),
    )
    tap_all = reader.read_accepted_state(
        query=pins_by_name[all_query_name],
        parameters={},
        coordinate=head_coord,
        ceiling=ceiling,
    )
    compact_all = cx.query(name=all_query_name, at=head_coord)

    direct_all_interactive_rows = [
        {f.name: f.value for f in row.fields if f.state == "present"}
        for row in direct_all_interactive.result.rows
    ]
    direct_all_rows = [
        {f.name: f.value for f in row.fields if f.state == "present"}
        for row in direct_all.result.rows
    ]
    tap_all_rows = state_tap_view(
        ReadNode(
            node_id="read_raw_items",
            as_="raw_items",
            query={"target": {"kind": "QueryDefinition", "name": all_query_name}},
            parameters={},
        ),
        tap_all.value,
    )["rows"]
    expected_all = [
        {"subject_id": "item-a", "status": "open"},
        {"subject_id": "item-b"},
    ]
    assert direct_all_interactive_rows == direct_all_rows == tap_all_rows == expected_all
    assert [row["subject_id"] for row in compact_all.rows] == ["item-a", "item-b"]
    assert tap_all.query_receipt.result_digest == direct_all.receipt.result_digest
    assert (
        reconstruct_query_evidence(
            inst,
            evidence=RetainedQueryEvidenceV1(
                stored=None,  # type: ignore[arg-type]
                receipt=direct_all_interactive.receipt,
            ),
        )
        is True
    )

    # 2. Independently authored explicit live-only query (live_subjects_only=True):
    # direct and Procedure reader both return ONLY live survivor item-a.
    direct_live_interactive = service_run_playbill_query(
        inst,
        name=live_query_name,
        evaluation_time=when,
        parameters={},
        at=head_coord,
    )
    direct_live = service_run_playbill_query(
        inst,
        name=live_query_name,
        evaluation_time=when,
        parameters={},
        at=head_coord,
        procedure_read=ProcedureReadCeiling(rows=ceiling),
    )
    tap_live = reader.read_accepted_state(
        query=pins_by_name[live_query_name],
        parameters={},
        coordinate=head_coord,
        ceiling=ceiling,
    )
    compact_live = cx.query(name=live_query_name, at=head_coord)
    direct_live_interactive_rows = [
        {f.name: f.value for f in row.fields if f.state == "present"}
        for row in direct_live_interactive.result.rows
    ]
    direct_live_rows = [
        {f.name: f.value for f in row.fields if f.state == "present"}
        for row in direct_live.result.rows
    ]
    tap_live_rows = state_tap_view(
        ReadNode(
            node_id="read_live_items",
            as_="live_items",
            query={"target": {"kind": "QueryDefinition", "name": live_query_name}},
            parameters={},
        ),
        tap_live.value,
    )["rows"]
    assert (
        direct_live_interactive_rows
        == direct_live_rows
        == tap_live_rows
        == [{"subject_id": "item-a", "status": "open"}]
    )
    assert [row["subject_id"] for row in compact_live.rows] == ["item-a"]
    assert tap_live.query_receipt.result_digest == direct_live.receipt.result_digest
    assert (
        reconstruct_query_evidence(
            inst,
            evidence=RetainedQueryEvidenceV1(
                stored=None,  # type: ignore[arg-type]
                receipt=direct_live_interactive.receipt,
            ),
        )
        is True
    )

    # 3. Pre-retirement pinned coordinate: both queries see both live Subjects.
    tap_live_before = reader.read_accepted_state(
        query=pins_by_name[live_query_name],
        parameters={},
        coordinate=before_retire,
        ceiling=ceiling,
    )
    tap_live_before_rows = state_tap_view(
        ReadNode(
            node_id="read_live_items",
            as_="live_items",
            query={"target": {"kind": "QueryDefinition", "name": live_query_name}},
            parameters={},
        ),
        tap_live_before.value,
    )["rows"]
    assert tap_live_before_rows == [
        {"subject_id": "item-a", "status": "open"},
        {"subject_id": "item-b", "status": "closed"},
    ]


def test_existing_installed_query_definition_semantics_and_pipeline_restage_succession(
    playbill_http: tuple[TestClient, str, Path],  # noqa: F811
    tmp_path: Path,
) -> None:
    """An existing installed QueryDefinition without live_subjects_only keeps its declared
    semantics directly and through Procedure reads; re-staging a model pipeline cleanly
    revises it via governed succession to live_subjects_only=True while prior receipts replay."""
    from cruxible_client.contracts.artifacts import ArtifactIdentity
    from cruxible_client.contracts.authoring.inputs import (
        ContractFieldInput,
        ContractInput,
        QueryDefinitionInput,
    )
    from cruxible_client.contracts.projection import AcceptedCoordinate
    from cruxible_client.contracts.query.definitions import (
        QueryDefinitionSpec,
        QueryEvaluationPolicy,
        query_definition_digest,
    )
    from cruxible_client.contracts.query.grammar import (
        QueryBudgets,
        QueryClaimValueRef,
        QueryEntry,
        QueryOrdering,
        QueryProjection,
        QueryProjectionField,
        QuerySubjectFieldRef,
    )
    from cruxible_core.service.discovery.query import service_run_playbill_query
    from cruxible_core.service.procedures.measurements import (
        RetainedQueryEvidenceV1,
        reconstruct_query_evidence,
    )

    class LegacyItem(Subject):
        kind: ClassVar[str] = "sym.legacy_item"
        status: str

    client, instance_id, _key = playbill_http
    workspace = tmp_path / "ws"
    cx = _make_sdk(client, instance_id, workspace)

    q_name = "sym.legacy_pipe.state.items"
    row_contract_name = "sym.legacy_pipe.state.items.row"
    legacy_spec = QueryDefinitionSpec(
        identity=ArtifactIdentity(kind="QueryDefinition", name=q_name),
        description=(
            f"Synthesized state read for items ({LegacyItem.subject_kind()}) of sym.legacy_pipe."
        ),
        entry=QueryEntry(binding="s", subject_kinds=(LegacyItem.subject_kind(),)),
        result_binding="s",
        result_shape="subject",
        result_cardinality="many",
        dedupe="subject",
        projection=QueryProjection(
            fields=(
                QueryProjectionField(
                    name="status",
                    value=QueryClaimValueRef(
                        binding="s", predicate=f"{LegacyItem.subject_kind()}.status"
                    ),
                ),
                QueryProjectionField(
                    name="subject_id",
                    value=QuerySubjectFieldRef(binding="s", field="subject_id"),
                ),
            )
        ),
        orderings=(
            QueryOrdering(
                key=QuerySubjectFieldRef(binding="s", field="subject_id"),
                direction="ascending",
                value_type="string",
            ),
        ),
        row_contract=f"{row_contract_name}@1",  # type: ignore[arg-type]
        evaluation_policy=QueryEvaluationPolicy(
            visible_verdicts=("supported",),
            visible_currency=("current",),
            conflict_behavior="surface_conflicts",
        ),
        default_budgets=QueryBudgets(max_results=10000, max_traversal_depth=0),
        maximum_budgets=QueryBudgets(max_results=10000, max_traversal_depth=0),
    )

    with cx.tx(because="Install pre-fix synthesized QueryDefinition and seed items") as tx:
        tx.schema(LegacyItem, Summary)
        tx.add_definitions(
            ContractInput(
                kind="contract",
                name=row_contract_name,
                version=1,
                fields={
                    "subject_id": ContractFieldInput(type="string"),
                    "status": ContractFieldInput(type="string?"),
                },
            ),
            QueryDefinitionInput(kind="query_definition", query_definition=legacy_spec),
        )
        tx.put(LegacyItem(id="i1", status="active"))
        tx.put(LegacyItem(id="i2", status="old"))
    assert tx.receipt is not None and tx.receipt.status == "accepted"

    with cx.tx(because="Retire i2") as tx:
        tx.retire(LegacyItem, "i2", with_claims=True, reason="superseded")
    assert tx.receipt is not None and tx.receipt.status == "accepted"

    inst = get_playbill_manager().get(instance_id)
    pre_restage_coord = AcceptedCoordinate.from_internal(inst.accepted_coordinate())
    legacy_proof = cx.get(f"QueryDefinition:{q_name}", detail="proof").value
    assert isinstance(legacy_proof, dict)
    legacy_def = QueryDefinition.model_validate(legacy_proof["envelope"])
    assert legacy_def.entry.live_subjects_only is False
    legacy_digest = query_definition_digest(legacy_def).tagged

    # Pre-fix installed definition keeps its declared semantics (includes retired i2)
    # both directly and via Procedure state-tap reader.
    when = datetime.now(UTC)
    direct_legacy = service_run_playbill_query(inst, name=q_name, evaluation_time=when)
    proc_legacy_rows = _read_query_rows_as_procedure_runtime(instance_id, q_name)
    assert [r.bindings[0].subject_id for r in direct_legacy.result.rows] == ["i1", "i2"]
    assert proc_legacy_rows == [{"subject_id": "i1", "status": "active"}, {"subject_id": "i2"}]

    # Re-staging the model pipeline detects entry.live_subjects_only drift and revises
    # the synthesized QueryDefinition via governed succession.
    def reduce_legacy(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [{"id": "snap", "digest_json": json.dumps(items, sort_keys=True)}]

    pipe = cx.pipeline(
        "sym.legacy_pipe",
        inputs=[cx.state_input("items", model=LegacyItem)],
        outputs=Summary.emit(cx, role="normative"),
        fn=reduce_legacy,
    )
    plan = pipe.plan()
    assert f"QueryDefinition:{q_name}" in plan.revised_artifacts
    with cx.tx(because="Re-stage model pipeline to adopt live_subjects_only=True") as tx:
        tx.stage(pipe)
    assert tx.receipt is not None and tx.receipt.status == "accepted"

    updated_proof = cx.get(f"QueryDefinition:{q_name}", detail="proof").value
    assert isinstance(updated_proof, dict)
    updated_def = QueryDefinition.model_validate(updated_proof["envelope"])
    assert updated_def.entry.live_subjects_only is True
    assert updated_def.lifecycle.predecessor_digest == legacy_digest

    direct_updated = service_run_playbill_query(inst, name=q_name, evaluation_time=when)
    proc_updated_rows = _read_query_rows_as_procedure_runtime(instance_id, q_name)
    assert [r.bindings[0].subject_id for r in direct_updated.result.rows] == ["i1"]
    assert proc_updated_rows == [{"subject_id": "i1", "status": "active"}]

    # Historical receipt recorded before succession still reproduces at its coordinate.
    assert direct_legacy.receipt.coordinate.git_oid == pre_restage_coord.git_oid
    assert (
        reconstruct_query_evidence(
            inst,
            evidence=RetainedQueryEvidenceV1(
                stored=None,  # type: ignore[arg-type]
                receipt=direct_legacy.receipt,
            ),
        )
        is True
    )


def test_live_subjects_only_preserves_indexed_subject_value_seek_and_parity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Governed QueryEntry(live_subjects_only=True) preserves O(1) subject_value_seek and
    unfiltered live-only indexed selection at two sizes, with full-load and Procedure parity."""
    from cruxible_client.contracts.artifacts import ArtifactIdentity
    from cruxible_client.contracts.authoring.inputs import QueryDefinitionInput
    from cruxible_client.contracts.query.definitions import (
        AcceptedQueryDefinition,
        QueryDefinitionSpec,
        QueryEvaluationPolicy,
        query_definition_digest,
        query_definition_path,
    )
    from cruxible_client.contracts.query.grammar import (
        QueryBudgets,
        QueryClaimValueRef,
        QueryComparisonFilter,
        QueryEntry,
        QueryOrdering,
        QueryParameterDeclaration,
        QueryParameterRef,
        QueryProjection,
        QueryProjectionField,
        QuerySubjectFieldRef,
    )
    from cruxible_core.service.discovery.query import (
        _operand_probe,
        build_accepted_query_facts,
        evaluate_accepted_query,
        service_run_playbill_query,
    )
    from cruxible_core.service.discovery.query_pushdown import select_query_facts
    from tests.test_server.conftest import _fresh_playbill_http

    class IdxOwner(Subject):
        kind: ClassVar[str] = "sym.idx_owner"
        name: str

    class IdxItem(Subject):
        kind: ClassVar[str] = "sym.idx_item"
        owner: Ref[IdxOwner]

    class IdxRetiredKind(Subject):
        kind: ClassVar[str] = "sym.idx_retired_kind"
        label: str

    owner_kind = IdxOwner.subject_kind()
    item_kind = IdxItem.subject_kind()
    retired_kind = IdxRetiredKind.subject_kind()
    owner_pred = f"{item_kind}.owner"
    label_pred = f"{retired_kind}.label"

    q_spec = QueryDefinitionSpec(
        identity=ArtifactIdentity(kind="QueryDefinition", name="sym.idx_by_owner"),
        entry=QueryEntry(binding="i", subject_kinds=(item_kind,), live_subjects_only=True),
        where=QueryComparisonFilter(
            left=QueryClaimValueRef(binding="i", predicate=owner_pred),
            operator="eq",
            right=QueryParameterRef(parameter="owner"),
            value_type="subject_reference",
        ),
        result_binding="i",
        result_shape="subject",
        result_cardinality="many",
        dedupe="subject",
        projection=QueryProjection(
            fields=(
                QueryProjectionField(
                    name="subject_id",
                    value=QuerySubjectFieldRef(binding="i", field="subject_id"),
                ),
            )
        ),
        parameters=(
            QueryParameterDeclaration(name="owner", value_type="subject_reference", required=True),
        ),
        evaluation_policy=QueryEvaluationPolicy(
            visible_verdicts=("supported",),
            visible_currency=("current",),
            conflict_behavior="surface_conflicts",
        ),
        default_budgets=QueryBudgets(max_results=500, max_traversal_depth=0),
        maximum_budgets=QueryBudgets(max_results=500, max_traversal_depth=0),
    )

    unfiltered_live_spec = QueryDefinitionSpec(
        identity=ArtifactIdentity(kind="QueryDefinition", name="sym.idx_live_ordered"),
        entry=QueryEntry(binding="r", subject_kinds=(retired_kind,), live_subjects_only=True),
        result_binding="r",
        result_shape="subject",
        result_cardinality="many",
        dedupe="subject",
        projection=QueryProjection(
            fields=(
                QueryProjectionField(
                    name="label",
                    value=QueryClaimValueRef(binding="r", predicate=label_pred),
                ),
                QueryProjectionField(
                    name="subject_id",
                    value=QuerySubjectFieldRef(binding="r", field="subject_id"),
                ),
            )
        ),
        orderings=(
            QueryOrdering(
                key=QuerySubjectFieldRef(binding="r", field="subject_id"),
                direction="ascending",
                value_type="string",
            ),
        ),
        evaluation_policy=QueryEvaluationPolicy(
            visible_verdicts=("supported",),
            visible_currency=("current",),
            conflict_behavior="surface_conflicts",
        ),
        default_budgets=QueryBudgets(max_results=500, max_traversal_depth=0),
        maximum_budgets=QueryBudgets(max_results=500, max_traversal_depth=0),
    )

    selected_counts: list[int] = []
    loaded_claim_counts: list[int] = []
    unfiltered_selected_counts: list[int] = []
    unfiltered_loaded_claim_counts: list[int] = []
    for unrelated in (10, 100):
        sub_root = tmp_path / f"sz_{unrelated}"
        sub_root.mkdir()
        fixture = _fresh_playbill_http(sub_root, monkeypatch, require_independent_approval=False)
        client, instance_id, _ = next(fixture)
        try:
            cx = _make_sdk(client, instance_id, sub_root / "ws")
            with cx.tx(because="Seed indexed subject_value_seek world") as tx:
                tx.schema(IdxOwner, IdxItem, IdxRetiredKind)
                tx.add_definitions(
                    QueryDefinitionInput(kind="query_definition", query_definition=q_spec),
                    QueryDefinitionInput(
                        kind="query_definition", query_definition=unfiltered_live_spec
                    ),
                )
                target_ref = tx.put(IdxOwner(id="target", name="Target"))
                other_ref = tx.put(IdxOwner(id="other", name="Other"))
                tx.put(IdxItem(id="match-live", owner=target_ref))
                tx.put(IdxItem(id="match-retired", owner=target_ref))
                for idx in range(unrelated):
                    tx.put(IdxItem(id=f"u-{idx:03d}", owner=other_ref))
                tx.put(IdxRetiredKind(id="sole-survivor", label="alive"))
                for idx in range(unrelated):
                    tx.put(IdxRetiredKind(id=f"ret-{idx:03d}", label=f"old-{idx}"))
            with cx.tx(because="Retire match-retired and unrelated retired-kind items") as tx:
                tx.retire(IdxItem, "match-retired", with_claims=True, reason="superseded")
                for idx in range(unrelated):
                    tx.retire(
                        IdxRetiredKind, f"ret-{idx:03d}", with_claims=True, reason="superseded"
                    )

            when = datetime.now(UTC)
            instance = get_playbill_manager().get(instance_id)
            coord = instance.accepted_coordinate()
            tree = instance.immutable_tree_at(coord.git_oid)
            accepted_def = AcceptedQueryDefinition(
                path=query_definition_path(q_spec.identity.name),
                artifact_digest=query_definition_digest(q_spec).tagged,
                query=q_spec,
            )
            params = {"owner": f"Subject:{owner_kind}/target"}
            with instance.bind_accepted_projection(coord) as proj:
                conn = proj.typed.connection
                probe = _operand_probe(
                    accepted_def,
                    parameters=params,
                    evaluation_time=when,
                    canonical_forms={},
                    key_normalizers={},
                    connection=conn,
                )
                sel = select_query_facts(
                    conn,
                    q_spec,
                    parameters=params,
                    budgets=None,
                    source=tree,
                    operands=probe,
                )
                unfiltered_sel = select_query_facts(
                    conn,
                    unfiltered_live_spec,
                    parameters=None,
                    budgets=None,
                    source=tree,
                )
            assert sel is not None and sel.paths is not None
            selected_counts.append(len(sel.paths))
            scoped_facts = build_accepted_query_facts(
                instance,
                coordinate=coord,
                predicates=q_spec.referenced_predicates,
                subject_kinds=q_spec.entry.subject_kinds,
                entry_subject_paths=sel.paths,
                claim_paths=sel.claim_paths,
            )
            loaded_claim_counts.append(len(scoped_facts.claims))

            assert unfiltered_sel is not None and unfiltered_sel.paths is not None
            unfiltered_selected_counts.append(len(unfiltered_sel.paths))
            unfiltered_facts = build_accepted_query_facts(
                instance,
                coordinate=coord,
                predicates=unfiltered_live_spec.referenced_predicates,
                subject_kinds=unfiltered_live_spec.entry.subject_kinds,
                entry_subject_paths=unfiltered_sel.paths,
                claim_paths=unfiltered_sel.claim_paths,
            )
            unfiltered_loaded_claim_counts.append(len(unfiltered_facts.claims))

            # Verify evaluator parity between pushdown, full-load oracle, direct named run,
            # and Procedure reader driven solely by QueryEntry.live_subjects_only=True.
            indexed_res = evaluate_accepted_query(
                instance,
                accepted_def,
                coordinate=coord,
                evaluation_time=when,
                parameters=params,
            )
            whole = build_accepted_query_facts(instance, coordinate=coord)
            oracle_res = evaluate_accepted_query(
                instance,
                accepted_def,
                coordinate=coord,
                evaluation_time=when,
                parameters=params,
                facts=lambda whole=whole: whole,
            )
            assert indexed_res == oracle_res
            assert [r.bindings[0].subject_id for r in indexed_res.rows] == ["match-live"]
            direct_run = service_run_playbill_query(
                instance,
                name="sym.idx_by_owner",
                evaluation_time=when,
                parameters=params,
            )
            proc_rows = _read_query_rows_as_procedure_runtime(
                instance_id, "sym.idx_by_owner", parameters=params
            )
            assert [r.bindings[0].subject_id for r in direct_run.result.rows] == ["match-live"]
            assert proc_rows == [{"subject_id": "match-live"}]

            unfiltered_def = AcceptedQueryDefinition(
                path=query_definition_path(unfiltered_live_spec.identity.name),
                artifact_digest=query_definition_digest(unfiltered_live_spec).tagged,
                query=unfiltered_live_spec,
            )
            unfiltered_indexed = evaluate_accepted_query(
                instance,
                unfiltered_def,
                coordinate=coord,
                evaluation_time=when,
            )
            unfiltered_oracle = evaluate_accepted_query(
                instance,
                unfiltered_def,
                coordinate=coord,
                evaluation_time=when,
                facts=lambda whole=whole: whole,
            )
            assert unfiltered_indexed == unfiltered_oracle
            assert [r.bindings[0].subject_id for r in unfiltered_indexed.rows] == ["sole-survivor"]
        finally:
            list(fixture)

    # Indexed candidate and Claim-load counts stay O(1) (= 1) at both 10 and 100 unrelated/retired.
    assert selected_counts == [1, 1]
    assert loaded_claim_counts == [1, 1]
    assert unfiltered_selected_counts == [1, 1]
    assert unfiltered_loaded_claim_counts == [1, 1]


def test_keep_citations_preserves_non_self_captures_and_checks_admission_policy(
    playbill_http: tuple[TestClient, str, Path],  # noqa: F811
    tmp_path: Path,
) -> None:
    """Server-side keep_citations=True carries live non-self Captures across value migrations,
    excluding coordinator_self_source, checking evidence_admission_policy, and showing in diff."""
    client, instance_id, _key = playbill_http
    workspace = tmp_path / "ws"
    cx = _make_sdk(client, instance_id, workspace)

    # Seed ReplaceStatusItem (revision_evidence="replace") and a snapshot file.
    snap_bytes = b'{"item":"r1","status":"open"}\n'
    snap_file = workspace / "snap.json"
    snap_file.write_bytes(snap_bytes)

    with cx.tx(because="Seed capture contract and replace-policy schema") as tx:
        tx.add_definitions(
            CaptureContractInput(
                kind="capture_contract",
                capture_contract=CaptureContractInputRecord(
                    name="sym.secondary_feed",
                    shape="http_response",
                    grade="observed",
                ),
            ),
        )
        tx.schema(ReplaceStatusItem)
    assert tx.receipt is not None and tx.receipt.status == "accepted"

    notes_file = workspace / "notes.txt"
    notes_file.write_text("Primary migration source evidence line.\n", encoding="utf-8")
    extra_file = workspace / "extra.txt"
    extra_file.write_text("Additional evidence attached on migration.\n", encoding="utf-8")

    # Seed Subject:
    # - status has evidence="captured" (snapshot source contract), revision_evidence="replace"
    # - free_status has evidence="self", revision_evidence="replace", cited with notes_file
    with cx.tx(because="Seed replace-policy item with primary snapshot citation") as tx:
        tx.put(
            ReplaceStatusItem(id="r1", status="open", free_status="draft"),
            cite=cx.snapshot(snap_file, source_id="sym.snap_src", whole=True),
        )
    assert tx.receipt is not None and tx.receipt.status == "accepted"

    status_before = cx.get("sym.replace_item/r1#status", detail="evidence").value
    assert isinstance(status_before, GetEvidence)
    assert len(status_before.captures) == 1
    cap_handle = status_before.captures[0].capture
    snap_contract_name = status_before.captures[0].contract.removeprefix("CaptureContract:")
    status_proof = cx.get("sym.replace_item/r1#status", detail="proof").value
    assert hasattr(status_proof, "admission_accounts")
    cap_digest = status_proof.admission_accounts[0].capture_digest

    # Tighten status to evidence="captured" admitting the snapshot's CaptureContract.
    class CapturedStatusItem(Subject):
        kind: ClassVar[str] = "sym.replace_item"
        status: Literal["open", "in_review", "closed"] = Field(
            role="normative",
            evidence="captured",
            contracts=(snap_contract_name,),
            revision_evidence="replace",
        )
        free_status: Literal["draft", "active", "archived"] = Field(
            default="draft",
            role="normative",
            evidence="self",
            revision_evidence="replace",
        )

    with cx.tx(because="Tighten status to require captured snapshot evidence") as tx:
        tx.schema(CapturedStatusItem)
    assert tx.receipt is not None and tx.receipt.status == "accepted"

    # Also attach a file citation + self-source to free_status, so we verify coordinator_self_source
    # is excluded when keep_citations=True carries non-self Captures forward.
    with cx.tx(because="Cite notes.txt on free_status") as tx:
        tx.update(
            CapturedStatusItem,
            "r1",
            free_status="draft",
            cite=cite(notes_file, whole=True),
        )
    assert tx.receipt is not None and tx.receipt.status == "accepted"
    free_before = cx.get("sym.replace_item/r1#free_status", detail="evidence").value
    assert isinstance(free_before, GetEvidence)
    non_self_before = {c.capture for c in free_before.captures if c.origin == "independent"}
    assert len(non_self_before) >= 1

    # 1. Without keep_citations=True on evidence="captured" status, omitting cite= refuses!
    with pytest.raises(TxRefusalError) as refused:
        with cx.tx(because="Try migrating status without cite or keep_citations") as tx:
            tx.update(CapturedStatusItem, "r1", status="in_review")
    assert refused.value.error_code == "cruxible.write.evidence_required"

    # 2. With keep_citations=True (and NO cite=), status migrates and preserves cap_digest!
    # Use accept="never" first so we can inspect the proposal diff explicitly!
    with cx.tx(
        because="Migrate status to in_review preserving primary capture", accept="never"
    ) as tx:
        tx.update(CapturedStatusItem, "r1", status="in_review", keep_citations=True)
    assert tx.receipt is not None and tx.receipt.status == "proposed"
    assert tx.receipt.proposal_id is not None
    proposal_id = tx.receipt.proposal_id
    # Inspect proposal proof/review to confirm explicit re-citation is visible in the proposal.
    proposal_proof = cx.get(f"Proposal:{proposal_id}", detail="proof").value
    assert proposal_proof is not None
    assert cap_digest in json.dumps(proposal_proof)
    # Activate it via direct test client / approve_and_activate.
    _approve_and_activate(client, instance_id, _key, proposal_id)

    status_after = cx.get("sym.replace_item/r1#status", detail="evidence").value
    assert isinstance(status_after, GetEvidence)
    assert status_after.value == "in_review"
    assert len(status_after.captures) == 1
    assert status_after.captures[0].origin == "independent"
    assert status_after.captures[0].capture == cap_handle

    # 3. With keep_citations=True AND cite=extra_file on free_status, BOTH the previous
    # non-self captures AND the new extra_file capture are preserved, while coordinator_self_source
    # from earlier revisions is NOT carried forward!
    with cx.tx(because="Migrate free_status keeping prior non-self citations plus extra") as tx:
        tx.update(
            ReplaceStatusItem,
            "r1",
            free_status="active",
            cite=cite(extra_file, whole=True),
            keep_citations=True,
        )
    assert tx.receipt is not None and tx.receipt.status == "accepted"

    free_after = cx.get("sym.replace_item/r1#free_status", detail="evidence").value
    assert isinstance(free_after, GetEvidence)
    assert free_after.value == "active"
    assert all(c.origin != "self_source" for c in free_after.captures)
    after_handles = {c.capture for c in free_after.captures}
    assert non_self_before <= after_handles
    assert len(after_handles) == len(non_self_before) + 1

    # 4. Evolve ClaimType to remove sym.evidence_feed from admission policy -> keep_citations=True
    # must STILL be validated against evidence_admission_policy and refuse!
    class NarrowedItem(Subject):
        kind: ClassVar[str] = "sym.replace_item"
        status: Annotated[
            Literal["open", "in_review", "closed"],
            Field(
                role="normative",
                evidence="captured",
                contracts=("sym.secondary_feed",),
                revision_evidence="replace",
            ),
        ]

    with cx.tx(because="Narrow status admission policy to secondary_feed only") as tx:
        tx.schema(NarrowedItem)
    assert tx.receipt is not None and tx.receipt.status == "accepted"

    with pytest.raises(TxRefusalError) as policy_refused:
        with cx.tx(because="Attempt keep_citations with now-disallowed capture") as tx:
            tx.update(NarrowedItem, "r1", status="closed", keep_citations=True)
    assert policy_refused.value.error_code


def test_procedure_run_evidence_and_c14_withholding_direct(
    playbill_http: tuple[TestClient, str, Path],  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """get ProcedureRun:<id> detail='evidence' and cx.run_source_captures(run_id) respect C14
    withholding and avoid loading detail='proof'."""
    from cruxible_client.contracts.authoring.inputs import (
        ContractFieldInput,
        ContractInput,
        ProcedureInput,
    )
    from cruxible_client.contracts.capture_contract_inputs import (
        CaptureContractInputRecord as _CCRec,
    )
    from cruxible_client.contracts.procedures.authored import CallStep, ReturnFields
    from cruxible_client.contracts.procedures.extract import CaptureLayout
    from tests.core_support._light_capture_support import JSON_DECODING
    from tests.support.layouts import record_set, thin_step
    from tests.support.procedures import procedure_spec

    client, instance_id, _key = playbill_http
    workspace = tmp_path / "ws"
    workspace.mkdir(parents=True, exist_ok=True)
    host_api.attach_workspace(instance_id, str(workspace))
    manager = get_playbill_manager()
    operator = manager.provider_runtime_operator()
    monkeypatch.setattr(
        operator,
        "config",
        operator.config.model_copy(update={"workspace_allowed_roots": (str(workspace.resolve()),)}),
    )
    cx = _make_sdk(client, instance_id, workspace)

    secret_bytes = b'{"items":[{"val":"top-secret-value"}]}'
    public_bytes = b'{"items":[{"val":"hello"}]}'
    (workspace / "secret.json").write_bytes(secret_bytes)
    (workspace / "public.json").write_bytes(public_bytes)

    item_layout = CaptureLayout.model_validate(
        {
            "records": {
                "items": record_set(
                    at="/items/*",
                    row="sym.item_row@1",
                    fields={"val": {"at": "val"}},
                )
            }
        }
    )
    with cx.tx(because="Seed restricted and public capture contracts") as tx:
        tx.add_definitions(
            ContractInput(
                kind="contract",
                name="sym.item_row",
                version=1,
                fields={"val": ContractFieldInput(type="string")},
            ),
            CaptureContractInput(
                kind="capture_contract",
                capture_contract=_CCRec(
                    name="sym.secret_feed",
                    shape="foreign_span",
                    grade="observed",
                    body_access="restricted",
                    decoding=JSON_DECODING,
                    layout=item_layout,
                ),
            ),
            CaptureContractInput(
                kind="capture_contract",
                capture_contract=_CCRec(
                    name="sym.public_feed",
                    shape="foreign_span",
                    grade="observed",
                    decoding=JSON_DECODING,
                    layout=item_layout,
                ),
            ),
        )
    assert tx.receipt is not None and tx.receipt.status == "accepted"

    proc_spec = procedure_spec(
        reference_text=True,
        procedure="sym.inspect_caps",
        input={},
        output={"pub_count": "int", "sec_count": "int"},
        slots={"read_file": {"capability": "workspace.file@1"}},
        steps=[
            CallStep(
                call="read_pub",
                slot="read_file",
                input={"relative_path": "public.json", "logical_source": "sym.public_src"},
                captures={"capture": "sym.public_feed"},
            ),
            CallStep(
                call="read_sec",
                slot="read_file",
                input={"relative_path": "secret.json", "logical_source": "sym.secret_src"},
                captures={"capture": "sym.secret_feed"},
            ),
            thin_step("ext_pub", capture="$read_pub.capture", records="items"),
            thin_step("ext_sec", capture="$read_sec.capture", records="items"),
        ],
        returns=ReturnFields(fields={"pub_count": "$ext_pub.count", "sec_count": "$ext_sec.count"}),
    )
    with cx.tx(because="Author direct capture consumer") as tx_proc:
        tx_proc.add_definitions(ProcedureInput(kind="procedure", spec=proc_spec))
    assert tx_proc.receipt is not None and tx_proc.receipt.status == "accepted"

    proc_handle = cx.accepted_procedure("sym.inspect_caps")
    run_state = proc_handle.run(input=proc_handle.input())
    run_id = run_state.run_id

    # 1. Admin / default test client (has restricted access) sees both captures via
    # get ProcedureRun:<id> detail="evidence" and cx.run_source_captures(run_id).
    ev_card = cx.get(f"ProcedureRun:{run_id}", detail="evidence")
    assert isinstance(ev_card.value, GetRunEvidence)
    assert ev_card.value.run == run_id
    assert len(ev_card.value.captures) == 2

    caps = cx.run_source_captures(run_id)
    assert len(caps) == 2
    assert all(isinstance(c, RunSourceCapture) for c in caps)
    by_source = {c.source: c for c in caps}
    pub_cap = by_source["sym.public_src"]
    sec_cap = by_source["sym.secret_src"]
    assert pub_cap.contract == "CaptureContract:sym.public_feed"
    assert pub_cap.grade == "observed"
    assert pub_cap.path == "public.json"
    assert pub_cap.byte_length == len(public_bytes)
    assert sec_cap.contract == "CaptureContract:sym.secret_feed"
    assert sec_cap.path == "secret.json"
    assert sec_cap.byte_length == len(secret_bytes)

    # 2. C14 withholding: a reader without can_read_restricted gets withheld=True and
    # redacted metadata (no path, no source, no contract, no byte_length) on the
    # restricted capture while still seeing the public capture.
    instance = manager.get(instance_id)
    unprivileged = BodyAccessContext(
        principal_id="reader-no-restricted",
        can_read_body=True,
        can_read_restricted=False,
    )
    restricted_res = service_playbill_get(
        instance,
        request=GetRequest(ref=f"ProcedureRun:{run_id}", detail="evidence", surface="sdk"),
        access=unprivileged,
    )
    assert isinstance(restricted_res.evidence, GetRunEvidence)
    assert restricted_res.evidence.withheld is not None
    res_by_digest = {c.digest: c for c in restricted_res.evidence.captures}
    sec_entry = res_by_digest[sec_cap.digest]
    assert sec_entry.withheld is True
    assert sec_entry.source is None
    assert sec_entry.observed_at is None
    assert sec_entry.byte_length is None
    assert sec_entry.contract is None
    assert sec_entry.path is None
    assert "secret.json" not in json.dumps(restricted_res.model_dump(mode="json"))
    # Public capture remains readable.
    pub_entry = res_by_digest[pub_cap.digest]
    assert pub_entry.withheld is False
    assert pub_entry.source == "sym.public_src"
    assert pub_entry.path == "public.json"
    assert pub_entry.byte_length == len(public_bytes)


@pytest.mark.parametrize("installer_http", [False], indirect=True)
def test_live_line_run_state_input_model_accumulate_and_run_source_captures(
    publisher: tuple[Any, CruxibleClient, str, Any, Path],  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """End-to-end live Line run verifying pipe.test() == live line run for model state_input,
    Field(revision_evidence='accumulate') across Line updates, and cx.run_source_captures."""
    http, client, instance_id, reviewer, runtime = publisher
    workspace = tmp_path / "live_ws"
    (workspace / "feeds").mkdir(parents=True)
    host_api.attach_workspace(instance_id, str(workspace))
    manager = get_playbill_manager()
    operator = manager.provider_runtime_operator()
    monkeypatch.setattr(
        operator,
        "config",
        operator.config.model_copy(update={"workspace_allowed_roots": (str(workspace.resolve()),)}),
    )

    cx = Cruxible._from_client(  # noqa: SLF001
        client,
        instance_id=instance_id,
        workspace=workspace,
        clock=lambda: datetime.now(UTC),
    )
    for entry in client.list_proposals(instance_id, status="open").entries:
        if entry.accepted_generation is None:
            _approve_and_activate(http, instance_id, reviewer, entry.proposal_id)

    with cx.tx(because="Seed live symmetry vocabulary") as tx:
        tx.add_definitions(
            CaptureContractInput(
                kind="capture_contract",
                capture_contract=CaptureContractInputRecord(
                    name="sym.live_feed",
                    shape="http_response",
                    grade="observed",
                ),
            )
        )
        tx.schema(Owner, Item, Summary)
    assert tx.receipt is not None and tx.receipt.status == "accepted"

    feed_path = workspace / "feeds" / "update.json"
    feed_path.write_text(json.dumps({"next_status": "triaged"}), encoding="utf-8")
    primary_doc = workspace / "primary.txt"
    primary_doc.write_text("Primary citation before line migration.\n", encoding="utf-8")

    with cx.tx(because="Seed item-a and item-b with primary citation") as tx:
        o1 = tx.put(Owner(id="o1", name="Alice"))
        tx.put(
            Item(
                id="item-a",
                status="open",
                tags=["b", "a"],
                aliases=["x"],
                owner=o1,
            ),
            cite=cite(primary_doc, whole=True),
        )
        tx.put(
            Item(
                id="item-b",
                status="closed",
            )
        )
    assert tx.receipt is not None and tx.receipt.status == "accepted"

    before_ev = cx.get("sym.item/item-a#status", detail="evidence").value
    assert isinstance(before_ev, GetEvidence)
    primary_handle = next(c.capture for c in before_ev.captures if c.origin == "independent")

    reducer_src = (
        "import json\n"
        "def reduce(feed, items, single_item, retired_item):\n"
        "    payload = json.loads(feed.text)\n"
        "    return {\n"
        "        'item': [\n"
        "            {\n"
        "                'id': row['subject_id'],\n"
        "                'status': payload['next_status'],\n"
        "                'tags': row.get('tags', []),\n"
        "                'aliases': row.get('aliases', []),\n"
        "            }\n"
        "            for row in items\n"
        "        ],\n"
        "        'summary': [\n"
        "            {\n"
        "                'id': 'echo',\n"
        "                'digest_json': json.dumps(\n"
        "                    {\n"
        "                        'items': items,\n"
        "                        'single': single_item,\n"
        "                        'retired': retired_item,\n"
        "                    },\n"
        "                    sort_keys=True,\n"
        "                ),\n"
        "            }\n"
        "        ],\n"
        "    }\n"
    )
    reducer_file = tmp_path / "live_sym_reducer.py"
    reducer_file.write_text(reducer_src, encoding="utf-8")

    # Execute same reducer function locally via pipe.test()!
    ns: dict[str, Any] = {}
    exec(reducer_src, ns)

    class _FakeFeed:
        text = feed_path.read_text(encoding="utf-8")

    pipe = cx.pipeline(
        "sym.live_pipe",
        inputs=[
            cx.file_input(
                "feed",
                capture_contract="sym.live_feed",
                logical_source="sym.live_feed",
                path="feeds/update.json",
            ),
            cx.state_input("items", model=Item),
            cx.state_input("single_item", model=Item, subject="item-a"),
            cx.state_input("retired_item", model=Item, subject="item-b"),
        ],
        outputs=[
            Item.emit(cx, fields=["status", "tags", "aliases"], role="normative"),
            Summary.emit(cx, role="normative"),
        ],
        fn=ns["reduce"],
    )

    test_doc, test_outcome = pipe.test(feed=_FakeFeed())
    assert test_outcome.status == "would_write" and test_outcome.settled is False
    assert test_doc is not None
    test_echo = test_doc["summary"][0]["digest_json"]

    # Register, publish, bind Line + settle Mandate, and run live!
    with cx.tx(because="Register sym.live_pipe pipeline") as tx_reg:
        tx_reg.stage(pipe)
    assert tx_reg.receipt is not None and tx_reg.receipt.status == "accepted"
    pub = pipe.publish_provider(reducer_file, fn="reduce", runtime_wheel=runtime)
    assert pub.install.registered, pub.install
    pipe_bound = cx.pipeline(
        "sym.live_pipe",
        inputs=[
            cx.file_input(
                "feed",
                capture_contract="sym.live_feed",
                logical_source="sym.live_feed",
                path="feeds/update.json",
            ),
            cx.state_input("items", model=Item),
            cx.state_input("single_item", model=Item, subject="item-a"),
            cx.state_input("retired_item", model=Item, subject="item-b"),
        ],
        outputs=[
            Item.emit(cx, fields=["status", "tags", "aliases"], role="normative"),
            Summary.emit(cx, role="normative"),
        ],
        fn=ns["reduce"],
    )
    with cx.tx(because="Bind sym.live_pipe Line and settle Mandate") as tx_bind:
        tx_bind.stage(
            pipe_bound,
            provider=pub,
            mandate="settle",
            allow_create=True,
            expires="P30D",
        )
    assert tx_bind.receipt is not None and tx_bind.receipt.status == "accepted"

    run = cx.line("sym.live_pipe").run()
    assert run.succeeded, (run.status, run.outcome.terminal)

    # 1. Live line run saw the EXACT same rows as pipe.test()!
    live_summary = cx.get(Summary, "echo")
    assert live_summary.digest_json == test_echo

    # 2. Field(revision_evidence="accumulate") preserved primary_doc across the Line update!
    after_ev = cx.get("sym.item/item-a#status", detail="evidence").value
    assert isinstance(after_ev, GetEvidence)
    assert after_ev.value == "triaged"
    after_handles = {c.capture for c in after_ev.captures}
    assert primary_handle in after_handles
    assert len(after_handles) >= 2  # both primary citation AND derived pipeline capture

    # 3. cx.run_source_captures(run.run_id) returns primary observed source capture cleanly!
    source_caps = cx.run_source_captures(run.run_id)
    assert len(source_caps) == 1
    assert source_caps[0].grade == "observed"
    assert source_caps[0].contract == "CaptureContract:sym.live_feed"
    assert source_caps[0].path == "feeds/update.json"
    all_caps = cx.run_source_captures(run.run_id, include_derived=True)
    assert len(all_caps) == 2
    assert {c.grade for c in all_caps} == {"observed", "derived"}

    # 4. Retire item-b and verify cx.list, pipe.test(), and live Line run all agree (survivor only,
    # no identity-only row for item-b) while pinned historical read before retirement sees both!
    before_retire = cx.refresh().coordinate
    with cx.tx(because="Retire item-b before second live Line run") as tx:
        tx.retire(Item, "item-b", with_claims=True, reason="superseded")
    assert tx.receipt is not None and tx.receipt.status == "accepted"

    assert [item.id for item in cx.list(Item)] == ["item-a"]
    assert sorted(item.id for item in cx.list(Item, at=before_retire)) == ["item-a", "item-b"]
    assert sorted(item.id for item in cx.list(Item, include_retired=True)) == ["item-a", "item-b"]

    feed_path.write_text(json.dumps({"next_status": "closed"}), encoding="utf-8")

    class _FakeFeedAfter:
        text = feed_path.read_text(encoding="utf-8")

    test_doc_after, test_outcome_after = pipe.test(feed=_FakeFeedAfter())
    assert test_outcome_after.status == "would_write" and test_outcome_after.settled is False
    assert test_doc_after is not None
    test_echo_after = test_doc_after["summary"][0]["digest_json"]

    run_after = cx.line("sym.live_pipe").run()
    assert run_after.succeeded, (run_after.status, run_after.outcome.terminal)
    live_summary_after = cx.get(Summary, "echo")
    assert live_summary_after.digest_json == test_echo_after

    parsed_echo = json.loads(live_summary_after.digest_json)
    assert [r["subject_id"] for r in parsed_echo["items"]] == ["item-a"]
    assert [r["subject_id"] for r in parsed_echo["single"]] == ["item-a"]
    assert parsed_echo["retired"] == []
    # Direct named execution of the synthesized model queries matches live Line run and cx.list.
    assert [r["subject_id"] for r in cx.query(name="sym.live_pipe.state.items").rows] == ["item-a"]
    assert [
        r["subject_id"]
        for r in cx.query(
            name="sym.live_pipe.state.single_item", params={"subject_id": "item-a"}
        ).rows
    ] == ["item-a"]
    assert (
        cx.query(name="sym.live_pipe.state.retired_item", params={"subject_id": "item-b"}).rows
        == []
    )

    # Verify detail="evidence" payload is dramatically smaller than detail="proof".
    ev_bytes = len(
        json.dumps(
            client.get(
                instance_id,
                request=GetRequest(
                    ref=f"ProcedureRun:{run.run_id}", detail="evidence", surface="sdk"
                ),
            ).model_dump(mode="json")
        )
    )
    proof_bytes = len(
        json.dumps(
            client.get(
                instance_id,
                request=GetRequest(ref=f"ProcedureRun:{run.run_id}", detail="proof", surface="sdk"),
            ).model_dump(mode="json")
        )
    )
    assert ev_bytes < proof_bytes
