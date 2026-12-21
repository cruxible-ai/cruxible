"""The ledger's publication to a private remote, and how it reports lagging."""

from __future__ import annotations

import subprocess
import time
from pathlib import Path

import pytest

from cruxible_client.contracts.ledger_mirror import (
    LedgerMirrorUrlInvalid,
    validate_mirror_url,
)
from cruxible_core.ledger import git as git_module
from cruxible_core.ledger.git import LEGACY_NOTE_REFS, NOTE_REFS
from cruxible_core.ledger.ledger_mirror import (
    MIRROR_STATE_FILE,
    read_mirror_state,
    write_mirror_state,
)
from cruxible_core.proposals.proposal_notes import proposal_approval_note, proposal_evaluation_note
from cruxible_core.runtime.instance import PlaybillInstance
from cruxible_core.service.authoring.documents import (
    service_activate_playbill_proposal,
    service_submit_playbill_approval,
)
from cruxible_core.service.proposals.proposals import service_withdraw_playbill_proposal
from tests.core_support._support import initialize_local
from tests.test_ledger.test_activation import _sign
from tests.test_proposals.test_proposal_notes import _submit

WITHDRAWN_AT = "2026-08-11T13:00:00.000000Z"


pytestmark = pytest.mark.usefixtures("local_mirror_root")


def _bare_remote(tmp_path: Path, *, object_format: str, name: str = "mirror.git") -> Path:
    """Create the remote in the ledger's own object format.

    Git refuses a push between repositories with different hash algorithms, so
    an operator preparing a mirror creates it with `git init --bare
    --object-format=<the ledger's>`. The refusal is Git's and it is loud; the
    daemon reports it in `next`'s `ledger_mirror` status as `behind`, with that
    exact text.
    """

    path = tmp_path / name
    subprocess.run(
        ["git", "init", "--bare", "-q", f"--object-format={object_format}", str(path)],
        check=True,
    )
    return path


def _remote_refs(remote: Path) -> tuple[str, ...]:
    output = subprocess.run(
        ["git", f"--git-dir={remote}", "for-each-ref", "--format=%(refname)"],
        capture_output=True,
        check=True,
    ).stdout.decode()
    return tuple(line for line in output.splitlines() if line)


def _mirrored(tmp_path: Path) -> tuple[PlaybillInstance, Path]:
    instance, owner = initialize_local(tmp_path)
    remote = _bare_remote(tmp_path, object_format=instance.descriptor.git_object_format)
    state = instance.set_ledger_mirror(str(remote))
    assert state is not None and state.status == "current", state
    instance._owner_material = owner  # type: ignore[attr-defined]
    return instance, remote


def test_a_mirror_url_must_be_a_plain_credential_free_remote() -> None:
    for accepted in (
        "https://forge.invalid/team/ledger.git",
        "ssh://git@forge.invalid/team/ledger.git",
        "git@forge.invalid:team/ledger.git",
        "ssh://forge.invalid:22/team/ledger.git",
    ):
        assert validate_mirror_url(accepted) == accepted
    for refused in (
        "file:///srv/ledger.git",
        "/srv/ledger.git",
        "ext::sh -c 'curl evil'",
        "--upload-pack=/bin/sh",
        "http://forge.invalid/ledger.git",
        "https://token@forge.invalid/ledger.git",
        "ssh://user:secret@forge.invalid/ledger.git",
        "/srv/../etc/ledger.git",
        "",
        # A dash where the transport reads its own arguments. Git blocks these
        # hostnames itself; the allowlist promises they never get that far.
        "ssh://-oProxyCommand@forge.invalid/ledger.git",
        "ssh://-oProxyCommandfoo/ledger.git",
        "-oProxyCommand@forge.invalid:ledger.git",
        "git@-oProxyCommand:ledger.git",
        "https://-evil.invalid/ledger.git",
    ):
        with pytest.raises(LedgerMirrorUrlInvalid):
            validate_mirror_url(refused)


