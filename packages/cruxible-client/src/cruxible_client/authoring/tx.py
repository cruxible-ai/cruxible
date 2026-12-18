"""Atomic transaction context manager (``cx.tx``) and plain-value typed reads.

``with cx.tx(because=...) as tx:`` batches schema definitions (``tx.schema``),
typed full puts (``tx.put``), typed partial patches (``tx.update``), retirements
(``tx.retire``), citation rebinds (``tx.rebind``), dynamic escape hatches
(``tx.put_raw`` / ``tx.update_raw``), and deterministic pipeline registrations or
successions (``tx.stage``) into a single atomic proposal evaluated under one
approval policy.
"""

from __future__ import annotations

import secrets
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, fields, replace
from typing import TYPE_CHECKING, Any, Literal, TypeVar, cast, overload

from cruxible_client.authoring.cite import CiteInput, resolve_evidence_arg
from cruxible_client.authoring.resolved_output import (
    ResolvedAuthoringAction,
    ResolvedAuthoringDefinition,
    ResolvedAuthoringMap,
    ResolvedClaimType,
    ResolvedLine,
    ResolvedProcedure,
    ResolvedProcedureMandate,
    ResolvedProvider,
    ResolvedSubjectKind,
    _infer_claim_type_review_attribution,
    _subject_kind_from_payload,
    compute_claim_type_policy_deltas,
    hydrate_accepted_pipeline_resolved,
)
from cruxible_client.authoring.schema import (
    _UNSET,
    Ref,
    SchemaDefinitionError,
    Subject,
    SubjectFieldInfo,
    SubjectPatch,
    _claim_type_content_digest,
    _ClearType,
    _coerce_field_value,
    _kind_name,
    _KindSelector,
    _model_field,
    _PredicateSelector,
    _ref_predicate,
    _UnsetType,
    compile_subject_schema,
    from_wire_claim_value,
    normalize_subject_ref,
    to_wire_claim_value,
)
from cruxible_client.authoring.sdk_types import CaptureRef, ClaimRef, SubjectRef
from cruxible_client.authoring.write_evidence import rebind_evidence
from cruxible_client.contracts.claim_reads import MAX_CLAIM_READ_BATCH, ClaimReadBatchRequest
from cruxible_client.contracts.claim_types import ClaimType
from cruxible_client.contracts.errors import (
    CruxibleError,
    ReadRefusalError,
    WriteRefusalError,
)
from cruxible_client.contracts.get_reads import GetCoordinate
from cruxible_client.contracts.orient import OrientSubjectKind
from cruxible_client.contracts.projection import AcceptedCoordinate
from cruxible_client.contracts.write import (
    REBIND_TARGET_REPAIR,
    AboutChange,
    AddChange,
    CaptureEvidence,
    Change,
    CreateChange,
    CreatedSubject,
    CreateKeyPart,
    Evidence,
    FileEvidence,
    RebindChange,
    RepinChange,
    RetireChange,
    SectionEvidence,
    SetChange,
    SlotRef,
    SnapshotEvidence,
    SubjectTarget,
    WriteAccept,
    WriteDefinitionInput,
    WriteOutcome,
    WriteRetireReason,
    WriteRole,
    WriteSourceRegistration,
    WriteWarning,
    write_accept,
)

if TYPE_CHECKING:  # pragma: no cover - typing only
    from pathlib import Path

    from cruxible_client.authoring.claim_type_migrations import AffectedClaimDisposition
    from cruxible_client.authoring.pipeline_staging import LineGrantPreview
    from cruxible_client.authoring.schema import ClaimPolicy
    from cruxible_client.authoring.sdk import ClaimView, Cruxible
    from cruxible_client.contracts.authoring.models import MandateScopeAuthoring
    from cruxible_client.contracts.claim_type_structure import ClaimRole
    from cruxible_client.contracts.claims import ClaimRetirementReason
    from cruxible_client.contracts.shapes import FieldType
    from cruxible_client.contracts.subject_kinds import SubjectKind

S = TypeVar("S", bound=Subject)
TxStatus = Literal["accepted", "proposed", "would_accept", "would_await_approval", "unchanged"]


class TxRefusalError(WriteRefusalError):
    """Consistent typed exception raised whenever a ``cx.tx`` transaction refuses.

    Carries exact ``error_code``, ``field_path``, ``change``, ``repair_line``,
    ``candidates``, and ``outcome`` so refusals never return silently.
    """

    @property
    def code(self) -> str:
        """Canonical ``cruxible.<family>.<name>`` refusal code."""
        return self.error_code

    @property
    def message(self) -> str:
        """Human-readable refusal detail."""
        if self.outcome is not None and self.outcome.refusal is not None:
            return str(self.outcome.refusal.message)
        return self.detail

    @property
    def repair(self) -> str | None:
        """One-line actionable repair when supplied by the daemon."""
        return self.repair_line


