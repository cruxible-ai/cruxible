"""PB-E CLI canonical Document read parity."""

from __future__ import annotations

import json
import stat
import subprocess

from click.testing import CliRunner

from cruxible_client import contracts
from cruxible_core.cli.main import cli
from cruxible_core.coverage.middleware import CoverageWorkspaceConfigV2

COORDINATE = contracts.AcceptedCoordinate(
    git_oid="1" * 64,
    semantic_root="sha256:" + "2" * 64,
    generation_root="sha256:" + "3" * 64,
    compiler_digest="sha256:" + "4" * 64,
)


def test_cli_allocates_and_remembers_a_playbill_host(monkeypatch, tmp_path) -> None:
    monkeypatch.chdir(tmp_path)

    class StubClient:
        def create_host(
            self,
            *,
            instance_id: str | None = None,
            workspace_root: str | None = None,
            dry_run: bool | None = None,
            at: str | None = None,
        ) -> contracts.HostResult:
            assert instance_id == "inst_cli_host"
            return contracts.HostResult(instance_id=instance_id, status="created")

    context_path = tmp_path / "context.json"
    monkeypatch.setenv("CRUXIBLE_CLI_CONTEXT_PATH", str(context_path))
    monkeypatch.setattr(
        "cruxible_core.cli.commands._common._get_client",
        lambda: StubClient(),
    )
    result = CliRunner().invoke(
        cli,
        [
            "--server-url",
            "https://playbill.invalid",
            "host",
            "create",
            "--instance-id",
            "inst_cli_host",
            "--json",
        ],
    )

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["instance_id"] == "inst_cli_host"
    assert json.loads(context_path.read_text())["instance_id"] == "inst_cli_host"


def test_cli_init_remembers_the_initialized_instance(monkeypatch, tmp_path) -> None:
    monkeypatch.chdir(tmp_path)

    class StubClient:
        def show_host(self, instance_id: str) -> contracts.HostInspection:
            # An uninitialized host, as an unscoped operator sees it.
            return contracts.HostInspection(
                instance_id=instance_id,
                managed_root=None,
                workspace_root=None,
                compatibility="uninitialized",
                writable=False,
            )

        def init(
            self,
            instance_id: str,
            *,
            principals: list[dict[str, object]],
            operating_profile: str,
            require_independent_approval: bool,
            seed: bool = True,
            git_object_format: str | None = None,
            mirror_url: str | None = None,
        ) -> contracts.InitResult:
            assert instance_id == "inst_cli_init"
            assert principals[0]["principal_id"] == "operator"
            assert operating_profile == "local"
            assert require_independent_approval is False
            assert seed is True
            return contracts.InitResult(
                instance_id=instance_id,
                coordinate=COORDINATE,
                trust_root={},
                recovery_posture="normal",
                approval_policy_mode="self_approval_allowed",
                workspace_advertisement={"status": "not_attached", "workspace_path": None},
            )

    context_path = tmp_path / "context.json"
    monkeypatch.setenv("CRUXIBLE_CLI_CONTEXT_PATH", str(context_path))
    monkeypatch.setattr(
        "cruxible_core.cli.commands._common._get_client",
        lambda: StubClient(),
    )

    result = CliRunner().invoke(
        cli,
        [
            "--server-url",
            "https://playbill.invalid",
            "--instance-id",
            "inst_cli_init",
            "init",
            "--key-dir",
            str(tmp_path / "keys" / "custody"),
            "--principal-id",
            "operator",
            "--json",
        ],
    )

    assert result.exit_code == 0, result.output
    assert json.loads(context_path.read_text())["instance_id"] == "inst_cli_init"
    # A missing custody directory is created owner-only rather than refused.
    assert stat.S_IMODE((tmp_path / "keys" / "custody").stat().st_mode) == 0o700


def test_cli_init_refuses_a_shared_key_dir_with_a_chmod_repair(monkeypatch, tmp_path) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CRUXIBLE_CLI_CONTEXT_PATH", str(tmp_path / "context.json"))
    monkeypatch.setattr("cruxible_core.cli.commands._common._get_client", lambda: object())
    custody = tmp_path / "custody"
    custody.mkdir(mode=0o755)
    custody.chmod(0o755)

    result = CliRunner().invoke(
        cli,
        [
            "--server-url",
            "https://playbill.invalid",
            "--instance-id",
            "inst_cli_init",
            "init",
            "--key-dir",
            str(custody),
            "--principal-id",
            "owner",
        ],
    )

    assert result.exit_code == 1
    assert f"run `chmod 700 {custody.resolve()}`" in result.output


