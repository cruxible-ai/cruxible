"""One administrative installation service for repository and transferred packages."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import time
import tomllib
import weakref
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, cast
from urllib.parse import unquote, urlsplit

from pydantic import TypeAdapter

from cruxible_client.contracts.canonical import canonical_bytes, canonical_digest
from cruxible_client.contracts.cas_contracts import BodyAccessContext
from cruxible_client.contracts.projection import AcceptedCoordinate
from cruxible_client.contracts.provider_installation import (
    AutomationCarryV1,
    InstalledProvider,
    ProviderCatalog,
    ProviderInstallRequest,
    ProviderInstallResult,
    ProviderOperationReadiness,
    ProviderPackageSummary,
    ProviderRepinV1,
    StoppedAutomationV1,
)
from cruxible_client.contracts.providers import (
    BuiltProvider,
    PackageRuntimeProvider,
    ProviderAny,
    ProviderLocalDistributionPin,
    evaluate_provider_law,
    is_package_runtime_provider,
    is_provider_build,
    parse_provider,
    provider_digest,
    provider_path,
    render_provider,
)
from cruxible_client.contracts.repairs import (
    HandEditInstruction,
    HandEditRepair,
    RepairOperation,
    served_repair_for_refusal,
)
from cruxible_core.derived.derived_state import fork_tree
from cruxible_core.errors import ConfigError, ProviderLaneRefusedError, RequestRefusedError
from cruxible_core.indexes.projection import AcceptedProjectionCoordinate
from cruxible_core.proposals.proposals import AuthenticatedActor, ProposalAdmissionRequest
from cruxible_core.providers.file_reuse import forget_provider_files, share_provider_files
from cruxible_core.providers.package_index import (
    DEFAULT_PROVIDER_INDEX_URLS,
    IndexRelease,
    embedded_lock,
    fetch_release,
    find_release,
)
from cruxible_core.providers.package_materialization import (
    ArtifactTransport,
    ProviderEnvironmentGcReport,
    directory_size_bytes,
    package_preparation_errors,
    pin_provider_environment,
    prepare_provider_package,
    sweep_unreferenced_provider_environments,
    toolchain,
    uv_executable,
)
from cruxible_core.providers.package_metadata import read_package_registration
from cruxible_core.providers.package_probe import run_package_probe
from cruxible_core.providers.package_registration import PackageRegistrationDocumentV1
from cruxible_core.providers.provider_local_runtime import (
    AllowedProviderBuildKey,
    LocalProviderDeploymentV1,
    provider_build_identity_tuple,
    verification_format_upgrade,
    verify_provider_installation,
)
from cruxible_core.providers.provider_process_leases import (
    PROVIDER_RUNTIME_DIRECTORY_UNAVAILABLE,
    ProviderLocalRuntimeRefused,
)
from cruxible_core.runtime.execution_policy import enforce_customer_code_execution_supported
from cruxible_core.runtime.instance import PlaybillInstance
from cruxible_core.runtime.provider_runtime import (
    PROVIDER_RUNTIME_CONFIG_PATH,
    ProviderDeploymentConfigV1,
    ProviderRuntimeOperator,
)
from cruxible_core.service.authoring.documents import service_activate_playbill_proposal
from cruxible_core.service.change_preview import (
    ChangeMode,
    admit_change_set,
    change_scope,
    refusing_moved_head,
)
from cruxible_core.service.proposals.proposals import open_proposal_at_target
from cruxible_core.storage.preview_fence import refuse_write_while_previewing


def _repository_projects(operator: ProviderRuntimeOperator) -> dict[str, Path]:
    configured = operator.config.provider_repository
    if configured is None:
        return {}
    try:
        root = Path(configured).resolve(strict=True)
    except OSError as exc:
        raise ConfigError("configured provider repository is unavailable") from exc
    result = {}
    for path in sorted(root.glob("packages/*/pyproject.toml")):
        if not path.resolve().is_relative_to(root):
            raise ConfigError("provider repository package escapes its configured root")
        try:
            project = tomllib.loads(path.read_text())["project"]
            name = project["name"]
        except (OSError, ValueError, KeyError) as exc:
            raise ConfigError("provider repository has unreadable project metadata") from exc
        if name in result:
            raise ConfigError("provider repository contains duplicate distribution names")
        result[name] = path.parent
    return result


def installed_providers(instance: PlaybillInstance) -> tuple[InstalledProvider, ...]:
    """Every live provider build at the accepted head, with what it implements.

    One row per build: several builds of a name can be live, and ``newest``
    marks the one new authoring resolves a bare name to.
    """

    from cruxible_core.providers.builds import live_pinners

    coordinate = instance.accepted_coordinate()
    with instance.bind_accepted_projection(coordinate) as projection:
        connection = projection.typed.connection
        rows = connection.execute(
            "SELECT p.identity,p.path,p.artifact_digest,p.provider_name,p.distribution_version,"
            "coalesce(h.identity=p.identity AND h.ambiguous=0,0) FROM main.providers p "
            "LEFT JOIN main.provider_heads h ON h.provider_name=p.provider_name "
            "WHERE p.lifecycle='live' ORDER BY p.provider_name,p.identity"
        ).fetchall()
        contents = {row[1]: projection.typed.member_bytes(row[1]) for row in rows}
        pinned = {row[0]: len(live_pinners(connection, row[0], row[2])) for row in rows}
    installed = []
    for identity, path, _digest, name, _version, is_newest in rows:
        provider = parse_provider(contents[path], path=path)
        distribution = getattr(getattr(provider, "runtime_artifact", None), "distribution", None)
        installed.append(
            InstalledProvider(
                provider=name,
                build=provider.identity.name,
                newest=bool(is_newest),
                pinned_by=pinned[identity],
                package=None if distribution is None else distribution.name,
                version=None if distribution is None else distribution.version,
                operations=tuple(sorted(item.name for item in getattr(provider, "operations", ()))),
            )
        )
    return tuple(installed)


def _repository_packages(operator: ProviderRuntimeOperator) -> tuple[ProviderPackageSummary, ...]:
    """The packages the configured provider repository offers, by name.

    A package whose registration is not schema 3 (one still pending its
    rewrite) is not offered: this release cannot install it. Any other fault in
    a schema-3 package refuses the listing, as before.
    """

    packages = []
    for name, path in _repository_projects(operator).items():
        descriptors = tuple(path.glob("src/*/registration.json"))
        if not descriptors:
            continue
        if len(descriptors) != 1:
            raise ConfigError("provider package must have exactly one registration descriptor")
        if not _schema_3(descriptors[0]):
            continue
        with package_preparation_errors():
            document = read_package_registration(descriptors[0].parent)
        if document.manifest.distribution.name != name:
            raise ConfigError("provider catalog name differs from package manifest")
        packages.append(
            ProviderPackageSummary(
                name=name,
                version=document.manifest.distribution.version,
                operations=tuple(sorted(item.name for item in document.operations)),
            )
        )
    return tuple(sorted(packages, key=lambda item: item.name))


def _schema_3(descriptor: Path) -> bool:
    """Whether a registration descriptor declares schema 3 (read without validating it)."""

    from cruxible_client.contracts.provider_registration import REGISTRATION_SCHEMA_VERSION

    try:
        document = json.loads(descriptor.read_bytes())
    except (UnicodeDecodeError, ValueError):
        return True  # malformed: the full read below refuses it, naming why
    return not isinstance(document, dict) or (
        document.get("schema_version") == REGISTRATION_SCHEMA_VERSION
    )


def service_provider_catalog(
    operator: ProviderRuntimeOperator, instance: PlaybillInstance
) -> ProviderCatalog:
    """The Providers installed here, then the packages the configured repository offers."""

    return ProviderCatalog(
        installed=installed_providers(instance),
        packages=_repository_packages(operator),
        detail=None
        if operator.config.provider_repository
        else "No provider repository configured; packages install by name from the provider "
        "index, and built wheels can still be transferred.",
    )


def _write(path: Path, content: bytes) -> None:
    fd, temporary = tempfile.mkstemp(prefix=".install-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _index_urls(operator: ProviderRuntimeOperator) -> tuple[str, ...]:
    return operator.config.provider_index_urls or DEFAULT_PROVIDER_INDEX_URLS


def _index_transport(index_urls: tuple[str, ...], *, offline: bool = False) -> ArtifactTransport:
    return ArtifactTransport(
        *(Path(unquote(urlsplit(url).path)) for url in index_urls if url.startswith("file:")),
        offline=offline,
    )


@dataclass(frozen=True)
class ExpectedProviderBuild:
    """The exact build an install by name must fetch, as a kit's default names it.

    ``wheel_sha256`` and ``lock_sha256`` are tagged digests of the published wheel
    and of the lock it embeds. The index's listing is checked before anything is
    fetched and the embedded lock before any dependency is fetched or any
    environment prepared, so another build at the same name and version runs no
    code here, registers no deployment and proposes nothing.
    """

    wheel_sha256: str
    lock_sha256: str


def _operator_operational_config(operator: ProviderRuntimeOperator) -> Any:
    require_fn = getattr(operator, "require_operational_config", None)
    if callable(require_fn):
        try:
            return require_fn()
        except ProviderLocalRuntimeRefused:
            _refuse_unavailable_lane(operator)
            raise
    return operator.config


def _allowed_builds_from_config(config: Any) -> frozenset[AllowedProviderBuildKey] | None:
    keys_fn = getattr(config, "allowed_provider_build_keys", None)
    if callable(keys_fn):
        return cast("frozenset[AllowedProviderBuildKey] | None", keys_fn())
    raw = getattr(config, "allowed_provider_builds", None)
    if raw is None:
        return None
    return frozenset(item.key() for item in raw)


def _refuse_disallowed_provider_build(detail: str) -> None:
    raise RequestRefusedError(
        "cruxible.provider.build_not_allowed",
        f"{detail}; nothing was prepared, registered or proposed",
        repair=HandEditRepair(
            hand_edit=HandEditInstruction(
                target=str(PROVIDER_RUNTIME_CONFIG_PATH),
                required_change=(
                    "Add the exact {package, version, wheel_sha256, lock_sha256} entry to "
                    "allowed_provider_builds in the daemon's provider runtime configuration, "
                    "or install an allowlisted provider build."
                ),
            )
        ),
    )


def _require_allowed_partial(
    allowed_builds: frozenset[AllowedProviderBuildKey] | None,
    *,
    package: str | None = None,
    version: str | None = None,
    wheel_sha256: str | None = None,
    lock_sha256: str | None = None,
) -> None:
    """Fail closed before fetching or building when no allowlist entry can match."""

    if allowed_builds is None:
        return
    if not allowed_builds:
        _refuse_disallowed_provider_build(
            "daemon allowed_provider_builds is empty and permits no external provider builds"
        )
    for entry_pkg, entry_ver, entry_wheel, entry_lock in allowed_builds:
        if package is not None and entry_pkg != package:
            continue
        if version is not None and entry_ver != version:
            continue
        if wheel_sha256 is not None and entry_wheel != wheel_sha256:
            continue
        if lock_sha256 is not None and entry_lock != lock_sha256:
            continue
        return
    parts: list[str] = []
    if package is not None:
        parts.append(f"package={package}")
    if version is not None:
        parts.append(f"version={version}")
    if wheel_sha256 is not None:
        parts.append(f"wheel={wheel_sha256[:19]}")
    if lock_sha256 is not None:
        parts.append(f"lock={lock_sha256[:19]}")
    label = ", ".join(parts) if parts else "requested build"
    _refuse_disallowed_provider_build(
        f"provider build ({label}) is not permitted by daemon allowed_provider_builds"
    )


def _require_allowed_exact_build(
    allowed_builds: frozenset[AllowedProviderBuildKey] | None,
    *,
    package: str,
    version: str,
    wheel_sha256: str,
    lock_sha256: str,
) -> None:
    if allowed_builds is None:
        return
    if (package, version, wheel_sha256, lock_sha256) in allowed_builds:
        return
    _refuse_disallowed_provider_build(
        f"provider build {package}=={version} (wheel {wheel_sha256[:19]}, "
        f"lock {lock_sha256[:19]}) is not permitted by daemon allowed_provider_builds"
    )


def _require_allowed_provider_artifact(
    allowed_builds: frozenset[AllowedProviderBuildKey] | None,
    provider: ProviderAny,
) -> None:
    if allowed_builds is None:
        return
    key = provider_build_identity_tuple(provider)
    if key is None:
        _refuse_disallowed_provider_build(
            f"provider {provider.identity.name} lacks exact distribution and lock identity "
            "required by daemon allowed_provider_builds"
        )
    assert key is not None
    package, version, wheel_sha256, lock_sha256 = key
    _require_allowed_exact_build(
        allowed_builds,
        package=package,
        version=version,
        wheel_sha256=wheel_sha256,
        lock_sha256=lock_sha256,
    )


def _refuse_unexpected_build(package: str, what: str, served: str, expected: str) -> None:
    if served == expected:
        return
    raise RequestRefusedError(
        "cruxible.provider.index_build_differs",
        f"the provider index serves {package} with {what} {served[:19]}, not the build "
        f"expected ({expected[:19]}); nothing was prepared, registered or proposed",
        repair=HandEditRepair(
            hand_edit=HandEditInstruction(
                target="provider_index_urls in the daemon's provider runtime configuration",
                required_change=(
                    "Point the provider index at one that serves the published build the "
                    "kit names, or rebuild the kit against the build this index serves."
                ),
            )
        ),
    )


def _index_source_files(
    release: IndexRelease,
    index_urls: tuple[str, ...],
    custody: Path,
    expected: ExpectedProviderBuild | None = None,
    *,
    offline: bool = False,
    allowed_builds: frozenset[AllowedProviderBuildKey] | None = None,
) -> tuple[Path, Path, tuple[Path, ...]]:
    transport = _index_transport(index_urls, offline=offline)
    wheel = custody / release.filename
    _write(wheel, fetch_release(release, index_urls, transport))
    lock = custody / "uv.lock"
    _write(lock, embedded_lock(wheel))
    locked = toolchain("resolution").load_uv_lock(lock)
    if expected is not None:
        # Before any sibling is fetched or any environment prepared.
        _refuse_unexpected_build(
            release.name, "an embedded lock", locked.lock_sha256, expected.lock_sha256
        )
    if allowed_builds is not None:
        wheel_pin = toolchain("wheels").wheel_pin(wheel)
        _require_allowed_exact_build(
            allowed_builds,
            package=wheel_pin.name,
            version=wheel_pin.version,
            wheel_sha256=wheel_pin.artifact_id,
            lock_sha256=locked.lock_sha256,
        )
    # The lock names the provider's first-party siblings (its runtime) by path.
    # Each comes from the index that listed the provider, at its locked version.
    dependencies = []
    for row in sorted(locked.packages, key=lambda item: item["name"]):
        if row["name"] == release.name or "registry" in row.get("source", {}):
            continue
        sibling = find_release((release.index_url,), row["name"], str(row["version"]), transport)
        path = custody / sibling.filename
        _write(path, fetch_release(sibling, index_urls, transport))
        dependencies.append(path)
    return wheel, lock, tuple(dependencies)


def _source_files(
    instance: PlaybillInstance,
    operator: ProviderRuntimeOperator,
    request: ProviderInstallRequest,
    custody: Path,
    release: IndexRelease | None,
    expected: ExpectedProviderBuild | None = None,
    *,
    allowed_builds: frozenset[AllowedProviderBuildKey] | None = None,
) -> tuple[Path, Path, tuple[Path, ...]]:
    enforce_customer_code_execution_supported()
    if release is not None:
        return _index_source_files(
            release,
            _index_urls(operator),
            custody,
            expected,
            offline=request.offline,
            allowed_builds=allowed_builds,
        )
    if request.package is None:
        assert request.wheel is not None and request.lock_digest is not None
        access = BodyAccessContext(principal_id="provider-installation", can_read_body=True)
        for item in (request.wheel, *request.dependencies):
            _write(custody / item.filename, instance.body_store().read(item.digest, access=access))
        lock = custody / "uv.lock"
        _write(lock, instance.body_store().read(request.lock_digest, access=access))
        wheel_path = custody / request.wheel.filename
        if allowed_builds is not None:
            wheel_pin = toolchain("wheels").wheel_pin(wheel_path)
            locked = toolchain("resolution").load_uv_lock(lock)
            _require_allowed_exact_build(
                allowed_builds,
                package=wheel_pin.name,
                version=wheel_pin.version,
                wheel_sha256=wheel_pin.artifact_id,
                lock_sha256=locked.lock_sha256,
            )
        return (
            wheel_path,
            lock,
            tuple(custody / item.filename for item in request.dependencies),
        )
    projects = _repository_projects(operator)
    if request.package not in {item.name for item in _repository_packages(operator)}:
        raise ConfigError("provider package is not in the configured repository")
    project = projects[request.package]
    lock = custody / "uv.lock"
    _write(lock, (project / "uv.lock").read_bytes())
    locked = toolchain("resolution").load_uv_lock(lock)
    _require_allowed_partial(
        allowed_builds,
        package=request.package,
        lock_sha256=locked.lock_sha256,
    )
    # The root and every local dependency come from this configured repository;
    # all other dependencies remain constrained by lock hashes and index policy.
    names = {request.package}
    names.update(row["name"] for row in locked.packages if "registry" not in row.get("source", {}))
    uv = uv_executable()
    wheels = {}
    for name in sorted(names):
        if name not in projects:
            raise ConfigError(f"local dependency {name!r} is absent from the configured repository")
        output = custody / ("build-" + name)
        output.mkdir(exist_ok=True, mode=0o700)
        # This is an administrative build, gated by the caller before checkout
        # code can run. Provider invocation/probes use the supervised runtime.
        subprocess.run(
            (uv, "build", "--wheel", "--offline", "--out-dir", str(output), str(projects[name])),
            check=True,
            capture_output=True,
            timeout=180,
        )
        built = tuple(output.glob("*.whl"))
        if len(built) != 1:
            raise ConfigError("provider build did not produce exactly one wheel")
        wheels[name] = custody / built[0].name
        _write(wheels[name], built[0].read_bytes())
        shutil.rmtree(output, ignore_errors=True)
    if allowed_builds is not None:
        wheel_pin = toolchain("wheels").wheel_pin(wheels[request.package])
        _require_allowed_exact_build(
            allowed_builds,
            package=wheel_pin.name,
            version=wheel_pin.version,
            wheel_sha256=wheel_pin.artifact_id,
            lock_sha256=locked.lock_sha256,
        )
    return (
        wheels[request.package],
        lock,
        tuple(path for name, path in sorted(wheels.items()) if name != request.package),
    )


def _refuse_unproven_provider(
    provider: BuiltProvider,
    sibling_control_domains: frozenset[str],
) -> None:
    """The Provider law, before anything is proposed, over what the build carries.

    Every operation pin resolves to the build's own carried copy (the instance's
    Contracts are never read), nothing serves a ``workspace.`` capability, no
    refusal code it declares is one the runtime reserves, and a new build joins
    its name's control domain: a disagreement is refused here, typed, rather
    than as a blocked proposal.
    """

    from cruxible_core.providers.provider_runtime_contract import (
        PROVIDER_RUNTIME_RESERVED_REFUSAL_CODES,
    )

    path = provider_path(provider.identity.name)
    law = evaluate_provider_law(
        provider,
        path=path,
        predecessor=None,
        reserved_refusal_codes=PROVIDER_RUNTIME_RESERVED_REFUSAL_CODES,
        sibling_control_domains=sibling_control_domains,
    )
    if law.verdict == "accepted":
        return
    diagnostic = law.diagnostics[0]
    if diagnostic.code == "cruxible.provider.control_domain_differs":
        raise RequestRefusedError(
            diagnostic.code,
            diagnostic.message,
            repair=HandEditRepair(
                hand_edit=HandEditInstruction(
                    target="the install request's control_domain (--control-domain)",
                    required_change="Install the build under its name's control domain.",
                )
            ),
        )
    raise RequestRefusedError(
        diagnostic.code,
        f"{provider.provider_name} cannot install here: {diagnostic.message}",
        repair=HandEditRepair(
            hand_edit=HandEditInstruction(
                target=f"the {provider.provider_name} package's operations",
                required_change=(
                    "Carry every Contract the operations reach, pinned by digest, serve no "
                    "workspace. capability, and declare only refusal codes the provider "
                    "runtime does not reserve."
                ),
            )
        ),
    )


def _carried_from_newest(
    instance: PlaybillInstance, tree: Mapping[str, bytes], name: str, accepted_oid: str
) -> ProviderAny | None:
    """The most recently registered live build of ``name``: a new build carries its
    independently governed signing keys and capture declarations."""

    from cruxible_core.providers.builds import indexed_newest_provider

    coordinate = instance.coordinate_for_oid(accepted_oid)
    with instance.bind_accepted_projection(coordinate) as projection:
        chosen = indexed_newest_provider(projection.typed.connection, name)
    return None if chosen is None else parse_provider(tree[chosen.path], path=chosen.path)


def _definition_changes(
    instance: PlaybillInstance,
    document: PackageRegistrationDocumentV1,
    provider: PackageRuntimeProvider,
    accepted_oid: str,
) -> tuple[Mapping[str, bytes], tuple[str, ...], BuiltProvider]:
    """The paths an install adds: the build's own path. No existing Provider is
    written, so no live definition owes a successor and the install never strands
    one. Every operation Contract is pinned to the package's own carried copy."""

    tree = instance.immutable_tree_at(accepted_oid)
    candidate = fork_tree(tree)
    changed: list[str] = []
    runtime = provider.runtime_artifact
    assert isinstance(runtime.distribution, ProviderLocalDistributionPin)
    assert runtime.local_env is not None
    desired: BuiltProvider = document.provider_definition(
        distribution=runtime.distribution,
        local_env=runtime.local_env,
        control_domain=provider.control_domain,
        operations=document.pinned_operations(),
    )
    path = provider_path(desired.identity.name)
    current_bytes = tree.get(path)
    if current_bytes is not None:
        current = parse_provider(current_bytes, path=path)
        if current.lifecycle.state != "live":
            raise RequestRefusedError(
                "cruxible.provider.build_retired",
                f"build {desired.identity.name} is retired here; installing it again would "
                "restore it silently",
                repair=RepairOperation(operation="cruxible.provider.list"),
            )
        governed = {
            "lifecycle",
            "signing_keys",
            "capture_contract_digests",
            "capture_contracts",
            "upstream_provenance",
            "artifact_format",
            "pins",
        }
        if current.model_dump(exclude=governed) != desired.model_dump(exclude=governed):
            # One wheel and lock name one build on every host; a different
            # environment here for the same build is not a new build.
            raise RequestRefusedError(
                "cruxible.provider.build_rematerialized",
                f"build {desired.identity.name} is installed here with another runtime "
                "(environment or operations); the same wheel and lock name one build",
                repair=HandEditRepair(
                    hand_edit=HandEditInstruction(
                        target=f"the {desired.provider_name} package",
                        required_change="Publish a new version to install a different build.",
                    )
                ),
            )
        assert is_provider_build(current)
        return candidate, tuple(sorted(changed)), current
    carried = _carried_from_newest(instance, tree, desired.provider_name, accepted_oid)
    if carried is not None:
        # Independently governed signing and capture configuration follows the
        # name from its most recent build to the new one.
        metadata: dict[str, Any] = {
            "signing_keys": carried.signing_keys,
            "upstream_provenance": carried.upstream_provenance,
        }
        from cruxible_client.contracts.artifacts import ArtifactNameRef
        from cruxible_client.contracts.dependencies import dependency_pins

        metadata["capture_contracts"] = tuple(
            ArtifactNameRef(target=pin.target)
            for pin in dependency_pins(carried)
            if pin.role == "capture-contract"
        )
        desired = desired.model_copy(update=metadata)
        desired = type(desired).model_validate(desired.model_dump(mode="json"))
    with instance.bind_accepted_projection(instance.coordinate_for_oid(accepted_oid)) as projection:
        siblings = frozenset(
            row[0]
            for row in projection.typed.connection.execute(
                "SELECT control_domain FROM main.provider_control_domains WHERE provider_name=?",
                (desired.provider_name,),
            )
        )
    _refuse_unproven_provider(desired, siblings)
    candidate[path] = render_provider(desired)
    changed.append(path)
    return candidate, tuple(sorted(changed)), desired


