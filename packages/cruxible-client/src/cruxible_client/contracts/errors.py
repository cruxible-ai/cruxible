"""Typed refusals for the opt-in Cruxible substrate."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import TYPE_CHECKING, Any, Literal, Self, TypeVar

from cruxible_client._error_base import CoreError, printable

if TYPE_CHECKING:
    from cruxible_client.contracts.repairs import RepairOperation


class CruxibleError(CoreError):
    """Base class for Cruxible protocol and storage refusals."""


class CanonicalEncodingError(CruxibleError):
    """A value has no representation in the frozen canonical encoding."""


class MerkleIntegrityError(CruxibleError):
    """A merkle manifest does not reproduce its claimed root or node digests."""


class FormatError(CruxibleError):
    """A descriptor or stored artifact declares an unsupported format."""


_FormatErrorT = TypeVar("_FormatErrorT", bound=FormatError)


def path_addressable_message(
    *,
    code: str,
    kind: str,
    value: object,
    pattern: str,
    detail: str | None = None,
) -> tuple[str, str]:
    """Return ``(message, repair_line)`` for a non-path-addressable artifact identity."""
    rendered_value = printable(str(value))
    if detail is not None:
        repair_line = f"Use a valid path-addressable {kind} identity ({detail}; pattern {pattern})."
        message = (
            f"{code}: {kind} identity {rendered_value!r} is not path-addressable "
            f"({detail}; must match {pattern}). Repair: {repair_line}"
        )
    else:
        repair_line = (
            f"Use a path-addressable {kind} identity matching {pattern} (got {rendered_value!r})."
        )
        message = (
            f"{code}: {kind} identity {rendered_value!r} is not path-addressable; "
            f"must match {pattern}. Repair: {repair_line}"
        )
    return message, repair_line


def path_addressable_refusal(
    exc_cls: type[_FormatErrorT],
    *,
    code: str,
    kind: str,
    value: object,
    pattern: str,
    detail: str | None = None,
) -> _FormatErrorT:
    """Build a typed ``FormatError`` subclass refusal for a non-path-addressable identity."""
    from cruxible_client.contracts.repairs import HandEditInstruction, HandEditRepair

    message, repair_line = path_addressable_message(
        code=code,
        kind=kind,
        value=value,
        pattern=pattern,
        detail=detail,
    )
    exc = exc_cls(message)
    setattr(exc, "error_code", code)
    setattr(exc, "repair_line", repair_line)
    setattr(
        exc,
        "repair",
        HandEditRepair(
            hand_edit=HandEditInstruction(
                target=kind,
                required_change=repair_line,
            )
        ),
    )
    context: dict[str, Any] = {
        "kind": kind,
        "value": printable(str(value)),
        "pattern": pattern,
    }
    if detail is not None:
        context["detail"] = detail
    setattr(exc, "context", context)
    return exc


def path_addressable_value_error(
    *,
    code: str,
    kind: str,
    value: object,
    pattern: str,
    detail: str | None = None,
) -> ValueError:
    """Build a ``ValueError`` for Pydantic validators with typed code and grammar hint."""
    message, _repair_line = path_addressable_message(
        code=code,
        kind=kind,
        value=value,
        pattern=pattern,
        detail=detail,
    )
    return ValueError(message)


class SinceRequestInvalid(FormatError):
    """A ``cruxible since`` request failed its frozen model boundary."""

    error_code = "cruxible.since.request_invalid"

    def __init__(
        self,
        *,
        field_path: str,
        detail: str = "invalid value",
        message: str | None = None,
    ) -> None:
        self.field_path = field_path
        self.detail = detail
        super().__init__(
            message or f"{self.error_code}: request field {field_path} is invalid: {detail}"
        )

    @classmethod
    def from_validation_errors(
        cls,
        errors: Iterable[Mapping[str, Any]],
    ) -> Self:
        """Build one stable refusal from Pydantic's ordered error details."""

        first = next(iter(errors), {})
        location = first.get("loc", ())
        parts = list(location) if isinstance(location, list | tuple) else []
        if parts and parts[0] == "body":
            parts.pop(0)
        field_path = "$"
        for part in parts:
            if isinstance(part, int):
                field_path += f"[{part}]"
            else:
                field_path += f".{part}"
        return cls(
            field_path=field_path,
            detail=str(first.get("msg", "invalid value")),
        )