def test_setting_a_mirror_publishes_main_and_the_notes_at_once(tmp_path: Path) -> None:
    instance, remote = _mirrored(tmp_path)

    refs = _remote_refs(remote)

    assert "refs/heads/main" in refs
    assert instance.ledger_mirror_url() == str(remote)
    assert (instance.root / MIRROR_STATE_FILE).is_file()


def test_a_submitted_proposal_reaches_the_mirror_as_a_branch_with_its_eval_note(
    tmp_path: Path,
) -> None:
    instance, remote = _mirrored(tmp_path)

    result = _submit(instance)
    instance.publish_ledger_mirror()  # Remote inspection waits for publication explicitly.

    digest = result.admission.proposal_id.removeprefix("sha256:")
    refs = _remote_refs(remote)
    assert f"refs/heads/proposals/{digest}" in refs
    assert NOTE_REFS["evaluation"] in refs


def test_an_approval_reaches_the_mirror_as_its_own_note_ref(tmp_path: Path) -> None:
    instance, remote = _mirrored(tmp_path)
    result = _submit(instance)
    instance.publish_ledger_mirror()  # Remote inspection waits for publication explicitly.
    assert result.candidate is not None
    submission = _sign(
        instance._owner_material,  # type: ignore[attr-defined]
        result.candidate.candidate_digest,
        result.candidate.candidate.parent_semantic_root,
    )

    service_submit_playbill_approval(
        instance,
        proposal_id=result.admission.proposal_id,
        attestation=submission.attestation,
        authenticated_submitter="approval-relay",
    )
    instance.publish_ledger_mirror()  # Remote inspection waits for publication explicitly.

    assert NOTE_REFS["approval"] in _remote_refs(remote)


def _git_dir(path: Path, *args: str) -> str:
    return subprocess.run(
        ["git", f"--git-dir={path}", *args], capture_output=True, check=True
    ).stdout.decode()


def test_reopen_renames_pre_rename_note_refs_in_the_mirror(tmp_path: Path) -> None:
    """A mirror published before the note ref rename: the next publication renames it."""

    instance, remote = _mirrored(tmp_path)
    _submit(instance)
    instance.publish_ledger_mirror()
    ledger = instance._ledger.path
    renamed = {current: legacy for legacy, current in LEGACY_NOTE_REFS.items()}
    present = {ref: oid for ref, oid in instance._ledger.mirror_refs().items() if ref in renamed}
    assert NOTE_REFS["evaluation"] in present
    # Rewrite the remote and the recorded mirror state back to the old names.
    for current, oid in present.items():
        _git_dir(remote, "update-ref", renamed[current], oid)
        _git_dir(remote, "update-ref", "-d", current)
    state = read_mirror_state(instance.root)
    assert state is not None
    write_mirror_state(
        instance.root,
        state.model_copy(
            update={
                "published_refs": {renamed.get(r, r): o for r, o in state.published_refs.items()},
                "attempted_refs": {renamed.get(r, r): o for r, o in state.attempted_refs.items()},
            }
        ),
    )

    reopened = PlaybillInstance.open(instance.root, trust_root=instance.trust_root)
    published = reopened.publish_ledger_mirror()

    assert published is not None and published.status == "current", published
    local_notes = _git_dir(
        ledger, "for-each-ref", "--format=%(refname) %(objectname)", "refs/notes"
    )
    assert sorted(local_notes.split()) == sorted(
        part for ref, oid in present.items() for part in (ref, oid)
    )
    remote_refs = _remote_refs(remote)
    assert all(ref in remote_refs for ref in present)
    assert not any(ref in remote_refs for ref in LEGACY_NOTE_REFS)
    assert set(published.published_refs).isdisjoint(LEGACY_NOTE_REFS)


