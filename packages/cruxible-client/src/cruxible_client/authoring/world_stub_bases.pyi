from collections.abc import Iterator, Sequence
from typing import Literal, Self, TypeAlias, TypedDict, Unpack, overload

from cruxible_client.authoring.compact_query import QueryResult
from cruxible_client.authoring.pipeline import PipelineTarget
from cruxible_client.authoring.sdk import ClaimView as ClaimView
from cruxible_client.authoring.sdk_types import (
    Cardinality,
    ClaimRef,
    ClaimRole,
    ReferentSensitivity,
    SubjectRef,
)
from cruxible_client.authoring.sdk_types import (
    ClaimTypeRef as ClaimTypeRef,
)
from cruxible_client.authoring.sdk_types import (
    LiteralValue as LiteralValue,
)
from cruxible_client.authoring.section_evidence import AuthoredSection
from cruxible_client.authoring.world import (
    KindNamespace,
    Names,
    WorldClaimType,
    WorldNewSubject,
    WorldNote,
    WorldSubjectEdit,
    WorldWritable,
)
from cruxible_client.authoring.world import (
    WorldDraftPin as WorldDraftPin,
)
from cruxible_client.contracts.claim_types import ClaimTypeMemberDescription
from cruxible_client.contracts.compact_query import QueryRequest
from cruxible_client.contracts.projection import AcceptedCoordinate
from cruxible_client.contracts.shapes import FieldType
from cruxible_client.contracts.write import (
    Evidence,
    WriteAccept,
    WriteRetireReason,
)
from cruxible_client.contracts.write import (
    WriteOutcome as WriteOutcome,
)
from cruxible_client.contracts.write import (
    WriteRole as WriteRole,
)

Ev: TypeAlias = Evidence | AuthoredSection | Sequence[Evidence | AuthoredSection] | None
BasedOn: TypeAlias = (
    str
    | ClaimRef
    | ClaimView
    | WorldDraftPin
    | Sequence[str | ClaimRef | ClaimView | WorldDraftPin]
    | None
)
SubjVal: TypeAlias = str | SubjectRef | WorldNewSubject | WorldSubjectEdit
SubjMany: TypeAlias = SubjVal | Sequence[SubjVal]
SubjFilter: TypeAlias = str | SubjectRef | WorldSubjectEdit
SubjLookup: TypeAlias = str | SubjectRef | WorldSubjectEdit
BaseSel: TypeAlias = Literal["last_changed", "subject_id"]

class NewOpts(TypedDict, total=False):
    evidence: Ev
    role: WriteRole | None
    based_on: BasedOn

class EditSetOpts(NewOpts, total=False):
    contend: bool

class EditAddOpts(NewOpts, total=False):
    expect_absent: bool

class RunOpts(TypedDict, total=False):
    dry_run: bool
    accept: WriteAccept

class SetOpts(EditSetOpts, RunOpts, total=False): ...
class AddOpts(EditAddOpts, RunOpts, total=False): ...

class ClaimTypeBase(ClaimTypeRef):
    address: str
    coordinate: AcceptedCoordinate
    predicate: str
    value_type: FieldType
    cardinality: Cardinality
    allowed_subject_kinds: tuple[str, ...]
    permitted_roles: tuple[ClaimRole, ...]
    referent_sensitivity: ReferentSensitivity
    members: tuple[str, ...]
    description: str | None
    member_descriptions: tuple[ClaimTypeMemberDescription, ...]
    default_role: ClaimRole | None
    evidence_requirement: Literal["none", "self", "captured"]
    revision_evidence: Literal["replace", "accumulate"]
    def __call__(self, value: object) -> LiteralValue: ...

class SubjectBase(SubjectRef):
    address: str
    coordinate: AcceptedCoordinate
    subject_kind: str
    subject_id: str
    claims: tuple[ClaimView, ...]
    def explain(self) -> object: ...
    def __getitem__(self, predicate: str | ClaimTypeRef) -> tuple[ClaimView, ...]: ...
    def set(self, /, *, because: str, **f: Unpack[SetOpts]) -> WriteOutcome: ...
    def add(self, /, *, because: str, **f: Unpack[AddOpts]) -> WriteOutcome: ...
    def retire(
        self,
        field: str | ClaimTypeRef,
        /,
        *,
        because: str,
        reason: WriteRetireReason = ...,
        dry_run: bool = ...,
        accept: WriteAccept = ...,
    ) -> WriteOutcome: ...

class EditBase(WorldSubjectEdit):
    def set(self, /, **f: Unpack[EditSetOpts]) -> Self: ...  # type: ignore[override]
    def add(self, /, **f: Unpack[EditAddOpts]) -> Self: ...  # type: ignore[override]
    def retire(
        self,
        field: str | ClaimTypeRef,
        /,
        *,
        reason: WriteRetireReason = ...,
    ) -> Self: ...
    def write(
        self,
        *,
        because: str,
        dry_run: bool = ...,
        accept: WriteAccept = ...,
    ) -> WriteOutcome: ...

