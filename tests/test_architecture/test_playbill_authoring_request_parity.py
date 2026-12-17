"""One canonical authoring request model serves both client and daemon."""

from __future__ import annotations

import typing
from typing import Any

import pytest
from pydantic import BaseModel

from cruxible_client.contracts.write import WriteRequest
from cruxible_client.transport.http import CruxibleClient
from cruxible_core.server.routes import playbill as server_routes


def _request_shape(model: type[BaseModel]) -> dict[str, Any]:
    schema = model.model_json_schema(ref_template="#/$defs/{model}")
    properties = schema["properties"]
    return {
        "fields": tuple(model.model_fields),
        "required": tuple(sorted(schema.get("required", ()))),
        "properties": properties,
    }


@pytest.mark.parametrize(
    ("client_model", "server_model"),
    [
        (WriteRequest, server_routes.WriteRequest),
    ],
    ids=("write",),
)
def test_client_and_server_share_each_authoring_request_model(
    client_model: type[BaseModel],
    server_model: type[BaseModel],
) -> None:
    assert server_model is client_model
    assert _request_shape(server_model) == _request_shape(client_model)


def test_live_write_route_and_transport_annotate_same_write_request() -> None:
    """Inspect actual route handler and HTTP transport annotations, not only imports."""

    route_hints = typing.get_type_hints(server_routes.write)
    transport_hints = typing.get_type_hints(CruxibleClient.write)
    assert route_hints["req"] is WriteRequest
    assert transport_hints["request"] is WriteRequest
