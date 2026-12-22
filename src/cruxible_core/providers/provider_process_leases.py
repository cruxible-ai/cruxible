"""Operational Provider child leases guarded by a child-owned echo endpoint."""

from __future__ import annotations

import contextlib
import ctypes
import hashlib
import json
import os
import platform
import signal
import socket
import stat
import struct
import subprocess
import tempfile
import time
import weakref
from collections.abc import Callable
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Literal, cast

from cruxible_client.contracts.canonical import canonical_bytes
from cruxible_client.contracts.errors import ExecutionError
from cruxible_client.contracts.repairs import DECLARED_HAND_EDIT_CHANGES

DEFAULT_PROVIDER_LEASE_ACQUISITION_TIMEOUT_SECONDS = 5.0
DEFAULT_PROVIDER_LEASE_RECOVERY_TIMEOUT_SECONDS = 5.0
DEFAULT_PROVIDER_RECOVERY_AGGREGATE_TIMEOUT_SECONDS = 30.0
DEFAULT_PROVIDER_REARM_BACKOFF_SECONDS = 5.0
DEFAULT_PROVIDER_SECRET_WRITER_JOIN_TIMEOUT_SECONDS = 5.0
DEFAULT_PROVIDER_STDIN_WRITER_JOIN_TIMEOUT_SECONDS = 5.0
DEFAULT_PROVIDER_DESCENDANT_TRACKER_JOIN_TIMEOUT_SECONDS = 5.0
DEFAULT_PROVIDER_DESCENDANT_TRACKER_POLL_INTERVAL_SECONDS = 0.1
DEFAULT_PROVIDER_PROCESS_GROUP_TERMINATION_TIMEOUT_SECONDS = 5.0
_BOOT_ID_UNSET = object()

ProviderProcessFenceCodeV1 = Literal[
    "provider_process_lease_invalid",
    "provider_process_lease_missing",
    "provider_process_lease_echo_failed",
    "provider_process_lease_echo_mismatch",
    "provider_process_group_survived_recovery",
]


class ProviderLocalRuntimeRefused(ExecutionError):
    """Typed daemon-local refusal translated into a Provider completion."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        details: dict[str, object] | None = None,
    ) -> None:
        self.code = code
        self.refusal_message = message
        self.details = {} if details is None else details
        super().__init__(f"{code}: {message}")


#: The lane precondition: a private runtime directory short enough to hold the
#: Provider control sockets. Its absence is the operator's environment, not a
#: fence fault, so it carries its own code and one repair.
PROVIDER_RUNTIME_DIRECTORY_UNAVAILABLE: Literal["provider_runtime_directory_unavailable"] = (
    "provider_runtime_directory_unavailable"
)
#: The same repair everywhere the precondition refuses (start-up warning,
#: ``server status``, kit add, Procedure and Line runs): the text the served
#: refusal catalog declares for the code.
PROVIDER_RUNTIME_DIRECTORY_REPAIR = DECLARED_HAND_EDIT_CHANGES[
    PROVIDER_RUNTIME_DIRECTORY_UNAVAILABLE
]
# The AF_UNIX path budget every control socket must fit.
_CONTROL_SOCKET_PATH_LIMIT = 103
#: The concrete short private directory a runtime-directory refusal names, per
#: platform: templated for the operator's shell, never a resolved path.
RUNTIME_DIRECTORY_EXAMPLES = {
    "Darwin": "$(getconf DARWIN_USER_TEMP_DIR)",
    "Linux": "/run/user/$UID",
}


def _runtime_directory_unavailable(cause: str) -> ProviderLocalRuntimeRefused:
    """The lane precondition refusal: its cause, then its repair; never a path."""

    return ProviderLocalRuntimeRefused(
        PROVIDER_RUNTIME_DIRECTORY_UNAVAILABLE,
        f"{cause}. {PROVIDER_RUNTIME_DIRECTORY_REPAIR}",
    )


@dataclass(frozen=True)
class ProviderProcessLeaseV1:
    """Process fence whose acquisition and recovery deadlines read VALIDITY WINDOW."""

    invocation_id: str
    pid: int
    process_group_id: int
    session_id: int | None
    boot_id: str | None
    process_start_time: str | None
    control_path: Path
    record_path: Path


@dataclass(frozen=True)
class ProviderProcessLeaseRemovalV1:
    """One discarded fence record that did not authorize a recovery signal."""

    record_name: str
    invocation_id: str | None
    reason: Literal["dead_orphan", "malformed"]


@dataclass(frozen=True)
class ProviderProcessRecoveryFailureV1:
    """One isolated fence cleanup failure retained for operator repair."""

    record_name: str
    invocation_id: str | None
    code: ProviderProcessFenceCodeV1
    message: str
    attempt_status: Literal["attempted", "not_attempted"] = "attempted"


@dataclass(frozen=True)
class ProviderProcessRecoveryResultV1:
    """Typed per-record recovery result; operational state, never governed state."""

    recovered: tuple[str, ...]
    removed: tuple[ProviderProcessLeaseRemovalV1, ...]
    could_not_clean: tuple[ProviderProcessRecoveryFailureV1, ...]

    @property
    def completion_invocation_ids(self) -> tuple[str, ...]:
        """Exact invocation ids whose durable starts need recovery completion."""

        return tuple(
            sorted(
                {
                    *self.recovered,
                    *(
                        item.invocation_id
                        for item in self.removed
                        if item.invocation_id is not None
                    ),
                },
                key=str.encode,
            )
        )


@dataclass(frozen=True)
class ProviderDescendantProcessV1:
    """One observed descendant identity, protected against later pid reuse."""

    pid: int
    process_start_time: str


@dataclass(frozen=True)
class _ProviderProcessRow:
    pid: int
    parent_pid: int
    process_group_id: int
    session_id: int
    command: str


def _current_boot_id() -> str:
    """Return an OS-owned boot identity used only as a local recovery fence."""

    linux_boot_id = Path("/proc/sys/kernel/random/boot_id")
    try:
        value = linux_boot_id.read_text(encoding="ascii").strip()
    except OSError:
        value = ""
    if value:
        return value
    if platform.system() == "Darwin":
        native = _darwin_boot_id()
        if native is not None:
            return native
        try:
            completed = subprocess.run(
                ["/usr/sbin/sysctl", "-n", "kern.boottime"],
                capture_output=True,
                text=True,
                check=False,
            )
        except OSError as exc:
            raise ProviderLocalRuntimeRefused(
                "provider_process_lease_invalid",
                "the operating-system boot identity is unavailable",
            ) from exc
        value = completed.stdout.strip()
        if completed.returncode == 0 and value:
            return value
    raise ProviderLocalRuntimeRefused(
        "provider_process_lease_invalid",
        "the operating-system boot identity is unavailable",
    )


_DARWIN_PROC_PIDTBSDINFO = 3
_DARWIN_PROC_PIDTBSDINFO_SIZE = 136
_DARWIN_CTL_KERN = 1
_DARWIN_KERN_BOOTTIME = 21
_DARWIN_KERN_PROCARGS2 = 49


@lru_cache(maxsize=1)
def _darwin_libsystem() -> ctypes.CDLL | None:
    """Load libSystem once on Darwin for non-setuid process inspection."""

    if platform.system() != "Darwin":
        return None
    try:
        lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
    except OSError:
        return None
    lib.proc_listallpids.argtypes = [ctypes.c_void_p, ctypes.c_int]
    lib.proc_listallpids.restype = ctypes.c_int
    lib.proc_pidinfo.argtypes = [
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_uint64,
        ctypes.c_void_p,
        ctypes.c_int,
    ]
    lib.proc_pidinfo.restype = ctypes.c_int
    lib.sysctl.argtypes = [
        ctypes.POINTER(ctypes.c_int),
        ctypes.c_uint,
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_size_t),
        ctypes.c_void_p,
        ctypes.c_size_t,
    ]
    lib.sysctl.restype = ctypes.c_int
    return lib


class _DarwinTimeval(ctypes.Structure):
    _fields_ = [("sec", ctypes.c_long), ("usec", ctypes.c_int)]


def _darwin_boot_id() -> str | None:
    """Read KERN_BOOTTIME without a child, retaining sysctl's lease spelling."""
    lib = _darwin_libsystem()
    if lib is None:
        return None
    mib = (ctypes.c_int * 2)(_DARWIN_CTL_KERN, _DARWIN_KERN_BOOTTIME)
    boot = _DarwinTimeval()
    size = ctypes.c_size_t(ctypes.sizeof(boot))
    try:
        if lib.sysctl(mib, 2, ctypes.byref(boot), ctypes.byref(size), None, 0) != 0:
            return None
        if size.value != ctypes.sizeof(boot) or boot.sec <= 0 or not 0 <= boot.usec < 1_000_000:
            return None
        return f"{{ sec = {boot.sec}, usec = {boot.usec} }} {time.ctime(boot.sec)}"
    except (OSError, OverflowError, ValueError):
        return None


