"""Erase one retained Capture's body under the authority its contract grants.

The authority is governed state: the Capture's CaptureContract declares
``erasure: authorized_by_rule`` and pins the registered erasure rule. Accepting
that contract went through the instance's approval policy, and the declaration
is fixed for the contract's identity (succession keeps it equal), so the erase
itself is an operational act under it rather than another proposal: it cannot
make any Claim better supported, only less replayable, and every read shows
what was erased, by whom and why.

What is destroyed is the Capture's retained body, the objects replay reads: a
CAS-materialized commitment and a CAS source. The envelope (the evidence
record), its digest, the contract, the landing records and the erasure record
stay. A body is content-addressed, so the same bytes held by any other Capture
go with it, and reads of that Capture show the same erasure.

Refused, with the repair: a contract that does not authorize erasure; bytes
that live in the ledger (a ledger source or ledger materialization), which
erasing would mean rewriting accepted history and every mirror of it; a
Capture without accepted provenance or a retained body; and shared objects
held by governed Documents, Provider code, journals, Capture envelopes,
replay manifests, reducers or another Capture whose contract prohibits erasure.

Cost: the Capture's own envelope and bodies, the live Claims citing it
(one indexed range) with each one's citations, and a pass over indexed
``produced_capture``, ``terminal_egress``, and ``admission_bound`` records in
the procedure-run journal to verify no uncited landed Capture shares a body
under a differing erasure rule (envelope reads are skipped for contracts
sharing the same rule).
"""

from __future__ import annotations

import json
import sqlite3
import zlib
from collections.abc import Callable, Mapping
from contextlib import nullcontext
from typing import Any, Literal

from pydantic import BaseModel, ValidationError

from cruxible_client.contracts.canonical import canonical_bytes
from cruxible_client.contracts.capture_erasure import (
    CAPTURE_ERASURE_MAX_LISTED_CLAIMS,
    CaptureEraseRefusalCode,
    CaptureEraseRefusedError,
    CaptureEraseRequest,
    CaptureEraseResult,
    CaptureErasureRecord,
)
from cruxible_client.contracts.captures import (
    CAPTURE_COMPONENTS,
    COORDINATOR_SELF_SOURCE_CAPTURE_CONTRACTS,
    DIRECT_SELF_ASSERTED_CAPTURE_CONTRACT,
    SNAPSHOT_SOURCE_COORDINATE_TYPE,
    CaptureEnvelopeAny,
    CaptureFormatError,
    DeriveReducer,
    InputReceiptSetManifest,
    capture_components,
    capture_contract_digest,
    capture_receipt_digest,
    capture_retention_policy,
    foreign_source_capture_contract,
    parse_capture_contract,
    snapshot_source_contract_id,
    validate_capture_source,
)
from cruxible_client.contracts.captures import (
    CaptureContractAny as CaptureContract,
)
from cruxible_client.contracts.change_control import StateCoordinate
from cruxible_client.contracts.errors import (
    CanonicalEncodingError,
    CruxibleError,
    JournalIntegrityError,
)
from cruxible_client.contracts.projection import AcceptedCoordinate
from cruxible_client.contracts.public_names import public_name
from cruxible_client.contracts.repairs import (
    HandEditInstruction,
    HandEditRepair,
    RepairOperation,
    ServedRepair,
)
from cruxible_client.contracts.source_references import (
    ExternalSourceReference,
    LedgerSourceReference,
)
from cruxible_client.contracts.workspace_file import SourceReadManifestEntries
from cruxible_core.evidence.capture_erasures import (
    CaptureErasureStore,
    citing_live_claims,
    claims_left_without_evidence,
    erasure_journal_present,
    retained_body_digests,
)
from cruxible_core.evidence.claim_reobservations import (
    OBSERVED_CONTENTS_BODY,
    OBSERVED_ROWS_BODY,
    ROW_MAP_BODY,
    ROW_MAPS_BODY,
)
from cruxible_core.exhaust.backends import LocalJournalBackend
from cruxible_core.exhaust.line_inbox import POSTING_ITEMS_BODY
from cruxible_core.exhaust.payloads import UnavailablePayload, read_payload
from cruxible_core.exhaust.promotions import ExhaustReceiptSetManifestV1
from cruxible_core.exhaust.records import parse_journal_payload
from cruxible_core.indexes.projection import AcceptedProjectionCoordinate
from cruxible_core.procedures.execution import (
    ACQUIRED_MEMBER_CHUNKS_BODY_V1,
    ACQUIRED_MEMBERS_BODY_V1,
    CONSUMED_CAPTURES_BODY_V1,
)
from cruxible_core.procedures.terminal_dependencies import (
    ITEM_DEPENDENCIES_BODY_V3,
    ITEM_DEPENDENCIES_BODY_V4,
    TERMINAL_ITEM_CHUNK_V1,
    TERMINAL_ITEM_CHUNK_V2,
    TERMINAL_ITEMS_RECORD_V1,
    TERMINAL_ITEMS_RECORD_V2,
    TERMINAL_SHARED_DEPENDENCIES_V2,
)
from cruxible_core.procedures.terminal_payloads import (
    ADMISSION_BOUND_PAYLOAD_V10_TAG,
    ADMISSION_COORD_COMMITMENTS_V1_TAG,
    ADMISSION_LINE_COMMITMENTS_V1_TAG,
    ADMISSION_STATIC_COMMITMENTS_V1_TAG,
    ASSOCIATION_MEMBERS_BODY_V1,
    ASSOCIATION_MEMBERS_BODY_V2,
    DERIVED_SOURCE_REQUEST_BODY_V1,
    DERIVED_SOURCE_REQUEST_BODY_V2,
    TERMINAL_CAPTURE_TABLE_V1,
    TERMINAL_CAPTURE_TABLE_V2,
    TERMINAL_CHILDREN_V1,
    TERMINAL_CHILDREN_V2,
    TERMINAL_CHILDREN_V3,
    TERMINAL_EVIDENCE_V1,
    TERMINAL_EVIDENCE_V2,
    TERMINAL_EVIDENCE_V3,
    TERMINAL_PREPARED_ITEMS_V1,
    TERMINAL_PREPARED_ITEMS_V2,
    TERMINAL_PREPARED_ITEMS_V3,
    TERMINAL_RECEIPT_CHILDREN_V1,
    TERMINAL_RECEIPT_CHILDREN_V2,
    TERMINAL_RECEIPT_CHILDREN_V3,
    TERMINAL_REQUEST_ITEMS_V1,
    TERMINAL_REQUEST_ITEMS_V2,
    TERMINAL_REQUEST_ITEMS_V3,
    TERMINAL_REQUEST_ITEMS_V4,
    join_admission_bound_read,
)
from cruxible_core.providers.cas_code import accepted_provider_paths_for_cas_digests
from cruxible_core.runtime.instance import PlaybillInstance
from cruxible_core.service.evidence.capture_reads import _full_capture_digest
from cruxible_core.storage.capture_envelope_index import ENVELOPE_HEAD
from cruxible_core.storage.capture_metadata import capture_envelope
from cruxible_core.storage.cas import BodyAccessContext
from cruxible_core.storage.material_reservations import (
    PENDING_RESERVATION_DOMAIN,
    RUN_RESERVATION_DOMAIN,
    ProcedureMaterialReservationStore,
)
from cruxible_core.storage.read_positions import body_present

