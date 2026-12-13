"""Query authoring examples produce valid v3 QueryDefinitions locally."""

from __future__ import annotations

from cruxible_client.authoring.examples import authoring_example
from cruxible_client.contracts.query.definitions import QueryDefinition


def test_query_coordinator_example_is_local_and_directly_creatable() -> None:
    payload = authoring_example("query-claims-by-type").model_dump(mode="json")
    assert payload["kind"] == "query_definition"
    definition = payload["query_definition"]
    assert definition["entry"]["subject_kinds"] == ["project.work_item"]
    assert definition["evaluation_policy"]["visible_verdicts"] == ["supported"]
    assert definition["evaluation_policy"]["visible_currency"] == ["current"]
    # One Query format: the Query names the ClaimTypes it reads and carries no
    # digest pins for the author to fill.
    assert definition["artifact_format"] == "cruxible-query-definition-v3"
    assert "pins" not in definition
    assert QueryDefinition.model_validate(definition).identity.name == (
        "project.work_items_by_status"
    )
