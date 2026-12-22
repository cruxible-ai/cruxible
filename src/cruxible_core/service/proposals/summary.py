"""Disposable summary projection; cold builds stream only this candidate's members.

A cold build costs O(changed members), never O(instance), and decodes at most
BATCH_SIZE members' trees at once. It does not construct ReviewedMembers, semantic
deltas, documents, or body diffs. Immutable candidate/admission pairs key builds;
normal reads use indexed group/row keysets and bounded JSON values. Deleting this
projection is an explicit cold repair, with no effect on proposal authority.
"""

from __future__ import annotations

import base64
import hashlib
import json
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from contextlib import closing
from functools import partial
from typing import Any

from cruxible_client.contracts.blast_radius import BlastRadius
from cruxible_client.contracts.candidates import CandidateRecord
from cruxible_client.contracts.capture_reads import BodyRestricted
from cruxible_client.contracts.cas_contracts import BodyAccessContext
from cruxible_client.contracts.claims import ClaimArtifact, parse_claim
from cruxible_client.contracts.errors import ProposalIntegrityError
from cruxible_client.contracts.primitives import canonical_json
from cruxible_client.contracts.proposal_summary import (
    REVIEW_CHANGE_COUNTS_MAX,
    REVIEW_CHANGES_PAGE,
    REVIEW_CHANGES_PAGE_MAX,
    REVIEW_DEFINITIONS_PAGE,
    ProposalReviewSummary,
    ReviewChange,
    ReviewChangeCount,
    ReviewCitation,
    ReviewDefinition,
    ReviewSummaryCounts,
    ReviewSummaryGroup,
    ReviewSummaryRow,
    ReviewSummaryValue,
)
from cruxible_client.contracts.refusal_receipts import PriorRefusalReceipt
from cruxible_core.indexes.projection import AcceptedCoordinate
from cruxible_core.indexes.proposal_review import initialize_review_projection
from cruxible_core.runtime.instance import PlaybillInstance
from cruxible_core.service.discovery.backlinks import (
    claim_type_identity,
    review_guidance,
)
from cruxible_core.service.proposals.review_view import (
    CitedText,
    claim_change_row,
    claim_type_cardinality,
    definition_row,
    mandate_carry_note,
    review_change,
    subject_change_row,
    subject_revision_row,
)

BATCH_SIZE = 32
MAX_GROUPS = 10
MAX_ROWS = 10
MAX_FINDINGS = 20
MAX_ROW_FINDINGS = 2
MAX_SUBJECT_KINDS = 20
MAX_ITEM_REASONS = 5
MAX_VALUE_BYTES = 1024
_SCHEMA = """
CREATE TABLE IF NOT EXISTS review_builds (
 candidate TEXT PRIMARY KEY, counts TEXT NOT NULL, group_count INTEGER NOT NULL,
 finding_count INTEGER NOT NULL, metadata TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS review_groups (
 candidate TEXT NOT NULL, id TEXT NOT NULL, priority INTEGER NOT NULL,
 data TEXT NOT NULL, PRIMARY KEY(candidate,id)
);
CREATE INDEX IF NOT EXISTS review_group_page ON review_groups(candidate,priority,id);
CREATE TABLE IF NOT EXISTS review_rows (
 candidate TEXT NOT NULL, group_id TEXT NOT NULL, problem INTEGER NOT NULL,
 path TEXT NOT NULL, data TEXT NOT NULL, PRIMARY KEY(candidate,group_id,path)
);
CREATE INDEX IF NOT EXISTS review_row_page ON review_rows(candidate,group_id,problem,path);
CREATE TABLE IF NOT EXISTS review_kinds (
 candidate TEXT NOT NULL, kind TEXT NOT NULL, counts TEXT NOT NULL,
 PRIMARY KEY(candidate,kind)
);
CREATE TABLE IF NOT EXISTS review_findings (
 candidate TEXT NOT NULL, position INTEGER NOT NULL, data TEXT NOT NULL,
 PRIMARY KEY(candidate,position)
);
CREATE TABLE IF NOT EXISTS review_changes (
 candidate TEXT NOT NULL, position INTEGER NOT NULL, data TEXT NOT NULL,
 PRIMARY KEY(candidate,position)
);
CREATE TABLE IF NOT EXISTS review_change_counts (
 candidate TEXT NOT NULL, subject_kind TEXT NOT NULL, field TEXT NOT NULL, op TEXT NOT NULL,
 count INTEGER NOT NULL, PRIMARY KEY(candidate,subject_kind,field,op)
);
CREATE TABLE IF NOT EXISTS review_definitions (
 candidate TEXT NOT NULL, position INTEGER NOT NULL, data TEXT NOT NULL,
 PRIMARY KEY(candidate,position)
);
CREATE TABLE IF NOT EXISTS review_warm_meta (
 candidate TEXT PRIMARY KEY, metadata TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS review_warm_meta_prune
 AFTER DELETE ON review_builds
BEGIN
 DELETE FROM review_warm_meta WHERE candidate = OLD.candidate;
END;
CREATE TRIGGER IF NOT EXISTS review_warm_meta_invalidate
 AFTER UPDATE OF metadata ON review_builds
BEGIN
 DELETE FROM review_warm_meta WHERE candidate = OLD.candidate;
END;
"""

_COLD_ONLY_META_KEYS = frozenset(
    {
        "cited_captures",
        "blast_radius_targets",
        "blast_radius_resolved_at",
        "blast_radius_resolved",
        "blast_radius_slots_truncated",
    }
)

_WARM_INTERNAL_META_KEYS = frozenset(
    {
        "cited_captures_present",
        "cited_captures_empty",
        "cited_access_at",
        "cited_access_withheld",
        "change_count",
        "definition_count",
        "guided_definitions",
        "blast_radius_version",
        "blast_radius_ready",
        "blast_radius_empty",
        "blast_radius_summary_at",
        "blast_radius_summary",
        "provider_code_cache_version",
        "provider_requires_admin",  # Pre-policy cached metadata, ignored on rebuild.
        "activation_requires_admin",
        "provider_code_diffs",
        "provider_code_diff_paths",
    }
)


def _build_warm_meta(cold_meta: Mapping[str, Any]) -> dict[str, Any]:
    """Extract only O(1) warm-review metadata, omitting O(proposal) cold lists."""

    warm: dict[str, Any] = {
        key: value for key, value in cold_meta.items() if key not in _COLD_ONLY_META_KEYS
    }
    cited_captures = cold_meta.get("cited_captures")
    warm["cited_captures_present"] = isinstance(cited_captures, list)
    warm["cited_captures_empty"] = isinstance(cited_captures, list) and len(cited_captures) == 0
    blast_version = cold_meta.get("blast_radius_version")
    blast_targets = cold_meta.get("blast_radius_targets")
    resolved_targets = cold_meta.get("blast_radius_resolved")
    warm["blast_radius_ready"] = (
        blast_version == _BLAST_RADIUS_CACHE_VERSION
        and blast_targets is not None
        and resolved_targets is not None
    )
    warm["blast_radius_empty"] = isinstance(blast_targets, list) and len(blast_targets) == 0
    return warm


def _json(value: Any) -> str:
    return canonical_json(value)


def _value(value: Any) -> ReviewSummaryValue:
    text = _json(value)
    if len(text.encode("utf-8")) <= MAX_VALUE_BYTES:
        return ReviewSummaryValue(value=value)
    return ReviewSummaryValue(
        value=text.encode("utf-8")[:512].decode("utf-8", "ignore"), truncated=True
    )


def _cursor(candidate: str, lane: str, key: Any) -> str:
    return base64.urlsafe_b64encode(_json([candidate, lane, key]).encode()).decode()


