"""Use the first-party provider toolchain for exact local wheel preparation.

The toolchain is installed alongside the daemon by its operator, like uv. Its
metadata/resolution modules execute no provider code; executable probes use the
supervised child separately. Client-local paths never enter this module.
"""

import importlib
import platform
import shutil
import subprocess
import sys
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit
from zipfile import BadZipFile

import httpx
from packaging.markers import default_environment
from packaging.tags import sys_tags
from packaging.utils import canonicalize_name, parse_wheel_filename

from cruxible_client.contracts.canonical import canonical_digest
from cruxible_client.contracts.procedures.results import failure_cause_message
from cruxible_client.contracts.providers import (
    Provider,
    ProviderLocalDistributionPin,
    ProviderLocalEnvBackendPin,
)
from cruxible_client.contracts.repairs import HandEditInstruction, HandEditRepair
from cruxible_core.errors import ConfigError, RequestRefusedError
from cruxible_core.providers.package_metadata import read_wheel_registration
from cruxible_core.providers.package_registration import PackageRegistrationDocumentV1
from cruxible_core.providers.provider_local_runtime import LocalProviderDeploymentV1
from cruxible_core.runtime.execution_policy import enforce_customer_code_execution_supported


def toolchain(module: str) -> Any:
    try:
        return importlib.import_module(f"cruxible_provider_runtime.{module}")
    except ModuleNotFoundError as exc:
        raise ConfigError(
            "Provider installation requires cruxible-provider-runtime 0.5.0 or later "
            "installed in the daemon environment, plus uv. Local wheels are supported."
        ) from exc


class ProviderUvMissing(ConfigError):
    """The daemon environment has no uv to materialize a Provider environment with."""

    error_code = "cruxible.provider.uv_missing"

    def __init__(self) -> None:
        super().__init__(
            f"{self.error_code}: Provider installation needs uv in the daemon environment. "
            "It ships as a cruxible-core dependency; reinstall cruxible-core, or put "
            "`uv` on the daemon's PATH."
        )


def uv_executable() -> str:
    """The uv binary Provider preparation runs, or a named refusal before any work.

    The ``uv`` PyPI package (a cruxible-core dependency) ships its binary beside
    the interpreter; ``PATH`` is the fallback for an environment installed some
    other way.
    """

    try:
        packaged = importlib.import_module("uv")
    except ImportError:
        pass
    else:
        try:
            return str(packaged.find_uv_bin())
        except FileNotFoundError:
            pass
    found = shutil.which("uv")
    if found is None:
        raise ProviderUvMissing()
    return found


@contextmanager
def package_preparation_errors() -> Iterator[None]:
    """Translate toolchain refusals without leaking build output or credentials."""
    refusal = toolchain("errors").RefusalError
    try:
        yield
    except refusal as exc:
        message = failure_cause_message(str(exc.refusal.message))
        raise ConfigError(f"Provider preparation refused: {exc.code}: {message}") from exc
    except (ValueError, BadZipFile) as exc:
        raise ConfigError(
            f"Provider package metadata or lock is invalid: {str(exc)[:1024]}"
        ) from exc
    except subprocess.SubprocessError as exc:
        raise ConfigError("Provider build or environment preparation failed") from exc
    except httpx.HTTPError as exc:
        raise ConfigError("Provider dependency download failed") from exc
    except OSError as exc:
        raise ConfigError("Provider installation files could not be read or written") from exc


@dataclass(frozen=True)
class PreparedProviderPackage:
    document: PackageRegistrationDocumentV1
    provider: Provider
    deployment: LocalProviderDeploymentV1


@dataclass(frozen=True)
class OfflineArtifactContext:
    """Lock and supplied-wheel context for an actionable offline missing-artifact refusal."""

    package: str
    version: str | None = None
    lock_entry: str | None = None
    supplied_wheel: str | None = None


def _format_lock_source(package_row: Mapping[str, Any] | None) -> str:
    if not package_row:
        return "unknown"
    source = package_row.get("source")
    if isinstance(source, Mapping) and source:
        return ", ".join(
            f"{key}={failure_cause_message(str(value))}" for key, value in sorted(source.items())
        )
    return "unknown"


