"""Wire request contract for manual Line runs."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from cruxible_client.contracts.artifacts import ArtifactIdentity
from cruxible_client.contracts.canonical import Sha256Value, normalize_canonical
from cruxible_client.contracts.procedures.windows import TriggerEventReference
from cruxible_client.contracts.resolution_contract_ref import ResolutionContractReference
from cruxible_client.contracts.temporal import ensure_utc


class LineRunRequest(BaseModel):
    """One manual run of an accepted Line, now: never a Trigger's occurrence.

    The run uses the Line's own inputs, budgets, authority ceiling and mandate
    and is recorded on its history. ``event`` is the retained Capture event a
    Line whose Procedure takes an event input runs on; one the enabled Line
    already admitted refuses unless ``repeat`` says to run it again.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["playbill-line-run-request-v1"] = "playbill-line-run-request-v1"
    resolution_contract: ResolutionContractReference | None = None
    event: TriggerEventReference | None = None
    repeat: bool = Field(
        default=False,
        description="Run on an event the enabled Line already admitted, deliberately again.",
    )
    compact: bool = Field(
        default=False,
        exclude_if=lambda value: not value,
        description=(
            "Return a bounded summary over HTTP (collapsing raw outcomes, egress children, "
            "and oversized results) instead of streaming the full run receipt."
        ),
    )
    line: str
    occurrence_id: str | None = None
    evaluation_time: datetime | None = Field(
        default=None,
        description=(
            "Reads EVALUATION INSTANT. An assertion only: the occurrence's instant "
            "is the daemon clock's, and an assertion outside the ProcedureMandate "
            "skew bound refuses."
        ),
    )
    parameters: dict[str, object] | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description=(
            "Per-run values over the Line's parameters (checked against the Procedure's "
            "params Contract). A run whose parameters differ from the Line's runs without "
            "the Line's mandate: it may propose, never settle. Triggers always run on the "
            "Line's own parameters."
        ),
    )

    @field_validator("parameters", mode="before")
    @classmethod
    def _parameters(cls, value: object) -> object:
        return None if value is None else normalize_canonical(value)

    @field_validator("line")
    @classmethod
    def _line(cls, value: str) -> str:
        if value.startswith("sha256:"):
            Sha256Value.from_tagged(value)
        else:
            ArtifactIdentity(kind="Line", name=value.removeprefix("Line:"))
        return value

    @field_validator("evaluation_time")
    @classmethod
    def _evaluation_time(cls, value: datetime | None) -> datetime | None:
        return None if value is None else ensure_utc(value)


__all__ = ["LineRunRequest"]
