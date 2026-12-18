"""Typed service operations for governed ClaimType interfaces."""

from __future__ import annotations

import difflib
from collections.abc import Iterable
from typing import Literal

from pydantic import BaseModel, ConfigDict

from cruxible_client.contracts.claim_types import (
    ClaimType,
    claim_type_digest,
    claim_type_path,
)
from cruxible_client.contracts.errors import ClaimNotFoundError
from cruxible_client.contracts.repairs import RepairOperation
from cruxible_core.indexes.projection import AcceptedProjectionCoordinate
from cruxible_core.runtime.instance import PlaybillInstance, accepted_coordinate_at
from cruxible_core.service.authoring.documents import AcceptedCoordinate

CLAIM_TYPE_PATH_PREFIX = "claim-types/"


class _StrictClaimTypeServiceModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class PlaybillClaimTypeView(_StrictClaimTypeServiceModel):
    tag: Literal["playbill-claim-type-read-v1"] = "playbill-claim-type-read-v1"
    coordinate: AcceptedCoordinate
    path: str
    predicate: str
    identity: str
    artifact_digest: str
    envelope: dict[str, object]


def _view(
    claim_type: ClaimType,
    *,
    path: str,
    coordinate: AcceptedProjectionCoordinate,
) -> PlaybillClaimTypeView:
    return PlaybillClaimTypeView(
        coordinate=AcceptedCoordinate.from_internal(coordinate),
        path=path,
        predicate=claim_type.predicate,
        identity=claim_type.identity.qualified,
        artifact_digest=claim_type_digest(claim_type).tagged,
        envelope=claim_type.model_dump(mode="json"),
    )


def service_get_playbill_claim_type(
    instance: PlaybillInstance,
    *,
    predicate: str,
    at: AcceptedCoordinate | None = None,
) -> PlaybillClaimTypeView:
    """Return one accepted ClaimType, refusing when the predicate is absent."""

    coordinate = accepted_coordinate_at(instance, at)
    path = claim_type_path(predicate)
    with instance.bind_accepted_projection(coordinate, allow_historical_build=True) as projection:
        claim_type = projection.typed.source(f"ClaimType:{predicate}")
        if claim_type is None:
            declared = tuple(
                row.identity.removeprefix("ClaimType:")
                for row in projection.typed.envelopes(kind="claim-type")
            )
            raise ClaimTypeNotFoundError(predicate, nearest=nearest_names(predicate, declared))
    return _view(claim_type, path=path, coordinate=coordinate)


def nearest_names(value: str, names: Iterable[str], *, limit: int = 5) -> tuple[str, ...]:
    """Name the declared entries a mistyped or shortened name most likely meant."""

    ordered = sorted(set(names))
    by_leaf = [name for name in ordered if name.endswith(f".{value}")]
    close = difflib.get_close_matches(value, ordered, n=limit, cutoff=0.6)
    return tuple(dict.fromkeys([*by_leaf, *close]))[:limit]


class ClaimTypeNotFoundError(ClaimNotFoundError):
    """No accepted ClaimType has this predicate; names the nearest declared ones."""

    error_code = "cruxible.claim_type_not_found"

    def __init__(self, predicate: str, *, nearest: tuple[str, ...]) -> None:
        self.predicate = predicate
        self.nearest = nearest
        self.repair = RepairOperation(
            operation="cruxible.orient", arguments={"section": "claim_types"}
        )
        hint = f"; nearest: {', '.join(nearest)}" if nearest else ""
        super().__init__(
            f"{self.error_code}: no accepted ClaimType has predicate {predicate!r}{hint}; "
            "run `cruxible orient --section claim_types` for every declared predicate"
        )


__all__ = [
    "ClaimTypeNotFoundError",
    "PlaybillClaimTypeView",
    "service_get_playbill_claim_type",
    "nearest_names",
]