class ClaimAttestationRequestInvalid(FormatError):
    """A Claim-attestation append failed its exact request model boundary."""

    error_code = "cruxible.claim_attestation.request_invalid"

    def __init__(self, *, field_path: str, detail: str = "invalid value") -> None:
        self.field_path = field_path
        self.detail = detail
        super().__init__(f"{self.error_code}: request field {field_path} is invalid: {detail}")

    @classmethod
    def from_validation_errors(
        cls,
        errors: Iterable[Mapping[str, Any]],
    ) -> Self:
        first = next(iter(errors), {})
        location = first.get("loc", ())
        parts = list(location) if isinstance(location, list | tuple) else []
        if parts and parts[0] == "body":
            parts.pop(0)
        field_path = "$"
        for part in parts:
            field_path += f"[{part}]" if isinstance(part, int) else f".{part}"
        return cls(
            field_path=field_path,
            detail=str(first.get("msg", "invalid value")),
        )


class InstanceIncompatiblePrereleaseContent(FormatError):
    """An accepted prerelease artifact was intentionally removed before release."""

    error_code = "cruxible.instance.incompatible_prerelease_content"

    def __init__(self, *, artifact_class: str) -> None:
        self.artifact_class = artifact_class
        super().__init__(
            f"{self.error_code}: accepted artifact class {artifact_class!r} is no longer "
            "supported; create a fresh prerelease instance"
        )


class ReseedRequired(FormatError):
    """This release cannot serve an instance's state: archive it and start fresh."""

    error_code = "cruxible.instance.reseed_required"

    def __init__(self, *, found: str | None = None, compiler_digest: str | None = None) -> None:
        #: The retired-layout file or directory that was found, when a layout
        #: (rather than a compiler) is what requires the reseed.
        self.found = found
        #: The accepted compiler this release does not install, when that is
        #: what requires the reseed.
        self.compiler_digest = compiler_digest
        if found is not None:
            message = (
                f"{self.error_code}: found {found}, a file of a retired layout; archive it "
                "(or, if nothing there is yours, remove it) and initialize a fresh instance"
            )
        elif compiler_digest is not None:
            message = (
                f"{self.error_code}: this instance's accepted compiler {compiler_digest} is "
                "not the one this release installs; archive the instance and re-import its "
                "content into a fresh instance"
            )
        else:
            message = (
                f"{self.error_code}: this instance's host state cannot be served; archive it "
                "and initialize a fresh instance"
            )
        super().__init__(message)


class InstanceDecommissioned(FormatError):
    """A decommissioned instance is readable forever but never writable again."""

    error_code = "cruxible.instance.decommissioned"

    def __init__(self, *, instance_id: str, reason: str, decommissioned_at: str) -> None:
        self.instance_id = instance_id
        self.reason = reason
        self.decommissioned_at = decommissioned_at
        self.repair_commands = (
            "cruxible host create --workspace <root>  # start a fresh instance",
        )
        super().__init__(
            f"{self.error_code}: instance {instance_id!r} was decommissioned at "
            f"{decommissioned_at} ({printable(reason)}); its accepted state stays readable "
            "and nothing "
            "was deleted, but it accepts no further governed writes. Repair: allocate a new "
            "instance with `cruxible host create`, or archive this directory yourself"
        )


class SemanticDeltaLimitError(FormatError):
    """A semantic delta exceeds its deterministic served-response budget."""

    error_code = "cruxible.semantic_delta.limit_exceeded"


class PyrightUnavailable(CruxibleError):
    """`cruxible python --check` found no pyright to type-check with."""

    error_code = "cruxible.python.pyright_unavailable"

    def __init__(self) -> None:
        self.repair_commands = ("uv tool install pyright",)
        super().__init__(f"{self.error_code}: no pyright on PATH or beside this interpreter")


class BootstrapError(CruxibleError):
    """Genesis does not reproduce from the supplied out-of-band trust root."""


class ObjectFormatConflict(BootstrapError):
    """An explicit ledger object format contradicts the attached workspace's.

    Its own code, not the advertisement vocabulary's ``object_format_mismatch``:
    that identifier already names a ``WorkspaceAdvertisementFailureCode`` member
    for a refresh that failed AFTER an instance existed, and an init that
    refuses never reaches advertisement at all.
    """

    error_code = "cruxible.init.object_format_conflict"

    def __init__(self, message: str, *, workspace_format: str | None = None) -> None:
        self.workspace_format = workspace_format
        self.repair_commands = ("cruxible init  # omit --object-format to inherit the workspace",)
        super().__init__(message)


class GitError(CruxibleError):
    """System Git refused or failed a ledger operation."""


class SigningKeyError(CruxibleError):
    """Key generation, custody, or public/private correspondence failed."""


class CasError(CruxibleError):
    """Content-addressed body storage is missing, corrupt, or unauthorized."""


class JournalError(CruxibleError):
    """An operational journal record, head, range, or writer fence is invalid."""


class JournalConflictError(JournalError):
    """Another writer holds the partition, or the expected head has moved.

    A conflict is a concurrency fact: the same append succeeds once the caller
    reads the current head and re-fences. Carrying it as its own class is what
    lets a served refusal classify by type instead of by grepping English out of
    a message.
    """


