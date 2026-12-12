"""Tests for pluggable trusted runtime ProviderSecretResolver registration and dispatch (C4)."""

from __future__ import annotations

import contextlib
import hashlib
import importlib.metadata
import shutil
import sys
import tomllib
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Protocol

import pytest
from pydantic import ValidationError

from cruxible_client.contracts.provider_execution import (
    ProviderSecretBindingIdentity,
    ProviderSecretReference,
    ProviderSecretResolutionPlan,
    VerifiedProviderBinding,
    provider_secret_binding_identity_digest,
)
from cruxible_client.contracts.provider_operations import LineSecretRef
from cruxible_core.errors import ProviderSecretResolverDiscoveryError
from cruxible_core.providers.provider_local_runtime import (
    BoundLocalProviderV1,
    EnvironmentProviderSecretResolver,
    FileProviderSecretStore,
    LocalProviderExecutionDriver,
    ProviderSecretResolverProtocol,
    ProviderSecretResolverRegistry,
    provider_environment_secret_key,
)
from cruxible_core.providers.provider_process_leases import (
    ProviderLocalRuntimeRefused,
)
from cruxible_core.providers.provider_runtime_contract import (
    MAX_PROVIDER_SECRET_BUNDLE_BYTES,
    ProviderRuntimeBudgets,
    ProviderRuntimeRunContext,
)
from cruxible_core.runtime import secret_resolvers as secret_resolver_mod
from cruxible_core.runtime.provider_runtime import ProviderRuntimeOperator
from cruxible_core.runtime.secret_resolvers import (
    PROVIDER_SECRET_RESOLVER_ENTRY_POINT_GROUP,
    discover_provider_secret_resolvers,
    register_provider_secret_resolver,
    registered_provider_secret_resolvers,
)
from tests.support.short_temporary_root import short_temporary_directory

REPO_ROOT = Path(__file__).resolve().parents[2]


@contextlib.contextmanager
def _state_root(prefix: str) -> Iterator[Path]:
    root = short_temporary_directory(prefix)
    try:
        yield root
    finally:
        shutil.rmtree(root, ignore_errors=True)


@pytest.fixture(autouse=True)
def _isolate_secret_resolver_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(secret_resolver_mod, "_REGISTERED_SECRET_RESOLVERS", {})
    monkeypatch.setattr(secret_resolver_mod, "_DISCOVERED_SECRET_RESOLVER_SOURCES", {})
    monkeypatch.setattr(secret_resolver_mod, "_REGISTRY_GENERATION", 0)


class _TenantSecretReferenceLike(Protocol):
    """Mirrors Cloud's structural ProviderSecretReferenceLike contract."""

    @property
    def realm(self) -> str: ...

    @property
    def name(self) -> str: ...

    @property
    def epoch(self) -> str: ...

    @property
    def resolver_kind(self) -> str | None: ...


class _TenantParitySecretResolver:
    """Offline mock matching Cloud's AwsSecretsManagerProviderSecretResolver contract.

    Implements ``resolver_kind = "aws_secrets_manager"``, metadata-only
    ``active_epoch(realm, name)``, ``accepts_reference(reference)``,
    ``resolve(reference)``, and batched ``resolve_many(references)`` with
    immutable UUID-style ``VersionId`` epochs and intentionally NO ``exists()`` method.
    """

    resolver_kind: str = "aws_secrets_manager"

    def __init__(
        self,
        *,
        versions: Mapping[tuple[str, str], dict[str, str]],
        active: Mapping[tuple[str, str], str],
        fail_active_on: set[tuple[str, str]] | None = None,
        fail_resolve_message: str | None = None,
    ) -> None:
        self._versions = {k: dict(v) for k, v in versions.items()}
        self._active = dict(active)
        self._fail_active_on = set(fail_active_on or ())
        self._fail_resolve_message = fail_resolve_message
        self.active_calls: list[tuple[str, str]] = []
        self.resolve_calls: list[tuple[str, str, str, str | None]] = []
        self.resolve_many_calls: list[tuple[tuple[str, str, str, str | None], ...]] = []

    def accepts_reference(self, reference: _TenantSecretReferenceLike) -> bool:
        return reference.resolver_kind in (None, self.resolver_kind)

    def active_epoch(self, realm: str, name: str) -> str | None:
        self.active_calls.append((realm, name))
        if (realm, name) in self._fail_active_on:
            raise RuntimeError("409 pending_operation secret=SHOULD_NOT_LEAK_TOKEN_XYZ")
        return self._active.get((realm, name))

    def resolve(self, reference: _TenantSecretReferenceLike) -> str:
        if not self.accepts_reference(reference):
            raise ValueError(f"unsupported resolver_kind {reference.resolver_kind!r}")
        self.resolve_calls.append(
            (reference.realm, reference.name, reference.epoch, reference.resolver_kind)
        )
        if self._fail_resolve_message is not None:
            raise RuntimeError(self._fail_resolve_message)
        by_epoch = self._versions.get((reference.realm, reference.name), {})
        if reference.epoch not in by_epoch:
            raise KeyError(f"missing version {reference.epoch}")
        return by_epoch[reference.epoch]

    def resolve_many(
        self,
        references: Sequence[_TenantSecretReferenceLike],
    ) -> dict[str, str]:
        self.resolve_many_calls.append(
            tuple((r.realm, r.name, r.epoch, r.resolver_kind) for r in references)
        )
        if self._fail_resolve_message is not None:
            raise RuntimeError(self._fail_resolve_message)
        out: dict[str, str] = {}
        for ref in references:
            if not self.accepts_reference(ref):
                raise ValueError(f"unsupported resolver_kind {ref.resolver_kind!r}")
            by_epoch = self._versions.get((ref.realm, ref.name), {})
            if ref.epoch not in by_epoch:
                raise KeyError(f"missing version {ref.epoch}")
            out[f"{ref.realm}/{ref.name}"] = by_epoch[ref.epoch]
        return out


class _MinimalSingleResolveOnly:
    """Custom resolver with only resolver_kind, active_epoch, and resolve (no resolve_many)."""

    resolver_kind: str = "custom.vault"

    def __init__(self, values: Mapping[tuple[str, str, str], str]) -> None:
        self._values = dict(values)

    def active_epoch(self, realm: str, name: str) -> str | None:
        epochs = [e for (r, n, e) in self._values if (r, n) == (realm, name)]
        return max(epochs) if epochs else None

    def resolve(self, reference: ProviderSecretReference) -> str:
        return self._values[(reference.realm, reference.name, reference.epoch)]


