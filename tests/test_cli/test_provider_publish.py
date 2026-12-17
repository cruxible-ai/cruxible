"""``cruxible provider publish FILE``: names, versions, the shape pool and packager errors.

Everything here runs without the provider runtime's packager; the end-to-end
publish, run, edit, ``--move`` and one approval is
``tests/test_server/test_provider_publish.py``.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from click.testing import CliRunner

from cruxible_core.cli import provider_publish as publish
from cruxible_core.errors import ConfigError

INC = {
    "artifact_format": "cruxible-contract-v1",
    "name": "local.increment.value",
    "version": 1,
    "fields": {"n": {"type": {"kind": "int"}}},
}


def test_the_default_name_is_the_canonical_stem() -> None:
    assert publish.default_distribution_name(Path("stock_signals.py")) == "stock-signals"
    assert publish.default_distribution_name(Path("Stock.Signals.py")) == "stock-signals"
    assert publish.canonical_distribution_name("stock-signals") == "stock-signals"
    with pytest.raises(ConfigError, match="not canonical; use 'stock-signals'"):
        publish.canonical_distribution_name("Stock_Signals")
    with pytest.raises(ConfigError, match="not a distribution name"):
        publish.default_distribution_name(Path("-.py"))


def test_an_explicit_version_must_be_normalized() -> None:
    assert publish.normalized_version("1.2.0") == "1.2.0"
    with pytest.raises(ConfigError, match="not normalized; use '1.2.0rc1'"):
        publish.normalized_version("1.2.0-RC1")
    with pytest.raises(ConfigError, match="not a version"):
        publish.normalized_version("one")


def test_the_content_version_names_one_build_per_distinct_input() -> None:
    from packaging.version import Version

    pool = {"contracts": [INC], "capture_kinds": [], "built_against": []}
    first = publish.content_version(
        b"x = 1\n", distribution="local-inc", module_name="local_inc", pool=pool
    )
    assert first == publish.content_version(
        b"x = 1\n", distribution="local-inc", module_name="local_inc", pool=pool
    )
    assert str(Version(first)) == first and first.startswith("0.0.0.dev")
    assert Version(first).is_devrelease
    edits = {
        publish.content_version(
            b"x = 2\n", distribution="local-inc", module_name="local_inc", pool=pool
        ),
        publish.content_version(
            b"x = 1\n", distribution="other", module_name="local_inc", pool=pool
        ),
        publish.content_version(
            b"x = 1\n",
            distribution="local-inc",
            module_name="local_inc",
            pool={**pool, "contracts": []},
        ),
    }
    assert first not in edits and len(edits) == 3


@pytest.mark.parametrize(
    ("kind", "message"),
    [
        ("import_failed", "ZeroDivisionError: division by zero"),
        ("invalid_derive", "derive 'x' takes no positional parameter"),
        ("invalid_package", "module 'p' defines no @derive operation"),
    ],
)
def test_the_packagers_typed_error_is_a_config_error(
    tmp_path: Path, kind: str, message: str
) -> None:
    document = json.dumps({"error": {"kind": kind, "message": message}})
    command = (sys.executable, "-c", f"import sys; print({document!r}); sys.exit(1)")
    with pytest.raises(ConfigError) as refused:
        publish.run_packager(command, (), file=tmp_path / "p.py", cwd=tmp_path)
    assert str(refused.value) == f"p.py: {kind.replace('_', ' ')}: {message}"


def test_a_packager_that_does_not_answer_names_the_runtime_it_needs(tmp_path: Path) -> None:
    command = (sys.executable, "-c", "import sys; sys.stderr.write('No module named x'); exit(1)")
    with pytest.raises(ConfigError, match="cruxible-provider-runtime>=0.6.0.*No module named x"):
        publish.run_packager(command, (), file=tmp_path / "p.py", cwd=tmp_path)


def test_the_configured_runtime_interpreter_comes_first(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv(publish.RUNTIME_PYTHON_ENV, sys.executable)
    monkeypatch.setattr(publish, "_importable", lambda python: python == sys.executable)
    assert publish.packager_command(runtime_wheel=None, offline=False) == (
        sys.executable,
        "-m",
        "cruxible_provider_runtime.single_file",
    )
    monkeypatch.setattr(publish, "_importable", lambda _python: False)
    with pytest.raises(ConfigError, match="cannot import cruxible_provider_runtime.single_file"):
        publish.packager_command(runtime_wheel=None, offline=False)
    monkeypatch.delenv(publish.RUNTIME_PYTHON_ENV)
    wheel = tmp_path / "cruxible_provider_runtime-0.6.0-py3-none-any.whl"
    command = publish.packager_command(runtime_wheel=wheel, offline=True)
    assert command[1:7] == (
        "run",
        "--python",
        sys.executable,
        "--no-project",
        "--offline",
        "--with",
    )
    assert command[7] == str(wheel.resolve())
    assert "--no-index" not in command
    links_dir = tmp_path / "wheels"
    links_dir.mkdir()
    with_links = publish.packager_command(runtime_wheel=wheel, offline=True, find_links=links_dir)
    assert with_links[1:11] == (
        "run",
        "--python",
        sys.executable,
        "--no-project",
        "--offline",
        "--with",
        str(wheel.resolve()),
        "--find-links",
        str(links_dir.resolve()),
        "--no-index",
    )
    online_with_links = publish.packager_command(
        runtime_wheel=wheel, offline=False, find_links=links_dir
    )
    assert online_with_links[1:9] == (
        "run",
        "--python",
        sys.executable,
        "--no-project",
        "--with",
        str(wheel.resolve()),
        "--find-links",
        str(links_dir.resolve()),
    )
    assert "--offline" not in online_with_links
    assert "--no-index" not in online_with_links
    monkeypatch.setattr(publish.importlib.util, "find_spec", lambda _name: None)
    offline_req = publish.packager_command(runtime_wheel=None, offline=True, find_links=links_dir)
    assert "--find-links" in offline_req and "--no-index" in offline_req
    online_req = publish.packager_command(runtime_wheel=None, offline=False, find_links=links_dir)
    assert "--find-links" in online_req and "--no-index" not in online_req


@pytest.mark.parametrize("name", ["missing", "reducer.py"])
def test_publish_rejects_invalid_wheelhouse(tmp_path: Path, name: str) -> None:
    from cruxible_client import CruxibleClient

    file = tmp_path / "reducer.py"
    file.touch()
    with CruxibleClient(base_url="http://unused") as client:
        with pytest.raises(ConfigError, match="wheelhouse .* is not a directory"):
            publish.publish_provider_file(client, "inst", file, wheelhouse=tmp_path / name)


def test_pyproject_keeps_project_dependencies_clean_and_emits_local_constraints() -> None:
    import tomllib

    text = publish._pyproject(
        distribution="local-inc",
        version="0.0.0.dev1",
        module_name="local_inc",
        requirement="cruxible-provider-runtime>=0.6.0",
        entry_points={"local.increment": "local_inc:increment"},
        runtime_wheel="cruxible_provider_runtime-0.6.0-py3-none-any.whl",
        constraint_wheels={
            "pyyaml": "pyyaml-6.0.3-cp313-cp313-macosx_11_0_arm64.whl",
            "pydantic": "pydantic-2.12.5-py3-none-any.whl",
        },
    )
    parsed = tomllib.loads(text)
    assert parsed["project"]["dependencies"] == ["cruxible-provider-runtime>=0.6.0"]
    assert parsed["tool"]["uv"]["sources"] == {
        "cruxible-provider-runtime": {
            "path": "wheels/cruxible_provider_runtime-0.6.0-py3-none-any.whl"
        }
    }
    assert parsed["tool"]["uv"]["constraint-dependencies"] == [
        "pydantic @ file://${PROJECT_ROOT}/wheels/pydantic-2.12.5-py3-none-any.whl",
        "pyyaml @ file://${PROJECT_ROOT}/wheels/pyyaml-6.0.3-cp313-cp313-macosx_11_0_arm64.whl",
    ]


def test_collect_local_wheels_deduplicates_identical_and_refuses_conflicts(tmp_path: Path) -> None:
    rt = tmp_path / "cruxible_provider_runtime-0.6.0-py3-none-any.whl"
    rt.write_bytes(b"runtime-bytes")
    rt_copy = tmp_path / "copy" / rt.name
    rt_copy.parent.mkdir()
    rt_copy.write_bytes(b"runtime-bytes")
    pyyaml = tmp_path / "pyyaml-6.0.3-cp313-cp313-macosx_11_0_arm64.whl"
    pyyaml.write_bytes(b"yaml-bytes")

    effective, local = publish._collect_local_wheels(
        distribution="local-inc",
        runtime_wheel=rt,
        dependency_wheels=(rt_copy, pyyaml),
    )
    assert effective == rt.resolve()
    assert set(local) == {"cruxible-provider-runtime", "pyyaml"}

    # Passing runtime wheel via --dependency alone still promotes it to effective runtime wheel.
    promoted, local2 = publish._collect_local_wheels(
        distribution="local-inc",
        runtime_wheel=None,
        dependency_wheels=(rt, pyyaml),
    )
    assert promoted == rt.resolve()
    assert set(local2) == {"cruxible-provider-runtime", "pyyaml"}

    other_yaml = tmp_path / "pyyaml-6.0.2-cp313-cp313-macosx_11_0_arm64.whl"
    other_yaml.write_bytes(b"other-yaml-bytes")
    with pytest.raises(ConfigError, match="conflicting local wheels supplied for 'pyyaml'"):
        publish._collect_local_wheels(
            distribution="local-inc",
            runtime_wheel=rt,
            dependency_wheels=(pyyaml, other_yaml),
        )

    self_wheel = tmp_path / "local_inc-0.1.0-py3-none-any.whl"
    self_wheel.write_bytes(b"self")
    with pytest.raises(ConfigError, match="same distribution name as the provider"):
        publish._collect_local_wheels(
            distribution="local-inc",
            runtime_wheel=rt,
            dependency_wheels=(self_wheel,),
        )


def test_offline_missing_wheel_diagnostics_collect_complete_knowable_closure(
    tmp_path: Path,
) -> None:
    import zipfile

    def write_wheel(name: str, version: str, tag: str, requires: tuple[str, ...] = ()) -> Path:
        dist = name.replace("-", "_")
        path = tmp_path / f"{dist}-{version}-{tag}.whl"
        dist_info = f"{dist}-{version}.dist-info"
        meta_lines = ["Metadata-Version: 2.1", f"Name: {name}", f"Version: {version}"]
        meta_lines.extend(f"Requires-Dist: {req}" for req in requires)
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr(f"{dist}/__init__.py", "")
            archive.writestr(f"{dist_info}/METADATA", "\n".join(meta_lines) + "\n")
            archive.writestr(f"{dist_info}/WHEEL", f"Wheel-Version: 1.0\nTag: {tag}\n")
        return path

    rt = write_wheel(
        "cruxible-provider-runtime",
        "0.6.0",
        "py3-none-any",
        requires=(
            "alpha-pkg>=1.0",
            "beta-pkg>=2.0",
            "gamma-pkg>=3.0",
            'win-only-pkg>=1.0; sys_platform == "nonexistent-os"',
            'extra-only-pkg>=1.0; extra == "dev"',
        ),
    )
    beta = write_wheel(
        "beta-pkg",
        "2.1.0",
        "py3-none-any",
        requires=("delta-pkg==0.5.0",),
    )
    bad_gamma = write_wheel(
        "gamma-pkg",
        "3.0.0",
        "cp39-cp39-win32",
    )
    missing = publish._knowable_offline_missing_distributions(
        runtime_requirements=("cruxible-provider-runtime>=0.6.0",),
        local_by_name={
            "cruxible-provider-runtime": rt,
            "beta-pkg": beta,
            "gamma-pkg": bad_gamma,
        },
        include_build_backend=False,
        host_tags={"py3-none-any"},
    )
    joined = "; ".join(missing)
    assert "alpha-pkg>=1.0" in joined
    assert "delta-pkg==0.5.0" in joined
    assert "gamma-pkg>=3.0" in joined and "incompatible with host" in joined
    assert "beta-pkg" not in joined
    assert "win-only-pkg" not in joined
    assert "extra-only-pkg" not in joined

    lock_path = tmp_path / "uv.lock"
    lock_path.write_text(
        """version = 1

