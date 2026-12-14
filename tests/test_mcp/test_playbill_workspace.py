"""MCP workspace path confinement and activation boundary tests."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from cruxible_client import contracts
from cruxible_core.errors import DataValidationError
from cruxible_core.mcp import handlers
from cruxible_core.mcp.workspace import resolve_workspace_path
from tests.support.mcp_daemon import bind_mcp_daemon


def _coordinate(seed: str = "1") -> contracts.AcceptedCoordinate:
    return contracts.AcceptedCoordinate(
        git_oid=seed * 40,
        semantic_root="sha256:" + "2" * 64,
        generation_root="sha256:" + "3" * 64,
        compiler_digest="sha256:" + "4" * 64,
    )


class _StubClient:
    def activate_proposal(self, instance_id: str, proposal_id: str) -> contracts.ActivationReceipt:
        return contracts.ActivationReceipt(
            proposal_id=proposal_id,
            activated_by="owner",
            status="accepted",
            accepted_coordinate=_coordinate(),
            workspace_advertisement={"status": "not_attached", "workspace_path": None},
        )


def _workspace(tmp_path: Path) -> Path:
    root = tmp_path / "workspace"
    subprocess.run(
        ["git", "init", "-b", "main", str(root)],
        check=True,
        capture_output=True,
    )
    (root / ".cruxible").mkdir(parents=True)
    (root / ".cruxible/coverage.json").write_text(
        json.dumps(
            {
                "tag": "playbill-coverage-workspace-config-v2",
                "floor_output": {
                    "tag": "playbill-floor-output-v1",
                    "format": "playbill-floor-export-v7",
                },
            }
        ),
        encoding="utf-8",
    )
    return root


def test_activate_is_a_daemon_act_that_writes_nothing_locally(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The daemon's trigger delivers the floor; MCP activate returns the receipt alone."""

    workspace = _workspace(tmp_path)
    monkeypatch.setenv("CRUXIBLE_MCP_WORKSPACE_ROOT", str(workspace))
    bind_mcp_daemon(monkeypatch, _StubClient())
    before = sorted(path.relative_to(workspace) for path in workspace.rglob("*"))

    result = handlers.handle_playbill_activate("inst_test", "proposal-1")

    assert isinstance(result, contracts.ActivationReceipt)
    assert result.status == "accepted"
    assert sorted(path.relative_to(workspace) for path in workspace.rglob("*")) == before


@pytest.mark.parametrize(
    "value",
    ["../outside", "/" + "tmp/outside", "source/../outside", "./source"],
)
def test_workspace_path_refuses_lexical_escape_forms(
    tmp_path: Path,
    value: str,
) -> None:
    workspace = _workspace(tmp_path)

    with pytest.raises(DataValidationError, match="normalized, relative"):
        resolve_workspace_path(value, root=workspace)


def test_workspace_path_refuses_symlink_escape(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "source.md").write_text("outside", encoding="utf-8")
    (workspace / "escape").symlink_to(outside, target_is_directory=True)

    with pytest.raises(DataValidationError, match="escapes the configured root"):
        resolve_workspace_path("escape/source.md", root=workspace, kind="file")
