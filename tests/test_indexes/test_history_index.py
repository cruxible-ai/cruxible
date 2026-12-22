"""Narrow C: fixed history boundaries, sparse occurrences and disposable storage."""

import sqlite3
from contextlib import closing
from dataclasses import replace

import pytest

from cruxible_client.contracts.errors import FormatError
from cruxible_client.contracts.projection import AcceptedCoordinate
from cruxible_core.compiler.projection_artifacts import ArtifactEnvelopeRow
from cruxible_core.indexes.history.history_index import (
    AcceptedHistoryIndex,
    commit_working_write,
)
from tests.core_support._knowledge_loop_support import seed_claims


@pytest.fixture(scope="module")
def seeded(tmp_path_factory):
    return seed_claims(tmp_path_factory.mktemp("history-source"))[0]


def prefix(seeded, length):
    recovered = seeded._recovered
    head = recovered.history[length - 1]
    return replace(recovered, history=recovered.history[:length], head=head)


def coordinate(generation, seeded):
    return AcceptedCoordinate(
        git_oid=generation.oid,
        semantic_root=generation.semantic_root.tagged,
        generation_root=generation.generation_root.tagged,
        compiler_digest=seeded.descriptor.compiler.rule_digest,
    )


def envelope(digest="old", path="claims/a.json", identity="Claim:a"):
    return ArtifactEnvelopeRow(identity, "claim", "claim-test", path, digest, None, 1)


def test_sparse_occurrences_reinstatement_rename_cutoff_and_queries(tmp_path, seeded):
    index = AcceptedHistoryIndex(tmp_path / "history.sqlite3")
    state = seeded._recovered
    assert len(state.history) >= 4
    # Deletion emits no artifact occurrence. Reinstatement, then rename, do.
    changes = {0: [envelope()], 1: [], 2: [envelope()], 3: [envelope(path="claims/b.json")]}
    calls = []

    def source(sequence, _prior=None):
        calls.append(sequence)
        return changes.get(sequence, [])

    with index.read(state, source) as reader:
        assert reader.artifact("missing") is None
        assert [r.occurrence_sequence for r in reader.occurrences("Claim:a")] == [0, 2, 3]
        assert reader.artifact("old").path == "claims/b.json"
        latest = reader.generation(state.head.sequence)
        assert reader.generation_for_oid(latest.git_oid) == latest
        assert reader.generation_for_semantic_root(latest.semantic_root) == latest
        assert reader.generation_for_oid("absent") is None
        assert latest.actor_id == state.head.record.actor_binding.actor_id
        assert latest.source_record_digest == state.head.record.changeset_digest
        assert reader.generation_for_candidate(latest.candidate_digest) is not None
    checked = index.generations_checked
    written = index.artifact_rows_written
    with index.read(state, source, at=coordinate(state.history[1], seeded)) as reader:
        assert reader.sequence == 1
        assert reader.artifact("old").occurrence_sequence == 0
        assert reader.generation_for_candidate(latest.candidate_digest) is None
        with pytest.raises(FormatError):
            reader.generation(2)
        with pytest.raises(FormatError):
            reader.resolve(coordinate(state.history[2], seeded))
    assert index.generations_checked == checked
    assert index.artifact_rows_written == written == 3
    assert calls == list(range(len(state.history)))
    with sqlite3.connect(index.path) as db:
        for query, params, expected in (
            (
                "SELECT * FROM accepted_generations WHERE semantic_root=? AND sequence<=?",
                (latest.semantic_root, latest.sequence),
                "generations_by_semantic_root",
            ),
            (
                "SELECT 1 FROM accepted_generations WHERE candidate_digest=? AND sequence<=?",
                (latest.candidate_digest, latest.sequence),
                "generations_by_candidate",
            ),
            (
                "SELECT * FROM artifact_versions "
                "WHERE artifact_digest=? AND occurrence_sequence<=?",
                ("old", latest.sequence),
                "versions_by_digest",
            ),
        ):
            plan = repr(db.execute("EXPLAIN QUERY PLAN " + query, params).fetchall())
            assert "SEARCH" in plan and expected in plan


def test_incremental_publication_rollback_restart_and_delete_rebuild(tmp_path, seeded):
    index = AcceptedHistoryIndex(tmp_path / "history.sqlite3")
    state = prefix(seeded, 3)
    with index.read(prefix(seeded, 2), lambda n, _prior: [envelope(str(n))]):
        pass
    initial_writes = index.generations_written

    def crash(n, _prior=None):
        raise RuntimeError("crash during synchronization")

    with pytest.raises(RuntimeError, match="crash"):
        with index.read(state, crash):
            pytest.fail("failed synchronization must not yield a reader")
    with sqlite3.connect(index.path) as db:
        assert db.execute("SELECT sequence FROM history_progress").fetchone() == (1,)
        assert db.execute("SELECT MAX(sequence) FROM accepted_generations").fetchone() == (1,)
    calls = []

    def source(n, _prior=None):
        calls.append(n)
        return [envelope(str(n))]

    with index.read(state, source):
        pass
    assert calls == [2]
    assert initial_writes == 2
    reopened = AcceptedHistoryIndex(index.path)
    calls.clear()
    with reopened.read(state, source) as reader:
        expected = reader.occurrences("Claim:a")
    # Restart trusts persisted rows only as far as its record's row digest
    # reproduces from them; unchanged rows need no re-derivation.
    assert calls == []
    assert reopened.generations_written == 0
    index.path.unlink()
    with reopened.read(state, source) as reader:
        assert reader.occurrences("Claim:a") == expected
    assert reopened.generations_written == 3