_ACCESS = BodyAccessContext(principal_id="capture-erasure", can_read_body=True)
_BUILT_IN_CONTRACTS = {
    capture_contract_digest(contract).tagged: contract
    for contract in (
        DIRECT_SELF_ASSERTED_CAPTURE_CONTRACT,
        *COORDINATOR_SELF_SOURCE_CAPTURE_CONTRACTS,
    )
}


def _refuse(
    code: CaptureEraseRefusalCode,
    message: str,
    *,
    repair_line: str,
    digest: str,
    repair: ServedRepair | None = None,
) -> CaptureEraseRefusedError:
    """One erase refusal; the repair defaults to reading the Capture's card."""

    return CaptureEraseRefusedError(
        code,
        message,
        capture_digest=digest,
        repair=repair or RepairOperation(operation="cruxible.get", arguments={"ref": digest}),
        repair_line=repair_line,
    )


_PROHIBITED_REPAIR = (
    "A contract's erasure policy is fixed for its identity, so this body stays. For sources "
    "that may capture secrets, propose a contract under a new name whose input sets "
    "erasable: true (`cruxible write`), and capture under it"
)


def accepted_capture_contract(
    instance: PlaybillInstance,
    projection: Any,
    *,
    git_oid: str,
    envelope: CaptureEnvelopeAny,
) -> CaptureContract | None:
    """The exact contract version a Capture names, as accepted state holds it."""

    digest = envelope.capture_contract_digest
    contract: CaptureContract | None = _BUILT_IN_CONTRACTS.get(digest)
    if contract is not None:
        return contract
    path = projection.citations.capture_contract_path(digest)
    if path is not None:
        raw = instance.blob_at(git_oid, path)
        if raw is not None:
            parsed = parse_capture_contract(raw, path=path)
            if capture_contract_digest(parsed).tagged == digest:
                return parsed
    source = getattr(envelope.source, "source_identity", None)
    if (
        isinstance(source, str)
        and isinstance(envelope.source, ExternalSourceReference)
        and envelope.source.coordinate_type != SNAPSHOT_SOURCE_COORDINATE_TYPE
    ):
        try:
            builtin = foreign_source_capture_contract(source)
        except (CruxibleError, ValueError):
            return None
        if capture_contract_digest(builtin).tagged == digest:
            return builtin
    return None


def _erasure_rule(contract: CaptureContract) -> str | None:
    """The registered erasure rule the contract pins, when it authorizes erasure."""

    policy = capture_retention_policy(contract)
    if policy.erasure != "authorized_by_rule" or policy.erasure_rule_digest is None:
        return None
    pinned = any(
        pin.role == "erasure-rule"
        and pin.artifact_digest == policy.erasure_rule_digest
        and CAPTURE_COMPONENTS.resolves(pin)
        for pin in capture_components(contract).pins
    )
    return policy.erasure_rule_digest if pinned else None


