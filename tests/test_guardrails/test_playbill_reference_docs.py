"""Keep the concise Cruxible references synchronized with served surfaces."""

from __future__ import annotations

import re
import tomllib
from collections import Counter
from pathlib import Path

import click

from cruxible_core import __version__
from cruxible_core.cli.main import CLI_COMMANDS, cli
from cruxible_core.runtime.permissions import TOOL_PERMISSIONS, PermissionMode

ROOT = Path(__file__).resolve().parents[2]
DOCS = ROOT / "docs"


def _leaf_cli_commands(
    command: click.Command,
    prefix: tuple[str, ...] = (),
) -> set[str]:
    if not isinstance(command, click.Group):
        return {"cruxible " + " ".join(prefix)}
    result: set[str] = set()
    for name, child in command.commands.items():
        result.update(_leaf_cli_commands(child, (*prefix, name)))
    return result


def test_cli_reference_names_the_exact_public_groups_and_all_leaf_commands() -> None:
    text = (DOCS / "cli-reference.md").read_text(encoding="utf-8")
    headings = set(
        re.findall(r"[a-z][a-z-]*", " ".join(re.findall(r"^## (.*)$", text, re.MULTILINE)))
    )
    documented_commands = set(re.findall(r"\bcruxible(?: [a-z][a-z-]*)+", text))

    assert {"context", "credential", "mcp", "server", "query", "get"} <= set(CLI_COMMANDS)
    assert "playbill" not in CLI_COMMANDS
    assert set(CLI_COMMANDS) <= headings
    assert _leaf_cli_commands(cli) <= documented_commands


def _documented_mcp_permissions(text: str) -> dict[str, str]:
    return {
        tool: permission
        for tool, permission in re.findall(
            r"^\| `(cruxible_[a-z_]+)` \|.*?\| `([A-Z_]+)` \|$",
            text,
            re.MULTILINE,
        )
    }


def test_mcp_reference_lists_exact_public_tools_and_permissions() -> None:
    text = (DOCS / "mcp-tools.md").read_text(encoding="utf-8")
    documented = _documented_mcp_permissions(text)
    authoritative = {name: tier.name for name, tier in TOOL_PERMISSIONS.items()}

    assert documented == authoritative
    assert set(re.findall(r"\b(\d+)-tool\b", text)) == {str(len(authoritative))}
    assert "private key" in text.lower()
    assert "client-side" in text.lower()


def test_mkdocs_navigation_names_only_live_documents() -> None:
    config = (ROOT / "mkdocs.yml").read_text(encoding="utf-8")
    linked = re.findall(r":\s+([A-Za-z0-9_./-]+\.md)\s*$", config, re.MULTILINE)
    assert linked
    assert all((DOCS / path).is_file() for path in linked)

    removed_products = {
        "agent-operation-guide.md",
        "common-providers.md",
        "config-reference.md",
        "deep-dive.md",
        "design-read-ergonomics.md",
    }
    assert removed_products.isdisjoint(linked)


def test_readme_introduces_the_served_surface() -> None:
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    for command in ("cruxible init", "cruxible orient", "cruxible server start", "cruxible mcp"):
        assert command in text
    for verb in ("`orient`", "`query`", "`get`", "`next`", "`set`", "`write`"):
        assert verb in text
    lowered = text.lower()
    for concept in ("claim", "subject", "procedure", "line", "kit", "principal", "credential"):
        assert concept in lowered
    assert "playbill" not in lowered
    assert "<!-- mcp-name: io.github.cruxible-ai/cruxible-core -->" in text


def test_security_support_tracks_releases_without_a_hardcoded_version() -> None:
    text = (ROOT / "SECURITY.md").read_text(encoding="utf-8")
    support = text.split("## Supported versions\n", 1)[1].split("\n## ", 1)[0]
    assert "latest released minor line" in " ".join(support.split())
    assert not re.search(r"\b[vV]?\d+\.\d+", support), (
        "Keep security support independent of version bumps"
    )


def test_data_and_network_matches_release_and_locked_runtime() -> None:
    text = (DOCS / "data-and-network.md").read_text(encoding="utf-8")
    # A patch keeps the reviewed tag as provenance. A new minor needs a fresh review.
    minor = __version__.rsplit(".", 1)[0]
    assert f"Cruxible {minor}.x" in text
    reviewed = re.search(
        r"\[(\d+\.\d+\.\d+) source\]\(https://github.com/cruxible-ai/cruxible/tree/v\1\)", text
    )
    assert reviewed and reviewed[1].rsplit(".", 1)[0] == minor
    lock = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
    (runtime,) = [p["version"] for p in lock["package"] if p["name"] == "cruxible-provider-runtime"]
    assert re.findall(r"`cruxible-provider-runtime==([^`]+)`", text) == [runtime]


def test_data_and_network_counts_mcp_tools_by_minimum_tier() -> None:
    text = (DOCS / "data-and-network.md").read_text(encoding="utf-8")
    rows = re.findall(r"^\| ([A-Z_]+) \| (\d+) \|", text, re.MULTILINE)
    counts = Counter(TOOL_PERMISSIONS.values())
    assert rows == [(tier.name, str(counts[tier])) for tier in PermissionMode]
