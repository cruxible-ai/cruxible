"""The scale guard's counters count what they claim: focused checks on scratch databases.

No world is built here. Each check opens a window over a scratch root and runs
one shape of work the guard must see (or must refuse to guess about). SQL work
is measured, not inferred: ``sql_vm_steps`` is the VM instructions SQLite ran on
the measuring thread, so a walk over a growing table grows with it, while a seek
(unique or not) that returns a fixed handful of rows stays flat at any size. The
growth checks hold each shape to the guard's own rule and slack, SMALL against a
table ten times its size, as the guard's worlds are.
"""

from __future__ import annotations

import gc
import sqlite3
import subprocess
import sys
import threading
import weakref
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from tests.test_scale import _counters
from tests.test_scale._counters import Window, counting, enumerations_counted_as, trace_sqlite
from tests.test_scale.test_scale_guard import RATIO, SLACK

ROWS = 50
#: The guard's LARGE world holds about ten times SMALL's rows.
SIZES = (ROWS, 10 * ROWS)
SCAN = "SELECT * FROM claims WHERE value LIKE '%9'"


@pytest.fixture
def root(tmp_path: Path) -> Iterator[Path]:
    with trace_sqlite(tmp_path):
        yield tmp_path


def _claims(root: Path, *, rows: int = ROWS, name: str = "state.sqlite3") -> sqlite3.Connection:
    """``rows`` Claims, five to a group: ``grp`` is a non-unique key with a fixed fan-out."""

    connection = sqlite3.connect(root / name, isolation_level=None)
    connection.executescript(
        """
        CREATE TABLE claims(
            id INTEGER PRIMARY KEY, claim_id TEXT UNIQUE, value TEXT, other INT, grp TEXT
        );
        CREATE INDEX claims_grp ON claims(grp);
        """
    )
    connection.executemany(
        "INSERT INTO claims(claim_id, value, other, grp) VALUES (?,?,?,?)",
        [(f"CLM-{n:05d}", f"value {n}", n % 7, f"g{n // 5}") for n in range(rows)],
    )
    return connection


def _run(root: Path, connection: sqlite3.Connection, *sql: str) -> Window:
    with counting(root) as window:
        for statement in sql:
            connection.execute(statement).fetchall()
    return window


def _steps(window: Window) -> int:
    assert window.unexplained == [], window.unexplained
    return window.counts["sql_vm_steps"]


def _sizes(root: Path, setup: str | None = None) -> list[sqlite3.Connection]:
    connections = []
    for rows in SIZES:
        connection = _claims(root, rows=rows, name=f"claims-{rows}.sqlite3")
        if setup is not None:
            connection.executescript(setup)
        connections.append(connection)
    return connections


def _grows(small: int, large: int) -> bool:
    return large > small * RATIO + SLACK["sql_vm_steps"]


def _measured(root: Path, connections: list[sqlite3.Connection], *sql: str) -> list[int]:
    return [_steps(_run(root, connection, *sql)) for connection in connections]


# -- what the rule must reject ---------------------------------------------------------


@pytest.mark.parametrize(
    "statement",
    [
        SCAN,
        "SELECT * FROM claims AS c WHERE c.other = 3",
        "SELECT id FROM claims WHERE claim_id > 'CLM-00002'",
        # A sort over a column no index orders: every row is fed to the sorter.
        "SELECT id FROM claims ORDER BY value LIMIT 1",
        "SELECT c.id FROM claims c WHERE c.value = 'absent' ORDER BY c.claim_id LIMIT 1",
        "SELECT count(DISTINCT other) FROM claims",
        "WITH recent AS (SELECT * FROM claims WHERE id > 1) SELECT max(value) FROM recent",
    ],
)
def test_a_scan_or_range_over_a_growing_table_fails_the_rule(root: Path, statement: str) -> None:
    small, large = _measured(root, _sizes(root), statement)
    assert _grows(small, large), (statement, small, large)


def test_a_write_that_walks_a_growing_table_fails_the_rule(root: Path) -> None:
    update = "UPDATE claims SET other = other + 1 WHERE other = 3"
    small, large = _measured(root, _sizes(root), update)
    assert _grows(small, large), (small, large)


