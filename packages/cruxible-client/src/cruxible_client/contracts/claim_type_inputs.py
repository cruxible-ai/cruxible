"""The authored ClaimType input and its lowering: the short form's defaults.

One ClaimType input -- state what differs from the defaults -- and the one
function that lowers it to a whole ClaimType. The daemon's
``claim-type propose`` route, ``claim-type migrate`` and the SDK's
``ChangeSetDraft.field`` all lower through :func:`lower_claim_type_input`, so a
field defined on any surface takes the same defaults and has the same digest.
Pure: it reads nothing but the predecessor (and, for digest-named rules, the
tree) it is given.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Annotated, Any, Literal, TypeAlias, cast

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    GetJsonSchemaHandler,
    StrictBool,
    StrictStr,
    TypeAdapter,
    ValidationError,
    ValidationInfo,
    WithJsonSchema,
    field_validator,
    model_serializer,
    model_validator,
)
from pydantic.json_schema import JsonSchemaValue
from pydantic_core import CoreSchema

from cruxible_client.contracts.artifacts import (
    ArtifactIdentity,
    ArtifactLifecycle,
    parse_artifact_identity,
)
from cruxible_client.contracts.canonical import canonical_bytes
from cruxible_client.contracts.canonical_forms import CanonicalTransform
from cruxible_client.contracts.captures import (
    COORDINATOR_SELF_SOURCE_CONTRACT_ID,
    DIRECT_SELF_ASSERTED_CONTRACT_ID,
    FOREIGN_SOURCE_CONTRACT_PREFIX,
    SNAPSHOT_SOURCE_CONTRACT_PREFIX,
    capture_contract_digest,
    parse_capture_contract,
)
from cruxible_client.contracts.claim_type_structure import (
    ClaimRole,
    HistoricalClaimRole,
    active_claim_roles,
)
from cruxible_client.contracts.claim_types import (
    ClaimAttestationConsequencePolicy,
    ClaimFreshnessDuration,
    ClaimInverse,
    ClaimInverseKey,
    ClaimPrecedence,
    ClaimType,
    EvidenceRequirement,
    RevisionEvidence,
    canonical_description_text,
    claim_type_digest,
    claim_type_path,
    parse_claim_type,
)
from cruxible_client.contracts.codes import CurrentCode
from cruxible_client.contracts.errors import FormatError
from cruxible_client.contracts.policies import (
    CAPTURE_CONTRACT_REF_ROLE,
    PER_FILE_EVIDENCE_RULE_REPAIR,
    CaptureContractAdmission,
    ClaimAdmissionPolicy,
    ClaimEvidenceAdmissionPolicy,
    ClaimResolutionPolicy,
    added_per_file_contracts,
)
from cruxible_client.contracts.public_names import public_name, stored_contract_name
from cruxible_client.contracts.shapes import (
    EnumType,
    FieldType,
    StringType,
    SubjectType,
    coerce_field_type,
    value_members,
)
from cruxible_client.contracts.subject_kinds import SubjectKind
from cruxible_client.contracts.temporal import parse_iso_duration_microseconds


class _StrictClaimTypeInputModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ClaimTypeInputValidationError(FormatError):
    """A decision-only ClaimType input violates its final artifact contract."""

    error_code = "cruxible.claim_type.input_invalid"

    def __init__(self, validation_error: ValidationError | ValueError | str) -> None:
        if isinstance(validation_error, ValidationError):
            details = []
            for error in validation_error.errors(include_url=False):
                path = "$" + "".join(
                    f"[{part}]" if isinstance(part, int) else f".{part}" for part in error["loc"]
                )
                details.append(f"{path}: {error['msg']}")
            super().__init__(f"{self.error_code}: {'; '.join(details)}")
        else:
            super().__init__(f"{self.error_code}: {validation_error}")


_MERGED_INPUT_FIELDS = (
    "description",
    "member_descriptions",
    "default_role",
    "evidence_requirement",
    "revision_evidence",
    "canonical_form",
    "inverse",
)

#: The structural fields an edit keeps from its predecessor when left out.
_STRUCTURAL_INPUT_FIELDS = (
    "value",
    "precedence",
    "requires_complete_input",
    "incomplete_fallback",
    "allowed_subject_kinds",
    "cardinality",
    "permitted_roles",
    "referent_sensitivity",
    "evidence_admission_policy",
    "admission_policy",
    "resolution_policy",
    "pins",
    "evidence_freshness",
    "attestation_consequence_policy",
    "unsure_hold_for",
)

#: The predicate is required by the model; cardinality has no inferred default.
_REQUIRED_NEW_FIELDS = ("cardinality",)

#: Fields that always have a value: named or left out, never ``null``.
_NEVER_NULL_FIELDS = (
    "allowed_subject_kinds",
    "cardinality",
    "value",
    "precedence",
    "permitted_roles",
    "referent_sensitivity",
    "evidence_admission_policy",
    "admission_policy",
    "resolution_policy",
    "evidence_requirement",
    "revision_evidence",
)

#: Allowed keys inside ``resolution_policy`` and those that cannot be ``null``.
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
_RESOLUTION_POLICY_NEVER_NULL = frozenset(
    {
        "tag",
        "cardinality",
        "eligible_verdicts",
        "require_current",
        "selector",
        "conflict_result",
    }
)
_RESOLUTION_POLICY_CLEARABLE_LISTS = frozenset({"required_basis_kinds"})

#: Allowed keys inside ``admission_policy`` and those clearable to ``[]``.
_ADMISSION_POLICY_KEYS = frozenset({"tag", "corroboration_requirements", "freeze_requirements"})
_ADMISSION_POLICY_CLEARABLE_LISTS = frozenset({"corroboration_requirements", "freeze_requirements"})

#: Value origin labels for per-value attribution across authoring surfaces.
ValueOrigin: TypeAlias = Literal["explicit", "defaulted", "inferred", "inherited"]


def format_human_iso_duration(microseconds: int) -> str:
    """Format whole microseconds as a compact human-readable ISO-8601 duration.

    Produces ``P7D`` for exact whole days, ``PT12H`` for exact whole hours,
    ``PT30M`` for exact whole minutes, and composite ``P{d}DT{h}H{m}M{s}S``
    otherwise; always round-trips through :func:`parse_iso_duration_microseconds`.
    """

    if microseconds < 0:
        raise ValueError("an ISO-8601 duration is nonnegative")
    if microseconds == 0:
        return "PT0S"
    days, rem = divmod(microseconds, 86_400_000_000)
    hours, rem = divmod(rem, 3_600_000_000)
    minutes, rem = divmod(rem, 60_000_000)
    seconds, frac = divmod(rem, 1_000_000)
    date_part = f"{days}D" if days else ""
    time_parts: list[str] = []
    if hours:
        time_parts.append(f"{hours}H")
    if minutes:
        time_parts.append(f"{minutes}M")
    if seconds or frac:
        tail = f".{frac:06d}".rstrip("0") if frac else ""
        time_parts.append(f"{seconds}{tail}S")
    time_part = f"T{''.join(time_parts)}" if time_parts else ""
    return f"P{date_part}{time_part}"


def _duration_input(value: object) -> object:
    # An ISO-8601 duration (``P30D``) is the authored spelling; the stored
    # ClaimType keeps whole microseconds, so the bytes are what they were.
    if isinstance(value, str):
        return {"microseconds": parse_iso_duration_microseconds(value)}
    return value


#: A duration as authored: an ISO-8601 string (``P30D``, ``PT12H``) or
#: ``{microseconds: N}``; lowered to microseconds.
ClaimDurationInput = Annotated[
    ClaimFreshnessDuration,
    BeforeValidator(_duration_input, json_schema_input_type=str | ClaimFreshnessDuration),
]


#: Active ClaimRole schema with HistoricalClaimRole parsing so merge-patch
#: lowering can preserve inherited historical roles while rejecting newly
#: authored retired roles in ``_stated_semantics``.
_ActiveClaimRoleInput = Annotated[
    HistoricalClaimRole,
    WithJsonSchema(TypeAdapter(ClaimRole).json_schema()),
]


def _refuse_retired_claim_role(field: str) -> None:
    raise ValueError(
        f"{field} cannot newly author retired Claim role 'environment_binding'; "
        "use active roles (normative, observation, derivation)"
    )


class ClaimPrecedenceInput(_StrictClaimTypeInputModel):
    """Merge-patch input for ClaimType precedence.

    Both ``roles`` and ``revisable_by_procedures`` are optional so an edit may
    patch either sibling without resetting the other. Accepts full
    :class:`ClaimPrecedence` instances as well.
    """

    roles: tuple[_ActiveClaimRoleInput, ...] | None = None
    revisable_by_procedures: tuple[_ActiveClaimRoleInput, ...] | None = None

    @model_validator(mode="before")
    @classmethod
    def _coerce_precedence(cls, value: object) -> object:
        if isinstance(value, ClaimPrecedence):
            fields_set = value.model_fields_set
            return {
                name: getattr(value, name)
                for name in ("roles", "revisable_by_procedures")
                if name in fields_set
            }
        return value

    @model_validator(mode="after")
    def _validate_stated(self, info: ValidationInfo) -> ClaimPrecedenceInput:
        for field_name in ("roles", "revisable_by_procedures"):
            if field_name in self.model_fields_set and getattr(self, field_name) is None:
                raise ValueError(
                    f"precedence.{field_name} cannot be null: name a value or leave it out"
                )
        inherited_nested = frozenset(
            info.context.get("inherited_precedence_fields", ())
            if isinstance(info.context, Mapping)
            else ()
        )
        inherited_top = frozenset(
            info.context.get("inherited_fields", ()) if isinstance(info.context, Mapping) else ()
        )
        if "precedence" not in inherited_top:
            if (
                self.roles is not None
                and "roles" not in inherited_nested
                and "environment_binding" in self.roles
            ):
                _refuse_retired_claim_role("precedence")
            if (
                self.revisable_by_procedures is not None
                and "revisable_by_procedures" not in inherited_nested
                and "environment_binding" in self.revisable_by_procedures
            ):
                _refuse_retired_claim_role("precedence")
        if self.roles is not None:
            role_set = set(self.roles)
            if len(role_set) != len(self.roles) or role_set not in (
                {"normative", "observation", "derivation"},
                {"normative", "environment_binding", "observation", "derivation"},
            ):
                raise ValueError("precedence.roles orders every role exactly once")
        if self.revisable_by_procedures is not None:
            if len(set(self.revisable_by_procedures)) != len(self.revisable_by_procedures):
                raise ValueError("revisable_by_procedures contains distinct roles")
            if self.roles is not None and not set(self.revisable_by_procedures).issubset(
                set(self.roles)
            ):
                raise ValueError(
                    "revisable_by_procedures must name roles declared in precedence.roles"
                )
        return self

    @model_serializer(mode="wrap")
    def _merge_patch_wire(self, handler: Any) -> dict[str, object]:
        payload = cast(dict[str, object], handler(self))
        for field_name in tuple(payload):
            if field_name not in self.model_fields_set:
                payload.pop(field_name, None)
        return payload


class ClaimEvidenceFreshnessInput(_StrictClaimTypeInputModel):
    """How long a Claim's evidence stays current; ``stale_after`` takes ``P30D``."""

    tag: Literal["playbill-claim-evidence-freshness-v1"] = "playbill-claim-evidence-freshness-v1"
    stale_after: ClaimDurationInput


class ClaimTypeMemberDescriptionInput(_StrictClaimTypeInputModel):
    """What one literal enum member means; lowering normalizes and sorts these."""

    member: str | int | bool | None
    description: str


#: What each modelling and policy lint means and how to fix it, one line each:
#: every surface prints a lint's code with this text.
CLAIM_TYPE_LINT_TEXT: dict[str, str] = {
    "cruxible.claim_type.description_missing": "state what one value of this field means",
    "cruxible.claim_type.field_restates_ledger": (
        "the ledger already records who wrote and approved each value, when, why and what "
        "was proposed: drop the field and read those from the Claim"
    ),
    "cruxible.claim_type.string_holds_prose": (
        "a long free string holds prose: keep strings to identifiers and one short label, "
        "and put prose in a Document section the Claim cites"
    ),
    "cruxible.claim_type.enum_members_name_things": (
        "members that look like versions, dates or identifiers name things with their own "
        "facts: make the thing a kind and the field subject<K>"
    ),
    "cruxible.claim_type.evidence_policy_admits_no_accepted_contract": (
        "no evidence rule admits a contract this instance holds, so every value written "
        "lands uncovered: add the own-words rule (the replacement names it) or a source rule"
    ),
    "cruxible.claim_type.subject_kind_undeclared": (
        "the inferred Subject kind has no live SubjectKind: declare it in this change set "
        "or state allowed_subject_kinds"
    ),
    "cruxible.claim_type.inverse_on_enum_or_boolean": (
        "an inverse on a one-valued enum or boolean field: a member states the negative"
    ),
    "cruxible.claim_type.stale_eligible_never_current": (
        "eligible_verdicts lists stale while require_current is true: stale contenders "
        "never resolve"
    ),
}


