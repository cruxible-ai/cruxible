from __future__ import annotations

import base64
import hashlib
import os
import socket
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import pytest

import cruxible_core.documents.workspace_file as workspace_file_module
from cruxible_client.contracts.projection import AcceptedCoordinate
from cruxible_client.contracts.workspace_file import (
    ExecutedWorkspaceFileSourceRequestV2,
    SourceReadReceipt,
    WorkspaceFileSourceRequestV2,
)
from cruxible_core.documents.workspace_file import (
    DirectoryEntryCache,
    WorkspaceFileReader,
    WorkspaceFileReadRefused,
    workspace_binding_digest,
)
from tests.support.case_folding import volume_folds_case


def _coordinate() -> AcceptedCoordinate:
    return AcceptedCoordinate(
        git_oid="a" * 64,
        semantic_root="sha256:" + "b" * 64,
        generation_root="sha256:" + "c" * 64,
        compiler_digest="sha256:" + "d" * 64,
    )


def _reader(root: Path, **kwargs: object) -> WorkspaceFileReader:
    return WorkspaceFileReader(
        instance_id="workspace-reader-test",
        operating_profile="local",
        attached_roots=(root,),
        **kwargs,  # type: ignore[arg-type]
    )


def _request(root: Path, relative_path: str) -> ExecutedWorkspaceFileSourceRequestV2:
    return ExecutedWorkspaceFileSourceRequestV2(
        logical_source="workspace.docs",
        workspace=root.name,
        workspace_binding_digest=workspace_binding_digest(
            instance_id="workspace-reader-test", canonical_root=root.resolve()
        ),
        relative_path=relative_path,
        coordinate_type="workspace-snapshot-v1",
        coordinate={"revision": "working"},
        selector_type="workspace-file-v1",
        selector={"document": "docs"},
    )


def _read(
    reader: WorkspaceFileReader,
    request: ExecutedWorkspaceFileSourceRequestV2,
    *,
    max_bytes: int = 1024,
    directory_cache: DirectoryEntryCache | None = None,
):
    return reader.read(
        request,
        run_id="RUN-workspace",
        admission_binding_digest="sha256:" + "1" * 64,
        occurrence_path="source:read",
        policy_coordinate=_coordinate(),
        resolved_max_bytes=max_bytes,
        derived_request_digest="sha256:" + "2" * 64,
        read_at=datetime(2026, 9, 2, tzinfo=UTC),
        directory_cache=directory_cache,
    )


