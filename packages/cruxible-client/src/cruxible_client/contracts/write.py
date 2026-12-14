"""The write verbs: ``set``, ``retire``, ``rebind`` and ``write``.

These verbs change accepted state, identically on MCP, the CLI, HTTP and the SDK:

- ``set`` puts one value in one field of one Subject. On a single-value field it
  replaces the live value (the Claim it revises is inferred);
- ``retire`` ends one live Claim, named by ID or by its Subject and field, or a
  Subject itself (``kind/id``; its own Claims only with ``with_claims``);
- ``rebind`` re-cites a live Claim whose cited text drifted on the text it
  rests on now: the same statement, a new revision of the same Claim;
- ``write`` applies a batch of ``create``, ``set``, ``add``, ``retire`` and
  ``rebind`` changes as one change set. A ``create`` names a new Subject by its
  kind and key under a label; the write's other changes name it
  ``{"created": label}``, as their subject or as a Subject value, in any order.

Every write lowers to the ordinary authoring change set and goes through the
same coordinator, preflight, submit, review and activation as any other
authored change; these models are only its typed front door. The answer is an
outcome, not a record: what changed (before and after), the Subjects added, the
proposal, the coordinate it is pinned to, and what is still needed.

Instance vocabulary -- field names and enum members -- stays open here and is
checked by the daemon against the accepted ClaimTypes; a wrong name refuses with
the nearest valid names.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import TYPE_CHECKING, Annotated, Any, Literal, Self, TypeAlias, cast, overload

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Discriminator,
    Field,
    PrivateAttr,
    Tag,
    WithJsonSchema,
    field_validator,
    model_serializer,
    model_validator,
)
from pydantic_core import PydanticCustomError
from typing_extensions import TypeAliasType

from cruxible_client.contracts import AcceptedCoordinate
from cruxible_client.contracts.authoring.inputs import (
    ApprovalPolicyInput,
    CapabilityInput,
    CaptureContractInput,
    ClaimInput,
    ClaimRetirementInput,
    ClaimTypeInput,
    ClaimTypeSuccessionInput,
    ContractInput,
    LineInput,
    ProcedureInput,
    ProcedureMandateInput,
    ProcedureRuntimePolicyInput,
    ProviderCodeInput,
    QueryDefinitionInput,
    RunbookInput,
    SourceInput,
    SubjectInput,
    SubjectKindInput,
    SubjectSuccessionInput,
    TriggerInput,
    _authored_procedure_input_shape,
)
from cruxible_client.contracts.authoring.models import (
    DiagnosticFrontier,
    SnapshotSelectionObservation,
    WorkingDigestCoordinate,
    WorkingSelectionObservation,
    _canonical_base64,
)
from cruxible_client.contracts.blast_radius import BlastRadius
from cruxible_client.contracts.captures import FOREIGN_SOURCE_MAX_BYTES
from cruxible_client.contracts.claim_handles import (
    CLAIM_ANY_ID_RE,
    CLAIM_ID_INPUT_PATTERN,
    parse_claim_slot_ref,
)
from cruxible_client.contracts.claim_type_inputs import ClaimTypeProposalLint
from cruxible_client.contracts.codes import CurrentCode, code_told_union
from cruxible_client.contracts.doc_sections import HeadingText, SectionPath, section_digest
from cruxible_client.contracts.get_reads import GetCoordinate, ReadSurface
from cruxible_client.contracts.placeholders import NotPlaceholder
from cruxible_client.contracts.proposal_models import CHANGE_SET_RATIONALE_MAX_LENGTH
from cruxible_client.contracts.read_values import ShownValue
from cruxible_client.contracts.shapes import CLAIM_RATIONALE_MAX, claim_rationale_problems
from cruxible_client.contracts.sources import SourceSpec, source_path
from cruxible_client.contracts.subject_kinds import SubjectKeyValue, key_value_problem

#: The kind part of a Subject reference: a canonical Subject kind.
SUBJECT_KIND_PATTERN = r"[a-z][a-z0-9_]{0,63}(?:\.[a-z][a-z0-9_]{0,63})*"
#: What follows ``kind/``: a Subject id, an alias of the kind, or a value of the
#: kind's single key, as written. The daemon resolves it (exact live id, alias,
#: key in its ClaimType's canonical form, exact retired id), so key text keeps
#: its case and spelling: ``security.vulnerability/CVE-2021-44228``.
SUBJECT_REF_TEXT_PATTERN = r"[^\x00-\x1f\x7f]{1,1024}"
SUBJECT_REF_PATTERN = rf"^{SUBJECT_KIND_PATTERN}/{SUBJECT_REF_TEXT_PATTERN}$"
CLAIM_ID_PATTERN = CLAIM_ID_INPUT_PATTERN
CLAIM_SLOT_REF_PATTERN = (
    rf"^(?:Subject:|@)?{SUBJECT_KIND_PATTERN}/[^\x00-\x1f\x7f#]{{1,1024}}"
    r"#[a-z][a-z0-9_]{0,63}(?:\.[a-z][a-z0-9_]{0,63})*$"
)
CLAIM_REF_PATTERN = (
    rf"^(?:(?:Claim:)?CLM-[0-9a-f]{{4,32}}|"
    rf"(?:Subject:|@)?{SUBJECT_KIND_PATTERN}/[^\x00-\x1f\x7f#]{{1,1024}}"
    r"#[a-z][a-z0-9_]{0,63}(?:\.[a-z][a-z0-9_]{0,63})*)$"
)
CAPTURE_DIGEST_PATTERN = r"^sha256:[0-9a-f]{64}$"
CAPTURE_HANDLE_PATTERN = r"^CAP-[0-9a-f]{12,64}$"
CAPTURE_REF_PATTERN = r"^(?:sha256:[0-9a-f]{64}|CAP-[0-9a-f]{12,64})$"
FILE_ANCHOR_PATTERN = r"^[^#]+#.+$"
#: ``PATH#ANCHOR``, or a bare ``PATH`` when ``lines`` selects the passage.
FILE_EVIDENCE_PATTERN = r"^[^#]+(?:#.+)?$"
#: A line-range citation reads at most this many lines and bytes: a longer
#: passage is a section to cite, or the whole file a governed Document.
FILE_EVIDENCE_MAX_LINES = 200
FILE_EVIDENCE_MAX_BYTES = 16384
_LINE_SPEC = re.compile(r"^(?P<path>[^#]+):(?P<start>[1-9][0-9]*)(?:-(?P<end>[1-9][0-9]*))?$")
CITATION_REF_PATTERN = r"^(?:sha256:)?[0-9a-f]{12,64}$"
_GIT_OID = re.compile(r"^[0-9a-f]{1,64}$")

_SUBJECT_REF = re.compile(SUBJECT_REF_PATTERN)
_SUBJECT_PATH_RE = re.compile(
    rf"^subjects/({SUBJECT_KIND_PATTERN})/([^/\x00-\x1f\x7f]{{1,1024}})\.json$"
)


def canonical_subject_ref(value: str) -> str | None:
    """Canonicalize a Subject path or prefixed reference to ``kind/id``, or None if not one.

    Recognizes ``subjects/<kind>/<id>.json``, ``Subject:subjects/<kind>/<id>.json``,
    ``Subject:<kind>/<id>``, ``@<kind>/<id>``, and ``<kind>/<id>``. Preserves an ID
    that itself ends in ``.json`` (``kind/report.json``) when there is no leading
    ``subjects/`` prefix.
    """

    text = value
    if text.startswith("Subject:"):
        text = text[len("Subject:") :]
    elif text.startswith("@"):
        text = text[1:]
    matched_path = _SUBJECT_PATH_RE.fullmatch(text)
    if matched_path is not None:
        return f"{matched_path.group(1)}/{matched_path.group(2)}"
    if _SUBJECT_REF.fullmatch(text):
        return text
    return None


def subject_reference(value: object) -> object:
    """Canonicalize ``@kind/id``, ``Subject:kind/id``, or ``subjects/kind/id.json`` to ``kind/id``.

    Anything that does not match a Subject reference is returned unchanged so
    downstream validators report the caller's exact input.
    """

    if not isinstance(value, str):
        return value
    if value.startswith("@"):
        inner = value[1:]
        if _SUBJECT_REF.fullmatch(inner):
            return inner
        return value
    if value.startswith("Subject:"):
        canonical = canonical_subject_ref(value)
        return value if canonical is None else canonical
    if value.startswith("subjects/") and value.endswith(".json"):
        matched_path = _SUBJECT_PATH_RE.fullmatch(value)
        if matched_path is not None:
            return f"{matched_path.group(1)}/{matched_path.group(2)}"
    return value


SubjectRef = Annotated[
    str,
    BeforeValidator(subject_reference),
    Field(
        pattern=SUBJECT_REF_PATTERN,
        description="kind/id (or kind/alias, kind/key; '@' optional).",
    ),
]
_CLAIM_REF_RE = re.compile(CLAIM_REF_PATTERN)


def _validate_claim_ref(value: str) -> str:
    if not _CLAIM_REF_RE.fullmatch(value):
        raise ValueError("must be kind/id#field or CLM- plus 4..32 lowercase hex")
    return value


ClaimId = Annotated[
    str,
    AfterValidator(_validate_claim_ref),
    Field(description="kind/id#field or CLM-…"),
]
FieldName = Annotated[
    str,
    Field(
        min_length=1,
        max_length=512,
        description="A field as orient names it, or its predicate.",
    ),
]


def _reject_unordered_set(value: object) -> object:
    """Refuse unordered Python sets before Pydantic coerces them into lists or tuples."""

    if isinstance(value, (set, frozenset)):
        raise ValueError("a set has no order; pass a list or a tuple")
    return value


ClaimScalar: TypeAlias = bool | int | str
"""A scalar Claim value: boolean, integer, or string."""

_ClaimValue = TypeAliasType(
    "_ClaimValue",
    "Annotated[ClaimScalar | list[_ClaimValue], BeforeValidator(_reject_unordered_set)]",
)

# Keep recursive validation for nested list<T> ClaimTypes while advertising a flat,
# non-cyclic Draft 2020-12 JSON Schema so MCP tool catalogs stay within token budget
# and schema walkers never hit self-referential $defs cycles.
_CLAIM_VALUE_JSON_SCHEMA: dict[str, Any] = {"type": ["boolean", "integer", "string", "array"]}

ClaimValue: TypeAlias = Annotated[_ClaimValue, WithJsonSchema(_CLAIM_VALUE_JSON_SCHEMA)]
"""A scalar value or a typed collection literal (list of values). A Subject-valued
field takes the Subject as kind/id (or ``@kind/id``). Prose lives in Document
sections. Accepted values hold integers only (canonical JSON has no fractions):
a number field counts in a scaled unit, or takes a decimal as text when its
schema is a string."""

ExpectedValue: TypeAlias = Annotated[
    ClaimScalar | tuple[ClaimValue, ...],
    BeforeValidator(_reject_unordered_set),
    WithJsonSchema(_CLAIM_VALUE_JSON_SCHEMA),
]
"""What a field must hold for a write to go ahead: one scalar value, or every live
value of the field as a list (``[]`` when it must hold none)."""

_EXPECT_DESCRIPTION = "Compare-and-set: the value(s) you read, [] for none; else slot_changed."

WriteRole = Literal["normative", "observation"]
WriteAccept = Literal["if_allowed", "never"]


def write_accept(value: object) -> WriteAccept:
    """``accept`` as the wire spells it: ``if_allowed`` or ``never``; a bool maps to them.

    ``True`` means land when allowed and ``False`` keep the proposal, so a
    caller passing a bool gets what it meant instead of a daemon refusal.
    """

    if value is True:
        return "if_allowed"
    if value is False:
        return "never"
    if value in ("if_allowed", "never"):
        return cast(WriteAccept, value)
    raise ValueError(f"accept is 'if_allowed' or 'never' (or True / False), not {value!r}")


WriteRetireReason = Literal["was-rescinded", "was-wrong", "superseded"]
WriteStatus = Literal[
    "accepted",
    "unchanged",
    "awaiting_approval",
    "refused",
    "would_accept",
    "would_await_approval",
    "would_refuse",
]
WriteOp = Literal["create", "set", "add", "retire", "rebind", "repin", "about"]
ApprovalReason = Literal[
    "independent_approval_required", "activation_not_permitted", "accept_never"
]


class _StrictWriteModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


def _omit_none(value: object) -> bool:
    return value is None


class NoneValue(_StrictWriteModel):
    """A none: the field holds nothing; needs a ClaimType inverse and its evidence."""

    # ``{"none": null}``: a one-valued field holds no value. ``{"none": KEY}``:
    # a many-valued field does not hold KEY (the value, a Subject as kind/id,
    # under an ``object`` inverse; the object's key value under ``object_key``).
    none: ClaimValue | None = Field(description="null, or the value (key) not held.")

    @model_serializer(mode="wrap")
    def _none_is_the_value(self, handler: Any) -> dict[str, Any]:
        # ``none: null`` is the whole value, not an unset member: a dump with
        # exclude_none (the transport's request bodies) must still carry it.
        result: dict[str, Any] = handler(self)
        result["none"] = self.none
        return result


#: What a set or add writes: a value, or a none.
WriteValue: TypeAlias = ClaimValue | NoneValue


def _omit_empty(value: object) -> bool:
    return value in (None, (), [])


# -- evidence -------------------------------------------------------------------


class SelfEvidence(_StrictWriteModel):
    """Own words; defaults to because."""

    kind: Literal["self"] = "self"
    self: str = Field(min_length=1, description="The text that backs the value.")


def capture_handle(digest: str, *, length: int = 12) -> str:
    """A Capture's short handle: ``CAP-`` and the first ``length`` hex of its digest."""

    return "CAP-" + digest.partition(":")[2][:length]