def _offline_artifact_refusal(
    *,
    url: str | None = None,
    context: OfflineArtifactContext | None = None,
    supplied_wheels: tuple[str, ...] = (),
) -> RequestRefusedError:
    safe_url = failure_cause_message(url) if url is not None else None
    supplied_summary = ", ".join(supplied_wheels) if supplied_wheels else "none"
    if context is not None:
        package_label = (
            f"{context.package}=={context.version}" if context.version else context.package
        )
        lock_entry = context.lock_entry or safe_url or "unspecified"
        if context.supplied_wheel is not None:
            supplied_detail = (
                f"supplied wheel for {context.package}: {context.supplied_wheel} "
                f"(all supplied wheels: {supplied_summary})"
            )
        else:
            supplied_detail = (
                f"no supplied wheel for {context.package} (supplied wheels: {supplied_summary})"
            )
        message = (
            f"offline provider installation refuses network fetch for package {package_label!r}; "
            f"lock entry {lock_entry}; {supplied_detail}. "
            f"Supply a compatible local wheel for {package_label!r} via --dependency "
            "(or retry without --offline)"
        )
        required_change = (
            f"Pass the matching wheel for {package_label} with --dependency and re-lock/install "
            "offline, or retry without --offline."
        )
    else:
        target = safe_url or "remote artifact"
        message = (
            f"offline provider installation refuses network fetch for {target}; "
            f"supplied wheels: {supplied_summary}. "
            "Supply the required local wheels via --dependency (or retry without --offline)"
        )
        required_change = (
            "Pass the required local wheels with --dependency and re-lock/install offline, "
            "or retry without --offline."
        )
    return RequestRefusedError(
        "cruxible.provider.offline_artifact_missing",
        message,
        repair=HandEditRepair(
            hand_edit=HandEditInstruction(
                target="provider install --dependency wheels",
                required_change=required_change,
            )
        ),
    )


class ArtifactTransport:
    """Fetch without following redirects; local files only inside named roots."""

    def __init__(
        self,
        *local_roots: Path,
        offline: bool = False,
        offline_context: Mapping[str, OfflineArtifactContext] | None = None,
        supplied_wheels: tuple[str, ...] = (),
    ) -> None:
        self.local_roots = tuple(root.resolve() for root in local_roots)
        self.offline = offline
        self._offline_context = dict(offline_context or {})
        self._supplied_wheels = tuple(sorted(supplied_wheels))

    def get(self, url: str) -> Any:
        parsed = urlsplit(url)
        if parsed.scheme == "file":
            path = Path(unquote(parsed.path)).resolve(strict=True)
            if parsed.netloc not in {"", "localhost"} or not any(
                path.is_relative_to(root) for root in self.local_roots
            ):
                raise ValueError("package file lies outside its permitted custody")
            return toolchain("index").TransportResponse(200, url, path.read_bytes())
        if self.offline:
            raise _offline_artifact_refusal(
                url=url,
                context=self._offline_context.get(url),
                supplied_wheels=self._supplied_wheels,
            )
        with httpx.stream("GET", url, follow_redirects=False, timeout=60) as response:
            chunks = []
            size = 0
            for chunk in response.iter_bytes():
                size += len(chunk)
                if size > 512 * 1024 * 1024:
                    raise ValueError("dependency wheel exceeds 512 MiB installation budget")
                chunks.append(chunk)
            return toolchain("index").TransportResponse(
                response.status_code, str(response.url), b"".join(chunks)
            )


@dataclass(frozen=True)
class ResolvedProviderPackage:
    """One package resolved for this host's marker environment; nothing built or run."""

    pin: Any
    document: PackageRegistrationDocumentV1
    lock: Any
    resolved: Any
    #: The environment pin key and the materialization digest a Provider for this
    #: wheel, lock and dependency wheels records on this host.
    pin_key: str
    materialization: str