@dataclass(frozen=True)
class _InstallMove:
    """A build move laid over an install's candidate: the Lines moved to the build,
    their carried automation and what stopped, or why the move cannot be made."""

    moved: tuple[ProviderRepinV1, ...] = ()
    automation_carries: tuple[AutomationCarryV1, ...] = ()
    stops: tuple[StoppedAutomationV1, ...] = ()
    refused: str | None = None

    def fields(self) -> dict[str, Any]:
        return {
            "moved": self.moved,
            "automation_carries": self.automation_carries,
            "stops": self.stops,
        }


def _with_build_move(
    instance: PlaybillInstance,
    base: AcceptedProjectionCoordinate,
    candidate: Mapping[str, bytes],
    changed: tuple[str, ...],
    build: BuiltProvider,
    only: tuple[str, ...],
) -> tuple[Mapping[str, bytes], tuple[str, ...], _InstallMove]:
    """The install's candidate with ``provider move --to <build>`` in the same change.

    Exactly what ``provider move`` writes once the build is accepted, computed
    against the candidate that adds it: each live Line binding another build of
    the name moves to this build (``only`` narrows them), Mandates carry with
    their Lines, and under compiler revision 74 an observation-only settle grant
    the move leaves pure and non-widening keeps settle (the law judges the old
    side from the parent tree and the new side from this candidate). Cost: the
    moved Lines and their dependents, from the maintained reverse pins.
    """

    from collections import ChainMap

    from cruxible_client.contracts.artifacts import ArtifactIdentity
    from cruxible_core.compiler.compiler import admits_revision_74
    from cruxible_core.providers.build_moves import Mover, build_move, settle_changes
    from cruxible_core.providers.builds import indexed_move_pinners

    tree = instance.immutable_tree_at(base.git_oid)
    added = {path: candidate[path] for path in changed}
    target = build.identity.name
    view: Mapping[str, bytes] = ChainMap(added, cast("dict[str, bytes]", tree))
    movers = []
    moves = {}
    with instance.bind_accepted_projection(base) as projection:
        connection = projection.typed.connection
        for identity, path, source in indexed_move_pinners(
            connection, build.provider_name, "Provider:" + target, only
        ):
            kind, _, name = identity.partition(":")
            movers.append(
                Mover(
                    ArtifactIdentity(kind=kind, name=name), path, source.partition(":")[2], target
                )
            )
            if source not in moves:
                moves[source] = build_move(view, source.partition(":")[2], target)
        observation_settle = admits_revision_74(base.compiler)
        settled = settle_changes(
            tree,
            writes=added,
            connection=connection,
            movers=movers,
            moves=moves,
            by_name=True,
            retain_observation_settle=observation_settle,
            settle_demotion="line_changed" if observation_settle else "compiler_revision",
        )
    outcome = _InstallMove(
        moved=tuple(settled.repins),
        automation_carries=tuple(settled.automation_carries),
        stops=tuple(settled.stops),
    )
    if settled.refused or any(item.action == "refused" for item in settled.repins):
        detail = "; ".join(settled.refused) or "one or more Lines cannot move to this build"
        return candidate, changed, replace(outcome, refused=detail)
    moved = fork_tree(tree)
    for path, content in settled.writes.items():
        moved[path] = content
    return moved, tuple(sorted({*changed, *settled.writes})), outcome


_PREPARED_PROVIDER: TypeAdapter[ProviderAny] = TypeAdapter(ProviderAny)


def _prepared_provider(value: object) -> PackageRuntimeProvider:
    """A retained preparation's Provider, in whichever format it was written.

    Only its runtime pins, implementations and control domain are read: the
    build an install proposes is always derived again from the package document.
    """

    provider = _PREPARED_PROVIDER.validate_python(value)
    if not is_package_runtime_provider(provider):
        raise ConfigError("a retained provider preparation names no package runtime")
    return provider


def _retained_registration(
    prepared_path: Path,
) -> tuple[PackageRegistrationDocumentV1, PackageRuntimeProvider]:
    """A retained preparation's registration document and Provider."""

    saved = json.loads(prepared_path.read_bytes())
    return (
        PackageRegistrationDocumentV1.model_validate(saved["document"]),
        _prepared_provider(saved["provider"]),
    )


def _repository_fingerprint(operator: ProviderRuntimeOperator, package: str) -> str:
    """An install request names the current checkout bytes, never just its label.

    This is install-time work only. Include local dependencies and build inputs;
    scratch/cache/output directories cannot affect the retained source identity.
    """
    projects = _repository_projects(operator)
    if package not in projects:
        raise ConfigError("provider package is absent from the configured repository")
    skipped = {
        ".git",
        ".venv",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        "dist",
        "build",
    }
    lock = toolchain("resolution").load_uv_lock(projects[package] / "uv.lock")
    names = {package} | {
        row["name"] for row in lock.packages if "registry" not in row.get("source", {})
    }
    files = {}
    for name in sorted(names):
        if name not in projects:
            raise ConfigError(f"local dependency {name!r} is absent from the configured repository")
        root = projects[name]
        for directory, subdirs, filenames in os.walk(root):
            subdirs[:] = sorted(item for item in subdirs if item not in skipped)
            for item in (*subdirs, *sorted(filenames)):
                path = Path(directory) / item
                if path.is_symlink():
                    raise ConfigError("provider source checkout must not contain symlinks")
                if path.is_file():
                    relative = path.relative_to(root).as_posix()
                    files[name + "/" + relative] = hashlib.sha256(path.read_bytes()).hexdigest()
    return canonical_digest("playbill-provider-repository-source-v1", files)


