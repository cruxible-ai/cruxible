"""The terminal lifecycle state gates every governed-write door, by inventory.

Decommission shipped enforced at four call sites: proposal submit, activation
and the inert body store. Approvals, attestations,
predictions, settlements, Procedure binds and Procedure/Line runs all still
landed durable writes into an instance that had stopped accepting them. The set
below is the declared write plane; adding a governed-write door without gating
it, or dropping a gate, has to move this inventory deliberately.

An authoring draft is on it too: creating an intent persists a record in the
exhaust, so a decommissioned instance refuses it rather than accumulating
drafts that can never be submitted. Creating one was the only coordinator door
gated at first, which left every draft that ALREADY existed fully mutable on a
dead instance -- its payload replaceable, its preflight recomputable, its
publication preparable, confirmable and abandonable. So the inventory now names
every coordinator method that persists, and names each one directly rather than
resting on the one it delegates to: a door that keeps its gate only because of
who it calls loses it silently the day it stops calling them.

Reads, replay, crash roll-forward and consumption exhaust are deliberately NOT
here: a decommissioned instance keeps serving what it already accepted, so the
observation and recovery planes stay open. That is why `get`, `resume`,
`status` and `list_pending` are absent even though the protocol roll-forward
they run can persist a transition: rolling an expectation forward to `expired`
is the instance describing what already happened to it, not a new intent.

The inventory equality below is a law over the GATED functions, and it can only
see the doors it already knows: it catches a gate removed and a gate added
undeclared, but a door ADDED with no gate leaves the observed set exactly as it
was. So the coordinator's persisting doors are derived independently, by
call-graph closure to `self.store.{create,transition,record_program_stamp,complete}`,
and every one of them has to be gated or declared above as roll-forward. That
is the half of "adding a governed-write door without gating it has to move this
inventory" the equality could not carry on its own.
"""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "src"
GATE_NAMES = frozenset({"require_writable", "_require_writable"})

COORDINATOR = "cruxible_core/authoring/coordinator.py"
COORDINATOR_CLASS = "AuthoringIntentCoordinator"
# The store calls that put a row in the authoring intent log. Reaching one
# of these, however many private helpers deep, is what makes a door PERSIST.
STORE_WRITES = frozenset({"create", "transition", "record_program_stamp", "complete"})

# Public coordinator methods that persist WITHOUT a gate, each declared here
# with the reason. Finalizing records an acceptance that already happened, which
# is the instance describing what happened to it, not a new intent; a
# decommissioned instance keeps serving what it accepted, so it stays open on
# purpose. Reads (get, list_pending, status) persist nothing since the
# publication protocol that rolled expectations forward on read was cut. A name
# is added here only for that reason -- a door that persists a new intent belongs
# in DECLARED_WRITE_GATES instead. Ending a closed proposal's intent is the same
# kind of record: the close already happened, and the intent only stops being
# handed back for re-authored content.
DECLARED_ROLL_FORWARD_DOORS = frozenset(
    {f"{COORDINATOR_CLASS}.finalize_completed", f"{COORDINATOR_CLASS}.end_closed"}
)

