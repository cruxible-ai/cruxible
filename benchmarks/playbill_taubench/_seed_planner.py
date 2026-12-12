"""Benchmark-local offline seed bundle planner for the §11.8 TauBench arm recipe.

Reuses the frozen v1 seed-plan and seed-group identity verifier in
``cruxible_client.contracts._legacy.seed_identity`` so run manifests continue
to record identical frozen ``plan_digest`` values without keeping the retired
offline planner inside ``packages/cruxible-client``.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Final, Literal

from pydantic import BaseModel, ConfigDict

from cruxible_client.contracts._legacy.seed_identity import (
    SEED_BUNDLE_DIGEST_DOMAIN,
    SEED_GROUP_OPERATION_DIGEST_DOMAIN,
    SeedCarriedEntry,
    SeedEntryKind,
    SeedPlan,
    SeedProposalGroup,
    seed_group_operation_digest,
    seed_group_proposal_name,
    seed_plan_digest,
)
from cruxible_client.contracts.authoring.inputs import ClaimInput, ProcedureInput
from cruxible_client.contracts.canonical import canonical_bytes
from cruxible_client.contracts.claim_types import ClaimType
from cruxible_client.contracts.claims import ClaimStatement
from cruxible_client.contracts.documents import DocumentShell
from cruxible_client.contracts.errors import CruxibleError
from cruxible_client.contracts.query.definitions import validate_query_definition
from cruxible_client.contracts.query.grammar import byte_sorted
from cruxible_client.contracts.subjects import SubjectShell

SEED_BODY_DIRECTORY: Final = "bodies"

SEED_ENTRY_DIRECTORIES: Final[Mapping[str, SeedEntryKind]] = {
    "claim-types": "claim_type",
    "subjects": "subject",
    "documents": "document",
    "claims": "claim",
    "query-definitions": "query_definition",
    "procedures": "procedure",
}

SEED_GROUP_OPERATIONS: Final[Mapping[SeedEntryKind, str]] = {
    "claim_type": "playbill_propose_claim_type_input",
    "subject": "playbill_authoring_submit",
    "document": "playbill_propose_document",
    "query_definition": "playbill_authoring_submit",
    "procedure": "playbill_authoring_submit",
}

_GROUP_ORDER: Final[tuple[SeedEntryKind, ...]] = (
    "claim_type",
    "subject",
    "document",
    "claim",
    "query_definition",
    "procedure",
)

_REF_SAFE: Final = frozenset("abcdefghijklmnopqrstuvwxyz0123456789_.-")


class SeedBundleError(CruxibleError):
    """A bundle could not be read, or could not be legally grouped."""


class _StrictSeedModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class SeedBundleEntry(_StrictSeedModel):
    """One authoring JSON, named by the identity its grouping turns on."""

    tag: Literal["playbill-seed-bundle-entry-v1"] = "playbill-seed-bundle-entry-v1"
    path: str
    kind: SeedEntryKind
    identity: str
    payload: dict[str, Any]


class SeedPlanResult(_StrictSeedModel):
    tag: Literal["playbill-seed-plan-result-v1"] = "playbill-seed-plan-result-v1"
    plan: SeedPlan
    plan_digest: str
    rendered: tuple[str, ...]


def proposal_slug(group_id: str) -> str:
    """Fold one group id into the seed-plan v1 presentation-slug grammar."""

    folded = "".join(item if item in _REF_SAFE else "-" for item in group_id.lower())
    trimmed = folded.strip("-.") or "group"
    return trimmed if trimmed[0].isalpha() else f"g-{trimmed}"


def _decode(path: str, content: bytes) -> dict[str, Any]:
    try:
        payload = json.loads(content.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SeedBundleError(f"{path} is not valid JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise SeedBundleError(f"{path} must hold one JSON object")
    return dict(payload)


def _identity_of(path: str, kind: SeedEntryKind, payload: Mapping[str, Any]) -> str:
    try:
        if kind == "claim_type":
            return ClaimType.model_validate(payload).predicate
        if kind == "subject":
            subject = SubjectShell.model_validate(payload)
            return f"{subject.subject_kind}/{subject.subject_id}"
        if kind == "document":
            return DocumentShell.model_validate(payload).identity
        if kind == "query_definition":
            return validate_query_definition(payload).identity.name
        if kind == "procedure":
            procedure = ProcedureInput.model_validate(payload)
            return procedure.spec.procedure
        if payload.get("kind") == "claim":
            claim = ClaimInput.model_validate(payload)
            return f"{claim.subject}#{claim.predicate}"
        statement = ClaimStatement.model_validate(payload.get("statement"))
    except ValueError as exc:
        raise SeedBundleError(f"{path} is not a well-formed {kind} authoring: {exc}") from exc
    return f"{statement.subject.artifact_path}#{statement.predicate}"


def read_seed_bundle(files: Mapping[str, bytes]) -> tuple[SeedBundleEntry, ...]:
    entries: list[SeedBundleEntry] = []
    for path in byte_sorted(tuple(files)):
        if path.startswith(f"{SEED_BODY_DIRECTORY}/"):
            continue
        directory, separator, name = path.partition("/")
        kind = SEED_ENTRY_DIRECTORIES.get(directory)
        if not separator or kind is None:
            known = ", ".join(sorted([*SEED_ENTRY_DIRECTORIES, SEED_BODY_DIRECTORY]))
            raise SeedBundleError(
                f"{path} is not in a seed bundle directory; a bundle holds only {known}"
            )
        if not name.endswith(".json"):
            raise SeedBundleError(f"{path} is not an authoring JSON; {directory}/ holds *.json")
        payload = _decode(path, files[path])
        entries.append(
            SeedBundleEntry(
                path=path,
                kind=kind,
                identity=_identity_of(path, kind, payload),
                payload=payload,
            )
        )
    return tuple(entries)


def _carried_closures(
    entries: tuple[SeedBundleEntry, ...],
) -> tuple[dict[str, tuple[bytes, str]], dict[str, tuple[bytes, str]]]:
    claim_types: dict[str, tuple[bytes, str]] = {}
    subjects: dict[str, tuple[bytes, str]] = {}

    def record(
        into: dict[str, tuple[bytes, str]],
        identity: str,
        payload: Mapping[str, Any],
        source: str,
        label: str,
    ) -> None:
        content = canonical_bytes(dict(payload))
        existing = into.get(identity)
        if existing is not None and existing[0] != content:
            raise SeedBundleError(
                f"{source} and {existing[1]} carry different {label} artifacts for {identity}; "
                "two byte strings cannot occupy one canonical path in one change set"
            )
        into.setdefault(identity, (content, source))

    for entry in entries:
        if entry.kind != "claim":
            continue
        payload = entry.payload
        own_type = payload.get("claim_type_artifact")
        if isinstance(own_type, dict):
            record(claim_types, str(own_type.get("predicate")), own_type, entry.path, "ClaimType")
        for value in payload.get("dependency_claim_types") or ():
            if isinstance(value, dict):
                record(claim_types, str(value.get("predicate")), value, entry.path, "ClaimType")

        own_subject = payload.get("subject_shell")
        candidates = [own_subject, *(payload.get("dependency_subject_shells") or ())]
        for value in candidates:
            if not isinstance(value, dict):
                continue
            identity = f"{value.get('subject_kind')}/{value.get('subject_id')}"
            record(subjects, identity, value, entry.path, "Subject")

    return claim_types, subjects


def plan_seed_bundle(files: Mapping[str, bytes], *, proposal_name: str) -> SeedPlan:
    if not proposal_name.strip():
        raise SeedBundleError("a seed bundle application needs a proposal name")
    entries = read_seed_bundle(files)
    body_paths = byte_sorted(
        tuple(path for path in files if path.startswith(f"{SEED_BODY_DIRECTORY}/"))
    )

    seen: dict[tuple[str, str], str] = {}
    for entry in entries:
        key = (entry.kind, entry.identity)
        if key in seen:
            raise SeedBundleError(
                f"{entry.path} and {seen[key]} both declare the {entry.kind} {entry.identity}; "
                "a bundle declares each artifact once"
            )
        seen[key] = entry.path

    carried_types, carried_subjects = _carried_closures(entries)
    carried: list[SeedCarriedEntry] = []
    grouped: dict[SeedEntryKind, list[SeedProposalGroup]] = {kind: [] for kind in _GROUP_ORDER}
    input_claims: list[SeedBundleEntry] = []

    for entry in entries:
        index = carried_types if entry.kind == "claim_type" else carried_subjects
        if entry.kind in {"claim_type", "subject"} and entry.identity in index:
            content, source = index[entry.identity]
            if canonical_bytes(entry.payload) != content:
                raise SeedBundleError(
                    f"{entry.path} declares a {entry.kind} for {entry.identity} that differs from "
                    f"the one {source} carries; two byte strings cannot occupy one canonical path "
                    "in one change set"
                )
            carried.append(
                SeedCarriedEntry(
                    path=entry.path,
                    kind=entry.kind,
                    identity=entry.identity,
                    carried_by=source,
                )
            )
            continue
        if entry.kind == "claim":
            input_claims.append(entry)
            continue
        grouped[entry.kind].append(
            SeedProposalGroup(
                group_id=f"{entry.kind}:{entry.identity}",
                proposal_slug=proposal_slug(f"{entry.kind}:{entry.identity}"),
                kind=entry.kind,
                operation=SEED_GROUP_OPERATIONS[entry.kind],
                entry_paths=(entry.path,),
                rationale=(
                    (
                        "one Procedure input per existing coordinator intent; no plural "
                        "Procedure authoring operation exists"
                    )
                    if entry.kind == "procedure"
                    else (
                        f"one {entry.kind} per proposal: the served surface has a singular "
                        "propose operation for it and no plural one"
                    )
                ),
            )
        )

    legacy_claims = tuple(
        entry.path for entry in input_claims if entry.payload.get("kind") != "claim"
    )
    if legacy_claims:
        rendered = ", ".join(legacy_claims)
        raise SeedBundleError(
            "legacy Claim authoring is retired; convert these entries to kind='claim' "
            f"ClaimInput payloads before planning: {rendered}"
        )

    grouped["claim"].extend(
        SeedProposalGroup(
            group_id=f"claim_input:{entry.identity}",
            proposal_slug=proposal_slug(f"claim_input:{entry.identity}"),
            kind="claim",
            operation="playbill_authoring_submit",
            entry_paths=(entry.path,),
            rationale=(
                "one ergonomic Claim input per coordinator intent; its accepted artifact remains "
                "an ordinary Claim"
            ),
        )
        for entry in input_claims
    )

    return SeedPlan(
        proposal_name=proposal_name,
        body_paths=body_paths,
        groups=tuple(group for kind in _GROUP_ORDER for group in grouped[kind]),
        carried=tuple(sorted(carried, key=lambda item: item.path.encode("utf-8"))),
    )


def render_seed_plan(plan: SeedPlan) -> tuple[str, ...]:
    lines = [
        f"Seed plan for {plan.proposal_name}: {len(plan.groups)} proposal(s), "
        f"{len(plan.body_paths)} body file(s), digest {seed_plan_digest(plan).tagged}"
    ]
    for index, group in enumerate(plan.groups, start=1):
        lines.append(f"{index}. {group.group_id}  [{group.operation}]  {group.rationale}")
        lines.extend(f"     {path}" for path in group.entry_paths)
    for item in plan.carried:
        lines.append(f"carried  {item.path}  admitted by {item.carried_by}; no proposal of its own")
    return tuple(lines)


def read_seed_bundle_files(root: Path) -> dict[str, bytes]:
    try:
        bundle_root = root.expanduser().resolve(strict=True)
    except OSError as exc:
        raise SeedBundleError(f"Seed bundle directory is unavailable: {root}") from exc
    if not bundle_root.is_dir():
        raise SeedBundleError(f"Not a seed bundle directory: {root}")
    files: dict[str, bytes] = {}
    for path in sorted(bundle_root.rglob("*")):
        if path.is_symlink():
            raise SeedBundleError(f"Seed bundles may not contain symlinks: {path}")
        if path.is_file():
            files[path.relative_to(bundle_root).as_posix()] = path.read_bytes()
    if not files:
        raise SeedBundleError(f"The seed bundle at {root} is empty")
    return files


def plan_seed_directory(root: Path, *, proposal_name: str) -> SeedPlanResult:
    files = read_seed_bundle_files(root)
    plan = plan_seed_bundle(files, proposal_name=proposal_name)
    if not plan.groups:
        raise SeedBundleError(f"The seed bundle at {root} declares nothing to propose")
    return SeedPlanResult(
        plan=plan,
        plan_digest=seed_plan_digest(plan).tagged,
        rendered=render_seed_plan(plan),
    )


__all__ = [
    "SEED_BODY_DIRECTORY",
    "SEED_BUNDLE_DIGEST_DOMAIN",
    "SEED_ENTRY_DIRECTORIES",
    "SEED_GROUP_OPERATION_DIGEST_DOMAIN",
    "SEED_GROUP_OPERATIONS",
    "SeedBundleEntry",
    "SeedBundleError",
    "SeedCarriedEntry",
    "SeedEntryKind",
    "SeedPlan",
    "SeedPlanResult",
    "SeedProposalGroup",
    "plan_seed_bundle",
    "plan_seed_directory",
    "proposal_slug",
    "read_seed_bundle",
    "read_seed_bundle_files",
    "render_seed_plan",
    "seed_group_operation_digest",
    "seed_group_proposal_name",
    "seed_plan_digest",
]
