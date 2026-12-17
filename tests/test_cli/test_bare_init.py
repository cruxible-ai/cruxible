"""A new project is one bare `cruxible init`, and the CLI then acts as its owner.

With no instance selected, init creates the host and selects it; the owner
principal ID defaults to the OS username and the key directory to a per-user
config path. The context remembers which principal's settings to load, and
`cruxible context use --principal ID` switches. A process that names its own
principal keeps it.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import click
import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient

from cruxible_client import CruxibleClient
from cruxible_core.cli.commands import _common, playbill
from cruxible_core.cli.commands import context as context_commands
from cruxible_core.cli.context import (
    CliContextState,
    RememberedPrincipals,
    load_cli_context,
    principal_binding,
    save_cli_context,
)
from cruxible_core.cli.main import cli
from cruxible_core.cli.principal_settings import write_principal_settings
from cruxible_core.runtime.permissions import reset_permissions
from cruxible_core.runtime.playbill_manager import get_playbill_manager
from cruxible_core.server.app import create_app
from cruxible_core.server.config import get_runtime_bearer_token
from cruxible_core.server.credentials import reset_runtime_credential_store
from cruxible_core.server.registry import get_registry, reset_registry

URL = "http://cruxible-daemon"


@pytest.fixture
def daemon(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CRUXIBLE_STATE_ROOT", str(tmp_path / "server-state"))
    monkeypatch.setenv("CRUXIBLE_CLI_CONTEXT_PATH", str(tmp_path / "context.json"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    for name in (
        "CRUXIBLE_SERVER_AUTH",
        "CRUXIBLE_SERVER_BEARER_TOKEN",
        "CRUXIBLE_PRINCIPAL_ID",
        "CRUXIBLE_PRINCIPAL_KEY",
        "CRUXIBLE_RUNTIME_BOOTSTRAP_SECRET",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(playbill.getpass, "getuser", lambda: "Alice")
    reset_permissions()
    reset_registry()
    reset_runtime_credential_store()
    get_playbill_manager().clear()
    app = create_app()

    def get_client() -> CruxibleClient:
        obj = _common._root_ctx_obj()
        cached = obj.get("_test_client")
        if isinstance(cached, CruxibleClient):
            return cached
        real = CruxibleClient(
            base_url=URL, token=get_runtime_bearer_token(), principal_id=obj.get("principal_id")
        )
        headers = dict(real._client._client.headers)
        real._client = TestClient(app, base_url=URL, headers=headers)  # type: ignore[assignment]
        obj["_test_client"] = real
        return real

    monkeypatch.setattr(_common, "_get_client", get_client)
    # `context` binds `_get_client` by name when it is first imported. Imported
    # above and patched here, it gets this stub only for the test: imported
    # lazily under the patch, it kept the stub for the rest of the worker, and a
    # later file's `context show` then skipped the folder identity check.
    monkeypatch.setattr(context_commands, "_get_client", get_client)
    yield tmp_path
    get_playbill_manager().clear()
    reset_runtime_credential_store()
    reset_registry()
    reset_permissions()


def _run(*args: str) -> Any:
    return CliRunner().invoke(cli, ["--server-url", URL, *args])


def _whoami(*args: str) -> dict[str, Any]:
    result = _run(*args, "whoami", "--json")
    assert result.exit_code == 0, result.output
    return json.loads(result.stdout)


def test_a_bare_init_creates_the_host_and_the_cli_acts_as_its_owner(daemon: Path) -> None:
    result = _run("init")

    assert result.exit_code == 0, result.output
    context = load_cli_context()
    instance_id = context.instance_id
    assert instance_id is not None
    assert get_registry().get(instance_id) is not None
    assert "Created Cruxible host" in result.stderr
    key_dir = daemon / "config" / "cruxible" / "keys" / instance_id / "alice"
    assert (key_dir / "alice.ed25519").is_file()
    settings = key_dir / "cruxible.env"
    assert settings.is_file()
    binding = principal_binding(URL, instance_id)
    assert context.principals[binding].active == "alice"
    assert context.principals[binding].settings == {"alice": str(settings.resolve())}
    # The lines that matter (F2/F3); the rest is behind --verbose or context show.
    assert result.stdout.splitlines() == [
        f"Cruxible initialized: {instance_id} at {result.stdout.split(' at ', 1)[1][:12]}",
        f"Owner: alice, private key {key_dir / 'alice.ed25519'}",
        "The owner key signs approvals; it is separate from daemon auth (off: any process "
        "of this OS user may call the daemon).",
        *[line for line in result.stdout.splitlines() if line.startswith("Approval policy: ")],
        *[line for line in result.stdout.splitlines() if line.startswith("Base kit: ")],
        "More: cruxible context show",
    ]
    assert len(result.stdout.splitlines()) <= 6
    assert "Approval policy: " in result.stdout

    # No flag and no environment: the CLI loads the remembered owner itself.
    identity = _whoami()
    assert identity["actor_id"] == "alice"
    assert identity["principal_registration_status"] == "active"
    shown = _run("context", "show", "--json")
    assert shown.exit_code == 0, shown.output
    payload = json.loads(shown.stdout)
    assert payload["principal_id"] == "alice"
    assert payload["principal_source"] == "remembered"


def test_init_with_a_reviewer_key_dir_leaves_the_reviewer_usable_by_context(
    daemon: Path,
) -> None:
    """The reviewer gets settings as `principal add` gives them: switch with context use."""

    reviewer_dir = daemon / "rev"
    result = _run("init", "--reviewer-key-dir", str(reviewer_dir))

    assert result.exit_code == 0, result.output
    instance_id = load_cli_context().instance_id
    assert instance_id is not None
    settings = reviewer_dir / "cruxible.env"
    assert settings.is_file()
    assert "export CRUXIBLE_PRINCIPAL_ID=reviewer" in settings.read_text()
    assert f"Reviewer: reviewer, private key {reviewer_dir / 'reviewer.ed25519'}" in result.stdout
    assert "cruxible context use --principal reviewer" in result.stdout
    remembered = load_cli_context().principals[principal_binding(URL, instance_id)]
    assert remembered.active == "alice"
    assert remembered.settings["reviewer"] == str(settings.resolve())

    switched = _run("context", "use", "--principal", "reviewer")
    assert switched.exit_code == 0, switched.output
    assert _whoami()["actor_id"] == "reviewer"


def test_context_use_principal_switches_and_an_explicit_principal_wins(daemon: Path) -> None:
    assert _run("init").exit_code == 0
    instance_id = load_cli_context().instance_id
    assert instance_id is not None
    agent_dir = daemon / "agent-b"
    added = _run(
        "principal",
        "add",
        "agent-b",
        "--key-dir",
        str(agent_dir),
        "--signer-key",
        str(daemon / "config" / "cruxible" / "keys" / instance_id / "alice" / "alice.ed25519"),
    )
    assert added.exit_code == 0, added.output
    # Remembered, not acted as.
    assert load_cli_context().principals[principal_binding(URL, instance_id)].active == "alice"
    assert _whoami()["actor_id"] == "alice"

    switched = _run("context", "use", "--principal", "agent-b")
    assert switched.exit_code == 0, switched.output
    assert "Active principal: agent-b" in switched.output
    assert _whoami()["actor_id"] == "agent-b"
    # A process naming its own principal is never overridden.
    assert _whoami("--principal-id", "alice")["actor_id"] == "alice"

    unknown = _run("context", "use", "--principal", "nobody")
    assert unknown.exit_code != 0
    assert "remembered: agent-b, alice" in unknown.output


def test_a_bare_init_refuses_a_username_that_is_no_principal_id(
    daemon: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(playbill.getpass, "getuser", lambda: "9 lives")

    result = _run("init")

    assert result.exit_code != 0
    assert "is not a principal ID" in result.output
    assert "cruxible init --principal-id ID" in result.output
    # The refusal comes before any host is allocated.
    assert load_cli_context().instance_id is None


def test_the_default_key_directory_never_lands_in_the_daemon_state_root(
    daemon: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(daemon / "server-state" / "config"))

    result = _run("init", "--principal-id", "owner")

    assert result.exit_code != 0
    assert "keys stay outside every workspace and the daemon state root" in result.output
    assert "cruxible init --key-dir DIR" in result.output
    # The host was created and selected first, so the retry initializes that
    # same host instead of allocating another.
    created = load_cli_context().instance_id
    assert created is not None
    monkeypatch.setenv("XDG_CONFIG_HOME", str(daemon / "config"))
    retried = _run("init", "--principal-id", "owner")
    assert retried.exit_code == 0, retried.output
    assert "Created Cruxible host" not in retried.stderr
    assert load_cli_context().instance_id == created
    assert _whoami()["actor_id"] == "owner"


def test_init_with_a_bearer_token_and_no_host_refuses_before_creating_one(
    daemon: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No one token allocates a host (the bootstrap secret) and inits it (its admin token)."""

    monkeypatch.setenv("CRUXIBLE_SERVER_BEARER_TOKEN", "the-bootstrap-secret")

    result = _run("init")

    assert result.exit_code != 0
    assert "nothing was created" in result.output
    assert "cruxible credential claim-bootstrap" in result.output
    # A bearer token present in this process's environment says nothing about
    # whether the daemon itself requires auth (it may be inherited from an
    # unrelated session); name the configured value and its source instead of
    # asserting the daemon's posture as fact.
    assert "CRUXIBLE_SERVER_BEARER_TOKEN is set in this environment" in result.output
    assert "daemon auth on" not in result.output
    assert load_cli_context().instance_id is None
    assert get_registry().list_instances() == []


