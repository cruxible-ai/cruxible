"""The upgrade check (law ``upgrades-keep-your-data``) notices what it exists to notice.

The check itself runs in CI's ``upgrade-from-releases`` job, against real releases.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

from cruxible_core import __version__

ROOT = Path(__file__).resolve().parents[2]


def _script() -> ModuleType:
    path = ROOT / "scripts/check_upgrade_from_releases.py"
    spec = importlib.util.spec_from_file_location("check_upgrade_from_releases", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_a_lost_changed_or_added_value_is_a_difference() -> None:
    differences = _script().differences
    before = {
        "coordinate": {"git_oid": "a"},
        "now": {"up.port/x": {"delay_days": "7"}, "up.port/y": {"delay_days": "1"}},
        "at_first": {},
        "claims": {},
    }
    assert differences(before, before) == []
    changed = {**before, "now": {"up.port/x": {"delay_days": "8"}, "up.port/z": {}}}
    found = differences(before, changed)
    assert [line.split(":")[0] for line in found] == [
        "now up.port/x",
        "now up.port/y",
        "now up.port/z",
    ]
    assert differences(before, {**before, "coordinate": {"git_oid": "b"}})


def test_ci_runs_every_supported_release_and_the_promise_has_no_gap() -> None:
    script = _script()
    workflow = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    assert "scripts/check_upgrade_from_releases.py --report" in workflow
    assert "check_upgrade_from_releases.py --from" not in workflow
    assert {"0.7.3", "0.7.4", "0.8.1", "0.8.2"} <= set(script.SUPPORTED)
    # Each published release joins the promise: the next version's tree names this one.
    major, minor, patch = (int(part) for part in __version__.split("."))
    if patch:
        assert f"{major}.{minor}.{patch - 1}" in script.SUPPORTED