def service_install_provider(
    instance: PlaybillInstance,
    *,
    operator: ProviderRuntimeOperator,
    request: ProviderInstallRequest,
    actor_id: str,
    timestamp: str,
    expected_build: ExpectedProviderBuild | None = None,
) -> ProviderInstallResult:
    """Install one package and propose its registration (lands if the policy allows).

    A transferred wheel (a kit's bundled provider among them) resolves its
    registry dependencies from custody and the operator's configured indexes, or
    from the default index, PyPI, when none is configured, as an install by name
    does. A configured repository's checkout keeps to its configured indexes.
    The lock's hashes pin every dependency either way. ``expected_build`` pins an
    install by name (a kit's default provider) to one published wheel and lock.
    """

    instance.require_writable()
    enforce_customer_code_execution_supported()
    op_config = _operator_operational_config(operator)
    from cruxible_core.runtime.execution_policy import hosted_server_profile

    allowed_builds = _allowed_builds_from_config(op_config)
    if hosted_server_profile() and allowed_builds is None:
        allowed_builds = frozenset()
    if allowed_builds is not None and not allowed_builds:
        _require_allowed_partial(allowed_builds)
    source: str | dict[str, str] | None = None
    release = None
    if request.package and op_config.provider_repository is not None:
        if request.version is not None:
            raise ConfigError(
                "a configured provider repository installs its checkout version, never an "
                "exact release"
                + (
                    "; a kit's default provider names one, so install the repository's build "
                    "with provider install first (the kit's default is then satisfied) or add "
                    "the kit on a daemon without provider_repository"
                    if expected_build is not None
                    else ""
                )
            )
        _require_allowed_partial(allowed_builds, package=request.package)
        with package_preparation_errors():
            source = _repository_fingerprint(operator, request.package)
    elif request.package:
        _require_allowed_partial(
            allowed_builds,
            package=request.package,
            version=request.version,
        )
        index_urls = _index_urls(operator)
        if request.offline:
            local_index_urls = tuple(url for url in index_urls if url.startswith("file:"))
            if local_index_urls:
                index_urls = local_index_urls
        with package_preparation_errors():
            release = find_release(
                index_urls,
                request.package,
                request.version,
                _index_transport(index_urls, offline=request.offline),
            )
        if expected_build is not None:
            # The index's listing names the wheel's hash: refuse before fetching it.
            _refuse_unexpected_build(
                release.name, "a wheel", "sha256:" + release.sha256, expected_build.wheel_sha256
            )
        _require_allowed_partial(
            allowed_builds,
            package=release.name,
            version=release.version,
            wheel_sha256="sha256:" + release.sha256,
        )
        source = {"index": release.index_url, "wheel": release.filename, "sha256": release.sha256}
    elif request.wheel is not None and request.lock_digest is not None:
        _require_allowed_partial(
            allowed_builds,
            wheel_sha256=request.wheel.digest,
            lock_sha256=request.lock_digest,
        )
    if expected_build is not None and release is None:
        raise ConfigError("an expected build pins only an install by name from a provider index")
    identifier = "sha256:" + canonical_digest(
        "playbill-provider-installation-request-v1",
        {
            # The preparation is the package's alone: whether its registration
            # also moves Lines or forbids network fetches never changes what is prepared.
            "request": request.model_dump(
                mode="json",
                exclude={"reverify", "dry_run", "at", "move", "move_only", "offline"},
            ),
            "source": source,
        },
    )
    directory = (
        instance.root / "exhaust" / "provider-installations" / identifier.removeprefix("sha256:")
    )
    with change_scope(
        instance,
        dry_run=request.dry_run,
        at=request.at,
        kind="direct",
        operation="cruxible.provider.install",
        describe=f"installing provider {request.package or 'wheel'}",
    ) as mode:
        if mode.previewing:
            return _preview_installation(
                instance,
                mode,
                request,
                identifier,
                directory,
                actor_id,
                timestamp,
                allowed_builds=allowed_builds,
            )
    refuse_write_while_previewing("provider installation")
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (directory / "installation.lock").open("a+b") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        try:
            return _install_locked(
                instance,
                operator,
                request,
                identifier,
                directory,
                actor_id,
                timestamp,
                source,
                release,
                mode=mode,
                expected_build=expected_build,
                allowed_builds=allowed_builds,
            )
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def _preview_installation(
    instance: PlaybillInstance,
    mode: ChangeMode,
    request: ProviderInstallRequest,
    identifier: str,
    directory: Path,
    actor_id: str,
    timestamp: str,
    *,
    allowed_builds: frozenset[AllowedProviderBuildKey] | None = None,
) -> ProviderInstallResult:
    """What an install would do, with nothing fetched, built, registered or proposed (R12).

    The package's definitions come out of preparing it -- fetching its wheels
    and building its environment -- which is itself a write. So a package
    already prepared on this daemon has its registration evaluated on the
    proposal path exactly as the install would propose it; one not yet prepared
    is reported as the fetch and build it would need, with nothing evaluated.
    """

    prepared_path = directory / "prepared.json"
    name = request.package or "transferred wheel"
    assert mode.head is not None
    # The v1 exception (r12-scope-1001): validation only, labelled as such.
    label: dict[str, Any] = {
        "preview_scope": "validation_only",
        "coordinate": AcceptedCoordinate.from_internal(mode.head),
    }
    if not prepared_path.is_file():
        if (
            allowed_builds is not None
            and request.package is None
            and request.wheel is not None
            and request.lock_digest is not None
        ):
            access = BodyAccessContext(principal_id="provider-installation", can_read_body=True)
            with tempfile.TemporaryDirectory(prefix="cruxible-allowlist-preview-") as tmpdir:
                wheel_path = Path(tmpdir) / request.wheel.filename
                lock_path = Path(tmpdir) / "uv.lock"
                wheel_path.write_bytes(
                    instance.body_store().read(request.wheel.digest, access=access)
                )
                lock_path.write_bytes(
                    instance.body_store().read(request.lock_digest, access=access)
                )
                with package_preparation_errors():
                    wheel_pin = toolchain("wheels").wheel_pin(wheel_path)
                    locked = toolchain("resolution").load_uv_lock(lock_path)
            _require_allowed_exact_build(
                allowed_builds,
                package=wheel_pin.name,
                version=wheel_pin.version,
                wheel_sha256=wheel_pin.artifact_id,
                lock_sha256=locked.lock_sha256,
            )
        return ProviderInstallResult(
            installation_id=identifier,
            provider_id=name,
            status="would_install",
            installed=False,
            registered=False,
            not_run=("package_preparation", "deployment_readiness", "registration"),
            **label,
            detail=(
                f"would fetch and build {name} and then propose its definitions; the "
                "registration is evaluated once the package is prepared, so preview it again "
                "after installing reports it prepared"
            ),
        )
    document, provider = _retained_registration(prepared_path)
    _require_allowed_provider_artifact(allowed_builds, provider)
    candidate_tree, changed, build = _definition_changes(
        instance, document, provider, mode.head.git_oid
    )
    registered = not changed
    move = _InstallMove()
    if request.move:
        candidate_tree, changed, move = _with_build_move(
            instance, mode.head, candidate_tree, changed, build, request.move_only
        )
        if move.refused is not None:
            return ProviderInstallResult(
                installation_id=identifier,
                provider_id=build.provider_name,
                build=build.identity.name,
                status="would_install",
                installed=True,
                registered=registered,
                not_run=("package_preparation", "deployment_readiness"),
                **label,
                **move.fields(),
                detail=f"the move would block: {move.refused}",
            )
    if not changed:
        return ProviderInstallResult(
            installation_id=identifier,
            provider_id=build.provider_name,
            build=build.identity.name,
            status="would_install",
            installed=True,
            registered=True,
            not_run=("package_preparation", "deployment_readiness"),
            **label,
            **move.fields(),
            detail="prepared and registered already; an install changes no definition",
        )
    suffix = _registration_suffix(mode.head, candidate_tree, changed)
    admitted = admit_change_set(
        instance,
        mode,
        actor_id=actor_id,
        request=ProposalAdmissionRequest(
            target_ref=f"refs/proposals/{actor_id}/provider-install-{suffix}",
            proposed_base_oid=mode.head.git_oid,
        ),
        candidate_tree=candidate_tree,
        timestamp=timestamp,
    )
    return ProviderInstallResult(
        installation_id=identifier,
        provider_id=build.provider_name,
        build=build.identity.name,
        status="would_install",
        installed=True,
        registered=registered,
        candidate_digest=admitted.candidate_digest,
        not_run=("package_preparation", "deployment_readiness"),
        **label,
        **move.fields(),
        detail=(
            admitted.refusal_detail()
            if not admitted.admitted
            else "would propose its definitions"
            + (" (approval required)" if admitted.approval_required else " and activate them")
        ),
    )


def _registration_suffix(
    base: AcceptedProjectionCoordinate, candidate: Mapping[str, bytes], changed: tuple[str, ...]
) -> str:
    """The proposal ref suffix of one registration: its base and exact members, so a
    retry finds the same pending proposal and any other change names another."""

    return canonical_digest(
        "playbill-provider-registration-target-v1",
        {
            "base": base.semantic_root,
            "members": {path: candidate[path].hex() for path in changed},
        },
    ).removeprefix("sha256:")


def _refuse_unavailable_lane(operator: ProviderRuntimeOperator) -> None:
    """Refuse with the lane's own cause and repair when it cannot hold deployments."""

    if operator.process_leases is not None and operator.unavailable_reason is None:
        return
    refusal = operator.lane_refusal()
    message = refusal.refusal_message
    if refusal.code != PROVIDER_RUNTIME_DIRECTORY_UNAVAILABLE:
        # The precondition names its cause itself; any other lane failure is
        # said by the lane reason `server status` also reports.
        message = f"{message}: {operator.unavailable_reason}"
    raise ProviderLaneRefusedError(
        refusal.code, message, repair=served_repair_for_refusal(refusal.code)
    )


def _register_deployment(
    operator: ProviderRuntimeOperator,
    configured: ProviderDeploymentConfigV1,
    provider: PackageRuntimeProvider,
) -> None:
    """Publish the deployment; an operator config that already names it otherwise refuses typed.

    The operator config never replaces an admitted deployment, so an entry for
    this digest with other custody (a config copied from another state root, or
    one left behind by an earlier environment) is the operator's to remove.
    """

    try:
        operator.register_deployment(configured, provider=provider)
    except ProviderLocalRuntimeRefused as exc:
        if exc.code != "environment_divergence":
            raise
        digest = configured.deployment_digest
        raise RequestRefusedError(
            "cruxible.provider.deployment_config_conflict",
            f"{PROVIDER_RUNTIME_CONFIG_PATH} already records deployment {digest} with other "
            "custody (a stale or copied operator config); an install never overwrites it",
            repair=HandEditRepair(
                hand_edit=HandEditInstruction(
                    target=str(PROVIDER_RUNTIME_CONFIG_PATH),
                    required_change=(
                        f"Remove the deployments entry whose deployment_digest is {digest}, "
                        "then install again; the retained preparation registers this root's "
                        "own environment."
                    ),
                )
            ),
        ) from exc


@dataclass(frozen=True)
class PreparedProviderRegistration:
    """One provider prepared during an atomic kit add, ready to register and
    merge into the kit's single combined candidate tree."""

    provider_id: str
    build: BuiltProvider
    path: str
    rendered: bytes
    operator: ProviderRuntimeOperator
    configured: ProviderDeploymentConfigV1
    prepared_path: Path
    document: PackageRegistrationDocumentV1
    provider: PackageRuntimeProvider
    rewrite_prepared: bool
    operations: tuple[ProviderOperationReadiness, ...]
    already_registered: bool


class BatchedProviderPreparations:
    """The providers one ``kit add`` prepares for its single combined proposal.

    While collecting, ``service_install_provider`` prepares and verifies each
    package (fetch, build, wheel and lock hashes) and derives its ProviderBuild
    against ``base_oid``, but registers no deployment and proposes nothing. The
    kit adds every build to its own candidate tree (``writes``) and calls
    ``register_all`` only once every provider prepared and every kit-level check
    passed: a refusal before then leaves only retained preparations (exhaust),
    never a registered deployment or an admitted proposal. ``register_all`` runs
    just before the kit submits, as a lone install registers before it proposes,
    so admission refusing the combined candidate leaves those deployments
    registered with no accepted build (registration grants no execution).

    Shared environment use pins (``LOCK_SH`` on stable ``.use.lock`` files) are
    held on ``_env_pins`` across batch preparation, ``register_all``, and the
    kit's proposal admission, and are released when ``release_pins`` is called
    or when the batch object goes out of scope.
    """

    def __init__(self, *, base_oid: str) -> None:
        self.base_oid = base_oid
        self.items: list[PreparedProviderRegistration] = []
        self._registered = False
        self._env_pins = ExitStack()
        self._finalizer = weakref.finalize(self, self._env_pins.close)

    def release_pins(self) -> None:
        """Release all shared environment use pins held for this batch."""

        self._finalizer()

    def register_all(self) -> None:
        """Publish every prepared deployment, each under its installation's lock."""

        if self._registered:
            return
        for item in self.items:
            with (item.prepared_path.parent / "installation.lock").open("a+b") as lock:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
                try:
                    _register_deployment(item.operator, item.configured, item.provider)
                    if item.rewrite_prepared:
                        _write(
                            item.prepared_path,
                            canonical_bytes(
                                {
                                    "document": item.document.model_dump(mode="json"),
                                    "provider": item.provider.model_dump(mode="json"),
                                    "deployment": item.configured.model_dump(mode="json"),
                                }
                            ),
                        )
                finally:
                    fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
        self._registered = True

    def writes(self) -> dict[str, bytes]:
        """Each prepared build's ProviderBuild bytes at its path, for the kit's candidate."""

        return {item.path: item.rendered for item in self.items if not item.already_registered}


_BATCHED_PREPARATIONS: ContextVar[BatchedProviderPreparations | None] = ContextVar(
    "cruxible_batched_provider_preparations", default=None
)
_ACTIVE_ENV_PINS: ContextVar[ExitStack | None] = ContextVar(
    "cruxible_active_provider_env_pins", default=None
)


@contextmanager
def collect_provider_preparations(*, base_oid: str) -> Iterator[BatchedProviderPreparations]:
    """Within this block, a provider install prepares into the batch and proposes nothing.

    A move install (``request.move``) is never batched: a kit moves Lines itself.
    """

    batch = BatchedProviderPreparations(base_oid=base_oid)
    token = _BATCHED_PREPARATIONS.set(batch)
    try:
        yield batch
    except BaseException:
        batch.release_pins()
        raise
    finally:
        _BATCHED_PREPARATIONS.reset(token)


def _environment_pin_keys(
    configured: Any,
    provider: Any,
) -> tuple[tuple[str, str], ...]:
    """Extract ``(lock_hex, env_dirname)`` keys for one prepared provider."""

    keys: list[tuple[str, str]] = []
    env_rel = getattr(configured, "environment_path", None)
    if isinstance(env_rel, str):
        parts = Path(env_rel).parts
        if len(parts) >= 3 and parts[-3] == "raw-locks":
            keys.append((parts[-2], parts[-1]))
    runtime = getattr(provider, "runtime_artifact", None)
    local_env = getattr(runtime, "local_env", None)
    if local_env is not None:
        lock_sha = getattr(local_env, "lock_sha256", None)
        mats = getattr(local_env, "materialization_digests", None)
        if isinstance(lock_sha, str) and lock_sha and isinstance(mats, Mapping):
            lock_hex = lock_sha.removeprefix("sha256:")
            for mat in mats.values():
                if isinstance(mat, str) and mat:
                    keys.append((lock_hex, mat.replace(":", "-")))
    return tuple(dict.fromkeys(keys))


def _pin_prepared_environment(
    cache_root: Path,
    env_pins: ExitStack | None,
    configured: Any,
    provider: Any,
) -> None:
    """Acquire shared use pins for *configured*/*provider* on *env_pins*."""

    if env_pins is None:
        return
    for lock_hex, env_name in _environment_pin_keys(configured, provider):
        if _is_safe_dirname(lock_hex) and _is_safe_dirname(env_name):
            env_pins.enter_context(pin_provider_environment(cache_root, lock_hex, env_name))


@dataclass(frozen=True)
class _PreparedInstallation:
    """A package prepared here: its registration document, Provider and deployment."""

    document: PackageRegistrationDocumentV1
    provider: PackageRuntimeProvider
    configured: ProviderDeploymentConfigV1
    deployment: Any
    #: The retained preparation must be rewritten (a newer verification proof).
    rewrite_prepared: bool