def service_erase_capture(
    instance: PlaybillInstance,
    *,
    request: CaptureEraseRequest,
    actor_id: str,
    previewing: bool,
    observe: Callable[[StateCoordinate], None],
) -> CaptureEraseResult:
    """Erase (or, previewing, check erasing) one Capture's retained body.

    ``observe`` receives the Capture's erasure state read where the erase
    writes: a preview reports it as its coordinate, and a commit carrying ``at``
    refuses there if it moved. Every check runs under the accepted head held
    still, so what authorized the erase is what the head says while it lands.
    """

    store = CaptureErasureStore(instance)
    with instance.holding_accepted_head() as main:
        head = instance.accepted_coordinate()
        if head.git_oid != main:
            raise _refuse(
                "cruxible.capture.erasure_head_moved",
                "accepted state moved past this instance's verified head",
                repair_line="Run the erase again; it is judged at the new head",
                digest=request.capture_digest,
                repair=RepairOperation(
                    operation="cruxible.capture.erase",
                    arguments={"capture_digest": request.capture_digest},
                ),
            )
        # Serialize final erasure checks + record + body deletion with run Capture
        # publication via the existing process-shared reachability lock. Previews
        # write nothing and never initialize or touch reservation files on disk.
        # Lock order: holding_accepted_head() -> material_reservations.locked()
        # -> capture_erasures._LOCK -> journal_index._LOCK / CAS / landings.
        publication_lock = (
            nullcontext()
            if previewing
            else ProcedureMaterialReservationStore(instance.body_store().reservation_root).locked()
        )
        with publication_lock:
            digest = _full_capture_digest(instance, head, request.capture_digest)
            envelope, contract, bodies, citing, left = _checked(
                instance, head, digest, git_oid=main
            )
            bodies_state = {
                body: bool(body_present(instance.body_store(), body)) for body in bodies
            }
            existing = store.for_capture(digest)
            coordinate = StateCoordinate.of(
                f"capture_erasure:{digest}",
                {"bodies": bodies_state, "recorded": existing is not None},
            )
            observe(coordinate)
            already = existing is not None and not any(bodies_state.values())
            if not any(bodies_state.values()) and existing is None:
                raise _refuse(
                    "cruxible.capture.erasure_nothing_retained",
                    f"Capture {digest} holds no body to erase: the store no longer has it",
                    repair_line=(
                        "Nothing is retained, so nothing can be erased; get the Capture to see "
                        "its status"
                    ),
                    digest=digest,
                )
            rule = _erasure_rule(contract)
            assert rule is not None  # _checked refused otherwise
            # Bytes present are erased under a new record, whether they were stored
            # again after an erasure or an interrupted erase left them.
            draft = CaptureErasureRecord(
                capture_digest=digest,
                capture_contract=contract.identity.qualified,
                capture_contract_digest=envelope.capture_contract_digest,
                erasure_rule_digest=rule,
                body_digests=bodies,
                erased_by=actor_id,
                erased_at=instance.recording_clock(),
                because=request.because,
            )
            status: Literal["erased", "would_erase", "already_erased"] = (
                "already_erased" if already else "would_erase" if previewing else "erased"
            )
            record = existing if already and existing is not None else draft
            if not previewing and not already:
                # The record lands first: an interrupted erase leaves it and the
                # bytes, and erasing again appends another record.
                record = store.record(
                    draft, actor_id=actor_id, coordinate=AcceptedCoordinate.from_internal(head)
                )
                disk = instance.body_store()
                for body in record.body_digests:
                    disk.erase(body)
    listed = tuple(
        item.removeprefix("Claim:") for item in citing[:CAPTURE_ERASURE_MAX_LISTED_CLAIMS]
    )
    return CaptureEraseResult(
        status=status,
        erasure=record,
        citing_claims=listed,
        citing_claim_count=len(citing),
        left_without_evidence=tuple(
            item.removeprefix("Claim:") for item in left[:CAPTURE_ERASURE_MAX_LISTED_CLAIMS]
        ),
        coordinate=coordinate,
    )


def _snapshot_historically_accepted(
    instance: PlaybillInstance,
    *,
    digest: str,
    envelope: CaptureEnvelopeAny,
    source_id: str,
    coord_digest: str,
    connection: Any = None,
) -> bool:
    """Verify accepted ledger provenance for a snapshot Capture whose citation moved or retired.

    O(revisions of the cited Claim, its ClaimEvidenceAttachments, and Source):
    uses the indexed accepted history for the single Claim named in the Capture
    selector (and any ClaimEvidenceAttachment accepted for that Claim) to prove
    an accepted Claim or attachment cited ``digest`` while
    ``sources/<source_id>.json`` held ``coord_digest``.
    """

    from cruxible_client.contracts.claim_evidence_attachments import parse_claim_evidence
    from cruxible_client.contracts.claims import claim_path, parse_claim
    from cruxible_client.contracts.sources import SnapshotSourceSpec, parse_source, source_path

    if not isinstance(envelope.source, ExternalSourceReference):
        return False
    selector = envelope.source.selector
    claim_id = selector.get("claim_id") if isinstance(selector, Mapping) else None
    if not isinstance(claim_id, str) or not claim_id:
        return False
    try:
        c_path = claim_path(claim_id)
        s_path = source_path(source_id)
    except ValueError:
        return False

    def _source_held_snapshot(gen_oid: str) -> bool:
        source_raw = instance.blob_at(gen_oid, s_path)
        if source_raw is None:
            return False
        try:
            src = parse_source(source_raw, path=s_path)
        except (CruxibleError, ValueError):
            return False
        return isinstance(src.spec, SnapshotSourceSpec) and src.spec.body_digest == coord_digest

    with instance.accepted_history_reader() as history:
        claim_locations = history.member_history(c_path)
        for location in reversed(claim_locations):
            gen_oid = history.generation(location.sequence).git_oid
            claim_raw = instance.blob_at(gen_oid, c_path)
            if claim_raw is None:
                continue
            try:
                claim = parse_claim(claim_raw, path=c_path)
            except (CruxibleError, ValueError):
                continue
            if digest not in claim.backing.capture_digests:
                continue
            if _source_held_snapshot(gen_oid):
                return True
        claim_qualified = claim_id if claim_id.startswith("Claim:") else f"Claim:{claim_id}"
        if connection is not None:
            att_paths = tuple(
                str(row[0])
                for row in connection.execute(
                    "SELECT path FROM claim_evidence WHERE claim_identity = ? ORDER BY path",
                    (claim_qualified,),
                ).fetchall()
            )
        else:
            with instance.bind_accepted_projection(instance.accepted_coordinate()) as proj:
                att_paths = tuple(
                    str(row[0])
                    for row in proj.typed.connection.execute(
                        "SELECT path FROM claim_evidence WHERE claim_identity = ? ORDER BY path",
                        (claim_qualified,),
                    ).fetchall()
                )
        if att_paths:
            locations_by_path = history.member_locations(att_paths)
            for att_path in att_paths:
                for location in reversed(locations_by_path.get(att_path, ())):
                    gen_oid = history.generation(location.sequence).git_oid
                    att_raw = instance.blob_at(gen_oid, att_path)
                    if att_raw is None:
                        continue
                    try:
                        att = parse_claim_evidence(att_raw, path=att_path)
                    except (CruxibleError, ValueError):
                        continue
                    if att.claim.qualified != claim_qualified:
                        continue
                    if digest not in att.backing.capture_digests:
                        continue
                    if _source_held_snapshot(gen_oid):
                        return True
    return False