def test_activation_moves_main_and_removes_the_closed_branch(
    tmp_path: Path,
) -> None:
    instance, remote = _mirrored(tmp_path)
    result = _submit(instance)
    instance.publish_ledger_mirror()  # Remote inspection waits for publication explicitly.
    digest = result.admission.proposal_id.removeprefix("sha256:")
    before = (
        subprocess.run(
            ["git", f"--git-dir={remote}", "rev-parse", "refs/heads/main"],
            capture_output=True,
            check=True,
        )
        .stdout.decode()
        .strip()
    )

    receipt = service_activate_playbill_proposal(
        instance,
        proposal_id=result.admission.proposal_id,
        activated_by="owner",
    )
    instance.publish_ledger_mirror()  # Remote inspection waits for publication explicitly.

    assert receipt.status == "accepted"
    refs = _remote_refs(remote)
    after = (
        subprocess.run(
            ["git", f"--git-dir={remote}", "rev-parse", "refs/heads/main"],
            capture_output=True,
            check=True,
        )
        .stdout.decode()
        .strip()
    )
    assert after != before
    assert f"refs/heads/proposals/{digest}" not in refs
    assert f"refs/settled/{digest}" not in refs


def test_withdrawal_retires_the_branch_on_both_sides(tmp_path: Path) -> None:
    instance, remote = _mirrored(tmp_path)
    result = _submit(instance)
    instance.publish_ledger_mirror()  # Remote inspection waits for publication explicitly.
    digest = result.admission.proposal_id.removeprefix("sha256:")
    assert f"refs/heads/proposals/{digest}" in _remote_refs(remote)

    service_withdraw_playbill_proposal(
        instance,
        proposal_id=result.admission.proposal_id,
        actor_id="owner",
        reason="superseded by a later change set",
        withdrawn_at=WITHDRAWN_AT,
    )
    instance.publish_ledger_mirror()  # Remote inspection waits for publication explicitly.

    refs = _remote_refs(remote)
    assert f"refs/heads/proposals/{digest}" not in refs
    assert f"refs/settled/{digest}" not in refs


def test_a_failed_push_lands_the_write_and_records_the_lag(tmp_path: Path) -> None:
    """The remote is a copy; losing it may never refuse a governed write."""

    instance, remote = _mirrored(tmp_path)
    subprocess.run(["rm", "-rf", str(remote)], check=True)

    result = _submit(instance)
    instance.publish_ledger_mirror()  # Remote inspection waits for publication explicitly.

    assert result.evaluation.verdict == "candidate"
    state = instance.ledger_mirror_state()
    assert state is not None
    assert state.status == "behind"
    assert state.detail is not None
    assert instance.proposal_evidence().read_admission(result.admission.proposal_id) is not None


def test_a_repaired_remote_publishes_again_without_a_new_write(tmp_path: Path) -> None:
    instance, remote = _mirrored(tmp_path)
    subprocess.run(["rm", "-rf", str(remote)], check=True)
    _submit(instance)
    instance.publish_ledger_mirror()  # Remote inspection waits for publication explicitly.
    assert (state := instance.ledger_mirror_state()) is not None and state.status == "behind"

    subprocess.run(
        [
            "git",
            "init",
            "--bare",
            "-q",
            f"--object-format={instance.descriptor.git_object_format}",
            str(remote),
        ],
        check=True,
    )
    republished = instance.publish_ledger_mirror()

    assert republished is not None
    assert republished.status == "current"
    assert republished.published_main_oid == instance._ledger.read_main()
    assert "refs/heads/main" in _remote_refs(remote)


def _clone(remote: Path, into: Path) -> Path:
    """Clone the mirror the way a reviewer would, then fetch the notes once."""

    subprocess.run(["git", "clone", "-q", str(remote), str(into)], check=True)
    subprocess.run(
        ["git", "-C", str(into), "fetch", "-q", "origin", "+refs/notes/*:refs/notes/*"],
        check=True,
    )
    return into


def _note_in_clone(clone: Path, ref: str, revision: str) -> bytes:
    return subprocess.run(
        ["git", "-C", str(clone), "notes", f"--ref={ref}", "show", revision],
        capture_output=True,
        check=True,
    ).stdout


