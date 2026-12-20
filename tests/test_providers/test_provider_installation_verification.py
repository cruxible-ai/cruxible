"""New installations verify once; historical V2 binding remains independent."""

import hashlib
import struct
from dataclasses import replace
from pathlib import Path

import pytest

from cruxible_client.contracts._legacy.providers import Provider
from cruxible_client.contracts.canonical import canonical_bytes
from cruxible_client.contracts.providers import (
    AcceptedProvider,
    ProviderRuntimeArtifactPayload,
    provider_digest,
    provider_expected_implementation_records,
    provider_path,
)
from cruxible_core.providers.provider_local_runtime import (
    LocalProviderDeploymentV1,
    LocalProviderExecutionDriver,
    ProviderInstallationVerificationV1,
    ProviderInstallationVerificationV2,
    ProviderInstallationVerificationV3,
    ProviderLocalRuntimeRefused,
    _deployment_identity,
    _portable_deployment_identity,
    verification_format_upgrade,
    verify_provider_installation,
)
from tests.test_providers.test_provider_package_contracts import package_provider


def digest(raw: bytes) -> str:
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def _minimal_macho64(dylibs: tuple[str, ...] = (), rpaths: tuple[str, ...] = ()) -> bytes:
    """Build a minimal valid little-endian 64-bit Mach-O binary with LC_LOAD_DYLIB / LC_RPATH."""

    cmds = bytearray()
    for dylib in dylibs:
        raw = dylib.encode("utf-8") + b"\x00"
        size = 24 + len(raw)
        size = (size + 7) & ~7
        cmds += struct.pack("<IIIIII", 0x0C, size, 24, 0, 0, 0)
        cmds += raw.ljust(size - 24, b"\x00")
    for rpath in rpaths:
        raw = rpath.encode("utf-8") + b"\x00"
        size = 12 + len(raw)
        size = (size + 7) & ~7
        cmds += struct.pack("<III", 0x8000001C, size, 12)
        cmds += raw.ljust(size - 12, b"\x00")
    ncmds = len(dylibs) + len(rpaths)
    header = struct.pack("<IIIIIIII", 0xFEEDFACF, 0x0100000C, 0, 2, ncmds, len(cmds), 0, 0)
    return header + bytes(cmds)


@pytest.fixture
def installation(tmp_path: Path):
    root = tmp_path / "environment"
    root.mkdir()
    wheel = root / "provider.whl"
    wheel.write_bytes(b"retained wheel")
    lock = root / "uv.lock"
    lock.write_bytes(b"retained lock")
    interpreter = root / ".venv/bin/python"
    interpreter.parent.mkdir(parents=True)
    interpreter.write_bytes(b"interpreter")
    interpreter.with_name("python3").symlink_to("python")
    provider = package_provider()
    document = provider.runtime_artifact.model_dump(mode="json")
    document["distribution"]["sha256"] = digest(wheel.read_bytes())
    document["local_env"]["lock_sha256"] = digest(lock.read_bytes())
    payload = ProviderRuntimeArtifactPayload.model_validate(document)
    provider = Provider.model_validate(
        {
            **provider.model_dump(mode="json"),
            "runtime_artifact": payload,
            "implementations": provider_expected_implementation_records(payload),
        }
    )
    for module in ("demo/runtime.py", "cruxible_provider_runtime/child.py"):
        path = root / ".venv/lib/site-packages" / module
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"retained module")
    seal_path = root / "execution-seal.json"
    seal_path.write_bytes(
        canonical_bytes(
            {
                "tag": "cruxible.provider.seal.v3",
                "materialization_digest": payload.local_env.materialization_digests[
                    "linux-cp311+engine"
                ],
                "lock_sha256": payload.local_env.lock_sha256,
                "installed_distributions": {
                    payload.distribution.name: payload.distribution.version,
                    "cruxible-provider-runtime": "0.2.0",
                },
                "files": [
                    {"path": path.relative_to(root).as_posix(), "sha256": digest(path.read_bytes())}
                    for path in sorted(root.rglob("*"))
                    if path.is_file() and not path.is_symlink()
                ],
                "links": [{"path": ".venv/bin/python3", "target": "python"}],
            }
        )
    )
    deployment = LocalProviderDeploymentV1(
        deployment_digest=digest(b"deployment"),
        distribution_path=wheel,
        lock_path=lock,
        environment_path=root,
        environment_manifest_path=seal_path,
        environment_pin_key="linux-cp311+engine",
        interpreter_path=interpreter,
        provider_runtime_version="0.2.0",
    )
    return provider, deployment


