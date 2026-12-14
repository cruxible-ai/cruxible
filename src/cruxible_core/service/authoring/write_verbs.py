"""The write verbs: ``set``, ``retire`` and ``write``, lowered onto one change set.

Every write is resolved against the current accepted head, checked against the
accepted vocabulary before anything is lowered (R04), and lowered to an ordinary
authoring change set. That change set goes through the existing coordinator --
create, preflight, submit -- and, when the approval policy and the caller's tier
allow it, activation. There is no second write path: a ``set`` is exactly the
Claim member an author would have written by hand, with the Claim it revises,
the dispositions the slot law demands and the Subjects it needs filled in.

What the verbs decide for the caller:

- a field resolves by the shared naming rule (``field_names``), so the names
  ``orient`` advertises are the names a write takes;
- ``set`` on a single-value field revises the live Claim, and refuses
  ``cruxible.write.slot_changed`` when the slot moved since the caller's read
  coordinate (decision a);
- the default evidence is the writer's ``because`` as self evidence (decision
  b);
- a Subject of a known kind that does not exist yet is added to the same change
  set (decision c); a Subject-valued value never is;
- a ``create`` change creates a Subject by its kind and key under a label (or
  lands on the one live Subject holding that key), and the write's other
  changes name it ``{"created": label}``, in any order. A minted Subject's id
  comes from the submitted operation, so its Claims name it by its creation
  member until lowering lands them;
- ``accept="if_allowed"`` activates in the same call when the approval policy
  and the caller's tier allow it (decision d); otherwise the outcome names who
  may approve and the exact call on the caller's surface;
- ``dry_run`` takes the same path up to the commit and writes nothing (R12).
"""

from __future__ import annotations

import base64
import json
import re
import shlex
from collections import ChainMap
from collections.abc import Callable, Iterator, Mapping, Sequence
from collections.abc import Set as AbstractSet
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from types import MappingProxyType
from typing import Any, Literal, cast

from pydantic import BaseModel

from cruxible_client.contracts import AcceptedCoordinate as ClientCoordinate
from cruxible_client.contracts.artifacts import (
    ArtifactIdentity,
    ArtifactLifecycle,
    parse_artifact_identity,
)
from cruxible_client.contracts.authoring.models import (
    AdditionalRebind,
    AuthoringChangeSetMember,
    AuthoringClaimStatement,
    AuthoringExistingClaimDisposition,
    AuthoringIntent,
    AuthoringNoneClaimObject,
    AuthoringPayload,
    AuthoringReferenceExpectation,
    AuthoringSlotExpectation,
    ChangeSetAuthoringPayload,
    ClaimAuthoringPayload,
    ClaimDependencyDrafts,
    ClaimRetirementMember,
    ExistingCaptureCitationSource,
    InheritedBackingSource,
    NoteAuthoringPayload,
    PreflightResult,
    SelfSourceBody,
    SnapshotSelectionObservation,
    SourceAuthoringPayload,
    SubjectAuthoringPayload,
    SubjectCreationAuthoringPayload,
    WorkingSelectionObservation,
    authoring_member_identity,
)
from cruxible_client.contracts.builtin_claim_types import admits_object_subject
from cruxible_client.contracts.candidates import (
    CandidateRecord,
    canonical_candidate_timestamp,
)
from cruxible_client.contracts.canonical_forms import (
    CanonicalFormDidNotConverge,
    canonicalize_literal,
)
from cruxible_client.contracts.captures import (
    COORDINATOR_SELF_SOURCE_CAPTURE_CONTRACT,
    COORDINATOR_SELF_SOURCE_CONTRACT_ID,
    DIRECT_SELF_ASSERTED_CONTRACT_ID,
    FOREIGN_SOURCE_CONTRACT_PREFIX,
    FOREIGN_SOURCE_COORDINATE_TYPE,
    SNAPSHOT_SOURCE_CONTRACT_PREFIX,
    SNAPSHOT_SOURCE_COORDINATE_TYPE,
    SNAPSHOT_SOURCE_SELECTOR_TYPE,
    capture_contract_digest,
    capture_contract_path,
    classify_capture_reuse,
    coordinator_location_valid,
    foreign_source_capture_contract,
    observed_content,
    parse_capture_contract,
    snapshot_source_capture_contract,
)
from cruxible_client.contracts.claim_handles import (
    CLAIM_FULL_RE,
    CLAIM_PREFIX_RE,
    distinguishing_claim_handles,
    parse_claim_slot_ref,
    short_claim_id,
)
from cruxible_client.contracts.claim_type_inputs import WORKSPACE_FILE_FAMILY
from cruxible_client.contracts.claim_type_structure import (
    ClaimRole,
    active_claim_role,
    active_claim_roles,
)
from cruxible_client.contracts.claim_types import (
    ClaimInverseObjectKey,
    ClaimInverseObjectKeyPart,
    ClaimType,
    effective_canonical_form,
    effective_evidence_requirement,
)
from cruxible_client.contracts.claims import (
    ClaimArtifact,
    ClaimCitation,
    ClaimRetireDependent,
    LiteralClaimObject,
    SubjectClaimObject,
    claim_artifact_digest,
    claim_path,
    new_claim_id,
    parse_claim,
)
from cruxible_client.contracts.errors import (
    CanonicalEncodingError,
    CruxibleError,
    ProposalStale,
    ReadRefusalError,
    SettlementIntegrityError,
    WriteRefusalError,
)
from cruxible_client.contracts.get_reads import ReadSurface
from cruxible_client.contracts.notes import note_id, note_path, parse_note
from cruxible_client.contracts.placeholders import placeholder
from cruxible_client.contracts.primitives import canonical_json
from cruxible_client.contracts.public_names import public_name, stored_contract_name
from cruxible_client.contracts.read_values import (
    ShownObject,
    TruncatedText,
    shown_plain,
    summary_value,
    whole_value_read,
)
from cruxible_client.contracts.recompilation import ProposalRecompiled
from cruxible_client.contracts.repairs import hand_edit_repair
from cruxible_client.contracts.semantic import SemanticAddress
from cruxible_client.contracts.shapes import (
    ListType,
    claim_literal_detail,
    claim_literal_problem,
    claim_value_kind,
    subject_value_kinds,
)
from cruxible_client.contracts.snapshot_selectors import (
    SnapshotSelectionError,
    retained_snapshot_selector,
    select_snapshot_observation,
)
from cruxible_client.contracts.source_references import ExternalSourceReference
from cruxible_client.contracts.sources import (
    SnapshotSourceSpec,
    SourceFormatError,
    parse_source,
    source_path,
)
from cruxible_client.contracts.subject_kinds import (
    SubjectEnd,
    SubjectKeyPart,
    SubjectKeyValue,
    SubjectKind,
    key_predicate,
    parse_subject_kind,
    render_key_part,
    subject_kind_path,
)
from cruxible_client.contracts.subjects import (
    SubjectShell,
    parse_subject,
    subject_digest,
    subject_path,
)
from cruxible_client.contracts.temporal import utc_now
from cruxible_client.contracts.write import (
    CLAIM_ID_PATTERN,
    DOCS_ONLY_HINT,
    MAX_REBIND_FROM_CAPTURE,
    MAX_RETAINED_CITATION_WARNINGS,
    RATIONALE_TOO_LONG,
    RATIONALE_TOO_LONG_REPAIR,
    AboutChange,
    AddChange,
    ApprovalNeeded,
    ApprovalReason,
    CaptureEvidence,
    Change,
    ChangeOutcome,
    CitationsRetainedWarning,
    ClaimValue,
    ContractEvidence,
    CreateChange,
    CreatedSubject,
    CreateKeyPart,
    DocEditObservation,
    DocOutcome,
    Evidence,
    ExpectedValue,
    FileEvidence,
    NewerCaptureNotCitableWarning,
    NoneValue,
    PipelinePreviewPins,
    PreviewLinePins,
    RebindChange,
    RepinChange,
    RetireChange,
    SectionEvidence,
    SelfEvidence,
    SetChange,
    SlotRef,
    SnapshotEvidence,
    SubjectTarget,
    VerdictNotSupportedWarning,
    WriteOutcome,
    WriteProposalRef,
    WriteRefusal,
    WriteRequest,
    WriteSourceRegistration,
    WriteStatus,
    WriteWarning,
    based_on_created_slot,
    based_on_slot,
    capture_handle,
    change_set_rationale,
    change_set_rationale_too_long,
    subject_reference,
)
from cruxible_core.authoring.coordinator import AuthoringIntentCoordinator
from cruxible_core.authoring.lowering import (
    CHANGE_SET_SINGLETON_ONLY_MEMBERS,
    AuthoringLoweringError,
    claim_staging_order,
    coexisting_many_claims_ctx,
    subject_creation_paths,
    subject_key_claim_id,
)
from cruxible_core.authoring.preflight import ComputedPreflight
from cruxible_core.claims.claim_retirement import ClaimRetireError, claim_retirement_inventory
from cruxible_core.derived.derived_state import SnapshotTree
from cruxible_core.errors import RequestRefusedError
from cruxible_core.indexes.claim_units import literal_value_digest
from cruxible_core.indexes.projection import AcceptedCoordinate, AcceptedProjectionCoordinate
from cruxible_core.indexes.subject_aliases import (
    SubjectRefResolution,
)
from cruxible_core.indexes.subject_identity import (
    SUBJECT_KIND_UNDECLARED,
    IdentityOverlay,
    IdentityView,
    KeyReader,
    KeyRules,
    KeyTuple,
    PendingEnd,
    PendingKey,
    SubjectKeyInvalid,
    canonical_key,
    canonical_key_value,
    key_ambiguous_message,
    key_encoding,
    subject_kind_of,
    tree_key_reader,
    undeclared_kind_repair,
    write_create_change_shape,
)
from cruxible_core.proposals.prepared_evaluation import SettlementHandoff
from cruxible_core.proposals.proposals import AuthenticatedActor
from cruxible_core.runtime.instance import PlaybillInstance
from cruxible_core.runtime.phase_timing import timed_operation, timed_phase
from cruxible_core.runtime.request_scope import projection_request
from cruxible_core.service.change_preview import compact_coordinate, preview_guards
from cruxible_core.service.discovery.contract_names import CaptureContractNames
from cruxible_core.service.discovery.field_names import resolve_field_in
from cruxible_core.service.discovery.query_values import (
    none_of_shown,
    read_live_values,
    subjects_of_kind,
)
from cruxible_core.service.discovery.query_vocabulary import (
    PredicateInfo,
    QueryVocabulary,
    coerce_text_spelling,
    load_query_vocabulary,
)
from cruxible_core.service.identity import require_authoring_principal
from cruxible_core.service.read_refusals import nearest, resolve_read_coordinate
from cruxible_core.storage.capture_metadata import capture_envelope
from cruxible_core.storage.cas import BodyAccessContext
from cruxible_core.storage.read_positions import read_request, unpositioned_operation

_AUTHORABLE_ROLES = ("normative", "observation")
# The contracts a Claim's own authoring produces; they never satisfy `captured`.
_OWN_WORDS_CONTRACTS = frozenset(
    {DIRECT_SELF_ASSERTED_CONTRACT_ID, COORDINATOR_SELF_SOURCE_CONTRACT_ID}
)
_MAX_CANDIDATES = 8
# A Claim rationale is one line of at most this many characters.
_RATIONALE_MAX = 280
# How many of a contract's Captures about the Subject, newest first, are tried
# for the newest one that verifies.
_MAX_CONTRACT_CAPTURES = 32
_CONTRACT_QUALIFIER = "CaptureContract:"
_CLAIM_ID = re.compile(CLAIM_ID_PATTERN)
# Decimal text a number field cannot hold: digits with a fraction or an exponent.
_DECIMAL_TEXT = re.compile(r"-?\d*\.\d+(?:[eE][+-]?\d+)?|-?\d+[eE][+-]?\d+")


@dataclass(frozen=True)
class WriteCaller:
    """Who is writing, and whether their tier admits approving and activating proposals.

    Both decide how a write result's approve/activate/next calls read: one the
    caller cannot run is named as someone else's, whatever the approval reason.
    """

    actor: AuthenticatedActor
    may_activate: bool
    may_approve: bool
    may_activate_provider_code: bool = True
    operator: Any = None


def _refuse(
    code: str,
    message: str,
    *,
    change: int | None = None,
    candidates: Sequence[str] = (),
    repair: str | None = None,
    field_path: str | None = None,
) -> WriteRefusalError:
    return WriteRefusalError(
        code,
        message,
        change=change,
        candidates=tuple(candidates)[:_MAX_CANDIDATES],
        repair_line=repair,
        field_path=field_path,
    )


def _captured_repair(field_name: str, shown: tuple[str, ...]) -> str:
    """Cite a Capture under a shaped contract the field admits, or add one to its evidence."""

    add = (
        f"add a shaped CaptureContract to {field_name}'s evidence (evidence: [<contract "
        "name>, ...] in the vocabulary file)"
    )
    if not shown:
        return f"Cite a Capture under a shaped CaptureContract: {add}, then cite under it"
    return (
        f"Cite a Capture under {' or '.join(shown)}: contract evidence naming it "
        f"(--evidence-contract) or a Capture handle (--capture); or {add}"
    )


def _bare(claim: str) -> str:
    return claim.removeprefix("Claim:")


def _full(coordinate: AcceptedProjectionCoordinate | AcceptedCoordinate) -> ClientCoordinate:
    public = (
        coordinate
        if isinstance(coordinate, AcceptedCoordinate)
        else AcceptedCoordinate.from_internal(coordinate)
    )
    return ClientCoordinate.model_validate(public.model_dump(mode="json"))


# -- rendering calls on the caller's surface (R07) -------------------------------


def _render_proposal_call(
    surface: ReadSurface,
    verb: Literal["approve", "activate"],
    proposal_id: str,
    *,
    signer: str | None = None,
) -> str:
    if surface == "cli":
        if verb == "approve":
            # No key: the signer's client finds it (remembered settings) or
            # refuses with the repair.
            who = shlex.quote(signer or placeholder("SIGNER_ID"))
            return f"cruxible proposal approve {proposal_id} --signer-id {who}"
        return f"cruxible proposal activate {proposal_id}"
    if surface == "sdk":
        handle = f"cx.proposal({json.dumps(proposal_id)})"
        if verb == "approve":
            who = "" if signer is None else json.dumps(signer)
            return f"{handle}.approve(signer=cx.signer({who}), reviewed={handle}.review())"
        return f"{handle}.activate()"
    if verb == "approve":
        arguments = f"proposal_id={json.dumps(proposal_id)}"
        if signer is not None:
            arguments += f", signer_id={json.dumps(signer)}"
        return f"cruxible_proposal_approve({arguments})"
    return f"cruxible_proposal_activate(proposal_id={json.dumps(proposal_id)})"


def _render_get(surface: ReadSurface, ref: str) -> str:
    if surface == "cli":
        return f"cruxible get {shlex.quote(ref)}"
    if surface == "sdk":
        return f"cx.get({json.dumps(ref)})"
    return f"cruxible_get(ref={json.dumps(ref)})"


def _option(surface: ReadSurface, name: str, value: object = True) -> str:
    """A write option as the caller spells it: ``--contend``, ``contend=True`` or MCP JSON."""

    if surface == "cli":
        flag = "--" + name.replace("_", "-")
        if value is True:
            return flag
        return f"{flag} {shlex.quote(value if isinstance(value, str) else json.dumps(value))}"
    if surface == "sdk":
        return f"{name}={value!r}"
    return f"{name}: {json.dumps(value)}"


#: Operands a suggested write leaves for the caller; each is refused if sent
#: unchanged (``cruxible_client.contracts.placeholders``).
_TEXT = placeholder("TEXT")
_ID = placeholder("ID")
_CAP = placeholder("CAP")
_FILE_ANCHOR = placeholder("FILE#ANCHOR")
_FILE = placeholder("FILE")
_ANCHOR = placeholder("ANCHOR")


def _render_rebind_citation(surface: ReadSurface, claim_id: str, capture: str | None) -> str:
    """One Claim's re-bind naming its citation onto ``capture``; the caller fills the rest."""

    if capture is None:
        return (
            f"Use {claim_id} as the target with the same evidence and "
            f"{_option(surface, 'citation', _ID)}. Omit from_capture."
        )
    fresh = capture
    if surface == "cli":
        return (
            f"cruxible rebind {claim_id} --capture {shlex.quote(fresh)} "
            f"--citation {shlex.quote(_ID)} --because {shlex.quote(_TEXT)}"
        )
    if surface == "sdk":
        return (
            f"cx.rebind({json.dumps(claim_id)}, capture={json.dumps(fresh)}, "
            f"citation={json.dumps(_ID)}, because={json.dumps(_TEXT)})"
        )
    change = {
        "op": "rebind",
        "target": claim_id,
        "citation": _ID,
        "evidence": {"kind": "capture", "capture": fresh},
    }
    return f"cruxible_write(changes=[{json.dumps(change)}], because={json.dumps(_TEXT)})"


def _render_retained_rebind(
    surface: ReadSurface,
    claim_id: str,
    *,
    citation: str,
    evidence: Any,
    added_capture: str | None,
    matching: bool,
    retained_kind: Literal["file", "section", "capture"],
) -> str:
    """Render the exact re-bind call for a same-value write that retained earlier citations."""

    if matching and isinstance(evidence, FileEvidence):
        file_spec = (
            f"{evidence.file}:{evidence.lines[0]}-{evidence.lines[1]}"
            if evidence.lines is not None
            else evidence.file
        )
        if surface == "cli":
            return (
                f"cruxible rebind {claim_id} --citation {shlex.quote(citation)} "
                f"--file {shlex.quote(file_spec)} --because {shlex.quote(_TEXT)}"
            )
        if surface == "sdk":
            return (
                f"cx.rebind({json.dumps(claim_id)}, citation={json.dumps(citation)}, "
                f"file={json.dumps(file_spec)}, because={json.dumps(_TEXT)})"
            )
        mcp_ev: dict[str, Any] = {"kind": "file", "file": evidence.file}
        if evidence.lines is not None:
            mcp_ev["lines"] = [evidence.lines[0], evidence.lines[1]]
        elif evidence.whole:
            mcp_ev["whole"] = True
        change: dict[str, Any] = {
            "op": "rebind",
            "target": claim_id,
            "citation": citation,
            "evidence": mcp_ev,
        }
        return f"cruxible_write(changes=[{json.dumps(change)}], because={json.dumps(_TEXT)})"

    if matching and isinstance(evidence, SectionEvidence):
        sec_file = evidence.file or (
            "" if evidence.observation is None else evidence.observation.source_id
        )
        sec_path = evidence.section or (
            ()
            if evidence.observation is None or evidence.observation.selector.section is None
            else evidence.observation.selector.section.path
        )
        sec_spec = f"{sec_file}#{'/'.join(sec_path)}" if sec_file else _FILE_ANCHOR
        if surface == "cli":
            return (
                f"cruxible rebind {claim_id} --citation {shlex.quote(citation)} "
                f"--section {shlex.quote(sec_spec)} --because {shlex.quote(_TEXT)}"
            )
        if surface == "sdk":
            return (
                f"cx.rebind({json.dumps(claim_id)}, citation={json.dumps(citation)}, "
                f"section={json.dumps(sec_spec)}, because={json.dumps(_TEXT)})"
            )
        mcp_sec: dict[str, Any] = {
            "kind": "section",
            "file": sec_file or _FILE,
            "section": list(sec_path) if sec_file else [_ANCHOR],
        }
        change = {
            "op": "rebind",
            "target": claim_id,
            "citation": citation,
            "evidence": mcp_sec,
        }
        return f"cruxible_write(changes=[{json.dumps(change)}], because={json.dumps(_TEXT)})"

    if matching and added_capture is not None:
        fresh = capture_handle(added_capture)
        if surface == "cli":
            return (
                f"cruxible rebind {claim_id} --citation {shlex.quote(citation)} "
                f"--capture {shlex.quote(fresh)} --because {shlex.quote(_TEXT)}"
            )
        if surface == "sdk":
            return (
                f"cx.rebind({json.dumps(claim_id)}, citation={json.dumps(citation)}, "
                f"capture={json.dumps(fresh)}, because={json.dumps(_TEXT)})"
            )
        change = {
            "op": "rebind",
            "target": claim_id,
            "citation": citation,
            "evidence": {"kind": "capture", "capture": fresh},
        }
        return f"cruxible_write(changes=[{json.dumps(change)}], because={json.dumps(_TEXT)})"

    if retained_kind == "file":
        if surface == "cli":
            return (
                f"cruxible rebind {claim_id} --citation {shlex.quote(citation)} "
                f"--file {shlex.quote(_FILE_ANCHOR)} --because {shlex.quote(_TEXT)}"
            )
        if surface == "sdk":
            return (
                f"cx.rebind({json.dumps(claim_id)}, citation={json.dumps(citation)}, "
                f"file={json.dumps(_FILE_ANCHOR)}, because={json.dumps(_TEXT)})"
            )
        change = {
            "op": "rebind",
            "target": claim_id,
            "citation": citation,
            "evidence": {"kind": "file", "file": _FILE_ANCHOR},
        }
        return f"cruxible_write(changes=[{json.dumps(change)}], because={json.dumps(_TEXT)})"

    if retained_kind == "section":
        if surface == "cli":
            return (
                f"cruxible rebind {claim_id} --citation {shlex.quote(citation)} "
                f"--section {shlex.quote(_FILE_ANCHOR)} --because {shlex.quote(_TEXT)}"
            )
        if surface == "sdk":
            return (
                f"cx.rebind({json.dumps(claim_id)}, citation={json.dumps(citation)}, "
                f"section={json.dumps(_FILE_ANCHOR)}, because={json.dumps(_TEXT)})"
            )
        change = {
            "op": "rebind",
            "target": claim_id,
            "citation": citation,
            "evidence": {"kind": "section", "file": _FILE, "section": [_ANCHOR]},
        }
        return f"cruxible_write(changes=[{json.dumps(change)}], because={json.dumps(_TEXT)})"

    if surface == "cli":
        return (
            f"cruxible rebind {claim_id} --citation {shlex.quote(citation)} "
            f"--capture {shlex.quote(_CAP)} --because {shlex.quote(_TEXT)}"
        )
    if surface == "sdk":
        return (
            f"cx.rebind({json.dumps(claim_id)}, citation={json.dumps(citation)}, "
            f"capture={json.dumps(_CAP)}, because={json.dumps(_TEXT)})"
        )
    change = {
        "op": "rebind",
        "target": claim_id,
        "citation": citation,
        "evidence": {"kind": "capture", "capture": _CAP},
    }
    return f"cruxible_write(changes=[{json.dumps(change)}], because={json.dumps(_TEXT)})"


def _render_orient_kind(surface: ReadSurface, kind: str) -> str:
    if surface == "cli":
        return f"cruxible orient --kind {shlex.quote(kind)}"
    if surface == "sdk":
        return f"cx.orient(kind={json.dumps(kind)})"
    return f"cruxible_orient(kind={json.dumps(kind)})"


def _sdk_create_repair(kind: str, keys: Sequence[str], named: str) -> str:
    """How the SDK creates a Subject of ``kind`` in the same write batch."""

    parts = ", ".join(
        f"{json.dumps(predicate.removeprefix(kind + '.'))}: <value>" for predicate in keys
    )
    key = f", create_key={{{parts}}}" if keys else ""
    return (
        f"Create it in this transaction: new = tx.put_raw({json.dumps(kind)}{key}), and pass new "
        f"where this change names {named}"
    )


def _render_commit(surface: ReadSurface, git_oid: str, *, accept: str = "if_allowed") -> str:
    """The commit of exactly this preview, repeating what the caller asked for.

    A preview asked to only propose (``accept="never"``) says so again, so the
    commit it names does not land what the caller meant to leave for review.
    """

    never = accept == "never"
    if surface == "cli":
        kept = " and keeping --no-accept" if never else ""
        return f"Run the same command without --dry-run{kept}, adding --at {git_oid}"
    if surface == "sdk":
        kept = ', accept="never"' if never else ""
        return f"Call it again with dry_run=False{kept}, at={json.dumps(git_oid)}"
    kept = ', accept="never"' if never else ""
    return f'Call it again with dry_run=false{kept} and at="{git_oid}"'


def requires_captured_evidence(claim_type: ClaimType) -> bool:
    """Whether a ClaimType refuses a write backed only by the writer's own words.

    Decision b refuses such a write with ``cruxible.write.evidence_required``: a
    v7 ClaimType whose ``evidence_requirement`` is ``captured``. Under ``self``
    (every earlier ClaimType) a policy that merely does not admit self evidence
    lets the write land ``uncovered``, with a warning (R05); under ``none`` the
    writer's words are the origin and support the Claim.
    """

    return effective_evidence_requirement(claim_type) == "captured"


def _named(subject: str | None) -> str:
    """A change's Subject, once the write's default subject has been filled in."""

    assert subject is not None, "the default subject is filled in before planning"
    return subject


def _with_default_subject(request: WriteRequest) -> WriteRequest:
    """Give every change that names no Subject the write's own ``subject``.

    A change's own subject overrides the default. A change with neither
    refuses ``cruxible.write.subject_required`` before anything is planned.
    """

    changes: list[Change] = []
    for index, change in enumerate(request.changes):
        if isinstance(change, CreateChange | RebindChange | RepinChange):
            pass
        elif isinstance(change, AboutChange):
            if not change.subjects and not change.unlink:
                owner = _default_subject(request, index=index, path=f"changes[{index}]")
                change = change.model_copy(update={"subjects": (owner,)})
        elif isinstance(change, RetireChange):
            target = change.target
            if isinstance(target, SlotRef) and target.subject is None:
                owner = _default_subject(request, index=index, path=f"changes[{index}].target")
                change = change.model_copy(
                    update={"target": target.model_copy(update={"subject": owner})}
                )
        elif change.subject is None:
            owner = _default_subject(request, index=index, path=f"changes[{index}]")
            change = change.model_copy(update={"subject": owner})
        changes.append(change)
    return request.model_copy(update={"changes": tuple(changes)})


def _default_subject(request: WriteRequest, *, index: int, path: str) -> str:
    if request.subject is None:
        raise _refuse(
            "cruxible.write.subject_required",
            f"change {index} names no Subject, and the write has no default subject",
            change=index,
            repair=(
                "Name the Subject on the change as kind/id, or give the write a "
                "top-level subject for every change that names none"
            ),
            field_path=f"{path}.subject",
        )
    return request.subject


_EXACT_BYTES_REPAIR = (
    "Cite evidence committed as exact bytes: a span of the record's source as file "
    "evidence (--evidence-file PATH#ANCHOR), or a Capture a Procedure or Line stored "
    "with an exact-bytes commitment. The external record reader commits records as "
    "canonical values, so reading the same record again does not help"
)


def _commitment_kind(item: Any) -> str:
    return (
        "a canonical value"
        if item.envelope.commitment.digest_kind == "canonical_value"
        else (f"{item.envelope.commitment.digest_kind.replace('_', ' ')}")
    )


def _distinct_handles(digests: Sequence[str], *, at_least: int) -> tuple[str, ...]:
    """Each digest's shortest handle, at least ``at_least`` hex, that tells them apart."""

    length = max(12, at_least)
    while length < 64 and len({capture_handle(item, length=length) for item in digests}) < len(
        digests
    ):
        length += 1
    return tuple(capture_handle(item, length=length) for item in digests)


_BRIEF_MAX = 80


def _brief(value: object) -> str:
    """A value as a refusal quotes it: its repr, cut to a readable length."""

    text = repr(value)
    return text if len(text) <= _BRIEF_MAX else f"{text[: _BRIEF_MAX - 1]}\u2026"


def _not_whole(value: object) -> bool:
    """Whether a shown value is, or holds, something other than the value itself.

    A ``TruncatedText`` preview or ``ShownObject`` summary: neither is a
    value to expect, so a refusal names the read of the whole value instead.
    """

    return isinstance(value, TruncatedText) or (
        isinstance(value, list) and any(_not_whole(item) for item in value)
    )


def _brief_shown(value: object) -> str:
    """A shown value as a refusal quotes it: a preview by its head and length."""

    if isinstance(value, TruncatedText):
        return f"{_brief(value.preview)} ({value.length} chars)"
    if isinstance(value, ShownObject):
        return repr(value.object)
    if isinstance(value, list):
        return "[" + ", ".join(_brief_shown(item) for item in value) + "]"
    return repr(value)


def _value_key(value: object) -> str:
    """One value's comparison key: ``1``, ``true`` and ``"1"`` stay distinct."""

    return canonical_json(value.model_dump(mode="json") if isinstance(value, BaseModel) else value)


# -- planning ------------------------------------------------------------------------


@dataclass(frozen=True)
class _SlotClaim:
    claim_id: str
    digest: str
    value: object
    role: str = "normative"


@dataclass(frozen=True)
class _SlotPin:
    """One slot a change depends on, with its live Claims when it was planned."""

    subject_path: str
    predicate: str
    qualifier: str | None
    live: tuple[str, ...]


@dataclass
class _Bound:
    """Where one ``create`` change's label lands: a Subject this write makes, or a live one.

    ``path`` is None until shared lowering assigns the complete change set.
    Sibling Claims name new Subjects by creation member, including keyed ones.
    """

    index: int
    label: str
    kind: str
    path: str | None
    resolved: Literal["created", "existing"]
    member: str | None = None
    #: The key in key order; a pair's end this write creates is its member
    #: (``PendingEnd``) until lowering names it.
    key: PendingKey = ()

    @property
    def ref(self) -> str | None:
        return (
            None if self.path is None else self.path.removeprefix("subjects/").removesuffix(".json")
        )

    @property
    def address(self) -> SemanticAddress:
        if self.path is not None:
            return SemanticAddress.whole_artifact(self.path)
        assert self.member is not None
        return SemanticAddress.subject_creation(self.kind, self.member.rpartition("@")[2])

    @property
    def slot_path(self) -> str:
        """The path planning keys this Subject's slots by, before and after its id is known."""

        return self.path if self.path is not None else f"pending:{self.member}"


@dataclass(frozen=True, order=True)
class _KeyPin:
    """A key Claim a creation of this write states: its member and key predicate.

    Its id derives from the operation lowering runs under
    (``subject_key_claim_id``), so lowering names it once that is known.
    """

    member: str
    predicate: str


#: What one ``based_on`` name resolves to: a Claim id, the index of the change
#: of this write whose new Claim it names, or a key Claim a creation states.
_PinTarget = str | int | _KeyPin

#: The operation a planning-time assignment runs under: only the paths no
#: operation decides (``include_operation_dependent=False``) are read from it.
_UNASSIGNED_OPERATION = "AIT-" + "0" * 32


@dataclass(frozen=True)
class _TargetedSlotCheck:
    """Optimistic concurrency pin for one targeted member on a ``many`` slot."""

    op: Literal["add", "retire"]
    subject_path: str
    predicate: str
    info: PredicateInfo
    shown_value: object
    qualifier: str | None
    expected_claims: tuple[tuple[str, str], ...]
    check_value: bool = True
    check_none: bool = False
    expected_none: tuple[tuple[str, str], ...] = ()
    none_unit: str | None = None


def _slot_claim_sig(claims: Sequence[_SlotClaim], wanted: str) -> tuple[tuple[str, str], ...]:
    return tuple(
        sorted(
            ((item.claim_id, item.digest) for item in claims if _value_key(item.value) == wanted),
            key=lambda pair: pair[0].encode("ascii"),
        )
    )


def _decode_slot_claim_rows(
    rows: Sequence[Sequence[Any]], source: Callable[[str], Any]
) -> tuple[_SlotClaim, ...]:
    found: list[_SlotClaim] = []
    for row in rows:
        (
            identity,
            digest,
            role,
            object_kind,
            object_kind_name,
            object_id,
            literal_type,
            literal_text,
            literal_boolean,
            literal_integer,
            none_of,
        ) = row
        shown: object = None
        if object_kind == "none":
            shown = {"none": none_of_shown(None if none_of is None else str(none_of))}
        elif object_kind == "subject":
            shown = None if object_kind_name is None else f"{object_kind_name}/{object_id}"
        elif literal_type == "string":
            shown = literal_text
        elif literal_type == "boolean":
            shown = bool(literal_boolean)
        elif literal_type == "integer":
            shown = int(literal_integer)
        elif literal_type == "null":
            shown = None
        else:
            claim = source(str(identity))
            shown = None if claim is None else getattr(claim.statement.object, "value", None)
        found.append(
            _SlotClaim(
                claim_id=_bare(str(identity)),
                digest=str(digest),
                value=shown,
                role="normative" if object_kind == "none" else str(role),
            )
        )
    return tuple(found)


def _slot_has_any_live_claim_at(
    instance: PlaybillInstance,
    coordinate: AcceptedProjectionCoordinate,
    subject_path_value: str,
    predicate: str,
    qualifier: str | None = None,
) -> bool:
    """O(1) emptiness check for one slot via ``claims_by_live_slot_identity``."""

    if qualifier is None:
        sql = (
            "SELECT 1 FROM claims WHERE subject_path=? AND predicate=? "
            "AND qualifier IS NULL AND lifecycle='live' LIMIT 1"
        )
        params: tuple[Any, ...] = (subject_path_value, predicate)
    else:
        sql = (
            "SELECT 1 FROM claims WHERE subject_path=? AND predicate=? "
            "AND qualifier=? AND lifecycle='live' LIMIT 1"
        )
        params = (subject_path_value, predicate, qualifier)
    with instance.bind_accepted_projection(coordinate) as projection:
        row = projection.typed.connection.execute(sql, params).fetchone()
    return row is not None


def _slot_sample_claims_at(
    instance: PlaybillInstance,
    coordinate: AcceptedProjectionCoordinate,
    subject_path_value: str,
    predicate: str,
    qualifier: str | None = None,
    *,
    limit: int = _MAX_CANDIDATES,
    ordered: bool = True,
) -> tuple[_SlotClaim, ...]:
    """Bounded O(limit) sample via ``claims_by_live_slot_identity``."""

    order_sql = " ORDER BY c.identity" if ordered else ""
    if qualifier is None:
        sql = (
            "SELECT c.identity, c.artifact_digest, c.role, c.object_kind, "
            "s.subject_kind, s.subject_id, c.literal_type, c.literal_text, "
            "c.literal_boolean, c.literal_integer_text, c.none_of "
            "FROM claims c LEFT JOIN subjects s ON s.path = c.object_path "
            "WHERE c.subject_path=? AND c.predicate=? AND c.qualifier IS NULL "
            f"AND c.lifecycle='live'{order_sql} LIMIT ?"
        )
        params: tuple[Any, ...] = (subject_path_value, predicate, limit)
    else:
        sql = (
            "SELECT c.identity, c.artifact_digest, c.role, c.object_kind, "
            "s.subject_kind, s.subject_id, c.literal_type, c.literal_text, "
            "c.literal_boolean, c.literal_integer_text, c.none_of "
            "FROM claims c LEFT JOIN subjects s ON s.path = c.object_path "
            "WHERE c.subject_path=? AND c.predicate=? AND c.qualifier=? "
            f"AND c.lifecycle='live'{order_sql} LIMIT ?"
        )
        params = (subject_path_value, predicate, qualifier, limit)
    with instance.bind_accepted_projection(coordinate) as projection:
        rows = projection.typed.connection.execute(sql, params).fetchall()
        return _decode_slot_claim_rows(rows, projection.typed.source)


def _slot_none_claims_at(
    instance: PlaybillInstance,
    coordinate: AcceptedProjectionCoordinate,
    subject_path_value: str,
    predicate: str,
    qualifier: str | None = None,
) -> tuple[tuple[str, str], ...]:
    """O(1) check for live inverse ``none`` Claims in one slot via ``claims_by_live_slot_none``."""

    if qualifier is None:
        sql = (
            "SELECT c.identity, c.artifact_digest FROM claims c "
            "WHERE c.subject_path=? AND c.predicate=? AND c.object_kind='none' "
            "AND c.qualifier IS NULL AND c.lifecycle='live'"
        )
        params: tuple[Any, ...] = (subject_path_value, predicate)
    else:
        sql = (
            "SELECT c.identity, c.artifact_digest FROM claims c "
            "WHERE c.subject_path=? AND c.predicate=? AND c.object_kind='none' "
            "AND c.qualifier=? AND c.lifecycle='live'"
        )
        params = (subject_path_value, predicate, qualifier)
    with instance.bind_accepted_projection(coordinate) as projection:
        rows = projection.typed.connection.execute(sql, params).fetchall()
    return tuple(
        sorted(
            ((_bare(str(row[0])), str(row[1])) for row in rows),
            key=lambda pair: pair[0].encode("ascii"),
        )
    )


def _slot_unit_none_claims_at(
    instance: PlaybillInstance,
    coordinate: AcceptedProjectionCoordinate,
    subject_path_value: str,
    predicate: str,
    unit: str,
    qualifier: str | None = None,
) -> tuple[tuple[str, str], ...]:
    """O(1) lookup of live inverse ``none`` Claims matching one unit via ``claim_units_by_unit``."""

    if qualifier is None:
        sql = (
            "SELECT u.claim_identity, c.artifact_digest "
            "FROM claim_units u JOIN claims c ON c.identity = u.claim_identity "
            "WHERE u.subject_path=? AND u.predicate=? AND u.unit=? "
            "AND u.qualifier IS NULL AND u.polarity='inverse'"
        )
        params: tuple[Any, ...] = (subject_path_value, predicate, unit)
    else:
        sql = (
            "SELECT u.claim_identity, c.artifact_digest "
            "FROM claim_units u JOIN claims c ON c.identity = u.claim_identity "
            "WHERE u.subject_path=? AND u.predicate=? AND u.unit=? "
            "AND u.qualifier=? AND u.polarity='inverse'"
        )
        params = (subject_path_value, predicate, unit, qualifier)
    with instance.bind_accepted_projection(coordinate) as projection:
        rows = projection.typed.connection.execute(sql, params).fetchall()
    return tuple(
        sorted(
            ((_bare(str(row[0])), str(row[1])) for row in rows),
            key=lambda pair: pair[0].encode("ascii"),
        )
    )


def _inverse_unit_for_object(
    instance: PlaybillInstance,
    coordinate: AcceptedProjectionCoordinate,
    claim_type: ClaimType,
    statement_object: Any,
) -> str | None:
    """Return the ``claim_units.unit`` key conflicting with ``statement_object``, or None."""
    from cruxible_core.indexes.claim_units import object_unit_text
    from cruxible_core.indexes.typed_state import _object_fields

    inverse = claim_type.inverse
    if inverse is None:
        return None
    if inverse.key.kind == "slot":
        return ""
    if inverse.key.kind == "object":
        if isinstance(statement_object, SubjectClaimObject) and (
            statement_object.address.selector.scheme == "subject-creation-v1"
        ):
            return None
        return object_unit_text(
            {"object_kind": statement_object.kind, **_object_fields(statement_object)}
        )
    if (
        inverse.key.kind == "object_key"
        and isinstance(statement_object, SubjectClaimObject)
        and statement_object.address.selector.scheme != "subject-creation-v1"
    ):
        key_pred = inverse.key.predicate
        with instance.bind_accepted_projection(coordinate) as projection:
            rows = projection.typed.connection.execute(
                "SELECT object_kind, object_path, object_selector_scheme, object_selector_value, "
                "literal_type, literal_text, literal_integer_text, literal_boolean, literal_digest "
                "FROM claims WHERE subject_path=? AND predicate=? AND qualifier IS NULL "
                "AND lifecycle='live' LIMIT 2",
                (statement_object.address.artifact_path, key_pred),
            ).fetchall()
        if len(rows) == 1:
            r = rows[0]
            return object_unit_text(
                {
                    "object_kind": r[0],
                    "object_path": r[1],
                    "object_selector_scheme": r[2],
                    "object_selector_value": r[3],
                    "literal_type": r[4],
                    "literal_text": r[5],
                    "literal_integer_text": r[6],
                    "literal_boolean": r[7],
                    "literal_digest": r[8],
                }
            )
    return None


def _slot_claims_for_value_type_at(
    instance: PlaybillInstance,
    coordinate: AcceptedProjectionCoordinate,
    subject_path_value: str,
    predicate: str,
    value_type: Any,
    shown_value: object,
    *,
    qualifier: str | None = None,
) -> tuple[_SlotClaim, ...] | None:
    """O(1) indexed lookup of live Claims in one slot matching ``shown_value``.

    Returns ``None`` only when the value shape has no direct index column so
    the caller may fall back to ``slot_claims``. Uses composite live-slot
    indexes (``claims_by_live_slot_object``, ``claims_by_live_slot_literal_digest``)
    and exact literal indexes (``claims_by_literal_text``,
    ``claims_by_literal_integer``, ``claims_by_literal_boolean``) so targeted
    member lookups never scan unrelated members or cross-subject incoming edges.
    """

    value_kind = claim_value_kind(value_type)
    qual_sql = "c.qualifier IS NULL" if qualifier is None else "c.qualifier=?"
    qual_params: tuple[Any, ...] = () if qualifier is None else (qualifier,)
    sort_in_python = False
    sql: str
    params: tuple[Any, ...]
    if value_kind == "subject":
        if not isinstance(shown_value, str) or "/" not in shown_value:
            return ()
        obj_kind, _, obj_id = shown_value.partition("/")
        if not obj_kind or not obj_id:
            return ()
        try:
            obj_path = subject_path(obj_kind, obj_id)
        except (ValueError, CruxibleError):
            return ()
        sql = (
            "SELECT c.identity, c.artifact_digest, c.role, c.object_kind, "
            "s.subject_kind, s.subject_id, c.literal_type, c.literal_text, "
            "c.literal_boolean, c.literal_integer_text, c.none_of "
            "FROM claims c LEFT JOIN subjects s ON s.path = c.object_path "
            "WHERE c.subject_path=? AND c.predicate=? AND c.object_kind='subject' "
            f"AND c.object_path=? AND {qual_sql} AND c.lifecycle='live'"
        )
        params = (subject_path_value, predicate, obj_path, *qual_params)
        sort_in_python = True
    elif value_kind == "literal":
        if isinstance(shown_value, bool):
            sql = (
                "SELECT c.identity, c.artifact_digest, c.role, c.object_kind, "
                "NULL, NULL, c.literal_type, c.literal_text, "
                "c.literal_boolean, c.literal_integer_text, c.none_of "
                "FROM claims c "
                "WHERE c.predicate=? AND c.literal_type='boolean' AND c.literal_boolean=? "
                f"AND c.lifecycle='live' AND c.subject_path=? "
                f"AND c.object_kind='literal' AND {qual_sql}"
            )
            params = (predicate, int(shown_value), subject_path_value, *qual_params)
            sort_in_python = True
        elif isinstance(shown_value, int):
            sql = (
                "SELECT c.identity, c.artifact_digest, c.role, c.object_kind, "
                "NULL, NULL, c.literal_type, c.literal_text, "
                "c.literal_boolean, c.literal_integer_text, c.none_of "
                "FROM claims c "
                "WHERE c.predicate=? AND c.literal_type='integer' AND c.literal_integer_text=? "
                f"AND c.lifecycle='live' AND c.subject_path=? "
                f"AND c.object_kind='literal' AND {qual_sql}"
            )
            params = (predicate, str(shown_value), subject_path_value, *qual_params)
            sort_in_python = True
        elif isinstance(shown_value, str):
            sql = (
                "SELECT c.identity, c.artifact_digest, c.role, c.object_kind, "
                "NULL, NULL, c.literal_type, c.literal_text, "
                "c.literal_boolean, c.literal_integer_text, c.none_of "
                "FROM claims c "
                "WHERE c.predicate=? AND c.literal_type='string' AND c.literal_text=? "
                f"AND c.lifecycle='live' AND c.subject_path=? "
                f"AND c.object_kind='literal' AND {qual_sql}"
            )
            params = (predicate, shown_value, subject_path_value, *qual_params)
            sort_in_python = True
        elif isinstance(shown_value, (list, dict)):
            lit_type = "array" if isinstance(shown_value, list) else "object"
            try:
                lit_digest = literal_value_digest(shown_value)
            except (ValueError, TypeError, CanonicalEncodingError):
                return None
            sql = (
                "SELECT c.identity, c.artifact_digest, c.role, c.object_kind, "
                "NULL, NULL, c.literal_type, c.literal_text, "
                "c.literal_boolean, c.literal_integer_text, c.none_of "
                "FROM claims c "
                "WHERE c.subject_path=? AND c.predicate=? AND c.object_kind='literal' "
                f"AND c.literal_type=? AND c.literal_digest=? AND {qual_sql} "
                "AND c.lifecycle='live'"
            )
            params = (subject_path_value, predicate, lit_type, lit_digest, *qual_params)
            sort_in_python = True
        else:
            return None
    else:
        return None
    with instance.bind_accepted_projection(coordinate) as projection:
        rows = projection.typed.connection.execute(sql, params).fetchall()
        decoded = _decode_slot_claim_rows(rows, projection.typed.source)
    if sort_in_python and len(decoded) > 1:
        return tuple(sorted(decoded, key=lambda item: item.claim_id.encode("ascii")))
    return decoded


def _slot_claims_for_value_at(
    instance: PlaybillInstance,
    coordinate: AcceptedProjectionCoordinate,
    subject_path_value: str,
    predicate: str,
    info: PredicateInfo,
    shown_value: object,
    *,
    qualifier: str | None = None,
) -> tuple[_SlotClaim, ...] | None:
    return _slot_claims_for_value_type_at(
        instance,
        coordinate,
        subject_path_value,
        predicate,
        info.claim_type.value,
        shown_value,
        qualifier=qualifier,
    )


def _claim_live_evidence_at(
    instance: PlaybillInstance,
    coordinate: AcceptedProjectionCoordinate,
    claim_id: str,
) -> tuple[str, ...]:
    """O(1) live ClaimEvidenceAttachment paths for one Claim via ``claim_evidence_by_claim``."""

    with instance.bind_accepted_projection(coordinate) as projection:
        rows = projection.typed.connection.execute(
            "SELECT path FROM claim_evidence WHERE claim_identity=? AND lifecycle='live'",
            (f"Claim:{claim_id}",),
        ).fetchall()
    return tuple(sorted(str(row[0]) for row in rows))


def _targeted_slot_checks_moved(
    instance: PlaybillInstance,
    *,
    baseline: AcceptedProjectionCoordinate,
    at: AcceptedProjectionCoordinate,
    checks: Sequence[_TargetedSlotCheck],
) -> bool:
    """Return True if any targeted member, its evidence, or inverse none-claim moved at ``at``."""

    for check in checks:
        if check.check_value:
            actual = _slot_claims_for_value_at(
                instance,
                at,
                check.subject_path,
                check.predicate,
                check.info,
                check.shown_value,
                qualifier=check.qualifier,
            )
            if actual is None:
                return True
            if _slot_claim_sig(actual, _value_key(check.shown_value)) != check.expected_claims:
                return True
            if check.op == "retire":
                for cid, _digest in check.expected_claims:
                    if _claim_live_evidence_at(instance, baseline, cid) != _claim_live_evidence_at(
                        instance, at, cid
                    ):
                        return True
        if check.check_none:
            actual_none = (
                _slot_unit_none_claims_at(
                    instance,
                    at,
                    check.subject_path,
                    check.predicate,
                    check.none_unit,
                    check.qualifier,
                )
                if check.none_unit is not None
                else _slot_none_claims_at(
                    instance,
                    at,
                    check.subject_path,
                    check.predicate,
                    check.qualifier,
                )
            )
            if actual_none != check.expected_none:
                return True
    return False


@dataclass
class _Planned:
    """One change resolved against accepted state, before its member is built."""

    index: int
    op: Literal["create", "set", "add", "retire", "rebind", "repin", "about"]
    outcome: dict[str, Any]
    member: AuthoringChangeSetMember | None = None
    slot: tuple[str, str] | None = None
    revises: str | None = None
    # Live Claims of the slot at the head that the new Claim must disposition.
    existing: tuple[str, ...] = ()
    retires: str | None = None
    change: SetChange | AddChange | None = None
    claim_type: ClaimType | None = None
    # The CaptureContract the evidence was captured under, by name, when known
    # before submit; a cited Capture's contract is read from its envelope.
    used_contract: str | None = None
    # The slot this change was planned against, pinned through admission.
    pin: _SlotPin | None = None
    # True when a ``many`` AddChange leaves unrelated siblings coexisting without
    # enumerating or pinning the whole slot.
    coexisting_many: bool = False
    # The Capture the evidence cites, by digest, once a handle or contract resolved.
    capture: str | None = None
    # An add restating a live value: the outcome it reports, and the live
    # Claim's digest, when the shared re-observation comparison leaves that
    # Claim unchanged (the same association on the same content).
    unchanged_outcome: dict[str, Any] | None = None
    unchanged_digest: str | None = None
    # A change about, or valued with, a Subject whose id core assigns at
    # submission: the label, so the outcome names the id once it is known.
    pending_subject: str | None = None
    pending_value: str | None = None
    # An about change referencing Subjects created in the same write: their labels.
    pending_about: tuple[str, ...] = ()
    # A Subject's retirement: the Claims it retires with the Subject (its own,
    # under with_claims, and its key Claims, which core retires), and the
    # retirement members beside the Subject's own.
    retires_also: tuple[str, ...] = ()
    extra_members: tuple[AuthoringChangeSetMember, ...] = ()
    # What ``based_on`` resolved to: a Claim id, the index of the change of
    # this write whose new Claim it names (its id is minted at lowering), or a
    # key Claim a creation of this write states (its id derives from the
    # operation lowering runs under).
    based_on_targets: tuple[_PinTarget, ...] | None = None
    #: Original ``_PlannedRepin`` payload when ``op == "repin"``.
    repin_planned: Any = None
    #: Original input change index when expansion gave this item a synthetic ``index``.
    source_index: int | None = None

    @property
    def request_index(self) -> int:
        return self.index if self.source_index is None else self.source_index


@dataclass
class _Plan:
    changes: list[_Planned] = field(default_factory=list)
    #: The Subjects this write creates, at the paths core assigned them.
    subjects: dict[str, SubjectShell] = field(default_factory=dict)
    #: Each ``create`` change's label, and where it lands.
    labels: dict[str, _Bound] = field(default_factory=dict)
    #: Creation members awaiting shared assignment, by their first label.
    pending: dict[str, SubjectCreationAuthoringPayload] = field(default_factory=dict)
    #: A creation member's identity -> the ``create`` change that asked for it.
    creation_changes: dict[str, int] = field(default_factory=dict)
    retire_notes: list[str] = field(default_factory=list)
    # What planning chose for the writer and says so: see WriteWarning.
    notes: list[WriteWarning] = field(default_factory=list)
    #: Governed SourceRegistrations authored atomically with this write.
    source_members: list[SourceAuthoringPayload] = field(default_factory=list)
    #: Schema and automation definition members authored atomically with this write.
    definition_members: list[AuthoringChangeSetMember] = field(default_factory=list)
    #: Active repin planners created during this write (reused during lowering).
    repin_planners: list[Any] = field(default_factory=list)
    #: True when repin planning resolved same-write citation-only rebinds in dry-run CAS.
    uses_staged_rebinds: bool = False
    #: Automation definition (label, path) pairs authored in this write for race guards.
    automation_definition_paths: list[tuple[str, str]] = field(default_factory=list)
    #: Targeted O(1) concurrency checks for ``many``-slot adds and retirements.
    targeted_slot_checks: list[_TargetedSlotCheck] = field(default_factory=list)
    #: Procedure names that already existed at ``read_at`` (pinned via reference expectations).
    existing_procedure_names: set[str] = field(default_factory=set)
    #: Candidate-bound per-member authoring origins keyed by canonical artifact path.
    authoring_origins: dict[
        str, dict[str, Literal["explicit", "defaulted", "inferred", "inherited"]]
    ] = field(default_factory=dict)
    #: True when this write stages executable Provider code (requires ADMIN activation).
    has_provider_code: bool = False


class _Planner:
    def __init__(
        self,
        instance: PlaybillInstance,
        *,
        head: AcceptedProjectionCoordinate,
        read_at: AcceptedProjectionCoordinate,
        request: WriteRequest,
        request_id: str | None = None,
        actor: Any | None = None,
        timestamp: str | None = None,
        operation: str | None = None,
    ) -> None:
        self.instance = instance
        self.head = head
        self.read_at = read_at
        self.request = request
        self._request_id = request_id
        self._actor = actor
        self._timestamp = timestamp
        self._operation = operation
        self.vocabulary: QueryVocabulary = load_query_vocabulary(instance, head)
        self.plan = _Plan()
        self._subject_exists: dict[str, bool] = {}
        self._verified: dict[str, bool] = {}
        # One Capture verification context for the whole write.
        self.captures = instance.capture_verification_context()
        self._read_sequence: int | None = None
        self._refs: dict[tuple[str, str], SubjectRefResolution] = {}
        self._kinds: dict[str, SubjectKind | None] = {}
        self._planned_keys: dict[tuple[str, str], _Bound] = {}
        self._pending_paths: dict[str, _Bound] = {}
        # The Subjects this write creates by key-determined path, once a pin needs them.
        self._assigned: dict[str, _Bound] | None = None
        self._retired_here: dict[str, bool] | None = None
        self._pending_members: set[str] = set()
        self._key_reader: KeyReader | None = None
        self._key_rules: KeyRules | None = None
        # Each re-bind a ``from_capture`` expanded into, by its position in the
        # expanded changes: the Capture whose citation it replaces.
        self._rebind_from: dict[int, str] = {}
        # The Claims the changes planned so far retire and revise, kept as each
        # is planned (``_add_planned``): one set update per change, never a walk
        # of every earlier change.
        self._retiring_claims: set[str] = set()
        self._revising_claims: set[str] = set()
        # The shared resolver's overlay, kept across this write's resolutions:
        # each retired Claim is laid over it once (``identity_view``), from the
        # queue of those not yet laid.
        self._identity: IdentityView | None = None
        self._unoverlaid: list[str] = []
        # The paths of live Subjects a create change landed on, by label.
        self._landed_paths: set[str] = set()
        self._head_tree: SnapshotTree | None = None
        self._definition_tree_overlay: dict[str, bytes] = {}
        self._pending_sources: dict[str, WriteSourceRegistration] = {}

    # -- accepted state ----------------------------------------------------------

    def head_tree(self) -> Mapping[str, bytes]:
        """The head's accepted tree, plus any definitions authored in this same write."""

        if self._head_tree is None:
            self._head_tree = self.instance.immutable_tree_at(self.head.git_oid)
        if self._definition_tree_overlay:
            return ChainMap(self._definition_tree_overlay, self._head_tree)  # type: ignore[arg-type]
        return self._head_tree

    def subject_exists(self, path: str) -> bool:
        if path not in self._subject_exists:
            self._subject_exists[path] = self.instance.blob_at(self.head.git_oid, path) is not None
        return self._subject_exists[path]

    def slot_claims(
        self, subject_path_value: str, predicate: str, qualifier: str | None = None
    ) -> tuple[_SlotClaim, ...]:
        """The live Claims of one slot at the head via ``claims_by_live_slot_identity``.

        Single indexed seek with zero retired-row scans and zero ``TEMP B-TREE`` sort.
        """

        if qualifier is None:
            sql = (
                "SELECT c.identity, c.artifact_digest, c.role, c.object_kind, "
                "s.subject_kind, s.subject_id, c.literal_type, c.literal_text, "
                "c.literal_boolean, c.literal_integer_text, c.none_of "
                "FROM claims c LEFT JOIN subjects s ON s.path = c.object_path "
                "WHERE c.subject_path=? AND c.predicate=? AND c.qualifier IS NULL "
                "AND c.lifecycle='live'"
            )
            params: tuple[Any, ...] = (subject_path_value, predicate)
        else:
            sql = (
                "SELECT c.identity, c.artifact_digest, c.role, c.object_kind, "
                "s.subject_kind, s.subject_id, c.literal_type, c.literal_text, "
                "c.literal_boolean, c.literal_integer_text, c.none_of "
                "FROM claims c LEFT JOIN subjects s ON s.path = c.object_path "
                "WHERE c.subject_path=? AND c.predicate=? AND c.qualifier=? "
                "AND c.lifecycle='live'"
            )
            params = (subject_path_value, predicate, qualifier)
        with self.instance.bind_accepted_projection(self.head) as projection:
            rows = projection.typed.connection.execute(sql, params).fetchall()
            decoded = _decode_slot_claim_rows(rows, projection.typed.source)
        if len(decoded) > 1:
            return tuple(sorted(decoded, key=lambda item: item.claim_id.encode("ascii")))
        return decoded

    @staticmethod
    def _decode_slot_claim_rows(
        rows: Sequence[Sequence[Any]], source: Callable[[str], Any]
    ) -> tuple[_SlotClaim, ...]:
        return _decode_slot_claim_rows(rows, source)

    def _slot_has_any_live_claim(
        self, subject_path_value: str, predicate: str, qualifier: str | None = None
    ) -> bool:
        return _slot_has_any_live_claim_at(
            self.instance, self.head, subject_path_value, predicate, qualifier
        )

    def _slot_sample_claims(
        self,
        subject_path_value: str,
        predicate: str,
        qualifier: str | None = None,
        *,
        limit: int = _MAX_CANDIDATES,
    ) -> tuple[_SlotClaim, ...]:
        return _slot_sample_claims_at(
            self.instance, self.head, subject_path_value, predicate, qualifier, limit=limit
        )

    def _slot_none_claims(
        self, subject_path_value: str, predicate: str, qualifier: str | None = None
    ) -> tuple[tuple[str, str], ...]:
        return _slot_none_claims_at(
            self.instance, self.head, subject_path_value, predicate, qualifier
        )

    def slot_claims_for_value(
        self,
        subject_path_value: str,
        predicate: str,
        info: PredicateInfo,
        shown_value: object,
        *,
        qualifier: str | None = None,
    ) -> tuple[_SlotClaim, ...] | None:
        return _slot_claims_for_value_at(
            self.instance,
            self.head,
            subject_path_value,
            predicate,
            info,
            shown_value,
            qualifier=qualifier,
        )

    def _check_targeted_slot_unchanged(
        self,
        *,
        index: int,
        subject: str,
        field_name: str,
        subject_path_value: str,
        predicate: str,
        info: PredicateInfo,
        shown_value: object,
        wanted: str,
        head_claims: tuple[_SlotClaim, ...],
        verb: Literal["add", "retire"],
        check_value: bool = True,
        check_none: bool = False,
        head_none: tuple[tuple[str, str], ...] = (),
        none_unit: str | None = None,
        qualifier: str | None = None,
    ) -> None:
        if self.read_at.git_oid == self.head.git_oid:
            return
        read_sig: tuple[tuple[str, str], ...] = ()
        head_sig: tuple[tuple[str, str], ...] = ()
        value_changed = False
        if check_value:
            at_read = _slot_claims_for_value_at(
                self.instance,
                self.read_at,
                subject_path_value,
                predicate,
                info,
                shown_value,
                qualifier=qualifier,
            )
            if at_read is None:
                stale_live = self.slot_claims(subject_path_value, predicate, qualifier)
                self.check_slot_unchanged(
                    index=index,
                    subject=subject,
                    field_name=field_name,
                    subject_path_value=subject_path_value,
                    predicate=predicate,
                    live=stale_live,
                    verb=verb,
                )
                return
            read_sig = _slot_claim_sig(at_read, wanted)
            head_sig = _slot_claim_sig(head_claims, wanted)
            value_changed = read_sig != head_sig
        evidence_changed_paths: list[str] = []
        if verb == "retire" and not value_changed:
            for cid, _digest in head_sig:
                read_ev = _claim_live_evidence_at(self.instance, self.read_at, cid)
                head_ev = _claim_live_evidence_at(self.instance, self.head, cid)
                if read_ev != head_ev:
                    evidence_changed_paths.extend(set(read_ev) ^ set(head_ev))
        read_none: tuple[tuple[str, str], ...] = ()
        none_changed = False
        if check_none:
            read_none = (
                _slot_unit_none_claims_at(
                    self.instance,
                    self.read_at,
                    subject_path_value,
                    predicate,
                    none_unit,
                    qualifier,
                )
                if none_unit is not None
                else _slot_none_claims_at(
                    self.instance, self.read_at, subject_path_value, predicate, qualifier
                )
            )
            none_changed = read_none != head_none
        if not value_changed and not none_changed and not evidence_changed_paths:
            return
        changed_ids = sorted(
            {cid for cid, _ in read_sig}
            | {cid for cid, _ in head_sig}
            | {cid for cid, _ in read_none}
            | {cid for cid, _ in head_none},
            key=lambda item: item.encode("ascii"),
        )
        since = self.read_sequence()
        latest_seq: int | None = None
        latest_actor: str | None = None
        with self.instance.accepted_history_reader(
            at=AcceptedCoordinate.from_internal(self.head)
        ) as history:
            for member_path in (
                *(claim_path(cid) for cid in changed_ids),
                *evidence_changed_paths,
            ):
                loc = history.latest_member(member_path)
                if loc is not None and loc.sequence > since:
                    if latest_seq is None or loc.sequence > latest_seq:
                        latest_seq = int(loc.sequence)
                        latest_actor = history.generation(loc.sequence).actor_id
        detail = (
            f"changed in generation {latest_seq} by {latest_actor or 'unknown'}"
            if latest_seq is not None
            else "changed after your read"
        )
        raise _refuse(
            "cruxible.write.slot_changed",
            f"{subject} {field_name} ({_brief_shown(shown_value)}) {detail}",
            change=index,
            candidates=tuple(changed_ids[:_MAX_CANDIDATES]),
            repair=self._slot_changed_repair(verb, subject),
        )

    def slot_pin(
        self, subject_path_value: str, predicate: str, qualifier: str | None = None
    ) -> _SlotPin:
        """The slot's live Claim IDs at the head via ``claims_by_live_slot_identity``."""

        if qualifier is None:
            sql = (
                "SELECT identity FROM claims "
                "WHERE subject_path=? AND predicate=? AND qualifier IS NULL "
                "AND lifecycle='live'"
            )
            params: tuple[Any, ...] = (subject_path_value, predicate)
        else:
            sql = (
                "SELECT identity FROM claims "
                "WHERE subject_path=? AND predicate=? AND qualifier=? "
                "AND lifecycle='live'"
            )
            params = (subject_path_value, predicate, qualifier)
        with self.instance.bind_accepted_projection(self.head) as projection:
            rows = projection.typed.connection.execute(sql, params).fetchall()
        return _SlotPin(
            subject_path=subject_path_value,
            predicate=predicate,
            qualifier=qualifier,
            live=tuple(
                sorted({_bare(str(row[0])) for row in rows}, key=lambda item: item.encode("ascii"))
            ),
        )

    def slot_history(self, subject_path_value: str, predicate: str) -> tuple[str, ...]:
        """Every Claim (any lifecycle) the head holds in one slot."""

        with self.instance.bind_accepted_projection(self.head) as projection:
            rows = projection.typed.connection.execute(
                "SELECT identity FROM claims WHERE subject_path=? AND predicate=? "
                "AND qualifier IS NULL ORDER BY identity",
                (subject_path_value, predicate),
            ).fetchall()
        return tuple(_bare(str(row[0])) for row in rows)

    def read_sequence(self) -> int:
        if self._read_sequence is None:
            with self.instance.accepted_history_reader(
                at=AcceptedCoordinate.from_internal(self.read_at)
            ) as history:
                self._read_sequence = int(history.sequence)
        return self._read_sequence

    def check_slot_unchanged(
        self,
        *,
        index: int,
        subject: str,
        field_name: str,
        subject_path_value: str,
        predicate: str,
        live: tuple[_SlotClaim, ...],
        verb: Literal["set", "add", "retire", "rebind"] = "set",
    ) -> None:
        """Refuse when the slot moved after the writer's read coordinate (decision a, Q05)."""

        if self.read_at.git_oid == self.head.git_oid:
            return
        since = self.read_sequence()
        moved: list[tuple[str, int, str | None]] = []
        with self.instance.accepted_history_reader(
            at=AcceptedCoordinate.from_internal(self.head)
        ) as history:
            for claim_id in self.slot_history(subject_path_value, predicate):
                location = history.latest_member(claim_path(claim_id))
                if location is None or location.sequence <= since:
                    continue
                generation = history.generation(location.sequence)
                moved.append((claim_id, int(location.sequence), generation.actor_id))
        if not moved:
            return
        live_ids = {item.claim_id: item for item in live}
        shown = [item for item in moved if item[0] in live_ids] or moved
        claim_id, generation_number, actor = max(shown, key=lambda item: item[1])
        value = live_ids[claim_id].value if claim_id in live_ids else None
        state = f"now holds {value!r} as {claim_id}" if claim_id in live_ids else "was retired"
        raise _refuse(
            "cruxible.write.slot_changed",
            (
                f"{subject} {field_name} changed after your read: it {state}, "
                f"accepted in generation {generation_number} by {actor or 'unknown'}"
            ),
            change=index,
            candidates=tuple(item.claim_id for item in live),
            repair=self._slot_changed_repair(verb, subject),
        )

    def _slot_changed_repair(
        self, verb: Literal["set", "add", "retire", "rebind"], subject: str
    ) -> str:
        """Read the slot again and repeat the change at the new head; a set may contest."""

        surface = self.request.surface
        again = (
            "run it again without --at"
            if surface == "cli"
            else "cx.refresh(), then call it again"
            if surface == "sdk"
            else "call it again without at"
        )
        read = _render_get(surface, subject)
        if verb == "retire":
            return f"Read it again ({read}); if it should still end, {again}"
        if verb == "rebind":
            return f"Read it again ({read}); if it should still be re-bound, {again}"
        if verb == "add":
            return f"Read it again ({read}); if it should still be added, {again}"
        return (
            f"Read it again ({read}); to replace what it holds now, {again}, or set it "
            f"with {_option(surface, 'contend')} to contest it"
        )

    def expected_keys(
        self,
        info: PredicateInfo,
        expect: ExpectedValue | ClaimValue,
        *,
        index: int,
        field_name: str,
        path: str | None = None,
    ) -> dict[str, object]:
        """The values ``expect`` names, checked like values and keyed for comparison."""

        path = path or f"changes[{index}].expect"
        items: tuple[object, ...]
        if isinstance(expect, tuple):
            if (
                isinstance(info.claim_type.value, ListType)
                and expect
                and not all(isinstance(item, list) for item in expect)
            ):
                items = (list(expect),)
            else:
                items = expect
        else:
            items = (expect,)
        found: dict[str, object] = {}
        for item in items:
            shown: object
            if claim_value_kind(info.claim_type.value) == "literal":
                shown = self.literal(
                    info, item, index=index, field_name=field_name, path=path
                ).value
            elif isinstance(item, str) and item:
                # A Subject as kind/id (``@kind/id`` names the same one), or exact
                # content as its text: compared as written, so a value no Claim
                # holds is simply not what it holds.
                shown = (
                    self.expected_subject(str(subject_reference(item)), index=index, path=path)
                    if claim_value_kind(info.claim_type.value) == "subject"
                    else item
                )
            else:
                taken = (
                    "a Subject as kind/id"
                    if claim_value_kind(info.claim_type.value) == "subject"
                    else "text"
                )
                raise _refuse(
                    "cruxible.write.value_type_mismatch",
                    f"{field_name} takes {taken}, so expect {item!r} can never match it",
                    change=index,
                    repair=(
                        f"Pass {_option(self.request.surface, 'expect', placeholder('VALUE'))} "
                        f"as {taken}"
                    ),
                    field_path=path,
                )
            found[_value_key(shown)] = shown
        return found

    def expected_subject(self, ref: str, *, index: int, path: str) -> str:
        """An expected Subject value as the Subject it names, through its alias or key.

        Resolved as ``subject_value`` resolves a written value, so a reference that
        names a Subject by its key spelling matches the id the Claim stores.
        """

        kind, _, subject_id = ref.partition("/")
        if not kind or not subject_id:
            return ref
        resolved = self.resolve_ref(kind, subject_id, index=index, path=path)
        return (
            resolved.ref if resolved.via in {"alias", "key"} and resolved.ref is not None else ref
        )

    def check_expected(
        self,
        *,
        index: int,
        label: str,
        info: PredicateInfo,
        field_name: str,
        expect: ExpectedValue | None,
        live: tuple[_SlotClaim, ...],
    ) -> None:
        """Compare-and-set: refuse unless the slot holds exactly the values expected.

        The comparison is by value, at the head the write is planned at. When it
        holds, the slot expectation the plan already pins carries exactly the
        live Claim IDs that matched, so a Claim joining or leaving the slot after
        this check still refuses the write at admission or settlement.
        """

        if expect is None:
            return
        wanted = self.expected_keys(info, expect, index=index, field_name=field_name)
        holds = {_value_key(item.value): item.value for item in live}
        if set(wanted) == set(holds):
            return
        current = [summary_value(item.value) for item in live]
        now = (
            "holds no value"
            if not current
            else f"holds {_brief_shown(current[0])}"
            if len(current) == 1
            else f"holds {_brief_shown(current)}"
        )
        expected = [summary_value(value) for value in wanted.values()]
        spelled = expected[0] if isinstance(expect, str | int | float | bool) else expected
        repair_value: object = (
            None
            if not current
            else ([[]] if current[0] == [] else current[0])
            if len(current) == 1
            else current
        )
        # A preview or a marker is never a value to expect: name the whole read.
        cut = [
            item.claim_id for item, shown in zip(live, current, strict=True) if _not_whole(shown)
        ]
        raise _refuse(
            "cruxible.write.slot_changed",
            f"{label} {now}, not {_brief_shown(spelled)} as expected",
            change=index,
            candidates=tuple(item.claim_id for item in live),
            repair=(
                "Read it again; to write over what it holds now, expect its whole value, "
                f'which get({cut[0]}, detail="evidence") reads'
                if cut
                else "Read it again; to write over what it holds now, expect "
                + ("[]" if repair_value is None else json.dumps(shown_plain(repair_value)))
            ),
            field_path=f"changes[{index}].expect",
        )

    # -- vocabulary --------------------------------------------------------------

    @contextmanager
    def identity_view(self) -> Iterator[IdentityView]:
        """The shared resolver at the head, overlaid with what this write has planned.

        Key or alias Claims this write retires hold nothing (identity D4).
        Pending creations are held separately by canonical key and member,
        without inventing Subject paths before complete lowering.
        """

        if self._key_reader is None:
            self._key_reader = tree_key_reader(self.head_tree())
        with self.instance.bind_accepted_projection(self.head) as projection:
            connection = projection.typed.connection
            view = self._identity
            if view is None:
                view = IdentityView(connection, IdentityOverlay(), key_reader=self._key_reader)
                self._identity = view
            view.connection = connection
            # Only the Claims retired since the last resolution are read and
            # laid: what each lays (an alias row ended, a key freed) is a set
            # member or a None key, so the overlay is the same in any order.
            while self._unoverlaid:
                claim_id = self._unoverlaid.pop()
                row = connection.execute(
                    "SELECT subject_path, predicate FROM claims WHERE identity=?",
                    (f"Claim:{claim_id}",),
                ).fetchone()
                if row is None:
                    continue
                subject, predicate = str(row[0]), str(row[1])
                for term in connection.execute(
                    "SELECT term FROM vocabulary_terms WHERE source_identity=? AND basis='alias'",
                    (f"Claim:{claim_id}",),
                ):
                    view.overlay.aliases_removed.add((subject, str(term[0])))
                declared = self.declared_kind(subject_kind_of(subject)[0])
                if declared is not None and predicate in declared.keys:
                    view.free_key(subject)
            yield view

    def resolve_ref(
        self, kind: str, subject_id: str, *, index: int, path: str
    ) -> SubjectRefResolution:
        """One Subject reference at the head, as this write leaves it (the shared resolver).

        The exact live Subject, else one alias, else one holder of the kind's
        single key, else the exact retired Subject. Several alias or key holders
        refuse with each of them.
        """

        with self.identity_view() as view:
            resolution = view.resolve(kind, subject_id)
        if resolution.ambiguous and resolution.via == "key":
            raise _refuse(
                "cruxible.subject.key_ambiguous",
                key_ambiguous_message(
                    kind, [f"subjects/{item}.json" for item in resolution.candidates]
                ),
                change=index,
                candidates=resolution.candidates,
                repair="Name one of the listed Subjects as kind/id",
                field_path=path,
            )
        if resolution.ambiguous:
            raise _refuse(
                "cruxible.write.alias_ambiguous",
                f"{kind}/{subject_id} names no Subject, and an alias of {kind} names "
                f"{len(resolution.candidates)} of them",
                change=index,
                candidates=resolution.candidates,
                repair="Name one of the listed Subjects as kind/id",
                field_path=path,
            )
        return resolution

    def declared_kind(self, kind: str) -> SubjectKind | None:
        """The live SubjectKind declaring ``kind`` at the head, if one is accepted."""

        if kind not in self._kinds:
            content = self.instance.blob_at(self.head.git_oid, subject_kind_path(kind))
            declared = (
                None
                if content is None
                else parse_subject_kind(content, path=subject_kind_path(kind))
            )
            self._kinds[kind] = (
                declared if declared is not None and declared.lifecycle.state == "live" else None
            )
        return self._kinds[kind]

    @property
    def key_rules(self) -> KeyRules:
        """The head's SubjectKind identity rules, read per kind as a value names it: what
        a ``key<K>`` or ``key_part<K:p>`` value is checked by, as acceptance checks it."""

        if self._key_rules is None:

            def claim_type_of(predicate: str) -> ClaimType | None:
                info = self.vocabulary.predicates.get(predicate)
                return None if info is None else info.claim_type

            self._key_rules = KeyRules(self.declared_kind, claim_type_of)
        return self._key_rules

    def _single_key(self, kind: str) -> SubjectKind | None:
        """The kind when it has one literal key: ``kind/<text>`` may then read as that key.

        A pair kind is never named by bare key text, even with one part.
        """

        declared = self.declared_kind(kind)
        if declared is None or len(declared.keys) != 1:
            return None
        info = self.vocabulary.predicates.get(declared.keys[0])
        if info is not None and claim_value_kind(info.claim_type.value) == "subject":
            return None
        return declared

    def _key_value(
        self, kind: str, declared: SubjectKind, text: str, *, index: int | None, path: str
    ) -> tuple[str, str]:
        predicate = declared.keys[0]
        info = self.vocabulary.predicates.get(predicate)
        try:
            if info is None:
                raise SubjectKeyInvalid(f"key ClaimType {predicate!r} is not accepted")
            value = canonical_key_value(
                text, info.claim_type, declared.normalizer(predicate), predicate=predicate
            )
        except SubjectKeyInvalid as exc:
            raise _refuse(
                "cruxible.subject.key_invalid",
                f"{kind}/{text}: {exc}",
                change=index,
                field_path=path,
            ) from exc
        assert isinstance(value, str)
        return predicate, value

    def create_by_key(self, kind: str, subject_id: str, *, index: int, path: str) -> str:
        """Plan the Subject ``kind/<text>`` names by key, returning its internal slot key.

        A reference to a Subject that does not exist, by id, alias or key, of a
        kind with a single key is read as "create by key value <text>": the key
        value is the text in its key ClaimType's canonical form, the id its
        rendering, and the key part a Claim backed by the write's ``because``. A
        write never makes a further holder of a ``hint`` kind's key; any other
        unresolved reference refuses with the creation shape in its repair.
        """

        declared = self.declared_kind(kind)
        if declared is None:
            raise _refuse(
                SUBJECT_KIND_UNDECLARED,
                f"no accepted SubjectKind declares {kind}, so no new {kind} Subject can be "
                "created; existing ones stay readable, claimable and retirable",
                change=index,
                repair=undeclared_kind_repair(kind),
                field_path=path,
            )
        if self._single_key(kind) is None:
            shape = write_create_change_shape(kind, declared.keys, minted=declared.minted)
            how = (
                "is minted: core names its Subjects"
                if declared.minted
                else f"is named by its key ({', '.join(declared.keys)}, "
                f"{getattr(declared.identity_rule, 'uniqueness', '')})"
            )
            raise _refuse(
                "cruxible.write.subject_not_found",
                f"{kind}/{subject_id} names no Subject, and {kind} {how}, so a write does not "
                "create one from a reference",
                change=index,
                repair=(
                    _sdk_create_repair(kind, declared.keys, f"{kind}/{subject_id}")
                    if self.request.surface == "sdk"
                    else f"Create it in this write: add the change {shape}"
                    + ("" if declared.minted else " with each key value filled in")
                    + ', and name it {"created": "new"} where this change names '
                    f"{kind}/{subject_id}"
                ),
                field_path=path,
            )
        predicate, value = self._key_value(kind, declared, subject_id, index=index, path=path)
        key: KeyTuple = ((predicate, value),)
        planned = self._planned_keys.get((kind, key_encoding(key)))
        if planned is None:
            planned = self._new_creation(
                index, f"<implicit:{index}>", kind, key, create_new=False, single_text=subject_id
            )
        return planned.slot_path

    def _planned_subject(self, kind: str, text: str, *, index: int, path: str) -> _Bound | None:
        """A pending ordinary holder by key, after live id/alias resolution."""

        declared = self._single_key(kind)
        if declared is None:
            return None
        predicate, value = self._key_value(kind, declared, text, index=index, path=path)
        return self._planned_keys.get((kind, key_encoding(((predicate, value),))))

    def _creatable_kind(self, kind: str, *, index: int, path: str) -> SubjectKind:
        """The live SubjectKind a new ``kind`` Subject is created under, or the refusal."""

        if kind not in self.vocabulary.kinds:
            raise _refuse(
                "cruxible.write.unknown_kind",
                f"no accepted Subject kind is named {kind!r}",
                change=index,
                candidates=nearest(kind, self.vocabulary.kinds),
                repair="Use one of the listed kinds; orient names every kind",
                field_path=path,
            )
        declared = self.declared_kind(kind)
        if declared is None:
            raise _refuse(
                SUBJECT_KIND_UNDECLARED,
                f"no accepted SubjectKind declares {kind}, so no new {kind} Subject can be "
                "created; existing ones stay readable, claimable and retirable",
                change=index,
                repair=undeclared_kind_repair(kind),
                field_path=path,
            )
        return declared

    def _creation_key(
        self, declared: SubjectKind, change: CreateChange, *, index: int
    ) -> tuple[PendingKey, str | None]:
        """The canonical key a keyed ``create`` names, and a one-key text read as an alias.

        A pair's end is named as ``kind/id`` (an id, alias or single key, the
        rule set and add use for a Subject value) or ``{"created": label}``. An
        end this write creates is its creation member until lowering names it
        (``PendingEnd``): the member is unique in the write, so distinct ends
        never share a pending key, and one end named twice is one member.
        """

        kind = declared.subject_kind
        path = f"changes[{index}].key"
        if change.key is None:
            raise _refuse(
                "cruxible.subject.key_missing",
                f"{kind} is named by its key ({', '.join(declared.keys)}), so a create gives it",
                change=index,
                candidates=declared.keys,
                repair=(
                    "Give key: the value for a one-key kind, or each key field as {field: value}"
                ),
                field_path=path,
            )
        given: dict[str, object]
        pending: dict[str, PendingEnd] = {}
        if isinstance(change.key, tuple):
            given = {}
            for ordinal, part in enumerate(change.key):
                given[part.predicate] = self._key_part_value(
                    declared,
                    part,
                    pending,
                    index=index,
                    path=f"{path}[{ordinal}].value",
                )
        elif len(declared.keys) != 1:
            raise _refuse(
                "cruxible.subject.key_invalid",
                f"{kind} is named by {len(declared.keys)} key parts "
                f"({', '.join(declared.keys)}); a bare key value names only a one-key kind",
                change=index,
                candidates=declared.keys,
                repair="Give each key field as {field: value}",
                field_path=path,
            )
        else:
            given = {
                declared.keys[0]: self._key_part_value(
                    declared,
                    CreateKeyPart(predicate=declared.keys[0], value=change.key),
                    pending,
                    index=index,
                    path=path,
                )
            }

        def claim_type_of(predicate: str) -> ClaimType | None:
            info = self.vocabulary.predicates.get(predicate)
            return None if info is None else info.claim_type

        try:
            key = canonical_key(declared, given, claim_type=claim_type_of)
        except SubjectKeyInvalid as exc:
            raise _refuse(
                "cruxible.subject.key_invalid",
                f"{kind}: {exc}",
                change=index,
                candidates=declared.keys,
                field_path=path,
            ) from exc
        raw = (
            change.key[0].value
            if isinstance(change.key, tuple) and len(change.key) == 1
            else change.key
        )
        single = raw if len(declared.keys) == 1 and isinstance(raw, str) and not pending else None
        # An end this write creates holds a stand-in path while the key is
        # canonicalized (its kind checked); the stand-in is then its member.
        found: PendingKey = tuple(
            (predicate, pending.get(predicate, value)) for predicate, value in key
        )
        return found, single

    def _key_part_value(
        self,
        declared: SubjectKind,
        part: CreateKeyPart,
        pending: dict[str, PendingEnd],
        *,
        index: int,
        path: str,
    ) -> object:
        """One create key part's raw value; a pair's end lands on its Subject."""

        # An unknown part is refused by ``canonical_key``, naming the kind's keys.
        predicate = key_predicate(declared, part.predicate) or part.predicate
        info = self.vocabulary.predicates.get(predicate)
        if info is None or claim_value_kind(info.claim_type.value) != "subject":
            if isinstance(part.value, CreatedSubject):
                raise _refuse(
                    "cruxible.write.value_type_mismatch",
                    f"{part.predicate} is a literal key part, so it takes a value, not a "
                    "created Subject",
                    change=index,
                    field_path=path,
                )
            return part.value
        allowed = tuple(subject_value_kinds(info.claim_type.value))
        if isinstance(part.value, CreatedSubject):
            bound = self.bound(part.value.created, index=index, path=path)
            if bound.kind not in allowed:
                raise _refuse(
                    "cruxible.write.value_kind_not_admitted",
                    f"{part.predicate} takes a Subject of kind {', '.join(allowed)}, not "
                    f"{bound.kind!r}",
                    change=index,
                    candidates=allowed,
                    repair=f"Pass a Subject of kind {' or '.join(allowed)}",
                    field_path=path,
                )
            if bound.path is not None:
                return SubjectEnd(path=bound.path)
            assert bound.member is not None
            pending[predicate] = PendingEnd(member=bound.member)
            return SubjectEnd(path=f"subjects/{bound.kind}/pending.json")
        text = subject_reference(part.value) if isinstance(part.value, str) else part.value
        end_kind, _, end_id = text.partition("/") if isinstance(text, str) else ("", "", "")
        if not end_kind or not end_id:
            raise _refuse(
                "cruxible.write.value_type_mismatch",
                f'{part.predicate} takes a Subject as kind/id or {{"created": label}}, not '
                f"{part.value!r}",
                change=index,
                repair=f"Pass a Subject of kind {' or '.join(allowed)} as kind/id",
                field_path=path,
            )
        if end_kind not in allowed:
            raise _refuse(
                "cruxible.write.value_kind_not_admitted",
                f"{part.predicate} takes a Subject of kind {', '.join(allowed)}, not {end_kind!r}",
                change=index,
                candidates=allowed,
                repair=f"Pass a Subject of kind {' or '.join(allowed)}",
                field_path=path,
            )
        resolved = self.resolve_ref(end_kind, end_id, index=index, path=path)
        if resolved.path is not None:
            return SubjectEnd(path=resolved.path)
        planned = self._planned_subject(end_kind, end_id, index=index, path=path)
        if planned is not None:
            if planned.path is not None:
                return SubjectEnd(path=planned.path)
            assert planned.member is not None
            pending[predicate] = PendingEnd(member=planned.member)
            return SubjectEnd(path=f"subjects/{end_kind}/pending.json")
        with self.instance.bind_accepted_projection(self.head) as projection:
            known = subjects_of_kind(projection.typed.connection, end_kind).values()
        raise _refuse(
            "cruxible.write.value_subject_not_found",
            f"{part.predicate} names Subject {text!r}, which does not exist; a key part never "
            "creates the end it names",
            change=index,
            candidates=nearest(str(text), known),
            repair=(
                f"Name an existing {end_kind}, or create it in this write and name it "
                '{"created": "<label>"}'
            ),
            field_path=path,
        )

    def _pending_creation(
        self,
        label: str,
        kind: str,
        key: PendingKey,
        *,
        create_new: bool,
        single_text: str | None = None,
        backing: Mapping[str, Any] | None = None,
    ) -> SubjectCreationAuthoringPayload:
        """A creation whose id core assigns at submission, distinct from every other one.

        A pair's end is a Subject object: the end itself, or the creation member
        of this write that creates it (lowering names ends before their pairs).
        """

        def part_value(value: object) -> SubjectKeyValue | SubjectClaimObject:
            if isinstance(value, SubjectEnd):
                return SubjectClaimObject(address=SemanticAddress.whole_artifact(value.path))
            if isinstance(value, PendingEnd):
                end_kind, _, digest = value.member.removeprefix("SubjectCreation:").rpartition("@")
                return SubjectClaimObject(
                    address=SemanticAddress.subject_creation(end_kind, digest)
                )
            return cast(SubjectKeyValue, single_text if single_text is not None else value)

        parts = tuple(
            SubjectKeyPart(predicate=predicate, value=part_value(value)) for predicate, value in key
        )
        rationale = self.request.because
        payload = SubjectCreationAuthoringPayload(
            subject_kind=kind,
            key=parts,
            rationale=rationale,
            create_new=create_new,
            **(backing or {}),
        )
        # The members already planned, kept as they are planned: one set
        # lookup per creation, never a re-digest of every earlier one.
        if payload.member_identity in self._pending_members:
            # Two creations alike in every field would be one member: the label
            # tells them apart, so each lowers to its own Subject (on one line,
            # within a Claim rationale's length: it backs the key Claims).
            suffix = f" (creates {label})"
            room = _RATIONALE_MAX - len(suffix)
            lead = rationale if len(rationale) <= room else rationale[: room - 1].rstrip() + "…"
            payload = payload.model_copy(update={"rationale": lead + suffix})
        return payload

    def create_change(self, index: int, change: CreateChange) -> _Planned:
        """Create one Subject by its kind and key, or land on the live one holding the key.

        One resolver for every creation route (``IdentityView.resolve_creation``):
        a one-key text an alias of the kind names, else the key's live holders --
        none creates, one is that Subject (``existing``), several refuse. A keyed
        Subject is named by its creation member until lowering assigns the
        complete change set; minted and further-holder ids also need the
        submitted operation.
        """

        prefix = f"changes[{index}]"
        label = change.label
        if label in self.plan.labels:
            raise _refuse(
                "cruxible.write.label_repeated",
                f"changes {self.plan.labels[label].index} and {index} both create {label!r}",
                change=index,
                repair="Give each create change its own label",
                field_path=f"{prefix}.label",
            )
        kind = change.subject_kind
        declared = self._creatable_kind(kind, index=index, path=f"{prefix}.subject_kind")
        backing = self.creation_backing(change, index=index)
        bound: _Bound
        if declared.minted:
            if change.key is not None or change.create_new:
                raise _refuse(
                    "cruxible.subject.key_invalid",
                    f"{kind} is minted: core names its Subjects, so a create gives no key",
                    change=index,
                    repair="Leave key and create_new out",
                    field_path=f"{prefix}.key",
                )
            bound = self._new_creation(index, label, kind, (), create_new=False, backing=backing)
        else:
            bound = self._keyed_creation(index, change, declared, backing=backing)
        self.plan.labels[label] = bound
        if bound.path is not None:
            self._landed_paths.add(bound.path)
        if bound.member is not None:
            self.plan.creation_changes.setdefault(bound.member, index)
        return _Planned(
            index=index,
            op="create",
            outcome={"subject": bound.ref, "resolved": bound.resolved},
            pending_subject=label if bound.path is None else None,
        )

    def _keyed_creation(
        self,
        index: int,
        change: CreateChange,
        declared: SubjectKind,
        *,
        backing: Mapping[str, Any] | None = None,
    ) -> _Bound:
        prefix = f"changes[{index}]"
        label = change.label
        kind = change.subject_kind
        key, single = self._creation_key(declared, change, index=index)
        if change.create_new and declared.unique:
            raise _refuse(
                "cruxible.subject.create_new_refused",
                f"{kind} keys are unique: a key names one Subject, so create_new does not apply",
                change=index,
                repair="Drop create_new: the create then lands on the Subject holding the key",
                field_path=f"{prefix}.create_new",
            )
        final = _final_key(key)
        if final is None:
            # An end this write creates is new, so the pair is: it lands on a
            # sibling create of the same ends, else lowering names it.
            planned_pair = self._planned_keys.get((kind, key_encoding(key)))
            if planned_pair is not None:
                return _Bound(
                    index=index,
                    label=label,
                    kind=kind,
                    path=None,
                    resolved="created",
                    member=planned_pair.member,
                    key=key,
                )
            return self._new_creation(index, label, kind, key, create_new=False, backing=backing)
        with self.identity_view() as view:
            resolution = view.resolve_creation(
                kind, final, single_text=single, create_new=change.create_new
            )
        refs = tuple(f"{kind}/{subject_kind_of(path)[1]}" for path in resolution.holders)
        if resolution.ambiguous:
            raise _refuse(
                "cruxible.subject.key_ambiguous"
                if resolution.via == "key"
                else "cruxible.write.alias_ambiguous",
                key_ambiguous_message(kind, resolution.holders)
                if resolution.via == "key"
                else f"an alias of {kind} spelled as this key names {len(refs)} Subjects",
                change=index,
                candidates=refs,
                repair="Name one of the listed Subjects as kind/id",
                field_path=f"{prefix}.key",
            )
        if resolution.path is not None:
            held = f"{kind}/{subject_kind_of(resolution.path)[1]}"
            if change.expect_new:
                raise _refuse(
                    "cruxible.write.subject_exists",
                    f"{held} already holds this key, and the create expected it new",
                    change=index,
                    candidates=(held,),
                    repair=f"Write about {held}, or drop expect_new to land on it",
                    field_path=f"{prefix}.key",
                )
            return _Bound(
                index=index,
                label=label,
                kind=kind,
                path=resolution.path,
                resolved="existing",
                key=key,
            )
        planned = None if change.create_new else self._planned_keys.get((kind, key_encoding(key)))
        if planned is not None:
            return _Bound(
                index=index,
                label=label,
                kind=kind,
                path=None,
                resolved="created",
                member=planned.member,
                key=key,
            )
        return self._new_creation(
            index,
            label,
            kind,
            key,
            create_new=change.create_new,
            single_text=single,
            backing=backing,
        )

    def _new_creation(
        self,
        index: int,
        label: str,
        kind: str,
        key: PendingKey,
        *,
        create_new: bool,
        single_text: str | None = None,
        backing: Mapping[str, Any] | None = None,
    ) -> _Bound:
        """Keep the member reference; lowering assigns ids over the complete change set."""

        payload = self._pending_creation(
            label, kind, key, create_new=create_new, single_text=single_text, backing=backing
        )
        self.plan.pending[label] = payload
        member = payload.member_identity
        self._pending_members.add(member)
        bound = _Bound(
            index=index,
            label=label,
            kind=kind,
            path=None,
            resolved="created",
            member=member,
            key=key,
        )
        self.plan.labels[label] = bound
        self._pending_paths[bound.slot_path] = bound
        if key and not create_new:
            self._planned_keys[(kind, key_encoding(key))] = bound
        return bound

    def bound(self, label: str, *, index: int, path: str) -> _Bound:
        """The Subject a ``{"created": label}`` reference names: a create change of this write."""

        found = self.plan.labels.get(label)
        if found is None:
            raise _refuse(
                "cruxible.write.label_unknown",
                f"no create change of this write is labelled {label!r}",
                change=index,
                candidates=nearest(label, self.plan.labels),
                repair="Name a label one of this write's create changes gives",
                field_path=path,
            )
        return found

    def resolve_subject(self, subject: str, *, index: int, path: str) -> tuple[str, str, str]:
        kind, _, subject_id = subject.partition("/")
        if kind not in self.vocabulary.kinds:
            raise _refuse(
                "cruxible.write.unknown_kind",
                f"no accepted Subject kind is named {kind!r}",
                change=index,
                candidates=nearest(kind, self.vocabulary.kinds),
                repair="Use one of the listed kinds; orient names every kind",
                field_path=path,
            )
        resolved = self.resolve_ref(kind, subject_id, index=index, path=path)
        if resolved.path is not None:
            return kind, subject_kind_of(resolved.path)[1], resolved.path
        planned = self._planned_subject(kind, subject_id, index=index, path=path)
        if planned is not None:
            return kind, subject_id, planned.slot_path
        # Names no Subject: key text as written (any case or spacing) is no id, and
        # its path names nothing; create_by_key reads the text as the key.
        return kind, subject_id, f"subjects/{kind}/{subject_id}.json"

    def resolve_field(self, kind: str, name: str, *, index: int, path: str) -> PredicateInfo:
        descriptor = self.vocabulary.descriptor(name)
        if descriptor is not None:
            return descriptor
        applicable = {kind: {info.predicate: info for info in self.vocabulary.predicates_of(kind)}}
        found = resolve_field_in(name, applicable)
        if len(found) == 1:
            return self.vocabulary.predicates[found[0]]
        shown = [self.vocabulary.field_name(info, (kind,)) for info in applicable[kind].values()]
        if found:
            raise _refuse(
                "cruxible.write.ambiguous_field",
                f"{name!r} names more than one field of {kind}",
                change=index,
                candidates=found,
                repair="Name the predicate in full",
                field_path=path,
            )
        message = (
            f"predicate {name!r} does not apply to {kind}"
            if name in self.vocabulary.predicates
            else f"{kind} has no field {name!r}"
        )
        raise _refuse(
            "cruxible.write.unknown_field",
            message,
            change=index,
            candidates=nearest(name, (*shown, *applicable[kind])),
            repair=(
                f"Use a field of {kind}; {_render_orient_kind(self.request.surface, kind)} "
                "lists them"
            ),
            field_path=path,
        )

    def field_name(self, info: PredicateInfo, kind: str) -> str:
        return self.vocabulary.field_name(info, (kind,))

    def based_on(
        self,
        names: tuple[str, ...],
        *,
        index: int,
        writers: Mapping[tuple[str, str], Sequence[_Planned]],
    ) -> tuple[_PinTarget, ...]:
        """``based_on`` as what it pins: Claim ids, changes of this write, and key Claims.

        A shorthand (``kind/id#field``, or ``label#field`` for a Subject a
        create change labels) names its slot's one Claim as this write leaves
        it: the live Claims at the head, less any this write retires or revises,
        plus the Claim each set or add of this write puts there (a revision
        keeps its id; a new Claim is named by its change until lowering mints
        its id), plus the key Claim a creation of this write states (named by
        its creation member and predicate until the operation names its id). A
        Subject this write creates is named by its label or by the id its key
        determines. None refuses ``based_on_not_found`` and several refuse
        ``based_on_ambiguous`` naming each, so a pin never guesses; the slot the
        change itself writes refuses ``based_on_self``. A Claim named several
        ways is pinned once. Cost: one slot read per shorthand.
        """

        path = f"changes[{index}].based_on"
        resolved: set[str] = set()
        siblings: set[int] = set()
        keys: set[_KeyPin] = set()
        for name in names:
            created = based_on_created_slot(name)
            slot = None if created is not None else based_on_slot(name)
            if created is None and slot is None:
                resolved.add(
                    self._resolve_claim_prefix(
                        name,
                        index=index,
                        path=path,
                        not_found_code="cruxible.write.based_on_not_found",
                        ambiguous_code="cruxible.write.based_on_ambiguous",
                    )
                )
                continue
            landing: _Bound | None
            if created is not None:
                label, written_field = created
                landing = self.bound(label, index=index, path=path)
                kind, subject_path_value = landing.kind, landing.slot_path
                owner = landing.ref or f"{{created: {label}}}"
            else:
                assert slot is not None
                owner, written_field = slot
                kind, _subject_id, subject_path_value = self.resolve_subject(
                    owner, index=index, path=path
                )
                landing = self._pending_paths.get(subject_path_value)
                if landing is None and not self.subject_exists(subject_path_value):
                    # A Subject this write creates, named by the id its key
                    # determines (a pair of live ends, say).
                    landing = self._assigned_pending().get(subject_path_value)
                    if landing is None:
                        raise _refuse(
                            "cruxible.write.subject_not_found",
                            f"{owner} names no accepted Subject and none this write creates, "
                            f"so {name} names no Claim",
                            change=index,
                            repair="Name a Subject as kind/id; orient and query list them",
                            field_path=path,
                        )
                    subject_path_value = landing.slot_path
            pending = landing is not None and landing.path is None
            info = self.resolve_field(kind, written_field, index=index, path=path)
            field_name = self.field_name(info, kind)
            shown = (
                f"{owner} {field_name}"
                if pending
                else (
                    f"{subject_path_value.removeprefix('subjects/').removesuffix('.json')} "
                    f"{field_name}"
                )
            )
            here = tuple(writers.get((subject_path_value, info.predicate), ()))
            if any(item.index == index for item in here):
                raise _refuse(
                    "cruxible.authoring.based_on_self",
                    f"{name} names {shown}, which change {index} itself writes; a Claim "
                    "cannot rest on itself",
                    change=index,
                    repair="Name the Claims this value was judged from, not the one it writes",
                    field_path=path,
                )
            revised = {item.revises for item in here if item.revises is not None}
            retiring = self._retiring()
            at_head = (
                ()
                if pending
                else tuple(
                    claim
                    for claim in self.slot_pin(subject_path_value, info.predicate).live
                    if claim not in retiring and claim not in revised
                )
            )
            # Creating a keyed Subject writes one key Claim per key part; a
            # change restating that key is subsumed by the creation, so it adds
            # no second Claim to the slot.
            stated: tuple[_KeyPin, ...] = (
                (_KeyPin(landing.member, info.predicate),)
                if pending
                and landing is not None
                and landing.member is not None
                and info.predicate in {predicate for predicate, _value in landing.key}
                else ()
            )
            found: list[_PinTarget] = [
                *at_head,
                *stated,
                *(item.revises if item.revises is not None else item.index for item in here),
            ]
            if not found:
                raise _refuse(
                    "cruxible.write.based_on_not_found",
                    f"{shown} holds no live Claim to rest on (at the write's base, "
                    "less any this write retires, plus any it writes)",
                    change=index,
                    repair=(
                        f"Name a field that holds a value, or set {field_name} in this write"
                        if pending
                        else "Name a field that holds a value; "
                        f"{_render_get(self.request.surface, owner)} lists its Claims"
                    ),
                    field_path=path,
                )
            if len(found) > 1:
                raise _refuse(
                    "cruxible.write.based_on_ambiguous",
                    f"{shown} holds {len(found)} live Claims after this write; based_on names one",
                    change=index,
                    candidates=tuple(
                        item
                        if isinstance(item, str)
                        else f"changes[{item}]"
                        if isinstance(item, int)
                        else f"{owner}#{field_name}"
                        for item in found
                    ),
                    repair=(
                        "Name the Claim it rests on by ID (one of the listed CLM-...), "
                        "or leave one value in that field"
                    ),
                    field_path=path,
                )
            target = found[0]
            if isinstance(target, str):
                resolved.add(target)
            elif isinstance(target, int):
                siblings.add(target)
            else:
                keys.add(target)
        return (*sorted(resolved, key=str.encode), *sorted(siblings), *sorted(keys))

    def _assigned_pending(self) -> dict[str, _Bound]:
        """The Subjects this write creates, by the path their key alone determines.

        Computed once per write, and only when a ``based_on`` names a Subject
        neither accepted nor planned by that spelling: the shared assignment
        over this write's creations, less the ids its operation assigns
        (minted ones and further holders), which no writer can spell yet.
        Cost: one assignment over this write's creations.
        """

        if self._assigned is None:
            self._assigned = {}
            if self.plan.pending:
                try:
                    paths = subject_creation_paths(
                        self.instance,
                        operation=_UNASSIGNED_OPERATION,
                        base=self.head,
                        base_tree=self.head_tree(),
                        members=tuple(self.plan.pending.values()),
                        include_operation_dependent=False,
                    )
                except AuthoringLoweringError:
                    # Lowering reports the creation's own refusal; no pin resolves here.
                    paths = {}
                for member, (assigned, reused) in paths.items():
                    bound = self._pending_paths.get(f"pending:{member}")
                    if bound is not None and not reused:
                        self._assigned[assigned] = bound
        return self._assigned

    def resolve_based_on(self) -> None:
        """Resolve every change's ``based_on`` once all of this write's changes are planned.

        A shorthand may name a slot a later change of this write fills, so pins
        resolve after planning, against what the whole write leaves. A cycle of
        pins among this write's own Claims refuses ``based_on_cycle``: each would
        have to be staged before the other. Cost: linear in this write's changes.
        """

        claims = [
            item
            for item in self.plan.changes
            if isinstance(item.member, ClaimAuthoringPayload) and item.slot is not None
        ]
        writers: dict[tuple[str, str], list[_Planned]] = {}
        revised_by: dict[str, int] = {}
        for item in claims:
            if item.op in ("set", "add"):
                assert item.slot is not None
                writers.setdefault(item.slot, []).append(item)
            if item.revises is not None:
                revised_by[item.revises] = item.index
        edges: dict[int, set[int]] = {}
        for item in claims:
            change = item.change
            if change is None or change.based_on is None:
                continue
            targets = self.based_on(change.based_on, index=item.index, writers=writers)
            item.based_on_targets = targets
            ids = tuple(target for target in targets if isinstance(target, str))
            assert isinstance(item.member, ClaimAuthoringPayload)
            item.member = item.member.model_copy(update={"based_on": ids})
            item.outcome["based_on"] = ids
            edges[item.index] = {target for target in targets if isinstance(target, int)} | {
                revised_by[target]
                for target in targets
                if isinstance(target, str) and target in revised_by
            }
            edges[item.index].discard(item.index)
        cycle = _first_cycle(edges)
        if cycle:
            raise _refuse(
                "cruxible.write.based_on_cycle",
                "changes "
                + ", ".join(str(index) for index in cycle)
                + " rest on each other's Claims in a cycle (based_on)",
                change=cycle[0],
                candidates=tuple(f"changes[{index}]" for index in cycle),
                repair="Drop one of these based_on pins so the Claims rest on each other one way",
                field_path=f"changes[{cycle[0]}].based_on",
            )

    def role(
        self,
        claim_type: ClaimType,
        requested: str | None,
        *,
        index: int,
        field_name: str,
    ) -> ClaimRole:
        permitted = tuple(
            role
            for role in active_claim_roles(claim_type.permitted_roles)
            if role in _AUTHORABLE_ROLES
        )
        if requested is not None:
            if requested not in permitted:
                raise _refuse(
                    "cruxible.write.role_not_permitted",
                    f"{field_name} does not permit role {requested!r}",
                    change=index,
                    candidates=permitted,
                    repair=f"Use one of: {', '.join(permitted)}",
                    field_path=f"changes[{index}].role",
                )
            return cast(ClaimRole, requested)
        default = active_claim_role(claim_type.default_role)
        if default is not None and default in permitted:
            return default
        if len(permitted) == 1:
            return permitted[0]
        raise _refuse(
            "cruxible.write.role_required",
            f"{field_name} permits {len(permitted)} roles and declares no default_role, "
            "so the role is not implied",
            change=index,
            candidates=permitted,
            repair=(
                f"Pass role as one of: {', '.join(permitted)}; or declare default_role on "
                "the ClaimType"
            ),
            field_path=f"changes[{index}].role",
        )

    # -- values ------------------------------------------------------------------

    def literal(
        self,
        info: PredicateInfo,
        value: object,
        *,
        index: int,
        field_name: str,
        path: str | None = None,
    ) -> LiteralClaimObject:
        path = path or f"changes[{index}].value"
        is_list_field = isinstance(info.claim_type.value, ListType)
        if is_list_field and isinstance(value, str) and self.request.surface == "cli":
            # Schema-aware JSON array parsing for CLI set/add/expect: ONLY when the
            # target ClaimType is a collection, so ordinary string fields preserve
            # values starting with "[" verbatim.
            try:
                parsed = json.loads(value)
            except json.JSONDecodeError:
                parsed = None
            if isinstance(parsed, list):
                value = parsed
        if isinstance(value, list) and not is_list_field:
            scalar_expected = info.value_type if info.value_type != "json" else "value"
            scalar_violated = claim_literal_detail(value, info.claim_type.value, "type_mismatch")
            raise _refuse(
                "cruxible.write.value_type_mismatch",
                f"{_brief(value)} is not a valid {scalar_expected} for {field_name}: "
                f"{scalar_violated}",
                change=index,
                repair=f"Pass a single {scalar_expected} value, not a list ({scalar_violated})",
                field_path=path,
            )
        value = coerce_text_spelling(value, info.value_type)
        fractional = isinstance(value, float) and not value.is_integer()
        if fractional or (
            isinstance(value, str)
            and info.value_type in ("integer", "decimal")
            and _DECIMAL_TEXT.fullmatch(value)
        ):
            # Accepted values are canonical JSON, which holds integers only: a
            # number field is integer-valued, whatever its schema spells.
            raise _refuse(
                "cruxible.write.value_type_mismatch",
                f"{value!r} is not an integer, and accepted values hold integers only",
                change=index,
                repair=(
                    "Pass an integer: a number field counts in a scaled unit (cents, "
                    "millimetres), or takes the decimal as text when its schema is a string "
                    "with a pattern"
                ),
                field_path=path,
            )
        if isinstance(value, float):
            value = int(value)
        form = effective_canonical_form(info.claim_type)
        if form:
            # Stored in the declared canonical form, and checked in it: an enum
            # member is matched after canonicalization.
            try:
                value = canonicalize_literal(value, form)
            except CanonicalFormDidNotConverge as exc:
                raise _refuse(
                    "cruxible.write.value_type_mismatch",
                    str(exc),
                    change=index,
                    repair="Pass a value the field's canonical form settles",
                    field_path=path,
                ) from exc
        if info.key_normalizer is not None and isinstance(value, str):
            # A key part is stored in its SubjectKind's canonical value (R12).
            try:
                value = canonical_key_value(
                    value, info.claim_type, info.key_normalizer, predicate=info.predicate
                )
            except SubjectKeyInvalid as exc:
                raise _refuse(
                    "cruxible.subject.key_invalid",
                    str(exc),
                    change=index,
                    repair="Pass a value that is a key of this field's kind",
                    field_path=path,
                ) from exc
        if info.members:
            if value not in info.members:
                spelled = ", ".join(info.members)
                raise _refuse(
                    "cruxible.write.value_not_member",
                    f"{value!r} is not a member of {field_name}; its members are: {spelled}",
                    change=index,
                    candidates=nearest(str(value), info.members) or info.members,
                    repair=f"Use one of: {spelled}",
                    field_path=path,
                )
        violated = claim_literal_problem(value, info.claim_type.value, keys=self.key_rules)
        if violated is not None:
            violated = claim_literal_detail(value, info.claim_type.value, violated)
            expected = (
                "list"
                if is_list_field
                else info.value_type
                if info.value_type != "json"
                else "value"
            )
            repair = (
                f'Pass a JSON array (for example \'["a", "b"]\') that the field\'s schema admits '
                f"({violated})"
                if is_list_field and self.request.surface == "cli" and isinstance(value, str)
                else f"Pass a {expected} that the field's schema admits ({violated})"
            )
            raise _refuse(
                "cruxible.write.value_type_mismatch",
                f"{_brief(value)} is not a valid {expected} for {field_name}: {violated}",
                change=index,
                repair=repair,
                field_path=path,
            )
        try:
            return LiteralClaimObject(value=value)
        except (CanonicalEncodingError, ValueError) as exc:
            raise _refuse(
                "cruxible.write.value_type_mismatch",
                f"{value!r} cannot be stored: {exc}",
                change=index,
                field_path=path,
            ) from exc

    def subject_value(
        self,
        info: PredicateInfo,
        value: object,
        *,
        index: int,
        field_name: str,
        added: Mapping[str, SubjectShell],
    ) -> tuple[SubjectClaimObject, str | None]:
        path = f"changes[{index}].value"
        allowed = tuple(subject_value_kinds(info.claim_type.value))
        if isinstance(value, CreatedSubject):
            bound = self.bound(value.created, index=index, path=path)
            if not admits_object_subject(info.claim_type.predicate, allowed, bound.kind):
                raise _refuse(
                    "cruxible.write.value_kind_not_admitted",
                    f"{field_name} takes a Subject of kind {', '.join(allowed)}, not "
                    f"{bound.kind!r}",
                    change=index,
                    candidates=allowed,
                    repair=f"Pass a Subject of kind {' or '.join(allowed)}",
                    field_path=path,
                )
            return SubjectClaimObject(address=bound.address), bound.ref
        value = subject_reference(value)
        kind, _, subject_id = str(value).partition("/") if isinstance(value, str) else ("", "", "")
        if not kind or not subject_id:
            raise _refuse(
                "cruxible.write.value_type_mismatch",
                f"{field_name} takes a Subject as kind/id, not {value!r}",
                change=index,
                repair=f"Pass a Subject of kind {' or '.join(allowed)} as kind/id",
                field_path=path,
            )
        if not admits_object_subject(info.claim_type.predicate, allowed, kind):
            raise _refuse(
                "cruxible.write.value_kind_not_admitted",
                f"{field_name} takes a Subject of kind {', '.join(allowed)}, not {kind!r}",
                change=index,
                candidates=allowed,
                repair=f"Pass a Subject of kind {' or '.join(allowed)}",
                field_path=path,
            )
        resolved = self.resolve_ref(kind, subject_id, index=index, path=path)
        if resolved.via in {"alias", "key"} and resolved.path is not None:
            assert resolved.ref is not None
            value, subject_id = resolved.ref, resolved.ref.partition("/")[2]
        planned = (
            self._planned_subject(kind, subject_id, index=index, path=path)
            if resolved.path is None
            else None
        )
        if planned is not None:
            return SubjectClaimObject(address=planned.address), planned.ref
        try:
            target = subject_path(kind, subject_id)
        except (CruxibleError, ValueError) as exc:
            raise _refuse(
                "cruxible.write.value_type_mismatch",
                f"{value!r} is not a Subject reference: {exc}",
                change=index,
                field_path=path,
            ) from exc
        if not self.subject_exists(target) and target not in added:
            with self.instance.bind_accepted_projection(self.head) as projection:
                known = subjects_of_kind(projection.typed.connection, kind).values()
            raise _refuse(
                "cruxible.write.value_subject_not_found",
                f"{field_name} names Subject {value!r}, which does not exist; a value "
                "never creates the Subject it names",
                change=index,
                candidates=nearest(str(value), known),
                repair=f"Name an existing {kind}, or set a field of {value} first to add it",
                field_path=path,
            )
        return SubjectClaimObject(address=SemanticAddress.whole_artifact(target)), str(value)

    def none_value(
        self,
        info: PredicateInfo,
        value: NoneValue,
        *,
        index: int,
        field_name: str,
    ) -> AuthoringNoneClaimObject:
        """The inverse Claim object a none names, in the unit its ClaimType's inverse keys.

        ``{"none": null}`` is a one-valued field's whole slot; ``{"none": KEY}``
        is a many-valued field's object (``object``) or the key value an
        object Subject holds (``object_key``).
        """

        path = f"changes[{index}].value"
        claim_type = info.claim_type
        inverse = claim_type.inverse
        if inverse is None:
            raise _refuse(
                "cruxible.write.inverse_undeclared",
                f"{field_name} ({claim_type.predicate}) declares no inverse, so a write cannot "
                "state that it holds none",
                change=index,
                repair=(
                    f"Declare `inverse` on ClaimType {claim_type.predicate} (its "
                    "key and evidence_rules) through `cruxible write` (or `cruxible vocabulary "
                    "apply`); or retire the values that no longer hold"
                ),
                field_path=path,
            )
        key = inverse.key
        if isinstance(key, ClaimInverseObjectKey | ClaimInverseObjectKeyPart):
            if value.none is None:
                raise _refuse(
                    "cruxible.write.none_needs_key",
                    f"{field_name} holds many values, so a none names the one it does not hold",
                    change=index,
                    repair=(
                        'Pass {"none": KEY}: '
                        + (
                            f"a value of {key.predicate} the object Subject would hold"
                            if isinstance(key, ClaimInverseObjectKeyPart)
                            else "the value (a Subject as kind/id) the field does not hold"
                        )
                    ),
                    field_path=f"{path}.none",
                )
            if isinstance(key, ClaimInverseObjectKeyPart):
                key_info = self.vocabulary.predicates.get(key.predicate)
                if key_info is None:
                    raise _refuse(
                        "cruxible.write.inverse_undeclared",
                        f"{field_name}'s inverse is keyed by {key.predicate}, which is not a "
                        "live field",
                        change=index,
                        field_path=path,
                    )
                return AuthoringNoneClaimObject(
                    of=self.literal(
                        key_info,
                        value.none,
                        index=index,
                        field_name=self.field_name(key_info, key_info.subject_kinds[0])
                        if key_info.subject_kinds
                        else key.predicate,
                        path=f"{path}.none",
                    )
                )
            if claim_value_kind(claim_type.value) == "subject":
                of, _shown = self.subject_value(
                    info, value.none, index=index, field_name=field_name, added={}
                )
                if of.address.selector.scheme != "artifact-v1":
                    raise _refuse(
                        "cruxible.write.value_subject_not_found",
                        f"a none of {field_name} names an existing Subject, not one this "
                        "write creates",
                        change=index,
                        repair="Name an accepted Subject as kind/id",
                        field_path=f"{path}.none",
                    )
                return AuthoringNoneClaimObject(of=of)
            return AuthoringNoneClaimObject(
                of=self.literal(
                    info, value.none, index=index, field_name=field_name, path=f"{path}.none"
                )
            )
        if value.none is not None:
            raise _refuse(
                "cruxible.write.none_key_not_admitted",
                f"{field_name} holds one value, so its none covers the whole field",
                change=index,
                repair='Pass {"none": null}',
                field_path=f"{path}.none",
            )
        return AuthoringNoneClaimObject()

    def none_evidence(self, info: PredicateInfo, *, index: int, field_name: str, unit: str) -> None:
        """Refuse a none backed only by own words, unless an inverse rule admits them.

        Only evidence one of the inverse's ``evidence_rules`` admits establishes
        that a unit holds nothing; a writer's own words (``because``, self
        evidence) are admitted only when such a rule names their contract.
        """

        claim_type = info.claim_type
        assert claim_type.inverse is not None
        rules = tuple(
            rule
            for rule in claim_type.evidence_admission_policy.rules
            if rule.rule_id in claim_type.inverse.evidence_rules
        )
        restricted = claim_type.model_copy(
            update={
                "evidence_admission_policy": claim_type.evidence_admission_policy.model_copy(
                    update={"rules": rules}
                )
            }
        )
        with self.instance.bind_accepted_projection(self.head) as projection:
            admitted = CaptureContractNames(
                self.instance, self.head, connection=projection.typed.connection
            ).admitted(restricted)
        if _OWN_WORDS_CONTRACTS & set(admitted):
            return
        shown = tuple(public_name(name) for name in admitted)
        raise _refuse(
            "cruxible.write.none_needs_evidence",
            f"a none says {field_name} holds {unit}, which only evidence can establish; "
            "your own words cannot back it",
            change=index,
            candidates=shown,
            repair=(
                f"Cite a Capture under {' or '.join(shown) or 'a contract its inverse rules admit'}"
                ": contract evidence naming it (--evidence-contract), a Capture handle "
                "(--capture), or file evidence (--evidence-file PATH#ANCHOR)"
            ),
            field_path=f"changes[{index}].evidence",
        )

    # -- evidence ----------------------------------------------------------------

    def _creation_evidence_item(
        self,
        evidence: Evidence,
        *,
        index: int,
        path: str,
    ) -> tuple[Any, WorkingSelectionObservation | None]:
        """Resolve one CreateChange evidence item to (source, located_at)."""

        if isinstance(evidence, ContractEvidence):
            raise _refuse(
                "cruxible.write.create_contract_evidence",
                "contract evidence finds a Capture by the Subject it is about, and this "
                "Subject does not exist until the write lands",
                change=index,
                repair="Cite the Capture by its handle (--capture CAP-...), or a section or file",
                field_path=f"{path}.contract",
            )
        if isinstance(evidence, CaptureEvidence):
            digest = (
                evidence.capture
                if evidence.capture.startswith("sha256:")
                else self.capture_by_handle(evidence.capture, index=index, path=f"{path}.capture")
            )
            return ExistingCaptureCitationSource(capture_digest=digest), None
        if isinstance(evidence, SelfEvidence):
            body = evidence.self.encode("utf-8")
            return SelfSourceBody(content_base64=base64.b64encode(body).decode("ascii")), None
        if isinstance(evidence, SnapshotEvidence):
            return self._observed_snapshot(evidence, index=index), None
        observation = self._observed(evidence, index=index)
        if isinstance(evidence, SectionEvidence) and evidence.own_words:
            # Located own words, as a set's: one Capture sourced at the section.
            return SelfSourceBody(content_base64=observation.selected_content_base64), observation
        return observation, None

    def creation_backing(self, change: CreateChange, *, index: int) -> dict[str, Any]:
        """What a create's key Claims cite, and their role: the creation member's fields.

        Evidence reads as a set's does -- a section this write appends is the
        author's own words, an existing section or file is a working selection, a
        Capture is cited by handle or digest -- but no evidence requirement
        applies: the creation covers its key Claims (lowering), so a key Claim
        never refuses for what it cites. Contract evidence names a Capture by the
        Subject it is about, which a new Subject is not yet, so it refuses.
        """

        backing: dict[str, Any] = {} if change.role is None else {"role": change.role}
        evidence = change.evidence
        path = f"changes[{index}].evidence"
        if evidence is None:
            return backing
        if isinstance(evidence, tuple):
            own_words: tuple[SelfSourceBody, WorkingSelectionObservation] | None = None
            independent: list[Any] = []
            for item_idx, item in enumerate(evidence):
                item_source, item_located = self._creation_evidence_item(
                    item, index=index, path=f"{path}[{item_idx}]"
                )
                if isinstance(item_source, SelfSourceBody) and item_located is not None:
                    own_words = (item_source, item_located)
                else:
                    independent.append(item_source)
            if own_words is not None:
                result: dict[str, Any] = {
                    **backing,
                    "source": own_words[0],
                    "located_at": own_words[1],
                }
                if independent:
                    result["additional_sources"] = tuple(independent)
                return result
            result = {
                **backing,
                "source": independent[0],
                "citation_role": "evidence",
            }
            if len(independent) > 1:
                result["additional_sources"] = tuple(independent[1:])
            return result
        item_source, item_located = self._creation_evidence_item(evidence, index=index, path=path)
        if isinstance(item_source, SelfSourceBody):
            return (
                {**backing, "source": item_source, "located_at": item_located}
                if item_located is not None
                else {**backing, "source": item_source}
            )
        return {**backing, "source": item_source, "citation_role": "evidence"}

    def _plan_definitions(self) -> None:
        """Lower ``request.definitions`` and overlay new/succeeded kinds and ClaimTypes.

        Strictly O(len(request.definitions)): overlays only the definitions this
        write carries onto the planner's vocabulary, ``_kinds`` cache, and
        candidate tree view so sibling ``changes`` can reference brand-new
        SubjectKinds and ClaimTypes inside the exact same atomic proposal.
        """
        if not self.request.definitions:
            if self.request.authoring_origins:
                raise _refuse(
                    "cruxible.authoring.invalid_authoring_origins",
                    (
                        "authoring_origins cannot be supplied when no definitions are included "
                        "in the write"
                    ),
                    field_path="$.authoring_origins",
                    repair=(
                        "Omit authoring_origins or include the matching ClaimType/SubjectKind "
                        "definitions."
                    ),
                )
            return
        from cruxible_client.contracts.authoring.inputs import (
            AuthoringInputError,
            ChangeSetInput,
            lower_authoring_input,
        )
        from cruxible_client.contracts.authoring.models import (
            ClaimTypeAuthoringPayload,
            ClaimTypeSuccessionMember,
            SubjectKindAuthoringPayload,
        )
        from cruxible_client.contracts.builtin_claim_types import concrete_subject_kinds
        from cruxible_client.contracts.claim_types import (
            claim_type_digest,
            claim_type_path,
            render_claim_type,
        )
        from cruxible_client.contracts.shapes import subject_value_kinds
        from cruxible_client.contracts.subject_kinds import (
            SubjectKindKeys,
            SubjectKindMinted,
            render_subject_kind,
            subject_kind_digest,
        )
        from cruxible_core.indexes.subject_identity import key_normalizer_of
        from cruxible_core.service.discovery.query_vocabulary import value_type_of

        try:
            lowered_set = lower_authoring_input(
                ChangeSetInput(kind="change_set", members=self.request.definitions)
            )
        except (AuthoringInputError, ValueError) as exc:
            raise _refuse(
                "cruxible.write.invalid_definition",
                str(exc),
                field_path="$.definitions",
                repair="Fix the invalid definition member in definitions",
            ) from exc
        assert isinstance(lowered_set, ChangeSetAuthoringPayload)
        from cruxible_client.contracts.errors import FormatError

        try:
            checked_paths = automation_definition_paths(lowered_set.members)
        except FormatError as exc:
            code = getattr(exc, "error_code", None)
            repair_line = getattr(exc, "repair_line", None)
            raise _refuse(
                code if isinstance(code, str) and code else "cruxible.write.invalid_definition",
                str(exc),
                field_path="$.definitions",
                repair=(
                    str(repair_line)
                    if isinstance(repair_line, str) and repair_line
                    else "Fix the invalid definition member in definitions"
                ),
            ) from exc
        if checked_paths:
            self.plan.automation_definition_paths.extend(checked_paths)
            from cruxible_client.contracts.authoring.models import ProcedureAuthoringPayload
            from cruxible_client.contracts.procedures.artifacts import procedure_path

            for member in lowered_set.members:
                if isinstance(member, ProcedureAuthoringPayload):
                    name_and_field = _procedure_member_name_and_field(member)
                    if name_and_field is not None:
                        pname, _field = name_and_field
                        if (
                            self.instance.blob_at(self.read_at.git_oid, procedure_path(pname))
                            is not None
                        ):
                            self.plan.existing_procedure_names.add(pname)
            if self.read_at.git_oid != self.head.git_oid:
                moved = automation_definition_moved(
                    self.instance,
                    read_at=self.read_at,
                    head=self.head,
                    paths=checked_paths,
                    read_seq=self.read_sequence(),
                )
                if moved is not None:
                    label, seq, actor = moved
                    raise _refuse(
                        "cruxible.write.slot_changed",
                        f"{label} changed after your read: revised in generation {seq} by {actor}",
                        field_path="$.definitions",
                        repair="Re-read the definition and rebuild against the new head",
                    )
        from cruxible_client.contracts.authoring.models import ProviderCodeAuthoringPayload

        if any(isinstance(member, ProviderCodeAuthoringPayload) for member in lowered_set.members):
            self.plan.has_provider_code = True
        self.plan.definition_members.extend(lowered_set.members)
        self._collect_definition_authoring_origins(lowered_set.members)

        predicates = dict(self.vocabulary.predicates)
        kinds = set(self.vocabulary.kinds)
        touched_predicates: set[str] = set()
        touched_kinds: set[str] = set()

        for member in lowered_set.members:
            if isinstance(member, (ClaimTypeAuthoringPayload, ClaimTypeSuccessionMember)):
                ct = (
                    member.claim_type
                    if isinstance(member, ClaimTypeAuthoringPayload)
                    else member.successor
                )
                path = claim_type_path(ct.predicate)
                self._definition_tree_overlay[path] = render_claim_type(ct)
                if ct.lifecycle.state == "live":
                    value_type, enum_members = value_type_of(ct)
                    predicates[ct.predicate] = PredicateInfo(
                        predicate=ct.predicate,
                        claim_type=ct,
                        claim_type_digest=claim_type_digest(ct).tagged,
                        value_type=value_type,
                        members=enum_members,
                        cardinality=ct.cardinality,
                        subject_kinds=tuple(ct.allowed_subject_kinds),
                        object_kinds=tuple(subject_value_kinds(ct.value)),
                    )
                    kinds.update(concrete_subject_kinds(ct.allowed_subject_kinds))
                    kinds.update(subject_value_kinds(ct.value))
                    touched_predicates.add(ct.predicate)
                else:
                    predicates.pop(ct.predicate, None)
            elif isinstance(member, SubjectKindAuthoringPayload):
                sk_path = subject_kind_path(member.name)
                prev_raw = self.instance.blob_at(self.head.git_oid, sk_path)
                prev = None if prev_raw is None else parse_subject_kind(prev_raw, path=sk_path)
                rule: SubjectKindKeys | SubjectKindMinted = (
                    SubjectKindMinted()
                    if member.minted
                    else SubjectKindKeys(
                        parts=member.key_rules(),
                        uniqueness=member.uniqueness or "unique",
                    )
                )
                declared = SubjectKind(
                    identity=ArtifactIdentity(kind="SubjectKind", name=member.name),
                    description=member.description,
                    identity_rule=rule,
                    lifecycle=ArtifactLifecycle(
                        state="retired" if member.retire else "live",
                        predecessor_digest=(
                            None if prev is None else subject_kind_digest(prev).tagged
                        ),
                    ),
                )
                self._definition_tree_overlay[sk_path] = render_subject_kind(declared)
                if declared.lifecycle.state == "live":
                    self._kinds[member.name] = declared
                    kinds.add(member.name)
                    touched_kinds.add(member.name)
                    touched_predicates.update(declared.keys)
                else:
                    self._kinds[member.name] = None

        if touched_predicates or touched_kinds:
            for pred in touched_predicates:
                info = predicates.get(pred)
                if info is not None:
                    norm = key_normalizer_of(info.claim_type, self.declared_kind)
                    if norm != info.key_normalizer:
                        predicates[pred] = replace(info, key_normalizer=norm)
            self.vocabulary = QueryVocabulary(
                predicates=MappingProxyType(predicates),
                kinds=tuple(sorted(kinds)),
                kind_keys=self.vocabulary.kind_keys,
            )

    def _collect_definition_authoring_origins(self, lowered_members: Sequence[Any]) -> None:
        """Validate submitted authoring origins and derive baselines for all definitions."""
        from cruxible_client.contracts.authoring.models import (
            ClaimTypeAuthoringPayload,
            ClaimTypeSuccessionMember,
            LineAuthoringPayload,
            ProcedureAuthoringPayload,
            ProcedureMandateAuthoringPayload,
            ProviderCodeAuthoringPayload,
            SubjectKindAuthoringPayload,
        )
        from cruxible_client.contracts.claim_type_inputs import (
            ValueOrigin,
            infer_claim_type_baseline_attribution,
            infer_subject_kind_baseline_attribution,
            validate_claim_type_authoring_origins,
            validate_subject_kind_authoring_origins,
        )
        from cruxible_client.contracts.claim_types import claim_type_path, parse_claim_type
        from cruxible_client.contracts.procedure_mandates import procedure_mandate_path
        from cruxible_client.contracts.procedures.artifacts import procedure_path
        from cruxible_client.contracts.procedures.line_specs import line_spec_path
        from cruxible_client.contracts.subject_kinds import (
            SubjectKindKeys,
            SubjectKindMinted,
            subject_kind_digest,
        )

        submitted = self.request.authoring_origins
        collected: dict[str, dict[str, ValueOrigin]] = {}
        valid_paths: set[str] = set()
        valid_origin_values: frozenset[str] = frozenset(
            {"explicit", "defaulted", "inferred", "inherited"}
        )

        def _accept_generic_origins(target_path: str) -> None:
            valid_paths.add(target_path)
            if target_path not in submitted:
                return
            raw_map = submitted[target_path]
            checked: dict[str, ValueOrigin] = {}
            for field_name, origin in raw_map.items():
                if origin not in valid_origin_values:
                    raise _refuse(
                        "cruxible.authoring.invalid_authoring_origins",
                        f"Invalid authoring origin {origin!r} for {target_path}:{field_name}",
                        field_path=f"$.authoring_origins[{target_path!r}][{field_name!r}]",
                        repair=("Use one of 'explicit', 'defaulted', 'inferred', or 'inherited'."),
                    )
                checked[field_name] = origin
            if checked:
                collected[target_path] = checked

        for member in lowered_members:
            if isinstance(member, (ClaimTypeAuthoringPayload, ClaimTypeSuccessionMember)):
                ct = (
                    member.claim_type
                    if isinstance(member, ClaimTypeAuthoringPayload)
                    else member.successor
                )
                path = claim_type_path(ct.predicate)
                valid_paths.add(path)
                prev_raw = self.instance.blob_at(self.read_at.git_oid, path)
                prev_ct = None if prev_raw is None else parse_claim_type(prev_raw, path=path)
                action: Literal["created", "revised", "unchanged", "retired"] = (
                    "retired"
                    if ct.lifecycle.state == "retired"
                    else ("created" if prev_ct is None else "revised")
                )
                if path in submitted:
                    try:
                        collected[path] = validate_claim_type_authoring_origins(
                            submitted[path],
                            before=prev_ct,
                            after=ct,
                            action=action,
                        )
                    except ValueError as exc:
                        raise _refuse(
                            "cruxible.authoring.invalid_authoring_origins",
                            str(exc),
                            field_path=f"$.authoring_origins[{path!r}]",
                            repair=(
                                "Supply valid per-field authoring_origins matching the definition, "
                                "or omit authoring_origins to let the daemon derive the baseline."
                            ),
                        ) from exc
                else:
                    collected[path] = infer_claim_type_baseline_attribution(
                        prev_ct, ct, action=action
                    )
            elif isinstance(member, SubjectKindAuthoringPayload):
                sk_path = subject_kind_path(member.name)
                valid_paths.add(sk_path)
                prev_raw = self.instance.blob_at(self.read_at.git_oid, sk_path)
                prev_sk = None if prev_raw is None else parse_subject_kind(prev_raw, path=sk_path)
                rule: SubjectKindKeys | SubjectKindMinted = (
                    SubjectKindMinted()
                    if member.minted
                    else SubjectKindKeys(
                        parts=member.key_rules(),
                        uniqueness=member.uniqueness or "unique",
                    )
                )
                after_sk = SubjectKind(
                    identity=ArtifactIdentity(kind="SubjectKind", name=member.name),
                    description=member.description,
                    identity_rule=rule,
                    lifecycle=ArtifactLifecycle(
                        state="retired" if member.retire else "live",
                        predecessor_digest=(
                            None if prev_sk is None else subject_kind_digest(prev_sk).tagged
                        ),
                    ),
                )
                if sk_path in submitted:
                    try:
                        collected[sk_path] = validate_subject_kind_authoring_origins(
                            submitted[sk_path],
                            before=prev_sk,
                            after=after_sk,
                        )
                    except ValueError as exc:
                        raise _refuse(
                            "cruxible.authoring.invalid_authoring_origins",
                            str(exc),
                            field_path=f"$.authoring_origins[{sk_path!r}]",
                            repair=(
                                "Supply valid per-field authoring_origins matching the definition, "
                                "or omit authoring_origins to let the daemon derive the baseline."
                            ),
                        ) from exc
                else:
                    collected[sk_path] = infer_subject_kind_baseline_attribution(prev_sk, after_sk)
            elif isinstance(member, ProcedureAuthoringPayload):
                name_and_field = _procedure_member_name_and_field(member)
                if name_and_field is not None:
                    _accept_generic_origins(procedure_path(name_and_field[0]))
            elif isinstance(member, LineAuthoringPayload):
                _accept_generic_origins(line_spec_path(member.name))
            elif isinstance(member, ProcedureMandateAuthoringPayload):
                _accept_generic_origins(procedure_mandate_path(member.name))
            elif isinstance(member, ProviderCodeAuthoringPayload):
                _accept_generic_origins(f"providers/{member.provider_name}/__staged__.json")

        for extra_path in submitted:
            if extra_path not in valid_paths:
                raise _refuse(
                    "cruxible.authoring.invalid_authoring_origins",
                    (
                        f"authoring_origins path {extra_path!r} does not match any "
                        "supported definition in this write"
                    ),
                    field_path="$.authoring_origins",
                    repair=(
                        "Only supply authoring_origins for definitions included in this write."
                    ),
                )
        self.plan.authoring_origins.update(collected)

    def _plan_sources(self) -> None:
        """Lower ``request.sources`` into atomic SourceAuthoringPayload members."""

        seen: dict[str, WriteSourceRegistration] = {}
        for idx, reg in enumerate(self.request.sources):
            prior = seen.get(reg.source_id)
            if prior is not None:
                if (
                    prior.spec == reg.spec
                    and prior.media_type == reg.media_type
                    and prior.document_id == reg.document_id
                ):
                    continue
                raise _refuse(
                    "cruxible.source.conflict",
                    f"Source {reg.source_id!r} is declared twice with conflicting definitions.",
                    field_path=f"sources[{idx}]",
                    repair="Keep one consistent definition per source_id in the same write.",
                )
            seen[reg.source_id] = reg
            self._pending_sources[reg.source_id] = reg
            path = source_path(reg.source_id)
            raw = self.instance.blob_at(self.head.git_oid, path)
            existing = None
            if raw is not None:
                try:
                    existing = parse_source(raw, path=path)
                except SourceFormatError:
                    existing = None
            if (
                existing is not None
                and existing.lifecycle.state == "live"
                and existing.spec == reg.spec
                and existing.media_type == reg.media_type
                and existing.document_id == reg.document_id
            ):
                continue
            self.plan.source_members.append(
                SourceAuthoringPayload(
                    source_id=reg.source_id,
                    spec=reg.spec,
                    media_type=reg.media_type,
                    document_id=reg.document_id,
                    replace=reg.replace,
                )
            )

    def _observed_snapshot(
        self, evidence: SnapshotEvidence, *, index: int
    ) -> SnapshotSelectionObservation:
        """Use client-supplied snapshot observation, or resolve an already-registered snapshot."""

        if evidence.observation is not None:
            if (
                evidence.source_id is not None
                and evidence.observation.source_id != evidence.source_id
            ):
                raise _refuse(
                    "cruxible.write.snapshot_source_mismatch",
                    f"snapshot evidence source_id {evidence.source_id!r} does not match "
                    f"observation source_id {evidence.observation.source_id!r}",
                    change=index,
                    repair="Pass matching source_id and observation.",
                    field_path=f"changes[{index}].evidence",
                )
            return evidence.observation
        field_path = f"changes[{index}].evidence"
        if evidence.snapshot is not None or evidence.source_id is None:
            raise _refuse(
                "cruxible.write.snapshot_evidence_unobserved",
                f"snapshot evidence {evidence.snapshot or ''!r} was not uploaded on the "
                "writer's side; the daemon never reads local files",
                change=index,
                repair=(
                    "Pass it through CLI --evidence-snapshot, the SDK SnapshotEvidence, or "
                    "ingest it first with `cruxible source ingest PATH --id NAME` and cite "
                    "source_id."
                ),
                field_path=field_path,
            )
        sid = evidence.source_id
        pending = self._pending_sources.get(sid)
        spec: SnapshotSourceSpec | None = None
        if pending is not None:
            if isinstance(pending.spec, SnapshotSourceSpec):
                spec = pending.spec
        else:
            raw = self.instance.blob_at(self.head.git_oid, source_path(sid))
            if raw is not None:
                try:
                    parsed = parse_source(raw, path=source_path(sid))
                except SourceFormatError:
                    parsed = None
                if (
                    parsed is not None
                    and parsed.lifecycle.state == "live"
                    and isinstance(parsed.spec, SnapshotSourceSpec)
                ):
                    spec = parsed.spec
        if spec is None:
            raise _refuse(
                "cruxible.write.snapshot_source_not_found",
                f"Snapshot source {sid!r} is not registered as a live snapshot.",
                change=index,
                repair=f"Ingest it first with `cruxible source ingest PATH --id {sid}`.",
                field_path=field_path,
            )
        store = self.instance.body_store()
        if not store.verify(spec.body_digest):
            raise _refuse(
                "cruxible.write.snapshot_body_missing",
                f"Snapshot {sid!r} body {spec.body_digest} is unavailable in CAS.",
                change=index,
                repair=(
                    f"Re-ingest the snapshot with `cruxible source ingest PATH --id {sid} "
                    "--replace`."
                ),
                field_path=field_path,
            )
        content = store.read(spec.body_digest, access=_VALUE_READ_ACCESS)
        try:
            return select_snapshot_observation(
                content,
                source_id=sid,
                anchor=evidence.resolved_anchor,
                lines=evidence.lines,
                section=evidence.section,
                whole=evidence.whole,
            )
        except SnapshotSelectionError as exc:
            raise _refuse(
                exc.code,
                str(exc),
                change=index,
                repair=exc.repair_line,
                field_path=field_path,
            ) from exc

    def _recite_named_snapshots(
        self,
        revises: str,
        evidence_items: tuple[SnapshotEvidence, ...],
        sources: tuple[Any, ...],
    ) -> tuple[Any, ...]:
        """A citation by registered name can point at a matching live Claim's original Capture.

        An explicit observation still records its own receipt. Resolve every named selector
        against the current registered body before trying reuse, and keep the normal existing-
        Capture verification and Claim admission path for a hit.
        """
        path = claim_path(revises)
        raw = self.instance.blob_at(self.head.git_oid, path)
        if raw is None:
            return sources
        claim = parse_claim(raw, path=path)
        if claim.lifecycle.state != "live":
            return sources
        store = self.instance.body_store()
        claim_qualified = claim.identity.qualified
        snapshots = iter(evidence_items)
        result = list(sources)
        with self.instance.bind_accepted_projection(self.head) as proj:
            conn = proj.typed.connection
            for position, source in enumerate(sources):
                if not isinstance(source, SnapshotSelectionObservation):
                    continue
                if next(snapshots).observation is not None:
                    continue
                builtin = snapshot_source_capture_contract(source.source_id)
                contract_path = capture_contract_path(builtin.identity.name)
                contract_raw = self.instance.blob_at(self.head.git_oid, contract_path)
                if contract_raw is None:
                    continue
                head = parse_capture_contract(contract_raw, path=contract_path)
                if (
                    head.lifecycle.state != "live"
                    or head.artifact_format != builtin.artifact_format
                ):
                    continue
                contract_digest_val = capture_contract_digest(head).tagged
                candidate_digests = [
                    str(row[0])
                    for row in conn.execute(
                        "SELECT u.capture_digest "
                        "FROM captures c INDEXED BY captures_by_commitment "
                        "JOIN citation_uses u INDEXED BY citations_by_capture "
                        "  ON u.capture_digest = c.capture_digest "
                        " AND u.owner_kind = 'Claim' "
                        " AND u.owner_key = ? "
                        "JOIN source_references s ON s.source_ref_key = c.source_ref_key "
                        "WHERE c.evidence_commitment_digest = ? "
                        "  AND c.contract_digest = ? "
                        "  AND u.role = 'evidence' "
                        "  AND u.origin = 'independent' "
                        "  AND s.kind = 'external' "
                        "  AND s.coordinate_type = ? "
                        "  AND s.selector_type = ? "
                        "  AND s.source_identity = ?",
                        (
                            claim_qualified,
                            source.selected_bytes_digest,
                            contract_digest_val,
                            SNAPSHOT_SOURCE_COORDINATE_TYPE,
                            SNAPSHOT_SOURCE_SELECTOR_TYPE,
                            source.source_id,
                        ),
                    )
                ]
                if not candidate_digests:
                    continue
                expected_coord = canonical_json(
                    {
                        "source_byte_length": source.source_byte_length,
                        "source_content_digest": source.source_content_digest,
                    }
                )
                expected_selector = canonical_json(
                    {
                        "claim_id": revises,
                        "snapshot_selection": retained_snapshot_selector(
                            source.selector.model_dump(mode="json"),
                            selected_bytes_digest=source.selected_bytes_digest,
                        ),
                    }
                )
                matched_digest: str | None = None
                for cand_digest in candidate_digests:
                    try:
                        envelope = capture_envelope(store, cand_digest, access=_VALUE_READ_ACCESS)
                    except (CruxibleError, ValueError):
                        continue
                    ref = envelope.source
                    if (
                        isinstance(ref, ExternalSourceReference)
                        and ref.coordinate_type == SNAPSHOT_SOURCE_COORDINATE_TYPE
                        and ref.selector_type == SNAPSHOT_SOURCE_SELECTOR_TYPE
                        and isinstance(ref.selector, Mapping)
                        and ref.selector.get("claim_id") == revises
                        and canonical_json(ref.coordinate) == expected_coord
                        and canonical_json(ref.selector) == expected_selector
                    ):
                        matched_digest = cand_digest
                        break
                if matched_digest is not None and store.verify(source.selected_bytes_digest):
                    result[position] = ExistingCaptureCitationSource(capture_digest=matched_digest)
        return tuple(result)

    def _carried_non_self_captures(
        self, revises: str
    ) -> tuple[tuple[str, Literal["evidence", "copy"]], ...]:
        """Non-self Captures on the live predecessor Claim (evidence/copy, no self-source)."""
        path = claim_path(revises)
        raw = self.instance.blob_at(self.head.git_oid, path)
        if raw is None:
            return ()
        claim = parse_claim(raw, path=path)
        if claim.lifecycle.state != "live":
            return ()
        from cruxible_core.service.evidence.attachments import claim_with_active_attachments

        claim = claim_with_active_attachments(self.instance, self.head, claim)
        store = self.instance.body_store()
        seen: set[tuple[str, str]] = set()
        kept: list[tuple[str, Literal["evidence", "copy"]]] = []
        for citation in claim.backing.citations:
            if citation.origin == "self_source" or citation.role not in ("evidence", "copy"):
                continue
            try:
                envelope = capture_envelope(
                    store, citation.capture_digest, access=_VALUE_READ_ACCESS
                )
            except (CruxibleError, OSError, ValueError):
                envelope = None
            if envelope is not None:
                contract = _citation_contract_identity(
                    self.instance, self.head, envelope.capture_contract_digest
                )
                if contract.removeprefix("CaptureContract:") in _OWN_WORDS_CONTRACTS:
                    continue
            key = (citation.capture_digest, citation.role)
            if key not in seen:
                seen.add(key)
                kept.append((citation.capture_digest, citation.role))
        kept.sort(key=lambda item: (0 if item[1] == "evidence" else 1, item[0]))
        return tuple(kept)

    def _observed(
        self, evidence: FileEvidence | SectionEvidence, *, index: int
    ) -> WorkingSelectionObservation:
        """The writer's observation of file or section evidence, or the refusal naming it."""

        if evidence.observation is not None:
            return evidence.observation
        path = f"changes[{index}].evidence"
        if isinstance(evidence, FileEvidence):
            raise _refuse(
                "cruxible.write.file_evidence_unobserved",
                f"file evidence {evidence.file!r} was not read on the writer's side; "
                "the daemon never reads workspace files",
                change=index,
                repair=(
                    "Pass it through the CLI (--evidence-file), the SDK or the MCP "
                    "adapter, which read the file and send what they observed"
                ),
                field_path=path,
            )
        raise _refuse(
            "cruxible.write.section_evidence_unobserved",
            "Section evidence must be read by the writer's adapter.",
            change=index,
            field_path=path,
            repair="Use write through the CLI, MCP or SDK beside the workspace",
        )

    def _refuse_file_quote_for_captured(
        self, info: PredicateInfo, field_name: str, *, index: int, path: str
    ) -> None:
        """``captured`` means a shaped payload under a declared contract.

        A file or section quote satisfies it only where an accepted rule still
        admits workspace citations (a family or per-file rule a field already
        holds); a field lowered under the shaped-only form admits none.
        """

        if not requires_captured_evidence(info.claim_type):
            return
        rules = info.claim_type.evidence_admission_policy.rules
        if any(WORKSPACE_FILE_FAMILY in rule.capture_contract_families for rule in rules) or any(
            item.target.name.startswith(
                (FOREIGN_SOURCE_CONTRACT_PREFIX, SNAPSHOT_SOURCE_CONTRACT_PREFIX)
            )
            for rule in rules
            for item in rule.capture_contracts
        ):
            return
        shown = tuple(
            public_name(item.target.name) for rule in rules for item in rule.capture_contracts
        )
        raise _refuse(
            "cruxible.write.evidence_required",
            f"{field_name} declares evidence_requirement 'captured' "
            f"({', '.join(shown) or 'no shaped contract yet'}): a shaped payload under a "
            "declared contract; a file quote does not satisfy it",
            change=index,
            candidates=shown,
            repair=_captured_repair(field_name, shown),
            field_path=path,
        )

    def _cited_capture_item(
        self,
        evidence: Evidence | None,
        *,
        subject: str,
        subject_path_value: str,
        index: int,
        path: str,
    ) -> str | None:
        if isinstance(evidence, CaptureEvidence):
            if evidence.capture.startswith("sha256:"):
                return evidence.capture
            return self.capture_by_handle(evidence.capture, index=index, path=f"{path}.capture")
        if isinstance(evidence, ContractEvidence):
            return self.capture_by_contract(
                evidence.contract,
                subject=subject,
                subject_path_value=subject_path_value,
                index=index,
                path=f"{path}.contract",
            )
        return None

    def _source_item(
        self,
        info: PredicateInfo,
        evidence: Evidence | None,
        *,
        index: int,
        field_name: str,
        capture: str | None,
        path: str,
    ) -> tuple[Any, Literal["evidence", "copy"] | None, WorkingSelectionObservation | None]:
        """Resolve one evidence item to (source, citation_role, located_at)."""

        if capture is not None:
            return ExistingCaptureCitationSource(capture_digest=capture), "evidence", None
        if isinstance(evidence, FileEvidence):
            self._refuse_file_quote_for_captured(info, field_name, index=index, path=path)
            return self._observed(evidence, index=index), "evidence", None
        if isinstance(evidence, SnapshotEvidence):
            self._refuse_file_quote_for_captured(info, field_name, index=index, path=path)
            return self._observed_snapshot(evidence, index=index), "evidence", None
        if isinstance(evidence, SectionEvidence):
            observation = self._observed(evidence, index=index)
            if not evidence.own_words:
                self._refuse_file_quote_for_captured(info, field_name, index=index, path=path)
                return observation, "evidence", None
            if requires_captured_evidence(info.claim_type):
                raise _refuse(
                    "cruxible.write.evidence_required",
                    f"{field_name} requires captured evidence; own words cannot back it",
                    change=index,
                    field_path=path,
                    repair="Cite a produced Capture under a ClaimType-admitted contract",
                )
            return (
                SelfSourceBody(content_base64=observation.selected_content_base64),
                None,
                observation,
            )
        text = evidence.self if isinstance(evidence, SelfEvidence) else self.request.because
        body = text.encode("utf-8")
        if requires_captured_evidence(info.claim_type):
            with self.instance.bind_accepted_projection(self.head) as projection:
                admitted = tuple(
                    name
                    for name in CaptureContractNames(
                        self.instance, self.head, connection=projection.typed.connection
                    ).admitted(info.claim_type)
                    if name not in _OWN_WORDS_CONTRACTS
                )
            # Only shaped contracts are named: a file's own contract stands for one
            # workspace file, and no repair proposes a rule derived from a file.
            shown = tuple(
                public_name(name)
                for name in admitted
                if not name.startswith(
                    (FOREIGN_SOURCE_CONTRACT_PREFIX, SNAPSHOT_SOURCE_CONTRACT_PREFIX)
                )
            )
            raise _refuse(
                "cruxible.write.evidence_required",
                f"{field_name} declares evidence_requirement 'captured' "
                f"({', '.join(shown) or 'no shaped contract yet'}); your own words cannot "
                "back it",
                change=index,
                candidates=shown,
                repair=_captured_repair(field_name, shown),
                field_path=path,
            )
        return SelfSourceBody(content_base64=base64.b64encode(body).decode("ascii")), None, None

    def source(
        self,
        info: PredicateInfo,
        change: SetChange | AddChange,
        *,
        role: str,
        index: int,
        field_name: str,
        capture: str | None,
    ) -> tuple[Any, Literal["evidence", "copy"] | None]:
        """The Claim's source and citation role for a single-evidence change."""

        evidence = change.evidence
        assert not isinstance(evidence, tuple)
        resolved, citation_role, _located = self._source_item(
            info,
            evidence,
            index=index,
            field_name=field_name,
            capture=capture,
            path=f"changes[{index}].evidence",
        )
        return resolved, citation_role

    def resolve_claim_evidence(
        self,
        info: PredicateInfo,
        change: SetChange | AddChange,
        *,
        subject: str,
        subject_path_value: str,
        role: str,
        index: int,
        field_name: str,
    ) -> tuple[
        Any,
        Literal["evidence", "copy"] | None,
        tuple[Any, ...],
        WorkingSelectionObservation | None,
        str | None,
        str | None,
    ]:
        """Resolve single or multi-citation evidence for a SetChange/AddChange."""

        evidence = change.evidence
        base_path = f"changes[{index}].evidence"
        if not isinstance(evidence, tuple):
            capture = self._cited_capture_item(
                evidence,
                subject=subject,
                subject_path_value=subject_path_value,
                index=index,
                path=base_path,
            )
            resolved, citation_role, located_at = self._source_item(
                info,
                evidence,
                index=index,
                field_name=field_name,
                capture=capture,
                path=base_path,
            )
            used_contract = (
                COORDINATOR_SELF_SOURCE_CAPTURE_CONTRACT.identity.name
                if isinstance(resolved, SelfSourceBody)
                else foreign_source_capture_contract(resolved.source_id).identity.name
                if isinstance(evidence, FileEvidence)
                else snapshot_source_capture_contract(resolved.source_id).identity.name
                if isinstance(evidence, SnapshotEvidence)
                else None
            )
            return resolved, citation_role, (), located_at, capture, used_contract

        own_words: tuple[SelfSourceBody, WorkingSelectionObservation] | None = None
        independent_sources: list[Any] = []
        captures: list[str] = []
        used_contracts: list[str] = []
        for item_idx, item in enumerate(evidence):
            item_path = f"{base_path}[{item_idx}]"
            item_capture = self._cited_capture_item(
                item,
                subject=subject,
                subject_path_value=subject_path_value,
                index=index,
                path=item_path,
            )
            if item_capture is not None:
                captures.append(item_capture)
            if isinstance(item, SectionEvidence) and item.own_words:
                obs = self._observed(item, index=index)
                own_words = (SelfSourceBody(content_base64=obs.selected_content_base64), obs)
                continue
            item_source, _item_role, _item_loc = self._source_item(
                info,
                item,
                index=index,
                field_name=field_name,
                capture=item_capture,
                path=item_path,
            )
            independent_sources.append(item_source)
            if isinstance(item, FileEvidence):
                used_contracts.append(
                    foreign_source_capture_contract(item_source.source_id).identity.name
                )
            elif isinstance(item, SnapshotEvidence):
                used_contracts.append(
                    snapshot_source_capture_contract(item_source.source_id).identity.name
                )

        first_capture = captures[0] if captures else None
        first_contract = used_contracts[0] if used_contracts else None
        if own_words is not None:
            return (
                own_words[0],
                None,
                tuple(independent_sources),
                own_words[1],
                first_capture,
                first_contract or COORDINATOR_SELF_SOURCE_CAPTURE_CONTRACT.identity.name,
            )
        return (
            independent_sources[0],
            "evidence",
            tuple(independent_sources[1:]),
            None,
            first_capture,
            first_contract,
        )

    # -- Captures by handle or by contract ----------------------------------------

    def cited_capture(
        self, change: SetChange | AddChange, *, subject: str, subject_path_value: str, index: int
    ) -> str | None:
        """The digest of the Capture this change's evidence cites, if it cites one."""

        evidence = change.evidence
        if isinstance(evidence, tuple):
            return None
        return self._cited_capture_item(
            evidence,
            subject=subject,
            subject_path_value=subject_path_value,
            index=index,
            path=f"changes[{index}].evidence",
        )

    def _verified_capture(self, digest: str) -> bool:
        """Whether ``digest`` is a Capture this instance holds that verifies at the head."""

        from cruxible_core.service.evidence.capture_reads import (
            CaptureReadInvalid,
            verify_accepted_capture,
        )

        if digest not in self._verified:
            try:
                verified = verify_accepted_capture(
                    self.instance,
                    self.head,
                    digest,
                    access=_VALUE_READ_ACCESS,
                    captures=self.captures,
                )
            except (CaptureReadInvalid, ReadRefusalError, CruxibleError, ValueError):
                self._verified[digest] = False
            else:
                self._verified[digest] = not isinstance(verified, str)
        return self._verified[digest]

    def _nearest_captures(self, near: Sequence[str], hex_prefix: str) -> list[str]:
        """Verified Captures near an unknown handle, at most a few.

        ``near`` is what the bounded scan kept as sharing the longest prefix;
        with none of those verifying, the accepted Captures on either side of
        the handle in digest order, which the index answers without a scan.
        """

        found = [digest for digest in near if self._verified_capture(digest)]
        if not found:
            key = "sha256:" + hex_prefix
            half = _MAX_CANDIDATES // 2
            with self.instance.bind_accepted_projection(self.head) as projection:
                connection = projection.typed.connection
                after = connection.execute(
                    "SELECT capture_digest FROM captures WHERE capture_digest >= ? "
                    "ORDER BY capture_digest LIMIT ?",
                    (key, half),
                ).fetchall()
                before = connection.execute(
                    "SELECT capture_digest FROM captures WHERE capture_digest < ? "
                    "ORDER BY capture_digest DESC LIMIT ?",
                    (key, half),
                ).fetchall()
            found = sorted(str(row[0]) for row in (*before, *after))
        return found[:_MAX_CANDIDATES]

    def capture_by_handle(self, handle: str, *, index: int, path: str) -> str:
        """Resolve ``CAP-<hex>`` to one Capture at the head, as ``get`` and ``read_capture`` do.

        ``resolve_capture_handle`` is the one resolver: a Capture an accepted
        Claim cites, or one the instance holds that verifies against its
        contract accepted at the head -- citing one for the first time is the
        common case. The lookup is bounded: when the store holds more under the
        prefix than one lookup examines, it refuses rather than call a partial
        answer unique.
        """

        from cruxible_core.service.evidence.capture_reads import (
            CAPTURE_HANDLE_MAX_VERIFIED,
            CaptureHandleAmbiguous,
            CaptureHandleExhausted,
            CaptureHandleResolved,
            resolve_capture_handle,
        )

        hex_prefix = handle.removeprefix("CAP-")
        resolution = resolve_capture_handle(
            self.instance,
            self.head,
            hex_prefix,
            verified=self._verified_capture,
            nearest=_MAX_CANDIDATES,
        )
        if isinstance(resolution, CaptureHandleResolved):
            return resolution.digest
        if isinstance(resolution, CaptureHandleExhausted):
            # Out of budget, a Capture past the limit could match too: the scan
            # never calls what it verified so far unique.
            what = (
                "objects under it than one lookup examines"
                if resolution.reason == "scan_budget"
                else f"more than {CAPTURE_HANDLE_MAX_VERIFIED} Captures under it to verify"
            )
            raise _refuse(
                "cruxible.write.capture_scan_exhausted",
                f"{handle} was not resolved: the body store holds {what}",
                change=index,
                repair="Pass a longer handle, or the full sha256 digest",
                field_path=path,
            )
        if isinstance(resolution, CaptureHandleAmbiguous):
            raise _refuse(
                "cruxible.write.capture_ambiguous",
                f"{handle} is the prefix of more than one Capture",
                change=index,
                candidates=_distinct_handles(resolution.candidates, at_least=len(hex_prefix) + 1),
                repair="Pass a longer handle, or the full sha256 digest",
                field_path=path,
            )
        raise _refuse(
            "cruxible.write.capture_not_found",
            f"no Capture this instance holds has the handle {handle}",
            change=index,
            candidates=_distinct_handles(
                self._nearest_captures(resolution.nearest, hex_prefix), at_least=12
            ),
            repair=(
                "Name a Capture by the CAP- handle a run, a capture or get with "
                "detail=evidence printed, or by its full sha256 digest"
            ),
            field_path=path,
        )

    def capture_by_contract(
        self,
        name: str,
        *,
        subject: str,
        subject_path_value: str,
        index: int,
        path: str,
    ) -> str:
        """The newest verified, citable Capture of one contract about one Subject."""

        from cruxible_core.service.evidence.capture_reads import (
            CaptureReadInvalid,
            RetainedCapture,
            verify_accepted_capture,
        )
        from cruxible_core.storage.capture_envelope_index import semantic_subject_key
        from cruxible_core.storage.capture_metadata import capture_envelope

        # Either spelling names a reserved contract: the public name orient
        # shows, or the stored identity.
        bare = stored_contract_name(name.removeprefix(_CONTRACT_QUALIFIER))
        qualified = _CONTRACT_QUALIFIER + bare
        with self.instance.bind_accepted_projection(self.head) as projection:
            connection = projection.typed.connection
            known = [
                str(row[0]).removeprefix(_CONTRACT_QUALIFIER)
                for row in connection.execute("SELECT identity FROM capture_contracts")
            ]
            if bare not in known:
                raise _refuse(
                    "cruxible.write.unknown_contract",
                    f"no accepted CaptureContract is named {public_name(bare)!r}",
                    change=index,
                    candidates=nearest(
                        public_name(bare), tuple(public_name(item) for item in known)
                    ),
                    repair="Name a CaptureContract the field admits; orient lists them",
                    field_path=path,
                )
            versions = CaptureContractNames(self.instance, self.head).lineage(qualified)
            marks = ",".join("?" for _ in versions)
            cited = {
                str(row[0])
                for row in connection.execute(
                    "SELECT DISTINCT u.capture_digest FROM citation_uses u "
                    "JOIN claims c ON c.identity = u.owner_key "
                    "JOIN captures p ON p.capture_digest = u.capture_digest "
                    f"WHERE u.owner_kind = 'Claim' AND c.subject_path = ? "
                    f"AND p.contract_digest IN ({marks})",
                    (subject_path_value, *versions),
                )
            }
        # The newest reading of each logical source the Subject's citations read,
        # and every reading whose source names the Subject: maintained by the
        # body store's envelope index when each envelope is stored, so a lookup
        # costs a seek per source, never a pass over the contract's Captures.
        store = self.instance.body_store()
        address = SemanticAddress.whole_artifact(subject_path_value).model_dump(mode="json")
        candidates = store.capture_envelopes.newest_readings(
            versions,
            cited=cited,
            subject=semantic_subject_key(address),
            limit=_MAX_CONTRACT_CAPTURES,
        )
        bound: list[RetainedCapture] = []
        for digest in candidates[:_MAX_CONTRACT_CAPTURES]:
            try:
                envelope = capture_envelope(store, digest, access=_VALUE_READ_ACCESS)
            except (CruxibleError, ValueError):
                envelope = None
            if envelope is None:
                # The newest reading cannot be read: never cite an older one silently.
                raise self._newest_unverified(digest, bare, subject, index=index, path=path)
            bound.append(RetainedCapture(digest=digest, envelope=envelope))
        # A Claim maps a byte span onto what it cites, so only an exact-bytes
        # commitment can back one. A newer Capture committed any other way is
        # never skipped silently: it is named, as a refusal or as a warning.
        uncitable: RetainedCapture | None = None
        for item in bound[:_MAX_CONTRACT_CAPTURES]:
            try:
                verified = verify_accepted_capture(
                    self.instance,
                    self.head,
                    item.digest,
                    access=_VALUE_READ_ACCESS,
                    captures=self.captures,
                )
            except (CaptureReadInvalid, ReadRefusalError) as exc:
                raise self._newest_unverified(
                    item.digest, bare, subject, index=index, path=path, reason=str(exc)
                ) from None
            if isinstance(verified, str):
                # A newer reading that does not verify is named, never stepped over.
                raise self._newest_unverified(
                    item.digest, bare, subject, index=index, path=path, reason=verified
                )
            reuse = classify_capture_reuse(
                verified.envelope, contract=verified.contract, store=store, claim_id=""
            )
            if reuse != "shareable":
                continue
            if item.envelope.commitment.digest_kind != "exact_bytes":
                uncitable = uncitable or item
                continue
            if uncitable is not None and uncitable.envelope.observed_at > item.envelope.observed_at:
                self.plan.notes.append(
                    NewerCaptureNotCitableWarning(
                        change=index,
                        capture=capture_handle(uncitable.digest),
                        message=(
                            f"{subject}: the newest Capture of {public_name(bare)}, "
                            f"{capture_handle(uncitable.digest)}, is committed as "
                            f"{_commitment_kind(uncitable)}, which no Claim can cite; the "
                            f"write cites the older {capture_handle(item.digest)} instead"
                        ),
                        repair=_EXACT_BYTES_REPAIR,
                    )
                )
            return item.digest
        if uncitable is not None:
            raise _refuse(
                "cruxible.write.contract_capture_not_citable",
                f"the newest Capture of {public_name(bare)} about {subject}, "
                f"{capture_handle(uncitable.digest)}, is committed as "
                f"{_commitment_kind(uncitable)}, which no Claim can cite: a Claim maps a "
                "byte span onto its evidence, and only an exact-bytes commitment has bytes",
                change=index,
                candidates=(capture_handle(uncitable.digest),),
                repair=_EXACT_BYTES_REPAIR,
                field_path=path,
            )
        raise _refuse(
            "cruxible.write.contract_capture_not_found",
            f"no verified Capture of {public_name(bare)} is about {subject}",
            change=index,
            repair=(
                f"Capture {subject} under {public_name(bare)} first (a Procedure or Line that "
                "produces it, or --evidence-file / file evidence from its source), or cite a "
                "Capture by its CAP- handle or digest"
            ),
            field_path=path,
        )

    def _newest_unverified(
        self,
        digest: str,
        bare: str,
        subject: str,
        *,
        index: int,
        path: str,
        reason: str = "capture_unreadable",
    ) -> WriteRefusalError:
        return _refuse(
            "cruxible.write.contract_capture_unverified",
            f"the newest Capture of {public_name(bare)} about {subject}, "
            f"{capture_handle(digest)}, does not verify ({reason}); an older reading "
            "is not cited in its place",
            change=index,
            candidates=(capture_handle(digest),),
            repair=(
                f"Capture {subject} under {public_name(bare)} again, or cite the Capture "
                "you mean by its CAP- handle or digest"
            ),
            field_path=path,
        )

    # -- changes -----------------------------------------------------------------

    def claim_change(self, index: int, change: SetChange | AddChange) -> _Planned:
        prefix = f"changes[{index}]"
        target = change.subject
        pending: _Bound | None = None
        creation: SubjectCreationAuthoringPayload | None
        if isinstance(target, CreatedSubject):
            bound = self.bound(target.created, index=index, path=f"{prefix}.subject")
            kind = bound.kind
            path = bound.slot_path
            written = f'{{"created": {json.dumps(target.created)}}}'
            pending = bound if bound.path is None else None
            creation = self.plan.pending.get(bound.label)
            if creation is None and bound.member is not None:
                # Several labels can name the same ordinary creation member.
                creation = self.plan.pending[self._pending_paths[bound.slot_path].label]
        else:
            kind, subject_id, path = self.resolve_subject(
                _named(target), index=index, path=f"{prefix}.subject"
            )
            written = f"{kind}/{subject_id}"
            pending = self._pending_paths.get(path)
            if pending is None and not self.subject_exists(path):
                path = self.create_by_key(kind, subject_id, index=index, path=f"{prefix}.subject")
                pending = self._pending_paths[path]
            creation = None if pending is None else self.plan.pending[pending.label]
        # The outcome names the Subject written, however the change named it (an
        # id, an alias, a key or a create's label): core reports the id. A
        # Subject whose id is assigned at submission is named once it is.
        subject = (
            f"{kind}/<{pending.label}>"
            if pending is not None
            else path.removeprefix("subjects/").removesuffix(".json")
        )
        info = self.resolve_field(kind, change.field, index=index, path=f"{prefix}.field")
        if creation is not None and info.predicate in {part.predicate for part in creation.key}:
            assert pending is not None
            subsumed = self._key_restated(
                info, change, pending, kind=kind, written=written, index=index
            )
            if subsumed is not None:
                return subsumed
        claim_type = info.claim_type
        name = self.field_name(info, kind)
        label = f"{subject} {name}"
        if isinstance(change, SetChange) and claim_type.cardinality == "many":
            raise _refuse(
                "cruxible.write.field_is_many",
                f"{name} holds many values, so set has nothing to replace",
                change=index,
                repair="Use add to add a value, or retire one first",
                field_path=f"{prefix}.op",
            )
        if isinstance(change, AddChange) and claim_type.cardinality == "one":
            raise _refuse(
                "cruxible.write.field_is_single",
                f"{name} holds one value, so add would contend with it",
                change=index,
                repair=(
                    "Use set to replace the value "
                    f"({_option(self.request.surface, 'contend')} to contest it)"
                ),
                field_path=f"{prefix}.op",
            )
        role = self.role(claim_type, change.role, index=index, field_name=name)
        shown_after: object = change.value
        statement_object: Any
        if isinstance(change.value, NoneValue):
            statement_object = self.none_value(info, change.value, index=index, field_name=name)
            of = statement_object.of
            shown_after = {
                "none": None
                if of is None
                else of.value
                if isinstance(of, LiteralClaimObject)
                else of.address.artifact_path.removeprefix("subjects/").removesuffix(".json")
            }
        elif claim_value_kind(claim_type.value) == "subject":
            statement_object, shown_after = self.subject_value(
                info,
                change.value,
                index=index,
                field_name=name,
                added=self.plan.subjects,
            )
        elif isinstance(change.value, CreatedSubject):
            raise _refuse(
                "cruxible.write.value_type_mismatch",
                f"{name} takes a {claim_value_kind(claim_type.value)} value, not a Subject",
                change=index,
                repair="Pass the value itself",
                field_path=f"{prefix}.value",
            )
        else:
            statement_object = self.literal(info, change.value, index=index, field_name=name)
            shown_after = statement_object.value
        pending_value = None
        if isinstance(statement_object, SubjectClaimObject):
            if isinstance(change.value, CreatedSubject):
                value_bound = self.plan.labels[change.value.created]
                if value_bound.path is None:
                    pending_value = value_bound.label
            elif statement_object.address.selector.scheme == "subject-creation-v1":
                member_digest = statement_object.address.selector.value
                value_kind = statement_object.address.artifact_path.removeprefix(
                    "subject-kinds/"
                ).removesuffix(".json")
                pending_bound = self._pending_paths.get(
                    f"pending:SubjectCreation:{value_kind}@{member_digest}"
                )
                if pending_bound is not None:
                    pending_value = pending_bound.label
        keep_citations = isinstance(change, SetChange) and bool(change.keep_citations)
        if not keep_citations:
            (
                source,
                citation_role,
                additional_sources,
                located_at,
                capture,
                used_contract,
            ) = self.resolve_claim_evidence(
                info,
                change,
                subject=subject,
                subject_path_value=path,
                role=role,
                index=index,
                field_name=name,
            )
            if (
                isinstance(change.value, NoneValue)
                and isinstance(source, SelfSourceBody)
                and not additional_sources
            ):
                unit = "nothing" if change.value.none is None else f"no {_brief(change.value.none)}"
                self.none_evidence(info, index=index, field_name=name, unit=unit)
        live: tuple[_SlotClaim, ...] = ()
        coexisting_many = False
        if isinstance(change, SetChange):
            live = (
                self.slot_claims(path, info.predicate)
                if pending is None and self.subject_exists(path)
                else ()
            )
        elif pending is None and self.subject_exists(path):
            if claim_type.cardinality == "many" and not isinstance(change.value, NoneValue):
                none_unit = _inverse_unit_for_object(
                    self.instance, self.head, claim_type, statement_object
                )
                head_none = (
                    _slot_unit_none_claims_at(
                        self.instance,
                        self.head,
                        path,
                        info.predicate,
                        none_unit,
                        qualifier=None,
                    )
                    if none_unit is not None
                    else ()
                )
                if pending_value is not None:
                    self._check_targeted_slot_unchanged(
                        index=index,
                        subject=subject,
                        field_name=name,
                        subject_path_value=path,
                        predicate=info.predicate,
                        info=info,
                        shown_value=shown_after,
                        wanted="",
                        head_claims=(),
                        verb="add",
                        check_value=False,
                        check_none=none_unit is not None,
                        head_none=head_none,
                        none_unit=none_unit,
                    )
                    live = ()
                    coexisting_many = True
                    self.plan.targeted_slot_checks.append(
                        _TargetedSlotCheck(
                            op="add",
                            subject_path=path,
                            predicate=info.predicate,
                            info=info,
                            shown_value=shown_after,
                            qualifier=None,
                            expected_claims=(),
                            check_value=False,
                            check_none=none_unit is not None,
                            expected_none=head_none,
                            none_unit=none_unit,
                        )
                    )
                else:
                    matched_live = self.slot_claims_for_value(
                        path, info.predicate, info, shown_after
                    )
                    if matched_live is not None:
                        wanted_add = _value_key(shown_after)
                        self._check_targeted_slot_unchanged(
                            index=index,
                            subject=subject,
                            field_name=name,
                            subject_path_value=path,
                            predicate=info.predicate,
                            info=info,
                            shown_value=shown_after,
                            wanted=wanted_add,
                            head_claims=matched_live,
                            verb="add",
                            check_value=True,
                            check_none=none_unit is not None,
                            head_none=head_none,
                            none_unit=none_unit,
                        )
                        live = matched_live
                        coexisting_many = True
                        self.plan.targeted_slot_checks.append(
                            _TargetedSlotCheck(
                                op="add",
                                subject_path=path,
                                predicate=info.predicate,
                                info=info,
                                shown_value=shown_after,
                                qualifier=None,
                                expected_claims=_slot_claim_sig(matched_live, wanted_add),
                                check_value=True,
                                check_none=none_unit is not None,
                                expected_none=head_none,
                                none_unit=none_unit,
                            )
                        )
                    else:
                        live = self.slot_claims(path, info.predicate)
                        self.check_slot_unchanged(
                            index=index,
                            subject=subject,
                            field_name=name,
                            subject_path_value=path,
                            predicate=info.predicate,
                            live=live,
                            verb="add",
                        )
            else:
                live = self.slot_claims(path, info.predicate)
        revises: str | None = None
        before: object = None
        contenders: tuple[str, ...] = ()
        unchanged: dict[str, Any] | None = None
        unchanged_digest: str | None = None
        if isinstance(change, SetChange):
            self.check_expected(
                index=index,
                label=label,
                info=info,
                field_name=name,
                expect=change.expect,
                live=live,
            )
            if change.contend:
                contenders = tuple(item.claim_id for item in live)
            else:
                self.check_slot_unchanged(
                    index=index,
                    subject=subject,
                    field_name=name,
                    subject_path_value=path,
                    predicate=info.predicate,
                    live=live,
                )
                remaining = [item for item in live if item.claim_id not in self._retiring()]
                if len(remaining) > 1:
                    raise _refuse(
                        "cruxible.write.slot_contested",
                        f"{label} holds {len(remaining)} competing values, so set cannot "
                        "tell which to replace",
                        change=index,
                        candidates=tuple(item.claim_id for item in remaining),
                        repair=(
                            "Retire all but one of them in the same write, or set with "
                            f"{_option(self.request.surface, 'contend')} to add one more"
                        ),
                    )
                if remaining:
                    revises = remaining[0].claim_id
                    before = remaining[0].value
                    if (
                        _value_key(remaining[0].value) == _value_key(shown_after)
                        and remaining[0].role == role
                    ):
                        # S2: setting the value a slot already holds restates
                        # its Claim; lowering's re-observation comparison
                        # decides whether anything changed.
                        unchanged = {
                            "subject": subject,
                            "field": name,
                            "predicate": info.predicate,
                            "before": summary_value(
                                remaining[0].value,
                                read_whole=whole_value_read(
                                    remaining[0].claim_id, self.head.git_oid
                                ),
                            ),
                            "after": summary_value(remaining[0].value),
                            "claim": remaining[0].claim_id,
                            "already_live": True,
                        }
                        unchanged_digest = remaining[0].digest
        else:
            # A Claim retired in this same write is not live after it, so the
            # value it holds is stated anew rather than reported as present.
            retiring = self._retiring()
            present = next(
                (
                    item
                    for item in live
                    if _value_key(item.value) == _value_key(shown_after)
                    and item.role == role
                    and item.claim_id not in retiring
                ),
                None,
            )
            if present is not None and change.expect_absent:
                raise _refuse(
                    "cruxible.write.value_already_present",
                    f"{label} already holds {summary_value(present.value)!r} as "
                    f"{present.claim_id}, and the add expected it absent",
                    change=index,
                    candidates=(present.claim_id,),
                    repair=(
                        "Leave it out, or drop "
                        f"{_option(self.request.surface, 'expect_absent')} to accept it as "
                        "already done"
                    ),
                    field_path=f"changes[{index}].expect_absent",
                )
            if present is not None:
                # Adding what is already there restates the live Claim: its
                # lineage is the one revised, and the shared re-observation
                # comparison in lowering decides. The same association on the
                # same content changes nothing (already live); new content
                # refreshes the evidence of that Claim, never a second one.
                revises = present.claim_id
                before = present.value
                unchanged = {
                    "subject": subject,
                    "field": name,
                    "predicate": info.predicate,
                    "before": summary_value(
                        present.value,
                        read_whole=whole_value_read(present.claim_id, self.head.git_oid),
                    ),
                    "after": summary_value(present.value),
                    "claim": present.claim_id,
                    "already_live": True,
                }
                unchanged_digest = present.digest
        if keep_citations:
            carried = self._carried_non_self_captures(revises) if revises is not None else ()
            if change.evidence is None and carried:
                first_digest, first_role = carried[0]
                source = ExistingCaptureCitationSource(capture_digest=first_digest)
                citation_role = first_role
                additional_sources = tuple(
                    ExistingCaptureCitationSource(
                        capture_digest=digest,
                        citation_role=None if c_role == "evidence" else c_role,
                    )
                    for digest, c_role in carried[1:]
                )
                located_at = None
                capture = first_digest
                used_contract = None
            else:
                (
                    source,
                    citation_role,
                    additional_sources,
                    located_at,
                    capture,
                    used_contract,
                ) = self.resolve_claim_evidence(
                    info,
                    change,
                    subject=subject,
                    subject_path_value=path,
                    role=role,
                    index=index,
                    field_name=name,
                )
                if carried:
                    already: set[tuple[str, str]] = set()
                    if isinstance(source, ExistingCaptureCitationSource):
                        already.add((source.capture_digest, citation_role or "evidence"))
                    for extra_src in additional_sources:
                        if isinstance(extra_src, ExistingCaptureCitationSource):
                            already.add(
                                (extra_src.capture_digest, extra_src.citation_role or "evidence")
                            )
                    extras = list(additional_sources)
                    for digest, c_role in carried:
                        if (digest, c_role) not in already:
                            already.add((digest, c_role))
                            extras.append(
                                ExistingCaptureCitationSource(
                                    capture_digest=digest,
                                    citation_role=None if c_role == "evidence" else c_role,
                                )
                            )
                    additional_sources = tuple(extras)
                    if capture is None:
                        capture = carried[0][0]
            if (
                isinstance(change.value, NoneValue)
                and isinstance(source, SelfSourceBody)
                and not additional_sources
            ):
                unit = "nothing" if change.value.none is None else f"no {_brief(change.value.none)}"
                self.none_evidence(info, index=index, field_name=name, unit=unit)
        snapshots = tuple(
            item
            for item in _iter_evidence_items(change.evidence)
            if isinstance(item, SnapshotEvidence)
        )
        if revises is not None and any(item.observation is None for item in snapshots):
            source, *extra = self._recite_named_snapshots(
                revises, snapshots, (source, *additional_sources)
            )
            additional_sources = tuple(extra)
        statement = AuthoringClaimStatement(
            subject=SemanticAddress.whole_artifact(path) if pending is None else pending.address,
            predicate=info.predicate,
            qualifier=None,
            object=statement_object,
            role=role,
        )
        values: dict[str, Any] = {
            "statement": statement,
            "rationale": self.request.because,
            "source": source,
            "citation_role": citation_role,
            "revises": revises,
            "dependency_drafts": ClaimDependencyDrafts(),
        }
        if additional_sources:
            values["additional_sources"] = additional_sources
        if located_at is not None:
            values["located_at"] = located_at
        # ``based_on`` resolves once the whole write is planned (resolve_based_on).
        member = ClaimAuthoringPayload(**values)
        return _Planned(
            change=change,
            claim_type=claim_type,
            used_contract=used_contract,
            index=index,
            op=change.op,
            outcome={
                "subject": subject if pending is None else None,
                "field": name,
                "predicate": info.predicate,
                # before is the revised Claim at the planning head; after is
                # the value this write sent, so it names no whole read.
                "before": summary_value(
                    before,
                    read_whole=None
                    if revises is None
                    else whole_value_read(revises, self.head.git_oid),
                ),
                "after": summary_value(shown_after),
                "revises": revises,
                "contenders_created": contenders,
                "capture": None if capture is None else capture_handle(capture),
                # Shown when the writer named it; a default role says nothing new.
                "role": change.role,
                "based_on": (),
            },
            member=member,
            capture=capture,
            slot=(path, info.predicate),
            revises=revises,
            existing=(
                ()
                if coexisting_many
                else tuple(item.claim_id for item in live if item.claim_id != revises)
            ),
            # A Subject whose id is not assigned yet has no slot to pin; a
            # coexisting ``many`` AddChange is guarded by targeted_slot_checks
            # instead of enumerating every unrelated sibling in the slot.
            pin=(
                None
                if pending is not None or coexisting_many
                else self.slot_pin(path, info.predicate)
            ),
            coexisting_many=coexisting_many,
            unchanged_outcome=unchanged,
            unchanged_digest=unchanged_digest,
            pending_subject=None if pending is None else pending.label,
            pending_value=pending_value,
        )

    def _key_restated(
        self,
        info: PredicateInfo,
        change: SetChange | AddChange,
        pending: _Bound,
        *,
        kind: str,
        written: str,
        index: int,
    ) -> _Planned | None:
        """A write of the key a pending creation states: subsumed by it, or refused.

        Creating a keyed Subject writes its key Claim, so a set of that key to
        the very value (in its canonical form) restates the creation: the
        outcome is the create, and nothing else is written. Any other value
        names a second key for one Subject, and refuses.
        """

        prefix = f"changes[{index}]"
        key = dict(pending.key)
        try:
            restated = self.literal(
                info, change.value, index=index, field_name=self.field_name(info, kind)
            ).value
        except WriteRefusalError:
            restated = None
        if (
            isinstance(change, SetChange)
            and restated is not None
            and (key.get(info.predicate) == restated)
        ):
            return _Planned(
                index=index,
                op="create",
                outcome={"subject": pending.ref, "resolved": pending.resolved},
                pending_subject=pending.label if pending.path is None else None,
            )
        create = json.dumps(
            {
                "op": "create",
                "label": "new",
                "subject_kind": kind,
                "key": shown_plain(summary_value(change.value)),
            }
        )
        raise _refuse(
            "cruxible.write.key_set_by_creation",
            f"{info.predicate} is the key {written} is created by, so this write already "
            f"states it as {_brief(key.get(info.predicate))}",
            change=index,
            repair=(
                f"Leave this change out: creating {written} writes its key. To create the "
                f"Subject by another key, write a create change: {create}"
            ),
            field_path=f"{prefix}.field",
        )

    def _subjects_retired_here(self) -> dict[str, bool]:
        """Each Subject a retire change of this write names, by path: whether ``with_claims``.

        Read once per write from its changes (an exact id or the shared
        resolver's reading); a target that does not resolve is refused by its
        own change.
        """

        if self._retired_here is None:
            found: dict[str, bool] = {}
            for position, change in enumerate(self.request.changes):
                if not isinstance(change, RetireChange) or not _names_subject(change):
                    continue
                kind, _, subject_id = str(change.target).partition("/")
                if kind not in self.vocabulary.kinds:
                    continue
                try:
                    resolution = self.resolve_ref(
                        kind, subject_id, index=position, path=f"changes[{position}].target"
                    )
                except WriteRefusalError:
                    continue
                if resolution.path is not None and resolution.via != "alias":
                    found[resolution.path] = found.get(resolution.path, False) or (
                        change.with_claims
                    )
            self._retired_here = found
        return self._retired_here

    def _is_end_part(self, holder_path: str, predicate: str) -> bool:
        """Whether ``predicate`` is a Subject-valued key part (a pair end) of the holder kind."""

        kind = subject_kind_of(holder_path)[0]
        declared = self.declared_kind(kind)
        if declared is None:
            # A grandfathered pair kind's ends stay fixed too: its retired
            # SubjectKind still names them.
            content = self.instance.blob_at(self.head.git_oid, subject_kind_path(kind))
            declared = (
                None
                if content is None
                else parse_subject_kind(content, path=subject_kind_path(kind))
            )
        if declared is None or declared.minted or predicate not in declared.keys:
            return False
        info = self.vocabulary.predicates.get(predicate)
        return info is not None and claim_value_kind(info.claim_type.value) == "subject"

    def _add_planned(self, planned: _Planned) -> None:
        """Keep one planned change, with the Claims it retires and revises."""

        self.plan.changes.append(planned)
        if planned.revises is not None:
            self._revising_claims.add(planned.revises)
        for claim in (planned.retires, *planned.retires_also):
            if claim is not None and claim not in self._retiring_claims:
                self._retiring_claims.add(claim)
                self._unoverlaid.append(claim)

    def _retiring(self) -> set[str]:
        """The Claims the changes planned so far retire (read-only: kept by ``_add_planned``)."""

        return self._retiring_claims

    def _revising(self) -> set[str]:
        """The Claims the changes planned so far revise (read-only: kept by ``_add_planned``)."""

        return self._revising_claims

    def _resolve_claim_prefix(
        self,
        raw_id: str,
        *,
        index: int,
        path: str,
        not_found_code: str = "cruxible.write.claim_not_found",
        ambiguous_code: str = "cruxible.write.claim_ambiguous",
    ) -> str:
        """Resolve a full ``CLM-<32 hex>`` or unique ``CLM-<4..31 hex>`` prefix to 32-hex."""

        bare = _bare(raw_id)
        if CLAIM_FULL_RE.fullmatch(bare):
            return bare
        if not CLAIM_PREFIX_RE.fullmatch(bare):
            raise _refuse(
                not_found_code,
                f"no accepted Claim {bare}",
                change=index,
                repair="Name a live Claim as kind/id#field or CLM-<12+ hex>",
                field_path=path,
            )
        lower = f"Claim:{bare}"
        with self.instance.bind_accepted_projection(self.head) as projection:
            rows = projection.typed.connection.execute(
                "SELECT identity FROM claims WHERE identity >= ? AND identity < ? "
                "ORDER BY identity LIMIT ?",
                (lower, lower + "\uffff", 11),
            ).fetchall()
        matches = [str(row[0]).removeprefix("Claim:") for row in rows]
        if not matches:
            raise _refuse(
                not_found_code,
                f"no accepted Claim matches prefix {bare}",
                change=index,
                repair="Name a live Claim as kind/id#field or a unique CLM-<12+ hex> handle",
                field_path=path,
            )
        if len(matches) > 1:
            candidates = distinguishing_claim_handles(matches[:10])
            raise _refuse(
                ambiguous_code,
                f"prefix {bare!r} matches {len(matches)} Claims; name a longer prefix",
                change=index,
                candidates=candidates,
                repair="Name one of the listed Claims, or pass kind/id#field",
                field_path=path,
            )
        return matches[0]

    def _resolve_slot_claim_for_rebind(
        self,
        target: SlotRef,
        *,
        index: int,
        path: str,
    ) -> str:
        """Resolve ``kind/id#field`` or ``SlotRef`` to the single live Claim to re-bind."""

        subject_ref = target.subject if target.subject is not None else self.request.subject
        if subject_ref is None:
            raise _refuse(
                "cruxible.write.subject_missing",
                "rebind target names a field without a Subject",
                change=index,
                repair="Pass kind/id#field, or set a top-level subject on the write",
                field_path=path,
            )
        owner = _named(subject_ref)
        kind, _subject_id, subject_path = self.resolve_subject(owner, index=index, path=path)
        info = self.resolve_field(kind, target.field, index=index, path=path)
        name = self.field_name(info, kind)
        live = (
            self.slot_claims(subject_path, info.predicate)
            if self.subject_exists(subject_path)
            else ()
        )
        self.check_slot_unchanged(
            index=index,
            subject=owner,
            field_name=name,
            subject_path_value=subject_path,
            predicate=info.predicate,
            live=live,
            verb="rebind",
        )
        if not live:
            raise _refuse(
                "cruxible.write.slot_empty",
                f"{owner}#{name} holds no live Claim to re-bind",
                change=index,
                repair=f"Read it first: {_render_get(self.request.surface, owner)}",
                field_path=path,
            )
        if target.value is not None:
            (wanted,) = self.expected_keys(
                info, target.value, index=index, field_name=name, path=f"{path}.value"
            )
            named = [item for item in live if _value_key(item.value) == wanted]
            if not named:
                held = [summary_value(item.value) for item in live]
                raise _refuse(
                    "cruxible.write.value_not_present",
                    f"{owner}#{name} does not hold {_brief_shown(target.value)}; "
                    f"it holds {_brief_shown(held[0] if len(held) == 1 else held)}",
                    change=index,
                    candidates=distinguishing_claim_handles([item.claim_id for item in live]),
                    repair="Name one of the values it holds, or re-bind a listed Claim by handle",
                    field_path=f"{path}.value",
                )
            live = tuple(named)
        if len(live) > 1:
            raise _refuse(
                "cruxible.write.slot_ambiguous",
                f"{owner}#{name} holds {len(live)} live Claims; name one Claim handle to re-bind",
                change=index,
                candidates=distinguishing_claim_handles([item.claim_id for item in live]),
                repair="Re-bind one of the listed Claim handles",
                field_path=path,
            )
        return live[0].claim_id

    def _live_claim(self, index: int, claim_id: str, *, path: str) -> ClaimArtifact:
        """One live Claim by ID at the head, refusing when it moved since the read."""

        content = self.instance.blob_at(self.head.git_oid, claim_path(claim_id))
        if content is None:
            raise _refuse(
                "cruxible.write.claim_not_found",
                f"no accepted Claim {claim_id}",
                change=index,
                repair="Name a live Claim; get on the Subject lists its Claim IDs",
                field_path=path,
            )
        claim = parse_claim(content, path=claim_path(claim_id))
        if claim.lifecycle.state != "live":
            raise _refuse(
                "cruxible.write.claim_not_live",
                f"{claim_id} is already {claim.lifecycle.state}",
                change=index,
                repair="Leave it out; there is nothing left to change",
                field_path=path,
            )
        if self.read_at.git_oid != self.head.git_oid:
            with self.instance.accepted_history_reader(
                at=AcceptedCoordinate.from_internal(self.head)
            ) as history:
                location = history.latest_member(claim_path(claim_id))
                if location is not None and location.sequence > self.read_sequence():
                    actor = history.generation(location.sequence).actor_id
                    raise _refuse(
                        "cruxible.write.slot_changed",
                        f"{claim_id} changed after your read: revised in generation "
                        f"{location.sequence} by {actor or 'unknown'}",
                        change=index,
                        candidates=(claim_id,),
                        repair="Read it again, then change it at the new coordinate",
                    )
        return claim

    def _capture_contract_identity(self, digest: str) -> str | None:
        """The CaptureContract identity a Capture names, as accepted state holds it."""

        try:
            envelope = capture_envelope(
                self.instance.body_store(), digest, access=_VALUE_READ_ACCESS
            )
        except (CruxibleError, ValueError):
            return None
        with self.instance.bind_accepted_projection(self.head) as projection:
            row = projection.typed.connection.execute(
                "SELECT identity FROM capture_contracts WHERE artifact_digest=?",
                (envelope.capture_contract_digest,),
            ).fetchone()
        return envelope.capture_contract_digest if row is None else str(row[0])

    def _citation_source(self, digest: str) -> str | None:
        """The workspace file (logical source id) a cited Capture observed, if any."""

        try:
            envelope = capture_envelope(
                self.instance.body_store(), digest, access=_VALUE_READ_ACCESS
            )
        except (CruxibleError, ValueError):
            return None
        source = envelope.source
        if isinstance(source, ExternalSourceReference) and source.coordinate_type in {
            FOREIGN_SOURCE_COORDINATE_TYPE,
            SNAPSHOT_SOURCE_COORDINATE_TYPE,
        }:
            return source.source_identity
        return None

    def _content_of(self, digest: str) -> str | None:
        try:
            envelope = capture_envelope(
                self.instance.body_store(), digest, access=_VALUE_READ_ACCESS
            )
        except (CruxibleError, ValueError):
            return None
        return observed_content(envelope).digest

    def expanded_changes(self) -> tuple[Change, ...]:
        """The write's changes, each ``from_capture`` re-bind expanded where it stands.

        A ``from_capture`` re-bind becomes one re-bind per live Claim citing that
        Capture, in Claim-ID order, each replacing its citation of it with the
        fresh Capture. The expanded re-binds take its place, so the write's
        outcomes, and any refusal's change index, count them one by one. Cost:
        one indexed range of the Capture's citations, capped.
        """

        changes = self.request.changes
        if not any(
            isinstance(item, RebindChange) and item.from_capture is not None for item in changes
        ):
            return changes
        expanded: list[Change] = []
        for index, change in enumerate(changes):
            if not isinstance(change, RebindChange) or change.from_capture is None:
                expanded.append(change)
                continue
            path = f"changes[{index}].from_capture"
            stale = (
                change.from_capture
                if change.from_capture.startswith("sha256:")
                else self.capture_by_handle(change.from_capture, index=index, path=path)
            )
            citing = self._live_claims_citing(stale, limit=MAX_REBIND_FROM_CAPTURE + 1)
            if not citing:
                raise _refuse(
                    "cruxible.write.capture_not_cited",
                    f"no live Claim cites {capture_handle(stale)}, so there is nothing to re-bind",
                    change=index,
                    repair="Name the Capture the Claims cite now; get on a Claim lists them",
                    field_path=path,
                )
            if len(citing) > MAX_REBIND_FROM_CAPTURE:
                raise _refuse(
                    "cruxible.write.rebind_too_many",
                    f"more than {MAX_REBIND_FROM_CAPTURE} live Claims cite "
                    f"{capture_handle(stale)}; one write re-binds at most "
                    f"{MAX_REBIND_FROM_CAPTURE}",
                    change=index,
                    repair="Re-bind them by Claim (target) across several writes",
                    field_path=path,
                )
            for claim_id in citing:
                self._rebind_from[len(expanded)] = stale
                expanded.append(RebindChange(target=claim_id, evidence=change.evidence))
        if len(expanded) > MAX_REBIND_FROM_CAPTURE:
            raise _refuse(
                "cruxible.write.rebind_too_many",
                f"the expanded write holds {len(expanded)} changes; one write holds at most "
                f"{MAX_REBIND_FROM_CAPTURE}",
                repair="Split the write: re-bind from the Capture in a write of its own",
                field_path="changes",
            )
        return tuple(expanded)

    def _live_claims_citing(self, capture_digest: str, *, limit: int) -> list[str]:
        """Live Claims citing the Capture, in ID order: one indexed range, at most ``limit``."""

        with self.instance.bind_accepted_projection(self.head) as projection:
            rows = projection.typed.connection.execute(
                "SELECT DISTINCT u.owner_key FROM citation_uses u INDEXED BY citations_by_capture "
                "JOIN claims c ON c.identity=u.owner_key "
                "WHERE u.capture_digest=? AND u.owner_kind='Claim' AND c.lifecycle='live' "
                "ORDER BY u.owner_key LIMIT ?",
                (capture_digest, limit),
            ).fetchall()
        return [str(row[0]) for row in rows]

    def rebind_change(self, index: int, change: RebindChange) -> _Planned:
        """Re-cite one live Claim on the text it rests on now; the statement stays.

        Core reads the statement, so the author never restates it. The named
        citation (by default the Claim's one citation of the evidence's file;
        for a re-bind expanded from ``from_capture``, its citation of that
        Capture) is replaced by the new text's: located own words are replaced
        by one new located own-words citation, and an older pair's located copy
        takes its own-words half with it (the same bytes). Claim law v4
        (revision 3 for a pair's collapse) admits the result as a revision of
        the same Claim. Cost: this Claim and its citations.
        """

        prefix = f"changes[{index}]"
        assert change.target is not None, "from_capture re-binds are expanded before planning"
        raw_target = change.target
        if isinstance(raw_target, SlotRef):
            claim_id = self._resolve_slot_claim_for_rebind(
                raw_target, index=index, path=f"{prefix}.target"
            )
        elif (slot := parse_claim_slot_ref(raw_target)) is not None:
            claim_id = self._resolve_slot_claim_for_rebind(
                SlotRef(subject=slot[0], field=slot[1]), index=index, path=f"{prefix}.target"
            )
        else:
            claim_id = self._resolve_claim_prefix(raw_target, index=index, path=f"{prefix}.target")
        replacing = self._rebind_from.get(index)
        retire_call = _render_write_call(self.request.surface, "retire", short_claim_id(claim_id))
        retire_repair = f"Retire it: {retire_call}"
        claim = self._live_claim(index, claim_id, path=f"{prefix}.target")
        statement = claim.statement
        evidence = change.evidence
        fresh: str | None = None
        resolved_snapshot: SnapshotSelectionObservation | None = None
        if isinstance(evidence, CaptureEvidence):
            fresh = (
                evidence.capture
                if evidence.capture.startswith("sha256:")
                else self.capture_by_handle(
                    evidence.capture, index=index, path=f"{prefix}.evidence.capture"
                )
            )
        elif isinstance(evidence, SnapshotEvidence):
            resolved_snapshot = self._observed_snapshot(evidence, index=index)
        elif evidence.observation is None:
            raise _refuse(
                "cruxible.write.file_evidence_unobserved",
                "the new text was not read on the writer's side; the daemon never reads "
                "workspace files",
                change=index,
                repair="Re-bind through the CLI, the SDK or the MCP adapter, which read the file",
                field_path=f"{prefix}.evidence",
            )
        if statement.role == "derivation":
            raise _refuse(
                "cruxible.write.rebind_unsupported",
                f"{claim_id} is "
                + (
                    "a derivation, which only its Procedure states"
                    if statement.role == "derivation"
                    else "backed by legacy evidence with no citations"
                ),
                change=index,
                repair=retire_repair,
                field_path=f"{prefix}.target",
            )
        from cruxible_core.service.evidence.attachments import claim_with_active_attachments

        citations = claim_with_active_attachments(self.instance, self.head, claim).backing.citations
        file_source = (
            resolved_snapshot.source_id
            if resolved_snapshot is not None
            else None
            if isinstance(evidence, CaptureEvidence) or evidence.observation is None
            else evidence.observation.source_id
        )
        if replacing is not None:
            named = [item for item in citations if item.capture_digest == replacing]
        elif change.citation is not None:
            wanted = change.citation.removeprefix("sha256:")
            named = [
                item for item in citations if item.citation_id.partition(":")[2].startswith(wanted)
            ]
        elif fresh is not None:
            # The Claim's one evidence citation under the fresh Capture's contract:
            # Claim law v2 revision 10 replaces a citation within its contract.
            contract = self._capture_contract_identity(fresh)
            named = [
                item
                for item in citations
                if item.origin == "independent"
                and item.role == "evidence"
                and item.capture_digest != fresh
                and self._capture_contract_identity(item.capture_digest) == contract
            ]
        else:
            # The Claim's one citation of that file: a file anchor replaces an
            # evidence citation, a section a section citation or the Claim's own
            # words located there (one located own-words Capture, or the located
            # copy of an older pair).
            named = [
                item
                for item in citations
                if (
                    (item.origin == "independent" and item.role == "evidence")
                    or (
                        isinstance(evidence, SectionEvidence)
                        and (
                            item.origin == "independent"
                            or (item.origin, item.role) == ("self_source", "copy")
                        )
                    )
                )
                and self._citation_source(item.capture_digest) == file_source
            ]
        shown = tuple(item.citation_id.partition(":")[2][:12] for item in citations)
        what = (
            f"of {capture_handle(replacing)}"
            if replacing is not None
            else f"{change.citation}"
            if change.citation
            else "under that Capture's contract"
            if fresh is not None
            else f"of {file_source}"
        )
        name_citation = (
            # A re-bind expanded from from_capture names no citation of its own:
            # this Claim is re-bound by its ID, naming the citation there.
            "Re-bind this Claim by its ID, naming one of the listed citations: "
            + _render_rebind_citation(self.request.surface, claim_id, fresh)
            if replacing is not None
            else (
                "Name one of the listed citations with "
                + _option(self.request.surface, "citation", _ID)
                + "; to switch between a workspace file and a snapshot (or a different source), "
                "use tx.update(..., cite=...) / set instead of rebind."
            )
        )
        if not named:
            raise _refuse(
                "cruxible.write.citation_not_held",
                f"{claim_id} holds no citation " + what,
                change=index,
                candidates=shown,
                repair=name_citation,
                field_path=f"{prefix}.citation",
            )
        if len(named) > 1:
            raise _refuse(
                "cruxible.write.citation_ambiguous",
                f"{claim_id} holds {len(named)} citations " + what,
                change=index,
                candidates=tuple(item.citation_id.partition(":")[2][:12] for item in named),
                repair=name_citation,
                field_path=f"{prefix}.citation",
            )
        (replaced,) = named
        info = self.vocabulary.predicates.get(statement.predicate)
        if info is None:
            raise _refuse(
                "cruxible.write.unknown_field",
                f"{claim_id} states {statement.predicate}, which no live ClaimType defines",
                change=index,
                repair=retire_repair,
                field_path=f"{prefix}.target",
            )
        subject_path_value = statement.subject.artifact_path
        subject = subject_path_value.removeprefix("subjects/").removesuffix(".json")
        kind = subject.partition("/")[0]
        field_name = self.field_name(info, kind)
        # Own words: one located own-words citation, or the located copy of an
        # older pair whose own-words half moves with it.
        own_words = replaced.role == "copy"
        replaces = {replaced.citation_id}
        source: Any
        citation_role: Literal["evidence", "copy"] | None
        values: dict[str, Any] = {}
        if fresh is not None:
            if replaced.origin != "independent" or replaced.role != "evidence":
                raise _refuse(
                    "cruxible.write.rebind_needs_capture_citation",
                    f"{replaced.citation_id.partition(':')[2][:12]} is not a Capture citation "
                    "of evidence, so a Capture cannot replace it",
                    change=index,
                    repair=(
                        "Name the Claim's evidence citation with "
                        + _option(self.request.surface, "citation", _ID)
                    ),
                    field_path=f"{prefix}.citation",
                )
            source = ExistingCaptureCitationSource(capture_digest=fresh)
            citation_role = "evidence"
        elif own_words:
            # Own words move to the section's text now. A located copy of an
            # older pair rests on the writer's own words, which cite the same
            # bytes: both are replaced by the one new citation.
            if not isinstance(evidence, SectionEvidence):
                raise _refuse(
                    "cruxible.write.rebind_needs_section",
                    f"{replaced.citation_id.partition(':')[2][:12]} locates {claim_id}'s own "
                    "words in a section, so its new text is a section",
                    change=index,
                    repair="Re-bind with section evidence (--section FILE#Heading/Path)",
                    field_path=f"{prefix}.evidence",
                )
            if requires_captured_evidence(info.claim_type):
                raise _refuse(
                    "cruxible.write.evidence_required",
                    f"{field_name} requires captured evidence; own words cannot back it",
                    change=index,
                    repair="Cite a Capture under a contract the field admits",
                    field_path=f"{prefix}.evidence",
                )
            if replaced.origin == "independent":
                content = self._content_of(replaced.capture_digest)
                replaces.update(
                    item.citation_id
                    for item in citations
                    if item.origin == "self_source"
                    and content is not None
                    and self._content_of(item.capture_digest) == content
                )
            assert isinstance(evidence, SectionEvidence) and evidence.observation is not None
            source = SelfSourceBody(content_base64=evidence.observation.selected_content_base64)
            values["located_at"] = evidence.observation
            citation_role = None
        elif replaced.origin == "independent" and replaced.role == "evidence":
            assert not isinstance(evidence, CaptureEvidence)
            source = resolved_snapshot if resolved_snapshot is not None else evidence.observation
            citation_role = "evidence"
        else:
            raise _refuse(
                "cruxible.write.rebind_needs_document_text",
                f"{replaced.citation_id.partition(':')[2][:12]} cites no workspace file text, "
                "so there is nothing to re-bind it to",
                change=index,
                repair=(
                    "Restate the Claim on new evidence with set, or retire it: "
                    f"{_render_write_call(self.request.surface, 'retire', claim_id)}"
                ),
                field_path=f"{prefix}.citation",
            )
        obj = statement.object
        authored_object: Any = obj
        authored_role = active_claim_role(statement.role)
        assert authored_role is not None
        authored = AuthoringClaimStatement(
            subject=statement.subject,
            predicate=statement.predicate,
            qualifier=statement.qualifier,
            object=authored_object,
            role=authored_role,
            effective_from=statement.effective_from,
            effective_until=statement.effective_until,
        )
        member = ClaimAuthoringPayload(
            statement=authored,
            rationale=self.request.because,
            source=source,
            citation_role=citation_role,
            revises=claim_id,
            dependency_drafts=ClaimDependencyDrafts(),
            replaces_citations=tuple(sorted(replaces, key=lambda item: item.encode("ascii"))),
            **values,
        )
        live = self.slot_claims(subject_path_value, statement.predicate, statement.qualifier)
        value = next((item.value for item in live if item.claim_id == claim_id), None)
        shown_value = summary_value(value, read_whole=whole_value_read(claim_id, self.head.git_oid))
        return _Planned(
            index=index,
            op="rebind",
            claim_type=info.claim_type,
            outcome={
                "subject": subject,
                "field": field_name,
                "predicate": statement.predicate,
                "before": shown_value,
                "after": shown_value,
                "revises": claim_id,
            },
            member=member,
            slot=(subject_path_value, statement.predicate),
            revises=claim_id,
            existing=tuple(item.claim_id for item in live if item.claim_id != claim_id),
            pin=self.slot_pin(subject_path_value, statement.predicate, statement.qualifier),
        )

    def about_change(self, index: int, change: AboutChange) -> _Planned:
        """Link (or unlink) one workspace section about Subjects: its note's next version.

        O(the change's Subjects): each resolves like any Subject reference, and
        the section's note is one path read at the head.
        """

        path = f"changes[{index}]"
        observation = change.observation
        if observation is None and change.subjects:
            raise _refuse(
                "cruxible.write.section_evidence_unobserved",
                "An about link's section must be read by the writer's adapter.",
                change=index,
                field_path=path,
                repair="Use write through the CLI, MCP or SDK beside the workspace",
            )
        source_id = observation.source_id if observation is not None else change.file
        section = change.section
        try:
            name = note_id(source_id, section)
        except ValueError as exc:
            raise _refuse(
                "cruxible.write.section_invalid",
                f"about names no addressable section: {exc}",
                change=index,
                field_path=path,
                repair="Name a catalogued file and a nonempty heading path",
            ) from exc
        note_file = note_path(name)
        content = self.instance.blob_at(self.head.git_oid, note_file)
        previous = None if content is None else parse_note(content, path=note_file)
        held = (
            set()
            if previous is None or previous.lifecycle.state != "live"
            else {item.qualified for item in previous.about}
        )

        added: set[str] = set()
        pending_creations: dict[str, SemanticAddress] = {}
        pending_labels: list[str] = []

        def resolve_link(ref: SubjectTarget, position: int) -> None:
            element = f"{path}.subjects[{position}]"
            if isinstance(ref, CreatedSubject):
                bound = self.bound(ref.created, index=index, path=element)
                if bound.path is not None:
                    added.add(
                        "Subject:" + bound.path.removeprefix("subjects/").removesuffix(".json")
                    )
                    return
                assert bound.member is not None
                if bound.member not in pending_creations:
                    pending_creations[bound.member] = bound.address
                    pending_labels.append(bound.label)
                return
            _kind, _id, subject_file = self.resolve_subject(ref, index=index, path=element)
            if subject_file.startswith("pending:"):
                bound = self._pending_paths[subject_file]
                assert bound.member is not None
                if bound.member not in pending_creations:
                    pending_creations[bound.member] = bound.address
                    pending_labels.append(bound.label)
                return
            created = subject_file in self._landed_paths
            if not (created or self.subject_exists(subject_file)):
                raise _refuse(
                    "cruxible.write.subject_not_found",
                    f"{ref} names no live Subject a note can link",
                    change=index,
                    field_path=element,
                    repair=(
                        "Link an existing Subject, or create it in this write and pass "
                        "{created: label}"
                    ),
                )
            added.add("Subject:" + subject_file.removeprefix("subjects/").removesuffix(".json"))

        def resolve_unlink(ref: str, position: int) -> str:
            element = f"{path}.unlink[{position}]"
            _kind, _id, subject_file = self.resolve_subject(ref, index=index, path=element)
            # An unlink names a Subject the note holds, live or since retired.
            if subject_file.startswith("pending:"):
                raise _refuse(
                    "cruxible.write.subject_not_found",
                    f"{ref} names a Subject being created in this write, which no note can unlink",
                    change=index,
                    field_path=element,
                    repair="Leave the unlink out; a newly created Subject is not yet linked",
                )
            return "Subject:" + subject_file.removeprefix("subjects/").removesuffix(".json")

        for i, ref in enumerate(change.subjects):
            resolve_link(ref, i)
        removed = {resolve_unlink(ref, i) for i, ref in enumerate(change.unlink)}
        overlap = sorted(added & removed, key=lambda item: item.encode("utf-8"))
        if overlap:
            names = ", ".join(item.removeprefix("Subject:") for item in overlap)
            raise _refuse(
                "cruxible.write.about_conflict",
                f"about cannot both link and unlink {names}",
                change=index,
                field_path=path,
                repair="List each Subject in subjects or unlink, not both",
            )
        after = sorted((held | added) - removed, key=lambda item: item.encode("utf-8"))
        about_creations = tuple(
            sorted(
                pending_creations.values(),
                key=lambda item: (
                    item.artifact_path.encode("utf-8"),
                    item.selector.value.encode("ascii"),
                ),
            )
        )
        if not after and not about_creations and not held:
            raise _refuse(
                "cruxible.write.note_not_found",
                f"section {section!r} of {source_id!r} has no note to unlink",
                change=index,
                field_path=path,
                repair="Leave the unlink out; nothing links this section",
            )
        if len(after) + len(about_creations) > 64:
            raise _refuse(
                "cruxible.write.about_limit",
                f"section {section!r} of {source_id!r} would link "
                f"{len(after) + len(about_creations)} Subjects (limit 64)",
                change=index,
                field_path=path,
                repair="Keep at most 64 Subjects on one note",
            )
        # Without an observation (a pure unlink of a section that may be gone)
        # the remaining links stay on the bytes the note already retains.
        member = NoteAuthoringPayload(
            source=observation if (after or about_creations) else None,
            note=name if previous is not None else None,
            about=tuple(parse_artifact_identity(item) for item in after),
            about_creations=about_creations,
        )
        return _Planned(
            index=index,
            op="about",
            outcome={
                "note": name,
                "file": source_id,
                "section": section,
                "about": None
                if (not after and pending_labels)
                else tuple(item.removeprefix("Subject:") for item in after),
            },
            member=member,
            pending_about=tuple(pending_labels),
        )

    def subject_retire_change(self, index: int, change: RetireChange) -> _Planned:
        """Retire one Subject: its shell, its key Claims (core), and its own Claims if asked.

        A Subject's retirement is its own act, never derived from its Claims.
        Its other live Claims retire only with ``with_claims`` (under the
        write's reason); otherwise the write refuses, listing them. Claims of
        other Subjects whose value is this one are never retired here: the
        write refuses, listing each with its re-point or retire. A pair whose
        end this is (its key Claim names it) is never re-pointed (its ends are
        fixed): the repair retires the pair ``with_claims`` (R5, no cascade),
        and a pair this same write retires no longer holds the end. Cost: this
        Subject's Claims and the references to it, read from the typed index.
        """

        prefix = f"changes[{index}].target"
        ref = str(change.target)
        kind, _, subject_id = ref.partition("/")
        if kind not in self.vocabulary.kinds:
            raise _refuse(
                "cruxible.write.unknown_kind",
                f"no accepted Subject kind is named {kind!r}",
                change=index,
                candidates=nearest(kind, self.vocabulary.kinds),
                repair="Use one of the listed kinds; orient names every kind",
                field_path=prefix,
            )
        resolution = self.resolve_ref(kind, subject_id, index=index, path=prefix)
        if resolution.via == "alias":
            raise _refuse(
                "cruxible.write.retire_by_alias",
                f"{ref} names no live Subject; an alias resolves it to {resolution.ref}, so "
                "retiring it would retire that Subject",
                change=index,
                candidates=() if resolution.ref is None else (resolution.ref,),
                repair=(
                    f"Name the Subject to retire by its id; {resolution.ref} is retired only "
                    "when you name it"
                ),
                field_path=prefix,
            )
        path = resolution.path
        content = None if path is None else self.instance.blob_at(self.head.git_oid, path)
        if path is None or content is None:
            raise _refuse(
                "cruxible.write.subject_not_found",
                f"{ref} names no accepted Subject",
                change=index,
                repair="Name a Subject as kind/id; orient and query list them",
                field_path=prefix,
            )
        shell = parse_subject(content, path=path)
        named = f"{kind}/{shell.subject_id}"
        if shell.lifecycle.state != "live":
            raise _refuse(
                "cruxible.write.subject_not_live",
                f"{named} is already {shell.lifecycle.state}",
                change=index,
                repair="Leave it out; there is nothing left to retire",
                field_path=prefix,
            )
        declared = self.declared_kind(kind)
        keys = frozenset(() if declared is None else declared.keys)
        retiring, revising = self._retiring(), self._revising()
        with self.instance.bind_accepted_projection(self.head) as projection:
            connection = projection.typed.connection
            own = [
                (str(row[0]), str(row[1]))
                for row in connection.execute(
                    "SELECT identity, predicate FROM claims WHERE subject_path=? "
                    "AND +lifecycle='live' ORDER BY identity",
                    (path,),
                )
                if _bare(str(row[0])) not in retiring and _bare(str(row[0])) not in revising
            ]
            incoming = [
                (str(row[0]), str(row[1]), str(row[2]))
                for row in connection.execute(
                    "SELECT identity, subject_path, predicate FROM claims "
                    "WHERE object_kind='subject' AND object_path=? AND subject_path<>? "
                    "AND +lifecycle='live' ORDER BY identity",
                    (path, path),
                )
                if _bare(str(row[0])) not in retiring and _bare(str(row[0])) not in revising
            ]
        retired_here = self._subjects_retired_here()
        pairs: list[tuple[str, str, str]] = []
        others: list[tuple[str, str, str]] = []
        for item in incoming:
            _identity, holder_path, predicate = item
            is_end = self._is_end_part(holder_path, predicate)
            if holder_path in retired_here and (is_end or retired_here[holder_path]):
                # Its holder retires in this write: an endpoint with its pair,
                # any other Claim with its Subject's with_claims.
                continue
            (pairs if is_end else others).append(item)
        incoming = [*pairs, *others]
        if incoming:
            with self.identity_view() as view:
                survivors = tuple(
                    item for item in view.alias_targets(kind, shell.subject_id) if item != path
                )
            survivor = (
                survivors[0].removeprefix("subjects/").removesuffix(".json")
                if len(survivors) == 1
                else None
            )
            lines = []
            repairs = []
            for identity, holder_path, predicate in incoming:
                holder = holder_path.removeprefix("subjects/").removesuffix(".json")
                info = self.vocabulary.predicates.get(predicate)
                field_name = (
                    predicate if info is None else self.field_name(info, holder.partition("/")[0])
                )
                claim_id = _bare(identity)
                lines.append(f"{holder} {field_name} = {named} [{claim_id}]")
                repairs.append(
                    # A pair's end is fixed for life: the pair retires instead.
                    _render_subject_retire(self.request.surface, holder)
                    if (identity, holder_path, predicate) in pairs
                    else _render_write_call(
                        self.request.surface, "set", holder, field_name, survivor
                    )
                    if survivor is not None
                    else _render_write_call(self.request.surface, "retire", claim_id)
                )
            how = (
                "Retire the pair(s) with their Claims in this write"
                if not others
                else "Retire the pair(s) with their Claims, and re-point the rest"
                if pairs and survivor is not None
                else "Retire the pair(s) with their Claims, and retire the rest"
                if pairs
                else ("Re-point" if survivor is not None else "Retire") + " each first"
            )
            raise _refuse(
                "cruxible.write.subject_referenced",
                f"{named} is the value of {len(incoming)} live Claim(s) of other Subjects, "
                "which a Subject's retirement never ends"
                + (f", {len(pairs)} of them the end of a live pair" if pairs else "")
                + ": "
                + "; ".join(lines[:_MAX_CANDIDATES]),
                change=index,
                candidates=tuple(
                    dict.fromkeys(
                        item[1].removeprefix("subjects/").removesuffix(".json")
                        if item in pairs
                        else _bare(item[0])
                        for item in incoming
                    )
                ),
                repair=how + ": " + "; ".join(dict.fromkeys(repairs[:_MAX_CANDIDATES])),
                field_path=prefix,
            )
        stated = [(identity, predicate) for identity, predicate in own if predicate not in keys]
        if stated and not change.with_claims:
            values = {
                item.identity: item.value
                for item in read_live_values(
                    self.instance, self.head, subject_paths=(path,), predicates=None
                )
            }
            listed = []
            for identity, predicate in stated:
                info = self.vocabulary.predicates.get(predicate)
                field_name = predicate if info is None else self.field_name(info, kind)
                listed.append(
                    f"{field_name} = {_brief_shown(summary_value(values.get(identity)))} "
                    f"[{_bare(identity)}]"
                )
            raise _refuse(
                "cruxible.write.subject_has_claims",
                f"{named} still holds {len(stated)} live Claim(s), which retire with it only "
                "when you say so: " + "; ".join(listed[:_MAX_CANDIDATES]),
                change=index,
                candidates=tuple(_bare(identity) for identity, _predicate in stated),
                repair=_render_subject_retire(self.request.surface, named),
                field_path=prefix,
            )
        tree = self.head_tree()
        members: list[AuthoringChangeSetMember] = []
        covered: set[str] = set()
        for identity, _predicate in stated:
            claim_id = _bare(identity)
            if claim_id in covered:
                continue
            claim_content = self.instance.blob_at(self.head.git_oid, claim_path(claim_id))
            assert claim_content is not None
            claim = parse_claim(claim_content, path=claim_path(claim_id))
            try:
                inventory = claim_retirement_inventory(
                    self.instance,
                    tree=tree,
                    coordinate=AcceptedCoordinate.from_internal(self.head),
                    claim=claim,
                )
            except ClaimRetireError as exc:
                raise _refuse(
                    "cruxible.write.retirement_closure_unsupported",
                    f"{claim_id} of {named} cannot be retired here: {exc}",
                    change=index,
                    repair="Retire what depends on it through its own governed change first",
                ) from exc
            dependents = tuple(
                sorted(
                    (
                        ClaimRetireDependent(
                            artifact_identity=item.artifact_identity,
                            predecessor_digest=item.predecessor_digest,
                            reason=change.reason,
                        )
                        for item in inventory
                    ),
                    key=lambda item: item.artifact_identity.qualified.encode("utf-8"),
                )
            )
            covered.add(claim_id)
            covered.update(item.artifact_identity.name for item in dependents)
            members.append(
                ClaimRetirementMember(retires=claim_id, reason=change.reason, dependents=dependents)
            )
        retired = shell.model_copy(
            update={
                "lifecycle": ArtifactLifecycle(
                    state="retired", predecessor_digest=subject_digest(shell).tagged
                )
            }
        )
        key_claims = [_bare(identity) for identity, predicate in own if predicate in keys]
        if change.because is not None:
            self.plan.retire_notes.append(f"Retire {named}: {change.because.strip()}")
        return _Planned(
            index=index,
            op="retire",
            outcome={
                "subject": named,
                "retired": tuple(
                    sorted((*covered, *key_claims), key=lambda item: item.encode("ascii"))
                ),
            },
            member=SubjectAuthoringPayload(subject=retired),
            retires_also=tuple(sorted((*covered, *key_claims))),
            extra_members=tuple(members),
        )

    def retire_target(
        self, index: int, change: RetireChange
    ) -> tuple[str, str | None, str | None, str | None, object, _TargetedSlotCheck | None]:
        """The live Claim a retire names: (claim, subject, field, predicate, value, check)."""

        prefix = f"changes[{index}].target"
        target = change.target
        if isinstance(target, str) and (parsed_slot := parse_claim_slot_ref(target)) is not None:
            target = SlotRef(subject=parsed_slot[0], field=parsed_slot[1])
        if isinstance(target, SlotRef):
            owner = _named(target.subject)
            kind, _subject_id, path = self.resolve_subject(
                owner, index=index, path=f"{prefix}.subject"
            )
            info = self.resolve_field(kind, target.field, index=index, path=f"{prefix}.field")
            name = self.field_name(info, kind)
            exists = self.subject_exists(path)
            if (
                target.value is not None
                and change.expect is None
                and info.claim_type.cardinality == "many"
            ):
                expected_map = self.expected_keys(
                    info, target.value, index=index, field_name=name, path=f"{prefix}.value"
                )
                wanted, wanted_shown = next(iter(expected_map.items()))
                targeted = (
                    self.slot_claims_for_value(path, info.predicate, info, wanted_shown)
                    if exists
                    else ()
                )
                if targeted is not None:
                    named = tuple(item for item in targeted if _value_key(item.value) == wanted)
                    self._check_targeted_slot_unchanged(
                        index=index,
                        subject=owner,
                        field_name=name,
                        subject_path_value=path,
                        predicate=info.predicate,
                        info=info,
                        shown_value=wanted_shown,
                        wanted=wanted,
                        head_claims=targeted,
                        verb="retire",
                    )
                    if not named:
                        if not exists or not self._slot_has_any_live_claim(path, info.predicate):
                            raise _refuse(
                                "cruxible.write.slot_empty",
                                f"{owner} {name} holds no live value to retire",
                                change=index,
                                repair=f"Read it first: {_render_get(self.request.surface, owner)}",
                                field_path=prefix,
                            )
                        sample = self._slot_sample_claims(
                            path, info.predicate, limit=_MAX_CANDIDATES
                        )
                        held = [summary_value(item.value) for item in sample]
                        raise _refuse(
                            "cruxible.write.value_not_present",
                            f"{owner} {name} does not hold {_brief_shown(target.value)}; "
                            f"it holds {_brief_shown(held[0] if len(held) == 1 else held)}",
                            change=index,
                            candidates=tuple(item.claim_id for item in sample),
                            repair=(
                                "Name one of the values it holds, or retire a listed Claim by ID"
                            ),
                            field_path=f"{prefix}.value",
                        )
                    if len(named) > 1:
                        raise _refuse(
                            "cruxible.write.slot_ambiguous",
                            f"{owner} {name} holds {len(named)} values; name the one to retire",
                            change=index,
                            candidates=tuple(item.claim_id for item in named),
                            repair=(
                                "Name the value to retire, or retire one of the listed Claims by ID"
                            ),
                            field_path=prefix,
                        )
                    targeted_check = _TargetedSlotCheck(
                        op="retire",
                        subject_path=path,
                        predicate=info.predicate,
                        info=info,
                        shown_value=wanted_shown,
                        qualifier=None,
                        expected_claims=_slot_claim_sig(targeted, wanted),
                    )
                    self.plan.targeted_slot_checks.append(targeted_check)
                    return (
                        named[0].claim_id,
                        owner,
                        name,
                        info.predicate,
                        named[0].value,
                        targeted_check,
                    )
            live = self.slot_claims(path, info.predicate) if exists else ()
            # A slot that moved since the read is named as moved first, before
            # what it holds now makes the retire empty or ambiguous.
            self.check_expected(
                index=index,
                label=f"{owner} {name}",
                info=info,
                field_name=name,
                expect=change.expect,
                live=live,
            )
            self.check_slot_unchanged(
                index=index,
                subject=owner,
                field_name=name,
                subject_path_value=path,
                predicate=info.predicate,
                live=live,
                verb="retire",
            )
            if not live:
                raise _refuse(
                    "cruxible.write.slot_empty",
                    f"{owner} {name} holds no live value to retire",
                    change=index,
                    repair=f"Read it first: {_render_get(self.request.surface, owner)}",
                    field_path=prefix,
                )
            if target.value is not None:
                # One value of the field, named as it reads: the live Claim
                # holding it, whether the field holds one value or many.
                (wanted,) = self.expected_keys(
                    info, target.value, index=index, field_name=name, path=f"{prefix}.value"
                )
                matched = [item for item in live if _value_key(item.value) == wanted]
                if not matched:
                    held = [summary_value(item.value) for item in live]
                    raise _refuse(
                        "cruxible.write.value_not_present",
                        f"{owner} {name} does not hold {_brief_shown(target.value)}; "
                        f"it holds {_brief_shown(held[0] if len(held) == 1 else held)}",
                        change=index,
                        candidates=tuple(item.claim_id for item in live),
                        repair="Name one of the values it holds, or retire a listed Claim by ID",
                        field_path=f"{prefix}.value",
                    )
                live = tuple(matched)
            if len(live) > 1:
                raise _refuse(
                    "cruxible.write.slot_ambiguous",
                    f"{owner} {name} holds {len(live)} values; name the one to retire",
                    change=index,
                    candidates=tuple(item.claim_id for item in live),
                    repair="Name the value to retire, or retire one of the listed Claims by ID",
                    field_path=prefix,
                )
            return live[0].claim_id, owner, name, info.predicate, live[0].value, None
        claim_id = self._resolve_claim_prefix(target, index=index, path=prefix)
        content = self.instance.blob_at(self.head.git_oid, claim_path(claim_id))
        if content is None:
            raise _refuse(
                "cruxible.write.claim_not_found",
                f"no accepted Claim {claim_id}",
                change=index,
                repair="Name a live Claim; get on the Subject lists its Claim IDs",
                field_path=prefix,
            )
        claim = parse_claim(content, path=claim_path(claim_id))
        if claim.lifecycle.state != "live":
            raise _refuse(
                "cruxible.write.claim_not_live",
                f"{claim_id} is already {claim.lifecycle.state}",
                change=index,
                repair="Leave it out; there is nothing left to retire",
                field_path=prefix,
            )
        subject = claim.statement.subject.artifact_path.removeprefix("subjects/").removesuffix(
            ".json"
        )
        kind = subject.split("/", 1)[0]
        retired_info = self.vocabulary.predicates.get(claim.statement.predicate)
        name = (
            claim.statement.predicate
            if retired_info is None
            else self.field_name(retired_info, kind)
        )
        if self.read_at.git_oid != self.head.git_oid:
            with self.instance.accepted_history_reader(
                at=AcceptedCoordinate.from_internal(self.head)
            ) as history:
                location = history.latest_member(claim_path(claim_id))
                if location is not None and location.sequence > self.read_sequence():
                    actor = history.generation(location.sequence).actor_id
                    raise _refuse(
                        "cruxible.write.slot_changed",
                        f"{claim_id} changed after your read: revised in generation "
                        f"{location.sequence} by {actor or 'unknown'}",
                        change=index,
                        candidates=(claim_id,),
                        repair="Read it again, then retire it at the new coordinate",
                    )
        live = self.slot_claims(
            claim.statement.subject.artifact_path,
            claim.statement.predicate,
            claim.statement.qualifier,
        )
        if change.expect is not None:
            if retired_info is None:
                raise _refuse(
                    "cruxible.write.unknown_field",
                    f"{claim_id} states {claim.statement.predicate}, which no live ClaimType "
                    "defines, so its values cannot be compared",
                    change=index,
                    repair="Retire it without expect",
                    field_path=f"changes[{index}].expect",
                )
            self.check_expected(
                index=index,
                label=f"{subject} {name}",
                info=retired_info,
                field_name=name,
                expect=change.expect,
                live=live,
            )
        value = next((item.value for item in live if item.claim_id == claim_id), None)
        return claim_id, subject, name, claim.statement.predicate, value, None

    def retire_change(self, index: int, change: RetireChange) -> _Planned:
        if _names_subject(change):
            return self.subject_retire_change(index, change)
        claim_id, subject, name, predicate, value, targeted_check = self.retire_target(
            index, change
        )
        content = self.instance.blob_at(self.head.git_oid, claim_path(claim_id))
        assert content is not None
        claim = parse_claim(content, path=claim_path(claim_id))
        tree = self.head_tree()
        try:
            inventory = claim_retirement_inventory(
                self.instance,
                tree=tree,
                coordinate=AcceptedCoordinate.from_internal(self.head),
                claim=claim,
            )
        except ClaimRetireError as exc:
            raise _refuse(
                "cruxible.write.retirement_closure_unsupported",
                f"{claim_id} cannot be retired here: {exc}",
                change=index,
                repair="Retire what depends on it through its own governed change first",
            ) from exc
        dependents = tuple(
            sorted(
                (
                    ClaimRetireDependent(
                        artifact_identity=item.artifact_identity,
                        predecessor_digest=item.predecessor_digest,
                        reason=change.reason,
                    )
                    for item in inventory
                ),
                key=lambda item: item.artifact_identity.qualified.encode("utf-8"),
            )
        )
        if change.because is not None:
            self.plan.retire_notes.append(f"Retire {claim_id}: {change.because.strip()}")
        return _Planned(
            index=index,
            op="retire",
            outcome={
                "subject": subject,
                "field": name,
                "predicate": predicate,
                "before": summary_value(
                    value, read_whole=whole_value_read(claim_id, self.head.git_oid)
                ),
                "after": None,
                "claim": claim_id,
                "retired": tuple(item.artifact_identity.name for item in dependents),
            },
            member=ClaimRetirementMember(
                retires=claim_id, reason=change.reason, dependents=dependents
            ),
            retires=claim_id,
            pin=(
                None
                if targeted_check is not None
                else self.slot_pin(
                    claim.statement.subject.artifact_path,
                    claim.statement.predicate,
                    claim.statement.qualifier,
                )
            ),
        )

    @timed_phase("plan")
    def build(self) -> _Plan:
        self._plan_definitions()
        self._plan_sources()
        # Retirements first, so a set in the same write sees what it leaves;
        # then creations, so a change names a created Subject in any order --
        # a pair's ends before the pair (``_creates_in_key_order``). A Subject's
        # retirement is planned last: what the write's other changes retire or
        # revise no longer references it.
        order = sorted(
            enumerate(self.expanded_changes()),
            key=lambda item: (
                3
                if isinstance(item[1], RetireChange) and _names_subject(item[1])
                else 0
                if isinstance(item[1], RetireChange)
                else 1
                if isinstance(item[1], CreateChange)
                else 2,
                item[0],
            ),
        )
        order = _creates_in_key_order(order)
        touched: dict[str, int] = {}
        slots: dict[tuple[str, str], int] = {}
        non_repin_touched_claims: set[str] = set()
        non_repin_touched_slots: set[tuple[str, str, str | None]] = set()
        all_touched_slots: set[tuple[str, str, str | None]] = set()
        rebind_planned: dict[str, _Planned] = {}
        repin_entries: list[tuple[int, RepinChange]] = []
        for index, change in order:
            if isinstance(change, RepinChange):
                repin_entries.append((index, change))
                continue
            if isinstance(change, CreateChange):
                self._add_planned(self.create_change(index, change))
                continue
            if isinstance(change, RetireChange):
                planned = self.retire_change(index, change)
            elif isinstance(change, RebindChange):
                planned = self.rebind_change(index, change)
            elif isinstance(change, AboutChange):
                planned = self.about_change(index, change)
            else:
                planned = self.claim_change(index, change)
            is_pure_rebind = (
                isinstance(change, RebindChange)
                and planned.revises is not None
                and planned.retires is None
                and not planned.retires_also
                and isinstance(planned.member, ClaimAuthoringPayload)
                and bool(planned.member.replaces_citations)
            )
            if is_pure_rebind and (previous := rebind_planned.get(planned.revises or "")):
                first = previous.member
                current = planned.member
                assert isinstance(first, ClaimAuthoringPayload)
                assert isinstance(current, ClaimAuthoringPayload)
                if set(first.replaces_citations).isdisjoint(current.replaces_citations):
                    assert not isinstance(current.source, InheritedBackingSource)
                    binding = AdditionalRebind(
                        source=current.source,
                        located_at=current.located_at,
                        replaces_citations=current.replaces_citations,
                    )
                    previous.member = first.model_copy(
                        update={
                            "replaces_citations": tuple(
                                sorted((*first.replaces_citations, *current.replaces_citations))
                            ),
                            "additional_rebinds": (*first.additional_rebinds, binding),
                        }
                    )
                    # Keep a result per requested change. The first member owns the
                    # slot pin and its verdict, so no fallback slot read is needed.
                    planned.member = None
                    planned.slot = None
                    planned.pin = None
                    planned.outcome["claim"] = planned.revises
                    self._add_planned(planned)
                    continue
            for claim in (planned.retires, planned.revises, *planned.retires_also):
                if claim is None:
                    continue
                if claim in touched:
                    raise _refuse(
                        "cruxible.write.claim_changed_twice",
                        f"changes {touched[claim]} and {index} both change {claim}",
                        change=index,
                        repair="Keep one change per Claim in a write",
                    )
                touched[claim] = index
                if is_pure_rebind and claim == planned.revises:
                    rebind_planned[claim] = planned
                else:
                    non_repin_touched_claims.add(claim)
            if planned.pin is not None and (
                planned.member is not None or planned.retires is not None
            ):
                pin_slot = (
                    planned.pin.subject_path,
                    planned.pin.predicate,
                    planned.pin.qualifier,
                )
                all_touched_slots.add(pin_slot)
                if not is_pure_rebind:
                    non_repin_touched_slots.add(pin_slot)
            if planned.slot is not None and planned.member is not None:
                slot_qual = (
                    planned.member.statement.qualifier
                    if isinstance(planned.member, ClaimAuthoringPayload)
                    else None
                )
                member_slot = (planned.slot[0], planned.slot[1], slot_qual)
                all_touched_slots.add(member_slot)
                if not is_pure_rebind:
                    non_repin_touched_slots.add(member_slot)
            if isinstance(change, SetChange) and planned.slot is not None:
                if planned.slot in slots:
                    subject = planned.outcome["subject"]
                    if subject is None and isinstance(change.subject, CreatedSubject):
                        # Not named until lowering: the create it names, by label and kind.
                        bound = self.plan.labels.get(change.subject.created)
                        subject = f"{{created: {change.subject.created}}}" + (
                            f" ({bound.kind})" if bound is not None else ""
                        )
                    raise _refuse(
                        "cruxible.write.slot_set_twice",
                        f"changes {slots[planned.slot]} and {index} both set "
                        f"{subject} {planned.outcome['field']}",
                        change=index,
                        repair="Keep one set per field in a write",
                    )
                slots[planned.slot] = index
            self._add_planned(planned)
        if repin_entries:
            self._plan_repins(
                repin_entries,
                base_index=len(order),
                touched=touched,
                non_repin_touched_claims=non_repin_touched_claims,
                non_repin_touched_slots=non_repin_touched_slots,
                all_touched_slots=all_touched_slots,
                rebind_planned=rebind_planned,
            )
        self.plan.changes.sort(key=lambda item: item.index)
        self.resolve_based_on()
        return self.plan

    def _plan_repins(
        self,
        repin_entries: Sequence[tuple[int, RepinChange]],
        *,
        base_index: int,
        touched: dict[str, int],
        non_repin_touched_claims: set[str],
        non_repin_touched_slots: set[tuple[str, str, str | None]],
        all_touched_slots: set[tuple[str, str, str | None]],
        rebind_planned: Mapping[str, _Planned],
    ) -> None:
        from collections import ChainMap
        from contextlib import ExitStack

        from cruxible_client.contracts.authoring.models import ClaimTypeSuccessionMember
        from cruxible_client.contracts.repin import MAX_REPIN_CHANGES, RepinRequest
        from cruxible_core.authoring.lowering import (
            AuthoringLoweringError,
            _based_on_of,
            lower_authoring,
        )
        from cruxible_core.service.authoring.repin import (
            RepinNeedsWorkspaceError,
            _check_staged_citation_only_rebind,
            _subject_ref_of,
            build_repin_member,
            plan_repins_for_write,
        )
        from cruxible_core.service.evidence.evidence import ClaimVerdictReadContext
        from cruxible_core.storage.cas import dry_run_bodies
        from cruxible_core.storage.read_positions import read_request

        evaluation_time = utc_now()
        request_entries = tuple(
            (
                change_index,
                RepinRequest(
                    targets=change.targets,
                    all_stale=change.all_stale,
                    from_upstream=change.from_upstream,
                    allow_value_changed=change.allow_value_changed,
                    because=self.request.because,
                    dry_run=self.request.dry_run,
                    accept=self.request.accept,
                    at=self.request.at,
                    surface=self.request.surface,
                    full_coordinate=self.request.full_coordinate,
                    full_ids=self.request.full_ids,
                    workspace_observation=self.request.workspace_observation,
                ),
            )
            for change_index, change in repin_entries
        )
        staged_rebinds: dict[str, ClaimArtifact] = {}
        staged_source_tree: dict[str, bytes] | None = None
        with ExitStack() as stack:
            rebind_claim_members = [
                planned_rb.member
                for planned_rb in rebind_planned.values()
                if planned_rb.member is not None
            ]
            if (
                rebind_claim_members
                and self._actor is not None
                and self._timestamp is not None
                and self._operation is not None
            ):
                virtual_sizes = (
                    _dry_run_snapshot_sizes(self.request) if self.request.dry_run else None
                )
                from cruxible_core.indexes.history.history_index import detached_history_reads

                stack.enter_context(dry_run_bodies(virtual_sizes=virtual_sizes or None))
                stack.enter_context(read_request(self.instance))
                stack.enter_context(detached_history_reads())
                stack.enter_context(self.instance.capture_verification_request())
                rebind_members: list[AuthoringChangeSetMember] = sorted(
                    (*self.plan.source_members, *rebind_claim_members),
                    key=lambda member: authoring_member_identity(member).encode("utf-8"),
                )
                rebind_payload = ChangeSetAuthoringPayload(
                    members=tuple(rebind_members),
                    rationale=self.request.because,
                )
                rebind_coord = _coordinator(self.instance, ())
                draft_intent = rebind_coord._draft_intent(  # noqa: SLF001
                    actor=self._actor,
                    payload=rebind_payload,
                    canonical_timestamp=self._timestamp,
                    at=AcceptedCoordinate.from_internal(self.head),
                    reference_expectations=None,
                    intent_id=self._operation,
                )
                try:
                    lowered_rebinds = lower_authoring(
                        self.instance,
                        intent=draft_intent,
                        actor_id=self._actor.actor_id,
                    )
                except AuthoringLoweringError as exc:
                    repair_desc = exc.repairs[0].description if exc.repairs else None
                    raise _refuse(
                        exc.code,
                        exc.message,
                        repair=repair_desc or "Fix the rebind change and retry.",
                    ) from exc
                changed_map = dict(lowered_rebinds.changed_members)
                staged_source_tree = changed_map
                lazy_head_tree = ClaimVerdictReadContext(self.instance, self.head).tree
                overlay_tree: Mapping[str, bytes] = ChainMap(changed_map, cast(Any, lazy_head_tree))
                body_store = self.instance.body_store()
                for cid, planned_rb in rebind_planned.items():
                    c_path = claim_path(cid)
                    rebound_raw = changed_map.get(c_path)
                    if rebound_raw is None:
                        continue
                    head_raw = lazy_head_tree.get(c_path)
                    if head_raw is None:
                        non_repin_touched_claims.add(cid)
                        continue
                    head_claim = parse_claim(head_raw, path=c_path)
                    rebound_claim = parse_claim(rebound_raw, path=c_path)
                    rebind_ok, mismatch_msg = _check_staged_citation_only_rebind(
                        self.instance,
                        base=self.head,
                        candidate_base_tree=overlay_tree,
                        head_claim=head_claim,
                        staged_claim=rebound_claim,
                        store=body_store,
                        staged_paths=frozenset(changed_map),
                    )
                    if not rebind_ok:
                        if mismatch_msg is not None:
                            raise _refuse(
                                "cruxible.claim.rebind_unmatched",
                                mismatch_msg,
                                change=planned_rb.index,
                                repair=(
                                    "Re-bind onto evidence with the same role, origin, and "
                                    "CaptureContract (the same file, snapshot source, or Capture "
                                    "contract). To switch between a workspace file and a snapshot "
                                    "(or another source), use tx.update(..., cite=...) or set/add "
                                    "on the new evidence, or retire the Claim."
                                ),
                            )
                        non_repin_touched_claims.add(cid)
                    else:
                        staged_rebinds[cid] = rebound_claim
            elif rebind_planned:
                non_repin_touched_claims.update(rebind_planned)

            planner, rplan, required_ws, ws_refusal = plan_repins_for_write(
                self.instance,
                head=self.head,
                read_at=self.read_at,
                evaluation_time=evaluation_time,
                entries=request_entries,
                request_id=self._request_id,
                staged_rebinds=staged_rebinds or None,
                staged_source_tree=staged_source_tree,
            )
        self.plan.repin_planners.append(planner)
        if staged_rebinds:
            self.plan.uses_staged_rebinds = True

        # Include qualified slots of every non-rebind retired/revised Claim (including
        # individual Claim retirements and Subject retirements via ``retires_also``).
        for touched_cid in non_repin_touched_claims:
            touched_claim = planner._claim(touched_cid)
            if touched_claim is not None:
                t_slot = (
                    touched_claim.statement.subject.artifact_path,
                    touched_claim.statement.predicate,
                    touched_claim.statement.qualifier,
                )
                non_repin_touched_slots.add(t_slot)
                all_touched_slots.add(t_slot)
        for rb_cid in rebind_planned:
            rb_claim = planner._claim(rb_cid)
            if rb_claim is not None:
                all_touched_slots.add(
                    (
                        rb_claim.statement.subject.artifact_path,
                        rb_claim.statement.predicate,
                        rb_claim.statement.qualifier,
                    )
                )

        succeeded_predicates: set[str] = {
            def_member.successor.identity.name
            for def_member in self.plan.definition_members
            if isinstance(def_member, ClaimTypeSuccessionMember)
            and def_member.successor.lifecycle.predecessor_digest is not None
        }

        def _check_claim_conflicts(change_index: int, cid: str) -> None:
            if cid in touched:
                raise _refuse(
                    "cruxible.write.claim_changed_twice",
                    f"changes {touched[cid]} and {change_index} both change {cid}",
                    change=change_index,
                    repair="Keep one change per Claim in a write",
                )
            loaded = planner._claim(cid)
            if loaded is None:
                return
            sub_path = loaded.statement.subject.artifact_path
            pred = loaded.statement.predicate
            qual = loaded.statement.qualifier
            if (sub_path, pred, qual) in all_touched_slots:
                raise _refuse(
                    "cruxible.repin.slot_changed_in_same_write",
                    f"repin target {cid} shares slot {sub_path}#{pred} with another "
                    "change in the same write",
                    change=change_index,
                    repair=(
                        "Settle the slot change first or update this Claim directly instead of "
                        "repinning it."
                    ),
                )
            if pred in succeeded_predicates:
                raise _refuse(
                    "cruxible.repin.upstream_changed_in_same_write",
                    f"repin target {cid} uses ClaimType {pred!r}, which is succeeded "
                    "in the same write",
                    change=change_index,
                    repair="Settle the ClaimType succession first, then repin dependent Claims.",
                )
            for pin in _based_on_of(loaded):
                upstream_id = pin.target.name
                if upstream_id in non_repin_touched_claims:
                    raise _refuse(
                        "cruxible.repin.upstream_changed_in_same_write",
                        f"repin target {cid} depends on {upstream_id}, which is modified in the "
                        "same write",
                        change=change_index,
                        repair="Settle the upstream Claim first, then repin dependents "
                        "(or revise the dependent with explicit based_on= in this write).",
                    )
                up_claim = planner._claim(upstream_id)
                if up_claim is not None:
                    u_slot = (
                        up_claim.statement.subject.artifact_path,
                        up_claim.statement.predicate,
                        up_claim.statement.qualifier,
                    )
                    if u_slot in non_repin_touched_slots or (
                        up_claim.statement.predicate in succeeded_predicates
                    ):
                        raise _refuse(
                            "cruxible.repin.upstream_changed_in_same_write",
                            f"repin target {cid} depends on slot "
                            f"{u_slot[0]}#{u_slot[1]}, which is modified in the same write",
                            change=change_index,
                            repair="Settle the upstream change first, then repin dependents "
                            "(or revise the dependent with explicit based_on= in this write).",
                        )

        # Check every resolved ``from_upstream`` target and every explicitly/slot/subject
        # selected Claim BEFORE filtering out fresh Claims at the starting head.
        for change_index, upstream_id in rplan.from_upstreams:
            if upstream_id in non_repin_touched_claims:
                raise _refuse(
                    "cruxible.repin.upstream_changed_in_same_write",
                    f"repin from_upstream {upstream_id} is modified in the same write",
                    change=change_index,
                    repair="Settle the upstream Claim first, then repin dependents.",
                )
            up_claim = planner._claim(upstream_id)
            if up_claim is not None:
                u_slot = (
                    up_claim.statement.subject.artifact_path,
                    up_claim.statement.predicate,
                    up_claim.statement.qualifier,
                )
                if u_slot in non_repin_touched_slots or (
                    up_claim.statement.predicate in succeeded_predicates
                ):
                    raise _refuse(
                        "cruxible.repin.upstream_changed_in_same_write",
                        f"repin from_upstream slot {u_slot[0]}#{u_slot[1]} is modified in the "
                        "same write",
                        change=change_index,
                        repair="Settle the upstream change first, then repin dependents.",
                    )
        checked_resolved: set[str] = set()
        for change_index, cid in rplan.resolved_claims:
            if cid in checked_resolved:
                continue
            checked_resolved.add(cid)
            _check_claim_conflicts(change_index, cid)

        if required_ws:
            refusal = ws_refusal or WriteRefusal(
                code="cruxible.repin.citation_drifted",
                message=(
                    "Fresh workspace observation is required to verify affected workspace "
                    "citations."
                ),
                repair=(
                    "Supply a scoped workspace_observation covering the required workspace sources."
                ),
                change=repin_entries[0][0],
            )
            raise RepinNeedsWorkspaceError(
                refusal=refusal,
                required_workspace_sources=tuple(sorted(required_ws)),
            )

        planned_items = [
            (rplan.claim_origins.get(item.claim_id, repin_entries[0][0]), item)
            for item in rplan.eligible.values()
        ]
        if len(self.plan.changes) + len(planned_items) > MAX_REPIN_CHANGES:
            raise _refuse(
                "cruxible.write.too_many_changes",
                f"the expanded write holds {len(self.plan.changes) + len(planned_items)} changes; "
                f"one write holds at most {MAX_REPIN_CHANGES}",
                repair="Split the repin targets across smaller transactions",
                field_path="changes",
            )

        next_idx = base_index
        for change_index, item in planned_items:
            cid = item.claim_id
            _check_claim_conflicts(change_index, cid)
            sub_path = item.claim.statement.subject.artifact_path
            own_slot = (sub_path, item.predicate)
            for _u_id, u_sub_path, u_pred, u_qual, _u_live in item.upstream_slots:
                if (
                    u_sub_path,
                    u_pred,
                    u_qual,
                ) in non_repin_touched_slots or u_pred in succeeded_predicates:
                    raise _refuse(
                        "cruxible.repin.upstream_changed_in_same_write",
                        f"repin target {cid} depends on slot {u_sub_path}#{u_pred}, which is "
                        "modified in the same write",
                        change=change_index,
                        repair="Settle the upstream change first, then repin dependents "
                        "(or revise the dependent with explicit based_on= in this write).",
                    )
            touched[cid] = change_index
            member = build_repin_member(item, because=self.request.because)
            subject_ref = (
                _subject_ref_of(sub_path) if sub_path.startswith("subjects/") else sub_path
            )
            existing_siblings = tuple(
                other
                for other in sorted(
                    (o for o in item.slot_live_claims if o != cid),
                    key=lambda val: val.encode("ascii"),
                )
            )
            from cruxible_core.service.discovery.claim_lines import served_claim_value

            raw_value = served_claim_value(item.claim.statement.object)
            shown_value = summary_value(
                raw_value, read_whole=whole_value_read(cid, self.head.git_oid)
            )
            planned_repin = _Planned(
                index=next_idx,
                source_index=change_index,
                op="repin",
                outcome={
                    "subject": subject_ref,
                    "field": item.field,
                    "predicate": item.predicate,
                    "before": shown_value,
                    "after": shown_value,
                    "claim": cid,
                    "revises": cid,
                    "based_on": item.based_on,
                },
                member=member,
                slot=own_slot,
                revises=cid,
                existing=existing_siblings,
                repin_planned=item,
            )
            next_idx += 1
            self._add_planned(planned_repin)


def _first_cycle(edges: Mapping[int, set[int]]) -> tuple[int, ...]:
    """The first cycle in ``edges`` (change index to the changes it rests on), else empty."""

    state: dict[int, int] = {}
    stack: list[int] = []

    def visit(node: int) -> tuple[int, ...]:
        state[node] = 1
        stack.append(node)
        for nxt in sorted(edges.get(node, ())):
            if state.get(nxt) == 1:
                return tuple(sorted(stack[stack.index(nxt) :]))
            if nxt not in state:
                found = visit(nxt)
                if found:
                    return found
        stack.pop()
        state[node] = 2
        return ()

    for node in sorted(edges):
        if node not in state:
            found = visit(node)
            if found:
                return found
    return ()


# -- lowering the plan onto one change set ----------------------------------------


@dataclass(frozen=True)
class _Lowered:
    payload: AuthoringPayload
    claim_ids: tuple[str, ...]
    identity_by_change: dict[int, str]
    # Maps canonical member identity back to the caller's original request change index
    # (distinct from synthetic expansion indices used for expanded repins).
    request_change_by_identity: dict[str, int] = field(default_factory=dict)
    # Every accepted Claim the write revises, retires or dispositions, pinned to
    # the version planning read: admission refuses when one has moved since.
    expectations: tuple[AuthoringReferenceExpectation | AuthoringSlotExpectation, ...] = ()
    # Member identities of ``cardinality='many'`` AddChange members allowed to
    # leave untouched siblings coexisting without full-slot enumeration.
    coexisting_many_identities: tuple[str, ...] = ()


class _CoexistingManyDispositions(tuple[str, ...]):
    """Sentinel sequence passed to ``_with_dispositions`` for coexisting ``many`` adds."""


_COEXISTING_COLLECTOR: ContextVar[list[str] | None] = ContextVar(
    "_COEXISTING_COLLECTOR", default=None
)


def _with_dispositions(
    member: ClaimAuthoringPayload, claim_ids: Sequence[str]
) -> ClaimAuthoringPayload:
    updated = member.model_copy(
        update={
            "existing_claim_dispositions": tuple(
                AuthoringExistingClaimDisposition(claim_id=claim_id, disposition="not_tested")
                for claim_id in sorted(set(claim_ids), key=lambda item: item.encode("ascii"))
            )
        }
    )
    if isinstance(claim_ids, _CoexistingManyDispositions):
        collector = _COEXISTING_COLLECTOR.get()
        if collector is not None:
            collector.append(authoring_member_identity(updated))
    return updated


@timed_phase("lower")
def _lower(
    plan: _Plan,
    *,
    because: str,
    planned_at: AcceptedProjectionCoordinate,
    read_at: AcceptedProjectionCoordinate | None = None,
    operation: str,
) -> _Lowered:
    """Fold the plan into one change set, filling every disposition the slot law demands.

    A new Claim must disposition every live Claim of its slot when it is staged.
    Lowering stages Claim members in their canonical (identity) order, so a
    sibling added earlier in the same set is live by then: two ``add`` changes
    on one many-valued field need the second to disposition the first. The
    sibling has no ID until the coordinator mints it, so the IDs are minted
    here, in the coordinator's own order, and handed to it. ``operation`` is
    the intent id the change set is submitted (or previewed) under: a key
    Claim a creation states takes its id from it (``subject_key_claim_id``).
    """

    drafts: list[tuple[int | None, AuthoringChangeSetMember]] = [
        (None, def_member) for def_member in plan.definition_members
    ]
    definition_identities = {
        authoring_member_identity(def_member) for def_member in plan.definition_members
    }
    drafts.extend((None, source_member) for source_member in plan.source_members)
    drafts.extend(
        (plan.creation_changes.get(creation.member_identity), creation)
        for creation in plan.pending.values()
    )
    for item in plan.changes:
        if item.member is not None:
            drafts.append((item.index, item.member))
        # A Subject retirement's Claim retirements: members of no one change's.
        drafts.extend((None, member) for member in item.extra_members)
    by_identity: dict[str, tuple[int | None, AuthoringChangeSetMember]] = {}
    for index, member in drafts:
        identity = authoring_member_identity(member)
        if identity in by_identity:
            raise _refuse(
                "cruxible.write.duplicate_change",
                f"change {index} repeats change {by_identity[identity][0]}",
                change=index,
                repair="Leave the repeated change out",
            )
        by_identity[identity] = (index, member)
    ordered = sorted(by_identity, key=lambda item: item.encode("utf-8"))
    planned_by_index = {item.index: item for item in plan.changes}
    claim_ids: list[str] = []
    minted: dict[str, str] = {}
    for identity in ordered:
        index, member = by_identity[identity]
        if isinstance(member, ClaimAuthoringPayload) and member.revises is None:
            minted[identity] = new_claim_id()
            claim_ids.append(minted[identity])
    identity_by_change = {
        index: identity for identity, (index, _member) in by_identity.items() if index is not None
    }
    members: list[AuthoringChangeSetMember] = []
    pins: dict[int, _SlotPin] = {}
    for identity in ordered:
        index, member = by_identity[identity]
        if index is not None:
            planned = planned_by_index[index]
            if planned.pin is not None:
                pins[len(members)] = planned.pin
            if isinstance(member, ClaimAuthoringPayload) and any(
                not isinstance(target, str) for target in planned.based_on_targets or ()
            ):
                # A pin on a Claim this same write makes names the id minted
                # above, or the key Claim's id under this operation.
                ids = tuple(
                    sorted(
                        {
                            target
                            if isinstance(target, str)
                            else minted[identity_by_change[target]]
                            if isinstance(target, int)
                            else subject_key_claim_id(
                                operation=operation,
                                member=target.member,
                                predicate=target.predicate,
                            )
                            for target in planned.based_on_targets or ()
                        },
                        key=lambda item: item.encode("ascii"),
                    )
                )
                member = member.model_copy(update={"based_on": ids})
                planned.member = member
                planned.outcome["based_on"] = ids
        members.append(member)
    # Dispositions follow the order lowering stages Claims in (canonical, with a
    # Claim resting on a sibling's staged after it), so each new Claim names the
    # siblings already live in its slot when it is staged.
    change_of_position = {
        position: by_identity[identity][0] for position, identity in enumerate(ordered)
    }
    claim_id_of = {
        identity: minted.get(identity) or member.revises or ""
        for identity, (_index, member) in by_identity.items()
        if isinstance(member, ClaimAuthoringPayload)
    }
    siblings: dict[tuple[str, str], list[str]] = {}
    coexisting_identities: list[str] = []
    collector_token = _COEXISTING_COLLECTOR.set(coexisting_identities)
    try:
        for position in claim_staging_order(members, range(len(members)), claim_id_of):
            member = members[position]
            index = change_of_position[position]
            if not isinstance(member, ClaimAuthoringPayload) or index is None:
                continue
            planned = planned_by_index[index]
            assert planned.slot is not None
            earlier = siblings.setdefault(planned.slot, [])
            disp_ids: Sequence[str] = (
                _CoexistingManyDispositions(earlier)
                if planned.coexisting_many
                else (*planned.existing, *earlier)
            )
            members[position] = _with_dispositions(member, disp_ids)
            identity = ordered[position]
            if identity in minted:
                earlier.append(minted[identity])
    finally:
        _COEXISTING_COLLECTOR.reset(collector_token)
    rationale = change_set_rationale(because, tuple(plan.retire_notes))
    # The request held because alone to the limit; the retire notes resolved
    # here can carry the whole over it.
    if (message := change_set_rationale_too_long(rationale)) is not None:
        raise RequestRefusedError(
            RATIONALE_TOO_LONG,
            message.removeprefix(f"{RATIONALE_TOO_LONG}: "),
            repair=hand_edit_repair(RATIONALE_TOO_LONG, required_change=RATIONALE_TOO_LONG_REPAIR),
        )
    extra_expectations: list[AuthoringReferenceExpectation | AuthoringSlotExpectation] = []
    if plan.existing_procedure_names:
        from cruxible_client.contracts.authoring.models import ProcedureAuthoringPayload

        pin_coord = AcceptedCoordinate.from_internal(read_at or planned_at)
        for position, member in enumerate(members):
            if not isinstance(member, ProcedureAuthoringPayload):
                continue
            name_and_field = _procedure_member_name_and_field(member)
            if name_and_field is None:
                continue
            pname, rel_field = name_and_field
            if pname in plan.existing_procedure_names:
                extra_expectations.append(
                    AuthoringReferenceExpectation(
                        payload_path=f"members[{position}].{rel_field}",
                        artifact_kind="Procedure",
                        address=pname,
                        minted_coordinate=pin_coord,
                    )
                )
    if plan.repin_planners:
        from cruxible_core.service.authoring.repin import repin_member_expectations

        for position, member in enumerate(members):
            index = change_of_position[position]
            if not isinstance(member, ClaimAuthoringPayload) or index is None:
                continue
            planned = planned_by_index[index]
            if planned.repin_planned is not None:
                extra_expectations.extend(
                    repin_member_expectations(
                        member,
                        planned.repin_planned,
                        position=position,
                        planned_at=planned_at,
                    )
                )
    definition_positions = frozenset(
        position for position, identity in enumerate(ordered) if identity in definition_identities
    )
    base_expectations = _pinned_claims(
        members,
        minted=set(claim_ids),
        planned_at=planned_at,
        slots=pins,
        read_at=read_at,
        definition_positions=definition_positions,
    )
    if extra_expectations:
        deduped: dict[
            tuple[str, str, str],
            AuthoringReferenceExpectation | AuthoringSlotExpectation,
        ] = {}
        for exp in (*base_expectations, *extra_expectations):
            key = (exp.payload_path, exp.artifact_kind, exp.address)
            deduped[key] = exp
        merged_expectations: tuple[
            AuthoringReferenceExpectation | AuthoringSlotExpectation, ...
        ] = tuple(
            sorted(
                deduped.values(),
                key=lambda item: (
                    item.payload_path.encode("utf-8"),
                    item.artifact_kind.encode("ascii"),
                    item.address.encode("utf-8"),
                ),
            )
        )
    else:
        merged_expectations = base_expectations
    request_change_by_identity = {
        identity: planned_by_index[index].request_index
        for identity, (index, _member) in by_identity.items()
        if index is not None and index in planned_by_index
    }
    singleton_types = tuple(item.payload for item in CHANGE_SET_SINGLETON_ONLY_MEMBERS)
    payload: AuthoringPayload = (
        cast(AuthoringPayload, members[0])
        if len(members) == 1 and isinstance(members[0], singleton_types)
        else ChangeSetAuthoringPayload(members=tuple(members), rationale=rationale)
    )
    return _Lowered(
        payload=payload,
        claim_ids=tuple(claim_ids),
        identity_by_change=identity_by_change,
        request_change_by_identity=request_change_by_identity,
        expectations=merged_expectations,
        coexisting_many_identities=tuple(coexisting_identities),
    )


def _pinned_claims(
    members: Sequence[AuthoringChangeSetMember],
    *,
    minted: set[str],
    planned_at: AcceptedProjectionCoordinate,
    slots: Mapping[int, _SlotPin],
    read_at: AcceptedProjectionCoordinate | None = None,
    definition_positions: AbstractSet[int] = frozenset(),
) -> tuple[AuthoringReferenceExpectation | AuthoringSlotExpectation, ...]:
    """Pin what the plan read: each slot's live membership, and each Claim's version.

    The plan chose what to revise, retire and disposition from each slot as it
    stood at ``planned_at``. Preflight checks every slot's exact live
    membership at the head the candidate is evaluated at, and settlement
    refuses any other head, so a Claim that joined or left a slot refuses the
    write before it becomes a proposal anyone could activate. The Claim pins
    add that each named Claim is still the version the plan read (or, for
    caller-authored Claim definitions in ``definition_positions``, the version
    at the caller's ``read_at`` coordinate when supplied).
    """

    coordinate = AcceptedCoordinate.from_internal(planned_at)
    definition_coordinate = AcceptedCoordinate.from_internal(read_at or planned_at)
    pins: list[tuple[str, str, AcceptedCoordinate]] = []
    for position, member in enumerate(members):
        prefix = f"members[{position}]"
        pin_coord = definition_coordinate if position in definition_positions else coordinate
        if isinstance(member, ClaimRetirementMember):
            pins.append((f"{prefix}.retires", member.retires, pin_coord))
        elif isinstance(member, ClaimAuthoringPayload):
            if member.revises is not None:
                pins.append((f"{prefix}.revises", member.revises, pin_coord))
            for ordinal, item in enumerate(member.existing_claim_dispositions):
                if item.claim_id not in minted:
                    pins.append(
                        (
                            f"{prefix}.existing_claim_dispositions[{ordinal}].claim_id",
                            item.claim_id,
                            pin_coord,
                        )
                    )
    expectations: list[AuthoringReferenceExpectation | AuthoringSlotExpectation] = [
        AuthoringReferenceExpectation(
            payload_path=path,
            artifact_kind="Claim",
            address=claim_id,
            minted_coordinate=pin_coord,
        )
        for path, claim_id, pin_coord in pins
    ]
    expectations.extend(
        AuthoringSlotExpectation(
            payload_path=f"members[{position}]",
            subject_path=pin.subject_path,
            predicate=pin.predicate,
            qualifier=pin.qualifier,
            live_claims=pin.live,
            minted_coordinate=coordinate,
        )
        for position, pin in slots.items()
    )
    return tuple(
        sorted(
            expectations,
            key=lambda item: (
                item.payload_path.encode("utf-8"),
                item.artifact_kind.encode("ascii"),
                item.address.encode("utf-8"),
            ),
        )
    )


def _bind_pending(
    instance: PlaybillInstance,
    plan: _Plan,
    lowered: _Lowered,
    *,
    head: AcceptedProjectionCoordinate,
    operation: str,
    preview: bool = False,
) -> None:
    """Populate outcomes from lowering's complete assignment, including previews.

    A preview omits ids derived from its operation (minted and further holders).
    Every sibling Claim retains its creation-member reference until lowering.
    Work grows with this change set and indexed identity probes, never the instance.
    """

    if not plan.pending or not isinstance(lowered.payload, ChangeSetAuthoringPayload):
        return
    paths = subject_creation_paths(
        instance,
        operation=operation,
        base=head,
        base_tree=instance.immutable_tree_at(head.git_oid),
        members=lowered.payload.members,
        include_operation_dependent=not preview,
    )
    created_paths = {path for path, reused in paths.values() if not reused}
    refs: dict[str, str | None] = {}
    plan.subjects.clear()
    for label, bound in plan.labels.items():
        if bound.member is None:
            continue
        assigned = paths.get(bound.member)
        if assigned is None:
            refs[label] = None
            continue
        path, reused = assigned
        bound.path = path
        bound.resolved = "created" if path in created_paths else "existing"
        kind, subject_id = subject_kind_of(path)
        assigned_ref = f"{kind}/{subject_id}"
        refs[label] = assigned_ref
        if not reused:
            plan.subjects[path] = SubjectShell(
                identity=ArtifactIdentity(kind="Subject", name=assigned_ref),
                subject_kind=kind,
                subject_id=subject_id,
            )
    for item in plan.changes:
        if item.pending_subject is not None:
            ref = refs[item.pending_subject]
            item.outcome["subject"] = ref
            if item.op == "create":
                item.outcome["resolved"] = plan.labels[item.pending_subject].resolved
            if item.slot is not None and ref is not None:
                item.slot = (subject_path(*ref.split("/", 1)), item.slot[1])
        if item.pending_value is not None:
            item.outcome["after"] = summary_value(refs[item.pending_value])
        if item.pending_about:
            known = set(item.outcome.get("about") or ())
            unresolved = False
            for label in item.pending_about:
                ref = refs.get(label)
                if ref is None:
                    unresolved = True
                else:
                    known.add(ref)
            if unresolved:
                item.outcome["about"] = None
            elif known:
                item.outcome["about"] = tuple(sorted(known, key=lambda s: s.encode("utf-8")))
            else:
                item.outcome["about"] = ()


def _subjects_added(plan: _Plan) -> tuple[str, ...]:
    return tuple(f"{shell.subject_kind}/{shell.subject_id}" for shell in plan.subjects.values())


def _minted_claims(intent: AuthoringIntent) -> dict[str, str]:
    return {item.member_identity: item.claim_id for item in intent.change_set_claim_identities}


def _change_outcomes(
    plan: _Plan,
    lowered: _Lowered,
    intent: AuthoringIntent | None,
    *,
    unchanged: Callable[[_Planned], bool] = lambda _item: False,
) -> tuple[ChangeOutcome, ...]:
    """Each change's outcome; ``unchanged`` names the restating adds lowering left alone."""

    minted = {} if intent is None else _minted_claims(intent)
    outcomes: list[ChangeOutcome] = []
    for item in plan.changes:
        if item.unchanged_outcome is not None and unchanged(item):
            outcomes.append(ChangeOutcome(op=item.op, **item.unchanged_outcome))
            continue
        values = dict(item.outcome)
        if item.op not in ("retire", "about") and item.member is not None:
            identity = lowered.identity_by_change[item.index]
            values["claim"] = item.revises or minted.get(identity)
        outcomes.append(ChangeOutcome(op=item.op, **values))
    return tuple(outcomes)


# -- verdicts (R05: a write that lands uncovered is never silent) -------------------


_VALUE_READ_ACCESS = BodyAccessContext(principal_id="playbill-write-verdict", can_read_body=True)


def _claim_id_of_path(path: str) -> str:
    return path.rsplit("/", 1)[-1].removesuffix(".json")


def _candidate_verdicts(candidate: object) -> dict[str, str]:
    """Each written Claim's verdict as the candidate evaluation found it."""

    found: dict[str, str] = {}
    for evaluation in getattr(candidate, "law_evidence", ()):
        evidence = evaluation.result.get("claim_evidence")
        if not evaluation.path.startswith("claims/") or not isinstance(evidence, Mapping):
            continue
        verdict = evidence.get("initial_verdict")
        if isinstance(verdict, str):
            found[_claim_id_of_path(evaluation.path)] = verdict
    return found


def _candidate_attachment_support(candidate: object) -> dict[str, tuple[str, bool]]:
    """Map ``claim_id -> (claim_artifact_digest, attachment_supports)`` for live attachments."""

    found: dict[str, tuple[str, bool]] = {}
    for evaluation in getattr(candidate, "law_evidence", ()):
        if not evaluation.path.startswith("claim-evidence/"):
            continue
        evidence = evaluation.result.get("claim_evidence_attachment")
        if not isinstance(evidence, Mapping) or evidence.get("lifecycle") != "live":
            continue
        claim_identity = evidence.get("claim_identity")
        claim_digest = evidence.get("claim_artifact_digest")
        if not isinstance(claim_identity, str) or not isinstance(claim_digest, str):
            continue
        claim_id = _bare(claim_identity)
        supports = bool(evidence.get("attachment_supports", False))
        prev = found.get(claim_id)
        if prev is None or (supports and not prev[1]):
            found[claim_id] = (claim_digest, supports)
    return found


def _candidate_attached_claim_ids(candidate: object) -> frozenset[str]:
    """Claim IDs that received a live ClaimEvidenceAttachment in ``candidate``."""

    return frozenset(_candidate_attachment_support(candidate))


def _attachments_by_claim_from_bytes(
    paths: Sequence[str] | set[str] | frozenset[str],
    read_bytes: Callable[[str], bytes | None],
) -> dict[str, list[Any]]:
    """Parse live ClaimEvidenceAttachment members from ``paths``, grouped by bare Claim ID."""

    from cruxible_client.contracts.claim_evidence_attachments import parse_claim_evidence

    grouped: dict[str, list[Any]] = {}
    for member_path in paths:
        if not member_path.startswith("claim-evidence/"):
            continue
        raw = read_bytes(member_path)
        if raw is None:
            continue
        att = parse_claim_evidence(raw, path=member_path)
        if att.lifecycle.state == "live":
            grouped.setdefault(att.claim.name, []).append(att)
    return grouped


def _accepted_verdicts(
    instance: PlaybillInstance, coordinate: AcceptedProjectionCoordinate, plan: _Plan
) -> dict[str, str]:
    """Each written Claim's verdict at the accepted coordinate, by the read machinery."""

    from cruxible_client.contracts.claim_reads import ClaimValuesRequest
    from cruxible_core.service.claims.claim_reads import service_read_claim_values

    slots = [item.slot for item in plan.changes if item.slot is not None and item.op != "retire"]
    if not slots:
        return {}
    result = service_read_claim_values(
        instance,
        request=ClaimValuesRequest(
            at=_full(coordinate),
            subject_paths=tuple(sorted({slot[0] for slot in slots})),
            predicates=tuple(sorted({slot[1] for slot in slots})),
        ),
    )
    return {_bare(row.claim_id): row.verdict for row in result.values}


def _committed_verdicts(
    instance: PlaybillInstance,
    coordinate: AcceptedProjectionCoordinate,
    plan: _Plan,
    candidate: CandidateRecord | None,
) -> dict[str, str]:
    """Each written Claim's verdict at the generation this write was accepted as.

    Admission evaluated the candidate against the head it landed on -- after
    rebasing it onto that head when the head had moved past preflight (the
    two-delta admission), so a merged-in change is already in that evaluation --
    and activation publishes exactly that candidate on exactly that head. When
    the accepted generation's record names this candidate, its law evidence is
    therefore every written Claim's verdict there, and only the Claims it did
    not write (already-live changes) are read at the accepted coordinate. Any
    other generation (none should occur) is read whole, as before.
    """

    if candidate is None or (
        instance.accepted_candidate_digest(coordinate.git_oid) != candidate.candidate_digest
    ):
        return _accepted_verdicts(instance, coordinate, plan)
    return _pending_verdicts(
        instance,
        coordinate,
        plan,
        _candidate_verdicts(candidate),
        attached_support=_candidate_attachment_support(candidate),
    )


def _pending_verdicts(
    instance: PlaybillInstance,
    head: AcceptedProjectionCoordinate,
    plan: _Plan,
    candidate: Mapping[str, str],
    *,
    attached_support: Mapping[str, tuple[str, bool]] | None = None,
) -> dict[str, str]:
    """Verdicts for a write not yet accepted: the candidate's, and the head's for no-ops.

    An already-live add submits nothing, so the candidate evaluation never sees
    its Claim; its verdict is the one it holds at the head.
    """

    resolved: dict[str, str] = dict(candidate)
    if attached_support:
        to_check = [
            (claim_id, claim_digest)
            for claim_id, (claim_digest, supports) in attached_support.items()
            if supports and claim_id not in resolved
        ]
        if to_check:
            from cruxible_core.service.evidence.attachments import (
                claim_has_non_supporting_attestation_sql,
            )

            with instance.bind_accepted_projection(head) as proj:
                conn = proj.typed.connection
                for claim_id, claim_digest in to_check:
                    if not claim_has_non_supporting_attestation_sql(
                        conn, f"Claim:{claim_id}", claim_digest
                    ):
                        resolved[claim_id] = "supported"
    present = [
        item
        for item in plan.changes
        if item.op != "retire"
        and (
            item.member is None
            or (item.revises is not None and _bare(item.revises) not in resolved)
            or (item.unchanged_outcome is not None and item.revises is None)
        )
    ]
    found = _accepted_verdicts(instance, head, _Plan(changes=present)) if present else {}
    return {**found, **resolved}


def _used_contract(
    instance: PlaybillInstance, planned: _Planned, names: CaptureContractNames
) -> str | None:
    if planned.used_contract is not None:
        return planned.used_contract
    if planned.capture is None:
        return None
    try:
        envelope = capture_envelope(
            instance.body_store(), planned.capture, access=_VALUE_READ_ACCESS
        )
    except (CruxibleError, ValueError):
        return None
    return names.name(envelope.capture_contract_digest)


def _render_evidence_repair(
    surface: ReadSurface,
    change: SetChange | AddChange,
    *,
    subject: str,
    because: str,
    contracts: Sequence[str],
) -> str:
    """The same write again, citing a Capture: ``subject`` is the id the outcome names."""

    placeholder = (
        f"<CAP- handle of a Capture under {' or '.join(contracts) or 'an admitted contract'}>"
    )
    value = change.value
    if surface == "cli":
        verb = "set" if isinstance(change, SetChange) else "add"
        role = "" if change.role is None else f" --role {change.role}"
        contend = " --contend" if isinstance(change, SetChange) and change.contend else ""
        return (
            f"cruxible {verb} {shlex.quote(subject)} "
            f"{shlex.quote(change.field)} {shlex.quote(str(value))} "
            f"--because {shlex.quote(because)} --capture {placeholder}{role}{contend}"
        )
    if surface == "sdk":
        arguments = [json.dumps(subject), json.dumps(change.field), json.dumps(value)]
        options = [f"evidence=CaptureEvidence(capture={json.dumps(placeholder)})"]
        if change.role is not None:
            options.append(f"role={json.dumps(change.role)}")
        if isinstance(change, SetChange):
            if change.contend:
                options.append("contend=True")
            return (
                f"cx.set({', '.join(arguments)}, because={json.dumps(because)}, "
                f"{', '.join(options)})"
            )
        return (
            f"cx.add({', '.join(arguments)}, because={json.dumps(because)}, {', '.join(options)})"
        )
    item: dict[str, object] = {
        "op": "set" if isinstance(change, SetChange) else "add",
        "subject": subject,
        "field": change.field,
        "value": value,
        "evidence": {"kind": "capture", "capture": placeholder},
    }
    if change.role is not None:
        item["role"] = change.role
    if isinstance(change, SetChange) and change.contend:
        item["contend"] = True
    return f"cruxible_write(changes=[{json.dumps(item)}], because={json.dumps(because)})"


def _citation_contract_identity(
    instance: PlaybillInstance,
    head: AcceptedProjectionCoordinate,
    contract_digest: str,
    *,
    connection: Any | None = None,
    cache: dict[tuple[str, str], str] | None = None,
) -> str:
    """Resolve one CaptureContract digest to its qualified identity at ``head`` (O(1))."""

    cache_key = (head.git_oid, contract_digest)
    if cache is not None and cache_key in cache:
        return cache[cache_key]
    if connection is not None:
        row = connection.execute(
            "SELECT identity FROM capture_contracts WHERE artifact_digest=?",
            (contract_digest,),
        ).fetchone()
    else:
        with instance.bind_accepted_projection(head) as projection:
            row = projection.typed.connection.execute(
                "SELECT identity FROM capture_contracts WHERE artifact_digest=?",
                (contract_digest,),
            ).fetchone()
    if row is not None:
        resolved = str(row[0])
    else:
        historical = instance.accepted_capture_contract_version(
            AcceptedCoordinate.from_internal(head), contract_digest
        )
        resolved = contract_digest if historical is None else historical.contract.identity.qualified
    if cache is not None:
        cache[cache_key] = resolved
    return resolved


def _iter_evidence_items(evidence: object) -> tuple[object, ...]:
    """Flatten scalar, tuple, or absent change evidence into a tuple of items."""

    if evidence is None:
        return ()
    if isinstance(evidence, tuple):
        return evidence
    return (evidence,)


def _evidence_item_rebind_key(
    citation: ClaimCitation,
    evidence: Evidence | None,
    *,
    used_contract: str | None = None,
) -> tuple[str, str, str, str | None] | None:
    """Derive a dry-run rebind key from one planned evidence item when known."""

    if isinstance(evidence, FileEvidence):
        contract = (
            used_contract
            if used_contract is not None
            else (
                foreign_source_capture_contract(evidence.observation.source_id).identity.name
                if evidence.observation is not None
                else None
            )
        )
        if contract is not None:
            return (citation.role, citation.origin, f"CaptureContract:{contract}", None)
        return None
    if isinstance(evidence, SnapshotEvidence):
        source_id = (
            evidence.observation.source_id
            if evidence.observation is not None
            else evidence.source_id
        )
        contract = (
            used_contract
            if used_contract is not None
            else (
                snapshot_source_capture_contract(source_id).identity.name
                if source_id is not None
                else None
            )
        )
        if contract is not None:
            return (citation.role, citation.origin, f"CaptureContract:{contract}", None)
        return None
    if isinstance(evidence, SectionEvidence):
        if evidence.own_words:
            source_id = None if evidence.observation is None else evidence.observation.source_id
            return (
                citation.role,
                citation.origin,
                f"CaptureContract:{COORDINATOR_SELF_SOURCE_CONTRACT_ID}",
                source_id,
            )
        if evidence.observation is not None:
            contract_name = foreign_source_capture_contract(
                evidence.observation.source_id
            ).identity.name
            return (citation.role, citation.origin, f"CaptureContract:{contract_name}", None)
        return None
    if evidence is None or isinstance(evidence, SelfEvidence):
        return (
            citation.role,
            citation.origin,
            f"CaptureContract:{COORDINATOR_SELF_SOURCE_CONTRACT_ID}",
            None,
        )
    return None


def _citation_rebind_key(
    instance: PlaybillInstance,
    head: AcceptedProjectionCoordinate,
    citation: ClaimCitation,
    *,
    planned: _Planned | None = None,
    connection: Any | None = None,
    contract_cache: dict[tuple[str, str], str] | None = None,
) -> tuple[str, str, str, str | None] | None:
    """The (role, origin, contract, located_source) key that decides rebind compatibility."""

    try:
        envelope = capture_envelope(
            instance.body_store(), citation.capture_digest, access=_VALUE_READ_ACCESS
        )
    except (CruxibleError, OSError, ValueError):
        envelope = None
    if envelope is not None:
        contract = _citation_contract_identity(
            instance,
            head,
            envelope.capture_contract_digest,
            connection=connection,
            cache=contract_cache,
        )
        located: str | None = None
        if (
            (citation.role, citation.origin) == ("copy", "self_source")
            and contract == f"CaptureContract:{COORDINATOR_SELF_SOURCE_CONTRACT_ID}"
            and coordinator_location_valid(envelope)
            and isinstance(envelope.source, ExternalSourceReference)
        ):
            located = envelope.source.source_identity
        return (citation.role, citation.origin, contract, located)
    if planned is None or planned.change is None:
        return None
    # Dry-run ephemeral captures live in memory rather than disk CAS; derive
    # their contract and location directly from the planned change's evidence.
    evidence = planned.change.evidence
    if isinstance(evidence, tuple):
        keys: set[tuple[str, str, str, str | None]] = set()
        for item in evidence:
            # Existing captures are already in disk CAS and handled above.
            if isinstance(item, (CaptureEvidence, ContractEvidence)):
                continue
            is_self_source = isinstance(item, SelfEvidence) or (
                isinstance(item, SectionEvidence) and bool(item.own_words)
            )
            if (citation.origin == "self_source") != is_self_source:
                continue
            key = _evidence_item_rebind_key(citation, item)
            if key is None:
                return None
            keys.add(key)
        return next(iter(keys)) if len(keys) == 1 else None
    return _evidence_item_rebind_key(citation, evidence, used_contract=planned.used_contract)


def _retained_citation_kind(
    instance: PlaybillInstance, citation: ClaimCitation
) -> Literal["file", "section", "capture"]:
    """Which rebind evidence flag fits ``citation`` when the new evidence does not match it."""

    if citation.role == "copy":
        return "section"
    try:
        envelope = capture_envelope(
            instance.body_store(), citation.capture_digest, access=_VALUE_READ_ACCESS
        )
    except (CruxibleError, OSError, ValueError):
        return "capture"
    source = envelope.source
    if (
        isinstance(source, ExternalSourceReference)
        and source.coordinate_type == FOREIGN_SOURCE_COORDINATE_TYPE
    ):
        selector = source.selector if isinstance(source.selector, Mapping) else {}
        window = selector.get("working_selection", selector)
        if isinstance(window, Mapping) and isinstance(window.get("section"), Mapping):
            return "section"
        return "file"
    return "capture"


def _observed_whole_snapshot_drifted(
    instance: PlaybillInstance,
    *,
    head: AcceptedProjectionCoordinate,
    plan: _Plan,
    retained: Sequence[ClaimCitation],
) -> set[str]:
    """Retained 12-hex citation IDs whose whole-snapshot digest is proven replaced.

    Only whole-snapshot citations whose governed SourceRegistration names a
    different body digest establish drift without a workspace scan; every other
    citation stays undescribed as drifted.
    """

    planned_snapshots: dict[str, str] = {
        member.source_id: member.spec.body_digest
        for member in plan.source_members
        if isinstance(member.spec, SnapshotSourceSpec)
    }
    drifted: set[str] = set()
    for item in retained:
        try:
            envelope = capture_envelope(
                instance.body_store(), item.capture_digest, access=_VALUE_READ_ACCESS
            )
        except (CruxibleError, OSError, ValueError):
            continue
        source = envelope.source
        if not (
            isinstance(source, ExternalSourceReference)
            and source.coordinate_type == SNAPSHOT_SOURCE_COORDINATE_TYPE
            and isinstance(source.coordinate, Mapping)
            and isinstance(source.selector, Mapping)
        ):
            continue
        window = source.selector.get("snapshot_selection", source.selector)
        if not isinstance(window, Mapping) or window.get("mode") != "whole":
            continue
        cited_digest = source.coordinate.get("source_content_digest")
        if not isinstance(cited_digest, str):
            continue
        live_digest = planned_snapshots.get(source.source_identity)
        if live_digest is None:
            raw = instance.blob_at(head.git_oid, source_path(source.source_identity))
            if raw is not None:
                try:
                    reg = parse_source(raw, path=source_path(source.source_identity))
                except SourceFormatError:
                    reg = None
                if (
                    reg is not None
                    and reg.lifecycle.state == "live"
                    and isinstance(reg.spec, SnapshotSourceSpec)
                ):
                    live_digest = reg.spec.body_digest
        if live_digest is not None and live_digest != cited_digest:
            drifted.add(item.citation_id.partition(":")[2][:12])
    return drifted


def _retained_citation_warnings(
    instance: PlaybillInstance,
    *,
    base_head: AcceptedProjectionCoordinate,
    head: AcceptedProjectionCoordinate,
    plan: _Plan,
    changes: Sequence[ChangeOutcome],
    after_claim_bytes: Callable[[str], bytes | None],
    surface: ReadSurface,
    written_attachments: Mapping[str, Sequence[Any]] | None = None,
) -> tuple[list[CitationsRetainedWarning], int]:
    """Alert on same-value writes that added evidence while retaining earlier citations.

    Reads predecessor citations from SQLite indexes (0 CAS reads and 0 Git blob
    reads on the clean snapshot/file path) and caps emitted entries at
    ``MAX_RETAINED_CITATION_WARNINGS``.
    """

    eligible = [
        (position, outcome, plan.changes[position])
        for position, outcome in enumerate(changes)
        if (
            plan.changes[position].op in ("set", "add")
            and plan.changes[position].revises is not None
            and plan.changes[position].unchanged_outcome is not None
            and not outcome.already_live
        )
    ]
    if not eligible:
        return [], 0
    warnings: list[CitationsRetainedWarning] = []
    omitted = 0
    contract_cache: dict[tuple[str, str], str] = {}
    planned_snapshots: dict[str, str] = {
        member.source_id: member.spec.body_digest
        for member in plan.source_members
        if isinstance(member.spec, SnapshotSourceSpec)
    }
    store = instance.body_store()
    self_source_contract = f"CaptureContract:{COORDINATOR_SELF_SOURCE_CONTRACT_ID}"
    with (
        instance.bind_accepted_projection(base_head) as base_proj,
        (
            nullcontext(base_proj)
            if head.git_oid == base_head.git_oid
            else instance.bind_accepted_projection(head)
        ) as head_proj,
    ):
        base_conn = base_proj.typed.connection
        head_conn = head_proj.typed.connection
        for _position, outcome, planned in eligible:
            assert planned.revises is not None
            claim_qualified = f"Claim:{planned.revises}"
            base_rows = base_conn.execute(
                "SELECT u.use_key, u.capture_digest, u.role, u.origin, "
                "       c.contract_digest, s.kind, s.source_identity, "
                "       s.coordinate_type, s.external_source_content_digest, "
                "       src.snapshot_digest, "
                "       EXISTS("
                "           SELECT 1 FROM backlinks b "
                "           WHERE b.source_identity = u.owner_key "
                "             AND b.relation = 'cites' "
                "             AND b.link_key = u.capture_digest"
                "       ) AS has_section "
                "FROM citation_uses u "
                "JOIN captures c ON c.capture_digest = u.capture_digest "
                "JOIN source_references s ON s.source_ref_key = c.source_ref_key "
                "LEFT JOIN sources src "
                "  ON s.kind = 'external' "
                " AND s.coordinate_type = ? "
                " AND src.identity = 'Source:' || s.source_identity "
                " AND src.lifecycle = 'live' "
                "WHERE u.owner_kind = 'Claim' AND u.owner_key = ? "
                "ORDER BY u.use_key",
                (SNAPSHOT_SOURCE_COORDINATE_TYPE, claim_qualified),
            ).fetchall()
            if not base_rows:
                continue
            prev_ids = {str(row[0]) for row in base_rows}
            new_atts = (
                written_attachments.get(planned.revises, ())
                if written_attachments is not None
                else ()
            )
            if new_atts:
                added = tuple(
                    cit
                    for att in new_atts
                    for cit in att.backing.citations
                    if cit.citation_id not in prev_ids
                )
                retained_rows = base_rows
            else:
                path = claim_path(planned.revises)
                after_raw = after_claim_bytes(path)
                if after_raw is None:
                    continue
                after_claim = parse_claim(after_raw, path=path)
                after_ids = {item.citation_id for item in after_claim.backing.citations}
                retained_rows = [row for row in base_rows if str(row[0]) in after_ids]
                added = tuple(
                    item
                    for item in after_claim.backing.citations
                    if item.citation_id not in prev_ids
                )
            if not retained_rows or not added:
                continue
            if len(warnings) >= MAX_RETAINED_CITATION_WARNINGS:
                omitted += 1
                continue
            retained_short_ids = tuple(str(row[0]).partition(":")[2][:12] for row in retained_rows)
            added_key = _citation_rebind_key(
                instance,
                head,
                added[0],
                planned=planned,
                connection=head_conn,
                contract_cache=contract_cache,
            )
            matching_ids: list[str] = []
            kinds: set[Literal["file", "section", "capture"]] = set()
            drifted: set[str] = set()
            for row in retained_rows:
                use_key = str(row[0])
                cap_digest = str(row[1])
                role_text = str(row[2])
                origin_text = str(row[3])
                contract_digest_val = str(row[4])
                ref_kind = str(row[5])
                source_identity = None if row[6] is None else str(row[6])
                coord_type = None if row[7] is None else str(row[7])
                cited_snap_digest = None if row[8] is None else str(row[8])
                live_snap_digest = None if row[9] is None else str(row[9])
                has_section = bool(row[10])
                short_id = use_key.partition(":")[2][:12]

                if added_key is not None and len(matching_ids) < 2:
                    if (role_text, origin_text) == (added_key[0], added_key[1]):
                        contract_id = _citation_contract_identity(
                            instance,
                            base_head,
                            contract_digest_val,
                            connection=base_conn,
                            cache=contract_cache,
                        )
                        if contract_id == added_key[2]:
                            located_val: str | None = None
                            if (
                                (role_text, origin_text) == ("copy", "self_source")
                                and contract_id == self_source_contract
                                and ref_kind == "external"
                            ):
                                try:
                                    env = capture_envelope(
                                        store, cap_digest, access=_VALUE_READ_ACCESS
                                    )
                                except (CruxibleError, OSError, ValueError):
                                    env = None
                                if (
                                    env is not None
                                    and coordinator_location_valid(env)
                                    and isinstance(env.source, ExternalSourceReference)
                                ):
                                    located_val = env.source.source_identity
                            if located_val == added_key[3]:
                                matching_ids.append(short_id)

                if len(kinds) < 2:
                    if role_text == "copy":
                        kinds.add("section")
                    elif ref_kind == "external" and coord_type == FOREIGN_SOURCE_COORDINATE_TYPE:
                        kinds.add("section" if has_section else "file")
                    else:
                        kinds.add("capture")

                if (
                    ref_kind == "external"
                    and coord_type == SNAPSHOT_SOURCE_COORDINATE_TYPE
                    and source_identity is not None
                    and cited_snap_digest is not None
                ):
                    effective_live = planned_snapshots.get(source_identity)
                    if effective_live is None:
                        if head.git_oid != base_head.git_oid:
                            head_src = head_conn.execute(
                                "SELECT snapshot_digest FROM sources "
                                "WHERE identity = ? AND lifecycle = 'live'",
                                (f"Source:{source_identity}",),
                            ).fetchone()
                            effective_live = (
                                None
                                if head_src is None or head_src[0] is None
                                else str(head_src[0])
                            )
                        else:
                            effective_live = live_snap_digest
                    if effective_live is not None and effective_live != cited_snap_digest:
                        try:
                            env = capture_envelope(store, cap_digest, access=_VALUE_READ_ACCESS)
                        except (CruxibleError, OSError, ValueError):
                            env = None
                        if (
                            env is not None
                            and isinstance(env.source, ExternalSourceReference)
                            and isinstance(env.source.selector, Mapping)
                        ):
                            window = env.source.selector.get(
                                "snapshot_selection", env.source.selector
                            )
                            if isinstance(window, Mapping) and window.get("mode") == "whole":
                                drifted.add(short_id)

            if len(matching_ids) == 1:
                target_cit = matching_ids[0]
                use_new_evidence = True
            elif len(matching_ids) > 1:
                target_cit = _ID
                use_new_evidence = True
            else:
                target_cit = retained_short_ids[0] if len(retained_rows) == 1 else _ID
                use_new_evidence = False
            retained_kind: Literal["file", "section", "capture"] = (
                next(iter(kinds)) if len(kinds) == 1 else "capture"
            )
            claim_id = outcome.claim or planned.revises
            repair = _render_retained_rebind(
                surface,
                claim_id,
                citation=target_cit,
                evidence=(
                    None
                    if planned.change is None or isinstance(planned.change.evidence, tuple)
                    else planned.change.evidence
                ),
                added_capture=added[0].capture_digest,
                matching=use_new_evidence,
                retained_kind=retained_kind,
            )
            shown = ", ".join(
                f"{cid} (drifted)" if cid in drifted else cid for cid in retained_short_ids
            )
            count = len(retained_short_ids)
            noun = "citation" if count == 1 else "citations"
            replace_what = "it" if count == 1 else "a retained citation"
            message = (
                f"{claim_id} kept {count} earlier {noun} ({shown}); same-value {planned.op} "
                f"accumulates evidence. To replace {replace_what} instead of accumulating, run: "
                f"{repair}"
            )
            warnings.append(
                CitationsRetainedWarning(
                    change=planned.index,
                    claim=claim_id,
                    retained_citations=retained_short_ids,
                    message=message,
                    repair=repair,
                )
            )
    return warnings, omitted


def _with_verdicts(
    instance: PlaybillInstance,
    *,
    head: AcceptedProjectionCoordinate,
    plan: _Plan,
    changes: tuple[ChangeOutcome, ...],
    verdicts: Mapping[str, str],
    surface: ReadSurface,
    because: str,
    base_head: AcceptedProjectionCoordinate | None = None,
    after_claim_bytes: Callable[[str], bytes | None] | None = None,
    written_attachments: Mapping[str, Sequence[Any]] | None = None,
) -> tuple[tuple[ChangeOutcome, ...], tuple[WriteWarning, ...], int | None]:
    """Attach each written Claim's verdict, and warn plainly when it is not supported."""

    planned_by_index = {item.index: item for item in plan.changes}
    updated: list[ChangeOutcome] = []
    warnings: list[WriteWarning] = list(plan.notes)
    names: CaptureContractNames | None = None
    for position, outcome in enumerate(changes):
        planned = plan.changes[position]
        verdict = (
            None if outcome.op == "retire" or outcome.claim is None else verdicts.get(outcome.claim)
        )
        updated.append(outcome.model_copy(update={"verdict": verdict}))
        if verdict is None or verdict == "supported":
            continue
        planned = planned_by_index[planned.index]
        change = planned.change
        claim_type = planned.claim_type
        role = _planned_role(planned)
        if names is None:
            with instance.bind_accepted_projection(head) as projection:
                names = CaptureContractNames(instance, head, connection=projection.typed.connection)
                admitted = names.admitted(claim_type, role=role) if claim_type is not None else ()
        else:
            admitted = names.admitted(claim_type, role=role) if claim_type is not None else ()
        used = _used_contract(instance, planned, names)
        label = f"{outcome.subject} {outcome.field}"
        # Which roles the field's rules admit at all: a Claim in a role no rule
        # admits stays uncovered whatever it cites, so no capture repair helps.
        rule_roles = _admitted_roles(claim_type)
        role_unadmitted = role is not None and bool(rule_roles) and role not in rule_roles
        shown = ", ".join(public_name(item) for item in admitted)
        if verdict == "uncovered" and role_unadmitted:
            message = (
                f"{label} was written, but its verdict is uncovered: it is a {role} Claim, "
                f"and the field's evidence rules admit only {', '.join(rule_roles)}. "
                "Write it in an admitted role, or change the ClaimType's evidence rules."
            )
        elif verdict == "uncovered" and used is not None and used not in admitted:
            message = (
                f"{label} was written, but its verdict is uncovered: evidence not admitted. "
                f"The ClaimType admits {shown or 'no CaptureContract'}"
                f"{'' if role is None else f' in the {role} role'}; "
                f"your evidence used {public_name(used)}."
            )
        elif verdict == "uncovered":
            message = (
                f"{label} was written, but its verdict is uncovered: no admitted evidence backs it."
            )
        else:
            message = f"{label} was written, but its verdict is {verdict}."
        repair = (
            _render_evidence_repair(
                surface,
                change,
                subject=outcome.subject,
                because=because,
                contracts=tuple(public_name(item) for item in admitted),
            )
            if change is not None
            and verdict == "uncovered"
            and not role_unadmitted
            and outcome.subject is not None
            and not isinstance(change.value, CreatedSubject | NoneValue)
            else None
        )
        warnings.append(
            VerdictNotSupportedWarning(
                change=planned.index,
                claim=outcome.claim,
                verdict=verdict,
                message=message,
                admitted_contracts=admitted,
                used_contract=used,
                repair=repair,
            )
        )
    retained_omitted = 0
    if base_head is not None and after_claim_bytes is not None:
        retained_warnings, retained_omitted = _retained_citation_warnings(
            instance,
            base_head=base_head,
            head=head,
            plan=plan,
            changes=updated,
            after_claim_bytes=after_claim_bytes,
            surface=surface,
            written_attachments=written_attachments,
        )
        warnings.extend(retained_warnings)
    return tuple(updated), tuple(warnings), (retained_omitted or None)


def _planned_role(planned: _Planned) -> str | None:
    """The role of the Claim a set or add writes, from its member."""

    member = planned.member
    return member.statement.role if isinstance(member, ClaimAuthoringPayload) else None


def _admitted_roles(claim_type: ClaimType | None) -> tuple[str, ...]:
    """The roles a ClaimType's evidence rules admit, in rule order, once each."""

    if claim_type is None:
        return ()
    roles: list[str] = []
    for rule in claim_type.evidence_admission_policy.rules:
        roles.extend(role for role in rule.claim_roles if role not in roles)
    return tuple(roles)


def _first_repair(warnings: Sequence[WriteWarning]) -> str | None:
    return next(
        (
            item.repair
            for item in warnings
            if isinstance(item, VerdictNotSupportedWarning) and item.repair is not None
        ),
        None,
    )


def _created_in_key(change: CreateChange) -> tuple[str, ...]:
    """The labels of this write's creates that ``change`` names as a pair's ends."""

    if not isinstance(change.key, tuple):
        return ()
    return tuple(
        part.value.created for part in change.key if isinstance(part.value, CreatedSubject)
    )


def _creates_in_key_order(
    order: list[tuple[int, Change]],
) -> list[tuple[int, Change]]:
    """``order`` with each create after the creates its key names (a pair after its ends).

    A stable topological order over the ``{"created": label}`` key parts; every
    other change keeps its place. A create naming itself, directly or through
    other creates, is refused ``key_part_self`` (the kinds' DAG forbids it).
    Linear in the creates and their key parts.
    """

    creates = [(index, change) for index, change in order if isinstance(change, CreateChange)]
    if not any(_created_in_key(change) for _index, change in creates):
        return order
    by_label: dict[str, tuple[int, CreateChange]] = {}
    for index, change in creates:
        by_label.setdefault(change.label, (index, change))
    placed: set[int] = set()
    ordered: list[tuple[int, Change]] = []

    def place(item: tuple[int, CreateChange], chain: tuple[str, ...]) -> None:
        index, change = item
        if index in placed:
            return
        for label in _created_in_key(change):
            if label == change.label or label in chain:
                raise _refuse(
                    "cruxible.write.key_part_self",
                    f"create {change.label!r} names "
                    + (
                        "itself as its own end"
                        if label == change.label
                        else f"{label!r}, whose key names it in turn"
                    ),
                    change=index,
                    repair="Name another Subject, or another create change of this write",
                    field_path=f"changes[{index}].key",
                )
            target = by_label.get(label)
            if target is not None:
                place(target, (*chain, change.label))
        placed.add(index)
        ordered.append(item)

    for item in creates:
        place(item, ())
    position = iter(ordered)
    return [
        next(position) if isinstance(change, CreateChange) else (index, change)
        for index, change in order
    ]


def _final_key(key: PendingKey) -> KeyTuple | None:
    """``key`` when every end is named, None while one is a pending creation."""

    if any(isinstance(value, PendingEnd) for _predicate, value in key):
        return None
    return cast(KeyTuple, key)


# -- refusals as outcomes -------------------------------------------------------------


def _names_subject(change: RetireChange) -> bool:
    """Whether a retire names a Subject (kind/id) rather than a Claim or a slot."""

    return (
        isinstance(change.target, str)
        and not _CLAIM_ID.fullmatch(change.target)
        and parse_claim_slot_ref(change.target) is None
    )


def _render_write_call(surface: ReadSurface, verb: Literal["set", "retire"], *operands: str) -> str:
    """One set or retire on the caller's surface; ``because`` is the caller's to say."""

    if surface == "cli":
        return " ".join(
            (
                "cruxible",
                verb,
                *(shlex.quote(item) for item in operands),
                "--because",
                shlex.quote(_TEXT),
            )
        )
    if surface == "sdk":
        shown = ", ".join(json.dumps(item) for item in operands)
        return f"cx.{verb}({shown}, because={json.dumps(_TEXT)})"
    if verb == "retire":
        retire_item = {"op": "retire", "target": operands[0]}
        return f"cruxible_write(changes=[{json.dumps(retire_item)}], because={json.dumps(_TEXT)})"
    subject, field_name, value = operands
    set_item = {"op": "set", "subject": subject, "field": field_name, "value": value}
    return f"cruxible_write(changes=[{json.dumps(set_item)}], because={json.dumps(_TEXT)})"


def _render_subject_retire(surface: ReadSurface, subject: str) -> str:
    """The Subject's retirement with its Claims; ``because`` is the caller's to say."""

    if surface == "cli":
        return (
            f"cruxible retire {shlex.quote(subject)} --with-claims --reason superseded "
            f"--because {shlex.quote(_TEXT)}"
        )
    if surface == "sdk":
        return (
            f'cx.retire({json.dumps(subject)}, with_claims=True, reason="superseded", '
            f"because={json.dumps(_TEXT)})"
        )
    item = {
        "op": "retire",
        "target": subject,
        "with_claims": True,
        "reason": "superseded",
    }
    return f"cruxible_write(changes=[{json.dumps(item)}], because={json.dumps(_TEXT)})"


def _refusal(error: WriteRefusalError | ReadRefusalError) -> WriteRefusal:
    if isinstance(error, WriteRefusalError):
        return WriteRefusal(
            code=error.error_code,
            message=error.detail,
            change=error.change,
            field_path=error.field_path,
            candidates=error.candidates,
            repair=error.repair_line,
        )
    return WriteRefusal(
        code=error.error_code,
        message=str(error).split(": ", 1)[-1],
        field_path=error.field_path or "at",
        candidates=error.candidates,
        repair=error.repair_line,
    )


def _definition_lint(
    instance: PlaybillInstance,
    plan: _Plan,
    lowered: _Lowered,
    coordinate: AcceptedProjectionCoordinate,
) -> Any:
    """Compute advisory vocabulary lint only when this write carries definitions."""

    if not plan.definition_members:
        return None
    from cruxible_client.contracts import ClaimTypeProposalLint
    from cruxible_core.service.authoring.lints import lint_authoring_payload

    lint = lint_authoring_payload(instance, lowered.payload, coordinate=coordinate)
    if lint is None:
        return None
    return ClaimTypeProposalLint.model_validate(lint.model_dump(mode="json"))


def _definition_kit_warnings(
    instance: PlaybillInstance,
    plan: _Plan,
    candidate_digest: str | None,
) -> tuple[str, ...]:
    """Warnings for kit-bundled definitions retired by this write (S7)."""

    if not plan.definition_members or candidate_digest is None:
        return ()
    from cruxible_core.service.discovery.kit_owners import kit_retirement_warnings

    return kit_retirement_warnings(instance, candidate_digest)


def _definition_frontier(plan: _Plan, preflight: PreflightResult | None) -> Any:
    """Expose structured preflight diagnostics when a definition write refuses."""

    if not plan.definition_members or preflight is None or preflight.verdict == "passed":
        return None
    from cruxible_client.contracts.authoring.models import DiagnosticFrontier

    return DiagnosticFrontier.model_validate(preflight.frontier.model_dump(mode="json"))


def _preflight_refusal(result: PreflightResult, lowered: _Lowered | None = None) -> WriteRefusal:
    diagnostics = result.frontier.diagnostics
    if not diagnostics:
        blocked = result.frontier.blocked_checks
        code = blocked[0].blocked_by[0] if blocked and blocked[0].blocked_by else "refused"
        return WriteRefusal(code=code, message="The change set did not pass preflight.")
    first = diagnostics[0]
    change: int | None = None
    element = first.offending_element or ""
    if (
        lowered is not None
        and isinstance(lowered.payload, ChangeSetAuthoringPayload)
        and element.startswith("members[")
    ):
        position = element[len("members[") :].split("]", 1)[0]
        if position.isdigit():
            identity = authoring_member_identity(lowered.payload.members[int(position)])
            change = lowered.request_change_by_identity.get(identity)
            if change is None:
                change = next(
                    (
                        index
                        for index, value in lowered.identity_by_change.items()
                        if value == identity
                    ),
                    None,
                )
    repair = first.repairs[0].description if first.repairs else None
    return WriteRefusal(
        code=first.code,
        message=first.message,
        change=change,
        field_path=element or None,
        repair=repair,
    )


# -- approval -------------------------------------------------------------------------


def _eligible_approvers(
    instance: PlaybillInstance, head: AcceptedProjectionCoordinate, *, creator: str
) -> tuple[str, ...]:
    generation = instance.generation_for_semantic_root(head.semantic_root)
    return tuple(
        record.principal_id
        for record in generation.principals.principals
        if record.kind == "ordinary"
        and record.status == "active"
        and record.principal_id != creator
    )


def _approval(
    instance: PlaybillInstance,
    head: AcceptedProjectionCoordinate,
    *,
    reason: ApprovalReason,
    minimum: int,
    caller: WriteCaller,
    surface: ReadSurface,
    proposal_id: str,
    requires_admin: bool = False,
) -> ApprovalNeeded:
    # A write kept with accept="never" is kept for review: someone else
    # approves it (which activates it), as an independent approval would.
    reviewed = reason in {"independent_approval_required", "accept_never"}
    approvers = (
        _eligible_approvers(instance, head, creator=caller.actor.actor_id) if reviewed else ()
    )
    can_activate = caller.may_activate and (
        caller.may_activate_provider_code if requires_admin else True
    )
    return ApprovalNeeded(
        reason=reason,
        minimum_approvals=minimum,
        eligible_approvers=approvers,
        approve=(
            _for_caller(
                _render_proposal_call(
                    surface,
                    "approve",
                    proposal_id,
                    signer=_independent_signer(approvers, author=caller.actor.actor_id),
                ),
                permitted=caller.may_approve,
            )
            if reviewed
            else None
        ),
        activate=_for_caller(
            _render_proposal_call(surface, "activate", proposal_id),
            permitted=can_activate,
        ),
    )


def _independent_signer(approvers: Sequence[str], *, author: str) -> str:
    """Who a reviewed write's approve call names: never its author, never the caller.

    The one eligible approver when exactly one is registered; otherwise a
    placeholder the caller fills with an independent reviewer. Leaving the
    signer out would name the caller's own key (``cx.signer()``, the MCP
    server's configured signer), which cannot count toward the approval.
    """

    others = [item for item in approvers if item != author]
    if len(others) == 1:
        return others[0]
    return placeholder("INDEPENDENT_REVIEWER")


def _for_caller(call: str, *, permitted: bool) -> str:
    """``call`` as this caller can act on it: run it, or hand it to someone who can.

    Gated on the caller's own tier, never on the approval reason: a caller
    stopped for independent approval or ``accept="never"`` may still lack the
    tier the call needs.
    """

    return call if permitted else f"someone who can runs {call}"


def _approval_reason(
    *,
    requires_approval: bool,
    caller: WriteCaller,
    accept: str,
    requires_admin: bool = False,
) -> ApprovalReason | None:
    if requires_approval:
        return "independent_approval_required"
    if accept == "never":
        return "accept_never"
    if not caller.may_activate:
        return "activation_not_permitted"
    if requires_admin and not caller.may_activate_provider_code:
        return "activation_not_permitted"
    return None


# -- the verb -------------------------------------------------------------------------


def _coordinator(
    instance: PlaybillInstance,
    claim_ids: Sequence[str],
    *,
    admitted: list[CandidateRecord] | None = None,
) -> AuthoringIntentCoordinator:
    pending: Iterator[str] = iter(tuple(claim_ids))

    def mint() -> str:
        # The coordinator mints change-set Claim IDs in member order; the plan
        # already minted them in that order so sibling dispositions could name them.
        return next(pending, None) or new_claim_id()

    return AuthoringIntentCoordinator(
        instance=instance,
        store=AuthoringIntentCoordinator.for_instance(instance).store,
        claim_id_factory=mint,
        on_admitted=None if admitted is None else admitted.append,
    )


def _prefixed_id_hint(request: WriteRequest, outcome: WriteOutcome) -> str | None:
    """Why a created Subject's id is not its key as typed, when the rendering prefixed it.

    A Subject id begins with a letter (the Subject grammar every ledger path,
    reference and digest is spelled in), so a key whose readable rendering does
    not gets an ``x`` in front, and one with nothing readable is ``x-`` and 8 hex
    of its key digest. Only the creates of this write are read.
    """

    if len(outcome.changes) != len(request.changes):
        return None
    lines: list[str] = []
    for change, done in zip(request.changes, outcome.changes, strict=True):
        if not isinstance(change, CreateChange) or done.resolved != "created" or not done.subject:
            continue
        first = change.key[0].value if isinstance(change.key, tuple) else change.key
        if first is None or isinstance(first, CreatedSubject):
            continue
        rendered = render_key_part(first)
        if rendered and "a" <= rendered[0] <= "z":
            continue
        typed = json.dumps(first) if not isinstance(first, str) else first
        why = (
            "has no readable character, so its id is x- and 8 hex of the key digest"
            if not rendered.strip("-")
            else "does not start with a letter, and a Subject id does, so its id starts with x"
        )
        lines.append(
            f"{done.subject}: the key {typed!r} {why}; the key still names it "
            f"({change.subject_kind}/{typed} in a write, or w.<kind>[{typed!r}])."
        )
    return " ".join(lines) or None


@timed_operation("write")
@unpositioned_operation
@projection_request
def service_playbill_write(
    instance: PlaybillInstance,
    *,
    request: WriteRequest,
    caller: WriteCaller,
) -> WriteOutcome:
    """Resolve, check and lower one write, then preview it or carry it to acceptance.

    Every outcome is pinned to one accepted coordinate: the new generation once
    accepted, otherwise the head the write was checked against. A caller that
    asks for ``full_coordinate`` (the SDK, to pin its reads) gets it whole.
    """

    instance.require_writable()
    # The caller must be able to author here before anything is resolved or
    # planned, dry run included: a dry run never reports a write that the real
    # one would refuse, and an already-live value never answers "accepted" to a
    # caller who could not have written it.
    require_authoring_principal(instance, caller.actor.actor_id)
    # A dry run writes nothing, derived indexes included: it runs behind the
    # shared preview guards (R12), so every history read it makes, from planning
    # to the verdicts, is served without touching the index, and no write door
    # opens.
    # One Capture verification context for the whole write: planning, lowering,
    # preflight, admission and an activation in the same call.
    import secrets as _secrets

    from cruxible_core.service.authoring.repin import observation_receipt_from_payload

    obs_token = observation_receipt_from_payload(request.workspace_observation)
    request_id = _secrets.token_hex(8)
    try:
        with (
            preview_guards(request.dry_run),
            read_request(instance) if request.dry_run else nullcontext(),
            instance.capture_verification_request(),
        ):
            confirmations: dict[int, str] = {}
            if request.doc_confirmations:
                from cruxible_core.service.authoring.doc_writes import confirm_doc_edits

                try:
                    outcome = confirm_doc_edits(
                        instance, tokens=request.doc_confirmations, actor=caller.actor
                    )
                except WriteRefusalError as error:
                    outcome = WriteOutcome(
                        status="refused",
                        coordinate=compact_coordinate(instance, instance.accepted_coordinate()),
                        refusal=_refusal(error),
                    )
            else:
                outcome = _service_write(
                    instance,
                    request=request,
                    caller=caller,
                    obs_token=obs_token,
                    request_id=request_id,
                )
                if not request.dry_run and outcome.status in ("accepted", "awaiting_approval"):
                    from cruxible_core.service.authoring.doc_writes import prepare_doc_edits

                    confirmations = prepare_doc_edits(
                        instance, request=request, outcome=outcome, actor=caller.actor
                    )
            if request.docs:
                outcome = outcome.model_copy(
                    update={
                        # Only a new section is known to be uncited: a replaced one may
                        # be cited, and the write does not read who cites it.
                        "hint": DOCS_ONLY_HINT
                        if not request.changes
                        and not outcome.refused
                        and all(
                            isinstance(edit, DocEditObservation)
                            and edit.op == "append"
                            and edit.before_digest is None
                            for edit in request.docs
                        )
                        else None,
                        "docs": tuple(
                            DocOutcome(
                                source_id=edit.source_id,
                                section=edit.section,
                                before_digest=edit.before_digest,
                                after_digest=edit.after_digest,
                                confirmation=confirmations.get(index),
                            )
                            for index, edit in enumerate(request.docs)
                            if isinstance(edit, DocEditObservation)
                        ),
                    }
                )
            if not outcome.refused:
                spelled = _prefixed_id_hint(request, outcome)
                if spelled is not None:
                    outcome = outcome.model_copy(
                        update={
                            "hint": spelled if outcome.hint is None else f"{outcome.hint} {spelled}"
                        }
                    )
            if request.full_coordinate and outcome.accepted_coordinate is None:
                pinned = resolve_read_coordinate(instance, outcome.coordinate.git_oid)
                outcome = outcome.model_copy(update={"accepted_coordinate": _full(pinned)})
    finally:
        instance.consume_coverage_observation_receipt(obs_token, request_id=request_id)
    if outcome.hint is None and _all_uncovered(outcome):
        outcome = outcome.model_copy(update={"hint": ALL_UNCOVERED_HINT})
    if not request.full_ids:
        from cruxible_core.service.claims.shorten_payloads import shorten_write_outcome

        outcome = shorten_write_outcome(outcome)
    return outcome


#: The outcome's hint when every value a write lands is uncovered: the usual
#: cause is a field whose evidence rules admit nothing the write can cite.
ALL_UNCOVERED_HINT = (
    "Every value this write landed is uncovered: no evidence rule of the fields admits "
    "the evidence given, so no value counts as supported. If a field has no rules, give "
    "it the own-words rule (the default for a field defined with the short form); "
    "otherwise cite evidence a rule admits. The warnings name each value."
)


def _all_uncovered(outcome: WriteOutcome) -> bool:
    """Whether the write landed values and every one reads ``uncovered``. O(changes)."""

    verdicts = [item.verdict for item in outcome.changes if item.verdict is not None]
    return not outcome.refused and bool(verdicts) and all(item == "uncovered" for item in verdicts)


def _service_write(
    instance: PlaybillInstance,
    *,
    request: WriteRequest,
    caller: WriteCaller,
    obs_token: str | None = None,
    request_id: str | None = None,
) -> WriteOutcome:
    from cruxible_core.service.authoring.repin import (
        RepinNeedsWorkspaceError,
        _active_repin_planner,
        active_repin_workspace_observation,
    )

    head = instance.accepted_coordinate()
    refused: WriteStatus = "would_refuse" if request.dry_run else "refused"

    def refuse(
        refusal: WriteRefusal,
        *,
        required_workspace_sources: tuple[str, ...] = (),
    ) -> WriteOutcome:
        return WriteOutcome(
            status=refused,
            coordinate=compact_coordinate(instance, head),
            refusal=refusal,
            required_workspace_sources=required_workspace_sources,
        )

    try:
        from cruxible_core.service.authoring.doc_writes import validate_doc_edits

        validate_doc_edits(instance, request.docs)
        request = _with_default_subject(request)
        read_at = resolve_read_coordinate(instance, request.at) if request.at is not None else head
        # Minted before planning: same-write citation-only rebinds pre-lower with
        # the exact same timestamp and operation ID that lowering/submission uses.
        timestamp = canonical_candidate_timestamp(utc_now())
        operation = AuthoringIntentCoordinator.for_instance(instance).store.mint_intent_id()
        plan = _Planner(
            instance,
            head=head,
            read_at=read_at,
            request=request,
            request_id=request_id,
            actor=caller.actor,
            timestamp=timestamp,
            operation=operation,
        ).build()
        if (
            all(item.member is None for item in plan.changes)
            and not plan.pending
            and not plan.source_members
            and not plan.definition_members
        ):
            return _already_done(instance, head=head, plan=plan, request=request)
        lowered = _lower(
            plan,
            because=request.because,
            planned_at=head,
            read_at=read_at,
            operation=operation,
        )
    except RepinNeedsWorkspaceError as ws_err:
        return refuse(
            ws_err.refusal,
            required_workspace_sources=ws_err.required_workspace_sources,
        )
    except (WriteRefusalError, ReadRefusalError) as error:
        return refuse(_refusal(error))
    # The candidate admission evaluated, kept so an accepted write reports the
    # verdicts that evaluation computed instead of re-deriving them.
    admitted: list[CandidateRecord] = []
    coordinator = _coordinator(instance, lowered.claim_ids, admitted=admitted)
    repin_planner_ctx = (
        _active_repin_planner(plan.repin_planners[0])
        if plan.repin_planners and not plan.uses_staged_rebinds and not plan.source_members
        else nullcontext()
    )
    repin_obs_ctx = (
        active_repin_workspace_observation(
            request.workspace_observation,
            allow_same_request_token=obs_token,
            request_id=request_id,
        )
        if plan.repin_planners
        else nullcontext()
    )
    if plan.automation_definition_paths:
        live_head = instance.accepted_coordinate()
        moved = automation_definition_moved(
            instance,
            read_at=read_at,
            head=live_head,
            paths=plan.automation_definition_paths,
        )
        if moved is not None:
            label, seq, actor = moved
            return refuse(
                WriteRefusal(
                    code="cruxible.write.slot_changed",
                    message=(
                        f"{label} changed after your read: revised in generation {seq} by {actor}"
                    ),
                    field_path="$.definitions",
                    repair="Re-read the definition and rebuild against the new head",
                )
            )
    if plan.targeted_slot_checks:
        live_head = instance.accepted_coordinate()
        if live_head.git_oid != head.git_oid and _targeted_slot_checks_moved(
            instance, baseline=head, at=live_head, checks=plan.targeted_slot_checks
        ):
            moved_refusal = _slot_moved(
                instance, planned_at=head, read_at=read_at, request=request, at=live_head
            )
            if moved_refusal is not None:
                return refuse(moved_refusal)
            return refuse(
                WriteRefusal(
                    code="cruxible.write.slot_changed",
                    message="Targeted slot value changed after your read coordinate.",
                    repair="Re-read the Subject and retry the write against the new head",
                )
            )

    def _coexisting_ctx() -> Any:
        return (
            coexisting_many_claims_ctx(operation, lowered.coexisting_many_identities)
            if lowered.coexisting_many_identities
            else nullcontext()
        )

    with _coexisting_ctx():
        restates_unchanged = _restates_only(plan, request) and _previews_unchanged(
            coordinator, caller=caller, lowered=lowered, timestamp=timestamp, operation=operation
        )
    if restates_unchanged:
        # S2: every change restates a live value on the evidence it already
        # cites: answer unchanged and write nothing (no intent, no proposal).
        return _already_done(instance, head=head, plan=plan, request=request)
    if request.dry_run:
        # A minted id is assigned from the submitted operation, which a dry run
        # never makes: it reports the Subjects whose ids are known now.
        with repin_obs_ctx, repin_planner_ctx, _coexisting_ctx():
            return _dry_run(
                instance,
                head=head,
                coordinator=coordinator,
                caller=caller,
                request=request,
                plan=plan,
                lowered=lowered,
                timestamp=timestamp,
                operation=operation,
            )
    view = coordinator.create(
        actor=caller.actor,
        payload=lowered.payload,
        canonical_timestamp=timestamp,
        base_coordinate=(
            AcceptedCoordinate.from_internal(head)
            if (plan.automation_definition_paths or plan.targeted_slot_checks)
            else None
        ),
        reference_expectations=lowered.expectations or None,
        intent_id=operation,
    )
    prior_proposal_id = view.intent.candidate_status.proposal_id
    # This write activates what it admits, in this request: its submission is
    # handed to that activation instead of read back.
    handoff = SettlementHandoff(instance.prepared_evaluations)

    def _check_write_head(
        evaluated_at: AcceptedProjectionCoordinate,
        _tree: Mapping[str, bytes],
    ) -> None:
        from cruxible_core.proposals.proposals import ProposalHeadMovedError

        if (
            plan.automation_definition_paths
            and automation_definition_moved(
                instance,
                read_at=read_at,
                head=evaluated_at,
                paths=plan.automation_definition_paths,
            )
            is not None
        ):
            raise ProposalHeadMovedError("automation definition changed after read coordinate")
        if (
            plan.targeted_slot_checks
            and evaluated_at.git_oid != head.git_oid
            and _targeted_slot_checks_moved(
                instance, baseline=head, at=evaluated_at, checks=plan.targeted_slot_checks
            )
        ):
            raise ProposalHeadMovedError("targeted slot value changed after planning coordinate")

    with repin_obs_ctx, repin_planner_ctx, _coexisting_ctx():
        submitted = coordinator.submit(
            view.intent.intent_id,
            actor=caller.actor,
            settlement=handoff,
            check_head=(
                _check_write_head
                if (plan.automation_definition_paths or plan.targeted_slot_checks)
                else None
            ),
        )
    intent = submitted.intent
    try:
        _bind_pending(
            instance,
            plan,
            lowered,
            head=_evaluated_head(instance, intent, head),
            operation=intent.intent_id,
        )
    except AuthoringLoweringError:
        # Preflight reports the structured lowering refusal below.
        pass
    subjects_added = _subjects_added(plan)
    changes = _change_outcomes(plan, lowered, intent)
    status = submitted.status
    if status.state in {"preflight_refused", "conflicted_after_rebase"} or (
        status.proposal_id is None and status.state != "accepted"
    ):
        refusal = _slot_moved(instance, planned_at=head, read_at=read_at, request=request) or (
            _preflight_refusal(intent.last_preflight, lowered)
            if status.state == "preflight_refused" and intent.last_preflight is not None
            else WriteRefusal(
                code="cruxible.write.head_moved",
                message="Accepted state moved while this write was being submitted.",
                repair="Run the same write again; it is checked against the new head",
            )
        )
        return WriteOutcome(
            status="refused",
            changes=changes,
            subjects_added=subjects_added,
            coordinate=compact_coordinate(instance, head),
            refusal=refusal,
            frontier=_definition_frontier(plan, intent.last_preflight),
            lint=_definition_lint(instance, plan, lowered, head),
        )
    kit_warnings = _definition_kit_warnings(instance, plan, status.candidate_digest)
    if status.state == "accepted":
        if status.proposal_id is None and _no_proposal_is_unchanged(plan, request):
            unchanged_coord = (
                head
                if status.accepted_generation is None
                else instance.resolve_accepted_coordinate(
                    git_oid=status.accepted_generation.git_oid,
                    semantic_root=status.accepted_generation.semantic_root,
                    generation_root=status.accepted_generation.generation_root,
                    compiler_digest=status.accepted_generation.compiler_digest,
                )
            )
            return WriteOutcome(
                status="unchanged",
                changes=_unchanged_at(instance, unchanged_coord, plan, changes),
                coordinate=compact_coordinate(instance, unchanged_coord),
                accepted_coordinate=_full(unchanged_coord) if request.full_coordinate else None,
                lint=_definition_lint(instance, plan, lowered, unchanged_coord),
                kit_warnings=kit_warnings,
            )
        resolved_candidate = (
            admitted[-1]
            if admitted
            else (
                None
                if status.candidate_digest is None
                else instance.proposal_evidence().read_candidate(status.candidate_digest)
            )
        )
        return _accepted(
            instance,
            plan=plan,
            head=head,
            accepted=status.accepted_generation,
            request=request,
            changes=changes,
            subjects_added=subjects_added,
            proposal=None,
            candidate=resolved_candidate,
            lint=_definition_lint(instance, plan, lowered, head),
            kit_warnings=kit_warnings,
        )
    assert status.proposal_id is not None
    proposal_id = status.proposal_id
    reused_existing_admission = (
        prior_proposal_id is not None and prior_proposal_id == proposal_id
    ) or _admission_predates_timestamp(instance, proposal_id, timestamp)
    if (
        plan.authoring_origins or request.authoring_origins
    ) and status.candidate_digest is not None:
        origins_refusal = _persist_authoring_origins(
            instance,
            proposal_id=proposal_id,
            candidate_digest=status.candidate_digest,
            origins=plan.authoring_origins,
            caller_supplied_origins=bool(request.authoring_origins),
            reused_existing_admission=reused_existing_admission,
        )
        if origins_refusal is not None:
            return refuse(origins_refusal)
    if plan.repin_planners:
        instance.mark_repin_proposal_epoch(proposal_id)
    evaluated_at = _evaluated_head(instance, intent, head)
    reason = _approval_reason(
        requires_approval=status.state == "awaiting_external_approval",
        caller=caller,
        accept=request.accept,
        requires_admin=plan.has_provider_code,
    )
    if reason is None and status.state == "ready_to_activate":
        from cruxible_core.service.authoring.documents import service_activate_playbill_proposal

        # Compute pre-acceptance blast radius on the hot pre-activation base right before
        # settlement activates the candidate (including recompiled successors and CAS retries),
        # so newly created same-batch dependents, post-retirement digests, and head races
        # never pollute the result or trigger a historical projection rebuild.
        captured_blast: list[Any] = [None, False]
        captured_cand: list[CandidateRecord | None] = [None]

        def _capture_pre_blast_radius(
            base: AcceptedProjectionCoordinate,
            cand: CandidateRecord,
            cand_tree: Mapping[str, bytes],
        ) -> None:
            captured_cand[0] = cand
            if plan.automation_definition_paths:
                moved = automation_definition_moved(
                    instance,
                    read_at=read_at,
                    head=base,
                    paths=plan.automation_definition_paths,
                )
                if moved is not None:
                    label, seq, actor = moved
                    raise ProposalStale(
                        proposal_id,
                        reason="changed_since_base",
                        detail=(
                            f"{label} changed after your read: "
                            f"revised in generation {seq} by {actor}"
                        ),
                    )
            if (
                plan.targeted_slot_checks
                and base.git_oid != head.git_oid
                and _targeted_slot_checks_moved(
                    instance, baseline=head, at=base, checks=plan.targeted_slot_checks
                )
            ):
                raise ProposalStale(
                    proposal_id,
                    reason="changed_since_base",
                    detail="targeted slot value changed after planning coordinate",
                )
            written = frozenset(member.path for member in getattr(cand, "members", ()))
            captured_blast[0] = _write_blast_radius(
                instance,
                base,
                plan,
                changes,
                written_paths=written,
                candidate_bytes=cand_tree.get,
                check_slots=(base.git_oid != evaluated_at.git_oid),
            )
            captured_blast[1] = True

        handoff.before_activate = _capture_pre_blast_radius
        try:
            with (
                active_repin_workspace_observation(
                    request.workspace_observation,
                    allow_same_request_token=obs_token,
                    request_id=request_id,
                )
                if plan.repin_planners
                else nullcontext(),
                _active_repin_planner(plan.repin_planners[0])
                if plan.repin_planners and not plan.uses_staged_rebinds and not plan.source_members
                else nullcontext(),
                _coexisting_ctx(),
            ):
                if plan.repin_planners:
                    receipt = service_activate_playbill_proposal(
                        instance,
                        proposal_id=proposal_id,
                        activated_by=caller.actor.actor_id,
                        handoff=handoff,
                        may_activate_provider_code=caller.may_activate_provider_code,
                        operator=caller.operator,
                        workspace_observation=request.workspace_observation,
                        _same_request_observation_receipt=obs_token,
                        _same_request_id=request_id,
                    )
                else:
                    receipt = service_activate_playbill_proposal(
                        instance,
                        proposal_id=proposal_id,
                        activated_by=caller.actor.actor_id,
                        handoff=handoff,
                        may_activate_provider_code=caller.may_activate_provider_code,
                        operator=caller.operator,
                    )
        except (SettlementIntegrityError, ProposalStale) as exc:
            if plan.repin_planners and isinstance(exc, ProposalStale) and exc.reason is not None:
                if exc.reason == "cruxible.repin.workspace_observation_required":
                    return refuse(
                        WriteRefusal(
                            code=exc.reason,
                            message=exc.detail or str(exc),
                            repair=(
                                "Supply a scoped workspace_observation covering the required "
                                "workspace sources."
                            ),
                        ),
                        required_workspace_sources=tuple(exc.required_workspace_sources),
                    )
                if exc.reason.startswith("cruxible.repin.") or exc.reason in {
                    "input_unavailable",
                    "origin_cycle",
                }:
                    refusal_code = (
                        exc.reason
                        if exc.reason.startswith("cruxible.repin.")
                        else "cruxible.repin.inputs_moved"
                    )
                    repair_by_reason = {
                        "cruxible.repin.workspace_observation_stale": (
                            "Run a fresh coverage observation for the required workspace sources "
                            "and retry."
                        ),
                        "cruxible.repin.workspace_observation_invalid": (
                            "Observe the current workspace with the client and retry."
                        ),
                        "cruxible.repin.citation_drifted": (
                            "Inspect drifted citations, rebind or restate them, and retry."
                        ),
                        "cruxible.repin.retired_or_unverified": (
                            "Inspect the upstream Claim(s), then revise or retire dependents "
                            "manually."
                        ),
                    }
                    repair_msg = repair_by_reason.get(
                        exc.reason,
                        "Replan and resubmit the write against the current accepted head.",
                    )
                    return refuse(
                        WriteRefusal(
                            code=refusal_code,
                            message=exc.detail or str(exc),
                            repair=repair_msg,
                        ),
                        required_workspace_sources=tuple(exc.required_workspace_sources),
                    )
            # A lost-head write may recompile once. A pin/lowering refusal
            # still reports the write's existing slot/head repair below.
            if instance.accepted_coordinate().git_oid == evaluated_at.git_oid:
                raise
            receipt = None
        if isinstance(receipt, ProposalRecompiled):
            if receipt.proposal_id is None and (
                plan.automation_definition_paths or plan.targeted_slot_checks
            ):
                receipt = None
            else:
                # Only a Procedure's proposal recompiles to already-live; a write's names one.
                assert receipt.proposal_id is not None
                if (
                    plan.authoring_origins or request.authoring_origins
                ) and receipt.candidate_digest is not None:
                    recompiled_reused = _admission_predates_timestamp(
                        instance, receipt.proposal_id, timestamp
                    )
                    recompiled_refusal = _persist_authoring_origins(
                        instance,
                        proposal_id=receipt.proposal_id,
                        candidate_digest=receipt.candidate_digest,
                        origins=plan.authoring_origins,
                        caller_supplied_origins=bool(request.authoring_origins),
                        reused_existing_admission=recompiled_reused,
                    )
                    if recompiled_refusal is not None:
                        return refuse(recompiled_refusal)
                checked_at = instance.coordinate_for_oid(receipt.accepted_coordinate.git_oid)
                approval = _approval(
                    instance,
                    checked_at,
                    reason="independent_approval_required",
                    minimum=1,
                    caller=caller,
                    surface=request.surface,
                    proposal_id=receipt.proposal_id,
                    requires_admin=plan.has_provider_code,
                )
                recompiled_written, recompiled_blobs = _proposal_candidate_lookup(
                    instance, receipt.proposal_id, plan
                )
                recompiled_blast_radius = _write_blast_radius(
                    instance,
                    checked_at,
                    plan,
                    changes,
                    written_paths=recompiled_written,
                    candidate_bytes=recompiled_blobs,
                    check_slots=True,
                )
                return WriteOutcome(
                    status="awaiting_approval",
                    changes=changes,
                    definitions_applied=len(plan.definition_members) or None,
                    subjects_added=subjects_added,
                    proposal=WriteProposalRef(
                        proposal_id=receipt.proposal_id, state="awaiting_external_approval"
                    ),
                    coordinate=compact_coordinate(instance, checked_at),
                    approval=approval,
                    blast_radius=recompiled_blast_radius,
                    lint=_definition_lint(instance, plan, lowered, checked_at),
                    kit_warnings=_definition_kit_warnings(instance, plan, receipt.candidate_digest),
                    next=approval.approve or approval.activate,
                )
        if (
            receipt is not None
            and receipt.proposal_id != proposal_id
            and receipt.status == "accepted"
        ):
            from cruxible_core.service.proposals.proposals import _proposal_result

            successor = _proposal_result(instance, receipt.proposal_id)
            evaluated_at = instance.coordinate_for_oid(successor.evaluation.evaluated_base_oid)
            if successor.candidate is not None:
                admitted.append(successor.candidate)
        if (
            receipt is not None
            and receipt.status == "accepted"
            and receipt.accepted_coordinate is not None
        ):
            pre_blast_radius = (
                captured_blast[0]
                if captured_blast[1]
                else _write_blast_radius(instance, evaluated_at, plan, changes)
            )
            resolved_candidate = (
                admitted[-1]
                if admitted
                else (
                    captured_cand[0]
                    if captured_cand[0] is not None
                    else (
                        None
                        if status.candidate_digest is None
                        else instance.proposal_evidence().read_candidate(status.candidate_digest)
                    )
                )
            )
            return _accepted(
                instance,
                plan=plan,
                head=evaluated_at,
                accepted=AcceptedCoordinate.model_validate(
                    receipt.accepted_coordinate.model_dump(mode="json")
                ),
                request=request,
                changes=changes,
                subjects_added=subjects_added,
                proposal=WriteProposalRef(proposal_id=receipt.proposal_id, state="accepted"),
                candidate=resolved_candidate,
                blast_radius=pre_blast_radius,
                lint=_definition_lint(instance, plan, lowered, evaluated_at),
                kit_warnings=kit_warnings,
            )
        return WriteOutcome(
            status="refused",
            changes=changes,
            subjects_added=subjects_added,
            proposal=WriteProposalRef(proposal_id=proposal_id, state="conflicted_after_rebase"),
            coordinate=compact_coordinate(instance, instance.accepted_coordinate()),
            refusal=_slot_moved(instance, planned_at=head, read_at=read_at, request=request)
            or WriteRefusal(
                code="cruxible.write.head_moved",
                message="Another change was accepted first, so this one was not activated.",
                repair="Run the same write again; it is checked against the new head",
            ),
        )
    approval = _approval(
        instance,
        evaluated_at,
        reason=reason or "independent_approval_required",
        minimum=1 if status.state == "awaiting_external_approval" else 0,
        caller=caller,
        surface=request.surface,
        proposal_id=proposal_id,
        requires_admin=plan.has_provider_code,
    )
    candidate = (
        None
        if status.candidate_digest is None
        else instance.proposal_evidence().read_candidate(status.candidate_digest)
    )
    if candidate is not None:
        written = {member.path for member in getattr(candidate, "members", ())}
        attached_claim_ids = _candidate_attached_claim_ids(candidate)
        changes = _change_outcomes(
            plan,
            lowered,
            intent,
            unchanged=lambda item: (
                item.revises is not None
                and claim_path(item.revises) not in written
                and item.revises not in attached_claim_ids
            ),
        )
    pending_written, pending_blobs = _proposal_candidate_lookup(
        instance, proposal_id, plan, candidate=candidate
    )
    pending_attachments = (
        _attachments_by_claim_from_bytes(pending_written, pending_blobs)
        if pending_written is not None and pending_blobs is not None
        else None
    )
    changes, warnings, retained_omitted = _with_verdicts(
        instance,
        head=evaluated_at,
        plan=plan,
        changes=changes,
        verdicts=_pending_verdicts(
            instance,
            evaluated_at,
            plan,
            {} if candidate is None else _candidate_verdicts(candidate),
            attached_support=(
                None if candidate is None else _candidate_attachment_support(candidate)
            ),
        ),
        surface=request.surface,
        because=request.because,
        base_head=evaluated_at,
        after_claim_bytes=pending_blobs,
        written_attachments=pending_attachments,
    )
    blast_radius = _write_blast_radius(
        instance,
        evaluated_at,
        plan,
        changes,
        written_paths=pending_written,
        candidate_bytes=pending_blobs,
    )
    return WriteOutcome(
        status="awaiting_approval",
        changes=changes,
        definitions_applied=len(plan.definition_members) or None,
        subjects_added=subjects_added,
        proposal=WriteProposalRef(proposal_id=proposal_id, state=status.state),
        coordinate=compact_coordinate(instance, evaluated_at),
        approval=approval,
        blast_radius=blast_radius,
        warnings=warnings,
        retained_citations_omitted=retained_omitted,
        lint=_definition_lint(instance, plan, lowered, evaluated_at),
        kit_warnings=kit_warnings,
        next=approval.approve or approval.activate,
    )


def _admission_predates_timestamp(
    instance: PlaybillInstance,
    proposal_id: str,
    timestamp: str,
) -> bool:
    """Return True if ``proposal_id`` already had an admission recorded before ``timestamp``."""
    from cruxible_client.contracts.errors import ProposalIntegrityError, ProposalNotFoundError

    try:
        admission = instance.proposal_evidence().read_admission(proposal_id)
    except (ProposalNotFoundError, ProposalIntegrityError):
        return False
    return admission.admitted_at < timestamp


def _persist_authoring_origins(
    instance: PlaybillInstance,
    *,
    proposal_id: str,
    candidate_digest: str,
    origins: Mapping[str, Mapping[str, Literal["explicit", "defaulted", "inferred", "inherited"]]],
    caller_supplied_origins: bool = False,
    reused_existing_admission: bool = False,
) -> WriteRefusal | None:
    """Persist candidate-bound authoring origins without ever mutating an existing admission.

    Returns ``None`` on fresh persistence or idempotent identical replay, and a
    coded :class:`WriteRefusal` when a replay supplies conflicting attribution
    against an already-admitted proposal.
    """
    from cruxible_core.proposals.proposal_evidence import AuthoringOriginsConflictError

    evidence = instance.proposal_evidence()
    candidate = evidence.read_candidate(candidate_digest)
    member_paths = {member.path for member in candidate.members}
    filtered: dict[str, dict[str, Literal["explicit", "defaulted", "inferred", "inherited"]]] = {}
    for path, fields in origins.items():
        if not fields:
            continue
        resolved_path = path
        if (
            path.startswith("providers/")
            and path.endswith("/__staged__.json")
            and path not in member_paths
        ):
            prefix = path.removesuffix("__staged__.json")
            matches = sorted(
                mp for mp in member_paths if mp.startswith(prefix) and mp.endswith(".json")
            )
            if len(matches) == 1:
                resolved_path = matches[0]
        if resolved_path in member_paths:
            filtered[resolved_path] = dict(fields)

    if evidence.has_authoring_origins(proposal_id):
        existing = evidence.read_authoring_origins(proposal_id, candidate_digest)
        if existing == filtered:
            return None
        if caller_supplied_origins:
            return WriteRefusal(
                code="cruxible.proposal.authoring_origins_conflict",
                message=(
                    f"Proposal {proposal_id} already exists for this candidate with different "
                    "authoring attribution; existing immutable proposal evidence was preserved."
                ),
                field_path="$.authoring_origins",
                repair=(
                    "Inspect the existing proposal or resubmit with a distinct rationale "
                    "(because=)."
                ),
            )
        return None

    if reused_existing_admission:
        if caller_supplied_origins:
            return WriteRefusal(
                code="cruxible.proposal.authoring_origins_conflict",
                message=(
                    f"Proposal {proposal_id} was already admitted without stored authoring "
                    "origins; immutable proposal evidence cannot be retroactively mutated."
                ),
                field_path="$.authoring_origins",
                repair=(
                    "Inspect the existing proposal or resubmit with a distinct rationale "
                    "(because=)."
                ),
            )
        return None

    if not filtered:
        return None
    try:
        evidence.write_authoring_origins(proposal_id, candidate_digest, filtered)
    except AuthoringOriginsConflictError:
        if caller_supplied_origins:
            return WriteRefusal(
                code="cruxible.proposal.authoring_origins_conflict",
                message=(
                    f"Proposal {proposal_id} already exists for this candidate with different "
                    "authoring attribution; existing immutable proposal evidence was preserved."
                ),
                field_path="$.authoring_origins",
                repair=(
                    "Inspect the existing proposal or resubmit with a distinct rationale "
                    "(because=)."
                ),
            )
    return None


def _already_done(
    instance: PlaybillInstance,
    *,
    head: AcceptedProjectionCoordinate,
    plan: _Plan,
    request: WriteRequest,
) -> WriteOutcome:
    """Every change is already live: unchanged, with nothing submitted (S2).

    A write that also carries doc edits, or any change but a set/add (a
    create resolving to an existing Subject), answers accepted at the head, as
    before: its doc writes and confirmations happen on the client.
    """

    changes = tuple(
        ChangeOutcome(op=item.op, **(item.unchanged_outcome or item.outcome))
        for item in plan.changes
    )
    changes, warnings, _retained_omitted = _with_verdicts(
        instance,
        head=head,
        plan=plan,
        changes=changes,
        verdicts=_accepted_verdicts(instance, head, plan),
        surface=request.surface,
        because=request.because,
    )
    first = next((item.subject for item in changes if item.subject is not None), None)
    if request.docs or any(item.op not in ("set", "add") for item in plan.changes):
        # A write carrying doc edits is not unchanged: the client writes the
        # files and confirms them against this answer (accepted, at the head).
        # Nor is a create that resolved to the Subject holding its key: S2's
        # unchanged answer is for set/add restating a live value.
        return WriteOutcome(
            status="would_accept" if request.dry_run else "accepted",
            changes=changes,
            coordinate=compact_coordinate(instance, head),
            base=None if request.dry_run else compact_coordinate(instance, head),
            accepted_coordinate=_full(head) if request.full_coordinate else None,
            warnings=warnings,
            next=None if first is None else _render_get(request.surface, first),
        )
    return WriteOutcome(
        status="unchanged",
        changes=changes,
        coordinate=compact_coordinate(instance, head),
        accepted_coordinate=_full(head) if request.full_coordinate else None,
        warnings=warnings,
        next=None if first is None else _render_get(request.surface, first),
    )


def _restates_only(plan: _Plan, request: WriteRequest) -> bool:
    """Whether every change restates a live value in the writer's own words.

    Such a write may change nothing. A change citing a Capture (file, snapshot,
    or existing-Capture evidence) is left to submit: the same content under that
    Capture is a re-observation, recorded as before.
    """

    def _own_words_only(member: AuthoringChangeSetMember) -> bool:
        return (
            isinstance(member, ClaimAuthoringPayload)
            and isinstance(member.source, SelfSourceBody)
            and not member.additional_sources
        )

    return (
        not request.docs
        and not plan.pending
        and not plan.source_members
        and not plan.definition_members
        and bool(plan.changes)
        and all(
            item.member is None
            or (
                item.unchanged_outcome is not None
                and item.capture is None
                and _own_words_only(item.member)
            )
            for item in plan.changes
        )
    )


def _previews_unchanged(
    coordinator: AuthoringIntentCoordinator,
    *,
    caller: WriteCaller,
    lowered: _Lowered,
    timestamp: str,
    operation: str,
) -> bool:
    """Whether the write lowers to nothing: no member changes (S2).

    Run only for a write of own-words restatements (``_restates_only``), so
    the preflight is paid only where the write may change nothing.
    """

    _intent, computed = coordinator.preview(
        actor=caller.actor,
        payload=lowered.payload,
        canonical_timestamp=timestamp,
        reference_expectations=lowered.expectations or None,
        intent_id=operation,
    )
    if computed.result.verdict != "passed" or computed.lowered is None:
        return False
    return computed.lowered.idempotent


def _procedure_member_name_and_field(member: Any) -> tuple[str, str] | None:
    """Return ``(procedure_name, payload_relative_field)`` for a ``ProcedureAuthoringPayload``."""
    defn = member.definition
    if isinstance(defn, Mapping):
        top_name = defn.get("name")
        if isinstance(top_name, str) and top_name:
            return top_name, "definition.name"
        raw_ident = defn.get("identity")
        if isinstance(raw_ident, Mapping):
            ident_name = raw_ident.get("name")
            if isinstance(ident_name, str) and ident_name:
                return ident_name, "definition.identity.name"
        return None
    top_name = getattr(defn, "name", None)
    if isinstance(top_name, str) and top_name:
        return top_name, "definition.name"
    ident_name = getattr(getattr(defn, "identity", None), "name", None)
    if isinstance(ident_name, str) and ident_name:
        return ident_name, "definition.identity.name"
    return None


def automation_definition_paths(
    members: Sequence[AuthoringChangeSetMember],
) -> tuple[tuple[str, str], ...]:
    """Return ``(label, ledger_path)`` pairs for automation definitions in ``members``."""
    from cruxible_client.contracts.authoring.models import (
        LineAuthoringPayload,
        ProcedureAuthoringPayload,
        ProcedureMandateAuthoringPayload,
        TriggerAuthoringPayload,
    )
    from cruxible_client.contracts.procedure_mandates import procedure_mandate_path
    from cruxible_client.contracts.procedures.artifacts import procedure_path
    from cruxible_client.contracts.procedures.line_specs import line_spec_path
    from cruxible_client.contracts.triggers import trigger_path

    checked: list[tuple[str, str]] = []
    for member in members:
        if isinstance(member, ProcedureAuthoringPayload):
            name_and_field = _procedure_member_name_and_field(member)
            if name_and_field is not None:
                pname, _rel = name_and_field
                checked.append((f"Procedure:{pname}", procedure_path(pname)))
        elif isinstance(member, LineAuthoringPayload):
            checked.append((f"Line:{member.name}", line_spec_path(member.name)))
        elif isinstance(member, ProcedureMandateAuthoringPayload):
            checked.append((f"ProcedureMandate:{member.name}", procedure_mandate_path(member.name)))
        elif isinstance(member, TriggerAuthoringPayload):
            checked.append((f"Trigger:{member.name}", trigger_path(member.name)))
    return tuple(checked)


def automation_definition_moved(
    instance: PlaybillInstance,
    *,
    read_at: AcceptedCoordinate | AcceptedProjectionCoordinate,
    head: AcceptedCoordinate | AcceptedProjectionCoordinate,
    paths: Sequence[tuple[str, str]],
    read_seq: int | None = None,
) -> tuple[str, int, str] | None:
    """Return ``(label, sequence, actor_id)`` for any automation path revised after ``read_at``."""
    if not paths or read_at.git_oid == head.git_oid:
        return None
    read_public = (
        read_at
        if isinstance(read_at, AcceptedCoordinate)
        else AcceptedCoordinate.from_internal(read_at)
    )
    head_public = (
        head if isinstance(head, AcceptedCoordinate) else AcceptedCoordinate.from_internal(head)
    )
    if read_seq is None:
        with instance.accepted_history_reader(at=read_public) as read_history:
            read_seq = int(read_history.sequence)
    with instance.accepted_history_reader(at=head_public) as history:
        for label, art_path in paths:
            location = history.latest_member(art_path)
            if location is not None and location.sequence > read_seq:
                actor = history.generation(location.sequence).actor_id or "unknown"
                return (label, int(location.sequence), actor)
    return None


def _shown_value_from_claim_object(statement_object: Any) -> object:
    if isinstance(statement_object, SubjectClaimObject):
        return statement_object.address.artifact_path.removeprefix("subjects/").removesuffix(
            ".json"
        )
    if isinstance(statement_object, LiteralClaimObject):
        return statement_object.value
    return None


def targeted_slot_recompile_guard(
    instance: PlaybillInstance,
    *,
    intent: Any,
    base: AcceptedProjectionCoordinate,
    head: AcceptedProjectionCoordinate,
) -> tuple[str | None, tuple[str, ...]]:
    """Re-verify targeted ``many``-slot concurrency guards during proposal recompilation.

    Returns ``(stale_detail, coexisting_many_member_identities)``. Uses only
    O(1) blob reads and composite indexed lookups at ``base`` and ``head``
    (never ``immutable_tree_at(base)`` and never scanning unrelated siblings).
    """
    from cruxible_client.contracts.claim_types import claim_type_path, parse_claim_type
    from cruxible_client.contracts.claims import NoneClaimObject

    payload = intent.payload
    if not isinstance(payload, ChangeSetAuthoringPayload):
        return None, ()
    pinned_slots: set[tuple[str, str, str | None]] = {
        (exp.subject_path, exp.predicate, exp.qualifier)
        for exp in (intent.reference_expectations or ())
        if isinstance(exp, AuthoringSlotExpectation)
    }
    retired_in_set: set[str] = {
        m.retires for m in payload.members if isinstance(m, ClaimRetirementMember)
    }
    coexisting_ids: list[str] = []
    moved = base.git_oid != head.git_oid

    for member in payload.members:
        if isinstance(member, ClaimRetirementMember):
            if not moved:
                continue
            raw_base = instance.blob_at(base.git_oid, claim_path(member.retires))
            if raw_base is None:
                continue
            base_claim = parse_claim(raw_base, path=claim_path(member.retires))
            slot_key = (
                base_claim.statement.subject.artifact_path,
                base_claim.statement.predicate,
                base_claim.statement.qualifier,
            )
            if slot_key in pinned_slots:
                continue
            ct_path = claim_type_path(base_claim.statement.predicate)
            raw_ct = instance.blob_at(base.git_oid, ct_path)
            if raw_ct is None:
                continue
            claim_type = parse_claim_type(raw_ct, path=ct_path)
            if claim_type.cardinality != "many":
                continue
            raw_head = instance.blob_at(head.git_oid, claim_path(member.retires))
            if raw_head is None:
                return f"{member.retires} is no longer present at the head since its base", ()
            head_claim = parse_claim(raw_head, path=claim_path(member.retires))
            if (
                head_claim.lifecycle.state != "live"
                or claim_artifact_digest(head_claim).tagged
                != claim_artifact_digest(base_claim).tagged
            ):
                return (
                    f"{member.retires} changed or was retired at the head since its base",
                    (),
                )
            if _claim_live_evidence_at(instance, base, member.retires) != _claim_live_evidence_at(
                instance, head, member.retires
            ):
                return (
                    f"{member.retires} evidence attachments changed at the head since its base",
                    (),
                )
            stmt_obj = base_claim.statement.object
            if isinstance(stmt_obj, (SubjectClaimObject, LiteralClaimObject)):
                shown = _shown_value_from_claim_object(stmt_obj)
                wanted = _value_key(shown)
                at_base = _slot_claims_for_value_type_at(
                    instance,
                    base,
                    slot_key[0],
                    slot_key[1],
                    claim_type.value,
                    shown,
                    qualifier=slot_key[2],
                )
                at_head = _slot_claims_for_value_type_at(
                    instance,
                    head,
                    slot_key[0],
                    slot_key[1],
                    claim_type.value,
                    shown,
                    qualifier=slot_key[2],
                )
                if at_base is None or at_head is None:
                    return (
                        f"{slot_key[1]} targeted retirement could not be verified at the head",
                        (),
                    )
                if _slot_claim_sig(at_base, wanted) != _slot_claim_sig(at_head, wanted):
                    return (
                        f"{slot_key[1]} ({_brief_shown(shown)}) changed at the head since its base",
                        (),
                    )
            elif isinstance(stmt_obj, NoneClaimObject) and claim_type.inverse is not None:
                from cruxible_core.indexes.claim_units import object_unit_text
                from cruxible_core.indexes.typed_state import _object_fields

                unit = (
                    ""
                    if stmt_obj.of is None
                    else (
                        object_unit_text(
                            {"object_kind": stmt_obj.of.kind, **_object_fields(stmt_obj.of)}
                        )
                        or ""
                    )
                )
                if _slot_unit_none_claims_at(
                    instance, base, slot_key[0], slot_key[1], unit, slot_key[2]
                ) != _slot_unit_none_claims_at(
                    instance, head, slot_key[0], slot_key[1], unit, slot_key[2]
                ):
                    return (
                        f"{slot_key[1]} inverse unit changed at the head since its base",
                        (),
                    )
        elif isinstance(member, ClaimAuthoringPayload):
            if member.revises is not None:
                continue
            if member.statement.subject.selector.scheme == "subject-creation-v1":
                continue
            slot_key = (
                member.statement.subject.artifact_path,
                member.statement.predicate,
                member.statement.qualifier,
            )
            if slot_key in pinned_slots:
                continue
            draft_obj = member.statement.object
            if draft_obj.kind == "none":
                continue
            ct_path = claim_type_path(member.statement.predicate)
            raw_ct = instance.blob_at(base.git_oid, ct_path) or instance.blob_at(
                head.git_oid, ct_path
            )
            if raw_ct is None:
                continue
            claim_type = parse_claim_type(raw_ct, path=ct_path)
            if claim_type.cardinality != "many":
                continue
            disposed = {item.claim_id for item in member.existing_claim_dispositions}
            sample_at_base = _slot_sample_claims_at(
                instance,
                base,
                slot_key[0],
                slot_key[1],
                slot_key[2],
                limit=len(disposed) + len(retired_in_set) + 1,
                ordered=False,
            )
            has_undispositioned_at_base = any(
                item.claim_id not in disposed and item.claim_id not in retired_in_set
                for item in sample_at_base
            )
            if not has_undispositioned_at_base:
                continue
            if moved:
                pending_obj = (
                    isinstance(draft_obj, SubjectClaimObject)
                    and draft_obj.address.selector.scheme == "subject-creation-v1"
                )
                if not pending_obj:
                    shown = _shown_value_from_claim_object(draft_obj)
                    wanted = _value_key(shown)
                    at_base = _slot_claims_for_value_type_at(
                        instance,
                        base,
                        slot_key[0],
                        slot_key[1],
                        claim_type.value,
                        shown,
                        qualifier=slot_key[2],
                    )
                    at_head = _slot_claims_for_value_type_at(
                        instance,
                        head,
                        slot_key[0],
                        slot_key[1],
                        claim_type.value,
                        shown,
                        qualifier=slot_key[2],
                    )
                    if at_base is None or at_head is None:
                        return (
                            f"{slot_key[1]} targeted add could not be verified at the head",
                            (),
                        )
                    if _slot_claim_sig(at_base, wanted) != _slot_claim_sig(at_head, wanted):
                        return (
                            f"{slot_key[1]} ({_brief_shown(shown)}) changed at the head "
                            "since its base",
                            (),
                        )
                none_unit = _inverse_unit_for_object(instance, base, claim_type, draft_obj)
                if none_unit is not None:
                    if _slot_unit_none_claims_at(
                        instance, base, slot_key[0], slot_key[1], none_unit, slot_key[2]
                    ) != _slot_unit_none_claims_at(
                        instance, head, slot_key[0], slot_key[1], none_unit, slot_key[2]
                    ):
                        return (
                            f"{slot_key[1]} inverse unit changed at the head since its base",
                            (),
                        )
            coexisting_ids.append(authoring_member_identity(member))

    return None, tuple(coexisting_ids)


def _slot_moved(
    instance: PlaybillInstance,
    *,
    planned_at: AcceptedProjectionCoordinate,
    read_at: AcceptedProjectionCoordinate,
    request: WriteRequest,
    at: AcceptedProjectionCoordinate | None = None,
) -> WriteRefusal | None:
    """Why the plan no longer holds at ``at`` (the head by default), if it moved.

    Only for reporting: admission and settlement are what refuse the write.

    The write was planned at ``planned_at`` against the read coordinate
    ``read_at`` (the planned head itself when the caller named none). Planning
    again at the later head against that same read coordinate names the slot
    that changed, in the terms of the write rather than of the change set.
    """

    later = instance.accepted_coordinate() if at is None else at
    if later.git_oid == planned_at.git_oid:
        return None
    try:
        _Planner(instance, head=later, read_at=read_at, request=request).build()
    except (WriteRefusalError, ReadRefusalError) as error:
        return _refusal(error)
    return None


def _evaluated_head(
    instance: PlaybillInstance,
    intent: AuthoringIntent,
    fallback: AcceptedProjectionCoordinate,
) -> AcceptedProjectionCoordinate:
    """The head the submitted candidate was evaluated at: its preflight's coordinate."""

    preflight = intent.last_preflight
    if preflight is None:
        return fallback
    at = preflight.certificate.accepted_coordinate
    if at.git_oid == fallback.git_oid:
        return fallback
    return instance.resolve_accepted_coordinate(
        git_oid=at.git_oid,
        semantic_root=at.semantic_root,
        generation_root=at.generation_root,
        compiler_digest=at.compiler_digest,
    )


def _proposal_candidate_lookup(
    instance: PlaybillInstance,
    proposal_id: str,
    plan: _Plan,
    *,
    candidate: CandidateRecord | None = None,
) -> tuple[frozenset[str] | None, Callable[[str], bytes | None] | None]:
    """Return ``(written_paths, candidate_bytes_lookup)`` for a pending/recompiled proposal.

    Reads candidate blobs only for restatement revisions that need statement+pin comparison.
    """

    cand = candidate
    tree_oid: str | None = None
    try:
        evaluation = instance.proposal_evidence().read_evaluation(proposal_id)
        tree_oid = evaluation.evaluated_tree_oid
        if cand is None and evaluation.candidate_digest is not None:
            cand = instance.proposal_evidence().read_candidate(evaluation.candidate_digest)
    except Exception:
        pass
    written = None if cand is None else frozenset(m.path for m in getattr(cand, "members", ()))
    if tree_oid is None:
        return written, None
    restatement_paths = tuple(
        {
            *(
                claim_path(item.revises)
                for item in plan.changes
                if item.revises is not None
                and item.unchanged_outcome is not None
                and (written is None or claim_path(item.revises) in written)
            ),
            *(p for p in (written or ()) if p.startswith("claim-evidence/")),
        }
    )
    if not restatement_paths:
        return written, None
    blobs = instance.proposal_blobs(tree_oid, restatement_paths, proposal_id=proposal_id)
    return written, blobs.get


def _write_blast_radius(
    instance: PlaybillInstance,
    coordinate: AcceptedProjectionCoordinate,
    plan: _Plan,
    changes: tuple[ChangeOutcome, ...],
    *,
    written_paths: frozenset[str] | None = None,
    candidate_bytes: Callable[[str], bytes | None] | None = None,
    check_slots: bool = False,
) -> Any:
    from cruxible_core.service.discovery.blast_radius import (
        claim_statement_and_pins_unchanged,
        write_outcome_blast_radius,
    )

    skip: set[str] = set()
    extra_slots: list[tuple[str, str, str | None, str | None]] = []
    for item, outcome in zip(plan.changes, changes, strict=False):
        if item.revises is not None:
            path = claim_path(item.revises)
            if written_paths is not None and path not in written_paths:
                skip.add(item.revises)
                continue
            if item.unchanged_outcome is not None:
                if candidate_bytes is not None:
                    old_raw = instance.blob_at(coordinate.git_oid, path)
                    new_raw = candidate_bytes(path)
                    if old_raw is not None and new_raw is not None:
                        if claim_statement_and_pins_unchanged(
                            json.loads(old_raw), json.loads(new_raw)
                        ):
                            skip.add(item.revises)
                elif item.change is None or item.change.based_on is None:
                    skip.add(item.revises)
        elif (
            check_slots
            and not outcome.already_live
            and item.op == "set"
            and item.slot is not None
            and item.claim_type is not None
            and item.claim_type.cardinality != "many"
        ):
            subject_path, predicate = item.slot
            qualifier = (
                None
                if item.member is None or not hasattr(item.member, "statement")
                else getattr(item.member.statement, "qualifier", None)
            )
            extra_slots.append((subject_path, predicate, qualifier, outcome.claim))
    return write_outcome_blast_radius(
        instance,
        coordinate,
        changes,
        skip_reobserve_claims=frozenset(skip),
        extra_slot_targets=extra_slots,
    )


def _accepted(
    instance: PlaybillInstance,
    *,
    plan: _Plan,
    head: AcceptedProjectionCoordinate,
    accepted: AcceptedCoordinate | None,
    request: WriteRequest,
    changes: tuple[ChangeOutcome, ...],
    subjects_added: tuple[str, ...],
    proposal: WriteProposalRef | None,
    candidate: CandidateRecord | None = None,
    blast_radius: Any = None,
    lint: Any = None,
    kit_warnings: tuple[str, ...] = (),
) -> WriteOutcome:
    coordinate = (
        instance.accepted_coordinate()
        if accepted is None
        else instance.resolve_accepted_coordinate(
            git_oid=accepted.git_oid,
            semantic_root=accepted.semantic_root,
            generation_root=accepted.generation_root,
            compiler_digest=accepted.compiler_digest,
        )
    )
    attached_claims = (
        _candidate_attached_claim_ids(candidate) if candidate is not None else frozenset()
    )
    changes = _unchanged_at(instance, coordinate, plan, changes, attached_claims=attached_claims)

    def _after_reader(member_path: str) -> bytes | None:
        return instance.blob_at(coordinate.git_oid, member_path)

    accepted_attachments = (
        _attachments_by_claim_from_bytes(
            tuple(m.path for m in getattr(candidate, "members", ())),
            _after_reader,
        )
        if candidate is not None
        else None
    )
    changes, warnings, retained_omitted = _with_verdicts(
        instance,
        head=coordinate,
        plan=plan,
        changes=changes,
        verdicts=_committed_verdicts(instance, coordinate, plan, candidate),
        surface=request.surface,
        because=request.because,
        base_head=head,
        after_claim_bytes=_after_reader,
        written_attachments=accepted_attachments,
    )
    first = next((item.subject for item in changes if item.subject is not None), None)
    return WriteOutcome(
        status="accepted",
        changes=changes,
        definitions_applied=len(plan.definition_members) or None,
        subjects_added=subjects_added,
        proposal=proposal,
        coordinate=compact_coordinate(instance, coordinate),
        base=compact_coordinate(instance, head),
        accepted_coordinate=_full(coordinate) if request.full_coordinate else None,
        blast_radius=blast_radius,
        warnings=warnings,
        retained_citations_omitted=retained_omitted,
        lint=lint,
        kit_warnings=kit_warnings,
        next=_first_repair(warnings)
        or (None if first is None else _render_get(request.surface, first)),
    )


def _no_proposal_is_unchanged(plan: _Plan, request: WriteRequest) -> bool:
    """Whether a zero-change write reports ``unchanged`` across preview and submit."""

    return not request.docs and all(item.op in ("set", "add") for item in plan.changes)


def _unchanged_at(
    instance: PlaybillInstance,
    coordinate: AcceptedProjectionCoordinate,
    plan: _Plan,
    changes: tuple[ChangeOutcome, ...],
    *,
    attached_claims: frozenset[str] = frozenset(),
) -> tuple[ChangeOutcome, ...]:
    """Report a restating add whose Claim the accepted write left as it was as already live."""

    marked = list(changes)
    for position, item in enumerate(plan.changes):
        if item.unchanged_outcome is None or item.revises is None:
            continue
        if item.revises in attached_claims:
            continue
        content = instance.blob_at(coordinate.git_oid, claim_path(item.revises))
        if content is None:
            continue
        if claim_artifact_digest(parse_claim(content, path=claim_path(item.revises))).tagged == (
            item.unchanged_digest
        ):
            marked[position] = ChangeOutcome(op=item.op, **item.unchanged_outcome)
    return tuple(marked)


def _dry_run_snapshot_sizes(request: WriteRequest) -> dict[str, int]:
    """Compute virtual CAS sizes for inline snapshot observations during dry-run preview."""

    inline_snapshot_digests = {
        ev.observation.source_content_digest
        for change_item in request.changes
        for ev in _iter_evidence_items(getattr(change_item, "evidence", None))
        if isinstance(ev, SnapshotEvidence) and ev.observation is not None
    }
    sizes = {
        reg.spec.body_digest: reg.spec.byte_length
        for reg in request.sources
        if isinstance(reg.spec, SnapshotSourceSpec)
        and reg.spec.body_digest in inline_snapshot_digests
    }
    from cruxible_client.contracts.authoring.inputs import SourceInput

    for defn in request.definitions:
        if (
            isinstance(defn, SourceInput)
            and not defn.retire
            and isinstance(defn.spec, SnapshotSourceSpec)
            and defn.spec.body_digest in inline_snapshot_digests
        ):
            sizes.setdefault(defn.spec.body_digest, defn.spec.byte_length)
    for change_item in request.changes:
        for ev in _iter_evidence_items(getattr(change_item, "evidence", None)):
            if (
                isinstance(ev, SnapshotEvidence)
                and ev.observation is not None
                and ev.observation.source_content_digest in sizes
            ):
                sel = ev.observation.selector
                if sel.mode == "span" and sel.start_byte is not None and sel.end_byte is not None:
                    sizes[ev.observation.selected_bytes_digest] = sel.end_byte - sel.start_byte
    return sizes


def _pipeline_preview_pins(plan: _Plan, changed: Mapping[str, bytes]) -> PipelinePreviewPins | None:
    """Report compiler results from this preview only, without fetching state."""
    from cruxible_client.contracts.procedures.artifacts import parse_procedure
    from cruxible_client.contracts.procedures.line_specs import parse_line_spec

    lines: dict[str, PreviewLinePins] = {}
    digests: dict[str, str] = {}
    has_pipeline = False
    for label, path in plan.automation_definition_paths:
        kind, _, name = label.partition(":")
        if kind not in ("Procedure", "Line"):
            continue
        has_pipeline = True
        raw = changed.get(path)
        if raw is None:
            continue
        if kind == "Line":
            line = parse_line_spec(raw, path=path)
            lines[name] = PreviewLinePins(
                procedure_digest=line.procedure.artifact_digest,
                bindings=PreviewLinePins.binding_refs(line),
            )
        else:
            digests[name] = parse_procedure(raw, path=path).definition_digest
    return PipelinePreviewPins(lines=lines, definition_digests=digests) if has_pipeline else None


def _dry_run(
    instance: PlaybillInstance,
    *,
    head: AcceptedProjectionCoordinate,
    coordinator: AuthoringIntentCoordinator,
    caller: WriteCaller,
    request: WriteRequest,
    plan: _Plan,
    lowered: _Lowered,
    timestamp: str,
    operation: str,
) -> WriteOutcome:
    """Preview the write on its own path: preflight and evaluation, then stop (R12)."""

    dry_run_snapshot_sizes = _dry_run_snapshot_sizes(request)
    intent, computed = coordinator.preview(
        actor=caller.actor,
        payload=lowered.payload,
        canonical_timestamp=timestamp,
        reference_expectations=lowered.expectations,
        intent_id=operation,
        dry_run_snapshot_sizes=dry_run_snapshot_sizes or None,
    )
    if computed.lowered is not None:
        _bind_pending(instance, plan, lowered, head=head, operation=intent.intent_id, preview=True)
    subjects_added = _subjects_added(plan)
    changed_map = {} if computed.lowered is None else dict(computed.lowered.changed_members)
    changed = set(changed_map)
    dry_run_attachments = _attachments_by_claim_from_bytes(changed, changed_map.get)
    dry_run_attached_claims = frozenset(dry_run_attachments)
    changes = _change_outcomes(
        plan,
        lowered,
        intent,
        unchanged=lambda item: (
            item.revises is not None
            and claim_path(item.revises) not in changed
            and item.revises not in dry_run_attached_claims
        ),
    )
    compact = compact_coordinate(instance, head)
    lint = _definition_lint(instance, plan, lowered, head)
    if computed.result.verdict != "passed":
        return WriteOutcome(
            status="would_refuse",
            changes=changes,
            subjects_added=subjects_added,
            coordinate=compact,
            refusal=_preflight_refusal(computed.result, lowered),
            frontier=_definition_frontier(plan, computed.result),
            lint=lint,
        )
    from cruxible_core.authoring.preflight import preflight_changes_nothing

    if _no_proposal_is_unchanged(plan, request) and preflight_changes_nothing(computed.result):
        return WriteOutcome(
            status="unchanged",
            changes=_unchanged_at(instance, head, plan, changes),
            coordinate=compact,
            accepted_coordinate=_full(head) if request.full_coordinate else None,
            lint=lint,
        )
    changes, warnings, retained_omitted = _with_verdicts(
        instance,
        head=head,
        plan=plan,
        changes=changes,
        verdicts=_pending_verdicts(
            instance,
            head,
            plan,
            {}
            if computed.evaluation is None or computed.evaluation.candidate is None
            else _candidate_verdicts(computed.evaluation.candidate),
            attached_support=(
                None
                if computed.evaluation is None or computed.evaluation.candidate is None
                else _candidate_attachment_support(computed.evaluation.candidate)
            ),
        ),
        surface=request.surface,
        because=request.because,
        base_head=head,
        after_claim_bytes=changed_map.get,
        written_attachments=dry_run_attachments,
    )
    requires_approval = _requires_approval(computed)
    reason = _approval_reason(
        requires_approval=requires_approval,
        caller=caller,
        accept=request.accept,
        requires_admin=plan.has_provider_code,
    )
    blast_radius = _write_blast_radius(
        instance,
        head,
        plan,
        changes,
        written_paths=frozenset(changed_map),
        candidate_bytes=changed_map.get,
    )
    commit = _render_commit(request.surface, compact.git_oid, accept=request.accept)
    preview = (
        _pipeline_preview_pins(plan, changed_map)
        if request.surface == "sdk" and request.full_coordinate and plan.automation_definition_paths
        else None
    )
    if reason is None:
        return WriteOutcome(
            status="would_accept",
            pipeline_preview=preview,
            changes=changes,
            definitions_applied=len(plan.definition_members) or None,
            subjects_added=subjects_added,
            coordinate=compact,
            accepted_coordinate=_full(head) if request.full_coordinate else None,
            blast_radius=blast_radius,
            warnings=warnings,
            retained_citations_omitted=retained_omitted,
            lint=lint,
            next=commit,
        )
    approvers = (
        _eligible_approvers(instance, head, creator=caller.actor.actor_id)
        if reason == "independent_approval_required"
        else ()
    )
    return WriteOutcome(
        status="would_await_approval",
        pipeline_preview=preview,
        changes=changes,
        definitions_applied=len(plan.definition_members) or None,
        subjects_added=subjects_added,
        coordinate=compact,
        accepted_coordinate=_full(head) if request.full_coordinate else None,
        blast_radius=blast_radius,
        approval=ApprovalNeeded(
            reason=reason,
            minimum_approvals=1 if requires_approval else 0,
            eligible_approvers=approvers,
            activate="Submit it first; the outcome then names the activate call",
        ),
        warnings=warnings,
        retained_citations_omitted=retained_omitted,
        lint=lint,
        next=commit,
    )


def _requires_approval(computed: ComputedPreflight) -> bool:
    evaluation = computed.evaluation
    if evaluation is None or evaluation.candidate is None:
        return False
    return bool(cast(Any, evaluation.candidate).approval_requirements)


__all__ = ["WriteCaller", "requires_captured_evidence", "service_playbill_write"]