def resolve_provider_package(
    *,
    wheel: Path,
    lock_path: Path,
    dependency_wheels: tuple[Path, ...],
    extras: tuple[str, ...] = (),
    offline: bool = False,
) -> ResolvedProviderPackage:
    """Resolve a wheel, its lock and its transferred dependency wheels for this host.

    Metadata and lock reading only: the materialization digest it computes is the
    one an install of these exact bytes records, so comparing it with a held
    Provider's tells whether that Provider runs this exact dependency closure.
    """

    wheels = toolchain("wheels")
    resolution = toolchain("resolution")
    refusal_error = toolchain("errors").RefusalError
    pin = wheels.wheel_pin(wheel)
    # Core's own reader: the runtime's validates the package's inert bucket data.
    document = read_wheel_registration(wheel)
    local_pins = [wheels.wheel_pin(path) for path in dependency_wheels]
    local_by_name = {item.name: item for item in local_pins}
    if len(local_by_name) != len(local_pins) or pin.name in local_by_name:
        raise ValueError("transferred dependencies must have unique distribution identities")
    env = resolution.MarkerEnvironment(
        id=f"{sys.platform}-{platform.machine().lower()}-cp{sys.version_info.major}{sys.version_info.minor}",
        markers=default_environment(),
        tags=tuple(str(tag) for tag in sys_tags()),
    )
    lock = resolution.load_uv_lock(lock_path)
    roots = [row for row in lock.packages if row["name"] == pin.name]
    if len(roots) != 1 or str(roots[0]["version"]) != pin.version:
        raise ValueError("provider wheel identity differs from the lock root")
    supplied_names = tuple(sorted(path.name for path in dependency_wheels))
    try:
        resolved = resolution.resolve(
            lock, pin.name, env, extras=extras, local_wheels=local_by_name
        )
    except refusal_error as exc:
        if offline and exc.code.value in {
            "unresolvable_source",
            "no_compatible_artifact",
            "lock_mismatch",
        }:
            pkg_name = str(exc.refusal.detail.get("package") or "")
            if pkg_name:
                matching_rows = [row for row in lock.packages if str(row.get("name")) == pkg_name]
                row = matching_rows[0] if len(matching_rows) == 1 else None
                version = str(row["version"]) if row and "version" in row else None
                source_desc = _format_lock_source(row)
                if row is None and "source" in exc.refusal.detail:
                    source_desc = failure_cause_message(str(exc.refusal.detail["source"]))
                lock_entry = (
                    f"source={source_desc} "
                    f"({exc.code.value}: {failure_cause_message(str(exc.refusal.message))})"
                )
                supplied_for_pkg = local_by_name.get(pkg_name)
                raise _offline_artifact_refusal(
                    context=OfflineArtifactContext(
                        package=pkg_name,
                        version=version,
                        lock_entry=lock_entry,
                        supplied_wheel=(
                            None if supplied_for_pkg is None else supplied_for_pkg.filename
                        ),
                    ),
                    supplied_wheels=supplied_names,
                ) from exc
        raise
    retained = []
    for item in resolved.distributions:
        transferred = local_by_name.get(item.name)
        if transferred is not None:
            if (item.version, item.artifact_id, item.filename) != (
                transferred.version,
                transferred.artifact_id,
                transferred.filename,
            ):
                if offline:
                    raise _offline_artifact_refusal(
                        url=item.url,
                        context=OfflineArtifactContext(
                            package=item.name,
                            version=item.version,
                            lock_entry=f"{item.filename} ({item.artifact_id})",
                            supplied_wheel=f"{transferred.filename} ({transferred.artifact_id})",
                        ),
                        supplied_wheels=supplied_names,
                    )
                raise ValueError("transferred dependency differs from the exact locked wheel")
            item = item.model_copy(update={"url": transferred.url})
        retained.append(item)
    resolved = resolved.model_copy(update={"distributions": tuple(retained)})
    materialization = toolchain("digests").materialization_digest(
        resolved, distribution_sha256=pin.artifact_id
    )
    return ResolvedProviderPackage(
        pin=pin,
        document=document,
        lock=lock,
        resolved=resolved,
        pin_key=resolved.pin_key(),
        materialization=materialization,
    )


