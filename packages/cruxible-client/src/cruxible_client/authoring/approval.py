"""Review-bound approval conveniences; authority remains with the served verifier."""

from __future__ import annotations

import base64
import binascii
import json
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from pydantic import TypeAdapter

from cruxible_client import contracts as api
from cruxible_client._error_base import CoreError
from cruxible_client.authoring.sdk_types import SdkError
from cruxible_client.authoring.signing import ApprovalSigner
from cruxible_client.contracts.attestations import (
    ApprovalAttestation,
    ApprovalStatement,
    approval_digest,
    approval_statement_bytes,
    parse_approval_attestation,
)
from cruxible_client.contracts.candidates import (
    CandidateMemberLawEvidence,
    CandidateRecord,
    candidate_digest,
)
from cruxible_client.contracts.canonical import Sha256Value, canonical_bytes
from cruxible_client.contracts.errors import (
    ProposalStale,
    ReviewedCandidateChanged,
    SigningKeyError,
)
from cruxible_client.contracts.primitives import canonical_json
from cruxible_client.contracts.proposal_summary import (
    REVIEW_CHANGES_PAGE,
    REVIEW_CHANGES_PAGE_MAX,
)
from cruxible_client.contracts.repair_spelling import render_repair
from cruxible_client.contracts.types import PrincipalRecord
from cruxible_client.contracts.webauthn import verify_webauthn_es256_assertion

if TYPE_CHECKING:
    from cruxible_client.authoring.sdk import Cruxible

_CANDIDATE: TypeAdapter[CandidateRecord] = TypeAdapter(CandidateRecord)


class ApprovalReviewMismatch(SdkError):
    """A local approval binding failed; no replacement candidate is auto-reviewed."""

    code = "cruxible.sdk.approval_review_mismatch"
    repair = (
        "Review this proposal again and explicitly approve that review with the configured signer."
    )

    def __init__(self, message: str) -> None:
        super().__init__(f"{message}. Repair: {self.repair}")


@dataclass(frozen=True, slots=True)
class ReviewedProposal:
    """Immutable review snapshot bound to its originating SDK session and instance.

    Inspect ``details`` before approval. Each access returns a detached public
    contract; editing that copy cannot change the candidate this token identifies.
    """

    _owner: Cruxible = field(repr=False, compare=False)
    _instance_id: str = field(repr=False)
    _snapshot: bytes = field(repr=False)
    proposal_id: str
    candidate_digest: str
    _summary: bytes = field(default=b"", repr=False, compare=False)

    @property
    def details(self) -> api.ProposalReview:
        return api.ProposalReview.model_validate_json(self._snapshot)

    @property
    def summary(self) -> api.ProposalReviewSummary:
        """The reviewer's view of this same candidate: value changes, what they cite,
        definitions (its first page), as ``cruxible proposal review`` prints it."""

        return api.ProposalReviewSummary.model_validate_json(self._summary)

    def __str__(self) -> str:
        """The review as ``cruxible proposal review`` prints it; no request is made.

        A cited file reads as its path in the connection's workspace catalog.
        """

        from cruxible_client.contracts.text_display import render_review_summary

        return render_review_summary(self.summary, file_paths=self._owner._display_file_paths())

    def __repr__(self) -> str:
        """The first line of what the CLI prints (S1); ``details`` is the whole review."""

        from cruxible_client.contracts.text_display import one_line_repr

        return one_line_repr(self)


