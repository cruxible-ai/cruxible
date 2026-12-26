"""The benchmark only opens disposable copies, even when a trial fails."""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

import pytest
from benchmarks import daemon_memory

_ID = "inst_1234567890abcdef"


def _copy(source: Path, destination: Path) -> None:
    shutil.copytree(source, destination, symlinks=True)


def test_seed_limits_state_and_only_removes_copied_locks(tmp_path, monkeypatch):
    monkeypatch.setattr(daemon_memory, "_clone", _copy)
    source, seed = tmp_path / "original", tmp_path / "seed"
    for name in ("instances/" + _ID, "instances/other", "trust", "daemon"):
        directory = source / name
        directory.mkdir(parents=True)
        (directory / "lock").touch()
        (directory / ".writer.lock").touch()
        (directory / ".lock").touch()
        (directory / "uv.lock").touch()
        (directory / "data").write_bytes(b"source")
    daemon_memory._seed(source, seed, _ID)
    assert not (seed / "instances" / "other").exists()
    for name in ("instances/" + _ID, "trust", "daemon"):
        assert (source / name / "lock").exists()
        assert (source / name / ".writer.lock").exists()
        assert {p.name for p in (seed / name).iterdir()} == {"data", "uv.lock"}
    with pytest.raises(ValueError, match="Invalid instance"):
        daemon_memory._seed(source, tmp_path / "bad", "../daemon")
    (source / "trust" / "link").symlink_to(source / "daemon")
    with pytest.raises(ValueError, match="link"):
        daemon_memory._seed(source, tmp_path / "linked", _ID)


@pytest.mark.parametrize("malloc", [False, True])
def test_trial_clears_inherited_auth_and_paths_and_cleans_up_on_failure(
    tmp_path, monkeypatch, malloc
):
    monkeypatch.setattr(daemon_memory, "_clone", _copy)
    monkeypatch.setenv("CRUXIBLE_SERVER_URL", "must-not-connect")
    monkeypatch.setenv("PYTHONMALLOC", "debug")
    seed = tmp_path / "seed"
    seed.mkdir()
    (seed / "data").write_bytes(b"seed")

    def child(command, *, cwd, env):
        assert Path(env["CRUXIBLE_STATE_ROOT"]) == cwd != seed
        assert Path(env["HOME"]).parent == Path(env["TMPDIR"]).parent == cwd.parent
        assert "CRUXIBLE_SERVER_URL" not in env
        assert env.get("PYTHONMALLOC") == ("malloc" if malloc else None)
        (cwd / "data").write_bytes(b"changed")
        raise RuntimeError("trial failed")

    monkeypatch.setattr(daemon_memory.subprocess, "check_output", child)
    with pytest.raises(RuntimeError, match="trial failed"):
        daemon_memory._trial(seed, tmp_path, _ID, "now", malloc=malloc)
    assert list(tmp_path.iterdir()) == [seed]
    assert (seed / "data").read_bytes() == b"seed"


