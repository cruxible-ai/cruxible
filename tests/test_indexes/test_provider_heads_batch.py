"""Multi-build bookkeeping keeps stage 4's set-based SQL and exact delta rows."""

import re
import sqlite3
from collections import Counter
from types import SimpleNamespace

import pytest

from cruxible_core.indexes import provider_heads
from cruxible_core.indexes.sql_batch import insert_rows
from cruxible_core.indexes.typed_state import schema_sql


def _writes(statements):
    return Counter(
        match.group(1)
        for sql in statements
        if (match := re.search(r"\b(?:INSERT INTO|UPDATE|DELETE FROM) (\w+)", sql))
    )


@pytest.mark.parametrize("size", [1, 30])
def test_provider_maintenance_batches_every_changed_table(monkeypatch, size):
    connection = sqlite3.connect(":memory:")
    connection.executescript(schema_sql())
    providers = [
        (
            f"Provider:p{i}/{build}",
            f"providers/p{i}/{build}.json",
            "fixture",
            "digest",
            None,
            1,
            "live",
            "operator",
            f"p{i}",
            build,
            "1.0",
            None,
            0,
        )
        for i in range(size)
        for build in ("a", "b")
    ]
    operations = [(row[0], "compute", "test.compute", "pure") for row in providers]
    insert_rows(connection, "providers", providers)
    insert_rows(connection, "provider_operations", operations)
    sources = {row[1]: b"" for row in providers}
    members = tuple(SimpleNamespace(artifact_kind="provider", path=path) for path in sources)
    record = SimpleNamespace(sequence=10, members=members)
    monkeypatch.setattr(provider_heads, "parse_change_set_record", lambda *a, **kw: record)
    sources["changesets/10.json"] = b"record"
    statements = []
    connection.set_trace_callback(statements.append)
    provider_heads.refresh_provider_heads(connection, sources)
    connection.set_trace_callback(None)
    assert _writes(statements) == {
        "provider_registration_order": 1,
        "providers": 1,
        "provider_control_domains": 1,
        "provider_heads": 1,
    }
    assert connection.execute(
        "SELECT provider_name,identity,ambiguous FROM provider_heads ORDER BY provider_name"
    ).fetchall() == sorted((f"p{i}", f"Provider:p{i}/a", 1) for i in range(size))
    assert connection.execute(
        "SELECT DISTINCT registration_sequence FROM providers"
    ).fetchall() == [(10,)]
    assert sorted(connection.execute("SELECT * FROM provider_operations").fetchall()) == sorted(
        operations
    )

    # Later metadata preserves the earliest registration; retirement falls back
    # to the other build and subtract/add leaves the domain count unchanged.
    retiring = [row[0] for row in providers if row[0].endswith("/a")]
    statements.clear()
    connection.set_trace_callback(statements.append)
    provider_heads.remove_provider_domains(connection, retiring)
    connection.set_trace_callback(None)
    assert _writes(statements) == {"provider_control_domains": 2}
    connection.executemany(
        "UPDATE providers SET lifecycle='retired' WHERE identity=?",
        [(identity,) for identity in retiring],
    )
    changed = {row[1]: b"" for row in providers if row[0] in retiring}
    changed["changesets/11.json"] = b"record"
    record.sequence = 11
    record.members = tuple(member for member in members if member.path in changed)
    provider_heads.refresh_provider_heads(connection, changed)
    assert connection.execute(
        "SELECT provider_name,identity,ambiguous FROM provider_heads ORDER BY provider_name"
    ).fetchall() == sorted((f"p{i}", f"Provider:p{i}/b", 0) for i in range(size))
    assert connection.execute(
        "SELECT DISTINCT build_count FROM provider_control_domains"
    ).fetchall() == [(2,)]
    assert connection.execute(
        "SELECT DISTINCT sequence FROM provider_registration_order"
    ).fetchall() == [(10,)]
    assert connection.execute(
        "SELECT DISTINCT registration_sequence FROM providers"
    ).fetchall() == [(10,)]
    connection.close()