def _fake_entry_point(
    name: str,
    value: str,
    loaded: object,
    *,
    dist_name: str = "example-tenant-secrets",
    raise_on_load: Exception | None = None,
) -> Any:
    class _FakeEP:
        def __init__(self) -> None:
            self.name = name
            self.value = value
            self.dist = SimpleNamespace(name=dist_name)

        def load(self) -> object:
            if raise_on_load is not None:
                raise raise_on_load
            return loaded

    return _FakeEP()


def test_secret_reference_and_line_secret_ref_widening_and_wire_parity() -> None:
    # Existing file and environment wire bytes remain unchanged.
    file_ref = ProviderSecretReference(
        realm="legal", name="cl", epoch="2", purpose="api_token", resolver_kind="file"
    )
    assert file_ref.model_dump(mode="json") == {
        "tag": "playbill-provider-secret-reference-v1",
        "realm": "legal",
        "name": "cl",
        "epoch": "2",
        "purpose": "api_token",
        "resolver_kind": "file",
    }

    # Custom canonical resolver_kind and portable resolver_kind=None are accepted.
    aws_ref = ProviderSecretReference(
        realm="prod",
        name="github_token",
        epoch="a1b2c3d4-0001-4000-8000-000000000001",
        resolver_kind="aws_secrets_manager",
    )
    assert aws_ref.resolver_kind == "aws_secrets_manager"
    assert aws_ref.epoch == "a1b2c3d4-0001-4000-8000-000000000001"

    portable_ref = ProviderSecretReference(
        realm="prod",
        name="github_token",
        epoch="a1b2c3d4-0001-4000-8000-000000000001",
    )
    assert portable_ref.resolver_kind is None
    assert "resolver_kind" not in portable_ref.model_dump(mode="json")

    # LineSecretRef accepts portable None, built-in, and custom canonical kinds.
    assert LineSecretRef(realm="prod", name="tok").resolver_kind is None
    assert (
        LineSecretRef(realm="prod", name="tok", resolver_kind="aws_secrets_manager").resolver_kind
        == "aws_secrets_manager"
    )
    assert (
        LineSecretRef(realm="prod", name="tok", resolver_kind="custom.vault-v2").resolver_kind
        == "custom.vault-v2"
    )

    # Non-canonical resolver_kind values fail validation on both models.
    for bad_kind in ("", "AWS", "bad/kind", "../escape", "has space", "a" * 65, "1numeric"):
        with pytest.raises(ValidationError):
            ProviderSecretReference(realm="prod", name="tok", epoch="1", resolver_kind=bad_kind)
        with pytest.raises(ValidationError):
            LineSecretRef(realm="prod", name="tok", resolver_kind=bad_kind)


def test_trusted_registration_and_fail_closed_entry_point_discovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resolver = _TenantParitySecretResolver(versions={}, active={})
    assert register_provider_secret_resolver(resolver) == "aws_secrets_manager"
    # Re-registering the exact same instance is idempotent.
    assert register_provider_secret_resolver(resolver) == "aws_secrets_manager"
    assert registered_provider_secret_resolvers() == {"aws_secrets_manager": resolver}

    # Distinct resolver colliding on the same kind refuses.
    other = _TenantParitySecretResolver(versions={}, active={})
    with pytest.raises(ValueError, match="already registered"):
        register_provider_secret_resolver(other)

    # Built-in kinds cannot be shadowed or replaced.
    for reserved in ("file", "environment"):
        fake_builtin = SimpleNamespace(
            resolver_kind=reserved,
            active_epoch=lambda r, n: "1",
            resolve=lambda ref: "x",
        )
        with pytest.raises(ValueError, match="reserved"):
            register_provider_secret_resolver(fake_builtin)  # type: ignore[arg-type]

    # Missing required methods refuse.
    with pytest.raises(TypeError, match="active_epoch"):
        register_provider_secret_resolver(
            SimpleNamespace(resolver_kind="custom_no_epoch", resolve=lambda ref: "x")  # type: ignore[arg-type]
        )
    with pytest.raises(TypeError, match="resolve"):
        register_provider_secret_resolver(
            SimpleNamespace(resolver_kind="custom_no_resolve", active_epoch=lambda r, n: "1")  # type: ignore[arg-type]
        )

    # Entry-point discovery: supports factory callable, class, and instance.
    monkeypatch.setattr(secret_resolver_mod, "_REGISTERED_SECRET_RESOLVERS", {})
    factory_resolver = _TenantParitySecretResolver(versions={}, active={})

    class _ClassResolver:
        resolver_kind = "custom.class_resolver"

        def active_epoch(self, realm: str, name: str) -> str | None:
            return None

        def resolve(self, reference: ProviderSecretReference) -> str:
            return ""

    instance_resolver = _MinimalSingleResolveOnly({})
    eps = [
        _fake_entry_point("a_factory", "pkg:make_aws", lambda: factory_resolver),
        _fake_entry_point("b_class", "pkg:ClassResolver", _ClassResolver),
        _fake_entry_point("c_instance", "pkg:INSTANCE", instance_resolver),
    ]
    monkeypatch.setattr(secret_resolver_mod, "entry_points", lambda *, group: eps)
    discovered = discover_provider_secret_resolvers()
    assert discovered == ("aws_secrets_manager", "custom.class_resolver", "custom.vault")
    assert set(registered_provider_secret_resolvers()) == set(discovered)

    # All-or-nothing fail-closed discovery: second entry point fails -> first is NOT committed,
    # and secret material inside a foreign factory exception is NOT leaked into the error text.
    monkeypatch.setattr(secret_resolver_mod, "_REGISTERED_SECRET_RESOLVERS", {})
    secret_sentinel = "SECRET_CRE_TOKEN_NEVER_LOG_ME_999"

    def _leaky_factory() -> object:
        raise RuntimeError(f"auth failed with token={secret_sentinel}")

    failing_eps = [
        _fake_entry_point("a_good", "pkg:good", lambda: factory_resolver),
        _fake_entry_point("b_bad", "pkg:bad", _leaky_factory, dist_name="broken-resolver-pkg"),
    ]
    monkeypatch.setattr(secret_resolver_mod, "entry_points", lambda *, group: failing_eps)
    with pytest.raises(ProviderSecretResolverDiscoveryError) as exc:
        discover_provider_secret_resolvers()
    assert exc.value.error_code == "provider_secret_resolver_discovery_failed"
    assert exc.value.distribution == "broken-resolver-pkg"
    assert "RuntimeError" in str(exc.value)
    assert secret_sentinel not in str(exc.value)
    # All-or-nothing: a_good was NOT committed.
    assert registered_provider_secret_resolvers() == {}

    # Reserved kind in entry point fails closed and commits nothing.
    reserved_eps = [
        _fake_entry_point("a_good", "pkg:good", lambda: factory_resolver),
        _fake_entry_point(
            "b_shadow",
            "pkg:shadow",
            SimpleNamespace(
                resolver_kind="file",
                active_epoch=lambda r, n: "1",
                resolve=lambda ref: "x",
            ),
        ),
    ]
    monkeypatch.setattr(secret_resolver_mod, "entry_points", lambda *, group: reserved_eps)
    with pytest.raises(ProviderSecretResolverDiscoveryError, match="reserved"):
        discover_provider_secret_resolvers()
    assert registered_provider_secret_resolvers() == {}

    # Duplicate kind within discovery group fails closed and commits nothing.
    dup_eps = [
        _fake_entry_point(
            "a_one", "pkg:one", lambda: _TenantParitySecretResolver(versions={}, active={})
        ),
        _fake_entry_point(
            "b_two", "pkg:two", lambda: _TenantParitySecretResolver(versions={}, active={})
        ),
    ]
    monkeypatch.setattr(secret_resolver_mod, "entry_points", lambda *, group: dup_eps)
    with pytest.raises(ProviderSecretResolverDiscoveryError, match="already registered"):
        discover_provider_secret_resolvers()
    assert registered_provider_secret_resolvers() == {}

    # Verify entry-point group constant matches documented public group name.
    assert PROVIDER_SECRET_RESOLVER_ENTRY_POINT_GROUP == "cruxible.provider_secret_resolvers"
    assert importlib.metadata.entry_points is not None