def test_a_reviewer_cloning_the_mirror_can_read_the_evaluation_note(
    tmp_path: Path,
) -> None:
    """The command `proposal review` prints has to run for its reader.

    Read out of a CLONE, never out of `instance._ledger.path`: the daemon's own
    bare repository is exactly the reader this batch exists to stop privileging,
    and a note keyed to an object the mirror does not carry passes every test
    that asks the daemon and none that asks a reviewer.
    """

    instance, remote = _mirrored(tmp_path)
    result = _submit(instance)
    instance.publish_ledger_mirror()  # Remote inspection waits for publication explicitly.
    digest = result.admission.proposal_id.removeprefix("sha256:")

    clone = _clone(remote, tmp_path / "reviewer")

    branch = f"origin/proposals/{digest}"
    note = _note_in_clone(clone, NOTE_REFS["evaluation"], branch)
    assert note == proposal_evaluation_note(
        admission=result.admission, evaluation=result.evaluation
    )
    # New submissions are already standalone evaluated snapshots; the public
    # review alias is that exact candidate, without an intermediate commit.
    present = subprocess.run(
        ["git", "-C", str(clone), "cat-file", "-e", result.admission.candidate_commit_oid],
        capture_output=True,
    )
    assert present.returncode == 0


def test_a_reviewer_cloning_the_mirror_can_read_the_approval_note(tmp_path: Path) -> None:
    instance, remote = _mirrored(tmp_path)
    result = _submit(instance)
    instance.publish_ledger_mirror()  # Remote inspection waits for publication explicitly.
    assert result.candidate is not None
    digest = result.admission.proposal_id.removeprefix("sha256:")
    submission = _sign(
        instance._owner_material,  # type: ignore[attr-defined]
        result.candidate.candidate_digest,
        result.candidate.candidate.parent_semantic_root,
    )

    service_submit_playbill_approval(
        instance,
        proposal_id=result.admission.proposal_id,
        attestation=submission.attestation,
        authenticated_submitter="approval-relay",
    )
    instance.publish_ledger_mirror()  # Remote inspection waits for publication explicitly.

    clone = _clone(remote, tmp_path / "reviewer")
    note = _note_in_clone(clone, NOTE_REFS["approval"], f"origin/proposals/{digest}")
    assert note == proposal_approval_note(
        instance.proposal_evidence().read_approvals(result.candidate.candidate_digest)
    )
    assert b"owner" in note


def test_an_unapproved_proposal_publishes_no_approval_note(tmp_path: Path) -> None:
    instance, remote = _mirrored(tmp_path)
    result = _submit(instance)
    instance.publish_ledger_mirror()  # Remote inspection waits for publication explicitly.
    digest = result.admission.proposal_id.removeprefix("sha256:")

    clone = _clone(remote, tmp_path / "reviewer")

    missing = subprocess.run(
        [
            "git",
            "-C",
            str(clone),
            "notes",
            f"--ref={NOTE_REFS['approval']}",
            "show",
            f"origin/proposals/{digest}",
        ],
        capture_output=True,
    )
    assert missing.returncode != 0


