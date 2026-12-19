"""Print the validated kits checkout for GitHub Actions. Standard library only."""

from __future__ import annotations

import argparse
import sys

from check_version_lockstep import kits_release_pin


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["pin"])
    parser.parse_args()
    try:
        pin = kits_release_pin()
    except ValueError as exc:
        print(f"refusing: {exc}", file=sys.stderr)
        return 1
    print(f"repository={pin['repository']}")
    print(f"commit={pin['commit']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