def _after(cursor: str | None, candidate: str, lane: str, default: Any) -> Any:
    if cursor is None:
        return default
    if len(cursor) > 2048:
        raise ProposalIntegrityError(
            "Invalid review cursor; use the cursor from this candidate's page"
        )
    try:
        decoded = json.loads(base64.b64decode(cursor, altchars=b"-_", validate=True))
        if not isinstance(decoded, list) or len(decoded) != 3 or decoded[:2] != [candidate, lane]:
            raise ValueError
        return decoded[2]
    except (ValueError, TypeError, UnicodeError) as exc:
        raise ProposalIntegrityError(
            "Invalid review cursor; use the cursor from this candidate's page"
        ) from exc


def _fields(artifact: dict[str, Any] | None, artifact_kind: str) -> dict[str, Any] | None:
    if artifact is None:
        return None
    if artifact_kind == "claim":
        return {
            **artifact["statement"],
            "state": artifact.get("lifecycle", {}).get("state", "live"),
            "retirement": artifact.get("retirement"),
        }
    # These are the actual fields of the already evaluated artifact. A fixed
    # whitelist would hide changes to pins, Line bindings and new definitions.
    return artifact.copy()


def _subject_kind(artifact: dict[str, Any], artifact_kind: str) -> str:
    if artifact_kind == "claim":
        path = artifact["statement"]["subject"]["artifact_path"]
        if path.startswith("subjects/"):
            return str(path.split("/", 2)[1])
        if path.startswith("claim-types/"):
            return "semantic.claim_type"
        return str(path.split("/", 1)[0])
    return str(artifact.get("subject_kind", artifact_kind))


def _settle_demotion(
    instance: PlaybillInstance, *, path: str, base_oid: str, tree_oid: str, proposal_id: str
) -> str | None:
    """Why a Mandate carried in this proposal demoted to propose (the law's own question).

    Read only for a settle grant that demoted: the base and proposed trees, the
    moved Line and its builds, and the reverse pins of the grant's ClaimTypes.
    """

    from cruxible_client.contracts.procedure_mandates import parse_procedure_mandate_any
    from cruxible_client.contracts.procedures.line_specs import line_spec_path, parse_line_spec
    from cruxible_core.compiler.compiler import admits_revision_74
    from cruxible_core.providers.observation_carry import (
        LazyNeighbors,
        observation_carry_refusal,
    )

    if not admits_revision_74(instance.coordinate_for_oid(base_oid).compiler):
        return "compiler_revision"
    before = instance.immutable_tree_at(base_oid)
    after = instance.proposal_tree(tree_oid, proposal_id=proposal_id)
    mandate = parse_procedure_mandate_any(before[path], path=path)
    line_path = line_spec_path(mandate.line.target.name)
    if line_path not in before or line_path not in after:
        return "line_changed"
    old_line = parse_line_spec(before[line_path], path=line_path)
    new_line = parse_line_spec(after[line_path], path=line_path)
    if old_line.procedure != new_line.procedure:
        return "procedure_changed"
    neighbors = LazyNeighbors(before)
    try:
        return observation_carry_refusal(
            old_mandate=mandate,
            old_line=old_line,
            new_line=new_line,
            before=before,
            after=after,
            neighbors=neighbors,
        )
    finally:
        neighbors.close()


def _columns(before: dict[str, Any] | None, after: dict[str, Any] | None) -> dict[str, Any]:
    return {
        f"{side}.{key}": value
        for side, fields in (("before", before), ("after", after))
        for key, value in (fields or {}).items()
    }


#: Schema version for cached blast-radius target classification in ``review_builds.metadata``.
_BLAST_RADIUS_CACHE_VERSION = 2


