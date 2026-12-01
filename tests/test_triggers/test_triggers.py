"""Internal timer fires survive restarts and can be followed without replay or backfill."""

import sqlite3
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from cruxible_client.contracts.triggers import CadenceSchedule, CronSchedule
from cruxible_core.triggers import journal as trigger_journal
from cruxible_core.triggers.journal import (
    InternalTrigger,
    evaluate_triggers,
    journal_path,
    latest_sequence,
    schedule_deadline,
    trigger_events,
)

NOW = datetime(2026, 9, 29, tzinfo=UTC)


def _cadence(
    trigger: str, action: str, interval: timedelta, *, accepted_at: datetime = NOW
) -> InternalTrigger:
    return InternalTrigger(
        trigger,
        action,
        CadenceSchedule(interval_seconds=int(interval.total_seconds())),
        accepted_at=accepted_at,
    )


SWEEP = _cadence("Trigger:evidence-sweep", "evidence.sweep", timedelta(days=1))
RETRY = _cadence("Trigger:prediction-anchor-retry", "prediction.anchor_retry", timedelta(hours=1))
# The default Triggers a new instance is seeded with, as the journal reads them,
# both accepted at NOW.
CONFIG = (SWEEP, RETRY)


def instance(root: Path):  # type: ignore[no-untyped-def]
    return SimpleNamespace(
        root=root, descriptor=SimpleNamespace(storage=SimpleNamespace(exhaust="exhaust"))
    )


def fire(world, at, *, triggers=CONFIG, since=NOW):  # type: ignore[no-untyped-def]
    """Evaluate at ``at`` as a daemon that began listening at ``since``."""

    return evaluate_triggers(world, now=at, listening_since=since, triggers=triggers)


def test_a_new_timer_first_fires_one_interval_after_its_acceptance(tmp_path: Path) -> None:
    world = instance(tmp_path)
    assert trigger_events(world) == () and not journal_path(world).exists()
    # Never on sight: the first instant is acceptance plus one interval.
    assert fire(world, NOW) == ()
    assert fire(world, NOW + timedelta(minutes=59)) == ()
    (hourly,) = fire(world, NOW + timedelta(hours=1))
    assert (hourly.action, hourly.due_at) == ("prediction.anchor_retry", NOW + timedelta(hours=1))
    assert fire(world, NOW + timedelta(hours=1)) == ()
    # A late evaluation within one listening session delivers each instant once.
    late = fire(world, NOW + timedelta(hours=3, minutes=1))
    assert [event.due_at for event in late] == [
        NOW + timedelta(hours=2),
        NOW + timedelta(hours=3),
    ]


def test_instants_passed_while_no_daemon_listened_are_skipped_not_caught_up(
    tmp_path: Path,
) -> None:
    world = instance(tmp_path)
    fire(world, NOW + timedelta(hours=1))
    # Down for ten days; the restarted daemon listens from its own start.
    restarted = NOW + timedelta(days=10, minutes=30)
    assert fire(instance(tmp_path), restarted, since=restarted) == ()
    (retry,) = fire(world, NOW + timedelta(days=10, hours=1), since=restarted)
    assert retry.due_at == NOW + timedelta(days=10, hours=1)
    # Down again; the cadence keeps its own grid: the daily sweep falls due at
    # acceptance plus eleven days, exactly when the next daemon starts.
    eleven = fire(world, NOW + timedelta(days=11), since=NOW + timedelta(days=11))
    assert {(event.action, event.due_at) for event in eleven} == {
        ("evidence.sweep", NOW + timedelta(days=11)),
        ("prediction.anchor_retry", NOW + timedelta(days=11)),
    }


def test_a_resumed_cadence_ticks_on_its_grid_never_at_the_resume_itself() -> None:
    from cruxible_core.triggers.cadence import timer_due, timer_instants

    two_minutes = CadenceSchedule(interval_seconds=120)

    def due(last):  # type: ignore[no-untyped-def]
        return timer_due(two_minutes, accepted_at=NOW, last=last)

    def resumed_at(resume):  # type: ignore[no-untyped-def]
        """The first instant a reader resumed at `resume` reads: at or after it."""

        return next(
            timer_instants(
                two_minutes,
                accepted_at=NOW,
                after=resume - timedelta(microseconds=1),
                through=resume + timedelta(days=1),
            )
        )

    # The chain's next grid instant after its last fire, wherever in the interval
    # that fire was dispatched.
    assert due(NOW) == NOW + timedelta(minutes=2)
    assert due(NOW + timedelta(minutes=2, seconds=7)) == NOW + timedelta(minutes=4)
    # A resumed reader starts at the first grid instant at or after its resume:
    # a Line resumed at 00:09:30 next ticks at 00:10:00, never at 00:09:30 itself.
    assert resumed_at(NOW + timedelta(minutes=9, seconds=30)) == NOW + timedelta(minutes=10)
    # An instant exactly at the resume is on the grid and is the resumed range's.
    on_grid = NOW + timedelta(minutes=10)
    assert resumed_at(on_grid) == on_grid