@dataclass(frozen=True, slots=True)
class ReviewedProposalPage:
    """One bounded page of a proposal review, locked to one exact candidate digest.

    Iterate through large proposals without downloading the full proposal::

        page1 = proposal.review(limit=50)
        if page1.next_cursor:
            page2 = proposal.review(
                limit=50,
                cursor=page1.next_cursor,
                candidate_digest=page1.candidate_digest,
            )

    Approve using ``proposal.approve(signer=cx.signer(), reviewed=page1)`` or
    ``proposal.approve(signer=cx.signer(), candidate_digest=page1.candidate_digest)``.
    """

    _owner: Cruxible = field(repr=False, compare=False)
    _instance_id: str = field(repr=False)
    proposal_id: str
    candidate_digest: str
    _summary: bytes = field(repr=False, compare=False)
    changes: tuple[api.ReviewChange, ...] = ()
    definitions: tuple[api.ReviewDefinition, ...] = ()
    change_count: int = 0
    definition_count: int = 0
    next_cursor: str | None = None
    limit: int = REVIEW_CHANGES_PAGE

    @property
    def summary(self) -> api.ProposalReviewSummary:
        """The detached bounded ``ProposalReviewSummary`` for this page."""
        return api.ProposalReviewSummary.model_validate_json(self._summary)

    @property
    def items(self) -> tuple[api.ReviewChange | api.ReviewDefinition, ...]:
        """All value changes and definitions returned on this page."""
        return (*self.changes, *self.definitions)

    @property
    def truncated(self) -> bool:
        """Whether more pages remain behind ``next_cursor``."""
        return self.next_cursor is not None

    @property
    def settlement_base(self) -> api.AcceptedCoordinate:
        """The accepted coordinate this candidate was evaluated against."""
        return self.summary.settlement_base

    @property
    def counts(self) -> api.ReviewSummaryCounts:
        """Total created/revised/retired member counts for the whole candidate."""
        return self.summary.counts

    @property
    def blast_radius(self) -> api.BlastRadius | None:
        """Blast-radius summary for this candidate (counts always present when applicable)."""
        return self.summary.blast_radius

    def __str__(self) -> str:
        """The review page as ``cruxible proposal review`` prints it; no request is made."""

        from cruxible_client.contracts.text_display import render_review_summary

        return render_review_summary(self.summary, file_paths=self._owner._display_file_paths())

    def __repr__(self) -> str:
        """The first line of what the CLI prints (S1); fields hold the page."""

        from cruxible_client.contracts.text_display import one_line_repr

        return one_line_repr(self)


def _encode_review_cursor(
    *,
    proposal_id: str,
    candidate_digest_value: str,
    changes_from: int | None,
    definitions_from: int | None,
    definitions_skip: int,
) -> str:
    payload = {
        "v": 1,
        "proposal_id": proposal_id,
        "candidate_digest": candidate_digest_value,
        "changes_from": changes_from,
        "definitions_from": definitions_from,
        "definitions_skip": definitions_skip,
    }
    return base64.urlsafe_b64encode(canonical_json(payload).encode("utf-8")).decode("ascii")


def _decode_review_cursor(
    cursor: str,
) -> tuple[str, str, int | None, int | None, int]:
    if not isinstance(cursor, str) or not cursor or len(cursor) > 4096:
        raise ApprovalReviewMismatch("Invalid proposal review cursor")
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        decoded = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")))
        if not isinstance(decoded, dict) or decoded.get("v") != 1:
            raise ValueError("unsupported cursor version")
        pid = decoded["proposal_id"]
        digest = decoded["candidate_digest"]
        changes_from = decoded["changes_from"]
        definitions_from = decoded["definitions_from"]
        definitions_skip = decoded.get("definitions_skip", 0)
        if not isinstance(pid, str) or not pid:
            raise ValueError("missing proposal_id")
        if not isinstance(digest, str):
            raise ValueError("missing candidate_digest")
        Sha256Value.from_tagged(digest)
        for offset in (changes_from, definitions_from):
            if offset is not None and (
                isinstance(offset, bool) or not isinstance(offset, int) or offset < 0
            ):
                raise ValueError("invalid page offset")
        if (
            isinstance(definitions_skip, bool)
            or not isinstance(definitions_skip, int)
            or definitions_skip < 0
        ):
            raise ValueError("invalid definitions_skip")
        if changes_from is None and definitions_from is None:
            raise ValueError("cursor has no remaining pages")
        return pid, digest, changes_from, definitions_from, definitions_skip
    except (KeyError, TypeError, ValueError, UnicodeError, binascii.Error) as exc:
        raise ApprovalReviewMismatch("Invalid proposal review cursor") from exc


def _validate_candidate_digest(value: str) -> str:
    if not isinstance(value, str):
        raise ApprovalReviewMismatch("candidate_digest must be a 'sha256:<64 hex>' string")
    cleaned = value.strip()
    try:
        Sha256Value.from_tagged(cleaned)
    except ValueError as exc:
        raise ApprovalReviewMismatch(
            f"candidate_digest must be in 'sha256:<64 lowercase hex>' form, got {value!r}"
        ) from exc
    return cleaned


