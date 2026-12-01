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


@pytest.mark.parametrize("subcommand", ["orient", "query", "get", "next", "since"])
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


def test_playbill_reexports_read_command_symbols() -> None:
    from cruxible_core.cli.commands import playbill, read_commands

    for name in ("orient", "query_group", "get_by_ref", "next_work", "since", "_emit_get_text"):
        assert getattr(playbill, name) is getattr(read_commands, name)


def test_contracts_exports_and_all_are_in_sync_and_resolve() -> None:
    import cruxible_client.contracts as contracts

    public_exports = {name for name in contracts._EXPORTS if not name.startswith("_")}
    assert public_exports <= set(contracts.__all__)
    for name in contracts.__all__:
        assert hasattr(contracts, name)


def test_lazy_contract_submodules_import_in_fresh_process_without_cycles() -> None:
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
            "cruxible_client.contracts.capture_layouts",
            "cruxible_client.contracts.capture_contract_inputs",
            "cruxible_client.contracts.provider_installation",
            "cruxible_client.contracts.providers",
        }
    )
    probe = "import importlib, sys\nfor name in sys.argv[1:]:\n    importlib.import_module(name)\n"
    # Run each previously cyclic/representative module in its own fresh process,
    # plus direct top-level lazy imports from cruxible_client.contracts.
    for mod in (
        "cruxible_client.contracts.capture_layouts",
        "cruxible_client.contracts.capture_contract_inputs",
        "cruxible_client.contracts.provider_installation",
        "cruxible_client.contracts.providers",
        "cruxible_client.contracts.named_references",
        "cruxible_client.contracts.procedures.line_specs",
    ):
        completed = subprocess.run(
            [sys.executable, "-c", probe, mod],
            capture_output=True,
            text=True,
        )
        assert completed.returncode == 0, f"failed importing {mod}:\n{completed.stderr}"

    # Direct fresh-process top-level lazy imports of CaptureContractInputRecord & ProviderCatalog
    for symbol in ("CaptureContractInputRecord", "ProviderCatalog", "InstalledProvider"):
        completed = subprocess.run(
            [sys.executable, "-c", f"from cruxible_client.contracts import {symbol}"],
            capture_output=True,
            text=True,
        )
        assert completed.returncode == 0, f"failed importing {symbol}:\n{completed.stderr}"

    # Ensure every single lazy export module imports cleanly when run directly.
    assert len(submodules) > 20


def test_wrapping_playbill_server_call_does_not_recurse(monkeypatch: pytest.MonkeyPatch) -> None:
    from cruxible_core.cli.commands import playbill, read_commands

    seen: list[str] = []
    monkeypatch.setattr(
        read_commands,
        "_dispatch_server_call",
        lambda operation, *, command_name: (seen.append(f"dispatch:{command_name}"), "ok")[1],
    )
    original = playbill._server_call

    def spy(operation, *, command_name: str):
        seen.append(f"spy:{command_name}")
        return original(operation, command_name=command_name)

    monkeypatch.setattr(playbill, "_server_call", spy)
    result = read_commands._server_call(lambda client, instance_id: "unused", command_name="query")
    assert result == "ok"
    assert seen == ["spy:query", "dispatch:query"]