def test_portable_dispatch_epoch_preservation_batch_resolve_and_fail_closed(
    tmp_path: Path,
) -> None:
    v1 = "a1b2c3d4-0001-4000-8000-000000000001"
    v2 = "a1b2c3d4-0002-4000-8000-000000000002"
    v_hook = "b2c3d4e5-0001-4000-8000-000000000001"
    tenant = _TenantParitySecretResolver(
        versions={
            ("prod", "github_token"): {v1: "ghp_secret_v1", v2: "ghp_secret_v2"},
            ("prod", "webhook_key"): {v_hook: "whsec_secret_v1"},
        },
        active={
            ("prod", "github_token"): v1,
            ("prod", "webhook_key"): v_hook,
        },
        fail_active_on={("prod", "pending_secret")},
    )
    store = FileProviderSecretStore(tmp_path / "secrets")
    store.put(
        ProviderSecretReference(realm="prod", name="github_token", epoch="9", resolver_kind="file"),
        "local-file-token",
    )
    store.put(
        ProviderSecretReference(realm="local", name="only_file", epoch="3", resolver_kind="file"),
        "local-only-file-secret",
    )
    env_only_ref = ProviderSecretReference(
        realm="local", name="only_env", epoch="7", resolver_kind="environment"
    )
    env = EnvironmentProviderSecretResolver(
        {provider_environment_secret_key(env_only_ref): "local-only-env-secret"}
    )

    registry = ProviderSecretResolverRegistry((tenant, env, store))

    # 1. Portable resolver_kind=None prioritizes registered pluggable resolver over file/env,
    #    while still falling back cleanly to file -> environment for local-only secrets.
    plan = registry.build_plan(
        {
            "api_token": LineSecretRef(realm="prod", name="github_token"),
            "webhook_secret": LineSecretRef(realm="prod", name="webhook_key"),
            "local_file": LineSecretRef(realm="local", name="only_file"),
            "local_env": LineSecretRef(realm="local", name="only_env"),
        }
    )
    by_ref = {r.ref: (r.resolver_kind, r.epoch) for r in plan.references}
    assert by_ref == {
        "prod/github_token": ("aws_secrets_manager", v1),
        "prod/webhook_key": ("aws_secrets_manager", v_hook),
        "local/only_file": ("file", "3"),
        "local/only_env": ("environment", "7"),
    }
    # Admission never resolved plaintext bytes.
    assert tenant.resolve_calls == []
    assert tenant.resolve_many_calls == []

    # 2. Simulate rotation to v2 before execution: admitted plan still resolves v1!
    tenant._active[("prod", "github_token")] = v2
    resolved = registry.resolve(plan)
    assert resolved == {
        "prod/github_token": "ghp_secret_v1",
        "prod/webhook_key": "whsec_secret_v1",
        "local/only_file": "local-only-file-secret",
        "local/only_env": "local-only-env-secret",
    }
    # Batched resolve_many was used ONCE for both tenant secrets!
    assert len(tenant.resolve_many_calls) == 1
    assert set(tenant.resolve_many_calls[0]) == {
        ("prod", "github_token", v1, "aws_secrets_manager"),
        ("prod", "webhook_key", v_hook, "aws_secrets_manager"),
    }

    # New admission binds rotated v2 epoch.
    plan_v2 = registry.build_plan({"api_token": LineSecretRef(realm="prod", name="github_token")})
    assert plan_v2.references[0].epoch == v2
    assert registry.resolve(plan_v2) == {"prod/github_token": "ghp_secret_v2"}

    # 3. Direct portable ProviderSecretReference(resolver_kind=None) inside a plan resolves cleanly.
    portable_ref = ProviderSecretReference(
        realm="prod", name="github_token", epoch=v1, purpose="api_token", resolver_kind=None
    )
    portable_plan = ProviderSecretResolutionPlan(
        references=(portable_ref,),
        binding_identity_digests=(
            provider_secret_binding_identity_digest(
                ProviderSecretBindingIdentity(realm="prod", name="github_token")
            ),
        ),
        slot_bindings={"api_token": "prod/github_token"},
    )
    registry.validate_plan(portable_plan, check_availability=True)
    assert registry.resolve(portable_plan) == {"prod/github_token": "ghp_secret_v1"}

    # 4. Explicit resolver_kind="file" still selects file even when pluggable resolver exists.
    explicit_file_plan = registry.build_plan(
        {"api_token": LineSecretRef(realm="prod", name="github_token", resolver_kind="file")}
    )
    assert explicit_file_plan.references[0].resolver_kind == "file"
    assert registry.resolve(explicit_file_plan) == {"prod/github_token": "local-file-token"}

    # 5. Unregistered custom resolver_kind fails closed with secret_resolver_not_installed.
    with pytest.raises(ProviderLocalRuntimeRefused) as missing_resolver:
        registry.build_plan(
            {"api_token": LineSecretRef(realm="prod", name="github_token", resolver_kind="no_such")}
        )
    assert missing_resolver.value.code == "secret_resolver_not_installed"

    # 6. Fail-closed on active_epoch exception (e.g. 409 pending_operation):
    #    must NOT fall back to file/env and must NOT leak foreign exception text!
    store.put(
        ProviderSecretReference(
            realm="prod", name="pending_secret", epoch="1", resolver_kind="file"
        ),
        "fallback-must-not-be-used",
    )
    with pytest.raises(ProviderLocalRuntimeRefused) as state_err:
        registry.build_plan({"api_token": LineSecretRef(realm="prod", name="pending_secret")})
    assert state_err.value.code == "secret_epoch_unavailable"
    assert "SHOULD_NOT_LEAK_TOKEN_XYZ" not in str(state_err.value)
    assert "RuntimeError" in str(state_err.value)

    # 7. Fail-closed on resolve exception without leaking secrets in refusal message.
    leaking_tenant = _TenantParitySecretResolver(
        versions={("prod", "tok"): {v1: "val"}},
        active={("prod", "tok"): v1},
        fail_resolve_message="boom secret_material=SUPER_SECRET_LEAK_42",
    )
    leak_reg = ProviderSecretResolverRegistry((leaking_tenant,))
    leak_plan = leak_reg.build_plan({"api_token": LineSecretRef(realm="prod", name="tok")})
    with pytest.raises(ProviderLocalRuntimeRefused) as res_err:
        leak_reg.resolve(leak_plan)
    assert res_err.value.code == "secret_epoch_unavailable"
    assert "SUPER_SECRET_LEAK_42" not in str(res_err.value)

    # 8. Single-resolve-only pluggable resolver (without resolve_many) also works cleanly.
    vault = _MinimalSingleResolveOnly({("ops", "api", "v9"): "vault-secret-value"})
    vault_reg = ProviderSecretResolverRegistry((vault,))
    vault_plan = vault_reg.build_plan({"tok": LineSecretRef(realm="ops", name="api")})
    assert vault_plan.references[0].resolver_kind == "custom.vault"
    assert vault_reg.resolve(vault_plan) == {"ops/api": "vault-secret-value"}


