"""Guardrail: every Click command in ``cli/commands`` is reachable from CLI_COMMANDS.

``CLI_COMMANDS`` in ``cli/main.py`` is the import-free command inventory that
top-level help, shell completion, the reference-docs guardrail, and the
mutating-command inventory all read. It is hand-maintained, and a command that
is missing from it still WORKS: ``LazyGroup._load()`` imports the real group,
which already carries every command its decorators registered. A forgotten
entry therefore produces a live, invisible surface rather than a broken one,
and every guardrail that walks the lazy map is blind to it by construction.
Three commands have shipped that way. This guardrail re-derives the real
registrations from the source tree and fails naming any command the map does
not know about.
"""

from __future__ import annotations

import importlib
import pkgutil
from types import ModuleType

import click

from cruxible_core.cli import commands as commands_package
from cruxible_core.cli.main import CLI_COMMANDS, LazyCommandSpec


def _command_modules() -> list[ModuleType]:
    """Import every module in the commands package, discovered from the tree."""
    modules = [
        importlib.import_module(f"{commands_package.__name__}.{info.name}")
        for info in pkgutil.iter_modules(commands_package.__path__)
    ]
    # DP-0B intentionally reduces this package to the four public groups, the
    # stdio MCP entry that registry launchers reach through ``cruxible mcp``,
    # `cruxible console` (the read-only console listener), `cruxible python`
    # (the SDK script runner and checker), `cruxible skills` (the bundled agent
    # skills), `cruxible hook` (the coding-agent session hook), Cloud, and their shared
    # formatting/dispatch helper.
    assert {module.__name__.rsplit(".", 1)[-1] for module in modules} == {
        "_common",
<<<<<<< HEAD
        "cloud",
=======
        "_event_cursor",
        "watch",
>>>>>>> 296b0b17aa9ef6b39cea16e27138c5adf8735dab
        "console",
        "context",
        "credentials",
        "mcp",
        "playbill",
        "python_runner",
        "read_commands",
        "repin",
        "secret",
        "server",
        "skills",
        "source_commands",
        "hook",
    }
    return modules


def _defined_click_objects() -> dict[int, tuple[click.Command, str]]:
    """Map ``id(command)`` -> (command, ``module:attr``) for the whole package.

    Keyed by identity because a command defined in one module and imported by
    another is one registration, not two.
    """
    found: dict[int, tuple[click.Command, str]] = {}
    for module in _command_modules():
        for attr, value in vars(module).items():
            if isinstance(value, click.Command):
                found.setdefault(id(value), (value, f"{module.__name__}:{attr}"))
    return found


def _resolve(spec: LazyCommandSpec) -> click.Command:
    module = importlib.import_module(str(spec.module))
    target = getattr(module, str(spec.attr), None)
    assert isinstance(target, click.Command), (
        f"CLI_COMMANDS points at {spec.module}:{spec.attr}, which is not a Click command"
    )
    return target


def _walk_lazy_map(
    specs: dict[str, LazyCommandSpec],
    prefix: tuple[str, ...] = (),
) -> tuple[dict[int, tuple[str, frozenset[str]]], dict[int, str]]:
    """Return (group claims, leaf claims) keyed by the target object's identity.

    A group claim carries the group's CLI path and the child names the map
    declares for it; a leaf claim carries the command's CLI path.
    """
    groups: dict[int, tuple[str, frozenset[str]]] = {}
    leaves: dict[int, str] = {}
    for name, spec in specs.items():
        path = prefix + (name,)
        label = "cruxible " + " ".join(path)
        if spec.commands is None:
            leaves[id(_resolve(spec))] = label
            continue
        if spec.module is not None and spec.attr is not None:
            groups[id(_resolve(spec))] = (label, frozenset(spec.commands))
        child_groups, child_leaves = _walk_lazy_map(spec.commands, path)
        groups.update(child_groups)
        leaves.update(child_leaves)
    return groups, leaves


