"""The daemon's glob listing for ``workspace.file`` (D-R41): sorted, bounded, no links."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from cruxible_client.contracts.workspace_file import (
    WorkspaceFileGlobRequestV1,
    is_workspace_glob,
    parse_authored_workspace_glob,
)
from cruxible_core.documents.workspace_file import (
    DirectoryEntryCache,
    WorkspaceFileReader,
    WorkspaceFileReadRefused,
)


def _request(glob: str, **changes: object) -> WorkspaceFileGlobRequestV1:
    return WorkspaceFileGlobRequestV1.model_validate(
        {
            "logical_source": "test.files",
            "glob": glob,
            "coordinate_type": "database-snapshot-v1",
            "coordinate": {},
            "selector_type": "relation-primary-key-v1",
            "selector": {},
            **changes,
        }
    )


def _reader(root: Path) -> WorkspaceFileReader:
    return WorkspaceFileReader(
        instance_id="inst_test", operating_profile="local", attached_roots=(root,)
    )


def test_a_glob_lists_its_matches_sorted_by_real_name(tmp_path: Path) -> None:
    (tmp_path / "data" / "b").mkdir(parents=True)
    (tmp_path / "data" / "a").mkdir()
    for path in ("data/b/2.json", "data/a/1.json", "data/a/z.json", "data/a/x.txt"):
        (tmp_path / path).write_text("{}")
    (tmp_path / "data" / "a" / ".hidden.json").write_text("{}")
    (tmp_path / "data" / "a" / "dir.json").mkdir()  # a directory never matches
    matches = _reader(tmp_path).expand(_request("data/*/*.json"))
    assert matches == ("data/a/1.json", "data/a/z.json", "data/b/2.json")
    assert _reader(tmp_path).expand(_request("data/a/.*.json")) == ("data/a/.hidden.json",)


def test_a_glob_never_walks_into_a_link_and_never_matches_control_paths(tmp_path: Path) -> None:
    (tmp_path / "real").mkdir()
    (tmp_path / "real" / "f.json").write_text("{}")
    os.symlink(tmp_path / "real", tmp_path / "linked")
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "f.json").write_text("{}")
    assert _reader(tmp_path).expand(_request("*/f.json")) == ("real/f.json",)
    assert _reader(tmp_path).expand(_request(".*/f.json")) == ()


def test_more_matches_than_the_cap_refuse(tmp_path: Path) -> None:
    for index in range(3):
        (tmp_path / f"{index}.json").write_text("{}")
    assert len(_reader(tmp_path).expand(_request("*.json", max_files=3))) == 3
    with pytest.raises(WorkspaceFileReadRefused) as refused:
        _reader(tmp_path).expand(_request("*.json", max_files=2))
    assert refused.value.path_class == "glob_over_cap"


def _examined(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Count the directory entries the glob scan examines, across every scandir."""

    import cruxible_core.documents.workspace_file as module

    counted = [0]
    real = os.scandir

    class _Counting:
        def __init__(self, path: Any) -> None:
            self._inner = real(path)

        def __enter__(self) -> Any:
            return self

        def __exit__(self, *exc: object) -> None:
            self._inner.close()

        def __iter__(self) -> Any:
            for entry in self._inner:
                counted[0] += 1
                yield entry

    monkeypatch.setattr(module.os, "scandir", _Counting)
    return counted


def test_an_over_cap_glob_refuses_as_soon_as_it_passes_the_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """max_files is fixed; the scan stops at the second match, not at the last file."""

    for index in range(3000):
        (tmp_path / f"{index:04d}.json").write_text("{}")
    examined = _examined(monkeypatch)
    with pytest.raises(WorkspaceFileReadRefused) as refused:
        _reader(tmp_path).expand(_request("*.json", max_files=1))
    assert refused.value.path_class == "glob_over_cap"
    assert examined[0] == 2


