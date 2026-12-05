"""Thin forwarding entry points delegating to ``schema_stub.py`` (``.cruxible/schema.py``).

Retained as the internal module path imported by floor delivery, CLI ``cruxible stub``,
and MCP init after the clean cut replacing legacy ``world.pyi`` with ``schema.py``.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING

from cruxible_client.authoring.floor_apply import write_workspace_file
from cruxible_client.authoring.schema_stub import (
    SCHEMA_HEADER_TAG,
    render_schema_stub,
    render_schema_stub_for,
)
from cruxible_client.contracts.workspace_layout import (
    SCHEMA_PATH,
    ensure_workspace_directory,
)

if TYPE_CHECKING:  # pragma: no cover - typing only
    from cruxible_client.contracts.orient import OrientSubjectKind
    from cruxible_client.contracts.projection import AcceptedCoordinate
    from cruxible_client.transport.http import CruxibleClient

STUB_HEADER_TAG = SCHEMA_HEADER_TAG


def render_world_stub_for(
    client: CruxibleClient,
    instance_id: str,
    *,
    workspace: str | Path,
) -> str:
    """Render the compact ``schema.py`` module for one instance's accepted vocabulary."""

    return render_schema_stub_for(client, instance_id, workspace=workspace)


def stub_vocabulary_digest(rendered: str) -> str | None:
    """The vocabulary digest a rendered stub's header names, or None for no stub."""

    prefix = "# Vocabulary digest: "
    for line in rendered.splitlines()[:4]:
        if line.startswith(prefix):
            return line[len(prefix) :].strip()
    return None


def render_vocabulary_stub(
    claim_type_envelopes: Iterable[Mapping[str, object]],
    *,
    coordinate: AcceptedCoordinate,
    subject_kinds: Iterable[OrientSubjectKind] = (),
) -> str:
    """Render ``schema.py`` from accepted ClaimType envelopes and SubjectKinds."""

    return render_schema_stub(
        claim_type_envelopes,
        subject_kinds=subject_kinds,
        coordinate=coordinate,
    )


def write_world_stub(workspace: Path, rendered: str) -> bool:
    """Write ``schema.py`` to ``.cruxible/schema.py``; return False when unchanged."""

    root = ensure_workspace_directory(Path(workspace).expanduser().resolve())
    return write_workspace_file(root, SCHEMA_PATH, rendered.encode("utf-8"))


__all__ = [
    "STUB_HEADER_TAG",
    "render_vocabulary_stub",
    "render_world_stub_for",
    "stub_vocabulary_digest",
    "write_world_stub",
]
