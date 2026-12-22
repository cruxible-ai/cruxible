"""Frozen provider-execution records shared by the client and Cruxible core."""

from __future__ import annotations

import re
import unicodedata
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from cruxible_client.contracts.canonical import (
    Sha256Value,
    normalize_canonical,
    typed_digest,
    validate_sha256_tagged,
)
from cruxible_client.contracts.capabilities import CapabilityRef, is_reserved_capability_name
from cruxible_client.contracts.capability_fit import FitKind
from cruxible_client.contracts.shapes import Contract

if TYPE_CHECKING:
    # ``provider_registration`` reaches ``captures``, which imports this module:
    # the occurrence plan resolves the operation model once ``providers`` loads
    # (``ProviderExternalOccurrencePlan.model_rebuild`` there).
    from cruxible_client.contracts.provider_registration import DeclaredOperation


class _StrictProviderExecutionModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


def _digest(value: str | None) -> str | None:
    if value is not None:
        Sha256Value.from_tagged(value)
    return value


_SECRET_RESOLVER_KIND_RE = re.compile(r"^[a-z][a-z0-9_.-]{0,63}$")


class ProviderSecretReference(_StrictProviderExecutionModel):
    tag: Literal["playbill-provider-secret-reference-v1"] = "playbill-provider-secret-reference-v1"
    realm: str
    name: str
    epoch: str
    purpose: str = ""
    resolver_kind: str | None = Field(default=None, exclude_if=lambda value: value is None)

    @field_validator("realm", "name", "epoch")
    @classmethod
    def _identifier(cls, value: str) -> str:
        if (
            not value
            or any(part in value for part in ("/", "\\", "\x00"))
            or value
            in {
                ".",
                "..",
            }
        ):
            raise ValueError("secret reference components must be plain nonempty names")
        if unicodedata.normalize("NFC", value) != value:
            raise ValueError("secret reference components must be Unicode NFC-normalized")
        return value

    @field_validator("resolver_kind")
    @classmethod
    def _resolver_kind(cls, value: str | None) -> str | None:
        if value is not None and _SECRET_RESOLVER_KIND_RE.fullmatch(value) is None:
            raise ValueError(
                f"secret resolver_kind {value!r} is not a canonical lowercase identifier"
            )
        return value

    @property
    def ref(self) -> str:
        return f"{self.realm}/{self.name}"


class ProviderSecretBindingIdentity(_StrictProviderExecutionModel):
    tag: Literal["playbill-provider-secret-binding-identity-v1"] = (
        "playbill-provider-secret-binding-identity-v1"
    )
    realm: str
    name: str

    @field_validator("realm", "name")
    @classmethod
    def _identifier(cls, value: str) -> str:
        if (
            not value
            or any(part in value for part in ("/", "\\", "\x00"))
            or value
            in {
                ".",
                "..",
            }
        ):
            raise ValueError("secret binding components must be plain nonempty names")
        if unicodedata.normalize("NFC", value) != value:
            raise ValueError("secret binding components must be Unicode NFC-normalized")
        return value


PROVIDER_SECRET_BINDING_IDENTITY_DOMAIN = "playbill-provider-secret-binding-identity-v1"


def provider_secret_binding_identity_digest(
    identity: ProviderSecretBindingIdentity,
) -> str:
    payload = identity.model_dump(mode="json")
    payload.pop("tag")
    return typed_digest(
        Sha256Value,
        PROVIDER_SECRET_BINDING_IDENTITY_DOMAIN,
        payload,
    ).tagged


class ProviderSecretReceiptReference(_StrictProviderExecutionModel):
    """Non-identifying custody reference committed by an invocation receipt."""

    tag: Literal["playbill-provider-secret-receipt-reference-v1"] = (
        "playbill-provider-secret-receipt-reference-v1"
    )
    binding_identity_digest: str
    purpose: str = ""

    _binding_digest = field_validator("binding_identity_digest")(_digest)


_SECRET_SLOT_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")