def bind(provider: Provider, deployment: LocalProviderDeploymentV1):
    return LocalProviderExecutionDriver().bind(
        AcceptedProvider(
            path=provider_path(provider.identity.name),
            provider=provider,
            artifact_digest=provider_digest(provider).tagged,
        ),
        provider.operations[0],
        provider.implementations[0].implementation_digest,
        deployment,
    )


def test_repeated_binding_and_restart_read_no_installed_bytes(installation, monkeypatch):
    provider, deployment = installation
    verified = verify_provider_installation(provider, deployment)
    # A restart reloads retained operational evidence, rather than caching just
    # a Python object or recomputing the inventory at the first subsequent run.
    reloaded = ProviderInstallationVerificationV2.model_validate_json(verified.model_dump_json())
    deployment = replace(deployment, installation_verification=reloaded)

    def no_read(path):
        pytest.fail(f"run binding read installation bytes: {path}")

    monkeypatch.setattr(Path, "read_bytes", no_read)
    first = bind(provider, deployment)
    assert bind(provider, deployment) == first
    assert first.binding.environment_manifest_digest == verified.environment_manifest_digest


def test_manual_changes_require_explicit_reverification(installation):
    provider, deployment = installation
    verified = verify_provider_installation(provider, deployment)
    prepared = replace(deployment, installation_verification=verified)
    original = bind(provider, prepared)
    module = deployment.environment_path / ".venv/lib/site-packages/demo/runtime.py"
    module.write_bytes(b"operator modified this file")
    assert bind(provider, prepared) == original
    with pytest.raises(ProviderLocalRuntimeRefused, match="digest does not reproduce"):
        verify_provider_installation(provider, deployment)


@pytest.mark.parametrize("change", ["extra", "link", "wheel", "missing_record", "location"])
def test_verification_refuses_incomplete_or_mismatched_installation(installation, change):
    provider, deployment = installation
    verified = verify_provider_installation(provider, deployment)
    if change == "extra":
        (deployment.environment_path / "undeclared.py").write_bytes(b"extra")
    elif change == "link":
        link = deployment.interpreter_path.with_name("python3")
        link.unlink()
        link.symlink_to(deployment.distribution_path)
    elif change == "wheel":
        deployment.distribution_path.write_bytes(b"changed wheel")
    elif change == "missing_record":
        with pytest.raises(ProviderLocalRuntimeRefused, match="not been verified"):
            bind(provider, deployment)
        return
    else:
        moved = replace(
            deployment,
            installation_verification=verified,
            deployment_digest=digest(b"different deployment"),
        )
        with pytest.raises(ProviderLocalRuntimeRefused, match="does not match"):
            bind(provider, moved)
        return
    with pytest.raises(ProviderLocalRuntimeRefused):
        verify_provider_installation(provider, deployment)


def test_relocated_environment_preserves_verification_and_binding(installation, tmp_path):
    import shutil

    provider, deployment = installation
    verified = verify_provider_installation(provider, deployment)
    original = bind(provider, replace(deployment, installation_verification=verified))
    destination = tmp_path / "moved-state" / "environment"
    shutil.copytree(deployment.environment_path, destination, symlinks=True)
    moved = replace(
        deployment,
        environment_path=destination,
        installation_verification=verified,
        **{
            name: destination / getattr(deployment, name).relative_to(deployment.environment_path)
            for name in (
                "distribution_path",
                "lock_path",
                "environment_manifest_path",
                "interpreter_path",
            )
        },
    )
    assert bind(provider, moved).binding == original.binding
    assert verify_provider_installation(provider, moved) == verified


