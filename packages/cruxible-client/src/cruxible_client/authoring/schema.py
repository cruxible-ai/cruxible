"""Plain typed Python Subject models, Ref[K], Field(...), and schema introspection.

Declarative ``Subject`` subclasses compile directly to canonical Cruxible
``SubjectKindInput`` and ``ClaimTypeInput`` / ``ClaimTypeSuccessionInput``
artifacts without losing static type checking under pyright or mypy.
"""

from __future__ import annotations

import ast
import keyword
import re
import sys
import types
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import (
    TYPE_CHECKING,
    Annotated,
    Any,
    ClassVar,
    Final,
    Generic,
    Literal,
    Self,
    TypedDict,
    TypeVar,
    Union,
    dataclass_transform,
    get_args,
    get_origin,
    get_type_hints,
    overload,
)

from pydantic import ValidationError

from cruxible_client.contracts.artifacts import ArtifactLifecycle
from cruxible_client.contracts.authoring.inputs import (
    ClaimTypeInput,
    ClaimTypeSuccessionInput,
    SubjectKindInput,
)
from cruxible_client.contracts.canonical_forms import CanonicalTransform, validate_canonical_form
from cruxible_client.contracts.claim_type_inputs import (
    ClaimEvidenceFreshnessInput,
    ClaimInverseInput,
    ClaimPrecedenceInput,
    ClaimTypeInputRecord,
    ValueOrigin,
    lower_claim_type_input_with_attribution,
)
from cruxible_client.contracts.claim_type_structure import ClaimRole
from cruxible_client.contracts.claim_types import (
    ClaimAttestationConsequencePolicy,
    ClaimEvidenceFreshness,
    ClaimFreshnessDuration,
    ClaimInverse,
    ClaimPrecedence,
    ClaimType,
    EvidenceRequirement,
    RevisionEvidence,
    claim_type_digest,
    claim_type_path,
    render_claim_type,
)
from cruxible_client.contracts.errors import CruxibleError
from cruxible_client.contracts.policies import (
    ClaimAdmissionPolicy,
    ClaimEvidenceAdmissionPolicy,
    ClaimResolutionPolicy,
    ClaimVerdict,
    CorroborationRequirement,
    FreezeRequirement,
)
from cruxible_client.contracts.shapes import (
    BoolType,
    DateTimeType,
    DateType,
    EnumType,
    FieldType,
    IntType,
    ListType,
    NumberType,
    StringType,
    SubjectType,
)
from cruxible_client.contracts.temporal import parse_iso_duration_microseconds
from cruxible_client.contracts.write import ClaimValue

_MISSING: Any = object()


class _UnsetType:
    """Internal sentinel distinguishing omitted policy arguments from ``CLEAR`` / ``None``."""

    __slots__ = ()

    def __repr__(self) -> str:
        return "UNSET"

    def __bool__(self) -> bool:
        return False

    def __copy__(self) -> _UnsetType:
        return self

    def __deepcopy__(self, _memo: Any) -> _UnsetType:
        return self


_UNSET: Final[_UnsetType] = _UnsetType()


class _ClearType:
    """Explicit sentinel passed to :class:`ClaimPolicy` to clear a clearable policy field."""

    __slots__ = ()

    def __repr__(self) -> str:
        return "CLEAR"

    def __bool__(self) -> bool:
        return False

    def __copy__(self) -> _ClearType:
        return self

    def __deepcopy__(self, _memo: Any) -> _ClearType:
        return self


#: Sentinel passed to ``ClaimPolicy(...)`` to clear a clearable ClaimType policy field.
CLEAR: Final[_ClearType] = _ClearType()

_CAMEL_BOUNDARY_1 = re.compile(r"(.)([A-Z][a-z]+)")
_CAMEL_BOUNDARY_2 = re.compile(r"([a-z0-9])([A-Z])")
_SUBJECT_PATH_RE = re.compile(r"^subjects/([a-z][a-z0-9_.]*)/([^/]+)\.json$")
_CANONICAL_REF_RE = re.compile(r"^([a-z][a-z0-9_.]*)/([^/]+)$")
_KIND_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}(?:\.[a-z][a-z0-9_]{0,63})*$")
_DEFAULT_LIST_VALUE_MAX_ITEMS = 256

K_co = TypeVar("K_co", covariant=True)
S = TypeVar("S", bound="Subject")


def _camel_to_snake(name: str) -> str:
    step = _CAMEL_BOUNDARY_1.sub(r"\1_\2", name)
    return _CAMEL_BOUNDARY_2.sub(r"\1_\2", step).lower()


def normalize_subject_ref(raw: str) -> tuple[str, str]:
    """Return canonical ``(kind, id)`` from ``kind/id``, ``@kind/id``, or ledger path."""
    text = raw.strip()
    if text.startswith("@"):
        text = text[1:]
    if text.startswith("Subject:"):
        text = text[len("Subject:") :]
    path_match = _SUBJECT_PATH_RE.fullmatch(text)
    if path_match is not None:
        return path_match.group(1), path_match.group(2)
    ref_match = _CANONICAL_REF_RE.fullmatch(text)
    if ref_match is not None:
        return ref_match.group(1), ref_match.group(2)
    if text.count("/") > 1:
        raise ValueError(
            f"invalid subject reference {raw!r}; expected canonical 'kind/id' with a single '/' "
            "(subject IDs cannot contain '/'; replace extra '/' in the slug, or pass Ref(kind, id))"
        )
    if "/" not in text:
        raise ValueError(
            f"invalid subject reference {raw!r}; expected canonical 'kind/id' separated by '/' "
            "(for example 'decision/d04'), or two arguments Ref(kind, id)"
        )
    raise ValueError(
        f"invalid subject reference {raw!r}; expected canonical 'kind/id' "
        "(for example 'decision/d04')"
    )


class SchemaDefinitionError(CruxibleError, ValueError):
    """Invalid declarative Subject model definition."""

    error_code = "cruxible.schema.invalid_model"


class ContendedClaimError(CruxibleError, ValueError):
    """Reading a single-valued Subject field that has two or more contending live Claims."""

    error_code = "cruxible.claim.contended"

    def __init__(
        self,
        subject: str,
        field: str,
        claims: tuple[Any, ...],
    ) -> None:
        self.subject = subject
        self.field = field
        self.claims = claims
        super().__init__(
            f"{self.error_code}: {subject}#{field} has {len(claims)} contending live claims; "
            f"inspect record.conflicts or record.claims({field!r})"
        )


class SubjectPatch(TypedDict, Generic[S], total=False):
    """Model-bound base TypedDict for ``tx.update(...)`` partial patches.

    Generated ``*Patch`` TypedDicts declare ``__cruxible_subject__: Model`` (or
    hand-written patches may inherit ``SubjectPatch[Model]``) so cross-model
    patches like ``tx.update(waiver_ref, AdvisoryPatch(...))`` are rejected
    statically by both ``mypy`` and ``pyright``.
    """

    __cruxible_subject__: S


class Ref(Generic[K_co]):
    """Typed bare canonical Subject reference (``kind/id``).

    Accepts either a concrete ``Subject`` subclass (``Ref(Waiver, "adv-1")`` ->
    ``Ref[Waiver]``, attaching ``_model`` so ``tx.update(ref, ...)`` infers the
    model automatically) or a bare kind/canonical string (``Ref("waiver", "adv-1")``
    or ``Ref("waiver/adv-1")``).

    Covariant in ``K`` so ``Ref[Premise]`` is assignable to
    ``Ref[Premise | Mitigation]``. Compares equal to both another ``Ref`` with
    the same canonical ``kind/id`` and the bare string ``"kind/id"``.
    """

    __slots__ = ("_id", "_kind", "_model", "_owner_tx_id", "_pending_key", "_target")

    if TYPE_CHECKING:
        _kind: str
        _id: str
        _model: type[Subject] | None
        _pending_key: str | None
        _target: Any | None
        _owner_tx_id: str | None

        @overload
        def __new__(
            cls,
            ref_or_kind: type[S],
            subject_id: str,
            *,
            pending_key: str | None = None,
            target: Any | None = None,
            owner_tx_id: str | None = None,
        ) -> Ref[S]: ...

        @overload
        def __new__(
            cls,
            ref_or_kind: str,
            subject_id: str | None = None,
            *,
            pending_key: str | None = None,
            target: Any | None = None,
            owner_tx_id: str | None = None,
        ) -> Ref[Any]: ...

        def __new__(
            cls,
            ref_or_kind: type[Any] | str,
            subject_id: str | None = None,
            *,
            pending_key: str | None = None,
            target: Any | None = None,
            owner_tx_id: str | None = None,
        ) -> Ref[Any]: ...

    else:

        def __init__(
            self,
            ref_or_kind: type[Subject] | str,
            subject_id: str | None = None,
            *,
            pending_key: str | None = None,
            target: Any | None = None,
            owner_tx_id: str | None = None,
        ) -> None:
            resolved_model: type[Subject] | None = None
            if isinstance(ref_or_kind, type):
                if not issubclass(ref_or_kind, Subject) or ref_or_kind is Subject:
                    raise TypeError(
                        f"Ref(model, id) requires a concrete Subject subclass, got {ref_or_kind!r}"
                    )
                if subject_id is None:
                    raise TypeError(f"Ref({ref_or_kind.__name__}, id) requires a subject_id string")
                if not isinstance(subject_id, str):
                    raise TypeError(
                        f"Ref({ref_or_kind.__name__}, id) requires a str subject_id, "
                        f"got {type(subject_id).__name__}"
                    )
                kind = ref_or_kind.subject_kind()
                sid = subject_id.strip()
                if "/" in sid:
                    if sid.startswith(f"{kind}/"):
                        bare = sid[len(kind) + 1 :]
                        raise ValueError(
                            f"invalid subject reference ({ref_or_kind.__name__}, {subject_id!r}): "
                            f"subject_id must not contain '/' — pass bare id "
                            f"Ref({ref_or_kind.__name__}, {bare!r}) or single-argument Ref({sid!r})"
                        )
                    raise ValueError(
                        f"invalid subject reference ({ref_or_kind.__name__}, {subject_id!r}): "
                        f"subject_id must not contain '/' — if passing a full 'kind/id' reference, "
                        f"use single-argument Ref({sid!r}) instead of "
                        f"Ref({ref_or_kind.__name__}, subject_id)"
                    )
                if not sid:
                    raise ValueError(
                        f"invalid subject reference ({ref_or_kind.__name__}, {subject_id!r})"
                    )
                resolved_model = ref_or_kind
            elif isinstance(ref_or_kind, str):
                if subject_id is None:
                    kind, sid = normalize_subject_ref(ref_or_kind)
                else:
                    if not isinstance(subject_id, str):
                        raise TypeError(
                            f"Ref(kind, id) requires a str subject_id, "
                            f"got {type(subject_id).__name__}"
                        )
                    kind = ref_or_kind.strip()
                    sid = subject_id.strip()
                    if "/" in kind:
                        raise ValueError(
                            f"invalid subject reference ({ref_or_kind!r}, {subject_id!r}): "
                            f"first argument already contains '/' — pass either single-argument "
                            f"Ref({kind!r}) or two-argument Ref(kind, id) with a bare kind"
                        )
                    if "/" in sid:
                        if sid.startswith(f"{kind}/"):
                            bare = sid[len(kind) + 1 :]
                            raise ValueError(
                                f"invalid subject reference ({ref_or_kind!r}, {subject_id!r}): "
                                f"subject_id must not contain '/' — pass bare id "
                                f"Ref({kind!r}, {bare!r}) or single-argument Ref({sid!r})"
                            )
                        raise ValueError(
                            f"invalid subject reference ({ref_or_kind!r}, {subject_id!r}): "
                            f"subject_id must not contain '/' — if passing a full 'kind/id' "
                            f"reference, use single-argument Ref({sid!r}) instead of "
                            f"Ref(kind, subject_id)"
                        )
                    if not _KIND_RE.fullmatch(kind) or not sid:
                        raise ValueError(
                            f"invalid subject reference ({ref_or_kind!r}, {subject_id!r})"
                        )
            else:
                raise TypeError(
                    f"Ref() expects a concrete Subject subclass or kind/ref string, "
                    f"got {type(ref_or_kind).__name__}"
                )
            self._kind = kind
            self._id = sid
            self._model = resolved_model
            self._pending_key = pending_key
            self._target = target
            self._owner_tx_id = owner_tx_id

    @classmethod
    def parse(cls, raw: str) -> Ref[Any]:
        """Parse ``kind/id``, ``@kind/id``, or ``subjects/kind/id.json`` into a bare ``Ref``."""
        kind, sid = normalize_subject_ref(raw)
        return cls(kind, sid)

    @property
    def kind(self) -> str:
        """The Subject kind name (for example ``'premise'`` or ``'sec.vuln'``)."""
        return self._kind

    @property
    def id(self) -> str:
        """The bare Subject id (for example ``'p4'``)."""
        return self._id

    @property
    def canonical(self) -> str:
        """Bare canonical ``kind/id`` spelling."""
        return f"{self._kind}/{self._id}"

    @property
    def subject_path(self) -> str:
        """Canonical ledger path used when lowering wire payloads."""
        return f"subjects/{self._kind}/{self._id}.json"

    @property
    def pending(self) -> bool:
        """True when this reference points to a keyed/minted Subject staged in an active tx."""
        return self._pending_key is not None

    def __str__(self) -> str:
        return self.canonical

    def __repr__(self) -> str:
        return f"Ref({self.canonical!r})"

    def __hash__(self) -> int:
        if self._pending_key is not None:
            return hash(self._pending_key)
        return hash(self.canonical)

    def __eq__(self, other: object) -> bool:
        if isinstance(other, Ref):
            if self._pending_key is not None or other._pending_key is not None:
                return self._pending_key == other._pending_key
            return self._kind == other._kind and self._id == other._id
        if isinstance(other, str) and self._pending_key is None:
            return self.canonical == other
        return NotImplemented

    def __lt__(self, other: object) -> bool:
        if isinstance(other, Ref):
            return (self._kind, self._id) < (other._kind, other._id)
        if isinstance(other, str):
            return self.canonical < other
        return NotImplemented


def ref(model: type[S], subject_id: str) -> Ref[S]:
    """Build a typed ``Ref[S]`` for ``model`` and bare ``subject_id``."""
    return Ref(model, subject_id)


def _check_contract_entry(item: object) -> str:
    if not isinstance(item, str) or not item.strip():
        raise SchemaDefinitionError(
            "Field(..., contracts=...) entries must be non-empty CaptureContract names"
        )
    if "@" in item:
        bare = item.partition("@")[0].strip()
        suggestion = f" (drop the '@...' suffix, e.g. {bare!r})" if bare else " (drop '@...')"
        raise SchemaDefinitionError(
            f"Field(..., contracts=...) expects unversioned CaptureContract names, "
            f"got {item!r}{suggestion}"
        )
    return item


