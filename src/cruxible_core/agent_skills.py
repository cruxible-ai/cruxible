"""The agent skills this release ships, read from the wheel or the source checkout.

The five self-contained skill folders under the repository's ``skills/``
directory (``survey``, ``create-state``, ``automate-state``, ``adopt-kit``,
``review-state``, each with its ``references/``) are the single source. The
wheel and sdist carry them at ``cruxible_core/bundled_skills/<name>/`` (Hatch
``force-include`` in ``pyproject.toml``); a source checkout reads ``skills/``
directly. Both ``cruxible skills install`` and the MCP Skills extension
(``io.modelcontextprotocol/skills``) read them through this module, so an
installed skill is byte-identical to the one the same release serves.

Nothing here touches the network or a daemon: the skills are version-locked to
the installed ``cruxible`` package.
"""

from __future__ import annotations

import functools
import hashlib
import os
import shutil
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import yaml

#: The core skills, in the order a new user meets them.
CORE_SKILL_NAMES: tuple[str, ...] = (
    "survey",
    "create-state",
    "automate-state",
    "adopt-kit",
    "review-state",
)
#: Where the wheel carries the skills, inside the ``cruxible_core`` package.
BUNDLED_SKILLS_DIRECTORY = "bundled_skills"
SKILL_FILE = "SKILL.md"

#: Install targets ``cruxible skills install`` names by flag.
SkillTarget = Literal["agents", "claude"]
SKILL_TARGET_DIRECTORIES: Mapping[SkillTarget, str] = {
    "agents": ".agents/skills",
    "claude": ".claude/skills",
}


class SkillBundleError(Exception):
    """A shipped skill is missing or malformed (a broken build, not a user error)."""


@dataclass(frozen=True)
class SkillFile:
    """One file of a skill: its ``/``-separated path inside the skill and its bytes."""

    path: str
    content: bytes

    @property
    def digest(self) -> str:
        """``sha256:<64 lowercase hex>`` of the raw bytes."""

        return "sha256:" + hashlib.sha256(self.content).hexdigest()

    @property
    def size(self) -> int:
        return len(self.content)


@dataclass(frozen=True)
class AgentSkill:
    """A skill directory: its frontmatter (``name`` and ``description`` at least)
    and every file, ``SKILL.md`` first, then by path."""

    name: str
    frontmatter: Mapping[str, Any]
    files: tuple[SkillFile, ...]

    @property
    def description(self) -> str:
        return str(self.frontmatter["description"])

    def file(self, path: str) -> SkillFile | None:
        for item in self.files:
            if item.path == path:
                return item
        return None

    @property
    def digest(self) -> str:
        """One digest over every file's path and digest: whether two copies match."""

        rows = "".join(f"{item.path}\0{item.digest}\n" for item in self.files)
        return "sha256:" + hashlib.sha256(rows.encode()).hexdigest()


def parse_frontmatter(text: str, *, where: str) -> dict[str, Any]:
    """The YAML frontmatter at the top of a ``SKILL.md``; it must name ``name`` and
    ``description``."""

    if not text.startswith("---\n"):
        raise SkillBundleError(f"{where} does not begin with YAML frontmatter")
    end = text.find("\n---", 4)
    if end < 0:
        raise SkillBundleError(f"{where} has no closing frontmatter delimiter")
    try:
        loaded = yaml.safe_load(text[4:end])
    except yaml.YAMLError as exc:
        raise SkillBundleError(f"{where} frontmatter is not YAML: {exc}") from exc
    if not isinstance(loaded, dict):
        raise SkillBundleError(f"{where} frontmatter is not a mapping")
    for key in ("name", "description"):
        if not isinstance(loaded.get(key), str) or not loaded[key].strip():
            raise SkillBundleError(f"{where} frontmatter has no {key}")
    return loaded


def read_skill_directory(directory: Path, *, expected_name: str | None = None) -> AgentSkill:
    """Every regular file under ``directory`` as one skill. Symbolic links are
    refused so a copy never reaches outside the skill folder."""

    files: list[SkillFile] = []
    for path in sorted(directory.rglob("*")):
        if path.is_symlink():
            raise SkillBundleError(f"{path} is a symbolic link")
        if not path.is_file() or path.name.startswith(".") or "__pycache__" in path.parts:
            continue
        files.append(SkillFile(path.relative_to(directory).as_posix(), path.read_bytes()))
    return skill_from_files(files, where=str(directory), expected_name=expected_name)