class JournalIntegrityError(JournalError):
    """Stored journal bytes, their chain, or a partition identity is corrupt.

    An integrity failure is never retryable and never a concurrency fact; it
    names damaged or substituted storage.
    """


class ExecutionError(CruxibleError):
    """A Procedure run cannot be admitted, executed, or finalized safely."""


class DocumentFormatError(CruxibleError):
    """A governed Document shell is unsupported or malformed."""


class DocumentNotFoundError(CruxibleError):
    """A requested accepted Document identity is absent at the coordinate."""


class SubjectFormatError(CruxibleError):
    """A governed Subject shell is unsupported, malformed, or mislocated."""


class SubjectNotFoundError(CruxibleError):
    """A requested accepted Subject identity is absent at the coordinate."""


class ClaimNotFoundError(CruxibleError):
    """A requested accepted Claim identity is absent at the coordinate."""


class ProposalAdmissionError(CruxibleError):
    """An unauthenticated, mis-scoped, oversized, or malformed proposal was refused."""


class ProposalWithdrawnError(ProposalAdmissionError):
    """A settlement door was asked to settle a proposal its actor withdrew.

    Withdrawal is a durable statement that an open proposal will never be
    settled, so every door that would settle one -- approval, activation,
    readmission -- refuses here rather than leaving the statement advisory. The
    refusal names the record that makes it, because the only thing to say to an
    author who meant to activate is who withdrew it, when, and why.
    """

    error_code = "cruxible.proposal_withdrawn"

    def __init__(
        self,
        proposal_id: str,
        *,
        actor_id: str,
        reason: str,
        withdrawn_at: str,
        superseded_by: str | None = None,
    ) -> None:
        self.proposal_id = proposal_id
        self.actor_id = actor_id
        self.reason = reason
        self.withdrawn_at = withdrawn_at
        self.superseded_by = superseded_by
        if superseded_by is not None:
            # Superseded, not abandoned: the same work goes on under the successor
            # (a landing at the head, or a later run of the same Line).
            from cruxible_client.contracts.repairs import RepairOperation

            self.repair = RepairOperation(
                operation="cruxible.proposal.activate", arguments={"proposal_id": superseded_by}
            )
            super().__init__(
                f"{self.error_code}: proposal {proposal_id} was superseded by {superseded_by} "
                f"at {withdrawn_at} ({reason}); act on {superseded_by} instead: activate it "
                "once its approvals are in, approve it while they are not."
            )
            return
        super().__init__(
            f"{self.error_code}: proposal {proposal_id} was withdrawn by {actor_id!r} at "
            f"{withdrawn_at} ({reason}); a withdrawal is terminal, so author the change "
            "again as a new proposal."
        )


class ProposalRejectedError(ProposalAdmissionError):
    """A settlement door was asked to settle a proposal a reviewer rejected.

    Rejection is the reviewer's terminal statement, recorded with its reason,
    and every door that would settle the proposal refuses it exactly as a
    withdrawal does.
    """

    error_code = "cruxible.proposal_rejected"

    def __init__(
        self,
        proposal_id: str,
        *,
        actor_id: str,
        reason: str,
        rejected_at: str,
    ) -> None:
        self.proposal_id = proposal_id
        self.actor_id = actor_id
        self.reason = reason
        self.rejected_at = rejected_at
        super().__init__(
            f"{self.error_code}: proposal {proposal_id} was rejected by {actor_id!r} at "
            f"{rejected_at} ({reason}); a rejection is terminal, so author the change "
            "again as a new proposal."
        )


class ProposalNotFoundError(CruxibleError):
    """A proposal selector did not resolve to immutable admission evidence."""

    error_code = "cruxible.proposal_not_found"

    def __init__(self, selector: str, *, message: str | None = None) -> None:
        self.selector = selector
        self.accepted_forms = (
            "full proposal digest",
            "unique digest prefix (sha256: plus at least 8 hex characters)",
            "target ref",
        )
        self.repair_commands = ("cruxible proposal list",)
        super().__init__(
            message
            or f"{self.error_code}: proposal selector {selector!r} was not found; accepted "
            "forms are a full proposal digest, a unique digest prefix (sha256: plus at "
            "least 8 hex characters), or a target ref; run `cruxible proposal list`"
        )


class ProposalSelectorAmbiguousError(CruxibleError):
    """A mutable proposal selector does not name one current admission."""

    error_code = "cruxible.proposal_selector_ambiguous"

    def __init__(
        self,
        selector: str,
        candidates: tuple[str, ...],
        *,
        message: str | None = None,
    ) -> None:
        self.selector = selector
        self.candidates = candidates
        self.repair_commands = ("cruxible proposal list",)
        if message is not None:
            rendered = message
        elif len(candidates) == 1:
            rendered = (
                f"{self.error_code}: proposal selector {selector!r} no longer names a "
                f"current admission; historical candidate: {candidates[0]}"
            )
        else:
            rendered = (
                f"{self.error_code}: proposal selector {selector!r} names multiple current "
                f"admissions: {', '.join(candidates)}"
            )
        super().__init__(f"{rendered}; run `cruxible proposal list`")


