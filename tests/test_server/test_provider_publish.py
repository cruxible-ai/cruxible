"""End to end: publish one ``@derive`` file, run it, edit it, publish ``--move``, approve once.

Under ``--require-independent-approval`` iterating on a pure single-file
provider is one command and one approval: ``provider publish FILE --move``
proposes the new build and the Line moved onto it together. Needs a
``cruxible-provider-runtime`` with the single-file packager (0.6.0 and later)
installed here and a providers checkout (``CRUXIBLE_PROVIDERS_CHECKOUT``) whose
runtime wheel the publish transfers.
"""

from __future__ import annotations

import json
import platform
import subprocess
import sys
import tomllib
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from packaging.markers import default_environment
from packaging.tags import sys_tags
from packaging.utils import canonicalize_name, parse_wheel_filename

from cruxible_client._error_base import CoreError
from cruxible_client.contracts.cas_contracts import BodyAccessContext
from cruxible_client.contracts.provider_installation import ProviderInstallRequest
from cruxible_client.transport.http import CruxibleClient
from cruxible_core.cli.provider_publish import (
    BUILD_BACKEND,
    RUNTIME_PYTHON_ENV,
    publish_provider_file,
)
from cruxible_core.cli.provider_wheels import install_provider_wheel
from cruxible_core.errors import ConfigError
from cruxible_core.providers import package_materialization
from cruxible_core.providers.package_materialization import ArtifactTransport, uv_executable
from cruxible_core.runtime.playbill_manager import get_playbill_manager
from cruxible_core.runtime.provider_runtime import PROVIDER_RUNTIME_CONFIG_PATH
from tests.support.provider_checkout import provider_checkout_path
from tests.support.provider_installation import (
    local_call_capability_files,
    local_call_contract_files,
)
from tests.test_server.test_provider_installation import (  # noqa: F401 (fixture)
    _accept,
    _run_call,
    _run_line,
    installer_http,
)

pytestmark = pytest.mark.executor_only

REPO_ROOT = Path(__file__).resolve().parents[2]
RUNTIME_CLOSURE_PACKAGES = (
    "annotated-types",
    "packaging",
    "pydantic",
    "pydantic-core",
    "pyyaml",
    "typing-extensions",
    "typing-inspection",
)

SOURCE = '''"""Adds {step} to n."""

from cruxible_provider_runtime import derive


@derive(
    "local.increment",
    serves="local.increment",
    input_contract="local.increment.value@1",
    output_contract="local.increment.value@1",
)
def increment(n: int) -> dict:
    """Adds {step} to n."""
    return {{"n": n + {step}}}
'''


def _require_packager() -> None:
    try:
        import cruxible_provider_runtime.single_file  # noqa: F401
    except ModuleNotFoundError as exc:
        pytest.fail(
            "cruxible-provider-runtime>=0.6.0 with single_file packager is required "
            "(declared in pyproject.toml and pinned via CRUXIBLE_PROVIDERS_COMMIT); "
            f"cannot import cruxible_provider_runtime.single_file: {exc}"
        )


