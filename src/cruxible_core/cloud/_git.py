"""Isolated Git work areas for exact-prefix export and offline verification."""

from __future__ import annotations

import os
import re
import subprocess
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path
from typing import IO

from cruxible_client.contracts.attestations import approval_digest
from cruxible_client.contracts.types import GenerationDescriptor, GenesisCoordinate
from cruxible_core.ledger.bootstrap import generation_root
from cruxible_core.ledger.git import GitLedger
from cruxible_core.proposals.settlement import parse_change_set_record, semantic_root_for_record

from ._archive import (
    MAX_COUNT,
    MAX_MEMBER,
    MAX_TOTAL,
    SnapshotError,
    check_secret,
    directory,
    read,
    require,
)

MAIN = "refs/heads/main"
NOTES = "refs/notes/cruxible-gen"
OID = r"(?:[a-f0-9]{40}|[a-f0-9]{64})"
_SETTINGS = (
    "core.hooksPath=/dev/null",
    "core.symlinks=false",
    "core.fsmonitor=false",
    "core.alternateRefsCommand=",
    "protocol.file.allow=never",
    "transfer.fsckObjects=true",
    "fetch.fsckObjects=true",
    "receive.fsckObjects=true",
    "pack.threads=1",
)


def git(repo: Path, *args: str, data: bytes = b"", limit: int = MAX_MEMBER) -> bytes:
    with _git_output(repo, *args, data=data, limit=limit) as output:
        return output.read()


@contextmanager
def _git_output(repo: Path, *args: str, data: bytes, limit: int) -> Iterator[IO[bytes]]:
    env = {
        "PATH": os.environ["PATH"],
        "HOME": "/nonexistent",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_TERMINAL_PROMPT": "0",
        "LC_ALL": "C",
    }
    for role in ("AUTHOR", "COMMITTER"):
        env.update(
            {
                f"GIT_{role}_NAME": "cruxible-snapshot",
                f"GIT_{role}_EMAIL": "snapshot@cruxible.invalid",
                f"GIT_{role}_DATE": "2026-01-01T00:00:00Z",
            }
        )
    cmd = [
        "git",
        "--no-replace-objects",
        *(arg for setting in _SETTINGS for arg in ("-c", setting)),
        "--git-dir",
        str(repo),
        *args,
    ]
    with tempfile.TemporaryFile() as output:
        result = subprocess.run(
            cmd, input=data, env=env, stdout=output, stderr=subprocess.DEVNULL, timeout=60
        )
        require(not result.returncode and output.tell() <= limit, f"Snapshot Git {args[0]} failed")
        output.seek(0)
        yield output


def init(repo: Path, fmt: str) -> GitLedger:
    git(
        repo,
        "init",
        "--bare",
        "--template=",
        "--initial-branch=main",
        f"--object-format={fmt}",
        str(repo),
    )
    return GitLedger(repo, signing_key_path=repo / "absent", allowed_signers_path=repo / "absent")


def source(root: int, repo: Path, fmt: str) -> GitLedger:
    """Copy objects and two validated tips only. Never run Git in source state."""
    ledger = init(repo, fmt)
    with directory(root, "ledger.git") as fd:
        for path in (
            "commondir",
            "shallow",
            "info/grafts",
            "objects/info/alternates",
            "objects/info/http-alternates",
            "refs/replace",
        ):
            try:
                with directory(fd, str(Path(path).parent)) as parent:
                    os.stat(Path(path).name, dir_fd=parent, follow_symlinks=False)
            except FileNotFoundError:
                continue
            raise SnapshotError("Unsupported source ledger redirect")
        refs = {}
        try:
            packed = read(fd, "packed-refs")
        except FileNotFoundError:
            packed = b""
        for line in packed.decode().splitlines():
            oid, _, ref = line.partition(" ")
            if ref in (MAIN, NOTES):
                refs[ref] = oid
        for ref in (MAIN, NOTES):
            try:
                refs[ref] = read(fd, ref, 128).decode().strip()
            except FileNotFoundError:
                pass
        require(MAIN in refs)
        # An explicit offline export may need any loose object or pack to resolve
        # main. Drop every auxiliary index, config, hook and alternate object store.
        with directory(fd, "objects") as objects:
            for shard in os.listdir(objects):
                if not re.fullmatch(r"[0-9a-f]{2}|pack", shard):
                    continue
                target = repo / "objects" / shard
                target.mkdir(exist_ok=True)
                with directory(objects, shard) as bucket:
                    for filename in os.listdir(bucket):
                        pattern = (
                            rf"pack-{OID}\.(pack|idx)"
                            if shard == "pack"
                            else r"[a-f0-9]{38}|[a-f0-9]{62}"
                        )
                        if re.fullmatch(pattern, filename):
                            (target / filename).write_bytes(read(bucket, filename, MAX_TOTAL))
        for ref, oid in refs.items():
            require(re.fullmatch(OID, oid))
            git(repo, "update-ref", ref, oid)
    return ledger


