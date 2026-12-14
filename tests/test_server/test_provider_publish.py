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
import os
import sys
import tomllib
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, Literal

import pytest
from packaging.utils import canonicalize_name, parse_wheel_filename
from scripts.provision_provider_wheelhouse import (
    WHEELHOUSE_ENV,
    load_provisioned_wheelhouse,
    provision_wheelhouse,
)

from cruxible_client import Field, Subject
from cruxible_client._error_base import CoreError
from cruxible_client.contracts.authoring.inputs import (
    CapabilityInput,
    CaptureContractInput,
    ContractInput,
    LineInput,
    ProcedureInput,
    ProcedureMandateInput,
)
from cruxible_client.contracts.cas_contracts import BodyAccessContext
from cruxible_client.contracts.procedures.line_specs import LineFindings
from cruxible_client.contracts.provider_installation import ProviderInstallRequest
from cruxible_client.transport.http import CruxibleClient
from cruxible_core.cli.provider_publish import (
    RUNTIME_PYTHON_ENV,
    publish_provider_file,
)
from cruxible_core.cli.provider_wheels import install_provider_wheel
from cruxible_core.errors import ConfigError
from cruxible_core.providers import package_materialization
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
    registry_packages: dict[str, dict[str, Any]]

    @property
    def registry_pyyaml_package(self) -> dict[str, Any]:
        return self.registry_packages["pyyaml"]

    @property
    def all_wheels(self) -> tuple[Path, ...]:
        return (self.runtime_wheel, *self.runtime_deps, *self.build_deps, self.unrelated_wheel)

    def runtime_deps_without(self, *excluded: str) -> tuple[Path, ...]:
        excluded_names = {canonicalize_name(name) for name in excluded}
        return tuple(
            path
            for path in self.runtime_deps
            if canonicalize_name(parse_wheel_filename(path.name)[0]) not in excluded_names
        )

    @property
    def runtime_deps_without_pyyaml(self) -> tuple[Path, ...]:
        return self.runtime_deps_without("pyyaml")