def test_domain_removal_aggregates_across_parameter_chunks():
    connection = sqlite3.connect(":memory:")
    connection.executescript(schema_sql())
    # One domain spans multiple identity chunks; another disappears completely;
    # a third domain has enough distinct keys to chunk the DELETE and UPDATE.
    rows = [
        (
            f"Provider:shared/{i}",
            f"providers/shared/{i}.json",
            "fixture",
            "digest",
            None,
            1,
            "live",
            "operator",
            "shared",
            str(i),
            "1.0",
            None,
            0,
        )
        for i in range(1001)
    ] + [
        (
            f"Provider:p{i}/a",
            f"providers/p{i}/a.json",
            "fixture",
            "digest",
            None,
            1,
            "live",
            "operator",
            f"p{i}",
            "a",
            "1.0",
            None,
            0,
        )
        for i in range(1000)
    ]
    insert_rows(connection, "providers", rows)
    insert_rows(
        connection,
        "provider_control_domains",
        [("shared", "operator", 1001)] + [(f"p{i}", "operator", 1) for i in range(1000)],
    )
    removed = [row[0] for row in rows if row[0] != "Provider:shared/1000"]
    provider_heads.remove_provider_domains(connection, removed + removed[:1])
    assert connection.execute("SELECT * FROM provider_control_domains").fetchall() == [
        ("shared", "operator", 1)
    ]
    connection.close()


def test_pinner_replacement_is_batched_and_matches_cold_rows(tmp_path):
    from cruxible_client.contracts.artifacts import ArtifactIdentity, ArtifactLifecycle
    from cruxible_client.contracts.procedures.line_specs import (
        line_spec_digest,
        line_spec_path,
        parse_line_spec,
        render_line_spec,
    )
    from cruxible_core.derived.derived_state import SnapshotTree
    from cruxible_core.indexes.typed_sqlite import parse_static_owners, replace_rows
    from tests.support.operation_world import (
        LINE,
        author_line,
        author_procedure,
        operation_build,
        slotted_spec,
        world,
    )
    from tests.test_scale.test_provider_build_install import _instance

    (tmp_path / "accepted").mkdir()
    accepted = world(tmp_path / "accepted", operation_build())
    author_procedure(accepted, slotted_spec())
    author_line(accepted)
    # The minimal warm projection below has no Document tables: leave out the
    # base kit's receipt Document every instance holds from creation.
    tree = {
        path: content
        for path, content in accepted.tree_at(accepted.accepted_coordinate().git_oid).items()
        if not path.startswith("documents/")
    }
    path = line_spec_path(LINE)
    prototype = parse_line_spec(tree.pop(path), path=path)
    lines = [
        prototype.model_copy(update={"identity": ArtifactIdentity(kind="Line", name=f"batch.p{i}")})
        for i in range(20)
    ]
    sources = tree | {line_spec_path(line.identity.name): render_line_spec(line) for line in lines}
    instance = _instance(tmp_path / "warm", SnapshotTree({}))
    instance.connection.execute("PRAGMA foreign_keys=ON")

    def replace(target, changed):
        replace_rows(
            target.connection,
            request=target.coordinate,
            parsed=parse_static_owners(changed, accepted=target.coordinate),
            sources=changed,
            changed_paths=tuple(changed),
            whole_checks=False,
        )

    statements = []
    instance.connection.set_trace_callback(statements.append)
    replace(instance, sources)
    instance.connection.set_trace_callback(None)
    assert _writes(statements)["provider_pinners"] == 1
    expected = sorted(
        (
            line.identity.qualified,
            binding.build.target.qualified,
            binding.build.artifact_digest,
            binding.build.target.name.partition("/")[0],
        )
        for line in lines
        for binding in line.bindings.values()
    )
    assert expected
    assert (
        instance.connection.execute(
            "SELECT * FROM provider_pinners ORDER BY source_identity,target_identity,target_digest"
        ).fetchall()
        == expected
    )

    changes = {
        line_spec_path(line.identity.name): render_line_spec(
            line.model_copy(
                update={
                    "lifecycle": ArtifactLifecycle(
                        state="retired", predecessor_digest=line_spec_digest(line).tagged
                    ),
                }
            )
        )
        for line in lines[:10]
    }
    gone = [line_spec_path(line.identity.name) for line in lines[10:19]]
    statements.clear()
    instance.connection.set_trace_callback(statements.append)
    replace_rows(
        instance.connection,
        request=instance.coordinate,
        parsed=parse_static_owners(changes, accepted=instance.coordinate),
        sources=changes,
        changed_paths=tuple(changes) + tuple(gone),
        whole_checks=False,
    )
    instance.connection.set_trace_callback(None)
    assert _writes(statements)["provider_pinners"] == 1  # one DELETE, no retired INSERTs
    assert next(
        i for i, sql in enumerate(statements) if sql.startswith("DELETE FROM provider_pinners")
    ) < next(i for i, sql in enumerate(statements) if sql.startswith("DELETE FROM lines"))
    cold_sources = sources | changes
    for path in gone:
        del cold_sources[path]
    cold = _instance(tmp_path / "cold", SnapshotTree({}))
    replace(cold, cold_sources)
    for table in (
        "members",
        "providers",
        "provider_operations",
        "contracts",
        "lines",
        "procedures",
        "pins",
        "provider_pinners",
        "provider_control_domains",
        "provider_registration_order",
        "provider_heads",
    ):
        assert sorted(instance.connection.execute(f"SELECT * FROM {table}").fetchall()) == sorted(
            cold.connection.execute(f"SELECT * FROM {table}").fetchall()
        ), table
    assert instance.connection.execute("PRAGMA foreign_key_check").fetchall() == []
    instance.connection.close()
    cold.connection.close()