# Each of these CAS bodies is read independently of the erased material at
# replay. Both input-manifest versions start with an input_* digest vector.
_REPLAY_RECORDS: tuple[tuple[bytes, type[BaseModel], str], ...] = (
    (b'{"input_', InputReceiptSetManifest, "input receipt-set manifest"),
    (b'{"implementation_digest":"', DeriveReducer, "derive reducer"),
    (b'{"entries":', SourceReadManifestEntries, "source-read manifest entries"),
    (b'{"first_sequence":', ExhaustReceiptSetManifestV1, "exhaust receipt-set manifest"),
)
_COMPRESSED_BODY_MAGIC = b"cruxible-z1\n"
_MAX_COMPRESSED_RECORD_EXPANSION = 128 * 1024 * 1024
# Closed set of canonical internal CAS sub-bodies stored outside the top-level
# journal payload wrapper (plain canonical JSON or cruxible-z1 compressed).
_INTERNAL_RECORD_TAGS: frozenset[str] = frozenset(
    {
        ADMISSION_STATIC_COMMITMENTS_V1_TAG,
        ADMISSION_LINE_COMMITMENTS_V1_TAG,
        ADMISSION_COORD_COMMITMENTS_V1_TAG,
        DERIVED_SOURCE_REQUEST_BODY_V1,
        DERIVED_SOURCE_REQUEST_BODY_V2,
        TERMINAL_CHILDREN_V1,
        TERMINAL_CHILDREN_V2,
        TERMINAL_CHILDREN_V3,
        TERMINAL_REQUEST_ITEMS_V1,
        TERMINAL_REQUEST_ITEMS_V2,
        TERMINAL_REQUEST_ITEMS_V3,
        TERMINAL_REQUEST_ITEMS_V4,
        TERMINAL_PREPARED_ITEMS_V1,
        TERMINAL_PREPARED_ITEMS_V2,
        TERMINAL_PREPARED_ITEMS_V3,
        TERMINAL_RECEIPT_CHILDREN_V1,
        TERMINAL_RECEIPT_CHILDREN_V2,
        TERMINAL_RECEIPT_CHILDREN_V3,
        TERMINAL_EVIDENCE_V1,
        TERMINAL_EVIDENCE_V2,
        TERMINAL_EVIDENCE_V3,
        TERMINAL_CAPTURE_TABLE_V1,
        TERMINAL_CAPTURE_TABLE_V2,
        ASSOCIATION_MEMBERS_BODY_V1,
        ASSOCIATION_MEMBERS_BODY_V2,
        "playbill-terminal-shared-dependencies-v1",
        TERMINAL_SHARED_DEPENDENCIES_V2,
        ITEM_DEPENDENCIES_BODY_V3,
        ITEM_DEPENDENCIES_BODY_V4,
        TERMINAL_ITEM_CHUNK_V1,
        TERMINAL_ITEM_CHUNK_V2,
        TERMINAL_ITEMS_RECORD_V1,
        TERMINAL_ITEMS_RECORD_V2,
        "playbill-state-tap-material-v2",
        "playbill-state-tap-material-v3",
        CONSUMED_CAPTURES_BODY_V1,
        ACQUIRED_MEMBERS_BODY_V1,
        ACQUIRED_MEMBER_CHUNKS_BODY_V1,
        POSTING_ITEMS_BODY,
        OBSERVED_CONTENTS_BODY,
        OBSERVED_ROWS_BODY,
        ROW_MAP_BODY,
        ROW_MAPS_BODY,
        PENDING_RESERVATION_DOMAIN,
        RUN_RESERVATION_DOMAIN,
        "playbill-run-material-reservation-group-v1",
        "playbill-claim-attestation-v1",
    }
)
_RECORD_HEAD_LENGTH = max(
    len(ENVELOPE_HEAD),
    len(_COMPRESSED_BODY_MAGIC),
    *(len(prefix) for prefix, _, _ in _REPLAY_RECORDS),
)


