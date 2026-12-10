"""Runtime history readers obtain records through the verified retained-record reader."""

import ast
from pathlib import Path


def test_hot_history_reads_never_parse_changesets_in_loops() -> None:
    root = Path(__file__).resolve().parents[2] / "src" / "cruxible_core"
    violations = []
    for surface in ("runtime", "consumers", "service", "indexes/history"):
        for path in sorted((root / surface).rglob("*.py")):
            code = ast.parse(path.read_bytes())
            parser_names = {"parse_change_set_record"}
            for node in ast.walk(code):
                if isinstance(node, ast.ImportFrom):
                    parser_names.update(
                        name.asname or name.name
                        for name in node.names
                        if name.name == "parse_change_set_record"
                    )
            for loop in ast.walk(code):
                if not isinstance(
                    loop,
                    (
                        ast.For,
                        ast.AsyncFor,
                        ast.While,
                        ast.ListComp,
                        ast.SetComp,
                        ast.DictComp,
                        ast.GeneratorExp,
                    ),
                ):
                    continue
                for call in ast.walk(loop):
                    if isinstance(call, ast.Call) and (
                        isinstance(call.func, ast.Name)
                        and call.func.id in parser_names
                        or isinstance(call.func, ast.Attribute)
                        and call.func.attr == "parse_change_set_record"
                    ):
                        violations.append((str(path.relative_to(root)), call.lineno))
    assert not violations, violations
