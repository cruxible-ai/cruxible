"""Ed25519 generation and custody helpers for Cruxible bootstrap."""

from __future__ import annotations

import os
import stat
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

from cruxible_client.contracts.errors import SigningKeyError
from cruxible_client.contracts.types import PrincipalKind, PrincipalRecord

DAEMON_PRIVATE_KEY_FILE = "daemon_ed25519"
DAEMON_PUBLIC_KEY_FILE = "daemon_ed25519.pub"
DAEMON_STAGED_DIR = "staged"
ALLOWED_SIGNERS_FILE = "allowed_signers"


@dataclass(frozen=True)
class GeneratedKeyMaterial:
    """A newly generated key; private path is intentionally not serializable."""

    principal: PrincipalRecord
    private_key_path: Path
    public_key_path: Path
    created_file_identities: tuple[tuple[str, int, int], ...] = ()


@dataclass(frozen=True)
class ClientPrincipalKeyTarget:
    """Validated client-custody paths without creating or adopting key bytes."""

    directory: Path
    principal: PrincipalRecord
    private_key_path: Path
    public_key_path: Path


def _resolved(path: Path) -> Path:
    return path.expanduser().resolve(strict=False)


def _is_within(candidate: Path, root: Path) -> bool:
    return candidate == root or root in candidate.parents


def assert_outside_roots(path: Path, forbidden_roots: Sequence[Path]) -> None:
    """Refuse client key custody inside a workspace or managed instance."""

    resolved = _resolved(path)
    for raw_root in forbidden_roots:
        root = _resolved(raw_root)
        if _is_within(resolved, root):
            raise SigningKeyError(
                "client approval/recovery keys must remain outside workspaces and "
                "managed Cruxible instance storage; "
                f"custody path={str(resolved)!r}, forbidden root={str(root)!r}"
            )


def _key_directory_mode_refusal(path: Path) -> str:
    return (
        f"key directory permissions must exclude group/world access: {path}; repair: "
        f"run `chmod 700 {path}`, or name a directory that does not exist yet and it "
        "is created with mode 0700"
    )


@contextmanager
def _open_secure_directory(path: Path, *, create: bool = True) -> Iterator[int]:
    if path.is_symlink():
        raise SigningKeyError(f"key directory is not a real directory: {path}")
    created = False
    if create and not path.exists():
        try:
            path.mkdir(parents=True, mode=0o700)
            created = True
        except FileExistsError:
            pass
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        dir_fd = os.open(path, dir_flags)
    except OSError as exc:
        raise SigningKeyError(f"key directory is not a real directory: {path}") from exc
    try:
        st = os.fstat(dir_fd)
        if not stat.S_ISDIR(st.st_mode):
            raise SigningKeyError(f"key directory is not a real directory: {path}")
        if created:
            os.fchmod(dir_fd, 0o700)
            st = os.fstat(dir_fd)
        mode = stat.S_IMODE(st.st_mode)
        if mode & 0o077:
            raise SigningKeyError(_key_directory_mode_refusal(path))
        yield dir_fd
    finally:
        os.close(dir_fd)


def _secure_directory(path: Path) -> None:
    with _open_secure_directory(path, create=True):
        pass


def _unlink_at(
    dir_fd: int,
    filename: str,
    *,
    expected_identity: tuple[int, int] | None = None,
) -> bool:
    try:
        st = os.lstat(filename, dir_fd=dir_fd)
    except FileNotFoundError:
        return True
    if not stat.S_ISREG(st.st_mode):
        return False
    if expected_identity is not None and (st.st_dev, st.st_ino) != expected_identity:
        return False
    try:
        os.unlink(filename, dir_fd=dir_fd)
    except FileNotFoundError:
        return True
    return True


def _exists_or_symlink_at(dir_fd: int, filename: str) -> bool:
    try:
        os.lstat(filename, dir_fd=dir_fd)
    except FileNotFoundError:
        return False
    return True