def history(repo: Path) -> list[str]:
    lines = git(repo, "rev-list", "--reverse", "--parents", MAIN).decode().splitlines()
    require(0 < len(lines) <= MAX_COUNT)
    oids: list[str] = []
    for line in lines:
        oid, *parents = line.split()
        require(parents == oids[-1:], "Snapshot history is not linear")
        oids.append(oid)
    return oids


def select(ledger: GitLedger, at: int | str | None, genesis: GenesisCoordinate) -> list[str]:
    oids = history(ledger.path)
    if at is None or at == "head":
        return oids
    selector = str(at)
    if re.fullmatch(r"0|[1-9][0-9]{0,9}", selector):
        require(int(selector) < len(oids), "Snapshot generation not found")
        return oids[: int(selector) + 1]
    if re.fullmatch("[a-f0-9]{12,64}", selector):
        matches = [i for i, oid in enumerate(oids) if oid.startswith(selector)]
    elif re.fullmatch("sha256:[a-f0-9]{64}", selector):
        # Notes are optional, including at genesis. Derive selector candidates
        # from receipts and re-check the selected root after signed replay.
        semantic, generation = genesis.semantic_root, genesis.generation_root
        matches = []
        for i, oid in enumerate(oids):
            if i:
                path = f"changesets/cs-{i:020d}.json"
                record = parse_change_set_record(ledger.record_at(oid, path) or b"", path=path)
                approvals = tuple(
                    sorted(approval_digest(a.attestation).tagged for a in record.approvals)
                )
                semantic = semantic_root_for_record(
                    record, approval_digests=approvals, parent_semantic_root=semantic
                ).tagged
                generation = generation_root(
                    GenerationDescriptor(
                        git_oid=oid,
                        semantic_root=semantic[7:],
                        parent_generation_root=generation[7:],
                    )
                ).tagged
            if selector in (semantic, generation):
                matches.append(i)
                break
    else:
        raise SnapshotError("Invalid snapshot selector")
    require(len(matches) == 1, "Missing or ambiguous snapshot generation")
    return oids[: matches[0] + 1]


def bundle(ledger: GitLedger, oids: list[str], fmt: str) -> bytes:
    repo = ledger.path.parent / "prefix.git"
    init(repo, fmt)
    objects = git(
        ledger.path,
        "pack-objects",
        "--revs",
        "--stdout",
        data=(oids[-1] + "\n").encode(),
        limit=MAX_TOTAL,
    )
    git(repo, "unpack-objects", "-q", data=objects)
    git(repo, "update-ref", MAIN, oids[-1])
    refs = [MAIN]
    # Preserve the exact loose objects and flat notes tree of the v1 bundle.
    # One batch hashes all the notes in this prefix. Only validated hex names
    # from the isolated staging directory enter Git's line-oriented input.
    targets = []
    notes = repo / "snapshot-notes"
    notes.mkdir()
    for oid in sorted(oids):
        require(re.fullmatch(OID, oid))
        note = ledger.read_generation_note(oid)
        if note is not None:
            (notes / oid).write_bytes(note)
            targets.append(oid.encode())
    if targets:
        blobs = git(
            repo.resolve(),
            "-C",
            str(notes),
            "hash-object",
            "-w",
            "--stdin-paths",
            data=b"\n".join(targets) + b"\n",
        ).splitlines()
        entries = (
            b"100644 blob " + blob + b"\t" + target + b"\n"
            for target, blob in zip(targets, blobs, strict=True)
        )
        tree = git(repo, "mktree", data=b"".join(entries)).decode().strip()
        commit = (
            git(repo, "commit-tree", tree, "-m", "Cruxible generation notes 0..G").decode().strip()
        )
        git(repo, "update-ref", NOTES, commit)
        refs.append(NOTES)
    return git(repo, "bundle", "create", "-", *refs)