def test_deadline_replacement_and_rearming_are_one_shot(tmp_path: Path) -> None:
    world = instance(tmp_path)
    schedule_deadline(world, "next.expire", NOW + timedelta(minutes=1))
    schedule_deadline(world, "next.expire", NOW + timedelta(minutes=2))
    assert fire(world, NOW + timedelta(minutes=1)) == ()
    (event,) = fire(world, NOW + timedelta(minutes=3))
    assert (event.action, event.due_at, event.fired_at) == (
        "next.expire",
        NOW + timedelta(minutes=2),
        NOW + timedelta(minutes=3),
    )
    assert fire(world, NOW + timedelta(minutes=4)) == ()
    schedule_deadline(world, "next.expire", NOW + timedelta(minutes=4))
    assert len(fire(world, NOW + timedelta(minutes=4))) == 1


def test_durable_ordered_journal_resumes_after_a_consumer_cursor(tmp_path: Path) -> None:
    world = instance(tmp_path)
    day = NOW + timedelta(days=1)
    fire(world, day, since=day)
    (page,) = trigger_events(world, limit=1)
    cursor = page.sequence
    fire(instance(tmp_path), day + timedelta(days=1), since=day + timedelta(days=1))
    remaining = trigger_events(instance(tmp_path), after=cursor)
    all_events = trigger_events(world)
    assert (page, *remaining) == all_events
    assert [event.sequence for event in all_events] == [1, 2, 3, 4]
    assert trigger_events(world, after=remaining[-1].sequence) == ()
    sweeps = trigger_events(world, action="evidence.sweep")
    assert (
        len(sweeps) == 2 and latest_sequence(world, action="evidence.sweep") == sweeps[-1].sequence
    )
    with sqlite3.connect(journal_path(world)) as connection:
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            connection.execute("DELETE FROM events")
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            connection.execute("UPDATE events SET action='other'")


def test_an_unknown_journal_is_retained_instead_of_rebuilt(tmp_path: Path) -> None:
    world = instance(tmp_path)
    day = NOW + timedelta(days=1)
    fire(world, day, since=day)
    with sqlite3.connect(journal_path(world)) as connection:
        connection.execute("PRAGMA user_version=42")
    with pytest.raises(ValueError, match="retain"):
        fire(world, day + timedelta(days=1), since=day)
    with sqlite3.connect(journal_path(world)) as connection:
        assert connection.execute("SELECT count(*) FROM events").fetchone() == (2,)