# module path -> the qualified names that refuse a decommissioned instance.
DECLARED_WRITE_GATES: dict[str, frozenset[str]] = {
    "cruxible_core/service/procedures/resolution_dispositions.py": frozenset(
        {"service_dispose_procedure_resolution"}
    ),
    "cruxible_core/service/procedures/line_dispatch.py": frozenset(
        {
            "service_enqueue_line_range",
            "service_enable_line",
            "service_disable_line",
            "service_stop_line_arm",
            "service_match_listening_lines",
            "service_dispatch_line",
        }
    ),
    "cruxible_core/service/procedures/provider_installation.py": frozenset(
        {"service_install_provider"}
    ),
    # Every inbox disposition records through one gated door.
    "cruxible_core/service/procedures/line_inbox.py": frozenset({"_record"}),
    "cruxible_core/runtime/instance.py": frozenset(
        {
            "PlaybillInstance.decommission",
            "PlaybillInstance.store_document_body",
            "PlaybillInstance.prepare_generation",
            "PlaybillInstance.stage_daemon_key",
            # Binding a mirror is operational rather than governed, but it
            # WRITES the descriptor and then publishes, and a decommissioned
            # instance accepts neither. Publishing itself stays open: it copies
            # state that is already accepted, which is exactly the observation
            # plane a dead instance keeps serving.
            "PlaybillInstance.clear_ledger_mirror",
            "PlaybillInstance.set_ledger_mirror",
        }
    ),
    "cruxible_core/authoring/coordinator.py": frozenset(
        {
            "AuthoringIntentCoordinator.create",
            "AuthoringIntentCoordinator.create_input",
            "AuthoringIntentCoordinator.replace_payload",
            "AuthoringIntentCoordinator.preflight",
            "AuthoringIntentCoordinator.compile",
            "AuthoringIntentCoordinator.compile_input",
            "AuthoringIntentCoordinator.compile_and_submit",
            "AuthoringIntentCoordinator.submit_input",
            "AuthoringIntentCoordinator.submit",
            # A dry run writes nothing, but it is the write's own path up to
            # the commit, so it refuses exactly where the write would.
            "AuthoringIntentCoordinator.preview",
            "AuthoringIntentCoordinator.preview_input",
        }
    ),
    # set, retire and write: one door that lowers onto the coordinator above.
    "cruxible_core/service/authoring/write_verbs.py": frozenset({"service_playbill_write"}),
    # repin: classified batch-repin door that lowers onto the coordinator above.
    "cruxible_core/service/authoring/repin.py": frozenset({"service_playbill_repin"}),
    # Both roads that register a block are writes: declaring one records that
    # this instance stands behind a marker, and releasing one withdraws that.
    "cruxible_core/service/proposals/publications.py": frozenset(
        {
            "service_declare_playbill_block",
            "service_depublish_playbill_block",
        }
    ),
    # A preview evaluates on submit's own path and writes nothing, but it
    # refuses exactly where the submission would.
    "cruxible_core/proposals/proposals.py": frozenset(
        {"ProposalService.submit", "ProposalService.preview"}
    ),
    "cruxible_core/service/authoring/documents.py": frozenset(
        {"service_submit_playbill_approval", "service_propose_compiler_upgrade"}
    ),
    # The attestation evidence step stores the Captures an attestation will
    # cite (D-R42); the append publishes the signed event.
    "cruxible_core/service/evidence/claim_attestations.py": frozenset(
        {"service_append_claim_attestation", "service_prepare_claim_attestation_evidence"}
    ),
    "cruxible_core/service/discovery/block_observations.py": frozenset(
        {"service_observe_playbill_blocks"}
    ),
    # Curation is served by no surface in 0.5.0; its rulings stay gated in the tree.
    "cruxible_core/service/discovery/curation.py": frozenset(
        {
            "service_overrule_playbill_curation",
            "service_suppress_playbill_curation",
            "service_unsuppress_playbill_curation",
            "service_accept_fixed_playbill_curation",
        }
    ),
    "cruxible_core/service/procedures/measurements.py": frozenset(
        {"service_measure_playbill_procedure"}
    ),
    "cruxible_core/service/procedures/predictions.py": frozenset(
        {"service_predict_playbill", "service_settle_playbill_prediction"}
    ),
    "cruxible_core/service/procedures/procedure_runs.py": frozenset(
        {
            "service_run_playbill_procedure",
            "service_run_playbill_line",
        }
    ),
    # Source capture admission writes a durable CAS envelope/body and trigger event.
    "cruxible_core/service/procedures/source_inputs.py": frozenset(
        {"service_admit_source_capture"}
    ),
    # A Runbook run is a sequence of Line runs and action fires.
    "cruxible_core/service/runbooks.py": frozenset({"service_run_runbook"}),
}


def _gated_functions(path: Path) -> set[str]:
    """Return the qualified names in one module that call the write gate."""

    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    gated: set[str] = set()
    stack: list[str] = []

    def walk(node: ast.AST) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                stack.append(child.name)
                walk(child)
                stack.pop()
                continue
            if (
                isinstance(child, ast.Call)
                and isinstance(child.func, ast.Attribute)
                and child.func.attr in GATE_NAMES
                and stack
            ):
                gated.add(".".join(stack))
            walk(child)

    walk(tree)
    return gated