def test_a_foreign_key_check_that_walks_the_child_table_fails_the_rule(root: Path) -> None:
    setup = """
        PRAGMA foreign_keys = ON;
        CREATE TABLE groups(name TEXT PRIMARY KEY);
        INSERT INTO groups VALUES ('x'), ('y');
        CREATE TABLE members(claim INT, grp TEXT REFERENCES groups(name));
        INSERT INTO members SELECT id, 'y' FROM claims;
    """
    # members.grp has no index: deleting a parent row walks every member.
    small, large = _measured(root, _sizes(root, setup), "DELETE FROM groups WHERE name = 'x'")
    assert _grows(small, large), (small, large)


# -- what the rule must let through ----------------------------------------------------


@pytest.mark.parametrize(
    "statement",
    [
        "SELECT * FROM claims WHERE claim_id = 'CLM-00007'",
        "SELECT * FROM claims WHERE id = 7",
        "SELECT value FROM claims WHERE claim_id IN ('CLM-00001', 'CLM-00009', 'CLM-00011')",
        "SELECT max(claim_id) FROM claims",
        # An ordered walk that stops after a fixed number of rows is bounded however long.
        "SELECT id FROM claims WHERE claim_id LIKE 'CLM-%' ORDER BY claim_id DESC LIMIT 1 "
        "OFFSET 40",
        "UPDATE claims SET value = 'w' WHERE id = 3",
        "INSERT INTO claims(claim_id, value, other, grp) VALUES ('CLM-new', 'v', 1, 'gx')",
        "DELETE FROM claims WHERE claim_id = 'CLM-00004'",
    ],
)
def test_a_seek_point_write_or_fixed_walk_passes_and_is_flat(root: Path, statement: str) -> None:
    small, large = _measured(root, _sizes(root), statement)
    assert small == large and not _grows(small, large), (statement, small, large)


@pytest.mark.parametrize(
    "statement",
    [
        "SELECT * FROM claims WHERE grp = 'g3'",
        "SELECT id FROM claims WHERE grp = 'g3' ORDER BY claim_id",
        "SELECT count(*) FROM claims WHERE grp = 'g3'",
    ],
)
def test_a_non_unique_equality_over_a_fixed_handful_passes_and_is_flat(
    root: Path, statement: str
) -> None:
    small, large = _measured(root, _sizes(root), statement)
    assert small == large and not _grows(small, large), (statement, small, large)


def test_the_slack_is_sixteen_bounded_statements_and_no_walk(root: Path) -> None:
    """``SLACK["sql_vm_steps"]`` is ``SLACK["sql_statements"]`` bounded statements at 64
    steps each: the dearest bounded statement here (a five-row equality) stays under 64,
    and a walk over the LARGE table alone exceeds the slack."""

    assert SLACK["sql_vm_steps"] == SLACK["sql_statements"] * 64
    connection = _claims(root, rows=SIZES[1])
    assert _measured(root, [connection], "SELECT * FROM claims WHERE grp = 'g3'")[0] <= 64
    assert _measured(root, [connection], SCAN)[0] > SLACK["sql_vm_steps"]


# -- what counts -----------------------------------------------------------------------


def test_trigger_work_counts_with_its_statement(root: Path) -> None:
    setup = """
        CREATE TABLE events(n INT);
        CREATE TRIGGER claims_events AFTER UPDATE OF value ON claims
        BEGIN INSERT INTO events SELECT count(*) FROM claims WHERE other = NEW.other; END;
    """
    plain, triggered = _claims(root, name="plain.sqlite3"), _claims(root, name="trig.sqlite3")
    triggered.executescript(setup)
    update = "UPDATE claims SET value = 'w' WHERE id = 3"
    assert _steps(_run(root, triggered, update)) > _steps(_run(root, plain, update)) + ROWS
    # The trigger's walk grows with the table, so its statement fails the rule.
    small, large = _measured(root, _sizes(root, setup), update)
    assert _grows(small, large), (small, large)