[[package]]
name = "demo-provider"
version = "0.0.0.dev1"
source = { virtual = "." }
dependencies = [{ name = "cruxible-provider-runtime" }]

[[package]]
name = "cruxible-provider-runtime"
version = "0.6.0"
source = { path = "wheels/cruxible_provider_runtime-0.6.0-py3-none-any.whl" }
dependencies = [
    { name = "alpha-pkg" },
    { name = "beta-pkg" },
    { name = "win-only-pkg", marker = "sys_platform == 'nonexistent-os'" },
]

[[package]]
name = "alpha-pkg"
version = "1.2.3"
source = { registry = "https://pypi.org/simple" }
wheels = [{ url = "https://files.pythonhosted.org/packages/alpha_pkg-1.2.3-py3-none-any.whl" }]

[[package]]
name = "beta-pkg"
version = "2.1.0"
source = { path = "wheels/beta_pkg-2.1.0-py3-none-any.whl" }
dependencies = [{ name = "delta-pkg" }]

[[package]]
name = "delta-pkg"
version = "0.5.0"
source = { registry = "https://pypi.org/simple" }
wheels = [{ url = "https://files.pythonhosted.org/packages/delta_pkg-0.5.0-py3-none-any.whl" }]

[[package]]
name = "win-only-pkg"
version = "1.0.0"
source = { registry = "https://pypi.org/simple" }
""",
        encoding="utf-8",
    )
    locked_missing = publish._locked_closure_missing_distributions(
        lock_path,
        distribution="demo-provider",
        local_by_name={"cruxible-provider-runtime": rt, "beta-pkg": beta},
        host_tags={"py3-none-any"},
    )
    assert locked_missing == (
        "alpha-pkg==1.2.3 (expected wheel alpha_pkg-1.2.3-py3-none-any.whl)",
        "delta-pkg==0.5.0 (expected wheel delta_pkg-0.5.0-py3-none-any.whl)",
    )


def test_publish_offline_warm_cache_registry_lock_refuses_all_missing_wheels_before_build(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When uv lock --offline resolves registry rows from warm cache, publish refuses all gaps."""

    import zipfile

    def write_wheel(name: str, version: str) -> Path:
        dist = name.replace("-", "_")
        path = tmp_path / f"{dist}-{version}-py3-none-any.whl"
        dist_info = f"{dist}-{version}.dist-info"
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr(f"{dist}/__init__.py", "")
            archive.writestr(
                f"{dist_info}/METADATA",
                f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n",
            )
            archive.writestr(f"{dist_info}/WHEEL", "Wheel-Version: 1.0\nTag: py3-none-any\n")
        return path

    rt = write_wheel("cruxible-provider-runtime", "0.6.0")
    source = tmp_path / "demo_warm.py"
    source.write_text("x = 1\n", encoding="utf-8")

    monkeypatch.setattr(
        publish,
        "packager_command",
        lambda **_kw: ("fake-packager",),
    )

    def fake_run_packager(
        _command: Any, arguments: Any, *, file: Path, cwd: Path
    ) -> dict[str, Any]:
        if arguments[0] == "describe":
            return {
                "operations": [
                    {
                        "name": "demo.op",
                        "in": "local.increment.value@1",
                        "out": "local.increment.value@1",
                    }
                ]
            }
        out_dir = Path(arguments[arguments.index("--out") + 1])
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "registration.json").write_text(json.dumps({"declares": {}}), encoding="utf-8")
        (out_dir / "manifest.json").write_text("{}", encoding="utf-8")
        return {
            "runtime_requirement": "cruxible-provider-runtime>=0.6.0",
            "entry_points": {"demo.op": "demo_warm:op"},
        }

    def fake_uv_step(arguments: Any, *, cwd: Path, what: str) -> None:
        if arguments[0] != "lock":
            raise AssertionError(f"unexpected uv step after lock refusal: {what}")
        (cwd / "uv.lock").write_text(
            """version = 1

[[package]]
name = "demo-warm"
version = "0.0.0.dev1"
source = { virtual = "." }
dependencies = [{ name = "cruxible-provider-runtime" }]

[[package]]
name = "cruxible-provider-runtime"
version = "0.6.0"
source = { path = "wheels/cruxible_provider_runtime-0.6.0-py3-none-any.whl" }
dependencies = [
    { name = "packaging" },
    { name = "pydantic" },
    { name = "pyyaml" },
]

[[package]]
name = "packaging"
version = "26.0"
source = { registry = "https://pypi.org/simple" }
wheels = [{ url = "https://files.pythonhosted.org/packages/packaging-26.0-py3-none-any.whl" }]

[[package]]
name = "pydantic"
version = "2.12.5"
source = { registry = "https://pypi.org/simple" }
dependencies = [{ name = "annotated-types" }]
wheels = [{ url = "https://files.pythonhosted.org/packages/pydantic-2.12.5-py3-none-any.whl" }]

[[package]]
name = "annotated-types"
version = "0.7.0"
source = { registry = "https://pypi.org/simple" }
wheels = [
    { url = "https://files.pythonhosted.org/packages/annotated_types-0.7.0-py3-none-any.whl" },
]

[[package]]
name = "pyyaml"
version = "6.0.3"
source = { registry = "https://pypi.org/simple" }
wheels = [{ url = "https://files.pythonhosted.org/packages/pyyaml-6.0.3-py3-none-any.whl" }]
""",
            encoding="utf-8",
        )

    monkeypatch.setattr(publish, "run_packager", fake_run_packager)
    monkeypatch.setattr(publish, "_uv_step", fake_uv_step)
    monkeypatch.setattr(
        publish,
        "install_provider_wheel",
        lambda *a, **kw: pytest.fail("daemon install should not run with missing locked wheels"),
    )
    client = _Client({"Contract:local.increment.value@1": INC})
    with pytest.raises(ConfigError) as refused:
        publish.publish_provider_file(
            client,  # type: ignore[arg-type]
            "inst",
            source,
            runtime_wheel=rt,
            offline=True,
        )
    message = str(refused.value)
    for expected in (
        "annotated-types==0.7.0",
        "packaging==26.0",
        "pydantic==2.12.5",
        "pyyaml==6.0.3",
    ):
        assert expected in message, (expected, message)
    assert "cruxible-provider-runtime==" not in message


