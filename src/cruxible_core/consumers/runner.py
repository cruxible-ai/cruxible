"""The daemon loop that runs every consumer kind over every managed instance.

Each tick matches every active kind on every governed instance, then hands the
due work to that kind's bounded pool. Matching runs on the loop thread and never
acts. A work key is in flight at most once at a time, so one slow unit never
delays matching or another key's work, and each kind has its own pool, so one
kind's backlog never starves another's. Detached loop and pool work start in
fresh contexts so they cannot retain a launching request's marker or identity.
"""

from __future__ import annotations

import threading
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from contextvars import Context
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import structlog

from cruxible_core.consumers.protocol import ConsumerHealth, ConsumerKind, ConsumerWork
from cruxible_core.server.registry import GOVERNED_DAEMON_BACKEND, get_registry
from cruxible_core.triggers.cadence import timer_due
from cruxible_core.triggers.journal import evaluate_triggers, internal_triggers

_log = structlog.get_logger(__name__)

_MIN_IDLE_WAIT_SECONDS = 1.0
_MAX_IDLE_WAIT_SECONDS = 15.0


def consumer_kinds() -> tuple[ConsumerKind, ...]:
    from cruxible_core.consumers.floor import FLOOR
    from cruxible_core.consumers.lines import LINE_ARMS
    from cruxible_core.consumers.next import NEXT_QUEUE
    from cruxible_core.consumers.runbooks import RUNBOOKS

    return (LINE_ARMS, NEXT_QUEUE, FLOOR, RUNBOOKS)


def consumer_health(instance: Any, *, now: datetime) -> tuple[ConsumerHealth, ...]:
    """Every consumer of every kind on the instance, as it stands at `now`."""

    return tuple(
        health
        for kind in consumer_kinds()
        if kind.active(instance)
        for health in kind.health(instance, now=now)
    )


def consumer_statuses(manager: Any) -> tuple[Any, ...]:
    """Every consumer on every instance the daemon already has open, for server status.

    Only open instances are read, so status never opens one; the runner holds
    every governed instance open, so on a running daemon that is all of them.
    """

    from cruxible_client import contracts

    now = datetime.now(UTC)
    statuses: list[contracts.ConsumerStatus] = []
    for instance_id, instance in manager.open_instances():
        for kind in consumer_kinds():
            if not kind.active(instance):
                if kind.effect_class == "findings":
                    statuses.append(
                        contracts.ConsumerStatus(
                            instance_id=instance_id,
                            kind=kind.name,
                            consumer_id=f"consumer:{kind.name}",
                            state="disabled",
                        )
                    )
                continue
            try:
                healths = kind.health(instance, now=now)
            except Exception:
                _log.exception("consumer_health_unavailable", instance_id=instance_id)
                continue
            statuses.extend(
                contracts.ConsumerStatus(
                    instance_id=instance_id,
                    kind=health.kind,
                    consumer_id=health.consumer_id,
                    state=health.state,
                    detail=health.detail,
                )
                for health in healths
            )
    return tuple(statuses)


def _runbook_ran_since(instance: Any, fire_key: str, instant: datetime) -> bool:
    from cruxible_core.service.runbooks import runbook_ran_since

    return runbook_ran_since(instance, fire_key, instant)


