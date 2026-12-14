"""Clean installed-wheel acceptance test for ``cruxible provider publish``.

Builds both ``cruxible-client`` and ``cruxible`` from sdist via ``uv build``
from a copied project tree, installs both wheels into a throwaway venv outside
the repository checkout, starts a scratch local daemon from that installed
wheel, and exercises ``cruxible provider publish`` offline against:

1. Already-accepted CaptureContracts whose ``LayoutRecordSet.row`` is stored as
   a structured ``ContractRef`` dict (zero ``--declares``), verifying transitive
   discovery of both the row Contract and its nested detail Contract;
2. Partial ``--declares`` supplying unaccepted CaptureKinds using BOTH
   structured dict and string ``row`` references while omitting their
   already-accepted row Contracts and nested detail Contracts;
3. Offline publish missing multiple locked wheels, verifying one refusal lists
   all knowable missing distributions instead of failing one wheel per retry.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest
from scripts.provision_provider_wheelhouse import (
    WHEELHOUSE_ENV,
    ProvisionedWheelhouse,
    load_provisioned_wheelhouse,
    provision_wheelhouse,
)

from tests.support.provider_checkout import provider_checkout_path
from tests.support.short_temporary_root import short_temporary_directory

REPO_ROOT = Path(__file__).resolve().parents[2]

pytestmark = pytest.mark.wheel

_IGNORE = shutil.ignore_patterns("__pycache__", "*.pyc", "console_dist", ".mypy_cache")

_SEED_CONTRACTS_SCRIPT = r"""
import json
import sys
from pathlib import Path

import cruxible_client
import cruxible_core
from cruxible_client import Cruxible
from cruxible_client.contracts._capture_decodings import (
    CaptureDecoding,
    CaptureDecodingLimits,
)
from cruxible_client.contracts.authoring.inputs import (
    CapabilityInput,
    CaptureContractInput,
    ContractInput,
)
from cruxible_client.contracts.capture_contract_inputs import CaptureContractInputRecord
from cruxible_client.contracts.procedures.extract import (
    CaptureLayout,
    ExtractField,
    LayoutRecordSet,
)

venv_prefix = Path(sys.prefix).resolve()
client_file = Path(cruxible_client.__file__).resolve()
core_file = Path(cruxible_core.__file__).resolve()
assert client_file.is_relative_to(venv_prefix), client_file
assert core_file.is_relative_to(venv_prefix), core_file