class ProposalContentUnavailable(ProposalAdmissionError):
    """Closed candidate bytes were released; the outcome record remains readable."""

    error_code = "cruxible.proposal_content_unavailable"

    def __init__(self) -> None:
        super().__init__(
            f"{self.error_code}: exact proposal content is no longer retained; "
            "its recorded outcome remains available. Resubmit the authored change "
            "to create a new reviewable proposal."
        )


class ProposalReadmitAlreadyAccepted(ProposalAdmissionError):
    """Readmission refused: the change this proposal carries is already accepted.

    Either history accepted the proposal itself, or it accepted the proposal's
    readmission (``accepted_as``), which carried the same change under another
    proposal id. Readmitting it again would only propose the change twice.
    """

    error_code = "cruxible.proposal.readmit_already_accepted"

    def __init__(self, proposal_id: str, *, accepted_as: str | None = None) -> None:
        self.proposal_id = proposal_id
        self.accepted_as = accepted_as
        how = (
            "it was accepted"
            if accepted_as is None
            else f"its readmission {accepted_as} was accepted"
        )
        super().__init__(
            f"{self.error_code}: proposal {proposal_id} is not stale work: {how}, so "
            "its change is in accepted state; next lists what still needs you"
        )
        from cruxible_client.contracts.repairs import RepairOperation

        self.repair = RepairOperation(operation="cruxible.next")


class ProposalReadmitNotAuthor(ProposalAdmissionError):
    """Readmission refused: only the proposal's author readmits it.

    A readmission re-admits the author's change under the author's name, so
    another principal may not do it for them. A reviewer who will not approve
    the stale change rejects it with a reason, so the author learns why.
    """

    error_code = "cruxible.proposal.readmit_not_author"

    def __init__(self, proposal_id: str, *, author: str) -> None:
        from cruxible_client.contracts.repairs import RepairOperation

        self.proposal_id = proposal_id
        self.author = author
        self.repair = RepairOperation(
            operation="cruxible.proposal.reject", arguments={"proposal_id": proposal_id}
        )
        super().__init__(
            f"{self.error_code}: only its author {author!r} may readmit proposal "
            f"{proposal_id}; ask them to, or reject it with a reason so they learn why"
        )


class ProposalWithdrawNotAuthor(ProposalAdmissionError):
    """Withdrawal refused: only the proposal's author withdraws it.

    Withdrawal is the author's statement that their change will not be
    settled. Anyone else who will not accept it rejects it with a reason, so
    the author learns why.
    """

    error_code = "cruxible.proposal.withdraw_not_author"

    def __init__(self, proposal_id: str, *, author: str) -> None:
        from cruxible_client.contracts.repairs import RepairOperation

        self.proposal_id = proposal_id
        self.author = author
        self.repair = RepairOperation(
            operation="cruxible.proposal.reject", arguments={"proposal_id": proposal_id}
        )
        super().__init__(
            f"{self.error_code}: only its author {author!r} may withdraw proposal "
            f"{proposal_id}; reject it with a reason instead, so they learn why"
        )


class ProposalAlreadyAccepted(ProposalAdmissionError):
    """Approval or activation refused: the proposal is already accepted.

    Acting again on an accepted proposal settles nothing: its change is in
    accepted state at the generation named here. The refusal says so instead of
    calling it stale, whose readmit and withdraw repairs would all refuse.
    """

    error_code = "cruxible.proposal.already_accepted"

    def __init__(
        self,
        proposal_id: str,
        *,
        git_oid: str,
        generation: int,
        acts: str = "approve or activate",
    ) -> None:
        from cruxible_client.contracts.repairs import RepairOperation

        self.proposal_id = proposal_id
        self.git_oid = git_oid
        self.generation = generation
        self.repair = RepairOperation(operation="cruxible.get", arguments={"ref": proposal_id})
        super().__init__(
            f"{self.error_code}: proposal {proposal_id} is already accepted at "
            f"{git_oid} (generation {generation}); there is nothing left to {acts}. "
            "Read it by its id"
        )


class ProposalReadmitNotStale(ProposalAdmissionError):
    """Readmission refused: only a stale proposal is readmitted, and this one is not."""

    error_code = "cruxible.proposal.readmit_not_stale"

    def __init__(self, proposal_id: str, *, status: str) -> None:
        self.proposal_id = proposal_id
        self.status = status
        repair = (
            f"it is on the head and can be activated where it stands; run "
            f"`cruxible get {proposal_id}`"
            if status == "open"
            else "author the change again as a new proposal"
        )
        super().__init__(
            f"{self.error_code}: only a stale proposal may be readmitted; proposal "
            f"{proposal_id} is {status}: {repair}"
        )


