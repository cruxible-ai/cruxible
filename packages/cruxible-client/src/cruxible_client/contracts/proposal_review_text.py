"""Client-side human text renderers for detailed ProposalReview records."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from cruxible_client.contracts.errors import ProposalIntegrityError
from cruxible_client.contracts.semantic_delta import semantic_field_delta
from cruxible_client.contracts.text_display import rejection_reason_lines

_CHANGE_LINES_SHOWN = 20
_NOTE_REFS: Mapping[str, str] = {
    "generation": "refs/notes/cruxible-gen",
    "evaluation": "refs/notes/cruxible-eval",
    "approval": "refs/notes/cruxible-approval",
}


def _field(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, Mapping):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _citation_ids(artifact: Mapping[str, Any] | None) -> set[str]:
    backing = (artifact or {}).get("backing") or {}
    return {
        str(item["citation_id"])
        for item in backing.get("citations", ())
        if isinstance(item, Mapping) and isinstance(item.get("citation_id"), str)
    }


def _drops_citation(old: Mapping[str, Any] | None, new: Mapping[str, Any] | None) -> bool:
    return not _citation_ids(old) <= _citation_ids(new)


def _prior_refusal_lines(review: Any) -> list[str]:
    lines: list[str] = []
    coverage = review.prior_refusal_coverage
    if coverage is not None:
        lines.extend(
            (
                "",
                "Earlier refusals are being indexed: retirements are covered through "
                f"generation {coverage.indexed_through_generation} of "
                f"{coverage.accepted_generation}.",
            )
        )
    for member in review.members:
        for receipt in member.prior_refusals:
            if not lines:
                lines.extend(("", "Earlier refusals of the same statement on the same evidence:"))
            verb = "retired" if receipt.kind == "claim_retired" else "rejected"
            subject = (
                f"Claim {receipt.claim_id}"
                if receipt.kind == "claim_retired"
                else f"proposal {receipt.proposal_id} (Claim {receipt.claim_id})"
            )
            code = "" if receipt.reason_code is None else f" [{receipt.reason_code}]"
            lines.append(
                f"  {member.path}: {subject} {verb} by {receipt.decided_by} "
                f"at {receipt.decided_at}{code}"
            )
            if receipt.rationale:
                lines.extend(f"    {line}" for line in receipt.rationale.splitlines())
    return lines


def _item_reason_lines(review: Any) -> list[str]:
    if not review.item_reasons:
        return []
    lines = ["", f"Item reasons ({len(review.item_reasons)} of {review.item_reason_count}):"]
    for item in review.item_reasons:
        lines.append(f"  {item.path}:")
        lines.extend(f"    {line}" for line in item.reason.splitlines())
    if review.item_reasons_next_cursor is not None:
        lines.append(f"  More: --item-reasons-after {review.item_reasons_next_cursor}")
    return lines


def _address_ref(address: object) -> str | None:
    if not isinstance(address, Mapping):
        return None
    path = address.get("artifact_path")
    if not isinstance(path, str) or not path.startswith("subjects/"):
        return None
    return path.removeprefix("subjects/").removesuffix(".json")


def _claim_object_text(statement: Mapping[str, object]) -> str:
    claim_object = statement.get("object")
    if not isinstance(claim_object, Mapping):
        return "?"
    if claim_object.get("kind") == "subject":
        return _address_ref(claim_object.get("address")) or "?"
    if claim_object.get("kind") == "literal":
        value = claim_object.get("value")
        return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    if claim_object.get("kind") == "none":
        of = claim_object.get("of")
        return (
            "none"
            if not isinstance(of, Mapping)
            else f"none of {_claim_object_text({'object': of})}"
        )
    return f"<{claim_object.get('kind')}>"


def _claim_change_line(member: Any) -> str | None:
    candidate = member.candidate_semantic_artifact
    base = member.base_semantic_artifact
    current = candidate if candidate is not None else base
    if current is None:
        return None
    statement = current.get("statement")
    if not isinstance(statement, Mapping):
        return None
    subject = _address_ref(statement.get("subject"))
    predicate = statement.get("predicate")
    if subject is None or not isinstance(predicate, str):
        return None
    kind = subject.rpartition("/")[0]
    field = predicate.removeprefix(f"{kind}.") if predicate.startswith(f"{kind}.") else predicate
    identity = current.get("identity")
    claim = identity.get("name") if isinstance(identity, Mapping) else None
    lifecycle = candidate.get("lifecycle") if candidate is not None else None
    retired = candidate is None or (
        isinstance(lifecycle, Mapping) and lifecycle.get("state") != "live"
    )
    base_statement = base.get("statement") if base is not None else None
    if retired:
        line = f"retire {subject} {field}: {_claim_object_text(statement)}"
    elif isinstance(base_statement, Mapping) and base_statement.get("object") == statement.get(
        "object"
    ):
        verb = "rebind" if _drops_citation(base, candidate) else "reobserve"
        line = f"{verb} {subject} {field}: {_claim_object_text(statement)} (value unchanged)"
    elif isinstance(base_statement, Mapping):
        line = (
            f"set {subject} {field}: {_claim_object_text(base_statement)} -> "
            f"{_claim_object_text(statement)}"
        )
    else:
        line = f"set {subject} {field}: {_claim_object_text(statement)}"
    return line + (f"  [{claim}]" if isinstance(claim, str) else "")


def proposal_change_lines(review: Any) -> list[str]:
    """What the change set does, one line per member, Claims as the write verbs print them."""

    rows: list[str] = []
    for member in review.members:
        line = _claim_change_line(member) if member.artifact_kind == "claim" else None
        if line is None:
            line = f"{member.disposition} {member.artifact_kind} {member.path}"
        if member.closure_role != "authored":
            line += f"  ({member.closure_role.replace('_', ' ')})"
        rows.append(line)
    shown = [f"  {row}" for row in rows[:_CHANGE_LINES_SHOWN]]
    if len(rows) > _CHANGE_LINES_SHOWN:
        shown.append(
            f"  ... and {len(rows) - _CHANGE_LINES_SHOWN} more (--json lists every member)"
        )
    lines: list[str] = []
    if review.rationale is not None:
        lines.extend(("Why:", *(f"  {line}" for line in review.rationale.splitlines())))
    lines.extend((f"Changes ({len(rows)}):", *shown))
    return lines


def _compiler_upgrade_lines(review: Any) -> list[str]:
    notice = review.compiler_upgrade
    if notice is None:
        return []
    source = notice.source_revision or notice.source_compiler_digest
    target = notice.target_revision or notice.target_compiler_digest
    return [
        "",
        f"Compiler upgrade: {source} -> {target}",
        f"Target compiler: {notice.target_compiler_digest}",
        notice.message,
    ]


def _originating_line_lines(review: Any) -> list[str]:
    origin = review.originating_line
    return (
        []
        if origin is None
        else [f"Originating Line: {origin.identity.qualified} {origin.artifact_digest}"]
    )


def _guidance_lines(review: Any) -> list[str]:
    return [
        f"Guidance for {item.definition}: {item.document}"
        + ("" if item.title is None else f" ({item.title})")
        for item in review.guidance
    ]


def _blast_radius_lines(review: Any) -> list[str]:
    if review.blast_radius is None:
        return []
    from cruxible_client.contracts.get_text import blast_radius_lines

    return blast_radius_lines(review.blast_radius, header="Blast radius")


def render_proposal_review_pointer(review: Any) -> str:
    """Point a reviewer at the ledger instead of re-rendering the ledger."""

    key = review.proposal_id.removeprefix("sha256:")
    return (
        "\n".join(
            (
                f"Proposal: {review.proposal_id}",
                f"Candidate: {review.candidate_digest}",
                f"Settlement base OID: {review.base_oid}",
                *_originating_line_lines(review),
                "",
                *proposal_change_lines(review),
                *_guidance_lines(review),
                *_blast_radius_lines(review),
                *_compiler_upgrade_lines(review),
                *_item_reason_lines(review),
                *_prior_refusal_lines(review),
                *rejection_reason_lines(review.rejection_reason_counts),
                "",
                "Review this proposal in the ledger, in the attached workspace:",
                f"  git diff cruxible-ledger/accepted...cruxible-ledger/proposals/{key}",
                "",
                "The daemon's own records are notes on that same commit:",
                (
                    f"  git notes --ref={_NOTE_REFS['evaluation']} "
                    f"show cruxible-ledger/proposals/{key}"
                ),
                f"  git notes --ref={_NOTE_REFS['approval']} show cruxible-ledger/proposals/{key}",
                "",
                "From a clone of the ledger mirror instead (its URL is in cruxible orient),",
                "fetch the notes once and read them off the proposal branch:",
                "  git fetch origin '+refs/notes/*:refs/notes/*'",
                f"  git diff origin/main...origin/proposals/{key}",
                "",
                "For the structured read, add --json.",
            )
        )
        + "\n"
    )


def _required_approvals_text(review: Any) -> str:
    approval_requirements = _field(review.candidate, "approval_requirements", ()) or ()
    required = ", ".join(
        f"{_field(item, 'minimum_distinct_signers')} {_field(item, 'role')}"
        for item in approval_requirements
    )
    if required:
        return required
    if review.compiler_upgrade is not None:
        return "one signature from any active ordinary principal, the proposer included"
    complete_members = review.complete_members or ()
    return (
        f"{review.provenance.get('actor_id', 'the proposing actor')}'s "
        "own signature (lifecycle actor binding)"
        if all(
            _field(member, "artifact_kind") == "principal-lifecycle" for member in complete_members
        )
        and complete_members
        else "none"
    )


def render_approval_summary(
    review: Any,
    summary: Any,
    *,
    file_paths: Mapping[str, str] | None = None,
) -> str:
    """What `proposal approve` shows before signing."""

    from cruxible_client.contracts.text_display import render_review_summary

    if summary.candidate_digest != review.candidate_digest:
        raise ProposalIntegrityError(
            "the review summary names another candidate than the one being signed; "
            "rerun proposal approve"
        )
    lines = [
        render_review_summary(
            summary,
            command=f"cruxible proposal review {review.proposal_id}",
            file_paths=file_paths,
        ),
        "Required approvals: " + _required_approvals_text(review),
        *_compiler_upgrade_lines(review),
        *_prior_refusal_lines(review),
    ]
    return "\n".join(lines) + "\n"


def render_proposal_review(review: Any) -> str:
    """Render the exact candidate a signer is about to attest to."""

    required_tier = _field(review.candidate, "required_tier")
    activate_tier = "admin" if bool(_field(review, "requires_admin", False)) else "graph_write"
    lines = [
        f"Proposal: {review.proposal_id}",
        f"Candidate: {review.candidate_digest}",
        *_originating_line_lines(review),
        f"Parent semantic root: {review.parent_semantic_root}",
        f"Settlement base OID: {review.base_oid}",
        f"Proposal admission tier: {required_tier}",
        "Approve requires: graph_write",
        f"Activate requires: {activate_tier}",
        "Required approvals: " + _required_approvals_text(review),
    ]
    if review.rationale is not None:
        lines.extend(("", "Rationale:", *(f"  {line}" for line in review.rationale.splitlines())))
    lines.extend(_compiler_upgrade_lines(review))
    lines.extend(_blast_radius_lines(review))
    lines.extend(_item_reason_lines(review))
    lines.extend(_prior_refusal_lines(review))
    lines.extend(rejection_reason_lines(review.rejection_reason_counts))
    if review.projection_evidence is not None:
        evidence = review.projection_evidence
        evidence_note = (
            f"used@{evidence.coordinate.git_oid}"
            if evidence.status == "used" and evidence.coordinate is not None
            else f"rejected:{evidence.reason}"
        )
        lines.extend(("", f"Projection evidence: {evidence_note}."))
    if review.projection_advisory is not None:
        lines.extend(("", f"Projection advisory: {review.projection_advisory.message}."))
    for document in review.documents:
        title = _field(document, "title")
        doc_kind = _field(document, "document_kind")
        base_body_digest = _field(document, "base_body_digest")
        candidate_body_digest = _field(document, "candidate_body_digest")
        doc_path = _field(document, "path")
        readable_diff = _field(document, "readable_diff")
        diff_unavailable_reason = _field(document, "diff_unavailable_reason")
        lines.extend(
            (
                "",
                f"{title} ({doc_kind})",
                f"Body: {base_body_digest or '<new>'} -> {candidate_body_digest}",
                f"Path: {doc_path}",
            )
        )
        if readable_diff is not None:
            lines.extend(("", readable_diff.rstrip("\n")))
        elif diff_unavailable_reason is not None:
            lines.append(f"Diff unavailable: {diff_unavailable_reason}")
    non_documents = tuple(member for member in review.members if member.artifact_kind != "document")
    for member in non_documents:
        lines.extend(
            (
                "",
                f"{member.path} ({member.artifact_kind})",
                f"Closure role: {member.closure_role}",
                "Artifact: "
                f"{member.predecessor_artifact_digest or '<new>'} -> "
                f"{member.candidate_artifact_digest or '<deleted>'}",
                f"Law: {member.law_identifier} ({member.law_digest})",
            )
        )
    _ordinary_body_redactions = frozenset({"body", "readable_diff", "source_mapping"})
    has_withheld = getattr(review, "withheld", None) is not None
    has_semantic_redaction = any(
        item not in _ordinary_body_redactions for item in review.redactions
    )
    semantic_withheld = has_withheld or has_semantic_redaction
    for member in review.members:
        lines.extend(("", f"Semantic delta: {member.path}"))
        delta_rows = member.semantic_delta
        is_create_or_delete = (member.base_semantic_artifact is None) != (
            member.candidate_semantic_artifact is None
        )
        if not delta_rows and not semantic_withheld and is_create_or_delete:
            delta_rows = semantic_field_delta(
                member.base_semantic_artifact or {},
                member.candidate_semantic_artifact or {},
            )
        if not delta_rows:
            disposition = member.disposition
            if disposition not in {"create", "delete"}:
                if (
                    member.base_semantic_artifact is None
                    and member.candidate_semantic_artifact is not None
                ):
                    disposition = "create"
                elif (
                    member.base_semantic_artifact is not None
                    and member.candidate_semantic_artifact is None
                ):
                    disposition = "delete"
            if semantic_withheld or (
                disposition in {"create", "delete"}
                and member.base_semantic_artifact is None
                and member.candidate_semantic_artifact is None
                and bool(review.redactions)
            ):
                lines.append(f"  ({disposition}; semantic field detail withheld due to redaction)")
            elif disposition in {"create", "delete"}:
                lines.append(f"  ({disposition}; no semantic fields)")
            else:
                lines.append("  (no semantic field changes)")
            continue
        for row in delta_rows:
            before = (
                "<absent>"
                if row.before.state == "absent"
                else json.dumps(row.before.value, sort_keys=True, ensure_ascii=False)
            )
            after = (
                "<absent>"
                if row.after.state == "absent"
                else json.dumps(row.after.value, sort_keys=True, ensure_ascii=False)
            )
            lines.append(f"  {row.field_path or '/'}: {before} -> {after}")
    return "\n".join(lines) + "\n"


__all__ = [
    "proposal_change_lines",
    "render_approval_summary",
    "render_proposal_review",
    "render_proposal_review_pointer",
]
