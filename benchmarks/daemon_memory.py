r"""Compare two source trees and macOS allocators on disposable APFS clones.

Export the baseline with `git archive REV src packages/cruxible-client/src`
and extract it in an empty directory. Run from the fixed checkout.

    uv run python benchmarks/daemon_memory.py --baseline DIR \
        --state-root ROOT --instance-id ID --runs 3

Only cp reads the input state. One seed supplies every trial, each in a fresh
interpreter with a separate home and state root. Output is one JSON object per
trial. Times exclude cloning and measurement. Peaks are process lifetime peaks.
Use --extra-pairs 2 to see whether the footprint persists through later reads.
"""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

Workload = Literal["cold", "warm"]


def _clone(source: Path, target: Path) -> None:
    # Never substitute a symlink or a hard link to the input.
    subprocess.run(["/bin/cp", "-c", "-R", source, target], check=True)


def _seed(source: Path, target: Path, instance_id: str) -> None:
    if not re.fullmatch(r"inst_[0-9a-f]{16}", instance_id):
        raise ValueError("Invalid instance ID")
    (target / "instances").mkdir(parents=True)
    for relative in (Path("instances") / instance_id, Path("trust"), Path("daemon")):
        _clone(source / relative, target / relative)
    for path in target.rglob("*"):
        if path.is_symlink() or path.is_socket() or path.name in {"alternates", "commondir"}:
            raise ValueError("The clone contains a link, socket or external Git reference")
        is_lock = path.name == "lock" or path.name.endswith(".lock")
        if is_lock and path.name != "uv.lock" and path.is_file():
            path.unlink()


def _footprint() -> tuple[int, int]:
    # Darwin sys/resource.h, rusage_info_v4. The UUID occupies two 64-bit
    # words. ri_phys_footprint and ri_lifetime_max_phys_footprint are bytes.
    usage = (ctypes.c_uint64 * 37)()
    if ctypes.CDLL(None).proc_pid_rusage(os.getpid(), 4, ctypes.byref(usage)) != 0:
        raise RuntimeError("proc_pid_rusage failed")
    return usage[9], usage[30]


def _allocator_stats() -> tuple[dict[str, int], float]:
    # CPython writes to the C stderr stream. malloc has no pymalloc arena rows.
    with tempfile.TemporaryFile() as log:
        stderr = os.dup(2)
        try:
            os.dup2(log.fileno(), 2)
            start = time.perf_counter()
            sys._debugmallocstats()
            elapsed = time.perf_counter() - start
        finally:
            os.dup2(stderr, 2)
            os.close(stderr)
        log.seek(0)
        output = log.read().decode()
    stats = {
        key: int(value.replace(",", ""))
        for key, value in re.findall(
            r"^# (arenas allocated current|arenas reclaimed|bytes in allocated blocks|"
            r"bytes in available blocks)\s+=\s+([\d,]+)",
            output,
            re.MULTILINE,
        )
    }
    return stats, elapsed


def _align_cloned_reobs_cursor(instance_root: Path, instance_id: str) -> None:
    """Re-bind the disposable clone's reobs_journal inode so SQLite claim_facts stays warm."""

    from cruxible_core.evidence.claim_reobservations import reobservation_journal_identity

    identity = reobservation_journal_identity(
        instance_root, exhaust="exhaust", instance_id=instance_id
    )
    if identity is None:
        return
    facts_db = instance_root / "exhaust" / "next" / "facts" / "state.sqlite3"
    if not facts_db.is_file():
        return
    connection = sqlite3.connect(facts_db)
    try:
        has_table = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='cursors'"
        ).fetchone()
        if has_table is not None:
            connection.execute("UPDATE cursors SET reobs_journal = ?", (identity[0],))
            connection.commit()
    finally:
        connection.close()


def _disable_cloned_next_facts(instance_root: Path) -> None:
    """Remove the disposable clone's next-facts store so cold trials always run the oracle."""

    facts_dir = instance_root / "exhaust" / "next" / "facts"
    if facts_dir.exists():
        shutil.rmtree(facts_dir)