class CaptureEvidence(_StrictWriteModel):
    """Cite a verified Capture."""

    kind: Literal["capture"] = "capture"
    capture: str = Field(
        pattern=CAPTURE_REF_PATTERN,
        description="sha256 digest or unique CAP-<12+ hex>.",
    )


class ContractEvidence(_StrictWriteModel):
    """This contract's newest verified exact-bytes Capture about the Subject."""

    kind: Literal["contract"] = "contract"
    contract: str = Field(
        min_length=1,
        max_length=512,
        description="A name from admitted_contracts.",
    )


def bare_json_schema(schema: dict[str, Any]) -> None:
    """Drop a property schema's generated title and default: its type says enough."""

    schema.pop("title", None)
    schema.pop("default", None)


class FileEvidence(_StrictWriteModel):
    """File evidence sent as bytes by the client; the daemon never reads workspace files."""

    # ``file="PATH#ANCHOR"`` quotes text found once in the file. ``file="PATH"``
    # with ``lines=N`` or ``lines=(START, END)`` (1-indexed, inclusive) cites
    # those lines instead: the client reads them, checks they occur once in the
    # file, and sends their bytes, so the citation is anchored on its content
    # (an edit elsewhere in the file never drifts it; an edit inside it does).
    # The class docstring is every MCP write schema's text: it stays one line.

    kind: Literal["file"] = "file"
    file: str = Field(
        pattern=FILE_EVIDENCE_PATTERN,
        description=(
            "PATH#ANCHOR: a workspace file and text found once in it; the write "
            "catalogues the file if it is not yet."
        ),
    )
    # Its schema says what it takes (a line, or [START, END]) in few tokens:
    # every MCP write schema carries it.
    lines: Annotated[
        tuple[int, int] | None,
        WithJsonSchema(
            {
                "type": ["integer", "array"],
                "items": {"type": "integer"},
                "description": "Line N, or [START, END], of PATH.",
            }
        ),
    ] = Field(default=None, exclude_if=_omit_none, json_schema_extra=bare_json_schema)
    whole: bool = Field(
        default=False,
        exclude_if=lambda value: not value,
        json_schema_extra=bare_json_schema,
        description="Cite the whole workspace file as exact bytes.",
    )
    observation: WorkingSelectionObservation | None = Field(
        default=None,
        description="Filled by the client that read the file; leave it out.",
    )

    if TYPE_CHECKING:
        # Static type checkers reject bare FileEvidence(file="path") with no selector;
        # require lines=, anchor=, whole=True, or observation=, or use from_lines / from_anchor.
        @overload
        def __init__(
            self,
            *,
            file: str,
            lines: int | tuple[int, int],
            kind: Literal["file"] = "file",
            observation: WorkingSelectionObservation | None = None,
        ) -> None: ...

        @overload
        def __init__(
            self,
            *,
            file: str,
            anchor: str,
            kind: Literal["file"] = "file",
            observation: WorkingSelectionObservation | None = None,
        ) -> None: ...

        @overload
        def __init__(
            self,
            *,
            file: str,
            whole: Literal[True],
            kind: Literal["file"] = "file",
            observation: WorkingSelectionObservation | None = None,
        ) -> None: ...

        @overload
        def __init__(
            self,
            *,
            file: str,
            observation: WorkingSelectionObservation,
            kind: Literal["file"] = "file",
            lines: int | tuple[int, int] | None = None,
            whole: bool = False,
        ) -> None: ...

        def __init__(self, **data: Any) -> None: ...

    @model_validator(mode="before")
    @classmethod
    def _anchor_kwarg(cls, data: object) -> object:
        # Accept explicit anchor= beside file="PATH" and fold into PATH#ANCHOR so
        # wire serialization and JSON schema keep their exact shape.
        if not isinstance(data, Mapping) or "anchor" not in data:
            return data
        raw = dict(data)
        anchor = raw.pop("anchor")
        if anchor is None:
            return raw
        if not isinstance(anchor, str) or not anchor:
            raise ValueError(
                "anchor must be a non-empty quote string; for a whole-file snapshot, use "
                "SnapshotEvidence(snapshot=path, whole=True)"
            )
        file_value = raw.get("file")
        if isinstance(file_value, str):
            if "#" in file_value:
                raise ValueError("file evidence takes PATH#ANCHOR or anchor=..., not both")
            raw["file"] = f"{file_value}#{anchor}"
        return raw

    @field_validator("lines", mode="before")
    @classmethod
    def _one_line(cls, value: object) -> object:
        # ``lines=12`` is the one line 12.
        if isinstance(value, int) and not isinstance(value, bool):
            return (value, value)
        return value

    @model_validator(mode="after")
    def _selector(self) -> FileEvidence:
        anchored = "#" in self.file
        if self.whole:
            if anchored or self.lines is not None:
                raise ValueError(
                    "file evidence cannot combine whole=True with PATH#ANCHOR or lines"
                )
            return self
        if self.lines is None:
            if not anchored:
                raise ValueError(
                    "file evidence needs PATH#ANCHOR, or PATH with lines=N or lines=(START, END), "
                    "or whole=True (prefer FileEvidence.from_anchor(path, quote), "
                    "FileEvidence.from_lines(path, start, end), or "
                    "FileEvidence(file=path, whole=True)); "
                    "for a whole-file CAS snapshot, use SnapshotEvidence(snapshot=path, whole=True)"
                )
            return self
        if anchored:
            raise ValueError("file evidence takes PATH#ANCHOR or lines, not both")
        start, end = self.lines
        if start < 1 or end < start:
            raise ValueError(
                f"lines ({start}, {end}): lines count from 1 and END is at least START"
            )
        if end - start + 1 > FILE_EVIDENCE_MAX_LINES:
            raise ValueError(
                f"lines ({start}, {end}) span {end - start + 1} lines; a line citation "
                f"takes at most {FILE_EVIDENCE_MAX_LINES}: cite a section, use "
                "SnapshotEvidence(snapshot=path, whole=True) for a whole-file snapshot, "
                "or propose the file as a governed Document"
            )
        return self

    @property
    def path(self) -> str:
        return self.file.partition("#")[0]

    @property
    def anchor(self) -> str:
        return self.file.partition("#")[2]

    @classmethod
    def from_lines(cls, path: str, start: int, end: int | None = None) -> Self:
        """Cite lines ``start..end`` (1-indexed, inclusive) of workspace file ``path``.

        For a whole-file snapshot, use ``SnapshotEvidence(snapshot=path, whole=True)``.
        """

        if not path or "#" in path:
            raise ValueError(
                "from_lines takes a bare file path without '#'; use "
                "FileEvidence.from_anchor(path, quote) for an anchor citation"
            )
        resolved_end = start if end is None else end
        return cls(file=path, lines=(start, resolved_end))

    @classmethod
    def from_anchor(cls, path: str, quote: str) -> Self:
        """Cite exact unique text ``quote`` in workspace file ``path``.

        For a whole-file snapshot, use ``SnapshotEvidence(snapshot=path, whole=True)``.
        """

        if not path or "#" in path:
            raise ValueError("from_anchor takes a bare file path without '#'")
        if not quote:
            raise ValueError(
                "from_anchor requires a non-empty quote; for a whole-file snapshot, use "
                "SnapshotEvidence(snapshot=path, whole=True)"
            )
        return cls(file=path, anchor=quote)

    @classmethod
    def parse(cls, spec: str) -> Self:
        """``PATH#ANCHOR``, ``PATH:LINE`` or ``PATH:START-END``, as ``--evidence-file`` takes it.

        A ``#`` always means an anchor, so a quoted ``x:12`` stays a quote.
        """

        if "#" not in spec:
            matched = _LINE_SPEC.fullmatch(spec)
            if matched is not None:
                start = int(matched["start"])
                end = int(matched["end"] or start)
                return cls(file=matched["path"], lines=(start, end))
        return cls.model_validate({"file": spec})