class _Client:
    """Accepted envelopes by reference; anything else is not found, as ``get`` says."""

    def __init__(self, envelopes: dict[str, dict[str, Any]]) -> None:
        self.envelopes = envelopes
        self.reads: list[str] = []

    def get(self, _instance_id: str, *, request: Any) -> Any:
        self.reads.append(request.ref)
        if request.ref not in self.envelopes:
            error = LookupError(request.ref)
            error.error_code = "cruxible.get.ref_not_found"  # type: ignore[attr-defined]
            raise error
        return SimpleNamespace(proof={"envelope": self.envelopes[request.ref]})


def test_the_pool_is_what_the_operations_reach_from_the_instance_under_declares() -> None:
    row = {
        "artifact_format": "cruxible-contract-v1",
        "name": "feed.row",
        "version": 1,
        "fields": {"id": {"type": {"kind": "string"}}},
    }
    output = {
        "artifact_format": "cruxible-contract-v1",
        "name": "feed.output",
        "version": 1,
        "fields": {
            "doc": {"type": {"kind": "capture", "capture_kind": "feed.json"}},
            "inc": {"type": {"kind": "contract", "contract": {"name": INC["name"], "version": 1}}},
        },
    }
    kind = {
        "identity": {"kind": "CaptureContract", "name": "feed.json"},
        "decoding": {"format": "json"},
        "layout": {"records": {"rows": {"at": "/rows/*", "row": "feed.row@1"}}},
    }
    client = _Client(
        {
            "Contract:feed.output@1": output,
            "Contract:local.increment.value@1": INC,
            "Contract:feed.row@1": row,
            "CaptureContract:feed.json": kind,
            "Contract:unrelated@1": INC,
        }
    )
    given_input = {**INC, "name": "feed.input", "description": "supplied"}
    given = publish._Pool(contracts={("feed.input", 1): given_input})
    operations = [
        {
            "in": "feed.input@1",
            "out": "feed.output@1",
            "refusals": {"gone": {"contract": "feed.missing@1"}},
        }
    ]
    pool = publish.instance_pool(client, "inst", operations, given).document()  # type: ignore[arg-type]
    assert [item["name"] for item in pool["contracts"]] == [
        "feed.input",
        "feed.output",
        "feed.row",
        "local.increment.value",
    ]
    assert pool["contracts"][0] == given_input  # --declares wins; it was never read
    assert pool["capture_kinds"] == [
        {"name": "feed.json", "decoding": kind["decoding"], "layout": kind["layout"]}
    ]
    assert "Contract:feed.input@1" not in client.reads
    assert "Contract:unrelated@1" not in client.reads
    assert "Contract:feed.missing@1" in client.reads  # absent here: the packager says so