def _measure(
    instance_id: str,
    timestamp: str,
    extra_pairs: int,
    workload: Workload = "cold",
) -> None:
    """Child only. No argument selects a state directory or remote endpoint."""
    root = Path.cwd()
    if root.name != "state" or root.parent != Path.home().parent:
        raise ValueError("Expected an isolated trial directory")
    now = datetime.fromisoformat(timestamp)
    stages: dict[str, Any] = {}

    def measure(name: str, start: float) -> None:
        elapsed = time.perf_counter() - start
        current, peak = _footprint()
        stats, stats_elapsed = _allocator_stats()
        stages[name] = {
            "seconds": elapsed,
            "footprint": current,
            "peak": peak,
            "allocator": stats,
            "allocator_seconds": stats_elapsed,
        }

    start = time.perf_counter()
    import cruxible_client
    import cruxible_core
    from cruxible_client.contracts.get_request import GetRequest
    from cruxible_client.contracts.types import TrustRoot
    from cruxible_core.consumers.next import facts as next_facts_mod
    from cruxible_core.coverage.contracts import CoverageAccessProfile
    from cruxible_core.runtime.instance import PlaybillInstance
    from cruxible_core.service.discovery.get import service_playbill_get
    from cruxible_core.service.discovery.next import NextRequest, service_playbill_next
    from cruxible_core.service.discovery.orient import service_playbill_orient
    from cruxible_core.storage.cas import BodyAccessContext

    measure("imports", start)
    sources = os.environ["PYTHONPATH"].split(os.pathsep)
    for package, source in zip((cruxible_core, cruxible_client), sources, strict=True):
        path = package.__file__
        if path is None or not Path(path).resolve().is_relative_to(source):
            raise RuntimeError("Unexpected source tree")
    instance_root = root / "instances" / instance_id
    if workload == "warm":
        _align_cloned_reobs_cursor(instance_root, instance_id)
    else:
        _disable_cloned_next_facts(instance_root)

    # Observe and verify the actual serving path taken by orient and next.
    orient_paths: list[str] = []
    next_paths: list[str] = []
    orig_tally = next_facts_mod.claim_status_tally
    orig_served = next_facts_mod.served_claim_rows

    def tracked_tally(*args: Any, **kwargs: Any) -> Any:
        result = orig_tally(*args, **kwargs)
        orient_paths.append("sqlite" if result is not None else "oracle")
        return result

    def tracked_served(*args: Any, **kwargs: Any) -> Any:
        result = orig_served(*args, **kwargs)
        next_paths.append("sqlite" if result is not None else "oracle")
        return result

    setattr(next_facts_mod, "claim_status_tally", tracked_tally)
    setattr(next_facts_mod, "served_claim_rows", tracked_served)

    trust = TrustRoot.model_validate_json((root / "trust" / f"{instance_id}.json").read_bytes())
    start = time.perf_counter()
    instance = PlaybillInstance.open(instance_root, trust_root=trust)
    measure("open", start)
    request = NextRequest(
        evaluation_time=now,
        access_profile=CoverageAccessProfile(
            profile_id="next", permitted_access_classes=("instance", "public")
        ),
    )
    get_count = 0
    if workload == "warm":
        for stage in ("warm_orient_1", "warm_orient_2"):
            start = time.perf_counter()
            orient = service_playbill_orient(instance, evaluation_time=now, consumers_running=True)
            measure(stage, start)
        start = time.perf_counter()
        result = service_playbill_next(instance, request=request, consumers_running=True)
        measure("warm_next", start)
        coordinate = instance.accepted_coordinate()
        with instance.bind_accepted_projection(coordinate) as projection:
            refs = [
                str(row[0])
                for row in projection.typed.connection.execute(
                    "SELECT identity FROM subjects WHERE lifecycle='live' "
                    "ORDER BY identity LIMIT 200"
                )
            ]
        access = BodyAccessContext(principal_id="benchmark", can_read_body=True)
        start = time.perf_counter()
        for ref in refs:
            service_playbill_get(
                instance, request=GetRequest(ref=ref, evaluation_time=now), access=access
            )
        get_count = len(refs)
        measure("get_200", start)
        for index in range(1, extra_pairs + 1):
            start = time.perf_counter()
            orient = service_playbill_orient(instance, evaluation_time=now, consumers_running=True)
            measure(f"orient_{index}", start)
            start = time.perf_counter()
            result = service_playbill_next(instance, request=request, consumers_running=True)
            measure(f"next_{index}", start)
    else:
        for stage in ("cold_orient", "warm_orient"):
            start = time.perf_counter()
            orient = service_playbill_orient(instance, evaluation_time=now)
            measure(stage, start)
        start = time.perf_counter()
        result = service_playbill_next(instance, request=request)
        measure("next", start)
        for index in range(1, extra_pairs + 1):
            start = time.perf_counter()
            orient = service_playbill_orient(instance, evaluation_time=now)
            measure(f"orient_{index}", start)
            start = time.perf_counter()
            result = service_playbill_next(instance, request=request)
            measure(f"next_{index}", start)
    expected_path = "sqlite" if workload == "warm" else "oracle"
    if not orient_paths or any(path != expected_path for path in orient_paths):
        raise RuntimeError(
            f"Workload {workload!r} expected orient serving path {expected_path!r}, "
            f"observed {orient_paths!r}"
        )
    if not next_paths or any(path != expected_path for path in next_paths):
        raise RuntimeError(
            f"Workload {workload!r} expected next serving path {expected_path!r}, "
            f"observed {next_paths!r}"
        )
    after_stats, peak = _footprint()
    payload: dict[str, Any] = {
        "workload": workload,
        "served_paths": {"orient": orient_paths[0], "next": next_paths[0]},
        "head": instance.accepted_coordinate().git_oid,
        "generation": orient.generation,
        "items": len(result.items),
        "python": sys.version.split()[0],
        "evaluation_time": timestamp,
        "stages": stages,
        "after_stats": {"footprint": after_stats, "peak": peak},
    }
    if workload == "warm":
        payload["get_count"] = get_count
    print(json.dumps(payload))


