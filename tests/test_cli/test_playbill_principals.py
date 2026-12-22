"""Owner-governed principal onboarding never exports private key custody."""

from __future__ import annotations

import json
import stat
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from click.testing import CliRunner

from cruxible_client import contracts
from cruxible_client.contracts.types import PrincipalRecord
from cruxible_core.cli.main import cli

COORDINATE = contracts.AcceptedCoordinate(
    git_oid="1" * 64,
    semantic_root="sha256:" + "2" * 64,
    generation_root="sha256:" + "3" * 64,
    compiler_digest="sha256:" + "4" * 64,
)


def test_signer_without_a_caller_names_the_real_global_selector(tmp_path: Path) -> None:
    from cruxible_client.contracts.errors import SigningKeyError
    from cruxible_core.cli.commands.playbill import _preflight_principal_signer_key

    with pytest.raises(SigningKeyError) as error:
        _preflight_principal_signer_key(
            existing=(), signer_id=None, private_key_path=tmp_path / "unused"
        )
    help_text = CliRunner().invoke(cli, ["--help"]).output
    for selector in ("--principal-id", "CRUXIBLE_PRINCIPAL_ID"):
        assert selector in str(error.value) and selector in help_text


def test_cli_principal_add_keeps_private_key_client_side_and_proposes_public_record(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.chdir(workspace)
    monkeypatch.setenv("CRUXIBLE_WORKSPACE", str(workspace))
    custody = tmp_path / "reviewer-custody"
    submitted: list[dict[str, Any]] = []

    class StubClient:
        def orient(self, instance_id: str, **values: Any) -> Any:
            assert instance_id == "inst_principals" and values["section"] == "principals"
            return SimpleNamespace(principals=(), truncated=False, next_cursor=None)

        def propose_principal_change(
            self,
            instance_id: str,
            *,
            principal: dict[str, Any],
            proposal_name: str,
            **_: object,
        ) -> contracts.ProposalInspection:
            assert (instance_id, proposal_name) == ("inst_principals", "add-reviewer")
            submitted.append(principal)
            return contracts.ProposalInspection(
                proposal={"proposal_id": "sha256:" + "5" * 64},
                accepted_coordinate=COORDINATE,
            )

    monkeypatch.setattr("cruxible_core.cli.commands._common._get_client", lambda: StubClient())
    result = CliRunner().invoke(
        cli,
        [
            "--server-url",
            "https://principals.example.test",
            "--instance-id",
            "inst_principals",
            "principal",
            "add",
            "reviewer",
            "--kind",
            "ordinary",
            "--key-dir",
            str(custody),
            "--name",
            "Add Reviewer",
            "--json",
        ],
    )

    assert result.exit_code == 0, result.output
    assert submitted[0]["principal_id"] == "reviewer"
    assert submitted[0]["kind"] == "ordinary"
    assert "private" not in json.dumps(submitted[0])
    assert "PRIVATE KEY" not in result.output
    private_key = custody / "reviewer.ed25519"
    assert private_key.is_file()
    assert stat.S_IMODE(private_key.stat().st_mode) == 0o600
    assert (custody / "reviewer.ed25519.pub").is_file()
    assert result.stderr == ""


def test_cli_principal_add_rejects_existing_identity_before_generating_keys(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.chdir(workspace)
    monkeypatch.setenv("CRUXIBLE_WORKSPACE", str(workspace))
    custody = tmp_path / "reviewer-custody"

    class StubClient:
        def orient(self, instance_id: str, **values: Any) -> Any:
            assert values["section"] == "principals"
            reviewer = PrincipalRecord(
                principal_id="reviewer", public_key="ab" * 32, kind="ordinary"
            )
            return SimpleNamespace(principals=(reviewer,), truncated=False, next_cursor=None)

    monkeypatch.setattr("cruxible_core.cli.commands._common._get_client", lambda: StubClient())
    result = CliRunner().invoke(
        cli,
        [
            "--server-url",
            "https://principals.example.test",
            "--instance-id",
            "inst_principals",
            "principal",
            "add",
            "reviewer",
            "--kind",
            "ordinary",
            "--key-dir",
            str(custody),
            "--name",
            "duplicate",
        ],
    )

    assert result.exit_code != 0
    assert "already exists" in result.output
    assert not custody.exists()


def test_cli_principal_add_refuses_daemon_kind() -> None:
    result = CliRunner().invoke(
        cli,
        [
            "principal",
            "add",
            "bad",
            "--kind",
            "daemon",
            "--key-dir",
            "/outside/workspace",
            "--name",
            "bad",
        ],
    )

    assert result.exit_code != 0
    assert "'daemon' is not one of 'ordinary', 'recovery'" in result.output


def test_rotate_and_recover_help_say_the_acting_principal_decides() -> None:
    """Both propose the same key change; the law records it by who is acting."""

    from cruxible_core.cli.main import CLI_COMMANDS

    registry = CLI_COMMANDS["principal"].commands
    assert registry is not None
    assert "rotation when that principal acts" in registry["rotate"].help
    assert "active recovery principal" in registry["recover"].help
    runner = CliRunner()
    for command in ("rotate", "recover"):
        result = runner.invoke(cli, ["principal", command, "--help"], terminal_width=200)
        assert result.exit_code == 0, result.output
        text = " ".join(result.output.split())
        assert "when you are PRINCIPAL_ID" in text and "a rotation" in text
        assert "a recovery" in text and "active recovery principal" in text


def test_the_global_principal_id_reaches_the_client_and_whoami_says_it_is_a_claim(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("CRUXIBLE_CLI_CONTEXT_PATH", str(tmp_path / "context.json"))
    monkeypatch.delenv("CRUXIBLE_PRINCIPAL_ID", raising=False)
    constructed: list[dict[str, Any]] = []

    class StubClient:
        def __init__(self, **kwargs: Any) -> None:
            constructed.append(kwargs)

        def whoami(self, instance_id: str) -> contracts.WhoAmI:
            return contracts.WhoAmI(
                actor_id="alice",
                credential_label=None,
                actor_id_source="principal_claim",
                authenticated=False,
                credential_permission_mode="admin",
                principal_registration_status="active",
                active_principal_ids=["alice"],
                coordinate=COORDINATE,
                can_author=True,
                authoring_refusal=None,
            )

    monkeypatch.setattr("cruxible_core.cli.commands._common.CruxibleClient", StubClient)
    monkeypatch.setattr(
        "cruxible_core.cli.commands._common.client_compatibility.check_daemon_compatibility",
        lambda _client: None,
    )

    result = CliRunner().invoke(
        cli,
        [
            "--server-socket",
            str(tmp_path / "d.sock"),
            "--instance-id",
            "inst_principals",
            "--principal-id",
            "alice",
            "whoami",
        ],
    )

    assert result.exit_code == 0, result.output
    assert constructed[0]["principal_id"] == "alice"
    assert "configured principal ID (CRUXIBLE_PRINCIPAL_ID)" in result.output
    assert "Identity is a claim, not authentication" in result.output
    assert "Can author: yes" in result.output


def test_principal_rotate_writes_the_settings_file_beside_the_new_key(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """S5: rotate leaves a loadable settings file for the new key, token carried over."""

    from cruxible_client.authoring.principal_settings import read_principal_settings
    from cruxible_core.cli.context import (
        CliContextState,
        principal_binding,
        save_cli_context,
    )
    from cruxible_core.cli.principal_settings import write_principal_settings

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.chdir(workspace)
    monkeypatch.setenv("CRUXIBLE_WORKSPACE", str(workspace))
    monkeypatch.setenv("CRUXIBLE_CLI_CONTEXT_PATH", str(tmp_path / "context.json"))
    url, instance = "https://principals.example.test", "inst_principals"
    old_dir, new_dir = tmp_path / "old-custody", tmp_path / "new-custody"
    old_dir.mkdir()
    old = write_principal_settings(
        old_dir,
        ctx_obj={"server_url": url},
        instance_id=instance,
        principal_id="reviewer",
        private_key_path=old_dir / "reviewer.ed25519",
        token="tok-carried",
        written_by="cruxible principal add",
    )
    save_cli_context(
        CliContextState(server_url=url).remember_principal(
            principal_binding(url, instance), "reviewer", old, activate=False
        )
    )
    record = PrincipalRecord(principal_id="reviewer", public_key="a" * 64, kind="ordinary")

    class StubClient:
        def orient(self, instance_id: str, **values: Any) -> Any:
            return SimpleNamespace(principals=(record,), truncated=False, next_cursor=None)

        def propose_principal_change(self, instance_id: str, **_: object) -> Any:
            return contracts.ProposalInspection(
                proposal={"proposal_id": "sha256:" + "5" * 64},
                accepted_coordinate=COORDINATE,
            )

    monkeypatch.setattr("cruxible_core.cli.commands._common._get_client", lambda: StubClient())
    result = CliRunner().invoke(
        cli,
        [
            "--server-url",
            url,
            "--instance-id",
            instance,
            "principal",
            "rotate",
            "reviewer",
            "--key-dir",
            str(new_dir),
            "--name",
            "Rotate Reviewer",
            "--json",
        ],
    )

    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    written = read_principal_settings(Path(payload["settings_path"]))
    assert written.path == new_dir.resolve() / "cruxible.env"
    assert written.private_key_path == str((new_dir / "reviewer.ed25519").resolve())
    assert (written.principal_id, written.instance_id, written.token) == (
        "reviewer",
        instance,
        "tok-carried",
    )
    assert stat.S_IMODE(written.path.stat().st_mode) == 0o600
    # The old file stays the one the CLI acts with until the change is active.
    assert read_principal_settings(old).private_key_path.endswith("old-custody/reviewer.ed25519")
    assert "tok-carried" not in result.output


def _proposal_review_for_principal(
    proposal_id: str,
    principal: dict[str, Any],
) -> contracts.ProposalReview:
    return contracts.ProposalReview(
        proposal_id=proposal_id,
        candidate={"candidate_digest": "sha256:" + "6" * 64},
        candidate_digest="sha256:" + "6" * 64,
        parent_semantic_root=COORDINATE.semantic_root,
        settlement_base=COORDINATE,
        base_oid=COORDINATE.git_oid,
        complete_members=[],
        members=[
            contracts.ReviewedMember(
                path=f"principals/{principal['principal_id']}.json",
                artifact_kind="principal",
                disposition="add",
                closure_role="authored",
                predecessor_artifact_digest=None,
                candidate_artifact_digest="sha256:" + "7" * 64,
                base_semantic_artifact=None,
                candidate_semantic_artifact=dict(principal),
                semantic_delta=[],
                law_identifier="principal-lifecycle",
                law_digest="sha256:" + "8" * 64,
                law_evidence={},
                dependency_proof_refs=[],
            )
        ],
        governance={},
        provenance={},
        attestation_coverage={},
        documents=[],
        redactions=[],
    )


def test_concurrent_principal_add_preserves_single_valid_keypair(tmp_path: Path) -> None:
    """Two concurrent principal-add calls serialize custody and reconcile the single keypair."""

    import threading

    from cruxible_core.cli.commands import playbill
    from cruxible_core.governance.keys import (
        public_key_hex_from_private_file,
        raw_public_key_hex_from_openssh,
    )

    custody = tmp_path / "concurrent-custody"
    first_in_propose = threading.Event()
    release_first = threading.Event()
    state_lock = threading.Lock()
    propose_calls: list[dict[str, Any]] = []
    proposal_id = "sha256:" + "9" * 64

    class ThreadSafeStubClient:
        def propose_principal_change(
            self,
            instance_id: str,
            *,
            principal: dict[str, Any],
            proposal_name: str,
            **_: object,
        ) -> contracts.ProposalInspection:
            assert (instance_id, proposal_name) == ("inst_race", "add-reviewer")
            with state_lock:
                propose_calls.append(dict(principal))
            first_in_propose.set()
            assert release_first.wait(timeout=5.0)
            return contracts.ProposalInspection(
                proposal={
                    "admission": {
                        "proposal_id": proposal_id,
                        "target_ref": "refs/proposals/owner/add-reviewer",
                        "actor_id": "owner",
                        "admitted_at": "2026-08-12T15:00:00Z",
                    },
                    "evaluation": {
                        "verdict": "candidate",
                        "candidate_digest": "sha256:" + "6" * 64,
                    },
                    "candidate": {"candidate_digest": "sha256:" + "6" * 64},
                },
                accepted_coordinate=COORDINATE,
            )

        def list_proposals(
            self,
            instance_id: str,
            *,
            status: str | None = None,
            cursor: str | None = None,
        ) -> contracts.ProposalList:
            assert instance_id == "inst_race" and cursor is None
            with state_lock:
                entries = (
                    [
                        contracts.ProposalListEntry(
                            proposal_id=proposal_id,
                            actor_id="owner",
                            target_ref="refs/proposals/owner/add-reviewer",
                            admitted_at="2026-08-12T15:00:00Z",
                            verdict="candidate",
                            candidate_digest="sha256:" + "6" * 64,
                            status="open",
                        )
                    ]
                    if status == "open" and propose_calls
                    else []
                )
            return contracts.ProposalList(
                coordinate=COORDINATE,
                status_filter="open" if status == "open" else "awaiting_readmit",
                entries=entries,
            )

        def review_proposal(
            self,
            instance_id: str,
            target_id: str,
            **_: object,
        ) -> contracts.ProposalReview:
            assert instance_id == "inst_race" and target_id == proposal_id
            with state_lock:
                return _proposal_review_for_principal(proposal_id, propose_calls[0])

    client = ThreadSafeStubClient()
    results: list[tuple[Any, contracts.ProposalInspection]] = []
    errors: list[BaseException] = []
    second_started = threading.Event()
    second_finished_before_release = threading.Event()

    def run_worker(is_second: bool) -> None:
        try:
            if is_second:
                assert first_in_propose.wait(timeout=5.0)
                second_started.set()
            outcome = playbill._principal_add_locked_custody_and_proposal(
                client,  # type: ignore[arg-type]
                "inst_race",
                custody=custody,
                custody_existed=False,
                principal_id="reviewer",
                principal_kind="ordinary",
                forbidden=(),
                ref_name="add-reviewer",
                dry_run=None,
                at=None,
            )
            if is_second and not release_first.is_set():
                second_finished_before_release.set()
            with state_lock:
                results.append(outcome)
        except BaseException as exc:
            with state_lock:
                errors.append(exc)

    t1 = threading.Thread(target=run_worker, args=(False,))
    t2 = threading.Thread(target=run_worker, args=(True,))
    t1.start()
    t2.start()
    assert second_started.wait(timeout=5.0)
    # Give thread 2 time to hit flock while thread 1 holds the custody lock.
    t2.join(timeout=0.1)
    assert t2.is_alive()
    assert not second_finished_before_release.is_set()
    release_first.set()
    t1.join(timeout=5.0)
    t2.join(timeout=5.0)

    assert not errors, errors
    assert len(results) == 2
    assert len(propose_calls) == 1
    assert results[0][0].principal.public_key == results[1][0].principal.public_key
    assert playbill._admitted_proposal_id(results[0][1]) == proposal_id
    assert playbill._admitted_proposal_id(results[1][1]) == proposal_id

    private_path = custody / "reviewer.ed25519"
    public_path = custody / "reviewer.ed25519.pub"
    assert private_path.is_file() and public_path.is_file()
    assert stat.S_IMODE(private_path.stat().st_mode) == 0o600
    assert public_key_hex_from_private_file(private_path) == propose_calls[0]["public_key"]
    assert (
        raw_public_key_hex_from_openssh(public_path.read_bytes())
        == (propose_calls[0]["public_key"])
    )


def test_concurrent_principal_add_recovers_after_first_definite_non_admission(
    tmp_path: Path,
) -> None:
    """Waiter on custody lock re-verifies inode if winner cleans up an empty new directory."""

    import threading

    from cruxible_client.errors import DataValidationError
    from cruxible_core.cli.commands import playbill
    from cruxible_core.governance.keys import public_key_hex_from_private_file

    custody = tmp_path / "cleanup-race-custody"
    first_in_propose = threading.Event()
    release_first = threading.Event()
    state_lock = threading.Lock()
    attempts = 0
    accepted_keys: list[str] = []

    class FirstFailsSecondSucceedsClient:
        def propose_principal_change(
            self,
            instance_id: str,
            *,
            principal: dict[str, Any],
            proposal_name: str,
            **_: object,
        ) -> contracts.ProposalInspection:
            nonlocal attempts
            with state_lock:
                attempts += 1
                current = attempts
            if current == 1:
                first_in_propose.set()
                assert release_first.wait(timeout=5.0)
                raise DataValidationError("simulated definite refusal")
            with state_lock:
                accepted_keys.append(str(principal["public_key"]))
            return contracts.ProposalInspection(
                proposal={"admission": {"proposal_id": "sha256:" + "a" * 64}},
                accepted_coordinate=COORDINATE,
            )

    client = FirstFailsSecondSucceedsClient()
    outcomes: dict[str, Any] = {}
    second_started = threading.Event()

    def first_worker() -> None:
        try:
            playbill._principal_add_locked_custody_and_proposal(
                client,  # type: ignore[arg-type]
                "inst_race",
                custody=custody,
                custody_existed=False,
                principal_id="reviewer",
                principal_kind="ordinary",
                forbidden=(),
                ref_name="add-reviewer",
                dry_run=None,
                at=None,
            )
        except DataValidationError as exc:
            outcomes["first_error"] = exc

    def second_worker() -> None:
        assert first_in_propose.wait(timeout=5.0)
        second_started.set()
        outcomes["second"] = playbill._principal_add_locked_custody_and_proposal(
            client,  # type: ignore[arg-type]
            "inst_race",
            custody=custody,
            custody_existed=False,
            principal_id="reviewer",
            principal_kind="ordinary",
            forbidden=(),
            ref_name="add-reviewer",
            dry_run=None,
            at=None,
        )

    t1 = threading.Thread(target=first_worker)
    t2 = threading.Thread(target=second_worker)
    t1.start()
    t2.start()
    assert second_started.wait(timeout=5.0)
    t2.join(timeout=0.1)
    assert t2.is_alive()
    release_first.set()
    t1.join(timeout=5.0)
    t2.join(timeout=5.0)

    assert isinstance(outcomes.get("first_error"), DataValidationError)
    material, _proposed = outcomes["second"]
    assert len(accepted_keys) == 1
    assert material.principal.public_key == accepted_keys[0]
    assert public_key_hex_from_private_file(custody / "reviewer.ed25519") == accepted_keys[0]


def test_principal_add_pending_marker_refuses_symlinks_and_replaces_atomically(
    tmp_path: Path,
) -> None:
    """Pending marker refuses symlinks on read/write and publishes via atomic replacement."""

    import os

    from cruxible_client.contracts.errors import SigningKeyError
    from cruxible_core.cli.commands import playbill

    custody = tmp_path / "marker-custody"
    custody.mkdir(mode=0o700)
    os.chmod(custody, 0o700)

    victim = tmp_path / "victim.txt"
    victim.write_text("do-not-truncate", encoding="utf-8")
    marker = playbill._principal_add_pending_marker(custody, "reviewer")
    marker.symlink_to(victim)

    # Writing refuses symlink and never follows/truncates target.
    with pytest.raises(SigningKeyError, match="symbolic link"):
        playbill._write_principal_add_pending_marker(
            custody,
            instance_id="inst_1",
            principal_id="reviewer",
            kind="ordinary",
            public_key="a" * 64,
        )
    assert victim.read_text(encoding="utf-8") == "do-not-truncate"
    assert marker.is_symlink()

    # Reading refuses symlink even if target contains matching marker JSON.
    forged = tmp_path / "forged.json"
    forged.write_text(
        json.dumps(
            {
                "instance_id": "inst_1",
                "principal_id": "reviewer",
                "kind": "ordinary",
                "public_key": "a" * 64,
            }
        ),
        encoding="utf-8",
    )
    marker.unlink()
    marker.symlink_to(forged)
    assert not playbill._matches_principal_add_pending_marker(
        custody,
        instance_id="inst_1",
        principal_id="reviewer",
        kind="ordinary",
        public_key="a" * 64,
    )
    marker.unlink()

    # Symlinked parent custody directory is refused on write and never followed on read.
    link_custody = tmp_path / "link-custody"
    link_custody.symlink_to(custody, target_is_directory=True)
    with pytest.raises(SigningKeyError, match="not a real directory"):
        playbill._write_principal_add_pending_marker(
            link_custody,
            instance_id="inst_1",
            principal_id="reviewer",
            kind="ordinary",
            public_key="a" * 64,
        )

    # Symlinked custody lock file is also refused without touching target.
    lock_path = playbill._principal_add_lock_path(custody, "reviewer")
    lock_path.symlink_to(victim)
    with pytest.raises(SigningKeyError, match="symbolic link"):
        with playbill._principal_add_custody_lock(custody, "reviewer"):
            pass
    assert victim.read_text(encoding="utf-8") == "do-not-truncate"
    lock_path.unlink()

    # Normal write and overwrite publish atomically via temp file + os.replace (new inode).
    playbill._write_principal_add_pending_marker(
        custody,
        instance_id="inst_1",
        principal_id="reviewer",
        kind="ordinary",
        public_key="a" * 64,
    )
    assert marker.is_file() and not marker.is_symlink()
    assert stat.S_IMODE(marker.lstat().st_mode) == 0o600
    assert playbill._matches_principal_add_pending_marker(
        custody,
        instance_id="inst_1",
        principal_id="reviewer",
        kind="ordinary",
        public_key="a" * 64,
    )
    assert not playbill._matches_principal_add_pending_marker(
        link_custody,
        instance_id="inst_1",
        principal_id="reviewer",
        kind="ordinary",
        public_key="a" * 64,
    )
    first_inode = marker.lstat().st_ino

    playbill._write_principal_add_pending_marker(
        custody,
        instance_id="inst_1",
        principal_id="reviewer",
        kind="ordinary",
        public_key="b" * 64,
    )
    second_inode = marker.lstat().st_ino
    assert second_inode != first_inode
    assert stat.S_IMODE(marker.lstat().st_mode) == 0o600
    assert not playbill._matches_principal_add_pending_marker(
        custody,
        instance_id="inst_1",
        principal_id="reviewer",
        kind="ordinary",
        public_key="a" * 64,
    )
    assert playbill._matches_principal_add_pending_marker(
        custody,
        instance_id="inst_1",
        principal_id="reviewer",
        kind="ordinary",
        public_key="b" * 64,
    )
    assert not list(custody.glob(".pending-add-reviewer.tmp-*"))


def test_principal_add_rollback_uses_held_dir_fd_when_custody_directory_is_replaced(
    tmp_path: Path,
) -> None:
    """Finding #1 P1: swapping custody during submit never deletes the new directory's keypair."""

    import os

    from cruxible_client.errors import DataValidationError
    from cruxible_core.cli.commands import playbill
    from cruxible_core.governance.keys import generate_client_principal_key

    custody = tmp_path / "custody"
    moved_aside = tmp_path / "custody-original"
    replacement = tmp_path / "custody-replacement"
    existing_other = generate_client_principal_key(
        replacement,
        principal_id="reviewer",
        kind="ordinary",
        forbidden_roots=(),
    )
    other_priv_bytes = existing_other.private_key_path.read_bytes()
    other_pub_bytes = existing_other.public_key_path.read_bytes()

    class SwapOnProposeClient:
        def propose_principal_change(
            self,
            instance_id: str,
            *,
            principal: dict[str, Any],
            proposal_name: str,
            **_: object,
        ) -> contracts.ProposalInspection:
            # Replace custody directory with a different real directory holding another keypair!
            os.rename(custody, moved_aside)
            os.rename(replacement, custody)
            raise DataValidationError("simulated definite non-admission")

    with pytest.raises(DataValidationError, match="definite non-admission"):
        playbill._principal_add_locked_custody_and_proposal(
            SwapOnProposeClient(),  # type: ignore[arg-type]
            "inst_swap",
            custody=custody,
            custody_existed=False,
            principal_id="reviewer",
            principal_kind="ordinary",
            forbidden=(),
            ref_name="add-reviewer",
            dry_run=None,
            at=None,
        )

    # Replacement directory's keypair must be 100% untouched!
    assert (custody / "reviewer.ed25519").read_bytes() == other_priv_bytes
    assert (custody / "reviewer.ed25519.pub").read_bytes() == other_pub_bytes
    # Generated keypair inside the original (moved-aside) dir_fd must have been cleaned up!
    assert not (moved_aside / "reviewer.ed25519").exists()
    assert not (moved_aside / "reviewer.ed25519.pub").exists()


def test_principal_add_rollback_preserves_in_place_replaced_keypair_in_same_dir(
    tmp_path: Path,
) -> None:
    """Finding #1 P1: if a key file is replaced in-place inside custody, rollback preserves both."""

    import os

    from cruxible_client.errors import DataValidationError
    from cruxible_core.cli.commands import playbill
    from cruxible_core.governance.keys import generate_client_principal_key

    custody = tmp_path / "custody"
    other_dir = tmp_path / "other"
    other = generate_client_principal_key(
        other_dir,
        principal_id="reviewer",
        kind="ordinary",
        forbidden_roots=(),
    )
    other_priv_bytes = other.private_key_path.read_bytes()
    captured_pub_bytes: list[bytes] = []

    class ReplaceInPlaceOnProposeClient:
        def propose_principal_change(
            self,
            instance_id: str,
            *,
            principal: dict[str, Any],
            proposal_name: str,
            **_: object,
        ) -> contracts.ProposalInspection:
            captured_pub_bytes.append((custody / "reviewer.ed25519.pub").read_bytes())
            # Atomically replace reviewer.ed25519 INSIDE THE SAME custody directory
            # with a distinct regular file (new inode).
            os.replace(other.private_key_path, custody / "reviewer.ed25519")
            raise DataValidationError("simulated definite non-admission")

    with pytest.raises(DataValidationError, match="definite non-admission"):
        playbill._principal_add_locked_custody_and_proposal(
            ReplaceInPlaceOnProposeClient(),  # type: ignore[arg-type]
            "inst_replace",
            custody=custody,
            custody_existed=False,
            principal_id="reviewer",
            principal_kind="ordinary",
            forbidden=(),
            ref_name="add-reviewer",
            dry_run=None,
            at=None,
        )

    # Because reviewer.ed25519's file identity changed inside custody, rollback must
    # preserve BOTH files intact instead of deleting either one.
    assert (custody / "reviewer.ed25519").read_bytes() == other_priv_bytes
    assert (custody / "reviewer.ed25519.pub").read_bytes() == captured_pub_bytes[0]


def test_principal_add_rollback_preserves_surviving_file_when_other_file_missing(
    tmp_path: Path,
) -> None:
    """Finding #1 P1: missing created key file during submit preserves the surviving file."""

    from cruxible_client.errors import DataValidationError
    from cruxible_core.cli.commands import playbill

    custody = tmp_path / "custody"
    captured_pub_bytes: list[bytes] = []

    class DeletePrivateOnProposeClient:
        def propose_principal_change(
            self,
            instance_id: str,
            *,
            principal: dict[str, Any],
            proposal_name: str,
            **_: object,
        ) -> contracts.ProposalInspection:
            captured_pub_bytes.append((custody / "reviewer.ed25519.pub").read_bytes())
            # Remove one of the two created key files before non-admission rollback.
            (custody / "reviewer.ed25519").unlink()
            raise DataValidationError("simulated definite non-admission")

    with pytest.raises(DataValidationError, match="definite non-admission"):
        playbill._principal_add_locked_custody_and_proposal(
            DeletePrivateOnProposeClient(),  # type: ignore[arg-type]
            "inst_missing",
            custody=custody,
            custody_existed=False,
            principal_id="reviewer",
            principal_kind="ordinary",
            forbidden=(),
            ref_name="add-reviewer",
            dry_run=None,
            at=None,
        )

    # Missing expected file must fail identity preflight and preserve the surviving file.
    assert (custody / "reviewer.ed25519.pub").read_bytes() == captured_pub_bytes[0]


def test_principal_successor_validates_forbidden_root_before_creating_dir_or_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding #1 P1: rotate/recover validate forbidden roots before creating dir or lock."""

    from cruxible_client.contracts.types import PrincipalRecord
    from cruxible_core.cli.commands import playbill

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    forbidden_key_dir = workspace / "forbidden-keys"

    class StubClient:
        def server_info(self) -> Any:
            return type("Info", (), {"api_version": "1", "server_version": "0.7.0"})()

        def propose_principal_change(self, *args: object, **kwargs: object) -> Any:
            raise AssertionError("must refuse before proposing")

    monkeypatch.setattr(playbill, "_custody_forbidden_roots", lambda: (workspace,))
    monkeypatch.setattr(
        playbill,
        "_server_call",
        lambda fn, **kwargs: fn(StubClient(), "inst_rot"),
    )
    monkeypatch.setattr(
        playbill,
        "principal_records",
        lambda _client, _iid: (
            PrincipalRecord(
                principal_id="reviewer",
                public_key="a" * 64,
                kind="ordinary",
            ),
        ),
    )
    monkeypatch.setattr(playbill, "require_authoring_compatibility", lambda _client: None)

    from cruxible_client.contracts.errors import SigningKeyError

    with pytest.raises(SigningKeyError, match="must remain outside workspaces"):
        playbill._principal_successor(
            target_id="reviewer",
            key_dir=str(forbidden_key_dir),
            proposal_name="rotate-reviewer",
            dry_run=None,
            at=None,
            output_json=False,
            command="cruxible principal rotate",
        )
    assert not forbidden_key_dir.exists()


def test_principal_successor_forbids_external_state_root_and_fifo_before_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding #1 P1: rotate/recover forbid external state root and FIFO key paths pre-lock."""

    import os

    from cruxible_client.contracts.errors import SigningKeyError
    from cruxible_client.contracts.types import PrincipalRecord
    from cruxible_core.cli.commands import playbill

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    external_state_root = tmp_path / "daemon-state-root"
    external_state_root.mkdir()
    forbidden_state_key_dir = external_state_root / "keys"

    class StubClient:
        def server_info(self) -> Any:
            return type("Info", (), {"api_version": "1", "server_version": "0.7.0"})()

        def propose_principal_change(self, *args: object, **kwargs: object) -> Any:
            raise AssertionError("must refuse before proposing")

    monkeypatch.setenv("CRUXIBLE_STATE_ROOT", str(external_state_root))
    monkeypatch.setattr(playbill, "_custody_workspace_root", lambda: workspace)
    monkeypatch.setattr(
        playbill,
        "_server_call",
        lambda fn, **kwargs: fn(StubClient(), "inst_rot"),
    )
    monkeypatch.setattr(
        playbill,
        "principal_records",
        lambda _client, _iid: (
            PrincipalRecord(
                principal_id="reviewer",
                public_key="a" * 64,
                kind="ordinary",
            ),
        ),
    )
    monkeypatch.setattr(playbill, "require_authoring_compatibility", lambda _client: None)

    for cmd in ("cruxible principal rotate", "cruxible principal recover"):
        with pytest.raises(SigningKeyError, match="must remain outside workspaces"):
            playbill._principal_successor(
                target_id="reviewer",
                key_dir=str(forbidden_state_key_dir),
                proposal_name="successor-reviewer",
                dry_run=None,
                at=None,
                output_json=False,
                command=cmd,
            )
    assert not forbidden_state_key_dir.exists()

    # Existing FIFO at either key filename must be rejected BEFORE any lock file is created.
    for filename in ("reviewer.ed25519", "reviewer.ed25519.pub"):
        fifo_dir = tmp_path / f"fifo-{filename}"
        fifo_dir.mkdir(mode=0o700)
        os.chmod(fifo_dir, 0o700)
        os.mkfifo(fifo_dir / filename)
        with pytest.raises(SigningKeyError, match="refusing to overwrite existing key material"):
            playbill._principal_successor(
                target_id="reviewer",
                key_dir=str(fifo_dir),
                proposal_name="rotate-reviewer",
                dry_run=None,
                at=None,
                output_json=False,
                command="cruxible principal rotate",
            )
        assert sorted(p.name for p in fifo_dir.iterdir()) == [filename]

    # Non-absent validation (used by principal add / adopt) also rejects FIFOs pre-lock.
    from cruxible_core.governance.keys import validate_client_principal_key_target

    fifo_add_dir = tmp_path / "fifo-add"
    fifo_add_dir.mkdir(mode=0o700)
    os.chmod(fifo_add_dir, 0o700)
    os.mkfifo(fifo_add_dir / "reviewer.ed25519")
    with pytest.raises(SigningKeyError, match="not a regular file"):
        validate_client_principal_key_target(
            fifo_add_dir,
            principal_id="reviewer",
            kind="ordinary",
            forbidden_roots=playbill._custody_forbidden_roots(),
        )
    assert sorted(p.name for p in fifo_add_dir.iterdir()) == ["reviewer.ed25519"]