def _proposal_selector_matches(selector: str, canonical_id: str) -> bool:
    if selector == canonical_id:
        return True
    if selector.startswith("sha256:") and len(selector) < len(canonical_id):
        return canonical_id.startswith(selector)
    return False


def _candidate_changed_for_digest(
    proposal_id: str,
    *,
    expected_candidate_digest: str,
    current_proposal_id: str,
    current_candidate_digest: str,
    members_identical: bool | None = None,
) -> ReviewedCandidateChanged:
    """The daemon's own refusal, raised when a candidate digest differs from the locked one."""

    refusal = ReviewedCandidateChanged(
        proposal_id,
        reviewed_candidate_digest=expected_candidate_digest,
        current_proposal_id=current_proposal_id,
        current_candidate_digest=current_candidate_digest,
        members_identical=members_identical,
    )
    refusal.add_note(f"Repair: {render_repair(refusal.repair, surface='sdk')}")
    return refusal


def _checked_review(review: api.ProposalReview, proposal_id: str) -> None:
    candidate = _CANDIDATE.validate_python(review.candidate)
    if (
        review.proposal_id != proposal_id
        or review.candidate_digest != candidate.candidate_digest
        or review.candidate_digest != candidate_digest(candidate.candidate).tagged
        or review.parent_semantic_root != candidate.candidate.parent_semantic_root
        or review.settlement_base.semantic_root != review.parent_semantic_root
        or review.base_oid != review.settlement_base.git_oid
        or canonical_bytes(review.complete_members)
        != canonical_bytes([member.model_dump(mode="json") for member in candidate.members])
    ):
        raise ApprovalReviewMismatch("Review candidate, member roll, or settlement base differs")
    if [member.path for member in review.members] != [member.path for member in candidate.members]:
        raise ApprovalReviewMismatch("Review omits or duplicates candidate members")
    candidate_members: tuple[CandidateMemberLawEvidence, ...] = candidate.members
    for rendered, member in zip(review.members, candidate_members, strict=True):
        expected_digest = member.candidate_artifact_digest
        if (
            rendered.artifact_kind != member.artifact_kind
            or rendered.disposition != member.disposition
            or rendered.candidate_artifact_digest != expected_digest
        ):
            raise ApprovalReviewMismatch("Rendered member differs from candidate member")
    if [document.get("path") for document in review.documents] != [
        member.path for member in candidate.members if member.artifact_kind == "document"
    ]:
        raise ApprovalReviewMismatch("Review omits or duplicates candidate Documents")
    if review.redactions:
        raise ApprovalReviewMismatch("This approval helper requires a complete, unredacted review")


def review_proposal(
    cx: Cruxible,
    proposal_id: str,
    *,
    expected_candidate_digest: str | None = None,
) -> ReviewedProposal:
    locked_digest = (
        None
        if expected_candidate_digest is None
        else _validate_candidate_digest(expected_candidate_digest)
    )
    raw = cx._client.review_proposal(cx._instance_id, proposal_id, include_body=True, detail=True)
    review = api.ProposalReview.model_validate(raw.model_dump(mode="json"))
    if locked_digest is not None and review.candidate_digest != locked_digest:
        raise _candidate_changed_for_digest(
            proposal_id,
            expected_candidate_digest=locked_digest,
            current_proposal_id=review.proposal_id,
            current_candidate_digest=review.candidate_digest,
        )
    try:
        expected_pid = (
            review.proposal_id
            if not proposal_id.startswith("sha256:") or len(proposal_id) < len(review.proposal_id)
            else proposal_id
        )
        _checked_review(review, expected_pid)
    except ValueError as exc:
        raise ApprovalReviewMismatch("Daemon returned an inconsistent review") from exc
    summary = cx._client.review_proposal(cx._instance_id, proposal_id, groups=False)
    if (
        not isinstance(summary, api.ProposalReviewSummary)
        or summary.candidate_digest != review.candidate_digest
    ):
        raise ApprovalReviewMismatch("Review summary names a different candidate")
    return ReviewedProposal(
        cx,
        cx._instance_id,
        canonical_bytes(review.model_dump(mode="json")),
        review.proposal_id,
        review.candidate_digest,
        summary.model_dump_json().encode("utf-8"),
    )