def test_cold_provider_source_uses_supplied_memory_repository(tmp_path, monkeypatch):
    from tests.core_support._projection_support import MemoryLedger

    old = MemoryLedger(tmp_path / "old", {"providers/demo.json": b"old"}, oid_seed="old")
    sources = {"providers/demo.json": b"new", "changesets/1.json": b"record"}
    head = MemoryLedger(tmp_path / "head", sources)
    monkeypatch.setattr(
        provider_heads, "parse_change_set_record", lambda *a, **kw: SimpleNamespace(sequence=1)
    )
    monkeypatch.setattr(head, "parent_of", lambda oid: old.oid if oid == head.oid else None)
    monkeypatch.setattr(head, "list_tree", old.list_tree)
    monkeypatch.setattr(head, "read_blob", old.read_blob)
    read = provider_heads.cold_provider_source(head, head.oid, sources)

    assert read("providers/demo.json", 1) == b"new"
    assert old.list_calls == 0
    assert read("providers/demo.json", 0) == b"old"
    assert read("providers/absent.json", 0) is None
    assert old.list_calls == 1


def test_cold_provider_source_has_no_ancestor_in_a_memory_snapshot(tmp_path, monkeypatch):
    from tests.core_support._projection_support import MemoryLedger

    sources = {"providers/demo.json": b"new", "changesets/1.json": b"record"}
    repository = MemoryLedger(tmp_path / "snapshot", sources)
    monkeypatch.setattr(
        provider_heads, "parse_change_set_record", lambda *a, **kw: SimpleNamespace(sequence=1)
    )
    read = provider_heads.cold_provider_source(repository, repository.oid, sources)

    assert read("providers/demo.json", 0) is None
    assert read("providers/demo.json", 1) == b"new"
    assert repository.list_calls == repository.read_calls == 0


