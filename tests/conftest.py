"""Shared test fixtures for cruxible-core."""

import contextlib
import os
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.core_support._world_templates import TEMPLATES, WORLD_STATS_ENV
from tests.support.hang_dump import HangDumpPlugin
from tests.support.provider_checkout import (  # noqa: F401 - shared fixtures
    provider_checkout,
    provider_runtime,
)
from tests.support.sharding import ShardPlugin

_PROCESS_TEMPORARY_ENV = "CRUXIBLE_TEST_PROCESS_TMPDIR"


def _quiet_process_temporary_directory() -> None:
    """Keep this suite's own temporary-file churn out of its instance roots' ancestry.

    Instances and their indexes live in pytest's temporary tree, inside the
    system temporary directory, and acquiring an index snapshot refuses (then
    retries, boundedly) whenever any ancestor directory of the database changes.
    Git signature checks, allowed-signer files and SQLite spill files land in the
    system temporary directory many times a second, more so under xdist, so
    every acquisition raced the suite's own churn and retries could run out.
    Pytest's tree stays where it was (PYTEST_DEBUG_TEMPROOT); every other
    temporary file of this process and its children goes to one sibling
    directory that no instance path sits under. Its name stays short: a
    Provider control socket may fall back under TMPDIR within the AF_UNIX limit.
    xdist workers inherit the redirection from the controller.
    """

    scratch = os.environ.get(_PROCESS_TEMPORARY_ENV)
    if scratch is None:
        system = tempfile.gettempdir()
        os.environ.setdefault("PYTEST_DEBUG_TEMPROOT", system)
        scratch = os.path.join(system, "cxt")
        os.makedirs(scratch, mode=0o700, exist_ok=True)
        os.environ[_PROCESS_TEMPORARY_ENV] = scratch
        os.environ["TMPDIR"] = scratch
        os.environ["SQLITE_TMPDIR"] = scratch
    tempfile.tempdir = scratch


_quiet_process_temporary_directory()

_DOCKER_TEST_ENV = "CRUXIBLE_RUN_DOCKER_TESTS"
_WHEEL_TEST_ENV = "CRUXIBLE_RUN_WHEEL_TESTS"
_TRUE_ENV_VALUES = {"1", "true", "yes", "on"}


@pytest.fixture
def local_mirror_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Allow only this test's temporary Git repositories as local mirrors."""

    monkeypatch.setenv("CRUXIBLE_LOCAL_MIRROR_ROOT", str(tmp_path))