def test_external_changes_reconciled_and_failed_source_does_not_publish(tmp_path, seeded):
    index = AcceptedHistoryIndex(tmp_path / "history.sqlite3")
    state = prefix(seeded, 2)
    with index.read(state, lambda n, _prior: [envelope(str(n))]):
        pass
    with sqlite3.connect(index.path) as db:
        db.execute("UPDATE artifact_versions SET identity='Claim:tampered'")
        db.execute("UPDATE accepted_generations SET candidate_digest='fake' WHERE sequence=1")
    with index.read(state, lambda n, _prior: [envelope(str(n))]) as reader:
        assert reader.artifact("1").identity == "Claim:a"
        assert reader.generation_for_candidate("fake") is None
    index.invalidate()

    def fail(n, _prior=None):
        if n == 1:
            raise RuntimeError("unavailable verified source")
        return [envelope("different")]

    with pytest.raises(RuntimeError):
        with index.read(state, fail):
            pytest.fail("incomplete source must not yield a reader")
    with sqlite3.connect(index.path) as db:
        assert db.execute(
            "SELECT artifact_digest FROM artifact_versions ORDER BY occurrence_sequence"
        ).fetchall() == [("0",), ("1",)]


def test_mixed_coordinates_duplicate_oid_and_ambiguous_digest(tmp_path, seeded):
    state = prefix(seeded, 2)
    # The same OID can only be resolved with the complete coordinate, not an
    # arbitrary choice of the first occurrence. Synthetic adapter input tests it.
    # Keep the record resident: the synthetic OID names no commit that holds it.
    second = replace(
        state.history[1], oid=state.history[0].oid, retained_record=state.history[1].record
    )
    state = replace(state, history=(state.history[0], second), head=second)
    index = AcceptedHistoryIndex(tmp_path / "history.sqlite3")
    with index.read(state, lambda n, _prior: [envelope(identity=f"Claim:{n}")]) as reader:
        assert reader.resolve(coordinate(second, seeded)).sequence == 1
        with pytest.raises(FormatError):
            reader.resolve(coordinate(second, seeded).model_copy(update={"semantic_root": "wrong"}))
        with pytest.raises(FormatError, match="multiple identities"):
            reader.artifact("old")
        assert reader.identities_for_digest("old") == ("Claim:0", "Claim:1")
        assert reader.identities_for_digest("missing") == ()
        assert reader.artifact("old", identity="Claim:0").occurrence_sequence == 0
    with index.read(state, lambda n, _prior: [], at=coordinate(state.history[0], seeded)) as reader:
        assert reader.identities_for_digest("old") == ("Claim:0",)
    with index.read(prefix(seeded, 1), lambda n, _prior: [envelope(identity="Claim:0")]) as reader:
        assert reader.artifact("old").identity == "Claim:0"
        assert reader.identities_for_digest("old") == ("Claim:0",)


def test_instance_projection_parity_and_warm_no_history_source_work(seeded, monkeypatch):
    instance = seeded
    with instance.accepted_history_reader():
        pass  # Includes metadata fallback for missing historical publications.
    # Cold oracle uses frozen compiler row derivation directly from retained Git.
    from types import SimpleNamespace

    from cruxible_core.compiler.projection_artifacts import parse_projection_tree

    expected = []
    for n, generation in enumerate(instance.accepted_history()):
        at = instance.coordinate_for_oid(generation.oid)
        parsed = parse_projection_tree(
            instance.tree_at(generation.oid),
            bodies=instance.body_store(),
            coordinate=SimpleNamespace(
                **AcceptedCoordinate.from_internal(at).model_dump(),
                git_object_format=at.git_object_format,
                instance_id=at.instance_id,
            ),
        )
        changed = (
            None
            if n == 0
            else instance._ledger.changed_tree_paths(
                instance.accepted_history()[n - 1].oid, generation.oid
            )
        )
        expected.extend(
            (row.identity, row.artifact_digest, n, row.path)
            for row in parsed.envelopes
            if changed is None or row.path in changed
        )
    with instance.accepted_history_reader() as reader:
        actual = [
            (r.identity, r.artifact_digest, r.occurrence_sequence, r.path)
            for identity in sorted({r[0] for r in expected})
            for r in reader.occurrences(identity)
        ]
    assert sorted(actual) == sorted(expected)

    def no_source(*args, **kwargs):
        pytest.fail("warm lookup must not scan history, diff Git, or open historical projections")

    monkeypatch.setattr(instance, "accepted_history", no_source)
    monkeypatch.setattr(instance._ledger, "changed_tree_paths", no_source)
    monkeypatch.setattr("cruxible_core.runtime.instance.bind_projection", no_source)
    with instance.accepted_history_reader() as reader:
        assert reader.artifact(expected[-1][1]) is not None
    from cruxible_core.service.proposals.proposals import service_list_playbill_proposals

    assert service_list_playbill_proposals(instance).entries


