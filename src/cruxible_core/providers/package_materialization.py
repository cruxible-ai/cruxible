"""Use the first-party provider toolchain for exact local wheel preparation.

The toolchain is installed alongside the daemon by its operator, like uv. Its
metadata/resolution modules execute no provider code; executable probes use the
supervised child separately. Client-local paths never enter this module.
"""

import fcntl
import importlib
import inspect
import json
import os
import platform
import shutil
import stat
import subprocess
import sys
import sysconfig
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit
from zipfile import BadZipFile

import httpx
from packaging.markers import default_environment
from packaging.tags import sys_tags
from packaging.utils import InvalidWheelFilename, canonicalize_name, parse_wheel_filename

from cruxible_client.contracts.canonical import canonical_digest
from cruxible_client.contracts.procedures.results import failure_cause_message
from cruxible_client.contracts.providers import (
    PackageRuntimeProvider,
    ProviderLocalDistributionPin,
    ProviderLocalEnvBackendPin,
)
from cruxible_client.contracts.repairs import HandEditInstruction, HandEditRepair
from cruxible_core.errors import ConfigError, RequestRefusedError
from cruxible_core.providers.file_reuse import forget_provider_files, share_provider_files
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


def _precompile_sealed_venv_bytecode(
    target: Path,
    *,
    interpreter: Path,
    backend: Any,
    resolved: Any,
    root_pin: Any,
    shared_runtime_dir: Path | None,
    timeout_seconds: float = 60.0,
) -> None:
    """Compile read-only checked-hash ``.pyc`` bytecode inside the staged ``.venv`` and reseal.

    Runs inside private staging before publication and before ``share_provider_files`` so
    every generated ``.pyc`` is hashed into ``execution-seal.json``, marked read-only, and
    deduplicated across environments while child processes keep ``PYTHONDONTWRITEBYTECODE=1``.

    The staged interpreter is invoked with ``-I -S`` so neither user site nor the virtual
    environment's ``site`` / ``.pth`` / ``sitecustomize`` startup hooks can execute package
    code before sealing.
    """

    site_packages = backend.find_site_packages(target)
    compile_script = (
        "import compileall, py_compile, sys; "
        "ok = compileall.compile_dir("
        "sys.argv[1], force=True, quiet=1, stripdir=sys.argv[1], "
        "invalidation_mode=py_compile.PycInvalidationMode.CHECKED_HASH"
        "); "
        "sys.exit(0 if ok else 1)"
    )
    subprocess.run(
        [str(interpreter), "-I", "-S", "-c", compile_script, str(site_packages)],
        check=True,
        timeout=timeout_seconds,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env={
            "PATH": os.environ.get("PATH", "/usr/bin:/bin:/usr/sbin:/sbin"),
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
        },
    )
    for current, _subdirs, files in os.walk(site_packages, followlinks=False):
        current_path = Path(current)
        for name in files:
            if not name.endswith(".pyc"):
                continue
            pyc = current_path / name
            try:
                st = pyc.lstat()
            except OSError:
                continue
            if stat.S_ISREG(st.st_mode):
                os.chmod(pyc, stat.S_IMODE(st.st_mode) & ~0o222)
    existing_seal = backend.parse_execution_seal(target / "execution-seal.json")
    runtime_pin = getattr(existing_seal, "runtime", None)
    allow_readonly_hardlinks = any(
        (entry := target / item.path).exists()
        and not entry.is_symlink()
        and entry.lstat().st_nlink > 1
        for item in existing_seal.files
    )
    backend.write_execution_seal(
        target,
        resolved,
        root=root_pin,
        runtime=runtime_pin,
        shared_runtime_dir=shared_runtime_dir,
        allow_readonly_hardlinks=allow_readonly_hardlinks,
    )


@dataclass(frozen=True)
class PreparedProviderPackage:
    document: PackageRegistrationDocumentV1
    provider: PackageRuntimeProvider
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