class NewBase(WorldNewSubject):
    def set(self, /, **f: Unpack[NewOpts]) -> Self: ...  # type: ignore[override]
    def add(self, /, **f: Unpack[NewOpts]) -> Self: ...  # type: ignore[override]
    def write(
        self,
        *,
        because: str,
        dry_run: bool = ...,
        accept: WriteAccept = ...,
    ) -> WriteOutcome: ...

class QueryBase:
    def order_by(self, *fields: str) -> Self: ...
    def limit(self, count: int) -> Self: ...
    def request(self) -> QueryRequest: ...
    def run(self) -> QueryResult: ...
    def __iter__(self) -> Iterator[dict[str, object]]: ...

class KindBase:
    subject_kind: str
    subject_ids: tuple[str, ...]
    def emit(
        self,
        *,
        fields: Sequence[str] | Mapping[str, str],
        create: Literal["never", "if_absent"] = ...,
        role: Literal["normative", "observation", "environment_binding", "derivation"] | None = ...,
        replaces: Sequence[
            Literal["normative", "observation", "environment_binding", "derivation"]
        ]
        | None = ...,
        key: Mapping[str, str] | None = ...,
        records: str | None = ...,
    ) -> PipelineTarget: ...
    def __contains__(self, subject_id: object) -> bool: ...
    def __len__(self) -> int: ...

class BaseWhere(TypedDict, total=False):
    subject_id: SubjFilter | None
    subject_id__ne: SubjFilter | None
    subject_id__lt: SubjFilter | None
    subject_id__lte: SubjFilter | None
    subject_id__gt: SubjFilter | None
    subject_id__gte: SubjFilter | None
    subject_id__in: Sequence[SubjFilter] | None
    subject_id__contains: str | None
    last_changed: int | None
    last_changed__ne: int | None
    last_changed__lt: int | None
    last_changed__lte: int | None
    last_changed__gt: int | None
    last_changed__gte: int | None
    last_changed__in: Sequence[int] | None

class WorldBase:
    coordinate: AcceptedCoordinate
    kinds: Names
    predicates: Names
    unstructured_predicates: tuple[str, ...]
    def describe(self) -> str: ...
    def claim_type(self, predicate: str) -> WorldClaimType: ...
    def kind(self, subject_kind: str) -> KindNamespace: ...
    def stub(self) -> str: ...
    def prefetch(
        self,
        *,
        subjects: Sequence[str | SubjectRef | WorldSubjectEdit],
        predicates: Sequence[str | ClaimTypeRef] = (),
        page_size: int = 128,
        max_claims: int = 4096,
    ) -> tuple[ClaimView, ...]: ...
    def write(
        self,
        *items: WorldWritable,
        because: str,
        dry_run: bool = ...,
        accept: WriteAccept = ...,
    ) -> WriteOutcome: ...
    def section(
        self,
        file: str,
        heading_path: tuple[str, ...] | None = ...,
        *,
        text: str | None = ...,
        heading: str | None = ...,
        body: str = ...,
        under: str | tuple[str, ...] | None = ...,
        replace: bool = ...,
        expect: str | None = ...,
    ) -> AuthoredSection: ...
    @overload
    def note(
        self,
        file: str,
        *,
        text: str,
        about: Sequence[str | SubjectRef | WorldNewSubject | WorldSubjectEdit],
        because: str,
        under: str | tuple[str, ...] | None = ...,
        heading: str | None = ...,
        dry_run: bool = ...,
        accept: WriteAccept = ...,
    ) -> WriteOutcome: ...
    @overload
    def note(
        self,
        file: str,
        *,
        text: str,
        about: Sequence[str | SubjectRef | WorldNewSubject | WorldSubjectEdit],
        because: None = None,
        under: str | tuple[str, ...] | None = ...,
        heading: str | None = ...,
    ) -> WorldNote: ...

__all__ = [
    "AddOpts",
    "BaseSel",
    "BaseWhere",
    "BasedOn",
    "ClaimTypeBase",
    "ClaimTypeRef",
    "ClaimView",
    "EditAddOpts",
    "EditBase",
    "EditSetOpts",
    "Ev",
    "KindBase",
    "LiteralValue",
    "NewBase",
    "NewOpts",
    "QueryBase",
    "RunOpts",
    "SetOpts",
    "SubjFilter",
    "SubjLookup",
    "SubjMany",
    "SubjVal",
    "SubjectBase",
    "WorldBase",
    "WorldDraftPin",
    "WorldNote",
    "WriteOutcome",
    "WriteRole",
]