class ProposalStale(ProposalAdmissionError):
    """Activation refused: accepted state moved since the proposal was evaluated.

    Retained lowering inputs recompile at head on explicit operations. A
    refusal leaves this proposal stale with a typed reason and readmit/withdraw
    repair; a refused readmission itself is ``ProposalReadmitRefused``, whose
    repair is the origin's own exit. Exact-byte origins keep ordinary
    readmission.
    """

    error_code = "cruxible.proposal.stale"
    required_workspace_sources: tuple[str, ...] = ()

    def __init__(
        self,
        proposal_id: str,
        *,
        reason: str | None = None,
        detail: str | None = None,
        required_workspace_sources: tuple[str, ...] = (),
        message: str | None = None,
    ) -> None:
        self.proposal_id = proposal_id
        self.reason = reason
        self.detail = detail
        self.required_workspace_sources = tuple(required_workspace_sources)
        if message is not None:
            super().__init__(message)
            return
        # The code travels in the structured ``error_code``; the message is plain words.
        why = ""
        if reason:
            said = (detail or "").strip().rstrip(".").strip()
            why = f" ({reason}: {said})" if said and said != reason else f" ({reason})"
        super().__init__(
            f"Proposal {proposal_id} is stale: accepted state moved since it was evaluated"
            f"{why}, so it cannot be activated as it stands. Run `cruxible proposal readmit "
            f"{proposal_id}` to rebase it onto the current head as a new proposal to review, "
            f"or `cruxible proposal withdraw {proposal_id}`."
        )


ReadmitRefusalOrigin = Literal["line", "procedure", "write"]


class ProposalReadmitRefused(ProposalStale):
    """Recompiling a stale proposal at the head refused: readmitting it again cannot help.

    The proposal stays stale (nothing is dropped), and the repair names the
    real exit by where its change came from: a Line's next run proposes the
    change afresh and supersedes it (``line run``), a Procedure is run again at
    the head (``procedure run``), a write is made again at the head. The author
    may always ``proposal withdraw`` it instead. An approver, who may not
    readmit another actor's proposal, is pointed at ``proposal reject`` with a
    reason, so the author learns of it.
    """

    error_code = "cruxible.proposal.readmit_refused"

    def __init__(
        self,
        proposal_id: str,
        *,
        reason: str,
        detail: str | None = None,
        origin: ReadmitRefusalOrigin,
        origin_name: str | None = None,
        approver: bool = False,
    ) -> None:
        from cruxible_client.contracts.repairs import RepairOperation

        self.proposal_id = proposal_id
        self.reason = reason
        self.detail = detail
        self.origin = origin
        self.origin_name = origin_name
        said = (detail or "").strip().rstrip(".").strip()
        why = f"{reason}: {said}" if said and said != reason else reason
        withdraw = f"withdraw {proposal_id} with a reason"
        if approver:
            self.repair = RepairOperation(
                operation="cruxible.proposal.reject", arguments={"proposal_id": proposal_id}
            )
            exit_ = (
                "Only its author can make the change again; reject it with "
                "a reason so the author learns why."
            )
        elif origin == "line" and origin_name is not None:
            self.repair = RepairOperation(
                operation="cruxible.line.run", arguments={"line": origin_name}
            )
            exit_ = (
                f"Run Line {origin_name} again: its next run proposes the change at the head "
                f"and supersedes this one. Or {withdraw}."
            )
        elif origin in {"line", "procedure"} and origin_name is not None:
            self.repair = RepairOperation(
                operation="cruxible.procedure.run", arguments={"procedure": origin_name}
            )
            exit_ = f"Run Procedure {origin_name} again at the head, or {withdraw}."
        elif origin == "write":
            self.repair = RepairOperation(operation="cruxible.write")
            exit_ = f"Make the write again at the current head, or {withdraw}."
        else:
            self.repair = RepairOperation(
                operation="cruxible.proposal.withdraw", arguments={"proposal_id": proposal_id}
            )
            exit_ = f"Its retained run input is unavailable: {withdraw}, and run it again."
        ProposalAdmissionError.__init__(
            self,
            f"Proposal {proposal_id} cannot be readmitted: recompiling it at the current head "
            f"refused ({why}), so readmitting it again would refuse the same way. {exit_}",
        )


