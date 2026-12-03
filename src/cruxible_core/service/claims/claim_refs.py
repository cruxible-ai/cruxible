"""Shared O(1) Claim reference resolution and display formatting across all verbs.

Every Claim verb (``get``, ``rebind``, ``retire``, ``based_on``, ``attest``,
``prediction``, ``block repin``) accepts:

- a human-readable slot reference ``kind/id#field`` (with optional ``@`` or
  ``Subject:`` prefix), resolving to that slot's single live Claim or refusing
  clearly when 0 (``ref_not_found``) or 2+ (``ref_ambiguous``) live Claims hold
  that slot;
- a unique ``CLM-<4..31 hex>`` prefix handle (with optional ``Claim:`` prefix);
- a full 32-hex ``CLM-<32 hex>`` ID (with optional ``Claim:`` prefix).

Display helpers map a bounded set of canonical Claim identities to their
human-readable ``kind/id#field`` (when unambiguous) and 12-hex handle in
O(rows) indexed seeks, never scanning the instance.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from cruxible_client.contracts.claim_handles import (
    CLAIM_ANY_ID_RE,
    CLAIM_FULL_RE,
    parse_claim_slot_ref,
    short_claim_id,
)
from cruxible_client.contracts.claims import claim_path
from cruxible_client.contracts.get_reads import ReadSurface
from cruxible_client.contracts.repairs import RepairOperation
from cruxible_core.indexes.projection import AcceptedProjectionCoordinate
from cruxible_core.runtime.instance import PlaybillInstance
from cruxible_core.service.read_refusals import ReadRefusalError


@dataclass(frozen=True)
class ResolvedClaimRef:
    """One Claim reference resolved to its canonical 32-hex Claim identity."""

    claim_id: str
    identity: str
    path: str
    display: str
    slot_ref: str | None = None
    slot_predicate: str | None = None
    slot_field: str | None = None


@dataclass(frozen=True)
class ClaimDisplayRef:
    """Human-readable and short-handle references for one Claim at a coordinate."""

    claim_id: str
    handle: str
    subject: str | None
    field: str | None
    slot_ref: str | None
    unambiguous_slot: bool

    @property
    def preferred_ref(self) -> str:
        """``kind/id#field`` when the slot holds this single live Claim, else ``CLM-<12 hex>``."""

        if self.unambiguous_slot and self.slot_ref is not None:
            return self.slot_ref
        return self.handle


def _subject_from_path(subject_path: str) -> str:
    if subject_path.startswith("subjects/") and subject_path.endswith(".json"):
        return subject_path[len("subjects/") : -len(".json")]
    return subject_path


def resolve_claim_ref(
    instance: PlaybillInstance,
    coordinate: AcceptedProjectionCoordinate,
    ref: str,
    *,
    require_live: bool = False,
    surface: ReadSurface = "mcp",
    detail_label: str = "summary",
) -> ResolvedClaimRef:
    """Resolve ``kind/id#field``, ``CLM-<4..31 hex>``, or ``CLM-<32 hex>`` to one Claim.

    Reuses ``get``'s exact Subject, field, slot, and Claim-prefix resolution so
    every Claim verb agrees on aliases, keys, short field names, ambiguity
    candidates, and not-found refusals.
    """

    from cruxible_core.service.discovery.get import _resolve_slot_single_claim, resolve_get_ref

    value = ref.strip()
    if not value or (not CLAIM_ANY_ID_RE.fullmatch(value) and parse_claim_slot_ref(value) is None):
        raise ReadRefusalError(
            "cruxible.get.ref_malformed",
            f"{ref!r} is not a valid Claim reference; expected kind/id#field or CLM-<12+ hex>",
            candidates=(),
            repair=RepairOperation(operation="cruxible.orient"),
            repair_line=(
                "Pass kind/id#field (for example arch.premise/p1#status) or a CLM-<12+ hex> handle"
            ),
            context={"ref": ref},
        )
    resolved = resolve_get_ref(
        instance,
        coordinate,
        value,
        surface=surface,
        subject_suggestions=False,
    )
    slot_ref: str | None = None
    if resolved.kind == "subject" and resolved.slot_predicate is not None:
        slot_ref = resolved.display
        resolved = _resolve_slot_single_claim(
            instance,
            coordinate,
            resolved,
            detail=detail_label,
            surface=surface,
        )
    if resolved.kind != "claim":
        raise ReadRefusalError(
            "cruxible.get.ref_malformed",
            f"{ref!r} names a {resolved.kind}, not a Claim",
            candidates=(),
            repair=RepairOperation(operation="cruxible.get", arguments={"ref": resolved.display}),
            repair_line="Name a Claim as kind/id#field or CLM-<12+ hex>",
            context={"ref": ref},
        )
    claim_id = resolved.identity.removeprefix("Claim:")
    if not CLAIM_FULL_RE.fullmatch(claim_id):
        raise ReadRefusalError(
            "cruxible.get.ref_malformed",
            f"{ref!r} did not resolve to a canonical Claim identity",
            candidates=(),
            context={"ref": ref},
        )
    if require_live:
        with instance.bind_accepted_projection(coordinate) as projection:
            row = projection.typed.connection.execute(
                "SELECT lifecycle FROM claims WHERE identity = ? LIMIT 1",
                (resolved.identity,),
            ).fetchone()
        if row is None or str(row[0]) != "live":
            state = "absent" if row is None else str(row[0])
            raise ReadRefusalError(
                "cruxible.get.ref_not_found",
                f"{short_claim_id(claim_id)} is {state}, not live",
                http_status=404,
                candidates=(),
                repair=RepairOperation(
                    operation="cruxible.get",
                    arguments={"ref": short_claim_id(claim_id), "detail": "history"},
                ),
                repair_line="Name a live Claim",
                context={"ref": ref},
            )
    return ResolvedClaimRef(
        claim_id=claim_id,
        identity=resolved.identity,
        path=resolved.path or claim_path(claim_id),
        display=slot_ref or short_claim_id(claim_id),
        slot_ref=slot_ref,
        slot_predicate=resolved.slot_predicate,
        slot_field=resolved.slot_field,
    )


