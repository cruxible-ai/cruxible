"""Tests for lazy cruxible_client.contracts exports and thin CLI read_commands split."""

from __future__ import annotations

import json
import subprocess
import sys

import pytest


def _probe_import_state(snippet: str) -> dict[str, bool]:
    completed = subprocess.run(
        [sys.executable, "-c", snippet],
        check=True,
        capture_output=True,
        text=True,
    )
    return dict(json.loads(completed.stdout))


def test_contracts_package_imports_lazily_and_preserves_exports() -> None:
    snippet = """
import json, sys
import cruxible_client.contracts as contracts
initial = {
    "root_loaded": "cruxible_client.contracts._root" in sys.modules,
    "authoring_models_loaded": "cruxible_client.contracts.authoring.models" in sys.modules,
    "write_loaded": "cruxible_client.contracts.write" in sys.modules,
    "orient_loaded": "cruxible_client.contracts.orient" in sys.modules,
    "has_all": bool(contracts.__all__) and "QueryRequest" in contracts.__all__,
    "in_dir": "QueryRequest" in dir(contracts) and "HostResult" in dir(contracts),
    "limit_is_int": isinstance(contracts.NEXT_DEFAULT_LIMIT, int),
}
from cruxible_client.contracts import QueryRequest
after_query = {
    "query_request_ok": QueryRequest.__name__ == "QueryRequest",
    "root_still_unloaded": "cruxible_client.contracts._root" not in sys.modules,
    "authoring_models_still_unloaded": (
        "cruxible_client.contracts.authoring.models" not in sys.modules
    ),
}
_ = contracts.HostResult
_ = contracts._since_digest
after = {
    **after_query,
    "root_loaded_after": "cruxible_client.contracts._root" in sys.modules,
}
print(json.dumps({**initial, **after}))
"""
    state = _probe_import_state(snippet)
    assert state["root_loaded"] is False
    assert state["authoring_models_loaded"] is False
    assert state["write_loaded"] is False
    assert state["orient_loaded"] is False
    assert state["has_all"] is True
    assert state["in_dir"] is True
    assert state["limit_is_int"] is True
    assert state["query_request_ok"] is True
    assert state["root_still_unloaded"] is True
    assert state["authoring_models_still_unloaded"] is True
    assert state["root_loaded_after"] is True


def test_contracts_unknown_attribute_raises_attribute_error() -> None:
    import cruxible_client.contracts as contracts

    with pytest.raises(AttributeError, match="no_such_contract_symbol"):
        _ = contracts.no_such_contract_symbol


def test_cli_help_avoids_loading_contracts_root_playbill_and_http() -> None:
    snippet = """
import io, json, sys
from contextlib import redirect_stdout
from cruxible_core.cli.main import cli
with redirect_stdout(io.StringIO()):
    cli(["--help"], standalone_mode=False)
print(json.dumps({
    "playbill": "cruxible_core.cli.commands.playbill" in sys.modules,
    "read_commands": "cruxible_core.cli.commands.read_commands" in sys.modules,
    "contracts_root": "cruxible_client.contracts._root" in sys.modules,
    "authoring_models": "cruxible_client.contracts.authoring.models" in sys.modules,
    "transport_http": "cruxible_client.transport.http" in sys.modules,
}))
"""
    state = _probe_import_state(snippet)
    assert state == {
        "playbill": False,
        "read_commands": False,
        "contracts_root": False,
        "authoring_models": False,
        "transport_http": False,
    }