def _format_offline_context(
    context: OfflineArtifactContext,
    *,
    safe_url: str | None = None,
) -> str:
    package_label = f"{context.package}=={context.version}" if context.version else context.package
    lock_entry = context.lock_entry or safe_url or "unspecified"
    if context.supplied_wheel is not None:
        supplied_detail = f"supplied wheel for {context.package}: {context.supplied_wheel}"
    else:
        supplied_detail = f"no supplied wheel for {context.package}"
    return f"{package_label!r} (lock entry {lock_entry}; {supplied_detail})"


def _offline_artifact_refusal(
    *,
    url: str | None = None,
    context: OfflineArtifactContext | None = None,
    contexts: Sequence[OfflineArtifactContext] = (),
    supplied_wheels: tuple[str, ...] = (),
) -> RequestRefusedError:
    safe_url = failure_cause_message(url) if url is not None else None
    supplied_summary = ", ".join(supplied_wheels) if supplied_wheels else "none"
    deduped = {
        (canonicalize_name(item.package), item.version or "", item.lock_entry or ""): item
        for item in (contexts if contexts else (() if context is None else (context,)))
    }
    ordered = tuple(deduped[key] for key in sorted(deduped))
    if len(ordered) == 1:
        single = ordered[0]
        package_label = f"{single.package}=={single.version}" if single.version else single.package
        lock_entry = single.lock_entry or safe_url or "unspecified"
        if single.supplied_wheel is not None:
            supplied_detail = (
                f"supplied wheel for {single.package}: {single.supplied_wheel} "
                f"(all supplied wheels: {supplied_summary})"
            )
        else:
            supplied_detail = (
                f"no supplied wheel for {single.package} (supplied wheels: {supplied_summary})"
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
    elif len(ordered) > 1:
        labels = [
            f"{item.package}=={item.version}" if item.version else item.package for item in ordered
        ]
        details = "; ".join(_format_offline_context(item) for item in ordered)
        message = (
            f"offline provider installation refuses network fetch for {len(ordered)} missing or "
            f"incompatible locked distributions ({', '.join(labels)}): {details}. "
            f"Supplied wheels: {supplied_summary}. "
            "Supply compatible local wheels for all missing distributions via --dependency "
            "(or retry without --offline)"
        )
        required_change = (
            f"Pass compatible local wheels for {', '.join(labels)} with --dependency and "
            "re-lock/install offline, or retry without --offline."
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


def _normalize_lock_hash(raw: object) -> str:
    value = str(raw or "").strip()
    if value.lower().startswith("sha256:"):
        return "sha256:" + value[7:].lower()
    return value or "unspecified"


def _wheel_tags_compatible(filename: str, env: Any) -> bool:
    try:
        _, _, _, wheel_tags = parse_wheel_filename(filename)
    except InvalidWheelFilename:
        return False
    ranked = env.tag_ranks()
    return any(str(tag) in ranked for tag in wheel_tags)


def _pick_locked_artifact(package: Mapping[str, Any], env: Any) -> tuple[str, str, str] | None:
    """Return ``(filename, artifact_id, url)`` for the best target-compatible locked artifact."""

    ranked = env.tag_ranks()
    best: tuple[int, str, Mapping[str, Any]] | None = None
    for wheel in package.get("wheels") or ():
        if not isinstance(wheel, Mapping):
            continue
        url = str(wheel.get("url", ""))
        filename = url.rsplit("/", 1)[-1]
        try:
            _, _, _, wheel_tags = parse_wheel_filename(filename)
        except InvalidWheelFilename:
            continue
        ranks = [ranked[str(tag)] for tag in wheel_tags if str(tag) in ranked]
        if not ranks:
            continue
        rank = min(ranks)
        if best is None or (rank, filename) < (best[0], best[1]):
            best = (rank, filename, wheel)
    if best is not None:
        wheel = best[2]
        return best[1], _normalize_lock_hash(wheel.get("hash")), str(wheel.get("url", ""))
    sdist = package.get("sdist")
    if isinstance(sdist, Mapping) and "url" in sdist:
        url = str(sdist["url"])
        return url.rsplit("/", 1)[-1], _normalize_lock_hash(sdist.get("hash")), url
    return None


def _collect_offline_missing_artifacts(
    lock: Any,
    *,
    root_name: str,
    env: Any,
    extras: tuple[str, ...],
    local_by_name: Mapping[str, Any],
) -> tuple[OfflineArtifactContext, ...]:
    """Walk the complete target-compatible locked closure and collect every offline gap.

    Returns every non-root distribution in the target-compatible closure of ``lock``
    that is missing a supplied local wheel, has an incompatible or mismatched supplied
    wheel, or resolves only to a remote URL without a matching local wheel.
    """

    entries: dict[str, list[dict[str, Any]]] = {}
    for row in lock.packages:
        if isinstance(row, Mapping) and "name" in row:
            entries.setdefault(str(canonicalize_name(str(row["name"]))), []).append(dict(row))
    root_key = str(canonicalize_name(root_name))
    if root_key not in entries:
        return ()
    local_canonical: dict[str, Any] = {
        str(canonicalize_name(key)): value for key, value in local_by_name.items()
    }
    queue: list[tuple[str, frozenset[str]]] = [(root_key, frozenset(extras))]
    seen: set[tuple[str, frozenset[str]]] = set()
    checked: set[str] = set()
    missing: dict[str, OfflineArtifactContext] = {}

    while queue:
        name, selected = queue.pop()
        if (name, selected) in seen:
            continue
        seen.add((name, selected))
        candidates = entries.get(name)
        if not candidates:
            supplied = local_canonical.get(name)
            missing[name] = OfflineArtifactContext(
                package=name,
                lock_entry="lock_mismatch: lock declares no entry for package",
                supplied_wheel=None if supplied is None else supplied.filename,
            )
            continue
        if len(candidates) == 1:
            package = candidates[0]
        else:
            matching = [
                candidate
                for candidate in candidates
                if any(env.evaluate(marker) for marker in candidate.get("resolution-markers", []))
            ]
            if len(matching) != 1:
                return ()
            package = matching[0]
        optional = package.get("optional-dependencies") or {}
        dep_rows: list[Mapping[str, Any]] = list(package.get("dependencies") or ())
        for extra in sorted(selected):
            if extra not in optional:
                return ()
            dep_rows.extend(optional[extra] or ())
        for dependency in dep_rows:
            if not env.evaluate(dependency.get("marker")):
                continue
            queue.append(
                (
                    canonicalize_name(str(dependency["name"])),
                    frozenset(dependency.get("extra") or ()),
                )
            )
        if name == root_key or name in checked:
            continue
        checked.add(name)
        raw_name = str(package["name"])
        version = str(package["version"]) if "version" in package else None
        supplied = local_canonical.get(name)
        source = package.get("source")
        is_registry = isinstance(source, Mapping) and "registry" in source
        if not is_registry:
            if supplied is None:
                missing[name] = OfflineArtifactContext(
                    package=raw_name,
                    version=version,
                    lock_entry=(
                        f"source={_format_lock_source(package)} "
                        "(unresolvable_source: non-registry dependency has no supplied local wheel)"
                    ),
                    supplied_wheel=None,
                )
            elif (
                canonicalize_name(supplied.name) != name
                or supplied.version != str(package.get("version", ""))
                or supplied.kind != "wheel"
            ):
                missing[name] = OfflineArtifactContext(
                    package=raw_name,
                    version=version,
                    lock_entry=(
                        f"source={_format_lock_source(package)} "
                        "(lock_mismatch: local wheel does not match its locked dependency)"
                    ),
                    supplied_wheel=supplied.filename,
                )
            elif not _wheel_tags_compatible(supplied.filename, env):
                missing[name] = OfflineArtifactContext(
                    package=raw_name,
                    version=version,
                    lock_entry=(
                        f"source={_format_lock_source(package)} "
                        "(no_compatible_artifact: local wheel is incompatible with "
                        f"target environment {env.id})"
                    ),
                    supplied_wheel=supplied.filename,
                )
            continue
        picked = _pick_locked_artifact(package, env)
        if picked is None:
            missing[name] = OfflineArtifactContext(
                package=raw_name,
                version=version,
                lock_entry=(
                    f"source={_format_lock_source(package)} "
                    f"(no_compatible_artifact: no artifact compatible with {env.id})"
                ),
                supplied_wheel=None if supplied is None else supplied.filename,
            )
            continue
        filename, artifact_id, url = picked
        if supplied is not None:
            if (str(package.get("version", "")), artifact_id, filename) != (
                supplied.version,
                supplied.artifact_id,
                supplied.filename,
            ):
                missing[name] = OfflineArtifactContext(
                    package=raw_name,
                    version=version,
                    lock_entry=f"{filename} ({artifact_id})",
                    supplied_wheel=f"{supplied.filename} ({supplied.artifact_id})",
                )
        elif urlsplit(url).scheme != "file":
            missing[name] = OfflineArtifactContext(
                package=raw_name,
                version=version,
                lock_entry=(
                    f"{filename or raw_name} ({artifact_id}, "
                    f"source={_format_lock_source(package)}, "
                    f"url={failure_cause_message(url)})"
                ),
                supplied_wheel=None,
            )
    return tuple(missing[key] for key in sorted(missing))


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
            missing_closure = _collect_offline_missing_artifacts(
                lock,
                root_name=pin.name,
                env=env,
                extras=extras,
                local_by_name=local_by_name,
            )
            if missing_closure:
                raise _offline_artifact_refusal(
                    contexts=missing_closure,
                    supplied_wheels=supplied_names,
                ) from exc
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
    mismatched: list[OfflineArtifactContext] = []
    for item in resolved.distributions:
        transferred = local_by_name.get(item.name)
        if transferred is not None:
            if (item.version, item.artifact_id, item.filename) != (
                transferred.version,
                transferred.artifact_id,
                transferred.filename,
            ):
                if offline:
                    mismatched.append(
                        OfflineArtifactContext(
                            package=item.name,
                            version=item.version,
                            lock_entry=f"{item.filename} ({item.artifact_id})",
                            supplied_wheel=f"{transferred.filename} ({transferred.artifact_id})",
                        )
                    )
                    continue
                raise ValueError("transferred dependency differs from the exact locked wheel")
            item = item.model_copy(update={"url": transferred.url})
        retained.append(item)
    if mismatched:
        # Report every mismatched and unsupplied remote distribution in one refusal.
        lock_rows = {(str(row.get("name")), str(row.get("version"))): row for row in lock.packages}
        all_missing: list[OfflineArtifactContext] = list(mismatched)
        for item in resolved.distributions:
            if item.name in local_by_name:
                continue
            if urlsplit(item.url).scheme != "file":
                source_summary = _format_lock_source(lock_rows.get((item.name, item.version)))
                all_missing.append(
                    OfflineArtifactContext(
                        package=item.name,
                        version=item.version,
                        lock_entry=(
                            f"{item.filename or item.name} ({item.artifact_id}, "
                            f"source={source_summary}, "
                            f"url={failure_cause_message(item.url)})"
                        ),
                        supplied_wheel=None,
                    )
                )
        raise _offline_artifact_refusal(
            contexts=tuple(all_missing),
            supplied_wheels=supplied_names,
        )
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


def _shared_runtime_dir(cache_root: Path) -> Path | None:
    # Seal v4 symlinks .venv/bin/python to a shared read-only runtime holding
    # only bin/python* and lib/libpython*. Relocatable python-build-standalone
    # builds fall back to /install through that symlink (breaking encodings
    # import) on Linux and newer macOS builds alike, so use the per-environment
    # v3 seal for them too; verification accepts both v3 and v4 everywhere.
    if sys.platform != "darwin":
        return None
    args = sysconfig.get_config_var("CONFIG_ARGS") or ""
    if "--prefix=/install" in args.replace("'", "").split():
        return None
    return cache_root / "runtimes"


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
    env_pins: ExitStack | None = None,
    allowed_builds: frozenset[tuple[str, str, str, str]] | None = None,
) -> PreparedProviderPackage:
    from cruxible_core.runtime.execution_policy import (
        hosted_server_profile,
        refuse_hosted_local_code,
    )

    enforce_customer_code_execution_supported()
    if not allowed_builds:
        refuse_hosted_local_code()
    backend = toolchain("backends")
    package = resolve_provider_package(
        wheel=wheel,
        lock_path=lock_path,
        dependency_wheels=dependency_wheels,
        extras=extras,
        offline=offline,
    )
    pin, document, lock, resolved = package.pin, package.document, package.lock, package.resolved
    if hosted_server_profile() and (
        pin.name,
        pin.version,
        pin.artifact_id,
        lock.lock_sha256,
    ) not in (allowed_builds or ()):
        refuse_hosted_local_code()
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
    shared_runtime_dir = _shared_runtime_dir(cache_root)
    builder_kwargs: dict[str, Any] = {"python_executable": sys.executable}
    builder_params = inspect.signature(backend.UvSyncBuilder.__init__).parameters
    if shared_runtime_dir is not None and "shared_runtime_dir" in builder_params:
        builder_kwargs["shared_runtime_dir"] = shared_runtime_dir
    if "link_mode" in builder_params and sys.platform != "darwin":
        # On Linux filesystems without reflink support (e.g. ext4), uv 0.13+
        # can silently fall back from --link-mode clone to hardlinks (st_nlink > 1),
        # which the single-link execution seal rightly refuses.
        builder_kwargs["link_mode"] = "copy"
    builder = backend.UvSyncBuilder(uv_executable(), **builder_kwargs)
    # The frozen materialization identity names the resolved code, not raw lock
    # bytes. Physical custody also retains uv.lock in its sealed inventory, so
    # distinct locks need distinct environments even for equivalent resolution.
    cache_cls = toolchain("cache").MaterializationCache
    cache_kwargs: dict[str, Any] = {}
    if (
        shared_runtime_dir is not None
        and "shared_runtime_dir" in inspect.signature(cache_cls.__init__).parameters
    ):
        cache_kwargs["shared_runtime_dir"] = shared_runtime_dir
    cache = cache_cls(
        cache_root / "raw-locks" / lock.lock_sha256.removeprefix("sha256:"),
        **cache_kwargs,
    )
    # Pin this environment on a stable inode (never unlinked) before touching
    # the materialization cache. When the caller supplies ``env_pins``, the
    # shared pin stays held across verification, deployment registration, and
    # proposal admission so concurrent GC cannot delete the in-flight env.
    with ExitStack() as local_pins:
        pin_owner = env_pins if env_pins is not None else local_pins
        pin_owner.enter_context(
            pin_provider_environment(cache_root, lock.lock_sha256, materialization)
        )
        # Hold a shared parent-dir lock while MaterializationCache opens or
        # waits on per-digest ``<env>.lock`` files so GC never unlinks them
        # out from under a waiting builder.
        with _pin_lock_dir(cache_root, lock.lock_sha256):
            # Never repair an existing environment in place: an admitted run may still
            # name it. Explicit re-verification reports drift rather than deleting it.
            if cache.path_for(materialization).exists():
                environment = cache.verify(materialization)
            else:
                if offline:
                    remote_items = [
                        item
                        for item in sorted(resolved.distributions, key=lambda dist: dist.name)
                        if urlsplit(item.url).scheme != "file"
                    ]
                    if remote_items:
                        missing_remote = tuple(
                            offline_context[item.url]
                            for item in remote_items
                            if item.url in offline_context
                        )
                        if missing_remote:
                            raise _offline_artifact_refusal(
                                contexts=missing_remote,
                                supplied_wheels=supplied_names,
                            )
                        transport.get(remote_items[0].url)

                def build(target: Path) -> None:
                    builder.build(
                        backend.MaterializationRequest(
                            target=target,
                            resolved=resolved,
                            fetcher=fetcher,
                            lock_path=lock_path,
                            distribution=root_pin,
                        )
                    )
                    _precompile_sealed_venv_bytecode(
                        target,
                        interpreter=builder.interpreter(target),
                        backend=backend,
                        resolved=resolved,
                        root_pin=root_pin,
                        shared_runtime_dir=shared_runtime_dir,
                    )
                    # The builder has hashed the newly built files (including
                    # pre-compiled read-only .pyc files) for its seal.
                    # Only touch private staging; the cache verifies it before publication.
                    seal = json.loads((target / "execution-seal.json").read_bytes())
                    share_provider_files(
                        cache_root,
                        staging=target,
                        published=cache.path_for(materialization),
                        files=(
                            (Path(item["path"]), item["sha256"].removeprefix("sha256:"))
                            for item in seal["files"]
                        ),
                    )

                environment = cache.get_or_materialize(materialization, build)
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


@dataclass(frozen=True)
class ProviderEnvironmentGcReport:
    """Summary of one mark-sweep pass over ``provider-environments/raw-locks``."""

    removed_environments: tuple[Path, ...] = ()
    removed_lock_dirs: tuple[Path, ...] = ()
    kept_environments: int = 0
    skipped_active_leases: bool = False
    reclaimed_bytes: int = 0


def directory_size_bytes(root: Path) -> int:
    """Return total byte size of regular entries under *root* without following symlinks."""

    total = 0
    for current, _subdirs, files in os.walk(root, followlinks=False):
        current_path = Path(current)
        for name in files:
            try:
                total += (current_path / name).lstat().st_size
            except OSError:
                continue
    return total


def _is_safe_dirname(name: str) -> bool:
    return bool(name) and name not in {".", ".."} and "/" not in name and "\\" not in name


def _normalize_env_dirname(materialization: str) -> str:
    return materialization.replace(":", "-")


def _env_pins_dir(cache_root: Path) -> Path:
    pins_dir = cache_root / ".env-pins"
    pins_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    return pins_dir


def provider_environment_use_lock_path(
    cache_root: Path,
    lock_hash: str,
    materialization: str,
) -> Path:
    """Stable per-environment lock file (never unlinked) shared by installers and GC."""

    lock_hex = lock_hash.removeprefix("sha256:")
    env_name = _normalize_env_dirname(materialization)
    if not _is_safe_dirname(lock_hex) or not _is_safe_dirname(env_name):
        raise ValueError("invalid provider environment pin key")
    return _env_pins_dir(cache_root) / f"{lock_hex}--{env_name}.use.lock"


def provider_lock_dir_lock_path(cache_root: Path, lock_hash: str) -> Path:
    """Stable parent lock file (never unlinked) guarding ``raw-locks/<lock_hash>`` cleanup."""

    lock_hex = lock_hash.removeprefix("sha256:")
    if not _is_safe_dirname(lock_hex):
        raise ValueError("invalid provider lock directory pin key")
    return _env_pins_dir(cache_root) / f"{lock_hex}.dir.lock"


@contextmanager
def pin_provider_environment(
    cache_root: Path,
    lock_hash: str,
    materialization: str,
) -> Iterator[Path]:
    """Hold a shared (LOCK_SH) use pin on one environment across install/admission."""

    lock_path = provider_environment_use_lock_path(cache_root, lock_hash, materialization)
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_SH)
        yield lock_path
    finally:
        with suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)
        with suppress(OSError):
            os.close(fd)