def _normalize_field_contracts(contracts: Sequence[str] | str | None) -> tuple[str, ...] | None:
    if contracts is None:
        return None
    if isinstance(contracts, str):
        return (_check_contract_entry(contracts),)
    if isinstance(contracts, Sequence) and not isinstance(contracts, (bytes, bytearray)):
        items = tuple(_check_contract_entry(item) for item in contracts)
        if not items:
            raise SchemaDefinitionError(
                "Field(..., contracts=...) requires at least one CaptureContract name"
            )
        if len(set(items)) != len(items):
            raise SchemaDefinitionError("Field(..., contracts=...) names each contract once")
        return items
    raise SchemaDefinitionError(
        f"Field(..., contracts=...) must be a CaptureContract name or sequence of names, "
        f"got {type(contracts).__name__}"
    )


def _validate_evidence_contracts(
    evidence: EvidenceRequirement | None,
    contracts: tuple[str, ...] | None,
) -> None:
    if evidence == "none" and contracts is not None:
        raise SchemaDefinitionError(
            "Field() cannot combine evidence='none' with contracts=...; "
            "omit evidence= or pass evidence='captured' or evidence='self'"
        )


_ACTIVE_ROLES = frozenset({"normative", "observation", "derivation"})
_EVIDENCE_REQUIREMENTS = frozenset({"none", "self", "captured"})
_REVISION_EVIDENCE_VALUES = frozenset({"replace", "accumulate"})
_CONFLICT_RESULTS = frozenset({"unresolved", "refuse"})
_RESOLUTION_SELECTORS = frozenset({"all", "only_contender"})
_CLAIM_VERDICTS = frozenset({"supported", "contradicted", "unresolved", "uncovered", "stale"})
_REFERENT_SENSITIVITIES = frozenset({"identity", "shell"})
_RESOLUTION_POLICY_KEYS = frozenset(
    {
        "tag",
        "cardinality",
        "eligible_verdicts",
        "required_basis_kinds",
        "require_current",
        "selector",
        "conflict_result",
    }
)
_RESOLUTION_POLICY_NON_CLEARABLE = frozenset(
    {
        "tag",
        "cardinality",
        "eligible_verdicts",
        "require_current",
        "selector",
        "conflict_result",
    }
)
_ADMISSION_POLICY_KEYS = frozenset({"tag", "corroboration_requirements", "freeze_requirements"})


def _is_clear(value: object) -> bool:
    return value is CLEAR or value is None


def _reject_clear(field_name: str) -> None:
    raise SchemaDefinitionError(
        f"ClaimPolicy({field_name}=...) cannot be cleared with CLEAR/None; "
        "omit the field to inherit/default it, or supply an explicit value"
    )


def _normalize_policy_duration(value: object, *, label: str) -> str | dict[str, int]:
    """Validate and lower a positive duration (ISO-8601 string, timedelta, Duration, dict)."""
    from cruxible_client.authoring.sdk_types import Duration

    if isinstance(value, str):
        try:
            microseconds = parse_iso_duration_microseconds(value)
        except ValueError as exc:
            raise SchemaDefinitionError(f"ClaimPolicy({label}={value!r}): {exc}") from exc
        if microseconds <= 0:
            raise SchemaDefinitionError(
                f"ClaimPolicy({label}={value!r}): duration must be positive"
            )
        return value
    if isinstance(value, timedelta):
        microseconds = value.days * 86_400_000_000 + value.seconds * 1_000_000 + value.microseconds
        if microseconds <= 0:
            raise SchemaDefinitionError(f"ClaimPolicy({label}=...): duration must be positive")
        return {"microseconds": microseconds}
    if isinstance(value, Duration):
        if value.value <= 0:
            raise SchemaDefinitionError(f"ClaimPolicy({label}=...): duration must be positive")
        return {"microseconds": value.value}
    if isinstance(value, ClaimFreshnessDuration):
        if value.microseconds <= 0:
            raise SchemaDefinitionError(f"ClaimPolicy({label}=...): duration must be positive")
        return {"microseconds": value.microseconds}
    if isinstance(value, Mapping):
        try:
            parsed = ClaimFreshnessDuration.model_validate(dict(value))
        except ValidationError as exc:
            raise SchemaDefinitionError(f"ClaimPolicy({label}=...): {exc}") from exc
        if parsed.microseconds <= 0:
            raise SchemaDefinitionError(f"ClaimPolicy({label}=...): duration must be positive")
        return {"microseconds": parsed.microseconds}
    raise SchemaDefinitionError(
        f"ClaimPolicy({label}=...) expects an ISO-8601 duration (e.g. 'P7D'), timedelta, "
        f"or Duration, got {type(value).__name__}"
    )


def _normalize_policy_permitted_roles(value: object) -> tuple[ClaimRole, ...]:
    if _is_clear(value):
        _reject_clear("permitted_roles")
    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
        raise SchemaDefinitionError(
            "ClaimPolicy(permitted_roles=...) must be a non-empty sequence of Claim roles"
        )
    roles: list[ClaimRole] = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, str) or item not in _ACTIVE_ROLES:
            raise SchemaDefinitionError(
                f"ClaimPolicy(permitted_roles=...): invalid role {item!r}; "
                "use active roles ('normative', 'observation', 'derivation')"
            )
        if item in seen:
            raise SchemaDefinitionError(
                f"ClaimPolicy(permitted_roles=...): duplicate role {item!r}"
            )
        seen.add(item)
        roles.append(item)  # type: ignore[arg-type]
    if not roles:
        raise SchemaDefinitionError("ClaimPolicy(permitted_roles=...) must not be empty")
    return tuple(sorted(roles, key=lambda r: r.encode("utf-8")))


def _normalize_policy_precedence(value: object) -> dict[str, Any] | _UnsetType:
    if _is_clear(value):
        _reject_clear("precedence")
    if isinstance(value, ClaimPrecedence):
        fields_set = value.model_fields_set
        raw: dict[str, Any] = {
            name: getattr(value, name)
            for name in ("roles", "revisable_by_procedures")
            if name in fields_set
        }
    elif isinstance(value, ClaimPrecedenceInput):
        raw = value.model_dump(mode="json")
    elif isinstance(value, Mapping):
        raw = {}
        for k, v in value.items():
            if not isinstance(k, str):
                raise SchemaDefinitionError(f"ClaimPolicy(precedence=...) key {k!r} must be str")
            if _is_clear(v):
                _reject_clear(f"precedence.{k}")
            raw[k] = list(v) if isinstance(v, tuple) else v
    else:
        raise SchemaDefinitionError(
            "ClaimPolicy(precedence=...) expects ClaimPrecedence or mapping, "
            f"got {type(value).__name__}"
        )
    if not raw:
        return _UNSET
    try:
        parsed = ClaimPrecedenceInput.model_validate(raw)
    except ValidationError as exc:
        raise SchemaDefinitionError(f"ClaimPolicy(precedence=...): {exc}") from exc
    return parsed.model_dump(mode="json")


def _normalize_policy_resolution(
    *,
    resolution_policy: object,
    conflict_result: object,
    eligible_verdicts: object,
    required_basis_kinds: object,
    require_current: object,
    selector: object,
) -> dict[str, Any] | _UnsetType:
    patch: dict[str, Any] = {}
    if resolution_policy is not _UNSET:
        if _is_clear(resolution_policy):
            _reject_clear("resolution_policy")
        if isinstance(resolution_policy, ClaimResolutionPolicy):
            fields_set = resolution_policy.model_fields_set
            dumped = resolution_policy.model_dump(mode="json")
            raw_res = {k: dumped[k] for k in fields_set if k in dumped}
        elif isinstance(resolution_policy, Mapping):
            raw_res = dict(resolution_policy)
        else:
            raise SchemaDefinitionError(
                "ClaimPolicy(resolution_policy=...) expects ClaimResolutionPolicy or mapping, "
                f"got {type(resolution_policy).__name__}"
            )
        unknown = sorted(set(raw_res) - _RESOLUTION_POLICY_KEYS)
        if unknown:
            raise SchemaDefinitionError(
                f"ClaimPolicy(resolution_policy=...): unknown field(s): {', '.join(unknown)}"
            )
        for k, v in raw_res.items():
            if _is_clear(v):
                if k in _RESOLUTION_POLICY_NON_CLEARABLE:
                    _reject_clear(f"resolution_policy.{k}")
                patch[k] = []
            elif k in ("eligible_verdicts", "required_basis_kinds") and isinstance(
                v, (list, tuple)
            ):
                patch[k] = sorted(v, key=lambda item: str(item).encode("utf-8"))
            else:
                patch[k] = v

    flat_values: list[tuple[str, object]] = [
        ("conflict_result", conflict_result),
        ("eligible_verdicts", eligible_verdicts),
        ("required_basis_kinds", required_basis_kinds),
        ("require_current", require_current),
        ("selector", selector),
    ]
    for name, raw_val in flat_values:
        if raw_val is _UNSET:
            continue
        if name in patch:
            raise SchemaDefinitionError(
                f"ClaimPolicy() cannot specify both {name}= and resolution_policy[{name!r}]"
            )
        if name == "conflict_result":
            if _is_clear(raw_val):
                _reject_clear("conflict_result")
            if raw_val not in _CONFLICT_RESULTS:
                raise SchemaDefinitionError(
                    f"ClaimPolicy(conflict_result=...) must be 'unresolved' or 'refuse', "
                    f"got {raw_val!r}"
                )
            patch["conflict_result"] = raw_val
        elif name == "selector":
            if _is_clear(raw_val):
                _reject_clear("selector")
            if raw_val not in _RESOLUTION_SELECTORS:
                raise SchemaDefinitionError(
                    f"ClaimPolicy(selector=...) must be 'all' or 'only_contender', got {raw_val!r}"
                )
            patch["selector"] = raw_val
        elif name == "require_current":
            if _is_clear(raw_val):
                _reject_clear("require_current")
            if not isinstance(raw_val, bool):
                raise SchemaDefinitionError(
                    f"ClaimPolicy(require_current=...) must be bool, got {type(raw_val).__name__}"
                )
            patch["require_current"] = raw_val
        elif name == "eligible_verdicts":
            if _is_clear(raw_val):
                _reject_clear("eligible_verdicts")
            if isinstance(raw_val, (str, bytes)) or not isinstance(raw_val, Sequence):
                raise SchemaDefinitionError(
                    "ClaimPolicy(eligible_verdicts=...) must be a non-empty sequence of verdicts"
                )
            verdicts = list(raw_val)
            if not verdicts:
                raise SchemaDefinitionError("ClaimPolicy(eligible_verdicts=...) must not be empty")
            for item in verdicts:
                if item not in _CLAIM_VERDICTS:
                    raise SchemaDefinitionError(
                        f"ClaimPolicy(eligible_verdicts=...): invalid verdict {item!r}"
                    )
            if len(set(verdicts)) != len(verdicts):
                raise SchemaDefinitionError(
                    "ClaimPolicy(eligible_verdicts=...): duplicate verdict entries"
                )
            patch["eligible_verdicts"] = sorted(verdicts, key=lambda v: v.encode("utf-8"))
        elif name == "required_basis_kinds":
            if _is_clear(raw_val):
                patch["required_basis_kinds"] = []
            elif isinstance(raw_val, (str, bytes)) or not isinstance(raw_val, Sequence):
                raise SchemaDefinitionError(
                    "ClaimPolicy(required_basis_kinds=...) must be a sequence of strings or CLEAR"
                )
            else:
                kinds = [str(item) for item in raw_val]
                if len(set(kinds)) != len(kinds):
                    raise SchemaDefinitionError(
                        "ClaimPolicy(required_basis_kinds=...): duplicate entries"
                    )
                patch["required_basis_kinds"] = sorted(kinds, key=lambda k: k.encode("utf-8"))

    if not patch:
        return _UNSET
    # Validate scalar values in resolution_policy dict entries too.
    if "conflict_result" in patch and patch["conflict_result"] not in _CONFLICT_RESULTS:
        raise SchemaDefinitionError(
            "ClaimPolicy(resolution_policy.conflict_result=...): must be 'unresolved' or "
            f"'refuse', got {patch['conflict_result']!r}"
        )
    if "selector" in patch and patch["selector"] not in _RESOLUTION_SELECTORS:
        raise SchemaDefinitionError(
            f"ClaimPolicy(resolution_policy.selector=...): must be 'all' or 'only_contender', "
            f"got {patch['selector']!r}"
        )
    if "require_current" in patch and not isinstance(patch["require_current"], bool):
        raise SchemaDefinitionError(
            "ClaimPolicy(resolution_policy.require_current=...) must be bool"
        )
    return patch


def _dump_requirement_list(
    items: object,
    *,
    model_cls: type[CorroborationRequirement] | type[FreezeRequirement],
    label: str,
) -> list[dict[str, Any]]:
    if _is_clear(items):
        return []
    if isinstance(items, (str, bytes)) or not isinstance(items, Sequence):
        raise SchemaDefinitionError(f"ClaimPolicy({label}=...) must be a sequence or CLEAR")
    parsed: list[Any] = []
    for item in items:
        try:
            validated = item if isinstance(item, model_cls) else model_cls.model_validate(item)
        except ValidationError as exc:
            raise SchemaDefinitionError(f"ClaimPolicy({label}=...): {exc}") from exc
        parsed.append(validated)
    parsed.sort(key=lambda req: req.requirement_id.encode("utf-8"))
    return [req.model_dump(mode="json") for req in parsed]