def test_init_of_a_remembered_initialized_host_refuses_before_writing(daemon: Path) -> None:
    """The remembered host already ran init: refuse with the ways forward, not a key error."""

    assert _run("init").exit_code == 0
    instance_id = load_cli_context().instance_id
    key_dir = daemon / "config" / "cruxible" / "keys" / str(instance_id) / "alice"
    before = sorted(path.name for path in key_dir.iterdir())

    again = _run("init")

    assert again.exit_code != 0
    assert f"Cruxible host {instance_id}" in again.output
    assert "already" in again.output and "nothing was written" in again.output
    # The repair never wipes what the CLI remembers (no `context clear`).
    assert "cruxible context clear" not in again.output
    assert "cruxible host create" in again.output
    assert "SigningKeyError" not in again.output
    assert sorted(path.name for path in key_dir.iterdir()) == before
    # With no key here (another machine's custody), the daemon's answer refuses it.
    elsewhere = daemon / "elsewhere"
    other = _run("init", "--key-dir", str(elsewhere))
    assert other.exit_code != 0
    assert "is already initialized" in other.output
    assert not elsewhere.exists()


def test_a_socket_init_creates_its_host_attached_to_the_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A worktree attached to another host refuses at host creation, before any host exists."""

    import subprocess

    from cruxible_core.errors import ConfigError

    workspace = tmp_path / "workspace"
    subprocess.run(["git", "init", "-b", "main", str(workspace)], check=True, capture_output=True)
    monkeypatch.chdir(workspace)
    monkeypatch.setenv("CRUXIBLE_CLI_CONTEXT_PATH", str(tmp_path / "context.json"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.delenv("CRUXIBLE_SERVER_BEARER_TOKEN", raising=False)
    monkeypatch.setattr(playbill.getpass, "getuser", lambda: "alice")
    sent: list[str | None] = []

    class StubClient:
        def create_host(self, *, workspace_root=None, dry_run=None, **_values):  # type: ignore[no-untyped-def]
            sent.append(workspace_root)
            raise ConfigError(
                f"Workspace {workspace_root!r} is already attached to Cruxible host 'inst_old'"
            )

    monkeypatch.setattr(_common, "_get_client", lambda: StubClient())

    result = CliRunner().invoke(cli, ["--server-socket", str(tmp_path / "d.sock"), "init"])

    assert result.exit_code != 0
    assert sent == [str(workspace.resolve())]
    assert "already attached to Cruxible host 'inst_old'" in result.output
    assert load_cli_context().instance_id is None
    assert not (tmp_path / "config").exists()


# -- F-001: a remembered credential never crosses to another daemon ------------

OTHER = "http://cruxible-daemon-b"
INSTANCE = "inst_same_name"


@pytest.fixture
def remembered(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Alice's authenticated settings remembered for INSTANCE on URL; a recording client."""

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CRUXIBLE_CLI_CONTEXT_PATH", str(tmp_path / "context.json"))
    for name in (
        "CRUXIBLE_SERVER_URL",
        "CRUXIBLE_SERVER_BEARER_TOKEN",
        "CRUXIBLE_PRINCIPAL_ID",
        "CRUXIBLE_PRINCIPAL_KEY",
    ):
        monkeypatch.delenv(name, raising=False)
    key_dir = tmp_path / "alice"
    key_dir.mkdir(mode=0o700)
    settings = write_principal_settings(
        key_dir,
        ctx_obj={"server_url": URL},
        instance_id=INSTANCE,
        principal_id="alice",
        private_key_path=key_dir / "alice.ed25519",
        token="synthetic-token-for-daemon-a",
        written_by="test",
    )
    save_cli_context(
        CliContextState(
            server_url=URL,
            instance_id=INSTANCE,
            principals={
                principal_binding(URL, INSTANCE): RememberedPrincipals(
                    active="alice", settings={"alice": str(settings)}
                )
            },
        )
    )
    seen: list[dict[str, Any]] = []

    def record() -> None:
        obj = _common._root_ctx_obj()
        seen.append(
            {
                "url": obj.get("server_url"),
                "token": get_runtime_bearer_token(),
                "principal": obj.get("principal_id"),
            }
        )
        raise click.ClickException("recorded")

    monkeypatch.setattr(_common, "_get_client", record)
    return seen


