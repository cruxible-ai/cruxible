"""The MCP Skills extension (SEP-2640, ``io.modelcontextprotocol/skills``) end to end.

Each test drives the real FastMCP server over the in-memory transport the
``mcp`` SDK provides, which runs the same ``Server.run`` the stdio transport
does: the capability declaration, ``skills/list``, ``skills/get`` and the
``skill://`` resources read through ``resources/read``.
"""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, TypeVar

import pytest
from mcp import ClientSession, types
from mcp.shared.exceptions import McpError
from mcp.shared.memory import create_connected_server_and_client_session
from pydantic import BaseModel, ConfigDict

from cruxible_client.contracts.kits import (
    InstalledKit,
    KitArtifact,
    KitArtifactBytes,
    KitBundle,
    KitFileBytes,
    KitManifest,
    KitStatus,
    kit_file_entry,
)
from cruxible_core.agent_skills import CORE_SKILL_NAMES, bundled_skills
from cruxible_core.cli.kit_cache import write_kit_cache
from cruxible_core.mcp import handlers, skills
from cruxible_core.mcp.server import create_server
from cruxible_core.mcp.skills import SKILLS_EXTENSION

T = TypeVar("T")
_INSTALLED_KIT_SKILLS = skills.installed_kit_skills


class _Request(BaseModel):
    method: str
    params: dict[str, Any] | None = None


class _Result(types.Result):
    model_config = ConfigDict(extra="allow")


def _run(body: Callable[[ClientSession], Awaitable[T]]) -> T:
    server = create_server()

    async def exercise() -> T:
        async with create_connected_server_and_client_session(server._mcp_server) as session:
            await session.initialize()
            return await body(session)

    return asyncio.run(exercise())


async def _call(session: ClientSession, method: str, **params: Any) -> dict[str, Any]:
    result = await session.send_request(_Request(method=method, params=params), _Result)  # type: ignore[arg-type]
    return result.model_dump(by_alias=True, exclude_none=True)


@pytest.fixture(autouse=True)
def _no_kit_skills(monkeypatch: pytest.MonkeyPatch) -> None:
    # No daemon in these tests unless one names a kit status.
    monkeypatch.setattr(skills, "installed_kit_skills", lambda: ())


def test_initialize_declares_the_extension_beside_resources() -> None:
    async def body(session: ClientSession) -> types.ServerCapabilities:
        result = await session.send_request(
            types.ClientRequest(
                types.InitializeRequest(
                    params=types.InitializeRequestParams(
                        protocolVersion=types.LATEST_PROTOCOL_VERSION,
                        capabilities=types.ClientCapabilities(),
                        clientInfo=types.Implementation(name="t", version="0"),
                    )
                )
            ),
            types.InitializeResult,
        )
        return result.capabilities

    capabilities = _run(body)
    assert capabilities.resources is not None
    dumped = capabilities.model_dump(exclude_none=True)
    assert dumped["extensions"] == {SKILLS_EXTENSION: {}}


def test_skills_list_returns_complete_manifests_for_the_core_skills() -> None:
    listed = _run(lambda session: _call(session, "skills/list"))
    assert listed["resultType"] == "complete"
    assert listed["cacheScope"] == "public"
    assert isinstance(listed["ttlMs"], int)
    assert "nextCursor" not in listed
    entries = listed["skills"]
    assert [entry["uri"] for entry in entries] == [
        f"skill://{name}/SKILL.md" for name in CORE_SKILL_NAMES
    ]
    for entry, skill in zip(entries, bundled_skills(), strict=True):
        assert entry["frontmatter"] == dict(skill.frontmatter)
        assert entry["uri"].split("/")[-2] == entry["frontmatter"]["name"]
        manifest = {row["uri"]: row for row in entry["resources"]}
        assert entry["uri"] in manifest
        assert len(manifest) == len(skill.files)
        for item in skill.files:
            row = manifest[f"skill://{skill.name}/{item.path}"]
            assert row["digest"] == "sha256:" + hashlib.sha256(item.content).hexdigest()
            assert row["size"] == len(item.content)


