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
    ("service/procedures/resolution_contracts.py", "service_resolution_contracts"),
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
    ("service/floor/floor.py", "service_export_playbill_floor"),
    ("service/procedures/procedure_replay.py", "_load_historical_run_bundle"),
    ("service/procedures/procedure_replay.py", "_replay_playbill_procedure_run_readonly"),
    ("service/procedures/resolution_contracts.py", "service_resolution_contracts"),
}


def test_historical_builds_require_a_literal_reviewed_opt_in() -> None:
    builds: set[tuple[str, str]] = set()
    scopes: set[tuple[str, str]] = set()

    def visit(node: ast.AST, path: str, function: str = "") -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            function = node.name
        if isinstance(node, ast.Call):
            name = getattr(node.func, "attr", getattr(node.func, "id", None))
            if name == "historical_read":
                scopes.add((path, function))
            if name in {"bind_accepted_projection", "_bind_accepted_projection"}:
                for keyword in node.keywords:
                    assert keyword.arg is not None, (path, node.lineno, "opaque **kwargs")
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
        if "bind_accepted_projection" in source or "historical_read" in source:
            visit(ast.parse(source), file.relative_to(_CORE).as_posix())
    assert builds == _BUILDS
    assert scopes == _SCOPES
