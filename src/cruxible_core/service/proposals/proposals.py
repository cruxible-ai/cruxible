"""Deterministic operational reads over proposal evidence and caller identity."""

from __future__ import annotations

import re
import sqlite3
from collections import defaultdict
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Literal, cast

from pydantic import BaseModel, ConfigDict, Field, model_validator

from cruxible_client.contracts.candidates import CandidateRecord
from cruxible_client.contracts.canonical import ProposalDigest
from cruxible_client.contracts.errors import (
    ProposalAdmissionError,
    ProposalIntegrityError,
    ProposalNotFoundError,
    ProposalReadmitAlreadyAccepted,
    ProposalReadmitNotAuthor,
    ProposalReadmitNotStale,
    ProposalReadmitRefused,
    ProposalReadmitRequiresResubmission,
    ProposalSelectorAmbiguousError,
    ProposalStale,
    ProposalWithdrawNotAuthor,
)
from cruxible_client.contracts.kits import KitReceipt
from cruxible_client.contracts.principals import AuthoringRefusal
from cruxible_client.contracts.procedures.node_summary import (
    ReobservationRefusalReason,
    SummaryCount,
)
from cruxible_client.contracts.proposal_models import ProposalReadmissionLink
from cruxible_client.contracts.refusal_receipts import ProposalReasonCode
from cruxible_client.contracts.repairs import RepairOperation
from cruxible_core.authoring.id_prefixes import (
    MINIMUM_PREFIX_HEX,
    AmbiguousIdPrefix,
    resolve_id_prefix,
)
from cruxible_core.errors import CoreError
from cruxible_core.indexes.projection import AcceptedProjectionCoordinate
from cruxible_core.indexes.proposals.proposal_index import timestamp
from cruxible_core.proposals.proposal_evidence import ProposalEvidenceStore
from cruxible_core.proposals.proposals import (
    AuthenticatedActor,
    ProposalAdmissionRequest,
    ProposalHeadMovedError,
    ProposalPreview,
    ProposalResult,
    ProposalWithdrawalRecord,
)
from cruxible_core.runtime.instance import PlaybillInstance
from cruxible_core.runtime.permissions import PermissionMode, check_policy_change
from cruxible_core.service.authoring.documents import (
    AcceptedCoordinate,
    ProposalInspection,
)
from cruxible_core.service.change_preview import (
    ChangeMode,
    change_scope,
    preview_guards,
    refusing_moved_head,
)
from cruxible_core.service.identity import authoring_refusal, principal_standing
from cruxible_core.service.list_pages import (
    decode_list_cursor,
    encode_list_cursor,
    list_snapshot,
    page_after_boundary,
)

#: ``awaiting_readmit``: a candidate whose base accepted history moved past AND
#: changed a path its change set touches or is judged under (``stale_paths``,
#: ``staleness.overlap_check``). Nothing settled it: it waits for its author to
#: readmit it (recompile at the head) or withdraw it, and no approval can settle
#: it as it stands. ``open`` candidates wait for review or activation: on the
#: head, or behind it with nothing they touch changed since their base, which
#: approval or activation lands at the head as the same change set.
ProposalInventoryStatus = Literal["open", "awaiting_readmit", "settled", "incomplete"]
ProposalIncompleteReason = Literal["missing_admission", "missing_evaluation", "missing_candidate"]
ProposalTerminalReason = Literal["accepted", "refused", "withdrawn", "rejected", "superseded"]
_UNSETTLED_STATUSES = frozenset({"open", "awaiting_readmit"})
#: Where the actor ID came from. ``runtime_credential`` is the principal the
#: bearer credential is bound to; ``unbound_credential`` is a credential that
#: acts as no principal (no actor ID); ``principal_claim`` is an auth-off
#: daemon's configured principal ID, a claim of identity, not authentication.
WhoAmIActorIdSource = Literal[
    "runtime_credential", "unbound_credential", "principal_claim", "local_operator"
]
_CREDENTIAL_SOURCES = frozenset({"runtime_credential", "unbound_credential"})
PrincipalRegistrationStatus = Literal["active", "revoked", "absent"]
CredentialPermissionMode = Literal["read_only", "governed_write", "graph_write", "admin"]


class _StrictOperationalReadModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


#: The endings one closing record (``ProposalWithdrawalRecord``) makes.
_CLOSED_REASONS = frozenset({"superseded", "rejected", "withdrawn"})


