"""Clean installed-wheel acceptance test for bundled docs, skills, and 0.7.0 SDK surface.

Builds both ``cruxible-client`` and ``cruxible`` from sdist via ``uv build``
from a copied project tree containing a sentinel ``docs/dev/secret.md`` and
``docs/assets/``, installs both wheels into a throwaway venv, and runs all
checks from a fresh temporary working directory outside the repository checkout:

1. Verifies the sdist and wheel carry exactly the 24 tracked user Markdown docs
   plus ``packages/cruxible-client/README.md`` (as ``python-sdk.md`` in the
   wheel) and zero ``docs/dev/`` or ``docs/assets/`` files.
2. Verifies ``cruxible docs`` is not registered, and that ``cruxible skills
   install --json`` exposes the installed ``docs_dir`` and ``sdk_doc`` paths
   completely offline with no daemon and no initialized workspace.
3. Runs ``cruxible skills install --dir <tmp>`` from the installed wheel.
4. Imports the 0.7.0 Python automation SDK surface from the installed wheel,
   verifies ``cruxible orient`` prints the venv ``Docs:`` and ``SDK doc:``
   paths, and exercises ``cx.tx(...)`` with Contract/Capability definitions plus
   atomic ``tx.put(...)`` and ``tx.note(..., about=...)`` through ``cruxible
   python`` against a scratch local daemon started from the installed wheel.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tarfile
import zipfile
from dataclasses import dataclass
from pathlib import Path

import pytest

from cruxible_core.agent_skills import CORE_SKILL_NAMES
from cruxible_core.bundled_docs import BUNDLED_DOC_NAMES, USER_DOC_NAMES
from tests.support.short_temporary_root import short_temporary_directory

REPO_ROOT = Path(__file__).resolve().parents[2]

pytestmark = pytest.mark.wheel

_IGNORE = shutil.ignore_patterns("__pycache__", "*.pyc", "console_dist", ".mypy_cache")

_SDK_SMOKE_SCRIPT = r"""
from pathlib import Path
from typing import Annotated, Literal
import json
import sys

import cruxible_client
import cruxible_core
from cruxible_client import Cruxible, Field, Subject, cite
from cruxible_client.authoring.procedures import Sequence as ProcedureSequence
from cruxible_client.contracts.authoring.inputs import (
    CapabilityInput,
    ContractInput,
    LineInput,
    ProcedureMandateInput,
    TriggerInput,
)
from cruxible_client.contracts.capture_contract_inputs import CaptureContractInputRecord
from cruxible_client.contracts.procedures.extract import (
    CaptureLayout,
    ExtractField,
    LayoutRecordSet,
)
from cruxible_client.contracts.refs import item_ref

venv_prefix = Path(sys.prefix).resolve()
client_file = Path(cruxible_client.__file__).resolve()
core_file = Path(cruxible_core.__file__).resolve()
assert client_file.is_relative_to(venv_prefix), client_file
assert core_file.is_relative_to(venv_prefix), core_file
for symbol in (
    CapabilityInput,
    CaptureContractInputRecord,
    CaptureLayout,
    ContractInput,
    Cruxible,
    ExtractField,
    LayoutRecordSet,
    LineInput,
    ProcedureMandateInput,
    ProcedureSequence,
    Subject,
    TriggerInput,
    cite,
    item_ref,
):
    assert symbol is not None


class WheelDemoItem(Subject):
    '''Wheel smoke item.'''

    kind = "demo.item"
    slug: Annotated[
        str, Field(key=True, min_len=1, max_len=64, description="Stable item identifier.")
    ]
    status: Annotated[Literal["open", "closed"], Field(description="Current item status.")]


with Cruxible.connect() as cx:
    with cx.tx(because="Seed wheel acceptance vocabulary and pure capability.") as def_tx:
        def_tx.schema(WheelDemoItem)
        def_tx.add_definitions(
            ContractInput(
                kind="contract",
                name="demo.summary-in",
                version=1,
                fields={"limit": "int{min: 1}"},
                description="Input contract for pure derive.",
            ),
            ContractInput(
                kind="contract",
                name="demo.summary-out",
                version=1,
                fields={"count": "int{min: 0}"},
                description="Output contract for pure derive.",
            ),
            CapabilityInput(
                kind="capability",
                name="demo.summarize",
                version=1,
                description="Summarize item records purely.",
                effect="pure",
                in_="demo.summary-in@1",
                out="demo.summary-out@1",
            ),
        )
    assert def_tx.receipt is not None and def_tx.receipt.status == "accepted", def_tx.receipt
    cx.refresh()

    with cx.tx(because="Create item-1 and link its intake note.") as tx:
        draft = tx.put_raw("demo.item", "item-1", status="open")
        tx.note(
            "notes.md",
            heading="Item 1 intake",
            under=("Notes",),
            text="Tracked during installed-wheel verification.",
            about=[draft],
        )
    assert tx.receipt is not None and tx.receipt.status == "accepted", tx.receipt
    cx.refresh()

    backlinks = cx.backlinks(str(draft))
    about_links = [link for link in backlinks.links if link.relation == "about"]
    assert len(about_links) == 1, backlinks
    cap_card = cx.get("Capability:demo.summarize@1")
    contract_card = cx.get("Contract:demo.summary-in@1")
    assert cap_card.value is not None
    assert contract_card.value is not None

    print(
        json.dumps(
            {
                "client_file": str(client_file),
                "core_file": str(core_file),
                "subject": str(draft),
                "note_count": len(about_links),
                "capability_text": str(cap_card),
                "contract_text": str(contract_card),
            }
        )
    )
