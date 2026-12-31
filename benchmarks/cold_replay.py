"""Compare cold replay on the same disposable, signed histories in fresh interpreters.

From the checkout, extract the old code into an empty directory, then run either
the archive benchmark (two prefixes) or recovery with selected file evidence.

    git archive eafe308fb src packages/cruxible-client/src | tar -x -C BASELINE
    uv run python benchmarks/cold_replay.py --baseline BASELINE
    uv run python benchmarks/cold_replay.py --baseline BASELINE --recovery

The default 250 bulk writes create 1,000 keyed Subjects, about 3,000 live Claims
and repeated revisions. Use --generations 5 to smoke test. Peak RSS includes
imports and the input archive, excludes child Git processes, and is reported in
MiB. Timings exclude fixture construction. Only the recovery trial publishes a
serving projection on the optimized build. No checkpoint is supplied.
"""

from __future__ import annotations

import argparse
import filecmp
import json
import os
import resource
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
INSTANCE = "inst_scale_replay"


def _seed(generations: int, recovery: bool) -> dict[str, int]:
    from tests.test_scale._worlds import Shape, build_bulk_world

    from cruxible_client.contracts.canonical import canonical_bytes
    from cruxible_core.runtime.instance import PlaybillInstance
    from cruxible_core.runtime.playbill_manager import get_playbill_manager

    with patch.object(PlaybillInstance, "_start_advertiser_locked", lambda self: None):
        world = build_bulk_world(
            Path.cwd(), Shape("replay", generations, creates=4, revises=3), file_evidence=recovery
        )
        instance = world.instance
        trust = Path("state/trust") / f"{INSTANCE}.json"
        trust.parent.mkdir(exist_ok=True)
        trust.write_bytes(canonical_bytes(instance.trust_root.model_dump(mode="json")) + b"\n")
        history = instance.accepted_history()
        head = history[-1].sequence
        counts = {}
        # Count the live rows at the actual commits, outside the timed processes.
        for seq in [head] if recovery else [head - generations + generations // 2, head]:
            tree = instance.tree_at(history[seq].oid)
            counts[str(seq)] = sum(
                json.loads(content)["lifecycle"]["state"] == "live"
                for path, content in tree.items()
                if path.startswith("claims/") and path.endswith(".json")
            )
        get_playbill_manager().clear()
        return counts


def _trial(operation: str, label: str, seq: int) -> dict[str, Any]:
    from cruxible_client.contracts.types import Descriptor, TrustRoot
    from cruxible_core.cloud import snapshot
    from cruxible_core.ledger import recovery
    from cruxible_core.ledger.bootstrap import verify_genesis
    from cruxible_core.ledger.git import GitLedger
    from cruxible_core.runtime.instance import PlaybillInstance
    from cruxible_core.storage.cas import ContentAddressedBodyStore

    state = Path.cwd() / "state"
    metrics: dict[str, Any] = {"successors": 0, "projections": 0, "successor_s": 0.0}
    verify = recovery._verify_successor
    project = recovery._projection_for_head

    def counted(*args: Any, **kwargs: Any) -> Any:
        start = time.perf_counter()
        result = verify(*args, **kwargs)
        metrics["successors"] += 1
        metrics["successor_s"] += time.perf_counter() - start
        return result

    def projected(*args: Any, **kwargs: Any) -> Any:
        metrics["projections"] += 1
        return project(*args, **kwargs)

    # Avoid a mock recording arguments and retaining the entire history of trees.
    with (
        patch.object(recovery, "_verify_successor", counted),
        patch.object(recovery, "_projection_for_head", projected),
    ):
        if operation == "recover":
            source = state / "instances" / INSTANCE
            desc = Descriptor.model_validate_json((source / "instance.json").read_bytes())
            trust = TrustRoot.model_validate_json(
                (state / "trust" / f"{INSTANCE}.json").read_bytes()
            )
            ledger = GitLedger(
                source / "ledger.git",
                signing_key_path=source / "absent",
                allowed_signers_path=source / "absent",
            )
            genesis = verify_genesis(ledger, desc.genesis.git_oid, trust_root=trust)
            bodies = ContentAddressedBodyStore(source / "cas")
            publication = Path.cwd() / label
            publication.mkdir()
            start = time.perf_counter()
            result = recovery.recover_instance(
                ledger,
                genesis=genesis,
                instance_id=INSTANCE,
                object_format=desc.git_object_format,
                compiler=desc.compiler,
                publication_directory=publication,
                bodies=bodies,
                query_facts_builder=PlaybillInstance._accepted_query_facts,
            )
            elapsed = time.perf_counter() - start
            metrics["root"] = result.head.generation_root.tagged
        else:
            if operation == "pack":
                start = time.perf_counter()
                packed = snapshot.pack_local_world_snapshot(state, INSTANCE, at=seq)
                elapsed = time.perf_counter() - start
                verified = packed.verified
                Path(f"{label}.tgz").write_bytes(packed.archive_bytes)
            else:
                data = Path("before.tgz").read_bytes()
                start = time.perf_counter()
                verified = snapshot.verify_world_snapshot_archive(data)
                elapsed = time.perf_counter() - start
            metrics["root"] = verified.manifest.target_generation.generation_root
            metrics["archive"] = verified.archive_sha256
            metrics["manifest"] = verified.manifest_sha256
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    metrics["peak_mib"] = peak / (1024**2 if sys.platform == "darwin" else 1024)
    metrics["elapsed_s"] = elapsed
    return metrics


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", type=Path, required=True)
    parser.add_argument("--generations", type=int, default=250)
    parser.add_argument("--recovery", action="store_true")
    args = parser.parse_args()
    baseline = args.baseline.resolve()
    if (
        args.generations < 2
        or not (baseline / "src/cruxible_core/__init__.py").is_file()
        or not (baseline / "packages/cruxible-client/src/cruxible_client/__init__.py").is_file()
    ):
        parser.error("Supply both extracted source packages and at least two bulk writes")
    with tempfile.TemporaryDirectory() as directory:
        work = Path(directory).resolve()
        env = {k: v for k, v in os.environ.items() if not k.startswith("CRUXIBLE_")}
        env.update(HOME=str(work), CRUXIBLE_STATE_ROOT=str(work / "state"))

        def run(op: str, label: str, seq: int) -> dict[str, Any]:
            code = baseline if label == "before" else ROOT
            env["PYTHONPATH"] = os.pathsep.join(
                map(str, (code / "src", code / "packages/cruxible-client/src", ROOT))
            )
            child = subprocess.run(
                [sys.executable, __file__, "_worker", op, label, str(seq)],
                cwd=work,
                env=env,
                capture_output=True,
                text=True,
            )
            if child.returncode:
                raise RuntimeError(child.stderr[-4000:] + child.stdout[-1000:])
            result = json.loads(child.stdout.splitlines()[-1])
            if not isinstance(result, dict):
                raise RuntimeError(f"Unexpected {op} result")
            return result

        counts = run("seed", "recover" if args.recovery else "snapshot", args.generations)
        for sequence, live in counts.items():
            expected = None
            for label in ("before", "after"):
                for op in ("recover",) if args.recovery else ("pack", "verify"):
                    row = run(op, label, int(sequence))
                    print(
                        json.dumps(
                            dict(code=label, op=op, sequence=int(sequence), live=live, **row)
                        ),
                        flush=True,
                    )
                    identity = (row["root"], row.get("manifest"), row.get("archive"))
                    if expected is not None and identity != expected:
                        raise RuntimeError("The verified digests diverged")
                    expected = identity
            if not args.recovery and not filecmp.cmp(
                work / "before.tgz", work / "after.tgz", shallow=False
            ):
                raise RuntimeError("The archive bytes diverged")


if __name__ == "__main__":
    if sys.argv[1:2] == ["_worker"]:
        _, _, op, label, number = sys.argv
        row = (
            _seed(int(number), label == "recover")
            if op == "seed"
            else _trial(op, label, int(number))
        )
        print(json.dumps(row))
    else:
        main()
