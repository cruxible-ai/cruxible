"""Slice 3 authoring, review-card, SDK, and direct-run input tests for provider credentials."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from cruxible_client.contracts.authoring.inputs import LineInput, lower_authoring_input
from cruxible_client.contracts.authoring.models import LineAuthoringPayload
from cruxible_client.contracts.procedures.line_specs import (
    EphemeralLineSpec,
    ephemeral_line_spec_digest,
    parse_line_spec,
)
from cruxible_client.contracts.proposal_summary import (
    ReviewDefinition,
    ReviewLineBinding,
    ReviewLineDefinition,
    ReviewProviderDefinition,
)
from cruxible_client.contracts.provider_operations import LineSecretRef
from cruxible_client.contracts.text_display import review_definition_lines
from cruxible_core.errors import RequestRefusedError
from cruxible_core.service.procedures.procedure_runs import (
    ProcedureRunRequest,
    direct_run_slot_bindings,
)
from cruxible_core.service.proposals.review_view import _line_detail, _provider_detail
from tests.support.operation_world import (
    LINE,
    PROCEDURE,
    author_line,
    author_procedure,
    operation,
    operation_build,
    slotted_spec,
    world,
)

pytestmark = pytest.mark.executor_only


def test_secret_binding_shorthand_and_structured_inputs() -> None:
    line_input = LineInput.model_validate(
        {
            "kind": "line",
            "name": "legal.search-line",
            "procedure_name": "legal.search",
            "secrets": {
                "fetch": {
                    "api_token": "legal/courtlistener-prod",
                    "org_key": {
                        "realm": "legal",
                        "name": "courtlistener-org",
                        "resolver_kind": "environment",
                    },
                }
            },
        }
    )
    assert line_input.secrets == {
        "fetch": {
            "api_token": LineSecretRef(realm="legal", name="courtlistener-prod"),
            "org_key": LineSecretRef(
                realm="legal", name="courtlistener-org", resolver_kind="environment"
            ),
        }
    }
    payload = lower_authoring_input(line_input)
    assert isinstance(payload, LineAuthoringPayload)
    assert payload.secrets == line_input.secrets

    # Secret-free payload omits the field so existing wire bytes stay unchanged.
    bare = LineAuthoringPayload(name="bare", procedure_name="legal.search")
    assert "secrets" not in bare.model_dump(mode="json")

    # Direct-run request accepts the same shorthand and structured forms.
    req = ProcedureRunRequest.model_validate(
        {
            "input": {},
            "secrets": {"fetch": {"api_token": "legal/courtlistener-prod"}},
        }
    )
    assert req.secrets["fetch"]["api_token"] == LineSecretRef(
        realm="legal", name="courtlistener-prod"
    )

    # Invalid shorthand refuses cleanly.
    with pytest.raises(ValidationError, match="secret reference shorthand"):
        LineInput.model_validate(
            {
                "kind": "line",
                "name": "bad",
                "procedure_name": "p",
                "secrets": {"fetch": {"api_token": "no-slash"}},
            }
        )


def test_line_authoring_lowering_and_review_cards(tmp_path: Path) -> None:
    secret_op = operation(
        "compute",
        effect="external_read",
        secrets=(
            {"name": "api_token", "description": "API token.", "required": True},
            {"name": "org_header", "description": "Optional org header.", "required": False},
        ),
    )
    build = operation_build(operations=(secret_op,))
    assert build.artifact_format == "cruxible-provider-v7"

    instance = world(tmp_path, build)
    author_procedure(instance, slotted_spec(effect="external_read"))

    # Missing required secret slot refuses at lowering.
    with pytest.raises(RequestRefusedError) as missing_exc:
        author_line(instance)
    assert missing_exc.value.error_code == "cruxible.line.secret_slot_unbound"

    # Undeclared secret slot refuses at lowering.
    with pytest.raises(RequestRefusedError) as undeclared_exc:
        author_line(
            instance,
            secrets={"compute": {"api_token": "legal/cl", "bogus": "legal/other"}},
        )
    assert undeclared_exc.value.error_code == "cruxible.line.secret_slot_undeclared"

    # Unknown Procedure slot in secrets refuses at lowering.
    with pytest.raises(RequestRefusedError) as unknown_slot_exc:
        author_line(
            instance,
            secrets={"no_such_slot": {"api_token": "legal/cl"}},
        )
    assert unknown_slot_exc.value.error_code == "cruxible.procedure.slot_undeclared"

    # Compiler revisions before 75 refuse secret-bearing Line lowering with upgrade repair.
    from cruxible_core.authoring.lowering import (
        AuthoringLoweringError,
        _line_provider_resolver,
        _render_line_member,
    )

    coord = instance.accepted_coordinate()
    tree = instance.immutable_tree_at(coord.git_oid)
    with pytest.raises(AuthoringLoweringError) as old_compiler_exc:
        _render_line_member(
            LineAuthoringPayload.model_validate(
                {
                    "name": LINE,
                    "procedure_name": PROCEDURE,
                    "parameters": {"value": 1},
                    "secrets": {"compute": {"api_token": "legal/courtlistener"}},
                }
            ),
            tree=tree,
            resolve_provider=_line_provider_resolver(instance, coord, tree),
            admits_v9=False,
        )
    assert (
        old_compiler_exc.value.code == "cruxible.authoring.line_secrets_requires_compiler_upgrade"
    )

    # Valid secret binding lowers to cruxible-line-v9 and accepts cleanly.
    changed = author_line(
        instance,
        secrets={
            "compute": {
                "api_token": "legal/courtlistener",
                "org_header": {
                    "realm": "legal",
                    "name": "cl-org",
                    "resolver_kind": "environment",
                },
            }
        },
    )
    line_path = f"lines/{LINE}.json"
    spec = parse_line_spec(changed[line_path], path=line_path)
    assert spec.artifact_format == "cruxible-line-v9"
    assert spec.bindings["compute"].secrets == {
        "api_token": LineSecretRef(realm="legal", name="courtlistener"),
        "org_header": LineSecretRef(realm="legal", name="cl-org", resolver_kind="environment"),
    }

    # Review cards surface logical secret refs and declared provider secret slots.
    line_detail = _line_detail(spec)
    assert isinstance(line_detail, ReviewLineDefinition)
    assert line_detail.bindings == (
        ReviewLineBinding(
            slot="compute",
            provider=f"demo-provider/{build.build_key[:12]}",
            operation="compute",
            secrets={
                "api_token": "legal/courtlistener",
                "org_header": "legal/cl-org (environment)",
            },
        ),
    )
    rendered_line = "\n".join(
        review_definition_lines(
            ReviewDefinition(kind="Line", name=LINE, action="created", detail=line_detail)
        )
    )
    assert "compute.api_token -> legal/courtlistener" in rendered_line
    assert "compute.org_header -> legal/cl-org (environment)" in rendered_line

    provider_detail = _provider_detail(build)
    assert isinstance(provider_detail, ReviewProviderDefinition)
    assert provider_detail.operations[0].secrets == ("api_token", "org_header (optional)")
    rendered_provider = "\n".join(
        review_definition_lines(
            ReviewDefinition(
                kind="Provider",
                name=build.identity.name,
                action="created",
                detail=provider_detail,
            )
        )
    )
    assert "api_token, org_header (optional)" in rendered_provider


def test_direct_run_slot_bindings_validate_and_hash_secret_refs(tmp_path: Path) -> None:
    secret_op = operation(
        "compute",
        effect="external_read",
        secrets=({"name": "api_token", "description": "API token.", "required": True},),
    )
    build = operation_build(operations=(secret_op,))
    instance = world(tmp_path, build)
    author_procedure(instance, slotted_spec(effect="external_read"))
    coord = instance.accepted_coordinate()

    with pytest.raises(RequestRefusedError) as missing:
        direct_run_slot_bindings(
            instance,
            name=PROCEDURE,
            coordinate=coord,
            requested={},
            requested_secrets={},
        )
    assert missing.value.error_code == "cruxible.line.secret_slot_unbound"

    bound_a = direct_run_slot_bindings(
        instance,
        name=PROCEDURE,
        coordinate=coord,
        requested={},
        requested_secrets={"compute": {"api_token": LineSecretRef(realm="legal", name="a")}},
    )
    bound_b = direct_run_slot_bindings(
        instance,
        name=PROCEDURE,
        coordinate=coord,
        requested={},
        requested_secrets={"compute": {"api_token": LineSecretRef(realm="legal", name="b")}},
    )
    assert bound_a["compute"].secrets == {"api_token": LineSecretRef(realm="legal", name="a")}

    # Different logical secret bindings produce distinct ephemeral spec digests.
    from cruxible_client.contracts.artifacts import ArtifactIdentity, ArtifactPin
    from cruxible_client.contracts.procedures.models import ProcedureBudget

    pin = ArtifactPin(
        role="procedure",
        target=ArtifactIdentity(kind="Procedure", name=PROCEDURE),
        artifact_digest="sha256:" + "3" * 64,
    )
    budget = ProcedureBudget.model_validate(
        {
            "wall_clock": {"microseconds": 1_000_000},
            "max_provider_calls": 1,
            "max_capture_bytes": 1024,
        }
    )
    digest_a = ephemeral_line_spec_digest(
        EphemeralLineSpec(procedure=pin, parameters={}, bindings=bound_a, budget=budget)
    )
    digest_b = ephemeral_line_spec_digest(
        EphemeralLineSpec(procedure=pin, parameters={}, bindings=bound_b, budget=budget)
    )
    assert digest_a != digest_b