def _inventory(repo: Path) -> None:
    inventory = git(repo, "cat-file", "--batch-all-objects", "--batch-check").splitlines()
    require(len(inventory) <= MAX_COUNT * 12)
    total = 0
    headers = {}
    for line in inventory:
        oid, kind, size = line.split()
        total += int(size)
        require(
            kind in (b"tree", b"blob", b"commit")
            and int(size) <= MAX_MEMBER
            and total <= MAX_TOTAL,
            "Unsupported or oversized Git object",
        )
        headers[oid] = line
    require(not git(repo, "fsck", "--full", "--strict", "--no-reflogs", "--unreachable").strip())
    require(
        headers.keys()
        == set(git(repo, "rev-list", "--objects", "--no-object-names", "--all").splitlines())
    )
    # Check every unique object, including historical notes and commit messages.
    # The existing Git spool lets us read one bounded payload at a time without
    # materializing the whole expanded history or launching Git per object.
    trees: dict[bytes, tuple[int, list[bytes]]] = {}
    with _git_output(
        repo,
        "cat-file",
        "--batch",
        data=b"\n".join(headers) + b"\n",
        limit=total + len(headers) * 128,
    ) as batch:
        for oid, header in headers.items():
            require(batch.readline(128) == header + b"\n", "Git object inventory mismatch")
            _, kind, size = header.split()
            content = batch.read(int(size))
            require(len(content) == int(size) and batch.read(1) == b"\n", "Truncated Git object")
            check_secret("", content)
            if kind == b"tree":
                trees[oid] = _tree_entries(content, len(oid) // 2)
            del content
        require(not batch.read(1), "Unexpected Git object")
    try:
        _check_tree_sizes(trees)
    finally:
        # The recursive size check closes over its input. Release the private
        # inventory now instead of retaining it until cyclic collection.
        trees.clear()


def _tree_entries(content: bytes, oid_size: int) -> tuple[int, list[bytes]]:
    cursor = blobs = 0
    children = []
    while cursor < len(content):
        zero = content.index(b"\0", cursor)
        mode, _name = content[cursor:zero].split(b" ", 1)
        require(mode in (b"40000", b"100644", b"100755"), "Unsafe snapshot tree mode")
        cursor = zero + 1 + oid_size
        require(cursor <= len(content), "Truncated Git tree entry")
        if mode == b"40000":
            children.append(content[zero + 1 : cursor].hex().encode())
        else:
            blobs += 1
        require(blobs + len(children) <= MAX_COUNT, "Too many Git tree entries")
    return blobs, children


def _check_tree_sizes(trees: dict[bytes, tuple[int, list[bytes]]]) -> None:
    # Reused subtrees count once per occurrence in each flattened listing.
    # Memoize counts by OID so history never materializes the expanded trees.
    @lru_cache(maxsize=None)
    def count(oid: bytes) -> int:
        blobs, children = trees[oid]
        total = blobs + sum(count(child) for child in children)
        require(total <= MAX_COUNT, "Too many Git tree entries")
        return total

    for oid in trees:
        count(oid)
    count.cache_clear()


def unbundle(repo: Path, fmt: str, data: bytes) -> GitLedger:
    ledger = init(repo, fmt)
    path = repo.parent / "ledger.bundle"
    path.write_bytes(data)
    try:
        refs = {}
        for line in git(repo, "bundle", "unbundle", str(path)).decode().splitlines():
            oid, ref = line.split()
            require(re.fullmatch(OID, oid) and ref in (MAIN, NOTES) and ref not in refs)
            refs[ref] = oid
            git(repo, "update-ref", ref, oid)
        require(MAIN in refs)
    finally:
        path.unlink()
    _inventory(repo)
    if NOTES in refs:
        # A v1 export has a single root notes commit. No hidden note history.
        require(len(git(repo, "rev-list", "--parents", NOTES).split()) == 1)
        allowed = set(history(repo))
        seen = set()
        for row in git(repo, "ls-tree", "-rz", NOTES).split(b"\0"):
            if row:
                target = row.split(b"\t", 1)[1].decode().replace("/", "")
                require(
                    target in allowed
                    and target not in seen
                    and ledger.read_generation_note(target) is not None
                )
                seen.add(target)
    return ledger