def _prepare_installation(
    instance: PlaybillInstance,
    operator: ProviderRuntimeOperator,
    request: ProviderInstallRequest,
    directory: Path,
    source: str | dict[str, str] | None,
    release: IndexRelease | None,
    expected_build: ExpectedProviderBuild | None,
    *,
    allowed_builds: frozenset[AllowedProviderBuildKey] | None = None,
) -> _PreparedInstallation:
    """The retained preparation of this installation, or a fresh one (fetch, build, verify)."""

    prepared_path = directory / "prepared.json"
    cache_root = operator.state_root / "provider-environments"
    env_pins = _ACTIVE_ENV_PINS.get()
    rewrite_prepared = False
    if prepared_path.exists():
        saved = json.loads(prepared_path.read_bytes())
        document = PackageRegistrationDocumentV1.model_validate(saved["document"])
        provider = _prepared_provider(saved["provider"])
        _require_allowed_provider_artifact(allowed_builds, provider)
        configured = ProviderDeploymentConfigV1.model_validate(saved["deployment"])
        _pin_prepared_environment(cache_root, env_pins, configured, provider)
        # If publication completed before a crash updating prepared.json, reuse
        # the newer operational proof. Never downgrade it to the cached V1 proof.
        published = next(
            (
                item
                for item in operator.config.deployments
                if item.deployment_digest == configured.deployment_digest
            ),
            None,
        )
        if (
            published is not None
            and published.model_dump(exclude={"installation_verification"})
            == configured.model_dump(exclude={"installation_verification"})
            and verification_format_upgrade(
                configured.installation_verification, published.installation_verification
            )
        ):
            configured = published
            rewrite_prepared = True
        if expected_build is not None:
            # A retained preparation of this listing: its lock is the one checked.
            assert provider.runtime_artifact.local_env is not None
            _refuse_unexpected_build(
                provider.provider_name,
                "an embedded lock",
                provider.runtime_artifact.local_env.lock_sha256,
                expected_build.lock_sha256,
            )
        deployment = operator._deployment(configured)
        shared_runtime_dir = operator.state_root / "provider-environments" / "runtimes"
        if request.reverify:
            verified = verify_provider_installation(
                provider, deployment, shared_runtime_dir=shared_runtime_dir
            )
            if verified != configured.installation_verification:
                if not verification_format_upgrade(configured.installation_verification, verified):
                    raise ConfigError("re-verification differs from retained installation")
                configured = configured.model_copy(update={"installation_verification": verified})
                deployment = operator._deployment(configured)
                rewrite_prepared = True
    else:
        # Before any build: a fresh installation's deployment needs the
        # Provider lane, so a lane that is down refuses here, naming its cause.
        _refuse_unavailable_lane(operator)
        custody = directory / "wheels"
        custody.mkdir(exist_ok=True, mode=0o700)
        with package_preparation_errors():
            wheel, lock_path, dependencies = _source_files(
                instance,
                operator,
                request,
                custody,
                release,
                expected_build,
                allowed_builds=allowed_builds,
            )
            if (
                release is None
                and request.package
                and _repository_fingerprint(operator, request.package) != source
            ):
                raise ConfigError("provider checkout changed during build; retry installation")

            prepared = prepare_provider_package(
                allowed_builds=allowed_builds,
                wheel=wheel,
                lock_path=lock_path,
                dependency_wheels=dependencies,
                cache_root=cache_root,
                extras=request.extras,
                control_domain=request.control_domain,
                index_urls=operator.config.provider_index_urls
                if release is None and request.package
                else _index_urls(operator),
                offline=request.offline,
                env_pins=env_pins,
            )

            def custody_files() -> Iterator[tuple[Path, str]]:
                for path in (wheel, lock_path, *dependencies):
                    with path.open("rb") as handle:
                        yield (
                            path.relative_to(custody),
                            hashlib.file_digest(handle, "sha256").hexdigest(),
                        )

            share_provider_files(
                cache_root, staging=custody, published=custody, files=custody_files()
            )
        document, provider, deployment = prepared.document, prepared.provider, prepared.deployment
        _require_allowed_provider_artifact(allowed_builds, provider)
        shared_runtime_dir = operator.state_root / "provider-environments" / "runtimes"
        verification = verify_provider_installation(
            provider, deployment, shared_runtime_dir=shared_runtime_dir
        )
        deployment = replace(deployment, installation_verification=verification)
        configured = ProviderDeploymentConfigV1.model_validate(
            dict(
                deployment_digest=deployment.deployment_digest,
                **{
                    name: str(getattr(deployment, name).relative_to(operator.state_root))
                    for name in (
                        "distribution_path",
                        "lock_path",
                        "environment_path",
                        "environment_manifest_path",
                        "interpreter_path",
                    )
                },
                environment_pin_key=deployment.environment_pin_key,
                provider_runtime_version=deployment.provider_runtime_version,
                installation_verification=verification,
            )
        )
        _write(
            prepared_path,
            canonical_bytes(
                {
                    "document": document.model_dump(mode="json"),
                    "provider": provider.model_dump(mode="json"),
                    "deployment": configured.model_dump(mode="json"),
                }
            ),
        )
        record_installation_index(directory.parent, directory.name, provider)
    return _PreparedInstallation(document, provider, configured, deployment, rewrite_prepared)


def _install_locked(
    instance: PlaybillInstance,
    operator: ProviderRuntimeOperator,
    request: ProviderInstallRequest,
    identifier: str,
    directory: Path,
    actor_id: str,
    timestamp: str,
    source: str | dict[str, str] | None,
    release: IndexRelease | None,
    *,
    mode: ChangeMode,
    expected_build: ExpectedProviderBuild | None = None,
    allowed_builds: frozenset[AllowedProviderBuildKey] | None = None,
) -> ProviderInstallResult:
    prepared_path = directory / "prepared.json"
    cache_root = operator.state_root / "provider-environments"
    batch = _BATCHED_PREPARATIONS.get()
    batched = batch is not None and not request.move
    with ExitStack() as local_pins:
        env_pins = batch._env_pins if batched and batch is not None else local_pins
        pin_token = _ACTIVE_ENV_PINS.set(env_pins)
        try:
            if allowed_builds is None:
                prepared = _prepare_installation(
                    instance,
                    operator,
                    request,
                    directory,
                    source,
                    release,
                    expected_build,
                )
            else:
                prepared = _prepare_installation(
                    instance,
                    operator,
                    request,
                    directory,
                    source,
                    release,
                    expected_build,
                    allowed_builds=allowed_builds,
                )
        finally:
            _ACTIVE_ENV_PINS.reset(pin_token)
        document, provider, configured = prepared.document, prepared.provider, prepared.configured
        deployment, rewrite_prepared = prepared.deployment, prepared.rewrite_prepared
        _require_allowed_provider_artifact(allowed_builds, provider)
        _pin_prepared_environment(cache_root, env_pins, configured, provider)
        # Before the deployment is registered: the Provider law holds against the
        # Contracts its operations pin.
        if batched and batch is not None:
            # A kit add: the build joins the kit's own candidate, derived at the base
            # the kit plans on; registration waits for the kit (register_all).
            candidate_tree, changed, build = _definition_changes(
                instance, document, provider, batch.base_oid
            )
            _require_allowed_provider_artifact(allowed_builds, build)
            _pin_prepared_environment(cache_root, env_pins, configured, build)
            registered = not changed
            path = provider_path(build.identity.name)
            rendered = candidate_tree[path] if changed else render_provider(build)
            operations = _operation_readiness(document, provider, deployment, operator, request)
            batch.items.append(
                PreparedProviderRegistration(
                    provider_id=build.provider_name,
                    build=build,
                    path=path,
                    rendered=rendered,
                    operator=operator,
                    configured=configured,
                    prepared_path=prepared_path,
                    document=document,
                    provider=provider,
                    rewrite_prepared=rewrite_prepared,
                    operations=operations,
                    already_registered=registered,
                )
            )
            return ProviderInstallResult(
                installation_id=identifier,
                provider_id=build.provider_name,
                build=build.identity.name,
                status="ready",
                installed=True,
                registered=registered,
                operations=operations,
                detail=(
                    "Installation and registration grant no execution permissions. "
                    "Runtime resources require verification."
                )
                if any(item.missing_requirements for item in operations)
                else None,
            )
        base = instance.accepted_coordinate()
        candidate_tree, changed, build = _definition_changes(
            instance, document, provider, base.git_oid
        )
        _require_allowed_provider_artifact(allowed_builds, build)
        _pin_prepared_environment(cache_root, env_pins, configured, build)
        registered = not changed
        move = _InstallMove()
        if request.move:
            candidate_tree, changed, move = _with_build_move(
                instance, base, candidate_tree, changed, build, request.move_only
            )
            if move.refused is not None:
                return ProviderInstallResult(
                    installation_id=identifier,
                    provider_id=build.provider_name,
                    build=build.identity.name,
                    status="blocked",
                    installed=True,
                    registered=registered,
                    **move.fields(),
                    detail=f"Nothing proposed; the move is blocked: {move.refused}",
                )
        _register_deployment(operator, configured, provider)
        if rewrite_prepared:
            _write(
                prepared_path,
                canonical_bytes(
                    {
                        "document": document.model_dump(mode="json"),
                        "provider": provider.model_dump(mode="json"),
                        "deployment": configured.model_dump(mode="json"),
                    }
                ),
            )
            record_installation_index(directory.parent, directory.name, provider)
        proposal_id = candidate_digest = None
        # ``registered``: the build is accepted; ``landed``: nothing this install
        # proposes (the build, and with ``move`` the Lines moved to it) is pending.
        landed = not changed
        activation_blocked = False
        settled_git_oid: str | None = None
        if changed:
            suffix = _registration_suffix(base, candidate_tree, changed)
            target = f"refs/proposals/{actor_id}/provider-install-{suffix}"
            pending = open_proposal_at_target(instance, target)
            if pending is None:
                with refusing_moved_head(instance, mode):
                    submitted = instance.proposal_service().submit(
                        actor=AuthenticatedActor(actor_id=actor_id),
                        request=ProposalAdmissionRequest(
                            target_ref=target, proposed_base_oid=base.git_oid
                        ),
                        candidate_tree=candidate_tree,
                        timestamp=timestamp,
                        confirm_head=mode.confirm_head,
                    )
                if (
                    submitted.evaluation.verdict != "candidate"
                    or submitted.evaluation.candidate_digest is None
                ):
                    return ProviderInstallResult(
                        installation_id=identifier,
                        provider_id=build.provider_name,
                        build=build.identity.name,
                        status="blocked",
                        installed=True,
                        registered=registered,
                        proposal_id=submitted.admission.proposal_id,
                        **move.fields(),
                        detail="Registration refused: "
                        + "; ".join(item.code for item in submitted.evaluation.diagnostics),
                    )
                proposal_id, candidate_digest = (
                    submitted.admission.proposal_id,
                    submitted.evaluation.candidate_digest,
                )
            else:
                proposal_id, candidate_digest = pending.proposal_id, pending.candidate_digest
            assert candidate_digest is not None
            evidence = instance.proposal_evidence().read_candidate(candidate_digest)
            if not evidence.approval_requirements:
                activation = service_activate_playbill_proposal(
                    instance,
                    proposal_id=proposal_id,
                    activated_by=actor_id,
                    trigger_provider_gc=False,
                )
                landed = activation.status == "accepted"
                settled_coord = getattr(activation, "accepted_coordinate", None)
                if landed and settled_coord is not None:
                    settled_git_oid = settled_coord.git_oid
                registered = registered or landed
                activation_blocked = not landed
        if changed and landed:
            _maybe_gc_after_install(
                instance,
                operator,
                current_dir=directory,
                provider_name=build.provider_name,
                moved_from_builds=tuple(
                    item.from_build for item in move.moved if item.action == "successor"
                ),
                settled_git_oid=settled_git_oid,
            )
        operations = _operation_readiness(document, provider, deployment, operator, request)
        return ProviderInstallResult(
            installation_id=identifier,
            provider_id=build.provider_name,
            build=build.identity.name,
            status="blocked"
            if activation_blocked
            else "awaiting_approval"
            if not landed
            else "blocked"
            if any(item.missing_requirements for item in operations)
            else "ready",
            installed=True,
            registered=registered,
            operations=tuple(operations),
            proposal_id=proposal_id,
            candidate_digest=candidate_digest,
            **move.fields(),
            detail=(
                "Installation and registration grant no execution permissions. "
                "Runtime resources require verification."
            )
            if any(item.missing_requirements for item in operations)
            else None,
        )


def _operation_readiness(
    document: PackageRegistrationDocumentV1,
    provider: PackageRuntimeProvider,
    deployment: Any,
    operator: ProviderRuntimeOperator,
    request: ProviderInstallRequest,
) -> tuple[ProviderOperationReadiness, ...]:
    """Operation readiness probes for one prepared provider deployment."""

    operations: list[ProviderOperationReadiness] = []
    prepared_entrypoints = {
        item.entrypoint: item.implementation_digest for item in provider.implementations
    }
    served = {
        item.entrypoint: sorted(
            op.name for op in document.operations if op.entrypoint == item.entrypoint
        )
        for item in document.manifest.implementations
    }
    for implementation in document.manifest.implementations:
        missing = [
            f"python extra: {extra}"
            for extra in implementation.requires_extras
            if extra not in request.extras
        ]
        for requirement in document.runtime_requirements:
            if (
                requirement.entrypoint != implementation.entrypoint
                or requirement.kind != "runtime_resource"
            ):
                continue
            available = False
            if (
                implementation.entrypoint in prepared_entrypoints
                and operator.process_leases is not None
            ):
                from cruxible_core.runtime.execution_policy import hosted_build_class

                output = run_package_probe(
                    deployment,
                    operator.process_leases,
                    reviewed_local=hosted_build_class(
                        provider, _allowed_builds_from_config(operator.config)
                    )
                    == "first_party_local",
                    build_digest=provider_digest(provider).tagged,
                    implementation_digest=prepared_entrypoints[implementation.entrypoint],
                    value={"entrypoint": requirement.probe_entrypoint},
                )
                available = output.get("available") is True
            if not available:
                missing.append(f"runtime resource: {requirement.name}")
        if implementation.entrypoint not in prepared_entrypoints and not missing:
            missing.append("compatible local Python implementation")
        operations.extend(
            ProviderOperationReadiness(
                operation=name,
                installed=implementation.entrypoint in prepared_entrypoints,
                missing_requirements=tuple(missing),
            )
            for name in served[implementation.entrypoint]
        )
    return tuple(operations)


_UNPREPARED_INSTALLATION_GRACE_SECONDS = 60.0


@dataclass(frozen=True)
class ProviderCustodyGcReport:
    """Summary of one mark-sweep pass over provider custody and environments."""

    removed_installations: tuple[Path, ...] = ()
    kept_installations: int = 0
    environments: ProviderEnvironmentGcReport = field(default_factory=ProviderEnvironmentGcReport)
    reclaimed_bytes: int = 0
    skipped_reason: str | None = None


@dataclass
class _ProviderReferences:
    """Provider builds, locks, environments, and deployments pinned by live state."""

    env_keys: set[tuple[str, str]] = field(default_factory=set)
    lock_hashes: set[str] = field(default_factory=set)
    deployment_digests: set[str] = field(default_factory=set)
    build_names: set[str] = field(default_factory=set)

    def update(self, other: _ProviderReferences) -> None:
        self.env_keys.update(other.env_keys)
        self.lock_hashes.update(other.lock_hashes)
        self.deployment_digests.update(other.deployment_digests)
        self.build_names.update(other.build_names)


def _operator_deployments(operator: Any) -> tuple[LocalProviderDeploymentV1, ...]:
    """Return registered operator deployments, tolerating lightweight test doubles."""

    raw = getattr(operator, "deployments", None)
    if isinstance(raw, Mapping):
        return tuple(raw.values())
    return ()


def _cas_wheel_deployment_env_info(
    deployment: LocalProviderDeploymentV1,
) -> tuple[str | None, str | None, str | None]:
    """Extract ``(dist_sha256, lock_hex, mat_dir)`` from a CAS-wheel deployment."""

    verification = deployment.installation_verification
    dist_sha = None if verification is None else verification.distribution_digest
    lock_hex: str | None = None
    mat_dir: str | None = None
    if verification is not None:
        lock_hex = str(verification.lock_digest).removeprefix("sha256:")
        mat_dir = str(verification.materialization_digest).replace(":", "-")
    parts = deployment.environment_path.parts
    if len(parts) >= 3 and parts[-3] == "raw-locks":
        lock_hex = lock_hex or parts[-2]
        mat_dir = mat_dir or parts[-1]
    return dist_sha, lock_hex, mat_dir


