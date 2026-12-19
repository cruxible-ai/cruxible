"""Wire-error laws for the surviving host, auth, and Cruxible surface."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from cruxible_client import errors as client_errors
from cruxible_client.contracts.compact_query import QueryRequest
from cruxible_client.contracts.errors import (
    ProposalEvaluationIntegrityError,
    ProposalIntegrityError,
)
from cruxible_core.claims.claim_type_migrations import ClaimTypeMigrationIncomplete
from cruxible_core.errors import (
    AuthenticationError,
    ConfigError,
    CoreError,
    DataValidationError,
    InstanceNotFoundError,
    PermissionDeniedError,
    RuntimeCredentialNotFoundError,
)
from cruxible_core.server.errors import error_to_response
from cruxible_core.server.errors import response_to_error as compat_response_to_error


@pytest.mark.parametrize(
    ("error", "expected_status", "expected_type", "attrs"),
    [
        (
            ConfigError("bad host configuration", errors=["missing setting"]),
            400,
            client_errors.ConfigError,
            {"errors": ["missing setting"]},
        ),
        (
            DataValidationError("bad Cruxible request", errors=["invalid coordinate"]),
            400,
            client_errors.DataValidationError,
            {"errors": ["invalid coordinate"]},
        ),
        (
            AuthenticationError("invalid credential"),
            401,
            client_errors.AuthenticationError,
            {},
        ),
        (
            PermissionDeniedError(
                "cruxible_proposal_activate",
                "GOVERNED_WRITE",
                "GRAPH_WRITE",
                ceiling_mode="GOVERNED_WRITE",
            ),
            403,
            client_errors.PermissionDeniedError,
            {
                "tool_name": "cruxible_proposal_activate",
                "current_mode": "GOVERNED_WRITE",
                "required_mode": "GRAPH_WRITE",
                "ceiling_mode": "GOVERNED_WRITE",
            },
        ),
        (
            InstanceNotFoundError("inst_missing"),
            404,
            client_errors.InstanceNotFoundError,
            {"instance_id": "inst_missing"},
        ),
        (
            RuntimeCredentialNotFoundError("rcred_missing"),
            404,
            client_errors.RuntimeCredentialNotFoundError,
            {"credential_id": "rcred_missing"},
        ),
    ],
)
def test_surviving_errors_round_trip_with_status_and_context(
    error: CoreError,
    expected_status: int,
    expected_type: type[client_errors.CoreError],
    attrs: dict[str, object],
) -> None:
    status, body = error_to_response(error)
    restored = client_errors.response_to_error(status, body)

    assert status == expected_status
    assert body.error_code and body.error_code.startswith("cruxible.")
    assert getattr(restored, "error_code", None) == body.error_code
    assert type(restored) is expected_type
    for name, value in attrs.items():
        assert getattr(restored, name) == value


def test_request_validation_envelope_retains_field_errors() -> None:
    restored = client_errors.response_to_error(
        422,
        client_errors.ErrorResponse(
            error_type="RequestValidationError",
            message="Request validation failed",
            errors=["body.coordinate: Input should be a valid object"],
        ),
    )

    assert type(restored) is client_errors.DataValidationError
    assert restored.errors == ["body.coordinate: Input should be a valid object"]


def test_daemon_proposal_integrity_failure_is_never_reported_as_a_conflict() -> None:
    status, body = error_to_response(
        ProposalEvaluationIntegrityError("proposal evaluation record failed internal validation")
    )

    assert status == 500
    assert body.error_type == "ProposalEvaluationIntegrityError"


def test_general_proposal_integrity_conflicts_remain_retryable() -> None:
    status, body = error_to_response(ProposalIntegrityError("proposal evaluation raced main"))

    assert status == 409
    assert body.error_type == "ProposalIntegrityError"


@pytest.mark.parametrize(
    ("error", "expected_status"),
    [
        (ProposalIntegrityError("proposal evaluation raced main"), 409),
        (
            ProposalEvaluationIntegrityError(
                "proposal evaluation record failed internal validation"
            ),
            500,
        ),
    ],
)
def test_proposal_integrity_split_reaches_the_http_surface(
    playbill_http: tuple[TestClient, str, Path],
    monkeypatch: pytest.MonkeyPatch,
    error: ProposalIntegrityError,
    expected_status: int,
) -> None:
    client, instance_id, _private_key = playbill_http

    def fail_head(*_args: object, **_kwargs: object) -> object:
        raise error

    monkeypatch.setattr("cruxible_core.runtime.playbill_api.playbill_head", fail_head)
    response = client.get(f"/api/v1/{instance_id}/head")

    assert response.status_code == expected_status, response.text
    assert response.json()["error_type"] == type(error).__name__


def test_request_fault_with_a_domain_code_uses_it_in_the_error_envelope() -> None:
    error = ClaimTypeMigrationIncomplete(
        "cruxible.claim_type.migration_incomplete: missing dependent"
    )

    status, body = error_to_response(error)

    assert status == 400
    assert body.error_code == "cruxible.claim_type.migration_incomplete"


def test_capability_ceiling_denial_message_survives_round_trip() -> None:
    error = PermissionDeniedError(
        "cruxible_principal_change",
        "GOVERNED_WRITE",
        "ADMIN",
        ceiling_mode="GOVERNED_WRITE",
    )

    status, body = error_to_response(error)
    restored = client_errors.response_to_error(status, body)

    assert status == 403
    assert "capability ceiling is GOVERNED_WRITE" in str(restored)
    assert "cruxible_principal_change" in str(restored)


def test_credential_scoped_denial_names_the_credential_not_the_server() -> None:
    """No ceiling shortfall (``ceiling_mode=None``): a narrower credential is why.

    The message must say the credential's own tier, not claim the server (or
    daemon) is running at that mode -- the daemon's capability ceiling may be
    far higher.
    """

    error = PermissionDeniedError(
        "cruxible_proposal_activate",
        "GOVERNED_WRITE",
        "GRAPH_WRITE",
        ceiling_mode=None,
    )

    status, body = error_to_response(error)
    restored = client_errors.response_to_error(status, body)

    assert status == 403
    assert "your credential is scoped to GOVERNED_WRITE" in str(restored)
    assert "server is running in" not in str(restored)


def test_unknown_error_type_falls_back_to_core_error() -> None:
    restored = client_errors.response_to_error(
        500,
        client_errors.ErrorResponse(error_type="UnknownServerFailure", message="opaque failure"),
    )

    assert type(restored) is client_errors.CoreError
    assert str(restored) == "opaque failure"


def test_server_compat_decoder_re_exports_client_decoder() -> None:
    body = client_errors.ErrorResponse(
        error_type="AuthenticationError",
        message="invalid credential",
    )

    assert type(compat_response_to_error(401, body)) is client_errors.AuthenticationError


def test_http_next_maps_raw_source_observation_to_typed_refusal(
    playbill_http: tuple[TestClient, str, Path],
) -> None:
    client, instance_id, _private_key = playbill_http
    response = client.post(
        f"/api/v1/{instance_id}/next",
        json={
            "tag": "playbill-next-request-v2",
            "evaluation_time": "2026-08-26T16:00:00+00:00",
            "access_profile": {
                "tag": "playbill-coverage-access-profile-v1",
                "profile_id": "test-next",
                "permitted_access_classes": ["instance", "public"],
                "disclose_restricted_existence": True,
            },
            "workspace_observation": {
                "tag": "playbill-next-workspace-observation-v1",
                "source_observations": [
                    {
                        "source_id": "corpus.runbook",
                        "document_id": "runbook",
                        "observed_source_digest": "sha256:" + "1" * 64,
                    }
                ],
            },
        },
    )

    assert response.status_code == 400, response.text
    assert response.json()["error_code"] == "cruxible.next.workspace_observation_invalid"


def test_http_next_refuses_a_foreign_cursor_with_its_declared_repair(
    playbill_http: tuple[TestClient, str, Path],
) -> None:
    client, instance_id, _private_key = playbill_http
    body = {
        "tag": "playbill-next-request-v2",
        "evaluation_time": "2026-08-26T16:00:00+00:00",
        "access_profile": {
            "tag": "playbill-coverage-access-profile-v1",
            "profile_id": "test-next",
            "permitted_access_classes": ["instance", "public"],
            "disclose_restricted_existence": True,
        },
    }

    refused = client.post(f"/api/v1/{instance_id}/next", json=body | {"cursor": "e30="})
    unbounded = client.post(f"/api/v1/{instance_id}/next", json=body | {"limit": 1001})

    assert refused.status_code == 400, refused.text
    assert refused.json()["error_code"] == "cruxible.next.cursor_mismatch"
    assert refused.json()["repair"] == {"operation": "cruxible.next", "arguments": {}}
    assert unbounded.status_code == 422, unbounded.text


def test_http_activate_refuses_a_missing_proposal_id_typed(
    playbill_http: tuple[TestClient, str, Path],
) -> None:
    """A None proposal_id stringifies into the path; it must not reach the catch-all."""
    client, instance_id, _private_key = playbill_http

    response = client.post(f"/api/v1/{instance_id}/proposals/None/activate")

    assert response.status_code == 400, response.text
    assert response.json()["error_code"] == "cruxible.proposal.activation_request_invalid"


def test_a_frozen_model_failing_inside_a_service_stays_a_generic_server_error(
    playbill_http: tuple[TestClient, str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An internal invariant breach is a server fault, not the caller's mistake.

    A blanket ValidationError handler cannot tell the two apart, so it would
    report a broken internal model as a 400 and put that model's name on the
    wire. Request-shaped refusals are raised as typed CoreErrors instead, where
    the request is actually understood.
    """
    client, instance_id, _private_key = playbill_http

    def exploding_head(*_args: object, **_kwargs: object) -> object:
        QueryRequest(kind="x", limit=0)  # below the model's own floor
        raise AssertionError("unreachable")

    monkeypatch.setattr("cruxible_core.runtime.playbill_api.playbill_head", exploding_head)
    # The default TestClient re-raises server exceptions; this asserts on the
    # body the client would actually receive.
    quiet = TestClient(client.app, raise_server_exceptions=False)
    response = quiet.get(f"/api/v1/{instance_id}/head")

    assert response.status_code == 500, response.text
    body = response.json()
    assert body["error_type"] == "InternalServerError"
    assert body["message"] == "internal server error"
    # The internal model name never reaches the client.
    assert "QueryRequest" not in response.text