def test_glob_work_is_bounded_by_the_scan_budget_not_the_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same glob over a small and a large directory: the large one stops at the
    scan budget and refuses typed, never returning a partial list."""

    from cruxible_core.documents.workspace_file import MAX_GLOB_SCAN_ENTRIES

    assert MAX_GLOB_SCAN_ENTRIES == 16_000
    small, large = tmp_path / "small", tmp_path / "large"
    for root, count in ((small, 50), (large, MAX_GLOB_SCAN_ENTRIES + 500)):
        root.mkdir()
        (root / "wanted.json").write_text("{}")
        for index in range(count):
            (root / f"other-{index}.txt").touch()
    examined = _examined(monkeypatch)
    assert _reader(small).expand(_request("want*.json", max_files=5)) == ("wanted.json",)
    assert examined[0] == 51
    examined[0] = 0
    with pytest.raises(WorkspaceFileReadRefused) as refused:
        _reader(large).expand(_request("want*.json", max_files=5))
    assert refused.value.path_class == "glob_scan_budget"
    assert examined[0] == MAX_GLOB_SCAN_ENTRIES + 1


@pytest.mark.parametrize(
    "glob",
    [
        "data/x.json",
        "../*.json",
        "/abs/*.json",
        "pkg/**/*.py/",
        "pkg/**/../x.py",
        "",
    ],
)
def test_a_glob_names_a_pattern_within_its_workspace(glob: str) -> None:
    with pytest.raises(ValidationError):
        _request(glob)


def test_recursive_glob_matches_zero_and_nested_directories_in_utf8_byte_order(
    tmp_path: Path,
) -> None:
    """``starlette/**/*.py`` matches zero-depth and nested files, skips hidden dirs and dirs."""

    files = (
        "starlette/app.py",
        "starlette/Z.py",
        "starlette/a-1/x.py",
        "starlette/a.py",
        "starlette/a/b.py",
        "starlette/a_1/x.py",
        "starlette/middleware/cors.py",
        "starlette/routing/http/handlers.py",
        "starlette/é.py",
    )
    for rel in files:
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("# py\n")
    (tmp_path / "starlette" / "README.md").write_text("docs")
    (tmp_path / "starlette" / ".hidden.py").write_text("# hidden")
    (tmp_path / "starlette" / ".venv").mkdir()
    (tmp_path / "starlette" / ".venv" / "dep.py").write_text("# venv")
    (tmp_path / "starlette" / "dir.py").mkdir()
    (tmp_path / "starlette" / "dir.py" / "inside.py").write_text("# inside dir.py")
    (tmp_path / "other").mkdir()
    (tmp_path / "other" / "app.py").write_text("# other")

    expected = tuple(
        sorted(
            (*files, "starlette/dir.py/inside.py"),
            key=lambda item: item.encode("utf-8"),
        )
    )
    assert _reader(tmp_path).expand(_request("starlette/**/*.py")) == expected
    # Leading ``**`` matches root-level (zero directories) and nested files.
    (tmp_path / "root.py").write_text("# root")
    assert _reader(tmp_path).expand(_request("**/*.py")) == tuple(
        sorted((*expected, "other/app.py", "root.py"), key=lambda item: item.encode("utf-8"))
    )
    # Trailing ``**`` matches every non-hidden descendant file at any depth, never dirs.
    assert _reader(tmp_path).expand(_request("starlette/**")) == tuple(
        sorted((*expected, "starlette/README.md"), key=lambda item: item.encode("utf-8"))
    )
    # Explicit dot-prefixed prefix or leaf still matches non-denied hidden entries.
    (tmp_path / ".config" / "sub").mkdir(parents=True)
    (tmp_path / ".config" / "a.json").write_text("{}")
    (tmp_path / ".config" / "sub" / "b.json").write_text("{}")
    assert _reader(tmp_path).expand(_request(".config/**/*.json")) == (
        ".config/a.json",
        ".config/sub/b.json",
    )
    (tmp_path / "starlette" / ".env").write_text("k=v")
    (tmp_path / "starlette" / "middleware" / ".env").write_text("k=v")
    assert _reader(tmp_path).expand(_request("starlette/**/.env")) == (
        "starlette/.env",
        "starlette/middleware/.env",
    )


def test_recursive_glob_deduplicates_overlapping_matches_and_scans_each_dir_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``**/**`` and ``a/**/b/**/*.py`` emit each file once without rescanning directories."""

    import cruxible_core.documents.workspace_file as module

    for rel in (
        "top.py",
        "a/b/top.py",
        "a/b/b/x.py",
        "a/x/b/y/b/z.py",
    ):
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("# py\n")

    assert _reader(tmp_path).expand(_request("**/**", max_files=4)) == (
        "a/b/b/x.py",
        "a/b/top.py",
        "a/x/b/y/b/z.py",
        "top.py",
    )

    scanned_dirs: list[tuple[int, int]] = []
    real_scandir = os.scandir

    def recording_scandir(target: Any) -> Any:
        st = os.fstat(target) if isinstance(target, int) else os.stat(target)
        scanned_dirs.append((st.st_dev, st.st_ino))
        return real_scandir(target)

    monkeypatch.setattr(module.os, "scandir", recording_scandir)
    assert _reader(tmp_path).expand(_request("a/**/b/**/*.py", max_files=3)) == (
        "a/b/b/x.py",
        "a/b/top.py",
        "a/x/b/y/b/z.py",
    )
    assert len(scanned_dirs) == len(set(scanned_dirs)), "a directory was scanned more than once"


