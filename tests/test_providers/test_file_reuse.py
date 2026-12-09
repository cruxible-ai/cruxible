"""Reusing provider file bytes keeps the execution seal's single-inode ownership."""

import hashlib
import os
import stat
from pathlib import Path

import pytest

from cruxible_core.providers import file_reuse
from cruxible_core.storage.file_clone import clone_file


def test_raw_lock_and_installation_share_blocks_with_private_mutable_files(tmp_path: Path) -> None:
    cache = tmp_path / "provider-environments"
    custody = tmp_path / "exhaust" / "provider-installations" / "one" / "wheels"
    staging = cache / "raw-locks" / "one" / ".staging-one"
    published = staging.with_name("environment")
    payload = b"fixed wheel and lock bytes\n" * 4096
    digest = hashlib.sha256(payload).hexdigest()
    custody.mkdir(parents=True)
    staging.mkdir(parents=True)
    donor = custody / "uv.lock"
    donor.write_bytes(payload)
    target = staging / "uv.lock"
    target.write_bytes(payload)
    target.chmod(0o444)
    original = target.stat()
    with donor.open("rb") as source:
        supports_clones = clone_file(source.fileno(), tmp_path / "probe", mode=0o600)
    files = [(Path("uv.lock"), digest)]
    file_reuse.share_provider_files(cache, staging=custody, published=custody, files=files)
    file_reuse.share_provider_files(cache, staging=staging, published=published, files=files)
    staging.rename(published)
    target = published / "uv.lock"
    # A successful clone atomically replaced the file with its own inode.
    assert (target.stat().st_ino != original.st_ino) == supports_clones
    assert donor.stat().st_ino != target.stat().st_ino
    assert target.stat().st_nlink == donor.stat().st_nlink == 1
    assert stat.S_IMODE(target.stat().st_mode) == 0o444
    assert target.read_bytes() == payload
    donor.write_bytes(b"changed")
    assert target.read_bytes() == payload
    # Even a stale catalog hit with the expected name cannot substitute different bytes.
    file_reuse.forget_provider_files(cache, published)
    other = tmp_path / "another"
    other.mkdir()
    (other / "uv.lock").write_bytes(payload)
    file_reuse.share_provider_files(cache, staging=other, published=other, files=files)
    assert (other / "uv.lock").read_bytes() == payload


def test_provider_clone_failure_retains_original_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import errno

    for error in (errno.EXDEV, errno.EPERM):
        target = tmp_path / f"target-{error}"
        target.write_bytes(b"independent copy")
        old = target.stat()

        def refused(source: int, destination: Path, *, mode: int) -> bool:
            raise OSError(error, os.strerror(error))

        monkeypatch.setattr(file_reuse, "clone_file", refused)
        assert not file_reuse._clone_if_equal(target, target)
        assert target.stat().st_ino == old.st_ino
        assert target.read_bytes() == b"independent copy"
        assert list(tmp_path.glob(".clone-*")) == []