def test_startup_keeps_a_healthy_or_busy_history_and_refuses_unsafe_companions(
    tmp_path, monkeypatch
):
    from cruxible_client.contracts.errors import ProjectionIntegrityError

    index = AcceptedHistoryIndex(tmp_path / "history.sqlite3")
    assert not index.discard_corrupt_file_on_open()
    assert not index.path.exists()
    db = sqlite3.connect(index.path)
    try:
        db.execute("CREATE TABLE retained (value INTEGER)")
    finally:
        db.close()
    original = index.path.read_bytes()
    assert not index.discard_corrupt_file_on_open()

    def locked(*args, **kwargs):
        error = sqlite3.OperationalError("database is locked")
        error.sqlite_errorcode = sqlite3.SQLITE_BUSY
        raise error

    with monkeypatch.context() as patch:
        patch.setattr(sqlite3, "connect", locked)
        with pytest.raises(ProjectionIntegrityError, match="cannot check"):
            index.discard_corrupt_file_on_open()
    companion = tmp_path / "history.sqlite3-shm"
    companion.symlink_to(index.path)
    with pytest.raises(ProjectionIntegrityError, match="regular files"):
        index.discard_corrupt_file_on_open()
    assert companion.is_symlink()
    assert index.path.read_bytes() == original


def _crash_image(tmp_path, *, orphan_shm=False):
    """Freeze committed WAL frames before the last writer can checkpoint them."""
    path = tmp_path / "history.sqlite3"
    source = tmp_path / "writer.sqlite3"
    with closing(sqlite3.connect(source)) as db:
        assert db.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        db.executescript(
            "CREATE TABLE retained (n INTEGER); INSERT INTO retained VALUES (1);"
            "CREATE TABLE other (n INTEGER); PRAGMA wal_checkpoint(TRUNCATE);"
            "INSERT INTO retained VALUES (2), (3);"
        )
        page = db.execute("SELECT rootpage FROM sqlite_master WHERE name='other'").fetchone()[0]
        offset = (page - 1) * db.execute("PRAGMA page_size").fetchone()[0]
        for suffix in ("", "-wal", "-shm") if orphan_shm else ("", "-wal"):
            path.with_name(path.name + suffix).write_bytes(
                source.with_name(source.name + suffix).read_bytes()
            )
    assert (tmp_path / "history.sqlite3-wal").stat().st_size > 32
    return path, offset


def _readonly_refusal(patch, code):
    # Some SQLite builds can recreate the WAL index read-only. Simulate only
    # the extended SQLite refusal. The writable retry uses real recovery.
    connect = sqlite3.connect
    calls = []

    def connect_history(database, **kwargs):
        calls.append((database, kwargs))
        if database.endswith("?mode=ro"):
            error = sqlite3.OperationalError("read-only history")
            error.sqlite_errorcode = code
            raise error
        return connect(database, **kwargs)

    patch.setattr(sqlite3, "connect", connect_history)
    return calls


@pytest.mark.parametrize(
    "orphan_shm, code",
    [
        (False, None),
        (True, None),
        (False, sqlite3.SQLITE_READONLY_RECOVERY),
        (False, sqlite3.SQLITE_READONLY_ROLLBACK),
        (False, sqlite3.SQLITE_READONLY_CANTINIT),
    ],
)
def test_startup_preserves_committed_uncheckpointed_wal_rows(
    tmp_path, monkeypatch, orphan_shm, code
):
    path, _ = _crash_image(tmp_path, orphan_shm=orphan_shm)
    with monkeypatch.context() as patch:
        if code is not None:
            calls = _readonly_refusal(patch, code)
        assert not AcceptedHistoryIndex(path).discard_corrupt_file_on_open()
        if code is not None:
            assert calls == [
                (path.as_uri() + "?mode=" + mode, {"uri": True, "timeout": 0})
                for mode in ("ro", "rw")
            ]
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT n FROM retained ORDER BY n").fetchall() == [(1,), (2,), (3,)]


@pytest.mark.parametrize("code", [sqlite3.SQLITE_READONLY, sqlite3.SQLITE_IOERR])
def test_startup_never_retries_unrelated_open_failures(tmp_path, monkeypatch, code):
    from cruxible_client.contracts.errors import ProjectionIntegrityError

    path, _ = _crash_image(tmp_path)
    calls = _readonly_refusal(monkeypatch, code)
    with pytest.raises(ProjectionIntegrityError, match="cannot check"):
        AcceptedHistoryIndex(path).discard_corrupt_file_on_open()
    assert calls == [(path.as_uri() + "?mode=ro", {"uri": True, "timeout": 0})]
    assert path.is_file() and (tmp_path / "history.sqlite3-wal").is_file()