def _tagged_internal_record(raw: bytes) -> str | None:
    """Recognize canonical plain or ``cruxible-z1``-compressed internal CAS records."""

    content = raw
    if raw.startswith(_COMPRESSED_BODY_MAGIC):
        stream = zlib.decompressobj()
        try:
            content = stream.decompress(
                raw[len(_COMPRESSED_BODY_MAGIC) :], _MAX_COMPRESSED_RECORD_EXPANSION + 1
            )
        except zlib.error:
            return None
        if len(content) > _MAX_COMPRESSED_RECORD_EXPANSION or not stream.eof or stream.unused_data:
            return None
    if not content.startswith(b"{"):
        return None
    # Canonical JSON has no spaces around ":", so any matching internal tag
    # contains one of these exact prefixes; ordinary JSON exits without parsing.
    if b'"tag":"playbill-' not in content and b'"tag":"cruxible-' not in content:
        return None
    try:
        parsed = json.loads(content)
    except (RecursionError, ValueError):
        return None
    if not isinstance(parsed, dict):
        return None
    tag = parsed.get("tag")
    if not isinstance(tag, str) or tag not in _INTERNAL_RECORD_TAGS:
        return None
    try:
        if canonical_bytes(parsed) != content:
            return None
    except (CanonicalEncodingError, RecursionError, ValueError):
        return None
    return "journal replay body"


def _protected_record(instance: PlaybillInstance, body: str) -> str | None:
    """Recognize immutable records by their canonical bytes, including uncited ones.

    Classify only the one candidate object. Journal payloads and split replay
    sub-bodies carry canonical domain tags, so no journal scan or per-stream
    index is needed.
    """

    disk = instance.body_store()
    head = disk.peek(body, _RECORD_HEAD_LENGTH)
    if head.startswith(_COMPRESSED_BODY_MAGIC):
        return _tagged_internal_record(disk.read_readonly(body, access=_ACCESS))
    if not head.startswith(b"{"):
        return None
    if head.startswith(ENVELOPE_HEAD):
        try:
            capture_envelope(disk, body, access=_ACCESS)
        except CaptureFormatError:
            pass
        else:
            return "Capture envelope"
    raw: bytes | None = None
    if head.startswith(b'{"payload":'):
        raw = disk.read_readonly(body, access=_ACCESS)
        try:
            parse_journal_payload(raw)
        except JournalIntegrityError:
            pass
        else:
            return "journal payload"
    for prefix, model, label in _REPLAY_RECORDS:
        if head.startswith(prefix):
            # A prefix is only a hint. Ordinary JSON and tagged split chunks
            # (for example terminal item chunks starting with {"entries":) can
            # share the same leading key.
            if raw is None:
                raw = disk.read_readonly(body, access=_ACCESS)
            try:
                record = model.model_validate_json(raw, strict=True)
            except ValidationError:
                continue
            if canonical_bytes(record.model_dump(mode="json")) == raw:
                return label
    if raw is None:
        raw = disk.read_readonly(body, access=_ACCESS)
    return _tagged_internal_record(raw)


def _capture_body_already_erased(
    erasure_store: CaptureErasureStore,
    capture_digest: str,
    body_digest: str,
    *,
    has_erasures: bool,
    cache: dict[str, CaptureErasureRecord | None],
) -> bool:
    """Whether ``capture_digest`` already recorded an erasure covering ``body_digest``."""

    if not has_erasures:
        return False
    if capture_digest not in cache:
        cache[capture_digest] = erasure_store.for_capture(capture_digest)
    record = cache[capture_digest]
    return record is not None and body_digest in record.body_digests