def _exclusive_write(
    path: Path,
    content: bytes,
    mode: int,
    *,
    dir_fd: int | None = None,
) -> tuple[int, int]:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    if dir_fd is None:
        with _open_secure_directory(path.parent, create=False) as verified_dir_fd:
            return _exclusive_write(path, content, mode, dir_fd=verified_dir_fd)
    filename = path.name
    descriptor = os.open(filename, flags, mode, dir_fd=dir_fd)
    identity: tuple[int, int] | None = None
    try:
        try:
            st = os.fstat(descriptor)
            identity = (st.st_dev, st.st_ino)
            os.fchmod(descriptor, mode)
            view = memoryview(content)
            while view:
                written = os.write(descriptor, view)
                view = view[written:]
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    except BaseException:
        _unlink_at(dir_fd, filename, expected_identity=identity)
        raise
    assert identity is not None
    return identity


def _read_regular_file_at(
    dir_fd: int,
    filename: str,
    *,
    display_path: Path,
    require_private_mode: bool,
    missing_message: str,
) -> bytes:
    """Open once via ``dir_fd`` with ``O_NOFOLLOW | O_NONBLOCK``, verify ``fstat``, and read."""

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        descriptor = os.open(filename, flags, dir_fd=dir_fd)
    except OSError as exc:
        raise SigningKeyError(missing_message) from exc
    try:
        st = os.fstat(descriptor)
        if not stat.S_ISREG(st.st_mode):
            raise SigningKeyError(missing_message)
        if require_private_mode and stat.S_IMODE(st.st_mode) & 0o077:
            raise SigningKeyError(
                f"private key permissions must exclude group/world access: {display_path}"
            )
        chunks: list[bytes] = []
        while True:
            chunk = os.read(descriptor, 65536)
            if not chunk:
                break
            chunks.append(chunk)
        return b"".join(chunks)
    except OSError as exc:
        raise SigningKeyError(missing_message) from exc
    finally:
        os.close(descriptor)


def remove_client_principal_key_files(
    directory: Path,
    filenames: Sequence[str],
    *,
    dir_fd: int | None = None,
    expected_identities: Mapping[str, tuple[int, int]] | None = None,
) -> bool:
    """Remove generated regular key files strictly through a verified ``dir_fd``.

    When ``expected_identities`` is provided, every present file in ``filenames``
    must still match its created ``(st_dev, st_ino)`` regular-file identity; if
    either file was replaced inside the same directory, custody is preserved
    untouched and ``False`` is returned.
    """

    if dir_fd is None:
        if directory.is_symlink():
            return False
        dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        try:
            opened_fd = os.open(directory, dir_flags)
        except OSError:
            return False
        try:
            if not stat.S_ISDIR(os.fstat(opened_fd).st_mode):
                return False
            return remove_client_principal_key_files(
                directory,
                filenames,
                dir_fd=opened_fd,
                expected_identities=expected_identities,
            )
        finally:
            os.close(opened_fd)
    if not stat.S_ISDIR(os.fstat(dir_fd).st_mode):
        return False
    valid_names = [
        name for name in filenames if name and "/" not in name and name not in {".", ".."}
    ]
    if expected_identities is not None:
        for name in valid_names:
            expected = expected_identities.get(name)
            if expected is None:
                return False
            try:
                st = os.lstat(name, dir_fd=dir_fd)
            except FileNotFoundError:
                return False
            if not stat.S_ISREG(st.st_mode) or (st.st_dev, st.st_ino) != expected:
                return False
    removed_all = True
    for name in valid_names:
        expected = None if expected_identities is None else expected_identities.get(name)
        if not _unlink_at(dir_fd, name, expected_identity=expected):
            removed_all = False
    return removed_all


def _serialize_private(private_key: Ed25519PrivateKey) -> bytes:
    return private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.OpenSSH,
        encryption_algorithm=serialization.NoEncryption(),
    )


def _serialize_public(private_key: Ed25519PrivateKey, principal_id: str) -> bytes:
    key = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.OpenSSH,
        format=serialization.PublicFormat.OpenSSH,
    )
    return key + f" playbill:{principal_id}\n".encode("utf-8")


def _public_key_hex(private_key: Ed25519PrivateKey) -> str:
    return private_key.public_key().public_bytes_raw().hex()