def test_recursive_glob_never_traverses_or_matches_git_cruxible_or_managed_roots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``.git``, ``.cruxible`` (case-insensitively) and managed roots are never entered."""

    import cruxible_core.documents.workspace_file as module
    from cruxible_core.documents.workspace_file import MAX_GLOB_DEPTH

    workspace = tmp_path / "workspace"
    managed = workspace / "managed"
    (workspace / "pkg").mkdir(parents=True)
    (workspace / "pkg" / "ok.py").write_text("# ok")
    (managed / "sub").mkdir(parents=True)
    (managed / "sub" / "secret.py").write_text("# managed")

    # Deep tree inside .git (deeper than MAX_GLOB_DEPTH) must never be entered or trip depth.
    deep_git = workspace / ".git"
    for level in range(MAX_GLOB_DEPTH + 5):
        deep_git = deep_git / f"d{level}"
    deep_git.mkdir(parents=True)
    (deep_git / "hook.py").write_text("# git")

    (workspace / "pkg" / ".Git").mkdir()
    (workspace / "pkg" / ".Git" / "nested.py").write_text("# git mixed case")
    (workspace / ".cruxible").mkdir()
    (workspace / ".cruxible" / "on_tick.py").write_text("# control")
    (workspace / "pkg" / ".CRUXIBLE").mkdir()
    (workspace / "pkg" / ".CRUXIBLE" / "script.py").write_text("# control upper")

    scanned_inodes: set[tuple[int, int]] = set()
    real_scandir = os.scandir

    def recording_scandir(target: Any) -> Any:
        st = os.fstat(target) if isinstance(target, int) else os.stat(target)
        scanned_inodes.add((st.st_dev, st.st_ino))
        return real_scandir(target)

    monkeypatch.setattr(module.os, "scandir", recording_scandir)
    reader = WorkspaceFileReader(
        instance_id="inst_test",
        operating_profile="local",
        attached_roots=(workspace,),
        managed_roots=(managed,),
    )

    assert reader.expand(_request("**/*.py")) == ("pkg/ok.py",)
    assert reader.expand(_request("**/**")) == ("pkg/ok.py",)
    for pattern in (
        ".*/**/*.py",
        ".git/**/*.py",
        ".GIT/**/*.py",
        ".cruxible/**/*.py",
        ".CRUXIBLE/**/*.py",
        "pkg/**/.*/*.py",
        "pkg/**/.Git/*.py",
        "pkg/**/.CRUXIBLE/*.py",
        "managed/**/*.py",
        "MANAGED/**/*.py",
    ):
        assert reader.expand(_request(pattern)) == (), pattern

    forbidden_inodes = {
        (st.st_dev, st.st_ino)
        for p in (
            workspace / ".git",
            workspace / "pkg" / ".Git",
            workspace / ".cruxible",
            workspace / "pkg" / ".CRUXIBLE",
            managed,
        )
        for st in (os.lstat(p),)
    }
    assert scanned_inodes.isdisjoint(forbidden_inodes)


def test_recursive_glob_never_follows_directory_symlinks_or_cycles(tmp_path: Path) -> None:
    """Symlinks to outside dirs or ancestor dirs are skipped; leaf symlinks are never followed."""

    workspace = tmp_path / "workspace"
    outside = tmp_path / "outside"
    (workspace / "pkg" / "sub").mkdir(parents=True)
    (outside / "nested").mkdir(parents=True)
    (workspace / "pkg" / "ok.py").write_text("# ok")
    (outside / "secret.py").write_text("# secret")
    (outside / "nested" / "deep.py").write_text("# deep secret")

    os.symlink(outside, workspace / "pkg" / "escape")
    os.symlink(outside, workspace / "top_escape")
    os.symlink(workspace / "pkg", workspace / "pkg" / "sub" / "loop")

    reader = _reader(workspace)
    assert reader.expand(_request("pkg/**/*.py")) == ("pkg/ok.py",)
    assert reader.expand(_request("**/*.py")) == ("pkg/ok.py",)
    assert reader.expand(_request("top_escape/**/*.py")) == ()


def test_recursive_glob_refuses_depth_limit_fail_closed(tmp_path: Path) -> None:
    """Traversing up to ``MAX_GLOB_DEPTH`` succeeds; one level deeper refuses fail-closed."""

    from cruxible_core.documents.workspace_file import MAX_GLOB_DEPTH

    at_limit = tmp_path / "at_limit"
    cursor = at_limit
    for level in range(MAX_GLOB_DEPTH):
        cursor = cursor / f"d{level:02d}"
    cursor.mkdir(parents=True)
    (cursor / "leaf.py").write_text("# at limit")
    expected_rel = "/".join(f"d{level:02d}" for level in range(MAX_GLOB_DEPTH)) + "/leaf.py"
    assert _reader(at_limit).expand(_request("**/*.py")) == (expected_rel,)

    over_limit = tmp_path / "over_limit"
    cursor = over_limit
    for level in range(MAX_GLOB_DEPTH + 1):
        cursor = cursor / f"d{level:02d}"
    cursor.mkdir(parents=True)
    (cursor / "too_deep.py").write_text("# over limit")
    (over_limit / "shallow.py").write_text("# shallow")
    with pytest.raises(WorkspaceFileReadRefused) as refused:
        _reader(over_limit).expand(_request("**/*.py"))
    assert refused.value.path_class == "glob_scan_budget"
    assert f"deeper than {MAX_GLOB_DEPTH} directory levels" in str(refused.value)


def test_recursive_glob_refuses_scan_budget_across_nested_directories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The global directory-entry scan bound spans every directory visited by ``**``."""

    import cruxible_core.documents.workspace_file as module

    monkeypatch.setattr(module, "MAX_GLOB_SCAN_ENTRIES", 25)
    for directory in range(6):
        subdir = tmp_path / "pkg" / f"d{directory}"
        subdir.mkdir(parents=True)
        for index in range(5):
            (subdir / f"f{index}.txt").touch()
    (tmp_path / "pkg" / "wanted.py").write_text("# py")

    examined = _examined(monkeypatch)
    with pytest.raises(WorkspaceFileReadRefused) as refused:
        _reader(tmp_path).expand(_request("pkg/**/*.py"))
    assert refused.value.path_class == "glob_scan_budget"
    # 1 literal probe for "pkg" + 25 scandir entries = 26 examined -> refuses on entry 26.
    assert examined[0] <= 26