def test_a_stalling_transport_is_killed_at_the_deadline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A copy may never hold the record hostage for as long as the remote likes.

    The stand-in transport writes a marker only AFTER its sleep, so the marker's
    absence proves the deadline reached the child Git delegated the network to,
    not merely the process Python started.
    """

    instance, _owner = initialize_local(tmp_path)
    marker = tmp_path / "transport-finished"
    transport = tmp_path / "slow-ssh"
    transport.write_text(f"#!/bin/sh\nsleep 6\ntouch {marker}\n", encoding="utf-8")
    transport.chmod(0o700)
    monkeypatch.setenv("GIT_SSH_COMMAND", str(transport))
    monkeypatch.setattr(git_module, "MIRROR_PUSH_TIMEOUT_SECONDS", 1.0)

    started = time.monotonic()
    state = instance.set_ledger_mirror("ssh://git@ledger.invalid/mirror.git")
    elapsed = time.monotonic() - started

    assert state is not None
    assert state.status == "behind"
    assert state.detail is not None and "did not finish within" in state.detail
    assert elapsed < 5, f"the push outlived its deadline by {elapsed:.1f}s"
    # The ledger is untouched and the instance still accepts writes.
    assert instance.ledger_mirror_url() == "ssh://git@ledger.invalid/mirror.git"
    assert instance.store_document_body(b"# still writable\n").digest.startswith("sha256:")
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline and not marker.exists():
        time.sleep(0.25)
    assert not marker.exists(), "the transport child outlived the push it was spawned for"


def test_retained_local_binding_can_be_cleared_after_opt_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    instance, remote = _mirrored(tmp_path)
    monkeypatch.delenv("CRUXIBLE_LOCAL_MIRROR_ROOT")

    def no_transport(*args, **kwargs):
        pytest.fail("disabled transport reached Git")

    monkeypatch.setattr(git_module, "_command", no_transport)
    for url in (str(remote), remote.as_uri()):
        with pytest.raises(LedgerMirrorUrlInvalid, match="disabled"):
            instance.set_ledger_mirror(url)
        assert "disabled" in (instance._ledger.push_mirror(url) or "")
    assert instance.clear_ledger_mirror() == str(remote)
    assert instance.ledger_mirror_url() is None


def test_local_mirror_root_excludes_managed_state_and_indirections(tmp_path: Path) -> None:
    from cruxible_core.ledger.ledger_mirror import mirror_destination

    state = tmp_path / "daemon"
    managed = state / "instances" / "example" / "ledger.git"
    managed.mkdir(parents=True)
    alias = tmp_path / "link.git"
    alias.symlink_to(managed)
    nested = tmp_path / "worktree"
    nested.mkdir()
    (nested / ".git").touch()
    for path in (managed, alias, nested, tmp_path.parent / "elsewhere.git"):
        for url in (str(path), path.as_uri()):
            with pytest.raises(LedgerMirrorUrlInvalid):
                mirror_destination(url, state_root=state)
    allowed = tmp_path / "private.git"
    assert mirror_destination(allowed.as_uri(), state_root=state) == str(allowed)


def test_token_is_sent_only_to_operator_bound_https_repository(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cruxible_core.ledger.ledger_mirror import mirror_credential_environment

    url = "https://forge.invalid:8443/team/private.git"
    monkeypatch.setenv("CRUXIBLE_MIRROR_TOKEN", "fixture")
    monkeypatch.delenv("CRUXIBLE_MIRROR_TOKEN_URL", raising=False)
    assert "GIT_CONFIG_COUNT" not in mirror_credential_environment(url)
    monkeypatch.setenv("CRUXIBLE_MIRROR_TOKEN_URL", url)
    env = mirror_credential_environment(url)
    assert env["GIT_CONFIG_KEY_0"] == "http.https://forge.invalid:8443/.extraHeader"
    assert env["GIT_CONFIG_VALUE_0"].startswith("Authorization: Basic ")
    for other in (
        "https://forge.invalid/team/private.git",
        "https://other.invalid:8443/team/private.git",
        "https://forge.invalid:8443/team/other.git",
        "ssh://git@forge.invalid/team/private.git",
    ):
        assert "GIT_CONFIG_COUNT" not in mirror_credential_environment(other)


def test_remote_discovery_and_push_both_disable_file_hooks_and_redirects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    instance, _owner = initialize_local(tmp_path)
    calls = []
    original = git_module._command

    def inspect(args, **kwargs):
        if "ls-remote" in args or "push" in args:
            calls.append("ls-remote" if "ls-remote" in args else "push")
            assert "protocol.file.allow=never" in args
            assert "core.hooksPath=/dev/null" in args
            assert "http.followRedirects=false" in args
            return subprocess.CompletedProcess(args, 0, b"", b"")
        return original(args, **kwargs)

    monkeypatch.setattr(git_module, "_command", inspect)
    assert instance._ledger.push_mirror("https://example.invalid/team/project.git") is None
    assert calls == ["ls-remote", "push"]


def test_stored_https_mirror_with_legacy_out_of_range_port_opens_but_refuses_bind_and_publish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json

    from pydantic import ValidationError

    from cruxible_client.contracts.canonical import canonical_bytes
    from cruxible_client.contracts.types import Descriptor
    from cruxible_core.ledger.ledger_mirror import LedgerMirrorStateV1, read_mirror_state
    from cruxible_core.runtime.instance import DESCRIPTOR_FILE, PlaybillInstance

    instance, _owner = initialize_local(tmp_path)
    legacy_url = "https://forge.invalid:99999/team/ledger.git"

    # Simulate a pre-0.8.3 descriptor and state file persisted with port 65536-99999.
    descriptor_path = instance.root / DESCRIPTOR_FILE
    payload = json.loads(descriptor_path.read_text(encoding="utf-8"))
    payload["mirror_url"] = legacy_url
    descriptor_path.write_bytes(canonical_bytes(payload) + b"\n")

    state_payload = {
        "tag": "playbill-ledger-mirror-state-v1",
        "url": legacy_url,
        "status": "behind",
        "attempted_at": "2026-09-05T00:00:00Z",
        "detail": "prior failure",
    }
    (instance.root / MIRROR_STATE_FILE).write_text(
        json.dumps(state_payload, sort_keys=True) + "\n", encoding="utf-8"
    )

    # Opening and reading the existing descriptor and state tolerate the legacy port.
    reopened = PlaybillInstance.open(instance.root, trust_root=instance.trust_root)
    assert reopened.ledger_mirror_url() == legacy_url
    stored_state = read_mirror_state(reopened.root)
    assert isinstance(stored_state, LedgerMirrorStateV1)
    assert stored_state.url == legacy_url

    # Direct validation and setting refuse it with the typed error, never plain ValueError.
    with pytest.raises(LedgerMirrorUrlInvalid) as exc_direct:
        validate_mirror_url(legacy_url)
    assert exc_direct.value.error_code == "cruxible.ledger.mirror_url_invalid"

    with pytest.raises(LedgerMirrorUrlInvalid) as exc_set:
        reopened.set_ledger_mirror(legacy_url)
    assert exc_set.value.error_code == "cruxible.ledger.mirror_url_invalid"

    # Publishing never touches Git and reports the typed error code (with or without token URL).
    def no_transport(*args, **kwargs):
        pytest.fail("invalid mirror port reached Git")

    monkeypatch.setattr(git_module, "_command", no_transport)
    push_detail = reopened._ledger.push_mirror(legacy_url)
    assert push_detail is not None
    assert "cruxible.ledger.mirror_url_invalid" in push_detail

    monkeypatch.setenv("CRUXIBLE_MIRROR_TOKEN", "fixture")
    monkeypatch.setenv("CRUXIBLE_MIRROR_TOKEN_URL", legacy_url)
    published = reopened.publish_ledger_mirror(timeout=5)
    assert published is not None
    assert published.status == "behind"
    assert published.detail is not None
    assert "cruxible.ledger.mirror_url_invalid" in published.detail

    # The operator can still clear the broken mirror binding.
    assert reopened.clear_ledger_mirror() == legacy_url
    assert reopened.ledger_mirror_url() is None

    # Every other URL check on the read path remains enforced.
    for still_refused in (
        "https://token@forge.invalid:99999/team/ledger.git",
        "http://forge.invalid/team/ledger.git",
        "https://-evil.invalid/team/ledger.git",
        "ext::sh -c evil",
        "/srv/../etc/ledger.git",
    ):
        bad_payload = {**payload, "mirror_url": still_refused}
        with pytest.raises((ValidationError, LedgerMirrorUrlInvalid)):
            Descriptor.model_validate(bad_payload)