def review_proposal_page(
    cx: Cruxible,
    proposal_id: str,
    *,
    limit: int = REVIEW_CHANGES_PAGE,
    cursor: str | None = None,
    expected_candidate_digest: str | None = None,
    include_changes: bool = True,
    include_blast_radius: bool = False,
) -> ReviewedProposalPage:
    """Fetch one bounded page of a proposal review, enforcing exact candidate identity."""

    if (
        isinstance(limit, bool)
        or not isinstance(limit, int)
        or limit < 1
        or limit > REVIEW_CHANGES_PAGE_MAX
    ):
        raise ValueError(
            f"review() limit must be between 1 and {REVIEW_CHANGES_PAGE_MAX}, got {limit!r}"
        )
    locked_digest = (
        None
        if expected_candidate_digest is None
        else _validate_candidate_digest(expected_candidate_digest)
    )
    cursor_pid: str | None = None
    if cursor is not None:
        (
            cursor_pid,
            cursor_digest,
            cursor_changes_from,
            cursor_definitions_from,
            definitions_skip,
        ) = _decode_review_cursor(cursor)
        if proposal_id.startswith("sha256:") and not _proposal_selector_matches(
            proposal_id, cursor_pid
        ):
            raise ApprovalReviewMismatch(
                f"Review cursor belongs to proposal {cursor_pid}, not {proposal_id}; "
                "mixed proposals or candidates are refused"
            )
        if locked_digest is not None and cursor_digest != locked_digest:
            raise ApprovalReviewMismatch(
                f"Review cursor candidate_digest {cursor_digest} disagrees with "
                f"candidate_digest {locked_digest}; mixed candidates are refused"
            )
        locked_digest = cursor_digest
        emit_changes = include_changes and cursor_changes_from is not None
        req_changes_from = (
            cursor_changes_from if emit_changes and cursor_changes_from is not None else 0
        )
        emit_definitions = cursor_definitions_from is not None
        req_definitions_from = (
            cursor_definitions_from if cursor_definitions_from is not None else definitions_skip
        )
    else:
        emit_changes = include_changes
        req_changes_from = 0
        emit_definitions = True
        req_definitions_from = 0

    raw = cx._client.review_proposal(
        cx._instance_id,
        proposal_id,
        detail=False,
        groups=False,
        changes_from=req_changes_from,
        changes_limit=limit,
        definitions_from=req_definitions_from,
        include_changes=emit_changes,
        include_blast_radius=include_blast_radius,
    )
    if not isinstance(raw, api.ProposalReviewSummary):
        raise ApprovalReviewMismatch(
            "Daemon returned an unexpected review payload for a paged call"
        )
    summary = raw
    if proposal_id.startswith("sha256:") and not _proposal_selector_matches(
        proposal_id, summary.proposal_id
    ):
        raise ApprovalReviewMismatch(
            f"Daemon returned proposal {summary.proposal_id} instead of {proposal_id}"
        )
    if cursor_pid is not None and summary.proposal_id != cursor_pid:
        if locked_digest is not None and summary.candidate_digest != locked_digest:
            raise _candidate_changed_for_digest(
                proposal_id,
                expected_candidate_digest=locked_digest,
                current_proposal_id=summary.proposal_id,
                current_candidate_digest=summary.candidate_digest,
            )
        raise ApprovalReviewMismatch(
            f"Review cursor belongs to proposal {cursor_pid}, but daemon returned "
            f"{summary.proposal_id}"
        )
    if locked_digest is not None and summary.candidate_digest != locked_digest:
        raise _candidate_changed_for_digest(
            proposal_id,
            expected_candidate_digest=locked_digest,
            current_proposal_id=summary.proposal_id,
            current_candidate_digest=summary.candidate_digest,
        )

    page_changes = tuple(summary.changes) if emit_changes else ()
    page_definitions = tuple(summary.definitions) if emit_definitions else ()
    next_changes = summary.changes_next if emit_changes else None
    next_definitions = summary.definitions_next if emit_definitions else None
    next_cursor = (
        _encode_review_cursor(
            proposal_id=summary.proposal_id,
            candidate_digest_value=summary.candidate_digest,
            changes_from=next_changes,
            definitions_from=next_definitions,
            definitions_skip=summary.definition_count,
        )
        if next_changes is not None or next_definitions is not None
        else None
    )
    return ReviewedProposalPage(
        _owner=cx,
        _instance_id=cx._instance_id,
        proposal_id=summary.proposal_id,
        candidate_digest=summary.candidate_digest,
        _summary=summary.model_dump_json().encode("utf-8"),
        changes=page_changes,
        definitions=page_definitions,
        change_count=summary.change_count,
        definition_count=summary.definition_count,
        next_cursor=next_cursor,
        limit=limit,
    )


