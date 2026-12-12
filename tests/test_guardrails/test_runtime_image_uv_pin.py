"""Guardrails pinning uv in the hosted runtime container image."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
RUNTIME_DOCKERFILE = REPO_ROOT / "deploy" / "runtime" / "Dockerfile"
UV_LOCK = REPO_ROOT / "uv.lock"


def _locked_uv_version() -> str:
    lock = tomllib.loads(UV_LOCK.read_text(encoding="utf-8"))
    for package in lock.get("package", ()):
        if package.get("name") == "uv":
            version = package.get("version")
            assert isinstance(version, str) and version
            return version
    raise AssertionError("uv package entry not found in uv.lock")


def test_runtime_dockerfile_pins_uv_in_lockstep_with_uv_lock() -> None:
    dockerfile = RUNTIME_DOCKERFILE.read_text(encoding="utf-8")
    locked_version = _locked_uv_version()

    stage_match = re.search(
        r"^FROM\s+ghcr\.io/astral-sh/uv:([0-9]+\.[0-9]+\.[0-9]+)\s+AS\s+uv\s*$",
        dockerfile,
        flags=re.MULTILINE,
    )
    assert stage_match is not None, (
        "deploy/runtime/Dockerfile must declare a pinned "
        "`FROM ghcr.io/astral-sh/uv:<ver> AS uv` stage"
    )
    pinned_version = stage_match.group(1)
    assert pinned_version == locked_version, (
        f"Dockerfile uv stage ({pinned_version}) must match uv.lock ({locked_version})"
    )

    _, _, runtime_stage = dockerfile.partition("AS runtime")
    assert runtime_stage, "runtime stage not found in deploy/runtime/Dockerfile"
    assert "COPY --from=uv --chown=root:root /uv /usr/local/bin/uv" in runtime_stage
    assert "/usr/local/bin/uv" in runtime_stage
    assert "uv --version" in runtime_stage
    assert "/usr/local/bin/uv --version" in runtime_stage


def test_runtime_image_docker_test_asserts_locked_uv_version() -> None:
    locked_version = _locked_uv_version()
    test_source = (REPO_ROOT / "tests" / "test_image" / "test_runtime_image.py").read_text(
        encoding="utf-8"
    )
    assert f"uv {locked_version} " in test_source
