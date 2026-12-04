"""Regression tests for exclusive Ed25519 key creation and custody safety."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from cruxible_client.contracts.errors import SigningKeyError
from cruxible_core.governance import keys


def test_losing_exclusive_create_never_unlinks_winner_keypair(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Losing an exclusive create race on private key must preserve the winner's keypair."""

    custody = tmp_path / "custody"
    real_generate = Ed25519PrivateKey.generate
    winner_bytes: dict[str, bytes] = {}
    simulated = False

    def racing_generate() -> Ed25519PrivateKey:
        nonlocal simulated
        if not simulated:
            simulated = True
            # Simulate a concurrent winner materializing both files after the
            # initial exists() check and before _exclusive_write().
            winner = real_generate()
            priv_bytes = keys._serialize_private(winner)
            pub_bytes = keys._serialize_public(winner, "reviewer")
            winner_bytes["private"] = priv_bytes
            winner_bytes["public"] = pub_bytes
            keys._exclusive_write(custody / "reviewer.ed25519", priv_bytes, 0o600)
            keys._exclusive_write(custody / "reviewer.ed25519.pub", pub_bytes, 0o644)
        return real_generate()

    monkeypatch.setattr(keys.Ed25519PrivateKey, "generate", staticmethod(racing_generate))

    with pytest.raises(SigningKeyError, match="refusing to overwrite existing key material") as exc:
        keys.generate_client_principal_key(
            custody,
            principal_id="reviewer",
            kind="ordinary",
            forbidden_roots=(),
        )
    assert isinstance(exc.value.__cause__, FileExistsError)
    private_path = custody / "reviewer.ed25519"
    public_path = custody / "reviewer.ed25519.pub"
    assert private_path.is_file()
    assert public_path.is_file()
    assert private_path.read_bytes() == winner_bytes["private"]
    assert public_path.read_bytes() == winner_bytes["public"]
    assert stat.S_IMODE(private_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(public_path.stat().st_mode) == 0o644


def test_losing_exclusive_create_on_public_key_unlinks_only_private_created_by_loser(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """If public key already exists when opening exclusively, unlink only our new private key."""

    custody = tmp_path / "custody"
    public_path = custody / "reviewer.ed25519.pub"
    private_path = custody / "reviewer.ed25519"
    winner_pub = b"ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIwinner playbill:reviewer\n"
    real_exclusive_write = keys._exclusive_write

    def racing_exclusive_write(
        path: Path, content: bytes, mode: int, *, dir_fd: int | None = None
    ) -> None:
        if path == public_path and not public_path.exists():
            real_exclusive_write(public_path, winner_pub, 0o644, dir_fd=dir_fd)
        real_exclusive_write(path, content, mode, dir_fd=dir_fd)

    monkeypatch.setattr(keys, "_exclusive_write", racing_exclusive_write)

    with pytest.raises(SigningKeyError, match="refusing to overwrite existing key material") as exc:
        keys.generate_client_principal_key(
            custody,
            principal_id="reviewer",
            kind="ordinary",
            forbidden_roots=(),
        )
    assert isinstance(exc.value.__cause__, FileExistsError)
    assert not private_path.exists()
    assert public_path.is_file()
    assert public_path.read_bytes() == winner_pub


def test_partial_write_failure_cleans_up_files_created_by_this_invocation(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """If writing fails after O_EXCL creates a file, only files created by this call are removed."""

    custody = tmp_path / "custody"
    real_write = os.write
    calls = 0

    def fail_second_write(fd: int, data: object) -> int:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("simulated disk full")
        return real_write(fd, data)  # type: ignore[arg-type]

    monkeypatch.setattr(os, "write", fail_second_write)

    with pytest.raises(OSError, match="simulated disk full"):
        keys.generate_client_principal_key(
            custody,
            principal_id="reviewer",
            kind="ordinary",
            forbidden_roots=(),
        )
    assert not (custody / "reviewer.ed25519").exists()
    assert not (custody / "reviewer.ed25519.pub").exists()


def test_generate_client_principal_key_refuses_symlinks(tmp_path: Path) -> None:
    """Key generation refuses symlinked custody directories and symlinked key paths."""

    real_dir = tmp_path / "real-dir"
    real_dir.mkdir(mode=0o700)
    os.chmod(real_dir, 0o700)
    link_dir = tmp_path / "link-dir"
    link_dir.symlink_to(real_dir, target_is_directory=True)

    with pytest.raises(SigningKeyError, match="not a real directory"):
        keys.generate_client_principal_key(
            link_dir,
            principal_id="reviewer",
            kind="ordinary",
            forbidden_roots=(),
        )
    assert not list(real_dir.iterdir())

    outside_target = tmp_path / "outside-key"
    (real_dir / "reviewer.ed25519").symlink_to(outside_target)
    with pytest.raises(SigningKeyError, match="refusing to overwrite existing key material"):
        keys.generate_client_principal_key(
            real_dir,
            principal_id="reviewer",
            kind="ordinary",
            forbidden_roots=(),
        )
    assert not outside_target.exists()
    assert (real_dir / "reviewer.ed25519").is_symlink()


def test_key_creation_pins_verified_dir_fd_across_directory_swap(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Swapping the custody path after dir_fd verification must not divert writes or cleanup."""

    custody = tmp_path / "custody"
    moved_away = tmp_path / "original-custody-inode"
    decoy_dir = tmp_path / "decoy"
    decoy_dir.mkdir(mode=0o700)
    os.chmod(decoy_dir, 0o700)

    real_generate = Ed25519PrivateKey.generate

    def swap_directory_during_generate() -> Ed25519PrivateKey:
        # After _open_secure_directory opened custody, swap the pathname to a symlink
        # pointing at decoy_dir. All subsequent writes must stay bound to the original dir_fd.
        custody.rename(moved_away)
        custody.symlink_to(decoy_dir, target_is_directory=True)
        return real_generate()

    monkeypatch.setattr(
        keys.Ed25519PrivateKey, "generate", staticmethod(swap_directory_during_generate)
    )

    keys.generate_client_principal_key(
        custody,
        principal_id="reviewer",
        kind="ordinary",
        forbidden_roots=(),
    )
    assert not list(decoy_dir.iterdir())
    assert (moved_away / "reviewer.ed25519").is_file()
    assert (moved_away / "reviewer.ed25519.pub").is_file()


def test_adopt_client_principal_key_validates_and_reads_via_single_dir_fd(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Adoption opens each key once via the verified dir_fd + O_NOFOLLOW without pathname reopen."""

    custody = tmp_path / "custody"
    generated = keys.generate_client_principal_key(
        custody,
        principal_id="reviewer",
        kind="ordinary",
        forbidden_roots=(),
    )

    opened_key_calls: list[tuple[object, int, int | None]] = []
    real_open = os.open

    def spy_open(path: object, flags: int, mode: int = 0o777, *, dir_fd: int | None = None) -> int:
        fd = real_open(path, flags, mode, dir_fd=dir_fd)  # type: ignore[arg-type]
        if str(path) in {"reviewer.ed25519", "reviewer.ed25519.pub"}:
            opened_key_calls.append((path, flags, dir_fd))
        return fd

    monkeypatch.setattr(os, "open", spy_open)
    monkeypatch.setattr(
        Path,
        "read_bytes",
        lambda _self: pytest.fail("adopt_client_principal_key must not reopen keys via Path"),
    )

    adopted = keys.adopt_client_principal_key(
        custody,
        principal_id="reviewer",
        kind="ordinary",
        forbidden_roots=(),
    )
    assert adopted.principal.public_key == generated.principal.public_key
    assert len(opened_key_calls) == 2
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    nonblock = getattr(os, "O_NONBLOCK", 0)
    for _name, flags, dir_fd in opened_key_calls:
        assert dir_fd is not None
        assert (flags & nofollow) == nofollow
        assert (flags & nonblock) == nonblock


def test_adopt_client_principal_key_rejects_fifo_without_blocking(tmp_path: Path) -> None:
    """Finding #1 P2: FIFO key candidate fails fast via O_NONBLOCK instead of hanging."""

    custody = tmp_path / "fifo-custody"
    custody.mkdir(mode=0o700)
    os.chmod(custody, 0o700)
    os.mkfifo(custody / "reviewer.ed25519", 0o600)
    (custody / "reviewer.ed25519.pub").write_text("ssh-ed25519 AAAA playbill:reviewer\n")

    with pytest.raises(SigningKeyError, match="complete regular key pair"):
        keys.adopt_client_principal_key(
            custody,
            principal_id="reviewer",
            kind="ordinary",
            forbidden_roots=(),
        )


def test_generate_daemon_key_uses_single_dir_fd_for_allowed_signers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Finding #1 P1: daemon keypair and allowed_signers share one verified dir_fd."""

    from contextlib import contextmanager

    creds = tmp_path / "daemon-creds"
    open_dir_calls = 0
    real_open_secure = keys._open_secure_directory

    @contextmanager
    def spy_open_secure(directory: Path, *, create: bool = True):
        nonlocal open_dir_calls
        open_dir_calls += 1
        with real_open_secure(directory, create=create) as fd:
            yield fd

    monkeypatch.setattr(keys, "_open_secure_directory", spy_open_secure)
    material = keys.generate_daemon_key(creds)
    assert open_dir_calls == 1
    assert material.private_key_path.is_file()
    assert material.public_key_path.is_file()
    assert (creds / keys.ALLOWED_SIGNERS_FILE).is_file()