@pytest.fixture(scope="session", autouse=True)
def isolate_server_state_root(
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[None]:
    """Keep every test away from user-scoped current and legacy daemon state."""

    state_root = tmp_path_factory.mktemp("server-state")
    previous = os.environ.get("CRUXIBLE_STATE_ROOT")
    os.environ["CRUXIBLE_STATE_ROOT"] = str(state_root)
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop("CRUXIBLE_STATE_ROOT", None)
        else:
            os.environ["CRUXIBLE_STATE_ROOT"] = previous


@pytest.fixture(scope="session", autouse=True)
def world_templates(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    """Share built worlds within this process (see `core_support/_world_templates.py`)."""

    TEMPLATES.configure(tmp_path_factory.mktemp("world-templates"))
    yield
    stats = os.environ.get(WORLD_STATS_ENV)
    if stats:
        TEMPLATES.report(Path(stats))


def pytest_configure(config: pytest.Config) -> None:
    # CI shards (CRUXIBLE_TEST_SHARD=i/N); without the variable it deselects nothing.
    config.pluginmanager.register(ShardPlugin(config), "cruxible-test-shards")
    # A test past its own timeout that pytest-timeout could not stop: stack and exit.
    config.pluginmanager.register(HangDumpPlugin(), "cruxible-hang-dump")


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Keep slow, environment-heavy opt-in suites out of the default run."""
    if not _opt_in_enabled(config, marker="docker", env_var=_DOCKER_TEST_ENV):
        _skip_marked(
            items,
            marker="docker",
            reason=(
                "Docker image tests are opt-in; "
                "set CRUXIBLE_RUN_DOCKER_TESTS=1 or run with -m docker"
            ),
        )

    if not _opt_in_enabled(config, marker="wheel", env_var=_WHEEL_TEST_ENV):
        _skip_marked(
            items,
            marker="wheel",
            reason=(
                "Wheel install tests are opt-in; "
                "set CRUXIBLE_RUN_WHEEL_TESTS=1 or run with -m wheel"
            ),
        )


def _skip_marked(items: list[pytest.Item], *, marker: str, reason: str) -> None:
    skip_marker = pytest.mark.skip(reason=reason)
    for item in items:
        if item.get_closest_marker(marker) is not None:
            item.add_marker(skip_marker)


def _opt_in_enabled(config: pytest.Config, *, marker: str, env_var: str) -> bool:
    env_value = os.environ.get(env_var, "").strip().lower()
    if env_value in _TRUE_ENV_VALUES:
        return True

    marker_expression = (getattr(config.option, "markexpr", "") or "").strip()
    return marker in marker_expression and f"not {marker}" not in marker_expression


@pytest.fixture(autouse=True)
def isolate_cli_context(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path_factory: pytest.TempPathFactory,
    request: pytest.FixtureRequest,
) -> None:
    """Keep tests isolated from any user-scoped remembered CLI/server context."""

    context_dir = tmp_path_factory.mktemp("cli-context")
    monkeypatch.setenv("CRUXIBLE_CLI_CONTEXT_PATH", str(context_dir / "client-context.json"))
    # A bare `cruxible init` keeps keys under the per-user config home.
    monkeypatch.setenv("XDG_CONFIG_HOME", str(context_dir / "config-home"))
    monkeypatch.delenv("CRUXIBLE_SERVER_URL", raising=False)
    monkeypatch.delenv("CRUXIBLE_SERVER_SOCKET", raising=False)
    monkeypatch.delenv("CRUXIBLE_INSTANCE_ID", raising=False)
    monkeypatch.delenv("CRUXIBLE_WORKSPACE", raising=False)
    if request.node.get_closest_marker("state_root_fallback") is not None:
        isolated_home = tmp_path_factory.mktemp("state-root-fallback-home")
        monkeypatch.setenv("HOME", str(isolated_home))
        monkeypatch.delenv("CRUXIBLE_STATE_ROOT", raising=False)


@pytest.fixture(autouse=True)
def isolate_daemon_checkpoint_mode() -> Iterator[None]:
    """No test inherits the daemon's quiet-period replay checkpoints.

    ``run_server`` reaches ``server.app._serve``, which turns quiet checkpoints on
    for the process-wide instance manager (a daemon summarizes an off-stride head
    5 s after acceptances pause). Tests that drive ``run_server`` with uvicorn
    stubbed left it on for every later test in the same xdist worker, so a
    deferred summary could land inside another test's "a preview writes
    nothing" window. The setting is restored after every test.

    Saved and restored directly, not through ``monkeypatch``: a live MonkeyPatch on
    a runtime object makes world templates build every world fresh.
    """

    from cruxible_core.runtime.playbill_manager import get_playbill_manager

    manager = get_playbill_manager()
    saved = manager.quiet_checkpoint_seconds
    try:
        yield
    finally:
        manager.quiet_checkpoint_seconds = saved


@pytest.fixture(autouse=True)
def executor_only_procedure_steps(request: pytest.FixtureRequest) -> Iterator[None]:
    """An ``executor_only`` test authors closed step kinds (D-R37 h1); see
    :func:`tests.support.procedures.executor_only_steps`."""

    if request.node.get_closest_marker("executor_only") is None:
        yield
        return
    from tests.support.procedures import executor_only_steps

    with executor_only_steps():
        yield


def test_owned_roots(base_temp: Path) -> tuple[Path, ...]:
    """The directories a test is allowed to have put a workspace binding in.

    Both spellings, because tests reach for both: the session's pytest temp
    tree, and the platform temp directory that `tempfile` hands out directly.
    Resolved, because macOS answers `/var/folders/...` and resolves it to
    `/private/var/folders/...`, and one comparison has to see them as one place.
    """

    roots: list[Path] = []
    for candidate in (base_temp, Path(tempfile.gettempdir())):
        with contextlib.suppress(OSError):
            roots.append(candidate.expanduser().resolve())
    return tuple(roots)


def _is_test_owned(path: Path, roots: tuple[Path, ...]) -> bool:
    try:
        resolved = Path(path).expanduser().resolve()
    except OSError:  # pragma: no cover - unreadable candidate root
        return False
    return any(resolved.is_relative_to(root) for root in roots)


@pytest.fixture(autouse=True)
def isolate_workspace_bindings(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    """No test reads a Cruxible workspace binding it did not create.

    Workspace discovery walks up from the current directory to the enclosing Git
    checkout looking for `.cruxible/coverage.json`, and prefers what it finds
    over the remembered CLI context -- which is exactly right in a terminal and
    exactly wrong in a test. A developer whose checkout is itself a governed
    workspace was running a suite that silently retargeted at their real
    instance: `test_remembered_playbill_write_marks_remembered_target` read the
    live binding instead of the remembered one it had just written, and failed
    on a machine where nothing was wrong with the code.

    So the discovery seam answers "no binding here" for any candidate root
    outside the test's own temporary directories. A test that wants a binding
    still gets one -- it writes the file under `tmp_path` first, which is the
    only way it could have known what to assert about it anyway. The suite's
    answer stops depending on where the checkout happens to be.

    Both discovery doors are covered: the CLI/SDK target resolver and the block
    reader, which each read the same file through their own helper.
    """

    from cruxible_client.authoring import blocks as playbill_blocks
    from cruxible_client.authoring import context as playbill_context

    roots = test_owned_roots(tmp_path_factory.getbasetemp())
    resolve_binding = playbill_context._workspace_binding
    read_binding = playbill_blocks._workspace_binding

    def _context_binding(root: Path):
        if not _is_test_owned(root, roots):
            return None, None
        return resolve_binding(root)

    def _block_binding(root: Path):
        if not _is_test_owned(root, roots):
            return None
        return read_binding(root)

    monkeypatch.setattr(playbill_context, "_workspace_binding", _context_binding)
    monkeypatch.setattr(playbill_blocks, "_workspace_binding", _block_binding)


@pytest.fixture
def configs_dir() -> Path:
    """Path to the test config fixtures directory."""
    return Path(__file__).parent / "fixtures"


@pytest.fixture(autouse=True)
def clean_playbill_manager_singleton() -> None:
    """Start every test with a manager singleton that shadows none of its methods.

    `get_playbill_manager()` is process-wide, and several tests patch a method
    ON THAT OBJECT rather than on its class -- `monkeypatch.setattr(manager,
    "get", ...)`. Undo does not DELETE what it set: it writes back the value it
    read, and reading a method off an instance yields a BOUND METHOD, so the
    undo installs that bound method into the instance `__dict__`. The singleton
    then carries a permanent shadow of its own class attribute, and it outlives
    both `manager.clear()` and the module that made it.

    Nothing notices where it is made, because the shadow IS the real method. A
    later test that patches the CLASS does: its patch becomes invisible, the
    real method runs, and the failure lands somewhere else entirely -- a daemon
    startup test whose injected recovery fold never fires, reported as card 122
    and reproducible at the base commit with those two files alone.

    Cleaning at SETUP rather than teardown is deliberate: a teardown finalizer
    can run before `monkeypatch`'s own undo, which would then reinstate the
    shadow. Only what a test finds when it starts is under its control.
    """

    from cruxible_core.runtime.playbill_manager import get_playbill_manager

    manager = get_playbill_manager()
    for name, value in tuple(vars(manager).items()):
        if callable(value) and callable(getattr(type(manager), name, None)):
            delattr(manager, name)


@pytest.fixture(autouse=True)
def no_mcp_daemon_autostart(monkeypatch: pytest.MonkeyPatch) -> None:
    """No test starts a daemon by accident: an MCP call with no daemon refuses.

    The stdio adapter starts a local daemon when no transport is configured.
    Tests bind the in-process daemon (`tests/support/mcp_daemon.py`) or a stub
    client instead; the auto-start tests call the real function by its own
    reference, under a short scratch state root.
    """

    from cruxible_core.mcp import daemon

    def refuse(state_root: Path, **_: object) -> daemon.DaemonTarget:
        raise daemon.DaemonUnavailableError(
            f"test isolation: no daemon is auto-started for {state_root}; bind one with "
            "tests.support.mcp_daemon.bind_mcp_daemon"
        )

    monkeypatch.setattr(daemon, "ensure_local_daemon", refuse)
    daemon.forget_local_daemon()
    # The CLI starts a daemon the same way; it is off for every test, and the
    # CLI auto-start tests turn it back on under a scratch state root.
    monkeypatch.setenv("CRUXIBLE_NO_AUTOSTART", "1")


@pytest.fixture
def mcp_daemon(monkeypatch: pytest.MonkeyPatch) -> object:
    """Bind every MCP handler to the real app served in process (see support)."""

    from tests.support.mcp_daemon import bind_mcp_daemon

    return bind_mcp_daemon(monkeypatch)