def test_skills_get_returns_one_entry_and_refuses_an_unknown_uri() -> None:
    async def body(session: ClientSession) -> tuple[dict[str, Any], McpError]:
        found = await _call(session, "skills/get", uri="skill://review-state/SKILL.md")
        with pytest.raises(McpError) as refused:
            await _call(session, "skills/get", uri="skill://nope/SKILL.md")
        return found, refused.value

    found, refused = _run(body)
    assert found["resultType"] == "complete"
    assert found["skill"]["frontmatter"]["name"] == "review-state"
    assert refused.error.code == types.INVALID_PARAMS


def test_every_manifest_entry_reads_back_with_its_digest_and_size() -> None:
    async def body(session: ClientSession) -> list[tuple[dict[str, Any], bytes, str | None]]:
        listed = await _call(session, "skills/list")
        reads = []
        for entry in listed["skills"]:
            for row in entry["resources"]:
                read = await session.read_resource(row["uri"])
                [content] = read.contents
                assert isinstance(content, types.TextResourceContents)
                reads.append((row, content.text.encode(), content.mimeType))
        return reads

    reads = _run(body)
    assert len(reads) == sum(len(skill.files) for skill in bundled_skills())
    for row, raw, mime in reads:
        assert "sha256:" + hashlib.sha256(raw).hexdigest() == row["digest"]
        assert len(raw) == row["size"]
        assert mime == "text/markdown"


def test_resources_list_names_skill_files_with_skill_metadata() -> None:
    listed = _run(lambda session: session.list_resources())
    by_uri = {str(resource.uri): resource for resource in listed.resources}
    survey = by_uri["skill://survey/SKILL.md"]
    assert survey.name == "survey"
    assert survey.mimeType == "text/markdown"
    assert survey.description == bundled_skills()[0].description
    assert "skill://survey/references/copy-in.md" in by_uri


def test_other_requests_still_reach_the_server() -> None:
    tools = _run(lambda session: session.list_tools())
    assert {"cruxible_orient", "cruxible_next"} <= {tool.name for tool in tools.tools}


# -- kit skills ---------------------------------------------------------------------

KIT_FILES = {
    "README.md": b"# acme\n",
    "skills/acme-triage/SKILL.md": (
        b"---\nname: acme-triage\ndescription: Triage acme accounts.\nlicense: Apache-2.0\n---\n"
        b"\n# Triage\n\nSee references/flow.md.\n"
    ),
    "skills/acme-triage/references/flow.md": b"flow\n",
    "skills/broken/SKILL.md": b"no frontmatter\n",
}
ARTIFACT = "claim-types/acme.account/seats.json"


def _kit_bundle() -> KitBundle:
    entries = tuple(kit_file_entry(path, content) for path, content in sorted(KIT_FILES.items()))
    manifest = KitManifest(
        kit_id="acme",
        version="1.0.0",
        owns=("acme.",),
        artifacts=(KitArtifact(path=ARTIFACT, artifact_digest="sha256:" + "a" * 64),),
        files=entries,
    )
    return KitBundle(
        manifest=manifest,
        artifacts=(KitArtifactBytes.of(ARTIFACT, b'{"x": 1}\n'),),
        files=tuple(KitFileBytes.of(path, content) for path, content in sorted(KIT_FILES.items())),
    )