def _make_unrelated_wheel(directory: Path) -> Path:
    name = "unrelated-extra-pkg"
    dist = "unrelated_extra_pkg"
    version = "1.0.0"
    path = directory / f"{dist}-{version}-py3-none-any.whl"
    dist_info = f"{dist}-{version}.dist-info"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(f"{dist}/__init__.py", "VALUE = 1\n")
        archive.writestr(
            f"{dist_info}/METADATA",
            f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n",
        )
        archive.writestr(
            f"{dist_info}/WHEEL",
            "Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        )
        archive.writestr(f"{dist_info}/RECORD", "")
    return path


@dataclass(frozen=True)
class _OfflineWheelhouse:
    runtime_wheel: Path
    runtime_deps: tuple[Path, ...]
    build_deps: tuple[Path, ...]
    unrelated_wheel: Path
    registry_pyyaml_package: dict[str, Any]

    @property
    def all_wheels(self) -> tuple[Path, ...]:
        return (self.runtime_wheel, *self.runtime_deps, *self.build_deps, self.unrelated_wheel)

    @property
    def runtime_deps_without_pyyaml(self) -> tuple[Path, ...]:
        return tuple(
            path
            for path in self.runtime_deps
            if canonicalize_name(parse_wheel_filename(path.name)[0]) != "pyyaml"
        )


@pytest.fixture(scope="session")
def offline_wheelhouse(tmp_path_factory: pytest.TempPathFactory) -> _OfflineWheelhouse:
    """Real runtime, transitive (pyyaml/pydantic/etc.), and build-only wheels for offline tests.

    Populated once per session before offline tests deny network access and clear
    ``UV_CACHE_DIR``. Uses ``CRUXIBLE_PROVIDERS_CHECKOUT`` when set (as in CI)
    and falls back to the repo's pinned ``uv.lock`` otherwise, so the offline
    publish integration tests run unconditionally whenever the runtime is present.
    """

    _require_packager()
    from cruxible_provider_runtime import index, resolution
    from cruxible_provider_runtime import wheels as rt_wheels

    env = resolution.MarkerEnvironment(
        id=f"{sys.platform}-{platform.machine().lower()}-cp{sys.version_info.major}{sys.version_info.minor}",
        markers=default_environment(),
        tags=tuple(str(tag) for tag in sys_tags()),
    )
    fetcher = index.ArtifactFetcher(
        index.IndexConfig(index_urls=("https://files.pythonhosted.org/",)),
        ArtifactTransport(),
    )
    uv = uv_executable()
    directory = tmp_path_factory.mktemp("offline-publish-wheelhouse")
    runtime_dir = directory / "runtime"
    deps_dir = directory / "deps"
    build_dir = directory / "build"
    extra_dir = directory / "extra"
    for folder in (runtime_dir, deps_dir, build_dir, extra_dir):
        folder.mkdir()

    checkout = provider_checkout_path()
    if checkout is not None:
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
        runtime_lock = resolution.load_uv_lock(checkout / "packages/cruxible-provider-noop/uv.lock")
        resolved_runtime = resolution.resolve(
            runtime_lock,
            "cruxible-provider-noop",
            env,
            local_wheels={"cruxible-provider-runtime": rt_wheels.wheel_pin(runtime_wheel)},
        )
        runtime_deps: list[Path] = []
        for dist in resolved_runtime.distributions:
            if dist.name == "cruxible-provider-runtime":
                continue
            target = deps_dir / dist.filename
            target.write_bytes(fetcher.fetch(dist))
            runtime_deps.append(target)
        source_lock = runtime_lock
    else:
        repo_lock = resolution.load_uv_lock(REPO_ROOT / "uv.lock")
        runtime_pkg = next(
            row for row in repo_lock.packages if row["name"] == "cruxible-provider-runtime"
        )
        runtime_dist = resolution._pick_artifact(runtime_pkg, env)
        assert runtime_dist is not None
        runtime_wheel = runtime_dir / runtime_dist.filename
        runtime_wheel.write_bytes(fetcher.fetch(runtime_dist))
        runtime_deps = []
        for name in RUNTIME_CLOSURE_PACKAGES:
            pkg = next(row for row in repo_lock.packages if row["name"] == name)
            dist = resolution._pick_artifact(pkg, env)
            assert dist is not None, f"no compatible wheel for {name} in uv.lock"
            target = deps_dir / dist.filename
            target.write_bytes(fetcher.fetch(dist))
            runtime_deps.append(target)
        source_lock = repo_lock

    pyyaml_rows = [row for row in source_lock.packages if row["name"] == "pyyaml"]
    assert pyyaml_rows, "source lock must declare a registry pyyaml entry"
    registry_pyyaml_package = dict(pyyaml_rows[0])

    # Lock the exact build backend once so cold-cache `uv build --wheel --offline`
    # has all build-only wheels available via `--dependency`.
    build_project = directory / "build-backend-lock"
    build_project.mkdir()
    (build_project / "pyproject.toml").write_text(
        '[project]\nname = "build-backend-probe"\nversion = "0.1.0"\n'
        f'requires-python = ">=3.11"\ndependencies = [{json.dumps(BUILD_BACKEND)}]\n'
    )
    subprocess.run([uv, "lock"], cwd=build_project, check=True, capture_output=True)
    build_lock = resolution.load_uv_lock(build_project / "uv.lock")
    resolved_build = resolution.resolve(build_lock, "build-backend-probe", env)
    runtime_dep_names = {
        canonicalize_name(parse_wheel_filename(path.name)[0]) for path in runtime_deps
    }
    build_deps: list[Path] = []
    for dist in resolved_build.distributions:
        if canonicalize_name(dist.name) in runtime_dep_names:
            continue
        target = build_dir / dist.filename
        target.write_bytes(fetcher.fetch(dist))
        build_deps.append(target)

    unrelated_wheel = _make_unrelated_wheel(extra_dir)
    return _OfflineWheelhouse(
        runtime_wheel=runtime_wheel,
        runtime_deps=tuple(sorted(runtime_deps, key=lambda p: p.name)),
        build_deps=tuple(sorted(build_deps, key=lambda p: p.name)),
        unrelated_wheel=unrelated_wheel,
        registry_pyyaml_package=registry_pyyaml_package,
    )


@pytest.fixture
def offline_installer_http(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: Any):
    """Daemon HTTP fixture for offline publish tests (never skips when runtime is installed)."""

    _require_packager()
    state = tmp_path / "server-state"
    config = state / PROVIDER_RUNTIME_CONFIG_PATH
    config.parent.mkdir(parents=True)
    config.write_text(
        json.dumps(
            {
                "provider_index_urls": [
                    "https://pypi.org/simple",
                    "https://files.pythonhosted.org/",
                ],
            }
        )
    )
    from tests.test_server.conftest import _playbill_http

    world = _playbill_http(
        tmp_path, monkeypatch, require_independent_approval=getattr(request, "param", False)
    )
    http, instance_id, reviewer = next(world)
    yield http, instance_id, reviewer
    for _ in world:
        pass


@pytest.fixture
def publisher(installer_http, provider_checkout, monkeypatch):  # noqa: F811
    _require_packager()
    # The packager runs in this interpreter, whose runtime built the wheel transferred.
    monkeypatch.setenv(RUNTIME_PYTHON_ENV, sys.executable)
    http, instance_id, reviewer = installer_http
    client = CruxibleClient(base_url="http://cruxible")
    client._client = http
    runtime = next(provider_checkout.wheels.glob("cruxible_provider_runtime-*.whl"))
    return http, client, instance_id, reviewer, runtime


@pytest.mark.parametrize("installer_http", [True], indirect=True)
def test_publish_run_edit_and_move_is_one_command_and_one_approval(
    publisher, tmp_path: Path
) -> None:
    from tests.test_server.test_playbill_sdk_demo_world import _approve_and_activate

    http, client, instance_id, reviewer, runtime = publisher
    # The capability a slot names, and its Contract: the publish reads the pool here.
    _accept(
        http,
        instance_id,
        reviewer,
        {**local_call_contract_files(), **local_call_capability_files()},
        name="local-call-capability",
    )
    source = tmp_path / "local_inc.py"
    source.write_text(SOURCE.format(step=1))

    first = publish_provider_file(client, instance_id, source, runtime_wheel=runtime)
    package = first.package
    assert (package.distribution, package.module_name) == ("local-inc", "local_inc")
    assert package.operations == ("local.increment",)
    assert package.carries == ("local.increment.value@1",)
    assert package.version.startswith("0.0.0.dev")
    assert first.install.status == "awaiting_approval", first.install
    assert first.install.moved == ()
    _approve_and_activate(http, instance_id, reviewer, first.install.proposal_id)

    # The same file is the same version, wheel and build: nothing to propose.
    same = publish_provider_file(client, instance_id, source, runtime_wheel=runtime)
    assert same.package.version == package.version
    assert same.install.build == first.install.build
    assert same.install.installation_id == first.install.installation_id
    assert same.install.status == "ready" and same.install.registered

    line = "test.published-call-line"
    assert _run_call(
        http,
        instance_id,
        reviewer,
        build=first.install.build,
        value={"n": 2},
        name="published-call",
    ) == {"n": 3}

    source.write_text(SOURCE.format(step=2))
    moved = publish_provider_file(client, instance_id, source, runtime_wheel=runtime, move=True)
    assert moved.package.version != package.version
    assert moved.install.build != first.install.build
    assert moved.install.status == "awaiting_approval", moved.install
    (repin,) = moved.install.moved
    assert (repin.identity, repin.action) == (f"Line:{line}", "successor")
    assert (repin.from_build, repin.to_build) == (first.install.build, moved.install.build)
    review = client.review_proposal(instance_id, moved.install.proposal_id)
    actions = {(item.kind, item.action) for item in review.definitions}
    assert {("Provider", "created"), ("Line", "revised")} <= actions, actions
    # The Line still runs its accepted build until the one approval lands both.
    assert _run_line(instance_id, line) == {"n": 3}
    _approve_and_activate(http, instance_id, reviewer, moved.install.proposal_id)
    assert _run_line(instance_id, line) == {"n": 4}


def test_publish_discovers_accepted_structured_row_contracts_and_partial_declares(
    publisher: tuple[Any, CruxibleClient, str, Any, Path],
    tmp_path: Path,
) -> None:
    """Publish discovers structured row Contracts from accepted kinds and partial --declares."""

    from cruxible_client import (
        CaptureContractInputRecord,
        CaptureDecoding,
        CaptureDecodingLimits,
        CaptureLayout,
        Cruxible,
        ExtractField,
        LayoutRecordSet,
    )
    from cruxible_client.contracts.get_reads import GetRequest

    _http, client, instance_id, _reviewer, runtime = publisher
    cx = Cruxible._from_client(client, instance_id=instance_id, workspace=tmp_path)

    # Seed accepted nested detail Contracts, row Contracts, a CaptureContract with a structured
    # LayoutRecordSet.row, and the operation's in/out Contracts.
    contracts_intent = (
        cx.change_set(rationale="Seed row Contracts and nested detail Contracts.")
        .contract(
            "feed.row.detail",
            version=1,
            fields={"code": "string{min_len: 1, max_len: 32}"},
            description="Nested detail pinned by feed.row.",
        )
        .contract(
            "feed.row",
            version=1,
            fields={
                "item_id": "string{min_len: 1, max_len: 64}",
                "detail": "feed.row.detail@1",
            },
            description="Row Contract for feed.json.",
        )
        .contract(
            "partial.struct.detail",
            version=1,
            fields={"code": "string{min_len: 1, max_len: 32}"},
            description="Nested detail pinned by partial.struct.row.",
        )
        .contract(
            "partial.struct.row",
            version=1,
            fields={
                "item_id": "string{min_len: 1, max_len: 64}",
                "detail": "partial.struct.detail@1",
            },
            description="Row Contract reached via structured row ref in partial --declares.",
        )
        .contract(
            "partial.str.detail",
            version=1,
            fields={"note": "string{min_len: 1, max_len: 64}"},
            description="Nested detail pinned by partial.str.row.",
        )
        .contract(
            "partial.str.row",
            version=1,
            fields={
                "item_id": "string{min_len: 1, max_len: 64}",
                "detail": "partial.str.detail@1",
            },
            description="Row Contract reached via string row ref in partial --declares.",
        )
        .submit()
    )
    assert contracts_intent.outcome is not None and contracts_intent.outcome.status == "landed", (
        contracts_intent.diagnostics
    )

    accepted_kind_intent = (
        cx.change_set(rationale="Accept CaptureContract with structured row Contract.")
        .capture_contract(
            CaptureContractInputRecord(
                name="feed.json",
                shape="foreign_span",
                decoding=CaptureDecoding(
                    format="json",
                    limits=CaptureDecodingLimits(decoded_bytes=65536, depth=16, records=100),
                ),
                layout=CaptureLayout(
                    records={
                        "rows": LayoutRecordSet(
                            at="/rows/*",
                            row="feed.row@1",
                            fields={
                                "item_id": ExtractField(at="/item_id"),
                                "detail": ExtractField(at="/detail", type="feed.row.detail@1"),
                            },
                        )
                    }
                ),
            )
        )
        .contract(
            "feed.consume.in",
            version=1,
            fields={"doc": "capture<feed.json>"},
            description="Input referencing accepted CaptureKind feed.json.",
        )
        .contract(
            "feed.consume.out",
            version=1,
            fields={"count": "int{min: 0}"},
            description="Output count.",
        )
        .capability(
            "feed.consume",
            version=1,
            description="Consume feed.json captures.",
            effect="pure",
            in_="feed.consume.in@1",
            out="feed.consume.out@1",
        )
        .submit()
    )
    assert (
        accepted_kind_intent.outcome is not None and accepted_kind_intent.outcome.status == "landed"
    ), accepted_kind_intent.diagnostics

    # Verify the accepted CaptureContract proof envelope serializes row as a structured dict.
    proof = client.get(
        instance_id,
        request=GetRequest(ref="CaptureContract:feed.json", detail="proof", surface="cli"),
    ).proof
    assert proof is not None
    accepted_row = proof["envelope"]["layout"]["records"]["rows"]["row"]
    assert isinstance(accepted_row, dict)
    assert accepted_row["name"] == "feed.row"
    assert accepted_row["version"] == 1

    # 1. Zero --declares against already-accepted structured row Contract.
    zero_declares_src = tmp_path / "consume_accepted_feed.py"
    zero_declares_src.write_text(
        '''"""Consume an accepted feed.json CaptureKind."""

from cruxible_provider_runtime import derive


@derive(
    "feed.consume",
    serves="feed.consume",
    input_contract="feed.consume.in@1",
    output_contract="feed.consume.out@1",
)
def consume(doc) -> dict:
    """Count rows in doc."""
    return {"count": 0}
''',
        encoding="utf-8",
    )
    published_accepted = publish_provider_file(
        client,
        instance_id,
        zero_declares_src,
        runtime_wheel=runtime,
    )
    assert published_accepted.install.status == "ready"
    assert published_accepted.install.registered is True
    assert set(published_accepted.package.carries) == {
        "feed.consume.in@1",
        "feed.consume.out@1",
        "feed.row@1",
        "feed.row.detail@1",
        "feed.json",
    }

    # 2. Partial --declares supplying unaccepted CaptureKinds (one structured row ref, one string
    # row ref) while omitting the already-accepted row Contracts and nested detail Contracts.
    partial_declares = tmp_path / "partial_declares.json"
    partial_declares.write_text(
        json.dumps(
            {
                "contracts": [
                    {
                        "artifact_format": "cruxible-contract-v1",
                        "name": "partial.consume.in",
                        "version": 1,
                        "fields": {
                            "structured_doc": {
                                "type": {
                                    "kind": "capture",
                                    "capture_kind": "partial.struct.json",
                                }
                            },
                            "string_doc": {
                                "type": {
                                    "kind": "capture",
                                    "capture_kind": "partial.str.json",
                                }
                            },
                        },
                    },
                    {
                        "artifact_format": "cruxible-contract-v1",
                        "name": "partial.consume.out",
                        "version": 1,
                        "fields": {"ok": {"type": {"kind": "bool"}}},
                    },
                ],
                "capture_kinds": [
                    {
                        "name": "partial.struct.json",
                        "decoding": {
                            "format": "json",
                            "limits": {"decoded_bytes": 65536, "depth": 16, "records": 100},
                        },
                        "layout": {
                            "records": {
                                "rows": {
                                    "at": "/rows/*",
                                    "row": {"name": "partial.struct.row", "version": 1},
                                    "fields": {
                                        "item_id": {"at": "/item_id"},
                                        "detail": {
                                            "at": "/detail",
                                            "type": "partial.struct.detail@1",
                                        },
                                    },
                                }
                            }
                        },
                    },
                    {
                        "name": "partial.str.json",
                        "decoding": {
                            "format": "json",
                            "limits": {"decoded_bytes": 65536, "depth": 16, "records": 100},
                        },
                        "layout": {
                            "records": {
                                "rows": {
                                    "at": "/rows/*",
                                    "row": "partial.str.row@1",
                                    "fields": {
                                        "item_id": {"at": "/item_id"},
                                        "detail": {
                                            "at": "/detail",
                                            "type": "partial.str.detail@1",
                                        },
                                    },
                                }
                            }
                        },
                    },
                ],
                "built_against": [],
            }
        ),
        encoding="utf-8",
    )
    partial_src = tmp_path / "consume_partial_feed.py"
    partial_src.write_text(
        '''"""Consume CaptureKinds supplied via partial --declares."""

from cruxible_provider_runtime import derive


@derive(
    "partial.consume",
    serves="partial.consume",
    input_contract="partial.consume.in@1",
    output_contract="partial.consume.out@1",
)
def consume_partial(structured_doc, string_doc) -> dict:
    """Acknowledge both feeds."""
    return {"ok": True}
''',
        encoding="utf-8",
    )
    published_partial = publish_provider_file(
        client,
        instance_id,
        partial_src,
        runtime_wheel=runtime,
        declares=partial_declares,
    )
    assert published_partial.install.status == "ready"
    assert published_partial.install.registered is True
    assert set(published_partial.package.carries) == {
        "partial.consume.in@1",
        "partial.consume.out@1",
        "partial.struct.row@1",
        "partial.struct.detail@1",
        "partial.str.row@1",
        "partial.str.detail@1",
        "partial.struct.json",
        "partial.str.json",
    }


@pytest.mark.parametrize(
    ("body", "kind", "fragment"),
    [
        ("raise RuntimeError('boom')\n", "import failed", "RuntimeError: boom"),
        ("x = 1\n", "invalid package", "defines no @derive operation"),
        (
            "from __future__ import annotations\n"
            "from cruxible_provider_runtime import derive\n\n"
            "@derive('a.b', serves='a.b', input_contract='a.in@1', output_contract='a.out@1')\n"
            "def f(n: Undefined) -> dict:\n"
            '    """Does f."""\n'
            "    return {}\n",
            "invalid derive",
            "name 'Undefined' is not defined",
        ),
        (
            # A declaration the decorator refuses raises while the file is imported.
            "from cruxible_provider_runtime import derive\n\n"
            "@derive('a.b', serves='a.b', input_contract='a.in@1', output_contract='a.out@1')\n"
            "def f(n: int) -> dict:\n"
            "    return {}\n",
            "import failed",
            "DeriveDefinitionError",
        ),
    ],
)
def test_a_file_the_packager_refuses_is_a_typed_error_before_anything_is_sent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str, kind: str, fragment: str
) -> None:
    _require_packager()
    monkeypatch.setenv(RUNTIME_PYTHON_ENV, sys.executable)
    source = tmp_path / "broken_provider.py"
    source.write_text(body)

    class Untouched:
        def __getattr__(self, name: str) -> object:
            raise AssertionError(f"the daemon was called ({name}) for a refused file")

    with pytest.raises(ConfigError) as refused:
        publish_provider_file(Untouched(), "inst", source)  # type: ignore[arg-type]
    assert str(refused.value).startswith(f"broken_provider.py: {kind}: ")
    assert fragment in str(refused.value)