def _build(
    connection: sqlite3.Connection,
    instance: PlaybillInstance,
    candidate: CandidateRecord,
    base_oid: str,
    tree_oid: str,
    proposal_id: str,
    *,
    refusal_lookup: Callable[[ClaimArtifact], tuple[tuple[PriorRefusalReceipt, ...], bool]]
    | None = None,
    metadata: dict[str, Any] | None = None,
    cache_key: str | None = None,
) -> None:
    digest = cache_key or candidate.candidate_digest
    groups: dict[str, dict[str, Any]] = {}
    kinds: dict[str, dict[str, int]] = {}
    counts = dict(created=0, revised=0, retired=0)
    finding_count = 0
    prior_refusal_member_count = 0
    # C14: every Capture a candidate Claim cites, so a page can withhold what
    # was extracted from a restricted kind without rereading any member.
    cited: set[str] = set()
    definitions: set[str] = set()
    blast_radius_targets: list[dict[str, Any]] = []
    created_subjects: set[str] = {
        member.path
        for member in candidate.members
        if member.artifact_kind == "subject" and member.disposition == "create"
    }
    evidence = {item.path: item for item in candidate.law_evidence}
    # The reviewer's view, from the same members: value changes and definitions.
    change_rows: list[tuple[tuple[str, ...], dict[str, Any]]] = []
    change_counts: dict[tuple[str, str, str], int] = {}
    definition_rows: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    _candidate_blobs: dict[str, bytes | None] = {}

    def read_candidate(path: str) -> bytes | None:
        if path not in _candidate_blobs:
            _candidate_blobs[path] = instance.proposal_blobs(
                tree_oid, (path,), proposal_id=proposal_id
            ).get(path)
        return _candidate_blobs[path]

    cardinality = claim_type_cardinality(read_candidate)

    def read_claims(paths: tuple[str, ...]) -> Mapping[str, bytes]:
        # The Claims a member's based_on pins name, in the candidate's tree.
        return instance.proposal_blobs(tree_oid, paths, proposal_id=proposal_id)

    # Only immutable changed paths drive this explicit cold rebuild. No population scan.
    for start in range(0, len(candidate.members), BATCH_SIZE):
        members = candidate.members[start : start + BATCH_SIZE]
        paths = tuple(member.path for member in members)
        base = instance.blobs_at(base_oid, paths)
        proposed = instance.proposal_blobs(tree_oid, paths, proposal_id=proposal_id)
        for member in members:
            old = json.loads(base[member.path]) if member.path in base else None
            new = json.loads(proposed[member.path]) if member.path in proposed else None
            artifact = new or old
            if artifact is None:
                raise ProposalIntegrityError("Review member is missing from both exact trees")
            if member.artifact_kind == "claim" and new is not None:
                cited.update(new.get("backing", {}).get("capture_digests", ()))
            if member.artifact_kind == "note":
                # A note shows its section's file and heading path (both versions
                # of a revision): the section Capture decides who may see them (C14).
                cited.update(
                    str(side["capture_digest"])
                    for side in (old, new)
                    if side is not None and side.get("capture_digest")
                )
            kind = _subject_kind(artifact, member.artifact_kind)
            definition = claim_type_identity(artifact, member.artifact_kind)
            if definition is not None:
                # Every definition touched: which of them have guidance is asked
                # at read time, so none is dropped here by member order.
                definitions.add(definition)
            receipt = artifact.get("backing", {}).get("procedure_evidence", {})
            template = (
                receipt.get("procedure_digest"),
                receipt.get("node_id"),
                receipt.get("template"),
            )
            identity = (
                kind,
                member.artifact_kind,
                member.disposition,
                member.closure_role,
                *template,
            )
            group_id = hashlib.sha256(_json(identity).encode()).hexdigest()
            action = {
                "create": "created",
                "replace": "revised",
                "retire": "retired",
                "delete": "retired",
            }[member.disposition]
            counts[action] += 1
            kinds.setdefault(kind, dict(created=0, revised=0, retired=0))[action] += 1
            before, after = _fields(old, member.artifact_kind), _fields(new, member.artifact_kind)
            if before is not None and after is not None:
                changed = {
                    key
                    for key in before.keys() | after.keys()
                    if key not in before
                    or key not in after
                    or _json(before[key]) != _json(after[key])
                }
                before = {key: value for key, value in before.items() if key in changed}
                after = {key: value for key, value in after.items() if key in changed}
            if before is not None:
                before["artifact_digest"] = member.predecessor_artifact_digest
            if after is not None:
                after["artifact_digest"] = member.candidate_artifact_digest
            columns = _columns(before, after)
            diagnostics = evidence[member.path].diagnostics
            if member.artifact_kind == "claim":
                verdict = evidence[member.path].result.get("claim_evidence")
                row_key, row_kind, row_field, op, row = claim_change_row(
                    path=member.path,
                    disposition=member.disposition,
                    old=old,
                    new=new,
                    verdict=(verdict.get("initial_verdict") if isinstance(verdict, dict) else None),
                    cardinality=cardinality,
                    base_oid=base_oid,
                    read_claims=read_claims,
                )
                from cruxible_core.service.discovery.blast_radius import (
                    proposal_member_blast_radius_target,
                )

                br_target = proposal_member_blast_radius_target(
                    path=member.path,
                    disposition=member.disposition,
                    old=old,
                    new=new,
                    op=op,
                    cardinality=cardinality,
                )
                if br_target is not None and not (
                    br_target.get("kind") == "slot"
                    and br_target.get("subject_path") in created_subjects
                ):
                    blast_radius_targets.append(br_target)
            elif member.artifact_kind == "subject" and member.disposition != "replace":
                row_key, row_kind, row_field, op, row = subject_change_row(
                    path=member.path, disposition=member.disposition
                )
            else:
                row = None
                definition_rows.append(
                    subject_revision_row(member.path)
                    if member.artifact_kind == "subject"
                    else definition_row(
                        path=member.path,
                        artifact_kind=member.artifact_kind,
                        disposition=member.disposition,
                        old=old,
                        new=new,
                        before=before,
                        after=after,
                        carry=(
                            mandate_carry_note(
                                old,
                                new,
                                partial(
                                    _settle_demotion,
                                    instance,
                                    path=member.path,
                                    base_oid=base_oid,
                                    tree_oid=tree_oid,
                                    proposal_id=proposal_id,
                                ),
                            )
                            if member.artifact_kind == "procedure-mandate"
                            and old is not None
                            and new is not None
                            else None
                        ),
                        read_candidate=read_candidate,
                    )
                )
            if row is not None:
                change_rows.append((row_key, row))
                count_key = (row_kind, row_field or "", op)
                change_counts[count_key] = change_counts.get(count_key, 0) + 1
            refusals: tuple[PriorRefusalReceipt, ...] = ()
            refusals_more = False
            if (
                refusal_lookup is not None
                and member.artifact_kind == "claim"
                and member.closure_role == "authored"
                and member.disposition in {"create", "replace"}
                and new is not None
                and new.get("lifecycle", {}).get("state", "live") == "live"
            ):
                refusals, refusals_more = refusal_lookup(
                    parse_claim(proposed[member.path], path=member.path)
                )
            problem = bool(diagnostics or refusals or refusals_more)
            prior_refusal_member_count += bool(refusals or refusals_more)
            group = groups.get(group_id)
            if group is None:
                group = groups[group_id] = dict(
                    subject_kind=kind,
                    artifact_kind=member.artifact_kind,
                    disposition=member.disposition,
                    closure_role=member.closure_role,
                    procedure_digest=template[0],
                    node=template[1],
                    template=template[2],
                    counts=dict(created=0, revised=0, retired=0),
                    shared=columns.copy(),
                    varying=set(),
                    priority=0 if action in {"revised", "retired"} else 1,
                )
            group["counts"][action] += 1
            for key in set(group["shared"]) | set(columns):
                if (
                    key not in group["shared"]
                    or key not in columns
                    or _json(group["shared"][key]) != _json(columns[key])
                ):
                    group["shared"].pop(key, None)
                    group["varying"].add(key)
            if problem:
                group["priority"] = -1
            findings = [
                _value(d.model_dump(mode="json")).model_dump(mode="json")
                for d in diagnostics[:MAX_ROW_FINDINGS]
            ]
            for diagnostic in diagnostics:
                connection.execute(
                    "INSERT INTO review_findings VALUES (?,?,?)",
                    (
                        digest,
                        finding_count,
                        _json(_value(diagnostic.model_dump(mode="json")).model_dump(mode="json")),
                    ),
                )
                finding_count += 1
            connection.execute(
                "INSERT INTO review_rows VALUES (?,?,?,?,?)",
                (
                    digest,
                    group_id,
                    0 if problem else 1,
                    member.path,
                    _json(
                        dict(
                            path=member.path,
                            before=None
                            if before is None
                            else {k: _value(v).model_dump(mode="json") for k, v in before.items()},
                            after=None
                            if after is None
                            else {k: _value(v).model_dump(mode="json") for k, v in after.items()},
                            findings=findings,
                            finding_count=len(diagnostics),
                            prior_refusals=[
                                _value(r.model_dump(mode="json")).model_dump(mode="json")
                                for r in refusals
                            ],
                            prior_refusals_more=refusals_more,
                        )
                    ),
                ),
            )
    for group_id, group in groups.items():
        priority = group.pop("priority")
        group["shared_fields"] = {
            key: _value(value).model_dump(mode="json") for key, value in group.pop("shared").items()
        }
        group["varying_columns"] = sorted(group.pop("varying"))
        connection.execute(
            "INSERT INTO review_groups VALUES (?,?,?,?)", (digest, group_id, priority, _json(group))
        )
    connection.executemany(
        "INSERT INTO review_kinds VALUES (?,?,?)",
        [(digest, kind, _json(value)) for kind, value in kinds.items()],
    )
    change_rows.sort(key=lambda item: item[0])
    connection.executemany(
        "INSERT INTO review_changes VALUES (?,?,?)",
        [(digest, position, _json(row)) for position, (_, row) in enumerate(change_rows)],
    )
    connection.executemany(
        "INSERT INTO review_change_counts VALUES (?,?,?,?,?)",
        [(digest, *key, count) for key, count in change_counts.items()],
    )
    definition_rows.sort(key=lambda item: item[0])
    connection.executemany(
        "INSERT INTO review_definitions VALUES (?,?,?)",
        [(digest, position, _json(row)) for position, (_, row) in enumerate(definition_rows)],
    )
    from cruxible_core.service.discovery.blast_radius import (
        resolve_proposal_slot_targets_at_head,
    )

    resolved_at_oid, resolved_blast_targets, slots_truncated = (
        resolve_proposal_slot_targets_at_head(instance, blast_radius_targets)
    )
    provider_code_cache = _build_provider_code_cache(
        instance,
        candidate=candidate,
        base_oid=base_oid,
        tree_oid=tree_oid,
        proposal_id=proposal_id,
    )
    cited_sorted = sorted(cited)
    build_head_oid: str | None = None
    cited_access_meta: dict[str, Any] = {}
    if hasattr(instance, "accepted_coordinate"):
        build_head = instance.accepted_coordinate()
        build_head_oid = build_head.git_oid
        if not cited_sorted:
            cited_access_meta["cited_access_at"] = build_head_oid
            cited_access_meta["cited_access_withheld"] = None
        elif hasattr(instance, "body_store"):
            from cruxible_core.service.evidence.body_access import (
                NO_RESTRICTED_ACCESS,
                capture_access_resolver,
            )

            _items, build_notice = capture_access_resolver(
                instance, coordinate=build_head
            ).withheld(cited_sorted, NO_RESTRICTED_ACCESS)
            if build_notice is None or not build_notice.provenance_unavailable:
                cited_access_meta["cited_access_at"] = build_head_oid
                cited_access_meta["cited_access_withheld"] = (
                    None if build_notice is None else build_notice.model_dump(mode="json")
                )
    cold_meta: dict[str, Any] = {
        **(metadata or {}),
        **provider_code_cache,
        "subject_kind_count": len(kinds),
        "prior_refusal_member_count": prior_refusal_member_count,
        "cited_captures": cited_sorted,
        "guided_definitions": sorted(definitions),
        "blast_radius_version": _BLAST_RADIUS_CACHE_VERSION,
        "blast_radius_targets": blast_radius_targets,
        "blast_radius_resolved_at": resolved_at_oid,
        "blast_radius_resolved": resolved_blast_targets,
        "blast_radius_slots_truncated": slots_truncated,
        "change_count": len(change_rows),
        "definition_count": len(definition_rows),
    }
    warm_meta = _build_warm_meta(cold_meta)
    warm_meta.update(cited_access_meta)
    if not blast_radius_targets and build_head_oid is not None:
        warm_meta["blast_radius_summary_at"] = build_head_oid
        warm_meta["blast_radius_summary"] = None
    connection.execute(
        "INSERT INTO review_builds VALUES (?,?,?,?,?)",
        (digest, _json(counts), len(groups), finding_count, _json(cold_meta)),
    )
    connection.execute(
        "INSERT OR REPLACE INTO review_warm_meta VALUES (?,?)",
        (digest, _json(warm_meta)),
    )