def test_recursive_glob_literal_leaf_and_over_cap_and_leaf_symlink_refusal(
    tmp_path: Path,
) -> None:
    """Literal leaves after ``**`` match files (never dirs); over-cap and leaf symlinks refuse."""

    from datetime import UTC, datetime

    from cruxible_client.contracts.projection import AcceptedCoordinate

    workspace = tmp_path / "workspace"
    outside = tmp_path / "outside"
    (workspace / "a" / "x").mkdir(parents=True)
    (workspace / "a" / "y" / "b").mkdir(parents=True)
    (outside).mkdir()
    (workspace / "a" / "b").write_text("zero-dir")
    (workspace / "a" / "x" / "b").write_text("nested")
    (workspace / "a" / "y" / "b" / "c.py").write_text("# inside dir named b")
    (outside / "secret.py").write_text("# outside")
    os.symlink(outside / "secret.py", workspace / "a" / "x" / "link.py")

    reader = _reader(workspace)
    assert reader.expand(_request("a/**/b")) == ("a/b", "a/x/b")
    assert reader.expand(_request("a/**/*.py")) == ("a/x/link.py", "a/y/b/c.py")

    # Reading the matched leaf symlink refuses strictly no-follow without reading outside.
    executed = reader.resolve(_request("a/**/*.py").member("a/x/link.py"))
    with pytest.raises(WorkspaceFileReadRefused) as symlink_refused:
        reader.read(
            executed,
            run_id="RUN-symlink",
            admission_binding_digest="sha256:" + "1" * 64,
            occurrence_path="source:read",
            policy_coordinate=AcceptedCoordinate(
                git_oid="a" * 64,
                semantic_root="sha256:" + "b" * 64,
                generation_root="sha256:" + "c" * 64,
                compiler_digest="sha256:" + "d" * 64,
            ),
            resolved_max_bytes=1024,
            derived_request_digest="sha256:" + "2" * 64,
            read_at=datetime(2026, 9, 2, tzinfo=UTC),
        )
    assert symlink_refused.value.path_class == "symlink"

    # Over-cap across nested directories refuses glob_over_cap.
    with pytest.raises(WorkspaceFileReadRefused) as cap_refused:
        reader.expand(_request("a/**/*.py", max_files=1))
    assert cap_refused.value.path_class == "glob_over_cap"