def _normalize_policy_admission(
    *,
    admission_policy: object,
    corroboration_requirements: object,
    freeze_requirements: object,
) -> dict[str, Any] | _UnsetType:
    patch: dict[str, Any] = {}
    if admission_policy is not _UNSET:
        if _is_clear(admission_policy):
            _reject_clear("admission_policy")
        if isinstance(admission_policy, ClaimAdmissionPolicy):
            fields_set = admission_policy.model_fields_set
            dumped = admission_policy.model_dump(mode="json")
            raw_adm = {k: dumped[k] for k in fields_set if k in dumped}
        elif isinstance(admission_policy, Mapping):
            raw_adm = dict(admission_policy)
        else:
            raise SchemaDefinitionError(
                "ClaimPolicy(admission_policy=...) expects ClaimAdmissionPolicy or mapping, "
                f"got {type(admission_policy).__name__}"
            )
        unknown = sorted(set(raw_adm) - _ADMISSION_POLICY_KEYS)
        if unknown:
            raise SchemaDefinitionError(
                f"ClaimPolicy(admission_policy=...): unknown field(s): {', '.join(unknown)}"
            )
        for k, v in raw_adm.items():
            if k == "tag":
                if _is_clear(v):
                    _reject_clear("admission_policy.tag")
                patch["tag"] = v
            elif k == "corroboration_requirements":
                patch[k] = _dump_requirement_list(
                    v,
                    model_cls=CorroborationRequirement,
                    label="admission_policy.corroboration_requirements",
                )
            elif k == "freeze_requirements":
                patch[k] = _dump_requirement_list(
                    v, model_cls=FreezeRequirement, label="admission_policy.freeze_requirements"
                )

    if corroboration_requirements is not _UNSET:
        if "corroboration_requirements" in patch:
            raise SchemaDefinitionError(
                "ClaimPolicy() cannot specify both corroboration_requirements= and "
                "admission_policy['corroboration_requirements']"
            )
        patch["corroboration_requirements"] = _dump_requirement_list(
            corroboration_requirements,
            model_cls=CorroborationRequirement,
            label="corroboration_requirements",
        )
    if freeze_requirements is not _UNSET:
        if "freeze_requirements" in patch:
            raise SchemaDefinitionError(
                "ClaimPolicy() cannot specify both freeze_requirements= and "
                "admission_policy['freeze_requirements']"
            )
        patch["freeze_requirements"] = _dump_requirement_list(
            freeze_requirements,
            model_cls=FreezeRequirement,
            label="freeze_requirements",
        )
    return patch if patch else _UNSET


@dataclass(frozen=True)
class ClaimPolicy:
    """Declarative ClaimType governance & evidence policy attached via ``Field(policy=...)``.

    Omitted fields default to ``_UNSET`` so editing a ClaimType via ``tx.schema(...)``
    preserves every omitted policy field and nested sibling (recursive merge-patch).
    Pass :data:`CLEAR` on a clearable field (such as ``evidence_stale_after``,
    ``attestation_consequence_policy``, ``unsure_hold_for``, ``default_role``,
    ``canonical_form``, ``inverse``, ``incomplete_fallback``, ``requires_complete_input``,
    ``corroboration_requirements``, ``freeze_requirements``, ``required_basis_kinds``)
    to clear it deliberately; passing ``CLEAR`` on a required policy field raises
    :class:`SchemaDefinitionError`.
    """

    default_role: ClaimRole | _ClearType | None | _UnsetType = _UNSET
    permitted_roles: Sequence[ClaimRole] | _UnsetType = _UNSET
    evidence_requirement: EvidenceRequirement | _UnsetType = _UNSET
    revision_evidence: RevisionEvidence | _UnsetType = _UNSET
    contracts: Sequence[str] | str | _UnsetType = _UNSET
    evidence_admission_policy: ClaimEvidenceAdmissionPolicy | Mapping[str, Any] | _UnsetType = (
        _UNSET
    )
    evidence_stale_after: str | timedelta | Any | _ClearType | None | _UnsetType = _UNSET
    evidence_freshness: (
        ClaimEvidenceFreshness
        | ClaimEvidenceFreshnessInput
        | Mapping[str, Any]
        | _ClearType
        | None
        | _UnsetType
    ) = _UNSET
    unsure_hold_for: str | timedelta | Any | _ClearType | None | _UnsetType = _UNSET
    conflict_result: Literal["unresolved", "refuse"] | _UnsetType = _UNSET
    eligible_verdicts: Sequence[ClaimVerdict] | _UnsetType = _UNSET
    required_basis_kinds: Sequence[str] | _ClearType | None | _UnsetType = _UNSET
    require_current: bool | _UnsetType = _UNSET
    selector: Literal["all", "only_contender"] | _UnsetType = _UNSET
    resolution_policy: ClaimResolutionPolicy | Mapping[str, Any] | _UnsetType = _UNSET
    precedence: ClaimPrecedence | ClaimPrecedenceInput | Mapping[str, Any] | _UnsetType = _UNSET
    admission_policy: ClaimAdmissionPolicy | Mapping[str, Any] | _UnsetType = _UNSET
    corroboration_requirements: (
        Sequence[CorroborationRequirement | Mapping[str, Any]] | _ClearType | None | _UnsetType
    ) = _UNSET
    freeze_requirements: (
        Sequence[FreezeRequirement | Mapping[str, Any]] | _ClearType | None | _UnsetType
    ) = _UNSET
    attestation_consequence_policy: (
        ClaimAttestationConsequencePolicy | Mapping[str, Any] | _ClearType | None | _UnsetType
    ) = _UNSET
    requires_complete_input: Sequence[str | bool] | _ClearType | None | _UnsetType = _UNSET
    incomplete_fallback: str | bool | _ClearType | None | _UnsetType = _UNSET
    canonical_form: Sequence[CanonicalTransform] | _ClearType | None | _UnsetType = _UNSET
    referent_sensitivity: Literal["identity", "shell"] | _UnsetType = _UNSET
    inverse: (
        ClaimInverse | ClaimInverseInput | Mapping[str, Any] | _ClearType | None | _UnsetType
    ) = _UNSET

    def __post_init__(self) -> None:
        # Validate and normalize every stated field while preserving _UNSET vs CLEAR/None.
        if self.default_role is not _UNSET:
            if _is_clear(self.default_role):
                object.__setattr__(self, "default_role", CLEAR)
            elif self.default_role == "derivation":
                raise SchemaDefinitionError(
                    "ClaimPolicy(default_role='derivation') is invalid: derivation Claims come "
                    "only from Procedures; use permitted_roles=('derivation',) instead"
                )
            elif self.default_role not in _ACTIVE_ROLES:
                raise SchemaDefinitionError(
                    f"ClaimPolicy(default_role=...): invalid role {self.default_role!r}; "
                    "expected 'normative', 'observation', or CLEAR"
                )

        if self.permitted_roles is not _UNSET:
            object.__setattr__(
                self, "permitted_roles", _normalize_policy_permitted_roles(self.permitted_roles)
            )

        if self.evidence_requirement is not _UNSET:
            if _is_clear(self.evidence_requirement):
                _reject_clear("evidence_requirement")
            if self.evidence_requirement not in _EVIDENCE_REQUIREMENTS:
                raise SchemaDefinitionError(
                    f"ClaimPolicy(evidence_requirement=...) must be 'none', 'self', or 'captured', "
                    f"got {self.evidence_requirement!r}"
                )

        if self.revision_evidence is not _UNSET:
            if _is_clear(self.revision_evidence):
                _reject_clear("revision_evidence")
            if self.revision_evidence not in _REVISION_EVIDENCE_VALUES:
                raise SchemaDefinitionError(
                    f"ClaimPolicy(revision_evidence=...) must be 'replace' or 'accumulate', "
                    f"got {self.revision_evidence!r}"
                )

        if self.contracts is not _UNSET:
            if _is_clear(self.contracts):
                _reject_clear("contracts")
            norm_contracts = _normalize_field_contracts(self.contracts)  # type: ignore[arg-type]
            object.__setattr__(self, "contracts", norm_contracts)

        if self.evidence_admission_policy is not _UNSET:
            if _is_clear(self.evidence_admission_policy):
                _reject_clear("evidence_admission_policy")
            if self.contracts is not _UNSET:
                raise SchemaDefinitionError(
                    "ClaimPolicy() cannot combine contracts= and evidence_admission_policy=; "
                    "supply one or the other"
                )
            if isinstance(self.evidence_admission_policy, ClaimEvidenceAdmissionPolicy):
                fields_set = self.evidence_admission_policy.model_fields_set
                dumped = self.evidence_admission_policy.model_dump(mode="json")
                ev_patch = {k: dumped[k] for k in fields_set if k in dumped}
                object.__setattr__(
                    self, "evidence_admission_policy", ev_patch if ev_patch else _UNSET
                )
            elif isinstance(self.evidence_admission_policy, Mapping):
                ev_dict = dict(self.evidence_admission_policy)
                if "rules" in ev_dict and _is_clear(ev_dict["rules"]):
                    _reject_clear("evidence_admission_policy.rules")
                non_tag_ev = {k: v for k, v in ev_dict.items() if k != "tag"}
                object.__setattr__(
                    self, "evidence_admission_policy", ev_dict if non_tag_ev else _UNSET
                )
            else:
                raise SchemaDefinitionError(
                    "ClaimPolicy(evidence_admission_policy=...) expects "
                    "ClaimEvidenceAdmissionPolicy or mapping"
                )

        if self.evidence_requirement == "none" and self.contracts is not _UNSET:
            raise SchemaDefinitionError(
                "ClaimPolicy() cannot combine evidence_requirement='none' with contracts=; "
                "omit evidence_requirement or use 'captured' or 'self'"
            )

        if self.evidence_stale_after is not _UNSET and self.evidence_freshness is not _UNSET:
            raise SchemaDefinitionError(
                "ClaimPolicy() cannot combine evidence_stale_after= and evidence_freshness=; "
                "supply one or the other"
            )
        if self.evidence_stale_after is not _UNSET:
            if _is_clear(self.evidence_stale_after):
                object.__setattr__(self, "evidence_stale_after", CLEAR)
            else:
                object.__setattr__(
                    self,
                    "evidence_stale_after",
                    _normalize_policy_duration(
                        self.evidence_stale_after, label="evidence_stale_after"
                    ),
                )
        if self.evidence_freshness is not _UNSET:
            if _is_clear(self.evidence_freshness):
                object.__setattr__(self, "evidence_freshness", CLEAR)
            elif isinstance(self.evidence_freshness, ClaimEvidenceFreshness):
                object.__setattr__(
                    self,
                    "evidence_freshness",
                    {
                        "stale_after": {
                            "microseconds": self.evidence_freshness.stale_after.microseconds
                        }
                    },
                )
            elif isinstance(self.evidence_freshness, ClaimEvidenceFreshnessInput):
                object.__setattr__(
                    self,
                    "evidence_freshness",
                    {
                        "stale_after": {
                            "microseconds": self.evidence_freshness.stale_after.microseconds
                        }
                    },
                )
            elif isinstance(self.evidence_freshness, Mapping):
                raw_fresh = dict(self.evidence_freshness)
                unknown_fresh = sorted(set(raw_fresh) - {"tag", "stale_after"})
                if unknown_fresh:
                    raise SchemaDefinitionError(
                        f"ClaimPolicy(evidence_freshness=...): unknown field(s): "
                        f"{', '.join(unknown_fresh)}"
                    )
                if "stale_after" not in raw_fresh:
                    object.__setattr__(self, "evidence_freshness", _UNSET)
                elif _is_clear(raw_fresh["stale_after"]):
                    object.__setattr__(self, "evidence_freshness", CLEAR)
                else:
                    norm_stale = _normalize_policy_duration(
                        raw_fresh["stale_after"], label="evidence_freshness.stale_after"
                    )
                    object.__setattr__(self, "evidence_freshness", {"stale_after": norm_stale})
            else:
                raise SchemaDefinitionError(
                    "ClaimPolicy(evidence_freshness=...) expects ClaimEvidenceFreshness, "
                    "mapping, or CLEAR"
                )

        if self.unsure_hold_for is not _UNSET:
            if _is_clear(self.unsure_hold_for):
                object.__setattr__(self, "unsure_hold_for", CLEAR)
            else:
                object.__setattr__(
                    self,
                    "unsure_hold_for",
                    _normalize_policy_duration(self.unsure_hold_for, label="unsure_hold_for"),
                )

        # Validate resolution policy + flat resolution shorthands.
        norm_res = _normalize_policy_resolution(
            resolution_policy=self.resolution_policy,
            conflict_result=self.conflict_result,
            eligible_verdicts=self.eligible_verdicts,
            required_basis_kinds=self.required_basis_kinds,
            require_current=self.require_current,
            selector=self.selector,
        )
        object.__setattr__(self, "resolution_policy", norm_res)
        object.__setattr__(self, "conflict_result", _UNSET)
        object.__setattr__(self, "eligible_verdicts", _UNSET)
        object.__setattr__(self, "required_basis_kinds", _UNSET)
        object.__setattr__(self, "require_current", _UNSET)
        object.__setattr__(self, "selector", _UNSET)

        if self.precedence is not _UNSET:
            object.__setattr__(self, "precedence", _normalize_policy_precedence(self.precedence))

        norm_adm = _normalize_policy_admission(
            admission_policy=self.admission_policy,
            corroboration_requirements=self.corroboration_requirements,
            freeze_requirements=self.freeze_requirements,
        )
        object.__setattr__(self, "admission_policy", norm_adm)
        object.__setattr__(self, "corroboration_requirements", _UNSET)
        object.__setattr__(self, "freeze_requirements", _UNSET)

        if self.attestation_consequence_policy is not _UNSET:
            if _is_clear(self.attestation_consequence_policy):
                object.__setattr__(self, "attestation_consequence_policy", CLEAR)
            elif isinstance(self.attestation_consequence_policy, ClaimAttestationConsequencePolicy):
                object.__setattr__(
                    self,
                    "attestation_consequence_policy",
                    self.attestation_consequence_policy.model_dump(mode="json"),
                )
            elif isinstance(self.attestation_consequence_policy, Mapping):
                try:
                    parsed_acp = ClaimAttestationConsequencePolicy.model_validate(
                        dict(self.attestation_consequence_policy)
                    )
                except ValidationError as exc:
                    raise SchemaDefinitionError(
                        f"ClaimPolicy(attestation_consequence_policy=...): {exc}"
                    ) from exc
                object.__setattr__(
                    self,
                    "attestation_consequence_policy",
                    parsed_acp.model_dump(mode="json"),
                )
            else:
                raise SchemaDefinitionError(
                    "ClaimPolicy(attestation_consequence_policy=...) expects "
                    "ClaimAttestationConsequencePolicy, mapping, or CLEAR"
                )

        if self.requires_complete_input is not _UNSET:
            if _is_clear(self.requires_complete_input):
                object.__setattr__(self, "requires_complete_input", CLEAR)
            elif isinstance(self.requires_complete_input, (str, bytes)) or not isinstance(
                self.requires_complete_input, Sequence
            ):
                raise SchemaDefinitionError(
                    "ClaimPolicy(requires_complete_input=...) must be a sequence or CLEAR"
                )
            else:
                object.__setattr__(
                    self, "requires_complete_input", tuple(self.requires_complete_input)
                )

        if self.incomplete_fallback is not _UNSET:
            if _is_clear(self.incomplete_fallback):
                object.__setattr__(self, "incomplete_fallback", CLEAR)
            elif not isinstance(self.incomplete_fallback, (str, bool)):
                raise SchemaDefinitionError(
                    "ClaimPolicy(incomplete_fallback=...) must be str, bool, or CLEAR"
                )

        if self.canonical_form is not _UNSET:
            if _is_clear(self.canonical_form):
                object.__setattr__(self, "canonical_form", CLEAR)
            elif isinstance(self.canonical_form, (str, bytes)) or not isinstance(
                self.canonical_form, Sequence
            ):
                raise SchemaDefinitionError(
                    "ClaimPolicy(canonical_form=...) must be a sequence of transforms or CLEAR"
                )
            else:
                try:
                    cf = validate_canonical_form(tuple(self.canonical_form))
                except ValueError as exc:
                    raise SchemaDefinitionError(f"ClaimPolicy(canonical_form=...): {exc}") from exc
                object.__setattr__(self, "canonical_form", cf)

        if self.referent_sensitivity is not _UNSET:
            if _is_clear(self.referent_sensitivity):
                _reject_clear("referent_sensitivity")
            if self.referent_sensitivity not in _REFERENT_SENSITIVITIES:
                raise SchemaDefinitionError(
                    f"ClaimPolicy(referent_sensitivity=...) must be 'identity' or 'shell', "
                    f"got {self.referent_sensitivity!r}"
                )

        if self.inverse is not _UNSET:
            if _is_clear(self.inverse):
                object.__setattr__(self, "inverse", CLEAR)
            elif isinstance(self.inverse, ClaimInverse):
                fields_set = self.inverse.model_fields_set
                dumped = self.inverse.model_dump(mode="json")
                inv_patch = {k: dumped[k] for k in fields_set if k in dumped}
                object.__setattr__(self, "inverse", inv_patch if inv_patch else _UNSET)
            elif isinstance(self.inverse, ClaimInverseInput):
                inv_patch = self.inverse.model_dump(mode="json")
                object.__setattr__(self, "inverse", inv_patch if inv_patch else _UNSET)
            elif isinstance(self.inverse, Mapping):
                raw_inv: dict[str, Any] = {}
                for k, v in self.inverse.items():
                    if not isinstance(k, str):
                        raise SchemaDefinitionError(
                            f"ClaimPolicy(inverse=...) key {k!r} must be str"
                        )
                    if k not in {"tag", "key", "evidence_rules", "stale_after", "description"}:
                        raise SchemaDefinitionError(
                            f"ClaimPolicy(inverse=...): unknown field {k!r}"
                        )
                    if k in {"tag", "key", "evidence_rules"} and _is_clear(v):
                        _reject_clear(f"inverse.{k}")
                    if k == "stale_after":
                        raw_inv[k] = (
                            None
                            if _is_clear(v)
                            else _normalize_policy_duration(v, label="inverse.stale_after")
                        )
                    elif k == "description":
                        raw_inv[k] = None if _is_clear(v) else v
                    elif k == "evidence_rules" and isinstance(v, tuple):
                        raw_inv[k] = list(v)
                    else:
                        raw_inv[k] = v
                non_tag_inv = {k: v for k, v in raw_inv.items() if k != "tag"}
                if not non_tag_inv:
                    object.__setattr__(self, "inverse", _UNSET)
                else:
                    try:
                        parsed_inv = ClaimInverseInput.model_validate(raw_inv)
                    except ValidationError as exc:
                        raise SchemaDefinitionError(f"ClaimPolicy(inverse=...): {exc}") from exc
                    object.__setattr__(self, "inverse", parsed_inv.model_dump(mode="json"))
            else:
                raise SchemaDefinitionError(
                    "ClaimPolicy(inverse=...) expects ClaimInverse, mapping, or CLEAR"
                )

    def merge(self, other: ClaimPolicy) -> ClaimPolicy:
        """Combine two ``ClaimPolicy`` objects; explicit settings in ``other`` win recursively."""

        def _pick(name: str) -> Any:
            val_other = getattr(other, name)
            val_self = getattr(self, name)
            if val_other is _UNSET:
                return val_self
            if (
                name in ("resolution_policy", "precedence", "admission_policy")
                and isinstance(val_self, Mapping)
                and isinstance(val_other, Mapping)
            ):
                return {**val_self, **val_other}
            return val_other

        # Evidence freshness can arrive via either evidence_stale_after or evidence_freshness.
        stale_after: Any = _UNSET
        freshness: Any = _UNSET
        if other.evidence_stale_after is not _UNSET:
            stale_after = other.evidence_stale_after
        elif other.evidence_freshness is not _UNSET:
            freshness = other.evidence_freshness
        elif self.evidence_stale_after is not _UNSET:
            stale_after = self.evidence_stale_after
        elif self.evidence_freshness is not _UNSET:
            freshness = self.evidence_freshness

        return ClaimPolicy(
            default_role=_pick("default_role"),
            permitted_roles=_pick("permitted_roles"),
            evidence_requirement=_pick("evidence_requirement"),
            revision_evidence=_pick("revision_evidence"),
            contracts=_pick("contracts"),
            evidence_admission_policy=_pick("evidence_admission_policy"),
            evidence_stale_after=stale_after,
            evidence_freshness=freshness,
            unsure_hold_for=_pick("unsure_hold_for"),
            resolution_policy=_pick("resolution_policy"),
            precedence=_pick("precedence"),
            admission_policy=_pick("admission_policy"),
            attestation_consequence_policy=_pick("attestation_consequence_policy"),
            requires_complete_input=_pick("requires_complete_input"),
            incomplete_fallback=_pick("incomplete_fallback"),
            canonical_form=_pick("canonical_form"),
            referent_sensitivity=_pick("referent_sensitivity"),
            inverse=_pick("inverse"),
        )

    def to_input_patch(self) -> dict[str, Any]:
        """Lower stated policy fields into a merge-patch dict for ``ClaimTypeInputRecord``."""
        patch: dict[str, Any] = {}
        if self.default_role is not _UNSET:
            patch["default_role"] = None if self.default_role is CLEAR else self.default_role
        if self.permitted_roles is not _UNSET:
            patch["permitted_roles"] = self.permitted_roles
        if self.evidence_requirement is not _UNSET:
            patch["evidence_requirement"] = self.evidence_requirement
        if self.revision_evidence is not _UNSET:
            patch["revision_evidence"] = self.revision_evidence
        if self.contracts is not _UNSET:
            patch["evidence"] = self.contracts
        if self.evidence_admission_policy is not _UNSET:
            patch["evidence_admission_policy"] = dict(self.evidence_admission_policy)  # type: ignore[arg-type]
        if self.evidence_stale_after is not _UNSET:
            patch["evidence_freshness"] = (
                None
                if self.evidence_stale_after is CLEAR
                else {"stale_after": self.evidence_stale_after}
            )
        elif self.evidence_freshness is not _UNSET:
            patch["evidence_freshness"] = (
                None if self.evidence_freshness is CLEAR else dict(self.evidence_freshness)  # type: ignore[arg-type]
            )
        if self.unsure_hold_for is not _UNSET:
            patch["unsure_hold_for"] = (
                None if self.unsure_hold_for is CLEAR else self.unsure_hold_for
            )
        if self.resolution_policy is not _UNSET:
            patch["resolution_policy"] = dict(self.resolution_policy)  # type: ignore[arg-type]
        if self.precedence is not _UNSET:
            patch["precedence"] = dict(self.precedence)  # type: ignore[arg-type]
        if self.admission_policy is not _UNSET:
            patch["admission_policy"] = dict(self.admission_policy)  # type: ignore[arg-type]
        if self.attestation_consequence_policy is not _UNSET:
            patch["attestation_consequence_policy"] = (
                None
                if self.attestation_consequence_policy is CLEAR
                else dict(self.attestation_consequence_policy)  # type: ignore[arg-type]
            )
        if self.requires_complete_input is not _UNSET:
            patch["requires_complete_input"] = (
                () if self.requires_complete_input is CLEAR else self.requires_complete_input
            )
        if self.incomplete_fallback is not _UNSET:
            patch["incomplete_fallback"] = (
                None if self.incomplete_fallback is CLEAR else self.incomplete_fallback
            )
        if self.canonical_form is not _UNSET:
            patch["canonical_form"] = () if self.canonical_form is CLEAR else self.canonical_form
        if self.referent_sensitivity is not _UNSET:
            patch["referent_sensitivity"] = self.referent_sensitivity
        if self.inverse is not _UNSET:
            patch["inverse"] = None if self.inverse is CLEAR else dict(self.inverse)  # type: ignore[arg-type]
        return patch