def _generate_key_material(
    directory: Path,
    *,
    principal_id: str,
    kind: PrincipalKind,
    private_filename: str,
    public_filename: str,
    dir_fd: int | None = None,
    extra_files: Callable[[bytes], Sequence[tuple[str, bytes, int]]] | None = None,
) -> GeneratedKeyMaterial:
    if dir_fd is None:
        with _open_secure_directory(directory, create=True) as opened_fd:
            return _generate_key_material(
                directory,
                principal_id=principal_id,
                kind=kind,
                private_filename=private_filename,
                public_filename=public_filename,
                dir_fd=opened_fd,
                extra_files=extra_files,
            )
    private_path = directory / private_filename
    public_path = directory / public_filename
    if _exists_or_symlink_at(dir_fd, private_filename) or _exists_or_symlink_at(
        dir_fd, public_filename
    ):
        raise SigningKeyError(f"refusing to overwrite existing key material for {principal_id}")
    private_key = Ed25519PrivateKey.generate()
    public_bytes = _serialize_public(private_key, principal_id)
    created: list[tuple[str, tuple[int, int]]] = []
    try:
        priv_id = _exclusive_write(
            private_path, _serialize_private(private_key), 0o600, dir_fd=dir_fd
        )
        created.append((private_filename, priv_id))
        pub_id = _exclusive_write(public_path, public_bytes, 0o644, dir_fd=dir_fd)
        created.append((public_filename, pub_id))
        if extra_files is not None:
            for extra_name, extra_bytes, extra_mode in extra_files(public_bytes):
                extra_id = _exclusive_write(
                    directory / extra_name, extra_bytes, extra_mode, dir_fd=dir_fd
                )
                created.append((extra_name, extra_id))
    except FileExistsError as exc:
        for filename, identity in reversed(created):
            _unlink_at(dir_fd, filename, expected_identity=identity)
        raise SigningKeyError(
            f"refusing to overwrite existing key material for {principal_id}"
        ) from exc
    except BaseException:
        for filename, identity in reversed(created):
            _unlink_at(dir_fd, filename, expected_identity=identity)
        raise
    return GeneratedKeyMaterial(
        principal=PrincipalRecord(
            principal_id=principal_id,
            public_key=_public_key_hex(private_key),
            kind=kind,
        ),
        private_key_path=private_path,
        public_key_path=public_path,
        created_file_identities=tuple((name, dev, ino) for name, (dev, ino) in created),
    )


def _allowed_signers_content(public_bytes: bytes) -> bytes:
    public_fields = public_bytes.split()
    if len(public_fields) < 2:
        raise SigningKeyError("generated daemon public key is malformed")
    return b"daemon " + b" ".join(public_fields[:2]) + b"\n"


def generate_daemon_key(credentials_directory: Path) -> GeneratedKeyMaterial:
    """Generate the one instance-specific Git signing key in managed custody."""

    def _allowed_signers_entry(public_bytes: bytes) -> Sequence[tuple[str, bytes, int]]:
        return ((ALLOWED_SIGNERS_FILE, _allowed_signers_content(public_bytes), 0o600),)

    return _generate_key_material(
        credentials_directory,
        principal_id="daemon",
        kind="daemon",
        private_filename=DAEMON_PRIVATE_KEY_FILE,
        public_filename=DAEMON_PUBLIC_KEY_FILE,
        extra_files=_allowed_signers_entry,
    )


def _staged_daemon_filenames(public_key_hex: str) -> tuple[str, str]:
    normalized = public_key_hex.strip().lower()
    if len(normalized) != 64 or any(c not in "0123456789abcdef" for c in normalized):
        raise SigningKeyError("staged daemon public key must be 32 bytes of lowercase hex")
    return f"{normalized}.ed25519", f"{normalized}.ed25519.pub"


