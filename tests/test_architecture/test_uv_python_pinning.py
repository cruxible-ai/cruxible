"""Production uv run, lock and sync argument vectors must select an interpreter."""

import ast
import shlex
from pathlib import Path

import pytest


def _is_uv(node: ast.expr, aliases: set[str]) -> bool:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return Path(node.value).name == "uv"
    if isinstance(node, ast.Call):
        return _is_uv(node.func, aliases) or any(
            isinstance(arg, ast.Constant) and arg.value == "uv" for arg in node.args
        )
    if isinstance(node, ast.Name | ast.Attribute):
        name = node.id if isinstance(node, ast.Name) else node.attr
        return name in aliases
    return False


def _unpinned_commands(source: bytes | str) -> list[int]:
    tree = ast.parse(source)
    # Inspect argv at its construction site, including vectors assigned to names
    # before subprocess.run and the argument-only _uv_step wrapper.
    wrapped = {
        node.args[0]
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "_uv_step"
        and node.args
    }
    aliases = {"uv", "_uv", "uv_executable", "find_uv_bin"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and _is_uv(node.value, aliases):
            aliases.update(target.id for target in node.targets if isinstance(target, ast.Name))
    violations = []
    for argv in ast.walk(tree):
        if (
            isinstance(argv, ast.Call)
            and isinstance(argv.func, ast.Name | ast.Attribute)
            and (argv.func.id if isinstance(argv.func, ast.Name) else argv.func.attr)
            in {
                "run",
                "Popen",
                "call",
                "check_call",
                "check_output",
                "system",
                "create_subprocess_shell",
            }
            and argv.args
            and isinstance(argv.args[0], ast.Constant)
            and isinstance(command := argv.args[0].value, str)
            and command.lstrip().startswith("uv ")
        ):
            if _missing_python(shlex.split(command)[1:]):
                violations.append(argv.lineno)
        if not isinstance(argv, ast.Tuple | ast.List) or not argv.elts:
            continue
        if argv in wrapped:
            args = argv.elts
        elif _is_uv(argv.elts[0], aliases):
            args = argv.elts[1:]
        else:
            continue
        words = [arg.value if isinstance(arg, ast.Constant) else None for arg in args]
        if _missing_python(words):
            violations.append(argv.lineno)
    return violations


def _missing_python(words: list[str | None]) -> bool:
    # Ignore the invoked Python program's arguments after uv's option terminator.
    if "--" in words:
        words = words[: words.index("--")]
    command = next((word for word in words if word and not word.startswith("-")), None)
    if command not in {"run", "lock", "sync"}:
        return False
    return not any(
        word == "--python" and i + 1 < len(words) or word and word.startswith("--python=")
        for i, word in enumerate(words)
    )


def test_uv_run_lock_and_sync_pin_python() -> None:
    root = Path(__file__).resolve().parents[2]
    violations = [
        (str(path.relative_to(root)), line)
        for directory in ("src", "packages")
        for path in sorted((root / directory).rglob("*.py"))
        for line in _unpinned_commands(path.read_bytes())
    ]
    assert not violations, violations


@pytest.mark.parametrize(
    "snippet",
    [
        'subprocess.run(["uv", "run", "script.py"])',
        '_uv_step(("lock",), cwd=project)',
        'args = (uv_executable(), "sync")',
        'subprocess.run("uv --offline lock", shell=True)',
        'subprocess.run(["uv", "run", "--", "script", "--python", "3.13"])',
        'binary = shutil.which("uv"); subprocess.run([binary, "run", "script.py"])',
    ],
)
def test_checker_detects_unpinned_commands(snippet: str) -> None:
    assert _unpinned_commands(snippet) == [1]
