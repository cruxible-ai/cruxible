"""Inert content-addressed body storage with explicit read authorization."""

from __future__ import annotations

import ctypes
import errno
import hashlib
import heapq
import os
import re
import stat
import sys
import threading
import weakref
from collections import OrderedDict
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from cruxible_client.contracts.canonical import CasDigest
from cruxible_client.contracts.cas_contracts import (
    BodyAccessContext,
    BodyProjectionProtocol,
    CasObjectMetadata,
    digest_bytes,
)
from cruxible_client.contracts.errors import CasError
from cruxible_core.storage.capture_envelope_index import ENVELOPE_HEAD, CaptureEnvelopeIndex
from cruxible_core.storage.landing_log import (
    CREATE_RETRIES,
    BodyState,
    LandingLog,
    damage_seen,
    parent_linked,
)
from cruxible_core.storage.preview_fence import is_previewing

# Objects already hashed against their address, with the file identity observed
# when they were: (device, inode, size, mtime, ctime). Bytes are reused without
# re-hashing only when one open descriptor shows that same identity before and
# after the read, so the file read is the file hashed and was not written since.
_VERIFIED_CAPACITY = 65536
_VERIFIED: OrderedDict[tuple[str, str], tuple[int, int, int, int, int]] = OrderedDict()
_VERIFIED_LOCK = threading.Lock()


def _after_fork_in_child() -> None:
    # A lock held by another thread at fork time is never released in the child.
    global _VERIFIED_LOCK
    _VERIFIED_LOCK = threading.Lock()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_after_fork_in_child)


def _file_identity(metadata: os.stat_result) -> tuple[int, int, int, int, int]:
    return (
        metadata.st_dev,
        metadata.st_ino,
        metadata.st_size,
        metadata.st_mtime_ns,
        metadata.st_ctime_ns,
    )


def _read_descriptor(
    name: str, *, dir_fd: int, nonblock: bool = False
) -> tuple[os.stat_result, bytes, os.stat_result] | None:
    """Read one regular file through a single descriptor, with its identity around the read."""

    flags = os.O_RDONLY | os.O_NOFOLLOW | (os.O_NONBLOCK if nonblock else 0)
    try:
        descriptor = os.open(name, flags, dir_fd=dir_fd)
    except OSError:
        return None
    try:
        before = os.fstat(descriptor)
        if not stat.S_ISREG(before.st_mode):
            return None
        chunks = []
        while chunk := os.read(descriptor, 1 << 20):
            chunks.append(chunk)
        after = os.fstat(descriptor)
    except OSError:
        return None
    finally:
        os.close(descriptor)
    return before, b"".join(chunks), after


_HEX_PREFIX = re.compile(r"[0-9a-f]{0,64}")
_SHARD_NAME = re.compile(r"[0-9a-f]{2}")
_OBJECT_NAME = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True)
class CasScan:
    """One bounded scan of stored digests: what matched, and whether it finished."""

    digests: tuple[str, ...]
    complete: bool
    examined: int
    nearest: tuple[str, ...] = ()


def _shared_length(name: str, prefix: str) -> int:
    length = 0
    while length < min(len(name), len(prefix)) and name[length] == prefix[length]:
        length += 1
    return length


def _ranked(closest: list[tuple[int, str]]) -> tuple[str, ...]:
    return tuple(
        digest for _shared, digest in sorted(closest, key=lambda item: (-item[0], item[1]))
    )


def _sync_filesystem(descriptor: int) -> bool:
    """Flush one filesystem on Linux; False only when syncfs is unsupported."""
    libc = ctypes.CDLL(None, use_errno=True)
    syncfs = getattr(libc, "syncfs", None)
    if syncfs is None:
        return False
    syncfs.argtypes = [ctypes.c_int]
    syncfs.restype = ctypes.c_int
    if syncfs(descriptor) != 0:
        error = ctypes.get_errno()
        if error in {errno.ENOSYS, errno.ENOTSUP}:
            return False
        raise OSError(error, os.strerror(error))
    return True


_OBJECT_UNAVAILABLE_ERRORS = frozenset(
    {
        "CAS object is missing",
        "CAS object must be a regular file",
        "CAS object cannot be read",
        "CAS object bytes do not match their content address",
    }
)


def object_unavailable(error: CasError) -> bool:
    """Only physical object failures, never access, custody or landing-log errors."""

    return str(error) in _OBJECT_UNAVAILABLE_ERRORS


