"""Daemon-local, no-follow reads for the ``workspace.file`` Provider."""

from __future__ import annotations

import base64
import errno
import fcntl
import fnmatch
import hashlib
import os
import stat
import sys
import unicodedata
from collections import deque
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Literal

from cruxible_client.contracts.canonical import (
    ArtifactDigest,
    CanonicalValue,
    Sha256Value,
    normalize_canonical,
    typed_digest,
)
from cruxible_client.contracts.projection import AcceptedCoordinate
from cruxible_client.contracts.temporal import ensure_utc
from cruxible_client.contracts.workspace_file import (
    MAX_WORKSPACE_GLOB_FILES,
    ExecutedWorkspaceFileGlobRequestV1,
    ExecutedWorkspaceFileSourceRequestV2,
    SourceReadReceipt,
    WorkspaceFileGlobRequestV1,
    WorkspaceFilePathClass,
    WorkspaceFileSourceRequest,
    WorkspaceFileSourceRequestV2,
)

#: What a presence check finds at one workspace path: the file, nothing, or a
#: path the reader would refuse (with its path class).
WorkspaceFilePresence = tuple[
    Literal["present", "absent", "refused"], WorkspaceFilePathClass | None
]


class WorkspaceFileReadRefused(Exception):
    """Typed pre-spawn refusal with a runnable repair."""

    code = "workspace_file_read_refused"

    def __init__(
        self,
        path_class: WorkspaceFilePathClass,
        message: str,
        *,
        workspace_names: tuple[str, ...] = (),
    ) -> None:
        self.path_class = path_class
        #: The logical names of the authorized roots, when naming one is the repair.
        self.workspace_names = workspace_names
        self.repair_commands = (
            (
                "name one of the authorized workspaces in the Source request's `workspace`: "
                + ", ".join(workspace_names),
            )
            if workspace_names
            else (
                "select a regular non-linked file inside an attached or operationally allowed root",
            )
        )
        super().__init__(message)


#: The most directory entries one glob read examines, across every pattern
#: component: sixteen times the largest match cap (D-R41). Past it the read
#: refuses ``glob_scan_budget``, so a glob's namespace work is bounded whatever
#: the workspace holds.
MAX_GLOB_SCAN_ENTRIES = 16 * MAX_WORKSPACE_GLOB_FILES

#: The deepest directory nesting one glob read traverses below the workspace
#: root. Attempting to descend into a real directory deeper than this refuses
#: ``glob_scan_budget`` before any member file is read.
MAX_GLOB_DEPTH = 32


def _normalize_glob_parts(glob: str) -> tuple[str, ...]:
    """Split a validated glob and collapse consecutive ``**`` components."""

    collapsed: list[str] = []
    for part in glob.split("/"):
        if part == "**" and collapsed and collapsed[-1] == "**":
            continue
        collapsed.append(part)
    return tuple(collapsed)


def _is_wildcard_component(part: str) -> bool:
    return part == "**" or any(character in part for character in "*?[")


def _component_matches(name: str, pattern: str) -> bool:
    if name.startswith(".") and not pattern.startswith("."):
        return False
    return fnmatch.fnmatchcase(name, pattern)


def _epsilon_table(parts: tuple[str, ...]) -> tuple[frozenset[int], ...]:
    """For each index, every index reachable via zero-directory ``**`` skips.

    A non-leaf ``**`` may match zero directories, so state ``i`` also activates
    state ``i + 1`` (and transitively any further zero-directory skips). A
    trailing ``**`` matches files in the current directory and its descendants,
    so it has no zero-component skip past the leaf.
    """

    last = len(parts) - 1
    closures: list[frozenset[int]] = []
    for start in range(len(parts)):
        reached = {start}
        index = start
        while index < last and parts[index] == "**":
            index += 1
            reached.add(index)
        closures.append(frozenset(reached))
    return tuple(closures)


def _close_targets(targets: Iterable[int], closures: tuple[frozenset[int], ...]) -> frozenset[int]:
    closed: set[int] = set()
    for index in targets:
        closed.update(closures[index])
    return frozenset(closed)


class WorkspaceReadOverRunBudget(Exception):
    """A file holds more bytes than the run's remaining Capture-byte budget.

    Raised while reading, once ``read_bytes`` (at most the budget plus one byte)
    have been read: the rest is never read, and nothing is stored. Not a
    refusal of the path: the run refuses for its byte budget.
    """

    def __init__(self, *, run_budget_bytes: int, read_bytes: int) -> None:
        self.run_budget_bytes = run_budget_bytes
        self.read_bytes = read_bytes
        super().__init__("workspace source exceeds the run's remaining Capture-byte budget")


def workspace_binding_digest(*, instance_id: str, canonical_root: Path) -> str:
    """Return the only root identity allowed to leave daemon-local configuration."""

    return typed_digest(
        Sha256Value,
        "playbill-workspace-binding-v1",
        {"instance_id": instance_id, "canonical_root": str(canonical_root)},
    ).tagged


@dataclass(frozen=True)
class WorkspaceFileReadResultV1:
    provider_input: CanonicalValue
    receipt: SourceReadReceipt


#: One directory's identity at the moment it was listed: ``(device, inode,
#: st_mtime_ns, st_ctime_ns)``. A cache entry is reused only while a fresh
#: stat of the same directory still matches it, so content changed since (or
#: a directory inode reused for a different directory) normally relists. The
#: listing is only ever a hint: a name it substitutes is checked against the
#: opened descriptor before use, so a stale entry costs a relist or a refusal,
#: never a wrong read.
DirectoryIdentity = tuple[int, int, int, int]