def test_a_trigger_reached_through_another_trigger_counts(root: Path) -> None:
    setup = """
        CREATE TABLE a(n INT); CREATE TABLE b(n INT); CREATE TABLE c(n INT);
        CREATE TRIGGER a_b AFTER INSERT ON a BEGIN INSERT INTO b VALUES (NEW.n); END;
        CREATE TRIGGER b_c AFTER INSERT ON b
        BEGIN INSERT INTO c SELECT count(*) FROM claims WHERE other = NEW.n; END;
    """
    small, large = _measured(root, _sizes(root, setup), "INSERT INTO a VALUES (1)")
    assert _grows(small, large), (small, large)


def test_a_statement_started_before_the_window_counts_its_steps_inside(root: Path) -> None:
    connection = _claims(root, rows=SIZES[1])
    cursor = connection.execute(SCAN)
    with counting(root) as window:
        cursor.fetchall()
    assert _steps(window) > SIZES[1]
    assert set(window.statements) == {_counters.BEFORE_ANY}


def test_a_connection_opened_inside_the_window_is_counted(root: Path) -> None:
    _claims(root).close()
    with counting(root) as window:
        connection = sqlite3.connect(root / "state.sqlite3")
        connection.execute(SCAN).fetchall()
    assert _steps(window) > ROWS
    connection.close()


def test_the_same_work_gives_the_same_count(root: Path) -> None:
    connection = _claims(root)
    sql = (
        "SELECT * FROM claims WHERE grp = 'g3'",
        SCAN,
        "UPDATE claims SET value = value WHERE id = 4",
    )
    first, second = _run(root, connection, *sql), _run(root, connection, *sql)
    assert first.counts == second.counts and first.statements == second.statements


def test_work_outside_the_root_is_not_counted(root: Path, tmp_path_factory) -> None:  # type: ignore[no-untyped-def]
    outside = _claims(tmp_path_factory.mktemp("outside"))
    window = _run(root, outside, SCAN)
    assert window.counts["sql_vm_steps"] == window.counts["sql_statements"] == 0


# -- the measuring thread only ---------------------------------------------------------


def test_sql_on_other_threads_is_excluded(root: Path) -> None:
    _claims(root).close()
    shared = sqlite3.connect(root / "state.sqlite3", check_same_thread=False)

    def elsewhere() -> None:
        own = sqlite3.connect(root / "state.sqlite3")
        own.execute(SCAN).fetchall()
        own.close()
        shared.execute(SCAN).fetchall()

    with counting(root) as window:
        thread = threading.Thread(target=elsewhere)
        thread.start()
        thread.join()
        # The shared connection still counts on the measuring thread.
        shared.execute("SELECT * FROM claims WHERE id = 7").fetchall()
    assert window.counts["sql_statements"] == 1
    assert 0 < _steps(window) < ROWS
    shared.close()


def test_tracing_starts_no_advertiser_thread_and_restores_the_starter(tmp_path: Path) -> None:
    from cruxible_core.runtime.instance import PlaybillInstance

    starter = PlaybillInstance.__dict__["_start_advertiser_locked"]
    with trace_sqlite(tmp_path):
        before = threading.active_count()
        PlaybillInstance._start_advertiser_locked(object())  # type: ignore[arg-type]
        assert threading.active_count() == before
    assert PlaybillInstance.__dict__["_start_advertiser_locked"] is starter


def test_a_window_waits_for_a_running_advertiser_before_installing_counters(
    root: Path,
) -> None:
    # An advertiser started before tracing runs SQL on a traced connection; installing
    # a step counter on that connection beside it could deadlock on the GIL.
    connection = _claims(root)
    shared = sqlite3.connect(root / "state.sqlite3", check_same_thread=False)
    started = threading.Event()

    def advertise() -> None:
        started.set()
        for _ in range(2000):
            shared.execute("SELECT * FROM claims WHERE id = 7").fetchall()

    thread = threading.Thread(target=advertise, name=f"{_counters.ADVERTISER_THREAD}test")
    thread.start()
    started.wait()
    with counting(root) as window:
        assert not thread.is_alive()
        connection.execute("SELECT * FROM claims WHERE id = 7").fetchall()
    assert window.counts["sql_statements"] == 1
    shared.close()


def test_a_window_fails_beside_an_advertiser_that_does_not_finish(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_counters, "ADVERTISER_JOIN_SECONDS", 0.01)
    release = threading.Event()
    thread = threading.Thread(target=release.wait, name=f"{_counters.ADVERTISER_THREAD}test")
    thread.start()
    try:
        with pytest.raises(AssertionError, match="would deadlock"):
            with counting(root):
                pass
    finally:
        release.set()
        thread.join()