#: Bump whenever cached provider code diff metadata in ``review_builds.metadata`` changes.
_PROVIDER_CODE_CACHE_VERSION = 2


def _build_provider_code_cache(
    instance: PlaybillInstance,
    *,
    candidate: CandidateRecord,
    base_oid: str,
    tree_oid: str,
    proposal_id: str,
) -> dict[str, Any]:
    """Compute provider code review metadata ONCE during cold summary build."""

    from cruxible_core.runtime.permissions import changes_instance_policy

    policy_admin = changes_instance_policy(candidate)
    provider_paths = tuple(
        member.path
        for member in candidate.members
        if member.path.startswith("providers/") and member.path.endswith(".json")
    )
    if not provider_paths:
        return {
            "provider_code_cache_version": _PROVIDER_CODE_CACHE_VERSION,
            "activation_requires_admin": policy_admin,
            "provider_code_diffs": [],
            "provider_code_diff_paths": {},
        }
    line_paths = tuple(
        member.path
        for member in candidate.members
        if member.path.startswith("lines/") and member.path.endswith(".json")
    )
    review_paths = (*provider_paths, *line_paths)
    from cruxible_core.providers.cas_code import build_reviewed_provider_code_diffs

    base = instance.coordinate_for_oid(base_oid)
    base_blobs = instance.blobs_at(base_oid, review_paths)
    candidate_blobs = instance.proposal_blobs(tree_oid, review_paths, proposal_id=proposal_id)
    requires_admin, code_diffs, diff_by_path = build_reviewed_provider_code_diffs(
        instance,
        base=base,
        member_paths=review_paths,
        base_blobs=base_blobs,
        candidate_blobs=candidate_blobs,
        can_read_body=True,
    )
    diff_list = [item.model_dump(mode="json") for item in code_diffs]
    index_by_identity = {
        (item.provider, item.build, item.action, item.source_digest): idx
        for idx, item in enumerate(code_diffs)
    }
    diff_paths = {
        path: index_by_identity[(item.provider, item.build, item.action, item.source_digest)]
        for path, item in diff_by_path.items()
    }
    return {
        "provider_code_cache_version": _PROVIDER_CODE_CACHE_VERSION,
        "activation_requires_admin": requires_admin or policy_admin,
        "provider_code_diffs": diff_list,
        "provider_code_diff_paths": diff_paths,
    }


def _apply_cached_provider_code_diffs(
    summary: ProposalReviewSummary,
    *,
    requires_admin: bool,
    raw_diffs: Sequence[Mapping[str, Any]],
    diff_paths: Mapping[str, int],
    access: BodyAccessContext | None,
) -> ProposalReviewSummary:
    """Attach cached ``requires_admin`` and staged Provider diffs in O(|provider members|)."""

    if not requires_admin and not raw_diffs:
        return summary
    from cruxible_client.contracts.proposal_summary import (
        ReviewedProviderCodeDiff,
        ReviewProviderDefinition,
    )

    can_read_body = (True if access is None else access.can_read_body) and summary.withheld is None
    parsed_diffs = tuple(
        ReviewedProviderCodeDiff.model_validate(item)
        if can_read_body
        else ReviewedProviderCodeDiff.model_validate(item).model_copy(
            update={"diff": None, "diff_truncated": False}
        )
        for item in raw_diffs
    )
    diff_by_provider_build = {(item.provider, item.build): item for item in parsed_diffs}
    diff_by_path = {
        path: parsed_diffs[idx]
        for path, idx in diff_paths.items()
        if isinstance(idx, int) and 0 <= idx < len(parsed_diffs)
    }
    updated_defs = []
    defs_changed = False
    for definition in summary.definitions:
        if isinstance(definition.detail, ReviewProviderDefinition):
            matched = diff_by_provider_build.get(
                (definition.detail.provider, definition.detail.build)
            )
            if matched is None:
                matched = diff_by_path.get(f"providers/{definition.detail.provider}.json")
            if matched is not None:
                detail = definition.detail.model_copy(
                    update={
                        "source_digest": matched.source_digest or definition.detail.source_digest,
                        "code_diff": matched.diff,
                    }
                )
                updated_defs.append(definition.model_copy(update={"detail": detail}))
                defs_changed = True
                continue
        updated_defs.append(definition)
    updates: dict[str, Any] = {
        "requires_admin": requires_admin,
        "code_diffs": parsed_diffs,
    }
    if defs_changed:
        updates["definitions"] = tuple(updated_defs)
    return summary.model_copy(update=updates)


def _fallback_blast_radius_targets(
    instance: PlaybillInstance,
    candidate: CandidateRecord,
    base_oid: str,
    tree_oid: str,
    proposal_id: str,
) -> list[dict[str, Any]]:
    """Derive blast-radius targets for cached review_builds predating blast_radius_targets."""

    from cruxible_core.service.discovery.blast_radius import proposal_member_blast_radius_target

    created_subjects = {
        member.path
        for member in candidate.members
        if member.artifact_kind == "subject" and member.disposition == "create"
    }
    _candidate_blobs: dict[str, bytes | None] = {}

    def read_candidate(path: str) -> bytes | None:
        if path not in _candidate_blobs:
            _candidate_blobs[path] = instance.proposal_blobs(
                tree_oid, (path,), proposal_id=proposal_id
            ).get(path)
        return _candidate_blobs[path]

    cardinality = claim_type_cardinality(read_candidate)
    targets: list[dict[str, Any]] = []
    claim_members = [m for m in candidate.members if m.artifact_kind == "claim"]
    for start in range(0, len(claim_members), BATCH_SIZE):
        batch = claim_members[start : start + BATCH_SIZE]
        paths = tuple(member.path for member in batch)
        base = instance.blobs_at(base_oid, paths)
        proposed = instance.proposal_blobs(tree_oid, paths, proposal_id=proposal_id)
        for member in batch:
            old = json.loads(base[member.path]) if member.path in base else None
            new = json.loads(proposed[member.path]) if member.path in proposed else None
            target = proposal_member_blast_radius_target(
                path=member.path,
                disposition=member.disposition,
                old=old,
                new=new,
                op=None,
                cardinality=cardinality,
            )
            if target is not None and not (
                target.get("kind") == "slot" and target.get("subject_path") in created_subjects
            ):
                targets.append(target)
    return targets


def _blast_radius_summary_dict(blast_radius: BlastRadius | None) -> dict[str, Any] | None:
    if blast_radius is None:
        return None
    return {
        "direct_count": blast_radius.direct_count,
        "transitive_count": blast_radius.transitive_count,
        "affected_subject_count": blast_radius.affected_subject_count,
        "max_depth_reached": blast_radius.max_depth_reached,
        "truncated": blast_radius.truncated,
        "truncated_reason": blast_radius.truncated_reason,
    }


