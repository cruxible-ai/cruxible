"""Core-owned Claim templates. Data can supply values, never write instructions."""

from __future__ import annotations

import re
from functools import lru_cache
from typing import Any, Literal

from pydantic import (
    Field,
    SerializerFunctionWrapHandler,
    field_validator,
    model_serializer,
    model_validator,
)

from cruxible_client.contracts.artifacts import ArtifactNameRef
from cruxible_client.contracts.canonical import normalize_canonical
from cruxible_client.contracts.claim_type_structure import ClaimRole
from cruxible_client.contracts.procedures.model_base import _StrictProcedureModel
from cruxible_client.contracts.shapes import (
    Predicate,
    as_predicate,
    claim_rationale,
    predicate_context_problem,
)


@lru_cache(maxsize=1024)
def rationale_references(value: str) -> tuple[str, ...]:
    """Only closed reference placeholders interpolate in a rationale."""
    return tuple(re.findall(r"\{(\$(?:item|steps|params|input)(?:\.[a-zA-Z0-9_]+)*)\}", value))


def _record_predicate(value: Any) -> object:
    if value is None:
        return None
    predicate = as_predicate(value)
    problem = predicate_context_problem(predicate, "record")
    if problem is not None:
        raise ValueError(problem)
    return predicate


class ClaimsSubject(_StrictProcedureModel):
    kind: str
    key: dict[str, object] = Field(min_length=1)
    create: Literal["never", "if_absent"] = "never"
    within: object | None = None

    _templates = field_validator("key", "within", mode="before")(normalize_canonical)


CLAIMS_ON_DEFERRED = (
    "claims_on_deferred: a claims template writes Claims about its row's Subject only; "
    "a pair row acting on one of its ends' Claims (on:) is not supported in v1. Write the "
    "end's Claim from a claims step whose row is that end, or have an agent write it"
)


class ClaimsExpectByEnd(_StrictProcedureModel):
    """``expect: {by, ends}``: the run is complete for these ends of the pair part ``by``.

    The row Subject is a pair kind; ``by`` names one of its Subject-valued key
    parts (by predicate or short name) and ``ends`` references the list of
    those ends (text references or structured rows, as ``expect`` names
    Subjects). The pairs judged are those of each end that hold a live fact
    of a template's ClaimType, found through the pair index; each is then
    judged from its own Claims by the ordinary absence gates.
    """

    by: str = Field(min_length=1)
    ends: object

    _ends = field_validator("ends", mode="before")(normalize_canonical)


class ClaimTemplate(_StrictProcedureModel):
    claim_type: ArtifactNameRef = Field(alias="type")
    value: object
    qualifier: object = None
    effective_from: object = None
    effective_until: object = None
    when: Predicate | None = None
    role: ClaimRole | None = None
    replaces: tuple[ClaimRole, ...] | None = None
    inputs: tuple[object, ...] = ()
    rationale: str = "Claim from declared Procedure template."
    when_absent: Literal["keep", "surface", "mirror", "inverse"] = Field(
        default="surface", exclude_if=lambda value: value == "surface"
    )

    _when = field_validator("when", mode="before")(_record_predicate)
    _templates = field_validator(
        "value", "qualifier", "effective_from", "effective_until", mode="before"
    )(normalize_canonical)

    @model_validator(mode="before")
    @classmethod
    def _on_deferred(cls, value: Any) -> Any:
        if isinstance(value, dict) and "on" in value:
            raise ValueError(CLAIMS_ON_DEFERRED)
        return value

    @field_validator("inputs", mode="before")
    @classmethod
    def _inputs(cls, value: object) -> object:
        if isinstance(value, list | tuple):
            return tuple(normalize_canonical(item) for item in value)
        return value

    @model_validator(mode="after")
    def _derivation(self) -> ClaimTemplate:
        if self.inputs and self.role != "derivation":
            raise ValueError("claims_inputs_invalid: inputs require role: derivation")
        if self.replaces is not None and len(set(self.replaces)) != len(self.replaces):
            raise ValueError("replaces must contain distinct roles")
        return self

    _rationale_line = field_validator("rationale")(claim_rationale)


_GROUP_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")


class ClaimsTargetGroup(_StrictProcedureModel):
    """One named target group inside a grouped-target ``ClaimsNode`` (graph format 9).

    Every group keeps its own ``for_each``, ``where``, ``expect``, ``subject``,
    and ``claims`` templates, expanded together with sibling groups into one
    atomic terminal delivery under one live ProcedureMandate.
    """

    name: str
    for_each: object
    where: Predicate | None = None
    expect: ClaimsExpectByEnd | object | None = Field(
        default=None, exclude_if=lambda value: value is None, union_mode="left_to_right"
    )
    subject: ClaimsSubject
    claims: tuple[ClaimTemplate, ...] = Field(min_length=1, max_length=256)

    _where = field_validator("where", mode="before")(_record_predicate)
    _templates = field_validator("for_each", mode="before")(normalize_canonical)

    @field_validator("name")
    @classmethod
    def _group_name(cls, value: str) -> str:
        if not _GROUP_NAME_RE.fullmatch(value):
            raise ValueError(
                f"Claims target group name {value!r} must match {_GROUP_NAME_RE.pattern}"
            )
        return value

    @field_validator("expect", mode="before")
    @classmethod
    def _expect(cls, value: Any) -> Any:
        if isinstance(value, ClaimsExpectByEnd):
            return value
        if isinstance(value, dict) and "by" in value:
            return ClaimsExpectByEnd.model_validate(value)
        return normalize_canonical(value)

    @model_validator(mode="after")
    def _absence_rails(self) -> ClaimsTargetGroup:
        if self.expect is None and any(
            "when_absent" in item.model_fields_set for item in self.claims
        ):
            raise ValueError("claims_absence_invalid: when_absent requires expect")
        return self


