"""Local workspace controls select the daemon's single floor writer."""

import json
import subprocess

import pytest
from click.testing import CliRunner

from cruxible_client import contracts
from cruxible_core.cli.main import cli


@pytest.mark.parametrize("command", ["attach", "attach-off", "on", "off"])
def test_local_workspace_delivery_controls(tmp_path, monkeypatch, command):
    workspace = tmp_path / "workspace"
    subprocess.run(["git", "init", "-q", "-b", "main", str(workspace)], check=True)
    monkeypatch.chdir(workspace)
    calls = []

    class Client:
        def host_workspace_registration(self, instance_id, workspace_root=None):
            return contracts.HostWorkspaceRegistration(
                instance_id=instance_id,
                status="registered",
                workspace_path=str(workspace.resolve()),
            )

        def host_workspace_attach(self, instance_id, *, workspace_root, dry_run=None, at=None):
            # The folder the host already has: nothing registers, the mirror rebinds.
            return contracts.HostWorkspaceAttachResult(
                instance_id=instance_id,
                status="already_attached",
                workspace_root=workspace_root,
                initialized=True,
            )

        def set_floor_delivery(self, instance_id, *, enabled):
            calls.append((instance_id, enabled))
            return self.host_workspace_registration(instance_id).model_copy(
                update={"floor_delivery": enabled}
            )

    monkeypatch.setattr("cruxible_core.cli.commands._common._get_client", lambda: Client())
    arguments = (
        ["workspace", "attach", *(["--no-floor-delivery"] if command == "attach-off" else [])]
        if command.startswith("attach")
        else ["floor", "delivery", command]
    )
    result = CliRunner().invoke(
        cli,
        [
            "--server-socket",
            str(tmp_path / "socket"),
            *arguments,
            "--instance-id",
            "inst_floor",
            "--json",
        ],
    )
    assert result.exit_code == 0, result.output
    assert calls == [("inst_floor", command not in {"off", "attach-off"})]
    payload = json.loads(result.stdout)
    assert payload["instance_id"] == "inst_floor"
    if command.startswith("attach"):
        assert (workspace / ".cruxible" / "coverage.json").exists()
        # Attach writes the schema stub the first time; delivery keeps it current.
        assert (workspace / ".cruxible" / "schema.py").exists()
    else:
        assert payload["floor_delivery"] == (command == "on")


def test_floor_delivery_control_refuses_remote_transport(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(
        cli,
        [
            "--server-url",
            "http://test",
            "floor",
            "delivery",
            "on",
            "--instance-id",
            "inst_floor",
        ],
    )
    assert result.exit_code != 0
    assert "local --server-socket" in result.output


def test_attach_to_an_uninitialized_host_completes_and_keeps_the_opt_out(tmp_path, monkeypatch):
    """gapc-37: attach failed `not initialized` after registering the folder.

    The help says "initialized or not". The world stub is the one step that
    needs an accepted world; it waits for `cruxible init`, and everything else
    (registration, config, the floor-delivery choice) completes.
    """

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.chdir(workspace)
    calls = []

    class Client:
        def host_workspace_registration(self, instance_id, workspace_root=None):
            return contracts.HostWorkspaceRegistration(
                instance_id=instance_id, status="not_registered"
            )

        def host_workspace_attach(self, instance_id, *, workspace_root, dry_run=None, at=None):
            return contracts.HostWorkspaceAttachResult(
                instance_id=instance_id,
                status="attached",
                workspace_root=workspace_root,
                initialized=False,
            )

        def set_floor_delivery(self, instance_id, *, enabled):
            calls.append((instance_id, enabled))
            return contracts.HostWorkspaceRegistration(
                instance_id=instance_id,
                status="registered",
                workspace_path=str(workspace.resolve()),
                floor_delivery=enabled,
            )

    monkeypatch.setattr("cruxible_core.cli.commands._common._get_client", lambda: Client())
    result = CliRunner().invoke(
        cli,
        [
            "--server-socket",
            str(tmp_path / "socket"),
            "workspace",
            "attach",
            "--instance-id",
            "inst_new",
            "--no-floor-delivery",
        ],
    )

    assert result.exit_code == 0, result.output
    assert calls == [("inst_new", False)]
    assert (workspace / ".cruxible" / "coverage.json").exists()
    assert not (workspace / ".cruxible" / "world.pyi").exists()
    assert "Host inst_new is not initialized yet; next: cruxible init" in result.output
