"""Historical nested invocation delegation verification (InvokeNode execution is retired)."""

from __future__ import annotations

from dataclasses import dataclass

from cruxible_client.contracts.artifacts import ArtifactIdentity, ArtifactPin
from cruxible_client.contracts.errors import ExecutionError
from cruxible_client.contracts.procedures.artifacts import AcceptedProcedure
from cruxible_client.contracts.procedures.models import (
    InvokeNode,
    ProcedureBudget,
    ProcedureDefinition,
    ProcedureHardCaps,
    caps_budget,
)
from cruxible_core.procedures.egress import EffectiveRungV1
from cruxible_core.procedures.execution import (
    ProcedureParentBindingV1,
    ProcedureRunAdmission,
)
from cruxible_core.procedures.reference_binding import resolved_pin


def _minimum(*values: int | None) -> int | None:
    present = [value for value in values if value is not None]
    return min(present) if present else None


def constrained_caps(child: ProcedureHardCaps, parent: ProcedureHardCaps) -> ProcedureHardCaps:
    fields = {
        name: _minimum(getattr(child, name), getattr(parent, name))
        for name in type(child).model_fields
        if name not in {"tag", "max_wall_clock"}
    }
    return ProcedureHardCaps.model_validate(
        {
            **fields,
            "max_wall_clock": min(
                (child.max_wall_clock, parent.max_wall_clock), key=lambda d: d.microseconds
            ),
        }
    )


def constrained_budget(
    child: ProcedureBudget,
    remaining: ProcedureBudget,
    caps: ProcedureHardCaps,
) -> ProcedureBudget:
    return ProcedureBudget(
        wall_clock=min(
            (child.wall_clock, remaining.wall_clock, caps.max_wall_clock),
            key=lambda d: d.microseconds,
        ),
        max_provider_calls=min(
            child.max_provider_calls, remaining.max_provider_calls, caps.max_provider_calls
        ),
        max_capture_bytes=min(
            child.max_capture_bytes, remaining.max_capture_bytes, caps.max_capture_bytes
        ),
        max_result_bytes=_minimum(
            child.max_result_bytes, remaining.max_result_bytes, caps.max_result_bytes
        ),
        max_items=_minimum(child.max_items, remaining.max_items, caps.max_items),
        max_read_rows=_minimum(child.max_read_rows, remaining.max_read_rows, caps.max_read_rows),
    )


@dataclass(frozen=True)
class ParentInvocationContext:
    """Reconstructed from a historical parent invocation for delegation verification."""

    admission: ProcedureRunAdmission
    accepted: AcceptedProcedure
    node: InvokeNode
    remaining: ProcedureBudget
    rung: EffectiveRungV1 | None

    @property
    def binding(self) -> ProcedureParentBindingV1:
        grandparent = self.admission.parent_binding
        return ProcedureParentBindingV1(
            parent_run_id=self.admission.run_id,
            parent_admission_digest=self.admission.admission_binding_digest,
            node_id=self.node.node_id,
            ancestors=(
                *(() if grandparent is None else grandparent.ancestors),
                ArtifactPin(
                    role="procedure",
                    target=self.accepted.procedure.identity,
                    artifact_digest=self.accepted.artifact_digest,
                ),
            ),
            activation_policies=(
                *(() if grandparent is None else grandparent.activation_policies),
                self.admission.activation_policy,
            ),
        )

    def verify(self, child: ProcedureRunAdmission, accepted: AcceptedProcedure) -> None:
        definition = accepted.procedure.definition
        caps = constrained_caps(definition.hard_caps, self.admission.hard_caps)
        if (
            child.parent_binding != self.binding
            or self.admission.procedure_identity != self.accepted.procedure.identity
            or self.admission.procedure_artifact_digest != self.accepted.artifact_digest
            or self.admission.definition_digest != self.accepted.procedure.definition_digest
            or not isinstance(self.accepted.procedure.definition, ProcedureDefinition)
            or self.node not in self.accepted.procedure.definition.nodes
            or self.node.procedure.target != accepted.procedure.identity
            or resolved_pin(self.accepted, self.node.procedure).artifact_digest
            != accepted.artifact_digest
            or child.accepted_coordinate != self.admission.accepted_coordinate
            or child.actor_context != self.admission.actor_context
            or child.invocation_origin != self.admission.invocation_origin
            or child.hard_caps != caps
            or child.budget
            != constrained_budget(caps_budget(definition.hard_caps), self.remaining, caps)
        ):
            raise ExecutionError("nested admission differs from its executing parent")
        for name in (
            "line_spec_digest",
            "occurrence_id",
            "sensitivity_policy_digest",
            "mandate_coordinate_digest",
            "calibration_coordinate_digest",
            "taint_labels",
            "epsilon_member",
        ):
            if getattr(child, name) != getattr(self.admission, name):
                raise ExecutionError("nested invocation changed inherited authority")
        if child.line_identity != self.admission.line_identity:
            raise ExecutionError("nested invocation changed its accepted Line")


@dataclass(frozen=True)
class ProcedureDelegation:
    """Verified historical parent frame proof for retained child runs."""

    context: ParentInvocationContext
    child: AcceptedProcedure

    def authority(self, admission: ProcedureRunAdmission) -> ArtifactPin:
        self.context.verify(admission, self.child)
        return self.context.binding.ancestors[0]


def authority_procedure(
    admission: ProcedureRunAdmission,
    delegation: ProcedureDelegation | None = None,
) -> ArtifactPin:
    if admission.parent_binding is not None:
        if delegation is None:
            raise ExecutionError("nested terminal requires verified parent delegation")
        return delegation.authority(admission)
    if delegation is not None:
        raise ExecutionError("standalone run cannot claim delegated authority")
    return ArtifactPin(
        role="procedure",
        target=admission.procedure_identity,
        artifact_digest=admission.procedure_artifact_digest,
    )


def authority_line(
    admission: ProcedureRunAdmission, delegation: ProcedureDelegation | None = None
) -> tuple[ArtifactIdentity | None, str | None]:
    """The exact Line a run's terminal authority comes from (ruling C3)."""

    authority_procedure(admission, delegation)
    return admission.line_identity, admission.line_spec_digest