def _coordinator_persisting_methods() -> set[str]:
    """Public coordinator methods that reach a store write, by call-graph closure.

    The inventory law below is an equality over the GATED functions, so it
    catches a gate removed and a gate added somewhere undeclared -- but a NEW
    door that persists and was never gated leaves the observed set unchanged
    and sails through. Deriving the persisting set independently is what closes
    that: a method persists if it names `self.store.<create|transition|
    record_program_stamp>` itself, or if it calls a sibling method that does,
    however many private helpers deep.
    """

    path = SOURCE / COORDINATOR
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    body = next(
        node.body
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == COORDINATOR_CLASS
    )
    methods = {
        node.name: node
        for node in body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }

    def _self_attributes(node: ast.AST) -> set[str]:
        """`self.<name>` anywhere under `node`."""

        return {
            item.attr
            for item in ast.walk(node)
            if isinstance(item, ast.Attribute)
            and isinstance(item.value, ast.Name)
            and item.value.id == "self"
        }

    def _writes_store(node: ast.AST) -> bool:
        """`self.store.<create|transition|record_program_stamp>` anywhere under `node`."""

        return any(
            item.attr in STORE_WRITES
            and isinstance(item.value, ast.Attribute)
            and item.value.attr == "store"
            and isinstance(item.value.value, ast.Name)
            and item.value.value.id == "self"
            for item in ast.walk(node)
            if isinstance(item, ast.Attribute)
        )

    writes_directly = {name: _writes_store(node) for name, node in methods.items()}
    calls_siblings = {name: _self_attributes(node) & set(methods) for name, node in methods.items()}

    def persists(name: str) -> bool:
        pending = [name]
        seen: set[str] = set()
        while pending:
            current = pending.pop()
            if current in seen:
                continue
            seen.add(current)
            if writes_directly.get(current, False):
                return True
            pending.extend(calls_siblings.get(current, set()))
        return False

    return {
        f"{COORDINATOR_CLASS}.{name}"
        for name in methods
        if not name.startswith("_") and persists(name)
    }


def test_every_coordinator_door_that_persists_is_gated_or_declared() -> None:
    persisting = _coordinator_persisting_methods()
    accounted = set(DECLARED_WRITE_GATES[COORDINATOR]) | DECLARED_ROLL_FORWARD_DOORS

    assert persisting, "the closure found no persisting coordinator door at all"
    assert persisting - accounted == set(), (
        "these public coordinator methods reach the intent log and neither "
        "refuse a decommissioned instance nor stand declared as roll-forward "
        "doors, so a dead instance would accept a new intent through them"
    )
    assert DECLARED_ROLL_FORWARD_DOORS <= persisting, (
        "a declared roll-forward door no longer persists; drop it from the "
        "declaration rather than leaving a stale exemption standing"
    )


def test_the_declared_write_plane_is_exactly_the_gated_one() -> None:
    observed = {
        str(path.relative_to(SOURCE)): gated
        for path in sorted(SOURCE.rglob("*.py"))
        if (gated := _gated_functions(path))
    }

    assert observed == {module: set(names) for module, names in DECLARED_WRITE_GATES.items()}


def test_the_gate_is_the_first_statement_of_every_served_write_door() -> None:
    """A gate after the work is not a gate: the refusal must precede the write."""

    for module, names in DECLARED_WRITE_GATES.items():
        path = SOURCE / module
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for name in names:
            scope = tree.body
            for part in name.split("."):
                matches = [
                    item
                    for item in scope
                    if isinstance(item, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
                    and item.name == part
                ]
                assert len(matches) == 1, f"{module}:{name} is not uniquely defined"
                node = matches[0]
                scope = node.body
            assert isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            body = list(node.body)
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                body = body[1:]  # the docstring
            assert body, f"{module}:{node.name} has no body"
            first = body[0]
            assert isinstance(first, ast.Expr), f"{module}:{node.name} does not gate first"
            call = first.value
            assert isinstance(call, ast.Call), f"{module}:{node.name} does not gate first"
            assert isinstance(call.func, ast.Attribute), f"{module}:{node.name} does not gate first"
            assert call.func.attr in GATE_NAMES, f"{module}:{node.name} does not gate first"