@pytest.mark.parametrize("recovery", [False, True])
def test_startup_refuses_to_discard_a_changed_history(tmp_path, monkeypatch, recovery):
    from cruxible_client.contracts.errors import ProjectionIntegrityError

    path = tmp_path / "history.sqlite3"
    path.write_bytes(b"damaged index")
    index = AcceptedHistoryIndex(path)
    connect = sqlite3.connect

    def changed(database, **kwargs):
        if recovery:
            replacement = tmp_path / "replacement"
            replacement.write_bytes(b"replacement")
            replacement.replace(path)
        else:
            path.write_bytes(b"changed in place")
        return connect(database, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", changed)
    if recovery:
        _readonly_refusal(monkeypatch, sqlite3.SQLITE_READONLY_RECOVERY)
    with pytest.raises(ProjectionIntegrityError, match="changed during startup"):
        index.discard_corrupt_file_on_open()
    assert path.read_bytes() == (b"replacement" if recovery else b"changed in place")


@pytest.mark.parametrize("recovery", [False, True])
def test_startup_rebuilds_corrupt_wal_history_without_stale_verification(
    tmp_path, seeded, monkeypatch, recovery
):
    path, offset = _crash_image(tmp_path)
    with path.open("r+b") as file:
        file.seek(offset)
        file.write(b"damaged page")
    stamp = tmp_path / "history.sqlite3.verified.json"
    stamp.write_bytes(b"stale")
    index = AcceptedHistoryIndex(path)
    with monkeypatch.context() as patch:
        if recovery:
            _readonly_refusal(patch, sqlite3.SQLITE_READONLY_RECOVERY)
        assert index.discard_corrupt_file_on_open()
    assert not list(tmp_path.glob("history.sqlite3*"))
    with index.read(seeded._recovered, lambda n, _prior: [envelope(str(n))]) as reader:
        assert reader.generation(reader.sequence).git_oid == seeded._recovered.head.oid
    assert stamp.is_file() and stamp.read_bytes() != b"stale"
    index.close()


def test_schema_tampering_and_symlinks_refuse(tmp_path, seeded):
    from cruxible_client.contracts.errors import ProjectionIntegrityError

    index = AcceptedHistoryIndex(tmp_path / "history.sqlite3")
    state = prefix(seeded, 1)
    with index.read(state, lambda n, _prior: [envelope()]):
        pass
    with sqlite3.connect(index.path) as db:
        db.execute(
            "CREATE TRIGGER sabotage AFTER UPDATE ON history_progress "
            "BEGIN DELETE FROM artifact_versions; END"
        )
    with pytest.raises(ProjectionIntegrityError, match="schema differs"):
        with index.read(state, lambda n, _prior: [envelope()]):
            pytest.fail("unexpected schema must not be executed")
    link = tmp_path / "link.sqlite3"
    link.symlink_to(index.path)
    with pytest.raises(ProjectionIntegrityError, match="symlink"):
        with AcceptedHistoryIndex(link).read(state, lambda n, _prior: []):
            pass


def test_proposal_commit_preserves_only_previously_verified_history(tmp_path, seeded):
    index = AcceptedHistoryIndex(tmp_path / "working.sqlite3")
    state = prefix(seeded, 2)
    calls = []

    def source(sequence, _prior=None):
        calls.append(sequence)
        return [envelope(str(sequence))]

    with index.read(state, source):
        pass
    with index._lock, sqlite3.connect(index.path) as db:
        db.execute("BEGIN IMMEDIATE")
        before = index._file_stamp()
        db.execute("CREATE TABLE proposals (proposal_id TEXT PRIMARY KEY) STRICT")
        db.execute("INSERT INTO proposals VALUES ('p')")
        after = commit_working_write(db, index._file_stamp, before)
        index.proposal_committed(before, after)
        db.rollback()
    with index.read(state, source) as reader:
        assert reader.artifact("1") is not None
    assert calls == [0, 1]

    # An unexplained mutation before a known proposal update must not be
    # laundered into readiness by its post-commit callback.
    with sqlite3.connect(index.path) as db:
        db.execute("DELETE FROM artifact_versions")
    with index._lock, sqlite3.connect(index.path) as db:
        db.execute("BEGIN IMMEDIATE")
        before = index._file_stamp()
        db.execute("INSERT INTO proposals VALUES ('q')")
        after = commit_working_write(db, index._file_stamp, before)
        index.proposal_committed(before, after)
        db.rollback()
    with index.read(state, source) as reader:
        assert reader.artifact("1") is not None
    assert calls == [0, 1, 0, 1]


def test_proposal_trigger_cannot_mutate_history_through_shared_database(tmp_path, seeded):
    from cruxible_client.contracts.errors import ProjectionIntegrityError

    index = AcceptedHistoryIndex(tmp_path / "working.sqlite3")
    state = prefix(seeded, 1)
    with index.read(state, lambda n, _prior: [envelope()]):
        pass
    with sqlite3.connect(index.path) as db:
        db.execute("CREATE TABLE proposals (proposal_id TEXT PRIMARY KEY) STRICT")
        db.execute(
            "CREATE TRIGGER sabotage AFTER INSERT ON proposals "
            "BEGIN DELETE FROM artifact_versions; END"
        )
    with pytest.raises(ProjectionIntegrityError, match="schema differs"):
        with index.read(state, lambda n, _prior: [envelope()]):
            pytest.fail("proposal triggers must not bypass the shared schema check")


def test_member_locations_read_exact_evidence_without_history_scan(seeded, monkeypatch):
    # Generation 1 is creation's base kit; the seeded generations follow it.
    from cruxible_client.contracts.errors import ProjectionIntegrityError

    instance = seeded
    with instance.accepted_history_reader() as reader:
        generations = instance.accepted_history()
        generation = generations[3]
        member = generation.record.members[0]
        version = reader.artifact(member.candidate_artifact_digest)
        location = reader.claim_law_evidence(
            version.identity, artifact_digest=version.artifact_digest, path=version.path
        )
        assert location.sequence == 3
        assert reader.member_history(version.path) == (location,)
        requested = []

        def load(oid, path):
            requested.append((oid, path))
            return instance.blob_at(oid, path)

        result = reader.read_claim_law_evidence(
            version.identity,
            artifact_digest=version.artifact_digest,
            path=version.path,
            load_record=load,
        )
        assert result == generation.record.law_evidence[0]
        assert requested == [(generation.oid, "changesets/cs-00000000000000000003.json")]
        with pytest.raises(ProjectionIntegrityError, match="requested version"):
            reader.claim_law_evidence(version.identity, artifact_digest="wrong", path=version.path)
        with pytest.raises(ProjectionIntegrityError, match="unavailable"):
            reader.read_member_record(location, lambda oid, path: None)
        with pytest.raises(ProjectionIntegrityError, match="binding differs"):
            reader.read_member_record(
                location,
                lambda oid, path: instance.blob_at(
                    generations[4].oid, "changesets/cs-00000000000000000004.json"
                ),
            )
    checked = instance._accepted_history_index.generations_checked

    def no_scan(*args, **kwargs):
        pytest.fail("selected evidence read must not traverse accepted history")

    monkeypatch.setattr(instance, "accepted_history", no_scan)
    with instance.accepted_history_reader() as reader:
        assert (
            reader.read_claim_law_evidence(
                version.identity,
                artifact_digest=version.artifact_digest,
                path=version.path,
                load_record=load,
            )
            == result
        )
    assert instance._accepted_history_index.generations_checked == checked


def test_unchanged_member_evaluation_gets_its_own_location_and_cutoff(tmp_path, seeded):
    from cruxible_core.proposals.settlement import change_set_digest, render_change_set

    source = seeded._recovered
    original = source.history[3]
    member = original.record.members[0]
    with seeded.accepted_history_reader() as reader:
        version = reader.artifact(member.candidate_artifact_digest)
    row = ArtifactEnvelopeRow(
        version.identity, "claim", "test", version.path, version.artifact_digest, None, 1
    )
    record = original.record.model_copy(update={"sequence": 5})
    record = record.model_copy(update={"changeset_digest": change_set_digest(record).tagged})
    repeat = replace(
        original,
        sequence=5,
        oid="f" * len(original.oid),
        retained_record=record,
        record_digest=None,
    )
    state = replace(source, history=(*source.history, repeat), head=repeat)
    index = AcceptedHistoryIndex(tmp_path / "working.sqlite3")
    with index.read(state, lambda n, _prior: [row] if n == 3 else []) as reader:
        assert [v.occurrence_sequence for v in reader.occurrences(version.identity)] == [3]
        assert [m.sequence for m in reader.member_history(version.path)] == [3, 5]
        latest = reader.claim_law_evidence(
            version.identity, artifact_digest=version.artifact_digest, path=version.path
        )
        assert latest.sequence == 5
        assert (
            reader.read_member_record(latest, lambda oid, path: render_change_set(record)) == record
        )
    with index.read(
        state, lambda n, _prior: [row] if n == 3 else [], at=coordinate(original, seeded)
    ) as reader:
        assert (
            reader.claim_law_evidence(
                version.identity, artifact_digest=version.artifact_digest, path=version.path
            ).sequence
            == 3
        )


def test_old_narrow_history_schema_upgrades_and_rebuilds_member_locations(tmp_path, seeded):
    from cruxible_core.indexes.history.history_index import _HISTORY_SCHEMA

    path = tmp_path / "working.sqlite3"
    with sqlite3.connect(path) as db:
        db.executescript(_HISTORY_SCHEMA)
    index = AcceptedHistoryIndex(path)
    with index.read(seeded._recovered, lambda n, _prior: []) as reader:
        path = seeded.accepted_history()[2].record.members[0].path
        assert reader.member_history(path)[0].sequence == 2


def test_pre_links_history_schema_upgrades_and_backfills_artifact_links(tmp_path, seeded):
    from cruxible_core.indexes.history.history_index import _BASE_SCHEMA, _REVISION_SCHEMA

    path = tmp_path / "pre-links.sqlite3"
    with sqlite3.connect(path) as db:
        db.executescript(_BASE_SCHEMA + _REVISION_SCHEMA)
    index = AcceptedHistoryIndex(path)
    with index.read(
        seeded._recovered,
        lambda n, _prior: [],
        load_links=lambda seq: (
            (("subjects/k/s.json", f"claims/aa/CLM-{seq:032x}.json", "claim_subject"),)
            if seq == 2
            else ()
        ),
    ) as reader:
        assert reader.linked_paths(
            target_keys=("subjects/k/s.json",), link_kinds=("claim_subject",)
        ) == (f"claims/aa/CLM-{2:032x}.json",)


def test_binding_includes_compiler_and_read_handle_expires(tmp_path, seeded):
    index = AcceptedHistoryIndex(tmp_path / "history.sqlite3")
    state = prefix(seeded, 1)
    with index.read(state, lambda n, _prior: [envelope()]) as reader:
        assert reader.sequence == 0
        with pytest.raises(AttributeError):
            reader.sequence = 100
    with pytest.raises(sqlite3.ProgrammingError):
        reader.artifact("old")
    compiler = state.coordinate.compiler.model_copy(update={"schema_version": 999})
    generation = replace(state.head, compiler=compiler)
    changed = replace(
        state,
        head=generation,
        history=(generation,),
        coordinate=state.coordinate.model_copy(update={"compiler": compiler}),
    )
    with index.read(changed, lambda n, _prior: [envelope()]) as reader:
        assert reader.generation(0).schema_version == 999
    assert index.generations_checked == 2


def test_real_successor_uses_only_changed_paths(tmp_path, monkeypatch):
    from tests.core_support._claim_authoring_support import (
        create_subjects,
        service_propose_playbill_claim,
    )
    from tests.core_support._knowledge_loop_support import (
        TIMESTAMP,
        activate,
        authoring,
        subject_shell,
    )

    instance, owner = seed_claims(tmp_path)
    # A Claim never creates its Subject: the work item is accepted first.
    create_subjects(instance, (subject_shell("wi-new"),), timestamp=TIMESTAMP)
    with instance.accepted_history_reader():
        pass
    index = instance._accepted_history_index
    checked = index.generations_checked
    old = instance.accepted_coordinate()
    proposal = service_propose_playbill_claim(
        instance,
        authoring=authoring("wi-new", "ready", with_claim_type=False),
        actor_id="owner",
        proposal_name="history-successor",
        timestamp=TIMESTAMP,
    )
    activate(instance, owner, proposal)
    changed = instance._ledger.changed_tree_paths(
        old.git_oid, instance.accepted_coordinate().git_oid
    )
    calls = []
    original = instance._ledger.changed_tree_paths

    def diff(before, after):
        calls.append((before, after))
        return original(before, after)

    def no_cold_tree(*args, **kwargs):
        pytest.fail("published successor must not reconstruct a full historical tree")

    monkeypatch.setattr(instance._ledger, "changed_tree_paths", diff)
    monkeypatch.setattr(instance._ledger, "read_tree", no_cold_tree)
    with instance.accepted_history_reader() as reader:
        assert (
            reader.generation_for_candidate(proposal.proposal.proposal.candidate.candidate_digest)
            is not None
        )
    assert calls == [(old.git_oid, instance.accepted_coordinate().git_oid)]
    assert index.generations_checked == checked + 1
    with sqlite3.connect(index.path) as db:
        indexed_paths = {
            row[0]
            for row in db.execute(
                "SELECT path FROM artifact_versions WHERE occurrence_sequence=?",
                (instance._recovered.head.sequence,),
            )
        }
    assert indexed_paths <= set(changed)
    assert indexed_paths  # New Claim and Subject, without untouched artifact copies.


def test_file_replacement_during_reader_revokes_readiness(tmp_path, seeded):
    from cruxible_client.contracts.errors import ProjectionIntegrityError

    index = AcceptedHistoryIndex(tmp_path / "history.sqlite3")
    state = prefix(seeded, 1)
    with index.read(state, lambda n, _prior: [envelope()]):
        pass
    replacement = tmp_path / "replacement.sqlite3"
    with sqlite3.connect(replacement) as destination, sqlite3.connect(index.path) as source:
        source.backup(destination)
    with pytest.raises(ProjectionIntegrityError, match="replaced during read"):
        with index.read(state, lambda n, _prior: [envelope()]) as reader:
            assert reader.artifact("old") is not None
            replacement.replace(index.path)
    assert index._ready is None
    with index.read(state, lambda n, _prior: [envelope()]) as reader:
        assert reader.artifact("old") is not None


def test_held_reader_allows_publication_and_keeps_snapshot(tmp_path, seeded):
    from concurrent.futures import ThreadPoolExecutor

    index = AcceptedHistoryIndex(tmp_path / "history.sqlite3")

    def source(n, _prior=None):
        return [envelope(str(n))]

    with ThreadPoolExecutor(max_workers=1) as workers:
        with index.read(prefix(seeded, 2), source) as old_reader:

            def publish():
                with index.read(prefix(seeded, 3), source) as new_reader:
                    return new_reader.artifact("2")

            assert workers.submit(publish).result(timeout=2).occurrence_sequence == 2
            # Check the actual snapshot, not just the public cutoff filter.
            assert old_reader._connection.execute(
                "SELECT MAX(sequence) FROM accepted_generations"
            ).fetchone() == (1,)
            assert old_reader.artifact("2") is None
            with pytest.raises(sqlite3.OperationalError, match="readonly"):
                old_reader._connection.execute("DELETE FROM artifact_versions")
    with index.read(prefix(seeded, 3), source) as reader:
        assert reader.artifact("2") is not None


def test_held_reader_does_not_block_other_process_writer(tmp_path, seeded):
    import subprocess
    import sys

    index = AcceptedHistoryIndex(tmp_path / "history.sqlite3")
    with index.read(prefix(seeded, 2), lambda n, _prior: [envelope(str(n))]):
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                """
import sqlite3, sys
with sqlite3.connect(sys.argv[1], timeout=0.2) as db:
    assert db.execute('PRAGMA journal_mode').fetchone() == ('wal',)
    db.execute('BEGIN IMMEDIATE')
    db.execute('UPDATE history_progress SET sequence=sequence WHERE singleton=1')
""",
                str(index.path),
            ],
            capture_output=True,
            text=True,
            timeout=3,
        )
        assert result.returncode == 0, result.stderr