class ProposalReadmitRequiresResubmission(ProposalAdmissionError):
    """A generated closure must be rebuilt rather than byte-rebased."""

    error_code = "cruxible.proposal.readmit_requires_resubmission"

    def __init__(self, reason: str | None = None, *, repair: object | None = None) -> None:
        #: The author's command that remakes the change at the head, when known.
        self.repair = repair
        super().__init__(
            f"{self.error_code}: "
            + (
                reason
                or "this stale proposal is a generated dependency-closure "
                "migration; its author migrates the ClaimType again (preflight, then submit) "
                "at the current head so the dependent inventory and pins are rebuilt"
            )
        )


class ProposalActivationRequestInvalid(FormatError):
    """A proposal activation route received a malformed proposal digest."""

    error_code = "cruxible.proposal.activation_request_invalid"


class ProposalIntegrityError(CruxibleError):
    """Persisted proposal or candidate evidence failed deterministic verification."""


class ProposalReviewOptionsInvalid(FormatError):
    """A detailed-review option was supplied for a summary request."""

    error_code = "cruxible.proposal.review_options_invalid"


class ProposalEvaluationIntegrityError(ProposalIntegrityError):
    """Daemon-created proposal evaluation bytes failed their own typed contract."""


class ApprovalIntegrityError(CruxibleError):
    """An approval statement, signer, signature, or required quorum was refused."""


class ApprovalSignerAfterBase(ApprovalIntegrityError):
    """A signer registered after a proposal's base cannot sign its candidate as it stands.

    Signatures are checked against the principal registry of the coordinate
    they sign at, the candidate's parent, where this principal is absent. An
    approver whose tier may submit approvals lands the proposal at the head by
    approving it; otherwise its author readmits it.
    """

    error_code = "cruxible.approval.signer_after_base"

    def __init__(self, proposal_id: str, *, signer_id: str, author: str) -> None:
        from cruxible_client.contracts.repairs import RepairOperation

        self.proposal_id = proposal_id
        self.signer_id = signer_id
        self.author = author
        self.repair = RepairOperation(
            operation="cruxible.proposal.readmit", arguments={"proposal_id": proposal_id}
        )
        super().__init__(
            f"{self.error_code}: {signer_id} was registered after proposal {proposal_id}'s "
            "base, so it cannot sign that candidate as it stands. An approver who may "
            "submit approvals (graph_write) lands it at the head by approving it as "
            f"{signer_id}; otherwise its author {author!r} readmits it and you approve "
            "the new proposal"
        )


class ReviewedCandidateChanged(ApprovalIntegrityError):
    """An approval bound to a reviewed candidate met a different candidate; nothing was signed.

    An approver who passes the candidate digest they reviewed signs that
    candidate or nothing. When accepted state moved since the review, the
    proposal is proposed again at the head as a new candidate (a new digest,
    even when every member is byte-identical): the refusal names that successor
    and says whether its members are identical, and the reviewer reviews and
    approves it. An approval that names no reviewed digest signs the successor
    itself when its members are identical.
    """

    error_code = "cruxible.approval.reviewed_candidate_changed"

    def __init__(
        self,
        proposal_id: str,
        *,
        reviewed_candidate_digest: str,
        current_proposal_id: str,
        current_candidate_digest: str,
        members_identical: bool | None = None,
    ) -> None:
        from cruxible_client.contracts.repairs import RepairOperation

        self.proposal_id = proposal_id
        self.reviewed_candidate_digest = reviewed_candidate_digest
        self.current_proposal_id = current_proposal_id
        self.current_candidate_digest = current_candidate_digest
        self.members_identical = members_identical
        self.repair = RepairOperation(
            operation="cruxible.proposal.review", arguments={"proposal_id": current_proposal_id}
        )
        if current_proposal_id == proposal_id:
            what = f"proposal {proposal_id} is candidate {current_candidate_digest}"
        else:
            what = (
                f"proposal {proposal_id} was proposed again at the head as "
                f"{current_proposal_id} (candidate {current_candidate_digest})"
            )
        members = (
            ""
            if members_identical is None
            else f"; members identical: {'true' if members_identical else 'false'}"
        )
        super().__init__(
            f"{self.error_code}: {what}, not the reviewed {reviewed_candidate_digest}"
            f"{members}; nothing was signed. Review {current_proposal_id} and approve it"
        )


class ReviewedBindingUnsupported(ApprovalIntegrityError):
    """The daemon is older than this client and cannot bind an approval to a reviewed candidate.

    A daemon from before bound approvals rejects the request's
    ``reviewed_candidate_digest`` field. The client never drops the field and
    approves unbound on its own: that would sign something the caller asked not
    to. It refuses here, with nothing signed or stored, and names the skew.
    """

    error_code = "cruxible.approval.reviewed_binding_unsupported"

    def __init__(self, proposal_id: str, *, client_version: str) -> None:
        self.proposal_id = proposal_id
        self.client_version = client_version
        super().__init__(
            f"{self.error_code}: the daemon is older than this client ({client_version}) "
            "and does not accept reviewed_candidate_digest, so it cannot bind the approval "
            f"of {proposal_id} to the candidate you reviewed; nothing was signed. Repair: "
            "upgrade the daemon to this client's version"
        )