def _check_landed_run_captures(
    instance: PlaybillInstance,
    *,
    digest: str,
    from_run: bool,
    target_rule: str,
    bodies: tuple[str, ...],
    contract_erasure_rule: Callable[[str], str | None],
    erasure_store: CaptureErasureStore,
    has_erasures: bool,
    erasure_cache: dict[str, CaptureErasureRecord | None],
) -> None:
    """Refuse when any landed run Capture (cited or uncited) retains a body under a different rule.

    Triggered only by explicit admin Capture erasure. Because no maintained
    index maps body digests to uncited run Captures, this walks indexed
    ``produced_capture``, ``terminal_egress``, and ``admission_bound`` records
    in ``exhaust/procedure-runs`` (O(landed run Captures + terminal egress +
    run admissions)), joining split v11/v12 admission payloads and skipping
    envelope reads whenever a landed Capture's contract shares ``target_rule``.
    Fails closed if journal completeness, split admission bodies, or a
    differing-rule Capture's envelope cannot be verified.
    """

    from cruxible_core.service.discovery.runs import procedure_run_stream

    exhaust_root = instance._validated_paths(instance.root, instance.descriptor.storage)["exhaust"]
    journal_root = exhaust_root / "procedure-runs"
    if journal_root.is_symlink():
        raise _refuse(
            "cruxible.capture.erasure_unavailable",
            "procedure-run journal root is not a regular directory",
            repair_line="Repair the procedure-run journal and retry erasure",
            digest=digest,
        )
    if not journal_root.exists():
        if not from_run:
            return
        raise _refuse(
            "cruxible.capture.erasure_unavailable",
            f"Capture {digest} was recorded by a run, and the procedure-run journal is missing",
            repair_line="Restore the procedure-run journal and retry erasure",
            digest=digest,
        )
    if not journal_root.is_dir():
        raise _refuse(
            "cruxible.capture.erasure_unavailable",
            "procedure-run journal root is not a directory",
            repair_line="Repair the procedure-run journal and retry erasure",
            digest=digest,
        )
    journal = LocalJournalBackend(journal_root)
    stream = procedure_run_stream(instance)
    try:
        landed_payloads = journal.index.indexed_landed_capture_payloads(
            stream, has_records=from_run
        )
    except (CruxibleError, OSError, ValueError, sqlite3.DatabaseError) as exc:
        raise _refuse(
            "cruxible.capture.erasure_unavailable",
            f"cannot verify landed run Captures for shared-body erasure check: {exc}",
            repair_line="Repair the procedure-run journal index and retry erasure",
            digest=digest,
        ) from None

    disk = instance.body_store()
    seen_captures: set[str] = {digest}
    body_set = frozenset(bodies)
    for event_kind, payload_digest in landed_payloads:
        payload = read_payload(disk, payload_digest, access=_ACCESS)
        if isinstance(payload, UnavailablePayload) or not isinstance(payload, dict):
            raise _refuse(
                "cruxible.capture.erasure_unavailable",
                f"cannot read landed {event_kind} payload {payload_digest} for shared-body check",
                repair_line="Restore the missing journal payload and retry erasure",
                digest=digest,
            )
        pairs: list[tuple[str, str]]
        if event_kind == "produced_capture":
            other_cap = payload.get("capture_digest")
            other_contract = payload.get("capture_contract_digest")
            if (
                payload.get("tag") != "playbill-procedure-produced-capture-v1"
                or not isinstance(other_cap, str)
                or not isinstance(other_contract, str)
            ):
                raise _refuse(
                    "cruxible.capture.erasure_unavailable",
                    f"malformed produced_capture payload {payload_digest} prevents "
                    "shared-body erasure verification",
                    repair_line="Repair the procedure-run journal and retry erasure",
                    digest=digest,
                )
            pairs = [(other_cap, other_contract)]
        elif event_kind == "terminal_egress":
            if payload.get("kind") != "emit_capture" or payload.get("verdict") != "delivered":
                continue
            receipt = payload.get("receipt")
            if not isinstance(receipt, dict):
                raise _refuse(
                    "cruxible.capture.erasure_unavailable",
                    f"malformed emit_capture payload {payload_digest} prevents "
                    "shared-body erasure verification",
                    repair_line="Repair the procedure-run journal and retry erasure",
                    digest=digest,
                )
            other_contract = receipt.get("bound_artifact_digest")
            children = receipt.get("children")
            if not isinstance(other_contract, str) or not isinstance(children, list):
                raise _refuse(
                    "cruxible.capture.erasure_unavailable",
                    f"malformed emit_capture receipt {payload_digest} prevents "
                    "shared-body erasure verification",
                    repair_line="Repair the procedure-run journal and retry erasure",
                    digest=digest,
                )
            pairs = []
            for child in children:
                egress_digest = child.get("egress_digest") if isinstance(child, dict) else None
                if not isinstance(egress_digest, str):
                    raise _refuse(
                        "cruxible.capture.erasure_unavailable",
                        f"malformed emit_capture child in {payload_digest} prevents "
                        "shared-body erasure verification",
                        repair_line="Repair the procedure-run journal and retry erasure",
                        digest=digest,
                    )
                pairs.append((egress_digest, other_contract))
        elif event_kind == "admission_bound":
            try:
                joined = join_admission_bound_read(payload, disk, access=_ACCESS)
            except (CruxibleError, ValueError) as exc:
                raise _refuse(
                    "cruxible.capture.erasure_unavailable",
                    f"malformed admission_bound payload {payload_digest} prevents "
                    f"shared-body erasure verification: {exc}",
                    repair_line="Repair the procedure-run journal and retry erasure",
                    digest=digest,
                ) from None
            if isinstance(joined, UnavailablePayload) or not isinstance(joined, dict):
                raise _refuse(
                    "cruxible.capture.erasure_unavailable",
                    f"cannot read split admission_bound payload {payload_digest} for "
                    "shared-body check",
                    repair_line="Restore the missing journal payload and retry erasure",
                    digest=digest,
                )
            admission_obj = joined.get("admission")
            if joined.get("tag") != ADMISSION_BOUND_PAYLOAD_V10_TAG or not isinstance(
                admission_obj, dict
            ):
                raise _refuse(
                    "cruxible.capture.erasure_unavailable",
                    f"malformed admission_bound payload {payload_digest} prevents "
                    "shared-body erasure verification",
                    repair_line="Repair the procedure-run journal and retry erasure",
                    digest=digest,
                )
            landed_inputs = admission_obj.get("landed_capture_inputs", [])
            if not isinstance(landed_inputs, list):
                raise _refuse(
                    "cruxible.capture.erasure_unavailable",
                    f"malformed landed_capture_inputs in {payload_digest} prevents "
                    "shared-body erasure verification",
                    repair_line="Repair the procedure-run journal and retry erasure",
                    digest=digest,
                )
            pairs = []
            for item in landed_inputs:
                other_cap = item.get("capture_digest") if isinstance(item, dict) else None
                other_contract = (
                    item.get("capture_contract_digest") if isinstance(item, dict) else None
                )
                if not isinstance(other_cap, str) or not isinstance(other_contract, str):
                    raise _refuse(
                        "cruxible.capture.erasure_unavailable",
                        f"malformed landed_capture_inputs entry in {payload_digest} prevents "
                        "shared-body erasure verification",
                        repair_line="Repair the procedure-run journal and retry erasure",
                        digest=digest,
                    )
                pairs.append((other_cap, other_contract))
        else:  # pragma: no cover - query restricts to landed capture event kinds
            continue

        for other_cap_digest, other_contract_digest in pairs:
            if other_cap_digest in seen_captures:
                continue
            seen_captures.add(other_cap_digest)
            if contract_erasure_rule(other_contract_digest) == target_rule:
                continue
            if all(
                _capture_body_already_erased(
                    erasure_store,
                    other_cap_digest,
                    body_digest,
                    has_erasures=has_erasures,
                    cache=erasure_cache,
                )
                for body_digest in bodies
            ):
                continue
            try:
                other_env = capture_envelope(disk, other_cap_digest, access=_ACCESS)
            except (CruxibleError, ValueError) as exc:
                raise _refuse(
                    "cruxible.capture.erasure_unavailable",
                    f"cannot inspect landed Capture {other_cap_digest} for shared-body check: "
                    f"{exc}",
                    repair_line="Restore the missing landed Capture envelope and retry erasure",
                    digest=digest,
                ) from None
            other_bodies = set(retained_body_digests(other_env))
            for body_digest in bodies:
                if body_digest not in body_set or body_digest not in other_bodies:
                    continue
                if _capture_body_already_erased(
                    erasure_store,
                    other_cap_digest,
                    body_digest,
                    has_erasures=has_erasures,
                    cache=erasure_cache,
                ):
                    continue
                raise _refuse(
                    "cruxible.capture.erasure_prohibited",
                    f"body {body_digest} is also retained by a landed Capture under "
                    "a contract that prohibits erasure",
                    repair_line=_PROHIBITED_REPAIR,
                    digest=digest,
                )