def test_instance_pool_discovers_structured_row_contracts_transitively() -> None:
    from cruxible_client.contracts.procedures.extract import (
        CaptureLayout,
        ExtractField,
        LayoutRecordSet,
    )
    from cruxible_client.contracts.shapes import ContractRef

    digest = "sha256:" + "a" * 64
    header_meta = {
        "artifact_format": "cruxible-contract-v1",
        "name": "feed.header.meta",
        "version": 1,
        "fields": {"source": {"type": {"kind": "string"}}},
    }
    row_detail = {
        "artifact_format": "cruxible-contract-v1",
        "name": "feed.row.detail",
        "version": 1,
        "fields": {"code": {"type": {"kind": "string"}}},
    }
    nested_row = {
        "artifact_format": "cruxible-contract-v1",
        "name": "nested.row",
        "version": 1,
        "fields": {"label": {"type": {"kind": "string"}}},
    }
    extra_row = {
        "artifact_format": "cruxible-contract-v1",
        "name": "feed.extra.row",
        "version": 1,
        "fields": {"flag": {"type": {"kind": "bool"}}},
    }
    feed_row = {
        "artifact_format": "cruxible-contract-v1",
        "name": "feed.row",
        "version": 1,
        "fields": {
            "id": {"type": {"kind": "string"}},
            "detail": {
                "type": {
                    "kind": "contract",
                    "contract": {"name": "feed.row.detail", "version": 1, "digest": digest},
                }
            },
            "attachment": {"type": {"kind": "capture", "capture_kind": "nested.json"}},
        },
    }
    op_in = {
        "artifact_format": "cruxible-contract-v1",
        "name": "feed.consume.in",
        "version": 1,
        "fields": {"doc": {"type": {"kind": "capture", "capture_kind": "feed.json"}}},
    }
    op_out = {
        "artifact_format": "cruxible-contract-v1",
        "name": "feed.consume.out",
        "version": 1,
        "fields": {"count": {"type": {"kind": "int"}}},
    }
    # Accepted CaptureContract envelopes serialize LayoutRecordSet.row as a structured dict.
    feed_kind = {
        "identity": {"kind": "CaptureContract", "name": "feed.json"},
        "decoding": {"format": "json"},
        "layout": {
            "header": {"meta": {"at": "/meta", "type": "feed.header.meta@1"}},
            "records": {
                "rows": {
                    "at": "/rows/*",
                    "row": {"name": "feed.row", "version": 1, "digest": digest},
                    "fields": {"id": {"at": "/id"}},
                },
                "extras": LayoutRecordSet(
                    at="/extras/*",
                    row=ContractRef(name="feed.extra.row", version=1, digest=digest),
                    fields={"flag": ExtractField(at="/flag", parse="bool")},
                ),
            },
        },
    }
    nested_kind = {
        "identity": {"kind": "CaptureContract", "name": "nested.json"},
        "decoding": {"format": "json"},
        "layout": CaptureLayout(
            records={
                "items": LayoutRecordSet(
                    at="/items/*",
                    row=ContractRef(name="nested.row", version=1, digest=digest),
                    fields={"label": ExtractField(at="/label")},
                )
            }
        ),
    }
    client = _Client(
        {
            "Contract:feed.consume.in@1": op_in,
            "Contract:feed.consume.out@1": op_out,
            "Contract:feed.row@1": feed_row,
            "Contract:feed.row.detail@1": row_detail,
            "Contract:feed.header.meta@1": header_meta,
            "Contract:feed.extra.row@1": extra_row,
            "Contract:nested.row@1": nested_row,
            "CaptureContract:feed.json": feed_kind,
            "CaptureContract:nested.json": nested_kind,
            "Contract:unrelated@1": INC,
        }
    )
    operations = [{"in": "feed.consume.in@1", "out": "feed.consume.out@1"}]
    pool = publish.instance_pool(client, "inst", operations, publish._Pool()).document()  # type: ignore[arg-type]
    assert [item["name"] for item in pool["contracts"]] == [
        "feed.consume.in",
        "feed.consume.out",
        "feed.extra.row",
        "feed.header.meta",
        "feed.row",
        "feed.row.detail",
        "nested.row",
    ]
    assert [item["name"] for item in pool["capture_kinds"]] == ["feed.json", "nested.json"]
    assert "Contract:unrelated@1" not in client.reads
    assert len(client.reads) == len(set(client.reads))