_FIELD_TO_POLICY_OVERLAP: tuple[tuple[str, str], ...] = (
    ("role", "default_role"),
    ("permitted_roles", "permitted_roles"),
    ("evidence", "evidence_requirement"),
    ("revision_evidence", "revision_evidence"),
    ("contracts", "contracts"),
    ("canonical_form", "canonical_form"),
    ("referent_sensitivity", "referent_sensitivity"),
)


def _validate_field_policy_overlap(spec: FieldSpec) -> None:
    policy = spec.policy
    if policy is None:
        return
    for field_attr, policy_attr in _FIELD_TO_POLICY_OVERLAP:
        if getattr(spec, field_attr) is not None and getattr(policy, policy_attr) is not _UNSET:
            raise SchemaDefinitionError(
                f"Field() cannot specify both {field_attr}= and "
                f"policy=ClaimPolicy({policy_attr}=...); put policy settings in one place"
            )
    if spec.contracts is not None and policy.evidence_admission_policy is not _UNSET:
        raise SchemaDefinitionError(
            "Field() cannot combine contracts= with "
            "policy=ClaimPolicy(evidence_admission_policy=...)"
        )
    eff_evidence = (
        spec.evidence
        if spec.evidence is not None
        else (policy.evidence_requirement if policy.evidence_requirement is not _UNSET else None)
    )
    eff_contracts = (
        spec.contracts
        if spec.contracts is not None
        else (policy.contracts if policy.contracts is not _UNSET else None)
    )
    _validate_evidence_contracts(eff_evidence, eff_contracts)  # type: ignore[arg-type]


@dataclass(frozen=True)
class FieldSpec:
    """Declarative metadata attached via ``Annotated[T, Field(...)]`` or ``= Field(...)``."""

    default: Any = _MISSING
    default_factory: Callable[[], Any] | None = None
    max_len: int | None = None
    min_len: int | None = None
    pattern: str | None = None
    min: int | float | Decimal | None = None
    max: int | float | Decimal | None = None
    role: ClaimRole | None = None
    permitted_roles: tuple[ClaimRole, ...] | None = None
    key: bool = False
    description: str | None = None
    predicate: str | None = None
    evidence: EvidenceRequirement | None = None
    revision_evidence: RevisionEvidence | None = None
    contracts: tuple[str, ...] | None = None
    ordered: bool = False
    max_items: int | None = None
    list_value: bool = False
    canonical_form: tuple[str, ...] | None = None
    referent_sensitivity: Literal["identity", "shell"] | None = None
    policy: ClaimPolicy | None = None

    @property
    def effective_role(self) -> ClaimRole | None:
        """Default write role from ``Field(role=...)`` or ``ClaimPolicy(default_role=...)``."""
        if self.role is not None:
            return self.role
        if (
            self.policy is not None
            and isinstance(self.policy.default_role, str)
            and self.policy.default_role in _ACTIVE_ROLES
        ):
            return self.policy.default_role
        return None

    def merge(self, other: FieldSpec) -> FieldSpec:
        """Combine two ``FieldSpec`` objects; explicit attributes in ``other`` win."""
        merged_evidence = other.evidence if other.evidence is not None else self.evidence
        merged_contracts = other.contracts if other.contracts is not None else self.contracts
        _validate_evidence_contracts(merged_evidence, merged_contracts)
        if self.policy is not None and other.policy is not None:
            merged_policy: ClaimPolicy | None = self.policy.merge(other.policy)
        else:
            merged_policy = other.policy if other.policy is not None else self.policy
        merged = FieldSpec(
            default=other.default if other.default is not _MISSING else self.default,
            default_factory=(
                other.default_factory if other.default_factory is not None else self.default_factory
            ),
            max_len=other.max_len if other.max_len is not None else self.max_len,
            min_len=other.min_len if other.min_len is not None else self.min_len,
            pattern=other.pattern if other.pattern is not None else self.pattern,
            min=other.min if other.min is not None else self.min,
            max=other.max if other.max is not None else self.max,
            role=other.role if other.role is not None else self.role,
            permitted_roles=(
                other.permitted_roles if other.permitted_roles is not None else self.permitted_roles
            ),
            key=self.key or other.key,
            description=other.description if other.description is not None else self.description,
            predicate=other.predicate if other.predicate is not None else self.predicate,
            evidence=merged_evidence,
            revision_evidence=(
                other.revision_evidence
                if other.revision_evidence is not None
                else self.revision_evidence
            ),
            contracts=merged_contracts,
            ordered=self.ordered or other.ordered,
            max_items=other.max_items if other.max_items is not None else self.max_items,
            list_value=self.list_value or other.list_value,
            canonical_form=(
                other.canonical_form if other.canonical_form is not None else self.canonical_form
            ),
            referent_sensitivity=(
                other.referent_sensitivity
                if other.referent_sensitivity is not None
                else self.referent_sensitivity
            ),
            policy=merged_policy,
        )
        _validate_field_policy_overlap(merged)
        return merged


def Field(
    *,
    default: Any = _MISSING,
    default_factory: Callable[[], Any] | None = None,
    max_len: int | None = None,
    min_len: int | None = None,
    pattern: str | None = None,
    min: int | float | Decimal | None = None,
    max: int | float | Decimal | None = None,
    role: ClaimRole | None = None,
    permitted_roles: tuple[ClaimRole, ...] | None = None,
    key: bool = False,
    description: str | None = None,
    predicate: str | None = None,
    evidence: EvidenceRequirement | None = None,
    revision_evidence: RevisionEvidence | None = None,
    contracts: Sequence[str] | str | None = None,
    ordered: bool = False,
    max_items: int | None = None,
    list_value: bool = False,
    canonical_form: tuple[str, ...] | None = None,
    referent_sensitivity: Literal["identity", "shell"] | None = None,
    policy: ClaimPolicy | None = None,
) -> Any:
    """Declare field constraints or ClaimType metadata on a ``Subject`` subclass.

    Use either as metadata inside ``Annotated[str, Field(max_len=64)]`` or as a
    field default value ``owner: str = Field(max_len=64, role="observation")``.
    Attach ClaimType governance & evidence rules via ``Field(policy=ClaimPolicy(...))``.
    """
    if revision_evidence is not None and revision_evidence not in ("replace", "accumulate"):
        raise SchemaDefinitionError(
            f"Field(..., revision_evidence=...) must be 'replace' or 'accumulate', "
            f"got {revision_evidence!r}"
        )
    if policy is not None and not isinstance(policy, ClaimPolicy):
        raise SchemaDefinitionError(
            f"Field(..., policy=...) expects a ClaimPolicy instance, got {type(policy).__name__}"
        )
    norm_contracts = _normalize_field_contracts(contracts)
    _validate_evidence_contracts(evidence, norm_contracts)
    spec = FieldSpec(
        default=default,
        default_factory=default_factory,
        max_len=max_len,
        min_len=min_len,
        pattern=pattern,
        min=min,
        max=max,
        role=role,
        permitted_roles=permitted_roles,
        key=key,
        description=description,
        predicate=predicate,
        evidence=evidence,
        revision_evidence=revision_evidence,
        contracts=norm_contracts,
        ordered=ordered,
        max_items=max_items,
        list_value=list_value,
        canonical_form=canonical_form,
        referent_sensitivity=referent_sensitivity,
        policy=policy,
    )
    _validate_field_policy_overlap(spec)
    return spec