def _rows(
    connection: sqlite3.Connection,
    digest: str,
    group: str,
    shared: dict[str, Any],
    after: str | None,
    limit: int,
) -> tuple[tuple[ReviewSummaryRow, ...], str | None]:
    key = _after(after, digest, group, [-1, ""])
    if (
        not isinstance(key, list)
        or len(key) != 2
        or not isinstance(key[0], int)
        or not isinstance(key[1], str)
    ):
        raise ProposalIntegrityError("Invalid row cursor; use this group's next_cursor")
    rows = connection.execute(
        "SELECT problem,path,data FROM review_rows WHERE candidate=? AND group_id=? "
        "AND (problem,path)>(?,?) ORDER BY problem,path LIMIT ?",
        (digest, group, *key, limit + 1),
    ).fetchall()
    result = []
    for _, _, data in rows[:limit]:
        row = json.loads(data)
        for side in ("before", "after"):
            if row[side] is not None:
                row[side] = {
                    name: value
                    for name, value in row[side].items()
                    if f"{side}.{name}" not in shared
                }
        result.append(ReviewSummaryRow.model_validate(row))
    return tuple(result), (
        _cursor(digest, group, list(rows[limit - 1][:2])) if len(rows) > limit else None
    )


def service_review_summary(
    instance: PlaybillInstance,
    *,
    proposal_id: str,
    evidence_only: bool = False,
    after: str | None = None,
    group: str | None = None,
    rows_after: str | None = None,
    limit: int = 5,
    groups_limit: int = 5,
    findings_after: str | None = None,
    access: BodyAccessContext | None = None,
    changes_from: int = 0,
    changes_limit: int = REVIEW_CHANGES_PAGE,
    definitions_from: int = 0,
    groups: bool = True,
    include_changes: bool = True,
    include_blast_radius: bool = True,
    full_ids: bool = False,
) -> ProposalReviewSummary:
    """Read bounded groups/rows; ``access`` decides restricted-derived values (C14).

    The reviewer's view pages by position: ``changes_from`` and
    ``definitions_from`` (the previous page's ``changes_next`` and
    ``definitions_next``). ``groups=False`` leaves out the grouped rows; any
    group or row cursor asks for them. ``include_changes=False`` omits the
    ``changes`` page unless ``changes_from > 0`` while preserving ``change_count``,
    ``changes_next`` and ``change_counts``. ``include_blast_radius=False`` keeps
    only ``blast_radius`` summary counts without its root/dependent lists. Cold
    reconstruction is atomic and candidate-local; a page reads its own rows and
    the text its shown changes cite (one body read per cited Capture body), never
    the instance."""
    evidence = instance.proposal_evidence()
    admission = evidence.read_admission(proposal_id)
    evaluation = evidence.read_evaluation(admission.proposal_id)
    digest = evaluation.candidate_digest
    if digest is None or evaluation.evaluated_tree_oid is None:
        diags = list(evaluation.diagnostics)
        codes = ", ".join(dict.fromkeys(d.code for d in diags))
        parts = [f"Refused proposal {admission.proposal_id} has no reviewable candidate"]
        if codes:
            parts.append(f"diagnostics: [{codes}]")
        if diags:
            parts.append(diags[0].message)
        parts.append(
            f"Inspect full refusal details with: cruxible get Proposal:{admission.proposal_id}"
        )
        raise ProposalIntegrityError("; ".join(parts))
    # Receipt cutoffs and item reasons belong to an admission, even when two
    # admissions carry the same candidate. Their caches and cursors must differ.
    # A build from before C14 records no cited Captures: its candidate values
    # are withheld from a reader without the key (fail closed).
    cache_key = f"{digest};{admission.proposal_id}"
    limit = max(1, min(limit, MAX_ROWS))
    groups_limit = max(1, min(groups_limit, MAX_GROUPS))
    changes_limit = max(1, min(changes_limit, REVIEW_CHANGES_PAGE_MAX))
    if group is not None and after is not None:
        raise ProposalIntegrityError("Choose group paging or row paging, using the returned cursor")
    if rows_after is not None and group is None:
        raise ProposalIntegrityError("Row paging requires its summary group")
    path = instance.proposal_review_projection_path()
    with closing(sqlite3.connect(path, timeout=60)) as connection:
        initialize_review_projection(connection, _SCHEMA)
        built = connection.execute(
            "SELECT b.counts,b.group_count,b.finding_count,w.metadata "
            "FROM review_builds b LEFT JOIN review_warm_meta w ON w.candidate=b.candidate "
            "WHERE b.candidate=?",
            (cache_key,),
        ).fetchone()
        if built is None:
            with connection:
                # Serialize only cold builders; warm pages take no write lock.
                connection.execute("BEGIN IMMEDIATE")
                built = connection.execute(
                    "SELECT b.counts,b.group_count,b.finding_count,w.metadata "
                    "FROM review_builds b LEFT JOIN review_warm_meta w ON w.candidate=b.candidate "
                    "WHERE b.candidate=?",
                    (cache_key,),
                ).fetchone()
                if built is None:
                    candidate = evidence.read_candidate(digest)
                    operation = evidence.item_reason_operation(admission)
                    reasons, reason_count, _ = (
                        ((), 0, None)
                        if operation is None
                        else evidence.item_reason_page(
                            operation, after=None, limit=MAX_ITEM_REASONS
                        )
                    )
                    with instance.refusal_index().review_receipts(
                        instance, admission.proposal_id
                    ) as (lookup, coverage):
                        _build(
                            connection,
                            instance,
                            candidate,
                            evaluation.evaluated_base_oid,
                            evaluation.evaluated_tree_oid,
                            admission.proposal_id,
                            cache_key=cache_key,
                            refusal_lookup=lookup,
                            metadata=dict(
                                required_tier=candidate.required_tier,
                                activation_policy=candidate.activation_policy,
                                approval_requirements=[
                                    r.model_dump(mode="json")
                                    for r in candidate.approval_requirements
                                ],
                                item_reasons=[
                                    _value({"path": r.path, "reason": r.reason}).model_dump(
                                        mode="json"
                                    )
                                    for r in reasons
                                ],
                                item_reason_count=reason_count,
                                prior_refusal_coverage=None
                                if coverage is None
                                else coverage.model_dump(mode="json"),
                            ),
                        )
                    built = connection.execute(
                        "SELECT b.counts,b.group_count,b.finding_count,w.metadata "
                        "FROM review_builds b LEFT JOIN review_warm_meta w "
                        "ON w.candidate=b.candidate WHERE b.candidate=?",
                        (cache_key,),
                    ).fetchone()
        assert built is not None
        groups = groups or after is not None or group is not None
        records: list[Any] = []
        if groups:
            if group is None:
                key = _after(after, cache_key, "groups", [-2, ""])
                if (
                    not isinstance(key, list)
                    or len(key) != 2
                    or not isinstance(key[0], int)
                    or not isinstance(key[1], str)
                ):
                    raise ProposalIntegrityError(
                        "Invalid group cursor; use this summary's next_cursor"
                    )
                records = connection.execute(
                    "SELECT priority,id,data FROM review_groups WHERE candidate=? "
                    "AND (priority,id)>(?,?) ORDER BY priority,id LIMIT ?",
                    (cache_key, *key, groups_limit + 1),
                ).fetchall()
            else:
                records = connection.execute(
                    "SELECT priority,id,data FROM review_groups WHERE candidate=? AND id=?",
                    (cache_key, group),
                ).fetchall()
                if not records:
                    raise ProposalIntegrityError(
                        "Unknown summary group; use a group from this candidate"
                    )
        result = []
        for _, group_id, raw in records[:groups_limit] if groups else ():
            data = json.loads(raw)
            rows, cursor = _rows(
                connection, cache_key, group_id, data["shared_fields"], rows_after, limit
            )
            result.append(ReviewSummaryGroup(group=group_id, rows=rows, next_cursor=cursor, **data))
        kinds = {
            kind: ReviewSummaryCounts.model_validate_json(counts)
            for kind, counts in connection.execute(
                "SELECT kind,counts FROM review_kinds WHERE candidate=? ORDER BY kind LIMIT ?",
                (cache_key, MAX_SUBJECT_KINDS),
            )
        }
        from cruxible_core.service.discovery.blast_radius import (
            proposal_blast_radius,
            proposal_blast_radius_with_slot_snapshot,
        )
        from cruxible_core.service.evidence.body_access import (
            NO_RESTRICTED_ACCESS,
            capture_access_resolver,
        )

        current_head = (
            instance.accepted_coordinate() if hasattr(instance, "accepted_coordinate") else None
        )
        current_head_oid = None if current_head is None else current_head.git_oid
        reader = access or NO_RESTRICTED_ACCESS

        warm_raw = built[3]
        warm_meta: dict[str, Any] | None = json.loads(warm_raw) if warm_raw is not None else None

        blast_warm_hit = False
        access_warm_hit = False
        provider_warm_hit = False
        blast_radius: BlastRadius | None = None
        precomputed_notice: BodyRestricted | None = None
        use_precomputed_notice = False
        cited_captures: object = None
        cached_requires_admin = False
        cached_code_diffs: Sequence[Mapping[str, Any]] = ()
        cached_code_diff_paths: Mapping[str, int] = {}

        if warm_meta is not None:
            provider_warm_hit = (
                warm_meta.get("provider_code_cache_version") == _PROVIDER_CODE_CACHE_VERSION
                and "activation_requires_admin" in warm_meta
            )
            blast_ready = bool(warm_meta.get("blast_radius_ready", False))
            blast_empty = bool(warm_meta.get("blast_radius_empty", False))
            if blast_ready and blast_empty:
                blast_radius = None
                blast_warm_hit = True
            elif (
                not include_blast_radius
                and current_head_oid is not None
                and blast_ready
                and "blast_radius_summary" in warm_meta
                and warm_meta.get("blast_radius_summary_at") == current_head_oid
            ):
                cached_summary = warm_meta.get("blast_radius_summary")
                blast_radius = (
                    None if cached_summary is None else BlastRadius.model_validate(cached_summary)
                )
                blast_warm_hit = True

            cited_present = bool(warm_meta.get("cited_captures_present", False))
            cited_empty = bool(warm_meta.get("cited_captures_empty", False))
            if reader.can_read_restricted:
                access_warm_hit = True
            elif not cited_present:
                precomputed_notice = BodyRestricted(provenance_unavailable=True)
                use_precomputed_notice = True
                access_warm_hit = True
            elif cited_empty:
                precomputed_notice = None
                use_precomputed_notice = True
                access_warm_hit = True
            elif (
                current_head_oid is not None
                and "cited_access_withheld" in warm_meta
                and warm_meta.get("cited_access_at") == current_head_oid
            ):
                cached_notice = warm_meta.get("cited_access_withheld")
                precomputed_notice = (
                    None if cached_notice is None else BodyRestricted.model_validate(cached_notice)
                )
                use_precomputed_notice = True
                access_warm_hit = True

        if warm_meta is not None and blast_warm_hit and access_warm_hit and provider_warm_hit:
            # Pure O(1) warm hit: never fetch or JSON-decode review_builds.metadata.
            change_count = int(warm_meta.get("change_count", 0))
            definition_count = int(warm_meta.get("definition_count", 0))
            guided_defs = warm_meta.get("guided_definitions", ())
            cached_requires_admin = bool(warm_meta.get("activation_requires_admin", False))
            cached_code_diffs = warm_meta.get("provider_code_diffs", ())
            cached_code_diff_paths = warm_meta.get("provider_code_diff_paths", {})
            metadata = {
                key: value
                for key, value in warm_meta.items()
                if key not in _WARM_INTERNAL_META_KEYS
            }
        else:
            cold_row = connection.execute(
                "SELECT metadata FROM review_builds WHERE candidate=?",
                (cache_key,),
            ).fetchone()
            assert cold_row is not None
            cold_meta: dict[str, Any] = json.loads(cold_row[0])
            cold_updates: dict[str, Any] = {}
            warm_updates: dict[str, Any] = {}

            change_count = int(cold_meta.get("change_count", 0))
            definition_count = int(cold_meta.get("definition_count", 0))
            guided_defs = cold_meta.get("guided_definitions", ())
            cited_captures = cold_meta.get("cited_captures")

            if (
                cold_meta.get("provider_code_cache_version") != _PROVIDER_CODE_CACHE_VERSION
                or "activation_requires_admin" not in cold_meta
            ):
                if hasattr(evidence, "read_candidate"):
                    rebuilt_cache = _build_provider_code_cache(
                        instance,
                        candidate=evidence.read_candidate(digest),
                        base_oid=evaluation.evaluated_base_oid,
                        tree_oid=evaluation.evaluated_tree_oid,
                        proposal_id=admission.proposal_id,
                    )
                    cold_updates.update(rebuilt_cache)
                    cached_requires_admin = bool(rebuilt_cache["activation_requires_admin"])
                    cached_code_diffs = rebuilt_cache["provider_code_diffs"]
                    cached_code_diff_paths = rebuilt_cache["provider_code_diff_paths"]
            else:
                cached_requires_admin = bool(cold_meta.get("activation_requires_admin", False))
                cached_code_diffs = cold_meta.get("provider_code_diffs", ())
                cached_code_diff_paths = cold_meta.get("provider_code_diff_paths", {})

            if not blast_warm_hit:
                blast_version = cold_meta.get("blast_radius_version")
                blast_targets = cold_meta.get("blast_radius_targets")
                resolved_at = cold_meta.get("blast_radius_resolved_at")
                resolved_targets = cold_meta.get("blast_radius_resolved")
                slots_truncated = bool(cold_meta.get("blast_radius_slots_truncated", False))
                if (
                    blast_version != _BLAST_RADIUS_CACHE_VERSION
                    or blast_targets is None
                    or resolved_targets is None
                ):
                    if hasattr(evidence, "read_candidate"):
                        raw_targets = _fallback_blast_radius_targets(
                            instance,
                            evidence.read_candidate(digest),
                            evaluation.evaluated_base_oid,
                            evaluation.evaluated_tree_oid,
                            admission.proposal_id,
                        )
                        blast_radius, new_at, new_resolved, new_truncated = (
                            proposal_blast_radius_with_slot_snapshot(
                                instance, raw_targets, head=current_head
                            )
                        )
                        cold_updates.update(
                            {
                                "blast_radius_version": _BLAST_RADIUS_CACHE_VERSION,
                                "blast_radius_targets": raw_targets,
                                "blast_radius_resolved_at": new_at,
                                "blast_radius_resolved": new_resolved,
                                "blast_radius_slots_truncated": new_truncated,
                            }
                        )
                        if current_head_oid is not None:
                            warm_updates["blast_radius_summary_at"] = current_head_oid
                            warm_updates["blast_radius_summary"] = _blast_radius_summary_dict(
                                blast_radius
                            )
                    elif blast_targets:
                        blast_radius = proposal_blast_radius(
                            instance, blast_targets, head=current_head
                        )
                elif blast_targets:
                    has_slots = any(
                        isinstance(item, Mapping) and item.get("kind") == "slot"
                        for item in blast_targets
                    )
                    if has_slots:
                        if (
                            current_head_oid is not None
                            and resolved_at == current_head_oid
                            and resolved_targets is not None
                        ):
                            blast_radius = proposal_blast_radius(
                                instance,
                                resolved_targets,
                                head=current_head,
                                pre_truncated=slots_truncated,
                            )
                        else:
                            blast_radius, new_at, new_resolved, new_truncated = (
                                proposal_blast_radius_with_slot_snapshot(
                                    instance, blast_targets, head=current_head
                                )
                            )
                            cold_updates.update(
                                {
                                    "blast_radius_resolved_at": new_at,
                                    "blast_radius_resolved": new_resolved,
                                    "blast_radius_slots_truncated": new_truncated,
                                }
                            )
                    else:
                        blast_radius = proposal_blast_radius(
                            instance, blast_targets, head=current_head
                        )
                    if current_head_oid is not None:
                        warm_updates["blast_radius_summary_at"] = current_head_oid
                        warm_updates["blast_radius_summary"] = _blast_radius_summary_dict(
                            blast_radius
                        )
                elif current_head_oid is not None:
                    warm_updates["blast_radius_summary_at"] = current_head_oid
                    warm_updates["blast_radius_summary"] = None

            if not access_warm_hit and not reader.can_read_restricted:
                if isinstance(cited_captures, list):
                    if not cited_captures:
                        precomputed_notice = None
                        use_precomputed_notice = True
                    else:
                        _items, computed_notice = capture_access_resolver(
                            instance, coordinate=current_head
                        ).withheld([str(item) for item in cited_captures], reader)
                        precomputed_notice = computed_notice
                        use_precomputed_notice = True
                        if current_head_oid is not None and (
                            computed_notice is None or not computed_notice.provenance_unavailable
                        ):
                            warm_updates["cited_access_at"] = current_head_oid
                            warm_updates["cited_access_withheld"] = (
                                None
                                if computed_notice is None
                                else computed_notice.model_dump(mode="json")
                            )
                else:
                    precomputed_notice = BodyRestricted(provenance_unavailable=True)
                    use_precomputed_notice = True

            if cold_updates:
                cold_meta.update(cold_updates)

            if warm_meta is None or cold_updates or warm_updates:
                persisted_warm = _build_warm_meta(cold_meta)
                if warm_meta is not None and current_head_oid is not None:
                    if (
                        "cited_access_withheld" in warm_meta
                        and warm_meta.get("cited_access_at") == current_head_oid
                    ):
                        persisted_warm["cited_access_at"] = current_head_oid
                        persisted_warm["cited_access_withheld"] = warm_meta["cited_access_withheld"]
                    if (
                        "blast_radius_summary" in warm_meta
                        and warm_meta.get("blast_radius_summary_at") == current_head_oid
                    ):
                        persisted_warm["blast_radius_summary_at"] = current_head_oid
                        persisted_warm["blast_radius_summary"] = warm_meta["blast_radius_summary"]
                persisted_warm.update(warm_updates)
                with connection:
                    if cold_updates:
                        connection.execute(
                            "UPDATE review_builds SET metadata=? WHERE candidate=?",
                            (_json(cold_meta), cache_key),
                        )
                    connection.execute(
                        "INSERT OR REPLACE INTO review_warm_meta VALUES (?,?)",
                        (cache_key, _json(persisted_warm)),
                    )

            metadata = {
                key: value
                for key, value in cold_meta.items()
                if key not in _COLD_ONLY_META_KEYS and key not in _WARM_INTERNAL_META_KEYS
            }
        if changes_from < 0 or definitions_from < 0:
            raise ProposalIntegrityError(
                "changes_from and definitions_from are positions: 0 or a page's *_next"
            )
        want_changes = include_changes or changes_from > 0
        change_records = (
            connection.execute(
                "SELECT position,data FROM review_changes WHERE candidate=? AND position>=? "
                "ORDER BY position LIMIT ?",
                (cache_key, changes_from, changes_limit + 1),
            ).fetchall()
            if want_changes
            else []
        )
        definition_records = connection.execute(
            "SELECT position,data FROM review_definitions WHERE candidate=? AND position>=? "
            "ORDER BY position LIMIT ?",
            (cache_key, definitions_from, REVIEW_DEFINITIONS_PAGE + 1),
        ).fetchall()
        count_records = connection.execute(
            "SELECT subject_kind,field,op,count FROM review_change_counts WHERE candidate=? "
            "ORDER BY subject_kind,field,op LIMIT ?",
            (cache_key, REVIEW_CHANGE_COUNTS_MAX + 1),
        ).fetchall()
        guidance = review_guidance(
            instance,
            guided_defs,
            line=None
            if admission.originating_line is None
            else admission.originating_line.identity.qualified,
        )
        findings_key = _after(findings_after, cache_key, "findings", -1)
        if not isinstance(findings_key, int):
            raise ProposalIntegrityError("Invalid findings cursor; use findings_next_cursor")
        findings = connection.execute(
            "SELECT position,data FROM review_findings WHERE candidate=? "
            "AND position>? ORDER BY position LIMIT ?",
            (cache_key, findings_key, MAX_FINDINGS + 1),
        ).fetchall()
        from cruxible_core.service.claims.shorten_payloads import shorten_blast_radius

        if blast_radius is not None:
            if include_blast_radius:
                if not full_ids:
                    blast_radius = shorten_blast_radius(blast_radius)
            else:
                blast_radius = BlastRadius(
                    direct_count=blast_radius.direct_count,
                    transitive_count=blast_radius.transitive_count,
                    affected_subject_count=blast_radius.affected_subject_count,
                    max_depth_reached=blast_radius.max_depth_reached,
                    truncated=blast_radius.truncated,
                    truncated_reason=blast_radius.truncated_reason,
                )
        reason_counts = instance.refusal_index().rejection_reason_counts(
            instance, limit=MAX_GROUPS + 1
        )
        reasons_truncated = len(reason_counts) > MAX_GROUPS
        if reasons_truncated:
            reason_counts.popitem()
        if evidence_only:
            # Leave cached, shared metadata untouched for subsequent full reviews.
            metadata = {**metadata, "item_reasons": [], "item_reason_count": 0}
        summary = ProposalReviewSummary(
            rejection_reason_counts=reason_counts,
            rejection_reason_counts_truncated=reasons_truncated,
            proposal_id=admission.proposal_id,
            candidate_digest=digest,
            settlement_base=AcceptedCoordinate.from_internal(
                instance.coordinate_for_oid(evaluation.evaluated_base_oid)
            ),
            originating_line=admission.originating_line,
            rationale=None
            if evidence_only or admission.rationale is None
            else _value(admission.rationale),
            counts=ReviewSummaryCounts.model_validate_json(built[0]),
            subject_kinds=kinds,
            subject_kinds_truncated=metadata["subject_kind_count"] > len(kinds),
            **metadata,
            findings=tuple(
                ReviewSummaryValue.model_validate_json(row[1]) for row in findings[:MAX_FINDINGS]
            ),
            finding_count=built[2],
            findings_next_cursor=(
                _cursor(cache_key, "findings", findings[MAX_FINDINGS - 1][0])
                if len(findings) > MAX_FINDINGS
                else None
            ),
            guidance=guidance,
            blast_radius=blast_radius,
            groups=tuple(result),
            group_count=built[1],
            next_cursor=(
                _cursor(cache_key, "groups", list(records[groups_limit - 1][:2]))
                if groups and len(records) > groups_limit
                else None
            ),
            change_count=change_count,
            changes_next=(
                (change_records[changes_limit][0] if len(change_records) > changes_limit else None)
                if want_changes
                else (0 if change_count > 0 else None)
            ),
            change_counts=tuple(
                ReviewChangeCount(subject_kind=kind, field=field or None, op=op, count=count)
                for kind, field, op, count in count_records[:REVIEW_CHANGE_COUNTS_MAX]
            ),
            change_counts_truncated=len(count_records) > REVIEW_CHANGE_COUNTS_MAX,
            definitions=tuple(
                ReviewDefinition.model_validate_json(data)
                for _, data in definition_records[:REVIEW_DEFINITIONS_PAGE]
            ),
            definition_count=definition_count,
            definitions_next=(
                definition_records[REVIEW_DEFINITIONS_PAGE][0]
                if len(definition_records) > REVIEW_DEFINITIONS_PAGE
                else None
            ),
        )
    summary = withhold_summary_values(
        instance,
        summary,
        cited_captures,
        access,
        precomputed_notice=precomputed_notice,
        use_precomputed_notice=use_precomputed_notice,
    )
    summary = _apply_cached_provider_code_diffs(
        summary,
        requires_admin=cached_requires_admin,
        raw_diffs=cached_code_diffs,
        diff_paths=cached_code_diff_paths,
        access=access,
    )
    return _with_changes(
        instance,
        summary,
        admission,
        [json.loads(data) for _, data in change_records[:changes_limit]],
        access,
        evidence_only=evidence_only,
        full_ids=full_ids,
    )