class ClaimsNode(_StrictProcedureModel):
    kind: Literal["claims"] = "claims"
    node_id: str
    for_each: object | None = Field(default=None, exclude_if=lambda value: value is None)
    where: Predicate | None = Field(default=None, exclude_if=lambda value: value is None)
    #: The Subjects whose absence this run judges; the enumeration is never
    #: authored: it is the extract at the root of ``for_each``'s filter/dedupe chain.
    expect: ClaimsExpectByEnd | object | None = Field(
        default=None, exclude_if=lambda value: value is None, union_mode="left_to_right"
    )
    subject: ClaimsSubject | None = Field(default=None, exclude_if=lambda value: value is None)
    claims: tuple[ClaimTemplate, ...] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    #: Named target groups (graph format 9, compiler revision 77). Mutually
    #: exclusive with single-target ``for_each`` / ``subject`` / ``claims``.
    groups: tuple[ClaimsTargetGroup, ...] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    _where = field_validator("where", mode="before")(_record_predicate)
    _templates = field_validator("for_each", mode="before")(
        lambda value: None if value is None else normalize_canonical(value)
    )

    @field_validator("expect", mode="before")
    @classmethod
    def _expect(cls, value: Any) -> Any:
        if value is None or isinstance(value, ClaimsExpectByEnd):
            return value
        if isinstance(value, dict) and "by" in value:
            return ClaimsExpectByEnd.model_validate(value)
        return normalize_canonical(value)

    @model_validator(mode="after")
    def _validate_shape(self) -> ClaimsNode:
        if self.groups is not None:
            if not self.groups or len(self.groups) > 64:
                raise ValueError("grouped ClaimsNode requires between 1 and 64 target groups")
            if (
                self.for_each is not None
                or self.where is not None
                or self.expect is not None
                or self.subject is not None
                or self.claims is not None
            ):
                raise ValueError(
                    "grouped ClaimsNode cannot also set top-level for_each, where, expect, "
                    "subject, or claims"
                )
            names = [group.name for group in self.groups]
            if len(set(names)) != len(names):
                raise ValueError("ClaimsNode target group names must be unique")
            total_templates = sum(len(group.claims) for group in self.groups)
            if total_templates > 256:
                raise ValueError("ClaimsNode may declare at most 256 Claim templates across groups")
            return self
        if self.for_each is None or self.subject is None or not self.claims:
            raise ValueError(
                "single-target ClaimsNode requires for_each, subject, and non-empty claims"
            )
        if len(self.claims) > 256:
            raise ValueError("ClaimsNode may declare at most 256 Claim templates")
        if self.expect is None and any(
            "when_absent" in item.model_fields_set for item in self.claims
        ):
            raise ValueError("claims_absence_invalid: when_absent requires expect")
        return self

    @model_serializer(mode="wrap")
    def _serialize_claims_node(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        raw = dict(handler(self))
        if self.groups is not None:
            for key in ("for_each", "where", "expect", "subject", "claims"):
                raw.pop(key, None)
            return raw
        raw.pop("groups", None)
        # Preserve exact format-8 serialization: ``where`` is always present on
        # single-target ClaimsNode (even as null), while ``expect`` omits None.
        if "where" not in raw:
            raw["where"] = None
        return raw

    @property
    def is_grouped(self) -> bool:
        return self.groups is not None

    def target_groups(self) -> tuple[ClaimsTargetGroup, ...]:
        """Uniform view over single-target and grouped-target Claims nodes."""

        if self.groups is not None:
            return self.groups
        assert self.for_each is not None and self.subject is not None and self.claims is not None
        return (
            ClaimsTargetGroup.model_construct(
                name=self.node_id,
                for_each=self.for_each,
                where=self.where,
                expect=self.expect,
                subject=self.subject,
                claims=self.claims,
            ),
        )

    def flat_claims(self) -> tuple[tuple[ClaimsTargetGroup, int, ClaimTemplate], ...]:
        """Flat ordered ``(group, local_index, template)`` sequence indexed by template."""

        found: list[tuple[ClaimsTargetGroup, int, ClaimTemplate]] = []
        for group in self.target_groups():
            for local_index, template in enumerate(group.claims):
                found.append((group, local_index, template))
        return tuple(found)

    def all_claims(self) -> tuple[ClaimTemplate, ...]:
        """Flat ordered Claim templates across single-target or grouped-target forms."""

        if self.groups is None:
            return self.claims or ()
        return tuple(template for group in self.groups for template in group.claims)


__all__ = [
    "CLAIMS_ON_DEFERRED",
    "ClaimTemplate",
    "ClaimsExpectByEnd",
    "ClaimsNode",
    "ClaimsSubject",
    "ClaimsTargetGroup",
]
