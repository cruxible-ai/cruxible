"""`cruxible skills`: list and install the agent skills this release ships.

The skills come from the installed ``cruxible`` package itself
(`cruxible_core.agent_skills`): no Node, no network, and always the version
that matches the CLI. ``install`` copies each skill folder (``SKILL.md`` and its
``references/``) into ``.agents/skills/`` (the cross-agent location, the
default), ``.claude/skills/`` (``--claude``) or ``--dir DIR``.
"""

from __future__ import annotations

from pathlib import Path

import click

from cruxible_core.agent_skills import (
    CORE_SKILL_NAMES,
    AgentSkill,
    SkillTarget,
    bundled_skills,
    install_skills,
    skill_target_directory,
)
from cruxible_core.cli.commands._common import _emit_json
from cruxible_core.cli.main import handle_errors


@click.group("skills")
def skills_group() -> None:
    """List and install the agent skills bundled with this release."""


def _skill_row(skill: AgentSkill) -> dict[str, object]:
    return {
        "name": skill.name,
        "description": skill.description,
        "files": [item.path for item in skill.files],
        "digest": skill.digest,
    }


@skills_group.command("list")
@click.option("--json", "output_json", is_flag=True, default=False, help="Emit JSON.")
@handle_errors
def skills_list(output_json: bool) -> None:
    """List the bundled skills."""

    from cruxible_core import __version__

    skills = bundled_skills()
    if output_json:
        _emit_json({"version": __version__, "skills": [_skill_row(skill) for skill in skills]})
        return
    width = max(len(skill.name) for skill in skills)
    for skill in skills:
        click.echo(f"{skill.name:<{width}}  {len(skill.files)} files  {skill.description}")


def _selected(names: tuple[str, ...]) -> tuple[AgentSkill, ...]:
    skills = bundled_skills()
    if not names:
        return skills
    unknown = sorted(set(names) - set(CORE_SKILL_NAMES))
    if unknown:
        raise click.BadParameter(
            f"unknown skill {', '.join(unknown)}; bundled: {', '.join(CORE_SKILL_NAMES)}",
            param_hint="NAME",
        )
    return tuple(skill for skill in skills if skill.name in names)


@skills_group.command("install")
@click.argument("names", nargs=-1, metavar="[NAME]...")
@click.option(
    "--claude",
    "target",
    flag_value="claude",
    default=None,
    help="Install into .claude/skills/ (Claude Code) instead of .agents/skills/.",
)
@click.option(
    "--agents",
    "target",
    flag_value="agents",
    help="Install into .agents/skills/ (the default).",
)
@click.option(
    "--dir",
    "directory",
    type=click.Path(path_type=Path, file_okay=False),
    default=None,
    help="Install into DIR/<skill>/ instead.",
)
@click.option(
    "--force",
    is_flag=True,
    default=False,
    help="Replace a skill folder that holds other content.",
)
@click.option("--dry-run", is_flag=True, default=False, help="Report and write nothing.")
@click.option("--json", "output_json", is_flag=True, default=False, help="Emit JSON.")
@handle_errors
def skills_install(
    names: tuple[str, ...],
    target: SkillTarget | None,
    directory: Path | None,
    force: bool,
    dry_run: bool,
    output_json: bool,
) -> None:
    """Install bundled skills (all five unless NAMEs are given).

    A folder that already holds the same files is left unchanged; one with
    other content is skipped unless --force replaces it.
    """

    if directory is not None and target is not None:
        raise click.UsageError("--dir and --claude/--agents are mutually exclusive")
    destination = skill_target_directory(target, directory, base=Path.cwd())
    results = install_skills(_selected(names), destination, force=force, dry_run=dry_run)
    skipped = [item.name for item in results if item.outcome == "skipped"]
    if output_json:
        from cruxible_core import __version__
        from cruxible_core.bundled_docs import (
            DocBundleError,
            bundled_docs_root,
            bundled_python_sdk_doc,
        )

        try:
            docs_dir: str | None = str(bundled_docs_root().resolve())
        except DocBundleError:
            docs_dir = None
        try:
            sdk_doc: str | None = str(bundled_python_sdk_doc())
        except DocBundleError:
            sdk_doc = None

        _emit_json(
            {
                "version": __version__,
                "directory": str(destination),
                "docs_dir": docs_dir,
                "sdk_doc": sdk_doc,
                "dry_run": dry_run,
                "skills": [
                    {
                        "name": item.name,
                        "path": str(item.path),
                        "outcome": item.outcome,
                        "digest": item.digest,
                    }
                    for item in results
                ],
            }
        )
    else:
        from cruxible_core.bundled_docs import (
            DocBundleError,
            bundled_docs_root,
            bundled_python_sdk_doc,
        )

        verb = {
            "installed": "would install" if dry_run else "installed",
            "replaced": "would replace" if dry_run else "replaced",
            "unchanged": "unchanged",
            "skipped": "skipped (other content; --force replaces)",
        }
        for item in results:
            click.echo(f"{item.name}: {verb[item.outcome]} {item.path}")
        try:
            click.echo(f"docs: {bundled_docs_root().resolve()}")
        except DocBundleError:
            pass
        try:
            click.echo(f"sdk doc: {bundled_python_sdk_doc()}")
        except DocBundleError:
            pass
    if skipped:
        raise SystemExit(1)