@pytest.mark.parametrize(
    "mode,kind", [("120000", "blob"), ("100755", "blob"), ("160000", "commit")]
)
def test_cold_provider_source_refuses_non_plain_historical_members(
    tmp_path, monkeypatch, mode, kind
):
    from cruxible_client.contracts.errors import GitError
    from tests.core_support._projection_support import MemoryLedger

    path = "providers/demo.json"
    old = MemoryLedger(tmp_path / "old", {path: b"old"}, modes={path: (mode, kind)})
    sources = {"changesets/1.json": b"record"}
    monkeypatch.setattr(
        provider_heads, "parse_change_set_record", lambda *a, **kw: SimpleNamespace(sequence=1)
    )
    monkeypatch.setattr(old, "parent_of", lambda oid: old.oid)
    read = provider_heads.cold_provider_source(old, "head", sources)

    with pytest.raises(GitError, match="unsupported"):
        read(path, 0)
    assert old.read_calls == 0


def test_deleting_last_provider_build_removes_head_row_matching_cold(
    monkeypatch,
):
    """Astra R4 P1 #4: deleting every build of a provider removes its provider_heads row
    to match cold reconstruction, whereas retiring all builds keeps (name, NULL, 0)."""

    def _seed(conn: sqlite3.Connection, rows: list[tuple[object, ...]]) -> None:
        conn.executescript(schema_sql())
        insert_rows(conn, "providers", rows)

    lock_p = "sha256:" + "a" * 64
    lock_q = "sha256:" + "b" * 64
    row_p = (
        "Provider:p/b1",
        "providers/p/b1.json",
        "fixture",
        "digest-p",
        None,
        1,
        "live",
        "operator",
        "p",
        "b1",
        "1.0",
        lock_p,
        0,
    )
    row_q = (
        "Provider:q/b1",
        "providers/q/b1.json",
        "fixture",
        "digest-q",
        None,
        1,
        "live",
        "operator",
        "q",
        "b1",
        "1.0",
        lock_q,
        0,
    )

    inc = sqlite3.connect(":memory:")
    _seed(inc, [row_p, row_q])
    init_sources = {row_p[1]: b"", row_q[1]: b"", "changesets/1.json": b"record"}
    record = SimpleNamespace(
        sequence=1,
        members=(
            SimpleNamespace(artifact_kind="provider", path=row_p[1]),
            SimpleNamespace(artifact_kind="provider", path=row_q[1]),
        ),
    )
    monkeypatch.setattr(provider_heads, "parse_change_set_record", lambda *a, **kw: record)
    provider_heads.refresh_provider_heads(inc, init_sources)
    assert inc.execute(
        "SELECT provider_name,identity,ambiguous FROM provider_heads ORDER BY provider_name"
    ).fetchall() == [("p", "Provider:p/b1", 0), ("q", "Provider:q/b1", 0)]

    # Delete the final build of 'p', and retire the final build of 'q'.
    inc.execute("DELETE FROM providers WHERE identity=?", ("Provider:p/b1",))
    inc.execute("UPDATE providers SET lifecycle='retired' WHERE identity=?", ("Provider:q/b1",))
    record2 = SimpleNamespace(
        sequence=2,
        members=(SimpleNamespace(artifact_kind="provider", path=row_q[1]),),
    )
    monkeypatch.setattr(provider_heads, "parse_change_set_record", lambda *a, **kw: record2)
    provider_heads.refresh_provider_heads(
        inc,
        {row_q[1]: b"", "changesets/2.json": b"record"},
        removed_provider_names=("p",),
        removed_provider_identities=("Provider:p/b1",),
        touched_pin_targets=(),
    )

    # Cold reconstruction with only retired 'q' remaining.
    cold = sqlite3.connect(":memory:")
    row_q_retired = (*row_q[:6], "retired", *row_q[7:])
    _seed(cold, [row_q_retired])
    provider_heads.refresh_provider_heads(cold, {row_q[1]: b"", "changesets/2.json": b"record"})

    for table in ("provider_heads", "provider_retained_locks"):
        assert (
            inc.execute(f"SELECT * FROM {table} ORDER BY 1, 2").fetchall()
            == cold.execute(f"SELECT * FROM {table} ORDER BY 1, 2").fetchall()
        )
    assert inc.execute(
        "SELECT provider_name,identity,ambiguous FROM provider_heads ORDER BY provider_name"
    ).fetchall() == [("q", None, 0)]
    assert inc.execute("SELECT * FROM provider_retained_locks").fetchall() == []
    inc.close()
    cold.close()