def _candidate_changed(
    proposal_id: str,
    reviewed: ReviewedProposal | ReviewedProposalPage | None,
    *,
    expected_candidate_digest: str | None = None,
    current_proposal_id: str,
    current_candidate_digest: str,
    members_identical: bool | None = None,
) -> ReviewedCandidateChanged:
    """The daemon's own refusal, raised here when a reply names another candidate."""

    digest = (
        expected_candidate_digest
        if expected_candidate_digest is not None
        else (reviewed.candidate_digest if reviewed is not None else "")
    )
    return _candidate_changed_for_digest(
        proposal_id,
        expected_candidate_digest=digest,
        current_proposal_id=current_proposal_id,
        current_candidate_digest=current_candidate_digest,
        members_identical=members_identical,
    )


_CANDIDATE_CHANGED_CURRENT_RE = re.compile(
    r"(?:is candidate|as (?P<successor>sha256:[0-9a-f]{64}) \(candidate) "
    r"(?P<digest>sha256:[0-9a-f]{64})"
)


def _reraise_if_candidate_changed(
    exc: CoreError,
    *,
    proposal_id: str,
    expected_candidate_digest: str,
) -> None:
    if isinstance(exc, ReviewedCandidateChanged):
        raise exc
    error_code = getattr(exc, "error_code", None)
    error_type = getattr(exc, "error_type", None)
    if (
        error_code != ReviewedCandidateChanged.error_code
        and error_type != "ReviewedCandidateChanged"
    ):
        return
    message = str(exc)
    matched = _CANDIDATE_CHANGED_CURRENT_RE.search(message)
    current_proposal_id = proposal_id
    repair = getattr(exc, "repair", None)
    if repair is not None:
        args = getattr(repair, "arguments", None)
        if isinstance(args, dict) and isinstance(args.get("proposal_id"), str):
            current_proposal_id = args["proposal_id"]
    if matched is not None and matched.group("successor"):
        current_proposal_id = matched.group("successor")
    current_digest = matched.group("digest") if matched is not None else "unknown"
    members_identical: bool | None = None
    if "; members identical: true" in message:
        members_identical = True
    elif "; members identical: false" in message:
        members_identical = False
    raise _candidate_changed_for_digest(
        proposal_id,
        expected_candidate_digest=expected_candidate_digest,
        current_proposal_id=current_proposal_id,
        current_candidate_digest=current_digest,
        members_identical=members_identical,
    ) from exc