@contextmanager
def _pin_lock_dir(cache_root: Path, lock_hash: str) -> Iterator[Path]:
    """Hold a shared (LOCK_SH) parent lock while builders open per-digest lock files."""

    lock_path = provider_lock_dir_lock_path(cache_root, lock_hash)
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_SH)
        yield lock_path
    finally:
        with suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)
        with suppress(OSError):
            os.close(fd)


def _try_remove_empty_lock_dir(cache_root: Path, lock_dir: Path) -> bool:
    """Remove an empty ``raw-locks/<lock_hex>`` dir under its stable parent lock.

    Per-digest ``*.lock`` files inside *lock_dir* are only unlinked after
    acquiring ``LOCK_EX | LOCK_NB`` on the parent ``.dir.lock`` (proving no
    builder is opening or waiting in *lock_dir*), confirming no subdirectories
    remain, and confirming every residual ``*.lock`` file itself is uncontended.
    """

    parent_lock = provider_lock_dir_lock_path(cache_root, lock_dir.name)
    parent_fd: int | None = None
    held_lock_fds: list[tuple[Path, int]] = []
    try:
        parent_fd = os.open(parent_lock, os.O_CREAT | os.O_RDWR, 0o600)
        fcntl.flock(parent_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        if parent_fd is not None:
            with suppress(OSError):
                os.close(parent_fd)
        return False
    try:
        if lock_dir.is_symlink() or not lock_dir.is_dir():
            return False
        remaining = list(lock_dir.iterdir())
        lock_files: list[Path] = []
        for item in remaining:
            if item.is_symlink() or item.is_dir() or not item.name.endswith(".lock"):
                return False
            lock_files.append(item)
        for item in lock_files:
            fd: int | None = None
            try:
                fd = os.open(item, os.O_RDWR)
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except FileNotFoundError:
                continue
            except OSError:
                if fd is not None:
                    with suppress(OSError):
                        os.close(fd)
                return False
            held_lock_fds.append((item, fd))
        for item, _fd in held_lock_fds:
            with suppress(FileNotFoundError):
                item.unlink()
        lock_dir.rmdir()
        return True
    except OSError:
        return False
    finally:
        for _item, fd in held_lock_fds:
            with suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
            with suppress(OSError):
                os.close(fd)
        with suppress(OSError):
            fcntl.flock(parent_fd, fcntl.LOCK_UN)
        with suppress(OSError):
            os.close(parent_fd)


def sweep_unreferenced_provider_environments(
    cache_root: Path,
    *,
    retained_env_keys: Collection[tuple[str, str]] = (),
    retained_lock_hashes: Collection[str] = (),
    retained_paths: Collection[Path] = (),
    candidate_lock_hashes: Collection[str] | None = None,
    has_active_leases: bool = False,
    recheck_referenced: Callable[[str, str], bool] | None = None,
    delete_if_unreferenced: Callable[[str, str, Callable[[], None]], bool] | None = None,
) -> ProviderEnvironmentGcReport:
    """Remove unreferenced environments under ``<cache_root>/raw-locks``.

    Any active provider process lease skips the sweep entirely because process
    lease records do not carry the environment path. Stable per-environment use
    pins (``.env-pins/<lock>--<env>.use.lock``, never unlinked) and per-digest
    builder locks (``LOCK_EX | LOCK_NB``) prevent racing with in-flight
    preparations, batched kit registrations, and concurrent materializations.
    ``.staging-*`` directories are never touched.
    """

    if has_active_leases:
        return ProviderEnvironmentGcReport(skipped_active_leases=True)
    raw_locks = cache_root / "raw-locks"
    if raw_locks.is_symlink() or not raw_locks.is_dir():
        return ProviderEnvironmentGcReport()
    raw_locks_real = raw_locks.resolve()
    retained_keys = {
        (lock_hash.removeprefix("sha256:"), _normalize_env_dirname(mat))
        for lock_hash, mat in retained_env_keys
    }
    retained_locks = {lock_hash.removeprefix("sha256:") for lock_hash in retained_lock_hashes}
    retained_resolved = {path.resolve(strict=False) for path in retained_paths}

    if candidate_lock_hashes is not None:
        lock_dirs: list[Path] = []
        for raw_hash in sorted({item.removeprefix("sha256:") for item in candidate_lock_hashes}):
            if not _is_safe_dirname(raw_hash):
                continue
            candidate = raw_locks / raw_hash
            if candidate.exists() or candidate.is_symlink():
                lock_dirs.append(candidate)
    else:
        lock_dirs = sorted(raw_locks.iterdir(), key=lambda item: item.name)

    removed_envs: list[Path] = []
    removed_lock_dirs: list[Path] = []
    kept = 0
    reclaimed = 0

    for lock_dir in lock_dirs:
        if lock_dir.is_symlink() or not lock_dir.is_dir():
            continue
        lock_dir_real = lock_dir.resolve()
        if not lock_dir_real.is_relative_to(raw_locks_real) or lock_dir_real == raw_locks_real:
            continue
        entries = sorted(lock_dir.iterdir(), key=lambda item: item.name)
        if lock_dir.name in retained_locks:
            kept += sum(
                1
                for item in entries
                if not item.name.startswith(".staging-") and not item.is_symlink() and item.is_dir()
            )
            continue

        has_remaining_dirs = False
        for entry in entries:
            if entry.name.startswith(".staging-"):
                has_remaining_dirs = True
                continue
            if entry.is_symlink() or not entry.is_dir():
                continue
            entry_real = entry.resolve(strict=False)
            if not entry_real.is_relative_to(lock_dir_real) or entry_real == lock_dir_real:
                kept += 1
                has_remaining_dirs = True
                continue
            if (lock_dir.name, entry.name) in retained_keys or entry_real in retained_resolved:
                kept += 1
                has_remaining_dirs = True
                continue
            use_lock = provider_environment_use_lock_path(cache_root, lock_dir.name, entry.name)
            use_fd: int | None = None
            builder_fd: int | None = None
            try:
                use_fd = os.open(use_lock, os.O_CREAT | os.O_RDWR, 0o600)
                fcntl.flock(use_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                kept += 1
                has_remaining_dirs = True
                if use_fd is not None:
                    with suppress(OSError):
                        os.close(use_fd)
                continue
            try:
                builder_lock = lock_dir / f"{entry.name}.lock"
                try:
                    builder_fd = os.open(builder_lock, os.O_RDWR)
                    fcntl.flock(builder_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except FileNotFoundError:
                    builder_fd = None
                except OSError:
                    kept += 1
                    has_remaining_dirs = True
                    continue

                def _remove_entry() -> None:
                    nonlocal reclaimed
                    if entry.is_symlink() or not entry.is_dir():
                        return
                    size = directory_size_bytes(entry)
                    shutil.rmtree(entry)
                    forget_provider_files(cache_root, entry)
                    reclaimed += size
                    removed_envs.append(entry)

                if delete_if_unreferenced is not None:
                    if not delete_if_unreferenced(lock_dir.name, entry.name, _remove_entry):
                        kept += 1
                        has_remaining_dirs = True
                        continue
                else:
                    if recheck_referenced is not None and recheck_referenced(
                        lock_dir.name, entry.name
                    ):
                        kept += 1
                        has_remaining_dirs = True
                        continue
                    _remove_entry()
            except OSError:
                kept += 1
                has_remaining_dirs = True
            finally:
                if builder_fd is not None:
                    with suppress(OSError):
                        fcntl.flock(builder_fd, fcntl.LOCK_UN)
                    with suppress(OSError):
                        os.close(builder_fd)
                with suppress(OSError):
                    fcntl.flock(use_fd, fcntl.LOCK_UN)
                with suppress(OSError):
                    os.close(use_fd)

        if not has_remaining_dirs and _try_remove_empty_lock_dir(cache_root, lock_dir):
            removed_lock_dirs.append(lock_dir)

    return ProviderEnvironmentGcReport(
        removed_environments=tuple(removed_envs),
        removed_lock_dirs=tuple(removed_lock_dirs),
        kept_environments=kept,
        skipped_active_leases=False,
        reclaimed_bytes=reclaimed,
    )