def test_old_verification_can_only_be_succeeded_with_identical_content(installation):
    provider, deployment = installation
    new = verify_provider_installation(provider, deployment)
    old = ProviderInstallationVerificationV1.model_validate(
        {
            **new.model_dump(exclude={"tag", "deployment_identity_digest"}),
            "deployment_identity_digest": _deployment_identity(deployment),
        }
    )
    assert bind(provider, replace(deployment, installation_verification=old))
    assert verification_format_upgrade(old, new)
    for field in (
        "distribution_digest",
        "lock_digest",
        "materialization_digest",
        "environment_manifest_digest",
    ):
        assert not verification_format_upgrade(
            old, new.model_copy(update={field: digest(b"different")})
        )
    assert not verification_format_upgrade(new, old)


def test_portable_identity_refuses_paths_outside_installation(installation, tmp_path):
    provider, deployment = installation
    verified = verify_provider_installation(provider, deployment)
    outside = tmp_path / "outside.whl"
    outside.write_bytes(deployment.distribution_path.read_bytes())
    with pytest.raises(ProviderLocalRuntimeRefused, match="escape"):
        bind(
            provider,
            replace(deployment, installation_verification=verified, distribution_path=outside),
        )


def test_v4_shared_runtime_verification_operator_reload_and_tampering(tmp_path: Path) -> None:
    import os

    from cruxible_core.providers.provider_local_runtime import _runtime_domain_digest
    from cruxible_core.runtime.provider_runtime import (
        ProviderDeploymentConfigV1,
        ProviderRuntimeOperator,
    )

    state_root = tmp_path.resolve() / "state"
    runtimes_dir = state_root / "provider-environments" / "runtimes"
    runtimes_dir.mkdir(parents=True, mode=0o700)
    os.chmod(runtimes_dir, 0o700)

    interp_bytes = _minimal_macho64(dylibs=("@executable_path/../lib/libpython3.12.dylib",))
    lib_bytes = _minimal_macho64()
    rt_files = [
        {"path": "bin/python3.12", "sha256": digest(interp_bytes)},
        {"path": "lib/libpython3.12.dylib", "sha256": digest(lib_bytes)},
    ]
    rt_digest = _runtime_domain_digest(
        "cruxible.provider.runtime.v1",
        {"interpreter": "bin/python3.12", "files": rt_files, "links": []},
    )
    rt_root = runtimes_dir / rt_digest.replace(":", "-")
    (rt_root / "bin").mkdir(parents=True)
    (rt_root / "lib").mkdir()
    (rt_root / "bin" / "python3.12").write_bytes(interp_bytes)
    (rt_root / "lib" / "libpython3.12.dylib").write_bytes(lib_bytes)
    os.chmod(rt_root / "bin" / "python3.12", 0o500)
    os.chmod(rt_root / "lib" / "libpython3.12.dylib", 0o400)
    os.chmod(rt_root / "bin", 0o500)
    os.chmod(rt_root / "lib", 0o500)
    os.chmod(rt_root, 0o500)

    env_root = (
        state_root / "provider-environments" / "raw-locks" / ("a" * 64) / ("sha256-" + "b" * 64)
    )
    (env_root / ".venv" / "bin").mkdir(parents=True)
    wheel = env_root / "provider.whl"
    wheel.write_bytes(b"retained wheel")
    lock = env_root / "uv.lock"
    lock.write_bytes(b"retained lock")
    for module in ("demo/runtime.py", "cruxible_provider_runtime/child.py"):
        mod_path = env_root / ".venv" / "lib" / "site-packages" / module
        mod_path.parent.mkdir(parents=True, exist_ok=True)
        mod_path.write_bytes(b"retained module")

    interp_link = env_root / ".venv" / "bin" / "python"
    rel_target = Path(
        os.path.relpath(rt_root / "bin" / "python3.12", interp_link.parent)
    ).as_posix()
    interp_link.symlink_to(rel_target)
    interp_link.with_name("python3").symlink_to("python")

    provider = package_provider()
    document = provider.runtime_artifact.model_dump(mode="json")
    document["distribution"]["sha256"] = digest(wheel.read_bytes())
    document["local_env"]["lock_sha256"] = digest(lock.read_bytes())
    payload = ProviderRuntimeArtifactPayload.model_validate(document)
    provider = Provider.model_validate(
        {
            **provider.model_dump(mode="json"),
            "runtime_artifact": payload,
            "implementations": provider_expected_implementation_records(payload),
        }
    )
    seal_path = env_root / "execution-seal.json"
    seal_path.write_bytes(
        canonical_bytes(
            {
                "tag": "cruxible.provider.seal.v4",
                "materialization_digest": payload.local_env.materialization_digests[
                    "linux-cp311+engine"
                ],
                "lock_sha256": payload.local_env.lock_sha256,
                "installed_distributions": {
                    payload.distribution.name: payload.distribution.version,
                    "cruxible-provider-runtime": "0.2.0",
                },
                "files": [
                    {"path": p.relative_to(env_root).as_posix(), "sha256": digest(p.read_bytes())}
                    for p in sorted(
                        env_root.rglob("*"),
                        key=lambda p: p.relative_to(env_root).as_posix().encode(),
                    )
                    if p.is_file() and not p.is_symlink()
                ],
                "links": [{"path": ".venv/bin/python3", "target": "python"}],
                "runtime": {
                    "digest": rt_digest,
                    "interpreter": "bin/python3.12",
                    "link_path": ".venv/bin/python",
                    "target": rel_target,
                    "files": rt_files,
                    "links": [],
                },
            }
        )
    )
    deployment = LocalProviderDeploymentV1(
        deployment_digest=digest(b"v4-deployment"),
        distribution_path=wheel,
        lock_path=lock,
        environment_path=env_root,
        environment_manifest_path=seal_path,
        environment_pin_key="linux-cp311+engine",
        interpreter_path=interp_link,
        provider_runtime_version="0.2.0",
    )

    try:
        # Missing shared_runtime_dir must fail closed for v4 seals.
        with pytest.raises(ProviderLocalRuntimeRefused, match="shared_runtime_dir"):
            verify_provider_installation(provider, deployment)

        verified = verify_provider_installation(
            provider, deployment, shared_runtime_dir=runtimes_dir
        )
        assert isinstance(verified, ProviderInstallationVerificationV3)

        # Operator reload must preserve the .venv/bin/python symlink leaf (not resolve it).
        operator = ProviderRuntimeOperator(state_root)
        configured = ProviderDeploymentConfigV1.model_validate(
            {
                "deployment_digest": deployment.deployment_digest,
                "distribution_path": str(wheel.relative_to(state_root)),
                "lock_path": str(lock.relative_to(state_root)),
                "environment_path": str(env_root.relative_to(state_root)),
                "environment_manifest_path": str(seal_path.relative_to(state_root)),
                "environment_pin_key": deployment.environment_pin_key,
                "interpreter_path": str(interp_link.relative_to(state_root)),
                "provider_runtime_version": deployment.provider_runtime_version,
                "installation_verification": verified.model_dump(mode="json"),
            }
        )
        reloaded = operator._deployment(configured)  # noqa: SLF001
        assert reloaded.interpreter_path.is_symlink()
        assert reloaded.interpreter_path == interp_link
        assert bind(provider, reloaded).interpreter_path == interp_link
        assert (
            verify_provider_installation(provider, reloaded, shared_runtime_dir=runtimes_dir)
            == verified
        )

        # Tampering with a second external symlink inside .venv must refuse.
        rogue = env_root / ".venv" / "bin" / "rogue"
        rogue.symlink_to(rel_target)
        with pytest.raises(ProviderLocalRuntimeRefused, match="escapes"):
            verify_provider_installation(provider, reloaded, shared_runtime_dir=runtimes_dir)
        rogue.unlink()

        # Relaxed permissions in shared runtime must refuse.
        os.chmod(rt_root / "lib", 0o700)
        os.chmod(rt_root / "lib" / "libpython3.12.dylib", 0o644)
        os.chmod(rt_root / "lib", 0o500)
        with pytest.raises(ProviderLocalRuntimeRefused, match="permissions differ"):
            verify_provider_installation(provider, reloaded, shared_runtime_dir=runtimes_dir)

        # Byte tampering in shared runtime must report digest mismatch (before permissions).
        os.chmod(rt_root / "lib", 0o700)
        os.chmod(rt_root / "lib" / "libpython3.12.dylib", 0o600)
        (rt_root / "lib" / "libpython3.12.dylib").write_bytes(b"corrupted-libpython")
        os.chmod(rt_root / "lib" / "libpython3.12.dylib", 0o400)
        os.chmod(rt_root / "lib", 0o500)
        with pytest.raises(ProviderLocalRuntimeRefused, match="digest does not reproduce"):
            verify_provider_installation(provider, reloaded, shared_runtime_dir=runtimes_dir)
    finally:
        # Restore writable permissions so pytest tmp_path cleanup succeeds cleanly.
        for d in (rt_root / "bin", rt_root / "lib", rt_root):
            if d.exists():
                os.chmod(d, 0o700)