class ContentAddressedBodyStore:
    """Managed SHA-256 body store; storing bytes grants no canonical authority.

    The algorithm directory is validated once and then held open. Every shard
    and object is reached relative to that descriptor, never refusing to follow
    a symlink, so no later change to the directory's ancestors -- a directory
    moved away and replaced by a symlink -- can redirect a read or a write: the
    store keeps addressing exactly the directory it validated.
    """

    def __init__(self, root: Path, *, reservation_root: Path | None = None) -> None:
        if root.is_symlink() or not root.is_dir():
            raise CasError("CAS root must be an existing regular directory")
        self.root = root.resolve(strict=True)
        self.reservation_root = (
            root.parent / "leases" / "procedure-material"
            if reservation_root is None
            else reservation_root
        )
        algorithm = self.root / "sha256"
        algorithm.mkdir(mode=0o700, exist_ok=True)
        named = algorithm.lstat()
        if not stat.S_ISDIR(named.st_mode):
            raise CasError("CAS algorithm directory is not trustworthy")
        # chmod changes ctime even when the mode is already correct. Inspect
        # before opening so restrictive modes (including 000) still repair.
        if stat.S_IMODE(named.st_mode) != 0o700:
            os.chmod(algorithm, 0o700)
        self._algorithm_root = algorithm.resolve(strict=True)
        descriptor = os.open(self._algorithm_root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            opened, named = os.fstat(descriptor), self._algorithm_root.lstat()
            if (opened.st_dev, opened.st_ino) != (named.st_dev, named.st_ino):
                raise CasError("CAS algorithm directory changed while it was opened")
        except BaseException:
            os.close(descriptor)
            raise
        self._root_fd = descriptor
        self._durable: set[str] = set()
        self._durability_lock = threading.RLock()
        weakref.finalize(self, os.close, descriptor)
        # Retain namespace parents too: flushing may never resolve a moved or
        # replaced ancestor by path, just as body reads and publication may not.
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        cas_directory = os.open("..", flags, dir_fd=descriptor)
        weakref.finalize(self, os.close, cas_directory)
        instance_directory = os.open("..", flags, dir_fd=cas_directory)
        weakref.finalize(self, os.close, instance_directory)
        self._namespace_fds = (cas_directory, instance_directory)
        # Opening the store mints the log over objects it does not yet name, and
        # settles any landing a writer left unfinished.
        self.landings.ensure()
        self.landings.reconcile()

    @property
    def capture_envelopes(self) -> CaptureEnvelopeIndex:
        """Every stored Capture envelope by the contract it names (an index, not a walk)."""

        return CaptureEnvelopeIndex(self)

    @property
    def landings(self) -> LandingLog:
        """The sequenced log of every evidence body that lands and every erase."""

        return LandingLog(self)

    @staticmethod
    def digest_bytes(content: bytes) -> CasDigest:
        return digest_bytes(content)

    @staticmethod
    def _names(digest: str) -> tuple[str, str]:
        value = CasDigest.from_tagged(digest).value
        return value[:2], value

    def _path(self, digest: str) -> Path:
        """Where an object is named on disk, for diagnostics; access never uses it."""

        shard, name = self._names(digest)
        return self._algorithm_root / shard / name

    def _shard(self, shard: str, *, create: bool = False) -> int | None:
        """Open one shard directory relative to the held algorithm directory."""

        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        if not create:
            try:
                return os.open(shard, flags, dir_fd=self._root_fd)
            except FileNotFoundError:
                return None
            except OSError as exc:
                raise CasError("CAS shard directory is not trustworthy") from exc
        # Create first to avoid a failed open for a new shard. An ENOENT from
        # either operation while its held parent is linked is the existing
        # bounded macOS concurrent-create retry, shared by every publication.
        for attempt in range(CREATE_RETRIES + 1):
            try:
                os.mkdir(shard, 0o700, dir_fd=self._root_fd)
            except FileExistsError:
                pass
            except FileNotFoundError as exc:
                if attempt < CREATE_RETRIES and parent_linked(self._root_fd):
                    continue
                raise CasError("CAS shard directory could not be created") from exc
            except OSError as exc:
                raise CasError("CAS shard directory could not be created") from exc
            try:
                return os.open(shard, flags, dir_fd=self._root_fd)
            except FileNotFoundError as exc:
                if attempt < CREATE_RETRIES and parent_linked(self._root_fd):
                    continue
                raise CasError("CAS shard directory is not trustworthy") from exc
            except OSError as exc:
                raise CasError("CAS shard directory is not trustworthy") from exc
        raise AssertionError("bounded shard creation did not return")  # pragma: no cover

    def _object_status(self, digest: str) -> os.stat_result | None:
        shard, name = self._names(digest)
        descriptor = self._shard(shard)
        if descriptor is None:
            return None
        try:
            status = os.stat(name, dir_fd=descriptor, follow_symlinks=False)
        except FileNotFoundError:
            status = None
        finally:
            os.close(descriptor)
        return status

    def peek(self, digest: str, length: int) -> bytes:
        """The first ``length`` bytes of one object, UNVERIFIED: for classifying only.

        Nothing read here is trusted; a caller that keeps an object reads it
        again through ``read``, which verifies every byte against the address.
        """

        shard, name = self._names(digest)
        directory = self._shard(shard)
        if directory is None:
            return b""
        try:
            try:
                descriptor = os.open(
                    name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory
                )
            except FileNotFoundError:
                return b""
            except OSError:
                return b""
        finally:
            os.close(directory)
        try:
            before = os.fstat(descriptor)
            if not stat.S_ISREG(before.st_mode):
                return b""
            head = os.read(descriptor, length)
            return head
        except OSError:
            return b""
        finally:
            os.close(descriptor)

    def scan(self, hex_prefix: str = "", *, budget: int, nearest: int = 0) -> CasScan:
        """Stored digests starting with ``hex_prefix``, examining at most ``budget`` names.

        Objects are sharded by their first two hex digits, so a prefix of two or
        more names one shard and a shorter one the shards it opens. Entries are
        streamed, never listed whole: the scan stops after ``budget`` entries and
        says so (``complete`` is False), so a caller never mistakes a partial
        scan for the whole store. ``nearest`` keeps that many of the examined
        digests sharing the longest prefix with ``hex_prefix``, in the same pass.
        """

        if not _HEX_PREFIX.fullmatch(hex_prefix):
            raise CasError("a digest prefix is lowercase hex")
        found: list[str] = []
        closest: list[tuple[int, str]] = []
        examined = 0
        shards = (
            [hex_prefix[:2]]
            if len(hex_prefix) >= 2
            else sorted(
                name
                for name in os.listdir(self._root_fd)
                if _SHARD_NAME.fullmatch(name) and name.startswith(hex_prefix)
            )
        )
        for shard in shards:
            descriptor = self._shard(shard)
            if descriptor is None:
                continue
            try:
                with os.scandir(descriptor) as entries:
                    for entry in entries:
                        if examined >= budget:
                            return CasScan(
                                digests=tuple(sorted(found)),
                                complete=False,
                                examined=examined,
                                nearest=_ranked(closest),
                            )
                        examined += 1
                        name = entry.name
                        if not _OBJECT_NAME.fullmatch(name) or not name.startswith(shard):
                            continue
                        if name.startswith(hex_prefix):
                            found.append("sha256:" + name)
                        elif nearest:
                            shared = _shared_length(name, hex_prefix)
                            item = (shared, "sha256:" + name)
                            if len(closest) < nearest:
                                heapq.heappush(closest, item)
                            elif item > closest[0]:
                                heapq.heapreplace(closest, item)
            finally:
                os.close(descriptor)
        return CasScan(
            digests=tuple(sorted(found)),
            complete=True,
            examined=examined,
            nearest=_ranked(closest),
        )

    def file_identity(self, digest: str) -> tuple[int, int, int, int, int] | None:
        """The stored object's file identity, or None when it is absent."""

        status = self._object_status(digest)
        return None if status is None else _file_identity(status)

    def verified_identity(self, digest: str) -> tuple[int, int, int, int, int] | None:
        """Last verified identity, for the sweep's baseline; never inspect the file.

        This is an observation, not a presence or integrity check. A cold process
        may have none; the sweep then verifies that body on its next pass.
        """

        with _VERIFIED_LOCK:
            return _VERIFIED.get(self._memo_key(digest))

    def store(
        self, content: bytes, *, journal_payload: bool = False, best_effort: bool = False
    ) -> CasObjectMetadata:
        """Durably store inert bytes, idempotently, under their exact digest.

        A new body is logged as a landing (``landings``), before the object is
        written and again after, unless it is a journal record's payload: such a
        body is reachable only through the record that names it, appended after
        it lands, so its arrival alone changes no verdict input.
        """

        digest = self.digest_bytes(content)
        # Before the object exists: a stored envelope is never missing from the index.
        if content.startswith(ENVELOPE_HEAD):
            self.capture_envelopes.note(digest.tagged, content)
        shard, name = self._names(digest.tagged)
        durable = not (journal_payload or best_effort)
        directory = self._shard(shard, create=True)
        assert directory is not None
        try:
            os.fchmod(directory, 0o700)
            try:
                existing = os.stat(name, dir_fd=directory, follow_symlinks=False)
            except FileNotFoundError:
                existing = None
            if existing is not None:
                self._held(digest.tagged, existing)
                if durable:
                    self.flush_cited((digest.tagged,), filesystem=False)
                if not journal_payload:
                    # A retry after an interrupted landing: publish its completion;
                    # a body that arrived as a journal payload: log it now.
                    self.landings.reconcile(digest.tagged)
                    self.landings.ensure_landed(digest.tagged, sync=durable)
            elif journal_payload:
                self._publish(directory, name, content, digest.tagged)
            else:
                with self.landings.operation(digest.tagged, "store", sync=durable):
                    self._publish(directory, name, content, digest.tagged)
                    if durable:
                        self.flush_cited((digest.tagged,), filesystem=False)
        finally:
            os.close(directory)
        return CasObjectMetadata(
            digest=digest.tagged,
            present=True,
            byte_length=len(content),
            redacted=False,
        )

    def flush_cited(self, digests: Sequence[str], *, filesystem: bool = True) -> None:
        """One acceptance barrier over its cited bodies, never the stored population.

        Linux syncfs covers the instance filesystem (including Git objects and
        CAS ancestor entries). Other platforms flush each new body and touched
        namespace once; Git already flushes its objects before main publication.
        A failed barrier never marks a body durable and must leave main unmoved.
        """
        with self._durability_lock:
            pending = tuple(dict.fromkeys(d for d in digests if d not in self._durable))
            if filesystem and sys.platform == "linux":
                # Do not bless missing/corrupt citations even when syncfs succeeds.
                for digest in pending:
                    if not self.verify(digest):
                        raise CasError("accepted citation is unavailable")
                descriptor = self._namespace_fds[1]
                # A mounted CAS on another filesystem uses the file fallback;
                # a syncfs of the instance filesystem would not cover its bytes.
                synced = os.fstat(descriptor).st_dev == os.fstat(
                    self._root_fd
                ).st_dev and _sync_filesystem(descriptor)
                if synced:
                    self._durable.update(pending)
                    return
            shards: dict[str, list[str]] = {}
            for digest in pending:
                shard, name = self._names(digest)
                shards.setdefault(shard, []).append(name)
            for shard, names in shards.items():
                directory = self._shard(shard)
                if directory is None:
                    raise CasError("accepted citation is unavailable")
                try:
                    for name in names:
                        digest = "sha256:" + name
                        if not self.verify(digest):
                            raise CasError("accepted citation is unavailable")
                        descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=directory)
                        try:
                            os.fsync(descriptor)
                        finally:
                            os.close(descriptor)
                    os.fsync(directory)
                finally:
                    os.close(directory)
            if pending:
                # shard -> algorithm -> cas -> instance; best-effort writes may
                # have created any of these entries since the last barrier.
                os.fsync(self._root_fd)
                for descriptor in self._namespace_fds:
                    os.fsync(descriptor)
            self._durable.update(pending)

    def store_many(
        self,
        contents: Sequence[bytes],
        *,
        journal_payload: bool = False,
    ) -> tuple[CasObjectMetadata, ...]:
        """Publish a group's exhaust bodies with one shard open per touched shard.

        Ordinary evidence retains its durable store path. Exhaust uses no
        per-file flush: a crash can lose bodies, and availability detects damage.
        The loops grow with this group, never with stored bodies.
        """
        if not journal_payload:
            return tuple(self.store(content) for content in contents)
        shards: dict[str, list[tuple[int, bytes, str, str]]] = {}
        for index, content in enumerate(contents):
            digest = self.digest_bytes(content).tagged
            shard, name = self._names(digest)
            shards.setdefault(shard, []).append((index, content, digest, name))
        result: dict[int, CasObjectMetadata] = {}
        # Visit only this batch's shards, holding one descriptor at a time so a
        # large group cannot exhaust the process's open-file limit.
        for shard, members in shards.items():
            directory = self._shard(shard, create=True)
            assert directory is not None
            try:
                for index, content, digest, name in members:
                    if content.startswith(ENVELOPE_HEAD):
                        self.capture_envelopes.note(digest, content)
                    try:
                        existing = os.stat(name, dir_fd=directory, follow_symlinks=False)
                    except FileNotFoundError:
                        self._publish(directory, name, content, digest)
                    else:
                        self._held(digest, existing)
                    result[index] = CasObjectMetadata(
                        digest=digest,
                        present=True,
                        byte_length=len(content),
                        redacted=False,
                    )
            finally:
                os.close(directory)
        return tuple(result[index] for index in range(len(contents)))

    def _publish(
        self,
        directory: int,
        name: str,
        content: bytes,
        digest: str,
    ) -> bool:
        """Make ``content`` addressable under ``name`` only once it is complete.

        The bytes are written under a private temporary name in the shard,
        read back and checked against the address, and only then linked
        to the object name. A reader, or a concurrent writer of the same body,
        therefore never meets a partially written object: before the link the
        name does not exist, after it the bytes are whole. ``link`` never
        replaces an object, so a writer that loses the race verifies the
        winner's object and reports that it published nothing. A published
        body is best effort here; the caller flushes ordinary evidence or the
        acceptance citation batch through ``flush_cited``.
        """

        temporary = f".{name}.{uuid4().hex}.tmp"
        published: os.stat_result | None = None
        descriptor: int | None = None
        landed: tuple[os.stat_result, bytes, os.stat_result] | None = None
        try:
            try:
                descriptor = os.open(
                    temporary,
                    os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                    0o600,
                    dir_fd=directory,
                )
                view = memoryview(content)
                while view:
                    written = os.write(descriptor, view)
                    if written <= 0:  # pragma: no cover - defensive OS contract
                        raise CasError("CAS write made no progress")
                    view = view[written:]
                os.fchmod(descriptor, 0o600)
                # Verify through the writer's descriptor before publication.
                before = os.fstat(descriptor)
                checked = os.pread(descriptor, len(content) + 1, 0)
                after = os.fstat(descriptor)
                if checked != content or _file_identity(before) != _file_identity(after):
                    raise CasError("CAS body did not land as written")
                landed = (before, checked, after)
            except OSError as exc:
                raise CasError("CAS body could not be stored durably") from exc
            finally:
                if descriptor is not None:
                    os.close(descriptor)
            if landed is None or self.digest_bytes(landed[1]).tagged != digest:
                raise CasError("CAS body did not land as written")
            # Publication and the barrier share a lock: durability belongs to
            # this inode, not to an earlier publication of the same digest.
            with self._durability_lock:
                try:
                    os.link(temporary, name, src_dir_fd=directory, dst_dir_fd=directory)
                except FileExistsError:
                    self._verified_bytes(digest)
                    return False
                except OSError as exc:
                    raise CasError("CAS body could not be stored durably") from exc
                self._durable.discard(digest)
            published = landed[2]
            return True
        finally:
            try:
                os.unlink(temporary, dir_fd=directory)
            except OSError:
                pass
            if published is not None:
                # After the temporary name is gone: dropping that link moves the
                # inode's change time, which the remembered identity includes.
                self._remember_landed(directory, name, digest, published)

    def _remember_landed(
        self, directory: int, name: str, digest: str, landed: os.stat_result
    ) -> None:
        """Remember a just-published object as verified: its bytes were read back and hashed.

        The link changes only the file's change time, so the object is the file
        that was hashed exactly when its device, inode, size and modification
        time are the read-back's; its identity after the link is then what a
        later read compares (``_verified_bytes``), and it is not hashed again.
        """

        try:
            status = os.stat(name, dir_fd=directory, follow_symlinks=False)
        except OSError:
            return
        if (
            not stat.S_ISREG(status.st_mode)
            or _file_identity(status)[:4] != _file_identity(landed)[:4]
        ):
            return
        key = self._memo_key(digest)
        with _VERIFIED_LOCK:
            _VERIFIED[key] = _file_identity(status)
            _VERIFIED.move_to_end(key)
            while len(_VERIFIED) > _VERIFIED_CAPACITY:
                _VERIFIED.popitem(last=False)

    def _memo_key(self, digest: str) -> tuple[str, str]:
        return (str(self._path(digest)), digest)

    def _held(self, digest: str, existing: os.stat_result) -> None:
        """Confirm a body already stored under ``digest``, hashing it at most once.

        A repeat store (an unchanged run storing the same run-free body) names
        an object this process already verified or published: its file identity
        is the remembered one, so the stat the caller made is the check and no
        byte is read or hashed again (immutable artifacts are hashed once). Only
        an object this process never verified, or one changed since, is read
        and hashed (``_verified_bytes``), which also records damage it finds.
        """

        with _VERIFIED_LOCK:
            known = _VERIFIED.get(self._memo_key(digest))
        if (
            known is not None
            and stat.S_ISREG(existing.st_mode)
            and known == _file_identity(existing)
        ):
            self._whole(digest)
            return
        self._verified_bytes(digest)

    def _known(self, digest: str) -> bool:
        """Whether this exact file was already verified and has not changed since."""

        status = self._object_status(digest)
        if status is None or not stat.S_ISREG(status.st_mode):
            return False
        with _VERIFIED_LOCK:
            known = _VERIFIED.get(self._memo_key(digest))
        return known == _file_identity(status)

    def _verified_bytes(
        self,
        digest: str,
        *,
        rehash: bool = False,
        nonblock: bool = False,
        note_landings: bool = True,
    ) -> bytes:
        # Bytes are only ever returned from one open descriptor whose identity
        # is checked before and after the read, so what is returned is exactly
        # the file that was hashed (or is hashed here), unwritten in between.
        if is_previewing():
            note_landings = False
        shard, name = self._names(digest)
        key = self._memo_key(digest)

        def _note_unavailable(state: BodyState) -> None:
            with _VERIFIED_LOCK:
                _VERIFIED.pop(key, None)
            if not note_landings:
                self._durable.discard(digest)
            elif rehash:
                self._durable.discard(digest)
                self.landings.note(digest, state, recheck=lambda: self._hashed_state(digest))
            else:
                self._damaged(digest, state)

        directory = self._shard(shard)
        if directory is None:
            _note_unavailable("missing")
            raise CasError("CAS object is missing")
        try:
            known: tuple[int, int, int, int, int] | None = None
            if not rehash:
                with _VERIFIED_LOCK:
                    known = _VERIFIED.get(key)
            read = _read_descriptor(name, dir_fd=directory, nonblock=nonblock)
            if read is None:
                try:
                    status = os.stat(name, dir_fd=directory, follow_symlinks=False)
                except FileNotFoundError as exc:
                    _note_unavailable("missing")
                    raise CasError("CAS object is missing") from exc
                _note_unavailable("corrupt")
                if not stat.S_ISREG(status.st_mode):
                    raise CasError("CAS object must be a regular file")
                raise CasError("CAS object cannot be read")
            before, content, after = read
        finally:
            os.close(directory)
        if known is not None and _file_identity(before) == known == _file_identity(after):
            if note_landings:
                self._whole(digest)
            return content
        if self.digest_bytes(content).tagged != digest:
            _note_unavailable("corrupt")
            raise CasError("CAS object bytes do not match their content address")
        if _file_identity(before) == _file_identity(after):
            with _VERIFIED_LOCK:
                _VERIFIED[key] = _file_identity(after)
                _VERIFIED.move_to_end(key)
                while len(_VERIFIED) > _VERIFIED_CAPACITY:
                    _VERIFIED.popitem(last=False)
        if note_landings:
            if rehash:
                self.landings.note(digest, "present", recheck=lambda: self._hashed_state(digest))
            else:
                self._whole(digest)
        return content

    def _verified_bytes_without_damage(self, digest: str) -> bytes | None:
        """Read and verify one CAS body without recording landing damage."""

        shard, name = self._names(digest)
        directory = self._shard(shard)
        if directory is None:
            return None
        try:
            key = self._memo_key(digest)
            with _VERIFIED_LOCK:
                known = _VERIFIED.get(key)
            read = _read_descriptor(name, dir_fd=directory)
            if read is None:
                return None
            before, content, after = read
        finally:
            os.close(directory)
        if known is not None and _file_identity(before) == known == _file_identity(after):
            return content
        if self.digest_bytes(content).tagged != digest:
            return None
        return content

    def verify(self, digest: str) -> bool:
        """Verify exact bytes without disclosing them or their length."""

        if self._known(digest):
            self._whole(digest)
            return True
        if self._object_status(digest) is None:
            self._damaged(digest, "missing")
            return False
        self._verified_bytes(digest)
        return True

    def _damaged(self, digest: str, state: BodyState) -> None:
        """Record what a verification found when the landing log says otherwise
        (``LandingLog.note``): damage, or a repair. Never fails the verification.

        A record that cannot be written now is the evidence sweep's to write.
        """

        self._durable.discard(digest)
        if is_previewing():
            return
        try:
            self.landings.note(digest, state, recheck=lambda: self._hashed_state(digest))
        except (CasError, OSError):
            pass

    def _whole(self, digest: str) -> None:
        """Record the repair of a body a verification just found whole, if it was
        recorded damaged: one in-memory lookup otherwise (``damage_seen``)."""

        if damage_seen(str(self._algorithm_root), digest):
            self._damaged(digest, "present")

    def availability(self, digest: str) -> BodyState:
        """Re-hash one stored object from disk, streaming, trusting no earlier check.

        `verify` reuses an earlier hash while the file's identity is unchanged;
        bytes that rot in place keep that identity, so a sweep looking for rot
        must hash again. Nothing is held beyond one read buffer.

        What it finds is recorded in the landing log when the log says otherwise
        (``LandingLog.note``): a landed body found missing or corrupt gets a damage
        record, so reads at a later position answer it absent, and a damaged one
        found whole again a ``stored`` record that clears it.
        """

        state = self._hashed_state(digest)
        if not is_previewing():
            self.landings.note(digest, state, recheck=lambda: self._hashed_state(digest))
        return state

    def read_availability(
        self, digest: str, *, access: BodyAccessContext
    ) -> tuple[BodyState, bytes | None]:
        """Re-hash one stored object from disk and return ``(state, bytes)`` in one read.

        Equivalent to ``availability(digest)`` followed by ``read(digest, access=access)``,
        without opening, reading, or hashing the file twice. Operational landing-log
        failures propagate rather than being reclassified as object corruption.
        """

        if not access.can_read_body:
            raise CasError("body access is denied")
        state: BodyState
        content: bytes | None = None
        try:
            content = self._verified_bytes(digest, rehash=True, nonblock=True, note_landings=False)
            state = "present"
        except CasError as exc:
            if not object_unavailable(exc):
                raise
            state = "missing" if str(exc) == "CAS object is missing" else "corrupt"
        if not is_previewing():
            self.landings.note(digest, state, recheck=lambda: self._hashed_state(digest))
        return state, content

    def _hashed_state(self, digest: str) -> BodyState:
        """What one stored object is now, re-hashed from disk."""

        shard, name = self._names(digest)
        directory = self._shard(shard)
        if directory is None:
            return "missing"
        try:
            try:
                # Non-blocking, so a FIFO planted in the store is refused below
                # instead of waiting forever for a writer.
                descriptor = os.open(
                    name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory
                )
            except FileNotFoundError:
                return "missing"
            except OSError:
                return "corrupt"
        finally:
            os.close(directory)
        try:
            before = os.fstat(descriptor)
            if not stat.S_ISREG(before.st_mode):
                return "corrupt"
            hasher = hashlib.sha256()
            while chunk := os.read(descriptor, 1 << 20):
                hasher.update(chunk)
        except OSError:
            return "corrupt"
        finally:
            os.close(descriptor)
        return "present" if CasDigest(hasher.hexdigest()).tagged == digest else "corrupt"

    def read(self, digest: str, *, access: BodyAccessContext) -> bytes:
        if not access.can_read_body:
            raise CasError("body access is denied")
        if self._object_status(digest) is None:
            self._damaged(digest, "missing")
            raise CasError("CAS object is missing")
        return self._verified_bytes(digest)

    def read_readonly(self, digest: str, *, access: BodyAccessContext) -> bytes:
        """Read and verify one CAS object without recording landing-log mutations."""
        if not access.can_read_body:
            raise CasError("body access is denied")
        if self._object_status(digest) is None:
            raise CasError("CAS object is missing")
        return self._verified_bytes(digest, note_landings=False)

    def read_range(
        self, digest: str, start: int, end: int, *, access: BodyAccessContext
    ) -> tuple[bytes, int]:
        """Read ``[start:end]`` of one verified body and return ``(chunk, total_size)``.

        Once this process has verified the file's content digest for its current
        inode/size/mtime identity, subsequent range reads serve only the requested
        slice via ``pread`` instead of re-reading the entire body.
        """

        if not access.can_read_body:
            raise CasError("body access is denied")
        if start < 0 or end < start:
            raise ValueError("byte range must satisfy 0 <= start <= end")
        if self._object_status(digest) is None:
            self._damaged(digest, "missing")
            raise CasError("CAS object is missing")
        key = self._memo_key(digest)
        with _VERIFIED_LOCK:
            known = _VERIFIED.get(key)
        if known is not None:
            shard, name = self._names(digest)
            directory = self._shard(shard)
            if directory is not None:
                descriptor: int | None = None
                try:
                    try:
                        descriptor = os.open(
                            name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory
                        )
                    except OSError:
                        descriptor = None
                    if descriptor is not None:
                        before = os.fstat(descriptor)
                        if stat.S_ISREG(before.st_mode) and _file_identity(before) == known:
                            size = before.st_size
                            clamped_start = min(start, size)
                            clamped_end = min(end, size)
                            remaining = clamped_end - clamped_start
                            parts: list[bytes] = []
                            offset = clamped_start
                            while remaining > 0:
                                piece = os.pread(descriptor, remaining, offset)
                                if not piece:
                                    break
                                parts.append(piece)
                                offset += len(piece)
                                remaining -= len(piece)
                            after = os.fstat(descriptor)
                            if _file_identity(after) == known and offset == clamped_end:
                                self._whole(digest)
                                return b"".join(parts), size
                except OSError:
                    pass
                finally:
                    if descriptor is not None:
                        os.close(descriptor)
                    os.close(directory)
        content = self._verified_bytes(digest)
        return content[start:end], len(content)

    def metadata(self, digest: str, *, access: BodyAccessContext) -> CasObjectMetadata:
        status = self._object_status(digest)
        if status is None:
            return CasObjectMetadata(
                digest=digest,
                present=False,
                byte_length=None,
                redacted=not access.can_read_body,
            )
        if stat.S_ISREG(status.st_mode):
            with _VERIFIED_LOCK:
                known = _VERIFIED.get(self._memo_key(digest))
            if known == _file_identity(status):
                self._whole(digest)
                return CasObjectMetadata(
                    digest=digest,
                    present=True,
                    byte_length=status.st_size if access.can_read_body else None,
                    redacted=not access.can_read_body,
                )
        content = self._verified_bytes(digest)
        return CasObjectMetadata(
            digest=digest,
            present=True,
            byte_length=len(content) if access.can_read_body else None,
            redacted=not access.can_read_body,
        )

    def erase(self, digest: str) -> bool:
        """Delete one exact verified body; semantic envelopes must be preserved elsewhere."""

        if self._object_status(digest) is None:
            # A retry after an interrupted erase: publish its completion.
            self.landings.reconcile(digest)
            return False
        self._verified_bytes(digest)
        self._durable.discard(digest)
        shard, name = self._names(digest)
        directory = self._shard(shard)
        if directory is None:
            return False
        try:
            with self.landings.operation(digest, "erase"):
                try:
                    os.unlink(name, dir_fd=directory)
                    os.fsync(directory)
                except OSError as exc:
                    raise CasError("CAS body could not be erased") from exc
        finally:
            os.close(directory)
        return True