with Cruxible.connect() as cx:
    with cx.tx(because="Seed row and nested detail Contracts for wheel publish test.") as rows_tx:
        rows_tx.add_definitions(
            ContractInput(
                kind="contract",
                name="demo.feed.detail",
                version=1,
                fields={"code": "string{min_len: 1, max_len: 32}"},
                description="Nested detail pinned by demo.feed.row.",
            ),
            ContractInput(
                kind="contract",
                name="demo.feed.row",
                version=1,
                fields={
                    "item_id": "string{min_len: 1, max_len: 64}",
                    "detail": "demo.feed.detail@1",
                },
                description="Row Contract for demo.feed.json.",
            ),
            ContractInput(
                kind="contract",
                name="demo.partial_struct.detail",
                version=1,
                fields={"code": "string{min_len: 1, max_len: 32}"},
                description="Nested detail pinned by demo.partial_struct.row.",
            ),
            ContractInput(
                kind="contract",
                name="demo.partial_struct.row",
                version=1,
                fields={
                    "item_id": "string{min_len: 1, max_len: 64}",
                    "detail": "demo.partial_struct.detail@1",
                },
                description="Row Contract referenced via structured dict in partial --declares.",
            ),
            ContractInput(
                kind="contract",
                name="demo.partial_str.detail",
                version=1,
                fields={"note": "string{min_len: 1, max_len: 64}"},
                description="Nested detail pinned by demo.partial_str.row.",
            ),
            ContractInput(
                kind="contract",
                name="demo.partial_str.row",
                version=1,
                fields={
                    "item_id": "string{min_len: 1, max_len: 64}",
                    "detail": "demo.partial_str.detail@1",
                },
                description="Row Contract referenced via string spelling in partial --declares.",
            ),
        )
    assert rows_tx.receipt is not None and rows_tx.receipt.status == "accepted", rows_tx.receipt
    cx.refresh()

    with cx.tx(because="Accept CaptureContract with structured row Contract.") as acc_tx:
        acc_tx.add_definitions(
            CaptureContractInput(
                kind="capture_contract",
                capture_contract=CaptureContractInputRecord(
                    name="demo.feed.json",
                    shape="foreign_span",
                    decoding=CaptureDecoding(
                        format="json",
                        limits=CaptureDecodingLimits(decoded_bytes=65536, depth=16, records=100),
                    ),
                    layout=CaptureLayout(
                        records={
                            "rows": LayoutRecordSet(
                                at="/rows/*",
                                row="demo.feed.row@1",
                                fields={
                                    "item_id": ExtractField(at="/item_id"),
                                    "detail": ExtractField(
                                        at="/detail", type="demo.feed.detail@1"
                                    ),
                                },
                            )
                        }
                    ),
                ),
            ),
            ContractInput(
                kind="contract",
                name="demo.feed.in",
                version=1,
                fields={"doc": "capture<demo.feed.json>"},
                description="Input referencing accepted CaptureKind demo.feed.json.",
            ),
            ContractInput(
                kind="contract",
                name="demo.feed.out",
                version=1,
                fields={"count": "int{min: 0}"},
                description="Output count.",
            ),
            CapabilityInput(
                kind="capability",
                name="demo.feed.consume",
                version=1,
                description="Consume accepted demo.feed.json captures.",
                effect="pure",
                in_="demo.feed.in@1",
                out="demo.feed.out@1",
            ),
        )
    assert acc_tx.receipt is not None and acc_tx.receipt.status == "accepted", acc_tx.receipt

    print(
        json.dumps(
            {
                "client_file": str(client_file),
                "core_file": str(core_file),
            }
        )
    )
