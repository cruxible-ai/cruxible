"""Lease a next item without changing accepted state or trusting a caller's clock."""

from __future__ import annotations

from datetime import timedelta
from typing import Literal
from uuid import uuid4

from cruxible_client.contracts.next_reads import WorkLease, WorkLeaseResult
from cruxible_client.contracts.repairs import RepairOperation
from cruxible_core.exhaust import work_leases as store
from cruxible_core.runtime.instance import PlaybillInstance
from cruxible_core.service.discovery.next import NextError


class WorkLeaseConflict(NextError):
    code = "cruxible.next.lease_conflict"

    def __init__(self, current: WorkLeaseResult) -> None:
        self.lease = current.lease
        self.repair = RepairOperation(operation="cruxible.next")
        why = (
            "no longer leased"
            if self.lease is None
            else (f"leased by {self.lease.principal_id} until {self.lease.expires_at}")
        )
        super().__init__(f"{current.item_id} is {why}. Refresh next and claim available work.")


class WorkLeaseTTLInvalid(NextError):
    code = "cruxible.next.lease_ttl_invalid"


def service_work_lease(
    instance: PlaybillInstance,
    *,
    operation: Literal["claim", "renew", "release"],
    item_id: str,
    principal_id: str,
    ttl_seconds: int | None = None,
    lease_token: str | None = None,
    force: bool = False,
) -> WorkLeaseResult:
    instance.require_writable()
    with store.reservation(instance.work_lease_path()) as (db, instant):
        at = store.stamp(instant)
        current = store.current(db, item_id, at)
        held = current.lease
        if (
            (lease_token is not None and lease_token != current.lease_token)
            or (
                held is not None
                and held.principal_id != principal_id
                and not (operation == "release" and force)
            )
            or (operation == "renew" and held is None)
        ):
            raise WorkLeaseConflict(current)
        if operation == "release":
            result = WorkLeaseResult(item_id=item_id)
        else:
            policy = instance.work_lease_policy()
            ttl = policy.default_ttl_seconds if ttl_seconds is None else ttl_seconds
            if not 0 < ttl <= policy.max_ttl_seconds:
                raise WorkLeaseTTLInvalid(
                    f"Choose ttl_seconds from 1 to {policy.max_ttl_seconds} or omit it."
                )
            try:
                end = store.stamp(instant + timedelta(seconds=ttl))
            except OverflowError as exc:
                raise WorkLeaseTTLInvalid("Choose a shorter representable TTL.") from exc
            result = WorkLeaseResult(
                item_id=item_id,
                lease=WorkLease(
                    principal_id=principal_id,
                    acquired_at=at if held is None else held.acquired_at,
                    expires_at=end if held is None else max(end, held.expires_at),
                ),
                lease_token=current.lease_token or uuid4().hex,
            )
        store.replace(db, result)
        return result
