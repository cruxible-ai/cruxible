"""Typing base classes and option TypedDicts shared by generated ``world.pyi`` stubs.

Type checkers (``mypy``, ``pyright``) load the companion ``world_stub_bases.pyi``
stub for this module. Exporting the same option ``TypedDict`` definitions,
type aliases, and runtime classes here ensures runtime inspection (e.g.
``from cruxible_client.authoring.world_stub_bases import EditSetOpts, WriteOutcome``)
matches what ``.cruxible/world.pyi`` imports instead of raising ``ImportError``.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Literal, TypeAlias, TypedDict

from cruxible_client.authoring.sdk import ClaimView
from cruxible_client.authoring.sdk_types import ClaimRef, ClaimTypeRef, LiteralValue, SubjectRef
from cruxible_client.authoring.section_evidence import AuthoredSection
from cruxible_client.authoring.world import (
    WorldDraftPin,
    WorldNewSubject,
    WorldNote,
    WorldSubjectEdit,
)
from cruxible_client.contracts.write import Evidence, WriteAccept, WriteOutcome, WriteRole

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


class SetOpts(EditSetOpts, RunOpts, total=False):
    pass


class AddOpts(EditAddOpts, RunOpts, total=False):
    pass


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


class ClaimTypeBase(ClaimTypeRef):
    pass


class SubjectBase(SubjectRef):
    pass


class EditBase(WorldSubjectEdit):
    pass


class NewBase(WorldNewSubject):
    pass


class QueryBase:
    pass


class KindBase:
    pass


class WorldBase:
    pass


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