class ApprovalRequirementUnmet(ApprovalIntegrityError):
    """Activation refused: the candidate's approval requirement is not met yet.

    Activation never changes a proposal that may not settle: it refuses before
    anything is landed, readmitted or withdrawn, and names whose signatures are
    outstanding: ``required_signers`` must each sign (a principal change needs its
    proposer's own signature); the rest come from ``eligible_signers``.
    """

    error_code = "cruxible.approval.requirement_unsatisfied"

    def __init__(
        self,
        proposal_id: str,
        *,
        remaining: int,
        required_signers: tuple[str, ...] = (),
        eligible_signers: tuple[str, ...] = (),
        independent: bool = True,
    ) -> None:
        from cruxible_client.contracts.repairs import RepairOperation

        self.proposal_id = proposal_id
        self.remaining = remaining
        self.required_signers = required_signers
        self.eligible_signers = eligible_signers
        self.independent = independent
        named = (*required_signers, *eligible_signers)
        self.repair = RepairOperation(
            operation="cruxible.proposal.approve",
            arguments={"proposal_id": proposal_id, **({"signer_id": named[0]} if named else {})},
        )
        plural = "s" if remaining != 1 else ""
        needs = []
        if required_signers:
            needs.append(
                f"{', '.join(required_signers)} must sign (a principal change needs its "
                "proposer's own signature)"
            )
        others = remaining - len(required_signers)
        if others:
            who = ", ".join(eligible_signers) if eligible_signers else "none registered yet"
            rule = (
                "an independent approver (independent_approval_required mode needs an "
                "active ordinary approver other than the candidate creator)"
                if independent
                else "any active ordinary principal (a compiler upgrade needs one signature)"
            )
            needs.append(f"{others} from {rule}: {who}")
        super().__init__(
            f"{self.error_code}: proposal {proposal_id} needs {remaining} more approval{plural} "
            f"before it can be activated: {'; '.join(needs)}. Nothing was changed. Next: "
            "approve it as one of them; the approval that completes it activates it"
        )


class PrincipalIntegrityError(CruxibleError):
    """A principal registry or historical key transition failed replay."""


class SettlementIntegrityError(CruxibleError):
    """A candidate, change set, generation, or root correspondence failed."""


class SettlementEvidenceUnproven(SettlementIntegrityError):
    """A pending candidate cites a Capture no daemon run is recorded producing.

    Settlement judges what a candidate cites for the first time under the law in
    force, not the law it was admitted under: an admission recorded before
    production proof existed is not an accepted citation.
    """

    error_code = "cruxible.proposal.capture_production_unproven"

    def __init__(self, paths: tuple[str, ...]) -> None:
        self.paths = paths
        super().__init__(
            f"{self.error_code}: {', '.join(paths)} newly cite a Capture with no daemon "
            "record of the run that produced it, so this proposal cannot be activated. "
            "Readmit it (cruxible proposal readmit) to see each refused citation at the "
            "current head, then resubmit the change citing a Capture a run produced."
        )


class ReplayCheckpointError(CruxibleError):
    """A local replay checkpoint is missing, stale, or does not reproduce the ledger."""


class ReadRefusalError(CoreError):
    """A read verb (``orient``, ``get``, ``query``) refused for a reason the caller can repair.

    A read never answers a wrong name with an empty result or a server fault. It
    refuses with a stable code, the candidates it could have meant, and the one
    operation that repairs the call. The message carries all three, so a caller
    that only sees prose still sees the repair; ``context`` carries them as data
    (``candidates``, ``repair_line`` and, for a request field, ``field_path``).
    """

    def __init__(
        self,
        code: str,
        message: str,
        *,
        http_status: int = 400,
        candidates: Iterable[str] = (),
        repair: RepairOperation | None = None,
        repair_line: str | None = None,
        field_path: str | None = None,
        context: Mapping[str, Any] | None = None,
    ) -> None:
        self.error_code = code
        self.http_status = http_status
        self.candidates = tuple(candidates)
        self.repair = repair
        self.context: dict[str, Any] = dict(context or {})
        if self.candidates:
            self.context["candidates"] = list(self.candidates)
        if repair_line is not None:
            self.context["repair_line"] = repair_line
        if field_path is not None:
            self.context["field_path"] = field_path
        text = f"{code}: {message}"
        if field_path is not None:
            text += f" (at {field_path})"
        if self.candidates:
            text += f"; nearest: {', '.join(self.candidates)}"
        if repair_line is not None:
            text += f" {repair_line}" if text.endswith(".") else f". {repair_line}"
        super().__init__(text)

    @property
    def repair_line(self) -> str | None:
        line = self.context.get("repair_line")
        return line if isinstance(line, str) else None

    @property
    def field_path(self) -> str | None:
        path = self.context.get("field_path")
        return path if isinstance(path, str) else None

    @classmethod
    def from_served(
        cls,
        *,
        code: str,
        message: str,
        http_status: int,
        context: Mapping[str, Any],
    ) -> Self:
        """Rebuild a served refusal exactly as the daemon rendered it."""

        refusal = cls.__new__(cls)
        refusal.error_code = code
        refusal.http_status = http_status
        candidates = context.get("candidates", ())
        refusal.candidates = tuple(str(item) for item in candidates) if candidates else ()
        refusal.repair = None
        refusal.context = dict(context)
        CoreError.__init__(refusal, message)
        return refusal


