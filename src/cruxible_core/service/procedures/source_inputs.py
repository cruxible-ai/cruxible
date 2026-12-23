"""Typed admission bridge from governed SourceRegistrations to Procedure Capture inputs (F6.4).

Supports all three governed ``SourceRegistration`` classes:
- ``workspace``: materialized via the daemon's ``WorkspaceFileReader`` (or natively
  via ``workspace.file@1`` in pipeline Procedures).
- ``snapshot``: materialized directly from universal CAS (``spec.body_digest``) with
  full digest, length, budget, materialization, freshness, and access verification.
- ``remote``: admitted via ``service_admit_source_capture`` with origin, freshness,
  materialization, budget, and access verification, and resolved O(1) at Procedure/Line
  admission from the indexed ``produced_capture`` journal.

All three classes produce ``observed`` Captures that flow into pure reducers producing
``derived`` Captures, strictly preserving the derived-Claim law.
"""

from __future__ import annotations

import base64
import binascii
from collections import OrderedDict
from collections.abc import Mapping, MutableMapping
from datetime import datetime, timedelta
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import ValidationError

from cruxible_client.contracts.artifacts import ArtifactIdentity
from cruxible_client.contracts.canonical import Sha256Value, typed_digest
from cruxible_client.contracts.capture_reads import CaptureReadRequest
from cruxible_client.contracts.captures import (
    CanonicalDuration,
    CaptureContractAny,
    CaptureEnvelope,
    CaptureEnvelopeAny,
    CaptureRunCoordinate,
    SourceAdmissionCaptureEvidence,
    capture_body_access,
    capture_components,
    capture_contract_digest,
    capture_contract_path,
    capture_digest,
    capture_retention_policy,
    expected_source_admission_capture_receipt_digest,
    parse_capture_contract,
    parse_capture_envelope,
    render_capture_envelope,
    source_admission_capture_receipt_digest,
)
from cruxible_client.contracts.errors import CasError, CruxibleError
from cruxible_client.contracts.procedures.acquisition_rules import (
    AcquisitionRule,
    LineAcquisitionRule,
    resolve_acquisition_rules,
)
from cruxible_client.contracts.procedures.artifacts import AcceptedProcedure
from cruxible_client.contracts.procedures.models import CallNode, ReadNode
from cruxible_client.contracts.procedures.results import ProcedureAdmissionRefusalCode
from cruxible_client.contracts.procedures.windows import TriggerEventReference
from cruxible_client.contracts.projection import AcceptedCoordinate
from cruxible_client.contracts.shapes import Contract
from cruxible_client.contracts.source_references import (
    EvidenceCommitment,
    ExternalSourceReference,
)
from cruxible_client.contracts.sources import (
    WORKSPACE_ROOT_DEFAULT,
    RemoteSourceSpec,
    SnapshotSourceSpec,
    SourceCaptureAdmissionRequest,
    SourceCaptureAdmissionResult,
    SourceRegistration,
    WorkspaceSourceSpec,
    validate_remote_uri,
)
from cruxible_client.contracts.temporal import (
    ensure_utc,
    format_datetime,
    format_iso_duration_microseconds,
    parse_iso_duration_microseconds,
)
from cruxible_client.contracts.workspace_file import WorkspaceFileSourceRequestV2
from cruxible_core.documents.workspace_file import WorkspaceFileReader, WorkspaceFileReadRefused
from cruxible_core.errors import RequestRefusedError
from cruxible_core.exhaust import ProcedureExhaustWriter
from cruxible_core.governance.actor_context import GovernedActorContext
from cruxible_core.indexes.projection import AcceptedProjectionCoordinate
from cruxible_core.procedures.acquisition import (
    ACQUISITION_STALE,
    ProcedureCaptureMaterialV1,
    capture_provenance_grade,
    capture_selection_failure,
)
from cruxible_core.procedures.execution import (
    LandedCaptureRunMaterialV1,
    _capture_input_fields,
)
from cruxible_core.procedures.input_planes import LandedCaptureRunInputV1
from cruxible_core.procedures.reference_binding import resolved_pin
from cruxible_core.runtime.instance import PlaybillInstance
from cruxible_core.service.discovery.source_reads import source_by_id
from cruxible_core.service.evidence.capture_reads import service_read_playbill_capture
from cruxible_core.service.procedures.resolution_contracts import (
    TriggerCaptureRefused,
    capture_contract_name,
)
from cruxible_core.storage.cas import BodyAccessContext


def _uri_origin(uri: str) -> str:
    """Extract canonical ``scheme://host[:port]`` origin from a validated remote URI."""

    parts = urlsplit(uri)
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    port = parts.port
    default_port = {"http": 80, "https": 443}.get(scheme)
    if port is not None and port != default_port:
        return f"{scheme}://{host}:{port}"
    return f"{scheme}://{host}"


def _origin_digest(origin: str) -> str:
    """Canonical sha256 digest of a remote origin (keeps raw URLs out of coordinates)."""

    return typed_digest(Sha256Value, "cruxible-source-origin-v1", {"origin": origin}).tagged


def _uri_digest(uri: str) -> str:
    """Canonical sha256 digest of a validated remote URI."""

    return typed_digest(Sha256Value, "cruxible-source-uri-v1", {"uri": uri}).tagged


def _binding_digest(*, actor_id: str, coordinate: AcceptedCoordinate, source_id: str) -> str:
    return typed_digest(
        Sha256Value,
        "cruxible-source-admission-binding-v1",
        {
            "actor_id": actor_id,
            "generation_root": coordinate.generation_root,
            "source_id": source_id,
        },
    ).tagged


def _resolve_live_source(
    instance: PlaybillInstance,
    source_id: str,
    *,
    coordinate: AcceptedProjectionCoordinate,
) -> tuple[SourceRegistration, str]:
    found = source_by_id(instance, coordinate, source_id=source_id, include_retired=True)
    if found is None:
        raise RequestRefusedError(
            "cruxible.source.not_found",
            f"Governed SourceRegistration {source_id!r} does not exist at this coordinate.",
            repair=f"Register Source:{source_id} before admitting captures from it.",
        )
    source, digest = found
    if source.lifecycle.state != "live":
        raise RequestRefusedError(
            "cruxible.source.retired",
            f"Governed SourceRegistration {source_id!r} is retired and cannot supply observations.",
            repair=f"Use a live SourceRegistration instead of retired Source:{source_id}.",
        )
    return source, digest


def _resolve_capture_contract(
    instance: PlaybillInstance,
    name: str,
    *,
    coordinate: AcceptedProjectionCoordinate,
) -> tuple[CaptureContractAny, str]:
    clean = name.removeprefix("CaptureContract:")
    path = capture_contract_path(clean)
    try:
        raw = instance.blob_at(coordinate.git_oid, path)
    except (KeyError, OSError, ValueError) as exc:
        raise RequestRefusedError(
            "cruxible.capture_contract.not_found",
            f"CaptureContract {clean!r} is not accepted at this coordinate.",
            repair=f"Author and accept CaptureContract:{clean} first.",
        ) from exc
    if raw is None:
        raise RequestRefusedError(
            "cruxible.capture_contract.not_found",
            f"CaptureContract {clean!r} is not accepted at this coordinate.",
            repair=f"Author and accept CaptureContract:{clean} first.",
        )
    contract = parse_capture_contract(raw, path=path)
    if contract.lifecycle.state != "live":
        raise RequestRefusedError(
            "cruxible.capture_contract.retired",
            f"CaptureContract {clean!r} is retired.",
            repair=f"Use a live CaptureContract instead of {clean!r}.",
        )
    return contract, capture_contract_digest(contract).tagged


def _check_contract_admissible(
    contract: CaptureContractAny,
    *,
    can_read_restricted: bool,
) -> tuple[str, str, Literal["exact", "attested_only"]]:
    if capture_retention_policy(contract).body_retention == "never_materialize":
        raise RequestRefusedError(
            "cruxible.source.materialization_forbidden",
            f"CaptureContract {contract.identity.name!r} declares body_retention="
            "'never_materialize' and cannot materialize source bytes for downstream reducers.",
            repair="Use a CaptureContract that permits body materialization.",
        )
    if contract.epistemic_grade == "derived":
        raise RequestRefusedError(
            "cruxible.source.derived_contract_forbidden",
            f"CaptureContract {contract.identity.name!r} declares epistemic_grade='derived'; "
            "external source observations must use an observed CaptureContract so derived Claims "
            "come only from pure reducers.",
            repair="Bind an observed CaptureContract for external source inputs.",
        )
    if capture_body_access(contract) != "open" and not can_read_restricted:
        raise RequestRefusedError(
            "cruxible.source.access_denied",
            f"CaptureContract {contract.identity.name!r} declares restricted body access.",
            repair="Use a credential permitted to read restricted Capture bodies.",
        )
    components = capture_components(contract)
    if not components.coordinate_schema_pins or not components.selector_schema_pins:
        raise RequestRefusedError(
            "cruxible.source.contract_incompatible",
            f"CaptureContract {contract.identity.name!r} declares no external coordinate/selector "
            "schemas and cannot carry an external source observation.",
            repair=(
                "Use an external CaptureContract shape (for example http_response or foreign_span)."
            ),
        )
    coord_type = components.coordinate_schema_pins[0].target.name
    sel_type = components.selector_schema_pins[0].target.name
    replayability: Literal["exact", "attested_only"] = (
        "exact" if getattr(contract, "replay", "attested_only") == "exact" else "attested_only"
    )
    return coord_type, sel_type, replayability