def test_instance_reader_releases_state_lock_and_accepts_second_reader(seeded):
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=1) as workers:
        with seeded.accepted_history_reader() as first:

            def acquire():
                with seeded._state_lock:
                    pass
                with seeded.accepted_history_reader() as second:
                    return second.sequence

            assert workers.submit(acquire).result(timeout=2) == first.sequence


def test_caller_exception_does_not_undo_completed_sync(tmp_path, seeded):
    index = AcceptedHistoryIndex(tmp_path / "history.sqlite3")
    with pytest.raises(RuntimeError, match="caller"):
        with index.read(prefix(seeded, 2), lambda n, _prior: [envelope(str(n))]):
            raise RuntimeError("caller failed after acquiring a snapshot")
    with sqlite3.connect(index.path) as db:
        assert db.execute("SELECT sequence FROM history_progress").fetchone() == (1,)


def test_proposal_file_reads_are_outside_history_snapshot(seeded, monkeypatch):
    from contextlib import contextmanager

    from cruxible_core.service.proposals.proposals import service_list_playbill_proposals

    original_reader = seeded.accepted_history_reader
    active = False

    @contextmanager
    def reader_scope(**kwargs):
        nonlocal active
        with original_reader(**kwargs) as reader:
            active = True
            try:
                yield reader
            finally:
                active = False

    evidence = seeded.proposal_evidence()
    monkeypatch.setattr(seeded, "proposal_evidence", lambda: evidence)
    monkeypatch.setattr(seeded, "accepted_history_reader", reader_scope)
    for name in ("list_admissions", "read_evaluation", "read_candidate"):
        original = getattr(evidence, name)

        def read_file(*args, _original=original, **kwargs):
            assert not active, "proposal file IO held the history snapshot open"
            return _original(*args, **kwargs)

        monkeypatch.setattr(evidence, name, read_file)
    assert service_list_playbill_proposals(seeded).entries