def test_a_glob_input_is_told_apart_and_never_carries_the_binding_digest() -> None:
    assert is_workspace_glob({"glob": "*.json"})
    assert not is_workspace_glob({"relative_path": "a.json"})
    from cruxible_client.contracts.workspace_file import WorkspaceReadShape

    shape = WorkspaceReadShape(
        coordinate_type="http-response-v1", selector_type="whole-response-v1", replayability="exact"
    )
    with pytest.raises(ValueError, match="resolved by the daemon"):
        parse_authored_workspace_glob({"glob": "*.json", "workspace_binding_digest": "x"}, shape)
    # The glob core performs: the authored glob and cap, the kind's source shape.
    glob = parse_authored_workspace_glob(
        {"logical_source": "test.files", "glob": "*.json", "max_files": 5}, shape
    )
    assert (glob.glob, glob.max_files, glob.coordinate_type) == ("*.json", 5, "http-response-v1")
    assert glob.member("a.json").selector == {"whole": True}


# -- directory-entry cache correctness (F3): a stale candidate is never consumed -----

#: Never a real descriptor; the fakes below act only on this sentinel so every
#: other ``os`` call in the process (including pytest's own) passes through.
FAKE_FD = 999_999


@dataclass
class _FakeStat:
    st_dev: int
    st_ino: int
    st_mtime_ns: int = 0
    st_ctime_ns: int = 0


class _FakeDirectory:
    """A directory's live ``name -> inode`` state, independent of any real filesystem.

    Lets the cache-staleness regressions construct exact before/after states
    (a rename immediately followed by a distinct recreate under the freed
    name, a directory inode reused for unrelated content) deterministically,
    without depending on the host filesystem's own case-sensitivity or
    timer resolution -- the same effect the review's own mocked-filesystem
    probes used.
    """

    def __init__(self, *, dev: int = 1, ino: int = 42) -> None:
        self.dev = dev
        self.ino = ino
        self.mtime_ns = 1_000
        self.ctime_ns = 1_000
        self.entries: dict[str, int] = {}
        self._next_ino = 100

    def create(self, name: str) -> int:
        self._next_ino += 1
        self.entries[name] = self._next_ino
        self.mtime_ns += 1
        self.ctime_ns += 1
        return self.entries[name]

    def remove(self, name: str) -> None:
        del self.entries[name]
        self.mtime_ns += 1
        self.ctime_ns += 1

    def identity(self) -> tuple[int, int, int, int]:
        return (self.dev, self.ino, self.mtime_ns, self.ctime_ns)

    def stat(self) -> _FakeStat:
        return _FakeStat(self.dev, self.ino, self.mtime_ns, self.ctime_ns)

    def stat_of(self, name: str) -> _FakeStat:
        return _FakeStat(self.dev, self.entries[name])