def _with_changes(
    instance: PlaybillInstance,
    summary: ProposalReviewSummary,
    admission: Any,
    rows: list[dict[str, Any]],
    access: BodyAccessContext | None,
    *,
    evidence_only: bool,
    full_ids: bool,
) -> ProposalReviewSummary:
    """The page's value changes, each with its citations and item reason.

    A withheld summary (C14) keeps each change's op, Subject, field, Claim and
    before value; the proposed value, verdict, cited text and reason go.
    Cited text needs body read (``access.can_read_body``).
    """

    if not rows:
        return summary
    withheld = summary.withheld is not None
    evidence = instance.proposal_evidence()
    operation = None if evidence_only or withheld else evidence.item_reason_operation(admission)
    loaded_reasons = (
        {}
        if operation is None
        else evidence.read_item_reasons(
            operation,
            [str(row["path"]) for row in rows if "path" in row],
        )
    )

    def reason(path: str) -> str | None:
        record = loaded_reasons.get(path)
        return None if record is None else record.reason

    cited = CitedText(
        instance,
        access or BodyAccessContext(principal_id="anonymous"),
        withheld=withheld,
        evidence_only=evidence_only,
    )
    built_changes = [
        review_change(row, cited=cited, reason=reason, withheld=withheld, full_ids=full_ids)
        for row in rows
    ]
    hoisted_changes, citation_pool, text_pool = _hoist_repeated_citations(built_changes)
    return summary.model_copy(
        update={
            "changes": hoisted_changes,
            "citations": citation_pool,
            "cited_texts": text_pool,
        }
    )