def test_instance_pool_traverses_partial_declares_capture_kinds_for_rows() -> None:
    digest = "sha256:" + "b" * 64
    struct_detail = {
        "artifact_format": "cruxible-contract-v1",
        "name": "partial.struct.detail",
        "version": 1,
        "fields": {"code": {"type": {"kind": "string"}}},
    }
    str_detail = {
        "artifact_format": "cruxible-contract-v1",
        "name": "partial.str.detail",
        "version": 1,
        "fields": {"note": {"type": {"kind": "string"}}},
    }
    struct_row = {
        "artifact_format": "cruxible-contract-v1",
        "name": "partial.struct.row",
        "version": 1,
        "fields": {
            "detail": {
                "type": {
                    "kind": "contract",
                    "contract": {"name": "partial.struct.detail", "version": 1, "digest": digest},
                }
            },
            # Cycle back to the partial --declares CaptureKind must terminate cleanly.
            "back": {"type": {"kind": "capture", "capture_kind": "partial.struct.json"}},
        },
    }
    str_row = {
        "artifact_format": "cruxible-contract-v1",
        "name": "partial.str.row",
        "version": 1,
        "fields": {
            "detail": {
                "type": {
                    "kind": "contract",
                    "contract": {"name": "partial.str.detail", "version": 1, "digest": digest},
                }
            }
        },
    }
    op_in = {
        "artifact_format": "cruxible-contract-v1",
        "name": "partial.op.in",
        "version": 1,
        "fields": {
            "a": {"type": {"kind": "capture", "capture_kind": "partial.struct.json"}},
            "b": {"type": {"kind": "capture", "capture_kind": "partial.str.json"}},
        },
    }
    op_out = {
        "artifact_format": "cruxible-contract-v1",
        "name": "partial.op.out",
        "version": 1,
        "fields": {"ok": {"type": {"kind": "bool"}}},
    }
    given_struct_kind = {
        "name": "partial.struct.json",
        "decoding": {"format": "json"},
        "layout": {
            "records": {
                "rows": {
                    "at": "/rows/*",
                    "row": {"name": "partial.struct.row", "version": 1},
                    "fields": {"detail": {"at": "/detail"}, "back": {"at": "/back"}},
                }
            }
        },
    }
    given_str_kind = {
        "name": "partial.str.json",
        "decoding": {"format": "json"},
        "layout": {
            "records": {
                "rows": {
                    "at": "/rows/*",
                    "row": "partial.str.row@1",
                    "fields": {"detail": {"at": "/detail"}},
                }
            }
        },
    }
    given = publish._Pool(
        contracts={
            ("partial.op.in", 1): op_in,
            ("partial.op.out", 1): op_out,
        },
        capture_kinds={
            "partial.struct.json": given_struct_kind,
            "partial.str.json": given_str_kind,
        },
    )
    client = _Client(
        {
            "Contract:partial.struct.row@1": struct_row,
            "Contract:partial.struct.detail@1": struct_detail,
            "Contract:partial.str.row@1": str_row,
            "Contract:partial.str.detail@1": str_detail,
        }
    )
    operations = [{"in": "partial.op.in@1", "out": "partial.op.out@1"}]
    pool = publish.instance_pool(client, "inst", operations, given).document()  # type: ignore[arg-type]
    assert [item["name"] for item in pool["contracts"]] == [
        "partial.op.in",
        "partial.op.out",
        "partial.str.detail",
        "partial.str.row",
        "partial.struct.detail",
        "partial.struct.row",
    ]
    assert [item["name"] for item in pool["capture_kinds"]] == [
        "partial.str.json",
        "partial.struct.json",
    ]
    # Partial --declares shapes win and are never re-read from the instance.
    assert "CaptureContract:partial.struct.json" not in client.reads
    assert "CaptureContract:partial.str.json" not in client.reads
    assert "Contract:partial.op.in@1" not in client.reads
    assert "Contract:partial.op.out@1" not in client.reads
    assert set(client.reads) == {
        "Contract:partial.struct.row@1",
        "Contract:partial.struct.detail@1",
        "Contract:partial.str.row@1",
        "Contract:partial.str.detail@1",
    }