class WriteRefusalError(CoreError):
    """A write verb (``set``, ``retire``, ``write``) refused for a reason the caller can repair.

    The daemon answers a refused write as an outcome (``status: refused``) with
    its ``refusal``; the SDK raises this with that outcome attached, and the
    service raises it internally before rendering the outcome. ``change`` is the
    index of the change that refused, ``candidates`` the valid names it most
    likely meant, and ``repair_line`` the one-line fix.
    """

    def __init__(
        self,
        code: str,
        message: str,
        *,
        change: int | None = None,
        candidates: Iterable[str] = (),
        repair_line: str | None = None,
        field_path: str | None = None,
        outcome: Any = None,
    ) -> None:
        self.error_code = code
        self.change = change
        self.candidates = tuple(candidates)
        self.repair_line = repair_line
        self.field_path = field_path
        self.outcome = outcome
        self.detail = message
        self.context: dict[str, Any] = {}
        if change is not None:
            self.context["change"] = change
        if self.candidates:
            self.context["candidates"] = list(self.candidates)
        if repair_line is not None:
            self.context["repair_line"] = repair_line
        if field_path is not None:
            self.context["field_path"] = field_path
        text = f"{code}: {message}"
        if field_path is not None:
            text += f" (at {field_path})"
        if self.candidates:
            text += f"; nearest: {', '.join(self.candidates)}"
        if repair_line is not None:
            text += f" {repair_line}" if text.endswith(".") else f". {repair_line}"
        super().__init__(text)


class ProjectionError(CruxibleError):
    """Base refusal for deterministic Cruxible projection operations."""


class ProjectionCoordinateError(ProjectionError):
    """A build request does not match one previously verified ledger coordinate."""


class ProjectionFormatError(ProjectionError):
    """A ledger artifact or normalized projection fact is unsupported or malformed."""


class ProjectionPublicationError(ProjectionError):
    """An immutable projection could not be durably or atomically published."""


class ProjectionIntegrityError(ProjectionError):
    """A published manifest or physical piece failed binding verification."""


__all__ = [
    "CanonicalEncodingError",
    "ApprovalIntegrityError",
    "ApprovalRequirementUnmet",
    "ApprovalSignerAfterBase",
    "ClaimNotFoundError",
    "DocumentFormatError",
    "DocumentNotFoundError",
    "BootstrapError",
    "CasError",
    "CruxibleError",
    "FormatError",
    "GitError",
    "ExecutionError",
    "InstanceIncompatiblePrereleaseContent",
    "JournalConflictError",
    "JournalError",
    "JournalIntegrityError",
    "SigningKeyError",
    "ReseedRequired",
    "SinceRequestInvalid",
    "PrincipalIntegrityError",
    "ProposalActivationRequestInvalid",
    "ProposalAdmissionError",
    "ProposalAlreadyAccepted",
    "ProposalReadmitAlreadyAccepted",
    "ProposalReadmitNotAuthor",
    "ProposalWithdrawNotAuthor",
    "ProposalReadmitNotStale",
    "ProposalReadmitRequiresResubmission",
    "ProposalContentUnavailable",
    "ProposalNotFoundError",
    "ProposalSelectorAmbiguousError",
    "ProposalWithdrawnError",
    "ProposalRejectedError",
    "ProposalStale",
    "ProposalIntegrityError",
    "ProjectionCoordinateError",
    "ProjectionError",
    "ProjectionFormatError",
    "ProjectionIntegrityError",
    "ProjectionPublicationError",
    "PyrightUnavailable",
    "ReadRefusalError",
    "ReplayCheckpointError",
    "SemanticDeltaLimitError",
    "SettlementEvidenceUnproven",
    "SettlementIntegrityError",
    "SubjectFormatError",
    "SubjectNotFoundError",
    "WriteRefusalError",
    "path_addressable_message",
    "path_addressable_refusal",
    "path_addressable_value_error",
]
