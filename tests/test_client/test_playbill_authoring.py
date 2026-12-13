"""Client contract and transport tests for remaining non-authoring routes."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from pydantic import TypeAdapter, ValidationError

import cruxible_client
from cruxible_client import Cruxible, CruxibleClient
from cruxible_client.contracts.authoring.inputs import AuthoringInput, AuthoringInputError
from cruxible_client.contracts.errors import FormatError

COORDINATE = {
    "tag": "playbill-accepted-coordinate-v1",
    "git_oid": "1" * 64,
    "semantic_root": "sha256:" + "2" * 64,
    "generation_root": "sha256:" + "3" * 64,
    "compiler_digest": "sha256:" + "4" * 64,
}


def _client(handler: Any) -> CruxibleClient:
    client = CruxibleClient(base_url="http://cruxible")
    client._client = httpx.Client(  # type: ignore[attr-defined]
        base_url="http://cruxible", transport=httpx.MockTransport(handler)
    )
    return client


def test_authoring_input_error_preserves_published_exception_compatibility() -> None:
    error = AuthoringInputError(
        code="cruxible.authoring.input_invalid",
        field_path="$.statement.subject",
        message="subject is invalid",
        repair="choose a listed subject",
    )

    assert isinstance(error, FormatError)
    assert isinstance(error, ValueError)
    assert isinstance(hash(error), int)


def test_client_whoami_and_proposal_list_use_read_routes_and_status_query() -> None:
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        if request.url.path.endswith("/whoami"):
            return httpx.Response(
                200,
                json={
                    "tag": "playbill-whoami-v1",
                    "actor_id": "owner",
                    "credential_label": "owner",
                    "actor_id_source": "runtime_credential",
                    "authenticated": True,
                    "can_author": True,
                    "authoring_refusal": None,
                    "credential_permission_mode": "governed_write",
                    "principal_registration_status": "active",
                    "active_principal_ids": ["daemon", "owner"],
                    "coordinate": COORDINATE,
                },
            )
        return httpx.Response(
            200,
            json={
                "tag": "playbill-proposal-list-v1",
                "coordinate": COORDINATE,
                "status_filter": "open",
                "entries": [],
            },
        )

    client = _client(handler)
    identity = client.whoami("inst")
    proposals = client.list_proposals("inst", status="open")

    assert identity.actor_id_source == "runtime_credential"
    assert proposals.status_filter == "open"
    assert [item.method for item in captured] == ["GET", "GET"]
    assert dict(captured[1].url.params) == {"status": "open"}


def test_removed_brief_has_no_sdk_export_builder_or_authoring_union_arm() -> None:
    for name in (
        "BriefClaimExpectation",
        "BriefKind",
        "BriefQueryRender",
        "ClaimSlotPolicyV1",
        "prepare_playbill_brief",
    ):
        assert not hasattr(cruxible_client, name)
        assert name not in cruxible_client.__all__
    assert not hasattr(Cruxible, "brief")
    with pytest.raises(ValidationError):
        TypeAdapter(AuthoringInput).validate_python({"kind": "brief"})


def test_depublish_transport_sends_file_id_and_keeps_the_frozen_result() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/v1/inst_projection/blocks/depublish"
        assert json.loads(request.content) == {
            "file_id": "corpus.runbook",
            "block_id": "summary",
            "dry_run": True,
        }
        return httpx.Response(
            200,
            json={
                "tag": "playbill-block-depublish-result-v1",
                "source_id": "corpus.runbook",
                "block_id": "summary",
                "outcome": "would_depublish",
                "coordinate": COORDINATE,
            },
        )

    client = _client(handler)
    try:
        result = client.depublish_block(
            "inst_projection", file_id="corpus.runbook", block_id="summary", dry_run=True
        )
        assert result.source_id == "corpus.runbook"
    finally:
        client._client.close()


@pytest.mark.parametrize("kind", ["source", "state_tap", "exhaust_tap", "return", "constant"])
def test_a_graph_wire_authoring_refuses_without_transport(kind: str) -> None:
    """A graph (retired node kinds or not) is never authored: the spec is the one form."""

    from cruxible_client.authoring.examples import procedure_example
    from cruxible_client.contracts.authoring.inputs import ProcedureInput

    raw = {
        "kind": "procedure",
        "definition": {"name": "retired", "nodes": [{"kind": kind, "node_id": "retired"}]},
    }
    with pytest.raises(ValidationError) as caught:
        ProcedureInput.model_validate(raw)
    assert caught.value.errors()[0]["type"] == "procedure_authoring_form_retired"
    spec = procedure_example().spec.model_dump(mode="json", by_alias=True)
    spec["steps"][0] = {"explicit": {"kind": kind, "node_id": "retired"}}
    with pytest.raises(ValidationError, match="retired step 'explicit'"):
        ProcedureInput.model_validate(spec)