@pytest.mark.parametrize("subcommand", ["orient", "query", "get", "next", "since", "backlinks"])
def test_thin_read_command_help_does_not_load_playbill_or_heavy_contracts(subcommand: str) -> None:
    snippet = f"""
import io, json, sys
from contextlib import redirect_stdout
from cruxible_core.cli.main import cli
with redirect_stdout(io.StringIO()):
    cli([{subcommand!r}, "--help"], standalone_mode=False)
print(json.dumps({{
    "read_commands": "cruxible_core.cli.commands.read_commands" in sys.modules,
    "playbill": "cruxible_core.cli.commands.playbill" in sys.modules,
    "block_detach": "cruxible_core.adapters.block_detach" in sys.modules,
    "contracts_root": "cruxible_client.contracts._root" in sys.modules,
    "authoring_models": "cruxible_client.contracts.authoring.models" in sys.modules,
    "transport_http": "cruxible_client.transport.http" in sys.modules,
}}))
"""
    state = _probe_import_state(snippet)
    assert state == {
        "read_commands": True,
        "playbill": False,
        "block_detach": False,
        "contracts_root": False,
        "authoring_models": False,
        "transport_http": False,
    }


@pytest.mark.parametrize("argv", [["source", "add", "--help"], ["source", "list", "--help"]])
def test_source_commands_never_load_playbill_or_heavy_contracts(argv: list[str]) -> None:
    snippet = f"""
import io, json, sys
from contextlib import redirect_stdout
from cruxible_core.cli.main import cli
with redirect_stdout(io.StringIO()):
    cli({argv!r}, standalone_mode=False)
from cruxible_core.cli.commands.source_commands import _workspace_dir
_workspace_dir(None, command_name="cruxible source add", required=False)
print(json.dumps({{
    "source_commands": "cruxible_core.cli.commands.source_commands" in sys.modules,
    "playbill": "cruxible_core.cli.commands.playbill" in sys.modules,
    "source_file": "cruxible_client.authoring.source_file" in sys.modules,
    "contracts_write": "cruxible_client.contracts.write" in sys.modules,
    "authoring_models": "cruxible_client.contracts.authoring.models" in sys.modules,
}}))
"""
    state = _probe_import_state(snippet)
    assert state == {
        "source_commands": True,
        "playbill": False,
        "source_file": False,
        "contracts_write": False,
        "authoring_models": False,
    }


@pytest.mark.parametrize("subcommand", ["set", "write", "rebind", "add", "retire"])
def test_write_command_help_defers_heavy_playbill_imports(subcommand: str) -> None:
    snippet = f"""
import io, json, sys
from contextlib import redirect_stdout
from cruxible_core.cli.main import cli
with redirect_stdout(io.StringIO()):
    cli([{subcommand!r}, "--help"], standalone_mode=False)
print(json.dumps({{
    "playbill": "cruxible_core.cli.commands.playbill" in sys.modules,
    "authoring_workspace": "cruxible_client.authoring.workspace" in sys.modules,
    "change_preview": "cruxible_core.service.change_preview" in sys.modules,
    "block_detach": "cruxible_core.adapters.block_detach" in sys.modules,
    "contracts_write": "cruxible_client.contracts.write" in sys.modules,
    "authoring_models": "cruxible_client.contracts.authoring.models" in sys.modules,
    "runtime_instance": "cruxible_core.runtime.instance" in sys.modules,
    "authoring_examples": "cruxible_client.authoring.examples" in sys.modules,
    "transport_http": "cruxible_client.transport.http" in sys.modules,
    "contracts_root": "cruxible_client.contracts._root" in sys.modules,
    "kits": "cruxible_client.kits" in sys.modules,
    "proposals_review": "cruxible_core.service.proposals.review" in sys.modules,
}}))
"""
    state = _probe_import_state(snippet)
    assert state == {
        "playbill": True,
        "authoring_workspace": False,
        "change_preview": False,
        "block_detach": False,
        "contracts_write": False,
        "authoring_models": False,
        "runtime_instance": False,
        "authoring_examples": False,
        "transport_http": False,
        "contracts_root": False,
        "kits": False,
        "proposals_review": False,
    }