def _trial(
    seed: Path,
    source: Path,
    instance_id: str,
    timestamp: str,
    *,
    malloc: bool,
    extra_pairs: int = 0,
    workload: Workload = "cold",
) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(dir=seed.parent) as directory:
        trial = Path(directory)
        root = trial / "state"
        _clone(seed, root)
        (trial / "home").mkdir()
        (trial / "tmp").mkdir()
        env = {
            "HOME": str(trial / "home"),
            "TMPDIR": str(trial / "tmp"),
            "PATH": os.environ["PATH"],
            "LC_ALL": "en_US.UTF-8",
            "CRUXIBLE_STATE_ROOT": str(root),
            "PYTHONHASHSEED": "0",
            "PYTHONNOUSERSITE": "1",
            "PYTHONPATH": os.pathsep.join(
                (str(source / "src"), str(source / "packages/cruxible-client/src"))
            ),
        }
        if malloc:
            env["PYTHONMALLOC"] = "malloc"
        output = subprocess.check_output(
            [
                sys.executable,
                "-P",
                "-c",
                'import runpy,sys; runpy.run_path(sys.argv[1])["_measure"]('
                "sys.argv[2],sys.argv[3],int(sys.argv[4]),sys.argv[5])",
                str(Path(__file__).resolve()),
                instance_id,
                timestamp,
                str(extra_pairs),
                workload,
            ],
            cwd=root,
            env=env,
        )
        data = json.loads(output)
        if not isinstance(data, dict):
            raise ValueError("Expected a trial result")
        return data


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--baseline", type=Path, required=True)
    parser.add_argument("--state-root", type=Path, required=True)
    parser.add_argument("--instance-id", required=True)
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument(
        "--extra-pairs", type=int, default=0, help="Further orient/next pairs per trial"
    )
    parser.add_argument(
        "--workload",
        choices=("cold", "warm"),
        default="cold",
        help="Run cold oracle fallback (default) or warm SQLite-served workload",
    )
    parser.add_argument(
        "--skip-malloc",
        action="store_true",
        help="Compare baseline and branch under default pymalloc only",
    )
    args = parser.parse_args()
    if sys.platform != "darwin" or args.runs < 1:
        parser.error("Requires macOS and at least one run")
    if args.extra_pairs < 0:
        parser.error("--extra-pairs cannot be negative")
    current = Path(__file__).resolve().parents[1]
    arms = [
        ("baseline", args.baseline.resolve(), False),
        ("branch", current, False),
    ]
    if not args.skip_malloc:
        arms.append(("malloc", current, True))
    with tempfile.TemporaryDirectory(prefix="cruxible-memory.", dir="/tmp") as directory:
        seed = Path(directory).resolve() / "seed"
        _seed(args.state_root.absolute(), seed, args.instance_id)
        timestamp = datetime.now(UTC).isoformat()
        expected = None
        for index in range(args.runs):
            # Rotate the order across runs to distribute cache and thermal effects.
            offset = index % len(arms)
            for label, source, malloc in arms[offset:] + arms[:offset]:
                kwargs: dict[str, Any] = {"malloc": malloc, "extra_pairs": args.extra_pairs}
                if args.workload != "cold":
                    kwargs["workload"] = args.workload
                data = _trial(
                    seed,
                    source,
                    args.instance_id,
                    timestamp,
                    **kwargs,
                )
                observed = (data["head"], data["generation"], data["items"])
                if expected is not None and observed != expected:
                    raise RuntimeError("Trials saw different accepted heads or next item counts")
                expected = observed
                print(json.dumps({"run": index + 1, "arm": label, **data}), flush=True)


if __name__ == "__main__":
    main()