def _build_source_capture_envelope(
    instance: PlaybillInstance,
    *,
    source: SourceRegistration,
    src_digest: str,
    contract: CaptureContractAny,
    contract_digest: str,
    logical_source: str,
    body_digest: str,
    byte_length: int,
    observed_at: datetime,
    coordinate: AcceptedCoordinate,
    actor_id: str,
    coord_type: str,
    sel_type: str,
    replayability: Literal["exact", "attested_only"],
    extra_coordinate: Mapping[str, Any] | None = None,
    persist: bool = True,
) -> tuple[CaptureEnvelope, str]:
    binding = _binding_digest(actor_id=actor_id, coordinate=coordinate, source_id=source.source_id)
    coord_payload: dict[str, Any] = {
        "source_id": source.source_id,
        "source_class": source.source_class,
        "source_digest": src_digest,
        "body_digest": body_digest,
        "byte_length": byte_length,
        **(dict(extra_coordinate) if extra_coordinate else {}),
    }
    selector_payload: dict[str, Any] = {
        "source_id": source.source_id,
        "logical_source": logical_source,
    }
    receipt_digest = source_admission_capture_receipt_digest(
        actor_id=actor_id,
        body_digest=body_digest,
        byte_length=byte_length,
        capture_contract_digest=contract_digest,
        coordinate=coord_payload,
        logical_source=logical_source,
        observed_at=observed_at,
        source_digest=src_digest,
        source_id=source.source_id,
    )
    envelope = CaptureEnvelope(
        capture_contract_digest=contract_digest,
        source=ExternalSourceReference(
            source_identity=logical_source,
            producer_binding_digest=binding,
            coordinate_type=coord_type,
            coordinate=coord_payload,
            selector_type=sel_type,
            selector=selector_payload,
            replayability=replayability,
        ),
        commitment=EvidenceCommitment(
            digest_kind="exact_bytes",
            digest=body_digest,
            byte_length=byte_length,
            materialization="cas",
        ),
        run_coordinate=CaptureRunCoordinate(
            run_kind="provider",
            run_id=f"source:{source.source_id}",
            bound_generation=coordinate.generation_root,
            executable_identity=contract.identity,
            executable_digest=contract_digest,
        ),
        producer_receipt_digest=receipt_digest,
        producer=ArtifactIdentity(kind="Principal", name=actor_id),
        producer_binding_digest=binding,
        observed_at=observed_at,
        production_evidence=SourceAdmissionCaptureEvidence(
            source_admission_receipt_digest=receipt_digest
        ),
    )
    expected = capture_digest(envelope).tagged
    if persist:
        rendered = render_capture_envelope(envelope)
        stored = instance.body_store().store(rendered)
        if stored.digest != expected:
            raise CasError("Capture envelope CAS digest did not reproduce")
    return envelope, expected


_SNAPSHOT_OBSERVED_AT: OrderedDict[tuple[str, str], datetime] = OrderedDict()
_SNAPSHOT_OBSERVED_AT_CAPACITY = 1024


def _snapshot_observed_at(
    instance: PlaybillInstance,
    *,
    source: SourceRegistration,
    src_digest: str,
    coordinate: AcceptedProjectionCoordinate,
) -> datetime | None:
    """Immutable acceptance timestamp of the exact bound snapshot Source version.

    Reads the generation that introduced ``(source.identity.qualified, src_digest)``
    via accepted history (cached by immutable version digest) and never substitutes
    the current head's timestamp or wall-clock ``evaluation_time``.
    """

    key = (instance.descriptor.instance_id, src_digest)
    cached = _SNAPSHOT_OBSERVED_AT.get(key)
    if cached is not None:
        _SNAPSHOT_OBSERVED_AT.move_to_end(key)
        return cached
    try:
        with instance.accepted_history_reader(
            at=AcceptedCoordinate.from_internal(coordinate)
        ) as history:
            occurrence = history.artifact(src_digest, identity=source.identity.qualified)
            if occurrence is None:
                return None
            generation = history.generation(occurrence.occurrence_sequence)
        accepted_at = ensure_utc(instance.accepted_evaluation_time(generation.git_oid))
    except (CruxibleError, OSError, ValueError):
        return None
    _SNAPSHOT_OBSERVED_AT[key] = accepted_at
    while len(_SNAPSHOT_OBSERVED_AT) > _SNAPSHOT_OBSERVED_AT_CAPACITY:
        _SNAPSHOT_OBSERVED_AT.popitem(last=False)
    return accepted_at


