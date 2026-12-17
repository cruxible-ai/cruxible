"""High-level SDK ClaimType migration and retirement with preview and sibling-policy preservation.

Implements ``tx.migrate_claim_type(...)`` and ``tx.retire_claim_type(...)`` so callers
can preview (``dry_run=True``) and govern ClaimType schema evolution and retirement from
the high-level SDK with the exact same validation, merge-patch lowering, and dependent
closure semantics as ``cruxible claim-type migrate``, ``cruxible claim-type retire``,
and ``cruxible vocabulary apply``.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any, Literal, cast

from pydantic import ValidationError

from cruxible_client import contracts as api
from cruxible_client.authoring.resolved_output import (
    ResolvedAuthoringMap,
    ResolvedClaimType,
    _infer_claim_type_review_attribution,
    compute_claim_type_policy_deltas,
)
from cruxible_client.authoring.schema import (
    _UNSET,
    ClaimPolicy,
    SchemaDefinitionError,
    Subject,
    _claim_type_content_digest,
    _ClearType,
    _kind_name,
    _KindSelector,
    _predicate_name,
    _PredicateSelector,
    _UnsetType,
)
from cruxible_client.contracts.artifacts import ArtifactIdentity, ArtifactLifecycle
from cruxible_client.contracts.authoring.inputs import (
    AuthoringObjectInput,
    AuthoringSourceInput,
    ClaimInput,
    ClaimTypeSuccessionInput,
    ExistingCaptureInput,
    LiteralObjectInput,
    SelfSourceInput,
    SubjectObjectInput,
)
from cruxible_client.contracts.authoring.models import ClaimTypeSuccessionDependent
from cruxible_client.contracts.canonical_forms import is_canonical_literal
from cruxible_client.contracts.claim_type_inputs import (
    ClaimTypeInputRecord,
    ValueOrigin,
    lower_claim_type_input_with_attribution,
)
from cruxible_client.contracts.claim_type_structure import ClaimRole
from cruxible_client.contracts.claim_types import (
    ClaimInverseObjectKey,
    ClaimInverseObjectKeyPart,
    ClaimType,
    claim_type_digest,
    claim_type_path,
    render_claim_type,
    retired_successor,
)
from cruxible_client.contracts.claims import (
    ClaimArtifact,
    ClaimRetirementReason,
    LiteralClaimObject,
    NoneClaimObject,
    SubjectClaimObject,
)
from cruxible_client.contracts.compact_query import (
    QUERY_MAX_LIMIT,
    QueryFilterExists,
    QueryFilterIn,
    QueryRequest,
)
from cruxible_client.contracts.errors import FormatError
from cruxible_client.contracts.get_reads import GET_BATCH_MAX_REFS, GetBatchRequest
from cruxible_client.contracts.primitives import canonical_json
from cruxible_client.contracts.projection import AcceptedCoordinate
from cruxible_client.contracts.shapes import (
    EnumType,
    FieldInvalid,
    FieldType,
    SubjectType,
    check_value,
    coerce_field_type,
    value_members,
)
from cruxible_client.contracts.sql_read import SQL_MAX_LIMIT, SqlReadRequest

if TYPE_CHECKING:  # pragma: no cover - typing only
    from cruxible_client.authoring.sdk import Cruxible
    from cruxible_client.authoring.tx import Tx

_RETIRE_REASONS: frozenset[str] = frozenset({"superseded", "was-wrong", "was-rescinded"})
_QUERY_IN_MAX_VALUES = 256


@dataclass(frozen=True)
class AffectedClaimDisposition:
    """One live Claim affected by a ClaimType migration or retirement."""

    claim_id: str
    subject: str
    predicate: str
    current_value: Any
    disposition: Literal["re_author", "retire", "carry"]
    new_value: Any = None
    reason: ClaimRetirementReason | None = None
    capture: str | None = None

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "claim_id": self.claim_id,
            "subject": self.subject,
            "predicate": self.predicate,
            "current_value": self.current_value,
            "disposition": self.disposition,
        }
        if self.disposition == "re_author":
            data["new_value"] = self.new_value
            if self.capture is not None:
                data["capture"] = self.capture
        if self.reason is not None:
            data["reason"] = self.reason
        return data

    def __str__(self) -> str:
        if self.disposition == "re_author":
            return (
                f"{self.claim_id} ({self.subject}#{self.predicate}): "
                f"{self.current_value!r} -> {self.new_value!r}"
            )
        if self.disposition == "retire":
            return (
                f"{self.claim_id} ({self.subject}#{self.predicate}={self.current_value!r}): "
                f"retire ({self.reason})"
            )
        return f"{self.claim_id} ({self.subject}#{self.predicate}={self.current_value!r}): carry"


@dataclass(frozen=True)
class _ParsedDisposition:
    action: Literal["re_author", "retire", "carry"]
    target_value: Any = None
    reason: ClaimRetirementReason | None = None


def _refusal(
    code: str,
    message: str,
    *,
    field_path: str | None = None,
    repair_line: str | None = None,
) -> Any:
    from cruxible_client.authoring.tx import TxRefusalError

    return TxRefusalError(code, message, field_path=field_path, repair_line=repair_line)


def _is_clear(value: object) -> bool:
    return isinstance(value, _ClearType) or value is None


def _parse_disposition_spec(raw: Any, *, key_label: str) -> _ParsedDisposition:
    """Parse one disposition entry into a canonical action.

    Supported forms:
    - ``"becomes:<value>"`` or ``{"becomes": <value>}``
    - ``"retire"``, ``"retire:<reason>"``, ``"<reason>"``, or ``{"retire": "<reason>"}``
    - ``"carry"`` or ``{"carry": True}``
    """
    if isinstance(raw, str):
        text = raw.strip()
        if text.startswith("becomes:"):
            target = text[len("becomes:") :]
            if not target:
                raise _refusal(
                    "cruxible.claim_type.migration_invalid",
                    f"Disposition for {key_label!r} has empty 'becomes:' target.",
                    field_path="dispositions",
                    repair_line="Specify a non-empty target such as 'becomes:<member>'.",
                )
            return _ParsedDisposition(action="re_author", target_value=target)
        if text == "retire":
            return _ParsedDisposition(action="retire", reason="superseded")
        if text.startswith("retire:"):
            reason = text[len("retire:") :].strip()
            if reason not in _RETIRE_REASONS:
                raise _refusal(
                    "cruxible.claim_type.migration_invalid",
                    f"Disposition for {key_label!r} has invalid retirement reason {reason!r}; "
                    "expected 'superseded', 'was-wrong', or 'was-rescinded'.",
                    field_path="dispositions",
                    repair_line=(
                        "Use 'retire:superseded', 'retire:was-wrong', or 'retire:was-rescinded'."
                    ),
                )
            return _ParsedDisposition(action="retire", reason=cast(ClaimRetirementReason, reason))
        if text in _RETIRE_REASONS:
            return _ParsedDisposition(action="retire", reason=cast(ClaimRetirementReason, text))
        if text == "carry":
            return _ParsedDisposition(action="carry")
        raise _refusal(
            "cruxible.claim_type.migration_invalid",
            f"Unsupported disposition {raw!r} for {key_label!r}.",
            field_path="dispositions",
            repair_line=(
                "Use 'becomes:<value>', 'retire:<superseded|was-wrong|was-rescinded>', "
                "'carry', or a mapping {'becomes': ...} / {'retire': ...}."
            ),
        )
    if isinstance(raw, Mapping):
        keys = set(raw.keys())
        if keys == {"becomes"}:
            return _ParsedDisposition(action="re_author", target_value=raw["becomes"])
        if keys == {"retire"}:
            reason_val = raw["retire"]
            if reason_val is True:
                return _ParsedDisposition(action="retire", reason="superseded")
            if not isinstance(reason_val, str) or reason_val not in _RETIRE_REASONS:
                raise _refusal(
                    "cruxible.claim_type.migration_invalid",
                    f"Disposition for {key_label!r} has invalid retirement reason {reason_val!r}; "
                    "expected 'superseded', 'was-wrong', or 'was-rescinded'.",
                    field_path="dispositions",
                    repair_line=(
                        "Use {'retire': 'superseded'}, {'retire': 'was-wrong'}, or "
                        "{'retire': 'was-rescinded'}."
                    ),
                )
            return _ParsedDisposition(
                action="retire", reason=cast(ClaimRetirementReason, reason_val)
            )
        if keys == {"carry"} and raw["carry"] is True:
            return _ParsedDisposition(action="carry")
        raise _refusal(
            "cruxible.claim_type.migration_invalid",
            f"Unsupported mapping disposition {dict(raw)!r} for {key_label!r}.",
            field_path="dispositions",
            repair_line="Use {'becomes': <value>}, {'retire': '<reason>'}, or {'carry': True}.",
        )
    raise _refusal(
        "cruxible.claim_type.migration_invalid",
        f"Unsupported disposition type {type(raw).__name__} for {key_label!r}.",
        field_path="dispositions",
        repair_line="Use 'becomes:<value>', 'retire:<reason>', 'carry', or a mapping.",
    )


def _subject_text_from_path(artifact_path: str) -> str:
    trimmed = artifact_path.removeprefix("subjects/").removesuffix(".json")
    kind, _, name = trimmed.rpartition("/")
    return f"{kind}/{name}"


def _claim_subject_text(claim: ClaimArtifact) -> str:
    return _subject_text_from_path(claim.statement.subject.artifact_path)


def _claim_subject_kind(claim: ClaimArtifact) -> str:
    return _claim_subject_text(claim).partition("/")[0]


def _claim_current_value(claim: ClaimArtifact) -> Any:
    obj = claim.statement.object
    if isinstance(obj, LiteralClaimObject):
        return obj.value
    if isinstance(obj, SubjectClaimObject):
        return _subject_text_from_path(obj.address.artifact_path)
    if isinstance(obj, NoneClaimObject):
        return None
    return None


def _extract_claim_id_key(raw_key: Any) -> str | None:
    """Return bare ``CLM-...`` if ``raw_key`` names a Claim ID (with or without ``Claim:``)."""
    if not isinstance(raw_key, str):
        return None
    cleaned = raw_key.strip().removeprefix("Claim:")
    return cleaned if cleaned.startswith("CLM-") else None


def query_live_claim_ids_for_predicate(
    cx: Cruxible,
    *,
    at: AcceptedCoordinate,
    predicate: str,
    subject_kinds: Sequence[str],
    enum_values: Sequence[str] | None = None,
    include_nones: bool = True,
) -> list[str]:
    """Return sorted live Claim IDs for ``predicate`` via indexed compact query.

    When ``enum_values`` is provided, queries ONLY Claims matching those values
    (O(affected Claims)), chunking beyond 256 values to stay within the wire
    ``QueryFilterIn`` cap. Otherwise uses ``QueryFilterExists`` so cost scales with
    Claims carrying ``predicate`` rather than all Subjects of those kinds.
    """
    found: set[str] = set()
    if enum_values is not None:
        unique_vals = sorted(dict.fromkeys(enum_values))
        if not unique_vals:
            return []
        filter_batches: list[QueryFilterIn | QueryFilterExists] = [
            QueryFilterIn.model_validate(
                {"field": predicate, "in": unique_vals[start : start + _QUERY_IN_MAX_VALUES]}
            )
            for start in range(0, len(unique_vals), _QUERY_IN_MAX_VALUES)
        ]
        wanted_set: set[str] | None = set(unique_vals)
    else:
        filter_batches = [QueryFilterExists(field=predicate, exists=True)]
        wanted_set = None

    buckets: tuple[str, ...] = ("claims", "nones") if include_nones else ("claims",)
    for where_filter in filter_batches:
        for kind in subject_kinds:
            cursor: str | None = None
            while True:
                page = cx._client.query(
                    cx._instance_id,
                    request=QueryRequest(
                        kind=kind,
                        where=(where_filter,),
                        select=(predicate,),
                        claims=True,
                        status=("live", "overturned", "ineligible"),
                        limit=QUERY_MAX_LIMIT,
                        cursor=cursor,
                        at=at,
                    ),
                )
                for row in page.rows:
                    for bucket_key in buckets:
                        cells = row.get(bucket_key)
                        if not isinstance(cells, Mapping):
                            continue
                        for listed in cells.values():
                            for item in cast(Iterable[Any], listed or ()):
                                claim = item if isinstance(item, Mapping) else item.model_dump()
                                cid_raw = claim.get("claim")
                                if not isinstance(cid_raw, str):
                                    continue
                                if (
                                    bucket_key == "claims"
                                    and wanted_set is not None
                                    and claim.get("value") not in wanted_set
                                ):
                                    continue
                                found.add(cid_raw.removeprefix("Claim:"))
                if not page.truncated or page.next_cursor is None:
                    break
                cursor = page.next_cursor
    return sorted(found, key=lambda item: item.encode("ascii"))


_query_claim_ids = query_live_claim_ids_for_predicate


def _query_inverse_claim_ids(
    cx: Cruxible,
    *,
    at: AcceptedCoordinate,
    predicate: str,
) -> list[str]:
    """Return sorted live inverse Claim IDs (``object_kind='none'``) for ``predicate``.

    Uses keyset-paginated read-only SQL over the indexed ``claims`` view
    (``claims_by_predicate``) at ``at`` so Subjects holding only inverse Claims
    are never omitted from ClaimType migrations or retirements.
    """
    found: list[str] = []
    after_identity = ""
    while True:
        resp = cx._client.sql(
            cx._instance_id,
            request=SqlReadRequest(
                sql=(
                    "SELECT identity FROM claims "
                    "WHERE predicate = ? AND lifecycle = 'live' AND object_kind = 'none' "
                    "AND identity > ? ORDER BY identity ASC"
                ),
                params=(predicate, after_identity),
                limit=SQL_MAX_LIMIT,
                at=at,
            ),
        )
        if not resp.rows:
            break
        last_raw: str | None = None
        for row in resp.rows:
            raw_id = row.get("identity")
            if isinstance(raw_id, str) and raw_id:
                last_raw = raw_id
                found.append(raw_id.removeprefix("Claim:"))
        if not resp.truncated or last_raw is None or last_raw == after_identity:
            break
        after_identity = last_raw
    return sorted(set(found), key=lambda item: item.encode("ascii"))


def _query_retired_claim_ids(
    cx: Cruxible,
    *,
    at: AcceptedCoordinate,
    predicate: str,
    current_digest: str,
) -> list[str]:
    """Return sorted non-live Claim IDs still pinning ``current_digest`` of ``predicate``.

    When ``carry_unspecified=False``, live Claims must all be dispositioned explicitly,
    while already-retired historical Claims can only be carried (``disposition="successor"``)
    to satisfy the daemon's reverse-pin closure check.
    """
    found: list[str] = []
    after_identity = ""
    while True:
        resp = cx._client.sql(
            cx._instance_id,
            request=SqlReadRequest(
                sql=(
                    "SELECT identity FROM claims "
                    "WHERE predicate = ? AND lifecycle <> 'live' AND claim_type_digest = ? "
                    "AND identity > ? ORDER BY identity ASC"
                ),
                params=(predicate, current_digest, after_identity),
                limit=SQL_MAX_LIMIT,
                at=at,
            ),
        )
        if not resp.rows:
            break
        last_raw: str | None = None
        for row in resp.rows:
            raw_id = row.get("identity")
            if isinstance(raw_id, str) and raw_id:
                last_raw = raw_id
                found.append(raw_id.removeprefix("Claim:"))
        if not resp.truncated or last_raw is None or last_raw == after_identity:
            break
        after_identity = last_raw
    return sorted(set(found), key=lambda item: item.encode("ascii"))


def _read_claim_artifacts(
    cx: Cruxible,
    *,
    at: AcceptedCoordinate,
    claim_ids: Sequence[str],
    allow_missing: bool = False,
) -> tuple[list[ClaimArtifact], tuple[str, ...], dict[str, str]]:
    from cruxible_client.authoring.sdk import _claim_from_public_view

    unique_ids = sorted(set(claim_ids), key=lambda item: item.encode("ascii"))
    if not unique_ids:
        return [], (), {}
    claims_by_id: dict[str, ClaimArtifact] = {}
    resolved_by_requested: dict[str, str] = {}
    missing: list[str] = []
    refs = [f"Claim:{cid}" for cid in unique_ids]
    eval_dt = datetime.fromisoformat(cx._evaluation_time())
    for start in range(0, len(refs), GET_BATCH_MAX_REFS):
        chunk_ids = unique_ids[start : start + GET_BATCH_MAX_REFS]
        chunk = tuple(refs[start : start + GET_BATCH_MAX_REFS])
        batch = cx._client.get_batch(
            cx._instance_id,
            request=GetBatchRequest(
                refs=chunk,
                at=at,
                evaluation_time=eval_dt,
                allow_missing=allow_missing,
                surface="sdk",
            ),
        )
        missing_set = set(batch.missing)
        missing.extend(ref.removeprefix("Claim:") for ref in batch.missing)
        present_ids = [
            req_id
            for req_id, wire_ref in zip(chunk_ids, chunk, strict=True)
            if wire_ref not in missing_set
        ]
        for req_id, result in zip(present_ids, batch.results, strict=True):
            artifact = _claim_from_public_view(
                api.ClaimViewRecord.model_validate(result.proof or {})
            )
            canonical = artifact.identity.name
            resolved_by_requested[req_id] = canonical
            claims_by_id.setdefault(canonical, artifact)
    ordered = [
        claims_by_id[cid] for cid in sorted(claims_by_id, key=lambda item: item.encode("ascii"))
    ]
    return ordered, tuple(missing), resolved_by_requested


def _ensure_accepted_claim_type(
    tx: Tx, raw_predicate: str
) -> tuple[str, ClaimType, AcceptedCoordinate]:
    predicate = raw_predicate.strip().removeprefix("ClaimType:")
    if not predicate:
        raise _refusal(
            "cruxible.claim_type.not_found",
            "ClaimType predicate must not be empty.",
            field_path="predicate",
            repair_line="Pass an accepted ClaimType predicate such as 'waiver.status'.",
        )
    accepted = tx._load_accepted_claim_types((predicate,))
    current = accepted.get(predicate)
    if current is None:
        raise _refusal(
            "cruxible.claim_type.not_found",
            f"ClaimType:{predicate} is not an accepted ClaimType.",
            field_path="predicate",
            repair_line="List accepted ClaimTypes with cx.query('ClaimType').",
        )
    if current.lifecycle.state == "retired":
        raise _refusal(
            "cruxible.claim_type.already_retired",
            f"ClaimType:{predicate} is already retired.",
            field_path="predicate",
            repair_line="Author a new ClaimType predicate instead of editing a retired one.",
        )
    coord = tx._schema_base_coordinate
    if coord is None:
        head = tx._cx._client.head(tx._cx._instance_id)
        coord = AcceptedCoordinate.model_validate(head.coordinate.model_dump(mode="json"))
        tx._record_schema_coordinate(coord)
    return predicate, current, coord


def _ensure_not_already_staged(tx: Tx, pred: str) -> None:
    if (
        ("claim_type", pred) in tx._explicit_def_keys
        or ("claim_type", pred) in tx._schema_owned_def_keys
        or pred in tx._staged_claim_types
    ):
        raise _refusal(
            "cruxible.claim_type.duplicate_in_tx",
            f"ClaimType:{pred} was already staged in this transaction; staging another "
            "migration, retirement, or schema edit on the same ClaimType in one transaction "
            "is refused so receipt and submitted definition never disagree.",
            field_path="predicate",
            repair_line=(
                f"Combine all changes to ClaimType:{pred} into one migrate_claim_type() "
                "or retire_claim_type() call, or use a separate transaction."
            ),
        )


def _value_lookup_key(value: Any) -> tuple[Any, ...]:
    """Return a hashable, type-safe lookup key for any Claim value (including lists/dicts)."""
    if isinstance(value, (list, tuple, dict)):
        try:
            return ("json", canonical_json(value))
        except TypeError:
            return ("repr", repr(value))
    try:
        hash(value)
    except TypeError:
        return ("json", canonical_json(value))
    if isinstance(value, (bool, int)):
        return ("scalar", type(value), value)
    return ("scalar", value)


def _claim_compatible_with_successor(
    claim: ClaimArtifact,
    successor: ClaimType,
    *,
    inverse_key_claim_type: ClaimType | None = None,
) -> bool:
    """Return True if ``claim`` stays structurally valid under ``successor``."""
    if _claim_subject_kind(claim) not in successor.allowed_subject_kinds:
        return False
    if claim.statement.role not in successor.permitted_roles:
        return False
    obj = claim.statement.object
    if isinstance(obj, NoneClaimObject):
        if successor.inverse is None:
            return False
        inv_key = successor.inverse.key
        if isinstance(inv_key, ClaimInverseObjectKeyPart):
            if not isinstance(obj.of, LiteralClaimObject):
                return False
            if inverse_key_claim_type is None:
                return False
            result = check_value(
                obj.of.value,
                inverse_key_claim_type.value,
                at="object.of.value",
                _problem_only=True,
            )
            if isinstance(result, FieldInvalid):
                return False
            return is_canonical_literal(
                obj.of.value,
                inverse_key_claim_type.canonical_form or (),
            )
        if isinstance(inv_key, ClaimInverseObjectKey):
            if obj.of is None:
                return False
            if isinstance(obj.of, SubjectClaimObject):
                if not isinstance(successor.value, SubjectType):
                    return False
                target_kind = _subject_text_from_path(obj.of.address.artifact_path).partition("/")[
                    0
                ]
                if (
                    successor.value.subject_kinds
                    and target_kind not in successor.value.subject_kinds
                ):
                    return False
                return True
            if isinstance(obj.of, LiteralClaimObject):
                if isinstance(successor.value, SubjectType):
                    return False
                result = check_value(
                    obj.of.value, successor.value, at="object.of.value", _problem_only=True
                )
                if isinstance(result, FieldInvalid):
                    return False
                return is_canonical_literal(obj.of.value, successor.canonical_form or ())
            return False
        return obj.of is None
    if isinstance(obj, SubjectClaimObject):
        if not isinstance(successor.value, SubjectType):
            return False
        target_kind = _subject_text_from_path(obj.address.artifact_path).partition("/")[0]
        if successor.value.subject_kinds and target_kind not in successor.value.subject_kinds:
            return False
        return True
    if isinstance(obj, LiteralClaimObject):
        if isinstance(successor.value, SubjectType):
            return False
        result = check_value(obj.value, successor.value, at="object.value", _problem_only=True)
        if isinstance(result, FieldInvalid):
            return False
        return is_canonical_literal(obj.value, successor.canonical_form or ())
    return True


def _validate_target_value(
    target_value: Any,
    *,
    predicate: str,
    successor: ClaimType,
    key_label: str,
) -> AuthoringObjectInput:
    """Validate one ``becomes`` target against ``successor.value`` and build its wire object."""
    if isinstance(successor.value, SubjectType):
        if not isinstance(target_value, str) or "/" not in target_value:
            raise _refusal(
                "cruxible.claim_type.migration_invalid",
                f"{predicate}: disposition for {key_label!r} becomes {target_value!r}, "
                "which is not a canonical 'kind/id' Subject reference.",
                field_path="dispositions",
                repair_line="Pass a canonical 'kind/id' Subject reference.",
            )
        target_kind = target_value.partition("/")[0]
        if successor.value.subject_kinds and target_kind not in successor.value.subject_kinds:
            raise _refusal(
                "cruxible.claim_type.migration_invalid",
                f"{predicate}: disposition for {key_label!r} becomes {target_value!r}, "
                f"whose kind {target_kind!r} is not allowed by successor "
                f"({', '.join(successor.value.subject_kinds)}).",
                field_path="dispositions",
                repair_line="Target a Subject of one of the successor's allowed target kinds.",
            )
        return SubjectObjectInput(kind="subject", subject=target_value)
    if isinstance(successor.value, EnumType):
        kept = value_members(successor.value)
        if not isinstance(target_value, str) or target_value not in kept:
            raise _refusal(
                "cruxible.claim_type.migration_invalid",
                f"{predicate}: disposition for {key_label!r} becomes {target_value!r}, "
                f"which is not in the successor enum ({', '.join(kept)}).",
                field_path="dispositions",
                repair_line=f"Map to one of the kept enum members: {', '.join(kept)}.",
            )
        return LiteralObjectInput(kind="literal", value=target_value)
    checked = check_value(target_value, successor.value, at="object.value", _problem_only=True)
    if isinstance(checked, FieldInvalid):
        raise _refusal(
            "cruxible.claim_type.migration_invalid",
            f"{predicate}: disposition for {key_label!r} becomes {target_value!r}, "
            f"which is invalid under the successor value type ({successor.value.kind}).",
            field_path="dispositions",
            repair_line="Choose a target value accepted by the successor ClaimType value shape.",
        )
    return LiteralObjectInput(kind="literal", value=target_value)


def _single_line_rationale(because: str, fallback: str) -> str:
    cleaned = " ".join(because.splitlines()).strip()
    return cleaned if cleaned else fallback


def _build_reauthor_sibling(
    claim: ClaimArtifact,
    *,
    predicate: str,
    successor: ClaimType,
    target_object: AuthoringObjectInput,
    target_value: Any,
    because: str,
) -> tuple[ClaimInput, str | None]:
    claim_id = claim.identity.name
    subject = _claim_subject_text(claim)
    statement = claim.statement
    if statement.role == "environment_binding":
        raise _refusal(
            "cruxible.claim_type.migration_invalid",
            f"{predicate}: Claim {claim_id} ({subject}) uses retired role 'environment_binding' "
            "and cannot be re-authored automatically; retire it explicitly instead.",
            field_path="dispositions",
            repair_line=f"Dispose {claim_id} with 'retire:superseded'.",
        )
    cited = {citation.capture_digest: citation.role for citation in claim.backing.citations}
    fallback_rationale = f"Migrate {predicate} {_claim_current_value(claim)!r} to {target_value!r}."
    rationale = _single_line_rationale(because, fallback_rationale)
    source: AuthoringSourceInput
    citation_role: Literal["evidence", "copy"] | None
    capture_digest: str | None = None
    if len(cited) == 1:
        ((capture_digest, raw_role),) = cited.items()
        source = ExistingCaptureInput(kind="existing_capture", capture_digest=capture_digest)
        citation_role = "copy" if raw_role == "copy" else "evidence"
    elif len(cited) == 0 and successor.evidence_requirement in ("self", "none"):
        source = SelfSourceInput(kind="self_source", body=rationale)
        citation_role = None
    else:
        raise _refusal(
            "cruxible.claim_type.migration_invalid",
            f"{predicate}: Claim {claim_id} ({subject}) cites {len(cited) or 'no'} Captures, "
            "so 'becomes' cannot re-author it automatically with its own evidence; "
            "retire it in this migration or re-author it explicitly.",
            field_path="dispositions",
            repair_line=f"Dispose {claim_id} with 'retire:superseded' or re-author manually.",
        )
    sibling = ClaimInput(
        kind="claim",
        subject=subject,
        predicate=predicate,
        qualifier=statement.qualifier,
        object=target_object,
        role=statement.role,
        effective_from=statement.effective_from,
        effective_until=statement.effective_until,
        rationale=rationale,
        source=source,
        citation_role=citation_role,
        revises=claim_id,
    )
    return sibling, capture_digest


def _claim_type_selector(
    predicate: _PredicateSelector | type[Subject], field: str | None
) -> _PredicateSelector:
    if isinstance(predicate, type):
        if field is None:
            raise TypeError("Pass a field name after the Subject model")
        return (predicate, field)
    if field is not None:
        raise TypeError("A separate field name requires a Subject model as the first argument")
    return predicate


def stage_claim_type_migration(
    tx: Tx,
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
    """Stage a ClaimType succession with dependent dispositions, preserving omitted siblings."""
    tx._ensure_open()
    selector = _claim_type_selector(predicate, field)
    pred_name = _predicate_name(selector)
    if from_model is not None:
        if (
            not isinstance(from_model, type)
            or not issubclass(from_model, Subject)
            or (from_model is Subject)
        ):
            raise TypeError(f"from_model= expects a Subject subclass, got {from_model!r}")
        if members is not None or value is not None:
            raise ValueError("from_model= cannot be combined with members= or value=")
        canonical = pred_name.strip().removeprefix("ClaimType:")
        matches = [f for f in from_model.subject_fields().values() if f.predicate == canonical]
        if len(matches) != 1:
            raise ValueError(f"{from_model.__name__} must declare one field for {canonical!r}")
        successor_field = matches[0]
        if isinstance(successor_field.field_type, EnumType):
            members = successor_field.field_type.members
            if ordered is None and successor_field.field_type.ordered:
                ordered = True
        else:
            value = successor_field.field_type
    pred, current, coord = _ensure_accepted_claim_type(tx, pred_name)
    _ensure_not_already_staged(tx, pred)

    if members is not None and value is not None:
        raise _refusal(
            "cruxible.claim_type.migration_invalid",
            f"{pred}: pass either members= or value=, not both.",
            field_path="value",
            repair_line="Use members=(...) for enum migrations or value=... for other value types.",
        )

    raw_input: dict[str, Any] = {"predicate": pred}

    # Build the explicit value patch (preserving ordered= when omitted on enum migrations).
    next_value_obj: FieldType | None = None
    if members is not None:
        member_list = list(members)
        if not member_list or any(not isinstance(m, str) or not m for m in member_list):
            raise _refusal(
                "cruxible.claim_type.migration_invalid",
                f"{pred}: members must be a non-empty sequence of non-empty strings.",
                field_path="members",
                repair_line=(
                    "Pass one or more unique enum member names, e.g. members=('active', 'expired')."
                ),
            )
        if len(set(member_list)) != len(member_list):
            raise _refusal(
                "cruxible.claim_type.migration_invalid",
                f"{pred}: members contains duplicates: {member_list!r}.",
                field_path="members",
                repair_line="Remove duplicate member names.",
            )
        eff_ordered = (
            ordered
            if ordered is not None
            else (current.value.ordered if isinstance(current.value, EnumType) else False)
        )
        next_value_obj = EnumType(kind="enum", members=tuple(member_list), ordered=eff_ordered)
        raw_input["value"] = next_value_obj.model_dump(mode="json")
    elif value is not None:
        if ordered is not None:
            raise _refusal(
                "cruxible.claim_type.migration_invalid",
                f"{pred}: ordered= applies only to enum ClaimTypes.",
                field_path="ordered",
                repair_line="Omit ordered= or provide members=(...) to migrate to an enum.",
            )
        try:
            next_value_obj = coerce_field_type(value)
        except (FormatError, ValidationError, ValueError, TypeError) as exc:
            raise _refusal(
                "cruxible.claim_type.migration_invalid",
                f"{pred}: invalid value type: {exc}",
                field_path="value",
                repair_line="Pass a valid FieldType model, type spelling, or type mapping.",
            ) from exc
        raw_input["value"] = next_value_obj.model_dump(mode="json")
    elif ordered is not None:
        if not isinstance(current.value, EnumType):
            raise _refusal(
                "cruxible.claim_type.migration_invalid",
                f"{pred}: ordered= applies only to enum ClaimTypes "
                f"(current value kind is {current.value.kind!r}).",
                field_path="ordered",
                repair_line="Omit ordered= or provide members=(...) to migrate to an enum.",
            )
        next_value_obj = EnumType(
            kind="enum",
            members=current.value.members,
            ordered=ordered,
        )
        raw_input["value"] = next_value_obj.model_dump(mode="json")

    if cardinality is not None:
        raw_input["cardinality"] = cardinality
    if allowed_subject_kinds is not None:
        raw_input["allowed_subject_kinds"] = [_kind_name(k) for k in allowed_subject_kinds]
    if permitted_roles is not None:
        raw_input["permitted_roles"] = list(permitted_roles)
    if default_role is not _UNSET:
        raw_input["default_role"] = None if _is_clear(default_role) else default_role
    if description is not _UNSET:
        raw_input["description"] = None if _is_clear(description) else description

    if member_descriptions is not _UNSET:
        if _is_clear(member_descriptions):
            raw_input["member_descriptions"] = None
        elif isinstance(member_descriptions, Mapping):
            raw_input["member_descriptions"] = [
                {"member": str(k), "description": str(v)} for k, v in member_descriptions.items()
            ]
        else:
            raise _refusal(
                "cruxible.claim_type.migration_invalid",
                f"{pred}: member_descriptions must be a mapping, CLEAR, or None.",
                field_path="member_descriptions",
                repair_line="Pass {member: description} or CLEAR.",
            )
    elif (
        next_value_obj is not None
        and current.member_descriptions
        and (
            not isinstance(next_value_obj, EnumType)
            or any(m.member not in set(next_value_obj.members) for m in current.member_descriptions)
        )
    ):
        # Preserve member descriptions of kept enum members while pruning dropped ones.
        if isinstance(next_value_obj, EnumType):
            kept_set = set(next_value_obj.members)
            kept_descs = [
                {"member": m.member, "description": m.description}
                for m in current.member_descriptions
                if m.member in kept_set
            ]
            raw_input["member_descriptions"] = kept_descs if kept_descs else None
        else:
            raw_input["member_descriptions"] = None

    if policy is not None:
        try:
            policy_obj = policy if isinstance(policy, ClaimPolicy) else ClaimPolicy(**dict(policy))
        except (SchemaDefinitionError, TypeError, ValueError) as exc:
            raise _refusal(
                "cruxible.claim_type.migration_invalid",
                f"{pred}: invalid policy patch: {exc}",
                field_path="policy",
                repair_line="Pass a valid ClaimPolicy(...) or mapping of ClaimPolicy fields.",
            ) from exc
        policy_patch = policy_obj.to_input_patch()
        for pkey, pval in policy_patch.items():
            if pkey in raw_input and raw_input[pkey] != pval:
                raise _refusal(
                    "cruxible.claim_type.migration_invalid",
                    f"{pred}: conflicting values for {pkey!r} between top-level argument "
                    "and policy=.",
                    field_path=f"policy.{pkey}",
                    repair_line=f"Specify {pkey!r} either directly or inside policy=, not both.",
                )
            raw_input[pkey] = pval

    # Lower via canonical RFC 7396 merge-patch so every omitted sibling is preserved.
    pred_tree = {claim_type_path(pred): render_claim_type(current)}
    try:
        record = ClaimTypeInputRecord.model_validate(raw_input)
        lowered, raw_attr = lower_claim_type_input_with_attribution(record, tree=pred_tree)
    except (FormatError, ValidationError, ValueError) as exc:
        raise _refusal(
            "cruxible.claim_type.migration_invalid",
            f"{pred}: ClaimType migration failed validation: {exc}",
            field_path="successor",
            repair_line="Fix the ClaimType migration fields and retry with dry_run=True.",
        ) from exc

    successor = lowered.model_copy(
        update={
            "lifecycle": ArtifactLifecycle(predecessor_digest=claim_type_digest(current).tagged)
        }
    )

    # Parse and validate caller-supplied dispositions.
    by_claim_id: dict[str, _ParsedDisposition] = {}
    by_value: dict[tuple[Any, ...], _ParsedDisposition] = {}
    by_value_enum_keys: set[str] = set()
    wildcard: _ParsedDisposition | None = None
    old_members = value_members(current.value)
    new_members_set = set(value_members(successor.value))
    if dispositions is not None:
        for raw_key, raw_spec in dispositions.items():
            parsed = _parse_disposition_spec(raw_spec, key_label=str(raw_key))
            if parsed.action == "re_author":
                _validate_target_value(
                    parsed.target_value,
                    predicate=pred,
                    successor=successor,
                    key_label=str(raw_key),
                )
            if isinstance(raw_key, str) and raw_key == "*":
                wildcard = parsed
            elif (cid_key := _extract_claim_id_key(raw_key)) is not None:
                by_claim_id[cid_key] = parsed
            else:
                if (
                    isinstance(current.value, EnumType)
                    and raw_key not in old_members
                    and not (raw_key is None and current.inverse is not None)
                ):
                    raise _refusal(
                        "cruxible.claim_type.migration_invalid",
                        f"{pred}: {raw_key!r} is not a member of accepted enum "
                        f"({', '.join(old_members)}).",
                        field_path="dispositions",
                        repair_line=(
                            f"Key dispositions by accepted members ({', '.join(old_members)}) "
                            "or Claim IDs."
                        ),
                    )
                if isinstance(current.value, EnumType) and raw_key is not None:
                    by_value_enum_keys.add(str(raw_key))
                by_value[_value_lookup_key(raw_key)] = parsed

    # Determine which live Claims must be inspected without over-scanning.
    dropped_enum_members = [m for m in old_members if m not in new_members_set]
    structural_narrowing = (
        bool(set(current.allowed_subject_kinds) - set(successor.allowed_subject_kinds))
        or bool(set(current.permitted_roles) - set(successor.permitted_roles))
        or (current.cardinality == "many" and successor.cardinality == "one")
        or (current.inverse is not None and successor.inverse != current.inverse)
        or (
            bool(successor.canonical_form)
            and tuple(successor.canonical_form) != tuple(current.canonical_form or ())
        )
        or (
            not (isinstance(current.value, EnumType) and isinstance(successor.value, EnumType))
            and current.value != successor.value
        )
    )
    need_all_live = (
        structural_narrowing
        or wildcard is not None
        or not carry_unspecified
        or (not isinstance(current.value, EnumType) and bool(by_value))
    )

    candidate_ids: set[str] = set()
    if need_all_live:
        candidate_ids.update(
            _query_claim_ids(
                tx._cx,
                at=coord,
                predicate=pred,
                subject_kinds=current.allowed_subject_kinds,
            )
        )
    else:
        enum_targets = sorted({*(str(m) for m in dropped_enum_members), *by_value_enum_keys})
        if enum_targets:
            candidate_ids.update(
                _query_claim_ids(
                    tx._cx,
                    at=coord,
                    predicate=pred,
                    subject_kinds=current.allowed_subject_kinds,
                    enum_values=enum_targets,
                )
            )
    if current.inverse is not None:
        candidate_ids.update(_query_inverse_claim_ids(tx._cx, at=coord, predicate=pred))
    candidate_ids.update(by_claim_id.keys())

    claims, missing_ids, resolved_refs = _read_claim_artifacts(
        tx._cx,
        at=coord,
        claim_ids=sorted(candidate_ids),
        allow_missing=True,
    )
    missing_explicit = [cid for cid in missing_ids if cid in by_claim_id]
    if missing_explicit:
        raise _refusal(
            "cruxible.claim_type.migration_invalid",
            f"{pred}: disposition names unknown Claim ID(s): {', '.join(missing_explicit)}.",
            field_path="dispositions",
            repair_line="Check live Claim IDs with cx.query(..., claims=True).",
        )

    # Canonicalize prefix/full Claim ID keys in by_claim_id to exact artifact Claim IDs.
    canonical_by_claim_id: dict[str, _ParsedDisposition] = {}
    for raw_cid, parsed_spec in by_claim_id.items():
        canonical_cid = resolved_refs.get(raw_cid, raw_cid)
        if (
            canonical_cid in canonical_by_claim_id
            and canonical_by_claim_id[canonical_cid] != parsed_spec
        ):
            raise _refusal(
                "cruxible.claim_type.migration_invalid",
                f"{pred}: conflicting dispositions for Claim {canonical_cid}.",
                field_path="dispositions",
                repair_line=f"Name Claim {canonical_cid} only once in dispositions.",
            )
        canonical_by_claim_id[canonical_cid] = parsed_spec
    by_claim_id = canonical_by_claim_id

    live_claims = [
        c for c in claims if c.lifecycle.state == "live" and c.statement.predicate == pred
    ]
    wrong_pred_explicit = [
        c.identity.name
        for c in claims
        if c.identity.name in by_claim_id and c.statement.predicate != pred
    ]
    if wrong_pred_explicit:
        raise _refusal(
            "cruxible.claim_type.migration_invalid",
            f"{pred}: disposition Claim ID(s) do not belong to {pred}: "
            f"{', '.join(wrong_pred_explicit)}.",
            field_path="dispositions",
            repair_line=f"Name only live Claims of ClaimType:{pred}.",
        )

    inverse_key_claim_type: ClaimType | None = None
    if successor.inverse is not None and isinstance(
        successor.inverse.key, ClaimInverseObjectKeyPart
    ):
        key_pred = successor.inverse.key.predicate
        inverse_key_claim_type = tx._staged_claim_types.get(key_pred)
        if inverse_key_claim_type is None:
            inverse_key_claim_type = tx._load_accepted_claim_types((key_pred,)).get(key_pred)

    affected: list[AffectedClaimDisposition] = []
    dependents: list[ClaimTypeSuccessionDependent] = []
    siblings: list[ClaimInput] = []
    stranded: list[tuple[str, Any]] = []

    for claim in live_claims:
        claim_id = claim.identity.name
        subject = _claim_subject_text(claim)
        cur_val = _claim_current_value(claim)
        cur_val_key = _value_lookup_key(cur_val)
        compatible = _claim_compatible_with_successor(
            claim,
            successor,
            inverse_key_claim_type=inverse_key_claim_type,
        )

        spec: _ParsedDisposition | None = None
        if claim_id in by_claim_id:
            spec = by_claim_id[claim_id]
        elif cur_val_key in by_value:
            spec = by_value[cur_val_key]
        elif wildcard is not None and not compatible:
            spec = wildcard
        elif wildcard is not None and not carry_unspecified:
            spec = wildcard

        if spec is None:
            if not compatible or not carry_unspecified:
                stranded.append((claim_id, cur_val))
            continue

        if spec.action == "carry":
            if not compatible:
                raise _refusal(
                    "cruxible.claim_type.migration_invalid",
                    f"{pred}: Claim {claim_id} ({subject}={cur_val!r}) cannot be carried "
                    "because it is incompatible with the successor ClaimType.",
                    field_path="dispositions",
                    repair_line="Map it with 'becomes:<value>' or 'retire:superseded'.",
                )
            affected.append(
                AffectedClaimDisposition(
                    claim_id=claim_id,
                    subject=subject,
                    predicate=pred,
                    current_value=cur_val,
                    disposition="carry",
                )
            )
            dependents.append(
                ClaimTypeSuccessionDependent(
                    identity=ArtifactIdentity(kind="Claim", name=claim_id),
                    disposition="successor",
                )
            )
            continue

        if spec.action == "retire":
            assert spec.reason is not None
            affected.append(
                AffectedClaimDisposition(
                    claim_id=claim_id,
                    subject=subject,
                    predicate=pred,
                    current_value=cur_val,
                    disposition="retire",
                    reason=spec.reason,
                )
            )
            dependents.append(
                ClaimTypeSuccessionDependent(
                    identity=ArtifactIdentity(kind="Claim", name=claim_id),
                    disposition="retire",
                    claim_retirement_reason=spec.reason,
                )
            )
            continue

        # re_author
        target_obj = _validate_target_value(
            spec.target_value,
            predicate=pred,
            successor=successor,
            key_label=claim_id,
        )
        sibling, capture = _build_reauthor_sibling(
            claim,
            predicate=pred,
            successor=successor,
            target_object=target_obj,
            target_value=spec.target_value,
            because=tx._because,
        )
        affected.append(
            AffectedClaimDisposition(
                claim_id=claim_id,
                subject=subject,
                predicate=pred,
                current_value=cur_val,
                disposition="re_author",
                new_value=spec.target_value,
                capture=capture,
            )
        )
        dependents.append(
            ClaimTypeSuccessionDependent(
                identity=ArtifactIdentity(kind="Claim", name=claim_id),
                disposition="re_author",
                successor_claim_id=claim_id,
            )
        )
        siblings.append(sibling)

    if stranded:
        stranded_vals = sorted({repr(v) for _, v in stranded})
        sample_ids = ", ".join(cid for cid, _ in stranded[:5])
        example_target = next(iter(new_members_set), "<value>")
        first_val = stranded[0][1]
        example = (
            f"dispositions={{{first_val!r}: 'becomes:{example_target}'}}"
            if isinstance(first_val, str) and isinstance(successor.value, EnumType)
            else f"dispositions={{{stranded[0][0]!r}: 'retire:superseded'}}"
        )
        raise _refusal(
            "cruxible.claim_type.migration_disposition_required",
            f"{pred}: {len(stranded)} live Claim(s) require explicit dispositions "
            f"(values: {', '.join(stranded_vals)}; claims: {sample_ids}).",
            field_path="dispositions",
            repair_line=f"Supply dispositions= for every affected value or Claim, e.g. {example}.",
        )

    if not carry_unspecified:
        named_ids = {item.identity.qualified for item in dependents}
        for retired_cid in _query_retired_claim_ids(
            tx._cx,
            at=coord,
            predicate=pred,
            current_digest=claim_type_digest(current).tagged,
        ):
            ident = ArtifactIdentity(kind="Claim", name=retired_cid)
            if ident.qualified not in named_ids:
                dependents.append(
                    ClaimTypeSuccessionDependent(identity=ident, disposition="successor")
                )

    dependents.sort(key=lambda item: item.identity.qualified.encode("utf-8"))

    # Build attribution & ResolvedClaimType matching W4A's resolved authoring output.
    attr: dict[str, ValueOrigin] = dict(raw_attr)
    if "contracts" not in attr and "evidence_admission_policy" in attr:
        attr["contracts"] = attr["evidence_admission_policy"]
    deltas = compute_claim_type_policy_deltas(current, successor)

    changed_ct = _claim_type_content_digest(successor) != _claim_type_content_digest(current)
    has_non_carry_dependents = any(item.disposition != "successor" for item in dependents)
    if not changed_ct and not has_non_carry_dependents:
        resolved_unchanged = ResolvedClaimType(
            claim_type=current,
            action="unchanged",
            attribution=attr,
            base_coordinate=coord,
            predecessor=current,
            policy_deltas=(),
        )
        tx._staged_claim_types[pred] = current
        tx._resolved = tx._resolved.merge(
            ResolvedAuthoringMap((resolved_unchanged,), base_coordinate=coord)
        )
        tx._affected_claims.extend(affected)
        return tx

    for sibling in siblings:
        tx._definitions.append(sibling)

    member = ClaimTypeSuccessionInput(
        kind="claim_type_succession",
        successor=successor,
        dependents=tuple(dependents),
        carry_all=carry_unspecified,
    )
    tx._upsert_schema_definition(member, from_schema=False)
    tx._staged_claim_types[pred] = successor
    resolved_ct = ResolvedClaimType(
        claim_type=successor,
        action="revised",
        attribution=attr,
        base_coordinate=coord,
        predecessor=current,
        policy_deltas=deltas,
    )
    tx._resolved = tx._resolved.merge(ResolvedAuthoringMap((resolved_ct,), base_coordinate=coord))
    tx._affected_claims.extend(affected)
    return tx


def stage_claim_type_retirement(
    tx: Tx,
    predicate: _PredicateSelector | type[Subject],
    field: str | None = None,
    *,
    reason: ClaimRetirementReason = "superseded",
    dispositions: ClaimRetirementReason | str | Mapping[Any, Any] | None = None,
) -> Tx:
    """Stage explicit ClaimType retirement with accurate affected-claim preview & dispositions."""
    tx._ensure_open()
    selector = _claim_type_selector(predicate, field)
    pred_name = _predicate_name(selector)
    pred, current, coord = _ensure_accepted_claim_type(tx, pred_name)
    _ensure_not_already_staged(tx, pred)

    if reason not in _RETIRE_REASONS:
        raise _refusal(
            "cruxible.claim_type.retire_invalid",
            f"{pred}: invalid retirement reason {reason!r}; expected 'superseded', "
            "'was-wrong', or 'was-rescinded'.",
            field_path="reason",
            repair_line="Pass reason='superseded', 'was-wrong', or 'was-rescinded'.",
        )

    successor = retired_successor(current)
    live_id_set = set(
        _query_claim_ids(
            tx._cx,
            at=coord,
            predicate=pred,
            subject_kinds=current.allowed_subject_kinds,
        )
    )
    if current.inverse is not None:
        live_id_set.update(_query_inverse_claim_ids(tx._cx, at=coord, predicate=pred))
    live_ids = sorted(live_id_set, key=lambda item: item.encode("ascii"))
    claims, _, _ = _read_claim_artifacts(tx._cx, at=coord, claim_ids=live_ids, allow_missing=True)
    live_claims = [
        c for c in claims if c.lifecycle.state == "live" and c.statement.predicate == pred
    ]

    affected: list[AffectedClaimDisposition] = []
    dependents: list[ClaimTypeSuccessionDependent] = []
    bulk_reason: ClaimRetirementReason = reason

    if dispositions is None:
        for claim in live_claims:
            affected.append(
                AffectedClaimDisposition(
                    claim_id=claim.identity.name,
                    subject=_claim_subject_text(claim),
                    predicate=pred,
                    current_value=_claim_current_value(claim),
                    disposition="retire",
                    reason=bulk_reason,
                )
            )
    elif isinstance(dispositions, str):
        parsed = _parse_disposition_spec(dispositions, key_label=pred)
        if parsed.action != "retire" or parsed.reason is None:
            raise _refusal(
                "cruxible.claim_type.retire_invalid",
                f"{pred}: retiring a ClaimType can only retire its live Claims, not "
                f"{dispositions!r}.",
                field_path="dispositions",
                repair_line=(
                    "Use 'retire:superseded', 'retire:was-wrong', or 'retire:was-rescinded'."
                ),
            )
        bulk_reason = parsed.reason
        for claim in live_claims:
            affected.append(
                AffectedClaimDisposition(
                    claim_id=claim.identity.name,
                    subject=_claim_subject_text(claim),
                    predicate=pred,
                    current_value=_claim_current_value(claim),
                    disposition="retire",
                    reason=bulk_reason,
                )
            )
    elif isinstance(dispositions, Mapping):
        by_claim_id: dict[str, ClaimRetirementReason] = {}
        by_value: dict[tuple[Any, ...], ClaimRetirementReason] = {}
        wildcard_reason: ClaimRetirementReason | None = None
        for raw_key, raw_spec in dispositions.items():
            parsed = _parse_disposition_spec(raw_spec, key_label=str(raw_key))
            if parsed.action != "retire" or parsed.reason is None:
                raise _refusal(
                    "cruxible.claim_type.retire_invalid",
                    f"{pred}: retiring a ClaimType can only retire live Claims; "
                    f"disposition for {raw_key!r} cannot be {raw_spec!r}.",
                    field_path="dispositions",
                    repair_line=(
                        "Use 'retire:superseded', 'retire:was-wrong', or 'retire:was-rescinded'."
                    ),
                )
            if isinstance(raw_key, str) and raw_key == "*":
                wildcard_reason = parsed.reason
            elif (cid_key := _extract_claim_id_key(raw_key)) is not None:
                by_claim_id[cid_key] = parsed.reason
            else:
                by_value[_value_lookup_key(raw_key)] = parsed.reason

        live_by_id = {c.identity.name: c for c in live_claims}
        # Support both full Claim IDs and unambiguous prefixes in retirement dispositions.
        canonical_retire_by_id: dict[str, ClaimRetirementReason] = {}
        unknown_explicit: list[str] = []
        for raw_cid, reason_val in by_claim_id.items():
            if raw_cid in live_by_id:
                canonical_cid = raw_cid
            else:
                matches = [cid for cid in live_by_id if cid.startswith(raw_cid)]
                if len(matches) == 1:
                    canonical_cid = matches[0]
                else:
                    unknown_explicit.append(raw_cid)
                    continue
            canonical_retire_by_id[canonical_cid] = reason_val
        by_claim_id = canonical_retire_by_id
        if unknown_explicit:
            raise _refusal(
                "cruxible.claim_type.retire_invalid",
                f"{pred}: disposition names non-live or unknown Claim ID(s): "
                f"{', '.join(sorted(unknown_explicit))}.",
                field_path="dispositions",
                repair_line=(
                    f"Name only live Claims of ClaimType:{pred}, or use '*' for bulk retirement."
                ),
            )

        uncovered: list[str] = []
        for claim in live_claims:
            claim_id = claim.identity.name
            cur_val = _claim_current_value(claim)
            matched_reason = (
                by_claim_id.get(claim_id)
                or by_value.get(_value_lookup_key(cur_val))
                or wildcard_reason
            )
            if matched_reason is None:
                uncovered.append(claim_id)
                continue
            affected.append(
                AffectedClaimDisposition(
                    claim_id=claim_id,
                    subject=_claim_subject_text(claim),
                    predicate=pred,
                    current_value=cur_val,
                    disposition="retire",
                    reason=matched_reason,
                )
            )
            dependents.append(
                ClaimTypeSuccessionDependent(
                    identity=ArtifactIdentity(kind="Claim", name=claim_id),
                    disposition="retire",
                    claim_retirement_reason=matched_reason,
                )
            )
        if uncovered:
            raise _refusal(
                "cruxible.claim_type.retirement_disposition_required",
                f"{pred}: {len(uncovered)} live Claim(s) have no retirement disposition: "
                f"{', '.join(uncovered[:5])}.",
                field_path="dispositions",
                repair_line=(
                    "Provide a retirement disposition for every live Claim, include "
                    "'*': 'retire:superseded', or pass reason= instead."
                ),
            )
        dependents.sort(key=lambda item: item.identity.qualified.encode("utf-8"))
        if wildcard_reason is not None:
            bulk_reason = wildcard_reason
    else:
        raise _refusal(
            "cruxible.claim_type.retire_invalid",
            f"{pred}: dispositions must be a retirement reason string, mapping, or None.",
            field_path="dispositions",
            repair_line="Pass reason='superseded' or dispositions={'*': 'retire:superseded'}.",
        )

    member = ClaimTypeSuccessionInput(
        kind="claim_type_succession",
        successor=successor,
        dependents=tuple(dependents),
        retire_dependents=bulk_reason,
    )
    tx._upsert_schema_definition(member, from_schema=False)
    tx._staged_claim_types[pred] = successor
    attr = _infer_claim_type_review_attribution(successor, current, action="retired")
    resolved_ct = ResolvedClaimType(
        claim_type=successor,
        action="retired",
        attribution=attr,
        base_coordinate=coord,
        predecessor=current,
        policy_deltas=compute_claim_type_policy_deltas(current, successor),
    )
    tx._resolved = tx._resolved.merge(ResolvedAuthoringMap((resolved_ct,), base_coordinate=coord))
    tx._affected_claims.extend(affected)
    return tx


__all__ = [
    "AffectedClaimDisposition",
    "stage_claim_type_migration",
    "stage_claim_type_retirement",
]
