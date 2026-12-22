"""Tests for daemon-wide ``allowed_provider_builds`` enforcement (C2)."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import io
import json
import shutil
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from zipfile import ZipFile

import pytest
from pydantic import ValidationError

from cruxible_client.contracts._legacy.providers import Provider, ProviderBuild
from cruxible_client.contracts.artifacts import ArtifactIdentity
from cruxible_client.contracts.canonical import canonical_bytes, canonical_digest
from cruxible_client.contracts.kits import (
    KitAddRequest,
    KitArtifact,
    KitArtifactBytes,
    KitBundle,
    KitManifest,
    KitProvider,
    KitProviderFile,
)
from cruxible_client.contracts.procedures.artifacts import (
    procedure_artifact_digest,
    procedure_path,
)
from cruxible_client.contracts.procedures.line_specs import (
    line_identity_digest,
)
from cruxible_client.contracts.provider_execution import (
    ProviderExternalOccurrencePlan,
    ProviderSecretResolutionPlan,
    VerifiedProviderBinding,
)
from cruxible_client.contracts.provider_installation import (
    ProviderInstallRequest,
    ProviderWheelObject,
)
from cruxible_client.contracts.provider_operations import operation_signature_digest
from cruxible_client.contracts.providers import (
    AcceptedProvider,
    ProviderDistributionRef,
    ProviderLocalDistributionPin,
    ProviderLocalEnvBackendPin,
    parse_provider,
    provider_build_key,
    provider_digest,
    provider_manifest_digest,
    provider_path,
)
from cruxible_core.errors import ProviderLaneRefusedError, RequestRefusedError
from cruxible_core.providers.builtin_runtime import builtin_provider_binding
from cruxible_core.providers.provider_local_runtime import (
    LocalProviderDeploymentV1,
    LocalProviderExecutionDriver,
    ProviderLocalRuntimeInvoker,
    ProviderSecretResolverRegistry,
)
from cruxible_core.providers.provider_process_leases import ProviderLocalRuntimeRefused
from cruxible_core.runtime.provider_runtime import (
    PROVIDER_RUNTIME_CONFIG_PATH,
    AllowedProviderBuildV1,
    ProviderRuntimeOperationalConfigV1,
    ProviderRuntimeOperator,
)
from cruxible_core.service.kits import service_add_kit
from cruxible_core.service.procedures import provider_installation as install_service
from cruxible_core.service.procedures.procedure_runs import (
    LineRunRequest,
    service_run_playbill_line,
)
from tests.core_support._p2b1_support import provider_v2
from tests.core_support._support import initialize_local
from tests.support.operation_world import (
    LINE,
    actor,
    author_line,
    author_procedure,
    operation,
    operation_build,
    slotted_spec,
    world,
)
from tests.support.provider_builds import as_build
from tests.support.short_temporary_root import short_temporary_directory

SHA_A = "sha256:" + "a" * 64
SHA_B = "sha256:" + "b" * 64
SHA_C = "sha256:" + "c" * 64
SHA_D = "sha256:" + "d" * 64


@contextlib.contextmanager
def _state_root(prefix: str) -> Iterator[Path]:
    root = short_temporary_directory(prefix)
    try:
        yield root
    finally:
        shutil.rmtree(root, ignore_errors=True)


def _fresh_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    return path


def _write_operational_config(state_root: Path, payload: dict[str, Any]) -> Path:
    path = state_root / PROVIDER_RUNTIME_CONFIG_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _make_wheel_bytes(
    package: str, version: str, *, lock: bytes | None = None
) -> tuple[str, bytes]:
    module = package.replace("-", "_")
    filename = f"{module}-{version}-py3-none-any.whl"
    buf = io.BytesIO()
    with ZipFile(buf, "w") as archive:
        archive.writestr(
            f"{module}-{version}.dist-info/METADATA",
            f"Metadata-Version: 2.1\nName: {package}\nVersion: {version}\n",
        )
        archive.writestr(
            f"{module}-{version}.dist-info/WHEEL",
            "Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        )
        if lock is not None:
            archive.writestr(f"{module}-{version}.dist-info/extra_metadata/uv.lock", lock)
    return filename, buf.getvalue()


def _minimal_lock_bytes(package: str, version: str) -> bytes:
    return (
        "version = 1\n"
        'requires-python = ">=3.11"\n\n'
        "[[package]]\n"
        f'name = "{package}"\n'
        f'version = "{version}"\n'
        'source = { editable = "." }\n'
    ).encode("utf-8")


def _sha256_tagged(raw: bytes) -> str:
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def _accepted_provider_with_pins(
    *,
    package: str = "cruxible-provider-demo",
    version: str = "0.7.0",
    wheel_sha256: str = SHA_A,
    lock_sha256: str = SHA_B,
) -> AcceptedProvider:
    base = as_build(provider_v2())
    dist = ProviderLocalDistributionPin(
        name=package,
        version=version,
        filename=f"{package.replace('-', '_')}-{version}-py3-none-any.whl",
        sha256=wheel_sha256,
    )
    local_env = ProviderLocalEnvBackendPin(
        lock_sha256=lock_sha256,
        materialization_digests={"linux-x86_64-py311": SHA_C},
    )
    manifest = base.runtime_artifact.manifest.model_copy(
        update={"distribution": ProviderDistributionRef(name=package, version=version)}
    )
    runtime = base.runtime_artifact.model_copy(
        update={
            "distribution": dist,
            "local_env": local_env,
            "manifest": manifest,
            "manifest_digest": provider_manifest_digest(manifest),
        }
    )
    impls = tuple(
        item.model_copy(
            update={
                "materialization_references": tuple(
                    ref.model_copy(
                        update={
                            "environment_pin_key": "linux-x86_64-py311",
                            "materialization_digest": SHA_C,
                        }
                    )
                    for ref in item.materialization_references
                )
            }
        )
        for item in base.implementations
    )
    key = provider_build_key(runtime)
    updated = ProviderBuild.model_validate(
        {
            **base.model_dump(mode="json"),
            "identity": {"kind": "Provider", "name": f"{base.provider_name}/{key.value}"},
            "runtime_artifact": runtime.model_dump(mode="json"),
            "implementations": [item.model_dump(mode="json") for item in impls],
        }
    )
    return AcceptedProvider(
        path=provider_path(updated.identity.name),
        provider=updated,
        artifact_digest=provider_digest(updated).tagged,
    )


def test_allowed_provider_builds_config_validation_and_local_default() -> None:
    default = ProviderRuntimeOperationalConfigV1()
    assert default.allowed_provider_builds is None
    assert default.allowed_provider_build_keys() is None
    assert "allowed_provider_builds" not in json.loads(default.model_dump_json())

    empty = ProviderRuntimeOperationalConfigV1.model_validate({"allowed_provider_builds": []})
    assert empty.allowed_provider_builds == ()
    assert empty.allowed_provider_build_keys() == frozenset()
    assert json.loads(empty.model_dump_json())["allowed_provider_builds"] == []

    # Cloud consumer parity: exact {package, version, wheel_sha256, lock_sha256} entries.
    entry_b = {
        "package": "cruxible-provider-z",
        "version": "1.0.0",
        "wheel_sha256": SHA_A,
        "lock_sha256": SHA_B,
    }
    entry_a = {
        "package": "cruxible-provider-a",
        "version": "0.7.0",
        "wheel_sha256": SHA_C,
        "lock_sha256": SHA_D,
    }
    configured = ProviderRuntimeOperationalConfigV1.model_validate(
        {"allowed_provider_builds": [entry_b, entry_a]}
    )
    assert configured.allowed_provider_builds is not None
    assert [item.package for item in configured.allowed_provider_builds] == [
        "cruxible-provider-a",
        "cruxible-provider-z",
    ]
    assert configured.allowed_provider_build_keys() == frozenset(
        {
            ("cruxible-provider-a", "0.7.0", SHA_C, SHA_D),
            ("cruxible-provider-z", "1.0.0", SHA_A, SHA_B),
        }
    )

    # Duplicate exact entry refuses.
    with pytest.raises(ValidationError, match="unique"):
        ProviderRuntimeOperationalConfigV1.model_validate(
            {"allowed_provider_builds": [entry_a, entry_a]}
        )

    # Unknown field refuses (closed operational config).
    with pytest.raises(ValidationError):
        AllowedProviderBuildV1.model_validate({**entry_a, "extra_field": "nope"})

    # Invalid package, version, or untagged sha256 refuse.
    with pytest.raises(ValidationError):
        AllowedProviderBuildV1.model_validate({**entry_a, "package": "Bad_Upper"})
    with pytest.raises(ValidationError):
        AllowedProviderBuildV1.model_validate({**entry_a, "version": "1.0/bad"})
    with pytest.raises(ValidationError):
        AllowedProviderBuildV1.model_validate({**entry_a, "wheel_sha256": "a" * 64})
    with pytest.raises(ValidationError):
        AllowedProviderBuildV1.model_validate({**entry_a, "lock_sha256": "sha256:short"})


def test_malformed_allowed_provider_builds_fails_closed_at_install_and_bind(
    tmp_path: Path,
) -> None:
    with _state_root("c2-mal-") as state_root:
        _write_operational_config(
            state_root,
            {"allowed_provider_builds": [{"package": "BAD/NAME", "version": "1.0.0"}]},
        )
        operator = ProviderRuntimeOperator(state_root)
        assert operator.unavailable_reason is not None

        instance, _owner = initialize_local(_fresh_dir(tmp_path / "inst"))
        req = ProviderInstallRequest(
            wheel=ProviderWheelObject(filename="demo-0.7.0-py3-none-any.whl", digest=SHA_A),
            lock_digest=SHA_B,
            dry_run=True,
        )
        with pytest.raises(ProviderLaneRefusedError):
            install_service.service_install_provider(
                instance,
                operator=operator,
                request=req,
                actor_id="owner",
                timestamp="2026-12-12T10:00:00.000000Z",
            )

        accepted = _accepted_provider_with_pins()
        assert isinstance(accepted.provider, ProviderBuild)
        op = accepted.provider.operations[0]
        impl = accepted.provider.implementations[0]
        with pytest.raises(ProviderLocalRuntimeRefused) as bind_exc:
            operator.admit_line_provider(
                accepted,
                op,
                impl.implementation_digest,
                eligible_environment_pin_keys=("linux-x86_64-py311",),
            )
        assert bind_exc.value.code == "provider_unavailable"


@pytest.mark.usefixtures("provider_runtime")
def test_install_enforces_exact_four_tuple_and_fails_before_prepare(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    package = "cruxible-provider-demo"
    version = "0.7.0"
    lock_bytes = _minimal_lock_bytes(package, version)
    wheel_name, wheel_bytes = _make_wheel_bytes(package, version, lock=lock_bytes)
    wheel_sha = _sha256_tagged(wheel_bytes)
    lock_sha = _sha256_tagged(lock_bytes)

    instance, _owner = initialize_local(_fresh_dir(tmp_path / "inst"))
    store = instance.body_store()
    assert store.store(wheel_bytes).digest == wheel_sha
    assert store.store(lock_bytes).digest == lock_sha

    prepared_called = False

    def _forbid_prepare(*_args: Any, **_kwargs: Any) -> Any:
        nonlocal prepared_called
        prepared_called = True
        raise AssertionError("prepare_provider_package must never run for disallowed builds")

    monkeypatch.setattr(install_service, "prepare_provider_package", _forbid_prepare)

    req = ProviderInstallRequest(
        wheel=ProviderWheelObject(filename=wheel_name, digest=wheel_sha),
        lock_digest=lock_sha,
        dry_run=False,
    )

    # 1. Empty allowlist fails closed immediately.
    with _state_root("c2-emp-") as state_root:
        _write_operational_config(state_root, {"allowed_provider_builds": []})
        operator = ProviderRuntimeOperator(state_root)
        with pytest.raises(RequestRefusedError) as exc:
            install_service.service_install_provider(
                instance,
                operator=operator,
                request=req,
                actor_id="owner",
                timestamp="2026-12-12T10:00:00.000000Z",
            )
        assert exc.value.error_code == "cruxible.provider.build_not_allowed"
        assert exc.value.repair is not None
        assert not prepared_called

    # 2. Mismatch on each individual field refuses before prepare_provider_package.
    mismatch_cases = [
        (
            "package",
            {
                "package": "cruxible-provider-other",
                "version": version,
                "wheel_sha256": wheel_sha,
                "lock_sha256": lock_sha,
            },
        ),
        (
            "version",
            {
                "package": package,
                "version": "0.7.1",
                "wheel_sha256": wheel_sha,
                "lock_sha256": lock_sha,
            },
        ),
        (
            "wheel_sha256",
            {
                "package": package,
                "version": version,
                "wheel_sha256": SHA_A,
                "lock_sha256": lock_sha,
            },
        ),
        (
            "lock_sha256",
            {
                "package": package,
                "version": version,
                "wheel_sha256": wheel_sha,
                "lock_sha256": SHA_B,
            },
        ),
    ]
    for label, entry in mismatch_cases:
        with _state_root("c2-mis-") as state_root:
            _write_operational_config(state_root, {"allowed_provider_builds": [entry]})
            operator = ProviderRuntimeOperator(state_root)
            for dry_run in (True, False):
                with pytest.raises(RequestRefusedError, match="allowed_provider_builds") as exc:
                    install_service.service_install_provider(
                        instance,
                        operator=operator,
                        request=req.model_copy(update={"dry_run": dry_run}),
                        actor_id="owner",
                        timestamp="2026-12-12T10:00:00.000000Z",
                    )
                assert exc.value.error_code == "cruxible.provider.build_not_allowed", (
                    label,
                    dry_run,
                )
                assert not prepared_called

    # 3. Exact 4-tuple match passes dry_run without refusing.
    exact_entry = {
        "package": package,
        "version": version,
        "wheel_sha256": wheel_sha,
        "lock_sha256": lock_sha,
    }
    with _state_root("c2-ok-") as state_root:
        _write_operational_config(state_root, {"allowed_provider_builds": [exact_entry]})
        operator = ProviderRuntimeOperator(state_root)
        preview = install_service.service_install_provider(
            instance,
            operator=operator,
            request=req.model_copy(update={"dry_run": True}),
            actor_id="owner",
            timestamp="2026-12-12T10:00:00.000000Z",
        )
        assert preview.status == "would_install"


@pytest.mark.usefixtures("provider_runtime")
def test_index_install_enforces_allowlist_before_fetch_and_after_embedded_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    package = "cruxible-provider-demo"
    version = "0.7.0"
    lock_bytes = _minimal_lock_bytes(package, version)
    wheel_name, wheel_bytes = _make_wheel_bytes(package, version, lock=lock_bytes)
    wheel_sha = _sha256_tagged(wheel_bytes)
    lock_sha = _sha256_tagged(lock_bytes)

    files = tmp_path / "simple" / "files"
    files.mkdir(parents=True)
    wheel_file = files / wheel_name
    wheel_file.write_bytes(wheel_bytes)
    simple_dir = tmp_path / "simple" / package
    simple_dir.mkdir(parents=True)
    wheel_hex = wheel_sha.removeprefix("sha256:")
    (simple_dir / "index.html").write_text(
        f'<html><body><a href="{wheel_file.as_uri()}#sha256={wheel_hex}">'
        f"{wheel_name}</a></body></html>",
        encoding="utf-8",
    )
    index_url = (tmp_path / "simple").as_uri() + "/"
    instance, _owner = initialize_local(_fresh_dir(tmp_path / "inst"))

    # Wrong wheel_sha256 must refuse BEFORE fetch_release is called.
    fetch_calls = 0
    real_fetch = install_service.fetch_release

    def _counting_fetch(*args: Any, **kwargs: Any) -> bytes:
        nonlocal fetch_calls
        fetch_calls += 1
        return real_fetch(*args, **kwargs)

    monkeypatch.setattr(install_service, "fetch_release", _counting_fetch)
    monkeypatch.setattr(
        install_service,
        "prepare_provider_package",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("must not prepare")),
    )

    with _state_root("c2-idx1-") as state_root:
        _write_operational_config(
            state_root,
            {
                "provider_index_urls": [index_url],
                "allowed_provider_builds": [
                    {
                        "package": package,
                        "version": version,
                        "wheel_sha256": SHA_A,
                        "lock_sha256": lock_sha,
                    }
                ],
            },
        )
        operator = ProviderRuntimeOperator(state_root)
        with pytest.raises(RequestRefusedError) as exc:
            install_service.service_install_provider(
                instance,
                operator=operator,
                request=ProviderInstallRequest(package=package, version=version, dry_run=False),
                actor_id="owner",
                timestamp="2026-12-12T10:00:00.000000Z",
            )
        assert exc.value.error_code == "cruxible.provider.build_not_allowed"
        assert fetch_calls == 0

    # Matching wheel_sha256 but mismatched embedded lock_sha256 refuses before prepare.
    with _state_root("c2-idx2-") as state_root:
        _write_operational_config(
            state_root,
            {
                "provider_index_urls": [index_url],
                "allowed_provider_builds": [
                    {
                        "package": package,
                        "version": version,
                        "wheel_sha256": wheel_sha,
                        "lock_sha256": SHA_B,
                    }
                ],
            },
        )
        operator = ProviderRuntimeOperator(state_root)
        with pytest.raises(RequestRefusedError) as exc:
            install_service.service_install_provider(
                instance,
                operator=operator,
                request=ProviderInstallRequest(package=package, version=version, dry_run=False),
                actor_id="owner",
                timestamp="2026-12-12T10:00:00.000000Z",
            )
        assert exc.value.error_code == "cruxible.provider.build_not_allowed"
        assert fetch_calls == 1


def test_already_prepared_installation_refuses_after_allowlist_tightening(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    accepted = _accepted_provider_with_pins(
        package="cruxible-provider-demo",
        version="0.7.0",
        wheel_sha256=SHA_A,
        lock_sha256=SHA_B,
    )
    assert isinstance(accepted.provider, ProviderBuild)
    provider = accepted.provider
    instance, _owner = initialize_local(_fresh_dir(tmp_path / "inst"))
    req = ProviderInstallRequest(
        wheel=ProviderWheelObject(
            filename="cruxible_provider_demo-0.7.0-py3-none-any.whl",
            digest=SHA_A,
        ),
        lock_digest=SHA_B,
        dry_run=False,
    )
    identifier = "sha256:" + canonical_digest(
        "playbill-provider-installation-request-v1",
        {
            "request": req.model_dump(
                mode="json",
                exclude={"reverify", "dry_run", "at", "move", "move_only", "offline"},
            ),
            "source": None,
        },
    )
    install_dir = (
        instance.root / "exhaust" / "provider-installations" / identifier.removeprefix("sha256:")
    )
    install_dir.mkdir(parents=True)
    doc_payload = {
        "schema_version": 3,
        "manifest": provider.runtime_artifact.manifest.model_dump(mode="json"),
        "operations": [item.model_dump(mode="json", by_alias=True) for item in provider.operations],
        "declares": provider.declares.model_dump(mode="json"),
        "runtime_requirements": [],
    }
    deployment_payload = {
        "tag": "cruxible-provider-deployment-config-v1",
        "deployment_digest": SHA_D,
        "distribution_path": "wheels/demo.whl",
        "lock_path": "wheels/uv.lock",
        "environment_path": "env",
        "environment_manifest_path": "env/seal.json",
        "environment_pin_key": "linux-x86_64-py311",
        "interpreter_path": "env/bin/python",
        "provider_runtime_version": "0.7.0",
    }
    (install_dir / "prepared.json").write_bytes(
        canonical_bytes(
            {
                "document": doc_payload,
                "provider": provider.model_dump(mode="json"),
                "deployment": deployment_payload,
            }
        )
    )

    monkeypatch.setattr(
        install_service,
        "verify_provider_installation",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("must not verify disallowed build")),
    )

    # Disallowed when allowlist names a different version for the same wheel/lock hashes.
    with _state_root("c2-prep-") as state_root:
        _write_operational_config(
            state_root,
            {
                "allowed_provider_builds": [
                    {
                        "package": "cruxible-provider-demo",
                        "version": "0.7.9",
                        "wheel_sha256": SHA_A,
                        "lock_sha256": SHA_B,
                    }
                ]
            },
        )
        operator = ProviderRuntimeOperator(state_root)
        for dry_run in (True, False):
            with pytest.raises(RequestRefusedError) as exc:
                install_service.service_install_provider(
                    instance,
                    operator=operator,
                    request=req.model_copy(update={"dry_run": dry_run, "reverify": True}),
                    actor_id="owner",
                    timestamp="2026-12-12T10:00:00.000000Z",
                )
            assert exc.value.error_code == "cruxible.provider.build_not_allowed"


def test_bind_and_admission_enforce_allowlist_and_preserve_builtin_and_local_default(
    tmp_path: Path,
) -> None:
    accepted = _accepted_provider_with_pins(
        package="cruxible-provider-demo",
        version="0.7.0",
        wheel_sha256=SHA_A,
        lock_sha256=SHA_B,
    )
    assert isinstance(accepted.provider, ProviderBuild)
    op = accepted.provider.operations[0]
    impl = accepted.provider.implementations[0]
    deployment = LocalProviderDeploymentV1(
        deployment_digest=SHA_D,
        distribution_path=tmp_path / "demo.whl",
        lock_path=tmp_path / "uv.lock",
        environment_path=tmp_path / "env",
        environment_manifest_path=tmp_path / "env" / "seal.json",
        environment_pin_key="linux-x86_64-py311",
        interpreter_path=Path(sys.executable),
        provider_runtime_version="0.7.0",
    )

    driver = LocalProviderExecutionDriver()
    exact_key = frozenset({("cruxible-provider-demo", "0.7.0", SHA_A, SHA_B)})

    # Empty allowlist refuses immediately at driver.bind.
    with pytest.raises(ProviderLocalRuntimeRefused) as exc:
        driver.bind(
            accepted,
            op,
            impl.implementation_digest,
            deployment,
            allowed_provider_builds=frozenset(),
        )
    assert exc.value.code == "provider_build_not_allowed"

    # Mismatched field refuses at driver.bind.
    for bad_key in (
        ("cruxible-provider-other", "0.7.0", SHA_A, SHA_B),
        ("cruxible-provider-demo", "0.7.1", SHA_A, SHA_B),
        ("cruxible-provider-demo", "0.7.0", SHA_C, SHA_B),
        ("cruxible-provider-demo", "0.7.0", SHA_A, SHA_C),
    ):
        with pytest.raises(ProviderLocalRuntimeRefused) as exc:
            driver.bind(
                accepted,
                op,
                impl.implementation_digest,
                deployment,
                allowed_provider_builds=frozenset({bad_key}),
            )
        assert exc.value.code == "provider_build_not_allowed"

    # Exact allowlist and local default (None) pass the allowlist gate and reach verification.
    for allow in (None, exact_key):
        with pytest.raises(ProviderLocalRuntimeRefused) as exc:
            driver.bind(
                accepted,
                op,
                impl.implementation_digest,
                deployment,
                allowed_provider_builds=allow,
            )
        assert exc.value.code == "environment_divergence"

    # ProviderRuntimeOperator.admit_line_provider refuses disallowed external build
    # while still admitting built-in workspace.file even when allowed_provider_builds=[].
    with _state_root("c2-bind-") as state_root:
        _write_operational_config(state_root, {"allowed_provider_builds": []})
        operator = ProviderRuntimeOperator(state_root)
        with pytest.raises(ProviderLocalRuntimeRefused) as exc:
            operator.admit_line_provider(
                accepted,
                op,
                impl.implementation_digest,
                eligible_environment_pin_keys=("linux-x86_64-py311",),
            )
        assert exc.value.code == "provider_build_not_allowed"

        # Built-in workspace.file still admits cleanly.
        instance, _owner = initialize_local(_fresh_dir(tmp_path / "builtin_inst"))
        coord = instance.accepted_coordinate()
        tree = instance.immutable_tree_at(coord.git_oid)
        builtin_path = next(p for p in tree if p.startswith("providers/cruxible-builtin"))
        builtin_prov = parse_provider(tree[builtin_path], path=builtin_path)
        assert isinstance(builtin_prov, Provider)
        builtin_accepted = AcceptedProvider(
            path=builtin_path,
            provider=builtin_prov,
            artifact_digest=provider_digest(builtin_prov).tagged,
        )
        ws_op = builtin_prov.operations[0]
        ws_impl = next(
            item for item in builtin_prov.implementations if item.entrypoint == ws_op.entrypoint
        )
        assert builtin_provider_binding(builtin_accepted, ws_op, ws_impl.implementation_digest)
        binding = operator.admit_line_provider(
            builtin_accepted,
            ws_op,
            ws_impl.implementation_digest,
            eligible_environment_pin_keys=(),
        )
        assert binding.operation == ws_op.name


def test_line_run_refuses_already_installed_disallowed_provider_at_admission_and_bind(
    tmp_path: Path,
) -> None:
    op = operation("compute")
    build = operation_build(provider_id="demo-provider", operations=(op,))
    instance = world(_fresh_dir(tmp_path / "world"), build)
    author_procedure(instance, slotted_spec())
    author_line(instance, bindings={"compute": build.identity.name})

    with _state_root("c2-run-") as state_root:
        # Empty allowlist: line run refuses at admission with provider_build_not_allowed.
        _write_operational_config(state_root, {"allowed_provider_builds": []})
        operator = ProviderRuntimeOperator(state_root)
        line_id = line_identity_digest(ArtifactIdentity(kind="Line", name=LINE))
        result = service_run_playbill_line(
            instance,
            path_identity_digest=line_id,
            request=LineRunRequest(line=line_id, parameters={"value": 1}),
            actor_context=actor(),
            caller_rung=1,
            provider_runtime_operator=operator,
        )
        assert result.status == "node_refused"
        assert result.terminal is not None
        assert result.terminal.code == "provider_build_not_allowed"
        assert result.terminal.retryable is False
        assert result.terminal.repair is not None

        # ProviderLocalRuntimeInvoker.bind_provider also enforces allowlist directly.
        coord = instance.accepted_coordinate()
        tree = instance.immutable_tree_at(coord.git_oid)
        p_path = provider_path(build.identity.name)
        accepted = AcceptedProvider(
            path=p_path,
            provider=build,
            artifact_digest=provider_digest(build).tagged,
        )
        deployment = LocalProviderDeploymentV1(
            deployment_digest=SHA_D,
            distribution_path=tmp_path / "demo.whl",
            lock_path=tmp_path / "uv.lock",
            environment_path=tmp_path / "env",
            environment_manifest_path=tmp_path / "env" / "seal.json",
            environment_pin_key="linux-cp311",
            interpreter_path=Path(sys.executable),
            provider_runtime_version="0.7.0",
        )
        assert operator.process_leases is not None
        invoker = ProviderLocalRuntimeInvoker(
            deployments_by_digest={SHA_D: deployment},
            accepted_providers_by_digest={accepted.artifact_digest: accepted},
            secret_resolvers=ProviderSecretResolverRegistry(()),
            process_leases=operator.process_leases,
            allowed_provider_builds=frozenset(),
        )
        from cruxible_client.contracts.capabilities import CapabilityRef

        impl = build.implementations[0]
        pinned_op = build.operations[0]
        sig_digest = operation_signature_digest(pinned_op.signature())
        occurrence = ProviderExternalOccurrencePlan(
            occurrence_path="call/result",
            occurrence_kind="call",
            node_id="result",
            slot="compute",
            capability=CapabilityRef(name="test.compute", version=1, digest=SHA_A),
            fit="identical",
            provider_artifact_digest=accepted.artifact_digest,
            operation=pinned_op,
            operation_signature_digest=sig_digest,
            implementation_digest=impl.implementation_digest,
            effect_class="pure",
            local_execution=VerifiedProviderBinding(
                provider_artifact_digest=accepted.artifact_digest,
                operation=pinned_op.name,
                operation_signature_digest=sig_digest,
                implementation_digest=impl.implementation_digest,
                deployment_digest=SHA_D,
                materialization_digest=SHA_C,
                environment_manifest_digest=SHA_C,
                entrypoint=pinned_op.entrypoint,
            ),
            secret_plan=ProviderSecretResolutionPlan(),
            budget_translation={
                "remaining_wall_clock_microseconds": 10_000_000,
                "procedure_wall_clock_microseconds": 10_000_000,
                "hard_cap_wall_clock_microseconds": 10_000_000,
                "runtime_wall_clock_seconds": 10,
                "policy_output_bytes_cap": 65536,
                "runtime_output_bytes_cap": 65536,
                "max_provider_calls": 1,
                "result_bytes_cap": 65536,
            },
        )
        with pytest.raises(ProviderLocalRuntimeRefused) as bind_exc:
            invoker.bind_provider(occurrence=occurrence)
        assert bind_exc.value.code == "provider_build_not_allowed"
        assert p_path in tree


def test_kit_add_enforces_allowlist_for_already_installed_and_reused_providers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    op = operation("compute")
    build = operation_build(provider_id="demo-provider", operations=(op,))
    instance = world(_fresh_dir(tmp_path / "kit_world"), build)
    dist = build.runtime_artifact.distribution
    assert build.runtime_artifact.local_env is not None
    lock_sha = build.runtime_artifact.local_env.lock_sha256

    kit_provider = KitProvider(
        provider_id=build.provider_name,
        package=dist.name,
        version=dist.version,
        wheel=KitProviderFile(filename=dist.filename, sha256=dist.sha256),
        lock=KitProviderFile(filename="uv.lock", sha256=lock_sha),
        operations=(op.name,),
        delivery="bundled",
    )
    manifest = KitManifest(
        kit_id="demo-kit",
        version="1.0.0",
        owns=("demo.",),
        artifacts=(),
        providers=(kit_provider,),
    )
    bundle = KitBundle(manifest=manifest, artifacts=())
    req = KitAddRequest(bundle=bundle, dry_run=True)

    from types import SimpleNamespace

    from cruxible_core.runtime import playbill_api

    operator = SimpleNamespace(require_operational_config=ProviderRuntimeOperationalConfigV1)
    manager = SimpleNamespace(get=lambda _: instance, provider_runtime_operator=lambda: operator)
    monkeypatch.setattr(playbill_api, "get_playbill_manager", lambda: manager)
    monkeypatch.setattr(playbill_api, "_attributed_actor_id", lambda _: "owner")
    with monkeypatch.context() as patch:
        patch.setenv("CRUXIBLE_HOSTED_SERVER_PROFILE", "shared")
        with pytest.raises(RequestRefusedError) as hosted:
            playbill_api.playbill_kit_add(instance.descriptor.instance_id, req)
        assert hosted.value.error_code == "cruxible.provider.build_not_allowed"
    assert (
        playbill_api.playbill_kit_add(instance.descriptor.instance_id, req).providers[0].action
        == "unchanged"
    )

    # 1. Already-installed provider build in the ledger is refused when not in allowlist.
    with pytest.raises(RequestRefusedError) as exc:
        service_add_kit(
            instance,
            req,
            actor_id="owner",
            timestamp="2026-12-12T10:00:00.000000Z",
            allowed_provider_builds=frozenset(),
        )
    assert exc.value.error_code == "cruxible.provider.build_not_allowed"

    # 2. Exact allowlist entry permits reusing the already-installed provider build.
    exact_allow = frozenset({(dist.name, dist.version, dist.sha256, lock_sha)})
    ok_res = service_add_kit(
        instance,
        req,
        actor_id="owner",
        timestamp="2026-12-12T10:00:00.000000Z",
        allowed_provider_builds=exact_allow,
    )
    assert ok_res.providers[0].action == "unchanged"

    # 3. Index-default kit: disallowed live stand-in provider is NOT reused as "satisfied"
    # and the disallowed kit default itself is refused.
    other_build = operation_build(provider_id="other-provider", build="2", operations=(op,))
    other_dist = other_build.runtime_artifact.distribution
    assert other_build.runtime_artifact.local_env is not None
    other_lock = other_build.runtime_artifact.local_env.lock_sha256
    index_provider = KitProvider(
        provider_id=other_build.provider_name,
        package=other_dist.name,
        version=other_dist.version,
        wheel=KitProviderFile(filename=other_dist.filename, sha256=other_dist.sha256),
        lock=KitProviderFile(filename="uv.lock", sha256=other_lock),
        operations=(op.name,),
        delivery="index",
    )
    proc_world = world(_fresh_dir(tmp_path / "proc_world"), build)
    proc_bytes = author_procedure(proc_world, slotted_spec(name="demo.proc"))
    proc_path = procedure_path("demo.proc")
    from cruxible_client.contracts.procedures.artifacts import parse_procedure

    proc_digest = procedure_artifact_digest(parse_procedure(proc_bytes, path=proc_path)).tagged

    index_manifest = KitManifest(
        kit_id="demo-index-kit",
        version="1.0.0",
        owns=("demo.",),
        artifacts=(
            KitArtifact(
                path=proc_path,
                artifact_digest=proc_digest,
            ),
        ),
        providers=(index_provider,),
    )
    index_bundle = KitBundle(
        manifest=index_manifest,
        artifacts=(
            KitArtifactBytes(
                path=proc_path,
                content_base64=base64.b64encode(proc_bytes).decode("ascii"),
            ),
        ),
    )
    # Without allowlist, already-live demo-provider satisfies the index default.
    unrestricted = service_add_kit(
        instance,
        KitAddRequest(bundle=index_bundle, dry_run=True),
        actor_id="owner",
        timestamp="2026-12-12T10:00:00.000000Z",
        allowed_provider_builds=None,
    )
    assert unrestricted.providers[0].action == "satisfied"

    # With allowlist excluding demo-provider (and only allowing other_build),
    # demo-provider is NOT reused as "satisfied" — the kit plans to install allowlisted other_build!
    allow_other = frozenset({(other_dist.name, other_dist.version, other_dist.sha256, other_lock)})
    filtered = service_add_kit(
        instance,
        KitAddRequest(bundle=index_bundle, dry_run=True),
        actor_id="owner",
        timestamp="2026-12-12T10:00:00.000000Z",
        allowed_provider_builds=allow_other,
    )
    assert filtered.providers[0].action == "would_install"

    # With allowlist excluding BOTH demo-provider and other_build, kit add refuses!
    with pytest.raises(RequestRefusedError) as exc:
        service_add_kit(
            instance,
            KitAddRequest(bundle=index_bundle, dry_run=True),
            actor_id="owner",
            timestamp="2026-12-12T10:00:00.000000Z",
            allowed_provider_builds=frozenset(),
        )
    assert exc.value.error_code == "cruxible.provider.build_not_allowed"


def test_degraded_operator_never_exposes_unrestricted_default_allowlist(tmp_path: Path) -> None:
    state_root = tmp_path / "degraded-state"
    (state_root / "daemon").mkdir(parents=True)
    (state_root / "daemon" / "provider-runtime.json").write_text(
        json.dumps(
            {
                "tag": "cruxible-provider-runtime-config-v1",
                "allowed_provider_builds": [],
            }
        ),
        encoding="utf-8",
    )
    degraded = ProviderRuntimeOperator.degraded(state_root, message="construction boom")
    with pytest.raises(ProviderLocalRuntimeRefused) as err:
        degraded.require_operational_config()
    assert err.value.code == "provider_unavailable"
    assert "construction boom" in (degraded.unavailable_reason or "")
