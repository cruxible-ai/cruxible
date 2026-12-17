"""Each logical source runs have landed Captures from: ``orient(section="sources")``.

The answer comes from the landing records, the same ``produced_capture``
records the activity feed lists as ``capture_landed``, whether or not any Claim
cites what landed. Each landing is projected once into the Procedure-run
journal's index (its contract, its logical source read from its Capture's
envelope, its instant), the projection the Capture-landing Triggers already
keep, and triggers there keep per-(source, contract) landing tallies. A page
walks those tallies by source name and seeks each source's latest landing, so
it costs its sources and their contracts, never their landings.

Landings are operational state, not accepted state: like the activity feed,
the section is read live at the current head whatever coordinate the read
names, and says so with ``live``; it also reads the body store live, never at
the enclosing read's landing-log position, since what the landing projection
records is kept. Contract names and versions resolve at the
head. The landing records are best-effort exhaust: a landing whose payload or
Capture envelope is lost when it is projected cannot be attributed to a
source and is counted in ``sources_unattributed``; a latest landing whose
payload or envelope is lost since is listed ``unavailable``, by its run.
A Capture that names no logical source (a Procedure's emitted output) is in
no row.

C14 body access: internal landing-index projection
(``JournalIndex._project_landings`` -> ``capture_selectors.landing_logical_source``)
indexes each fresh landing's ``logical_source`` once under daemon service access
so the source-name index stays maintained. When serving a caller's page,
``source_page`` authorizes each latest Capture once in a batch through
``CaptureAccessResolver`` before opening its envelope for ``latest``. When a
Capture is withheld from the caller (restricted kind, derived from a restricted
kind, or unresolved kind without ``cruxible_body_read_restricted``),
``source_page`` does not read its envelope to populate ``latest``: ``observed_at``,
``size``, ``status_detail``, and ``erased`` are omitted, ``status`` comes from
landing presence alone (matching ``capture_card`` for uncited restricted
Captures), and Capture body bytes are never read or returned.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from cruxible_client.contracts.errors import CasError
from cruxible_client.contracts.operational_reads import (
    GetCaptureErasure,
    OrientSource,
    OrientSourceContract,
    OrientSourceLanding,
    SourceCaptureLanding,
    SourceCaptureLandings,
    capture_handle,
)
from cruxible_client.contracts.temporal import parse_datetime
from cruxible_core.exhaust.journal_index import SourceLandings
from cruxible_core.exhaust.payloads import UnavailablePayload
from cruxible_core.runtime.instance import PlaybillInstance
from cruxible_core.service.discovery.contract_names import CaptureContractNames
from cruxible_core.service.discovery.operational import capture_availability
from cruxible_core.service.discovery.runs import (
    procedure_run_journal,
    procedure_run_stream,
    run_identity,
    run_payload,
)
from cruxible_core.service.evidence.body_access import (
    NO_RESTRICTED_ACCESS,
    CaptureKindAccess,
    capture_access_resolver,
)
from cruxible_core.service.list_pages import (
    ListCursorMismatch,
    ListCursorStale,
    decode_list_cursor,
    encode_list_cursor,
)
from cruxible_core.storage.capture_metadata import capture_envelope
from cruxible_core.storage.cas import BodyAccessContext
from cruxible_core.storage.read_positions import PositionedBodies, unpositioned_operation

_ACCESS = BodyAccessContext(principal_id="playbill-source-reads", can_read_body=True)


@unpositioned_operation
def source_page(
    instance: PlaybillInstance,
    *,
    limit: int,
    after: str | None,
    access: BodyAccessContext | None = None,
) -> tuple[tuple[OrientSource, ...], str | None, int]:
    """One page of logical sources by name, where the next continues, and unattributed landings.

    Read live, never at the enclosing read's log positions: the projection it
    triggers keeps what it records, and a landing newer than those positions
    would otherwise read as lost here (``JournalIndex._project_landings``).
    """

    journal = procedure_run_journal(instance)
    if journal is None:
        return (), None, 0
    stream = procedure_run_stream(instance)
    page = journal.index.source_landings(
        stream, bodies=instance.body_store(), limit=limit, after=after
    )
    payloads: dict[str, Any] = {
        item.source: run_payload(instance, item.latest.payload_digest) for item in page.sources
    }
    latest_digests: list[str] = []
    for item in page.sources:
        payload = payloads[item.source]
        digest = payload.get("capture_digest") if isinstance(payload, Mapping) else None
        if not isinstance(payload, UnavailablePayload) and isinstance(digest, str):
            latest_digests.append(digest)

    reader = access or NO_RESTRICTED_ACCESS
    head = instance.accepted_coordinate()
    withheld: dict[str, CaptureKindAccess] = {}
    with instance.bind_accepted_projection(head) as projection:
        names = CaptureContractNames(instance, head, connection=projection.typed.connection)
        contracts = {item.source: _contracts(names, item) for item in page.sources}
        if not reader.can_read_restricted and latest_digests:
            withheld, _notice = capture_access_resolver(
                instance, head, projection=projection
            ).withheld(latest_digests, reader)
    from cruxible_core.consumers.next.evidence import evidence_findings_for

    def findings_of(digest: str) -> Sequence[Any]:
        return evidence_findings_for(instance, (digest,))

    rows = tuple(
        OrientSource(
            logical_source=item.source,
            landings=sum(count for _, count in item.counts),
            latest=_latest(
                instance,
                journal,
                stream,
                item,
                findings_of,
                payload=payloads[item.source],
                withheld=withheld,
            ),
            contracts=contracts[item.source],
        )
        for item in page.sources
    )
    return rows, page.stop, page.unattributed


def _contracts(
    names: CaptureContractNames, item: SourceLandings
) -> tuple[OrientSourceContract, ...]:
    rows = []
    for digest, count in item.counts:
        name = names.name(digest, qualified=True)
        rows.append(
            OrientSourceContract(
                contract=name,
                version=None
                if name.startswith("unresolved:")
                else names.version_number(name, digest),
                landings=count,
            )
        )
    return tuple(sorted(rows, key=lambda row: (row.contract, row.version or 0)))


def _latest(
    instance: PlaybillInstance,
    journal: Any,
    stream: Any,
    item: SourceLandings,
    findings: Any,
    *,
    payload: Any,
    withheld: Mapping[str, CaptureKindAccess],
) -> OrientSourceLanding:
    """The latest landing: its record's run and Line, its payload's Capture, that envelope."""

    locator = item.latest
    landed_at = parse_datetime(locator.recorded_at)
    assert landed_at is not None
    run = str(locator.run_id)
    admission = journal.index.run_admission_digest(stream, run)
    identity = None if admission is None else run_identity(instance, admission)
    base: dict[str, Any] = {
        "landed_at": landed_at,
        "run": run,
        "line": None if identity is None else identity[1],
    }
    digest = payload.get("capture_digest") if isinstance(payload, Mapping) else None
    if isinstance(payload, UnavailablePayload) or not isinstance(digest, str):
        return OrientSourceLanding(**base, unavailable=True)
    return _describe_landing(instance, digest, base, findings, withheld)


def _describe_landing(
    instance: PlaybillInstance,
    digest: str,
    base: dict[str, Any],
    findings: Any,
    withheld: Mapping[str, CaptureKindAccess],
) -> OrientSourceLanding:
    """One C14 gate for both latest and historical landing metadata."""
    base.update(capture=capture_handle(digest), ref=f"Capture:{digest}")
    withheld_kind = withheld.get(digest)
    if withheld_kind is not None:
        # C14: never read a restricted Capture's envelope for a reader without
        # cruxible_body_read_restricted; report presence from landing metadata alone.
        present = PositionedBodies(instance.body_store()).verify(digest)
        if withheld_kind.contract_digest is None and not present:
            return OrientSourceLanding(**base, unavailable=True)
        return OrientSourceLanding(**base, status="available" if present else "unavailable")
    try:
        envelope = capture_envelope(instance.body_store(), digest, access=_ACCESS)
    except (CasError, OSError, ValueError):
        return OrientSourceLanding(**base, unavailable=True)
    status, detail, erasure = capture_availability(instance, digest, findings_of=findings)
    return OrientSourceLanding(
        **base,
        observed_at=envelope.observed_at,
        size=envelope.commitment.byte_length,
        status=status,
        status_detail=detail,
        erased=None
        if erasure is None
        else GetCaptureErasure(by=erasure.erased_by, at=erasure.erased_at, because=erasure.because),
    )


@unpositioned_operation
def source_capture_landings(
    instance: PlaybillInstance,
    *,
    source_id: str,
    limit: int,
    cursor: str | None,
    access: BodyAccessContext,
) -> SourceCaptureLandings:
    """Live source admissions. A cursor seeks below an event, independent of newer arrivals."""
    from cruxible_core.consumers.next.evidence import evidence_findings_for

    selection = {"source_id": source_id, "instance_id": instance.descriptor.instance_id}
    name = "source_capture_landings"
    continuation = None
    before = None
    if cursor is not None:
        continuation = decode_list_cursor(cursor, list_name=name, selection=selection)
        try:
            instant, key = continuation.last_key
            if not 0 < int(key) < 2**63:
                raise ValueError
            before = (instant, int(key))
        except ValueError as exc:
            raise ListCursorMismatch("Invalid landing cursor. Restart without a cursor.") from exc
    journal = procedure_run_journal(instance)
    if journal is None:
        return SourceCaptureLandings(source_id=source_id, landings=())
    identity, page = journal.index.source_capture_landings(
        procedure_run_stream(instance),
        bodies=instance.body_store(),
        source_id=source_id,
        limit=limit + 1,
        before=before,
    )
    if continuation is not None and continuation.snapshot != identity:
        raise ListCursorStale("The landing index was rebuilt. Restart without a cursor.")
    rows = page[:limit]
    withheld: dict[str, CaptureKindAccess] = {}
    if rows and not access.can_read_restricted:
        head = instance.accepted_coordinate()
        with instance.bind_accepted_projection(head) as projection:
            withheld, _ = capture_access_resolver(instance, head, projection=projection).withheld(
                [row.capture_digest for row in rows], access
            )

    def findings_of(digest: str) -> Sequence[Any]:
        return evidence_findings_for(instance, (digest,))

    landings = []
    for row in rows:
        landing = _describe_landing(
            instance,
            row.capture_digest,
            {"landed_at": parse_datetime(row.recorded_at), "run": row.run_id},
            findings_of,
            withheld,
        )
        landings.append(
            SourceCaptureLanding(
                **landing.model_dump(),
                record_id=row.record_id,
                logical_source=row.logical_source,
                contract_digest=row.contract_digest,
            )
        )
    next_cursor = None
    if len(page) > limit:
        last = rows[-1]
        next_cursor = encode_list_cursor(
            list_name=name,
            selection=selection,
            coordinate={},
            snapshot=identity,
            last_key=(last.recorded_at, str(last.record_id)),
        )
    return SourceCaptureLandings(
        source_id=source_id, landings=tuple(landings), next_cursor=next_cursor
    )


__all__ = ["source_capture_landings", "source_page"]