def test_remembered_settings_load_on_their_own_daemon(remembered: list[dict[str, Any]]) -> None:
    CliRunner().invoke(cli, ["whoami"])
    assert remembered == [
        {"url": URL, "token": "synthetic-token-for-daemon-a", "principal": "alice"}
    ]


def _not_loaded(seen: list[dict[str, Any]], result: Any) -> None:
    assert seen == [{"url": OTHER, "token": None, "principal": None}], result.output
    assert f"remembered for {URL}, not {OTHER}" in result.stderr


def test_an_explicit_endpoint_never_receives_a_remembered_credential(
    remembered: list[dict[str, Any]],
) -> None:
    result = CliRunner().invoke(cli, ["--server-url", OTHER, "--instance-id", INSTANCE, "whoami"])
    _not_loaded(remembered, result)


def test_an_environment_endpoint_never_receives_a_remembered_credential(
    remembered: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CRUXIBLE_SERVER_URL", OTHER)
    result = CliRunner().invoke(cli, ["--instance-id", INSTANCE, "whoami"])
    _not_loaded(remembered, result)


def test_a_workspace_endpoint_never_receives_a_remembered_credential(
    remembered: list[dict[str, Any]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cruxible_client.authoring.workspace import write_workspace_config

    project = tmp_path / "project"
    project.mkdir()
    write_workspace_config(project, instance_id=INSTANCE, server_url=OTHER)
    monkeypatch.chdir(project)
    shown = CliRunner().invoke(cli, ["context", "show", "--json"])
    assert json.loads(shown.stdout)["transport_source"] == "workspace"
    remembered.clear()  # context show may probe the host registration
    result = CliRunner().invoke(cli, ["whoami"])
    _not_loaded(remembered, result)


def test_a_settings_file_naming_another_daemon_is_not_loaded(
    remembered: list[dict[str, Any]], tmp_path: Path
) -> None:
    settings = tmp_path / "alice" / "cruxible.env"
    settings.write_text(settings.read_text().replace(URL, OTHER))
    result = CliRunner().invoke(cli, ["whoami"])
    assert remembered == [{"url": URL, "token": None, "principal": None}]
    assert "acting as no principal" in result.stderr


# -- F-002: no init custody directory lands in a workspace or the state root -----


@pytest.mark.parametrize("flag", ["--key-dir", "--reviewer-key-dir", "--recovery-key-dir"])
@pytest.mark.parametrize("spelling", ["direct", "symlink", "cased"])
def test_every_init_custody_directory_is_refused_inside_the_state_root(
    daemon: Path, flag: str, spelling: str
) -> None:
    state_root = daemon / "server-state"
    state_root.mkdir(exist_ok=True)
    target = state_root / "keys"
    if spelling == "symlink":
        link = daemon / "innocent-looking"
        link.symlink_to(state_root, target_is_directory=True)
        target = link / "keys"
    elif spelling == "cased":
        target = daemon / "SERVER-STATE" / "keys"
    args = ["init", "--principal-id", "owner", flag, str(target)]

    result = _run(*args)

    assert result.exit_code == 2, result.output
    assert "keys stay outside every workspace and the daemon state root" in result.output
    assert f"cruxible init {flag} DIR" in result.output
    # Refused before a host is allocated or any key is generated.
    assert load_cli_context().instance_id is None
    assert not list(state_root.rglob("*.ed25519"))


def test_an_init_custody_directory_is_refused_inside_the_workspace(
    daemon: Path,
) -> None:
    import subprocess

    project = daemon / "project"
    project.mkdir()
    subprocess.run(["git", "init", "-q", str(project)], check=True)

    result = _run(
        "init",
        "--principal-id",
        "owner",
        "--workspace",
        str(project),
        "--recovery-key-dir",
        str(project / "recovery-keys"),
    )

    assert result.exit_code == 2, result.output
    assert f"lies inside {project.resolve()}" in result.output
    assert not list(project.rglob("*.ed25519"))


def test_a_bare_init_owner_attests_a_claim_with_no_extra_variables(
    daemon: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The advertised workflow: init, then act as the remembered owner, signing locally.

    The settings file names the owner's key as CRUXIBLE_PRINCIPAL_KEY, the one
    variable the Claim attestation signer reads, so nothing else is set.
    """

    from cruxible_core.governance.keys import GeneratedKeyMaterial
    from tests.core_support import _knowledge_loop_support as seeding

    made = _run("init", "--principal-id", "owner", "--reviewer-key-dir", str(daemon / "rev"))
    assert made.exit_code == 0, made.output
    instance_id = load_cli_context().instance_id
    assert instance_id is not None
    instance = get_playbill_manager().get(instance_id)

    def material(principal_id: str, directory: Path) -> GeneratedKeyMaterial:
        return GeneratedKeyMaterial(
            principal=instance._recovered.head.principals.require_active(principal_id),  # noqa: SLF001
            private_key_path=directory / f"{principal_id}.ed25519",
            public_key_path=directory / f"{principal_id}.ed25519.pub",
        )

    # Seed a Claim the fixture way, approving with the reviewer init created.
    from tests.test_authoring import test_authoring_preflight as preflight

    reviewer = material("reviewer", daemon / "rev")
    for module in (seeding, preflight):
        monkeypatch.setattr(module, "client_material", lambda *_args, **_kwargs: reviewer)
    owner_dir = daemon / "config" / "cruxible" / "keys" / instance_id / "owner"
    seeding.seed_claims_into(instance, material("owner", owner_dir))
    with instance.bind_accepted_projection(instance.accepted_coordinate()) as projection:
        (claim,) = projection.typed.connection.execute(
            "SELECT identity FROM claims ORDER BY identity LIMIT 1"
        ).fetchone()

    result = _run("claim", "attest", str(claim).removeprefix("Claim:"), "--support", "--json")

    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout[result.stdout.index("{") :])
    assert payload["tag"] == "playbill-claim-attestation-append-result-v1"
    assert len(instance.claim_attestation_evidence_store().events()) == 1


def _init_awaiting_reviewer(daemon: Path) -> tuple[str, str]:
    """An instance whose base kit awaits the reviewer: (proposal ID, init's stdout)."""

    made = _run(
        "init",
        "--principal-id",
        "owner",
        "--reviewer-key-dir",
        str(daemon / "rev"),
        "--require-independent-approval",
    )
    assert made.exit_code == 0, made.output
    (line,) = [item for item in made.stdout.splitlines() if item.startswith("Base kit: ")]
    proposal = line.split("proposal ", 1)[1].split(" ", 1)[0]
    # The printed approve form names the reviewer init created, and no key.
    assert f"(cruxible proposal approve {proposal} --signer-id reviewer, " in line
    return proposal, made.stdout


def test_a_process_naming_the_reviewer_signs_with_the_reviewers_remembered_key(
    daemon: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """sec N2, coldcli-01: `CRUXIBLE_PRINCIPAL_ID=reviewer cruxible proposal approve ID --yes`
    found no key, because a process naming its principal loaded nothing."""

    proposal, _ = _init_awaiting_reviewer(daemon)
    monkeypatch.setenv("CRUXIBLE_PRINCIPAL_ID", "reviewer")

    result = _run("proposal", "approve", proposal, "--yes")

    assert result.exit_code == 0, result.output
    key = daemon / "rev" / "reviewer.ed25519"
    settings = daemon / "rev" / "cruxible.env"
    assert f"Signing key for reviewer: {key} (from remembered settings {settings})" in result.stderr
    assert _whoami()["actor_id"] == "reviewer"
    shown = json.loads(_run("context", "show", "--json").stdout)
    assert shown["principal_source"] == "environment"


def test_the_printed_signer_form_signs_with_that_signers_key_never_the_owners(
    daemon: Path,
) -> None:
    """sec N3: `--signer-id reviewer` from the owner's shell signed with the owner's key
    "for reviewer" and died in SigningKeyError with no repair."""

    proposal, _ = _init_awaiting_reviewer(daemon)
    assert _whoami()["actor_id"] == "owner"

    # A signer whose key is nowhere here is refused with the repair, before any signing.
    missing = _run("proposal", "approve", proposal, "--signer-id", "ghost", "--yes")
    assert missing.exit_code == 2, missing.output
    assert "no signing key for principal ghost here" in missing.output
    assert "cruxible context use --principal ghost" in missing.output
    assert "--key FILE" in missing.output
    assert "SigningKeyError" not in missing.output and "owner.ed25519" not in missing.output

    result = _run("proposal", "approve", proposal, "--signer-id", "reviewer", "--yes")

    assert result.exit_code == 0, result.output
    key = daemon / "rev" / "reviewer.ed25519"
    settings = daemon / "rev" / "cruxible.env"
    assert f"Signing key for reviewer: {key} (from remembered settings {settings})" in result.stderr


def test_a_key_the_cli_loaded_for_the_named_actor_is_never_another_signers(
    daemon: Path,
) -> None:
    """Review F-001: `--principal-id owner ... --signer-id reviewer` with no principal
    variables. The CLI loaded the owner's key for the named actor and exported it
    without its principal, so the lookup took it as an unnamed key for the reviewer."""

    proposal, _ = _init_awaiting_reviewer(daemon)

    result = _run(
        "--principal-id", "owner", "proposal", "approve", proposal, "--signer-id", "reviewer",
        "--yes",
    )  # fmt: skip

    assert result.exit_code == 0, result.output
    key = daemon / "rev" / "reviewer.ed25519"
    settings = daemon / "rev" / "cruxible.env"
    assert f"Signing key for reviewer: {key} (from remembered settings {settings})" in result.stderr
    # The named actor is still the actor.
    assert _whoami("--principal-id", "owner")["actor_id"] == "owner"


def test_a_named_principals_token_is_never_read_from_the_settings_a_second_time(
    daemon: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review F-012: the CLI took the key from the lookup's verified read of the
    settings file and read the file again for the token. It now uses the token the
    lookup returned with the key, so it supplies a credential only from that record."""

    import os

    from cruxible_client.authoring.principal_settings import PrincipalKey
    from cruxible_core.cli import main

    _init_awaiting_reviewer(daemon)
    key = daemon / "rev" / "reviewer.ed25519"
    monkeypatch.setattr(
        main,
        "principal_key",
        lambda *_args, **_kwargs: PrincipalKey(
            "reviewer",
            key,
            "remembered_settings",
            settings_path=daemon / "rev" / "cruxible.env",
            token="tok-verified",
        ),
    )
    monkeypatch.setattr(
        main,
        "read_principal_settings",
        lambda path: pytest.fail(f"the settings file {path} was read a second time"),
    )
    seen: dict[str, str | None] = {}
    get_client = _common._get_client

    def recording() -> CruxibleClient:
        seen["token"] = os.environ.get("CRUXIBLE_SERVER_BEARER_TOKEN")
        seen["key"] = os.environ.get("CRUXIBLE_PRINCIPAL_KEY")
        return get_client()

    monkeypatch.setattr(_common, "_get_client", recording)

    result = _run("--principal-id", "reviewer", "whoami", "--json")

    assert result.exit_code == 0, result.output
    assert seen == {"token": "tok-verified", "key": str(key)}
    assert "CRUXIBLE_SERVER_BEARER_TOKEN" not in os.environ


def test_cosign_setup_on_an_existing_owner_only_instance(
    daemon: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review F-017: after an owner-only init (what MCP `cruxible_init` makes),
    `cruxible init --reviewer-key-dir ...` answers already initialized and adds no
    reviewer. The step the docs and MCP instructions name instead: add the reviewer,
    then submit the approval policy; the reviewer is added first, while the owner can
    still land it alone."""

    assert _run("init", "--principal-id", "owner").exit_code == 0
    instance_id = load_cli_context().instance_id
    assert instance_id is not None
    owner_key = daemon / "config" / "cruxible" / "keys" / instance_id / "owner" / "owner.ed25519"
    again = _run("init", "--reviewer-key-dir", str(daemon / "rev2"))
    assert again.exit_code != 0 and not (daemon / "rev2").exists(), again.output

    added = _run(
        "principal", "add", "reviewer", "--key-dir", str(daemon / "rev"),
        "--signer-key", str(owner_key), "--yes",
    )  # fmt: skip
    assert added.exit_code == 0, added.output
    from cruxible_client.authoring.examples import authoring_example

    policy_def = authoring_example("approval-policy").model_dump(mode="json")
    assert policy_def["approval_policy"]["mode"] == "independent_approval_required"
    policy = daemon / "policy.json"
    policy.write_text(
        json.dumps({"because": "Require independent approval.", "definitions": [policy_def]})
    )
    submitted = _run("write", str(policy))
    assert submitted.exit_code == 0, submitted.output
    shown = _run("orient", "--section", "policies", "--json")
    assert "independent_approval_required" in shown.stdout, shown.output

    # The reviewer added this way cosigns by name, from its remembered settings.
    monkeypatch.setenv("CRUXIBLE_PRINCIPAL_ID", "reviewer")
    assert _whoami()["actor_id"] == "reviewer"
    assert load_cli_context().principals[principal_binding(URL, instance_id)].settings[
        "reviewer"
    ] == str((daemon / "rev" / "cruxible.env").resolve())


# -- one-command bootstrap: --require-independent-approval alone makes the reviewer --


def test_independent_approval_alone_puts_the_reviewer_beside_the_owner(daemon: Path) -> None:
    """`init --require-independent-approval` needs no --reviewer-key-dir: the reviewer's
    custody defaults to the owner's sibling per-user config path, and init prints how to
    act as it."""

    result = _run("init", "--principal-id", "owner", "--require-independent-approval")

    assert result.exit_code == 0, result.output
    instance_id = load_cli_context().instance_id
    assert instance_id is not None
    keys = daemon / "config" / "cruxible" / "keys" / instance_id
    reviewer_dir = keys / "reviewer"
    settings = reviewer_dir / "cruxible.env"
    assert (keys / "owner" / "owner.ed25519").is_file()
    assert (reviewer_dir / "reviewer.ed25519").is_file()
    assert "export CRUXIBLE_PRINCIPAL_ID=reviewer" in settings.read_text()
    assert "Approval policy: independent_approval_required" in result.stdout
    assert (
        f"Reviewer: reviewer, private key {reviewer_dir / 'reviewer.ed25519'} "
        f"(cruxible context use --principal reviewer; another process: "
        f"CRUXIBLE_ENV_FILE={settings})"
    ) in result.stdout
    (kit_line,) = [line for line in result.stdout.splitlines() if line.startswith("Base kit: ")]
    assert "--signer-id reviewer" in kit_line
    remembered = load_cli_context().principals[principal_binding(URL, instance_id)]
    assert remembered.active == "owner"
    assert remembered.settings["reviewer"] == str(settings.resolve())

    # The printed forms act as the reviewer, and the reviewer can land the base kit.
    proposal = kit_line.split("proposal ", 1)[1].split(" ", 1)[0]
    by_env_file = CliRunner().invoke(
        cli, ["--server-url", URL, "whoami", "--json"], env={"CRUXIBLE_ENV_FILE": str(settings)}
    )
    assert by_env_file.exit_code == 0, by_env_file.output
    assert json.loads(by_env_file.stdout)["actor_id"] == "reviewer"
    assert _run("context", "use", "--principal", "reviewer").exit_code == 0
    assert _whoami()["actor_id"] == "reviewer"
    approved = _run("proposal", "approve", proposal, "--yes")
    assert approved.exit_code == 0, approved.output


def test_independent_approval_alone_reports_the_reviewer_in_json(daemon: Path) -> None:
    result = _run("init", "--principal-id", "owner", "--require-independent-approval", "--json")

    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout[result.stdout.index("{") :])
    instance_id = payload["instance_id"]
    reviewer_dir = daemon / "config" / "cruxible" / "keys" / instance_id / "reviewer"
    assert payload["approval_policy_mode"] == "independent_approval_required"
    assert payload["reviewer_principal_id"] == "reviewer"
    assert payload["reviewer_private_key_path"] == str(reviewer_dir / "reviewer.ed25519")
    assert payload["reviewer_settings_path"] == str(reviewer_dir / "cruxible.env")
    assert payload["owner_settings_path"] == str(reviewer_dir.parent / "owner" / "cruxible.env")


def test_an_owner_only_init_reports_no_reviewer(daemon: Path) -> None:
    result = _run("init", "--principal-id", "owner", "--json")

    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout[result.stdout.index("{") :])
    assert "reviewer_principal_id" not in payload
    assert not (
        daemon / "config" / "cruxible" / "keys" / payload["instance_id"] / "reviewer"
    ).exists()


def test_an_explicit_reviewer_key_dir_still_wins_over_the_default(daemon: Path) -> None:
    proposal, stdout = _init_awaiting_reviewer(daemon)

    instance_id = load_cli_context().instance_id
    assert instance_id is not None
    assert (daemon / "rev" / "reviewer.ed25519").is_file()
    assert not (daemon / "config" / "cruxible" / "keys" / instance_id / "reviewer").exists()
    assert f"CRUXIBLE_ENV_FILE={daemon / 'rev' / 'cruxible.env'}" in stdout
    assert proposal


def test_the_default_reviewer_key_dir_is_refused_inside_the_state_root(
    daemon: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The default reviewer directory passes the custody check every explicit one does."""

    state_root = daemon / "server-state"
    state_root.mkdir(exist_ok=True)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(state_root / "config"))

    result = _run(
        "init",
        "--principal-id",
        "owner",
        "--key-dir",
        str(daemon / "owner-keys"),
        "--require-independent-approval",
    )

    assert result.exit_code == 2, result.output
    assert "the reviewer key directory lies inside" in result.output
    assert "cruxible init --reviewer-key-dir DIR" in result.output
    assert not list(state_root.rglob("*.ed25519"))
    assert not list((daemon / "owner-keys").rglob("*.ed25519"))


@pytest.mark.parametrize(
    "flags", [("--require-independent-approval",), ("--reviewer-key-dir", "rev")]
)
def test_an_owner_named_reviewer_is_refused_when_init_makes_the_reviewer(
    daemon: Path, flags: tuple[str, ...]
) -> None:
    result = _run("init", "--principal-id", "reviewer", *flags)

    assert result.exit_code == 2, result.output
    assert "the owner principal ID 'reviewer' is the ID init gives" in result.output
    assert "Repair: pass another --principal-id" in result.output
    assert load_cli_context().instance_id is None
    assert not list(daemon.rglob("*.ed25519"))


def test_an_os_username_reviewer_is_refused_when_init_makes_the_reviewer(
    daemon: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The defaulted owner ID is checked too, once init resolves it."""

    monkeypatch.setattr(playbill.getpass, "getuser", lambda: "Reviewer")

    result = _run("init", "--require-independent-approval")

    assert result.exit_code == 2, result.output
    assert "the owner principal ID 'reviewer' is the ID init gives" in result.output
    assert load_cli_context().instance_id is None
    assert not list(daemon.rglob("*.ed25519"))
