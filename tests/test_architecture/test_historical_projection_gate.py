"""dev.law/bounded-historical-projection-builds: every opt-in is reviewable."""

import ast
from pathlib import Path

_CORE = Path(__file__).resolve().parents[2] / "src/cruxible_core"

# Explicit historical endpoints with one bind. Measurement replay also needs
# the accepted dependency envelopes for all pins of the recorded plan.
_BUILDS = {
    ("runtime/instance.py", "fresh"),  # forwards the public flag or scoped target
    ("service/claims/claim_types.py", "service_get_playbill_claim_type"),
    ("service/claims/claims.py", "service_list_playbill_claims"),
    ("service/claims/policies.py", "service_playbill_policies_in_force"),
    ("service/claims/subjects.py", "service_get_playbill_subject"),
    ("service/discovery/coverage.py", "_accepted_evidence_inputs_v2"),
    ("service/discovery/coverage.py", "_retired_citation_window_inputs"),
    ("service/discovery/coverage.py", "coverage_claim_lines"),
    ("service/procedures/measurements.py", "_replay_measured_run"),
}

# Point-in-time requests whose nested lookups share one exact coordinate.
# The direct-ledger router authorizes only the projection branch, never a
# second coordinate encountered while assembling a card (e.g. a run's graph).
_SCOPES = {
    ("runtime/direct_ledger.py", "run_with_direct_ledger_fallback"),
    ("service/authoring/write_verbs.py", "build"),  # explicit --at slot comparison
    ("service/discovery/audit.py", "_service_playbill_audit"),
    ("service/discovery/backlinks.py", "service_playbill_backlinks"),
    ("service/discovery/next.py", "service_playbill_next"),
    ("service/discovery/next.py", "summarize_playbill_next"),
    ("service/discovery/orient.py", "service_playbill_orient"),
    ("service/discovery/query_definitions.py", "service_get_playbill_query_definition"),
    ("service/evidence/evidence.py", "service_evaluate_playbill_claim_verdict"),
    ("service/floor/floor.py", "service_export_playbill_floor"),
    ("service/floor/floor_delta.py", "service_playbill_floor_delta"),
    ("service/procedures/procedure_replay.py", "_load_historical_run_bundle"),
    ("service/procedures/procedure_replay.py", "_replay_playbill_procedure_run_readonly"),
    ("service/procedures/resolution_contracts.py", "service_resolution_contracts"),
}

_LOW_LEVEL_BINDS = {
    ("runtime/historical_projections.py", "bind_historical_projection"),
    ("runtime/instance.py", "_bind_accepted_projection"),
}

_HISTORICAL_READ_INTERNAL = {
    ("runtime/instance.py", ""),
    ("runtime/instance.py", "historical_read"),
    ("runtime/instance.py", "fresh"),
}

_SENSITIVE_NAMES = frozenset({"historical_read", "_HISTORICAL_READ", "bind_historical_projection"})


def test_historical_builds_require_a_literal_reviewed_opt_in() -> None:
    builds: set[tuple[str, str]] = set()
    scopes: set[tuple[str, str]] = set()
    low_level_binds: set[tuple[str, str]] = set()

    def _record_sensitive(name: str, path: str, function: str, lineno: int) -> None:
        if name == "bind_historical_projection":
            low_level_binds.add((path, function))
        elif name == "_HISTORICAL_READ":
            assert (path, function) in _HISTORICAL_READ_INTERNAL, (path, lineno, name)
        elif name == "historical_read":
            if (path, function) == ("runtime/instance.py", "historical_read"):
                return
            scopes.add((path, function))

    def visit(node: ast.AST, path: str, function: str = "") -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            function = node.name
            if node.name == "bind_historical_projection":
                low_level_binds.add((path, function))
        if isinstance(node, ast.Attribute) and node.attr in _SENSITIVE_NAMES:
            _record_sensitive(node.attr, path, function, node.lineno)
        elif isinstance(node, ast.Name) and node.id in _SENSITIVE_NAMES:
            _record_sensitive(node.id, path, function, node.lineno)
        if isinstance(node, ast.Call):
            name = getattr(node.func, "attr", getattr(node.func, "id", None))
            if name == "getattr" and len(node.args) >= 2:
                attr_arg = node.args[1]
                if (
                    isinstance(attr_arg, ast.Constant)
                    and isinstance(attr_arg.value, str)
                    and attr_arg.value in _SENSITIVE_NAMES
                ):
                    _record_sensitive(attr_arg.value, path, function, node.lineno)
            for keyword in node.keywords:
                if keyword.arg is None and name in {
                    "bind_accepted_projection",
                    "_bind_accepted_projection",
                }:
                    raise AssertionError((path, node.lineno, "opaque **kwargs"))
                if keyword.arg == "allow_historical_build":
                    value = keyword.value
                    assert isinstance(value, ast.Constant) and isinstance(value.value, bool), (
                        path,
                        node.lineno,
                    )
                    if value.value:
                        builds.add((path, function))
        for child in ast.iter_child_nodes(node):
            visit(child, path, function)

    for file in _CORE.rglob("*.py"):
        source = file.read_text(encoding="utf-8")
        if any(
            token in source
            for token in (
                "bind_accepted_projection",
                "allow_historical_build",
                "historical_read",
                "_HISTORICAL_READ",
                "bind_historical_projection",
            )
        ):
            visit(ast.parse(source), file.relative_to(_CORE).as_posix())
    assert builds == _BUILDS
    assert scopes == _SCOPES
    assert low_level_binds == _LOW_LEVEL_BINDS