def claim_display_refs(
    instance: PlaybillInstance,
    coordinate: AcceptedProjectionCoordinate,
    claim_identities: Iterable[str],
) -> dict[str, ClaimDisplayRef]:
    """Build human-readable ``kind/id#field`` + 12-hex display refs in O(rows) seeks.

    Returned mapping is keyed by both ``Claim:CLM-<32 hex>`` and bare
    ``CLM-<32 hex>`` for every valid Claim identity in ``claim_identities``.
    """

    from cruxible_core.service.discovery.get import _short_field_name_indexed

    canonical_ids: list[str] = []
    seen: set[str] = set()
    for raw in claim_identities:
        bare = raw.removeprefix("Claim:")
        if CLAIM_FULL_RE.fullmatch(bare) and bare not in seen:
            seen.add(bare)
            canonical_ids.append(bare)
    if not canonical_ids:
        return {}

    result: dict[str, ClaimDisplayRef] = {}
    slot_live_counts: dict[tuple[str, str], int] = {}
    short_fields: dict[tuple[str, str], str] = {}

    with instance.bind_accepted_projection(coordinate) as projection:
        conn: Any = projection.typed.connection
        for claim_id in canonical_ids:
            qualified = f"Claim:{claim_id}"
            row = conn.execute(
                "SELECT subject_path, predicate, qualifier, lifecycle "
                "FROM claims WHERE identity = ? LIMIT 1",
                (qualified,),
            ).fetchone()
            handle = short_claim_id(claim_id)
            if row is None:
                info = ClaimDisplayRef(
                    claim_id=claim_id,
                    handle=handle,
                    subject=None,
                    field=None,
                    slot_ref=None,
                    unambiguous_slot=False,
                )
            else:
                subject_path = str(row[0])
                predicate = str(row[1])
                qualifier = row[2]
                lifecycle = str(row[3])
                subject = _subject_from_path(subject_path)
                kind = subject.split("/", 1)[0] if "/" in subject else ""
                field_key = (kind, predicate)
                if field_key not in short_fields:
                    short_fields[field_key] = _short_field_name_indexed(projection, predicate, kind)
                short_field = short_fields[field_key]
                slot_ref = f"{subject}#{short_field}"
                slot_key = (subject_path, predicate)
                if lifecycle == "live" and qualifier is None:
                    if slot_key not in slot_live_counts:
                        rows = conn.execute(
                            "SELECT 1 FROM claims INDEXED BY claims_by_subject_predicate "
                            "WHERE subject_path = ? AND predicate = ? AND lifecycle = 'live' "
                            "LIMIT 2",
                            slot_key,
                        ).fetchall()
                        slot_live_counts[slot_key] = len(rows)
                    unambiguous = slot_live_counts[slot_key] == 1
                else:
                    unambiguous = False
                info = ClaimDisplayRef(
                    claim_id=claim_id,
                    handle=handle,
                    subject=subject,
                    field=short_field,
                    slot_ref=slot_ref,
                    unambiguous_slot=unambiguous,
                )
            result[qualified] = info
            result[claim_id] = info
    return result


__all__ = [
    "ClaimDisplayRef",
    "ResolvedClaimRef",
    "claim_display_refs",
    "resolve_claim_ref",
]