class ConsumerRunner:
    def __init__(self, manager: Any, *, kinds: Sequence[ConsumerKind] | None = None):
        self.manager = manager
        self.kinds = tuple(consumer_kinds() if kinds is None else kinds)
        self.daemon_id = uuid4().hex
        self.stop_event = threading.Event()
        self._wake_event = threading.Event()
        self.thread: threading.Thread | None = None
        self._executors: dict[str, ThreadPoolExecutor] = {}
        self._in_flight: set[tuple[str, str, str]] = set()
        self._in_flight_lock = threading.Lock()
        #: Per instance, when this runner began firing its internal Triggers.
        self._listening_since: dict[str, datetime] = {}
        self._listening_generation: dict[str, int] = {}

    def wake(self) -> None:
        """Wake the idle consumer loop immediately after a state change or work completion."""

        self._wake_event.set()

    def start(self) -> None:
        if self.thread is None or not self.thread.is_alive():
            from cruxible_core.server.config import get_disabled_consumers

            get_disabled_consumers()
            self.daemon_id = uuid4().hex
            # Every start listens afresh: timer instants that passed while this
            # runner was stopped are skipped, never caught up.
            self._listening_since = {}
            self._listening_generation = {}
            self.stop_event.clear()
            self._wake_event.clear()
            self._executors = {
                kind.name: ThreadPoolExecutor(
                    max_workers=kind.workers, thread_name_prefix=f"cruxible-consumer-{kind.name}"
                )
                for kind in self.kinds
            }
            self.thread = threading.Thread(
                target=Context().run,
                args=(self._run,),
                name="cruxible-consumer-runner",
                daemon=True,
            )
            self.thread.start()

    def close(self) -> None:
        self.stop_event.set()
        self._wake_event.set()
        if self.thread is not None:
            self.thread.join()
        for executor in self._executors.values():
            # Work already started finishes; nothing new starts once the runner stops.
            executor.shutdown(wait=True, cancel_futures=True)
        self._executors = {}

    @property
    def running(self) -> bool:
        """Whether this daemon's consumer loop is running now."""

        return self.thread is not None and self.thread.is_alive()

    def match_once(self, instance_id: str, instance: Any, *, now: datetime) -> bool:
        """Match every active kind on one instance and schedule its due work.

        Returns True when any trigger fired or any consumer work was scheduled.
        """

        # The live internal Triggers at the instance's accepted head fire here,
        # from when this runner began listening: what passed before is skipped.
        listening_since = self._listening_since.setdefault(instance_id, now)
        if instance_id not in self._listening_generation and hasattr(
            instance, "accepted_history_reader"
        ):
            with instance.accepted_history_reader() as history:
                self._listening_generation[instance_id] = history.sequence
        fired = evaluate_triggers(
            instance,
            now=now,
            listening_since=listening_since,
            listening_generation=self._listening_generation.get(instance_id),
            target_ran_since=lambda key, at: _runbook_ran_since(instance, key, at),
        )
        did_work = bool(fired)
        for kind in self.kinds:
            if not kind.active(instance):
                continue
            try:
                kind.match(instance, now=now, daemon_id=self.daemon_id)
                for work in kind.due(instance, now=now):
                    did_work = True
                    self._schedule(instance_id, kind, work)
            except Exception:
                _log.exception("consumer_match_incomplete", instance_id=instance_id, kind=kind.name)
        return did_work

    def _schedule(self, instance_id: str, kind: ConsumerKind, work: ConsumerWork) -> None:
        key = (instance_id, kind.name, work.key)
        with self._in_flight_lock:
            executor = self._executors.get(kind.name)
            if key in self._in_flight or executor is None:
                return
            self._in_flight.add(key)
        try:
            executor.submit(Context().run, self._run_work, key, instance_id, kind, work)
        except RuntimeError:
            # The pool is shutting down; the work stays due for the next start.
            with self._in_flight_lock:
                self._in_flight.discard(key)

    def _run_work(
        self, key: tuple[str, str, str], instance_id: str, kind: ConsumerKind, work: ConsumerWork
    ) -> None:
        try:
            kind.run(self.manager, instance_id, work, now=datetime.now(UTC))
        except Exception:
            # The kind retains retry or failed-target state for the next matching pass.
            _log.exception("consumer_work_incomplete", instance_id=instance_id, kind=kind.name)
        finally:
            with self._in_flight_lock:
                self._in_flight.discard(key)
            self.wake()

    @staticmethod
    def _next_timer_wait(instances: Sequence[Any], *, now: datetime, cap: float) -> float:
        wait = cap
        for instance in instances:
            try:
                triggers = internal_triggers(instance)
            except Exception:
                continue
            for item in triggers:
                if item.schedule.kind not in {"cadence", "cron"}:
                    continue
                try:
                    due = timer_due(item.schedule, accepted_at=item.accepted_at, last=now)
                except Exception:
                    continue
                delta = (due - now).total_seconds()
                if delta < wait:
                    wait = max(0.25, delta)
        return wait

    def _run(self) -> None:
        idle_wait = _MIN_IDLE_WAIT_SECONDS
        last_instances: tuple[str, ...] = ()
        while not self.stop_event.is_set():
            self._wake_event.clear()
            did_work = False
            checked_instances: list[Any] = []
            current_ids: list[str] = []
            try:
                records = get_registry().list_instances()
                for record in records:
                    if (
                        record.backend != GOVERNED_DAEMON_BACKEND
                        or not (Path(record.location) / "instance.json").is_file()
                    ):
                        continue
                    current_ids.append(record.instance_id)
                    try:
                        instance = self.manager.get(record.instance_id)
                        checked_instances.append(instance)
                        if self.match_once(record.instance_id, instance, now=datetime.now(UTC)):
                            did_work = True
                    except Exception:
                        _log.exception("consumer_runner_incomplete", instance_id=record.instance_id)
            except Exception:
                _log.exception("consumer_runner_registry_unavailable")
            ids_tuple = tuple(current_ids)
            with self._in_flight_lock:
                in_flight = bool(self._in_flight)
            if did_work or in_flight or ids_tuple != last_instances:
                idle_wait = _MIN_IDLE_WAIT_SECONDS
            else:
                idle_wait = min(idle_wait * 2.0, _MAX_IDLE_WAIT_SECONDS)
            last_instances = ids_tuple
            sleep_for = self._next_timer_wait(
                checked_instances, now=datetime.now(UTC), cap=idle_wait
            )
            if self.stop_event.is_set():
                break
            self._wake_event.wait(sleep_for)