def test_operator_and_driver_deliver_pluggable_secrets_over_anonymous_fd_with_no_leaks(
    tmp_path: Path,
) -> None:
    secret_value = "aws-sm-prod-secret-token-never-in-env-or-logs-7711"
    v_id = "f0e1d2c3-0001-4000-8000-000000000099"
    tenant = _TenantParitySecretResolver(
        versions={("prod", "github_token"): {v_id: secret_value}},
        active={("prod", "github_token"): v_id},
    )
    register_provider_secret_resolver(tenant)

    pkg_dir = tmp_path / "pkg"
    pkg_dir.mkdir()
    (pkg_dir / "slot_probe.py").write_text(
        """
import hashlib
import os
from cruxible_provider_runtime import (
    ProviderResult,
    ProviderRunContext,
)

class ProbeProvider:
    operations = ("probe.check",)

    def __call__(self, context: ProviderRunContext) -> ProviderResult:
        if context.input.get("leak"):
            return ProviderResult.ok({"leaked": context.secrets["api_token"]})
        secret_val = context.secrets["api_token"]
        in_env = any(secret_val in v for v in os.environ.values())
        return ProviderResult.ok({
            "keys": sorted(context.secrets),
            "digest": hashlib.sha256(secret_val.encode("utf-8")).hexdigest(),
            "in_env": in_env,
        })
""".lstrip(),
        encoding="utf-8",
    )
    wrapper = tmp_path / "py_wrapper.sh"
    wrapper.write_text(
        f'#!/bin/sh\nPYTHONPATH={str(pkg_dir)!r} exec {sys.executable!r} "$@"\n',
        encoding="utf-8",
    )
    wrapper.chmod(0o755)

    with _state_root("c4-fd-") as state_root:
        operator = ProviderRuntimeOperator(state_root)
        # Operator automatically sees process-registered pluggable resolver.
        plan = operator.admit_secret_plan(
            {"api_token": LineSecretRef(realm="prod", name="github_token")}
        )
        assert plan.references[0].resolver_kind == "aws_secrets_manager"
        assert plan.references[0].epoch == v_id
        operator.validate_secret_plan(plan)

        verified = VerifiedProviderBinding(
            provider_artifact_digest="sha256:" + "1" * 64,
            operation="probe.check",
            operation_signature_digest="sha256:" + "2" * 64,
            implementation_digest="sha256:" + "3" * 64,
            deployment_digest="sha256:" + "4" * 64,
            materialization_digest="sha256:" + "5" * 64,
            environment_manifest_digest="sha256:" + "6" * 64,
            entrypoint="slot_probe:ProbeProvider",
            declared_endpoints=(),
        )
        bound = BoundLocalProviderV1(binding=verified, interpreter_path=wrapper)
        assert operator.process_leases is not None
        driver = LocalProviderExecutionDriver()

        context = ProviderRuntimeRunContext(
            protocol_version="2.0",
            run_id="run-c4-fd-ok",
            operation=verified.operation,
            operation_signature_digest=verified.operation_signature_digest,
            build_digest=verified.provider_artifact_digest,
            entrypoint=verified.entrypoint,
            implementation_digest=verified.implementation_digest,
            input={"leak": False},
            coordinates={"accepted_generation": 1},
            budgets=ProviderRuntimeBudgets(
                wall_clock_seconds=15.0,
                output_bytes=65536,
            ),
        )
        outcome = driver.invoke(
            bound,
            context,
            secret_plan=plan,
            secret_resolvers=operator.secret_resolvers,
            invocation_id="inv-c4-fd-ok",
            process_leases=operator.process_leases,
        )
        assert outcome.envelope.status == "ok", outcome.envelope
        assert outcome.envelope.output == {
            "keys": ["api_token"],
            "digest": hashlib.sha256(secret_value.encode("utf-8")).hexdigest(),
            "in_env": False,
        }
        assert secret_value not in str(outcome.envelope.model_dump(mode="json"))

        # Leak guard redacts secret values echoed by the child provider.
        leak_context = context.model_copy(
            update={"run_id": "run-c4-fd-leak", "input": {"leak": True}}
        )
        leak_outcome = driver.invoke(
            bound,
            leak_context,
            secret_plan=plan,
            secret_resolvers=operator.secret_resolvers,
            invocation_id="inv-c4-fd-leak",
            process_leases=operator.process_leases,
        )
        assert secret_value not in str(leak_outcome.envelope.model_dump(mode="json"))
        assert leak_outcome.envelope.output == {"leaked": "[redacted]"}

        # Aggregate secret bundle cap (MAX_PROVIDER_SECRET_BUNDLE_BYTES) is enforced!
        oversized = _TenantParitySecretResolver(
            versions={("prod", "huge"): {v_id: "x" * (MAX_PROVIDER_SECRET_BUNDLE_BYTES + 1)}},
            active={("prod", "huge"): v_id},
        )
        huge_reg = ProviderSecretResolverRegistry((oversized,))
        huge_plan = huge_reg.build_plan({"api_token": LineSecretRef(realm="prod", name="huge")})
        with pytest.raises(ProviderLocalRuntimeRefused) as size_exc:
            huge_reg.resolve(huge_plan)
        assert size_exc.value.code == "secret_bundle_too_large"


