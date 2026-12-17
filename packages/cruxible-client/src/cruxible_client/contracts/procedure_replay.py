"""Contracts for read-only historical pinned replay and historical run-input extraction."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from cruxible_client.contracts.projection import AcceptedCoordinate


class _StrictReplayModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ProcedureRunReplayRefusal(_StrictReplayModel):
    """Typed refusal observed either in the recorded run or during pinned replay.

    Next: Inspect ``code``, ``detail_code``, ``details``, ``budget``, ``message``, and
    ``node_id``; compare recorded vs replayed refusals or run
    ``pipe.test(cx, from_run=run_id)`` against a candidate reducer.
    """

    code: str
    message: str
    node_id: str | None = None
    detail_code: str | None = None
    details: Any = Field(default_factory=dict)
    budget: dict[str, Any] | None = None


class ProcedureRunReplayRequest(_StrictReplayModel):
    """Read-only request to re-execute a recorded run's pinned original Provider code."""

    tag: Literal["cruxible-procedure-run-replay-request-v1"] = (
        "cruxible-procedure-run-replay-request-v1"
    )


class ProcedureRunReplayResult(_StrictReplayModel):
    """Result of daemon-side pinned original replay (read-only; never mutates accepted state).

    Next: Check ``matched`` (True when replayed output reproduces ``recorded``), inspect
    ``recorded`` vs ``replayed`` and ``step_outputs``, or test candidate code with
    ``pipe.test(cx, from_run=result.run_id)``.
    """

    tag: Literal["cruxible-procedure-run-replay-v1"] = "cruxible-procedure-run-replay-v1"
    run_id: str
    procedure_name: str
    bound_coordinate: AcceptedCoordinate
    evaluation_time: datetime
    recorded: Any = None
    replayed: Any = None
    matched: bool
    recorded_refusal: ProcedureRunReplayRefusal | None = None
    replayed_refusal: ProcedureRunReplayRefusal | None = None
    step_outputs: dict[str, Any] = Field(default_factory=dict)
    provider_digests: dict[str, str] = Field(default_factory=dict)


class ProcedureRunReplayFileCapture(_StrictReplayModel):
    """One pinned historical file/source Capture reconstructed strictly from CAS."""

    capture_digest: str
    content_base64: str
    source_identity: str | None = None
    coordinate: dict[str, Any] = Field(default_factory=dict)
    observed_at: datetime | None = None
    byte_length: int
    bytes_digest: str


class ProcedureRunReplayInputValue(_StrictReplayModel):
    """One historical pipeline input value extracted from a recorded run for candidate testing."""

    kind: Literal["file", "files", "state", "value"]
    file: ProcedureRunReplayFileCapture | None = None
    files: tuple[ProcedureRunReplayFileCapture, ...] = ()
    value: Any = None
    absent: bool = False


class ProcedureRunReplayInputs(_StrictReplayModel):
    """Read-only historical run inputs and recorded output for ``pipe.test(cx, from_run=...)``."""

    tag: Literal["cruxible-procedure-run-replay-inputs-v1"] = (
        "cruxible-procedure-run-replay-inputs-v1"
    )
    run_id: str
    procedure_name: str
    bound_coordinate: AcceptedCoordinate
    evaluation_time: datetime
    inputs: dict[str, ProcedureRunReplayInputValue] = Field(default_factory=dict)
    recorded: dict[str, Any] | None = None
    recorded_holds: list[dict[str, Any]] = Field(default_factory=list)
    recorded_refusal: ProcedureRunReplayRefusal | None = None
    step_outputs: dict[str, Any] = Field(default_factory=dict)


__all__ = [
    "ProcedureRunReplayFileCapture",
    "ProcedureRunReplayInputValue",
    "ProcedureRunReplayInputs",
    "ProcedureRunReplayRefusal",
    "ProcedureRunReplayRequest",
    "ProcedureRunReplayResult",
]
