"""Rebuildable lookup of Claim statement Subjects, independent of policy/time."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from cruxible_client.contracts.claims import parse_claim
from cruxible_client.contracts.persistent import MapMutation, PersistentMap
from cruxible_core.derived.derived_rows import PathBuckets

CLAIM_PATH_RE = re.compile(r"^claims/[0-9a-f]{2}/CLM-[0-9a-f]{32}\.json$")


def _slot(subject: str, predicate: str) -> str:
    # Neither a ledger path nor a predicate can contain a NUL.
    return f"{subject}\0{predicate}"


@dataclass(frozen=True, slots=True)
class _StatementSlots:
    """An in-memory selection by statement Subject and predicate, before time filtering."""

    by_claim: PersistentMap[str]
    by_slot: PathBuckets


@dataclass(frozen=True, slots=True)
class ClaimSubjectIndex:
    """Exact statement membership, including retired and future-effective Claims.

    Subject pins are not the statement: their correspondence is checked by law
    later. Index the parsed statement itself, then apply lifecycle/effective-time
    filtering afresh when policy values are requested. No Claim model is retained.
    """

    subject_by_claim: Mapping[str, str]
    claims_by_subject: Mapping[str, frozenset[str]]
    slots: _StatementSlots | None = None

    def paths_for(self, subject: str, predicates: tuple[str, ...] | None) -> frozenset[str]:
        """Select just the slots a policy reads, or the existing SQL Subject view."""
        if self.slots is None or predicates is None:
            return self.claims_by_subject.get(subject, frozenset())
        return frozenset(
            path
            for predicate in predicates
            for path in self.slots.by_slot.get(_slot(subject, predicate), ())
        )


def build_claim_subject_index(tree: Mapping[str, bytes]) -> ClaimSubjectIndex:
    return update_claim_subject_index(
        ClaimSubjectIndex(
            PersistentMap(), PathBuckets(), _StatementSlots(PersistentMap(), PathBuckets())
        ),
        tree=tree,
        changed=tree,
    )


def update_claim_subject_index(
    index: ClaimSubjectIndex, *, tree: Mapping[str, bytes], changed: Iterable[str]
) -> ClaimSubjectIndex:
    by_claim = MapMutation(index.subject_by_claim)
    by_subject = PathBuckets.build(index.claims_by_subject)
    slots = index.slots

    for path in sorted(set(changed), key=lambda item: item.encode("utf-8")):
        if not CLAIM_PATH_RE.fullmatch(path):
            continue
        previous = by_claim.get(path)
        content = tree.get(path)
        statement = None if content is None else parse_claim(content, path=path).statement
        subject = None if statement is None else statement.subject.artifact_path
        if previous != subject:
            if previous is not None:
                del by_claim[path]
                by_subject = by_subject.discard(previous, path)
            if subject is not None:
                by_claim[path] = subject
                by_subject = by_subject.add(subject, path)
        if slots is None:
            continue
        slot = (
            None
            if statement is None
            else _slot(statement.subject.artifact_path, statement.predicate)
        )
        old = slots.by_claim.get(path)
        if old == slot:
            continue
        if old is not None:
            slots = _StatementSlots(slots.by_claim.delete(path), slots.by_slot.discard(old, path))
        if slot is not None:
            slots = _StatementSlots(slots.by_claim.set(path, slot), slots.by_slot.add(slot, path))
    return ClaimSubjectIndex(by_claim.finish(), by_subject, slots)