def skill_from_files(
    files: Sequence[SkillFile], *, where: str, expected_name: str | None = None
) -> AgentSkill:
    """One skill from its files (paths relative to the skill folder)."""

    skill_md = next((item for item in files if item.path == SKILL_FILE), None)
    if skill_md is None:
        raise SkillBundleError(f"{where} has no {SKILL_FILE}")
    try:
        text = skill_md.content.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise SkillBundleError(f"{where}/{SKILL_FILE} is not UTF-8") from exc
    frontmatter = parse_frontmatter(text, where=f"{where}/{SKILL_FILE}")
    name = str(frontmatter["name"])
    if expected_name is not None and name != expected_name:
        raise SkillBundleError(
            f"{where}/{SKILL_FILE} names {name!r}, not its folder {expected_name!r}"
        )
    rest = sorted((item for item in files if item is not skill_md), key=lambda item: item.path)
    return AgentSkill(name=name, frontmatter=frontmatter, files=(skill_md, *rest))


def bundled_skills_root() -> Path:
    """The packaged ``bundled_skills/`` folder, else a source checkout's ``skills/``."""

    packaged = Path(__file__).resolve().parent / BUNDLED_SKILLS_DIRECTORY
    if packaged.is_dir():
        return packaged
    checkout = Path(__file__).resolve().parents[2] / "skills"
    if checkout.is_dir():
        return checkout
    raise SkillBundleError(
        f"no bundled skills: neither {packaged} nor {checkout} exists (reinstall cruxible)"
    )


@functools.cache
def _load_bundled_skills(root: Path) -> tuple[AgentSkill, ...]:
    return tuple(read_skill_directory(root / name, expected_name=name) for name in CORE_SKILL_NAMES)


def bundled_skills() -> tuple[AgentSkill, ...]:
    """The five core skills this release ships, read once per process."""

    return _load_bundled_skills(bundled_skills_root())


def bundled_skill(name: str) -> AgentSkill | None:
    return next((skill for skill in bundled_skills() if skill.name == name), None)


InstallOutcome = Literal["installed", "unchanged", "replaced", "skipped"]


@dataclass(frozen=True)
class SkillInstallResult:
    """What ``install_skills`` did with one skill folder."""

    name: str
    path: Path
    outcome: InstallOutcome
    digest: str


def skill_target_directory(
    target: SkillTarget | None, directory: Path | None, *, base: Path
) -> Path:
    """``--dir DIR`` as given, else ``<base>/.agents/skills`` or ``<base>/.claude/skills``."""

    if directory is not None:
        return directory
    return base / SKILL_TARGET_DIRECTORIES[target or "agents"]


def _matches(skill: AgentSkill, folder: Path) -> bool:
    try:
        installed = read_skill_directory(folder)
    except (SkillBundleError, OSError, UnicodeDecodeError):
        return False
    return installed.digest == skill.digest


def install_skills(
    skills: Sequence[AgentSkill],
    target: Path,
    *,
    force: bool = False,
    dry_run: bool = False,
) -> tuple[SkillInstallResult, ...]:
    """Copy each skill to ``target/<name>/``.

    A folder that already holds the same files is left alone (``unchanged``).
    A folder with other content is ``skipped`` unless ``force``, which replaces
    it whole so no file of another version survives (``replaced``). ``dry_run``
    reports the outcomes and writes nothing.
    """

    results: list[SkillInstallResult] = []
    for skill in skills:
        folder = target / skill.name
        if folder.is_symlink() or (folder.exists() and not folder.is_dir()):
            outcome: InstallOutcome = "replaced" if force else "skipped"
        elif not folder.exists():
            outcome = "installed"
        elif _matches(skill, folder):
            outcome = "unchanged"
        else:
            outcome = "replaced" if force else "skipped"
        if not dry_run and outcome in {"installed", "replaced"}:
            _write_skill(skill, folder)
        results.append(SkillInstallResult(skill.name, folder, outcome, skill.digest))
    return tuple(results)


def _write_skill(skill: AgentSkill, folder: Path) -> None:
    folder.parent.mkdir(parents=True, exist_ok=True)
    staging = folder.parent / f".{skill.name}.installing-{os.getpid()}"
    if staging.exists():
        shutil.rmtree(staging)
    for item in skill.files:
        path = staging / item.path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(item.content)
    if folder.is_symlink() or folder.is_file():
        folder.unlink()
    elif folder.exists():
        shutil.rmtree(folder)
    staging.rename(folder)


__all__ = [
    "BUNDLED_SKILLS_DIRECTORY",
    "CORE_SKILL_NAMES",
    "SKILL_FILE",
    "SKILL_TARGET_DIRECTORIES",
    "AgentSkill",
    "SkillBundleError",
    "SkillFile",
    "SkillInstallResult",
    "SkillTarget",
    "bundled_skill",
    "bundled_skills",
    "bundled_skills_root",
    "install_skills",
    "parse_frontmatter",
    "read_skill_directory",
    "skill_from_files",
    "skill_target_directory",
]