class ClaimInverseInput(_StrictClaimTypeInputModel):
    """How the type states that a unit holds nothing.

    ``key`` names the unit: ``{kind: slot}`` for a one-valued type,
    ``{kind: object}`` or ``{kind: object_key, predicate}`` (a key ClaimType of
    every object SubjectKind) for a many-valued one. ``evidence_rules`` are ids
    of the type's own evidence rules, in any order; only a Capture one of them
    admits establishes a none. ``stale_after`` takes ``P7D`` (absent: the type's
    evidence freshness applies). ``tag`` may be left out; it is accepted so a
    stored ClaimType's own inverse is also its input form.

    On edits over an existing inverse, omitted fields keep their predecessor
    values (recursive merge-patch); ``stale_after: null`` or ``description: null``
    clears only that nested field, while ``key`` and ``evidence_rules`` cannot be
    cleared to ``null``.
    """

    tag: Literal["cruxible-claim-inverse-v1"] = "cruxible-claim-inverse-v1"
    key: ClaimInverseKey = Field(default=cast(Any, None))
    evidence_rules: tuple[str, ...] = Field(default=(), min_length=1)
    stale_after: ClaimDurationInput | None = None
    description: str | None = None

    @classmethod
    def __get_pydantic_json_schema__(
        cls, schema: CoreSchema, handler: GetJsonSchemaHandler
    ) -> JsonSchemaValue:
        # Keep the merge-patch serializer from erasing the model schema and strip
        # sentinel defaults on optional-on-edit fields (`key`, `evidence_rules`) so
        # the published schema rejects `null` and `[]` while keeping both optional.
        def declared(node: CoreSchema) -> CoreSchema:
            result = dict(node)
            if result.get("type") == "model":
                result.pop("serialization", None)
            elif isinstance(result.get("schema"), dict):
                result["schema"] = declared(result["schema"])
            return cast(CoreSchema, result)

        json_schema = handler(declared(schema))
        resolved = handler.resolve_ref_schema(json_schema)
        props = resolved.get("properties")
        if isinstance(props, dict):
            for field_name in ("key", "evidence_rules"):
                prop = props.get(field_name)
                if isinstance(prop, dict):
                    prop.pop("default", None)
        return json_schema

    @model_validator(mode="before")
    @classmethod
    def _coerce_inverse(cls, value: object) -> object:
        if isinstance(value, ClaimInverse):
            fields_set = value.model_fields_set
            dumped = value.model_dump(mode="json")
            return {k: dumped[k] for k in fields_set if k in dumped}
        return value

    @field_validator("key", mode="before")
    @classmethod
    def _key_not_null(cls, value: Any) -> object:
        if value is None:
            raise ValueError("inverse.key cannot be null: name a value or leave it out")
        return value

    @field_validator("evidence_rules", mode="before")
    @classmethod
    def _evidence_rules_not_null(cls, value: Any) -> object:
        if value is None:
            raise ValueError("inverse.evidence_rules cannot be null: name a value or leave it out")
        if isinstance(value, (list, tuple)) and not value:
            raise ValueError("inverse.evidence_rules must name at least one evidence rule")
        return value

    @model_validator(mode="after")
    def _validate_stated(self) -> ClaimInverseInput:
        if "key" in self.model_fields_set and cast(object, self.key) is None:
            raise ValueError("inverse.key cannot be null: name a value or leave it out")
        if "evidence_rules" in self.model_fields_set and not self.evidence_rules:
            raise ValueError("inverse.evidence_rules must name at least one evidence rule")
        return self

    @model_serializer(mode="wrap")
    def _merge_patch_wire(self, handler: Any) -> dict[str, object]:
        if "key" in self.model_fields_set:
            payload = cast(dict[str, object], handler(self))
            return {k: v for k, v in payload.items() if k in self.model_fields_set}
        out: dict[str, object] = {}
        for field_name in self.model_fields_set:
            val = getattr(self, field_name)
            if isinstance(val, BaseModel):
                out[field_name] = val.model_dump(mode="json")
            elif isinstance(val, tuple):
                out[field_name] = list(val)
            else:
                out[field_name] = val
        return out

    def lowered(self) -> ClaimInverse:
        if (
            "key" not in self.model_fields_set
            or cast(object, self.key) is None
            or not self.evidence_rules
        ):
            raise ValueError("inverse requires both key and non-empty evidence_rules")
        return ClaimInverse(
            key=self.key,
            evidence_rules=tuple(
                sorted(set(self.evidence_rules), key=lambda item: item.encode("utf-8"))
            ),
            stale_after=self.stale_after,
            description=(
                None if self.description is None else canonical_description_text(self.description)
            ),
        )


