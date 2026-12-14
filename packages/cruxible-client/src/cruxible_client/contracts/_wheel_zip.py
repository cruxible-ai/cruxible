"""Bounded in-memory ZIP archive inspection shared by SDK and daemon wheel validators.

Enforces identical entry-count, unpacked-size, path-traversal, symlink, duplicate-entry,
per-member inflated-size, and compression-ratio limits without writing archive bytes to disk.
"""

from __future__ import annotations

import stat
from pathlib import PurePosixPath
from zipfile import ZipFile, ZipInfo

#: Maximum total uncompressed wheel size accepted during metadata inspection (128 MiB).
MAX_UNPACKED_WHEEL_BYTES = 128 * 1024 * 1024
#: Maximum archive member count accepted during in-memory metadata inspection.
MAX_WHEEL_ZIP_ENTRIES = 4096
#: Maximum inflated size of any single metadata file read in memory (16 MiB).
MAX_METADATA_MEMBER_BYTES = 16 * 1024 * 1024
#: Maximum compression ratio accepted on any metadata member (zip-bomb guard).
MAX_METADATA_COMPRESSION_RATIO = 200.0


def index_bounded_wheel_zip(
    archive: ZipFile,
    *,
    max_entries: int = MAX_WHEEL_ZIP_ENTRIES,
    max_unpacked_bytes: int = MAX_UNPACKED_WHEEL_BYTES,
) -> dict[str, ZipInfo]:
    """Validate all ZIP central-directory entries and return ``{posix_path: ZipInfo}``."""

    infos = archive.infolist()
    if len(infos) > max_entries:
        raise ValueError(
            f"provider wheel contains {len(infos)} entries, exceeding the "
            f"{max_entries}-entry inspection limit"
        )
    total_unpacked = 0
    info_by_path: dict[str, ZipInfo] = {}
    for item in infos:
        member = PurePosixPath(item.filename)
        normalized = member.as_posix()
        if (
            not item.filename
            or member.is_absolute()
            or ".." in member.parts
            or "\\" in item.filename
            or normalized in info_by_path
            or stat.S_ISLNK(item.external_attr >> 16)
        ):
            raise ValueError("wheel contains an unsafe or duplicate member")
        total_unpacked += item.file_size
        if total_unpacked > max_unpacked_bytes:
            raise ValueError("provider wheel metadata inspection exceeds its unpacked size limit")
        info_by_path[normalized] = item
    return info_by_path


def read_bounded_zip_member(
    archive: ZipFile,
    info: ZipInfo,
    *,
    max_bytes: int = MAX_METADATA_MEMBER_BYTES,
    max_compression_ratio: float = MAX_METADATA_COMPRESSION_RATIO,
    label: str,
) -> bytes:
    """Read one ZIP member strictly in memory with inflated size and ratio bounds."""

    if info.file_size > max_bytes:
        raise ValueError(f"{label} exceeds maximum metadata size ({max_bytes} bytes)")
    if info.compress_size > 0:
        ratio = info.file_size / info.compress_size
        if ratio > max_compression_ratio:
            raise ValueError(f"{label} exceeds safe compression ratio bound")
    elif info.file_size > 65536:
        raise ValueError(f"{label} has suspicious zero compressed size")

    chunks: list[bytes] = []
    total = 0
    with archive.open(info, "r") as handle:
        while True:
            chunk = handle.read(65536)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise ValueError(f"{label} inflated past maximum metadata size ({max_bytes} bytes)")
            chunks.append(chunk)
    if info.compress_size > 0 and (total / info.compress_size) > max_compression_ratio:
        raise ValueError(f"{label} actual inflated bytes exceed safe compression ratio bound")
    return b"".join(chunks)


__all__ = [
    "MAX_METADATA_COMPRESSION_RATIO",
    "MAX_METADATA_MEMBER_BYTES",
    "MAX_UNPACKED_WHEEL_BYTES",
    "MAX_WHEEL_ZIP_ENTRIES",
    "index_bounded_wheel_zip",
    "read_bounded_zip_member",
]