@pytest.mark.parametrize("different", [None, "head", "items"])
def test_comparison_uses_one_seed_rotates_trials_and_rejects_drift(
    tmp_path, monkeypatch, capsys, different
):
    import json

    seeds = []
    stamps = set()

    def seed(source, target, instance_id):
        assert source == tmp_path and instance_id == _ID
        seeds.append(target)
        target.mkdir()

    def trial(seed, source, instance_id, timestamp, *, malloc, extra_pairs):
        assert extra_pairs == 0
        assert seeds == [seed] and seed.exists() and instance_id == _ID
        stamps.add(timestamp)
        data = {"head": "same", "generation": 3, "items": 7}
        if different and malloc:
            data[different] = "other" if different == "head" else 8
        return data

    monkeypatch.setattr(daemon_memory, "_seed", seed)
    monkeypatch.setattr(daemon_memory, "_trial", trial)
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(
        sys,
        "argv",
        ["bench", "--baseline", str(tmp_path), "--state-root", str(tmp_path), "--instance-id", _ID],
    )
    if different:
        with pytest.raises(RuntimeError, match="different accepted heads or next item counts"):
            daemon_memory.main()
    else:
        daemon_memory.main()
        arms = [json.loads(line)["arm"] for line in capsys.readouterr().out.splitlines()]
        a, b, c = "baseline", "branch", "malloc"
        assert arms == [a, b, c, b, c, a, c, a, b]
    assert len(stamps) == 1
    assert len(seeds) == 1 and not seeds[0].parent.exists()


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS footprint and APFS clones")
@pytest.mark.parametrize(("extra_pairs", "malloc"), [(0, False), (0, True), (2, False)])
def test_one_fresh_trial_reports_every_stage_on_the_cloned_head(tmp_path, extra_pairs, malloc):
    from tests.core_support._support import initialize_fresh

    from cruxible_client.contracts.canonical import canonical_bytes

    instance, _owner = initialize_fresh(tmp_path, instance_id=_ID)
    coordinate = instance.accepted_coordinate()
    seed = tmp_path / "seed"
    (seed / "instances").mkdir(parents=True)
    (seed / "trust").mkdir()
    (seed / "daemon").mkdir()
    daemon_memory._clone(tmp_path / "managed-sha256", seed / "instances" / _ID)
    (seed / "trust" / f"{_ID}.json").write_bytes(
        canonical_bytes(instance.trust_root.model_dump(mode="json"))
    )
    data = daemon_memory._trial(
        seed,
        Path(__file__).resolve().parents[2],
        _ID,
        "2026-10-01T00:00:00+00:00",
        malloc=malloc,
        extra_pairs=extra_pairs,
    )
    assert data["head"] == coordinate.git_oid
    assert data["after_stats"]["peak"] >= data["after_stats"]["footprint"] > 0
    expected = ["imports", "open", "cold_orient", "warm_orient", "next"]
    for i in range(1, extra_pairs + 1):
        expected.extend((f"orient_{i}", f"next_{i}"))
    assert list(data["stages"]) == expected
    for stage in data["stages"].values():
        assert stage["peak"] >= stage["footprint"] > 0
        assert stage["seconds"] > 0
        assert stage["allocator_seconds"] > 0
        if malloc:
            assert stage["allocator"] == {}
        else:
            assert stage["allocator"]["arenas allocated current"] > 0


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS footprint and APFS clones")
def test_warm_workload_trial_reports_warm_stages_without_mutating_seed(tmp_path):
    import subprocess
    from datetime import UTC, datetime

    from tests.core_support._support import initialize_fresh

    from cruxible_client.contracts.canonical import canonical_bytes
    from cruxible_core.consumers.next import facts as next_facts

    instance, _owner = initialize_fresh(tmp_path, instance_id=_ID)
    coordinate = instance.accepted_coordinate()
    now = datetime(2026, 10, 1, 0, 0, tzinfo=UTC)

    # First verify a seed with no next-facts store is rejected under workload="warm".
    cold_seed = tmp_path / "cold-seed"
    (cold_seed / "instances").mkdir(parents=True)
    (cold_seed / "trust").mkdir()
    (cold_seed / "daemon").mkdir()
    daemon_memory._clone(tmp_path / "managed-sha256", cold_seed / "instances" / _ID)
    (cold_seed / "trust" / f"{_ID}.json").write_bytes(
        canonical_bytes(instance.trust_root.model_dump(mode="json"))
    )
    with pytest.raises(subprocess.CalledProcessError):
        daemon_memory._trial(
            cold_seed,
            Path(__file__).resolve().parents[2],
            _ID,
            now.isoformat(),
            malloc=False,
            workload="warm",
        )

    # Now build next-facts on the instance so SQLite claim_facts can serve warm.
    next_facts.catch_up(instance, now=now)
    seed = tmp_path / "seed"
    (seed / "instances").mkdir(parents=True)
    (seed / "trust").mkdir()
    (seed / "daemon").mkdir()
    daemon_memory._clone(tmp_path / "managed-sha256", seed / "instances" / _ID)
    (seed / "trust" / f"{_ID}.json").write_bytes(
        canonical_bytes(instance.trust_root.model_dump(mode="json"))
    )
    facts_db = seed / "instances" / _ID / "exhaust" / "next" / "facts" / "state.sqlite3"
    assert facts_db.is_file()

    data = daemon_memory._trial(
        seed,
        Path(__file__).resolve().parents[2],
        _ID,
        now.isoformat(),
        malloc=False,
        workload="warm",
    )
    assert data["workload"] == "warm"
    assert data["served_paths"] == {"orient": "sqlite", "next": "sqlite"}
    assert data["head"] == coordinate.git_oid
    assert list(data["stages"]) == [
        "imports",
        "open",
        "warm_orient_1",
        "warm_orient_2",
        "warm_next",
        "get_200",
    ]
    assert data["get_count"] >= 0
    for stage in data["stages"].values():
        assert stage["peak"] >= stage["footprint"] > 0
        assert stage["seconds"] > 0
        assert stage["allocator"]["arenas allocated current"] > 0

    # A cold trial on the same warm seed still runs the oracle without mutating the seed.
    cold_data = daemon_memory._trial(
        seed,
        Path(__file__).resolve().parents[2],
        _ID,
        now.isoformat(),
        malloc=False,
        workload="cold",
    )
    assert cold_data["workload"] == "cold"
    assert cold_data["served_paths"] == {"orient": "oracle", "next": "oracle"}
    assert facts_db.is_file()


def test_skip_malloc_and_workload_flags_rotate_two_arms(tmp_path, monkeypatch, capsys):
    import json

    seen_workloads = []

    def seed(source, target, instance_id):
        target.mkdir()

    def trial(seed, source, instance_id, timestamp, *, malloc, extra_pairs, workload="cold"):
        assert malloc is False
        assert extra_pairs == 0
        seen_workloads.append(workload)
        return {"head": "same", "generation": 3, "items": 1}

    monkeypatch.setattr(daemon_memory, "_seed", seed)
    monkeypatch.setattr(daemon_memory, "_trial", trial)
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "bench",
            "--baseline",
            str(tmp_path),
            "--state-root",
            str(tmp_path),
            "--instance-id",
            _ID,
            "--runs",
            "2",
            "--workload",
            "warm",
            "--skip-malloc",
        ],
    )
    daemon_memory.main()
    arms = [json.loads(line)["arm"] for line in capsys.readouterr().out.splitlines()]
    assert arms == ["baseline", "branch", "branch", "baseline"]
    assert seen_workloads == ["warm", "warm", "warm", "warm"]
