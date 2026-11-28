"""The MCP Skills extension (SEP-2640, ``io.modelcontextprotocol/skills``).

The server declares the extension under ``capabilities.extensions`` beside
``resources``, answers ``skills/list`` and ``skills/get`` with complete
manifests (every file's ``sha256:`` digest and size), and serves each skill
file as a ``skill://`` resource through ``resources/read``:

- the five core skills this release ships (`cruxible_core.agent_skills`), at
  ``skill://<name>/<file>``;
- the agent skills of each kit installed in the configured instance, read from
  the client's verified kit cache (`cruxible_core.cli.kit_cache`), at
  ``skill://kits/<kit>/<name>/<file>``.

Kit skills need a daemon that already answers (one configured, or the default
socket): listing never starts one, and a daemon that is absent, a missing cache
entry or an unreadable skill leaves only that skill out. ``resources/directory/read``
is not implemented, so ``directoryRead`` is not declared.

The ``mcp`` Python SDK (1.x) validates incoming requests against a closed union,
so the two extension methods are answered before that validation: the server's
``run`` reads the transport through a filter that replies to ``skills/list`` and
``skills/get`` itself and forwards every other message unchanged.
"""

from __future__ import annotations

import mimetypes
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

import anyio
import structlog
from mcp import types as mcp_types
from mcp.server.lowlevel.helper_types import ReadResourceContents
from mcp.shared.message import SessionMessage
from pydantic import AnyUrl

from cruxible_core.agent_skills import (
    SKILL_FILE,
    AgentSkill,
    SkillBundleError,
    SkillFile,
    bundled_skills,
    skill_from_files,
)

if TYPE_CHECKING:
    from mcp.server.fastmcp import FastMCP

    from cruxible_client.contracts.kits import InstalledKit

SKILLS_EXTENSION = "io.modelcontextprotocol/skills"
SKILL_SCHEME = "skill://"
LIST_METHOD = "skills/list"
GET_METHOD = "skills/get"
#: Freshness hint for listings and entries: core skills change only with the
#: package; kit skills with a kit install.
SKILLS_TTL_MS = 60_000
_KIT_PREFIX = "kits"

_log = structlog.get_logger(__name__)


@dataclass(frozen=True)
class ServedSkill:
    """A skill and the ``skill://`` path it is served under."""

    path: str
    skill: AgentSkill
    origin: Literal["core", "kit"]

    @property
    def uri(self) -> str:
        return f"{SKILL_SCHEME}{self.path}/{SKILL_FILE}"

    def file_uri(self, item: SkillFile) -> str:
        return f"{SKILL_SCHEME}{self.path}/{item.path}"

    def entry(self) -> dict[str, Any]:
        """The extension's ``Skill`` entry: verbatim frontmatter and a complete manifest."""

        return {
            "uri": self.uri,
            "frontmatter": dict(self.skill.frontmatter),
            "resources": [
                {"uri": self.file_uri(item), "digest": item.digest, "size": item.size}
                for item in self.skill.files
            ],
            "_meta": {"io.modelcontextprotocol.skills/origin": self.origin},
        }


def core_served_skills() -> tuple[ServedSkill, ...]:
    return tuple(ServedSkill(skill.name, skill, "core") for skill in bundled_skills())


#: Kit skills already read, by (kit id, cache digest): an installed release's
#: verified files never change, so each is read and hashed once per process.
_kit_skill_cache: dict[tuple[str, str], tuple[AgentSkill, ...]] = {}


def _kit_release_skills(kit: InstalledKit) -> tuple[AgentSkill, ...]:
    from cruxible_core.cli.kit_cache import installed_cache_key, load_installed_kit

    key = (kit.kit_id, installed_cache_key(kit))
    cached = _kit_skill_cache.get(key)
    if cached is not None:
        return cached
    copy = load_installed_kit(kit, offline=True)
    grouped: dict[str, list[SkillFile]] = {}
    for item in copy.manifest.files:
        if item.skill is None:
            continue
        inside = item.path.split("/", 2)[2]
        grouped.setdefault(item.skill, []).append(SkillFile(inside, copy.verified_bytes(item.path)))
    skills: list[AgentSkill] = []
    for name, files in sorted(grouped.items()):
        try:
            skills.append(
                skill_from_files(files, where=f"kit {kit.kit_id} skills/{name}", expected_name=name)
            )
        except SkillBundleError as exc:
            _log.warning("kit skill not served", kit=kit.kit_id, skill=name, reason=str(exc))
    found = tuple(skills)
    _kit_skill_cache[key] = found
    return found