def _atomic_replace_at(
    dir_fd: int,
    filename: str,
    content: bytes,
    mode: int,
) -> None:
    """Atomically write ``filename`` under ``dir_fd`` via temp file + fsync + replace."""

    import secrets as _secrets

    tmp_name = f".{filename}.tmp-{os.getpid()}-{_secrets.token_hex(8)}"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(tmp_name, flags, mode, dir_fd=dir_fd)
    identity: tuple[int, int] | None = None
    try:
        try:
            st = os.fstat(descriptor)
            identity = (st.st_dev, st.st_ino)
            os.fchmod(descriptor, mode)
            view = memoryview(content)
            while view:
                written = os.write(descriptor, view)
                view = view[written:]
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        os.replace(tmp_name, filename, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
    except BaseException:
        _unlink_at(dir_fd, tmp_name, expected_identity=identity)
        raise


def stage_daemon_successor_key(credentials_directory: Path) -> GeneratedKeyMaterial:
    """Generate and stage a fresh Ed25519 successor daemon key inside managed custody."""

    staged_dir = credentials_directory / DAEMON_STAGED_DIR
    with _open_secure_directory(credentials_directory, create=False) as creds_fd:
        with _open_secure_directory(staged_dir, create=True) as dir_fd:
            private_key = Ed25519PrivateKey.generate()
            pub_hex = _public_key_hex(private_key)
            priv_name, pub_name = _staged_daemon_filenames(pub_hex)
            private_path = staged_dir / priv_name
            public_path = staged_dir / pub_name
            if _exists_or_symlink_at(dir_fd, priv_name) or _exists_or_symlink_at(dir_fd, pub_name):
                raise SigningKeyError("refusing to overwrite existing staged daemon key material")
            public_bytes = _serialize_public(private_key, "daemon")
            created: list[tuple[str, tuple[int, int]]] = []
            try:
                priv_id = _exclusive_write(
                    private_path, _serialize_private(private_key), 0o600, dir_fd=dir_fd
                )
                created.append((priv_name, priv_id))
                pub_id = _exclusive_write(public_path, public_bytes, 0o644, dir_fd=dir_fd)
                created.append((pub_name, pub_id))
            except BaseException:
                for filename, identity in reversed(created):
                    _unlink_at(dir_fd, filename, expected_identity=identity)
                raise
            os.fsync(dir_fd)
        os.fsync(creds_fd)
    return GeneratedKeyMaterial(
        principal=PrincipalRecord(
            principal_id="daemon",
            algorithm="ed25519-v1",
            public_key=pub_hex,
            kind="daemon",
            status="active",
        ),
        private_key_path=private_path,
        public_key_path=public_path,
        created_file_identities=tuple((name, dev, ino) for name, (dev, ino) in created),
    )


def remove_staged_daemon_key(credentials_directory: Path, public_key_hex: str) -> None:
    """Best-effort removal of one staged successor daemon key pair."""

    staged_dir = credentials_directory / DAEMON_STAGED_DIR
    if not staged_dir.exists() or staged_dir.is_symlink():
        return
    priv_name, pub_name = _staged_daemon_filenames(public_key_hex)
    remove_client_principal_key_files(staged_dir, (priv_name, pub_name))


def verify_staged_daemon_key(
    credentials_directory: Path, public_key_hex: str
) -> tuple[bytes, bytes]:
    """Read and verify a staged successor daemon key pair matches ``public_key_hex``."""

    staged_dir = credentials_directory / DAEMON_STAGED_DIR
    priv_name, pub_name = _staged_daemon_filenames(public_key_hex)
    missing = f"staged daemon successor key for {public_key_hex[:12]} is missing or invalid"
    if not staged_dir.exists():
        raise SigningKeyError(missing)
    with _open_secure_directory(staged_dir, create=False) as dir_fd:
        private_bytes = _read_regular_file_at(
            dir_fd,
            priv_name,
            display_path=staged_dir / priv_name,
            require_private_mode=True,
            missing_message=missing,
        )
        public_bytes = _read_regular_file_at(
            dir_fd,
            pub_name,
            display_path=staged_dir / pub_name,
            require_private_mode=False,
            missing_message=missing,
        )
    if public_key_hex_from_private_bytes(private_bytes) != public_key_hex:
        raise SigningKeyError("staged daemon private key does not match its expected public key")
    if raw_public_key_hex_from_openssh(public_bytes) != public_key_hex:
        raise SigningKeyError("staged daemon public key does not match its expected public key")
    return private_bytes, public_bytes


def has_any_staged_daemon_keys(credentials_directory: Path) -> bool:
    """Whether ``credentials/staged`` exists and contains any staged daemon key entries."""

    staged_dir = credentials_directory / DAEMON_STAGED_DIR
    try:
        if staged_dir.is_symlink() or not staged_dir.is_dir():
            return False
        with os.scandir(staged_dir) as entries:
            return any(True for _ in entries)
    except OSError:
        return False


def has_staged_daemon_key(credentials_directory: Path, public_key_hex: str) -> bool:
    """Whether a valid staged successor daemon key matching ``public_key_hex`` is present."""

    try:
        verify_staged_daemon_key(credentials_directory, public_key_hex)
    except SigningKeyError:
        return False
    return True


def daemon_private_public_key_hex(credentials_directory: Path) -> str:
    """Return the raw Ed25519 public key hex derived from the active daemon private key."""

    private_key_path = credentials_directory / DAEMON_PRIVATE_KEY_FILE
    with _open_secure_directory(credentials_directory, create=False) as dir_fd:
        private_bytes = _read_regular_file_at(
            dir_fd,
            DAEMON_PRIVATE_KEY_FILE,
            display_path=private_key_path,
            require_private_mode=True,
            missing_message="managed daemon private key must be a regular file",
        )
    return public_key_hex_from_private_bytes(private_bytes)


def validate_daemon_key_files(credentials_directory: Path) -> str:
    """Validate managed daemon key files (nonsymlink, 0600 private, matching public key)."""

    private_key_path = credentials_directory / DAEMON_PRIVATE_KEY_FILE
    public_key_path = credentials_directory / DAEMON_PUBLIC_KEY_FILE
    allowed_signers_path = credentials_directory / ALLOWED_SIGNERS_FILE
    with _open_secure_directory(credentials_directory, create=False) as dir_fd:
        private_bytes = _read_regular_file_at(
            dir_fd,
            DAEMON_PRIVATE_KEY_FILE,
            display_path=private_key_path,
            require_private_mode=True,
            missing_message="managed daemon private key must be a regular file",
        )
        public_bytes = _read_regular_file_at(
            dir_fd,
            DAEMON_PUBLIC_KEY_FILE,
            display_path=public_key_path,
            require_private_mode=False,
            missing_message="managed daemon public key must be a regular file",
        )
        allowed_bytes = _read_regular_file_at(
            dir_fd,
            ALLOWED_SIGNERS_FILE,
            display_path=allowed_signers_path,
            require_private_mode=False,
            missing_message="managed allowed signers must be a regular file",
        )
    priv_pub_hex = public_key_hex_from_private_bytes(private_bytes)
    pub_hex = raw_public_key_hex_from_openssh(public_bytes)
    if priv_pub_hex != pub_hex:
        raise SigningKeyError("daemon private key does not match daemon public key")
    matches = [
        b" ".join(fields[1:3])
        for line in allowed_bytes.splitlines()
        if len(fields := line.split()) >= 3 and fields[0] == b"daemon"
    ]
    if len(matches) != 1 or raw_public_key_hex_from_openssh(matches[0]) != pub_hex:
        raise SigningKeyError("allowed signers does not match the managed daemon public key")
    return pub_hex


def promote_staged_daemon_key(credentials_directory: Path, expected_public_key_hex: str) -> None:
    """Atomically promote a staged successor daemon key to active custody.

    Idempotent: if active custody already holds ``expected_public_key_hex``,
    any leftover staged copy for it is removed and the call returns cleanly.
    """

    try:
        active_hex = validate_daemon_key_files(credentials_directory)
    except SigningKeyError:
        active_hex = ""
    if active_hex == expected_public_key_hex:
        remove_staged_daemon_key(credentials_directory, expected_public_key_hex)
        return
    private_bytes, public_bytes = verify_staged_daemon_key(
        credentials_directory, expected_public_key_hex
    )
    allowed_bytes = _allowed_signers_content(public_bytes)
    with _open_secure_directory(credentials_directory, create=False) as dir_fd:
        _atomic_replace_at(dir_fd, DAEMON_PRIVATE_KEY_FILE, private_bytes, 0o600)
        _atomic_replace_at(dir_fd, DAEMON_PUBLIC_KEY_FILE, public_bytes, 0o644)
        _atomic_replace_at(dir_fd, ALLOWED_SIGNERS_FILE, allowed_bytes, 0o600)
        os.fsync(dir_fd)
    remove_staged_daemon_key(credentials_directory, expected_public_key_hex)


def generate_client_principal_key(
    key_directory: Path,
    *,
    principal_id: str,
    kind: PrincipalKind,
    forbidden_roots: Sequence[Path],
    dir_fd: int | None = None,
) -> GeneratedKeyMaterial:
    """Generate a client-held approval/recovery key outside daemon storage."""

    if principal_id == "daemon" or kind == "daemon":
        raise SigningKeyError("client keys cannot claim daemon identity or kind")
    assert_outside_roots(key_directory, forbidden_roots)
    # Validate identifier and sorted roles before using either in a filename.
    placeholder = PrincipalRecord(
        principal_id=principal_id,
        public_key="0" * 64,
        kind=kind,
    )
    return _generate_key_material(
        key_directory,
        principal_id=placeholder.principal_id,
        kind=placeholder.kind,
        private_filename=f"{placeholder.principal_id}.ed25519",
        public_filename=f"{placeholder.principal_id}.ed25519.pub",
        dir_fd=dir_fd,
    )


def preview_client_principal(
    key_directory: Path,
    *,
    principal_id: str,
    kind: PrincipalKind,
    forbidden_roots: Sequence[Path],
) -> PrincipalRecord:
    """The record a key generation would register, with nothing written (R12 preview).

    The custody target is validated exactly as generation validates it, and the
    record carries a fresh in-memory public key that is never stored: a preview
    evaluates the same principal change, and the real generation then makes the
    key the commit registers.
    """

    target = validate_client_principal_key_target(
        key_directory,
        principal_id=principal_id,
        kind=kind,
        forbidden_roots=forbidden_roots,
        require_absent=True,
    )
    return target.principal.model_copy(
        update={"public_key": _public_key_hex(Ed25519PrivateKey.generate())}
    )


def validate_client_principal_key_target(
    key_directory: Path,
    *,
    principal_id: str,
    kind: PrincipalKind,
    forbidden_roots: Sequence[Path],
    require_absent: bool = False,
    check_entries: bool = True,
) -> ClientPrincipalKeyTarget:
    """Validate one custody target without creating directories or key material."""

    if principal_id == "daemon" or kind == "daemon":
        raise SigningKeyError("client keys cannot claim daemon identity or kind")
    expanded = key_directory.expanduser()
    directory = _resolved(key_directory)
    assert_outside_roots(directory, forbidden_roots)
    principal = PrincipalRecord(
        principal_id=principal_id,
        public_key="0" * 64,
        kind=kind,
    )
    if expanded.is_symlink():
        raise SigningKeyError(f"key directory is not a real directory: {expanded}")
    private_key_path = directory / f"{principal.principal_id}.ed25519"
    public_key_path = directory / f"{principal.principal_id}.ed25519.pub"
    if directory.exists():
        if directory.is_symlink() or not directory.is_dir():
            raise SigningKeyError(f"key directory is not a real directory: {directory}")
        if stat.S_IMODE(directory.lstat().st_mode) & 0o077:
            raise SigningKeyError(_key_directory_mode_refusal(directory))
        if check_entries:
            for path in (private_key_path, public_key_path):
                try:
                    entry_stat = os.lstat(path)
                except FileNotFoundError:
                    continue
                if require_absent:
                    raise SigningKeyError(
                        f"refusing to overwrite existing key material for {principal_id}"
                    )
                if not stat.S_ISREG(entry_stat.st_mode):
                    raise SigningKeyError(f"key path is not a regular file: {path}")
    return ClientPrincipalKeyTarget(
        directory=directory,
        principal=principal,
        private_key_path=private_key_path,
        public_key_path=public_key_path,
    )


def adopt_client_principal_key(
    key_directory: Path,
    *,
    principal_id: str,
    kind: PrincipalKind,
    forbidden_roots: Sequence[Path],
    dir_fd: int | None = None,
) -> GeneratedKeyMaterial:
    """Load one exact complete client key pair after an external retry receipt check."""

    target = validate_client_principal_key_target(
        key_directory,
        principal_id=principal_id,
        kind=kind,
        forbidden_roots=forbidden_roots,
        check_entries=False,
    )
    missing_msg = f"retry adoption requires a complete regular key pair for {principal_id}"
    if dir_fd is None:
        with _open_secure_directory(target.directory, create=False) as opened_fd:
            private_content = _read_regular_file_at(
                opened_fd,
                target.private_key_path.name,
                display_path=target.private_key_path,
                require_private_mode=True,
                missing_message=missing_msg,
            )
            public_content = _read_regular_file_at(
                opened_fd,
                target.public_key_path.name,
                display_path=target.public_key_path,
                require_private_mode=False,
                missing_message=missing_msg,
            )
    else:
        private_content = _read_regular_file_at(
            dir_fd,
            target.private_key_path.name,
            display_path=target.private_key_path,
            require_private_mode=True,
            missing_message=missing_msg,
        )
        public_content = _read_regular_file_at(
            dir_fd,
            target.public_key_path.name,
            display_path=target.public_key_path,
            require_private_mode=False,
            missing_message=missing_msg,
        )
    private_public = public_key_hex_from_private_bytes(private_content)
    public_hex = raw_public_key_hex_from_openssh(public_content)
    if private_public != public_hex:
        raise SigningKeyError("client public/private key pair does not correspond")
    return GeneratedKeyMaterial(
        principal=target.principal.model_copy(update={"public_key": public_hex}),
        private_key_path=target.private_key_path,
        public_key_path=target.public_key_path,
    )


def public_key_hex_from_private_bytes(content: bytes) -> str:
    """Parse an unencrypted OpenSSH Ed25519 private key from bytes and return its public hex."""

    try:
        private_key = serialization.load_ssh_private_key(content, password=None)
    except ValueError as exc:
        raise SigningKeyError("daemon private key is missing or unreadable") from exc
    if not isinstance(private_key, Ed25519PrivateKey):
        raise SigningKeyError("Cruxible requires an Ed25519 daemon private key")
    return _public_key_hex(private_key)


def public_key_hex_from_private_file(path: Path) -> str:
    """Load an unencrypted OpenSSH Ed25519 key via one ``O_NOFOLLOW | O_NONBLOCK`` fd."""

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        descriptor = os.open(path, flags)
    except OSError as exc:
        raise SigningKeyError("daemon private key is missing or unreadable") from exc
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise SigningKeyError("daemon private key is missing or unreadable")
        chunks: list[bytes] = []
        while True:
            chunk = os.read(descriptor, 65536)
            if not chunk:
                break
            chunks.append(chunk)
        content = b"".join(chunks)
    except OSError as exc:
        raise SigningKeyError("daemon private key is missing or unreadable") from exc
    finally:
        os.close(descriptor)
    return public_key_hex_from_private_bytes(content)


def raw_public_key_hex_from_openssh(content: bytes) -> str:
    """Parse one OpenSSH Ed25519 public key without accepting another algorithm."""

    fields = content.split()
    if len(fields) < 2:
        raise SigningKeyError("OpenSSH public key is malformed")
    try:
        public_key = serialization.load_ssh_public_key(b" ".join(fields[:2]))
    except ValueError as exc:
        raise SigningKeyError("OpenSSH public key is malformed") from exc
    if not isinstance(public_key, Ed25519PublicKey):
        raise SigningKeyError("Cruxible requires an Ed25519 public key")
    return public_key.public_bytes_raw().hex()


__all__ = [
    "ALLOWED_SIGNERS_FILE",
    "DAEMON_PRIVATE_KEY_FILE",
    "DAEMON_PUBLIC_KEY_FILE",
    "DAEMON_STAGED_DIR",
    "GeneratedKeyMaterial",
    "ClientPrincipalKeyTarget",
    "adopt_client_principal_key",
    "assert_outside_roots",
    "generate_client_principal_key",
    "generate_daemon_key",
    "has_any_staged_daemon_keys",
    "has_staged_daemon_key",
    "preview_client_principal",
    "promote_staged_daemon_key",
    "public_key_hex_from_private_bytes",
    "public_key_hex_from_private_file",
    "raw_public_key_hex_from_openssh",
    "remove_client_principal_key_files",
    "remove_staged_daemon_key",
    "stage_daemon_successor_key",
    "validate_client_principal_key_target",
    "validate_daemon_key_files",
    "verify_staged_daemon_key",
]
