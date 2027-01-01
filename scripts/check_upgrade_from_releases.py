"""Prove that upgrading keeps recorded data (law ``upgrades-keep-your-data``).

For each supported published release: install it from the package index, create
an instance with it through its own CLI and SDK, stop it, then open the same
state root with the candidate and check that

- everything recorded reads back the same, now and at its original coordinate,
- the instance takes new writes, and a proposal left open can still be accepted,
- nothing irreversible was forced: the compiler is the one the old release used.

    python scripts/check_upgrade_from_releases.py [--from 0.7.4 ...]
        [--candidate PYTHON] [--report FILE]

``--candidate`` is a Python that has the build under test (default: this one).
Only a temporary directory is written; each release runs on its own HOME and
state root. Exit status is 1 when any release fails.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

#: Every published release an upgrade must keep working from. Add each new
#: release when it is published; removing one narrows the promise.
SUPPORTED = ("0.7.3", "0.7.4", "0.8.1", "0.8.2", "0.8.3", "0.8.4", "0.8.5")

#: 0.7 and 0.8.0-0.8.2 accepted a mirror port above 65535. Such an instance must open.
LEGACY_MIRROR = "https://mirror.invalid:70000/ledger.git"
LEGACY_MIRROR_RELEASES = {"0.7.3", "0.7.4", "0.8.1", "0.8.2"}

MODELS = """
from typing import Annotated, ClassVar
from cruxible_client import Cruxible, Field, Ref, Subject

class Port(Subject):
    kind: ClassVar[str] = "up.port"
    slug: Annotated[str, Field(key=True, max_len=64)]
    delay_days: Annotated[int | None, Field(role="normative")] = None

class Shipment(Subject):
    kind: ClassVar[str] = "up.shipment"
    slug: Annotated[str, Field(key=True, max_len=64)]
    plan: Annotated[str | None, Field(role="normative", max_len=200)] = None
    note: Annotated[str | None, Field(role="normative", max_len=200)] = None
    via: Annotated[list[Ref[Port]], Field(role="normative")] = []
"""

SEED = (
    MODELS
    + """
import json
with Cruxible.connect() as cx:
    with cx.tx(because="Declare the vocabulary.") as tx:
        tx.schema(Port)
        tx.schema(Shipment)
    with cx.tx(because="First records.") as tx:
        port = tx.put(Port(slug="rotterdam", delay_days=1))
        for n in range(12):
            tx.put(Shipment(slug=f"shp-{n}", plan="ocean_only", via=[port]))
    with cx.tx(because="Cite a file.") as tx:
        tx.update(Shipment, "shp-0", note="Cutoff is June 12.", cite="SHIPPING.md:3-3")
    first = cx.whoami().coordinate.git_oid
    with cx.tx(because="The port slipped.") as tx:
        tx.update(Port, "rotterdam", delay_days=7)
    with cx.tx(because="Plan relies on the delay.") as tx:
        tx.update(Shipment, "shp-1", plan="air_backup",
                  based_on=[(Ref("up.port", "rotterdam"), "delay_days")])
    with cx.tx(because="No longer needed.") as tx:
        tx.update(Shipment, "shp-2", plan=None)
    with cx.tx(because="Left open across the upgrade.", accept="never") as tx:
        tx.update(Shipment, "shp-3", plan="rail")
    print(json.dumps({"first": first, "open": tx.receipt.proposal_id}))
"""
)

READ = (
    MODELS
    + """
import json, sys
seeded = json.loads(sys.argv[1])
def rows(cx, at=None):
    out = {}
    for model, fields in ((Port, ("delay_days",)), (Shipment, ("plan", "note", "via"))):
        for item in (cx.list(model, at=at) if at else cx.list(model)):
            out[f"{model.kind}/{item.slug}"] = {f: str(getattr(item, f)) for f in fields}
    return dict(sorted(out.items()))
with Cruxible.connect() as cx:
    c = cx.whoami().coordinate
    claims = {}
    for ref in ("up.port/rotterdam", "up.shipment/shp-0", "up.shipment/shp-1"):
        for claim in cx.get(ref).value.claims:
            claims[f"{ref}#{claim.predicate}"] = str(claim.value)
    print(json.dumps({
        "coordinate": c.model_dump(mode="json"),
        "now": rows(cx), "at_first": rows(cx, seeded["first"]), "claims": claims,
    }))
"""
)

WRITE = (
    MODELS
    + """
import json, sys
seeded = json.loads(sys.argv[1])
with Cruxible.connect() as cx:
    with cx.tx(because="A write after the upgrade.") as tx:
        tx.update(Shipment, "shp-4", plan="truck")
    opened = cx.proposal(seeded["open"]).activate()
    plans = {s.slug: s.plan for s in cx.list(Shipment)}
    print(json.dumps({
        "wrote": tx.receipt.status, "opened": opened.status,
        "plans": {k: plans[k] for k in ("shp-3", "shp-4")},
        "compiler": cx.whoami().coordinate.compiler_digest,
    }))
