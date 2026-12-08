"""Installation authority and request failures stay ahead of executable work."""

import contextlib
from pathlib import Path

import pytest

from cruxible_core.runtime.permissions import reset_permissions


def test_install_requires_admin_before_preparation(playbill_http, monkeypatch):
    from cruxible_core.runtime import playbill_api

    http, instance_id, _ = playbill_http
    monkeypatch.setenv("CRUXIBLE_MODE", "governed_write")
    reset_permissions()
    monkeypatch.setattr(
        playbill_api, "service_install_provider", lambda *a, **kw: pytest.fail("prepared code")
    )
    response = http.post(f"/api/v1/{instance_id}/providers/install", json={"package": "example"})
    assert response.status_code == 403, response.text
    reset_permissions()


@pytest.mark.parametrize(
    "payload",
    [
        {"package": "../local"},
        {
            "wheel": {"filename": "../x.whl", "digest": "sha256:" + "a" * 64},
            "lock_digest": "sha256:" + "b" * 64,
        },
        {"package": "example", "lock_digest": "sha256:" + "b" * 64},
        {"package": "example", "environment_path": "/not-a-daemon-path"},
    ],
)
def test_install_rejects_paths_and_mixed_sources(playbill_http, payload):
    http, instance_id, _ = playbill_http
    response = http.post(f"/api/v1/{instance_id}/providers/install", json=payload)
    assert response.status_code == 422, response.text


def test_empty_catalog_does_not_require_toolchain(playbill_http, monkeypatch):
    from cruxible_core.service.procedures import provider_installation

    monkeypatch.setattr(provider_installation, "toolchain", lambda *a: pytest.fail("toolchain"))
    http, instance_id, _ = playbill_http
    response = http.get(f"/api/v1/{instance_id}/providers")
    assert response.status_code == 200
    assert response.json()["packages"] == []
    assert "built wheels can still be transferred" in response.json()["detail"]


def test_an_install_preview_resolves_the_package_and_writes_nothing(
    playbill_http, monkeypatch, tmp_path
):
    """R12: preparing a package is itself a write, so the preview stops before it."""

    from cruxible_core.providers.package_index import IndexRelease
    from cruxible_core.runtime.playbill_manager import get_playbill_manager
    from cruxible_core.service.procedures import provider_installation as service
    from tests.support.store_snapshot import assert_writes_nothing

    http, instance_id, _ = playbill_http
    get_playbill_manager().consumer_runner.close()
    release = IndexRelease(
        name="example-provider",
        version="1.0.0",
        filename="example_provider-1.0.0-py3-none-any.whl",
        url="https://index.example/example_provider-1.0.0-py3-none-any.whl",
        sha256="0" * 64,
        index_url="https://index.example/simple",
    )
    monkeypatch.setattr(service, "find_release", lambda *args, **kwargs: release)
    # The provider toolchain is not installed in this test environment; the
    # preview refuses without it exactly as an install does.
    monkeypatch.setattr(service, "package_preparation_errors", contextlib.nullcontext)
    monkeypatch.setattr(service, "_source_files", lambda *a: pytest.fail("preview fetched"))
    url = f"/api/v1/{instance_id}/providers/install"

    response = assert_writes_nothing(
        [tmp_path],
        lambda: http.post(url, json={"package": "example-provider", "dry_run": True}),
        warm=lambda: http.get(f"/api/v1/{instance_id}/head"),
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["status"], body["installed"], body["registered"]) == (
        "would_install",
        False,
        False,
    )
    assert "would fetch and build example-provider" in body["detail"]
    # F-007, the v1 exception (r12-scope-1001): the preview is labelled as
    # validation only, names what it did not run, and carries its coordinate.
    assert body["preview_scope"] == "validation_only"
    assert body["not_run"] == ["package_preparation", "deployment_readiness", "registration"]
    head = http.get(f"/api/v1/{instance_id}/head").json()
    assert body["coordinate"]["git_oid"] == head["coordinate"]["git_oid"]


def test_uv_comes_from_the_packaged_binary_then_path_or_refuses_by_name(monkeypatch):
    """C1/1d: uv is a cruxible-core dependency; without it the refusal says so."""

    import sys
    import types

    from cruxible_core.providers import package_materialization as materialization

    packaged = types.ModuleType("uv")
    packaged.find_uv_bin = lambda: "/venv/bin/uv"  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "uv", packaged)
    monkeypatch.setattr(materialization.shutil, "which", lambda name: pytest.fail("PATH read"))
    assert materialization.uv_executable() == "/venv/bin/uv"

    monkeypatch.setitem(sys.modules, "uv", None)  # the package is not installed
    monkeypatch.setattr(materialization.shutil, "which", lambda name: "/usr/local/bin/" + name)
    assert materialization.uv_executable() == "/usr/local/bin/uv"

    monkeypatch.setattr(materialization.shutil, "which", lambda name: None)
    with pytest.raises(materialization.ProviderUvMissing) as refused:
        materialization.uv_executable()
    assert refused.value.error_code == "cruxible.provider.uv_missing"
    assert str(refused.value).startswith("cruxible.provider.uv_missing: ")
    assert "reinstall cruxible-core" in str(refused.value)