"""


@dataclass(frozen=True)
class InstalledWheelEnv:
    venv: Path
    sdist: Path
    wheel: Path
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

    @property
    def python_bin(self) -> Path:
        return self.bin_dir / "python"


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
    timeout: int = 120,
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


@dataclass(frozen=True)
class BuiltArtifacts:
    work: Path
    out: Path
    sdist: Path
    wheel: Path


@pytest.fixture(scope="module")
def built_artifacts(tmp_path_factory: pytest.TempPathFactory) -> BuiltArtifacts:
    uv = shutil.which("uv")
    if uv is None:
        if os.environ.get("CRUXIBLE_RUN_WHEEL_TESTS") == "1":
            raise AssertionError("uv is required when CRUXIBLE_RUN_WHEEL_TESTS=1")
        pytest.skip("uv is not available; cannot build the wheel")

    work = tmp_path_factory.mktemp("wheel-docs-gate")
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
    # Plant an untracked docs/dev sentinel to prove exclusion from both sdist and wheel.
    dev_dir = project / "docs" / "dev"
    dev_dir.mkdir(exist_ok=True)
    (dev_dir / "secret.md").write_text("# Private Dev Note\nNever ship this.\n", encoding="utf-8")
    shutil.copytree(
        REPO_ROOT / "packages" / "cruxible-client",
        project / "packages" / "cruxible-client",
        ignore=_IGNORE,
    )

    out = work / "dist"
    out.mkdir()
    # Build both packages through sdist -> wheel (no --wheel shortcut).
    _run([uv, "build", "--package", "cruxible-client", "--out-dir", str(out)], cwd=project)
    _run([uv, "build", "--package", "cruxible", "--out-dir", str(out)], cwd=project)

    [sdist] = list(out.glob("cruxible-*.tar.gz"))
    [wheel] = list(out.glob("cruxible-*.whl"))
    return BuiltArtifacts(work=work, out=out, sdist=sdist, wheel=wheel)


@pytest.fixture(scope="module")
def installed_wheel(built_artifacts: BuiltArtifacts) -> InstalledWheelEnv:
    uv = shutil.which("uv")
    assert uv is not None

    work = built_artifacts.work
    venv = work / "venv"
    _run([uv, "venv", str(venv)], cwd=work)

    bin_dir = venv / ("Scripts" if sys.platform == "win32" else "bin")
    install = subprocess.run(
        [
            uv,
            "pip",
            "install",
            "--python",
            str(bin_dir / "python"),
            "--find-links",
            str(built_artifacts.out),
            f"cruxible @ {built_artifacts.wheel}",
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
    return InstalledWheelEnv(
        venv=venv,
        sdist=built_artifacts.sdist,
        wheel=built_artifacts.wheel,
        outside_cwd=outside_cwd,
    )


def test_built_sdist_and_wheel_carry_exact_25_docs_and_no_dev_or_assets(
    built_artifacts: BuiltArtifacts,
) -> None:
    with tarfile.open(built_artifacts.sdist) as archive:
        sdist_names = [name.split("/", 1)[1] for name in archive.getnames() if "/" in name]
    with zipfile.ZipFile(built_artifacts.wheel) as archive:
        wheel_names = archive.namelist()

    sdist_docs = sorted(name for name in sdist_names if name.startswith("docs/"))
    wheel_docs = sorted(
        name for name in wheel_names if name.startswith("cruxible_core/bundled_docs/")
    )

    assert sdist_docs == [f"docs/{name}" for name in USER_DOC_NAMES]
    assert "packages/cruxible-client/README.md" in sdist_names
    assert wheel_docs == [f"cruxible_core/bundled_docs/{name}" for name in BUNDLED_DOC_NAMES]
    assert len(wheel_docs) == 25
    assert not any("docs/dev" in name or "secret.md" in name for name in sdist_names)
    assert not any("docs/assets" in name for name in sdist_names)
    assert not any("dev/" in name or "secret.md" in name for name in wheel_names)
    assert not any("docs/assets" in name for name in wheel_names)


def test_build_hook_refuses_symlinked_or_directory_doc_inputs(tmp_path: Path) -> None:
    import importlib.util

    spec = importlib.util.spec_from_file_location("hatch_build", REPO_ROOT / "hatch_build.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    validate = module.validate_bundled_doc_inputs

    # Clean tree passes.
    clean = tmp_path / "clean"
    clean.mkdir()
    shutil.copy2(REPO_ROOT / "pyproject.toml", clean / "pyproject.toml")
    (clean / "docs").mkdir()
    for name in USER_DOC_NAMES:
        (clean / "docs" / name).write_text("# doc\n", encoding="utf-8")
    sdk_readme = clean / "packages" / "cruxible-client" / "README.md"
    sdk_readme.parent.mkdir(parents=True)
    sdk_readme.write_text("# Python SDK\n", encoding="utf-8")
    validate(clean)

    # Symlinked doc file fails.
    outside = tmp_path / "secret.md"
    outside.write_text("# outside\n", encoding="utf-8")
    target = clean / "docs" / "index.md"
    target.unlink()
    os.symlink(outside, target)
    with pytest.raises(RuntimeError, match="symbolic link"):
        validate(clean)

    # Directory at an allowlisted doc name fails.
    target.unlink()
    target.mkdir()
    with pytest.raises(RuntimeError, match="regular file"):
        validate(clean)
    target.rmdir()
    target.write_text("# doc\n", encoding="utf-8")

    # Symlinked Python SDK README fails.
    sdk_readme.unlink()
    os.symlink(outside, sdk_readme)
    with pytest.raises(RuntimeError, match="symbolic link"):
        validate(clean)
    sdk_readme.unlink()
    sdk_readme.write_text("# Python SDK\n", encoding="utf-8")

    # Symlinked docs/ directory fails.
    shutil.rmtree(clean / "docs")
    real_docs = tmp_path / "real-docs"
    real_docs.mkdir()
    os.symlink(real_docs, clean / "docs")
    with pytest.raises(RuntimeError, match="real directory"):
        validate(clean)

    # Confirm real `uv build` invokes the hook and refuses a symlinked doc input.
    uv = shutil.which("uv")
    if uv is not None:
        bad = tmp_path / "bad-build"
        bad.mkdir()
        for name in (
            "pyproject.toml",
            "hatch_build.py",
            "README.md",
            "LICENSE",
            "NOTICE",
            ".gitignore",
        ):
            shutil.copy2(REPO_ROOT / name, bad / name)
        shutil.copytree(REPO_ROOT / "src", bad / "src", ignore=_IGNORE)
        shutil.copytree(REPO_ROOT / "skills", bad / "skills", ignore=_IGNORE)
        shutil.copytree(REPO_ROOT / "docs", bad / "docs", ignore=_IGNORE)
        shutil.copytree(
            REPO_ROOT / "packages" / "cruxible-client",
            bad / "packages" / "cruxible-client",
            ignore=_IGNORE,
        )
        (bad / "docs" / "index.md").unlink()
        os.symlink(outside, bad / "docs" / "index.md")
        failed = subprocess.run(
            [
                uv,
                "build",
                "--package",
                "cruxible",
                "--sdist",
                "--out-dir",
                str(tmp_path / "bad-out"),
            ],
            cwd=bad,
            capture_output=True,
            text=True,
            check=False,
        )
        assert failed.returncode != 0
        assert "symbolic link" in (failed.stdout + failed.stderr)


def test_installed_wheel_exposes_plain_bundled_docs_and_has_no_docs_cli(
    installed_wheel: InstalledWheelEnv,
    tmp_path: Path,
) -> None:
    env = _clean_env(
        {
            "HOME": str(installed_wheel.outside_cwd),
            "CRUXIBLE_SERVER_SOCKET": str(installed_wheel.outside_cwd / "no-daemon.sock"),
        }
    )
    cli_bin = str(installed_wheel.cruxible_bin)
    cwd = installed_wheel.outside_cwd
    venv_root = installed_wheel.venv.resolve()

    # The CLI no longer ships a `cruxible docs` printer subcommand.
    missing = subprocess.run(
        [cli_bin, "docs"],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert missing.returncode != 0
    assert "No such command 'docs'" in (missing.stdout + missing.stderr)

    # `skills install --json` reports the plain bundled_docs directory inside the wheel venv.
    installed = _run(
        [cli_bin, "skills", "install", "--dir", str(tmp_path / "s"), "--json"],
        cwd=cwd,
        env=env,
    )
    payload = json.loads(installed.stdout)
    docs_root = Path(payload["docs_dir"]).resolve()
    sdk_doc = Path(payload["sdk_doc"]).resolve()
    assert docs_root.is_relative_to(venv_root)
    assert not docs_root.is_relative_to(REPO_ROOT.resolve())
    assert sdk_doc == docs_root / "python-sdk.md"
    assert sorted(p.name for p in docs_root.glob("*.md")) == list(BUNDLED_DOC_NAMES)
    assert "never Capabilities" in (docs_root / "lines-and-automation.md").read_text(
        encoding="utf-8"
    )
    assert "Defining a vocabulary" in sdk_doc.read_text(encoding="utf-8")


def test_installed_wheel_skills_install_runs_outside_checkout(
    installed_wheel: InstalledWheelEnv,
    tmp_path: Path,
) -> None:
    target = tmp_path / "installed-skills"
    env = _clean_env({"HOME": str(installed_wheel.outside_cwd)})
    result = _run(
        [str(installed_wheel.cruxible_bin), "skills", "install", "--dir", str(target), "--json"],
        cwd=installed_wheel.outside_cwd,
        env=env,
    )
    payload = json.loads(result.stdout)
    assert [row["name"] for row in payload["skills"]] == list(CORE_SKILL_NAMES)
    assert {row["outcome"] for row in payload["skills"]} == {"installed"}
    for name in CORE_SKILL_NAMES:
        assert (target / name / "SKILL.md").is_file()
    # Bulky per-skill doc copies are gone; shared refs remain.
    assert (target / "create-state" / "references" / "concurrent-edits.md").is_file()
    assert not (target / "adopt-kit" / "references" / "kits.md").exists()
    assert not (target / "automate-state" / "references" / "lines-and-automation.md").exists()


def test_installed_wheel_070_sdk_end_to_end_against_scratch_daemon(
    installed_wheel: InstalledWheelEnv,
) -> None:
    scratch = short_temporary_directory("cxw")
    state = scratch / "s"
    workspace = scratch / "w"
    keys = scratch / "k"
    workspace.mkdir()
    (workspace / "notes.md").write_text("# Notes\n", encoding="utf-8")

    sock = state / "run" / "daemon.sock"
    env = _clean_env(
        {
            "HOME": str(scratch),
            "XDG_CONFIG_HOME": str(scratch / "cfg"),
            "XDG_STATE_HOME": str(scratch / "xdg"),
            "CRUXIBLE_STATE_ROOT": str(state),
            "TMPDIR": str(scratch),
        }
    )
    cli_bin = str(installed_wheel.cruxible_bin)

    try:
        init_res = _run(
            [cli_bin, "init", "--principal-id", "owner", "--key-dir", str(keys), "--json"],
            cwd=workspace,
            env=env,
        )
        init_payload = json.loads(init_res.stdout)
        assert init_payload["instance_id"].startswith("inst_")
        assert sock.exists()

        # `cruxible orient` reports the packaged plain-Markdown Docs directory and SDK doc.
        oriented = _run([cli_bin, "orient"], cwd=workspace, env=env)
        docs_line = next(line for line in oriented.stdout.splitlines() if line.startswith("Docs: "))
        sdk_doc_line = next(
            line for line in oriented.stdout.splitlines() if line.startswith("SDK doc: ")
        )
        oriented_docs = Path(docs_line.removeprefix("Docs: ").split(" (", 1)[0]).resolve()
        oriented_sdk_doc = Path(sdk_doc_line.removeprefix("SDK doc: ").strip()).resolve()
        assert oriented_docs.is_relative_to(installed_wheel.venv.resolve())
        assert oriented_sdk_doc == oriented_docs / "python-sdk.md"
        assert oriented_sdk_doc.is_file()
        assert (oriented_docs / "lines-and-automation.md").is_file()

        script = workspace / "smoke_070.py"
        script.write_text(_SDK_SMOKE_SCRIPT, encoding="utf-8")
        ran = _run([cli_bin, "python", str(script)], cwd=workspace, env=env)
        outcome = json.loads(ran.stdout.strip().splitlines()[-1])
        assert Path(outcome["client_file"]).is_relative_to(installed_wheel.venv.resolve())
        assert Path(outcome["core_file"]).is_relative_to(installed_wheel.venv.resolve())
        assert outcome["subject"] == "demo.item/item-1"
        assert outcome["note_count"] == 1
        assert "demo.summarize" in outcome["capability_text"]
        assert "demo.summary-in" in outcome["contract_text"]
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
                env={**env, "CRUXIBLE_SERVER_SOCKET": str(sock)},
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
        shutil.rmtree(scratch, ignore_errors=True)
