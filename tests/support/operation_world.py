"""Provider operations, slotted Procedures and Lines over them, for B2 tests.

A world holds two B1 Contracts (``test.value@1`` and ``test.refusal@1``), the
capabilities over ``test.value@1 -> test.value@1`` (``test.compute`` for each
effect), a provider build serving ``compute: test.value@1 -> test.value@1
(pure)``, a Procedure whose one Call names slot ``compute`` with capability
``test.compute@1``, and a Line binding it. Every artifact is authored and
accepted through the ordinary lowering and proposal path; providers run through
a fake operator.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from cruxible_client.contracts.authoring.inputs import (
    LineInput,
    ProcedureInput,
    lower_authoring_input,
)
from cruxible_client.contracts.procedures.authored import CallStep, ProcedureSpec
from cruxible_client.contracts.provider_execution import (
    ProviderEgressObservation,
    VerifiedProviderBinding,
)
from cruxible_client.contracts.provider_operations import operation_signature_digest
from cruxible_client.contracts.provider_registration import DeclaredOperation
from cruxible_client.contracts.providers import (
    AcceptedProvider,
    NamedProviderBuild,
    ProviderDistributionRef,
    ProviderImplementationManifest,
    ProviderLocalDistributionPin,
    ProviderLocalEnvBackendPin,
    ProviderRuntimeManifest,
    provider_path,
    render_provider,
)
from cruxible_client.contracts.shapes import (
    Contract,
    contract_path,
    render_contract,
)
from cruxible_core.providers.provider_local_runtime import (
    BoundLocalProviderV1,
    ProviderDriverOutcomeV1,
)
from cruxible_core.providers.provider_runtime_contract import ProviderRuntimeResultEnvelope
from tests.support.declared_operations import declared_operation, registration_document
from tests.support.procedures import procedure_limits, procedure_spec, ref

NOW = datetime(2026, 10, 29, 12, 0, tzinfo=UTC)
PROCEDURE = "test.slotted"
LINE = "test.slotted-line"

VALUE = Contract.model_validate(
    {"name": "test.value", "version": 1, "fields": {"value": {"type": "int"}}}
)
REFUSAL = Contract.model_validate(
    {"name": "test.refusal", "version": 1, "fields": {"reason": {"type": "string"}}}
)


def compute_capability(effect: str = "pure") -> Any:
    """The fixture capability over ``test.value@1 -> test.value@1`` with ``effect``."""

    from tests.support.capabilities import capability

    suffix = {"pure": "", "external_read": "-read", "external_mutation": "-mutation"}[effect]
    return capability("test.compute" + suffix, in_=VALUE, out=VALUE, effect=effect)


def compute_slot(effect: str = "pure", *, may_truncate: bool = False) -> dict[str, Any]:
    """The authored slot naming :func:`compute_capability` for ``effect``."""

    from tests.support.capabilities import slot

    return slot(compute_capability(effect), may_truncate=may_truncate)


def contract_files(*contracts: Contract) -> dict[str, bytes]:
    """The tree files of ``contracts``; by default the fixture Contracts and the
    ``test.compute`` capabilities over them. ``workspace.file@1`` is not here: a
    world takes it from the instance (:func:`world`)."""

    from tests.support.capabilities import capability_files

    if contracts:
        return {contract_path(item.name, item.version): render_contract(item) for item in contracts}
    return {
        **{
            contract_path(item.name, item.version): render_contract(item)
            for item in (VALUE, REFUSAL)
        },
        **capability_files(
            *(
                compute_capability(effect)
                for effect in ("pure", "external_read", "external_mutation")
            )
        ),
    }


def pinned(spelling: str) -> str:
    """``name@N`` with the exact digest of the fixture Contract it names."""

    for contract in (VALUE, REFUSAL):
        if spelling == f"{contract.name}@{contract.version}":
            return spelling
    raise KeyError(spelling)


def operation(
    name: str = "compute",
    *,
    effect: str = "pure",
    refusals: Mapping[str, bool] | None = None,
    entrypoint: str = "demo.runtime:Provider",
    signature: tuple[str, str] = ("test.value@1", "test.value@1"),
    serves: tuple[str, ...] | None = None,
    secrets: tuple[Mapping[str, object], ...] = (),
) -> DeclaredOperation:
    """One unpinned operation (``signature`` = in, out); ``refusals`` maps code -> absorbable.

    ``serves`` defaults to the fixture capability over ``test.value@1`` for the
    operation's effect (:func:`compute_capability`) when ``signature`` is that
    one, else to the operation's own name.
    """

    if serves is None:
        serves = (
            (compute_capability(effect).name,)
            if signature == ("test.value@1", "test.value@1")
            else (name,)
        )
    return declared_operation(
        {
            "name": name,
            "serves": sorted(set(serves), key=lambda item: item.encode("utf-8")),
            "in": signature[0],
            "out": signature[1],
            "effect": effect,
            "refusals": {
                code: {"contract": "test.refusal@1", "absorbable": absorbable}
                for code, absorbable in (refusals or {}).items()
            },
            **({"secrets": [dict(item) for item in secrets]} if secrets else {}),
            "entrypoint": entrypoint,
        }
    )


def _carried_pool() -> tuple[Contract, ...]:
    """The Contracts a fixture build may carry copies of."""

    from cruxible_client.contracts.workspace_file import workspace_file_contracts

    return (VALUE, REFUSAL, *workspace_file_contracts())  # type: ignore[arg-type]


def operation_build(
    *,
    provider_id: str = "demo-provider",
    build: str = "a",
    operations: tuple[DeclaredOperation, ...] | None = None,
    contracts: tuple[Contract, ...] = (),
    endpoints: tuple[str, ...] = (),
    extras: tuple[str, ...] = (),
) -> NamedProviderBuild:
    """One provider build declaring ``operations`` (pinned), as an install lowers it.

    ``endpoints`` and ``extras`` go on every entrypoint's manifest row.

    The build carries exactly the Contracts its operations reach, taken from
    the fixture Contracts, the ``workspace.file`` ones and ``contracts``.

    ``build`` varies the wheel digest, so each value is a distinct build of the
    same provider name.
    """

    served = operations or (operation(),)
    entrypoints = sorted({item.entrypoint for item in served})
    manifest = ProviderRuntimeManifest(
        provider_id=provider_id,
        distribution=ProviderDistributionRef(name=provider_id, version="1.0.0"),
        supported_protocol_majors=(2,),
        implementations=tuple(
            ProviderImplementationManifest(
                entrypoint=entry,
                backends=("local_env",),
                declared_endpoints=endpoints,
                requires_extras=extras,
                deterministic=True,
            )
            for entry in entrypoints
        ),
    )
    document = registration_document(manifest, served, (*contracts, *_carried_pool()))
    return document.provider_definition(
        distribution=ProviderLocalDistributionPin(
            name=provider_id,
            version="1.0.0",
            filename=f"{provider_id.replace('-', '_')}-1.0.0-py3-none-any.whl",
            sha256="sha256:" + (build * 64)[:64],
        ),
        local_env=ProviderLocalEnvBackendPin(
            lock_sha256="sha256:" + "b" * 64,
            materialization_digests={
                "+".join(("linux-cp311", *sorted(extras))): "sha256:" + "c" * 64
            },
        ),
        control_domain=provider_id,
        operations=document.pinned_operations(),
    )


def build_files(build: NamedProviderBuild) -> dict[str, bytes]:
    return {provider_path(build.identity.name): render_provider(build)}


def slotted_spec(
    *,
    name: str = PROCEDURE,
    effect: str = "pure",
    description: str | None = None,
) -> ProcedureSpec:
    """One Call through slot ``compute`` (capability ``test.compute``, any effect).

    Its ``value`` is a parameter: a Line (or a direct run's ``parameters``)
    supplies it.
    """

    return procedure_spec(
        procedure=name,
        description=description,
        params={"value": "int"},
        output={"value": "int"},
        slots={"compute": compute_slot(effect)},
        steps=[CallStep(call="result", slot="compute", input={"value": ref("$params.value")})],
        returns="result",
        hard_caps=procedure_limits(provider_calls=1),
    )


@dataclass
class Invoker:
    """A fake provider process: answers with ``output`` or a typed refusal.

    ``incomplete_captures`` is the result's generic word that the named
    ``list<capture<...>>`` fields are missing members.
    """

    output: Callable[[Any], dict[str, Any]] = lambda context: {"value": context.input["value"] + 1}
    refusal: tuple[str, dict[str, Any]] | None = None
    contexts: list[Any] = field(default_factory=list)
    incomplete_captures: list[str] = field(default_factory=list)

    def bind_provider(self, *, occurrence):  # type: ignore[no-untyped-def]
        return BoundLocalProviderV1(
            binding=occurrence.local_execution,
            interpreter_path=Path("/portable/provider"),
        )

    def invoke_provider(  # type: ignore[no-untyped-def]
        self, *, occurrence, context, invocation_id, bound, deadline
    ) -> ProviderDriverOutcomeV1:
        del occurrence, invocation_id, deadline
        self.contexts.append(context)
        if self.refusal is not None:
            code, detail = self.refusal
            envelope = ProviderRuntimeResultEnvelope.model_validate(
                {
                    "protocol_version": "2.0",
                    "run_id": context.run_id,
                    "status": "refused",
                    "refusal": {"code": code, "message": "refused", "detail": detail},
                }
            )
        else:
            envelope = ProviderRuntimeResultEnvelope(
                protocol_version="2.0",
                run_id=context.run_id,
                status="ok",
                output=self.output(context),
                incomplete_captures=self.incomplete_captures,
            )
        return ProviderDriverOutcomeV1(
            envelope=envelope,
            stderr="",
            duration_seconds=0.001,
            egress=ProviderEgressObservation(observer_backend="test", observer_grade="attribution"),
            verified_binding=bound.binding,
        )


class Operator:
    """A ProviderRuntimeOperator whose deployments are already materialized."""

    def __init__(
        self,
        invoker: Invoker | None = None,
        secret_resolvers: Any | None = None,
    ) -> None:
        self.invoker = invoker or Invoker()
        self.secret_resolvers = secret_resolvers

    def invoker_for(self, instance, *, accepted_oid, pins=()):  # type: ignore[no-untyped-def]
        del instance, accepted_oid, pins
        return self.invoker

    def admit_secret_plan(self, slot_secrets: Mapping[str, Any]) -> Any:
        from cruxible_client.contracts.provider_execution import ProviderSecretResolutionPlan

        if not slot_secrets:
            return ProviderSecretResolutionPlan()
        if self.secret_resolvers is None:
            from cruxible_core.providers.provider_process_leases import ProviderLocalRuntimeRefused

            raise ProviderLocalRuntimeRefused(
                "secret_resolver_not_installed",
                "No secret resolver is configured on the test Operator.",
            )
        return self.secret_resolvers.build_plan(slot_secrets)

    def validate_secret_plan(self, plan: Any) -> None:
        if not plan.references:
            return
        if self.secret_resolvers is None:
            from cruxible_core.providers.provider_process_leases import ProviderLocalRuntimeRefused

            raise ProviderLocalRuntimeRefused(
                "secret_resolver_not_installed",
                "No secret resolver is configured on the test Operator.",
            )
        self.secret_resolvers.validate_plan(plan, check_availability=True)

    def admit_line_provider(  # type: ignore[no-untyped-def]
        self,
        accepted_provider: AcceptedProvider,
        bound: DeclaredOperation,
        implementation_digest: str,
        *,
        eligible_environment_pin_keys,
    ) -> VerifiedProviderBinding:
        del eligible_environment_pin_keys
        implementation = next(
            item
            for item in accepted_provider.provider.implementations
            if item.implementation_digest == implementation_digest
        )
        return VerifiedProviderBinding(
            provider_artifact_digest=accepted_provider.artifact_digest,
            operation=bound.name,
            operation_signature_digest=operation_signature_digest(bound.signature()),
            implementation_digest=implementation_digest,
            deployment_digest="sha256:" + "a" * 64,
            materialization_digest=implementation.materialization_references[
                0
            ].materialization_digest,
            environment_manifest_digest="sha256:" + "b" * 64,
            entrypoint=bound.entrypoint,
        )


def actor() -> Any:
    from cruxible_core.governance.actor_context import GovernedActorContext

    return GovernedActorContext(
        actor_type="human_user",
        actor_id="owner",
        org_id="test",
        operation_id="b2-operations",
        timestamp=NOW,
    )


def author(instance: Any, payload: Any, *, name: str) -> dict[str, bytes]:
    """Lower one authoring input at the head and accept every path it changes."""

    from cruxible_core.authoring.coordinator import AuthoringIntentCoordinator
    from cruxible_core.authoring.lowering import lower_authoring
    from cruxible_core.proposals.proposals import AuthenticatedActor
    from tests.core_support._identity_support import accept_tree

    coordinator = AuthoringIntentCoordinator.for_instance(instance)
    intent = coordinator.create(
        actor=AuthenticatedActor(actor_id="owner"),
        payload=lower_authoring_input(payload),
        # A distinct instant per call: the same payload authored again is a new intent.
        canonical_timestamp="2026-10-29T11:00:00.000000Z",
    ).intent
    lowered = lower_authoring(instance, intent=intent, actor_id="owner")
    changed = dict(lowered.changed_members)
    if changed:
        accept_tree(instance, changed, name=name)
    return changed


def author_procedure(instance: Any, spec: ProcedureSpec, *, name: str = "procedure") -> bytes:
    from cruxible_client.contracts.procedures.artifacts import procedure_path

    changed = author(instance, ProcedureInput(kind="procedure", spec=spec), name=name)
    return changed[procedure_path(spec.procedure)]


def author_line(
    instance: Any,
    *,
    name: str = LINE,
    procedure: str = PROCEDURE,
    bindings: Mapping[str, str] | None = None,
    secrets: Mapping[str, Mapping[str, object]] | None = None,
    parameters: Mapping[str, object] | None = None,
    max_authority: str | None = None,
    acquisition: Mapping[str, Mapping[str, object]] | None = None,
    findings: dict[str, object] | None = None,
    occurrence_epoch: int = 1,
    label: str = "line",
) -> dict[str, bytes]:
    return author(
        instance,
        LineInput.model_validate(
            {
                "kind": "line",
                "name": name,
                "procedure_name": procedure,
                "bindings": dict(bindings or {}),
                **(
                    {"secrets": {slot: dict(refs) for slot, refs in secrets.items()}}
                    if secrets
                    else {}
                ),
                "acquisition": dict(acquisition or {}),
                "findings": findings or {},
                "parameters": {"value": 1} if parameters is None else dict(parameters),
                "max_authority": max_authority,
                "occurrence_epoch": occurrence_epoch,
            }
        ),
        name=label,
    )


def world(tmp_path: Path, *builds: NamedProviderBuild) -> Any:
    """An instance holding the fixture Contracts and ``builds``."""

    from tests.core_support._identity_support import accept_tree
    from tests.core_support._support import initialize_local
    from tests.support.capabilities import ensure_workspace_file_capability

    instance, _owner = initialize_local(tmp_path)
    files = contract_files()
    for build in builds or (operation_build(),):
        files.update(build_files(build))
    accept_tree(instance, files, name="operations")
    ensure_workspace_file_capability(instance)
    return instance


__all__ = [
    "LINE",
    "NOW",
    "PROCEDURE",
    "REFUSAL",
    "VALUE",
    "Invoker",
    "Operator",
    "actor",
    "author",
    "author_line",
    "author_procedure",
    "build_files",
    "compute_capability",
    "compute_slot",
    "contract_files",
    "operation",
    "operation_build",
    "pinned",
    "slotted_spec",
    "world",
]