def test_a_preparation_refusal_keeps_the_runtimes_message(monkeypatch):
    """1d: the code alone does not say which artifact or why; the message does."""

    import types

    from cruxible_core.errors import ConfigError
    from cruxible_core.providers import package_materialization as materialization

    class RefusalError(Exception):
        def __init__(self, code: str, message: str) -> None:
            super().__init__(message)
            self.code = code
            self.refusal = types.SimpleNamespace(code=code, message=message)

    errors = types.SimpleNamespace(RefusalError=RefusalError)
    monkeypatch.setattr(materialization, "toolchain", lambda module: errors)

    with pytest.raises(ConfigError) as refused:
        with materialization.package_preparation_errors():
            raise RefusalError(
                "artifact_hash_mismatch",
                "https://ci:token@index.example/simple/x.whl does not match the lock" + "!" * 2000,
            )
    message = str(refused.value)
    assert message.startswith(
        "Provider preparation refused: artifact_hash_mismatch: "
        "https://index.example/simple/x.whl does not match the lock"
    )
    assert "token" not in message
    assert len(message) < 1200


def test_offline_artifact_transport_blocks_network_and_allows_local_custody(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cruxible_core.errors import RequestRefusedError
    from cruxible_core.providers import package_materialization as materialization

    monkeypatch.setattr(
        materialization.httpx,
        "stream",
        lambda *args, **kwargs: pytest.fail("offline transport attempted network fetch"),
    )
    local_file = tmp_path / "pyyaml-6.0.3-cp313-cp313-macosx_11_0_arm64.whl"
    local_file.write_bytes(b"wheel-bytes")

    url = "https://files.pythonhosted.org/packages/pyyaml-6.0.3-cp313-cp313-macosx_11_0_arm64.whl"
    transport = materialization.ArtifactTransport(
        tmp_path,
        offline=True,
        offline_context={
            url: materialization.OfflineArtifactContext(
                package="pyyaml",
                version="6.0.3",
                lock_entry=(
                    "pyyaml-6.0.3-cp313-cp313-macosx_11_0_arm64.whl "
                    "(source=registry=https://pypi.org/simple)"
                ),
            )
        },
        supplied_wheels=("cruxible_provider_runtime-0.6.0-py3-none-any.whl",),
    )
    assert transport.get(local_file.as_uri()).body == b"wheel-bytes"
    with pytest.raises(RequestRefusedError) as refused:
        transport.get(url)
    assert refused.value.error_code == "cruxible.provider.offline_artifact_missing"
    detail = str(refused.value)
    assert "pyyaml==6.0.3" in detail
    assert "registry=https://pypi.org/simple" in detail
    assert "cruxible_provider_runtime-0.6.0-py3-none-any.whl" in detail
    assert "--dependency" in detail

    multi_refusal = materialization._offline_artifact_refusal(
        contexts=(
            materialization.OfflineArtifactContext(
                package="pyyaml",
                version="6.0.3",
                lock_entry="source=registry=https://pypi.org/simple",
            ),
            materialization.OfflineArtifactContext(
                package="packaging",
                version="26.0",
                lock_entry="source=path=wheels/packaging-26.0-py3-none-any.whl",
            ),
        ),
        supplied_wheels=("cruxible_provider_runtime-0.6.0-py3-none-any.whl",),
    )
    assert multi_refusal.error_code == "cruxible.provider.offline_artifact_missing"
    multi_detail = str(multi_refusal)
    assert "2 missing or incompatible locked distributions" in multi_detail
    assert "packaging==26.0" in multi_detail
    assert "pyyaml==6.0.3" in multi_detail
    assert "cruxible_provider_runtime-0.6.0-py3-none-any.whl" in multi_detail


def test_offline_install_by_name_skips_remote_index_when_local_file_index_is_configured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Offline install-by-name skips remote URLs when a local file: index is configured."""

    import types
    from typing import Any

    from cruxible_client.contracts.provider_installation import ProviderInstallRequest
    from cruxible_core.service.procedures import provider_installation as service_mod

    local_index = (tmp_path / "local-index").resolve()
    local_index.mkdir()
    remote_url = "https://pypi.example/simple"
    local_url = local_index.as_uri()
    seen: list[tuple[tuple[str, ...], bool]] = []

    class _StopAfterIndexSelection(RuntimeError):
        pass

    def fake_find_release(
        index_urls: tuple[str, ...],
        package: str,
        version: str | None,
        transport: Any,
    ) -> Any:
        seen.append((tuple(index_urls), bool(transport.offline)))
        raise _StopAfterIndexSelection("captured")

    monkeypatch.setattr(service_mod, "find_release", fake_find_release)

    fake_instance = types.SimpleNamespace(require_writable=lambda: None)
    operator = types.SimpleNamespace(
        config=types.SimpleNamespace(
            provider_repository=None,
            provider_index_urls=(remote_url, local_url),
        )
    )
    with pytest.raises(_StopAfterIndexSelection):
        service_mod.service_install_provider(
            fake_instance,  # type: ignore[arg-type]
            operator=operator,  # type: ignore[arg-type]
            request=ProviderInstallRequest(package="demo-provider", offline=True),
            actor_id="owner",
            timestamp="2026-12-03T12:00:00Z",
        )
    assert seen == [((local_url,), True)]

    # When only remote indexes are configured, offline install keeps them so transport refuses.
    seen.clear()
    remote_only_operator = types.SimpleNamespace(
        config=types.SimpleNamespace(
            provider_repository=None,
            provider_index_urls=(remote_url,),
        )
    )
    with pytest.raises(_StopAfterIndexSelection):
        service_mod.service_install_provider(
            fake_instance,  # type: ignore[arg-type]
            operator=remote_only_operator,  # type: ignore[arg-type]
            request=ProviderInstallRequest(package="demo-provider", offline=True),
            actor_id="owner",
            timestamp="2026-12-03T12:00:00Z",
        )
    assert seen == [((remote_url,), True)]