def test_every_command_registered_on_a_group_is_in_the_lazy_cli_map() -> None:
    """A decorator-registered subcommand the map omits is a hidden surface."""
    group_claims, _ = _walk_lazy_map(CLI_COMMANDS)
    defined = _defined_click_objects()
    groups = [(obj, origin) for obj, origin in defined.values() if isinstance(obj, click.Group)]
    # 27 includes the retained-Capture read group, the kit group and the internal
    # registration group whose children are the root's; the read cut removed the
    # subject, policy and query groups (query is one command), and the stub leaf
    # replaced the world group; the Claude Code hook group is cut. The Line inbox
    # group adds one. `action` (manual internal-action fire) adds one more, and
    # `vocabulary` (the vocabulary file) one more; `curation` left with 0.5.0.
    # `skills` (the bundled agent skills) adds one; `hook` (the session-start
    # attention hook) adds one; `secret` (local Provider secret custody) adds one;
    # `source` (governed source registry) adds one.
    # 0.8.0 W2A retired `authoring` and `capture-contract` groups (-2).
    # 0.8.0 W3C-2 added the 4-verb `pipeline` group (+1).
    # 0.8.0 W4C added the 4-verb `lease` group (+1).
    assert len(groups) == 35, f"expected 35 Cruxible/host groups, found {len(groups)}"

    problems: list[str] = []
    for group, origin in groups:
        if origin.endswith(":playbill_group"):
            # The internal registration group: its subcommands are the root's.
            assert set(group.commands) <= set(CLI_COMMANDS), origin
            continue
        claim = group_claims.get(id(group))
        if claim is None:
            problems.append(f"{origin}: group is not registered in CLI_COMMANDS")
            continue
        label, declared = claim
        # The reverse direction is covered by
        # test_every_command_defined_in_the_commands_package_is_reachable. This
        # remains a subset assertion because invoking an earlier lazy group can
        # back-fill only the already-declared children onto its real object.
        for name in sorted(set(group.commands) - declared):
            problems.append(f"{label} {name}: registered on {origin} but missing from CLI_COMMANDS")
    assert problems == [], (
        "Click registrations the lazy CLI map does not know about:\n" + "\n".join(problems)
    )


def test_every_command_defined_in_the_commands_package_is_reachable() -> None:
    """A command defined but never registered is dead or invisible, never fine."""
    group_claims, leaf_claims = _walk_lazy_map(CLI_COMMANDS)
    # Includes retained evidence reads through `capture read`, `cruxible mcp` and the kit verbs.
    # S3: `procedure readiness|status` folded into `get`, `procedure bind` was cut,
    # `line status` folded into `get Line:<name>`, `line check` became
    # `line evaluate --dry-run`. v1 polish added `proposal reject`; the Line inbox
    # added `inbox list|get|ack|dismiss|link`; incremental next added `instance rebuild-next`;
    # `action run` adds one more; `files add|remove` add two and `curation observe` left;
    # `authoring rebase` and `claim recover-attestation` left.
    # Multi-build adds provider move and provider retire; measurement review adds procedure dispose.
    # First-run adds rebind; Capture erasure adds capture erase; `console` adds one;
    # the vocabulary file adds `vocabulary export|plan|apply`; the six `curation`
    # verbs left with 0.5.0 and the duplicates audit came back as `duplicates`;
    # `link` adds one; `python` adds one; `line grant` adds one; `provider publish` adds one;
    # `section` (read one workspace section) adds one; kit recipes and scripts add
    # `kit adopt` and `kit run`; `skills list|install` add two; `hook
    # session-start|install` add two; `secret set|list|remove` add three;
    # `source ingest|add|remove|list|show|export|plan|apply` add eight while
    # `files add|remove` leave (+6 net); `repin` adds one; `line list` adds one.
    # 0.8.0 W2A retired the 8 `authoring *` commands, `capture-contract propose`,
    # and `claim-type propose` (-10). 0.8.0 W4A-3 added `sql` (+1).
    # 0.8.0 W3C-2 added `pipeline plan|test|stage|replay` (+4).
    # 0.8.0 W4C added `lease claim|renew|release|policy` (+4) and `source landings` (+1).
    # 0.8.2 Cloud adds login, deploy and pull (+3); active hooks add hook check and watch (+2).
    assert len(leaf_claims) == 142, (
        f"expected 142 Cruxible/host leaf commands, found {len(leaf_claims)}"
    )

    reachable = set(leaf_claims)
    for group, _origin in _defined_click_objects().values():
        if not isinstance(group, click.Group):
            continue
        claim = group_claims.get(id(group))
        if claim is None:
            continue
        _label, declared = claim
        reachable.update(id(group.commands[name]) for name in declared if name in group.commands)

    problems = sorted(
        f"{origin}: defined but not reachable from CLI_COMMANDS"
        for key, (command, origin) in _defined_click_objects().items()
        if not isinstance(command, click.Group) and key not in reachable
    )
    assert problems == [], "Click commands no CLI path reaches:\n" + "\n".join(problems)


def test_every_lazy_map_entry_points_at_the_kind_of_object_it_claims() -> None:
    """Group entries must resolve to groups; command entries to commands."""
    group_claims, leaf_claims = _walk_lazy_map(CLI_COMMANDS)
    defined = _defined_click_objects()

    mistyped = sorted(
        label
        for key, (label, _declared) in group_claims.items()
        if key in defined and not isinstance(defined[key][0], click.Group)
    )
    assert mistyped == [], f"CLI_COMMANDS group entries resolving to plain commands: {mistyped}"
    unknown = sorted(
        label
        for key, label in ({**leaf_claims, **{k: v[0] for k, v in group_claims.items()}}).items()
        if key not in defined
    )
    assert unknown == [], f"CLI_COMMANDS entries resolving outside the commands package: {unknown}"


