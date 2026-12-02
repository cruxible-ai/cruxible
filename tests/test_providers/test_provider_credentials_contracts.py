"""Slice 2 contract, law, build-move, carry, and compiler-rev-75 tests for provider credentials."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from cruxible_client.contracts.artifacts import ArtifactIdentity, ArtifactLifecycle, ArtifactPin
from cruxible_client.contracts.procedures.line_specs import (
    LineBudgets,
    LineSpec,
    _binding_secret_problem,
)
from cruxible_client.contracts.provider_execution import (
    ProviderSecretBindingIdentity,
    ProviderSecretReference,
    ProviderSecretResolutionPlan,
    provider_secret_binding_identity_digest,
)
from cruxible_client.contracts.provider_operations import (
    LineBinding,
    LineSecretRef,
)
from cruxible_client.contracts.provider_registration import (
    DeclaredOperation,
    DeclaredSecretSlot,
)
from cruxible_core.compiler.compiler import (
    COMPILER_REVISION_73,
    COMPILER_REVISION_74,
    CURRENT_COMPILER,
    admits_revision_74,
    admits_revision_75,
)
from cruxible_core.compiler.upgrades import upgrade_law


def _op(**overrides: object) -> DeclaredOperation:
    base: dict[str, object] = {
        "name": "legal.search",
        "description": "Search court opinions.",
        "source": {"path": "src/legal/search.py"},
        "serves": ("legal.search",),
        "in": "legal.search.request@1",
        "out": "legal.search.result@1",
        "effect": "external_read",
        "entrypoint": "legal_provider.search:Search",
    }
    base.update(overrides)
    return DeclaredOperation.model_validate(base)


def _pin(name: str = "legal.provider") -> ArtifactPin:
    return ArtifactPin(
        role="provider",
        target=ArtifactIdentity(kind="Provider", name=name),
        artifact_digest="sha256:" + "1" * 64,
    )


def test_declared_secret_slots_validation_and_pure_refusal() -> None:
    op = _op(
        secrets=(
            {"name": "api_token", "description": "Bearer token."},
            {"name": "org_header", "description": "Optional org key.", "required": False},
        )
    )
    assert op.secrets == (
        DeclaredSecretSlot(name="api_token", description="Bearer token.", required=True),
        DeclaredSecretSlot(name="org_header", description="Optional org key.", required=False),
    )
    dumped = op.model_dump(mode="json", by_alias=True)
    assert len(dumped["secrets"]) == 2

    # Empty secrets omitted so existing builds keep identical wire bytes.
    bare = _op().model_dump(mode="json", by_alias=True)
    assert "secrets" not in bare

    # Pure operations cannot declare secrets.
    with pytest.raises(ValidationError, match="pure operations may not declare secret slots"):
        _op(effect="pure", secrets=({"name": "api_token", "description": "Forbidden."},))

    # Unsorted or duplicate slots refuse.
    with pytest.raises(ValidationError, match="sorted by name and once each"):
        _op(
            secrets=(
                {"name": "z_key", "description": "Z."},
                {"name": "a_key", "description": "A."},
            )
        )
    with pytest.raises(ValidationError, match="sorted by name and once each"):
        _op(
            secrets=(
                {"name": "api_token", "description": "A."},
                {"name": "api_token", "description": "B."},
            )
        )


def test_line_secret_ref_and_line_spec_v8_v9_format_invariants() -> None:
    ref = LineSecretRef(realm="legal", name="courtlistener-prod")
    assert ref.ref == "legal/courtlistener-prod"
    assert ref.resolver_kind is None
    assert "resolver_kind" not in ref.model_dump(mode="json")

    with pytest.raises(ValidationError, match="plain nonempty names"):
        LineSecretRef(realm="bad/slash", name="ok")
    with pytest.raises(ValidationError, match="plain nonempty names"):
        LineSecretRef(realm="legal", name="..")

    binding_no_secrets = LineBinding(build=_pin(), operation="legal.search")
    assert "secrets" not in binding_no_secrets.model_dump(mode="json")

    binding_with_secrets = LineBinding(
        build=_pin(),
        operation="legal.search",
        secrets={
            "b_tok": ref,
            "a_tok": LineSecretRef(realm="legal", name="a", resolver_kind="file"),
        },
    )
    assert list(binding_with_secrets.secrets) == ["a_tok", "b_tok"]

    base_line = {
        "identity": {"kind": "Line", "name": "legal.search-line"},
        "occurrence_epoch": 1,
        "procedure": {
            "role": "procedure",
            "target": {"kind": "Procedure", "name": "legal.search-proc"},
            "artifact_digest": "sha256:" + "2" * 64,
        },
        "parameters": {},
        "max_authority": "observe",
        "budgets": LineBudgets(
            max_wall_clock_microseconds=30_000_000,
            max_provider_calls=4,
            max_capture_bytes=65536,
        ),
        "epsilon": {"$decimal": "0"},
        "lifecycle": ArtifactLifecycle(),
    }

    line_v8 = LineSpec.model_validate({**base_line, "bindings": {"fetch": binding_no_secrets}})
    assert line_v8.artifact_format == "cruxible-line-v8"

    line_v9 = LineSpec.model_validate({**base_line, "bindings": {"fetch": binding_with_secrets}})
    assert line_v9.artifact_format == "cruxible-line-v9"

    # Explicit v8 with secrets refuses; explicit v9 without secrets refuses.
    with pytest.raises(ValidationError, match="cruxible-line-v9"):
        LineSpec.model_validate(
            {
                **base_line,
                "artifact_format": "cruxible-line-v8",
                "bindings": {"fetch": binding_with_secrets},
            }
        )
    with pytest.raises(ValidationError, match="cruxible-line-v8"):
        LineSpec.model_validate(
            {
                **base_line,
                "artifact_format": "cruxible-line-v9",
                "bindings": {"fetch": binding_no_secrets},
            }
        )


def test_line_secret_binding_law_enforces_required_optional_and_undeclared() -> None:
    op = _op(
        secrets=(
            {"name": "api_token", "description": "Required token.", "required": True},
            {"name": "org_key", "description": "Optional org key.", "required": False},
        )
    )
    ref = LineSecretRef(realm="legal", name="cl")

    # Missing required slot refuses.
    missing = _binding_secret_problem(
        "search", LineBinding(build=_pin(), operation="legal.search"), op, builtin=False
    )
    assert missing is not None and missing[0] == "cruxible.line.secret_slot_unbound"

    # Binding required slot only (optional omitted) passes.
    ok_required_only = _binding_secret_problem(
        "search",
        LineBinding(build=_pin(), operation="legal.search", secrets={"api_token": ref}),
        op,
        builtin=False,
    )
    assert ok_required_only is None

    # Binding undeclared slot refuses.
    undeclared = _binding_secret_problem(
        "search",
        LineBinding(
            build=_pin(),
            operation="legal.search",
            secrets={"api_token": ref, "bogus": ref},
        ),
        op,
        builtin=False,
    )
    assert undeclared is not None and undeclared[0] == "cruxible.line.secret_slot_undeclared"

    # Builtin refuses any secret binding.
    builtin_refused = _binding_secret_problem(
        "read",
        LineBinding(build=_pin(), operation="workspace.file.read", secrets={"api_token": ref}),
        _op(name="workspace.file.read", serves=("workspace.file",)),
        builtin=True,
    )
    assert (
        builtin_refused is not None and builtin_refused[0] == "cruxible.line.secret_slot_undeclared"
    )


def test_secret_resolution_plan_slot_bindings_allow_shared_custody_ref() -> None:
    ref = ProviderSecretReference(
        realm="legal", name="cl-prod", epoch="2", purpose="api_token", resolver_kind="file"
    )
    digest = provider_secret_binding_identity_digest(
        ProviderSecretBindingIdentity(realm="legal", name="cl-prod")
    )
    plan = ProviderSecretResolutionPlan(
        references=(ref,),
        binding_identity_digests=(digest,),
        slot_bindings={"secondary_token": "legal/cl-prod", "api_token": "legal/cl-prod"},
    )
    assert list(plan.slot_bindings) == ["api_token", "secondary_token"]
    assert plan.binding_identity_digests == (digest,)

    # Unknown custody ref refuses.
    with pytest.raises(ValidationError, match="unknown secret ref"):
        ProviderSecretResolutionPlan(
            references=(ref,),
            binding_identity_digests=(digest,),
            slot_bindings={"api_token": "legal/other"},
        )

    # Empty slot_bindings omitted from wire form.
    legacy = ProviderSecretResolutionPlan(references=(ref,), binding_identity_digests=(digest,))
    assert "slot_bindings" not in legacy.model_dump(mode="json")


def test_compiler_revision_75_admits_and_upgrade_edges() -> None:
    assert not admits_revision_74(COMPILER_REVISION_73)
    assert admits_revision_74(COMPILER_REVISION_74)
    assert admits_revision_74(CURRENT_COMPILER)
    assert not admits_revision_75(COMPILER_REVISION_73)
    assert not admits_revision_75(COMPILER_REVISION_74)
    assert admits_revision_75(CURRENT_COMPILER)
    assert upgrade_law(COMPILER_REVISION_73, COMPILER_REVISION_74) is not None
    assert upgrade_law(COMPILER_REVISION_73, CURRENT_COMPILER) is not None
    assert upgrade_law(COMPILER_REVISION_74, CURRENT_COMPILER) is not None