# -- dry runs ---------------------------------------------------------------------

_DRY_RUN_BODIES: ContextVar[dict[str, bytes] | None] = ContextVar(
    "cruxible_cas_dry_run_bodies", default=None
)
_DRY_RUN_VIRTUAL_SIZES: ContextVar[dict[str, int] | None] = ContextVar(
    "cruxible_cas_dry_run_virtual_sizes", default=None
)


@contextmanager
def dry_run_bodies(*, virtual_sizes: Mapping[str, int] | None = None) -> Iterator[dict[str, bytes]]:
    """Hold every body stored in this context in memory, so a dry run writes nothing.

    A dry run takes the same path as the write it previews up to the commit, and
    that path stores bodies as it lowers (for example, a self-source Capture).
    Inside this context the instance's body store is a ``DryRunBodyStore``: the
    bodies it stores are held here and read back from here, and nothing reaches
    the store on disk. ``virtual_sizes`` optionally registers digest->byte_length
    entries for inline snapshot dry-runs whose bytes were intentionally not
    uploaded to CAS. The context is per call (a context variable), so a
    concurrent write in another request is unaffected.
    """

    held: dict[str, bytes] = {}
    token = _DRY_RUN_BODIES.set(held)
    vtoken = _DRY_RUN_VIRTUAL_SIZES.set(dict(virtual_sizes) if virtual_sizes else None)
    try:
        yield held
    finally:
        _DRY_RUN_VIRTUAL_SIZES.reset(vtoken)
        _DRY_RUN_BODIES.reset(token)


