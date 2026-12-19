"""Pull a kit, commit it on a fresh candidate daemon and verify its offline receipt.

Pass a bare name for the highest published semver on GHCR, or a local kit
directory to exercise the same path before publication. The CLI uses the
interpreter's environment, never an installed system daemon or a user's keys.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any


def check_install(kit: str, root: Path) -> None:
    workspace = root / "workspace"
    workspace.mkdir()
    binary = Path(sys.executable).with_name("cruxible")
    env = {
        "PATH": os.pathsep.join([str(binary.parent), os.environ["PATH"]]),
        "HOME": str(root),
        "CRUXIBLE_STATE_ROOT": str(root / "state"),
    }

    def cli(*args: str) -> dict[str, Any]:
        result = subprocess.run(
            [binary, *args, "--json"], cwd=workspace, env=env, stdout=subprocess.PIPE, text=True
        )
        if result.returncode:
            try:
                reason = json.loads(result.stdout).get("detail") or result.stdout
            except ValueError:
                reason = result.stdout
            raise SystemExit(f"cruxible {' '.join(args)} failed: {reason}")
        return json.loads(result.stdout)

    candidate = Path(kit)
    is_local_kit = candidate.is_dir() and (
        (candidate / "cruxible-kit.json").is_file() or (candidate / "oci-layout").is_file()
    )
    source = str(candidate.resolve()) if is_local_kit else kit
    pulled = cli("kit", "pull", source, "--out", "release")
    print(f"Checking {pulled['source']}", flush=True)
    try:
        cli("init", "--principal-id", "owner")
        added = cli("kit", "add", "./release", "--commit")
        if added["status"] != "accepted":
            raise SystemExit(f"kit add did not land: {added}")
        status = cli("kit", "status", "--offline")
        installed = next((k for k in status["kits"] if k["kit_id"] == added["kit_id"]), None)
        if (
            installed is None
            or status.get("resumes")
            or installed["kit_id"] != added["kit_id"]
            or installed["version"] != added["version"]
            or installed["content_digest"] != pulled["content_digest"]
            or installed["drifted"]
            or installed["kept"]
            or any(not item["met"] for item in installed["requires"])
            or any(p["state"] not in ("installed", "satisfied") for p in installed["providers"])
        ):
            raise SystemExit(f"offline status disagrees with the pulled kit: {status}")
        print(
            f"{installed['kit_id']} {installed['version']} accepted {installed['content_digest']}"
        )
    finally:
        subprocess.run([binary, "server", "stop"], cwd=workspace, env=env, check=False)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("kit", help="published kit name or kit directory")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="kit-") as tmp:
        check_install(args.kit, Path(tmp).resolve())
