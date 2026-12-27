"""The daemon should start from the same environment as its installer."""

from pathlib import Path
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from cruxible_core.cli.main import cli
from cruxible_core.server import service_install


def test_executable_prefers_the_venv_even_with_symlinked_python(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sibling = tmp_path / "venv" / "cruxible"
    sibling.parent.mkdir()
    python = sibling.with_name("python")
    python.symlink_to(service_install.sys.executable)
    fallback = tmp_path / "cruxible"
    fallback.touch(mode=0o700)
    monkeypatch.setattr(service_install.sys, "executable", str(python))
    monkeypatch.setattr(service_install.shutil, "which", lambda name: str(fallback))
    for mode, expected in [(0o600, fallback), (0o700, sibling)]:
        sibling.touch()
        sibling.chmod(mode)
        assert service_install.resolved_cruxible_executable() == expected.resolve()


@pytest.mark.parametrize("editable", [True, False])
def test_editable_warning_keeps_unit_on_stdout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, editable: bool
) -> None:
    import json

    dist = SimpleNamespace(read_text=lambda name: json.dumps({"dir_info": {"editable": editable}}))
    monkeypatch.setattr(service_install.metadata, "distribution", lambda name: dist)
    monkeypatch.setenv("PYTHONMALLOC", "malloc")
    monkeypatch.setattr(
        "cruxible_core.cli.commands.server.current_service_platform", lambda: "linux"
    )
    result = CliRunner().invoke(
        cli,
        [
            "server",
            "install-service",
            "--print",
            "--state-root",
            str(tmp_path),
            "--socket",
            str(tmp_path / "daemon.sock"),
        ],
    )
    assert result.exit_code == 0, result.output
    assert "ExecStart=" in result.stdout and "Warning" not in result.stdout
    assert "PYTHONMALLOC" not in result.stdout
    assert ("editable checkout" in result.stderr) is editable
    assert ("worktree" in result.stderr) is editable