def test_last_retired_paths_json_cold_matches_incremental(monkeypatch) -> None:
    """Astra R9 P2 #1: retiring out-of-registration-order builds keeps exact cold==inc parity
    on provider_heads.last_retired_paths_json."""

    def _seed(conn: sqlite3.Connection, rows: list[tuple[object, ...]]) -> None:
        conn.executescript(schema_sql())
        insert_rows(conn, "providers", rows)

    lock_a = "sha256:" + "a" * 64
    lock_b = "sha256:" + "b" * 64
    row_a = (
        "Provider:p/a",
        "providers/p/a.json",
        "tag",
        "sha256:" + "1" * 64,
        None,
        1,
        "live",
        "operator",
        "p",
        "a",
        "1.0",
        lock_a,
        0,
    )
    row_b = (
        "Provider:p/b",
        "providers/p/b.json",
        "tag",
        "sha256:" + "2" * 64,
        None,
        1,
        "live",
        "operator",
        "p",
        "b",
        "2.0",
        lock_b,
        0,
    )
    records = {
        "changesets/1.json": SimpleNamespace(
            sequence=1, members=(SimpleNamespace(artifact_kind="provider", path=row_a[1]),)
        ),
        "changesets/2.json": SimpleNamespace(
            sequence=2, members=(SimpleNamespace(artifact_kind="provider", path=row_b[1]),)
        ),
        "changesets/3.json": SimpleNamespace(
            sequence=3, members=(SimpleNamespace(artifact_kind="provider", path=row_b[1]),)
        ),
        "changesets/4.json": SimpleNamespace(
            sequence=4, members=(SimpleNamespace(artifact_kind="provider", path=row_a[1]),)
        ),
    }
    monkeypatch.setattr(provider_heads, "parse_change_set_record", lambda _raw, path: records[path])

    inc = sqlite3.connect(":memory:")
    _seed(inc, [row_a])
    provider_heads.refresh_provider_heads(inc, {row_a[1]: b"", "changesets/1.json": b""})
    inc.execute(
        "INSERT INTO providers VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        row_b,
    )
    provider_heads.refresh_provider_heads(inc, {row_b[1]: b"", "changesets/2.json": b""})
    # Retire newer build B first (A becomes live head again), then retire A last.
    inc.execute("UPDATE providers SET lifecycle='retired' WHERE identity='Provider:p/b'")
    provider_heads.refresh_provider_heads(inc, {row_b[1]: b"", "changesets/3.json": b""})
    inc.execute("UPDATE providers SET lifecycle='retired' WHERE identity='Provider:p/a'")
    provider_heads.refresh_provider_heads(inc, {row_a[1]: b"", "changesets/4.json": b""})

    cold = sqlite3.connect(":memory:")
    _seed(
        cold,
        [
            (*row_a[:6], "retired", *row_a[7:]),
            (*row_b[:6], "retired", *row_b[7:]),
        ],
    )
    provider_heads.refresh_provider_heads(
        cold,
        {
            row_a[1]: b"",
            row_b[1]: b"",
            "changesets/1.json": b"",
            "changesets/2.json": b"",
            "changesets/3.json": b"",
            "changesets/4.json": b"",
        },
    )

    inc_rows = inc.execute("SELECT * FROM provider_heads ORDER BY provider_name").fetchall()
    cold_rows = cold.execute("SELECT * FROM provider_heads ORDER BY provider_name").fetchall()
    assert inc_rows == cold_rows
    assert inc_rows == [("p", None, 0, "[]", '["providers/p/a.json"]')]
    inc.close()
    cold.close()