class ClaimTypeInputRecord(_StrictClaimTypeInputModel):
    """One ClaimType, as authored: state what differs from the defaults.

    A new ClaimType states ``predicate`` and ``cardinality``. The predicate's
    prefix before its last dot supplies ``allowed_subject_kinds``; state it for
    a multi-kind field. ``value`` declares a native Contract field type;
    omitted, it is ``string`` (bounded by physical byte limit). Subject-valued fields state
    ``subject<K>`` or ``subject<K1 | K2>``. Prose belongs in Documents.
    Every other field takes its default, written out in full in the stored ClaimType
    (``cruxible claim-type propose --template --expanded`` prints them):

    - ``permitted_roles``: ``[default_role]`` when one is stated, else
      ``[normative]``.
    - ``evidence_admission_policy``: with ``evidence_requirement`` ``self`` (the
      default) or ``none``, one own-words rule (``self``, contract
      ``cruxible.coordinator-self-source-v1``) for every permitted role but
      ``derivation``, which also admits workspace file and section citations;
      plus, for ``evidence: [<contract>, ...]``, one rule admitting those shaped
      contracts (derivationally for ``derivation``); with ``captured``, the
      ``evidence`` rules only.
    - ``admission_policy``: no corroboration or freeze requirements.
    - ``resolution_policy``: supported, current Claims; ``only_contender``
      (one) or ``all`` (many); a conflict leaves the field unresolved.
    - ``evidence_requirement``: ``captured`` for exactly ``[observation]``
      (which requires a source or explicit evidence policy), otherwise ``self``.
      ``revision_evidence``: ``replace``.
    - ``canonical_form``: ``[nfc, trim]`` for string literals, enum included;
      state ``[]`` for no transforms. Other object types have no default form.

    An edit (a predicate this instance already holds) follows JSON merge-patch
    (RFC 7396) against the accepted predecessor for every field but
    ``predicate``: a field left out keeps the predecessor's value, so an
    unrelated edit never drops what the type means or how it is backed. An
    explicit ``null`` clears a field that may be empty (``evidence_freshness``,
    ``attestation_consequence_policy``,
    ``unsure_hold_for``, ``description``, ``member_descriptions`` (``[]`` too),
    ``default_role``, ``canonical_form``, ``inverse``); the others always have a value, so
    they are named or left out, never ``null``. Durations (``evidence_freshness.stale_after``,
    ``unsure_hold_for``) take ISO-8601 (``P30D``) or ``{microseconds: N}``.
    A rule names a contract by its public or stored name.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    @classmethod
    def __get_pydantic_json_schema__(
        cls, schema: CoreSchema, handler: GetJsonSchemaHandler
    ) -> JsonSchemaValue:
        # The merge-patch serializer only omits unstated fields; it does not turn
        # the input into an arbitrary dictionary. Keep the declared grammar.
        def declared(node: CoreSchema) -> CoreSchema:
            result = dict(node)
            if result.get("type") == "model":
                result.pop("serialization", None)
            elif isinstance(result.get("schema"), dict):
                result["schema"] = declared(result["schema"])
            return cast(CoreSchema, result)

        return handler(declared(schema))

    value: FieldType | None = None
    precedence: ClaimPrecedence = ClaimPrecedence()
    requires_complete_input: tuple[StrictStr | StrictBool, ...] = ()
    incomplete_fallback: StrictStr | StrictBool | None = None

    @model_validator(mode="before")
    @classmethod
    def _retired(cls, value: object) -> object:
        if isinstance(value, dict) and value.get("object_kind") == "exact_content":
            raise ValueError(
                "cruxible.claim.exact_content_retired: prose lives in Documents; "
                "cite a Document section"
            )
        if isinstance(value, dict) and any(
            name in value
            for name in ("object_kind", "literal_schema", "allowed_object_subject_kinds")
        ):
            raise ValueError(
                "cruxible.claim_type.retired_schema: declare value with the Contract type grammar"
            )
        if isinstance(value, dict) and "evidence_freshness" in value:
            raw_fresh = value["evidence_freshness"]
            if isinstance(raw_fresh, Mapping):
                allowed_fresh = {"tag", "stale_after"}
                unknown_fresh = sorted(str(k) for k in raw_fresh if k not in allowed_fresh)
                if unknown_fresh:
                    raise ValueError(
                        "evidence_freshness has unknown field(s): " + ", ".join(unknown_fresh)
                    )
                if (
                    "tag" in raw_fresh
                    and raw_fresh["tag"] != "playbill-claim-evidence-freshness-v1"
                ):
                    raise ValueError(
                        "evidence_freshness.tag must be 'playbill-claim-evidence-freshness-v1'"
                    )
                non_tag = {k for k in raw_fresh if k != "tag"}
                if not non_tag:
                    cleaned = dict(value)
                    cleaned.pop("evidence_freshness", None)
                    return cleaned
                if "stale_after" in raw_fresh and raw_fresh["stale_after"] is None:
                    cleaned = dict(value)
                    cleaned["evidence_freshness"] = None
                    return cleaned
        return value

    @field_validator("value", mode="before")
    @classmethod
    def _value_type(cls, value: Any) -> object:
        return None if value is None else coerce_field_type(value)

    @field_validator("precedence", mode="before")
    @classmethod
    def _precedence_input(cls, value: Any) -> object:
        if value is None:
            raise ValueError("precedence cannot be null: name a value or leave it out")
        if isinstance(value, Mapping):
            for key in ("roles", "revisable_by_procedures"):
                if key in value and value[key] is None:
                    raise ValueError(
                        f"precedence.{key} cannot be null: name a value or leave it out"
                    )
        if isinstance(value, ClaimPrecedenceInput):
            return value.model_dump(mode="json")
        return value

    @field_validator("requires_complete_input", mode="before")
    @classmethod
    def _requires_complete_input_clear(cls, value: Any) -> object:
        return () if value is None else value

    predicate: str
    allowed_subject_kinds: tuple[str, ...] | None = None
    cardinality: Literal["one", "many"] | None = None
    permitted_roles: tuple[_ActiveClaimRoleInput, ...] | None = None
    referent_sensitivity: Literal["identity", "shell"] = "identity"
    evidence_admission_policy: dict[str, object] | None = None
    admission_policy: dict[str, object] | None = None
    resolution_policy: dict[str, object] | None = None
    pins: tuple[dict[str, object], ...] = ()
    evidence_freshness: ClaimEvidenceFreshnessInput | None = None
    attestation_consequence_policy: ClaimAttestationConsequencePolicy | None = None
    unsure_hold_for: ClaimDurationInput | None = None
    #: What the predicate means, NFC-normalized and trimmed.
    #: Omitted: kept from the predecessor. ``null``: cleared.
    description: str | None = None
    #: What each literal enum member means, in any order.
    #: Omitted: kept from the predecessor. ``null`` or ``[]``: cleared.
    member_descriptions: tuple[ClaimTypeMemberDescriptionInput, ...] | None = None
    #: The role a write takes when it names none.
    #: Omitted: kept from the predecessor. ``null``: cleared.
    default_role: _ActiveClaimRoleInput | None = None
    #: Omitted: kept from the predecessor; a new ClaimType takes ``self``.
    #: Never ``null``.
    evidence_requirement: EvidenceRequirement | None = None
    #: Omitted: kept from the predecessor; a new ClaimType takes ``replace``.
    #: Never ``null``.
    revision_evidence: RevisionEvidence | None = None
    #: The ordered transforms every literal value is stored and compared in
    #: (``contracts.canonical_forms``). Omitted: kept from the predecessor (none
    #: for a new ClaimType). ``null`` or ``[]``: no transform.
    canonical_form: tuple[CanonicalTransform, ...] | None = None
    #: How the type states absence. Omitted: kept from the predecessor (none
    #: for a new ClaimType). ``null``: cleared.
    inverse: ClaimInverseInput | None = None
    #: The shaped CaptureContracts whose Captures back this field, by name: the
    #: short form of ``evidence_admission_policy``. Each is admitted for the
    #: field's permitted roles (derivationally for ``derivation``). Own words,
    #: and workspace file and section citations, need no entry: they are
    #: admitted on every field that is not ``evidence_requirement: captured``.
    evidence: tuple[str, ...] | None = None
    #: Retired authoring field: refused with a repair naming ``evidence``.
    anticipated_source_ids: tuple[str, ...] = ()

    @model_validator(mode="after")
    def _stated_semantics(self, info: ValidationInfo) -> "ClaimTypeInputRecord":
        for field in _NEVER_NULL_FIELDS:
            if field in self.model_fields_set and getattr(self, field) is None:
                raise ValueError(f"{field} cannot be null: name a value or leave it out")
        if self.evidence is not None and self.evidence_admission_policy is not None:
            raise ValueError(
                "state evidence (the shaped contracts) or evidence_admission_policy (the "
                "full rules), not both"
            )
        if self.evidence_admission_policy is not None:
            if (
                "rules" in self.evidence_admission_policy
                and self.evidence_admission_policy["rules"] is None
            ):
                raise ValueError(
                    "evidence_admission_policy.rules cannot be null: name a value or leave it out"
                )
        if self.resolution_policy is not None:
            unknown_res = sorted(set(self.resolution_policy) - _RESOLUTION_POLICY_KEYS)
            if unknown_res:
                raise ValueError(
                    f"resolution_policy has unknown field(s): {', '.join(unknown_res)}"
                )
            for key, raw_val in self.resolution_policy.items():
                if key in _RESOLUTION_POLICY_NEVER_NULL and raw_val is None:
                    raise ValueError(
                        f"resolution_policy.{key} cannot be null: name a value or leave it out"
                    )
        if self.admission_policy is not None:
            unknown_adm = sorted(set(self.admission_policy) - _ADMISSION_POLICY_KEYS)
            if unknown_adm:
                raise ValueError(f"admission_policy has unknown field(s): {', '.join(unknown_adm)}")
            if "tag" in self.admission_policy and self.admission_policy["tag"] is None:
                raise ValueError(
                    "admission_policy.tag cannot be null: name a value or leave it out"
                )
        inherited = frozenset(
            info.context.get("inherited_fields", ()) if isinstance(info.context, Mapping) else ()
        )
        inherited_prec = frozenset(
            info.context.get("inherited_precedence_fields", ())
            if isinstance(info.context, Mapping)
            else ()
        )
        if (
            "permitted_roles" not in inherited
            and self.permitted_roles is not None
            and "environment_binding" in self.permitted_roles
        ):
            _refuse_retired_claim_role("permitted_roles")
        if "default_role" not in inherited and self.default_role == "environment_binding":
            _refuse_retired_claim_role("default_role")
        if "precedence" not in inherited and "precedence" in self.model_fields_set:
            prec_set = self.precedence.model_fields_set
            if (
                "roles" in prec_set
                and "roles" not in inherited_prec
                and "environment_binding" in self.precedence.roles
            ) or (
                "revisable_by_procedures" in prec_set
                and "revisable_by_procedures" not in inherited_prec
                and "environment_binding" in self.precedence.revisable_by_procedures
            ):
                _refuse_retired_claim_role("precedence")
        if (
            "evidence_admission_policy" not in inherited
            and self.evidence_admission_policy is not None
        ):
            raw_rules = self.evidence_admission_policy.get("rules")
            if isinstance(raw_rules, list | tuple):
                for rule in raw_rules:
                    if isinstance(rule, Mapping):
                        claim_roles = rule.get("claim_roles")
                        if (
                            isinstance(claim_roles, list | tuple)
                            and "environment_binding" in claim_roles
                        ):
                            _refuse_retired_claim_role("evidence_admission_policy")
        return self

    @model_serializer(mode="wrap")
    def _merge_patch_wire(self, handler: Any) -> dict[str, object]:
        # Absent and null mean different things, so the wire keeps exactly the
        # fields the author stated, null included.
        payload = cast(dict[str, object], handler(self))
        for field in tuple(payload):
            if field != "predicate" and field not in self.model_fields_set:
                payload.pop(field, None)
        if "precedence" in self.model_fields_set:
            prec_payload = payload.get("precedence")
            if isinstance(prec_payload, dict):
                prec_fields = self.precedence.model_fields_set
                payload["precedence"] = {k: v for k, v in prec_payload.items() if k in prec_fields}
        return payload

    def states(self, field: str) -> bool:
        """Whether the author stated this field (a ``null`` counts)."""

        return field in self.model_fields_set

    @field_validator("evidence")
    @classmethod
    def _evidence(cls, value: tuple[str, ...] | None) -> tuple[str, ...] | None:
        if value is None:
            return None
        if not value:
            raise ValueError("evidence lists at least one shaped CaptureContract; leave it out")
        if len(set(value)) != len(value):
            raise ValueError("evidence names each contract once")
        return value


class ClaimTypeInputIncomplete(FormatError):
    """A new ClaimType leaves out a field no default can fill."""

    error_code = "cruxible.claim_type.input_incomplete"


class ClaimTypePerFileEvidenceRule(FormatError):
    """A ClaimType's evidence rule newly names one workspace file's own contract."""

    error_code = "cruxible.claim_type.per_file_evidence_rule"


def refuse_added_per_file_rules(
    predicate: str,
    policy: ClaimEvidenceAdmissionPolicy,
    predecessor: ClaimEvidenceAdmissionPolicy | None,
) -> None:
    """Refuse a rule that newly names a per-file foreign-source contract.

    A rule the accepted ClaimType already holds is left as it is, so the field
    stays editable; only a newly named per-file contract refuses.
    """

    added = added_per_file_contracts(policy, predecessor)
    if not added:
        return
    index, name = added[0]
    rule_id = policy.rules[index].rule_id
    raise ClaimTypePerFileEvidenceRule(
        f"{ClaimTypePerFileEvidenceRule.error_code}: ClaimType:{predicate} evidence rule "
        f"{rule_id!r} names CaptureContract:{public_name(name)}; {PER_FILE_EVIDENCE_RULE_REPAIR}"
    )


#: The repair a retired source list names: shaped contracts go in ``evidence``.
SOURCES_RETIRED_REPAIR = (
    "a workspace file or section citation needs no rule (it is admitted wherever own "
    "words are); for a particular kind of source, list its shaped CaptureContract in "
    "evidence: [<contract name>, ...]"
)


class ClaimTypeSourcesRetired(FormatError):
    """``anticipated_source_ids`` (the SDK's ``sources=``) is no longer authored."""

    error_code = "cruxible.claim_type.sources_retired"

    def __init__(self, spelling: str = "anticipated_source_ids") -> None:
        from cruxible_client.contracts.repairs import HandEditInstruction, HandEditRepair

        #: Carried to every surface: the HTTP envelope renders it as the repair.
        self.repair = HandEditRepair(
            hand_edit=HandEditInstruction(
                target=spelling, required_change=f"Drop {spelling}: {SOURCES_RETIRED_REPAIR}"
            )
        )
        super().__init__(f"{self.error_code}: {spelling} is retired: {SOURCES_RETIRED_REPAIR}")


def refuse_retired_sources(value: "ClaimTypeInputRecord") -> None:
    if value.anticipated_source_ids:
        raise ClaimTypeSourcesRetired()


class ClaimTypeFamilyRuleNotAuthored(FormatError):
    """An authored rule newly names a capture-contract family."""

    error_code = "cruxible.claim_type.family_rule_not_authored"


WORKSPACE_FILE_FAMILY = "workspace_file"


def admits_workspace_file(
    policy: ClaimEvidenceAdmissionPolicy, *, claim_role: str | None = None
) -> bool:
    """Whether file quotes can be admitted, including legacy per-source rules.

    When ``claim_role`` is supplied, only rules permitting that Claim role count.
    """
    return any(
        (claim_role is None or claim_role in rule.claim_roles)
        and (
            WORKSPACE_FILE_FAMILY in rule.capture_contract_families
            or any(
                item.target.name.startswith(
                    (FOREIGN_SOURCE_CONTRACT_PREFIX, SNAPSHOT_SOURCE_CONTRACT_PREFIX)
                )
                for item in rule.capture_contracts
            )
        )
        for rule in policy.rules
    )


def own_words_admits_workspace_file(
    policy: ClaimEvidenceAdmissionPolicy,
    *,
    evidence_requirement: EvidenceRequirement,
) -> ClaimEvidenceAdmissionPolicy:
    """Ensure every direct own-words rule also admits ``workspace_file`` citations.

    Workspace file and section citations need no separate rule: wherever a
    non-captured ClaimType admits own words (``cruxible.coordinator-self-source-v1``)
    directly, lowering admits ``workspace_file`` on that same rule.
    """
    if evidence_requirement == "captured":
        return policy
    changed = False
    updated_rules = []
    for rule in policy.rules:
        admits_own_words = rule.admission == "direct" and any(
            item.target.name == COORDINATOR_SELF_SOURCE_CONTRACT_ID
            for item in rule.capture_contracts
        )
        if admits_own_words and WORKSPACE_FILE_FAMILY not in rule.capture_contract_families:
            families = tuple(
                sorted(
                    {*rule.capture_contract_families, WORKSPACE_FILE_FAMILY},
                    key=lambda item: item.encode("utf-8"),
                )
            )
            updated_rules.append(rule.model_copy(update={"capture_contract_families": families}))
            changed = True
        else:
            updated_rules.append(rule)
    if not changed:
        return policy
    return policy.model_copy(update={"rules": tuple(updated_rules)})


def refuse_added_family_rules(
    predicate: str,
    policy: ClaimEvidenceAdmissionPolicy,
    predecessor: ClaimEvidenceAdmissionPolicy | None,
) -> None:
    """Workspace citations need no rule: refuse a family a rule newly names on its own.

    A family beside the own-words contract is what lowering writes itself, and
    a rule the accepted ClaimType already holds stays as it is.
    """

    held = {
        rule.rule_id
        for rule in (() if predecessor is None else predecessor.rules)
        if WORKSPACE_FILE_FAMILY in rule.capture_contract_families
    }
    for rule in policy.rules:
        own_words = any(
            item.target.name == COORDINATOR_SELF_SOURCE_CONTRACT_ID
            for item in rule.capture_contracts
        )
        if (
            WORKSPACE_FILE_FAMILY in rule.capture_contract_families
            and not own_words
            and rule.rule_id not in held
        ):
            raise ClaimTypeFamilyRuleNotAuthored(
                f"{ClaimTypeFamilyRuleNotAuthored.error_code}: ClaimType:{predicate} evidence "
                f"rule {rule.rule_id!r} names capture_contract_families; a workspace file or "
                "section citation needs no rule: it is admitted wherever own words are. For "
                "a particular kind of source, list its shaped CaptureContract in "
                "evidence: [<contract name>, ...]"
            )


class ClaimTypeEvidenceRulesRequired(FormatError):
    """A captured-only ClaimType names no source its evidence could come from."""

    error_code = "cruxible.claim_type.evidence_rules_required"


#: Both repairs for a captured-only field with no source: the contract one and
#: the cheap one (a hand-cited value is normative and needs no contract).
_EVIDENCE_RULES_REPAIR = (
    "Repair: list its shaped CaptureContracts in evidence: [<contract name>, ...] "
    '(or in Python Subject models, Field(role="observation", contracts=("<contract>",)) '
    'or Field(role="observation", evidence="self")); '
    "or, for a value cited by hand from a workspace file, permitted_roles: [normative] "
    "(a file citation needs no contract)"
)


def _admitted_roles(roles: tuple[str, ...]) -> list[str]:
    return sorted({role for role in roles if role != "derivation"}, key=lambda r: r.encode())


def default_evidence_policy(
    roles: tuple[str, ...], requirement: str, evidence: tuple[str, ...] = ()
) -> dict[str, object]:
    """The rules a field takes from its roles, requirement and ``evidence`` list.

    Names are in public spelling. Unless the field requires captured evidence,
    one ``self`` rule admits own words and workspace file and section citations;
    ``evidence`` adds one ``evidence`` rule for the permitted roles, and one
    derivational ``derivation`` rule when ``derivation`` is permitted.
    """

    claim_roles = _admitted_roles(roles)
    shaped = sorted(set(evidence), key=lambda item: item.encode("utf-8"))
    rules: list[dict[str, object]] = []
    if requirement != "captured" and claim_roles:
        rules.append(
            {
                "rule_id": "self",
                "claim_roles": claim_roles,
                "capture_contracts": [public_name(COORDINATOR_SELF_SOURCE_CONTRACT_ID)],
                # A procedure contract named in evidence must match exactly one direct rule.
                "capture_contract_families": (
                    [WORKSPACE_FILE_FAMILY]
                    if shaped
                    else ["procedure_output", WORKSPACE_FILE_FAMILY]
                ),
                "admission": "direct",
                "subject_binding": "exact_claim_subject",
            }
        )
    if shaped and claim_roles:
        rules.append(
            {
                "rule_id": "evidence",
                "claim_roles": claim_roles,
                "capture_contracts": shaped,
                "capture_contract_families": ["procedure_output"],
                "admission": "direct",
                "subject_binding": "exact_claim_subject",
            }
        )
    if shaped and "derivation" in roles:
        rules.append(
            {
                "rule_id": "derivation",
                "claim_roles": ["derivation"],
                "capture_contracts": shaped,
                "capture_contract_families": ["procedure_output"],
                "admission": "derivational",
                "subject_binding": "exact_claim_subject",
            }
        )
    if requirement == "captured" and not rules:
        raise ClaimTypeEvidenceRulesRequired(
            f"{ClaimTypeEvidenceRulesRequired.error_code}: evidence_requirement captured "
            "admits only a shaped payload under a declared contract, and this ClaimType "
            f"names none. {_EVIDENCE_RULES_REPAIR}"
        )
    rules.sort(key=lambda rule: str(rule["rule_id"]).encode("utf-8"))
    return {"rules": rules}


def _inherited_policy(policy: dict[str, object]) -> dict[str, object]:
    """A predecessor's rules as input: an exact-digest rule's empty reducer list
    has no identity-rule spelling, so it is dropped; lowering then maps each
    digest to its contract's identity, as for authored digest rules."""

    rules = policy.get("rules")
    if not isinstance(rules, list):
        return policy
    return {
        **policy,
        "rules": [
            {
                key: value
                for key, value in rule.items()
                if not (key == "allowed_reducer_digests" and not value)
            }
            if isinstance(rule, dict)
            else rule
            for rule in rules
        ],
    }


def default_resolution_policy(cardinality: Literal["one", "many"]) -> dict[str, object]:
    """The resolution policy a new ClaimType of this cardinality takes when it states none."""

    return {
        "cardinality": cardinality,
        "eligible_verdicts": ["supported"],
        "required_basis_kinds": [],
        "require_current": True,
        "selector": "all" if cardinality == "many" else "only_contender",
        "conflict_result": "unresolved",
    }


_OWN_WORDS_CONTRACTS = frozenset(
    {COORDINATOR_SELF_SOURCE_CONTRACT_ID, DIRECT_SELF_ASSERTED_CONTRACT_ID}
)


def _rule_contract_names(rule: Mapping[str, object]) -> list[str]:
    names: list[str] = []
    raw_contracts = rule.get("capture_contracts")
    if not isinstance(raw_contracts, list | tuple):
        return names
    for item in raw_contracts:
        raw_name: str | None = None
        if isinstance(item, str):
            raw_name = item
        elif isinstance(item, Mapping):
            target = item.get("target")
            if isinstance(target, Mapping) and isinstance(target.get("name"), str):
                raw_name = str(target["name"])
            elif isinstance(item.get("contract"), str):
                raw_name = str(item["contract"])
        if raw_name is not None:
            bare = raw_name.removeprefix("CaptureContract:")
            names.append(stored_contract_name(bare))
    return names


def _check_captured_resolution_basis_conflict(
    predicate: str,
    resolution_policy: Mapping[str, object] | None,
) -> None:
    """Reject resolution_policy.required_basis_kinds containing 'origin_only' under captured."""

    if isinstance(resolution_policy, Mapping):
        basis_kinds = resolution_policy.get("required_basis_kinds")
        if isinstance(basis_kinds, list | tuple) and "origin_only" in basis_kinds:
            raise ClaimTypeEvidenceRulesRequired(
                f"{ClaimTypeEvidenceRulesRequired.error_code}: ClaimType:{predicate} cannot use "
                "evidence_requirement 'captured' while resolution_policy.required_basis_kinds "
                "contains 'origin_only'. Clear or replace required_basis_kinds when using "
                "captured evidence."
            )


def _check_inherited_captured_conflict(
    predicate: str,
    inherited_policy: Mapping[str, object],
    resolution_policy: Mapping[str, object] | None,
) -> None:
    """Reject inherited self/own-words rules or origin-only requirements on a captured edit."""

    raw_rules = inherited_policy.get("rules")
    rules = (
        [r for r in raw_rules if isinstance(r, Mapping)]
        if isinstance(raw_rules, list | tuple)
        else []
    )
    conflicting_rule_ids: list[str] = []
    has_captured_source = False
    for rule in rules:
        rule_id = str(rule.get("rule_id", "<unnamed>"))
        contracts = _rule_contract_names(rule)
        is_self_rule = (
            rule_id == "self"
            or rule.get("admission") == "origin_only"
            or any(name in _OWN_WORDS_CONTRACTS for name in contracts)
        )
        if is_self_rule:
            conflicting_rule_ids.append(rule_id)
            continue
        families = rule.get("capture_contract_families")
        if any(name not in _OWN_WORDS_CONTRACTS for name in contracts) or (
            isinstance(families, list | tuple) and bool(families)
        ):
            has_captured_source = True
    if conflicting_rule_ids:
        joined = ", ".join(repr(rid) for rid in sorted(set(conflicting_rule_ids)))
        raise ClaimTypeEvidenceRulesRequired(
            f"{ClaimTypeEvidenceRulesRequired.error_code}: ClaimType:{predicate} cannot switch to "
            f"evidence_requirement 'captured' while inheriting self/own-words evidence rule(s) "
            f"({joined}); captured-only fields cannot inherit own-words admission rules. "
            f"{_EVIDENCE_RULES_REPAIR}"
        )
    if not has_captured_source:
        raise ClaimTypeEvidenceRulesRequired(
            f"{ClaimTypeEvidenceRulesRequired.error_code}: evidence_requirement captured "
            "admits only a shaped payload under a declared contract, and this ClaimType "
            f"names none. {_EVIDENCE_RULES_REPAIR}"
        )
    _check_captured_resolution_basis_conflict(predicate, resolution_policy)


def _mark_subtree_explicit(
    value: Mapping[str, object],
    prefix: str,
    attr: dict[str, ValueOrigin],
) -> None:
    """Mark every non-tag descendant key in a replaced nested mapping as explicit."""

    for sub_key, sub_val in value.items():
        if sub_key == "tag":
            continue
        full = f"{prefix}.{sub_key}"
        attr[full] = "explicit"
        if isinstance(sub_val, Mapping):
            _mark_subtree_explicit(cast(Mapping[str, object], sub_val), full, attr)


def _merge_nested_dict(
    base: Mapping[str, object],
    patch: Mapping[str, object],
    *,
    clearable_lists: frozenset[str] = frozenset(),
    never_null: frozenset[str] = frozenset(),
    path: str,
    omitted_origin: ValueOrigin,
    flat_aliases: Mapping[str, str] = (),  # type: ignore[assignment]
) -> tuple[dict[str, object], dict[str, ValueOrigin], bool]:
    """Recursively merge-patch a nested policy mapping and record per-key attribution."""

    merged = dict(base)
    attr: dict[str, ValueOrigin] = {}
    alias_map = dict(flat_aliases) if flat_aliases else {}
    explicit_any = False
    for key, patch_val in patch.items():
        if patch_val is None:
            if key in clearable_lists:
                merged[key] = []
                if key != "tag":
                    explicit_any = True
                    attr[f"{path}.{key}"] = "explicit"
                    if key in alias_map:
                        attr[alias_map[key]] = "explicit"
            elif key in never_null:
                raise ValueError(f"{path}.{key} cannot be null: name a value or leave it out")
            else:
                merged[key] = None
                if key != "tag":
                    explicit_any = True
                    attr[f"{path}.{key}"] = "explicit"
                    if key in alias_map:
                        attr[alias_map[key]] = "explicit"
        elif isinstance(patch_val, Mapping) and isinstance(merged.get(key), Mapping):
            base_sub = cast(Mapping[str, object], merged[key])
            disc_changed = any(
                disc in patch_val and disc in base_sub and patch_val[disc] != base_sub[disc]
                for disc in ("kind", "tag")
            )
            if disc_changed:
                merged[key] = dict(patch_val)
                if key != "tag":
                    explicit_any = True
                    attr[f"{path}.{key}"] = "explicit"
                    if key in alias_map:
                        attr[alias_map[key]] = "explicit"
                    _mark_subtree_explicit(patch_val, f"{path}.{key}", attr)
            else:
                sub_merged, sub_attr, sub_explicit = _merge_nested_dict(
                    base_sub,
                    patch_val,
                    path=f"{path}.{key}",
                    omitted_origin=omitted_origin,
                )
                merged[key] = sub_merged
                attr.update(sub_attr)
                if sub_explicit:
                    explicit_any = True
                    if key != "tag":
                        attr[f"{path}.{key}"] = "explicit"
                        if key in alias_map:
                            attr[alias_map[key]] = "explicit"
        else:
            merged[key] = patch_val
            if key != "tag":
                explicit_any = True
                attr[f"{path}.{key}"] = "explicit"
                if key in alias_map:
                    attr[alias_map[key]] = "explicit"
    for key in merged:
        if key == "tag":
            continue
        full_key = f"{path}.{key}"
        if full_key not in attr:
            attr[full_key] = omitted_origin
            if key in alias_map:
                attr[alias_map[key]] = omitted_origin
    return merged, attr, explicit_any


_RESOLUTION_FLAT_ALIASES: dict[str, str] = {
    "conflict_result": "conflict_result",
    "eligible_verdicts": "eligible_verdicts",
    "required_basis_kinds": "required_basis_kinds",
    "require_current": "require_current",
    "selector": "selector",
}
_ADMISSION_FLAT_ALIASES: dict[str, str] = {
    "corroboration_requirements": "corroboration_requirements",
    "freeze_requirements": "freeze_requirements",
}


def claim_type_input_defaults_with_attribution(
    value: ClaimTypeInputRecord, predecessor: ClaimType | None
) -> tuple[ClaimTypeInputRecord, dict[str, ValueOrigin]]:
    """Expand ``value`` via shared recursive merge-patch / defaults and return per-value origins.

    Over a predecessor, every omitted top-level or nested policy sibling keeps the
    predecessor's value (``"inherited"``), explicit values and explicit clears are
    marked ``"explicit"``, and switching to ``evidence_requirement="captured"``
    refuses inherited ``self``/own-words evidence rules deterministically.
    Over none, canonical defaults fill omitted fields (``"defaulted"``) and the
    predicate prefix supplies ``allowed_subject_kinds`` (``"inferred"``).
    """

    refuse_retired_sources(value)
    data = value.model_dump(mode="json")
    stated = value.model_fields_set
    attribution: dict[str, ValueOrigin] = {"predicate": "explicit"}

    if predecessor is not None:
        prior = predecessor.model_dump(mode="json")
        inherited_fields: set[str] = set()
        inherited_precedence_fields: set[str] = set()

        nested_handled = frozenset({"precedence", "resolution_policy", "admission_policy"})
        for field in _STRUCTURAL_INPUT_FIELDS:
            if field in nested_handled:
                continue
            if field not in stated and field in prior:
                data[field] = prior[field]
                inherited_fields.add(field)
                attribution[field] = "inherited"
            elif field not in stated:
                attribution[field] = "inherited"
            else:
                if field == "requires_complete_input" and data.get(field) is None:
                    data[field] = []
                attribution[field] = "explicit"
                if field in prior and data.get(field) == prior[field]:
                    inherited_fields.add(field)

        # Recursive merge-patch: precedence
        prior_prec = cast(Mapping[str, object], prior["precedence"])
        if "precedence" not in stated:
            data["precedence"] = dict(prior_prec)
            inherited_fields.add("precedence")
            inherited_precedence_fields.update({"roles", "revisable_by_procedures"})
            attribution["precedence"] = "inherited"
            attribution["precedence.roles"] = "inherited"
            attribution["precedence.revisable_by_procedures"] = "inherited"
        else:
            patch_prec = cast(Mapping[str, object], data.get("precedence") or {})
            merged_prec, prec_attr, prec_explicit = _merge_nested_dict(
                prior_prec,
                patch_prec,
                never_null=frozenset({"roles", "revisable_by_procedures"}),
                path="precedence",
                omitted_origin="inherited",
            )
            data["precedence"] = merged_prec
            attribution.update(prec_attr)
            attribution["precedence"] = "explicit" if prec_explicit else "inherited"
            for sub in ("roles", "revisable_by_procedures"):
                if sub not in patch_prec or merged_prec.get(sub) == prior_prec.get(sub):
                    inherited_precedence_fields.add(sub)
            if merged_prec == dict(prior_prec):
                inherited_fields.add("precedence")

        # Recursive merge-patch: resolution_policy
        prior_res = cast(Mapping[str, object], prior["resolution_policy"])
        patch_res_keys: set[str] = set()
        if "resolution_policy" not in stated:
            data["resolution_policy"] = dict(prior_res)
            inherited_fields.add("resolution_policy")
            attribution["resolution_policy"] = "inherited"
            for sub in (
                "cardinality",
                "eligible_verdicts",
                "required_basis_kinds",
                "require_current",
                "selector",
                "conflict_result",
            ):
                attribution[f"resolution_policy.{sub}"] = "inherited"
                if sub in _RESOLUTION_FLAT_ALIASES:
                    attribution[_RESOLUTION_FLAT_ALIASES[sub]] = "inherited"
        else:
            patch_res = cast(Mapping[str, object], data["resolution_policy"])
            patch_res_keys = set(patch_res)
            merged_res, res_attr, res_explicit = _merge_nested_dict(
                prior_res,
                patch_res,
                clearable_lists=_RESOLUTION_POLICY_CLEARABLE_LISTS,
                never_null=_RESOLUTION_POLICY_NEVER_NULL,
                path="resolution_policy",
                omitted_origin="inherited",
                flat_aliases=_RESOLUTION_FLAT_ALIASES,
            )
            data["resolution_policy"] = merged_res
            attribution.update(res_attr)
            attribution["resolution_policy"] = "explicit" if res_explicit else "inherited"
            if merged_res == dict(prior_res):
                inherited_fields.add("resolution_policy")

        # Shared cardinality change reconciliation: update resolution_policy.cardinality
        # and mandatory selector while preserving all other resolution siblings identically
        # across SDK, YAML, and raw authoring.
        effective_cardinality = cast(Literal["one", "many"], data["cardinality"])
        if effective_cardinality != predecessor.cardinality:
            res_dict = dict(cast(Mapping[str, object], data["resolution_policy"]))
            if "cardinality" not in patch_res_keys:
                res_dict["cardinality"] = effective_cardinality
                attribution["resolution_policy.cardinality"] = "inferred"
            if "selector" not in patch_res_keys:
                expected_selector = "all" if effective_cardinality == "many" else "only_contender"
                if res_dict.get("selector") != expected_selector:
                    res_dict["selector"] = expected_selector
                    attribution["resolution_policy.selector"] = "inferred"
                    attribution["selector"] = "inferred"
            data["resolution_policy"] = res_dict
            if res_dict != dict(prior_res):
                inherited_fields.discard("resolution_policy")

        # Recursive merge-patch: admission_policy
        prior_adm = cast(Mapping[str, object], prior["admission_policy"])
        if "admission_policy" not in stated:
            data["admission_policy"] = dict(prior_adm)
            inherited_fields.add("admission_policy")
            attribution["admission_policy"] = "inherited"
            for sub in ("corroboration_requirements", "freeze_requirements"):
                attribution[f"admission_policy.{sub}"] = "inherited"
                attribution[_ADMISSION_FLAT_ALIASES[sub]] = "inherited"
        else:
            patch_adm = cast(Mapping[str, object], data["admission_policy"])
            merged_adm, adm_attr, adm_explicit = _merge_nested_dict(
                prior_adm,
                patch_adm,
                clearable_lists=_ADMISSION_POLICY_CLEARABLE_LISTS,
                never_null=frozenset({"tag"}),
                path="admission_policy",
                omitted_origin="inherited",
                flat_aliases=_ADMISSION_FLAT_ALIASES,
            )
            data["admission_policy"] = merged_adm
            attribution.update(adm_attr)
            attribution["admission_policy"] = "explicit" if adm_explicit else "inherited"
            if merged_adm == dict(prior_adm):
                inherited_fields.add("admission_policy")

        # Evidence admission policy + captured-edit conflict law
        effective_requirement = str(value.evidence_requirement or prior["evidence_requirement"])
        prior_ev_inherited = _inherited_policy(
            cast(dict[str, object], prior["evidence_admission_policy"])
        )
        rules_inherited = False
        if value.evidence is not None:
            data["evidence_admission_policy"] = default_evidence_policy(
                active_claim_roles(
                    cast(tuple[HistoricalClaimRole, ...], tuple(data["permitted_roles"]))
                ),
                effective_requirement,
                value.evidence,
            )
            data.pop("evidence", None)
            inherited_fields.discard("evidence_admission_policy")
            attribution["evidence_admission_policy"] = "explicit"
        elif "evidence_admission_policy" not in stated:
            data["evidence_admission_policy"] = prior_ev_inherited
            inherited_fields.add("evidence_admission_policy")
            attribution["evidence_admission_policy"] = "inherited"
            rules_inherited = True
        else:
            patch_ev = cast(Mapping[str, object], data["evidence_admission_policy"])
            if "rules" not in patch_ev:
                # Empty / tag-only evidence_admission_policy patch preserves predecessor rules.
                merged_ev = dict(prior_ev_inherited)
                for k, v in patch_ev.items():
                    if k != "tag":
                        merged_ev[k] = v
                data["evidence_admission_policy"] = merged_ev
                inherited_fields.add("evidence_admission_policy")
                attribution["evidence_admission_policy"] = "inherited"
                rules_inherited = True
            else:
                if patch_ev["rules"] is None:
                    raise ClaimTypeInputValidationError(
                        ValueError(
                            "evidence_admission_policy.rules cannot be null: name a value or "
                            "leave it out"
                        )
                    )
                attribution["evidence_admission_policy"] = "explicit"
                if data.get("evidence_admission_policy") == prior_ev_inherited:
                    inherited_fields.add("evidence_admission_policy")

        if effective_requirement == "captured":
            if rules_inherited and (
                "evidence_requirement" in stated or prior["evidence_requirement"] != "captured"
            ):
                _check_inherited_captured_conflict(
                    value.predicate,
                    cast(Mapping[str, object], data["evidence_admission_policy"]),
                    cast(Mapping[str, object] | None, data.get("resolution_policy")),
                )
            else:
                _check_captured_resolution_basis_conflict(
                    value.predicate,
                    cast(Mapping[str, object] | None, data.get("resolution_policy")),
                )

        # Merged description / role / freshness / evidence / canonical-form / inverse attribution
        for field in _MERGED_INPUT_FIELDS:
            if field == "inverse":
                continue
            attribution[field] = "explicit" if field in stated else "inherited"

        # Recursive merge-patch: inverse
        prior_inv_raw = prior.get("inverse")
        prior_inv = (
            cast(Mapping[str, object], prior_inv_raw)
            if isinstance(prior_inv_raw, Mapping)
            else None
        )
        if "inverse" not in stated:
            attribution["inverse"] = "inherited"
            if prior_inv is not None:
                for sub in ("key", "evidence_rules", "stale_after", "description"):
                    attribution[f"inverse.{sub}"] = "inherited"
        elif data.get("inverse") is None:
            attribution["inverse"] = "explicit"
        else:
            patch_inv = cast(Mapping[str, object], data["inverse"])
            non_tag_inv = {k: v for k, v in patch_inv.items() if k != "tag"}
            if not non_tag_inv:
                # Empty inverse patch preserves predecessor inverse verbatim.
                data.pop("inverse", None)
                attribution["inverse"] = "inherited"
                if prior_inv is not None:
                    for sub in ("key", "evidence_rules", "stale_after", "description"):
                        attribution[f"inverse.{sub}"] = "inherited"
            elif prior_inv is not None:
                try:
                    merged_inv, inv_attr, inv_explicit = _merge_nested_dict(
                        prior_inv,
                        patch_inv,
                        never_null=frozenset({"tag", "key", "evidence_rules"}),
                        path="inverse",
                        omitted_origin="inherited",
                    )
                except ValueError as exc:
                    raise ClaimTypeInputValidationError(exc) from exc
                data["inverse"] = merged_inv
                attribution.update(inv_attr)
                attribution["inverse"] = "explicit" if inv_explicit else "inherited"
            else:
                if "key" not in non_tag_inv or "evidence_rules" not in non_tag_inv:
                    raise ClaimTypeInputValidationError(
                        ValueError(
                            "inverse requires both key and non-empty evidence_rules when the "
                            "predecessor declares no inverse"
                        )
                    )
                attribution["inverse"] = "explicit"
                for sub in ("key", "evidence_rules", "stale_after", "description"):
                    attribution[f"inverse.{sub}"] = (
                        "explicit" if sub in non_tag_inv else "defaulted"
                    )

        freshness_origin = attribution["evidence_freshness"]
        attribution["evidence_freshness.stale_after"] = freshness_origin
        attribution["evidence_stale_after"] = freshness_origin

        try:
            validated = ClaimTypeInputRecord.model_validate(
                data,
                context={
                    "inherited_fields": frozenset(inherited_fields),
                    "inherited_precedence_fields": frozenset(inherited_precedence_fields),
                },
            )
        except ValidationError as exc:
            raise ClaimTypeInputValidationError(exc) from exc
        return validated, attribution

    missing = [field for field in _REQUIRED_NEW_FIELDS if field not in stated]
    if missing:
        raise ClaimTypeInputIncomplete(
            f"{ClaimTypeInputIncomplete.error_code}: a new ClaimType states "
            f"{', '.join(missing)}; every other field has a default "
            "(`cruxible vocabulary export` shows live fields)"
        )
    attribution["cardinality"] = "explicit"
    if "allowed_subject_kinds" not in stated:
        data["allowed_subject_kinds"] = [value.predicate.rpartition(".")[0]]
        attribution["allowed_subject_kinds"] = "inferred"
    else:
        attribution["allowed_subject_kinds"] = "explicit"
    if "value" not in stated:
        data["value"] = StringType().model_dump(mode="json")
        attribution["value"] = "defaulted"
    else:
        attribution["value"] = "explicit"
    if "canonical_form" not in stated:
        if coerce_field_type(data["value"]).kind in {"string", "enum", "enum_of"}:
            data["canonical_form"] = ["nfc", "trim"]
        attribution["canonical_form"] = "defaulted"
    else:
        attribution["canonical_form"] = "explicit"
    if "permitted_roles" not in stated:
        data["permitted_roles"] = [value.default_role or "normative"]
        attribution["permitted_roles"] = "defaulted"
    else:
        attribution["permitted_roles"] = "explicit"
    requirement = value.evidence_requirement or (
        "captured" if set(data["permitted_roles"]) == {"observation"} else "self"
    )
    if "evidence_requirement" not in stated:
        data["evidence_requirement"] = requirement
        attribution["evidence_requirement"] = "defaulted"
    else:
        attribution["evidence_requirement"] = "explicit"
    if "revision_evidence" not in stated:
        data["revision_evidence"] = "replace"
        attribution["revision_evidence"] = "defaulted"
    else:
        attribution["revision_evidence"] = "explicit"
    if "evidence_admission_policy" not in stated or (
        isinstance(data.get("evidence_admission_policy"), Mapping)
        and "rules" not in cast(Mapping[str, object], data["evidence_admission_policy"])
    ):
        data["evidence_admission_policy"] = default_evidence_policy(
            tuple(data["permitted_roles"]),
            requirement,
            value.evidence or (),
        )
        attribution["evidence_admission_policy"] = (
            "explicit" if value.evidence is not None else "defaulted"
        )
    else:
        attribution["evidence_admission_policy"] = "explicit"
    data.pop("evidence", None)

    # Recursive merge onto defaults for precedence, admission_policy, resolution_policy
    default_prec = ClaimPrecedence().model_dump(mode="json")
    if "precedence" not in stated:
        attribution["precedence"] = "defaulted"
        attribution["precedence.roles"] = "defaulted"
        attribution["precedence.revisable_by_procedures"] = "defaulted"
    else:
        patch_prec = cast(Mapping[str, object], data.get("precedence") or {})
        merged_prec, prec_attr, prec_explicit = _merge_nested_dict(
            default_prec,
            patch_prec,
            never_null=frozenset({"roles", "revisable_by_procedures"}),
            path="precedence",
            omitted_origin="defaulted",
        )
        data["precedence"] = merged_prec
        attribution.update(prec_attr)
        attribution["precedence"] = "explicit" if prec_explicit else "defaulted"

    default_adm: dict[str, object] = {"corroboration_requirements": [], "freeze_requirements": []}
    if "admission_policy" not in stated:
        data["admission_policy"] = default_adm
        attribution["admission_policy"] = "defaulted"
        attribution["admission_policy.corroboration_requirements"] = "defaulted"
        attribution["admission_policy.freeze_requirements"] = "defaulted"
        attribution["corroboration_requirements"] = "defaulted"
        attribution["freeze_requirements"] = "defaulted"
    else:
        patch_adm = cast(Mapping[str, object], data["admission_policy"])
        merged_adm, adm_attr, adm_explicit = _merge_nested_dict(
            default_adm,
            patch_adm,
            clearable_lists=_ADMISSION_POLICY_CLEARABLE_LISTS,
            never_null=frozenset({"tag"}),
            path="admission_policy",
            omitted_origin="defaulted",
            flat_aliases=_ADMISSION_FLAT_ALIASES,
        )
        data["admission_policy"] = merged_adm
        attribution.update(adm_attr)
        attribution["admission_policy"] = "explicit" if adm_explicit else "defaulted"

    default_res = default_resolution_policy(cast(Literal["one", "many"], value.cardinality))
    if "resolution_policy" not in stated:
        data["resolution_policy"] = default_res
        attribution["resolution_policy"] = "defaulted"
        for sub in (
            "cardinality",
            "eligible_verdicts",
            "required_basis_kinds",
            "require_current",
            "selector",
            "conflict_result",
        ):
            attribution[f"resolution_policy.{sub}"] = "defaulted"
            if sub in _RESOLUTION_FLAT_ALIASES:
                attribution[_RESOLUTION_FLAT_ALIASES[sub]] = "defaulted"
    else:
        patch_res = cast(Mapping[str, object], data["resolution_policy"])
        merged_res, res_attr, res_explicit = _merge_nested_dict(
            default_res,
            patch_res,
            clearable_lists=_RESOLUTION_POLICY_CLEARABLE_LISTS,
            never_null=_RESOLUTION_POLICY_NEVER_NULL,
            path="resolution_policy",
            omitted_origin="defaulted",
            flat_aliases=_RESOLUTION_FLAT_ALIASES,
        )
        data["resolution_policy"] = merged_res
        attribution.update(res_attr)
        attribution["resolution_policy"] = "explicit" if res_explicit else "defaulted"

    if requirement == "captured":
        _check_captured_resolution_basis_conflict(
            value.predicate,
            cast(Mapping[str, object] | None, data.get("resolution_policy")),
        )

    if "requires_complete_input" in stated and data.get("requires_complete_input") is None:
        data["requires_complete_input"] = []

    if "inverse" in stated and isinstance(data.get("inverse"), Mapping):
        inv_raw = cast(Mapping[str, object], data["inverse"])
        non_tag_inv = {k: v for k, v in inv_raw.items() if k != "tag"}
        if not non_tag_inv:
            data.pop("inverse", None)
        elif "key" not in non_tag_inv or "evidence_rules" not in non_tag_inv:
            raise ClaimTypeInputValidationError(
                ValueError("inverse requires both key and non-empty evidence_rules")
            )

    for field in (
        "referent_sensitivity",
        "evidence_freshness",
        "attestation_consequence_policy",
        "unsure_hold_for",
        "requires_complete_input",
        "incomplete_fallback",
        "pins",
        "description",
        "member_descriptions",
        "default_role",
        "inverse",
    ):
        attribution[field] = "explicit" if field in stated else "defaulted"
    if (
        "inverse" in stated
        and not isinstance(data.get("inverse"), Mapping)
        and data.get("inverse") is None
    ):
        if value.inverse is not None:
            attribution["inverse"] = "defaulted"
    elif "inverse" in stated and isinstance(data.get("inverse"), Mapping):
        inv_map = cast(Mapping[str, object], data["inverse"])
        non_tag_inv = {k: v for k, v in inv_map.items() if k != "tag"}
        for sub in ("key", "evidence_rules", "stale_after", "description"):
            attribution[f"inverse.{sub}"] = "explicit" if sub in non_tag_inv else "defaulted"
            if sub in non_tag_inv and isinstance(non_tag_inv[sub], Mapping):
                _mark_subtree_explicit(
                    cast(Mapping[str, object], non_tag_inv[sub]),
                    f"inverse.{sub}",
                    attribution,
                )
    freshness_origin = attribution["evidence_freshness"]
    attribution["evidence_freshness.stale_after"] = freshness_origin
    attribution["evidence_stale_after"] = freshness_origin

    try:
        validated = ClaimTypeInputRecord.model_validate(data)
    except ValidationError as exc:
        raise ClaimTypeInputValidationError(exc) from exc
    return validated, attribution


def claim_type_input_defaults(
    value: ClaimTypeInputRecord, predecessor: ClaimType | None
) -> ClaimTypeInputRecord:
    """The same input with every structural field stated.

    Over a predecessor, a field left out takes the predecessor's value
    (recursive merge-patch); over none, it takes its default, and a field no
    default can fill refuses ``cruxible.claim_type.input_incomplete``. A minimal
    input and its spelled-out equivalent therefore lower to one ClaimType and
    one digest.
    """

    expanded, _attribution = claim_type_input_defaults_with_attribution(value, predecessor)
    return expanded


def claim_type_input_template(*, expanded: bool = False) -> ClaimTypeInputRecord:
    """The ClaimType input the CLI template surface prints.

    The minimal form states only predicate and cardinality. Its string literal
    takes ``[nfc, trim]`` and can key a SubjectKind.
    ``expanded`` states every default from the same function lowering applies.
    """

    minimal = ClaimTypeInputRecord(
        predicate="project.work_item.status",
        cardinality="one",
    )
    return claim_type_input_defaults(minimal, None) if expanded else minimal


def _contract_identities(tree: Mapping[str, bytes]) -> dict[str, str]:
    """Accepted contract digests to their identities."""

    identities: dict[str, str] = {}
    for path in tree:
        if path.startswith("capture-contracts/") and path.endswith(".json"):
            contract = parse_capture_contract(tree[path], path=path)
            identities[capture_contract_digest(contract).tagged] = contract.identity.qualified
    return identities


def _contract_ref(value: object) -> CaptureContractAdmission:
    # A rule names a contract by its public name or its stored identity; both
    # map to the stored identity, which is what evidence is captured under.
    if isinstance(value, dict):
        ref = CaptureContractAdmission.model_validate(value)
        name = stored_contract_name(ref.target.name)
        if name == ref.target.name:
            return ref
        return ref.model_copy(update={"target": ArtifactIdentity(kind=ref.target.kind, name=name)})
    if not isinstance(value, str):
        raise ClaimTypeInputReferenceError("a capture_contracts entry must be a contract name")
    value = stored_contract_name(value)
    identity = (
        parse_artifact_identity(value)
        if value.partition(":")[0] == "CaptureContract" and ":" in value
        else ArtifactIdentity(kind="CaptureContract", name=value)
    )
    return CaptureContractAdmission(role=CAPTURE_CONTRACT_REF_ROLE, target=identity)


def identity_evidence_policy(
    raw: Mapping[str, object], *, identities: Mapping[str, str]
) -> dict[str, object]:
    """Lower authored evidence rules to identity rules.

    A rule names contracts by `capture_contracts` (a name, `CaptureContract:<name>`
    or a reference). An exact `capture_contract_digests` list is still accepted as
    input and lowered to the identities those accepted versions belong to.
    """

    rules: list[object] = []
    raw_rules = raw.get("rules", [])
    for raw_rule in raw_rules if isinstance(raw_rules, list | tuple) else ():
        if not isinstance(raw_rule, dict):
            rules.append(raw_rule)
            continue
        rule = dict(raw_rule)
        refs = []
        for item in rule.pop("capture_contracts", []) or []:
            if isinstance(item, dict) and "contract" in item:
                ref = _contract_ref(item["contract"])
                refs.append(
                    CaptureContractAdmission.model_validate(
                        {
                            **ref.model_dump(mode="python"),
                            "logical_sources": tuple(item.get("logical_sources", ())),
                        }
                    )
                )
            else:
                ref = _contract_ref(item)
                refs.append(ref)
        for digest in rule.pop("capture_contract_digests", []) or []:
            identity = identities.get(digest) if isinstance(digest, str) else None
            if identity is None:
                raise ClaimTypeInputReferenceError(
                    f"capture contract digest {digest!r} is not an accepted CaptureContract; "
                    "name the contract in capture_contracts instead"
                )
            refs.append(
                CaptureContractAdmission.model_validate(
                    _contract_ref(identity).model_dump(mode="python")
                )
            )
        unique = {item.target.qualified: item for item in refs}
        rule["capture_contracts"] = [
            unique[key].model_dump(mode="json")
            for key in sorted(unique, key=lambda item: item.encode("utf-8"))
        ]
        rule.pop("tag", None)
        rules.append(rule)
    return {**{k: v for k, v in raw.items() if k not in {"rules", "tag"}}, "rules": rules}


class ClaimTypeInputReferenceError(FormatError):
    """An authored evidence rule names a contract that cannot be referenced."""

    error_code = "cruxible.claim_type.input_invalid"


class ClaimTypeMemberDescriptionsStale(FormatError):
    """Member descriptions name values the edited enum no longer admits."""

    error_code = "cruxible.claim_type.member_descriptions_stale"


class ClaimTypeDefaultRoleNotPermitted(FormatError):
    """The default role is not one of the edited ClaimType's authorable roles."""

    error_code = "cruxible.claim_type.default_role_not_permitted"


def _description_fields(
    value: ClaimTypeInputRecord, predecessor: ClaimType | None
) -> dict[str, object]:
    """The description, role and evidence fields a lowered ClaimType states.

    Merge-patched onto its predecessor: a field the input leaves out keeps the
    predecessor's value, so an unrelated edit never changes what the type
    means, what a Claim needs or what a revision keeps. A new ClaimType takes
    ``self`` and ``replace``. Inherited descriptions and default role are
    checked against the edited structure and refused, never silently dropped,
    when stale.
    """

    if value.states("description"):
        description = (
            None if value.description is None else canonical_description_text(value.description)
        )
    else:
        description = None if predecessor is None else predecessor.description
    if value.states("member_descriptions"):
        members: list[dict[str, object]] = [
            {"member": item.member, "description": canonical_description_text(item.description)}
            for item in value.member_descriptions or ()
        ]
    else:
        members = (
            []
            if predecessor is None
            else [item.model_dump(mode="json") for item in predecessor.member_descriptions]
        )
    members.sort(key=lambda item: canonical_bytes(item["member"]))
    enum = list(value_members(value.value))
    admitted = {canonical_bytes(item) for item in enum} if isinstance(enum, list) else set()
    stale = [item["member"] for item in members if canonical_bytes(item["member"]) not in admitted]
    if stale:
        raise ClaimTypeMemberDescriptionsStale(
            f"{ClaimTypeMemberDescriptionsStale.error_code}: member_descriptions name "
            f"{', '.join(repr(item) for item in stale)}, which the value enum no "
            "longer admits; describe the current members, or pass member_descriptions: null "
            "to clear them"
        )
    if value.states("default_role"):
        default_role = value.default_role
    else:
        default_role = None if predecessor is None else predecessor.default_role
    permitted = value.permitted_roles or ()
    if default_role is not None and (default_role == "derivation" or default_role not in permitted):
        raise ClaimTypeDefaultRoleNotPermitted(
            f"{ClaimTypeDefaultRoleNotPermitted.error_code}: default_role {default_role!r} "
            f"must be one of the permitted roles ({', '.join(permitted)}) and "
            "cannot be derivation; name another, or pass default_role: null to clear it"
        )
    return {
        "description": description,
        "member_descriptions": members,
        "default_role": default_role,
        "evidence_requirement": value.evidence_requirement
        or ("self" if predecessor is None else predecessor.evidence_requirement),
        "revision_evidence": value.revision_evidence
        or ("replace" if predecessor is None else predecessor.revision_evidence),
    }


def _canonical_form(
    value: ClaimTypeInputRecord, predecessor: ClaimType | None
) -> tuple[CanonicalTransform, ...]:
    """The canonical form a lowered ClaimType states.

    Left out, the predecessor's form is kept (merge-patch), so an unrelated edit
    never changes what the predicate's values compare as; ``null`` states no
    transform.
    """

    if value.states("canonical_form"):
        return value.canonical_form or ()
    return () if predecessor is None else predecessor.canonical_form


def _inverse(value: ClaimTypeInputRecord, predecessor: ClaimType | None) -> ClaimInverse | None:
    """The inverse a lowered ClaimType declares: kept when left out, cleared by ``null``."""

    if value.states("inverse"):
        return None if value.inverse is None else value.inverse.lowered()
    return None if predecessor is None else predecessor.inverse


def lower_claim_type_input_with_attribution(
    value: ClaimTypeInputRecord,
    *,
    tree: Mapping[str, bytes],
) -> tuple[ClaimType, dict[str, ValueOrigin]]:
    """Lower ``value`` onto ``tree`` and return ``(ClaimType, per-value attribution)``.

    Any newly authored or explicitly edited direct own-words rule on a
    non-captured ClaimType also admits ``workspace_file`` citations.
    """

    path = claim_type_path(value.predicate)
    predecessor = None
    if path in tree:
        predecessor = parse_claim_type(tree[path], path=path)
    value, attribution = claim_type_input_defaults_with_attribution(value, predecessor)
    payload = value.model_dump(mode="json")
    payload.pop("anticipated_source_ids", None)
    payload.pop("evidence", None)
    for field in _MERGED_INPUT_FIELDS:
        payload.pop(field, None)
    payload["canonical_form"] = list(_canonical_form(value, predecessor))
    inverse = _inverse(value, predecessor)
    if inverse is not None:
        payload["inverse"] = inverse.model_dump(mode="json")
    # Every rule names its contracts by identity. A rule naming an exact digest
    # no accepted contract version carries has no identity to follow, so it is
    # refused.
    policy = value.evidence_admission_policy or {}
    raw_rules = policy.get("rules", ())
    needs_digest_lookup = isinstance(raw_rules, list | tuple) and any(
        isinstance(rule, dict) and bool(rule.get("capture_contract_digests")) for rule in raw_rules
    )
    identity_policy = identity_evidence_policy(
        policy,
        identities=(_contract_identities(tree) if needs_digest_lookup else {}),
    )
    description_fields = _description_fields(value, predecessor)
    payload.update(description_fields)
    try:
        evidence_policy = ClaimEvidenceAdmissionPolicy.model_validate(identity_policy)
    except ValidationError as exc:
        raise ClaimTypeInputValidationError(exc) from exc
    if predecessor is None or evidence_policy != predecessor.evidence_admission_policy:
        evidence_policy = own_words_admits_workspace_file(
            evidence_policy,
            evidence_requirement=cast(
                EvidenceRequirement, description_fields["evidence_requirement"]
            ),
        )
    payload["evidence_admission_policy"] = evidence_policy.model_dump(mode="json")
    payload["identity"] = ArtifactIdentity(kind="ClaimType", name=value.predicate).model_dump(
        mode="json"
    )
    payload["lifecycle"] = ArtifactLifecycle(
        predecessor_digest=(None if predecessor is None else claim_type_digest(predecessor).tagged)
    ).model_dump(mode="json")
    try:
        claim_type = ClaimType.model_validate(payload)
    except ValidationError as exc:
        raise ClaimTypeInputValidationError(exc) from exc
    return claim_type, attribution


def lower_claim_type_input(
    value: ClaimTypeInputRecord,
    *,
    tree: Mapping[str, bytes],
) -> ClaimType:
    claim_type, _attribution = lower_claim_type_input_with_attribution(value, tree=tree)
    return claim_type


ClaimTypeLintCode: TypeAlias = Literal[
    "cruxible.claim_type.evidence_policy_admits_no_accepted_contract",
    "cruxible.claim_type.anticipated_source_contract_omitted",
    "cruxible.claim_type.attestation_threshold_disabled",
    # A permitted role no evidence rule admits: a write in that role lands uncovered.
    "cruxible.claim_type.permitted_role_unadmitted",
    # The field's short name is reserved, so it always reads by its full predicate.
    "cruxible.claim_type.field_name_reserved",
    "cruxible.claim_type.inverse_on_enum_or_boolean",
    "cruxible.claim_type.stale_eligible_never_current",
    "cruxible.claim_type.description_missing",
    "cruxible.claim_type.subject_kind_undeclared",
    # Definition-time modelling hints: a field naming what the ledger records, a
    # long free string (prose), an enum whose members name things (a kind).
    "cruxible.claim_type.field_restates_ledger",
    "cruxible.claim_type.string_holds_prose",
    "cruxible.claim_type.enum_members_name_things",
]


class ClaimTypeLintWarning(BaseModel):
    """One advisory finding about a ClaimType's evidence policy, with its fix."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    code: Annotated[ClaimTypeLintCode, CurrentCode]
    field_path: str
    source_id: str | None = None
    # Evidence-policy warnings name the contract they concern; others name none.
    contract_identity: str | None = None
    contract_digest: str | None = None
    #: The rule fragment that would resolve the warning, as authored input.
    replacement_rule_fragment: dict[str, Any]
    #: The definition warned about (``ClaimType:<predicate>``,
    #: ``SubjectKind:<name>``) when one lint covers several: a change set's.
    artifact: str | None = Field(default=None, exclude_if=lambda value: value is None)


class ClaimTypeProposalLint(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["playbill-claim-type-proposal-lint-v1"] = "playbill-claim-type-proposal-lint-v1"
    warnings: tuple[ClaimTypeLintWarning, ...]


def _non_self_contract_names(policy: ClaimEvidenceAdmissionPolicy) -> tuple[str, ...]:
    own = {COORDINATOR_SELF_SOURCE_CONTRACT_ID, DIRECT_SELF_ASSERTED_CONTRACT_ID}
    names = {
        public_name(item.target.name)
        for rule in policy.rules
        for item in rule.capture_contracts
        if item.target.name not in own
    }
    return tuple(sorted(names, key=lambda item: item.encode("utf-8")))


CLAIM_TYPE_ORIGIN_FIELDS: frozenset[str] = frozenset(
    {
        "predicate",
        "allowed_subject_kinds",
        "cardinality",
        "value",
        "value_type",
        "enum_members",
        "ref_target_kind",
        "permitted_roles",
        "default_role",
        "referent_sensitivity",
        "evidence_requirement",
        "revision_evidence",
        "evidence_admission_policy",
        "contracts",
        "evidence_freshness",
        "evidence_freshness.stale_after",
        "evidence_stale_after",
        "attestation_consequence_policy",
        "unsure_hold_for",
        "description",
        "member_descriptions",
        "canonical_form",
        "inverse",
        "inverse.key",
        "inverse.key.kind",
        "inverse.key.predicate",
        "inverse.evidence_rules",
        "inverse.stale_after",
        "inverse.stale_after.microseconds",
        "inverse.description",
        "requires_complete_input",
        "incomplete_fallback",
        "pins",
        "lifecycle",
        "precedence",
        "precedence.roles",
        "precedence.revisable_by_procedures",
        "resolution_policy",
        "resolution_policy.cardinality",
        "resolution_policy.eligible_verdicts",
        "resolution_policy.required_basis_kinds",
        "resolution_policy.require_current",
        "resolution_policy.selector",
        "resolution_policy.conflict_result",
        "eligible_verdicts",
        "required_basis_kinds",
        "require_current",
        "selector",
        "conflict_result",
        "admission_policy",
        "admission_policy.corroboration_requirements",
        "admission_policy.freeze_requirements",
        "corroboration_requirements",
        "freeze_requirements",
    }
)

CLAIM_TYPE_INFERABLE_FIELDS: frozenset[str] = frozenset(
    {
        "predicate",
        "allowed_subject_kinds",
        "cardinality",
        "value",
        "value_type",
        "enum_members",
        "ref_target_kind",
        "description",
        "evidence_requirement",
        "resolution_policy.cardinality",
        "resolution_policy.selector",
        "selector",
    }
)

SUBJECT_KIND_ORIGIN_FIELDS: frozenset[str] = frozenset(
    {
        "kind",
        "identity_rule",
        "keys",
        "minted",
        "uniqueness",
        "description",
    }
)

SUBJECT_KIND_INFERABLE_FIELDS: frozenset[str] = frozenset(
    {
        "kind",
        "identity_rule",
        "keys",
        "description",
    }
)

_CLAIM_TYPE_ALIAS_GROUPS: tuple[tuple[str, ...], ...] = (
    ("value", "value_type"),
    ("evidence_freshness", "evidence_freshness.stale_after", "evidence_stale_after"),
    ("conflict_result", "resolution_policy.conflict_result"),
    ("eligible_verdicts", "resolution_policy.eligible_verdicts"),
    ("required_basis_kinds", "resolution_policy.required_basis_kinds"),
    ("require_current", "resolution_policy.require_current"),
    ("selector", "resolution_policy.selector"),
    ("corroboration_requirements", "admission_policy.corroboration_requirements"),
    ("freeze_requirements", "admission_policy.freeze_requirements"),
)


def _claim_type_origin_value(ct: ClaimType, field: str) -> object:
    if field == "predicate":
        return ct.predicate
    if field == "allowed_subject_kinds":
        return ct.allowed_subject_kinds
    if field == "cardinality":
        return ct.cardinality
    if field in ("value", "value_type"):
        return ct.value
    if field == "enum_members":
        return ct.value.members if isinstance(ct.value, EnumType) else None
    if field == "ref_target_kind":
        return ct.value.subject_kinds if isinstance(ct.value, SubjectType) else None
    if field == "permitted_roles":
        return ct.permitted_roles
    if field == "default_role":
        return ct.default_role
    if field == "referent_sensitivity":
        return ct.referent_sensitivity
    if field == "evidence_requirement":
        return ct.evidence_requirement
    if field == "revision_evidence":
        return ct.revision_evidence
    if field == "evidence_admission_policy":
        return ct.evidence_admission_policy
    if field == "contracts":
        return _non_self_contract_names(ct.evidence_admission_policy)
    if field in ("evidence_freshness", "evidence_freshness.stale_after", "evidence_stale_after"):
        return ct.evidence_freshness
    if field == "attestation_consequence_policy":
        return ct.attestation_consequence_policy
    if field == "unsure_hold_for":
        return ct.unsure_hold_for
    if field == "description":
        return ct.description
    if field == "member_descriptions":
        return ct.member_descriptions
    if field == "canonical_form":
        return ct.canonical_form
    if field == "requires_complete_input":
        return ct.requires_complete_input
    if field == "incomplete_fallback":
        return ct.incomplete_fallback
    if field == "pins":
        return ct.pins
    if field == "lifecycle":
        return ct.lifecycle.state
    if field == "precedence":
        return ct.precedence
    if field == "precedence.roles":
        return ct.precedence.roles
    if field == "precedence.revisable_by_procedures":
        return ct.precedence.revisable_by_procedures
    if field == "resolution_policy":
        return ct.resolution_policy
    if field == "resolution_policy.cardinality":
        return ct.resolution_policy.cardinality
    if field in ("resolution_policy.eligible_verdicts", "eligible_verdicts"):
        return ct.resolution_policy.eligible_verdicts
    if field in ("resolution_policy.required_basis_kinds", "required_basis_kinds"):
        return ct.resolution_policy.required_basis_kinds
    if field in ("resolution_policy.require_current", "require_current"):
        return ct.resolution_policy.require_current
    if field in ("resolution_policy.selector", "selector"):
        return ct.resolution_policy.selector
    if field in ("resolution_policy.conflict_result", "conflict_result"):
        return ct.resolution_policy.conflict_result
    if field == "admission_policy":
        return ct.admission_policy
    if field in ("admission_policy.corroboration_requirements", "corroboration_requirements"):
        return ct.admission_policy.corroboration_requirements
    if field in ("admission_policy.freeze_requirements", "freeze_requirements"):
        return ct.admission_policy.freeze_requirements
    if field == "inverse":
        return ct.inverse
    if field == "inverse.key":
        return None if ct.inverse is None else ct.inverse.key
    if field == "inverse.key.kind":
        return None if ct.inverse is None else ct.inverse.key.kind
    if field == "inverse.key.predicate":
        return None if ct.inverse is None else getattr(ct.inverse.key, "predicate", None)
    if field == "inverse.evidence_rules":
        return None if ct.inverse is None else ct.inverse.evidence_rules
    if field == "inverse.stale_after":
        return None if ct.inverse is None else ct.inverse.stale_after
    if field == "inverse.stale_after.microseconds":
        return (
            None
            if ct.inverse is None or ct.inverse.stale_after is None
            else ct.inverse.stale_after.microseconds
        )
    if field == "inverse.description":
        return None if ct.inverse is None else ct.inverse.description
    raise ValueError(f"unknown ClaimType attribution field {field!r}")


def _claim_type_matches_default(ct: ClaimType, field: str) -> bool:
    if field in (
        "predicate",
        "allowed_subject_kinds",
        "cardinality",
        "enum_members",
        "ref_target_kind",
        "inverse.key",
        "inverse.key.kind",
        "inverse.key.predicate",
        "inverse.evidence_rules",
        "inverse.stale_after.microseconds",
    ):
        return False
    if field in ("value", "value_type"):
        return ct.value == StringType()
    if field == "permitted_roles":
        return ct.permitted_roles == (ct.default_role or "normative",)
    if field == "default_role":
        return ct.default_role is None
    if field == "referent_sensitivity":
        return ct.referent_sensitivity == "identity"
    if field == "evidence_requirement":
        default_ev_req = "captured" if set(ct.permitted_roles) == {"observation"} else "self"
        return ct.evidence_requirement == default_ev_req
    if field == "revision_evidence":
        return ct.revision_evidence == "replace"
    if field == "evidence_admission_policy":
        try:
            base_ev = ClaimEvidenceAdmissionPolicy.model_validate(
                identity_evidence_policy(
                    default_evidence_policy(
                        active_claim_roles(ct.permitted_roles), ct.evidence_requirement, ()
                    ),
                    identities={},
                )
            )
            return base_ev == ct.evidence_admission_policy
        except (FormatError, ValueError):
            return False
    if field == "contracts":
        return not _non_self_contract_names(ct.evidence_admission_policy)
    if field in ("evidence_freshness", "evidence_freshness.stale_after", "evidence_stale_after"):
        return ct.evidence_freshness is None
    if field == "attestation_consequence_policy":
        return ct.attestation_consequence_policy is None
    if field == "unsure_hold_for":
        return ct.unsure_hold_for is None
    if field == "description":
        return ct.description is None
    if field == "member_descriptions":
        return not ct.member_descriptions
    if field == "canonical_form":
        default_cf = ("nfc", "trim") if ct.value.kind in {"string", "enum", "enum_of"} else ()
        return ct.canonical_form == default_cf
    if field == "requires_complete_input":
        return not ct.requires_complete_input
    if field == "incomplete_fallback":
        return ct.incomplete_fallback is None
    if field == "pins":
        return not ct.pins
    if field == "lifecycle":
        return ct.lifecycle.state == "live"
    if field == "precedence":
        return ct.precedence == ClaimPrecedence()
    if field == "precedence.roles":
        return ct.precedence.roles == ClaimPrecedence().roles
    if field == "precedence.revisable_by_procedures":
        return ct.precedence.revisable_by_procedures == ClaimPrecedence().revisable_by_procedures
    default_res = ClaimResolutionPolicy.model_validate(default_resolution_policy(ct.cardinality))
    if field == "resolution_policy":
        return ct.resolution_policy == default_res
    if field == "resolution_policy.cardinality":
        return ct.resolution_policy.cardinality == default_res.cardinality
    if field in ("resolution_policy.eligible_verdicts", "eligible_verdicts"):
        return ct.resolution_policy.eligible_verdicts == default_res.eligible_verdicts
    if field in ("resolution_policy.required_basis_kinds", "required_basis_kinds"):
        return ct.resolution_policy.required_basis_kinds == default_res.required_basis_kinds
    if field in ("resolution_policy.require_current", "require_current"):
        return ct.resolution_policy.require_current == default_res.require_current
    if field in ("resolution_policy.selector", "selector"):
        return ct.resolution_policy.selector == default_res.selector
    if field in ("resolution_policy.conflict_result", "conflict_result"):
        return ct.resolution_policy.conflict_result == default_res.conflict_result
    default_adm = ClaimAdmissionPolicy()
    if field == "admission_policy":
        return ct.admission_policy == default_adm
    if field in ("admission_policy.corroboration_requirements", "corroboration_requirements"):
        return (
            ct.admission_policy.corroboration_requirements == default_adm.corroboration_requirements
        )
    if field in ("admission_policy.freeze_requirements", "freeze_requirements"):
        return ct.admission_policy.freeze_requirements == default_adm.freeze_requirements
    if field == "inverse":
        return ct.inverse is None
    if field == "inverse.stale_after":
        return ct.inverse is None or ct.inverse.stale_after is None
    if field == "inverse.description":
        return ct.inverse is None or ct.inverse.description is None
    return False


def _claim_type_allows_inferred(ct: ClaimType, field: str) -> bool:
    if field not in CLAIM_TYPE_INFERABLE_FIELDS:
        return False
    if field == "enum_members":
        return isinstance(ct.value, EnumType)
    if field == "ref_target_kind":
        return isinstance(ct.value, SubjectType)
    if field == "description":
        return ct.description is not None
    if field == "evidence_requirement":
        return ct.predicate.endswith(".id") and ct.evidence_requirement == "none"
    if field == "resolution_policy.cardinality":
        return ct.resolution_policy.cardinality == ct.cardinality
    if field in ("resolution_policy.selector", "selector"):
        expected_selector = "all" if ct.cardinality == "many" else "only_contender"
        return ct.resolution_policy.selector == expected_selector
    return True


def infer_claim_type_baseline_attribution(
    before: ClaimType | None,
    after: ClaimType,
    *,
    action: Literal["created", "revised", "unchanged", "retired"],
) -> dict[str, ValueOrigin]:
    """Derive complete per-field baseline attribution from canonical ClaimType artifacts."""
    if before is not None:
        attr: dict[str, ValueOrigin] = {
            "predicate": "inherited",
            "allowed_subject_kinds": (
                "inherited"
                if before.allowed_subject_kinds == after.allowed_subject_kinds
                else "explicit"
            ),
            "cardinality": "inherited" if before.cardinality == after.cardinality else "explicit",
            "value": "inherited" if before.value == after.value else "explicit",
            "value_type": "inherited" if before.value == after.value else "explicit",
            "permitted_roles": (
                "inherited" if before.permitted_roles == after.permitted_roles else "explicit"
            ),
            "default_role": (
                "inherited" if before.default_role == after.default_role else "explicit"
            ),
            "referent_sensitivity": (
                "inherited"
                if before.referent_sensitivity == after.referent_sensitivity
                else "explicit"
            ),
            "evidence_requirement": (
                "inherited"
                if before.evidence_requirement == after.evidence_requirement
                else "explicit"
            ),
            "revision_evidence": (
                "inherited" if before.revision_evidence == after.revision_evidence else "explicit"
            ),
            "evidence_admission_policy": (
                "inherited"
                if before.evidence_admission_policy == after.evidence_admission_policy
                else "explicit"
            ),
            "evidence_freshness": (
                "inherited" if before.evidence_freshness == after.evidence_freshness else "explicit"
            ),
            "attestation_consequence_policy": (
                "inherited"
                if before.attestation_consequence_policy == after.attestation_consequence_policy
                else "explicit"
            ),
            "unsure_hold_for": (
                "inherited" if before.unsure_hold_for == after.unsure_hold_for else "explicit"
            ),
            "description": "inherited" if before.description == after.description else "explicit",
            "member_descriptions": (
                "inherited"
                if before.member_descriptions == after.member_descriptions
                else "explicit"
            ),
            "canonical_form": (
                "inherited" if before.canonical_form == after.canonical_form else "explicit"
            ),
            "inverse": "inherited" if before.inverse == after.inverse else "explicit",
            "requires_complete_input": (
                "inherited"
                if before.requires_complete_input == after.requires_complete_input
                else "explicit"
            ),
            "incomplete_fallback": (
                "inherited"
                if before.incomplete_fallback == after.incomplete_fallback
                else "explicit"
            ),
            "pins": "inherited" if before.pins == after.pins else "explicit",
        }
        if isinstance(after.value, EnumType):
            attr["enum_members"] = attr["value"]
        if isinstance(after.value, SubjectType):
            attr["ref_target_kind"] = attr["value"]
        attr["contracts"] = (
            "inherited"
            if _non_self_contract_names(before.evidence_admission_policy)
            == _non_self_contract_names(after.evidence_admission_policy)
            else "explicit"
        )
        attr["evidence_freshness.stale_after"] = attr["evidence_freshness"]
        attr["evidence_stale_after"] = attr["evidence_freshness"]
        if after.inverse is not None or before.inverse is not None:
            for inv_sub in ("key", "evidence_rules", "stale_after", "description"):
                b_val = None if before.inverse is None else getattr(before.inverse, inv_sub)
                a_val = None if after.inverse is None else getattr(after.inverse, inv_sub)
                attr[f"inverse.{inv_sub}"] = "inherited" if b_val == a_val else "explicit"

        prec_roles_o: ValueOrigin = (
            "inherited" if before.precedence.roles == after.precedence.roles else "explicit"
        )
        prec_rev_o: ValueOrigin = (
            "inherited"
            if before.precedence.revisable_by_procedures == after.precedence.revisable_by_procedures
            else "explicit"
        )
        attr["precedence.roles"] = prec_roles_o
        attr["precedence.revisable_by_procedures"] = prec_rev_o
        attr["precedence"] = "explicit" if "explicit" in (prec_roles_o, prec_rev_o) else "inherited"

        res_any_explicit = False
        for sub in (
            "cardinality",
            "eligible_verdicts",
            "required_basis_kinds",
            "require_current",
            "selector",
            "conflict_result",
        ):
            sub_origin: ValueOrigin = (
                "inherited"
                if getattr(before.resolution_policy, sub) == getattr(after.resolution_policy, sub)
                else "explicit"
            )
            if sub_origin == "explicit":
                res_any_explicit = True
            attr[f"resolution_policy.{sub}"] = sub_origin
            if sub != "cardinality":
                attr[sub] = sub_origin
        attr["resolution_policy"] = "explicit" if res_any_explicit else "inherited"

        corrob_o: ValueOrigin = (
            "inherited"
            if before.admission_policy.corroboration_requirements
            == after.admission_policy.corroboration_requirements
            else "explicit"
        )
        freeze_o: ValueOrigin = (
            "inherited"
            if before.admission_policy.freeze_requirements
            == after.admission_policy.freeze_requirements
            else "explicit"
        )
        attr["admission_policy.corroboration_requirements"] = corrob_o
        attr["corroboration_requirements"] = corrob_o
        attr["admission_policy.freeze_requirements"] = freeze_o
        attr["freeze_requirements"] = freeze_o
        attr["admission_policy"] = "explicit" if "explicit" in (corrob_o, freeze_o) else "inherited"
        if action == "retired":
            attr["lifecycle"] = "explicit"
        return attr

    inferred_kind = after.predicate.rpartition(".")[0]
    default_roles = (after.default_role or "normative",)
    default_ev_req = "captured" if set(after.permitted_roles) == {"observation"} else "self"
    default_cf = ("nfc", "trim") if after.value.kind in {"string", "enum", "enum_of"} else ()
    default_res = ClaimResolutionPolicy.model_validate(default_resolution_policy(after.cardinality))
    default_prec = ClaimPrecedence()
    default_adm = ClaimAdmissionPolicy()
    ev_policy_defaulted = _claim_type_matches_default(after, "evidence_admission_policy")

    attr = {
        "predicate": "explicit",
        "allowed_subject_kinds": (
            "inferred" if after.allowed_subject_kinds == (inferred_kind,) else "explicit"
        ),
        "cardinality": "explicit",
        "value": "explicit",
        "value_type": "explicit",
        "permitted_roles": "defaulted" if after.permitted_roles == default_roles else "explicit",
        "default_role": "defaulted" if after.default_role is None else "explicit",
        "referent_sensitivity": (
            "defaulted" if after.referent_sensitivity == "identity" else "explicit"
        ),
        "evidence_requirement": (
            "defaulted" if after.evidence_requirement == default_ev_req else "explicit"
        ),
        "revision_evidence": "defaulted" if after.revision_evidence == "replace" else "explicit",
        "evidence_admission_policy": "defaulted" if ev_policy_defaulted else "explicit",
        "evidence_freshness": "defaulted" if after.evidence_freshness is None else "explicit",
        "attestation_consequence_policy": (
            "defaulted" if after.attestation_consequence_policy is None else "explicit"
        ),
        "unsure_hold_for": "defaulted" if after.unsure_hold_for is None else "explicit",
        "description": "defaulted" if after.description is None else "explicit",
        "member_descriptions": "defaulted" if not after.member_descriptions else "explicit",
        "canonical_form": "defaulted" if after.canonical_form == default_cf else "explicit",
        "inverse": "defaulted" if after.inverse is None else "explicit",
        "requires_complete_input": (
            "defaulted" if not after.requires_complete_input else "explicit"
        ),
        "incomplete_fallback": "defaulted" if after.incomplete_fallback is None else "explicit",
        "pins": "defaulted" if not after.pins else "explicit",
    }
    if isinstance(after.value, EnumType):
        attr["enum_members"] = "explicit"
    if isinstance(after.value, SubjectType):
        attr["ref_target_kind"] = "explicit"
    attr["contracts"] = (
        "explicit" if _non_self_contract_names(after.evidence_admission_policy) else "defaulted"
    )
    attr["evidence_freshness.stale_after"] = attr["evidence_freshness"]
    attr["evidence_stale_after"] = attr["evidence_freshness"]
    if after.inverse is not None:
        attr["inverse.key"] = "explicit"
        attr["inverse.evidence_rules"] = "explicit"
        attr["inverse.stale_after"] = (
            "defaulted" if after.inverse.stale_after is None else "explicit"
        )
        attr["inverse.description"] = (
            "defaulted" if after.inverse.description is None else "explicit"
        )

    prec_roles_d: ValueOrigin = (
        "defaulted" if after.precedence.roles == default_prec.roles else "explicit"
    )
    prec_rev_d: ValueOrigin = (
        "defaulted"
        if after.precedence.revisable_by_procedures == default_prec.revisable_by_procedures
        else "explicit"
    )
    attr["precedence.roles"] = prec_roles_d
    attr["precedence.revisable_by_procedures"] = prec_rev_d
    attr["precedence"] = "explicit" if "explicit" in (prec_roles_d, prec_rev_d) else "defaulted"

    res_any_explicit = False
    for sub in (
        "cardinality",
        "eligible_verdicts",
        "required_basis_kinds",
        "require_current",
        "selector",
        "conflict_result",
    ):
        sub_origin = (
            "defaulted"
            if getattr(after.resolution_policy, sub) == getattr(default_res, sub)
            else "explicit"
        )
        if sub_origin == "explicit":
            res_any_explicit = True
        attr[f"resolution_policy.{sub}"] = sub_origin
        if sub != "cardinality":
            attr[sub] = sub_origin
    attr["resolution_policy"] = "explicit" if res_any_explicit else "defaulted"

    corrob_d: ValueOrigin = (
        "defaulted"
        if after.admission_policy.corroboration_requirements
        == default_adm.corroboration_requirements
        else "explicit"
    )
    freeze_d: ValueOrigin = (
        "defaulted"
        if after.admission_policy.freeze_requirements == default_adm.freeze_requirements
        else "explicit"
    )
    attr["admission_policy.corroboration_requirements"] = corrob_d
    attr["corroboration_requirements"] = corrob_d
    attr["admission_policy.freeze_requirements"] = freeze_d
    attr["freeze_requirements"] = freeze_d
    attr["admission_policy"] = "explicit" if "explicit" in (corrob_d, freeze_d) else "defaulted"
    return attr


def validate_claim_type_authoring_origins(
    submitted: Mapping[str, ValueOrigin],
    *,
    before: ClaimType | None,
    after: ClaimType,
    action: Literal["created", "revised", "unchanged", "retired"],
) -> dict[str, ValueOrigin]:
    """Validate submitted ClaimType attribution entries and merge onto complete baseline."""
    baseline = infer_claim_type_baseline_attribution(before, after, action=action)
    for field, origin in submitted.items():
        if field not in CLAIM_TYPE_ORIGIN_FIELDS:
            raise ValueError(
                f"unknown ClaimType authoring_origins field {field!r} for {after.predicate!r}"
            )
        if origin == "inherited":
            if before is None:
                raise ValueError(
                    f"authoring_origins field {field!r} cannot be 'inherited' when creating "
                    f"ClaimType {after.predicate!r}"
                )
            if _claim_type_origin_value(before, field) != _claim_type_origin_value(after, field):
                raise ValueError(
                    f"authoring_origins field {field!r} cannot be 'inherited' for "
                    f"{after.predicate!r} because its value differs from the predecessor"
                )
        elif origin == "defaulted":
            if not _claim_type_matches_default(after, field):
                raise ValueError(
                    f"authoring_origins field {field!r} cannot be 'defaulted' for "
                    f"{after.predicate!r} because its value does not match the canonical default"
                )
        elif origin == "inferred":
            if not _claim_type_allows_inferred(after, field):
                raise ValueError(
                    f"authoring_origins field {field!r} cannot be 'inferred' for "
                    f"{after.predicate!r}"
                )

    for group in _CLAIM_TYPE_ALIAS_GROUPS:
        present = {k: submitted[k] for k in group if k in submitted}
        if len(set(present.values())) > 1:
            raise ValueError(
                f"conflicting authoring_origins across aliases {sorted(present)} "
                f"for {after.predicate!r}"
            )

    merged = dict(baseline)
    merged.update(submitted)
    for group in _CLAIM_TYPE_ALIAS_GROUPS:
        present_keys = [k for k in group if k in submitted]
        if present_keys:
            shared_origin = submitted[present_keys[0]]
            for k in group:
                merged[k] = shared_origin
    if "contracts" not in submitted and "evidence_admission_policy" in submitted:
        if submitted["evidence_admission_policy"] == "inherited" and before is not None:
            merged["contracts"] = "inherited"
        elif submitted["evidence_admission_policy"] == "explicit":
            merged["contracts"] = "explicit"
    if "precedence" not in submitted:
        if "explicit" in (
            merged.get("precedence.roles"),
            merged.get("precedence.revisable_by_procedures"),
        ):
            merged["precedence"] = "explicit"
    if "resolution_policy" not in submitted:
        if any(
            merged.get(f"resolution_policy.{sub}") == "explicit"
            for sub in (
                "cardinality",
                "eligible_verdicts",
                "required_basis_kinds",
                "require_current",
                "selector",
                "conflict_result",
            )
        ):
            merged["resolution_policy"] = "explicit"
    if "admission_policy" not in submitted:
        if "explicit" in (
            merged.get("admission_policy.corroboration_requirements"),
            merged.get("admission_policy.freeze_requirements"),
        ):
            merged["admission_policy"] = "explicit"
    if "inverse" not in submitted:
        if any(
            merged.get(k) == "explicit"
            for k in (
                "inverse.key",
                "inverse.key.kind",
                "inverse.key.predicate",
                "inverse.evidence_rules",
                "inverse.stale_after",
                "inverse.stale_after.microseconds",
                "inverse.description",
            )
        ):
            merged["inverse"] = "explicit"
    return merged


def _subject_kind_origin_value(sk: SubjectKind, field: str) -> object:
    if field == "kind":
        return sk.subject_kind
    if field == "identity_rule":
        return sk.identity_rule
    if field == "keys":
        return sk.keys
    if field == "minted":
        return sk.minted
    if field == "uniqueness":
        return getattr(sk.identity_rule, "uniqueness", None)
    if field == "description":
        return sk.description
    raise ValueError(f"unknown SubjectKind attribution field {field!r}")


def _subject_kind_matches_default(sk: SubjectKind, field: str) -> bool:
    if field in ("kind", "identity_rule"):
        return False
    if field == "keys":
        return sk.minted
    if field == "minted":
        return not sk.minted
    if field == "uniqueness":
        return getattr(sk.identity_rule, "uniqueness", None) in (None, "unique")
    if field == "description":
        return sk.description is None
    return False


def _subject_kind_allows_inferred(sk: SubjectKind, field: str) -> bool:
    if field not in SUBJECT_KIND_INFERABLE_FIELDS:
        return False
    if field == "kind":
        return True
    if field in ("identity_rule", "keys"):
        return not sk.minted and sk.keys == (f"{sk.subject_kind}.id",)
    if field == "description":
        return sk.description is not None
    return False


def infer_subject_kind_baseline_attribution(
    before: SubjectKind | None,
    after: SubjectKind,
) -> dict[str, ValueOrigin]:
    """Derive complete per-field baseline attribution from canonical SubjectKind artifacts."""
    if before is not None:
        return {
            "kind": "inherited",
            "identity_rule": (
                "inherited" if before.identity_rule == after.identity_rule else "explicit"
            ),
            "keys": "inherited" if before.keys == after.keys else "explicit",
            "minted": "inherited" if before.minted == after.minted else "explicit",
            "uniqueness": (
                "inherited"
                if getattr(before.identity_rule, "uniqueness", None)
                == getattr(after.identity_rule, "uniqueness", None)
                else "explicit"
            ),
            "description": "inherited" if before.description == after.description else "explicit",
        }
    implicit_id = after.keys == (f"{after.subject_kind}.id",)
    rule_origin: ValueOrigin = "inferred" if implicit_id else "explicit"
    uniq = getattr(after.identity_rule, "uniqueness", None)
    return {
        "kind": "explicit",
        "identity_rule": rule_origin,
        "keys": "defaulted" if after.minted else rule_origin,
        "minted": "explicit" if after.minted else "defaulted",
        "uniqueness": "explicit" if uniq == "hint" else "defaulted",
        "description": "explicit" if after.description is not None else "defaulted",
    }


def validate_subject_kind_authoring_origins(
    submitted: Mapping[str, ValueOrigin],
    *,
    before: SubjectKind | None,
    after: SubjectKind,
) -> dict[str, ValueOrigin]:
    """Validate submitted SubjectKind attribution entries and merge onto complete baseline."""
    baseline = infer_subject_kind_baseline_attribution(before, after)
    for field, origin in submitted.items():
        if field not in SUBJECT_KIND_ORIGIN_FIELDS:
            raise ValueError(
                f"unknown SubjectKind authoring_origins field {field!r} for {after.subject_kind!r}"
            )
        if origin == "inherited":
            if before is None:
                raise ValueError(
                    f"authoring_origins field {field!r} cannot be 'inherited' when creating "
                    f"SubjectKind {after.subject_kind!r}"
                )
            if _subject_kind_origin_value(before, field) != _subject_kind_origin_value(
                after, field
            ):
                raise ValueError(
                    f"authoring_origins field {field!r} cannot be 'inherited' for "
                    f"{after.subject_kind!r} because its value differs from the predecessor"
                )
        elif origin == "defaulted":
            if not _subject_kind_matches_default(after, field):
                raise ValueError(
                    f"authoring_origins field {field!r} cannot be 'defaulted' for "
                    f"{after.subject_kind!r} because its value does not match the canonical default"
                )
        elif origin == "inferred":
            if not _subject_kind_allows_inferred(after, field):
                raise ValueError(
                    f"authoring_origins field {field!r} cannot be 'inferred' for "
                    f"{after.subject_kind!r}"
                )
    merged = dict(baseline)
    merged.update(submitted)
    return merged


__all__ = [
    "CLAIM_TYPE_INFERABLE_FIELDS",
    "CLAIM_TYPE_LINT_TEXT",
    "CLAIM_TYPE_ORIGIN_FIELDS",
    "SUBJECT_KIND_INFERABLE_FIELDS",
    "SUBJECT_KIND_ORIGIN_FIELDS",
    "ClaimDurationInput",
    "ClaimEvidenceFreshnessInput",
    "ClaimInverseInput",
    "ClaimPrecedenceInput",
    "ClaimTypeDefaultRoleNotPermitted",
    "ClaimTypeEvidenceRulesRequired",
    "ClaimTypeInputIncomplete",
    "ClaimTypeInputRecord",
    "ClaimTypeInputReferenceError",
    "ClaimTypeInputValidationError",
    "ClaimTypeLintCode",
    "ClaimTypeLintWarning",
    "ClaimTypeMemberDescriptionInput",
    "ClaimTypeMemberDescriptionsStale",
    "ClaimTypeProposalLint",
    "ValueOrigin",
    "claim_type_input_defaults",
    "claim_type_input_defaults_with_attribution",
    "claim_type_input_template",
    "default_evidence_policy",
    "refuse_added_per_file_rules",
    "refuse_added_family_rules",
    "refuse_retired_sources",
    "ClaimTypeSourcesRetired",
    "SOURCES_RETIRED_REPAIR",
    "ClaimTypeFamilyRuleNotAuthored",
    "WORKSPACE_FILE_FAMILY",
    "admits_workspace_file",
    "own_words_admits_workspace_file",
    "ClaimTypePerFileEvidenceRule",
    "default_resolution_policy",
    "format_human_iso_duration",
    "identity_evidence_policy",
    "infer_claim_type_baseline_attribution",
    "infer_subject_kind_baseline_attribution",
    "lower_claim_type_input",
    "lower_claim_type_input_with_attribution",
    "validate_claim_type_authoring_origins",
    "validate_subject_kind_authoring_origins",
]