def service_admit_source_capture(
    instance: PlaybillInstance,
    source_id: str,
    request: SourceCaptureAdmissionRequest,
    *,
    actor_context: GovernedActorContext,
    evaluation_time: datetime,
    workspace_file_reader: WorkspaceFileReader | None = None,
    can_read_restricted: bool = False,
) -> SourceCaptureAdmissionResult:
    """Admit one verified external observation under a live governed SourceRegistration.

    Enforces live source status, CaptureContract materialization/epistemic-grade/budget
    laws, origin matching for remote Sources, workspace containment for workspace Sources,
    CAS integrity for snapshot Sources, freshness (``max_age``), and body access checks.
    Stores the Capture envelope and bytes in CAS and appends a durable ``produced_capture``
    journal record so Triggers and ``source_input`` Lines discover it automatically.
    """

    instance.require_writable()
    from cruxible_core.service.procedures.procedure_runs import (
        PROCEDURE_RUN_FENCING_TOKEN,
        _activate_writer,
        _journal_for_write,
        _stream,
    )

    evaluation_time = ensure_utc(evaluation_time)
    coordinate = instance.accepted_coordinate()
    public_coordinate = AcceptedCoordinate.from_internal(coordinate)
    source, src_digest = _resolve_live_source(instance, source_id, coordinate=coordinate)
    contract, contract_digest = _resolve_capture_contract(
        instance, request.capture_contract, coordinate=coordinate
    )
    coord_type, sel_type, replayability = _check_contract_admissible(
        contract, can_read_restricted=can_read_restricted
    )
    logical_source = (request.logical_source or source.source_id).strip()
    if not logical_source:
        raise RequestRefusedError(
            "cruxible.source.invalid_logical_source",
            "logical_source must be non-empty.",
            repair="Provide a non-empty logical_source or omit it to use source_id.",
        )
    max_bytes = contract.selection_budget.max_bytes
    bodies = instance.body_store()
    extra_coord: dict[str, Any] = {}
    body_digest: str
    raw_len: int
    observed_at: datetime

    if isinstance(source.spec, SnapshotSourceSpec):
        try:
            raw = bodies.read(
                source.spec.body_digest,
                access=BodyAccessContext(
                    principal_id=actor_context.actor_id,
                    can_read_body=True,
                    can_read_restricted=can_read_restricted,
                ),
            )
        except (CasError, OSError, ValueError) as exc:
            raise RequestRefusedError(
                "cruxible.source.snapshot_unavailable",
                f"Snapshot Source {source_id!r} body {source.spec.body_digest} is unavailable "
                f"or failed integrity verification: {exc}",
                repair="Restore the snapshot CAS body or register a new snapshot Source.",
            ) from exc
        if len(raw) != source.spec.byte_length:
            raise RequestRefusedError(
                "cruxible.source.snapshot_corrupt",
                f"Snapshot Source {source_id!r} body length {len(raw)} differs from governed "
                f"byte_length {source.spec.byte_length}.",
                repair="Restore the snapshot CAS body or register a new snapshot Source.",
            )
        if request.content_base64 is not None:
            try:
                supplied = base64.b64decode(request.content_base64, validate=True)
            except (binascii.Error, ValueError) as exc:
                raise RequestRefusedError(
                    "cruxible.source.invalid_content",
                    f"content_base64 is not valid base64: {exc}",
                    repair="Pass valid base64 content or omit content_base64 for snapshot sources.",
                ) from exc
            if bodies.digest_bytes(supplied).tagged != source.spec.body_digest:
                raise RequestRefusedError(
                    "cruxible.source.snapshot_digest_mismatch",
                    f"Supplied bytes do not match snapshot Source {source_id!r} governed "
                    f"body_digest {source.spec.body_digest}.",
                    repair="Omit content_base64 for snapshot sources or supply the exact bytes.",
                )
        if len(raw) > max_bytes:
            raise RequestRefusedError(
                "cruxible.source.over_budget",
                f"Snapshot Source {source_id!r} is {len(raw)} bytes, exceeding "
                f"CaptureContract {contract.identity.name!r} max_bytes={max_bytes}.",
                repair="Raise the CaptureContract selection_budget.max_bytes or trim the snapshot.",
            )
        body_digest = source.spec.body_digest
        raw_len = len(raw)
        snap_observed = _snapshot_observed_at(
            instance,
            source=source,
            src_digest=src_digest,
            coordinate=coordinate,
        )
        if snap_observed is None:
            raise RequestRefusedError(
                "cruxible.source.observation_time_unavailable",
                f"Immutable observation timestamp for snapshot Source {source_id!r} "
                f"({src_digest}) is unavailable.",
                repair="Repair accepted history for the snapshot Source before admitting.",
            )
        if request.observed_at is not None and ensure_utc(request.observed_at) > snap_observed:
            raise RequestRefusedError(
                "cruxible.source.invalid_observed_at",
                f"Snapshot Source {source_id!r} cannot be stamped newer than its immutable "
                f"acceptance timestamp {format_datetime(snap_observed)}.",
                repair=(
                    "Omit observed_at or supply a timestamp at or before the snapshot's "
                    "acceptance timestamp."
                ),
            )
        observed_at = (
            min(ensure_utc(request.observed_at), snap_observed)
            if request.observed_at is not None
            else snap_observed
        )
        if source.spec.label is not None:
            extra_coord["label"] = source.spec.label

    elif isinstance(source.spec, WorkspaceSourceSpec):
        if workspace_file_reader is None:
            raise RequestRefusedError(
                "cruxible.source.workspace_unavailable",
                f"Workspace Source {source_id!r} requires an attached authorized workspace root.",
                repair="Attach the workspace root before admitting workspace source captures.",
            )
        effective_workspace = (
            request.workspace
            if request.workspace is not None
            else (source.spec.root if source.spec.root != WORKSPACE_ROOT_DEFAULT else None)
        )
        try:
            authored_ws_req = WorkspaceFileSourceRequestV2(
                relative_path=source.spec.path,
                logical_source=logical_source,
                workspace=effective_workspace,
                coordinate_type=coord_type,
                coordinate={
                    "source_id": source.source_id,
                    "workspace_root": source.spec.root,
                    "workspace_path": source.spec.path,
                },
                selector_type=sel_type,
                selector={
                    "source_id": source.source_id,
                    "logical_source": logical_source,
                },
            )
            executed_ws_req = workspace_file_reader.resolve(authored_ws_req)
            admission_digest = _binding_digest(
                actor_id=actor_context.actor_id,
                coordinate=public_coordinate,
                source_id=source.source_id,
            )
            derived_req_digest = typed_digest(
                Sha256Value,
                "cruxible-source-workspace-read-request-v1",
                {"request": executed_ws_req.model_dump(mode="json")},
            ).tagged
            read = workspace_file_reader.read(
                executed_ws_req,
                run_id=f"SRC-{source.source_id}",
                admission_binding_digest=admission_digest,
                occurrence_path=f"source:{source.source_id}",
                policy_coordinate=public_coordinate,
                resolved_max_bytes=max_bytes,
                derived_request_digest=derived_req_digest,
                read_at=evaluation_time,
            )
        except ValidationError as exc:
            raise RequestRefusedError(
                "cruxible.source.invalid_workspace",
                f"Workspace Source {source_id!r} request is invalid: {exc}",
                repair="Pass a valid authorized workspace name without path separators.",
            ) from exc
        except WorkspaceFileReadRefused as exc:
            if exc.path_class == "size_budget":
                raise RequestRefusedError(
                    "cruxible.source.over_budget",
                    f"Workspace Source {source_id!r} exceeds "
                    f"CaptureContract max_bytes={max_bytes}.",
                    repair="Raise CaptureContract selection_budget.max_bytes or narrow the file.",
                ) from exc
            raise RequestRefusedError(
                "cruxible.source.workspace_read_refused",
                f"{exc} ({exc.path_class})",
                repair="Ensure the Source path is a regular file inside an authorized root.",
            ) from exc
        assert isinstance(read.provider_input, Mapping)
        raw_b64 = read.provider_input.get("bytes")
        assert isinstance(raw_b64, str)
        raw = base64.b64decode(raw_b64, validate=True)
        if len(raw) > max_bytes:
            raise RequestRefusedError(
                "cruxible.source.over_budget",
                f"Workspace Source {source_id!r} exceeds CaptureContract max_bytes={max_bytes}.",
                repair="Raise CaptureContract selection_budget.max_bytes or narrow the file.",
            )
        raw_len = len(raw)
        if bodies.digest_bytes(raw).tagged != read.receipt.bytes_digest or raw_len != (
            read.receipt.byte_length
        ):
            raise CasError("Workspace source CAS digest did not match read receipt")
        body_digest = read.receipt.bytes_digest
        observed_at = (
            ensure_utc(request.observed_at) if request.observed_at is not None else evaluation_time
        )
        extra_coord["workspace_root"] = source.spec.root
        extra_coord["workspace_path"] = source.spec.path
        extra_coord["workspace"] = executed_ws_req.workspace
        extra_coord["workspace_binding_digest"] = read.receipt.workspace_binding_digest
        extra_coord["relative_path"] = read.receipt.relative_path

    else:
        assert isinstance(source.spec, RemoteSourceSpec)
        if request.content_base64 is None:
            raise RequestRefusedError(
                "cruxible.source.content_required",
                f"Admitting an observation for remote Source {source_id!r} requires "
                "content_base64.",
                repair="Supply base64-encoded observed bytes for the remote Source.",
            )
        try:
            raw = base64.b64decode(request.content_base64, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise RequestRefusedError(
                "cruxible.source.invalid_content",
                f"content_base64 is not valid base64: {exc}",
                repair="Supply valid base64-encoded bytes.",
            ) from exc
        if not raw:
            raise RequestRefusedError(
                "cruxible.source.empty_content",
                f"Remote Source {source_id!r} observation must be non-empty.",
                repair="Supply non-empty observed bytes.",
            )
        if len(raw) > max_bytes:
            raise RequestRefusedError(
                "cruxible.source.over_budget",
                f"Remote Source {source_id!r} observation is {len(raw)} bytes, exceeding "
                f"CaptureContract {contract.identity.name!r} max_bytes={max_bytes}.",
                repair="Raise CaptureContract selection_budget.max_bytes or narrow the payload.",
            )
        effective_uri = source.spec.uri
        if request.uri is not None:
            try:
                effective_uri = validate_remote_uri(request.uri)
            except ValueError as exc:
                raise RequestRefusedError(
                    "cruxible.source.invalid_uri",
                    f"Remote observation URI is invalid: {exc}",
                    repair="Supply a valid credential-free remote URI matching Source.spec.uri.",
                ) from exc
            if _uri_origin(effective_uri) != _uri_origin(source.spec.uri):
                raise RequestRefusedError(
                    "cruxible.source.origin_mismatch",
                    f"Remote observation URI origin {_uri_origin(effective_uri)!r} does not match "
                    f"governed Source {source_id!r} origin {_uri_origin(source.spec.uri)!r}.",
                    repair=(
                        "Observe from the origin declared on the governed remote "
                        "SourceRegistration."
                    ),
                )
        body_digest = bodies.digest_bytes(raw).tagged
        raw_len = len(raw)
        observed_at = request.observed_at if request.observed_at is not None else evaluation_time
        extra_coord["uri_digest"] = _uri_digest(effective_uri)
        extra_coord["origin_digest"] = _origin_digest(_uri_origin(effective_uri))
        if source.spec.provider is not None:
            extra_coord["provider"] = source.spec.provider

    if observed_at > evaluation_time:
        raise RequestRefusedError(
            "cruxible.source.not_yet_observed",
            f"Observation timestamp {format_datetime(observed_at)} is in the future "
            f"(daemon time {format_datetime(evaluation_time)}).",
            repair="Supply an observation timestamp at or before daemon time.",
        )
    if request.max_age is not None:
        age = evaluation_time - observed_at
        if age > timedelta(microseconds=request.max_age.microseconds):
            raise RequestRefusedError(
                "cruxible.source.stale",
                f"Observation age {age.total_seconds()}s exceeds max_age "
                f"{request.max_age.microseconds / 1_000_000}s for Source {source_id!r}.",
                repair=f"Acquire a fresh observation for Source:{source_id}.",
            )

    partition = f"source:{source.source_id}"
    run_id = f"source:{source.source_id}"
    journal, _ = _journal_for_write(instance)
    stream = _stream(instance)
    _activate_writer(journal, stream, partition)
    from cruxible_core.storage.material_reservations import ProcedureMaterialReservationStore

    # Serialize Capture body verification/storage, envelope store, and
    # produced_capture journal append against admin Capture erasure.
    with ProcedureMaterialReservationStore(bodies.reservation_root).locked():
        if isinstance(source.spec, SnapshotSourceSpec):
            try:
                verified_raw = bodies.read(
                    source.spec.body_digest,
                    access=BodyAccessContext(
                        principal_id=actor_context.actor_id,
                        can_read_body=True,
                        can_read_restricted=can_read_restricted,
                    ),
                )
            except (CasError, OSError, ValueError) as exc:
                raise RequestRefusedError(
                    "cruxible.source.snapshot_unavailable",
                    f"Snapshot Source {source_id!r} body {source.spec.body_digest} is unavailable "
                    f"or failed integrity verification: {exc}",
                    repair="Restore the snapshot CAS body or register a new snapshot Source.",
                ) from exc
            if len(verified_raw) != source.spec.byte_length:
                raise RequestRefusedError(
                    "cruxible.source.snapshot_corrupt",
                    f"Snapshot Source {source_id!r} body length {len(verified_raw)} differs from "
                    f"governed byte_length {source.spec.byte_length}.",
                    repair="Restore the snapshot CAS body or register a new snapshot Source.",
                )
        else:
            stored_body = bodies.store(raw)
            if stored_body.digest != body_digest:
                raise CasError("Source CAS digest did not reproduce")
        envelope, cap_digest = _build_source_capture_envelope(
            instance,
            source=source,
            src_digest=src_digest,
            contract=contract,
            contract_digest=contract_digest,
            logical_source=logical_source,
            body_digest=body_digest,
            byte_length=raw_len,
            observed_at=observed_at,
            coordinate=public_coordinate,
            actor_id=actor_context.actor_id,
            coord_type=coord_type,
            sel_type=sel_type,
            replayability=replayability,
            extra_coordinate=extra_coord,
        )
        stored_event = ProcedureExhaustWriter(
            journal=journal,
            bodies=bodies,
            fencing_token=PROCEDURE_RUN_FENCING_TOKEN,
        ).append(
            stream=stream,
            partition_id=partition,
            event_kind="produced_capture",
            accepted_coordinate=public_coordinate,
            definition_digest=src_digest,
            procedure_artifact_digest=src_digest,
            actor_context=actor_context.model_copy(update={"timestamp": evaluation_time}),
            recorded_at=evaluation_time,
            run_id=run_id,
            payload={
                "tag": "playbill-procedure-produced-capture-v1",
                "capture_contract_digest": contract_digest,
                "capture_digest": cap_digest,
                "logical_source": logical_source,
                "observed_at": format_datetime(observed_at),
                "source_id": source.source_id,
                "source_class": source.source_class,
                "source_digest": src_digest,
            },
        )
    event_ref = TriggerEventReference(
        run_id=stored_event.record.run_id or run_id,
        partition_id=stored_event.record.partition_id,
        sequence=stored_event.record.sequence,
        record_digest=stored_event.record_digest,
    )
    return SourceCaptureAdmissionResult(
        source_id=source.source_id,
        source_class=source.source_class,
        source_digest=src_digest,
        capture_digest=cap_digest,
        capture_contract=contract.identity.name,
        capture_contract_digest=contract_digest,
        logical_source=logical_source,
        byte_length=raw_len,
        observed_at=envelope.observed_at,
        event=event_ref,
    )


def governed_source_bindings(procedure: AcceptedProcedure) -> tuple[dict[str, Any], ...]:
    """Return declared governed source bindings from native ReadNodes and legacy annotations."""

    bindings: list[dict[str, Any]] = []
    covered_keys: set[str] = set()
    for node in procedure.procedure.definition.nodes:
        if not (isinstance(node, ReadNode) and node.reads_source and node.source_id is not None):
            continue
        output_key = f"{node.as_}.capture"
        entry: dict[str, Any] = {
            "source_id": node.source_id,
            "source_class": node.source_class,
            "output_key": output_key,
            "logical_source": node.logical_source or node.source_id,
            "native_source_read": True,
        }
        if node.acquisition is not None:
            if node.acquisition.max_age is not None:
                entry["max_age"] = format_iso_duration_microseconds(
                    node.acquisition.max_age.microseconds
                )
            if node.acquisition.origins is not None:
                entry["origins"] = list(node.acquisition.origins)
            if node.acquisition.on_stale != "refuse":
                entry["on_stale"] = node.acquisition.on_stale
            if node.acquisition.on_unavailable != "refuse":
                entry["on_unavailable"] = node.acquisition.on_unavailable
            if node.acquisition.on_oversized != "refuse":
                entry["on_oversized"] = node.acquisition.on_oversized
            if node.acquisition.permitted_replayability is not None:
                entry["permitted_replayability"] = list(node.acquisition.permitted_replayability)
        bindings.append(entry)
        covered_keys.add(output_key)
    annotations = getattr(procedure.procedure.definition, "annotations", None)
    if isinstance(annotations, Mapping):
        meta = annotations.get("cruxible_pipeline_v1")
        if isinstance(meta, Mapping):
            raw = meta.get("source_bindings")
            if isinstance(raw, list | tuple):
                for item in raw:
                    if not isinstance(item, Mapping):
                        continue
                    out_key = item.get("output_key")
                    if isinstance(out_key, str) and out_key in covered_keys:
                        continue
                    bindings.append(dict(item))
    return tuple(bindings)


def direct_source_rules(procedure: AcceptedProcedure) -> dict[str, dict[str, Any]]:
    """Return declared acquisition rules for direct ``source_input`` fields."""

    annotations = getattr(procedure.procedure.definition, "annotations", None)
    if not isinstance(annotations, Mapping):
        return {}
    meta = annotations.get("cruxible_pipeline_v1")
    if not isinstance(meta, Mapping):
        return {}
    raw = meta.get("direct_source_rules")
    if not isinstance(raw, Mapping):
        return {}
    return {
        str(field): dict(rule_meta)
        for field, rule_meta in raw.items()
        if isinstance(field, str) and isinstance(rule_meta, Mapping)
    }


def _effective_binding_rule(
    rules: Mapping[str, AcquisitionRule] | None,
    output_key: str,
    binding: Mapping[str, Any],
) -> AcquisitionRule:
    existing = None if rules is None else rules.get(output_key)
    raw_max_age = binding.get("max_age")
    raw_origins = binding.get("origins")
    raw_on_stale = binding.get("on_stale")
    raw_on_unavailable = binding.get("on_unavailable")
    raw_on_oversized = binding.get("on_oversized")
    raw_replay = binding.get("permitted_replayability")
    if existing is not None:
        updates: dict[str, Any] = {}
        if existing.max_age is None and isinstance(raw_max_age, str):
            updates["max_age"] = CanonicalDuration(
                microseconds=parse_iso_duration_microseconds(raw_max_age)
            )
        if existing.origins is None and isinstance(raw_origins, list | tuple) and raw_origins:
            updates["origins"] = tuple(str(o) for o in raw_origins)
        if (
            existing.permitted_replayability is None
            and isinstance(raw_replay, list | tuple)
            and raw_replay
        ):
            updates["permitted_replayability"] = tuple(str(r) for r in raw_replay)
        if existing.declared_by == "core_default":
            if raw_on_stale in {"refuse", "omit"}:
                updates["on_stale"] = raw_on_stale
            if raw_on_unavailable in {"refuse", "omit"}:
                updates["on_unavailable"] = raw_on_unavailable
            if raw_on_oversized in {"refuse", "omit"}:
                updates["on_oversized"] = raw_on_oversized
            if updates:
                updates["declared_by"] = "procedure_source"
        return existing.model_copy(update=updates) if updates else existing
    decl_kwargs: dict[str, Any] = {}
    if isinstance(raw_max_age, str):
        decl_kwargs["max_age"] = raw_max_age
    if isinstance(raw_origins, list | tuple) and raw_origins:
        decl_kwargs["origins"] = tuple(str(o) for o in raw_origins)
    if isinstance(raw_replay, list | tuple) and raw_replay:
        decl_kwargs["permitted_replayability"] = tuple(str(r) for r in raw_replay)
    if raw_on_stale in {"refuse", "omit"}:
        decl_kwargs["on_stale"] = raw_on_stale
    if raw_on_unavailable in {"refuse", "omit"}:
        decl_kwargs["on_unavailable"] = raw_on_unavailable
    if raw_on_oversized in {"refuse", "omit"}:
        decl_kwargs["on_oversized"] = raw_on_oversized
    if not decl_kwargs:
        return resolve_acquisition_rules((output_key,), line_rules={})[output_key]
    declared = LineAcquisitionRule.model_validate(decl_kwargs)
    return AcquisitionRule(
        input_name=output_key,
        declared_by="procedure_source",
        max_age=declared.max_age,
        on_unavailable=declared.on_unavailable,
        on_stale=declared.on_stale,
        on_oversized=declared.on_oversized,
        permitted_replayability=declared.permitted_replayability,
        origins=declared.origins,
    )


def _require_supported_binding_rule(output_key: str, rule: AcquisitionRule) -> None:
    """Governed Source bindings require a Capture at admission; omission is unsupported."""

    unsupported = [
        name
        for name, behavior in (
            ("on_stale", rule.on_stale),
            ("on_unavailable", rule.on_unavailable),
            ("on_oversized", rule.on_oversized),
        )
        if behavior == "omit"
    ]
    if unsupported:
        raise TriggerCaptureRefused(
            "trigger_capture_invalid",
            f"Governed Source binding {output_key!r} does not support omission policy "
            f"({', '.join(f'{name}=omit' for name in unsupported)}); use 'refuse'.",
        )


def _latest_source_capture_record(
    instance: PlaybillInstance,
    *,
    source_id: str,
    logical_source: str,
    contract_identity_qualified: str,
    contract_digest: str,
    evaluation_time: datetime,
    can_read_restricted: bool,
) -> tuple[Any, str] | None:
    """Return the latest durable ``produced_capture`` record in partition ``source:<id>`` (O(1))."""

    from cruxible_core.service.procedures.procedure_runs import _journal, _stream

    del can_read_restricted  # index projects non-restricted journal metadata once
    journal, _ = _journal(instance)
    stream = _stream(instance)
    return journal.index.latest_source_capture(
        stream,
        bodies=instance.body_store(),
        source_id=source_id,
        logical_source=logical_source,
        contract_digest=contract_digest,
        contract_identity=contract_identity_qualified,
        resolve_contract=lambda digest: capture_contract_name(instance, digest),
        until=evaluation_time,
    )


def _read_verified_source_capture(
    instance: PlaybillInstance,
    *,
    cap_digest: str,
    effective_max_bytes: int,
    actor_context: GovernedActorContext,
    can_read_restricted: bool,
    source_id: str | None = None,
) -> CaptureEnvelopeAny:
    """Read and verify CAS envelope + body integrity for an admitted governed-source Capture."""

    bodies = instance.body_store()
    access = BodyAccessContext(
        principal_id=actor_context.actor_id,
        can_read_body=True,
        can_read_restricted=can_read_restricted,
    )
    try:
        raw_env = bodies.read(cap_digest, access=access)
        parsed = parse_capture_envelope(raw_env)
    except (CasError, CruxibleError, OSError, ValueError) as exc:
        raise TriggerCaptureRefused(
            "trigger_capture_unavailable",
            f"Admitted observation {cap_digest} is unavailable or corrupt: {exc}",
        ) from exc
    if isinstance(parsed, CaptureEnvelope):
        if not isinstance(parsed.production_evidence, SourceAdmissionCaptureEvidence):
            raise TriggerCaptureRefused(
                "trigger_capture_invalid",
                f"Admitted source observation {cap_digest} has unexpected envelope format.",
            )
        try:
            expected_receipt = expected_source_admission_capture_receipt_digest(parsed)
        except ValueError as exc:
            raise TriggerCaptureRefused(
                "trigger_capture_invalid",
                f"Admitted source observation {cap_digest} has invalid receipt metadata: {exc}",
            ) from exc
        if parsed.producer_receipt_digest != expected_receipt:
            raise TriggerCaptureRefused(
                "trigger_capture_invalid",
                f"Admitted source observation {cap_digest} receipt digest does not reproduce.",
            )
    if capture_digest(parsed).tagged != cap_digest:
        raise TriggerCaptureRefused(
            "trigger_capture_invalid",
            f"Admitted observation {cap_digest} envelope digest does not reproduce.",
        )
    if parsed.commitment.materialization != "cas":
        raise TriggerCaptureRefused(
            "trigger_capture_unavailable",
            f"Admitted observation {cap_digest} body is not materialized in CAS.",
        )
    if (
        parsed.commitment.byte_length is not None
        and parsed.commitment.byte_length > effective_max_bytes
    ):
        raise TriggerCaptureRefused(
            "trigger_capture_over_budget",
            f"Observation {cap_digest} exceeds max_bytes={effective_max_bytes}.",
        )
    try:
        body_meta = bodies.metadata(parsed.commitment.digest, access=access)
    except (CasError, CruxibleError, OSError, ValueError) as exc:
        raise TriggerCaptureRefused(
            "trigger_capture_unavailable",
            f"Admitted observation {cap_digest} body {parsed.commitment.digest} is unavailable.",
        ) from exc
    if not body_meta.present or body_meta.byte_length is None:
        raise TriggerCaptureRefused(
            "trigger_capture_unavailable",
            f"Admitted observation {cap_digest} body {parsed.commitment.digest} is unavailable.",
        )
    if body_meta.byte_length > effective_max_bytes:
        raise TriggerCaptureRefused(
            "trigger_capture_over_budget",
            f"Observation {cap_digest} body ({body_meta.byte_length} bytes) exceeds "
            f"max_bytes={effective_max_bytes}.",
        )
    if (
        parsed.commitment.byte_length is not None
        and body_meta.byte_length != parsed.commitment.byte_length
    ):
        raise TriggerCaptureRefused(
            "trigger_capture_invalid",
            f"Admitted observation {cap_digest} body length does not match commitment.",
        )
    if source_id is not None and parsed.run_coordinate.run_id != f"source:{source_id}":
        raise TriggerCaptureRefused(
            "trigger_capture_forbidden",
            f"Admitted observation {cap_digest} does not belong to Source:{source_id}.",
        )
    return parsed


def _verify_remote_envelope_origin(
    envelope: Any,
    *,
    source_id: str,
    expected_origin: str,
) -> None:
    """Fail closed unless an external Capture envelope carries the remote Source's exact origin."""

    if not isinstance(envelope.source, ExternalSourceReference) or not isinstance(
        envelope.source.coordinate, Mapping
    ):
        raise TriggerCaptureRefused(
            "trigger_capture_forbidden",
            f"Observation for remote Source {source_id!r} lacks external origin metadata.",
        )
    expected_digest = _origin_digest(expected_origin)
    actual_digest = envelope.source.coordinate.get("origin_digest")
    if isinstance(actual_digest, str) and actual_digest == expected_digest:
        return
    raise TriggerCaptureRefused(
        "trigger_capture_forbidden",
        f"Observation origin digest {actual_digest!r} does not match governed remote "
        f"Source {source_id!r} origin {expected_origin!r}.",
    )


def _verify_envelope_allowed_origins(
    envelope: Any,
    *,
    label: str,
    permitted_origins: tuple[str, ...],
) -> None:
    """Fail closed unless an external Capture envelope's origin is inside ``permitted_origins``."""

    if not isinstance(envelope.source, ExternalSourceReference) or not isinstance(
        envelope.source.coordinate, Mapping
    ):
        raise TriggerCaptureRefused(
            "trigger_capture_forbidden",
            f"Observation for {label} lacks external origin metadata required by origins rule.",
        )
    coord = envelope.source.coordinate
    permitted_digests = {_origin_digest(origin) for origin in permitted_origins}
    actual_digest = coord.get("origin_digest")
    if isinstance(actual_digest, str):
        if actual_digest in permitted_digests:
            return
        raise TriggerCaptureRefused(
            "trigger_capture_forbidden",
            f"Observation origin digest {actual_digest!r} for {label} is outside permitted "
            f"origins {permitted_origins!r}.",
        )
    raw_origin = coord.get("origin")
    if isinstance(raw_origin, str) and _origin_digest(raw_origin) in permitted_digests:
        return
    raw_uri = coord.get("uri")
    if isinstance(raw_uri, str):
        try:
            if _origin_digest(_uri_origin(raw_uri)) in permitted_digests:
                return
        except RequestRefusedError:
            pass
    raise TriggerCaptureRefused(
        "trigger_capture_forbidden",
        f"Observation for {label} does not carry an origin matching permitted origins "
        f"{permitted_origins!r}.",
    )


def _verify_governed_source_identity(
    envelope: Any,
    *,
    source: SourceRegistration,
    output_key: str,
) -> None:
    """Fail closed unless a trigger-bound Capture belongs to the exact declared governed Source."""

    if (
        envelope.run_coordinate.run_id != f"source:{source.source_id}"
        or not isinstance(envelope.source, ExternalSourceReference)
        or not isinstance(envelope.source.coordinate, Mapping)
        or envelope.source.coordinate.get("source_id") != source.source_id
    ):
        raise TriggerCaptureRefused(
            "trigger_capture_forbidden",
            f"Trigger Capture for {output_key!r} does not belong to governed "
            f"Source:{source.source_id}.",
        )


_LEGACY_WORKSPACE_ROOT: OrderedDict[tuple[str, str, str], tuple[str, str]] = OrderedDict()
_LEGACY_WORKSPACE_ROOT_CAPACITY = 1024


def _legacy_workspace_source_spec(
    instance: PlaybillInstance,
    *,
    procedure: AcceptedProcedure,
    source_id: str,
    coordinate: AcceptedProjectionCoordinate,
) -> tuple[str, str] | None:
    """Resolve ``(root, path)`` of a workspace Source as accepted when a legacy Procedure landed."""

    key = (instance.descriptor.instance_id, procedure.artifact_digest, source_id)
    cached = _LEGACY_WORKSPACE_ROOT.get(key)
    if cached is not None:
        _LEGACY_WORKSPACE_ROOT.move_to_end(key)
        return cached
    try:
        from cruxible_client.contracts.sources import parse_source

        with instance.accepted_history_reader(
            at=AcceptedCoordinate.from_internal(coordinate)
        ) as history:
            proc_occ = history.artifact(
                procedure.artifact_digest, identity=procedure.procedure.identity.qualified
            )
            if proc_occ is None:
                return None
            src_occs = history.occurrences(f"Source:{source_id}")
            matching = [
                occ for occ in src_occs if occ.occurrence_sequence <= proc_occ.occurrence_sequence
            ]
            if not matching:
                return None
            orig_occ = matching[-1]
            orig_gen = history.generation(orig_occ.occurrence_sequence)
        raw = instance.immutable_tree_at(orig_gen.git_oid).get(orig_occ.path)
        if raw is None:
            return None
        orig_source = parse_source(raw, path=orig_occ.path)
        if not isinstance(orig_source.spec, WorkspaceSourceSpec):
            return None
        resolved = (orig_source.spec.root, orig_source.spec.path)
    except (CruxibleError, OSError, ValueError):
        return None
    _LEGACY_WORKSPACE_ROOT[key] = resolved
    while len(_LEGACY_WORKSPACE_ROOT) > _LEGACY_WORKSPACE_ROOT_CAPACITY:
        _LEGACY_WORKSPACE_ROOT.popitem(last=False)
    return resolved


def bind_governed_source_captures(
    instance: PlaybillInstance,
    *,
    procedure: AcceptedProcedure,
    coordinate: AcceptedProjectionCoordinate,
    contracts: MutableMapping[str, CaptureContractAny],
    rules: Mapping[str, AcquisitionRule] | None,
    evaluation_time: datetime,
    max_bytes: int,
    actor_context: GovernedActorContext,
    already_bound: Mapping[str, LandedCaptureRunMaterialV1] | None = None,
    can_read_restricted: bool = True,
    workspace_file_reader: WorkspaceFileReader | None = None,
    pending_bodies: MutableMapping[tuple[str, str], bytes] | None = None,
) -> tuple[LandedCaptureRunMaterialV1, ...]:
    """Bind governed ``SourceRegistration`` inputs (native ``ReadNode`` or legacy annotations).

    Runs at admission time in both ``service_run_playbill_line`` and direct Procedure runs.
    Enforces live ``SourceRegistration`` status, CAS/materialization integrity, budget,
    origin containment, freshness (``max_age``), and body access checks.
    """

    bindings = governed_source_bindings(procedure)
    if not bindings:
        return ()
    already = {} if already_bound is None else dict(already_bound)
    public_coordinate = AcceptedCoordinate.from_internal(coordinate)
    nodes_by_alias: dict[str, CallNode | ReadNode] = {
        node.as_: node
        for node in procedure.procedure.definition.nodes
        if (isinstance(node, CallNode) or (isinstance(node, ReadNode) and node.reads_source))
        and node.as_ is not None
    }
    bound_materials: list[LandedCaptureRunMaterialV1] = []
    for binding in bindings:
        is_native = bool(binding.get("native_source_read"))
        source_class = binding.get("source_class")
        if not is_native and source_class not in {"workspace", "snapshot", "remote"}:
            continue
        output_key = str(binding.get("output_key", ""))
        if not output_key:
            continue
        source_id = str(binding.get("source_id", ""))
        if not is_native and source_class == "workspace":
            # Workspace sources are acquired by workspace.file@1; verify the governed
            # SourceRegistration remains live, stays class 'workspace', and still binds
            # the exact root and path authored into the Procedure.
            try:
                ws_source, _ws_digest = _resolve_live_source(
                    instance, source_id, coordinate=coordinate
                )
            except RequestRefusedError as exc:
                raise TriggerCaptureRefused("trigger_capture_unavailable", str(exc)) from exc
            if not isinstance(ws_source.spec, WorkspaceSourceSpec):
                raise TriggerCaptureRefused(
                    "trigger_capture_invalid",
                    f"Source:{source_id} changed source_class from 'workspace' to "
                    f"{ws_source.source_class!r}; re-author the pipeline for the new source class.",
                )
            alias, _, _capture_field = output_key.partition(".")
            ws_node = nodes_by_alias.get(alias)
            ws_node_input = (
                ws_node.input
                if isinstance(ws_node, CallNode) and isinstance(ws_node.input, Mapping)
                else None
            )
            bound_path = binding.get("workspace_path")
            if not isinstance(bound_path, str) and ws_node_input is not None:
                raw_rel = ws_node_input.get("relative_path")
                if isinstance(raw_rel, str):
                    bound_path = raw_rel
            if isinstance(bound_path, str) and bound_path != ws_source.spec.path:
                raise TriggerCaptureRefused(
                    "trigger_capture_invalid",
                    f"Source:{source_id} workspace path changed from {bound_path!r} to "
                    f"{ws_source.spec.path!r}; re-author the pipeline for the revised Source.",
                )
            bound_root = binding.get("workspace_root")
            if isinstance(bound_root, str):
                if bound_root != ws_source.spec.root:
                    raise TriggerCaptureRefused(
                        "trigger_capture_invalid",
                        f"Source:{source_id} workspace root changed from {bound_root!r} to "
                        f"{ws_source.spec.root!r}; re-author the pipeline for the revised Source.",
                    )
            else:
                # Legacy binding authored without workspace_root metadata: resolve the
                # original governed root/path at the Procedure's acceptance generation
                # or fail closed requiring re-authoring if it cannot be established.
                legacy_spec = _legacy_workspace_source_spec(
                    instance,
                    procedure=procedure,
                    source_id=source_id,
                    coordinate=coordinate,
                )
                if legacy_spec is None:
                    raise TriggerCaptureRefused(
                        "trigger_capture_invalid",
                        f"Legacy workspace Source:{source_id} binding does not record its "
                        "authored workspace root and original root could not be resolved; "
                        "re-author the pipeline.",
                    )
                legacy_root, legacy_path = legacy_spec
                if legacy_root != ws_source.spec.root:
                    raise TriggerCaptureRefused(
                        "trigger_capture_invalid",
                        f"Source:{source_id} workspace root changed from {legacy_root!r} to "
                        f"{ws_source.spec.root!r}; re-author the pipeline for the revised Source.",
                    )
                if legacy_path != ws_source.spec.path:
                    raise TriggerCaptureRefused(
                        "trigger_capture_invalid",
                        f"Source:{source_id} workspace path changed from {legacy_path!r} to "
                        f"{ws_source.spec.path!r}; re-author the pipeline for the revised Source.",
                    )
            if output_key in already:
                already_env = already[output_key].material.envelope
                _verify_governed_source_identity(
                    already_env, source=ws_source, output_key=output_key
                )
                assert isinstance(already_env.source, ExternalSourceReference)
                coord = already_env.source.coordinate
                assert isinstance(coord, Mapping)
                if (
                    coord.get("workspace_root") != ws_source.spec.root
                    or coord.get("workspace_path") != ws_source.spec.path
                ):
                    raise TriggerCaptureRefused(
                        "trigger_capture_forbidden",
                        f"Trigger Capture for workspace Source:{source_id} does not match "
                        f"governed root/path ({ws_source.spec.root}:{ws_source.spec.path}).",
                    )
                ws_rule = _effective_binding_rule(rules, output_key, binding)
                _require_supported_binding_rule(output_key, ws_rule)
                ws_failure = capture_selection_failure(
                    ws_rule, already_env, evaluation_time=evaluation_time
                )
                if ws_failure is not None:
                    raise TriggerCaptureRefused(
                        "trigger_capture_stale"
                        if ws_failure == ACQUISITION_STALE
                        else "trigger_capture_forbidden",
                        f"Trigger Capture for workspace Source:{source_id} fails binding "
                        f"acquisition rule ({ws_failure}).",
                    )
            continue
        alias, _, capture_field = output_key.partition(".")
        node = nodes_by_alias.get(alias)
        capture_ref = (
            node.capture_contract
            if isinstance(node, ReadNode) and node.reads_source and capture_field == "capture"
            else node.captures.get(capture_field)
            if isinstance(node, CallNode)
            else None
        )
        if capture_ref is None:
            raise TriggerCaptureRefused(
                "trigger_capture_invalid",
                f"governed source binding {output_key!r} does not match a Source read or "
                "CallNode capture output",
            )
        contract_pin = resolved_pin(procedure, capture_ref)
        contract = contracts.get(contract_pin.artifact_digest)
        if contract is None:
            raise TriggerCaptureRefused(
                "trigger_capture_invalid",
                f"exact accepted CaptureContract missing for source binding {output_key!r}",
            )
        try:
            source, src_digest = _resolve_live_source(instance, source_id, coordinate=coordinate)
            coord_type, sel_type, replayability = _check_contract_admissible(
                contract, can_read_restricted=can_read_restricted
            )
        except RequestRefusedError as exc:
            refusal_code: ProcedureAdmissionRefusalCode = (
                "trigger_capture_forbidden"
                if exc.error_code
                in {
                    "cruxible.source.materialization_forbidden",
                    "cruxible.source.access_denied",
                }
                else "trigger_capture_unavailable"
            )
            raise TriggerCaptureRefused(refusal_code, str(exc)) from exc
        if source_class is not None and source.source_class != source_class:
            raise TriggerCaptureRefused(
                "trigger_capture_invalid",
                f"Source:{source_id} changed source_class from {source_class!r} to "
                f"{source.source_class!r}; re-author the pipeline for the new source class.",
            )
        rule = _effective_binding_rule(rules, output_key, binding)
        _require_supported_binding_rule(output_key, rule)
        if output_key in already:
            # Already bound via trigger_input: verify exact governed Source identity,
            # snapshot body commitment, remote origin law, and binding acquisition rule.
            already_env = already[output_key].material.envelope
            _verify_governed_source_identity(already_env, source=source, output_key=output_key)
            effective_already_env = already_env
            if isinstance(source.spec, SnapshotSourceSpec):
                if (
                    already_env.commitment.digest != source.spec.body_digest
                    or already_env.commitment.byte_length != source.spec.byte_length
                ):
                    raise TriggerCaptureRefused(
                        "trigger_capture_forbidden",
                        f"Trigger Capture for snapshot Source:{source_id} does not match "
                        f"governed body commitment {source.spec.body_digest} "
                        f"({source.spec.byte_length} bytes).",
                    )
                snap_observed = _snapshot_observed_at(
                    instance,
                    source=source,
                    src_digest=src_digest,
                    coordinate=coordinate,
                )
                if snap_observed is None:
                    raise TriggerCaptureRefused(
                        "trigger_capture_unavailable",
                        f"Immutable observation timestamp for snapshot Source {source_id!r} "
                        f"({src_digest}) is unavailable.",
                    )
                effective_observed = min(ensure_utc(already_env.observed_at), snap_observed)
                if effective_observed > evaluation_time:
                    raise TriggerCaptureRefused(
                        "trigger_capture_not_yet_observed",
                        f"Snapshot Source {source_id!r} acceptance timestamp is in the future.",
                        retryable=True,
                    )
                effective_already_env = already_env.model_copy(
                    update={"observed_at": effective_observed}
                )
            elif isinstance(source.spec, WorkspaceSourceSpec):
                assert isinstance(already_env.source, ExternalSourceReference)
                coord = already_env.source.coordinate
                assert isinstance(coord, Mapping)
                if (
                    coord.get("workspace_root") != source.spec.root
                    or coord.get("workspace_path") != source.spec.path
                ):
                    raise TriggerCaptureRefused(
                        "trigger_capture_forbidden",
                        f"Trigger Capture for workspace Source:{source_id} does not match "
                        f"governed root/path ({source.spec.root}:{source.spec.path}).",
                    )
            elif isinstance(source.spec, RemoteSourceSpec):
                expected_origin = _uri_origin(source.spec.uri)
                if rule.origins is not None and expected_origin not in rule.origins:
                    raise TriggerCaptureRefused(
                        "trigger_capture_forbidden",
                        f"Governed remote Source {source_id!r} origin {expected_origin!r} is "
                        f"outside permitted origins {rule.origins!r}.",
                    )
                _verify_remote_envelope_origin(
                    already_env,
                    source_id=source_id,
                    expected_origin=expected_origin,
                )
            trigger_failure = capture_selection_failure(
                rule, effective_already_env, evaluation_time=evaluation_time
            )
            if trigger_failure is not None:
                raise TriggerCaptureRefused(
                    "trigger_capture_stale"
                    if trigger_failure == ACQUISITION_STALE
                    else "trigger_capture_forbidden",
                    f"Trigger Capture for Source:{source_id} fails binding acquisition rule "
                    f"({trigger_failure}).",
                )
            continue
        logical_source = str(binding.get("logical_source") or source.source_id)
        effective_max_bytes = min(max_bytes, contract.selection_budget.max_bytes)

        if isinstance(source.spec, SnapshotSourceSpec):
            bodies = instance.body_store()
            try:
                raw = bodies.read(
                    source.spec.body_digest,
                    access=BodyAccessContext(
                        principal_id=actor_context.actor_id,
                        can_read_body=True,
                        can_read_restricted=can_read_restricted,
                    ),
                )
            except (CasError, OSError, ValueError) as exc:
                raise TriggerCaptureRefused(
                    "trigger_capture_unavailable",
                    f"Snapshot Source {source_id!r} body {source.spec.body_digest} is unavailable.",
                ) from exc
            if len(raw) != source.spec.byte_length:
                raise TriggerCaptureRefused(
                    "trigger_capture_invalid",
                    f"Snapshot Source {source_id!r} byte length mismatch.",
                )
            if len(raw) > effective_max_bytes:
                raise TriggerCaptureRefused(
                    "trigger_capture_over_budget",
                    f"Snapshot Source {source_id!r} ({len(raw)} bytes) exceeds effective budget "
                    f"({effective_max_bytes} bytes).",
                )
            observed_at = _snapshot_observed_at(
                instance,
                source=source,
                src_digest=src_digest,
                coordinate=coordinate,
            )
            if observed_at is None:
                raise TriggerCaptureRefused(
                    "trigger_capture_unavailable",
                    f"Immutable observation timestamp for snapshot Source {source_id!r} "
                    f"({src_digest}) is unavailable.",
                )
            if observed_at > evaluation_time:
                raise TriggerCaptureRefused(
                    "trigger_capture_not_yet_observed",
                    f"Snapshot Source {source_id!r} acceptance timestamp is in the future.",
                    retryable=True,
                )
            extra = {"label": source.spec.label} if source.spec.label is not None else None
            envelope, cap_digest = _build_source_capture_envelope(
                instance,
                source=source,
                src_digest=src_digest,
                contract=contract,
                contract_digest=contract_pin.artifact_digest,
                logical_source=logical_source,
                body_digest=source.spec.body_digest,
                byte_length=len(raw),
                observed_at=observed_at,
                coordinate=public_coordinate,
                actor_id=actor_context.actor_id,
                coord_type=coord_type,
                sel_type=sel_type,
                replayability=replayability,
                extra_coordinate=extra,
                persist=pending_bodies is None,
            )
            failure = capture_selection_failure(rule, envelope, evaluation_time=evaluation_time)
            if failure is not None:
                raise TriggerCaptureRefused(
                    "trigger_capture_stale"
                    if failure == ACQUISITION_STALE
                    else "trigger_capture_forbidden",
                    f"Snapshot Source {source_id!r} observation is stale or forbidden by rule "
                    f"({failure}).",
                )
            if pending_bodies is not None:
                # Defer only the envelope keyed by (input_name, digest); never buffer
                # snapshot CAS bytes in memory so an erasure completing before
                # admission_bound cannot be undone, even if another input reads identical
                # workspace bytes.
                pending_bodies[(output_key, cap_digest)] = render_capture_envelope(envelope)
            bound_materials.append(
                LandedCaptureRunMaterialV1(
                    input=LandedCaptureRunInputV1(
                        input_name=output_key,
                        capture_digest=cap_digest,
                        capture_contract_digest=contract_pin.artifact_digest,
                        landing_cursor=f"source-snapshot:{source.source_id}:{src_digest}",
                    ),
                    material=ProcedureCaptureMaterialV1(
                        capture_digest=cap_digest,
                        capture_contract_digest=contract_pin.artifact_digest,
                        envelope=envelope,
                        value={capture_field: cap_digest},
                        epistemic_grade=contract.epistemic_grade,
                        provenance_grade=capture_provenance_grade(contract),
                    ),
                )
            )
        elif isinstance(source.spec, WorkspaceSourceSpec):
            if workspace_file_reader is None:
                raise TriggerCaptureRefused(
                    "trigger_capture_unavailable",
                    f"Workspace Source {source_id!r} requires an attached authorized "
                    "workspace root.",
                )
            effective_workspace = (
                source.spec.root if source.spec.root != WORKSPACE_ROOT_DEFAULT else None
            )
            try:
                authored_ws_req = WorkspaceFileSourceRequestV2(
                    relative_path=source.spec.path,
                    logical_source=logical_source,
                    workspace=effective_workspace,
                    coordinate_type=coord_type,
                    coordinate={
                        "source_id": source.source_id,
                        "workspace_root": source.spec.root,
                        "workspace_path": source.spec.path,
                    },
                    selector_type=sel_type,
                    selector={
                        "source_id": source.source_id,
                        "logical_source": logical_source,
                    },
                )
                executed_ws_req = workspace_file_reader.resolve(authored_ws_req)
                admission_digest = _binding_digest(
                    actor_id=actor_context.actor_id,
                    coordinate=public_coordinate,
                    source_id=source.source_id,
                )
                derived_req_digest = typed_digest(
                    Sha256Value,
                    "cruxible-source-workspace-read-request-v1",
                    {"request": executed_ws_req.model_dump(mode="json")},
                ).tagged
                ws_read = workspace_file_reader.read(
                    executed_ws_req,
                    run_id=f"SRC-{source.source_id}",
                    admission_binding_digest=admission_digest,
                    occurrence_path=f"source:{source.source_id}",
                    policy_coordinate=public_coordinate,
                    resolved_max_bytes=effective_max_bytes,
                    derived_request_digest=derived_req_digest,
                    read_at=evaluation_time,
                )
            except ValidationError as exc:
                raise TriggerCaptureRefused(
                    "trigger_capture_invalid",
                    f"Workspace Source {source_id!r} request is invalid: {exc}",
                ) from exc
            except WorkspaceFileReadRefused as exc:
                raise TriggerCaptureRefused(
                    "trigger_capture_over_budget"
                    if exc.path_class == "size_budget"
                    else "trigger_capture_unavailable",
                    f"Workspace Source {source_id!r} read failed: {exc} ({exc.path_class})",
                ) from exc
            assert isinstance(ws_read.provider_input, Mapping)
            raw_b64 = ws_read.provider_input.get("bytes")
            assert isinstance(raw_b64, str)
            raw = base64.b64decode(raw_b64, validate=True)
            if len(raw) > effective_max_bytes:
                raise TriggerCaptureRefused(
                    "trigger_capture_over_budget",
                    f"Workspace Source {source_id!r} ({len(raw)} bytes) exceeds effective budget "
                    f"({effective_max_bytes} bytes).",
                )
            bodies = instance.body_store()
            if pending_bodies is None:
                body_digest = bodies.store(raw).digest
            else:
                body_digest = bodies.digest_bytes(raw).tagged
            if (
                body_digest != ws_read.receipt.bytes_digest
                or len(raw) != ws_read.receipt.byte_length
            ):
                raise TriggerCaptureRefused(
                    "trigger_capture_invalid",
                    f"Workspace Source {source_id!r} CAS digest did not match read receipt.",
                )
            envelope, cap_digest = _build_source_capture_envelope(
                instance,
                source=source,
                src_digest=src_digest,
                contract=contract,
                contract_digest=contract_pin.artifact_digest,
                logical_source=logical_source,
                body_digest=body_digest,
                byte_length=len(raw),
                observed_at=evaluation_time,
                coordinate=public_coordinate,
                actor_id=actor_context.actor_id,
                coord_type=coord_type,
                sel_type=sel_type,
                replayability=replayability,
                extra_coordinate={
                    "workspace_root": source.spec.root,
                    "workspace_path": source.spec.path,
                    "workspace": executed_ws_req.workspace,
                    "workspace_binding_digest": ws_read.receipt.workspace_binding_digest,
                    "relative_path": ws_read.receipt.relative_path,
                },
                persist=pending_bodies is None,
            )
            failure = capture_selection_failure(rule, envelope, evaluation_time=evaluation_time)
            if failure is not None:
                raise TriggerCaptureRefused(
                    "trigger_capture_stale"
                    if failure == ACQUISITION_STALE
                    else "trigger_capture_forbidden",
                    f"Workspace Source {source_id!r} observation is stale or forbidden by rule "
                    f"({failure}).",
                )
            if pending_bodies is not None:
                # Commit the freshly read workspace bytes and envelope inside the
                # admission reachability lock right before admission_bound appends.
                # Key by (input_name, digest) so freshly read workspace bytes only
                # satisfy this input and never exempt another input sharing the digest.
                pending_bodies[(output_key, body_digest)] = raw
                pending_bodies[(output_key, cap_digest)] = render_capture_envelope(envelope)
            bound_materials.append(
                LandedCaptureRunMaterialV1(
                    input=LandedCaptureRunInputV1(
                        input_name=output_key,
                        capture_digest=cap_digest,
                        capture_contract_digest=contract_pin.artifact_digest,
                        landing_cursor=f"source-workspace:{source.source_id}:{src_digest}",
                    ),
                    material=ProcedureCaptureMaterialV1(
                        capture_digest=cap_digest,
                        capture_contract_digest=contract_pin.artifact_digest,
                        envelope=envelope,
                        value={capture_field: cap_digest},
                        epistemic_grade=contract.epistemic_grade,
                        provenance_grade=capture_provenance_grade(contract),
                    ),
                )
            )
        else:
            assert isinstance(source.spec, RemoteSourceSpec)
            expected_origin = _uri_origin(source.spec.uri)
            if rule.origins is not None and expected_origin not in rule.origins:
                raise TriggerCaptureRefused(
                    "trigger_capture_forbidden",
                    f"Governed remote Source {source_id!r} origin {expected_origin!r} is outside "
                    f"permitted origins {rule.origins!r}.",
                )
            found_rec = _latest_source_capture_record(
                instance,
                source_id=source.source_id,
                logical_source=logical_source,
                contract_identity_qualified=contract.identity.qualified,
                contract_digest=contract_pin.artifact_digest,
                evaluation_time=evaluation_time,
                can_read_restricted=can_read_restricted,
            )
            if found_rec is None:
                raise TriggerCaptureRefused(
                    "trigger_capture_unavailable",
                    f"No admitted observation exists for governed remote Source {source_id!r} "
                    f"(logical_source={logical_source!r}, contract={contract.identity.name!r}); "
                    "admit one via cx.admit_source_capture(...) first.",
                )
            stored_rec, raw_cap_digest = found_rec
            if not isinstance(raw_cap_digest, str) or not raw_cap_digest:
                raise TriggerCaptureRefused(
                    "trigger_capture_invalid",
                    f"Latest observation record for remote Source {source_id!r} names no Capture.",
                )
            remote_envelope = _read_verified_source_capture(
                instance,
                cap_digest=raw_cap_digest,
                effective_max_bytes=effective_max_bytes,
                actor_context=actor_context,
                can_read_restricted=can_read_restricted,
                source_id=source.source_id,
            )
            if remote_envelope.observed_at > evaluation_time:
                raise TriggerCaptureRefused(
                    "trigger_capture_not_yet_observed",
                    f"Remote Source {source_id!r} observation is stamped in the future.",
                    retryable=True,
                )
            _verify_remote_envelope_origin(
                remote_envelope, source_id=source_id, expected_origin=expected_origin
            )
            failure = capture_selection_failure(
                rule, remote_envelope, evaluation_time=evaluation_time
            )
            if failure is not None:
                raise TriggerCaptureRefused(
                    "trigger_capture_stale"
                    if failure == ACQUISITION_STALE
                    else "trigger_capture_forbidden",
                    f"Remote Source {source_id!r} observation age exceeds max_age; "
                    f"admit a fresh observation for Source:{source_id}."
                    if failure == ACQUISITION_STALE
                    else (
                        f"Acquisition rule forbids remote Source {source_id!r} "
                        f"observation ({failure})."
                    ),
                )
            exact = instance.accepted_capture_contract_version(
                stored_rec.record.accepted_coordinate, remote_envelope.capture_contract_digest
            )
            if exact is None or exact.contract.identity != contract.identity:
                raise TriggerCaptureRefused(
                    "trigger_capture_invalid",
                    f"Observation {raw_cap_digest} does not match CaptureContract "
                    f"{contract.identity.name!r}.",
                )
            contracts[exact.artifact_digest] = exact.contract
            bound_materials.append(
                LandedCaptureRunMaterialV1(
                    input=LandedCaptureRunInputV1(
                        input_name=output_key,
                        capture_digest=raw_cap_digest,
                        capture_contract_digest=remote_envelope.capture_contract_digest,
                        landing_cursor=f"source-remote:{source.source_id}:{stored_rec.record_digest}",
                    ),
                    material=ProcedureCaptureMaterialV1(
                        capture_digest=raw_cap_digest,
                        capture_contract_digest=remote_envelope.capture_contract_digest,
                        envelope=remote_envelope,
                        value={capture_field: raw_cap_digest},
                        epistemic_grade=exact.contract.epistemic_grade,
                        provenance_grade=capture_provenance_grade(exact.contract),
                    ),
                )
            )
    return tuple(bound_materials)


def _has_admitted_source_record(
    instance: PlaybillInstance,
    *,
    source_id: str,
    cap_digest: str,
    can_read_restricted: bool,
) -> bool:
    """Confirm in O(1) that a v1 source Capture was durably admitted via source admission."""

    from cruxible_core.service.procedures.procedure_runs import _journal, _stream

    del can_read_restricted  # index projects non-restricted journal metadata once
    journal, _ = _journal(instance)
    stream = _stream(instance)
    return journal.index.has_source_capture(
        stream,
        bodies=instance.body_store(),
        source_id=source_id,
        capture_digest=cap_digest,
    )


def _admit_one_direct_capture(
    instance: PlaybillInstance,
    *,
    input_name: str,
    field_name: str,
    digest: object,
    kind: str,
    coordinate: AcceptedProjectionCoordinate,
    public_coordinate: AcceptedCoordinate,
    contracts: MutableMapping[str, CaptureContractAny],
    evaluation_time: datetime,
    max_bytes: int,
    actor_context: GovernedActorContext,
    can_read_restricted: bool,
    rule: AcquisitionRule | None = None,
) -> LandedCaptureRunMaterialV1:
    if not isinstance(digest, str) or not digest.startswith("sha256:"):
        raise TriggerCaptureRefused(
            "trigger_capture_invalid",
            f"Input Capture field {field_name!r} must be a sha256 Capture digest.",
        )
    bodies = instance.body_store()
    access = BodyAccessContext(
        principal_id=actor_context.actor_id,
        can_read_body=True,
        can_read_restricted=can_read_restricted,
    )
    try:
        peeked = parse_capture_envelope(bodies.read(digest, access=access))
    except (CasError, CruxibleError, OSError, ValueError) as exc:
        raise TriggerCaptureRefused(
            "trigger_capture_unavailable",
            f"Input Capture {digest} for field {field_name!r} is unavailable or unverified: {exc}",
        ) from exc

    envelope: CaptureEnvelopeAny
    if isinstance(peeked, CaptureEnvelope) and not isinstance(
        peeked.production_evidence, SourceAdmissionCaptureEvidence
    ):
        read = service_read_playbill_capture(
            instance,
            request=CaptureReadRequest(
                capture_digest=digest,
                at=public_coordinate,
                max_bytes=max_bytes,
            ),
            access=access,
        )
        material = read.material
        if material is not None and "resource_budget_exceeded" in material.coverage.reason_codes:
            raise TriggerCaptureRefused(
                "trigger_capture_over_budget",
                f"Input Capture {field_name!r} exceeds max_bytes={max_bytes}.",
            )
        if (
            read.status != "verified"
            or read.envelope is None
            or material is None
            or material.status != "verified"
            or material.material_kind != "bytes"
        ):
            raise TriggerCaptureRefused(
                "trigger_capture_unavailable",
                f"Input Capture {digest} for field {field_name!r} is unavailable or unverified.",
            )
        envelope = read.envelope
    else:
        run_id = peeked.run_coordinate.run_id
        if not run_id.startswith("source:"):
            raise TriggerCaptureRefused(
                "trigger_capture_forbidden",
                f"Input Capture {digest} for field {field_name!r} lacks daemon admission proof.",
            )
        src_id = run_id.removeprefix("source:")
        try:
            _resolve_live_source(instance, src_id, coordinate=coordinate)
        except RequestRefusedError as exc:
            raise TriggerCaptureRefused("trigger_capture_unavailable", str(exc)) from exc
        if not _has_admitted_source_record(
            instance,
            source_id=src_id,
            cap_digest=digest,
            can_read_restricted=can_read_restricted,
        ):
            raise TriggerCaptureRefused(
                "trigger_capture_forbidden",
                f"Input Capture {digest} for field {field_name!r} has no admitted Source record.",
            )
        envelope = _read_verified_source_capture(
            instance,
            cap_digest=digest,
            effective_max_bytes=max_bytes,
            actor_context=actor_context,
            can_read_restricted=can_read_restricted,
            source_id=src_id,
        )

    if not isinstance(envelope.source, ExternalSourceReference):
        raise TriggerCaptureRefused(
            "trigger_capture_invalid",
            f"Input Capture {digest} for field {field_name!r} is not an external observation.",
        )
    exact = instance.accepted_capture_contract_version(
        public_coordinate, envelope.capture_contract_digest
    )
    if exact is None or (kind != "*" and exact.contract.identity.name != kind):
        raise TriggerCaptureRefused(
            "trigger_capture_invalid",
            f"Input Capture {digest} for field {field_name!r} does not match "
            f"CaptureContract {kind!r}.",
        )
    if capture_retention_policy(exact.contract).body_retention == "never_materialize":
        raise TriggerCaptureRefused(
            "trigger_capture_forbidden",
            f"CaptureContract {exact.contract.identity.name!r} forbids materialization.",
        )
    if exact.contract.epistemic_grade == "derived":
        raise TriggerCaptureRefused(
            "trigger_capture_forbidden",
            f"CaptureContract {exact.contract.identity.name!r} is derived; direct capture inputs "
            "must reference observed external Captures.",
        )
    if capture_body_access(exact.contract) != "open" and not can_read_restricted:
        raise TriggerCaptureRefused(
            "trigger_capture_forbidden",
            f"CaptureContract {exact.contract.identity.name!r} requires restricted body access.",
        )
    effective_max_bytes = min(max_bytes, exact.contract.selection_budget.max_bytes)
    if (
        envelope.commitment.byte_length is not None
        and envelope.commitment.byte_length > effective_max_bytes
    ):
        raise TriggerCaptureRefused(
            "trigger_capture_over_budget",
            f"Input Capture {field_name!r} exceeds CaptureContract "
            f"max_bytes={effective_max_bytes}.",
        )
    if envelope.observed_at > evaluation_time:
        raise TriggerCaptureRefused(
            "trigger_capture_not_yet_observed",
            f"Input Capture {digest} observation timestamp is in the future.",
            retryable=True,
        )
    if rule is not None:
        if rule.origins is not None:
            _verify_envelope_allowed_origins(
                envelope,
                label=f"direct input {field_name!r}",
                permitted_origins=rule.origins,
            )
        direct_failure = capture_selection_failure(rule, envelope, evaluation_time=evaluation_time)
        if direct_failure is not None:
            raise TriggerCaptureRefused(
                "trigger_capture_stale"
                if direct_failure == ACQUISITION_STALE
                else "trigger_capture_forbidden",
                f"Input Capture {field_name!r} age exceeds max_age; supply a fresh Capture."
                if direct_failure == ACQUISITION_STALE
                else f"Acquisition rule forbids input Capture {field_name!r} ({direct_failure}).",
            )
    contracts[exact.artifact_digest] = exact.contract
    return LandedCaptureRunMaterialV1(
        input=LandedCaptureRunInputV1(
            input_name=input_name,
            capture_digest=digest,
            capture_contract_digest=envelope.capture_contract_digest,
            landing_cursor=f"direct-input:{field_name}:{digest}",
        ),
        material=ProcedureCaptureMaterialV1(
            capture_digest=digest,
            capture_contract_digest=envelope.capture_contract_digest,
            envelope=envelope,
            value={"capture": digest},
            epistemic_grade=exact.contract.epistemic_grade,
            provenance_grade=capture_provenance_grade(exact.contract),
        ),
    )


def bind_direct_input_captures(
    instance: PlaybillInstance,
    *,
    in_contract: Contract,
    invocation_input: object,
    coordinate: AcceptedProjectionCoordinate,
    contracts: MutableMapping[str, CaptureContractAny],
    evaluation_time: datetime,
    max_bytes: int,
    actor_context: GovernedActorContext,
    can_read_restricted: bool = True,
    procedure: AcceptedProcedure | None = None,
    rules: Mapping[str, AcquisitionRule] | None = None,
) -> tuple[LandedCaptureRunMaterialV1, ...]:
    """Admit top-level ``capture<K>`` digests supplied in ``Procedure.input`` for direct runs."""

    if not isinstance(invocation_input, Mapping):
        return ()
    slots = _capture_input_fields(in_contract)
    if not slots:
        return ()
    direct_rules = direct_source_rules(procedure) if procedure is not None else {}
    public_coordinate = AcceptedCoordinate.from_internal(coordinate)
    bound: list[LandedCaptureRunMaterialV1] = []
    for field_name, (kind, listed) in sorted(slots.items()):
        value = invocation_input.get(field_name)
        if value is None:
            continue
        field_rule_meta = direct_rules.get(field_name)
        if listed:
            if not isinstance(value, list | tuple):
                raise TriggerCaptureRefused(
                    "trigger_capture_invalid",
                    f"Input Capture list field {field_name!r} must be a list of Capture digests.",
                )
            for idx, member in enumerate(value):
                input_name = f"proc-input.{field_name}.{idx}"
                eff_rule = (
                    _effective_binding_rule(rules, input_name, field_rule_meta or {})
                    if (field_rule_meta or (rules is not None and input_name in rules))
                    else None
                )
                bound.append(
                    _admit_one_direct_capture(
                        instance,
                        input_name=input_name,
                        field_name=field_name,
                        digest=member,
                        kind=kind,
                        coordinate=coordinate,
                        public_coordinate=public_coordinate,
                        contracts=contracts,
                        evaluation_time=evaluation_time,
                        max_bytes=max_bytes,
                        actor_context=actor_context,
                        can_read_restricted=can_read_restricted,
                        rule=eff_rule,
                    )
                )
        else:
            input_name = f"proc-input.{field_name}"
            eff_rule = (
                _effective_binding_rule(rules, input_name, field_rule_meta or {})
                if (field_rule_meta or (rules is not None and input_name in rules))
                else None
            )
            bound.append(
                _admit_one_direct_capture(
                    instance,
                    input_name=input_name,
                    field_name=field_name,
                    digest=value,
                    kind=kind,
                    coordinate=coordinate,
                    public_coordinate=public_coordinate,
                    contracts=contracts,
                    evaluation_time=evaluation_time,
                    max_bytes=max_bytes,
                    actor_context=actor_context,
                    can_read_restricted=can_read_restricted,
                    rule=eff_rule,
                )
            )
    return tuple(bound)


__all__ = [
    "bind_direct_input_captures",
    "bind_governed_source_captures",
    "direct_source_rules",
    "governed_source_bindings",
    "service_admit_source_capture",
]