@pytest.fixture
def fake_directory(monkeypatch: pytest.MonkeyPatch) -> _FakeDirectory:
    directory = _FakeDirectory()
    real_fstat, real_listdir, real_stat = os.fstat, os.listdir, os.stat

    def fake_fstat(fd: int, *a: Any, **kw: Any) -> Any:
        if fd == FAKE_FD:
            return directory.stat()
        return real_fstat(fd, *a, **kw)

    def fake_listdir(path: Any = ".", *a: Any, **kw: Any) -> list[str]:
        if path == FAKE_FD:
            return list(directory.entries)
        return real_listdir(path, *a, **kw)

    def fake_stat(path: Any, *a: Any, dir_fd: int | None = None, **kw: Any) -> Any:
        if dir_fd == FAKE_FD:
            name = path if isinstance(path, str) else os.fsdecode(path)
            if name not in directory.entries:
                raise FileNotFoundError(name)
            return directory.stat_of(name)
        return real_stat(path, *a, dir_fd=dir_fd, **kw)

    monkeypatch.setattr(os, "fstat", fake_fstat)
    monkeypatch.setattr(os, "listdir", fake_listdir)
    monkeypatch.setattr(os, "stat", fake_stat)
    return directory


def test_a_renamed_and_recreated_name_is_never_consumed_from_a_stale_cache(
    fake_directory: _FakeDirectory,
) -> None:
    """``FOO.json`` renamed to ``Foo.json``, then a new ``FOO.json`` created (F3).

    The cache is seeded *after* the rename, so its listing holds only
    ``Foo.json`` -- never the literal string ``FOO.json`` -- which is what
    makes the fast exact-match path miss and fall to the case-folding
    fallback below. A new, distinct ``FOO.json`` is then created. Even when
    the directory-level staleness check is defeated on purpose (its
    recorded identity is forced to agree, simulating coarse clock
    resolution), the per-candidate identity check -- a fresh stat of the
    requested name compared against a fresh stat of the cached candidate --
    must still catch the mismatch and force a relist: the read must consume
    the live ``FOO.json`` (its new inode), never the stale ``Foo.json``.
    """

    old_ino = fake_directory.create("FOO.json")
    fake_directory.remove("FOO.json")
    fake_directory.entries["Foo.json"] = old_ino  # the rename, under another name

    cache: DirectoryEntryCache = {}
    WorkspaceFileReader._directory_entries(FAKE_FD, cache=cache)
    key = (fake_directory.dev, fake_directory.ino)
    _, stale_entries, stale_by_name = cache[key]
    assert stale_entries == ("Foo.json",)  # the stale listing holds only the renamed name
    assert "FOO.json" not in stale_by_name  # so the exact-match fast path cannot hit

    new_ino = fake_directory.create("FOO.json")
    assert new_ino != old_ino

    # Defeat the directory-level staleness check on purpose: only the
    # per-candidate check protects the read from here.
    cache[key] = (fake_directory.identity(), stale_entries, stale_by_name)

    resolved = WorkspaceFileReader._resolve_component(FAKE_FD, "FOO.json", cache)
    assert resolved is None, "a stale candidate must never be trusted on its word alone"

    actual, verified_identity = WorkspaceFileReader._actual_component(
        FAKE_FD, "FOO.json", cache=cache
    )
    assert actual == "FOO.json"
    assert verified_identity is None  # resolved by exact match once relisted, nothing substituted
    opened = os.stat("FOO.json", dir_fd=FAKE_FD, follow_symlinks=False)
    assert opened.st_ino == new_ino  # the live file, not the renamed original

    # The cache is fresh now: the renamed file resolves correctly too.
    renamed, _ = WorkspaceFileReader._actual_component(FAKE_FD, "Foo.json", cache=cache)
    assert renamed == "Foo.json"