def test_regular_file_read_carries_only_bounded_bytes_and_receipt(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    (root / "docs").mkdir()
    (root / "docs" / "note.txt").write_bytes(b"hello\n")
    result = _read(_reader(root), _request(root, "docs/note.txt"))

    assert result.provider_input == {
        "logical_source": "workspace.docs",
        "commitment_digest": "sha256:" + "2" * 64,
        "content_encoding": "base64",
        "bytes": "aGVsbG8K",
        "byte_length": 6,
        "bytes_digest": "sha256:5891b5b522d5df086d0ff0b110fbd9d21bb4fc7163af34d08286a2e846f6be03",
    }
    serialized = result.receipt.model_dump(mode="json")
    assert serialized["relative_path"] == "docs/note.txt"
    assert serialized["requested_path"] == "docs/note.txt"
    assert serialized["resolved_max_bytes"] == 1024
    assert str(root.resolve()) not in repr(serialized)
    assert set(result.provider_input) == {
        "logical_source",
        "commitment_digest",
        "content_encoding",
        "bytes",
        "byte_length",
        "bytes_digest",
    }


def test_the_receipt_records_the_real_on_disk_names_not_the_requested_spelling(
    tmp_path: Path,
) -> None:
    """A receipt attests what was READ; on a folding volume that is not what was asked.

    The deny decision already runs on real names; before this the receipt did
    not, so a governed receipt could name a path no directory holds.
    """

    root = tmp_path / "workspace"
    root.mkdir()
    (root / "docs").mkdir()
    (root / "docs" / "note.txt").write_bytes(b"hello\n")
    if not volume_folds_case(root):
        pytest.skip("this volume does not fold case, so no spelling can differ")

    receipt = _read(_reader(root), _request(root, "DOCS/NOTE.TXT")).receipt

    assert receipt.relative_path == "docs/note.txt"
    assert receipt.requested_path == "DOCS/NOTE.TXT"
    assert receipt.byte_length == 6


def test_a_receipt_without_a_requested_path_keeps_its_exact_serialized_bytes(
    tmp_path: Path,
) -> None:
    """Receipts written before the real-name law must re-digest unchanged."""

    root = tmp_path / "workspace"
    root.mkdir()
    (root / "docs").mkdir()
    (root / "docs" / "note.txt").write_bytes(b"hello\n")
    payload = _read(_reader(root), _request(root, "docs/note.txt")).receipt.model_dump(mode="json")
    payload.pop("requested_path")

    legacy = SourceReadReceipt.model_validate(payload)

    assert legacy.requested_path is None
    assert legacy.model_dump(mode="json") == payload


@pytest.mark.parametrize(
    "path",
    (
        "/etc/passwd",
        "../secret",
        "a/../secret",
        "a//b",
        " leading",
        "trailing ",
        "line\nbreak",
        "delete\x7fkey",
        "\ufeffbom",
    ),
)
def test_path_grammar_refuses_absolute_and_escape(path: str, tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    with pytest.raises(ValueError, match="normalized relative POSIX"):
        _request(root, path)


@pytest.mark.parametrize(
    ("path", "path_class"),
    (
        (".git/config", "git_metadata"),
        (".GIT/config", "git_metadata"),
        (".Git/config", "git_metadata"),
        (".gIt/config", "git_metadata"),
        ("nested/.GIT/config", "git_metadata"),
        (".cruxible/coverage.json", "cruxible_control"),
        (".CRUXIBLE/coverage.json", "cruxible_control"),
        (".CruxIble/coverage.json", "cruxible_control"),
        ("owner.ed25519", "client_custody"),
        ("OWNER.ED25519", "client_custody"),
        ("Owner.Ed25519", "client_custody"),
        ("owner.ed25519.pub", "client_custody"),
        ("OWNER.ED25519.PUB", "client_custody"),
        ("daemon_ed25519", "client_custody"),
        ("DAEMON_ED25519", "client_custody"),
        ("Daemon_Ed25519.pub", "client_custody"),
        ("allowed_signers", "client_custody"),
        ("Allowed_Signers", "client_custody"),
        (".cruxible-init-resume-owner.json", "client_custody"),
        (".CRUXIBLE-INIT-RESUME-OWNER.JSON", "client_custody"),
    ),
)
def test_control_and_custody_path_classes_are_denied(
    path: str, path_class: str, tmp_path: Path
) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    with pytest.raises(WorkspaceFileReadRefused) as caught:
        _read(_reader(root), _request(root, path))
    assert caught.value.path_class == path_class


DENIED_ON_DISK: tuple[tuple[str, str, str], ...] = (
    (".git/config", ".GIT/config", "git_metadata"),
    (".git/config", ".Git/CONFIG", "git_metadata"),
    (".cruxible/coverage.json", ".CRUXIBLE/coverage.json", "cruxible_control"),
    ("owner.ed25519", "OWNER.ED25519", "client_custody"),
    ("daemon_ed25519", "DAEMON_ED25519", "client_custody"),
    ("allowed_signers", "Allowed_Signers", "client_custody"),
    (".cruxible-init-resume-owner.json", ".Cruxible-Init-Resume-Owner.JSON", "client_custody"),
    ("managed/state.db", "MANAGED/state.db", "managed_root"),
)


def test_case_variants_never_reach_a_denied_file_that_really_exists(tmp_path: Path) -> None:
    """The bypass premise: a folding volume resolves the variant to the real entry."""

    root = tmp_path / "workspace"
    root.mkdir()
    (root / "docs").mkdir()
    (root / "docs" / "note.txt").write_bytes(b"hello\n")
    folds = volume_folds_case(root)
    reader = _reader(root, managed_roots=(root / "managed",))
    if folds:
        # The volume really does fold, so every refusal below had a live bypass.
        assert _read(reader, _request(root, "DOCS/note.txt")).receipt.byte_length == 6

    for actual, requested, path_class in DENIED_ON_DISK:
        target = root / actual
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"secret")
        assert (root / requested).exists() is folds
        with pytest.raises(WorkspaceFileReadRefused) as caught:
            _read(reader, _request(root, requested))
        assert caught.value.path_class == path_class, requested
        with pytest.raises(WorkspaceFileReadRefused) as caught:
            _read(reader, _request(root, actual))
        assert caught.value.path_class == path_class, actual


def test_missing_authorized_root_is_a_typed_binding_refusal(tmp_path: Path) -> None:
    with pytest.raises(WorkspaceFileReadRefused) as caught:
        _reader(tmp_path / "deleted-workspace")
    assert caught.value.path_class == "binding"


def test_authorized_root_cannot_turn_control_directory_into_plain_workspace(
    tmp_path: Path,
) -> None:
    control_root = tmp_path / ".GiT"
    control_root.mkdir()
    (control_root / "config").write_bytes(b"secret")

    with pytest.raises(WorkspaceFileReadRefused) as caught:
        _read(_reader(control_root), _request(control_root, "config"))
    assert caught.value.path_class == "git_metadata"


def test_unknown_binding_and_cloud_refuse(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    request = _request(root, "note.txt")
    wrong = request.model_copy(update={"workspace_binding_digest": "sha256:" + "9" * 64})
    with pytest.raises(WorkspaceFileReadRefused) as caught:
        _read(_reader(root), wrong)
    assert caught.value.path_class == "binding"

    cloud = WorkspaceFileReader(
        instance_id="workspace-reader-test",
        operating_profile="cloud",
        attached_roots=(root,),
    )
    with pytest.raises(WorkspaceFileReadRefused) as caught:
        _read(cloud, request)
    assert caught.value.path_class == "cloud_no_mounts"


def test_a_daemon_owned_upload_root_reads_on_the_cloud_profile_too(tmp_path: Path) -> None:
    root = tmp_path / "uploads"
    root.mkdir()
    (root / "scan.json").write_bytes(b"{}")
    request = _request(root, "scan.json")
    uploads = WorkspaceFileReader(
        instance_id="workspace-reader-test",
        operating_profile="cloud",
        attached_roots=(root,),
        managed_roots=(tmp_path / "state",),
        daemon_owned=True,
    )
    assert uploads.workspace_names == ("uploads",)
    assert _read(uploads, request).receipt.byte_length == 2
    # The carve-out is the root's, not the profile's: the deny rules still hold.
    (root / ".git").mkdir()
    (root / ".git" / "config").write_bytes(b"x")
    with pytest.raises(WorkspaceFileReadRefused) as caught:
        _read(uploads, _request(root, ".git/config"))
    assert caught.value.path_class == "git_metadata"


def test_operational_config_widens_roots_but_managed_root_is_excluded(tmp_path: Path) -> None:
    attached = tmp_path / "attached"
    allowed = tmp_path / "allowed"
    managed = allowed / "managed"
    for path in (attached, allowed, managed):
        path.mkdir()
    (allowed / "ok.txt").write_bytes(b"ok")
    (managed / "secret.txt").write_bytes(b"secret")
    reader = WorkspaceFileReader(
        instance_id="workspace-reader-test",
        operating_profile="local",
        attached_roots=(attached,),
        operational_allowed_roots=(allowed,),
        managed_roots=(managed,),
    )
    assert _read(reader, _request(allowed, "ok.txt")).receipt.byte_length == 2
    with pytest.raises(WorkspaceFileReadRefused) as caught:
        _read(reader, _request(allowed, "managed/secret.txt"))
    assert caught.value.path_class == "managed_root"
    with pytest.raises(WorkspaceFileReadRefused) as caught:
        _read(reader, _request(allowed, "MANAGED/secret.txt"))
    assert caught.value.path_class == "managed_root"


def test_managed_state_root_wins_over_operational_allowlist(tmp_path: Path) -> None:
    attached = tmp_path / "attached"
    state_root = tmp_path / "daemon-state"
    attached.mkdir()
    state_root.mkdir()
    (state_root / "daemon-secret").write_bytes(b"secret")
    reader = WorkspaceFileReader(
        instance_id="workspace-reader-test",
        operating_profile="local",
        attached_roots=(attached,),
        operational_allowed_roots=(state_root,),
        managed_roots=(state_root,),
    )

    with pytest.raises(WorkspaceFileReadRefused) as caught:
        _read(reader, _request(state_root, "daemon-secret"))
    assert caught.value.path_class == "managed_root"


def test_symlink_hardlink_directory_socket_and_budget_refuse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "workspace"
    outside = tmp_path / "outside.txt"
    root.mkdir()
    outside.write_bytes(b"outside")
    (root / "link").symlink_to(outside)
    outside_directory = tmp_path / "outside"
    outside_directory.mkdir()
    (outside_directory / "note").write_bytes(b"outside")
    (root / "directory-link").symlink_to(outside_directory)
    regular = root / "regular"
    regular.write_bytes(b"regular")
    os.link(regular, root / "hard")
    (root / "oversized").write_bytes(b"regular")
    (root / "directory").mkdir()
    sock = socket.socket(socket.AF_UNIX)
    monkeypatch.chdir(root)
    sock.bind("socket")
    try:
        expected = {
            "link": "symlink",
            "directory-link/note": "symlink",
            "hard": "hardlink",
            "directory": "non_regular",
            "socket": "non_regular",
        }
        for path, path_class in expected.items():
            with pytest.raises(WorkspaceFileReadRefused) as caught:
                _read(_reader(root), _request(root, path))
            assert caught.value.path_class == path_class
        with pytest.raises(WorkspaceFileReadRefused) as caught:
            _read(_reader(root), _request(root, "oversized"), max_bytes=2)
        assert caught.value.path_class == "size_budget"
    finally:
        sock.close()


def test_permission_denial_is_classified_as_unreadable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    (root / "locked").write_bytes(b"secret")
    original_open = workspace_file_module.os.open

    def refuse_locked(path, flags, mode=0o777, *, dir_fd=None):  # type: ignore[no-untyped-def]
        if path == "locked":
            raise PermissionError(13, "permission denied")
        return original_open(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(workspace_file_module.os, "open", refuse_locked)
    with pytest.raises(WorkspaceFileReadRefused) as caught:
        _read(_reader(root), _request(root, "locked"))
    assert caught.value.path_class == "unreadable"


def test_replaced_file_after_open_refuses(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    target = root / "note"
    target.write_bytes(b"first")

    original_read = workspace_file_module.os.read
    mutated = False

    def replace(descriptor: int, count: int) -> bytes:
        nonlocal mutated
        if not mutated:
            mutated = True
            replacement = root / "replacement"
            replacement.write_bytes(b"second")
            replacement.replace(target)
        return original_read(descriptor, count)

    monkeypatch.setattr(workspace_file_module.os, "read", replace)
    with pytest.raises(WorkspaceFileReadRefused) as caught:
        _read(_reader(root), _request(root, "note"))
    assert caught.value.path_class == "changed_during_read"


def test_disappearing_file_after_open_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    target = root / "note"
    target.write_bytes(b"first")

    original_read = workspace_file_module.os.read
    mutated = False

    def unlink(descriptor: int, count: int) -> bytes:
        nonlocal mutated
        if not mutated:
            mutated = True
            target.unlink()
        return original_read(descriptor, count)

    monkeypatch.setattr(workspace_file_module.os, "read", unlink)
    with pytest.raises(WorkspaceFileReadRefused) as caught:
        _read(_reader(root), _request(root, "note"))
    assert caught.value.path_class == "missing"


def _seam_actual_component(
    monkeypatch: pytest.MonkeyPatch,
    resolve: Callable[..., tuple[str, tuple[int, int] | None]],
) -> None:
    monkeypatch.setattr(WorkspaceFileReader, "_actual_component", staticmethod(resolve))


def test_a_swap_that_lands_before_the_open_reads_the_live_file_and_attests_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A file replaced between resolution and the open is an ordinary earlier
    write: ``read`` opens the requested name, so the bytes are the name's
    current bytes and the receipt digests exactly them. The identity a stat
    saw at resolution is never compared against the open: on ext4 the
    replacement reuses the freed inode, so it would prove nothing.
    """

    root = tmp_path / "workspace"
    root.mkdir()
    (root / "note.json").write_bytes(b"original")
    real_actual_component = WorkspaceFileReader._actual_component
    swapped = False

    def swap_after_resolution(
        parent_fd: int, requested: str, *, cache: DirectoryEntryCache | None = None
    ) -> tuple[str, tuple[int, int] | None]:
        nonlocal swapped
        actual, _ = real_actual_component(parent_fd, requested, cache=cache)
        seen = os.stat(actual, dir_fd=parent_fd, follow_symlinks=False)
        if not swapped:
            swapped = True
            (root / actual).unlink()
            (root / actual).write_bytes(b"swapped")
        return actual, (seen.st_dev, seen.st_ino)

    _seam_actual_component(monkeypatch, swap_after_resolution)
    result = _read(_reader(root), _request(root, "note.json"))
    assert swapped, "the injected swap never ran: the test did not reach an open"
    assert base64.b64decode(str(result.provider_input["bytes"])) == b"swapped"
    assert result.receipt.bytes_digest == "sha256:" + hashlib.sha256(b"swapped").hexdigest()
    assert result.receipt.relative_path == "note.json"


def test_a_substituted_name_that_is_not_the_requested_object_is_never_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whatever identity the resolution layer hands over, ``read`` refuses a
    substituted name unless the requested spelling names the descriptor it
    opened, checked while it is held: deterministic on every filesystem."""

    root = tmp_path / "workspace"
    root.mkdir()
    (root / "note.json").write_bytes(b"requested")
    (root / "other.json").write_bytes(b"other")
    real_actual_component = WorkspaceFileReader._actual_component

    def substitute_other(
        parent_fd: int, requested: str, *, cache: DirectoryEntryCache | None = None
    ) -> tuple[str, tuple[int, int] | None]:
        if requested != "note.json":
            return real_actual_component(parent_fd, requested, cache=cache)
        other = os.stat("other.json", dir_fd=parent_fd, follow_symlinks=False)
        return "other.json", (other.st_dev, other.st_ino)

    _seam_actual_component(monkeypatch, substitute_other)
    with pytest.raises(WorkspaceFileReadRefused) as caught:
        _read(_reader(root), _request(root, "note.json"))
    assert caught.value.path_class == "changed_during_read"


def test_a_requested_name_swapped_right_after_the_open_is_never_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A substitution verified as the requested object (two links to one
    file), then the requested name replaced the instant after the open: the
    held descriptor's inode cannot be reused by the replacement, so the check
    refuses on every filesystem, before any byte is read."""

    root = tmp_path / "workspace"
    root.mkdir()
    (root / "note.json").write_bytes(b"original")
    os.link(root / "note.json", root / "alias.json")
    real_actual_component = WorkspaceFileReader._actual_component

    def substitute_alias(
        parent_fd: int, requested: str, *, cache: DirectoryEntryCache | None = None
    ) -> tuple[str, tuple[int, int] | None]:
        if requested != "note.json":
            return real_actual_component(parent_fd, requested, cache=cache)
        verified = WorkspaceFileReader._same_object(parent_fd, "note.json", "alias.json")
        assert verified is not None
        return "alias.json", verified

    real_open = os.open
    real_read = workspace_file_module.os.read
    swapped = False
    bytes_read = False

    def open_then_swap(
        path: str, flags: int, mode: int = 0o777, *, dir_fd: int | None = None
    ) -> int:
        nonlocal swapped
        descriptor = real_open(path, flags, mode, dir_fd=dir_fd)
        if path == "alias.json" and not swapped:
            swapped = True
            (root / "note.json").unlink()
            (root / "note.json").write_bytes(b"swapped")
        return descriptor

    def recording_read(descriptor: int, count: int) -> bytes:
        nonlocal bytes_read
        bytes_read = True
        return real_read(descriptor, count)

    _seam_actual_component(monkeypatch, substitute_alias)
    monkeypatch.setattr(workspace_file_module.os, "open", open_then_swap)
    monkeypatch.setattr(workspace_file_module.os, "read", recording_read)
    with pytest.raises(WorkspaceFileReadRefused) as caught:
        _read(_reader(root), _request(root, "note.json"))
    assert swapped, "the injected swap never ran: the test did not reach the open"
    assert not bytes_read
    assert caught.value.path_class == "changed_during_read"


def test_a_freed_inode_reused_by_a_replacement_never_passes_for_the_requested_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The ext4 case, end to end on a case-sensitive volume: ``Foo.json`` is
    substituted for a requested ``FOO.json`` after a real ``_same_object``
    check (two links to one file), then both names are removed and
    ``Foo.json`` recreated before the open. ext4 hands the freed inode to the
    new file, so an identity taken at resolution matches it; the check made
    against the held descriptor does not, since ``FOO.json`` is gone."""

    root = tmp_path / "workspace"
    root.mkdir()
    if volume_folds_case(root):
        pytest.skip("this volume folds case, so two case-variant names cannot coexist")
    (root / "Foo.json").write_bytes(b"original")
    os.link(root / "Foo.json", root / "FOO.json")
    real_actual_component = WorkspaceFileReader._actual_component

    def substitute_then_recreate(
        parent_fd: int, requested: str, *, cache: DirectoryEntryCache | None = None
    ) -> tuple[str, tuple[int, int] | None]:
        if requested != "FOO.json":
            return real_actual_component(parent_fd, requested, cache=cache)
        verified = WorkspaceFileReader._same_object(parent_fd, "FOO.json", "Foo.json")
        assert verified is not None
        (root / "FOO.json").unlink()
        (root / "Foo.json").unlink()
        (root / "Foo.json").write_bytes(b"replaced")
        return "Foo.json", verified

    _seam_actual_component(monkeypatch, substitute_then_recreate)
    with pytest.raises(WorkspaceFileReadRefused) as caught:
        _read(_reader(root), _request(root, "FOO.json"))
    assert caught.value.path_class == "changed_during_read"


def _authored(relative_path: str, workspace: str | None = None) -> WorkspaceFileSourceRequestV2:
    return WorkspaceFileSourceRequestV2(
        logical_source="workspace.docs",
        workspace=workspace,
        relative_path=relative_path,
        coordinate_type="workspace-snapshot-v1",
        coordinate={"revision": "working"},
        selector_type="workspace-file-v1",
        selector={"document": "docs"},
    )


def test_unnamed_request_resolves_the_attached_workspace_and_records_its_binding(
    tmp_path: Path,
) -> None:
    attached = tmp_path / "attached"
    allowed = tmp_path / "allowed"
    for path in (attached, allowed):
        path.mkdir()
    (attached / "note.txt").write_bytes(b"attached")
    reader = WorkspaceFileReader(
        instance_id="workspace-reader-test",
        operating_profile="local",
        attached_roots=(attached,),
        operational_allowed_roots=(allowed,),
    )

    executed = reader.resolve(_authored("note.txt"))

    # The digest the daemon records is exactly the attached root's binding.
    assert executed.workspace == "attached"
    assert executed.workspace_binding_digest == workspace_binding_digest(
        instance_id="workspace-reader-test", canonical_root=attached.resolve()
    )
    assert _read(reader, executed).receipt.workspace_binding_digest == (
        executed.workspace_binding_digest
    )
    named = reader.resolve(_authored("note.txt", workspace="allowed"))
    assert named.workspace_binding_digest == workspace_binding_digest(
        instance_id="workspace-reader-test", canonical_root=allowed.resolve()
    )


def test_several_roots_and_no_name_refuse_listing_the_names(tmp_path: Path) -> None:
    first, second = tmp_path / "first", tmp_path / "second"
    for path in (first, second):
        path.mkdir()
    reader = WorkspaceFileReader(
        instance_id="workspace-reader-test",
        operating_profile="local",
        attached_roots=(),
        operational_allowed_roots=(first, second),
    )

    with pytest.raises(WorkspaceFileReadRefused) as caught:
        reader.resolve(_authored("note.txt"))
    assert caught.value.path_class == "workspace_unnamed"
    assert caught.value.workspace_names == ("first", "second")
    assert "first, second" in caught.value.repair_commands[0]

    with pytest.raises(WorkspaceFileReadRefused) as caught:
        reader.resolve(_authored("note.txt", workspace="third"))
    assert caught.value.path_class == "workspace_unknown"
    assert caught.value.workspace_names == ("first", "second")

    assert reader.resolve(_authored("note.txt", workspace="second")).workspace == "second"


def test_no_authorized_root_refuses_binding(tmp_path: Path) -> None:
    reader = WorkspaceFileReader(
        instance_id="workspace-reader-test", operating_profile="local", attached_roots=()
    )
    with pytest.raises(WorkspaceFileReadRefused) as caught:
        reader.resolve(_authored("note.txt"))
    assert caught.value.path_class == "binding"


def test_authored_request_never_carries_the_binding_digest() -> None:
    from cruxible_client.contracts.workspace_file import (
        WorkspaceBindingDigestAuthored,
        WorkspaceFileRequest,
        WorkspaceReadShape,
        parse_authored_workspace_request,
    )

    shape = WorkspaceReadShape(
        coordinate_type="workspace-snapshot-v1",
        selector_type="workspace-file-v1",
        replayability="exact",
    )
    authored = WorkspaceFileRequest(
        logical_source="workspace.docs", relative_path="note.txt"
    ).model_dump(mode="json")
    assert authored == {"logical_source": "workspace.docs", "relative_path": "note.txt"}
    with pytest.raises(WorkspaceBindingDigestAuthored):
        parse_authored_workspace_request(
            {**authored, "workspace_binding_digest": "sha256:" + "1" * 64}, shape
        )
    # The read core performs: the authored path, the kind's source shape, the
    # working revision and the whole file.
    read = parse_authored_workspace_request(authored, shape)
    assert (read.relative_path, read.coordinate_type, read.selector_type) == (
        "note.txt",
        "workspace-snapshot-v1",
        "workspace-file-v1",
    )
    assert (read.coordinate, read.selector) == (
        {"revision": "working", "relative_path": "note.txt"},
        {"whole": True},
    )
    # A field the builtin does not read is refused, never ignored.
    with pytest.raises(ValueError, match="coordinate_type"):
        parse_authored_workspace_request({**authored, "coordinate_type": "x"}, shape)