class ProviderSecretResolutionPlan(_StrictProviderExecutionModel):
    tag: Literal["playbill-provider-secret-resolution-plan-v1"] = (
        "playbill-provider-secret-resolution-plan-v1"
    )
    references: tuple[ProviderSecretReference, ...] = ()
    binding_identity_digests: tuple[str, ...] = ()
    #: Optional mapping from declared operation secret slot name -> custody ``realm/name``.
    #: Omitted when empty so legacy plans keep identical bytes; when present, the child
    #: secret channel keys ``ProviderRunContext.secrets`` by declared slot name rather than
    #: leaking operator custody paths.
    slot_bindings: dict[str, str] = Field(default_factory=dict, exclude_if=lambda value: not value)

    @field_validator("references")
    @classmethod
    def _references(
        cls, value: tuple[ProviderSecretReference, ...]
    ) -> tuple[ProviderSecretReference, ...]:
        expected = tuple(sorted(value, key=lambda item: (item.realm.encode(), item.name.encode())))
        keys = tuple((item.realm, item.name) for item in value)
        if value != expected or len(keys) != len(set(keys)):
            raise ValueError("secret references must be binding-sorted and unique")
        return value

    @field_validator("binding_identity_digests")
    @classmethod
    def _digests(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if value != tuple(sorted(set(value), key=lambda item: item.encode("ascii"))):
            raise ValueError("secret binding identity digests must be sorted and unique")
        for item in value:
            _digest(item)
        return value

    @field_validator("slot_bindings")
    @classmethod
    def _slot_bindings(cls, value: dict[str, str]) -> dict[str, str]:
        for slot in value:
            if not _SECRET_SLOT_NAME_RE.fullmatch(slot):
                raise ValueError(
                    f"secret slot name {slot!r} is not a canonical lowercase identifier"
                )
        return dict(sorted(value.items(), key=lambda item: item[0].encode("utf-8")))

    @model_validator(mode="after")
    def _correspondence(self) -> ProviderSecretResolutionPlan:
        expected = tuple(
            sorted(
                (
                    provider_secret_binding_identity_digest(
                        ProviderSecretBindingIdentity(realm=item.realm, name=item.name)
                    )
                    for item in self.references
                ),
                key=lambda item: item.encode("ascii"),
            )
        )
        if self.binding_identity_digests != expected:
            raise ValueError("secret plan identity digests do not reproduce its references")
        if self.slot_bindings:
            known_refs = {item.ref for item in self.references}
            unknown = sorted(set(self.slot_bindings.values()) - known_refs)
            if unknown:
                raise ValueError(f"slot_bindings references unknown secret ref(s): {unknown}")
        return self


class ProviderBudgetTranslation(_StrictProviderExecutionModel):
    """Provider budget window selected at admission.

    ``remaining_wall_clock_microseconds``, ``procedure_wall_clock_microseconds``,
    ``hard_cap_wall_clock_microseconds``, and ``runtime_wall_clock_seconds`` all
    read VALIDITY WINDOW.
    """

    tag: Literal["playbill-provider-budget-translation-v1"] = (
        "playbill-provider-budget-translation-v1"
    )
    remaining_wall_clock_microseconds: int = Field(ge=0)
    procedure_wall_clock_microseconds: int = Field(ge=1)
    hard_cap_wall_clock_microseconds: int = Field(ge=1)
    runtime_wall_clock_seconds: int = Field(ge=1)
    procedure_output_bytes_cap: int | None = Field(default=None, ge=1)
    hard_output_bytes_cap: int | None = Field(default=None, ge=1)
    policy_output_bytes_cap: int = Field(ge=1)
    runtime_output_bytes_cap: int = Field(ge=1)
    max_provider_calls: int = Field(ge=0)
    max_items: int | None = Field(default=None, ge=1)
    result_bytes_cap: int = Field(ge=1)
    cost_units: None = None

    @model_validator(mode="after")
    def _winning_caps(self) -> ProviderBudgetTranslation:
        if (
            self.runtime_wall_clock_seconds
            != min(
                self.remaining_wall_clock_microseconds,
                self.procedure_wall_clock_microseconds,
                self.hard_cap_wall_clock_microseconds,
            )
            // 1_000_000
        ):
            raise ValueError("provider wall-clock translation does not reproduce")
        output_candidates = [self.policy_output_bytes_cap]
        if self.hard_output_bytes_cap is not None:
            output_candidates.append(self.hard_output_bytes_cap)
        if self.procedure_output_bytes_cap is not None:
            output_candidates.append(self.procedure_output_bytes_cap)
        if self.runtime_output_bytes_cap != min(output_candidates):
            raise ValueError("provider output translation does not select the narrowest cap")
        return self


_OBSERVER_BACKEND_RE = re.compile(r"^[a-z0-9]+(?:[.\-][a-z0-9]+)*$")


class ProviderEgressObservation(_StrictProviderExecutionModel):
    tag: Literal["playbill-provider-egress-observation-v1"] = (
        "playbill-provider-egress-observation-v1"
    )
    declared_endpoints: tuple[str, ...] = ()
    observed_endpoints: tuple[str, ...] = ()
    dynamic_endpoint_forms: tuple[
        Literal["dynamic:target-from-run-input", "dynamic:target-from-configuration"], ...
    ] = ()
    # Deliberately not an enum. A proprietary egress observer is a real
    # observer, and OSS cannot enumerate the backends it does not ship; a
    # closed set here would have meant every cloud-owned observer either lying
    # about which backend saw the traffic or not being recordable at all. What
    # IS closed is the SHAPE: dotted lower-case segments, so an out-of-tree
    # observer namespaces itself (`cloud.<name>`) and a receipt cannot carry
    # prose, whitespace or a control character in the field an operator reads
    # to decide how much the observation is worth. The value is digested with
    # the rest of the observation, so it is a fact about the run, not a label.
    observer_backend: str
    observer_grade: Literal["attribution", "conformance"]

    @field_validator("observer_backend")
    @classmethod
    def _backend(cls, value: str) -> str:
        if _OBSERVER_BACKEND_RE.fullmatch(value) is None:
            raise ValueError(
                "egress observer backend must be dotted lower-case segments, "
                "namespaced for an out-of-tree observer (for example 'cloud.netns-proxy')"
            )
        return value

    @field_validator("declared_endpoints", "observed_endpoints", "dynamic_endpoint_forms")
    @classmethod
    def _sets(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if value != tuple(sorted(set(value), key=lambda item: item.encode("utf-8"))):
            raise ValueError("egress observation sets must be sorted and unique")
        return value


#: How a Provider invocation is fenced. A subprocess Provider is a fenced
#: process group; a core built-in runs in the daemon's own process, holds no
#: process lease, and is closed at daemon startup if a crash interrupts it.
ProviderFenceScope = Literal["process_group+descendant_sweep", "in_process", "remote"]


class VerifiedProviderBinding(_StrictProviderExecutionModel):
    tag: Literal["cruxible-verified-provider-binding-v2"] = "cruxible-verified-provider-binding-v2"
    #: The bound build: the exact accepted Provider build artifact digest.
    provider_artifact_digest: str
    operation: str
    operation_signature_digest: str
    implementation_digest: str
    deployment_digest: str
    materialization_digest: str
    environment_manifest_digest: str
    entrypoint: str
    protocol_version: Literal["2.0"] = "2.0"
    declared_endpoints: tuple[str, ...] = ()
    # Omitted when it is the subprocess default, so every binding digested
    # before core built-ins existed keeps its bytes.
    fence_scope: ProviderFenceScope = Field(
        default="process_group+descendant_sweep",
        exclude_if=lambda value: value == "process_group+descendant_sweep",
    )

    _digests = field_validator(
        "provider_artifact_digest",
        "operation_signature_digest",
        "implementation_digest",
        "deployment_digest",
        "materialization_digest",
        "environment_manifest_digest",
    )(_digest)

    @property
    def build_digest(self) -> str:
        return self.provider_artifact_digest

    @field_validator("declared_endpoints")
    @classmethod
    def _endpoints(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if value != tuple(sorted(set(value), key=lambda item: item.encode("utf-8"))):
            raise ValueError("declared endpoints must be sorted and unique")
        return value


class ProviderExternalOccurrencePlan(_StrictProviderExecutionModel):
    """Complete static closure for one external occurrence: its slot's exact bound operation.

    ``operation`` is the bound build's declaration, with exact Contract pins;
    ``contracts`` is the exact Contract closure those pins reach, so the
    executor validates input, output and typed refusals without reading state.
    ``capability`` is the slot's capability pin and ``fit`` how the operation
    fit it at admission (``identical``: the same Contract digests; else
    ``structural``); ``fit`` is omitted only for a capability core's builtin
    serves, which binds by name without a fit check.
    """

    tag: Literal["cruxible-provider-external-occurrence-plan-v3"] = (
        "cruxible-provider-external-occurrence-plan-v3"
    )
    occurrence_path: str
    occurrence_kind: Literal["provider", "source", "call"]
    node_id: str
    repeat_node_id: str | None = None
    input_name: str | None = None
    slot: str
    capability: CapabilityRef
    fit: FitKind | None = Field(default=None, exclude_if=lambda value: value is None)
    #: The bound build: the exact accepted Provider build artifact digest.
    provider_artifact_digest: str
    operation: DeclaredOperation
    operation_signature_digest: str
    implementation_digest: str
    effect_class: Literal["pure", "external_read", "external_mutation"]
    #: An acquiring call's capture fields: each field's accepted CaptureContract
    #: digest, pinned independently. Empty for every other occurrence.
    capture_contracts: dict[str, str] = Field(
        default_factory=dict, exclude_if=lambda value: not value
    )
    contracts: tuple[Contract, ...] = ()
    local_execution: VerifiedProviderBinding
    secret_plan: ProviderSecretResolutionPlan
    budget_translation: ProviderBudgetTranslation
    source_runtime_plan_digest: str | None = None

    _digests = field_validator(
        "provider_artifact_digest",
        "operation_signature_digest",
        "implementation_digest",
        "source_runtime_plan_digest",
    )(_digest)

    @field_validator("capture_contracts")
    @classmethod
    def _capture_contracts(cls, value: dict[str, str]) -> dict[str, str]:
        for digest in value.values():
            _digest(digest)
        return dict(sorted(value.items(), key=lambda item: item[0].encode("utf-8")))

    @property
    def build_digest(self) -> str:
        return self.provider_artifact_digest

    @property
    def contract_input_digest(self) -> str | None:
        return self.operation.in_.digest

    @property
    def contract_output_digest(self) -> str | None:
        return self.operation.out.digest

    @model_validator(mode="after")
    def _correspondence(self) -> ProviderExternalOccurrencePlan:
        local = self.local_execution
        for label, expected, actual in (
            ("build", self.provider_artifact_digest, local.provider_artifact_digest),
            ("operation", self.operation.name, local.operation),
            (
                "operation signature",
                self.operation_signature_digest,
                local.operation_signature_digest,
            ),
            ("implementation", self.implementation_digest, local.implementation_digest),
        ):
            if expected != actual:
                raise ValueError(f"external occurrence {label} differs from local binding")
        if self.effect_class != self.operation.effect:
            raise ValueError("external occurrence effect differs from its operation")
        if self.capability.digest is None:
            raise ValueError("an external occurrence records its slot's exact capability pin")
        if (self.fit is None) != is_reserved_capability_name(self.capability.name):
            raise ValueError(
                "an external occurrence records its fit, except for a capability core's "
                "builtin serves"
            )
        if any(ref.digest is None for ref in self.operation.contract_refs()):
            raise ValueError("an external occurrence binds an operation with exact Contract pins")
        if self.occurrence_kind == "source":
            if (
                self.input_name is None
                or not self.capture_contracts
                or self.source_runtime_plan_digest is None
            ):
                raise ValueError("Source occurrence requires its Source runtime fields")
            if self.effect_class == "external_mutation":
                raise ValueError("a Source occurrence cannot mutate")
        elif (
            self.input_name is not None
            or self.capture_contracts
            or self.source_runtime_plan_digest is not None
        ):
            raise ValueError("Provider occurrence requires only its operation fields")
        return self


PROVIDER_EXTERNAL_OCCURRENCE_PLAN_DOMAIN = "playbill-provider-external-occurrence-plan-v1"


def provider_external_occurrence_plan_digest(
    plan: ProviderExternalOccurrencePlan,
) -> str:
    payload = plan.model_dump(mode="json")
    payload.pop("tag")
    return typed_digest(Sha256Value, PROVIDER_EXTERNAL_OCCURRENCE_PLAN_DOMAIN, payload).tagged


ProviderInvocationOutcomeClass = Literal[
    "ok",
    "node_refusal",
    "operational",
    "internal",
]
ProviderInvocationAttribution = Literal[
    "none",
    "implementation",
    "governed_binding",
    "closure_mirror_drift",
    "operation_declaration",
    "runtime_compatibility",
    "executor",
    "local_deployment_binding",
    "materialization_integrity",
    "resolver",
    "cache",
    "deployment",
    "cache_integrity",
    "input",
    "input_budget",
    "custody",
    "binding_input",
    "input_upstream_response",
    "executor_mirror_drift",
    "provider_runtime",
]


class ProviderInvocationOutcome(_StrictProviderExecutionModel):
    tag: Literal["playbill-provider-invocation-outcome-v1"] = (
        "playbill-provider-invocation-outcome-v1"
    )
    status: Literal["ok", "refused", "error"]
    outcome_class: ProviderInvocationOutcomeClass
    attribution: ProviderInvocationAttribution
    code: str | None = None
    message: str | None = None
    detail: object = Field(default_factory=dict)

    @field_validator("detail", mode="before")
    @classmethod
    def _detail(cls, value: object) -> object:
        return normalize_canonical(value)

    @model_validator(mode="after")
    def _status_correspondence(self) -> ProviderInvocationOutcome:
        if self.status == "ok":
            if (
                self.outcome_class != "ok"
                or self.attribution != "none"
                or self.code is not None
                or self.message is not None
                or self.detail != {}
            ):
                raise ValueError("ok Provider outcome cannot carry refusal facts")
        elif self.outcome_class == "ok" or self.attribution == "none" or self.code is None:
            raise ValueError("non-ok Provider outcome requires class, attribution, and code")
        return self


class ProviderInvocationReceipt(_StrictProviderExecutionModel):
    """Durable evidence for one Provider call.

    ``duration_microseconds`` reads VALIDITY WINDOW.  The call's start and
    completion instants are carried by the enclosing journal records, whose
    ``recorded_at`` fields read EVALUATION INSTANT.
    """

    tag: Literal["cruxible-provider-invocation-receipt-v2"] = (
        "cruxible-provider-invocation-receipt-v2"
    )
    invocation_id: str
    occurrence_path: str
    run_id: str
    admission_binding_digest: str
    provider_artifact_digest: str
    implementation_digest: str
    materialization_digest: str
    deployment_digest: str
    operation: str
    operation_signature_digest: str
    #: The slot's capability pin and how the operation fit it at admission, as the
    #: occurrence recorded them (``fit`` omitted only for core's builtin, bound by name).
    capability: CapabilityRef
    fit: FitKind | None = Field(default=None, exclude_if=lambda value: value is None)
    protocol_version: str
    #: The occurrence's capture fields and their CaptureContract digests.
    capture_contracts: dict[str, str] = Field(
        default_factory=dict, exclude_if=lambda value: not value
    )
    input_digest: str
    outcome: ProviderInvocationOutcome
    output: object | None = None
    #: The out-Contract ``list<capture<...>>`` fields the provider said it
    #: left missing members (its result's ``incomplete_captures``, D-R37 a4),
    #: sorted; omitted when none.
    incomplete_captures: tuple[str, ...] = Field(default=(), exclude_if=lambda value: not value)
    egress: ProviderEgressObservation
    fence_scope: ProviderFenceScope = Field(
        description=(
            "process_group+descendant_sweep: process-group kill plus deterministic "
            "same-session sweep and best-effort cross-session sweep within the configured "
            "poll interval. in_process: a core built-in ran inside the daemon; an "
            "invocation a crash interrupts is closed at daemon startup. "
            "A remote attempt requires executor confirmation of termination."
        )
    )
    secret_references: tuple[ProviderSecretReceiptReference, ...] = ()
    budget_translation: ProviderBudgetTranslation
    duration_microseconds: int = Field(ge=0)
    trace: object = Field(default_factory=dict)
    stderr: str = ""

    @field_validator("output", "trace", mode="before")
    @classmethod
    def _canonical(cls, value: object | None) -> object | None:
        return None if value is None else normalize_canonical(value)

    _digests = field_validator(
        "admission_binding_digest",
        "provider_artifact_digest",
        "implementation_digest",
        "materialization_digest",
        "deployment_digest",
        "operation_signature_digest",
        "input_digest",
    )(_digest)

    @field_validator("capture_contracts")
    @classmethod
    def _capture_contracts(cls, value: dict[str, str]) -> dict[str, str]:
        for digest in value.values():
            _digest(digest)
        return dict(sorted(value.items(), key=lambda item: item[0].encode("utf-8")))

    @field_validator("secret_references")
    @classmethod
    def _secret_references(
        cls,
        value: tuple[ProviderSecretReceiptReference, ...],
    ) -> tuple[ProviderSecretReceiptReference, ...]:
        expected = tuple(
            sorted(value, key=lambda item: item.binding_identity_digest.encode("ascii"))
        )
        identities = tuple(item.binding_identity_digest for item in value)
        if value != expected or len(identities) != len(set(identities)):
            raise ValueError("receipt secret identities must be digest-sorted and unique")
        return value

    @field_validator("incomplete_captures")
    @classmethod
    def _incomplete_captures(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if list(value) != sorted(set(value), key=lambda item: item.encode("utf-8")):
            raise ValueError("incomplete capture fields must be sorted and unique")
        return value

    @model_validator(mode="after")
    def _capability_fit(self) -> ProviderInvocationReceipt:
        if self.capability.digest is None:
            raise ValueError("a provider receipt records its slot's exact capability pin")
        if (self.fit is None) != is_reserved_capability_name(self.capability.name):
            raise ValueError(
                "a provider receipt records its fit, except for a capability core's builtin serves"
            )
        return self

    @model_validator(mode="after")
    def _outcome_correspondence(self) -> ProviderInvocationReceipt:
        if (self.output is not None) != (self.outcome.status == "ok"):
            raise ValueError("only an ok Provider invocation may carry output")
        if self.incomplete_captures and self.outcome.status != "ok":
            raise ValueError("only an ok Provider invocation may name incomplete captures")
        return self


PROVIDER_INVOCATION_RECEIPT_DOMAIN = "cruxible-provider-invocation-receipt-v2"


def provider_invocation_receipt_digest(receipt: ProviderInvocationReceipt) -> str:
    payload = receipt.model_dump(mode="json")
    payload.pop("tag")
    return typed_digest(Sha256Value, PROVIDER_INVOCATION_RECEIPT_DOMAIN, payload).tagged


class ProviderInvocationOutputDigest(_StrictProviderExecutionModel):
    """Erasure-safe commitment replacing Source output bytes in exhaust."""

    tag: Literal["playbill-provider-invocation-output-digest-v1"] = (
        "playbill-provider-invocation-output-digest-v1"
    )
    output_digest: str

    _output_digest = field_validator("output_digest")(_digest)


PROVIDER_INVOCATION_OUTPUT_DOMAIN = "playbill-provider-invocation-output-v1"


def provider_invocation_output_digest(output: object) -> str:
    return typed_digest(
        Sha256Value,
        PROVIDER_INVOCATION_OUTPUT_DOMAIN,
        {"output": normalize_canonical(output)},
    ).tagged


class ProcedureDerivedSourceRequest(_StrictProviderExecutionModel):
    """Post-admission Source request result committed before Provider spawn."""

    tag: Literal["playbill-procedure-derived-source-request-v1"] = (
        "playbill-procedure-derived-source-request-v1"
    )
    run_id: str
    admission_binding_digest: str
    occurrence_path: str
    node_id: str
    input_name: str
    request: object
    request_digest: str

    _admission_digest = field_validator("admission_binding_digest")(_digest)

    @field_validator("request", mode="before")
    @classmethod
    def _request(cls, value: object) -> object:
        return normalize_canonical(value)

    _request_digest = field_validator("request_digest")(validate_sha256_tagged)

    @model_validator(mode="after")
    def _correspondence(self) -> ProcedureDerivedSourceRequest:
        if self.request_digest != procedure_derived_source_request_digest(self):
            raise ValueError("derived Source request digest does not reproduce")
        return self


PROCEDURE_DERIVED_SOURCE_REQUEST_DOMAIN = "playbill-procedure-derived-source-request-v1"


def procedure_derived_source_request_digest(request: ProcedureDerivedSourceRequest) -> str:
    payload = request.model_dump(mode="json")
    payload.pop("tag")
    payload.pop("request_digest")
    return typed_digest(
        Sha256Value,
        PROCEDURE_DERIVED_SOURCE_REQUEST_DOMAIN,
        payload,
    ).tagged


def build_procedure_derived_source_request(
    *,
    run_id: str,
    admission_binding_digest: str,
    occurrence_path: str,
    node_id: str,
    input_name: str,
    request: object,
) -> ProcedureDerivedSourceRequest:
    provisional = ProcedureDerivedSourceRequest.model_construct(
        run_id=run_id,
        admission_binding_digest=admission_binding_digest,
        occurrence_path=occurrence_path,
        node_id=node_id,
        input_name=input_name,
        request=normalize_canonical(request),
        request_digest="sha256:" + "0" * 64,
    )
    return ProcedureDerivedSourceRequest.model_validate(
        {
            **provisional.model_dump(mode="python"),
            "request_digest": procedure_derived_source_request_digest(provisional),
        }
    )


class ProviderInvocationStarted(_StrictProviderExecutionModel):
    """Provider-start payload whose journal ``recorded_at`` reads EVALUATION INSTANT."""

    tag: Literal["playbill-provider-invocation-started-v1"] = (
        "playbill-provider-invocation-started-v1"
    )
    invocation_id: str
    occurrence_path: str
    implementation_digest: str
    materialization_digest: str
    input_digest: str

    _digests = field_validator("implementation_digest", "materialization_digest", "input_digest")(
        _digest
    )


class ProviderInvocationCompleted(_StrictProviderExecutionModel):
    """Provider-completion payload whose journal ``recorded_at`` reads EVALUATION INSTANT."""

    tag: Literal["playbill-provider-invocation-completed-v1"] = (
        "playbill-provider-invocation-completed-v1"
    )
    invocation_id: str
    receipt: ProviderInvocationReceipt
    receipt_digest: str

    _receipt_digest = field_validator("receipt_digest")(_digest)

    @model_validator(mode="after")
    def _receipt_correspondence(self) -> ProviderInvocationCompleted:
        if self.invocation_id != self.receipt.invocation_id:
            raise ValueError("completed Provider event names another invocation")
        if self.receipt_digest != provider_invocation_receipt_digest(self.receipt):
            raise ValueError("completed Provider receipt digest does not reproduce")
        return self


__all__ = [
    "ProviderBudgetTranslation",
    "ProviderEgressObservation",
    "ProviderExternalOccurrencePlan",
    "ProviderInvocationAttribution",
    "ProviderInvocationCompleted",
    "ProviderInvocationOutcomeClass",
    "ProviderInvocationOutcome",
    "ProviderInvocationOutputDigest",
    "ProviderInvocationReceipt",
    "ProviderInvocationStarted",
    "ProviderSecretBindingIdentity",
    "ProviderSecretReceiptReference",
    "ProviderSecretReference",
    "ProviderSecretResolutionPlan",
    "ProcedureDerivedSourceRequest",
    "ProviderFenceScope",
    "VerifiedProviderBinding",
    "build_procedure_derived_source_request",
    "provider_external_occurrence_plan_digest",
    "provider_invocation_receipt_digest",
    "provider_invocation_output_digest",
    "procedure_derived_source_request_digest",
    "provider_secret_binding_identity_digest",
]