def test_pipeline_group_exposes_exactly_four_verbs() -> None:
    """`cruxible pipeline` exposes exactly plan, test, stage, replay (no separate revise verb)."""
    pipeline_spec = CLI_COMMANDS["pipeline"]
    assert pipeline_spec.commands is not None
    assert set(pipeline_spec.commands) == {"plan", "test", "stage", "replay"}


def test_line_help_lists_exactly_the_line_verbs_each_with_help() -> None:
    """`line status` folded into `get Line:<name>`; `line check` is `line evaluate --dry-run`;
    `line grant` writes the one observation settle Mandate."""

    from click.testing import CliRunner

    from cruxible_core.cli.main import cli

    runner = CliRunner()
    shown = runner.invoke(cli, ["line", "--help"])
    assert shown.exit_code == 0, shown.output
    listed = shown.output.split("Commands:", 1)[1]
    # A verb row is indented two spaces; a wrapped summary continues deeper.
    rows = [row for row in listed.splitlines() if row.startswith("  ") and row[2] != " "]
    verbs = {row.split()[0]: row.split(None, 1)[1:] for row in rows}
    assert set(verbs) == {
        "list",
        "enable",
        "disable",
        "run",
        "evaluate",
        "dispatch",
        "grant",
    }, shown.output
    assert all(summary and summary[0].strip() for summary in verbs.values()), shown.output
    for verb in verbs:
        page = runner.invoke(cli, ["line", verb, "--help"])
        assert page.exit_code == 0, page.output
        body = page.output.split("\n\n", 2)[1].strip()
        assert body and not body.startswith("Options:"), (verb, page.output)


def test_root_help_groups_all_commands_without_other_section() -> None:
    """Root CLI help groups commands into readable sections with zero ungrouped commands."""
    from click.testing import CliRunner

    from cruxible_core.cli.main import CLI_COMMANDS, cli

    shown = CliRunner().invoke(cli, ["--help"])
    assert shown.exit_code == 0, shown.output
    for heading in (
        "Everyday Commands:",
        "Governance & Provenance:",
        "Automation & Vocabulary:",
        "Cruxible Cloud:",
        "Server, Clients & Admin:",
    ):
        assert heading in shown.output
    assert "Other Commands:" not in shown.output
    assert "schema.py" in shown.output
    listed = {
        line.split()[0]
        for line in shown.output.split("Everyday Commands:", 1)[1].splitlines()
        if line.startswith("  ") and len(line) > 2 and line[2] != " "
    }
    assert listed == set(CLI_COMMANDS)


def test_line_list_cli_renders_text_and_json(monkeypatch: object) -> None:
    """`cruxible line list` delegates to orient(section='lines') cleanly."""
    import json
    from datetime import UTC, datetime

    from click.testing import CliRunner

    from cruxible_client.contracts.operational_reads import OrientLine
    from cruxible_client.contracts.orient import OrientResult
    from cruxible_client.contracts.projection import AcceptedCoordinate
    from cruxible_core.cli.commands import playbill as playbill_cmd
    from cruxible_core.cli.main import cli

    fake_result = OrientResult(
        instance="inst_test",
        coordinate=AcceptedCoordinate(
            git_oid="a" * 40,
            semantic_root="sha256:" + "1" * 64,
            generation_root="sha256:" + "2" * 64,
            compiler_digest="sha256:" + "3" * 64,
        ),
        generation=3,
        proposed_at=datetime(2026, 12, 6, 12, tzinfo=UTC),
        evaluation_time=datetime(2026, 12, 6, 12, tzinfo=UTC),
        section="lines",
        lines=(
            OrientLine(
                line="sec.triage",
                lifecycle="live",
                procedure="sec.triage",
                authority="settle",
                trigger="manual",
                enablement="running",
                due=0,
                waiting=0,
            ),
        ),
    )

    class _StubClient:
        def orient(self, instance_id: str, **kwargs: object) -> OrientResult:
            assert instance_id == "inst_test"
            assert kwargs["section"] == "lines"
            return fake_result

    monkeypatch.setattr(  # type: ignore[attr-defined]
        playbill_cmd,
        "_server_call",
        lambda fn, **_kw: fn(_StubClient(), "inst_test"),
    )
    runner = CliRunner()
    text_res = runner.invoke(cli, ["line", "list"])
    assert text_res.exit_code == 0, text_res.output
    assert "sec.triage" in text_res.output
    assert "settle" in text_res.output

    json_res = runner.invoke(cli, ["line", "list", "--json"])
    assert json_res.exit_code == 0, json_res.output
    payload = json.loads(json_res.output)
    assert payload["lines"][0]["line"] == "sec.triage"