def _darwin_bsdinfo(pid: int) -> tuple[int, int, int, int, int, str] | None:
    """Return (pid, ppid, pgid, start_sec, start_usec, name) via libproc."""

    lib = _darwin_libsystem()
    if lib is None:
        return None
    buf = ctypes.create_string_buffer(_DARWIN_PROC_PIDTBSDINFO_SIZE)
    size = lib.proc_pidinfo(
        pid,
        _DARWIN_PROC_PIDTBSDINFO,
        0,
        buf,
        _DARWIN_PROC_PIDTBSDINFO_SIZE,
    )
    if size != _DARWIN_PROC_PIDTBSDINFO_SIZE:
        return None
    raw = buf.raw
    pbi_pid, pbi_ppid = struct.unpack_from("<II", raw, 12)
    pbi_pgid = struct.unpack_from("<I", raw, 100)[0]
    start_sec, start_usec = struct.unpack_from("<QQ", raw, 120)
    pbi_name = raw[64:96].split(b"\x00", 1)[0].decode("utf-8", "replace")
    if not pbi_name:
        pbi_name = raw[48:64].split(b"\x00", 1)[0].decode("utf-8", "replace")
    return pbi_pid, pbi_ppid, pbi_pgid, start_sec, start_usec, pbi_name


def _darwin_process_command(pid: int, fallback_name: str) -> str:
    """Read full argv via sysctl KERN_PROCARGS2 when permitted, else pbi_name."""

    lib = _darwin_libsystem()
    if lib is None:
        return fallback_name
    mib = (ctypes.c_int * 3)(_DARWIN_CTL_KERN, _DARWIN_KERN_PROCARGS2, pid)
    size = ctypes.c_size_t(0)
    if lib.sysctl(mib, 3, None, ctypes.byref(size), None, 0) != 0 or size.value < 4:
        return fallback_name
    buf = ctypes.create_string_buffer(size.value)
    if lib.sysctl(mib, 3, buf, ctypes.byref(size), None, 0) != 0 or size.value < 4:
        return fallback_name
    raw = buf.raw[: size.value]
    argc = struct.unpack_from("<i", raw, 0)[0]
    if argc <= 0:
        return fallback_name
    rest = raw[4:]
    nul = rest.find(b"\x00")
    if nul < 0:
        return fallback_name
    after_exec = rest[nul + 1 :].lstrip(b"\x00")
    parts = after_exec.split(b"\x00", argc)[:argc]
    command = " ".join(part.decode("utf-8", "replace") for part in parts if part)
    return command or fallback_name