@pytest.fixture
def installed_kit(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> InstalledKit:
    """An instance with kit ``acme`` installed and its verified files cached."""

    bundle = _kit_bundle()
    monkeypatch.setenv("CRUXIBLE_KIT_CACHE_DIR", str(tmp_path / "kit-files"))
    write_kit_cache(bundle)
    kit = InstalledKit(
        kit_id="acme",
        version="1.0.0",
        content_digest=bundle.manifest.content_digest,
        source="test",
    )
    monkeypatch.setenv("CRUXIBLE_INSTANCE_ID", "inst_skills")
    monkeypatch.setenv("CRUXIBLE_SERVER_SOCKET", str(tmp_path / "daemon.sock"))

    def fake_daemon_call(call: Any, *, operation_name: str) -> Any:
        assert operation_name == "skills/list"
        return KitStatus(kits=(kit,))

    monkeypatch.setattr(handlers, "_daemon_call", fake_daemon_call)
    skills._kit_skill_cache.clear()
    monkeypatch.setattr(skills, "installed_kit_skills", _INSTALLED_KIT_SKILLS)
    return kit


def test_installed_kit_skills_are_served_under_their_kit(installed_kit: InstalledKit) -> None:
    async def body(session: ClientSession) -> tuple[dict[str, Any], dict[str, Any], str]:
        listed = await _call(session, "skills/list")
        got = await _call(session, "skills/get", uri="skill://kits/acme/acme-triage/SKILL.md")
        read = await session.read_resource("skill://kits/acme/acme-triage/references/flow.md")
        [content] = read.contents
        assert isinstance(content, types.TextResourceContents)
        return listed, got, content.text

    listed, got, flow = _run(body)
    kit_entries = [entry for entry in listed["skills"] if entry["uri"].startswith("skill://kits/")]
    # The skill whose SKILL.md has no frontmatter is left out; the rest still serve.
    assert [entry["uri"] for entry in kit_entries] == ["skill://kits/acme/acme-triage/SKILL.md"]
    [entry] = kit_entries
    assert entry["frontmatter"] == {
        "name": "acme-triage",
        "description": "Triage acme accounts.",
        "license": "Apache-2.0",
    }
    assert {row["uri"] for row in entry["resources"]} == {
        "skill://kits/acme/acme-triage/SKILL.md",
        "skill://kits/acme/acme-triage/references/flow.md",
    }
    assert listed["cacheScope"] == "private"
    assert got["skill"] == entry
    assert flow == "flow\n"
    assert len(listed["skills"]) == len(CORE_SKILL_NAMES) + 1


def test_kit_skills_without_a_daemon_leave_the_core_skills(
    installed_kit: InstalledKit, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unreachable(call: Any, *, operation_name: str) -> Any:
        raise OSError("no daemon")

    monkeypatch.setattr(handlers, "_daemon_call", unreachable)
    listed = _run(lambda session: _call(session, "skills/list"))
    assert [entry["frontmatter"]["name"] for entry in listed["skills"]] == list(CORE_SKILL_NAMES)
    assert listed["cacheScope"] == "public"


def test_kit_skills_never_start_a_daemon(
    installed_kit: InstalledKit, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("CRUXIBLE_SERVER_SOCKET")
    from cruxible_core.mcp import daemon

    monkeypatch.setattr(daemon, "configured_daemon_target", lambda environ=None: None)
    monkeypatch.setattr(daemon, "answering_default_socket", lambda environ=None: None)

    def must_not_call(call: Any, *, operation_name: str) -> Any:
        raise AssertionError("listing kit skills must not reach for a daemon")

    monkeypatch.setattr(handlers, "_daemon_call", must_not_call)
    assert skills.installed_kit_skills() == ()


def test_the_stdio_server_answers_skills_list_and_reads_a_skill(tmp_path: Path) -> None:
    """The real ``cruxible-mcp`` process over stdio, with no daemon and no instance."""

    import os
    import sys

    from mcp import StdioServerParameters
    from mcp.client.stdio import stdio_client

    root = Path(__file__).resolve().parents[2]
    env = {
        **{key: value for key, value in os.environ.items() if not key.startswith("CRUXIBLE_")},
        "HOME": str(tmp_path),
        "XDG_CONFIG_HOME": str(tmp_path / "config"),
        "CRUXIBLE_STATE_ROOT": str(tmp_path / "state"),
        "CRUXIBLE_MCP_WORKSPACE_ROOT": str(tmp_path),
        "PYTHONPATH": os.pathsep.join(
            (str(root / "src"), str(root / "packages/cruxible-client/src"))
        ),
    }

    async def exercise() -> tuple[dict[str, Any], dict[str, Any], str]:
        parameters = StdioServerParameters(
            command=sys.executable, args=["-m", "cruxible_core.mcp"], env=env, cwd=tmp_path
        )
        async with stdio_client(parameters) as (read, write):
            async with ClientSession(read, write) as session:
                init = await session.initialize()
                listed = await _call(session, "skills/list")
                read_back = await session.read_resource("skill://survey/SKILL.md")
                [content] = read_back.contents
                assert isinstance(content, types.TextResourceContents)
                return init.capabilities.model_dump(exclude_none=True), listed, content.text

    capabilities, listed, survey = asyncio.run(exercise())
    assert capabilities["extensions"] == {SKILLS_EXTENSION: {}}
    assert [entry["frontmatter"]["name"] for entry in listed["skills"]] == list(CORE_SKILL_NAMES)
    assert survey.encode() == bundled_skills()[0].files[0].content