def test_tenant_parity_resolver_satisfies_core_protocol_and_no_aws_dependency_in_core() -> None:
    # Structural assignability check against Core's ProviderSecretResolverProtocol.
    def _accept(resolver: ProviderSecretResolverProtocol) -> str:
        return resolver.resolver_kind

    tenant = _TenantParitySecretResolver(versions={}, active={})
    assert _accept(tenant) == "aws_secrets_manager"

    # Zero AWS SDK dependency in Core or client pyproject.toml.
    for pyproject_path in (
        REPO_ROOT / "pyproject.toml",
        REPO_ROOT / "packages" / "cruxible-client" / "pyproject.toml",
    ):
        parsed = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
        deps = list(parsed.get("project", {}).get("dependencies", ()))
        for extra_deps in parsed.get("project", {}).get("optional-dependencies", {}).values():
            deps.extend(extra_deps)
        for dep in deps:
            lower = dep.lower()
            assert "boto" not in lower, (pyproject_path, dep)
            assert "aws" not in lower, (pyproject_path, dep)

    # Zero aws_secrets_manager or boto3 references in Core / client production source.
    for src_root in (
        REPO_ROOT / "src" / "cruxible_core",
        REPO_ROOT / "packages" / "cruxible-client" / "src" / "cruxible_client",
    ):
        for py_file in src_root.rglob("*.py"):
            text = py_file.read_text(encoding="utf-8")
            assert "aws_secrets_manager" not in text, py_file
            assert "boto3" not in text, py_file
            assert "botocore" not in text, py_file
            assert "cruxible_control_plane" not in text, py_file


def test_create_app_discovers_provider_secret_resolvers_and_logs_kinds_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import cruxible_core.server.app as app_mod

    secret_token = "SECRET_NEVER_LOGGED_ON_STARTUP_888"
    resolver = _TenantParitySecretResolver(
        versions={("prod", "k"): {"v1": secret_token}},
        active={("prod", "k"): "v1"},
    )
    eps = [_fake_entry_point("tenant", "pkg:tenant", lambda: resolver)]
    monkeypatch.setattr(secret_resolver_mod, "entry_points", lambda *, group: eps)

    logged: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(app_mod._log, "info", lambda event, **kw: logged.append((event, kw)))
    monkeypatch.setattr(app_mod, "get_registry", lambda: None)
    monkeypatch.setattr(app_mod, "discover_isolated_executors", lambda: ())
    fake_manager = SimpleNamespace(
        recover_provider_runtime=lambda: None,
        recover_in_process_provider_invocations=lambda: None,
        recover_proposal_egress=lambda: None,
        resume_pending_kits=lambda: None,
        compact_ledgers_at_start=lambda: None,
        consumer_runner=SimpleNamespace(start=lambda: None, close=lambda: None, wake=lambda: None),
        flush_replay_checkpoints=lambda: None,
    )
    monkeypatch.setattr(app_mod, "get_playbill_manager", lambda: fake_manager)

    app_mod.create_app()
    assert (
        "provider_secret_resolvers_registered",
        {"resolver_kinds": ["aws_secrets_manager"]},
    ) in logged
    assert secret_token not in repr(logged)
    assert "aws_secrets_manager" in registered_provider_secret_resolvers()