@dataclass(frozen=True)
class SubjectFieldInfo:
    """Resolved field descriptor for one declared attribute of a ``Subject`` subclass."""

    name: str
    predicate: str
    annotation: Any
    field_type: FieldType
    cardinality: Literal["one", "many"]
    optional: bool
    is_ref: bool
    ref_kinds: tuple[str, ...]
    spec: FieldSpec
    default: Any = _MISSING
    default_factory: Callable[[], Any] | None = None
    ref_models: tuple[type[Subject], ...] = ()

    @property
    def is_key(self) -> bool:
        return self.spec.key

    @property
    def has_default(self) -> bool:
        return self.default is not _MISSING or self.default_factory is not None

    def make_default(self) -> Any:
        if self.default_factory is not None:
            return self.default_factory()
        if isinstance(self.default, list):
            return list(self.default)
        if isinstance(self.default, dict):
            return dict(self.default)
        if isinstance(self.default, set):
            return set(self.default)
        return self.default

    def claim_type_input_record(
        self,
        subject_kind: str,
        *,
        predecessor: ClaimType | None = None,
        declared_kinds: tuple[str, ...] | None = None,
        explicit_description: str | None = None,
    ) -> ClaimTypeInputRecord:
        """Build the canonical ``ClaimTypeInputRecord`` for this field.

        When ``predecessor`` is provided, only explicitly declared policy/structural
        changes are placed on the record so shared ``claim_type_input_defaults``
        recursive merge-patch preserves every omitted sibling.
        """
        kinds = declared_kinds if declared_kinds is not None else (subject_kind,)
        desc = explicit_description if explicit_description is not None else self.spec.description
        payload: dict[str, Any] = {"predicate": self.predicate}
        if predecessor is None:
            payload["cardinality"] = self.cardinality
            payload["allowed_subject_kinds"] = kinds
            payload["value"] = self.field_type.model_dump(mode="json")
            payload["description"] = desc or f"{self.name} of {subject_kind}"
        else:
            if self.cardinality != predecessor.cardinality:
                payload["cardinality"] = self.cardinality
            if self.field_type != predecessor.value:
                payload["value"] = self.field_type.model_dump(mode="json")
            merged_kinds = tuple(sorted(set(predecessor.allowed_subject_kinds) | set(kinds)))
            if merged_kinds != tuple(predecessor.allowed_subject_kinds):
                payload["allowed_subject_kinds"] = merged_kinds
            if desc is not None:
                payload["description"] = desc

        if self.spec.role is not None:
            payload["default_role"] = self.spec.role
        if self.spec.permitted_roles is not None:
            payload["permitted_roles"] = tuple(
                sorted(set(self.spec.permitted_roles), key=lambda r: r.encode("utf-8"))
            )
        if self.spec.evidence is not None:
            payload["evidence_requirement"] = self.spec.evidence
        if self.spec.revision_evidence is not None:
            payload["revision_evidence"] = self.spec.revision_evidence
        if self.spec.contracts is not None:
            payload["evidence"] = self.spec.contracts
        if self.spec.canonical_form is not None:
            payload["canonical_form"] = self.spec.canonical_form
        if self.spec.referent_sensitivity is not None:
            payload["referent_sensitivity"] = self.spec.referent_sensitivity
        if self.spec.policy is not None:
            payload.update(self.spec.policy.to_input_patch())

        return ClaimTypeInputRecord.model_validate(payload)


def _is_union_origin(origin: Any) -> bool:
    return origin is Union or origin is types.UnionType


def _unwrap_annotated(annotation: Any) -> tuple[Any, FieldSpec]:
    spec = FieldSpec()
    current = annotation
    while get_origin(current) is Annotated:
        args = get_args(current)
        current = args[0]
        for meta in args[1:]:
            if isinstance(meta, FieldSpec):
                spec = spec.merge(meta)
    return current, spec


def _unwrap_optional(annotation: Any) -> tuple[Any, bool, FieldSpec]:
    current, spec = _unwrap_annotated(annotation)
    origin = get_origin(current)
    if _is_union_origin(origin):
        members = get_args(current)
        non_none = [m for m in members if m is not type(None)]
        if len(non_none) != len(members):
            if len(non_none) == 1:
                inner, inner_spec = _unwrap_annotated(non_none[0])
                return inner, True, spec.merge(inner_spec)
            raise SchemaDefinitionError(
                f"unsupported union annotation {annotation!r}; unions are only supported for "
                "T | None and inside Ref[KindA | KindB]"
            )
    return current, False, spec


def _resolve_ref_target_kinds(
    arg: Any, *, field_name: str, owner: type[Subject]
) -> tuple[tuple[str, ...], tuple[type[Subject], ...]]:
    origin = get_origin(arg)
    parts = get_args(arg) if _is_union_origin(origin) else (arg,)
    by_kind: dict[str, type[Subject]] = {}
    for part in parts:
        part, _ = _unwrap_annotated(part)
        if isinstance(part, type) and issubclass(part, Subject) and part is not Subject:
            by_kind.setdefault(part.subject_kind(), part)
        elif part is Any:
            raise SchemaDefinitionError(
                f"{owner.__name__}.{field_name}: Ref[...] requires explicit Subject subclass(es), "
                "not Any"
            )
        else:
            raise SchemaDefinitionError(
                f"{owner.__name__}.{field_name}: Ref[...] target {part!r} "
                "must be a Subject subclass"
            )
    unique = tuple(sorted(by_kind, key=lambda k: k.encode("utf-8")))
    if not unique:
        raise SchemaDefinitionError(
            f"{owner.__name__}.{field_name}: Ref[...] must name at least one Subject subclass"
        )
    return unique, tuple(by_kind[k] for k in unique)


def _annotation_to_field_type(
    annotation: Any,
    spec: FieldSpec,
    *,
    field_name: str,
    owner: type[Subject],
) -> tuple[FieldType, bool, tuple[str, ...], tuple[type[Subject], ...]]:
    current, extra = _unwrap_annotated(annotation)
    spec = spec.merge(extra)
    origin = get_origin(current)

    if current is str:
        return (
            StringType(min_len=spec.min_len, max_len=spec.max_len, pattern=spec.pattern),
            False,
            (),
            (),
        )
    if current is bool:
        return BoolType(), False, (), ()
    if current is int:
        return (
            IntType(
                min=int(spec.min) if spec.min is not None else None,
                max=int(spec.max) if spec.max is not None else None,
            ),
            False,
            (),
            (),
        )
    if current is float or current is Decimal:
        return (
            NumberType(
                min=str(spec.min) if spec.min is not None else None,
                max=str(spec.max) if spec.max is not None else None,
            ),
            False,
            (),
            (),
        )
    if current is datetime:
        return DateTimeType(), False, (), ()
    if current is date:
        return DateType(), False, (), ()
    if origin is Literal:
        members = get_args(current)
        if not members or not all(isinstance(m, str) for m in members):
            raise SchemaDefinitionError(
                f"{owner.__name__}.{field_name}: Literal[...] enum members "
                "must be non-empty strings"
            )
        return EnumType(members=tuple(members), ordered=spec.ordered), False, (), ()
    if origin is Ref or current is Ref:
        args = get_args(current)
        if len(args) != 1:
            raise SchemaDefinitionError(
                f"{owner.__name__}.{field_name}: bare Ref must be parameterized as Ref[TargetKind]"
            )
        kinds, models = _resolve_ref_target_kinds(args[0], field_name=field_name, owner=owner)
        return SubjectType(subject_kinds=kinds), True, kinds, models
    if origin is list:
        args = get_args(current)
        if len(args) != 1:
            raise SchemaDefinitionError(
                f"{owner.__name__}.{field_name}: list must be parameterized as list[T]"
            )
        item_type, is_ref, ref_kinds, ref_models = _annotation_to_field_type(
            args[0], FieldSpec(), field_name=field_name, owner=owner
        )
        max_items = spec.max_items or _DEFAULT_LIST_VALUE_MAX_ITEMS
        return ListType(item=item_type, max_items=max_items), is_ref, ref_kinds, ref_models
    raise SchemaDefinitionError(
        f"{owner.__name__}.{field_name}: unsupported field annotation {annotation!r}; "
        "supported types are str, int, float, bool, date, datetime, Literal[...], "
        "Ref[Kind], list[T], T | None, and Annotated[T, Field(...)]"
    )