def test_nearest_predicates_cover_typos_and_bare_leaf_names() -> None:
    from cruxible_core.service.claims.claim_types import nearest_names

    declared = (
        "dev.roadmap_item.adoption_state",
        "dev.roadmap_item.owner",
        "dev.task.status",
    )
    assert nearest_names("dev.roadmap_item.adoption_stat", declared)[0] == (
        "dev.roadmap_item.adoption_state"
    )
    assert nearest_names("adoption_state", declared) == ("dev.roadmap_item.adoption_state",)
    assert nearest_names("zzz", declared) == ()


def test_http_next_accepts_the_callers_surface_and_tools(
    playbill_http: tuple[TestClient, str, Path],
) -> None:
    """The served door takes the caller view the MCP and SDK clients send."""

    client, instance_id, _private_key = playbill_http
    body = {
        "tag": "playbill-next-request-v2",
        "evaluation_time": "2026-08-26T16:00:00+00:00",
        "access_profile": {
            "tag": "playbill-coverage-access-profile-v1",
            "profile_id": "test-next",
            "permitted_access_classes": ["instance", "public"],
            "disclose_restricted_existence": True,
        },
    }

    for view in (
        {"caller_surface": "sdk"},
        {"caller_surface": "mcp", "caller_tools": ["cruxible_next"]},
    ):
        response = client.post(f"/api/v1/{instance_id}/next", json=body | view)
        assert response.status_code == 200, response.text
    # One request version is served; the retired v1 tag is refused, never read as v2.
    retired = client.post(
        f"/api/v1/{instance_id}/next", json=body | {"tag": "playbill-next-request-v1"}
    )
    assert retired.status_code == 422, retired.text
    unknown = client.post(f"/api/v1/{instance_id}/next", json=body | {"caller_surface": "web"})
    assert unknown.status_code == 422, unknown.text


