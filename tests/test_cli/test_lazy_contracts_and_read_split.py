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