class SectionEvidence(_StrictWriteModel):
    """Cite a section's own body; the client observes it after this write's edits.

    Authored prose may be used as the writer's own words, with a locating copy.
    ClaimType admission still names fetched contracts; no authored-byte tracking
    or new provenance authority is implied by ``own_words``.
    """

    kind: Literal["section"] = "section"
    file: str = ""
    section: SectionPath = ()
    ref: str | None = Field(default=None, min_length=1, exclude_if=_omit_none)
    own_words: bool | None = None
    observation: WorkingSelectionObservation | None = Field(
        default=None, description="Filled by the client that read the section; leave it out."
    )

    @model_serializer(mode="wrap")
    def _reference_shape(self, handler: Any) -> dict[str, Any]:
        result: dict[str, Any] = handler(self)
        if self.ref is not None:
            result.pop("file", None)
            result.pop("section", None)
        return result

    @model_validator(mode="after")
    def _section_label(self) -> SectionEvidence:
        if self.ref is not None:
            if {"file", "section"} & self.model_fields_set or self.observation is not None:
                raise ValueError("section ref cannot be combined with file, section or observation")
        elif not self.file or "section" not in self.model_fields_set:
            raise ValueError("section evidence needs ref, or explicit file and section")
        if self.observation is not None:
            label = self.observation.selector.section
            if label is None or label.path != self.section:
                raise ValueError("section evidence observation must label the cited heading path")
        return self


class SnapshotEvidence(_StrictWriteModel):
    """Detached snapshot evidence stored in CAS and registered as a governed Source."""

    kind: Literal["snapshot"] = "snapshot"
    snapshot: str | None = Field(
        default=None,
        min_length=1,
        exclude_if=_omit_none,
        description="Local path (PATH, PATH#ANCHOR, or PATH:START-END) to upload to CAS.",
    )
    source_id: str | None = Field(
        default=None,
        min_length=1,
        exclude_if=_omit_none,
        description="Existing registered snapshot source_id, or explicit slot name when ingesting.",
    )
    anchor: str | None = Field(default=None, min_length=1, exclude_if=_omit_none)
    lines: Annotated[
        tuple[int, int] | None,
        WithJsonSchema(
            {
                "type": ["integer", "array"],
                "items": {"type": "integer"},
                "description": "Line N, or [START, END], of a UTF-8 snapshot.",
            }
        ),
    ] = Field(default=None, exclude_if=_omit_none, json_schema_extra=bare_json_schema)
    section: SectionPath | None = Field(default=None, exclude_if=_omit_none)
    whole: bool = Field(default=False, exclude_if=lambda value: not value)
    replace: bool = Field(default=False, exclude_if=lambda value: not value)
    media_type: str | None = Field(default=None, exclude_if=_omit_none)
    observation: SnapshotSelectionObservation | None = Field(
        default=None,
        exclude_if=_omit_none,
        description="Filled by the client after uploading to CAS; leave it out.",
    )

    @field_validator("lines", mode="before")
    @classmethod
    def _one_line(cls, value: object) -> object:
        if isinstance(value, int) and not isinstance(value, bool):
            return (value, value)
        return value

    @field_validator("source_id")
    @classmethod
    def _source_id(cls, value: str | None) -> str | None:
        if value is not None:
            source_path(value)
        return value

    @model_validator(mode="after")
    def _shape(self) -> SnapshotEvidence:
        if self.snapshot is None and self.source_id is None and self.observation is None:
            raise ValueError("snapshot evidence requires snapshot path, source_id, or observation")
        inline_anchor = self.snapshot is not None and "#" in self.snapshot
        selectors = sum(
            bool(flag)
            for flag in (
                inline_anchor,
                self.anchor is not None,
                self.lines is not None,
                self.section is not None,
            )
        )
        if self.whole and selectors:
            raise ValueError("snapshot evidence cannot combine whole=True with a passage selector")
        if selectors > 1:
            raise ValueError("snapshot evidence takes at most one of anchor, lines, or section")
        if self.lines is not None:
            start, end = self.lines
            if start < 1 or end < start:
                raise ValueError(
                    f"lines ({start}, {end}): lines count from 1 and END is at least START"
                )
            if end - start + 1 > FILE_EVIDENCE_MAX_LINES:
                raise ValueError(
                    f"lines ({start}, {end}) span {end - start + 1} lines; a line citation "
                    f"takes at most {FILE_EVIDENCE_MAX_LINES}: cite a section or the whole snapshot"
                )
        return self

    @property
    def path(self) -> str | None:
        if self.snapshot is None:
            return None
        return self.snapshot.partition("#")[0]

    @property
    def resolved_anchor(self) -> str | None:
        if self.anchor is not None:
            return self.anchor
        if self.snapshot is not None and "#" in self.snapshot:
            return self.snapshot.partition("#")[2] or None
        return None

    @classmethod
    def parse(
        cls,
        spec: str,
        *,
        source_id: str | None = None,
        section: SectionPath | None = None,
        whole: bool = False,
        replace: bool = False,
        media_type: str | None = None,
    ) -> SnapshotEvidence:
        """Parse ``PATH``, ``PATH#ANCHOR``, ``PATH:LINE``, or ``PATH:START-END``."""

        if "#" not in spec:
            matched = _LINE_SPEC.fullmatch(spec)
            if matched is not None:
                start = int(matched["start"])
                end = int(matched["end"] or start)
                return cls(
                    snapshot=matched["path"],
                    source_id=source_id,
                    lines=(start, end),
                    section=section,
                    whole=whole,
                    replace=replace,
                    media_type=media_type,
                )
        return cls(
            snapshot=spec,
            source_id=source_id,
            section=section,
            whole=whole,
            replace=replace,
            media_type=media_type,
        )


class WriteSourceRegistration(_StrictWriteModel):
    """Register or reuse one governed Source atomically alongside a write's Claims."""

    source_id: str
    spec: SourceSpec
    media_type: str | None = Field(default=None, exclude_if=_omit_none)
    document_id: str | None = Field(default=None, exclude_if=_omit_none)
    replace: bool = Field(default=False, exclude_if=lambda value: not value)

    @field_validator("source_id")
    @classmethod
    def _source_id(cls, value: str) -> str:
        source_path(value)
        return value


Evidence = Annotated[
    SelfEvidence
    | CaptureEvidence
    | FileEvidence
    | ContractEvidence
    | SectionEvidence
    | SnapshotEvidence,
    Field(discriminator="kind"),
]

MAX_WRITE_EVIDENCE_ITEMS = 32


def _normalize_write_evidence(value: object) -> object:
    """Validate and normalize single or multi-citation ``evidence`` on a write change."""

    if value is None:
        return None
    if isinstance(value, (set, frozenset)):
        raise ValueError("evidence sequence must be a list or tuple, not a set")
    if isinstance(value, (list, tuple)):
        if not value:
            raise ValueError(
                "evidence list must not be empty; pass at least one Evidence item or omit evidence"
            )
        if len(value) > MAX_WRITE_EVIDENCE_ITEMS:
            raise ValueError(
                f"evidence accepts at most {MAX_WRITE_EVIDENCE_ITEMS} citations per change"
            )
        if len(value) == 1:
            return value[0]
        return tuple(value)
    return value


def _check_multi_evidence(
    value: Evidence | tuple[Evidence, ...],
) -> Evidence | tuple[Evidence, ...]:
    if not isinstance(value, tuple):
        return value
    if len(value) == 1:
        return value[0]
    own_words_count = 0
    for item in value:
        if isinstance(item, SelfEvidence):
            raise ValueError(
                "multi-citation evidence takes independent primary citations "
                "(FileEvidence, SectionEvidence, SnapshotEvidence, CaptureEvidence, "
                "ContractEvidence), not SelfEvidence"
            )
        if isinstance(item, SectionEvidence) and item.own_words:
            own_words_count += 1
    if own_words_count > 1:
        raise ValueError("multi-citation evidence takes at most one own-words SectionEvidence")
    return value


WriteEvidence: TypeAlias = Annotated[
    Evidence | tuple[Evidence, ...],
    BeforeValidator(_normalize_write_evidence),
    AfterValidator(_check_multi_evidence),
]


# -- document operations --------------------------------------------------------


_HEADING_DESCRIPTION = "Heading text; the line is built at its depth and text is the body."