def test_discover_provider_secret_resolvers_repeatable_for_same_entry_point_and_refuses_collisions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import cruxible_core.server.app as app_mod

    calls = 0

    def _fresh_factory() -> _TenantParitySecretResolver:
        nonlocal calls
        calls += 1
        return _TenantParitySecretResolver(versions={}, active={})

    class _FreshClassResolver:
        resolver_kind = "custom.fresh_class"
        instances = 0

        def __init__(self) -> None:
            _FreshClassResolver.instances += 1

        def active_epoch(self, realm: str, name: str) -> str | None:
            return None

        def resolve(self, reference: ProviderSecretReference) -> str:
            return ""

    eps = [
        _fake_entry_point("a_factory", "pkg:make_aws", _fresh_factory, dist_name="cloud-secrets"),
        _fake_entry_point("b_class", "pkg:FreshClass", _FreshClassResolver, dist_name="cloud-sec"),
    ]
    monkeypatch.setattr(secret_resolver_mod, "entry_points", lambda *, group: eps)

    first = discover_provider_secret_resolvers()
    assert first == ("aws_secrets_manager", "custom.fresh_class")
    first_registered = dict(registered_provider_secret_resolvers())
    first_gen = secret_resolver_mod.provider_secret_resolver_registry_generation()
    assert calls == 1
    assert _FreshClassResolver.instances == 1

    # Repeating discovery with the exact same entry points reuses the active instances
    # without re-invoking factories or colliding on fresh instances.
    second = discover_provider_secret_resolvers()
    assert second == ("aws_secrets_manager", "custom.fresh_class")
    assert registered_provider_secret_resolvers() == first_registered
    assert secret_resolver_mod.provider_secret_resolver_registry_generation() == first_gen
    assert calls == 1
    assert _FreshClassResolver.instances == 1

    # Repeated create_app() in the same process also succeeds cleanly.
    monkeypatch.setattr(app_mod, "get_registry", lambda: None)
    monkeypatch.setattr(app_mod, "discover_isolated_executors", lambda: ())
    fake_manager = SimpleNamespace(
        recover_provider_runtime=lambda: None,
        recover_in_process_provider_invocations=lambda: None,
        recover_proposal_egress=lambda: None,
        resume_pending_kits=lambda: None,
        compact_ledgers_at_start=lambda: None,
        consumer_runner=SimpleNamespace(start=lambda: None, close=lambda: None, wake=lambda: None),
        flush_replay_checkpoints=lambda: None,
    )
    monkeypatch.setattr(app_mod, "get_playbill_manager", lambda: fake_manager)
    app_mod.create_app()
    app_mod.create_app()
    assert calls == 1

    # A distinct entry point (different distribution, name, or value) advertising the
    # same resolver_kind MUST still refuse as a real collision.
    for colliding_ep in (
        _fake_entry_point("a_factory", "pkg:make_aws", _fresh_factory, dist_name="other-dist"),
        _fake_entry_point("other_name", "pkg:make_aws", _fresh_factory, dist_name="cloud-secrets"),
        _fake_entry_point("a_factory", "pkg:other_fn", _fresh_factory, dist_name="cloud-secrets"),
    ):
        monkeypatch.setattr(secret_resolver_mod, "entry_points", lambda *, group: [colliding_ep])
        with pytest.raises(ProviderSecretResolverDiscoveryError, match="already registered"):
            discover_provider_secret_resolvers()

    # Two identical entry points in the same discovery pass refuse as a collision.
    dup_same_ep = [
        _fake_entry_point("a_factory", "pkg:make_aws", _fresh_factory, dist_name="cloud-secrets"),
        _fake_entry_point("a_factory", "pkg:make_aws", _fresh_factory, dist_name="cloud-secrets"),
    ]
    monkeypatch.setattr(secret_resolver_mod, "entry_points", lambda *, group: dup_same_ep)
    with pytest.raises(ProviderSecretResolverDiscoveryError, match="already registered"):
        discover_provider_secret_resolvers()

    # Resetting only _REGISTERED_SECRET_RESOLVERS invalidates stale source tracking cleanly.
    before_reset = calls
    monkeypatch.setattr(secret_resolver_mod, "_REGISTERED_SECRET_RESOLVERS", {})
    monkeypatch.setattr(secret_resolver_mod, "entry_points", lambda *, group: [eps[0]])
    assert discover_provider_secret_resolvers() == ("aws_secrets_manager",)
    assert calls == before_reset + 1

    # Collision against a manually registered resolver still refuses fail-closed.
    monkeypatch.setattr(secret_resolver_mod, "_REGISTERED_SECRET_RESOLVERS", {})
    manual = _TenantParitySecretResolver(versions={}, active={})
    register_provider_secret_resolver(manual)
    monkeypatch.setattr(secret_resolver_mod, "entry_points", lambda *, group: [eps[0]])
    with pytest.raises(ProviderSecretResolverDiscoveryError, match="already registered"):
        discover_provider_secret_resolvers()


def test_secret_resolver_accepts_and_exists_exceptions_fail_closed_without_leaking_text() -> None:
    secret_text = "SENSITIVE_TOKEN_NEVER_LEAK_777"

    class _ThrowingAcceptsResolver:
        resolver_kind = "custom.throws_accepts"

        def active_epoch(self, realm: str, name: str) -> str | None:
            return "v1"

        def accepts_reference(self, reference: ProviderSecretReference) -> bool:
            raise RuntimeError(f"accepts exploded secret={secret_text}")

        def resolve(self, reference: ProviderSecretReference) -> str:
            return "never"

    class _ThrowingExistsResolver:
        resolver_kind = "custom.throws_exists"

        def active_epoch(self, realm: str, name: str) -> str | None:
            return "v1"

        def exists(self, reference: ProviderSecretReference) -> bool:
            raise RuntimeError(f"exists exploded secret={secret_text}")

        def resolve(self, reference: ProviderSecretReference) -> str:
            return "never"

    ref_accepts = ProviderSecretReference(
        realm="prod", name="tok", epoch="v1", resolver_kind="custom.throws_accepts"
    )
    plan_accepts = ProviderSecretResolutionPlan(
        references=(ref_accepts,),
        binding_identity_digests=(
            provider_secret_binding_identity_digest(
                ProviderSecretBindingIdentity(realm="prod", name="tok")
            ),
        ),
        slot_bindings={"api_token": "prod/tok"},
    )
    reg_accepts = ProviderSecretResolverRegistry((_ThrowingAcceptsResolver(),))
    with pytest.raises(ProviderLocalRuntimeRefused) as err_accepts:
        reg_accepts.validate_plan(plan_accepts, check_availability=True)
    assert err_accepts.value.code == "secret_epoch_unavailable"
    assert secret_text not in str(err_accepts.value)

    ref_exists = ProviderSecretReference(
        realm="prod", name="tok", epoch="v1", resolver_kind="custom.throws_exists"
    )
    plan_exists = ProviderSecretResolutionPlan(
        references=(ref_exists,),
        binding_identity_digests=(
            provider_secret_binding_identity_digest(
                ProviderSecretBindingIdentity(realm="prod", name="tok")
            ),
        ),
        slot_bindings={"api_token": "prod/tok"},
    )
    reg_exists = ProviderSecretResolverRegistry((_ThrowingExistsResolver(),))
    with pytest.raises(ProviderLocalRuntimeRefused) as err_exists:
        reg_exists.validate_plan(plan_exists, check_availability=True)
    assert err_exists.value.code == "secret_epoch_unavailable"
    assert secret_text not in str(err_exists.value)