def _darwin_libproc_start_time(pid: int) -> str:
    info = _darwin_bsdinfo(pid)
    if info is None:
        raise ProviderLocalRuntimeRefused(
            "provider_process_lease_invalid",
            "the operating-system process start time is unavailable",
        )
    return f"{info[3]}.{info[4]:06d}"


def _darwin_libproc_process_rows() -> tuple[_ProviderProcessRow, ...]:
    lib = _darwin_libsystem()
    if lib is None:
        raise ProviderLocalRuntimeRefused(
            "provider_process_lease_invalid",
            "the operating-system process table is unavailable",
        )
    estimated = lib.proc_listallpids(None, 0)
    if estimated <= 0:
        raise ProviderLocalRuntimeRefused(
            "provider_process_lease_invalid",
            "the operating-system process table is unavailable",
        )
    buf = (ctypes.c_int * (estimated + 128))()
    actual = lib.proc_listallpids(buf, ctypes.sizeof(buf))
    if actual <= 0:
        raise ProviderLocalRuntimeRefused(
            "provider_process_lease_invalid",
            "the operating-system process table is unavailable",
        )
    rows: list[_ProviderProcessRow] = []
    for raw_pid in buf[:actual]:
        pid = int(raw_pid)
        if pid <= 0:
            continue
        info = _darwin_bsdinfo(pid)
        if info is None:
            continue
        try:
            session_id = os.getsid(pid)
        except OSError:
            continue
        rows.append(
            _ProviderProcessRow(
                pid=info[0],
                parent_pid=info[1],
                process_group_id=info[2],
                session_id=session_id,
                command=_darwin_process_command(pid, info[5]),
            )
        )
    if not rows:
        raise ProviderLocalRuntimeRefused(
            "provider_process_lease_invalid",
            "the operating-system process table is unavailable",
        )
    return tuple(rows)


