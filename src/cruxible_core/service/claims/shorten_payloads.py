"""Typed 12-hex Claim handle shortening for default return payloads.

Shortens only typed Claim identity / reference fields and repair/next commands
in served responses when the caller did not ask for ``full_ids=True``. User
Claim values (``value``, ``before``, ``after``, ``preview``, ``rationale``,
``text``) and cryptographic provenance views (``proof``,
``accepted_coordinate``) are never modified.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from cruxible_client.contracts.backlinks import BacklinksResult
from cruxible_client.contracts.blast_radius import BlastRadius
from cruxible_client.contracts.claim_handles import (
    CLAIM_FULL_RE,
    distinguishing_claim_handles,
    short_claim_handles_in_text,
    short_claim_id,
    shorten_claim_ids_in_data,
)
from cruxible_client.contracts.compact_query import QueryClaim, QueryResultRecord
from cruxible_client.contracts.get_reads import (
    Backlink,
    GetBacklinks,
    GetClaimCard,
    GetContender,
    GetFieldChanged,
    GetHistory,
    GetIncoming,
    GetNone,
    GetPairEnd,
    GetResult,
    GetRevision,
    GetSubjectCard,
    GetSubjectClaim,
    GetSubjectEvidence,
    GetSubjectHistory,
)
from cruxible_client.contracts.operational_reads import GetResolutionContractCard
from cruxible_client.contracts.orient import OrientResult
from cruxible_client.contracts.read_values import ShownValue, TruncatedText
from cruxible_client.contracts.write import (
    ChangeOutcome,
    CitationsRetainedWarning,
    VerdictNotSupportedWarning,
    WriteOutcome,
    WriteRefusal,
)

#: Freeform keys inside ``why`` that hold user-authored prose or values and stay untouched.
_WHY_PRESERVE_KEYS: frozenset[str] = frozenset({"value", "rationale", "text", "preview"})


def shorten_shown_value(value: ShownValue) -> ShownValue:
    """Shorten only ``TruncatedText.read_whole.ref``; never alter user values or previews."""

    if isinstance(value, TruncatedText):
        if value.read_whole is None:
            return value
        short_ref = short_claim_id(value.read_whole.ref)
        if short_ref == value.read_whole.ref:
            return value
        return value.model_copy(
            update={"read_whole": value.read_whole.model_copy(update={"ref": short_ref})}
        )
    if isinstance(value, list):
        return [shorten_shown_value(item) for item in value]
    return value


def _shorten_shown_value_dict(value: Any) -> Any:
    """Shorten ``read_whole.ref`` inside a JSON-serialized ``QueryResultRecord`` row value."""

    if isinstance(value, Mapping):
        if (
            value.get("truncated") is True
            and isinstance(value.get("read_whole"), Mapping)
            and isinstance(value["read_whole"].get("ref"), str)
        ):
            rw = value["read_whole"]
            short_ref = short_claim_id(rw["ref"])
            if short_ref != rw["ref"]:
                return {**value, "read_whole": {**rw, "ref": short_ref}}
        return value
    if isinstance(value, list):
        return [_shorten_shown_value_dict(item) for item in value]
    return value


def shorten_blast_radius(blast: BlastRadius) -> BlastRadius:
    """Shorten 32-hex Claim IDs in a ``BlastRadius`` to 12-hex handles."""

    return blast.model_copy(
        update={
            "roots": tuple(
                root.model_copy(update={"claim": short_claim_id(root.claim)})
                for root in blast.roots
            ),
            "dependents": tuple(
                dep.model_copy(
                    update={
                        "claim": short_claim_id(dep.claim),
                        "via": short_claim_id(dep.via),
                        "root": short_claim_id(dep.root),
                    }
                )
                for dep in blast.dependents
            ),
        }
    )


def _shorten_candidates(candidates: tuple[str, ...]) -> tuple[str, ...]:
    if not candidates:
        return ()
    claim_indices = [
        idx
        for idx, item in enumerate(candidates)
        if CLAIM_FULL_RE.fullmatch(item.removeprefix("Claim:"))
    ]
    if not claim_indices:
        return candidates
    shortened = distinguishing_claim_handles([candidates[idx] for idx in claim_indices])
    out = list(candidates)
    for idx, replacement in zip(claim_indices, shortened, strict=True):
        out[idx] = replacement
    return tuple(out)


def _shorten_revision(rev: GetRevision) -> GetRevision:
    return rev.model_copy(
        update={
            "value": shorten_shown_value(rev.value),
            "next": tuple(short_claim_handles_in_text(line) for line in rev.next),
        }
    )


def _shorten_backlink(link: Backlink) -> Backlink:
    short_source = short_claim_id(link.source)
    if short_source == link.source:
        return link
    return link.model_copy(update={"source": short_source})


def shorten_get_result(result: GetResult) -> GetResult:
    """Shorten 32-hex Claim IDs in a ``GetResult`` while preserving ``proof`` verbatim."""

    updates: dict[str, Any] = {}
    short_ref = short_claim_id(result.ref)
    if short_ref != result.ref:
        updates["ref"] = short_ref

    card = result.card
    if isinstance(card, GetClaimCard):
        updates["card"] = card.model_copy(
            update={
                "claim": short_claim_id(card.claim),
                "value": shorten_shown_value(card.value),
                "contenders": tuple(
                    GetContender(
                        claim=short_claim_id(c.claim),
                        value=shorten_shown_value(c.value),
                        verdict=c.verdict,
                    )
                    for c in card.contenders
                ),
                "next": tuple(short_claim_handles_in_text(line) for line in card.next),
            }
        )
    elif isinstance(card, GetSubjectCard):
        updates["card"] = card.model_copy(
            update={
                "ends": tuple(
                    GetPairEnd(
                        part=end.part,
                        subject=end.subject,
                        claim=None if end.claim is None else short_claim_id(end.claim),
                        flags=end.flags,
                    )
                    for end in card.ends
                ),
                "claims": tuple(
                    GetSubjectClaim(
                        predicate=item.predicate,
                        qualifier=item.qualifier,
                        claim=(
                            short_claim_id(item.claim)
                            if isinstance(item.claim, str)
                            else tuple(short_claim_id(c) for c in item.claim)
                        ),
                        value=shorten_shown_value(item.value),
                        flags=item.flags,
                        nones=tuple(
                            GetNone(
                                claim=short_claim_id(n.claim),
                                of=shorten_shown_value(n.of),
                                verdict=n.verdict,
                                flags=n.flags,
                            )
                            for n in item.nones
                        ),
                    )
                    for item in card.claims
                ),
                "next": tuple(short_claim_handles_in_text(line) for line in card.next),
            }
        )
    elif isinstance(card, GetResolutionContractCard):
        updates["card"] = card.model_copy(
            update={
                "hypothesis": short_claim_id(card.hypothesis),
                "next": tuple(short_claim_handles_in_text(line) for line in card.next),
            }
        )
    elif card is not None and hasattr(card, "next") and card.next:
        updates["card"] = card.model_copy(
            update={"next": tuple(short_claim_handles_in_text(line) for line in card.next)}
        )

    if result.why is not None:
        updates["why"] = shorten_claim_ids_in_data(result.why, preserve_keys=_WHY_PRESERVE_KEYS)

    evidence = result.evidence
    if isinstance(evidence, GetSubjectEvidence):
        updates["evidence"] = evidence.model_copy(
            update={
                "captures": tuple(
                    item.model_copy(
                        update={"claims": tuple(short_claim_id(c) for c in item.claims)}
                    )
                    for item in evidence.captures
                )
            }
        )

    history = result.history
    if isinstance(history, GetHistory):
        updates["history"] = history.model_copy(
            update={"revisions": tuple(_shorten_revision(r) for r in history.revisions)}
        )
    elif isinstance(history, GetSubjectHistory):
        events = []
        for event in history.events:
            event_updates: dict[str, Any] = {
                "claim": short_claim_id(event.claim),
                "value": shorten_shown_value(event.value),
                "next": tuple(short_claim_handles_in_text(line) for line in event.next),
            }
            if isinstance(event, GetFieldChanged):
                event_updates["before"] = shorten_shown_value(event.before)
            events.append(event.model_copy(update=event_updates))
        updates["history"] = history.model_copy(
            update={
                "revisions": tuple(_shorten_revision(r) for r in history.revisions),
                "events": tuple(events),
            }
        )

    if result.incoming is not None:
        updates["incoming"] = GetIncoming(
            claims=tuple(
                item.model_copy(update={"claim": short_claim_id(item.claim)})
                for item in result.incoming.claims
            )
        )

    if result.dependents is not None:
        updates["dependents"] = shorten_blast_radius(result.dependents)

    if result.backlinks is not None:
        updates["backlinks"] = GetBacklinks(
            target=short_claim_id(result.backlinks.target),
            links=tuple(_shorten_backlink(link) for link in result.backlinks.links),
            withheld=result.backlinks.withheld,
        )

    # result.proof and result.accepted_coordinate are NEVER modified (provenance integrity).
    return result.model_copy(update=updates) if updates else result


def _shorten_change_outcome(change: ChangeOutcome) -> ChangeOutcome:
    return change.model_copy(
        update={
            "before": shorten_shown_value(change.before),
            "after": shorten_shown_value(change.after),
            "claim": None if change.claim is None else short_claim_id(change.claim),
            "revises": None if change.revises is None else short_claim_id(change.revises),
            "retired": tuple(short_claim_id(item) for item in change.retired),
            "contenders_created": tuple(short_claim_id(item) for item in change.contenders_created),
            "based_on": tuple(short_claim_id(item) for item in change.based_on),
        }
    )


def shorten_write_outcome(outcome: WriteOutcome) -> WriteOutcome:
    """Shorten 32-hex Claim IDs in a ``WriteOutcome`` to 12-hex handles."""

    warnings = tuple(
        warning.model_copy(
            update={
                "claim": None if warning.claim is None else short_claim_id(warning.claim),
                "message": short_claim_handles_in_text(warning.message),
                "repair": (
                    None if warning.repair is None else short_claim_handles_in_text(warning.repair)
                ),
            }
        )
        if isinstance(warning, VerdictNotSupportedWarning)
        else warning.model_copy(
            update={
                "claim": short_claim_id(warning.claim),
                "message": short_claim_handles_in_text(warning.message),
                "repair": short_claim_handles_in_text(warning.repair),
            }
        )
        if isinstance(warning, CitationsRetainedWarning)
        else warning
        for warning in outcome.warnings
    )
    refusal: WriteRefusal | None = outcome.refusal
    if refusal is not None:
        refusal = refusal.model_copy(
            update={
                "message": short_claim_handles_in_text(refusal.message),
                "candidates": _shorten_candidates(refusal.candidates),
                "repair": (
                    None if refusal.repair is None else short_claim_handles_in_text(refusal.repair)
                ),
            }
        )
    return outcome.model_copy(
        update={
            "changes": tuple(_shorten_change_outcome(ch) for ch in outcome.changes),
            "blast_radius": (
                None if outcome.blast_radius is None else shorten_blast_radius(outcome.blast_radius)
            ),
            "warnings": warnings,
            "refusal": refusal,
            "next": None if outcome.next is None else short_claim_handles_in_text(outcome.next),
        }
    )


def shorten_query_result(result: QueryResultRecord) -> QueryResultRecord:
    """Shorten 32-hex Claim IDs in compact ``QueryResultRecord`` rows."""

    if not result.rows:
        return result
    rows: list[dict[str, Any]] = []
    for row in result.rows:
        new_row: dict[str, Any] = {}
        for key, val in row.items():
            if key == "claims" and isinstance(val, Mapping):
                new_claims: dict[str, list[Any]] = {}
                for field_name, entries in val.items():
                    if not isinstance(entries, list):
                        new_claims[field_name] = entries
                        continue
                    short_entries: list[Any] = []
                    for entry in entries:
                        if isinstance(entry, QueryClaim):
                            short_entries.append(
                                entry.model_copy(
                                    update={
                                        "claim": short_claim_id(entry.claim),
                                        "value": shorten_shown_value(entry.value),
                                    }
                                )
                            )
                        elif isinstance(entry, Mapping):
                            updated_entry = dict(entry)
                            if isinstance(updated_entry.get("claim"), str):
                                updated_entry["claim"] = short_claim_id(updated_entry["claim"])
                            if "value" in updated_entry:
                                updated_entry["value"] = _shorten_shown_value_dict(
                                    updated_entry["value"]
                                )
                            short_entries.append(updated_entry)
                        else:
                            short_entries.append(entry)
                    new_claims[field_name] = short_entries
                new_row[key] = new_claims
            elif key == "nones" and isinstance(val, Mapping):
                new_nones: dict[str, list[Any]] = {}
                for field_name, entries in val.items():
                    if not isinstance(entries, list):
                        new_nones[field_name] = entries
                        continue
                    short_nones: list[Any] = []
                    for entry in entries:
                        if isinstance(entry, Mapping) and isinstance(entry.get("claim"), str):
                            short_nones.append({**entry, "claim": short_claim_id(entry["claim"])})
                        elif hasattr(entry, "claim") and isinstance(entry.claim, str):
                            short_nones.append(
                                entry.model_copy(update={"claim": short_claim_id(entry.claim)})
                            )
                        else:
                            short_nones.append(entry)
                    new_nones[field_name] = short_nones
                new_row[key] = new_nones
            else:
                new_row[key] = _shorten_shown_value_dict(val)
        rows.append(new_row)
    return result.model_copy(update={"rows": tuple(rows)})


def shorten_backlinks_result(result: BacklinksResult) -> BacklinksResult:
    """Shorten 32-hex Claim IDs in a ``BacklinksResult``."""

    return result.model_copy(
        update={
            "target": short_claim_id(result.target),
            "links": tuple(_shorten_backlink(link) for link in result.links),
        }
    )


def shorten_orient_result(result: OrientResult) -> OrientResult:
    """Shorten 32-hex Claim IDs in an ``OrientResult``."""

    updates: dict[str, Any] = {}
    if result.graph is not None:
        updates["graph"] = result.graph.model_copy(
            update={
                "edges": tuple(
                    edge.model_copy(update={"claim": short_claim_id(edge.claim)})
                    for edge in result.graph.edges
                )
            }
        )
    if result.pins is not None:
        updates["pins"] = tuple(
            pin.model_copy(
                update={
                    "source": short_claim_id(pin.source),
                    "target": short_claim_id(pin.target),
                }
            )
            for pin in result.pins
        )
    if result.next:
        updates["next"] = tuple(short_claim_handles_in_text(line) for line in result.next)
    return result.model_copy(update=updates) if updates else result


__all__ = [
    "shorten_backlinks_result",
    "shorten_blast_radius",
    "shorten_get_result",
    "shorten_orient_result",
    "shorten_query_result",
    "shorten_shown_value",
    "shorten_write_outcome",
]