def _resolve_model_hints(
    cls: type[Subject], localns: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    # Precedence (lowest -> highest): global registry fallback, typing helpers,
    # defining module globals, exec() globals, enclosing function Subject locals,
    # explicit caller localns, and the model itself.
    merged_locals: dict[str, Any] = dict(_REGISTERED_MODELS_BY_NAME)
    merged_locals.update(
        {
            "Annotated": Annotated,
            "Any": Any,
            "CLEAR": CLEAR,
            "ClaimPolicy": ClaimPolicy,
            "ClassVar": ClassVar,
            "Decimal": Decimal,
            "Field": Field,
            "Literal": Literal,
            "Ref": Ref,
            "Subject": Subject,
            "date": date,
            "datetime": datetime,
        }
    )
    mod = sys.modules.get(cls.__module__)
    if mod is not None and cls.__module__ != "builtins":
        merged_locals.update(vars(mod))
    captured_globals = getattr(cls, "__subject_defining_globals__", None)
    if captured_globals:
        merged_locals.update(captured_globals)
    captured_locals = getattr(cls, "__subject_defining_locals__", None)
    if captured_locals:
        merged_locals.update(captured_locals)
    if localns:
        merged_locals.update(localns)
    merged_locals[cls.__name__] = cls
    try:
        return get_type_hints(cls, localns=merged_locals, include_extras=True)
    except NameError as exc:
        raise SchemaDefinitionError(
            f"{cls.__name__}: unresolved forward reference in field annotations: {exc}"
        ) from exc


_REGISTERED_MODELS_BY_NAME: dict[str, type[Subject]] = {}
_RESERVED_CLASS_ATTRS = frozenset(
    {"kind", "id_prefix", "key", "description", "uniqueness", "minted"}
)
_INTERNAL_INSTANCE_ATTRS = frozenset(
    {
        "_cx_values",
        "_cx_claims",
        "_cx_conflicts",
        "_cx_coordinate",
        "_cx_set_fields",
        "_cx_key",
        "_cx_key_conflict",
        "id",
    }
)


class _SubjectKeyDescriptor:
    """Class ``Model.key`` returns key field names; instance ``row.key`` returns authored key."""

    def __init__(self, declared: tuple[str, ...] = ()) -> None:
        self.declared = declared

    def __get__(self, instance: Subject | None, owner: type[Subject] | None = None) -> Any:
        if instance is None:
            return self.declared
        return instance._instance_key()  # noqa: SLF001

    def __set__(self, instance: Subject, value: Any) -> None:
        raise AttributeError(f"{type(instance).__name__}.key is read-only")


def _annotation_uses_field(annotation: Any) -> bool:
    """Return True when a type annotation attaches ``Field(...)`` metadata anywhere inside."""
    if isinstance(annotation, FieldSpec):
        return True
    if isinstance(annotation, str):
        try:
            tree = ast.parse(annotation, mode="eval")
        except SyntaxError:
            return False
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                func = node.func
                if isinstance(func, ast.Name) and func.id == "Field":
                    return True
                if isinstance(func, ast.Attribute) and func.attr == "Field":
                    return True
        return False
    args = get_args(annotation)
    if args:
        return any(_annotation_uses_field(arg) for arg in args)
    return False


def _refuse_builtin_id_field(cls: type[Subject]) -> None:
    raise SchemaDefinitionError(
        f"{cls.__name__}.id: built-in 'id' is inherited automatically and cannot carry "
        "Field(...) constraints; omit 'id' for the built-in key or declare a domain natural "
        "key with Field(key=True) on another attribute"
    )


def _is_classvar(annotation: Any) -> bool:
    if annotation is ClassVar or get_origin(annotation) is ClassVar:
        return True
    if isinstance(annotation, str):
        stripped = annotation.strip()
        return stripped == "ClassVar" or stripped.startswith(("ClassVar[", "typing.ClassVar["))
    return False


@dataclass_transform(kw_only_default=True, field_specifiers=(Field,))
class _SubjectMeta(type):
    """Metaclass supplying PEP 681 dataclass_transform to Subject and all subclasses."""


class Subject(metaclass=_SubjectMeta):
    """Declarative base class for typed Cruxible Subjects.

    Subclasses define fields using standard Python type annotations::

        class Mitigation(Subject):
            owner: str
            active: bool

        class Decision(Subject):
            status: Literal["active", "waived_temporary", "accepted_risk", "invalidated"]
            depends_on: list[Ref[Premise | Mitigation]] = []
    """

    kind: ClassVar[str]
    id_prefix: ClassVar[str] = ""
    if TYPE_CHECKING:
        key: ClassVar[Any]
    else:
        key = _SubjectKeyDescriptor()
    uniqueness: ClassVar[Literal["unique", "hint"] | None] = None
    minted: ClassVar[bool] = False
    description: ClassVar[str | None] = None

    __subject_fields_cache__: ClassVar[dict[str, SubjectFieldInfo] | None] = None
    __subject_kind_name__: ClassVar[str] = ""
    __subject_key_names__: ClassVar[tuple[str, ...]] = ()
    __subject_raw_defaults__: ClassVar[dict[str, Any]] = {}

    id: str = ""

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        explicit_kind = cls.__dict__.get("kind")
        if explicit_kind is not None:
            if not isinstance(explicit_kind, str) or not _KIND_RE.fullmatch(explicit_kind):
                raise SchemaDefinitionError(
                    f"{cls.__name__}.kind={explicit_kind!r} must be a lowercase identifier "
                    "(optionally dotted, e.g. 'decision' or 'sec.vuln')"
                )
            kind_name = explicit_kind
        else:
            inherited_kind = next(
                (
                    base.__subject_kind_name__
                    for base in cls.__mro__[1:]
                    if base is not Subject
                    and issubclass(base, Subject)
                    and base.__subject_kind_name__
                ),
                None,
            )
            kind_name = inherited_kind or _camel_to_snake(cls.__name__)
        cls.__subject_kind_name__ = kind_name
        cls.__subject_fields_cache__ = None

        raw_key = cls.__dict__.get("key", _MISSING)
        if raw_key is not _MISSING:
            if isinstance(raw_key, _SubjectKeyDescriptor):
                declared_key = raw_key.declared
            elif isinstance(raw_key, tuple) and all(isinstance(k, str) for k in raw_key):
                declared_key = raw_key
            else:
                raise SchemaDefinitionError(
                    f"{cls.__name__}.key must be a tuple of field name strings, got {raw_key!r}"
                )
            cls.__subject_key_names__ = declared_key
            setattr(cls, "key", _SubjectKeyDescriptor(declared_key))
        else:
            inherited_key = next(
                (
                    base.__subject_key_names__
                    for base in cls.__mro__[1:]
                    if base is not Subject and issubclass(base, Subject)
                ),
                (),
            )
            cls.__subject_key_names__ = inherited_key

        raw_defaults: dict[str, Any] = {}
        for base in reversed(cls.__mro__[1:]):
            if base is Subject or not issubclass(base, Subject):
                continue
            raw_defaults.update(base.__subject_raw_defaults__)
        own_annotations = cls.__dict__.get("__annotations__", {})
        if isinstance(cls.__dict__.get("id"), FieldSpec):
            _refuse_builtin_id_field(cls)
        if "id" in own_annotations and _annotation_uses_field(own_annotations["id"]):
            _refuse_builtin_id_field(cls)
        for attr_name in own_annotations:
            if attr_name == "id" or attr_name.startswith("_") or attr_name in _RESERVED_CLASS_ATTRS:
                continue
            if _is_classvar(own_annotations[attr_name]):
                continue
            if attr_name in cls.__dict__:
                val = cls.__dict__[attr_name]
                raw_defaults[attr_name] = val
                if isinstance(val, FieldSpec):
                    delattr(cls, attr_name)
        cls.__subject_raw_defaults__ = raw_defaults
        defining_globals: Mapping[str, Any] | None = None
        defining_locals: dict[str, Any] | None = None
        try:
            frame: Any = sys._getframe(1)
            while frame is not None and frame.f_globals is globals():
                frame = frame.f_back
            if frame is not None:
                if cls.__module__ not in sys.modules or cls.__module__ == "builtins":
                    defining_globals = frame.f_globals
                if frame.f_locals is not frame.f_globals:
                    defining_locals = {
                        k: v
                        for k, v in frame.f_locals.items()
                        if isinstance(v, type) and issubclass(v, Subject)
                    } or None
        except ValueError:
            defining_globals = None
            defining_locals = None
        cls.__subject_defining_globals__ = defining_globals  # type: ignore[attr-defined]
        cls.__subject_defining_locals__ = defining_locals  # type: ignore[attr-defined]
        _REGISTERED_MODELS_BY_NAME[cls.__name__] = cls

    @classmethod
    def subject_kind(cls) -> str:
        """Return the canonical Cruxible SubjectKind name for this model."""
        if cls is Subject:
            raise SchemaDefinitionError("Subject base class has no concrete kind")
        return cls.__subject_kind_name__

    @classmethod
    def subject_fields(
        cls, *, localns: Mapping[str, Any] | None = None
    ) -> dict[str, SubjectFieldInfo]:
        """Resolve and cache all declared field descriptors for this ``Subject`` subclass."""
        if cls is Subject:
            return {}
        if cls.__subject_fields_cache__ is not None and localns is None:
            return cls.__subject_fields_cache__

        hints = _resolve_model_hints(cls, localns=localns)
        kind_name = cls.subject_kind()
        declared_keys = set(cls.key)
        fields: dict[str, SubjectFieldInfo] = {}
        seen_names: list[str] = []
        for base in reversed(cls.__mro__):
            if base is Subject or not issubclass(base, Subject):
                continue
            own_ann = base.__dict__.get("__annotations__", {})
            if "id" in own_ann and _annotation_uses_field(hints.get("id")):
                _refuse_builtin_id_field(cls)
            for name in own_ann:
                if name not in seen_names:
                    seen_names.append(name)

        for name in seen_names:
            if name == "id" or name.startswith("_") or name in _RESERVED_CLASS_ATTRS:
                continue
            hint = hints.get(name)
            if hint is None or _is_classvar(hint):
                continue
            unwrapped, is_optional, ann_spec = _unwrap_optional(hint)
            raw_default = cls.__subject_raw_defaults__.get(name, _MISSING)
            if isinstance(raw_default, FieldSpec):
                spec = ann_spec.merge(raw_default)
                default = spec.default
                default_factory = spec.default_factory
            else:
                spec = ann_spec
                default = raw_default
                default_factory = spec.default_factory
            if name in declared_keys and not spec.key:
                spec = spec.merge(FieldSpec(key=True))
            if is_optional and default is _MISSING and default_factory is None:
                default = None

            origin = get_origin(unwrapped)
            if origin is list and not spec.list_value:
                args = get_args(unwrapped)
                if len(args) != 1:
                    raise SchemaDefinitionError(
                        f"{cls.__name__}.{name}: list must be parameterized as list[T]"
                    )
                item_type, is_ref, ref_kinds, ref_models = _annotation_to_field_type(
                    args[0], spec, field_name=name, owner=cls
                )
                cardinality: Literal["one", "many"] = "many"
                field_type = item_type
            else:
                field_type, is_ref, ref_kinds, ref_models = _annotation_to_field_type(
                    unwrapped, spec, field_name=name, owner=cls
                )
                cardinality = "one"

            predicate = spec.predicate or f"{kind_name}.{name}"
            if spec.key and cardinality != "one":
                raise SchemaDefinitionError(
                    f"{cls.__name__}.{name}: key fields must be single-valued (not list[T])"
                )
            fields[name] = SubjectFieldInfo(
                name=name,
                predicate=predicate,
                annotation=hint,
                field_type=field_type,
                cardinality=cardinality,
                optional=is_optional,
                is_ref=is_ref,
                ref_kinds=ref_kinds,
                spec=spec,
                default=default,
                default_factory=default_factory,
                ref_models=ref_models,
            )

        unknown_keys = declared_keys - set(fields)
        if unknown_keys:
            raise SchemaDefinitionError(
                f"{cls.__name__}.key names unknown field(s): {', '.join(sorted(unknown_keys))}"
            )
        if localns is None:
            cls.__subject_fields_cache__ = fields
        return fields

    @classmethod
    def key_fields(cls) -> tuple[SubjectFieldInfo, ...]:
        """Return declared key fields in declaration (or explicit ``key`` tuple) order."""
        fields = cls.subject_fields()
        if cls.key:
            return tuple(fields[name] for name in cls.key)
        return tuple(info for info in fields.values() if info.is_key)

    @classmethod
    def ref_for(cls, subject_id: str) -> Ref[Self]:
        """Return a typed bare canonical ``Ref`` for ``subject_id`` of this kind."""
        return Ref(cls, subject_id)

    @classmethod
    def emit(
        cls,
        cx: Any,
        *,
        fields: Sequence[str] | Mapping[str, str] | None = None,
        create: Literal["never", "if_absent"] = "if_absent",
        role: Any = None,
        replaces: Sequence[Any] | None = None,
        key: Mapping[str, str] | None = None,
        records: str | None = None,
    ) -> Any:
        """Build a canonical ``PipelineTarget`` targeting this ``Subject`` kind."""
        from cruxible_client.authoring.pipeline import build_subject_pipeline_target

        return build_subject_pipeline_target(
            cx,
            cls,
            fields=fields,
            create=create,
            role=role,
            replaces=replaces,
            key=key,
            records=records,
        )

    def __init__(self, *, id: str = "", key: Any = None, **kwargs: Any) -> None:
        cls = type(self)
        fields = cls.subject_fields()
        unknown = set(kwargs) - set(fields)
        if unknown:
            names = ", ".join(sorted(unknown))
            raise TypeError(f"{cls.__name__}() got unexpected field(s): {names}")
        values: dict[str, Any] = {}
        set_fields: set[str] = set()
        for name, info in fields.items():
            if name in kwargs:
                values[name] = _coerce_field_value(info, kwargs[name], owner=cls)
                set_fields.add(name)
            elif info.has_default:
                values[name] = info.make_default()
            else:
                raise TypeError(f"{cls.__name__}() missing required field: {name!r}")
        key_fields = cls.key_fields()
        cx_key: Any = None
        if key_fields:
            if key is not None:
                key_names = ", ".join(kf.name for kf in key_fields)
                raise TypeError(
                    f"{cls.__name__}() declares key field(s) {key_names}; "
                    "pass those field(s) instead of key="
                )
        elif cls.minted:
            if key is not None:
                raise TypeError(f"{cls.__name__}() is minted and does not accept an authored key")
        elif key is not None:
            if not isinstance(key, (str, int, bool)):
                raise TypeError(
                    f"{cls.__name__}.key: expected str, int, bool, or None, "
                    f"got {type(key).__name__}"
                )
            if isinstance(key, str) and not key:
                raise ValueError(f"{cls.__name__}.key must be a non-empty string")
            cx_key = key
        else:
            cx_key = id or None
        object.__setattr__(self, "id", id)
        object.__setattr__(self, "_cx_key", cx_key)
        object.__setattr__(self, "_cx_key_conflict", ())
        object.__setattr__(self, "_cx_values", values)
        object.__setattr__(self, "_cx_claims", {})
        object.__setattr__(self, "_cx_conflicts", {})
        object.__setattr__(self, "_cx_coordinate", None)
        object.__setattr__(self, "_cx_set_fields", frozenset(set_fields))

    @classmethod
    def _from_read(
        cls,
        *,
        subject_id: str,
        values: Mapping[str, Any],
        claims_by_field: Mapping[str, tuple[Any, ...]],
        conflicts_by_field: Mapping[str, tuple[Any, ...]],
        coordinate: Any = None,
        default_key: Any = None,
        default_key_conflict: tuple[Any, ...] = (),
    ) -> Self:
        instance = cls.__new__(cls)
        object.__setattr__(instance, "id", subject_id)
        object.__setattr__(instance, "_cx_key", default_key)
        object.__setattr__(instance, "_cx_key_conflict", tuple(default_key_conflict))
        object.__setattr__(instance, "_cx_values", dict(values))
        object.__setattr__(
            instance, "_cx_claims", {k: tuple(v) for k, v in claims_by_field.items()}
        )
        object.__setattr__(
            instance, "_cx_conflicts", {k: tuple(v) for k, v in conflicts_by_field.items()}
        )
        object.__setattr__(instance, "_cx_coordinate", coordinate)
        object.__setattr__(instance, "_cx_set_fields", frozenset(values))
        return instance

    def _instance_key(self) -> Any:
        cls = type(self)
        key_fields = cls.key_fields()
        if len(key_fields) == 1:
            return getattr(self, key_fields[0].name)
        if len(key_fields) > 1:
            return {kf.name: getattr(self, kf.name) for kf in key_fields}
        if cls.minted:
            return None
        key_conflict = object.__getattribute__(self, "_cx_key_conflict")
        if key_conflict:
            sid = object.__getattribute__(self, "id")
            raise ContendedClaimError(f"{cls.subject_kind()}/{sid}", "id", key_conflict)
        return object.__getattribute__(self, "_cx_key")

    if not TYPE_CHECKING:

        def __getattribute__(self, name: str) -> Any:
            if name.startswith("__") or name in _INTERNAL_INSTANCE_ATTRS:
                return object.__getattribute__(self, name)
            cls = object.__getattribute__(self, "__class__")
            fields = cls.__subject_fields_cache__
            if fields is not None and name in fields:
                conflicts = object.__getattribute__(self, "_cx_conflicts")
                if name in conflicts:
                    sid = object.__getattribute__(self, "id")
                    raise ContendedClaimError(f"{cls.subject_kind()}/{sid}", name, conflicts[name])
                values = object.__getattribute__(self, "_cx_values")
                if name in values:
                    return values[name]
                info = fields[name]
                if info.cardinality == "many":
                    return []
                if info.optional:
                    return None
                if info.has_default:
                    return info.make_default()
                return None
            return object.__getattribute__(self, name)

    def __setattr__(self, name: str, value: Any) -> None:
        if name in _INTERNAL_INSTANCE_ATTRS:
            object.__setattr__(self, name, value)
            return
        fields = type(self).subject_fields()
        if name in fields:
            values = object.__getattribute__(self, "_cx_values")
            values[name] = _coerce_field_value(fields[name], value, owner=type(self))
            conflicts = object.__getattribute__(self, "_cx_conflicts")
            conflicts.pop(name, None)
            return
        raise AttributeError(f"{type(self).__name__!r} has no field {name!r}")

    @property
    def ref(self) -> Ref[Self]:
        """Bare canonical ``Ref[Self]`` for this Subject (requires non-empty ``id``)."""
        if not self.id:
            raise ValueError(f"{type(self).__name__} has no id yet")
        return Ref(type(self), self.id)

    @property
    def conflicts(self) -> dict[str, tuple[Any, ...]]:
        """Map of contended single-valued field names to their contending live Claim views."""
        return dict(object.__getattribute__(self, "_cx_conflicts"))

    def claims(self, field: str | None = None) -> tuple[Any, ...]:
        """Return live Claim views for ``field``, or all fields when ``field`` is None."""
        by_field: Mapping[str, tuple[Any, ...]] = object.__getattribute__(self, "_cx_claims")
        if field is not None:
            return by_field.get(field, ())
        out: list[Any] = []
        for items in by_field.values():
            out.extend(items)
        return tuple(out)

    def proof(self, field: str) -> Any:
        """Return opt-in provenance (``ClaimView``) for ``field``.

        Single-valued fields return the single ``ClaimView`` (or ``None`` when
        absent, or a tuple of views when contended). Cardinality-many fields
        return a tuple of ``ClaimView``s.
        """
        fields = type(self).subject_fields()
        info = fields.get(field)
        items = self.claims(field)
        if info is not None and info.cardinality == "many":
            return items
        if not items:
            return None
        if len(items) == 1:
            return items[0]
        return items

    def to_dict(self) -> dict[str, Any]:
        """Return plain field values (including ``id`` and authored default ``key``);
        raises on contended fields.
        """
        out: dict[str, Any] = {"id": self.id}
        cls = type(self)
        if not cls.minted and not cls.key_fields():
            authored_key = self._instance_key()
            if authored_key is not None:
                out["key"] = authored_key
        for name in cls.subject_fields():
            out[name] = getattr(self, name)
        return out

    def __repr__(self) -> str:
        parts = [f"id={self.id!r}"] if self.id else []
        cls = type(self)
        if not cls.minted and not cls.key_fields():
            key_conflict = object.__getattribute__(self, "_cx_key_conflict")
            cx_key = object.__getattribute__(self, "_cx_key")
            if key_conflict:
                parts.append(f"key=<contended:{len(key_conflict)}>")
            elif cx_key is not None and (not isinstance(cx_key, str) or cx_key != self.id):
                parts.append(f"key={cx_key!r}")
        conflicts = object.__getattribute__(self, "_cx_conflicts")
        values = object.__getattribute__(self, "_cx_values")
        for name in cls.subject_fields():
            if name in conflicts:
                parts.append(f"{name}=<contended:{len(conflicts[name])}>")
            elif name in values:
                parts.append(f"{name}={values[name]!r}")
        return f"{cls.__name__}({', '.join(parts)})"

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Subject) or type(self) is not type(other):
            return NotImplemented
        self_key = object.__getattribute__(self, "_cx_key")
        other_key = object.__getattribute__(other, "_cx_key")
        return bool(
            self.id == other.id
            and type(self_key) is type(other_key)
            and self_key == other_key
            and object.__getattribute__(self, "_cx_values")
            == object.__getattribute__(other, "_cx_values")
            and object.__getattribute__(self, "_cx_conflicts")
            == object.__getattribute__(other, "_cx_conflicts")
        )