def test_a_window_fails_while_the_daemon_consumer_runner_runs(root: Path) -> None:
    """A daemon app's consumers run SQL through the manager: refused, never a hang."""

    from cruxible_core.runtime.playbill_manager import get_playbill_manager

    runner = get_playbill_manager().consumer_runner
    release = threading.Event()
    runner.thread = threading.Thread(target=release.wait, name="cruxible-consumer-runner")
    runner.thread.start()
    try:
        with pytest.raises(AssertionError, match="consumer_runner.close"):
            with counting(root):
                pass
    finally:
        release.set()
        runner.thread.join()
        runner.thread = None
    with counting(root):
        pass


def test_other_threads_do_not_count_opens_spawns_or_calls(root: Path) -> None:
    from cruxible_client.contracts import claims
    from cruxible_client.contracts.claims import ClaimFormatError

    (root / "inside.txt").write_text("x")
    raised = []

    def elsewhere() -> None:
        (root / "inside.txt").read_text()
        subprocess.run(["git", "--version"], check=True, capture_output=True)
        try:
            claims.parse_claim(b"not json", path="claims/00/CLM-x.json")
        except ClaimFormatError:
            raised.append(True)

    with counting(root) as window:
        thread = threading.Thread(target=elsewhere)
        thread.start()
        thread.join()
    assert raised == [True]
    assert sum(window.counts.values()) == 0, window.counts


# -- what the window cannot count fails it ---------------------------------------------