def test_secret_resolver_traceback_and_pluggable_typed_refusal_redaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import traceback

    from cruxible_core.service.procedures.procedure_runs import _provider_admission_terminal

    # 1. Discovery failure suppresses foreign exception chain in formatted tracebacks
    #    and never interpolates invalid resolver_kind or property exception text.
    secret_tb = "SECRET_TRACEBACK_LEAK_42"
    secret_kind = "SECRET_INVALID_KIND_42"
    secret_prop = "SECRET_PROPERTY_LEAK_42"

    def _boom_factory() -> object:
        raise RuntimeError(f"backend auth failed token={secret_tb}")

    class _BadKindProp:
        @property
        def resolver_kind(self) -> str:
            raise ValueError(f"config read failed secret={secret_prop}")

        def active_epoch(self, realm: str, name: str) -> str | None:
            return None

        def resolve(self, reference: ProviderSecretReference) -> str:
            return ""

    for ep, needle in (
        (_fake_entry_point("a", "pkg:boom", _boom_factory), secret_tb),
        (
            _fake_entry_point(
                "b",
                "pkg:badkind",
                SimpleNamespace(
                    resolver_kind=secret_kind,
                    active_epoch=lambda r, n: "1",
                    resolve=lambda ref: "x",
                ),
            ),
            secret_kind,
        ),
        (_fake_entry_point("c", "pkg:badprop", _BadKindProp), secret_prop),
    ):
        monkeypatch.setattr(secret_resolver_mod, "entry_points", lambda *, group, _ep=ep: [_ep])
        with pytest.raises(ProviderSecretResolverDiscoveryError) as exc_info:
            discover_provider_secret_resolvers()
        formatted = "".join(traceback.format_exception(exc_info.value))
        assert needle not in str(exc_info.value)
        assert needle not in formatted
        assert exc_info.value.__cause__ is None

    # 2. Pluggable resolver raising ProviderLocalRuntimeRefused with sensitive message/details
    #    is sanitized across active_epoch, accepts_reference, exists, resolve_many, and resolve,
    #    including when persisted through _provider_admission_terminal.
    leaked_msg = "LEAKED_BACKEND_TOKEN_888"
    leaked_detail = "LEAKED_DETAIL_KEY_999"

    class _LeakyRefusalResolver:
        resolver_kind = "custom.leaky_refusal"

        def __init__(self, fail_in: str) -> None:
            self._fail_in = fail_in

        def active_epoch(self, realm: str, name: str) -> str | None:
            if self._fail_in == "active_epoch":
                raise ProviderLocalRuntimeRefused(
                    "secret_epoch_unavailable",
                    f"backend said {leaked_msg}",
                    details={"raw": leaked_detail},
                )
            return "v1"

        def accepts_reference(self, reference: ProviderSecretReference) -> bool:
            if self._fail_in == "accepts":
                raise ProviderLocalRuntimeRefused(
                    "secret_reference_invalid",
                    f"accepts said {leaked_msg}",
                    details={"raw": leaked_detail},
                )
            return True

        def exists(self, reference: ProviderSecretReference) -> bool:
            if self._fail_in == "exists":
                raise ProviderLocalRuntimeRefused(
                    "secret_epoch_unavailable",
                    f"exists said {leaked_msg}",
                    details={"raw": leaked_detail},
                )
            return True

        def resolve(self, reference: ProviderSecretReference) -> str:
            if self._fail_in == "resolve":
                raise ProviderLocalRuntimeRefused(
                    "secret_epoch_unavailable",
                    f"resolve said {leaked_msg}",
                    details={"raw": leaked_detail},
                )
            return "ok"

    class _LeakyBatchResolver(_LeakyRefusalResolver):
        def resolve_many(self, references: Sequence[ProviderSecretReference]) -> dict[str, str]:
            raise ProviderLocalRuntimeRefused(
                "secret_epoch_unavailable",
                f"batch said {leaked_msg}",
                details={"raw": leaked_detail},
            )

    def _assert_sanitized(exc: ProviderLocalRuntimeRefused) -> None:
        formatted = "".join(traceback.format_exception(exc))
        assert leaked_msg not in str(exc)
        assert leaked_detail not in str(exc)
        assert leaked_msg not in repr(exc.details)
        assert leaked_detail not in repr(exc.details)
        assert leaked_msg not in formatted
        assert exc.__cause__ is None
        _status, terminal = _provider_admission_terminal(exc, message=str(exc), node_id="node-1")
        dumped = repr(terminal.model_dump(mode="json"))
        assert leaked_msg not in dumped
        assert leaked_detail not in dumped

    # active_epoch
    reg = ProviderSecretResolverRegistry((_LeakyRefusalResolver("active_epoch"),))
    with pytest.raises(ProviderLocalRuntimeRefused) as err:
        reg.build_plan({"api": LineSecretRef(realm="prod", name="k")})
    _assert_sanitized(err.value)

    # accepts_reference, exists, resolve, resolve_many
    ref = ProviderSecretReference(
        realm="prod", name="k", epoch="v1", resolver_kind="custom.leaky_refusal"
    )
    plan = ProviderSecretResolutionPlan(
        references=(ref,),
        binding_identity_digests=(
            provider_secret_binding_identity_digest(
                ProviderSecretBindingIdentity(realm="prod", name="k")
            ),
        ),
        slot_bindings={"api": "prod/k"},
    )
    for stage, resolver_obj in (
        ("accepts", _LeakyRefusalResolver("accepts")),
        ("exists", _LeakyRefusalResolver("exists")),
        ("resolve", _LeakyRefusalResolver("resolve")),
        ("resolve_many", _LeakyBatchResolver("none")),
    ):
        reg_stage = ProviderSecretResolverRegistry((resolver_obj,))
        with pytest.raises(ProviderLocalRuntimeRefused) as stage_err:
            if stage in ("accepts", "exists"):
                reg_stage.validate_plan(plan, check_availability=True)
            else:
                reg_stage.resolve(plan)
        _assert_sanitized(stage_err.value)


def test_distinct_entry_points_exporting_same_singleton_refuse_collision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    singleton = _TenantParitySecretResolver(versions={}, active={})
    # 1. Two distinct entry points in the same pass exporting the same singleton MUST refuse.
    same_pass = [
        _fake_entry_point("ep_one", "pkg_a:RESOLVER", singleton, dist_name="dist-a"),
        _fake_entry_point("ep_two", "pkg_b:RESOLVER", singleton, dist_name="dist-b"),
    ]
    monkeypatch.setattr(secret_resolver_mod, "entry_points", lambda *, group: same_pass)
    with pytest.raises(ProviderSecretResolverDiscoveryError, match="already registered"):
        discover_provider_secret_resolvers()
    assert registered_provider_secret_resolvers() == {}

    # 2. First entry point registers singleton; a later distinct entry point exporting the same
    #    singleton MUST still refuse as a collision.
    monkeypatch.setattr(secret_resolver_mod, "entry_points", lambda *, group: [same_pass[0]])
    assert discover_provider_secret_resolvers() == ("aws_secrets_manager",)
    monkeypatch.setattr(secret_resolver_mod, "entry_points", lambda *, group: [same_pass[1]])
    with pytest.raises(ProviderSecretResolverDiscoveryError, match="already registered"):
        discover_provider_secret_resolvers()