def test_cli_init_writes_an_explicit_remote_workspace_config(monkeypatch, tmp_path) -> None:
    workspace = tmp_path / "workspace"
    subprocess.run(
        ["git", "init", "-b", "main", str(workspace)],
        check=True,
        capture_output=True,
    )
    monkeypatch.chdir(tmp_path)

    class StubClient:
        def show_host(self, instance_id: str) -> contracts.HostInspection:
            # An uninitialized host, as an unscoped operator sees it.
            return contracts.HostInspection(
                instance_id=instance_id,
                managed_root=None,
                workspace_root=None,
                compatibility="uninitialized",
                writable=False,
            )

        def init(
            self,
            instance_id: str,
            *,
            principals: list[dict[str, object]],
            operating_profile: str,
            require_independent_approval: bool,
            workspace_root: str | None = None,
            seed: bool = True,
            git_object_format: str | None = None,
            mirror_url: str | None = None,
        ) -> contracts.InitResult:
            assert workspace_root is None
            return contracts.InitResult(
                instance_id=instance_id,
                coordinate=COORDINATE,
                trust_root={},
                recovery_posture="normal",
                approval_policy_mode="self_approval_allowed",
                workspace_advertisement={"status": "not_attached", "workspace_path": None},
            )

    monkeypatch.setenv("CRUXIBLE_CLI_CONTEXT_PATH", str(tmp_path / "context.json"))
    monkeypatch.setattr(
        "cruxible_core.cli.commands._common._get_client",
        lambda: StubClient(),
    )

    result = CliRunner().invoke(
        cli,
        [
            "--server-url",
            "https://playbill.example.test",
            "--instance-id",
            "inst_cli_init",
            "init",
            "--workspace",
            str(workspace),
            "--key-dir",
            str(tmp_path / "custody"),
            "--principal-id",
            "owner",
            "--json",
        ],
    )

    assert result.exit_code == 0, result.output
    config = json.loads((workspace / ".cruxible" / "coverage.json").read_text())
    assert config["server_url"] == "https://playbill.example.test"
    assert config["instance_id"] == "inst_cli_init"
    assert config["floor_output"]["format"] == "playbill-floor-export-v7"


def test_unix_socket_host_attach_uses_the_containing_git_worktree(
    monkeypatch,
    tmp_path,
) -> None:
    workspace = tmp_path / "workspace"
    subprocess.run(
        ["git", "init", "-b", "main", str(workspace)],
        check=True,
        capture_output=True,
    )
    nested = workspace / "nested"
    nested.mkdir()
    monkeypatch.chdir(nested)
    calls: list[str | None] = []

    class StubClient:
        def create_host(
            self,
            *,
            instance_id: str | None = None,
            workspace_root: str | None = None,
            dry_run: bool | None = None,
            at: str | None = None,
        ) -> contracts.HostResult:
            calls.append(workspace_root)
            return contracts.HostResult(instance_id=instance_id or "inst", status="created")

    monkeypatch.setenv("CRUXIBLE_CLI_CONTEXT_PATH", str(tmp_path / "context.json"))
    monkeypatch.setattr(
        "cruxible_core.cli.commands._common._get_client",
        lambda: StubClient(),
    )

    result = CliRunner().invoke(
        cli,
        [
            "--server-socket",
            str(tmp_path / "cruxible.sock"),
            "host",
            "create",
            "--instance-id",
            "inst_socket",
            "--json",
        ],
    )

    assert result.exit_code == 0, result.output
    assert calls == [str(workspace.resolve())]
    config = json.loads((workspace / ".cruxible" / "coverage.json").read_text())
    assert config["server_socket"] == str(tmp_path / "cruxible.sock")
    assert config["instance_id"] == "inst_socket"
    assert "server_url" not in config
    assert "token" not in json.dumps(config).casefold()


def test_explicit_remote_workspace_config_never_sends_the_client_path(
    monkeypatch,
    tmp_path,
) -> None:
    workspace = tmp_path / "workspace"
    subprocess.run(
        ["git", "init", "-b", "main", str(workspace)],
        check=True,
        capture_output=True,
    )

    class StubClient:
        def create_host(
            self,
            *,
            instance_id: str | None = None,
            workspace_root: str | None = None,
            dry_run: bool | None = None,
            at: str | None = None,
        ) -> contracts.HostResult:
            assert workspace_root is None
            return contracts.HostResult(instance_id=instance_id or "inst", status="created")

    monkeypatch.setenv("CRUXIBLE_CLI_CONTEXT_PATH", str(tmp_path / "context.json"))
    monkeypatch.setattr(
        "cruxible_core.cli.commands._common._get_client",
        lambda: StubClient(),
    )

    result = CliRunner().invoke(
        cli,
        [
            "--server-url",
            "https://playbill.example.test",
            "host",
            "create",
            "--instance-id",
            "inst_remote",
            "--workspace",
            str(workspace),
            "--json",
        ],
    )

    assert result.exit_code == 0, result.output
    config = json.loads((workspace / ".cruxible" / "coverage.json").read_text())
    CoverageWorkspaceConfigV2.model_validate(config)
    assert config == {
        "floor_output": {
            "format": "playbill-floor-export-v7",
            "tag": "playbill-floor-output-v1",
        },
        "instance_id": "inst_remote",
        "server_url": "https://playbill.example.test",
        "tag": "playbill-coverage-workspace-config-v2",
    }