def prepare_provider_package(
    *,
    wheel: Path,
    lock_path: Path,
    dependency_wheels: tuple[Path, ...],
    cache_root: Path,
    extras: tuple[str, ...],
    control_domain: str,
    index_urls: tuple[str, ...],
    offline: bool = False,
) -> PreparedProviderPackage:
    enforce_customer_code_execution_supported()
    backend = toolchain("backends")
    package = resolve_provider_package(
        wheel=wheel,
        lock_path=lock_path,
        dependency_wheels=dependency_wheels,
        extras=extras,
        offline=offline,
    )
    pin, document, lock, resolved = package.pin, package.document, package.lock, package.resolved
    materialization = package.materialization
    distribution = ProviderLocalDistributionPin(
        name=pin.name,
        version=pin.version,
        filename=pin.filename,
        sha256=pin.artifact_id,
    )
    local_env = ProviderLocalEnvBackendPin(
        lock_sha256=lock.lock_sha256,
        materialization_digests={resolved.pin_key(): materialization},
    )
    provider = document.provider_definition(
        distribution=distribution,
        local_env=local_env,
        control_domain=control_domain,
        operations=document.pinned_operations(),
    )
    custody = wheel.parent.resolve()
    lock_rows_by_name_version = {
        (str(row.get("name")), str(row.get("version"))): row for row in lock.packages
    }
    supplied_by_name = {
        canonicalize_name(parse_wheel_filename(path.name)[0]): path.name
        for path in dependency_wheels
    }
    supplied_names = tuple(sorted(path.name for path in dependency_wheels))
    offline_context = {
        item.url: OfflineArtifactContext(
            package=item.name,
            version=item.version,
            lock_entry=(
                f"{item.filename or item.name} ({item.artifact_id}, "
                "source="
                f"{_format_lock_source(lock_rows_by_name_version.get((item.name, item.version)))}, "
                f"url={failure_cause_message(item.url)})"
            ),
            supplied_wheel=supplied_by_name.get(canonicalize_name(item.name)),
        )
        for item in resolved.distributions
        if item.url
    }
    transport = ArtifactTransport(
        custody,
        offline=offline,
        offline_context=offline_context,
        supplied_wheels=supplied_names,
    )
    fetcher = toolchain("index").ArtifactFetcher(
        toolchain("index").IndexConfig(index_urls=(custody.as_uri(), *index_urls)),
        transport,
    )
    root_pin = toolchain("artifact").DistributionPin(
        name=pin.name,
        version=pin.version,
        filename=pin.filename,
        sha256=pin.artifact_id,
        index_url=custody.as_uri(),
        url=pin.url,
    )
    builder = backend.UvSyncBuilder(uv_executable(), python_executable=sys.executable)
    # The frozen materialization identity names the resolved code, not raw lock
    # bytes. Physical custody also retains uv.lock in its sealed inventory, so
    # distinct locks need distinct environments even for equivalent resolution.
    cache = toolchain("cache").MaterializationCache(
        cache_root / "raw-locks" / lock.lock_sha256.removeprefix("sha256:")
    )
    # Never repair an existing environment in place: an admitted run may still
    # name it. Explicit re-verification reports drift rather than deleting it.
    if cache.path_for(materialization).exists():
        environment = cache.verify(materialization)
    else:
        if offline:
            for item in resolved.distributions:
                if urlsplit(item.url).scheme != "file":
                    transport.get(item.url)
        environment = cache.get_or_materialize(
            materialization,
            lambda target: builder.build(
                backend.MaterializationRequest(
                    target=target,
                    resolved=resolved,
                    fetcher=fetcher,
                    lock_path=lock_path,
                    distribution=root_pin,
                )
            ),
        )
    deployment_digest = "sha256:" + canonical_digest(
        "playbill-provider-package-deployment-v2",
        {
            "distribution": pin.artifact_id,
            "lock_sha256": lock.lock_sha256,
            "materialization": materialization,
            "environment_pin_key": resolved.pin_key(),
        },
    )
    runtime_pin = next(
        (item for item in resolved.distributions if item.name == "cruxible-provider-runtime"), None
    )
    if runtime_pin is None:
        raise ValueError("provider lock must retain cruxible-provider-runtime")
    deployment = LocalProviderDeploymentV1(
        deployment_digest=deployment_digest,
        distribution_path=environment / "artifact" / pin.filename,
        lock_path=environment / "uv.lock",
        environment_path=environment,
        environment_manifest_path=environment / "execution-seal.json",
        environment_pin_key=resolved.pin_key(),
        interpreter_path=builder.interpreter(environment),
        provider_runtime_version=runtime_pin.version,
    )
    return PreparedProviderPackage(document, provider, deployment)