def test_history_rebuild_reads_only_each_successors_changed_members(tmp_path, monkeypatch):
    """A rebuild re-derives each successor from its delta alone.

    The replay-verified record prefix supplies change-set context, so a rebuild
    neither reads nor authenticates whole historical trees, published or not,
    and it produces exactly the rows the published projections give.
    """

    from cruxible_core.runtime import instance as instance_module

    instance, _ = seed_claims(tmp_path)
    index = instance._accepted_history_index

    def rows():
        with instance.accepted_history_reader():
            pass
        with sqlite3.connect(index.path) as db:
            return (
                db.execute("SELECT * FROM artifact_versions ORDER BY 1,2,3").fetchall(),
                db.execute("SELECT * FROM accepted_member_locations ORDER BY 1,2").fetchall(),
            )

    published = rows()
    trees: list[str] = []
    read_tree = instance_module.read_registered_tree
    bind = instance_module.bind_projection

    def counted_tree(repository, oid, **kwargs):
        trees.append(oid)
        return read_tree(repository, oid, **kwargs)

    def counted_bind(manifest, *, expected):
        trees.append(expected.git_oid)
        return bind(manifest, expected=expected)

    monkeypatch.setattr(instance_module, "read_registered_tree", counted_tree)
    monkeypatch.setattr(instance_module, "bind_projection", counted_bind)
    index.path.unlink()
    assert rows() == published
    assert set(trees) <= {instance.accepted_history()[0].oid}
    # Without any publication the successor rows are unchanged as well.
    monkeypatch.setattr(
        instance_module, "projection_manifest_name", lambda request: "missing-publication.json"
    )
    index.path.unlink()
    assert rows() == published


