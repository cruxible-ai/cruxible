"""One command sets up an agent: key, principal, connection settings, and credential."""

from __future__ import annotations

import json
import shlex
import stat
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient

from cruxible_client import CruxibleClient
from cruxible_core.cli.commands import _common
from cruxible_core.cli.main import cli
from cruxible_core.runtime.permissions import PermissionMode, reset_permissions
from cruxible_core.runtime.playbill_manager import get_playbill_manager
from cruxible_core.server.app import create_app
from cruxible_core.server.config import get_runtime_bearer_token
from cruxible_core.server.credentials import (
    get_runtime_credential_store,
    reset_runtime_credential_store,
)
from cruxible_core.server.registry import get_registry, reset_registry

INSTANCE = "inst_agent_setup"
URL = "http://cruxible-daemon"


@pytest.fixture
def daemon(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CRUXIBLE_STATE_ROOT", str(tmp_path / "server-state"))
    monkeypatch.setenv("CRUXIBLE_CLI_CONTEXT_PATH", str(tmp_path / "context.json"))
    for name in (
        "CRUXIBLE_SERVER_AUTH",
        "CRUXIBLE_SERVER_BEARER_TOKEN",
        "CRUXIBLE_PRINCIPAL_ID",
        "CRUXIBLE_PRINCIPAL_KEY",
        "CRUXIBLE_RUNTIME_BOOTSTRAP_SECRET",
    ):
        monkeypatch.delenv(name, raising=False)
    reset_permissions()
    reset_registry()
    reset_runtime_credential_store()
    get_playbill_manager().clear()
    get_registry().create_governed_instance_with_id(INSTANCE)
    app = create_app()

    def get_client() -> CruxibleClient:
        # The CLI's own client, with its real headers, answered by this app in process.
        obj = _common._root_ctx_obj()
        cached = obj.get("_test_client")
        if isinstance(cached, CruxibleClient):
            return cached
        real = CruxibleClient(
            base_url=URL,
            token=get_runtime_bearer_token(),
            principal_id=obj.get("principal_id"),
        )
        headers = dict(real._client._client.headers)
        real._client = TestClient(app, base_url=URL, headers=headers)  # type: ignore[assignment]
        obj["_test_client"] = real
        return real

    monkeypatch.setattr(_common, "_get_client", get_client)
    yield app
    get_playbill_manager().clear()
    reset_runtime_credential_store()
    reset_registry()
    reset_permissions()


def _run(*args: str, principal: str | None = None) -> Any:
    base = ["--server-url", URL, "--instance-id", INSTANCE]
    if principal is not None:
        base += ["--principal-id", principal]
    return CliRunner().invoke(cli, [*base, *args])


def _settings(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in path.read_text().splitlines():
        if line.startswith("export "):
            name, _, raw = line.removeprefix("export ").partition("=")
            values[name] = shlex.split(raw)[0]
    return values


def test_principal_add_registers_an_agent_and_writes_its_settings_with_auth_off(
    daemon: Any, tmp_path: Path
) -> None:
    owner_dir, agent_dir = tmp_path / "owner", tmp_path / "agent-b"
    made = _run("init", "--key-dir", str(owner_dir), "--principal-id", "owner")
    assert made.exit_code == 0, made.output

    added = _run(
        "principal",
        "add",
        "agent-b",
        "--key-dir",
        str(agent_dir),
        "--signer-key",
        str(owner_dir / "owner.ed25519"),
        principal="owner",
    )

    assert added.exit_code == 0, added.output
    assert "Principal agent-b: registered and active" in added.output
    settings_path = agent_dir / "cruxible.env"
    assert stat.S_IMODE(settings_path.stat().st_mode) == 0o600
    settings = _settings(settings_path)
    assert settings["CRUXIBLE_PRINCIPAL_ID"] == "agent-b"
    assert settings["CRUXIBLE_INSTANCE_ID"] == INSTANCE
    assert settings["CRUXIBLE_SERVER_URL"] == URL
    assert settings["CRUXIBLE_PRINCIPAL_KEY"] == str((agent_dir / "agent-b.ed25519").resolve())
    # Auth off: the principal ID is the identity; no bearer credential is minted.
    assert "CRUXIBLE_SERVER_BEARER_TOKEN" not in settings
    who = _run("whoami", "--json", principal="agent-b")
    assert who.exit_code == 0, who.output
    identity = json.loads(who.stdout)
    assert identity["actor_id"] == "agent-b"
    assert identity["principal_registration_status"] == "active"
    assert identity["authenticated"] is False


def test_principal_add_without_a_signer_key_proposes_and_names_each_next_step(
    daemon: Any, tmp_path: Path
) -> None:
    owner_dir = tmp_path / "owner"
    assert _run("init", "--key-dir", str(owner_dir), "--principal-id", "owner").exit_code == 0
    # A process that names its principal is given that principal's remembered key,
    # which would sign here. Without the remembered settings it holds no key.
    (tmp_path / "context.json").unlink()

    added = _run(
        "principal",
        "add",
        "agent-b",
        "--key-dir",
        str(tmp_path / "agent-b"),
        principal="owner",
    )

    assert added.exit_code == 0, added.output
    assert "Principal agent-b: proposed, not yet active" in added.output
    assert "Next: cruxible proposal approve sha256:" in added.output
    assert "Next: cruxible proposal activate sha256:" in added.output
    assert "cruxible credential mint --principal-id agent-b --key-dir" in added.output


def test_a_networked_owner_adds_a_propose_only_agent_in_one_command(
    daemon: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    operator = get_runtime_credential_store().create_credential(
        instance_id=INSTANCE,
        label="bootstrap-admin",
        permission_mode=PermissionMode.ADMIN,
        created_by="runtime_bootstrap",
    )
    monkeypatch.setenv("CRUXIBLE_SERVER_AUTH", "true")
    monkeypatch.setenv("CRUXIBLE_SERVER_BEARER_TOKEN", operator.token)
    owner_dir, agent_dir = tmp_path / "owner", tmp_path / "agent-b"

    made = _run("init", "--key-dir", str(owner_dir), "--principal-id", "owner")
    assert made.exit_code == 0, made.output
    owner = _settings(owner_dir / "cruxible.env")
    assert owner["CRUXIBLE_SERVER_BEARER_TOKEN"] not in made.output
    monkeypatch.setenv("CRUXIBLE_SERVER_BEARER_TOKEN", owner["CRUXIBLE_SERVER_BEARER_TOKEN"])
    monkeypatch.setenv("CRUXIBLE_PRINCIPAL_KEY", owner["CRUXIBLE_PRINCIPAL_KEY"])

    added = _run("principal", "add", "agent-b", "--key-dir", str(agent_dir), principal="owner")

    assert added.exit_code == 0, added.output
    assert "Principal agent-b: registered and active" in added.output
    assert "(governed_write), written to the settings file, not printed" in added.output
    agent = _settings(agent_dir / "cruxible.env")
    assert agent["CRUXIBLE_SERVER_BEARER_TOKEN"] not in added.output
    monkeypatch.delenv("CRUXIBLE_PRINCIPAL_KEY")
    pending = _run(
        "principal",
        "add",
        "agent-c",
        "--key-dir",
        str(tmp_path / "agent-c"),
        "--json",
        principal="owner",
    )
    assert pending.exit_code == 0, pending.output
    pending_id = json.loads(pending.stdout)["proposal_id"]
    monkeypatch.setenv("CRUXIBLE_SERVER_BEARER_TOKEN", agent["CRUXIBLE_SERVER_BEARER_TOKEN"])
    who = _run("whoami", "--json", principal="agent-b")
    assert who.exit_code == 0, who.output
    identity = json.loads(who.stdout)
    assert identity["actor_id"] == "agent-b"
    assert identity["actor_id_source"] == "runtime_credential"
    assert identity["credential_permission_mode"] == "governed_write"
    # Propose-only: the credential's tier refuses activation outright.
    refused = _run("proposal", "activate", pending_id)
    assert refused.exit_code != 0
    # The refusal names the command the caller ran and both tiers (row 15).
    assert (
        "cruxible proposal activate needs the graph_write tier; this credential is "
        "governed_write" in refused.output
    )


def test_cosign_setup_on_an_existing_instance_gives_a_reviewer_that_can_approve(
    daemon: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review round 6: the documented setup after an owner-only init (`principal add
    reviewer ... --mode graph_write`, then the approval policy). With daemon auth on,
    the reviewer's credential must be able to submit approvals: the default
    governed_write tier cannot, so the documented command names graph_write. The
    reviewer then approves the owner's candidate and it lands."""

    operator = get_runtime_credential_store().create_credential(
        instance_id=INSTANCE,
        label="bootstrap-admin",
        permission_mode=PermissionMode.ADMIN,
        created_by="runtime_bootstrap",
    )
    monkeypatch.setenv("CRUXIBLE_SERVER_AUTH", "true")
    monkeypatch.setenv("CRUXIBLE_SERVER_BEARER_TOKEN", operator.token)
    owner_dir, reviewer_dir = tmp_path / "owner", tmp_path / "reviewer"
    assert _run("init", "--key-dir", str(owner_dir), "--principal-id", "owner").exit_code == 0
    owner = _settings(owner_dir / "cruxible.env")
    monkeypatch.setenv("CRUXIBLE_SERVER_BEARER_TOKEN", owner["CRUXIBLE_SERVER_BEARER_TOKEN"])

    added = _run(
        "principal", "add", "reviewer", "--key-dir", str(reviewer_dir),
        "--signer-key", owner["CRUXIBLE_PRINCIPAL_KEY"], "--mode", "graph_write",
        principal="owner",
    )  # fmt: skip
    assert added.exit_code == 0, added.output
    assert "Principal reviewer: registered and active" in added.output
    from cruxible_client.authoring.examples import authoring_example

    policy = tmp_path / "policy.json"
    policy.write_text(
        json.dumps(
            {
                "because": "Require independent approval.",
                "definitions": [authoring_example("approval-policy").model_dump(mode="json")],
            }
        )
    )
    submitted = _run("write", str(policy), principal="owner")
    assert submitted.exit_code == 0, submitted.output

    # The owner's next change is a candidate it cannot land alone.
    monkeypatch.setenv("CRUXIBLE_PRINCIPAL_KEY", owner["CRUXIBLE_PRINCIPAL_KEY"])
    pending = _run(
        "principal", "add", "agent-c", "--key-dir", str(tmp_path / "agent-c"), "--json",
        principal="owner",
    )  # fmt: skip
    assert pending.exit_code == 0, pending.output
    payload = json.loads(pending.stdout)
    proposal = payload["proposal_id"]
    # Under the new policy the owner cannot land it: activation needs the reviewer.
    alone = _run("proposal", "activate", proposal, principal="owner")
    assert alone.exit_code != 0, alone.output

    # The reviewer, under its own credential and key (its settings file).
    reviewer = _settings(reviewer_dir / "cruxible.env")
    monkeypatch.setenv("CRUXIBLE_SERVER_BEARER_TOKEN", reviewer["CRUXIBLE_SERVER_BEARER_TOKEN"])
    monkeypatch.setenv("CRUXIBLE_PRINCIPAL_KEY", reviewer["CRUXIBLE_PRINCIPAL_KEY"])
    who = json.loads(_run("whoami", "--json", principal="reviewer").stdout)
    assert (who["actor_id"], who["credential_permission_mode"]) == ("reviewer", "graph_write")
    approved = _run("proposal", "approve", proposal, "--yes", "--json", principal="reviewer")

    assert approved.exit_code == 0, approved.output
    receipt = json.loads(approved.stdout[approved.stdout.index("{") :])
    assert receipt["signer_id"] == "reviewer"
    assert receipt["activation"]["status"] == "accepted", receipt


def test_principal_add_preflights_signer_key_with_zero_side_effects_and_clean_retry(
    daemon: Any, tmp_path: Path
) -> None:
    """F3.2: invalid, unreadable, or mismatched --signer-key leaves zero keys and zero proposals."""

    from cruxible_core.governance.keys import generate_client_principal_key

    owner_dir = tmp_path / "owner"
    other_dir = tmp_path / "other-key"
    agent_dir = tmp_path / "agent-retry"
    assert _run("init", "--key-dir", str(owner_dir), "--principal-id", "owner").exit_code == 0
    proposals_before = json.loads(_run("proposal", "list", "--json", principal="owner").stdout)[
        "entries"
    ]

    # 1. Missing signer key path.
    missing = _run(
        "principal",
        "add",
        "agent-retry",
        "--key-dir",
        str(agent_dir),
        "--signer-key",
        str(tmp_path / "does-not-exist.ed25519"),
        principal="owner",
    )
    assert missing.exit_code != 0
    assert "does not exist" in missing.output
    assert not agent_dir.exists()
    assert (
        json.loads(_run("proposal", "list", "--json", principal="owner").stdout)["entries"]
        == proposals_before
    )

    # 2. Unreadable / overly permissive signer key file.
    bad_dir = tmp_path / "bad-signer"
    bad_dir.mkdir(mode=0o700)
    bad_key = bad_dir / "bad.ed25519"
    bad_key.write_text("not an openssh key\n", encoding="utf-8")
    bad_key.chmod(0o644)
    unreadable = _run(
        "principal",
        "add",
        "agent-retry",
        "--key-dir",
        str(agent_dir),
        "--signer-key",
        str(bad_key),
        principal="owner",
    )
    assert unreadable.exit_code != 0
    assert not agent_dir.exists()
    assert (
        json.loads(_run("proposal", "list", "--json", principal="owner").stdout)["entries"]
        == proposals_before
    )

    # 3. Valid Ed25519 key that does not match the acting principal (owner).
    wrong_material = generate_client_principal_key(
        other_dir,
        principal_id="someone-else",
        kind="ordinary",
        forbidden_roots=(),
    )
    mismatched = _run(
        "principal",
        "add",
        "agent-retry",
        "--key-dir",
        str(agent_dir),
        "--signer-key",
        str(wrong_material.private_key_path),
        principal="owner",
    )
    assert mismatched.exit_code != 0
    assert "does not match" in mismatched.output
    assert not agent_dir.exists()
    assert (
        json.loads(_run("proposal", "list", "--json", principal="owner").stdout)["entries"]
        == proposals_before
    )

    # 4. Dry-run with invalid signer key also fails preflight without writing anything.
    dry_bad = _run(
        "principal",
        "add",
        "agent-retry",
        "--key-dir",
        str(agent_dir),
        "--signer-key",
        str(wrong_material.private_key_path),
        "--dry-run",
        principal="owner",
    )
    assert dry_bad.exit_code != 0
    assert not agent_dir.exists()

    # 5. Clean retry once --signer-key is fixed succeeds on the exact same --key-dir.
    fixed = _run(
        "principal",
        "add",
        "agent-retry",
        "--key-dir",
        str(agent_dir),
        "--signer-key",
        str(owner_dir / "owner.ed25519"),
        principal="owner",
    )
    assert fixed.exit_code == 0, fixed.output
    assert "Principal agent-retry: registered and active" in fixed.output
    assert (agent_dir / "agent-retry.ed25519").is_file()
    assert (agent_dir / "cruxible.env").is_file()


def test_principal_add_cleans_up_generated_key_when_proposal_submission_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """F3.2: if proposal submission fails after key generation, retry recovers cleanly."""

    from types import SimpleNamespace

    from cruxible_client import contracts
    from cruxible_client.errors import DataValidationError

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.chdir(workspace)
    custody = tmp_path / "agent-cleanup"
    attempts = 0
    coord = contracts.AcceptedCoordinate(
        git_oid="1" * 64,
        semantic_root="sha256:" + "2" * 64,
        generation_root="sha256:" + "3" * 64,
        compiler_digest="sha256:" + "4" * 64,
    )

    class FlakyClient:
        def orient(self, instance_id: str, **values: Any) -> Any:
            return SimpleNamespace(principals=(), truncated=False, next_cursor=None)

        def propose_principal_change(self, instance_id: str, **_: object) -> Any:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise DataValidationError("simulated proposal refusal")
            return contracts.ProposalInspection(
                proposal={"admission": {"proposal_id": "sha256:" + "5" * 64}},
                accepted_coordinate=coord,
            )

    monkeypatch.setattr("cruxible_core.cli.commands._common._get_client", lambda: FlakyClient())
    base = [
        "--server-url",
        "https://principals.example.test",
        "--instance-id",
        "inst_cleanup",
        "principal",
        "add",
        "agent-cleanup",
        "--key-dir",
        str(custody),
    ]
    failed = CliRunner().invoke(cli, base)
    assert failed.exit_code != 0
    assert not custody.exists()

    retried = CliRunner().invoke(cli, base)
    assert retried.exit_code == 0, retried.output
    assert (custody / "agent-cleanup.ed25519").is_file()


def test_principal_add_retains_custody_on_ambiguous_failure_and_reconciles_by_public_key(
    daemon: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Review finding #1: lost response after admission keeps custody and reconciles on retry."""

    from cruxible_client.errors import ServerUnreachableError
    from cruxible_client.transport.http import CruxibleClient

    owner_dir = tmp_path / "owner"
    agent_dir = tmp_path / "agent-ambiguous"
    assert _run("init", "--key-dir", str(owner_dir), "--principal-id", "owner").exit_code == 0

    real_propose = CruxibleClient.propose_principal_change
    calls = 0

    def drop_after_admit(self: CruxibleClient, *args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        real_propose(self, *args, **kwargs)
        raise ServerUnreachableError("http://cruxible", "simulated response drop after admission")

    monkeypatch.setattr(CruxibleClient, "propose_principal_change", drop_after_admit)
    first = _run(
        "principal",
        "add",
        "agent-ambiguous",
        "--key-dir",
        str(agent_dir),
        "--signer-key",
        str(owner_dir / "owner.ed25519"),
        principal="owner",
    )
    assert first.exit_code != 0
    assert "key custody was retained" in first.output
    assert calls == 1
    priv_path = agent_dir / "agent-ambiguous.ed25519"
    pub_path = agent_dir / "agent-ambiguous.ed25519.pub"
    assert priv_path.is_file() and pub_path.is_file()
    original_private = priv_path.read_bytes()
    original_public = pub_path.read_bytes()
    open_after_first = json.loads(
        _run("proposal", "list", "--status", "open", "--json", principal="owner").stdout
    )["entries"]
    assert len(open_after_first) == 1
    admitted_id = open_after_first[0]["proposal_id"]

    # Retry with transport restored: reconciles the admitted proposal by public key,
    # never submits a duplicate proposal, and preserves exact key material.
    propose_retries = 0

    def fail_if_duplicate(self: CruxibleClient, *args: Any, **kwargs: Any) -> Any:
        nonlocal propose_retries
        propose_retries += 1
        return real_propose(self, *args, **kwargs)

    monkeypatch.setattr(CruxibleClient, "propose_principal_change", fail_if_duplicate)
    retried = _run(
        "principal",
        "add",
        "agent-ambiguous",
        "--key-dir",
        str(agent_dir),
        "--signer-key",
        str(owner_dir / "owner.ed25519"),
        "--json",
        principal="owner",
    )
    assert retried.exit_code == 0, retried.output
    payload = json.loads(retried.stdout)
    assert payload["proposal_id"] == admitted_id
    assert payload["status"] == "active"
    assert propose_retries == 0
    assert priv_path.read_bytes() == original_private
    assert pub_path.read_bytes() == original_public
    assert not (agent_dir / ".pending-add-agent-ambiguous.json").exists()


def test_principal_add_refuses_signer_key_for_unbound_caller_before_side_effects(
    daemon: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Review finding #16: unbound caller with --signer-key refuses before generating keys."""

    operator = get_runtime_credential_store().create_credential(
        instance_id=INSTANCE,
        label="unbound-admin",
        permission_mode=PermissionMode.ADMIN,
        created_by="runtime_bootstrap",
    )
    monkeypatch.setenv("CRUXIBLE_SERVER_AUTH", "true")
    monkeypatch.setenv("CRUXIBLE_SERVER_BEARER_TOKEN", operator.token)
    owner_dir = tmp_path / "owner"
    agent_dir = tmp_path / "agent-unbound"
    assert _run("init", "--key-dir", str(owner_dir), "--principal-id", "owner").exit_code == 0
    proposals_before = json.loads(_run("proposal", "list", "--json", principal=None).stdout)[
        "entries"
    ]

    # Use the unbound admin bearer credential (whoami.actor_id is None) with --signer-key.
    monkeypatch.setenv("CRUXIBLE_CLI_CONTEXT_PATH", str(tmp_path / "unbound-context.json"))
    who = json.loads(_run("whoami", "--json", principal=None).stdout)
    assert who["actor_id"] is None
    result = _run(
        "principal",
        "add",
        "agent-unbound",
        "--key-dir",
        str(agent_dir),
        "--signer-key",
        str(owner_dir / "owner.ed25519"),
        principal=None,
    )
    assert result.exit_code != 0
    assert "Signing with --signer-key requires an active caller principal" in result.output
    assert "--principal-id" in result.output
    assert not agent_dir.exists()
    assert (
        json.loads(_run("proposal", "list", "--json", principal=None).stdout)["entries"]
        == proposals_before
    )
