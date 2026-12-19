"""Guardrails enforcing compiler revision lifecycle, deprecation windows, and compatibility.

Implements the recorded policies:
- dd-no-forced-compiler-upgrade-on-existing-writes-2026-12-07
- dd-compiler-deprecation-window-2-minors-2026-12-07

Five checks:
  (a) Immutable lifecycle ledger and doc lockstep.
  (b) Minimum two-minor deprecation notice window, two-way removal lockstep,
      registry/doc/next notice requirements, and anti-backdating against origin/main.
  (c) Direct upgrade-edge completeness and executed governed upgrades to CURRENT_COMPILER.
  (d) Behavioral non-forcing matrix across every active and deprecated revision.
  (e) Opt-in gating symmetry for capabilities introduced by revisions 74, 75, 76, and 77.
"""

from __future__ import annotations

import re
import subprocess
from collections.abc import Collection, Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import ClassVar, Literal

import pytest
from fastapi.testclient import TestClient
from pydantic import BaseModel, ConfigDict, Field
from tests.support.operation_world import (
    LINE,
    PROCEDURE,
    author_procedure,
    operation,
    operation_build,
    slotted_spec,
    world,
)

from cruxible_client import Cruxible, Subject, TxRefusalError, cite
from cruxible_client.authoring.doc_writes import PRE_SOURCE_REGISTRY_COMPILER_DIGESTS
from cruxible_client.authoring.files import ensure_catalog_entries
from cruxible_client.authoring.signing import LocalEd25519ApprovalSigner
from cruxible_client.contracts.attestations import ApprovalStatement
from cruxible_client.contracts.authoring.inputs import (
    ContractInput,
    lower_authoring_input,
)
from cruxible_client.contracts.authoring.models import (
    LineAuthoringPayload,
    ProcedureAuthoringPayload,
)
from cruxible_client.contracts.errors import WriteRefusalError
from cruxible_client.contracts.procedures.artifacts import parse_procedure, procedure_path
from cruxible_client.contracts.types import CompilerCoordinate
from cruxible_client.contracts.write import FileEvidence
from cruxible_client.transport.http import CruxibleClient
from cruxible_core import __version__
from cruxible_core.authoring.coordinator import AuthoringIntentCoordinator
from cruxible_core.authoring.lowering import (
    AuthoringLoweringError,
    _line_provider_resolver,
    _lower_named_procedure,
    _render_line_member,
    lower_authoring,
)
from cruxible_core.compiler.compiler import (
    COMPILER_REVISION_73,
    COMPILER_REVISION_74,
    COMPILER_REVISION_75,
    COMPILER_REVISION_76,
    COMPILER_REVISION_77,
    COMPILER_REVISION_78,
    CURRENT_COMPILER,
    CURRENT_COMPILER_REVISION,
    INSTALLED_COMPILERS,
    _coordinate,
    admits_revision_75,
)
from cruxible_core.compiler.upgrades import supported_upgrade_targets
from cruxible_core.deprecation import DEPRECATION_REGISTRY, DeprecationNotice
from cruxible_core.governance.keys import (
    generate_client_principal_key,
    public_key_hex_from_private_file,
)
from cruxible_core.proposals.proposals import AuthenticatedActor
from cruxible_core.runtime.permissions import reset_permissions
from cruxible_core.runtime.playbill_manager import get_playbill_manager
from cruxible_core.server.app import create_app
from cruxible_core.server.credentials import reset_runtime_credential_store
from cruxible_core.server.registry import get_registry, reset_registry

REPO_ROOT = Path(__file__).resolve().parents[2]
LEDGER_PATH = Path(__file__).with_name("compiler_revision_lifecycle.json")
UPGRADING_DOC = REPO_ROOT / "docs" / "upgrading.md"
DEPRECATIONS_DOC = REPO_ROOT / "DEPRECATIONS.md"
NEXT_DISCOVERY_SOURCE = REPO_ROOT / "src" / "cruxible_core" / "service" / "discovery" / "next.py"

