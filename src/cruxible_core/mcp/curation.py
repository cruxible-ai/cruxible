"""Advertised MCP tool curation (permission tiers and optional allowlist)."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass

from cruxible_core.errors import ConfigError
from cruxible_core.runtime.permissions import TOOL_PERMISSIONS, PermissionMode

_LEGACY_DEFAULT_PROFILE = "default"


@dataclass(frozen=True)
class ToolCuration:
    """Narrowing applied to the single 20-tool MCP surface."""

    allowlist: frozenset[str] | None = None

    @property
    def active(self) -> bool:
        return self.allowlist is not None


def _parse_tool_list(raw: str | None) -> frozenset[str] | None:
    if raw is None:
        return None
    names = frozenset(name.strip() for name in raw.split(",") if name.strip())
    if not names:
        raise ConfigError("CRUXIBLE_MCP_TOOLS is set but empty")
    return names


def resolve_tool_curation(
    environ: Mapping[str, str] | None = None,
) -> ToolCuration:
    env = os.environ if environ is None else environ
    raw_profile = env.get("CRUXIBLE_MCP_PROFILE")
    if raw_profile is not None:
        profile = raw_profile.strip().lower()
        if profile == "full":
            raise ConfigError(
                "CRUXIBLE_MCP_PROFILE='full' has been retired: MCP serves a single "
                "20-tool surface (specialized administration and authoring stay on the "
                "CLI and Python SDK). Unset CRUXIBLE_MCP_PROFILE and use "
                "CRUXIBLE_MCP_TOOLS to narrow tools."
            )
        if profile != _LEGACY_DEFAULT_PROFILE:
            raise ConfigError(
                f"Invalid CRUXIBLE_MCP_PROFILE='{profile}'. The profile split has been "
                "retired; unset CRUXIBLE_MCP_PROFILE (or set 'default') and use "
                "CRUXIBLE_MCP_TOOLS to narrow tools."
            )
    allowlist = _parse_tool_list(
        env.get("CRUXIBLE_MCP_TOOLS") or env.get("CRUXIBLE_MCP_TOOL_ALLOWLIST")
    )
    return ToolCuration(allowlist=allowlist)


def advertised_tool_names(
    *,
    mode: PermissionMode,
    registered_tools: set[str],
    curation: ToolCuration,
) -> set[str]:
    permitted = {name for name in registered_tools if mode >= TOOL_PERMISSIONS[name]}
    if curation.allowlist is not None:
        unknown = set(curation.allowlist) - registered_tools
        if unknown:
            raise ConfigError(f"Unknown MCP tools in allowlist: {sorted(unknown)}")
        permitted &= set(curation.allowlist)
    return permitted


def session_tool_names() -> frozenset[str]:
    """The tools this MCP process advertises to its caller, for surface-aware repairs."""

    from cruxible_core.runtime.permissions import get_current_mode

    return frozenset(
        advertised_tool_names(
            mode=get_current_mode(),
            registered_tools=set(TOOL_PERMISSIONS),
            curation=resolve_tool_curation(),
        )
    )