def _process_start_time(pid: int) -> str:
    """Return the OS-reported start token for one live pid.

    Linux procfs carries a jiffy token. The portable ``ps lstart`` fallback is
    whole-second precise, so same-second PID reuse remains a documented local
    fence limit until a host adapter supplies a finer token. On Darwin, if
    ``ps`` is unavailable or execution is denied, libproc
    ``PROC_PIDTBSDINFO`` supplies a microsecond-precise start token.
    """

    stat_path = Path(f"/proc/{pid}/stat")
    try:
        raw = stat_path.read_text(encoding="ascii")
    except OSError:
        raw = ""
    if raw:
        close = raw.rfind(")")
        fields = raw[close + 2 :].split() if close >= 0 else []
        if len(fields) > 19:
            return fields[19]
    darwin = platform.system() == "Darwin"
    try:
        completed = subprocess.run(
            ["/bin/ps" if darwin else "ps", "-o", "lstart=", "-p", str(pid)],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError as exc:
        if darwin:
            return _darwin_libproc_start_time(pid)
        raise ProviderLocalRuntimeRefused(
            "provider_process_lease_invalid",
            "the operating-system process start time is unavailable",
        ) from exc
    value = completed.stdout.strip()
    if completed.returncode == 0 and value:
        return " ".join(value.split())
    raise ProviderLocalRuntimeRefused(
        "provider_process_lease_invalid",
        "the operating-system process start time is unavailable",
    )


def _process_rows() -> tuple[_ProviderProcessRow, ...]:
    darwin = platform.system() == "Darwin"
    try:
        completed = subprocess.run(
            ["/bin/ps" if darwin else "ps", "-ww", "-Ao", "pid=,ppid=,pgid=,sess=,command="],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError as exc:
        if darwin:
            return _darwin_libproc_process_rows()
        raise ProviderLocalRuntimeRefused(
            "provider_process_lease_invalid",
            "the operating-system process table is unavailable",
        ) from exc
    if completed.returncode != 0:
        raise ProviderLocalRuntimeRefused(
            "provider_process_lease_invalid",
            "the operating-system process table is unavailable",
        )
    rows: list[_ProviderProcessRow] = []
    for line in completed.stdout.splitlines():
        fields = line.strip().split(maxsplit=4)
        if len(fields) < 4:
            continue
        try:
            process_id, parent_id, group_id, session_id = (int(item) for item in fields[:4])
        except ValueError:
            continue
        if darwin:
            # Darwin's `ps` accepts `sess` but renders zero rather than the
            # POSIX session id. Query the kernel so a session sweep can never
            # collapse into a machine-wide candidate set.
            try:
                session_id = os.getsid(process_id)
            except OSError:
                continue
        rows.append(
            _ProviderProcessRow(
                pid=process_id,
                parent_pid=parent_id,
                process_group_id=group_id,
                session_id=session_id,
                command="" if len(fields) == 4 else fields[4],
            )
        )
    return tuple(rows)


def _descendant_processes_from_rows(
    pid: int,
    rows: tuple[_ProviderProcessRow, ...],
    *,
    root_session_id: int | None = None,
    root_process_group_id: int | None = None,
) -> tuple[ProviderDescendantProcessV1, ...]:
    root = next((row for row in rows if row.pid == pid), None)
    if root_session_id is None and root is not None:
        root_session_id = root.session_id
    if root_process_group_id is None and root is not None:
        root_process_group_id = root.process_group_id
    if root_session_id is None or root_process_group_id is None:
        return ()
    children: dict[int, list[_ProviderProcessRow]] = {}
    candidates = {
        row.pid: row
        for row in rows
        if row.pid != pid
        and row.session_id == root_session_id
        and row.process_group_id != root_process_group_id
    }
    for row in rows:
        children.setdefault(row.parent_pid, []).append(row)
    pending = [pid]
    while pending:
        parent = pending.pop()
        for row in children.get(parent, []):
            pending.append(row.pid)
            if row.session_id == root_session_id and row.process_group_id == root_process_group_id:
                continue
            candidates.setdefault(row.pid, row)
    found: list[ProviderDescendantProcessV1] = []
    for row in candidates.values():
        try:
            start_time = _process_start_time(row.pid)
        except ProviderLocalRuntimeRefused:
            continue
        found.append(
            ProviderDescendantProcessV1(
                pid=row.pid,
                process_start_time=start_time,
            )
        )
    return tuple(sorted(found, key=lambda item: item.pid))


def descendant_processes(pid: int) -> tuple[ProviderDescendantProcessV1, ...]:
    """Snapshot descendants outside the root's exact session-and-group pair."""

    return _descendant_processes_from_rows(pid, _process_rows())


def _processes_naming_invocation_from_rows(
    invocation_id: str,
    rows: tuple[_ProviderProcessRow, ...],
) -> tuple[ProviderDescendantProcessV1, ...]:
    found: list[ProviderDescendantProcessV1] = []
    for row in rows:
        if invocation_id not in row.command:
            continue
        try:
            start_time = _process_start_time(row.pid)
        except ProviderLocalRuntimeRefused:
            continue
        found.append(
            ProviderDescendantProcessV1(
                pid=row.pid,
                process_start_time=start_time,
            )
        )
    return tuple(sorted(found, key=lambda item: item.pid))


def processes_naming_invocation(invocation_id: str) -> tuple[ProviderDescendantProcessV1, ...]:
    """Find processes retaining the daemon-injected invocation argv token."""

    return _processes_naming_invocation_from_rows(invocation_id, _process_rows())


def snapshot_provider_descendants(
    pid: int,
    *,
    invocation_id: str,
    root_session_id: int | None = None,
    root_process_group_id: int | None = None,
) -> tuple[ProviderDescendantProcessV1, ...]:
    """Observe descendants and token-holders from one process-table snapshot."""

    rows = _process_rows()
    found = {
        (item.pid, item.process_start_time): item
        for item in (
            *_descendant_processes_from_rows(
                pid,
                rows,
                root_session_id=root_session_id,
                root_process_group_id=root_process_group_id,
            ),
            *_processes_naming_invocation_from_rows(invocation_id, rows),
        )
        if item.pid != pid
    }
    return tuple(sorted(found.values(), key=lambda item: item.pid))


def descendant_is_live(identity: ProviderDescendantProcessV1) -> bool:
    """Return true only while this exact descendant identity remains live."""

    try:
        return _process_start_time(identity.pid) == identity.process_start_time
    except ProviderLocalRuntimeRefused:
        return False


def kill_descendants(identities: tuple[ProviderDescendantProcessV1, ...]) -> None:
    """Best-effort SIGKILL of still-matching escaped descendants."""

    for identity in identities:
        if not descendant_is_live(identity):
            continue
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            os.kill(identity.pid, signal.SIGKILL)


def _socket_peer_pid(client: socket.socket) -> int | None:
    """Return the connected Unix peer pid when the host exposes one."""

    so_peercred = getattr(socket, "SO_PEERCRED", None)
    if so_peercred is not None:
        try:
            raw = client.getsockopt(socket.SOL_SOCKET, so_peercred, struct.calcsize("3i"))
            return int(struct.unpack("3i", raw)[0])
        except (OSError, struct.error):
            return None
    if platform.system() == "Darwin":
        try:
            # Darwin exposes LOCAL_PEERPID/SOL_LOCAL to the kernel ABI but not
            # as CPython constants. Their stable numeric spellings are 2/0.
            raw = client.getsockopt(0, 2, struct.calcsize("i"))
            return int(struct.unpack("i", raw)[0])
        except (OSError, struct.error):
            return None
    return None


class ProviderProcessLeaseStore:
    """A rebuildable 0700 process fence; its records are never governed state."""

    def __init__(
        self,
        root: Path,
        *,
        control_root: Path,
        diagnostic_sink: Callable[[ProviderProcessFenceCodeV1, str], None] | None = None,
        acquisition_timeout_seconds: float = DEFAULT_PROVIDER_LEASE_ACQUISITION_TIMEOUT_SECONDS,
        recovery_timeout_seconds: float = DEFAULT_PROVIDER_LEASE_RECOVERY_TIMEOUT_SECONDS,
        recovery_aggregate_timeout_seconds: float = (
            DEFAULT_PROVIDER_RECOVERY_AGGREGATE_TIMEOUT_SECONDS
        ),
        secret_writer_join_timeout_seconds: float = (
            DEFAULT_PROVIDER_SECRET_WRITER_JOIN_TIMEOUT_SECONDS
        ),
        stdin_writer_join_timeout_seconds: float = (
            DEFAULT_PROVIDER_STDIN_WRITER_JOIN_TIMEOUT_SECONDS
        ),
        descendant_tracker_join_timeout_seconds: float = (
            DEFAULT_PROVIDER_DESCENDANT_TRACKER_JOIN_TIMEOUT_SECONDS
        ),
        descendant_tracker_poll_interval_seconds: float = (
            DEFAULT_PROVIDER_DESCENDANT_TRACKER_POLL_INTERVAL_SECONDS
        ),
        process_group_termination_timeout_seconds: float = (
            DEFAULT_PROVIDER_PROCESS_GROUP_TERMINATION_TIMEOUT_SECONDS
        ),
        ephemeral_preview: bool = False,
    ) -> None:
        self.root = root
        self._ephemeral_preview = ephemeral_preview
        self.acquisition_timeout_seconds = acquisition_timeout_seconds
        self.recovery_timeout_seconds = recovery_timeout_seconds
        self.recovery_aggregate_timeout_seconds = recovery_aggregate_timeout_seconds
        self.secret_writer_join_timeout_seconds = secret_writer_join_timeout_seconds
        self.stdin_writer_join_timeout_seconds = stdin_writer_join_timeout_seconds
        self.descendant_tracker_join_timeout_seconds = descendant_tracker_join_timeout_seconds
        self.descendant_tracker_poll_interval_seconds = descendant_tracker_poll_interval_seconds
        self.process_group_termination_timeout_seconds = process_group_termination_timeout_seconds
        self._diagnostic_sink = diagnostic_sink
        self.diagnostics: tuple[tuple[ProviderProcessFenceCodeV1, str], ...] = ()
        self._pending_releases: dict[str, ProviderProcessLeaseV1] = {}
        self._ensure_private_directory(root)
        # Select once: every prepare/publish/echo/termination/recovery path reads
        # this same namespace, so a later environment change cannot split it.
        self.control_root = self._select_control_root(control_root)
        self._control_finalizer = weakref.finalize(
            self,
            self._remove_empty_control_root,
            self.control_root,
        )

    @staticmethod
    def _remove_empty_control_root(path: Path) -> None:
        with contextlib.suppress(FileNotFoundError, OSError):
            path.rmdir()

    def close(self) -> None:
        """Release this store's empty operational control namespace."""

        self._control_finalizer()

    def record_diagnostic(self, failure: ProviderLocalRuntimeRefused) -> None:
        """Retain one bounded observation failure without changing run outcome."""

        code = cast(ProviderProcessFenceCodeV1, failure.code)
        message = str(failure)
        self.diagnostics = (*self.diagnostics[-15:], (code, message))
        if self._diagnostic_sink is not None:
            self._diagnostic_sink(code, message)

    @staticmethod
    def _ensure_private_directory(path: Path) -> None:
        try:
            metadata = path.lstat()
        except FileNotFoundError:
            path.mkdir(parents=True, mode=0o700)
            metadata = path.lstat()
        except OSError as exc:
            raise ProviderLocalRuntimeRefused(
                "provider_process_lease_invalid", "process-lease directory is unavailable"
            ) from exc
        if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISDIR(metadata.st_mode):
            raise ProviderLocalRuntimeRefused(
                "provider_process_lease_invalid",
                "process-lease directory must be a real directory, not a link",
            )
        if metadata.st_uid != os.getuid():
            raise ProviderLocalRuntimeRefused(
                "provider_process_lease_invalid",
                "process-lease directory must be owned by the daemon uid",
            )
        flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        if stat.S_IMODE(metadata.st_mode) != 0o700 and (
            metadata.st_mode & stat.S_ISVTX or metadata.st_mode & stat.S_IWOTH
        ):
            # A sticky or world-writable directory is a SHARED one whose
            # lifecycle the daemon does not own -- the host-wide temporary
            # directory is the case that matters, reachable through TMPDIR for a
            # daemon running as root. Repairing it to 0700 would take a
            # directory away from every other user on the host, so a shared
            # directory is refused rather than chmodded.
            raise ProviderLocalRuntimeRefused(
                "provider_process_lease_invalid",
                "process-lease directory is shared and is never repaired into a private one",
            )
        try:
            descriptor = os.open(path, flags)
        except OSError as exc:
            raise ProviderLocalRuntimeRefused(
                "provider_process_lease_invalid", "process-lease directory cannot be secured"
            ) from exc
        try:
            if stat.S_IMODE(metadata.st_mode) != 0o700:
                os.fchmod(descriptor, 0o700)
        finally:
            os.close(descriptor)

    def _select_control_root(self, requested: Path) -> Path:
        sample = requested / ("0" * 16 + ".sock")
        sample_bytes = len(os.fsencode(sample))
        if sample_bytes <= _CONTROL_SOCKET_PATH_LIMIT:
            self._ensure_private_directory(requested)
            return requested

        # Every refusal below is the lane precondition: the state root is too
        # long for its control sockets and no usable private runtime directory
        # stands in. Messages name the variable, byte counts and a templated
        # example, never a resolved path: a path would echo a home directory
        # the operator did not type.
        overlong = (
            f"the Provider control socket path under the state root needs "
            f"{sample_bytes} bytes, over the {_CONTROL_SOCKET_PATH_LIMIT}-byte "
            f"Unix socket limit (a --state-root {sample_bytes - _CONTROL_SOCKET_PATH_LIMIT} "
            "bytes shorter fits)"
        )
        system = platform.system()
        variable = (
            "XDG_RUNTIME_DIR" if system == "Linux" else "TMPDIR" if system == "Darwin" else ""
        )
        runtime_value = os.environ.get(variable) if variable else None
        if not variable:
            raise _runtime_directory_unavailable(
                f"{overlong}, and this platform reads no private per-user runtime directory"
            )
        state_root = requested.parent.resolve(strict=False)
        state_root_key = hashlib.sha256(str(state_root).encode("utf-8")).hexdigest()[:12]
        namespace = Path("cruxible") / state_root_key / "c"
        socket_name = "0" * 16 + ".sock"
        # What the namespace and a socket name add to the runtime directory.
        suffix_bytes = len(os.fsencode(Path("/") / namespace / socket_name))
        budget = _CONTROL_SOCKET_PATH_LIMIT - suffix_bytes
        example = RUNTIME_DIRECTORY_EXAMPLES[system]
        need = (
            f"{variable} must name a private directory of at most {budget} bytes, "
            f"such as {variable}={example}"
        )
        if not runtime_value:
            raise _runtime_directory_unavailable(
                f"{overlong}, and {variable} is not set, so no private per-user "
                f"runtime directory is configured; {need}"
            )
        runtime_root = Path(runtime_value)
        fallback_bytes = len(os.fsencode(runtime_root / namespace / socket_name))
        if fallback_bytes > _CONTROL_SOCKET_PATH_LIMIT:
            # Refuse before creating anything: a rejected directory keeps no
            # empty namespace behind.
            raise _runtime_directory_unavailable(
                f"{overlong}, and {variable} names a directory of "
                f"{fallback_bytes - suffix_bytes} bytes; {need}"
            )
        if not runtime_root.exists():
            raise _runtime_directory_unavailable(
                f"{overlong}, and {variable} names a directory that does not exist; {need}"
            )
        try:
            self._ensure_private_directory(runtime_root)
        except ProviderLocalRuntimeRefused as exc:
            raise _runtime_directory_unavailable(
                f"{overlong}, and {variable} names a directory that cannot be a private "
                "runtime directory (it must be a real directory owned by the daemon user "
                f"and not shared); {need}"
            ) from exc
        current = runtime_root
        created: list[Path] = []
        try:
            for component in namespace.parts:
                current = current / component
                try:
                    current.mkdir(mode=0o700)
                except FileExistsError:
                    pass
                except OSError as exc:
                    raise ProviderLocalRuntimeRefused(
                        "provider_process_lease_invalid",
                        "private Provider runtime namespace cannot be created",
                    ) from exc
                else:
                    created.append(current)
                self._ensure_private_directory(current)
        except ProviderLocalRuntimeRefused:
            # Leave nothing this attempt made: only directories it created, and
            # only while empty.
            for path in reversed(created):
                with contextlib.suppress(OSError):
                    path.rmdir()
            raise
        return current

    def paths(self, invocation_id: str) -> tuple[Path, Path]:
        stem = hashlib.sha256(
            (str(self.root.resolve()) + "\x00" + invocation_id).encode("utf-8")
        ).hexdigest()[:32]
        control_path = self.control_root / f"{stem[:16]}.sock"
        # Construction already selected and verified the one namespace used by
        # every operation. This remains a defensive invariant assertion.
        if len(os.fsencode(control_path)) > 103:
            raise ProviderLocalRuntimeRefused(
                "provider_process_lease_invalid",
                "Provider control socket path exceeds the verified namespace budget",
            )
        return self.root / f"{stem}.json", control_path

    def prepare_control_path(self, invocation_id: str) -> Path:
        """Remove only a stale socket before a deterministic invocation retry."""

        if not self._ephemeral_preview:
            from cruxible_core.storage.preview_fence import refuse_write_while_previewing

            refuse_write_while_previewing("provider process lease store")

        _record_path, control_path = self.paths(invocation_id)
        try:
            mode = control_path.lstat().st_mode
        except FileNotFoundError:
            return control_path
        except OSError as exc:
            raise ProviderLocalRuntimeRefused(
                "provider_process_lease_invalid", "process control path is unavailable"
            ) from exc
        if not stat.S_ISSOCK(mode):
            raise ProviderLocalRuntimeRefused(
                "provider_process_lease_invalid",
                "process control path is occupied by a non-socket",
            )
        try:
            control_path.unlink()
        except OSError as exc:
            raise ProviderLocalRuntimeRefused(
                "provider_process_lease_invalid", "stale process control socket cannot be removed"
            ) from exc
        return control_path

    def publish(
        self,
        invocation_id: str,
        *,
        pid: int,
        process_group_id: int,
    ) -> Path:
        """Atomically publish the exact spawned process identity for later echo proof."""

        if not self._ephemeral_preview:
            from cruxible_core.storage.preview_fence import refuse_write_while_previewing

            refuse_write_while_previewing("provider process lease store")

        if pid <= 0 or process_group_id <= 0:
            raise ProviderLocalRuntimeRefused(
                "provider_process_lease_invalid", "process identity is invalid"
            )
        boot_id = _current_boot_id()
        process_start_time = _process_start_time(pid)
        try:
            session_id = os.getsid(pid)
        except OSError as exc:
            raise ProviderLocalRuntimeRefused(
                "provider_process_lease_invalid",
                "the operating-system process session is unavailable",
            ) from exc
        record_path, _control_path = self.paths(invocation_id)
        descriptor: int | None = None
        temporary: Path | None = None
        try:
            descriptor, temporary_name = tempfile.mkstemp(
                prefix=record_path.name + ".tmp-",
                dir=self.root,
            )
            temporary = Path(temporary_name)
            os.fchmod(descriptor, 0o600)
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(
                    canonical_bytes(
                        {
                            "invocation_id": invocation_id,
                            "pid": pid,
                            "process_group_id": process_group_id,
                            "session_id": session_id,
                            "boot_id": boot_id,
                            "process_start_time": process_start_time,
                        }
                    )
                )
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, record_path)
        except OSError as exc:
            if descriptor is not None:
                with contextlib.suppress(OSError):
                    os.close(descriptor)
            if temporary is not None:
                with contextlib.suppress(FileNotFoundError, OSError):
                    temporary.unlink()
            raise ProviderLocalRuntimeRefused(
                "provider_process_lease_invalid",
                "process-lease record could not be published",
            ) from exc
        except BaseException:
            if descriptor is not None:
                with contextlib.suppress(OSError):
                    os.close(descriptor)
            if temporary is not None:
                with contextlib.suppress(FileNotFoundError, OSError):
                    temporary.unlink()
            raise
        return record_path

    def require(
        self,
        invocation_id: str,
        *,
        timeout_seconds: float | None = None,
    ) -> ProviderProcessLeaseV1:
        """Wait within a VALIDITY WINDOW for the child-owned lease echo."""

        record_path, control_path = self.paths(invocation_id)
        timeout = self.acquisition_timeout_seconds if timeout_seconds is None else timeout_seconds
        deadline = time.monotonic() + timeout
        last_echo_error: ProviderLocalRuntimeRefused | None = None
        while time.monotonic() < deadline:
            try:
                raw = record_path.read_bytes()
                document = json.loads(raw)
                if canonical_bytes(document) != raw:
                    raise ValueError("lease is not canonical")
                lease = ProviderProcessLeaseV1(
                    invocation_id=str(document["invocation_id"]),
                    pid=int(document["pid"]),
                    process_group_id=int(document["process_group_id"]),
                    session_id=(
                        None if document.get("session_id") is None else int(document["session_id"])
                    ),
                    boot_id=(None if document.get("boot_id") is None else str(document["boot_id"])),
                    process_start_time=(
                        None
                        if document.get("process_start_time") is None
                        else str(document["process_start_time"])
                    ),
                    control_path=control_path,
                    record_path=record_path,
                )
                if lease.invocation_id != invocation_id:
                    raise ValueError("lease names another invocation")
                self.require_echo(lease)
                return lease
            except FileNotFoundError:
                time.sleep(0.01)
            except ProviderLocalRuntimeRefused as exc:
                if exc.code != "provider_process_lease_echo_failed":
                    raise
                last_echo_error = exc
                time.sleep(0.01)
            except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
                raise ProviderLocalRuntimeRefused(
                    "provider_process_lease_invalid", "process-lease record is invalid"
                ) from exc
        if last_echo_error is not None:
            raise last_echo_error
        raise ProviderLocalRuntimeRefused(
            "provider_process_lease_missing", "child did not publish a process lease"
        )

    def require_echo(self, lease: ProviderProcessLeaseV1) -> int | None:
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                client.settimeout(self.acquisition_timeout_seconds)
                client.connect(str(lease.control_path))
                peer_pid = _socket_peer_pid(client)
                client.sendall(lease.invocation_id.encode("utf-8"))
                client.shutdown(socket.SHUT_WR)
                echoed = client.recv(4096).decode("utf-8")
        except OSError as exc:
            raise ProviderLocalRuntimeRefused(
                "provider_process_lease_echo_failed", "child lease echo is unavailable"
            ) from exc
        if echoed != lease.invocation_id:
            raise ProviderLocalRuntimeRefused(
                "provider_process_lease_echo_mismatch", "child lease echo names another invocation"
            )
        return peer_pid

    def release(self, lease: ProviderProcessLeaseV1) -> None:
        for path in (lease.control_path, lease.record_path):
            with contextlib.suppress(FileNotFoundError):
                path.unlink()

    def acknowledge_recovery(self, invocation_ids: tuple[str, ...]) -> None:
        """Release records only after their governed journal fold succeeds."""

        for invocation_id in invocation_ids:
            lease = self._pending_releases.get(invocation_id)
            if lease is None:
                continue
            self.release(lease)
            self._pending_releases.pop(invocation_id, None)

    def recover_all(
        self,
        *,
        defer_completion_release: bool = False,
    ) -> ProviderProcessRecoveryResultV1:
        """Recover each fenced child independently under exact identity proof."""

        recovered: list[str] = []
        removed: list[ProviderProcessLeaseRemovalV1] = []
        could_not_clean: list[ProviderProcessRecoveryFailureV1] = []
        boot_identity_failure: ProviderLocalRuntimeRefused | None = None
        try:
            current_boot_id = _current_boot_id()
        except ProviderLocalRuntimeRefused as exc:
            current_boot_id = None
            boot_identity_failure = exc
            # Publishing the next child needs the boot identity even when
            # recovery has no pending records. Use the normal lane rearm path.
            could_not_clean.append(
                ProviderProcessRecoveryFailureV1(
                    record_name="boot-identity",
                    invocation_id=None,
                    code="provider_process_lease_invalid",
                    message=str(exc),
                )
            )
        aggregate_deadline = time.monotonic() + self.recovery_aggregate_timeout_seconds
        for record_path in sorted(self.root.glob("*.json"), key=lambda item: item.name.encode()):
            invocation_id: str | None = None
            control_path = self.control_root / f"{record_path.stem[:16]}.sock"
            if time.monotonic() >= aggregate_deadline:
                could_not_clean.append(
                    ProviderProcessRecoveryFailureV1(
                        record_name=record_path.name,
                        invocation_id=None,
                        code="provider_process_group_survived_recovery",
                        message=(
                            "provider_process_group_survived_recovery: aggregate recovery "
                            "budget exhausted before this record was attempted"
                        ),
                        attempt_status="not_attempted",
                    )
                )
                continue
            try:
                raw = record_path.read_bytes()
                document = json.loads(raw)
                if canonical_bytes(document) != raw:
                    raise ValueError("lease is not canonical")
                invocation_id = str(document["invocation_id"])
                lease = ProviderProcessLeaseV1(
                    invocation_id=invocation_id,
                    pid=int(document["pid"]),
                    process_group_id=int(document["process_group_id"]),
                    session_id=(
                        None if document.get("session_id") is None else int(document["session_id"])
                    ),
                    boot_id=(None if document.get("boot_id") is None else str(document["boot_id"])),
                    process_start_time=(
                        None
                        if document.get("process_start_time") is None
                        else str(document["process_start_time"])
                    ),
                    control_path=self.paths(invocation_id)[1],
                    record_path=record_path,
                )
                if lease.pid <= 0 or lease.process_group_id <= 0:
                    raise ValueError("lease process identity is invalid")
                authorized_to_signal = False
                try:
                    peer_pid = self.require_echo(lease)
                    authorized_to_signal = peer_pid == lease.pid
                except ProviderLocalRuntimeRefused as exc:
                    if exc.code not in {
                        "provider_process_lease_echo_failed",
                        "provider_process_lease_echo_mismatch",
                    }:
                        raise
                if not authorized_to_signal:
                    if boot_identity_failure is not None:
                        raise boot_identity_failure
                    authorized_to_signal = self._live_identity_matches(
                        lease,
                        current_boot_id=current_boot_id,
                    )
                recovered_invocation = False
                removal: ProviderProcessLeaseRemovalV1 | None = None
                if authorized_to_signal:
                    self._kill_and_verify(lease)
                    recovered_invocation = True
                else:
                    removal = ProviderProcessLeaseRemovalV1(
                        record_name=record_path.name,
                        invocation_id=invocation_id,
                        reason="dead_orphan",
                    )
                if defer_completion_release:
                    self._pending_releases[invocation_id] = lease
                else:
                    self.release(lease)
                if recovered_invocation:
                    recovered.append(invocation_id)
                elif removal is not None:
                    removed.append(removal)
            except ProviderLocalRuntimeRefused as exc:
                could_not_clean.append(
                    ProviderProcessRecoveryFailureV1(
                        record_name=record_path.name,
                        invocation_id=invocation_id,
                        code=cast(ProviderProcessFenceCodeV1, exc.code),
                        message=str(exc),
                    )
                )
            except FileNotFoundError:
                # Another process completed the same rebuildable recovery.
                continue
            except OSError as exc:
                could_not_clean.append(
                    ProviderProcessRecoveryFailureV1(
                        record_name=record_path.name,
                        invocation_id=invocation_id,
                        code="provider_process_lease_invalid",
                        message=(
                            f"provider_process_lease_invalid: process-fence recovery failed: {exc}"
                        ),
                    )
                )
            except (ValueError, KeyError, TypeError, json.JSONDecodeError):
                # A malformed record cannot prove a process identity. Remove it
                # without starving later valid records.
                for path in (record_path, control_path):
                    with contextlib.suppress(FileNotFoundError, OSError):
                        path.unlink()
                removed.append(
                    ProviderProcessLeaseRemovalV1(
                        record_name=record_path.name,
                        invocation_id=None,
                        reason="malformed",
                    )
                )
        return ProviderProcessRecoveryResultV1(
            recovered=tuple(sorted(recovered, key=str.encode)),
            removed=tuple(removed),
            could_not_clean=tuple(could_not_clean),
        )

    @staticmethod
    def _live_identity_matches(
        lease: ProviderProcessLeaseV1,
        *,
        current_boot_id: str | None | object = _BOOT_ID_UNSET,
    ) -> bool:
        """Authorize recovery signalling only for the published OS identity."""

        if lease.boot_id is None or lease.process_start_time is None or lease.session_id is None:
            return False
        if current_boot_id is _BOOT_ID_UNSET:
            try:
                current_boot_id = _current_boot_id()
            except ProviderLocalRuntimeRefused:
                return False
        if current_boot_id is None:
            return False
        try:
            return (
                current_boot_id == lease.boot_id
                and _process_start_time(lease.pid) == lease.process_start_time
                and os.getpgid(lease.pid) == lease.process_group_id
                and os.getsid(lease.pid) == lease.session_id
            )
        except (OSError, ProviderLocalRuntimeRefused):
            return False

    def _kill_and_verify(self, lease: ProviderProcessLeaseV1) -> None:
        descendants = descendant_processes(lease.pid)
        group_alive = True
        try:
            os.killpg(lease.process_group_id, 0)
        except ProcessLookupError:
            group_alive = False
        except PermissionError:
            # Lack of permission is not proof of death; SIGKILL will either
            # succeed or leave the record fenced for another recovery attempt.
            pass
        if group_alive:
            try:
                os.killpg(lease.process_group_id, signal.SIGKILL)
            except ProcessLookupError:
                group_alive = False
            except OSError as exc:
                raise ProviderLocalRuntimeRefused(
                    "provider_process_group_survived_recovery",
                    "process group could not be terminated during recovery",
                ) from exc
        kill_descendants(descendants)
        deadline = time.monotonic() + self.recovery_timeout_seconds
        while time.monotonic() < deadline:
            try:
                os.waitpid(lease.pid, os.WNOHANG)
            except ChildProcessError:
                pass
            if group_alive:
                try:
                    os.killpg(lease.process_group_id, 0)
                except ProcessLookupError:
                    group_alive = False
                except PermissionError:
                    pass
            if not group_alive and not any(descendant_is_live(item) for item in descendants):
                return
            time.sleep(0.01)
        raise ProviderLocalRuntimeRefused(
            "provider_process_group_survived_recovery",
            "process group survived the configured recovery deadline",
        )


__all__ = [
    "DEFAULT_PROVIDER_LEASE_ACQUISITION_TIMEOUT_SECONDS",
    "DEFAULT_PROVIDER_LEASE_RECOVERY_TIMEOUT_SECONDS",
    "DEFAULT_PROVIDER_RECOVERY_AGGREGATE_TIMEOUT_SECONDS",
    "DEFAULT_PROVIDER_REARM_BACKOFF_SECONDS",
    "DEFAULT_PROVIDER_SECRET_WRITER_JOIN_TIMEOUT_SECONDS",
    "DEFAULT_PROVIDER_STDIN_WRITER_JOIN_TIMEOUT_SECONDS",
    "DEFAULT_PROVIDER_DESCENDANT_TRACKER_JOIN_TIMEOUT_SECONDS",
    "DEFAULT_PROVIDER_DESCENDANT_TRACKER_POLL_INTERVAL_SECONDS",
    "DEFAULT_PROVIDER_PROCESS_GROUP_TERMINATION_TIMEOUT_SECONDS",
    "PROVIDER_RUNTIME_DIRECTORY_REPAIR",
    "PROVIDER_RUNTIME_DIRECTORY_UNAVAILABLE",
    "RUNTIME_DIRECTORY_EXAMPLES",
    "ProviderDescendantProcessV1",
    "ProviderLocalRuntimeRefused",
    "ProviderProcessLeaseRemovalV1",
    "ProviderProcessLeaseStore",
    "ProviderProcessLeaseV1",
    "ProviderProcessRecoveryFailureV1",
    "ProviderProcessRecoveryResultV1",
    "ProviderProcessFenceCodeV1",
    "descendant_is_live",
    "descendant_processes",
    "kill_descendants",
    "processes_naming_invocation",
    "snapshot_provider_descendants",
]