def test_proposal_stale_and_readmit_refused_map_to_http_409_not_shadowed_by_400() -> None:
    """ProposalStale subclasses ProposalAdmissionError and must still map to HTTP 409."""
    from cruxible_client.contracts.errors import (
        ProposalAdmissionError,
        ProposalReadmitRefused,
        ProposalStale,
    )

    stale = ProposalStale(
        "prop_stale_0001",
        reason="cruxible.repin.workspace_observation_required",
        required_workspace_sources=("docs/spec.md",),
    )
    stale_status, stale_body = error_to_response(stale)
    assert stale_status == 409
    assert stale_body.error_type == "ProposalStale"
    restored = client_errors.response_to_error(stale_status, stale_body)
    assert isinstance(restored, ProposalStale)
    assert getattr(restored, "http_status", None) == 409
    assert restored.reason == "cruxible.repin.workspace_observation_required"
    assert restored.required_workspace_sources == ("docs/spec.md",)

    readmit_refused = ProposalReadmitRefused(
        "prop_stale_0002",
        reason="proposal_lowering_refused",
        detail="Recompilation failed",
        origin="authoring",
    )
    readmit_status, readmit_body = error_to_response(readmit_refused)
    assert readmit_status == 409
    assert readmit_body.error_type == "ProposalReadmitRefused"

    ordinary = ProposalAdmissionError("bad admission payload")
    ordinary_status, ordinary_body = error_to_response(ordinary)
    assert ordinary_status == 400
    assert ordinary_body.error_type == "ProposalAdmissionError"