class AppendSection(_StrictWriteModel):
    """Append a child subtree, leaving one blank line after it; a missing file is created."""

    op: Literal["append"] = "append"
    id: str | None = Field(default=None, min_length=1, exclude_if=_omit_none)
    file: str = Field(min_length=1)
    under: SectionPath = ()
    text: str = ""
    heading: HeadingText | None = Field(
        default=None, exclude_if=_omit_none, description=_HEADING_DESCRIPTION
    )
    name: str | None = Field(default=None, min_length=1, description="Catalog name for a new file.")

    @model_validator(mode="after")
    def _section_given(self) -> AppendSection:
        if self.heading is None and not self.text:
            raise ValueError("an append needs text starting with its heading line, or heading")
        return self


class ReplaceSection(_StrictWriteModel):
    """Replace a whole subtree, or the preamble at section []."""

    op: Literal["replace"] = "replace"
    id: str | None = Field(default=None, min_length=1, exclude_if=_omit_none)
    file: str = Field(min_length=1)
    section: SectionPath
    text: str
    heading: HeadingText | None = Field(
        default=None, exclude_if=_omit_none, description=_HEADING_DESCRIPTION
    )
    expect: str | None = Field(default=None, pattern=CAPTURE_DIGEST_PATTERN)

    @model_validator(mode="after")
    def _heading_names_a_section(self) -> ReplaceSection:
        if self.heading is not None and not self.section:
            raise ValueError("the preamble has no heading; replace it with text alone")
        return self


DocOp = Annotated[AppendSection | ReplaceSection, Field(discriminator="op")]