#: One glob operation's shared directory-entry cache (D-R41): a real
#: directory's identity, listing and name-set, keyed by its ``(device,
#: inode)`` so every matched member under it reuses one listing instead of
#: relisting it. Callers create a fresh cache per glob operation; it is
#: never kept longer.
DirectoryEntryCache = dict[
    tuple[int, int], tuple[DirectoryIdentity, tuple[str, ...], frozenset[str]]
]


class WorkspaceFileReader:
    """Read one regular file under an exact authorized root without following links."""

    def __init__(
        self,
        *,
        instance_id: str,
        operating_profile: Literal["local", "cloud"],
        attached_roots: Sequence[Path],
        attached_roots_bound: bool = False,
        operational_allowed_roots: Sequence[Path] = (),
        operational_roots_bound: bool = False,
        managed_roots: Sequence[Path] = (),
        daemon_owned: bool = False,
    ) -> None:
        self.instance_id = instance_id
        self.operating_profile = operating_profile
        #: Every root is one the daemon itself staged (a Capture upload's
        #: ``uploads`` workspace), never a client mount, so a cloud profile
        #: reads it too.
        self.daemon_owned = daemon_owned
        self._attached = self._canonical_roots(attached_roots, preserve_bound=attached_roots_bound)
        self._roots = tuple(
            sorted(
                {
                    *self._attached,
                    *self._canonical_roots(
                        operational_allowed_roots, preserve_bound=operational_roots_bound
                    ),
                },
                key=lambda item: str(item).encode("utf-8"),
            )
        )
        self._managed_roots = self._canonical_roots(managed_roots, require_directory=False)

    @staticmethod
    def _canonical_roots(
        roots: Sequence[Path],
        *,
        require_directory: bool = True,
        preserve_bound: bool = False,
    ) -> tuple[Path, ...]:
        resolved: set[Path] = set()
        for raw in roots:
            if preserve_bound:
                bound = raw.expanduser()
                if not bound.is_absolute():
                    raise WorkspaceFileReadRefused("binding", "authorized root is unavailable")
                resolved.add(bound)
                continue
            try:
                root = raw.expanduser().resolve(strict=require_directory)
            except OSError as exc:
                raise WorkspaceFileReadRefused("binding", "authorized root is unavailable") from exc
            if require_directory and not root.is_dir():
                raise WorkspaceFileReadRefused("binding", "authorized root is not a directory")
            resolved.add(root)
        return tuple(sorted(resolved, key=lambda item: str(item).encode("utf-8")))

    @property
    def binding_digests(self) -> tuple[str, ...]:
        return tuple(
            workspace_binding_digest(instance_id=self.instance_id, canonical_root=root)
            for root in self._roots
        )

    @property
    def workspace_names(self) -> tuple[str, ...]:
        """Each authorized root's logical name (its last component), sorted and unique."""

        return tuple(sorted({root.name for root in self._roots}, key=lambda n: n.encode("utf-8")))

    def resolve(
        self, request: WorkspaceFileSourceRequestV2
    ) -> ExecutedWorkspaceFileSourceRequestV2:
        """Resolve an authored request's workspace to the root the daemon will read.

        Unnamed: the instance's attached workspace, else its only authorized
        root; several and none attached refuses ``workspace_unnamed`` listing
        the names. Named: the one authorized root of that name; none, or
        several, refuses ``workspace_unknown`` listing the names. The binding
        digest of the resolved root is the daemon's to record, never the
        author's.
        """

        root = self._resolve_root(request.workspace)
        return ExecutedWorkspaceFileSourceRequestV2.executing(
            request,
            workspace=root.name,
            binding_digest=workspace_binding_digest(
                instance_id=self.instance_id, canonical_root=root
            ),
        )

    def resolve_glob(
        self, request: WorkspaceFileGlobRequestV1
    ) -> ExecutedWorkspaceFileGlobRequestV1:
        """Resolve an authored glob request's workspace to the root the daemon will read."""

        root = self._resolve_root(request.workspace)
        return ExecutedWorkspaceFileGlobRequestV1.executing(
            request,
            workspace=root.name,
            binding_digest=workspace_binding_digest(
                instance_id=self.instance_id, canonical_root=root
            ),
        )

    def _resolve_root(self, workspace: str | None) -> Path:
        """The one authorized root an authored ``workspace`` (or its absence) names."""

        if self.operating_profile == "cloud" and not self.daemon_owned:
            raise WorkspaceFileReadRefused(
                "cloud_no_mounts", "cloud profile has no daemon-local workspace mounts"
            )
        if workspace is None:
            candidates = self._attached if len(self._attached) == 1 else self._roots
            if not candidates:
                raise WorkspaceFileReadRefused(
                    "binding", "no workspace is attached or operationally allowed"
                )
            if len(candidates) > 1:
                raise WorkspaceFileReadRefused(
                    "workspace_unnamed",
                    "several workspaces are authorized and the Source request names none",
                    workspace_names=self.workspace_names,
                )
        else:
            candidates = tuple(root for root in self._roots if root.name == workspace)
            if len(candidates) != 1:
                raise WorkspaceFileReadRefused(
                    "workspace_unknown",
                    (
                        f"no authorized workspace is named {workspace!r}"
                        if not candidates
                        else f"several authorized workspaces are named {workspace!r}"
                    ),
                    workspace_names=self.workspace_names,
                )
        (root,) = candidates
        return root

    def expand(self, request: WorkspaceFileGlobRequestV1) -> tuple[str, ...]:
        """The unique relative paths a glob matches under its workspace, sorted, within its bounds.

        Supports single-component patterns (``*``, ``?``, ``[...]``) and bounded
        recursive ``**`` components (zero or more non-hidden directories, or any
        non-hidden descendant file when trailing). Each reachable real directory
        is opened strictly no-follow from the root descriptor and scanned at
        most once via NFA state-set tracking, so overlapping ``**`` patterns
        never emit duplicate paths or rescan directories.

        A match is a candidate only: each is read afterwards as an ordinary
        one-file read, which applies every containment and no-follow check.
        Hidden entries match only a pattern that starts with ``.`` (so ``**``
        never traverses hidden directories), and Git metadata (``.git``),
        Cruxible control paths (``.cruxible``), client custody files and managed
        roots are never traversed or matched (case-insensitively).

        The work is bounded whatever the workspace holds: the scan refuses
        ``glob_over_cap`` as soon as unique matches pass ``max_files``, and
        ``glob_scan_budget`` once it has examined more than
        ``MAX_GLOB_SCAN_ENTRIES`` directory entries across the traversal or
        would descend deeper than ``MAX_GLOB_DEPTH`` directory levels. Every
        overflow refuses before any member file is read: a refusal is never a
        truncated list and never says a file is absent; a result is every
        unique match, sorted by its UTF-8 path bytes.
        """

        root = self._resolve_root(request.workspace)
        parts = (
            tuple(request.glob.split("/"))
            if request.literal
            else _normalize_glob_parts(request.glob)
        )
        has_doublestar = not request.literal and "**" in parts
        closures = (
            tuple(frozenset({i}) for i in range(len(parts)))
            if request.literal
            else _epsilon_table(parts)
        )
        last = len(parts) - 1
        flags_directory = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        try:
            root_fd = os.open(root, flags_directory)
        except (FileNotFoundError, NotADirectoryError):
            return ()
        except PermissionError as exc:
            raise WorkspaceFileReadRefused(
                "unreadable", "a workspace glob directory cannot be listed"
            ) from exc
        except OSError as exc:
            raise WorkspaceFileReadRefused(
                "symlink" if exc.errno == errno.ELOOP else "binding",
                "authorized root is unavailable",
            ) from exc

        examined = 0
        matches: set[str] = set()

        def examine() -> None:
            nonlocal examined
            examined += 1
            if examined > MAX_GLOB_SCAN_ENTRIES:
                raise WorkspaceFileReadRefused(
                    "glob_scan_budget",
                    f"the glob examined more than {MAX_GLOB_SCAN_ENTRIES} directory entries; "
                    "name a narrower pattern or a directory holding fewer entries",
                )

        try:
            root_real = self._fd_path(root_fd)
            if root_real != root:
                raise WorkspaceFileReadRefused(
                    "symlink", "authorized workspace root resolved outside its bound location"
                )
            self._check_managed_root(root_real)
            self._deny_path(tuple(root_real.parts))
            queue: deque[tuple[tuple[str, ...], frozenset[int]]] = deque([((), closures[0])])
            while queue:
                prefix_parts, states = queue.popleft()
                next_depth = len(prefix_parts) + 1

                doublestar_leaf = not request.literal and last in states and parts[last] == "**"
                leaf_pattern = None if (last not in states or doublestar_leaf) else parts[last]
                leaf_is_wildcard = (
                    not request.literal
                    and leaf_pattern is not None
                    and _is_wildcard_component(leaf_pattern)
                )
                doublestar_dirs = tuple(
                    index for index in states if not request.literal and parts[index] == "**"
                )
                dir_literals: dict[str, set[int]] = {}
                dir_wildcards: dict[str, set[int]] = {}
                for index in states:
                    if index >= last:
                        continue
                    part = parts[index]
                    if not request.literal and part == "**":
                        continue
                    if not request.literal and _is_wildcard_component(part):
                        dir_wildcards.setdefault(part, set()).add(index + 1)
                    else:
                        dir_literals.setdefault(part, set()).add(index + 1)

                needs_scan = (
                    doublestar_leaf
                    or leaf_is_wildcard
                    or bool(doublestar_dirs)
                    or bool(dir_wildcards)
                )

                if not prefix_parts:
                    dir_fd = root_fd
                    close_dir = False
                else:
                    opened_fd = self._open_glob_directory(
                        root_fd, root_real, prefix_parts, flags_directory=flags_directory
                    )
                    if opened_fd is None:
                        continue
                    dir_fd = opened_fd
                    close_dir = True

                try:
                    if not needs_scan:
                        literal_names: list[str] = []
                        if leaf_pattern is not None:
                            literal_names.append(leaf_pattern)
                        for name in sorted(dir_literals, key=lambda item: item.encode("utf-8")):
                            if name != leaf_pattern:
                                literal_names.append(name)
                        for name in literal_names:
                            examine()
                            child_parts = (*prefix_parts, name)
                            try:
                                self._deny_path(child_parts)
                                self._check_managed_root(root_real.joinpath(*child_parts))
                                status = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
                            except (
                                WorkspaceFileReadRefused,
                                FileNotFoundError,
                                NotADirectoryError,
                            ):
                                continue
                            except PermissionError as exc:
                                raise WorkspaceFileReadRefused(
                                    "unreadable", "a workspace glob directory cannot be listed"
                                ) from exc
                            except OSError as exc:
                                if exc.errno in {errno.ENOENT, errno.ENOTDIR, errno.ELOOP}:
                                    continue
                                raise WorkspaceFileReadRefused(
                                    "unreadable", "a workspace glob directory cannot be listed"
                                ) from exc
                            if stat.S_ISDIR(status.st_mode):
                                targets = dir_literals.get(name)
                                if targets:
                                    if has_doublestar and next_depth > MAX_GLOB_DEPTH:
                                        raise WorkspaceFileReadRefused(
                                            "glob_scan_budget",
                                            f"the glob traverses deeper than {MAX_GLOB_DEPTH} "
                                            "directory levels; name a narrower prefix or a "
                                            "shallower directory",
                                        )
                                    queue.append((child_parts, _close_targets(targets, closures)))
                            elif name == leaf_pattern:
                                matches.add("/".join(child_parts))
                                if len(matches) > request.max_files:
                                    raise WorkspaceFileReadRefused(
                                        "glob_over_cap",
                                        f"the glob matches more than its {request.max_files} files",
                                    )
                        continue

                    try:
                        scanner = os.scandir(dir_fd)
                    except (FileNotFoundError, NotADirectoryError):
                        continue
                    except PermissionError as exc:
                        raise WorkspaceFileReadRefused(
                            "unreadable", "a workspace glob directory cannot be listed"
                        ) from exc
                    except OSError as exc:
                        if exc.errno in {errno.ENOENT, errno.ENOTDIR, errno.ELOOP}:
                            continue
                        raise WorkspaceFileReadRefused(
                            "unreadable", "a workspace glob directory cannot be listed"
                        ) from exc

                    subdirs: list[tuple[str, frozenset[int]]] = []
                    with scanner:
                        for entry in scanner:
                            examine()
                            name = entry.name
                            hidden = name.startswith(".")

                            wants_leaf = False
                            if doublestar_leaf:
                                wants_leaf = not hidden
                            elif leaf_pattern is not None:
                                wants_leaf = (
                                    _component_matches(name, leaf_pattern)
                                    if leaf_is_wildcard
                                    else name == leaf_pattern
                                )

                            target_states: set[int] = set()
                            if doublestar_dirs and not hidden:
                                target_states.update(doublestar_dirs)
                            literal_targets = dir_literals.get(name)
                            if literal_targets is not None:
                                target_states.update(literal_targets)
                            if dir_wildcards:
                                for pattern, targets in dir_wildcards.items():
                                    if _component_matches(name, pattern):
                                        target_states.update(targets)

                            if not wants_leaf and not target_states:
                                continue

                            child_parts = (*prefix_parts, name)
                            try:
                                self._deny_path(child_parts)
                                self._check_managed_root(root_real.joinpath(*child_parts))
                                is_dir = entry.is_dir(follow_symlinks=False)
                            except (
                                WorkspaceFileReadRefused,
                                FileNotFoundError,
                                NotADirectoryError,
                            ):
                                continue
                            except PermissionError as exc:
                                raise WorkspaceFileReadRefused(
                                    "unreadable", "a workspace glob directory cannot be listed"
                                ) from exc
                            except OSError as exc:
                                if exc.errno in {errno.ENOENT, errno.ENOTDIR, errno.ELOOP}:
                                    continue
                                raise WorkspaceFileReadRefused(
                                    "unreadable", "a workspace glob directory cannot be listed"
                                ) from exc

                            if is_dir:
                                if target_states:
                                    if has_doublestar and next_depth > MAX_GLOB_DEPTH:
                                        raise WorkspaceFileReadRefused(
                                            "glob_scan_budget",
                                            f"the glob traverses deeper than {MAX_GLOB_DEPTH} "
                                            "directory levels; name a narrower prefix or a "
                                            "shallower directory",
                                        )
                                    subdirs.append((name, _close_targets(target_states, closures)))
                            elif wants_leaf:
                                matches.add("/".join(child_parts))
                                if len(matches) > request.max_files:
                                    raise WorkspaceFileReadRefused(
                                        "glob_over_cap",
                                        f"the glob matches more than its {request.max_files} files",
                                    )

                    subdirs.sort(key=lambda item: item[0].encode("utf-8"))
                    for name, next_states in subdirs:
                        queue.append(((*prefix_parts, name), next_states))
                finally:
                    if close_dir:
                        os.close(dir_fd)
        finally:
            os.close(root_fd)

        return tuple(sorted(matches, key=lambda item: item.encode("utf-8")))

    def _open_glob_directory(
        self,
        root_fd: int,
        root_real: Path,
        prefix_parts: tuple[str, ...],
        *,
        flags_directory: int,
    ) -> int | None:
        """Open ``prefix_parts`` from ``root_fd`` strictly no-follow and confirm containment.

        Returns ``None`` when any component vanished, ceased to be a directory,
        became a symlink, or moved outside the authorized root or into a denied
        path. Raises ``WorkspaceFileReadRefused("unreadable", ...)`` on
        permission denial.
        """

        current_fd = root_fd
        try:
            for component in prefix_parts:
                try:
                    next_fd = os.open(component, flags_directory, dir_fd=current_fd)
                except PermissionError as exc:
                    raise WorkspaceFileReadRefused(
                        "unreadable", "a workspace glob directory cannot be listed"
                    ) from exc
                except OSError as exc:
                    if exc.errno in {errno.ENOENT, errno.ENOTDIR, errno.ELOOP}:
                        return None
                    raise WorkspaceFileReadRefused(
                        "unreadable", "a workspace glob directory cannot be listed"
                    ) from exc
                if current_fd != root_fd:
                    os.close(current_fd)
                current_fd = next_fd
            try:
                opened_path = self._fd_path(current_fd)
                self._deny_path(tuple(opened_path.parts))
                self._check_managed_root(opened_path)
            except WorkspaceFileReadRefused:
                return None
            if not self._within(opened_path, root_real):
                return None
            result = current_fd
            current_fd = root_fd
            return result
        finally:
            if current_fd != root_fd:
                os.close(current_fd)

    def presence(
        self,
        relative_path: str,
        *,
        workspace: str | None = None,
        max_bytes: int | None = None,
    ) -> WorkspaceFilePresence:
        """Whether a read of ``relative_path`` would find a file, reading none of it.

        The same rules as ``read`` decide: the root the request resolves to,
        the path grammar, the never-readable paths and managed roots, no
        symbolic link on the way, read access to the leaf, a regular file
        with one hard link, and the byte budget when ``max_bytes`` is given.
        One no-follow stat per path component, walked through directory
        descriptors, then the leaf opened no-follow from its parent's
        descriptor and closed: no directory is listed and no byte of the file
        is read. A refusal of the root itself (no workspace attached, several
        unnamed) raises as ``resolve`` does.
        """

        root = self._resolve_root(workspace)
        try:
            WorkspaceFileSourceRequest._relative_path(relative_path)
        except ValueError:
            return "refused", "path_grammar"
        parts = tuple(relative_path.split("/"))
        try:
            self._deny_path(parts)
            self._check_managed_root(root.joinpath(*parts))
        except WorkspaceFileReadRefused as exc:
            return "refused", exc.path_class
        flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        leaf_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        descriptors: list[int] = []
        try:
            descriptors.append(os.open(root, flags))
            root_real = self._fd_path(descriptors[0])
            if root_real != root:
                return "refused", "symlink"
            for component in parts[:-1]:
                status = os.stat(component, dir_fd=descriptors[-1], follow_symlinks=False)
                if stat.S_ISLNK(status.st_mode):
                    return "refused", "symlink"
                if not stat.S_ISDIR(status.st_mode):
                    return "refused", "non_regular"
                descriptors.append(os.open(component, flags, dir_fd=descriptors[-1]))
            status = os.stat(parts[-1], dir_fd=descriptors[-1], follow_symlinks=False)
            if stat.S_ISLNK(status.st_mode):
                return "refused", "symlink"
            if stat.S_ISREG(status.st_mode) or stat.S_ISDIR(status.st_mode):
                # Read access is decided as ``read`` decides it: the same
                # no-follow open from the parent's descriptor, closed at once
                # with no byte read. Only a file or directory is opened (a
                # device or FIFO is refused without touching it).
                os.close(os.open(parts[-1], leaf_flags, dir_fd=descriptors[-1]))
        except WorkspaceFileReadRefused as exc:
            return "refused", exc.path_class
        except FileNotFoundError:
            return "absent", None
        except PermissionError:
            return "refused", "unreadable"
        except OSError as exc:
            if exc.errno == errno.ENOTDIR:
                return "absent", None
            return "refused", "symlink" if exc.errno == errno.ELOOP else "non_regular"
        finally:
            for descriptor in reversed(descriptors):
                os.close(descriptor)
        if not stat.S_ISREG(status.st_mode):
            return "refused", "non_regular"
        if status.st_nlink != 1:
            return "refused", "hardlink"
        if max_bytes is not None and status.st_size > max_bytes:
            return "refused", "size_budget"
        return "present", None

    def _root_for(self, binding_digest: str) -> Path:
        for root in self._roots:
            if (
                workspace_binding_digest(instance_id=self.instance_id, canonical_root=root)
                == binding_digest
            ):
                return root
        raise WorkspaceFileReadRefused("binding", "workspace binding is not authorized")

    @staticmethod
    def _fold(component: str) -> str:
        """Fold one component the way a case-insensitive volume compares names."""

        return unicodedata.normalize("NFC", component).casefold()

    @classmethod
    def _deny_path(cls, parts: tuple[str, ...]) -> None:
        folded = tuple(cls._fold(part) for part in parts)
        if any(part == ".git" for part in folded):
            raise WorkspaceFileReadRefused("git_metadata", "Git metadata is never readable")
        if any(part == ".cruxible" for part in folded):
            raise WorkspaceFileReadRefused(
                "cruxible_control", "Cruxible control paths are never readable"
            )
        leaf = folded[-1]
        if (
            leaf.endswith(".ed25519")
            or leaf.endswith(".ed25519.pub")
            or leaf in {"daemon_ed25519", "daemon_ed25519.pub", "allowed_signers"}
            or (leaf.startswith(".cruxible-init-resume-") and leaf.endswith(".json"))
        ):
            raise WorkspaceFileReadRefused(
                "client_custody", "client custody and key paths are never readable"
            )

    @staticmethod
    def _within(candidate: Path, root: Path) -> bool:
        return candidate == root or root in candidate.parents

    @classmethod
    def _within_folded(cls, candidate: Path, root: Path) -> bool:
        """Contain case-insensitively so a case flip never under-denies a root."""

        root_parts = tuple(cls._fold(part) for part in root.parts)
        candidate_parts = tuple(cls._fold(part) for part in candidate.parts)
        return candidate_parts[: len(root_parts)] == root_parts

    def _check_managed_root(self, candidate: Path) -> None:
        if any(self._within_folded(candidate, root) for root in self._managed_roots):
            raise WorkspaceFileReadRefused(
                "managed_root", "Cruxible managed roots are never readable"
            )

    @staticmethod
    def _directory_entries(
        parent_fd: int, *, cache: DirectoryEntryCache | None = None, force_refresh: bool = False
    ) -> tuple[tuple[str, ...], frozenset[str]]:
        """List a directory once, reusing the result for sibling files in one glob.

        ``cache`` is keyed by the parent descriptor's ``(device, inode)``,
        never by the fd number itself (each file read reopens the directory,
        so the same real directory gets a fresh, numerically different fd):
        this is what lets sibling members of a glob share one listing. An
        entry is reused only while a fresh stat of ``parent_fd`` still
        matches the directory's identity when it was listed (device, inode,
        and its own ``st_mtime_ns``/``st_ctime_ns``): a directory whose
        content changed since, or whose inode was reused for a different
        directory, is relisted. Correctness never rests on this: ``read``
        verifies any substituted name against the descriptor it opened.
        ``force_refresh`` relists
        unconditionally (still updating the cache), for a caller that already
        knows a cached candidate let it down.
        """

        key: tuple[int, int] | None = None
        identity: DirectoryIdentity | None = None
        if cache is not None:
            try:
                parent_stat = os.fstat(parent_fd)
            except OSError:
                parent_stat = None
            if parent_stat is not None:
                key = (parent_stat.st_dev, parent_stat.st_ino)
                identity = (
                    parent_stat.st_dev,
                    parent_stat.st_ino,
                    parent_stat.st_mtime_ns,
                    parent_stat.st_ctime_ns,
                )
                if not force_refresh:
                    cached = cache.get(key)
                    if cached is not None and cached[0] == identity:
                        return cached[1], cached[2]
        try:
            entries = tuple(os.listdir(parent_fd))
        except PermissionError as exc:
            raise WorkspaceFileReadRefused(
                "unreadable", "workspace source directory cannot be listed"
            ) from exc
        by_name = frozenset(entries)
        if cache is not None and key is not None and identity is not None:
            cache[key] = (identity, entries, by_name)
        return entries, by_name

    @staticmethod
    def _same_object(parent_fd: int, one: str, other: str) -> tuple[int, int] | None:
        """The shared ``(device, inode)`` if a fresh stat of ``one`` and ``other`` agree.

        A stat is a snapshot, not a hold: nothing is open, so the object can
        be replaced the instant after this returns, and on ext4 the
        replacement can even reuse the freed inode, so the identity returned
        is no fingerprint to compare a later open against. It only decides
        whether a cached candidate is worth trying (else the directory is
        relisted); ``read`` checks what it actually opened with
        ``_require_names_held`` while holding the descriptor.
        """

        try:
            stat_one = os.stat(one, dir_fd=parent_fd, follow_symlinks=False)
            stat_other = os.stat(other, dir_fd=parent_fd, follow_symlinks=False)
        except OSError:
            return None
        identity = (stat_one.st_dev, stat_one.st_ino)
        if identity != (stat_other.st_dev, stat_other.st_ino):
            return None
        return identity

    @staticmethod
    def _resolve_component(
        parent_fd: int, requested: str, cache: DirectoryEntryCache | None
    ) -> tuple[str, tuple[int, int] | None] | None:
        """``requested``'s real spelling in ``parent_fd``'s listing, or ``None`` if unplaced.

        A case-folding candidate recovered from ``cache`` is returned only
        once a fresh stat finds it naming the same object as ``requested``,
        so a stale listing's candidate triggers a relist (``None`` lets the
        caller relist and retry once before refusing) rather than a doomed
        open.

        The second element is the identity that stat saw for a substituted
        candidate (``None`` when the exact requested name was used, or no
        cache was given). It is a hint, not a guarantee: whenever the name
        returned differs from ``requested``, ``read`` refuses unless
        ``requested`` names the descriptor it opened, checked while it is
        held (``_require_names_held``).
        """

        entries, by_name = WorkspaceFileReader._directory_entries(parent_fd, cache=cache)
        if requested in by_name:
            return requested, None
        try:
            os.stat(requested, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            return None
        requested_key = unicodedata.normalize("NFC", requested).casefold()
        matches = tuple(
            entry
            for entry in entries
            if unicodedata.normalize("NFC", entry).casefold() == requested_key
        )
        if len(matches) != 1:
            return None
        candidate = matches[0]
        if cache is None:
            return candidate, None
        identity = WorkspaceFileReader._same_object(parent_fd, requested, candidate)
        if identity is None:
            return None
        return candidate, identity

    @staticmethod
    def _actual_component(
        parent_fd: int, requested: str, *, cache: DirectoryEntryCache | None = None
    ) -> tuple[str, tuple[int, int] | None]:
        """Resolve one component using the directory's real spelling.

        ``cache``, scoped to one glob operation (D-R41), reuses a directory's
        entries across sibling reads instead of relisting it per file; every
        descriptor, no-follow and real-name check below still runs per file.
        A cached listing that cannot place ``requested`` (absent from it, or
        resolving to an object a fresh stat no longer agrees is the same one)
        is never trusted as final: the directory is relisted once and
        ``requested`` resolved again from that fresh result before refusing.

        Returns the resolved name together with the identity a stat saw for
        it (``None`` when the exact requested name was used unchanged). That
        identity only steers the relist; it is not compared against what is
        opened, since a freed inode can be reused by a replacement between
        this stat and the open. A caller that opens a name differing from
        ``requested`` must check, while holding the descriptor, that
        ``requested`` still names it (``_require_names_held``).
        """

        resolved = WorkspaceFileReader._resolve_component(parent_fd, requested, cache)
        if resolved is None and cache is not None:
            WorkspaceFileReader._directory_entries(parent_fd, cache=cache, force_refresh=True)
            resolved = WorkspaceFileReader._resolve_component(parent_fd, requested, cache)
        if resolved is None:
            raise WorkspaceFileReadRefused("missing", "workspace source is unavailable")
        return resolved

    @staticmethod
    def _require_names_held(parent_fd: int, requested: str, held_fd: int) -> None:
        """Refuse unless ``requested`` names the object ``held_fd`` holds, right now.

        This is what makes a substituted spelling safe to read: the open
        went through the directory's real spelling, so the requested one
        must name the very object opened. The comparison runs while the
        descriptor is held, so the held object's inode cannot be freed and
        handed to a replacement (ext4 reuses a freed inode at once): equal
        ``(device, inode)`` here is the same object, never a look-alike. A
        requested name that is gone, or names anything else, refuses
        ``changed_during_read``.
        """

        held = os.fstat(held_fd)
        try:
            named = os.stat(requested, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError as exc:
            raise WorkspaceFileReadRefused(
                "changed_during_read", "workspace source changed while it was read"
            ) from exc
        if (named.st_dev, named.st_ino) != (held.st_dev, held.st_ino):
            raise WorkspaceFileReadRefused(
                "changed_during_read", "workspace source changed while it was read"
            )

    @staticmethod
    def _fd_path(descriptor: int) -> Path:
        """Return the kernel's path for an open descriptor, or fail closed."""

        try:
            if sys.platform == "darwin":
                raw = fcntl.fcntl(descriptor, 50, b"\0" * 1024)
                assert isinstance(raw, bytes)
                value = raw.split(b"\0", 1)[0].decode("utf-8")
            elif sys.platform.startswith("linux"):
                value = os.readlink(f"/proc/self/fd/{descriptor}")
            else:
                raise OSError(errno.ENOTSUP, "descriptor paths are unsupported")
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            raise WorkspaceFileReadRefused(
                "changed_during_read", "workspace source path cannot be confirmed"
            ) from exc
        if not value or value.endswith(" (deleted)"):
            raise WorkspaceFileReadRefused(
                "changed_during_read", "workspace source changed while it was read"
            )
        return Path(value)

    def read(
        self,
        request: ExecutedWorkspaceFileSourceRequestV2,
        *,
        run_id: str,
        admission_binding_digest: str,
        occurrence_path: str,
        policy_coordinate: AcceptedCoordinate,
        resolved_max_bytes: int,
        derived_request_digest: str,
        read_at: datetime,
        directory_cache: DirectoryEntryCache | None = None,
        run_budget_bytes: int | None = None,
    ) -> WorkspaceFileReadResultV1:
        """Read one file, with every containment and no-follow check strict.

        ``directory_cache``, scoped to one glob operation (D-R41), reuses a
        directory's entries across sibling reads instead of relisting it per
        file; omitted (the default), every call lists its own directory, as
        before.

        ``run_budget_bytes`` is the run's remaining Capture-byte budget: the read
        stops one byte past ``min(resolved_max_bytes, run_budget_bytes)``. A file
        past the kind's budget refuses ``size_budget``; one within it but past the
        run's raises :class:`WorkspaceReadOverRunBudget`. Either way no more is
        read and nothing is kept.

        Every check that decides what is read runs on a held descriptor:
        each component is opened no-follow from the root's descriptor, and
        a component opened under the directory's real spelling instead of
        the requested one is read or traversed only once the requested
        spelling is confirmed to name that held object. A write that lands
        before the open is an ordinary earlier write: its bytes are read,
        and the receipt digests exactly them.
        """

        if self.operating_profile == "cloud" and not self.daemon_owned:
            raise WorkspaceFileReadRefused(
                "cloud_no_mounts", "cloud profile has no daemon-local workspace mounts"
            )
        try:
            request = ExecutedWorkspaceFileSourceRequestV2.model_validate(request)
        except ValueError as exc:
            raise WorkspaceFileReadRefused(
                "path_grammar", "workspace path is not normalized relative POSIX"
            ) from exc
        root = self._root_for(request.workspace_binding_digest)
        parts = tuple(request.relative_path.split("/"))
        self._deny_path(parts)
        # The requested spelling is denied before any descriptor exists, so a
        # managed root refuses identically on case-sensitive and folding volumes.
        self._check_managed_root(root.joinpath(*parts))
        descriptors: list[int] = []
        flags_directory = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        flags_file = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        try:
            descriptors.append(os.open(root, flags_directory))
            root_real = self._fd_path(descriptors[0])
            if root_real != root:
                raise WorkspaceFileReadRefused(
                    "symlink", "authorized workspace root resolved outside its bound location"
                )
            self._check_managed_root(root_real)
            for component in parts[:-1]:
                actual, _ = self._actual_component(
                    descriptors[-1], component, cache=directory_cache
                )
                before = os.stat(actual, dir_fd=descriptors[-1], follow_symlinks=False)
                if stat.S_ISLNK(before.st_mode):
                    raise WorkspaceFileReadRefused(
                        "symlink", "workspace source may not traverse a symbolic link"
                    )
                if not stat.S_ISDIR(before.st_mode):
                    raise WorkspaceFileReadRefused(
                        "non_regular", "workspace source parent must be a directory"
                    )
                descriptors.append(os.open(actual, flags_directory, dir_fd=descriptors[-1]))
                # ``actual`` may be a case-folding substitution for
                # ``component`` (D-R41/F3): before traversing into it, the
                # requested spelling must name the directory just opened.
                if actual != component:
                    self._require_names_held(descriptors[-2], component, descriptors[-1])
            actual_leaf, _ = self._actual_component(
                descriptors[-1], parts[-1], cache=directory_cache
            )
            before = os.stat(actual_leaf, dir_fd=descriptors[-1], follow_symlinks=False)
            if stat.S_ISLNK(before.st_mode):
                raise WorkspaceFileReadRefused(
                    "symlink", "workspace source may not be a symbolic link"
                )
            descriptors.append(os.open(actual_leaf, flags_file, dir_fd=descriptors[-1]))
            # Same for the leaf, before any byte of it is read.
            if actual_leaf != parts[-1]:
                self._require_names_held(descriptors[-2], parts[-1], descriptors[-1])
            opened = os.fstat(descriptors[-1])
            if not stat.S_ISREG(opened.st_mode):
                raise WorkspaceFileReadRefused(
                    "non_regular", "workspace source must be a regular file"
                )
            if opened.st_nlink != 1:
                raise WorkspaceFileReadRefused(
                    "hardlink", "workspace source must have exactly one hard link"
                )
            opened_path = self._fd_path(descriptors[-1])
            self._deny_path(tuple(opened_path.parts))
            if not self._within(opened_path, root_real):
                raise WorkspaceFileReadRefused(
                    "changed_during_read", "workspace source escaped its authorized root"
                )
            self._check_managed_root(opened_path)
            limit = (
                resolved_max_bytes
                if run_budget_bytes is None
                else max(0, min(resolved_max_bytes, run_budget_bytes))
            )
            data = bytearray()
            while len(data) <= limit:
                chunk = os.read(descriptors[-1], min(64 * 1024, limit + 1 - len(data)))
                if not chunk:
                    break
                data.extend(chunk)
            if len(data) > limit and limit == resolved_max_bytes:
                raise WorkspaceFileReadRefused(
                    "size_budget", "workspace source exceeds the admitted byte budget"
                )
            if len(data) > limit:
                assert run_budget_bytes is not None
                raise WorkspaceReadOverRunBudget(
                    run_budget_bytes=run_budget_bytes, read_bytes=len(data)
                )
            after = os.stat(actual_leaf, dir_fd=descriptors[-2], follow_symlinks=False)
            resolved = self._fd_path(descriptors[-1])
            if (
                after.st_dev != opened.st_dev
                or after.st_ino != opened.st_ino
                or not self._within(resolved, root_real)
            ):
                raise WorkspaceFileReadRefused(
                    "changed_during_read", "workspace source changed while it was read"
                )
            self._check_managed_root(resolved)
            self._deny_path(tuple(resolved.parts))
            # The receipt attests what was READ, so it carries the real on-disk
            # component names the kernel just confirmed, not the spelling the
            # request asked for: on a case-folding volume a request for
            # DOCS/NOTE.TXT reads docs/note.txt, and a receipt echoing the
            # request would attest a name no directory holds.
            try:
                real_relative_path = "/".join(resolved.relative_to(root_real).parts)
            except ValueError as exc:
                raise WorkspaceFileReadRefused(
                    "changed_during_read", "workspace source path cannot be confirmed"
                ) from exc
            try:
                WorkspaceFileSourceRequestV2._relative_path(real_relative_path)
            except ValueError as exc:
                raise WorkspaceFileReadRefused(
                    "path_grammar", "real workspace path is not normalized relative POSIX"
                ) from exc
        except WorkspaceFileReadRefused:
            raise
        except FileNotFoundError as exc:
            raise WorkspaceFileReadRefused("missing", "workspace source is unavailable") from exc
        except PermissionError as exc:
            raise WorkspaceFileReadRefused("unreadable", "workspace source is unreadable") from exc
        except OSError as exc:
            path_class: WorkspaceFilePathClass
            if exc.errno == errno.ELOOP:
                path_class = "symlink"
            elif exc.errno in {errno.EACCES, errno.EPERM}:
                path_class = "unreadable"
            else:
                path_class = "non_regular"
            raise WorkspaceFileReadRefused(path_class, "workspace source cannot be opened") from exc
        finally:
            for descriptor in reversed(descriptors):
                os.close(descriptor)

        content = bytes(data)
        bytes_digest = "sha256:" + hashlib.sha256(content).hexdigest()
        provider_input = normalize_canonical(
            {
                "logical_source": request.logical_source,
                "commitment_digest": derived_request_digest,
                "content_encoding": "base64",
                "bytes": base64.b64encode(content).decode("ascii"),
                "byte_length": len(content),
                "bytes_digest": bytes_digest,
            }
        )
        provider_input_digest = typed_digest(
            ArtifactDigest,
            "playbill-procedure-run-provider-input-v1",
            {"value": provider_input},
        ).tagged
        receipt = SourceReadReceipt(
            run_id=run_id,
            admission_binding_digest=admission_binding_digest,
            occurrence_path=occurrence_path,
            logical_source=request.logical_source,
            workspace_binding_digest=request.workspace_binding_digest,
            relative_path=real_relative_path,
            requested_path=request.relative_path,
            bytes_digest=bytes_digest,
            byte_length=len(content),
            policy_coordinate=policy_coordinate,
            resolved_max_bytes=resolved_max_bytes,
            derived_request_digest=derived_request_digest,
            provider_input_digest=provider_input_digest,
            read_at=ensure_utc(read_at),
        )
        return WorkspaceFileReadResultV1(provider_input=provider_input, receipt=receipt)


__all__ = [
    "MAX_GLOB_DEPTH",
    "MAX_GLOB_SCAN_ENTRIES",
    "WorkspaceFileReadRefused",
    "WorkspaceReadOverRunBudget",
    "WorkspaceFileReadResultV1",
    "WorkspaceFileReader",
    "workspace_binding_digest",
]