@dataclass(frozen=True)
class TxReceipt:
    """Compact summary produced when a ``with cx.tx(...) as tx:`` block commits."""

    status: TxStatus
    coordinate: AcceptedCoordinate | GetCoordinate | None = None
    proposal_id: str | None = None
    definitions: int = 0
    subjects: tuple[str, ...] = ()
    claims_written: int = 0
    claims_retired: int = 0
    claims_rebound: int = 0
    claims_repinned: int = 0
    pipelines: tuple[str, ...] = ()
    warnings: tuple[WriteWarning, ...] = ()
    retained_citations_omitted: int = 0
    outcome: WriteOutcome | None = None
    resolved: ResolvedAuthoringMap = field(default_factory=ResolvedAuthoringMap)
    affected_claims: tuple[AffectedClaimDisposition, ...] = ()
    grants: tuple[LineGrantPreview, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        """Return the full receipt as JSON-compatible values."""
        return self.model_dump()

    def model_dump(self, *, mode: Literal["json", "python"] = "json") -> dict[str, Any]:
        """Dump nested wire models and immutable resolved definitions by value."""
        from pydantic import TypeAdapter

        payload = {item.name: getattr(self, item.name) for item in fields(self)}
        payload["resolved"] = self.resolved.to_dict()
        return cast(dict[str, Any], TypeAdapter(dict[str, Any]).dump_python(payload, mode=mode))

    @property
    def accepted_coordinate(self) -> AcceptedCoordinate | None:
        """Full accepted coordinate for an accepted transaction, else ``None``."""
        if self.status != "accepted":
            return None
        if self.outcome is not None and self.outcome.accepted_coordinate is not None:
            return self.outcome.accepted_coordinate
        if isinstance(self.coordinate, AcceptedCoordinate):
            return self.coordinate
        return None

    def summary(self) -> str:
        """Render a concise one-line human-readable receipt summary."""
        parts = [f"status={self.status}"]
        if self.coordinate is not None:
            git_oid = self.coordinate.git_oid[:12]
            gen = getattr(self.coordinate, "generation", None)
            parts.append(f"gen={gen}@{git_oid}" if gen is not None else f"at={git_oid}")
        if self.proposal_id is not None:
            parts.append(f"proposal={self.proposal_id}")
        if self.definitions:
            parts.append(f"definitions={self.definitions}")
        if self.subjects:
            parts.append(f"subjects={len(self.subjects)}")
        if self.claims_written:
            parts.append(f"claims={self.claims_written}")
        if self.claims_retired:
            parts.append(f"retired={self.claims_retired}")
        if self.claims_rebound:
            parts.append(f"rebound={self.claims_rebound}")
        if self.claims_repinned:
            parts.append(f"repinned={self.claims_repinned}")
        if self.pipelines:
            parts.append(f"pipelines={','.join(self.pipelines)}")
        if self.affected_claims:
            parts.append(f"affected_claims={len(self.affected_claims)}")
        if self.warnings or self.retained_citations_omitted:
            total_w = len(self.warnings) + self.retained_citations_omitted
            parts.append(f"warnings={total_w}")
        return "TxReceipt(" + " ".join(parts) + ")"

    def __str__(self) -> str:
        return self.summary()


def _assert_ref_owned(ref_obj: Ref[Any], *, owner_tx_id: str | None) -> None:
    """Reject unresolved pending ``Ref`` values created by another transaction."""
    if ref_obj._pending_key is None and ref_obj._target is None:
        return
    if owner_tx_id is None or ref_obj._owner_tx_id != owner_tx_id:
        raise ValueError(
            f"pending Ref {ref_obj!r} belongs to another or uncommitted transaction; "
            "commit that transaction first before referencing it here."
        )


def _assert_refs_owned_in_value(value: Any, *, owner_tx_id: str) -> None:
    if isinstance(value, Ref):
        _assert_ref_owned(value, owner_tx_id=owner_tx_id)
    elif isinstance(value, list):
        for item in value:
            _assert_refs_owned_in_value(item, owner_tx_id=owner_tx_id)


def _normalize_based_on(
    value: Any,
    *,
    pending_refs: Mapping[str, CreatedSubject],
    created_labels: Mapping[tuple[str, str], str] | None = None,
    active_labels: Collection[str] = (),
    owner_tx_id: str | None = None,
) -> tuple[Any, ...] | None:
    if value is None:
        return None
    labels = created_labels or {}
    items = (
        (value,)
        if isinstance(value, (str, Ref, Subject))
        or (
            isinstance(value, tuple)
            and len(value) == 2
            and isinstance(value[0], (Ref, Subject))
            and not isinstance(value[1], (Ref, Subject))
        )
        or not isinstance(value, Iterable)
        else tuple(value)
    )
    out: list[Any] = []
    for item in items:
        if (
            isinstance(item, tuple)
            and len(item) == 2
            and isinstance(item[0], (Ref, Subject))
            and isinstance(item[1], str)
        ):
            target_obj, field_name = item
            ref_obj = target_obj.ref if isinstance(target_obj, Subject) else target_obj
            _assert_ref_owned(ref_obj, owner_tx_id=owner_tx_id)
            field_name = _ref_predicate(ref_obj, field_name)
            if (
                ref_obj._target is not None
                and isinstance(ref_obj._target, CreatedSubject)
                and ref_obj._target.created in active_labels
            ):
                out.append(f"{ref_obj._target.created}#{field_name}")
            elif ref_obj._pending_key is not None and ref_obj._pending_key in pending_refs:
                out.append(f"{pending_refs[ref_obj._pending_key].created}#{field_name}")
            elif (ref_obj.kind, ref_obj.id) in labels:
                out.append(f"{labels[(ref_obj.kind, ref_obj.id)]}#{field_name}")
            else:
                out.append(f"{ref_obj.canonical}#{field_name}")
        elif isinstance(item, tuple) and len(item) == 2 and isinstance(item[0], (Ref, Subject)):
            raise TypeError(f"based_on slot field name must be a str, got {type(item[1]).__name__}")
        elif isinstance(item, Subject):
            raise ValueError(
                "based_on needs a Claim id or (Subject, field) slot, "
                f"not bare {type(item).__name__} instance"
            )
        elif isinstance(item, Ref):
            _assert_ref_owned(item, owner_tx_id=owner_tx_id)
            if item._pending_key is not None and item._pending_key in pending_refs:
                raise ValueError(
                    "based_on needs a Claim id or 'kind/id#field' slot, "
                    f"not bare pending Ref {item!r}"
                )
            out.append(item.canonical)
        elif isinstance(item, str):
            out.append(item)
        elif hasattr(item, "claim") and isinstance(item.claim, str):
            out.append(item.claim)
        else:
            out.append(item)
    return tuple(out)


def _bare_subject_id(kind: str, subject_id: str | Ref[Any]) -> str:
    if isinstance(subject_id, Ref):
        if subject_id.kind != kind:
            raise TypeError(f"expected Ref[{kind}], got {subject_id!r}")
        return subject_id.id
    text = subject_id.strip()
    if text.startswith("@"):
        text = text[1:]
    if text.startswith("Subject:"):
        text = text[len("Subject:") :]
    if "/" in text:
        parsed_kind, parsed_id = normalize_subject_ref(text)
        if parsed_kind != kind:
            raise ValueError(f"expected subject of kind {kind!r}, got {subject_id!r}")
        return parsed_id
    if not text:
        raise ValueError(f"subject id for kind {kind!r} must not be empty")
    return text


def _claim_view_from_record(record: Any) -> ClaimView:
    from cruxible_client.authoring.sdk import Cruxible

    return Cruxible._typed_claim_view(record)  # noqa: SLF001


def _fetch_live_claims_for_subjects(
    cx: Cruxible,
    subject_paths: Sequence[str],
    *,
    at: AcceptedCoordinate | str | None = None,
    evaluation_time: Any = None,
    predicates: tuple[str, ...] = (),
) -> tuple[dict[str, list[ClaimView]], AcceptedCoordinate | None]:
    by_subject: dict[str, list[ClaimView]] = {path: [] for path in subject_paths}
    if not subject_paths:
        return by_subject, None
    resolved_coord: AcceptedCoordinate | None = None
    # Chunk subject_paths by MAX_CLAIM_READ_BATCH so large listings never exceed the contract bound.
    for start in range(0, len(subject_paths), MAX_CLAIM_READ_BATCH):
        chunk = tuple(subject_paths[start : start + MAX_CLAIM_READ_BATCH])
        cursor: str | None = None
        chunk_at: AcceptedCoordinate | str | None = resolved_coord or at
        while True:
            result = cx._client.read_claim_batch(
                cx._instance_id,
                request=ClaimReadBatchRequest(
                    at=chunk_at,
                    subject_paths=chunk,
                    predicates=predicates,
                    include_retired=False,
                    limit=MAX_CLAIM_READ_BATCH,
                    cursor=cursor,
                    evaluation_time=evaluation_time,
                ),
            )
            if resolved_coord is None:
                resolved_coord = result.coordinate
                chunk_at = result.coordinate
            for rec in result.claims:
                view = _claim_view_from_record(rec)
                by_subject.setdefault(view.subject, []).append(view)
            if not result.truncated or result.cursor is None:
                break
            cursor = result.cursor
    return by_subject, resolved_coord


def _build_subject_instance(
    model: type[S],
    *,
    subject_id: str,
    claim_views: Sequence[ClaimView],
    coordinate: AcceptedCoordinate | None,
) -> S:
    fields = model.subject_fields()
    by_predicate: dict[str, SubjectFieldInfo] = {info.predicate: info for info in fields.values()}
    default_key_pred = (
        f"{model.subject_kind()}.id" if not model.minted and not model.key_fields() else None
    )
    grouped: dict[str, list[ClaimView]] = {}
    default_key_claims: list[ClaimView] = []
    for view in claim_views:
        if view.lifecycle_state != "live":
            continue
        if default_key_pred is not None and view.predicate == default_key_pred:
            default_key_claims.append(view)
            continue
        info = by_predicate.get(view.predicate)
        if info is None:
            continue
        grouped.setdefault(info.name, []).append(view)

    values: dict[str, Any] = {}
    claims_by_field: dict[str, tuple[ClaimView, ...]] = {}
    conflicts_by_field: dict[str, tuple[ClaimView, ...]] = {}

    for name, info in fields.items():
        items = tuple(sorted(grouped.get(name, ()), key=lambda v: v.claim_id))
        if items:
            claims_by_field[name] = items
        if info.cardinality == "many":
            decoded = [
                from_wire_claim_value(info, item.value)
                for item in items
                if item.object_kind != "none"
            ]
            values[name] = decoded
        elif len(items) == 1:
            item = items[0]
            values[name] = (
                None if item.object_kind == "none" else from_wire_claim_value(info, item.value)
            )
        elif len(items) >= 2:
            conflicts_by_field[name] = items
        elif info.optional:
            values[name] = None
        elif info.has_default:
            values[name] = info.make_default()

    default_key: Any = None
    default_key_conflict: tuple[ClaimView, ...] = ()
    if default_key_claims:
        ordered_key_claims = tuple(sorted(default_key_claims, key=lambda v: v.claim_id))
        if len(ordered_key_claims) == 1:
            item = ordered_key_claims[0]
            if item.object_kind != "none":
                default_key = item.value
        else:
            default_key_conflict = ordered_key_claims

    return model._from_read(
        subject_id=subject_id,
        values=values,
        claims_by_field=claims_by_field,
        conflicts_by_field=conflicts_by_field,
        coordinate=coordinate,
        default_key=default_key,
        default_key_conflict=default_key_conflict,
    )


def _resolve_read_at(
    cx: Cruxible,
    at: Any,
) -> AcceptedCoordinate | str | None:
    if at is None:
        return cx._read_at(None)
    if isinstance(at, AcceptedCoordinate):
        return at
    if isinstance(at, GetCoordinate):
        got = cx._client.head(cx._instance_id)
        if got.coordinate.git_oid.startswith(at.git_oid):
            return got.coordinate
        return at.git_oid
    if (
        hasattr(at, "git_oid")
        and hasattr(at, "semantic_root")
        and hasattr(at, "generation_root")
        and hasattr(at, "compiler_digest")
    ):
        from cruxible_client.authoring.sdk import _api_coordinate

        return _api_coordinate(at)
    return str(at)


def _resolve_full_coordinate_for_prefix(
    cx: Cruxible,
    at: AcceptedCoordinate | str | None,
    *,
    sample_ref: str,
) -> AcceptedCoordinate | str | None:
    if not isinstance(at, str) or len(at) >= 40:
        return at
    from cruxible_client.contracts.get_reads import GetBatchRequest

    batch = cx._client.get_batch(
        cx._instance_id,
        request=GetBatchRequest(refs=(sample_ref,), detail="summary", at=at, surface="sdk"),
    )
    return batch.coordinate


def read_subject(
    cx: Cruxible,
    model: type[S],
    subject_id: str | Ref[S],
    *,
    at: AcceptedCoordinate | GetCoordinate | str | None = None,
) -> S:
    """Read one typed ``Subject`` instance with plain values and opt-in provenance."""
    kind = model.subject_kind()
    sid = _bare_subject_id(kind, subject_id)
    path = f"subjects/{kind}/{sid}.json"
    read_at = _resolve_read_at(cx, at)
    if isinstance(read_at, str) and len(read_at) < 40:
        read_at = _resolve_full_coordinate_for_prefix(cx, read_at, sample_ref=f"{kind}/{sid}")
    claims_map, coord = _fetch_live_claims_for_subjects(cx, (path,), at=read_at)
    views = claims_map.get(path, [])
    if not views:
        # Confirm the Subject exists (raises crisp ref_not_found refusal when missing)
        # and re-fetch live claims if a short/alias ID resolved to a canonical ID.
        card = cx.get(f"{kind}/{sid}", at=at)
        canonical_ref = getattr(card, "ref", None)
        resolved_sid: str | None = None
        if canonical_ref is not None and hasattr(canonical_ref, "id"):
            resolved_sid = _bare_subject_id(kind, str(canonical_ref.id))
        elif canonical_ref is not None and hasattr(canonical_ref, "address"):
            resolved_sid = _bare_subject_id(kind, str(canonical_ref.address))
        elif isinstance(getattr(card, "identity", None), str) and card.identity:
            resolved_sid = _bare_subject_id(kind, card.identity)
        if resolved_sid is not None and resolved_sid != sid:
            sid = resolved_sid
            canonical_path = f"subjects/{kind}/{sid}.json"
            card_coord = getattr(card, "coordinate", None)
            refetch_at = _resolve_read_at(cx, card_coord) if card_coord is not None else read_at
            claims_map, coord = _fetch_live_claims_for_subjects(
                cx, (canonical_path,), at=refetch_at
            )
            views = claims_map.get(canonical_path, [])
    return _build_subject_instance(model, subject_id=sid, claim_views=views, coordinate=coord)


LIST_MAX_LIMIT = 5000


def _paginate_kind_subject_ids(
    cx: Cruxible,
    kind: str,
    *,
    filters: list[dict[str, Any]] | None,
    limit: int,
    at: AcceptedCoordinate | GetCoordinate | str | None,
    include_retired: bool,
) -> tuple[list[str], Any, Any]:
    """Auto-paginate ``cx.query(kind)`` up to ``limit`` (capped at ``LIST_MAX_LIMIT``)."""
    from cruxible_client.contracts.compact_query import QUERY_MAX_LIMIT

    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1 or limit > LIST_MAX_LIMIT:
        raise ValueError(f"cx.list() limit must be between 1 and {LIST_MAX_LIMIT}, got {limit!r}")

    query_kwargs: dict[str, Any] = {"limit": min(limit, QUERY_MAX_LIMIT)}
    if filters:
        query_kwargs["where"] = filters
    if at is not None:
        query_kwargs["at"] = at
    if include_retired:
        query_kwargs["status"] = ("live", "retired")

    first_page = cx.query(kind, **query_kwargs)
    subject_ids: list[str] = []
    seen: set[str] = set()
    for page in first_page.pages():
        for row in page.rows:
            raw_sid = row.get("subject_id") or row.get("subject") or row.get("id")
            if not isinstance(raw_sid, str) or not raw_sid:
                continue
            sid = _bare_subject_id(kind, raw_sid) if "/" in raw_sid else raw_sid
            if sid not in seen:
                seen.add(sid)
                subject_ids.append(sid)
                if len(subject_ids) >= limit:
                    break
        if len(subject_ids) >= limit:
            break

    receipt = getattr(first_page, "receipt", None)
    if receipt is None:
        page_obj = getattr(first_page, "page", None)
        receipt = getattr(page_obj, "receipt", None)
    read_at: Any = (
        getattr(receipt, "coordinate", None)
        if receipt is not None
        else getattr(first_page, "coordinate", None)
    )
    read_eval_time = getattr(receipt, "evaluation_time", None) if receipt is not None else None
    if subject_ids and not isinstance(read_at, AcceptedCoordinate):
        read_at = _resolve_read_at(cx, at)
        if isinstance(read_at, str) and len(read_at) < 40:
            read_at = _resolve_full_coordinate_for_prefix(
                cx, read_at, sample_ref=f"{kind}/{subject_ids[0]}"
            )
    return subject_ids, read_at, read_eval_time


def list_subjects(
    cx: Cruxible,
    model: type[S],
    *,
    where: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
    limit: int = 100,
    at: AcceptedCoordinate | GetCoordinate | str | None = None,
    include_retired: bool = False,
) -> list[S]:
    """List typed ``Subject`` instances with auto-pagination up to 5000 + batched claim reads."""
    kind = model.subject_kind()
    filters: list[dict[str, Any]] | None = None
    if isinstance(where, Mapping):
        fields = model.subject_fields()
        filters = []
        for key, raw_val in where.items():
            field_name = fields[key].predicate if key in fields else key
            val = raw_val.canonical if isinstance(raw_val, Ref) else raw_val
            filters.append({"field": field_name, "eq": val})
    elif where is not None:
        filters = [dict(item) for item in where]

    subject_ids, read_at, read_eval_time = _paginate_kind_subject_ids(
        cx,
        kind,
        filters=filters,
        limit=limit,
        at=at,
        include_retired=include_retired,
    )
    if not subject_ids:
        return []
    paths = [f"subjects/{kind}/{sid}.json" for sid in subject_ids]
    claims_map, coord = _fetch_live_claims_for_subjects(
        cx, paths, at=read_at, evaluation_time=read_eval_time
    )
    return [
        _build_subject_instance(
            model,
            subject_id=sid,
            claim_views=claims_map.get(f"subjects/{kind}/{sid}.json", ()),
            coordinate=coord,
        )
        for sid in subject_ids
    ]


def list_kind_rows(
    cx: Cruxible,
    kind: str,
    *,
    where: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
    limit: int = 100,
    at: AcceptedCoordinate | GetCoordinate | str | None = None,
    include_retired: bool = False,
) -> list[dict[str, Any]]:
    """List hydrated ``dict[str, Any]`` rows for a string SubjectKind (auto-paginating to 5000)."""
    clean_kind = kind.removeprefix("SubjectKind:").strip()
    if not clean_kind:
        raise ValueError("cx.list() requires a non-empty SubjectKind name")
    filters: list[dict[str, Any]] | None = None
    if isinstance(where, Mapping):
        filters = []
        for key, raw_val in where.items():
            val = raw_val.canonical if isinstance(raw_val, Ref) else raw_val
            filters.append({"field": key, "eq": val})
    elif where is not None:
        filters = [dict(item) for item in where]

    subject_ids, read_at, read_eval_time = _paginate_kind_subject_ids(
        cx,
        clean_kind,
        filters=filters,
        limit=limit,
        at=at,
        include_retired=include_retired,
    )
    if not subject_ids:
        return []
    paths = [f"subjects/{clean_kind}/{sid}.json" for sid in subject_ids]
    claims_map, coord = _fetch_live_claims_for_subjects(
        cx, paths, at=read_at, evaluation_time=read_eval_time
    )
    prefix = f"{clean_kind}."
    orient_at: AcceptedCoordinate | str | None = (
        coord
        if coord is not None
        else (
            read_at
            if isinstance(read_at, (AcceptedCoordinate, str)) or read_at is None
            else getattr(read_at, "git_oid", None)
        )
    )
    field_defaults: dict[str, Literal["one", "many"]] = {}
    predicate_cardinality: dict[str, Literal["one", "many"]] = {}
    orient_page = cx._client.orient(
        cx._instance_id,
        kind=clean_kind,
        at=orient_at,
        surface="sdk",
    )
    if orient_page.kind_detail is not None:
        for pred_info in orient_page.kind_detail.predicates:
            predicate_cardinality[pred_info.predicate] = pred_info.cardinality
            field_defaults[pred_info.predicate.removeprefix(prefix)] = pred_info.cardinality
    rows: list[dict[str, Any]] = []
    for sid in subject_ids:
        views = claims_map.get(f"subjects/{clean_kind}/{sid}.json", ())
        grouped: dict[str, list[ClaimView]] = {}
        field_predicates: dict[str, str] = {}
        for view in views:
            if view.lifecycle_state != "live":
                continue
            field_name = (
                view.predicate.removeprefix(prefix)
                if view.predicate.startswith(prefix)
                else view.predicate
            )
            grouped.setdefault(field_name, []).append(view)
            field_predicates.setdefault(field_name, view.predicate)
        row: dict[str, Any] = {"subject_id": sid}
        for field_name, field_cardinality in field_defaults.items():
            row.setdefault(field_name, [] if field_cardinality == "many" else None)
        for field_name in sorted(grouped):
            items = sorted(grouped[field_name], key=lambda v: v.claim_id)
            non_null = [item.value for item in items if item.object_kind != "none"]
            cardinality = predicate_cardinality.get(field_predicates[field_name])
            if cardinality == "many" or field_defaults.get(field_name) == "many":
                row[field_name] = non_null
            elif len(items) == 1:
                if non_null:
                    row[field_name] = non_null[0]
            elif non_null:
                row[field_name] = non_null
        rows.append(row)
    return rows


class Tx:
    """Atomic single-proposal transaction context manager returned by ``cx.tx(...)``."""

    def __init__(
        self,
        cx: Cruxible,
        *,
        because: str,
        dry_run: bool = False,
        accept: WriteAccept | bool = "if_allowed",
        at: Any = None,
        _default_at: bool = False,
    ) -> None:
        if not because or not because.strip():
            raise ValueError("tx(because=...) requires a non-empty rationale string")
        self._cx = cx
        self._because = because
        self._dry_run = dry_run
        self._accept: WriteAccept = write_accept(accept)
        self._at = at
        self._observed_clear_at: AcceptedCoordinate | None = None
        # The default write coordinate is an optimistic concurrency guard.
        # Only explicit pins also select the revision to read for reconciliation.
        self._default_at = _default_at
        self._reconcile_head_at: AcceptedCoordinate | None = None
        self._auto_input_capture_contracts: dict[str, str] = {}
        self._definitions: list[WriteDefinitionInput] = []
        self._changes: list[Change] = []
        self._docs: list[Any] = []
        self._sources: list[WriteSourceRegistration] = []
        self._pipelines: list[str] = []
        self._staged_pipelines: list[tuple[Any, AcceptedCoordinate]] = []
        self._grant_previews: list[LineGrantPreview] = []
        self._active_tx_token: Any = None
        self._lines_to_enable: list[str] = []
        self._tx_id = secrets.token_hex(8)
        self._label_counter = 0
        self._active_labels: set[str] = set()
        self._created_labels: dict[tuple[str, str], str] = {}
        # A slug is a convenience for note links, never proof that a raw key
        # identifies a particular Subject for updates. None denotes a collision.
        self._note_slugs: dict[tuple[str, str], str | None] = {}
        self._created_key_labels: dict[tuple[str, str, type[Any], Any], str] = {}
        self._existing_label_targets: dict[str, str] = {}
        self._freshly_created: set[tuple[str, str]] = set()
        self._pending_refs: dict[str, CreatedSubject] = {}
        self._minted_ref_objects: list[tuple[str, Ref[Any]]] = []
        self._declared_kinds: dict[str, OrientSubjectKind] = {}
        self._accepted_kinds: dict[str, OrientSubjectKind | None] = {}
        self._accepted_subject_kinds: dict[str, SubjectKind | None] = {}
        self._staged_subject_kinds: dict[str, SubjectKind] = {}
        self._accepted_claim_types: dict[str, ClaimType | None] = {}
        self._staged_claim_types: dict[str, ClaimType] = {}
        self._schema_owned_def_keys: set[tuple[str, str]] = set()
        self._explicit_def_keys: dict[tuple[str, str], WriteDefinitionInput] = {}
        self._schema_base_coordinate: AcceptedCoordinate | None = None
        self._resolved: ResolvedAuthoringMap = ResolvedAuthoringMap()
        self._affected_claims: list[AffectedClaimDisposition] = []
        self._existing_claims_cache: dict[str, list[ClaimView]] = {}
        self._closed = False
        self._aborted = False
        self.receipt: TxReceipt | None = None

    def __enter__(self) -> Tx:
        from cruxible_client.authoring.pipeline_staging import push_active_tx_definitions

        self._active_tx_token = push_active_tx_definitions(lambda: tuple(self._definitions))
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: Any,
    ) -> Literal[False]:
        from cruxible_client.authoring.pipeline_staging import reset_active_tx_definitions

        try:
            if exc_type is not None:
                self._closed = True
                self._aborted = True
                return False
            self.commit()
            return False
        finally:
            if self._active_tx_token is not None:
                reset_active_tx_definitions(self._active_tx_token)
                self._active_tx_token = None

    def _ensure_open(self) -> None:
        if self._closed:
            raise RuntimeError("transaction is already closed")

    def _ensure_claim_because(self) -> None:
        from cruxible_client.contracts.shapes import CLAIM_RATIONALE_MAX, claim_rationale_problems
        from cruxible_client.contracts.write import RATIONALE_INVALID

        problems = claim_rationale_problems(self._because)
        if problems:
            trimmed_len = len(self._because.strip())
            repair = (
                f"Shorten because= to one line of at most {CLAIM_RATIONALE_MAX} characters "
                "(put longer reasoning in a linked tx.note(...) or workspace Markdown file)."
            )
            raise TxRefusalError(
                RATIONALE_INVALID,
                f"because= is {trimmed_len} character(s) and must be one line of at most "
                f"{CLAIM_RATIONALE_MAX} characters ({' and '.join(problems)}).",
                repair_line=repair,
                field_path="because",
            )

    def _restore_mutation_snapshot(
        self,
        start_len: int,
        *,
        docs_len: int | None = None,
        minted_len: int | None = None,
        active_labels_snapshot: set[str] | None = None,
        created_snapshot: dict[tuple[str, str], str] | None = None,
        created_key_snapshot: dict[tuple[str, str, type[Any], Any], str] | None = None,
        existing_label_snapshot: dict[str, str] | None = None,
        freshly_snapshot: set[tuple[str, str]] | None = None,
        pending_snapshot: dict[str, CreatedSubject] | None = None,
        label_counter: int | None = None,
    ) -> None:
        del self._changes[start_len:]
        if docs_len is not None:
            del self._docs[docs_len:]
        if minted_len is not None:
            del self._minted_ref_objects[minted_len:]
        if active_labels_snapshot is not None:
            self._active_labels = active_labels_snapshot
        if created_snapshot is not None:
            self._created_labels = created_snapshot
        if created_key_snapshot is not None:
            self._created_key_labels = created_key_snapshot
        if existing_label_snapshot is not None:
            self._existing_label_targets = existing_label_snapshot
        if freshly_snapshot is not None:
            self._freshly_created = freshly_snapshot
        if pending_snapshot is not None:
            self._pending_refs = pending_snapshot
        if label_counter is not None:
            self._label_counter = label_counter

    def _ensure_claim_because_for_new_changes(
        self,
        start_len: int,
        *,
        docs_len: int | None = None,
        minted_len: int | None = None,
        active_labels_snapshot: set[str] | None = None,
        created_snapshot: dict[tuple[str, str], str] | None = None,
        created_key_snapshot: dict[tuple[str, str, type[Any], Any], str] | None = None,
        existing_label_snapshot: dict[str, str] | None = None,
        freshly_snapshot: set[tuple[str, str]] | None = None,
        pending_snapshot: dict[str, CreatedSubject] | None = None,
        label_counter: int | None = None,
    ) -> None:
        if any(not isinstance(ch, RetireChange | AboutChange) for ch in self._changes[start_len:]):
            try:
                self._ensure_claim_because()
            except TxRefusalError:
                self._restore_mutation_snapshot(
                    start_len,
                    docs_len=docs_len,
                    minted_len=minted_len,
                    active_labels_snapshot=active_labels_snapshot,
                    created_snapshot=created_snapshot,
                    created_key_snapshot=created_key_snapshot,
                    existing_label_snapshot=existing_label_snapshot,
                    freshly_snapshot=freshly_snapshot,
                    pending_snapshot=pending_snapshot,
                    label_counter=label_counter,
                )
                raise

    def _next_label(self, prefix: str) -> str:
        self._label_counter += 1
        clean = (
            "".join(
                ch.lower() if ch.isascii() and (ch.isalnum() or ch == "_") else "_" for ch in prefix
            ).strip("_")[:48]
            or "s"
        )
        label = f"tx_{clean}_{self._label_counter}"
        self._active_labels.add(label)
        return label

    def _lookup_accepted_kind(self, kind: str) -> OrientSubjectKind | None:
        return self._load_accepted_kinds((kind,)).get(kind)

    def _schema_read_at(self) -> AcceptedCoordinate | str | None:
        if self._schema_base_coordinate is not None:
            return self._schema_base_coordinate
        if self._cx._pinned:
            if self._at == "head":
                raise self._cx._pinned_conflict_error("head", source="request")
            expected, _ = self._cx._resolve_read_selector(self._at, source="request")
            return expected
        if self._default_at and self._reconcile_head_at is not None:
            return self._reconcile_head_at
        if self._at is not None and self._at != "head":
            return _resolve_read_at(self._cx, self._at)
        if self._staged_pipelines:
            return self._staged_pipelines[0][1]
        if self._observed_clear_at is not None:
            return self._observed_clear_at
        if self._reconcile_head_at is not None:
            return self._reconcile_head_at
        return None

    def _record_schema_coordinate(self, coordinate: AcceptedCoordinate | None) -> None:
        if coordinate is None:
            return
        if self._schema_base_coordinate is None:
            self._schema_base_coordinate = coordinate
            return
        if coordinate.git_oid != self._schema_base_coordinate.git_oid:
            raise TxRefusalError(
                "cruxible.write.slot_changed",
                (
                    "Schema batch read resolved at coordinate "
                    f"{coordinate.git_oid[:12]}, which disagrees with pinned schema "
                    f"coordinate {self._schema_base_coordinate.git_oid[:12]}."
                ),
                repair_line="Refresh and rebuild the transaction at the current head.",
            )

    def _load_accepted_kinds(self, wanted_kinds: Iterable[str]) -> dict[str, OrientSubjectKind]:
        from cruxible_client.contracts.get_reads import GET_BATCH_MAX_REFS, GetBatchRequest
        from cruxible_client.contracts.subject_kinds import SubjectKind

        ordered = list(dict.fromkeys(wanted_kinds))
        uncached = [kind for kind in ordered if kind not in self._accepted_kinds]
        for start in range(0, len(uncached), GET_BATCH_MAX_REFS):
            chunk = uncached[start : start + GET_BATCH_MAX_REFS]
            chunk_set = set(chunk)
            batch = self._cx._client.get_batch(
                self._cx._instance_id,
                request=GetBatchRequest(
                    refs=tuple(f"SubjectKind:{kind}" for kind in chunk),
                    detail="proof",
                    at=self._schema_read_at(),
                    surface="sdk",
                    subject_suggestions=False,
                    allow_missing=True,
                ),
            )
            self._record_schema_coordinate(batch.coordinate)
            for got in batch.results:
                proof = got.proof
                if isinstance(proof, Mapping) and isinstance(proof.get("envelope"), Mapping):
                    sk = SubjectKind.model_validate(proof["envelope"])
                    name = sk.identity.name
                    if name in chunk_set:
                        self._accepted_subject_kinds[name] = sk
                        rule = sk.identity_rule
                        self._accepted_kinds[name] = OrientSubjectKind(
                            kind=name,
                            rule="minted" if rule.rule == "minted" else "keys",
                            keys=tuple(getattr(rule, "keys", ()) or ()),
                        )
            for kind in chunk:
                self._accepted_kinds.setdefault(kind, None)
                self._accepted_subject_kinds.setdefault(kind, None)
        return {
            kind: info for kind in ordered if (info := self._accepted_kinds.get(kind)) is not None
        }

    def _load_accepted_claim_types(self, wanted_predicates: Iterable[str]) -> dict[str, ClaimType]:
        from cruxible_client.contracts.get_reads import GET_BATCH_MAX_REFS, GetBatchRequest

        uncached = [
            pred
            for pred in sorted(set(wanted_predicates))
            if pred not in self._accepted_claim_types
        ]
        for start in range(0, len(uncached), GET_BATCH_MAX_REFS):
            chunk = uncached[start : start + GET_BATCH_MAX_REFS]
            chunk_set = set(chunk)
            batch = self._cx._client.get_batch(
                self._cx._instance_id,
                request=GetBatchRequest(
                    refs=tuple(f"ClaimType:{pred}" for pred in chunk),
                    detail="proof",
                    at=self._schema_read_at(),
                    surface="sdk",
                    subject_suggestions=False,
                    allow_missing=True,
                ),
            )
            self._record_schema_coordinate(batch.coordinate)
            for got in batch.results:
                proof = got.proof
                if isinstance(proof, Mapping) and isinstance(proof.get("envelope"), Mapping):
                    ct = ClaimType.model_validate(proof["envelope"])
                    if ct.predicate in chunk_set:
                        self._accepted_claim_types[ct.predicate] = ct
            for pred in chunk:
                self._accepted_claim_types.setdefault(pred, None)
        return {k: v for k, v in self._accepted_claim_types.items() if v is not None}

    def _kind_info(self, kind: str) -> OrientSubjectKind | None:
        if kind in self._declared_kinds:
            return self._declared_kinds[kind]
        return self._lookup_accepted_kind(kind)

    def _resolve_evidence(self, cite_arg: Any) -> Evidence | tuple[Evidence, ...] | None:
        from cruxible_client.authoring.section_evidence import AuthoredSection

        if cite_arg is None:
            return None
        if isinstance(cite_arg, AuthoredSection):
            if cite_arg.operation not in self._docs:
                self._docs.append(cite_arg.operation)
            return cite_arg.citation
        if isinstance(cite_arg, Sequence) and not isinstance(cite_arg, (str, bytes)):
            items: list[CiteInput] = []
            for item in cite_arg:
                if isinstance(item, AuthoredSection):
                    if item.operation not in self._docs:
                        self._docs.append(item.operation)
                    items.append(item.citation)
                else:
                    items.append(item)
            return resolve_evidence_arg(items, workspace=self._cx._workspace_root)
        return resolve_evidence_arg(cite_arg, workspace=self._cx._workspace_root)

    def _reconcile_read_at(self) -> AcceptedCoordinate | str | None:
        # Once schema reads have pinned a generation (e.g. tx.schema() or tx.put()),
        # every reconciliation read honors that same coordinate so one transaction
        # never mixes schema from generation A with claims from generation B.
        if self._schema_base_coordinate is not None:
            return self._schema_base_coordinate
        if self._cx._pinned:
            if self._at == "head":
                raise self._cx._pinned_conflict_error("head", source="request")
            expected, _ = self._cx._resolve_read_selector(self._at, source="request")
            return expected
        unpinned = self._at is None or self._at == "head"
        explicit_pin = not unpinned and not self._default_at
        if explicit_pin:
            return _resolve_read_at(self._cx, self._at)
        if self._staged_pipelines:
            return self._staged_pipelines[0][1]
        if unpinned:
            return self._observed_clear_at or self._reconcile_head_at
        return self._reconcile_head_at

    def _record_reconcile_coordinate(self, coord: AcceptedCoordinate | None) -> None:
        if coord is None or self._reconcile_head_at is not None or self._cx._pinned:
            return
        unpinned = self._at is None or self._at == "head"
        explicit_pin = not unpinned and not self._default_at
        if not explicit_pin and self._schema_base_coordinate is None:
            self._reconcile_head_at = coord

    def _existing_claims(self, kind: str, sid: str) -> list[ClaimView]:
        path = f"subjects/{kind}/{sid}.json"
        if path in self._existing_claims_cache:
            return self._existing_claims_cache[path]
        if (kind, sid) in self._freshly_created:
            return []
        if kind in self._declared_kinds and self._accepted_kinds.get(kind) is None:
            return []
        read_at = self._reconcile_read_at()
        if isinstance(read_at, str) and len(read_at) < 40:
            read_at = _resolve_full_coordinate_for_prefix(
                self._cx, read_at, sample_ref=f"{kind}/{sid}"
            )
        try:
            claims_map, fetched_coord = _fetch_live_claims_for_subjects(
                self._cx, (path,), at=read_at
            )
        except ReadRefusalError as err:
            if err.error_code in {
                "cruxible.read.ref_not_found",
                "cruxible.write.subject_not_found",
                "cruxible.query.unknown_kind",
            }:
                self._existing_claims_cache[path] = []
                return []
            raise TxRefusalError(
                err.error_code,
                str(err),
                candidates=err.candidates,
                repair_line=err.repair_line,
                field_path="subject",
            ) from err
        self._record_reconcile_coordinate(fetched_coord)
        rows = claims_map.get(path, [])
        self._existing_claims_cache[path] = rows
        return rows

    def _resolve_subject_refs_at(
        self,
        refs: Sequence[tuple[str, str]],
        *,
        at: AcceptedCoordinate | str | None,
        field_path: str = "subject",
    ) -> tuple[dict[tuple[str, str], str], set[tuple[str, str]], AcceptedCoordinate | None]:
        """Resolve ``(kind, raw_id)`` pairs once at one pinned coordinate via ``get_batch``.

        Uses the daemon's shared Subject reference precedence (exact live ID,
        live alias, live single key, exact retired ID) with ``subject_suggestions=False``
        so misses never scan the instance. Ambiguous key or alias targets refuse
        atomically as ``TxRefusalError`` before any changes are staged.
        """
        from cruxible_client.contracts.get_reads import GET_BATCH_MAX_REFS, GetBatchRequest

        unique = list(dict.fromkeys(refs))
        if not unique:
            return {}, set(), None
        resolved: dict[tuple[str, str], str] = {}
        missing: set[tuple[str, str]] = set()
        pinned: AcceptedCoordinate | None = None
        read_at: AcceptedCoordinate | str | None = _resolve_read_at(self._cx, at)
        for start in range(0, len(unique), GET_BATCH_MAX_REFS):
            chunk = unique[start : start + GET_BATCH_MAX_REFS]
            req_refs = tuple(f"Subject:{k}/{raw_id}" for k, raw_id in chunk)
            try:
                batch = self._cx._client.get_batch(
                    self._cx._instance_id,
                    request=GetBatchRequest(
                        refs=req_refs,
                        detail="summary",
                        at=pinned or read_at,
                        surface="sdk",
                        subject_suggestions=False,
                        allow_missing=True,
                    ),
                )
            except ReadRefusalError as err:
                raise TxRefusalError(
                    err.error_code,
                    str(err),
                    candidates=err.candidates,
                    repair_line=err.repair_line,
                    field_path=field_path,
                ) from err
            if pinned is None:
                pinned = batch.coordinate
            missing_refs = set(batch.missing)
            present_pairs: list[tuple[str, str]] = []
            for pair, wire_ref in zip(chunk, req_refs, strict=True):
                if wire_ref in missing_refs:
                    missing.add(pair)
                else:
                    present_pairs.append(pair)
            for (req_kind, raw_id), got in zip(present_pairs, batch.results, strict=True):
                resolved[(req_kind, raw_id)] = _bare_subject_id(req_kind, got.ref)
        return resolved, missing, pinned

    def _resolve_existing_subject_id(
        self,
        kind: str,
        resolved_sid: str | None,
        key_parts: Sequence[CreateKeyPart],
    ) -> str | None:
        """Resolve an existing accepted Subject ID for ``tx.put()`` slot reconciliation."""
        if key_parts:
            if kind in self._declared_kinds and self._accepted_kinds.get(kind) is None:
                return None
            filters: list[dict[str, Any]] = []
            for kp in key_parts:
                val: Any = kp.value
                if isinstance(val, CreatedSubject):
                    existing_ref = self._existing_label_targets.get(val.created)
                    if existing_ref is None:
                        return None
                    val = existing_ref
                filters.append({"field": kp.predicate, "eq": val})
            read_at = self._reconcile_read_at()
            try:
                result = self._cx.query(kind, where=filters, limit=2, at=read_at)
            except ReadRefusalError as err:
                if err.error_code in {
                    "cruxible.query.unknown_kind",
                    "cruxible.query.unknown_field",
                    "cruxible.query.unknown_member",
                    "cruxible.query.unknown_ref",
                }:
                    return None
                raise TxRefusalError(
                    err.error_code,
                    str(err),
                    candidates=err.candidates,
                    repair_line=err.repair_line,
                    field_path="subject",
                ) from err
            self._record_reconcile_coordinate(result.page.receipt.coordinate)
            matched: list[str] = []
            for row in result.rows:
                raw_sid = row.get("subject_id") or row.get("subject") or row.get("id")
                if not isinstance(raw_sid, str) or not raw_sid:
                    continue
                sid = _bare_subject_id(kind, raw_sid) if "/" in raw_sid else raw_sid
                if sid not in matched:
                    matched.append(sid)
            if len(matched) == 1 and (kind, matched[0]) not in self._freshly_created:
                return matched[0]
            return None
        if resolved_sid is not None:
            if (kind, resolved_sid) in self._freshly_created:
                return None
            if self._existing_claims(kind, resolved_sid):
                return resolved_sid
            return None
        return None

    @staticmethod
    def _schema_def_key(member: WriteDefinitionInput) -> tuple[str, str] | None:
        from cruxible_client.contracts.authoring.inputs import (
            ClaimTypeInput,
            ClaimTypeSuccessionInput,
            SubjectKindInput,
        )

        if isinstance(member, SubjectKindInput):
            return ("subject_kind", member.name)
        if isinstance(member, ClaimTypeInput):
            return ("claim_type", member.claim_type.predicate)
        if isinstance(member, ClaimTypeSuccessionInput):
            return ("claim_type", member.successor.predicate)
        return None

    def _upsert_schema_definition(
        self, member: WriteDefinitionInput, *, from_schema: bool = True
    ) -> None:
        key = self._schema_def_key(member)
        if key is None:
            self._definitions.append(member)
            return
        if not from_schema:
            self._explicit_def_keys[key] = member
            if key in self._schema_owned_def_keys:
                for idx, existing in enumerate(self._definitions):
                    if self._schema_def_key(existing) == key:
                        self._definitions[idx] = member
                        self._schema_owned_def_keys.discard(key)
                        return
            self._definitions.append(member)
            return
        if key in self._explicit_def_keys:
            return
        for idx, existing in enumerate(self._definitions):
            if self._schema_def_key(existing) == key:
                self._definitions[idx] = member
                return
        self._schema_owned_def_keys.add(key)
        self._definitions.append(member)

    def _remove_schema_definition(self, key: tuple[str, str]) -> None:
        if key not in self._schema_owned_def_keys:
            return
        self._schema_owned_def_keys.discard(key)
        self._definitions = [d for d in self._definitions if self._schema_def_key(d) != key]

    def schema(self, *models: type[Subject]) -> Tx:
        """Register or evolve ``SubjectKind`` and ``ClaimType`` definitions in this proposal."""
        from cruxible_client.contracts.artifacts import ArtifactLifecycle
        from cruxible_client.contracts.authoring.inputs import (
            ClaimTypeInput,
            ClaimTypeSuccessionInput,
            lower_authoring_input,
        )
        from cruxible_client.contracts.authoring.models import SubjectKindAuthoringPayload
        from cruxible_client.contracts.claim_types import claim_type_digest

        self._ensure_open()
        if not models:
            return self
        namespace = {m.__name__: m for m in models if isinstance(m, type)}
        wanted_kinds: list[str] = []
        wanted_preds: list[str] = []
        for model in models:
            if not (
                isinstance(model, type) and issubclass(model, Subject) and model is not Subject
            ):
                raise SchemaDefinitionError(
                    f"tx.schema() expects Subject subclasses, got {model!r}"
                )
            kind_name = model.subject_kind()
            wanted_kinds.append(kind_name)
            fields = model.subject_fields(localns=namespace)
            wanted_preds.extend(info.predicate for info in fields.values())
            if not model.minted and not model.key_fields():
                wanted_preds.append(f"{kind_name}.id")

        accepted_orient = self._load_accepted_kinds(wanted_kinds)
        accepted_cts = self._load_accepted_claim_types(wanted_preds)

        existing_kinds: dict[str, Any] = dict(accepted_orient)
        existing_kinds.update(self._declared_kinds)
        existing_cts: dict[str, ClaimType] = dict(accepted_cts)
        existing_cts.update(self._staged_claim_types)

        compilation = compile_subject_schema(
            models,
            existing_kinds=existing_kinds,
            existing_claim_types=existing_cts,
            localns=namespace,
        )
        resolved_entries: list[ResolvedAuthoringDefinition] = []

        for sk_comp in compilation.subject_kinds:
            kind_name = sk_comp.kind_name
            sk_key = ("subject_kind", kind_name)
            orig_sk = self._accepted_subject_kinds.get(kind_name)
            prev_res_sk = self._resolved.get_subject_kind(kind_name)
            if sk_key in self._explicit_def_keys:
                staged_sk = self._staged_subject_kinds.get(kind_name)
                if sk_comp.member is not None:
                    lowered_sk = lower_authoring_input(sk_comp.member)
                    assert isinstance(lowered_sk, SubjectKindAuthoringPayload)
                    cand_sk = _subject_kind_from_payload(lowered_sk)
                    if (
                        staged_sk is None
                        or staged_sk.lifecycle.state == "retired"
                        or cand_sk.identity_rule != staged_sk.identity_rule
                        or cand_sk.description != staged_sk.description
                    ):
                        raise SchemaDefinitionError(
                            f"SubjectKind {kind_name!r} is explicitly staged via "
                            "add_definitions() and cannot be overwritten with a conflicting "
                            "tx.schema() declaration."
                        )
                if prev_res_sk is not None:
                    resolved_entries.append(prev_res_sk)
                elif staged_sk is not None:
                    explicit_sk_action: ResolvedAuthoringAction = (
                        "retired"
                        if staged_sk.lifecycle.state == "retired"
                        else ("created" if orig_sk is None else "revised")
                    )
                    resolved_entries.append(
                        ResolvedSubjectKind(
                            artifact=staged_sk,
                            action=explicit_sk_action,
                            attribution=sk_comp.attribution,
                            base_coordinate=self._schema_base_coordinate,
                            predecessor=orig_sk,
                        )
                    )
                continue
            if sk_comp.member is not None:
                self._upsert_schema_definition(sk_comp.member)
                self._declared_kinds[kind_name] = OrientSubjectKind(
                    kind=kind_name,
                    rule="minted" if sk_comp.member.minted else "keys",
                    keys=tuple(sk_comp.member.keys),
                )
                lowered_sk = lower_authoring_input(sk_comp.member)
                assert isinstance(lowered_sk, SubjectKindAuthoringPayload)
                sk_art = _subject_kind_from_payload(lowered_sk)
                self._staged_subject_kinds[kind_name] = sk_art
                sk_action: ResolvedAuthoringAction = "created" if orig_sk is None else "revised"
                resolved_entries.append(
                    ResolvedSubjectKind(
                        artifact=sk_art,
                        action=sk_action,
                        attribution=sk_comp.attribution,
                        base_coordinate=self._schema_base_coordinate,
                        predecessor=orig_sk,
                    )
                )
            elif prev_res_sk is not None and prev_res_sk.action in ("created", "revised"):
                # Preserve a SubjectKind already created or revised earlier in this tx.
                resolved_entries.append(prev_res_sk)
            elif orig_sk is not None:
                self._staged_subject_kinds.setdefault(kind_name, orig_sk)
                resolved_entries.append(
                    ResolvedSubjectKind(
                        artifact=orig_sk,
                        action="unchanged",
                        attribution=sk_comp.attribution,
                        base_coordinate=self._schema_base_coordinate,
                        predecessor=orig_sk,
                    )
                )

        for ct_comp in compilation.claim_types:
            pred = ct_comp.predicate
            ct_key = ("claim_type", pred)
            orig_ct = self._accepted_claim_types.get(pred)
            prev_res_ct = self._resolved.get_claim_type(pred)
            if ct_key in self._explicit_def_keys:
                staged_ct = self._staged_claim_types.get(pred)
                if staged_ct is not None and _claim_type_content_digest(
                    ct_comp.claim_type
                ) != _claim_type_content_digest(staged_ct):
                    if staged_ct.lifecycle.state == "retired":
                        raise SchemaDefinitionError(
                            f"ClaimType {pred!r} is explicitly staged for retirement via "
                            "add_definitions() and cannot be edited by tx.schema()."
                        )
                    raise SchemaDefinitionError(
                        f"ClaimType {pred!r} is explicitly staged via add_definitions() "
                        "and cannot be overwritten with a conflicting tx.schema() edit."
                    )
                if prev_res_ct is not None:
                    resolved_entries.append(prev_res_ct)
                elif staged_ct is not None:
                    explicit_ct_action: ResolvedAuthoringAction = (
                        "retired"
                        if staged_ct.lifecycle.state == "retired"
                        else ("created" if orig_ct is None else "revised")
                    )
                    resolved_entries.append(
                        ResolvedClaimType(
                            claim_type=staged_ct,
                            action=explicit_ct_action,
                            attribution=ct_comp.attribution,
                            base_coordinate=self._schema_base_coordinate,
                            predecessor=orig_ct,
                            policy_deltas=compute_claim_type_policy_deltas(orig_ct, staged_ct),
                        )
                    )
                continue
            ct_attr = dict(ct_comp.attribution)
            if "contracts" not in ct_attr and "evidence_admission_policy" in ct_attr:
                ct_attr["contracts"] = ct_attr["evidence_admission_policy"]
            if prev_res_ct is not None:
                merged_attr = dict(prev_res_ct.attribution)
                for k, origin in ct_attr.items():
                    if origin == "explicit" or k not in merged_attr:
                        merged_attr[k] = origin
            else:
                merged_attr = ct_attr

            if orig_ct is None:
                final_ct = ct_comp.claim_type.model_copy(update={"lifecycle": ArtifactLifecycle()})
                self._upsert_schema_definition(
                    ClaimTypeInput(kind="claim_type", claim_type=final_ct)
                )
                self._staged_claim_types[pred] = final_ct
                resolved_entries.append(
                    ResolvedClaimType(
                        claim_type=final_ct,
                        action="created",
                        attribution=merged_attr,
                        base_coordinate=self._schema_base_coordinate,
                        predecessor=None,
                        policy_deltas=(),
                    )
                )
            else:
                final_ct = ct_comp.claim_type.model_copy(
                    update={
                        "lifecycle": ArtifactLifecycle(
                            predecessor_digest=claim_type_digest(orig_ct).tagged
                        )
                    }
                )
                if _claim_type_content_digest(final_ct) != _claim_type_content_digest(orig_ct):
                    self._upsert_schema_definition(
                        ClaimTypeSuccessionInput(
                            kind="claim_type_succession",
                            successor=final_ct,
                            carry_all=True,
                        )
                    )
                    self._staged_claim_types[pred] = final_ct
                    deltas = compute_claim_type_policy_deltas(orig_ct, final_ct)
                    resolved_entries.append(
                        ResolvedClaimType(
                            claim_type=final_ct,
                            action="revised",
                            attribution=merged_attr,
                            base_coordinate=self._schema_base_coordinate,
                            predecessor=orig_ct,
                            policy_deltas=deltas,
                        )
                    )
                else:
                    self._remove_schema_definition(("claim_type", pred))
                    self._staged_claim_types[pred] = orig_ct
                    resolved_entries.append(
                        ResolvedClaimType(
                            claim_type=orig_ct,
                            action="unchanged",
                            attribution=merged_attr,
                            base_coordinate=self._schema_base_coordinate,
                            predecessor=orig_ct,
                            policy_deltas=(),
                        )
                    )

        batch_resolved = ResolvedAuthoringMap(
            tuple(resolved_entries), base_coordinate=self._schema_base_coordinate
        )
        self._resolved = self._resolved.merge(batch_resolved)
        return self

    def _reconcile_definition_into_resolved(self, member: WriteDefinitionInput) -> None:
        from pydantic import ValidationError

        from cruxible_client.contracts.artifacts import ArtifactLifecycle
        from cruxible_client.contracts.authoring.inputs import (
            ClaimTypeInput,
            ClaimTypeSuccessionInput,
            SubjectKindInput,
            lower_authoring_input,
        )
        from cruxible_client.contracts.authoring.models import SubjectKindAuthoringPayload
        from cruxible_client.contracts.claim_type_inputs import (
            lower_claim_type_input_with_attribution,
        )
        from cruxible_client.contracts.claim_types import claim_type_path, render_claim_type
        from cruxible_client.contracts.errors import FormatError
        from cruxible_client.contracts.subject_kinds import subject_kind_digest

        if not isinstance(member, (SubjectKindInput, ClaimTypeInput, ClaimTypeSuccessionInput)):
            return
        try:
            self._reconcile_schema_definition_member(
                member,
                artifact_lifecycle_cls=ArtifactLifecycle,
                claim_type_input_cls=ClaimTypeInput,
                claim_type_succession_cls=ClaimTypeSuccessionInput,
                subject_kind_input_cls=SubjectKindInput,
                lower_authoring_input_fn=lower_authoring_input,
                sk_payload_cls=SubjectKindAuthoringPayload,
                lower_ct_fn=lower_claim_type_input_with_attribution,
                ct_path_fn=claim_type_path,
                render_ct_fn=render_claim_type,
                sk_digest_fn=subject_kind_digest,
            )
        except (CruxibleError, FormatError, ValidationError, ValueError):
            # Malformed definitions still flow through to the daemon for canonical refusal.
            return

    def _reconcile_schema_definition_member(
        self,
        member: WriteDefinitionInput,
        *,
        artifact_lifecycle_cls: Any,
        claim_type_input_cls: Any,
        claim_type_succession_cls: Any,
        subject_kind_input_cls: Any,
        lower_authoring_input_fn: Any,
        sk_payload_cls: Any,
        lower_ct_fn: Any,
        ct_path_fn: Any,
        render_ct_fn: Any,
        sk_digest_fn: Any,
    ) -> None:
        if isinstance(member, subject_kind_input_cls):
            self._load_accepted_kinds((member.name,))
            orig_sk = self._accepted_subject_kinds.get(member.name)
            payload = lower_authoring_input_fn(member)
            assert isinstance(payload, sk_payload_cls)
            sk_art = _subject_kind_from_payload(payload)
            if orig_sk is not None and sk_art.lifecycle.predecessor_digest is None:
                sk_art = sk_art.model_copy(
                    update={
                        "lifecycle": artifact_lifecycle_cls(
                            state=sk_art.lifecycle.state,
                            predecessor_digest=sk_digest_fn(orig_sk).tagged,
                        )
                    }
                )
            self._declared_kinds[member.name] = OrientSubjectKind(
                kind=member.name,
                rule="minted" if member.minted else "keys",
                keys=tuple(member.keys),
            )
            self._staged_subject_kinds[member.name] = sk_art
            sk_action: ResolvedAuthoringAction = (
                "retired" if member.retire else ("created" if orig_sk is None else "revised")
            )
            if orig_sk is not None:
                from cruxible_client.contracts.claim_type_inputs import (
                    infer_subject_kind_baseline_attribution,
                )

                sk_attr = infer_subject_kind_baseline_attribution(orig_sk, sk_art)
            else:
                sk_attr = {
                    "kind": "explicit",
                    "identity_rule": "explicit",
                    "keys": "explicit" if member.keys else "defaulted",
                    "minted": "explicit" if member.minted else "defaulted",
                    "uniqueness": "explicit" if member.uniqueness is not None else "defaulted",
                    "description": "explicit" if member.description is not None else "defaulted",
                }
            entry: ResolvedAuthoringDefinition = ResolvedSubjectKind(
                artifact=sk_art,
                action=sk_action,
                attribution=sk_attr,
                base_coordinate=self._schema_base_coordinate,
                predecessor=orig_sk,
            )
            self._resolved = self._resolved.merge(
                ResolvedAuthoringMap((entry,), base_coordinate=self._schema_base_coordinate)
            )
            return

        if isinstance(member, (claim_type_input_cls, claim_type_succession_cls)):
            ct_or_rec = (
                member.claim_type if isinstance(member, claim_type_input_cls) else member.successor
            )
            pred = ct_or_rec.predicate
            self._load_accepted_claim_types((pred,))
            orig_ct = self._accepted_claim_types.get(pred)
            if isinstance(ct_or_rec, ClaimType):
                final_ct = ct_or_rec
                ct_action: ResolvedAuthoringAction = (
                    "retired"
                    if final_ct.lifecycle.state == "retired"
                    else (
                        "created"
                        if orig_ct is None
                        else (
                            "unchanged"
                            if _claim_type_content_digest(final_ct)
                            == _claim_type_content_digest(orig_ct)
                            else "revised"
                        )
                    )
                )
                ct_attr = _infer_claim_type_review_attribution(orig_ct, final_ct, action=ct_action)
            else:
                pred_tree = {} if orig_ct is None else {ct_path_fn(pred): render_ct_fn(orig_ct)}
                final_ct, raw_attr = lower_ct_fn(ct_or_rec, tree=pred_tree)
                ct_attr = dict(raw_attr)
                if "contracts" not in ct_attr and "evidence_admission_policy" in ct_attr:
                    ct_attr["contracts"] = ct_attr["evidence_admission_policy"]
                ct_action = (
                    "retired"
                    if final_ct.lifecycle.state == "retired"
                    else (
                        "created"
                        if orig_ct is None
                        else (
                            "unchanged"
                            if _claim_type_content_digest(final_ct)
                            == _claim_type_content_digest(orig_ct)
                            else "revised"
                        )
                    )
                )
            self._staged_claim_types[pred] = final_ct
            deltas = compute_claim_type_policy_deltas(orig_ct, final_ct)
            ct_entry: ResolvedAuthoringDefinition = ResolvedClaimType(
                claim_type=final_ct,
                action=ct_action,
                attribution=ct_attr,
                base_coordinate=self._schema_base_coordinate,
                predecessor=orig_ct,
                policy_deltas=deltas,
            )
            self._resolved = self._resolved.merge(
                ResolvedAuthoringMap((ct_entry,), base_coordinate=self._schema_base_coordinate)
            )

    def add_definitions(self, *members: WriteDefinitionInput) -> Tx:
        """Append canonical definition input members into this atomic transaction."""
        self._ensure_open()
        if self._auto_input_capture_contracts:
            from cruxible_client.authoring.pipeline import _reconcile_explicit_capture_contract

            for member in members:
                if not _reconcile_explicit_capture_contract(
                    self._definitions,
                    member,
                    auto_input_capture_contracts=self._auto_input_capture_contracts,
                ):
                    self._upsert_schema_definition(member, from_schema=False)
                    self._reconcile_definition_into_resolved(member)
        else:
            for member in members:
                self._upsert_schema_definition(member, from_schema=False)
                self._reconcile_definition_into_resolved(member)
        return self

    def _wire_value(
        self,
        info: SubjectFieldInfo,
        value: Any,
        *,
        resolved_refs: Mapping[tuple[str, str], str] | None = None,
    ) -> Any:
        if isinstance(value, Ref):
            _assert_ref_owned(value, owner_tx_id=self._tx_id)
            if (
                value._target is not None
                and isinstance(value._target, CreatedSubject)
                and value._target.created in self._active_labels
            ):
                return value._target
            if value._pending_key is not None and value._pending_key in self._pending_refs:
                return self._pending_refs[value._pending_key]
            created_label = self._created_labels.get((value.kind, value.id))
            if created_label is not None:
                return CreatedSubject(created=created_label)
            if resolved_refs is not None:
                resolved = resolved_refs.get((value.kind, value.id))
                if resolved is not None:
                    resolved_sid = _bare_subject_id(value.kind, resolved)
                    created_after = self._created_labels.get((value.kind, resolved_sid))
                    if created_after is not None:
                        return CreatedSubject(created=created_after)
                    return resolved
            return value.canonical
        if isinstance(value, list):
            return [self._wire_value(info, item, resolved_refs=resolved_refs) for item in value]
        return to_wire_claim_value(info, value)

    def _emit_many_field(
        self,
        *,
        target: SubjectTarget,
        kind: str,
        sid: str | None,
        info: SubjectFieldInfo,
        items: list[Any],
        evidence: Evidence | tuple[Evidence, ...] | None,
        based_on: tuple[Any, ...] | None,
        role: WriteRole | None,
        sync_removals: bool,
        resolved_refs: Mapping[tuple[str, str], str] | None = None,
        existing_views: Sequence[ClaimView] | None = None,
    ) -> None:
        desired_keys: set[str] = set()
        for item in items:
            wire_val = self._wire_value(info, item, resolved_refs=resolved_refs)
            key = repr(wire_val)
            if key in desired_keys:
                continue
            desired_keys.add(key)
            if isinstance(wire_val, CreatedSubject):
                existing_ref = self._existing_label_targets.get(wire_val.created)
                if existing_ref is not None:
                    desired_keys.add(repr(existing_ref))
            self._changes.append(
                AddChange(
                    subject=target,
                    field=info.predicate,
                    value=wire_val,
                    evidence=evidence,
                    based_on=based_on,
                    role=role,
                )
            )
        if sync_removals and sid is not None and (kind, sid) not in self._freshly_created:
            existing = (
                existing_views if existing_views is not None else self._existing_claims(kind, sid)
            )
            already_retired = {ch.target for ch in self._changes if isinstance(ch, RetireChange)}
            for view in existing:
                if view.predicate != info.predicate or view.object_kind == "none":
                    continue
                decoded = from_wire_claim_value(info, view.value)
                wire_existing = to_wire_claim_value(info, decoded)
                if repr(wire_existing) not in desired_keys and view.claim not in already_retired:
                    self._changes.append(RetireChange(target=view.claim, reason="superseded"))
                    already_retired.add(view.claim)

    def _check_file_citations(self, cited: Mapping[str, tuple[str, str | None]]) -> None:
        """Batch only uncached predicates at the transaction's schema coordinate."""
        from cruxible_client.contracts.claim_type_inputs import admits_workspace_file
        from cruxible_client.contracts.claim_type_structure import (
            active_claim_role,
            active_claim_roles,
        )
        from cruxible_client.contracts.claim_types import effective_evidence_requirement

        if not cited:
            return
        self._load_accepted_claim_types(predicate for predicate, _ in cited.values())
        suppress_blocked: dict[str, str] = {}
        captured_blocked: dict[str, str] = {}
        for name, (predicate, explicit_role) in cited.items():
            claim_type = self._staged_claim_types.get(predicate) or self._accepted_claim_types.get(
                predicate
            )
            if claim_type is None:
                continue
            requirement = effective_evidence_requirement(claim_type)
            if requirement == "none":
                continue
            effective_role: str | None = explicit_role
            if effective_role is None:
                if claim_type.default_role is not None:
                    effective_role = active_claim_role(claim_type.default_role)
                else:
                    active_roles = active_claim_roles(claim_type.permitted_roles)
                    if len(active_roles) == 1:
                        effective_role = active_roles[0]
            policy = claim_type.evidence_admission_policy
            if policy.rules and not admits_workspace_file(policy, claim_role=effective_role):
                if requirement == "captured":
                    captured_blocked[name] = predicate
                else:
                    suppress_blocked[name] = predicate
        if suppress_blocked or captured_blocked:
            all_blocked = {**suppress_blocked, **captured_blocked}
            fields = ", ".join(f"{name} ({predicate})" for name, predicate in all_blocked.items())
            parts = [f"tx.put() cannot cite workspace_file evidence for {fields}."]
            if suppress_blocked:
                repair = dict.fromkeys(suppress_blocked)
                parts.append(f"Suppress the file citation with cite_by_field={repair!r}.")
            if captured_blocked:
                cap_names = ", ".join(captured_blocked)
                parts.append(
                    f"Supply a CaptureEvidence or ContractEvidence override in cite_by_field "
                    f"for captured field(s) ({cap_names}) instead of a workspace_file citation."
                )
            raise ValueError(" ".join(parts))

    def put(
        self,
        record: S,
        *,
        cite: CiteInput | Sequence[CiteInput] | None = None,
        cite_by_field: Mapping[str, CiteInput | Sequence[CiteInput] | None] | None = None,
        based_on: Any = None,
        role: WriteRole | None = None,
    ) -> Ref[S]:
        """Create or replace all fields of a typed ``Subject`` record; returns typed ``Ref[S]``.

        ``cite_by_field`` overrides ``cite`` by Python field name. An explicit None
        supplies no evidence. Keys, unset fields and empty many-valued fields
        cannot receive citations because they emit no value changes.
        """
        self._ensure_open()
        start_len = len(self._changes)
        docs_len = len(self._docs)
        minted_len = len(self._minted_ref_objects)
        active_labels_snapshot = set(self._active_labels)
        created_snapshot = dict(self._created_labels)
        created_key_snapshot = dict(self._created_key_labels)
        existing_label_snapshot = dict(self._existing_label_targets)
        freshly_snapshot = set(self._freshly_created)
        pending_snapshot = dict(self._pending_refs)
        label_counter = self._label_counter
        if not isinstance(record, Subject):
            raise TypeError(f"tx.put() expects a Subject instance, got {type(record).__name__}")
        try:
            model = type(record)
            kind = model.subject_kind()
            fields = model.subject_fields()
            for fname in fields:
                _assert_refs_owned_in_value(getattr(record, fname), owner_tx_id=self._tx_id)
            key_infos = model.key_fields()
            kind_info = self._kind_info(kind)
            is_minted = model.minted or (kind_info is not None and kind_info.rule == "minted")
            if cite_by_field is not None and not isinstance(cite_by_field, Mapping):
                raise TypeError(
                    "cite_by_field must be a mapping of field names to citations, "
                    f"got {type(cite_by_field).__name__}"
                )
            overrides = {} if cite_by_field is None else cite_by_field
            accepted_single_key_preds: set[str] = set()
            if (
                not key_infos
                and not is_minted
                and kind_info is not None
                and kind_info.rule == "keys"
                and len(kind_info.keys) == 1
                and kind_info.keys[0] != f"{kind}.id"
            ):
                accepted_single_key_preds.add(kind_info.keys[0])
            key_names = {info.name for info in key_infos} | {
                name for name, info in fields.items() if info.predicate in accepted_single_key_preds
            }
            citable = (
                {
                    name
                    for name, info in fields.items()
                    if name not in key_names
                    and (val := getattr(record, name)) is not None
                    and (info.cardinality != "many" or val)
                }
                if overrides or cite is not None
                else set()
            )
            for name in overrides:
                if name not in fields:
                    raise TypeError(
                        f"{model.__name__} has no field {name!r} in cite_by_field; "
                        f"available fields: {', '.join(fields)}"
                    )
                if name not in citable:
                    raise ValueError(
                        f"cite_by_field cannot cite {model.__name__}.{name}: "
                        "omit key fields, unset fields and empty collections"
                    )
            evidence_by_field = {
                name: self._resolve_evidence(source) for name, source in overrides.items()
            }
            use_default = not overrides or not citable.issubset(overrides)
            default_evidence = self._resolve_evidence(cite) if use_default else None
            file_fields: dict[str, tuple[str, str | None]] = {}
            for name in fields:
                if name not in citable:
                    continue
                source = evidence_by_field.get(name, default_evidence)
                if any(
                    isinstance(item, (FileEvidence, SnapshotEvidence))
                    or (isinstance(item, SectionEvidence) and not item.own_words)
                    for item in (source if isinstance(source, tuple) else (source,))
                ):
                    preflight_raw_role = (
                        role if role is not None else fields[name].spec.effective_role
                    )
                    preflight_role = (
                        None if preflight_raw_role == "derivation" else preflight_raw_role
                    )
                    file_fields[name] = (fields[name].predicate, preflight_role)
            self._check_file_citations(file_fields)
            pins = _normalize_based_on(
                based_on,
                pending_refs=self._pending_refs,
                created_labels=self._created_labels,
                active_labels=self._active_labels,
                owner_tx_id=self._tx_id,
            )

            target: SubjectTarget
            returned_ref: Ref[S]
            resolved_sid: str | None = record.id or None
            note_slug: tuple[str, str] | None = None
            default_key: str | int | bool | None = None
            if not key_infos and not is_minted:
                authored_key = record.key
                if isinstance(authored_key, (bool, int)):
                    default_key = authored_key
                elif isinstance(authored_key, str) and authored_key:
                    default_key = authored_key
            existing_sid: str | None = None
            skip_key_preds: set[str] = set()

            if key_infos:
                label = self._next_label(f"{kind}_{record.id or 'key'}")
                key_parts = tuple(
                    CreateKeyPart(
                        predicate=kf.predicate,
                        value=self._wire_value(kf, getattr(record, kf.name)),
                    )
                    for kf in key_infos
                )
                existing_sid = self._resolve_existing_subject_id(kind, None, key_parts)
                self._changes.append(
                    CreateChange(
                        subject_kind=kind,
                        label=label,
                        key=key_parts,
                    )
                )
                created_target = CreatedSubject(created=label)
                target = created_target
                skip_key_preds = {kf.predicate for kf in key_infos}
                if existing_sid is not None:
                    self._created_labels[(kind, existing_sid)] = label
                    self._existing_label_targets[label] = f"{kind}/{existing_sid}"
                    returned_ref = Ref(
                        model, existing_sid, target=created_target, owner_tx_id=self._tx_id
                    )
                    self._minted_ref_objects.append((label, returned_ref))
                else:
                    self._pending_refs[label] = created_target
                    returned_ref = Ref(
                        model,
                        label,
                        pending_key=label,
                        target=created_target,
                        owner_tx_id=self._tx_id,
                    )
                    self._minted_ref_objects.append((label, returned_ref))
            elif is_minted and resolved_sid is not None:
                existing_sid = self._resolve_existing_subject_id(kind, resolved_sid, ())
                target = f"{kind}/{resolved_sid}"
                returned_ref = Ref(model, resolved_sid)
            elif not is_minted and (default_key is not None or resolved_sid is not None):
                key_value: str | int | bool = (
                    default_key if default_key is not None else str(resolved_sid)
                )
                if (
                    kind_info is not None
                    and kind_info.rule == "keys"
                    and len(kind_info.keys) == 1
                    and kind_info.keys[0] != f"{kind}.id"
                ):
                    key_pred = kind_info.keys[0]
                else:
                    key_pred = f"{kind}.id"
                single_key = (CreateKeyPart(predicate=key_pred, value=key_value),)
                existing_sid = self._resolve_existing_subject_id(kind, None, single_key)
                key_cache_id = (kind, key_pred, type(key_value), key_value)
                if key_cache_id in self._created_key_labels:
                    label = self._created_key_labels[key_cache_id]
                    created_target = CreatedSubject(created=label)
                else:
                    label = self._next_label(f"{kind}_{key_value}")
                    self._changes.append(
                        CreateChange(
                            subject_kind=kind,
                            label=label,
                            key=single_key,
                        )
                    )
                    created_target = CreatedSubject(created=label)
                    self._created_key_labels[key_cache_id] = label
                    if existing_sid is not None:
                        self._created_labels[(kind, existing_sid)] = label
                        self._existing_label_targets[label] = f"{kind}/{existing_sid}"
                    else:
                        is_newly_declared = (
                            kind in self._declared_kinds and self._accepted_kinds.get(kind) is None
                        )
                        if (
                            isinstance(key_value, str)
                            and (kind, key_value) not in self._created_labels
                            and (is_newly_declared or not self._existing_claims(kind, key_value))
                        ):
                            self._created_labels[(kind, key_value)] = label
                            self._freshly_created.add((kind, key_value))
                            from cruxible_client.contracts.subject_kinds import render_key_slug

                            slug = render_key_slug((key_value,))
                            if slug == key_value or not self._existing_claims(kind, slug):
                                note_slug = (kind, slug)
                        self._pending_refs[label] = created_target
                target = created_target
                skip_key_preds.add(key_pred)
                if existing_sid is not None:
                    returned_ref = Ref(
                        model, existing_sid, target=created_target, owner_tx_id=self._tx_id
                    )
                else:
                    returned_ref = Ref(
                        model,
                        label,
                        pending_key=label,
                        target=created_target,
                        owner_tx_id=self._tx_id,
                    )
                self._minted_ref_objects.append((label, returned_ref))
            else:
                label = self._next_label(kind)
                self._changes.append(CreateChange(subject_kind=kind, label=label))
                created_target = CreatedSubject(created=label)
                self._pending_refs[label] = created_target
                target = created_target
                returned_ref = Ref(
                    model,
                    label,
                    pending_key=label,
                    target=created_target,
                    owner_tx_id=self._tx_id,
                )
                self._minted_ref_objects.append((label, returned_ref))

            reconcile_sid = existing_sid
            for name, info in fields.items():
                if info.predicate in skip_key_preds:
                    continue
                val = getattr(record, name)
                evidence = evidence_by_field.get(name, default_evidence)
                raw_role = role if role is not None else info.spec.effective_role
                effective_role: WriteRole | None = None if raw_role == "derivation" else raw_role
                if info.cardinality == "many":
                    self._emit_many_field(
                        target=target,
                        kind=kind,
                        sid=reconcile_sid,
                        info=info,
                        items=list(val) if val else [],
                        evidence=evidence,
                        based_on=pins,
                        role=effective_role,
                        sync_removals=True,
                    )
                    continue
                if val is None:
                    if (
                        reconcile_sid is not None
                        and (kind, reconcile_sid) not in self._freshly_created
                    ):
                        for view in self._existing_claims(kind, reconcile_sid):
                            if view.predicate == info.predicate:
                                self._changes.append(
                                    RetireChange(target=view.claim, reason="was-rescinded")
                                )
                    continue
                self._changes.append(
                    SetChange(
                        subject=target,
                        field=info.predicate,
                        value=self._wire_value(info, val),
                        evidence=evidence,
                        based_on=pins,
                        role=effective_role,
                    )
                )
            self._ensure_claim_because_for_new_changes(
                start_len,
                docs_len=docs_len,
                minted_len=minted_len,
                active_labels_snapshot=active_labels_snapshot,
                created_snapshot=created_snapshot,
                created_key_snapshot=created_key_snapshot,
                existing_label_snapshot=existing_label_snapshot,
                freshly_snapshot=freshly_snapshot,
                pending_snapshot=pending_snapshot,
                label_counter=label_counter,
            )
            # Publish aliases only after all potentially failing put checks.
            if note_slug is not None:
                self._note_slugs[note_slug] = None if note_slug in self._note_slugs else label
            return returned_ref
        except BaseException:
            self._restore_mutation_snapshot(
                start_len,
                docs_len=docs_len,
                minted_len=minted_len,
                active_labels_snapshot=active_labels_snapshot,
                created_snapshot=created_snapshot,
                created_key_snapshot=created_key_snapshot,
                existing_label_snapshot=existing_label_snapshot,
                freshly_snapshot=freshly_snapshot,
                pending_snapshot=pending_snapshot,
                label_counter=label_counter,
            )
            raise

    if TYPE_CHECKING:

        @overload
        def update(
            self,
            model_or_ref: Ref[S],
            patch: SubjectPatch[S] | None = None,
            /,
            *,
            cite: CiteInput | Sequence[CiteInput] | None = None,
            based_on: Any = None,
            role: WriteRole | None = None,
            keep_citations: bool = False,
            **fields: Any,
        ) -> Ref[S]: ...

        @overload
        def update(
            self,
            model_or_ref: type[S],
            subject_id: str | Ref[S],
            patch: SubjectPatch[S] | None = None,
            /,
            *,
            cite: CiteInput | Sequence[CiteInput] | None = None,
            based_on: Any = None,
            role: WriteRole | None = None,
            keep_citations: bool = False,
            **fields: Any,
        ) -> Ref[S]: ...

    def update(
        self,
        model_or_ref: type[S] | Ref[S],
        subject_id_or_patch: str | Ref[S] | Mapping[str, Any] | None = None,
        patch: Mapping[str, Any] | None = None,
        /,
        *,
        cite: CiteInput | Sequence[CiteInput] | None = None,
        based_on: Any = None,
        role: WriteRole | None = None,
        keep_citations: bool = False,
        **fields: Any,
    ) -> Ref[S]:
        """Partially patch only the supplied fields on an existing (or same-tx) Subject.

        Accepts either ``tx.update(typed_ref, ModelPatch(...), ...)`` /
        ``tx.update(typed_ref, status="active", ...)`` when ``typed_ref`` carries a
        ``Subject`` model (from ``Ref(Model, id)``, ``tx.put(...)``, or typed reads),
        or ``tx.update(Model, subject_id, patch=None, **fields)`` for bare IDs and
        untyped string ``Ref("kind", "id")``.
        """
        self._ensure_open()
        start_len = len(self._changes)
        docs_len = len(self._docs)
        active_labels_snapshot = set(self._active_labels)

        model: type[S]
        subject_id: str | Ref[S]
        effective_patch: Mapping[str, Any] | None
        if isinstance(model_or_ref, Ref):
            if patch is not None:
                raise TypeError(
                    "tx.update(ref, patch=None, **fields) takes at most two positional arguments"
                )
            if subject_id_or_patch is not None and not isinstance(subject_id_or_patch, Mapping):
                raise TypeError(
                    "tx.update(ref, patch, ...) expects a patch Mapping as the second positional "
                    f"argument, got {type(subject_id_or_patch).__name__}"
                )
            if model_or_ref._model is None:
                raise TypeError(
                    f"tx.update({model_or_ref!r}, ...) requires a typed Ref carrying a Subject "
                    f"class (construct Ref(Model, {model_or_ref.id!r}) or use a Ref from "
                    "tx.put(...)); for an untyped Ref pass tx.update(Model, ref, ...)"
                )
            model = cast(type[S], model_or_ref._model)
            subject_id = model_or_ref
            effective_patch = subject_id_or_patch
        elif (
            isinstance(model_or_ref, type)
            and issubclass(model_or_ref, Subject)
            and model_or_ref is not Subject
        ):
            if subject_id_or_patch is None or isinstance(subject_id_or_patch, Mapping):
                raise TypeError(
                    f"tx.update({model_or_ref.__name__}, id, ...) requires a subject_id or Ref "
                    "as the second positional argument"
                )
            if patch is not None and not isinstance(patch, Mapping):
                raise TypeError(
                    f"tx.update({model_or_ref.__name__}, id, patch, ...) expects a patch Mapping, "
                    f"got {type(patch).__name__}"
                )
            model = model_or_ref
            subject_id = subject_id_or_patch
            effective_patch = patch
        elif isinstance(model_or_ref, Subject):
            raise TypeError(
                f"tx.update() expects a Subject subclass or typed Ref, got "
                f"{type(model_or_ref).__name__} instance (use tx.put(record) or "
                "tx.update(record.ref, ...))"
            )
        else:
            raise TypeError(
                f"tx.update() expects a Subject subclass or typed Ref, got {model_or_ref!r}"
            )

        merged: dict[str, Any] = {}
        if effective_patch is not None:
            merged.update(effective_patch)
        merged.update(fields)
        if not merged:
            raise ValueError(f"tx.update({model.__name__}, ...) requires at least one field")

        kind = model.subject_kind()
        schema_fields = model.subject_fields()
        unknown = set(merged) - set(schema_fields)
        if unknown:
            names = ", ".join(sorted(unknown))
            raise TypeError(f"{model.__name__} has no field(s): {names}")
        for fv in merged.values():
            _assert_refs_owned_in_value(fv, owner_tx_id=self._tx_id)

        if isinstance(subject_id, Ref):
            _assert_ref_owned(subject_id, owner_tx_id=self._tx_id)
            if subject_id.kind != kind:
                raise TypeError(f"expected Ref[{kind}], got {subject_id!r}")

        coerced_fields: dict[str, tuple[SubjectFieldInfo, Any]] = {}
        for name, raw_val in merged.items():
            info = schema_fields[name]
            coerced_fields[name] = (info, _coerce_field_value(info, raw_val, owner=model))

        target: SubjectTarget
        out_ref: Ref[S]
        sid: str | None = None
        raw_sid: str | None = None
        target_exists = False
        needs_target_resolution = False

        if (
            isinstance(subject_id, Ref)
            and subject_id._target is not None
            and isinstance(subject_id._target, CreatedSubject)
            and subject_id._target.created in self._active_labels
        ):
            created_target = subject_id._target
            target = created_target
            out_ref = subject_id
            existing_ref = self._existing_label_targets.get(created_target.created)
            if existing_ref is not None:
                sid = _bare_subject_id(kind, existing_ref)
                target_exists = True
        elif (
            isinstance(subject_id, Ref)
            and subject_id._pending_key is not None
            and subject_id._pending_key in self._pending_refs
        ):
            target = self._pending_refs[subject_id._pending_key]
            out_ref = subject_id
        else:
            raw_sid = _bare_subject_id(kind, subject_id)
            if (kind, raw_sid) in self._freshly_created and (kind, raw_sid) in self._created_labels:
                target = CreatedSubject(created=self._created_labels[(kind, raw_sid)])
                sid = raw_sid
                out_ref = Ref(model, raw_sid)
            elif all(
                info.cardinality != "many" and value is not None
                for info, value in coerced_fields.values()
            ):
                # A pure set has no existing slots to diff. Keep target resolution
                # in the daemon, including its ambiguity and stale-write checks.
                label = self._created_labels.get((kind, raw_sid))
                target = CreatedSubject(created=label) if label else f"{kind}/{raw_sid}"
                out_ref = Ref(model, raw_sid)
            else:
                needs_target_resolution = True

        unpinned = self._at is None or self._at == "head"
        pin_at = self._reconcile_read_at()
        refs_to_resolve: list[tuple[str, str]] = []
        if needs_target_resolution and raw_sid is not None:
            refs_to_resolve.append((kind, raw_sid))
        if needs_target_resolution or target_exists:
            for info, coerced in coerced_fields.values():
                if info.cardinality != "many" or not coerced:
                    continue
                for item in coerced:
                    if not isinstance(item, Ref):
                        continue
                    if (
                        item._target is not None
                        and isinstance(item._target, CreatedSubject)
                        and item._target.created in self._active_labels
                    ):
                        continue
                    if item._pending_key is not None and item._pending_key in self._pending_refs:
                        continue
                    if (item.kind, item.id) in self._created_labels:
                        continue
                    refs_to_resolve.append((item.kind, item.id))

        resolved_coord: AcceptedCoordinate | None = None
        resolved_ref_targets: dict[tuple[str, str], str] = {}
        if refs_to_resolve:
            resolved_map, _missing_set, resolved_coord = self._resolve_subject_refs_at(
                refs_to_resolve, at=pin_at
            )
            self._record_reconcile_coordinate(resolved_coord)
            if needs_target_resolution and raw_sid is not None:
                resolved_target_sid = resolved_map.get((kind, raw_sid))
                if resolved_target_sid is not None:
                    sid = resolved_target_sid
                    target_exists = True
                    created_label = self._created_labels.get((kind, sid)) or (
                        self._created_labels.get((kind, raw_sid))
                    )
                    target = (
                        CreatedSubject(created=created_label) if created_label else f"{kind}/{sid}"
                    )
                    out_ref = Ref(model, sid)
                else:
                    sid = raw_sid
                    target_exists = False
                    created_label = self._created_labels.get((kind, raw_sid))
                    target = (
                        CreatedSubject(created=created_label)
                        if created_label
                        else f"{kind}/{raw_sid}"
                    )
                    out_ref = Ref(model, raw_sid)
            for (rk, rid), canon_id in resolved_map.items():
                resolved_ref_targets[(rk, rid)] = f"{rk}/{canon_id}"

        clear_predicates = {
            info.predicate
            for info, coerced in coerced_fields.values()
            if info.cardinality != "many" and coerced is None
        }
        many_predicates = {
            info.predicate
            for info, _coerced in coerced_fields.values()
            if info.cardinality == "many"
        }
        reconcile_predicates = tuple(sorted(clear_predicates | many_predicates))
        existing_views: list[ClaimView] = []
        fetch_failed = False
        slot_coord: AcceptedCoordinate | None = resolved_coord
        if (
            reconcile_predicates
            and target_exists
            and sid is not None
            and (kind, sid) not in self._freshly_created
        ):
            path = f"subjects/{kind}/{sid}.json"
            fetch_at: AcceptedCoordinate | str | None = (
                resolved_coord if resolved_coord is not None else _resolve_read_at(self._cx, pin_at)
            )
            if isinstance(fetch_at, str) and len(fetch_at) < 40:
                fetch_at = _resolve_full_coordinate_for_prefix(
                    self._cx, fetch_at, sample_ref=f"{kind}/{sid}"
                )
            try:
                claims_map, fetched_coord = _fetch_live_claims_for_subjects(
                    self._cx,
                    (path,),
                    at=fetch_at,
                    predicates=reconcile_predicates,
                )
            except (ReadRefusalError, CruxibleError) as err:
                if many_predicates:
                    raise TxRefusalError(
                        getattr(err, "error_code", "cruxible.tx.reconcile_read_failed"),
                        str(err),
                        repair_line=getattr(err, "repair_line", None),
                        field_path="subject",
                    ) from err
                fetch_failed = True
            else:
                existing_views = claims_map.get(path, [])
                if fetched_coord is not None:
                    slot_coord = fetched_coord
                    self._record_reconcile_coordinate(fetched_coord)

        try:
            evidence = self._resolve_evidence(cite)
            pins = _normalize_based_on(
                based_on,
                pending_refs=self._pending_refs,
                created_labels=self._created_labels,
                active_labels=self._active_labels,
                owner_tx_id=self._tx_id,
            )

            already_retired = (
                {ch.target for ch in self._changes if isinstance(ch, RetireChange)}
                if clear_predicates
                else set()
            )
            for info, coerced in coerced_fields.values():
                raw_role = role if role is not None else info.spec.effective_role
                effective_role: WriteRole | None = None if raw_role == "derivation" else raw_role
                if info.cardinality == "many":
                    self._emit_many_field(
                        target=target,
                        kind=kind,
                        sid=sid if target_exists else None,
                        info=info,
                        items=list(coerced) if coerced else [],
                        evidence=evidence,
                        based_on=pins,
                        role=effective_role,
                        sync_removals=target_exists,
                        resolved_refs=resolved_ref_targets or None,
                        existing_views=existing_views if target_exists else None,
                    )
                elif coerced is None:
                    if sid is not None and (kind, sid) not in self._freshly_created:
                        has_pending_set = any(
                            isinstance(ch, SetChange)
                            and ch.subject == target
                            and ch.field == info.predicate
                            for ch in self._changes
                        )
                        has_live_claim = (
                            not target_exists
                            or fetch_failed
                            or has_pending_set
                            or any(
                                view.predicate == info.predicate and view.qualifier is None
                                for view in existing_views
                            )
                        )
                        if has_live_claim:
                            retire_target = f"{kind}/{sid}#{info.predicate}"
                            if retire_target not in already_retired:
                                self._changes.append(
                                    RetireChange(target=retire_target, reason="was-rescinded")
                                )
                                already_retired.add(retire_target)
                else:
                    self._changes.append(
                        SetChange(
                            subject=target,
                            field=info.predicate,
                            value=self._wire_value(info, coerced),
                            evidence=evidence,
                            based_on=pins,
                            role=effective_role,
                            keep_citations=keep_citations,
                        )
                    )
            if (
                not target_exists
                and sid is not None
                and (kind, sid) not in self._freshly_created
                and len(self._changes) == start_len
            ):
                raise TxRefusalError(
                    "cruxible.write.subject_not_found",
                    f"Subject {kind}/{sid} does not exist.",
                    field_path="subject",
                )
            self._ensure_claim_because_for_new_changes(
                start_len,
                docs_len=docs_len,
                active_labels_snapshot=active_labels_snapshot,
            )
            if unpinned and self._observed_clear_at is None and slot_coord is not None:
                self._observed_clear_at = slot_coord
            return out_ref
        except BaseException:
            self._restore_mutation_snapshot(
                start_len,
                docs_len=docs_len,
                active_labels_snapshot=active_labels_snapshot,
            )
            raise

    if TYPE_CHECKING:

        @overload
        def add_member(
            self,
            model_or_ref: Ref[S],
            field: str,
            value: Any,
            /,
            *,
            cite: CiteInput | Sequence[CiteInput] | None = None,
            based_on: Any = None,
            role: WriteRole | None = None,
            expect_absent: bool = False,
        ) -> Ref[S]: ...

        @overload
        def add_member(
            self,
            model_or_ref: type[S],
            subject_id: str | Ref[S],
            field: str,
            value: Any,
            /,
            *,
            cite: CiteInput | Sequence[CiteInput] | None = None,
            based_on: Any = None,
            role: WriteRole | None = None,
            expect_absent: bool = False,
        ) -> Ref[S]: ...

    def add_member(
        self,
        model_or_ref: type[S] | Ref[S],
        subject_id_or_field: Any,
        field_or_value: Any,
        value: Any = ...,
        /,
        *,
        cite: CiteInput | Sequence[CiteInput] | None = None,
        based_on: Any = None,
        role: WriteRole | None = None,
        expect_absent: bool = False,
    ) -> Ref[S]:
        """Add one member to a multi-valued Subject collection without touching siblings."""
        from cruxible_client.authoring.collection_members import (
            _UNSET_MEMBER_ARG,
            stage_add_member,
        )

        resolved_value = _UNSET_MEMBER_ARG if value is ... else value
        return stage_add_member(
            self,
            model_or_ref,
            subject_id_or_field,
            field_or_value,
            resolved_value,
            cite=cite,
            based_on=based_on,
            role=role,
            expect_absent=expect_absent,
        )

    if TYPE_CHECKING:

        @overload
        def remove_member(
            self,
            model_or_ref: Ref[S],
            field: str,
            value: Any,
            /,
            *,
            reason: WriteRetireReason = "was-rescinded",
            because: str | None = None,
            expect: Any = None,
        ) -> Ref[S]: ...

        @overload
        def remove_member(
            self,
            model_or_ref: type[S],
            subject_id: str | Ref[S],
            field: str,
            value: Any,
            /,
            *,
            reason: WriteRetireReason = "was-rescinded",
            because: str | None = None,
            expect: Any = None,
        ) -> Ref[S]: ...

    def remove_member(
        self,
        model_or_ref: type[S] | Ref[S],
        subject_id_or_field: Any,
        field_or_value: Any,
        value: Any = ...,
        /,
        *,
        reason: WriteRetireReason = "was-rescinded",
        because: str | None = None,
        cite: CiteInput | Sequence[CiteInput] | None = None,
        expect: Any = None,
    ) -> Ref[S]:
        """Retire one member from a multi-valued Subject collection (strict by default)."""
        from cruxible_client.authoring.collection_members import (
            _UNSET_MEMBER_ARG,
            stage_remove_member,
        )

        resolved_value = _UNSET_MEMBER_ARG if value is ... else value
        return stage_remove_member(
            self,
            model_or_ref,
            subject_id_or_field,
            field_or_value,
            resolved_value,
            reason=reason,
            because=because,
            cite=cite,
            expect=expect,
        )

    if TYPE_CHECKING:

        @overload
        def retire(
            self,
            model: str | ClaimRef | ClaimView | Ref[Any],
            subject_id: None = None,
            field: None = None,
            *,
            reason: WriteRetireReason = "was-rescinded",
            cite: CiteInput | Sequence[CiteInput] | None = None,
            with_claims: bool = True,
        ) -> Tx: ...

        @overload
        def retire(
            self,
            model: type[Subject] | str,
            subject_id: str | Ref[Any],
            field: str | None = None,
            *,
            reason: WriteRetireReason = "was-rescinded",
            cite: CiteInput | Sequence[CiteInput] | None = None,
            with_claims: bool = True,
        ) -> Tx: ...

    def retire(
        self,
        model: type[Subject] | str | ClaimRef | ClaimView | Ref[Any],
        subject_id: str | Ref[Any] | None = None,
        field: str | None = None,
        *,
        reason: WriteRetireReason = "was-rescinded",
        cite: CiteInput | Sequence[CiteInput] | None = None,
        with_claims: bool = True,
    ) -> Tx:
        """Retire a single Claim (``CLM-...``), Subject (and live claims), or one field slot."""
        self._ensure_open()
        del cite  # Retirements carry rationale via tx(because=...); accepted for surface parity.
        if subject_id is None:
            if field is not None:
                raise ValueError("tx.retire(..., field=...) requires subject_id=")
            if isinstance(model, ClaimRef):
                self._changes.append(
                    RetireChange(
                        target=model.address.removeprefix("Claim:"),
                        reason=reason,
                    )
                )
                return self
            if isinstance(model, Ref):
                _assert_ref_owned(model, owner_tx_id=self._tx_id)
                self._changes.append(
                    RetireChange(
                        target=f"{model.kind}/{model.id}",
                        reason=reason,
                        with_claims=with_claims,
                    )
                )
                return self
            if not isinstance(model, str):
                claim_attr = getattr(model, "claim", None) or getattr(model, "claim_id", None)
                if isinstance(claim_attr, str):
                    self._changes.append(
                        RetireChange(
                            target=claim_attr.removeprefix("Claim:"),
                            reason=reason,
                        )
                    )
                    return self
            if isinstance(model, str):
                clean = model.strip()
                if clean.startswith("Claim:"):
                    clean = clean.removeprefix("Claim:")
                if clean.startswith("CLM-"):
                    self._changes.append(RetireChange(target=clean, reason=reason))
                    return self
                if "#" in clean:
                    subj_part, pred_part = clean.split("#", 1)
                    kind_s, sid_s = normalize_subject_ref(subj_part)
                    self._changes.append(
                        RetireChange(target=f"{kind_s}/{sid_s}#{pred_part}", reason=reason)
                    )
                    return self
                if "/" in clean:
                    kind_s, sid_s = normalize_subject_ref(clean)
                    self._changes.append(
                        RetireChange(
                            target=f"{kind_s}/{sid_s}",
                            reason=reason,
                            with_claims=with_claims,
                        )
                    )
                    return self
                raise ValueError(
                    f"Single-argument tx.retire({model!r}) expects a Claim ID ('CLM-...'), "
                    "Subject ref ('kind/id'), slot ref ('kind/id#field'), ClaimRef, or Ref; "
                    "pass subject_id= when retiring by Subject kind."
                )
            raise TypeError(
                f"tx.retire() expects a Claim ID, Subject ref, or (Subject/kind, subject_id); "
                f"got {model!r}"
            )
        if isinstance(model, str):
            kind = model
            schema_fields: dict[str, SubjectFieldInfo] = {}
        elif isinstance(model, type) and issubclass(model, Subject) and model is not Subject:
            kind = model.subject_kind()
            schema_fields = model.subject_fields()
        else:
            raise TypeError(f"tx.retire() expects a Subject subclass or kind name, got {model!r}")
        if isinstance(subject_id, Ref):
            _assert_ref_owned(subject_id, owner_tx_id=self._tx_id)
        sid = _bare_subject_id(kind, subject_id)
        if field is None:
            self._changes.append(
                RetireChange(target=f"{kind}/{sid}", reason=reason, with_claims=with_claims)
            )
        else:
            if isinstance(model, str):
                predicate = field if "." in field else f"{kind}.{field}"
            elif field in schema_fields:
                predicate = schema_fields[field].predicate
            elif any(info.predicate == field for info in schema_fields.values()):
                predicate = field
            else:
                predicate = _model_field(model, field).predicate
            self._changes.append(RetireChange(target=f"{kind}/{sid}#{predicate}", reason=reason))
        return self

    def rebind(
        self,
        target: str | ClaimRef | ClaimView | SlotRef | tuple[Ref[Any], str] | None = None,
        *,
        citation: str | None = None,
        file: str | None = None,
        section: str | None = None,
        snapshot: str | None = None,
        snapshot_id: str | None = None,
        snapshot_section: str | None = None,
        snapshot_replace: bool = False,
        capture: str | CaptureRef | None = None,
        from_capture: str | CaptureRef | None = None,
        cite: CiteInput | None = None,
    ) -> Tx:
        """Re-cite a live Claim (or all live Claims on ``from_capture``) inside this atomic tx."""
        self._ensure_open()
        self._ensure_claim_because()
        if (target is None) == (from_capture is None):
            raise ValueError(REBIND_TARGET_REPAIR)

        resolved_target: str | SlotRef | None
        if target is None:
            resolved_target = None
        elif isinstance(target, (str, SlotRef)):
            resolved_target = target
        elif isinstance(target, ClaimRef):
            resolved_target = target.address
        elif (
            isinstance(target, tuple)
            and len(target) == 2
            and isinstance(target[0], Ref)
            and isinstance(target[1], str)
        ):
            _assert_ref_owned(target[0], owner_tx_id=self._tx_id)
            if target[0].pending or target[0]._target is not None:
                raise ValueError("tx.rebind() cannot target a pending Ref; commit the create first")
            resolved_target = f"{target[0].canonical}#{_ref_predicate(*target)}"
        elif isinstance(claim_attr := getattr(target, "claim", None), str):
            resolved_target = claim_attr
        else:
            raise TypeError(
                "tx.rebind() target must be a Claim ID, 'kind/id#field' slot, "
                f"ClaimRef, ClaimView, SlotRef, or (Ref, field), got {type(target).__name__}"
            )

        explicit_opts = (
            file is not None
            or section is not None
            or snapshot is not None
            or snapshot_id is not None
            or snapshot_section is not None
            or snapshot_replace
            or capture is not None
        )
        if cite is not None and explicit_opts:
            raise ValueError(
                "tx.rebind() accepts either cite= or explicit "
                "file=/section=/snapshot=/capture= arguments, not both"
            )

        rebind_ev: FileEvidence | SectionEvidence | CaptureEvidence | SnapshotEvidence
        if cite is not None:
            if isinstance(cite, Sequence) and not isinstance(cite, (str, bytes)):
                raise ValueError("tx.rebind(cite=...) expects a single citation, not a sequence")
            resolved_ev = self._resolve_evidence(cite)
            if isinstance(resolved_ev, tuple):
                raise ValueError("tx.rebind(cite=...) expects a single citation, not a sequence")
            if not isinstance(
                resolved_ev, (FileEvidence, SectionEvidence, CaptureEvidence, SnapshotEvidence)
            ):
                raise ValueError(
                    "tx.rebind(cite=...) requires file, section, snapshot, or capture evidence, "
                    f"got {type(resolved_ev).__name__}"
                )
            rebind_ev = resolved_ev
        else:
            rebind_ev = rebind_evidence(
                file=file,
                section=section,
                snapshot=snapshot,
                snapshot_id=snapshot_id,
                snapshot_section=snapshot_section,
                snapshot_replace=snapshot_replace,
                capture=capture.capture_digest if isinstance(capture, CaptureRef) else capture,
                workspace=self._cx._workspace_root,
            )

        self._changes.append(
            RebindChange(
                target=resolved_target,
                from_capture=(
                    from_capture.capture_digest
                    if isinstance(from_capture, CaptureRef)
                    else from_capture
                ),
                citation=citation,
                evidence=rebind_ev,
            )
        )
        return self

    def repin(
        self,
        targets: str
        | ClaimRef
        | ClaimView
        | SubjectRef
        | SlotRef
        | Ref[Any]
        | tuple[Ref[Any], str]
        | Sequence[
            str | ClaimRef | ClaimView | SubjectRef | SlotRef | Ref[Any] | tuple[Ref[Any], str]
        ]
        | None = None,
        *,
        all_stale: bool = False,
        from_upstream: str | ClaimRef | ClaimView | SlotRef | tuple[Ref[Any], str] | None = None,
        allow_value_changed: bool = False,
    ) -> Tx:
        """Re-pin stale ``based-on`` Claims onto current upstream versions inside this atomic tx."""
        self._ensure_open()
        self._ensure_claim_because()

        def _norm_target(raw: Any) -> str:
            if isinstance(raw, str):
                return raw
            if isinstance(raw, (ClaimRef, SubjectRef)):
                return raw.address
            if isinstance(raw, SlotRef):
                if raw.subject is None:
                    raise ValueError(
                        "tx.repin() requires SlotRef with an explicit subject (got subject=None)."
                    )
                if raw.value is not None:
                    raise ValueError(
                        "tx.repin() does not accept SlotRef(value=...); pass the exact Claim ID "
                        "(CLM-...) instead so the intended Claim cannot be mis-selected."
                    )
                return f"{raw.subject}#{raw.field}"
            if isinstance(raw, Ref):
                if raw.pending or raw._target is not None:
                    raise ValueError(
                        "tx.repin() cannot target a pending same-transaction Ref; commit the "
                        "create first or target an accepted Claim."
                    )
                return raw.canonical
            if (
                isinstance(raw, tuple)
                and len(raw) == 2
                and isinstance(raw[0], Ref)
                and isinstance(raw[1], str)
            ):
                if raw[0].pending or raw[0]._target is not None:
                    raise ValueError(
                        "tx.repin() cannot target a pending same-transaction Ref; commit the "
                        "create first or target an accepted Claim."
                    )
                return f"{raw[0].canonical}#{_ref_predicate(*raw)}"
            if isinstance(claim_attr := getattr(raw, "claim", None), str):
                return claim_attr
            raise TypeError(
                "tx.repin() target must be a Claim ID, 'kind/id', 'kind/id#field', "
                f"Ref, (Ref, field), ClaimRef, SubjectRef, SlotRef, or ClaimView, "
                f"got {type(raw).__name__}"
            )

        norm_targets: tuple[str, ...]
        if targets is None:
            norm_targets = ()
        elif (
            isinstance(targets, (str, ClaimRef, SubjectRef, SlotRef, Ref))
            or (
                isinstance(targets, tuple)
                and len(targets) == 2
                and isinstance(targets[0], Ref)
                and isinstance(targets[1], str)
            )
            or not isinstance(targets, Sequence)
        ):
            norm_targets = (_norm_target(targets),)
        else:
            norm_targets = tuple(_norm_target(item) for item in targets)

        upstream_ref = None if from_upstream is None else _norm_target(from_upstream)
        self._changes.append(
            RepinChange(
                targets=norm_targets,
                all_stale=all_stale,
                from_upstream=upstream_ref,
                allow_value_changed=allow_value_changed,
            )
        )
        return self

    def _wire_raw_value(self, value: Any) -> Any:
        if isinstance(value, Ref):
            _assert_ref_owned(value, owner_tx_id=self._tx_id)
            if (
                value._target is not None
                and isinstance(value._target, CreatedSubject)
                and value._target.created in self._active_labels
            ):
                return value._target
            if value._pending_key is not None and value._pending_key in self._pending_refs:
                return self._pending_refs[value._pending_key]
            created_label = self._created_labels.get((value.kind, value.id))
            if created_label is not None:
                return CreatedSubject(created=created_label)
            return value.canonical
        return value

    def _write_raw(
        self,
        kind: str,
        subject_id: str | None,
        fields: Mapping[str, Any],
        *,
        cite: CiteInput | Sequence[CiteInput] | None,
        based_on: Any,
        role: WriteRole | None,
        create_key: Mapping[str, Any] | None,
        create_if_absent: bool,
    ) -> Ref[Any]:
        self._ensure_open()
        if create_key is not None:
            for kv in create_key.values():
                _assert_refs_owned_in_value(kv, owner_tx_id=self._tx_id)
        for fv in fields.values():
            _assert_refs_owned_in_value(fv, owner_tx_id=self._tx_id)
        start_len = len(self._changes)
        docs_len = len(self._docs)
        minted_len = len(self._minted_ref_objects)
        active_labels_snapshot = set(self._active_labels)
        created_snapshot = dict(self._created_labels)
        pending_snapshot = dict(self._pending_refs)
        label_counter = self._label_counter
        evidence = self._resolve_evidence(cite)
        pins = _normalize_based_on(
            based_on,
            pending_refs=self._pending_refs,
            created_labels=self._created_labels,
            active_labels=self._active_labels,
            owner_tx_id=self._tx_id,
        )
        target: SubjectTarget
        out_ref: Ref[Any]
        skip_key_preds: set[str] = set()
        key_parts: tuple[CreateKeyPart, ...] = ()
        if create_key is not None:
            label = self._next_label(f"{kind}_{subject_id or 'raw'}")
            key_parts = tuple(
                CreateKeyPart(
                    predicate=k if "." in k else f"{kind}.{k}",
                    value=self._wire_raw_value(v),
                )
                for k, v in create_key.items()
            )
            self._changes.append(CreateChange(subject_kind=kind, label=label, key=key_parts))
            created = CreatedSubject(created=label)
            target = created
            skip_key_preds = {kp.predicate for kp in key_parts}
            if subject_id:
                sid = _bare_subject_id(kind, subject_id)
                self._created_labels[(kind, sid)] = label
                out_ref = Ref(kind, sid, target=created, owner_tx_id=self._tx_id)
                self._pending_refs[str(out_ref)] = created
                self._minted_ref_objects.append((label, out_ref))
            else:
                self._pending_refs[label] = created
                out_ref = Ref(
                    kind, label, pending_key=label, target=created, owner_tx_id=self._tx_id
                )
                self._minted_ref_objects.append((label, out_ref))
        elif subject_id is None or subject_id == "":
            label = self._next_label(kind)
            self._changes.append(CreateChange(subject_kind=kind, label=label))
            created = CreatedSubject(created=label)
            self._pending_refs[label] = created
            target = created
            out_ref = Ref(kind, label, pending_key=label, target=created, owner_tx_id=self._tx_id)
            self._minted_ref_objects.append((label, out_ref))
        else:
            sid = _bare_subject_id(kind, subject_id)
            if (kind, sid) in self._created_labels:
                label = self._created_labels[(kind, sid)]
                created = CreatedSubject(created=label)
                target = created
                out_ref = Ref(kind, sid, target=created, owner_tx_id=self._tx_id)
                self._minted_ref_objects.append((label, out_ref))
            elif create_if_absent:
                kind_info = self._kind_info(kind)
                if kind_info is not None and kind_info.rule == "keys" and len(kind_info.keys) == 1:
                    key_pred = kind_info.keys[0]
                    label = self._next_label(f"{kind}_{sid}")
                    key_parts = (CreateKeyPart(predicate=key_pred, value=sid),)
                    self._changes.append(
                        CreateChange(subject_kind=kind, label=label, key=key_parts)
                    )
                    created = CreatedSubject(created=label)
                    self._created_labels[(kind, sid)] = label
                    target = created
                    skip_key_preds.add(key_pred)
                    out_ref = Ref(kind, sid, target=created, owner_tx_id=self._tx_id)
                    self._pending_refs[str(out_ref)] = created
                    self._minted_ref_objects.append((label, out_ref))
                else:
                    target = f"{kind}/{sid}"
                    out_ref = Ref(kind, sid)
            else:
                target = f"{kind}/{sid}"
                out_ref = Ref(kind, sid)

        for field_name, value in fields.items():
            full_pred = field_name if "." in field_name else f"{kind}.{field_name}"
            if full_pred in skip_key_preds:
                continue
            if isinstance(value, list):
                for item in value:
                    wire = self._wire_raw_value(item)
                    self._changes.append(
                        AddChange(
                            subject=target,
                            field=field_name,
                            value=wire,
                            evidence=evidence,
                            based_on=pins,
                            role=role,
                        )
                    )
            else:
                wire = self._wire_raw_value(value)
                self._changes.append(
                    SetChange(
                        subject=target,
                        field=field_name,
                        value=wire,
                        evidence=evidence,
                        based_on=pins,
                        role=role,
                    )
                )
        self._ensure_claim_because_for_new_changes(
            start_len,
            docs_len=docs_len,
            minted_len=minted_len,
            active_labels_snapshot=active_labels_snapshot,
            created_snapshot=created_snapshot,
            pending_snapshot=pending_snapshot,
            label_counter=label_counter,
        )
        if key_parts:
            # A typed dependent can refer to this raw label. Resolve it only after
            # staging succeeds, so rollback cannot leave an alias for a reused label.
            existing_sid = self._resolve_existing_subject_id(kind, None, key_parts)
            if existing_sid is not None:
                self._existing_label_targets[label] = f"{kind}/{existing_sid}"
        return out_ref

    def put_raw(
        self,
        kind: str,
        subject_id: str | None = None,
        fields: Mapping[str, Any] | None = None,
        *,
        cite: CiteInput | Sequence[CiteInput] | None = None,
        based_on: Any = None,
        role: WriteRole | None = None,
        create_key: Mapping[str, Any] | None = None,
        **extra_fields: Any,
    ) -> Ref[Any]:
        """Dynamic escape hatch for writing untyped/generic subject records."""
        merged = {**(dict(fields) if fields else {}), **extra_fields}
        return self._write_raw(
            kind,
            subject_id,
            merged,
            cite=cite,
            based_on=based_on,
            role=role,
            create_key=create_key,
            create_if_absent=True,
        )

    def update_raw(
        self,
        kind: str,
        subject_id: str | Ref[Any],
        fields: Mapping[str, Any] | None = None,
        *,
        cite: CiteInput | Sequence[CiteInput] | None = None,
        based_on: Any = None,
        role: WriteRole | None = None,
        **extra_fields: Any,
    ) -> Ref[Any]:
        """Dynamic escape hatch for partially patching untyped/generic subjects."""
        if isinstance(subject_id, Ref):
            _assert_ref_owned(subject_id, owner_tx_id=self._tx_id)
        sid = _bare_subject_id(kind, subject_id)
        merged = {**(dict(fields) if fields else {}), **extra_fields}
        return self._write_raw(
            kind,
            sid,
            merged,
            cite=cite,
            based_on=based_on,
            role=role,
            create_key=None,
            create_if_absent=False,
        )

    def stage(
        self,
        pipeline: Any,
        *,
        bindings: Mapping[str, str] | None = None,
        provider: Any = None,
        operation: str | None = None,
        parameters: Mapping[str, Any] | None = None,
        mandate: Literal["settle", "propose", "none"] | None = None,
        allow_create: bool | Sequence[str | type[Subject]] | None = None,
        expires: Any = None,
        expires_at: Any = None,
        valid_from: Any = None,
        schedule: Any = None,
        carry_lines: bool = True,
        renew_mandate: bool = False,
        replace_mandate: str | None = None,
        scope: Literal["preserve", "from_pipeline"] | Sequence[Any] | None = None,
        line_name: str | None = None,
        mandate_name: str | None = None,
        trigger_name: str | None = None,
        findings: Any = None,
        enable: bool = False,
        code: str | Path | None = None,
        fn_name: str | None = None,
        provider_name: str | None = None,
        lock: str | Path | None = None,
        dependency_wheels: Sequence[str | Path] = (),
        wheelhouse: str | Path | None = None,
        offline: bool = False,
        extras: Sequence[str] = (),
        wheel_source: str | Path | None = None,
        expect_new: bool = False,
        expect_existing: bool = False,
        _cli_target: str | None = None,
        _stage_plan_out: list[Any] | None = None,
    ) -> Tx:
        """Stage a ``Pipeline`` for registration or single-tx succession inside this tx.

        Pass ``code=Path('...py' | '...whl')`` (or omit ``code=`` when ``fn=`` is a clean
        single-file stdlib reducer) to bundle pipeline code + Provider + Procedure + Line +
        Mandate in one atomic governed proposal. Pass ``replace_mandate="old_mandate",
        mandate_name="new_mandate", expires=...`` (or call ``tx.retire_mandate("old_mandate")``
        before ``tx.stage(..., mandate_name=...)``) to retire an old Mandate and mint a fresh
        replacement pinned to the succeeded Line in one governed proposal. Pass ``enable=True``
        to call ``enable_line()`` post-commit only when this transaction lands cleanly (never
        when ``awaiting_approval`` or ``dry_run``).
        """
        self._ensure_open()
        from cruxible_client.authoring.pipeline import (
            PipelineError,
            _expected_pipeline_coordinate,
            _merge_staged_pipeline_definitions,
            compile_pipeline_definitions,
        )
        from cruxible_client.authoring.pipeline_staging import _model_scope
        from cruxible_client.contracts.authoring.inputs import (
            ClaimTypeInput,
            ClaimTypeSuccessionInput,
            LineInput,
            ProcedureMandateInput,
        )

        prior_retired_mandates = frozenset(
            d.name for d in self._definitions if isinstance(d, ProcedureMandateInput) and d.retire
        )
        resolved_pipes: list[Any] = []
        staged_resolved_out: list[ResolvedAuthoringMap] = []
        name, defs = compile_pipeline_definitions(
            self._cx,
            pipeline,
            bindings=bindings,
            provider=provider,
            operation=operation,
            parameters=parameters,
            mandate=mandate,
            allow_create=allow_create,
            expires=expires,
            expires_at=expires_at,
            valid_from=valid_from,
            schedule=schedule,
            carry_lines=carry_lines,
            renew_mandate=renew_mandate,
            replace_mandate=replace_mandate,
            scope=scope if scope is None or isinstance(scope, str) else _model_scope(scope),
            line_name=line_name,
            mandate_name=mandate_name,
            trigger_name=trigger_name,
            findings=findings,
            prior_retired_mandates=prior_retired_mandates,
            code=code,
            fn_name=fn_name,
            provider_name=provider_name,
            lock=lock,
            dependency_wheels=dependency_wheels,
            wheelhouse=wheelhouse,
            offline=offline,
            extras=extras,
            wheel_source=wheel_source,
            pending_definitions=tuple(self._definitions),
            dry_run=self._dry_run,
            expect_new=expect_new,
            expect_existing=expect_existing,
            _cli_target=_cli_target,
            _grant_preview_out=self._grant_previews,
            _resolved_pipe_out=resolved_pipes,
            _resolved_out=staged_resolved_out,
            _stage_plan_out=_stage_plan_out,
        )
        effective_pipe = resolved_pipes[-1] if resolved_pipes else pipeline
        if enable:
            staged_line_names = [d.name for d in defs if isinstance(d, LineInput)]
            if not staged_line_names:
                raise PipelineError(
                    f"tx.stage({name!r}, enable=True) requires staging or carrying a Line "
                    "(pass code=/provider=/bindings=/line_name= on initial registration, or "
                    "carry_lines=True on succession)."
                )
            if line_name is not None:
                selected_line = line_name.removeprefix("Line:")
                if selected_line not in staged_line_names:
                    raise PipelineError(
                        f"tx.stage({name!r}, line_name={line_name!r}, enable=True) did not stage "
                        f"Line {selected_line!r}; staged Lines: {', '.join(staged_line_names)}."
                    )
                enable_targets = [selected_line]
            elif len(staged_line_names) == 1:
                enable_targets = staged_line_names
            else:
                raise PipelineError(
                    f"tx.stage({name!r}, enable=True) is ambiguous across multiple carried Lines "
                    f"({', '.join(staged_line_names)}): pass line_name='<name>' to enable one "
                    "Line, or call cx.line(name).enable() explicitly after commit."
                )
            for lname in enable_targets:
                if lname not in self._lines_to_enable:
                    self._lines_to_enable.append(lname)
        merged_defs = _merge_staged_pipeline_definitions(
            self._definitions,
            defs,
            pipeline=effective_pipe,
            auto_input_capture_contracts=self._auto_input_capture_contracts,
        )
        self._definitions.extend(merged_defs)
        # Keep staged ClaimType views in self._resolved aligned if pipeline staging
        # merged an additive derived CaptureContract evidence rule into a staged ClaimType.
        if len(self._resolved) > 0:
            updated_cts: dict[str, ClaimType] = {}
            for defn in self._definitions:
                if isinstance(defn, ClaimTypeInput):
                    updated_cts[defn.claim_type.predicate] = defn.claim_type
                elif isinstance(defn, ClaimTypeSuccessionInput):
                    updated_cts[defn.successor.predicate] = defn.successor
            synced_items: list[ResolvedAuthoringDefinition] = []
            changed_resolved = False
            for item in self._resolved._items:  # noqa: SLF001
                if isinstance(item, ResolvedClaimType) and item.predicate in updated_cts:
                    new_ct = updated_cts[item.predicate]
                    if new_ct != item.claim_type:
                        changed_resolved = True
                        synced_items.append(
                            ResolvedClaimType(
                                claim_type=new_ct,
                                action=item.action,
                                attribution=item.attribution,
                                coordinate=item.coordinate,
                                base_coordinate=item.base_coordinate,
                                predecessor=item.predecessor,
                                policy_deltas=compute_claim_type_policy_deltas(
                                    item.predecessor, new_ct
                                ),
                            )
                        )
                        continue
                synced_items.append(item)
            if changed_resolved:
                self._resolved = ResolvedAuthoringMap(
                    tuple(synced_items),
                    coordinate=self._resolved.coordinate,
                    base_coordinate=self._resolved.base_coordinate,
                )
        if staged_resolved_out:
            self._resolved = self._resolved.merge(staged_resolved_out[-1])
        if name not in self._pipelines:
            self._pipelines.append(name)
        self._staged_pipelines.append(
            (effective_pipe, _expected_pipeline_coordinate(effective_pipe))
        )
        return self

    def retire_mandate(self, mandate_name: str) -> Tx:
        """Retire an accepted ``ProcedureMandate`` inside this atomic transaction."""
        self._ensure_open()
        from cruxible_client.contracts.authoring.inputs import ProcedureMandateInput

        clean_name = mandate_name.removeprefix("ProcedureMandate:").removeprefix("Mandate:")
        self._definitions.append(
            ProcedureMandateInput(
                kind="procedure_mandate",
                name=clean_name,
                retire=True,
            )
        )
        return self

    def renew_mandate(
        self,
        mandate_name: str,
        *,
        line_name: str | None = None,
        preserve_scope: bool = True,
        expires: Any = None,
        expires_at: Any = None,
        valid_from: Any = None,
        grants: Literal["propose", "settle"] | None = None,
        scope: Sequence[MandateScopeAuthoring | Mapping[str, Any]] | None = None,
        subject_creation: Sequence[_KindSelector] | None = None,
        allow_create: bool | Sequence[str | type[Subject]] | None = None,
        subjects: Literal["expected"] | None = None,
        suspended: bool | None = None,
    ) -> Tx:
        """Renew an accepted ``ProcedureMandate`` in place inside this atomic transaction.

        Requires explicit ``expires=`` or ``expires_at=`` (no silent default or span copy).
        When ``line_name`` is omitted, resolves the Mandate's current Line automatically.
        """
        self._ensure_open()
        from cruxible_client.authoring.automation import _plan_mandate_renewal
        from cruxible_client.authoring.pipeline import PipelineError
        from cruxible_client.authoring.sdk import _get_coordinate
        from cruxible_client.contracts.procedure_mandates import ProcedureMandate

        if allow_create is not None and subject_creation is not None:
            raise ValueError(
                "tx.renew_mandate() accepts either allow_create= or subject_creation=, not both"
            )
        from cruxible_client.authoring.pipeline_staging import _model_scope

        resolved_scope = None if scope is None else _model_scope(scope)
        resolved_sc: Sequence[str] | None = (
            None if subject_creation is None else tuple(_kind_name(k) for k in subject_creation)
        )
        if allow_create is not None:
            if allow_create is True:
                raise ValueError(
                    "tx.renew_mandate(allow_create=...) expects False or Subject kind names/"
                    "classes (not bare True)."
                )
            if allow_create is False:
                resolved_sc = ()
            elif isinstance(allow_create, str):
                resolved_sc = (allow_create,)
            elif isinstance(allow_create, type) and issubclass(allow_create, Subject):
                resolved_sc = (allow_create.subject_kind(),)
            else:
                resolved_sc = tuple(
                    item.subject_kind()
                    if isinstance(item, type) and issubclass(item, Subject)
                    else str(item)
                    for item in allow_create
                )

        if expires is None and expires_at is None:
            raise PipelineError(
                "Mandate renewal requires an explicit expires= (duration such as 'P30D' or "
                "timedelta) or expires_at= (UTC datetime); no default validity window or "
                "previous-span copy is applied."
            )

        clean_mandate = mandate_name.removeprefix("ProcedureMandate:").removeprefix("Mandate:")
        resolved_line = None if line_name is None else line_name.removeprefix("Line:")
        # Read the grant and its Line at the transaction's selected coordinate.
        # Pin unguarded renewals to that read so a concurrent grant change must
        # pass the normal optimistic definition check at commit.
        proof_res = self._cx._get(
            f"ProcedureMandate:{clean_mandate}",
            "proof",
            None,
            self._at if isinstance(self._at, AcceptedCoordinate) else None,
            at_text=self._at if isinstance(self._at, str) and self._at != "head" else None,
        )
        coord = _get_coordinate(proof_res)
        proof = proof_res.proof if isinstance(proof_res.proof, Mapping) else None
        env = proof.get("envelope") if isinstance(proof, Mapping) else None
        if not isinstance(env, Mapping):
            raise PipelineError(
                f"ProcedureMandate {clean_mandate!r} is not accepted; pass an accepted "
                "Mandate name."
            )
        current = ProcedureMandate.model_validate(env)
        mandate_input = _plan_mandate_renewal(
            self._cx,
            line_name=resolved_line or current.line.target.name,
            mandate_name=clean_mandate,
            coordinate=coord,
            preserve_scope=preserve_scope,
            expires=expires,
            expires_at=expires_at,
            valid_from=valid_from,
            grants=grants,
            scope=resolved_scope,
            subject_creation=resolved_sc,
            subjects=subjects,
            suspended=suspended,
        )
        if self._at is None or self._at == "head":
            self._at = coord
        self._definitions.append(mandate_input)
        return self

    def note(
        self,
        file: str,
        *,
        text: str,
        about: Sequence[str | Ref[Any]],
        heading: str | None = None,
        under: str | tuple[str, ...] | None = None,
    ) -> Tx:
        """Append a Markdown section to ``file`` and link it ``about`` Subjects atomically."""
        from cruxible_client.authoring.sdk import _note_append
        from cruxible_client.contracts.write import AboutChange

        self._ensure_open()
        note_ref = f"note_{len(self._docs) + 1}"
        doc_change = _note_append(file, under=under, text=text, heading=heading).model_copy(
            update={"id": note_ref}
        )
        targets: list[str | CreatedSubject] = []
        for item in about:
            if isinstance(item, Ref):
                _assert_ref_owned(item, owner_tx_id=self._tx_id)
                if (
                    item._target is not None
                    and isinstance(item._target, CreatedSubject)
                    and item._target.created in self._active_labels
                ):
                    targets.append(item._target)
                elif item._pending_key is not None and item._pending_key in self._pending_refs:
                    targets.append(self._pending_refs[item._pending_key])
                else:
                    pending = self._pending_refs.get(str(item))
                    targets.append(pending if pending is not None else str(item))
            else:
                raw_target = str(item)
                pending = self._pending_refs.get(raw_target)
                if pending is not None:
                    targets.append(pending)
                    continue
                if "/" in raw_target:
                    try:
                        t_kind, t_sid = normalize_subject_ref(raw_target)
                    except ValueError:
                        targets.append(raw_target)
                        continue
                    canonical = f"{t_kind}/{t_sid}"
                    pending = self._pending_refs.get(canonical)
                    if pending is not None:
                        targets.append(pending)
                        continue
                    from cruxible_client.contracts.subject_kinds import render_key_slug

                    slug_key = (t_kind, render_key_slug((t_sid,)))
                    if slug_key in self._note_slugs and self._note_slugs[slug_key] is None:
                        raise ValueError(
                            f"ambiguous same-transaction Subject {raw_target!r}: multiple keys "
                            "render to this slug. Pass the Ref returned by tx.put() in about=."
                        )
                    created_label = self._created_labels.get(
                        (t_kind, t_sid)
                    ) or self._note_slugs.get(slug_key)
                    if created_label is not None and created_label in self._active_labels:
                        targets.append(CreatedSubject(created=created_label))
                        continue
                targets.append(raw_target)
        self._docs.append(doc_change)
        self._changes.append(AboutChange(ref=note_ref, subjects=tuple(targets)))
        return self

    def append_section(
        self,
        file: str,
        *,
        text: str,
        under: str | Sequence[str] | None = None,
        heading: str | None = None,
        id: str | None = None,
    ) -> Tx:
        """Append a Markdown section to ``file`` atomically within this transaction."""
        from cruxible_client.authoring.sdk import _under
        from cruxible_client.contracts.write import AppendSection

        self._ensure_open()
        if under is None:
            op = AppendSection(id=id, file=file, text=text, heading=heading)
        else:
            op = AppendSection(id=id, file=file, under=_under(under), text=text, heading=heading)
        self._docs.append(op)
        return self

    def replace_section(
        self,
        file: str,
        section: str | Sequence[str],
        *,
        text: str,
        expect: str | None = None,
        heading: str | None = None,
        id: str | None = None,
    ) -> Tx:
        """Replace a Markdown section in ``file`` atomically within this transaction."""
        from cruxible_client.authoring.sdk import _under
        from cruxible_client.contracts.write import ReplaceSection

        self._ensure_open()
        self._docs.append(
            ReplaceSection(
                id=id,
                file=file,
                section=_under(section),
                text=text,
                expect=expect,
                heading=heading,
            )
        )
        return self

    @overload
    def migrate_claim_type(
        self,
        predicate: _PredicateSelector,
        *,
        from_model: type[Subject] | None = None,
        members: Sequence[str] | None = None,
        ordered: bool | None = None,
        value: FieldType | str | Mapping[str, Any] | None = None,
        cardinality: Literal["one", "many"] | None = None,
        allowed_subject_kinds: Sequence[_KindSelector] | None = None,
        permitted_roles: Sequence[ClaimRole] | None = None,
        default_role: ClaimRole | _ClearType | None | _UnsetType = _UNSET,
        policy: ClaimPolicy | Mapping[str, Any] | None = None,
        description: str | _ClearType | None | _UnsetType = _UNSET,
        member_descriptions: Mapping[str, str] | _ClearType | None | _UnsetType = _UNSET,
        dispositions: Mapping[Any, Any] | None = None,
        carry_unspecified: bool = True,
    ) -> Tx: ...

    @overload
    def migrate_claim_type(
        self,
        predicate: type[Subject],
        field: str,
        *,
        from_model: type[Subject] | None = None,
        members: Sequence[str] | None = None,
        ordered: bool | None = None,
        value: FieldType | str | Mapping[str, Any] | None = None,
        cardinality: Literal["one", "many"] | None = None,
        allowed_subject_kinds: Sequence[_KindSelector] | None = None,
        permitted_roles: Sequence[ClaimRole] | None = None,
        default_role: ClaimRole | _ClearType | None | _UnsetType = _UNSET,
        policy: ClaimPolicy | Mapping[str, Any] | None = None,
        description: str | _ClearType | None | _UnsetType = _UNSET,
        member_descriptions: Mapping[str, str] | _ClearType | None | _UnsetType = _UNSET,
        dispositions: Mapping[Any, Any] | None = None,
        carry_unspecified: bool = True,
    ) -> Tx: ...

    def migrate_claim_type(
        self,
        predicate: _PredicateSelector | type[Subject],
        field: str | None = None,
        *,
        from_model: type[Subject] | None = None,
        members: Sequence[str] | None = None,
        ordered: bool | None = None,
        value: FieldType | str | Mapping[str, Any] | None = None,
        cardinality: Literal["one", "many"] | None = None,
        allowed_subject_kinds: Sequence[_KindSelector] | None = None,
        permitted_roles: Sequence[ClaimRole] | None = None,
        default_role: ClaimRole | _ClearType | None | _UnsetType = _UNSET,
        policy: ClaimPolicy | Mapping[str, Any] | None = None,
        description: str | _ClearType | None | _UnsetType = _UNSET,
        member_descriptions: Mapping[str, str] | _ClearType | None | _UnsetType = _UNSET,
        dispositions: Mapping[Any, Any] | None = None,
        carry_unspecified: bool = True,
    ) -> Tx:
        """Migrate an accepted ClaimType with dependent dispositions and sibling preservation.

        Use ``dry_run=True`` on ``cx.tx(...)`` to preview ``receipt.affected_claims`` and
        ``receipt.resolved[predicate]`` without creating a proposal or writing ledger state.
        A model field selects the predicate only. Pass ``from_model=Successor``
        to take the value type (or enum members) from its matching field.
        Omitted ClaimType policy siblings are preserved via RFC 7396 merge-patch.
        """
        from cruxible_client.authoring.claim_type_migrations import stage_claim_type_migration

        return stage_claim_type_migration(
            self,
            predicate,
            field,
            from_model=from_model,
            members=members,
            ordered=ordered,
            value=value,
            cardinality=cardinality,
            allowed_subject_kinds=allowed_subject_kinds,
            permitted_roles=permitted_roles,
            default_role=default_role,
            policy=policy,
            description=description,
            member_descriptions=member_descriptions,
            dispositions=dispositions,
            carry_unspecified=carry_unspecified,
        )

    @overload
    def retire_claim_type(
        self,
        predicate: _PredicateSelector,
        *,
        reason: ClaimRetirementReason = "superseded",
        dispositions: ClaimRetirementReason | str | Mapping[Any, Any] | None = None,
    ) -> Tx: ...

    @overload
    def retire_claim_type(
        self,
        predicate: type[Subject],
        field: str,
        *,
        reason: ClaimRetirementReason = "superseded",
        dispositions: ClaimRetirementReason | str | Mapping[Any, Any] | None = None,
    ) -> Tx: ...

    def retire_claim_type(
        self,
        predicate: _PredicateSelector | type[Subject],
        field: str | None = None,
        *,
        reason: ClaimRetirementReason = "superseded",
        dispositions: ClaimRetirementReason | str | Mapping[Any, Any] | None = None,
    ) -> Tx:
        """Retire an accepted ClaimType and dispose all live Claims atomically.

        Use ``dry_run=True`` on ``cx.tx(...)`` to preview ``receipt.affected_claims`` and
        ``receipt.resolved[predicate]`` without writing proposals or ledger state.
        """
        from cruxible_client.authoring.claim_type_migrations import stage_claim_type_retirement

        return stage_claim_type_retirement(
            self,
            predicate,
            field,
            reason=reason,
            dispositions=dispositions,
        )

    def _compiled_authoring_origins(
        self,
    ) -> dict[str, dict[str, Literal["explicit", "defaulted", "inferred", "inherited"]]]:
        from cruxible_client.contracts.authoring.inputs import (
            LineInput,
            ProcedureInput,
            ProcedureMandateInput,
            ProviderCodeInput,
        )
        from cruxible_client.contracts.claim_types import claim_type_path
        from cruxible_client.contracts.procedure_mandates import procedure_mandate_path
        from cruxible_client.contracts.procedures.artifacts import procedure_path
        from cruxible_client.contracts.procedures.line_specs import line_spec_path
        from cruxible_client.contracts.subject_kinds import subject_kind_path

        staged_procs: set[str] = set()
        staged_lines: set[str] = set()
        staged_mandates: set[str] = set()
        staged_providers: set[str] = set()
        for defn in self._definitions:
            if isinstance(defn, ProcedureInput):
                if defn.spec.procedure:
                    staged_procs.add(defn.spec.procedure)
            elif isinstance(defn, LineInput):
                staged_lines.add(defn.name)
            elif isinstance(defn, ProcedureMandateInput):
                staged_mandates.add(defn.name)
            elif isinstance(defn, ProviderCodeInput):
                staged_providers.add(defn.provider_name)

        origins: dict[
            str, dict[str, Literal["explicit", "defaulted", "inferred", "inherited"]]
        ] = {}
        for item in self._resolved._items:  # noqa: SLF001
            if item.action == "unchanged":
                continue
            if isinstance(item, ResolvedClaimType):
                origins[claim_type_path(item.predicate)] = dict(item.attribution)
            elif isinstance(item, ResolvedSubjectKind):
                origins[subject_kind_path(item.subject_kind)] = dict(item.attribution)
            elif isinstance(item, ResolvedProcedure) and item.name in staged_procs:
                origins[procedure_path(item.name)] = dict(item.attribution)
            elif isinstance(item, ResolvedLine) and item.name in staged_lines:
                origins[line_spec_path(item.name)] = dict(item.attribution)
            elif isinstance(item, ResolvedProcedureMandate) and item.name in staged_mandates:
                origins[procedure_mandate_path(item.name)] = dict(item.attribution)
            elif isinstance(item, ResolvedProvider) and item.provider_name in staged_providers:
                origins[f"providers/{item.provider_name}/__staged__.json"] = dict(item.attribution)
        return origins

    def _with_procedure_diagnostics(self, outcome: WriteOutcome) -> WriteOutcome:
        """Supplement a refused dry run using only the schema already in this transaction.

        Daemon lowering can stop at the first fault in a Procedure. Keep that
        refusal and its repairs intact, including the original transport outcome.
        """
        from pydantic import ValidationError

        from cruxible_client.authoring.procedures import preview_procedure_spec
        from cruxible_client.contracts.authoring.inputs import ProcedureInput
        from cruxible_client.contracts.authoring.models import (
            MAX_DIAGNOSTICS,
            AuthoringDiagnostic,
            DiagnosticFrontier,
            RepairAlternative,
        )

        frontier = outcome.frontier
        if frontier is None or not frontier.frontier_complete:
            return outcome
        diagnostics = {(d.stage, d.code, d.offending_element): d for d in frontier.diagnostics}
        reported = {(d.code, d.message) for d in frontier.diagnostics}
        complete = True
        for member in self._definitions:
            if not isinstance(member, ProcedureInput) or member.retire:
                continue
            preview = preview_procedure_spec(
                member.spec,
                subject_kinds=self._staged_subject_kinds,
                claim_types=self._staged_claim_types,
            )
            for error in preview.errors:
                code = f"cruxible.authoring.{error.code}"
                if (code, error.message) in reported:
                    continue
                path = f"Procedure:{member.spec.procedure}"
                if error.step:
                    path += f".steps.{error.step}"
                key = ("sdk_preflight", code, path)
                if key in diagnostics:
                    continue
                if len(diagnostics) >= MAX_DIAGNOSTICS:
                    complete = False
                    break
                repair = (
                    "Remove the explicit key Claim from the step. Subject creation writes "
                    "the key from subject.key."
                    if error.code == "claims_implicit_key_duplicate"
                    else "Correct the indicated Procedure definition and repeat the dry run."
                )
                diagnostics[key] = AuthoringDiagnostic(
                    stage=key[0],
                    code=code,
                    offending_element=path,
                    message=error.message,
                    owner="writer",
                    disposition="edit_and_retry",
                    repairs=(RepairAlternative(kind="replace_definition", description=repair),),
                )
            if not complete:
                break
        if complete and len(diagnostics) == len(frontier.diagnostics):
            return outcome
        try:
            combined = DiagnosticFrontier(
                diagnostics=tuple(diagnostics[key] for key in sorted(diagnostics)),
                blocked_checks=frontier.blocked_checks,
                frontier_complete=complete,
            )
        except ValidationError:
            # Supplemental messages can exceed the byte budget even below the count limit.
            combined = frontier.model_copy(update={"frontier_complete": False})
        return outcome.model_copy(update={"frontier": combined})

    def commit(self) -> TxReceipt:
        """Submit all staged definitions, value changes, and pipelines as one atomic proposal."""
        if self._closed:
            return self._receipt_or_raise()
        self._closed = True
        if not self._definitions and not self._changes and not self._docs and not self._sources:
            resolved_unchanged = (
                self._resolved.with_coordinate(
                    None if self._dry_run else self._schema_base_coordinate,
                    base_coordinate=self._schema_base_coordinate,
                )
                if len(self._resolved) > 0
                else self._resolved
            )
            self.receipt = TxReceipt(
                status="unchanged",
                resolved=resolved_unchanged,
                affected_claims=tuple(self._affected_claims),
            )
            return self.receipt

        from cruxible_client.contracts.write import WriteRequest

        request_at = self._at
        if self._staged_pipelines:
            from cruxible_client.authoring.pipeline import (
                PipelineStalePreviewError,
                _assert_pipeline_belongs_to,
            )

            head = self._cx._client.head(self._cx._instance_id)
            current_coord = (
                None
                if head.coordinate is None
                else AcceptedCoordinate.model_validate(head.coordinate.model_dump(mode="json"))
            )
            for staged_pipe, expected_coord in self._staged_pipelines:
                _assert_pipeline_belongs_to(self._cx, staged_pipe)
                if current_coord is not None and current_coord.git_oid != expected_coord.git_oid:
                    raise PipelineStalePreviewError(
                        staged_pipe.name,
                        previewed=expected_coord,
                        current=current_coord,
                    )
                staged_pipe._assert_coordinate_current()
            if request_at is None or request_at == "head":
                request_at = self._staged_pipelines[0][1]
        if self._observed_clear_at is not None:
            if request_at is None or request_at == "head":
                request_at = self._observed_clear_at
            else:
                req_oid = (
                    request_at.git_oid
                    if isinstance(request_at, AcceptedCoordinate)
                    else str(request_at)
                )
                clear_oid = self._observed_clear_at.git_oid
                if req_oid != clear_oid and not clear_oid.startswith(req_oid):
                    raise TxRefusalError(
                        "cruxible.write.slot_changed",
                        (
                            "Skipped empty scalar clear was observed at coordinate "
                            f"{clear_oid[:12]}, which disagrees with staged transaction "
                            f"coordinate {req_oid[:12]}."
                        ),
                        repair_line="Refresh and rebuild the transaction at the current head.",
                    )

        if self._schema_base_coordinate is not None:
            if request_at is None or request_at == "head":
                request_at = self._schema_base_coordinate
            else:
                req_oid = (
                    request_at.git_oid
                    if isinstance(request_at, AcceptedCoordinate)
                    else str(request_at)
                )
                schema_oid = self._schema_base_coordinate.git_oid
                if req_oid != schema_oid and not schema_oid.startswith(req_oid):
                    raise TxRefusalError(
                        "cruxible.write.slot_changed",
                        (
                            "Schema definitions were compiled at coordinate "
                            f"{schema_oid[:12]}, which disagrees with staged transaction "
                            f"coordinate {req_oid[:12]}."
                        ),
                        repair_line="Refresh and rebuild the transaction at the current head.",
                    )

        if self._reconcile_head_at is not None and (request_at is None or request_at == "head"):
            request_at = self._reconcile_head_at

        if request_at == "head":
            request_at = None
        request = WriteRequest(
            because=self._because,
            definitions=tuple(self._definitions),
            docs=tuple(self._docs),
            changes=tuple(self._changes),
            sources=tuple(self._sources),
            authoring_origins=self._compiled_authoring_origins(),
            dry_run=self._dry_run,
            accept=self._accept,
            at=request_at,
            surface="sdk",
            full_coordinate=True,
        )
        try:
            outcome = self._cx._write(request)
        except WriteRefusalError as err:
            refused = err.outcome
            if self._dry_run and isinstance(refused, WriteOutcome):
                refused = self._with_procedure_diagnostics(refused)
            detail = (
                err.outcome.refusal.message
                if err.outcome is not None and err.outcome.refusal is not None
                else err.detail
            )
            raise TxRefusalError(
                err.error_code,
                detail,
                change=err.change,
                candidates=err.candidates,
                repair_line=err.repair_line,
                field_path=err.field_path,
                outcome=refused,
            ) from err
        except CruxibleError as err:
            raise TxRefusalError(
                getattr(err, "error_code", "cruxible.tx.refused"),
                str(err),
                repair_line=getattr(err, "repair_line", None),
                field_path=getattr(err, "field_path", None),
            ) from err

        self._resolve_minted_refs(outcome)
        status = _map_status(outcome.status)
        claims_written = sum(
            1 for ch in outcome.changes if ch.op in ("set", "add") and not ch.already_live
        )
        claims_retired = sum(1 for ch in outcome.changes if ch.op == "retire")
        claims_rebound = len(
            {ch.revises for ch in outcome.changes if ch.op == "rebind" and not ch.already_live}
        )
        claims_repinned = sum(
            1 for ch in outcome.changes if ch.op == "repin" and not ch.already_live
        )
        eff_base_coord = self._schema_base_coordinate or (
            self._staged_pipelines[0][1] if self._staged_pipelines else None
        )
        resolved_pinned: ResolvedAuthoringMap
        if len(self._resolved) == 0:
            resolved_pinned = self._resolved
        elif status == "accepted":
            if outcome.accepted_coordinate is not None:
                resolved_pinned = hydrate_accepted_pipeline_resolved(
                    self._cx,
                    self._resolved,
                    accepted_coordinate=outcome.accepted_coordinate,
                    base_coordinate=eff_base_coord,
                )
            else:
                resolved_pinned = self._resolved.with_coordinate(
                    outcome.accepted_coordinate,
                    base_coordinate=eff_base_coord,
                )
        elif status == "unchanged":
            unchanged_coord = outcome.accepted_coordinate or eff_base_coord
            if unchanged_coord is not None:
                resolved_pinned = hydrate_accepted_pipeline_resolved(
                    self._cx,
                    self._resolved,
                    accepted_coordinate=unchanged_coord,
                    base_coordinate=eff_base_coord,
                    unchanged=True,
                    pin_coordinate=not self._dry_run,
                )
            else:
                resolved_pinned = self._resolved.with_coordinate(
                    None,
                    base_coordinate=eff_base_coord,
                )
        else:
            resolved_pinned = self._resolved.with_coordinate(
                None,
                base_coordinate=eff_base_coord,
            )
            if self._dry_run and outcome.pipeline_preview is not None:
                resolved_pinned = resolved_pinned._with_preview_pins(outcome.pipeline_preview)
        # Only the bound Line knows the Provider artifact pin. A dry-run
        # build key alone cannot establish it. Multiple derivations may share
        # one Provider, but never guess when distinct Providers are bound.
        grants = []
        for grant in self._grant_previews:
            line = resolved_pinned.get_line(grant.line_name)
            if line is not None and line.artifact is not None:
                pins = {
                    binding.build.artifact_digest
                    for slot, binding in line.artifact.bindings.items()
                    if slot == "reduce" or slot.startswith("derive_")
                }
                if len(pins) == 1:
                    grant = replace(grant, provider_digest=next(iter(pins)))
            grants.append(grant)
        self.receipt = TxReceipt(
            status=status,
            coordinate=outcome.accepted_coordinate or outcome.coordinate,
            proposal_id=None if outcome.proposal is None else outcome.proposal.proposal_id,
            definitions=outcome.definitions_applied or len(self._definitions),
            subjects=outcome.subjects_added,
            claims_written=claims_written,
            claims_retired=claims_retired,
            claims_rebound=claims_rebound,
            claims_repinned=claims_repinned,
            pipelines=tuple(self._pipelines),
            warnings=outcome.warnings,
            retained_citations_omitted=outcome.retained_citations_omitted or 0,
            outcome=outcome,
            resolved=resolved_pinned,
            affected_claims=tuple(self._affected_claims),
            grants=tuple(grants),
        )
        if self._lines_to_enable and status == "accepted":
            landed_at = (
                outcome.accepted_coordinate.git_oid
                if outcome.accepted_coordinate is not None
                else None
            )
            enabled: list[str] = []
            for idx, lname in enumerate(self._lines_to_enable):
                try:
                    self._cx._client.enable_line(self._cx._instance_id, lname, at=landed_at)
                except Exception as err:
                    remaining = list(self._lines_to_enable[idx:])
                    coord_str = (
                        self.receipt.coordinate.git_oid[:12]
                        if self.receipt.coordinate is not None
                        else "unknown"
                    )
                    detail = (
                        f"Transaction accepted at {coord_str} (tx.receipt is populated), "
                        f"but enabling Line {lname!r} failed: {err}. "
                        f"Enabled: {enabled}; remaining: {remaining}. "
                        f"Retry only `cx.line({lname!r}).enable()`."
                    )
                    raise TxRefusalError(
                        getattr(err, "error_code", "cruxible.tx.post_accept_enable_failed"),
                        detail,
                        repair_line=f"cx.line({lname!r}).enable()",
                    ) from err
                enabled.append(lname)
        return self.receipt

    def _receipt_or_raise(self) -> TxReceipt:
        if self.receipt is None:
            if self._aborted:
                raise TxRefusalError(
                    "cruxible.tx.aborted",
                    "Transaction was aborted before commit and cannot be committed.",
                    repair_line=(
                        "Open a new cx.tx(...) transaction instead of reusing an aborted one."
                    ),
                )
            raise TxRefusalError(
                "cruxible.tx.already_closed",
                "Transaction is already closed without a receipt and cannot be committed again.",
                repair_line="Open a new cx.tx(...) transaction instead of reusing a closed one.",
            )
        return self.receipt

    def _resolve_minted_refs(self, outcome: WriteOutcome) -> None:
        if not self._minted_ref_objects:
            return
        non_exp_reqs = [
            ch for ch in self._changes if not isinstance(ch, RebindChange | RepinChange)
        ]
        non_exp_outs = [ch for ch in outcome.changes if ch.op not in ("rebind", "repin")]
        by_label: dict[str, str] = {}
        if len(non_exp_reqs) == len(non_exp_outs):
            for ch_req, ch_out in zip(non_exp_reqs, non_exp_outs, strict=True):
                if (
                    isinstance(ch_req, CreateChange)
                    and ch_out.op == "create"
                    and ch_out.subject is not None
                ):
                    by_label[ch_req.label] = ch_out.subject
        for label, ref_obj in self._minted_ref_objects:
            assigned = by_label.get(label)
            if assigned is not None and "/" in assigned:
                kind, sid = normalize_subject_ref(assigned)
                object.__setattr__(ref_obj, "_kind", kind)
                object.__setattr__(ref_obj, "_id", sid)
                object.__setattr__(ref_obj, "_pending_key", None)
                object.__setattr__(ref_obj, "_target", None)
                object.__setattr__(ref_obj, "_owner_tx_id", None)


def _map_status(wire_status: str) -> TxStatus:
    if wire_status == "accepted":
        return "accepted"
    if wire_status == "unchanged":
        return "unchanged"
    if wire_status == "awaiting_approval":
        return "proposed"
    if wire_status == "would_await_approval":
        return "would_await_approval"
    return "would_accept"


__all__ = [
    "Tx",
    "TxReceipt",
    "TxRefusalError",
    "TxStatus",
    "list_subjects",
    "read_subject",
]