def test_v4_reloaded_venv_symlink_preserves_pyvenv_sys_prefix(tmp_path: Path) -> None:
    import os
    import subprocess
    import sys

    runtime_store = pytest.importorskip("cruxible_provider_runtime.runtime_store")
    from cruxible_core.runtime.provider_runtime import (
        ProviderDeploymentConfigV1,
        ProviderRuntimeOperator,
    )

    state_root = tmp_path.resolve() / "state"
    runtimes_dir = state_root / "provider-environments" / "runtimes"
    rt_root, record = runtime_store.ensure_shared_runtime(Path(sys.executable), runtimes_dir)
    try:
        env_root = (
            state_root / "provider-environments" / "raw-locks" / ("c" * 64) / ("sha256-" + "d" * 64)
        )
        venv_root = env_root / ".venv"
        (venv_root / "bin").mkdir(parents=True)
        (venv_root / "pyvenv.cfg").write_text(
            f"home = {Path(sys.executable).resolve().parent}\n"
            "include-system-site-packages = false\n",
            encoding="utf-8",
        )
        (env_root / "provider.whl").write_bytes(b"whl")
        (env_root / "uv.lock").write_bytes(b"lock")
        (env_root / "execution-seal.json").write_bytes(b"{}")
        interp_link = venv_root / "bin" / "python"
        rel_target = Path(
            os.path.relpath(rt_root / record.interpreter, interp_link.parent)
        ).as_posix()
        interp_link.symlink_to(rel_target)

        operator = ProviderRuntimeOperator(state_root)
        configured = ProviderDeploymentConfigV1.model_validate(
            {
                "deployment_digest": digest(b"spawn-check"),
                "distribution_path": str((env_root / "provider.whl").relative_to(state_root)),
                "lock_path": str((env_root / "uv.lock").relative_to(state_root)),
                "environment_path": str(env_root.relative_to(state_root)),
                "environment_manifest_path": str(
                    (env_root / "execution-seal.json").relative_to(state_root)
                ),
                "environment_pin_key": "darwin-arm64-cp312",
                "interpreter_path": str(interp_link.relative_to(state_root)),
                "provider_runtime_version": "0.6.0",
            }
        )
        reloaded = operator._deployment(configured)  # noqa: SLF001
        assert reloaded.interpreter_path == interp_link
        assert reloaded.interpreter_path.is_symlink()

        proc = subprocess.run(
            [str(reloaded.interpreter_path), "-c", "import sys; print(sys.prefix)"],
            capture_output=True,
            text=True,
            check=False,
        )
        if (
            proc.returncode != 0
            and "sys.base_prefix = '/install'" in proc.stderr
            and "No module named 'encodings'" in proc.stderr
        ):
            # A relocated standalone build cannot start through the v4 link.
            # Require Core to select v3 and verify the copied interpreter starts
            # in this same venv, retaining the deployment path across reload.
            import shutil

            from cruxible_core.providers.package_materialization import _shared_runtime_dir

            assert _shared_runtime_dir(state_root / "provider-environments") is None
            executable = Path(sys.executable).resolve()
            interp_link.unlink()
            shutil.copy2(executable, interp_link)
            for library in (executable.parent.parent / "lib").glob("libpython*"):
                if library.is_file():
                    (venv_root / "lib").mkdir(exist_ok=True)
                    shutil.copy2(library.resolve(), venv_root / "lib" / library.name)
            proc = subprocess.run(
                [
                    str(operator._deployment(configured).interpreter_path),
                    "-c",
                    "import sys; print(sys.prefix)",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
        assert proc.returncode == 0, (
            f"rc={proc.returncode}\nstdout={proc.stdout!r}\nstderr={proc.stderr!r}"
        )
        assert Path(proc.stdout.strip()).resolve() == venv_root.resolve()
    finally:
        runtime_store.rmtree_readonly(rt_root)


def test_internal_symlink_checks_intermediate_dir_symlink_before_dotdot(
    installation, tmp_path: Path
) -> None:
    """R1: component-wise symlink resolution catches dir_link/sub/../outside escapes."""
    provider, deployment = installation
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    outside_secret = outside_dir / "secret.txt"
    outside_secret.write_bytes(b"secret")

    root = deployment.environment_path
    # dir_link -> .. (escapes root as soon as dir_link is expanded, before sub/.. collapses)
    dir_link = root / "dir_link"
    dir_link.symlink_to("..")
    escape_link = root / "escape_link"
    escape_link.symlink_to("dir_link/sub/../outside/secret.txt")

    with pytest.raises(ProviderLocalRuntimeRefused, match="escapes"):
        verify_provider_installation(provider, deployment)


@pytest.mark.parametrize(
    ("interp_bytes", "match"),
    [
        (b"not-a-macho-or-elf", "unrecognized executable header"),
        (
            _minimal_macho64(dylibs=("/opt/evil/libpython3.12.dylib",)),
            "outside the shared runtime",
        ),
    ],
)
def test_v4_shared_runtime_refuses_unverified_or_external_loader_deps(
    tmp_path: Path, interp_bytes: bytes, match: str
) -> None:
    """R2: core v4 verification checks Mach-O/ELF binary format and libpython loader closure."""
    import os

    from cruxible_core.providers.provider_local_runtime import _runtime_domain_digest

    state_root = tmp_path.resolve() / "state"
    runtimes_dir = state_root / "provider-environments" / "runtimes"
    runtimes_dir.mkdir(parents=True, mode=0o700)
    os.chmod(runtimes_dir, 0o700)

    lib_bytes = _minimal_macho64()
    rt_files = [
        {"path": "bin/python3.12", "sha256": digest(interp_bytes)},
        {"path": "lib/libpython3.12.dylib", "sha256": digest(lib_bytes)},
    ]
    rt_digest = _runtime_domain_digest(
        "cruxible.provider.runtime.v1",
        {"interpreter": "bin/python3.12", "files": rt_files, "links": []},
    )
    rt_root = runtimes_dir / rt_digest.replace(":", "-")
    (rt_root / "bin").mkdir(parents=True)
    (rt_root / "lib").mkdir()
    (rt_root / "bin" / "python3.12").write_bytes(interp_bytes)
    (rt_root / "lib" / "libpython3.12.dylib").write_bytes(lib_bytes)
    os.chmod(rt_root / "bin" / "python3.12", 0o500)
    os.chmod(rt_root / "lib" / "libpython3.12.dylib", 0o400)
    os.chmod(rt_root / "bin", 0o500)
    os.chmod(rt_root / "lib", 0o500)
    os.chmod(rt_root, 0o500)

    env_root = state_root / "provider-environments" / "env"
    (env_root / ".venv" / "bin").mkdir(parents=True)
    wheel = env_root / "provider.whl"
    wheel.write_bytes(b"retained wheel")
    lock = env_root / "uv.lock"
    lock.write_bytes(b"retained lock")
    for module in ("demo/runtime.py", "cruxible_provider_runtime/child.py"):
        mod_path = env_root / ".venv" / "lib" / "site-packages" / module
        mod_path.parent.mkdir(parents=True, exist_ok=True)
        mod_path.write_bytes(b"retained module")

    interp_link = env_root / ".venv" / "bin" / "python"
    rel_target = Path(
        os.path.relpath(rt_root / "bin" / "python3.12", interp_link.parent)
    ).as_posix()
    interp_link.symlink_to(rel_target)

    provider = package_provider()
    document = provider.runtime_artifact.model_dump(mode="json")
    document["distribution"]["sha256"] = digest(wheel.read_bytes())
    document["local_env"]["lock_sha256"] = digest(lock.read_bytes())
    payload = ProviderRuntimeArtifactPayload.model_validate(document)
    provider = Provider.model_validate(
        {
            **provider.model_dump(mode="json"),
            "runtime_artifact": payload,
            "implementations": provider_expected_implementation_records(payload),
        }
    )
    seal_path = env_root / "execution-seal.json"
    seal_path.write_bytes(
        canonical_bytes(
            {
                "tag": "cruxible.provider.seal.v4",
                "materialization_digest": payload.local_env.materialization_digests[
                    "linux-cp311+engine"
                ],
                "lock_sha256": payload.local_env.lock_sha256,
                "installed_distributions": {
                    payload.distribution.name: payload.distribution.version,
                    "cruxible-provider-runtime": "0.2.0",
                },
                "files": [
                    {"path": p.relative_to(env_root).as_posix(), "sha256": digest(p.read_bytes())}
                    for p in sorted(
                        env_root.rglob("*"),
                        key=lambda p: p.relative_to(env_root).as_posix().encode(),
                    )
                    if p.is_file() and not p.is_symlink()
                ],
                "links": [],
                "runtime": {
                    "digest": rt_digest,
                    "interpreter": "bin/python3.12",
                    "link_path": ".venv/bin/python",
                    "target": rel_target,
                    "files": rt_files,
                    "links": [],
                },
            }
        )
    )
    deployment = LocalProviderDeploymentV1(
        deployment_digest=digest(b"v4-bad-loader"),
        distribution_path=wheel,
        lock_path=lock,
        environment_path=env_root,
        environment_manifest_path=seal_path,
        environment_pin_key="linux-cp311+engine",
        interpreter_path=interp_link,
        provider_runtime_version="0.2.0",
    )
    try:
        with pytest.raises(ProviderLocalRuntimeRefused, match=match):
            verify_provider_installation(provider, deployment, shared_runtime_dir=runtimes_dir)
    finally:
        for d in (rt_root / "bin", rt_root / "lib", rt_root):
            if d.exists():
                os.chmod(d, 0o700)


def test_v3_internal_alias_interpreter_preserves_v2_identity_digest(installation) -> None:
    """R3: unchanged v3 deployment with .venv/bin/python3 -> python alias keeps exact V2 digest."""
    provider, deployment = installation
    alias_interpreter = deployment.interpreter_path.with_name("python3")
    assert alias_interpreter.is_symlink()
    aliased = replace(deployment, interpreter_path=alias_interpreter)

    # Pre-0.7.0 V2 identity hashed the resolved relative interpreter (.venv/bin/python).
    legacy_v2_digest = _portable_deployment_identity(deployment)
    assert _portable_deployment_identity(aliased) == legacy_v2_digest

    verified = verify_provider_installation(provider, aliased)
    assert isinstance(verified, ProviderInstallationVerificationV2)
    assert verified.deployment_identity_digest == legacy_v2_digest
    assert bind(provider, replace(aliased, installation_verification=verified))


def test_v4_loader_layout_follows_sealed_directory_symlink_alias(tmp_path: Path) -> None:
    """R2: Mach-O dependency via sealed directory alias lib64 -> lib resolves inside runtime."""
    from cruxible_core.providers.runtime_binary_layout import verify_shared_runtime_binary_layout

    rt_root = tmp_path / "rt"
    (rt_root / "bin").mkdir(parents=True)
    (rt_root / "lib").mkdir()
    interp = rt_root / "bin" / "python3.12"
    lib = rt_root / "lib" / "libpython3.12.dylib"
    interp.write_bytes(_minimal_macho64(dylibs=("@executable_path/../lib64/libpython3.12.dylib",)))
    lib.write_bytes(_minimal_macho64())

    verify_shared_runtime_binary_layout(
        {"bin/python3.12": interp, "lib/libpython3.12.dylib": lib},
        interpreter="bin/python3.12",
        files={"bin/python3.12", "lib/libpython3.12.dylib"},
        links={"lib64": "lib"},
    )
