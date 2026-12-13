"""Pure runtime actor identity used by Cruxible and legacy adapters."""

from __future__ import annotations

from typing import Final, Literal

from cruxible_client.contracts.primitives import new_id
from cruxible_client.contracts.temporal import utc_now
from cruxible_core.governance.actor_context import GovernedActorContext

LOCAL_OPERATOR_ACTOR_ID: Final = "operator"
LOCAL_OPERATOR_ACTOR_TYPE: Final[Literal["human_user"]] = "human_user"
LOCAL_OPERATOR_ORG_ID: Final = "local"


def local_operator_actor_context(*, request_id: str | None = None) -> GovernedActorContext:
    return GovernedActorContext(
        actor_type=LOCAL_OPERATOR_ACTOR_TYPE,
        actor_id=LOCAL_OPERATOR_ACTOR_ID,
        org_id=LOCAL_OPERATOR_ORG_ID,
        operation_id=new_id("op", length=16, separator="_"),
        timestamp=utc_now(),
        request_id=request_id,
    )


__all__ = [
    "LOCAL_OPERATOR_ACTOR_ID",
    "LOCAL_OPERATOR_ACTOR_TYPE",
    "LOCAL_OPERATOR_ORG_ID",
    "local_operator_actor_context",
]
