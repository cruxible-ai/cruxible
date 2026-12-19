"""Durable host-owned fencing. Never write guest bytes to the attempt store."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path
from queue import Empty, Queue
from threading import Thread
from time import monotonic

from cruxible_client.contracts.canonical import canonical_digest
from cruxible_client.contracts.errors import ExecutionError
from cruxible_client.contracts.isolated_execution import (
    AttemptState,
    ExecutionAttempt,
    ExecutionRequest,
    ExecutionResult,
    ExecutionStatus,
)
from cruxible_core.providers.provider_process_leases import ProviderLocalRuntimeRefused
from cruxible_core.runtime.execution_policy import IsolatedExecutor, selected_executor


def remote_key(instance_id: str, invocation_id: str, replay_nonce: str | None = None) -> str:
    """Stable across restarts. Each authorized replay is a separate operation."""
    return "sha256:" + canonical_digest(
        "remote-attempt-key-v1",
        {"instance": instance_id, "invocation": invocation_id, "replay": replay_nonce},
    )


class RemoteRecoveryRequired(ExecutionError):
    """Leave the durable Procedure start open until recovery proves termination."""


class RemoteFence:
    """One indexed operational record per attempt, outside the instance's governed state."""

    def __init__(self, state_root: Path) -> None:
        self.path = state_root / "remote-attempts-v1.sqlite"

    def reserve(self, attempt: ExecutionAttempt) -> None:
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS attempts "
                "(key TEXT PRIMARY KEY, state TEXT NOT NULL, status TEXT NOT NULL)"
            )
            db.execute(
                "CREATE INDEX IF NOT EXISTS pending ON attempts(state)"
                " WHERE state NOT IN ('terminated','reconciled')"
            )
            status = ExecutionStatus(attempt=attempt, state="reserved")
            try:
                db.execute(
                    "INSERT INTO attempts VALUES (?,?,?)",
                    (attempt.idempotency_key, status.state, status.model_dump_json()),
                )
            except sqlite3.IntegrityError:
                raise RemoteRecoveryRequired(
                    "run_recovery_required: duplicate remote attempt"
                ) from None

    def transition(
        self,
        attempt: ExecutionAttempt,
        previous: AttemptState,
        state: AttemptState,
        evidence: str | None = None,
    ) -> None:
        old = ExecutionStatus(attempt=attempt, state=previous)
        new = ExecutionStatus(attempt=attempt, state=state, termination_evidence=evidence)
        with closing(sqlite3.connect(self.path)) as db, db:
            count = db.execute(
                "UPDATE attempts SET state=?,status=? WHERE key=? AND status=?",
                (state, new.model_dump_json(), attempt.idempotency_key, old.model_dump_json()),
            ).rowcount
            if count != 1:
                raise RemoteRecoveryRequired("run_recovery_required: stale remote result")

    def recover(self, status: ExecutionStatus) -> None:
        attempt = status.attempt
        if status.state in ("reconciled", "terminated"):
            return
        state: AttemptState = "outcome_unknown"
        self.transition(attempt, status.state, state)
        try:
            executor, record = selected_executor()
            if (record.backend_id, record.implementation_digest) != (
                attempt.backend_id,
                attempt.executor_digest,
            ):
                raise ValueError
            observed = ExecutionStatus.model_validate_json(
                executor.reconcile(attempt).model_dump_json()
            )
            if observed.attempt != attempt:
                raise ValueError
            if observed.state not in ("terminated", "reconciled"):
                self.transition(attempt, state, "stopping")
                state = "stopping"
                observed = ExecutionStatus.model_validate_json(
                    executor.cancel(attempt).model_dump_json()
                )
            if (
                observed.attempt != attempt
                or observed.state not in ("terminated", "reconciled")
                or not observed.termination_evidence
            ):
                raise ValueError
        except Exception:
            self.transition(attempt, state, "recovery_required")
            raise RemoteRecoveryRequired(
                "run_recovery_required: remote termination unconfirmed"
            ) from None
        self.transition(attempt, state, "reconciled", observed.termination_evidence)

    def confirmed(self, instance_id: str, invocation_id: str, binding_digest: str) -> bool:
        """An absent or mismatched record proves nothing about termination."""
        if not self.path.exists():
            return False
        key = remote_key(instance_id, invocation_id)
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute("SELECT status FROM attempts WHERE key=?", (key,)).fetchone()
        if row is None:
            return False
        status = ExecutionStatus.model_validate_json(row[0])
        ticket = status.attempt
        return (
            status.state in ("terminated", "reconciled")
            and ticket.instance_id == instance_id
            and ticket.invocation_id == invocation_id
            and ticket.idempotency_key == key
            and ticket.binding_digest == binding_digest
        )

    def recover_pending(self) -> set[tuple[str, str]]:
        """At single-owner startup visit only unfinished attempts, including replay."""
        failed = set()
        if self.path.exists():
            with closing(sqlite3.connect(self.path)) as db:
                rows = db.execute(
                    "SELECT status FROM attempts INDEXED BY pending"
                    " WHERE state NOT IN ('terminated','reconciled')"
                ).fetchall()
            for (raw,) in rows:
                status = ExecutionStatus.model_validate_json(raw)
                try:
                    self.recover(status)
                except RemoteRecoveryRequired:
                    failed.add((status.attempt.instance_id, status.attempt.invocation_id))
        return failed

    def execute(self, executor: IsolatedExecutor, request: ExecutionRequest) -> ExecutionResult:
        """Only the waiting owner can commit. A late worker can only enqueue."""
        deadline = monotonic() + request.remaining_microseconds / 1_000_000
        attempt = request.attempt
        self.reserve(attempt)
        self.transition(attempt, "reserved", "creating")
        answers: Queue[ExecutionResult | None] = Queue(maxsize=1)

        def launch() -> None:
            try:
                remaining = int((deadline - monotonic()) * 1_000_000)
                if remaining <= 0:
                    raise Empty
                result = executor.execute(
                    request.model_copy(update={"remaining_microseconds": remaining})
                )
            except Exception:
                answers.put(None)
            else:
                answers.put(result)

        self.transition(attempt, "creating", "running")
        try:
            Thread(target=launch, daemon=True).start()
            result = answers.get(timeout=max(0, deadline - monotonic()))
            if monotonic() >= deadline:
                raise Empty
            if (
                not isinstance(result, ExecutionResult)
                or result.attempt != attempt
                or not result.termination_evidence
            ):
                raise ValueError
            # Revalidate even models a plugin built with model_construct or model_copy.
            # Invalid proof is uncertainty, never permission to close the start.
            result = ExecutionResult.model_validate(result.model_dump(mode="python"))
        except Exception as exc:
            self.recover(ExecutionStatus(attempt=attempt, state="running"))
            code = "budget_wall_clock" if isinstance(exc, Empty) else "provider_unavailable"
            raise ProviderLocalRuntimeRefused(
                code, "Remote result unavailable after fencing"
            ) from None
        self.transition(attempt, "running", "terminated", result.termination_evidence)
        return result
