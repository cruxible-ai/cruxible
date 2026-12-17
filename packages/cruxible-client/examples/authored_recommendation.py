"""Author a recommendation once; derive Claims, retained input, and prose.

Application vocabulary example, not a generic SDK record API. The caller supplies
accepted typed Subject/ClaimType refs for two string-valued normative predicates
and stages changes into an atomic ``Tx`` (``with cx.tx(because=...) as tx:``).
The vocabulary must admit authored recommendations under its explicit evidence
policy. Acceptance records the recommendation; it does not adopt the policy.

To revise, supply the previous typed record and only changed fields are staged.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from typing import Literal

from cruxible_client import Tx
from cruxible_client.advanced import SubjectRef
from cruxible_client.authoring.sdk import ClaimView
from cruxible_client.authoring.sdk_types import ClaimTypeRef
from cruxible_client.contracts.write import SelfEvidence, SetChange

Field = Literal["rule", "rationale"]
FIELDS: tuple[Field, ...] = ("rule", "rationale")


@dataclass(frozen=True)
class Recommendation:
    rule: str
    rationale: str

    def __post_init__(self) -> None:
        if any(not isinstance(value, str) or not value.strip() for value in asdict(self).values()):
            raise ValueError("Recommendation rule and rationale must be nonempty strings")


def stage(
    tx: Tx,
    subject: SubjectRef,
    fields: Mapping[Field, ClaimTypeRef],
    record: Recommendation,
    *,
    previous: Recommendation | None = None,
) -> tuple[SetChange, ...]:
    """Stage creation or changed fields onto an atomic ``Tx``."""
    if set(fields) != set(FIELDS):
        raise ValueError("Supply exactly the rule and rationale ClaimTypes")
    changed = tuple(
        name
        for name in FIELDS
        if previous is None or getattr(record, name) != getattr(previous, name)
    )
    if not changed:
        raise ValueError("Recommendation is unchanged; no submission is needed")
    if len({ref.address for ref in fields.values()}) != len(FIELDS):
        raise ValueError("Each field needs a distinct ClaimType")
    source = json.dumps(
        {"kind": "authored-recommendation", "subject": subject.address, **asdict(record)},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    staged: list[SetChange] = []
    for name in changed:
        change = SetChange(
            subject=subject.address,
            field=fields[name].address,
            value=getattr(record, name),
            role="normative",
            evidence=SelfEvidence(self=source),
            expect=None if previous is None else getattr(previous, name),
        )
        tx._changes.append(change)  # noqa: SLF001
        staged.append(change)
    return tuple(staged)


def render(subject: str, fields: Mapping[Field, str], rows: Sequence[ClaimView]) -> str:
    """Render one fully observed recommendation from selected accepted state.

    The caller must obtain complete rows at one accepted coordinate and pass
    the canonical subject artifact path used by ClaimView.subject. Missing,
    competing, inactive, or unsupported Claims refuse instead of choosing a value.
    """
    if set(fields) != set(FIELDS) or len(set(fields.values())) != len(FIELDS):
        raise ValueError("Supply two distinct recommendation predicates")
    values: dict[Field, str] = {}
    for name in FIELDS:
        matches = [row for row in rows if row.subject == subject and row.predicate == fields[name]]
        if len(matches) != 1:
            raise ValueError(f"Expected exactly one selected Claim for {name}")
        row = matches[0]
        if (
            row.verdict != "supported"
            or row.lifecycle_state != "live"
            or row.role != "normative"
            or row.qualifier is not None
            or row.object_kind != "literal"
            or not isinstance(row.value, str)
        ):
            raise ValueError(f"Expected a supported live normative string Claim for {name}")
        values[name] = row.value
    record = Recommendation(rule=values["rule"], rationale=values["rationale"])
    return f"## Recommendation\n\n{record.rule}\n\n{record.rationale}\n"