def test_publish_renders_the_build_the_move_and_the_proposal(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from cruxible_client.contracts.provider_installation import (
        CarriedMandateV1,
        ProviderInstallResult,
        ProviderRepinV1,
    )
    from cruxible_core.cli.commands import playbill
    from cruxible_core.cli.main import cli

    file = tmp_path / "local_inc.py"
    file.write_text("x = 1\n")
    seen: dict[str, Any] = {}
    install = ProviderInstallResult(
        installation_id="sha256:" + "1" * 64,
        provider_id="local-inc",
        build="local-inc/abc",
        status="awaiting_approval",
        installed=True,
        registered=False,
        proposal_id="prop-1",
        moved=(
            ProviderRepinV1(
                identity="Line:inc",
                from_build="local-inc/old",
                to_build="local-inc/abc",
                action="successor",
            ),
        ),
        automation_carries=(
            CarriedMandateV1(
                identity="ProcedureMandate:inc-settle",
                line="Line:inc",
                old_line_digest="sha256:" + "2" * 64,
                old_artifact_digest="sha256:" + "3" * 64,
                old_grant="settle",
                new_grant="settle",
                loses_settle=False,
                retained_scope=("inc.value",),
                carries_line_enablement=True,
            ),
        ),
    )

    def fake_publish(_client: Any, _instance_id: str, path: Path, **options: Any) -> Any:
        seen.update(options, file=path)
        return publish.PublishResult(
            package=publish.PublishedPackage(
                file=str(path),
                distribution="local-inc",
                version="0.0.0.dev7",
                module_name="local_inc",
                wheel="local_inc-0.0.0.dev7-py3-none-any.whl",
                operations=("local.increment",),
            ),
            install=install,
        )

    monkeypatch.setattr(publish, "publish_provider_file", fake_publish)
    monkeypatch.setattr(playbill, "_server_call", lambda call, command_name: call(object(), "inst"))
    runner = CliRunner()
    result = runner.invoke(
        cli,
        [
            "provider",
            "publish",
            str(file),
            "--move",
            "--only",
            "inc",
            "--only",
            "Line:inc",
            "--offline",
            "--wheelhouse",
            str(tmp_path),
        ],
    )
    assert result.exit_code == 0, result.output
    assert seen["wheelhouse"] == tmp_path
    assert seen["move"] is True and seen["only"] == ("Line:inc",) and seen["offline"] is True
    assert "Built local-inc 0.0.0.dev7 (local_inc.py): local.increment" in result.output
    assert "local-inc/abc: awaiting_approval" in result.output
    assert "successor: Line:inc: local-inc/old -> local-inc/abc" in result.output
    assert "retains observation settle on inc.value; retains Line enablement" in result.output
    assert "Proposal: prop-1" in result.output

    # Retired declarative pipeline flags are rejected cleanly on `provider publish`.
    for retired in (["--pipeline", "inc"], ["--capability", "inc.reduce@2"], ["--fn", "reduce"]):
        retired_res = runner.invoke(cli, ["provider", "publish", str(file), *retired])
        assert retired_res.exit_code == 2 and "No such option" in retired_res.output
    as_json = runner.invoke(cli, ["provider", "publish", str(file), "--json"])
    assert as_json.exit_code == 0, as_json.output
    document = json.loads(as_json.output)
    assert document["package"]["version"] == "0.0.0.dev7"
    assert document["install"]["moved"][0]["identity"] == "Line:inc"

    seen.clear()
    yes_json = runner.invoke(cli, ["provider", "publish", str(file), "--yes", "--json"])
    assert yes_json.exit_code == 0, yes_json.output
    assert seen["dry_run"] is False
    assert json.loads(yes_json.output)["package"]["version"] == "0.0.0.dev7"

    dry_yes_json = runner.invoke(
        cli, ["provider", "publish", str(file), "--dry-run", "--yes", "--json"]
    )
    assert dry_yes_json.exit_code == 2
    assert "drop --dry-run" in dry_yes_json.output

    bad_prefix = runner.invoke(
        cli, ["provider", "move", "pkg", "--to", "newest", "--only", "Procedure:inc"]
    )
    assert bad_prefix.exit_code == 2 and "names Lines" in bad_prefix.output

    only_alone = runner.invoke(cli, ["provider", "publish", str(file), "--only", "Line:inc"])
    assert only_alone.exit_code != 0 and "requires --move" in only_alone.output


def test_offline_publish_merges_locked_runtime_and_build_backend_gaps_in_one_refusal(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Review finding #17: post-lock offline refusal merges build-backend gaps into one pass."""

    import zipfile

    from cruxible_core.errors import ConfigError

    provider_file = tmp_path / "local_inc.py"
    provider_file.write_text("x = 1\n", encoding="utf-8")

    runtime_wheel = tmp_path / "cruxible_provider_runtime-0.6.0-py3-none-any.whl"
    with zipfile.ZipFile(runtime_wheel, "w") as archive:
        archive.writestr(
            "cruxible_provider_runtime-0.6.0.dist-info/METADATA",
            "Metadata-Version: 2.1\nName: cruxible-provider-runtime\nVersion: 0.6.0\n",
        )

    lock_text = """
version = 1
requires-python = ">=3.11"

[[package]]
name = "local-inc"
version = "0.0.0.dev1"
source = { virtual = "." }
dependencies = [
    { name = "cruxible-provider-runtime" },
]

[[package]]
name = "cruxible-provider-runtime"
version = "0.6.0"
source = { path = "wheels/cruxible_provider_runtime-0.6.0-py3-none-any.whl" }
dependencies = [
    { name = "pydantic" },
]

[[package]]
name = "pydantic"
version = "2.12.5"
source = { registry = "https://pypi.org/simple" }
"""

    monkeypatch.setattr(publish, "packager_command", lambda **_kw: ("fake-packager",))

    def fake_run_packager(
        _command: Any, arguments: Any, *, file: Path, cwd: Path
    ) -> dict[str, Any]:
        if arguments[0] == "describe":
            return {
                "operations": [
                    {
                        "name": "local.increment",
                        "in": "local.increment.value@1",
                        "out": "local.increment.value@1",
                    }
                ]
            }
        assert arguments[0] == "build"
        out_dir = Path(arguments[arguments.index("--out") + 1])
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "registration.json").write_text(
            json.dumps({"declares": {"contracts": [], "capture_kinds": []}}),
            encoding="utf-8",
        )
        (out_dir / "manifest.json").write_text("{}", encoding="utf-8")
        return {
            "runtime_requirement": "cruxible-provider-runtime>=0.6.0",
            "entry_points": {"local.increment": "local_inc:op"},
        }

    def fake_uv_step(args: tuple[str, ...], *, cwd: Path, what: str) -> None:
        if args[0] == "lock":
            (cwd / "uv.lock").write_text(lock_text, encoding="utf-8")
            return
        raise AssertionError(f"unexpected uv step after post-lock refusal: {args!r}")

    monkeypatch.setattr(publish, "run_packager", fake_run_packager)
    monkeypatch.setattr(publish, "_uv_step", fake_uv_step)
    monkeypatch.setattr(
        publish,
        "install_provider_wheel",
        lambda *a, **kw: pytest.fail("daemon install should not run with missing locked wheels"),
    )
    monkeypatch.setattr(
        publish,
        "instance_pool",
        lambda *_args, **_kwargs: publish._Pool(contracts={("local.increment.value", 1): INC}),
    )

    with pytest.raises(ConfigError) as caught:
        publish.publish_provider_file(
            object(),  # type: ignore[arg-type]
            "inst_offline_merge",
            provider_file,
            runtime_wheel=runtime_wheel,
            offline=True,
        )
    message = str(caught.value)
    assert "pydantic==2.12.5" in message
    assert "hatchling" in message and "[build backend]" in message


def _write_minimal_wheel(
    directory: Path,
    name: str,
    version: str,
    *,
    requires: tuple[str, ...] = (),
) -> Path:
    import zipfile

    dist = name.replace("-", "_")
    path = directory / f"{dist}-{version}-py3-none-any.whl"
    dist_info = f"{dist}-{version}.dist-info"
    meta_lines = ["Metadata-Version: 2.1", f"Name: {name}", f"Version: {version}"]
    meta_lines.extend(f"Requires-Dist: {req}" for req in requires)
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(f"{dist}/__init__.py", "")
        archive.writestr(f"{dist_info}/METADATA", "\n".join(meta_lines) + "\n")
        archive.writestr(f"{dist_info}/WHEEL", "Wheel-Version: 1.0\nTag: py3-none-any\n")
    return path


def _setup_offline_publish_stubs(
    monkeypatch: pytest.MonkeyPatch,
    *,
    lock_text: str,
) -> None:
    monkeypatch.setattr(publish, "packager_command", lambda **_kw: ("fake-packager",))

    def fake_run_packager(
        _command: Any, arguments: Any, *, file: Path, cwd: Path
    ) -> dict[str, Any]:
        if arguments[0] == "describe":
            return {
                "operations": [
                    {
                        "name": "local.increment",
                        "in": "local.increment.value@1",
                        "out": "local.increment.value@1",
                    }
                ]
            }
        assert arguments[0] == "build"
        out_dir = Path(arguments[arguments.index("--out") + 1])
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "registration.json").write_text(
            json.dumps({"declares": {"contracts": [], "capture_kinds": []}}),
            encoding="utf-8",
        )
        (out_dir / "manifest.json").write_text("{}", encoding="utf-8")
        return {
            "runtime_requirement": "cruxible-provider-runtime>=0.6.0",
            "entry_points": {"local.increment": "local_inc:op"},
        }

    def fake_uv_step(args: tuple[str, ...], *, cwd: Path, what: str) -> None:
        if args[0] == "lock":
            (cwd / "uv.lock").write_text(lock_text, encoding="utf-8")
            return
        raise AssertionError(f"unexpected uv step after post-lock refusal: {args!r}")

    monkeypatch.setattr(publish, "run_packager", fake_run_packager)
    monkeypatch.setattr(publish, "_uv_step", fake_uv_step)
    monkeypatch.setattr(
        publish,
        "install_provider_wheel",
        lambda *a, **kw: pytest.fail("daemon install should not run with missing locked wheels"),
    )
    monkeypatch.setattr(
        publish,
        "instance_pool",
        lambda *_args, **_kwargs: publish._Pool(contracts={("local.increment.value", 1): INC}),
    )