"""
)


class UpgradeFailed(Exception):
    """One promise the upgrade did not keep."""


class World:
    """One HOME, state root and workspace, driven by whichever release is named."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.workspace = root / "w"
        for name in ("h", "w"):
            (root / name).mkdir()
        subprocess.run(["git", "init", "-q", str(self.workspace)], check=True)
        (self.workspace / "SHIPPING.md").write_text("# Shipping\n\nCutoff is June 12.\n")

    def run(self, python: Path, *args: str, script: str | None = None, check: bool = True) -> str:
        binary = python.parent / "cruxible"
        command = [str(python), "-c", script, *args] if script else [str(binary), *args]
        env = {
            key: value for key, value in os.environ.items() if not key.startswith("CRUXIBLE_")
        } | {
            "HOME": str(self.root / "h"),
            "CRUXIBLE_STATE_ROOT": str(self.root / "s"),
            "PATH": f"{python.parent}:{os.environ['PATH']}",
        }
        env.pop("PYTHONPATH", None)
        done = subprocess.run(
            command, cwd=self.workspace, env=env, capture_output=True, text=True, timeout=300
        )
        if check and done.returncode:
            tail = (done.stderr or done.stdout).strip().splitlines()[-4:]
            raise UpgradeFailed(f"{args[0] if args else 'script'} failed: {' | '.join(tail)}")
        return done.stdout

    def json(self, python: Path, script: str, *args: str) -> dict[str, Any]:
        value: dict[str, Any] = json.loads(
            self.run(python, *args, script=script).strip().splitlines()[-1]
        )
        return value


def install(version: str, root: Path) -> Path:
    """The Python of a fresh environment holding the published ``version``."""

    environment = root / f"v{version}"
    subprocess.run(["uv", "venv", "-q", "--python", "3.12", str(environment)], check=True)
    python = environment / "bin/python"
    subprocess.run(
        ["uv", "pip", "install", "-q", "--python", str(python), f"cruxible=={version}"], check=True
    )
    return python


def differences(before: dict[str, Any], after: dict[str, Any]) -> list[str]:
    """Every recorded value the new release reads differently."""

    found = []
    for section in ("coordinate", "now", "at_first", "claims"):
        old, new = before[section], after[section]
        for key in sorted(old.keys() | new.keys()):
            if old.get(key) != new.get(key):
                found.append(f"{section} {key}: {old.get(key)!r} became {new.get(key)!r}")
    return found


def seed(version: str, old: Path, world: World) -> tuple[str, dict[str, Any]]:
    """Create the data with ``old`` and read it back with ``old``, then stop its daemon."""

    world.run(old, "init")
    seeded = json.dumps(world.json(old, SEED))
    before = world.json(old, READ, seeded)
    if not (
        before["now"]["up.shipment/shp-3"]["plan"] == "ocean_only" and len(before["now"]) == 13
    ):
        raise RuntimeError(f"{version} did not create the expected data: {before['now']}")
    if version in LEGACY_MIRROR_RELEASES:
        # Publication cannot succeed; the binding itself is what must survive.
        preview = json.loads(
            world.run(old, "ledger", "set-mirror", LEGACY_MIRROR, "--dry-run", "--json")
        )
        at = preview["coordinate"]["git_oid"]
        world.run(old, "ledger", "set-mirror", LEGACY_MIRROR, "--commit", "--at", at, check=False)
        if LEGACY_MIRROR not in "".join(
            path.read_text() for path in (world.root / "s/instances").glob("*/instance.json")
        ):
            raise RuntimeError(f"{version} did not record the legacy mirror")
    world.run(old, "server", "stop")
    return seeded, before


def check(version: str, old: Path, candidate: Path, root: Path) -> None:
    """Create data with ``old``, upgrade it to ``candidate``, and hold the promises."""

    world = World(root)
    try:
        seeded, before = seed(version, old, world)
    except UpgradeFailed as failure:
        # The old release never got as far as an upgrade: this check is broken, not the promise.
        raise RuntimeError(f"could not create data with {version}: {failure}") from None
    try:
        try:
            world.run(candidate, "orient")  # starts the candidate's daemon on this state root
        except UpgradeFailed:
            output = root / "s/run/daemon.out"
            reason = output.read_text().strip().splitlines()[-1:] if output.is_file() else []
            raise UpgradeFailed(f"the instance does not open: {' '.join(reason)}") from None
        after = world.json(candidate, READ, seeded)
        if changed := differences(before, after):
            raise UpgradeFailed("recorded data changed: " + "; ".join(changed[:5]))
        wrote = world.json(candidate, WRITE, seeded)
        expected = {
            "wrote": "accepted",
            "opened": "accepted",
            "plans": {"shp-3": "rail", "shp-4": "truck"},
            "compiler": before["coordinate"]["compiler_digest"],
        }
        if wrote != expected:
            raise UpgradeFailed(f"after the upgrade: {wrote}, expected {expected}")
    finally:
        world.run(candidate, "server", "stop", check=False)


def main() -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--from", dest="releases", action="append", choices=SUPPORTED)
    parser.add_argument("--candidate", type=Path, default=Path(sys.executable))
    parser.add_argument("--report", type=Path, help="write the results as JSON")
    args = parser.parse_args()
    candidate = args.candidate.absolute()
    # A short path: the daemon's Unix socket lives under it.
    scratch = Path(tempfile.mkdtemp(prefix="cxup-", dir="/tmp")).resolve()
    results = []
    try:
        for version in args.releases or SUPPORTED:
            started = time.monotonic()
            root = scratch / version
            root.mkdir()
            try:
                check(version, install(version, scratch), candidate, root)
                problem = None
            except UpgradeFailed as failure:
                problem = str(failure)
            results.append({"from": version, "passed": problem is None, "problem": problem})
            seconds = time.monotonic() - started
            print(
                f"{'pass' if problem is None else 'FAIL'}  {version}  {seconds:.0f} s", flush=True
            )
            if problem:
                print(f"      {problem}", flush=True)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    if args.report:
        args.report.write_text(json.dumps({"results": results}, indent=2) + "\n")
    return 0 if all(result["passed"] for result in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