def _cas_wheel_deployments_for_pin_keys(
    *,
    operator: Any = None,
    deployments: Sequence[LocalProviderDeploymentV1] = (),
    pin_keys: Collection[str],
) -> tuple[LocalProviderDeploymentV1, ...]:
    """Resolve CAS-wheel deployments by ``environment_pin_key`` via O(|pin_keys|) index."""

    if not pin_keys:
        return ()
    indexed = getattr(operator, "cas_wheel_deployments_for_pin_keys", None)
    if callable(indexed):
        return tuple(indexed(pin_keys))
    wanted = set(pin_keys)
    pool = deployments if deployments else _operator_deployments(operator)
    return tuple(dep for dep in pool if dep.environment_pin_key in wanted)


def _cas_wheel_deployments_for_lock_hexes(
    *,
    operator: Any = None,
    deployments: Sequence[LocalProviderDeploymentV1] = (),
    lock_hexes: Collection[str],
) -> tuple[LocalProviderDeploymentV1, ...]:
    """Resolve CAS-wheel deployments by lock hex via O(|lock_hexes|) secondary index."""

    if not lock_hexes:
        return ()
    indexed = getattr(operator, "cas_wheel_deployments_for_lock_hexes", None)
    if callable(indexed):
        return tuple(indexed(lock_hexes))
    wanted = {item.removeprefix("sha256:") for item in lock_hexes}
    pool = deployments if deployments else _operator_deployments(operator)
    matched: list[LocalProviderDeploymentV1] = []
    for dep in pool:
        if not dep.environment_pin_key.startswith("cas-wheel-"):
            continue
        _dist_sha, dep_lock_hex, _mat_dir = _cas_wheel_deployment_env_info(dep)
        if dep_lock_hex in wanted:
            matched.append(dep)
    return tuple(matched)


def _record_provider_refs(
    provider: ProviderAny,
    refs: _ProviderReferences,
    *,
    operator: Any = None,
    deployments: Sequence[LocalProviderDeploymentV1] = (),
) -> None:
    from cruxible_client.contracts._provider_shared import (
        ProviderCasWheelPin,
        cas_wheel_environment_pin_key,
    )

    refs.build_names.add(provider.identity.name)
    runtime = getattr(provider, "runtime_artifact", None)
    local_env = getattr(runtime, "local_env", None)
    distribution = getattr(runtime, "distribution", None)
    if local_env is None:
        if isinstance(distribution, ProviderCasWheelPin) and runtime is not None:
            if distribution.lock_sha256 is not None:
                refs.lock_hashes.add(distribution.lock_sha256.removeprefix("sha256:"))
            expected_pin_keys = {
                cas_wheel_environment_pin_key(distribution.extras, dist=distribution)
            }
            for impl in runtime.manifest.implementations:
                expected_pin_keys.add(
                    cas_wheel_environment_pin_key(impl.requires_extras, dist=distribution)
                )
            for dep in _cas_wheel_deployments_for_pin_keys(
                operator=operator,
                deployments=deployments,
                pin_keys=expected_pin_keys,
            ):
                dist_sha, lock_hex, mat_dir = _cas_wheel_deployment_env_info(dep)
                if dist_sha is not None and dist_sha != distribution.sha256:
                    continue
                refs.deployment_digests.add(dep.deployment_digest)
                if lock_hex and mat_dir:
                    refs.env_keys.add((lock_hex, mat_dir))
                elif lock_hex:
                    refs.lock_hashes.add(lock_hex)
        return
    lock_sha256 = str(local_env.lock_sha256)
    lock_hex = lock_sha256.removeprefix("sha256:")
    dist_sha256 = getattr(distribution, "sha256", None)
    materializations = local_env.materialization_digests
    if materializations:
        for pin_key, materialization in materializations.items():
            mat_str = str(materialization)
            refs.env_keys.add((lock_hex, mat_str.replace(":", "-")))
            if isinstance(dist_sha256, str):
                digest = "sha256:" + canonical_digest(
                    "playbill-provider-package-deployment-v2",
                    {
                        "distribution": dist_sha256,
                        "lock_sha256": lock_sha256,
                        "materialization": mat_str,
                        "environment_pin_key": str(pin_key),
                    },
                )
                refs.deployment_digests.add(digest)
    else:
        refs.lock_hashes.add(lock_hex)


def _has_active_provider_leases(operator: ProviderRuntimeOperator) -> bool:
    """Return True if any provider invocation is in flight or any lease record exists."""

    op_lock = getattr(operator, "_lock", None)
    if op_lock is not None:
        with op_lock:
            if int(getattr(operator, "_in_flight", 0)) > 0:
                return True
    elif int(getattr(operator, "_in_flight", 0)) > 0:
        return True
    leases = getattr(operator, "process_leases", None)
    if leases is not None and bool(getattr(leases, "_pending_releases", ())):
        return True
    lease_root_attr = getattr(leases, "root", None) if leases is not None else None
    lease_root = (
        lease_root_attr
        if isinstance(lease_root_attr, Path)
        else operator.state_root / "daemon" / "provider-process-leases"
    )
    if lease_root.is_symlink():
        return True
    if not lease_root.is_dir():
        return False
    try:
        for entry in lease_root.iterdir():
            if entry.name.endswith(".json") or ".json.tmp-" in entry.name:
                return True
    except OSError:
        return True
    return False


def _ambiguous_head_paths(
    connection: Any,
    provider_names: Sequence[str],
    *,
    lock_hashes: tuple[str, ...] | None = None,
) -> set[str]:
    """Return top-sequence live paths for rare ``ambiguous=1`` provider names."""

    found: set[str] = set()
    for name in provider_names:
        top_row = connection.execute(
            "SELECT registration_sequence FROM main.providers "
            "WHERE provider_name=? AND lifecycle='live' "
            "ORDER BY registration_sequence DESC LIMIT 1",
            (name,),
        ).fetchone()
        if top_row is None:
            continue
        top_seq = int(top_row[0])
        if lock_hashes is None:
            rows = connection.execute(
                "SELECT path FROM main.providers "
                "WHERE provider_name=? AND lifecycle='live' AND registration_sequence=?",
                (name, top_seq),
            )
        else:
            marks = ",".join("?" for _ in lock_hashes)
            rows = connection.execute(
                "SELECT path FROM main.providers "
                "WHERE provider_name=? AND lifecycle='live' AND registration_sequence=? "
                f"AND lock_sha256 IN ({marks})",
                (name, top_seq, *lock_hashes),
            )
        for (path,) in rows:
            found.add(str(path))
    return found


def _collect_instance_provider_refs(
    instance: PlaybillInstance,
    *,
    candidate_build_names: Collection[str] | None = None,
    candidate_lock_hashes: Collection[str] | None = None,
    operator: Any = None,
    deployments: Sequence[LocalProviderDeploymentV1] = (),
) -> _ProviderReferences | None:
    """Collect provider refs retained for materialization-only custody GC.

    Retains local ``.venv`` and unpacked ``wheels/`` materializations for:
    - every build pinned by a live Line or live Procedure (``main.provider_pinners``),
    - the newest live build per provider name (``main.provider_heads``, failing
      closed on ambiguous heads or unindexed live providers) so freshly
      published builds before ``tx.stage`` are never evicted, and
    - every build referenced by an open Proposal (either directly under
      ``providers/`` or pinned by a live ``lines/``/``procedures/`` member).

    When ``candidate_build_names`` and/or ``candidate_lock_hashes`` are given,
    retention checks stay bounded to those candidate keys via indexed head,
    pinner-target, and ``lock_sha256`` lookups instead of running a full mark
    pass. Full-instance enumeration is reserved for explicit repair (both
    candidate arguments ``None``). Neither mode scans historical ``main.providers``
    rows.

    Returns None when an admission is mid-evaluation or inspection fails so the
    caller fails closed without deleting referenced files.
    """

    from cruxible_core.service.proposals.proposals import _bound_inventory

    bounded = candidate_build_names is not None or candidate_lock_hashes is not None
    wanted_builds = tuple(
        sorted({b.removeprefix("Provider:") for b in (candidate_build_names or ()) if b})
    )
    wanted_identities = tuple(f"Provider:{b}" for b in wanted_builds)
    wanted_provider_names = tuple(sorted({b.split("/", 1)[0] for b in wanted_builds}))
    wanted_locks = tuple(
        sorted({f"sha256:{h.removeprefix('sha256:')}" for h in (candidate_lock_hashes or ()) if h})
    )

    refs = _ProviderReferences()
    try:
        coord = instance.accepted_coordinate()
        with instance.bind_accepted_projection(coord) as projection:
            connection = projection.typed.connection
            paths: set[str] = set()
            if not bounded:
                unindexed = connection.execute(
                    "SELECT d.provider_name FROM main.provider_control_domains d "
                    "WHERE NOT EXISTS ("
                    " SELECT 1 FROM main.provider_heads h WHERE h.provider_name=d.provider_name"
                    ") LIMIT 1"
                ).fetchone()
                if unindexed is not None:
                    return None
                paths.update(
                    str(row[0])
                    for row in connection.execute(
                        "SELECT p.path FROM main.provider_heads h "
                        "CROSS JOIN main.providers p ON p.identity=h.identity "
                        "WHERE h.ambiguous=0 AND h.identity IS NOT NULL AND p.lifecycle='live'"
                    )
                )
                ambiguous_names = [
                    str(row[0])
                    for row in connection.execute(
                        "SELECT provider_name FROM main.provider_heads WHERE ambiguous=1"
                    )
                ]
                if ambiguous_names:
                    paths.update(_ambiguous_head_paths(connection, ambiguous_names))
                paths.update(
                    str(row[0])
                    for row in connection.execute(
                        "SELECT DISTINCT b.path FROM main.provider_pinners p "
                        "CROSS JOIN main.providers b ON b.identity=p.target_identity"
                    )
                )
            else:
                if wanted_provider_names:
                    name_marks = ",".join("?" for _ in wanted_provider_names)
                    unindexed = connection.execute(
                        "SELECT d.provider_name FROM main.provider_control_domains d "
                        f"WHERE d.provider_name IN ({name_marks}) AND NOT EXISTS ("
                        " SELECT 1 FROM main.provider_heads h "
                        " WHERE h.provider_name=d.provider_name"
                        ") LIMIT 1",
                        wanted_provider_names,
                    ).fetchone()
                    if unindexed is not None:
                        return None
                    ambiguous_build_names: list[str] = []
                    for name, path, ambiguous in connection.execute(
                        "SELECT h.provider_name, p.path, h.ambiguous "
                        "FROM main.provider_heads h "
                        "LEFT JOIN main.providers p "
                        "ON p.identity=h.identity AND p.lifecycle='live' "
                        f"WHERE h.provider_name IN ({name_marks})",
                        wanted_provider_names,
                    ):
                        if path is not None:
                            paths.add(str(path))
                        if int(ambiguous or 0):
                            ambiguous_build_names.append(str(name))
                    if ambiguous_build_names:
                        paths.update(_ambiguous_head_paths(connection, ambiguous_build_names))
                if wanted_identities:
                    id_marks = ",".join("?" for _ in wanted_identities)
                    paths.update(
                        str(row[0])
                        for row in connection.execute(
                            "SELECT b.path FROM main.providers b "
                            f"WHERE b.identity IN ({id_marks}) "
                            "AND EXISTS ("
                            " SELECT 1 FROM main.provider_pinners p "
                            " WHERE p.target_identity=b.identity"
                            ")",
                            wanted_identities,
                        )
                    )
                if wanted_locks:
                    lock_marks = ",".join("?" for _ in wanted_locks)
                    # Direct PK-prefix seek on provider_retained_locks(lock_sha256, ...):
                    # O(|wanted_locks| + |matching retained builds|), independent of
                    # unrelated provider names, unrelated pins, and build history.
                    paths.update(
                        str(row[0])
                        for row in connection.execute(
                            "SELECT DISTINCT path FROM main.provider_retained_locks "
                            f"WHERE lock_sha256 IN ({lock_marks})",
                            wanted_locks,
                        )
                    )
                    # Also retain accepted CAS-wheel builds whose verified deployment uses one
                    # of wanted_locks (even when lock_sha256 was generated at activation time),
                    # via O(|wanted_locks|) indexed deployment lookup and PK seeks on providers.
                    wanted_lock_hexes = {h.removeprefix("sha256:") for h in wanted_locks}
                    matching_cas_digests: set[str] = set()
                    for dep in _cas_wheel_deployments_for_lock_hexes(
                        operator=operator,
                        deployments=deployments,
                        lock_hexes=wanted_lock_hexes,
                    ):
                        dist_sha, _dep_lock_hex, _mat_dir = _cas_wheel_deployment_env_info(dep)
                        if dist_sha:
                            matching_cas_digests.add(dist_sha)
                    if matching_cas_digests:
                        from cruxible_core.providers.cas_code import (
                            accepted_provider_paths_for_cas_digests,
                        )

                        cas_paths_map = accepted_provider_paths_for_cas_digests(
                            instance, coord, matching_cas_digests
                        )
                        cand_cas_identities = tuple(
                            sorted(
                                {
                                    f"Provider:{p.removeprefix('providers/').removesuffix('.json')}"
                                    for ps in cas_paths_map.values()
                                    for p in ps
                                    if p.startswith("providers/") and p.endswith(".json")
                                }
                            )
                        )
                        if cand_cas_identities:
                            id_marks = ",".join("?" for _ in cand_cas_identities)
                            # Retain only if the CAS wheel build is a live head or pinned.
                            paths.update(
                                str(row[0])
                                for row in connection.execute(
                                    "SELECT p.path FROM main.providers p "
                                    f"WHERE p.identity IN ({id_marks}) AND ("
                                    " EXISTS (SELECT 1 FROM main.provider_heads h "
                                    "  WHERE h.provider_name=p.provider_name "
                                    "  AND h.identity=p.identity AND p.lifecycle='live') "
                                    " OR EXISTS (SELECT 1 FROM main.provider_pinners pin "
                                    "  WHERE pin.target_identity=p.identity)"
                                    ")",
                                    cand_cas_identities,
                                )
                            )
                            amb_cas_names = [
                                str(row[0])
                                for row in connection.execute(
                                    "SELECT DISTINCT p.provider_name FROM main.providers p "
                                    "JOIN main.provider_heads h ON h.provider_name=p.provider_name "
                                    f"WHERE p.identity IN ({id_marks}) AND h.ambiguous=1",
                                    cand_cas_identities,
                                )
                            ]
                            if amb_cas_names:
                                paths.update(_ambiguous_head_paths(connection, amb_cas_names))
            blobs = {path: projection.typed.member_bytes(path) for path in sorted(paths)}
        for path, raw in blobs.items():
            _record_provider_refs(
                parse_provider(raw, path=path),
                refs,
                operator=operator,
                deployments=deployments,
            )

        coord_public = AcceptedCoordinate.from_internal(coord)
        proposal_provider_paths: dict[tuple[str, str], set[str]] = {}
        with _bound_inventory(instance, coord_public) as bound:
            if bound is not None:
                pconn, _sequence = bound
                incomplete_eval = pconn.execute(
                    "SELECT 1 FROM proposals INDEXED BY proposals_by_incomplete_evaluation "
                    "WHERE (evaluation_status='missing' "
                    "OR (evaluation_status='candidate' AND admission_path IS NULL)) "
                    "AND withdrawal_path IS NULL LIMIT 1"
                ).fetchone()
                if incomplete_eval is not None:
                    return None
                incomplete_refs = pconn.execute(
                    "SELECT 1 FROM proposal_provider_refs WHERE ref_kind='incomplete' LIMIT 1"
                ).fetchone()
                if incomplete_refs is not None:
                    return None
                matched_rows: list[tuple[Any, Any, Any]] = []
                if not bounded:
                    matched_rows.extend(
                        pconn.execute(
                            "SELECT DISTINCT r.proposal_id, p.evaluated_tree_oid, r.provider_path "
                            "FROM proposal_provider_refs r "
                            "JOIN proposals p ON p.proposal_id=r.proposal_id "
                            "WHERE r.ref_kind='build'"
                        ).fetchall()
                    )
                else:
                    if wanted_builds:
                        build_marks = ",".join("?" for _ in wanted_builds)
                        matched_rows.extend(
                            pconn.execute(
                                "SELECT r.proposal_id, p.evaluated_tree_oid, r.provider_path "
                                "FROM proposal_provider_refs r "
                                "JOIN proposals p ON p.proposal_id=r.proposal_id "
                                f"WHERE r.ref_kind='build' AND r.ref_key IN ({build_marks})",
                                wanted_builds,
                            ).fetchall()
                        )
                    if wanted_locks:
                        lock_marks = ",".join("?" for _ in wanted_locks)
                        matched_rows.extend(
                            pconn.execute(
                                "SELECT r.proposal_id, p.evaluated_tree_oid, r.provider_path "
                                "FROM proposal_provider_refs r "
                                "JOIN proposals p ON p.proposal_id=r.proposal_id "
                                f"WHERE r.ref_kind='lock' AND r.ref_key IN ({lock_marks})",
                                wanted_locks,
                            ).fetchall()
                        )
                        wanted_lock_hexes = {h.removeprefix("sha256:") for h in wanted_locks}
                        matching_cas_digests_prop = tuple(
                            sorted(
                                {
                                    dist_sha
                                    for dep in _cas_wheel_deployments_for_lock_hexes(
                                        operator=operator,
                                        deployments=deployments,
                                        lock_hexes=wanted_lock_hexes,
                                    )
                                    for dist_sha, _dep_lock_hex, _mat in (
                                        _cas_wheel_deployment_env_info(dep),
                                    )
                                    if dist_sha
                                }
                            )
                        )
                        if matching_cas_digests_prop:
                            cas_marks = ",".join("?" for _ in matching_cas_digests_prop)
                            matched_rows.extend(
                                pconn.execute(
                                    "SELECT r.proposal_id, p.evaluated_tree_oid, r.provider_path "
                                    "FROM proposal_provider_refs r "
                                    "JOIN proposals p ON p.proposal_id=r.proposal_id "
                                    f"WHERE r.ref_kind='cas' AND r.ref_key IN ({cas_marks}) "
                                    "AND r.provider_path LIKE 'providers/%'",
                                    matching_cas_digests_prop,
                                ).fetchall()
                            )
                for proposal_id, evaluated_tree_oid, provider_member_path in matched_rows:
                    if evaluated_tree_oid is None:
                        return None
                    proposal_provider_paths.setdefault(
                        (str(proposal_id), str(evaluated_tree_oid)), set()
                    ).add(str(provider_member_path))
        for (proposal_id_str, tree_oid_str), member_paths in proposal_provider_paths.items():
            proposal_blobs = instance.proposal_blobs(
                tree_oid_str,
                tuple(sorted(member_paths)),
                proposal_id=proposal_id_str,
            )
            for path in sorted(member_paths):
                raw_blob = proposal_blobs.get(path)
                if raw_blob is None:
                    return None
                _record_provider_refs(
                    parse_provider(raw_blob, path=path),
                    refs,
                    operator=operator,
                    deployments=deployments,
                )
    except Exception:
        return None
    return refs


