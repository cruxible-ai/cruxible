"""A release build carries the five core agent skills, and the installed code reads them.

``pyproject.toml`` force-includes ``skills/<name>/`` as
``cruxible_core/bundled_skills/<name>/``. ``uv build`` makes the wheel from the
sdist, so the sdist must carry ``skills/`` too. This builds a copy of the
project, checks both archives, and lists the skills from the unpacked wheel
(no source checkout on the path), comparing every file with ``skills/``.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path

import pytest

from cruxible_core.agent_skills import CORE_SKILL_NAMES

REPO_ROOT = Path(__file__).resolve().parents[2]

pytestmark = pytest.mark.wheel

_IGNORE = shutil.ignore_patterns("__pycache__", "*.pyc", "console_dist", ".mypy_cache")

_LIST = r"""
import json
from cruxible_core.agent_skills import bundled_skills, bundled_skills_root
print(json.dumps({
    "root": str(bundled_skills_root()),
    "skills": {s.name: {f.path: f.digest for f in s.files} for s in bundled_skills()},
}))
"""


def _source_files(name: str) -> set[str]:
    folder = REPO_ROOT / "skills" / name
    return {path.relative_to(folder).as_posix() for path in folder.rglob("*") if path.is_file()}


def test_a_built_wheel_and_sdist_carry_the_bundled_skills(tmp_path: Path) -> None:
    uv = shutil.which("uv")
    if uv is None:
        pytest.skip("uv is not available; cannot build the wheel")
    project = tmp_path / "project"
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
    docs_dir = project / "docs"
    docs_dir.mkdir()
    for doc_path in sorted((REPO_ROOT / "docs").glob("*.md")):
        shutil.copy2(doc_path, docs_dir / doc_path.name)
    shutil.copytree(
        REPO_ROOT / "packages" / "cruxible-client",
        project / "packages" / "cruxible-client",
        ignore=_IGNORE,
    )
    out = tmp_path / "out"
    built = subprocess.run(
        [uv, "build", "--package", "cruxible", "--out-dir", str(out)],
        cwd=project,
        capture_output=True,
        text=True,
        check=False,
    )
    assert built.returncode == 0, built.stdout + built.stderr

    [sdist] = out.glob("cruxible-*.tar.gz")
    with tarfile.open(sdist) as archive:
        sdist_names = {name.split("/", 1)[1] for name in archive.getnames() if "/" in name}
    [wheel] = out.glob("cruxible-*.whl")
    with zipfile.ZipFile(wheel) as archive:
        wheel_names = set(archive.namelist())
        unpacked = tmp_path / "unpacked"
        archive.extractall(unpacked)
    for name in CORE_SKILL_NAMES:
        files = _source_files(name)
        assert "SKILL.md" in files
        assert {f"skills/{name}/{path}" for path in files} <= sdist_names
        assert {f"cruxible_core/bundled_skills/{name}/{path}" for path in files} <= wheel_names
    assert not any("bundled_skills/_shared" in item for item in wheel_names)

    env = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join(
            [str(unpacked), str(REPO_ROOT / "packages" / "cruxible-client" / "src")]
        ),
    }
    listed = subprocess.run(
        [sys.executable, "-c", _LIST],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert listed.returncode == 0, listed.stderr
    result = json.loads(listed.stdout.strip().splitlines()[-1])
    assert result["root"] == str(unpacked / "cruxible_core" / "bundled_skills")
    assert list(result["skills"]) == list(CORE_SKILL_NAMES)
    for name, files in result["skills"].items():
        assert set(files) == _source_files(name)