def installed_kit_skills() -> tuple[ServedSkill, ...]:
    """The agent skills of every kit installed in the configured instance.

    Empty when no daemon answers already, no instance is configured, or the
    kit status read fails; a kit whose verified cache copy is missing or damaged
    is left out alone. Never starts a daemon.
    """

    from cruxible_core.mcp.daemon import answering_default_socket, configured_daemon_target
    from cruxible_core.mcp.target import configured_instance_id

    try:
        instance_id = configured_instance_id()
        if instance_id is None:
            return ()
        if configured_daemon_target() is None and answering_default_socket() is None:
            return ()
        from cruxible_core.mcp.handlers import _daemon_call

        status = _daemon_call(
            lambda client: client.kit_status(instance_id), operation_name=LIST_METHOD
        )
    except Exception as exc:  # noqa: BLE001 - kit skills are optional; core skills still serve
        _log.debug("kit skills unavailable", reason=str(exc))
        return ()
    served: list[ServedSkill] = []
    for kit in status.kits:
        try:
            skills = _kit_release_skills(kit)
        except Exception as exc:  # noqa: BLE001 - one kit's cache never hides the rest
            _log.debug("kit skills unavailable", kit=kit.kit_id, reason=str(exc))
            continue
        served.extend(
            ServedSkill(f"{_KIT_PREFIX}/{kit.kit_id}/{skill.name}", skill, "kit")
            for skill in skills
        )
    return tuple(served)


KitSkillSource = Callable[[], Sequence[ServedSkill]]


class SkillCatalog:
    """The skills this server serves: core skills, then installed kit skills."""

    def __init__(self, kit_skills: KitSkillSource | None = None) -> None:
        self._kit_skills = kit_skills

    def skills(self) -> tuple[ServedSkill, ...]:
        kit_skills = self._kit_skills or installed_kit_skills
        return (*core_served_skills(), *kit_skills())

    def skill(self, uri: str) -> ServedSkill | None:
        if not uri.startswith(SKILL_SCHEME) or not uri.endswith(f"/{SKILL_FILE}"):
            return None
        core = {served.uri: served for served in core_served_skills()}
        if uri in core:
            return core[uri]
        return next((served for served in self.skills() if served.uri == uri), None)

    def read(self, uri: str) -> tuple[ServedSkill, SkillFile] | None:
        if not uri.startswith(SKILL_SCHEME):
            return None
        candidates: Iterable[ServedSkill] = core_served_skills()
        if uri.startswith(f"{SKILL_SCHEME}{_KIT_PREFIX}/"):
            candidates = self.skills()
        for served in candidates:
            prefix = f"{SKILL_SCHEME}{served.path}/"
            if uri.startswith(prefix):
                item = served.skill.file(uri.removeprefix(prefix))
                if item is not None:
                    return served, item
        return None


def _mime_type(path: str) -> str:
    if path.endswith(".md"):
        return "text/markdown"
    guessed, _ = mimetypes.guess_type(path)
    return guessed or "application/octet-stream"


def skill_resources(catalog: SkillCatalog) -> list[mcp_types.Resource]:
    """Every skill file as a resource; a ``SKILL.md`` carries the skill's name and
    description."""

    resources: list[mcp_types.Resource] = []
    for served in catalog.skills():
        for item in served.skill.files:
            is_skill = item.path == SKILL_FILE
            resources.append(
                mcp_types.Resource(
                    uri=AnyUrl(served.file_uri(item)),
                    name=served.skill.name if is_skill else f"{served.skill.name}/{item.path}",
                    description=served.skill.description if is_skill else None,
                    mimeType=_mime_type(item.path),
                    size=item.size,
                )
            )
    return resources


def _cache_scope(skills: Sequence[ServedSkill]) -> str:
    # Kit skills belong to one instance; the core skills are the same for every
    # install of this release.
    return "private" if any(served.origin == "kit" for served in skills) else "public"


def list_skills_result(catalog: SkillCatalog) -> dict[str, Any]:
    skills = catalog.skills()
    return {
        "resultType": "complete",
        "skills": [served.entry() for served in skills],
        "ttlMs": SKILLS_TTL_MS,
        "cacheScope": _cache_scope(skills),
    }


class SkillNotServed(Exception):
    """``skills/get`` named a URI that is no skill this server serves."""


def get_skill_result(catalog: SkillCatalog, params: Mapping[str, Any] | None) -> dict[str, Any]:
    uri = (params or {}).get("uri")
    if not isinstance(uri, str):
        raise SkillNotServed("skills/get needs params.uri, the URI of a skill's SKILL.md")
    served = catalog.skill(uri)
    if served is None:
        raise SkillNotServed(f"no skill is served at {uri}")
    return {
        "resultType": "complete",
        "skill": served.entry(),
        "ttlMs": SKILLS_TTL_MS,
        "cacheScope": _cache_scope((served,)),
    }