def test_a_journal_its_creator_has_not_committed_reads_as_none(tmp_path: Path) -> None:
    """A reader that opens the file between its creation and its schema commit
    (a daemon creating it as a request reads it) sees no journal, not a bad one."""

    from cruxible_core.triggers.journal import latest_sequence, trigger_events

    world = instance(tmp_path)
    path = journal_path(world)
    path.parent.mkdir(parents=True, exist_ok=True)
    sqlite3.connect(path).close()
    assert latest_sequence(world, action="next.expire") == 0
    assert trigger_events(world, after=0, action="next.expire", limit=1) == ()
    # A writer still creates the schema in it.
    fire(world, NOW + timedelta(days=1), since=NOW + timedelta(days=1))
    with sqlite3.connect(path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone() == (9,)


def test_timer_state_follows_the_accepted_trigger_set(tmp_path: Path) -> None:
    world = instance(tmp_path)
    (first,) = fire(world, NOW + timedelta(days=1), triggers=(SWEEP,))
    assert (first.action, first.trigger) == ("evidence.sweep", "Trigger:evidence-sweep")
    # A Trigger accepted later fires first one interval after its own acceptance.
    added = _cadence(
        "Trigger:sweep-often",
        "evidence.sweep",
        timedelta(minutes=10),
        accepted_at=NOW + timedelta(days=1, minutes=1),
    )
    both = (SWEEP, added)
    assert fire(world, NOW + timedelta(days=1, minutes=5), triggers=both) == ()
    (fired,) = fire(world, NOW + timedelta(days=1, minutes=11), triggers=both)
    assert (fired.trigger, fired.due_at) == (
        "Trigger:sweep-often",
        NOW + timedelta(days=1, minutes=11),
    )
    # A successor schedule starts from its own acceptance, never from the old grid.
    replaced_at = NOW + timedelta(days=1, hours=2, minutes=30)
    hourly = _cadence(
        "Trigger:evidence-sweep", "evidence.sweep", timedelta(hours=1), accepted_at=replaced_at
    )
    assert fire(world, replaced_at + timedelta(minutes=59), triggers=(hourly,)) == ()
    (rescheduled,) = fire(world, replaced_at + timedelta(hours=1), triggers=(hourly,))
    assert (rescheduled.trigger, rescheduled.due_at) == (
        "Trigger:evidence-sweep",
        replaced_at + timedelta(hours=1),
    )
    # A removed Trigger stops; the one that stays keeps its own grid.
    later = fire(world, NOW + timedelta(days=1, hours=5, minutes=1), triggers=(added,))
    assert {event.trigger for event in later} == {"Trigger:sweep-often"}


def test_a_deadline_cannot_take_the_name_of_a_trigger_action(tmp_path: Path) -> None:
    world = instance(tmp_path)
    for name in ("", "evidence.sweep", "prediction.anchor_retry"):
        with pytest.raises(ValueError, match="distinct from Trigger actions"):
            schedule_deadline(world, name, NOW)
    schedule_deadline(world, "next.expire", NOW)
    (event,) = fire(world, NOW, triggers=())
    assert (event.action, event.trigger) == ("next.expire", None)


def test_runner_fires_before_matching_consumers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cruxible_core.consumers.runner import ConsumerRunner

    world = instance(tmp_path)
    seen = []
    kind = SimpleNamespace(
        name="probe",
        active=lambda _: True,
        match=lambda world, **_: seen.extend(trigger_events(world)),
        due=lambda *_a, **_k: (),
    )
    runner = ConsumerRunner(SimpleNamespace(), kinds=(kind,))
    # The runner fires the live internal Triggers at the instance's accepted head.
    # Both accepted a day before the runner starts: it fires what falls due at its
    # own start, never the instants before it.
    accepted_earlier = tuple(replace(item, accepted_at=NOW - timedelta(days=1)) for item in CONFIG)
    monkeypatch.setattr(trigger_journal, "internal_triggers", lambda _instance: accepted_earlier)
    runner.match_once("instance", world, now=NOW)
    assert len(seen) == 2


def test_an_idle_tick_uses_only_a_read_connection_without_a_writer_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = instance(tmp_path)
    schedule_deadline(world, "next.expire", NOW + timedelta(minutes=1))
    statements = []
    connections = []
    connect = sqlite3.connect

    def observed(*args, **kwargs):  # type: ignore[no-untyped-def]
        connections.append((args, kwargs))
        connection = connect(*args, **kwargs)
        connection.set_trace_callback(statements.append)
        return connection

    monkeypatch.setattr(sqlite3, "connect", observed)
    # An operator can hold the writer lock while an idle tick reads.
    with connect(journal_path(world), timeout=0.1) as writer:
        writer.execute("BEGIN IMMEDIATE")
        for seconds in (0, 1, 59):
            assert fire(world, NOW + timedelta(seconds=seconds)) == ()
    assert len(connections) == 3
    assert all(args[0].endswith("?mode=ro") and kwargs["uri"] for args, kwargs in connections)
    assert "BEGIN IMMEDIATE" not in statements
    assert not any("synchronous" in statement.lower() for statement in statements)
    assert not any(statement.startswith(("INSERT", "UPDATE", "DELETE")) for statement in statements)


def test_due_triggers_are_rechecked_after_the_read_before_firing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cruxible_core.triggers import journal

    world = instance(tmp_path)
    schedule_deadline(world, "next.expire", NOW + timedelta(minutes=1))
    due = journal._due_timers
    replaced = []

    def replace_after_read(connection, **kwargs):  # type: ignore[no-untyped-def]
        pending = due(connection, **kwargs)
        if pending and not replaced:
            replaced.append(True)
            # Finish the read before an operator replaces the deadline.
            connection.commit()
            schedule_deadline(world, "next.expire", NOW + timedelta(minutes=2))
        return pending

    monkeypatch.setattr(journal, "_due_timers", replace_after_read)
    assert fire(world, NOW + timedelta(minutes=1)) == ()
    (event,) = fire(world, NOW + timedelta(minutes=2))
    assert event.action == "next.expire" and event.due_at == NOW + timedelta(minutes=2)


def test_restarting_the_same_runner_skips_the_ticks_it_missed_while_stopped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cruxible_core.consumers import runner as runner_module
    from cruxible_core.consumers.runner import ConsumerRunner

    world = instance(tmp_path)
    hourly = (replace(RETRY, accepted_at=NOW - timedelta(hours=1)),)
    monkeypatch.setattr(trigger_journal, "internal_triggers", lambda _instance: hourly)
    # The loop thread reads no registry: it must not see a real state root.
    monkeypatch.setattr(
        runner_module, "get_registry", lambda: SimpleNamespace(list_instances=lambda: ())
    )
    runner = ConsumerRunner(SimpleNamespace(), kinds=())
    runner.start()
    runner.match_once("instance", world, now=NOW)
    assert [event.due_at for event in trigger_events(world)] == [NOW]
    runner.close()
    # Stopped for four hours, then started again in place.
    runner.start()
    try:
        runner.match_once("instance", world, now=NOW + timedelta(hours=4, minutes=30))
        assert [event.due_at for event in trigger_events(world)] == [NOW]
        runner.match_once("instance", world, now=NOW + timedelta(hours=5))
    finally:
        runner.close()
    assert [event.due_at for event in trigger_events(world)] == [NOW, NOW + timedelta(hours=5)]


def test_generation_fires_coalesce_and_restart_skips_offline_accepts(tmp_path: Path) -> None:
    from contextlib import contextmanager

    from cruxible_client.contracts.triggers import GenerationAcceptedSchedule

    world = instance(tmp_path)
    head = [2]

    @contextmanager
    def history():
        yield SimpleNamespace(
            sequence=head[0], generation=lambda sequence: SimpleNamespace(git_oid=str(sequence))
        )

    world.accepted_history_reader = history
    world.accepted_evaluation_time = lambda oid: NOW + timedelta(seconds=int(oid))
    trigger = InternalTrigger(
        "Trigger:floor",
        "floor.refresh",
        GenerationAcceptedSchedule(),
        accepted_at=NOW + timedelta(seconds=2),
        accepted_generation=2,
        version="v1",
    )
    assert fire(world, NOW + timedelta(seconds=2), triggers=(trigger,), since=NOW) == ()
    # One record covers a burst, not one record per accepted generation.
    head[0] = 5
    (event,) = fire(world, NOW + timedelta(seconds=6), triggers=(trigger,), since=NOW)
    assert (event.action, event.due_at) == ("floor.refresh", NOW + timedelta(seconds=5))
    assert fire(world, NOW + timedelta(seconds=7), triggers=(trigger,), since=NOW) == ()
    head[0] = 8
    restart = NOW + timedelta(seconds=9)
    assert fire(world, restart, triggers=(trigger,), since=restart) == ()
    head[0] = 9
    assert len(fire(world, restart + timedelta(seconds=1), triggers=(trigger,), since=restart)) == 1
    # A successor starts at its own acceptance, even with retained coverage.
    successor = replace(
        trigger, accepted_generation=10, accepted_at=NOW + timedelta(seconds=10), version="v2"
    )
    head[0] = 10
    assert fire(world, NOW + timedelta(seconds=11), triggers=(successor,), since=restart) == ()


def test_version_two_journal_migrates_in_place_without_losing_fires(tmp_path: Path) -> None:
    world = instance(tmp_path)
    fire(world, NOW + timedelta(hours=1))
    events = trigger_events(world)
    with sqlite3.connect(journal_path(world)) as connection:
        timers = connection.execute("SELECT * FROM timers").fetchall()
        connection.execute("DROP TABLE generations")
        connection.execute("PRAGMA user_version=2")
    assert trigger_events(world) == events
    schedule_deadline(world, "next.expire", NOW + timedelta(hours=2))
    with sqlite3.connect(journal_path(world)) as connection:
        assert connection.execute("PRAGMA user_version").fetchone() == (9,)
        assert connection.execute("SELECT * FROM timers").fetchall() == timers
    assert trigger_events(world) == events


def test_version_three_journal_gains_the_kit_resume_tables_in_place(tmp_path: Path) -> None:
    world = instance(tmp_path)
    fire(world, NOW + timedelta(hours=1))
    events = trigger_events(world)
    with sqlite3.connect(journal_path(world)) as connection:
        connection.execute("DROP TABLE kit_resume_waits")
        connection.execute("DROP TABLE kit_resumes")
        connection.execute("PRAGMA user_version=3")
    # A reader of the older journal still reads it; the next writer upgrades it.
    assert trigger_events(world) == events
    schedule_deadline(world, "next.expire", NOW + timedelta(hours=2))
    with sqlite3.connect(journal_path(world)) as connection:
        assert connection.execute("PRAGMA user_version").fetchone() == (9,)
        assert connection.execute("SELECT count(*) FROM kit_resumes").fetchone() == (0,)
    assert trigger_events(world) == events


def test_version_four_journal_without_runbook_fires_migrates_with_empty_runbook_progress(
    tmp_path: Path,
) -> None:
    """D-R36: Runbook progress starts with v6; a v4 journal gains it, empty."""

    from cruxible_core.triggers.journal import pending_runbook_fires

    world = instance(tmp_path)
    fire(world, NOW + timedelta(hours=1))
    events = trigger_events(world)
    with sqlite3.connect(journal_path(world)) as connection:
        connection.execute("DROP TABLE runbook_fires")
        connection.execute("PRAGMA user_version=4")
    # A reader of the v4 journal still reads it and sees no Runbook progress.
    assert trigger_events(world) == events
    assert pending_runbook_fires(world) == ()
    schedule_deadline(world, "next.expire", NOW + timedelta(hours=2))
    with sqlite3.connect(journal_path(world)) as connection:
        assert connection.execute("PRAGMA user_version").fetchone() == (9,)
        assert connection.execute("SELECT count(*) FROM runbook_fires").fetchone() == (0,)
    assert trigger_events(world) == events
    assert pending_runbook_fires(world) == ()


def test_version_four_journal_holding_runbook_fires_refuses_to_migrate(tmp_path: Path) -> None:
    """No released journal before v6 can hold a Runbook fire; one that does is refused.

    Its progress was never recorded by a v6 journal, so migrating could only guess
    whether its fires completed: the writer refuses typed, and the journal is left
    exactly as it was (still v4, still readable).
    """

    from cruxible_core.triggers.journal import TriggerJournalMigrationRefused

    world = instance(tmp_path)
    fire(world, NOW + timedelta(hours=1))
    with sqlite3.connect(journal_path(world)) as connection:
        connection.execute(
            "INSERT INTO events(action,trigger_id,due_at,fired_at,occurrence) "
            "VALUES ('runbook:test.rb','Trigger:t',?,?,'tick:0')",
            (NOW.isoformat(), NOW.isoformat()),
        )
        connection.execute("DROP TABLE runbook_fires")
        connection.execute("PRAGMA user_version=4")
    events = trigger_events(world)
    with pytest.raises(TriggerJournalMigrationRefused) as refused:
        schedule_deadline(world, "next.expire", NOW + timedelta(hours=2))
    assert refused.value.code == "cruxible.trigger_journal.migration_refused"
    with sqlite3.connect(journal_path(world)) as connection:
        assert connection.execute("PRAGMA user_version").fetchone() == (4,)
        assert connection.execute(
            "SELECT count(*) FROM sqlite_master WHERE name='runbook_fires'"
        ).fetchone() == (0,)
        assert connection.execute("SELECT count(*) FROM deadlines").fetchone() == (0,)
    assert trigger_events(world) == events


#: The runbook_fires shape a version-5 journal had before the claimed plan (02ba1aa12).
_V5_RUNBOOK_FIRES = (
    "CREATE TABLE runbook_fires (fire_key TEXT PRIMARY KEY, latest INTEGER NOT NULL, "
    "started INTEGER NOT NULL DEFAULT 0, covered INTEGER NOT NULL DEFAULT 0) STRICT"
)


def _as_v5_without_plans(world: object, *, with_runbook_fire: bool) -> None:
    with sqlite3.connect(journal_path(world)) as connection:
        if with_runbook_fire:
            connection.execute(
                "INSERT INTO events(action,trigger_id,due_at,fired_at,occurrence) "
                "VALUES ('runbook:test.rb','Trigger:t',?,?,'tick:0')",
                (NOW.isoformat(), NOW.isoformat()),
            )
        connection.execute("DROP TABLE runbook_fires")
        connection.execute("DROP TABLE runbook_steps")
        connection.execute(_V5_RUNBOOK_FIRES)
        if with_runbook_fire:
            connection.execute(
                "INSERT INTO runbook_fires(fire_key,latest) VALUES ('runbook:test.rb',2)"
            )
        connection.execute("PRAGMA user_version=5")


def test_a_v5_journal_without_plan_columns_gains_them_when_it_holds_no_runbook_fire(
    tmp_path: Path,
) -> None:
    """A journal an earlier v5 build wrote migrates to the claimed-plan shape, typed."""

    from cruxible_core.triggers.journal import claim_runbook_fire, pending_runbook_fires

    world = instance(tmp_path)
    fire(world, NOW + timedelta(hours=1))
    events = trigger_events(world)
    _as_v5_without_plans(world, with_runbook_fire=False)
    assert pending_runbook_fires(world) == ()
    schedule_deadline(world, "next.expire", NOW + timedelta(hours=2))
    with sqlite3.connect(journal_path(world)) as connection:
        assert connection.execute("PRAGMA user_version").fetchone() == (9,)
        columns = {row[1] for row in connection.execute("PRAGMA table_info(runbook_fires)")}
        assert {"plan_digest", "plan"} <= columns
        assert connection.execute("SELECT count(*) FROM runbook_steps").fetchone() == (0,)
    assert trigger_events(world) == events
    # The claim path the earlier shape failed on (no such column) now just finds nothing.
    assert claim_runbook_fire(world, "runbook:test.rb", plan=lambda: ("d", b"p")) is None


def test_a_v5_journal_without_plan_columns_holding_a_runbook_fire_refuses_typed(
    tmp_path: Path,
) -> None:
    from cruxible_core.triggers.journal import TriggerJournalMigrationRefused

    world = instance(tmp_path)
    fire(world, NOW + timedelta(hours=1))
    _as_v5_without_plans(world, with_runbook_fire=True)
    events = trigger_events(world)
    with pytest.raises(TriggerJournalMigrationRefused):
        schedule_deadline(world, "next.expire", NOW + timedelta(hours=2))
    with sqlite3.connect(journal_path(world)) as connection:
        assert connection.execute("PRAGMA user_version").fetchone() == (5,)
        columns = {row[1] for row in connection.execute("PRAGMA table_info(runbook_fires)")}
        assert "plan" not in columns
    assert trigger_events(world) == events


@pytest.mark.parametrize("second,expected", [(-1, 0), (0, 1), (12345, 24691), (2**18, 2**18)])
def test_generation_time_lookup_bisects_and_keeps_the_last_equal_instant(
    tmp_path, second, expected
):
    from contextlib import contextmanager

    from cruxible_core.triggers.journal import generation_at

    world = instance(tmp_path)
    calls = []

    @contextmanager
    def history():
        yield SimpleNamespace(
            sequence=2**18, generation=lambda sequence: SimpleNamespace(git_oid=str(sequence))
        )

    def evaluation_time(oid):
        calls.append(oid)
        return NOW + timedelta(seconds=int(oid) // 2)

    world.accepted_history_reader = history
    world.accepted_evaluation_time = evaluation_time
    assert generation_at(world, NOW + timedelta(seconds=second)) == expected
    assert len(calls) <= 20


@pytest.mark.parametrize("offsets,second,expected", [((5, 1, 4, 3), 2, 1), ((0, 1, 7, 2, 4), 3, 3)])
def test_out_of_order_generation_times_fall_back_without_stopping_trigger_ticks(
    tmp_path, offsets, second, expected
):
    from contextlib import contextmanager

    from cruxible_client.contracts.triggers import GenerationAcceptedSchedule
    from cruxible_core.triggers.journal import generation_at

    world = instance(tmp_path)

    @contextmanager
    def history():
        yield SimpleNamespace(
            sequence=len(offsets) - 1,
            generation=lambda sequence: SimpleNamespace(git_oid=str(sequence)),
        )

    world.accepted_history_reader = history
    world.accepted_evaluation_time = lambda oid: NOW + timedelta(seconds=offsets[int(oid)])
    listening_since = NOW + timedelta(seconds=second)
    assert generation_at(world, listening_since) == expected
    trigger = InternalTrigger(
        "Trigger:floor",
        "floor.refresh",
        GenerationAcceptedSchedule(),
        accepted_at=NOW,
        accepted_generation=0,
        version="v1",
    )
    assert (
        len(fire(world, NOW + timedelta(seconds=10), triggers=(trigger,), since=listening_since))
        == 1
    )
    assert (
        fire(world, NOW + timedelta(seconds=11), triggers=(trigger,), since=listening_since) == ()
    )


# Missed instants (ruling 7, 2026-11-16): the first evaluation after a restart
# records, per authored timer, the instants that fell due while no daemon ran.

NIGHTLY = InternalTrigger(
    "Trigger:nightly-maintain",
    "runbook:maintain",
    CronSchedule(expression="0 2 * * *"),
    accepted_at=NOW,
)
HOURLY = _cadence("Trigger:sweep-hourly", "evidence.sweep", timedelta(hours=1))


def test_a_restart_records_each_authored_timers_missed_instants_once(tmp_path: Path) -> None:
    from cruxible_core.triggers.journal import MissedInstants, missed_trigger_instants

    world = instance(tmp_path)
    triggers = (*CONFIG, NIGHTLY, HOURLY)
    fire(world, NOW + timedelta(hours=1), triggers=triggers)
    assert missed_trigger_instants(world) == ()

    # Down from 01:00 to day 3 at 05:30: three nightly runs and 52 hourly ticks fell due.
    restart = NOW + timedelta(days=3, hours=5, minutes=30)
    assert fire(world, restart, triggers=triggers, since=restart) == ()
    recorded = missed_trigger_instants(world)
    assert recorded == (
        MissedInstants(
            "Trigger:nightly-maintain",
            "runbook:maintain",
            restart,
            NOW + timedelta(hours=2),
            NOW + timedelta(days=3, hours=2),
            4,
        ),
        MissedInstants(
            "Trigger:sweep-hourly",
            "evidence.sweep",
            restart,
            NOW + timedelta(hours=2),
            NOW + timedelta(days=3, hours=5),
            76,
        ),
    )
    # The seeded housekeeping Triggers are never recorded, and nothing is fired late.
    assert {event.trigger for event in trigger_events(world)} == {
        "Trigger:prediction-anchor-retry",
        "Trigger:sweep-hourly",
    }
    assert all(event.due_at <= NOW + timedelta(hours=1) for event in trigger_events(world))
    # Later ticks under the same daemon add nothing, and fire on schedule again.
    (*_, tick) = fire(world, NOW + timedelta(days=3, hours=6), triggers=triggers, since=restart)
    assert tick.due_at == NOW + timedelta(days=3, hours=6)
    assert missed_trigger_instants(world) == recorded

    # A later restart's missed instants replace that timer's earlier record; a
    # timer that missed nothing this time keeps its own (`next` drops it once
    # its target has run since).
    again = NOW + timedelta(days=3, hours=8, minutes=15)
    fire(world, again, triggers=triggers, since=again)
    assert [
        (item.trigger, item.count, item.restarted_at) for item in missed_trigger_instants(world)
    ] == [("Trigger:nightly-maintain", 4, restart), ("Trigger:sweep-hourly", 2, again)]


def test_a_restart_that_missed_nothing_writes_nothing(tmp_path: Path) -> None:
    from cruxible_core.triggers.journal import missed_trigger_instants

    world = instance(tmp_path)
    triggers = (NIGHTLY,)
    fire(world, NOW + timedelta(hours=2), triggers=triggers)
    before = journal_path(world).read_bytes()
    # Down from 02:00 to 03:00: the nightly instant was not due in between.
    restart = NOW + timedelta(hours=3)
    assert fire(world, restart, triggers=triggers, since=restart) == ()
    assert journal_path(world).read_bytes() == before
    assert missed_trigger_instants(world) == ()


def test_a_version_six_journal_gains_the_missed_table_in_place(tmp_path: Path) -> None:
    from cruxible_core.triggers.journal import missed_trigger_instants

    world = instance(tmp_path)
    fire(world, NOW + timedelta(hours=1), triggers=(HOURLY,))
    events = trigger_events(world)
    with sqlite3.connect(journal_path(world)) as connection:
        connection.execute("DROP TABLE missed")
        connection.execute("PRAGMA user_version=6")
    assert missed_trigger_instants(world) == ()
    restart = NOW + timedelta(hours=4, minutes=30)
    fire(world, restart, triggers=(HOURLY,), since=restart)
    with sqlite3.connect(journal_path(world)) as connection:
        assert connection.execute("PRAGMA user_version").fetchone() == (9,)
    assert [(item.trigger, item.count) for item in missed_trigger_instants(world)] == [
        ("Trigger:sweep-hourly", 3)
    ]
    assert trigger_events(world) == events


def test_a_cadence_gap_is_counted_without_walking_its_grid() -> None:
    from cruxible_core.triggers.cadence import timer_gap, timer_instants

    every_minute = CadenceSchedule(interval_seconds=60)
    after, through = NOW + timedelta(seconds=30), NOW + timedelta(days=30)
    walked = list(timer_instants(every_minute, accepted_at=NOW, after=after, through=through))
    assert timer_gap(every_minute, accepted_at=NOW, after=after, through=through) == (
        walked[0],
        walked[-1],
        len(walked),
    )
    hourly_cron = CronSchedule(expression="0 * * * *")
    assert timer_gap(hourly_cron, accepted_at=NOW, after=NOW, through=NOW + timedelta(hours=3)) == (
        NOW + timedelta(hours=1),
        NOW + timedelta(hours=3),
        3,
    )
    assert timer_gap(every_minute, accepted_at=NOW, after=NOW, through=NOW) is None


@pytest.mark.parametrize("ran", [False, True])
def test_missed_instants_accumulate_until_the_target_runs(tmp_path: Path, ran: bool) -> None:
    """A second outage before the target runs adds to the first: the earliest
    instant, the latest instant and the summed count; once it ran, it replaces."""

    from cruxible_core.triggers.journal import missed_trigger_instants

    world = instance(tmp_path)
    asked: list[tuple[str, datetime]] = []

    def target_ran_since(key: str, at: datetime) -> bool:
        asked.append((key, at))
        return ran

    def restart(at: datetime) -> None:
        evaluate_triggers(
            world,
            now=at,
            listening_since=at,
            triggers=(NIGHTLY,),
            target_ran_since=target_ran_since,
        )

    evaluate_triggers(world, now=NOW + timedelta(hours=3), listening_since=NOW, triggers=(NIGHTLY,))
    first = NOW + timedelta(days=2, hours=3)  # missed day 1 and day 2 at 02:00
    restart(first)
    restart(NOW + timedelta(days=4, hours=3))  # missed day 3 and day 4
    (row,) = missed_trigger_instants(world)
    assert asked == [("runbook:maintain", first)]
    assert row.last_due == NOW + timedelta(days=4, hours=2)
    assert row.restarted_at == NOW + timedelta(days=4, hours=3)
    if ran:
        assert (row.first_due, row.count) == (NOW + timedelta(days=3, hours=2), 2)
    else:
        assert (row.first_due, row.count) == (NOW + timedelta(days=1, hours=2), 4)


def test_an_actions_missed_instants_reconcile_on_its_own_fires(tmp_path: Path) -> None:
    from cruxible_core.triggers.journal import missed_trigger_instants

    world = instance(tmp_path)
    daily = _cadence("Trigger:sweep-daily", "evidence.sweep", timedelta(days=1))
    fire(world, NOW + timedelta(days=1), triggers=(daily,))
    fire(
        world,
        NOW + timedelta(days=3, hours=1),
        triggers=(daily,),
        since=NOW + timedelta(days=3, hours=1),
    )
    # Down again before the action fired: the count adds up.
    again = NOW + timedelta(days=5, hours=1)
    fire(world, again, triggers=(daily,), since=again)
    (row,) = missed_trigger_instants(world)
    assert (row.first_due, row.last_due, row.count) == (
        NOW + timedelta(days=2),
        NOW + timedelta(days=5),
        4,
    )


def test_a_retargeted_trigger_owes_nothing_for_its_predecessors_instants(tmp_path: Path) -> None:
    """Review finding 2: a successor version (here aimed at another Runbook) starts
    its own record; the old target's count is never relabelled as the new one's."""

    from cruxible_core.triggers.journal import missed_trigger_instants

    world = instance(tmp_path)
    asked: list[str] = []

    def target_ran_since(key: str, at: datetime) -> bool:
        asked.append(key)
        return False

    old = replace(NIGHTLY, version="sha256:" + "1" * 64)
    evaluate_triggers(world, now=NOW + timedelta(hours=3), listening_since=NOW, triggers=(old,))
    first = NOW + timedelta(days=2, hours=3)
    evaluate_triggers(world, now=first, listening_since=first, triggers=(old,))
    successor = replace(old, action="runbook:other", version="sha256:" + "2" * 64)
    again = NOW + timedelta(days=3, hours=3)
    evaluate_triggers(
        world,
        now=again,
        listening_since=again,
        triggers=(successor,),
        target_ran_since=target_ran_since,
    )
    (row,) = missed_trigger_instants(world)
    assert (row.action, row.version, row.count) == ("runbook:other", successor.version, 1)
    assert row.first_due == NOW + timedelta(days=3, hours=2)
    assert asked == []


def test_a_version_seven_journal_gains_the_missed_version_in_place(tmp_path: Path) -> None:
    from cruxible_core.triggers.journal import missed_trigger_instants

    world = instance(tmp_path)
    fire(world, NOW + timedelta(hours=1), triggers=(HOURLY,))
    restart = NOW + timedelta(hours=4, minutes=30)
    fire(world, restart, triggers=(HOURLY,), since=restart)
    with sqlite3.connect(journal_path(world)) as connection:
        connection.execute("ALTER TABLE missed DROP COLUMN version")
        connection.execute("PRAGMA user_version=7")
    assert [row.version for row in missed_trigger_instants(world)] == [""]
    schedule_deadline(world, "next.expire", NOW + timedelta(days=1))
    with sqlite3.connect(journal_path(world)) as connection:
        assert connection.execute("PRAGMA user_version").fetchone() == (9,)
    assert [row.count for row in missed_trigger_instants(world)] == [3]


def test_an_unserved_actions_timer_records_no_missed_instants(tmp_path: Path) -> None:
    """Review finding 4: an accepted Trigger aimed at curation.detect (not served in
    0.5.0) is still read for history, but nothing would run it, so its outage is
    never recorded or offered as `action run curation.detect`."""

    from cruxible_core.triggers.journal import missed_trigger_instants

    world = instance(tmp_path)
    curation = _cadence("Trigger:curation-hourly", "curation.detect", timedelta(hours=1))
    fire(world, NOW + timedelta(hours=1), triggers=(curation, HOURLY))
    restart = NOW + timedelta(hours=4, minutes=30)
    fire(world, restart, triggers=(curation, HOURLY), since=restart)
    assert [row.trigger for row in missed_trigger_instants(world)] == ["Trigger:sweep-hourly"]


def test_a_version_eight_journal_gains_runbook_steps_occurrence_index_in_place(
    tmp_path: Path,
) -> None:
    from cruxible_core.triggers.journal import is_runbook_step_occurrence, record_runbook_step

    world = instance(tmp_path)
    record_runbook_step(
        world,
        "runbook:test.rb",
        1,
        1,
        target="Line:test.a",
        occurrence_id="sha256:" + "a" * 64,
    )
    with sqlite3.connect(journal_path(world)) as connection:
        connection.execute("DROP INDEX IF EXISTS runbook_steps_by_occurrence")
        connection.execute("PRAGMA user_version=8")
    assert is_runbook_step_occurrence(world, "sha256:" + "a" * 64) is True
    assert is_runbook_step_occurrence(world, "sha256:" + "b" * 64) is False
    schedule_deadline(world, "next.expire", NOW + timedelta(days=1))
    with sqlite3.connect(journal_path(world)) as connection:
        assert connection.execute("PRAGMA user_version").fetchone() == (9,)
        idx = connection.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type='index' AND name='runbook_steps_by_occurrence'"
        ).fetchone()
        assert idx == ("runbook_steps_by_occurrence",)