_KindSelector = str | type[Subject]
_PredicateSelector = str | tuple[type[Subject], str]


def _kind_name(kind: _KindSelector) -> str:
    if isinstance(kind, str):
        return kind
    if isinstance(kind, type) and issubclass(kind, Subject) and kind is not Subject:
        return kind.subject_kind()
    raise TypeError(f"Expected a Subject subclass or kind name, got {kind!r}")


def _model_field(model: type[Subject], name: str) -> SubjectFieldInfo:
    if not isinstance(model, type) or not issubclass(model, Subject) or model is Subject:
        raise TypeError(f"Expected a Subject subclass, got {model!r}")
    fields = model.subject_fields()
    if not isinstance(name, str) or name not in fields:
        raise TypeError(
            f"{model.__name__} has no field {name!r}; available fields: {', '.join(fields)}"
        )
    return fields[name]


def _predicate_name(selector: _PredicateSelector) -> str:
    if isinstance(selector, str):
        return selector
    if not isinstance(selector, tuple) or len(selector) != 2:
        raise TypeError(f"Expected a predicate or (Model, field), got {selector!r}")
    return _model_field(*selector).predicate


def _ref_predicate(ref: Ref[Any], name: str) -> str:
    """Typed slots also accept a canonical predicate, as in attest()."""
    if not isinstance(name, str):
        raise TypeError(f"Expected field name str for {ref!r}, got {name!r}")
    if ref._model is None:
        return name
    fields = ref._model.subject_fields()
    if name not in fields and any(info.predicate == name for info in fields.values()):
        return name
    return _model_field(ref._model, name).predicate


def _coerce_single_value(info: SubjectFieldInfo, value: Any, *, owner: type[Subject]) -> Any:
    if isinstance(info.field_type, ListType):
        if not isinstance(value, (list, tuple)):
            raise TypeError(
                f"{owner.__name__}.{info.name}: expected list, got {type(value).__name__}"
            )
        item_info = SubjectFieldInfo(
            name=info.name,
            predicate=info.predicate,
            annotation=info.annotation,
            field_type=info.field_type.item,
            cardinality="one",
            optional=False,
            is_ref=info.is_ref,
            ref_kinds=info.ref_kinds,
            spec=FieldSpec(),
        )
        return [_coerce_single_value(item_info, item, owner=owner) for item in value]
    if info.is_ref:
        if isinstance(value, Ref):
            if info.ref_kinds and value.kind not in info.ref_kinds:
                allowed = " | ".join(info.ref_kinds)
                raise TypeError(
                    f"{owner.__name__}.{info.name}: expected Ref[{allowed}], got {value!r}"
                )
            return value
        if isinstance(value, Subject):
            return _coerce_single_value(info, value.ref, owner=owner)
        if isinstance(value, str):
            parsed = Ref.parse(value)
            if info.ref_kinds and parsed.kind not in info.ref_kinds:
                allowed = " | ".join(info.ref_kinds)
                raise TypeError(
                    f"{owner.__name__}.{info.name}: expected Ref[{allowed}], got {value!r}"
                )
            return parsed
        raise TypeError(
            f"{owner.__name__}.{info.name}: expected Ref or canonical 'kind/id', "
            f"got {type(value).__name__}"
        )
    if isinstance(info.field_type, BoolType) and not isinstance(value, bool):
        raise TypeError(f"{owner.__name__}.{info.name}: expected bool, got {type(value).__name__}")
    if isinstance(info.field_type, IntType) and (
        isinstance(value, bool) or not isinstance(value, int)
    ):
        raise TypeError(f"{owner.__name__}.{info.name}: expected int, got {type(value).__name__}")
    if isinstance(info.field_type, NumberType) and (
        isinstance(value, bool) or not isinstance(value, (int, float, Decimal))
    ):
        raise TypeError(
            f"{owner.__name__}.{info.name}: expected float/int/Decimal, got {type(value).__name__}"
        )
    if isinstance(info.field_type, StringType) and not isinstance(value, str):
        raise TypeError(f"{owner.__name__}.{info.name}: expected str, got {type(value).__name__}")
    if isinstance(info.field_type, EnumType):
        if not isinstance(value, str) or value not in info.field_type.members:
            raise ValueError(
                f"{owner.__name__}.{info.name}: invalid enum value {value!r}; "
                f"expected one of {', '.join(info.field_type.members)}"
            )
    if isinstance(info.field_type, DateTimeType) and not isinstance(value, (datetime, str)):
        raise TypeError(
            f"{owner.__name__}.{info.name}: expected datetime, got {type(value).__name__}"
        )
    if isinstance(info.field_type, DateType) and (
        isinstance(value, datetime) or not isinstance(value, (date, str))
    ):
        raise TypeError(f"{owner.__name__}.{info.name}: expected date, got {type(value).__name__}")
    return value


def _coerce_field_value(info: SubjectFieldInfo, value: Any, *, owner: type[Subject]) -> Any:
    if value is None:
        if info.optional:
            return None
        raise TypeError(f"{owner.__name__}.{info.name}: field is not optional (got None)")
    if info.cardinality == "many":
        if not isinstance(value, (list, tuple)):
            raise TypeError(
                f"{owner.__name__}.{info.name}: expected list, got {type(value).__name__}"
            )
        return [_coerce_single_value(info, item, owner=owner) for item in value]
    return _coerce_single_value(info, value, owner=owner)


def to_wire_claim_value(info: SubjectFieldInfo, value: Any) -> ClaimValue:
    """Convert a Python field value (single item for cardinality-many) to a wire ClaimValue."""
    if isinstance(value, Ref):
        if value._target is not None:
            return value._target  # type: ignore[no-any-return]
        return value.canonical
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, float):
        raise SchemaDefinitionError(
            f"{info.predicate}: float values cannot be authored as Claims. Cruxible "
            "number Claims require canonical integers. Use a scaled int "
            "(e.g. confidence_pct: int) or declare a decimal string field (str)."
        )
    if isinstance(value, list):
        return [to_wire_claim_value(info, item) for item in value]
    return value  # type: ignore[no-any-return]


def _typed_ref_from_raw(info: SubjectFieldInfo, raw: str) -> Ref[Any]:
    parsed = Ref.parse(raw)
    for model_cls in info.ref_models:
        if model_cls.subject_kind() == parsed.kind:
            return Ref(model_cls, parsed.id)
    return parsed


def from_wire_claim_value(info: SubjectFieldInfo, value: Any) -> Any:
    """Convert a decoded Claim literal/subject value into its typed Python runtime value."""
    if value is None:
        return None
    if isinstance(info.field_type, ListType) and isinstance(value, list):
        item_info = SubjectFieldInfo(
            name=info.name,
            predicate=info.predicate,
            annotation=info.annotation,
            field_type=info.field_type.item,
            cardinality="one",
            optional=False,
            is_ref=info.is_ref,
            ref_kinds=info.ref_kinds,
            spec=FieldSpec(),
            ref_models=info.ref_models,
        )
        return [from_wire_claim_value(item_info, item) for item in value]
    if info.is_ref:
        if isinstance(value, Ref):
            if value._model is None:
                for model_cls in info.ref_models:
                    if model_cls.subject_kind() == value.kind:
                        return Ref(
                            model_cls,
                            value.id,
                            pending_key=value._pending_key,
                            target=value._target,
                            owner_tx_id=value._owner_tx_id,
                        )
            return value
        if isinstance(value, list):
            return [_typed_ref_from_raw(info, str(item)) for item in value]
        if isinstance(value, str):
            return _typed_ref_from_raw(info, value)
        if isinstance(value, Mapping) and "subject_path" in value:
            return _typed_ref_from_raw(info, str(value["subject_path"]))
    if isinstance(info.field_type, DateTimeType) and isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return value
    if isinstance(info.field_type, DateType) and isinstance(value, str):
        try:
            return date.fromisoformat(value)
        except ValueError:
            return value
    if isinstance(info.field_type, NumberType) and isinstance(value, str):
        try:
            return float(value)
        except ValueError:
            return value
    return value


def _claim_type_content_digest(claim_type: ClaimType) -> str:
    """Content digest of a ClaimType excluding lifecycle lineage."""
    return claim_type_digest(
        claim_type.model_copy(update={"lifecycle": ArtifactLifecycle()})
    ).tagged


def _explicit_policy_patch(info: SubjectFieldInfo) -> dict[str, Any]:
    """Return only explicitly stated policy/field overrides for a ``SubjectFieldInfo``."""
    patch: dict[str, Any] = {}
    if info.spec.role is not None:
        patch["default_role"] = info.spec.role
    if info.spec.permitted_roles is not None:
        patch["permitted_roles"] = tuple(
            sorted(set(info.spec.permitted_roles), key=lambda r: r.encode("utf-8"))
        )
    if info.spec.evidence is not None:
        patch["evidence_requirement"] = info.spec.evidence
    if info.spec.revision_evidence is not None:
        patch["revision_evidence"] = info.spec.revision_evidence
    if info.spec.contracts is not None:
        patch["evidence"] = info.spec.contracts
    if info.spec.canonical_form is not None:
        patch["canonical_form"] = info.spec.canonical_form
    if info.spec.referent_sensitivity is not None:
        patch["referent_sensitivity"] = info.spec.referent_sensitivity
    if info.spec.policy is not None:
        patch.update(info.spec.policy.to_input_patch())
    return patch


_SHARED_NESTED_POLICY_KEYS = frozenset(
    {"resolution_policy", "precedence", "admission_policy", "inverse"}
)


def _merge_shared_explicit_patches(
    predicate: str,
    group: Sequence[tuple[str, SubjectFieldInfo]],
) -> tuple[dict[str, Any], str | None]:
    """Combine explicit patches across models sharing ``predicate`` order-independently."""
    first_kind, first_info = group[0]
    for other_kind, other_info in group[1:]:
        if (other_info.cardinality, other_info.field_type) != (
            first_info.cardinality,
            first_info.field_type,
        ):
            raise SchemaDefinitionError(
                f"shared predicate {predicate!r} declared with incompatible definitions on "
                f"{first_kind!r} and {other_kind!r}"
            )

    merged: dict[str, Any] = {}
    key_owners: dict[str, str] = {}
    nested_owners: dict[tuple[str, str], str] = {}
    merged_desc: str | None = None
    desc_owner: str | None = None

    for kind_name, info in group:
        if info.spec.description is not None:
            if merged_desc is not None and merged_desc != info.spec.description:
                raise SchemaDefinitionError(
                    f"shared predicate {predicate!r} declared with conflicting descriptions on "
                    f"{desc_owner!r} and {kind_name!r}"
                )
            merged_desc = info.spec.description
            desc_owner = kind_name

        patch = _explicit_policy_patch(info)
        for key, val in patch.items():
            if key in _SHARED_NESTED_POLICY_KEYS and isinstance(val, Mapping):
                existing_val = merged.get(key)
                if existing_val is None and key not in merged:
                    merged[key] = dict(val)
                    key_owners[key] = kind_name
                    for sub_k in val:
                        nested_owners[(key, sub_k)] = kind_name
                elif isinstance(existing_val, Mapping):
                    combined = dict(existing_val)
                    for sub_k, sub_v in val.items():
                        if sub_k in combined and combined[sub_k] != sub_v:
                            other = nested_owners.get((key, sub_k), key_owners.get(key, "?"))
                            raise SchemaDefinitionError(
                                f"shared predicate {predicate!r} declared with conflicting "
                                f"{key}.{sub_k} on {other!r} and {kind_name!r}"
                            )
                        combined[sub_k] = sub_v
                        nested_owners[(key, sub_k)] = kind_name
                    merged[key] = combined
                else:
                    raise SchemaDefinitionError(
                        f"shared predicate {predicate!r} declared with incompatible {key} on "
                        f"{key_owners.get(key, '?')!r} and {kind_name!r}"
                    )
            else:
                if key in merged and merged[key] != val:
                    raise SchemaDefinitionError(
                        f"shared predicate {predicate!r} declared with incompatible {key} on "
                        f"{key_owners[key]!r} and {kind_name!r}"
                    )
                merged[key] = val
                key_owners[key] = kind_name

    if "evidence" in merged and "evidence_admission_policy" in merged:
        raise SchemaDefinitionError(
            f"shared predicate {predicate!r} cannot combine contracts and "
            "evidence_admission_policy across models"
        )
    if merged.get("evidence_requirement") == "none" and "evidence" in merged:
        raise SchemaDefinitionError(
            f"shared predicate {predicate!r} cannot combine evidence_requirement='none' "
            "with contracts across models"
        )
    return merged, merged_desc