def test_sql_on_a_connection_without_a_step_counter_is_reported_never_zero(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    connection = _claims(root)

    def refuse(self: Any, handler: Any, n: int) -> None:
        raise sqlite3.ProgrammingError("no progress handler here")

    with monkeypatch.context() as patch:
        patch.setattr(_counters, "_install_progress", refuse)
        window = _run(root, connection, "SELECT * FROM claims")
    assert window.unexplained and "no step counter" in window.unexplained[0]


def test_a_window_fails_unless_every_connect_entry_point_is_the_tracing_wrapper(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for module in (sqlite3, sqlite3.dbapi2):
        with monkeypatch.context() as patch:
            patch.setattr(module, "connect", _counters._ORIGINAL_CONNECT)
            with counting(root) as window:
                pass
        assert window.unexplained == [
            f"{module.__name__}.connect is not the scale guard's tracing wrapper"
        ]
    with trace_sqlite(root), counting(root) as window:
        pass
    assert window.unexplained == []


def test_a_window_outside_tracing_fails(tmp_path: Path) -> None:
    with counting(tmp_path) as window:
        pass
    assert len(window.unexplained) == 2


def test_a_connection_opened_through_dbapi2_is_counted(root: Path) -> None:
    measured = []
    for rows in SIZES:
        _claims(root, rows=rows, name=f"claims-{rows}.sqlite3").close()
        with counting(root) as window:
            connection = sqlite3.dbapi2.connect(root / f"claims-{rows}.sqlite3")
            connection.execute(SUM).fetchall()
            connection.close()
        measured.append(_steps(window))
    assert _grows(*measured), measured


# -- a connection's lifetime and its own callbacks cannot lose the count (F-009, F-010) --

SUM = "SELECT sum(other) FROM claims"


def test_a_connection_closed_and_collected_inside_the_window_keeps_its_steps(root: Path) -> None:
    measured = []
    for rows in SIZES:
        _claims(root, rows=rows, name=f"claims-{rows}.sqlite3").close()
        with counting(root) as window:
            connection = sqlite3.connect(root / f"claims-{rows}.sqlite3")
            connection.execute(SUM).fetchall()
            connection.close()
            gone = weakref.ref(connection)
            del connection
            gc.collect()
            assert gone() is None
        measured.append(_steps(window))
    assert _grows(*measured), measured


def test_a_nested_connection_on_the_measuring_thread_keeps_its_steps(root: Path) -> None:
    measured = []
    for rows in SIZES:
        name = f"claims-{rows}.sqlite3"
        _claims(root, rows=rows, name=name).close()

        def scanned(name: str = name) -> int:
            inner = sqlite3.connect(root / name)
            try:
                return int(inner.execute(SUM).fetchone()[0])
            finally:
                inner.close()

        outer = sqlite3.connect(root / "outer.sqlite3")
        outer.create_function("scanned", 0, scanned)
        with counting(root) as window:
            outer.execute("SELECT scanned()").fetchall()
            gc.collect()
        outer.close()
        measured.append(_steps(window))
    assert _grows(*measured), measured


def test_removing_the_progress_handler_inside_a_window_does_not_stop_the_count(
    root: Path,
) -> None:
    removed, between = [], []
    for connection in _sizes(root):
        with counting(root) as window:
            connection.set_progress_handler(None, 0)
            connection.execute(SCAN).fetchall()
        removed.append(_steps(window))
        with counting(root) as window:
            cursor = connection.execute(SCAN)
            connection.set_progress_handler(None, 0)
            cursor.fetchall()
        between.append(_steps(window))
    assert _grows(*removed), removed
    assert _grows(*between), between


def test_a_replaced_progress_handler_runs_behind_the_count_and_is_restored(root: Path) -> None:
    measured = []
    for connection in _sizes(root):
        calls: list[int] = []
        with counting(root) as window:
            connection.set_progress_handler(lambda: calls.append(1) or 0, 10)
            connection.execute(SCAN).fetchall()
        measured.append(_steps(window))
        # Every counted step, and no attribution statement, reached its handler.
        assert window.attribution and len(calls) == _steps(window) // 10
        connection.execute(SCAN).fetchall()
        assert len(calls) > _steps(window) // 10  # its own again after the window
        with counting(root) as window:
            connection.set_progress_handler(lambda: 1, 1)
            with pytest.raises(sqlite3.OperationalError, match="interrupted"):
                connection.execute(SCAN).fetchall()
            connection.set_progress_handler(None, 0)
    assert _grows(*measured), measured


def test_a_replaced_trace_callback_runs_behind_the_count(root: Path) -> None:
    connection = _claims(root)
    seen: list[str] = []
    with counting(root) as window:
        connection.set_trace_callback(seen.append)
        connection.execute(SCAN).fetchall()
        connection.set_trace_callback(None)
        connection.execute(SCAN).fetchall()
    assert window.attribution  # its statements never reached the connection's callback
    assert seen == [SCAN]
    assert window.counts["sql_statements"] == 2 and _steps(window) > 2 * ROWS


# -- attribution names the work, and never decides a count ------------------------------


def test_attribution_names_the_heaviest_statement_its_tables_and_cursors(root: Path) -> None:
    connection = _claims(root)
    window = _run(
        root,
        connection,
        "SELECT * FROM claims WHERE claim_id = 'CLM-00007'",
        "SELECT id FROM claims WHERE claim_id > 'CLM-00002'",
    )
    top = window.attribution[0]
    assert top["statement"] == "SELECT id FROM claims WHERE claim_id > ?"
    assert top["vm_steps"] == max(window.statements.values())
    assert top["tables"] == ["main.claims"]
    assert any("Next" in cursor for cursor in top["cursors"]), top["cursors"]
    assert top["runs"] == 1 and sum(steps for _, steps, _ in top["paths"]) == top["vm_steps"]
    assert sum(window.statements.values()) == window.counts["sql_vm_steps"]


def test_attribution_reads_a_closed_connection_through_its_file(root: Path) -> None:
    connection = _claims(root)
    with counting(root) as window:
        connection.execute(SCAN).fetchall()
        connection.close()
    top = window.attribution[0]
    assert "unavailable" not in top and top["tables"] == ["main.claims"], top


# -- functions, opens and spawns --------------------------------------------------------


def test_function_counters_follow_names_bound_by_import_and_are_removed(root: Path) -> None:
    from cruxible_client.contracts import claims
    from cruxible_client.contracts.claims import ClaimFormatError
    from cruxible_core.service.discovery import query

    original = claims.parse_claim
    assert query.parse_claim is original
    with counting(root) as window:
        with pytest.raises(ClaimFormatError):
            query.parse_claim(b"not json", path="claims/00/CLM-x.json")
    assert window.counts["claim_parses"] == 1
    assert query.parse_claim is original and claims.parse_claim is original


def test_uncached_claim_parses_count_memo_misses_beside_every_call(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cruxible_client.contracts import claims
    from cruxible_client.contracts.claims import ClaimFormatError
    from cruxible_client.contracts.content_memo import ParseMemo

    memo: ParseMemo[Any] = ParseMemo(capacity=8, max_bytes=1 << 20)
    path = "claims/00/CLM-00000000000000000000000000000000.json"
    memo.parse(b"held", path, None, lambda: ("parsed",))
    monkeypatch.setattr(claims, "_CLAIM_PARSES", memo)
    with counting(root) as window:
        assert claims.parse_claim(b"held", path=path) == ("parsed",)
        with pytest.raises(ClaimFormatError):
            claims.parse_claim(b"not json", path=path)
    assert (window.counts["claim_parses"], window.counts["claim_parses_uncached"]) == (2, 1)


def test_members_enumerated_counts_whole_tree_walks_and_not_lookups(root: Path) -> None:
    from cruxible_core.derived.derived_state import CandidateTree, SnapshotTree

    tree = SnapshotTree({"a": b"1", "b": b"2", "c": b"3"})
    staged = tree.fork()
    staged["d"] = b"4"
    with counting(root) as window:
        assert tree["a"] == b"1" and "b" in tree and staged["d"] == b"4"
        assert window.counts["members_enumerated"] == 0
        assert list(tree) == ["a", "b", "c"]
        assert len(tree.items()) == len(tree.values()) == 3
        assert len(dict(staged)) == 4
        assert window.counts["members_enumerated"] == 13
        with enumerations_counted_as("held_apart"):
            assert len(tree.items()) == 3
        assert (window.counts["members_enumerated"], window.counts["held_apart"]) == (13, 3)
    assert list(tree) == ["a", "b", "c"]
    assert window.counts["members_enumerated"] == 13
    assert "__iter__" in SnapshotTree.__dict__ and SnapshotTree.__iter__.__name__ == "__iter__"
    assert not hasattr(SnapshotTree.__dict__["__iter__"], "__wrapped__")
    assert not hasattr(CandidateTree.__dict__["__iter__"], "__wrapped__")


def test_overlay_edits_loaded_counts_each_candidate_selections_edit_map(root: Path) -> None:
    from types import SimpleNamespace

    from cruxible_client.contracts.errors import ProjectionIntegrityError
    from cruxible_core.indexes.evaluated_state import EvaluationRows

    handle = SimpleNamespace(parent=object(), children=[])  # refused before any SQL
    with counting(root) as window:
        for _ in range(2):
            with pytest.raises(ProjectionIntegrityError):
                EvaluationRows.overlay(handle, {"a": b"1", "b": None})  # type: ignore[arg-type]
    assert window.counts["overlay_edits_loaded"] == 4
    assert not hasattr(EvaluationRows.__dict__["overlay"], "__wrapped__")


def test_opens_under_the_root_and_spawns_are_counted(root: Path, tmp_path_factory) -> None:  # type: ignore[no-untyped-def]
    inside = root / "inside.txt"
    outside = tmp_path_factory.mktemp("outside") / "outside.txt"
    for path in (inside, outside):
        path.write_text("x")
    with counting(root) as window:
        inside.read_text()
        outside.read_text()
        subprocess.run(["git", "--version"], check=True, capture_output=True)
        subprocess.run([sys.executable, "-c", "pass"], check=True)
    assert window.counts["file_opens"] == 1
    assert (window.counts["git_spawns"], window.counts["other_spawns"]) == (1, 1)


# -- deterministic python_calls and payload_bytes counters -----------------------------


def test_python_calls_is_deterministic_and_distinguishes_constant_linear_and_quadratic() -> None:
    from pydantic import BaseModel, ConfigDict

    from tests.test_scale._counters import measure_python_calls

    class _Item(BaseModel):
        model_config = ConfigDict(frozen=True)
        name: str

        @property
        def sort_key(self) -> bytes:
            return self.name.encode("ascii")

    def _constant(lookup: dict[str, int], target: str) -> int:
        return lookup.get(target, -1)

    def _linear(items: list[_Item]) -> int:
        return sum(len(item.sort_key) for item in items)

    def _quadratic_property(items: list[_Item]) -> int:
        hits = 0
        for probe in items:
            key = probe.sort_key
            if any(candidate.sort_key == key for candidate in items):
                hits += 1
        return hits

    def _quadratic_pydantic_eq(items: list[_Item]) -> int:
        hits = 0
        for probe in items:
            if any(candidate == probe for candidate in items):
                hits += 1
        return hits

    small_items = [_Item(name=f"src-{i:03d}") for i in range(12)]
    large_items = [_Item(name=f"src-{i:03d}") for i in range(120)]
    small_map = {item.name: i for i, item in enumerate(small_items)}
    large_map = {item.name: i for i, item in enumerate(large_items)}

    def _sample(fn: Any, *args: Any) -> int:
        with measure_python_calls() as first:
            fn(*args)
        with measure_python_calls() as second:
            fn(*args)
        assert first.calls == second.calls, (first, second)
        return first.calls

    c_small = _sample(_constant, small_map, "src-005")
    c_large = _sample(_constant, large_map, "src-050")
    assert c_small == c_large

    l_small = _sample(_linear, small_items)
    l_large = _sample(_linear, large_items)
    assert 8.0 <= l_large / l_small <= 12.0, (l_small, l_large)

    q_prop_small = _sample(_quadratic_property, small_items)
    q_prop_large = _sample(_quadratic_property, large_items)
    assert q_prop_large / q_prop_small > 50.0, (q_prop_small, q_prop_large)

    q_eq_small = _sample(_quadratic_pydantic_eq, small_items)
    q_eq_large = _sample(_quadratic_pydantic_eq, large_items)
    assert q_eq_large / q_eq_small > 50.0, (q_eq_small, q_eq_large)


def test_python_calls_isolates_other_threads_and_cleans_up_on_error() -> None:
    from tests.test_scale._counters import measure_python_calls

    def _busy(n: int) -> int:
        return sum(len(str(i * j).encode("ascii")) for i in range(n) for j in range(n))

    start = threading.Event()
    done = threading.Event()

    def _worker() -> None:
        start.wait()
        _busy(120)
        done.set()

    before_tools = (
        {tid: sys.monitoring.get_tool(tid) for tid in range(6)}
        if sys.version_info >= (3, 12)
        else None
    )
    before_profile = sys.getprofile()

    worker = threading.Thread(target=_worker)
    worker.start()
    with measure_python_calls() as sample:
        start.set()
        done.wait()
    worker.join()
    # A 120x120 busy loop runs >28,000 calls on the worker; the measuring thread
    # only sets/waits on two Events.
    assert sample.calls < 200, sample

    with pytest.raises(RuntimeError, match="boom"):
        with measure_python_calls() as failed:
            _busy(10)
            raise RuntimeError("boom")
    assert failed.calls > 100

    if before_tools is not None:
        after_tools = {tid: sys.monitoring.get_tool(tid) for tid in range(6)}
        assert after_tools == before_tools
    assert sys.getprofile() == before_profile


def test_python_calls_supports_nesting_and_preserves_preinstalled_profiler() -> None:
    from tests.test_scale._counters import measure_python_calls

    def _work(n: int) -> int:
        return sum(len(str(i)) for i in range(n))

    seen_events = 0

    def _existing_hook(_frame: Any, event: str, _arg: Any) -> None:
        nonlocal seen_events
        if event in ("call", "c_call"):
            seen_events += 1

    previous = sys.getprofile()
    sys.setprofile(_existing_hook)
    try:
        with measure_python_calls() as outer:
            _work(5)
            with measure_python_calls() as inner:
                _work(5)
            # Outer must still count calls executed after inner exits.
            _work(20)
        assert sys.getprofile() is _existing_hook
        assert inner.calls > 0
        assert outer.calls > inner.calls * 3, (outer, inner)

        # Exception inside nested measurement still restores both outer and preinstalled hook.
        with pytest.raises(RuntimeError, match="nested-boom"):
            with measure_python_calls():
                with measure_python_calls():
                    raise RuntimeError("nested-boom")
        assert sys.getprofile() is _existing_hook
        before_after_calls = seen_events
        _work(5)
        assert seen_events > before_after_calls
    finally:
        sys.setprofile(previous)


def test_python_calls_preserves_active_cprofile_profiler() -> None:
    import cProfile

    from tests.test_scale._counters import measure_python_calls

    def _work(n: int) -> int:
        return sum(len(str(i)) for i in range(n))

    profiler = cProfile.Profile()
    profiler.enable()
    try:
        before_profile = sys.getprofile()
        if sys.version_info < (3, 12):
            assert before_profile is not None
        with measure_python_calls() as outer:
            _work(5)
            with measure_python_calls() as inner:
                _work(5)
            _work(20)
        assert sys.getprofile() is before_profile
        assert inner.calls > 0
        assert outer.calls > inner.calls * 3, (outer, inner)

        with pytest.raises(RuntimeError, match="cprofile-boom"):
            with measure_python_calls():
                raise RuntimeError("cprofile-boom")
        assert sys.getprofile() is before_profile

        # Confirm the restored cProfile instance keeps profiling subsequent calls.
        _work(10)
    finally:
        profiler.disable()
    assert profiler.getstats()


def test_counting_window_python_calls_excludes_sqlite_progress_callbacks(root: Path) -> None:
    small, large = _sizes(root)

    with counting(root, count_python_calls=True) as w_small:
        small.execute(SCAN).fetchall()
    with counting(root, count_python_calls=True) as w_large:
        large.execute(SCAN).fetchall()

    # SQLite VM steps scale ~10x across the full table scan, while Python call
    # count stays flat because _counters.py's progress handler is excluded.
    assert w_large.counts["sql_vm_steps"] > w_small.counts["sql_vm_steps"] * 5
    assert w_small.counts["python_calls"] == w_large.counts["python_calls"]


def test_payload_bytes_catches_growing_serialized_and_http_payloads(root: Path) -> None:
    from pydantic import BaseModel

    from tests.test_scale._counters import (
        HttpPayloadCounter,
        record_payload_bytes,
        serialized_payload_bytes,
    )

    class _Proof(BaseModel):
        source: str
        digest: str

    # Raw bytes, memoryview (nbytes for multi-byte/multidimensional views), UTF-8 text,
    # and key-order-independent dicts/models.
    import array

    assert serialized_payload_bytes(b"abc") == 3
    assert serialized_payload_bytes(bytearray(b"abcd")) == 4
    assert serialized_payload_bytes(memoryview(array.array("i", [1, 2, 3]))) == 12
    assert serialized_payload_bytes(memoryview(b"abcd").cast("B", (2, 2))) == 4
    assert serialized_payload_bytes("café") == len("café".encode("utf-8"))
    assert serialized_payload_bytes({"b": 1, "a": 2}) == serialized_payload_bytes({"a": 2, "b": 1})

    def _cartesian(n: int) -> tuple[_Proof, ...]:
        return tuple(
            _Proof(source=f"s{i:02d}", digest=f"d{j:02d}") for i in range(n) for j in range(n)
        )

    with counting(root) as w_small:
        b_small = record_payload_bytes(w_small, _cartesian(4))
    with counting(root) as w_large:
        b_large = record_payload_bytes(w_large, _cartesian(40))

    assert w_small.counts["payload_bytes"] == b_small
    assert w_large.counts["payload_bytes"] == b_large
    assert b_large / b_small > 80.0, (b_small, b_large)

    # Exact ASGI wire bytes across request + response.
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    app = FastAPI()

    @app.post("/echo")
    async def echo(payload: dict[str, Any]) -> dict[str, Any]:
        return {"echo": payload}

    counter = HttpPayloadCounter(app)
    client = TestClient(counter)
    small_resp = client.post("/echo", json={"items": list(range(5))})
    assert small_resp.status_code == 200
    snap_small = counter.snapshot()
    assert snap_small["request_bytes"] > 0
    assert snap_small["response_bytes"] == len(small_resp.content)
    assert snap_small["total_bytes"] == snap_small["request_bytes"] + snap_small["response_bytes"]

    counter.reset()
    large_resp = client.post("/echo", json={"items": list(range(500))})
    assert large_resp.status_code == 200
    snap_large = counter.snapshot()
    assert snap_large["total_bytes"] > snap_small["total_bytes"] * 20