def test_playbill_reexports_read_command_symbols() -> None:
    from cruxible_core.cli.commands import _common, playbill, read_commands

    for name in (
        "orient",
        "query_group",
        "get_by_ref",
        "next_work",
        "since",
        "backlinks",
        "_emit_get_text",
        "_emit_git_workspace_note",
    ):
        assert getattr(playbill, name) is getattr(read_commands, name)
    assert playbill._rerun_selectors is _common._rerun_selectors


def test_every_playbill_function_ensures_every_lazy_import_it_reads() -> None:
    """AST guard: no function in playbill.py reads a _LAZY_IMPORTS symbol without _ensure()."""

    import ast
    from pathlib import Path

    from cruxible_core.cli.commands import playbill

    lazy_names = set(playbill._LAZY_IMPORTS)
    source = Path(playbill.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)

    def _local_bindings(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> set[str]:
        bound: set[str] = set()
        args = fn.args
        for a in [*args.posonlyargs, *args.args, *args.kwonlyargs]:
            bound.add(a.arg)
        if args.vararg:
            bound.add(args.vararg.arg)
        if args.kwarg:
            bound.add(args.kwarg.arg)

        class _B(ast.NodeVisitor):
            def visit_Import(self, n: ast.Import) -> None:
                for a in n.names:
                    bound.add(a.asname or a.name.split(".")[0])

            def visit_ImportFrom(self, n: ast.ImportFrom) -> None:
                for a in n.names:
                    bound.add(a.asname or a.name)

            def visit_Name(self, n: ast.Name) -> None:
                if isinstance(n.ctx, ast.Store):
                    bound.add(n.id)

            def visit_ExceptHandler(self, n: ast.ExceptHandler) -> None:
                if n.name:
                    bound.add(n.name)
                self.generic_visit(n)

            def visit_FunctionDef(self, n: ast.FunctionDef) -> None:
                if n is not fn:
                    bound.add(n.name)

            def visit_AsyncFunctionDef(self, n: ast.AsyncFunctionDef) -> None:
                if n is not fn:
                    bound.add(n.name)

            def visit_ClassDef(self, n: ast.ClassDef) -> None:
                bound.add(n.name)

        for stmt in fn.body:
            _B().visit(stmt)
        return bound

    def _ensured_names(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> set[str]:
        ensured: set[str] = set()
        for node in ast.walk(fn):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "_ensure"
            ):
                for arg in node.args:
                    if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                        ensured.add(arg.value)
        return ensured

    def _free_lazy_refs(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> set[str]:
        needed: set[str] = set()

        def _walk(node: ast.FunctionDef | ast.AsyncFunctionDef, outer: set[str]) -> None:
            local = outer | _local_bindings(node)

            class _V(ast.NodeVisitor):
                def visit_Name(self, n: ast.Name) -> None:
                    if isinstance(n.ctx, ast.Load) and n.id in lazy_names and n.id not in local:
                        needed.add(n.id)

                def visit_FunctionDef(self, n: ast.FunctionDef) -> None:
                    for d in [*n.args.defaults, *(x for x in n.args.kw_defaults if x)]:
                        self.visit(d)
                    for dec in n.decorator_list:
                        self.visit(dec)
                    _walk(n, local)

                visit_AsyncFunctionDef = visit_FunctionDef  # type: ignore[assignment]

                def visit_ClassDef(self, n: ast.ClassDef) -> None:
                    for b in n.bases:
                        self.visit(b)
                    for kw in n.keywords:
                        self.visit(kw.value)
                    for item in n.body:
                        if isinstance(item, ast.FunctionDef | ast.AsyncFunctionDef):
                            _walk(item, local)
                        else:
                            self.visit(item)

                def visit_AnnAssign(self, n: ast.AnnAssign) -> None:
                    if n.value is not None:
                        self.visit(n.value)

            for stmt in node.body:
                _V().visit(stmt)

        _walk(fn, set())
        return needed

    missing: dict[str, list[str]] = {}
    for node in tree.body:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            if node.name in {"_lazy", "_ensure", "__getattr__"}:
                continue
            unensured = sorted(_free_lazy_refs(node) - _ensured_names(node))
            if unensured:
                missing[node.name] = unensured
    assert missing == {}, f"Functions missing _ensure() for lazy imports: {missing}"


def test_contracts_exports_and_all_are_in_sync_and_resolve() -> None:
    import cruxible_client.contracts as contracts

    public_exports = {name for name in contracts._EXPORTS if not name.startswith("_")}
    assert public_exports <= set(contracts.__all__)
    for name in contracts.__all__:
        assert hasattr(contracts, name)


def test_lazy_contract_submodules_import_in_fresh_process_without_cycles() -> None:
    from concurrent.futures import ThreadPoolExecutor

    import cruxible_client.contracts as contracts

    # Every non-_root module backing a lazy export must import cleanly on its own
    # in a fresh Python process (catches captures <-> capture_layouts style cycles).
    submodules = sorted(
        {
            module_name
            for module_name, _attr in contracts._EXPORTS.values()
            if module_name != "cruxible_client.contracts._root"
        }
        | {
            "cruxible_client.contracts.procedures.extract",
            "cruxible_client.contracts.capture_contract_inputs",
            "cruxible_client.contracts.provider_installation",
            "cruxible_client.contracts.providers",
        }
    )
    assert len(submodules) > 20

    def _check_module(mod: str) -> tuple[str, int, str]:
        completed = subprocess.run(
            [sys.executable, "-c", f"import importlib; importlib.import_module({mod!r})"],
            capture_output=True,
            text=True,
        )
        return mod, completed.returncode, completed.stderr

    with ThreadPoolExecutor(max_workers=8) as pool:
        failures = [
            (mod, stderr) for mod, rc, stderr in pool.map(_check_module, submodules) if rc != 0
        ]
    assert not failures, f"fresh-process submodule import failures: {failures}"

    # Direct fresh-process top-level lazy imports of CaptureContractInputRecord & ProviderCatalog
    for symbol in ("CaptureContractInputRecord", "ProviderCatalog", "InstalledProvider"):
        completed = subprocess.run(
            [sys.executable, "-c", f"from cruxible_client.contracts import {symbol}"],
            capture_output=True,
            text=True,
        )
        assert completed.returncode == 0, f"failed importing {symbol}:\n{completed.stderr}"


def test_cruxible_client_public_method_type_hints_resolve_at_runtime() -> None:
    import inspect
    import typing

    from cruxible_client.transport.http import CruxibleClient

    public_methods = [
        (name, fn)
        for name, fn in inspect.getmembers(CruxibleClient, predicate=inspect.isfunction)
        if not name.startswith("_")
    ]
    assert public_methods
    for name, fn in public_methods:
        hints = typing.get_type_hints(fn)
        assert isinstance(hints, dict), name


def test_wrapping_playbill_server_call_runs_once_for_both_entry_points(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cruxible_core.cli.commands import playbill, read_commands

    seen: list[str] = []
    monkeypatch.setattr(read_commands, "_require_instance_id", lambda: "inst_test")
    monkeypatch.setattr(
        read_commands,
        "_dispatch_cli",
        lambda remote_fn, _local_fn, *, allow_local, command_name: (
            seen.append(f"dispatch:{command_name}"),
            "ok",
        )[1],
    )
    original = playbill._server_call

    def spy(operation, *, command_name: str):
        seen.append(f"spy:{command_name}")
        return original(operation, command_name=command_name)

    monkeypatch.setattr(playbill, "_server_call", spy)

    assert (
        read_commands._server_call(lambda client, instance_id: "unused", command_name="query")
        == "ok"
    )
    assert seen == ["spy:query", "dispatch:query"]

    seen.clear()
    assert playbill._server_call(lambda client, instance_id: "unused", command_name="audit") == "ok"
    assert seen == ["spy:audit", "dispatch:audit"]