class PlaybillProposalListEntryV1(_StrictOperationalReadModel):
    tag: Literal["playbill-proposal-list-entry-v1"] = "playbill-proposal-list-entry-v1"
    proposal_id: str
    actor_id: str | None
    target_ref: str | None
    admitted_at: str | None
    verdict: Literal["candidate", "refused"] | None
    candidate_digest: str | None = None
    status: ProposalInventoryStatus
    terminal_reason: ProposalTerminalReason | None = None
    incomplete_reasons: tuple[ProposalIncompleteReason, ...] = ()
    withdrawal_present: bool = False
    #: Distinct Subjects of indexed Claim members on open and awaiting-readmit
    #: proposals. Omitted where no active subject index is maintained.
    affected_subject_count: int | None = Field(default=None, ge=0, exclude_if=lambda v: v is None)
    affected_subject_kinds: tuple[str, ...] | None = Field(
        default=None, exclude_if=lambda v: v is None
    )
    #: ``awaiting_readmit`` only: the paths changed since its base that its change
    #: set touches or is judged under, sorted.
    stale_paths: tuple[str, ...] = Field(default=(), exclude_if=lambda value: not value)
    #: ``settled`` + ``accepted`` only: the accepted generation its change set
    #: settled in (the proposal index's maintained settlement record).
    accepted_generation: int | None = Field(default=None, exclude_if=lambda value: value is None)
    #: ``settled`` + ``superseded`` only: the proposal that took its place.
    superseded_by: str | None = Field(default=None, exclude_if=lambda value: value is None)
    #: A closed proposal (``superseded``, ``rejected`` or ``withdrawn``): the
    #: principal whose act closed it (a reviewer's rejection, the author's
    #: withdrawal, or the approval, activation, readmit or Line run that
    #: superseded it).
    closed_by: str | None = Field(default=None, exclude_if=lambda value: value is None)
    #: ``rejected`` or ``withdrawn`` only: when it closed, and the reason its
    #: closer gave, from its closing record.
    closed_at: str | None = Field(default=None, exclude_if=lambda value: value is None)
    closed_reason: str | None = Field(default=None, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def _status_shape(self) -> "PlaybillProposalListEntryV1":
        if (self.superseded_by is not None) != (self.terminal_reason == "superseded"):
            raise ValueError("exactly a superseded proposal names its successor")
        if self.closed_by is not None and self.terminal_reason not in _CLOSED_REASONS:
            raise ValueError("only a closed proposal names who closed it")
        if (self.closed_at is not None or self.closed_reason is not None) and (
            self.terminal_reason not in {"rejected", "withdrawn"}
        ):
            raise ValueError("only a rejected or withdrawn proposal carries its closing reason")
        if (self.accepted_generation is not None) != (self.terminal_reason == "accepted"):
            raise ValueError("exactly an accepted proposal names its accepted generation")
        if bool(self.stale_paths) != (self.status == "awaiting_readmit"):
            raise ValueError("exactly a proposal awaiting readmit names its stale paths")
        if self.status == "incomplete":
            if not self.incomplete_reasons or self.terminal_reason is not None:
                raise ValueError(
                    "incomplete proposal must name missing evidence without a terminal reason"
                )
            return self
        if self.incomplete_reasons or any(
            value is None
            for value in (self.actor_id, self.target_ref, self.admitted_at, self.verdict)
        ):
            raise ValueError("complete proposal requires admission and evaluation evidence")
        if (self.status in _UNSETTLED_STATUSES) != (self.terminal_reason is None):
            raise ValueError("unsettled proposal status and terminal reason disagree")
        if self.verdict == "refused" and self.terminal_reason != "refused":
            raise ValueError("refused evaluation must be a settled refusal")
        return self


class PlaybillProposalListV1(_StrictOperationalReadModel):
    tag: Literal["playbill-proposal-list-v1"] = "playbill-proposal-list-v1"
    coordinate: AcceptedCoordinate
    status_filter: ProposalInventoryStatus | None = None
    entries: tuple[PlaybillProposalListEntryV1, ...]
    truncated: bool = False
    next_cursor: str | None = None


class PlaybillProposalReadmitResultV1(_StrictOperationalReadModel):
    tag: Literal["playbill-proposal-readmit-result-v1"] = "playbill-proposal-readmit-result-v1"
    #: ``readmitted``: ``proposal`` is the readmission (or its preview).
    #: ``already_live``: every change the stale proposal carried is live at the
    #: head, so nothing was proposed: the source is closed as answered (a
    #: preview closes nothing) and ``proposal`` is absent.
    status: Literal["readmitted", "already_live"] = Field(
        default="readmitted", exclude_if=lambda value: value == "readmitted"
    )
    source_proposal_id: str
    operation_digest: str
    proposal: ProposalInspection | None
    #: The accepted coordinate after the call (``already_live`` only; a
    #: readmission's own inspection carries it otherwise).
    accepted_coordinate: AcceptedCoordinate | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    #: Re-observations of unchanged items the readmission could not record, by
    #: reason (the Claim retired since, say): those Claims' content was not
    #: observed again. Omitted when every one was recorded.
    reobservations_refused: dict[ReobservationRefusalReason, SummaryCount] = Field(
        default_factory=dict, exclude_if=lambda value: not value
    )

    @model_validator(mode="after")
    def _outcome_shape(self) -> "PlaybillProposalReadmitResultV1":
        answered = self.status == "already_live"
        if answered != (self.proposal is None) or answered != (
            self.accepted_coordinate is not None
        ):
            raise ValueError("a readmission names its proposal exactly when one was proposed")
        return self


class PlaybillProposalWithdrawResultV1(_StrictOperationalReadModel):
    tag: Literal["playbill-proposal-withdraw-result-v1"] = "playbill-proposal-withdraw-result-v1"
    #: ``would_withdraw`` answers a preview, which recorded nothing (R12).
    status: Literal["withdrawn", "would_withdraw"] = "withdrawn"
    proposal_id: str
    actor_id: str
    reason: str
    reason_code: ProposalReasonCode | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    withdrawn_at: str
    already_withdrawn: bool = False
    #: The accepted coordinate the withdrawal was checked at; ``at`` pins a commit.
    coordinate: AcceptedCoordinate | None = None


class PlaybillProposalRejectResultV1(_StrictOperationalReadModel):
    tag: Literal["playbill-proposal-reject-result-v1"] = "playbill-proposal-reject-result-v1"
    #: ``would_reject`` answers a preview, which recorded nothing (R12).
    status: Literal["rejected", "would_reject"] = "rejected"
    proposal_id: str
    actor_id: str
    reason: str
    reason_code: ProposalReasonCode | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    rejected_at: str
    already_rejected: bool = False
    #: The accepted coordinate the rejection was checked at; ``at`` pins a commit.
    coordinate: AcceptedCoordinate | None = None


class ProposalSelectorResult(_StrictOperationalReadModel):
    tag: Literal["playbill-proposal-selector-result-v1"] = "playbill-proposal-selector-result-v1"
    selector: str
    proposal_id: str


class PlaybillWhoAmIV1(_StrictOperationalReadModel):
    tag: Literal["playbill-whoami-v1"] = "playbill-whoami-v1"
    # None only for an unbound credential, which acts as no principal.
    actor_id: str | None
    # The credential's description; never the source of the actor ID.
    credential_label: str | None
    actor_id_source: WhoAmIActorIdSource
    # False when no bearer credential backs the identity: an auth-off daemon
    # trusts every process of its OS user equally, so the actor ID is a claim.
    authenticated: bool
    credential_permission_mode: CredentialPermissionMode
    # None when the request names no principal (an unbound credential).
    principal_registration_status: PrincipalRegistrationStatus | None
    active_principal_ids: tuple[str, ...]
    coordinate: AcceptedCoordinate
    # Whether authoring compile would accept this actor, and the refusal it
    # would return otherwise: the same code, detail and repair.
    can_author: bool
    authoring_refusal: AuthoringRefusal | None

    @model_validator(mode="after")
    def _credential_binding(self) -> "PlaybillWhoAmIV1":
        if (self.actor_id_source in _CREDENTIAL_SOURCES) != self.authenticated:
            raise ValueError("only a runtime credential authenticates the actor")
        if (self.actor_id_source == "unbound_credential") != (self.actor_id is None):
            raise ValueError("exactly an unbound credential names no actor")
        if (self.actor_id is None) != (self.principal_registration_status is None):
            raise ValueError("a registration status belongs to a named actor")
        if self.can_author != (self.authoring_refusal is None):
            raise ValueError("an actor that cannot author carries exactly its refusal")
        return self


def service_list_playbill_proposals(
    instance: PlaybillInstance,
    *,
    status: ProposalInventoryStatus | None = None,
    limit: int | None = None,
    cursor: str | None = None,
) -> PlaybillProposalListV1:
    """Reduce immutable proposal evidence against the current accepted coordinate.

    ``limit`` bounds the page; ``None`` is the unbounded internal read. A
    cursor continues its first page at that page's accepted coordinate, so
    statuses do not shift between pages.
    """

    selection = {"status": status}
    continuation = (
        None
        if cursor is None
        else decode_list_cursor(cursor, list_name=_PROPOSAL_LIST, selection=selection)
    )
    coordinate = (
        AcceptedCoordinate.from_internal(instance.accepted_coordinate())
        if continuation is None
        else AcceptedCoordinate.model_validate(continuation.coordinate)
    )
    entries = tuple(
        entry
        for entry in _proposal_entries(instance, coordinate)
        if status is None or status == entry.status
    )
    # The inventory is operational evidence, not only accepted state: a
    # withdrawal or admission between pages changes the listing, so the cursor
    # pins a digest of every entry and a changed listing is refused as stale.
    snapshot = list_snapshot([entry.model_dump(mode="json") for entry in entries])
    page, truncated = page_after_boundary(
        entries,
        keys=tuple((entry.proposal_id,) for entry in entries),
        snapshot=snapshot,
        continuation=continuation,
        limit=len(entries) if limit is None else limit,
        list_name=_PROPOSAL_LIST,
    )
    return PlaybillProposalListV1(
        coordinate=coordinate,
        status_filter=status,
        # Closing details for this page's rows only, after the cursor's digest.
        entries=_with_closing_details(instance, _with_subject_counts(instance, tuple(page))),
        truncated=truncated,
        next_cursor=(
            encode_list_cursor(
                list_name=_PROPOSAL_LIST,
                coordinate=coordinate.model_dump(mode="json"),
                selection=selection,
                snapshot=snapshot,
                last_key=(page[-1].proposal_id,),
            )
            if truncated and page
            else None
        ),
    )


_PROPOSAL_LIST = "proposal"


def service_playbill_proposal_status(
    instance: PlaybillInstance,
    *,
    proposal_id: str,
) -> PlaybillProposalListEntryV1:
    """The one proposal's list entry at the current accepted coordinate, read by ID.

    It is the list's own entry for that ID, so retained partial evidence answers
    ``incomplete`` with its reasons rather than refusing; whatever evidence is
    present is still read and authenticated.
    """

    evidence = instance.proposal_evidence()
    resolved = evidence.resolve_proposal_id(proposal_id)
    try:
        ProposalDigest.from_tagged(resolved)
    except ValueError as exc:
        raise ProposalNotFoundError(proposal_id) from exc
    coordinate = AcceptedCoordinate.from_internal(instance.accepted_coordinate())
    entry = next(
        (
            item
            for item in _proposal_entries(instance, coordinate, resolved, require_evidence=False)
            if item.proposal_id == resolved
        ),
        None,
    )
    if entry is None:
        raise ProposalNotFoundError(proposal_id)
    missing = set(entry.incomplete_reasons)
    if "missing_admission" not in missing:
        evidence.read_admission(resolved)
    if "missing_evaluation" not in missing:
        evaluation = evidence.read_evaluation(resolved)
        if (
            evaluation.candidate_digest is not None
            and "missing_candidate" not in missing
            and evidence.read_closed_locator(evaluation.candidate_digest) is None
        ):
            evidence.read_candidate(evaluation.candidate_digest)
    if entry.withdrawal_present:
        evidence.read_withdrawal(resolved)
    (entry,) = _with_closing_details(instance, _with_subject_counts(instance, (entry,)))
    return entry


def open_proposal_count(instance: PlaybillInstance) -> int:
    """How many proposals ``proposal list --status open`` shows, counted on the open locators.

    Open is a complete candidate (admission retained), neither refused,
    withdrawn nor accepted by the coordinate's own history sequence, whose
    parent is the coordinate's semantic root. The two locators of
    ``_open_candidates`` keep the listing's snapshot: a proposal accepted after
    the bound sequence is still open at it. Settled history is never visited.
    """

    coordinate = AcceptedCoordinate.from_internal(instance.accepted_coordinate())
    return len(_open_rows(instance, coordinate, columns="proposal_id,admitted_at_us"))


def open_proposal_at_target(
    instance: PlaybillInstance, target_ref: str
) -> PlaybillProposalListEntryV1 | None:
    """The open proposal under one exact target ref, if any: a dedupe by locator.

    The same entry ``proposal list --status open`` would show for it, read
    through the target-ref locator rather than the whole inventory.
    """

    coordinate = AcceptedCoordinate.from_internal(instance.accepted_coordinate())
    entry = next(
        (
            candidate
            for candidate in _proposal_entries(instance, coordinate, target_ref=target_ref)
            if candidate.status == "open"
        ),
        None,
    )
    if entry is None:
        return None
    (entry,) = _with_closing_details(instance, _with_subject_counts(instance, (entry,)))
    return entry


def proposal_is_open(instance: PlaybillInstance, proposal_id: str) -> bool:
    """Whether one proposal is still open: one indexed inventory row, no evidence read."""

    return proposal_inventory_status(instance, proposal_id) == "open"


def proposal_inventory_status(instance: PlaybillInstance, proposal_id: str) -> str | None:
    """One proposal's list status (``open``, ``awaiting_readmit``, ``settled``,
    ``incomplete``), or None when the inventory has no row: one indexed row."""

    coordinate = AcceptedCoordinate.from_internal(instance.accepted_coordinate())
    for entry in _proposal_entries(instance, coordinate, proposal_id, require_evidence=False):
        return entry.status
    return None


def _proposal_entries(
    instance: PlaybillInstance,
    coordinate: AcceptedCoordinate,
    proposal_id: str | None = None,
    *,
    require_evidence: bool = True,
    target_ref: str | None = None,
) -> tuple[PlaybillProposalListEntryV1, ...]:
    """List entries, or one ID's, or one target ref's; ``require_evidence`` makes that
    ID's records mandatory."""
    evidence = instance.proposal_evidence()
    if proposal_id is not None and require_evidence:
        # A selected status is an evidence read, not an inventory-only answer.
        evidence.read_admission(proposal_id)
        evaluation = evidence.read_evaluation(proposal_id)
        if (
            evaluation.candidate_digest is not None
            and evidence.read_closed_locator(evaluation.candidate_digest) is None
        ):
            evidence.read_candidate(evaluation.candidate_digest)
        evidence.read_withdrawal(proposal_id)
    with _bound_inventory(instance, coordinate) as bound:
        if bound is None:
            return ()
        connection, sequence = bound
        rows = connection.execute(
            "SELECT p.*, CASE WHEN evaluation_status='refused' THEN 'refused' "
            "WHEN accepted_sequence<=? THEN 'accepted' "
            "WHEN withdrawal_path IS NOT NULL THEN 'withdrawn' "
            "WHEN candidate_parent_semantic_root=? THEN NULL ELSE 'stale' END AS reason "
            "FROM proposals p "
            + (
                "WHERE proposal_id=? "
                if proposal_id is not None
                else "INDEXED BY proposals_by_target WHERE target_ref=? "
                if target_ref is not None
                else ""
            )
            + "ORDER BY admitted_at_us,proposal_id",
            (sequence, coordinate.semantic_root)
            + (
                (proposal_id,)
                if proposal_id is not None
                else (target_ref,)
                if target_ref is not None
                else ()
            ),
        ).fetchall()
    moved = [
        row
        for row in rows
        if row["reason"] == "stale"
        and row["admission_path"] is not None
        and row["evaluation_status"] == "candidate"
        and row["candidate_parent_semantic_root"] is not None
    ]
    overlaps: dict[str, tuple[str, ...]] = {}
    if moved:
        from cruxible_core.service.proposals.staleness import overlap_check

        with overlap_check(instance, coordinate) as check:
            overlaps = {
                row["proposal_id"]: check(
                    proposal_id=row["proposal_id"],
                    candidate_digest=row["candidate_digest"],
                    parent_semantic_root=row["candidate_parent_semantic_root"],
                )
                for row in moved
            }
    entries = []
    for row in rows:
        missing: list[ProposalIncompleteReason] = []
        if row["admission_path"] is None:
            missing.append("missing_admission")
        if row["evaluation_status"] == "missing":
            missing.append("missing_evaluation")
        elif (
            row["evaluation_status"] == "candidate"
            and row["candidate_parent_semantic_root"] is None
        ):
            missing.append("missing_candidate")
        reason = row["reason"]
        # A moved base settles nothing. The candidate awaits its author's readmit
        # only when history changed what it touches since its base; otherwise it
        # is open, and approval or activation lands it at the head.
        stale_paths = overlaps.get(row["proposal_id"], ()) if reason == "stale" else ()
        awaiting_readmit = bool(stale_paths) and not missing
        if reason == "stale":
            reason = None
        superseded_by = closed_by = None
        if reason == "withdrawn":
            # One closing record carries every ending; its kind tells them apart.
            closed = evidence.read_withdrawal(row["proposal_id"])
            if closed is not None and closed.kind == "rejected":
                reason = "rejected"
            elif closed is not None and closed.is_superseded and not missing:
                reason = "superseded"
                superseded_by = closed.superseded_by
                # A record from before the superseded kind names the author,
                # who did not close it: who did is not recorded, so not shown.
                closed_by = closed.actor_id if closed.kind == "superseded" else None
        entries.append(
            PlaybillProposalListEntryV1(
                proposal_id=row["proposal_id"],
                actor_id=row["actor_id"],
                target_ref=row["target_ref"],
                admitted_at=timestamp(row["admitted_at_us"])
                if row["admitted_at_us"] is not None
                else None,
                verdict=None if row["evaluation_status"] == "missing" else row["evaluation_status"],
                candidate_digest=row["candidate_digest"],
                status=(
                    "incomplete"
                    if missing
                    else "awaiting_readmit"
                    if awaiting_readmit
                    else "open"
                    if reason is None
                    else "settled"
                ),
                terminal_reason=None if missing else reason,
                incomplete_reasons=tuple(missing),
                withdrawal_present=row["withdrawal_path"] is not None,
                stale_paths=stale_paths if awaiting_readmit else (),
                accepted_generation=(
                    int(row["accepted_sequence"]) if not missing and reason == "accepted" else None
                ),
                superseded_by=superseded_by,
                closed_by=closed_by,
            )
        )
    return tuple(entries)


def _with_subject_counts(
    instance: PlaybillInstance,
    entries: tuple[PlaybillProposalListEntryV1, ...],
) -> tuple[PlaybillProposalListEntryV1, ...]:
    """Seek only this page's open Claim slots, after pagination and cursor hashing.

    The index drops these slots on settlement. A closed card must not claim
    zero affected Subjects. For a proposal that was open at an earlier pinned
    coordinate and settled/closed since, recover its exact Claim slots from its
    retained or settled candidate rather than reporting zero.
    """
    from cruxible_core.indexes.proposals.proposal_index import _claim_slots
    from cruxible_core.indexes.subject_identity import subject_kind_of

    pending = [entry.proposal_id for entry in entries if entry.status in _UNSETTLED_STATUSES]
    if not pending:
        return entries
    evidence = instance.proposal_evidence()
    assert evidence.index is not None
    kinds: dict[str, set[str]] = {key: set() for key in pending}
    counts: dict[str, int] = defaultdict(int)
    closed_since_pin: list[tuple[str, str | None, str | None]] = []
    with evidence.index.read(evidence) as connection:
        for start in range(0, len(pending), 500):
            keys = pending[start : start + 500]
            marks = ",".join("?" for _ in keys)
            for proposal, path in connection.execute(
                "SELECT DISTINCT proposal_id,subject_path FROM proposal_subjects "
                f"INDEXED BY proposal_subjects_by_proposal WHERE proposal_id IN ({marks})",
                keys,
            ):
                kinds[proposal].add(subject_kind_of(path)[0])
                counts[proposal] += 1
            for proposal, candidate_digest, tree_oid in connection.execute(
                "SELECT proposal_id,candidate_digest,evaluated_tree_oid FROM proposals "
                f"WHERE proposal_id IN ({marks}) "
                "AND (accepted_sequence IS NOT NULL OR withdrawal_path IS NOT NULL "
                "OR EXISTS(SELECT 1 FROM proposal_readmissions r "
                "WHERE r.source_proposal_id=proposals.proposal_id))",
                keys,
            ):
                closed_since_pin.append((proposal, candidate_digest, tree_oid))
    for proposal, candidate_digest, tree_oid in closed_since_pin:
        try:
            slots = _claim_slots(evidence, candidate_digest, tree_oid)
        except CoreError:
            kinds.pop(proposal, None)
            continue
        subjects = {subject for subject, _predicate in slots}
        kinds[proposal] = {subject_kind_of(path)[0] for path in subjects}
        counts[proposal] = len(subjects)
    return tuple(
        entry.model_copy(
            update={
                "affected_subject_count": counts[entry.proposal_id],
                "affected_subject_kinds": tuple(sorted(kinds[entry.proposal_id])),
            }
        )
        if entry.proposal_id in kinds
        else entry
        for entry in entries
    )


def _with_closing_details(
    instance: PlaybillInstance, entries: tuple[PlaybillProposalListEntryV1, ...]
) -> tuple[PlaybillProposalListEntryV1, ...]:
    """The entries a caller is about to return, each rejected or withdrawn one
    with who closed it, when and the reason given.

    Read from the closing record, one keyed read per such entry, and only for
    the entries handed in: a list page's rows after the page is selected, or
    the one entry of a by-ID read. The entries a listing filters, pages and
    pins in its cursor never carry reason text.
    """

    evidence = instance.proposal_evidence()
    detailed = []
    for entry in entries:
        if entry.terminal_reason in {"rejected", "withdrawn"}:
            closed = evidence.read_withdrawal(entry.proposal_id)
            if closed is not None:
                entry = entry.model_copy(
                    update={
                        "closed_by": closed.actor_id,
                        "closed_at": closed.withdrawn_at,
                        "closed_reason": closed.reason,
                    }
                )
        detailed.append(entry)
    return tuple(detailed)


@contextmanager
def _bound_inventory(
    instance: PlaybillInstance,
    coordinate: AcceptedCoordinate,
) -> Iterator[tuple[sqlite3.Connection, int] | None]:
    """One proposal-index read bound to the history sequence of `coordinate`.

    Yields None for an instance that has never admitted a proposal.
    """

    evidence = instance.proposal_evidence()
    assert evidence.index is not None
    with evidence.index.read(evidence) as connection:
        if connection.execute("SELECT 1 FROM proposals LIMIT 1").fetchone() is None:
            yield None
            return
    with instance.accepted_history_reader(at=coordinate) as history:
        with evidence.index.read(evidence) as connection:
            generation = connection.execute(
                "SELECT git_oid,semantic_root,generation_root,compiler_digest "
                "FROM accepted_generations WHERE sequence=?",
                (history.sequence,),
            ).fetchone()
            if tuple(generation or ()) != (
                coordinate.git_oid,
                coordinate.semantic_root,
                coordinate.generation_root,
                coordinate.compiler_digest,
            ):
                raise ProposalIntegrityError("proposal inventory history binding differs")
            yield connection, history.sequence


_OVERLAP_COLUMNS = (
    "proposal_id",
    "admitted_at_us",
    "candidate_digest",
    "candidate_parent_semantic_root",
)


def _open_rows(
    instance: PlaybillInstance,
    coordinate: AcceptedCoordinate,
    *,
    columns: str,
    where: str = "",
    parameters: tuple[str, ...] = (),
) -> list[sqlite3.Row]:
    """Open candidates at `coordinate`: on its semantic root, or behind it with nothing
    they touch changed since their base (``staleness.overlap_check``).

    The second locator reads only unsettled candidates whose parent is not the
    coordinate's, each checked by its own keys; ``where`` narrows both.
    """

    selected = ",".join(
        dict.fromkeys((*(item.strip() for item in columns.split(",")), *_OVERLAP_COLUMNS))
    )
    extra = f" AND {where}" if where else ""
    with _bound_inventory(instance, coordinate) as bound:
        if bound is None:
            return []
        connection, sequence = bound
        here = _open_candidates(
            connection,
            sequence,
            columns=selected,
            where="candidate_parent_semantic_root=?" + extra,
            parameters=(coordinate.semantic_root, *parameters),
        )
        moved = _open_candidates(
            connection,
            sequence,
            columns=selected,
            where="candidate_parent_semantic_root IS NOT NULL "
            "AND candidate_parent_semantic_root!=?" + extra,
            parameters=(coordinate.semantic_root, *parameters),
        )
    if not moved:
        return here
    from cruxible_core.service.proposals.staleness import overlap_check

    with overlap_check(instance, coordinate) as check:
        landable = [
            row
            for row in moved
            if not check(
                proposal_id=row["proposal_id"],
                candidate_digest=row["candidate_digest"],
                parent_semantic_root=row["candidate_parent_semantic_root"],
            )
        ]
    return sorted([*here, *landable], key=lambda row: (row["admitted_at_us"], row["proposal_id"]))


def _open_candidates(
    connection: sqlite3.Connection,
    sequence: int,
    *,
    columns: str,
    where: str,
    parameters: tuple[str, ...],
) -> list[sqlite3.Row]:
    """Admitted, unwithdrawn candidates that history at `sequence` had not settled.

    Two locators, so settled candidates are never enumerated: the open locator
    holds candidates no generation has settled, and the acceptance locator adds
    those settled only after `sequence` -- empty at the head, and bounded by the
    history after an older coordinate rather than by all of it.
    """

    open_rows = (
        f"SELECT {columns} FROM proposals WHERE evaluation_status='candidate' "
        "AND withdrawal_path IS NULL AND admission_path IS NOT NULL "
        f"AND {{settled}} AND {where}"
    )
    return connection.execute(
        open_rows.format(settled="accepted_sequence IS NULL")
        + " UNION ALL "
        + open_rows.format(settled="accepted_sequence>?")
        + " ORDER BY admitted_at_us,proposal_id",
        (*parameters, sequence, *parameters),
    ).fetchall()


@dataclass(frozen=True)
class StaleProposal:
    """A candidate evaluated against a state accepted head has since moved past."""

    proposal_id: str
    actor_id: str
    target_ref: str
    admitted_at: str
    candidate_parent_semantic_root: str
    candidate_digest: str
    #: The paths changed since its base that its change set touches or is
    #: judged under: why it is stale. Never empty.
    stale_paths: tuple[str, ...] = ()


def readmission_operation_digest(proposal_id: str, coordinate: AcceptedCoordinate) -> str:
    """The one readmission of `proposal_id` that `coordinate` admits."""

    return ProposalReadmissionLink(
        source_proposal_id=proposal_id, coordinate=coordinate
    ).operation_digest


_READMISSION_REF = "refs/proposals/{actor_id}/readmit-"


def _readmission_target_ref(actor_id: str, operation_digest: str) -> str:
    return (
        _READMISSION_REF.format(actor_id=actor_id) + operation_digest.removeprefix("sha256:")[:24]
    )


@dataclass(frozen=True)
class ProposalReadmission:
    """A proposal that readmitted another: the supersession link, as its admission records it.

    ``accepted``: history at the read coordinate settled it, so the source's
    change is accepted under this proposal id. Otherwise it is a candidate
    nobody withdrew, which still carries the change as an open or a stale
    proposal of its own.
    """

    proposal_id: str
    accepted: bool


@dataclass(frozen=True)
class _LinkedReadmission:
    proposal_id: str
    link: ProposalReadmissionLink
    evaluation_status: str
    withdrawn: bool
    accepted_sequence: int | None


def _readmissions_by_source(
    instance: PlaybillInstance,
    connection: sqlite3.Connection,
    source_proposal_ids: Sequence[str],
) -> dict[str, tuple[_LinkedReadmission, ...]]:
    """Readmissions linked to ``source_proposal_ids``, keyed by each stale source.

    Seeks ``proposal_readmissions`` keyed by ``(source_proposal_id, proposal_id)``
    joined with ``proposals`` so cost is ``O(len(source_proposal_ids) + matches)``
    instead of opening every historical readmission authored by an actor. What
    links a readmission to its source remains the immutable ``readmits`` record
    on its admission (bound through ``source_compilation_digest``), which is
    still verified for every matched row.
    """

    unique_sources = tuple(dict.fromkeys(source_proposal_ids))
    if not unique_sources:
        return {}
    evidence = instance.proposal_evidence()
    found: dict[str, list[_LinkedReadmission]] = {}
    chunk_size = 500
    for start in range(0, len(unique_sources), chunk_size):
        chunk = unique_sources[start : start + chunk_size]
        placeholders = ",".join("?" for _ in chunk)
        rows = connection.execute(
            "SELECT r.source_proposal_id,p.proposal_id,p.evaluation_status,"
            "p.withdrawal_path,p.accepted_sequence "
            "FROM proposal_readmissions r "
            "JOIN proposals p ON p.proposal_id=r.proposal_id "
            f"WHERE r.source_proposal_id IN ({placeholders}) AND p.admission_path IS NOT NULL "
            "ORDER BY p.admitted_at_us,p.proposal_id",
            chunk,
        ).fetchall()
        for row in rows:
            link = evidence.read_admission(row["proposal_id"]).readmits
            if link is None or link.source_proposal_id != row["source_proposal_id"]:
                continue
            found.setdefault(link.source_proposal_id, []).append(
                _LinkedReadmission(
                    proposal_id=row["proposal_id"],
                    link=link,
                    evaluation_status=row["evaluation_status"],
                    withdrawn=row["withdrawal_path"] is not None,
                    accepted_sequence=row["accepted_sequence"],
                )
            )
    return {source: tuple(items) for source, items in found.items()}


def _carrying_readmission(
    readmissions: Sequence[_LinkedReadmission], sequence: int
) -> ProposalReadmission | None:
    """The readmission that now carries a source's change, at history `sequence`.

    An accepted one wins, then a live one (a candidate nobody withdrew). A
    readmission that was refused or withdrawn carries nothing.
    """

    live: ProposalReadmission | None = None
    for item in readmissions:
        if item.accepted_sequence is not None and item.accepted_sequence <= sequence:
            return ProposalReadmission(item.proposal_id, accepted=True)
        if live is None and item.evaluation_status == "candidate" and not item.withdrawn:
            live = ProposalReadmission(item.proposal_id, accepted=False)
    return live


def proposal_readmission(
    instance: PlaybillInstance,
    coordinate: AcceptedCoordinate,
    proposal_id: str,
) -> ProposalReadmission | None:
    """The readmission carrying `proposal_id`'s change at `coordinate`, if any."""

    instance.proposal_evidence().read_admission(proposal_id)
    with _bound_inventory(instance, coordinate) as bound:
        if bound is None:
            return None
        connection, sequence = bound
        linked = _readmissions_by_source(instance, connection, (proposal_id,))
        return _carrying_readmission(linked.get(proposal_id, ()), sequence)


def stale_unreadmitted_proposals(
    instance: PlaybillInstance,
    coordinate: AcceptedCoordinate,
    *,
    actor_id: str | None = None,
) -> tuple[StaleProposal, ...]:
    """The inventory's stale proposals nobody has withdrawn or readmitted.

    Exactly `proposal list`'s `awaiting_readmit` status -- a candidate neither
    refused, accepted nor withdrawn whose parent semantic root is not the
    coordinate's, and which history changed a path of since its base
    (``StaleProposal.stale_paths``, ``staleness.overlap_check``) -- read
    through the open-parent locator rather than the whole inventory;
    ``actor_id`` keeps only that author's. A proposal readmitted at this
    coordinate is answered. So is one whose readmission still carries its
    change: that readmission was accepted -- the change landed, under another
    proposal id -- or is a live proposal that answers for itself. Every link
    is the ``readmits`` record on the readmission's own admission
    (``_readmissions_by_source``), never a ref's spelling.
    """

    with _bound_inventory(instance, coordinate) as bound:
        if bound is None:
            return ()
        connection, sequence = bound
        where = "candidate_parent_semantic_root IS NOT NULL AND candidate_parent_semantic_root!=?"
        parameters: tuple[str, ...] = (coordinate.semantic_root,)
        if actor_id is not None:
            where += " AND actor_id=?"
            parameters += (actor_id,)
        rows = _open_candidates(
            connection,
            sequence,
            columns=(
                "proposal_id,actor_id,target_ref,admitted_at_us,"
                "candidate_parent_semantic_root,candidate_digest"
            ),
            where=where,
            parameters=parameters,
        )
        stale = []
        linked_by_source = _readmissions_by_source(
            instance, connection, [row["proposal_id"] for row in rows]
        )
        for row in rows:
            linked = linked_by_source.get(row["proposal_id"], ())
            here = readmission_operation_digest(row["proposal_id"], coordinate)
            # Readmitted at this coordinate (whatever its verdict: readmit
            # answers that one again), or carried by a readmission elsewhere.
            if any(item.link.operation_digest == here for item in linked):
                continue
            if _carrying_readmission(linked, sequence):
                continue
            stale.append(
                StaleProposal(
                    proposal_id=row["proposal_id"],
                    actor_id=row["actor_id"],
                    target_ref=row["target_ref"],
                    admitted_at=timestamp(row["admitted_at_us"]),
                    candidate_parent_semantic_root=row["candidate_parent_semantic_root"],
                    candidate_digest=row["candidate_digest"],
                )
            )
    if not stale:
        return ()
    from dataclasses import replace

    from cruxible_core.service.proposals.staleness import overlap_check

    # A moved base alone is not stale: only a change since it to something the
    # proposal touches or is judged under is (one keyed seek per key).
    with overlap_check(instance, coordinate) as check:
        named = [
            replace(
                proposal,
                stale_paths=check(
                    proposal_id=proposal.proposal_id,
                    candidate_digest=proposal.candidate_digest,
                    parent_semantic_root=proposal.candidate_parent_semantic_root,
                ),
            )
            for proposal in stale
        ]
    return tuple(proposal for proposal in named if proposal.stale_paths)


@dataclass(frozen=True)
class ProposalAwaitingApproval:
    """An open candidate one more eligible signer's approval would advance."""

    proposal_id: str
    actor_id: str
    target_ref: str
    admitted_at: str
    candidate_digest: str
    minimum_distinct_signers: int
    eligible_approvals: int


def _signature_required_unsigned(
    candidate: CandidateRecord,
    signers: set[str],
    ordinary_principal_ids: frozenset[str],
) -> bool:
    """Whether settlement still needs a signature the approval policy does not ask for.

    A compiler upgrade settles only with at least one signed client approval,
    whatever the approval policy says (settlement refuses "compiler upgrade
    requires a signed client approval"). Under a policy with no independent
    requirement, the creator's own signature counts, as settlement counts it.
    """

    return any(member.artifact_kind == "compiler-upgrade" for member in candidate.members) and not (
        signers & ordinary_principal_ids
    )


def proposals_awaiting_approval(
    instance: PlaybillInstance,
    coordinate: AcceptedCoordinate,
    *,
    principal_id: str,
    ordinary_principal_ids: frozenset[str],
) -> tuple[ProposalAwaitingApproval, ...]:
    """Open candidates at `coordinate` whose approval `principal_id` could supply.

    Read through the open-parent locator: candidates neither refused, accepted
    nor withdrawn whose parent is the coordinate's semantic root, so approval
    is what stands between them and activation. A candidate qualifies while its
    approval requirement is unmet -- counted exactly as activation counts it,
    over distinct active ordinary signers other than its creator -- and this
    principal is such a signer who has not signed it yet. A compiler upgrade
    also qualifies while it carries no signature at all (settlement requires
    one even when the policy does not), and then its creator may give it.
    `ordinary_principal_ids` is the coordinate's active ordinary registry.
    """

    if principal_id not in ordinary_principal_ids:
        return ()
    evidence = instance.proposal_evidence()
    rows = _open_rows(
        instance,
        coordinate,
        columns="proposal_id,actor_id,target_ref,admitted_at_us,candidate_digest",
    )
    awaiting = []
    for row in rows:
        counts = _approval_awaited(
            evidence,
            row["candidate_digest"],
            actor_id=row["actor_id"],
            principal_id=principal_id,
            ordinary_principal_ids=ordinary_principal_ids,
            include_self_approval_policy=True,
        )
        if counts is None:
            continue
        eligible, minimum = counts
        awaiting.append(
            ProposalAwaitingApproval(
                proposal_id=row["proposal_id"],
                actor_id=row["actor_id"],
                target_ref=row["target_ref"],
                admitted_at=timestamp(row["admitted_at_us"]),
                candidate_digest=row["candidate_digest"],
                minimum_distinct_signers=minimum,
                eligible_approvals=eligible,
            )
        )
    return tuple(awaiting)


def _is_principal_lifecycle_only(candidate: CandidateRecord) -> bool:
    return bool(candidate.members) and all(
        member.artifact_kind == "principal-lifecycle" for member in candidate.members
    )


def _is_compiler_upgrade(candidate: CandidateRecord) -> bool:
    return any(member.artifact_kind == "compiler-upgrade" for member in candidate.members)


def _approval_awaited(
    evidence: ProposalEvidenceStore,
    candidate_digest: str,
    *,
    actor_id: str,
    principal_id: str,
    ordinary_principal_ids: frozenset[str],
    include_self_approval_policy: bool = False,
) -> tuple[int, int] | None:
    """(eligible approvals, minimum) when `principal_id`'s approval would advance it, else None.

    Counted over distinct active ordinary signers other than the creator. When
    ``include_self_approval_policy`` is set (open proposals at the head), an
    open non-principal-lifecycle proposal under ``self_approval_allowed`` (no
    ``approval_requirements`` on the candidate) still surfaces to another active
    ordinary principal while it has no independent approval, so a reviewer sees
    open proposals waiting for review. A compiler upgrade with no signature at
    all waits on one, which its creator may give.
    """

    candidate = evidence.read_candidate(candidate_digest)
    signers = {
        submission.attestation.signer_id for submission in evidence.read_approvals(candidate_digest)
    }
    if principal_id in signers:
        return None
    if candidate.approval_requirements:
        if actor_id == principal_id:
            return None  # The creator never counts toward an independent requirement.
        eligible = len((signers - {actor_id}) & ordinary_principal_ids)
        minimum = candidate.approval_requirements[0].minimum_distinct_signers
        return None if eligible >= minimum else (eligible, minimum)
    if _signature_required_unsigned(candidate, signers, ordinary_principal_ids):
        return 0, 1
    if (
        not include_self_approval_policy
        or _is_principal_lifecycle_only(candidate)
        or actor_id == principal_id
    ):
        return None
    eligible = len((signers - {actor_id}) & ordinary_principal_ids)
    return None if eligible >= 1 else (eligible, 1)


def stale_proposals_awaiting_approval(
    instance: PlaybillInstance,
    coordinate: AcceptedCoordinate,
    *,
    principal_id: str,
    ordinary_principal_ids: frozenset[str],
) -> tuple[tuple[StaleProposal, int, int], ...]:
    """Stale proposals `principal_id` would approve, were they at the head: the approver's view.

    Exactly ``stale_unreadmitted_proposals`` (``proposal list``'s
    ``awaiting_readmit``), kept where this principal's approval is one the
    candidate still awaits, counted as ``proposals_awaiting_approval`` counts
    it. No approval can settle one as it stands: it awaits its author's
    readmit, and only then this principal's review. Each comes with its
    (eligible approvals, minimum). O(stale open candidates), as the listing.
    """

    if principal_id not in ordinary_principal_ids:
        return ()
    evidence = instance.proposal_evidence()
    found = []
    for proposal in stale_unreadmitted_proposals(instance, coordinate):
        counts = _approval_awaited(
            evidence,
            proposal.candidate_digest,
            actor_id=proposal.actor_id,
            principal_id=principal_id,
            ordinary_principal_ids=ordinary_principal_ids,
        )
        if counts is not None:
            found.append((proposal, *counts))
    return tuple(found)


@dataclass(frozen=True)
class ProposalAwaitingActivation:
    """One of a principal's own open candidates whose approval requirement is met."""

    proposal_id: str
    target_ref: str
    admitted_at: str
    candidate_digest: str
    approvals: int
    #: Whether its approval policy asked for any approval (met), or none at all.
    approval_required: bool


def proposals_awaiting_activation(
    instance: PlaybillInstance,
    coordinate: AcceptedCoordinate,
    *,
    principal_id: str,
    ordinary_principal_ids: frozenset[str],
) -> tuple[ProposalAwaitingActivation, ...]:
    """The principal's own open candidates at `coordinate` that activation is next for.

    Read through the open-parent locator, like ``proposals_awaiting_approval``:
    candidates neither refused, accepted nor withdrawn whose parent is the
    coordinate's semantic root. Under ``independent_approval_required``, a
    candidate qualifies once its requirement is met. Under
    ``self_approval_allowed``, an unapproved normal candidate is withheld while
    another active ordinary principal could review it, so ``next`` does not
    steer a self-approving author at activating its own ``accept=never``
    proposal; once that reviewer approves it (for example with ``hold=true``),
    it surfaces here. A sole principal still sees its own candidate. A principal-lifecycle
    candidate is the actor's own signature to give first, and a compiler upgrade
    needs at least one active ordinary signature before settlement.
    """

    evidence = instance.proposal_evidence()
    rows = _open_rows(
        instance,
        coordinate,
        columns="proposal_id,actor_id,target_ref,admitted_at_us,candidate_digest",
        where="actor_id=?",
        parameters=(principal_id,),
    )
    ready = []
    for row in rows:
        candidate = evidence.read_candidate(row["candidate_digest"])
        if _is_principal_lifecycle_only(candidate):
            continue
        signers = {
            submission.attestation.signer_id
            for submission in evidence.read_approvals(row["candidate_digest"])
        }
        eligible = len((signers - {row["actor_id"]}) & ordinary_principal_ids)
        if candidate.approval_requirements:
            if eligible < candidate.approval_requirements[0].minimum_distinct_signers:
                continue
        elif _is_compiler_upgrade(candidate):
            if _signature_required_unsigned(candidate, signers, ordinary_principal_ids):
                # Settlement needs a signature first: the approval row offers it.
                continue
        elif eligible < 1 and ordinary_principal_ids - {row["actor_id"]}:
            # Another principal can review: do not steer the author to activate its
            # own unapproved proposal. Alone, the author's activation is the only path.
            continue
        ready.append(
            ProposalAwaitingActivation(
                proposal_id=row["proposal_id"],
                target_ref=row["target_ref"],
                admitted_at=timestamp(row["admitted_at_us"]),
                candidate_digest=row["candidate_digest"],
                approvals=eligible,
                approval_required=bool(candidate.approval_requirements),
            )
        )
    return tuple(ready)


@dataclass(frozen=True)
class CallerProposalWork:
    """One caller's proposal-queue slices at one coordinate, computed in one pass."""

    stale_authored: tuple[StaleProposal, ...] = ()
    awaiting_approval: tuple[ProposalAwaitingApproval, ...] = ()
    stale_awaiting_approval: tuple[tuple[StaleProposal, int, int], ...] = ()
    awaiting_activation: tuple[ProposalAwaitingActivation, ...] = ()


def _approval_awaited_from_loaded(
    candidate: CandidateRecord,
    signers: set[str],
    *,
    actor_id: str,
    principal_id: str,
    ordinary_principal_ids: frozenset[str],
    include_self_approval_policy: bool = False,
) -> tuple[int, int] | None:
    if principal_id in signers:
        return None
    if candidate.approval_requirements:
        if actor_id == principal_id:
            return None
        eligible = len((signers - {actor_id}) & ordinary_principal_ids)
        minimum = candidate.approval_requirements[0].minimum_distinct_signers
        return None if eligible >= minimum else (eligible, minimum)
    if _signature_required_unsigned(candidate, signers, ordinary_principal_ids):
        return 0, 1
    if (
        not include_self_approval_policy
        or _is_principal_lifecycle_only(candidate)
        or actor_id == principal_id
    ):
        return None
    eligible = len((signers - {actor_id}) & ordinary_principal_ids)
    return None if eligible >= 1 else (eligible, 1)


def caller_proposal_work(
    instance: PlaybillInstance,
    coordinate: AcceptedCoordinate,
    *,
    principal_id: str,
    ordinary_principal_ids: frozenset[str],
) -> CallerProposalWork:
    """Compute stale, approval, stale-approval, and activation slices in one shared pass.

    Shares one ``_bound_inventory`` read, one ``_readmissions_by_source`` probe,
    one ``overlap_check`` context (at most one check per moved candidate), and
    per-call candidate/approval memoization across all four ``next`` proposal
    builders. Output matches calling ``stale_unreadmitted_proposals``,
    ``proposals_awaiting_approval``, ``stale_proposals_awaiting_approval``, and
    ``proposals_awaiting_activation`` independently.
    """

    is_ordinary = principal_id in ordinary_principal_ids
    columns = (
        "proposal_id,actor_id,target_ref,admitted_at_us,"
        "candidate_parent_semantic_root,candidate_digest"
    )
    extra_where = "" if is_ordinary else " AND actor_id=?"
    extra_params: tuple[str, ...] = () if is_ordinary else (principal_id,)
    unreadmitted_ids: set[str] = set()
    with _bound_inventory(instance, coordinate) as bound:
        if bound is None:
            return CallerProposalWork()
        connection, sequence = bound
        here_rows = _open_candidates(
            connection,
            sequence,
            columns=columns,
            where="candidate_parent_semantic_root=?" + extra_where,
            parameters=(coordinate.semantic_root, *extra_params),
        )
        moved_rows = _open_candidates(
            connection,
            sequence,
            columns=columns,
            where="candidate_parent_semantic_root IS NOT NULL "
            "AND candidate_parent_semantic_root!=?" + extra_where,
            parameters=(coordinate.semantic_root, *extra_params),
        )
        if moved_rows:
            linked_by_source = _readmissions_by_source(
                instance, connection, [row["proposal_id"] for row in moved_rows]
            )
            for row in moved_rows:
                pid = row["proposal_id"]
                linked = linked_by_source.get(pid, ())
                here_digest = readmission_operation_digest(pid, coordinate)
                if any(item.link.operation_digest == here_digest for item in linked):
                    continue
                if _carrying_readmission(linked, sequence):
                    continue
                unreadmitted_ids.add(pid)

    stale_paths_by_id: dict[str, tuple[str, ...]] = {}
    if moved_rows:
        from cruxible_core.service.proposals.staleness import overlap_check

        with overlap_check(instance, coordinate) as check:
            stale_paths_by_id = {
                row["proposal_id"]: check(
                    proposal_id=row["proposal_id"],
                    candidate_digest=row["candidate_digest"],
                    parent_semantic_root=row["candidate_parent_semantic_root"],
                )
                for row in moved_rows
            }

    open_rows = sorted(
        [*here_rows, *(row for row in moved_rows if not stale_paths_by_id[row["proposal_id"]])],
        key=lambda row: (row["admitted_at_us"], row["proposal_id"]),
    )
    stale_all = [
        StaleProposal(
            proposal_id=row["proposal_id"],
            actor_id=row["actor_id"],
            target_ref=row["target_ref"],
            admitted_at=timestamp(row["admitted_at_us"]),
            candidate_parent_semantic_root=row["candidate_parent_semantic_root"],
            candidate_digest=row["candidate_digest"],
            stale_paths=paths,
        )
        for row in moved_rows
        if row["proposal_id"] in unreadmitted_ids
        and (paths := stale_paths_by_id[row["proposal_id"]])
    ]
    stale_authored = tuple(p for p in stale_all if p.actor_id == principal_id)

    evidence = instance.proposal_evidence()
    candidate_cache: dict[str, CandidateRecord] = {}
    signers_cache: dict[str, set[str]] = {}

    def loaded(candidate_digest: str) -> tuple[CandidateRecord, set[str]]:
        if candidate_digest not in candidate_cache:
            candidate_cache[candidate_digest] = evidence.read_candidate(candidate_digest)
            signers_cache[candidate_digest] = {
                submission.attestation.signer_id
                for submission in evidence.read_approvals(candidate_digest)
            }
        return candidate_cache[candidate_digest], signers_cache[candidate_digest]

    awaiting_approval: list[ProposalAwaitingApproval] = []
    stale_awaiting_approval: list[tuple[StaleProposal, int, int]] = []
    if is_ordinary:
        for row in open_rows:
            candidate, signers = loaded(row["candidate_digest"])
            counts = _approval_awaited_from_loaded(
                candidate,
                signers,
                actor_id=row["actor_id"],
                principal_id=principal_id,
                ordinary_principal_ids=ordinary_principal_ids,
                include_self_approval_policy=True,
            )
            if counts is not None:
                eligible, minimum = counts
                awaiting_approval.append(
                    ProposalAwaitingApproval(
                        proposal_id=row["proposal_id"],
                        actor_id=row["actor_id"],
                        target_ref=row["target_ref"],
                        admitted_at=timestamp(row["admitted_at_us"]),
                        candidate_digest=row["candidate_digest"],
                        minimum_distinct_signers=minimum,
                        eligible_approvals=eligible,
                    )
                )
        for proposal in stale_all:
            candidate, signers = loaded(proposal.candidate_digest)
            counts = _approval_awaited_from_loaded(
                candidate,
                signers,
                actor_id=proposal.actor_id,
                principal_id=principal_id,
                ordinary_principal_ids=ordinary_principal_ids,
            )
            if counts is not None:
                stale_awaiting_approval.append((proposal, *counts))

    awaiting_activation: list[ProposalAwaitingActivation] = []
    for row in open_rows:
        if row["actor_id"] != principal_id:
            continue
        candidate, signers = loaded(row["candidate_digest"])
        if _is_principal_lifecycle_only(candidate):
            continue
        eligible = len((signers - {row["actor_id"]}) & ordinary_principal_ids)
        if candidate.approval_requirements:
            if eligible < candidate.approval_requirements[0].minimum_distinct_signers:
                continue
        elif _is_compiler_upgrade(candidate):
            if _signature_required_unsigned(candidate, signers, ordinary_principal_ids):
                continue
        elif eligible < 1 and ordinary_principal_ids - {row["actor_id"]}:
            continue
        awaiting_activation.append(
            ProposalAwaitingActivation(
                proposal_id=row["proposal_id"],
                target_ref=row["target_ref"],
                admitted_at=timestamp(row["admitted_at_us"]),
                candidate_digest=row["candidate_digest"],
                approvals=eligible,
                approval_required=bool(candidate.approval_requirements),
            )
        )

    return CallerProposalWork(
        stale_authored=stale_authored,
        awaiting_approval=tuple(awaiting_approval),
        stale_awaiting_approval=tuple(stale_awaiting_approval),
        awaiting_activation=tuple(awaiting_activation),
    )


def proposal_touches(
    instance: PlaybillInstance, *, proposal_id: str
) -> tuple[tuple[str, tuple[str, ...]], ...]:
    """The Subjects one open proposal's Claim members are about, each with the fields it writes.

    ``(subject path, predicates)`` pairs, sorted; empty for a proposal with no
    Claim member (a definition, a policy) or one no longer open. One range of
    the proposal index's maintained ``proposal_subjects`` rows, by proposal.
    """

    evidence = instance.proposal_evidence()
    assert evidence.index is not None
    fields: dict[str, list[str]] = defaultdict(list)
    with evidence.index.read(evidence) as connection:
        for subject, predicate in connection.execute(
            "SELECT subject_path,predicate FROM proposal_subjects INDEXED BY "
            "proposal_subjects_by_proposal WHERE proposal_id=?",
            (proposal_id,),
        ):
            fields[str(subject)].append(str(predicate))
    return tuple((subject, tuple(sorted(fields[subject]))) for subject in sorted(fields))


@dataclass(frozen=True)
class PendingProposal:
    """An open proposal that would write fields of one Subject."""

    proposal_id: str
    actor_id: str
    #: The Subject's fields it writes, by predicate.
    predicates: tuple[str, ...]


def open_proposals_about(
    instance: PlaybillInstance, *, subject_path: str
) -> tuple[PendingProposal, ...]:
    """Open proposals with a Claim member about ``subject_path``, oldest first.

    One range of the proposal index's ``proposal_subjects`` rows for this
    Subject, which hold only open proposals (candidates, unwithdrawn, unsettled
    and not superseded by a readmission): a point lookup, flat in the number of
    other open proposals and in the instance.
    """

    evidence = instance.proposal_evidence()
    assert evidence.index is not None
    found: dict[str, tuple[str, list[str]]] = {}
    with evidence.index.read(evidence) as connection:
        for proposal_id, predicate, actor_id in connection.execute(
            "SELECT s.proposal_id,s.predicate,p.actor_id FROM proposal_subjects s "
            "JOIN proposals p ON p.proposal_id=s.proposal_id WHERE s.subject_path=? "
            "ORDER BY p.admitted_at_us,s.proposal_id,s.predicate",
            (subject_path,),
        ):
            found.setdefault(str(proposal_id), (str(actor_id), []))[1].append(str(predicate))
    return tuple(
        PendingProposal(proposal_id=proposal_id, actor_id=actor, predicates=tuple(predicates))
        for proposal_id, (actor, predicates) in found.items()
    )


_BARE_PROPOSAL_HEX_RE = re.compile(rf"^[0-9a-f]{{{MINIMUM_PREFIX_HEX},64}}$")


def service_resolve_playbill_proposal_selector(
    instance: PlaybillInstance,
    *,
    selector: str,
) -> ProposalSelectorResult:
    """Resolve a user selector once to immutable proposal admission evidence."""

    evidence = instance.proposal_evidence()
    assert evidence.index is not None
    # Hex is case-free: a bare (or ``sha256:``) hex selector in any case names the
    # lower-case id; a ref is matched as written.
    hex_part = selector.removeprefix("sha256:")
    if _BARE_PROPOSAL_HEX_RE.fullmatch(hex_part.lower()):
        lookup = f"sha256:{hex_part.lower()}"
    else:
        lookup = selector
    rows = evidence.index.rows(
        evidence, "proposal_id>=? AND proposal_id<?", (lookup, lookup + "\uffff")
    )
    proposal_ids = tuple(row["proposal_id"] for row in rows)
    try:
        resolved = resolve_id_prefix(lookup, proposal_ids, marker="sha256:", label="proposal")
    except AmbiguousIdPrefix as exc:
        raise ProposalSelectorAmbiguousError(selector, proposal_ids) from exc
    if resolved in proposal_ids:
        evidence.read_admission(resolved)
        return ProposalSelectorResult(selector=selector, proposal_id=resolved)
    target_oid = instance.proposal_ref_target(selector) if selector.startswith("refs/") else None
    if target_oid is not None:
        current = evidence.index.rows(
            evidence, "candidate_commit_oid=? AND target_ref=?", (target_oid, selector)
        )
        if len(current) == 1:
            resolved = current[0]["proposal_id"]
            evidence.read_admission(resolved)
            return ProposalSelectorResult(selector=selector, proposal_id=resolved)
    # Only the historical ambiguity diagnostic needs every admission for a ref.
    rows = evidence.index.rows(evidence, "target_ref=?", (selector,))
    if rows:
        raise ProposalSelectorAmbiguousError(selector, tuple(row["proposal_id"] for row in rows))
    raise ProposalNotFoundError(selector)


def _proposal_result(
    instance: PlaybillInstance,
    proposal_id: str,
    *,
    allow_closed_candidate: bool = False,
) -> ProposalResult:
    evidence = instance.proposal_evidence()
    admission = evidence.read_admission(proposal_id)
    evaluation = evidence.read_evaluation(admission.proposal_id)
    if evaluation.candidate_digest is None:
        return ProposalResult(admission=admission, evaluation=evaluation, candidate=None)
    if (
        allow_closed_candidate
        and evidence.read_closed_locator(evaluation.candidate_digest) is not None
    ):
        return ProposalResult.model_construct(
            admission=admission, evaluation=evaluation, candidate=None
        )
    candidate = evidence.read_candidate(evaluation.candidate_digest)
    return ProposalResult(admission=admission, evaluation=evaluation, candidate=candidate)


def service_readmit_playbill_proposal(
    instance: PlaybillInstance,
    *,
    proposal_id: str,
    actor_id: str,
    dry_run: bool | None = None,
    at: str | None = None,
) -> PlaybillProposalReadmitResultV1:
    """Recompile retained input, or replay an exact-byte origin, at the head.

    ``dry_run`` evaluates the readmission on the admission path and admits
    nothing (R12); ``at`` pins a commit to the head the preview saw.
    """

    with change_scope(
        instance,
        dry_run=dry_run,
        at=at,
        kind="direct",
        operation="cruxible.proposal.readmit",
        describe=f"readmitting proposal {proposal_id}",
    ) as mode:
        return _readmit(instance, mode, proposal_id=proposal_id, actor_id=actor_id)


def _readmit(
    instance: PlaybillInstance, mode: ChangeMode, *, proposal_id: str, actor_id: str
) -> PlaybillProposalReadmitResultV1:
    source = _proposal_result(instance, proposal_id, allow_closed_candidate=True)
    if source.admission.actor_id != actor_id:
        raise ProposalReadmitNotAuthor(proposal_id, author=source.admission.actor_id)
    from cruxible_core.service.proposals.recompile import recompiled_successor

    check_policy_change(
        "cruxible_proposal_readmit",
        instance_id=instance.descriptor.instance_id,
        candidate=source.candidate,
    )
    successor = recompiled_successor(instance, source)
    if successor.admission.proposal_id != source.admission.proposal_id:
        status = service_playbill_proposal_status(
            instance, proposal_id=successor.admission.proposal_id
        )
        if status.terminal_reason == "accepted":
            raise ProposalReadmitAlreadyAccepted(
                proposal_id, accepted_as=successor.admission.proposal_id
            )
        link = successor.admission.readmits
        assert link is not None
        return PlaybillProposalReadmitResultV1(
            source_proposal_id=proposal_id,
            operation_digest=link.operation_digest,
            proposal=ProposalInspection(proposal=successor, accepted_coordinate=link.coordinate),
        )
    # A stale proposal may be withdrawn instead of readmitted, and that is the
    # actor saying this tree will never be settled. Readmitting it would settle
    # exactly that tree, under a new proposal id, so it refuses here.
    instance.proposal_evidence().refuse_closed(source.admission.proposal_id)
    source_status = next(
        (
            entry
            for entry in _proposal_entries(
                instance,
                AcceptedCoordinate.from_internal(instance.accepted_coordinate()),
                proposal_id,
            )
            if entry.proposal_id == proposal_id
        ),
        None,
    )
    if source_status is None:  # pragma: no cover - a read admission always lists
        raise ProposalNotFoundError(proposal_id)
    if source_status.terminal_reason == "accepted":
        raise ProposalReadmitAlreadyAccepted(proposal_id)
    # An open proposal behind the head (nothing it touches changed since its
    # base) may be readmitted too: that lands the same change set at the head,
    # as its approval or activation would. One on the head is not stale.
    landing = source_status.status == "open" and (
        source.candidate is not None
        and source.candidate.candidate.parent_semantic_root
        != instance.accepted_coordinate().semantic_root
    )
    if source_status.status != "awaiting_readmit" and not landing:
        raise ProposalReadmitNotStale(
            proposal_id, status=source_status.terminal_reason or source_status.status
        )
    carried = proposal_readmission(
        instance,
        AcceptedCoordinate.from_internal(instance.accepted_coordinate()),
        proposal_id,
    )
    if carried is not None and carried.accepted:
        raise ProposalReadmitAlreadyAccepted(proposal_id, accepted_as=carried.proposal_id)
    from cruxible_core.service.proposals.recompile import recompile_proposal

    try:
        recompiled = recompile_proposal(
            instance,
            source,
            preview=mode.previewing,
            confirm_head=mode.confirm_head,
            triggered_by=actor_id,
        )
    except ProposalStale as exc:
        if exc.reason == "cruxible.authoring.slot_membership_changed":
            raise ProposalReadmitRequiresResubmission(
                f"Pinned slot membership changed ({exc.reason}); {exc.detail}. "
                "Run the write again at the current head."
            ) from exc
        raise readmit_refused(instance, source, exc) from exc
    if recompiled is not None:
        link = ProposalReadmissionLink(
            source_proposal_id=proposal_id, coordinate=recompiled.coordinate
        )
        if recompiled.proposal is None:
            result = PlaybillProposalReadmitResultV1(
                status="already_live",
                source_proposal_id=proposal_id,
                operation_digest=link.operation_digest,
                proposal=None,
                accepted_coordinate=recompiled.coordinate,
                reobservations_refused=recompiled.reobservations_refused,
            )
        else:
            result = PlaybillProposalReadmitResultV1(
                source_proposal_id=proposal_id,
                operation_digest=link.operation_digest,
                proposal=ProposalInspection(
                    status="would_propose" if mode.previewing else "admitted",
                    proposal=recompiled.proposal,
                    accepted_coordinate=recompiled.coordinate,
                ),
                reobservations_refused=recompiled.reobservations_refused,
            )
    elif exact_bytes_cannot_rebase(source):
        raise requires_resubmission(source, instance)
    elif landing and not mode.previewing:
        landed = land_exact_bytes(instance, source, mode=mode, triggered_by=actor_id)
        assert isinstance(landed, ProposalResult)
        link = landed.admission.readmits
        assert link is not None
        result = PlaybillProposalReadmitResultV1(
            source_proposal_id=proposal_id,
            operation_digest=link.operation_digest,
            proposal=ProposalInspection(proposal=landed, accepted_coordinate=link.coordinate),
        )
    else:
        result = _readmit_exact_bytes(
            instance, mode, source, proposal_id=proposal_id, actor_id=actor_id
        )
    if not mode.previewing:
        from cruxible_core.service.procedures.line_dispatch import reconcile_proposal_obligations

        if result.status == "already_live":
            reconcile_proposal_obligations(
                instance,
                proposal_id,
                known_state="settled",
                known_note="already_live",
            )
        elif (
            result.proposal is not None
            and isinstance(result.proposal.proposal, ProposalResult)
            and result.proposal.proposal.admission is not None
        ):
            reconcile_proposal_obligations(
                instance,
                proposal_id,
                replacement_proposal_id=result.proposal.proposal.admission.proposal_id,
            )
    return result


def holds_claim_type_closure(source: ProposalResult) -> bool:
    """A change set of several members holding a ClaimType: a closure built at its base."""

    return (
        source.candidate is not None
        and len(source.candidate.members) > 1
        and any(member.artifact_kind == "claim-type" for member in source.candidate.members)
    )


def _target_leaf(source: ProposalResult) -> str:
    """The proposal's ref leaf within its author's namespace (``refs/proposals/ACTOR/``)."""

    namespace = f"refs/proposals/{source.admission.actor_id}/"
    ref = source.admission.target_ref
    return ref[len(namespace) :] if ref.startswith(namespace) else ""


def cannot_rebase(source: ProposalResult, *, late_signer: bool = False) -> tuple[str, str] | None:
    """Why this change set may not be readmitted or landed by its own bytes, and the
    author's command that remakes it at the head; None when it may.

    The rule rc has always applied: a change set of several members holding a
    ClaimType carries a dependency closure built at its base and is never
    rebased by its bytes (one with retained authoring input recompiles at the
    head instead, and never gets here). The wording says which: a generated
    claim-type migration (its submitter's ``claim-type-migration-`` leaf in
    the author's namespace), a kit change (``kit-``), or another such change
    set. A signer registered after the base (``late_signer``) lands no kit
    change at all: a kit change was planned against the instance as it was
    then (ownership, requirements, provider pins, local edits), and only its
    author's fresh ``kit add`` or ``kit remove`` commit remakes it. The same
    holds at any landing for a kit change that revises or retires a SubjectKind:
    which kinds a retained definition still needs was judged at its base, and
    another change may have retired the others since.
    """

    leaf = _target_leaf(source)

    def kit() -> tuple[str, str]:
        kit_id = _kit_id(source) or "KIT"
        return (
            "is a kit change planned against an earlier state (kit ownership, "
            "requirements, provider pins, local edits)",
            f"removes kit {kit_id} again at the current head (kit remove)"
            if _is_kit_removal(source)
            else f"adds kit {kit_id} again at the current head (kit add)",
        )

    if holds_claim_type_closure(source):
        if leaf.startswith("claim-type-migration-"):
            return (
                "is a generated dependency-closure migration with no retained input",
                "migrates the ClaimType again (preflight, then submit) at the current head",
            )
        if leaf.startswith("kit-"):
            return kit()
        return (
            "holds a ClaimType among other members, a dependency closure built at its "
            "base, and has no retained input to rebuild it",
            "makes the change again at the current head",
        )
    if leaf.startswith("kit-") and (late_signer or _changes_subject_kind(source)):
        return kit()
    return None


def _changes_subject_kind(source: ProposalResult) -> bool:
    """Whether the change set revises, retires or deletes a SubjectKind it did not create."""

    return source.candidate is not None and any(
        member.path.startswith("subject-kinds/") and member.disposition != "create"
        for member in source.candidate.members
    )


def exact_bytes_cannot_rebase(source: ProposalResult) -> bool:
    return cannot_rebase(source) is not None


def requires_resubmission(
    source: ProposalResult, instance: PlaybillInstance | None = None
) -> ProposalReadmitRequiresResubmission:
    """The refusal for a change set that cannot be rebased by its bytes, by kind."""

    reason = cannot_rebase(source)
    assert reason is not None
    why, command = reason
    if why.startswith("is a generated"):
        return ProposalReadmitRequiresResubmission(repair=author_repair(source, instance))
    return ProposalReadmitRequiresResubmission(
        f"proposal {source.admission.proposal_id} {why}, so it is not readmitted or "
        f"landed by its old bytes; its author {source.admission.actor_id!r} {command}"
        + kit_source_note(source, instance),
        repair=author_repair(source, instance),
    )


def _kit_id(source: ProposalResult) -> str | None:
    """The kit a ``kit-{id}-{digest}`` proposal changes, from its leaf; None otherwise."""

    leaf = _target_leaf(source)
    if not leaf.startswith("kit-"):
        return None
    return leaf.removeprefix("kit-").rpartition("-")[0] or None


def _is_kit_removal(source: ProposalResult) -> bool:
    """Whether a kit proposal removes its kit rather than adding or changing it.

    Additions and removals share the ``kit-{id}-{digest}`` target, and the
    candidate does not tell them apart by itself (a removal that only keeps
    and carries retires nothing). The kit door records the transition on the
    admission (``kit_transition``). A kit proposal admitted before that field
    existed falls back to its rationale, written by one format for each:
    ``Remove kit {id} {version}.`` for a removal, Install/Upgrade/Downgrade/
    Reinstall for the rest; the check is that exact form.
    """

    kit_id = _kit_id(source)
    recorded = source.admission.kit_transition
    if kit_id is not None and recorded is not None:
        return recorded == "remove"
    rationale = source.admission.rationale or ""
    return (
        kit_id is not None
        and rationale.startswith(f"Remove kit {kit_id} ")
        and rationale.endswith(".")
    )


def author_repair(
    source: ProposalResult, instance: PlaybillInstance | None = None
) -> RepairOperation:
    """The author's command that remakes a change set its bytes cannot carry to the head.

    A kit change is its kit's own commit again: ``kit remove`` with the kit's id
    for a removal, ``kit add`` for an addition, naming ``base`` when it is the
    bundled base kit (``_kit_reference``) and otherwise leaving the kit operand
    to its author; a migration, or another closure, is authored again.
    """

    kit_id = _kit_id(source)
    if kit_id is not None:
        if _is_kit_removal(source):
            return RepairOperation(operation="cruxible.kit.remove", arguments={"kit_id": kit_id})
        reference = _kit_reference(_proposed_kit_receipt(source, kit_id, instance), kit_id)
        return RepairOperation(
            operation="cruxible.kit.add",
            arguments={} if reference is None else {"kit": reference},
        )
    if _target_leaf(source).startswith("claim-type-migration-"):
        return RepairOperation(operation="cruxible.claim-type.migrate")
    return RepairOperation(operation="cruxible.write")


def _proposed_kit_receipt(
    source: ProposalResult, kit_id: str, instance: PlaybillInstance | None
) -> KitReceipt | None:
    """The receipt a kit proposal installs, read from the proposal itself: one blob.

    It records the release (``version``) and where the author's client read the
    kit (``source``). None when it cannot be read; the repair then names less.
    """

    if instance is None:
        return None
    from cruxible_core.service.kits import proposed_kit_receipt

    try:
        return proposed_kit_receipt(
            instance,
            source.admission.candidate_tree_oid,
            kit_id,
            proposal_id=source.admission.proposal_id,
        )
    except (CoreError, ValueError, KeyError):
        return None


def _kit_reference(receipt: KitReceipt | None, kit_id: str) -> str | None:
    """The ``kit add`` reference that remakes a kit proposal, when the daemon vouches for one.

    Only the base kit this core bundles, recognized by its id and content
    digest (``kit add base`` adds exactly that). The source a client recorded
    is a free-form label (a folder's name, a ``--source`` value, a registry
    reference the daemon never resolved): it is shown in the message for the
    author to read and is never rendered as a command.
    """

    if receipt is None:
        return None
    from cruxible_core.service.kits import bundled_base_reference

    return bundled_base_reference(kit_id, receipt.content_digest)


def kit_source_note(source: ProposalResult, instance: PlaybillInstance | None) -> str:
    """What a stale kit addition's refusal adds when the repair cannot name its kit.

    The release it was and the source label its author's client recorded, for
    the author to choose the directory, layout or registry reference again.
    """

    kit_id = _kit_id(source)
    if kit_id is None or _is_kit_removal(source):
        return ""
    receipt = _proposed_kit_receipt(source, kit_id, instance)
    if receipt is None or _kit_reference(receipt, kit_id) is not None:
        return ""
    recorded = f" (recorded as {receipt.source})" if receipt.source else ""
    return (
        f": kit {kit_id} {receipt.version}, from the kit directory, layout or registry "
        f"reference it was added from{recorded}; the daemon holds the kit's bytes and "
        "that label, not a reference it can vouch for"
    )


def _readmit_exact_bytes(
    instance: PlaybillInstance,
    mode: ChangeMode,
    source: ProposalResult,
    *,
    proposal_id: str,
    actor_id: str,
    authorize: Callable[[AcceptedProjectionCoordinate, Mapping[str, bytes]], None] | None = None,
    expected_candidate: tuple[str, str] | None = None,
) -> PlaybillProposalReadmitResultV1:
    """Readmit an origin that does not lower by its own exact bytes, rebased at the head.

    ``authorize`` and ``expected_candidate`` bind a commit to the head and
    candidate an earlier preview of the same readmission checked.
    """

    coordinate = AcceptedCoordinate.from_internal(instance.accepted_coordinate())
    link = ProposalReadmissionLink(source_proposal_id=proposal_id, coordinate=coordinate)
    operation_digest = link.operation_digest
    # Only the source's author may readmit, and the readmit service admits under
    # exactly this ref, so the link's admissions are found at it (the record's
    # `readmits` still decides): never by reading every admission retained.
    matching = tuple(
        admission
        for admission in instance.proposal_evidence().admissions_at_target(
            _readmission_target_ref(actor_id, operation_digest)
        )
        if admission.readmits == link
    )
    if len(matching) > 1:
        raise ProposalIntegrityError("readmission operation digest names multiple admissions")
    if matching:
        result = _proposal_result(instance, matching[0].proposal_id)
    else:
        generation = instance.accepted_history()[-1]
        if generation.record is None:  # pragma: no cover - stale source requires a successor
            raise ProposalIntegrityError("readmission requires an accepted candidate timestamp")
        # The readmission is judged no earlier than its source was: a head
        # generation authored before the source (a sibling proposal that landed
        # first) has an earlier timestamp, and judged then, every Capture the
        # source's own write observed would lie in the future and back nothing
        # (each value would review as uncovered, then land supported). Both
        # times are fixed by the link, so the readmission stays idempotent.
        timestamp = max(generation.record.candidate.timestamp, source.admission.admitted_at)
        actor = AuthenticatedActor(actor_id=actor_id)
        request = ProposalAdmissionRequest(
            target_ref=_readmission_target_ref(actor_id, operation_digest),
            # A successful admission retains its evaluated (possibly rebased)
            # tree, which carries the records of its evaluated base. Replaying
            # that tree against the original proposed base would treat those
            # daemon-written records as authored edits on the next readmission.
            # Refused admissions instead retain the original submitted tree.
            proposed_base_oid=(
                source.evaluation.evaluated_base_oid
                if source.evaluation.evaluated_tree_oid is not None
                else source.admission.proposed_base_oid
            ),
            source_compilation_digest=operation_digest,
            claim_type_expansions=source.admission.claim_type_expansions,
            # The same change set, so the same reason: history and review read it here.
            rationale=source.admission.rationale,
        )
        # Read as a delta over its accepted base: the bytes this proposal
        # changed, over a tree the instance already holds, never the whole
        # tree's blobs (the work follows the change, not the instance).
        candidate_tree = instance.proposal_tree(
            source.admission.candidate_tree_oid,
            base_oid=request.proposed_base_oid,
            proposal_id=proposal_id,
        )
        if mode.previewing:
            preview = instance.proposal_service().preview(
                actor=actor,
                request=request,
                candidate_tree=candidate_tree,
                timestamp=timestamp,
                readmits=link,
            )
            return PlaybillProposalReadmitResultV1(
                source_proposal_id=proposal_id,
                operation_digest=operation_digest,
                proposal=ProposalInspection(
                    status="would_propose" if preview.candidate is not None else "would_block",
                    proposal=preview,
                    accepted_coordinate=coordinate,
                ),
            )
        with refusing_moved_head(instance, mode):
            result = instance.proposal_service().submit(
                actor=actor,
                request=request,
                candidate_tree=candidate_tree,
                timestamp=timestamp,
                readmits=link,
                originating_line=source.admission.originating_line,
                confirm_head=mode.confirm_head,
                authorize=authorize,
                expected_candidate=expected_candidate,
            )
    return PlaybillProposalReadmitResultV1(
        source_proposal_id=proposal_id,
        operation_digest=operation_digest,
        proposal=ProposalInspection(
            proposal=result,
            workspace_advertisement=result.workspace_advertisement,
            accepted_coordinate=coordinate,
        ),
    )


LANDED_REASON = (
    "Landed at the head as {successor}: nothing it touches or is judged under changed "
    "since its base, so the same change set was readmitted there."
)


def land_exact_bytes(
    instance: PlaybillInstance,
    source: ProposalResult,
    *,
    mode: ChangeMode | None = None,
    check_first: bool = False,
    triggered_by: str | None = None,
) -> ProposalResult | ProposalPreview:
    """Land a moved proposal whose origin does not lower at the head, by its own bytes.

    Only for a proposal nothing it touches changed since its base
    (``staleness.overlap_check``), when an approval or an activation meets it:
    the same change set is readmitted at the head under its author (the
    admission's ``readmits`` link names the source, proposed at its base, and
    the head it lands at), and the source closes as superseded by it, under
    ``triggered_by``: the principal whose approval, activation or readmit landed
    it (its author when none is named). The author is not asked. Serialized
    with withdrawal and rejection of the source.
    A readmission the head refuses is returned as it is, and closes nothing.

    ``check_first`` (an approval's or activation's landing) evaluates the
    readmission first and publishes nothing when the head refuses it: the
    refused preview is returned instead. The commit is then bound to the head
    and candidate that preview checked.
    """

    from cruxible_core.service.proposals.recompile import recompiled_successor

    source_id = source.admission.proposal_id
    with instance.refusal_index().closing(source_id):
        carried = recompiled_successor(instance, source)
        if carried.admission.proposal_id != source_id:
            return carried
        instance.proposal_evidence().refuse_closed(source_id)
        if exact_bytes_cannot_rebase(source):
            raise requires_resubmission(source, instance)
        binding: dict[str, Any] = {}
        if check_first:
            with preview_guards(True):
                checked = _readmit_exact_bytes(
                    instance,
                    ChangeMode(instance, previewing=True),
                    source,
                    proposal_id=source_id,
                    actor_id=source.admission.actor_id,
                )
            assert checked.proposal is not None
            preview = checked.proposal.proposal
            if preview.candidate is None:
                return preview  # refused at the head: nothing was published
            checked_at = preview.evaluation.evaluated_base_oid
            assert checked_at is not None

            def at_checked_head(
                current: AcceptedProjectionCoordinate, _tree: Mapping[str, bytes]
            ) -> None:
                if current.git_oid != checked_at:
                    raise ProposalHeadMovedError(
                        "accepted main moved after the landing was checked"
                    )

            binding = {
                "authorize": at_checked_head,
                "expected_candidate": (checked_at, preview.candidate.candidate_digest),
            }
        try:
            readmitted = _readmit_exact_bytes(
                instance,
                ChangeMode(instance, previewing=False) if mode is None else mode,
                source,
                proposal_id=source_id,
                actor_id=source.admission.actor_id,
                **binding,
            )
        except ProposalHeadMovedError as exc:
            # An internal landing (no caller's readmit to repair): the source
            # stays stale, as a recompilation that lost the same race refuses.
            raise ProposalStale(source_id, reason="head_moved") from exc
        assert readmitted.proposal is not None
        successor = readmitted.proposal.proposal
        assert isinstance(successor, ProposalResult)
        if successor.candidate is None:
            # Refused at the head (a boundary the keys do not name, such as a
            # Subject id an alias now holds): the source stays as it is.
            return successor
        from datetime import datetime, timezone

        from cruxible_client.contracts.temporal import format_datetime

        _carry_authoring_intent(instance, source, successor)
        _close_once(
            instance,
            ChangeMode(instance, previewing=False),
            ProposalWithdrawalRecord.superseded(
                proposal_id=source_id,
                actor_id=triggered_by or source.admission.actor_id,
                reason=LANDED_REASON.format(successor=successor.admission.proposal_id),
                withdrawn_at=str(format_datetime(datetime.now(timezone.utc))),
                superseded_by=successor.admission.proposal_id,
            ),
        )
        return successor


def _carry_authoring_intent(
    instance: PlaybillInstance, source: ProposalResult, successor: ProposalResult
) -> None:
    """Point the authoring intent a landed proposal came from at the landed candidate.

    As a recompilation does: the intent then reads its candidate's status, and
    finishes when that candidate is accepted. A proposal no authoring intent
    submitted has nothing to carry.
    """

    from cruxible_core.authoring.coordinator import AuthoringIntentCoordinator
    from cruxible_core.authoring.preflight import authoring_intent_id_for_proposal_ref
    from cruxible_core.service.proposals.recompile import lowering_origin

    try:
        origin = lowering_origin(instance, source)
    except ProposalStale:
        return
    if origin is None or origin.admission.procedure_operation is not None:
        return
    intent_id = authoring_intent_id_for_proposal_ref(
        origin.admission.target_ref, actor_id=origin.admission.actor_id
    )
    link = successor.admission.readmits
    if intent_id is None or link is None or successor.candidate is None:
        return
    coordinator = AuthoringIntentCoordinator.for_instance(instance)
    status = coordinator._candidate_status(
        proposal_id=successor.admission.proposal_id,
        candidate_digest=successor.candidate.candidate_digest,
    )
    coordinator.store.transition(
        intent_id,
        actor_id=origin.admission.actor_id,
        operation_key=link.operation_digest,
        recover_creates=False,
        transform=lambda intent: intent.model_copy(update={"candidate_status": status}),
    )


def readmit_refused(
    instance: PlaybillInstance,
    source: ProposalResult,
    refusal: ProposalStale,
    *,
    approver: bool = False,
) -> ProposalReadmitRefused:
    """A refused recompilation, with the real exit named by where the change came from.

    Readmitting again would refuse the same way, so the repair is never
    readmit: a Line's next run, the Procedure run again, the write made again,
    or (always) withdraw. ``approver``: the caller is reviewing another actor's
    proposal, whose exit is to reject it with a reason. One run's records are
    read to name the origin, on this refusal path only.
    """
    from cruxible_core.service.proposals.procedure_recompile import recompile_origin
    from cruxible_core.service.proposals.recompile import lowering_origin

    if isinstance(refusal, ProposalReadmitRefused):
        return refusal
    try:
        origin = lowering_origin(instance, source)
    except ProposalStale:
        origin = None
    kind, name = ("procedure", None) if origin is None else recompile_origin(instance, origin)
    return ProposalReadmitRefused(
        source.admission.proposal_id,
        reason=refusal.reason or "lowering_refused",
        detail=refusal.detail,
        origin=kind,
        origin_name=name,
        approver=approver,
    )


def service_withdraw_playbill_proposal(
    instance: PlaybillInstance,
    *,
    proposal_id: str,
    actor_id: str,
    reason: str,
    reason_code: str | None = None,
    withdrawn_at: str,
    dry_run: bool | None = None,
    at: str | None = None,
) -> PlaybillProposalWithdrawResultV1:
    """Record one actor's terminal statement that a proposal will not be settled.

    ``dry_run`` runs every check and records nothing (``would_withdraw``, R12).

    A proposal whose activation a hard limit refuses -- the ledger's change-set
    record ceiling is the case this exists for -- is admitted, evaluated and
    permanently unactivatable, and nothing removed it from the open inventory.
    Withdrawal is the missing terminal transition: it touches no accepted state
    and retains the outcome record while releasing candidate refs. It moves the proposal out
    of `proposal list --status open` where an actor reads their work, and every
    settlement door refuses a proposal that carries one.

    Only an OPEN proposal is withdrawable. A settled one already has its terminal
    reason -- accepted or refused -- and overwriting that with a statement of
    intent would lose the outcome. A proposal awaiting readmit (its base moved)
    has no ending yet, so it may be withdrawn instead of readmitted.

    WHO may withdraw: only the proposal's own actor, matched on
    `admission.actor_id`. Withdrawal is a statement of intent, which only its
    author has; it is deliberately not a tier check. Anyone else is refused
    ``cruxible.proposal.withdraw_not_author`` with the reviewer's repair,
    rejecting it with a reason. (A later run of a Line supersedes its Line's
    open proposal through its own path, not this verb.)
    """

    with change_scope(
        instance,
        dry_run=dry_run,
        at=at,
        kind="direct",
        operation="cruxible.proposal.withdraw",
        describe=f"withdrawing proposal {proposal_id}",
    ) as mode:
        return _withdraw(
            instance,
            mode,
            proposal_id=proposal_id,
            actor_id=actor_id,
            reason=reason,
            reason_code=reason_code,
            withdrawn_at=withdrawn_at,
        )


def _withdraw(
    instance: PlaybillInstance,
    mode: ChangeMode,
    *,
    proposal_id: str,
    actor_id: str,
    reason: str,
    reason_code: str | None = None,
    withdrawn_at: str,
) -> PlaybillProposalWithdrawResultV1:
    admission = instance.proposal_evidence().read_admission(proposal_id)
    if admission.actor_id != actor_id:
        raise ProposalWithdrawNotAuthor(proposal_id, author=admission.actor_id)
    record, already, coordinate = _close(
        instance,
        mode,
        ProposalWithdrawalRecord(
            proposal_id=admission.proposal_id,
            actor_id=actor_id,
            reason=reason,
            reason_code=reason_code,
            withdrawn_at=withdrawn_at,
        ),
    )
    return PlaybillProposalWithdrawResultV1(
        status="would_withdraw" if mode.previewing and not already else "withdrawn",
        proposal_id=record.proposal_id,
        actor_id=record.actor_id,
        reason=record.reason,
        reason_code=record.reason_code,
        withdrawn_at=record.withdrawn_at,
        already_withdrawn=already,
        coordinate=coordinate,
    )


def service_reject_playbill_proposal(
    instance: PlaybillInstance,
    *,
    proposal_id: str,
    actor_id: str,
    reason: str,
    reason_code: str | None = None,
    rejected_at: str,
    dry_run: bool | None = None,
    at: str | None = None,
) -> PlaybillProposalRejectResultV1:
    """Record a reviewer's terminal statement that a proposal will not be accepted.

    ``dry_run`` runs every check and records nothing (``would_reject``, R12).

    Rejection is withdrawal's reviewer-side twin: the same durable, immutable
    closing record (``kind: rejected``) with a required reason, the same move
    out of the open inventory, and the same refusal at every settlement door.
    The proposal's own actor withdraws rather than rejects. Only an open or
    stale proposal may be rejected. The record keys each Claim the candidate
    proposed, so a later proposal of the same statement on the same evidence
    shows this rejection as a neutral prior refusal receipt; nothing refuses it.
    """

    with change_scope(
        instance,
        dry_run=dry_run,
        at=at,
        kind="direct",
        operation="cruxible.proposal.reject",
        describe=f"rejecting proposal {proposal_id}",
    ) as mode:
        admission = instance.proposal_evidence().read_admission(proposal_id)
        if admission.actor_id == actor_id:
            raise ProposalAdmissionError(
                "a proposal's own actor withdraws it rather than rejecting it: "
                f'run cruxible proposal withdraw {proposal_id} --reason "<reason>"'
            )
        record, already, coordinate = _close(
            instance,
            mode,
            ProposalWithdrawalRecord(
                proposal_id=admission.proposal_id,
                actor_id=actor_id,
                reason=reason,
                reason_code=reason_code,
                withdrawn_at=rejected_at,
                kind="rejected",
            ),
        )
        return PlaybillProposalRejectResultV1(
            status="would_reject" if mode.previewing and not already else "rejected",
            proposal_id=record.proposal_id,
            actor_id=record.actor_id,
            reason=record.reason,
            reason_code=record.reason_code,
            rejected_at=record.withdrawn_at,
            already_rejected=already,
            coordinate=coordinate,
        )


def _close(
    instance: PlaybillInstance,
    mode: ChangeMode,
    record: ProposalWithdrawalRecord,
) -> tuple[ProposalWithdrawalRecord, bool, AcceptedCoordinate | None]:
    """Write one closing record; return it, whether it already existed, and the head.

    A proposal closes once. The same kind of close again returns the existing
    record; the other kind refuses, since a withdrawn proposal cannot also be
    rejected (or the reverse). Closes of one proposal are serialized from the
    open check through the refusal-index rows, so the rows reflect the close
    that won.
    """

    with instance.refusal_index().closing(record.proposal_id):
        return _close_once(instance, mode, record)


def _close_once(
    instance: PlaybillInstance,
    mode: ChangeMode,
    record: ProposalWithdrawalRecord,
) -> tuple[ProposalWithdrawalRecord, bool, AcceptedCoordinate | None]:
    existing = instance.proposal_evidence().read_withdrawal(record.proposal_id)
    if existing is not None:
        if existing.kind != record.kind:
            raise ProposalAdmissionError(
                f"proposal {record.proposal_id} is already {existing.kind}; "
                "a closed proposal closes once"
            )
        return existing, True, None
    entry = next(
        (
            item
            for item in _proposal_entries(
                instance,
                AcceptedCoordinate.from_internal(instance.accepted_coordinate()),
                record.proposal_id,
            )
            if item.proposal_id == record.proposal_id
        ),
        None,
    )
    if entry is None:  # pragma: no cover - a read admission always lists
        raise ProposalNotFoundError(record.proposal_id)
    verb = record.kind
    if entry.terminal_reason == "accepted":
        # Typed as approve and activate refuse it: settled, nothing to close.
        from cruxible_core.service.authoring.documents import refuse_accepted

        refuse_accepted(
            instance,
            record.proposal_id,
            entry.candidate_digest,
            acts={"withdrawn": "withdraw", "rejected": "reject", "superseded": "supersede"}[
                record.kind
            ],
        )
    if entry.status not in _UNSETTLED_STATUSES:
        raise ProposalAdmissionError(
            f"only an open or stale proposal may be {verb}; this one is {entry.terminal_reason}"
        )
    head = mode.head
    assert head is not None
    coordinate = AcceptedCoordinate.from_internal(head)
    if mode.previewing:
        return record, False, coordinate
    if record.kind == "rejected":
        # Record the Claims the rejected candidate proposed (statement and cited
        # Captures) while it is still readable, so a later proposal of the same
        # statement on the same evidence resurfaces this rejection.
        from cruxible_core.proposals.refusal_index import candidate_refused_claims

        record = ProposalWithdrawalRecord.model_validate(
            {
                **record.model_dump(mode="json"),
                "refused_claims": [
                    item.model_dump(mode="json")
                    for item in candidate_refused_claims(instance, record.proposal_id) or ()
                ],
            }
        )
    if record.reason_code is not None:
        instance.refusal_index().stage_reason_count(instance, record.proposal_id)
    try:
        if record.kind == "rejected":
            # The index row precedes the record (a crash between them leaves a
            # row a read ignores until a record says rejected) ...
            instance.refusal_index().record_rejection(instance, record)
        # Collect any CAS provider code digests referenced by this proposal before closing so
        # rejected/withdrawn proposals sweep unreferenced code blobs without scanning the CAS.
        closed_cas_digests: frozenset[str] = frozenset()
        if record.kind in {"rejected", "withdrawn"}:
            try:
                pre_eval = instance.proposal_evidence().read_evaluation(record.proposal_id)
                if (
                    pre_eval.candidate_digest is not None
                    and pre_eval.evaluated_tree_oid is not None
                ):
                    pre_candidate = instance.proposal_evidence().read_candidate(
                        pre_eval.candidate_digest
                    )
                    provider_paths = tuple(
                        m.path
                        for m in pre_candidate.members
                        if m.path.startswith("providers/") and m.path.endswith(".json")
                    )
                    if provider_paths:
                        from cruxible_core.providers.cas_code import (
                            candidate_provider_cas_digests,
                        )

                        blobs = instance.proposal_blobs(
                            pre_eval.evaluated_tree_oid,
                            provider_paths,
                            proposal_id=record.proposal_id,
                        )
                        closed_cas_digests = candidate_provider_cas_digests(
                            blobs, paths=provider_paths
                        )
            except Exception:
                closed_cas_digests = frozenset()
        # A pinned close confirms the live accepted head and records while
        # holding it still (R12).
        with mode.committing():
            instance.proposal_evidence().write_withdrawal(record)
            evaluation = instance.proposal_evidence().read_evaluation(record.proposal_id)
            if evaluation.candidate_digest is not None:
                instance.prune_proposal_review(evaluation.candidate_digest)
                closed_digest: str | None = evaluation.candidate_digest
            else:
                closed_digest = None
    finally:
        if record.kind == "rejected" or record.reason_code is not None:
            # ... and once the close resolves, the rows are those of the record
            # that won: this one, a competing one, or none.
            instance.refusal_index().settle_close(instance, record.proposal_id)
    if closed_digest is not None:
        instance.retire_closed_candidate(
            proposal_id=record.proposal_id,
            candidate_digest=closed_digest,
            outcome=(
                "rejected"
                if record.kind == "rejected"
                else "superseded"
                if record.is_superseded
                else "withdrawn"
            ),
        )
    if closed_cas_digests and record.kind in {"rejected", "withdrawn"}:
        from cruxible_core.providers.cas_code import sweep_unreferenced_proposal_code_blobs

        sweep_unreferenced_proposal_code_blobs(instance, candidate_digests=closed_cas_digests)
    _end_closed_intent(instance, record.proposal_id)
    from cruxible_core.service.procedures.line_dispatch import reconcile_proposal_obligations

    reconcile_proposal_obligations(
        instance,
        record.proposal_id,
        known_state="reviewed",
        known_note=record.reason or record.kind,
    )
    # Release local closed-candidate roots even without a configured mirror.
    instance.advertise_workspace()
    instance.request_ledger_mirror()
    return record, False, coordinate


def _end_closed_intent(instance: PlaybillInstance, proposal_id: str) -> None:
    """End the authoring intent a closed proposal came from, so re-authoring is new.

    The intent is read off the admission's proposal ref (one keyed read). A
    proposal no authoring intent submitted (a Procedure's, a Line's) has none.
    A crash before this leaves the intent pending; the next create of the same
    content ends it then (``AuthoringIntentCoordinator.create``).
    """

    from cruxible_core.authoring.coordinator import AuthoringIntentCoordinator
    from cruxible_core.authoring.preflight import authoring_intent_id_for_proposal_ref

    admission = instance.proposal_evidence().read_admission(proposal_id)
    intent_id = authoring_intent_id_for_proposal_ref(
        admission.target_ref, actor_id=admission.actor_id
    )
    if intent_id is None:
        return
    AuthoringIntentCoordinator.for_instance(instance).end_closed(
        intent_id, actor_id=admission.actor_id, proposal_id=proposal_id
    )


def proposal_still_open(instance: PlaybillInstance, proposal_id: str) -> bool:
    """Whether a proposal is open or awaiting readmit: not yet accepted, refused, or closed.

    One keyed inventory row; a stale proposal (its base moved) is still open
    work, which only a close or a readmission ends.
    """

    entry = next(
        (
            item
            for item in _proposal_entries(
                instance,
                AcceptedCoordinate.from_internal(instance.accepted_coordinate()),
                proposal_id,
                require_evidence=False,
            )
            if item.proposal_id == proposal_id
        ),
        None,
    )
    return entry is not None and entry.status in _UNSETTLED_STATUSES


def service_supersede_line_proposal(
    instance: PlaybillInstance,
    *,
    proposal_id: str,
    successor_id: str,
    actor_id: str,
    withdrawn_at: str,
) -> bool:
    """Withdraw a Line's open proposal as superseded by the one its later run submitted.

    The Line's own run identity (``actor_id``) closes it, whichever actor's run
    submitted it: the Line owns its open proposal. Returns whether the proposal
    now stands withdrawn as superseded by ``successor_id`` -- by this call or an
    earlier, identical one (recovery redelivers). A proposal that settled first
    (accepted, refused, withdrawn or rejected otherwise) is left as it is, and
    nothing is withdrawn.
    """

    with change_scope(
        instance,
        dry_run=None,
        at=None,
        kind="direct",
        operation="cruxible.proposal.withdraw",
        describe=f"superseding proposal {proposal_id}",
    ) as mode:
        with instance.refusal_index().closing(proposal_id):
            existing = instance.proposal_evidence().read_withdrawal(proposal_id)
            if existing is not None:
                return existing.superseded_by == successor_id
            if not proposal_still_open(instance, proposal_id):
                return False
            _close_once(
                instance,
                mode,
                ProposalWithdrawalRecord(
                    proposal_id=proposal_id,
                    actor_id=actor_id,
                    reason=(
                        f"Superseded by {successor_id}: a later run of its Line proposed "
                        "a different change."
                    ),
                    withdrawn_at=withdrawn_at,
                    superseded_by=successor_id,
                ),
            )
            return True


def service_playbill_whoami(
    instance: PlaybillInstance,
    *,
    actor_id: str | None,
    credential_label: str | None,
    actor_id_source: WhoAmIActorIdSource,
    authenticated: bool,
    permission_mode: PermissionMode,
    credential_id: str | None = None,
) -> PlaybillWhoAmIV1:
    """Explain the transport-derived actor and its accepted principal status."""

    generation = instance.accepted_history()[-1]
    principals = generation.principals.principals
    active = tuple(
        sorted(
            (item.principal_id for item in principals if item.status == "active"),
            key=lambda item: item.encode("utf-8"),
        )
    )
    registration: PrincipalRegistrationStatus | None = (
        None if actor_id is None else principal_standing(instance, actor_id)
    )
    refusal = authoring_refusal(
        instance,
        actor_id=actor_id,
        configured=actor_id_source != "local_operator",
        credential_id=credential_id,
        credential_label=credential_label,
        permission_mode=permission_mode,
    )
    return PlaybillWhoAmIV1(
        actor_id=actor_id,
        credential_label=credential_label,
        actor_id_source=actor_id_source,
        authenticated=authenticated,
        can_author=refusal is None,
        authoring_refusal=refusal,
        credential_permission_mode=cast(CredentialPermissionMode, permission_mode.name.lower()),
        principal_registration_status=registration,
        active_principal_ids=active,
        coordinate=AcceptedCoordinate.from_internal(instance.accepted_coordinate()),
    )


__all__ = [
    "PlaybillProposalListEntryV1",
    "PlaybillProposalListV1",
    "PlaybillProposalReadmitResultV1",
    "PlaybillProposalRejectResultV1",
    "PlaybillProposalWithdrawResultV1",
    "PlaybillWhoAmIV1",
    "CallerProposalWork",
    "CredentialPermissionMode",
    "PrincipalRegistrationStatus",
    "ProposalAwaitingApproval",
    "ProposalInventoryStatus",
    "ProposalReadmission",
    "ProposalTerminalReason",
    "StaleProposal",
    "WhoAmIActorIdSource",
    "caller_proposal_work",
    "proposal_readmission",
    "proposal_still_open",
    "proposals_awaiting_activation",
    "proposals_awaiting_approval",
    "readmission_operation_digest",
    "service_list_playbill_proposals",
    "service_playbill_proposal_status",
    "service_readmit_playbill_proposal",
    "service_reject_playbill_proposal",
    "service_supersede_line_proposal",
    "service_withdraw_playbill_proposal",
    "service_playbill_whoami",
    "land_exact_bytes",
    "stale_unreadmitted_proposals",
]