def test_offline_publish_preserves_differing_runtime_and_build_backend_versions(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Residual #17: differing runtime and build-backend versions of one package both report."""

    provider_file = tmp_path / "local_inc.py"
    provider_file.write_text("x = 1\n", encoding="utf-8")
    runtime_wheel = _write_minimal_wheel(
        tmp_path,
        "cruxible-provider-runtime",
        "0.6.0",
        requires=("pkg==1.0",),
    )
    hatchling_version = publish.BUILD_BACKEND.split("==", 1)[1]
    hatchling_wheel = _write_minimal_wheel(
        tmp_path,
        "hatchling",
        hatchling_version,
        requires=("pkg==2.0",),
    )
    lock_text = """
version = 1
requires-python = ">=3.11"

[[package]]
name = "local-inc"
version = "0.0.0.dev1"
source = { virtual = "." }
dependencies = [{ name = "cruxible-provider-runtime" }]

[[package]]
name = "cruxible-provider-runtime"
version = "0.6.0"
source = { path = "wheels/cruxible_provider_runtime-0.6.0-py3-none-any.whl" }
dependencies = [{ name = "pkg" }]

[[package]]
name = "pkg"
version = "1.0"
source = { registry = "https://pypi.org/simple" }
wheels = [{ url = "https://files.pythonhosted.org/packages/pkg-1.0-py3-none-any.whl" }]
"""
    _setup_offline_publish_stubs(monkeypatch, lock_text=lock_text)

    with pytest.raises(ConfigError) as caught:
        publish.publish_provider_file(
            object(),  # type: ignore[arg-type]
            "inst_diff_versions",
            provider_file,
            runtime_wheel=runtime_wheel,
            dependency_wheels=(hatchling_wheel,),
            offline=True,
        )
    message = str(caught.value)
    assert "pkg==1.0 (expected wheel pkg-1.0-py3-none-any.whl)" in message
    assert "pkg==2.0 [build backend]" in message
    assert "missing 2 required local wheel(s)" in message

    # Pre-lock knowable diagnostic merger also preserves differing specs for the same package.
    knowable = publish._knowable_offline_missing_distributions(
        runtime_requirements=("cruxible-provider-runtime>=0.6.0",),
        local_by_name={
            "cruxible-provider-runtime": runtime_wheel,
            "hatchling": hatchling_wheel,
        },
        include_build_backend=True,
        host_tags={"py3-none-any"},
    )
    assert knowable == ("pkg==1.0", "pkg==2.0 [build backend]")


def test_offline_publish_deduplicates_exact_runtime_and_build_backend_matches(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Exact identical (canonical_name, version_or_spec) requirements are not duplicated noisily."""

    provider_file = tmp_path / "local_inc.py"
    provider_file.write_text("x = 1\n", encoding="utf-8")
    runtime_wheel = _write_minimal_wheel(
        tmp_path,
        "cruxible-provider-runtime",
        "0.6.0",
        requires=("pkg==1.0",),
    )
    hatchling_version = publish.BUILD_BACKEND.split("==", 1)[1]
    hatchling_wheel = _write_minimal_wheel(
        tmp_path,
        "hatchling",
        hatchling_version,
        requires=("Pkg == 1.0", "build-only==3.0"),
    )
    lock_text = """
version = 1
requires-python = ">=3.11"

[[package]]
name = "local-inc"
version = "0.0.0.dev1"
source = { virtual = "." }
dependencies = [{ name = "cruxible-provider-runtime" }]

[[package]]
name = "cruxible-provider-runtime"
version = "0.6.0"
source = { path = "wheels/cruxible_provider_runtime-0.6.0-py3-none-any.whl" }
dependencies = [{ name = "pkg" }]

[[package]]
name = "pkg"
version = "1.0"
source = { registry = "https://pypi.org/simple" }
wheels = [{ url = "https://files.pythonhosted.org/packages/pkg-1.0-py3-none-any.whl" }]
"""
    _setup_offline_publish_stubs(monkeypatch, lock_text=lock_text)

    with pytest.raises(ConfigError) as caught:
        publish.publish_provider_file(
            object(),  # type: ignore[arg-type]
            "inst_same_version",
            provider_file,
            runtime_wheel=runtime_wheel,
            dependency_wheels=(hatchling_wheel,),
            offline=True,
        )
    message = str(caught.value)
    assert "pkg==1.0 (expected wheel pkg-1.0-py3-none-any.whl)" in message
    assert "pkg==1.0 [build backend]" not in message
    assert "build-only==3.0 [build backend]" in message
    assert "missing 2 required local wheel(s)" in message

    knowable = publish._knowable_offline_missing_distributions(
        runtime_requirements=("cruxible-provider-runtime>=0.6.0",),
        local_by_name={
            "cruxible-provider-runtime": runtime_wheel,
            "hatchling": hatchling_wheel,
        },
        include_build_backend=True,
        host_tags={"py3-none-any"},
    )
    assert knowable == ("build-only==3.0 [build backend]", "pkg==1.0")


def test_scoped_local_wheels_preserve_distinct_runtime_and_build_versions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Residual #18: --dependency and --build-dependency isolate distinct wheel versions."""

    from packaging.requirements import Requirement

    rt = _write_minimal_wheel(
        tmp_path,
        "cruxible-provider-runtime",
        "0.6.0",
        requires=("pkg==1.0",),
    )
    hatchling_version = Requirement(publish.BUILD_BACKEND).specifier
    hatchling_ver = str(hatchling_version).lstrip("=<>!~") or "1.27.0"
    hatchling = _write_minimal_wheel(
        tmp_path,
        "hatchling",
        hatchling_ver,
        requires=("pkg==2.0",),
    )
    pkg_rt = _write_minimal_wheel(tmp_path, "pkg", "1.0")
    pkg_build = _write_minimal_wheel(tmp_path, "pkg", "2.0")

    effective, runtime_map, build_map = publish._collect_scoped_local_wheels(
        distribution="local-inc",
        runtime_wheel=rt,
        dependency_wheels=(pkg_rt,),
        build_dependency_wheels=(hatchling, pkg_build),
    )
    assert effective == rt.resolve()
    assert runtime_map["pkg"] == pkg_rt.resolve()
    assert build_map["pkg"] == pkg_build.resolve()
    assert build_map["hatchling"] == hatchling.resolve()

    # Offline knowable diagnostics see both scopes satisfied with zero missing wheels.
    assert (
        publish._knowable_offline_missing_distributions(
            runtime_requirements=("cruxible-provider-runtime>=0.6.0",),
            local_by_name=runtime_map,
            build_local_by_name=build_map,
            include_build_backend=True,
            host_tags={"py3-none-any"},
        )
        == ()
    )

    # Conflicting wheels inside --build-dependency still refuse clearly.
    pkg_build_alt = _write_minimal_wheel(tmp_path, "pkg", "2.1")
    with pytest.raises(ConfigError, match="conflicting build-backend local wheels"):
        publish._collect_scoped_local_wheels(
            distribution="local-inc",
            runtime_wheel=rt,
            dependency_wheels=(pkg_rt,),
            build_dependency_wheels=(pkg_build, pkg_build_alt),
        )

    # End-to-end publish_provider_file keeps wheels/ (runtime) and build-wheels/ (build) separate.
    provider_file = tmp_path / "local_inc.py"
    provider_file.write_text("# stub provider\n", encoding="utf-8")
    lock_text = """
version = 1
requires-python = ">=3.11"

[[package]]
name = "local-inc"
version = "0.0.0.dev1"
source = { virtual = "." }
dependencies = [{ name = "cruxible-provider-runtime" }]

[[package]]
name = "cruxible-provider-runtime"
version = "0.6.0"
source = { path = "wheels/cruxible_provider_runtime-0.6.0-py3-none-any.whl" }
dependencies = [{ name = "pkg" }]

[[package]]
name = "pkg"
version = "1.0"
source = { path = "wheels/pkg-1.0-py3-none-any.whl" }
"""
    _setup_offline_publish_stubs(monkeypatch, lock_text=lock_text)
    seen_build_args: list[tuple[str, ...]] = []
    seen_build_wheels: list[str] = []
    seen_runtime_wheels: list[str] = []
    transferred_names: list[str] = []

    def _fake_uv_step(arguments: tuple[str, ...], *, cwd: Path, what: str) -> None:
        if arguments and arguments[0] == "lock":
            seen_runtime_wheels[:] = sorted(p.name for p in (cwd / "wheels").iterdir())
            (cwd / "uv.lock").write_text(lock_text.strip() + "\n", encoding="utf-8")
            return
        if arguments and arguments[0] == "build":
            seen_build_args.append(arguments)
            fl_idx = arguments.index("--find-links")
            find_dir = Path(arguments[fl_idx + 1])
            seen_build_wheels[:] = sorted(p.name for p in find_dir.iterdir())
            out_dir = Path(arguments[arguments.index("--out-dir") + 1])
            out_dir.mkdir(parents=True, exist_ok=True)
            (out_dir / "local_inc-0.0.0.dev1-py3-none-any.whl").write_bytes(b"built")
            return
        raise AssertionError(f"Unexpected uv step: {arguments}")

    def _fake_install(*_args: object, **kwargs: object) -> object:
        dep_wheels = kwargs.get("dependency_wheels")
        assert isinstance(dep_wheels, tuple)
        transferred_names[:] = sorted(Path(p).name for p in dep_wheels)
        return object()

    monkeypatch.setattr(publish, "_uv_step", _fake_uv_step)
    monkeypatch.setattr(publish, "install_provider_wheel", _fake_install)

    publish.publish_provider_file(
        object(),  # type: ignore[arg-type]
        "inst_dual_scope",
        provider_file,
        runtime_wheel=rt,
        dependency_wheels=(pkg_rt,),
        build_dependency_wheels=(hatchling, pkg_build),
        offline=True,
    )
    assert seen_runtime_wheels == [rt.name, pkg_rt.name]
    assert pkg_build.name not in seen_runtime_wheels
    assert pkg_build.name in seen_build_wheels
    assert hatchling.name in seen_build_wheels
    assert pkg_rt.name not in seen_build_wheels
    assert transferred_names == [rt.name, pkg_rt.name]
    assert len(seen_build_args) == 1
    assert "--offline" in seen_build_args[0]
    assert "--find-links" in seen_build_args[0]
    assert "--no-index" in seen_build_args[0]

    publish.publish_provider_file(
        object(),  # type: ignore[arg-type]
        "inst_dual_scope",
        provider_file,
        runtime_wheel=rt,
        dependency_wheels=(pkg_rt,),
        build_dependency_wheels=(hatchling, pkg_build),
        offline=False,
    )
    assert len(seen_build_args) == 2
    assert "--offline" not in seen_build_args[1]
    assert "--find-links" in seen_build_args[1]
    assert "--no-index" not in seen_build_args[1]


def test_provision_wheelhouse_fetch_retries_transient_tls_errors(tmp_path: Path) -> None:
    import httpx
    from scripts.provision_provider_wheelhouse import _fetch_artifact

    calls = 0
    sleeps: list[float] = []

    class _FlakyFetcher:
        def fetch(self, _dist: object) -> bytes:
            nonlocal calls
            calls += 1
            if calls < 3:
                raise httpx.ConnectError(
                    "[SSL: UNEXPECTED_EOF_WHILE_READING] EOF occurred in violation of protocol"
                )
            return b"wheel-bytes"

    target = tmp_path / "pkg-1.0.0-py3-none-any.whl"
    _fetch_artifact(_FlakyFetcher(), object(), target, sleep=sleeps.append)
    assert target.read_bytes() == b"wheel-bytes"
    assert calls == 3
    assert sleeps == [0.5, 1.0]

    # Non-transient errors (e.g. digest mismatch) fail immediately without sleeping.
    non_transient_sleeps: list[float] = []

    class _BadDigestFetcher:
        def fetch(self, _dist: object) -> bytes:
            raise ValueError("digest mismatch")

    with pytest.raises(ValueError, match="digest mismatch"):
        _fetch_artifact(
            _BadDigestFetcher(),
            object(),
            tmp_path / "other.whl",
            sleep=non_transient_sleeps.append,
        )
    assert non_transient_sleeps == []