def test_a_listing_that_changes_mid_glob_relists_once_for_the_new_name(
    fake_directory: _FakeDirectory,
) -> None:
    """A file created after the shared cache was seeded is still read correctly."""

    fake_directory.create("a.json")
    cache: DirectoryEntryCache = {}
    WorkspaceFileReader._directory_entries(FAKE_FD, cache=cache)
    resolved_a, _ = WorkspaceFileReader._actual_component(FAKE_FD, "a.json", cache=cache)
    assert resolved_a == "a.json"

    fake_directory.create("b.json")
    resolved_b, _ = WorkspaceFileReader._actual_component(FAKE_FD, "b.json", cache=cache)
    assert resolved_b == "b.json"
    # The relist is itself cached: a further lookup costs no further listing.
    key = (fake_directory.dev, fake_directory.ino)
    assert cache[key][0] == fake_directory.identity()
    resolved_a_again, _ = WorkspaceFileReader._actual_component(FAKE_FD, "a.json", cache=cache)
    assert resolved_a_again == "a.json"


def test_a_directory_inode_reused_for_different_content_is_never_trusted(
    fake_directory: _FakeDirectory,
) -> None:
    """A stale cache entry keyed by a reused ``(device, inode)`` is never reused."""

    key = (fake_directory.dev, fake_directory.ino)
    cache: DirectoryEntryCache = {
        key: (
            (fake_directory.dev, fake_directory.ino, 1, 1),
            ("ghost.json",),
            frozenset({"ghost.json"}),
        )
    }
    fake_directory.create("real.json")
    fake_directory.mtime_ns = fake_directory.ctime_ns = 99_999  # a later, unrelated directory

    entries, by_name = WorkspaceFileReader._directory_entries(FAKE_FD, cache=cache)
    assert entries == ("real.json",)
    assert "ghost.json" not in by_name


