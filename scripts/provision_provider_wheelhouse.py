"""Provision the complete target-compatible locked wheelhouse for offline provider publish tests.

Resolves and downloads (or builds from ``CRUXIBLE_PROVIDERS_CHECKOUT``) the exact
target-compatible runtime closure and build-backend closure for the current Python
interpreter and platform so CI and offline acceptance tests never depend on an
ad-hoc subset of wheels.

Layout written under ``--out``:

    runtime/      cruxible-provider-runtime wheel
    deps/         complete target-compatible locked runtime dependency closure
    build/        complete target-compatible locked build-backend closure (excluding deps/)
    manifest.json environment id, filenames, and locked registry package rows
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from packaging.markers import default_environment
from packaging.tags import sys_tags
from packaging.utils import canonicalize_name, parse_wheel_filename

from cruxible_core.cli.provider_publish import BUILD_BACKEND
from cruxible_core.providers.package_materialization import ArtifactTransport, uv_executable

REPO_ROOT = Path(__file__).resolve().parents[1]
WHEELHOUSE_ENV = "CRUXIBLE_OFFLINE_WHEELHOUSE"


@dataclass(frozen=True)
class ProvisionedWheelhouse:
    root: Path
    marker_environment_id: str
    runtime_wheel: Path
    runtime_deps: tuple[Path, ...]
    build_deps: tuple[Path, ...]
    registry_packages: dict[str, dict[str, Any]]

    @property
    def closure_wheels(self) -> tuple[Path, ...]:
        return (self.runtime_wheel, *self.runtime_deps, *self.build_deps)


def current_marker_environment() -> Any:
    from cruxible_provider_runtime import resolution

    return resolution.MarkerEnvironment(
        id=(
            f"{sys.platform}-{platform.machine().lower()}"
            f"-cp{sys.version_info.major}{sys.version_info.minor}"
        ),
        markers={str(key): str(value) for key, value in default_environment().items()},
        tags=tuple(str(tag) for tag in sys_tags()),
    )


_FETCH_MAX_ATTEMPTS = 4
_FETCH_BACKOFF_BASE_SECONDS = 0.5


def _is_transient_fetch_error(exc: BaseException) -> bool:
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code == 429 or exc.response.status_code >= 500
    return isinstance(exc, (httpx.TransportError, OSError))


def _fetch_artifact(
    fetcher: Any,
    dist: Any,
    target: Path,
    *,
    max_attempts: int = _FETCH_MAX_ATTEMPTS,
    backoff_base_seconds: float = _FETCH_BACKOFF_BASE_SECONDS,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    if target.is_file():
        return
    for attempt in range(1, max_attempts + 1):
        try:
            data = fetcher.fetch(dist)
            break
        except Exception as exc:
            if attempt >= max_attempts or not _is_transient_fetch_error(exc):
                raise
            sleep(backoff_base_seconds * (2 ** (attempt - 1)))
    target.write_bytes(data)


def provision_wheelhouse(
    out_dir: Path,
    *,
    providers_checkout: Path | None = None,
    build_backend: str = BUILD_BACKEND,
    repo_root: Path = REPO_ROOT,
) -> ProvisionedWheelhouse:
    """Provision the complete target-compatible locked wheelhouse under ``out_dir``."""

    from cruxible_provider_runtime import index, resolution
    from cruxible_provider_runtime import wheels as rt_wheels

    env = current_marker_environment()
    fetcher = index.ArtifactFetcher(
        index.IndexConfig(index_urls=("https://files.pythonhosted.org/",)),
        ArtifactTransport(),
    )
    uv = uv_executable()

    out_dir = out_dir.resolve()
    runtime_dir = out_dir / "runtime"
    deps_dir = out_dir / "deps"
    build_dir = out_dir / "build"
    for folder in (runtime_dir, deps_dir, build_dir):
        folder.mkdir(parents=True, exist_ok=True)

    if providers_checkout is not None:
        checkout = providers_checkout.resolve()
        subprocess.run(
            [
                uv,
                "build",
                "--wheel",
                "--out-dir",
                str(runtime_dir),
                str(checkout / "packages/cruxible-provider-runtime"),
            ],
            check=True,
            capture_output=True,
        )
        runtime_wheel = next(runtime_dir.glob("cruxible_provider_runtime-*.whl"))
        source_lock = resolution.load_uv_lock(checkout / "packages/cruxible-provider-noop/uv.lock")
        resolved_runtime = resolution.resolve(
            source_lock,
            "cruxible-provider-noop",
            env,
            local_wheels={"cruxible-provider-runtime": rt_wheels.wheel_pin(runtime_wheel)},
        )
    else:
        source_lock = resolution.load_uv_lock(repo_root / "uv.lock")
        runtime_pkg = next(
            row for row in source_lock.packages if row["name"] == "cruxible-provider-runtime"
        )
        runtime_dist = resolution._pick_artifact(runtime_pkg, env)
        if runtime_dist is None:
            raise RuntimeError(
                f"no compatible cruxible-provider-runtime wheel in uv.lock for {env.id}"
            )
        runtime_wheel = runtime_dir / runtime_dist.filename
        _fetch_artifact(fetcher, runtime_dist, runtime_wheel)
        resolved_runtime = resolution.resolve(source_lock, "cruxible-provider-runtime", env)

    runtime_deps: list[Path] = []
    registry_packages: dict[str, dict[str, Any]] = {}
    rows_by_name: dict[str, list[dict[str, Any]]] = {}
    for row in source_lock.packages:
        rows_by_name.setdefault(canonicalize_name(str(row["name"])), []).append(dict(row))

    for dist in resolved_runtime.distributions:
        pkg_name = canonicalize_name(dist.name)
        if pkg_name == "cruxible-provider-runtime":
            continue
        target = deps_dir / dist.filename
        _fetch_artifact(fetcher, dist, target)
        runtime_deps.append(target)
        for row in rows_by_name.get(pkg_name, ()):
            if str(row.get("version")) == dist.version and "registry" in (row.get("source") or {}):
                registry_packages[pkg_name] = row
                break

    runtime_dep_names = {
        canonicalize_name(parse_wheel_filename(path.name)[0]) for path in runtime_deps
    }
    build_deps: list[Path] = []
    with tempfile.TemporaryDirectory(prefix="cruxible-build-backend-lock-") as scratch:
        build_project = Path(scratch) / "build-backend-lock"
        build_project.mkdir()
        (build_project / "pyproject.toml").write_text(
            '[project]\nname = "build-backend-probe"\nversion = "0.1.0"\n'
            f'requires-python = ">=3.11"\ndependencies = [{json.dumps(build_backend)}]\n',
            encoding="utf-8",
        )
        subprocess.run([uv, "lock"], cwd=build_project, check=True, capture_output=True)
        build_lock = resolution.load_uv_lock(build_project / "uv.lock")
        resolved_build = resolution.resolve(build_lock, "build-backend-probe", env)
        for dist in resolved_build.distributions:
            if canonicalize_name(dist.name) in runtime_dep_names:
                continue
            target = build_dir / dist.filename
            _fetch_artifact(fetcher, dist, target)
            build_deps.append(target)

    sorted_runtime_deps = tuple(sorted(runtime_deps, key=lambda item: item.name))
    sorted_build_deps = tuple(sorted(build_deps, key=lambda item: item.name))
    manifest = {
        "marker_environment_id": env.id,
        "build_backend": build_backend,
        "runtime_wheel": runtime_wheel.name,
        "runtime_deps": [item.name for item in sorted_runtime_deps],
        "build_deps": [item.name for item in sorted_build_deps],
        "registry_packages": registry_packages,
    }
    (out_dir / "manifest.json").write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return ProvisionedWheelhouse(
        root=out_dir,
        marker_environment_id=env.id,
        runtime_wheel=runtime_wheel,
        runtime_deps=sorted_runtime_deps,
        build_deps=sorted_build_deps,
        registry_packages=registry_packages,
    )


def load_provisioned_wheelhouse(
    root: Path,
    *,
    expected_env_id: str | None = None,
    expected_build_backend: str = BUILD_BACKEND,
) -> ProvisionedWheelhouse | None:
    """Load and verify a previously provisioned wheelhouse for the current environment."""

    manifest_path = root / "manifest.json"
    if not manifest_path.is_file():
        return None
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    env_id = expected_env_id or current_marker_environment().id
    if manifest.get("marker_environment_id") != env_id:
        return None
    if manifest.get("build_backend") != expected_build_backend:
        return None
    runtime_wheel = root / "runtime" / str(manifest["runtime_wheel"])
    runtime_deps = tuple(root / "deps" / str(name) for name in manifest.get("runtime_deps", ()))
    build_deps = tuple(root / "build" / str(name) for name in manifest.get("build_deps", ()))
    if not runtime_wheel.is_file():
        return None
    if not runtime_deps or not build_deps:
        return None
    if any(not path.is_file() for path in (*runtime_deps, *build_deps)):
        return None
    return ProvisionedWheelhouse(
        root=root.resolve(),
        marker_environment_id=env_id,
        runtime_wheel=runtime_wheel,
        runtime_deps=runtime_deps,
        build_deps=build_deps,
        registry_packages=dict(manifest.get("registry_packages") or {}),
    )


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Provision the complete target-compatible locked wheelhouse for offline "
            "provider publish tests."
        )
    )
    parser.add_argument(
        "--out",
        required=True,
        type=Path,
        help="Destination directory for runtime/, deps/, build/, and manifest.json.",
    )
    parser.add_argument(
        "--providers-checkout",
        type=Path,
        default=None,
        help="Optional cruxible-providers checkout (defaults to CRUXIBLE_PROVIDERS_CHECKOUT).",
    )
    parser.add_argument(
        "--build-backend",
        default=BUILD_BACKEND,
        help=f"Pinned build backend requirement (default: {BUILD_BACKEND}).",
    )
    parser.add_argument(
        "--verify-only",
        action="store_true",
        help="Verify that --out already holds a complete wheelhouse for this host.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    if args.verify_only:
        loaded = load_provisioned_wheelhouse(
            args.out,
            expected_build_backend=args.build_backend,
        )
        if loaded is None:
            print(
                f"offline wheelhouse at {args.out} is missing or does not match "
                f"{current_marker_environment().id}",
                file=sys.stderr,
            )
            return 1
        print(
            f"Verified offline wheelhouse ({loaded.marker_environment_id}): "
            f"1 runtime wheel, {len(loaded.runtime_deps)} runtime deps, "
            f"{len(loaded.build_deps)} build deps."
        )
        return 0

    checkout = args.providers_checkout
    if checkout is None:
        env_checkout = os.environ.get("CRUXIBLE_PROVIDERS_CHECKOUT")
        checkout = Path(env_checkout) if env_checkout else None
    if args.out.exists():
        shutil.rmtree(args.out)
    provisioned = provision_wheelhouse(
        args.out,
        providers_checkout=checkout,
        build_backend=args.build_backend,
    )
    print(
        f"Provisioned offline wheelhouse at {provisioned.root} "
        f"({provisioned.marker_environment_id}): "
        f"{provisioned.runtime_wheel.name}, "
        f"{len(provisioned.runtime_deps)} runtime deps, "
        f"{len(provisioned.build_deps)} build deps."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