def _resolve_shared_instances(
    primary: PlaybillInstance,
    operator: ProviderRuntimeOperator,
    extra_instances: Sequence[PlaybillInstance],
) -> tuple[PlaybillInstance, ...] | None:
    """Resolve all initialized instances sharing *operator.state_root*, or None on ambiguity."""

    from cruxible_client.contracts.types import TrustRoot
    from cruxible_core.runtime.playbill_manager import get_playbill_manager
    from cruxible_core.server.config import get_server_state_root
    from cruxible_core.server.registry import InstanceRegistry

    known: dict[Path, PlaybillInstance] = {primary.root.resolve(): primary}
    for extra in extra_instances:
        known[extra.root.resolve()] = extra
    try:
        state_root = operator.state_root.resolve()
    except OSError:
        return None
    with suppress(Exception):
        if get_server_state_root().resolve() == state_root:
            manager = get_playbill_manager()
            with manager._lock:
                for loaded in manager._instances.values():
                    known.setdefault(loaded.root.resolve(), loaded)

    def _open_sibling(instance_id: str, managed_root: Path) -> PlaybillInstance | None:
        trust_path = state_root / "trust" / f"{instance_id}.json"
        if not (managed_root / "instance.json").is_file() and not trust_path.exists():
            return None
        if trust_path.is_symlink() or not trust_path.is_file():
            raise ConfigError(f"missing trust root for sibling instance {instance_id}")
        raw_trust = trust_path.read_bytes()
        trust = TrustRoot.model_validate_json(raw_trust)
        return PlaybillInstance.open(managed_root, trust_root=trust)

    registry_db = state_root / "daemon" / "registry.db"
    if registry_db.is_symlink():
        return None
    if registry_db.is_file():
        try:
            registry = InstanceRegistry(state_root)
            records = registry.list_governed_instances()
            for record in records:
                if not record.within_state_root:
                    continue
                managed_root = Path(record.location).resolve()
                if managed_root in known:
                    continue
                sibling = _open_sibling(record.instance_id, managed_root)
                if sibling is not None:
                    known[managed_root] = sibling
        except Exception:
            return None

    instances_dir = state_root / "instances"
    if instances_dir.is_symlink():
        return None
    if instances_dir.is_dir():
        try:
            for child in sorted(instances_dir.iterdir(), key=lambda item: item.name):
                if child.is_symlink() or not child.is_dir():
                    continue
                resolved = child.resolve()
                if resolved in known or not (resolved / "instance.json").is_file():
                    continue
                sibling = _open_sibling(child.name, resolved)
                if sibling is not None:
                    known[resolved] = sibling
        except Exception:
            return None

    return tuple(known.values())


def _is_safe_dirname(name: str) -> bool:
    return bool(name) and name not in {".", ".."} and "/" not in name and "\\" not in name


def _installation_lock_hashes(saved: Mapping[str, Any]) -> tuple[str, ...]:
    hashes: list[str] = []
    provider = saved.get("provider")
    if isinstance(provider, Mapping):
        runtime = provider.get("runtime_artifact")
        if isinstance(runtime, Mapping):
            local_env = runtime.get("local_env")
            if isinstance(local_env, Mapping):
                lock_sha = local_env.get("lock_sha256")
                if isinstance(lock_sha, str) and lock_sha:
                    hashes.append(lock_sha.removeprefix("sha256:"))
    deployment = saved.get("deployment")
    if isinstance(deployment, Mapping):
        env_rel = deployment.get("environment_path")
        if isinstance(env_rel, str):
            parts = Path(env_rel).parts
            if len(parts) >= 3 and parts[-3] == "raw-locks":
                hashes.append(parts[-2])
    return tuple(dict.fromkeys(hashes))


def _installation_is_referenced(saved: Mapping[str, Any], refs: _ProviderReferences) -> bool:
    """Return True if a parsed ``prepared.json`` refers to any live or pending build."""

    deployment = saved.get("deployment")
    if not isinstance(deployment, Mapping):
        return True
    deployment_digest = deployment.get("deployment_digest")
    if isinstance(deployment_digest, str) and deployment_digest in refs.deployment_digests:
        return True
    env_rel = deployment.get("environment_path")
    if isinstance(env_rel, str):
        parts = Path(env_rel).parts
        if len(parts) >= 3 and parts[-3] == "raw-locks":
            lock_hex, mat_dir = parts[-2], parts[-1]
            if lock_hex in refs.lock_hashes or (lock_hex, mat_dir) in refs.env_keys:
                return True

    provider = saved.get("provider")
    if not isinstance(provider, Mapping):
        return True
    identity = provider.get("identity")
    if isinstance(identity, Mapping):
        name = identity.get("name")
        if isinstance(name, str) and "/" in name and name in refs.build_names:
            return True
    runtime = provider.get("runtime_artifact")
    if isinstance(runtime, Mapping):
        local_env = runtime.get("local_env")
        if isinstance(local_env, Mapping):
            lock_sha = local_env.get("lock_sha256")
            if isinstance(lock_sha, str) and lock_sha:
                lock_hex = lock_sha.removeprefix("sha256:")
                if lock_hex in refs.lock_hashes:
                    return True
                mats = local_env.get("materialization_digests")
                if isinstance(mats, Mapping):
                    for mat in mats.values():
                        if (
                            isinstance(mat, str)
                            and (lock_hex, mat.replace(":", "-")) in refs.env_keys
                        ):
                            return True
    return False


def _installation_matches_candidates(
    saved: Mapping[str, Any],
    *,
    lock_hashes: Collection[str],
    build_names: Collection[str],
) -> bool:
    """Return True if *saved* ``prepared.json`` belongs to the bounded candidate keys."""

    if lock_hashes and any(
        lock_hex in lock_hashes for lock_hex in _installation_lock_hashes(saved)
    ):
        return True
    if build_names:
        provider = saved.get("provider")
        if isinstance(provider, Mapping):
            identity = provider.get("identity")
            if isinstance(identity, Mapping):
                name = identity.get("name")
                if isinstance(name, str) and name in build_names:
                    return True
    return False


def _build_index_key(build_name: str) -> str:
    return hashlib.sha256(build_name.removeprefix("Provider:").encode("utf-8")).hexdigest()


def record_installation_index(install_root: Path, install_id: str, provider: ProviderAny) -> None:
    """Write lightweight ``.by-lock`` and ``.by-build`` markers for bounded GC."""

    if not _is_safe_dirname(install_id):
        return
    build_dir = install_root / ".by-build" / _build_index_key(provider.identity.name)
    with suppress(OSError):
        build_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        (build_dir / install_id).write_bytes(b"")
    runtime = getattr(provider, "runtime_artifact", None)
    local_env = getattr(runtime, "local_env", None)
    if local_env is not None:
        lock_hex = str(local_env.lock_sha256).removeprefix("sha256:")
        if _is_safe_dirname(lock_hex):
            lock_dir = install_root / ".by-lock" / lock_hex
            with suppress(OSError):
                lock_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
                (lock_dir / install_id).write_bytes(b"")


def _remove_installation_index(
    install_root: Path, install_id: str, saved: Mapping[str, Any]
) -> None:
    provider_doc = saved.get("provider")
    if isinstance(provider_doc, Mapping):
        identity = provider_doc.get("identity")
        if isinstance(identity, Mapping):
            name = identity.get("name")
            if isinstance(name, str) and name:
                with suppress(OSError):
                    (install_root / ".by-build" / _build_index_key(name) / install_id).unlink(
                        missing_ok=True
                    )
    for lock_hex in _installation_lock_hashes(saved):
        if _is_safe_dirname(lock_hex):
            with suppress(OSError):
                (install_root / ".by-lock" / lock_hex / install_id).unlink(missing_ok=True)


def _indexed_candidate_install_dirs(
    install_root: Path,
    *,
    lock_hashes: Collection[str],
    build_names: Collection[str],
) -> list[Path]:
    ids: set[str] = set()
    by_lock = install_root / ".by-lock"
    if by_lock.is_dir() and not by_lock.is_symlink():
        for lock_hex in lock_hashes:
            if not _is_safe_dirname(lock_hex):
                continue
            bucket = by_lock / lock_hex
            if bucket.is_dir() and not bucket.is_symlink():
                with suppress(OSError):
                    for item in bucket.iterdir():
                        if _is_safe_dirname(item.name):
                            ids.add(item.name)
    by_build = install_root / ".by-build"
    if by_build.is_dir() and not by_build.is_symlink():
        for build_name in build_names:
            bucket = by_build / _build_index_key(build_name)
            if bucket.is_dir() and not bucket.is_symlink():
                with suppress(OSError):
                    for item in bucket.iterdir():
                        if _is_safe_dirname(item.name):
                            ids.add(item.name)
    out: list[Path] = []
    for install_id in sorted(ids):
        candidate = install_root / install_id
        if candidate.exists() or candidate.is_symlink():
            out.append(candidate)
    return out


