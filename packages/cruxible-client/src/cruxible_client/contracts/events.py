"""Resumable instance notifications. Only the server interprets cursors."""

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

InstanceEventType = Literal[
    "generation_accepted",
    "proposal_submitted",
    "proposal_approved",
    "proposal_rejected",
    "proposal_activated",
    "inbox_added",
    "next_changed",
]


class InstanceEventV1(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    tag: Literal["cruxible-instance-event-v1"] = "cruxible-instance-event-v1"
    seq: int = Field(ge=1)
    cursor: str
    event_type: InstanceEventType
    occurred_at: str = Field(pattern=r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z$")
    instance_id: str
    proposal_id: str | None = None
    generation_git_oid: str | None = None
    actor_principal_id: str | None = None
    summary: str = Field(max_length=240, pattern=r"^[^\r\n]*$")
    detail: dict[str, Any] = Field(default_factory=dict)


class InstanceEventsResponseV1(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    tag: Literal["cruxible-instance-events-v1"] = "cruxible-instance-events-v1"
    instance_id: str
    cursor: str
    events: tuple[InstanceEventV1, ...]
    has_more: bool = False
    resync_required: bool = False