"""

_ACCEPTED_PROVIDER_SOURCE = '''"""Consume an accepted structured-row CaptureKind."""

from cruxible_provider_runtime import derive


@derive(
    "demo.feed.consume",
    serves="demo.feed.consume",
    input_contract="demo.feed.in@1",
    output_contract="demo.feed.out@1",
)
def consume(doc) -> dict:
    """Count rows in doc."""
    return {"count": 0}
'''

_PARTIAL_PROVIDER_SOURCE = '''"""Consume CaptureKinds declared via partial --declares."""

from cruxible_provider_runtime import derive


@derive(
    "demo.partial.consume",
    serves="demo.partial.consume",
    input_contract="demo.partial.in@1",
    output_contract="demo.partial.out@1",
)
def consume_partial(structured_doc, string_doc) -> dict:
    """Acknowledge both partial --declares feeds."""
    return {"ok": True}
'''


@dataclass(frozen=True)
class InstalledWheelEnv:
    venv: Path
    outside_cwd: Path

    @property
    def bin_dir(self) -> Path:
        return self.venv / ("Scripts" if sys.platform == "win32" else "bin")

    @property
    def cruxible_bin(self) -> Path:
        candidate = self.bin_dir / "cruxible"
        if sys.platform == "win32" and not candidate.exists():
            candidate = self.bin_dir / "cruxible.exe"
        return candidate


def _clean_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("CRUXIBLE_") and key != "PYTHONPATH"
    }
    if extra:
        env.update(extra)
    return env


def _run(
    args: list[str],
    *,
    cwd: Path,
    env: dict[str, str] | None = None,
    timeout: int = 180,
) -> subprocess.CompletedProcess[str]:
    completed = subprocess.run(
        args,
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    if completed.returncode != 0:
        raise AssertionError(
            f"command failed ({completed.returncode}): {' '.join(args)}\n"
            f"stdout:\n{completed.stdout}\nstderr:\n{completed.stderr}"
        )
    return completed


@pytest.fixture(scope="module")
def installed_wheel_env(tmp_path_factory: pytest.TempPathFactory) -> InstalledWheelEnv:
    uv = shutil.which("uv")
    if uv is None:
        if os.environ.get("CRUXIBLE_RUN_WHEEL_TESTS") == "1":
            raise AssertionError("uv is required when CRUXIBLE_RUN_WHEEL_TESTS=1")
        pytest.skip("uv is not available; cannot build the wheel")

    work = tmp_path_factory.mktemp("wheel-provider-publish-gate")
    project = work / "project"
    project.mkdir()
    for name in (
        "pyproject.toml",
        "hatch_build.py",
        "README.md",
        "LICENSE",
        "NOTICE",
        ".gitignore",
    ):
        shutil.copy2(REPO_ROOT / name, project / name)
    shutil.copytree(REPO_ROOT / "src", project / "src", ignore=_IGNORE)
    shutil.copytree(REPO_ROOT / "skills", project / "skills", ignore=_IGNORE)
    shutil.copytree(REPO_ROOT / "docs", project / "docs", ignore=_IGNORE)
    shutil.copytree(
        REPO_ROOT / "packages" / "cruxible-client",
        project / "packages" / "cruxible-client",
        ignore=_IGNORE,
    )

    out = work / "dist"
    out.mkdir()
    _run([uv, "build", "--package", "cruxible-client", "--out-dir", str(out)], cwd=project)
    _run([uv, "build", "--package", "cruxible", "--out-dir", str(out)], cwd=project)
    [wheel] = list(out.glob("cruxible-*.whl"))

    venv = work / "venv"
    _run([uv, "venv", "--python", sys.executable, str(venv)], cwd=work)

    bin_dir = venv / ("Scripts" if sys.platform == "win32" else "bin")
    install = subprocess.run(
        [
            uv,
            "pip",
            "install",
            "--python",
            str(bin_dir / "python"),
            "--find-links",
            str(out),
            f"cruxible @ {wheel}",
        ],
        cwd=work,
        capture_output=True,
        text=True,
        check=False,
    )
    if install.returncode != 0:
        detail = (
            "could not install built wheels into throwaway venv\n"
            f"stdout:\n{install.stdout}\nstderr:\n{install.stderr}"
        )
        if os.environ.get("CRUXIBLE_RUN_WHEEL_TESTS") == "1":
            raise AssertionError(detail)
        pytest.skip(detail)

    outside_cwd = work / "outside"
    outside_cwd.mkdir()
    return InstalledWheelEnv(venv=venv, outside_cwd=outside_cwd)


@pytest.fixture(scope="module")
def wheel_offline_wheelhouse(
    tmp_path_factory: pytest.TempPathFactory,
) -> ProvisionedWheelhouse:
    env_root = os.environ.get(WHEELHOUSE_ENV)
    if env_root:
        loaded = load_provisioned_wheelhouse(Path(env_root))
        if loaded is not None:
            return loaded
    directory = tmp_path_factory.mktemp("wheel-publish-wheelhouse")
    return provision_wheelhouse(
        directory,
        providers_checkout=provider_checkout_path(),
        repo_root=REPO_ROOT,
    )


def test_installed_wheel_provider_publish_structured_rows_and_partial_declares(
    installed_wheel_env: InstalledWheelEnv,
    wheel_offline_wheelhouse: ProvisionedWheelhouse,
) -> None:
    """Installed wheel publishes structured row Contracts (zero and partial --declares) offline."""

    scratch = short_temporary_directory("cxp")
    state = scratch / "s"
    workspace = scratch / "w"
    keys = scratch / "k"
    cold_uv_cache = scratch / "uvc"
    workspace.mkdir()
    cold_uv_cache.mkdir()

    sock = state / "run" / "daemon.sock"
    base_env = _clean_env(
        {
            "HOME": str(scratch),
            "XDG_CONFIG_HOME": str(scratch / "cfg"),
            "XDG_STATE_HOME": str(scratch / "xdg"),
            "CRUXIBLE_STATE_ROOT": str(state),
            "TMPDIR": str(scratch),
        }
    )
    offline_env = {
        **base_env,
        "UV_CACHE_DIR": str(cold_uv_cache),
        "UV_NO_CONFIG": "1",
        "HTTP_PROXY": "http://127.0.0.1:1",
        "HTTPS_PROXY": "http://127.0.0.1:1",
        "ALL_PROXY": "http://127.0.0.1:1",
        "NO_PROXY": "cruxible,localhost,127.0.0.1",
    }
    cli_bin = str(installed_wheel_env.cruxible_bin)
    venv_root = installed_wheel_env.venv.resolve()
    repo_root = REPO_ROOT.resolve()

    dep_flags: list[str] = []
    for path in (*wheel_offline_wheelhouse.runtime_deps, *wheel_offline_wheelhouse.build_deps):
        dep_flags.extend(["--dependency", str(path)])

    try:
        init_res = _run(
            [cli_bin, "init", "--principal-id", "owner", "--key-dir", str(keys), "--json"],
            cwd=workspace,
            env=base_env,
        )
        init_payload = json.loads(init_res.stdout)
        assert init_payload["instance_id"].startswith("inst_")
        assert sock.exists()

        seed_script = workspace / "seed_contracts.py"
        seed_script.write_text(_SEED_CONTRACTS_SCRIPT, encoding="utf-8")
        seeded = _run([cli_bin, "python", str(seed_script)], cwd=workspace, env=base_env)
        seed_outcome = json.loads(seeded.stdout.strip().splitlines()[-1])
        client_file = Path(seed_outcome["client_file"]).resolve()
        core_file = Path(seed_outcome["core_file"]).resolve()
        assert client_file.is_relative_to(venv_root)
        assert core_file.is_relative_to(venv_root)
        assert not client_file.is_relative_to(repo_root)
        assert not core_file.is_relative_to(repo_root)

        proof_res = _run(
            [cli_bin, "get", "CaptureContract:demo.feed.json", "--detail", "proof", "--json"],
            cwd=workspace,
            env=base_env,
        )
        proof_payload = json.loads(proof_res.stdout)
        accepted_row = proof_payload["proof"]["envelope"]["layout"]["records"]["rows"]["row"]
        assert accepted_row == {"name": "demo.feed.row", "version": 1}

        # 1. Zero --declares against already-accepted structured row Contract (offline).
        accepted_provider = workspace / "consume_accepted.py"
        accepted_provider.write_text(_ACCEPTED_PROVIDER_SOURCE, encoding="utf-8")
        published_accepted = _run(
            [
                cli_bin,
                "provider",
                "publish",
                str(accepted_provider),
                "--offline",
                "--runtime-wheel",
                str(wheel_offline_wheelhouse.runtime_wheel),
                *dep_flags,
                "--json",
            ],
            cwd=workspace,
            env=offline_env,
        )
        accepted_payload = json.loads(published_accepted.stdout)
        assert accepted_payload["install"]["status"] == "ready", accepted_payload
        assert accepted_payload["install"]["registered"] is True
        assert set(accepted_payload["package"]["carries"]) == {
            "demo.feed.in@1",
            "demo.feed.out@1",
            "demo.feed.row@1",
            "demo.feed.detail@1",
            "demo.feed.json",
        }

        # 2. Partial --declares with BOTH structured dict and string row refs (offline).
        partial_declares = workspace / "partial_declares.json"
        partial_declares.write_text(
            json.dumps(
                {
                    "contracts": [
                        {
                            "artifact_format": "cruxible-contract-v1",
                            "name": "demo.partial.in",
                            "version": 1,
                            "fields": {
                                "structured_doc": {
                                    "type": {
                                        "kind": "capture",
                                        "capture_kind": "demo.partial.struct.json",
                                    }
                                },
                                "string_doc": {
                                    "type": {
                                        "kind": "capture",
                                        "capture_kind": "demo.partial.str.json",
                                    }
                                },
                            },
                        },
                        {
                            "artifact_format": "cruxible-contract-v1",
                            "name": "demo.partial.out",
                            "version": 1,
                            "fields": {"ok": {"type": {"kind": "bool"}}},
                        },
                    ],
                    "capture_kinds": [
                        {
                            "name": "demo.partial.struct.json",
                            "decoding": {
                                "format": "json",
                                "limits": {
                                    "decoded_bytes": 65536,
                                    "depth": 16,
                                    "records": 100,
                                },
                            },
                            "layout": {
                                "records": {
                                    "rows": {
                                        "at": "/rows/*",
                                        "row": {
                                            "name": "demo.partial_struct.row",
                                            "version": 1,
                                        },
                                        "fields": {
                                            "item_id": {"at": "/item_id"},
                                            "detail": {
                                                "at": "/detail",
                                                "type": "demo.partial_struct.detail@1",
                                            },
                                        },
                                    }
                                }
                            },
                        },
                        {
                            "name": "demo.partial.str.json",
                            "decoding": {
                                "format": "json",
                                "limits": {
                                    "decoded_bytes": 65536,
                                    "depth": 16,
                                    "records": 100,
                                },
                            },
                            "layout": {
                                "records": {
                                    "rows": {
                                        "at": "/rows/*",
                                        "row": "demo.partial_str.row@1",
                                        "fields": {
                                            "item_id": {"at": "/item_id"},
                                            "detail": {
                                                "at": "/detail",
                                                "type": "demo.partial_str.detail@1",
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
        partial_provider = workspace / "consume_partial.py"
        partial_provider.write_text(_PARTIAL_PROVIDER_SOURCE, encoding="utf-8")
        published_partial = _run(
            [
                cli_bin,
                "provider",
                "publish",
                str(partial_provider),
                "--declares",
                str(partial_declares),
                "--offline",
                "--runtime-wheel",
                str(wheel_offline_wheelhouse.runtime_wheel),
                *dep_flags,
                "--json",
            ],
            cwd=workspace,
            env=offline_env,
        )
        partial_payload = json.loads(published_partial.stdout)
        assert partial_payload["install"]["status"] == "ready", partial_payload
        assert partial_payload["install"]["registered"] is True
        assert set(partial_payload["package"]["carries"]) == {
            "demo.partial.in@1",
            "demo.partial.out@1",
            "demo.partial_struct.row@1",
            "demo.partial_struct.detail@1",
            "demo.partial_str.row@1",
            "demo.partial_str.detail@1",
            "demo.partial.struct.json",
            "demo.partial.str.json",
        }

        # 3. Offline publish missing multiple wheels from a cold cache fails in ONE refusal
        # naming all knowable missing distributions.
        cold_missing_cache = scratch / "uvc-missing"
        cold_missing_cache.mkdir()
        missing_run = subprocess.run(
            [
                cli_bin,
                "provider",
                "publish",
                str(accepted_provider),
                "--offline",
                "--runtime-wheel",
                str(wheel_offline_wheelhouse.runtime_wheel),
            ],
            cwd=workspace,
            env={**offline_env, "UV_CACHE_DIR": str(cold_missing_cache)},
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        assert missing_run.returncode != 0
        missing_output = missing_run.stdout + missing_run.stderr
        for expected_pkg in (
            "annotated-types",
            "packaging",
            "pydantic",
            "pydantic-core",
            "pyyaml",
            "typing-extensions",
            "typing-inspection",
            "hatchling",
        ):
            assert expected_pkg in missing_output, (expected_pkg, missing_output)
    finally:
        if sock.exists():
            subprocess.run(
                [
                    cli_bin,
                    "server",
                    "stop",
                    "--state-root",
                    str(state),
                    "--timeout",
                    "15",
                    "--json",
                ],
                cwd=workspace,
                env={**base_env, "CRUXIBLE_SERVER_SOCKET": str(sock)},
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
        shutil.rmtree(scratch, ignore_errors=True)