def _sweep_instance_installations(
    instance: PlaybillInstance,
    refs: _ProviderReferences,
    *,
    candidate_installation_ids: Collection[str] | None = None,
    candidate_lock_hashes: Collection[str] | None = None,
    candidate_build_names: Collection[str] | None = None,
    exclude_dirs: Collection[Path] = (),
    now: float | None = None,
    unprepared_grace_seconds: float = _UNPREPARED_INSTALLATION_GRACE_SECONDS,
    recheck_referenced: Callable[[Mapping[str, Any]], bool] | None = None,
    recheck_unprepared: Callable[[], bool] | None = None,
) -> tuple[tuple[Path, ...], int, int, tuple[str, ...]]:
    """Remove unreferenced ``exhaust/provider-installations/<id>`` directories."""

    install_root = instance.root / "exhaust" / "provider-installations"
    if install_root.is_symlink() or not install_root.is_dir():
        return (), 0, 0, ()
    install_root_real = install_root.resolve()
    excluded = {path.resolve(strict=False) for path in exclude_dirs}
    batch = _BATCHED_PREPARATIONS.get()
    if batch is not None:
        excluded.update(item.prepared_path.parent.resolve(strict=False) for item in batch.items)

    bounded_by_keys = candidate_installation_ids is None and (
        candidate_lock_hashes is not None or candidate_build_names is not None
    )
    allowed_locks = (
        frozenset(item.removeprefix("sha256:") for item in candidate_lock_hashes)
        if candidate_lock_hashes is not None
        else frozenset()
    )
    allowed_builds = (
        frozenset(item.removeprefix("Provider:") for item in candidate_build_names)
        if candidate_build_names is not None
        else frozenset()
    )
    if bounded_by_keys and not allowed_locks and not allowed_builds:
        return (), 0, 0, ()

    if candidate_installation_ids is not None:
        entries: list[Path] = []
        for raw_id in sorted({item.removeprefix("sha256:") for item in candidate_installation_ids}):
            if not _is_safe_dirname(raw_id):
                continue
            candidate = install_root / raw_id
            if candidate.exists() or candidate.is_symlink():
                entries.append(candidate)
    elif bounded_by_keys:
        entries = _indexed_candidate_install_dirs(
            install_root,
            lock_hashes=allowed_locks,
            build_names=allowed_builds,
        )
    else:
        entries = sorted(
            (item for item in install_root.iterdir() if not item.name.startswith(".")),
            key=lambda item: item.name,
        )

    removed: list[Path] = []
    removed_locks: list[str] = []
    kept = 0
    reclaimed = 0
    current_time = time.time() if now is None else now

    for entry in entries:
        if entry.is_symlink() or not entry.is_dir():
            continue
        entry_real = entry.resolve(strict=False)
        if not entry_real.is_relative_to(install_root_real) or entry_real == install_root_real:
            kept += 1
            continue
        if entry_real in excluded:
            kept += 1
            continue
        if bounded_by_keys:
            prepared_preview = entry / "prepared.json"
            if prepared_preview.is_symlink() or not prepared_preview.is_file():
                continue
            try:
                preview_saved = json.loads(prepared_preview.read_bytes())
            except (OSError, ValueError):
                continue
            if not isinstance(preview_saved, Mapping) or not _installation_matches_candidates(
                preview_saved,
                lock_hashes=allowed_locks,
                build_names=allowed_builds,
            ):
                continue
        lock_file = entry / "installation.lock"
        fd: int | None = None
        try:
            fd = os.open(lock_file, os.O_CREAT | os.O_RDWR, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            kept += 1
            if fd is not None:
                with suppress(OSError):
                    os.close(fd)
            continue
        try:
            prepared_path = entry / "prepared.json"
            if prepared_path.is_symlink():
                kept += 1
                continue
            if not prepared_path.is_file():
                if bounded_by_keys:
                    kept += 1
                    continue
                try:
                    age = current_time - entry.stat().st_mtime
                except OSError:
                    kept += 1
                    continue
                if age < unprepared_grace_seconds:
                    kept += 1
                    continue
                if recheck_unprepared is not None and recheck_unprepared():
                    kept += 1
                    continue
                size = directory_size_bytes(entry)
                shutil.rmtree(entry)
                reclaimed += size
                removed.append(entry)
                continue
            try:
                saved = json.loads(prepared_path.read_bytes())
            except (OSError, ValueError):
                kept += 1
                continue
            if (
                not isinstance(saved, Mapping)
                or "provider" not in saved
                or "deployment" not in saved
            ):
                kept += 1
                continue
            if bounded_by_keys and not _installation_matches_candidates(
                saved,
                lock_hashes=allowed_locks,
                build_names=allowed_builds,
            ):
                kept += 1
                continue
            if _installation_is_referenced(saved, refs):
                kept += 1
                continue
            # Synchronize final revalidation and removal with pin publication and
            # acceptance using holding_accepted_head() (_state_lock -> activation_lock),
            # matching the canonical writer lock order so GC can neither deadlock
            # with a concurrent writer nor race a newly admitted/activated pin.
            with instance.holding_accepted_head() as head_oid:
                if instance.accepted_coordinate().git_oid != head_oid:
                    kept += 1
                    continue
                if recheck_referenced is not None and recheck_referenced(saved):
                    kept += 1
                    continue
                entry_locks = _installation_lock_hashes(saved)
                size = directory_size_bytes(entry)
                shutil.rmtree(entry)
                _remove_installation_index(install_root, entry.name, saved)
            reclaimed += size
            removed.append(entry)
            removed_locks.extend(entry_locks)
        except OSError:
            kept += 1
        finally:
            with suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
            with suppress(OSError):
                os.close(fd)

    return tuple(removed), kept, reclaimed, tuple(dict.fromkeys(removed_locks))


def _preview_installation_keys(
    instance: PlaybillInstance, installation_ids: Collection[str]
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Derive ``(lock_hashes, build_names)`` from explicitly listed installation IDs."""

    install_root = instance.root / "exhaust" / "provider-installations"
    if install_root.is_symlink() or not install_root.is_dir():
        return (), ()
    locks: list[str] = []
    builds: list[str] = []
    for raw_id in sorted({item.removeprefix("sha256:") for item in installation_ids}):
        if not _is_safe_dirname(raw_id):
            continue
        prepared_path = install_root / raw_id / "prepared.json"
        if prepared_path.is_symlink() or not prepared_path.is_file():
            continue
        try:
            saved = json.loads(prepared_path.read_bytes())
        except (OSError, ValueError):
            continue
        if not isinstance(saved, Mapping):
            continue
        locks.extend(_installation_lock_hashes(saved))
        provider_doc = saved.get("provider")
        if isinstance(provider_doc, Mapping):
            identity = provider_doc.get("identity")
            if isinstance(identity, Mapping):
                name = identity.get("name")
                if isinstance(name, str) and name:
                    builds.append(name)
    return tuple(dict.fromkeys(locks)), tuple(dict.fromkeys(builds))


def _locks_for_build_names(
    instance: PlaybillInstance, build_names: Collection[str]
) -> tuple[str, ...]:
    """Resolve ``lock_sha256`` values for a bounded set of build names via PK seeks."""

    identities = tuple(
        sorted({f"Provider:{b.removeprefix('Provider:')}" for b in build_names if b})
    )
    if not identities:
        return ()
    marks = ",".join("?" for _ in identities)
    coord = instance.accepted_coordinate()
    with instance.bind_accepted_projection(coord) as projection:
        rows = projection.typed.connection.execute(
            f"SELECT DISTINCT lock_sha256 FROM main.providers "
            f"WHERE identity IN ({marks}) AND lock_sha256 IS NOT NULL",
            identities,
        ).fetchall()
    return tuple(str(row[0]).removeprefix("sha256:") for row in rows if row[0])


def service_gc_provider_custody(
    instance: PlaybillInstance,
    *,
    operator: ProviderRuntimeOperator,
    candidate_lock_hashes: Collection[str] | None = None,
    candidate_installation_ids: Collection[str] | None = None,
    candidate_build_names: Collection[str] | None = None,
    exclude_installation_dirs: Collection[Path] = (),
    extra_instances: Sequence[PlaybillInstance] = (),
    unprepared_grace_seconds: float = _UNPREPARED_INSTALLATION_GRACE_SECONDS,
) -> ProviderCustodyGcReport:
    """Safe mark-sweep GC for unreferenced provider environments and custody dirs.

    Retains every environment and custody directory referenced by:
    (a) any live accepted ProviderBuild or active Line across all registered
        instances sharing ``operator.state_root``,
    (b) any open proposal across those instances, and
    (c) any active provider process lease in ``provider-process-leases``.

    Fails closed (deletes nothing from shared storage) whenever any process
    lease is active, an admission is mid-evaluation, or a sibling instance
    sharing ``operator.state_root`` cannot be inspected.

    Automatic settlement callers pass bounded ``candidate_lock_hashes`` and/or
    ``candidate_build_names`` / ``candidate_installation_ids``; passing all
    three as ``None`` runs a full mark-and-sweep (startup or explicit repair).
    """

    refuse_write_while_previewing("provider custody garbage collection")
    if _has_active_provider_leases(operator):
        return ProviderCustodyGcReport(
            environments=ProviderEnvironmentGcReport(skipped_active_leases=True),
            skipped_reason="active_provider_leases",
        )
    bounded_call = (
        candidate_installation_ids is not None
        or candidate_lock_hashes is not None
        or candidate_build_names is not None
    )
    derived_install_locks: tuple[str, ...] = ()
    derived_install_builds: tuple[str, ...] = ()
    if candidate_installation_ids is not None:
        derived_install_locks, derived_install_builds = _preview_installation_keys(
            instance, candidate_installation_ids
        )
    mark_builds = tuple(dict.fromkeys((*(candidate_build_names or ()), *derived_install_builds)))
    mark_locks = tuple(
        dict.fromkeys(
            (
                *(h.removeprefix("sha256:") for h in (candidate_lock_hashes or ())),
                *derived_install_locks,
            )
        )
    )
    if not bounded_call:
        instance_refs = _collect_instance_provider_refs(instance, operator=operator)
    elif mark_builds or mark_locks:
        instance_refs = _collect_instance_provider_refs(
            instance,
            candidate_build_names=mark_builds or None,
            candidate_lock_hashes=mark_locks or None,
            operator=operator,
        )
    else:
        instance_refs = _ProviderReferences()
    if instance_refs is None:
        return ProviderCustodyGcReport(skipped_reason="instance_inspection_failed")

    def _recheck_install_referenced(saved: Mapping[str, Any]) -> bool:
        if _has_active_provider_leases(operator):
            return True
        entry_locks = _installation_lock_hashes(saved)
        entry_builds: list[str] = []
        provider_doc = saved.get("provider")
        if isinstance(provider_doc, Mapping):
            identity = provider_doc.get("identity")
            if isinstance(identity, Mapping):
                name = identity.get("name")
                if isinstance(name, str) and name:
                    entry_builds.append(name)
        if not entry_builds and not entry_locks:
            return True
        fresh_refs = _collect_instance_provider_refs(
            instance,
            candidate_build_names=tuple(entry_builds) if entry_builds else None,
            candidate_lock_hashes=entry_locks if entry_locks else None,
            operator=operator,
        )
        if fresh_refs is None:
            return True
        return _installation_is_referenced(saved, fresh_refs)

    removed_installs, kept_installs, install_bytes, removed_install_locks = (
        _sweep_instance_installations(
            instance,
            instance_refs,
            candidate_installation_ids=candidate_installation_ids,
            candidate_lock_hashes=candidate_lock_hashes,
            candidate_build_names=candidate_build_names,
            exclude_dirs=exclude_installation_dirs,
            unprepared_grace_seconds=unprepared_grace_seconds,
            recheck_referenced=_recheck_install_referenced,
            recheck_unprepared=lambda: _has_active_provider_leases(operator),
        )
    )

    for removed in removed_installs:
        forget_provider_files(operator.state_root / "provider-environments", removed / "wheels")

    env_candidates: Collection[str] | None
    if bounded_call:
        build_locks = (
            _locks_for_build_names(instance, candidate_build_names)
            if candidate_build_names and candidate_lock_hashes is None
            else ()
        )
        merged_locks = list(
            dict.fromkeys(
                (
                    *(h.removeprefix("sha256:") for h in (candidate_lock_hashes or ())),
                    *derived_install_locks,
                    *build_locks,
                    *removed_install_locks,
                )
            )
        )
        env_candidates = tuple(merged_locks)
        if not env_candidates:
            return ProviderCustodyGcReport(
                removed_installations=removed_installs,
                kept_installations=kept_installs,
                reclaimed_bytes=install_bytes,
            )
    else:
        env_candidates = None

    shared_instances = _resolve_shared_instances(instance, operator, extra_instances)
    if shared_instances is None:
        return ProviderCustodyGcReport(
            removed_installations=removed_installs,
            kept_installations=kept_installs,
            reclaimed_bytes=install_bytes,
            skipped_reason="sibling_instance_unavailable",
        )

    shared_refs = _ProviderReferences()
    shared_refs.update(instance_refs)
    if bounded_call and env_candidates is not None:
        checked_locks = set(mark_locks)
        extra_locks = tuple(
            h for h in env_candidates if h.removeprefix("sha256:") not in checked_locks
        )
        if extra_locks:
            extra_refs = _collect_instance_provider_refs(
                instance,
                candidate_lock_hashes=extra_locks,
                operator=operator,
            )
            if extra_refs is None:
                return ProviderCustodyGcReport(
                    removed_installations=removed_installs,
                    kept_installations=kept_installs,
                    reclaimed_bytes=install_bytes,
                    skipped_reason="instance_inspection_failed",
                )
            shared_refs.update(extra_refs)
    primary_root = instance.root.resolve()
    for sibling in shared_instances:
        if sibling.root.resolve() == primary_root:
            continue
        sibling_refs = (
            _collect_instance_provider_refs(
                sibling,
                candidate_lock_hashes=env_candidates,
                operator=operator,
            )
            if env_candidates is not None
            else _collect_instance_provider_refs(sibling, operator=operator)
        )
        if sibling_refs is None:
            return ProviderCustodyGcReport(
                removed_installations=removed_installs,
                kept_installations=kept_installs,
                reclaimed_bytes=install_bytes,
                skipped_reason="sibling_instance_inspection_failed",
            )
        shared_refs.update(sibling_refs)

    # Re-check active leases immediately before sweeping daemon environments.
    if _has_active_provider_leases(operator):
        return ProviderCustodyGcReport(
            removed_installations=removed_installs,
            kept_installations=kept_installs,
            environments=ProviderEnvironmentGcReport(skipped_active_leases=True),
            reclaimed_bytes=install_bytes,
            skipped_reason="active_provider_leases",
        )

    def _delete_env_if_unreferenced(
        lock_hex: str, env_dirname: str, remove_fn: Callable[[], None]
    ) -> bool:
        from cruxible_core.storage import instance_membership_lock

        if _has_active_provider_leases(operator):
            return False
        # Hold instance_membership_lock(state_root) continuously across sibling
        # discovery, holding_accepted_head() on every discovered sibling (in
        # deterministic canonical-root order), final bounded retention check,
        # and rmtree so neither an existing sibling nor a newly registering
        # sibling can race shared-environment deletion.
        with instance_membership_lock(operator.state_root):
            fresh_shared = _resolve_shared_instances(instance, operator, extra_instances)
            if fresh_shared is None:
                return False
            ordered = sorted(fresh_shared, key=lambda inst: str(inst.root.resolve()))
            with ExitStack() as stack:
                for inst in ordered:
                    head_oid = stack.enter_context(inst.holding_accepted_head())
                    if inst.accepted_coordinate().git_oid != head_oid:
                        return False
                if _has_active_provider_leases(operator):
                    return False
                for inst in ordered:
                    fresh_refs = _collect_instance_provider_refs(
                        inst,
                        candidate_lock_hashes=(lock_hex,),
                        operator=operator,
                    )
                    if fresh_refs is None:
                        return False
                    if (
                        lock_hex in fresh_refs.lock_hashes
                        or (lock_hex, env_dirname) in fresh_refs.env_keys
                    ):
                        return False
                remove_fn()
                return True

    env_report = sweep_unreferenced_provider_environments(
        operator.state_root / "provider-environments",
        retained_env_keys=shared_refs.env_keys,
        retained_lock_hashes=shared_refs.lock_hashes,
        candidate_lock_hashes=env_candidates,
        has_active_leases=False,
        delete_if_unreferenced=_delete_env_if_unreferenced,
    )
    return ProviderCustodyGcReport(
        removed_installations=removed_installs,
        kept_installations=kept_installs,
        environments=env_report,
        reclaimed_bytes=install_bytes + env_report.reclaimed_bytes,
    )


def _extract_build_gc_keys(
    instance: PlaybillInstance,
    git_oid: str,
    paths: Collection[str],
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Extract ``(lock_hashes, build_names)`` for a bounded set of provider paths."""

    if not paths:
        return (), ()
    blobs = instance.blobs_at(git_oid, tuple(sorted(set(paths))))
    locks: list[str] = []
    builds: list[str] = []
    for path, raw in blobs.items():
        if raw is None:
            continue
        parsed = parse_provider(raw, path=path)
        if "/" in parsed.identity.name:
            builds.append(parsed.identity.name)
        local_env = getattr(getattr(parsed, "runtime_artifact", None), "local_env", None)
        if local_env is not None:
            lock_sha = str(local_env.lock_sha256)
            if lock_sha:
                locks.append(lock_sha)
    return tuple(dict.fromkeys(locks)), tuple(dict.fromkeys(builds))


def _previous_head_provider_paths(
    instance: PlaybillInstance,
    prev_oid: str,
    provider_names: Collection[str],
) -> set[str] | None:
    """Return head build path(s) for ``provider_names`` at ``prev_oid`` in O(1), or ``None``.

    Every ``provider_heads`` row persists its exact sorted head build paths in
    ``head_paths_json`` (covering unambiguous and tied heads alike, with or without
    ``local_env`` locks), so retained MVCC lookups perform one O(1) PK reverse seek on
    ``_mvcc_provider_heads(provider_name, since_gen)``. If ``prev_oid`` has already been
    evicted from retained projections, returns ``None`` without triggering an ephemeral
    historical rebuild; startup or explicit custody GC reclaims any rare leftover.
    """

    from cruxible_core.indexes.sqlite import ProjectionEvicted

    ordered_names = tuple(sorted(set(provider_names)))
    if not ordered_names:
        return set()
    prev_coord = instance.coordinate_for_oid(prev_oid)
    placeholders = ",".join("?" for _ in ordered_names)
    found: set[str] = set()
    bind_fn = getattr(
        instance, "bind_retained_accepted_projection", instance.bind_accepted_projection
    )
    try:
        with bind_fn(prev_coord) as projection:
            connection = projection.typed.connection
            mvcc_gen = getattr(connection, "mvcc_gen", None)
            if isinstance(mvcc_gen, int):
                for name in ordered_names:
                    head_row = connection.execute(
                        "SELECT head_paths_json, until_gen "
                        "FROM main._mvcc_provider_heads "
                        "WHERE provider_name=? AND since_gen<=? "
                        "ORDER BY since_gen DESC LIMIT 1",
                        (name, mvcc_gen),
                    ).fetchone()
                    if head_row is None:
                        continue
                    head_paths_json, until_gen = head_row
                    if until_gen is not None and int(until_gen) <= mvcc_gen:
                        continue
                    for path in json.loads(str(head_paths_json)):
                        found.add(str(path))
            else:
                for (head_paths_json,) in connection.execute(
                    "SELECT head_paths_json FROM main.provider_heads "
                    f"WHERE provider_name IN ({placeholders})",
                    ordered_names,
                ):
                    for path in json.loads(str(head_paths_json)):
                        found.add(str(path))
    except ProjectionEvicted:
        return None
    return found


def _last_retired_head_provider_paths(
    instance: PlaybillInstance,
    oid: str,
    provider_name: str,
) -> set[str]:
    """Return the most recently retired head build path(s) for ``provider_name`` at ``oid`` in O(1).

    Reads ``last_retired_paths_json`` from the live ``provider_heads`` row (or its
    retained MVCC snapshot at ``oid``), which survives MVCC compaction and eviction.
    Returns an empty set without rebuilding if ``oid`` was already evicted.
    """

    from cruxible_core.indexes.sqlite import ProjectionEvicted

    coord = instance.coordinate_for_oid(oid)
    bind_fn = getattr(
        instance, "bind_retained_accepted_projection", instance.bind_accepted_projection
    )
    try:
        with bind_fn(coord) as projection:
            connection = projection.typed.connection
            mvcc_gen = getattr(connection, "mvcc_gen", None)
            if isinstance(mvcc_gen, int):
                row = connection.execute(
                    "SELECT last_retired_paths_json, until_gen "
                    "FROM main._mvcc_provider_heads "
                    "WHERE provider_name=? AND since_gen<=? "
                    "ORDER BY since_gen DESC LIMIT 1",
                    (provider_name, mvcc_gen),
                ).fetchone()
                if row is None:
                    return set()
                last_retired_json, until_gen = row
                if until_gen is not None and int(until_gen) <= mvcc_gen:
                    return set()
                return {str(path) for path in json.loads(str(last_retired_json))}
            row = connection.execute(
                "SELECT last_retired_paths_json FROM main.provider_heads WHERE provider_name=?",
                (provider_name,),
            ).fetchone()
            if row is None:
                return set()
            return {str(path) for path in json.loads(str(row[0]))}
    except ProjectionEvicted:
        return set()


def _resolve_generation_parent_and_members(
    instance: PlaybillInstance,
    *,
    settled_git_oid: str | None = None,
    need_members: bool = False,
) -> tuple[str | None, str | None, tuple[str, ...]]:
    """Resolve ``(target_oid, prev_oid, member_paths)`` in O(1) via ``accepted_history_reader``.

    Uses ``generations_by_oid``, ``accepted_generations(sequence)``, and
    ``accepted_member_locations(sequence, member_ordinal)`` so cost is independent
    of intervening acceptances since ``settled_git_oid``.
    """

    with instance.accepted_history_reader() as reader:
        if settled_git_oid is not None:
            loc = reader.generation_for_oid(settled_git_oid)
            if loc is None:
                # Surface any ledger error rather than silently falling back to
                # an unrelated head parent.
                prev_oid = instance._ledger.parent_of(settled_git_oid)  # noqa: SLF001
                return settled_git_oid, prev_oid, ()
            prev_oid = (
                reader.generation(loc.parent_sequence).git_oid
                if loc.parent_sequence is not None
                else None
            )
            members = reader.generation_member_paths(loc.sequence) if need_members else ()
            return loc.git_oid, prev_oid, members
        if reader.sequence == 0:
            loc = reader.generation(0)
            return loc.git_oid, None, ()
        loc = reader.generation(reader.sequence)
        prev_oid = (
            reader.generation(loc.parent_sequence).git_oid
            if loc.parent_sequence is not None
            else None
        )
        members = reader.generation_member_paths(loc.sequence) if need_members else ()
        return loc.git_oid, prev_oid, members


def _affected_retired_provider_keys(
    instance: PlaybillInstance,
    *,
    provider_name: str | None = None,
    moved_from_builds: Collection[str] = (),
    settled_git_oid: str | None = None,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Find the immediately superseded or moved-from build(s) for one settled install/move.

    Strictly O(1) per install: derives candidates from ``moved_from_builds`` and the
    immediately preceding head from the parent of ``settled_git_oid`` (or current head
    when omitted), so an unrelated acceptance landing between install settlement and
    GC never hides the superseded build. Full historical enumeration is reserved for
    explicit repair via ``service_gc_provider_custody``.
    """

    coord = (
        instance.coordinate_for_oid(settled_git_oid)
        if settled_git_oid is not None
        else instance.accepted_coordinate()
    )
    paths: set[str] = {
        provider_path(build.removeprefix("Provider:")) for build in moved_from_builds if build
    }
    if provider_name:
        _target_oid, prev_oid, _members = _resolve_generation_parent_and_members(
            instance, settled_git_oid=settled_git_oid, need_members=False
        )
        current_head_paths = _previous_head_provider_paths(
            instance, coord.git_oid, (provider_name,)
        )
        if current_head_paths is not None:
            prev_paths: set[str] | None = (
                _previous_head_provider_paths(instance, prev_oid, (provider_name,))
                if prev_oid is not None
                else set()
            )
            if prev_paths:
                paths.update(p for p in prev_paths if p not in current_head_paths)
            elif prev_paths is not None and prev_oid is not None:
                last_retired = _last_retired_head_provider_paths(instance, prev_oid, provider_name)
                paths.update(p for p in last_retired if p not in current_head_paths)
    return _extract_build_gc_keys(instance, coord.git_oid, paths)


def _settlement_candidates_from_head_delta(
    instance: PlaybillInstance,
    *,
    settled_git_oid: str | None = None,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Derive O(|delta|) GC keys solely from one settled generation's delta.

    Candidates come only from:
    - changed ``providers/`` members in the settled generation (e.g., retired builds),
    - the immediately preceding head of each affected ``provider_name`` at the parent
      generation (never all historical builds of that name), and
    - provider builds previously pinned by changed ``lines/`` or ``procedures/`` members.
    """

    head_oid, prev_oid, member_paths = _resolve_generation_parent_and_members(
        instance, settled_git_oid=settled_git_oid, need_members=True
    )
    if head_oid is None or prev_oid is None or not member_paths:
        return (), ()

    candidate_paths: set[str] = set()
    deleted_provider_paths: set[str] = set()
    delta_provider_paths: list[str] = []
    pinner_paths: list[str] = []
    for member_path in member_paths:
        if member_path.startswith("providers/"):
            delta_provider_paths.append(member_path)
        elif member_path.startswith(("lines/", "procedures/")):
            pinner_paths.append(member_path)

    if delta_provider_paths:
        unique_delta_paths = tuple(dict.fromkeys(delta_provider_paths))
        head_blobs = instance.blobs_at(head_oid, unique_delta_paths)
        affected_names: list[str] = []
        live_delta_paths: list[str] = []
        for path_str in unique_delta_paths:
            raw = head_blobs.get(path_str)
            if raw is None:
                deleted_provider_paths.add(path_str)
                continue
            parsed = parse_provider(raw, path=path_str)
            affected_names.append(parsed.provider_name)
            if parsed.lifecycle.state == "live":
                live_delta_paths.append(path_str)
            else:
                candidate_paths.add(path_str)
        if affected_names:
            unique_names = tuple(dict.fromkeys(affected_names))
            current_head_paths = _previous_head_provider_paths(instance, head_oid, unique_names)
            if current_head_paths is not None:
                for path_str in live_delta_paths:
                    if path_str not in current_head_paths:
                        candidate_paths.add(path_str)
                prev_heads = _previous_head_provider_paths(instance, prev_oid, unique_names)
                if prev_heads is not None:
                    candidate_paths.update(p for p in prev_heads if p not in current_head_paths)
                    for name in unique_names:
                        prev_for_name = _previous_head_provider_paths(instance, prev_oid, (name,))
                        if prev_for_name is not None and not prev_for_name:
                            cur_for_name = _previous_head_provider_paths(
                                instance, head_oid, (name,)
                            )
                            if cur_for_name:
                                last_retired = _last_retired_head_provider_paths(
                                    instance, prev_oid, name
                                )
                                candidate_paths.update(
                                    p for p in last_retired if p not in cur_for_name
                                )

    if pinner_paths:
        # Derive previously pinned Provider build paths directly from the parent
        # generation's changed Line/Procedure blobs (already fetched in memory):
        # O(|changed pinners|), zero temporal provider_pinners SQL scans.
        from cruxible_client.contracts.dependencies import dependency_pins
        from cruxible_client.contracts.errors import CruxibleError
        from cruxible_client.contracts.procedures.artifacts import parse_procedure
        from cruxible_client.contracts.procedures.line_specs import parse_line_spec

        prev_blobs = instance.blobs_at(prev_oid, tuple(sorted(set(pinner_paths))))
        for path, raw in prev_blobs.items():
            if raw is None:
                continue
            with suppress(CruxibleError, ValueError, KeyError):
                artifact: Any = (
                    parse_line_spec(raw, path=path)
                    if path.startswith("lines/")
                    else parse_procedure(raw, path=path)
                )
                if artifact.lifecycle.state != "live":
                    continue
                for pin in dependency_pins(artifact):
                    target = pin.target.qualified
                    if target.startswith("Provider:"):
                        candidate_paths.add(provider_path(target.removeprefix("Provider:")))

    if not candidate_paths and not deleted_provider_paths:
        return (), ()
    locks, builds = (
        _extract_build_gc_keys(instance, head_oid, candidate_paths) if candidate_paths else ((), ())
    )
    if deleted_provider_paths:
        prev_locks, prev_builds = _extract_build_gc_keys(instance, prev_oid, deleted_provider_paths)
        locks = tuple(dict.fromkeys((*locks, *prev_locks)))
        builds = tuple(dict.fromkeys((*builds, *prev_builds)))
    return locks, builds


def _resolve_operator_for_instance(instance: PlaybillInstance) -> ProviderRuntimeOperator | None:
    """Resolve the shared ``ProviderRuntimeOperator`` for *instance*, if managed."""

    from cruxible_core.runtime.playbill_manager import get_playbill_manager
    from cruxible_core.server.config import get_server_state_root

    manager = get_playbill_manager()
    instance_id = instance.descriptor.instance_id
    with manager._lock:  # noqa: SLF001
        managed = manager._instances.get(instance_id)  # noqa: SLF001
    if managed is instance:
        return manager.provider_runtime_operator()
    resolved_root = instance.root.resolve()
    try:
        server_root = get_server_state_root().resolve()
    except Exception:  # pragma: no cover - defensive when state root is unconfigured
        server_root = None
    if server_root is not None and resolved_root.is_relative_to(server_root):
        return manager.provider_runtime_operator()
    parent = resolved_root.parent
    if parent.name == "instances":
        candidate_root = parent.parent
        if (candidate_root / "provider-environments").exists() or (
            candidate_root / "daemon"
        ).is_dir():
            return ProviderRuntimeOperator(candidate_root)
    return None


def gc_after_accepted_provider_delta(
    instance: PlaybillInstance,
    *,
    settled_git_oid: str,
) -> ProviderCustodyGcReport | None:
    """Run bounded custody GC after any accepted proposal touching providers/lines/procedures.

    Covers deferred proposal approval and activation (not just inline landing on
    provider routes), deriving candidates strictly from ``settled_git_oid``'s delta.
    """

    operator = _resolve_operator_for_instance(instance)
    if operator is None:
        return None
    locks, builds = _settlement_candidates_from_head_delta(
        instance, settled_git_oid=settled_git_oid
    )
    if not locks and not builds:
        return ProviderCustodyGcReport()
    return service_gc_provider_custody(
        instance,
        operator=operator,
        candidate_lock_hashes=locks,
        candidate_build_names=builds,
    )


def _maybe_gc_after_install(
    instance: PlaybillInstance,
    operator: ProviderRuntimeOperator,
    *,
    current_dir: Path,
    provider_name: str | None = None,
    moved_from_builds: Collection[str] = (),
    settled_git_oid: str | None = None,
) -> None:
    """Bounded custody sweep for only the builds superseded by this install or move."""

    import structlog

    candidate_locks, candidate_builds = _affected_retired_provider_keys(
        instance,
        provider_name=provider_name,
        moved_from_builds=moved_from_builds,
        settled_git_oid=settled_git_oid,
    )
    if not candidate_locks and not candidate_builds:
        return
    try:
        service_gc_provider_custody(
            instance,
            operator=operator,
            candidate_lock_hashes=candidate_locks,
            candidate_build_names=candidate_builds,
            exclude_installation_dirs=(current_dir,),
        )
    except Exception:
        # Install registration already settled; startup or explicit GC sweeps any leftover.
        structlog.get_logger(__name__).warning(
            "provider_install_post_accept_gc_failed",
            provider_name=provider_name,
            settled_git_oid=settled_git_oid,
            exc_info=True,
        )


def gc_after_provider_settlement(
    instance_id: str,
    *,
    retired_build: str | None = None,
    moved_from_builds: Collection[str] = (),
    settled_git_oid: str | None = None,
    candidate_lock_hashes: Collection[str] | None = None,
    candidate_installation_ids: Collection[str] | None = None,
) -> ProviderCustodyGcReport:
    """Bounded custody GC triggered after a provider move or retire settles.

    Never falls back to an unbounded daemon-wide scan; full mark-and-sweep is
    reserved for startup or explicit repair via ``service_gc_provider_custody``.
    """

    from cruxible_core.runtime.playbill_manager import get_playbill_manager

    manager = get_playbill_manager()
    instance = manager.get(instance_id)
    operator = manager.provider_runtime_operator()
    candidate_builds: tuple[str, ...] | None = None
    if retired_build is not None:
        build_name = retired_build.removeprefix("Provider:")
        target_oid = settled_git_oid or instance.accepted_coordinate().git_oid
        locks, builds = _extract_build_gc_keys(instance, target_oid, (provider_path(build_name),))
        candidate_lock_hashes = locks
        candidate_builds = builds or (build_name,)
    elif moved_from_builds:
        target_oid = settled_git_oid or instance.accepted_coordinate().git_oid
        moved_paths = tuple(
            dict.fromkeys(
                provider_path(build.removeprefix("Provider:"))
                for build in moved_from_builds
                if build
            )
        )
        locks, builds = _extract_build_gc_keys(instance, target_oid, moved_paths)
        candidate_lock_hashes = locks
        candidate_builds = builds or tuple(
            dict.fromkeys(build.removeprefix("Provider:") for build in moved_from_builds if build)
        )
    elif candidate_lock_hashes is None and candidate_installation_ids is None:
        locks, builds = _settlement_candidates_from_head_delta(
            instance, settled_git_oid=settled_git_oid
        )
        if not locks and not builds:
            return ProviderCustodyGcReport()
        candidate_lock_hashes = locks
        candidate_builds = builds
    return service_gc_provider_custody(
        instance,
        operator=operator,
        candidate_lock_hashes=candidate_lock_hashes if candidate_lock_hashes is not None else (),
        candidate_installation_ids=candidate_installation_ids,
        candidate_build_names=candidate_builds,
    )