def _answer(
    catalog: SkillCatalog, request: mcp_types.JSONRPCRequest
) -> mcp_types.JSONRPCResponse | mcp_types.JSONRPCError:
    try:
        if request.method == LIST_METHOD:
            result = list_skills_result(catalog)
        else:
            result = get_skill_result(catalog, request.params)
    except SkillNotServed as exc:
        return mcp_types.JSONRPCError(
            jsonrpc="2.0",
            id=request.id,
            error=mcp_types.ErrorData(code=mcp_types.INVALID_PARAMS, message=str(exc)),
        )
    except Exception as exc:  # noqa: BLE001 - a failed read answers, never kills the session
        return mcp_types.JSONRPCError(
            jsonrpc="2.0",
            id=request.id,
            error=mcp_types.ErrorData(code=mcp_types.INTERNAL_ERROR, message=str(exc)),
        )
    return mcp_types.JSONRPCResponse(jsonrpc="2.0", id=request.id, result=result)


RunFn = Callable[..., Awaitable[Any]]


def _skills_filtered_run(original_run: RunFn, catalog: SkillCatalog) -> RunFn:
    """``Server.run`` reading through a filter that answers the extension's methods."""

    async def run(read_stream: Any, write_stream: Any, *args: Any, **kwargs: Any) -> Any:
        forward, filtered = anyio.create_memory_object_stream[SessionMessage | Exception](0)

        async def _reply(request: mcp_types.JSONRPCRequest) -> None:
            reply = await anyio.to_thread.run_sync(_answer, catalog, request)
            try:
                await write_stream.send(SessionMessage(message=mcp_types.JSONRPCMessage(reply)))
            except (anyio.ClosedResourceError, anyio.BrokenResourceError):
                return

        async def pump(group: anyio.abc.TaskGroup) -> None:
            async with forward:
                async for message in read_stream:
                    root = getattr(getattr(message, "message", None), "root", None)
                    if isinstance(root, mcp_types.JSONRPCRequest) and root.method in {
                        LIST_METHOD,
                        GET_METHOD,
                    }:
                        group.start_soon(_reply, root)
                        continue
                    try:
                        await forward.send(message)
                    except (anyio.ClosedResourceError, anyio.BrokenResourceError):
                        return

        async with anyio.create_task_group() as group:
            group.start_soon(pump, group)
            try:
                return await original_run(filtered, write_stream, *args, **kwargs)
            finally:
                group.cancel_scope.cancel()

    return run


def install_skills_extension(server: FastMCP, catalog: SkillCatalog | None = None) -> SkillCatalog:
    """Declare the extension and serve its methods and ``skill://`` resources on ``server``."""

    catalog = catalog or SkillCatalog()
    lowlevel = getattr(server, "_mcp_server")

    original_capabilities = lowlevel.get_capabilities

    def get_capabilities(*args: Any, **kwargs: Any) -> mcp_types.ServerCapabilities:
        capabilities: mcp_types.ServerCapabilities = original_capabilities(*args, **kwargs)
        if capabilities.resources is None:
            capabilities.resources = mcp_types.ResourcesCapability(
                subscribe=False, listChanged=False
            )
        extensions = dict(getattr(capabilities, "extensions", None) or {})
        extensions[SKILLS_EXTENSION] = {}
        setattr(capabilities, "extensions", extensions)
        return capabilities

    lowlevel.get_capabilities = get_capabilities

    async def list_resources() -> list[mcp_types.Resource]:
        listed = list(await server.list_resources())
        listed.extend(await anyio.to_thread.run_sync(skill_resources, catalog))
        return listed

    async def read_resource(uri: AnyUrl) -> Iterable[ReadResourceContents]:
        text = str(uri)
        if text.startswith(SKILL_SCHEME):
            found = await anyio.to_thread.run_sync(catalog.read, text)
            if found is not None:
                _served, item = found
                content: str | bytes
                try:
                    content = item.content.decode("utf-8")
                except UnicodeDecodeError:
                    content = item.content
                return [ReadResourceContents(content=content, mime_type=_mime_type(item.path))]
        return await server.read_resource(uri)

    lowlevel.list_resources()(list_resources)
    lowlevel.read_resource()(read_resource)
    lowlevel.run = _skills_filtered_run(lowlevel.run, catalog)
    return catalog


__all__ = [
    "GET_METHOD",
    "LIST_METHOD",
    "SKILLS_EXTENSION",
    "SKILL_SCHEME",
    "ServedSkill",
    "SkillCatalog",
    "core_served_skills",
    "get_skill_result",
    "install_skills_extension",
    "installed_kit_skills",
    "list_skills_result",
    "skill_resources",
]