class DocEditObservation(_StrictWriteModel):
    """Bounded wire observation of an edit; carries no workspace path or locator.

    ``section`` labels the resulting subtree. ``before_digest`` is absent for a
    new child. Whole-file coordinates support client-side compare-and-set;
    the daemon never opens the file they describe.
    """

    tag: Literal["playbill-doc-edit-observation-v1"] = "playbill-doc-edit-observation-v1"
    source_id: str = Field(pattern=r"^[a-z][a-z0-9_.-]{0,255}$")
    op: Literal["append", "replace"]
    section: SectionPath
    before_digest: str | None = Field(default=None, pattern=CAPTURE_DIGEST_PATTERN)
    before_content_base64: str | None = Field(
        default=None, max_length=4 * ((FOREIGN_SOURCE_MAX_BYTES + 2) // 3), exclude_if=_omit_none
    )
    before_section: SectionPath | None = Field(default=None, exclude_if=_omit_none)
    after_digest: str = Field(pattern=CAPTURE_DIGEST_PATTERN)
    content_base64: str = Field(max_length=4 * ((FOREIGN_SOURCE_MAX_BYTES + 2) // 3))
    before_coordinate: WorkingDigestCoordinate | None = None
    after_coordinate: WorkingDigestCoordinate
    start_byte: int = Field(default=0, ge=0)
    end_byte: int = Field(default=0, ge=0)
    source_content_base64: str | None = None

    @property
    def content(self) -> bytes:
        return _canonical_base64(self.content_base64, label="document subtree")

    @model_validator(mode="after")
    def _correspondence(self) -> DocEditObservation:
        content = self.content
        if len(content) > FOREIGN_SOURCE_MAX_BYTES:
            raise ValueError("document subtree exceeds the foreign-source byte budget")
        if section_digest(content) != self.after_digest:
            raise ValueError("document subtree digest does not reproduce")
        if len(content) > self.after_coordinate.source_byte_length:
            raise ValueError("document subtree exceeds the whole-file length")
        if self.op == "append" and not self.section:
            raise ValueError("append must label a new section, not the preamble")
        if self.op == "replace" and (self.before_coordinate is None or self.before_digest is None):
            raise ValueError("replace requires the prior file coordinate and subtree digest")
        if self.op == "replace":
            if self.before_content_base64 is None or self.before_section is None:
                raise ValueError("replace requires the previous subtree bytes and heading path")
            previous = _canonical_base64(self.before_content_base64, label="previous subtree")
            if (
                len(previous) > FOREIGN_SOURCE_MAX_BYTES
                or section_digest(previous) != self.before_digest
            ):
                raise ValueError(
                    "previous subtree digest does not reproduce or exceeds byte budget"
                )
            if len(previous) != self.end_byte - self.start_byte:
                raise ValueError("previous subtree differs from the edit window length")
        elif self.before_content_base64 is not None or self.before_section is not None:
            raise ValueError("append carries no previous subtree")
        if self.end_byte < self.start_byte or (
            self.before_coordinate is not None
            and self.end_byte > self.before_coordinate.source_byte_length
        ):
            raise ValueError("document edit window exceeds the prior file")
        if self.source_content_base64 is not None:
            whole = _canonical_base64(self.source_content_base64, label="document preimage")
            if self.before_coordinate is None or (
                section_digest(whole) != self.before_coordinate.source_content_digest
                or len(whole) != self.before_coordinate.source_byte_length
            ):
                raise ValueError("document preimage differs from its coordinate")
            if self.op == "replace" and whole[self.start_byte : self.end_byte] != previous:
                raise ValueError("previous subtree differs from the document preimage")
        return self


# -- changes --------------------------------------------------------------------

#: A ``create`` change's label: how the write's other changes name its Subject.
NEW_SUBJECT_LABEL_PATTERN = r"^[a-z][a-z0-9_-]{0,63}$"
NewSubjectLabel = Annotated[
    str,
    Field(
        pattern=NEW_SUBJECT_LABEL_PATTERN,
        description="Unique in this write.",
    ),
]


class CreatedSubject(_StrictWriteModel):
    """A create change of this write, by its label, in any order."""

    created: NewSubjectLabel


SubjectTarget: TypeAlias = SubjectRef | CreatedSubject
"""A change's Subject: an accepted one as kind/id, or one this write creates."""


class CreateKeyPart(_StrictWriteModel):
    """One key part of a create: a literal, or (a pair's end) a Subject."""

    predicate: str = Field(pattern=r"^[a-z][a-z0-9_]{0,63}(?:\.[a-z][a-z0-9_]{0,63})+$")
    value: SubjectKeyValue | CreatedSubject = Field(
        description="A Subject-valued part takes kind/id or {created: label}."
    )

    @field_validator("value")
    @classmethod
    def _value(cls, value: SubjectKeyValue | CreatedSubject) -> SubjectKeyValue | CreatedSubject:
        if isinstance(value, CreatedSubject):
            return value
        problem = key_value_problem(value)
        if problem is not None:
            raise ValueError(problem)
        return value


#: The shapes a create's ``key`` takes, said once for every surface's refusal.
CREATE_KEY_SHAPES = (
    'key is one value for a kind with one key (e.g. "web"), or each key field by name or '
    'predicate (e.g. {"inventory": "web", "component": "kind/id"}; a Subject this write '
    'creates is {"created": "label"}), or a list of {"predicate", "value"}; leave it out '
    "for a minted kind"
)


def _key_input(value: object) -> object:
    return value


def _key_branch(value: object) -> str | None:
    """Which key shape ``value`` is, so a refusal speaks only of that shape."""

    if isinstance(value, str | int | bool):
        return "value"
    if isinstance(value, list | tuple):
        return "parts"
    return None


def _key_shape_known(value: object) -> bool:
    """Whether ``value`` has a key's shape, so a refusal about it is about its content."""

    if value is None or isinstance(value, str | int | bool):
        return True
    return isinstance(value, list | tuple) and all(
        isinstance(item, Mapping) and set(item) == {"predicate", "value"} for item in value
    )


#: A create's key, as every surface takes it: one value, ``{field: value}`` (lowered
#: to parts before validation), or parts; a wrong shape refuses with the shapes.
CreateKey: TypeAlias = Annotated[
    Annotated[
        Annotated[SubjectKeyValue, Tag("value")]
        | Annotated[tuple[CreateKeyPart, ...], Tag("parts")],
        Discriminator(_key_branch),
    ]
    | None,
    BeforeValidator(
        _key_input,
        json_schema_input_type=SubjectKeyValue
        | dict[str, SubjectKeyValue | CreatedSubject]
        | list[CreateKeyPart]
        | None,
    ),
]


class CreateChange(_StrictWriteModel):
    """Create a Subject by kind and key, or land on its one live holder; core assigns ids."""

    op: Literal["create"] = "create"
    label: NewSubjectLabel
    subject_kind: str = Field(
        pattern=rf"^{SUBJECT_KIND_PATTERN}$", description="The kind, as orient names it."
    )
    key: CreateKey = Field(
        default=None,
        description='One value, {field: value}, or [{"predicate", "value"}]; none if minted.',
    )
    create_new: bool = Field(
        default=False,
        description="Hint kinds only: create another live holder of the key.",
    )
    expect_new: bool = Field(
        default=False,
        description="Refuse subject_exists if the key has a live holder.",
    )
    role: WriteRole | None = Field(
        default=None,
        description="The key Claims' role, when the key field permits more than one.",
    )
    evidence: WriteEvidence | None = Field(
        default=None,
        description=(
            "What the key Claims cite, as a set's evidence: a section (one this write "
            "appends: its text is the author's own words), a file, a Capture, or self, "
            "or a sequence of independent citations. Default: the write's `because`."
        ),
    )

    @model_validator(mode="before")
    @classmethod
    def _key_by_field(cls, data: object) -> object:
        """A key mapping ``{field: value}`` is its parts, each field under the kind."""

        if not isinstance(data, Mapping) or not isinstance(data.get("key"), Mapping):
            return data
        key = cast(Mapping[str, object], data["key"])
        kind = data.get("subject_kind")
        # Every other mapping names key fields, a field named ``created`` too: a
        # {created: label} handle is a key part's value, never the whole key
        # (one key value is a literal).
        if set(key) == {"predicate", "value"}:
            parts: object = [dict(key)]
        else:
            parts = [
                {
                    "predicate": name
                    if "." in name or not isinstance(kind, str)
                    else f"{kind}.{name}",
                    "value": value,
                }
                for name, value in key.items()
            ]
        return {**data, "key": parts}

    @field_validator("key", mode="wrap")
    @classmethod
    def _key_shape(cls, value: object, handler: Any) -> object:
        try:
            return handler(value)
        except ValueError:
            if _key_shape_known(value):
                raise
            raise ValueError(CREATE_KEY_SHAPES) from None


class SlotRef(_StrictWriteModel):
    """A Subject's field; value picks one of several live values."""

    subject: SubjectRef | None = Field(
        default=None,
        description="Default: the write's subject.",
    )
    field: FieldName
    value: ClaimValue | None = None


_CLAIM_ID = re.compile(r"^CLM-[0-9a-f]{32}$")


def based_on_slot(name: str) -> tuple[str, str] | None:
    """``kind/id#field`` as (Subject reference, field); ``None`` for anything else.

    The shorthand names the one live Claim of a Subject's field: the write
    planner resolves it at the write's base to that Claim's ``CLM-...`` id, so
    a stored pin never floats. The field follows the last ``#`` (no field name
    holds one); the Subject is a reference as ``set`` takes it, ``@`` optional.
    """

    subject, sep, field = name.rpartition("#")
    if not sep or not field or len(field) > 512:
        return None
    subject = cast(str, subject_reference(subject))
    if not _SUBJECT_REF.fullmatch(subject):
        return None
    return subject, field


def based_on_created_slot(name: str) -> tuple[str, str] | None:
    """``label#field`` as (create label, field); ``None`` for anything else.

    The shorthand names the Claim this same write makes in a field of the
    Subject its ``create`` change labels, before core has assigned that
    Subject's id. A label holds no ``/``, so it never reads as ``kind/id``.
    """

    label, sep, field = name.rpartition("#")
    if not sep or not field or len(field) > 512:
        return None
    if not re.fullmatch(NEW_SUBJECT_LABEL_PATTERN, label):
        return None
    return label, field


def _based_on_ids(value: tuple[str, ...] | None) -> tuple[str, ...] | None:
    """Sorted and once each: the order a list was typed in carries no meaning.

    A Claim is named by id (``CLM-...``), as ``kind/id#field``, its field's
    one live Claim (or the one this write makes there), or as ``label#field``,
    the Claim this write makes in a field of the Subject a create change
    labels. The write resolves each to an id before it is pinned.
    """

    if value is None:
        return None
    names: set[str] = set()
    for item in value:
        name = item.removeprefix("Claim:")
        if CLAIM_ANY_ID_RE.fullmatch(item):
            names.add(name)
            continue
        created = based_on_created_slot(item)
        if created is not None:
            names.add(f"{created[0]}#{created[1]}")
            continue
        slot = based_on_slot(item)
        if slot is None:
            raise ValueError(
                "based_on names Claims as kind/id#field or CLM-<12+ hex> (label#field for "
                "a Subject a create change of this write labels)"
            )
        names.add(f"{slot[0]}#{slot[1]}")
    return tuple(sorted(names, key=str.encode))


class SetChange(_StrictWriteModel):
    """Replace a single-value field; contend=true contests it instead."""

    op: Literal["set"] = "set"
    subject: SubjectTarget | None = Field(
        default=None,
        description="Default: the write's subject.",
    )
    field: FieldName
    value: ClaimValue | CreatedSubject | NoneValue
    role: WriteRole | None = Field(
        default=None,
        description="Only when the field permits more than one role.",
    )
    evidence: WriteEvidence | None = Field(
        default=None, description="Default: the write's `because` as self evidence."
    )
    contend: bool = False
    expect: ExpectedValue | None = Field(default=None, description=_EXPECT_DESCRIPTION)
    based_on: tuple[str, ...] | None = Field(default=None, exclude_if=_omit_none)
    keep_citations: bool = Field(
        default=False,
        exclude_if=lambda value: not value,
        description=(
            "Carry forward the revised live Claim's current non-self Captures "
            "(evidence/copy, excluding coordinator_self_source) alongside any new evidence."
        ),
    )

    _based_on = field_validator("based_on")(_based_on_ids)


class AddChange(_StrictWriteModel):
    """Add a value to a many-valued field."""

    op: Literal["add"] = "add"
    subject: SubjectTarget | None = Field(
        default=None,
        description="Default: the write's subject.",
    )
    field: FieldName
    value: ClaimValue | CreatedSubject | NoneValue
    role: WriteRole | None = Field(
        default=None,
        description="Only when the field permits more than one role.",
    )
    evidence: WriteEvidence | None = Field(
        default=None, description="Default: the write's `because` as self evidence."
    )
    expect_absent: bool = Field(
        default=False,
        description="Refuse value_already_present if the value is live.",
    )
    based_on: tuple[str, ...] | None = Field(default=None, exclude_if=_omit_none)

    _based_on = field_validator("based_on")(_based_on_ids)


def _with_claims_target(target: object, with_claims: bool) -> None:
    if with_claims and not (
        isinstance(target, str)
        and _SUBJECT_REF.fullmatch(target)
        and parse_claim_slot_ref(target) is None
    ):
        raise ValueError("with_claims retires a Subject's Claims, so the target is kind/id")


class RetireChange(_StrictWriteModel):
    """End a live Claim (by ID or slot) or a Subject (kind/id)."""

    op: Literal["retire"] = "retire"
    target: ClaimId | SubjectRef | SlotRef
    because: Annotated[str, NotPlaceholder] | None = Field(
        default=None,
        min_length=1,
        description="Overrides the write's because here.",
    )
    reason: WriteRetireReason = Field(
        default="was-rescinded",
        description="was-rescinded: withdrawn; was-wrong: false; superseded: obsolete form.",
    )
    expect: ExpectedValue | None = Field(default=None, description=_EXPECT_DESCRIPTION)
    with_claims: bool = Field(
        default=False,
        exclude_if=lambda value: not value,
        description="Subject target: also retire its live Claims.",
    )

    @field_validator("because")
    @classmethod
    def _because(cls, value: str | None) -> str | None:
        # It joins the change set's rationale as a retire note.
        return None if value is None else change_set_because(value)

    @model_validator(mode="after")
    def _subject_claims(self) -> RetireChange:
        _with_claims_target(self.target, self.with_claims)
        return self


#: The most live Claims one ``from_capture`` re-bind moves, as many as one write's changes.
MAX_REBIND_FROM_CAPTURE = 500


REBIND_TARGET_REPAIR = (
    "Name target or from_capture. For one Claim, pass target and citation=<12+ hex> "
    'from get(claim, detail="evidence"). For a bulk rebind, omit target and pass from_capture.'
)


class RebindChange(_StrictWriteModel):
    """Re-cite a Claim on its text now, or on a fresh Capture; the value stays."""

    # ``from_capture`` instead of ``target`` re-cites every live Claim citing that
    # Capture on the supplied evidence, at most 500. The class
    # docstring is the MCP tool text too, so this note stays out of it.
    op: Literal["rebind"] = "rebind"
    target: ClaimId | SlotRef | None = Field(default=None, exclude_if=_omit_none)
    from_capture: str | None = Field(
        default=None,
        pattern=CAPTURE_REF_PATTERN,
        exclude_if=_omit_none,
        description="Instead of target: every live Claim citing this Capture.",
    )
    citation: str | None = Field(
        default=None,
        pattern=CITATION_REF_PATTERN,
        description="Citation to replace (12+ hex); default: the Claim's one of that file "
        "or that Capture's contract.",
    )
    evidence: Annotated[
        FileEvidence | SectionEvidence | CaptureEvidence | SnapshotEvidence,
        Field(discriminator="kind"),
    ]

    @model_validator(mode="after")
    def _one_target(self) -> RebindChange:
        if (self.target is None) == (self.from_capture is None):
            raise ValueError(REBIND_TARGET_REPAIR)
        if self.from_capture is not None and self.citation is not None:
            raise ValueError(
                "a from_capture rebind replaces each Claim's citation of that Capture; "
                "leave citation out"
            )
        return self


class RepinChange(_StrictWriteModel):
    """Re-pin stale based-on Claim pins onto current upstream versions; the value stays."""

    op: Literal["repin"] = "repin"
    targets: tuple[str, ...] = Field(
        default=(),
        max_length=500,
        exclude_if=_omit_empty,
        description=(
            "Claim IDs (CLM-...), kind/id#field slots, or whole Subject refs (kind/id) to repin."
        ),
    )
    all_stale: bool = Field(
        default=False,
        description=(
            "Select all stale based-on Claims whose upstream changes are proven meaning-preserving."
        ),
    )
    from_upstream: str | None = Field(
        default=None,
        exclude_if=_omit_none,
        description="Select stale based-on dependents of this upstream Claim ID or slot.",
    )
    allow_value_changed: bool = Field(
        default=False,
        description=(
            "Allow repinning value_changed edges on explicitly named unambiguous Claim targets "
            "(never whole-Subject expansion, all_stale, or from_upstream)."
        ),
    )

    @field_validator("targets")
    @classmethod
    def _clean_targets(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        cleaned: list[str] = []
        for item in value:
            stripped = item.strip()
            if not stripped:
                raise ValueError("repin targets must be non-empty references")
            cleaned.append(stripped)
        return tuple(cleaned)

    @field_validator("from_upstream")
    @classmethod
    def _clean_from_upstream(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        if not stripped:
            raise ValueError("from_upstream must be a non-empty Claim ID or slot reference")
        return stripped

    @model_validator(mode="after")
    def _one_selector(self) -> RepinChange:
        selectors = (
            int(bool(self.targets)) + int(self.all_stale) + int(self.from_upstream is not None)
        )
        if selectors != 1:
            raise ValueError(
                "a repin change requires exactly one of targets, all_stale, or from_upstream"
            )
        if self.allow_value_changed and not self.targets:
            raise ValueError("allow_value_changed=True requires explicit unambiguous Claim targets")
        return self


class AboutChange(_StrictWriteModel):
    """Link a workspace section ``about`` Subjects: a note, never a Claim (D-R12).

    The section is named as section evidence names it: ``ref`` (a doc op of
    this write, by id) or ``file`` and ``section``. ``subjects`` are added to
    the section's note and ``unlink`` ones removed; a note left with none
    retires. Linking again moves the note to the section's current bytes. The
    writer's adapter observes the section; the daemon never reads the file.
    """

    op: Literal["about"] = "about"
    file: str = ""
    section: SectionPath = ()
    ref: str | None = Field(default=None, min_length=1, exclude_if=_omit_none)
    subjects: tuple[SubjectTarget, ...] = Field(
        default=(),
        max_length=64,
        exclude_if=_omit_empty,
        description=(
            "Subjects the section is about (kind/id or {created: label}); "
            "default: the write's subject."
        ),
    )
    unlink: tuple[SubjectRef, ...] = Field(default=(), max_length=64, exclude_if=_omit_empty)
    observation: WorkingSelectionObservation | None = Field(
        default=None,
        exclude_if=_omit_none,
        description="Filled by the client that read the section; leave it out.",
    )

    @model_serializer(mode="wrap")
    def _reference_shape(self, handler: Any) -> dict[str, Any]:
        result: dict[str, Any] = handler(self)
        if self.ref is not None:
            result.pop("file", None)
            result.pop("section", None)
        return result

    @model_validator(mode="after")
    def _section_named(self) -> AboutChange:
        if self.ref is not None:
            if {"file", "section"} & self.model_fields_set or self.observation is not None:
                raise ValueError("about ref cannot be combined with file, section or observation")
        elif not self.file or not self.section:
            raise ValueError("about names a section: ref, or file and a nonempty section")
        if {item for item in self.subjects if isinstance(item, str)} & set(self.unlink):
            raise ValueError("about cannot both link and unlink one Subject")
        if self.observation is not None:
            label = self.observation.selector.section
            if label is None or label.path != self.section:
                raise ValueError("about observation must label the named heading path")
        return self


Change = Annotated[
    CreateChange | SetChange | AddChange | RetireChange | RebindChange | RepinChange | AboutChange,
    Field(discriminator="op"),
]


# -- requests -------------------------------------------------------------------

#: The refusal of a ``because`` that cannot be the rationale of the Claims a write states.
RATIONALE_INVALID = "cruxible.claim.rationale_invalid"
#: Its repair: where reasoning longer than a rationale goes.
RATIONALE_REPAIR = (
    f"Shorten because to one line of at most {CLAIM_RATIONALE_MAX} characters, and put the "
    "longer reasoning in a Document section the Claim cites as its evidence, written in the "
    "same write: SDK evidence=w.section(FILE, heading=..., body=...); CLI --section "
    "FILE#Heading --section-body TEXT; write file or MCP a docs op with an id, then "
    "evidence {kind: section, ref: ID}."
)
#: The refusal of a change set's rationale (``because`` and its retire notes) over its limit.
RATIONALE_TOO_LONG = "cruxible.write.rationale_too_long"
#: Its repair.
RATIONALE_TOO_LONG_REPAIR = (
    f"Shorten because and any retire because to at most {CHANGE_SET_RATIONALE_MAX_LENGTH} "
    "characters together, and put the longer account in a Document section."
)
#: The typed refusals a write request model raises, each with its repair. The
#: daemon answers one as a 422 carrying the code, before any work.
WRITE_REQUEST_REFUSAL_REPAIRS: Mapping[str, str] = {
    RATIONALE_INVALID: RATIONALE_REPAIR,
    RATIONALE_TOO_LONG: RATIONALE_TOO_LONG_REPAIR,
}


def change_set_rationale(because: str, retire_notes: tuple[str, ...] = ()) -> str:
    """The change set's rationale: ``because`` trimmed, then each retire note.

    The one join the planner lowers with, so the request check measures the
    text the change set will carry.
    """

    return "\n\n".join((because.strip(), *retire_notes))


def change_set_rationale_too_long(rationale: str) -> str | None:
    """The refusal message when ``rationale`` exceeds the change set's limit."""

    if len(rationale) <= CHANGE_SET_RATIONALE_MAX_LENGTH:
        return None
    return (
        f"{RATIONALE_TOO_LONG}: because and its retire notes form the change set's "
        f"rationale, which holds at most {CHANGE_SET_RATIONALE_MAX_LENGTH} characters; "
        f"this one has {len(rationale)}. {RATIONALE_TOO_LONG_REPAIR}"
    )


def change_set_because(value: str) -> str:
    """``because`` (trimmed) is the change set's rationale: text, no NUL, within its limit."""

    if not value.strip():
        raise ValueError("because must hold text, not only whitespace")
    if "\x00" in value:
        raise ValueError("because must not contain a NUL byte")
    # Retire notes the daemon resolves can only lengthen it; it refuses those itself.
    if (message := change_set_rationale_too_long(change_set_rationale(value))) is not None:
        raise PydanticCustomError(RATIONALE_TOO_LONG, "{message}", {"message": message})
    return value


def claim_because(value: str) -> str:
    """``because`` is also the rationale of every Claim the write states."""

    problems = claim_rationale_problems(value)
    if problems:
        message = (
            f"{RATIONALE_INVALID}: because is the rationale of each Claim this write states, "
            f"so it must be one line of at most {CLAIM_RATIONALE_MAX} characters; this one "
            f"has {' and '.join(problems)}. {RATIONALE_REPAIR}"
        )
        # The text travels as context: the repair's braces are not a template.
        raise PydanticCustomError(RATIONALE_INVALID, "{message}", {"message": message})
    return change_set_because(value)


class _WriteRequestBase(_StrictWriteModel):
    because: Annotated[str, NotPlaceholder] = Field(
        min_length=1, description="Why: the change set's rationale."
    )
    dry_run: bool = Field(
        default=False,
        description="Run every check up to the commit and write nothing.",
    )
    accept: WriteAccept = Field(
        default="if_allowed",
        description="if_allowed: accept in this call when policy lets you; never: only propose.",
    )
    at: AcceptedCoordinate | str | None = Field(
        default=None,
        description=(
            "The coordinate you read at (a git oid or a unique 12+ hex prefix). A "
            "set refuses if its slot changed since; default: the current head."
        ),
    )
    surface: ReadSurface = "mcp"
    full_coordinate: bool = False
    full_ids: bool = Field(default=False, exclude_if=lambda value: not value)

    @field_validator("at")
    @classmethod
    def _at(cls, value: AcceptedCoordinate | str | None) -> AcceptedCoordinate | str | None:
        if isinstance(value, str) and not _GIT_OID.fullmatch(value):
            raise ValueError("at must be an accepted coordinate or a lowercase hex git oid")
        return value


class SetRequest(_WriteRequestBase):
    tag: Literal["playbill-set-request-v1"] = "playbill-set-request-v1"
    subject: SubjectRef
    field: FieldName
    value: WriteValue
    role: WriteRole | None = None
    evidence: WriteEvidence | None = None
    contend: bool = False
    expect: ExpectedValue | None = Field(default=None, description=_EXPECT_DESCRIPTION)
    based_on: tuple[str, ...] | None = Field(default=None, exclude_if=_omit_none)
    keep_citations: bool = Field(
        default=False,
        exclude_if=lambda value: not value,
        description=(
            "Carry forward the revised live Claim's current non-self Captures "
            "(evidence/copy, excluding coordinator_self_source) alongside any new evidence."
        ),
    )
    sources: tuple[WriteSourceRegistration, ...] = Field(
        default=(),
        max_length=500,
        exclude_if=_omit_empty,
        description="Governed Sources to register or reuse atomically with this write.",
    )

    _based_on = field_validator("based_on")(_based_on_ids)

    @model_validator(mode="after")
    def _because_states_a_claim(self) -> SetRequest:
        claim_because(self.because)
        return self

    def change(self) -> SetChange:
        return SetChange(
            subject=self.subject,
            field=self.field,
            value=self.value,
            role=self.role,
            evidence=self.evidence,
            contend=self.contend,
            expect=self.expect,
            based_on=self.based_on,
            keep_citations=self.keep_citations,
        )


#: ``Kind:name``, a definition's qualified identity (``Claim:CLM-...`` is a Claim id).
_DEFINITION_TARGET = re.compile(r"^([A-Z][A-Za-z]*):(\S+)$")


def _refuse_definition_target(value: object) -> object:
    """A definition is not a value: say how it does retire."""

    match = _DEFINITION_TARGET.match(value) if isinstance(value, str) else None
    if (
        match is None
        or match.group(1) == "Claim"
        or (isinstance(value, str) and parse_claim_slot_ref(value) is not None)
    ):
        return value
    kind = match.group(1)
    if kind in {"ClaimType", "SubjectKind"}:
        how = (
            f"a {kind} retires through the vocabulary file: mark its entry `retired: true`, "
            "then cruxible vocabulary plan and apply"
        )
    else:
        how = (
            "a definition retires through a governed write: pass its definition input with "
            '"retire": true in definitions (or via cx.tx(...))'
        )
    raise PydanticCustomError(
        "retire_target_is_definition",
        "{target} is a definition; retire ends a Claim (CLM-...) or a Subject (kind/id), and {how}",
        {"target": value, "how": how},
    )


class RetireRequest(_WriteRequestBase):
    tag: Literal["playbill-retire-request-v1"] = "playbill-retire-request-v1"
    target: Annotated[ClaimId | SubjectRef | SlotRef, BeforeValidator(_refuse_definition_target)]
    reason: WriteRetireReason = "was-rescinded"
    expect: ExpectedValue | None = Field(default=None, description=_EXPECT_DESCRIPTION)
    with_claims: bool = Field(default=False, exclude_if=lambda value: not value)

    @model_validator(mode="after")
    def _subject_claims(self) -> RetireRequest:
        _with_claims_target(self.target, self.with_claims)
        # A retire states no Claim: because is only the change set's rationale.
        change_set_because(self.because)
        return self

    def change(self) -> RetireChange:
        return RetireChange(
            target=self.target,
            reason=self.reason,
            expect=self.expect,
            with_claims=self.with_claims,
        )


WriteDefinitionInput: TypeAlias = Annotated[
    ClaimInput
    | ClaimTypeInput
    | ClaimTypeSuccessionInput
    | ClaimRetirementInput
    | SubjectInput
    | SubjectSuccessionInput
    | SubjectKindInput
    | ApprovalPolicyInput
    | ProcedureRuntimePolicyInput
    | ContractInput
    | CapabilityInput
    | CaptureContractInput
    | QueryDefinitionInput
    | ProviderCodeInput
    | ProcedureInput
    | LineInput
    | ProcedureMandateInput
    | TriggerInput
    | RunbookInput
    | SourceInput,
    Field(discriminator="kind"),
    BeforeValidator(_authored_procedure_input_shape),
]


class WriteRequest(_WriteRequestBase):
    tag: Literal["playbill-write-request-v1"] = "playbill-write-request-v1"
    subject: SubjectRef | None = Field(
        default=None,
        description=(
            "The Subject every change that names none is about; a change's own "
            "subject overrides it."
        ),
    )
    definitions: tuple[WriteDefinitionInput, ...] = Field(
        default=(),
        max_length=500,
        exclude_if=_omit_empty,
        description=(
            "Schema and automation definitions (SubjectKind, ClaimType, Procedure, "
            "Line, ProcedureMandate, Trigger, etc.) authored atomically before value "
            "changes in the same proposal."
        ),
    )
    changes: tuple[Change, ...] = Field(default=(), max_length=500)
    docs: tuple[DocOp | DocEditObservation, ...] = Field(default=(), max_length=500)
    sources: tuple[WriteSourceRegistration, ...] = Field(
        default=(),
        max_length=500,
        exclude_if=_omit_empty,
        description="Governed Sources to register or reuse atomically with this write.",
    )
    doc_confirmations: tuple[Annotated[str, Field(pattern=r"^DCE-[0-9a-f]{32}$")], ...] = Field(
        default=(),
        max_length=500,
        exclude_if=_omit_empty,
        description="Writer-side acknowledgement of edits whose local file CAS succeeded.",
    )
    workspace_observation: dict[str, Any] | None = Field(
        default=None,
        exclude_if=_omit_none,
        description=(
            "Client-side workspace citation observation (playbill-next-workspace-observation-v1) "
            "used to verify affected workspace citations for repin changes in this write."
        ),
    )
    authoring_origins: dict[
        str, dict[str, Literal["explicit", "defaulted", "inferred", "inherited"]]
    ] = Field(
        default_factory=dict,
        exclude_if=_omit_empty,
        description=(
            "Optional per-member per-field authoring origin attribution keyed by canonical "
            "artifact path, persisted candidate-bound for proposal review."
        ),
    )

    @field_validator("authoring_origins")
    @classmethod
    def _authoring_origins_bounds(
        cls,
        value: dict[str, dict[str, Literal["explicit", "defaulted", "inferred", "inherited"]]],
    ) -> dict[str, dict[str, Literal["explicit", "defaulted", "inferred", "inherited"]]]:
        if len(value) > 500:
            raise ValueError("authoring_origins supports at most 500 member paths")
        for path, fields in value.items():
            if not path or len(path) > 512:
                raise ValueError("authoring_origins member path must be 1..512 characters")
            if len(fields) > 128:
                raise ValueError(
                    f"authoring_origins[{path!r}] supports at most 128 attributed fields"
                )
        return value

    @model_validator(mode="after")
    def _nonempty(self) -> WriteRequest:
        if self.doc_confirmations:
            if self.definitions or self.changes or self.docs or self.sources or self.dry_run:
                raise ValueError("document confirmations cannot accompany edits or a dry run")
        elif not self.definitions and not self.changes and not self.docs and not self.sources:
            raise ValueError(
                "write requires at least one definition, change, document, or source operation"
            )
        # Every change but a retire or an about link states a Claim on because.
        if any(not isinstance(change, RetireChange | AboutChange) for change in self.changes):
            claim_because(self.because)
        else:
            change_set_because(self.because)
        return self

    @model_serializer(mode="wrap")
    def _preserve_docs_presence(self, handler: Any) -> dict[str, object]:
        payload = cast(dict[str, object], handler(self))
        if "docs" not in self.model_fields_set:
            payload.pop("docs", None)
        return payload


def as_write_request(
    request: SetRequest | RetireRequest | WriteRequest,
) -> WriteRequest:
    """Every write is a batch; ``set`` and ``retire`` are batches of one."""

    if isinstance(request, WriteRequest):
        return request
    common = request.model_dump(
        include={"because", "dry_run", "accept", "at", "surface", "full_coordinate", "full_ids"}
    )
    common["at"] = request.at
    sources = request.sources if isinstance(request, SetRequest) else ()
    return WriteRequest(changes=(request.change(),), sources=sources, **common)


# -- outcome --------------------------------------------------------------------


class ChangeOutcome(_StrictWriteModel):
    """What one change did, or would do."""

    op: WriteOp
    subject: str | None = Field(default=None, exclude_if=_omit_none)
    # A create: whether it made the Subject or landed on the live one holding its key.
    resolved: Literal["created", "existing"] | None = Field(default=None, exclude_if=_omit_none)
    field: str | None = Field(default=None, exclude_if=_omit_none)
    predicate: str | None = Field(default=None, exclude_if=_omit_none)
    # The slot's value before and after, as a summary shows it: a long string is
    # a TruncatedText preview: before names the read of the value it replaced;
    # after is the value this write sent.
    before: ShownValue = None
    after: ShownValue = None
    claim: str | None = Field(
        default=None,
        exclude_if=_omit_none,
        description="The Claim this change writes, revises or retires.",
    )
    revises: str | None = Field(default=None, exclude_if=_omit_none)
    retired: tuple[str, ...] = Field(
        default=(),
        exclude_if=_omit_empty,
        description="Dependent Claims retired with this one.",
    )
    contenders_created: tuple[str, ...] = Field(
        default=(),
        exclude_if=_omit_empty,
        description="Live Claims this one now contends with in a single-value slot.",
    )
    already_live: bool = Field(
        default=False,
        exclude_if=lambda value: value is False,
        description="The value was already live as `claim`: nothing was submitted for it.",
    )
    verdict: str | None = Field(
        default=None,
        exclude_if=_omit_none,
        description=(
            "The written Claim's verdict: at the accepted coordinate once accepted, "
            "otherwise as the candidate evaluation found it."
        ),
    )
    capture: str | None = Field(
        default=None,
        exclude_if=_omit_none,
        description="The Capture cited as evidence, as its handle CAP-<12 hex>.",
    )
    note: str | None = Field(
        default=None,
        exclude_if=_omit_none,
        description="An about change: the section's note (NOTE-…).",
    )
    file: str | None = Field(default=None, exclude_if=_omit_none)
    section: SectionPath | None = Field(default=None, exclude_if=_omit_none)
    about: tuple[str, ...] | None = Field(
        default=None,
        exclude_if=_omit_none,
        description="An about change: the Subjects the note links after it ([] = retired).",
    )
    role: WriteRole | None = Field(
        default=None, exclude_if=_omit_none, description="The role the write named."
    )
    based_on: tuple[str, ...] = Field(
        default=(), exclude_if=_omit_empty, description="Claims the value rests on, by ID."
    )


class WriteProposalRef(_StrictWriteModel):
    proposal_id: str
    state: str


class ApprovalNeeded(_StrictWriteModel):
    """Why the write stops short of accepted state, and the exact next call."""

    reason: ApprovalReason
    minimum_approvals: int = Field(ge=0)
    eligible_approvers: tuple[str, ...] = ()
    approve: str | None = Field(
        default=None,
        exclude_if=_omit_none,
        description="The approve call for one of the eligible approvers, on your surface.",
    )
    activate: str = Field(description="The call that accepts it once approved.")


class VerdictNotSupportedWarning(_StrictWriteModel):
    """The written Claim's verdict is not ``supported``; the write still lands.

    For example ``uncovered``, because the ClaimType's evidence policy does not
    admit the evidence given (R05). ``repair`` is the write again with admitted
    evidence, and becomes the outcome's ``next``.
    """

    code: Annotated[Literal["cruxible.write.verdict_not_supported"], CurrentCode] = (
        "cruxible.write.verdict_not_supported"
    )
    change: int
    claim: str | None = Field(default=None, exclude_if=_omit_none)
    verdict: str
    message: str
    admitted_contracts: tuple[str, ...] = Field(default=(), exclude_if=_omit_empty)
    used_contract: str | None = Field(default=None, exclude_if=_omit_none)
    repair: str | None = Field(default=None, exclude_if=_omit_none)


class NewerCaptureNotCitableWarning(_StrictWriteModel):
    """Contract evidence cited an older Capture: the newest cannot back a Claim.

    ``capture`` is that newest Capture. It is not committed as exact bytes, so no
    Claim can map a source span onto it; the write cited the change's
    ``capture`` instead.
    """

    code: Annotated[Literal["cruxible.write.newer_capture_not_citable"], CurrentCode] = (
        "cruxible.write.newer_capture_not_citable"
    )
    change: int
    capture: str = Field(
        pattern=CAPTURE_HANDLE_PATTERN,
        description="The newest Capture, which no Claim can cite, as its handle CAP-<12 hex>.",
    )
    message: str
    repair: str | None = Field(default=None, exclude_if=_omit_none)


MAX_RETAINED_CITATION_WARNINGS = 5


class CitationsRetainedWarning(_StrictWriteModel):
    """A same-value write added evidence while keeping earlier citations on the Claim.

    Same-value restatements accumulate evidence instead of replacing earlier
    citations. ``retained_citations`` lists the 12-hex IDs of the predecessor
    citations still attached alongside the new evidence; ``repair`` names the
    ``rebind`` call that replaces a retained citation instead of accumulating.
    """

    code: Annotated[Literal["cruxible.write.citations_retained"], CurrentCode] = (
        "cruxible.write.citations_retained"
    )
    change: int
    claim: str = Field(description="The Claim whose earlier citations were kept.")
    retained_citations: tuple[Annotated[str, Field(pattern=CITATION_REF_PATTERN)], ...] = Field(
        min_length=1,
        description="12-hex IDs of predecessor citations retained alongside the new evidence.",
    )
    message: str
    repair: str = Field(
        min_length=1,
        description="The rebind call to replace a retained citation instead of accumulating.",
    )


if TYPE_CHECKING:
    from cruxible_client.contracts.procedures.line_specs import LineSpec

    WriteWarning: TypeAlias = (
        VerdictNotSupportedWarning | NewerCaptureNotCitableWarning | CitationsRetainedWarning
    )
else:
    WriteWarning = code_told_union(
        "code",
        (
            (VerdictNotSupportedWarning, "cruxible.write.verdict_not_supported"),
            (NewerCaptureNotCitableWarning, "cruxible.write.newer_capture_not_citable"),
            (CitationsRetainedWarning, "cruxible.write.citations_retained"),
        ),
    )
"""Something the write did that the writer did not ask for, said plainly."""


class WriteRefusal(_StrictWriteModel):
    code: str
    message: str
    change: int | None = Field(
        default=None,
        exclude_if=_omit_none,
        description="Index of the change in `changes` that refused.",
    )
    field_path: str | None = Field(default=None, exclude_if=_omit_none)
    candidates: tuple[str, ...] = Field(default=(), exclude_if=_omit_empty)
    repair: str | None = Field(default=None, exclude_if=_omit_none)


class DocOutcome(_StrictWriteModel):
    """The client's section result; citing-Claim reports are deferred."""

    file: str | None = Field(default=None, min_length=1)
    source_id: str | None = None
    section: SectionPath
    before_digest: str | None = Field(default=None, pattern=CAPTURE_DIGEST_PATTERN)
    after_digest: str = Field(pattern=CAPTURE_DIGEST_PATTERN)
    written: bool = False
    confirmation: str | None = Field(
        default=None,
        pattern=r"^DCE-[0-9a-f]{32}$",
        exclude_if=_omit_none,
        description="Pending edit to confirm only after the local file write succeeds.",
    )
    refusal: WriteRefusal | None = None
    next: str | None = None


class CataloguedFile(_StrictWriteModel):
    """A workspace file this write cited and catalogued, as ``files add`` would."""

    file: str = Field(min_length=1, description="Its path from the workspace root.")
    name: str = Field(min_length=1, description="The catalog name it was added under.")
    written: bool = Field(description="False on a dry run: it would be catalogued.")


class DocConfirmationOutcome(_StrictWriteModel):
    """One landed edit's history confirmation; no refusal means it was recorded."""

    confirmation: str
    refusal: WriteRefusal | None = Field(default=None, exclude_if=_omit_none)


DOCS_ONLY_HINT = (
    "No Claim cites this text. If it records a belief or decision, add a Claim citing "
    "the section; to keep it as a note about Subjects, link it with an about change "
    "(cruxible note); a draft stays prose."
)


class PreviewLinePins(_StrictWriteModel):
    """Only the procedure and provider references resolved during preflight."""

    procedure_digest: str
    bindings: dict[str, str]

    @staticmethod
    def binding_refs(line: LineSpec) -> dict[str, str]:
        return {
            slot: f"{binding.build.target.name}#{binding.operation}"
            for slot, binding in sorted(line.bindings.items())
        }


class PipelinePreviewPins(_StrictWriteModel):
    """Changed pipeline pins only. Omitted definitions keep their existing pins."""

    lines: dict[str, PreviewLinePins]
    definition_digests: dict[str, str]


class WriteOutcome(_StrictWriteModel):
    """The answer to ``set``, ``retire`` and ``write``: an outcome, not a record."""

    tag: Literal["playbill-write-outcome-v1"] = "playbill-write-outcome-v1"
    status: WriteStatus
    pipeline_preview: PipelinePreviewPins | None = Field(default=None, exclude_if=_omit_none)
    changes: tuple[ChangeOutcome, ...] = ()
    definitions_applied: int | None = Field(
        default=None,
        ge=1,
        exclude_if=_omit_none,
        description="Number of definition members lowered atomically with this write.",
    )
    docs: tuple[DocOutcome, ...] = Field(default=(), exclude_if=_omit_empty)
    catalogued: tuple[CataloguedFile, ...] = Field(default=(), exclude_if=_omit_empty)
    doc_confirmations: tuple[DocConfirmationOutcome, ...] = Field(
        default=(), exclude_if=_omit_empty
    )
    hint: str | None = Field(default=None, exclude_if=_omit_none)
    subjects_added: tuple[str, ...] = Field(
        default=(),
        exclude_if=_omit_empty,
        description=(
            "The Subjects this write creates, by the id core assigned. A minted id (or a "
            "further hint holder's) is assigned when the write is submitted, so a dry run "
            "leaves it out."
        ),
    )
    proposal: WriteProposalRef | None = Field(default=None, exclude_if=_omit_none)
    coordinate: GetCoordinate = Field(
        description=(
            "Accepted: the new generation. Otherwise the head this write was checked "
            "against; pass it back as `at` to pin a later write to it."
        )
    )
    base: GetCoordinate | None = Field(
        default=None,
        exclude_if=_omit_none,
        description="Accepted only: the head the write was checked against.",
    )
    accepted_coordinate: AcceptedCoordinate | None = Field(
        default=None,
        exclude_if=_omit_none,
        description="The full accepted coordinate, when the request asked for it.",
    )
    approval: ApprovalNeeded | None = Field(default=None, exclude_if=_omit_none)
    blast_radius: BlastRadius | None = Field(
        default=None,
        exclude_if=_omit_none,
        description=(
            "Bounded transitive downstream Claims pinned to any Claim this write revises, "
            "retires, or contends with."
        ),
    )
    warnings: tuple[WriteWarning, ...] = Field(default=(), exclude_if=_omit_empty)
    retained_citations_omitted: int | None = Field(
        default=None,
        ge=1,
        exclude_if=_omit_none,
        description=(
            "Count of additional cruxible.write.citations_retained warnings omitted "
            "after the first 5."
        ),
    )
    refusal: WriteRefusal | None = Field(default=None, exclude_if=_omit_none)
    frontier: DiagnosticFrontier | None = Field(
        default=None,
        exclude_if=_omit_none,
        description="Structured preflight diagnostics when a definition write refuses.",
    )
    lint: ClaimTypeProposalLint | None = Field(
        default=None,
        exclude_if=_omit_none,
        description="Advisory vocabulary lint warnings for authored ClaimTypes and SubjectKinds.",
    )
    kit_warnings: tuple[str, ...] = Field(
        default=(),
        exclude_if=_omit_empty,
        description=(
            "Advisory warnings when a write retires a definition bundled by an installed kit."
        ),
    )
    required_workspace_sources: tuple[str, ...] = Field(
        default=(),
        exclude_if=_omit_empty,
        description=(
            "Workspace source IDs that must be observed and supplied in workspace_observation "
            "when this write includes repin changes affecting workspace-cited Claims."
        ),
    )
    next: str | None = Field(default=None, exclude_if=_omit_none)
    # Display only, never serialized: the workspace catalog's file names to their
    # paths, as the client's workspace write read it, so text names a note's or
    # an edited section's file by path. JSON keeps the stored names.
    _file_paths: Mapping[str, str] | None = PrivateAttr(default=None)

    @property
    def refused(self) -> bool:
        return self.status in ("refused", "would_refuse")

    @property
    def file_paths(self) -> Mapping[str, str] | None:
        """The catalog name -> workspace path map text reads, when a workspace write set it."""

        return self._file_paths

    def with_file_paths(self, file_paths: Mapping[str, str]) -> WriteOutcome:
        """This outcome, its text naming catalogued files by these paths (fields unchanged)."""

        shown = self.model_copy()
        shown._file_paths = file_paths
        return shown

    def __str__(self) -> str:
        """The outcome as ``cruxible write`` prints it; ``repr()`` is its first line."""

        from cruxible_client.contracts.text_display import render_write_outcome

        return render_write_outcome(self)

    def __repr__(self) -> str:
        """The first line of what the CLI prints (S1); ``model_dump()`` is the model."""

        from cruxible_client.contracts.text_display import one_line_repr

        return one_line_repr(self)


__all__ = [
    "DocConfirmationOutcome",
    "AboutChange",
    "AppendSection",
    "DocEditObservation",
    "DocOp",
    "DocOutcome",
    "ReplaceSection",
    "SectionEvidence",
    "SectionPath",
    "SnapshotEvidence",
    "WriteSourceRegistration",
    "ApprovalNeeded",
    "ApprovalReason",
    "CaptureEvidence",
    "CataloguedFile",
    "Change",
    "ChangeOutcome",
    "CitationsRetainedWarning",
    "ContractEvidence",
    "CreateChange",
    "CreateKeyPart",
    "CreatedSubject",
    "CreateKey",
    "CREATE_KEY_SHAPES",
    "NEW_SUBJECT_LABEL_PATTERN",
    "NewSubjectLabel",
    "ClaimId",
    "ClaimScalar",
    "ClaimValue",
    "Evidence",
    "ExpectedValue",
    "FieldName",
    "FILE_EVIDENCE_MAX_BYTES",
    "FILE_EVIDENCE_MAX_LINES",
    "FileEvidence",
    "NewerCaptureNotCitableWarning",
    "NoneValue",
    "RetireRequest",
    "SetRequest",
    "WriteRequest",
    "MAX_REBIND_FROM_CAPTURE",
    "MAX_WRITE_EVIDENCE_ITEMS",
    "RebindChange",
    "RepinChange",
    "RetireChange",
    "SelfEvidence",
    "SetChange",
    "AddChange",
    "SlotRef",
    "SubjectRef",
    "SubjectTarget",
    "canonical_subject_ref",
    "subject_reference",
    "VerdictNotSupportedWarning",
    "WriteAccept",
    "WriteEvidence",
    "write_accept",
    "WriteOp",
    "WriteOutcome",
    "WriteProposalRef",
    "WriteRefusal",
    "WriteRetireReason",
    "WriteRole",
    "WriteStatus",
    "WriteValue",
    "as_write_request",
    "based_on_created_slot",
    "based_on_slot",
    "capture_handle",
]