_SEMVER_RE = re.compile(r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$")
_TAG_SEMVER_RE = re.compile(r"^v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$")
_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_UPGRADE_REFUSAL_RE = re.compile(r"requires_compiler_upgrade")

_SERVED_BY_REVISION: Mapping[int, CompilerCoordinate] = {
    73: COMPILER_REVISION_73,
    74: COMPILER_REVISION_74,
    75: COMPILER_REVISION_75,
    76: COMPILER_REVISION_76,
    77: COMPILER_REVISION_77,
    78: COMPILER_REVISION_78,
    79: CURRENT_COMPILER,
}


class CompilerRevisionEntry(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    revision: int = Field(ge=1)
    name: str = Field(min_length=1)
    digest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    introduced_in: str
    status: Literal["active", "deprecated", "retired"]
    deprecated_in: str | None = None
    removal_version: str | None = None
    decision_id: str | None = None
    security_override_decision: str | None = None


class CompilerRevisionLifecycle(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    entries: tuple[CompilerRevisionEntry, ...]


def _parse_semver(raw: str, *, label: str) -> tuple[int, int, int] | None:
    match = _SEMVER_RE.fullmatch(raw)
    if match is None:
        return None
    return (int(match.group(1)), int(match.group(2)), int(match.group(3)))


def _load_ledger() -> CompilerRevisionLifecycle:
    return CompilerRevisionLifecycle.model_validate_json(LEDGER_PATH.read_bytes())


def _git_shipped_minors() -> set[tuple[int, int]]:
    try:
        proc = subprocess.run(
            ["git", "tag", "--list", "v*"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return set()
    if proc.returncode != 0:
        return set()
    minors: set[tuple[int, int]] = set()
    for line in proc.stdout.splitlines():
        m = _TAG_SEMVER_RE.fullmatch(line.strip())
        if m is not None:
            minors.add((int(m.group(1)), int(m.group(2))))
    return minors


def _default_next_has_deprecation_notice(entry: CompilerRevisionEntry, next_source: str) -> bool:
    """True when next.py surfaces a deprecation notice with removal version for ``entry``."""

    if "compiler_deprecation" not in next_source and "deprecated_compiler" not in next_source:
        return False
    return (
        entry.name in next_source
        or str(entry.revision) in next_source
        or "DEPRECATION_REGISTRY" in next_source
    )


def lifecycle_problems(
    lifecycle: CompilerRevisionLifecycle,
    *,
    installed_compilers: Mapping[str, str],
    current_digest: str,
    current_name: str,
    current_version: str,
    upgrading_doc_text: str,
    deprecation_registry: Sequence[DeprecationNotice],
    deprecations_doc_text: str,
    direct_upgrade_targets: Mapping[str, Collection[str]],
    next_source_text: str,
    shipped_minors: Collection[tuple[int, int]] | None = None,
    verify_preimage: bool = False,
) -> list[str]:
    """Validate rules (a), (b), and static (c) against a lifecycle table.

    Pure function so synthetic unit tests can verify every single policy violation.
    """

    problems: list[str] = []
    cur_ver = _parse_semver(current_version, label="current_version")
    if cur_ver is None:
        return [f"current_version {current_version!r} is not X.Y.Z semver"]

    entries = lifecycle.entries
    if not entries:
        return ["compiler_revision_lifecycle.json must contain at least one entry"]

    revisions = [e.revision for e in entries]
    if revisions != sorted(revisions) or len(set(revisions)) != len(revisions):
        problems.append("lifecycle revisions must be strictly ascending and unique")
    if len({e.name for e in entries}) != len(entries):
        problems.append("lifecycle entry names must be unique")
    if len({e.digest for e in entries}) != len(entries):
        problems.append("lifecycle entry digests must be unique")

    by_digest = {e.digest: e for e in entries}

    # Every served compiler in compiler.py must have an active or deprecated row.
    for digest, label in installed_compilers.items():
        row = by_digest.get(digest)
        if row is None:
            problems.append(
                f"served compiler {label!r} ({digest}) is missing from "
                "compiler_revision_lifecycle.json"
            )
            continue
        if row.name != label:
            problems.append(
                f"revision {row.revision} name {row.name!r} disagrees with "
                f"INSTALLED_COMPILERS label {label!r}"
            )
        if row.status == "retired":
            problems.append(
                f"retired revision {row.revision} ({row.name}) is still served in "
                "INSTALLED_COMPILERS"
            )

    active_rows = [e for e in entries if e.status == "active"]
    if not active_rows:
        problems.append("at least one compiler revision must be active")
    else:
        highest_active = max(active_rows, key=lambda e: e.revision)
        if highest_active.digest != current_digest or highest_active.name != current_name:
            problems.append(
                f"CURRENT_COMPILER ({current_name!r}, {current_digest}) must match highest "
                f"active revision {highest_active.revision} ({highest_active.name!r}, "
                f"{highest_active.digest})"
            )
        if current_name not in upgrading_doc_text or str(highest_active.revision) not in (
            upgrading_doc_text
        ):
            problems.append(
                f"docs/upgrading.md must document CURRENT_COMPILER_REVISION "
                f"{current_name!r} (revision {highest_active.revision})"
            )

    for entry in entries:
        if not _DIGEST_RE.fullmatch(entry.digest):
            problems.append(f"revision {entry.revision} has malformed digest {entry.digest!r}")
        if verify_preimage and entry.status in {"active", "deprecated"}:
            computed = _coordinate(entry.revision, entry.name).rule_digest
            if computed != entry.digest:
                problems.append(
                    f"revision {entry.revision} ({entry.name}) digest {entry.digest} "
                    f"does not match _coordinate() digest {computed}"
                )

        intro_ver = _parse_semver(entry.introduced_in, label="introduced_in")
        if intro_ver is None:
            problems.append(
                f"revision {entry.revision} has invalid introduced_in {entry.introduced_in!r}"
            )

        has_override = bool(
            entry.security_override_decision and entry.security_override_decision.strip()
        )
        dep_ver: tuple[int, int, int] | None = None
        rem_ver: tuple[int, int, int] | None = None

        if entry.deprecated_in is not None:
            dep_ver = _parse_semver(entry.deprecated_in, label="deprecated_in")
            if dep_ver is None:
                problems.append(
                    f"revision {entry.revision} has invalid deprecated_in {entry.deprecated_in!r}"
                )
            elif intro_ver is not None and dep_ver < intro_ver:
                problems.append(
                    f"revision {entry.revision} deprecated_in {entry.deprecated_in} "
                    f"precedes introduced_in {entry.introduced_in}"
                )

        if entry.removal_version is not None:
            rem_ver = _parse_semver(entry.removal_version, label="removal_version")
            if rem_ver is None:
                problems.append(
                    f"revision {entry.revision} has invalid removal_version "
                    f"{entry.removal_version!r}"
                )

        if entry.status == "active":
            if entry.digest not in installed_compilers:
                problems.append(
                    f"active revision {entry.revision} ({entry.name}) is missing from "
                    "INSTALLED_COMPILERS"
                )
            if entry.deprecated_in is not None or entry.removal_version is not None:
                problems.append(
                    f"active revision {entry.revision} must not set deprecated_in or "
                    "removal_version"
                )
            if entry.digest != current_digest:
                targets = direct_upgrade_targets.get(entry.digest, ())
                if current_digest not in targets:
                    problems.append(
                        f"active revision {entry.revision} ({entry.name}) lacks a direct "
                        f"upgrade edge to CURRENT_COMPILER ({current_name})"
                    )
            continue

        # Validate deprecated and retired notice windows.
        if entry.status == "deprecated":
            if not (entry.decision_id and entry.decision_id.strip()):
                problems.append(
                    f"deprecated revision {entry.revision} ({entry.name}) must specify decision_id"
                )
            if entry.deprecated_in is None:
                problems.append(
                    f"deprecated revision {entry.revision} ({entry.name}) must specify "
                    "deprecated_in"
                )
            if entry.removal_version is None:
                problems.append(
                    f"deprecated revision {entry.revision} ({entry.name}) must specify "
                    "removal_version"
                )
            if entry.digest != current_digest:
                targets = direct_upgrade_targets.get(entry.digest, ())
                if current_digest not in targets:
                    problems.append(
                        f"deprecated revision {entry.revision} ({entry.name}) lacks a direct "
                        f"upgrade edge to CURRENT_COMPILER ({current_name})"
                    )
            # Match DEPRECATION_REGISTRY entry.
            matching_notices = [
                notice
                for notice in deprecation_registry
                if (
                    entry.name in notice.surface
                    or f"compiler revision {entry.revision}" in notice.surface.lower()
                )
            ]
            if not matching_notices:
                problems.append(
                    f"deprecated revision {entry.revision} ({entry.name}) lacks a matching "
                    "DEPRECATION_REGISTRY entry"
                )
            else:
                for notice in matching_notices:
                    if (
                        entry.removal_version is not None
                        and notice.removal_version != entry.removal_version
                    ):
                        problems.append(
                            f"deprecated revision {entry.revision} DEPRECATION_REGISTRY "
                            f"removal_version {notice.removal_version!r} disagrees with "
                            f"lifecycle removal_version {entry.removal_version!r}"
                        )
                    row_prefix = f"| `{notice.surface}` |"
                    doc_rows = [
                        line
                        for line in deprecations_doc_text.splitlines()
                        if line.startswith(row_prefix)
                    ]
                    if len(doc_rows) != 1 or (
                        entry.removal_version is not None
                        and f"| {entry.removal_version} |" not in doc_rows[0]
                    ):
                        problems.append(
                            f"deprecated revision {entry.revision} ({entry.name}) lacks a "
                            f"matching DEPRECATIONS.md row for {notice.surface!r} at "
                            f"removal_version {entry.removal_version!r}"
                        )
            if not _default_next_has_deprecation_notice(entry, next_source_text):
                problems.append(
                    f"deprecated revision {entry.revision} ({entry.name}) lacks a "
                    "deprecation notice path in cruxible next (service/discovery/next.py)"
                )

        if entry.status == "retired":
            if not has_override:
                if entry.deprecated_in is None:
                    problems.append(
                        f"retired revision {entry.revision} ({entry.name}) skipped deprecated "
                        "state (missing deprecated_in without security_override_decision)"
                    )
                if entry.removal_version is None:
                    problems.append(
                        f"retired revision {entry.revision} ({entry.name}) must specify "
                        "removal_version (unless security_override_decision is set)"
                    )
                if not (entry.decision_id and entry.decision_id.strip()):
                    problems.append(
                        f"retired revision {entry.revision} ({entry.name}) must specify "
                        "decision_id (unless security_override_decision is set)"
                    )

        # Notice window rules when both deprecated_in and removal_version are present.
        if dep_ver is not None and rem_ver is not None and not has_override:
            if rem_ver <= dep_ver:
                problems.append(
                    f"revision {entry.revision} removal_version {entry.removal_version} "
                    f"must be greater than deprecated_in {entry.deprecated_in}"
                )
            elif (rem_ver[0], rem_ver[1]) == (dep_ver[0], dep_ver[1]):
                problems.append(
                    f"revision {entry.revision} cannot be removed in a patch release "
                    f"(deprecated_in={entry.deprecated_in}, "
                    f"removal_version={entry.removal_version})"
                )
            elif dep_ver[0] == 0:
                # Pre-1.0: >= 2 minor releases notice (or crossing into 1.0.0+ with notice).
                if rem_ver[0] == 0 and (rem_ver[1] - dep_ver[1]) < 2:
                    problems.append(
                        f"pre-1.0 revision {entry.revision} violates minimum 2-minor notice "
                        f"window (deprecated_in={entry.deprecated_in}, "
                        f"removal_version={entry.removal_version})"
                    )
            else:
                # Post-1.0: removal must cross a major release with >= 2 minor releases notice.
                if rem_ver[0] <= dep_ver[0]:
                    problems.append(
                        f"post-1.0 revision {entry.revision} must wait for a major release "
                        f"(deprecated_in={entry.deprecated_in}, "
                        f"removal_version={entry.removal_version})"
                    )
                elif cur_ver >= rem_ver and rem_ver[1] < 2 and shipped_minors is not None:
                    notice_minors = {
                        pair
                        for pair in shipped_minors
                        if (dep_ver[0], dep_ver[1]) <= pair < (rem_ver[0], rem_ver[1])
                    }
                    if len(notice_minors) < 2:
                        problems.append(
                            f"post-1.0 revision {entry.revision} crossed major boundary with "
                            f"only {len(notice_minors)} minor release(s) of notice "
                            f"(need >= 2): {sorted(notice_minors)}"
                        )

        # Two-way lockstep with current_version.
        if rem_ver is not None:
            if cur_ver < rem_ver:
                if entry.digest not in installed_compilers and not (
                    entry.status == "retired" and has_override
                ):
                    problems.append(
                        f"revision {entry.revision} ({entry.name}) promised removal in "
                        f"{entry.removal_version}, so it must stay served while "
                        f"__version__={current_version}"
                    )
                if entry.status == "retired" and not has_override:
                    problems.append(
                        f"revision {entry.revision} ({entry.name}) cannot be retired while "
                        f"__version__={current_version} < removal_version={entry.removal_version}"
                    )
            else:
                if entry.status != "retired":
                    problems.append(
                        f"revision {entry.revision} ({entry.name}) reached removal_version "
                        f"{entry.removal_version} at __version__={current_version} and must "
                        "be marked retired"
                    )
                if entry.digest in installed_compilers:
                    problems.append(
                        f"revision {entry.revision} ({entry.name}) reached removal_version "
                        f"{entry.removal_version} at __version__={current_version} and must "
                        "be absent from INSTALLED_COMPILERS"
                    )

    return problems


def anti_backdating_problems(
    base: CompilerRevisionLifecycle,
    head: CompilerRevisionLifecycle,
    *,
    base_version: str | None = None,
) -> list[str]:
    """Ensure the lifecycle ledger is append-only and never backdates deprecations."""

    problems: list[str] = []
    head_by_rev = {entry.revision: entry for entry in head.entries}
    parsed_base_ver = (
        _parse_semver(base_version, label="base_version") if base_version is not None else None
    )

    for old in base.entries:
        new = head_by_rev.get(old.revision)
        if new is None:
            problems.append(
                f"revision {old.revision} ({old.name}) was deleted from "
                "compiler_revision_lifecycle.json (ledger is append-only)"
            )
            continue
        if new.name != old.name:
            problems.append(
                f"revision {old.revision} name changed from {old.name!r} to {new.name!r}"
            )
        if new.digest != old.digest:
            problems.append(
                f"revision {old.revision} digest changed from {old.digest} to {new.digest}"
            )
        if new.introduced_in != old.introduced_in:
            problems.append(
                f"revision {old.revision} introduced_in changed from "
                f"{old.introduced_in!r} to {new.introduced_in!r}"
            )

        has_override = bool(
            new.security_override_decision and new.security_override_decision.strip()
        )
        if old.status == "retired" and new.status != "retired":
            problems.append(
                f"retired revision {old.revision} cannot move back to status {new.status!r}"
            )
        if old.status == "active" and new.status == "retired" and not has_override:
            problems.append(
                f"revision {old.revision} jumped directly from active to retired without "
                "security_override_decision"
            )
        if old.deprecated_in is not None:
            if new.deprecated_in is None:
                problems.append(
                    f"revision {old.revision} cleared previously recorded deprecated_in "
                    f"{old.deprecated_in!r}"
                )
            elif new.deprecated_in != old.deprecated_in:
                problems.append(
                    f"revision {old.revision} changed deprecated_in from "
                    f"{old.deprecated_in!r} to {new.deprecated_in!r}"
                )
        elif new.deprecated_in is not None and parsed_base_ver is not None:
            new_dep = _parse_semver(new.deprecated_in, label="deprecated_in")
            if new_dep is not None and new_dep <= parsed_base_ver:
                problems.append(
                    f"revision {old.revision} backdated deprecated_in {new.deprecated_in!r} "
                    f"to or before base release {base_version!r} where it was still active"
                )
        if old.removal_version is not None and new.removal_version is not None and not has_override:
            old_rem = _parse_semver(old.removal_version, label="old removal_version")
            new_rem = _parse_semver(new.removal_version, label="new removal_version")
            if old_rem is not None and new_rem is not None and new_rem < old_rem:
                problems.append(
                    f"revision {old.revision} shortened removal_version from "
                    f"{old.removal_version!r} to {new.removal_version!r} without "
                    "security_override_decision"
                )

    return problems


# ---------------------------------------------------------------------------
# Live repository checks: rules (a), (b), and static (c)
# ---------------------------------------------------------------------------


def test_live_compiler_lifecycle_ledger_policy_and_doc_lockstep() -> None:
    """Rules (a), (b), and static (c) hold for the checked-in lifecycle ledger and docs."""

    ledger = _load_ledger()
    installed = {coord.rule_digest: label for coord, label in INSTALLED_COMPILERS.items()}
    targets = {coord.rule_digest: supported_upgrade_targets(coord) for coord in INSTALLED_COMPILERS}
    problems = lifecycle_problems(
        ledger,
        installed_compilers=installed,
        current_digest=CURRENT_COMPILER.rule_digest,
        current_name=CURRENT_COMPILER_REVISION,
        current_version=__version__,
        upgrading_doc_text=UPGRADING_DOC.read_text(encoding="utf-8"),
        deprecation_registry=DEPRECATION_REGISTRY,
        deprecations_doc_text=DEPRECATIONS_DOC.read_text(encoding="utf-8"),
        direct_upgrade_targets=targets,
        next_source_text=NEXT_DISCOVERY_SOURCE.read_text(encoding="utf-8"),
        shipped_minors=_git_shipped_minors(),
        verify_preimage=True,
    )
    assert not problems, "\n".join(problems)

    # Historical release sections can mention every revision even if the live table drifts.
    section = UPGRADING_DOC.read_text(encoding="utf-8").split("## Installed compilers\n", 1)[1]
    section = section.split("\n## ", 1)[0]
    served = [entry for entry in ledger.entries if entry.digest in installed]
    current = next(entry for entry in served if entry.digest == CURRENT_COMPILER.rule_digest)
    assert f"New instances start on revision {current.revision} (`{current.name}`)" in section
    rows = [line for line in section.splitlines() if re.match(r"^\| \d+", line)]
    assert rows == [f"| {e.revision} | `{e.name}` | {e.status} |" for e in served]

    # Lockstep between client-side PRE_SOURCE_REGISTRY_COMPILER_DIGESTS and ledger rows < 76.
    expected_pre_76 = {
        entry.digest
        for entry in ledger.entries
        if entry.revision < 76 and entry.status in {"active", "deprecated"}
    }
    assert PRE_SOURCE_REGISTRY_COMPILER_DIGESTS == expected_pre_76


def test_live_compiler_lifecycle_anti_backdating_against_origin_main() -> None:
    """Rule (b) anti-backdating check against origin/main when reachable."""

    rel = LEDGER_PATH.relative_to(REPO_ROOT).as_posix()
    proc = subprocess.run(
        ["git", "show", f"origin/main:{rel}"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    if proc.returncode != 0:
        pytest.skip(f"origin/main:{rel} unavailable (pre-merge or shallow clone)")
    base_ledger = CompilerRevisionLifecycle.model_validate_json(proc.stdout)

    base_version: str | None = None
    ver_proc = subprocess.run(
        ["git", "show", "origin/main:src/cruxible_core/__init__.py"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    if ver_proc.returncode == 0:
        m = re.search(r'__version__\s*=\s*"([^"]+)"', ver_proc.stdout)
        if m is not None:
            base_version = m.group(1)

    problems = anti_backdating_problems(
        base_ledger,
        _load_ledger(),
        base_version=base_version,
    )
    assert not problems, "\n".join(problems)


# ---------------------------------------------------------------------------
# Pure synthetic unit tests verifying every rule violation fails
# ---------------------------------------------------------------------------


def _d(hex_char: str) -> str:
    return "sha256:" + (hex_char * 64)


def _synth_entry(
    revision: int,
    name: str,
    hex_char: str,
    *,
    introduced_in: str = "0.5.0",
    status: Literal["active", "deprecated", "retired"] = "active",
    deprecated_in: str | None = None,
    removal_version: str | None = None,
    decision_id: str | None = None,
    security_override_decision: str | None = None,
) -> CompilerRevisionEntry:
    return CompilerRevisionEntry(
        revision=revision,
        name=name,
        digest=_d(hex_char),
        introduced_in=introduced_in,
        status=status,
        deprecated_in=deprecated_in,
        removal_version=removal_version,
        decision_id=decision_id,
        security_override_decision=security_override_decision,
    )


def _run_synth(
    entries: tuple[CompilerRevisionEntry, ...],
    *,
    installed: Mapping[str, str] | None = None,
    current_digest: str | None = None,
    current_name: str | None = None,
    current_version: str = "0.7.1",
    upgrading_doc_text: str | None = None,
    registry: Sequence[DeprecationNotice] = (),
    deprecations_doc_text: str = "",
    targets: Mapping[str, Collection[str]] | None = None,
    next_source_text: str = "compiler_deprecation DEPRECATION_REGISTRY",
    shipped_minors: Collection[tuple[int, int]] | None = None,
) -> list[str]:
    active = [e for e in entries if e.status == "active"]
    top = max(active, key=lambda e: e.revision) if active else entries[-1]
    c_digest = current_digest or top.digest
    c_name = current_name or top.name
    inst = (
        {e.digest: e.name for e in entries if e.status != "retired"}
        if installed is None
        else installed
    )
    upg = (
        f"Current compiler revision {top.revision} ({c_name})."
        if upgrading_doc_text is None
        else upgrading_doc_text
    )
    tgts = (
        {e.digest: (c_digest,) for e in entries if e.digest != c_digest and e.status != "retired"}
        if targets is None
        else targets
    )
    return lifecycle_problems(
        CompilerRevisionLifecycle(entries=entries),
        installed_compilers=inst,
        current_digest=c_digest,
        current_name=c_name,
        current_version=current_version,
        upgrading_doc_text=upg,
        deprecation_registry=registry,
        deprecations_doc_text=deprecations_doc_text,
        direct_upgrade_targets=tgts,
        next_source_text=next_source_text,
        shipped_minors=shipped_minors,
        verify_preimage=False,
    )


def test_synthetic_lifecycle_rule_a_lockstep_violations_fail() -> None:
    r73 = _synth_entry(73, "old-rev", "1")
    r74 = _synth_entry(74, "cur-rev", "2", introduced_in="0.6.0")
    assert _run_synth((r73, r74)) == []

    # Out-of-order revision numbers.
    assert any("ascending" in p for p in _run_synth((r74, r73)))

    # Missing served revision in ledger.
    missing_row = _run_synth((r74,), installed={r73.digest: r73.name, r74.digest: r74.name})
    assert any("missing from compiler_revision_lifecycle.json" in p for p in missing_row)

    # Label mismatch against INSTALLED_COMPILERS.
    bad_label = _run_synth((r73, r74), installed={r73.digest: "wrong", r74.digest: r74.name})
    assert any("disagrees" in p for p in bad_label)

    # CURRENT_COMPILER does not match highest active row.
    wrong_cur = _run_synth((r73, r74), current_digest=r73.digest, current_name=r73.name)
    assert any("CURRENT_COMPILER" in p for p in wrong_cur)

    # docs/upgrading.md missing CURRENT_COMPILER_REVISION.
    stale_doc = _run_synth((r73, r74), upgrading_doc_text="Only mentions revision 73 (old-rev).")
    assert any("docs/upgrading.md" in p for p in stale_doc)

    # Missing direct upgrade edge to CURRENT_COMPILER.
    no_edge = _run_synth((r73, r74), targets={r73.digest: ()})
    assert any("direct upgrade edge" in p for p in no_edge)


def test_synthetic_lifecycle_rule_b_notice_windows_and_two_way_lockstep() -> None:
    r74 = _synth_entry(74, "cur-rev", "2", introduced_in="0.6.0")
    notice_surface = "compiler revision 73 (old-rev)"

    def _reg(rem: str) -> tuple[tuple[DeprecationNotice, ...], str]:
        return (
            (DeprecationNotice(surface=notice_surface, replacement="rev 74", removal_version=rem),),
            f"| `{notice_surface}` | rev 74 | 0.7.0 | {rem} |\n",
        )

    # Valid pre-1.0 two-minor window: 0.7.0 -> 0.9.0.
    reg_09, doc_09 = _reg("0.9.0")
    ok_dep = _synth_entry(
        73,
        "old-rev",
        "1",
        status="deprecated",
        deprecated_in="0.7.0",
        removal_version="0.9.0",
        decision_id="dd-dep-73",
    )
    assert _run_synth((ok_dep, r74), registry=reg_09, deprecations_doc_text=doc_09) == []

    # Patch removal (0.7.0 -> 0.7.2) MUST fail.
    reg_patch, doc_patch = _reg("0.7.2")
    patch_dep = ok_dep.model_copy(update={"removal_version": "0.7.2"})
    assert any(
        "patch release" in p
        for p in _run_synth((patch_dep, r74), registry=reg_patch, deprecations_doc_text=doc_patch)
    )

    # Pre-1.0 one-minor gap (0.7.0 -> 0.8.0) MUST fail.
    reg_08, doc_08 = _reg("0.8.0")
    short_dep = ok_dep.model_copy(update={"removal_version": "0.8.0"})
    assert any(
        "2-minor notice window" in p
        for p in _run_synth((short_dep, r74), registry=reg_08, deprecations_doc_text=doc_08)
    )

    # Pre-1.0 crossing into 1.0.0 with documented notice is allowed.
    reg_10, doc_10 = _reg("1.0.0")
    cross_10 = ok_dep.model_copy(update={"deprecated_in": "0.9.0", "removal_version": "1.0.0"})
    assert (
        _run_synth(
            (cross_10, r74),
            current_version="0.9.0",
            registry=reg_10,
            deprecations_doc_text=doc_10,
        )
        == []
    )

    # Post-1.0 same-major removal (1.0.0 -> 1.3.0) MUST fail.
    reg_13, doc_13 = _reg("1.3.0")
    same_major = ok_dep.model_copy(
        update={"introduced_in": "1.0.0", "deprecated_in": "1.0.0", "removal_version": "1.3.0"}
    )
    assert any(
        "major release" in p
        for p in _run_synth(
            (same_major, r74),
            current_version="1.1.0",
            registry=reg_13,
            deprecations_doc_text=doc_13,
        )
    )

    # Post-1.0 major bump with only 1 shipped minor of notice fails at removal version.
    post_retired = _synth_entry(
        73,
        "old-rev",
        "1",
        introduced_in="1.0.0",
        status="retired",
        deprecated_in="1.2.0",
        removal_version="2.0.0",
        decision_id="dd-dep-73",
    )
    assert any(
        "only 1 minor release(s)" in p
        for p in _run_synth(
            (post_retired, r74),
            current_version="2.0.0",
            installed={r74.digest: r74.name},
            shipped_minors={(1, 2)},
        )
    )
    assert (
        _run_synth(
            (post_retired, r74),
            current_version="2.0.0",
            installed={r74.digest: r74.name},
            shipped_minors={(1, 2), (1, 3)},
        )
        == []
    )

    # Skipping deprecated state without security_override_decision fails; with override passes.
    skipped = _synth_entry(73, "old-rev", "1", status="retired")
    assert any(
        "skipped deprecated" in p
        for p in _run_synth((skipped, r74), installed={r74.digest: r74.name})
    )
    skipped_override = skipped.model_copy(update={"security_override_decision": "dd-sec-override"})
    assert _run_synth((skipped_override, r74), installed={r74.digest: r74.name}) == []

    # Two-way lockstep: dropped before removal_version fails.
    dropped_early = _run_synth(
        (ok_dep, r74),
        current_version="0.8.0",
        installed={r74.digest: r74.name},
        registry=reg_09,
        deprecations_doc_text=doc_09,
    )
    assert any("must stay served" in p for p in dropped_early)

    # Two-way lockstep: still deprecated/served at removal_version fails.
    kept_late = _run_synth(
        (ok_dep, r74),
        current_version="0.9.0",
        installed={ok_dep.digest: ok_dep.name, r74.digest: r74.name},
        registry=reg_09,
        deprecations_doc_text=doc_09,
    )
    assert any("must be marked retired" in p for p in kept_late)
    assert any("must be absent from INSTALLED_COMPILERS" in p for p in kept_late)

    # Missing decision_id, registry entry, DEPRECATIONS.md row, and next notice path each fail.
    no_dec = ok_dep.model_copy(update={"decision_id": None})
    assert any(
        "decision_id" in p
        for p in _run_synth((no_dec, r74), registry=reg_09, deprecations_doc_text=doc_09)
    )
    assert any("DEPRECATION_REGISTRY" in p for p in _run_synth((ok_dep, r74)))
    assert any(
        "DEPRECATIONS.md" in p
        for p in _run_synth((ok_dep, r74), registry=reg_09, deprecations_doc_text="")
    )
    assert any(
        "cruxible next" in p
        for p in _run_synth(
            (ok_dep, r74),
            registry=reg_09,
            deprecations_doc_text=doc_09,
            next_source_text="def _compiler_health(): pass",
        )
    )


def test_synthetic_anti_backdating_violations_fail() -> None:
    base = CompilerRevisionLifecycle(
        entries=(
            _synth_entry(73, "old-rev", "1", introduced_in="0.5.0", status="active"),
            _synth_entry(
                74,
                "dep-rev",
                "2",
                introduced_in="0.6.0",
                status="deprecated",
                deprecated_in="0.7.0",
                removal_version="0.9.0",
                decision_id="dd-74",
            ),
            _synth_entry(
                75,
                "ret-rev",
                "3",
                introduced_in="0.4.0",
                status="retired",
                deprecated_in="0.5.0",
                removal_version="0.7.0",
                decision_id="dd-75",
            ),
        )
    )
    assert anti_backdating_problems(base, base, base_version="0.7.0") == []

    # Deleting a row fails.
    deleted = CompilerRevisionLifecycle(entries=base.entries[1:])
    assert any("deleted" in p for p in anti_backdating_problems(base, deleted))

    # Changing digest or introduced_in fails.
    mut_digest = CompilerRevisionLifecycle(
        entries=(base.entries[0].model_copy(update={"digest": _d("f")}), *base.entries[1:])
    )
    assert any("digest changed" in p for p in anti_backdating_problems(base, mut_digest))
    mut_intro = CompilerRevisionLifecycle(
        entries=(base.entries[0].model_copy(update={"introduced_in": "0.4.0"}), *base.entries[1:])
    )
    assert any("introduced_in changed" in p for p in anti_backdating_problems(base, mut_intro))

    # Backdating deprecated_in on an already-deprecated row fails.
    backdated_existing = CompilerRevisionLifecycle(
        entries=(
            base.entries[0],
            base.entries[1].model_copy(update={"deprecated_in": "0.6.0"}),
            base.entries[2],
        )
    )
    assert any(
        "changed deprecated_in" in p for p in anti_backdating_problems(base, backdated_existing)
    )

    # Backdating a newly deprecated row to or before base_version fails.
    backdated_new = CompilerRevisionLifecycle(
        entries=(
            base.entries[0].model_copy(
                update={
                    "status": "deprecated",
                    "deprecated_in": "0.7.0",
                    "removal_version": "0.9.0",
                    "decision_id": "dd-73",
                }
            ),
            *base.entries[1:],
        )
    )
    assert any(
        "backdated deprecated_in" in p
        for p in anti_backdating_problems(base, backdated_new, base_version="0.7.0")
    )

    # Shortening removal_version without override fails.
    shortened = CompilerRevisionLifecycle(
        entries=(
            base.entries[0],
            base.entries[1].model_copy(update={"removal_version": "0.8.0"}),
            base.entries[2],
        )
    )
    assert any("shortened removal_version" in p for p in anti_backdating_problems(base, shortened))

    # Direct active -> retired without override fails; with override passes.
    jumped = CompilerRevisionLifecycle(
        entries=(base.entries[0].model_copy(update={"status": "retired"}), *base.entries[1:])
    )
    assert any("active to retired" in p for p in anti_backdating_problems(base, jumped))
    jumped_ok = CompilerRevisionLifecycle(
        entries=(
            base.entries[0].model_copy(
                update={"status": "retired", "security_override_decision": "dd-sec"}
            ),
            *base.entries[1:],
        )
    )
    assert anti_backdating_problems(base, jumped_ok) == []

    # Reviving a retired row fails.
    revived = CompilerRevisionLifecycle(
        entries=(*base.entries[:2], base.entries[2].model_copy(update={"status": "active"}))
    )
    assert any("cannot move back" in p for p in anti_backdating_problems(base, revived))


# ---------------------------------------------------------------------------
# Rules (c), (d), and (e): runtime HTTP compatibility, upgrades, and gating
# ---------------------------------------------------------------------------


class _Widget(Subject):
    kind: ClassVar[str] = "guard.widget"
    title: str
    status: str = "open"
    tags: list[str] = []


def _served_revision_entries() -> list[CompilerRevisionEntry]:
    return [e for e in _load_ledger().entries if e.status in {"active", "deprecated"}]


@contextmanager
def _seeded_http_instance(
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    compiler: CompilerCoordinate,
    *,
    instance_id: str,
) -> Iterator[tuple[Cruxible, str, Path, Path]]:
    state = root / "server-state"
    workspace = root / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("CRUXIBLE_STATE_ROOT", str(state))
    monkeypatch.delenv("CRUXIBLE_SERVER_AUTH", raising=False)
    monkeypatch.delenv("CRUXIBLE_SERVER_TOKEN", raising=False)
    reset_permissions()
    reset_registry()
    reset_runtime_credential_store()
    get_playbill_manager().clear()
    registered = get_registry().create_governed_instance_with_id(instance_id)
    managed = Path(registered.record.location)
    owner = generate_client_principal_key(
        root / "owner-custody",
        principal_id="operator",
        kind="ordinary",
        forbidden_roots=(managed,),
    )
    reviewer = generate_client_principal_key(
        root / "reviewer-custody",
        principal_id="reviewer",
        kind="ordinary",
        forbidden_roots=(managed,),
    )
    with TestClient(create_app()) as client:
        with monkeypatch.context() as patch:
            patch.setattr(
                "cruxible_core.runtime.instance.current_compiler_coordinate",
                lambda: compiler,
            )
            init_resp = client.post(
                f"/api/v1/{instance_id}/init",
                json={
                    "require_independent_approval": False,
                    "principals": [
                        owner.principal.model_dump(mode="json"),
                        reviewer.principal.model_dump(mode="json"),
                    ],
                },
            )
            assert init_resp.status_code == 200, init_resp.text
        transport = CruxibleClient(base_url="http://testserver")
        transport._client._client = client  # type: ignore[attr-defined]  # noqa: SLF001
        cx = Cruxible._from_client(  # noqa: SLF001
            transport,
            instance_id=instance_id,
            workspace=workspace,
            clock=lambda: datetime(2026, 12, 7, 12, tzinfo=UTC),
        )
        assert transport.head(instance_id).coordinate.compiler_digest == compiler.rule_digest
        yield cx, instance_id, workspace, reviewer.private_key_path
    get_playbill_manager().clear()
    reset_runtime_credential_store()
    reset_registry()
    reset_permissions()


def _sign_and_activate(
    transport: CruxibleClient,
    instance_id: str,
    proposal_id: str,
    signer_key: Path,
    *,
    workspace: Path | None = None,
) -> None:
    signer = LocalEd25519ApprovalSigner.open(
        signer_id="reviewer",
        private_key_path=signer_key,
        expected_public_key=public_key_hex_from_private_file(signer_key),
        forbidden_roots=(),
    )
    transport.approve_proposal(
        instance_id,
        proposal_id,
        signer_id="reviewer",
        signer=lambda stmt: signer.sign(ApprovalStatement.model_validate(stmt)).model_dump(
            mode="json"
        ),
        hold=True,
        workspace=workspace,
    )
    transport.activate_proposal(instance_id, proposal_id)


@pytest.mark.parametrize(
    "entry",
    _served_revision_entries(),
    ids=lambda e: f"rev{e.revision}-{e.name}",
)
def test_behavioral_non_forcing_matrix_and_direct_upgrade_to_current(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    entry: CompilerRevisionEntry,
) -> None:
    """Rules (c) & (d): baseline operations never force an upgrade; direct upgrade to current works.

    Each served revision is seeded once to exercise orient, next, get, query,
    set/add/retire, tx.put/tx.update, workspace citations and tx.note on both
    catalogued and uncatalogued files, rebind, repin (rev 74+), and explicit
    proposal submit/approve/activate, followed by an actual governed upgrade to
    CURRENT_COMPILER when non-current.
    """

    compiler = _SERVED_BY_REVISION[entry.revision]
    with _seeded_http_instance(
        tmp_path, monkeypatch, compiler, instance_id=f"inst_matrix_{entry.revision}"
    ) as (cx, instance_id, workspace, reviewer_key):
        try:
            with cx.tx(because="Declare widget schema") as tx:
                tx.schema(_Widget)

            # Pre-catalogue one cited source and one notes file.
            cat_file = workspace / "docs" / "catalogued.md"
            cat_file.parent.mkdir(parents=True, exist_ok=True)
            cat_file.write_text("# Catalogued\n\nAlpha anchor.\n", encoding="utf-8")
            cat_note = workspace / "notes" / "catalogued_note.md"
            cat_note.parent.mkdir(parents=True, exist_ok=True)
            cat_note.write_text("# Notes\n\nStart.\n", encoding="utf-8")
            ensure_catalog_entries(
                workspace,
                [("cat-doc", cat_file), ("cat-note", cat_note)],
            )

            # Uncatalogued workspace file.
            uncat_file = workspace / "docs" / "uncatalogued.md"
            uncat_file.write_text("# Uncatalogued\n\nBeta anchor.\n", encoding="utf-8")

            # tx.put + tx.note on catalogued files.
            with cx.tx(because="Create w1 with catalogued cite and note") as tx:
                w1 = tx.put(
                    _Widget(id="w1", title="One", status="open"),
                    cite=cite("docs/catalogued.md#Alpha anchor."),
                )
                tx.note(
                    "notes/catalogued_note.md",
                    heading="Item w1",
                    text="Linked note on catalogued file.",
                    about=[w1],
                )
            assert tx.receipt is not None and tx.receipt.status == "accepted"

            # tx.put + tx.note on uncatalogued files.
            with cx.tx(because="Create w2 with uncatalogued cite and note") as tx:
                w2 = tx.put(
                    _Widget(id="w2", title="Two", status="open"),
                    cite=cite("docs/uncatalogued.md#Beta anchor."),
                )
                tx.note(
                    "notes/new_note.md",
                    heading="Item w2",
                    text="Linked note on newly created file.",
                    about=[w2],
                )
            assert tx.receipt is not None and tx.receipt.status == "accepted"

            # tx.update
            with cx.tx(because="Update w1 status") as tx:
                tx.update(_Widget, "w1", status="ready")
            assert tx.receipt is not None and tx.receipt.status == "accepted"

            # Direct set / add / retire write verbs.
            set_out = cx.set(
                "guard.widget/w1",
                "title",
                "One revised",
                because="Exercise direct set verb",
                evidence=FileEvidence.from_anchor("docs/catalogued.md", "Alpha anchor."),
            )
            assert set_out.status == "accepted"
            add_out = cx.add(
                "guard.widget/w1",
                "tags",
                "core",
                because="Exercise direct add verb",
            )
            assert add_out.status == "accepted"
            added_claim = add_out.changes[0].claim
            assert added_claim is not None
            retire_out = cx.retire(
                added_claim,
                because="Exercise direct retire verb",
            )
            assert retire_out.status == "accepted"

            # Reads: orient, next, get, query.
            orient_res = cx.orient()
            assert orient_res is not None
            next_res = cx.next()
            assert next_res is not None
            got = cx.get("guard.widget/w1")
            assert got is not None
            listed = cx.query("guard.widget")
            assert len(listed.rows) >= 2

            # Rebind after editing uncatalogued cited file.
            uncat_file.write_text("# Uncatalogued\n\nBeta anchor moved.\n", encoding="utf-8")
            with cx.tx(because="Rebind drifted workspace citation") as tx:
                tx.rebind(
                    "guard.widget/w2#title",
                    cite=cite("docs/uncatalogued.md#Beta anchor moved."),
                )
            assert tx.receipt is not None and tx.receipt.status == "accepted"

            # Repin (introduced with based-on in revision 74; rev 73 opt-in gate tested below).
            if entry.revision >= 74:
                with cx.tx(because="Create downstream based-on judgment") as tx:
                    tx.put(
                        _Widget(id="w3", title="Derived", status="tracking"),
                        based_on=["guard.widget/w1#status"],
                    )
                with cx.tx(because="Revise upstream with same canonical value via evidence") as tx:
                    tx.update(
                        _Widget,
                        "w1",
                        status="ready",
                        cite=cite("docs/catalogued.md#Alpha anchor."),
                    )
                with cx.tx(because="Repin downstream judgment") as tx:
                    tx.repin(all_stale=True)
                assert tx.receipt is not None
                assert tx.receipt.status in {"accepted", "unchanged"}

            # Explicit proposal submit (accept="never") -> approve -> activate.
            with cx.tx(because="Submit held proposal", accept="never") as held_tx:
                held_tx.update(_Widget, "w2", status="reviewed")
            assert held_tx.receipt is not None
            assert held_tx.receipt.status == "proposed"
            assert held_tx.receipt.proposal_id is not None
            _sign_and_activate(
                cx._client,
                instance_id,
                held_tx.receipt.proposal_id,
                reviewer_key,
                workspace=workspace,
            )

            # Verify compiler stayed pinned at entry.revision before explicit upgrade.
            assert cx._client.head(instance_id).coordinate.compiler_digest == compiler.rule_digest

            # Rule (c): execute an actual governed upgrade from each prior revision to current.
            if compiler != CURRENT_COMPILER:
                proposed = cx._client.propose_compiler_upgrade(
                    instance_id,
                    target=CURRENT_COMPILER,
                    proposal_name=f"upgrade-from-rev-{entry.revision}",
                )
                assert proposed.status == "admitted", proposed
                proposal_id = proposed.proposal["admission"]["proposal_id"]
                _sign_and_activate(cx._client, instance_id, proposal_id, reviewer_key)
                assert (
                    cx._client.head(instance_id).coordinate.compiler_digest
                    == CURRENT_COMPILER.rule_digest
                )
                # Prior accepted state remains readable after upgrading.
                after = cx.get("guard.widget/w2")
                assert after is not None
        except (WriteRefusalError, TxRefusalError) as exc:
            assert not _UPGRADE_REFUSAL_RE.search(exc.error_code), (
                f"baseline operation forced compiler upgrade on rev {entry.revision}: "
                f"{exc.error_code}: {exc}"
            )
            raise


def test_opt_in_gating_symmetry_on_prior_revisions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Rule (e): explicitly requesting rev 74/75/76/77 features on earlier compilers refuses."""

    # Rev 73 refuses based-on Claim pins, repin, and ordered_enum (rev 74 features).
    with _seeded_http_instance(
        tmp_path / "r73", monkeypatch, COMPILER_REVISION_73, instance_id="inst_gate_73"
    ) as (cx73, _iid73, _ws73, _key73):
        with cx73.tx(because="Declare widget schema on rev 73") as tx:
            tx.schema(_Widget)
        with cx73.tx(because="Seed upstream widget on rev 73") as tx:
            tx.put(_Widget(id="u1", title="Upstream"))
        with pytest.raises(TxRefusalError) as based_on_exc:
            with cx73.tx(because="Explicit based_on on rev 73") as tx:
                tx.put(_Widget(id="d1", title="Downstream"), based_on=["guard.widget/u1#title"])
        assert (
            based_on_exc.value.error_code == "cruxible.authoring.based_on_requires_compiler_upgrade"
        )

        with pytest.raises(TxRefusalError) as repin_exc:
            with cx73.tx(because="Explicit repin on rev 73") as tx:
                tx.repin(all_stale=True)
        assert repin_exc.value.error_code == "cruxible.authoring.based_on_requires_compiler_upgrade"

        instance_73 = get_playbill_manager().get("inst_gate_73")
        coord_73 = AuthoringIntentCoordinator.for_instance(instance_73)
        staged_enum = coord_73.create(
            actor=AuthenticatedActor(actor_id="operator"),
            payload=lower_authoring_input(
                ContractInput.model_validate(
                    {
                        "kind": "contract",
                        "name": "guard.ranked-row",
                        "version": 1,
                        "fields": {"p": "ordered_enum[low, high]"},
                    }
                )
            ),
            canonical_timestamp="2026-12-07T12:00:00.000000Z",
        ).intent
        with pytest.raises(AuthoringLoweringError) as enum_exc:
            lower_authoring(instance_73, intent=staged_enum, actor_id="operator")
        assert enum_exc.value.code == "cruxible.authoring.ordered_enum_requires_compiler_upgrade"

    # Rev 74 refuses secret-bearing Line lowering (rev 75 feature).
    r74_dir = tmp_path / "r74"
    r74_dir.mkdir()
    secret_op = operation(
        "compute",
        effect="external_read",
        secrets=({"name": "api_token", "description": "API token.", "required": True},),
    )
    inst74 = world(r74_dir, operation_build(operations=(secret_op,)))
    author_procedure(inst74, slotted_spec(effect="external_read"))
    coord74 = inst74.accepted_coordinate()
    tree74 = inst74.immutable_tree_at(coord74.git_oid)
    with pytest.raises(AuthoringLoweringError) as line_exc:
        _render_line_member(
            LineAuthoringPayload.model_validate(
                {
                    "name": LINE,
                    "procedure_name": PROCEDURE,
                    "parameters": {"value": 1},
                    "secrets": {"compute": {"api_token": "guard/token"}},
                }
            ),
            tree=tree74,
            resolve_provider=_line_provider_resolver(inst74, coord74, tree74),
            admits_v9=admits_revision_75(COMPILER_REVISION_74),
        )
    assert line_exc.value.code == "cruxible.authoring.line_secrets_requires_compiler_upgrade"

    # Rev 75 refuses explicit source add and snapshot=True (rev 76 features).
    with _seeded_http_instance(
        tmp_path / "r75", monkeypatch, COMPILER_REVISION_75, instance_id="inst_gate_75"
    ) as (cx75, _iid75, ws75, _key75):
        with cx75.tx(because="Declare widget schema on rev 75") as tx:
            tx.schema(_Widget)
        src_file = ws75 / "doc.md"
        src_file.write_text("Fact line.\n", encoding="utf-8")
        add_res = cx75.sources.add("explicit-doc", "doc.md")
        assert add_res.status == "refused"
        assert "cruxible.authoring.source_requires_compiler_upgrade" in add_res.model_dump_json()

        snap_file = tmp_path / "snap.txt"
        snap_file.write_text("Snapshot bytes.\n", encoding="utf-8")
        with pytest.raises(TxRefusalError) as snap_exc:
            with cx75.tx(because="Explicit snapshot on rev 75") as tx:
                tx.put(_Widget(id="s1", title="Snap"), cite=cite(str(snap_file), snapshot=True))
        assert snap_exc.value.error_code == "cruxible.authoring.source_requires_compiler_upgrade"

    # Rev 76 refuses graph_format=9 grouped Claims terminal Procedure (rev 77 feature).
    r76_dir = tmp_path / "r76"
    r76_dir.mkdir()
    with monkeypatch.context() as patch:
        patch.setattr(
            "cruxible_core.runtime.instance.current_compiler_coordinate",
            lambda: COMPILER_REVISION_76,
        )
        inst76 = world(r76_dir)
    proc_member_path = procedure_path(PROCEDURE)
    base_proc = parse_procedure(tree74[proc_member_path], path=proc_member_path)
    v9_definition = base_proc.definition.model_dump(mode="json", by_alias=True)
    v9_definition["graph_format"] = 9
    with pytest.raises(AuthoringLoweringError) as proc_exc:
        _lower_named_procedure(
            inst76,
            ProcedureAuthoringPayload(
                definition=v9_definition,
                activation_policy=base_proc.activation_policy,
            ),
            base=inst76.accepted_coordinate(),
            base_tree=tree74,
        )
    assert proc_exc.value.code == "cruxible.procedure.requires_compiler_upgrade"