def _format_toml_value(value: Any) -> str:
    if isinstance(value, str):
        return json.dumps(value)
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, list):
        return "[" + ", ".join(_format_toml_value(item) for item in value) + "]"
    if isinstance(value, dict):
        inner = ", ".join(f"{k} = {_format_toml_value(v)}" for k, v in value.items())
        return "{ " + inner + " }"
    raise TypeError(f"unsupported TOML value: {value!r}")


def _render_registry_package_toml(package: dict[str, Any]) -> str:
    lines = ["[[package]]"]
    for key in ("name", "version", "source"):
        if key in package:
            lines.append(f"{key} = {_format_toml_value(package[key])}")
    if "sdist" in package:
        lines.append(f"sdist = {_format_toml_value(package['sdist'])}")
    if "wheels" in package:
        lines.append("wheels = [")
        for wheel in package["wheels"]:
            lines.append(f"    {_format_toml_value(wheel)},")
        lines.append("]")
    return "\n".join(lines) + "\n"


def _replace_package_in_lock(lock_text: str, package_name: str, replacement_toml: str) -> str:
    """Replace one ``[[package]]`` section in a ``uv.lock`` document."""

    sections = lock_text.split("\n[[package]]\n")
    out = [sections[0]]
    replaced = False
    for section in sections[1:]:
        parsed = tomllib.loads("[[package]]\n" + section)["package"][0]
        if canonicalize_name(str(parsed["name"])) == canonicalize_name(package_name):
            out.append(replacement_toml.removeprefix("[[package]]\n").rstrip("\n"))
            replaced = True
        else:
            out.append(section)
    assert replaced, f"package {package_name!r} not found in uv.lock"
    return "\n[[package]]\n".join(out)