def dry_run_held_bodies() -> dict[str, bytes] | None:
    """The bodies the current dry run holds, or None outside a dry run."""

    return _DRY_RUN_BODIES.get()


def dry_run_virtual_sizes() -> dict[str, int] | None:
    """Digest -> byte_length entries declared for dry-run snapshot verification."""

    return _DRY_RUN_VIRTUAL_SIZES.get()


class DryRunBodyStore:
    """A body store that reads through to ``base`` and holds new bodies in memory."""

    def __init__(
        self,
        base: ContentAddressedBodyStore,
        held: dict[str, bytes],
        *,
        virtual_sizes: Mapping[str, int] | None = None,
    ) -> None:
        self._base = base
        self._held = held
        self._virtual_sizes: dict[str, int] = dict(virtual_sizes) if virtual_sizes else {}

    digest_bytes = staticmethod(ContentAddressedBodyStore.digest_bytes)

    def store(
        self, content: bytes, *, journal_payload: bool = False, best_effort: bool = False
    ) -> CasObjectMetadata:
        digest = self.digest_bytes(content).tagged
        # A preview owns its proposed bytes; it never probes the on-disk body
        # just to decide whether these identical bytes already landed.
        self._held[digest] = bytes(content)
        return CasObjectMetadata(
            digest=digest, present=True, byte_length=len(content), redacted=False
        )

    def store_many(
        self,
        contents: Sequence[bytes],
        *,
        journal_payload: bool = False,
    ) -> tuple[CasObjectMetadata, ...]:
        return tuple(self.store(content, journal_payload=journal_payload) for content in contents)

    def holds(self, digest: str) -> bool:
        """Whether this preview supplies the body independently of disk presence."""

        return digest in self._held or digest in self._virtual_sizes

    def virtual_byte_length(self, digest: str) -> int | None:
        """Byte length for a dry-run snapshot body not uploaded to CAS, or None."""

        virtual = self._virtual_sizes.get(digest)
        if virtual is None or digest in self._held:
            return None
        if self._base._verified_bytes_without_damage(digest) is not None:
            return None
        return virtual

    def file_identity(self, digest: str) -> tuple[int, int, int, int, int] | None:
        held = self._held.get(digest)
        if held is not None:
            return (0, 0, len(held), 0, 0)
        real = self._base.file_identity(digest)
        if real is not None:
            return real
        virtual = self._virtual_sizes.get(digest)
        if virtual is not None:
            return (0, 0, virtual, 0, 0)
        return None

    def verify(self, digest: str) -> bool:
        from cruxible_core.storage.read_positions import PositionedBodies

        return self.holds(digest) or PositionedBodies(self._base).verify(digest)

    def availability(self, digest: str) -> Literal["present", "missing", "corrupt"]:
        return "present" if digest in self._held else self._base.availability(digest)

    def read_availability(
        self, digest: str, *, access: BodyAccessContext
    ) -> tuple[BodyState, bytes | None]:
        if not access.can_read_body:
            raise CasError("body access is denied")
        held = self._held.get(digest)
        if held is not None:
            return "present", held
        return self._base.read_availability(digest, access=access)

    def read(self, digest: str, *, access: BodyAccessContext) -> bytes:
        held = self._held.get(digest)
        if held is None:
            if digest in self._virtual_sizes:
                if not access.can_read_body:
                    raise CasError("body access is denied")
                verified = self._base._verified_bytes_without_damage(digest)
                if verified is None:
                    raise CasError("CAS object is missing")
                return verified
            return self._base.read(digest, access=access)
        if not access.can_read_body:
            raise CasError("body access is denied")
        return held

    def read_range(
        self, digest: str, start: int, end: int, *, access: BodyAccessContext
    ) -> tuple[bytes, int]:
        if start < 0 or end < start:
            raise ValueError("byte range must satisfy 0 <= start <= end")
        held = self._held.get(digest)
        if held is None:
            if digest in self._virtual_sizes:
                content = self.read(digest, access=access)
                return content[start:end], len(content)
            return self._base.read_range(digest, start, end, access=access)
        if not access.can_read_body:
            raise CasError("body access is denied")
        return held[start:end], len(held)

    def metadata(self, digest: str, *, access: BodyAccessContext) -> CasObjectMetadata:
        held = self._held.get(digest)
        if held is None:
            from cruxible_core.storage.read_positions import PositionedBodies

            return PositionedBodies(self._base).metadata(digest, access=access)
        return CasObjectMetadata(
            digest=digest,
            present=True,
            byte_length=len(held) if access.can_read_body else None,
            redacted=not access.can_read_body,
        )

    def peek(self, digest: str, length: int) -> bytes:
        held = self._held.get(digest)
        return self._base.peek(digest, length) if held is None else held[:length]

    def scan(self, hex_prefix: str = "", *, budget: int, nearest: int = 0) -> CasScan:
        base = self._base.scan(hex_prefix, budget=budget, nearest=nearest)
        held = [
            digest for digest in self._held if digest.removeprefix("sha256:").startswith(hex_prefix)
        ]
        return CasScan(
            digests=tuple(sorted({*base.digests, *held})),
            complete=base.complete,
            examined=base.examined,
            nearest=base.nearest,
        )

    def erase(self, digest: str) -> bool:
        raise CasError("a dry run erases nothing")

    def __getattr__(self, name: str) -> Any:
        return getattr(self._base, name)


__all__ = [
    "BodyAccessContext",
    "CasScan",
    "BodyProjectionProtocol",
    "CasObjectMetadata",
    "ContentAddressedBodyStore",
    "DryRunBodyStore",
    "dry_run_bodies",
    "dry_run_held_bodies",
    "dry_run_virtual_sizes",
]
