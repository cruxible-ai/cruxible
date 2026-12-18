"""dev.law/bounded-historical-projection-builds for a run outside retention."""

from pathlib import Path

import pytest

from cruxible_client.contracts.procedures.graph import analyze_procedure
from cruxible_client.contracts.query.definitions import (
    query_definition_path,
    render_query_definition,
)
from cruxible_core.indexes.sqlite import ProjectionEvicted
from cruxible_core.runtime.retention import RetentionSettings
from cruxible_core.service.discovery.runs import _graph
from cruxible_core.service.procedures.procedure_runs import (
    ProcedureRunRequest,
    service_run_playbill_procedure,
)
from tests.core_support._knowledge_loop_support import work_item_query
from tests.test_floor.test_floor_index import accept_edit
from tests.test_indexes.test_projection_retention import _manifest_oids
from tests.test_procedures.test_procedure_run_surface import READ_TIME, _actor, _world
from tests.test_service.test_procedure_run_reads import _get


def test_run_graph_after_eviction(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    instance, _, procedure = _world(tmp_path)
    instance.retention = RetentionSettings(generations=2)
    bound = instance.accepted_coordinate()
    run = service_run_playbill_procedure(
        instance,
        name=procedure.identity.name,
        request=ProcedureRunRequest(evaluation_time=READ_TIME, input={}),
        actor_context=_actor(instance),
    )
    assert bound.git_oid in _manifest_oids(instance)
    for name in ("later_1", "later_2", "later_3"):
        accept_edit(
            instance,
            name,
            {query_definition_path(name): render_query_definition(work_item_query(name))},
        )
    instance.evict_projection_pieces()
    assert bound.git_oid not in _manifest_oids(instance)
    monkeypatch.setattr(
        instance.historical_projections,
        "bind_historical_projection",
        lambda **kwargs: pytest.fail("unexpected historical build"),
    )
    with instance.historical_read(instance.accepted_coordinate()):
        with pytest.raises(ProjectionEvicted, match="allow_historical_build=True"):
            instance.bind_accepted_projection(bound)
    with instance.historical_read(bound):
        with pytest.raises(ProjectionEvicted, match="rebuild skipped"):
            instance._bind_accepted_projection(
                bound, allow_rebuild=False, allow_historical_build=True
            )
    # The permission expires with its scope, even if a bind failed.
    with pytest.raises(ProjectionEvicted, match="allow_historical_build=True"):
        instance.bind_accepted_projection(bound)
    card = _get(instance, f"ProcedureRun:{run.run_id}").card
    assert [(n.node, n.kind) for n in card.nodes] == [("read", "read"), ("project", "project")]
    assert card.nodes_total == 2
    assert _graph(instance, procedure.identity, run.bound_coordinate) == (
        {"read": "read", "project": "project"},
        analyze_procedure(procedure.definition).edges,
        "read",
    )
    for blob in (None, b"invalid"):
        monkeypatch.setattr(instance, "blob_at", lambda oid, path, data=blob: data)
        assert _graph(instance, procedure.identity, run.bound_coordinate) == ({}, None, None)