def _build_shared_claim_type_record(
    predicate: str,
    group: Sequence[tuple[str, SubjectFieldInfo]],
    *,
    predecessor: ClaimType | None,
    declared_kinds: tuple[str, ...],
) -> tuple[ClaimTypeInputRecord, bool]:
    """Build one order-independent ``ClaimTypeInputRecord`` for a (possibly shared) predicate."""
    ordered_group = sorted(group, key=lambda item: item[0].encode("utf-8"))
    merged_patch, merged_desc = _merge_shared_explicit_patches(predicate, ordered_group)
    _first_kind, first_info = ordered_group[0]
    payload: dict[str, Any] = {"predicate": predicate}
    if predecessor is None:
        payload["cardinality"] = first_info.cardinality
        payload["allowed_subject_kinds"] = declared_kinds
        payload["value"] = first_info.field_type.model_dump(mode="json")
        payload["description"] = merged_desc or f"{first_info.name} of {declared_kinds[0]}"
    else:
        if first_info.cardinality != predecessor.cardinality:
            payload["cardinality"] = first_info.cardinality
        if first_info.field_type != predecessor.value:
            payload["value"] = first_info.field_type.model_dump(mode="json")
        merged_kinds = tuple(sorted(set(predecessor.allowed_subject_kinds) | set(declared_kinds)))
        if merged_kinds != tuple(predecessor.allowed_subject_kinds):
            payload["allowed_subject_kinds"] = merged_kinds
        if merged_desc is not None:
            payload["description"] = merged_desc
    payload.update(merged_patch)
    return ClaimTypeInputRecord.model_validate(payload), merged_desc is not None


@dataclass(frozen=True)
class CompiledSubjectKind:
    """One compiled SubjectKind decision plus per-value attribution."""

    kind_name: str
    model: type[Subject]
    member: SubjectKindInput | None
    existing: Any | None
    attribution: dict[str, ValueOrigin]


@dataclass(frozen=True)
class CompiledClaimType:
    """One compiled ClaimType (new, revised, or unchanged) plus per-value attribution."""

    predicate: str
    claim_type: ClaimType
    predecessor: ClaimType | None
    member: ClaimTypeInput | ClaimTypeSuccessionInput | None
    action: Literal["created", "revised", "unchanged"]
    attribution: dict[str, ValueOrigin]


@dataclass(frozen=True)
class SubjectSchemaCompilation:
    """Full compilation result from ``Subject`` models: wire members + resolved definitions."""

    members: list[SubjectKindInput | ClaimTypeInput | ClaimTypeSuccessionInput]
    subject_kinds: tuple[CompiledSubjectKind, ...]
    claim_types: tuple[CompiledClaimType, ...]


def _model_kind_origin(model: type[Subject]) -> ValueOrigin:
    if "kind" in model.__dict__:
        return "explicit"
    for base in model.__mro__[1:]:
        if base is Subject or not issubclass(base, Subject):
            continue
        if "kind" in base.__dict__:
            return "inherited"
    return "inferred"


def _apply_schema_field_inferred_attribution(
    base_attr: dict[str, ValueOrigin],
    *,
    info: SubjectFieldInfo,
    is_new: bool,
    explicit_desc: bool,
    predicate_explicit: bool,
) -> dict[str, ValueOrigin]:
    """Refine ClaimType attribution with Python-annotation inferred origins."""
    attr = dict(base_attr)
    if is_new:
        attr["predicate"] = "explicit" if predicate_explicit else "inferred"
        attr["allowed_subject_kinds"] = "inferred"
        attr["cardinality"] = "inferred"
        attr["value"] = "inferred"
        attr["value_type"] = "inferred"
        if isinstance(info.field_type, EnumType):
            attr["enum_members"] = "inferred"
        if isinstance(info.field_type, SubjectType):
            attr["ref_target_kind"] = "inferred"
        attr["description"] = "explicit" if explicit_desc else "inferred"
    else:
        attr["predicate"] = "explicit" if predicate_explicit else "inherited"
        attr["value_type"] = attr.get("value", "inherited")
        if isinstance(info.field_type, EnumType):
            attr["enum_members"] = attr.get("value", "inherited")
        if isinstance(info.field_type, SubjectType):
            attr["ref_target_kind"] = attr.get("value", "inherited")
    return attr


def compile_subject_schema(
    models: Iterable[type[Subject]],
    *,
    existing_kinds: Mapping[str, Any] | None = None,
    existing_claim_types: Mapping[str, ClaimType] | None = None,
    localns: Mapping[str, Any] | None = None,
) -> SubjectSchemaCompilation:
    """Compile declarative ``Subject`` classes into wire members and resolved definitions."""
    model_list = list(models)
    namespace: dict[str, Any] = {m.__name__: m for m in model_list}
    if localns:
        namespace.update(localns)

    known_kinds = dict(existing_kinds or {})
    known_types = dict(existing_claim_types or {})
    members: list[SubjectKindInput | ClaimTypeInput | ClaimTypeSuccessionInput] = []
    compiled_kinds: list[CompiledSubjectKind] = []
    compiled_types: list[CompiledClaimType] = []
    emitted_kinds: set[str] = set()
    emitted_predicates: set[str] = set()

    # Pass 1: emit SubjectKind declarations and collect field declarations grouped by predicate.
    grouped_fields: dict[str, list[tuple[str, SubjectFieldInfo]]] = {}
    predicate_order: list[str] = []

    for model in model_list:
        if not (isinstance(model, type) and issubclass(model, Subject) and model is not Subject):
            raise SchemaDefinitionError(f"expected a Subject subclass, got {model!r}")
        kind_name = model.subject_kind()
        fields = model.subject_fields(localns=namespace)
        key_infos = (
            tuple(fields[name] for name in model.key)
            if model.key
            else tuple(info for info in fields.values() if info.is_key)
        )
        key_predicates = tuple(info.predicate for info in key_infos)

        if kind_name not in emitted_kinds:
            kind_origin = _model_kind_origin(model)
            if kind_name not in known_kinds and kind_origin == "inherited":
                kind_origin = "inferred"
            if kind_name in known_kinds:
                compiled_kinds.append(
                    CompiledSubjectKind(
                        kind_name=kind_name,
                        model=model,
                        member=None,
                        existing=known_kinds[kind_name],
                        attribution={
                            "kind": kind_origin,
                            "identity_rule": "inherited",
                            "keys": "inherited",
                            "minted": "inherited",
                            "uniqueness": "inherited",
                            "description": "inherited",
                        },
                    )
                )
            else:
                explicit_doc = model.description is not None
                doc_text = model.description or (model.__doc__ or "").strip() or None
                desc_origin: ValueOrigin = (
                    "explicit"
                    if explicit_doc
                    else ("inferred" if doc_text is not None else "defaulted")
                )
                uniq_origin: ValueOrigin = (
                    "explicit" if model.uniqueness is not None else "defaulted"
                )
                if key_predicates:
                    sk_input = SubjectKindInput(
                        kind="subject_kind",
                        name=kind_name,
                        description=doc_text,
                        keys=key_predicates,
                        uniqueness=model.uniqueness or "unique",
                    )
                    members.append(sk_input)
                    compiled_kinds.append(
                        CompiledSubjectKind(
                            kind_name=kind_name,
                            model=model,
                            member=sk_input,
                            existing=None,
                            attribution={
                                "kind": kind_origin,
                                "identity_rule": "explicit",
                                "keys": "explicit",
                                "minted": "defaulted",
                                "uniqueness": uniq_origin,
                                "description": desc_origin,
                            },
                        )
                    )
                elif model.minted:
                    sk_input = SubjectKindInput(
                        kind="subject_kind",
                        name=kind_name,
                        description=doc_text,
                        minted=True,
                    )
                    members.append(sk_input)
                    compiled_kinds.append(
                        CompiledSubjectKind(
                            kind_name=kind_name,
                            model=model,
                            member=sk_input,
                            existing=None,
                            attribution={
                                "kind": kind_origin,
                                "identity_rule": "explicit",
                                "keys": "defaulted",
                                "minted": "explicit",
                                "uniqueness": "defaulted",
                                "description": desc_origin,
                            },
                        )
                    )
                else:
                    id_predicate = f"{kind_name}.id"
                    if id_predicate not in emitted_predicates and id_predicate not in known_types:
                        id_record = ClaimTypeInputRecord(
                            predicate=id_predicate,
                            cardinality="one",
                            allowed_subject_kinds=(kind_name,),
                            value=StringType(min_len=1),
                            description=f"Identifier of {kind_name}",
                            evidence_requirement="none",
                            canonical_form=("nfc", "trim"),
                        )
                        id_lowered, id_attr = lower_claim_type_input_with_attribution(
                            id_record, tree={}
                        )
                        id_attr.update(
                            {
                                "predicate": "inferred",
                                "allowed_subject_kinds": "inferred",
                                "cardinality": "inferred",
                                "value": "inferred",
                                "value_type": "inferred",
                                "description": "inferred",
                                "evidence_requirement": "inferred",
                                "canonical_form": "defaulted",
                            }
                        )
                        id_member = ClaimTypeInput(kind="claim_type", claim_type=id_lowered)
                        members.append(id_member)
                        compiled_types.append(
                            CompiledClaimType(
                                predicate=id_predicate,
                                claim_type=id_lowered,
                                predecessor=None,
                                member=id_member,
                                action="created",
                                attribution=id_attr,
                            )
                        )
                        emitted_predicates.add(id_predicate)
                    sk_input = SubjectKindInput(
                        kind="subject_kind",
                        name=kind_name,
                        description=doc_text,
                        keys=(id_predicate,),
                        uniqueness=model.uniqueness or "unique",
                    )
                    members.append(sk_input)
                    compiled_kinds.append(
                        CompiledSubjectKind(
                            kind_name=kind_name,
                            model=model,
                            member=sk_input,
                            existing=None,
                            attribution={
                                "kind": kind_origin,
                                "identity_rule": "inferred",
                                "keys": "inferred",
                                "minted": "defaulted",
                                "uniqueness": uniq_origin,
                                "description": desc_origin,
                            },
                        )
                    )
            emitted_kinds.add(kind_name)

        for info in fields.values():
            if info.predicate not in grouped_fields:
                grouped_fields[info.predicate] = []
                predicate_order.append(info.predicate)
            grouped_fields[info.predicate].append((kind_name, info))

    # Pass 2: validate shared predicates and emit one ClaimType / succession per predicate.
    for predicate in predicate_order:
        if predicate in emitted_predicates:
            continue
        emitted_predicates.add(predicate)
        group = grouped_fields[predicate]
        _first_kind, first_info = group[0]
        declared_kinds = tuple(sorted({k for k, _ in group}))
        predicate_explicit = any(info.spec.predicate is not None for _, info in group)
        existing = known_types.get(predicate)
        record, explicit_desc = _build_shared_claim_type_record(
            predicate,
            group,
            predecessor=existing,
            declared_kinds=declared_kinds,
        )
        if existing is None:
            lowered, raw_attr = lower_claim_type_input_with_attribution(record, tree={})
            attr = _apply_schema_field_inferred_attribution(
                raw_attr,
                info=first_info,
                is_new=True,
                explicit_desc=explicit_desc,
                predicate_explicit=predicate_explicit,
            )
            ct_member = ClaimTypeInput(kind="claim_type", claim_type=lowered)
            members.append(ct_member)
            compiled_types.append(
                CompiledClaimType(
                    predicate=predicate,
                    claim_type=lowered,
                    predecessor=None,
                    member=ct_member,
                    action="created",
                    attribution=attr,
                )
            )
        else:
            pred_tree = {claim_type_path(existing.predicate): render_claim_type(existing)}
            successor, raw_attr = lower_claim_type_input_with_attribution(record, tree=pred_tree)
            attr = _apply_schema_field_inferred_attribution(
                raw_attr,
                info=first_info,
                is_new=False,
                explicit_desc=explicit_desc,
                predicate_explicit=predicate_explicit,
            )
            if _claim_type_content_digest(successor) != _claim_type_content_digest(existing):
                succ_member = ClaimTypeSuccessionInput(
                    kind="claim_type_succession",
                    successor=successor,
                    carry_all=True,
                )
                members.append(succ_member)
                compiled_types.append(
                    CompiledClaimType(
                        predicate=predicate,
                        claim_type=successor,
                        predecessor=existing,
                        member=succ_member,
                        action="revised",
                        attribution=attr,
                    )
                )
            else:
                compiled_types.append(
                    CompiledClaimType(
                        predicate=predicate,
                        claim_type=existing,
                        predecessor=existing,
                        member=None,
                        action="unchanged",
                        attribution=attr,
                    )
                )

    return SubjectSchemaCompilation(
        members=members,
        subject_kinds=tuple(compiled_kinds),
        claim_types=tuple(compiled_types),
    )


def subject_schema_inputs(
    models: Iterable[type[Subject]],
    *,
    existing_kinds: Mapping[str, Any] | None = None,
    existing_claim_types: Mapping[str, ClaimType] | None = None,
    localns: Mapping[str, Any] | None = None,
) -> list[SubjectKindInput | ClaimTypeInput | ClaimTypeSuccessionInput]:
    """Compile declarative ``Subject`` classes into canonical authoring input members.

    Skips kinds and ClaimTypes that already match accepted state. Groups shared
    predicates declared across multiple models, checks structural agreement, and
    emits their union of ``allowed_subject_kinds`` once. Emits
    ``ClaimTypeSuccessionInput(carry_all=True)`` when an accepted ClaimType
    changes structurally or in policy (preserving omitted policy siblings via
    shared recursive merge-patch).
    """
    return compile_subject_schema(
        models,
        existing_kinds=existing_kinds,
        existing_claim_types=existing_claim_types,
        localns=localns,
    ).members


_SUBJECT_RESERVED_FIELD_NAMES = (
    frozenset(name for name in dir(Subject) if not name.startswith("_"))
    | _RESERVED_CLASS_ATTRS
    | {"id", "ref", "claims", "proof", "conflicts"}
)


def safe_python_field_name(leaf: str) -> str:
    """Return a valid Python identifier for a ClaimType predicate leaf."""
    cleaned = re.sub(r"[^0-9a-zA-Z_]", "_", leaf)
    if not cleaned or cleaned[0].isdigit():
        cleaned = f"f_{cleaned}"
    if keyword.iskeyword(cleaned) or cleaned in _SUBJECT_RESERVED_FIELD_NAMES:
        cleaned = f"{cleaned}_"
    return cleaned


def kind_to_class_name(kind: str) -> str:
    """Convert a dotted or snake_case SubjectKind name into a clean PascalCase class name."""
    parts = [segment for chunk in kind.split(".") for segment in chunk.split("_") if segment]
    name = "".join(part[0].upper() + part[1:] for part in parts) or "Item"
    if name[0].isdigit() or keyword.iskeyword(name):
        name = f"Kind{name}"
    return name


__all__ = [
    "CLEAR",
    "ClaimPolicy",
    "CompiledClaimType",
    "CompiledSubjectKind",
    "ContendedClaimError",
    "Field",
    "FieldSpec",
    "Ref",
    "SchemaDefinitionError",
    "Subject",
    "SubjectFieldInfo",
    "SubjectPatch",
    "SubjectSchemaCompilation",
    "compile_subject_schema",
    "from_wire_claim_value",
    "kind_to_class_name",
    "normalize_subject_ref",
    "ref",
    "safe_python_field_name",
    "subject_schema_inputs",
    "to_wire_claim_value",
]