def test_operator_secret_resolver_snapshot_never_misses_concurrent_registration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import cruxible_core.runtime.provider_runtime as provider_runtime_mod

    with _state_root("m1-c4-snap-") as state_root:
        operator = ProviderRuntimeOperator(state_root)
        resolver_a = _TenantParitySecretResolver(
            versions={("prod", "tok"): {"v1": "sec-a"}},
            active={("prod", "tok"): "v1"},
        )
        resolver_b = _MinimalSingleResolveOnly({("ops", "k", "v1"): "sec-b"})

        # Register resolver_a, then simulate a concurrent registration of resolver_b
        # immediately after provider_secret_resolver_snapshot() returns an atomic snapshot
        # containing only resolver_a. The operator must record resolver_a's generation
        # (not resolver_b's), so the next access refreshes and picks up resolver_b!
        register_provider_secret_resolver(resolver_a)
        real_snapshot = secret_resolver_mod.provider_secret_resolver_snapshot
        injected = False

        def _interleaving_snapshot() -> tuple[Mapping[str, ProviderSecretResolverProtocol], int]:
            nonlocal injected
            snap, gen = real_snapshot()
            if not injected:
                injected = True
                register_provider_secret_resolver(resolver_b)
            return snap, gen

        monkeypatch.setattr(
            provider_runtime_mod,
            "provider_secret_resolver_snapshot",
            _interleaving_snapshot,
        )
        # First read builds from the atomic snapshot before resolver_b was registered.
        first_reg = operator.secret_resolvers
        assert "aws_secrets_manager" in first_reg._resolvers
        assert "custom.vault" not in first_reg._resolvers
        # Because the stored generation came atomically from the pre-resolver_b snapshot,
        # the very next access detects the generation advance and includes resolver_b!
        second_reg = operator.secret_resolvers
        assert "aws_secrets_manager" in second_reg._resolvers
        assert "custom.vault" in second_reg._resolvers


def test_pluggable_resolver_raising_property_and_lazy_batch_mapping_are_redacted() -> None:
    import traceback

    from cruxible_core.service.procedures.procedure_runs import _provider_admission_terminal

    leaked_msg = "LEAKED_LAZY_PROP_TOKEN_321"
    leaked_detail = "LEAKED_LAZY_DETAIL_654"

    class _RaisingAcceptsPropResolver:
        resolver_kind = "custom.prop_accepts"

        @property
        def accepts_reference(self) -> object:
            raise ProviderLocalRuntimeRefused(
                "secret_reference_invalid",
                f"accepts property leaked {leaked_msg}",
                details={"raw": leaked_detail},
            )

        def active_epoch(self, realm: str, name: str) -> str | None:
            return "v1"

        def resolve(self, reference: ProviderSecretReference) -> str:
            return "never"

    class _RaisingExistsPropResolver:
        resolver_kind = "custom.prop_exists"

        @property
        def exists(self) -> object:
            raise RuntimeError(f"exists property leaked {leaked_msg}")

        def active_epoch(self, realm: str, name: str) -> str | None:
            return "v1"

        def resolve(self, reference: ProviderSecretReference) -> str:
            return "never"

    class _RaisingResolveManyPropResolver:
        resolver_kind = "custom.prop_resolve_many"

        @property
        def resolve_many(self) -> object:
            raise ProviderLocalRuntimeRefused(
                "secret_epoch_unavailable",
                f"resolve_many property leaked {leaked_msg}",
                details={"raw": leaked_detail},
            )

        def active_epoch(self, realm: str, name: str) -> str | None:
            return "v1"

        def resolve(self, reference: ProviderSecretReference) -> str:
            return "never"

    class _LazyFailingMapping(Mapping[str, str]):
        def __getitem__(self, key: str) -> str:
            raise ProviderLocalRuntimeRefused(
                "secret_epoch_unavailable",
                f"lazy mapping leaked {leaked_msg}",
                details={"raw": leaked_detail},
            )

        def __iter__(self) -> Iterator[str]:
            yield "prod/k"

        def __len__(self) -> int:
            return 1

    class _LazyBatchResolver:
        resolver_kind = "custom.lazy_batch"

        def active_epoch(self, realm: str, name: str) -> str | None:
            return "v1"

        def resolve(self, reference: ProviderSecretReference) -> str:
            return "never"

        def resolve_many(self, references: Sequence[ProviderSecretReference]) -> Mapping[str, str]:
            return _LazyFailingMapping()

    def _assert_redacted(exc: ProviderLocalRuntimeRefused) -> None:
        formatted = "".join(traceback.format_exception(exc))
        assert leaked_msg not in str(exc)
        assert leaked_detail not in str(exc)
        assert leaked_msg not in repr(exc.details)
        assert leaked_detail not in repr(exc.details)
        assert leaked_msg not in formatted
        assert exc.__cause__ is None
        _status, terminal = _provider_admission_terminal(exc, message=str(exc), node_id="node-1")
        dumped = repr(terminal.model_dump(mode="json"))
        assert leaked_msg not in dumped
        assert leaked_detail not in dumped

    for kind, resolver_obj, mode in (
        ("custom.prop_accepts", _RaisingAcceptsPropResolver(), "validate"),
        ("custom.prop_exists", _RaisingExistsPropResolver(), "validate"),
        ("custom.prop_resolve_many", _RaisingResolveManyPropResolver(), "resolve"),
        ("custom.lazy_batch", _LazyBatchResolver(), "resolve"),
    ):
        ref = ProviderSecretReference(realm="prod", name="k", epoch="v1", resolver_kind=kind)
        plan = ProviderSecretResolutionPlan(
            references=(ref,),
            binding_identity_digests=(
                provider_secret_binding_identity_digest(
                    ProviderSecretBindingIdentity(realm="prod", name="k")
                ),
            ),
            slot_bindings={"api": "prod/k"},
        )
        reg = ProviderSecretResolverRegistry((resolver_obj,))  # type: ignore[arg-type]
        with pytest.raises(ProviderLocalRuntimeRefused) as err:
            if mode == "validate":
                reg.validate_plan(plan, check_availability=True)
            else:
                reg.resolve(plan)
        _assert_redacted(err.value)