def _checked(
    instance: PlaybillInstance,
    head: AcceptedProjectionCoordinate,
    digest: str,
    *,
    git_oid: str,
) -> tuple[CaptureEnvelopeAny, CaptureContract, tuple[str, ...], list[str], list[str]]:
    """The Capture's envelope, authorizing contract, bodies and citing Claims, or a refusal."""

    try:
        envelope = capture_envelope(instance.body_store(), digest, access=_ACCESS)
    except (CruxibleError, ValueError) as exc:
        raise _refuse(
            "cruxible.capture.erasure_unavailable",
            f"Capture {digest} has no retained envelope to erase under: {exc}",
            repair_line="Pass the digest of a Capture this instance holds",
            digest=digest,
        ) from None
    with instance.bind_accepted_projection(head) as projection:
        connection = projection.typed.connection
        contract = accepted_capture_contract(
            instance, projection, git_oid=git_oid, envelope=envelope
        )
        if contract is None:
            raise _refuse(
                "cruxible.capture.erasure_contract_unavailable",
                f"Capture {digest} names CaptureContract version "
                f"{envelope.capture_contract_digest}, which accepted state does not hold",
                repair_line="Erasure is authorized by the Capture's accepted contract; "
                "accept that contract version first",
                digest=digest,
            )
        if _erasure_rule(contract) is None:
            raise _refuse(
                "cruxible.capture.erasure_prohibited",
                f"{public_name(contract.identity.qualified)} does not authorize erasing its "
                "Captures",
                repair_line=_PROHIBITED_REPAIR,
                digest=digest,
                repair=HandEditRepair(
                    hand_edit=HandEditInstruction(
                        target=public_name(contract.identity.qualified),
                        required_change=_PROHIBITED_REPAIR,
                    )
                ),
            )
        if envelope.commitment.materialization == "ledger" or isinstance(
            envelope.source, LedgerSourceReference
        ):
            raise _refuse(
                "cruxible.capture.erasure_ledger_material",
                f"Capture {digest} reads its bytes from the ledger, which keeps them in "
                "accepted history and every mirror",
                repair_line="Erasure removes retained bodies only; bytes in the ledger stay",
                digest=digest,
            )
        bodies = retained_body_digests(envelope)
        if not bodies:
            raise _refuse(
                "cruxible.capture.erasure_nothing_retained",
                f"Capture {digest} retains no body: it commits to bytes it never stored",
                repair_line="Nothing is retained, so nothing can be erased",
                digest=digest,
            )
        try:
            validate_capture_source(envelope, contract)
        except CaptureFormatError as exc:
            raise _refuse(
                "cruxible.capture.erasure_unavailable",
                f"Capture {digest} does not match its accepted contract: {exc}",
                repair_line="Pass the digest of an accepted Capture under this contract",
                digest=digest,
            ) from None
        accepted_cap = connection.execute(
            "SELECT c.contract_digest, c.evidence_commitment_digest, sr.kind, "
            "sr.source_identity, sr.coordinate_type, sr.selector_type "
            "FROM captures c JOIN source_references sr ON sr.source_ref_key = c.source_ref_key "
            "WHERE c.capture_digest=?",
            (digest,),
        ).fetchone()
        source = envelope.source
        proven_accepted = accepted_cap is not None and tuple(accepted_cap) == (
            envelope.capture_contract_digest,
            envelope.commitment.digest,
            source.kind,
            getattr(source, "source_identity", None),
            getattr(source, "coordinate_type", None),
            getattr(source, "selector_type", None),
        )
        if (
            isinstance(envelope.source, ExternalSourceReference)
            and envelope.source.coordinate_type == SNAPSHOT_SOURCE_COORDINATE_TYPE
        ):
            coord_digest = (
                envelope.source.coordinate.get("source_content_digest")
                if isinstance(envelope.source.coordinate, Mapping)
                else None
            )
            if (
                not isinstance(coord_digest, str)
                or getattr(contract, "shape", None) != "snapshot_source"
                or contract.identity.name
                != snapshot_source_contract_id(envelope.source.source_identity)
            ):
                raise _refuse(
                    "cruxible.capture.erasure_unavailable",
                    f"Capture {digest} snapshot provenance does not match accepted state",
                    repair_line="Pass the digest of an accepted snapshot Capture",
                    digest=digest,
                )
            if accepted_cap is None:
                proven_accepted = _snapshot_historically_accepted(
                    instance,
                    digest=digest,
                    envelope=envelope,
                    source_id=envelope.source.source_identity,
                    coord_digest=coord_digest,
                    connection=connection,
                )
        elif accepted_cap is None:
            # An accepted run can also have landed a Capture never cited by a
            # Claim. Only the daemon journal can attest that exact production.
            run_id = envelope.run_coordinate.run_id
            try:
                records = instance.capture_verification_context().indexed_capture_production(
                    digest, run_id=run_id
                )
            except (CruxibleError, OSError, ValueError, sqlite3.DatabaseError):
                records = ()
            proven_accepted = any(
                record.run_id == run_id
                and record.capture_digest == digest
                and record.capture_contract_digest == envelope.capture_contract_digest
                and record.receipt_digest in (None, capture_receipt_digest(envelope))
                for record in records
            )
        if not proven_accepted:
            raise _refuse(
                "cruxible.capture.erasure_unavailable",
                f"Capture {digest} is not an accepted Capture of this instance",
                repair_line="Erase only Captures accepted in ledger state or recorded by a run",
                digest=digest,
            )
        target_rule = _erasure_rule(contract)
        assert target_rule is not None
        head_public = AcceptedCoordinate.from_internal(head)
        contract_rules: dict[str, str | None] = {envelope.capture_contract_digest: target_rule}

        def _contract_erasure_rule(other_contract_digest: str) -> str | None:
            if other_contract_digest in contract_rules:
                return contract_rules[other_contract_digest]
            other_contract: CaptureContract | None = _BUILT_IN_CONTRACTS.get(other_contract_digest)
            if other_contract is None:
                other_path = projection.citations.capture_contract_path(other_contract_digest)
                if other_path is not None:
                    other_raw = instance.blob_at(git_oid, other_path)
                    if other_raw is not None:
                        parsed = parse_capture_contract(other_raw, path=other_path)
                        if capture_contract_digest(parsed).tagged == other_contract_digest:
                            other_contract = parsed
            if other_contract is None:
                historical = instance.accepted_capture_contract_version(
                    head_public, other_contract_digest
                )
                if historical is not None:
                    other_contract = historical.contract
            rule = None if other_contract is None else _erasure_rule(other_contract)
            contract_rules[other_contract_digest] = rule
            return rule

        erasure_store = CaptureErasureStore(instance)
        has_erasures = erasure_journal_present(instance)
        erasure_cache: dict[str, CaptureErasureRecord | None] = {}
        provider_paths = accepted_provider_paths_for_cas_digests(instance, head, bodies)
        for body_digest in bodies:
            protected = (
                "Provider code artifact"
                if body_digest in provider_paths
                else _protected_record(instance, body_digest)
            )
            if protected is not None:
                raise _refuse(
                    "cruxible.capture.erasure_prohibited",
                    f"body {body_digest} is a retained {protected}",
                    repair_line="Erasure cannot delete records or governed code",
                    digest=digest,
                )
            doc_row = connection.execute(
                "SELECT identity FROM documents WHERE body_digest=? LIMIT 1",
                (body_digest,),
            ).fetchone()
            if doc_row is not None:
                raise _refuse(
                    "cruxible.capture.erasure_prohibited",
                    f"body {body_digest} is retained by governed Document {doc_row[0]}, "
                    "whose bytes cannot be erased",
                    repair_line="Erasure cannot delete bodies held by governed Documents",
                    digest=digest,
                )
            other_caps = connection.execute(
                "SELECT capture_digest, contract_digest FROM captures "
                "WHERE evidence_commitment_digest=? AND capture_digest != ? "
                "UNION "
                "SELECT capture_digest, contract_digest FROM captures "
                "WHERE observed_content_digest=? AND capture_digest != ? "
                "UNION "
                "SELECT c.capture_digest, c.contract_digest "
                "FROM source_references sr "
                "JOIN captures c ON c.source_ref_key = sr.source_ref_key "
                "WHERE sr.cas_content_digest=? AND c.capture_digest != ? "
                "UNION "
                "SELECT c.capture_digest, c.contract_digest "
                "FROM source_references sr "
                "JOIN captures c ON c.source_ref_key = sr.source_ref_key "
                "WHERE sr.external_source_content_digest=? AND c.capture_digest != ?",
                (
                    body_digest,
                    digest,
                    body_digest,
                    digest,
                    body_digest,
                    digest,
                    body_digest,
                    digest,
                ),
            ).fetchall()
            for other_cap_digest, other_contract_digest in other_caps:
                if _capture_body_already_erased(
                    erasure_store,
                    str(other_cap_digest),
                    body_digest,
                    has_erasures=has_erasures,
                    cache=erasure_cache,
                ):
                    continue
                if _contract_erasure_rule(str(other_contract_digest)) != target_rule:
                    raise _refuse(
                        "cruxible.capture.erasure_prohibited",
                        f"body {body_digest} is also retained by an accepted Capture under "
                        "a contract that prohibits erasure",
                        repair_line=_PROHIBITED_REPAIR,
                        digest=digest,
                    )
        _check_landed_run_captures(
            instance,
            digest=digest,
            from_run=envelope.run_coordinate.run_id.startswith("RUN-"),
            target_rule=target_rule,
            bodies=bodies,
            contract_erasure_rule=_contract_erasure_rule,
            erasure_store=erasure_store,
            has_erasures=has_erasures,
            erasure_cache=erasure_cache,
        )
        citing = citing_live_claims(connection, digest)
        left = claims_left_without_evidence(instance, connection, citing, erasing=frozenset(bodies))
    return envelope, contract, bodies, citing, left


__all__ = [
    "accepted_capture_contract",
    "service_erase_capture",
]