def _deny_network(monkeypatch: pytest.MonkeyPatch, cold_cache: Path) -> None:
    cold_cache.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("UV_CACHE_DIR", str(cold_cache))
    monkeypatch.setenv("UV_NO_CONFIG", "1")
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("ALL_PROXY", "http://127.0.0.1:1")

    def forbidden_stream(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError(f"daemon attempted network fetch in offline mode: {args!r}")

    monkeypatch.setattr(package_materialization.httpx, "stream", forbidden_stream)


@pytest.mark.parametrize("offline_installer_http", [True], indirect=True)
def test_offline_publish_cold_wheelhouse_installs_and_runs_without_network(
    offline_installer_http: tuple[Any, str, Any],
    offline_wheelhouse: _OfflineWheelhouse,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cold offline publish builds, locks locally (including transitives), installs, and runs."""

    from tests.test_server.test_playbill_sdk_demo_world import _approve_and_activate

    http, instance_id, reviewer = offline_installer_http
    client = CruxibleClient(base_url="http://cruxible")
    client._client = http
    _accept(
        http,
        instance_id,
        reviewer,
        {**local_call_contract_files(), **local_call_capability_files()},
        name="offline-local-call-capability",
    )

    # Cold uv cache, no pre-configured runtime interpreter, and every network path denied.
    monkeypatch.delenv(RUNTIME_PYTHON_ENV, raising=False)
    _deny_network(monkeypatch, tmp_path / "cold-uv-cache")

    captured_requests: list[ProviderInstallRequest] = []
    original_install = client.install_provider

    def record_install(inst: str, req: ProviderInstallRequest) -> Any:
        captured_requests.append(req)
        return original_install(inst, req)

    monkeypatch.setattr(client, "install_provider", record_install)

    source = tmp_path / "offline_inc.py"
    source.write_text(SOURCE.format(step=1))

    # Supply the full wheelhouse including a duplicate runtime wheel, transitive runtime
    # wheels (pyyaml, pydantic, pydantic-core, ...), build-only wheels (hatchling, ...),
    # and an unrelated wheel.
    published = publish_provider_file(
        client,
        instance_id,
        source,
        runtime_wheel=offline_wheelhouse.runtime_wheel,
        dependency_wheels=offline_wheelhouse.all_wheels,
        offline=True,
    )
    assert published.install.status == "awaiting_approval", published.install
    assert len(captured_requests) == 1
    install_req = captured_requests[0]
    assert install_req.offline is True
    assert install_req.lock_digest is not None
    assert install_req.wheel is not None

    # Inspect the actual generated uv.lock and wheel METADATA stored in CAS.
    instance = get_playbill_manager().get(instance_id)
    access = BodyAccessContext(principal_id="test", can_read_body=True)
    lock_bytes = instance.body_store().read(install_req.lock_digest, access=access)
    parsed_lock = tomllib.loads(lock_bytes.decode("utf-8"))
    locked_by_name = {
        canonicalize_name(str(row["name"])): row
        for row in parsed_lock["package"]
        if canonicalize_name(str(row["name"])) != published.package.distribution
    }
    assert {
        "cruxible-provider-runtime",
        "pyyaml",
        "pydantic",
        "pydantic-core",
        "packaging",
    } <= set(locked_by_name), sorted(locked_by_name)
    for pkg_name, row in locked_by_name.items():
        pkg_source = row.get("source")
        assert isinstance(pkg_source, dict), (pkg_name, pkg_source)
        assert "registry" not in pkg_source, f"{pkg_name} locked as registry: {pkg_source}"
        assert "path" in pkg_source and str(pkg_source["path"]).startswith("wheels/"), (
            pkg_name,
            pkg_source,
        )

    # Unrelated and build-only wheels must NOT enter uv.lock, wheel METADATA, or transferred deps.
    excluded_names = {
        canonicalize_name(parse_wheel_filename(path.name)[0])
        for path in (*offline_wheelhouse.build_deps, offline_wheelhouse.unrelated_wheel)
    }
    assert excluded_names
    assert excluded_names.isdisjoint(locked_by_name)
    manifest_constraint_names = {
        canonicalize_name(str(item["name"]))
        for item in parsed_lock.get("manifest", {}).get("constraints", ())
    }
    assert excluded_names.isdisjoint(manifest_constraint_names)
    transferred_names = {
        canonicalize_name(parse_wheel_filename(item.filename)[0])
        for item in install_req.dependencies
    }
    assert excluded_names.isdisjoint(transferred_names)
    assert {"cruxible-provider-runtime", "pyyaml", "pydantic", "pydantic-core"} <= transferred_names

    wheel_bytes = instance.body_store().read(install_req.wheel.digest, access=access)
    built_wheel_path = tmp_path / install_req.wheel.filename
    built_wheel_path.write_bytes(wheel_bytes)
    with zipfile.ZipFile(built_wheel_path) as archive:
        (metadata_name,) = [n for n in archive.namelist() if n.endswith(".dist-info/METADATA")]
        metadata_text = archive.read(metadata_name).decode("utf-8")
    requires_dist = [
        line.removeprefix("Requires-Dist:").strip()
        for line in metadata_text.splitlines()
        if line.startswith("Requires-Dist:")
    ]
    assert len(requires_dist) == 1
    assert requires_dist[0].startswith("cruxible-provider-runtime")

    _approve_and_activate(http, instance_id, reviewer, published.install.proposal_id)
    assert _run_call(
        http,
        instance_id,
        reviewer,
        build=published.install.build,
        value={"n": 2},
        name="offline-published-call",
    ) == {"n": 3}

    # Re-publishing offline without the unrelated or duplicate wheels reproduces
    # the exact same version, build, and installation_id.
    again = publish_provider_file(
        client,
        instance_id,
        source,
        runtime_wheel=offline_wheelhouse.runtime_wheel,
        dependency_wheels=(*offline_wheelhouse.runtime_deps, *offline_wheelhouse.build_deps),
        offline=True,
    )
    assert again.package.version == published.package.version
    assert again.install.build == published.install.build
    assert again.install.installation_id == published.install.installation_id
    assert again.install.status == "ready" and again.install.registered


@pytest.mark.parametrize("offline_installer_http", [False], indirect=True)
def test_offline_publish_missing_wheel_returns_actionable_refusal(
    offline_installer_http: tuple[Any, str, Any],
    offline_wheelhouse: _OfflineWheelhouse,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Offline mode blocks daemon network fetches and refuses missing wheels clearly."""

    http, instance_id, reviewer = offline_installer_http
    client = CruxibleClient(base_url="http://cruxible")
    client._client = http
    _accept(
        http,
        instance_id,
        reviewer,
        {**local_call_contract_files(), **local_call_capability_files()},
        name="offline-refusal-capability",
    )

    monkeypatch.setenv(RUNTIME_PYTHON_ENV, sys.executable)
    _deny_network(monkeypatch, tmp_path / "cold-uv-cache")

    source = tmp_path / "offline_missing.py"
    source.write_text(SOURCE.format(step=5))

    # 1. Cold offline publish missing pyyaml fails cleanly before any network call.
    with pytest.raises(ConfigError, match="uv lock failed"):
        publish_provider_file(
            client,
            instance_id,
            source,
            runtime_wheel=offline_wheelhouse.runtime_wheel,
            dependency_wheels=(
                *offline_wheelhouse.runtime_deps_without_pyyaml,
                *offline_wheelhouse.build_deps,
            ),
            offline=True,
        )

    # First produce a valid wheel and lock offline so we can test daemon-side missing-wheel
    # enforcement on both a registry-locked entry (transport guard) and a path-locked entry.
    captured_requests: list[ProviderInstallRequest] = []
    original_install = client.install_provider

    def record_install(inst: str, req: ProviderInstallRequest) -> Any:
        captured_requests.append(req)
        return original_install(inst, req)

    monkeypatch.setattr(client, "install_provider", record_install)
    baseline = publish_provider_file(
        client,
        instance_id,
        source,
        runtime_wheel=offline_wheelhouse.runtime_wheel,
        dependency_wheels=offline_wheelhouse.all_wheels,
        offline=True,
    )
    assert baseline.install.status == "ready"
    install_req = captured_requests[-1]
    assert install_req.wheel is not None and install_req.lock_digest is not None

    instance = get_playbill_manager().get(instance_id)
    access = BodyAccessContext(principal_id="test", can_read_body=True)
    wheel_file = tmp_path / install_req.wheel.filename
    wheel_file.write_bytes(instance.body_store().read(install_req.wheel.digest, access=access))
    local_lock_text = (
        instance.body_store().read(install_req.lock_digest, access=access).decode("utf-8")
    )

    supplied_without_pyyaml = (
        offline_wheelhouse.runtime_wheel,
        *offline_wheelhouse.runtime_deps_without_pyyaml,
    )

    # 2. Registry-locked pyyaml omitted from transferred wheels: daemon ArtifactTransport
    # refuses offline network fetch (httpx.stream is never called) naming package, lock entry,
    # and supplied wheels.
    registry_lock_file = tmp_path / "registry-pyyaml.uv.lock"
    registry_lock_file.write_text(
        _replace_package_in_lock(
            local_lock_text,
            "pyyaml",
            _render_registry_package_toml(offline_wheelhouse.registry_pyyaml_package),
        ),
        encoding="utf-8",
    )
    with pytest.raises(CoreError) as refused_registry:
        install_provider_wheel(
            client,
            instance_id,
            wheel=wheel_file,
            lock=registry_lock_file,
            dependency_wheels=supplied_without_pyyaml,
            offline=True,
        )
    assert getattr(refused_registry.value, "error_code", None) == (
        "cruxible.provider.offline_artifact_missing"
    )
    registry_msg = str(refused_registry.value)
    assert "pyyaml==" in registry_msg
    assert "registry=https://pypi.org/simple" in registry_msg
    assert "https://files.pythonhosted.org/" in registry_msg
    assert "no supplied wheel for pyyaml" in registry_msg
    assert offline_wheelhouse.runtime_wheel.name in registry_msg
    assert "--dependency" in registry_msg
    assert getattr(refused_registry.value, "repair", None) is not None

    # 3. Path-locked pyyaml omitted from transferred wheels: daemon offline resolution refuses
    # naming package, lock entry, and supplied wheels.
    path_lock_file = tmp_path / "path-pyyaml.uv.lock"
    path_lock_file.write_text(local_lock_text, encoding="utf-8")
    with pytest.raises(CoreError) as refused_path:
        install_provider_wheel(
            client,
            instance_id,
            wheel=wheel_file,
            lock=path_lock_file,
            dependency_wheels=supplied_without_pyyaml,
            offline=True,
        )
    assert getattr(refused_path.value, "error_code", None) == (
        "cruxible.provider.offline_artifact_missing"
    )
    path_msg = str(refused_path.value)
    assert "pyyaml==" in path_msg
    assert "wheels/pyyaml-" in path_msg
    assert "no supplied wheel for pyyaml" in path_msg
    assert offline_wheelhouse.runtime_wheel.name in path_msg
    assert "--dependency" in path_msg