def test_document_example_is_local_and_model_constructed(monkeypatch) -> None:
    monkeypatch.setattr(
        "cruxible_core.cli.commands._common._get_client",
        lambda: (_ for _ in ()).throw(AssertionError("example must not call the daemon")),
    )
    result = CliRunner().invoke(
        cli,
        ["document", "propose", "--template"],
    )

    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["identity"] == "document:replace-me"
    assert payload["body_digest"] == "sha256:" + "0" * 64
    assert payload["governance_scope"]
    assert payload["lifecycle"]["revision"] == 1


def test_cli_init_needs_an_owner_principal_and_claims_it_on_an_auth_off_daemon(
    monkeypatch, tmp_path
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CRUXIBLE_CLI_CONTEXT_PATH", str(tmp_path / "context.json"))
    monkeypatch.delenv("CRUXIBLE_SERVER_BEARER_TOKEN", raising=False)
    monkeypatch.delenv("CRUXIBLE_PRINCIPAL_ID", raising=False)
    claimed: list[object] = []

    class StubClient:
        def show_host(self, instance_id: str) -> contracts.HostInspection:
            return contracts.HostInspection(
                instance_id=instance_id,
                managed_root=None,
                workspace_root=None,
                compatibility="uninitialized",
                writable=False,
            )

        def init(self, instance_id: str, **_kwargs: object) -> object:
            from cruxible_core.cli.commands._common import _root_ctx_obj

            claimed.append(_root_ctx_obj().get("principal_id"))
            return contracts.InitResult(
                instance_id=instance_id,
                coordinate=COORDINATE,
                trust_root={},
                recovery_posture="normal",
                approval_policy_mode="self_approval_allowed",
                workspace_advertisement={"status": "not_attached", "workspace_path": None},
            )

    monkeypatch.setattr("cruxible_core.cli.commands._common._get_client", lambda: StubClient())
    # With no principal configured the owner defaults to the OS username, which
    # must itself be a principal ID.
    monkeypatch.setattr("cruxible_core.cli.commands.playbill.getpass.getuser", lambda: "9 lives")
    base = ["--server-url", "https://playbill.invalid", "--instance-id", "inst_cli_init"]

    missing = CliRunner().invoke(cli, [*base, "init", "--key-dir", str(tmp_path / "a")])
    conflicting = CliRunner().invoke(
        cli,
        [
            *base[:2],
            "--principal-id",
            "alice",
            *base[2:],
            "init",
            "--key-dir",
            str(tmp_path / "b"),
            "--principal-id",
            "bob",
        ],
    )
    made = CliRunner().invoke(
        cli,
        [*base, "init", "--key-dir", str(tmp_path / "c"), "--principal-id", "alice", "--verbose"],
    )

    assert missing.exit_code == 2
    assert "is not a principal ID" in missing.output
    assert "cruxible init --principal-id ID" in missing.output
    assert conflicting.exit_code == 2
    assert "disagrees with the configured principal alice" in conflicting.output
    assert made.exit_code == 0, made.output
    assert claimed == ["alice"]
    assert "Owner: alice, private key" in made.output
    settings = tmp_path / "c" / "cruxible.env"
    assert f"Owner settings: {settings.resolve()}" in made.output
    assert "a claim of identity" in made.output
    assert stat.S_IMODE(settings.stat().st_mode) == 0o600
    written = settings.read_text()
    assert "export CRUXIBLE_PRINCIPAL_ID=alice" in written
    assert "export CRUXIBLE_INSTANCE_ID=inst_cli_init" in written
    assert "export CRUXIBLE_SERVER_URL=https://playbill.invalid" in written
    assert (
        f"export CRUXIBLE_PRINCIPAL_KEY={(tmp_path / 'c' / 'alice.ed25519').resolve()}" in written
    )
    assert "BEARER_TOKEN" not in written