def approve_reviewed(
    cx: Cruxible,
    proposal_id: str,
    *,
    signer: ApprovalSigner,
    reviewed: ReviewedProposal | ReviewedProposalPage | None = None,
    candidate_digest: str | None = None,
    hold: bool = False,
) -> api.ProposalApprovalResult:
    if reviewed is None and candidate_digest is None:
        raise ApprovalReviewMismatch(
            "approve() requires either reviewed=<review|page> or candidate_digest=<sha256:...>"
        )
    explicit_digest = (
        None if candidate_digest is None else _validate_candidate_digest(candidate_digest)
    )
    full_review: api.ProposalReview | None = None
    page_summary: api.ProposalReviewSummary | None = None
    if reviewed is not None:
        if (
            not isinstance(reviewed, (ReviewedProposal, ReviewedProposalPage))
            or reviewed._owner is not cx
            or reviewed._instance_id != cx._instance_id
            or not _proposal_selector_matches(proposal_id, reviewed.proposal_id)
        ):
            raise ApprovalReviewMismatch(
                "Review belongs to a different SDK session, instance, or proposal"
            )
        if explicit_digest is not None and reviewed.candidate_digest != explicit_digest:
            raise ApprovalReviewMismatch(
                f"Reviewed candidate digest {reviewed.candidate_digest} disagrees with "
                f"candidate_digest {explicit_digest}"
            )
        if isinstance(reviewed, ReviewedProposal):
            full_review = reviewed.details
            if full_review.candidate_digest != reviewed.candidate_digest:
                raise ApprovalReviewMismatch("Review token advertises a different candidate digest")
            expected_candidate_digest = reviewed.candidate_digest
            canonical_proposal_id = reviewed.proposal_id
        else:
            page_summary = reviewed.summary
            if (
                page_summary.candidate_digest != reviewed.candidate_digest
                or page_summary.proposal_id != reviewed.proposal_id
            ):
                raise ApprovalReviewMismatch("Review page advertises a different candidate digest")
            if page_summary.withheld is not None:
                raise ApprovalReviewMismatch(
                    "This approval helper requires a complete, unredacted review"
                )
            expected_candidate_digest = reviewed.candidate_digest
            canonical_proposal_id = reviewed.proposal_id
    else:
        assert explicit_digest is not None
        expected_candidate_digest = explicit_digest
        canonical_proposal_id = proposal_id

    signer_id, public_key = signer.signer_id, signer.public_key
    # Bound to the reviewed candidate: a proposal the daemon proposed again at
    # the head (its base predates the signer, or accepted state moved) is
    # refused there, naming the successor to review. When a late signer lands a
    # workspace-cited repin proposal at the head, retry once with scoped
    # workspace observation for only the required sources.
    try:
        raw = cx._client.prepare_approval(
            cx._instance_id,
            canonical_proposal_id,
            signer_id=signer_id,
            include_body=True,
            reviewed_candidate_digest=expected_candidate_digest,
        )
    except ProposalStale as exc:
        if (
            exc.reason != "cruxible.repin.workspace_observation_required"
            or not exc.required_workspace_sources
            or cx._workspace is None
        ):
            raise
        from cruxible_client.authoring.workspace import observe_next_workspace_with_coverage

        observed, _scanned = observe_next_workspace_with_coverage(
            cx._client,
            cx._instance_id,
            cx._workspace,
            only_source_ids=frozenset(exc.required_workspace_sources),
        )
        try:
            raw = cx._client.prepare_approval(
                cx._instance_id,
                canonical_proposal_id,
                signer_id=signer_id,
                include_body=True,
                reviewed_candidate_digest=expected_candidate_digest,
                workspace_observation=observed,
            )
        except CoreError as retry_exc:
            _reraise_if_candidate_changed(
                retry_exc,
                proposal_id=canonical_proposal_id,
                expected_candidate_digest=expected_candidate_digest,
            )
            raise
    except CoreError as exc:
        _reraise_if_candidate_changed(
            exc,
            proposal_id=canonical_proposal_id,
            expected_candidate_digest=expected_candidate_digest,
        )
        raise
    if not _proposal_selector_matches(canonical_proposal_id, raw.proposal_id):
        landed_digest = str(raw.statement.get("payload_digest"))
        if landed_digest == expected_candidate_digest:
            raise ApprovalReviewMismatch("Challenge names a different proposal")
        raise _candidate_changed(
            canonical_proposal_id,
            reviewed,
            expected_candidate_digest=expected_candidate_digest,
            current_proposal_id=raw.proposal_id,
            current_candidate_digest=landed_digest,
        )
    canonical_proposal_id = raw.proposal_id
    try:
        challenge = api.ApprovalChallenge.model_validate(raw.model_dump(mode="json"))
        _checked_review(challenge.review, canonical_proposal_id)
        if challenge.review.candidate_digest != expected_candidate_digest:
            raise _candidate_changed(
                canonical_proposal_id,
                reviewed,
                expected_candidate_digest=expected_candidate_digest,
                current_proposal_id=challenge.proposal_id,
                current_candidate_digest=challenge.review.candidate_digest,
            )
        if full_review is not None:
            _checked_review(full_review, canonical_proposal_id)
            # Coverage and projection advice are live observations, not candidate identity.
            for name in (
                "candidate",
                "candidate_digest",
                "parent_semantic_root",
                "settlement_base",
                "base_oid",
                "complete_members",
                "members",
                "governance",
                "provenance",
                "documents",
            ):
                if getattr(full_review, name) != getattr(challenge.review, name):
                    raise ApprovalReviewMismatch(f"Fresh challenge changed reviewed {name}")
            review = full_review
        else:
            review = challenge.review
            if page_summary is not None:
                if review.settlement_base != page_summary.settlement_base:
                    raise ApprovalReviewMismatch("Fresh challenge changed reviewed settlement_base")
                gov = review.governance
                if (
                    isinstance(gov, dict)
                    and gov.get("required_tier") is not None
                    and gov.get("required_tier") != page_summary.required_tier
                ) or (
                    isinstance(gov, dict)
                    and gov.get("activation_policy") is not None
                    and gov.get("activation_policy") != page_summary.activation_policy
                ):
                    raise ApprovalReviewMismatch("Fresh challenge changed reviewed governance")
        statement = ApprovalStatement.model_validate(challenge.statement)
        held = challenge.signer_principal
        if held.get("principal_id") == signer_id and held.get("public_key") != public_key:
            # A signer opened from its key file alone (cx.signer) is checked here,
            # against the record the challenge carries: no registry read opens it.
            raise SigningKeyError(
                f"the signer's local key is not the key this instance holds for principal "
                f"{signer_id}; nothing was signed. Repair: open the signer with that "
                f"principal's own key (cx.signer({signer_id!r}, key=FILE))"
            )
        principal = PrincipalRecord.model_validate(challenge.signer_principal)
        history_ref = f"principals/{signer_id}.json@{review.parent_semantic_root}"
        if (
            challenge.proposal_id != canonical_proposal_id
            or statement.payload_digest != review.candidate_digest
            or statement.signing_semantic_root != review.parent_semantic_root
            or statement.signer_id != signer_id
            or principal.principal_id != signer_id
            or principal.public_key != public_key
            or principal.status != "active"
            or principal.kind == "daemon"
            or challenge.signer_key_history_ref != history_ref
        ):
            raise ApprovalReviewMismatch(
                "Challenge statement or signer identity differs from review"
            )
        if principal.kind == "recovery" and not all(
            member.get("artifact_kind") == "principal-lifecycle"
            for member in review.complete_members
        ):
            raise ApprovalReviewMismatch("Recovery signer cannot approve an ordinary candidate")
        expected = approval_statement_bytes(statement)
    except ValueError as exc:
        raise ApprovalReviewMismatch(
            "Fresh approval challenge does not match this review and signer"
        ) from exc
    # Capture immutable expectations before invoking arbitrary caller-owned code.
    signed = signer.sign(statement)
    try:
        attestation = parse_approval_attestation(signed.model_dump(mode="json"))
        if approval_statement_bytes(attestation.statement) != expected:
            raise ApprovalReviewMismatch("Signer returned a different approval statement")
        if isinstance(attestation, ApprovalAttestation):
            if principal.algorithm != "ed25519-v1":
                raise ApprovalReviewMismatch("Signer returned a v1 envelope for a non-Ed25519 key")
            Ed25519PublicKey.from_public_bytes(bytes.fromhex(public_key)).verify(
                bytes.fromhex(attestation.sig), expected
            )
        else:
            if attestation.algorithm != principal.algorithm:
                raise ApprovalReviewMismatch("Signer returned an envelope for another algorithm")
            if attestation.algorithm == "ed25519-v1":
                Ed25519PublicKey.from_public_bytes(bytes.fromhex(public_key)).verify(
                    bytes.fromhex(attestation.signature), expected
                )
            elif attestation.algorithm == "webauthn-es256-v1":
                if principal.webauthn is None or attestation.webauthn is None:
                    raise ApprovalReviewMismatch("WebAuthn approval is missing credential metadata")
                verify_webauthn_es256_assertion(
                    statement_bytes=expected,
                    signature_b64url=attestation.signature,
                    evidence=attestation.webauthn,
                    public_key_hex=principal.public_key,
                    binding=principal.webauthn,
                )
            else:
                raise ApprovalReviewMismatch("Signer returned an unsupported approval algorithm")
    except (ValueError, InvalidSignature, AttributeError) as exc:
        raise ApprovalReviewMismatch("Signer returned an invalid or substituted approval") from exc
    expected_digest = approval_digest(attestation).tagged
    attestation_payload = attestation.model_dump(mode="json")
    observed_upfront = None
    if challenge.required_workspace_sources and cx._workspace is not None:
        from cruxible_client.authoring.workspace import observe_next_workspace_with_coverage

        observed_upfront, _scanned = observe_next_workspace_with_coverage(
            cx._client,
            cx._instance_id,
            cx._workspace,
            only_source_ids=frozenset(challenge.required_workspace_sources),
            resolve_coordinate=lambda: cx._client.whoami(cx._instance_id).coordinate,
        )
    try:
        if observed_upfront is not None:
            raw_receipt = cx._client.submit_approval(
                cx._instance_id,
                canonical_proposal_id,
                attestation=attestation_payload,
                hold=hold,
                reviewed_candidate_digest=expected_candidate_digest,
                workspace_observation=observed_upfront,
            )
        else:
            raw_receipt = cx._client.submit_approval(
                cx._instance_id,
                canonical_proposal_id,
                attestation=attestation_payload,
                hold=hold,
                reviewed_candidate_digest=expected_candidate_digest,
            )
    except ProposalStale as exc:
        if (
            exc.reason != "cruxible.repin.workspace_observation_required"
            or not exc.required_workspace_sources
        ):
            raise
        from cruxible_client.authoring.workspace import observe_next_workspace_with_coverage

        observed, _scanned = observe_next_workspace_with_coverage(
            cx._client,
            cx._instance_id,
            cx._workspace_root,
            only_source_ids=frozenset(exc.required_workspace_sources),
            resolve_coordinate=lambda: cx._client.whoami(cx._instance_id).coordinate,
        )
        try:
            raw_receipt = cx._client.submit_approval(
                cx._instance_id,
                canonical_proposal_id,
                attestation=attestation_payload,
                hold=hold,
                reviewed_candidate_digest=expected_candidate_digest,
                workspace_observation=observed,
            )
        except CoreError as retry_exc:
            _reraise_if_candidate_changed(
                retry_exc,
                proposal_id=canonical_proposal_id,
                expected_candidate_digest=expected_candidate_digest,
            )
            raise
    except CoreError as exc:
        _reraise_if_candidate_changed(
            exc,
            proposal_id=canonical_proposal_id,
            expected_candidate_digest=expected_candidate_digest,
        )
        raise
    if isinstance(raw_receipt, api.ProposalRecompiled):
        if raw_receipt.source_proposal_id != canonical_proposal_id:
            raise ApprovalReviewMismatch("Recompilation receipt names a different source")
        if raw_receipt.proposal_id is not None and raw_receipt.candidate_digest is not None:
            # A successor: the daemon refuses this itself for a bound approval.
            raise _candidate_changed(
                canonical_proposal_id,
                reviewed,
                expected_candidate_digest=expected_candidate_digest,
                current_proposal_id=raw_receipt.proposal_id,
                current_candidate_digest=raw_receipt.candidate_digest,
                members_identical=raw_receipt.members_identical,
            )
        # Already live at the head: nothing is left to sign.
        return raw_receipt
    if isinstance(raw_receipt, api.ActivationReceipt):
        # A stale candidate that recompiles without approval requirements lands
        # without recording the old signature against the new candidate.
        return raw_receipt
    receipt = api.ApprovalReceipt.model_validate(raw_receipt.model_dump(mode="json"))
    if (
        receipt.proposal_id != canonical_proposal_id
        or receipt.candidate_digest != review.candidate_digest
        or receipt.signer_id != signer_id
        or receipt.signing_semantic_root != review.parent_semantic_root
        or receipt.attestation_digest != expected_digest
        or receipt.key_history_ref != history_ref
    ):
        raise ApprovalReviewMismatch(
            "Approval was submitted but receipt identity differs; "
            "inspect proposal status before retrying"
        )
    return receipt
