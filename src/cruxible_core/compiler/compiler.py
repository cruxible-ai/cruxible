"""The Cruxible compiler coordinates this release installs, and its registries.

A new instance records the current coordinate at genesis and every accepted
generation carries one. This release installs two: the current revision, and
the revision 0.5.x released (73, ``retiring-query-traversal``), kept only as the
source of the governed upgrade edge to the current one (``compiler/upgrades.py``).
An instance whose head is still on revision 73 is served under revision 73's
laws: what revision 74 newly admits (``based-on`` Claim pins, an observation
settle grant carried across a pure provider build move) refuses there until the
upgrade is activated. Accepted state under any other coordinate is refused
(``ReseedRequired``): an earlier build's coordinates are not replayed, and a
later one needs the release that installs it.
"""

from __future__ import annotations

from types import MappingProxyType

from cruxible_client.contracts.canonical import canonical_digest
from cruxible_client.contracts.errors import ReseedRequired
from cruxible_client.contracts.projection_extensions import (
    ProjectionExtensionRegistry,
    current_extension_registry,
)
from cruxible_client.contracts.types import CompilerCoordinate
from cruxible_core.compiler.projection_artifacts import ARTIFACT_KINDS
from cruxible_core.proposals.candidate_cards import CARD_RENDERER_DIGEST


def _coordinate(semantic_revision: int, revision_name: str) -> CompilerCoordinate:
    """One coordinate from its exact preimage; the preimage of a shipped one never changes."""

    return CompilerCoordinate(
        rule_digest="sha256:"
        + canonical_digest(
            "playbill-compiler-v1",
            {
                "implementation": "python-reference",
                "schema_version": 1,
                "projection_content": "claims-procedures-runtime-v1",
                "semantic_revision": semantic_revision,
                "candidate_card_renderer_digest": CARD_RENDERER_DIGEST,
                "revision_name": revision_name,
            },
        )
    )


#: Revision 73, the coordinate 0.5.0 and 0.5.1 record. Installed only as the
#: upgrade source: its instances are served, and move forward by upgrade.
COMPILER_REVISION_73 = _coordinate(73, "retiring-query-traversal")
COMPILER_REVISION_73_NAME = "retiring-query-traversal"

#: Revision 74, the coordinate 0.6.x records. Installed as an upgrade source:
#: its instances are served under revision 74's laws and move forward to 75 by upgrade.
COMPILER_REVISION_74 = _coordinate(74, "based-on-observation-carry")
COMPILER_REVISION_74_NAME = "based-on-observation-carry"

#: Revision 75, the coordinate admitting provider operation secret slots
#: (``cruxible-provider-v7``) and Line secret bindings (``cruxible-line-v9``).
COMPILER_REVISION_75 = _coordinate(75, "provider-credentials")
COMPILER_REVISION_75_NAME = "provider-credentials"

#: Revision 76, the coordinate admitting governed evidence source registrations
#: (``sources/<source_id>.json``, ``cruxible-source-v1``) and static
#: universal-CAS snapshot evidence.
COMPILER_REVISION_76 = _coordinate(76, "source-registry")
COMPILER_REVISION_76_NAME = "source-registry"

#: The coordinate this release writes at genesis. Revision 77 admits atomic
#: grouped-target Claims terminals (``graph_format=9``) preserving graph rule R5.
CURRENT_COMPILER = _coordinate(77, "grouped-claims-terminal")
#: Display label only; the digest is the authority.
CURRENT_COMPILER_REVISION = "grouped-claims-terminal"

#: Every coordinate this release serves, with its display label.
INSTALLED_COMPILERS = MappingProxyType(
    {
        COMPILER_REVISION_73: COMPILER_REVISION_73_NAME,
        COMPILER_REVISION_74: COMPILER_REVISION_74_NAME,
        COMPILER_REVISION_75: COMPILER_REVISION_75_NAME,
        COMPILER_REVISION_76: COMPILER_REVISION_76_NAME,
        CURRENT_COMPILER: CURRENT_COMPILER_REVISION,
    }
)

#: The deterministic projection registry the installed compilers run.
PROJECTION_REGISTRY: ProjectionExtensionRegistry = current_extension_registry()


def current_compiler_coordinate() -> CompilerCoordinate:
    return CURRENT_COMPILER


def compiler_revision_label(compiler: CompilerCoordinate) -> str | None:
    """The display label of an installed compiler, or None for one this release lacks."""

    return INSTALLED_COMPILERS.get(compiler)


def require_installed_compiler(compiler: CompilerCoordinate) -> None:
    """Refuse accepted state no compiler of this release interprets."""

    if compiler not in INSTALLED_COMPILERS:
        raise ReseedRequired(compiler_digest=compiler.rule_digest)


def admits_revision_74(compiler: CompilerCoordinate) -> bool:
    """Whether laws new in revision 74 judge under ``compiler``.

    A head still on revision 73 is judged exactly as a 0.5.x daemon judges it,
    so its generations replay on either release.
    """

    return compiler != COMPILER_REVISION_73


def admits_revision_75(compiler: CompilerCoordinate) -> bool:
    """Whether laws new in revision 75 (provider & Line secret slots) judge under ``compiler``."""

    return compiler not in {COMPILER_REVISION_73, COMPILER_REVISION_74}


def admits_revision_76(compiler: CompilerCoordinate) -> bool:
    """Whether laws new in revision 76 (governed source registry) judge under ``compiler``."""

    return compiler not in {COMPILER_REVISION_73, COMPILER_REVISION_74, COMPILER_REVISION_75}


def admits_revision_77(compiler: CompilerCoordinate) -> bool:
    """Whether laws new in revision 77 (grouped-target Claims terminal) judge under ``compiler``."""

    return compiler not in {
        COMPILER_REVISION_73,
        COMPILER_REVISION_74,
        COMPILER_REVISION_75,
        COMPILER_REVISION_76,
    }


__all__ = [
    "ARTIFACT_KINDS",
    "COMPILER_REVISION_73",
    "COMPILER_REVISION_73_NAME",
    "COMPILER_REVISION_74",
    "COMPILER_REVISION_74_NAME",
    "COMPILER_REVISION_75",
    "COMPILER_REVISION_75_NAME",
    "COMPILER_REVISION_76",
    "COMPILER_REVISION_76_NAME",
    "CURRENT_COMPILER",
    "CURRENT_COMPILER_REVISION",
    "INSTALLED_COMPILERS",
    "PROJECTION_REGISTRY",
    "admits_revision_74",
    "admits_revision_75",
    "admits_revision_76",
    "admits_revision_77",
    "compiler_revision_label",
    "current_compiler_coordinate",
    "require_installed_compiler",
]