def test_workspace_reader_refuses_when_root_ancestor_is_swapped_for_symlink(
    tmp_path: Path,
) -> None:
    """Swapping an ancestor directory of an authorized root to a symlink refuses fail-closed."""

    from datetime import UTC, datetime

    from cruxible_client.contracts.projection import AcceptedCoordinate

    parent = tmp_path / "parent"
    workspace = parent / "workspace"
    workspace.mkdir(parents=True)
    (workspace / "ok.py").write_text("# inside")

    outside = tmp_path / "outside"
    (outside / "workspace").mkdir(parents=True)
    (outside / "workspace" / "secret.py").write_text("# escaped")

    reader = _reader(workspace)
    resolved_req = reader.resolve(_request("**/*.py").member("ok.py"))
    assert reader.expand(_request("**/*.py")) == ("ok.py",)

    # Swap the ancestor directory (`parent`) with a symlink pointing outside.
    relocated = tmp_path / "parent_orig"
    parent.rename(relocated)
    os.symlink(outside, parent)

    with pytest.raises(WorkspaceFileReadRefused) as expand_refused:
        reader.expand(_request("**/*.py"))
    assert expand_refused.value.path_class == "symlink"

    assert reader.presence("secret.py") == ("refused", "symlink")

    with pytest.raises(WorkspaceFileReadRefused) as read_refused:
        reader.read(
            resolved_req,
            run_id="run-ancestor-symlink",
            admission_binding_digest="sha256:" + "0" * 64,
            occurrence_path="node",
            policy_coordinate=AcceptedCoordinate(
                git_oid="a" * 64,
                semantic_root="sha256:" + "b" * 64,
                generation_root="sha256:" + "c" * 64,
                compiler_digest="sha256:" + "d" * 64,
            ),
            resolved_max_bytes=1024,
            derived_request_digest="sha256:" + "0" * 64,
            read_at=datetime(2026, 12, 3, tzinfo=UTC),
        )
    assert read_refused.value.path_class == "symlink"

    # A fresh per-run reader bound to the canonical path recorded at attachment
    # must also refuse after the ancestor symlink swap (never re-resolving it).
    bound_root = (relocated / "workspace").resolve()
    recorded_path = parent.resolve(strict=False)
    assert recorded_path == (outside).resolve()
    bound_workspace = tmp_path.resolve() / "parent" / "workspace"
    assert bound_workspace != bound_root
    fresh_reader = WorkspaceFileReader(
        instance_id="inst_test",
        operating_profile="local",
        attached_roots=(bound_workspace,),
        attached_roots_bound=True,
    )
    with pytest.raises(WorkspaceFileReadRefused) as fresh_expand:
        fresh_reader.expand(_request("**/*.py"))
    assert fresh_expand.value.path_class == "symlink"
    assert fresh_reader.presence("secret.py") == ("refused", "symlink")
    fresh_req = fresh_reader.resolve(_request("**/*.py").member("secret.py"))
    with pytest.raises(WorkspaceFileReadRefused) as fresh_read:
        fresh_reader.read(
            fresh_req,
            run_id="run-fresh-ancestor-symlink",
            admission_binding_digest="sha256:" + "0" * 64,
            occurrence_path="node",
            policy_coordinate=AcceptedCoordinate(
                git_oid="a" * 64,
                semantic_root="sha256:" + "b" * 64,
                generation_root="sha256:" + "c" * 64,
                compiler_digest="sha256:" + "d" * 64,
            ),
            resolved_max_bytes=1024,
            derived_request_digest="sha256:" + "0" * 64,
            read_at=datetime(2026, 12, 3, tzinfo=UTC),
        )
    assert fresh_read.value.path_class == "symlink"

    # An operator-configured root bound via operational_roots_bound=True must also refuse.
    op_reader = WorkspaceFileReader(
        instance_id="inst_test",
        operating_profile="local",
        attached_roots=(),
        operational_allowed_roots=(bound_workspace,),
        operational_roots_bound=True,
    )
    with pytest.raises(WorkspaceFileReadRefused) as op_expand:
        op_reader.expand(_request("**/*.py"))
    assert op_expand.value.path_class == "symlink"
    assert op_reader.presence("secret.py") == ("refused", "symlink")


def test_recursive_glob_refuses_unexpected_open_oserror_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unexpected OSErrors (e.g. EIO) opening a traversed directory refuse instead of skipping."""

    import errno

    import cruxible_core.documents.workspace_file as module

    workspace = tmp_path / "workspace"
    (workspace / "pkg" / "broken").mkdir(parents=True)
    (workspace / "pkg" / "ok.py").write_text("# ok")
    (workspace / "pkg" / "broken" / "hidden.py").write_text("# hidden")

    real_open = module.os.open

    def flaky_open(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        if path == "broken" and "dir_fd" in kwargs:
            raise OSError(errno.EIO, "simulated i/o error")
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(module.os, "open", flaky_open)
    with pytest.raises(WorkspaceFileReadRefused) as refused:
        _reader(workspace).expand(_request("pkg/**/*.py"))
    assert refused.value.path_class == "unreadable"


def test_non_recursive_literal_prefix_deeper_than_max_glob_depth_still_matches(
    tmp_path: Path,
) -> None:
    """Explicit non-recursive literal prefixes deeper than MAX_GLOB_DEPTH are not regressed."""

    from cruxible_core.documents.workspace_file import MAX_GLOB_DEPTH

    workspace = tmp_path / "workspace"
    cursor = workspace
    dirs = [f"d{level:02d}" for level in range(MAX_GLOB_DEPTH + 2)]
    for part in dirs:
        cursor = cursor / part
    cursor.mkdir(parents=True)
    (cursor / "leaf.py").write_text("# deep literal")

    pattern = "/".join(dirs) + "/*.py"
    expected = "/".join(dirs) + "/leaf.py"
    assert _reader(workspace).expand(_request(pattern)) == (expected,)
