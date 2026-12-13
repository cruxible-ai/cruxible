"""Historical nested run delegation recovery (live InvokeNode execution is retired)."""

from __future__ import annotations

from typing import Any

from cruxible_client.contracts.artifacts import ArtifactIdentity
from cruxible_client.contracts.errors import ExecutionError
from cruxible_client.contracts.procedures.artifacts import (
    AcceptedProcedure,
    parse_procedure,
)
from cruxible_client.contracts.procedures.models import (
    InvokeNode,
    ProcedureBudget,
)
from cruxible_core.errors import RequestRefusedError
from cruxible_core.exhaust.payloads import UnavailablePayload, read_payload
from cruxible_core.indexes.typed_state import OWNER_BY_IDENTITY_KIND
from cruxible_core.procedures.execution import (
    ProcedureRunAdmission,
    procedure_node_pin_sets,
)
from cruxible_core.procedures.nested import (
    ParentInvocationContext,
    ProcedureDelegation,
    constrained_budget,
)
from cruxible_core.procedures.reference_binding import (
    recorded_slot_bindings,
    replay_procedure_references,
    resolved_pin,
)
from cruxible_core.runtime.instance import PlaybillInstance


def retained_delegation(
    instance: PlaybillInstance, admission: ProcedureRunAdmission
) -> ProcedureDelegation | UnavailablePayload:
    """Rebuild delegation from a retained historical parent call."""
    from cruxible_core.procedures.execution import read_admission_payload
    from cruxible_core.service.procedures.procedure_runs import (
        ProcedureRunRecoveryRequired,
        _records_for_run,
    )
    from cruxible_core.storage.cas import BodyAccessContext

    binding = admission.parent_binding
    if binding is None:
        raise ProcedureRunRecoveryRequired("Nested recovery requires a delegation binding")
    records = _records_for_run(instance, binding.parent_run_id)
    access = BodyAccessContext(principal_id="nested-recovery", can_read_body=True)
    bodies = instance.body_store()
    admissions = []
    calls = []
    for row in records:
        if row.record.event_kind == "admission_bound":
            bound = read_admission_payload(bodies, row.record.payload_digest, access=access)
            if isinstance(bound, UnavailablePayload):
                return bound
            admissions.append(bound.admission)
            continue
        payload = read_payload(bodies, row.record.payload_digest, access=access)
        if isinstance(payload, UnavailablePayload):
            return payload
        if (
            row.record.event_kind == "child_invocation"
            and isinstance(payload, dict)
            and payload.get("verdict") == "started"
            and payload.get("node_id") == binding.node_id
        ):
            calls.append(payload)
    if len(admissions) != 1 or len(calls) != 1:
        raise ProcedureRunRecoveryRequired(
            "Nested recovery requires one retained parent invocation"
        )
    parent = admissions[0]
    if parent.admission_binding_digest != binding.parent_admission_digest:
        raise ProcedureRunRecoveryRequired("Nested recovery names another parent admission")
    instance.resolve_accepted_coordinate(
        git_oid=parent.accepted_coordinate.git_oid,
        semantic_root=parent.accepted_coordinate.semantic_root,
        generation_root=parent.accepted_coordinate.generation_root,
        compiler_digest=parent.accepted_coordinate.compiler_digest,
    )

    def version(run: ProcedureRunAdmission) -> AcceptedProcedure:
        found = instance.accepted_artifact_version(
            run.accepted_coordinate, run.procedure_artifact_digest, family="procedures/"
        )
        if found is None:
            raise ProcedureRunRecoveryRequired("Recorded Procedure bytes are unavailable")
        path, raw = found
        authored = AcceptedProcedure(
            path=path,
            procedure=parse_procedure(raw, path=path),
            artifact_digest=run.procedure_artifact_digest,
        )

        def exact(identity: ArtifactIdentity, digest: str) -> tuple[Any, str] | None:
            owner = OWNER_BY_IDENTITY_KIND.get(identity.kind)
            if owner is None:
                return None
            location = instance.accepted_artifact_version(
                run.accepted_coordinate, digest, family=owner.table.replace("_", "-") + "/"
            )
            if location is None:
                return None
            member_path, body = location
            from cruxible_core.claims.closure import parse_dependency_artifact

            state = parse_dependency_artifact(member_path, body)
            if state is None or state.identity != identity or state.artifact_digest != digest:
                return None
            return owner.parse(body, path=member_path), digest

        try:
            replayed = replay_procedure_references(
                authored,
                pins=run.full_pins,
                lookup_exact=exact,
                bindings=recorded_slot_bindings(run.resolved_provider_bindings, run.full_pins),
            )
            if (
                replayed.procedure.pins != run.full_pins
                or procedure_node_pin_sets(replayed) != run.node_pin_sets
            ):
                raise ExecutionError("Recorded admission pins do not reproduce the execution plan")
            return replayed
        except (ExecutionError, RequestRefusedError) as exc:
            raise ProcedureRunRecoveryRequired(
                f"{ProcedureRunRecoveryRequired.code}: recorded bindings cannot reproduce "
                f"Procedure {run.procedure_identity.qualified}: {exc}"
            ) from exc

    accepted = version(parent)
    child = version(admission)
    node = next(
        (
            node
            for node in accepted.procedure.definition.nodes
            if isinstance(node, InvokeNode) and node.node_id == binding.node_id
        ),
        None,
    )
    if not isinstance(node, InvokeNode) or calls[0].get("procedure") != resolved_pin(
        accepted, node.procedure
    ).model_dump(mode="json"):
        raise ProcedureRunRecoveryRequired("Nested recovery has no matching accepted Invoke node")
    remaining = ProcedureBudget.model_validate(calls[0].get("remaining_budget"))
    if constrained_budget(parent.budget, remaining, parent.hard_caps) != remaining:
        raise ProcedureRunRecoveryRequired("Nested recovery exceeds the parent budget")
    delegation = ProcedureDelegation(
        ParentInvocationContext(parent, accepted, node, remaining, None), child
    )
    try:
        delegation.authority(admission)
    except ExecutionError as exc:
        raise ProcedureRunRecoveryRequired(
            f"{ProcedureRunRecoveryRequired.code}: recorded child authority does not reproduce "
            f"its parent delegation: {exc}"
        ) from exc
    if parent.parent_binding is not None:
        retained = retained_delegation(instance, parent)
        if isinstance(retained, UnavailablePayload):
            return retained
    return delegation
