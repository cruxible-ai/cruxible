"""Closed, bounded world snapshot v1 archive grammar."""

from __future__ import annotations

import gzip
import hashlib
import io
import os
import re
import stat
import sys
import tarfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Literal, TypeVar

from pydantic import BaseModel, ConfigDict, Field

from cruxible_client.contracts.canonical import canonical_bytes
from cruxible_client.contracts.types import GitObjectFormat
from cruxible_core.errors import CoreError

MAX_ARCHIVE = 128 * 1024**2
MAX_TOTAL = 512 * 1024**2
MAX_MEMBER = 64 * 1024**2
MAX_COUNT = 50_000
FIXED = {"ledger.bundle", "manifest.json", "instance.json", "trust-root.json"}
INSTANCE = r"inst_[A-Za-z0-9][A-Za-z0-9._-]{0,63}"
HEX = r"[a-f0-9]{64}"
SEGMENT = rf"exhaust/procedure-runs/{HEX}/{HEX}/[1-9][0-9]*-[1-9][0-9]*\.seg"
CAS = rf"cas/sha256/[a-f0-9]{{2}}/{HEX}"


class SnapshotError(CoreError):
    """A portable world could not be reproduced safely."""


def require(ok: object, message: str = "World snapshot integrity check failed") -> None:
    if not ok:
        raise SnapshotError(message)


def digest(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def cas_path(value: str) -> str:
    require(re.fullmatch("sha256:" + HEX, value))
    return f"cas/sha256/{value[7:9]}/{value[7:]}"


def check_secret(path: str, data: bytes) -> None:
    require(
        not re.search(
            r"credentials/|daemon_ed25519|private_key|id_ed25519|id_rsa|\.pem|\.key", path, re.I
        )
        and not re.search(rb"-----BEGIN [A-Z0-9 ]*PRIVATE KEY( BLOCK)?-----", data, re.I),
        "Private key material is forbidden in snapshots",
    )


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, hide_input_in_errors=True)


class Generation(Strict):
    sequence: int
    git_oid: str
    semantic_root: str
    generation_root: str


class File(Strict):
    path: str
    sha256: str
    length: int


class Cas(Strict):
    path: str
    digest: str
    length: int


class Segment(File):
    stream: str
    partition: str
    first_seq: int
    last_seq: int
    head_digest: str


class Manifest(Strict):
    tag: Literal["cruxible-world-snapshot-manifest-v1"] = "cruxible-world-snapshot-manifest-v1"
    archive_format: Literal["cruxible-world-snapshot-v1"] = "cruxible-world-snapshot-v1"
    instance_id: str = Field(pattern="^" + INSTANCE + "$")
    git_object_format: GitObjectFormat
    exhaust_layout: Literal["cruxible-exhaust-procedure-journal-v1"] = (
        "cruxible-exhaust-procedure-journal-v1"
    )
    target_generation: Generation
    trust_root: File
    instance_descriptor: File
    ledger_bundle: File
    cas_objects: list[Cas]
    exhaust_segments: list[Segment]
    referenced_cas_digests: list[str]
    # Stage 1 has no promotion replay, so no promotion ranges are admissible.
    referenced_exhaust_ranges: tuple[()] = ()
    exported_at: str


T = TypeVar("T", bound=BaseModel)


def render(item: BaseModel) -> bytes:
    return canonical_bytes(item.model_dump(mode="json")) + b"\n"


def parse(cls: type[T], data: bytes) -> T:
    result = cls.model_validate_json(data)
    require(render(result) == data, "Noncanonical snapshot metadata")
    return result


def pack(files: dict[str, bytes]) -> bytes:
    require(len(files) <= MAX_COUNT and sum(map(len, files.values())) <= MAX_TOTAL)
    buf = io.BytesIO()
    with gzip.GzipFile(fileobj=buf, mode="wb", filename="", mtime=0) as gz:
        with tarfile.open(fileobj=gz, mode="w:", format=tarfile.PAX_FORMAT) as tar:
            for name, data in sorted(files.items()):
                require(len(data) <= MAX_MEMBER)
                check_secret(name, data)
                info = tarfile.TarInfo(name)
                info.size = len(data)
                info.mode = 0o644
                tar.addfile(info, io.BytesIO(data))
    require(buf.tell() <= MAX_ARCHIVE)
    return buf.getvalue()


def extract(data: bytes) -> dict[str, bytes]:
    require(len(data) <= MAX_ARCHIVE and data.startswith(b"\x1f\x8b"))
    with gzip.GzipFile(fileobj=io.BytesIO(data)) as gz:
        raw = gz.read(MAX_TOTAL + 1)
    require(len(raw) <= MAX_TOTAL, "Snapshot exceeds uncompressed limit")
    files: dict[str, bytes] = {}
    cursor = 0
    require(data[3:8] == bytes(5))
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as tar:
        for entry in tar:
            name = entry.name
            check_secret(name, b"")
            require(
                entry.type == tarfile.REGTYPE
                and entry.sparse is None
                and 0 <= entry.size <= MAX_MEMBER
                and len(files) < MAX_COUNT
                and name not in files
                and (name in FIXED or re.fullmatch(CAS, name) or re.fullmatch(SEGMENT, name)),
                "Invalid or duplicate snapshot member",
            )
            content = raw[entry.offset_data : entry.offset_data + entry.size]
            require(len(content) == entry.size)
            check_secret(name, content)
            canonical = tarfile.TarInfo(name)
            canonical.size = len(content)
            require(raw[cursor : entry.offset_data] == canonical.tobuf(tarfile.PAX_FORMAT))
            end = entry.offset_data + len(content)
            cursor = (end + 511) // 512 * 512
            require(not any(raw[end:cursor]))
            files[name] = content
    require(FIXED <= files.keys())
    # Also disallow hidden PAX attributes, trailing data and noncanonical padding.
    require(
        list(files) == sorted(files)
        and len(raw) == ((cursor + 1024 + 10239) // 10240) * 10240
        and not any(raw[cursor:]),
        "Noncanonical snapshot archive",
    )
    return files


@contextmanager
def directory(root: int | None, path: str) -> Iterator[int]:
    """Walk each component from a pinned parent, including the state root."""
    parts = [part for part in Path(path).parts if part != "/"]
    if (
        root is None
        and sys.platform == "darwin"
        and path.startswith("/")
        and parts
        and parts[0] in {"tmp", "var", "etc"}
    ):
        top = f"/{parts[0]}"
        try:
            top_stat = os.lstat(top)
            if stat.S_ISLNK(top_stat.st_mode) and os.readlink(top) in {
                f"private/{parts[0]}",
                f"/private/{parts[0]}",
            }:
                parts = ["private", *parts]
        except OSError:
            pass
    fd = os.open("/" if path.startswith("/") else ".", os.O_RDONLY | os.O_DIRECTORY, dir_fd=root)
    try:
        for part in parts:
            require(part != "..")
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def read(root: int, path: str, limit: int = MAX_MEMBER) -> bytes:
    name = Path(path)
    with directory(root, str(name.parent)) as parent:
        fd = os.open(name.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        with os.fdopen(fd, "rb") as f:
            info = os.fstat(fd)
            require(stat.S_ISREG(info.st_mode) and info.st_size <= limit)
            data = f.read(limit + 1)
            require(len(data) <= limit)
            return data