def test_detached_reads_after_a_restart_verify_the_file_once(tmp_path, seeded, monkeypatch):
    """A preview after a restart re-hashes the history rows once, not on every read (perf B5).

    The first detached read verifies the recorded readiness over a private copy;
    the working file at that stamp is then known to be at the head, so later
    reads take its clean snapshot and answer what the copies answered.
    """

    from cruxible_core.indexes.history import history_index as module

    state = seeded._recovered
    index = AcceptedHistoryIndex(tmp_path / "history.sqlite3")
    with index.read(state, lambda n, _prior: [envelope(str(n))]):
        pass
    index.close()
    chains, copies = [], []
    real_chain, real_copy = module._history_chain, AcceptedHistoryIndex._copy_working_rows

    def chain(connection, *, through):
        chains.append(through)
        return real_chain(connection, through=through)

    def copy(self, memory, *, stamp):
        copies.append(stamp)
        return real_copy(self, memory, stamp=stamp)

    monkeypatch.setattr(module, "_history_chain", chain)
    monkeypatch.setattr(AcceptedHistoryIndex, "_copy_working_rows", copy)
    reopened = AcceptedHistoryIndex(index.path)
    answers = []
    with module.detached_history_reads():
        for _ in range(3):
            with reopened.read(state, lambda n, _prior: pytest.fail("no re-derivation")) as reader:
                answers.append(
                    (reader.sequence, reader.occurrences("Claim:a"), reader.artifact("1"))
                )
    assert len(set(map(repr, answers))) == 1
    assert chains == [state.head.sequence] and len(copies) == 1
    assert reopened.generations_checked == 0
    reopened.close()


def test_a_file_that_moved_under_the_reader_reverifies_instead_of_rederiving(tmp_path, seeded):
    """Another writer's commit re-checks the verified prefix, not every generation (perf E2).

    Rows it left as they were are re-hashed against the chain this process
    recorded; a row it changed still fails that check and is reconciled from
    the ledger as before.
    """

    state = seeded._recovered
    index = AcceptedHistoryIndex(tmp_path / "history.sqlite3")
    with index.read(state, lambda n, _prior: [envelope(str(n))]):
        pass
    calls = []

    def source(n, _prior=None):
        calls.append(n)
        return [envelope(str(n))]

    with sqlite3.connect(index.path) as db:
        db.execute("UPDATE history_progress SET sequence=sequence")
    with index.read(state, source) as reader:
        assert reader.artifact("1").identity == "Claim:a"
    assert calls == []
    with sqlite3.connect(index.path) as db:
        db.execute("UPDATE artifact_versions SET identity='Claim:tampered'")
    with index.read(state, source) as reader:
        assert reader.artifact("1").identity == "Claim:a"
    assert calls == list(range(len(state.history)))
    index.close()


def test_member_history_refuses_a_generation_without_its_source_record(seeded, monkeypatch):
    from cruxible_client.contracts.errors import ProjectionIntegrityError
    from cruxible_core.indexes.history.history_index import HistoryReader

    path = seeded._recovered.head.record.members[0].path
    original = HistoryReader.generation

    def missing_path(self, sequence):
        return replace(original(self, sequence), source_record_path=None)

    monkeypatch.setattr(HistoryReader, "generation", missing_path)
    with pytest.raises(ProjectionIntegrityError, match="no source record path"):
        seeded.member_record_history((path,))