_MIN_HOIST_TEXT_LEN = 40


def _hoist_repeated_citations(
    changes: list[ReviewChange],
) -> tuple[tuple[ReviewChange, ...], dict[str, ReviewCitation], dict[str, str]]:
    """Hoist repeated ``ReviewCitation`` entries and repeated excerpt texts on one page.

    1. When identical ``ReviewCitation`` objects (including ``capture``) appear 2+ times
       on the page, hoist them into ``citations`` and replace that change's citations
       with ``citation_refs`` in original order.
    2. When distinct Captures (for example sibling workspace-file Claims with distinct
       ``CAP-`` handles) share an identical ``text`` excerpt (>= 40 chars) 2+ times
       across the serialized ``ReviewCitation`` objects on the page, hoist that text
       into ``cited_texts`` and point ``text_ref`` at it while keeping every Claim's
       own ``capture`` handle, ``source``, ``section``, and ``origin`` intact.
    """

    key_counts: dict[str, int] = {}
    per_change: list[list[tuple[str, ReviewCitation]]] = []
    for item in changes:
        entries: list[tuple[str, ReviewCitation]] = []
        for citation in item.citations:
            key = canonical_json(citation.model_dump(mode="json"))
            key_counts[key] = key_counts.get(key, 0) + 1
            entries.append((key, citation))
        per_change.append(entries)

    repeated = {key for key, count in key_counts.items() if count >= 2}
    pool: dict[str, ReviewCitation] = {}
    key_to_ref: dict[str, str] = {}
    if repeated:
        step1: list[ReviewChange] = []
        for item, entries in zip(changes, per_change, strict=True):
            if not any(key in repeated for key, _ in entries):
                step1.append(item)
                continue
            refs: list[str] = []
            for key, citation in entries:
                ref = key_to_ref.get(key)
                if ref is None:
                    ref = f"c{len(pool) + 1}"
                    key_to_ref[key] = ref
                    pool[ref] = citation
                refs.append(ref)
            step1.append(item.model_copy(update={"citations": (), "citation_refs": tuple(refs)}))
    else:
        step1 = list(changes)

    text_counts: dict[str, int] = {}
    for citation in pool.values():
        if citation.text is not None and len(citation.text) >= _MIN_HOIST_TEXT_LEN:
            text_counts[citation.text] = text_counts.get(citation.text, 0) + 1
    for item in step1:
        for citation in item.citations:
            if citation.text is not None and len(citation.text) >= _MIN_HOIST_TEXT_LEN:
                text_counts[citation.text] = text_counts.get(citation.text, 0) + 1

    repeated_texts = {text for text, count in text_counts.items() if count >= 2}
    if not repeated_texts:
        return tuple(step1), pool, {}

    text_pool: dict[str, str] = {}
    text_to_ref: dict[str, str] = {}

    def _dedup_text(citation: ReviewCitation) -> ReviewCitation:
        if citation.text is None or citation.text not in repeated_texts:
            return citation
        ref = text_to_ref.get(citation.text)
        if ref is None:
            ref = f"t{len(text_pool) + 1}"
            text_to_ref[citation.text] = ref
            text_pool[ref] = citation.text
        return citation.model_copy(update={"text": None, "text_ref": ref})

    pool = {ref: _dedup_text(cit) for ref, cit in pool.items()}
    final_changes = tuple(
        item.model_copy(update={"citations": tuple(_dedup_text(c) for c in item.citations)})
        if item.citations and any(c.text in repeated_texts for c in item.citations)
        else item
        for item in step1
    )
    return final_changes, pool, text_pool