@pytest.fixture(scope="session")
def offline_wheelhouse(tmp_path_factory: pytest.TempPathFactory) -> _OfflineWheelhouse:
    """Complete target-compatible runtime and build-backend wheels for offline tests.

    Reuses ``CRUXIBLE_OFFLINE_WHEELHOUSE`` when provisioned by CI (via
    ``scripts/provision_provider_wheelhouse.py``), or resolves and provisions
    the complete target-compatible locked closure once per session from
    ``CRUXIBLE_PROVIDERS_CHECKOUT`` / ``uv.lock`` before offline tests deny
    network access and clear ``UV_CACHE_DIR``.
    """

    _require_packager()
    provisioned = None
    env_root = os.environ.get(WHEELHOUSE_ENV)
    if env_root:
        provisioned = load_provisioned_wheelhouse(Path(env_root))
        assert provisioned is not None, (
            f"{WHEELHOUSE_ENV}={env_root} is incomplete or targets another environment"
        )
    if provisioned is None:
        directory = tmp_path_factory.mktemp("offline-publish-wheelhouse")
        provisioned = provision_wheelhouse(
            directory,
            providers_checkout=provider_checkout_path(),
            repo_root=REPO_ROOT,
        )
    assert "pyyaml" in provisioned.registry_packages, (
        "provisioned wheelhouse must retain locked registry package metadata for pyyaml"
    )
    extra_dir = tmp_path_factory.mktemp("offline-publish-extra")
    unrelated_wheel = _make_unrelated_wheel(extra_dir)
    return _OfflineWheelhouse(
        runtime_wheel=provisioned.runtime_wheel,
        runtime_deps=provisioned.runtime_deps,
        build_deps=provisioned.build_deps,
        unrelated_wheel=unrelated_wheel,
        registry_packages=provisioned.registry_packages,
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

    from cruxible_client import Cruxible
    from cruxible_client.contracts._capture_decodings import (
        CaptureDecoding,
        CaptureDecodingLimits,
    )
    from cruxible_client.contracts.capture_contract_inputs import CaptureContractInputRecord
    from cruxible_client.contracts.get_reads import GetRequest
    from cruxible_client.contracts.procedures.extract import (
        CaptureLayout,
        ExtractField,
        LayoutRecordSet,
    )

    _http, client, instance_id, _reviewer, runtime = publisher
    cx = Cruxible._from_client(client, instance_id=instance_id, workspace=tmp_path)

    # Seed accepted nested detail Contracts, row Contracts, a CaptureContract with a structured
    # LayoutRecordSet.row, and the operation's in/out Contracts.
    with cx.tx(because="Seed row Contracts and nested detail Contracts.") as contracts_tx:
        contracts_tx.add_definitions(
            ContractInput(
                kind="contract",
                name="feed.row.detail",
                version=1,
                fields={"code": "string{min_len: 1, max_len: 32}"},
                description="Nested detail pinned by feed.row.",
            ),
            ContractInput(
                kind="contract",
                name="feed.row",
                version=1,
                fields={
                    "item_id": "string{min_len: 1, max_len: 64}",
                    "detail": "feed.row.detail@1",
                },
                description="Row Contract for feed.json.",
            ),
            ContractInput(
                kind="contract",
                name="partial.struct.detail",
                version=1,
                fields={"code": "string{min_len: 1, max_len: 32}"},
                description="Nested detail pinned by partial.struct.row.",
            ),
            ContractInput(
                kind="contract",
                name="partial.struct.row",
                version=1,
                fields={
                    "item_id": "string{min_len: 1, max_len: 64}",
                    "detail": "partial.struct.detail@1",
                },
                description="Row Contract reached via structured row ref in partial --declares.",
            ),
            ContractInput(
                kind="contract",
                name="partial.str.detail",
                version=1,
                fields={"note": "string{min_len: 1, max_len: 64}"},
                description="Nested detail pinned by partial.str.row.",
            ),
            ContractInput(
                kind="contract",
                name="partial.str.row",
                version=1,
                fields={
                    "item_id": "string{min_len: 1, max_len: 64}",
                    "detail": "partial.str.detail@1",
                },
                description="Row Contract reached via string row ref in partial --declares.",
            ),
        )
    assert contracts_tx.receipt is not None and contracts_tx.receipt.status == "accepted", (
        contracts_tx.receipt
    )

    with cx.tx(because="Accept CaptureContract with structured row Contract.") as kind_tx:
        kind_tx.add_definitions(
            CaptureContractInput(
                kind="capture_contract",
                capture_contract=CaptureContractInputRecord(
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
                ),
            ),
            ContractInput(
                kind="contract",
                name="feed.consume.in",
                version=1,
                fields={"doc": "capture<feed.json>"},
                description="Input referencing accepted CaptureKind feed.json.",
            ),
            ContractInput(
                kind="contract",
                name="feed.consume.out",
                version=1,
                fields={"count": "int{min: 0}"},
                description="Output count.",
            ),
            CapabilityInput(
                kind="capability",
                name="feed.consume",
                version=1,
                description="Consume feed.json captures.",
                effect="pure",
                in_="feed.consume.in@1",
                out="feed.consume.out@1",
            ),
        )
    assert kind_tx.receipt is not None and kind_tx.receipt.status == "accepted", kind_tx.receipt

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
    if "dependencies" in package:
        lines.append(f"dependencies = {_format_toml_value(package['dependencies'])}")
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
        wheelhouse=offline_wheelhouse.runtime_wheel.parent.parent,
        dependency_wheels=(offline_wheelhouse.runtime_wheel, offline_wheelhouse.unrelated_wheel),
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


@pytest.mark.parametrize("offline_installer_http", [False], indirect=True)
def test_offline_publish_and_daemon_report_complete_missing_closure_in_one_refusal(
    offline_installer_http: tuple[Any, str, Any],
    offline_wheelhouse: _OfflineWheelhouse,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Multiple missing offline wheels are reported together in one CLI or daemon refusal."""

    http, instance_id, reviewer = offline_installer_http
    client = CruxibleClient(base_url="http://cruxible")
    client._client = http
    _accept(
        http,
        instance_id,
        reviewer,
        {**local_call_contract_files(), **local_call_capability_files()},
        name="offline-closure-capability",
    )

    monkeypatch.setenv(RUNTIME_PYTHON_ENV, sys.executable)
    cold_cache = tmp_path / "cold-uv-cache"
    _deny_network(monkeypatch, cold_cache)

    source = tmp_path / "offline_closure_missing.py"
    source.write_text(SOURCE.format(step=7))

    # 1. Cold CLI `provider publish --offline` missing multiple runtime deps AND build backend
    # reports all knowable missing distributions in ONE ConfigError.
    with pytest.raises(ConfigError) as refused_cli_cold:
        publish_provider_file(
            client,
            instance_id,
            source,
            runtime_wheel=offline_wheelhouse.runtime_wheel,
            dependency_wheels=(
                offline_wheelhouse.runtime_deps_without(
                    "packaging",
                    "pydantic",
                    "pydantic-core",
                    "pyyaml",
                    "typing-extensions",
                    "typing-inspection",
                )
            ),
            offline=True,
        )
    cli_cold_msg = str(refused_cli_cold.value)
    assert "uv lock failed" in cli_cold_msg
    for expected_pkg in (
        "packaging",
        "pydantic",
        "pydantic-core",
        "pyyaml",
        "typing-extensions",
        "typing-inspection",
        "hatchling",
    ):
        assert expected_pkg in cli_cold_msg, (expected_pkg, cli_cold_msg)
    assert "annotated-types" not in cli_cold_msg.split("Supplied wheels:")[0]

    # 2. Cold CLI packager path (CRUXIBLE_PROVIDER_RUNTIME_PYTHON unset, uv run --offline)
    # also reports all knowable missing distributions in ONE ConfigError.
    monkeypatch.delenv(RUNTIME_PYTHON_ENV, raising=False)
    with pytest.raises(ConfigError) as refused_packager:
        publish_provider_file(
            client,
            instance_id,
            source,
            runtime_wheel=offline_wheelhouse.runtime_wheel,
            dependency_wheels=offline_wheelhouse.runtime_deps_without("pyyaml", "packaging"),
            offline=True,
        )
    packager_msg = str(refused_packager.value)
    assert "pyyaml" in packager_msg
    assert "packaging" in packager_msg
    assert "hatchling" in packager_msg
    monkeypatch.setenv(RUNTIME_PYTHON_ENV, sys.executable)

    # 3. Cold `uv build --wheel --offline` missing multiple build-backend wheels (hatchling
    # supplied without its transitive build deps, or build deps omitted) reports them together.
    hatchling_only = tuple(
        path
        for path in offline_wheelhouse.build_deps
        if canonicalize_name(parse_wheel_filename(path.name)[0]) == "hatchling"
    )
    assert hatchling_only
    with pytest.raises(ConfigError) as refused_build:
        publish_provider_file(
            client,
            instance_id,
            source,
            runtime_wheel=offline_wheelhouse.runtime_wheel,
            dependency_wheels=(*offline_wheelhouse.runtime_deps, *hatchling_only),
            offline=True,
        )
    build_msg = str(refused_build.value)
    assert "uv build --wheel failed" in build_msg
    for expected_build_dep in ("pathspec", "pluggy", "trove-classifiers"):
        assert expected_build_dep in build_msg, (expected_build_dep, build_msg)

    # Produce a valid baseline offline wheel and lock to test daemon materialization refusals.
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

    # 4. Daemon offline resolution with MULTIPLE path-locked wheels omitted lists ALL of them
    # in ONE cruxible.provider.offline_artifact_missing refusal.
    only_runtime_and_annotated = (
        offline_wheelhouse.runtime_wheel,
        *offline_wheelhouse.runtime_deps_without(
            "packaging",
            "pydantic",
            "pydantic-core",
            "pyyaml",
            "typing-extensions",
            "typing-inspection",
        ),
    )
    path_lock = tmp_path / "multi-path.uv.lock"
    path_lock.write_text(local_lock_text, encoding="utf-8")
    with pytest.raises(CoreError) as refused_daemon_path:
        install_provider_wheel(
            client,
            instance_id,
            wheel=wheel_file,
            lock=path_lock,
            dependency_wheels=only_runtime_and_annotated,
            offline=True,
        )
    assert getattr(refused_daemon_path.value, "error_code", None) == (
        "cruxible.provider.offline_artifact_missing"
    )
    daemon_path_msg = str(refused_daemon_path.value)
    for expected_pkg in (
        "packaging==",
        "pydantic==",
        "pydantic-core==",
        "pyyaml==",
        "typing-extensions==",
        "typing-inspection==",
    ):
        assert expected_pkg in daemon_path_msg, (expected_pkg, daemon_path_msg)
    assert "annotated-types==" not in daemon_path_msg

    # 5. Daemon offline materialization with MULTIPLE registry-locked wheels omitted lists ALL
    # of them in ONE cruxible.provider.offline_artifact_missing refusal.
    multi_registry_text = local_lock_text
    for pkg_name in ("annotated-types", "packaging", "pyyaml"):
        multi_registry_text = _replace_package_in_lock(
            multi_registry_text,
            pkg_name,
            _render_registry_package_toml(offline_wheelhouse.registry_packages[pkg_name]),
        )
    registry_lock = tmp_path / "multi-registry.uv.lock"
    registry_lock.write_text(multi_registry_text, encoding="utf-8")
    with pytest.raises(CoreError) as refused_daemon_registry:
        install_provider_wheel(
            client,
            instance_id,
            wheel=wheel_file,
            lock=registry_lock,
            dependency_wheels=(
                offline_wheelhouse.runtime_wheel,
                *offline_wheelhouse.runtime_deps_without("annotated-types", "packaging", "pyyaml"),
            ),
            offline=True,
        )
    assert getattr(refused_daemon_registry.value, "error_code", None) == (
        "cruxible.provider.offline_artifact_missing"
    )
    daemon_registry_msg = str(refused_daemon_registry.value)
    for expected_pkg in ("annotated-types==", "packaging==", "pyyaml=="):
        assert expected_pkg in daemon_registry_msg, (expected_pkg, daemon_registry_msg)
    assert "pydantic==" not in daemon_registry_msg

    # 6. Mixed lock (missing path-locked pydantic-core + missing registry-locked packaging/pyyaml
    # + non-target-compatible marker dependency) reports all target-compatible gaps together
    # and excludes non-target-compatible dependencies.
    mixed_text = local_lock_text
    for pkg_name in ("packaging", "pyyaml"):
        mixed_text = _replace_package_in_lock(
            mixed_text,
            pkg_name,
            _render_registry_package_toml(offline_wheelhouse.registry_packages[pkg_name]),
        )
    # Inject a non-target-compatible marker dependency onto cruxible-provider-runtime.
    mixed_text = mixed_text.replace(
        '{ name = "pyyaml" },',
        (
            '{ name = "pyyaml" },\n'
            '    { name = "non-target-os-only", marker = "sys_platform == \'nonexistent-os\'" },'
        ),
        1,
    )
    mixed_text += (
        '\n[[package]]\nname = "non-target-os-only"\nversion = "1.0.0"\n'
        'source = { path = "wheels/non_target_os_only-1.0.0-py3-none-any.whl" }\n'
    )
    mixed_lock = tmp_path / "mixed-marker.uv.lock"
    mixed_lock.write_text(mixed_text, encoding="utf-8")
    with pytest.raises(CoreError) as refused_mixed:
        install_provider_wheel(
            client,
            instance_id,
            wheel=wheel_file,
            lock=mixed_lock,
            dependency_wheels=(
                offline_wheelhouse.runtime_wheel,
                *offline_wheelhouse.runtime_deps_without("packaging", "pydantic-core", "pyyaml"),
            ),
            offline=True,
        )
    assert getattr(refused_mixed.value, "error_code", None) == (
        "cruxible.provider.offline_artifact_missing"
    )
    mixed_msg = str(refused_mixed.value)
    for expected_pkg in ("packaging==", "pydantic-core==", "pyyaml=="):
        assert expected_pkg in mixed_msg, (expected_pkg, mixed_msg)
    assert "non-target-os-only" not in mixed_msg


@pytest.fixture
def bound_triage_pipeline(
    publisher: tuple[Any, CruxibleClient, str, Any, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """An accepted v1 reducer, Line and settle Mandate, after the first run."""

    import hashlib
    from datetime import UTC, datetime

    from cruxible_client import Cruxible
    from cruxible_client.contracts.capture_contract_inputs import CaptureContractInputRecord
    from cruxible_core.runtime import host_api
    from tests.test_server.test_playbill_sdk_demo_world import _approve_and_activate

    http, client, instance_id, reviewer, runtime = publisher
    workspace = tmp_path / "workspace"
    (workspace / "feeds").mkdir(parents=True)
    feed_file = workspace / "feeds" / "advisories.json"
    feed_file.write_text(
        json.dumps(
            {
                "items": [
                    {"id": "ADV-1", "raw_status": "bad"},
                    {"id": "ADV-2", "raw_status": "clean"},
                ]
            }
        ),
        encoding="utf-8",
    )

    # Attach workspace and allow it in daemon operational config so workspace.file@1 reads it.
    host_api.attach_workspace(instance_id, str(workspace))
    manager = get_playbill_manager()
    operator = manager.provider_runtime_operator()
    monkeypatch.setattr(
        operator,
        "config",
        operator.config.model_copy(update={"workspace_allowed_roots": (str(workspace.resolve()),)}),
    )

    cx = Cruxible._from_client(  # noqa: SLF001
        client,
        instance_id=instance_id,
        workspace=workspace,
        clock=lambda: datetime.now(UTC),
    )

    # Under independent approval, approve & activate any pending genesis seed proposal first
    # (which installs workspace.file@1 and its builtin Contracts).
    for pending in client.list_proposals(instance_id).entries:
        if pending.status not in {"activated", "accepted", "superseded", "withdrawn", "rejected"}:
            _approve_and_activate(http, instance_id, reviewer, pending.proposal_id)

    # 1. Seed world vocabulary.
    class TriageAdvisory(Subject):
        """Advisory under pipeline triage."""

        kind = "sec.advisory"
        slug: Annotated[str, Field(key=True, max_len=32)]
        status: Annotated[
            Literal["affected", "not_affected"],
            Field(role="observation", contracts=("sec.raw_feed",)),
        ]

    with cx.tx(because="seed advisory world", accept="never") as vocab_tx:
        vocab_tx.add_definitions(
            CaptureContractInput(
                kind="capture_contract",
                capture_contract=CaptureContractInputRecord(
                    name="sec.raw_feed",
                    shape="http_response",
                    grade="observed",
                ),
            )
        )
        vocab_tx.schema(TriageAdvisory)
    assert vocab_tx.receipt is not None and vocab_tx.receipt.proposal_id is not None
    _approve_and_activate(http, instance_id, reviewer, vocab_tx.receipt.proposal_id)
    cx.refresh()

    # 2. Author declarative pipeline via cx.pipeline(...) + cx.target("sec.advisory", ...).
    def _build_triage_pipe() -> Any:
        return cx.pipeline(
            "sec.triage",
            inputs=cx.file_input(
                "source",
                capture_contract="sec.raw_feed",
                logical_source="advisory.feed",
                path="feeds/advisories.json",
            ),
            outputs=cx.target("sec.advisory", fields=("status",), create="if_absent"),
            description="Reduce raw advisory feed into advisory status claims.",
            rationale="Author declarative sec.triage pipeline.",
        )

    pipe = _build_triage_pipe()
    with cx.tx(because="Preview sec.triage pipeline.", dry_run=True) as prev_tx:
        prev_tx.stage(pipe)
    assert prev_tx.receipt is not None and prev_tx.receipt.status in (
        "would_accept",
        "would_await_approval",
    )
    with cx.tx(because="Author declarative sec.triage pipeline.", accept="never") as pipe_tx:
        pipe_tx.stage(pipe)
    assert pipe_tx.receipt is not None and pipe_tx.receipt.proposal_id is not None
    _approve_and_activate(http, instance_id, reviewer, pipe_tx.receipt.proposal_id)
    cx.refresh()
    plan_before = _build_triage_pipe().plan()

    # 3. Publish a plain Python reducer (ZERO @derive, ZERO runtime imports!) via --pipeline.
    reducer = tmp_path / "triage_reducer.py"
    v1_text = (
        "def reduce(source):\n"
        "    data = source.json()\n"
        "    return [\n"
        "        {\n"
        "            'slug': row['id'],\n"
        "            'status': 'affected' if row['raw_status'] == 'bad' else 'not_affected',\n"
        "        }\n"
        "        for row in data['items']\n"
        "    ]\n"
    )
    reducer.write_text(v1_text, encoding="utf-8")
    v1_digest = "sha256:" + hashlib.sha256(v1_text.encode("utf-8")).hexdigest()

    pipe = _build_triage_pipe()
    pub1 = pipe.publish_provider(reducer, runtime_wheel=runtime)
    assert pub1.package.pipeline == "sec.triage"
    assert pub1.package.source_digest == v1_digest
    assert pub1.package.operations == ("sec.triage.reduce",)
    assert pub1.install.status == "awaiting_approval", pub1.install
    _approve_and_activate(http, instance_id, reviewer, pub1.install.proposal_id)
    cx.refresh()

    # Repeat publish unchanged -> exact same version and build key (idempotent).
    pipe = _build_triage_pipe()
    pub1_repeat = pipe.publish_provider(reducer, runtime_wheel=runtime)
    assert pub1_repeat.package.version == pub1.package.version
    assert pub1_repeat.install.build == pub1.install.build
    assert pub1_repeat.install.status == "ready"

    # 4. Bind Line + settle Mandate via tx.stage(...), independently approve, and run.
    with cx.tx(because="Bind Line and settle Mandate for sec.triage.", accept="never") as line_tx:
        line_tx.stage(
            _build_triage_pipe(),
            provider=pub1,
            mandate="settle",
            allow_create=True,
            expires="P30D",
        )
    assert line_tx.receipt is not None and line_tx.receipt.proposal_id is not None
    _approve_and_activate(http, instance_id, reviewer, line_tx.receipt.proposal_id)
    cx.refresh()

    run1 = cx.line("sec.triage").run()
    assert run1.succeeded, run1
    adv1_claims = cx.get("sec.advisory/ADV-1").claims("sec.advisory.status")
    adv2_claims = cx.get("sec.advisory/ADV-2").claims("sec.advisory.status")
    assert [c.value for c in adv1_claims] == ["affected"]
    assert adv1_claims[0].verdict == "supported"
    assert [c.value for c in adv2_claims] == ["not_affected"]

    return cx, pipe, plan_before, reducer, pub1


@pytest.mark.parametrize("installer_http", [True], indirect=True)
def test_pipeline_plain_reducer_publish_bind_line_and_run_end_to_end(
    publisher,
    bound_triage_pipeline,
) -> None:
    import hashlib

    from tests.test_server.test_playbill_sdk_demo_world import _approve_and_activate

    http, client, instance_id, reviewer, runtime = publisher
    cx, pipe, plan_before, reducer, pub1 = bound_triage_pipeline
    # 5. Edit plain reducer logic and republish --move: distinct build, unchanged schemas!
    v2_text = (
        "def reduce(source):\n"
        "    data = source.json()\n"
        "    return [\n"
        "        {\n"
        "            'slug': row['id'],\n"
        "            'status': 'not_affected' if row['raw_status'] == 'bad' else 'affected',\n"
        "        }\n"
        "        for row in data['items']\n"
        "    ]\n"
    )
    reducer.write_text(v2_text, encoding="utf-8")
    v2_digest = "sha256:" + hashlib.sha256(v2_text.encode("utf-8")).hexdigest()

    pub2 = pipe.publish_provider(reducer, runtime_wheel=runtime, move=True)
    assert pub2.package.version != pub1.package.version
    assert pub2.install.build != pub1.install.build
    assert pub2.package.source_digest == v2_digest
    assert pub2.install.status == "awaiting_approval", pub2.install
    _approve_and_activate(http, instance_id, reviewer, pub2.install.proposal_id)

    # Underlying schema identities did not change at all.
    pipe_recheck = cx.pipeline(
        "sec.triage",
        inputs=cx.file_input(
            "source",
            capture_contract="sec.raw_feed",
            logical_source="advisory.feed",
            path="feeds/advisories.json",
        ),
        outputs=cx.target("sec.advisory", fields=("status",), create="if_absent"),
        description="Reduce raw advisory feed into advisory status claims.",
    )
    plan_after = pipe_recheck.plan()
    assert plan_after.input_contract == plan_before.input_contract
    assert plan_after.output_contract == plan_before.output_contract
    assert plan_after.derived_capture_contract == plan_before.derived_capture_contract
    assert plan_after.capability_ref == plan_before.capability_ref
    assert plan_after.created_artifacts == ()

    # Run 2 uses the new reducer build! Notice that because the Line moved to a new build
    # with subject_creation, governance C3 demoted the carried Mandate from settle -> propose
    # (until renewed via F5.3 renew_mandate), so Run 2 submits a proposal with the new values.
    run2 = cx.line("sec.triage").run()
    assert run2.succeeded, run2
    # If settled directly, read back immediately; if demoted to propose, approve the run proposal.
    if [c.value for c in cx.get("sec.advisory/ADV-1").claims("sec.advisory.status")] != [
        "not_affected"
    ]:
        pending_after_run2 = [
            entry
            for entry in client.list_proposals(instance_id, status="open").entries
            if entry.accepted_generation is None
        ]
        assert len(pending_after_run2) == 1, pending_after_run2
        _approve_and_activate(http, instance_id, reviewer, pending_after_run2[0].proposal_id)
    assert [c.value for c in cx.get("sec.advisory/ADV-1").claims("sec.advisory.status")] == [
        "not_affected"
    ]
    assert [c.value for c in cx.get("sec.advisory/ADV-2").claims("sec.advisory.status")] == [
        "affected"
    ]

    # Both live builds fit either Capability. Move the Procedure slot to an
    # equivalent new version, then stage the original pipeline from the head;
    # the Line must keep build 2 in both directions without any explicit binding.
    with cx.tx(because="Add an equivalent reducer Capability", accept="never") as cap_tx:
        cap_tx.add_definitions(
            CapabilityInput(
                kind="capability",
                name=plan_after.capability_name,
                version=2,
                effect="pure",
                description="Equivalent reducer contract.",
                in_=plan_after.input_contract,
                out=plan_after.output_contract,
            )
        )
    assert cap_tx.receipt is not None and cap_tx.receipt.proposal_id is not None
    _approve_and_activate(http, instance_id, reviewer, cap_tx.receipt.proposal_id)
    cx.refresh()
    from cruxible_client.contracts.procedures.authored import ProcedureSpec

    spec = (
        pipe_recheck._synthesize().procedure_sequence.spec().model_dump(mode="json", by_alias=True)
    )
    spec["slots"]["reduce"]["capability"] = f"{plan_after.capability_name}@2"
    with cx.tx(because="Move Procedure slot to equivalent v2 Capability", accept="never") as v2_tx:
        v2_tx.add_definitions(
            ProcedureInput(kind="procedure", spec=ProcedureSpec.model_validate(spec)),
            LineInput(
                kind="line",
                name="sec.triage",
                procedure_name="sec.triage",
                bindings={"reduce": f"{pub2.install.build}#sec.triage.reduce"},
                max_authority="settle",
            ),
            ProcedureMandateInput(
                kind="procedure_mandate",
                name="sec.triage.mandate",
                line_name="sec.triage",
                grants="propose",
                namespace=("claims", "subjects/sec.advisory"),
                expires="P30D",
            ),
        )
    assert v2_tx.receipt is not None and v2_tx.receipt.proposal_id is not None
    _approve_and_activate(http, instance_id, reviewer, v2_tx.receipt.proposal_id)
    cx.refresh()
    new_pipe = cx.pipeline(
        "sec.triage",
        inputs=pipe.inputs,
        outputs=cx.target("sec.advisory", fields=("status",), create="if_absent"),
    )
    with cx.tx(because="Carry the Line back to the original Capability", accept="never") as tx:
        tx.stage(new_pipe, carry_lines=True)
    assert tx.receipt is not None and tx.receipt.proposal_id is not None
    _approve_and_activate(http, instance_id, reviewer, tx.receipt.proposal_id)
    pin = cx._get("Line:sec.triage", "proof", None, None).proof["envelope"]["bindings"]["reduce"]
    assert pin["build"]["target"]["name"] == pub2.install.build
    assert pin["operation"] == "sec.triage.reduce"


@pytest.mark.parametrize("installer_http", [True], indirect=True)
def test_in_place_pipeline_provider_upgrade_and_settle_renewal(
    publisher,
    bound_triage_pipeline,
    offline_wheelhouse,
) -> None:
    from cruxible_core.cli.provider_publish import _resolve_pipeline_binding
    from tests.test_server.test_playbill_sdk_demo_world import _approve_and_activate

    http, client, instance_id, reviewer, _runtime = publisher
    cx, _, v1, reducer, pub1 = bound_triage_pipeline
    wheelhouse = offline_wheelhouse.runtime_wheel.parent.parent

    def successor():
        return cx.pipeline(
            "sec.triage",
            inputs=[
                cx.file_input(
                    "source",
                    capture_contract="sec.raw_feed",
                    logical_source="advisory.feed",
                    path="feeds/advisories.json",
                ),
                cx.file_input(
                    "override",
                    capture_contract="sec.raw_feed",
                    logical_source="override.feed",
                    path="feeds/override.json",
                    optional=True,
                ),
            ],
            outputs=cx.target("sec.advisory", fields=("status",), create="if_absent"),
        )

    def proof(ref):
        return cx._get(ref, "proof", None, None).proof

    def accept(pid):
        assert pid
        _approve_and_activate(http, instance_id, reviewer, pid)

    original_line = proof("Line:sec.triage")["envelope"]
    original_cap = proof(f"Capability:{v1.capability_ref}")
    original_contract = proof(f"Contract:{v1.input_contract}")
    original_proc = proof("Procedure:sec.triage")
    reducer.write_text(
        "def reduce(source, override):\n"
        "    assert override is None\n"
        '    rows = source.json()["items"]\n'
        '    return [{"slug": row["id"], "status": "not_affected"} for row in rows]\n'
    )
    draft = successor()
    assert draft.plan().capability_version == v1.capability_version + 1
    from cruxible_client import TxReceipt

    preview = draft.publish_provider(
        reducer, wheelhouse=wheelhouse, dry_run=True, at=draft.coordinate.git_oid
    )
    assert isinstance(preview, TxReceipt)
    assert preview.status in ("would_accept", "would_await_approval")
    assert preview.proposal_id is None
    assert proof("Procedure:sec.triage")["artifact_digest"] == original_proc["artifact_digest"]
    definitions = draft.publish_provider(reducer, wheelhouse=wheelhouse)
    assert isinstance(definitions, TxReceipt) and definitions.status == "proposed"
    assert definitions.proposal_id is not None
    accept(definitions.proposal_id)
    assert proof("Procedure:sec.triage")["artifact_digest"] == original_proc["artifact_digest"]
    assert proof("Line:sec.triage")["envelope"] == original_line
    assert (
        proof(f"Capability:{v1.capability_ref}")["artifact_digest"]
        == original_cap["artifact_digest"]
    )
    assert (
        proof(f"Contract:{v1.input_contract}")["artifact_digest"]
        == original_contract["artifact_digest"]
    )

    candidate = successor()
    binding = _resolve_pipeline_binding(
        client, instance_id, candidate.name, capability=candidate.plan().capability_ref
    )
    assert binding.input_contract == candidate.plan().input_contract
    with pytest.raises(ConfigError, match="must select a version"):
        _resolve_pipeline_binding(
            client, instance_id, candidate.name, capability="unrelated.reduce@2"
        )
    pub2 = candidate.publish_provider(reducer, wheelhouse=wheelhouse)
    assert pub2.install.build != pub1.install.build
    accept(pub2.install.proposal_id)

    with cx.tx(because="Succeed the Procedure and carry the active Line", accept="never") as tx:
        tx.stage(successor(), carry_lines=True, provider=pub2.install.build)
    accept(tx.receipt.proposal_id)
    line = proof("Line:sec.triage")["envelope"]
    assert line["bindings"]["reduce"]["build"]["target"]["name"] == pub2.install.build
    mandate = proof("ProcedureMandate:sec.triage.mandate")["envelope"]
    assert mandate["grants"] == "propose"

    # Renew propose on this same Line before explicitly restoring settle.
    with cx.tx(at="head", because="Renew propose on same Line.", accept="never") as keep:
        keep.renew_mandate("sec.triage.mandate", grants="propose", expires="P2D")
    assert keep.receipt is not None
    accept(keep.receipt.proposal_id)
    with cx.tx(
        at="head", because="Authorize this build to settle in the previous scope", accept="never"
    ) as renew:
        renew.renew_mandate("sec.triage.mandate", grants="settle", expires="P7D")
    accept(renew.receipt.proposal_id)
    restored = proof("ProcedureMandate:sec.triage.mandate")["envelope"]
    assert restored["grants"] == "settle"
    assert restored["line"] == mandate["line"]
    run = cx.line("sec.triage").run()
    assert run.succeeded, run
    assert [c.value for c in cx.get("sec.advisory/ADV-1").claims("sec.advisory.status")] == [
        "not_affected"
    ]


def test_publish_auto_accepts_additive_definitions_before_install(
    offline_installer_http,
    offline_wheelhouse,
    tmp_path: Path,
) -> None:
    from tests.test_server.test_pipeline_f51 import _connect, _seed_advisory_world

    http, instance_id, _ = offline_installer_http
    cx = _connect(http, instance_id, tmp_path)
    _seed_advisory_world(cx)
    feed = cx.file_input("feed", capture_contract="sec.raw_source", logical_source="feed")
    first = cx.pipeline(
        "sec.triage", inputs=feed, outputs=cx.target("sec.advisory", fields=("status",))
    )
    with cx.tx(because="Stage initial sec.triage pipeline.") as first_tx:
        first_tx.stage(first)
    assert first_tx.receipt is not None and first_tx.receipt.status == "accepted"
    cx.refresh()
    old_proc = cx._get("Procedure:sec.triage", "proof", None, None).proof["artifact_digest"]
    newer = cx.pipeline(
        "sec.triage", inputs=feed, outputs=cx.target("sec.advisory", fields=("status", "summary"))
    )
    reducer = tmp_path / "triage.py"
    reducer.write_text("def reduce(feed):\n    return []\n")
    wheelhouse = tmp_path / "flat-wheels"
    wheelhouse.mkdir()
    for wheel in offline_wheelhouse.all_wheels:
        (wheelhouse / wheel.name).symlink_to(wheel)
    result = newer.publish_provider(reducer, wheelhouse=wheelhouse, at=newer.coordinate.git_oid)
    assert result.install.status == "ready"
    assert newer.plan().output_contract in result.package.carries
    assert cx._get("Procedure:sec.triage", "proof", None, None).proof["artifact_digest"] == old_proc


@pytest.mark.parametrize("installer_http", [True], indirect=True)
def test_pipeline_state_only_plain_reducer_runs_end_to_end(
    publisher: tuple[Any, CruxibleClient, str, Any, Path],
    tmp_path: Path,
) -> None:
    """Wave 2 Review #1 P1 #5: state-only cx.pipeline(state_input(query=...)) with plain reducer
    publishes and settles end to end on unmodified runtime 0.6.0 with deterministic observed_at."""

    from datetime import UTC, datetime

    from cruxible_client import Cruxible
    from cruxible_client.contracts.artifacts import ArtifactIdentity
    from cruxible_client.contracts.authoring.inputs import QueryDefinitionInput
    from cruxible_client.contracts.query.definitions import QueryDefinitionSpec
    from cruxible_client.contracts.query.grammar import (
        QueryClaimValueRef,
        QueryEntry,
        QueryProjection,
        QueryProjectionField,
    )
    from tests.test_server.test_playbill_sdk_demo_world import _approve_and_activate

    http, client, instance_id, reviewer, runtime = publisher
    workspace = tmp_path / "state_only_workspace"
    workspace.mkdir()

    cx = Cruxible._from_client(  # noqa: SLF001
        client,
        instance_id=instance_id,
        workspace=workspace,
        clock=lambda: datetime.now(UTC),
    )

    for entry in client.list_proposals(instance_id, status="open").entries:
        if entry.accepted_generation is None:
            _approve_and_activate(http, instance_id, reviewer, entry.proposal_id)

    # 1. Seed vocabulary + row_contract + QueryDefinition + two baseline Subjects.
    class StateOnlyAdvisory(Subject):
        """Advisory evaluated from state."""

        kind = "sec.advisory"
        slug: Annotated[str, Field(key=True, max_len=32)]
        raw_status: Annotated[str, Field(max_len=32, role="normative")]
        status: Annotated[Literal["affected", "not_affected"], Field(role="normative")]

    with cx.tx(
        because="Seed state-only advisory vocabulary and typed query.",
        accept="never",
    ) as vocab_tx:
        vocab_tx.schema(StateOnlyAdvisory)
        vocab_tx.add_definitions(
            ContractInput(
                kind="contract",
                name="sec.raw_adv_row",
                version=1,
                fields={
                    "slug": "string{max_len: 32}",
                    "raw_status": "string{max_len: 32}",
                },
                description="Typed row contract for sec.raw_advisories query.",
            ),
            QueryDefinitionInput(
                kind="query_definition",
                query_definition=QueryDefinitionSpec(
                    identity=ArtifactIdentity(kind="QueryDefinition", name="sec.raw_advisories"),
                    entry=QueryEntry(binding="a", subject_kinds=("sec.advisory",)),
                    result_binding="a",
                    projection=QueryProjection(
                        fields=(
                            QueryProjectionField(
                                name="raw_status",
                                value=QueryClaimValueRef(
                                    binding="a", predicate="sec.advisory.raw_status"
                                ),
                            ),
                            QueryProjectionField(
                                name="slug",
                                value=QueryClaimValueRef(
                                    binding="a", predicate="sec.advisory.slug"
                                ),
                            ),
                        )
                    ),
                    row_contract="sec.raw_adv_row@1",
                ),
            ),
        )
    assert vocab_tx.receipt is not None and vocab_tx.receipt.proposal_id is not None
    _approve_and_activate(http, instance_id, reviewer, vocab_tx.receipt.proposal_id)
    cx.refresh()

    with cx.tx(because="Seed two baseline advisories.", accept="never") as seed_tx:
        seed_tx.put_raw("sec.advisory", "ADV-1", raw_status="bad")
        seed_tx.put_raw("sec.advisory", "ADV-2", raw_status="ok")
    assert seed_tx.receipt is not None and seed_tx.receipt.outcome is not None
    seed_write = seed_tx.receipt.outcome
    assert seed_write.proposal is not None
    _approve_and_activate(http, instance_id, reviewer, seed_write.proposal.proposal_id)
    cx.refresh()

    # 2. Author state-only pipeline (ZERO capture inputs!).
    def _build_state_pipe() -> Any:
        return cx.pipeline(
            "sec.state_triage",
            inputs=cx.state_input("baseline", query="sec.raw_advisories"),
            outputs=cx.target("sec.advisory", role="normative", fields=("status",), create="never"),
            description="Derive advisory status from accepted raw_status state rows.",
            rationale="Author state-only sec.state_triage pipeline.",
        )

    pipe = _build_state_pipe()
    with cx.tx(because="Preview state-only sec.state_triage.", dry_run=True) as prev_tx:
        prev_tx.stage(pipe)
    assert prev_tx.receipt is not None and prev_tx.receipt.status in (
        "would_accept",
        "would_await_approval",
    )
    with cx.tx(because="Author state-only sec.state_triage pipeline.", accept="never") as pipe_tx:
        pipe_tx.stage(pipe)
    assert pipe_tx.receipt is not None and pipe_tx.receipt.proposal_id is not None
    _approve_and_activate(http, instance_id, reviewer, pipe_tx.receipt.proposal_id)
    cx.refresh()

    # 3. Publish plain Python reducer (no @derive, no Capture inputs!).
    reducer = tmp_path / "state_triage.py"
    reducer.write_text(
        "def reduce(baseline):\n"
        "    return [\n"
        "        {\n"
        "            'slug': row['slug'],\n"
        "            'status': 'affected' if row['raw_status'] == 'bad' else 'not_affected',\n"
        "        }\n"
        "        for row in baseline\n"
        "    ]\n",
        encoding="utf-8",
    )
    pub = _build_state_pipe().publish_provider(reducer, runtime_wheel=runtime)
    assert pub.install.status == "awaiting_approval", pub.install
    _approve_and_activate(http, instance_id, reviewer, pub.install.proposal_id)
    cx.refresh()

    # 4. Bind Line + settle Mandate, independently approve, and run state-only pipeline!
    with cx.tx(because="Bind Line for sec.state_triage.", accept="never") as line_tx:
        line_tx.stage(
            _build_state_pipe(),
            provider=pub,
            mandate="settle",
            expires="P30D",
        )
    assert line_tx.receipt is not None and line_tx.receipt.proposal_id is not None
    _approve_and_activate(http, instance_id, reviewer, line_tx.receipt.proposal_id)
    cx.refresh()

    run = cx.line("sec.state_triage").run()
    assert run.succeeded, (run.status, run.outcome.terminal)
    adv1_status = cx.get("sec.advisory/ADV-1").claims("sec.advisory.status")
    adv2_status = cx.get("sec.advisory/ADV-2").claims("sec.advisory.status")
    assert [c.value for c in adv1_status] == ["affected"]
    assert [c.value for c in adv2_status] == ["not_affected"]
    assert adv1_status[0].verdict == "supported"
    assert adv2_status[0].verdict == "supported"


@pytest.mark.parametrize("installer_http", [True], indirect=True)
def test_pipeline_claim_only_plain_reducer_uses_canonical_evaluation_time(
    publisher: tuple[Any, CruxibleClient, str, Any, Path],
    tmp_path: Path,
) -> None:
    """Wave 2 Re-Check #2 Item #5: Claim-only state_input pipeline carries canonical
    evaluation_time via runtime coordinates (never 1970-01-01 UTC epoch fallback) and
    refuses source-free derivation if no canonical observation timestamp is supplied."""

    from datetime import UTC, datetime

    from cruxible_client import Cruxible
    from cruxible_core.cli.provider_publish import (
        _resolve_pipeline_binding,
        _stage_pipeline_source,
    )
    from tests.test_server.test_playbill_sdk_demo_world import _approve_and_activate

    http, client, instance_id, reviewer, runtime = publisher
    workspace = tmp_path / "claim_only_workspace"
    workspace.mkdir()

    cx = Cruxible._from_client(  # noqa: SLF001
        client,
        instance_id=instance_id,
        workspace=workspace,
        clock=lambda: datetime.now(UTC),
    )

    for entry in client.list_proposals(instance_id, status="open").entries:
        if entry.accepted_generation is None:
            _approve_and_activate(http, instance_id, reviewer, entry.proposal_id)

    class ClaimOnlyAdvisory(Subject):
        """Advisory evaluated from single Claim."""

        kind = "sec.advisory"
        slug: Annotated[str, Field(key=True, max_len=32)]
        raw_status: Annotated[str, Field(max_len=32, role="normative")]
        status: Annotated[Literal["affected", "not_affected"], Field(role="normative")]

    with cx.tx(because="Seed Claim-only advisory vocabulary.", accept="never") as vocab_tx:
        vocab_tx.schema(ClaimOnlyAdvisory)
    assert vocab_tx.receipt is not None and vocab_tx.receipt.proposal_id is not None
    _approve_and_activate(http, instance_id, reviewer, vocab_tx.receipt.proposal_id)
    cx.refresh()

    with cx.tx(because="Seed one advisory raw_status Claim.", accept="never") as seed_tx:
        seed_tx.put_raw("sec.advisory", "adv-1", raw_status="bad")
    assert seed_tx.receipt is not None and seed_tx.receipt.outcome is not None
    seed_write = seed_tx.receipt.outcome
    assert seed_write.proposal is not None
    _approve_and_activate(http, instance_id, reviewer, seed_write.proposal.proposal_id)
    cx.refresh()

    def _build_claim_pipe() -> Any:
        return cx.pipeline(
            "sec.claim_triage",
            inputs=cx.state_input(
                "raw_claim",
                claim_type="sec.advisory.raw_status",
                subject="adv-1",
                subject_kind="sec.advisory",
            ),
            outputs=cx.target("sec.advisory", role="normative", fields=("status",), create="never"),
            description="Derive advisory status from one accepted Claim read.",
            rationale="Author Claim-only sec.claim_triage pipeline.",
        )

    pipe = _build_claim_pipe()
    with cx.tx(because="Preview sec.claim_triage.", dry_run=True) as prev_tx:
        prev_tx.stage(pipe)
    assert prev_tx.receipt is not None and prev_tx.receipt.status in (
        "would_accept",
        "would_await_approval",
    )
    with cx.tx(because="Author Claim-only sec.claim_triage pipeline.", accept="never") as pipe_tx:
        pipe_tx.stage(pipe)
    assert pipe_tx.receipt is not None and pipe_tx.receipt.proposal_id is not None
    _approve_and_activate(http, instance_id, reviewer, pipe_tx.receipt.proposal_id)
    cx.refresh()

    binding = _resolve_pipeline_binding(client, instance_id, "sec.claim_triage")
    assert binding.observed_at_field == "cruxible_observed_at"

    reducer = tmp_path / "claim_triage.py"
    reducer.write_text(
        "def reduce(raw_claim):\n"
        "    return [\n"
        "        {\n"
        "            'slug': 'adv-1',\n"
        "            'status': 'affected' if raw_claim['value'] == 'bad' else 'not_affected',\n"
        "        }\n"
        "    ]\n",
        encoding="utf-8",
    )
    # Verify staged module refuses source-free derivation when no timestamp is supplied
    # (zero 1970-01-01 epoch fallback).
    staged_bytes, _ = _stage_pipeline_source(
        reducer.read_bytes(), file=reducer, fn=None, binding=binding
    )
    staged_ns: dict[str, Any] = {"__name__": "test_claim_triage_staged"}
    exec(compile(staged_bytes, str(reducer), "exec"), staged_ns)
    with pytest.raises(ValueError, match="canonical observation timestamp"):
        staged_ns["__cruxible_pipeline_op__"].run({"raw_claim": {"value": "bad"}})

    pub = _build_claim_pipe().publish_provider(reducer, runtime_wheel=runtime)
    assert pub.install.status == "awaiting_approval", pub.install
    _approve_and_activate(http, instance_id, reviewer, pub.install.proposal_id)
    cx.refresh()

    with cx.tx(because="Bind Line for sec.claim_triage.", accept="never") as line_tx:
        line_tx.stage(
            _build_claim_pipe(),
            provider=pub,
            mandate="settle",
            expires="P30D",
        )
    assert line_tx.receipt is not None and line_tx.receipt.proposal_id is not None
    _approve_and_activate(http, instance_id, reviewer, line_tx.receipt.proposal_id)
    cx.refresh()

    run = cx.line("sec.claim_triage").run()
    assert run.succeeded, (run.status, run.outcome.terminal)
    adv_status = cx.get("sec.advisory/adv-1").claims("sec.advisory.status")
    assert [c.value for c in adv_status] == ["affected"]
    assert adv_status[0].verdict == "supported"

    # Verify the derived Capture envelope carries the canonical run evaluation instant,
    # NEVER 1970-01-01 UTC.
    captures = adv_status[0].captures
    assert captures
    cap_item = cx.get(f"Capture:{captures[0].capture_digest}", detail="proof")
    assert isinstance(cap_item.value, dict)
    cap_env = cap_item.value["envelope"]
    assert isinstance(cap_env, dict)
    observed_at = datetime.fromisoformat(str(cap_env["observed_at"]).replace("Z", "+00:00"))
    run_eval_time = datetime.fromisoformat(str(run.outcome.evaluation_time).replace("Z", "+00:00"))
    assert observed_at == run_eval_time
    assert observed_at.year >= 2026


@pytest.mark.parametrize("installer_http", [True], indirect=True)
def test_pipeline_multi_output_plain_reducer_settles_two_targets_atomically(
    publisher: tuple[Any, CruxibleClient, str, Any, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F6.1: cx.pipeline(..., outputs={'advisories': ..., 'ticks': ...}) lowers to rev-77
    grouped ClaimsStep (graph_format=9), shows both emitted targets in proposal review,
    publishes a plain reducer on unmodified runtime 0.6.0, and settles BOTH SubjectKinds
    atomically in ONE accepted generation.
    """
    from datetime import UTC, datetime

    from cruxible_client import Cruxible
    from cruxible_client.contracts.capture_contract_inputs import CaptureContractInputRecord
    from cruxible_core.runtime import host_api
    from tests.test_server.test_playbill_sdk_demo_world import _approve_and_activate

    http, client, instance_id, reviewer, runtime = publisher
    workspace = tmp_path / "multi_workspace"
    (workspace / "feeds").mkdir(parents=True)
    (workspace / "feeds" / "batch.json").write_text(
        json.dumps(
            {
                "tick": "tick-01",
                "advisories": [
                    {"id": "ADV-10", "severity": "critical"},
                    {"id": "ADV-11", "severity": "low"},
                ],
            }
        ),
        encoding="utf-8",
    )

    host_api.attach_workspace(instance_id, str(workspace))
    manager = get_playbill_manager()
    operator = manager.provider_runtime_operator()
    monkeypatch.setattr(
        operator,
        "config",
        operator.config.model_copy(update={"workspace_allowed_roots": (str(workspace.resolve()),)}),
    )

    cx = Cruxible._from_client(  # noqa: SLF001
        client,
        instance_id=instance_id,
        workspace=workspace,
        clock=lambda: datetime.now(UTC),
    )

    for entry in client.list_proposals(instance_id, status="open").entries:
        if entry.accepted_generation is None:
            _approve_and_activate(http, instance_id, reviewer, entry.proposal_id)

    # Seed two SubjectKinds (sec.advisory and sec.tick) plus raw feed CaptureContract.
    class MultiAdvisory(Subject):
        """Security advisory."""

        kind = "sec.advisory"
        slug: Annotated[str, Field(key=True, max_len=64)]
        status: Annotated[Literal["affected", "not_affected"], Field(role="normative")]

    class MultiTick(Subject):
        """Assessment tick."""

        kind = "sec.tick"
        tick_id: Annotated[str, Field(key=True, max_len=64)]
        verdict: Annotated[Literal["clear", "escalate"], Field(role="normative")]

    with cx.tx(
        because="Define two target SubjectKinds and feed CaptureContract.",
        accept="never",
    ) as vocab_tx:
        vocab_tx.add_definitions(
            CaptureContractInput(
                kind="capture_contract",
                capture_contract=CaptureContractInputRecord(
                    name="sec.batch_feed",
                    shape="http_response",
                    grade="observed",
                ),
            )
        )
        vocab_tx.schema(MultiAdvisory, MultiTick)
    assert vocab_tx.receipt is not None and vocab_tx.receipt.proposal_id is not None
    _approve_and_activate(http, instance_id, reviewer, vocab_tx.receipt.proposal_id)
    cx.refresh()

    def _build_multi_pipe() -> Any:
        return cx.pipeline(
            "sec.multi_triage",
            inputs=cx.file_input(
                "feed",
                capture_contract="sec.batch_feed",
                logical_source="sec.batch",
                path="feeds/batch.json",
            ),
            outputs={
                "advisories": cx.target(
                    "sec.advisory", role="normative", fields=("status",), create="if_absent"
                ),
                "ticks": cx.target(
                    "sec.tick", role="normative", fields=("verdict",), create="if_absent"
                ),
            },
            description=(
                "Atomically emit advisory statuses and tick verdict in one grouped terminal."
            ),
            rationale="Author multi-output sec.multi_triage pipeline.",
        )

    pipe = _build_multi_pipe()
    assert [name for name, _ in pipe.plan().record_sets] == ["advisories", "ticks"]
    with cx.tx(because="Preview multi-output sec.multi_triage.", dry_run=True) as prev_tx:
        prev_tx.stage(pipe)
    assert prev_tx.receipt is not None and prev_tx.receipt.status in (
        "would_accept",
        "would_await_approval",
    )

    with cx.tx(because="Author multi-output sec.multi_triage pipeline.", accept="never") as pipe_tx:
        pipe_tx.stage(pipe)
    assert pipe_tx.receipt is not None and pipe_tx.receipt.proposal_id is not None

    # Proposal review exposes BOTH emitted targets cleanly!
    from cruxible_client.contracts.proposal_summary import ReviewProcedureDefinition

    reviewed = cx.proposal(pipe_tx.receipt.proposal_id).review()
    proc_defs = [
        d
        for d in reviewed.summary.definitions
        if d.kind == "Procedure" and d.name == "sec.multi_triage"
    ]
    assert len(proc_defs) == 1
    proc_detail = proc_defs[0].detail
    assert isinstance(proc_detail, ReviewProcedureDefinition)
    assert {e.subject_kind for e in proc_detail.emissions} == {"sec.advisory", "sec.tick"}

    _approve_and_activate(http, instance_id, reviewer, pipe_tx.receipt.proposal_id)
    cx.refresh()

    # Confirm accepted Procedure uses graph_format=9.
    readiness = client.procedure_readiness(instance_id, "sec.multi_triage")
    assert readiness.artifact.definition.graph_format == 9

    # Plain reducer returns a dict keyed by both record set names (zero @derive boilerplate).
    reducer = tmp_path / "multi_triage.py"
    reducer.write_text(
        "def reduce(feed):\n"
        "    data = feed.json()\n"
        "    advs = [\n"
        "        {\n"
        "            'slug': row['id'],\n"
        "            'status': 'affected' if row['severity'] == 'critical' else 'not_affected',\n"
        "        }\n"
        "        for row in data['advisories']\n"
        "    ]\n"
        "    has_affected = any(a['status'] == 'affected' for a in advs)\n"
        "    ticks = [\n"
        "        {\n"
        "            'tick_id': data['tick'],\n"
        "            'verdict': 'escalate' if has_affected else 'clear',\n"
        "        }\n"
        "    ]\n"
        "    return {'advisories': advs, 'ticks': ticks}\n",
        encoding="utf-8",
    )
    pub = _build_multi_pipe().publish_provider(reducer, runtime_wheel=runtime)
    assert pub.install.status == "awaiting_approval", pub.install
    _approve_and_activate(http, instance_id, reviewer, pub.install.proposal_id)
    cx.refresh()

    with cx.tx(because="Bind Line for sec.multi_triage.", accept="never") as line_tx:
        line_tx.stage(
            _build_multi_pipe(),
            provider=pub,
            mandate="settle",
            allow_create=True,
            expires="P30D",
        )
    assert line_tx.receipt is not None and line_tx.receipt.proposal_id is not None
    _approve_and_activate(http, instance_id, reviewer, line_tx.receipt.proposal_id)
    cx.refresh()

    head_before = client.head(instance_id).coordinate
    assert head_before is not None
    run = cx.line("sec.multi_triage").run()
    assert run.succeeded, (run.status, run.outcome.terminal)
    assert len(run.outcome.terminal_egress) == 1
    assert run.outcome.terminal_egress[0].settle_outcome == "settled"
    head_after = client.head(instance_id).coordinate
    assert head_after is not None and head_after.git_oid != head_before.git_oid

    adv10_status = cx.get("sec.advisory/ADV-10").claims("sec.advisory.status")
    adv11_status = cx.get("sec.advisory/ADV-11").claims("sec.advisory.status")
    tick01_verdict = cx.get("sec.tick/tick-01").claims("sec.tick.verdict")
    assert [c.value for c in adv10_status] == ["affected"]
    assert [c.value for c in adv11_status] == ["not_affected"]
    assert [c.value for c in tick01_verdict] == ["escalate"]
    assert adv10_status[0].verdict == "supported"
    assert tick01_verdict[0].verdict == "supported"


@pytest.mark.parametrize("installer_http", [True], indirect=True)
def test_pipeline_workspace_glob_and_optional_file_on_a_line(
    publisher: tuple[Any, CruxibleClient, str, Any, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cruxible_client import Cruxible
    from cruxible_core.runtime import host_api
    from tests.test_server.test_playbill_sdk_demo_world import _approve_and_activate

    http, client, instance_id, reviewer, runtime = publisher
    workspace = tmp_path / "inputs"
    workspace.mkdir()
    host_api.attach_workspace(instance_id, str(workspace))
    operator = get_playbill_manager().provider_runtime_operator()
    monkeypatch.setattr(
        operator,
        "config",
        operator.config.model_copy(update={"workspace_allowed_roots": (str(workspace.resolve()),)}),
    )
    cx = Cruxible._from_client(client, instance_id=instance_id, workspace=workspace)
    for pending in client.list_proposals(instance_id, status="open").entries:
        _approve_and_activate(http, instance_id, reviewer, pending.proposal_id)
    from cruxible_client.contracts.capture_contract_inputs import CaptureContractInputRecord

    class ScanReport(Subject):
        """Scanned workspace file report."""

        kind = "scan.report"
        slug: Annotated[str, Field(key=True)]
        files: Annotated[str, Field(role="observation", contracts=("scan.config",))]

    with cx.tx(because="Track a file list", accept="never") as vocab_tx:
        vocab_tx.add_definitions(
            CaptureContractInput(
                kind="capture_contract",
                capture_contract=CaptureContractInputRecord(
                    name="scan.config", shape="http_response", grade="observed"
                ),
            )
        )
        vocab_tx.schema(ScanReport)
    assert vocab_tx.receipt is not None and vocab_tx.receipt.proposal_id is not None
    _approve_and_activate(http, instance_id, reviewer, vocab_tx.receipt.proposal_id)
    cx.refresh()

    def _build_collect_pipe() -> Any:
        return cx.pipeline(
            "scan.collect",
            inputs=[
                cx.files_input("files", glob="*.txt"),
                cx.file_input(
                    "config",
                    capture_contract="scan.config",
                    logical_source="scan.config",
                    path="config[1].json",
                    optional=True,
                ),
            ],
            outputs=cx.target("scan.report", fields=["files"]),
        )

    with cx.tx(because="Stage scan.collect pipeline.", accept="never") as pipe_tx:
        pipe_tx.stage(_build_collect_pipe())
    assert pipe_tx.receipt is not None and pipe_tx.receipt.proposal_id is not None
    _approve_and_activate(http, instance_id, reviewer, pipe_tx.receipt.proposal_id)
    cx.refresh()
    reducer = tmp_path / "collect.py"
    reducer.write_text(
        "def collect(files, config):\n"
        "    paths = [view.coordinate['relative_path'] for view in files]\n"
        "    holds = [{'target': path, 'reason': 'needs review'} for path in paths]\n"
        "    value = ','.join(paths) + (':' + config.text if config is not None else ':none')\n"
        "    rows = [{'slug': 'summary', 'files': value}]\n"
        "    if config is not None and config.text == 'create':\n"
        "        rows.append({'slug': 'extra', 'files': value})\n"
        "    return {'holds': holds, 'report': rows}\n"
    )
    pub = _build_collect_pipe().publish_provider(reducer, runtime_wheel=runtime)
    installation = pub.install
    assert installation.proposal_id
    _approve_and_activate(http, instance_id, reviewer, installation.proposal_id)
    cx.refresh()
    with cx.tx(because="Bind Line for scan.collect.", accept="never") as line_tx:
        line_tx.stage(
            _build_collect_pipe(),
            provider=pub,
            mandate="settle",
            allow_create=True,
        )
    assert line_tx.receipt is not None and line_tx.receipt.proposal_id is not None
    _approve_and_activate(http, instance_id, reviewer, line_tx.receipt.proposal_id)
    cx.refresh()

    def check(expected: str, held: int = 0) -> None:
        run = cx.line("scan.collect").run()
        assert run.succeeded, str(run.outcome.terminal)
        assert run.outcome.counts and run.outcome.counts.held == held
        assert run.outcome.counts.refused == 0
        assert run.outcome.counts.needs_attention == bool(held)
        gate = run.gate_outcome
        assert gate and gate.written_coordinate
        assert gate.status == ("review_required" if held else "settled")
        assert gate.cause == ("attention_required" if held else "settled")
        assert cx.get("scan.report/summary").claims("scan.report.files")[0].value == expected

    (workspace / "config1.json").write_text("unrelated")
    check(":none")
    for name in ("b.txt", "a.txt", "config[1].json"):
        (workspace / name).write_text("present")
    check("a.txt,b.txt:present", held=2)
    entries = cx.inbox().list(status="unread").rows
    assert len(entries) == 2
    payloads = [cx.inbox().get(row.item_id).payload for row in entries]
    assert sorted(p["target"] for p in payloads if isinstance(p, dict)) == ["a.txt", "b.txt"]
    assert all(isinstance(p, dict) and p["kind"] == "item_held" for p in payloads)
    assert cx.inbox_ack(entries[0].item_id).recorded
    assert cx.inbox_dismiss(entries[1].item_id, reason="Already triaged").recorded
    assert not cx.inbox().list(status="unread").rows

    # A held item cannot authorize a partial settlement outside the Line's mandate.
    from cruxible_client.contracts.authoring.models import MandateScopeAuthoring

    with cx.tx(because="Bind restricted Line without subject_creation.", accept="never") as rest_tx:
        rest_tx.add_definitions(
            LineInput(
                kind="line",
                name="scan.restricted",
                procedure_name="scan.collect",
                bindings={"reduce": installation.build},
                findings=LineFindings(inbox=("item_held",)),
                max_authority="settle",
            ),
            ProcedureMandateInput(
                kind="procedure_mandate",
                name="scan.restricted.mandate",
                line_name="scan.restricted",
                grants="settle",
                namespace=("claims",),
                scope=(
                    MandateScopeAuthoring.model_validate(
                        {
                            "claim_type": "scan.report.files",
                            "changes": {
                                "create": {"basis": ["extracted", "derived"]},
                                "revise": {"basis": ["extracted", "derived"]},
                            },
                        }
                    ),
                ),
                expires="P30D",
            ),
        )
    assert rest_tx.receipt is not None and rest_tx.receipt.proposal_id is not None
    _approve_and_activate(http, instance_id, reviewer, rest_tx.receipt.proposal_id)
    cx.refresh()
    (workspace / "config[1].json").write_text("create")
    gate = cx.line("scan.restricted").run().gate_outcome
    assert gate and gate.status == "review_required"
    assert gate.cause == "policy_refusal" and gate.written_coordinate is None
    assert (
        cx.get("scan.report/summary").claims("scan.report.files")[0].value == "a.txt,b.txt:present"
    )


@pytest.mark.parametrize("installer_http", [True], indirect=True)
def test_pipeline_deduplicated_holds_settle_cleanly_while_new_and_unrouted_holds_wake(
    publisher: tuple[Any, CruxibleClient, str, Any, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """End-to-end 0.7.2 regression: routed ongoing holds settle after dedup; new/unrouted wake."""
    from cruxible_client import Cruxible
    from cruxible_client.contracts.capture_contract_inputs import CaptureContractInputRecord
    from cruxible_client.contracts.procedures.line_specs import LineFindings
    from cruxible_core.runtime import host_api
    from tests.test_server.test_playbill_sdk_demo_world import _approve_and_activate

    http, client, instance_id, reviewer, runtime = publisher
    workspace = tmp_path / "inputs"
    workspace.mkdir()
    host_api.attach_workspace(instance_id, str(workspace))
    operator = get_playbill_manager().provider_runtime_operator()
    monkeypatch.setattr(
        operator,
        "config",
        operator.config.model_copy(update={"workspace_allowed_roots": (str(workspace.resolve()),)}),
    )
    cx = Cruxible._from_client(client, instance_id=instance_id, workspace=workspace)
    for pending in client.list_proposals(instance_id, status="open").entries:
        _approve_and_activate(http, instance_id, reviewer, pending.proposal_id)

    class ScanTick(Subject):
        """Routine scan tick."""

        kind = "scan.tick"
        slug: Annotated[str, Field(key=True)]
        digest: Annotated[str, Field(role="observation", contracts=("scan.tick_state",))]

    with cx.tx(because="Track routine ticks and holds", accept="never") as vocab_tx:
        vocab_tx.add_definitions(
            CaptureContractInput(
                kind="capture_contract",
                capture_contract=CaptureContractInputRecord(
                    name="scan.tick_state", shape="http_response", grade="observed"
                ),
            )
        )
        vocab_tx.schema(ScanTick)
    assert vocab_tx.receipt is not None and vocab_tx.receipt.proposal_id is not None
    _approve_and_activate(http, instance_id, reviewer, vocab_tx.receipt.proposal_id)
    cx.refresh()

    def _build_routine_pipe() -> Any:
        return cx.pipeline(
            "scan.routine",
            inputs=[
                cx.files_input("holds", glob="hold-*.txt"),
                cx.file_input(
                    "state",
                    capture_contract="scan.tick_state",
                    logical_source="scan.tick_state",
                    path="state.txt",
                ),
            ],
            outputs=cx.target("scan.tick", fields=["digest"]),
        )

    pipe = _build_routine_pipe()
    with cx.tx(because="Stage scan.routine pipeline.", accept="never") as pipe_tx:
        pipe_tx.stage(pipe)
    assert pipe_tx.receipt is not None and pipe_tx.receipt.proposal_id is not None
    _approve_and_activate(http, instance_id, reviewer, pipe_tx.receipt.proposal_id)
    cx.refresh()

    reducer = tmp_path / "routine.py"
    reducer.write_text(
        "def routine(holds, state):\n"
        "    hold_rows = [\n"
        "        {'target': view.coordinate['relative_path'], 'reason': view.text.strip()}\n"
        "        for view in holds\n"
        "    ]\n"
        "    rows = [{'slug': 'current', 'digest': state.text.strip()}]\n"
        "    return {'holds': hold_rows, 'tick': rows}\n"
    )
    # Local pipe.test dry-run always returns review_required when holds are present.
    _, test_gate = _build_routine_pipe().test(
        lambda holds, state: {
            "holds": [{"target": "hold-1.txt", "reason": "expired"}],
            "tick": [{"slug": "current", "digest": "t1"}],
        },
        holds=[],
        state="t1",
    )
    assert (test_gate.status, test_gate.cause) == ("review_required", "attention_required")

    pub = _build_routine_pipe().publish_provider(reducer, runtime_wheel=runtime)
    installation = pub.install
    assert installation.proposal_id
    _approve_and_activate(http, instance_id, reviewer, installation.proposal_id)
    cx.refresh()

    # Default pipeline Line routes item_held to the Line inbox.
    with cx.tx(because="Bind Line for scan.routine.", accept="never") as line_tx:
        line_tx.stage(
            _build_routine_pipe(),
            provider=pub,
            mandate="settle",
            allow_create=True,
        )
    assert line_tx.receipt is not None and line_tx.receipt.proposal_id is not None
    _approve_and_activate(http, instance_id, reviewer, line_tx.receipt.proposal_id)
    cx.refresh()

    # Run 1: first sighting of hold-1 -> inbox_new == 1, needs_attention == True.
    (workspace / "hold-1.txt").write_text("expired")
    (workspace / "state.txt").write_text("tick-1")
    run1 = cx.line("scan.routine").run()
    assert run1.succeeded, str(run1.outcome.terminal)
    assert run1.outcome.counts is not None
    assert (
        run1.outcome.counts.held,
        run1.outcome.counts.inbox,
        run1.outcome.counts.inbox_new,
        run1.outcome.counts.needs_attention,
    ) == (1, 1, 1, True)
    assert run1.gate_outcome is not None
    assert (run1.gate_outcome.status, run1.gate_outcome.cause) == (
        "review_required",
        "attention_required",
    )
    assert any(item.reason == "line_inbox_unread" for item in cx.next().items)

    # Operator links the inbox item to the Subject, clearing unread attention.
    (entry1,) = cx.inbox().list(status="unread").rows
    assert cx.inbox().link(entry1.item_id, subject="scan.tick/current").recorded
    assert not cx.inbox().list(status="unread").rows
    assert not any(item.reason == "line_inbox_unread" for item in cx.next().items)

    # Run 2: routine tick emits the same ongoing hold alongside a clean settled update ->
    # held == 1, inbox_new == 0, needs_attention == False, gate_outcome.status == "settled".
    (workspace / "state.txt").write_text("tick-2")
    run2 = cx.line("scan.routine").run()
    assert run2.succeeded, str(run2.outcome.terminal)
    assert run2.outcome.counts is not None
    assert (
        run2.outcome.counts.held,
        run2.outcome.counts.inbox,
        run2.outcome.counts.inbox_new,
        run2.outcome.counts.needs_attention,
    ) == (1, 0, 0, False)
    assert run2.gate_outcome is not None
    assert (run2.gate_outcome.status, run2.gate_outcome.cause) == ("settled", "settled")
    assert run2.gate_outcome.written_coordinate is not None
    assert cx.get("scan.tick/current").claims("scan.tick.digest")[0].value == "tick-2"
    assert cx.inbox().get(entry1.item_id).item.status == "linked"

    # Run 3: brand-new hold-2 emitted alongside ongoing hold-1 -> inbox_new == 1, wakes operator.
    (workspace / "hold-2.txt").write_text("drifted")
    (workspace / "state.txt").write_text("tick-3")
    run3 = cx.line("scan.routine").run()
    assert run3.succeeded, str(run3.outcome.terminal)
    assert run3.outcome.counts is not None
    assert (
        run3.outcome.counts.held,
        run3.outcome.counts.inbox,
        run3.outcome.counts.inbox_new,
        run3.outcome.counts.needs_attention,
    ) == (2, 1, 1, True)
    assert run3.gate_outcome is not None
    assert (run3.gate_outcome.status, run3.gate_outcome.cause) == (
        "review_required",
        "attention_required",
    )
    (entry2,) = cx.inbox().list(status="unread").rows
    assert cx.inbox_ack(entry2.item_id).recorded

    # Unrouted Line: explicit LineFindings(inbox=()) must fail closed on holds.
    from cruxible_client.contracts.authoring.models import MandateScopeAuthoring

    with cx.tx(because="Bind unrouted scan.routine_unrouted Line.", accept="never") as unrouted_tx:
        unrouted_tx.add_definitions(
            LineInput(
                kind="line",
                name="scan.routine_unrouted",
                procedure_name="scan.routine",
                bindings={"reduce": installation.build},
                findings=LineFindings(inbox=()),
                max_authority="settle",
            ),
            ProcedureMandateInput(
                kind="procedure_mandate",
                name="scan.routine_unrouted.mandate",
                line_name="scan.routine_unrouted",
                grants="settle",
                namespace=("claims",),
                scope=(
                    MandateScopeAuthoring.model_validate(
                        {
                            "claim_type": "scan.tick.digest",
                            "changes": {
                                "create": {"basis": ["extracted", "derived"]},
                                "revise": {"basis": ["extracted", "derived"]},
                            },
                        }
                    ),
                ),
                subject_creation=("scan.tick",),
                expires="P30D",
            ),
        )
    assert unrouted_tx.receipt is not None and unrouted_tx.receipt.proposal_id is not None
    _approve_and_activate(http, instance_id, reviewer, unrouted_tx.receipt.proposal_id)
    cx.refresh()
    (workspace / "state.txt").write_text("tick-4")
    run_unrouted = cx.line("scan.routine_unrouted").run()
    assert run_unrouted.succeeded, str(run_unrouted.outcome.terminal)
    assert run_unrouted.outcome.counts is not None
    assert (
        run_unrouted.outcome.counts.held,
        run_unrouted.outcome.counts.inbox,
        run_unrouted.outcome.counts.inbox_new,
        run_unrouted.outcome.counts.needs_attention,
    ) == (2, 0, 0, True)
    assert run_unrouted.gate_outcome is not None
    assert (run_unrouted.gate_outcome.status, run_unrouted.gate_outcome.cause) == (
        "review_required",
        "attention_required",
    )