def test_changed_record_source_cannot_reuse_or_poison_the_previous_sources_pool(
    seeded, monkeypatch
):
    from cruxible_client.contracts.errors import ProjectionIntegrityError

    path = seeded._recovered.head.record.members[0].path
    with seeded.accepted_history_reader() as history:
        location = history.latest_member(path)
        generation = history.generation(location.sequence)
    original = seeded.retained_record_reader()
    member = original.member(generation, location.member_ordinal)
    old_pool = seeded.verified_change_set_records
    monkeypatch.setattr(seeded, "blob_at", lambda oid, path: None)
    changed = seeded.retained_record_reader()
    assert seeded.verified_change_set_records is not old_pool
    with pytest.raises(ProjectionIntegrityError, match="source record is unavailable"):
        changed.member(generation, location.member_ordinal)
    # A held reader remains bound to its original immutable source; its hits
    # cannot turn the new adapter's missing bytes into a verified record.
    assert original.member(generation, location.member_ordinal) == member
    with pytest.raises(ProjectionIntegrityError, match="source record is unavailable"):
        seeded.retained_record_reader().member(generation, location.member_ordinal)


def test_projection_opens_record_reader_only_for_historical_facts(seeded, monkeypatch):
    path = seeded._recovered.head.record.members[0].path
    original = seeded.retained_record_reader
    readers = []

    def open_records():
        reader = original()
        readers.append(reader)
        return reader

    monkeypatch.setattr(seeded, "retained_record_reader", open_records)
    with seeded.bind_accepted_projection(seeded.accepted_coordinate()) as projection:
        assert readers == []
        projection.typed.envelopes()
        assert projection.typed.member_bytes(path)
        assert readers == []
        expected = projection.typed._compile_paths((path,))
        assert len(readers) == 1
        assert projection.typed._compile_paths((path,)) == expected
        assert len(readers) == 1


def test_record_source_binding_does_not_keep_its_owner_alive():
    import weakref

    from cruxible_core.runtime.instance import _record_source_binding

    class Source:
        def blob_at(self, oid, path):
            return None

    source = Source()
    ref = weakref.ref(source)
    binding = _record_source_binding(source.blob_at, source)
    assert binding[1] is Source.blob_at
    del source
    assert ref() is None


@pytest.mark.parametrize("seed", range(8))
def test_batched_member_identities_answer_as_the_per_member_lookup(seed):
    """One chunked read per generation gives each member the identity it always had.

    Mixed generations: creates, revisions, retirements (members located by their
    predecessor digest), paths reused by a later identity, and one digest held by
    two identities at a path (ambiguous, so no identity).
    """
    import random

    from cruxible_core.indexes.history import history_index

    rng = random.Random(seed)
    connection = sqlite3.connect(":memory:")
    connection.executescript(history_index._SCHEMA)
    live: dict[str, tuple[str, str]] = {}  # identity -> (path, digest)
    retired: list[tuple[str, str]] = []
    paths = [f"claims/p{index}.json" for index in range(12)]
    generations = 40
    for sequence in range(generations):
        connection.execute(
            "INSERT INTO accepted_generations VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                sequence,
                f"oid{sequence}",
                "s",
                "g",
                "c",
                1,
                sequence - 1 if sequence else None,
                *((f"cand{sequence}", "a", f"cs{sequence}", "d") if sequence else (None,) * 4),
            ),
        )
        rows = set()
        for _ in range(rng.randint(1, 6)):
            move = rng.random()
            if move < 0.4 or not live:
                identity = f"Claim:{sequence}-{rng.randrange(10**6)}"
                path = rng.choice(paths)  # paths repeat across identities
                digest = f"d{rng.randrange(60)}"  # digests repeat across paths
                live[identity] = (path, digest)
            elif move < 0.8:
                identity = rng.choice(sorted(live))
                path = live[identity][0]
                digest = f"d{rng.randrange(60)}"
                live[identity] = (path, digest)
            else:
                identity = rng.choice(sorted(live))
                retired.append(live.pop(identity))
                continue
            rows.add((identity, digest, sequence, path, None, 1))
        for row in rows:
            connection.execute("INSERT OR IGNORE INTO artifact_versions VALUES (?,?,?,?,?,?)", row)
    seen = [
        tuple(row)
        for row in connection.execute("SELECT path,artifact_digest FROM artifact_versions")
    ]
    assert any(
        count > 1
        for (count,) in connection.execute(
            "SELECT count(DISTINCT identity) FROM artifact_versions GROUP BY path,artifact_digest"
        )
    ), "the world must hold an ambiguous version"
    for through in sorted(rng.sample(range(generations), 10)):
        pairs = [
            *rng.sample(seen, min(len(seen), 30)),
            *retired[:5],
            ("claims/missing.json", "d1"),
            (paths[0], None),
        ]
        rng.shuffle(pairs)
        expected = {}
        for path, digest in pairs:
            found = connection.execute(
                "SELECT DISTINCT identity FROM artifact_versions WHERE path=? "
                "AND artifact_digest=? AND occurrence_sequence<=? LIMIT 2",
                (path, digest, through),
            ).fetchall()
            expected[(path, digest)] = found[0][0] if len(found) == 1 else None
        actual = history_index._member_identities(connection, pairs, through=through)
        assert {pair: actual.get(pair) for pair in pairs} == expected