def withhold_summary_values(
    instance: PlaybillInstance,
    summary: ProposalReviewSummary,
    cited_captures: object,
    access: BodyAccessContext | None,
    *,
    precomputed_notice: BodyRestricted | None = None,
    use_precomputed_notice: bool = False,
) -> ProposalReviewSummary:
    """A summary without candidate values extracted from restricted Captures (C14).

    When a candidate Claim cites a Capture withheld from the reader, every
    proposed (``after``) value, shared candidate field, proposed definition
    field, finding and item reason goes (a definition keeps its kind, name and
    action); accepted (``before``) values, counts, groups, digests and the
    candidate digest a signer signs stay. A build without its cited Captures
    withholds (fail closed).
    """

    from cruxible_core.service.evidence.body_access import (
        NO_RESTRICTED_ACCESS,
        capture_access_resolver,
    )

    reader = access or NO_RESTRICTED_ACCESS
    if reader.can_read_restricted:
        return summary
    if use_precomputed_notice:
        notice = precomputed_notice
    elif isinstance(cited_captures, list):
        if not cited_captures:
            notice = None
        else:
            _items, notice = capture_access_resolver(instance).withheld(
                [str(item) for item in cited_captures], reader
            )
    else:
        notice = BodyRestricted(provenance_unavailable=True)
    if notice is None:
        return summary
    # A note's accepted version names the same restricted section, so a note
    # group keeps no field on either side.
    groups = tuple(
        group.model_copy(
            update={
                "shared_fields": {
                    key: value
                    for key, value in group.shared_fields.items()
                    if not key.startswith("after.") and group.artifact_kind != "note"
                },
                "rows": tuple(
                    row.model_copy(
                        update={
                            "before": None
                            if row.before is None
                            else ({} if group.artifact_kind == "note" else row.before),
                            "after": None if row.after is None else {},
                            "findings": (),
                        }
                    )
                    for row in group.rows
                ),
            }
        )
        for group in summary.groups
    )
    # A proposed definition's fields can copy restricted text too (a Runbook
    # description): it keeps its kind, name and action, like a withheld change
    # keeps its op, Subject and field.
    definitions = tuple(
        item.model_copy(update={"detail": None, "changed": ()}) for item in summary.definitions
    )
    return summary.model_copy(
        update={
            "groups": groups,
            "definitions": definitions,
            "findings": (),
            "item_reasons": (),
            "withheld": notice,
        }
    )
